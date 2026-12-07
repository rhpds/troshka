import copy
import datetime
import logging
import time
import uuid as uuid_mod
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel as PydanticBaseModel
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from app.core.auth import get_current_user, require_role
from app.core.database import get_db
from app.core.logging_utils import sanitize_log
from app.models.host import Host
from app.models.project import Project
from app.models.user import User
from app.schemas.project import ProjectCreate, ProjectResponse, ProjectUpdate
from app.services import quota_operations
from app.services.deploy_service import (  # noqa: F401
    _create_seed_isos_via_troshkad,
    _create_vm_disks_via_troshkad,
    _create_vm_via_troshkad,
    _setup_networks_via_troshkad,
    _setup_pxe_via_troshkad,
    _teardown_networks_via_troshkad,
    cache_library_images,
    deploy_project_async,
    destroy_project_sync,
    start_project_async,
    stop_project_async,
)
from app.services.deploy_topology import (  # noqa: F401
    _disk_path,
    _extract_vms,
    _find_vm_disks,
    _find_vm_networks,
    _seed_path,
    _short_disk_id,
    _vm_dir,
    diff_topologies,
)
from app.services.placement import calculate_project_requirements, place_project
from app.services.troshkad_client import (
    TroshkadError,
    start_job,
    troshkad_download_from_vm,
    troshkad_upload_to_vm,
    wait_for_job,
)
from app.services.troshkad_client import (
    get_vm_config as troshkad_get_vm_config,
)
from app.services.troshkad_client import (
    get_vm_console_info as troshkad_get_vm_console_info,
)
from app.services.troshkad_client import (
    get_vm_state as troshkad_get_vm_state,
)
from app.services.troshkad_client import (
    get_vnc_port as troshkad_get_vnc_port,
)
from app.services.troshkad_client import (
    reconfigure_vm as troshkad_reconfigure_vm,
)
from app.services.troshkad_client import (
    undefine_vm as troshkad_undefine_vm,
)
from app.services.vm_power import (
    HibernateUnsupported,
    pause_vm_on_host,
    supports_hibernate,
    unpause_vm_on_host,
)
from app.services.ws_pubsub import notify_project

router = APIRouter(prefix="/projects", tags=["projects"])

_VMS_START_PATH = "/vms/start"
_FILES_REMOVE_PATH = "/files/remove"
_TROSHKA_DOMAIN = "troshka.redhat.com"
_SHUT_OFF_STATE = "shut off"
_PROVIDER_NOT_FOUND = "Provider not found"
_NO_PROVIDER_FOR_HOST = "No provider found for host"

CurrentUser = Annotated[User, Depends(get_current_user)]
DbSession = Annotated[Session, Depends(get_db)]

_PROJECT_NOT_FOUND = "Project not found"
_ACCESS_DENIED = "Access denied"
_HOST_NOT_AVAILABLE = "Host not available"
_KUBEVIRT_API = "kubevirt.io"
_OCP_LOCAL = "ocp.local"
_PROJECT_MUST_BE_ACTIVE = "Project must be active"
# Default Virtual BMC address on the lab BMC network (192.168.100.0/24).
_DEFAULT_BASTION_BMC_IP = "192.168.100.50"  # NOSONAR — lab BMC default


def _get_k8s_clients_for_kubevirt(provider):
    from app.services.providers.kubevirt import _get_k8s_clients

    return _get_k8s_clients(provider)


def _kubevirt_project_ns(provider, project_id):
    from app.services.providers.kubevirt import _project_ns

    return _project_ns(provider, project_id)


def _patch_kv_run_strategy(custom_api, namespace, kv_name, strategy: str):
    from app.services.providers.kubevirt import patch_kubevirt_run_strategy

    patch_kubevirt_run_strategy(custom_api, namespace, kv_name, strategy)


def _kv_vmi_should_clear_on_start(vmi_phase: str | None) -> bool:
    """Whether to delete a pre-existing VMI when (re)starting a KubeVirt VM.

    Start is a stopped→running transition, so any VMI present that is not
    ``Running`` is stale/stuck — e.g. a leftover from an incomplete stop, or a
    ``SyncFailed`` "ghost record" VMI (differing-UID libvirt domain) that loops
    forever. Deleting it makes virt-handler tear down the stale domain and
    recreate cleanly. A ``Running`` VMI is healthy and left untouched (start is
    then a no-op)."""
    return vmi_phase is not None and vmi_phase != "Running"


def _kv_clear_stuck_vmi(custom_api, namespace, kv_name) -> bool:
    """Delete the VMI if it exists and is not Running (see
    :func:`_kv_vmi_should_clear_on_start`). Returns True if a VMI was deleted.
    Best-effort: never raises."""
    try:
        vmi = custom_api.get_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachineinstances",
            name=kv_name,
        )
    except Exception:
        return False  # no VMI (clean) or unreachable
    phase = (vmi.get("status", {}) or {}).get("phase")
    if not _kv_vmi_should_clear_on_start(phase):
        return False
    try:
        custom_api.delete_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachineinstances",
            name=kv_name,
        )
        logger.info(
            "Cleared stale VMI before start (namespace=%s phase=%s)",
            sanitize_log(namespace),
            sanitize_log(phase),
        )
        return True
    except Exception:
        logger.warning("Failed to clear stale VMI %s before start", kv_name)
        return False


def _resolve_deploy_progress(project) -> dict | None:
    """Return deploy progress data for a project in a transitional state."""
    if project.state not in ("deploying", "reconfiguring", "starting", "stopping"):
        return None
    from app.services.deploy_service import _get_deploy_progress_data

    dp = _get_deploy_progress_data(project.id)
    if dp:
        return dp
    if project.deploy_progress:
        dp = project.deploy_progress
    if project.state == "deploying":
        from app.core.redis import get_job_info

        job_info = get_job_info(project.id)
        if job_info and job_info.get("status") == "queued":
            return {
                "step": "queued",
                "detail": f"#{job_info.get('queue_position', '?')} of {job_info.get('queue_length', '?')}",
            }
    return dp


def _resolve_provider_type(project) -> str | None:
    """Look up the provider type for a project's host via its SA session."""
    if not project.host_id:
        return None
    from sqlalchemy.orm import Session as _S

    from app.models.host import Host
    from app.models.provider import Provider

    s: _S = object.__getattribute__(project, "_sa_instance_state").session
    if not s:
        return None
    h = s.get(Host, project.host_id)
    if not h or not h.provider_id:
        return None
    prov = s.get(Provider, h.provider_id)
    return prov.type if prov else None


def _hydrate_one_external_ip(ext_ip: dict, eip_by_canvas: dict) -> dict:
    """Copy one externalIps entry and overlay DB EIP fields when allocated."""
    entry = dict(ext_ip)
    eip = eip_by_canvas.get(entry.get("id", ""))
    if not eip:
        return entry
    entry["ip"] = eip.public_ip
    entry["_private_ip"] = eip.private_ip
    if eip.port_map:
        entry["_transit_port_map"] = dict(eip.port_map)
    else:
        entry.pop("_transit_port_map", None)
    return entry


def _hydrate_response_external_ips(db, project_id: str, result: dict) -> None:
    """Attach allocated EIP addresses from the DB onto API topology snapshots."""
    from app.models.elastic_ip import ElasticIp

    eip_by_canvas = {
        e.canvas_eip_id: e
        for e in db.query(ElasticIp).filter_by(project_id=project_id).all()
    }
    if not eip_by_canvas:
        return
    for topo_key in ("topology", "deployed_topology"):
        topo = result.get(topo_key)
        if not isinstance(topo, dict):
            continue
        external_ips = topo.get("externalIps")
        if not external_ips:
            continue
        topo["externalIps"] = [
            _hydrate_one_external_ip(ext_ip, eip_by_canvas) for ext_ip in external_ips
        ]


def _gateway_external_endpoints_by_id(topology: dict | None) -> dict[str, list]:
    """Map gateway node id → externalEndpoints from a topology snapshot."""
    endpoints_by_id: dict[str, list] = {}
    if not isinstance(topology, dict):
        return endpoints_by_id
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") != "gateway":
            continue
        endpoints = node_data.get("externalEndpoints") or []
        if endpoints:
            endpoints_by_id[node.get("id", "")] = endpoints
    return endpoints_by_id


def _hydrate_response_external_endpoints(result: dict) -> None:
    """Attach deploy-time OCP Route endpoints from deployed_topology onto API snapshots."""
    deployed_eps = _gateway_external_endpoints_by_id(result.get("deployed_topology"))
    if not deployed_eps:
        return
    for topo_key in ("topology", "deployed_topology"):
        topo = result.get(topo_key)
        if not isinstance(topo, dict):
            continue
        for node in topo.get("nodes", []):
            node_data = node.get("data", {})
            if node_data.get("subtype") != "gateway":
                continue
            if node_data.get("externalEndpoints"):
                continue
            node_id = node.get("id", "")
            if node_id in deployed_eps:
                node_data["externalEndpoints"] = deployed_eps[node_id]


def _client_topology_snapshot(project, db=None) -> dict:
    """Editable topology with deploy-runtime fields hydrated for API/WS clients."""
    import copy

    topo = copy.deepcopy(project.topology or {})
    _preserve_deferred_worker_join_flags(project, topo)
    if db is not None:
        _apply_eip_runtime_to_topology(db, project.id, topo.get("externalIps", []))
    _hydrate_response_external_endpoints(
        {"topology": topo, "deployed_topology": project.deployed_topology}
    )
    return topo


_TOPOLOGY_METADATA_KEYS = (
    "placement",
    "ocpInstallVia",
    "workloads",
    "requirements_content",
    "workloadsDone",
)


def _preserve_topology_import_metadata(previous: dict, topo: dict) -> None:
    """Keep template-import metadata the canvas auto-save does not round-trip."""
    for key in _TOPOLOGY_METADATA_KEYS:
        if previous.get(key) and not topo.get(key):
            topo[key] = previous[key]


def _preserve_deferred_worker_join_flags(project, topo: dict) -> None:
    """Keep post-join powerOn/defer stamps when canvas auto-save is stale."""
    from app.services.ocp.join_deferred_workers import (
        sync_joined_worker_flags_from_deployed,
    )

    sync_joined_worker_flags_from_deployed(project.deployed_topology, topo)


def _strip_topology_runtime_node_fields(topology: dict) -> None:
    """Remove deploy-runtime gateway fields from editable topology saves."""
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") == "gateway":
            node_data.pop("externalEndpoints", None)


def _sync_showroom_topology_on_save(db, project, topology: dict) -> None:
    """Allocate VNIs, sync showroom gateway port forwards and external IP slot."""
    from app.services.deploy_topology import inject_showroom_gateway_port_forwards

    vni_map = dict(project.vni_map or {})
    # Drop VNIs for networks no longer in the topology. A leaked entry (e.g. a
    # network added then deleted) would otherwise stay in vni_map and could
    # become min(vni_map), which drives the showroom infra IP — silently moving
    # it (false "dirty" now, wrong Route/transit on the next deploy).
    current_node_ids = {n["id"] for n in topology.get("nodes", [])}
    stale = [k for k in vni_map if k not in current_node_ids]
    changed = False
    for k in stale:
        vni_map.pop(k, None)
        changed = True

    needing_vni = [
        n
        for n in topology.get("nodes", [])
        if n.get("type") == "networkNode"
        and n.get("data", {}).get("subtype") == "network"
        and n.get("data", {}).get("networkType") != "bmc"
        and n["id"] not in vni_map
    ]
    if needing_vni:
        _allocate_vnis_for_new_networks(db, {"added_networks": needing_vni}, vni_map)
        changed = True
    if changed:
        project.vni_map = vni_map

    inject_showroom_gateway_port_forwards(
        topology, vni_map, _resolve_provider_type(project)
    )


def _project_response_base(project) -> dict:
    """Core ProjectResponse fields from the ORM object."""
    return {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "owner_id": project.owner_id,
        "provider_id": project.provider_id,
        "host_type": project.host_type,
        "host_id": project.host_id,
        "guid": project.guid,
        "state": project.state,
        "public_token": project.public_token,
        "guest_permission": project.guest_permission,
        "topology": project.topology,
        "deployed_topology": project.deployed_topology,
        "vni_map": project.vni_map,
        "deploy_error": project.deploy_error,
        "ocp_status": project.ocp_status,
        "ocp_install_elapsed": project.ocp_install_elapsed,
        "tags": project.tags,
        "auto_stop_minutes": project.auto_stop_minutes,
        "auto_stop_expires_at": (
            project.auto_stop_expires_at.isoformat()
            if project.auto_stop_expires_at
            else None
        ),
        "auto_delete_minutes": project.auto_delete_minutes,
        "auto_stopped": project.auto_stopped,
        "budget_usd": (
            float(project.budget_usd) if project.budget_usd is not None else None
        ),
        "budget_warned": bool(project.budget_warned),
        "budget_stopped": bool(project.budget_stopped),
        "lifetime_expires_at": (
            project.lifetime_expires_at.isoformat()
            if project.lifetime_expires_at
            else None
        ),
        "poweroff_mode": project.poweroff_mode,
        "off_action": project.off_action,
        "power_warn_dismissed": bool(project.power_warn_dismissed),
        "supports_hibernate": True,
        "clock_target": (
            project.clock_target.isoformat() if project.clock_target else None
        ),
        "guest_exec_enabled": project.guest_exec_enabled,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _attach_host_provider_fields(result: dict, db, project, prov_type) -> None:
    """Fill host/provider metadata (+ kubevirt capabilities) onto a response dict."""
    from app.models.provider import Provider

    host = db.query(Host).filter_by(id=project.host_id).first()
    if not host:
        return
    result["supports_hibernate"] = supports_hibernate(host)
    result["host_instance_id"] = host.instance_id
    result["host_ip"] = host.ip_address
    provider = (
        db.query(Provider).filter_by(id=host.provider_id).first()
        if host.provider_id
        else None
    )
    if not provider:
        return
    result["host_provider_name"] = provider.name
    result["host_provider_type"] = provider.type
    if (prov_type or provider.type) == "kubevirt":
        from app.services.providers.kubevirt_capabilities import (
            fetch_cluster_capabilities,
        )

        result["cluster_capabilities"] = fetch_cluster_capabilities(provider)


def _sync_joined_worker_topology(project, result: dict) -> None:
    """Overlay joined-worker flags from deployed_topology onto the response."""
    if not (project.topology and project.deployed_topology):
        return
    from app.services.ocp.join_deferred_workers import (
        sync_joined_worker_flags_from_deployed,
    )

    topo = copy.deepcopy(project.topology)
    if sync_joined_worker_flags_from_deployed(project.deployed_topology, topo):
        result["topology"] = topo


def _attach_response_owner_email(db, project, result: dict) -> None:
    """Set owner_email on the response when the owner user is known."""
    if not project.owner_id:
        return
    from app.models.user import User

    owner = db.query(User).filter_by(id=project.owner_id).first()
    if owner:
        result["owner_email"] = owner.email


def _project_response_dict(project, db=None):
    if db is not None:
        try:
            from sqlalchemy.orm.attributes import flag_modified

            from app.services.deploy_service import ensure_showroom_access_url_stamped

            if ensure_showroom_access_url_stamped(project):
                flag_modified(project, "deployed_topology")
                db.commit()
        except Exception:
            logger.warning(
                "Failed to lazy-stamp showroom access URL for %s",
                getattr(project, "id", "?")[:8],
                exc_info=True,
            )
    result = _project_response_base(project)
    _sync_joined_worker_topology(project, result)
    dp = _resolve_deploy_progress(project)
    if dp:
        result["deploy_progress"] = dp

    from app.services.ws_pubsub import get_display_vm_states

    cached_states = get_display_vm_states(project.id)
    if cached_states:
        result["vm_states"] = cached_states

    bmc_data = (project.deployed_topology or {}).get("bmc")
    if bmc_data:
        result["bmc"] = bmc_data
    prov_type = _resolve_provider_type(project)
    if prov_type:
        result["provider_type"] = prov_type
    if db is not None and project.host_id:
        _attach_host_provider_fields(result, db, project, prov_type)
    if db is not None:
        _attach_response_owner_email(db, project, result)
        _hydrate_response_external_ips(db, project.id, result)
    _hydrate_response_external_endpoints(result)
    return result


def _enrich_project_response(p, hosts_by_id, provs_by_id, owners_by_id):
    """Build a ProjectResponse with owner/host/provider/progress data."""
    from app.core.redis import get_job_info
    from app.services.deploy_service import _get_deploy_progress_data

    resp = ProjectResponse.model_validate(p)
    owner = owners_by_id.get(p.owner_id)
    if owner:
        resp.owner_email = owner.email
    h = hosts_by_id.get(p.host_id) if p.host_id else None
    if h:
        resp.host_instance_id = h.instance_id
        resp.host_ip = h.ip_address
        prov = provs_by_id.get(h.provider_id) if h.provider_id else None
        if prov:
            resp.host_provider_name = prov.name
            resp.host_provider_type = prov.type
    dp = _get_deploy_progress_data(p.id)
    if dp:
        resp.deploy_progress = dp
    elif p.state == "deploying":
        job_info = get_job_info(p.id)
        if job_info and job_info.get("status") == "queued":
            resp.deploy_progress = {
                "step": "queued",
                "detail": f"#{job_info['queue_position']} of {job_info['queue_length']}",
                "queue_position": job_info["queue_position"],
                "queue_length": job_info["queue_length"],
            }
    return resp


def _hosts_and_providers_by_id(db, host_ids: set):
    """Load Host and Provider maps for the given host IDs."""
    if not host_ids:
        return {}, {}
    from app.models.host import Host
    from app.models.provider import Provider

    hosts = db.query(Host).filter(Host.id.in_(host_ids)).all()
    hosts_by_id = {h.id: h for h in hosts}
    prov_ids = {h.provider_id for h in hosts if h.provider_id}
    if not prov_ids:
        return hosts_by_id, {}
    provs_by_id = {
        pv.id: pv for pv in db.query(Provider).filter(Provider.id.in_(prov_ids)).all()
    }
    return hosts_by_id, provs_by_id


def _owners_by_id(db, owner_ids: set):
    """Load User map for the given owner IDs."""
    if not owner_ids:
        return {}
    owners = db.query(User).filter(User.id.in_(owner_ids)).all()
    return {u.id: u for u in owners}


def _list_projects_lookups(db, projects):
    """Batch-load hosts, providers, and owners for a project list response."""
    hosts_by_id, provs_by_id = _hosts_and_providers_by_id(
        db, {p.host_id for p in projects if p.host_id}
    )
    owners_by_id = _owners_by_id(db, {p.owner_id for p in projects})
    return hosts_by_id, provs_by_id, owners_by_id


@router.get("/", response_model=list[ProjectResponse])
def list_projects(
    user: CurrentUser,
    db: DbSession,
    skip: int = 0,
    limit: int = 200,
    guid: str | None = None,
):
    if user.role == "admin":
        query = db.query(Project)
    else:
        query = db.query(Project).filter(Project.owner_id == user.id)
    if guid is not None:
        query = query.filter(Project.guid == guid)
    projects = query.offset(skip).limit(limit).all()
    hosts_by_id, provs_by_id, owners_by_id = _list_projects_lookups(db, projects)
    return [
        _enrich_project_response(p, hosts_by_id, provs_by_id, owners_by_id)
        for p in projects
    ]


@router.post("/", response_model=ProjectResponse, status_code=201, responses={409: {}})
def create_project(
    body: ProjectCreate,
    user: CurrentUser,
    db: DbSession,
):
    existing = db.query(Project).filter_by(owner_id=user.id, name=body.name).first()
    if existing:
        raise HTTPException(
            status_code=409, detail=f'You already have a project named "{body.name}"'
        )

    project = Project(
        name=body.name,
        description=body.description,
        owner_id=user.id,
        provider_id=body.provider_id,
        host_type=body.host_type,
        auto_stop_minutes=body.auto_stop_minutes,
        auto_delete_minutes=body.auto_delete_minutes,
        poweroff_mode=body.poweroff_mode,
    )
    db.add(project)
    from app.services.native_deployment_preflight import record_fresh_project

    record_fresh_project(db, project)
    db.commit()
    db.refresh(project)
    return project


@router.get("/templates")
def list_topology_templates(user: CurrentUser):
    from app.services.template_loader import list_yaml_templates

    return list_yaml_templates()


@router.post("/auto-layout")
def auto_layout_topology(body: dict, user: CurrentUser):
    from app.services.auto_layout import auto_layout

    nodes = body.get("nodes", [])
    edges = body.get("edges", [])
    new_nodes, new_edges = auto_layout(nodes, edges)
    return {"nodes": new_nodes, "edges": new_edges}


def _build_pull_through_config(registry_url: str) -> dict:
    return {
        "enabled": True,
        "url": registry_url,
        "orgs": {
            "registry.redhat.io": "registry_redhat_io",
            "quay.io": "quay_io",
        },
    }


def _resolve_bastion_image(db, user, bastion_image_id):
    """Look up the bastion image by ID or fall back to the user's default."""
    from app.models.library import Library, LibraryItem

    if bastion_image_id:
        item = db.query(LibraryItem).filter_by(id=bastion_image_id).first()
    else:
        item = (
            db.query(LibraryItem)
            .join(Library)
            .filter(
                Library.owner_id == user.id,
                LibraryItem.tags["ocp_default_image"].as_boolean(),
            )
            .first()
        )
    if item:
        from app.services.deploy_service import library_item_deploy_size_gb

        return {
            "id": item.id,
            "name": item.name,
            "size_gb": library_item_deploy_size_gb(item, db),
        }
    return None


def _resolve_bastion_iso(db, user, bastion_iso_id):
    """Look up the bastion ISO by ID or fall back to the user's default."""
    from app.models.library import Library, LibraryItem

    if bastion_iso_id:
        iso_item = db.query(LibraryItem).filter_by(id=bastion_iso_id).first()
    else:
        iso_item = (
            db.query(LibraryItem)
            .join(Library)
            .filter(
                Library.owner_id == user.id,
                LibraryItem.tags["ocp_default_iso"].as_boolean(),
            )
            .first()
        )
    if iso_item:
        return {
            "id": iso_item.id,
            "name": iso_item.name,
            "size_bytes": iso_item.size_bytes or 0,
        }
    return None


def _resolve_ssh_keys(db, user, body):
    """Resolve SSH public key and key IDs from body or user's stored keys."""
    ssh_pub_key = body.get("ssh_pub_key", "")
    ssh_key_ids = []
    ssh_keys = [ssh_pub_key] if ssh_pub_key else []
    bastion_ssh_key_id = body.get("bastion_ssh_key_id")
    if bastion_ssh_key_id:
        from app.models.user import UserSshKey

        ssh_key = (
            db.query(UserSshKey)
            .filter_by(id=bastion_ssh_key_id, user_id=user.id)
            .first()
        )
        if ssh_key:
            ssh_pub_key = ssh_key.public_key
            ssh_key_ids = [ssh_key.id]
            ssh_keys = [ssh_key.public_key]
    return ssh_pub_key, ssh_key_ids, ssh_keys


def _resolve_pull_secret(user):
    """Decrypt and return the user's OCP pull secret, or empty string."""
    if user.ocp_pull_secret:
        from app.core.encryption import decrypt

        return decrypt(user.ocp_pull_secret)
    return ""


def _apply_bastion_cloud_init(
    topology, bastion_image, bastion_iso, common_password, ssh_key_ids, ssh_keys
):
    """Attach bastion image/ISO and set cloud-init for non-OCP templates."""
    from app.services.ocp.agent_template import (
        _attach_bastion_image,
        _attach_bastion_iso,
    )

    _attach_bastion_image(topology, bastion_image)
    _attach_bastion_iso(topology, bastion_iso)
    for node in topology.get("nodes", []):
        if (
            node.get("type") == "vmNode"
            and node.get("data", {}).get("name") == "bastion"
        ):
            node["data"]["cloudInit"] = True
            if common_password:
                node["data"]["ciCloudUserPassword"] = common_password
            if ssh_key_ids:
                node["data"]["ciSshKeyIds"] = ssh_key_ids
            if ssh_keys:
                node["data"]["ciSshKeys"] = ssh_keys
            break


def _vm_uses_cloud_init(data: dict) -> bool:
    """True when the VM already has (or implies) cloud-init configuration."""
    return bool(
        data.get("cloudInit")
        or data.get("ciPackages")
        or data.get("ciUserData")
        or data.get("ciMinimalCloudInit")
        or data.get("ciUserDataOnly")
    )


def _apply_cloud_init_to_vm(data: dict, common_password, ssh_key_ids, ssh_keys) -> None:
    """Inject password/SSH keys onto one cloud-init VM data dict (no overwrite)."""
    if not _vm_uses_cloud_init(data):
        return
    data["cloudInit"] = True
    if common_password and not data.get("ciCloudUserPassword"):
        data["ciCloudUserPassword"] = common_password
    if ssh_key_ids and not data.get("ciSshKeyIds"):
        data["ciSshKeyIds"] = list(ssh_key_ids)
    if ssh_keys and not data.get("ciSshKeys"):
        data["ciSshKeys"] = list(ssh_keys)


def _apply_cloud_init_credentials(topology, common_password, ssh_key_ids, ssh_keys):
    """Fill cloud-user password / SSH keys on cloud-init VMs that lack them.

    Does not overwrite credentials already present in the imported YAML.
    Enables ``cloudInit`` when packages/user_data imply cloud-init so
    injected credentials actually take effect at deploy.
    """
    if not common_password and not ssh_key_ids and not ssh_keys:
        return
    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        _apply_cloud_init_to_vm(
            node.setdefault("data", {}), common_password, ssh_key_ids, ssh_keys
        )


def _parse_clock_target(clock_target_str):
    """Parse a clock target string or datetime into a datetime object."""
    if not clock_target_str:
        return None
    from datetime import datetime

    if isinstance(clock_target_str, str):
        return datetime.fromisoformat(clock_target_str.replace("Z", "+00:00"))
    return clock_target_str


def _resolve_template_source(body):
    """Resolve template from either template_yaml or template_id."""
    from app.services.template_loader import resolve_inline_template, resolve_template
    from app.services.template_schema import (
        TemplateSchemaError,
        schema_validation_detail,
        validate_template_document,
    )

    template_yaml = body.get("template_yaml")
    template_id = body.get("template_id")

    if template_yaml:
        try:
            template_yaml = validate_template_document(template_yaml)
        except TemplateSchemaError as exc:
            raise HTTPException(
                status_code=400, detail=schema_validation_detail(exc)
            ) from exc
        resolved = resolve_inline_template(template_yaml)
        return resolved, resolved.get("name", "inline")
    if template_id:
        try:
            resolved = resolve_template(template_id)
        except FileNotFoundError:
            raise HTTPException(
                status_code=404, detail=f"Template '{template_id}' not found"
            )
        return resolved, template_id
    raise HTTPException(
        status_code=400, detail="template_id or template_yaml is required"
    )


def _apply_template_ocp_body_defaults(body: dict, resolved: dict) -> None:
    """Copy first-cluster name/domain from template ocp into request body."""
    from app.services.template_loader import normalize_ocp_section

    ocp_clusters = normalize_ocp_section(resolved.get("ocp"))
    ocp_cfg = ocp_clusters[0] if ocp_clusters else {}
    if ocp_cfg.get("name"):
        body.setdefault("cluster_name", ocp_cfg["name"])
    if ocp_cfg.get("base_domain"):
        body.setdefault("base_domain", ocp_cfg["base_domain"])


def _resolve_template_pull_secret(user, resolved: dict):
    pull_secret_json = _resolve_pull_secret(user)
    if pull_secret_json:
        return pull_secret_json
    from app.services.ocp.client_mirror import default_pull_secret_for_distribution

    return default_pull_secret_for_distribution(resolved.get("distribution"))


def _maybe_attach_user_pull_through(user, resolved: dict) -> None:
    if resolved.get("pull_through_registry") or not user.pull_through_registry:
        return
    if user.pull_through_registry_url:
        resolved["pull_through_registry"] = _build_pull_through_config(
            user.pull_through_registry_url
        )


def _validate_bastion_bmc_ip(bmc_ip_raw: str) -> str:
    import ipaddress as _ipaddr

    try:
        return str(_ipaddr.IPv4Address(bmc_ip_raw))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid bastion BMC IP")


def _customize_from_template(
    topology,
    resolved,
    template_id,
    body,
    *,
    common_password,
    install_via,
    bastion_image,
    bastion_iso,
    ssh_pub_key,
    ssh_key_ids,
    ssh_keys,
    pull_secret_json,
    bmc_ip_raw,
):
    from app.services.ocp.agent_template import customize_topology as customize_ocp

    if resolved.get("category") != "openshift":
        _apply_bastion_cloud_init(
            topology,
            bastion_image,
            bastion_iso,
            common_password,
            ssh_key_ids,
            ssh_keys,
        )
        return
    customize_ocp(
        topology,
        template_id,
        {
            "cluster_name": body.get("cluster_name", "ocp"),
            "base_domain": body.get("base_domain", _OCP_LOCAL),
            "ocp_version": body.get("ocp_version", "4.22"),
            "common_password": common_password,
            "pull_secret_json": pull_secret_json,
            "ssh_pub_key": ssh_pub_key,
            "ssh_key_ids": ssh_key_ids,
            "ssh_keys": ssh_keys,
            "bastion_image": bastion_image,
            "bastion_iso": bastion_iso,
            "bastion_bmc_ip": bmc_ip_raw,
            "auto_install_ocp": body.get("auto_install_ocp", True),
            "install_via": install_via,
            "resolved": resolved,
            "distribution": resolved.get("distribution") or "ocp",
        },
    )


def _template_project_description(body: dict, resolved: dict) -> str:
    desc_parts = [resolved.get("description", "")]
    cluster_name = body.get("cluster_name", "ocp")
    base_domain = body.get("base_domain", _OCP_LOCAL)
    ocp_version = body.get("ocp_version", "")
    if ocp_version:
        desc_parts.append(f"OCP {ocp_version}")
    desc_parts.append(f"API: api.{cluster_name}.{base_domain}")
    return " | ".join(desc_parts)


def _validate_template_topology_or_raise(topology) -> list:
    from app.services.deploy_topology import (
        infra_ip_overlap_warnings,
        validate_topology_ips,
        validate_topology_names,
    )

    topo_errors = validate_topology_names(topology) + validate_topology_ips(topology)
    if topo_errors:
        raise HTTPException(
            status_code=400,
            detail="Template produces duplicate names: " + "; ".join(topo_errors),
        )
    return infra_ip_overlap_warnings(topology)


@router.post("/from-template", status_code=201, responses={400: {}, 404: {}, 409: {}})
def create_project_from_template(
    body: dict,
    user: CurrentUser,
    db: DbSession,
):
    from app.services.template_loader import generate_topology_from_template

    # Schema / template resolve first — never create a project row on failure.
    resolved, template_id = _resolve_template_source(body)
    _apply_template_ocp_body_defaults(body, resolved)

    project_name = body.get("name") or resolved.get("display_name") or template_id
    existing = db.query(Project).filter_by(owner_id=user.id, name=project_name).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f'You already have a project named "{project_name}"',
        )

    common_password = body.get("common_password", "")
    external_access = body.get("external_access", False)
    block_outbound = body.get("block_outbound", True)

    if not block_outbound:
        resolved.setdefault("gateway", {}).pop("outbound_ports", None)

    # Per-project OCP install method (bastion vs in-cluster ops pod). Body wins
    # over the template; both fall back to the config default ("pod"). Inject a
    # bastion VM into bastionless OCP templates BEFORE topology generation so
    # NIC/disk/port-forward/showroom materialization sees it.
    from app.services.template_loader import (
        ensure_bastion_for_install_via,
        resolve_install_via,
    )

    install_via = resolve_install_via(
        body if body.get("install_via") is not None else resolved
    )
    try:
        ensure_bastion_for_install_via(resolved, install_via)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _resolve_template_library_items(
        db, user, resolved.get("vms", {}), resolved.get("ocp")
    )

    topology = generate_topology_from_template(
        resolved,
        bmc_password=common_password,
        external_access=external_access,
    )
    topology["ocpInstallVia"] = install_via

    bastion_image = _resolve_bastion_image(db, user, body.get("bastion_image_id"))
    bastion_iso = _resolve_bastion_iso(db, user, body.get("bastion_iso_id"))
    ssh_pub_key, ssh_key_ids, ssh_keys = _resolve_ssh_keys(db, user, body)
    pull_secret_json = _resolve_template_pull_secret(user, resolved)
    _maybe_attach_user_pull_through(user, resolved)
    bmc_ip_raw = _validate_bastion_bmc_ip(
        body.get("bastion_bmc_ip", _DEFAULT_BASTION_BMC_IP)
    )

    _customize_from_template(
        topology,
        resolved,
        template_id,
        body,
        common_password=common_password,
        install_via=install_via,
        bastion_image=bastion_image,
        bastion_iso=bastion_iso,
        ssh_pub_key=ssh_pub_key,
        ssh_key_ids=ssh_key_ids,
        ssh_keys=ssh_keys,
        pull_secret_json=pull_secret_json,
        bmc_ip_raw=bmc_ip_raw,
    )

    warnings = _validate_template_topology_or_raise(topology)

    project = Project(
        name=project_name,
        description=_template_project_description(body, resolved),
        owner_id=user.id,
        topology=topology,
    )

    ct = _parse_clock_target(body.get("clock_target") or resolved.get("clock_target"))
    if ct:
        project.clock_target = ct

    db.add(project)
    from app.services.native_deployment_preflight import record_fresh_project

    record_fresh_project(db, project)
    db.commit()
    db.refresh(project)
    return {"id": project.id, "name": project.name, "warnings": warnings}


def _validate_template_yaml(template_yaml):
    """Validate template_yaml against the Troshka JSON Schema.

    Normalizes legacy ``ocp:`` mappings in-place on the caller's dict when
    validation succeeds (returns the prepared document).
    """
    from app.services.template_schema import (
        TemplateSchemaError,
        schema_validation_detail,
        validate_template_document,
    )

    try:
        return validate_template_document(template_yaml)
    except TemplateSchemaError as exc:
        raise HTTPException(
            status_code=400, detail=schema_validation_detail(exc)
        ) from exc


def _lookup_library_item_by_exact_name(db, user_id, name):
    """Personal library first, then central — exact name match."""
    from app.models.library import Library, LibraryItem

    item = (
        db.query(LibraryItem)
        .join(Library)
        .filter(LibraryItem.name == name, Library.owner_id == user_id)
        .first()
    )
    if item:
        return item
    return (
        db.query(LibraryItem)
        .join(Library)
        .filter(LibraryItem.name == name, Library.type == "central")
        .first()
    )


def _find_library_item(db, user_id, item_id, item_name, label, missing):
    """Look up a library item by ID, falling back to name (supports ``A|B|``).

    Pipe-separated names are tried in order. An empty segment (e.g. trailing
    ``|``) makes the ref optional: return OPTIONAL_LIBRARY_REF instead of
    appending to ``missing`` when nothing matches.
    """
    from app.models.library import Library, LibraryItem
    from app.services.library_refs import (
        OPTIONAL_LIBRARY_REF,
        split_library_item_names,
    )

    if item_id:
        item = (
            db.query(LibraryItem)
            .join(Library)
            .filter(LibraryItem.id == item_id, Library.owner_id == user_id)
            .first()
        )
        if item:
            return item
    names, optional = split_library_item_names(item_name)
    for name in names:
        item = _lookup_library_item_by_exact_name(db, user_id, name)
        if item:
            return item
    if optional:
        return OPTIONAL_LIBRARY_REF
    if item_id or names:
        shown = item_name if item_name else item_id
        missing.append(f"{label}: '{shown}' not found")
    return None


def _bind_or_clear_library_ref(cfg, item, id_key, name_key):
    """Apply a resolved library item, or clear refs on optional skip."""
    from app.models.library import LibraryItem
    from app.services.library_refs import OPTIONAL_LIBRARY_REF

    if item is OPTIONAL_LIBRARY_REF:
        cfg.pop(id_key, None)
        cfg.pop(name_key, None)
        return False
    if isinstance(item, LibraryItem):
        cfg[id_key] = item.id
        cfg[name_key] = item.name
        return True
    return False


def _resolve_vm_library_refs(db, user_id, vm_name, vm_cfg, missing):
    """Resolve all library item references for a single VM definition."""
    from app.models.library import LibraryItem
    from app.services.library_refs import OPTIONAL_LIBRARY_REF

    for di, disk_cfg in enumerate(vm_cfg.get("disks", [])):
        item = _find_library_item(
            db,
            user_id,
            disk_cfg.get("library_item_id"),
            disk_cfg.get("library_item_name"),
            f"VM '{vm_name}' disk {di}",
            missing,
        )
        _bind_or_clear_library_ref(
            disk_cfg, item, "library_item_id", "library_item_name"
        )
    iso_id = vm_cfg.get("pxe_boot_iso_id")
    if iso_id:
        item = _find_library_item(
            db,
            user_id,
            iso_id,
            vm_cfg.get("pxe_boot_iso_name"),
            f"VM '{vm_name}' PXE boot ISO",
            missing,
        )
        if item is OPTIONAL_LIBRARY_REF:
            vm_cfg.pop("pxe_boot_iso_id", None)
            vm_cfg.pop("pxe_boot_iso_name", None)
        elif isinstance(item, LibraryItem):
            vm_cfg["pxe_boot_iso_id"] = item.id
            vm_cfg["pxe_boot_iso_name"] = item.name
    kept_isos = []
    for ii, iso_cfg in enumerate(list(vm_cfg.get("isos") or [])):
        item = _find_library_item(
            db,
            user_id,
            iso_cfg.get("library_item_id"),
            iso_cfg.get("library_item_name"),
            f"VM '{vm_name}' ISO {ii}",
            missing,
        )
        if item is OPTIONAL_LIBRARY_REF:
            continue
        if isinstance(item, LibraryItem):
            iso_cfg["library_item_id"] = item.id
            iso_cfg["library_item_name"] = item.name
        kept_isos.append(iso_cfg)
    if "isos" in vm_cfg:
        vm_cfg["isos"] = kept_isos


def _resolve_template_library_items(db, user, vms_def, ocp=None):
    """Resolve and validate all library item references in the template VMs."""
    from app.services.template_loader import template_vm_definitions

    missing = []
    for vm_name, vm_cfg in template_vm_definitions({"vms": vms_def, "ocp": ocp}):
        _resolve_vm_library_refs(db, user.id, vm_name, vm_cfg, missing)
    if missing:
        raise HTTPException(
            status_code=400,
            detail="Library items not found:\n" + "\n".join(missing),
        )


@router.post(
    "/{project_id}/import-template", responses={400: {}, 403: {}, 404: {}, 409: {}}
)
def import_template(
    project_id: str,
    body: dict,
    user: CurrentUser,
    db: DbSession,
):
    from app.services.template_loader import (
        ensure_bastion_for_install_via,
        generate_topology_from_template,
        resolve_inline_template,
        resolve_install_via,
    )

    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if project.state != "draft":
        raise HTTPException(
            status_code=409, detail="Can only import template on draft projects"
        )

    template_yaml = body.get("template_yaml")
    template_yaml = _validate_template_yaml(template_yaml)

    try:
        resolved = resolve_inline_template(template_yaml)
        install_via = resolve_install_via(
            body if body.get("install_via") is not None else resolved
        )
        ensure_bastion_for_install_via(resolved, install_via)
        _resolve_template_library_items(
            db, user, resolved.get("vms", {}), resolved.get("ocp")
        )
        topology = generate_topology_from_template(resolved)
        topology["ocpInstallVia"] = install_via
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid template: {e}") from e
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid template: {e}") from e

    common_password = body.get("common_password", "") or ""
    _, ssh_key_ids, ssh_keys = _resolve_ssh_keys(db, user, body)
    _apply_cloud_init_credentials(topology, common_password, ssh_key_ids, ssh_keys)

    from app.services.deploy_topology import (
        infra_ip_overlap_warnings,
        validate_topology_ips,
        validate_topology_names,
    )

    topo_errors = validate_topology_names(topology) + validate_topology_ips(topology)
    if topo_errors:
        raise HTTPException(
            status_code=400,
            detail="Template produces duplicate names: " + "; ".join(topo_errors),
        )
    _enforce_single_bastion_browser(topology)

    warnings = infra_ip_overlap_warnings(topology)
    project.topology = topology

    ct = _parse_clock_target(resolved.get("clock_target"))
    if ct:
        project.clock_target = ct

    db.add(project)
    db.commit()
    db.refresh(project)

    return {"topology": topology, "warnings": warnings}


_PASSWORD_FIELDS = {
    "vm": ["cloud_user_password"],
    "network": ["bmc_password"],
}


def _apply_password_mode_cfg(cfg: dict, key: str, mode: str, custom: str) -> None:
    """Apply password mode to one config dict for a single password key."""
    if mode == "none":
        cfg.pop(key, None)
    elif mode == "custom" and custom and key in cfg:
        cfg[key] = custom


def _apply_password_mode(result: dict, mode: str, custom: str = ""):
    from app.services.template_loader import (
        normalize_ocp_section,
        template_vm_definitions,
    )

    if mode == "current":
        return
    for net_cfg in result.get("networks", {}).values():
        _apply_password_mode_cfg(net_cfg, "bmc_password", mode, custom)
    for _, vm_cfg in template_vm_definitions(result):
        _apply_password_mode_cfg(vm_cfg, "cloud_user_password", mode, custom)
    for cluster in normalize_ocp_section(result.get("ocp")):
        _apply_password_mode_cfg(
            cluster.get("vm_defaults") or {}, "cloud_user_password", mode, custom
        )


def _strip_library_ids_from_export(result):
    """Remove library_item_id fields from exported template VMs."""
    for vm_cfg in result.get("vms", {}).values():
        for disk in vm_cfg.get("disks", []):
            disk.pop("library_item_id", None)
        for iso in vm_cfg.get("isos", []):
            iso.pop("library_item_id", None)
        vm_cfg.pop("pxe_boot_iso_id", None)


def _build_export_header(pw_mode):
    """Return the YAML comment header based on password mode."""
    if pw_mode == "none":
        return "# Troshka infra_template export\n# Passwords omitted — set them before deploying.\n\n"
    return "# Troshka infra_template export\n# WARNING: Passwords are stored in plain text.\n\n"


@router.post(
    "/{project_id}/export-template",
    responses={
        403: {},
        404: {},
        500: {"description": "Exported template failed schema validation"},
    },
)
def export_template(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    body: dict | None = None,
):
    from app.services.template_loader import (
        apply_topology_export_metadata,
        export_topology_to_template,
    )
    from app.services.template_schema import (
        TemplateSchemaError,
        apply_export_identity,
        ensure_exported_template_valid,
        schema_validation_detail,
    )

    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    topo = project.topology or {}
    result = export_topology_to_template(topo, db=db)
    apply_export_identity(
        result, title=project.name or "template", description=project.description or ""
    )
    if project.clock_target:
        result["clock_target"] = project.clock_target.isoformat()

    apply_topology_export_metadata(result, topo)

    # Apply password mode
    body = body or {}
    pw_mode = body.get("password_mode", "current")
    pw_custom = body.get("custom_password", "")  # pragma: allowlist secret
    _apply_password_mode(result, pw_mode, pw_custom)

    if not body.get("include_ids"):
        _strip_library_ids_from_export(result)

    try:
        ensure_exported_template_valid(result)
    except TemplateSchemaError as exc:
        raise HTTPException(
            status_code=500,
            detail=schema_validation_detail(exc),
        ) from exc

    import yaml  # type: ignore[import-untyped]
    from fastapi.responses import Response

    yaml_str = yaml.dump(result, default_flow_style=False, sort_keys=False)
    header = _build_export_header(pw_mode)
    return Response(content=header + yaml_str, media_type="text/yaml")


def _migrate_response_clusters(resp: dict) -> None:
    """Lazily add ``clusters[]`` to legacy OCP topology in the response.

    Applies to openshift-category projects only — detected via the presence of
    RHCOS VM nodes — and only when ``clusters`` is absent or holds only the
    legacy migration ghost. Works on a deep copy so the synthesized structure is
    returned to the client without persisting; persistence happens on the next
    save.
    """
    topo = resp.get("topology")
    if not isinstance(topo, dict):
        return

    import copy

    from app.services.ocp.cluster_topology_heal import (
        _clusters_are_legacy_ghost_only,
        heal_cluster_topology,
        seed_topology_clusters_from_deployed,
    )

    deployed_clusters = (resp.get("deployed_topology") or {}).get("clusters") or []
    canvas_clusters = topo.get("clusters") or []

    if canvas_clusters and not _clusters_are_legacy_ghost_only(canvas_clusters):
        return

    has_rhcos = any(
        n.get("data", {}).get("os") == "rhcos" for n in topo.get("nodes", [])
    )
    if not has_rhcos:
        return

    if deployed_clusters:
        resp["topology"] = seed_topology_clusters_from_deployed(
            copy.deepcopy(topo), deployed_clusters
        )
        return

    if canvas_clusters:
        resp["topology"] = heal_cluster_topology(
            copy.deepcopy(topo), deployed_clusters=[]
        )
        return

    from app.services.ocp.cluster_migration import migrate_topology_clusters

    resp["topology"] = migrate_topology_clusters(copy.deepcopy(topo))


@router.get("/{project_id}", responses={403: {}, 404: {}})
def get_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    resp = _project_response_dict(project, db=db)
    _migrate_response_clusters(resp)
    return resp


@router.get("/{project_id}/deploy-progress", responses={403: {}, 404: {}})
def get_deploy_progress(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    from app.services.deploy_service import get_deploy_progress as _get_dp

    progress = _get_dp(project_id)
    return {"state": project.state, "progress": progress}


@router.get("/{project_id}/metering", responses={403: {}, 404: {}})
def get_project_metering(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    from app.api.metering import _project_metering

    return _project_metering(project_id, user, db)


def _cluster_cp_member(topo: dict, cluster_key: str):
    """Return the first control-plane vmNode data dict for a cluster, or None."""
    for node in topo.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        d = node.get("data", {})
        if d.get("clusterId") != cluster_key:
            continue
        role = d.get("clusterRole") or ""
        group = (d.get("tags") or {}).get("AnsibleGroup", "")
        if role == "worker" or (not role and "workers" in group):
            continue
        return d
    return None


def _cluster_access(topo: dict, cluster_key: str) -> dict:
    """kubeadmin password + kubeconfig availability for a cluster's control-plane
    member (creds harvested from the ops pod after a bastionless install). Returns
    empty strings/False until the creds have been stored, and the cp member's
    vm_name so the modal can download the kubeconfig via ?vm=."""
    empty = {"kubeadmin_password": "", "kubeconfig_available": False, "vm_name": ""}
    d = _cluster_cp_member(topo, cluster_key)
    if not d:
        return empty
    if not (d.get("ocpKubeadminPassword") or d.get("ocpKubeconfig")):
        return empty
    return {
        "kubeadmin_password": d.get("ocpKubeadminPassword") or "",
        "kubeconfig_available": bool(d.get("ocpKubeconfig")),
        "vm_name": d.get("label") or d.get("name", ""),
    }


def _project_ocp_timing(project) -> dict:
    """Base timing fields for the OCP install-log response."""
    return {
        "deploy_started_at": (
            project.deploy_started_at.timestamp() if project.deploy_started_at else None
        ),
        "ocp_install_elapsed": project.ocp_install_elapsed,
        "ocp_control_plane_usable_elapsed": project.ocp_control_plane_usable_elapsed,
        "ocp_control_plane_usable_at": (
            project.ocp_control_plane_usable_at.timestamp()
            if project.ocp_control_plane_usable_at
            else None
        ),
    }


def _cluster_install_meta(topology: dict, cluster: str) -> tuple:
    """Return (status, elapsed, install_started_at) for one cluster key."""
    cluster_status = None
    cluster_elapsed = None
    cluster_install_started_at = None
    for c in topology.get("clusters") or []:
        key = str(c.get("id") or c.get("name") or "")
        if key != cluster:
            continue
        cluster_status = c.get("ocpInstallStatus")
        cluster_elapsed = c.get("ocpInstallElapsed")
        raw_started = c.get("ocpInstallStartedAt")
        if isinstance(raw_started, (int, float)):
            cluster_install_started_at = int(raw_started)
        break
    return cluster_status, cluster_elapsed, cluster_install_started_at


def _single_cluster_install_log_response(
    project, topology, cluster: str, logs: dict, timing: dict
) -> dict:
    """Build the per-cluster install-log payload for the status modal."""
    from app.services.deploy_service import resolve_ocp_install_started_at
    from app.services.ocp.ops_pod_install import has_control_plane_usable_marker

    access = _cluster_access(project.deployed_topology or topology, cluster)
    cluster_log = logs.get(cluster, "")
    if not has_control_plane_usable_marker(cluster_log, cluster):
        timing = {
            **timing,
            "ocp_control_plane_usable_elapsed": None,
            "ocp_control_plane_usable_at": None,
        }
    cluster_status, cluster_elapsed, cluster_install_started_at = _cluster_install_meta(
        project.deployed_topology or topology, cluster
    )
    if not cluster_status:
        from app.services.ocp.ops_pod_install import (
            _phase_from_input,
            cluster_phase_to_ocp_status,
        )

        cluster_status = (
            cluster_phase_to_ocp_status(_phase_from_input(cluster_log)) or "monitoring"
        )
    if cluster_elapsed is not None:
        timing = {**timing, "ocp_install_elapsed": cluster_elapsed}
    install_started_at = resolve_ocp_install_started_at(
        cluster_install_started_at=cluster_install_started_at,
        cluster_log=cluster_log,
        ocp_monitor_started_at=project.ocp_monitor_started_at,
        deploy_started_at=timing.get("deploy_started_at"),
    )
    return {
        "install_via": "pod",
        "output": cluster_log,
        "cluster": cluster,
        "clusters": list(logs.keys()),
        "cluster_status": cluster_status,
        "install_started_at": install_started_at,
        **timing,
        **access,
    }


def _combine_ops_pod_logs(logs: dict) -> str:
    if not logs:
        return ""
    if len(logs) == 1:
        return next(iter(logs.values()))
    return "\n\n".join(f"=== {key} ===\n{text}" for key, text in logs.items())


@router.get("/{project_id}/ocp/install-log", responses={403: {}, 404: {}})
def get_ocp_install_log(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    cluster: str | None = None,
):
    """OCP install log for a pod/bastionless install (read from the ops pod).

    Returns ``{install_via, output, clusters}`` where ``clusters`` lists the
    per-cluster keys available. Pass ``?cluster=<key>`` to get just that
    cluster's log (used by the per-cluster log button on each cluster box);
    without it, a single cluster returns its log directly and multiple clusters
    are concatenated with ``=== <key> ===`` headers. For the bastion install
    path this returns ``install_via='bastion'`` with no output.
    """
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    from app.services.template_loader import ocp_install_via

    topology = project.deployed_topology or project.topology or {}
    install_via = ocp_install_via(topology)
    if install_via != "pod" or not project.host_id:
        return {"install_via": install_via, "output": "", "clusters": []}

    host = db.query(Host).filter_by(id=project.host_id).first()
    if not host:
        return {"install_via": "pod", "output": "", "clusters": []}

    from app.services.deploy_service import read_ops_pod_install_log

    timing = _project_ocp_timing(project)
    logs = read_ops_pod_install_log(host, project_id, topology)
    keys = list(logs.keys())
    if cluster is not None:
        return _single_cluster_install_log_response(
            project, topology, cluster, logs, timing
        )
    return {
        "install_via": "pod",
        "output": _combine_ops_pod_logs(logs),
        "clusters": keys,
        **timing,
    }


@router.post(
    "/{project_id}/ocp/restart-install",
    responses={400: {}, 403: {}, 404: {}, 409: {}},
)
@quota_operations.unsupported_job
def restart_ocp_install(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    cluster: str,
):
    """Restart a failed ops-pod OCP install for one cluster (async via RQ)."""
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if project.state != "active":
        raise HTTPException(
            status_code=409,
            detail=f"Project is {project.state}, cannot restart install",
        )

    topology = project.deployed_topology or project.topology or {}
    host = (
        db.query(Host).filter_by(id=project.host_id).first()
        if project.host_id
        else None
    )
    from app.services.deploy_service import validate_restart_ocp_cluster_install

    err = validate_restart_ocp_cluster_install(project, host, topology, cluster)
    if err:
        raise HTTPException(status_code=400, detail=err)

    from app.services.ocp.pull_through_registry import (
        check_pull_through_registry_for_project,
    )

    ptr_err = check_pull_through_registry_for_project(
        db, project, topology, cluster_key=cluster
    )
    if ptr_err:
        raise HTTPException(status_code=400, detail=ptr_err)

    from app.core.redis import enqueue_job, set_progress
    from app.services.deploy_service import (
        _cluster_install_log_text,
        _prepare_ocp_install_restart,
    )
    from app.services.ocp.ops_pod_install import cluster_needs_post_boot_restart

    log = _cluster_install_log_text(host, project.id, topology, cluster)
    post_boot = cluster_needs_post_boot_restart(project, topology, cluster, log)
    set_progress(
        f"ocp-restart-post-boot:{project_id}:{cluster}",
        {"post_boot": post_boot},
        ttl=3600,
    )
    install_started_at = _prepare_ocp_install_restart(db, project, cluster)

    from app.workers.jobs import job_restart_ocp_install_bg

    enqueue_job(
        job_restart_ocp_install_bg,
        project_id,
        cluster,
        project_id=project_id,
        job_timeout=3600,
    )
    return {
        "status": "restarting",
        "cluster": cluster,
        "install_started_at": install_started_at,
    }


@router.post(
    "/{project_id}/ocp/cancel-install",
    responses={400: {}, 403: {}, 404: {}, 409: {}},
)
def cancel_ocp_install(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    cluster: str,
):
    """Cancel an in-flight ops-pod OCP install for one cluster (async via RQ)."""
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if project.state not in {"active", "stopped"}:
        raise HTTPException(
            status_code=409,
            detail=f"Project is {project.state}, cannot cancel install",
        )

    topology = project.deployed_topology or project.topology or {}
    host = (
        db.query(Host).filter_by(id=project.host_id).first()
        if project.host_id
        else None
    )
    from app.services.deploy_service import (
        _mark_ocp_install_cancel_pending,
        validate_cancel_ocp_cluster_install,
    )

    err = validate_cancel_ocp_cluster_install(project, host, topology, cluster)
    if err:
        raise HTTPException(status_code=400, detail=err)

    _mark_ocp_install_cancel_pending(project_id, cluster)

    from app.core.redis import enqueue_job
    from app.workers.jobs import job_cancel_ocp_install_bg

    enqueue_job(
        job_cancel_ocp_install_bg,
        project_id,
        cluster,
        project_id=project_id,
        job_timeout=300,
    )
    return {"status": "cancelling", "cluster": cluster}


def _owned_project_or_404(project_id: str, user: User, db: Session) -> Project:
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    return project


@router.get("/{project_id}/clusters", responses={403: {}, 404: {}})
def list_project_clusters(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """List nested OCP clusters and kubeconfig availability for local oc tunnels."""
    from app.services.ocp.api_tunnel import list_cluster_access

    project = _owned_project_or_404(project_id, user, db)
    return [
        {
            "id": c.id,
            "name": c.name,
            "api_vip": c.api_vip,
            "base_domain": c.base_domain,
            "kubeconfig_available": c.kubeconfig_available,
            "tls_server_name": c.tls_server_name,
            "route_hostname": c.route_hostname,
            "api_tunnel_path": (
                f"/api/v1/projects/{project.id}/clusters/{c.id}/api-tunnel"
            ),
        }
        for c in list_cluster_access(project)
    ]


@router.get(
    "/{project_id}/clusters/{cluster_id}/kubeconfig",
    responses={403: {}, 404: {}},
)
def get_cluster_kubeconfig(
    project_id: str,
    cluster_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Download the harvested kubeconfig for one nested OCP cluster.

    Returns the raw in-cluster server URL (not rewritten). The ``troshka-oc``
    CLI rewrites to localhost after opening the API tunnel. Showroom terminal
    kubeconfigs are injected separately and are unaffected.
    """
    from app.services.ocp.api_tunnel import get_cluster_access

    project = _owned_project_or_404(project_id, user, db)
    cluster = get_cluster_access(project, cluster_id)
    if not cluster or not cluster.kubeconfig:
        raise HTTPException(
            status_code=404,
            detail=f"Kubeconfig not found for cluster {cluster_id}",
        )
    filename = f"kubeconfig-{cluster.name}.yaml"
    return Response(
        content=cluster.kubeconfig,
        media_type="application/x-yaml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{project_id}/kubeconfigs", responses={403: {}, 404: {}})
def list_kubeconfigs(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """List available kubeconfigs for a project's recerted VMs."""
    project = _owned_project_or_404(project_id, user, db)
    topo = project.deployed_topology or project.topology or {}
    configs = []
    for node in topo.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        data = node.get("data", {})
        if data.get("ocpKubeconfig"):
            configs.append(
                {
                    "vm_name": data.get("label") or data.get("name", "vm"),
                    "vm_id": node["id"],
                }
            )
    return configs


def _find_kubeconfig_content(topo: dict, vm: str | None) -> str | None:
    """Search topology nodes for a kubeconfig matching the given VM name."""
    for node in topo.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        data = node.get("data", {})
        name = data.get("label") or data.get("name", "")
        if vm and name != vm:
            continue
        if data.get("ocpKubeconfig"):
            return data["ocpKubeconfig"]
    return None


@router.get("/{project_id}/kubeconfig", responses={403: {}, 404: {}})
def get_kubeconfig(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    vm: str | None = None,
):
    """Download kubeconfig for a project's OCP cluster.

    Reads from the deployed_topology node data (stored during recert).
    Optional ?vm=name to get a specific VM's kubeconfig.
    """
    project = _owned_project_or_404(project_id, user, db)

    topo = project.deployed_topology or project.topology or {}
    kc_content = _find_kubeconfig_content(topo, vm)
    if not kc_content:
        raise HTTPException(
            status_code=404,
            detail=f"Kubeconfig not found for {vm or 'default'}",
        )

    filename = f"kubeconfig-{vm}.yaml" if vm else "kubeconfig.yaml"
    return Response(
        content=kc_content,
        media_type="application/x-yaml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _apply_project_budget_policy(db, project, user, fields):
    if "budget_usd" not in fields:
        return
    from app.schemas.quota import Limits
    from app.services.quota_policy import set_limits

    set_limits(
        db,
        user,
        "project",
        project.id,
        Limits(spending_usd=fields.pop("budget_usd")),
        datetime.datetime.now(datetime.UTC),
    )


def _recompute_auto_stop_timer(project, fields):
    """Recompute auto-stop expiry when auto_stop_minutes changes."""
    if fields["auto_stop_minutes"] is None:
        project.auto_stop_started_at = None
        project.auto_stop_expires_at = None
        project.auto_stop_warned = False
        return
    now = datetime.datetime.now(datetime.UTC)
    if not project.auto_stop_started_at and project.state == "active":
        project.auto_stop_started_at = now
    if project.auto_stop_started_at:
        project.auto_stop_expires_at = (
            project.auto_stop_started_at
            + datetime.timedelta(minutes=project.auto_stop_minutes or 0)
        )
    project.auto_stop_warned = False


def _recompute_auto_delete_timer(project, fields):
    """Recompute auto-delete expiry when auto_delete_minutes changes."""
    if fields["auto_delete_minutes"] is None:
        project.auto_delete_started_at = None
        project.lifetime_expires_at = None
        project.auto_delete_warned = False
        return
    now = datetime.datetime.now(datetime.UTC)
    if not project.auto_delete_started_at and project.state != "draft":
        project.auto_delete_started_at = now
    if project.auto_delete_started_at:
        project.lifetime_expires_at = (
            project.auto_delete_started_at
            + datetime.timedelta(minutes=project.auto_delete_minutes or 0)
        )
    project.auto_delete_warned = False


def _apply_topology_update_fields(db, project, project_id, previous_topology, topo):
    """Heal/preserve/strip topology fields on project update, then assign."""
    from app.services.ocp.cluster_topology_heal import heal_cluster_topology

    topo = heal_cluster_topology(
        copy.deepcopy(topo),
        deployed_clusters=(project.deployed_topology or {}).get("clusters") or [],
    )
    _preserve_topology_import_metadata(previous_topology, topo)
    _preserve_deferred_worker_join_flags(project, topo)
    _enforce_single_bastion_browser(topo)
    for ext_ip in topo.get("externalIps", []):
        ext_ip.pop("ip", None)
        ext_ip.pop("_private_ip", None)
        ext_ip.pop("_transit_port_map", None)
        ext_ip.pop("state", None)
    _strip_topology_runtime_node_fields(topo)
    _apply_eip_runtime_to_topology(db, project_id, topo.get("externalIps", []))
    _sync_showroom_topology_on_save(db, project, topo)
    project.topology = topo


def _reject_unsupported_hibernate(
    db: Session, project: Project, off_action: str | None
) -> None:
    """Raise 409 hibernate_unsupported if off_action=hibernate on a host that
    can't support it (KubeVirt has no managed-save equivalent). Draft projects
    with no host yet are allowed to pick hibernate speculatively."""
    if off_action != "hibernate" or not project.host_id:
        return
    host = db.query(Host).filter_by(id=project.host_id).first()
    if host and not supports_hibernate(host):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "hibernate_unsupported",
                "message": "Hibernate is not supported on this host type",
            },
        )


@router.patch(
    "/{project_id}",
    response_model=ProjectResponse,
    responses={400: {}, 403: {}, 404: {}, 409: {}, 507: {}},
)
def update_project(
    project_id: str,
    body: ProjectUpdate,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    from app.services.quota_cleanup import guard_pending

    guard_pending(db, project, lock=True)
    fields = body.model_dump(exclude_unset=True)
    _apply_project_budget_policy(db, project, user, fields)
    if "topology" in fields:
        quota_operations.guard_topology_edit(db, project)
    _reject_unsupported_hibernate(db, project, fields.get("off_action"))
    previous_topology = (
        copy.deepcopy(project.topology or {}) if "topology" in fields else {}
    )
    for field, value in fields.items():
        setattr(project, field, value)

    if "auto_stop_minutes" in fields:
        _recompute_auto_stop_timer(project, fields)
    if "auto_delete_minutes" in fields:
        _recompute_auto_delete_timer(project, fields)

    if "clock_target" in fields and project.state == "active":
        from app.services.clock_service import adjust_clocks_async

        adjust_clocks_async(project_id)

    if "topology" in fields:
        _apply_topology_update_fields(
            db, project, project_id, previous_topology, project.topology or {}
        )

    db.commit()
    db.refresh(project)
    if "topology" in fields:
        notify_project(
            project_id,
            {
                "type": "topology-update",
                "topology": _client_topology_snapshot(project, db=db),
            },
        )
    return _project_response_dict(project, db=db)


class ExtendTimerRequest(PydanticBaseModel):
    timer: str  # "auto_stop" or "auto_delete"
    add_minutes: int


@router.post("/{project_id}/extend-timer", responses={400: {}, 403: {}, 404: {}})
def extend_timer(
    project_id: str,
    body: ExtendTimerRequest,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    if body.timer == "auto_stop":
        if not project.auto_stop_expires_at:
            raise HTTPException(status_code=400, detail="Auto-stop timer is not active")
        project.auto_stop_expires_at += datetime.timedelta(minutes=body.add_minutes)
        project.auto_stop_warned = False
    elif body.timer == "auto_delete":
        if not project.lifetime_expires_at:
            raise HTTPException(
                status_code=400, detail="Auto-delete timer is not active"
            )
        project.lifetime_expires_at += datetime.timedelta(minutes=body.add_minutes)
        project.auto_delete_warned = False
    else:
        raise HTTPException(
            status_code=400, detail="timer must be 'auto_stop' or 'auto_delete'"
        )

    db.commit()
    db.refresh(project)
    return _project_response_dict(project, db=db)


def _validate_bmc_network(topology: dict):
    """Raise if a BMC network exists but has no connected VMs.

    Skipped for bastionless (pod) OCP installs: the in-cluster ops pod is the
    BMC provisioner (it attaches to the BMC network and drives redfish via the
    host's virtual BMC), so no data-plane VM needs to be on the BMC network.
    Only genuine pod-install OCP projects (clusters present + install_via==pod)
    are skipped; a non-OCP BMC network still requires a connected provisioner.
    """
    from app.services.deploy_service import _should_use_ops_pod

    if _should_use_ops_pod(topology):
        return
    bmc_network = None
    for node in topology.get("nodes", []):
        if (
            node.get("type") == "networkNode"
            and node.get("data", {}).get("networkType") == "bmc"
        ):
            bmc_network = node
            break
    if not bmc_network:
        return
    bmc_edges = [
        e
        for e in topology.get("edges", [])
        if e.get("source") == bmc_network["id"] or e.get("target") == bmc_network["id"]
    ]
    if not bmc_edges:
        raise HTTPException(
            status_code=400,
            detail="BMC network requires at least one connected VM to act as a provisioner",
        )


def _validate_deploy_pool_and_host(db, user, storage_pool_id, host_id):
    """Validate admin-specified pool and host for deployment."""
    if (storage_pool_id or host_id) and user.role != "admin":
        raise HTTPException(
            status_code=403, detail="Only admins can select a storage pool or host"
        )
    if storage_pool_id:
        from app.models.storage_pool import StoragePool

        pool = db.get(StoragePool, storage_pool_id)
        if not pool:
            raise HTTPException(status_code=404, detail="Storage pool not found")
        if pool.mode.startswith("shared") and pool.status != "available":
            raise HTTPException(
                status_code=400, detail=f"Pool is not available (status: {pool.status})"
            )
    if host_id:
        from app.models.host import Host as _Host

        target_host = db.query(_Host).filter_by(id=host_id).first()
        if not target_host:
            raise HTTPException(status_code=404, detail="Host not found")
        if target_host.state != "active" or target_host.agent_status != "connected":
            raise HTTPException(
                status_code=400,
                detail=f"Host is not available (state={target_host.state}, agent={target_host.agent_status})",
            )


def _setup_multi_host_placement(project, result, db):
    """Configure project for multi-host deployment."""
    project.state = "deploying"
    project.mesh_network_host_id = result["network_host_id"]
    project.host_id = result["network_host_id"]  # backward compat
    project.vni_map = result["vni_map"]
    # Flatten {host_id: [vm_ids]} -> {vm_id: host_id}
    flat = {}
    for hid, vm_ids in result["host_assignments"].items():
        for vid in vm_ids:
            flat[vid] = hid
    project.host_assignments = flat
    db.commit()
    logger.info(
        "Deploy %s: multi-host placement across %d hosts",
        project.id[:8],
        len(result["host_assignments"]),
    )


def _check_single_host_disk(project, result, db):
    """Check disk usage on single-host deployment target."""
    from app.services.troshkad_client import check_disk_usage

    host = db.query(Host).filter_by(id=result["host_id"]).first()
    if not host or not host.ip_address:
        return
    try:
        disk = check_disk_usage(host)
        if not disk:
            return
        logger.info(
            "Deploy %s: disk check — %s%% used, %.1f GB free",
            project.id[:8],
            disk["used_pct"],
            disk["free_bytes"] / (1024**3),
        )
        if disk["used_pct"] >= 90:
            free_gb = disk["free_bytes"] / (1024**3)
            project.state = "draft"
            db.commit()
            raise HTTPException(
                status_code=507,
                detail=f"Host storage is {disk['used_pct']}% full ({free_gb:.1f} GB free). Free space or resize the volume before deploying.",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(
            "Deploy %s: disk check failed (non-fatal): %s", project.id[:8], e
        )


def _collect_deploy_topology_errors(topology) -> list:
    from app.services.deploy_topology import (
        validate_showroom_topology,
        validate_topology_ips,
        validate_topology_names,
        validate_vm_network_connections,
    )

    return (
        validate_topology_names(topology)
        + validate_topology_ips(topology)
        + validate_showroom_topology(topology)
        + validate_vm_network_connections(topology)
    )


def _has_deployable_workloads(db, project, host_id, reqs):
    if reqs["vm_count"]:
        return True
    from app.models.host import Host
    from app.services.quota_accounting import quotas_enabled

    host = db.get(Host, host_id) if host_id else None
    return bool(
        quotas_enabled()
        and host
        and host.host_type == "kubevirt-cluster"
        and reqs["container_count"]
    )


def _persist_placement_and_enqueue(
    project, result, _project_id: str, db, quota_operation_id=None
) -> dict:
    if result.get("multi_host"):
        _setup_multi_host_placement(project, result, db)
    else:
        _check_single_host_disk(project, result, db)
        project.vni_map = result.get("vni_map")
        db.commit()

    from app.core.redis import enqueue_job

    quota_kwargs = (
        {"quota_operation_id": quota_operation_id} if quota_operation_id else {}
    )
    from app.core.redis import DEPLOY_JOB_TIMEOUT
    from app.services.native_deployment_preflight import prepare_dispatch

    attempt_id = prepare_dispatch(db, project)

    enqueue_job(
        deploy_project_async,
        project.id,
        project_id=project.id,
        job_timeout=DEPLOY_JOB_TIMEOUT,
        native_attempt_id=attempt_id,
        **quota_kwargs,
    )

    if result.get("multi_host"):
        return {
            "status": "deploying",
            "multi_host": True,
            "host_count": len(result["host_assignments"]),
            "network_host_id": result["network_host_id"],
        }
    return {
        "status": "deploying",
        "host_id": result["host_id"],
        "host_ip": result["host_ip"],
        "requirements": result["requirements"],
    }


@router.post(
    "/{project_id}/deploy",
    responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def deploy_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    storage_pool_id: str | None = None,
    host_id: str | None = None,
    provider_id: str | None = None,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    from app.services.access_window import require_owner_access_window

    require_owner_access_window(db, project, action="deploy")
    if project.state != "draft":
        raise HTTPException(
            status_code=409, detail=f"Project is {project.state}, not draft"
        )
    if not project.topology:
        raise HTTPException(status_code=400, detail="Project has no topology")

    from app.services.deploy_topology import inject_showroom_gateway_port_forwards

    topology = copy.deepcopy(project.topology)
    inject_showroom_gateway_port_forwards(
        topology, project.vni_map or {}, _resolve_provider_type(project)
    )

    topo_errors = _collect_deploy_topology_errors(topology)
    if topo_errors:
        raise HTTPException(
            status_code=400,
            detail="Topology has errors: " + "; ".join(topo_errors),
        )

    reqs = calculate_project_requirements(project.topology)
    if not _has_deployable_workloads(db, project, host_id, reqs):
        raise HTTPException(status_code=400, detail="Project has no VMs")

    _validate_bmc_network(project.topology or {})
    _check_library_items_ready(project.topology, db)
    _validate_deploy_pool_and_host(db, user, storage_pool_id, host_id)

    from app.services.ocp.pull_through_registry import (
        check_pull_through_registry_for_project,
    )

    ptr_err = check_pull_through_registry_for_project(db, project, topology)
    if ptr_err:
        raise HTTPException(status_code=400, detail=ptr_err)

    if provider_id and not project.provider_id:
        project.provider_id = provider_id
        db.commit()

    operation_id = quota_operations.prepare(db, project, "deploy", host_id=host_id)
    db.commit()

    quota_kwargs = {"quota_operation_id": operation_id} if operation_id else {}
    try:
        result = place_project(
            db,
            project,
            storage_pool_id=storage_pool_id,
            host_id=host_id,
            **quota_kwargs,
        )
    except quota_operations.AccountingUnavailable as error:
        raise quota_operations._http_denial(error) from error
    if "error" in result:
        raise HTTPException(status_code=503, detail=result["error"])

    return _persist_placement_and_enqueue(project, result, project_id, db, operation_id)


@router.post("/{project_id}/stop", responses={403: {}, 404: {}, 409: {}})
def stop_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if project.state != "active":
        raise HTTPException(
            status_code=409, detail=f"Project is {project.state}, not active"
        )

    # Fail fast on hibernate/kubevirt rather than enqueue a stop that can
    # never complete and leave the project stuck in "stopping".
    _reject_unsupported_hibernate(db, project, project.off_action)

    from app.services.quota_enforcement import reconcile_worker, request_native_stop

    action_id = request_native_stop(db, project, project.off_action or "stop")
    project.state = "stopping"
    db.commit()
    notify_project(
        project_id, {"type": "project-state", "state": "stopping", "deploy_error": None}
    )

    from app.core.redis import enqueue_job

    if action_id:
        enqueue_job(reconcile_worker, action_id)
    else:
        enqueue_job(stop_project_async, project.id, project_id=project.id)

    return {"status": "stopping"}


_wipe_status: dict[str, dict] = {}


def _ensure_kubevirt_vm_pod(core_api, custom_api, namespace, kv_name):
    """Start a KubeVirt VM if needed and return its pod name, or None on timeout."""
    from app.services.providers.kubevirt import wait_virt_launcher_compute_ready

    pods = core_api.list_namespaced_pod(
        namespace=namespace,
        label_selector=f"vm.kubevirt.io/name={kv_name}",
    )
    if pods.items:  # type: ignore[union-attr]
        pod_name = wait_virt_launcher_compute_ready(
            core_api, namespace, kv_name, timeout=30
        )
        if pod_name:
            return pod_name

    _patch_kv_run_strategy(custom_api, namespace, kv_name, "Always")
    return wait_virt_launcher_compute_ready(core_api, namespace, kv_name, timeout=120)


def _stop_kubevirt_vm_and_wait(custom_api, core_api, namespace, kv_name, pod_name):
    """Stop a KubeVirt VM and wait for its pod to terminate."""
    try:
        _patch_kv_run_strategy(custom_api, namespace, kv_name, "Halted")
    except Exception:
        pass
    try:
        custom_api.delete_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachineinstances",
            name=kv_name,
        )
    except Exception:
        pass
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            core_api.read_namespaced_pod(pod_name, namespace)
            time.sleep(3)
        except Exception:
            return


def _do_kubevirt_wipe(
    creds, namespace, kv_name, vol_name, disk_path, project_id, vm_id, wipe_key, restart
):
    from kubernetes import client as k8s_client

    from app.services.providers.kubevirt import wipe_boot_disk_in_virt_launcher

    config = k8s_client.Configuration()
    config.host = creds["api_url"]
    config.api_key = {"authorization": f"Bearer {creds['token']}"}
    config.verify_ssl = creds.get("verify_ssl", False)
    api_client = k8s_client.ApiClient(config)
    custom_api = k8s_client.CustomObjectsApi(api_client)
    core_api = k8s_client.CoreV1Api(api_client)

    pod_name = _ensure_kubevirt_vm_pod(core_api, custom_api, namespace, kv_name)
    if not pod_name:
        logger.error("Timed out waiting for VM %s to start for wipe", kv_name)
        _wipe_status[wipe_key] = {"status": "error", "detail": "VM failed to start"}
        return

    try:
        wipe_boot_disk_in_virt_launcher(core_api, namespace, pod_name, disk_path)
    except Exception:
        logger.exception("Failed to wipe disk %s on %s", vol_name, kv_name)
        _wipe_status[wipe_key] = {"status": "error", "detail": "dd failed"}
        return

    _stop_kubevirt_vm_and_wait(custom_api, core_api, namespace, kv_name, pod_name)

    if restart:
        try:
            _patch_kv_run_strategy(custom_api, namespace, kv_name, "Always")
        except Exception as e:
            logger.warning("Failed to restart VM after wipe: %s", e)
            _wipe_status[wipe_key] = {
                "status": "error",
                "detail": "Disk wiped, but VM restart failed",
            }
            return

    _wipe_status[wipe_key] = {"status": "done"}
    notify_project(
        project_id,
        {
            "type": "vm-state",
            "states": {vm_id: "stopped" if not restart else "running"},
            "progress": {},
        },
    )


def _wipe_disk_kubevirt(project, host, vm_id, disk_node_id, restart, db):
    """Wipe a disk on a KubeVirt VM by exec'ing dd into the virt-launcher."""
    import threading

    from app.models.provider import Provider

    provider = db.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)

    creds = provider.get_credentials()
    project_id = project.id
    namespace = _kubevirt_project_ns(provider, project_id)
    kv_name = f"troshka-vm-{vm_id[:8]}"
    vol_name = f"disk-{disk_node_id[:8]}"
    disk_path = f"/var/run/kubevirt-private/vmi-disks/{vol_name}/disk.img"

    wipe_key = f"{project_id}:{vm_id}:{disk_node_id}"
    _wipe_status[wipe_key] = {"status": "wiping"}

    threading.Thread(
        target=_do_kubevirt_wipe,
        args=(
            creds,
            namespace,
            kv_name,
            vol_name,
            disk_path,
            project_id,
            vm_id,
            wipe_key,
            restart,
        ),
        daemon=True,
    ).start()
    return {"status": "wiping"}


def _force_stop_kubevirt_vms(host, project_id, vms, db):
    """Force-stop all VMs on a KubeVirt cluster."""
    from app.models.provider import Provider

    provider = db.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return
    custom_api, _, _ = _get_k8s_clients_for_kubevirt(provider)
    namespace = _kubevirt_project_ns(provider, project_id)
    for vm in vms:
        kv_name = f"troshka-vm-{vm['id'][:8]}"
        try:
            _patch_kv_run_strategy(custom_api, namespace, kv_name, "Halted")
        except Exception as e:
            logger.warning("Failed to force-stop KubeVirt VM %s: %s", kv_name, e)


def _force_stop_troshkad_vms(host, project_id, vms):
    """Force-stop all VMs via troshkad."""
    if not host.ip_address:
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)
    for vm in vms:
        dom = _domain_name(project_id, vm["id"])
        try:
            job_id = start_job(host, "/vms/force-off", {"domain_name": dom})
            wait_for_job(host, job_id, timeout=30, poll_interval=2)
        except TroshkadError:
            logger.warning("Failed to force-stop VM %s", dom)  # NOSONAR


@router.post("/{project_id}/force-stop", responses={403: {}, 404: {}, 503: {}})
def force_stop_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    host = db.query(Host).filter_by(id=project.host_id).first()
    if not host:
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)

    from app.services.quota_enforcement import reconcile_worker, request_native_stop

    action_id = request_native_stop(db, project)
    if action_id:
        from app.core.redis import enqueue_job

        project.state = "stopping"
        db.commit()
        notify_project(
            project_id,
            {"type": "project-state", "state": "stopping", "deploy_error": None},
        )
        enqueue_job(reconcile_worker, action_id)
        return {"status": "stopping"}

    topo = project.deployed_topology or project.topology or {}
    vms = [n for n in topo.get("nodes", []) if n.get("type") == "vmNode"]

    if host.host_type == "kubevirt-cluster":
        _force_stop_kubevirt_vms(host, project_id, vms, db)
    else:
        _force_stop_troshkad_vms(host, project_id, vms)

    project.state = "stopped"
    db.commit()
    notify_project(
        project_id, {"type": "project-state", "state": "stopped", "deploy_error": None}
    )
    return {"status": "stopped"}


@router.post("/{project_id}/start", responses={403: {}, 404: {}, 409: {}})
def start_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    from app.services.access_window import require_owner_access_window

    require_owner_access_window(db, project, action="start")
    if project.state not in ("stopped", "error"):
        raise HTTPException(
            status_code=409, detail=f"Project is {project.state}, not stopped"
        )

    operation_id = quota_operations.prepare(db, project, "start")
    project.state = "starting"
    project.deploy_started_at = datetime.datetime.now(datetime.UTC)
    db.commit()
    notify_project(
        project_id, {"type": "project-state", "state": "starting", "deploy_error": None}
    )

    from app.core.redis import enqueue_job

    if operation_id:
        enqueue_job(
            start_project_async,
            project.id,
            project_id=project.id,
            quota_operation_id=operation_id,
        )
    else:
        enqueue_job(start_project_async, project.id, project_id=project.id)

    return {"status": "starting"}


def _get_project_and_host(
    project_id: str, user: User, db: Session, check_disk: bool = False
):
    """Helper to load project + host with auth and state checks."""
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if project.state not in ("active", "stopped"):
        raise HTTPException(
            status_code=409, detail=f"Project is {project.state}, VMs not accessible"
        )
    host = db.query(Host).filter_by(id=project.host_id).first()
    if not host:
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)
    if host.host_type != "kubevirt-cluster" and (
        not host.private_key or not host.ip_address
    ):
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)
    if check_disk and host.host_type != "kubevirt-cluster":
        from app.services.troshkad_client import check_disk_usage

        disk = check_disk_usage(host)
        if disk and disk["used_pct"] >= 90:
            free_gb = disk["free_bytes"] / (1024**3)
            raise HTTPException(
                status_code=507,
                detail=f"Host storage is {disk['used_pct']}% full ({free_gb:.1f} GB free). Free space or resize the volume.",
            )
    return project, host


def _touch_metering(db: Session, project: Project) -> None:
    from app.services.metering_service import touch_metering

    touch_metering(db, project)


def _set_redeploy_progress(dom: str, data: dict):
    from app.core.redis import set_progress

    set_progress(f"redeploy:{dom}", data)


def _get_redeploy_progress(dom: str) -> dict | None:
    from app.core.redis import get_progress

    return get_progress(f"redeploy:{dom}")


def _delete_redeploy_progress(dom: str):
    from app.core.redis import delete_progress

    delete_progress(f"redeploy:{dom}")


# Legacy compatibility — ws_pubsub imports this
_redeploy_progress: dict[str, dict] = {}


def _enforce_single_bastion_browser(topology: dict):
    """Ensure at most one VM has configureBastionBrowser enabled."""
    if not topology or not isinstance(topology, dict):
        return
    count = sum(
        1
        for n in topology.get("nodes", [])
        if n.get("type") == "vmNode"
        and n.get("data", {}).get("configureBastionBrowser")
    )
    if count > 1:
        raise HTTPException(
            status_code=400,
            detail="Only one VM can have 'Configure bastion browser' enabled per project",
        )


def _check_library_items_ready(topology: dict, db: Session):
    """Ensure all referenced library items are in 'ready' state."""
    from app.models.library import LibraryItem

    for node in topology.get("nodes", []):
        if node.get("type") == "storageNode":
            lib_id = node.get("data", {}).get("libraryItemId")
            if lib_id:
                lib_item = db.query(LibraryItem).filter_by(id=lib_id).first()
                if not lib_item:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Library item not found for '{node['data'].get('name', 'storage')}'",
                    )
                if lib_item.state != "ready":
                    raise HTTPException(
                        status_code=400,
                        detail=f"'{lib_item.name}' is still {lib_item.state}. Wait for it to finish.",
                    )


def _domain_name(project_id: str, vm_id: str) -> str:
    from app.services.deploy_topology import _vm_domain_name

    return _vm_domain_name(project_id, vm_id)


def _build_destroy_context(project) -> dict:
    """Build the context dict needed by destroy_project_sync."""
    import copy

    return {
        "project_id": project.id,
        "host_id": project.host_id,
        "vni_map": copy.deepcopy(project.vni_map or {}),
        "topology": copy.deepcopy(project.deployed_topology or project.topology or {}),
        "dns_provider_id": project.dns_provider_id,
        "domain": project.domain,
    }


@router.get("/{project_id}/vm-states", responses={403: {}, 404: {}})
def get_all_vm_states(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Get actual running state of all VMs from libvirt."""
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if not project.host_id:
        return {"states": {}}

    # Return display states from the background poller when available
    # (avoids blocking troshkad calls on every browser poll)
    from app.services.ws_pubsub import get_display_vm_states

    # Always return cached states from the background poller.
    # The poller is the single source of truth — no direct troshkad
    # calls from REST to avoid racing with the WS poller.
    cached = get_display_vm_states(project_id)
    if cached:
        return cached
    return {"states": {}, "container_states": {}, "progress": {}}


def _resume_if_paused(db, project, host, project_id: str, vm_id: str) -> dict | None:
    """If the VM is currently paused, unpause it instead of a cold start.

    Returns the route response dict when handled, else ``None`` to fall
    through to the normal start flow (stopped/hibernated VMs still cold-boot).
    """
    from app.services.ws_pubsub import get_cached_vm_states

    cached = get_cached_vm_states(project_id) or {}
    if cached.get("states", {}).get(vm_id) != "paused":
        return None
    try:
        unpause_vm_on_host(host, project_id, vm_id)
    except Exception as e:
        logger.exception("Failed to unpause VM %s: %s", sanitize_log(vm_id), e)
        return {"action": "start", "success": False}
    notify_project(
        project_id, {"type": "vm-state", "states": {vm_id: "running"}, "progress": {}}
    )
    _touch_metering(db, project)
    return {"action": "start", "success": True}


@router.post(
    "/{project_id}/vms/{vm_id}/start",
    responses={403: {}, 404: {}, 409: {}, 500: {}, 503: {}, 507: {}},
)
def start_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    quota_operations.deny_unsupported("Individual VM start (use project start)")
    project, host = _get_project_and_host(project_id, user, db)

    resumed = _resume_if_paused(db, project, host, project_id, vm_id)
    if resumed is not None:
        return resumed

    # KubeVirt native: patch VM running state via K8s API
    if host.host_type == "kubevirt-cluster":
        from app.models.provider import Provider

        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if provider:
            custom_api, _, _ = _get_k8s_clients_for_kubevirt(provider)
            kv_name = f"troshka-vm-{vm_id[:8]}"
            namespace = _kubevirt_project_ns(provider, project_id)
            try:
                # Clear a stale/stuck VMI (e.g. a ghost-record SyncFailed left by
                # an incomplete prior stop) so virt-handler rebuilds a clean
                # domain instead of looping — then ensure the VM runs.
                _kv_clear_stuck_vmi(custom_api, namespace, kv_name)
                _patch_kv_run_strategy(custom_api, namespace, kv_name, "Always")
            except Exception as e:
                raise HTTPException(500, f"Failed to start VM: {e}")
        if project.state == "stopped":
            project.state = "active"
            db.commit()
        _touch_metering(db, project)
        return {"action": "start", "success": True}

    if project.state in ("stopped", "starting"):
        project.state = "starting"
        db.commit()
        p_id = project.id
        h_id = host.id
        target_vm_id = vm_id

        notify_project(
            project_id,
            {"type": "vm-state", "states": {vm_id: "starting"}, "progress": {}},
        )
        from app.core.redis import enqueue_job
        from app.workers.jobs import job_start_infra_then_vm

        enqueue_job(
            job_start_infra_then_vm,
            p_id,
            h_id,
            target_vm_id,
            project_id=p_id,
            host_id=h_id,
        )
        return {"action": "start", "success": True, "starting_project": True}

    # Start VM in background — re-cache images if needed, then virsh start
    notify_project(
        project_id, {"type": "vm-state", "states": {vm_id: "starting"}, "progress": {}}
    )

    p_id = project.id
    h_id = host.id

    from app.core.redis import enqueue_job
    from app.workers.jobs import job_cache_and_start_vm

    enqueue_job(
        job_cache_and_start_vm, p_id, h_id, vm_id, project_id=p_id, host_id=h_id
    )
    return {"action": "start", "success": True}


@router.post(
    "/{project_id}/vms/{vm_id}/stop",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def stop_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project, host = _get_project_and_host(project_id, user, db)

    # KubeVirt native: patch VM running state via K8s API
    if host.host_type == "kubevirt-cluster":
        from app.models.provider import Provider

        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if provider:
            custom_api, _, _ = _get_k8s_clients_for_kubevirt(provider)
            kv_name = f"troshka-vm-{vm_id[:8]}"
            namespace = _kubevirt_project_ns(provider, project_id)
            try:
                _patch_kv_run_strategy(custom_api, namespace, kv_name, "Halted")
                notify_project(
                    project_id,
                    {"type": "vm-state", "states": {vm_id: "stopped"}, "progress": {}},
                )
                _touch_metering(db, project)
                return {"action": "stop", "success": True}
            except Exception as e:
                logger.exception("Failed to stop KubeVirt VM %s: %s", kv_name, e)
                return {"action": "stop", "success": False}
        return {"action": "stop", "success": False}

    dom = _domain_name(project_id, vm_id)
    try:
        job_id = start_job(host, "/vms/stop", {"domain_name": dom})
        wait_for_job(host, job_id, timeout=60, poll_interval=2)
        notify_project(
            project_id,
            {"type": "vm-state", "states": {vm_id: "stopped"}, "progress": {}},
        )
        _touch_metering(db, project)
        return {"action": "stop", "success": True}
    except TroshkadError as e:
        logger.exception("Failed to stop VM %s: %s", dom, e)
        return {"action": "stop", "success": False}


@router.post(
    "/{project_id}/vms/{vm_id}/pause",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def pause_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Suspend a running VM in place — RAM retained, compute billing continues."""
    project, host = _get_project_and_host(project_id, user, db)
    try:
        pause_vm_on_host(host, project_id, vm_id)
    except Exception as e:
        logger.exception("Failed to pause VM %s: %s", sanitize_log(vm_id), e)
        return {"action": "pause", "success": False}
    notify_project(
        project_id, {"type": "vm-state", "states": {vm_id: "paused"}, "progress": {}}
    )
    _touch_metering(db, project)
    return {"action": "pause", "success": True}


@router.post(
    "/{project_id}/vms/{vm_id}/unpause",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def unpause_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Resume a VM previously paused via ``/pause``."""
    quota_operations.deny_unsupported("Individual VM resume (use project start)")
    project, host = _get_project_and_host(project_id, user, db)
    try:
        unpause_vm_on_host(host, project_id, vm_id)
    except Exception as e:
        logger.exception("Failed to unpause VM %s: %s", sanitize_log(vm_id), e)
        return {"action": "unpause", "success": False}
    notify_project(
        project_id, {"type": "vm-state", "states": {vm_id: "running"}, "progress": {}}
    )
    _touch_metering(db, project)
    return {"action": "unpause", "success": True}


@router.post(
    "/{project_id}/vms/{vm_id}/hibernate",
    responses={403: {}, 404: {}, 409: {}, 501: {}, 503: {}, 507: {}},
)
def hibernate_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Managed-save a running VM to disk, freeing host RAM — libvirt hosts only.

    ``virsh managedsave`` can take minutes on RAM-heavy VMs, so the actual
    save runs in a background job (RQ, or a daemon thread when Redis is
    unavailable) — this route only validates and enqueues, then returns
    immediately. The WS channel carries hibernating -> hibernated (or back
    to running on failure).
    """
    project, host = _get_project_and_host(project_id, user, db)
    if not supports_hibernate(host):
        raise HTTPException(
            status_code=501,
            detail={
                "code": HibernateUnsupported.code,
                "message": str(HibernateUnsupported()),
            },
        )
    notify_project(
        project_id,
        {"type": "vm-state", "states": {vm_id: "hibernating"}, "progress": {}},
    )
    p_id = project.id
    h_id = host.id

    from app.core.redis import enqueue_job
    from app.workers.jobs import job_hibernate_vm

    enqueue_job(job_hibernate_vm, p_id, h_id, vm_id, project_id=p_id, host_id=h_id)
    return {"action": "hibernate", "success": True}


@router.get(
    "/{project_id}/vms/{vm_id}/status",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def get_vm_status(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    _, host = _get_project_and_host(project_id, user, db)

    # KubeVirt native: read state from cached WS poller data
    if host.host_type == "kubevirt-cluster":
        from app.services.ws_pubsub import get_cached_vm_states

        cached = get_cached_vm_states(project_id)
        state = "unknown"
        if cached:
            state = cached.get("states", {}).get(vm_id, "unknown")
        return {"state": state, "boot_devs": []}

    dom = _domain_name(project_id, vm_id)
    vm_info = troshkad_get_vm_state(host, dom)
    return {"state": vm_info["state"], "boot_devs": vm_info.get("boot_devs", [])}


@router.post(
    "/{project_id}/vms/{vm_id}/forcestop",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def forcestop_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    _, host = _get_project_and_host(project_id, user, db)

    # KubeVirt native: stop VM + delete VMI for immediate shutdown
    if host.host_type == "kubevirt-cluster":
        from app.models.provider import Provider

        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if provider:
            custom_api, core_api, _ = _get_k8s_clients_for_kubevirt(provider)
            kv_name = f"troshka-vm-{vm_id[:8]}"
            namespace = _kubevirt_project_ns(provider, project_id)
            try:
                from app.services.providers.kubevirt import force_stop_kubevirt_vm

                force_stop_kubevirt_vm(custom_api, core_api, namespace, kv_name)
                notify_project(
                    project_id,
                    {"type": "vm-state", "states": {vm_id: "stopped"}, "progress": {}},
                )
                return {"action": "forcestop", "success": True}
            except Exception as e:
                logger.exception(
                    "Failed to force-stop KubeVirt VM %s: %s", sanitize_log(kv_name), e
                )
                return {"action": "forcestop", "success": False}
        return {"action": "forcestop", "success": False}

    dom = _domain_name(project_id, vm_id)
    try:
        job_id = start_job(host, "/vms/force-off", {"domain_name": dom})
        wait_for_job(host, job_id, timeout=30, poll_interval=2)
        notify_project(
            project_id,
            {"type": "vm-state", "states": {vm_id: "stopped"}, "progress": {}},
        )
        return {"action": "forcestop", "success": True}
    except TroshkadError as e:
        logger.exception("Failed to force-stop VM %s: %s", dom, e)
        return {"action": "forcestop", "success": False}


@router.post(
    "/{project_id}/vms/{vm_id}/restart",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def restart_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    quota_operations.deny_unsupported("Individual VM restart")
    _, host = _get_project_and_host(project_id, user, db)

    # KubeVirt native: ensure runStrategy Always, then delete VMI to restart
    if host.host_type == "kubevirt-cluster":
        from app.models.provider import Provider

        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if provider:
            custom_api, _, _ = _get_k8s_clients_for_kubevirt(provider)
            kv_name = f"troshka-vm-{vm_id[:8]}"
            namespace = _kubevirt_project_ns(provider, project_id)
            try:
                _patch_kv_run_strategy(custom_api, namespace, kv_name, "Always")
                custom_api.delete_namespaced_custom_object(
                    group=_KUBEVIRT_API,
                    version="v1",
                    namespace=namespace,
                    plural="virtualmachineinstances",
                    name=kv_name,
                )
                notify_project(
                    project_id,
                    {"type": "vm-state", "states": {vm_id: "running"}, "progress": {}},
                )
                return {"action": "restart", "success": True}
            except Exception as e:
                logger.exception("Failed to restart KubeVirt VM %s: %s", kv_name, e)
                return {"action": "restart", "success": False}
        return {"action": "restart", "success": False}

    dom = _domain_name(project_id, vm_id)
    try:
        job_id = start_job(host, "/vms/reboot", {"domain_name": dom})
        wait_for_job(host, job_id, timeout=60, poll_interval=2)
        notify_project(
            project_id,
            {"type": "vm-state", "states": {vm_id: "running"}, "progress": {}},
        )
        return {"action": "restart", "success": True}
    except TroshkadError as e:
        logger.exception("Failed to restart VM %s: %s", dom, e)
        return {"action": "restart", "success": False}


def _wait_wipe_job(host, job_id, timeout):
    """Require confirmed success before advancing a destructive disk operation."""
    job = wait_for_job(host, job_id, timeout=timeout, poll_interval=2)
    if job.get("status") != "completed":
        result = job.get("result") or {}
        detail = result.get("error") or job.get("error") or "Agent job did not complete"
        raise TroshkadError(detail)


def _wipe_disk_troshkad(project, host, vm_id, disk, restart, db) -> dict:
    """Wipe a single disk via troshkad; stop/start the VM around the wipe."""
    pool = _get_storage_pool_for_host(host, db)
    disk_path = _disk_path(
        project.id, vm_id, disk["node_id"], disk["format"], pool=pool
    )
    dom = _domain_name(project.id, vm_id)
    vm_info = troshkad_get_vm_state(host, dom)
    was_running = vm_info["state"] == "running"

    if was_running:
        try:
            job_id = start_job(host, "/vms/stop", {"domain_name": dom})
            _wait_wipe_job(host, job_id, timeout=120)
        except TroshkadError as e:
            raise HTTPException(
                status_code=409, detail=f"Failed to stop VM before wipe: {e}"
            ) from e

    wipe_params: dict = {"path": disk_path}
    if disk.get("format") == "qcow2":
        size_gb = disk.get("size_gb") or disk.get("size")
        if size_gb:
            wipe_params["size_gb"] = size_gb
            wipe_params["format"] = "qcow2"
    try:
        job_id = start_job(host, "/disks/wipe", wipe_params)
        _wait_wipe_job(host, job_id, timeout=60)
    except TroshkadError as e:
        logger.exception("Failed to wipe disk %s: %s", sanitize_log(disk_path), e)
        raise HTTPException(status_code=500, detail=f"Disk wipe failed: {e}") from e

    if restart or was_running:
        try:
            job_id = start_job(host, _VMS_START_PATH, {"domain_name": dom})
            _wait_wipe_job(host, job_id, timeout=120)
        except TroshkadError as e:
            logger.warning("VM start after wipe failed: %s", e)
            raise HTTPException(
                status_code=500, detail=f"Disk wiped, but VM restart failed: {e}"
            ) from e
    return {"status": "wiped"}


@router.post(
    "/{project_id}/vms/{vm_id}/disks/{disk_node_id}/wipe",
    responses={403: {}, 404: {}, 409: {}, 500: {}, 501: {}, 503: {}, 507: {}},
)
def wipe_disk(
    project_id: str,
    vm_id: str,
    disk_node_id: str,
    user: CurrentUser,
    db: DbSession,
    restart: bool = False,
):
    if restart:
        quota_operations.deny_unsupported("Disk wipe with automatic restart")
    project, host = _get_project_and_host(project_id, user, db)

    if host.host_type == "kubevirt-cluster":
        quota_operations.deny_unsupported(
            "Native disk wipe requires an admitted initial power-on"
        )

    topo = project.deployed_topology or project.topology or {}
    vm_node = next(
        (
            n
            for n in topo.get("nodes", [])
            if n["id"] == vm_id and n.get("type") == "vmNode"
        ),
        None,
    )
    if not vm_node:
        raise HTTPException(status_code=404, detail="VM not found in topology")

    disks = _find_vm_disks(vm_id, topo)
    disk = next((d for d in disks if d["node_id"] == disk_node_id), None)
    if not disk:
        raise HTTPException(status_code=404, detail="Disk not found on this VM")

    if host.host_type == "kubevirt-cluster":
        return _wipe_disk_kubevirt(project, host, vm_id, disk_node_id, restart, db)
    return _wipe_disk_troshkad(project, host, vm_id, disk, restart, db)


@router.get(
    "/{project_id}/vms/{vm_id}/disks/{disk_node_id}/wipe-status",
    responses={404: {}},
)
def wipe_disk_status(
    project_id: str,
    vm_id: str,
    disk_node_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project or (project.owner_id != user.id and user.role != "admin"):
        raise HTTPException(status_code=404)
    key = f"{project_id}:{vm_id}:{disk_node_id}"
    status = _wipe_status.get(key)
    if status and status.get("status") in ("done", "error"):
        _wipe_status.pop(key, None)
    return status or {"status": "unknown"}


def _topology_vm_data(project, vm_id: str) -> dict:
    """Return the topology node data dict for a VM, or {} if missing."""
    vm_node = next(
        (n for n in (project.topology or {}).get("nodes", []) if n["id"] == vm_id),
        None,
    )
    return vm_node.get("data", {}) if vm_node else {}


def _kubevirt_console_response(db, host, project, vm_id: str) -> dict:
    """Build the VNC / headless console payload for a kubevirt-cluster host."""
    kv_vm_name = f"troshka-vm-{vm_id[:8]}"
    from app.models.provider import Provider
    from app.services.providers import get_provider_driver
    from app.services.providers.kubevirt import kubevirt_vm_is_headless

    provider = db.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return {"error": _PROVIDER_NOT_FOUND}
    vm_data = _topology_vm_data(project, vm_id)
    if kubevirt_vm_is_headless(provider, project.id, vm_id, vm_data):
        return {
            "headless": True,
            "host_type": host.host_type,
            "message": "Headless Mode — VNC disabled; use serial exec for bootstrap",
        }
    driver = get_provider_driver(provider)
    cr_status = driver.get_project_status(provider, project.id)
    console_route = (
        cr_status.get("consoleRoute", "") if isinstance(cr_status, dict) else ""
    )
    if not console_route:
        return {"error": "Console not ready — VNC proxy route not yet available"}
    return {
        "ws_url": f"wss://{console_route}/{kv_vm_name}",
        "host_type": host.host_type,
    }


def _troshkad_console_response(host, project, vm_id: str) -> dict:
    """Build the JWT-proxied VNC console payload for a troshkad host."""
    dom = _domain_name(project.id, vm_id)
    console_info = troshkad_get_vm_console_info(host, dom) or {}
    if console_info.get("headless"):
        return {
            "headless": True,
            "host_type": host.host_type,
            "message": "Headless Mode — VNC disabled; use serial exec for bootstrap",
        }

    vnc_port = console_info.get("vnc_port")
    if vnc_port is None:
        vnc_port = troshkad_get_vnc_port(host, dom)
    if not vnc_port:
        return {"error": "VNC not available"}
    if not host.console_domain or not host.agent_token:
        return {"error": "Console proxy not configured for this host"}

    from app.services.console_dns import sign_console_jwt

    jwt = sign_console_jwt(dom, host.id, host.agent_token)
    return {
        "ws_url": f"wss://{host.console_domain}/ws/{jwt}",
        "host_type": host.host_type,
    }


@router.get(
    "/{project_id}/vms/{vm_id}/console",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def get_vm_console(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project, default_host = _get_project_and_host(project_id, user, db)

    if project.host_assignments and vm_id in project.host_assignments:
        target_host_id = project.host_assignments[vm_id]
        host = db.query(Host).filter_by(id=target_host_id).first()
        if not host:
            raise HTTPException(status_code=404, detail="Host not found for VM")
    else:
        host = default_host

    if host.host_type == "kubevirt-cluster":
        return _kubevirt_console_response(db, host, project, vm_id)
    return _troshkad_console_response(host, project, vm_id)


@router.get(
    "/{project_id}/vms/{vm_id}/ready",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def vm_ready(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Check if a VM is SSH-reachable via the exec API."""
    project, host = _get_project_and_host(project_id, user, db)
    if project.state not in ("active", "stopped", "deploying"):
        return {"ready": False, "reason": f"project is {project.state}"}
    if not host:
        return {"ready": False, "reason": "no host assigned"}

    vm_node = next(
        (n for n in (project.topology or {}).get("nodes", []) if n["id"] == vm_id),
        None,
    )
    if not vm_node:
        raise HTTPException(status_code=404, detail="VM not found")

    vm_ip = ""
    for nic in vm_node.get("data", {}).get("nics", []):
        if nic.get("ip"):
            vm_ip = nic["ip"]
            break

    password = vm_node.get("data", {}).get("ciCloudUserPassword", "")
    if not vm_ip:
        return {"ready": False, "reason": "no IP"}
    if not password:
        return {"ready": False, "reason": "no password"}

    try:
        job_id = start_job(
            host,
            "/vm/ssh-exec",
            {
                "project_id": project_id,
                "vm_ip": vm_ip,
                "username": "cloud-user",
                "password": password,
                "command": "echo ok",
                "timeout": 5,
            },
        )
        job = wait_for_job(host, job_id, timeout=15)
        if job["status"] == "completed":
            output = job.get("result", {}).get("output", "")
            return {"ready": "ok" in output, "vm_id": vm_id}
    except TroshkadError as e:
        return {"ready": False, "reason": str(e)}

    return {"ready": False, "reason": "exec failed"}


def _resolve_console_credentials(root_password, password, username, method_label):
    """Resolve console credentials. Returns (effective_user, effective_pass, error)."""
    effective_pass = root_password or password
    if not effective_pass:
        return None, None, f"{method_label}: no password available"
    effective_user = "root" if root_password else username
    return effective_user, effective_pass, None


def _try_kubevirt_method(
    m: str,
    provider,
    project_id: str,
    vm_id: str,
    vm_ip: str,
    username: str,
    password: str,
    root_password: str,
    command: str,
    timeout: int,
    serial_exec_type: str = "linux",
):
    """Try a single KubeVirt exec method. Returns (result, error_string | None)."""
    from app.services.providers.kubevirt import (
        kubevirt_exec_console,
        kubevirt_exec_guest_agent,
        kubevirt_exec_ssh,
        kubevirt_exec_vnc,
    )
    from app.services.providers.kubevirt_serial import kubevirt_exec_serial

    if m == "guest-agent":
        return (
            kubevirt_exec_guest_agent(provider, project_id, vm_id, command, timeout),
            None,
        )
    if m == "ssh":
        if not vm_ip or not password:
            return None, "ssh: no VM IP or credentials"
        return (
            kubevirt_exec_ssh(
                provider, project_id, vm_id, vm_ip, username, password, command, timeout
            ),
            None,
        )
    if m == "vnc":
        user_, pass_, err = _resolve_console_credentials(
            root_password, password, username, "vnc"
        )
        if err:
            return None, err
        return (
            kubevirt_exec_vnc(
                provider, project_id, vm_id, user_, pass_, command, timeout
            ),
            None,
        )
    if m in ("console", "serial"):
        if m == "serial":
            return (
                kubevirt_exec_serial(
                    provider,
                    project_id,
                    vm_id,
                    command,
                    timeout,
                    serial_exec_type=serial_exec_type,
                    username=username or "root",
                    password=password or root_password,
                ),
                None,
            )
        user_, pass_, err = _resolve_console_credentials(
            root_password, password, username, "console"
        )
        if err:
            return None, err
        return (
            kubevirt_exec_console(
                provider, project_id, vm_id, user_, pass_, command, timeout
            ),
            None,
        )
    return None, f"{m}: unknown method"


def _auto_exec_accepts(result: dict, method: str) -> bool:
    """Return True if auto mode should stop at this result (not try fallbacks)."""
    err = (result.get("error") or "").strip()
    output = (result.get("output") or "").strip()
    exit_code = result.get("exit_code")

    if method in ("ssh", "guest-agent"):
        if exit_code not in (None, 0):
            return False
        if err and not output:
            return False
        return True

    if method in ("console", "serial"):
        return bool(output) and not err

    return bool(output) or not err


def _auto_exec_failure_reason(result: dict, _method: str) -> str:
    err = (result.get("error") or "").strip()
    if err:
        return err
    exit_code = result.get("exit_code")
    if exit_code not in (None, 0):
        return f"exit {exit_code}"
    return "failed"


def _exec_kubevirt(
    provider,
    project_id: str,
    vm_id: str,
    methods: list,
    vm_ip: str,
    username: str,
    password: str,
    root_password: str,
    command: str,
    timeout: int,
    serial_exec_type: str = "linux",
):
    """Dispatch exec to a KubeVirt-hosted VM. Returns result dict or raises HTTPException."""
    is_auto = len(methods) > 1
    errors: list[str] = []

    for m in methods:
        try:
            result, err = _try_kubevirt_method(
                m,
                provider,
                project_id,
                vm_id,
                vm_ip,
                username,
                password,
                root_password,
                command,
                timeout,
                serial_exec_type=serial_exec_type,
            )
            if result is not None:
                if is_auto and not _auto_exec_accepts(result, m):
                    errors.append(f"{m}: {_auto_exec_failure_reason(result, m)}")
                    continue
                return result
            if err:
                errors.append(err)
        except Exception as e:
            errors.append(f"{m}: {e}")
            if not is_auto:
                raise HTTPException(status_code=503, detail=f"{m} exec failed: {e}")

    raise HTTPException(
        status_code=503,
        detail="All exec methods failed: " + "; ".join(errors),
    )


def _troshkad_exec_guest_agent(host, dom: str, command: str, timeout: int):
    """Execute via guest-agent on a troshkad host. Returns (result, error)."""
    job_id = start_job(
        host,
        "/vm/guest-exec",
        {"domain_name": dom, "command": command, "timeout": timeout},
    )
    job = wait_for_job(host, job_id, timeout=timeout + 30)
    if job["status"] == "completed":
        result = job.get("result", {})
        return {
            "output": result.get("output", ""),
            "error": result.get("error", ""),
            "exit_code": result.get("exit_code", 0),
            "method": "guest-agent",
        }, None
    return None, f"guest-agent: {job.get('result', {}).get('error', 'failed')}"


def _troshkad_exec_ssh(
    host,
    project_id: str,
    vm_ip: str,
    username: str,
    password: str,
    private_key: str,
    command: str,
    timeout: int,
):
    """Execute via SSH on a troshkad host. Returns (result, error)."""
    if not vm_ip or not (password or private_key):
        return None, "ssh: no VM IP or credentials"
    job_id = start_job(
        host,
        "/vm/ssh-exec",
        {
            "project_id": project_id,
            "vm_ip": vm_ip,
            "username": username,
            "password": password,
            "private_key": private_key,
            "command": command,
            "timeout": timeout,
        },
    )
    job = wait_for_job(host, job_id, timeout=timeout + 30)
    if job["status"] == "completed":
        result = job.get("result", {})
        return {
            "output": result.get("output", ""),
            "error": result.get("error", ""),
            "exit_code": result.get("exit_code", 0),
            "method": "ssh",
        }, None
    return None, f"ssh: {job.get('result', {}).get('error', 'failed')}"


def _troshkad_exec_serial(
    host,
    dom: str,
    username: str,
    password: str,
    command: str,
    timeout: int,
    serial_exec_type: str = "linux",
):
    """Execute via serial console on a troshkad host. Returns (result, error)."""
    job_id = start_job(
        host,
        "/vm/serial-exec",
        {
            "domain_name": dom,
            "username": username,
            "password": password,
            "command": command,
            "timeout": timeout,
            "serial_exec_type": serial_exec_type,
        },
    )
    job_wait = min(timeout + 60, 3600)
    job = wait_for_job(host, job_id, timeout=job_wait)
    if job["status"] == "completed":
        result = job.get("result", {})
        if result.get("output") or not result.get("error"):
            return {
                "output": result.get("output", ""),
                "error": result.get("error", ""),
                "method": "serial",
            }, None
    return None, f"serial: {job.get('result', {}).get('error', 'failed')}"


def _troshkad_exec_console(
    host,
    dom: str,
    username: str,
    password: str,
    root_password: str,
    command: str,
    timeout: int,
    force_tty: bool,
    method_name: str,
):
    """Execute via VNC/text console on a troshkad host. Returns (result, error)."""
    console_pass = root_password or password
    if not console_pass:
        return None, "console: no password available"
    job_id = start_job(
        host,
        "/vm/console-exec",
        {
            "domain_name": dom,
            "username": "root" if root_password else username,
            "password": console_pass,
            "command": command,
            "timeout": timeout,
            "force_tty": method_name == "console-text" or force_tty,
        },
    )
    job = wait_for_job(host, job_id, timeout=timeout + 30)
    if job["status"] == "completed":
        result = job.get("result", {})
        if not result.get("error"):
            return {
                "output": result.get("output", ""),
                "error": "",
                "exit_code": result.get("exit_code"),
                "method": "console",
            }, None
    return None, f"console: {job.get('result', {}).get('error', 'failed')}"


def _dispatch_troshkad_method(
    host,
    dom,
    m,
    project_id,
    vm_ip,
    username,
    password,
    private_key,
    root_password,
    command,
    timeout,
    force_tty,
    serial_exec_type="linux",
):
    """Dispatch a single exec method on a troshkad host. Returns (result, error)."""
    if m == "guest-agent":
        return _troshkad_exec_guest_agent(host, dom, command, timeout)
    if m == "ssh":
        return _troshkad_exec_ssh(
            host, project_id, vm_ip, username, password, private_key, command, timeout
        )
    if m == "serial":
        return _troshkad_exec_serial(
            host, dom, username, password, command, timeout, serial_exec_type
        )
    if m in ("console", "console-text"):
        return _troshkad_exec_console(
            host, dom, username, password, root_password, command, timeout, force_tty, m
        )
    return None, f"{m}: unknown method"


_SERIAL_GROUP_TO_TYPE = (
    (("cisco_iosxe", "cisco_ios", "iosxe"), "ios"),
    (("arista_eos", "eos"), "eos"),
    (("juniper_junos", "junos"), "junos"),
)


def _serial_type_from_ansible_groups(groups: list[str]) -> str:
    """Map AnsibleGroup tags to a serial CLI type; default linux."""
    for names, serial_type in _SERIAL_GROUP_TO_TYPE:
        if any(g in names for g in groups):
            return serial_type
    return "linux"


def _resolve_serial_exec_type(body: dict, vm_node: dict | None) -> str:
    """Resolve serial CLI type for exec (linux, ios, eos, junos)."""
    override = (
        body.get("serial_exec_type") or body.get("serialExecType") or ""
    ).lower()
    if override:
        return override
    if not vm_node:
        return "linux"
    data = vm_node.get("data", {})
    node_type = (data.get("serialExecType") or "").lower()
    if node_type:
        return node_type
    tags = data.get("tags") or {}
    group_str = tags if isinstance(tags, str) else tags.get("AnsibleGroup", "")
    groups = [g.strip().lower() for g in str(group_str).split(",") if g.strip()]
    return _serial_type_from_ansible_groups(groups)


def _exec_troshkad(
    host,
    project_id: str,
    vm_id: str,
    methods: list,
    method: str,
    vm_ip: str,
    auth: dict,
    command: str,
    timeout: int,
    force_tty: bool,
    serial_exec_type: str = "linux",
):
    """Dispatch exec to a troshkad-hosted VM. Returns result dict or raises HTTPException."""
    dom = _domain_name(project_id, vm_id)
    errors: list[str] = []
    username = auth.get("username", "")
    password = auth.get("password", "")
    private_key = auth.get("private_key", "")
    root_password = auth.get("root_password", "")

    for m in methods:
        try:
            result, err = _dispatch_troshkad_method(
                host,
                dom,
                m,
                project_id,
                vm_ip,
                username,
                password,
                private_key,
                root_password,
                command,
                timeout,
                force_tty,
                serial_exec_type,
            )

            if result is not None:
                if method == "auto" and not _auto_exec_accepts(result, m):
                    errors.append(f"{m}: {_auto_exec_failure_reason(result, m)}")
                    continue
                return result
            if err:
                errors.append(err)

        except TroshkadError as e:
            errors.append(f"{m}: {e}")
            if method != "auto":
                raise HTTPException(status_code=503, detail=f"{m} exec failed: {e}")

    raise HTTPException(
        status_code=503,
        detail="All exec methods failed: " + "; ".join(errors),
    )


def _exec_password_from_body_or_vm(body: dict, vm_node: dict | None) -> str:
    password = body.get("password", "")
    if password or not vm_node:
        return password
    return vm_node.get("data", {}).get("ciCloudUserPassword", "")


def _exec_vm_ip(vm_node: dict | None) -> str:
    if not vm_node:
        return ""
    for nic in vm_node.get("data", {}).get("nics", []):
        if nic.get("ip"):
            return nic["ip"]
    return ""


def _exec_root_password(vm_node: dict | None) -> str:
    if not vm_node:
        return ""
    return vm_node.get("data", {}).get("ciRootPassword", "")


def _normalize_exec_method(body: dict) -> tuple[str, bool]:
    method = body.get("method", "auto")
    if body.get("use_ssh"):
        method = "ssh"
    force_tty = method == "console-text"
    if force_tty:
        method = "console"
    return method, force_tty


def _exec_methods_for(method: str, vm_node: dict | None) -> list[str]:
    if method != "auto":
        return [method]
    methods = ["guest-agent", "ssh", "console", "serial"]
    if vm_node and not vm_node.get("data", {}).get("cloudInit"):
        return ["ssh", "console", "serial"]
    return methods


def _resolve_exec_params(body: dict, vm_node: dict | None) -> dict:
    """Extract and resolve exec parameters from request body and VM topology node."""
    method, force_tty = _normalize_exec_method(body)
    if method == "auto":
        force_tty = False
    methods = _exec_methods_for(method, vm_node)

    return {
        "username": body.get("username", "cloud-user"),
        "password": _exec_password_from_body_or_vm(body, vm_node),
        "timeout": min(body.get("timeout", 600), 3600),
        "method": method,
        "force_tty": force_tty,
        "vm_ip": _exec_vm_ip(vm_node),
        "private_key": body.get("private_key", ""),
        "root_password": _exec_root_password(vm_node),
        "methods": methods,
        "serial_exec_type": _resolve_serial_exec_type(body, vm_node),
    }


@router.post(
    "/{project_id}/vms/{vm_id}/exec",
    responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def vm_exec(
    project_id: str,
    vm_id: str,
    body: dict,
    user: CurrentUser,
    db: DbSession,
):
    """Execute a command on a VM.

    Body params:
        command: Shell command to execute (required)
        username: SSH/console user (default: cloud-user)
        password: VM password (auto-resolved from topology if omitted)
        timeout: Command timeout in seconds (default: 600, max: 3600)
        method: "auto" (tries guest-agent → ssh → console → serial for cloud-init
                VMs; ssh → console → serial otherwise),
                "guest-agent", "ssh", "serial", or "console"
        serial_exec_type: serial CLI handler — linux (default), ios, eos, junos.
                Auto-resolved from VM serialExecType or AnsibleGroup tags.
    """
    project, host = _get_project_and_host(project_id, user, db)
    if project.state not in ("active", "stopped"):
        raise HTTPException(status_code=409, detail=_PROJECT_MUST_BE_ACTIVE)

    command = body.get("command", "")
    if not command:
        raise HTTPException(status_code=400, detail="Command is required")

    vm_node = next(
        (n for n in (project.topology or {}).get("nodes", []) if n["id"] == vm_id),
        None,
    )
    params = _resolve_exec_params(body, vm_node)

    if host.host_type == "kubevirt-cluster":
        from app.models.provider import Provider

        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if not provider:
            raise HTTPException(status_code=503, detail=_PROVIDER_NOT_FOUND)

        kv_methods = params["methods"]
        if params["method"] == "auto":
            network_serial = {
                "junos",
                "juniper_junos",
                "ios",
                "iosxe",
                "cisco_iosxe",
                "eos",
                "arista_eos",
            }
            if params["serial_exec_type"] in network_serial:
                kv_methods = ["serial", "ssh", "vnc", "console"]
            else:
                kv_methods = ["guest-agent", "ssh", "vnc", "console"]

        return _exec_kubevirt(
            provider,
            project_id,
            vm_id,
            kv_methods,
            params["vm_ip"],
            params["username"],
            params["password"],
            params["root_password"],
            command,
            params["timeout"],
            serial_exec_type=params["serial_exec_type"],
        )

    return _exec_troshkad(
        host,
        project_id,
        vm_id,
        params["methods"],
        params["method"],
        params["vm_ip"],
        {
            "username": params["username"],
            "password": params["password"],
            "private_key": params["private_key"],
            "root_password": params["root_password"],
        },
        command,
        params["timeout"],
        params["force_tty"],
        params["serial_exec_type"],
    )


def _resolve_vm_ssh_params(project, vm_id):
    """Resolve VM IP, username defaults, and password from topology."""
    vm_node = next(
        (n for n in (project.topology or {}).get("nodes", []) if n["id"] == vm_id),
        None,
    )
    if not vm_node:
        raise HTTPException(status_code=404, detail=f"VM {vm_id} not found in topology")

    vm_ip = ""
    for nic in vm_node.get("data", {}).get("nics", []):
        if nic.get("ip"):
            vm_ip = nic["ip"]
            break

    password = vm_node.get("data", {}).get("ciCloudUserPassword", "")
    return vm_node, vm_ip, password


@router.put(
    "/{project_id}/vms/{vm_id}/files",
    responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
async def vm_upload_file(
    project_id: str,
    vm_id: str,
    file: UploadFile,
    remote_path: Annotated[str, Query(description="Destination path on the VM")],
    user: CurrentUser,
    db: DbSession,
    mode: Annotated[str, Query(description="File permissions (octal)")] = "0644",
    username: Annotated[str, Query()] = "cloud-user",
    password: Annotated[str, Query()] = "",
    private_key: Annotated[str, Query()] = "",
):
    """Upload a file to a VM via SCP."""
    project, host = _get_project_and_host(project_id, user, db)
    if project.state not in ("active", "stopped"):
        raise HTTPException(status_code=409, detail=_PROJECT_MUST_BE_ACTIVE)

    _, vm_ip, topo_password = _resolve_vm_ssh_params(project, vm_id)
    if not vm_ip:
        raise HTTPException(status_code=400, detail="VM has no IP address")
    pw = password or topo_password
    if not pw and not private_key:
        raise HTTPException(
            status_code=400, detail="No password or private key available for VM"
        )

    file_bytes = await file.read()
    try:
        if host.host_type == "kubevirt-cluster":
            from app.models.provider import Provider
            from app.services.providers.kubevirt import kubevirt_upload_to_vm

            provider = db.query(Provider).filter_by(id=host.provider_id).first()
            if not provider:
                raise HTTPException(status_code=503, detail=_PROVIDER_NOT_FOUND)
            result = kubevirt_upload_to_vm(
                provider,
                project_id,
                vm_ip,
                username,
                pw,
                file_bytes,
                remote_path,
                mode,
            )
        else:
            result = troshkad_upload_to_vm(
                host,
                file_bytes,
                project_id,
                vm_ip,
                username,
                pw,
                remote_path,
                mode,
                private_key=private_key,
            )
        return result
    except TroshkadError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get(
    "/{project_id}/vms/{vm_id}/files",
    responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def vm_download_file(
    project_id: str,
    vm_id: str,
    remote_path: Annotated[str, Query(description="Path of the file on the VM")],
    user: CurrentUser,
    db: DbSession,
    username: Annotated[str, Query()] = "cloud-user",
    password: Annotated[str, Query()] = "",
):
    """Download a file from a VM via SCP."""
    project, host = _get_project_and_host(project_id, user, db)
    if project.state not in ("active", "stopped"):
        raise HTTPException(status_code=409, detail=_PROJECT_MUST_BE_ACTIVE)

    _, vm_ip, topo_password = _resolve_vm_ssh_params(project, vm_id)
    if not vm_ip:
        raise HTTPException(status_code=400, detail="VM has no IP address")
    pw = password or topo_password
    if not pw:
        raise HTTPException(status_code=400, detail="No password available for VM")

    try:
        if host.host_type == "kubevirt-cluster":
            from app.models.provider import Provider
            from app.services.providers.kubevirt import kubevirt_download_from_vm

            provider = db.query(Provider).filter_by(id=host.provider_id).first()
            if not provider:
                raise HTTPException(status_code=503, detail=_PROVIDER_NOT_FOUND)
            file_bytes = kubevirt_download_from_vm(
                provider,
                project_id,
                vm_ip,
                username,
                pw,
                remote_path,
            )
        else:
            file_bytes = troshkad_download_from_vm(
                host,
                project_id,
                vm_ip,
                username,
                pw,
                remote_path,
            )
    except TroshkadError as e:
        raise HTTPException(status_code=503, detail=str(e))

    import os

    filename = os.path.basename(remote_path)
    return Response(
        content=file_bytes,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/{project_id}/containers/{container_id}/logs",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def get_container_logs(
    project_id: str,
    container_id: str,
    user: CurrentUser,
    db: DbSession,
    tail: Annotated[
        int, Query(description="Number of lines to retrieve from the end")
    ] = 500,
):
    """Get logs from a container."""
    _, host = _get_project_and_host(project_id, user, db)
    container_name = f"troshka-{project_id[:8]}-{container_id[:8]}"

    try:
        job_id = start_job(
            host,
            "/containers/logs",
            {"container_name": container_name, "tail": tail},
        )
        result = wait_for_job(host, job_id, timeout=30)
        logs = result.get("result", {}).get("logs", "")
        return {"logs": logs, "container_name": container_name}
    except TroshkadError as e:
        logger.exception("Failed to get logs for container %s: %s", container_name, e)
        raise HTTPException(status_code=503, detail=str(e))


@router.post(
    "/{project_id}/containers/{container_id}/start",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def start_container(
    project_id: str,
    container_id: str,
    user: CurrentUser,
    db: DbSession,
):
    quota_operations.deny_unsupported("Container start")
    _, host = _get_project_and_host(project_id, user, db)
    container_name = f"troshka-{project_id[:8]}-{container_id[:8]}"
    try:
        job_id = start_job(
            host, "/containers/start", {"container_name": container_name}
        )
        wait_for_job(host, job_id, timeout=30)
        return {"status": "started", "container_name": container_name}
    except TroshkadError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.post(
    "/{project_id}/containers/{container_id}/stop",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def stop_container(
    project_id: str,
    container_id: str,
    user: CurrentUser,
    db: DbSession,
):
    _, host = _get_project_and_host(project_id, user, db)
    container_name = f"troshka-{project_id[:8]}-{container_id[:8]}"
    try:
        job_id = start_job(
            host, "/containers/stop", {"container_name": container_name, "timeout": 10}
        )
        wait_for_job(host, job_id, timeout=30)
        return {"status": "stopped", "container_name": container_name}
    except TroshkadError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.post(
    "/{project_id}/containers/{container_id}/restart",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def restart_container(
    project_id: str,
    container_id: str,
    user: CurrentUser,
    db: DbSession,
):
    quota_operations.deny_unsupported("Container restart")
    _, host = _get_project_and_host(project_id, user, db)
    container_name = f"troshka-{project_id[:8]}-{container_id[:8]}"
    try:
        job_id = start_job(
            host, "/containers/stop", {"container_name": container_name, "timeout": 10}
        )
        wait_for_job(host, job_id, timeout=30)
        job_id = start_job(
            host, "/containers/start", {"container_name": container_name}
        )
        wait_for_job(host, job_id, timeout=30)
        return {"status": "restarted", "container_name": container_name}
    except TroshkadError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.post(
    "/{project_id}/containers/{container_id}/redeploy",
    responses={403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def redeploy_container(
    project_id: str,
    container_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Redeploy a single container/pod node: destroy + recreate so its init
    containers re-run (re-clone content_repo/ref, rebuild). VMs untouched —
    e.g. to pull updated showroom content after the repo changes."""
    quota_operations.deny_unsupported("Container redeploy")
    from app.services.deploy_topology import _extract_containers

    project, _host = _get_project_and_host(project_id, user, db)
    if project.state != "active":
        raise HTTPException(
            status_code=409,
            detail=f"Project is {project.state}, cannot redeploy container",
        )
    ctr = next(
        (
            c
            for c in _extract_containers(project.topology or {})
            if c["node_id"] == container_id
        ),
        None,
    )
    if not ctr:
        raise HTTPException(status_code=404, detail="Container not found in topology")

    from app.core.redis import enqueue_job
    from app.workers.jobs import job_container_redeploy_bg

    enqueue_job(
        job_container_redeploy_bg, project_id, container_id, project_id=project_id
    )
    return {"status": "redeploying", "container_id": container_id}


def _allocate_vnis_for_new_networks(db, diff, vni_map):
    """Allocate VNIs for newly added networks. Modifies vni_map in place."""
    if not diff["added_networks"]:
        return
    from app.services.vxlan import VNI_MAX, VNI_MIN, _get_all_used_vnis

    used_vnis = _get_all_used_vnis(db) | set(vni_map.values())
    next_vni = VNI_MIN
    for net_node in diff["added_networks"]:
        data = net_node.get("data", {})
        if (
            data.get("subtype") == "network"
            and data.get("networkType") != "bmc"
            and net_node["id"] not in vni_map
        ):
            while next_vni in used_vnis:
                next_vni += 1
            if next_vni > VNI_MAX:
                raise HTTPException(status_code=507, detail="VNI pool exhausted")
            vni_map[net_node["id"]] = next_vni
            used_vnis.add(next_vni)
            next_vni += 1


def _require_reconfigure_host(host):
    """Raise 503 if host is missing/unusable; return host for type narrowing."""
    if not host:
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)
    if host.host_type != "kubevirt-cluster" and (
        not host.private_key or not host.ip_address
    ):
        raise HTTPException(status_code=503, detail=_HOST_NOT_AVAILABLE)
    return host


def _reconfigure_diff(current: dict, deployed: dict) -> dict:
    if deployed:
        return diff_topologies(current, deployed)
    return _empty_topo_diff()


def _maybe_validate_bmc_for_reconfigure(project, current: dict) -> None:
    # Bastionless (pod) installs provision BMC from the ops pod, so the BMC-has-a-
    # connected-VM check is skipped. Detect pod-install from the DEPLOYED topology
    # (authoritative for a deployed project): the canvas topology's `clusters` list
    # can momentarily drift empty, which would misclassify the project as a bastion
    # install and reject Apply Changes with a 400 ("BMC network requires ... VM").
    from app.services.deploy_service import _should_use_ops_pod

    if not _should_use_ops_pod(project.deployed_topology or current):
        _validate_bmc_network(current)


@router.post(
    "/{project_id}/reconfigure",
    responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def reconfigure_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    body: dict | None = None,
):
    """Apply config changes (boot order, CPU, RAM) without destroying disks."""
    quota_operations.deny_unsupported("Live reconfigure (stop and undeploy first)")
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    if project.state not in ("active", "stopped"):
        raise HTTPException(
            status_code=409, detail=f"Project is {project.state}, cannot reconfigure"
        )
    if not project.host_id:
        raise HTTPException(status_code=400, detail="Project has no active deployment")

    host = db.query(Host).filter_by(id=project.host_id).first()
    host = _require_reconfigure_host(host)

    current = project.topology or {}
    _maybe_validate_bmc_for_reconfigure(project, current)

    deployed = project.deployed_topology or {}
    vni_map = dict(project.vni_map or {})
    diff = _reconfigure_diff(current, deployed)
    _allocate_vnis_for_new_networks(db, diff, vni_map)
    project.vni_map = vni_map
    project.state = "reconfiguring"
    db.commit()

    restart_vm_ids = set((body or {}).get("restart_vm_ids", []))
    p_id = project.id
    h_id = host.id

    from app.core.redis import enqueue_job
    from app.workers.jobs import job_reconfigure_bg

    enqueue_job(
        job_reconfigure_bg,
        p_id,
        h_id,
        list(restart_vm_ids),
        project_id=p_id,
        host_id=h_id,
    )
    return {"status": "reconfiguring"}


def _build_kubevirt_vm_spec(vm_id: str, vm: dict, current: dict) -> dict:
    """Build a TroshkaVM CR spec dict from topology data."""
    from app.services.deploy_topology import build_troshkavm_vm_spec

    return build_troshkavm_vm_spec(vm_id, vm, current)


def _get_kubevirt_project_cr(custom_api, ns: str, p_id: str) -> dict:
    """Fetch the TroshkaProject CR for owner refs when creating child CRs."""
    from app.services.providers.kubevirt import CRD_GROUP, CRD_VERSION

    return custom_api.get_namespaced_custom_object(  # type: ignore[return-value]
        group=CRD_GROUP,
        version=CRD_VERSION,
        namespace=ns,
        plural="troshkaprojects",
        name=f"project-{p_id[:8]}",
    )


def _kubevirt_project_owner_refs(project_cr: dict) -> list[dict]:
    """Build ownerReferences pointing at the TroshkaProject CR."""
    from app.services.providers.kubevirt import CRD_GROUP, CRD_VERSION

    meta = project_cr.get("metadata") or {}
    return [
        {
            "apiVersion": project_cr.get("apiVersion", f"{CRD_GROUP}/{CRD_VERSION}"),
            "kind": project_cr.get("kind", "TroshkaProject"),
            "name": meta.get("name", ""),
            "uid": meta.get("uid", ""),
            "controller": True,
        }
    ]


def _deploy_added_vms_kubevirt(
    custom_api,
    ns: str,
    p_id: str,
    current: dict,
    added_vms: list,
    current_vms: dict,
    project_cr: dict,
    errors: list[str],
) -> list[str]:
    """Create TroshkaVM CRs for canvas-added VMs (mirrors troshkad _deploy_added_vms)."""
    if not added_vms:
        return []

    owner_refs = _kubevirt_project_owner_refs(project_cr)
    labels = {"troshka-project": p_id[:8]}
    created_cr_names: list[str] = []

    for vm_node in added_vms:
        vm_id = vm_node["id"]
        vm = current_vms.get(vm_id)
        if not vm:
            continue
        cr_name = f"vm-{vm_id[:8]}"
        vm_spec = _build_kubevirt_vm_spec(vm_id, vm, current)
        cpu_host_model = (project_cr.get("status") or {}).get("cpuHostModel")
        if cpu_host_model and not vm_spec.get("cpuHostModel"):
            vm_spec["cpuHostModel"] = cpu_host_model
        vm_cr = _build_kubevirt_troshkavm_cr(
            cr_name, ns, p_id, vm_spec, owner_refs, labels
        )
        from app.services.native_origin_checkpoints import protocol

        protocol().mark_child(project_cr, vm_cr)
        try:
            _create_troshkavm_cr(custom_api, ns, vm_cr)
            logger.info("Reconfigure %s: created TroshkaVM %s", p_id[:8], cr_name)
            created_cr_names.append(cr_name)
        except Exception as e:
            logger.warning(
                "Reconfigure %s: failed to create %s: %s", p_id[:8], cr_name, e
            )
            errors.append(f"Failed to add VM {vm_id[:8]}: {e}")

    return created_cr_names


def _added_vm_auto_start(vm_node: dict, current: dict) -> bool:
    """True unless startOrder explicitly disables auto-start for this VM."""
    for entry in current.get("startOrder", []):
        if entry.get("vmId") == vm_node.get("id") and entry.get("autoStart") is False:
            return False
    return True


def _troshkad_added_vm_ready(state, want_running: bool) -> bool:
    """Whether one added VM's troshkad state counts as settled."""
    if state is None:
        return False
    if want_running:
        return state == "running"
    return state in ("running", _SHUT_OFF_STATE)


def _wait_added_troshkad_vms_ready(
    host,
    p_id: str,
    added_vms: list,
    current: dict,
    deadline_secs: int = 300,
) -> str | None:
    """Poll troshkad until canvas-added VMs settle (parity with KubeVirt wait).

    KubeVirt reconfigure waits on TroshkaVM CR status before OCP install; troshkad
    must not launch the ops pod while added domains are still undefined or failed
    to start.
    """
    import time

    from app.services.deploy_service import _set_deploy_progress
    from app.services.deploy_topology import _vm_domain_name
    from app.services.troshkad_client import get_all_vm_states

    if not added_vms:
        return None

    targets: list[tuple[str, bool]] = []
    for vm_node in added_vms:
        targets.append(
            (
                _vm_domain_name(p_id, vm_node["id"]),
                _added_vm_auto_start(vm_node, current),
            )
        )

    _set_deploy_progress(p_id, {"step": "reconfigure", "detail": "waiting for VMs"})
    deadline = time.time() + deadline_secs
    while time.time() < deadline:
        batch = get_all_vm_states(host) or {}
        ready = True
        for dom, want_running in targets:
            if not _troshkad_added_vm_ready(batch.get(dom), want_running):
                ready = False
                break
        if ready:
            return None
        time.sleep(5)
    names = ", ".join(dom for dom, _ in targets)
    return f"Timed out waiting for added VMs to become ready: {names}"


def _kubevirt_vm_cr_settled(vm: dict) -> bool:
    """True when observedGeneration caught up and power state is terminal."""
    status = vm.get("status", {})
    state = status.get("state", "")
    generation = vm.get("metadata", {}).get("generation")
    observed = status.get("observedGeneration")
    return (
        observed is not None
        and generation is not None
        and observed >= generation
        and state in ("Running", "Stopped")
    )


def _fail_kubevirt_vm_error(proj, s, p_id: str, vm: dict, msg: str) -> str:
    """Mark project error from a TroshkaVM Error state; return 'vm_error'."""
    from app.services.deploy_service import _delete_deploy_progress
    from app.services.ws_pubsub import notify_project

    proj.state = "error"
    proj.deploy_error = f"VM {vm['spec'].get('name', '?')} failed: {msg}"
    s.commit()
    _delete_deploy_progress(p_id)
    notify_project(
        p_id,
        {
            "type": "project-state",
            "state": "error",
            "deploy_error": proj.deploy_error,
        },
    )
    return "vm_error"


def _poll_kubevirt_vms_once(custom_api, ns, pending: set, proj, s, p_id: str):
    """One poll pass. Returns (all_ready, error_or_None)."""
    try:
        vms = custom_api.list_namespaced_custom_object(
            group=_TROSHKA_DOMAIN,
            version="v1alpha1",
            namespace=ns,
            plural="troshkavms",
        )
        all_ready = True
        for vm in dict(vms).get("items", []):  # type: ignore[call-overload]
            cr_name = vm.get("metadata", {}).get("name", "")
            status = vm.get("status", {})
            if status.get("state") == "Error":
                return False, _fail_kubevirt_vm_error(
                    proj, s, p_id, vm, status.get("message", "")
                )
            if cr_name not in pending:
                continue
            if not _kubevirt_vm_cr_settled(vm):
                all_ready = False
        return all_ready, None
    except Exception:
        return False, None


def _origin_wait_options(project_cr):
    if (project_cr or {}).get("spec", {}).get("originCheckpoint"):
        return {"deadline_secs": 1800, "require_settled": True}
    return {}


def _wait_kubevirt_vms_ready(
    custom_api,
    ns,
    p_id,
    proj,
    s,
    changed_cr_names=None,
    deadline_secs=300,
    require_settled=False,
):
    """Poll TroshkaVM CRs until all are ready. Returns error string or None."""
    import time

    from app.services.deploy_service import _set_deploy_progress

    _set_deploy_progress(p_id, {"step": "reconfigure", "detail": "waiting for VMs"})
    pending = set(changed_cr_names or [])
    deadline = time.time() + deadline_secs
    while time.time() < deadline:
        all_ready, err = _poll_kubevirt_vms_once(custom_api, ns, pending, proj, s, p_id)
        if err:
            return err
        if all_ready:
            return None
        time.sleep(5)
    if require_settled:
        raise RuntimeError(
            "Native origin checkpoint or VM reconciliation remains pending"
        )
    return None


def _apply_kubevirt_vm_changes(
    custom_api,
    ns,
    p_id,
    diff,
    changed_vm_ids,
    current_vms,
    current,
):
    """Delete removed VMs and patch changed VMs on KubeVirt."""
    # Delete removed VMs
    for node in diff.get("removed_vms", []):
        vm_id = node["id"]
        cr_name = f"vm-{vm_id[:8]}"
        from app.services.native_origin_checkpoints import remove_child

        if remove_child(custom_api, ns, cr_name, p_id):
            continue
        try:
            custom_api.delete_namespaced_custom_object(
                group=_TROSHKA_DOMAIN,
                version="v1alpha1",
                namespace=ns,
                plural="troshkavms",
                name=cr_name,
            )
            logger.info("Reconfigure %s: deleted TroshkaVM %s", p_id[:8], cr_name)
        except Exception:
            pass

    # Patch changed VMs — update TroshkaVM CR spec, operator handles reconciliation
    for vm_id in changed_vm_ids:
        vm = current_vms.get(vm_id)
        if not vm:
            continue
        cr_name = f"vm-{vm_id[:8]}"
        vm_spec = _build_kubevirt_vm_spec(vm_id, vm, current)
        try:
            existing = custom_api.get_namespaced_custom_object(  # type: ignore[assignment]
                group=_TROSHKA_DOMAIN,
                version="v1alpha1",
                namespace=ns,
                plural="troshkavms",
                name=cr_name,
            )
            # Keep project CPU pin across reconfigure (not in canvas topology).
            prev_cpu = (existing.get("spec") or {}).get("cpuHostModel")  # type: ignore[union-attr]
            if prev_cpu and not vm_spec.get("cpuHostModel"):
                vm_spec["cpuHostModel"] = prev_cpu
            from app.services.native_origin_checkpoints import (
                preserve_child_participation,
            )

            preserve_child_participation(existing, vm_spec)
            existing["spec"] = vm_spec  # type: ignore[index]
            custom_api.replace_namespaced_custom_object(
                group=_TROSHKA_DOMAIN,
                version="v1alpha1",
                namespace=ns,
                plural="troshkavms",
                name=cr_name,
                body=existing,
            )
            logger.info("Reconfigure %s: updated TroshkaVM %s", p_id[:8], cr_name)
        except Exception as e:
            logger.warning(
                "Reconfigure %s: failed to update %s: %s", p_id[:8], cr_name, e
            )


_KUBEVIRT_VM_RUNTIME_DATA_KEYS = frozenset({"status", "machineType"})


def _vm_data_for_kubevirt_diff(data: dict | None) -> dict:
    """Strip runtime-only canvas fields before comparing topologies for reconfigure."""
    if not data:
        return {}
    cleaned = dict(data)
    for key in _KUBEVIRT_VM_RUNTIME_DATA_KEYS:
        cleaned.pop(key, None)
    return cleaned


def _find_changed_kubevirt_vms(current: dict, deployed: dict) -> list[str]:
    """Find VM node IDs with any data change between current and deployed topologies."""
    cur_nodes = {
        n["id"]: n for n in current.get("nodes", []) if n.get("type") == "vmNode"
    }
    dep_nodes = {
        n["id"]: n for n in deployed.get("nodes", []) if n.get("type") == "vmNode"
    }
    changed = [
        nid
        for nid in cur_nodes
        if nid in dep_nodes
        and _vm_data_for_kubevirt_diff(cur_nodes[nid].get("data"))
        != _vm_data_for_kubevirt_diff(dep_nodes[nid].get("data"))
    ]
    for nid in _vms_affected_by_nested_mac_network_changes(current, deployed):
        if nid not in changed and nid in cur_nodes:
            changed.append(nid)
    return changed


def _network_nested_mac_sig(data: dict | None) -> tuple:
    data = data or {}
    # Effective nested-MAC (migration always on) plus the explicit canvas stamp.
    # Include the stamp so True↔False still forces VM rebuilds even when both
    # sides are migration networks (CRD default false must be overwritten and
    # trustGuestRxFilters reapplied on virtio NICs).
    if data.get("networkType") == "migration" or data.get("allowNestedMacs"):
        enabled = True
    else:
        enabled = False
    return (enabled, data.get("allowNestedMacs"))


def _vms_affected_by_nested_mac_network_changes(
    current: dict, deployed: dict
) -> list[str]:
    """VMs on networks whose nested-MAC / migration settings changed.

    NAD port-security updates alone are not enough — virtio NICs need
    trustGuestRxFilters, which is applied when the TroshkaVM is rebuilt.
    """
    cur_nets = {
        n["id"]: n for n in current.get("nodes", []) if n.get("type") == "networkNode"
    }
    dep_nets = {
        n["id"]: n for n in deployed.get("nodes", []) if n.get("type") == "networkNode"
    }
    changed_net_ids = {
        nid
        for nid, node in cur_nets.items()
        if nid in dep_nets
        and _network_nested_mac_sig(node.get("data"))
        != _network_nested_mac_sig(dep_nets[nid].get("data"))
    }
    if not changed_net_ids:
        return []
    affected: list[str] = []
    for edge in current.get("edges") or []:
        src, tgt = edge.get("source"), edge.get("target")
        if src in changed_net_ids and tgt:
            affected.append(tgt)
        elif tgt in changed_net_ids and src:
            affected.append(src)
    return list(dict.fromkeys(affected))


def _new_ocp_clusters(current: dict, deployed: dict) -> list[dict]:
    """Clusters present on the canvas but not yet in ``deployed_topology``."""
    clusters = current.get("clusters") or []
    if not clusters:
        return []
    deployed_ids = {
        c.get("id") for c in (deployed.get("clusters") or []) if c.get("id")
    }
    return [c for c in clusters if c.get("id") not in deployed_ids]


def _fill_new_cluster_ocp_versions(new_clusters: list[dict], current: dict) -> None:
    """Copy ocpVersion from canvas clusters onto new cluster dicts when missing."""
    canvas_by_id = {
        c.get("id"): c for c in (current.get("clusters") or []) if c.get("id")
    }
    for cluster in new_clusters:
        cid = cluster.get("id")
        if not cid or str(cluster.get("ocpVersion") or "").strip():
            continue
        canvas_ver = str((canvas_by_id.get(cid) or {}).get("ocpVersion") or "").strip()
        if canvas_ver:
            cluster["ocpVersion"] = canvas_ver


def _stamp_new_ocp_cluster_configs(
    s, proj, current: dict, deployed: dict
) -> list[dict]:
    """Write DNS + agent/install configs for canvas-added OCP clusters.

    Returns the list of newly-added cluster dicts (empty when none / not pod install).
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.services.deploy_service import _should_use_ops_pod
    from app.services.ocp.agent_template import _customize_one_cluster
    from app.services.template_loader import normalize_cluster_member_fields

    if not _should_use_ops_pod(current):
        return []

    new_clusters = _new_ocp_clusters(current, deployed)
    if not new_clusters:
        return []

    normalize_cluster_member_fields(current)
    config = {"resolved": {}, "pull_secret_json": "", "ssh_pub_key": ""}
    owner = s.query(User).filter_by(id=proj.owner_id).first()
    if owner and owner.ocp_pull_secret:
        from app.core.encryption import decrypt

        config["pull_secret_json"] = decrypt(owner.ocp_pull_secret)

    _fill_new_cluster_ocp_versions(new_clusters, current)
    for cluster in new_clusters:
        _customize_one_cluster(current, cluster, config, include_extras=False)

    proj.topology = current
    flag_modified(proj, "topology")
    s.commit()
    return new_clusters


def _start_new_ocp_cluster_installs(
    s, proj, h, p_id: str, current: dict, new_clusters: list[dict]
) -> None:
    """Launch the ops pod for newly-added clusters (background OCP install)."""
    from app.services.deploy_service import (
        _cluster_install_on_deploy,
        _deploy_ops_pod,
        _should_use_ops_pod,
    )

    if not new_clusters or not _should_use_ops_pod(current):
        return
    install_new = [c for c in new_clusters if _cluster_install_on_deploy(c)]
    if not install_new:
        return
    vni_map = dict(proj.vni_map or {})
    _deploy_ops_pod(s, h, p_id, proj, current, vni_map, clusters=install_new)


def _reconfigure_new_ocp_clusters(
    s, proj, h, p_id: str, current: dict, deployed: dict
) -> None:
    """Stamp configs for new clusters and start their install (legacy single call)."""
    new_clusters = _stamp_new_ocp_cluster_configs(s, proj, current, deployed)
    _start_new_ocp_cluster_installs(s, proj, h, p_id, current, new_clusters)


def _kubevirt_reconfigure_fail(proj, s, p_id, msg: str, notify_project) -> None:
    """Mark project error and clear deploy progress during kubevirt reconfigure."""
    from app.services.deploy_service import _delete_deploy_progress

    proj.state = "error"
    proj.deploy_error = msg
    s.commit()
    _delete_deploy_progress(p_id)
    notify_project(
        p_id,
        {
            "type": "project-state",
            "state": "error",
            "deploy_error": msg,
        },
    )


def _resolve_kubevirt_reconfigure_disks(
    s, h, current, proj, p_id, notify_project
) -> bool:
    """Resolve S3 disk paths for kubevirt reconfigure. False on DeployError."""
    from app.services.deploy_service import (
        DeployError,
        _delete_deploy_progress,
        _resolve_disk_s3_paths,
        _setup_kubevirt_s3_clients,
    )

    try:
        (
            _s3_config,
            _central_s3_config,
            s3_client,
            bucket,
            s3_op,
            central_s3_client,
            central_bucket,
            central_op,
        ) = _setup_kubevirt_s3_clients()
        _resolve_disk_s3_paths(
            current,
            s,
            h.provider_id,
            s3_client,
            bucket,
            s3_op,
            central_s3_client,
            central_bucket,
            central_op,
        )
        return True
    except DeployError as e:
        proj.state = "error"
        proj.deploy_error = str(e)
        s.commit()
        _delete_deploy_progress(p_id)
        notify_project(p_id, {"type": "project-state", "state": "error"})
        return False


def _apply_kubevirt_network_and_ceph(
    custom_api, ns, p_id, current, deployed, diff, project_cr, errors
) -> bool:
    """Apply network + ceph CR changes. Returns whether gateway nets changed."""
    from app.services.kubevirt_reconfigure import (
        _find_changed_kubevirt_networks,
        apply_kubevirt_ceph_changes,
        apply_kubevirt_network_changes,
    )

    gateway_net_changed = False
    if (
        diff.get("added_networks")
        or diff.get("removed_networks")
        or _find_changed_kubevirt_networks(current, deployed)
    ):
        gateway_net_changed = apply_kubevirt_network_changes(
            custom_api, ns, p_id, current, deployed, diff, project_cr, errors
        )
    apply_kubevirt_ceph_changes(custom_api, ns, p_id, current, diff, project_cr, errors)
    return gateway_net_changed


def _kubevirt_reconfigure_exception(s, p_id: str, e: Exception, notify_project) -> None:
    """Best-effort error marking after an unexpected kubevirt reconfigure failure."""
    from app.services.deploy_service import _delete_deploy_progress

    logger.exception("Reconfigure %s: kubevirt error: %s", p_id[:8], e)
    try:
        proj = s.query(Project).filter_by(id=p_id).first()
        if proj:
            proj.state = "error"
            proj.deploy_error = str(e)[:500]
            s.commit()
    except Exception:
        pass
    _delete_deploy_progress(p_id)
    notify_project(
        p_id,
        {
            "type": "project-state",
            "state": "error",
            "deploy_error": str(e)[:500],
        },
    )


def _finish_kubevirt_reconfigure(
    s,
    proj,
    h,
    provider,
    p_id,
    current,
    deployed,
    project_cr,
    gateway_net_changed,
    errors,
    copy_mod,
    notify_project,
):
    """Showroom/EIP/gateway finalize + start new OCP installs for kubevirt reconfigure."""
    from app.services.deploy_service import (
        _delete_deploy_progress,
        _patch_kubevirt_gateway_forwards,
    )
    from app.services.kubevirt_reconfigure import (
        patch_kubevirt_gateway_networks,
        reconfigure_showroom_kubevirt,
    )
    from app.services.providers import get_provider_driver

    driver = get_provider_driver(provider)
    vni_map = dict(proj.vni_map or {})
    reconfigure_showroom_kubevirt(
        s, h, provider, driver, p_id, current, deployed, vni_map, project_cr, errors
    )
    _sync_eips_for_reconfigure(s, proj, h, p_id, current, errors)
    if errors:
        logger.warning("Reconfigure %s: EIP errors: %s", p_id[:8], errors)
    if gateway_net_changed:
        patch_kubevirt_gateway_networks(provider, p_id, current)
    _patch_kubevirt_gateway_forwards(provider, p_id, current)
    new_ocp_clusters = _stamp_new_ocp_cluster_configs(s, proj, current, deployed)
    _finalize_kubevirt_reconfigure(
        proj, s, p_id, current, copy_mod, notify_project, errors=errors
    )
    _delete_deploy_progress(p_id)
    _start_new_ocp_cluster_installs(s, proj, h, p_id, current, new_ocp_clusters)


def _do_reconfigure_kubevirt(p_id: str, h_id: str, current: dict, deployed: dict):
    """Reconfigure a KubeVirt project by patching CRs."""
    import copy

    from app.core.database import SessionLocal
    from app.models.provider import Provider as ProviderModel
    from app.services.deploy_service import _set_deploy_progress
    from app.services.deploy_topology import (
        _extract_vms,
        diff_topologies,
        inject_showroom_gateway_port_forwards,
        validate_kubevirt_vm_disk_buses,
    )
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns
    from app.services.providers.kubevirt_capabilities import get_kubevirt_capabilities
    from app.services.ws_pubsub import notify_project

    s = SessionLocal()
    try:
        proj = s.query(Project).filter_by(id=p_id).first()
        h = s.query(Host).filter_by(id=h_id).first()
        if not proj or not h:
            return
        inject_showroom_gateway_port_forwards(current, proj.vni_map or {}, "kubevirt")
        provider = (
            s.query(ProviderModel).filter_by(id=h.provider_id).first()
            if h.provider_id
            else None
        )
        if not provider:
            proj.state = "error"
            proj.deploy_error = _NO_PROVIDER_FOR_HOST
            s.commit()
            return

        if not _resolve_kubevirt_reconfigure_disks(
            s, h, current, proj, p_id, notify_project
        ):
            return

        diff = diff_topologies(current, deployed) if deployed else _empty_topo_diff()
        custom_api, _, _ = _get_k8s_clients(provider)
        ns = _project_ns(provider, p_id)
        _set_deploy_progress(
            p_id, {"step": "reconfigure", "detail": "applying changes"}
        )

        errors: list[str] = []
        try:
            project_cr = _get_kubevirt_project_cr(custom_api, ns, p_id)
        except Exception as e:
            _kubevirt_reconfigure_fail(
                proj, s, p_id, f"TroshkaProject CR not found: {e}", notify_project
            )
            return

        current_vms = {v["node_id"]: v for v in _extract_vms(current)}
        changed_vm_ids = _find_changed_kubevirt_vms(current, deployed)
        added_vm_ids = [n["id"] for n in diff.get("added_vms", [])]
        bus_err = validate_kubevirt_vm_disk_buses(
            current,
            changed_vm_ids + added_vm_ids,
            capabilities=get_kubevirt_capabilities(provider),
        )
        if bus_err:
            _kubevirt_reconfigure_fail(proj, s, p_id, bus_err, notify_project)
            return

        if diff.get("removed_networks"):
            from kubernetes.client import AppsV1Api

            from app.services.kubevirt_network_removal import validate_network_removal

            _, core_api, api_client = _get_k8s_clients(provider)
            validate_network_removal(
                custom_api,
                core_api,
                AppsV1Api(api_client),
                ns,
                diff["removed_networks"],
            )
        gateway_net_changed = _apply_kubevirt_network_and_ceph(
            custom_api, ns, p_id, current, deployed, diff, project_cr, errors
        )

        # Origin verification runs outside this producer's database transaction.
        s.commit()
        _apply_kubevirt_vm_changes(
            custom_api, ns, p_id, diff, changed_vm_ids, current_vms, current
        )
        added_cr_names: list[str] = []
        if diff.get("added_vms") and project_cr:
            added_cr_names = _deploy_added_vms_kubevirt(
                custom_api,
                ns,
                p_id,
                current,
                diff["added_vms"],
                current_vms,
                project_cr,
                errors,
            )
        wait_cr_names = [f"vm-{vm_id[:8]}" for vm_id in changed_vm_ids] + added_cr_names
        if _wait_kubevirt_vms_ready(
            custom_api,
            ns,
            p_id,
            proj,
            s,
            changed_cr_names=wait_cr_names,
            **_origin_wait_options(project_cr),
        ):
            return

        _finish_kubevirt_reconfigure(
            s,
            proj,
            h,
            provider,
            p_id,
            current,
            deployed,
            project_cr,
            gateway_net_changed,
            errors,
            copy,
            notify_project,
        )
    except Exception as e:
        _kubevirt_reconfigure_exception(s, p_id, e, notify_project)
    finally:
        s.close()


def _strip_kubevirt_runtime_fields(clean_topo: dict) -> None:
    """Remove deploy-time-only fields and ensure bmcIp is present on VMs."""
    for node in clean_topo.get("nodes", []):
        ndata = node.get("data", {})
        ndata.pop("resolvedS3Path", None)
        ndata.pop("presignedUrl", None)
        ndata.pop("ciGeneratedUserData", None)
        if node.get("type") == "vmNode" and not ndata.get("bmcIp"):
            ndata["bmcIp"] = ""


def _stamp_kubevirt_domain_uuids(clean_topo: dict, kv_domain_uuids: dict) -> None:
    for node in clean_topo.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        ndata = node.get("data", {})
        vm_id = ndata.get("id", node.get("id", ""))
        if vm_id in kv_domain_uuids:
            ndata["domainUuid"] = kv_domain_uuids[vm_id]


def _build_kubevirt_bmc_topo_block(bmc_config, kv_domain_uuids: dict) -> dict:
    return {
        "username": bmc_config["bmc_network"].get("bmcUsername", "admin"),
        "password": bmc_config["bmc_network"].get("bmcPassword", "password"),
        "vms": {
            vm["node_id"]: {
                "ip": vm["bmc_ip"],
                "redfish_url": (
                    f"redfish-virtualmedia://{vm['bmc_ip']}:8000/redfish/v1/Systems/"
                    f"{kv_domain_uuids.get(vm['node_id'], 'troshka-vm-' + vm['node_id'][:8])}"
                ),
                "redfish_url_ssl": (
                    f"redfish-virtualmedia+https://{vm['bmc_ip']}:8443/redfish/v1/Systems/"
                    f"{kv_domain_uuids.get(vm['node_id'], 'troshka-vm-' + vm['node_id'][:8])}"
                ),
                "ipmi_address": f"{vm['bmc_ip']}:623",
            }
            for vm in bmc_config["vms"]
        },
    }


def _finalize_kubevirt_reconfigure(
    proj, s, p_id, current, copy, notify_project, errors=None
):
    """Commit the reconfigured topology and mark the project active."""
    from app.services.deploy_service import (
        _notify_client_topology_update,
        _read_kubevirt_domain_uuids,
        _stamp_effective_dns_ips,
    )
    from app.services.deploy_topology import (
        _extract_bmc_config,
        inject_showroom_gateway_port_forwards,
    )

    # Mirror troshkad _finalize_reconfigure: stamp_new_ocp_cluster_configs may have
    # committed a fresher topology (e.g. ocpVersion auto-defaulted on the canvas)
    # after the reconfigure thread captured ``current`` — refresh so deployed_topology
    # does not freeze an empty ocpVersion and trip a false Apply Changes diff.
    s.refresh(proj)
    clean_topo = copy.deepcopy(proj.topology or current)
    inject_showroom_gateway_port_forwards(clean_topo, proj.vni_map or {}, "kubevirt")
    _strip_kubevirt_runtime_fields(clean_topo)

    kv_domain_uuids = _read_kubevirt_domain_uuids(proj, s)
    _stamp_kubevirt_domain_uuids(clean_topo, kv_domain_uuids)

    bmc_config = _extract_bmc_config(clean_topo, p_id)
    if bmc_config:
        clean_topo["bmc"] = _build_kubevirt_bmc_topo_block(bmc_config, kv_domain_uuids)

    _stamp_effective_dns_ips(clean_topo, kubevirt=True)

    # Never let an empty canvas clusters[] wipe deployed cluster metadata.
    prior = (proj.deployed_topology or {}).get("clusters") or []
    if prior and not (clean_topo.get("clusters") or []):
        clean_topo["clusters"] = copy.deepcopy(prior)

    proj.deployed_topology = clean_topo
    proj.topology = clean_topo
    proj.state = "active"
    proj.deploy_error = "\n".join(errors) if errors else None
    s.commit()
    _notify_client_topology_update(p_id, proj, s)
    notify_project(
        p_id,
        {
            "type": "project-state",
            "state": "active",
            "deploy_error": proj.deploy_error,
        },
    )
    logger.info(
        "Reconfigure %s: kubevirt reconfigure complete%s",
        p_id[:8],
        f" with errors: {errors}" if errors else "",
    )


def _find_gateway_node(topology):
    """Find the NAT port-forward gateway node in a topology."""
    return next(
        (
            n
            for n in topology.get("nodes", [])
            if n.get("type") == "networkNode"
            and n.get("data", {}).get("subtype") == "gateway"
            and n.get("data", {}).get("gatewayMode") == "nat-portforward"
        ),
        None,
    )


def _eip_pf_for_canvas(pf_list, canvas_id: str, route_web: bool) -> list:
    """Port-forwards for one EIP canvas ID (skip 80/443 on route providers)."""
    return [
        pf
        for pf in pf_list
        if pf.get("extIpId") == canvas_id
        and not (route_web and str(pf.get("extPort")) in ("443", "80"))
    ]


def _update_kubevirt_eip_ports(driver, provider, h, p_id, eip_obj, pf_for_eip) -> None:
    from app.services.providers.kubevirt import _project_ns

    ns = _project_ns(provider, p_id)
    driver.update_eip_ports(
        provider,
        h,
        eip_obj.allocation_id,
        [
            {
                "port": int(pf.get("extPort", 443)),
                "target_port": int(pf.get("extPort", 443)),
                "name": f"pf-{i}",
                "protocol": pf.get("proto", "tcp").upper(),
            }
            for i, pf in enumerate(pf_for_eip)
        ],
        namespace=ns,
    )
    logger.info("Reconfigure %s: updated EIP LB ports (kubevirt direct)", p_id[:8])


def _update_transit_eip_ports(
    s, driver, provider, h, p_id, eip_obj, pf_for_eip
) -> None:
    from app.services.eip_service import allocate_transit_ports

    eip_obj.port_map = None
    s.commit()
    port_map = allocate_transit_ports(s, eip_obj, h, pf_for_eip)
    driver.update_eip_ports(
        provider,
        h,
        eip_obj.allocation_id,
        [
            {"port": int(ep), "targetPort": tp, "name": f"pf-{ep}"}
            for ep, tp in port_map.items()
        ],
    )
    logger.info("Reconfigure %s: updated EIP LB ports %s", p_id[:8], port_map)


def _sync_transit_ports(s, provider, h, p_id, gw_node):
    """Allocate transit ports and update EIP LB ports for non-EC2 providers."""
    from app.models.elastic_ip import ElasticIp
    from app.services.deploy_topology import _ROUTE_PROVIDERS
    from app.services.providers import get_provider_driver

    driver = get_provider_driver(provider)
    route_web = getattr(provider, "type", None) in _ROUTE_PROVIDERS
    pf_list = gw_node.get("data", {}).get("portForwards", [])
    eip_map = {
        eip_obj.canvas_eip_id: eip_obj
        for eip_obj in s.query(ElasticIp).filter_by(project_id=p_id)
    }

    for canvas_id, eip_obj in eip_map.items():
        pf_for_eip = _eip_pf_for_canvas(pf_list, canvas_id, route_web)
        if not pf_for_eip:
            continue
        if provider.type == "kubevirt":
            _update_kubevirt_eip_ports(driver, provider, h, p_id, eip_obj, pf_for_eip)
        else:
            _update_transit_eip_ports(s, driver, provider, h, p_id, eip_obj, pf_for_eip)


def _apply_eip_runtime_to_topology(s, p_id, external_ips):
    """Copy DB EIP runtime fields onto topology externalIps for troshkad networking."""
    from app.models.elastic_ip import ElasticIp

    if not external_ips:
        return
    eip_by_canvas = {
        e.canvas_eip_id: e for e in s.query(ElasticIp).filter_by(project_id=p_id).all()
    }
    for ext_ip in external_ips:
        eip = eip_by_canvas.get(ext_ip.get("id", ""))
        if not eip:
            continue
        ext_ip["ip"] = eip.public_ip
        ext_ip["_private_ip"] = eip.private_ip
        if eip.port_map:
            ext_ip["_transit_port_map"] = dict(eip.port_map)
        else:
            ext_ip.pop("_transit_port_map", None)


def _resolve_reconfigure_provider(s, proj, h):
    """Resolve Provider for EIP sync during reconfigure."""
    from app.models.provider import Provider

    if proj.provider_id:
        provider = s.query(Provider).filter_by(id=proj.provider_id).first()
        if provider:
            return provider
    if h.provider_id:
        return s.query(Provider).filter_by(id=h.provider_id).first()
    return None


def _ensure_reconfigure_eips(s, provider, h, p_id, external_ips) -> None:
    """Allocate/associate each canvas EIP on the project."""
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import allocate_eip, associate_eip

    for ext_ip in external_ips:
        canvas_id = ext_ip.get("id", "")
        existing = (
            s.query(ElasticIp)
            .filter_by(project_id=p_id, canvas_eip_id=canvas_id)
            .first()
        )
        eip = existing or allocate_eip(s, provider, p_id, canvas_id, h)
        if eip.state != "associated":
            associate_eip(s, eip, h)


def _sync_eips_for_reconfigure(s, proj, h, p_id, current, errors):
    """Allocate/associate EIPs and sync security groups during reconfigure."""
    external_ips = current.get("externalIps", [])
    if not external_ips:
        return
    try:
        from app.services.eip_service import sync_security_group_rules

        provider = _resolve_reconfigure_provider(s, proj, h)
        if not provider:
            return
        _ensure_reconfigure_eips(s, provider, h, p_id, external_ips)

        gw_node = _find_gateway_node(current)
        if gw_node:
            desired_sg = [
                {
                    "project_id": p_id,
                    "ext_port": int(pf["extPort"]),
                    "protocol": "tcp",
                }
                for pf in gw_node.get("data", {}).get("portForwards", [])
                if pf.get("extPort")
            ]
            sync_security_group_rules(s, provider, desired_sg)

        if provider.type != "ec2" and gw_node:
            _sync_transit_ports(s, provider, h, p_id, gw_node)

        _apply_eip_runtime_to_topology(s, p_id, external_ips)

        import copy
        import json

        from sqlalchemy import text

        new_topo = copy.deepcopy(current)
        s.execute(
            text("UPDATE projects SET topology = :topo WHERE id = :pid"),
            {"topo": json.dumps(new_topo), "pid": p_id},
        )
        s.commit()
        s.refresh(proj)
    except Exception:
        logger.exception("EIP sync failed during reconfigure %s", p_id[:8])
        errors.append("EIP allocation/association failed — check server logs")


def _reconfigure_bmc(h, p_id, deployed, bmc_config, errors):
    """Teardown old BMC and set up new BMC during reconfigure."""
    from app.services.deploy_service import (
        _setup_bmc_via_troshkad,
        _teardown_bmc_via_troshkad,
    )

    deployed_had_bmc = any(
        n.get("type") == "networkNode" and n.get("data", {}).get("networkType") == "bmc"
        for n in deployed.get("nodes", [])
    )
    if deployed_had_bmc:
        try:
            _teardown_bmc_via_troshkad(h, p_id)
        except Exception:
            logger.warning("Reconfigure %s: BMC teardown failed (non-fatal)", p_id[:8])
    if bmc_config:
        try:
            bmc_result = _setup_bmc_via_troshkad(h, p_id, bmc_config)
            if bmc_result is not True:
                errors.append(f"BMC setup failed: {bmc_result}")
        except Exception:
            logger.warning("Reconfigure %s: BMC setup failed (non-fatal)", p_id[:8])
            errors.append("BMC setup failed — check server logs")


def _create_and_start_added_vm(h, p_id, current, vni_map, vm_node) -> None:
    """Create disks + define + optionally start one canvas-added VM."""
    from app.services.deploy_topology import _vm_domain_name

    vd = vm_node.get("data", {})
    vm_data = {
        "node_id": vm_node["id"],
        "name": vd.get("name", "vm"),
        "vcpus": vd.get("vcpus", 2),
        "ram_gb": vd.get("ram", 4),
        "cloud_init": vd.get("cloudInit", False),
        "boot_devices": vd.get("bootDevices"),
        "firmware": vd.get("firmware", "bios"),
        "secure_boot": vd.get("secureBoot", False),
    }
    vm_disks_add = _find_vm_disks(vm_node["id"], current)
    disk_jobs = _create_vm_disks_via_troshkad(h, p_id, vm_data, vm_disks_add)
    for jid in disk_jobs:
        job = wait_for_job(h, jid, timeout=900)
        if job.get("status") == "failed":
            raise RuntimeError(job.get("error") or f"disk create job {jid} failed")
    create_job_id = _create_vm_via_troshkad(h, p_id, vm_data, current, vni_map)
    if not create_job_id:
        raise RuntimeError(f"VM create job was not started for {vm_node['id'][:8]}")
    create_job = wait_for_job(h, create_job_id, timeout=300)
    if create_job.get("status") == "failed":
        err = (create_job.get("result") or {}).get("error") or create_job.get("error")
        raise RuntimeError(err or f"VM create job {create_job_id} failed")
    no_auto_start = {
        e["vmId"] for e in current.get("startOrder", []) if e.get("autoStart") is False
    }
    if vm_node["id"] in no_auto_start:
        return
    vm_name = _vm_domain_name(p_id, vm_node["id"])
    job_id = start_job(h, _VMS_START_PATH, {"domain_name": vm_name})
    wait_for_job(h, job_id, timeout=60)


def _deploy_added_vms(h, p_id, s, current, vni_map, added_vms, errors):
    """Create and start newly added VMs during reconfigure.

    Mirrors :func:`_deploy_added_vms_kubevirt` + :func:`_wait_kubevirt_vms_ready`:
    wait for disk jobs, wait for virt-install to define the domain, then start.
    Caller should invoke :func:`_wait_added_troshkad_vms_ready` before OCP install.
    """
    from app.services.deploy_service import _set_deploy_progress

    _set_deploy_progress(p_id, {"step": "downloading", "detail": "0%"})

    def _progress(downloaded, total):
        pct = f"{int(downloaded / max(total, 1) * 100)}%" if total > 0 else "..."
        _set_deploy_progress(p_id, {"step": "downloading", "detail": pct})

    cache_library_images(current, h, s, progress_callback=_progress)
    _create_seed_isos_via_troshkad(h, p_id, current)
    _set_deploy_progress(p_id, {"step": "creating", "detail": "VMs"})
    for vm_node in added_vms:
        try:
            _create_and_start_added_vm(h, p_id, current, vni_map, vm_node)
        except (TroshkadError, RuntimeError) as e:
            errors.append(f"Failed to add VM {vm_node['id'][:8]}: {e}")


def _broadcast_vm_states(h, p_id, current):
    """Query host for all VM states and broadcast via WebSocket."""
    from app.services.deploy_topology import _vm_domain_name

    try:
        from app.services.troshkad_client import get_all_vm_states

        batch = get_all_vm_states(h) or {}
        vm_states = {}
        for node in (current or {}).get("nodes", []):
            if node.get("type") != "vmNode":
                continue
            dom = _vm_domain_name(p_id, node["id"])
            raw = batch.get(dom, "unknown")
            if raw == "running":
                vm_states[node["id"]] = "running"
            elif raw == "shut_off":
                vm_states[node["id"]] = "stopped"
            else:
                vm_states[node["id"]] = raw
        notify_project(p_id, {"type": "vm-state", "states": vm_states, "progress": {}})
    except Exception:
        pass


def _get_deployed_disk_info(vm_node_id, deployed):
    """Extract library item IDs and sizes from deployed topology disks."""
    dep_disk_libs = {}
    dep_disk_sizes = {}
    dep_vm_node = next(
        (n for n in deployed.get("nodes", []) if n["id"] == vm_node_id),
        None,
    )
    if dep_vm_node:
        dep_disks = _find_vm_disks(vm_node_id, deployed)
        for dd in dep_disks:
            dep_disk_libs[dd["node_id"]] = dd.get("library_item_id")
            dep_disk_sizes[dd["node_id"]] = dd.get("size_gb", 0)
    return dep_disk_libs, dep_disk_sizes


def _resolve_disk_backing(d, pool):
    """Resolve the backing file path for a disk entry."""
    from app.services.deploy_topology import _image_cache_path

    if d.get("source") == "library" and d.get("library_item_id"):
        return _image_cache_path(d["library_item_id"], d["format"], pool=pool), True
    if d.get("source") == "pattern" and d.get("patternId"):
        # Reuse the deploy pipeline's resolver so reconfigure points at the SAME
        # local cache (/local/cache/patterns/, keyed by source_disk_id + the
        # actual stored extension), not a stale hand-built path.
        from app.services.deploy_service import (
            _resolve_disk_backing as _deploy_resolve_backing,
        )

        return _deploy_resolve_backing(d, pool), False
    return None, False


def _classify_single_disk(d, p_id, vm_node_id, dep_disk_libs, dep_disk_sizes, pool):
    """Classify a single disk entry: detect image/size changes and resolve backing."""
    path = _disk_path(p_id, vm_node_id, d["node_id"], d["format"], pool=pool)

    old_lib = dep_disk_libs.get(d["node_id"])
    new_lib = d.get("library_item_id")
    image_changed = old_lib != new_lib and (old_lib or new_lib)
    old_size = dep_disk_sizes.get(d["node_id"], 0)
    size_grew = d["size_gb"] > old_size and old_size > 0
    is_new_disk = (
        d["node_id"] not in dep_disk_libs and d["node_id"] not in dep_disk_sizes
    )

    backing, is_library = _resolve_disk_backing(d, pool)
    info = {
        "path": path,
        "format": d["format"],
        "bus": d["bus"],
        "size_gb": d["size_gb"],
        "backing_file": backing,
        "image_changed": image_changed,
        "size_grew": size_grew,
        "is_new": is_new_disk,
        "is_library": is_library,
    }
    if d.get("rotation_rate") is not None:
        info["rotation_rate"] = d["rotation_rate"]
    return info


def _accumulate_disk_info(info, result):
    """Accumulate a single classified disk into the result dict."""
    disk_entry = {"path": info["path"], "format": info["format"], "bus": info["bus"]}
    if info.get("rotation_rate") is not None:
        disk_entry["rotation_rate"] = info["rotation_rate"]
    result["disk_list"].append(disk_entry)
    if info["image_changed"] or info["size_grew"] or info["is_new"]:
        result["any_disk_changed"] = True
    if info["image_changed"]:
        result["files_to_remove"].append(info["path"])
    if info["is_library"]:
        result["needs_library_download"] = True
    if info["is_new"] or info["image_changed"]:
        result["disks_to_create"].append(
            {
                "path": info["path"],
                "size_gb": info["size_gb"],
                "format": info["format"],
                "backing_file": info["backing_file"],
            }
        )
    if info["size_grew"] and not info["image_changed"]:
        result["disks_to_resize"].append(
            {"path": info["path"], "new_size_gb": info["size_gb"]}
        )


def _detect_disk_changes(p_id, vm_node_id, vm_disks, deployed, pool):
    """Build disk/cdrom lists and detect changes for a single VM."""
    result = {
        "disk_list": [],
        "cdrom_list": [],
        "any_disk_changed": False,
        "needs_library_download": False,
        "files_to_remove": [],
        "disks_to_create": [],
        "disks_to_resize": [],
    }
    if not vm_disks:
        return result

    from app.services.deploy_topology import _image_cache_path

    dep_disk_libs, dep_disk_sizes = _get_deployed_disk_info(vm_node_id, deployed)

    for d in vm_disks:
        if d["format"] == "iso":
            if d.get("library_item_id"):
                result["cdrom_list"].append(
                    _image_cache_path(d["library_item_id"], "iso", pool=pool)
                )
            continue

        info = _classify_single_disk(
            d, p_id, vm_node_id, dep_disk_libs, dep_disk_sizes, pool
        )
        _accumulate_disk_info(info, result)

    return result


def _apply_disk_changes(h, p_id, s, current, changes):
    """Remove old disk files, create new disks, and resize as needed."""
    from app.services.deploy_service import _set_deploy_progress

    if changes["needs_library_download"]:
        _set_deploy_progress(
            p_id,
            {"step": "checking images", "detail": ""},
        )
        cache_library_images(current, h, s)
    if changes["files_to_remove"]:
        try:
            job_id = start_job(
                h, _FILES_REMOVE_PATH, {"paths": changes["files_to_remove"]}
            )
            wait_for_job(h, job_id, timeout=30)
        except TroshkadError as e:
            logger.warning("Failed to remove old disk files: %s", e)
    for dc in changes["disks_to_create"]:
        params = {
            "path": dc["path"],
            "size_gb": dc["size_gb"],
            "format": dc["format"],
        }
        if dc["backing_file"]:
            params["backing_file"] = dc["backing_file"]
        try:
            job_id = start_job(h, "/disks/create", params)
            wait_for_job(h, job_id, timeout=300)
        except TroshkadError as e:
            logger.warning("Failed to create disk %s: %s", dc["path"], e)
    for dr in changes["disks_to_resize"]:
        try:
            job_id = start_job(h, "/disks/resize", dr)
            wait_for_job(h, job_id, timeout=60)
        except TroshkadError as e:
            logger.warning("Failed to resize disk %s: %s", dr["path"], e)


def _nic_nested_mac_sig(nics: list[dict] | None) -> list[tuple]:
    """Stable signature of bridge/mac + nested-MAC trust flag for reconfigure diffs."""
    return sorted(
        (
            (n.get("bridge") or ""),
            (n.get("mac") or "").lower(),
            bool(n.get("allow_nested_macs")),
        )
        for n in (nics or [])
    )


def _vm_config_unchanged(
    current_cfg,
    boot_devs,
    vm,
    current_bridges,
    desired_bridges,
    desired_disks,
    cdrom_list,
    desired_nics: list[dict] | None = None,
) -> bool:
    """True when live troshkad config already matches the desired topology."""
    if not (
        current_cfg["boot_devs"] == boot_devs
        and current_cfg["vcpus"] == vm["vcpus"]
        and current_cfg["ram_mb"] == vm["ram_gb"] * 1024
        and current_bridges == desired_bridges
        and current_cfg["disks"] == desired_disks
        and sorted(current_cfg.get("cdroms", [])) == sorted(cdrom_list)
    ):
        return False
    if desired_nics is None:
        return True
    return _nic_nested_mac_sig(current_cfg.get("nics")) == _nic_nested_mac_sig(
        desired_nics
    )


def _vm_reconfigure_needs_restart(
    current_cfg,
    boot_devs,
    vm,
    current_bridges,
    desired_bridges,
    desired_disks,
    cdrom_list,
    restart_vm_ids,
) -> bool:
    """Decide whether reconfigure must restart the domain (vs disk-only hotplug)."""
    disk_only_change = (
        current_cfg["disks"] != desired_disks
        and current_cfg["boot_devs"] == boot_devs
        and current_cfg["vcpus"] == vm["vcpus"]
        and current_cfg["ram_mb"] == vm["ram_gb"] * 1024
        and current_bridges == desired_bridges
        and sorted(current_cfg.get("cdroms", [])) == sorted(cdrom_list)
    )
    needs_restart = (
        vm["node_id"] in restart_vm_ids
        or current_cfg["boot_devs"] != boot_devs
        or current_cfg["vcpus"] != vm["vcpus"]
        or current_cfg["ram_mb"] != vm["ram_gb"] * 1024
        or current_bridges != desired_bridges
    )
    return needs_restart and not disk_only_change


def _reconfigure_existing_vm_missing_config(current, vm, diff) -> bool:
    """If live config is missing, queue the VM as added. Returns True if handled."""
    vm_node = next(
        (n for n in current.get("nodes", []) if n["id"] == vm["node_id"]),
        None,
    )
    if vm_node:
        diff["added_vms"].append(vm_node)
    return True


def _reconfigure_existing_vm(
    h, p_id, s, current, deployed, vm, vni_map, restart_vm_ids, pool, diff, errors
):
    """Handle reconfiguration of a single existing VM."""
    from app.services.deploy_service import _set_deploy_progress
    from app.services.deploy_topology import _resolve_boot_devs, _vm_domain_name

    dom = _vm_domain_name(p_id, vm["node_id"])
    vm_disks = _find_vm_disks(vm["node_id"], current)
    boot_devs = _resolve_boot_devs(vm, vm_disks, current)
    vm_networks = _find_vm_networks(vm["node_id"], current, vni_map, p_id)
    nics = []
    for n in vm_networks:
        nic = {
            "bridge": n["bridge"],
            "mac": n["mac"],
            "model": n.get("model", "virtio"),
        }
        if n.get("allow_nested_macs"):
            nic["allow_nested_macs"] = True
        nics.append(nic)
    nics = nics or None

    changes = _detect_disk_changes(p_id, vm["node_id"], vm_disks, deployed, pool)
    disk_list = changes["disk_list"]
    cdrom_list = changes["cdrom_list"]

    if vm.get("cloud_init"):
        cdrom_list.append(_seed_path(p_id, vm["node_id"], pool=pool))
    if changes["any_disk_changed"]:
        _apply_disk_changes(h, p_id, s, current, changes)

    current_cfg = troshkad_get_vm_config(h, dom)
    if not current_cfg:
        _reconfigure_existing_vm_missing_config(current, vm, diff)
        return

    desired_nics = []
    for n in vm_networks or []:
        dn = {"bridge": n["bridge"], "mac": n["mac"]}
        if n.get("allow_nested_macs"):
            dn["allow_nested_macs"] = True
        desired_nics.append(dn)
    current_bridges = sorted(n["bridge"] for n in current_cfg["nics"])
    desired_bridges = sorted(n["bridge"] for n in desired_nics)
    desired_disks = [d["path"] for d in disk_list]
    nested_mac_changed = _nic_nested_mac_sig(
        current_cfg.get("nics")
    ) != _nic_nested_mac_sig(desired_nics)
    if _vm_config_unchanged(
        current_cfg,
        boot_devs,
        vm,
        current_bridges,
        desired_bridges,
        desired_disks,
        cdrom_list,
        desired_nics,
    ):
        logger.debug(
            "Reconfigure %s: VM %s unchanged, skipping",
            p_id[:8],
            vm["name"],
        )
        return

    logger.info(
        "Reconfigure %s: VM %s changed — boot_devs:%s vcpus:%s ram:%s bridges:%s disks:%s cdroms:%s nested_macs:%s",
        p_id[:8],
        vm["name"],
        current_cfg["boot_devs"] != boot_devs,
        current_cfg["vcpus"] != vm["vcpus"],
        current_cfg["ram_mb"] != vm["ram_gb"] * 1024,
        current_bridges != desired_bridges,
        current_cfg["disks"] != desired_disks,
        sorted(current_cfg.get("cdroms", [])) != sorted(cdrom_list),
        nested_mac_changed,
    )
    _set_deploy_progress(p_id, {"step": "reconfiguring", "detail": vm["name"]})
    needs_restart = _vm_reconfigure_needs_restart(
        current_cfg,
        boot_devs,
        vm,
        current_bridges,
        desired_bridges,
        desired_disks,
        cdrom_list,
        restart_vm_ids,
    )
    if nested_mac_changed:
        needs_restart = True
    try:
        troshkad_reconfigure_vm(
            h,
            dom,
            boot_devs=boot_devs,
            vcpus=vm["vcpus"],
            ram_mb=vm["ram_gb"] * 1024,
            nics=nics,
            disks=disk_list,
            cdroms=cdrom_list,
            restart=needs_restart,
        )
    except TroshkadError as e:
        errors.append(f"Failed to reconfigure {dom}: {e}")


def _finalize_reconfigure(s, proj, h, p_id, current, deployed, errors):
    """Commit final reconfigure state: BMC, topology, notifications."""
    import copy

    from app.services.deploy_service import _delete_deploy_progress
    from app.services.deploy_topology import _extract_bmc_config
    from app.services.placement import sync_host_capacity
    from app.services.ws_pubsub import notify_project

    sync_host_capacity(s, h)

    bmc_config = _extract_bmc_config(current, p_id)
    _reconfigure_bmc(h, p_id, deployed, bmc_config, errors)

    s.refresh(proj)
    final_topo = proj.topology or {}

    proj.state = "active"
    if not errors:
        deployed_topo = copy.deepcopy(final_topo)
        # Never let an empty canvas `clusters` list wipe a non-empty DEPLOYED one:
        # the canvas topology can transiently drift empty, and propagating that
        # into deployed_topology corrupts the cluster metadata (the project then
        # misclassifies as bastion -> reconfigure 400s -> Apply Changes dead).
        # Preserve the prior deployed clusters when the incoming topology lost them.
        prior_clusters = (deployed or {}).get("clusters") or []
        if prior_clusters and not (deployed_topo.get("clusters") or []):
            deployed_topo["clusters"] = copy.deepcopy(prior_clusters)
        if bmc_config:
            deployed_topo["bmc"] = {
                "username": bmc_config["bmc_network"].get("bmcUsername", "admin"),
                "password": bmc_config["bmc_network"].get("bmcPassword", "password"),
                "vms": {
                    vm["node_id"]: {
                        "ip": vm["bmc_ip"],
                        "redfish_url": f"redfish-virtualmedia://{vm['bmc_ip']}:8000/redfish/v1/Systems/{vm['domain_name']}",
                        "ipmi_address": f"{vm['bmc_ip']}:623",
                    }
                    for vm in bmc_config["vms"]
                },
            }
        proj.deployed_topology = deployed_topo
        proj.deploy_error = None
    else:
        proj.deploy_error = "\n".join(errors)
    s.commit()
    _delete_deploy_progress(p_id)
    notify_project(
        p_id,
        {
            "type": "project-state",
            "state": "active",
            "deploy_error": proj.deploy_error,
        },
    )
    _broadcast_vm_states(h, p_id, current)
    logger.info(
        "Reconfigure %s complete%s",
        p_id[:8],
        f" with errors: {errors}" if errors else "",
    )


def _setup_reconfigure_networking(h, p_id, current, vni_map, s, proj):
    from app.services.deploy_service import (
        _delete_deploy_progress,
        _get_network_lock,
        _set_deploy_progress,
    )

    _set_deploy_progress(p_id, {"step": "networking", "detail": "configuring"})
    with _get_network_lock(h.id):
        net_result = _setup_networks_via_troshkad(h, current, vni_map, s, p_id)
    if net_result is not True:
        proj.state = "error"
        proj.deploy_error = f"Network setup failed: {net_result}"
        s.commit()
        _delete_deploy_progress(p_id)
        return False
    return True


def _cache_images_and_metadata(h, p_id, current, vni_map, s):
    from app.services.deploy_service import (
        _set_deploy_progress,
        _setup_metadata_via_troshkad,
    )

    _set_deploy_progress(p_id, {"step": "downloading", "detail": "0%"})

    def _reconfig_dl_progress(downloaded, total):
        pct = f"{int(downloaded / max(total, 1) * 100)}%" if total > 0 else "..."
        _set_deploy_progress(p_id, {"step": "downloading", "detail": pct})

    cache_library_images(current, h, s, progress_callback=_reconfig_dl_progress)

    _set_deploy_progress(
        p_id,
        {"step": "cloud-init", "detail": "deploying metadata service"},
    )
    try:
        _setup_metadata_via_troshkad(h, p_id, current, vni_map)
        logger.info("Reconfigure %s: metadata service deployed", p_id[:8])
    except Exception:
        logger.exception(
            "Reconfigure %s: metadata service deployment failed (non-fatal)",
            p_id[:8],
        )
    _setup_pxe_via_troshkad(h, current, vni_map, p_id)


def _create_bmc_bridge_if_needed(h, p_id, current, bmc_config):
    _ = current
    net_data = bmc_config["bmc_network"]
    cidr = net_data.get("cidr", "192.168.100.0/24")
    try:
        bj = start_job(
            h,
            "/bmc/create-bridge",
            {
                "project_id": p_id,
                "bmc_cidr": cidr,
                "bmc_gateway_ip": cidr.rsplit(".", 1)[0] + ".1",
                "vms": [{"bmc_ip": vm["bmc_ip"]} for vm in bmc_config["vms"]],
            },
        )
        wait_for_job(h, bj, timeout=30)
    except TroshkadError:
        logger.warning(
            "Reconfigure %s: BMC bridge creation failed (non-fatal)", p_id[:8]
        )


def _remove_vms_from_reconfigure(h, p_id, diff, vm_dir_path):
    from app.services.deploy_topology import _vm_domain_name

    for node in diff["removed_vms"]:
        dom = _vm_domain_name(p_id, node["id"])
        troshkad_undefine_vm(h, dom)
        try:
            job_id = start_job(
                h,
                _FILES_REMOVE_PATH,
                {
                    "paths": [
                        f"{vm_dir_path}/{node['id'][:8]}-{suffix}" for suffix in ["*"]
                    ]
                },
            )
            wait_for_job(h, job_id, timeout=15)
        except TroshkadError:
            pass


def _get_storage_pool_for_host(h, s):
    if h.storage_pool_id:
        from app.models.storage_pool import StoragePool

        return s.query(StoragePool).filter_by(id=h.storage_pool_id).first()
    return None


def _reconfigure_process_vms(
    h, p_id, s, proj, current, deployed, vni_map, restart_vm_ids, pool, diff, errors
):
    """Update existing VMs and deploy newly added VMs during reconfigure."""
    from app.services.deploy_topology import vm_ids_needing_redeploy

    vms = _extract_vms(current)
    added_ids = {n["id"] for n in diff["added_vms"]}
    removed_ids = {n["id"] for n in diff["removed_vms"]}
    redeploy_ids = vm_ids_needing_redeploy(current, deployed)
    for vm in vms:
        if vm["node_id"] in added_ids or vm["node_id"] in removed_ids:
            continue
        if vm["node_id"] in redeploy_ids:
            _redeploy_vm_during_reconfigure(h, s, proj, p_id, vm["node_id"], errors)
            continue
        _reconfigure_existing_vm(
            h,
            p_id,
            s,
            current,
            deployed,
            vm,
            vni_map,
            restart_vm_ids,
            pool,
            diff,
            errors,
        )

    if diff["added_vms"]:
        _deploy_added_vms(h, p_id, s, current, vni_map, diff["added_vms"], errors)


def _showroom_config_changed(cur: dict | None, dep: dict | None) -> bool:
    """Whether the showroom container node's deployable config differs from what
    is currently deployed (tabs / init+pod containers / content). Position and
    other cosmetic fields are ignored."""
    if not cur:
        return False
    if not dep:
        return True
    keys = (
        "showroomTabs",
        "initContainers",
        "podContainers",
        "contentRepo",
        "contentRef",
        "buildContent",
    )
    cd, dd = cur.get("data", {}), dep.get("data", {})
    return any(cd.get(k) != dd.get(k) for k in keys)


def _prepare_showroom_topology(
    h, p_id: str, current: dict, cur: dict, vni_map: dict, s
):
    """Regenerate the showroom container spec + provider routes into ``current`` and
    persist it, so the container redeploy (which reloads topology from the DB) sees
    the complete, current spec.

    The frontend materialization is incomplete for cluster terminals / app-proxy, so
    we rebuild the showroom node's init/pod containers + nginx/ui-config from the
    authoritative backend generator, (re)inject the gateway showroom forward, and
    create the provider routes (which also fills the app-proxy console tab URL into
    the ui-config)."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.services.deploy_service import _deploy_create_provider_routes
    from app.services.deploy_topology import (
        build_vms_def_from_topology,
        inject_showroom_gateway_port_forwards,
    )
    from app.services.showroom_scaffold import (
        SHOWROOM_ACCESS_TOKEN_KEY,
        regenerate_showroom_containers,
    )

    vms_def, vm_name_to_id = build_vms_def_from_topology(current)
    proj = s.query(Project).filter_by(id=p_id).first()
    token = ""
    if proj is not None:
        token = str(
            (proj.deployed_topology or {}).get(SHOWROOM_ACCESS_TOKEN_KEY)
            or current.get(SHOWROOM_ACCESS_TOKEN_KEY)
            or ""
        ).strip()
    regenerate_showroom_containers(
        cur, vms_def, vm_name_to_id, access_token=token or None
    )
    provider = getattr(h, "provider_type", None) or ""
    inject_showroom_gateway_port_forwards(current, vni_map, provider)
    if token:
        current[SHOWROOM_ACCESS_TOKEN_KEY] = token
    _deploy_create_provider_routes(s, p_id, current, host=h)

    if proj is not None:
        proj.topology = current
        flag_modified(proj, "topology")
        s.commit()


def _reconfigure_showroom(
    h, p_id: str, current: dict, deployed: dict, vni_map: dict, s, errors: list
):
    """Regenerate + redeploy the showroom container when its config changed
    (invisible to the VM/network diff), then RE-ESTABLISH its infra networking +
    gateway port-forward (the redeploy destroys the pod, dropping its infra IP + the
    gateway DNAT) and (re)inject the cluster terminal's kubeconfig. Best-effort: a
    failure is recorded but doesn't fail the reconfigure."""
    from app.services.deploy_service import (
        _deploy_create_provider_routes,
        _inject_stored_cluster_kubeconfigs,
        _setup_networks_via_troshkad,
        redeploy_container_bg,
    )
    from app.services.deploy_topology import build_vms_def_from_topology
    from app.services.showroom_scaffold import (
        SHOWROOM_ACCESS_TOKEN_KEY,
        _find_showroom_container,
        regenerate_showroom_containers,
    )

    cur = _find_showroom_container(current)
    if not cur:
        return
    # Regenerate the showroom spec from its tabs (authoritative) BEFORE the diff:
    # the frontend never materializes the cluster-terminal wetty container and its
    # canvas auto-save overwrites the backend-regenerated podContainers, so an
    # incomplete persisted spec would look "unchanged" vs a likewise-incomplete
    # deployed spec and the terminal would never (re)deploy. Regenerating first
    # makes the diff reflect the real spec that should be running.
    vms_def, vm_name_to_id = build_vms_def_from_topology(current)
    token = str(
        (deployed or {}).get(SHOWROOM_ACCESS_TOKEN_KEY)
        or current.get(SHOWROOM_ACCESS_TOKEN_KEY)
        or ""
    ).strip()
    if token:
        current[SHOWROOM_ACCESS_TOKEN_KEY] = token
    regenerate_showroom_containers(
        cur, vms_def, vm_name_to_id, access_token=token or None
    )
    if not _showroom_config_changed(cur, _find_showroom_container(deployed)):
        return
    try:
        # Rebuild the showroom spec (containers/nginx/ui) + provider routes from the
        # authoritative backend generator and persist it BEFORE the redeploy, which
        # reloads topology from the DB — otherwise the pod is recreated from the
        # incomplete frontend-materialized spec (missing cluster-terminal container,
        # unfilled console proxy URL, stale oc-fetch command). This also fills the
        # app-proxy console tab URL into the ui-config the redeployed pod serves.
        _prepare_showroom_topology(h, p_id, current, cur, vni_map, s)
        # Set up project networking BEFORE the redeploy. The pod (re)attach adds the
        # showroom infra-veth forward rules (vishowroomh -> lab bridges — how oc and
        # the console proxy reach the cluster net) into the project netns forward
        # chain, and _setup_networks_via_troshkad RE-INITS that chain (policy drop).
        # Running network setup first means the pod attach's reachability rules are
        # added LAST and survive — matching first-deploy order (network setup then
        # pod create). The showroom infra IP is deterministic (.3), so the gateway
        # 443->showroom forward set here stays valid across the redeploy.
        _setup_networks_via_troshkad(h, current, vni_map, s, p_id)
        redeploy_container_bg(p_id, cur["id"])
        # _setup_networks_via_troshkad flushed the host `troshka-pre-<pid>` chain,
        # wiping the transit DNAT that route creation added. Re-create the provider
        # routes AFTER network setup so the host transit forward (ext port -> gateway)
        # survives — otherwise the OCP Route goes dead again. The standalone transit
        # port is deterministic (first free, no EIP), so this reuses the same port and
        # the Route/Service/URL fill are idempotent.
        _deploy_create_provider_routes(s, p_id, current, host=h)
        _inject_stored_cluster_kubeconfigs(h, p_id, current, deployed)
    except Exception as e:  # noqa: BLE001
        # Best-effort; surfaced via errors list.
        logger.exception("Reconfigure %s: showroom redeploy failed", p_id[:8])
        errors.append(f"Showroom redeploy failed: {e}")


def _empty_topo_diff() -> dict:
    return {
        "added_vms": [],
        "removed_vms": [],
        "changed_vms": [],
        "added_networks": [],
        "removed_networks": [],
        "has_changes": False,
    }


def _do_reconfigure_troshkad(
    s, proj, h, p_id: str, current: dict, deployed: dict, restart_vm_ids
) -> None:
    """Troshkad-host reconfigure path (networks, VMs, showroom, OCP stamp)."""
    from app.services.deploy_topology import _extract_bmc_config

    vni_map = dict(proj.vni_map or {})
    diff = diff_topologies(current, deployed) if deployed else _empty_topo_diff()
    errors: list = []
    _sync_eips_for_reconfigure(s, proj, h, p_id, current, errors)

    if not _setup_reconfigure_networking(h, p_id, current, vni_map, s, proj):
        return

    has_vm_changes = (
        diff.get("added_vms") or diff.get("removed_vms") or diff.get("changed_vms")
    )
    if has_vm_changes:
        _cache_images_and_metadata(h, p_id, current, vni_map, s)

    bmc_config = _extract_bmc_config(current, p_id)
    if bmc_config and has_vm_changes:
        _create_bmc_bridge_if_needed(h, p_id, current, bmc_config)

    pool = _get_storage_pool_for_host(h, s)
    _remove_vms_from_reconfigure(h, p_id, diff, _vm_dir(p_id, pool=pool))
    _reconfigure_process_vms(
        h, p_id, s, proj, current, deployed, vni_map, restart_vm_ids, pool, diff, errors
    )

    skip_new_ocp_install = False
    if diff.get("added_vms"):
        wait_err = _wait_added_troshkad_vms_ready(h, p_id, diff["added_vms"], current)
        if wait_err:
            errors.append(wait_err)
            skip_new_ocp_install = True

    _reconfigure_showroom(h, p_id, current, deployed, vni_map, s, errors)
    new_ocp_clusters = _stamp_new_ocp_cluster_configs(s, proj, current, deployed)
    if skip_new_ocp_install:
        new_ocp_clusters = []
    _finalize_reconfigure(s, proj, h, p_id, current, deployed, errors)
    _start_new_ocp_cluster_installs(s, proj, h, p_id, current, new_ocp_clusters)


def _fail_reconfigure_bg(s, p_id: str, exc: Exception) -> None:
    """Mark project error after a reconfigure-background exception."""
    from app.services.deploy_service import _delete_deploy_progress

    logger.exception("Reconfigure %s failed", p_id[:8])
    proj = s.query(Project).filter_by(id=p_id).first()
    if proj:
        proj.state = "error"
        proj.deploy_error = str(exc)[:500] or "Reconfigure failed"
        s.commit()
        notify_project(
            p_id,
            {
                "type": "project-state",
                "state": "error",
                "deploy_error": proj.deploy_error,
            },
        )
    _delete_deploy_progress(p_id)


@quota_operations.unsupported_job
def _do_reconfigure_bg(p_id: str, h_id: str, restart_vm_ids: list | set):
    from app.core.database import SessionLocal
    from app.services.ocp.cluster_topology_heal import (
        freeze_deployed_cluster_ocp_versions,
    )

    s = SessionLocal()
    try:
        proj = s.query(Project).filter_by(id=p_id).first()
        h = s.query(Host).filter_by(id=h_id).first()
        if not proj or not h:
            return

        current = proj.topology or {}
        deployed = proj.deployed_topology or {}
        freeze_deployed_cluster_ocp_versions(current, deployed)

        if h.host_type == "kubevirt-cluster":
            s.close()
            _do_reconfigure_kubevirt(p_id, h_id, current, deployed)
            return

        _do_reconfigure_troshkad(s, proj, h, p_id, current, deployed, restart_vm_ids)
    except Exception as exc:
        _fail_reconfigure_bg(s, p_id, exc)
    finally:
        s.close()


@router.post(
    "/{project_id}/vms/{vm_id}/redeploy",
    responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}, 507: {}},
)
def redeploy_vm(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Destroy and recreate a single VM in a background thread."""
    quota_operations.deny_unsupported("Individual VM redeploy")
    project, host = _get_project_and_host(project_id, user, db, check_disk=True)
    _check_library_items_ready(project.topology or {}, db)

    p_id = project.id
    host_id = host.id
    target_vm_id = vm_id

    from app.core.redis import enqueue_job
    from app.workers.jobs import job_vm_redeploy_bg

    enqueue_job(
        job_vm_redeploy_bg,
        p_id,
        host_id,
        target_vm_id,
        project_id=p_id,
        host_id=host_id,
    )
    return {"status": "redeploying"}


def _cleanup_old_vm_files(h, p_id, target_vm_id, topology):
    """Remove old disk and seed files for a VM being redeployed."""
    vm_disks_to_remove = _find_vm_disks(target_vm_id, topology or {})
    paths_to_remove = []
    for d in vm_disks_to_remove:
        if d["format"] != "iso":
            paths_to_remove.append(
                _disk_path(p_id, target_vm_id, d["node_id"], d["format"])
            )
    paths_to_remove.append(_seed_path(p_id, target_vm_id))
    try:
        job_id = start_job(h, _FILES_REMOVE_PATH, {"paths": paths_to_remove})
        wait_for_job(h, job_id, timeout=15)
    except TroshkadError as e:
        from app.services.deploy_topology import _vm_domain_name

        logger.warning(
            "Redeploy %s: failed to remove old files: %s",
            _vm_domain_name(p_id, target_vm_id),
            e,
        )


def _build_redeploy_vm_data(vm_node):
    """Build vm_data dict from a topology vm_node for redeploy."""
    vdata = vm_node.get("data", {})
    return {
        "node_id": vm_node["id"],
        "name": vdata.get("name", "vm"),
        "vcpus": vdata.get("vcpus", 2),
        "ram_gb": vdata.get("ram", 4),
        "cloud_init": vdata.get("cloudInit", False),
        "boot_devices": vdata.get("bootDevices"),
        "firmware": vdata.get("firmware", "bios"),
        "secure_boot": vdata.get("secureBoot", False),
        "machine_type": vdata.get("machineType") or "",
        "video_model": vdata.get("videoModel", "virtio"),
        "input_model": vdata.get("inputModel", "virtio"),
        "uuid": vdata.get("smbiosUuid") or vdata.get("uuid"),
    }


def _find_vm_node_in_topology(topology, target_vm_id):
    return next(
        (
            n
            for n in (topology or {}).get("nodes", [])
            if n["id"] == target_vm_id and n.get("type") == "vmNode"
        ),
        None,
    )


def _build_connected_topology(topology, target_vm_id):
    edges = (topology or {}).get("edges", [])
    vm_connected_ids = set()
    for edge in edges:
        src, tgt = edge.get("source"), edge.get("target")
        if src == target_vm_id:
            vm_connected_ids.add(tgt)
        elif tgt == target_vm_id:
            vm_connected_ids.add(src)
    return {
        "nodes": [
            n for n in (topology or {}).get("nodes", []) if n["id"] in vm_connected_ids
        ]
    }


def _cache_redeploy_images(h, s, vm_topo, dom):
    _redeploy_progress[dom] = {"step": "downloading", "detail": "0%"}

    def _progress(downloaded, total):
        pct = f"{int(downloaded / max(total, 1) * 100)}%" if total > 0 else "..."
        _redeploy_progress[dom] = {"step": "downloading", "detail": pct}

    cache_library_images(vm_topo, h, s, progress_callback=_progress)


def _wait_redeploy_disk_jobs(h, job_ids):
    """Wait for troshkad disk-create jobs started during redeploy."""
    for jid in job_ids or []:
        job = wait_for_job(h, jid, timeout=900)
        if job.get("status") == "failed":
            err = job.get("result", {}).get("error", "disk create failed")
            raise TroshkadError(f"Disk creation failed: {err}")


def _create_redeploy_vm(h, p_id, vm_node, topology, vni_map, pool, target_vm_id, dom):
    vm_only_topo = {"nodes": [vm_node], "edges": []}
    _redeploy_progress[dom] = {"step": "creating", "detail": "cloud-init seed ISO"}
    _create_seed_isos_via_troshkad(h, p_id, vm_only_topo, pool)

    _redeploy_progress[dom] = {"step": "creating", "detail": "VM disks"}
    vm_data = _build_redeploy_vm_data(vm_node)
    disk_cache = "none" if pool and pool.mode.startswith("shared") else None
    vm_disks = _find_vm_disks(target_vm_id, topology or {})
    disk_jobs = _create_vm_disks_via_troshkad(h, p_id, vm_data, vm_disks, pool)
    _wait_redeploy_disk_jobs(h, disk_jobs)

    _redeploy_progress[dom] = {"step": "creating", "detail": "VM definition"}
    job_id = _create_vm_via_troshkad(
        h, p_id, vm_data, topology or {}, vni_map, pool, disk_cache
    )
    if not job_id:
        raise TroshkadError("VM create job was not started")
    job = wait_for_job(h, job_id, timeout=300)
    if job.get("status") == "failed":
        err = job.get("result", {}).get("error", "unknown")
        raise TroshkadError(f"VM creation failed: {err}")


def _vm_state_for_ws(raw_state: str) -> str:
    if raw_state == "running":
        return "running"
    if raw_state in (_SHUT_OFF_STATE, "shut_off", "stopped"):
        return "stopped"
    return raw_state


def _notify_redeploy_vm_state(p_id: str, vm_id: str, raw_state: str):
    notify_project(
        p_id,
        {
            "type": "vm-state",
            "states": {vm_id: _vm_state_for_ws(raw_state)},
            "progress": {},
        },
    )


def _start_vm_if_needed(h, dom, was_running, vm_node):
    vdata = vm_node.get("data", {})
    should_start = was_running or vdata.get("powerOnAtDeploy", True)
    if not should_start:
        return False
    job_id = start_job(h, _VMS_START_PATH, {"domain_name": dom})
    wait_for_job(h, job_id, timeout=60)
    return True


_CDI_API = "cdi.kubevirt.io"
_TROSHKA_CR_VERSION = "v1alpha1"


def _kubevirt_redeploy_pvc_names(cr_name: str, vm_spec: dict) -> list[str]:
    """PVC names the operator creates for a TroshkaVM spec."""
    names = [
        f"{cr_name}-disk-{_short_disk_id(disk['id'])}"
        for disk in vm_spec.get("disks", [])
        if disk.get("id")
    ]
    if vm_spec.get("cdrom", {}).get("s3Path"):
        names.append(f"{cr_name}-cdrom")
    return names


def _kubevirt_vm_was_running(
    p_id: str, target_vm_id: str, custom_api, ns: str, cr_name: str
) -> bool:
    """Return whether the VM was running before redeploy."""
    from app.services.ws_pubsub import get_cached_vm_states

    cached = get_cached_vm_states(p_id)
    if cached:
        state = cached.get("states", {}).get(target_vm_id, "")
        if state == "running":
            return True
        if state in ("stopped", _SHUT_OFF_STATE, "shut_off"):
            return False

    try:
        vm = custom_api.get_namespaced_custom_object(  # type: ignore[assignment]
            group=_TROSHKA_DOMAIN,
            version=_TROSHKA_CR_VERSION,
            namespace=ns,
            plural="troshkavms",
            name=cr_name,
        )
        return vm.get("status", {}).get("state") == "Running"  # type: ignore[union-attr]
    except Exception:
        return True


def _delete_troshkavm_cr(custom_api, ns: str, cr_name: str) -> bool:
    """Delete a TroshkaVM CR so the operator tears down disks and the KubeVirt VM."""
    from kubernetes.client.exceptions import ApiException

    from app.services.native_origin_checkpoints import remove_child

    if remove_child(custom_api, ns, cr_name):
        return True

    try:
        custom_api.delete_namespaced_custom_object(
            group=_TROSHKA_DOMAIN,
            version=_TROSHKA_CR_VERSION,
            namespace=ns,
            plural="troshkavms",
            name=cr_name,
        )
    except ApiException as e:
        if e.status != 404:
            raise
    return False


def _wait_troshkavm_deleted(
    custom_api, ns: str, cr_name: str, timeout: int = 120
) -> None:
    """Poll until the TroshkaVM CR is gone."""
    import time

    from kubernetes.client.exceptions import ApiException

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            custom_api.get_namespaced_custom_object(
                group=_TROSHKA_DOMAIN,
                version=_TROSHKA_CR_VERSION,
                namespace=ns,
                plural="troshkavms",
                name=cr_name,
            )
        except ApiException as e:
            if e.status == 404:
                return
            raise
        time.sleep(2)
    raise TimeoutError(f"TroshkaVM {cr_name} not deleted within {timeout}s")


def _wait_kubevirt_pvcs_deleted(
    core_api, ns: str, pvc_names: list[str], timeout: int = 600
) -> None:
    """Poll until redeploy disk PVCs are removed."""
    import time

    from kubernetes.client.exceptions import ApiException

    if not pvc_names:
        return
    deadline = time.time() + timeout
    remaining: list[str] = []
    while time.time() < deadline:
        remaining = []
        for pvc_name in pvc_names:
            try:
                core_api.read_namespaced_persistent_volume_claim(
                    name=pvc_name, namespace=ns
                )
                remaining.append(pvc_name)
            except ApiException as e:
                if e.status != 404:
                    raise
        if not remaining:
            return
        time.sleep(3)
    raise TimeoutError(f"PVCs not deleted within {timeout}s: {', '.join(remaining)}")


def _build_kubevirt_troshkavm_cr(
    cr_name: str,
    ns: str,
    project_id: str,
    vm_spec: dict,
    owner_refs: list | None,
    labels: dict | None,
) -> dict:
    """Build a TroshkaVM CR body for create after redeploy."""
    return {
        "apiVersion": f"{_TROSHKA_DOMAIN}/{_TROSHKA_CR_VERSION}",
        "kind": "TroshkaVM",
        "metadata": {
            "name": cr_name,
            "namespace": ns,
            "ownerReferences": owner_refs or [],
            "labels": labels or {"troshka-project": project_id[:8]},
        },
        "spec": vm_spec,
    }


def _create_troshkavm_cr(custom_api, ns: str, body: dict) -> None:
    """Create a TroshkaVM CR."""
    from kubernetes.client.exceptions import ApiException

    try:
        custom_api.create_namespaced_custom_object(
            group=_TROSHKA_DOMAIN,
            version=_TROSHKA_CR_VERSION,
            namespace=ns,
            plural="troshkavms",
            body=body,
        )
    except ApiException as e:
        if e.status != 409:
            raise


def _wait_troshkavm_redeploy_ready(
    custom_api, ns: str, cr_name: str, dom: str, timeout: int = 900
) -> str:
    """Poll until operator finishes redeploy. Returns final TroshkaVM state."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            vm = custom_api.get_namespaced_custom_object(  # type: ignore[assignment]
                group=_TROSHKA_DOMAIN,
                version=_TROSHKA_CR_VERSION,
                namespace=ns,
                plural="troshkavms",
                name=cr_name,
            )
        except Exception:
            _redeploy_progress[dom] = {"step": "creating", "detail": "waiting"}
            time.sleep(3)
            continue

        state = vm.get("status", {}).get("state", "")  # type: ignore[union-attr]
        if state == "Error":
            msg = vm.get("status", {}).get("message", "redeploy failed")  # type: ignore[union-attr]
            raise RuntimeError(msg)
        if state in ("Running", "Stopped"):
            return state
        _redeploy_progress[dom] = {
            "step": "creating",
            "detail": state or "provisioning",
        }
        time.sleep(5)
    raise TimeoutError(f"TroshkaVM {cr_name} not ready within {timeout}s")


def _resolve_kubevirt_topology_for_redeploy(_proj, h, s, topology: dict) -> None:
    """Resolve disk S3 paths on topology before rebuilding TroshkaVM spec."""
    from app.models.provider import Provider as ProviderModel
    from app.services.deploy_service import (
        DeployError,
        _resolve_disk_s3_paths,
        _setup_kubevirt_s3_clients,
    )

    provider = (
        s.query(ProviderModel).filter_by(id=h.provider_id).first()
        if h.provider_id
        else None
    )
    if not provider:
        raise DeployError(_NO_PROVIDER_FOR_HOST)

    (
        _s3_config,
        _central_s3_config,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    ) = _setup_kubevirt_s3_clients()
    _resolve_disk_s3_paths(
        topology,
        s,
        h.provider_id,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    )


def _execute_kubevirt_vm_redeploy(
    h,
    s,
    proj,
    p_id: str,
    target_vm_id: str,
    *,
    update_deployed_topology: bool = True,
) -> None:
    """Destroy and recreate a KubeVirt VM with fresh disks."""
    from app.models.provider import Provider as ProviderModel
    from app.services.deploy_topology import (
        _extract_vms,
        _vm_domain_name,
        inject_showroom_gateway_port_forwards,
    )

    dom = _vm_domain_name(p_id, target_vm_id)
    topology = proj.topology or {}
    inject_showroom_gateway_port_forwards(topology, proj.vni_map or {}, "kubevirt")
    _resolve_kubevirt_topology_for_redeploy(proj, h, s, topology)

    vm_node = _find_vm_node_in_topology(topology, target_vm_id)
    if not vm_node:
        raise ValueError(f"VM node {target_vm_id} not found in topology")

    current_vms = {v["node_id"]: v for v in _extract_vms(topology)}
    vm = current_vms.get(target_vm_id)
    if not vm:
        raise ValueError(f"VM {target_vm_id} not found in topology")

    provider = (
        s.query(ProviderModel).filter_by(id=h.provider_id).first()
        if h.provider_id
        else None
    )
    if not provider:
        raise RuntimeError(_NO_PROVIDER_FOR_HOST)

    custom_api, core_api, _ = _get_k8s_clients_for_kubevirt(provider)
    ns = _kubevirt_project_ns(provider, p_id)
    cr_name = f"vm-{target_vm_id[:8]}"
    kv_name = f"troshka-vm-{target_vm_id[:8]}"

    was_running = _kubevirt_vm_was_running(p_id, target_vm_id, custom_api, ns, cr_name)
    vm_spec = _build_kubevirt_vm_spec(target_vm_id, vm, topology)

    _redeploy_progress[dom] = {"step": "preparing", "detail": "removing VM and disks"}

    existing_meta: dict = {}
    try:
        existing = custom_api.get_namespaced_custom_object(  # type: ignore[assignment]
            group=_TROSHKA_DOMAIN,
            version=_TROSHKA_CR_VERSION,
            namespace=ns,
            plural="troshkavms",
            name=cr_name,
        )
        existing_meta = existing.get("metadata", {})  # type: ignore[union-attr]
    except Exception as e:
        raise ValueError(f"TroshkaVM {cr_name} not found") from e

    owner_refs = existing_meta.get("ownerReferences")
    labels = existing_meta.get("labels")
    pvc_names = _kubevirt_redeploy_pvc_names(cr_name, vm_spec)

    s.commit()
    origin_removal = _delete_troshkavm_cr(custom_api, ns, cr_name)
    _wait_troshkavm_deleted(
        custom_api, ns, cr_name, timeout=1800 if origin_removal else 120
    )
    _redeploy_progress[dom] = {
        "step": "preparing",
        "detail": "waiting for disk cleanup",
    }
    _wait_kubevirt_pvcs_deleted(core_api, ns, pvc_names)

    _redeploy_progress[dom] = {"step": "creating", "detail": "provisioning disks"}
    vm_cr = _build_kubevirt_troshkavm_cr(cr_name, ns, p_id, vm_spec, owner_refs, labels)
    from app.services.native_origin_checkpoints import mark_replacement_child

    if origin_removal:
        mark_replacement_child(custom_api, ns, vm_cr)
    _create_troshkavm_cr(custom_api, ns, vm_cr)

    final_state = _wait_troshkavm_redeploy_ready(custom_api, ns, cr_name, dom)
    if was_running and final_state == "Stopped":
        _redeploy_progress[dom] = {"step": "starting", "detail": ""}
        _patch_kv_run_strategy(custom_api, ns, kv_name, "Always")
        final_state = "Running"

    if update_deployed_topology:
        proj.deployed_topology = topology
        s.commit()
    _redeploy_progress.pop(dom, None)
    notify_state = "running" if final_state == "Running" else "stopped"
    _notify_redeploy_vm_state(p_id, target_vm_id, notify_state)
    logger.info("KubeVirt redeploy %s complete", dom)


def _execute_vm_redeploy(
    h,
    s,
    proj,
    p_id: str,
    target_vm_id: str,
    *,
    update_deployed_topology: bool = True,
) -> None:
    """Destroy and recreate a single VM. Raises on failure."""
    from app.services.deploy_service import _get_host_pool
    from app.services.deploy_topology import _vm_domain_name

    if h.host_type == "kubevirt-cluster":
        _execute_kubevirt_vm_redeploy(
            h,
            s,
            proj,
            p_id,
            target_vm_id,
            update_deployed_topology=update_deployed_topology,
        )
        return

    dom = _vm_domain_name(p_id, target_vm_id)
    _vm_dir(p_id)
    topology = proj.topology
    vni_map = proj.vni_map or {}

    was_running = troshkad_get_vm_state(h, dom)["state"] == "running"
    troshkad_undefine_vm(h, dom, remove_storage=False)

    _redeploy_progress[dom] = {"step": "preparing", "detail": ""}
    _cleanup_old_vm_files(h, p_id, target_vm_id, topology)

    vm_node = _find_vm_node_in_topology(topology, target_vm_id)
    if not vm_node:
        _redeploy_progress.pop(dom, None)
        raise ValueError(f"VM node {target_vm_id} not found in topology")

    vm_topo = _build_connected_topology(topology, target_vm_id)
    _cache_redeploy_images(h, s, vm_topo, dom)
    _setup_pxe_via_troshkad(h, topology, vni_map, p_id)

    pool = _get_host_pool(h, s)
    _create_redeploy_vm(h, p_id, vm_node, topology, vni_map, pool, target_vm_id, dom)
    _redeploy_progress[dom] = {"step": "starting", "detail": ""}
    _start_vm_if_needed(h, dom, was_running, vm_node)

    if update_deployed_topology:
        proj.deployed_topology = topology
        s.commit()
    _redeploy_progress.pop(dom, None)
    _notify_redeploy_vm_state(
        p_id, target_vm_id, troshkad_get_vm_state(h, dom).get("state", "running")
    )
    logger.info("Redeploy %s complete", dom)


def _redeploy_vm_during_reconfigure(h, s, proj, p_id, target_vm_id, errors):
    """Redeploy a VM during project reconfigure (domain-defining property change)."""
    from app.services.deploy_topology import _vm_domain_name

    dom = _vm_domain_name(p_id, target_vm_id)
    try:
        _execute_vm_redeploy(
            h, s, proj, p_id, target_vm_id, update_deployed_topology=False
        )
        logger.info(
            "Reconfigure %s: redeployed %s (domain-defining change)",
            p_id[:8],
            dom,
        )
    except Exception as e:
        logger.exception("Reconfigure %s: redeploy %s failed", p_id[:8], dom)
        errors.append(f"Failed to redeploy {dom}: {e}")
        _redeploy_progress.pop(dom, None)
        try:
            _notify_redeploy_vm_state(p_id, target_vm_id, "stopped")
        except Exception:
            pass


@quota_operations.unsupported_job
def _do_redeploy_bg(p_id: str, host_id: str, target_vm_id: str):
    from app.core.database import SessionLocal
    from app.services.deploy_topology import _vm_domain_name

    s = SessionLocal()
    try:
        proj = s.query(Project).filter_by(id=p_id).first()
        h = s.query(Host).filter_by(id=host_id).first()
        if not proj or not h:
            return

        _execute_vm_redeploy(h, s, proj, p_id, target_vm_id)
    except Exception:
        logger.exception("Redeploy %s failed", target_vm_id[:8])
        _redeploy_progress.pop(_vm_domain_name(p_id, target_vm_id), None)
        try:
            _notify_redeploy_vm_state(p_id, target_vm_id, "stopped")
        except Exception:
            pass
    finally:
        s.close()


@router.post("/{project_id}/vms/{vm_id}/cancel-redeploy", responses={403: {}, 404: {}})
def cancel_redeploy(
    project_id: str,
    vm_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Cancel a stuck redeploy by clearing the progress tracker."""
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    dom = _domain_name(project_id, vm_id)
    _redeploy_progress.pop(dom, None)
    return {"status": "cancelled"}


class RedeployRequest(PydanticBaseModel):
    """Optional body for project redeploy.

    When the project has OCP clusters, ``ocp_mode`` is required:
    ``rebuild`` (wipe markers + disks, fresh install) or ``recert``
    (keep disks, best-effort in-place recert — prefer Save as Pattern).
    """

    ocp_mode: str | None = None


def _resolve_redeploy_ocp_mode(project, ocp_mode: str | None) -> str | None:
    """Validate/normalize ocp_mode for projects with OpenShift clusters."""
    from app.services.redeploy_ocp import (
        OCP_MODE_RECERT,
        VALID_OCP_MODES,
        all_ocp_clusters_ready,
        topology_has_ocp_clusters,
    )

    topo = project.deployed_topology or project.topology or {}
    if not topology_has_ocp_clusters(topo):
        return None
    if ocp_mode not in VALID_OCP_MODES:
        raise HTTPException(
            status_code=400,
            detail=(
                "ocp_mode is required for projects with OpenShift clusters "
                "(rebuild or recert)"
            ),
        )
    if ocp_mode == OCP_MODE_RECERT and not all_ocp_clusters_ready(topo):
        raise HTTPException(
            status_code=409,
            detail=(
                "Re-cert requires all OpenShift clusters to be ready. "
                "Use rebuild to wipe disks and reinstall from scratch."
            ),
        )
    return ocp_mode


def _redeploy_destroy_context(db, project, ocp_mode):
    """Capture destroy context before resetting state. Recert keeps disks."""
    destroy_ctx = None
    old_host_id = project.host_id
    if ocp_mode != "recert" and project.host_id:
        old_host = db.query(Host).filter_by(id=old_host_id).first()
        if not old_host or not old_host.ip_address:
            raise HTTPException(
                status_code=503,
                detail="Host not reachable — cannot destroy existing VMs. Stop the project first or wait for the host to come online.",
            )
        destroy_ctx = _build_destroy_context(project)
        destroy_ctx["wipe_all_disks"] = True
    return destroy_ctx, old_host_id


def _apply_redeploy_project_state(project, old_host_id, ocp_mode) -> None:
    project.state = "deploying"
    project.host_id = old_host_id
    if ocp_mode != "recert":
        project.vni_map = None
        project.ocp_status = None
        project.ocp_install_elapsed = None
    else:
        project.ocp_status = "monitoring"
    project.deploy_error = None
    # Drop leftover progress (e.g. control-plane-usable from the prior install)
    # so the Deploying overlay does not show stale detail until new steps arrive.
    project.deploy_progress = None
    project.deploy_started_at = datetime.datetime.now(datetime.UTC)


@router.post(
    "/{project_id}/redeploy", responses={400: {}, 403: {}, 404: {}, 409: {}, 503: {}}
)
def redeploy_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
    body: RedeployRequest | None = None,
):
    """Destroy existing infrastructure and redeploy with current topology.

    OCP projects must pass ``ocp_mode=rebuild|recert`` (see RedeployRequest).
    """
    quota_operations.deny_unsupported(
        "Project redeploy (use confirmed undeploy then deploy)"
    )
    project = db.query(Project).filter_by(id=project_id).with_for_update().first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    from app.services.access_window import require_owner_access_window

    require_owner_access_window(db, project, action="redeploy")
    if project.state not in ("active", "stopped", "error"):
        raise HTTPException(
            status_code=409, detail=f"Project is {project.state}, cannot redeploy"
        )

    _check_library_items_ready(project.topology or {}, db)

    if not project.topology:
        raise HTTPException(status_code=400, detail="Project has no topology")

    reqs = calculate_project_requirements(project.topology)
    if reqs["vm_count"] == 0:
        raise HTTPException(status_code=400, detail="Project has no VMs")

    ocp_mode = _resolve_redeploy_ocp_mode(project, (body.ocp_mode if body else None))
    topo_errors = _collect_deploy_topology_errors(project.topology)
    if topo_errors:
        raise HTTPException(400, "Topology has errors: " + "; ".join(topo_errors))
    destroy_ctx, old_host_id = _redeploy_destroy_context(db, project, ocp_mode)

    # Cancel any in-flight deploy thread for this project
    from app.services.deploy_service import (
        _delete_deploy_progress,
        _mark_deploy_cancelled,
    )

    _mark_deploy_cancelled(project.id)

    if ocp_mode == "rebuild":
        from app.services.redeploy_ocp import apply_ocp_rebuild_to_project

        apply_ocp_rebuild_to_project(project)

    _apply_redeploy_project_state(project, old_host_id, ocp_mode)
    # Template workloads must replay after redeploy (runOnce stamps + prior
    # succeeded runs would otherwise skip the whole chain).
    from app.services.workloads.template_workloads import (
        reset_template_workloads_for_redeploy,
    )

    reset_template_workloads_for_redeploy(db, project)
    db.commit()
    _delete_deploy_progress(project.id)

    from app.core.redis import DEPLOY_JOB_TIMEOUT, enqueue_job
    from app.workers.jobs import job_redeploy_bg

    enqueue_job(
        job_redeploy_bg,
        project.id,
        destroy_ctx,
        old_host_id,
        ocp_mode,
        job_timeout=DEPLOY_JOB_TIMEOUT,
        project_id=project.id,
        host_id=old_host_id,
    )

    return {"status": "deploying", "ocp_mode": ocp_mode}


@router.post("/{project_id}/undeploy", responses={403: {}, 404: {}})
def undeploy_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    """Destroy all infrastructure and reset project to draft."""
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    from app.core.redis import mark_cancelled
    from app.services.quota_cleanup import guard_supported_cleanup, request_native

    mark_cancelled(project_id)
    pending = request_native(db, project, "undeploy")
    if pending is not None:
        return pending
    guard_supported_cleanup(db, project)

    from app.services.quota_accounting import quotas_enabled

    if quotas_enabled() and not project.host_id:
        from app.services.quota_cleanup import complete_empty

        if not complete_empty(db, project):
            quota_operations.unavailable(
                "Missing host does not prove resource absence; accounting retained"
            )

    if project.host_id:
        cleanup_confirmed = destroy_project_sync(
            {
                "project_id": project.id,
                "host_id": project.host_id,
                "vni_map": project.vni_map or {},
                "topology": project.deployed_topology or project.topology or {},
                "dns_provider_id": project.dns_provider_id,
                "domain": project.domain,
            },
            delete_record=False,
        )
        from app.services.quota_accounting import quotas_enabled

        if quotas_enabled() and not cleanup_confirmed:
            quota_operations.unavailable(
                "Cleanup is not confirmed; resources and billing remain retained"
            )

    project.state = "draft"
    project.host_id = None
    project.vni_map = None
    project.deploy_error = None
    db.commit()
    _touch_metering(db, project)

    return {"status": "draft"}


@router.delete("/{project_id}", responses={403: {}, 404: {}})
def delete_project(
    project_id: str,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)

    from app.core.redis import mark_cancelled
    from app.services.quota_cleanup import guard_supported_cleanup, request_native

    # A workload runner dies with the namespace; cancel its run explicitly so it
    # finalizes as cancelled with its log tail instead of erroring on a pod that
    # vanished.
    from app.services.workloads.run_service import cancel_project_runs

    cancel_project_runs(db, project_id)

    # Stop in-flight deploy/start/ops immediately, including native cleanup paths.
    mark_cancelled(project_id)

    pending = request_native(db, project, "delete")
    if pending is not None:
        return pending
    guard_supported_cleanup(db, project)

    from app.services.metering_service import safe_freeze_invoice
    from app.services.quota_accounting import quotas_enabled

    if not quotas_enabled():
        safe_freeze_invoice(db, project)

    _release_project_eips_on_delete(db, project_id)

    if project.host_id and project.state not in ("draft",):
        import copy

        if quotas_enabled():
            from app.services.quota_cleanup import fence

            fence(db, project.id)
        project.state = "deleting"
        project.deploy_error = None
        db.commit()
        notify_project(project_id, {"type": "project-state", "state": "deleting"})

        destroy_ctx = {
            "project_id": project.id,
            "host_id": project.host_id,
            "vni_map": copy.deepcopy(project.vni_map or {}),
            "topology": copy.deepcopy(
                project.deployed_topology or project.topology or {}
            ),
            "dns_provider_id": project.dns_provider_id,
            "domain": project.domain,
        }
        from app.core.redis import enqueue_job

        enqueue_job(destroy_project_sync, destroy_ctx, project_id=project.id)
        return {"status": "deleting", "id": project_id}

    if quotas_enabled():
        from app.services.quota_cleanup import complete_empty

        if not complete_empty(db, project):
            quota_operations.unavailable(
                "Metadata deletion requires confirmed resource absence"
            )
    from app.services.quota_accounting import retain_attributed_history

    # EIP cleanup commits the shared session before this immediate-delete branch.
    retain_attributed_history(db, [project.id], datetime.datetime.now(datetime.UTC))
    db.delete(project)
    db.commit()
    notify_project(project_id, {"type": "project-deleted"})


def _release_project_eips_on_delete(db, project_id):
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import release_eip

    for eip in db.query(ElasticIp).filter_by(project_id=project_id).all():
        try:
            release_eip(db, eip)
        except Exception:
            logger.warning("Failed to release EIP %s on delete", eip.public_ip)


class ImportVMRequest(PydanticBaseModel):
    snapshot_id: str
    position_x: float = 100.0
    position_y: float = 100.0


def _create_snapshot_disk_nodes(
    disks, item, vm_id, position_x, position_y, dc_list, unique_name_fn, topology
):
    """Create storage nodes and edges for snapshot disks. Returns boot_devices list."""
    boot_devices = []
    for idx, disk_info in enumerate(disks):
        disk_id = str(uuid_mod.uuid4())
        disk_name = unique_name_fn(disk_info.get("name", "disk"))
        disk_node = {
            "id": disk_id,
            "type": "storageNode",
            "position": {"x": position_x - 250, "y": position_y + idx * 150},
            "data": {
                "label": disk_name,
                "name": disk_name,
                "size": disk_info.get("size", 20),
                "format": disk_info.get("format", "qcow2"),
                "source": "snapshot",
                "snapshotItemId": item.id,
                "libraryItemId": disk_info.get("libraryItemId"),
                "libraryItemName": disk_info.get("libraryItemName"),
                "icon": (
                    "\U0001f6e2" if disk_info.get("format") != "iso" else "\U0001f4bf"
                ),
            },
        }
        topology["nodes"].append(disk_node)

        target_handle = ""
        if dc_list and idx < len(dc_list):
            target_handle = f"dp-{dc_list[idx]['id']}-left"

        edge = {
            "id": f"xy-edge__{disk_id}right-{vm_id}{target_handle}",
            "source": disk_id,
            "target": vm_id,
            "sourceHandle": "right",
            "targetHandle": target_handle or None,
            "type": "smoothstep",
            "style": {
                "stroke": "rgba(251,191,36,0.6)",
                "strokeWidth": 2,
                "strokeDasharray": "4 4",
            },
        }
        topology["edges"].append(edge)
        boot_devices.append(disk_id)
    return boot_devices


def _wire_snapshot_network_edges(networks_info, nic_list, vm_id, topology):
    """Create edges connecting VM NICs to matching canvas networks."""
    canvas_networks = {
        n.get("data", {}).get("name", ""): n
        for n in topology["nodes"]
        if n.get("type") == "networkNode"
    }
    remaining_nics = list(nic_list)
    for net_info in networks_info:
        net_name = net_info.get("name", "")
        matching_net = canvas_networks.get(net_name)
        if not matching_net or not remaining_nics:
            continue
        nic = remaining_nics.pop(0)
        src_handle = f"nic-{nic['id']}-top"
        edge = {
            "id": f"xy-edge__{vm_id}{src_handle}-{matching_net['id']}bottom",
            "source": vm_id,
            "target": matching_net["id"],
            "sourceHandle": src_handle,
            "targetHandle": "bottom",
            "type": "smoothstep",
            "style": {
                "stroke": "rgba(56,189,248,0.6)",
                "strokeWidth": 2,
                "strokeDasharray": "6 4",
            },
        }
        topology["edges"].append(edge)


@router.post(
    "/{project_id}/import-vm",
    response_model=ProjectResponse,
    responses={400: {}, 403: {}, 404: {}},
)
def import_vm_from_snapshot(
    project_id: str,
    body: ImportVMRequest,
    user: CurrentUser,
    db: DbSession,
):
    project = db.query(Project).filter_by(id=project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=_PROJECT_NOT_FOUND)
    if project.owner_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail=_ACCESS_DENIED)
    quota_operations.guard_topology_edit(db, project)

    from app.models.library import Library, LibraryItem

    item = (
        db.query(LibraryItem)
        .join(Library, LibraryItem.library_id == Library.id)
        .filter(
            LibraryItem.id == body.snapshot_id,
            LibraryItem.type == "snapshot",
            Library.owner_id == user.id,
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    vm_config = item.vm_config or {}
    if not vm_config:
        raise HTTPException(
            status_code=400,
            detail=(
                "This snapshot has no captured configuration and cannot be "
                "imported (it predates snapshot capture or the capture failed). "
                "Re-create the snapshot."
            ),
        )
    vm_id = str(uuid_mod.uuid4())

    import random

    def _gen_mac():
        return "52:54:00:%02x:%02x:%02x" % (
            random.randint(0, 255),
            random.randint(0, 255),
            random.randint(0, 255),
        )

    vm_node = {
        "id": vm_id,
        "type": "vmNode",
        "position": {"x": body.position_x, "y": body.position_y},
        "data": {
            "label": item.name,
            "name": item.name,
            "vcpus": vm_config.get("vcpus", 2),
            "ram": vm_config.get("ram", 4),
            "os": vm_config.get("os", ""),
            "status": "stopped",
            "icon": "\U0001f5a5",
            "nics": [
                {**nic, "id": f"nic-{uuid_mod.uuid4()}", "mac": _gen_mac()}
                for nic in vm_config.get("nics", [])
            ],
            "diskControllers": [
                {**dc, "id": f"dp-{uuid_mod.uuid4()}"}
                for dc in vm_config.get("diskControllers", [])
            ]
            + [
                {"id": f"dp-{uuid_mod.uuid4()}"}
                for _ in range(
                    max(
                        0,
                        len(vm_config.get("disks", []))
                        - len(vm_config.get("diskControllers", [])),
                    )
                )
            ],
            "bootMethod": vm_config.get("bootMethod"),
            "cloudInit": vm_config.get("cloudInit"),
            "consoleType": vm_config.get("consoleType"),
            "autoStart": vm_config.get("autoStart"),
            "snapshotItemId": item.id,
        },
    }

    topology = dict(project.topology or {"nodes": [], "edges": []})
    topology["nodes"] = list(topology.get("nodes", []))
    topology["edges"] = list(topology.get("edges", []))

    existing_names = {n.get("data", {}).get("name", "") for n in topology["nodes"]}

    def _unique_name(base: str) -> str:
        if base not in existing_names:
            existing_names.add(base)
            return base
        i = 1
        while f"{base}-{i}" in existing_names:
            i += 1
        name = f"{base}-{i}"
        existing_names.add(name)
        return name

    topology["nodes"].append(vm_node)

    vm_data: dict[str, Any] = vm_node["data"]  # type: ignore[assignment]
    disks = vm_config.get("disks", [])
    dc_list = vm_data["diskControllers"]

    boot_devices = _create_snapshot_disk_nodes(
        disks,
        item,
        vm_id,
        body.position_x,
        body.position_y,
        dc_list,
        _unique_name,
        topology,
    )
    if boot_devices:
        vm_data["bootDevices"] = boot_devices

    _wire_snapshot_network_edges(
        vm_config.get("networks", []),
        vm_data["nics"],
        vm_id,
        topology,
    )

    project.topology = topology
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(project, "topology")
    db.commit()
    db.refresh(project)
    return project


class MigrateRequest(PydanticBaseModel):
    target_host_id: str


@router.post("/{project_id}/migrate", responses={400: {}, 404: {}})
def migrate_project_endpoint(
    project_id: str,
    body: MigrateRequest,
    user: Annotated[User, Depends(require_role("admin"))],
    db: DbSession,
):
    from app.services.migration_service import migrate_project, validate_migration

    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(404, _PROJECT_NOT_FOUND)

    if not project.host_id:
        raise HTTPException(400, "Project has no assigned host")

    host_id: str = project.host_id
    errors = validate_migration(db, project_id, host_id, body.target_host_id)
    if errors:
        raise HTTPException(400, "; ".join(errors))

    migrate_project(project_id, host_id, body.target_host_id)
    return {
        "status": "migrating",
        "project_id": project_id,
        "target_host_id": body.target_host_id,
    }
