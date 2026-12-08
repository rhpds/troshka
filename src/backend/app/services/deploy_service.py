"""
Deploy service — creates VMs and networks on hosts via troshkad.

Translates canvas topology into libvirt VMs and VXLAN networks,
then sends structured commands to the troshkad agent on the host.
"""

import copy
import datetime
import logging
import shlex
import threading
import time as _time
from typing import cast

import boto3  # noqa: F401 — eager import to prevent thread race
import cryptography.hazmat.primitives.asymmetric.ed25519  # noqa: F401

from app.core.redis import (
    DEPLOY_JOB_TIMEOUT,
    RedisSemaphore,
    add_to_set,
    clear_cancelled,
    delete_progress,
    get_lock,
    get_progress,
    is_in_set,
    remove_from_set,
    set_progress,
)  # noqa: F401
from app.core.redis import (
    is_cancelled as _redis_is_cancelled,
)
from app.core.redis import (
    mark_cancelled as _redis_mark_cancelled,
)
from app.models.host import Host
from app.models.pattern import Pattern
from app.services import quota_operations
from app.services.deploy_topology import (
    _auto_assign_container_ips,
    _disk_path,
    _ext_from_s3_key,
    _extract_bmc_config,
    _extract_containers,
    _extract_vms,
    _filter_topology_for_host,
    _find_container_networks,
    _find_container_volumes,
    _find_vm_disks,
    _find_vm_name_by_ip,
    _find_vm_networks,
    _image_cache_path,
    _order_vm_disks_by_boot,
    _pattern_cache_path,
    _seed_path,
    _short_disk_id,
    _snapshot_cache_path,
    _vm_dir,
    _vm_domain_name,
    is_valid_smbios_uuid,
)
from app.services.mesh_service import (
    create_mesh_peers,
    delete_mesh_peers,
    get_peer_config_for_host,
)
from app.services.troshkad_client import (
    TroshkadError,
    get_all_vm_states,
    get_vm_state,
    start_job,
    troshkad_request,
    wait_for_job,
)
from app.services.ws_pubsub import notify_project

logger = logging.getLogger(__name__)

_deploy_semaphore = RedisSemaphore("deploy", limit=100, ttl=DEPLOY_JOB_TIMEOUT)


class DeployError(Exception):
    """Raised when a deploy cannot proceed (e.g. pattern storage not ready)."""


# Ordered deploy steps — used for checkpoint-based resume
DEPLOY_STEPS = [
    "eips",
    "networks",
    "seeds",
    "images",
    "container_pull",
    "disks",
    "vms",
    "containers",
    "starting",
    "dns",
    "done",
]

_HEALTH_MONITORS_SET = "deploy:health_monitors"

# Duplicated string constants (SonarQube S1192)
_MSG_WAITING_API = "waiting for API server"
_CMD_GET_NODES = "oc get nodes --no-headers 2>/dev/null"
_MSG_WAITING_CONSOLE = "waiting for OpenShift console"
_MSG_CA_CERT = "CA cert"
_VMS_DESTROY_PATH = "/vms/destroy"
_MSG_BROWSER_CREDS = "browser credentials"
_KILL_BROWSER_CMD = (
    "pkill -x firefox 2>/dev/null || true; "
    "pkill -f '[f]irefox' 2>/dev/null || true; "
    "sleep 2; "
    "rm -f /home/cloud-user/.mozilla/firefox/*.default*/lock "
    "/home/cloud-user/.mozilla/firefox/*.default*/.parentlock 2>/dev/null || true"
)
_ENSURE_FIREFOX_PROFILE_CMD = (
    "if ! find /home/cloud-user/.mozilla/firefox -maxdepth 2 "
    "-name cert9.db 2>/dev/null | grep -q .; then "
    "firefox --headless --no-remote >/dev/null 2>&1 & "
    "FXPID=$!; sleep 5; "
    "kill $FXPID 2>/dev/null; wait $FXPID 2>/dev/null || true; "
    "sleep 2; fi"
)
_CLEAR_BASTION_OCP_COOKIES_CMD = (
    'python3 -c "import glob, sqlite3; '
    "[(lambda p: (c := sqlite3.connect(p), c.execute("
    "'DELETE FROM moz_cookies WHERE host LIKE ?', ('%.ocp.ocp.local',)), "
    "c.commit(), c.close()))(p) "
    "for p in glob.glob('/home/cloud-user/.mozilla/firefox/*/cookies.sqlite')]\" "
    "2>/dev/null || true"
)
_LOG_DEPLOY = "Deploy %s: %s"
_KUBEVIRT_API = "kubevirt.io"
_VM_START_FAILED = "Failed to start VM %s: %s"
_RECERT_MARKER_RE = r"\(recert\)"
_CDI_API_GROUP = "cdi.kubevirt.io"
_VMS_START_PATH = "/vms/start"
_PROJECT_HAS_NO_HOST = "Project has no host"
_CLUSTER_INSTALL_ALREADY_COMPLETED = "Cluster install already completed"
_CONTAINERS_EXEC_PATH = "/containers/exec"


def _set_deploy_progress(project_id: str, data: dict):
    from app.services.native_deployment_preflight import progress, worker_attempt

    if worker_attempt.get():
        return progress(project_id, data)
    set_progress(f"deploy:{project_id}", data)


def _get_deploy_progress_data(project_id: str) -> dict | None:
    return get_progress(f"deploy:{project_id}")


def _delete_deploy_progress(project_id: str):
    from app.services.native_deployment_preflight import progress, worker_attempt

    if worker_attempt.get():
        return progress(project_id, None)
    delete_progress(f"deploy:{project_id}")


def _mark_deploy_cancelled(project_id: str):
    _redis_mark_cancelled(project_id)


def _is_deploy_cancelled(project_id: str) -> bool:
    return _redis_is_cancelled(project_id)


def _clear_deploy_cancelled(project_id: str):
    clear_cancelled(project_id)


def _update_deploy_progress(
    project_id: str, step: str, detail: str = "", items: list | None = None
):
    from app.services.native_deployment_preflight import progress as fenced_progress
    from app.services.native_deployment_preflight import worker_attempt

    progress: dict = {"step": step, "detail": detail}
    if items is not None:
        progress["items"] = items
    if worker_attempt.get():
        return fenced_progress(project_id, progress, notify=True)
    _set_deploy_progress(project_id, progress)
    notify_project(project_id, {"type": "deploy-progress", "progress": progress})
    try:
        from app.core.database import SessionLocal as _DP_SL
        from app.models.project import Project as _DP_Proj

        _ds = _DP_SL()
        _dp = _ds.get(_DP_Proj, project_id)
        if _dp:
            _dp.deploy_progress = progress
            _ds.commit()
        _ds.close()
    except Exception:
        pass


def _showroom_fqdn(project, eip: str = "") -> str:
    """Showroom FQDN for LE.

    Prefer ``showroom.<guid>.<domain>`` when the project has a DNS zone; otherwise
    ``showroom.<eip>.sslip.io`` (resolves to the EIP with no zone to manage).
    Empty only when neither is available (=> self-signed on the bare EIP).
    """
    if project.dns_provider_id and project.guid and project.domain:
        return f"showroom.{project.guid}.{project.domain}"
    eip = (eip or "").strip()
    if eip:
        return f"showroom.{eip}.sslip.io"
    return ""


def _resolve_showroom_access_token(project, topology: dict | None = None) -> str:
    """Reuse a persisted showroom capability token, or mint a new static one.

    Prefers ``deployed_topology._showroom_access_token``, then the working
    ``topology`` copy (minted during refresh), else mints.
    """
    from app.services.showroom_scaffold import (
        SHOWROOM_ACCESS_TOKEN_KEY,
        mint_showroom_access_token,
    )

    for store in (project.deployed_topology, topology):
        if isinstance(store, dict):
            existing = str(store.get(SHOWROOM_ACCESS_TOKEN_KEY) or "").strip()
            if existing:
                return existing
    token = mint_showroom_access_token()
    if isinstance(topology, dict):
        topology[SHOWROOM_ACCESS_TOKEN_KEY] = token
    return token


def _stamp_showroom_access_url(
    project, base_url: str, topology: dict | None = None
) -> str:
    """Persist static access token + tokenized ``_showroom_url`` on deployed only.

    Scrubs token/URL keys off the editable ``project.topology`` when it is a
    distinct dict (same pattern as the TLS showroom URL stamp).
    """
    from app.services.showroom_scaffold import (
        SHOWROOM_ACCESS_TOKEN_KEY,
        SHOWROOM_URL_KEY,
        showroom_url_with_token,
    )

    base_url = (base_url or "").strip()
    if not base_url:
        return ""
    token = _resolve_showroom_access_token(project, topology)
    if isinstance(topology, dict):
        topology[SHOWROOM_ACCESS_TOKEN_KEY] = token
    deployed = copy.deepcopy(project.deployed_topology or topology or {})
    deployed[SHOWROOM_ACCESS_TOKEN_KEY] = token
    url = showroom_url_with_token(base_url, token)
    deployed[SHOWROOM_URL_KEY] = url
    project.deployed_topology = deployed
    editable = project.topology
    if isinstance(editable, dict) and editable is not deployed:
        editable.pop(SHOWROOM_ACCESS_TOKEN_KEY, None)
        editable.pop(SHOWROOM_URL_KEY, None)
    return url


def _showroom_public_base_url(topology: dict) -> str:
    """HTTPS base URL for the showroom route hostname, if present."""
    hostname = _showroom_route_hostname(topology)
    if not hostname:
        return ""
    port = None
    for node in topology.get("nodes", []):
        data = node.get("data") or {}
        if data.get("subtype") != "gateway":
            continue
        for ep in data.get("externalEndpoints") or []:
            if ep.get("vmName") == "showroom" and ep.get("hostname") == hostname:
                port = ep.get("port")
                break
    if str(port or "") == "80":
        # NOSONAR — OpenShift Route on :80 is HTTP by design (lab showroom)
        return f"http://{hostname}"
    return f"https://{hostname}"


def ensure_showroom_access_url_stamped(project) -> bool:
    """Lazy-stamp tokenized ``_showroom_url`` on deployed_topology when missing.

    Used on project GET so Open Showroom / External Access / Ansible see
    ``?token=`` without requiring a full redeploy. Returns True if persisted.
    """
    from app.services.showroom_scaffold import SHOWROOM_URL_KEY

    deployed = project.deployed_topology
    if not isinstance(deployed, dict):
        return False
    current = str(deployed.get(SHOWROOM_URL_KEY) or "")
    if current and "token=" in current:
        return False
    # Prefer route hostname from deployed (authoritative endpoints), then editable.
    base = _showroom_public_base_url(deployed)
    if not base and isinstance(project.topology, dict):
        base = _showroom_public_base_url(project.topology)
    if not base and current:
        # Strip a bare URL stamp that lacks token and re-stamp.
        base = current.split("?", 1)[0]
    if not base:
        return False
    before = current
    stamped = _stamp_showroom_access_url(project, base, deployed)
    return bool(stamped) and stamped != before


def _resolve_showroom_dns_provider(s, project):
    """Return (type, config) for the project's DnsProvider, or (None, {})."""
    if not project.dns_provider_id:
        return None, {}
    from app.models.dns_provider import DnsProvider

    dp = s.query(DnsProvider).filter_by(id=project.dns_provider_id).first()
    return (dp.type, dp.config) if dp else (None, {})


def _ensure_acme_http01_sg(s, host, project) -> None:
    """Open TCP/80 on the provider SG so certbot HTTP-01 can reach the host.

    sslip.io certs renew via the host-wide ``certbot renew`` cron, so this rule
    stays (description-tagged). No EIP DNAT for :80 — challenges terminate on
    the host. Non-fatal / EC2-only.
    """
    try:
        from app.models.provider import Provider
        from app.services.eip_service import sync_security_group_rules

        prov = s.get(Provider, host.provider_id) if host.provider_id else None
        if not prov or prov.type != "ec2":
            return
        topo = project.deployed_topology or project.topology or {}
        gateway = next(
            (
                n
                for n in (topo.get("nodes") or [])
                if n.get("type") == "networkNode"
                and n.get("data", {}).get("subtype") == "gateway"
            ),
            None,
        )
        desired = _collect_gateway_sg_rules(gateway, project.id)
        desired.append({"project_id": project.id, "ext_port": 80, "protocol": "tcp"})
        sync_security_group_rules(s, prov, desired)
    except Exception:
        logger.warning(
            "Deploy %s: ACME HTTP-01 SG :80 open failed",
            project.id[:8],
            exc_info=True,
        )


def _showroom_dns_and_acme(
    s, host, project, fqdn, eip, dp_type, dp_config, route53
) -> None:
    """Create showroom A-record (if needed) and open HTTP-01 SG for ACME."""
    from app.services.dns_service import create_dns_records

    if fqdn and dp_type and not fqdn.endswith(".sslip.io"):
        dns_errors = create_dns_records(
            dp_type, dp_config, [{"name": fqdn, "type": "A", "value": eip}], ttl=30
        )
        if dns_errors:
            logger.warning(
                "Deploy %s: showroom DNS record errors: %s",
                project.id[:8],
                dns_errors,
            )
    if fqdn and not route53.get("access_key_id"):
        _ensure_acme_http01_sg(s, host, project)


def _ensure_showroom_tls(s, host, project, topology, eip, first_vni, netns) -> str:
    """Create DNS + cert + TLS terminator for the troshkad showroom. Non-fatal.
    Returns the showroom URL."""
    from app.services.showroom_scaffold import (
        _find_showroom_container,
        app_proxy_eip_public_host,
        app_proxy_internal_hosts,
    )

    octet3 = int(first_vni) & 0xFF
    fqdn = _showroom_fqdn(project, eip=eip)
    dp_type, dp_config = _resolve_showroom_dns_provider(s, project)
    # Route53 → DNS-01; otherwise HTTP-01 (sslip.io or nsupdate zone without LE
    # creds). App-proxy sslip.io hosts are LE SANs so console/oauth iframes trust
    # the same cert (see _tls_cert_via_job → troshkad HTTP-01 multi -d).
    route53 = dp_config if dp_type == "route53" else {}
    showroom_node = _find_showroom_container(topology)
    tabs = (showroom_node or {}).get("data", {}).get("showroomTabs") or []
    if not tabs and topology.get("showroom", {}).get("tabs"):
        tabs = topology["showroom"]["tabs"]
    extra_dns = [
        app_proxy_eip_public_host(project.id, h, eip)
        for h in app_proxy_internal_hosts(tabs)
    ]
    try:
        _showroom_dns_and_acme(s, host, project, fqdn, eip, dp_type, dp_config, route53)
        cert = _tls_cert_via_job(host, project.id, fqdn, eip, route53, extra_dns)
        if not cert:
            logger.warning("Deploy %s: showroom cert job failed", project.id[:8])
            return f"https://{fqdn or eip}"
        _tls_proxy_via_job(
            host,
            project.id,
            netns,
            f"172.30.{octet3}.2:443",
            f"172.30.{octet3}.3:80",
            cert["cert_path"],
            cert["key_path"],
        )
        return f"https://{fqdn}" if cert["mode"] == "letsencrypt" else f"https://{eip}"
    except Exception:
        logger.warning(
            "Deploy %s: showroom TLS setup failed", project.id[:8], exc_info=True
        )
        return f"https://{fqdn or eip}"


def _tls_cert_via_job(host, project_id, fqdn, eip, route53, extra_dns=None):
    jid = start_job(
        host,
        "/gateway/tls-cert",
        {
            "project_id": project_id,
            "fqdn": fqdn,
            "eip": eip,
            "route53": route53,
            "extra_dns": list(extra_dns or []),
        },
        request_timeout=60,
    )
    job = wait_for_job(host, jid, timeout=360)
    return job.get("result") if job.get("status") == "completed" else None


def _tls_proxy_via_job(host, project_id, netns, listen, upstream, cert_path, key_path):
    jid = start_job(
        host,
        "/gateway/tls-proxy",
        {
            "project_id": project_id,
            "netns": netns,
            "listen": listen,
            "upstream": upstream,
            "cert_path": cert_path,
            "key_path": key_path,
        },
        request_timeout=60,
    )
    return wait_for_job(host, jid, timeout=60)


def _teardown_showroom_tls(s, host, project, eip):
    """Stop the showroom terminator and delete its DNS record. Non-fatal."""
    from app.services.dns_service import delete_dns_records

    if project is None:
        return

    try:
        jid = start_job(
            host,
            "/gateway/tls-proxy-stop",
            {"project_id": project.id},
            request_timeout=30,
        )
        wait_for_job(host, jid, timeout=30)
    except Exception:
        logger.warning(
            "Deploy %s: showroom TLS stop failed", project.id[:8], exc_info=True
        )
    fqdn = _showroom_fqdn(project, eip=eip)
    dp_type, dp_config = _resolve_showroom_dns_provider(s, project)
    if fqdn and dp_type and not fqdn.endswith(".sslip.io"):
        try:
            delete_dns_records(
                dp_type, dp_config, [{"name": fqdn, "type": "A", "value": eip}]
            )
        except Exception:
            logger.warning(
                "Deploy %s: showroom DNS delete failed", project.id[:8], exc_info=True
            )


def _maybe_setup_showroom_tls(s, host, topology, project, external_ips, vni_map):
    """Cloud (non-route) providers only: stand up the showroom TLS edge and
    persist the resulting URL.

    Fully non-fatal: this runs on the deploy-completion/notify path *before* the
    client is notified, so any failure here must never abort that path. The whole
    body is guarded — on error we log a warning and return.
    """
    try:
        from app.models.provider import Provider
        from app.services.deploy_topology import _ROUTE_PROVIDERS
        from app.services.vxlan import _topology_has_showroom

        prov = s.get(Provider, host.provider_id)
        provider_type = prov.type if prov else None
        if provider_type in _ROUTE_PROVIDERS or not _topology_has_showroom(topology):
            return
        eip = next(
            (
                e.get("ip") or e.get("_public_ip")
                for e in (external_ips or [])
                if e.get("ip") or e.get("_public_ip")
            ),
            None,
        )
        first_vni = next(iter((vni_map or {}).values()), None)
        if not eip or not first_vni:
            return
        netns = f"troshka-{project.id[:8]}"
        url = _ensure_showroom_tls(s, host, project, topology, eip, first_vni, netns)
        logger.info("Deploy %s: showroom TLS URL %s", project.id[:8], url)
        # Fill console/oauth iframe URLs (Host-based app-proxy via sslip.io → EIP).
        from app.services.showroom_scaffold import _find_showroom_container

        token = _resolve_showroom_access_token(project, topology)
        showroom_node = _find_showroom_container(topology)
        if showroom_node:
            filled = _fill_showroom_app_proxy_urls_eip(
                showroom_node, project.id, eip, access_token=token
            )
            if filled:
                _patch_live_showroom_ui_config(host, project.id, filled)
        # deployed_topology may be the SAME dict object as project.topology
        # (aliased in _deploy_complete_and_notify). Deep-copy before writing the
        # URL so the editable topology never gains _showroom_url (canvas drift).
        stamped = _stamp_showroom_access_url(project, url, topology)
        logger.info("Deploy %s: showroom access URL %s", project.id[:8], stamped)
        s.commit()
    except Exception:
        logger.warning(
            "Deploy %s: showroom TLS setup skipped (non-fatal)",
            project.id[:8],
            exc_info=True,
        )
        return


def get_deploy_progress(project_id: str) -> dict | None:
    """Get deploy progress — Redis first, fall back to DB."""
    cached = _get_deploy_progress_data(project_id)
    if cached:
        return cached
    from app.core.database import SessionLocal as _SL
    from app.models.project import Project

    db = _SL()
    try:
        project = db.query(Project).filter_by(id=project_id).first()
        if project and project.deploy_progress:
            return project.deploy_progress
    finally:
        db.close()
    return None


def _checkpoint(session, project_id: str, step: str):
    """Persist deploy step to DB so deploy can resume after restart."""
    from app.models.project import Project

    project = session.query(Project).filter_by(id=project_id).first()
    if project:
        project.deploy_step = step
        progress = _get_deploy_progress_data(project_id)
        if progress:
            project.deploy_progress = progress
        session.commit()


def _should_skip(resume_from: str | None, step: str) -> bool:
    """Return True if this step was already completed before the restart."""
    if not resume_from:
        return False
    try:
        return DEPLOY_STEPS.index(step) < DEPLOY_STEPS.index(resume_from)
    except ValueError:
        return False


# Per-host locks for nftables-touching network setup (concurrent deploys on
# different hosts can proceed in parallel) — distributed via Redis


def _get_network_lock(host_id: str):
    return get_lock(f"network:{host_id}", timeout=120)


# ── Shared storage pool helpers ──


def _get_host_pool(host, db_session):
    """Get the storage pool for a host, if any."""
    if not host.storage_pool_id:
        return None
    from app.models.storage_pool import StoragePool

    return db_session.get(StoragePool, host.storage_pool_id)


def _check_shared_cache(db_session, pool, item_id, item_type):
    """Check if an item is cached on shared storage. Returns (status, entry) or (None, None)."""
    if not pool:
        return None, None
    from app.models.storage_pool import SharedCacheEntry

    entry = (
        db_session.query(SharedCacheEntry)
        .filter(
            SharedCacheEntry.storage_pool_id == pool.id,
            SharedCacheEntry.item_id == item_id,
            SharedCacheEntry.item_type == item_type,
        )
        .first()
    )
    if entry:
        return entry.status, entry
    return None, None


def _create_shared_cache_entry(db_session, pool, item_id, item_type, file_path):
    """Create a SharedCacheEntry with status='downloading'."""
    from app.models.storage_pool import SharedCacheEntry

    entry = SharedCacheEntry(
        storage_pool_id=pool.id,
        item_type=item_type,
        item_id=item_id,
        status="downloading",
        file_path=file_path,
    )
    db_session.add(entry)
    db_session.commit()
    return entry


def _mark_shared_cache_ready(db_session, pool_id, item_id, item_type, size_bytes=None):
    """Mark a shared cache entry as ready."""
    from app.models.storage_pool import SharedCacheEntry

    entry = (
        db_session.query(SharedCacheEntry)
        .filter(
            SharedCacheEntry.storage_pool_id == pool_id,
            SharedCacheEntry.item_id == item_id,
            SharedCacheEntry.item_type == item_type,
        )
        .first()
    )
    if entry:
        entry.status = "ready"
        if size_bytes:
            entry.size_bytes = size_bytes
        db_session.commit()


def _mark_shared_cache_error(db_session, pool_id, item_id, item_type):
    """Mark a shared cache entry as error so other deploys don't wait on it."""
    from app.models.storage_pool import SharedCacheEntry

    entry = (
        db_session.query(SharedCacheEntry)
        .filter(
            SharedCacheEntry.storage_pool_id == pool_id,
            SharedCacheEntry.item_id == item_id,
            SharedCacheEntry.item_type == item_type,
        )
        .first()
    )
    if entry and entry.status == "downloading":
        db_session.delete(entry)
        db_session.commit()


def _wait_for_shared_cache(db_session, pool_id, item_id, item_type, timeout=600):
    """Wait for another download to complete. Returns True if ready."""
    import time as _t

    from app.models.storage_pool import SharedCacheEntry

    deadline = _t.time() + timeout
    while _t.time() < deadline:
        db_session.expire_all()
        entry = (
            db_session.query(SharedCacheEntry)
            .filter(
                SharedCacheEntry.storage_pool_id == pool_id,
                SharedCacheEntry.item_id == item_id,
                SharedCacheEntry.item_type == item_type,
            )
            .first()
        )
        if entry and entry.status == "ready":
            return True
        if entry and entry.status == "error":
            return False
        _t.sleep(5)
    return False


def _setup_bmc_via_troshkad(host, project_id: str, bmc_config: dict):
    """Start BMC endpoints (Redfish + IPMI) on the host for this project."""
    from app.services.troshkad_client import start_job, wait_for_job

    try:
        _teardown_bmc_via_troshkad(host, project_id)
    except Exception:
        pass

    net_data = bmc_config["bmc_network"]
    cidr = net_data.get("cidr", "192.168.100.0/24")
    params = {
        "project_id": project_id,
        "bmc_cidr": cidr,
        "bmc_gateway_ip": cidr.rsplit(".", 1)[0] + ".1",
        "bmc_username": net_data.get("bmcUsername", "admin"),
        "bmc_password": net_data.get("bmcPassword", "password"),
        "vms": [
            {"domain_name": vm["domain_name"], "bmc_ip": vm["bmc_ip"]}
            for vm in bmc_config["vms"]
        ],
        "dhcp_hosts": bmc_config.get("dhcp_hosts", []),
    }
    job_id = start_job(host, "/bmc/setup", params)
    job = wait_for_job(host, job_id, timeout=120)
    if job["status"] == "failed":
        error = job.get("result", {}).get("error", "BMC setup failed")
        return error
    return True


def _teardown_bmc_via_troshkad(host, project_id: str):
    """Stop all BMC endpoints and remove BMC bridge for this project."""
    from app.services.troshkad_client import start_job, wait_for_job

    job_id = start_job(host, "/bmc/teardown", {"project_id": project_id})
    job = wait_for_job(host, job_id, timeout=60)
    if job["status"] == "failed":
        logger.warning(
            "BMC teardown failed for %s: %s", project_id[:8], job.get("result")
        )


def _ensure_storage_library_ref(node, db_session):
    """Ensure a storage node has source=library and a resolved libraryItemId."""
    data = node.get("data", {})
    if data.get("source") == "pattern" or data.get("patternDiskId"):
        return
    if not data.get("libraryItemName") and not data.get("libraryItemId"):
        return
    if data.get("libraryItemName") or data.get("libraryItemId"):
        data.setdefault("source", "library")
    item_id = data.get("libraryItemId")
    if item_id:
        return
    _resolve_library_item_by_name(node, item_id, db_session)


def _prepare_topology_library_refs(topology, db_session, project=None):
    """Resolve libraryItemName refs on storage nodes before image cache / disk create."""
    changed = False
    for node in topology.get("nodes", []):
        if node.get("type") != "storageNode":
            continue
        before = (
            node.get("data", {}).get("libraryItemId"),
            node.get("data", {}).get("source"),
        )
        _ensure_storage_library_ref(node, db_session)
        after = (
            node.get("data", {}).get("libraryItemId"),
            node.get("data", {}).get("source"),
        )
        if after != before:
            changed = True
    if changed and project is not None:
        project.topology = topology
        db_session.commit()


def _collect_library_items(nodes, db_session, pool):
    """Collect library items from storage nodes for caching."""
    from app.models.library import LibraryItem

    items = []
    for node in nodes:
        if node.get("type") != "storageNode":
            continue
        data = node.get("data", {})
        if data.get("source") == "pattern" or data.get("patternDiskId"):
            continue
        _ensure_storage_library_ref(node, db_session)
        item_id = node.get("data", {}).get("libraryItemId")
        if not item_id:
            continue
        item = db_session.query(LibraryItem).filter_by(id=item_id).first()
        if not item:
            item, item_id = _resolve_library_item_by_name(
                node,
                item_id,
                db_session,
            )
        if not item or not item.s3_key:
            continue
        fmt = node.get("data", {}).get("format", "qcow2")
        cache_path = _image_cache_path(item_id, fmt, pool)
        items.append(
            {
                "item_id": item_id,
                "name": item.name,
                "s3_key": item.s3_key,
                "cache_path": cache_path,
                "expected_size": item.size_bytes,
                "source": _library_item_download_source(getattr(item, "source", None)),
                "source_provider_id": getattr(item, "source_provider_id", None),
            }
        )
    return items


def _resolve_library_item_by_name(node, item_id, db_session):
    """Try to resolve a library item by name when ID lookup fails.

    ``libraryItemName`` may use ``A|B|`` alternates (ordered; empty = optional).
    """
    from sqlalchemy import func as sa_func

    from app.models.library import LibraryItem
    from app.services.library_refs import split_library_item_names

    item_name = node.get("data", {}).get("libraryItemName")
    fmt = node.get("data", {}).get("format", "qcow2")
    if not item_name:
        return None, item_id
    names, optional = split_library_item_names(item_name)
    for name in names:
        item = (
            db_session.query(LibraryItem)
            .filter(
                sa_func.lower(LibraryItem.name) == name.lower(),
                LibraryItem.format == fmt,
            )
            .first()
        )
        if item:
            logger.info(
                "Library item %s not found by ID, resolved by name '%s' → %s",
                item_id[:8] if item_id else "?",
                name,
                item.id[:8],
            )
            node["data"]["libraryItemId"] = item.id
            node["data"]["libraryItemName"] = item.name
            return item, item.id
    if optional:
        node["data"].pop("libraryItemId", None)
        node["data"].pop("libraryItemName", None)
        node["data"].pop("source", None)
    return None, item_id


def _collect_pxe_boot_isos(nodes, db_session, pool):
    """Collect PXE boot ISO items from VM nodes for caching."""
    from app.models.library import LibraryItem

    items = []
    for node in nodes:
        if node.get("type") != "vmNode":
            continue
        item_id = node.get("data", {}).get("pxeBootIsoId")
        if not item_id:
            continue
        item = db_session.query(LibraryItem).filter_by(id=item_id).first()
        if not item or not item.s3_key:
            continue
        cache_path = _image_cache_path(item_id, "iso", pool)
        items.append(
            {
                "item_id": item_id,
                "name": item.name,
                "s3_key": item.s3_key,
                "cache_path": cache_path,
                "expected_size": item.size_bytes,
                "source": _library_item_download_source(getattr(item, "source", None)),
                "source_provider_id": getattr(item, "source_provider_id", None),
            }
        )
    return items


def _pattern_disk_cache_item(db_session, node, pool, provider_id=None) -> dict | None:
    """Build one pattern-disk cache item from a storage node, or None if skip."""
    from app.models.pattern import Pattern, PatternDisk
    from app.services.pattern_locations import pattern_disk_source_for_cluster
    from app.services.s3_storage import (
        cluster_s3_to_upload_creds,
        get_cluster_s3_config,
    )

    data = node.get("data", {})
    pattern_id = data.get("patternId")
    pattern_disk_id = data.get("patternDiskId")
    if not (pattern_id and pattern_disk_id):
        return None
    pd = (
        db_session.query(PatternDisk)
        .filter_by(id=pattern_disk_id, pattern_id=pattern_id)
        .first()
    )
    if not pd or not pd.s3_key:
        return None
    cache_path = _pattern_cache_path(
        pattern_id,
        pd.source_disk_id,
        _ext_from_s3_key(pd.s3_key, pd.format),
        pool,
    )
    disk_name = data.get("label") or data.get("name") or node.get("id", "")[:8]
    pattern_obj = db_session.query(Pattern).filter_by(id=pattern_id).first()
    source = pattern_disk_source_for_cluster(db_session, pattern_disk_id, provider_id)
    source_provider_id = (
        pattern_obj.source_provider_id if source == "obc" and pattern_obj else None
    )
    item = {
        "item_id": pattern_disk_id,
        "name": disk_name,
        "s3_key": pd.s3_key,
        "cache_path": cache_path,
        "expected_size": pd.size_bytes,
        "source": source or "local",
        "source_provider_id": source_provider_id,
    }
    if source == "obc" and source_provider_id:
        obc_cfg = get_cluster_s3_config(db_session, source_provider_id)
        if obc_cfg:
            item["download_creds"] = cluster_s3_to_upload_creds(obc_cfg)
    return item


def _collect_pattern_disks(nodes, db_session, pool, provider_id=None):
    """Collect pattern disk items from storage nodes for caching."""
    items = []
    for node in nodes:
        if node.get("type") != "storageNode":
            continue
        item = _pattern_disk_cache_item(db_session, node, pool, provider_id)
        if item:
            items.append(item)
    return items


def _snapshot_disk_to_cache_item(sd, snapshot_item_id, data):
    """Convert a snapshot disk record to a cache item dict, or None if no s3_key."""
    if not sd.s3_key:
        return None
    parts = sd.s3_key.rsplit("/", 1)[-1].rsplit(".", 1)
    orig_disk_id = parts[0] if parts else sd.id
    cache_path = _snapshot_cache_path(
        snapshot_item_id,
        orig_disk_id,
        sd.format,
    )
    label = data.get("label") or data.get("name") or snapshot_item_id[:8]
    return {
        "item_id": sd.id,
        "name": label,
        "s3_key": sd.s3_key,
        "cache_path": cache_path,
        "expected_size": sd.size_bytes,
        "source": "local",
        "source_provider_id": None,
    }


def _collect_snapshot_disks(nodes, db_session):
    """Collect snapshot disk items from storage nodes for caching."""
    from app.models.library import LibraryItemDisk

    items = []
    for node in nodes:
        if node.get("type") != "storageNode":
            continue
        data = node.get("data", {})
        if data.get("source") != "snapshot":
            continue
        snapshot_item_id = data.get("snapshotItemId")
        if not snapshot_item_id:
            continue
        snap_disks = (
            db_session.query(LibraryItemDisk)
            .filter_by(
                library_item_id=snapshot_item_id,
                format=data.get("format", "qcow2"),
            )
            .order_by(LibraryItemDisk.boot_order)
            .all()
        )
        for sd in snap_disks:
            item = _snapshot_disk_to_cache_item(sd, snapshot_item_id, data)
            if item:
                items.append(item)
    return items


def _shared_cache_item_ready(db_session, pool, host, ic) -> bool:
    """True if shared cache is ready and the file exists (else purge stale entry)."""
    status, entry = _check_shared_cache(db_session, pool, ic["item_id"], "image")
    if status != "ready":
        return False
    if _verify_shared_cache_file(host, ic):
        return True
    if entry:
        db_session.delete(entry)
        db_session.commit()
    return False


def _wait_or_claim_shared_cache(db_session, pool, _host, ic) -> str:
    """Handle downloading/claim. Returns 'skip', 'waited', or 'claim'."""
    status, _entry = _check_shared_cache(db_session, pool, ic["item_id"], "image")
    if status != "downloading":
        return "claim"
    logger.info("  %s being downloaded by another host, waiting...", ic["name"])
    if _wait_for_shared_cache(db_session, pool.id, ic["item_id"], "image"):
        logger.info("  %s now available on shared storage", ic["name"])
        return "waited"
    logger.warning("  %s download timed out, will retry", ic["name"])
    return "claim"


def _filter_shared_cache_items(items_to_cache, host, db_session, pool):
    """Filter out items already on shared storage, coordinate concurrent downloads."""
    items_needing_download = []
    for ic in items_to_cache:
        if ic["cache_path"].startswith("/var/lib/troshka/local/"):
            items_needing_download.append(ic)
            continue
        if _shared_cache_item_ready(db_session, pool, host, ic):
            continue
        outcome = _wait_or_claim_shared_cache(db_session, pool, host, ic)
        if outcome == "waited":
            continue
        rel_path = ic["cache_path"].replace("/var/lib/troshka/shared/", "")
        _create_shared_cache_entry(db_session, pool, ic["item_id"], "image", rel_path)
        items_needing_download.append(ic)
    return items_needing_download


def _verify_shared_cache_file(host, ic):
    """Check if a shared cache file actually exists on disk."""
    try:
        jid = start_job(host, "/files/stat", {"path": ic["cache_path"]})
        stat_job = wait_for_job(host, jid, timeout=10)
        if stat_job.get("result", {}).get("exists"):
            logger.info("  %s already on shared storage, skipping", ic["name"])
            return True
    except TroshkadError:
        pass
    logger.warning(
        "  %s cache entry says ready but file missing, re-downloading",
        ic["name"],
    )
    return False


def _filter_locally_cached_items(items_to_cache, host):
    """Filter out items already cached locally on the host."""
    items_to_download = []
    for ic in items_to_cache:
        try:
            jid = start_job(host, "/files/stat", {"path": ic["cache_path"]})
            stat_job = wait_for_job(host, jid, timeout=10)
            if stat_job.get("result", {}).get("exists"):
                logger.info("  %s already cached locally, skipping", ic["name"])
                continue
        except TroshkadError:
            pass
        items_to_download.append(ic)
    return items_to_download


def _library_item_download_source(item_source: str | None) -> str:
    """Map LibraryItem.source to cache download source for _select_download_creds.

    LibraryItem.source ``central`` means the curated read-only gold store
    (sync_central_library). That is *not* PatternLocation ``central``, which
    means the instance's shared read/write bucket. Emit ``gold`` so downloads
    hit troshka-gold-images instead of the empty local sandbox S4.
    """
    if item_source == "central":
        return "gold"
    return item_source or "local"


def _select_download_creds(ic, s3_creds, s3_bucket, readonly_creds):
    """Pick (creds, bucket) for a cache item based on its source.

    obc disks carry cluster ``download_creds``; gold disks come from the
    read-only admin store; central/local (and anything else) come from the
    instance's own read/write bucket — the store reachable from every provider.

    Note: LibraryItem.source=central must be remapped to gold *before* this
    helper (see _library_item_download_source); PatternLocation central stays
    as ``central`` and correctly uses the RW bucket.
    """
    if ic.get("download_creds"):
        creds = ic["download_creds"]
        return creds, creds.get("bucket", s3_bucket)
    if ic.get("source") == "gold" and readonly_creds:
        return readonly_creds, readonly_creds["bucket"]
    return s3_creds, s3_bucket


def _start_download_jobs(items_to_download, host):
    """Start S3 download jobs on the host for each item. Returns list of active jobs."""
    from app.services import s3_storage
    from app.services.s3_storage import (
        _get_readonly_s3_config,
        _get_s3_config,
        s3_creds_for_host,
    )

    s3_creds = _get_s3_config()
    s3_bucket = s3_storage._bucket()
    readonly_creds = _get_readonly_s3_config()
    active_jobs = []
    for ic in items_to_download:
        dl_creds, dl_bucket = _select_download_creds(
            ic, s3_creds, s3_bucket, readonly_creds
        )
        dl_creds = s3_creds_for_host(dl_creds)
        s3_url = f"s3://{dl_bucket}/{ic['s3_key']}"
        try:
            job_id = start_job(
                host,
                "/images/cache",
                {
                    "s3_url": s3_url,
                    "dest_path": ic["cache_path"],
                    "expected_size": ic.get("expected_size", 0),
                    "expected_format": (
                        "qcow2" if ic["cache_path"].endswith(".qcow2") else None
                    ),
                    "aws_access_key_id": dl_creds.get("access_key_id", ""),
                    "aws_secret_access_key": dl_creds.get("secret_access_key", ""),
                    "aws_region": dl_creds.get("region", "us-east-1"),
                    "aws_endpoint_url": dl_creds.get("endpoint_url", ""),
                },
            )
            active_jobs.append(
                {
                    "job_id": job_id,
                    "name": ic["name"],
                    "item_id": ic["item_id"],
                    "expected_size": ic.get("expected_size", 0),
                }
            )
            logger.info(
                "  cache job started: %s (%s) -> %s",
                ic["name"],
                ic["item_id"][:8],
                ic["cache_path"],
            )
        except TroshkadError as e:
            logger.exception("Failed to start cache job for %s: %s", ic["name"], e)
    return active_jobs


def _format_in_progress_download(name, expected_size, downloaded_gb):
    """Format a progress string for an actively downloading item."""
    total_gb = expected_size / (1024**3) if expected_size else 0
    if downloaded_gb > 0 and total_gb > 0:
        pct = min(99, int(downloaded_gb / total_gb * 100))
        return f"{name}: {downloaded_gb:.1f} / {total_gb:.1f} GB ({pct}%)"
    if total_gb > 0:
        return f"{name}: downloading {total_gb:.1f} GB..."
    return f"{name}: downloading..."


def _build_download_progress_items(active_jobs, completed, failed, host):
    """Build progress display items for active download jobs."""

    items = []
    for aj in active_jobs:
        exp = aj.get("expected_size", 0)
        size_str = f"{exp / (1024**3):.1f} GB" if exp else ""
        if aj["job_id"] in completed:
            items.append(f"{aj['name']}: done{f' ({size_str})' if size_str else ''}")
        elif aj["job_id"] in failed:
            items.append(f"{aj['name']}: failed")
        else:
            downloaded_gb = _get_download_progress_gb(host, aj["job_id"])
            items.append(_format_in_progress_download(aj["name"], exp, downloaded_gb))
    return items


def _get_download_progress_gb(host, job_id):
    """Parse download progress in GB from a cache job's output."""
    from app.services.troshkad_client import poll_job

    try:
        job = poll_job(host, job_id)
        for line in reversed(job.get("output", [])):
            line = line.strip()
            if "Downloading:" in line and "GB" in line:
                try:
                    return float(
                        line.split("Downloading:")[1].strip().replace("GB", "").strip()
                    )
                except (ValueError, IndexError):
                    pass
                break
    except TroshkadError:
        pass
    return 0.0


def _poll_single_download_job(aj, host, completed, failed, is_shared, db_session, pool):
    """Poll a single download job and update completed/failed sets."""
    from app.services.troshkad_client import poll_job

    if aj["job_id"] in completed or aj["job_id"] in failed:
        return
    try:
        job = poll_job(host, aj["job_id"])
    except TroshkadError:
        return
    if job["status"] == "completed":
        completed.add(aj["job_id"])
        logger.info("cache: %s downloaded", aj["name"])
        if is_shared:
            _mark_shared_cache_ready(db_session, pool.id, aj["item_id"], "image")
    elif job["status"] == "failed":
        failed.add(aj["job_id"])
        logger.error(
            "cache: %s failed: %s",
            aj["name"],
            job.get("result", {}).get("error", ""),
        )
        if is_shared:
            _mark_shared_cache_error(db_session, pool.id, aj["item_id"], "image")


def _poll_download_jobs(active_jobs, host, db_session, pool, progress_callback):
    """Poll download jobs until all complete or stall timeout is reached."""

    completed: set[str] = set()
    failed: set[str] = set()
    stale_polls = 0
    last_completed_count = 0
    is_shared = pool and pool.mode.startswith("shared")

    while len(completed) + len(failed) < len(active_jobs):
        _time.sleep(5)
        for aj in active_jobs:
            _poll_single_download_job(
                aj, host, completed, failed, is_shared, db_session, pool
            )

        if progress_callback:
            done_count = len(completed) + len(failed)
            items = _build_download_progress_items(
                active_jobs,
                completed,
                failed,
                host,
            )
            progress_callback(f"{done_count}/{len(active_jobs)}", items)

        if len(completed) + len(failed) == last_completed_count:
            stale_polls += 1
        else:
            stale_polls = 0
            last_completed_count = len(completed) + len(failed)

        if stale_polls >= 720:  # 1 hour with no progress
            logger.error("Download stalled for 1 hour, aborting")
            return failed

    return failed


def cache_library_images(topology: dict, host, db_session, progress_callback=None):
    """Download all library images and pattern disks to host cache via troshkad.

    Uses troshkad images/cache endpoint for each item. Downloads run in parallel
    as separate jobs on the host agent.

    Args:
        topology: Project topology dict
        host: Host model instance
        db_session: SQLAlchemy session
        progress_callback: optional callback(downloaded_bytes, total_bytes)
    """
    pool = _get_host_pool(host, db_session)
    nodes = topology.get("nodes", [])

    # Collect all items to cache from topology
    items_to_cache = []
    items_to_cache.extend(_collect_library_items(nodes, db_session, pool))
    items_to_cache.extend(_collect_pxe_boot_isos(nodes, db_session, pool))
    provider_id = getattr(host, "provider_id", None)
    items_to_cache.extend(_collect_pattern_disks(nodes, db_session, pool, provider_id))
    items_to_cache.extend(_collect_snapshot_disks(nodes, db_session))

    # Deduplicate
    seen_ids = set()
    deduped = []
    for ic in items_to_cache:
        if ic["item_id"] not in seen_ids:
            seen_ids.add(ic["item_id"])
            deduped.append(ic)
    items_to_cache = deduped

    logger.info("cache_library_images: %d items to cache", len(items_to_cache))
    if not items_to_cache:
        return []

    # For shared pools: skip items already cached, coordinate downloads
    if pool and pool.mode.startswith("shared"):
        items_to_cache = _filter_shared_cache_items(
            items_to_cache,
            host,
            db_session,
            pool,
        )

    # Check which items already exist on host (local cache)
    items_to_download = _filter_locally_cached_items(items_to_cache, host)
    if not items_to_download:
        logger.info("  all items cached, no downloads needed")
        return []

    # Start and poll download jobs
    active_jobs = _start_download_jobs(items_to_download, host)
    if not active_jobs:
        return []

    failed = _poll_download_jobs(
        active_jobs,
        host,
        db_session,
        pool,
        progress_callback,
    )
    failed_names = [aj["name"] for aj in active_jobs if aj["job_id"] in failed]
    if failed_names:
        logger.error(
            "cache_library_images: %d/%d downloads failed: %s",
            len(failed_names),
            len(active_jobs),
            ", ".join(failed_names),
        )
    return failed_names


# ── Async orchestrators ──


def _resolve_network_host_ip(host, db_session, project_id):
    from app.models.mesh_peer import ProjectMeshPeer
    from app.models.project import Project

    project = db_session.query(Project).filter_by(id=project_id).first()
    if project and project.mesh_subnet_id:
        mesh_peers = (
            db_session.query(ProjectMeshPeer).filter_by(project_id=project_id).all()
        )
        peer_ips = [p.wg_address.split("/")[0] for p in mesh_peers]
        this_peer = next((p for p in mesh_peers if p.host_id == host.id), None)
        host_ip = this_peer.wg_address.split("/")[0] if this_peer else host.ip_address
    else:
        all_hosts = db_session.query(Host).filter(Host.state == "active").all()
        peer_ips = [h.ip_address for h in all_hosts if h.ip_address]
        host_ip = host.ip_address
    return host_ip, peer_ips


def _inject_lb_port_forwards(network_config, topology, vni_map):
    lb = network_config.get("loadbalancer")
    if not lb or not lb.get("frontends") or not lb.get("external", True):
        return
    gw = network_config.get("gateway")
    if not gw:
        first_vni = next(iter(vni_map.values()), None)
        if first_vni:
            from app.services.vxlan import _transit_subnet

            transit = _transit_subnet(first_vni)
            network_config["gateway"] = {
                "name": "lb-gateway",
                "mode": "nat-portforward",
                "outbound_policy": "allow-all",
                "outbound_ports": "",
                "port_forwards": [],
                "eip_private_ips": [],
                "transit_ns_ip": transit["ns_ip"],
            }
        gw = network_config.get("gateway")
    if not gw:
        return
    if gw.get("mode") not in ("nat", "nat-portforward"):
        gw["mode"] = "nat-portforward"
    pf_list = gw.get("port_forwards", [])
    lb_eip_priv = _find_lb_eip_private_ip(lb, gw, topology)
    for fe in lb["frontends"]:
        pf_list.append(
            {
                "extPort": fe["bindPort"],
                "intIp": gw.get("transit_ns_ip", ""),
                "intPort": fe["bindPort"],
                "_private_ip": lb_eip_priv,
            }
        )
    gw["port_forwards"] = pf_list


def _find_lb_eip_private_ip(lb, gw, topology):
    lb_ext_ip_id = lb.get("ext_ip_id", "")
    if lb_ext_ip_id:
        for eip in topology.get("externalIps", []):
            if eip.get("id") == lb_ext_ip_id and eip.get("_private_ip"):
                return eip["_private_ip"]
    eip_priv_ips = gw.get("eip_private_ips", [])
    return eip_priv_ips[0] if eip_priv_ips else ""


def _setup_networks_via_troshkad(host, topology, vni_map, db_session, project_id):
    """Set up full VXLAN mesh networking via troshkad.

    Builds the network config and sends it to the networks/full-setup endpoint.
    Returns True on success, error string on failure.
    """
    from app.services.vxlan import build_host_network_config

    host_ip, peer_ips = _resolve_network_host_ip(host, db_session, project_id)
    network_config = build_host_network_config(topology, vni_map, peer_ips)
    _inject_lb_port_forwards(network_config, topology, vni_map)

    params = {
        "project_id": project_id,
        "host_ip": host_ip,
        "networks": network_config.get("networks", []),
        "gateway": network_config.get("gateway"),
        "routers": network_config.get("routers", []),
    }

    try:
        job_id = start_job(host, "/networks/full-setup", params)
        job = wait_for_job(host, job_id, timeout=120)
        if job["status"] == "failed":
            error = job.get("result", {}).get("error", "Network setup failed")
            return f"Network setup failed: {error}"
        return True
    except TroshkadError as e:
        return f"Network setup failed: {e}"


def _push_mesh_config_to_peer(db, project_id, peer):
    if not peer.host_id:
        return "Peer has no host_id"
    peer_host_id: str = peer.host_id
    host = db.query(Host).filter_by(id=peer_host_id).first()
    if not host:
        return f"Host {peer_host_id[:8]} not found"
    config = get_peer_config_for_host(db, project_id, peer_host_id)
    try:
        job_id = start_job(host, "/mesh/setup", config)
        job = wait_for_job(host, job_id, timeout=60)
        if job["status"] == "failed":
            error_msg = job.get("result", {}).get("error", "unknown")
            return f"Host {host.id[:8]}: {error_msg}"
    except Exception as e:
        return f"Host {host.id[:8]}: {e}"
    return None


def _rollback_mesh(db, project_id, peers):
    for peer in peers:
        host = db.query(Host).filter_by(id=peer.host_id).first()
        if host:
            try:
                troshkad_request(
                    host, "DELETE", f"/mesh/teardown?project_id={project_id}"
                )
            except Exception:
                pass
    delete_mesh_peers(db, project_id)


def _setup_mesh(db, project, host_assignments, host_ips):
    """Push WireGuard configs to all hosts. Returns True on success."""

    peers = create_mesh_peers(
        db,
        project.id,
        host_assignments,
        project.mesh_network_host_id,
        host_ips,
    )

    errors = []
    for peer in peers:
        err = _push_mesh_config_to_peer(db, project.id, peer)
        if err:
            errors.append(err)

    if errors:
        logger.error("Mesh setup failed: %s", errors)
        _rollback_mesh(db, project.id, peers)
        return False
    return True


def _setup_remote_host_network(
    host_id,
    network_host_id,
    network_nodes,
    vni_map,
    all_wg_ips,
    wg_ip_map,
    project_id,
    db,
):
    """Set up VXLAN + bridge on a single remote (non-network) host. Returns error string or None."""
    if host_id == network_host_id:
        return None

    host = db.query(Host).filter_by(id=host_id).first()
    if not host:
        return f"Host {host_id[:8]} not found"

    networks = []
    for node in network_nodes:
        vni = vni_map.get(node["id"])
        if vni:
            networks.append(
                {
                    "vni": vni,
                    "bridge_name": f"br-{vni}",
                    "wg_peer_ips": all_wg_ips,
                    "mtu": node.get("data", {}).get("mtu"),
                }
            )

    params = {
        "project_id": project_id,
        "wg_local_ip": wg_ip_map[host_id],
        "networks": networks,
    }
    try:
        job_id = start_job(host, "/mesh/join-network", params)
        job = wait_for_job(host, job_id, timeout=120)
        if job["status"] == "failed":
            error_msg = job.get("result", {}).get("error", "unknown")
            return f"Host {host_id[:8]}: {error_msg}"
    except Exception as e:
        return f"Host {host_id[:8]}: {e}"
    return None


def _setup_remote_networks(db, project, host_assignments, vni_map, topology):
    """Set up VXLAN + bridge on remote (non-network) hosts."""
    from app.models.mesh_peer import ProjectMeshPeer

    network_host_id = project.mesh_network_host_id
    all_peers = db.query(ProjectMeshPeer).filter_by(project_id=project.id).all()
    wg_ip_map = {p.host_id: p.wg_address.split("/")[0] for p in all_peers}
    all_wg_ips = list(wg_ip_map.values())

    network_nodes = [
        n
        for n in topology.get("nodes", [])
        if n.get("type") == "networkNode"
        and n.get("data", {}).get("networkType") != "bmc"
    ]

    errors = []
    for host_id, vm_ids in host_assignments.items():
        err = _setup_remote_host_network(
            host_id,
            network_host_id,
            network_nodes,
            vni_map,
            all_wg_ips,
            wg_ip_map,
            project.id,
            db,
        )
        if err:
            errors.append(err)

    if errors:
        logger.error("Remote network setup failed: %s", errors)
        return False
    return True


def _teardown_networks_via_troshkad(host, project_id, vni_map):
    """Tear down project networking via troshkad."""
    vni_list = list(vni_map.values()) if vni_map else []
    try:
        job_id = start_job(
            host,
            "/networks/full-teardown",
            {
                "project_id": project_id,
                "vni_list": vni_list,
            },
        )
        wait_for_job(host, job_id, timeout=60)
    except TroshkadError as e:
        logger.warning("Network teardown error for %s: %s", project_id[:8], e)


def _setup_pxe_via_troshkad(host, topology, vni_map, project_id=""):
    """Set up PXE boot services for managed-mode PXE networks.

    Extracts kernel/initrd from cached ISOs and starts HTTP install source
    server inside the network namespace.
    """
    from app.services.vxlan import build_host_network_config

    network_config = build_host_network_config(topology, vni_map, [])

    for net in network_config.get("networks", []):
        pxe = net.get("pxe_config")
        if not pxe or pxe.get("server_mode") != "builtin":
            continue
        iso_path = pxe.get("iso_path")
        if not iso_path:
            continue

        gateway_ip = ""
        dhcp_config = net.get("dhcp_config", {})
        if dhcp_config:
            gateway_ip = dhcp_config.get("gateway", "")

        try:
            job_id = start_job(
                host,
                "/pxe/setup",
                {
                    "project_id": project_id,
                    "vni": net["vni"],
                    "iso_path": iso_path,
                    "gateway_ip": gateway_ip,
                    "http_port": pxe.get("http_port", 8080),
                    "tftp_root": pxe.get("tftp_root", ""),
                },
            )
            job = wait_for_job(host, job_id, timeout=120)
            if job["status"] == "failed":
                logger.error(
                    "PXE setup failed for VNI %s: %s",
                    net["vni"],
                    job.get("result", {}).get("error", ""),
                )
        except TroshkadError as e:
            logger.exception("PXE setup failed for VNI %s: %s", net["vni"], e)


def _create_seed_isos_via_troshkad(host, project_id, topology, pool=None):
    """Create cloud-init seed ISOs via troshkad seeds/create-batch."""
    from app.services.cloud_init import generate_metadata, generate_userdata

    nodes = topology.get("nodes", [])
    seeds = []
    for node in nodes:
        if node.get("type") != "vmNode":
            continue
        data = node.get("data", {})
        if not data.get("cloudInit"):
            continue

        node_id = node["id"]
        vm_label = data.get("name", "vm")
        userdata = generate_userdata(data)
        metadata = generate_metadata(vm_label)
        path = _seed_path(project_id, node_id, pool)

        seed = {
            "path": path,
            "user_data": userdata,
            "meta_data": metadata,
        }
        network_config = data.get("ciNetworkConfig", "")
        if network_config:
            seed["network_config"] = network_config
        seeds.append(seed)

    if not seeds:
        return

    try:
        job_id = start_job(host, "/seeds/create-batch", {"seeds": seeds})
        job = wait_for_job(host, job_id, timeout=60)
        if job["status"] == "failed":
            logger.error(
                "Seed ISO creation failed: %s", job.get("result", {}).get("error", "")
            )
    except TroshkadError as e:
        logger.exception("Seed ISO creation failed: %s", e)


def _resolve_disk_backing(disk, pool=None):
    """Resolve the backing file path for a disk based on its source type."""
    if (
        disk.get("source") == "pattern"
        and disk.get("patternId")
        and disk.get("patternDiskId")
    ):
        from app.core.database import SessionLocal as _SL
        from app.models.pattern import PatternDisk as _PD

        _s = _SL()
        _pd = _s.query(_PD).filter_by(id=disk["patternDiskId"]).first()
        _cache_disk_id = _pd.source_disk_id if _pd else disk["patternDiskId"]
        # Cache filename follows the ACTUAL stored format (from the s3 key),
        # not the disk's declared format — captures always flatten to qcow2.
        _cache_ext = (
            _ext_from_s3_key(_pd.s3_key, disk["format"]) if _pd else disk["format"]
        )
        _s.close()
        return _pattern_cache_path(disk["patternId"], _cache_disk_id, _cache_ext, pool)

    if disk.get("source") == "snapshot" and disk.get("snapshotItemId"):
        from app.core.database import SessionLocal as _SL2
        from app.models.library import LibraryItemDisk as _LID

        _s2 = _SL2()
        _snap_disks = (
            _s2.query(_LID)
            .filter_by(library_item_id=disk["snapshotItemId"], format=disk["format"])
            .order_by(_LID.boot_order)
            .all()
        )
        backing = None
        if _snap_disks:
            s3_key = _snap_disks[0].s3_key
            parts = s3_key.rsplit("/", 1)[-1].rsplit(".", 1)
            orig_disk_id = parts[0] if parts else _snap_disks[0].id
            backing = _snapshot_cache_path(
                disk["snapshotItemId"], orig_disk_id, disk["format"]
            )
        _s2.close()
        return backing

    if disk.get("source") == "library" and disk.get("library_item_id"):
        return _image_cache_path(disk["library_item_id"], disk["format"], pool)

    return None


def _create_vm_disks_via_troshkad(host, project_id, vm, vm_disks, pool=None):
    """Create disk images for a VM via troshkad disks/create. Returns list of job IDs."""
    job_ids = []
    for disk in vm_disks:
        if disk["format"] == "iso":
            continue
        dp = _disk_path(
            project_id, vm["node_id"], disk["node_id"], disk["format"], pool
        )

        backing = _resolve_disk_backing(disk, pool)

        params = {
            "path": dp,
            "size_gb": disk["size_gb"],
            "format": disk["format"],
        }
        if backing:
            params["backing_file"] = backing

        job_id = start_job(host, "/disks/create", params, request_timeout=60)
        job_ids.append(job_id)
    return job_ids


def _build_vm_disk_list(vm, vm_disks, project_id, pool):
    """Build the disk list for virt-install from topology disk nodes."""
    vm_dir = _vm_dir(project_id, pool)
    disks = []
    for disk in vm_disks:
        if disk["format"] == "iso":
            if disk.get("library_item_id"):
                cache_path = _image_cache_path(disk["library_item_id"], "iso", pool)
                link_path = (
                    f"{vm_dir}/{vm['node_id'][:8]}-{disk['library_item_id'][:8]}.iso"
                )
                disks.append(
                    {
                        "path": link_path,
                        "bus": "sata",
                        "device": "cdrom",
                        "symlink_from": cache_path,
                    }
                )
            continue
        dp = _disk_path(
            project_id, vm["node_id"], disk["node_id"], disk["format"], pool
        )
        disk_dict = {"path": dp, "bus": disk["bus"]}
        if disk.get("rotation_rate") is not None:
            disk_dict["rotation_rate"] = disk["rotation_rate"]
        disks.append(disk_dict)

    if vm.get("cloud_init"):
        disks.append(
            {
                "path": _seed_path(project_id, vm["node_id"], pool),
                "bus": "sata",
                "device": "cdrom",
            }
        )
    return disks


def _translate_boot_devices(vm, topology):
    """Translate canvas boot device IDs to libvirt boot types."""
    boot_devs = []
    seen_boot = set()
    all_nodes = {n["id"]: n for n in topology.get("nodes", [])}
    for dev in vm.get("boot_devices", []):
        if dev == "network":
            bt = "network"
        else:
            snode = all_nodes.get(dev)
            if snode and snode.get("type") == "storageNode":
                bt = "cdrom" if snode.get("data", {}).get("format") == "iso" else "hd"
            else:
                bt = "hd"
        if bt not in seen_boot:
            boot_devs.append(bt)
            seen_boot.add(bt)
    return boot_devs


def _create_vm_via_troshkad(
    host,
    project_id,
    vm,
    topology,
    vni_map,
    pool=None,
    disk_cache=None,
    clock_offset=None,
    mtu_map=None,
):
    """Create a VM definition via troshkad vms/create."""
    vm_name = _vm_domain_name(project_id, vm["node_id"])
    vm_disks = _find_vm_disks(vm["node_id"], topology)
    vm_disks = _order_vm_disks_by_boot(vm_disks, vm.get("boot_devices") or [])
    vm_networks = _find_vm_networks(
        vm["node_id"], topology, vni_map, project_id, mtu_map
    )

    disks = _build_vm_disk_list(vm, vm_disks, project_id, pool)

    networks = []
    for net in vm_networks:
        entry = {"bridge": net["bridge"], "model": net.get("model", "virtio")}
        if net["mac"]:
            entry["mac"] = net["mac"]
        if net.get("mtu") is not None:
            entry["mtu"] = net["mtu"]
        if net.get("allow_nested_macs"):
            entry["allow_nested_macs"] = True
        networks.append(entry)

    from app.services.headless import serial_exec_needs_headless

    boot_devs = _translate_boot_devices(vm, topology)

    headless = vm.get("headless")
    if headless is None:
        headless = serial_exec_needs_headless(
            serial_exec_type=vm.get("serial_exec_type", "")
        )

    params = {
        "domain_name": vm_name,
        "vcpus": vm["vcpus"],
        "ram_mb": vm["ram_gb"] * 1024,
        "disks": disks,
        "networks": networks,
        "firmware": vm.get("firmware", "bios"),
        "secure_boot": vm.get("secure_boot", False),
        "boot_devs": boot_devs,
        "video_model": vm.get("video_model", "virtio"),
        "input_model": vm.get("input_model", "virtio"),
        "serial_exec_type": vm.get("serial_exec_type", ""),
    }
    if is_valid_smbios_uuid(vm.get("uuid")):
        params["uuid"] = str(vm["uuid"])
    if headless:
        params["headless"] = True
    if vm.get("machine_type"):
        params["machine_type"] = vm["machine_type"]
    if disk_cache:
        params["disk_cache"] = disk_cache
    if clock_offset is not None:
        params["clock_offset"] = clock_offset

    job_id = start_job(host, "/vms/create", params)
    return job_id


def _setup_metadata_via_troshkad(host, project_id, topology, vni_map):
    """Deploy the cloud-init metadata service via troshkad metadata/deploy."""
    from app.services.cloud_init import generate_metadata, generate_userdata

    nodes = topology.get("nodes", [])
    vm_configs = {}
    for node in nodes:
        if node.get("type") != "vmNode":
            continue
        data = node.get("data", {})
        if not data.get("cloudInit"):
            continue
        vm_label = data.get("name", "vm")
        userdata = generate_userdata(data)
        metadata = generate_metadata(vm_label)
        for nic in data.get("nics", []):
            mac = nic.get("mac", "").lower()
            if mac:
                vm_configs[mac] = {
                    "vm_name": vm_label,
                    "userdata": userdata,
                    "metadata": metadata,
                }

    if not vm_configs:
        return

    from app.services.deploy_topology import metadata_bridges_for_topology

    bridges = metadata_bridges_for_topology(topology, vni_map)
    ns = f"troshka-{project_id[:8]}"

    try:
        job_id = start_job(
            host,
            "/metadata/deploy",
            {
                "project_id": project_id,
                "bridges": bridges,
                "vm_configs": vm_configs,
                "namespace": ns,
            },
        )
        wait_for_job(host, job_id, timeout=30)
        logger.info("Metadata service deployed for %s", project_id[:8])
    except TroshkadError as e:
        logger.warning(
            "Metadata service deployment failed for %s: %s", project_id[:8], e
        )


def _start_ordered_vms(host, project_id, vms, start_order):
    """Start VMs that have explicit start order entries (sequentially).

    Returns (ordered_vm_ids, failed) where ordered_vm_ids is the set of VM IDs
    that were in the start order, and failed is a list of (name, error) tuples.
    """
    ordered_vm_ids = set()
    failed = []
    for entry in start_order:
        vm_id = entry.get("vmId", "")
        vm = next((v for v in vms if v["node_id"] == vm_id), None)
        if not vm:
            continue
        ordered_vm_ids.add(vm_id)
        if entry.get("autoStart", True) is False:
            logger.info(
                "Deploy %s: skipping %s (auto-start disabled)",
                project_id[:8],
                vm["name"],
            )
            continue
        delay = entry.get("delaySeconds", 0)
        if delay > 0:
            _time.sleep(delay)
        vm_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            job_id = start_job(host, _VMS_START_PATH, {"domain_name": vm_name})
            wait_for_job(host, job_id, timeout=120)
        except TroshkadError as e:
            logger.warning(_VM_START_FAILED, vm_name, e)
            failed.append((vm["name"], str(e)))
    return ordered_vm_ids, failed


def _start_unordered_vms(host, project_id, vms, ordered_vm_ids, topology):
    """Start VMs not in start order (parallel), skipping powerOnAtDeploy=false.

    Returns list of (name, error) tuples for any VMs that failed.
    """
    power_on_map = {}
    for node in topology.get("nodes", []):
        if node.get("type") == "vmNode":
            power_on_map[node["id"]] = node.get("data", {}).get("powerOnAtDeploy", True)

    failed = []
    unordered_jobs = []
    for vm in vms:
        if vm["node_id"] in ordered_vm_ids:
            continue
        if not power_on_map.get(vm["node_id"], True):
            logger.info(
                "Deploy %s: skipping %s (powerOnAtDeploy=false)",
                project_id[:8],
                vm["name"],
            )
            continue
        vm_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            job_id = start_job(host, _VMS_START_PATH, {"domain_name": vm_name})
            unordered_jobs.append((vm["name"], vm_name, job_id))
        except TroshkadError as e:
            logger.warning(_VM_START_FAILED, vm_name, e)
            failed.append((vm["name"], str(e)))

    for name, vm_name, job_id in unordered_jobs:
        try:
            wait_for_job(host, job_id, timeout=120)
        except TroshkadError as e:
            logger.warning(_VM_START_FAILED, vm_name, e)
            failed.append((name, str(e)))
    return failed


def _start_vms_via_troshkad(host, project_id, topology):
    """Start VMs respecting start order via troshkad vms/start.
    Returns list of (vm_name, error) for any VMs that failed to start."""
    vms = _extract_vms(topology)
    start_order = topology.get("startOrder", [])

    ordered_vm_ids = set()
    failed = []
    if start_order:
        ordered_vm_ids, failed = _start_ordered_vms(host, project_id, vms, start_order)

    unordered_failed = _start_unordered_vms(
        host, project_id, vms, ordered_vm_ids, topology
    )
    failed.extend(unordered_failed)

    return failed


def _project_deleted(project_id: str) -> bool:
    """Check if a project was deleted or destroy started mid-deploy."""
    from app.core.database import SessionLocal
    from app.models.project import Project

    check_s = SessionLocal()
    try:
        project = check_s.query(Project).filter_by(id=project_id).first()
        if project is None:
            return True
        return project.state == "deleting"
    finally:
        check_s.close()


def _wait_troshkad_job(host, job_id, timeout, what):
    """Poll a troshkad job and raise if it failed."""
    job = wait_for_job(host, job_id, timeout=timeout)
    if job.get("status") == "failed":
        error = job.get("result", {}).get("error", "unknown")
        raise TroshkadError(f"{what} failed: {error}")
    return job


def _troshkad_network_entries(networks: list[dict]) -> list[dict]:
    """Serialize container/pod networks for troshkad create APIs."""
    entries: list[dict] = []
    for n in networks:
        entry: dict = {
            "bridge": n["bridge"],
            "ip": n.get("ip"),
            "mac": n.get("mac"),
            "cidr": n.get("cidr"),
            "gateway": n.get("gateway"),
        }
        if n.get("infra_transit"):
            entry["infra_transit"] = True
        if n.get("dns_nameserver"):
            entry["dns_nameserver"] = n["dns_nameserver"]
        entries.append(entry)
    return entries


def _pod_init_containers_for_create(ctr: dict) -> list:
    """Init containers for /pods/create; drop content builders when pre-built."""
    init_containers = ctr.get("init_containers", [])
    if ctr.get("build_content") is False:
        # Content is pre-built (pattern/snapshot), so skip the content inits
        # (git-cloner, antora-builder) — but KEEP the nginx-config init, which
        # (re)writes the pid-specific ui-config.yml / nginx.conf for THIS deploy.
        # Without it the captured showroom serves the SOURCE project's app-proxy
        # URLs (e.g. the console tab points at the old project's route -> 503).
        return [ic for ic in init_containers if ic.get("name") == "nginx-config"]
    return init_containers


def _pod_create_params(_host, project_id, ctr, topology, vni_map, pool=None):
    """Build troshkad /pods/create params for a container pod node."""
    pod_name = ctr["name"]
    networks = _find_container_networks(ctr["node_id"], topology, vni_map, project_id)
    volumes = _find_container_volumes(ctr["node_id"], topology, project_id, pool)
    vol_by_disk = {v["node_id"]: v for v in volumes}

    def _resolve_mounts(sub_mounts):
        result = []
        for m in sub_mounts:
            vol = vol_by_disk.get(m.get("diskNodeId", ""))
            if vol:
                result.append(f"{vol['mount_dir']}:{m.get('mountPath', '/data')}")
        return result

    init_containers = _pod_init_containers_for_create(ctr)

    return {
        "project_id": project_id,
        "pod_name": pod_name,
        "networks": _troshkad_network_entries(networks),
        "init_containers": [
            {
                "name": ic["name"],
                "image": ic.get("image", ""),
                "env": {
                    ev["key"]: ev["value"]
                    for ev in ic.get("envVars", [])
                    if ev.get("key")
                },
                "mounts": _resolve_mounts(ic.get("mounts", [])),
                "command": ic.get("command"),
            }
            for ic in init_containers
        ],
        "containers": [
            {
                "name": pc["name"],
                "image": pc.get("image", ""),
                "cpus": pc.get("cpus", 1),
                "memory": pc.get("memory", 512),
                "env": {
                    ev["key"]: ev["value"]
                    for ev in pc.get("envVars", [])
                    if ev.get("key")
                },
                "mounts": _resolve_mounts(pc.get("mounts", [])),
                "command": pc.get("command"),
            }
            for pc in ctr.get("pod_containers", [])
        ],
        "volumes": [
            {
                "disk_path": v["disk_path"],
                "mount_dir": v["mount_dir"],
                "mount_path": v["mount_path"],
            }
            for v in volumes
        ],
        "restart_policy": ctr.get("restart_policy", "always"),
        "privileged": ctr.get("privileged", False),
    }


def _create_container(host, project_id, ctr, topology, vni_map, pool=None):
    """Create a container via troshkad (does not start it)."""
    container_name = f"troshka-{project_id[:8]}-{ctr['node_id'][:8]}"
    networks = _find_container_networks(ctr["node_id"], topology, vni_map, project_id)
    volumes = _find_container_volumes(ctr["node_id"], topology, project_id, pool)

    create_params = {
        "container_name": container_name,
        "image": ctr["image"],
        "cpus": ctr["cpus"],
        "memory_mb": ctr["memory_mb"],
        "env_vars": ctr["env_vars"],
        "ports": ctr["ports"],
        "networks": _troshkad_network_entries(networks),
        "volumes": [
            {
                "disk_path": v["disk_path"],
                "mount_dir": v["mount_dir"],
                "mount_path": v["mount_path"],
            }
            for v in volumes
        ],
        "command": ctr.get("command"),
        "restart_policy": ctr.get("restart_policy", "always"),
        "privileged": ctr.get("privileged", False),
    }
    job_id = start_job(host, "/containers/create", create_params)
    _wait_troshkad_job(host, job_id, 120, "Container create")
    return container_name


def _start_container(host, container_name):
    """Start a previously created container."""
    job_id = start_job(host, "/containers/start", {"container_name": container_name})
    _wait_troshkad_job(host, job_id, 30, "Container start")


def _create_pod(host, project_id, ctr, topology, vni_map, pool=None):
    """Create a pod via troshkad (does not start it)."""
    create_params = _pod_create_params(host, project_id, ctr, topology, vni_map, pool)
    job_id = start_job(host, "/pods/create", create_params)
    _wait_troshkad_job(host, job_id, 120, "Pod create")
    return f"troshka-{project_id[:8]}-{ctr['name']}"


def _start_pod(host, full_pod_name, timeout=120):
    """Start a previously created pod (runs init containers first)."""
    job_id = start_job(host, "/pods/start", {"pod_name": full_pod_name})
    _wait_troshkad_job(host, job_id, timeout, "Pod start")


def _create_and_start_container(host, project_id, ctr, topology, vni_map, pool=None):
    """Create and start a container via troshkad."""
    container_name = _create_container(host, project_id, ctr, topology, vni_map, pool)
    _start_container(host, container_name)


def _create_and_start_pod(host, project_id, ctr, topology, vni_map, pool=None):
    """Create and start a pod via troshkad."""
    full_pod_name = _create_pod(host, project_id, ctr, topology, vni_map, pool)
    _start_pod(host, full_pod_name)


# --- Ops pod (bastionless / multi-cluster OCP install) ---------------------


def _ocp_clusters(topology) -> list:
    """OCP cluster list from a topology (empty when not an OCP project)."""
    return (topology or {}).get("clusters") or []


def _resolve_ops_pod_ocp_version(install_clusters: list, topology: dict) -> str:
    """Pick the OCP version for the ops-pod installer (empty string is not valid)."""
    for source in (install_clusters, _ocp_clusters(topology)):
        for cluster in source:
            ver = str(cluster.get("ocpVersion") or "").strip()
            if ver:
                return ver
    return "4.20"


def _resolve_ops_pod_distribution(install_clusters: list, topology: dict) -> str:
    """Pick distribution (ocp | okd-scos) for installer downloads."""
    from app.services.ocp.client_mirror import normalize_distribution

    for source in (install_clusters, _ocp_clusters(topology)):
        for cluster in source:
            dist = str(cluster.get("ocpDistribution") or "").strip()
            if dist:
                return normalize_distribution(dist)
    return normalize_distribution(None)


def _topology_distribution(topology: dict | None) -> str:
    """Distribution from topology clusters (default ocp)."""
    return _resolve_ops_pod_distribution([], topology or {})


def _resolve_ops_pod_pull_secret(s, project, topology=None) -> str:
    """Decrypt the project owner's pull secret for ops-pod install-config.

    OKD/SCOS accepts an empty JSON object when no Red Hat pull secret is set.
    """
    from app.core.encryption import decrypt
    from app.models.user import User
    from app.services.ocp.client_mirror import default_pull_secret_for_distribution

    owner = s.query(User).filter_by(id=project.owner_id).first()
    if owner and owner.ocp_pull_secret:
        return decrypt(owner.ocp_pull_secret)
    return default_pull_secret_for_distribution(_topology_distribution(topology))


def _resolve_ops_pod_pull_through_registry(s, project, topology=None) -> dict | None:
    """Pull-through mirror config for ops-pod install-config + registries.conf."""
    if s is None:
        return None
    from app.api.projects import _build_pull_through_config
    from app.models.user import User

    owner = s.query(User).filter_by(id=project.owner_id).first()
    if not (owner and owner.pull_through_registry and owner.pull_through_registry_url):
        return None

    if topology is not None:
        from app.services.ocp.agent_template import _cluster_use_pull_through_registry

        clusters = _ocp_clusters(topology)
        install_clusters = [c for c in clusters if _cluster_install_on_deploy(c)]
        if install_clusters and not any(
            _cluster_use_pull_through_registry(c) for c in install_clusters
        ):
            return None

    return _build_pull_through_config(owner.pull_through_registry_url)


def _ensure_ocp_generated_configs(s, project, topology) -> None:
    """Refresh per-cluster install/agent configs before ops-pod deploy.

    Canvas auto-save drops deploy-only ``_generated*`` fields from ``topology``;
    the ops pod bind-mounts those at create time and the install script copies
    them from ``.src/`` before ``openshift-install agent create image``.
    """
    from app.services.ocp.agent_template import _customize_one_cluster
    from app.services.template_loader import normalize_cluster_member_fields

    clusters = _ocp_clusters(topology)
    if not clusters:
        return
    normalize_cluster_member_fields(topology)
    ptr = _resolve_ops_pod_pull_through_registry(s, project, topology)
    config = {
        "resolved": {"pull_through_registry": ptr} if ptr else {},
        "pull_secret_json": _resolve_ops_pod_pull_secret(s, project, topology),
        "ssh_pub_key": "",
    }
    for i, cluster in enumerate(clusters):
        if not _cluster_install_on_deploy(cluster):
            continue
        _customize_one_cluster(topology, cluster, config, include_extras=(i == 0))


def _validate_ops_pod_config_files(install_clusters: list, files: dict) -> None:
    """Fail fast when the ops pod would start without install configs mounted."""
    if not install_clusters:
        return
    missing = []
    for cluster in install_clusters:
        key = str(cluster.get("id") or cluster.get("name") or "cluster")
        path = f"/workdir/{key}/.src/install-config.yaml"
        if path not in files:
            missing.append(key)
    if missing:
        raise RuntimeError(
            "OpenShift install configs missing for ops pod "
            f"(clusters: {', '.join(missing)}). "
            "Save the canvas and redeploy, or check cluster VIPs/network wiring."
        )


def _cluster_has_deferred_workers(cluster: dict) -> bool:
    """True when SNO install is followed by post-install worker join."""
    return cluster.get("type") == "sno" and int(cluster.get("workers") or 0) > 0


def _ops_pod_cluster_complete(project_id: str, cluster: dict) -> bool:
    """True when a cluster's ops-pod log shows a successful finish."""
    from app.core.redis import get_progress
    from app.services.ocp.ops_pod_install import _cluster_key as _ops_cluster_key

    key = _ops_cluster_key(cluster)
    cached = get_progress(_ops_pod_log_cache_key(project_id)) or {}
    log = cached.get(key) or ""
    if _cluster_has_deferred_workers(cluster):
        return any(
            marker in log
            for marker in (
                f"[{key}] deferred workers converged",
                f"[{key}] deferred workers already joined",
            )
        )
    return f"[{key}] install complete" in log


def _expand_ops_pod_clusters_for_reconfigure(
    topology: dict,
    _deployed: dict,
    clusters: list[dict],
    project_id: str,
) -> list[dict]:
    """Retain in-flight recert/install clusters when reconfigure adds a new one.

    Reconfigure passes only the newly-added cluster(s) to ``_deploy_ops_pod``, which
    destroys and recreates the ops pod. Without merging in clusters whose install
    or recert is still running, the in-flight work is silently dropped.
    """
    by_id = {c.get("id"): c for c in clusters if c.get("id")}
    for cluster in _ocp_clusters(topology):
        cid = cluster.get("id")
        if not cid or cid in by_id:
            continue
        if not _cluster_install_on_deploy(cluster):
            continue
        if _ops_pod_cluster_complete(project_id, cluster):
            continue
        by_id[cid] = cluster
    return list(by_id.values())


def _cluster_install_on_deploy(cluster: dict) -> bool:
    """True unless the cluster explicitly opts out of the OpenShift install."""
    return cluster.get("installOnDeploy", True) is not False


def _clusters_for_ocp_install(clusters: list) -> list:
    """Clusters that should run openshift-install on deploy."""
    return [c for c in clusters if _cluster_install_on_deploy(c)]


def _ops_pod_api_url() -> str:
    """Public Troshka API URL the ops pod calls back to (from `app.external_url`)."""
    try:
        from app.core.config import config as app_config

        app_cfg = getattr(app_config, "app", None)
        return str(getattr(app_cfg, "external_url", "") or "") if app_cfg else ""
    except Exception:
        return ""


def _ops_pod_image_hint(msg: str) -> str:
    """Append an actionable hint when an ops-pod failure looks like the EE image
    could not be pulled (unauthorized / missing manifest). The default image is a
    placeholder; deployers must point ``ocp.ops_pod_image`` at a reachable EE."""
    low = msg.lower()
    if "unauthorized" in low or "manifest unknown" in low or "troshka-ops-pod" in low:
        try:
            from app.services.ocp.ops_pod_scaffold import OPS_POD_IMAGE

            image = OPS_POD_IMAGE
        except Exception:
            image = "the configured ops-pod image"
        return (
            f"{msg}\n\nThe ops-pod image ({image}) could not be pulled. Set "
            "`ocp.ops_pod_image` to a reachable execution-environment image "
            "(and configure registry credentials if it is private)."
        )
    return msg


def _should_use_ops_pod(topology) -> bool:
    """True when the deploy should create the ops pod instead of the bastion.

    Plan 4b: this is now a per-PROJECT choice. An OCP project (one with
    ``clusters``) uses the ops pod iff its persisted ``ocpInstallVia`` resolves
    to "pod" (the config-backed default) — for single- AND multi-cluster
    projects alike, on ALL host types (troshkad + kubevirt). "bastion" projects
    and non-OCP projects (no ``clusters``) use the bastion path.
    """
    from app.services.template_loader import ocp_install_via

    clusters = _ocp_clusters(topology)
    if not clusters:
        return False
    return ocp_install_via(topology) == "pod"


def _is_manual_install(topology: dict) -> bool:
    """Hand-run install (``install_via=manual``): never attach an OCP monitor."""
    from app.services.template_loader import is_manual_install

    return is_manual_install(topology)


def _ops_pod_workdir_lines(clusters, workdir) -> list[str]:
    """Bash ``mkdir -p`` lines ensuring the per-cluster workdirs exist.

    Plan 4b, Task 8: the per-cluster install-config/agent-config and the pull
    secret are now delivered as troshkad-mounted read-only files (see
    :func:`app.services.ocp.ops_pod_scaffold.ops_pod_config_files`) — NOT
    base64-echoed into the command — so no secret appears in the pod's ``bash
    -c`` argv / ``podman inspect``. podman auto-creates a bind-mount's parent
    dirs, but we still ``mkdir -p`` each cluster dir so install logs / auth
    output have a writable home even when a cluster has no generated config.
    """
    lines = [f"mkdir -p {workdir}"]
    for cluster in clusters:
        key = str(cluster.get("id") or cluster.get("name") or "cluster")
        lines.append(f"mkdir -p {workdir}/{key}")
    return lines


def _cluster_uses_recert(topology: dict, cluster: dict) -> bool:
    """True when this cluster's disks already have OCP installed (pattern capture).

    Canvas-added clusters have fresh qcow2 disks — they need a full agent-based
    install even when the project also contains pattern-backed clusters. A
    pattern-captured cluster is a recert (its disks boot a pre-installed cluster),
    detected by either a persisted ``ocpKubeconfig`` on a member OR a
    pattern-sourced boot disk — capture does not reliably persist ocpKubeconfig,
    so the disk source is the authoritative signal.
    """
    from app.services.ocp.agent_template import _cluster_members_for

    for member in _cluster_members_for(topology, cluster):
        if member.get("data", {}).get("ocpKubeconfig"):
            return True
        member_id = member.get("id", "")
        for disk in _find_vm_disks(member_id, topology):
            if disk.get("source") == "pattern" and disk.get("patternId"):
                return True
    return False


def _partition_ops_pod_clusters(
    topology: dict, clusters: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Split clusters into (recert, fresh-install) lists for the ops-pod runner."""
    recert: list[dict] = []
    install: list[dict] = []
    for cluster in clusters:
        if _cluster_uses_recert(topology, cluster):
            recert.append(cluster)
        else:
            install.append(cluster)
    return recert, install


def _build_ops_pod_runner_script(
    topology: dict,
    clusters: list[dict],
    ocp_version: str,
    workdir: str,
    net_ip_assignments=None,
    serving_ip=None,
    pull_through_registry: dict | None = None,
    distribution: str | None = None,
    early_disk_eject: bool = True,
) -> str:
    """Ops-pod bash script: per-cluster recert and/or fresh agent install blocks."""
    from app.services.ocp.join_deferred_workers import deferred_workers_for_cluster
    from app.services.ocp.ops_pod_install import (
        _BASE_ISO_PORT,
        _cluster_install_block,
        _cluster_mount_manifests,
        _ensure_installers_cmd,
        _ensure_ptr_registries_cmd,
        _recert_cluster_block,
        _self_assign_net_ips,
        bmc_for_cluster,
    )
    from app.services.ocp.ops_pod_install import (
        _cluster_key as _ops_cluster_key,
    )

    recert_clusters, install_clusters = _partition_ops_pod_clusters(topology, clusters)
    if not recert_clusters and not install_clusters:
        return "#!/bin/bash\necho 'No clusters to install'\nexit 1\n"

    dist = distribution or _resolve_ops_pod_distribution(clusters, topology)
    parts: list[str] = [
        "#!/bin/bash\n",
        "# Per-cluster OCP ops-pod runner (recert and/or agent install).\n",
        "set -u\n",
        "set -o pipefail\n",
        f"OCP_VERSION={ocp_version}\n",
        "\n",
        _self_assign_net_ips(net_ip_assignments),
        _ensure_installers_cmd(ocp_version, dist),
        _ensure_ptr_registries_cmd(pull_through_registry),
        "\n",
        "pids=()\n",
    ]
    for index, cluster in enumerate(install_clusters):
        key = _ops_cluster_key(cluster)
        bmc_ips, bmc_password = bmc_for_cluster(topology, cluster)
        parts.append(
            _cluster_install_block(
                key,
                bmc_ips,
                bmc_password,
                _BASE_ISO_PORT + index,
                workdir,
                serving_ip=serving_ip,
                deferred_workers=deferred_workers_for_cluster(topology, cluster),
                early_disk_eject=early_disk_eject,
                extra_manifests=_cluster_mount_manifests(
                    topology, cluster, workdir, len(clusters) == 1
                ),
            )
        )
    if recert_clusters:
        modes = _ops_pod_recert_mode_by_cluster(topology, recert_clusters)
        for cluster in recert_clusters:
            key = _ops_cluster_key(cluster)
            parts.append(
                _recert_cluster_block(key, workdir, modes.get(key, "multinode"))
            )
    from app.services.ocp.ops_pod_install import _ops_pod_join_and_hold_cmd

    parts.append(_ops_pod_join_and_hold_cmd())
    return "".join(parts)


def _ops_pod_command(
    clusters,
    topology,
    ocp_version,
    workdir,
    net_ip_assignments=None,
    serving_ip=None,
    pull_through_registry=None,
    early_disk_eject: bool = True,
):
    """Full ``bash -c`` argv: ensure workdirs exist, then run the installer.

    The install-runner script (Task 5) reads each cluster's config from
    ``<workdir>/<clusterId>/`` (delivered via mounted files) and installs every
    cluster in parallel, exiting non-zero if any cluster fails. NO secret is
    embedded in this argv. ``net_ip_assignments``/``serving_ip`` are the KubeVirt
    ops pod's self-assigned lab-net IPs (None on troshkad, whose ops pod already
    has bridge IPs).
    """
    script = _build_ops_pod_runner_script(
        topology,
        clusters,
        ocp_version,
        workdir,
        net_ip_assignments=net_ip_assignments,
        serving_ip=serving_ip,
        pull_through_registry=pull_through_registry,
        distribution=_resolve_ops_pod_distribution(clusters, topology),
        early_disk_eject=early_disk_eject,
    )
    preamble = "\n".join(_ops_pod_workdir_lines(clusters, workdir))
    return ["bash", "-c", preamble + "\n" + script]


def _ops_pod_recert_mode_by_cluster(topology, clusters) -> dict[str, str]:
    """Map each cluster key to its recert mode: ``sno`` (1 RHCOS member, offline
    recert tool) or ``multinode`` (guestfish PKI wipe + online recert)."""
    from app.services.ocp.agent_template import _cluster_members_for

    modes: dict[str, str] = {}
    for cluster in clusters:
        key = str(cluster.get("id") or cluster.get("name") or "cluster")
        rhcos = [
            m
            for m in _cluster_members_for(topology, cluster)
            if m.get("data", {}).get("os") == "rhcos"
        ]
        modes[key] = "sno" if len(rhcos) == 1 else "multinode"
    return modes


def _ops_pod_recert_kubeconfig_files(topology, clusters, workdir) -> dict[str, str]:
    """Admin-kubeconfig files to inject into the recert-mode ops pod, one per
    cluster at ``<workdir>/<key>/kubeconfig``.

    Sourced from a control-plane RHCOS member's ``ocpKubeconfig``: for SNO this
    is the FRESH kubeconfig the offline recert tool just produced (recert runs at
    the disk-create phase, before the ops pod); for multi-node it is the captured
    admin kubeconfig, still valid because guestfish wipes only kubelet PKI, not
    the apiserver/admin PKI.
    """
    from app.services.ocp.agent_template import _cluster_members_for

    files: dict[str, str] = {}
    for cluster in clusters:
        key = str(cluster.get("id") or cluster.get("name") or "cluster")
        for m in _cluster_members_for(topology, cluster):
            d = m.get("data", {})
            if d.get("os") == "rhcos" and d.get("ocpKubeconfig"):
                files[f"{workdir}/{key}/kubeconfig"] = str(d["ocpKubeconfig"])
                break
    return files


def _ops_pod_recert_kubeadmin_files(topology, clusters, workdir) -> dict[str, str]:
    """Kubeadmin-password files for the recert-mode ops pod, one per cluster at
    ``<workdir>/<key>/kubeadmin-password``.

    The recert block logs in as kubeadmin to mint a FRESH kubeconfig (the
    captured one's CA is stale after the apiserver regenerates its serving signer
    on recovery). Sourced from a control-plane RHCOS member's
    ``ocpKubeadminPassword`` (in the captured cluster's etcd, so still valid).
    """
    from app.services.ocp.agent_template import _cluster_members_for

    files: dict[str, str] = {}
    for cluster in clusters:
        key = str(cluster.get("id") or cluster.get("name") or "cluster")
        for m in _cluster_members_for(topology, cluster):
            d = m.get("data", {})
            if d.get("os") == "rhcos" and d.get("ocpKubeadminPassword"):
                files[f"{workdir}/{key}/kubeadmin-password"] = str(
                    d["ocpKubeadminPassword"]
                )
                break
    return files


def _ops_pod_create_params(
    s,
    project,
    clusters,
    topology,
    vni_map,
    api_url,
    api_key,
    ocp_version,
    pull_secret_json,
    fresh_install_log: bool = False,
):
    """Build the real troshkad ``/pods/create`` params for the ops pod.

    This produces the ACTUAL contract troshkad's ``_handle_pod_create``
    consumes: a ``privileged`` pod named ``ops`` on the infra-transit network
    (ops ``.4``), with one main container on :data:`OPS_POD_IMAGE` whose ``env``
    is a DICT (not ``envVars[]``) and whose ``command`` is a ``bash -c`` argv
    that ensures the per-cluster workdirs exist and then runs the install-runner
    script.

    Plan 4b, Task 8: the per-cluster install-config/agent-config and the pull
    secret are delivered via the troshkad ``files`` capability (written 0600 to
    a per-pod host dir and bind-mounted read-only at their workdir paths) — NOT
    base64-embedded in ``command`` — so no secret appears in the pod argv /
    ``podman inspect``. ``TROSHKA_API_KEY`` remains in ``env`` (acceptable per
    spec §7: env is not exposed in the argv and troshkad's env is not logged).
    """
    from app.services.deploy_topology import _gateway_connected_dns_nameserver
    from app.services.ocp.ops_pod_scaffold import (
        OPS_POD_IMAGE,
        OPS_POD_WORKDIR,
        ops_pod_config_files,
        troshkad_ops_pod_networks,
    )

    project_id = str(getattr(project, "id", ""))
    dns = _gateway_connected_dns_nameserver(topology)
    networks, serving_ip = troshkad_ops_pod_networks(
        topology=topology,
        project_id=project_id,
        vni_map=vni_map,
        dns_nameserver=dns,
    )
    ptr = _resolve_ops_pod_pull_through_registry(s, project, topology)
    command = _ops_pod_command(
        clusters,
        topology,
        ocp_version,
        OPS_POD_WORKDIR,
        serving_ip=serving_ip,
        pull_through_registry=ptr,
    )
    recert_clusters, install_clusters = _partition_ops_pod_clusters(topology, clusters)
    files = ops_pod_config_files(install_clusters, OPS_POD_WORKDIR, pull_secret_json)
    if recert_clusters:
        files.update(
            _ops_pod_recert_kubeconfig_files(topology, recert_clusters, OPS_POD_WORKDIR)
        )
        files.update(
            _ops_pod_recert_kubeadmin_files(topology, recert_clusters, OPS_POD_WORKDIR)
        )
    env = {
        "TROSHKA_API_URL": api_url,
        "TROSHKA_API_KEY": api_key,
        "TROSHKA_PROJECT_ID": project_id,
        "OCP_VERSION": ocp_version,
    }
    if fresh_install_log:
        env["TROSHKA_FRESH_INSTALL_LOG"] = "1"
    container = {
        "name": "ops",
        "image": OPS_POD_IMAGE,
        "cpus": 2,
        "memory": 2048,
        "env": env,
        "mounts": [],
        "command": command,
        "privileged": True,
    }
    return {
        "project_id": project_id,
        "pod_name": "ops",
        "networks": _troshkad_network_entries(networks),
        "init_containers": [],
        "containers": [container],
        "volumes": [],
        "files": files,
        "restart_policy": "always",
        "privileged": True,
    }


def _deploy_ops_pod(
    s,
    host,
    project_id,
    project,
    topology,
    vni_map,
    clusters=None,
    log_cache_keys_to_clear=None,
    fresh_install_log: bool = False,
):
    """Mint a scoped key and create+start the in-cluster OCP install ops pod.

    Bastionless / multi-cluster path: instead of a bastion VM, an in-cluster ops
    pod runs the agent-based install for every cluster. Only invoked when
    :func:`_should_use_ops_pod` is true. The actual install run inside the pod is
    a live-environment concern; here we mint the project-scoped API key and, per
    host type, create the pod: troshkad ``/pods/create`` (podman) or a native k8s
    Pod on a ``kubevirt-cluster`` host.

    ``clusters`` optionally limits the install to a subset (e.g. a newly-added
    cluster during reconfigure) instead of every cluster in the topology.
    """
    from app.services.ocp.ops_pod_auth import mint_ops_pod_key

    cluster_list: list = clusters if clusters is not None else _ocp_clusters(topology)
    if len(cluster_list) < len(_ocp_clusters(topology)):
        deployed = getattr(project, "deployed_topology", None) or {}
        cluster_list = _expand_ops_pod_clusters_for_reconfigure(
            topology, deployed, cluster_list, project_id
        )
    install_clusters = _clusters_for_ocp_install(cluster_list)
    if not install_clusters:
        logger.info(
            "Deploy %s: no clusters marked for OpenShift install, skipping ops pod",
            project_id[:8],
        )
        return
    _ensure_ocp_generated_configs(s, project, topology)
    pull_secret_json = _resolve_ops_pod_pull_secret(s, project, topology)
    api_key = mint_ops_pod_key(s, project)
    ocp_version = _resolve_ops_pod_ocp_version(install_clusters, topology)
    logger.info(
        "Deploy %s: creating ops pod for %d cluster(s)",
        project_id[:8],
        len(install_clusters),
    )
    if host.host_type == "kubevirt-cluster":
        _deploy_ops_pod_kubevirt(
            s,
            host,
            project_id,
            project,
            topology,
            install_clusters,
            api_key,
            ocp_version,
            log_cache_keys_to_clear=log_cache_keys_to_clear,
            fresh_install_log=fresh_install_log,
        )
    else:
        _deploy_ops_pod_troshkad(
            s,
            host,
            project_id,
            project,
            topology,
            vni_map,
            install_clusters,
            api_key,
            ocp_version,
            pull_secret_json,
            log_cache_keys_to_clear=log_cache_keys_to_clear,
            fresh_install_log=fresh_install_log,
        )


def _maybe_deploy_ops_pod(s, host, project_id, project, topology, vni_map) -> None:
    """Trigger the OCP ops-pod install when the project resolves to ``install_via: pod``.

    Called at the successful VM-up completion of EVERY deploy branch — single-host
    (troshkad), kubevirt-native, and multi-host — so a pod-default OCP project
    installs regardless of host type. Without this the ops pod is only reached on
    the single-host path (its sole historical call site), and a pod OCP project on
    a ``kubevirt-cluster`` host or a multi-host deploy would silently finish
    without ever installing OpenShift. No-op for bastion / non-OCP projects
    (``_should_use_ops_pod`` returns False).
    """
    if _should_use_ops_pod(topology):
        if host.host_type == "kubevirt-cluster":
            from app.services.native_origin_descendants import mark_support

            mark_support(s, project_id)
        _deploy_ops_pod(s, host, project_id, project, topology, vni_map)


def _deploy_ops_pod_troshkad(
    s,
    host,
    project_id,
    project,
    topology,
    vni_map,
    clusters,
    api_key,
    ocp_version,
    pull_secret_json,
    log_cache_keys_to_clear=None,
    fresh_install_log: bool = False,
):
    """troshkad (podman) ops-pod path: shape ``/pods/create`` params, create+start."""
    # Reconfigure may add a cluster to a project whose ops pod still exists from
    # the initial deploy. podman returns exit 125 on duplicate pod names — destroy
    # the stale pod first, then recreate with only the cluster(s) being installed.
    _cancel_ops_pod_install_troshkad(host, project_id)
    from app.services.ocp.ops_pod_install import _cluster_key as _ops_cluster_key

    keys_to_clear = log_cache_keys_to_clear
    if keys_to_clear is None:
        keys_to_clear = [_ops_cluster_key(c) for c in clusters]
    clear_ops_pod_log_cache_keys(project_id, keys_to_clear)
    params = _ops_pod_create_params(
        s,
        project,
        clusters,
        topology,
        vni_map,
        api_url=_ops_pod_api_url(),
        api_key=api_key,
        ocp_version=ocp_version,
        pull_secret_json=pull_secret_json,
        fresh_install_log=fresh_install_log,
    )
    # Validate only the fresh-install subset: recert (pattern-captured,
    # already-installed) clusters legitimately have no install-config.yaml — they
    # are restored from a delivered kubeconfig. Mirrors the KubeVirt path, which
    # partitions before validating.
    _, fresh_install_clusters = _partition_ops_pod_clusters(topology, clusters)
    _validate_ops_pod_config_files(fresh_install_clusters, params.get("files") or {})
    job_id = start_job(host, "/pods/create", params)
    try:
        _wait_troshkad_job(host, job_id, 300, "Ops pod create")
    except Exception as exc:
        raise RuntimeError(_ops_pod_image_hint(str(exc))) from exc
    _start_pod(host, f"troshka-{project_id[:8]}-ops", timeout=300)
    # Pod (bastionless) projects have no ocpMonitor VM node, so the bastion-path
    # `_has_ocp_monitor` gate never sets ocp_status. Mark the install in-progress
    # here so the existing OCP-status UI shows install-in-progress; the ops-pod
    # install monitor drives it to ready/error on completion/failure.
    _mark_ocp_install_started(s, project, clusters)
    _start_ops_pod_install_monitor(host, project_id, clusters)


def _kubevirt_ops_pod_net_ips(topology):
    """Static IPs for the KubeVirt ops pod's cluster+bmc interfaces.

    KubeVirt secondary NADs are OVN-L2 with no IPAM, so the ops pod gets no IP on
    them unless it self-assigns one. Interface order mirrors
    ``build_ops_pod_kubevirt_manifests`` (and ``ops_pod_network_nads``): cluster
    NAD(s) first (net1..), then the BMC NAD (netN). Returns
    ``(net_ip_assignments, serving_ip)`` where each assignment is
    ``(iface, "<ip>/<prefix>")`` and ``serving_ip`` is the ops pod's IP on the BMC
    network — the address the sushy BMC pod fetches the agent ISO from for the CDI
    CDROM import. It must be BMC-net-reachable: the KubeVirt BMC pod attaches only to
    the BMC NAD (+ default pod net), NOT the cluster net, so a cluster-net serving IP
    would be unroutable (the ISO import times out -> 502 -> empty CDROM). Uses the
    reserved ops address ``.6`` in each lab subnet, below the default DHCP range.
    """

    cluster_cidrs = []
    bmc_cidr = None
    for n in topology.get("nodes", []):
        if n.get("type") != "networkNode":
            continue
        d = n.get("data", {})
        if d.get("subtype") != "network":
            continue
        cidr = d.get("cidr")
        if not cidr:
            continue
        if d.get("networkType") == "bmc":
            bmc_cidr = cidr
        else:
            cluster_cidrs.append(cidr)

    from app.services.ocp.ops_pod_scaffold import _ops_lab_host_ip

    assignments: list[tuple[str, str]] = []
    idx = 1
    for cidr in cluster_cidrs:
        ip, prefix = _ops_lab_host_ip(cidr, topology)
        assignments.append((f"net{idx}", f"{ip}/{prefix}"))
        idx += 1
    # serving_ip must be BMC-net-reachable: the sushy BMC pod fetches the agent ISO
    # from it for the CDI CDROM import, and that pod is only on the BMC net.
    serving_ip = None
    if bmc_cidr:
        ip, prefix = _ops_lab_host_ip(bmc_cidr, topology)
        assignments.append((f"net{idx}", f"{ip}/{prefix}"))
        serving_ip = ip
    return assignments, serving_ip


def _kubevirt_override_agent_dns(topology, clusters):
    """Repoint each cluster's agent-config DNS at the KubeVirt dnsmasq pod.

    The agent-config is baked at project-creation time (provider unknown) with
    DNS = the gateway (.1), which is correct for troshkad (host dnsmasq at .1) but
    wrong for KubeVirt, where dnsmasq runs in a separate pod at ``<cidr>.2``
    (operator ``helpers/dnsmasq.py``). This runs at deploy time (KubeVirt known)
    and regenerates ``_generatedAgentConfig`` with that ``.2`` override; an
    explicit ``dnsServerIp`` on the network node still wins inside
    ``_build_agent_config``.
    """
    import ipaddress

    from app.services.ocp.agent_template import (
        _build_agent_config,
        _cidr_for_members,
        _cluster_members_for,
        install_member_nodes,
    )

    # Stamp effectiveDnsIp (.2) on the cluster networks so paths that pass no
    # dns_ip_override — notably the deferred-worker join — also resolve DNS via
    # the KubeVirt dnsmasq pod instead of falling back to the gateway (.1).
    _stamp_effective_dns_ips(topology, kubevirt=True)

    for cluster in clusters:
        members = _cluster_members_for(topology, cluster)
        install_members = install_member_nodes(cluster, members, topology)
        try:
            net = ipaddress.ip_network(
                _cidr_for_members(install_members, topology), strict=False
            )
        except ValueError:
            continue
        # Match the operator's dnsmasq placement: first three octets + ".2".
        dns_ip = ".".join(str(net.network_address).split(".")[:3] + ["2"])
        cluster["_generatedAgentConfig"] = _build_agent_config(
            cluster, install_members, topology, dns_ip_override=dns_ip
        )


def _kubevirt_ops_pod_dns(net_ip_assignments):
    """Lab dnsmasq IP for the KubeVirt ops pod's resolver (first cluster net .2).

    The ops pod resolves via the project's lab dnsmasq (which knows
    api.<cluster>.<domain> and forwards upstream) so `wait-for install-complete`
    can reach the installed cluster API. ``net_ip_assignments`` lists cluster
    NADs first (see :func:`_kubevirt_ops_pod_net_ips`), so the first entry's /24
    yields the cluster dnsmasq at ``.2``. Multi-cluster only resolves the first
    cluster's API here (each cluster has its own dnsmasq) — acceptable while
    multi-cluster KubeVirt bastionless is not yet e2e.
    """
    import ipaddress

    if not net_ip_assignments:
        return ""
    try:
        net = ipaddress.ip_network(net_ip_assignments[0][1], strict=False)
    except (ValueError, IndexError):
        return ""
    return ".".join(str(net.network_address).split(".")[:3] + ["2"])


def _effective_dns_ip_for_network(data: dict, kubevirt: bool) -> str | None:
    """Compute display DNS IP for a cluster network node, or None if unusable."""
    import ipaddress

    cidr = data.get("cidr")
    if not cidr:
        return None
    explicit = str(data.get("dnsServerIp") or "").strip()
    if explicit:
        return explicit
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    octet = "2" if kubevirt else "1"
    return ".".join(str(net.network_address).split(".")[:3] + [octet])


def _stamp_effective_dns_ips(topology, kubevirt):
    """Record each cluster network's effective DNS IP for the palette to display.

    Mirrors ``_resolve_agent_dns_ip``: an explicit ``dnsServerIp`` wins; otherwise
    KubeVirt uses the dnsmasq pod at ``<cidr>.2`` and troshkad the host dnsmasq at
    the gateway ``<cidr>.1``. Written to ``data.effectiveDnsIp`` on the cluster
    network node in the deployed topology (a read-only display value — never the
    user's override). The canvas surfaces it as the DNS field placeholder.
    """
    for node in topology.get("nodes", []) or []:
        if node.get("type") != "networkNode":
            continue
        data = node.get("data") or {}
        if data.get("subtype") != "network" or data.get("networkType") == "bmc":
            continue
        effective = _effective_dns_ip_for_network(data, kubevirt)
        if not effective:
            continue
        data["effectiveDnsIp"] = effective
        node["data"] = data


def _deploy_ops_pod_kubevirt(
    s,
    host,
    project_id,
    project,
    topology,
    clusters,
    api_key,
    ocp_version,
    log_cache_keys_to_clear=None,
    fresh_install_log: bool = False,
):
    """KubeVirt ops-pod path: build Pod+Secret manifests and create them via k8s.

    The pod is attached to BOTH the cluster NAD(s) and the BMC NAD so it can
    serve the agent ISO to the nested VMs and drive their sushy BMCs, mirroring
    the operator's sushy Deployment (``build_bmc_deployment``). The per-cluster
    configs + pull secret ride in a k8s Secret mounted at the install script's
    workdir paths. The live pod run + NAD reachability are **[LIVE-ENV]**.
    """
    # Reconfigure may add a cluster while the prior ops Pod is still running the
    # original install/recert script. create_ops_pod replaces on AlreadyExists, but
    # tearing down first avoids racing a terminating pod and guarantees the new
    # Secret+command are what actually run (mirrors the troshkad pre-destroy).
    _cancel_ops_pod_install_kubevirt(host, project_id)
    from app.services.ocp.ops_pod_scaffold import (
        OPS_POD_WORKDIR,
        build_ops_pod_kubevirt_manifests,
        kubevirt_cluster_api_host_aliases,
        ops_pod_config_files,
        ops_pod_network_nads,
    )
    from app.services.providers.kubevirt import create_ops_pod

    provider = _ops_pod_provider(s, host)
    # OVN-L2 NADs give the ops pod no IP on cluster/bmc; self-assign lab-net IPs
    # in the install script (and serve the ISO from the cluster IP, not the OVN
    # pod IP the node can't reach).
    net_ip_assignments, serving_ip = _kubevirt_ops_pod_net_ips(topology)
    # On KubeVirt the dnsmasq is a separate pod at <cidr>.2 (operator convention),
    # not the gateway (.1). Regenerate each cluster's agent-config so nodes resolve
    # DNS via the dnsmasq pod; an explicit dnsServerIp still wins (see
    # _resolve_agent_dns_ip). troshkad keeps .1 (host dnsmasq) and is untouched.
    _kubevirt_override_agent_dns(topology, clusters)
    ptr = _resolve_ops_pod_pull_through_registry(s, project, topology)
    # KubeVirt BMC eject/boot-override deletes the live VMI — never early-eject.
    command = _ops_pod_command(
        clusters,
        topology,
        ocp_version,
        OPS_POD_WORKDIR,
        net_ip_assignments=net_ip_assignments,
        serving_ip=serving_ip,
        pull_through_registry=ptr,
        early_disk_eject=False,
    )
    recert_clusters, install_clusters = _partition_ops_pod_clusters(topology, clusters)
    pull_secret_json = _resolve_ops_pod_pull_secret(s, project, topology)
    config_files = ops_pod_config_files(
        install_clusters, OPS_POD_WORKDIR, pull_secret_json
    )
    _validate_ops_pod_config_files(install_clusters, config_files)
    if recert_clusters:
        config_files.update(
            _ops_pod_recert_kubeconfig_files(topology, recert_clusters, OPS_POD_WORKDIR)
        )
        config_files.update(
            _ops_pod_recert_kubeadmin_files(topology, recert_clusters, OPS_POD_WORKDIR)
        )
    cluster_nads, bmc_nad = ops_pod_network_nads(topology)
    kv_env = {
        "TROSHKA_API_URL": _ops_pod_api_url(),
        "TROSHKA_API_KEY": api_key,
        "TROSHKA_PROJECT_ID": project_id,
        "OCP_VERSION": ocp_version,
    }
    if fresh_install_log:
        kv_env["TROSHKA_FRESH_INSTALL_LOG"] = "1"
    from app.services.project_ceph import topology_has_ceph

    pod, secret = build_ops_pod_kubevirt_manifests(
        namespace=_kubevirt_project_ns(provider, project_id),
        project_id=project_id,
        command=command,
        env=kv_env,
        config_files=config_files,
        cluster_nads=cluster_nads,
        bmc_nad=bmc_nad,
        dns_nameserver=_kubevirt_ops_pod_dns(net_ip_assignments),
        host_aliases=kubevirt_cluster_api_host_aliases(topology),
        mount_project_ceph_secret=topology_has_ceph(topology),
    )
    from app.services.ocp.ops_pod_install import _cluster_key as _ops_cluster_key

    keys_to_clear = log_cache_keys_to_clear
    if keys_to_clear is None:
        keys_to_clear = [_ops_cluster_key(c) for c in clusters]
    clear_ops_pod_log_cache_keys(project_id, keys_to_clear)
    create_ops_pod(provider, project_id, pod, secret)
    _mark_ocp_install_started(s, project, clusters)
    _start_ops_pod_install_monitor(host, project_id, clusters)


def _ops_pod_provider(s, host):
    """Resolve the provider row for a host (used by the KubeVirt ops-pod path)."""
    from app.models.provider import Provider

    provider = s.get(Provider, host.provider_id)
    if not provider:
        raise RuntimeError(f"Provider {host.provider_id} not found for ops pod")
    return provider


def _kubevirt_project_ns(provider, project_id: str) -> str:
    from app.services.providers.kubevirt import _project_ns

    return _project_ns(provider, project_id)


def _stamp_recert_keys_on_topology(target: dict, keys: set[str], now: int) -> bool:
    """Stamp install-started fields on matching clusters in one topology dict."""
    changed = False
    for cluster in target.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key not in keys or cluster.get("ocpInstallStartedAt") is not None:
            continue
        cluster["ocpInstallStartedAt"] = now
        cluster["ocpInstallStatus"] = "monitoring"
        cluster.pop("ocpInstallElapsed", None)
        changed = True
    return changed


def _stamp_recert_install_started(project, clusters: list) -> bool:
    """Stamp ``ocpInstallStartedAt`` on recert clusters at ops-pod start.

    The Status & Log panel shows RE-CERTING once the ops pod writes ``(recert)``.
    Timing from ``deploy_started_at`` includes VM boot / offline prep and makes
    the badge look like a multi-hour recert. Reset the per-cluster timer base
    here so the live (and frozen) elapsed matches the recert phase. Fresh-install
    clusters are left alone so their timer still covers boot. Does not overwrite
    an existing stamp (restart already set one in ``_prepare_ocp_install_restart``).
    """
    from sqlalchemy.orm.attributes import flag_modified

    topo = project.deployed_topology or project.topology or {}
    recert, _ = _partition_ops_pod_clusters(topo, clusters)
    if not recert:
        return False
    keys = {str(c.get("id") or c.get("name") or "") for c in recert}
    now = int(_time.time())
    changed = False
    for target_attr in ("deployed_topology", "topology"):
        target = getattr(project, target_attr, None)
        if not isinstance(target, dict):
            continue
        if _stamp_recert_keys_on_topology(target, keys, now):
            flag_modified(project, target_attr)
            changed = True
    return changed


def _stamp_cluster_monitoring_fields(cluster: dict, now: int) -> bool:
    """Force one cluster onto the in-progress install stamps."""
    changed = False
    if cluster.get("ocpInstallStatus") != "monitoring":
        cluster["ocpInstallStatus"] = "monitoring"
        changed = True
    if cluster.get("ocpInstallStartedAt") is None:
        cluster["ocpInstallStartedAt"] = now
        changed = True
    if "ocpInstallElapsed" in cluster:
        cluster.pop("ocpInstallElapsed", None)
        changed = True
    return changed


def _stamp_fresh_install_on_topology(topo: dict, keys: set[str], now: int) -> bool:
    changed = False
    for cluster in topo.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key in keys and _stamp_cluster_monitoring_fields(cluster, now):
            changed = True
    return changed


def _stamp_fresh_install_clusters_monitoring(project, clusters: list) -> bool:
    """Force install-path clusters to ``monitoring`` when the ops pod starts.

    Rebuild clears error→monitoring, but a leftover canvas autosave (or a prior
    manual error stamp) can put ``ocpInstallStatus=error`` back on topology.
    Project ``ocp_status=monitoring`` alone is not enough: resume treats
    all-cluster-error as terminal and flips the project back to error, and the
    Status & Log modal keys ERROR off the per-cluster stamp.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.services.ocp.ops_pod_install import (
        _cluster_key as _ops_cluster_key,
    )

    _, install_clusters = _partition_ops_pod_clusters(
        project.deployed_topology or project.topology or {},
        clusters,
    )
    keys = {_ops_cluster_key(c) for c in install_clusters}
    if not keys:
        return False
    now = int(_time.time())
    changed = False
    for attr in ("topology", "deployed_topology"):
        topo = getattr(project, attr, None)
        if not isinstance(topo, dict):
            continue
        if _stamp_fresh_install_on_topology(topo, keys, now):
            changed = True
            try:
                flag_modified(project, attr)
            except Exception:
                pass  # plain dict-backed test doubles / non-SA objects
    return changed


def _mark_ocp_install_started(s, project, clusters: list | None = None) -> None:
    """Set the initial in-progress OCP status for a pod (bastionless) install.

    Mirrors the bastion path's initial state (see ``_deploy_complete_and_notify``
    / kubevirt deploy) so the SAME OCP-status UI works for pod installs.
    When ``clusters`` is provided, clears leftover per-cluster error/ready on
    fresh-install clusters and stamps ``ocpInstallStartedAt`` on recert
    clusters so the RE-CERTING timer starts at ops-pod start.
    """
    project.ocp_status = "monitoring"
    project.ocp_status_detail = None
    project.ocp_install_elapsed = None
    project.ocp_monitor_started_at = datetime.datetime.now(datetime.UTC)
    if clusters:
        _stamp_fresh_install_clusters_monitoring(project, clusters)
        _stamp_recert_install_started(project, clusters)
    s.commit()


def resolve_ocp_install_started_at(
    *,
    cluster_install_started_at: int | None,
    cluster_log: str,
    ocp_monitor_started_at: datetime.datetime | None,
    deploy_started_at: float | None,
) -> int | None:
    """Epoch seconds for the Status & Log elapsed timer.

    Prefer the per-cluster stamp (recert ops-pod start / install restart). For
    in-flight recerts that predate the stamp, fall back to
    ``ocp_monitor_started_at`` so RE-CERTING resets instead of counting from
    project deploy. Fresh installs keep ``deploy_started_at``.
    """
    import re

    if cluster_install_started_at is not None:
        return int(cluster_install_started_at)
    if re.search(_RECERT_MARKER_RE, cluster_log or "", re.IGNORECASE):
        if ocp_monitor_started_at is not None:
            return int(ocp_monitor_started_at.timestamp())
    if deploy_started_at is not None:
        return int(deploy_started_at)
    return None


def _cluster_install_start_epochs(topo: dict, cluster_keys: set[str]) -> list[float]:
    """Collect ocpInstallStartedAt epochs for the given cluster keys."""
    starts: list[float] = []
    for cluster in topo.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key not in cluster_keys:
            continue
        raw = cluster.get("ocpInstallStartedAt")
        if isinstance(raw, (int, float)):
            starts.append(float(raw))
    return starts


def _ops_pod_elapsed_base(
    project_id: str, clusters: list, monitor_start: float
) -> float:
    """Wall-clock baseline for ops-pod frozen elapsed (matches the UI timer).

    Recert / restarted clusters use ``ocpInstallStartedAt`` (or monitor start).
    Fresh installs keep ``deploy_started_at`` so the timer covers VM boot.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project
    from app.services.ocp.ops_pod_install import _cluster_key as _ops_cluster_key

    db = SessionLocal()
    try:
        p = db.query(Project).filter_by(id=project_id).first()
        if not p:
            return monitor_start
        topo = p.deployed_topology or p.topology or {}
        cluster_keys = {_ops_cluster_key(c) for c in clusters}
        starts = _cluster_install_start_epochs(topo, cluster_keys)
        if starts:
            return min(starts)
        recert, install = _partition_ops_pod_clusters(topo, clusters)
        if recert and not install:
            if p.ocp_monitor_started_at is not None:
                return p.ocp_monitor_started_at.timestamp()
            return monitor_start
        return _project_deploy_start_epoch(project_id) or monitor_start
    except Exception:
        return _project_deploy_start_epoch(project_id) or monitor_start
    finally:
        db.close()


def _detached_host_copy(host_id: str):
    """Return a session-detached Host with all columns eager-loaded.

    Background monitor threads must never touch the deploy's Session — sharing
    the ORM object raises SQLAlchemy "This session is provisioning a new
    connection; concurrent operations are not permitted" when the monitor reads
    the host while the deploy still holds the session. Loading every mapped
    column and expunging yields a plain object safe to use off-thread (the
    troshkad/kubevirt helpers only read columns, no relationships).
    """
    from sqlalchemy import inspect as sa_inspect

    from app.core.database import SessionLocal
    from app.models.host import Host

    s = SessionLocal()
    try:
        host = s.query(Host).filter_by(id=host_id).first()
        if host is not None:
            for col in sa_inspect(host).mapper.column_attrs:
                getattr(host, col.key)  # force-load before detaching
            s.expunge(host)
        return host
    finally:
        s.close()


# Heartbeat lock so only ONE install monitor runs per project across all worker
# processes (5 in dev). The monitor is a daemon thread; a worker restart kills it
# mid-install and strands ocp_status at "monitoring". resume_ops_pod_monitors()
# re-attaches on worker startup — the lock (refreshed each poll, deleted on exit,
# TTL-expiring if the worker dies) makes that safe: only the first worker to
# acquire runs the monitor; a live monitor's refreshes keep others out.
_OPS_MONITOR_TTL = 120


def _ops_monitor_lock_key(project_id: str) -> str:
    return f"ops-monitor:{project_id}"


def _acquire_ops_monitor_lock(project_id: str) -> bool:
    """True if this caller may run the monitor. Redis SET NX; if Redis is
    unavailable (in-memory, not shared), allow (single-process fallback)."""
    from app.core.redis import get_redis, is_redis_available

    if not is_redis_available():
        return True
    try:
        return bool(
            get_redis().set(
                _ops_monitor_lock_key(project_id), "1", nx=True, ex=_OPS_MONITOR_TTL
            )
        )
    except Exception:
        return True


def _refresh_ops_monitor_lock(project_id: str) -> None:
    from app.core.redis import get_redis, is_redis_available

    if not is_redis_available():
        return
    try:
        get_redis().set(_ops_monitor_lock_key(project_id), "1", ex=_OPS_MONITOR_TTL)
    except Exception:
        pass


def _release_ops_monitor_lock(project_id: str) -> None:
    from app.core.redis import get_redis, is_redis_available

    if not is_redis_available():
        return
    try:
        get_redis().delete(_ops_monitor_lock_key(project_id))
    except Exception:
        pass


def _ops_monitor_exit_key(project_id: str) -> str:
    return f"ops-monitor-exit:{project_id}"


def _request_ops_monitor_exit(project_id: str) -> None:
    """Ask a running ops-pod install monitor to stop without failing clusters."""
    set_progress(_ops_monitor_exit_key(project_id), {"v": 1}, ttl=600)


def _ops_monitor_exit_requested(project_id: str) -> bool:
    return bool(get_progress(_ops_monitor_exit_key(project_id)))


def _clear_ops_monitor_exit_request(project_id: str) -> None:
    delete_progress(_ops_monitor_exit_key(project_id))


def _wait_ops_monitor_idle(project_id: str, timeout: int = 90) -> None:
    """Wait for the per-project ops-pod monitor to release its lock."""
    from app.core.redis import get_redis, is_redis_available

    _request_ops_monitor_exit(project_id)
    if not is_redis_available():
        _time.sleep(2)
        _clear_ops_monitor_exit_request(project_id)
        return
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        try:
            if not get_redis().exists(_ops_monitor_lock_key(project_id)):
                _clear_ops_monitor_exit_request(project_id)
                return
        except Exception:
            _clear_ops_monitor_exit_request(project_id)
            return
        _time.sleep(1)


def _start_ops_pod_install_monitor(host, project_id: str, clusters: list) -> None:
    """Start the ops-pod install-progress monitor as its own RQ job.

    Must NOT be a daemon thread: on forking (Linux) RQ workers the deploy job
    runs in a child process that exits when the job returns, so a thread spawned
    here dies immediately — the install then completes but is never harvested and
    the project is stranded at ocp_status='monitoring'. An enqueued job runs in
    its own worker and survives the whole install (~tens of minutes; job_timeout
    is generous). The in-cluster ops pod runs the agent-based install for every
    cluster in parallel; the monitor tails each cluster's ``install.log``, streams
    progress, harvests creds + finalizes on success, and reports ``failed`` if the
    pod dies. One monitor per project across workers via _OPS_MONITOR_TTL (the
    lock is acquired here to dedup enqueues and refreshed by the loop). The poll
    loop itself is **[LIVE-ENV]**.
    """
    from app.core.redis import enqueue_job

    if not _acquire_ops_monitor_lock(project_id):
        # Expected/common path now that the periodic scan re-attaches every ~30s;
        # keep it at debug so a live monitor doesn't spam the log.
        logger.debug(
            "Ops pod monitor %s: already running elsewhere, not starting",
            project_id[:8],
        )
        return
    from app.core.database import SessionLocal as OriginSession
    from app.services.native_origin_descendants import prepare as prepare_descendant

    with OriginSession() as db:
        handoff = prepare_descendant(
            db, project_id, "monitor", {"host_id": str(host.id), "clusters": clusters}
        )
    enqueue_job(
        _ops_pod_install_monitor_job,
        project_id,
        host.id,
        clusters,
        origin_handoff_id=handoff,
        job_timeout=14400,
    )


def _ops_pod_install_monitor_job(
    project_id: str, host_id: str, clusters: list, origin_handoff_id=None
) -> None:
    from app.services.native_origin_descendants import invoke

    return invoke(
        origin_handoff_id,
        project_id,
        "monitor",
        {"host_id": str(host_id), "clusters": clusters},
        lambda: _ops_pod_install_monitor_body(project_id, host_id, clusters),
    )


def _ops_pod_install_monitor_body(
    project_id: str, host_id: str, clusters: list
) -> None:
    """RQ job body for the ops-pod install monitor (see
    :func:`_start_ops_pod_install_monitor`).

    Runs :func:`_monitor_ops_pod_install` to completion; it holds this worker for
    the whole install and survives because it is a job, not a fork-local thread.
    The monitor lock was acquired by the enqueuer; the loop refreshes it and
    releases it when done.
    """
    from app.core.database import SessionLocal
    from app.services.native_origin_descendants import mark_support
    from app.services.ocp.ops_pod_scaffold import OPS_POD_WORKDIR

    with SessionLocal() as db:
        mark_support(db, project_id)

    # Session-detached host copy so the monitor never shares a Session across the
    # worker (see _detached_host_copy).
    host = _detached_host_copy(host_id)
    if host is None:
        logger.warning(
            "Ops pod monitor %s: host %s not found; monitor not started",
            project_id[:8],
            str(host_id)[:8],
        )
        _release_ops_monitor_lock(project_id)
        return
    # Recert (pattern) deploys: deliver each cluster's live lb-ext.kubeconfig into
    # the ops pod (snapshot+guestfish) so the recert block authenticates without
    # oauth. Runs alongside the monitor; fail-closed if it can't deliver.
    child = None
    try:
        child = _maybe_start_recert_delivery(host, project_id, clusters)
    except Exception:
        logger.exception("recert delivery launch failed for %s", project_id[:8])
    try:
        _monitor_ops_pod_install(
            project_id,
            host,
            clusters,
            container_name=_ops_pod_container_name(project_id),
            workdir=OPS_POD_WORKDIR,
        )
    finally:
        from app.services.native_origin_descendants import join

        join(child)


# ── Ops-pod install progress monitor (Plan 4, Task 7) ──────────────────────
#
# The in-cluster ops pod runs the agent-based install for every cluster in
# parallel, writing each cluster's progress to
# ``<workdir>/<clusterId>/install.log`` (see
# :func:`app.services.ocp.ops_pod_install.build_ops_pod_install_script`). This
# monitor tails those logs via troshkad ``containers/exec``, parses each into an
# install phase, and streams the aggregate + per-cluster status to the deploy
# UI — honoring cancellation. The PURE phase/aggregation logic is
# :func:`ops_pod_install_progress`; everything here (the poll loop, wall-clock
# timing, real ``containers/exec`` log reads, and the cancel-time ops-pod
# destroy) is **[LIVE-ENV]** and not unit-tested.


def _ops_pod_container_name(project_id: str) -> str:
    """troshkad names a pod's main container ``<full_pod_name>-<ctr_name>``; the
    ops pod's main container is ``ops`` (see ``_ops_pod_create_params``)."""
    return f"troshka-{project_id[:8]}-ops-ops"


def _project_infra_in_progress(project_id: str) -> bool:
    """True while deploy/reconfigure is blocking the canvas overlay."""
    from app.core.database import SessionLocal
    from app.models.project import Project

    db = SessionLocal()
    try:
        p = db.query(Project).filter_by(id=project_id).first()
        return bool(p and p.state in ("deploying", "reconfiguring"))
    finally:
        db.close()


def _publish_ops_pod_progress(project_id: str, progress: dict) -> None:
    """Stream ops-pod install progress.

    OCP install runs in the background once VM/BMC work is done. Only write
    ``deploy_progress`` (the blocking Apply Changes overlay) while infra is still
    in flight; after that, rely on ``ocp_status`` + per-cluster install logs.
    """
    from app.services.ocp.ops_pod_install import ops_pod_progress_items

    overall = progress["overall"]
    failed = progress.get("failed") or []
    detail = (
        f"{len(failed)} cluster(s) failed: {', '.join(failed)}"
        if failed
        else f"install: {overall}"
    )
    if overall == "failed":
        detail = progress.get("failure_detail") or (
            "OpenShift Install Failed: Installer reported an error; see install logs"
        )
        _ocp_push_status(project_id, "error", detail)
    items = ops_pod_progress_items(progress)
    if _project_infra_in_progress(project_id):
        _update_deploy_progress(
            project_id,
            f"ocp-install:{overall}",
            detail,
            items=items,
        )
    else:
        notify_project(
            project_id,
            {
                "type": "ocp-install-progress",
                "overall": overall,
                "detail": detail,
                "items": items,
                "clusters": progress.get("clusters") or {},
            },
        )


def _exec_ops_pod_cat(host, container_name: str, path: str) -> str | None:
    """[LIVE-ENV] ``cat`` a file inside the ops-pod container via troshkad
    ``containers/exec``; returns None if the file is absent or the exec fails."""
    try:
        job_id = start_job(
            host,
            _CONTAINERS_EXEC_PATH,
            {"container_name": container_name, "command": ["cat", path]},
        )
        job = wait_for_job(host, job_id, timeout=30)
        if job.get("status") == "completed":
            return (job.get("result") or {}).get("stdout", "")
    except TroshkadError:
        pass
    return None


# ── KubeVirt ops-pod resolution (Plan 4b, Task 8c) ─────────────────────────
#
# On a kubevirt host the ops pod is a plain k8s Pod (built by Task 8b's
# ``build_ops_pod_kubevirt_manifests``): name ``troshka-<pid8>-ops``, main
# container ``ops``, in the project namespace (``_project_ns``). So the monitor's
# log-read / running-check / cancel must talk to the k8s API (mirroring
# ``_exec_on_bastion_kubevirt`` / ``_pod_exec_raw``) instead of troshkad
# ``/containers/exec`` + ``/pods/destroy``.


def _kubevirt_ops_pod_ctx(host, project_id: str):
    """Resolve ``(core_v1, namespace, pod_name)`` for a kubevirt ops pod.

    Returns None if the provider is missing (caller then behaves conservatively:
    log-read yields empty logs, running-check assumes running, cancel is a no-op).
    """
    from app.core.database import SessionLocal
    from app.models.provider import Provider
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    db = SessionLocal()
    try:
        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if not provider:
            return None
        _, core_v1, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
    finally:
        db.close()
    return core_v1, namespace, f"troshka-{project_id[:8]}-ops"


def _exec_ops_pod_cat_kubevirt(core_v1, namespace, pod_name, path) -> str | None:
    """[LIVE-ENV] ``cat`` a file in the kubevirt ops Pod via
    ``connect_get_namespaced_pod_exec``; None on any failure/absent file."""
    from kubernetes.stream import stream as k8s_stream

    try:
        result = k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container="ops",
            command=["cat", path],
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=True,
            _request_timeout=35,
        )
        if not isinstance(result, str) or not result:
            return None
        from app.services.ocp.kubeconfig_merge import is_valid_kubeconfig

        # cat missing-file errors are merged into stdout by k8s exec.
        if result.lstrip().startswith("cat:"):
            return None
        # For kubeconfig paths, reject non-YAML noise; other paths pass through.
        if path.endswith("kubeconfig") and not is_valid_kubeconfig(result):
            return None
        return result
    except Exception:  # noqa: BLE001 - missing log / transient exec error -> None
        return None


def _ops_pod_exec_kubevirt(core_v1, namespace, pod_name, argv, timeout=60) -> str:
    """[LIVE-ENV] Run ``argv`` in the kubevirt ops Pod; stdout ("" on failure)."""
    from kubernetes.stream import stream as k8s_stream

    try:
        return (
            k8s_stream(
                core_v1.connect_get_namespaced_pod_exec,
                pod_name,
                namespace,
                container="ops",
                command=argv,
                stderr=True,
                stdout=True,
                stdin=False,
                tty=False,
                _preload_content=True,
                _request_timeout=timeout,
            )
            or ""
        )
    except Exception:  # noqa: BLE001 - transient exec error -> empty
        return ""


def _read_ops_pod_cluster_logs_kubevirt(
    host, project_id: str, cluster_keys: list[str], workdir: str
) -> dict[str, str]:
    ctx = _kubevirt_ops_pod_ctx(host, project_id)
    if not ctx:
        return dict.fromkeys(cluster_keys, "")
    core_v1, namespace, pod_name = ctx
    return {
        key: (
            _exec_ops_pod_cat_kubevirt(
                core_v1, namespace, pod_name, f"{workdir}/{key}/install.log"
            )
            or ""
        )
        for key in cluster_keys
    }


def _ops_pod_running_kubevirt(host, project_id: str) -> bool:
    """[LIVE-ENV] Whether the kubevirt ops Pod is in ``Running`` phase.

    Conservative on uncertainty (mirrors the troshkad path): a transient API
    error assumes running, so a blip never forces a false ``failed``. A 404
    (pod genuinely gone) or a terminal phase (``Succeeded``/``Failed``) counts as
    not running (→ dead-job injection).
    """
    from kubernetes.client.exceptions import ApiException

    ctx = _kubevirt_ops_pod_ctx(host, project_id)
    if not ctx:
        return True
    core_v1, namespace, pod_name = ctx
    try:
        pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)
    except ApiException as e:
        return e.status != 404
    except Exception:  # noqa: BLE001 - transient client error -> assume running
        return True
    phase = str(getattr(getattr(pod, "status", None), "phase", "") or "").lower()
    # Only a TERMINAL phase counts as dead. A pod that is still coming up
    # (Pending / ContainerCreating → phase "pending" or "") is NOT dead: at
    # startup, before the container has ever run, "not yet running" is normal.
    # Treating it as dead let a slow image pull cross _OPS_POD_DEAD_POLLS and
    # false-fail the install to ocp_status=error while it was actually fine.
    return phase not in ("succeeded", "failed")


def _maybe_heal_stuck_ops_pod(host, project_id: str) -> dict:
    """[LIVE-ENV] Reschedule a KubeVirt ops pod stuck creating or OVN-misplaced.

    No-op for troshkad hosts and when the pod is healthy / not yet past the
    stuck threshold. See :mod:`app.services.ocp.ops_pod_heal`.
    """
    if getattr(host, "host_type", None) != "kubevirt-cluster":
        return {"action": "ok"}
    ctx = _kubevirt_ops_pod_ctx(host, project_id)
    if not ctx:
        return {"action": "ok"}
    from app.services.ocp.ops_pod_heal import heal_stuck_ops_pod

    core_v1, namespace, pod_name = ctx
    return heal_stuck_ops_pod(core_v1, namespace, pod_name, project_id=project_id)


def _fail_ops_pod_install_stuck(
    project_id: str,
    host,
    cluster_keys: list[str],
    message: str,
    elapsed_now: int,
) -> str:
    """Terminal path when stuck-heal attempts are exhausted."""
    from app.services.ocp.ops_pod_install import (
        PHASE_FAILED,
        inject_dead_pod_failures,
        ops_pod_install_progress,
    )

    breadcrumb = f"[troshka] {message}"
    cached = cache_ops_pod_logs(
        project_id,
        dict.fromkeys(cluster_keys, breadcrumb),
    )
    per_cluster = inject_dead_pod_failures(cached, pod_running=False)
    progress = ops_pod_install_progress(per_cluster)
    _publish_ops_pod_progress(project_id, progress)
    _ocp_push_status(project_id, "error", message)
    for key in cluster_keys:
        _finalize_cluster_ocp_status(project_id, key, PHASE_FAILED, elapsed_now)
    _sync_project_ocp_status_from_clusters(project_id, elapsed_now)
    try:
        _cancel_ops_pod_install(host, project_id, cluster_keys)
    except Exception:
        logger.exception(
            "Ops pod %s: cancel after stuck-heal exhausted failed", project_id[:8]
        )
    _release_ops_monitor_lock(project_id)
    logger.error("Ops pod %s: %s", project_id[:8], message)
    return "failed"


def _ops_pod_running(host, container_name: str, project_id: str) -> bool:
    """[LIVE-ENV] Whether the ops pod reports a running state.

    Provider-aware: kubevirt reads the Pod phase via the k8s API; troshkad uses
    the batch ``/containers/states``. Conservative on uncertainty: if the status
    call errors we assume the pod is still running, so a network hiccup never
    forces a false ``failed``. kubevirt treats only a gone (404) or terminal
    (Succeeded/Failed) pod as dead — a pod still coming up (Pending) is alive, so
    a slow image pull can't false-fail the install (see
    :func:`_ops_pod_running_kubevirt`).
    """
    if getattr(host, "host_type", None) == "kubevirt-cluster":
        return _ops_pod_running_kubevirt(host, project_id)

    from app.services.troshkad_client import get_all_container_states

    states = get_all_container_states(host)
    if states is None:
        return True
    info = states.get(container_name)
    if info is None:
        return False
    return str(info.get("state", "")).lower() == "running"


def _read_ops_pod_cluster_logs(
    host, container_name: str, cluster_keys: list[str], workdir: str, project_id: str
) -> dict[str, str]:
    """[LIVE-ENV] Read every cluster's ``install.log`` from the ops pod.

    Provider-aware: kubevirt execs ``cat`` into the ops Pod via the k8s API;
    troshkad execs via ``containers/exec``. A missing/unreadable log maps to
    ``""`` (→ ``creating-image``), so a cluster that hasn't produced output yet
    still appears as in-progress.
    """
    if getattr(host, "host_type", None) == "kubevirt-cluster":
        return _read_ops_pod_cluster_logs_kubevirt(
            host, project_id, cluster_keys, workdir
        )
    return {
        key: (
            _exec_ops_pod_cat(host, container_name, f"{workdir}/{key}/install.log")
            or ""
        )
        for key in cluster_keys
    }


# Keep bastionless install logs ~a week so they can be reviewed long after the
# ops pod (restart_policy=always) has finished and stopped.
_OCP_LOG_CACHE_TTL = 7 * 24 * 3600


def _ops_pod_log_cache_key(project_id: str) -> str:
    return f"ocp-install-log:{project_id}"


def _ocp_install_restart_in_progress(project_id: str, cluster_key: str) -> bool:
    """True while an async restart job is running for this cluster."""
    from app.core.redis import get_progress

    return bool(get_progress(f"ocp-restart:{project_id}:{cluster_key}"))


def _ocp_install_cancel_in_progress(project_id: str, cluster_key: str) -> bool:
    """True while cancel was requested and the async cancel job is running."""
    from app.core.redis import get_progress

    return bool(get_progress(f"ocp-cancel:{project_id}:{cluster_key}"))


def _mark_ocp_install_cancel_pending(project_id: str, cluster_key: str) -> None:
    """Freeze install-log updates and ask the monitor to exit ASAP."""
    set_progress(
        f"ocp-cancel:{project_id}:{cluster_key}",
        {"at": int(_time.time())},
        ttl=3600,
    )
    _request_ops_monitor_exit(project_id)
    _append_restart_install_log_breadcrumb(
        project_id,
        cluster_key,
        "install cancel requested — log frozen pending teardown",
    )


def _clear_ocp_install_cancel_marker(project_id: str, cluster_key: str) -> None:
    delete_progress(f"ocp-cancel:{project_id}:{cluster_key}")


def clear_ops_pod_log_cache_keys(project_id: str, cluster_keys: list[str]) -> None:
    """Drop cached install logs for specific clusters (e.g. before a re-install)."""
    if not cluster_keys:
        return
    from app.core.redis import get_progress, set_progress

    key = _ops_pod_log_cache_key(project_id)
    cached = get_progress(key) or {}
    if not cached:
        return
    for ckey in cluster_keys:
        cached.pop(ckey, None)
    set_progress(key, cached, ttl=_OCP_LOG_CACHE_TTL)


def _append_restart_install_log_breadcrumb(
    project_id: str, cluster_key: str, msg: str
) -> None:
    """Append a restart breadcrumb to the cached install log (visible in the UI).

    Written while the ops pod is down during post-boot disk wipe, before the
    fresh install.log is created on relaunch.
    """
    from app.core.redis import get_progress, set_progress

    line = f"[{cluster_key}] {msg}\n"
    key = _ops_pod_log_cache_key(project_id)
    cached = get_progress(key) or {}
    cached[cluster_key] = (cached.get(cluster_key) or "") + line
    set_progress(key, cached, ttl=_OCP_LOG_CACHE_TTL)


def _merge_ops_pod_log_with_preamble(cached: str, live: str) -> str:
    """Keep restart wipe breadcrumbs when the ops pod starts a fresh install.log."""
    if not cached:
        return live
    if not live:
        return cached
    if "wiped boot disk" in cached or "post-boot restart" in cached:
        if live.startswith(cached) or cached in live:
            return live
        return cached + live
    return live if len(live) >= len(cached) else cached


def cache_ops_pod_logs(project_id: str, logs: dict[str, str]) -> dict[str, str]:
    """Merge freshly-read per-cluster logs into the cache, keeping the LONGEST
    seen per cluster, and return the merged result.

    The ops pod truncates ``install.log`` on every restart (``: > install.log``
    then ``exec >> install.log``) and is eventually stopped, so the live log is
    transient. Persisting the peak
    (completed) log lets the status box show the full log + derived progress long
    after the pod is gone. A shorter/empty live read never clobbers a longer
    cached one.
    """
    from app.core.redis import get_progress, set_progress

    key = _ops_pod_log_cache_key(project_id)
    cached = get_progress(key) or {}
    merged = dict(cached)
    for ckey, text in (logs or {}).items():
        if _ocp_install_restart_in_progress(project_id, ckey):
            continue
        if _ocp_install_cancel_in_progress(project_id, ckey):
            continue
        merged[ckey] = _merge_ops_pod_log_with_preamble(
            merged.get(ckey, ""), text or ""
        )
    if merged != cached:
        set_progress(key, merged, ttl=_OCP_LOG_CACHE_TTL)
    from app.services.ocp.ops_pod_install import filter_install_log_noise

    return {ckey: filter_install_log_noise(text) for ckey, text in merged.items()}


def read_ops_pod_install_log(host, project_id: str, topology: dict) -> dict[str, str]:
    """Read each OCP cluster's ops-pod ``install.log`` (pod / bastionless install).

    Returns ``{cluster_key: log_text}`` (empty when there are no clusters),
    merged with the persisted cache (keep-longest) so a truncated/stopped pod
    still yields the full completed log. The install-log viewer uses this for the
    pod path; the bastion path reads the bastion VM's ``install.log`` instead.

    When the troshkad agent is disconnected (paused/unreachable host), skip the
    live ops-pod exec — otherwise the Status & Log poll blocks for tens of
    seconds per request and starves the backend thread/DB pool.
    """
    from app.core.redis import get_progress
    from app.services.ocp.ops_pod_install import _cluster_key as _ops_cluster_key
    from app.services.ocp.ops_pod_scaffold import OPS_POD_WORKDIR

    clusters = _ocp_clusters(topology)
    if not clusters:
        return {}
    cluster_keys = [_ops_cluster_key(c) for c in clusters]
    container_name = _ops_pod_container_name(project_id)
    if _ops_pod_live_log_unreachable(host):
        live = dict.fromkeys(cluster_keys, "")
    else:
        live = _read_ops_pod_cluster_logs(
            host, container_name, cluster_keys, OPS_POD_WORKDIR, project_id
        )
    # Merge with (and refresh) the persisted cache so a stopped/truncated pod
    # still returns the full log.
    merged = cache_ops_pod_logs(project_id, live)
    for ckey in cluster_keys:
        if _ocp_install_restart_in_progress(
            project_id, ckey
        ) or _ocp_install_cancel_in_progress(project_id, ckey):
            merged[ckey] = (get_progress(_ops_pod_log_cache_key(project_id)) or {}).get(
                ckey, ""
            )
    return merged


def _ops_pod_live_log_unreachable(host) -> bool:
    """True when live ops-pod exec would hang (troshkad agent not connected).

    KubeVirt-native hosts use the k8s API, not troshkad, so agent_status does
    not gate their log reads.
    """
    if getattr(host, "host_type", None) == "kubevirt-cluster":
        return False
    return getattr(host, "agent_status", None) != "connected"


def _ops_pod_cat(host, project_id: str, container_name: str, path: str) -> str:
    """Provider-aware ``cat`` of a file in the ops pod (troshkad or kubevirt)."""
    if host.host_type == "kubevirt-cluster":
        ctx = _kubevirt_ops_pod_ctx(host, project_id)
        if not ctx:
            return ""
        core_v1, namespace, pod_name = ctx
        return _exec_ops_pod_cat_kubevirt(core_v1, namespace, pod_name, path) or ""
    return _exec_ops_pod_cat(host, container_name, path) or ""


# Node-local admin kubeconfig on an OCP RHCOS control-plane node: a client cert
# from the CURRENT (post-recert) signer that authenticates to :6443 with NO oauth.
LB_EXT_KUBECONFIG_PATH = (
    "/etc/kubernetes/static-pod-resources/kube-apiserver-certs/"
    "secrets/node-kubeconfigs/lb-ext.kubeconfig"
)


def _ops_pod_exec(host, project_id: str, container_name: str, argv, timeout=60) -> str:
    """[LIVE-ENV] Provider-aware exec in the ops pod; returns stdout ("" on error)."""
    if host.host_type == "kubevirt-cluster":
        ctx = _kubevirt_ops_pod_ctx(host, project_id)
        if not ctx:
            return ""
        core_v1, namespace, pod_name = ctx
        from app.services import native_origin_ops, native_origin_remote

        if native_origin_ops.participates(project_id):
            return native_origin_remote.exec_command(
                project_id,
                native_origin_ops.for_core(core_v1),
                argv,
                lambda command: native_origin_remote.exec_result(
                    core_v1, namespace, pod_name, command, timeout
                ),
                target_namespace=namespace,
                target_name=pod_name,
            )
        return _ops_pod_exec_kubevirt(
            core_v1, namespace, pod_name, argv, timeout=timeout
        )
    try:
        job_id = start_job(
            host,
            _CONTAINERS_EXEC_PATH,
            {"container_name": container_name, "command": argv},
        )
        job = wait_for_job(host, job_id, timeout=timeout)
        if job.get("status") == "completed":
            return (job.get("result") or {}).get("stdout", "") or ""
    except TroshkadError:
        pass
    return ""


def _ops_pod_write_file(
    host, project_id: str, container_name: str, path: str, data: bytes
) -> bool:
    """[LIVE-ENV] Write ``data`` to ``path`` in the running ops pod (base64 over
    exec), then verify it is non-empty. Returns True on success."""
    import base64

    b64 = base64.b64encode(data).decode()
    argv = [
        "bash",
        "-c",
        f'mkdir -p "$(dirname {path})" && printf %s {b64} | base64 -d > {path}',
    ]
    _ops_pod_exec(host, project_id, container_name, argv, timeout=60)
    check = _ops_pod_exec(
        host,
        project_id,
        container_name,
        ["bash", "-c", f"[ -s {path} ] && echo OK || echo MISSING"],
        timeout=20,
    )
    return "OK" in check


def _is_control_plane_vm_data(d: dict) -> bool:
    """True when VM node data is a control-plane (non-worker) OCP member."""
    role = d.get("clusterRole") or ""
    group = (d.get("tags") or {}).get("AnsibleGroup", "")
    if role == "worker":
        return False
    if not role and "workers" in group:
        return False
    return True


def _recert_cp_member_vm_id(topology: dict, cluster: dict) -> str:
    """A control-plane RHCOS member's VM node id for a cluster (any one — they all
    carry lb-ext.kubeconfig). Empty if none."""
    from app.services.ocp.agent_template import _cluster_members_for

    for m in _cluster_members_for(topology, cluster):
        d = m.get("data", {})
        if d.get("os") != "rhcos":
            continue
        if not _is_control_plane_vm_data(d):
            continue
        return str(m.get("id") or d.get("id") or "")
    return ""


def _ops_pod_log_line(host, project_id, container_name, key, workdir, msg) -> None:
    """[LIVE-ENV] Append a breadcrumb to the ops-pod's per-cluster install.log so
    the showroom Status & Log surfaces delivery progress during the recert wait.
    Wording must NOT match a phase marker (see ops_pod_install._LOG_MARKERS /
    _FAILURE_MARKERS) so it stays cosmetic."""
    logf = f"{workdir}/{key}/install.log"
    _ops_pod_exec(
        host,
        project_id,
        container_name,
        ["bash", "-c", f"echo '[{key}] {msg}' >> {logf} 2>/dev/null || true"],
        timeout=15,
    )


def _wait_nested_apiserver_up(
    host, project_id, container_name, key, workdir, deadline, api_url=""
) -> bool:
    """Poll the nested apiserver /healthz (unauth, TLS-skip) via the ops pod.

    Prefer a direct curl to the cluster's apiVip: a pattern capture never
    persists ocpKubeconfig, so the captured kubeconfig may be absent — probing
    through it would falsely report a healthy API as never up. Fall back to the
    captured-kubeconfig probe only when no api_url is available.
    """
    import time as _t

    # argv lists (no `bash -c`) so neither api_url nor the cluster-name-derived
    # key can inject shell — both are interpolated into the command, never a shell.
    if api_url:
        probe = ["curl", "-sk", "--max-time", "10", f"https://{api_url}/healthz"]
    else:
        captured = f"{workdir}/{key}/kubeconfig"
        probe = [
            "oc",
            f"--kubeconfig={captured}",
            "--insecure-skip-tls-verify",
            "get",
            "--raw",
            "/healthz",
        ]
    while _t.time() < deadline:
        if (
            "ok"
            in _ops_pod_exec(
                host, project_id, container_name, probe, timeout=20
            ).lower()
        ):
            return True
        _t.sleep(10)
    return False


def _pull_recert_kubeconfig(
    driver, provider, project_id, cp_vm_id, host, deadline, log_fn
):
    """Retry pull_file until it returns a non-empty kubeconfig or the deadline.

    lb-ext.kubeconfig is NOT on disk the instant the API answers /healthz — the
    apiserver static pod is still settling, and on troshkad the VM's disk is
    relocated to a local copy during boot — so a one-shot pull races. Retry with
    backoff; each attempt re-resolves the live disk (via domblklist inside
    pull_file) and takes a fresh point-in-time snapshot."""
    import time as _t

    attempt = 0
    while _t.time() < deadline:
        attempt += 1
        try:
            kc = driver.pull_file(
                provider, project_id, cp_vm_id, LB_EXT_KUBECONFIG_PATH, host=host
            )
            if kc:
                return kc
        except Exception:
            logger.exception(
                "recert delivery %s: pull_file attempt %d failed",
                project_id[:8],
                attempt,
            )
        log_fn(f"admin kubeconfig not ready on node yet; retrying (attempt {attempt})")
        _t.sleep(30)
    return None


def _captured_kubeconfig_works(
    host, project_id: str, container_name: str, key: str, workdir: str
) -> bool:
    """[LIVE-ENV] Does the CAPTURED kubeconfig already authenticate? Tests it the
    SAME way the recert block selects one — strip the embedded CA + set insecure
    (so a rotated server cert doesn't matter) then ``oc get nodes``. When True the
    block will use the captured kubeconfig, so the expensive snapshot+guestfish
    lb-ext pull is redundant (ocpvirt); when False we still pull it (KubeVirt,
    where the captured CAs roll)."""
    # shlex.quote the path: `key` derives from the cluster name (user-influenced),
    # so it must never be interpolated raw into a `bash -c` string.
    d = shlex.quote(f"{workdir}/{key}")
    script = (
        f'd={d}; [ -s "$d/kubeconfig" ] || exit 0; '
        'cp "$d/kubeconfig" "$d/.lazychk" 2>/dev/null || exit 0; '
        'cl=$(KUBECONFIG="$d/.lazychk" oc config view '
        "-o jsonpath='{.clusters[0].name}' 2>/dev/null); "
        '[ -n "$cl" ] || { rm -f "$d/.lazychk"; exit 0; }; '
        'KUBECONFIG="$d/.lazychk" oc config unset '
        '"clusters.$cl.certificate-authority-data" >/dev/null 2>&1; '
        'KUBECONFIG="$d/.lazychk" oc config set-cluster "$cl" '
        "--insecure-skip-tls-verify=true >/dev/null 2>&1; "
        'KUBECONFIG="$d/.lazychk" oc get nodes >/dev/null 2>&1 && echo LAZY_OK; '
        'rm -f "$d/.lazychk"'
    )
    out = _ops_pod_exec(
        host, project_id, container_name, ["bash", "-c", script], timeout=30
    )
    return "LAZY_OK" in (out or "")


def _deliver_one_recert_kubeconfig(
    host,
    provider,
    driver,
    project_id,
    cluster,
    topology,
    container_name,
    workdir,
    deadline,
) -> None:
    """[LIVE-ENV] One cluster: wait for the nested API, pull the CP node's
    lb-ext.kubeconfig (retrying until it's on disk), and deliver it into the ops
    pod at ``<workdir>/<key>/auth/kubeconfig``. Emits progress breadcrumbs into
    the ops-pod install.log so the showroom shows real steps."""
    from app.services.ocp.ops_pod_install import _cluster_key as _ck

    key = _ck(cluster)

    def _log(msg):
        _ops_pod_log_line(host, project_id, container_name, key, workdir, msg)

    cp_vm_id = _recert_cp_member_vm_id(topology, cluster)
    if not cp_vm_id:
        logger.error("recert delivery %s/%s: no CP member", project_id[:8], key)
        return

    _log("waiting for the control-plane API to come up")
    # apiVip is topology data (user-influenceable). Only trust it as a probe
    # target if it's a well-formed IP; otherwise fall back to the captured-
    # kubeconfig probe. Guards against SSRF/injection via a crafted apiVip.
    import ipaddress

    api_ip = str(cluster.get("apiVip") or "")
    api_url = ""
    if api_ip:
        try:
            ipaddress.ip_address(api_ip)
            api_url = f"{api_ip}:6443"
        except ValueError:
            api_url = ""
    if not _wait_nested_apiserver_up(
        host, project_id, container_name, key, workdir, deadline, api_url
    ):
        logger.error(
            "recert delivery %s/%s: apiserver never came up", project_id[:8], key
        )
        _log("control-plane API never came up; recert runner will time out")
        return

    # LAZY: only do the expensive snapshot+guestfish lb-ext pull if the captured
    # kubeconfig doesn't already authenticate. On ocpvirt the captured one works, so
    # the block uses it and this pull is redundant (and clutters the log with a
    # second/third "admin kubeconfig ..." line). On KubeVirt the captured CAs roll,
    # so we still pull the lb-ext one.
    if _captured_kubeconfig_works(host, project_id, container_name, key, workdir):
        logger.info(
            "recert delivery %s/%s: captured kubeconfig authenticates; skipping "
            "snapshot pull",
            project_id[:8],
            key,
        )
        _log("captured kubeconfig valid; snapshot delivery not needed")
        return

    _log(
        "control-plane API up; extracting admin kubeconfig from node (snapshot + guestfish)"
    )
    kc = _pull_recert_kubeconfig(
        driver, provider, project_id, cp_vm_id, host, deadline, _log
    )
    if not kc:
        logger.error(
            "recert delivery %s/%s: could not extract kubeconfig", project_id[:8], key
        )
        _log("could not extract admin kubeconfig; recert runner will time out")
        return

    auth_path = f"{workdir}/{key}/auth/kubeconfig"
    if _ops_pod_write_file(host, project_id, container_name, auth_path, kc):
        logger.info(
            "recert delivery %s/%s: delivered lb-ext.kubeconfig (%d bytes)",
            project_id[:8],
            key,
            len(kc),
        )
        _log("admin kubeconfig delivered")
    else:
        logger.error(
            "recert delivery %s/%s: write into ops pod failed", project_id[:8], key
        )
        _log("failed to write admin kubeconfig into the ops pod")


def _deliver_recert_kubeconfigs(host, project_id, topology, clusters, deadline) -> None:
    """[LIVE-ENV] Recert deploys: per cluster, once the apiserver (:6443) is up,
    pull the CP node's live lb-ext.kubeconfig (provider snapshot+guestfish) and
    write it into the ops pod so the recert block authenticates without oauth.
    Fail-closed: on any error the recert block times out and fails (no fallback)."""
    from app.core.database import SessionLocal
    from app.models.provider import Provider
    from app.services.ocp.ops_pod_scaffold import OPS_POD_WORKDIR
    from app.services.providers import get_provider_driver

    db = SessionLocal()
    try:
        provider = db.query(Provider).filter_by(id=host.provider_id).first()
    finally:
        db.close()
    if not provider:
        logger.error("recert delivery %s: no provider for host", project_id[:8])
        return
    driver = get_provider_driver(provider)
    container_name = _ops_pod_container_name(project_id)

    for cluster in clusters:
        _deliver_one_recert_kubeconfig(
            host,
            provider,
            driver,
            project_id,
            cluster,
            topology,
            container_name,
            OPS_POD_WORKDIR,
            deadline,
        )


def _maybe_start_recert_delivery(
    host, project_id: str, clusters: list
) -> threading.Thread | None:
    """Launch delivery; return the tracked native child handle for its parent join."""
    import time as _t

    from app.core.database import SessionLocal
    from app.models.project import Project

    db = SessionLocal()
    try:
        p = db.query(Project).filter_by(id=project_id).first()
        topo = (p.deployed_topology or p.topology) if p else None
    finally:
        db.close()
    if not topo:
        return
    recert_clusters, _install_clusters = _partition_ops_pod_clusters(topo, clusters)
    if not recert_clusters:
        return
    deadline = _t.time() + 1800  # matches the recert block's ~30-min wait
    from app.services.native_origin_descendants import start_joined

    child = start_joined(
        project_id,
        {
            "host_id": str(host.id),
            "clusters": recert_clusters,
            "topology": topo,
            "deadline": deadline,
        },
        lambda: _deliver_recert_kubeconfigs(
            host, project_id, topo, recert_clusters, deadline
        ),
    )
    if child is not None:
        return child
    threading.Thread(
        target=_deliver_recert_kubeconfigs,
        args=(host, project_id, topo, recert_clusters, deadline),
        daemon=True,
    ).start()
    logger.info(
        "recert delivery %s: kubeconfig-delivery thread started", project_id[:8]
    )


def _apply_ops_pod_pw(d: dict, cid: str, pw) -> bool:
    """Store a validated kubeadmin password on node data. Returns True if changed."""
    from app.services.ocp.kubeconfig_merge import is_valid_kubeadmin_password

    if not pw:
        return False
    if not is_valid_kubeadmin_password(pw):
        logger.warning("Skipping invalid kubeadmin password for cluster %s", cid)
        return False
    if d.get("ocpKubeadminPassword") == pw:
        return False
    d["ocpKubeadminPassword"] = pw
    return True


def _apply_ops_pod_kc(d: dict, cid: str, kc) -> bool:
    """Store a validated kubeconfig on node data. Returns True if changed."""
    from app.services.ocp.kubeconfig_merge import is_valid_kubeconfig

    if not kc:
        return False
    if isinstance(kc, bytes):
        kc = kc.decode("utf-8", errors="replace")
    if not is_valid_kubeconfig(kc):
        logger.warning(
            "Skipping invalid kubeconfig for cluster %s (not updating stored creds)",
            cid,
        )
        return False
    if d.get("ocpKubeconfig") == kc:
        return False
    d["ocpKubeconfig"] = kc
    return True


def _apply_ops_pod_creds(topology: dict, creds: dict) -> bool:
    """Write kubeadmin password + kubeconfig onto each cluster's control-plane
    member node (``creds`` maps clusterId -> (pw, kubeconfig)). Skips workers.
    Returns True if anything changed."""
    changed = False
    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        d = node.setdefault("data", {})
        cid = d.get("clusterId")
        if not cid or cid not in creds or not _is_control_plane_vm_data(d):
            continue
        pw, kc = creds[cid]
        if _apply_ops_pod_pw(d, cid, pw):
            changed = True
        if _apply_ops_pod_kc(d, cid, kc):
            changed = True
    return changed


def _harvest_ops_pod_creds(host, project_id: str, clusters: list, workdir: str) -> dict:
    """Read kubeadmin-password + kubeconfig from the ops pod per cluster."""
    from app.services.ocp.ops_pod_install import _cluster_key as _ck

    container = _ops_pod_container_name(project_id)
    creds: dict = {}
    for c in clusters:
        key = _ck(c)
        pw = _ops_pod_cat(
            host, project_id, container, f"{workdir}/{key}/auth/kubeadmin-password"
        ).strip()
        kc = _ops_pod_cat(
            host, project_id, container, f"{workdir}/{key}/auth/kubeconfig"
        )
        if pw or kc:
            creds[key] = (pw, kc)
    return creds


def _valid_kubeconfig_keys(creds: dict) -> set[str]:
    """Cluster keys whose harvested kubeconfig validates."""
    from app.services.ocp.kubeconfig_merge import is_valid_kubeconfig

    keys: set[str] = set()
    for key, (_pw, kc) in creds.items():
        raw = kc.decode("utf-8", errors="replace") if isinstance(kc, bytes) else kc
        if is_valid_kubeconfig(raw):
            keys.add(key)
    return keys


def _maybe_inject_harvested_kubeconfigs(
    host, project_id, project, topo, deployed
) -> None:
    """Inject merged cluster kubeconfigs into the showroom terminal when present."""
    all_creds = _stored_cluster_creds(deployed) or _stored_cluster_creds(topo)
    if not all_creds:
        return
    _inject_cluster_kubeconfigs(
        host,
        project_id,
        deployed if project.deployed_topology else topo,
        all_creds,
        _ocp_clusters(deployed) or _ocp_clusters(topo),
    )


def _persist_ops_pod_creds(host, project_id: str, creds: dict) -> set[str]:
    """Write harvested creds into topology + inject cluster-terminal kubeconfig."""
    from app.core.database import SessionLocal
    from app.models.project import Project

    stored_keys: set[str] = set()
    db = SessionLocal()
    try:
        p = db.query(Project).filter_by(id=project_id).first()
        if not p:
            return set()
        topo = copy.deepcopy(p.topology or {})
        deployed = copy.deepcopy(p.deployed_topology or topo)
        changed_topo = _apply_ops_pod_creds(topo, creds)
        changed_deployed = _apply_ops_pod_creds(deployed, creds)
        if changed_topo or changed_deployed:
            if changed_topo:
                p.topology = topo
            p.deployed_topology = deployed
            db.commit()
        stored_keys |= _valid_kubeconfig_keys(creds)
        _maybe_inject_harvested_kubeconfigs(host, project_id, p, topo, deployed)
    except Exception:
        logger.exception("Failed to store ops-pod creds for %s", project_id[:8])
    finally:
        db.close()
    return stored_keys


def _store_ops_pod_creds(
    host, project_id: str, clusters: list, workdir: str
) -> set[str]:
    """After a successful pod install, harvest + persist cluster creds.

    Returns the set of cluster keys that stored a valid kubeconfig this call
    (monitor uses this to avoid marking a harvest complete on empty/invalid cat).
    """
    creds = _harvest_ops_pod_creds(host, project_id, clusters, workdir)
    if not creds:
        return set()
    return _persist_ops_pod_creds(host, project_id, creds)


def _validated_stored_creds(d: dict) -> tuple[str, str] | None:
    """Return ``(pw, kc)`` from node data when either is valid, else None."""
    from app.services.ocp.kubeconfig_merge import (
        is_valid_kubeadmin_password,
        is_valid_kubeconfig,
    )

    pw = d.get("ocpKubeadminPassword") or ""
    if not is_valid_kubeadmin_password(pw):
        pw = ""
    kc = d.get("ocpKubeconfig") or ""
    if not kc or not is_valid_kubeconfig(kc):
        kc = ""
    if pw or kc:
        return (pw, kc)
    return None


def _stored_cluster_creds(topology: dict) -> dict:
    """``{clusterId: (kubeadmin_pw, kubeconfig)}`` from each cluster's control-plane
    member node — creds already harvested at install. Used to (re)inject the
    cluster terminal's kubeconfig when the terminal is added to an ALREADY-deployed
    project (the ops pod is long gone, so re-harvest isn't possible)."""
    creds: dict = {}
    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        d = node.get("data", {})
        cid = d.get("clusterId")
        if not cid or cid in creds or not _is_control_plane_vm_data(d):
            continue
        pair = _validated_stored_creds(d)
        if pair:
            creds[cid] = pair
    return creds


def _inject_stored_cluster_kubeconfigs(
    host, project_id: str, topology: dict, deployed: dict | None = None
) -> None:
    """Inject the cluster terminal's merged kubeconfig from creds already stored in
    the topology (install-time harvest) — for adding the terminal to a deployed
    project. No-op without a cluster-terminal tab or stored creds.

    Prefer ``deployed`` for creds when given: editable canvas topology may have
    had ``ocpKubeconfig`` stripped by autosave.
    """
    creds_topo = deployed or topology
    creds = _stored_cluster_creds(creds_topo)
    if not creds:
        creds = _stored_cluster_creds(topology)
        creds_topo = topology
    if not creds:
        return
    showroom_topo = (
        topology
        if _showroom_with_cluster_terminal(topology)
        else (deployed or topology)
    )
    _inject_cluster_kubeconfigs(
        host,
        project_id,
        showroom_topo,
        creds,
        _ocp_clusters(creds_topo) or _ocp_clusters(topology),
    )


def _showroom_with_cluster_terminal(topology: dict) -> str | None:
    """Name of the showroom container node that has a cluster-terminal tab, else
    None. Used to target the post-install kubeconfig injection."""
    for node in topology.get("nodes", []):
        data = node.get("data", {})
        if not data.get("isShowroom"):
            continue
        tabs = data.get("showroomTabs", []) or []
        if any(
            t.get("type") == "terminal" and t.get("target") == "clusters" for t in tabs
        ):
            return data.get("name") or "showroom"
    return None


def _kubeconfig_server_to_ip(kc_yaml: str, api_ip: str) -> str:
    """Rewrite each cluster's ``server: https://<host>:<port>`` to ``<api_ip>`` while
    preserving the original host as ``tls-server-name`` (so SNI + cert verification
    still match the API server SAN). No-op if ``api_ip`` is empty, the server is
    already an IP, or the YAML can't be parsed. Lets the cluster terminal's ``oc``
    reach the API without resolving api.<cluster>.<domain> via the lab dnsmasq."""
    from app.services.ocp.kubeconfig_merge import rewrite_kubeconfig_server_to_host

    return rewrite_kubeconfig_server_to_host(kc_yaml, api_ip)


def _inject_cluster_kubeconfigs(
    host, project_id: str, topology: dict, creds: dict, clusters: list
) -> None:
    """[LIVE-ENV] Write the merged kubeconfig onto the showroom disk so the
    cluster-terminal shell (oc + all clusters) has access. Best-effort; only when
    a cluster-terminal tab exists. troshkad: exec into the showroom proxy container.
    KubeVirt: exec into the showroom Pod (a separate k8s Pod mounting the /showroom
    PVC) — the ops pod can't reach that PVC."""
    import base64

    show_name = _showroom_with_cluster_terminal(topology)
    if not show_name:
        return
    from app.services.ocp.kubeconfig_merge import (
        cluster_terminal_motd_text,
        merge_kubeconfigs,
    )
    from app.services.ocp.ops_pod_install import _cluster_key as _ck

    name_by_key = {_ck(c): (c.get("name") or "cluster") for c in clusters}
    # The kubeconfig server is api.<cluster>.<domain>, resolvable only via the lab
    # dnsmasq — which the showroom pod does NOT use for /etc/resolv.conf (KubeVirt:
    # cluster DNS; the app-proxy nginx uses an explicit resolver instead). So `oc`
    # in the cluster terminal can't resolve it. Rewrite the server to the cluster's
    # apiVip with tls-server-name preserved so SNI + cert validation still match the
    # SAN — no DNS dependency, and it survives pod restarts (it's on the disk).
    apivip_by_key = {_ck(c): str(c.get("apiVip") or "") for c in clusters}
    named = []
    for key, (_pw, kc) in creds.items():
        if not kc:
            continue
        api_ip = apivip_by_key.get(key, "")
        named.append((name_by_key.get(key, key), _kubeconfig_server_to_ip(kc, api_ip)))
    merged = merge_kubeconfigs(named)
    if not merged.strip():
        return
    b64 = base64.b64encode(merged.encode()).decode()
    motd = cluster_terminal_motd_text(merged, clusters=clusters, creds=creds)
    motd_b64 = base64.b64encode(motd.encode()).decode() if motd else ""
    script = (
        "mkdir -p /showroom/kube && "
        f"echo {b64} | base64 -d > /showroom/kube/config && "
        "chmod 0644 /showroom/kube/config"
    )
    if motd:
        script += f" && echo {motd_b64} | base64 -d > /showroom/kube/motd"
    else:
        script += " && rm -f /showroom/kube/motd"
    if getattr(host, "host_type", None) == "kubevirt-cluster":
        _inject_cluster_kubeconfigs_kubevirt(host, project_id, topology, script)
        return
    container = f"troshka-{project_id[:8]}-{show_name}-proxy"
    try:
        job_id = start_job(
            host,
            _CONTAINERS_EXEC_PATH,
            {"container_name": container, "command": ["sh", "-c", script]},
        )
        wait_for_job(host, job_id, timeout=30)
        logger.info("Injected merged kubeconfig into %s", container)
    except TroshkadError as e:
        logger.warning(
            "Cluster-terminal kubeconfig injection failed for %s: %s",
            project_id[:8],
            e,
        )


_CLUSTER_TERMINAL_BASHRC_SNIPPET = """\
# Troshka cluster terminal — show multi-cluster MOTD once per interactive shell.
if [[ $- == *i* ]] && [ -f /showroom/kube/motd ] && [ -z "${TROSHKA_MOTD_SHOWN:-}" ]; then
  export TROSHKA_MOTD_SHOWN=1
  cat /showroom/kube/motd
fi
"""


def _cluster_terminal_bashrc_install_script() -> str:
    """Idempotently install the MOTD hook into labuser's .bashrc (old terminal images)."""
    import base64

    b64 = base64.b64encode(_CLUSTER_TERMINAL_BASHRC_SNIPPET.encode()).decode()
    marker = "Troshka cluster terminal"
    return (
        "mkdir -p /home/labuser && "
        f"grep -q '{marker}' /home/labuser/.bashrc 2>/dev/null || "
        f"(echo {b64} | base64 -d >> /home/labuser/.bashrc && "
        "chown labuser:labuser /home/labuser/.bashrc)"
    )


def _inject_cluster_terminal_bashrc_kubevirt(
    host, project_id: str, topology: dict
) -> None:
    """Install the MOTD .bashrc hook in the wetty-clusters container."""
    from kubernetes.stream import stream as k8s_stream

    from app.services.showroom_scaffold import _find_showroom_container

    ctx = _kubevirt_ops_pod_ctx(host, project_id)
    node = _find_showroom_container(topology)
    if not ctx or not node:
        return
    core_v1, namespace, _ = ctx
    pod_name = f"pod-{node['id'][:8]}"
    script = _cluster_terminal_bashrc_install_script()
    try:
        k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container="wetty-clusters",
            command=["sh", "-c", script],
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=True,
            _request_timeout=35,
        )
        logger.info(
            "Installed cluster-terminal MOTD hook in %s/wetty-clusters", pod_name
        )
    except Exception as e:  # noqa: BLE001 - best-effort
        logger.warning(
            "Cluster-terminal bashrc install (kubevirt) failed for %s: %s",
            project_id[:8],
            e,
        )


def _inject_cluster_kubeconfigs_kubevirt(
    host, project_id: str, topology: dict, script: str
) -> None:
    """[LIVE-ENV] Write the merged kubeconfig into the KubeVirt showroom Pod's
    /showroom PVC (container ``proxy`` mounts it) via ``connect_get_namespaced_pod_exec``.
    The showroom Pod is ``pod-<showroom_node_id[:8]>`` in the project namespace."""
    from kubernetes.stream import stream as k8s_stream

    from app.services.showroom_scaffold import _find_showroom_container

    ctx = _kubevirt_ops_pod_ctx(host, project_id)
    node = _find_showroom_container(topology)
    if not ctx or not node:
        return
    core_v1, namespace, _ = ctx
    pod_name = f"pod-{node['id'][:8]}"
    try:
        k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container="proxy",
            command=["sh", "-c", script],
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=True,
            _request_timeout=35,
        )
        logger.info("Injected merged kubeconfig into showroom pod %s", pod_name)
        _inject_cluster_terminal_bashrc_kubevirt(host, project_id, topology)
    except Exception as e:  # noqa: BLE001 - best-effort injection
        logger.warning(
            "Cluster-terminal kubeconfig injection (kubevirt) failed for %s: %s",
            project_id[:8],
            e,
        )


# Consecutive confirmed "not running" polls before the monitor declares the ops
# pod dead and fails its non-terminal clusters. The ops pod is
# ``restart_policy=always`` and the install script is idempotent (Task 4 skips a
# cluster that already has a kubeconfig), so a pod that OOMs/reboots is EXPECTED
# to resume on restart. During that restart window a successful
# ``/containers/states`` call briefly reports the container absent or
# ``created``/``restarting`` — a single such observation must NOT fail the
# deploy. Requiring 3 CONSECUTIVE confirmed-not-running polls at the default
# 15s ``poll_interval`` tolerates a ~30s restart window while still failing a
# genuine crash-loop promptly (well before the 2h timeout). A transient troshkad
# error (``_ops_pod_running`` returns True conservatively) resets the counter.
_OPS_POD_DEAD_POLLS = 3


def _next_ops_pod_dead_count(count: int, pod_running: bool) -> int:
    """Pure: advance the consecutive not-running poll counter.

    Reset to 0 while the pod is running (``_ops_pod_running`` also returns True on
    a transient status-call error, so those never increment); otherwise +1.
    """
    return 0 if pod_running else count + 1


def _cancel_ops_pod_install_troshkad(host, project_id: str) -> None:
    """Destroy a troshkad ops pod via ``/pods/destroy`` (best-effort).

    Used on both install-cancel and project-destroy to reap the ops pod (which
    is not a topology node). A no-op when the pod is already absent.
    """
    pod_name = f"troshka-{project_id[:8]}-ops"
    try:
        job_id = start_job(
            host,
            "/pods/destroy",
            {"pod_name": pod_name, "project_id": project_id, "volumes": []},
        )
        wait_for_job(host, job_id, timeout=60)
    except TroshkadError as e:
        logger.warning(
            "Ops pod %s: failed to destroy ops pod: %s",
            project_id[:8],
            e,
        )


def _cancel_ops_pod_install_kubevirt(host, project_id: str) -> None:
    """[LIVE-ENV] Halt a kubevirt ops pod by deleting the Pod (best-effort)."""
    ctx = _kubevirt_ops_pod_ctx(host, project_id)
    if not ctx:
        return
    core_v1, namespace, pod_name = ctx
    from app.services import native_origin_ops

    if native_origin_ops.participates(project_id):
        native_origin_ops.remove(
            project_id, native_origin_ops.for_core(core_v1), "Pod", pod_name
        )
        return
    try:
        core_v1.delete_namespaced_pod(
            name=pod_name, namespace=namespace, grace_period_seconds=0
        )
    except Exception as e:  # noqa: BLE001 - best-effort; already-gone/API error
        logger.warning(
            "Ops pod %s: failed to delete ops pod on cancel: %s",
            project_id[:8],
            e,
        )


def _cancel_ops_pod_install(host, project_id: str, cluster_keys) -> None:
    """Stop a cancelled bastionless OCP install by destroying the ops pod.

    The real per-cluster install runs INSIDE the persistent ``restart_policy=
    always`` ops pod; the ``/pods/create`` job that launched it completes
    immediately, so cancelling that job is a no-op. Destroying the pod is what
    actually halts the in-pod install (and prevents it from restarting).
    Provider-aware: kubevirt deletes the k8s Pod; troshkad issues
    ``/pods/destroy``. The destroy path (Task 6 of Plan 4) revokes the scoped
    ops-pod key, so we do not double-handle key revocation here. Best-effort: a
    provider failure is logged, never raised, and the terminal ``cancelled``
    status is still published.
    """
    from app.services.ocp.ops_pod_install import ops_pod_install_progress

    if host.host_type == "kubevirt-cluster":
        _cancel_ops_pod_install_kubevirt(host, project_id)
    else:
        _cancel_ops_pod_install_troshkad(host, project_id)
    progress = ops_pod_install_progress(dict.fromkeys(cluster_keys, ""), cancelled=True)
    _publish_ops_pod_progress(project_id, progress)


def _cluster_for_key(topology: dict, cluster_key: str) -> dict | None:
    for cluster in topology.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key == cluster_key:
            return cluster
    return None


def _cluster_ocp_install_status(topology: dict, cluster_key: str) -> str | None:
    cluster = _cluster_for_key(topology, cluster_key)
    return cluster.get("ocpInstallStatus") if cluster else None


def _cluster_member_vm_entries(topology: dict, cluster: dict) -> list[dict]:
    from app.services.ocp.agent_template import _cluster_members_for

    return [{"node_id": m["id"]} for m in _cluster_members_for(topology, cluster)]


def _cluster_install_log_text(
    host, project_id: str, topology: dict, cluster_key: str
) -> str:
    from app.core.redis import get_progress

    cached = get_progress(_ops_pod_log_cache_key(project_id)) or {}
    log = cached.get(cluster_key) or ""
    if host:
        try:
            live = read_ops_pod_install_log(host, project_id, topology)
            log = live.get(cluster_key, log)
        except Exception:
            pass
    return log


def validate_restart_ocp_cluster_install(
    project, host, topology: dict, cluster_key: str
) -> str | None:
    """Return an error message when restart is not allowed, else None."""
    import re

    from app.services.ocp.ops_pod_install import (
        PHASE_FAILED,
        _phase_from_input,
        install_stuck_reinitializing,
    )
    from app.services.template_loader import ocp_install_via

    restart_key = f"ocp-restart:{project.id}:{cluster_key}"
    if get_progress(restart_key):
        return None

    if project.state != "active":
        return f"Project is {project.state}, cannot restart install"
    if ocp_install_via(topology) != "pod":
        return "Restart install is only supported for pod-based installs"
    if not host:
        return _PROJECT_HAS_NO_HOST
    cluster = _cluster_for_key(topology, cluster_key)
    if not cluster:
        return f"Cluster {cluster_key} not found"
    if not _cluster_install_on_deploy(cluster):
        return "Cluster is not configured for install on deploy"
    if _ops_pod_cluster_complete(project.id, cluster):
        return _CLUSTER_INSTALL_ALREADY_COMPLETED
    deployed = project.deployed_topology or topology
    if _cluster_ocp_install_status(deployed, cluster_key) == "ready":
        return _CLUSTER_INSTALL_ALREADY_COMPLETED
    log = _cluster_install_log_text(host, project.id, topology, cluster_key)
    if re.search(_RECERT_MARKER_RE, log, re.IGNORECASE):
        return "Cannot restart a recert install"
    status = _cluster_ocp_install_status(deployed, cluster_key)
    if status != "error" and _phase_from_input(log) != PHASE_FAILED:
        if not install_stuck_reinitializing(log):
            return "Cluster install has not failed"
    return None


def _eject_cluster_bmc_media(
    host, project_id: str, topology: dict, cluster: dict
) -> None:
    from app.services.ocp.agent_template import _redfish_eject_media_cmd
    from app.services.ocp.ops_pod_install import bmc_for_cluster

    bmc_ips, bmc_pass = bmc_for_cluster(topology, cluster)
    if not bmc_ips:
        return
    bmc_ips_str = " ".join(bmc_ips)
    script = (
        "set +e\n"
        f"BMC_PASS={shlex.quote(bmc_pass)}\n"
        + _redfish_eject_media_cmd("", bmc_ips_str)
    )
    container_name = _ops_pod_container_name(project_id)
    if not _ops_pod_running(host, container_name, project_id):
        logger.warning(
            "Restart %s: ops pod not running; skipping BMC eject for %s",
            project_id[:8],
            _cluster_key(cluster),
        )
        return
    _ops_pod_exec(
        host,
        project_id,
        container_name,
        ["bash", "-c", script],
        timeout=180,
    )


def _cluster_key(cluster: dict) -> str:
    from app.services.ocp.ops_pod_install import _cluster_key as ops_cluster_key

    return ops_cluster_key(cluster)


def _wipe_vm_boot_disk_troshkad(
    host, project_id: str, vm_node_id: str, topology, pool
) -> None:
    """Delete and recreate every qcow2 disk on the VM (not just the first)."""
    vm_disks = _find_vm_disks(vm_node_id, topology)
    qcow2_disks = [d for d in vm_disks if d.get("format") == "qcow2"]
    if not qcow2_disks:
        return
    dom = _vm_domain_name(project_id, vm_node_id)
    for boot_disk in qcow2_disks:
        disk_path = _disk_path(
            project_id,
            vm_node_id,
            boot_disk["node_id"],
            boot_disk["format"],
            pool,
        )
        size_gb = boot_disk.get("size_gb") or boot_disk.get("size") or 120
        try:
            job_id = start_job(
                host,
                "/disks/wipe",
                {
                    "path": disk_path,
                    "size_gb": size_gb,
                    "format": boot_disk.get("format", "qcow2"),
                },
            )
            job = wait_for_job(host, job_id, timeout=120)
            if job.get("status") == "failed":
                err = (job.get("result") or {}).get("error") or "disk wipe failed"
                raise RuntimeError(f"{disk_path}: {err}")
        except (TroshkadError, RuntimeError) as e:
            raise RuntimeError(
                f"Restart {project_id[:8]}: failed to wipe {disk_path} for {dom}: {e}"
            ) from e


def _ocp_boot_disks(vm_disks: list[dict]) -> list[dict]:
    """Return the OCP OS boot disk(s) to wipe on post-boot restart.

    OCP installs to the first/smallest qcow2 disk (disk0); secondary data volumes
    must not be wiped — restarting the virt-launcher between disks races KubeVirt.
    """
    qcow2 = [d for d in vm_disks if d.get("format") == "qcow2"]
    if not qcow2:
        return []
    for disk in qcow2:
        name = str(disk.get("name") or "")
        if name.endswith(("-disk0", "disk0")):
            return [disk]
    return [min(qcow2, key=lambda d: d.get("size_gb") or d.get("size") or 9999)]


def _wipe_vm_boot_disk_kubevirt(
    s, host, project_id: str, vm_node_id: str, disk_node_ids: list[str]
) -> None:
    from app.models.provider import Provider
    from app.services.providers.kubevirt import (
        _get_k8s_clients,
        _project_ns,
        force_stop_kubevirt_vm,
        patch_kubevirt_run_strategy,
        wait_virt_launcher_compute_ready,
        wipe_boot_disk_in_virt_launcher,
    )

    if not disk_node_ids:
        return
    provider = s.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        raise RuntimeError("KubeVirt provider not found for host")
    namespace = _project_ns(provider, project_id)
    kv_name = f"troshka-vm-{vm_node_id[:8]}"
    disk_paths = [
        f"/var/run/kubevirt-private/vmi-disks/disk-{_short_disk_id(did)}/disk.img"
        for did in disk_node_ids
    ]
    custom_api, core_api, _ = _get_k8s_clients(provider)
    try:
        patch_kubevirt_run_strategy(custom_api, namespace, kv_name, "Always")
    except Exception:
        pass
    pod_name = wait_virt_launcher_compute_ready(core_api, namespace, kv_name)
    if not pod_name:
        raise RuntimeError(
            f"Timed out waiting for {kv_name} virt-launcher compute container"
        )
    try:
        for disk_path in disk_paths:
            wipe_boot_disk_in_virt_launcher(core_api, namespace, pod_name, disk_path)
    except Exception as e:
        raise RuntimeError(
            f"Boot disk wipe failed for {kv_name} ({disk_paths}): {e}"
        ) from e
    finally:
        try:
            force_stop_kubevirt_vm(custom_api, core_api, namespace, kv_name)
        except Exception:
            pass


def _reset_cluster_member_install_creds(topology: dict, cluster_key: str) -> None:
    for node in topology.get("nodes") or []:
        if node.get("type") != "vmNode":
            continue
        data = node.get("data") or {}
        if data.get("clusterId") != cluster_key:
            continue
        data.pop("ocpKubeadminPassword", None)
        data.pop("ocpKubeconfig", None)
        node["data"] = data


def _reset_cluster_install_state_in_topology(topology: dict, cluster_key: str) -> None:
    for cluster in topology.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key != cluster_key:
            continue
        cluster["ocpInstallStatus"] = "monitoring"
        cluster.pop("ocpInstallElapsed", None)
        cluster["ocpInstallStartedAt"] = int(_time.time())
        break
    _reset_cluster_member_install_creds(topology, cluster_key)


def _prepare_ocp_install_restart(s, project, cluster_key: str) -> int:
    """Sync prep so the UI resets immediately: clear cached log, stamp cluster state."""
    restart_key = f"ocp-restart:{project.id}:{cluster_key}"
    set_progress(restart_key, {"at": int(_time.time())}, ttl=3600)
    clear_ops_pod_log_cache_keys(project.id, [cluster_key])
    _persist_cluster_install_restart(s, project, cluster_key)
    for cluster in (project.deployed_topology or project.topology or {}).get(
        "clusters"
    ) or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key == cluster_key:
            return int(cluster.get("ocpInstallStartedAt") or _time.time())
    return int(_time.time())


def _clear_ocp_install_restart_marker(project_id: str, cluster_key: str) -> None:
    delete_progress(f"ocp-restart:{project_id}:{cluster_key}")


def _truncate_ops_pod_cluster_install_logs(
    host, project_id: str, cluster_keys: list[str]
) -> None:
    """Best-effort truncate of per-cluster install.log before ops-pod recycle."""
    from app.services.ocp.ops_pod_scaffold import OPS_POD_WORKDIR

    if not cluster_keys or not host:
        return
    try:
        container_name = _ops_pod_container_name(project_id)
        if not _ops_pod_running(host, container_name, project_id):
            return
        lines = []
        for key in cluster_keys:
            path = f"{OPS_POD_WORKDIR}/{key}/install.log"
            lines.append(f": > {path}")
        script = "\n".join(lines) + "\n"
        _ops_pod_exec(
            host,
            project_id,
            container_name,
            ["bash", "-c", script],
            timeout=30,
        )
    except Exception:
        logger.warning(
            "Restart %s: failed to truncate install.log on running ops pod",
            project_id[:8],
        )


def _persist_cluster_install_restart(s, project, cluster_key: str) -> None:
    from sqlalchemy.orm.attributes import flag_modified

    topo = copy.deepcopy(project.topology or {})
    deployed = copy.deepcopy(project.deployed_topology or project.topology or {})
    _reset_cluster_install_state_in_topology(topo, cluster_key)
    _reset_cluster_install_state_in_topology(deployed, cluster_key)
    project.topology = topo
    project.deployed_topology = deployed
    flag_modified(project, "topology")
    flag_modified(project, "deployed_topology")
    project.ocp_status = "monitoring"
    project.ocp_status_detail = None
    project.ocp_install_elapsed = None
    s.commit()


def _clusters_for_ops_pod_restart(
    topology: dict, deployed: dict, cluster_key: str, project_id: str
) -> list[dict]:
    target = _cluster_for_key(topology, cluster_key)
    if not target:
        return []
    by_id = {cluster_key: target}
    for cluster in _ocp_clusters(topology):
        cid = str(cluster.get("id") or cluster.get("name") or "")
        if cid in by_id:
            continue
        if not _cluster_install_on_deploy(cluster):
            continue
        if _ops_pod_cluster_complete(project_id, cluster):
            continue
        if _cluster_ocp_install_status(deployed, cid) == "ready":
            continue
        by_id[cid] = cluster
    return list(by_id.values())


def _topology_vm_name(topology: dict, vm_node_id: str) -> str:
    for node in topology.get("nodes") or []:
        if node.get("id") == vm_node_id and node.get("type") == "vmNode":
            return str((node.get("data") or {}).get("name") or vm_node_id)
    return vm_node_id


def _wipe_cluster_boot_disks_kubevirt(
    s, host, project_id: str, topology: dict, cluster_key: str, vms: list
) -> int:
    """Stop KubeVirt cluster VMs and wipe boot disks. Returns wipe count."""
    wipe_count = 0
    _stop_kubevirt_vms(s, host, project_id, vms, force=True)
    for vm in vms:
        vm_name = _topology_vm_name(topology, vm["node_id"])
        kv_name = f"troshka-vm-{vm['node_id'][:8]}"
        boot_disks = _ocp_boot_disks(_find_vm_disks(vm["node_id"], topology))
        if not boot_disks:
            continue
        disk_ids = [d["node_id"] for d in boot_disks]
        _wipe_vm_boot_disk_kubevirt(s, host, project_id, vm["node_id"], disk_ids)
        wipe_count += len(boot_disks)
        vol_names = ", ".join(
            f"disk-{_short_disk_id(d['node_id'])}" for d in boot_disks
        )
        _append_restart_install_log_breadcrumb(
            project_id,
            cluster_key,
            f"wiped boot disk on {kv_name} ({vm_name}, {vol_names})",
        )
    return wipe_count


def _wipe_cluster_boot_disks_troshkad(
    s, host, project_id: str, topology: dict, cluster_key: str, vms: list
) -> int:
    """Force-off troshkad cluster VMs and wipe qcow2 boot disks. Returns wipe count."""
    wipe_count = 0
    _force_off_troshkad_vms(host, project_id, vms)
    pool = _get_host_pool(host, s)
    for vm in vms:
        vm_name = _topology_vm_name(topology, vm["node_id"])
        dom = _vm_domain_name(project_id, vm["node_id"])
        qcow2_count = sum(
            1
            for d in _find_vm_disks(vm["node_id"], topology)
            if d.get("format") == "qcow2"
        )
        _wipe_vm_boot_disk_troshkad(host, project_id, vm["node_id"], topology, pool)
        wipe_count += qcow2_count
        _append_restart_install_log_breadcrumb(
            project_id,
            cluster_key,
            f"wiped boot disk on {dom} ({vm_name}, {qcow2_count} qcow2 disk(s))",
        )
    return wipe_count


def _restart_cluster_post_boot_cleanup(
    s, host, project_id: str, topology: dict, cluster: dict
) -> None:
    """Stop cluster VMs and wipe boot disks; BMC ISO boot powers nodes back on."""
    cluster_key = str(cluster.get("id") or cluster.get("name") or "")
    vms = _cluster_member_vm_entries(topology, cluster)
    _append_restart_install_log_breadcrumb(
        project_id,
        cluster_key,
        "post-boot restart: wiping boot disks before re-install",
    )
    if host.host_type == "kubevirt-cluster":
        wipe_count = _wipe_cluster_boot_disks_kubevirt(
            s, host, project_id, topology, cluster_key, vms
        )
    elif not host.ip_address:
        return
    else:
        wipe_count = _wipe_cluster_boot_disks_troshkad(
            s, host, project_id, topology, cluster_key, vms
        )
    _append_restart_install_log_breadcrumb(
        project_id,
        cluster_key,
        f"boot disk wipe complete ({wipe_count} disk(s))",
    )


def restart_ocp_cluster_install(project_id: str, cluster_key: str) -> None:
    """Restart a failed ops-pod OCP install for one cluster."""
    from app.core.database import SessionLocal
    from app.models.host import Host
    from app.models.project import Project
    from app.services.ocp.ops_pod_install import PHASE_FAILED

    s = SessionLocal()
    try:
        project = s.query(Project).filter_by(id=project_id).first()
        if not project:
            raise RuntimeError("Project not found")
        host = s.query(Host).filter_by(id=project.host_id).first()
        topology = project.deployed_topology or project.topology or {}
        err = validate_restart_ocp_cluster_install(project, host, topology, cluster_key)
        if err:
            raise RuntimeError(err)
        cluster = _cluster_for_key(topology, cluster_key)
        if not cluster:
            raise RuntimeError(f"Cluster {cluster_key} not found")
        if not host:
            raise RuntimeError(_PROJECT_HAS_NO_HOST)

        post_boot = bool(
            (
                get_progress(f"ocp-restart-post-boot:{project_id}:{cluster_key}") or {}
            ).get("post_boot")
        )
        delete_progress(f"ocp-restart-post-boot:{project_id}:{cluster_key}")
        _wait_ops_monitor_idle(project_id)
        _truncate_ops_pod_cluster_install_logs(host, project_id, [cluster_key])
        if post_boot:
            _eject_cluster_bmc_media(host, project_id, topology, cluster)
        if host.host_type == "kubevirt-cluster":
            _cancel_ops_pod_install_kubevirt(host, project_id)
        else:
            _cancel_ops_pod_install_troshkad(host, project_id)
        if post_boot:
            _restart_cluster_post_boot_cleanup(s, host, project_id, topology, cluster)
        pod_clusters = _clusters_for_ops_pod_restart(
            topology,
            project.deployed_topology or topology,
            cluster_key,
            project_id,
        )
        if not pod_clusters:
            raise RuntimeError(f"No installable clusters for restart of {cluster_key}")
        vni_map = dict(project.vni_map or {})
        _deploy_ops_pod(
            s,
            host,
            project_id,
            project,
            topology,
            vni_map,
            clusters=pod_clusters,
            log_cache_keys_to_clear=[cluster_key],
            fresh_install_log=True,
        )
        logger.info(
            "Restart %s: relaunched ops pod install for cluster %s (post_boot=%s)",
            project_id[:8],
            cluster_key,
            post_boot,
        )
    except Exception as exc:
        elapsed_base = _project_deploy_start_epoch(project_id) or _time.time()
        elapsed_now = int(_time.time() - elapsed_base)
        _append_restart_install_log_breadcrumb(
            project_id, cluster_key, f"restart failed: {exc}"
        )
        _finalize_cluster_ocp_status(project_id, cluster_key, PHASE_FAILED, elapsed_now)
        _sync_project_ocp_status_from_clusters(project_id, elapsed_now)
        raise
    finally:
        _clear_ocp_install_restart_marker(project_id, cluster_key)
        s.close()


def restart_ocp_cluster_install_async(project_id: str, cluster_key: str) -> None:
    """RQ entrypoint for :func:`restart_ocp_cluster_install`."""
    restart_ocp_cluster_install(project_id, cluster_key)


def validate_cancel_ocp_cluster_install(
    project, host, topology: dict, cluster_key: str
) -> str | None:
    """Return an error message when cancel is not allowed, else None."""
    import re

    from app.services.template_loader import ocp_install_via

    if project.state not in {"active", "stopped"}:
        return f"Project is {project.state}, cannot cancel install"
    if ocp_install_via(topology) != "pod":
        return "Cancel install is only supported for pod-based installs"
    if not host:
        return _PROJECT_HAS_NO_HOST
    cluster = _cluster_for_key(topology, cluster_key)
    if not cluster:
        return f"Cluster {cluster_key} not found"
    if not _cluster_install_on_deploy(cluster):
        return "Cluster is not configured for install on deploy"
    if _ops_pod_cluster_complete(project.id, cluster):
        return _CLUSTER_INSTALL_ALREADY_COMPLETED
    deployed = project.deployed_topology or topology
    if _cluster_ocp_install_status(deployed, cluster_key) == "ready":
        return _CLUSTER_INSTALL_ALREADY_COMPLETED
    log = _cluster_install_log_text(host, project.id, topology, cluster_key)
    if re.search(_RECERT_MARKER_RE, log, re.IGNORECASE):
        return "Cannot cancel a recert install"
    status = _cluster_ocp_install_status(deployed, cluster_key)
    if status == "error":
        return "Cluster install is not running"
    return None


def _finalize_cancelled_cluster_installs(
    project_id: str, deployed: dict, cluster_key: str, elapsed_now: int
) -> list[str]:
    """Mark requested + in-flight clusters failed; return affected keys."""
    from app.services.ocp.ops_pod_install import PHASE_FAILED

    affected_keys: list[str] = []
    for cluster in deployed.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        status = cluster.get("ocpInstallStatus")
        if (key == cluster_key or status == "monitoring") and status != "ready":
            affected_keys.append(key)
            _finalize_cluster_ocp_status(project_id, key, PHASE_FAILED, elapsed_now)
    if cluster_key not in affected_keys:
        _finalize_cluster_ocp_status(project_id, cluster_key, PHASE_FAILED, elapsed_now)
        affected_keys.append(cluster_key)
    return affected_keys


def cancel_ocp_cluster_install(project_id: str, cluster_key: str) -> None:
    """Stop an in-flight ops-pod OCP install and mark the cluster as failed."""
    from app.core.database import SessionLocal
    from app.models.host import Host
    from app.models.project import Project
    from app.services.ocp.ops_pod_install import PHASE_FAILED, ops_pod_install_progress

    s = SessionLocal()
    try:
        project = s.query(Project).filter_by(id=project_id).first()
        if not project:
            raise RuntimeError("Project not found")
        host = s.query(Host).filter_by(id=project.host_id).first()
        topology = project.deployed_topology or project.topology or {}
        err = validate_cancel_ocp_cluster_install(project, host, topology, cluster_key)
        if err:
            raise RuntimeError(err)

        # Delete the ops pod first so openshift-install stops appending to
        # install.log immediately; waiting on the monitor lock first allowed
        # ~90s of live log growth while cancel appeared stuck.
        if host and host.host_type == "kubevirt-cluster":
            _cancel_ops_pod_install_kubevirt(host, project_id)
        elif host:
            _cancel_ops_pod_install_troshkad(host, project_id)
        _wait_ops_monitor_idle(project_id, timeout=5)
        _release_ops_monitor_lock(project_id)

        elapsed_base = _project_deploy_start_epoch(project_id) or _time.time()
        elapsed_now = int(_time.time() - elapsed_base)
        deployed = project.deployed_topology or topology
        affected_keys = _finalize_cancelled_cluster_installs(
            project_id, deployed, cluster_key, elapsed_now
        )
        _sync_project_ocp_status_from_clusters(project_id, elapsed_now)
        progress = ops_pod_install_progress(dict.fromkeys(affected_keys, PHASE_FAILED))
        _publish_ops_pod_progress(project_id, progress)
        logger.info(
            "Cancel %s: stopped ops pod install for cluster %s",
            project_id[:8],
            cluster_key,
        )
    finally:
        _clear_ocp_install_cancel_marker(project_id, cluster_key)
        s.close()


def cancel_ocp_cluster_install_async(project_id: str, cluster_key: str) -> None:
    """RQ entrypoint for :func:`cancel_ocp_cluster_install`."""
    cancel_ocp_cluster_install(project_id, cluster_key)


def _ops_pod_overall_to_ocp_status(overall: str) -> str | None:
    """Map a terminal ops-pod install phase to the project ``ocp_status`` vocab.

    Pod (bastionless) projects have no ocpMonitor VM node, so the bastion-path
    ``maybe_start_ocp_health_monitor`` gate never fires; the ops-pod install
    monitor must drive the SAME ``ocp_status`` fields the UI reads. This mirrors
    the bastion VM monitor's terminal vocabulary: ``complete`` -> ``ready``
    (success), ``failed``/``timeout`` -> ``error`` (failure). ``cancelled`` is a
    user action, not an install outcome, so it returns None (ocp_status left
    untouched — the destroy path handles project teardown).
    """
    if overall == "complete":
        return "ready"
    if overall in ("failed", "timeout"):
        return "error"
    return None


def _project_deploy_start_epoch(project_id: str) -> float | None:
    """``deploy_started_at`` as epoch seconds — the SAME baseline the frontend
    timer counts from — or None. Used so the frozen ``ocp_install_elapsed`` matches
    the live timer instead of jumping backward when it takes over (the monitor
    starts minutes after deploy_started_at, once the VMs have booted)."""
    from app.core.database import SessionLocal
    from app.models.project import Project

    try:
        db = SessionLocal()
        p = db.query(Project).filter_by(id=project_id).first()
        ts = p.deploy_started_at if p else None
        db.close()
        return ts.timestamp() if ts else None
    except Exception:
        return None


def _apply_cluster_ocp_install_status(
    topology: dict, cluster_key: str, status: str, elapsed_secs: int | None = None
) -> bool:
    """Stamp ``ocpInstallStatus`` (and optional elapsed) on one cluster entry."""
    changed = False
    for cluster in topology.get("clusters") or []:
        key = str(cluster.get("id") or cluster.get("name") or "")
        if key != cluster_key:
            continue
        if cluster.get("ocpInstallStatus") != status:
            cluster["ocpInstallStatus"] = status
            changed = True
        if elapsed_secs is not None and status == "ready":
            if cluster.get("ocpInstallElapsed") != elapsed_secs:
                cluster["ocpInstallElapsed"] = elapsed_secs
                changed = True
        break
    return changed


def _aggregate_cluster_ocp_status(statuses: list[str]) -> str:
    """Pick project-level ocp_status from per-cluster install statuses."""
    if any(s == "monitoring" for s in statuses):
        return "monitoring"
    if any(s == "ready" for s in statuses):
        return "ready"
    return "error"


def _sync_project_ocp_status_from_clusters(project_id: str, elapsed_secs: int) -> None:
    """Derive project ``ocp_status`` from per-cluster ``ocpInstallStatus`` values.

    Clusters are independent: a sibling failure must not mark the whole project
    ``error`` when another cluster already reached ``ready``.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project

    db = SessionLocal()
    try:
        project = db.query(Project).filter_by(id=project_id).first()
        if not project:
            return
        statuses = [
            c.get("ocpInstallStatus")
            for c in (project.deployed_topology or project.topology or {}).get(
                "clusters"
            )
            or []
            if c.get("ocpInstallStatus")
        ]
        if not statuses:
            return
        project.ocp_status = _aggregate_cluster_ocp_status(statuses)
        if project.ocp_status in ("ready", "error"):
            project.ocp_install_elapsed = elapsed_secs
        db.commit()
    except Exception:
        logger.exception(
            "Failed to sync project ocp_status from clusters for %s", project_id[:8]
        )
    finally:
        db.close()


def _finalize_cluster_ocp_status(
    project_id: str, cluster_key: str, phase: str, elapsed_secs: int
) -> None:
    """Persist per-cluster install outcome on deployed_topology."""
    from app.core.database import SessionLocal
    from app.models.project import Project
    from app.services.ocp.ops_pod_install import cluster_phase_to_ocp_status
    from app.services.ws_pubsub import notify_project

    status = cluster_phase_to_ocp_status(phase)
    if not status:
        return
    db = SessionLocal()
    try:
        project = db.query(Project).filter_by(id=project_id).first()
        if not project:
            return
        changed = False
        for topo_attr in ("topology", "deployed_topology"):
            topo = getattr(project, topo_attr)
            if not topo:
                continue
            topo_copy = copy.deepcopy(topo)
            elapsed = elapsed_secs if status == "ready" else None
            if _apply_cluster_ocp_install_status(
                topo_copy, cluster_key, status, elapsed
            ):
                setattr(project, topo_attr, topo_copy)
                changed = True
        if changed:
            db.commit()
            _sync_project_ocp_status_from_clusters(project_id, elapsed_secs)
            # Push so the canvas status button / redeploy gate leave "monitoring"
            # without requiring a full page reload.
            db.refresh(project)
            notify_project(
                project_id,
                {
                    "type": "topology-update",
                    "topology": project.topology,
                    "deployed_topology": project.deployed_topology,
                },
            )
    except Exception:
        logger.exception(
            "Failed to finalize cluster %s ocp status for %s",
            cluster_key,
            project_id[:8],
        )
    finally:
        db.close()


def _finalize_ops_pod_ocp_status(
    project_id: str, overall: str, elapsed_secs: int
) -> None:
    """Persist ``ocp_status``/``ocp_install_elapsed`` for a terminal pod install.

    So the existing OCP-status UI reflects a bastionless install's outcome; a
    non-outcome phase (e.g. ``cancelled``) is a no-op. Prefer
    :func:`_finalize_cluster_ocp_status` for per-cluster updates; this remains
    for timeout/cancel fallbacks.
    """
    status = _ops_pod_overall_to_ocp_status(overall)
    if status:
        _ocp_update_status(project_id, status, elapsed_secs)


def _ops_pod_harvest_and_finalize(
    project_id: str,
    host,
    clusters: list[dict],
    per_cluster: dict,
    progress: dict,
    workdir: str,
    elapsed_now: int,
    harvested_creds: set[str],
    finalized_clusters: set[str],
) -> None:
    """Harvest creds and finalize terminal clusters for one monitor poll."""
    from app.services.ocp.ops_pod_install import (
        PHASE_COMPLETE,
        PHASE_FAILED,
        cluster_install_complete_in_log,
    )
    from app.services.ocp.ops_pod_install import (
        _cluster_key as _ops_cluster_key,
    )

    for cluster in clusters:
        key = _ops_cluster_key(cluster)
        log = per_cluster.get(key, "")
        if key not in harvested_creds and cluster_install_complete_in_log(log, key):
            try:
                stored = _store_ops_pod_creds(host, project_id, [cluster], workdir)
                harvested_creds.update(stored or set())
            except Exception:
                logger.exception(
                    "Ops pod %s: cred harvest for %s failed",
                    project_id[:8],
                    key,
                )
        phase = progress["clusters"].get(key)
        if key not in finalized_clusters and phase in (PHASE_COMPLETE, PHASE_FAILED):
            _finalize_cluster_ocp_status(project_id, key, phase, elapsed_now)
            finalized_clusters.add(key)


def _ops_pod_on_install_done(
    project_id: str, host, cluster_keys: list[str], progress: dict, elapsed_now: int
) -> str:
    """Handle monitor completion: reap on full success, enqueue workloads, release lock."""
    from app.services.ocp.ops_pod_install import PHASE_COMPLETE

    _sync_project_ocp_status_from_clusters(project_id, elapsed_now)
    all_complete = all(
        progress["clusters"].get(key) == PHASE_COMPLETE for key in cluster_keys
    )
    if all_complete:
        try:
            _cancel_ops_pod_install(host, project_id, cluster_keys)
            logger.info("Ops pod %s: reaped after successful install", project_id[:8])
        except Exception:
            logger.exception("Ops pod %s: reap after install failed", project_id[:8])
        _persist_control_plane_usable_milestone(project_id, elapsed_now)
        try:
            from app.services.workloads.template_workloads import (
                maybe_enqueue_template_workloads,
            )

            maybe_enqueue_template_workloads(project_id)
        except Exception:
            logger.exception(
                "Ops pod %s: template workload enqueue failed",
                project_id[:8],
            )
    _release_ops_monitor_lock(project_id)
    return progress["overall"]


# States in which a project's VMs are off (or going off). OCP monitors stand
# down for these; transient deploy states (``deploying``/``starting``/
# ``reconfiguring``) are NOT included because the install monitor is enqueued at
# the tail of a deploy, before ``state`` flips to ``active``.
_OCP_MONITOR_OFF_STATES = frozenset(
    {"stopped", "stopping", "deleting", "deleted", "cleanup_pending"}
)


def _monitor_owner_off(project_id: str) -> bool:
    """True when the owning project exists and its compute is off.

    Long-lived OCP monitors (install-log tailers and post-install health probes)
    must stand down once the user stops or deletes the project: the cluster VMs
    are powered off, so continued polling can only produce connection errors and
    stale progress. A *missing* row is treated as "not off" so a transient or
    absent read can never silently abandon a live monitor — destroy/undeploy
    paths cancel explicitly via :func:`_is_deploy_cancelled` and the dead-pod
    guards, and any genuinely stranded install is re-attached by the periodic
    active-project scan once it is started again.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project

    db = SessionLocal()
    try:
        state = db.query(Project.state).filter(Project.id == project_id).scalar()
    except Exception:
        logger.exception("OCP monitor %s: project state check failed", project_id[:8])
        return False
    finally:
        db.close()
    return state in _OCP_MONITOR_OFF_STATES


def _ops_pod_monitor_sleep(project_id: str, poll_interval: int) -> str | None:
    """Sleep up to poll_interval seconds; return 'superseded' if exit requested."""
    import time as _t

    for _ in range(poll_interval):
        if _ops_monitor_exit_requested(project_id):
            _clear_ops_monitor_exit_request(project_id)
            _release_ops_monitor_lock(project_id)
            return "superseded"
        _t.sleep(1)
    return None


def _ops_pod_monitor_timeout(
    project_id: str,
    clusters: list[dict],
    finalized_clusters: set[str],
    elapsed_base: float,
) -> str:
    """Finalize unfinished clusters as failed after the monitor deadline."""
    import time as _t

    from app.services.ocp.ops_pod_install import PHASE_FAILED
    from app.services.ocp.ops_pod_install import (
        _cluster_key as _ops_cluster_key,
    )

    logger.warning("Ops pod %s: install monitor timed out", project_id[:8])
    elapsed_now = int(_t.time() - elapsed_base)
    for cluster in clusters:
        key = _ops_cluster_key(cluster)
        if key in finalized_clusters:
            continue
        _finalize_cluster_ocp_status(project_id, key, PHASE_FAILED, elapsed_now)
    _sync_project_ocp_status_from_clusters(project_id, elapsed_now)
    _release_ops_monitor_lock(project_id)
    return "timeout"


def _ops_pod_monitor_precheck(
    project_id: str, host, cluster_keys: list[str], elapsed_base: float
) -> str | None:
    """Handle supersede/stop/cancel/heal before a monitor poll.

    Returns a terminal status (``superseded``/``stopped``/``cancelled``/failed),
    ``"reschedule"`` when the pod was rescheduled, or None to keep polling.

    Special return ``"reschedule"`` means the pod was rescheduled — caller should
    reset the dead-poll counter and continue.
    """
    import time as _t

    if _ops_monitor_exit_requested(project_id):
        _clear_ops_monitor_exit_request(project_id)
        _release_ops_monitor_lock(project_id)
        return "superseded"
    if _monitor_owner_off(project_id):
        # Stand down without halting the ops pod: stopping a project is not a
        # cancel. ``ocp_status`` stays "monitoring" and the next start re-runs
        # the active-project scan, which re-attaches this idempotent monitor.
        logger.info(
            "Ops pod monitor %s: project no longer active — standing down",
            project_id[:8],
        )
        _release_ops_monitor_lock(project_id)
        return "stopped"
    if _is_deploy_cancelled(project_id):
        _cancel_ops_pod_install(host, project_id, cluster_keys)
        _release_ops_monitor_lock(project_id)
        return "cancelled"
    heal = _maybe_heal_stuck_ops_pod(host, project_id)
    if heal.get("action") == "exhausted":
        return _fail_ops_pod_install_stuck(
            project_id,
            host,
            cluster_keys,
            heal.get("message") or "ops pod sandbox stuck after reschedule attempts",
            int(_t.time() - elapsed_base),
        )
    if heal.get("action") == "reschedule":
        return "reschedule"
    return None


def _project_install_is_manual(project_id: str) -> bool:
    """True when this project's OCP install is hand-run (``install_via=manual``).

    Manual installs have neither an ops pod nor a bastion-driven install.log, so
    an attached monitor can only observe nothing and eventually mark the project
    ``error`` while the cluster is installing fine by hand. Conservative on read
    failure: returning False keeps a real install monitored.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project
    from app.services.template_loader import is_manual_install

    db = SessionLocal()
    try:
        row = (
            db.query(Project.deployed_topology, Project.topology)
            .filter(Project.id == project_id)
            .first()
        )
    except Exception:
        logger.exception("OCP monitor %s: install_via check failed", project_id[:8])
        return False
    finally:
        db.close()
    if row is None:
        return False
    deployed, topo = row
    return is_manual_install(deployed or topo or {})


def _monitor_ops_pod_install(
    project_id: str,
    host,
    clusters: list[dict],
    container_name: str | None = None,
    workdir: str | None = None,
    poll_interval: int = 15,
    timeout: int = 7200,
) -> str:
    """[LIVE-ENV loop] Poll per-cluster install.log and stream install progress.

    Loops until every cluster reaches a terminal phase (``complete``/``failed``),
    the project is cancelled, the project leaves ``active`` (stopped/paused/
    deleted), or ``timeout`` elapses. Each iteration reads the live logs, maps
    them to phases via :func:`ops_pod_install_progress`, and publishes the
    aggregate + per-cluster status. On cancellation it destroys the ops pod (via
    :func:`_cancel_ops_pod_install`, which actually halts the in-pod install) and
    marks the status cancelled; on a project stop it merely stands down and
    leaves the status for the next start to re-attach. Returns the terminal
    overall phase (``complete``/``failed``/``cancelled``/``stopped``/``timeout``).
    """
    import time as _t

    if _project_install_is_manual(project_id):
        logger.info(
            "OCP monitor %s: install_via=manual — not monitoring",
            project_id[:8],
        )
        _release_ops_monitor_lock(project_id)
        return "stopped"

    from app.services.ocp.ops_pod_install import (
        _cluster_key as _ops_cluster_key,
    )
    from app.services.ocp.ops_pod_install import (
        inject_dead_pod_failures,
        ops_pod_install_progress,
    )
    from app.services.ocp.ops_pod_scaffold import OPS_POD_WORKDIR

    workdir = workdir or OPS_POD_WORKDIR
    container_name = container_name or _ops_pod_container_name(project_id)
    cluster_keys = [_ops_cluster_key(c) for c in clusters]
    start = _t.time()
    deadline = start + timeout
    # Recert resets at ops-pod start (ocpInstallStartedAt / monitor); fresh
    # installs keep deploy_started_at so the timer covers VM boot.
    elapsed_base = _ops_pod_elapsed_base(project_id, clusters, start)
    dead_count = 0
    finalized_clusters: set[str] = set()
    harvested_creds: set[str] = set()
    origin_observer_at = 0.0

    while _t.time() < deadline:
        _refresh_ops_monitor_lock(project_id)
        origin_observer_at = _schedule_install_origin_observer(
            project_id, origin_observer_at, _t.monotonic()
        )
        early = _ops_pod_monitor_precheck(project_id, host, cluster_keys, elapsed_base)
        if early is not None:
            if early == "reschedule":
                dead_count = 0
            else:
                return early
        per_cluster = cache_ops_pod_logs(
            project_id,
            _read_ops_pod_cluster_logs(
                host, container_name, cluster_keys, workdir, project_id
            ),
        )
        dead_count = _next_ops_pod_dead_count(
            dead_count, _ops_pod_running(host, container_name, project_id)
        )
        per_cluster = inject_dead_pod_failures(
            per_cluster, pod_running=dead_count < _OPS_POD_DEAD_POLLS
        )
        progress = ops_pod_install_progress(per_cluster)
        if progress["overall"] == "failed":
            from app.services.ocp.ops_pod_install import install_failure_detail

            failed_key = progress["failed"][0]
            progress["failure_detail"] = install_failure_detail(
                per_cluster.get(failed_key, "")
            )
        _publish_ops_pod_progress(project_id, progress)
        elapsed_now = int(_t.time() - elapsed_base)
        _ops_pod_harvest_and_finalize(
            project_id,
            host,
            clusters,
            per_cluster,
            progress,
            workdir,
            elapsed_now,
            harvested_creds,
            finalized_clusters,
        )
        _check_control_plane_usable_milestone(
            project_id, per_cluster, cluster_keys, elapsed_now
        )
        _check_deferred_workers_joined(project_id, per_cluster, clusters)
        if progress["done"]:
            return _ops_pod_on_install_done(
                project_id, host, cluster_keys, progress, elapsed_now
            )
        early = _ops_pod_monitor_sleep(project_id, poll_interval)
        if early:
            return early

    return _ops_pod_monitor_timeout(
        project_id, clusters, finalized_clusters, elapsed_base
    )


_ORIGIN_OBSERVER_INTERVAL_SECS = 60


def _schedule_install_origin_observer(
    project_id: str, last: float, now: float
) -> float:
    """Acknowledge origin checkpoints raised *during* the OCP install.

    The operator gates destructive boot steps (patching VM boot order deletes
    the running VMI) behind a signed checkpoint that only the backend can
    issue. ``schedule()`` is otherwise only called when the KubeVirt deploy
    returns or quota enforcement runs — both long before the agent ISO boots —
    so the request sat unacknowledged, ``boot`` was rejected with
    ``origin_checkpoint_pending``, and installs failed with a generic error.
    """
    if now - last < _ORIGIN_OBSERVER_INTERVAL_SECS:
        return last
    try:
        from app.services.native_origin_checkpoints import schedule

        schedule(project_id)
    except Exception:  # custody bookkeeping must never break the install monitor
        logger.debug(
            "origin checkpoint schedule failed for %s", project_id[:8], exc_info=True
        )
    return now


def _ops_pod_logs_show_terminal_failure(host, project_id: str, clusters: list) -> bool:
    """True when a live install.log already has a fatal Troshka/installer marker.

    Used by :func:`_resume_one_ops_pod_monitor` so a genuine failure (ops pod
    held for log inspection) is not flipped error→monitoring on every periodic
    scan — that flap disables Republish and makes the canvas bounce Deploying.
    """
    from app.services.ocp.ops_pod_install import (
        PHASE_FAILED,
        _phase_from_input,
    )
    from app.services.ocp.ops_pod_install import (
        _cluster_key as _ops_cluster_key,
    )
    from app.services.ocp.ops_pod_scaffold import OPS_POD_WORKDIR

    keys = [_ops_cluster_key(c) for c in clusters]
    logs = _read_ops_pod_cluster_logs(
        host,
        _ops_pod_container_name(project_id),
        keys,
        OPS_POD_WORKDIR,
        project_id,
    )
    return any(_phase_from_input(log or "") == PHASE_FAILED for log in logs.values())


def _all_ops_clusters_error(topo: dict) -> bool:
    statuses = [
        c.get("ocpInstallStatus")
        for c in (topo.get("clusters") or [])
        if c.get("ocpInstallStatus")
    ]
    return bool(statuses) and all(s == "error" for s in statuses)


def _ops_pod_resume_should_abort(
    db, p, clusters, all_clusters_error, pod_alive, log_failed
) -> bool:
    """True when the scan must leave the project error and not start a monitor."""
    if all_clusters_error and (not pod_alive or log_failed):
        if p.ocp_status != "error":
            p.ocp_status = "error"
            db.commit()
        return True
    if p.ocp_status == "error" or all_clusters_error:
        if not pod_alive or log_failed:
            return True
        logger.info(
            "Auto-recovering ops-pod monitor for errored project %s (pod alive)",
            p.id[:8],
        )
        p.ocp_status = "monitoring"
        _stamp_fresh_install_clusters_monitoring(p, clusters)
        db.commit()
        return False
    logger.info("Resuming ops-pod install monitor for %s", p.id[:8])
    return False


def _resume_one_ops_pod_monitor(db, p) -> None:
    """Re-attach the ops-pod monitor for one stranded project (see
    :func:`resume_ops_pod_monitors`).

    ``monitoring`` projects resume unconditionally. An ``error`` project only
    recovers if its ops pod is STILL alive and the install log has not already
    recorded a terminal failure — a false failure (e.g. flagged during a slow
    pod start, empty/partial logs) self-heals by flipping back to ``monitoring``
    and re-attaching the idempotent monitor. A genuine failure (pod gone, or
    pod held with ``] install failed`` / fatal markers in the log) is left
    ``error`` so periodic scans cannot flap the UI.
    """
    from app.models.host import Host
    from app.services.template_loader import ocp_install_via

    topo = p.deployed_topology or p.topology or {}
    if ocp_install_via(topo) != "pod" or not p.host_id:
        return
    clusters = _clusters_for_ocp_install(_ocp_clusters(topo))
    if not clusters:
        return
    host = db.query(Host).filter_by(id=p.host_id).first()
    if not host:
        return

    # Per-cluster error is terminal only when the ops pod is gone or the live
    # log already has a fatal breadcrumb. A stale error stamp (manual fail, or
    # canvas autosave after rebuild) with a healthy running install must heal
    # — otherwise Status & Log stays ERROR while wait-for is still progressing.
    pod_alive = _ops_pod_running(host, _ops_pod_container_name(p.id), p.id)
    log_failed = (
        _ops_pod_logs_show_terminal_failure(host, p.id, clusters)
        if pod_alive
        else False
    )
    if _ops_pod_resume_should_abort(
        db,
        p,
        clusters,
        _all_ops_clusters_error(topo),
        pod_alive,
        log_failed,
    ):
        return
    _start_ops_pod_install_monitor(host, p.id, clusters)


def resume_ops_pod_monitors() -> None:
    """[worker startup + periodic scan] Re-attach stranded pod install monitors.

    Covers two cases: a project stuck at ocp_status='monitoring' (a prior worker
    died mid-install, leaving no finalize/harvest/reap), and a project stuck at
    'error' whose ops pod is still alive (a false failure — e.g. dead-detection
    fired during a slow pod start; see :func:`_resume_one_ops_pod_monitor`). The
    per-project lock (:func:`_acquire_ops_monitor_lock`) means only one worker
    actually starts each monitor even with several worker processes. The monitor
    is idempotent: it re-reads the log and, if the install already completed (the
    ops pod holds after success), finalizes to ready, harvests creds, and reaps.

    Only ``active`` projects are resumed. A stopped project stands its monitor
    down (:func:`_monitor_owner_off`) and is intentionally left at
    ``ocp_status='monitoring'``; starting it again makes it eligible here, so a
    worker death during that window still self-heals instead of stranding it.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project
    from app.services.template_loader import is_manual_install

    db = SessionLocal()
    try:
        stuck = (
            db.query(Project)
            .filter(Project.ocp_status.in_(["monitoring", "error"]))
            .filter(Project.state == "active")
            .all()
        )
        for p in stuck:
            # Only ops-pod installs are monitored. A bastion (manual) install has
            # no ops pod to read, so a monitor re-attached here can only poll
            # nothing and eventually flip the project to ``error`` even though
            # the cluster is installing fine by hand. Clear that stale state and
            # leave the project alone.
            topo = p.deployed_topology or p.topology or {}
            if is_manual_install(topo):
                if p.ocp_status is not None:
                    logger.info(
                        "OCP monitor %s: clearing status %s (install_via=manual)",
                        p.id[:8],
                        p.ocp_status,
                    )
                p.ocp_status = None
                p.ocp_status_detail = None
                p.ocp_install_elapsed = None
                p.ocp_monitor_started_at = None
                continue
            _resume_one_ops_pod_monitor(db, p)
        db.commit()
    except Exception:
        logger.exception("resume_ops_pod_monitors failed")
    finally:
        db.close()


def _sync_deployed_container_node(project, container_id: str, topo: dict) -> None:
    """Update the deployed_topology's container node (+ showroom meta) to match
    the current topology after a container redeploy, so the canvas snapshot
    reflects the newly-applied config (e.g. a changed showroom content_repo)."""
    deployed = copy.deepcopy(project.deployed_topology or {})
    cur_node = next(
        (n for n in topo.get("nodes", []) if n.get("id") == container_id), None
    )
    if not cur_node:
        return
    replaced = False
    for i, node in enumerate(deployed.get("nodes", [])):
        if node.get("id") == container_id:
            deployed["nodes"][i] = copy.deepcopy(cur_node)
            replaced = True
            break
    if replaced and "showroom" in topo:
        deployed["showroom"] = copy.deepcopy(topo["showroom"])
    if replaced:
        project.deployed_topology = deployed


def _redeploy_container_troshkad(
    db, host, project, project_id, container_id, topo, ctr
):
    """Destroy + recreate a container/pod on a troshkad host."""
    pool = _get_host_pool(host, db)
    vni_map = project.vni_map or {}
    _destroy_container(host, project_id, ctr, topo, pool)
    if ctr.get("is_pod"):
        _create_and_start_pod(host, project_id, ctr, topo, vni_map, pool)
    else:
        _create_and_start_container(host, project_id, ctr, topo, vni_map, pool)
        _sync_deployed_container_node(project, container_id, topo)


def _run_container_redeploy(db, host, project, project_id, container_id, topo, ctr):
    """Destroy+recreate on kubevirt or troshkad after the node has been located."""
    name = ctr.get("name", "container")
    set_progress(
        f"redeploy-container:{project_id}:{container_id}",
        {"step": "redeploy", "detail": f"Recreating {name}..."},
    )
    if host.host_type == "kubevirt-cluster":
        from app.services.kubevirt_reconfigure import redeploy_container_kubevirt_bg

        redeploy_container_kubevirt_bg(
            db, host, project, project_id, container_id, topo
        )
    else:
        _redeploy_container_troshkad(
            db, host, project, project_id, container_id, topo, ctr
        )
    db.commit()
    notify_project(
        project_id,
        {"type": "container-redeployed", "containerId": container_id},
    )
    logger.info(
        "Redeploy container %s/%s: complete%s",
        project_id[:8],
        container_id[:8],
        " (kubevirt)" if host.host_type == "kubevirt-cluster" else "",
    )


@quota_operations.unsupported_job
def redeploy_container_bg(project_id: str, container_id: str) -> None:
    """Redeploy a single container/pod node: destroy then recreate so its init
    containers re-run (re-clone content_repo/ref and rebuild). VMs are left
    untouched. Used e.g. to pull updated showroom content after the repo changes.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project
    from app.services.deploy_topology import _extract_containers, _is_showroom_node

    prog_key = f"redeploy-container:{project_id}:{container_id}"
    db = SessionLocal()
    try:
        project = db.query(Project).filter_by(id=project_id).first()
        if not project:
            return
        host = (
            db.query(Host).filter_by(id=project.host_id).first()
            if project.host_id
            else None
        )
        topo = copy.deepcopy(project.topology or {})
        from app.services.showroom_scaffold import SHOWROOM_ACCESS_TOKEN_KEY

        existing_token = str(
            (project.deployed_topology or {}).get(SHOWROOM_ACCESS_TOKEN_KEY) or ""
        ).strip()
        _refresh_showroom_spec(topo, project_id, access_token=existing_token or None)
        if any(
            _is_showroom_node(n) and n.get("id") == container_id
            for n in topo.get("nodes", [])
        ):
            _recreate_showroom_app_proxy(db, host, project, project_id, topo)
        ctr = next(
            (c for c in _extract_containers(topo) if c["node_id"] == container_id), None
        )
        if not host or not ctr:
            set_progress(
                prog_key,
                {"step": "error", "detail": "Container or host not found"},
            )
            return
        _run_container_redeploy(db, host, project, project_id, container_id, topo, ctr)
    except Exception as e:  # noqa: BLE001 - report failure via progress
        logger.exception(
            "Redeploy container %s/%s failed", project_id[:8], container_id[:8]
        )
        try:
            set_progress(prog_key, {"step": "error", "detail": str(e)})
        except Exception:
            pass
    finally:
        delete_progress(prog_key)
        db.close()


# ---------------------------------------------------------------------------
# KubeVirt native deploy helpers (extracted to reduce cognitive complexity)
# ---------------------------------------------------------------------------


def _setup_kubevirt_s3_clients():
    """Set up primary and central S3 clients for KubeVirt deploy."""
    from app.services.s3_storage import (
        _get_readonly_s3_config,
        _get_s3_config,
        owner_params,
    )

    s3_config = _get_s3_config()
    central_s3_config = _get_readonly_s3_config()

    s3_client = boto3.client(
        "s3",
        region_name=s3_config.get("region", "us-east-1"),
        aws_access_key_id=s3_config.get("access_key_id", ""),
        aws_secret_access_key=s3_config.get("secret_access_key", ""),
        endpoint_url=s3_config.get("endpoint_url") or None,
    )
    bucket = s3_config.get("bucket", "troshka-images")
    s3_op = owner_params(s3_config)

    central_s3_client = None
    central_bucket = ""
    central_op: dict = {}
    if central_s3_config:
        central_s3_client = boto3.client(
            "s3",
            region_name=central_s3_config.get("region", "us-east-1"),
            aws_access_key_id=central_s3_config.get("access_key_id", ""),
            aws_secret_access_key=central_s3_config.get("secret_access_key", ""),
            endpoint_url=central_s3_config.get("endpoint_url") or None,
        )
        central_bucket = central_s3_config.get("bucket", "")
        central_op = owner_params(central_s3_config)

    return (
        s3_config,
        central_s3_config,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    )


def _check_central_source(
    s3_path, s3_client, bucket, s3_op, central_s3_client, central_bucket, central_op
):
    """Check if a disk exists in primary S3; if not, check central S3."""
    if not central_s3_client:
        return False
    try:
        s3_client.head_object(Bucket=bucket, Key=s3_path, **s3_op)
        return False
    except Exception:
        try:
            central_s3_client.head_object(
                Bucket=central_bucket, Key=s3_path, **central_op
            )
            return True
        except Exception:
            return False


def _disk_size_bytes_fallback(disk) -> int:
    """Prefer qcow2 virtual size, else raw file size."""
    return disk.virtual_size_bytes or disk.size_bytes or 0


def _library_disk_virtual_size_bytes(db, lib_item, s3_path: str) -> int:
    """Return qcow2 virtual size for a library disk (bytes), or 0 if unknown."""
    from sqlalchemy import select

    from app.models.library import LibraryItemDisk

    disks = list(
        db.scalars(select(LibraryItemDisk).filter_by(library_item_id=lib_item.id)).all()
    )
    for disk in disks:
        if s3_path and disk.s3_key != s3_path:
            continue
        size = _disk_size_bytes_fallback(disk)
        if size:
            return size
    if len(disks) == 1:
        size = _disk_size_bytes_fallback(disks[0])
        if size:
            return size

    max_gb = 0
    for disk in (lib_item.vm_config or {}).get("disks", []):
        size = disk.get("size") or disk.get("size_gb") or 0
        max_gb = max(max_gb, int(size))
    if max_gb:
        return max_gb * 1073741824
    # ISOs and other single-file items have no LibraryItemDisk rows or vm_config
    # disks, but the LibraryItem itself records the real file size.
    return getattr(lib_item, "size_bytes", 0) or 0


def library_item_deploy_size_gb(lib_item, db=None) -> int:
    """Size in GB for deploy/PVC sizing — virtual disk size, not sparse file size."""
    import math

    virtual_bytes = 0
    if db is not None:
        virtual_bytes = _library_disk_virtual_size_bytes(
            db, lib_item, lib_item.s3_key or ""
        )
    elif lib_item.item_disks:
        virtual_bytes = max(
            (_disk_size_bytes_fallback(d) for d in lib_item.item_disks), default=0
        )
    if not virtual_bytes:
        for disk in (lib_item.vm_config or {}).get("disks", []):
            size = disk.get("size") or disk.get("size_gb") or 0
            virtual_bytes = max(virtual_bytes, int(size) * 1073741824)
    if virtual_bytes:
        return max(1, math.ceil(virtual_bytes / (1024**3)))
    return max(1, (lib_item.size_bytes or 0) // (1024**3))


def _apply_virtual_size_to_disk_data(data, virtual_size_bytes: int) -> None:
    """Bump topology disk size when image virtual size exceeds the template."""
    import math

    if not virtual_size_bytes:
        return
    real_gb = math.ceil(virtual_size_bytes / (1024**3))
    data["sourceSizeGb"] = real_gb
    if real_gb > (data.get("size", 0) or 0):
        data["size"] = real_gb


def _qcow2_virtual_size_from_s3(client, bucket, key, op) -> int:
    """Return a qcow2 image's virtual size (bytes) by reading its header from S3.

    Reads only the first 72 bytes via a ranged GET — the qcow2 magic is at
    offset 0 and the virtual disk size is a big-endian u64 at offset 24. Returns
    0 when the object is unreachable, not a qcow2 (ISO/raw), or truncated, so
    callers fall back to the recorded size and never fail a deploy on this.
    """
    import struct

    if client is None:
        return 0
    try:
        resp = client.get_object(
            Bucket=bucket, Key=key, Range="bytes=0-71", **(op or {})
        )
        header = resp["Body"].read()
    except Exception:
        return 0
    if len(header) < 32 or header[:4] != b"QFI\xfb":
        return 0
    return struct.unpack(">Q", header[24:32])[0]


def _measure_disk_virtual_size(key, candidates) -> int:
    """Measure a disk's qcow2 virtual size from the first reachable S3 source.

    ``candidates`` is a list of ``(client, bucket, op)`` tuples tried in order;
    returns the first qcow2 size found, or 0 if none are reachable/qcow2.
    """
    for client, bucket, op in candidates:
        size = _qcow2_virtual_size_from_s3(client, bucket, key, op)
        if size:
            return size
    return 0


def _persist_library_disk_size(db, lib_item, s3_path, measured) -> None:
    """Heal a LibraryItemDisk's recorded virtual size after measuring from S3."""
    from sqlalchemy import select

    from app.models.library import LibraryItemDisk

    disks = list(
        db.scalars(select(LibraryItemDisk).filter_by(library_item_id=lib_item.id)).all()
    )
    match = next((d for d in disks if s3_path and d.s3_key == s3_path), None)
    if match is None and len(disks) == 1:
        match = disks[0]
    if match is not None and match.virtual_size_bytes != measured:
        match.virtual_size_bytes = measured
        db.add(match)


def _resolve_pattern_disk(
    data,
    db,
    target_provider_id,
    s3_client=None,
    bucket=None,
    s3_op=None,
    central_s3_client=None,
    central_bucket=None,
    central_op=None,
):
    """Resolve source (obc|central) + S3 path for a pattern-sourced disk.

    Uses PatternLocation on the target cluster. Raises DeployError if the disk
    is not synced anywhere reachable from that cluster (placement should
    prevent this; this is the correctness backstop).

    When an S3 client can reach the resolved object, the disk's true qcow2
    virtual size is measured from the image header and used for sizing (and
    written back to the PatternDisk row), correcting stale/nominal capture
    metadata. Unreachable objects fall back to the recorded size.
    """
    from sqlalchemy import select

    from app.models.pattern import PatternDisk as PatternDiskModel
    from app.services.pattern_locations import pattern_disk_source_for_cluster

    pid = data["patternId"]
    pattern_disk_id = data.get("patternDiskId", "")
    pd_record = None
    if pattern_disk_id:
        pd_record = db.scalars(
            select(PatternDiskModel).filter_by(id=pattern_disk_id, pattern_id=pid)
        ).first()

    s3_path = (
        pd_record.s3_key
        if pd_record and pd_record.s3_key
        else f"patterns/{pid}/{pattern_disk_id}.qcow2"
    )

    source = pattern_disk_source_for_cluster(db, pattern_disk_id, target_provider_id)
    if source is None:
        label = data.get("label", pattern_disk_id[:8])
        raise DeployError(
            f"pattern disk {label} is not available on the target cluster"
            f" — storage not ready"
        )

    data["resolvedS3Path"] = s3_path
    data["diskSource"] = source
    data["centralSource"] = False
    logger.info(
        "Deploy: pattern disk %s s3=%s source=%s",
        data.get("label", "?"),
        s3_path[:40],
        source,
    )
    measured = _measure_disk_virtual_size(
        s3_path,
        [
            (s3_client, bucket, s3_op),
            (central_s3_client, central_bucket, central_op),
        ],
    )
    if measured:
        _apply_virtual_size_to_disk_data(data, measured)
        if pd_record and pd_record.virtual_size_bytes != measured:
            pd_record.virtual_size_bytes = measured
            db.add(pd_record)
    elif pd_record and pd_record.virtual_size_bytes:
        _apply_virtual_size_to_disk_data(data, pd_record.virtual_size_bytes)


def _resolve_library_disk(
    data, db, s3_client, bucket, s3_op, central_s3_client, central_bucket, central_op
):
    """Resolve S3 path for a library-sourced disk."""
    from app.models.library import LibraryItem

    lib_item = db.get(LibraryItem, data["libraryItemId"])
    if lib_item and lib_item.s3_key:
        s3_path = lib_item.s3_key
        use_central = getattr(lib_item, "source", "") == "central"
    else:
        fmt = data.get("format", "qcow2")
        s3_path = f"library/{data['libraryItemId']}.{fmt}"
        use_central = _check_central_source(
            s3_path,
            s3_client,
            bucket,
            s3_op,
            central_s3_client,
            central_bucket,
            central_op,
        )
    data["resolvedS3Path"] = s3_path
    data["centralSource"] = use_central
    if lib_item:
        candidate = (
            (central_s3_client, central_bucket, central_op)
            if use_central
            else (s3_client, bucket, s3_op)
        )
        measured = _measure_disk_virtual_size(s3_path, [candidate])
        if measured:
            _apply_virtual_size_to_disk_data(data, measured)
            _persist_library_disk_size(db, lib_item, s3_path, measured)
        else:
            virtual_bytes = _library_disk_virtual_size_bytes(db, lib_item, s3_path)
            _apply_virtual_size_to_disk_data(data, virtual_bytes)
    logger.info(
        "Deploy: disk %s s3=%s central=%s",
        data.get("label", "?"),
        s3_path[:40],
        use_central,
    )


def _resolve_disk_s3_paths(
    topology,
    db,
    target_provider_id,
    s3_client,
    bucket,
    s3_op,
    central_s3_client,
    central_bucket,
    central_op,
):
    """Resolve S3 paths for pattern and library disks, annotating topology nodes."""
    for node in topology.get("nodes", []):
        data = node.get("data", {})
        if node.get("type") != "storageNode":
            continue
        _ensure_storage_library_ref(node, db)
        if data.get("source") == "pattern" and data.get("patternId"):
            _resolve_pattern_disk(
                data,
                db,
                target_provider_id,
                s3_client=s3_client,
                bucket=bucket,
                s3_op=s3_op,
                central_s3_client=central_s3_client,
                central_bucket=central_bucket,
                central_op=central_op,
            )
        elif data.get("source") in ("library", "snapshot") and data.get(
            "libraryItemId"
        ):
            # Snapshot nodes carry a libraryItemId whose LibraryItem.s3_key is
            # already correct: data disks -> snapshots/<id>/<disk>.qcow2, and
            # ISOs (not captured) -> the original library item's real key.
            _resolve_library_disk(
                data,
                db,
                s3_client,
                bucket,
                s3_op,
                central_s3_client,
                central_bucket,
                central_op,
            )


def _resolve_ceph_capture_device(pattern_disk_id, db, target_provider_id):
    """Resolve one captured project-Ceph mon/OSD PatternDisk into a restore
    device dict for the operator, or None if the id itself is empty.

    Raises DeployError (same contract as ``_resolve_pattern_disk``) when the
    disk is not synced anywhere reachable from the target cluster — the
    operator must never materialize a restore PVC from an unreachable S3
    object.
    """
    from app.models.pattern import PatternDisk as PatternDiskModel
    from app.services.pattern_locations import pattern_disk_source_for_cluster

    if not pattern_disk_id:
        return None
    pd = db.get(PatternDiskModel, pattern_disk_id)
    if not pd:
        raise DeployError(f"project Ceph pattern disk {pattern_disk_id[:8]} not found")

    source = pattern_disk_source_for_cluster(db, pattern_disk_id, target_provider_id)
    if source is None:
        raise DeployError(
            f"project Ceph disk {pattern_disk_id[:8]} is not available on the "
            "target cluster — storage not ready"
        )
    return {
        "index": pd.source_index if pd.source_index is not None else 0,
        "s3Path": pd.s3_key,
        "format": pd.format,
        "sizeBytes": pd.size_bytes,
        "virtualSizeBytes": pd.virtual_size_bytes,
        "source": source,
    }


def _resolve_ceph_capture_s3_paths(topology, db, target_provider_id):
    """Resolve projectCephCapture mon/OSD PatternDisk ids into S3 restore
    devices and stamp them onto the deploy-time topology (Task 9) so the
    operator can materialize the mon/OSD PVCs before creating the
    restore-mode TroshkaCeph CR. No-op when the pattern this project was
    deployed from never captured project Ceph.
    """
    from app.services.project_ceph_pattern import (
        get_project_ceph_capture,
        set_ceph_restore_devices,
    )

    capture = get_project_ceph_capture(topology)
    if not capture:
        return

    mon = _resolve_ceph_capture_device(capture["monDiskId"], db, target_provider_id)
    osds = [
        device
        for device in (
            _resolve_ceph_capture_device(disk_id, db, target_provider_id)
            for disk_id in capture["osdDiskIds"]
        )
        if device is not None
    ]
    set_ceph_restore_devices(topology, mon=mon, osds=osds)


def _preflight_verify_ceph_capture(topology, s3_client, bucket, s3_op):
    """HEAD every central-source project-Ceph restore device against central
    S4 before deploy — same trust model as ``_preflight_verify_pattern_disks``
    (OBC-sourced devices are trusted; their synced PatternLocation was only
    written after a verified capture)."""
    if not s3_client:
        return
    from app.services.project_ceph_pattern import get_project_ceph_capture

    if not get_project_ceph_capture(topology):
        return
    restore = topology.get("projectCephCapture", {}).get("restore") or {}
    devices = [restore.get("mon")] + list(restore.get("osds") or [])
    for device in devices:
        if not device or device.get("source") != "central":
            continue
        key = device.get("s3Path", "")
        if not key:
            continue
        try:
            s3_client.head_object(Bucket=bucket, Key=key, **s3_op)
        except Exception as exc:
            raise DeployError(
                f"project Ceph restore disk not found in central S4 ({key})"
            ) from exc


def _preflight_verify_library_disks(
    topology,
    _s3_client,
    _bucket,
    _s3_op,
    central_s3_client,
    central_bucket,
    central_op,
):
    """HEAD central-only library disks before deploy."""
    if not central_s3_client:
        return
    for node in topology.get("nodes", []):
        data = node.get("data", {})
        if node.get("type") != "storageNode":
            continue
        if data.get("source") not in ("library", "snapshot"):
            continue
        if not data.get("centralSource"):
            continue
        key = data.get("resolvedS3Path", "")
        if not key:
            continue
        try:
            central_s3_client.head_object(Bucket=central_bucket, Key=key, **central_op)
        except Exception as exc:
            label = data.get("label", key[:16])
            raise DeployError(
                f"library disk {label} not found in central S4 ({key})"
            ) from exc


def _preflight_verify_pattern_disks(
    topology,
    s3_client,
    bucket,
    s3_op,
    central_s3_client=None,
    central_bucket="",
    central_op=None,
):
    """HEAD every reachable pattern disk against its store before deploy.

    ``central`` disks live in the shared read/write bucket (``s3_client``);
    ``gold`` disks live in the read-only admin store (``central_s3_client``).
    OBC-source disks are trusted (their synced PatternLocation was written only
    after a verified capture, and the OBC endpoint is unreachable from here).
    A check is skipped when the client for that store is not configured.
    """
    # (client, bucket, op) keyed by the disk's resolved source.
    verifiers = {
        "central": (s3_client, bucket, s3_op or {}),
        "gold": (central_s3_client, central_bucket, central_op or {}),
    }
    for node in topology.get("nodes", []):
        data = node.get("data", {})
        if node.get("type") != "storageNode":
            continue
        if data.get("source") != "pattern":
            continue
        client, store_bucket, op = verifiers.get(data.get("diskSource"), (None, "", {}))
        if not client:
            continue
        key = data.get("resolvedS3Path", "")
        try:
            client.head_object(Bucket=store_bucket, Key=key, **op)
        except Exception as exc:
            label = data.get("label", key[:16])
            raise DeployError(
                f"pattern disk {label} not found in {data['diskSource']} store"
                " — storage not ready"
            ) from exc


def _build_clone_name_map(topology):
    """Build a mapping from clone DV names to friendly disk labels."""
    clone_name_map: dict[str, str] = {}
    for node in topology.get("nodes", []):
        ndata = node.get("data", {})
        if node.get("type") != "storageNode":
            continue
        sid = ndata.get("id", node.get("id", ""))[:8]
        label = ndata.get("label", ndata.get("name", ""))
        fmt = ndata.get("format", "qcow2")
        node_id = ndata.get("id", node.get("id", ""))
        for edge in topology.get("edges", []):
            if edge.get("source") == node_id:
                vm_id = edge.get("target", "")[:8]
            elif edge.get("target") == node_id:
                vm_id = edge.get("source", "")[:8]
            else:
                continue
            clone_name_map[f"vm-{vm_id}-disk-{sid}"] = label
            if fmt == "iso":
                clone_name_map[f"vm-{vm_id}-cdrom"] = label
    return clone_name_map


def _format_import_progress(friendly, dv, dv_progress):
    """Format import-in-progress DataVolume status."""
    conditions = dv.get("status", {}).get("conditions", [])
    running_reason = ""
    running_msg = ""
    for cond in conditions:
        if cond.get("type") == "Running":
            running_reason = cond.get("reason", "")
            running_msg = cond.get("message", "")
            break
    if running_reason == "Completed":
        return f"{friendly}: writing to storage"
    if running_reason == "Error":
        return f"{friendly}: error — {running_msg[:40]}"
    if dv_progress and dv_progress != "N/A":
        # CDI's S3 copy to scratch exposes no progress; numeric progress starts
        # when qemu-img converts that completed download into the target disk.
        source = dv.get("spec", {}).get("source", {})
        action = "converting image" if source.get("s3") else "downloading"
        try:
            pct = float(dv_progress.rstrip("%"))
            if pct >= 99.0:
                return f"{friendly}: writing to storage — please wait"
            return f"{friendly}: {action} {dv_progress}"
        except ValueError:
            return f"{friendly}: {action} {dv_progress}"
    if running_reason == "TransferRunning":
        return f"{friendly}: downloading starting"
    return f"{friendly}: importing image"


def _dv_running_error(dv) -> str | None:
    """Return CDI Running/Error message when a DV is stuck with a hidden failure."""
    for cond in dv.get("status", {}).get("conditions", []):
        if cond.get("type") == "Running" and cond.get("reason") == "Error":
            msg = cond.get("message", "")
            if msg:
                return msg
    return None


def _format_dv_status_line(friendly, dv):
    """Format a single DataVolume into a human-readable status line."""
    err = _dv_running_error(dv)
    if err:
        short_err = err[:60]
        return f"{friendly}: error — {short_err}"

    dv_phase = dv.get("status", {}).get("phase", "")
    dv_progress = dv.get("status", {}).get("progress", "N/A")

    if dv_phase == "Succeeded":
        return f"{friendly}: done"
    if dv_phase == "ImportInProgress":
        return _format_import_progress(friendly, dv, dv_progress)
    if dv_phase == "CloneInProgress":
        return f"{friendly}: cloning"
    if dv_phase == "CloneScheduled":
        return f"{friendly}: waiting to clone"
    if dv_phase in ("ImportScheduled", "Pending"):
        return f"{friendly}: scheduled"
    if dv_phase == "Failed":
        conditions = dv.get("status", {}).get("conditions", [])
        err = next(
            (
                c.get("message", "")
                for c in conditions
                if c.get("type") == "Running" and c.get("message")
            ),
            "",
        )
        short_err = err[:40] if err else "failed"
        return f"{friendly}: error — {short_err}"
    if dv_phase:
        return f"{friendly}: {dv_phase.lower()}"
    return f"{friendly}: waiting"


def _dv_status_suffix(line: str) -> str:
    return line.split(": ", 1)[1] if ": " in line else line


def _pick_disk_dv_status(friendly, cache_dv, clone_dv) -> str:
    """Pick the deploy status to show for a disk across cache and clone DVs."""
    if clone_dv:
        clone_phase = clone_dv.get("status", {}).get("phase", "")
        if clone_phase in ("Succeeded", "CloneInProgress", "Failed"):
            return _dv_status_suffix(_format_dv_status_line(friendly, clone_dv))
        if clone_phase in ("CloneScheduled", "Pending", "ImportScheduled") and cache_dv:
            cache_phase = cache_dv.get("status", {}).get("phase", "")
            if cache_phase and cache_phase != "Succeeded":
                return _dv_status_suffix(_format_dv_status_line(friendly, cache_dv))
            if cache_phase == "Succeeded":
                return "waiting to clone"
    if cache_dv:
        return _dv_status_suffix(_format_dv_status_line(friendly, cache_dv))
    if clone_dv:
        return _dv_status_suffix(_format_dv_status_line(friendly, clone_dv))
    return "waiting"


def _best_dv_status(lines):
    """Merge DV status lines keeping the most-advanced status per disk label."""
    rank = {"done": 5, "downloading": 4, "cloning": 3, "scheduled": 2, "waiting": 1}

    def _rank(s):
        for k, v in rank.items():
            if k in s:
                return v
        return 0

    best: dict[str, str] = {}
    for line in lines:
        label = line.split(":")[0].strip()
        dv_status = line.split(":", 1)[1].strip() if ":" in line else ""
        prev = best.get(label, "")
        if _rank(dv_status) >= _rank(prev):
            best[label] = dv_status
    return best


def _fill_missing_disk_labels(topology, best_status):
    """Add 'waiting' entries for topology disks not yet represented in DV status."""
    for node in topology.get("nodes", []):
        ndata = node.get("data", {})
        if node.get("type") == "storageNode" and ndata.get("source") in (
            "pattern",
            "library",
        ):
            label = ndata.get("label", ndata.get("name", ""))[:24]
            if label and label not in best_status:
                best_status[label] = "waiting"


def _golden_name_map_from_topology(topology) -> dict[str, str]:
    """Map golden-<hash16> DataVolume names to storage-node labels."""
    import hashlib

    golden_name_map: dict[str, str] = {}
    for node in topology.get("nodes", []):
        ndata = node.get("data", {})
        if node.get("type") == "storageNode" and ndata.get("resolvedS3Path"):
            h = hashlib.sha256(ndata["resolvedS3Path"].encode()).hexdigest()[:16]
            golden_name_map[f"golden-{h}"] = ndata.get("label", ndata.get("name", ""))
    return golden_name_map


def _list_project_datavolumes(custom_api, proj_ns: str) -> list:
    """List DataVolumes in troshka-cache and the project namespace."""
    all_dvs: list = []
    for ns in ["troshka-cache", proj_ns]:
        try:
            dvs = custom_api.list_namespaced_custom_object(
                group=_CDI_API_GROUP,
                version="v1beta1",
                namespace=ns,
                plural="datavolumes",
            )
            items = dvs.get("items", []) if isinstance(dvs, dict) else []
            if isinstance(items, list):
                all_dvs.extend(items)
        except Exception:
            pass
    return all_dvs


def _index_clone_dvs(all_dvs, topology) -> tuple[dict[str, dict], dict[str, str]]:
    """Index project-ns clone DVs by label; map golden PVC names → labels."""
    clone_name_map = _build_clone_name_map(topology)
    clone_by_label: dict[str, dict] = {}
    golden_ref_map: dict[str, str] = {}
    for dv in all_dvs:
        if dv["metadata"]["namespace"] == "troshka-cache":
            continue
        friendly = clone_name_map.get(dv["metadata"]["name"])
        if not friendly:
            continue
        label = friendly[:24]
        clone_by_label[label] = dv
        pvc_src = dv.get("spec", {}).get("source", {}).get("pvc", {})
        if pvc_src.get("namespace") == "troshka-cache":
            golden_name = pvc_src.get("name", "")
            if golden_name:
                golden_ref_map[golden_name] = label
    return clone_by_label, golden_ref_map


def _index_cache_dvs(
    all_dvs, golden_name_map: dict[str, str], golden_ref_map: dict[str, str]
) -> dict[str, dict]:
    """Index troshka-cache golden DVs by friendly label."""
    cache_by_label: dict[str, dict] = {}
    for dv in all_dvs:
        if dv["metadata"]["namespace"] != "troshka-cache":
            continue
        raw_name = dv["metadata"]["name"]
        friendly = golden_name_map.get(raw_name) or golden_ref_map.get(raw_name)
        if friendly:
            cache_by_label[friendly[:24]] = dv
    return cache_by_label


def _index_clone_and_cache_dvs(
    all_dvs, topology, golden_name_map: dict[str, str]
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Build label→DV maps for project clones and cache goldens."""
    clone_by_label, golden_ref_map = _index_clone_dvs(all_dvs, topology)
    cache_by_label = _index_cache_dvs(all_dvs, golden_name_map, golden_ref_map)
    return clone_by_label, cache_by_label


def _add_disk_download_progress(
    core_api, provider, best_status, cache_by_label, clone_by_label
):
    """Enrich the selected importing DV without overriding later CDI phases."""
    from app.services.disk_transfer_progress import get_s3_download_progress

    if not getattr(provider, "id", None):
        return
    for label, status in best_status.items():
        if status not in ("importing image", "downloading starting"):
            continue
        dv = cache_by_label.get(label) or clone_by_label.get(label)
        if not isinstance(dv, dict) or not isinstance(dv.get("metadata"), dict):
            continue
        metadata = dv["metadata"]
        if not all(metadata.get(field) for field in ("name", "namespace", "uid")):
            continue
        try:
            measured = get_s3_download_progress(core_api, dv, str(provider.id))
            if measured:
                best_status[label] = measured
        except Exception:
            pass


def _collect_dv_progress(project_id, provider, topology):
    """Collect DataVolume progress lines for deploy status display."""
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    dv_lines: list[str] = []
    try:
        golden_name_map = _golden_name_map_from_topology(topology)
        custom_api, core_api, api_client = _get_k8s_clients(provider)
        proj_ns = _project_ns(provider, project_id)
        all_dvs = _list_project_datavolumes(custom_api, proj_ns)
        clone_by_label, cache_by_label = _index_clone_and_cache_dvs(
            all_dvs, topology, golden_name_map
        )
        all_labels = set(cache_by_label) | set(clone_by_label)
        best_status = {
            label: _pick_disk_dv_status(
                label, cache_by_label.get(label), clone_by_label.get(label)
            )
            for label in all_labels
        }
        _add_disk_download_progress(
            core_api, provider, best_status, cache_by_label, clone_by_label
        )
        _fill_missing_disk_labels(topology, best_status)
        dv_lines = [f"{k}: {v}" for k, v in best_status.items()]
        ceph_lines = _collect_ceph_restore_progress(custom_api, api_client, proj_ns)
        if ceph_lines:
            dv_lines = ceph_lines + dv_lines
    except Exception:
        pass
    return dv_lines


def _ceph_osd_restore_dv_lines(custom_api, namespace: str) -> list[str]:
    """Progress lines for Ceph OSD restore DataVolumes."""
    lines: list[str] = []
    try:
        dvs = custom_api.list_namespaced_custom_object(
            group=_CDI_API_GROUP,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            label_selector="troshka-role=ceph-restore-osd",
        )
        for dv in dvs.get("items", []):  # type: ignore[union-attr]
            name = dv["metadata"]["name"]
            status = dv.get("status") or {}
            phase = status.get("phase") or "Pending"
            if phase == "Succeeded":
                lines.append(f"ceph-{name}: done")
            elif phase == "Failed":
                lines.append(f"ceph-{name}: failed")
            else:
                progress = status.get("progress") or phase
                lines.append(f"ceph-{name}: {progress}")
    except Exception:
        pass
    return lines


def _ceph_mon_restore_line(custom_api, api_client, namespace: str) -> str | None:
    """Single progress line for mon Job or legacy mon DV, if present."""
    from kubernetes import client as k8s_client

    try:
        batch = k8s_client.BatchV1Api(api_client)
        job = batch.read_namespaced_job(
            name="restore-troshka-ceph-mon", namespace=namespace
        )
        succeeded = getattr(getattr(job, "status", None), "succeeded", None)
        if succeeded and succeeded >= 1:
            return "ceph-mon: done"
        return "ceph-mon: restoring"
    except Exception:
        pass
    try:
        dv = custom_api.get_namespaced_custom_object(
            group=_CDI_API_GROUP,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            name="troshka-ceph-mon",
        )
        status = dv.get("status") or {}
        phase = status.get("phase") or "Pending"
        msg = ""
        for cond in status.get("conditions") or []:
            if cond.get("type") == "Running" and cond.get("message"):
                msg = cond["message"][:80]
                break
        if phase == "Succeeded":
            return "ceph-mon: done"
        if msg:
            return f"ceph-mon: {msg}"
        return f"ceph-mon: {phase}"
    except Exception:
        return None


def _collect_ceph_restore_progress(custom_api, api_client, namespace: str) -> list[str]:
    """Progress lines for project-Ceph mon Job / OSD restore DataVolumes."""
    lines = _ceph_osd_restore_dv_lines(custom_api, namespace)
    mon = _ceph_mon_restore_line(custom_api, api_client, namespace)
    if mon:
        lines.insert(0, mon)
    return lines


def _compute_deploy_step(project_id, status, dv_lines, progress):
    """Compute the current deploy step, detail text, and percent."""
    # Ignore ceph-* lines when deciding whether VM disk imports are finished.
    disk_lines = [ln for ln in (dv_lines or []) if not ln.startswith("ceph-")]
    all_disks_done = bool(disk_lines) and all(": done" in line for line in disk_lines)
    op_stage = progress.get("stage", "") if progress else ""
    op_detail = progress.get("detail", "") if progress else ""
    dv_detail = "\n".join(dv_lines) if dv_lines else ""

    last = _get_deploy_progress_data(project_id) or {}
    step, detail = _resolve_deploy_step(
        all_disks_done, op_stage, op_detail, dv_detail, dv_lines, status, last
    )

    percent = progress.get("percent", 0) if progress else 0
    return step, detail, percent


def _is_ceph_restore_stage(op_stage: str) -> bool:
    """True when operator stage is Ceph restore (must outrank VM image lines)."""
    if not op_stage:
        return False
    lower = op_stage.lower()
    return "ceph" in lower and (
        "restore" in lower or "waiting" in lower or "creating project" in lower
    )


def _is_vm_lifecycle_stage(op_stage: str) -> bool:
    """True when operator has moved past disk import into VM start/wait/done."""
    if not op_stage:
        return False
    lower = op_stage.lower()
    return any(
        key in lower
        for key in (
            "starting vm",
            "waiting for vm",
            "vms ready",
            "certificate",
            "done",
        )
    )


def _ceph_restore_step_detail(op_stage, op_detail, ceph_lines):
    """Step/detail when Ceph restore is the active deploy focus."""
    joined = "\n".join(ceph_lines)
    if not op_detail and ceph_lines:
        detail = joined
    elif op_detail and ceph_lines and op_detail not in joined:
        detail = f"{op_detail}\n{joined}"
    else:
        detail = op_detail or joined or op_stage.lower()
    step = op_stage.lower() if _is_ceph_restore_stage(op_stage) else "restoring ceph"
    return step, detail


def _disks_done_step_detail(op_stage, op_detail, status):
    """Step/detail once all disk imports finished."""
    step = op_stage.lower()
    if "certificate" in op_stage.lower():
        return step, op_detail or step
    vm_states = status.get("vmStates", {})
    if vm_states:
        ready = sum(1 for s in vm_states.values() if s in ("Running", "Stopped"))
        return step, f"{ready}/{len(vm_states)} VMs ready"
    return step, op_detail or step


def _active_ceph_restore_step(all_disks_done, op_stage, op_detail, status):
    """Return ceph step when flag is active and disks unfinished, else None."""
    if not status.get("cephRestoreActive") or all_disks_done:
        return None
    if op_stage and not _is_ceph_restore_stage(op_stage):
        return None
    return "restoring ceph", op_detail or "importing mon/OSD devices"


def _fallback_deploy_step(op_stage, op_detail, dv_detail, dv_lines, last):
    """Non-ceph step/detail once disks-done and ceph-restore paths are ruled out."""
    active_transfers = any(
        not line.startswith("ceph-")
        and _dv_status_suffix(line).startswith(
            (
                "downloading",
                "importing image",
                "converting image",
                "writing to storage",
                "cloning",
            )
        )
        for line in (dv_lines or [])
    )
    if active_transfers:
        vm_detail = ""
        if _is_vm_lifecycle_stage(op_stage):
            vm_detail = f"{op_stage}: {op_detail}" if op_detail else op_stage
        detail = "\n".join(part for part in (vm_detail, dv_detail) if part)
        return "transferring disks", detail
    if _is_vm_lifecycle_stage(op_stage):
        return op_stage.lower(), op_detail or op_stage.lower()
    if dv_lines:
        return "images", dv_detail
    if op_stage:
        return op_stage.lower(), op_detail or op_stage.lower()
    return last.get("step", "") or "deploying", last.get("detail", "")


def _resolve_deploy_step(
    all_disks_done, op_stage, op_detail, dv_detail, dv_lines, status, last
):
    """Determine step and detail from deploy state signals."""
    ceph_lines = [ln for ln in (dv_lines or []) if ln.startswith("ceph-")]
    ceph_busy = _is_ceph_restore_stage(op_stage) or (
        ceph_lines and not all(ln.endswith(": done") for ln in ceph_lines)
    )
    if ceph_busy:
        return _ceph_restore_step_detail(op_stage, op_detail, ceph_lines)
    active = _active_ceph_restore_step(all_disks_done, op_stage, op_detail, status)
    if active:
        return active
    if all_disks_done and op_stage:
        return _disks_done_step_detail(op_stage, op_detail, status)
    return _fallback_deploy_step(op_stage, op_detail, dv_detail, dv_lines, last)


def _notify_client_topology_update(project_id, project, db):
    """Push hydrated topology (incl. gateway routes) to connected clients."""
    from app.api.projects import _client_topology_snapshot
    from app.services.ws_pubsub import notify_project

    notify_project(
        project_id,
        {
            "type": "topology-update",
            "topology": _client_topology_snapshot(project, db=db),
        },
    )


def _finalize_kubevirt_deploy(project_id, project, topology, db, host=None):
    """Handle the Running phase — update project state and topology."""
    from app.services.deploy_topology import inject_showroom_gateway_port_forwards
    from app.services.ws_pubsub import notify_project

    db.refresh(project)
    inject_showroom_gateway_port_forwards(topology, project.vni_map or {}, "kubevirt")
    _ensure_topology_ocp_api_port_forwards(topology)

    project.state = "active"
    clean_topo = copy.deepcopy(topology)
    for node in clean_topo.get("nodes", []):
        ndata = node.get("data", {})
        ndata.pop("resolvedS3Path", None)
        ndata.pop("presignedUrl", None)
        ndata.pop("ciGeneratedUserData", None)
        if node.get("type") == "vmNode" and not ndata.get("bmcIp"):
            ndata["bmcIp"] = ""

    _deploy_create_provider_routes(
        db, project_id, clean_topo, host=host, project=project
    )
    _allocate_kubevirt_eips(project_id, project, clean_topo, db)

    # Read domain UUIDs from TroshkaVM CRs (assigned by KubeVirt at VM creation)
    kv_domain_uuids = _read_kubevirt_domain_uuids(project, db)
    for node in clean_topo.get("nodes", []):
        ndata = node.get("data", {})
        if node.get("type") == "vmNode":
            vm_id = ndata.get("id", node.get("id", ""))
            if vm_id in kv_domain_uuids:
                ndata["domainUuid"] = kv_domain_uuids[vm_id]

    bmc_config = _extract_bmc_config(clean_topo, project_id)
    if bmc_config:
        clean_topo["bmc"] = {
            "username": bmc_config["bmc_network"].get("bmcUsername", "admin"),
            "password": bmc_config["bmc_network"].get("bmcPassword", "password"),
            "vms": {
                vm["node_id"]: {
                    "ip": vm["bmc_ip"],
                    "redfish_url": f"redfish-virtualmedia://{vm['bmc_ip']}:8000/redfish/v1/Systems/{kv_domain_uuids.get(vm['node_id'], 'troshka-vm-' + vm['node_id'][:8])}",
                    "redfish_url_ssl": f"redfish-virtualmedia+https://{vm['bmc_ip']}:8443/redfish/v1/Systems/{kv_domain_uuids.get(vm['node_id'], 'troshka-vm-' + vm['node_id'][:8])}",
                    "ipmi_address": f"{vm['bmc_ip']}:623",
                }
                for vm in bmc_config["vms"]
            },
        }
    _stamp_effective_dns_ips(clean_topo, kubevirt=True)
    project.deployed_topology = clean_topo
    project.topology = clean_topo
    project.deploy_error = None
    if _has_ocp_monitor(topology) and not _is_manual_install(topology):
        project.ocp_status = "monitoring"
        project.ocp_status_detail = None
        project.ocp_install_elapsed = None
        project.ocp_monitor_started_at = datetime.datetime.now(datetime.UTC)
    project.deploy_progress = None
    db.commit()
    _delete_deploy_progress(project_id)
    _notify_client_topology_update(project_id, project, db)
    notify_project(project_id, {"type": "project-state", "state": "active"})
    logger.info("Deploy %s: kubevirt deploy complete", project_id[:8])
    from app.services.native_origin_checkpoints import schedule

    schedule(project_id)


def _find_gateway_port_forwards(topology, canvas_id, provider_type=None):
    from app.services.deploy_topology import _ROUTE_PROVIDERS

    route_web = provider_type in _ROUTE_PROVIDERS
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") == "gateway":
            return [
                pf
                for pf in node_data.get("portForwards", [])
                if pf.get("extIpId") == canvas_id
                # Route-managed forwards (web + API listen keys) never go on the EIP.
                and not (route_web and _is_route_access_forward(pf))
            ]
    return []


def _resolve_eip_provider(project_id, project, db):
    from app.models.host import Host
    from app.models.provider import Provider
    from app.services.providers import get_provider_driver

    provider = (
        db.query(Provider).filter_by(id=project.provider_id).first()
        if project.provider_id
        else None
    )
    host = (
        db.query(Host).filter_by(id=project.host_id).first()
        if project.host_id
        else None
    )
    if not host and not provider:
        logger.warning("Deploy %s: no provider/host for EIP allocation", project_id[:8])
        return None, None, None
    if not provider and host:
        provider = db.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        logger.warning("Deploy %s: no provider for EIP allocation", project_id[:8])
        return None, None, None
    driver = get_provider_driver(provider)
    return provider, host, driver


def _allocate_single_kubevirt_eip(
    project_id, ext_ip, provider, host, driver, topology, db
):
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import allocate_eip, associate_eip

    canvas_id = ext_ip.get("id", "")
    existing = (
        db.query(ElasticIp)
        .filter_by(project_id=project_id, canvas_eip_id=canvas_id)
        .first()
    )
    eip = (
        existing
        if existing
        else allocate_eip(db, provider, project_id, canvas_id, host)
    )
    if eip.state != "associated":
        associate_eip(db, eip, host)
    ext_ip["ip"] = eip.public_ip

    pf_for_eip = _find_gateway_port_forwards(topology, canvas_id, provider.type)
    if pf_for_eip:
        from app.services.providers.kubevirt import _project_ns

        ns = _project_ns(provider, project_id)
        driver.update_eip_ports(
            provider,
            host,
            eip.allocation_id,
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
    logger.info(
        "Deploy %s: EIP %s allocated (%s)",
        project_id[:8],
        canvas_id[:8],
        eip.public_ip,
    )


def _allocate_kubevirt_eips(project_id, project, topology, db):
    """Allocate MetalLB EIPs for a kubevirt native project after operator deploy."""
    provider, host, driver = _resolve_eip_provider(project_id, project, db)
    if not provider:
        return

    external_ips = topology.get("externalIps", []) or []
    if external_ips:
        logger.info(
            "Deploy %s: allocating %d MetalLB EIPs", project_id[:8], len(external_ips)
        )

        for ext_ip in external_ips:
            try:
                canvas_id = ext_ip.get("id", "")
                if _should_skip_route_eip(provider, topology, canvas_id, project_id):
                    _clear_route_only_eip(db, project_id, canvas_id, ext_ip)
                    continue
                _allocate_single_kubevirt_eip(
                    project_id, ext_ip, provider, host, driver, topology, db
                )
            except Exception:
                logger.exception(
                    "Deploy %s: EIP allocation failed for %s (non-fatal)",
                    project_id[:8],
                    ext_ip.get("id", "")[:8],
                )

    _patch_kubevirt_gateway_forwards(provider, project_id, topology)


def _read_kubevirt_domain_uuids(project, db):
    """Read domain UUIDs from TroshkaVM CR statuses (KubeVirt VM metadata.uid)."""
    from app.models.host import Host
    from app.models.provider import Provider
    from app.services.providers.kubevirt import (
        CRD_GROUP,
        CRD_VERSION,
        _get_k8s_clients,
        _project_ns,
    )

    host = (
        db.query(Host).filter_by(id=project.host_id).first()
        if project.host_id
        else None
    )
    if not host:
        return {}
    provider = db.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return {}
    try:
        custom_api, _, _ = _get_k8s_clients(provider)
        ns = _project_ns(provider, project.id)
        vms = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP, version=CRD_VERSION, namespace=ns, plural="troshkavms"
        )
        result = {}
        for vm in dict(vms).get("items", []):  # type: ignore[call-overload]
            vm_id = vm.get("spec", {}).get("vmId", "")
            domain_uuid = vm.get("status", {}).get("domainUuid", "")
            if vm_id and domain_uuid:
                result[vm_id] = domain_uuid
        return result
    except Exception:
        logger.warning("Failed to read KubeVirt domain UUIDs for %s", project.id[:8])
        return {}


def _resolve_showroom_cluster_svc(provider, project_id, topology) -> str:
    """Create/resolve the showroom ClusterIP service name, or '' on failure."""
    from app.services.deploy_topology import _is_showroom_node
    from app.services.providers.kubevirt import ensure_showroom_cluster_service

    showroom_node = next(
        (n for n in topology.get("nodes", []) if _is_showroom_node(n)),
        None,
    )
    if not showroom_node:
        return ""
    try:
        return ensure_showroom_cluster_service(
            provider, project_id, showroom_node["id"]
        )
    except Exception:
        logger.exception(
            "Deploy %s: failed to create showroom service (non-fatal)",
            project_id[:8],
        )
        return ""


def _collect_gateway_port_forwards(topology, showroom_svc: str) -> list[str]:
    """Build PORT_FORWARDS entries from the gateway node's portForwards."""
    from app.services.deploy_topology import is_showroom_infra_ip

    all_forwards = []
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") != "gateway":
            continue
        for pf in node_data.get("portForwards", []):
            ext_port = pf.get("extPort", "")
            int_ip = pf.get("intIp", "")
            if showroom_svc and is_showroom_infra_ip(int_ip):
                int_ip = showroom_svc
            int_port = pf.get("intPort", "")
            if ext_port and int_ip and int_port:
                proto = pf.get("proto", "tcp")
                all_forwards.append(f"{ext_port}:{int_ip}:{int_port}:{proto}")
        break
    return all_forwards


def _apply_gateway_port_forwards_patch(provider, project_id, forwards_str: str) -> None:
    """Patch the gateway Deployment PORT_FORWARDS env (best-effort)."""
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    try:
        _, _core_api, api_client = _get_k8s_clients(provider)
        from kubernetes import client as k8s_client

        apps_api = k8s_client.AppsV1Api(api_client)
        ns = _project_ns(provider, project_id)
        apps_api.patch_namespaced_deployment(
            name=f"gateway-{ns}",
            namespace=ns,
            body={
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "gateway",
                                    "env": [
                                        {
                                            "name": "PORT_FORWARDS",
                                            "value": forwards_str,
                                        },
                                    ],
                                }
                            ]
                        }
                    }
                }
            },
        )
        logger.info(
            "Deploy %s: patched gateway with port forwards: %s",
            project_id[:8],
            forwards_str,
        )
    except Exception:
        logger.exception(
            "Deploy %s: failed to patch gateway port forwards (non-fatal)",
            project_id[:8],
        )


def _patch_kubevirt_gateway_forwards(provider, project_id, topology):
    """Patch the gateway Deployment with PORT_FORWARDS env var for DNAT rules."""
    showroom_svc = _resolve_showroom_cluster_svc(provider, project_id, topology)
    forwards_str = ",".join(_collect_gateway_port_forwards(topology, showroom_svc))
    _apply_gateway_port_forwards_patch(provider, project_id, forwards_str)


def _handle_kubevirt_deploy_error(project_id, project, status, db, notify_project):
    """Handle Error phase from kubevirt operator."""
    error_msg = (
        status.get("error") or status.get("message") or "Operator reported an error"
    )
    project.state = "error"
    project.deploy_error = error_msg
    db.commit()
    from app.services.native_origin_checkpoints import schedule

    schedule(project_id)
    _delete_deploy_progress(project_id)
    notify_project(
        project_id,
        {"type": "project-state", "state": "error", "deploy_error": error_msg},
    )


def _push_kubevirt_deploy_progress(
    project_id, project, step, detail, percent, dv_lines, db, notify_project
):
    """Push deploy progress update if changed."""
    if not detail and not dv_lines:
        return
    last = _get_deploy_progress_data(project_id) or {}
    new_progress = {"step": step, "detail": detail, "percent": percent}
    if new_progress == last:
        return
    _set_deploy_progress(project_id, new_progress)
    project.deploy_progress = new_progress
    db.commit()
    notify_project(
        project_id,
        {
            "type": "deploy-progress",
            "step": step,
            "detail": detail,
            "percent": percent,
        },
    )


def _poll_kubevirt_once(project_id, project, provider, driver, topology, db) -> str:
    """One poll iteration. Returns 'done', 'continue', or 'cancelled'."""
    from app.services.ws_pubsub import notify_project

    if _is_deploy_cancelled(project_id):
        logger.info("Deploy %s: cancelled by redeploy", project_id[:8])
        _clear_deploy_cancelled(project_id)
        return "cancelled"
    if _project_deleted(project_id):
        return "cancelled"
    try:
        status = driver.get_project_status(provider, project_id)
        if not isinstance(status, dict):
            status = {}
    except Exception:
        status = {}

    phase = status.get("phase", "Pending")
    progress = status.get("deployProgress", {})
    dv_lines = _collect_dv_progress(project_id, provider, topology)
    step, detail, percent = _compute_deploy_step(project_id, status, dv_lines, progress)

    if phase == "Running":
        host = None
        if project.host_id:
            from app.models.host import Host

            host = db.query(Host).filter_by(id=project.host_id).first()
        _finalize_kubevirt_deploy(project_id, project, topology, db, host=host)
        return "done"
    if phase == "Error":
        _handle_kubevirt_deploy_error(project_id, project, status, db, notify_project)
        return "done"
    _push_kubevirt_deploy_progress(
        project_id, project, step, detail, percent, dv_lines, db, notify_project
    )
    return "continue"


def _poll_kubevirt_deploy(project_id, project, provider, driver, topology, db):
    """Poll TroshkaProject CR status until Running/Error/timeout."""
    import time

    from app.services.ws_pubsub import notify_project

    _clear_deploy_cancelled(project_id)
    # Give the operator's 7200s deadline time to publish its diagnostic.
    deploy_deadline = _time.time() + 7500
    for _ in range(1500):
        if _time.time() > deploy_deadline:
            break
        outcome = _poll_kubevirt_once(
            project_id, project, provider, driver, topology, db
        )
        if outcome != "continue":
            return
        time.sleep(5)

    project.state = "error"
    project.deploy_error = "Deploy timed out waiting for operator (125 minutes)"
    db.commit()
    _delete_deploy_progress(project_id)
    notify_project(
        project_id,
        {
            "type": "project-state",
            "state": "error",
            "deploy_error": project.deploy_error,
        },
    )


def _generate_exec_ssh_keypair(project_id):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    logger.info("Deploy %s: generating exec SSH key pair", project_id[:8])
    exec_key = Ed25519PrivateKey.generate()
    exec_privkey_pem = exec_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    exec_pubkey = (
        exec_key.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH,
            serialization.PublicFormat.OpenSSH,
        )
        .decode()
        + " troshka-exec"
    )
    return exec_privkey_pem, exec_pubkey


def _regenerate_kubevirt_cloud_init(topology, project, exec_pubkey):
    from app.services.cloud_init import generate_userdata

    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        data = node.get("data", {})
        if not data.get("cloudInit"):
            continue
        if not project.guest_exec_enabled:
            data["guestExecEnabled"] = False
        ssh_keys = [k for k in data.get("ciSshKeys", []) if "troshka-exec" not in k]
        ssh_keys.append(exec_pubkey)
        data["ciSshKeys"] = ssh_keys
        data["ciGeneratedUserData"] = generate_userdata(data)


def _wait_for_namespace_termination(provider, project_id):
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    _, _kc_core, _ = _get_k8s_clients(provider)
    _kc_ns = _project_ns(provider, project_id)
    for _ns_wait in range(60):
        try:
            ns_obj = _kc_core.read_namespace(name=_kc_ns)
            if ns_obj.status.phase == "Terminating":  # type: ignore[union-attr]
                if _ns_wait == 0:
                    logger.info(
                        "Deploy %s: waiting for namespace to finish terminating",
                        project_id[:8],
                    )
                _time.sleep(3)
                continue
            break
        except Exception:
            break


def _replace_stale_kubevirt_cr(provider, project_id):
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    try:
        custom_api, _, _ = _get_k8s_clients(provider)
        ns = _project_ns(provider, project_id)
        custom_api.delete_namespaced_custom_object(
            group="troshka.redhat.com",
            version="v1alpha1",
            namespace=ns,
            plural="troshkaprojects",
            name=f"project-{project_id[:8]}",
        )
    except Exception:
        pass

    _ca, _cv1, _ac = _get_k8s_clients(provider)
    _ns = _project_ns(provider, project_id)
    cr_name = f"project-{project_id[:8]}"

    try:
        from kubernetes import client as _klient

        _batch = _klient.BatchV1Api(_ac)
        for job in _batch.list_namespaced_job(_ns).items:  # type: ignore[union-attr]
            try:
                _batch.delete_namespaced_job(
                    name=job.metadata.name,
                    namespace=_ns,
                    propagation_policy="Background",
                )
            except Exception:
                pass
    except Exception:
        pass

    _wait_for_old_kubevirt_resources(_ca, _cv1, _ns, cr_name, project_id)


def _wait_for_old_kubevirt_resources(_ca, _cv1, _ns, cr_name, project_id):
    for attempt in range(45):
        try:
            cr_gone = True
            try:
                _ca.get_namespaced_custom_object(
                    group="troshka.redhat.com",
                    version="v1alpha1",
                    namespace=_ns,
                    plural="troshkaprojects",
                    name=cr_name,
                )
                cr_gone = False
            except Exception:
                pass

            _vmis = _ca.list_namespaced_custom_object(
                group=_KUBEVIRT_API,
                version="v1",
                namespace=_ns,
                plural="virtualmachineinstances",
            )
            _pods = _cv1.list_namespaced_pod(
                _ns, label_selector="kubevirt.io=virt-launcher"
            )
            if cr_gone and not _vmis.get("items", []) and not _pods.items:  # type: ignore[union-attr]
                logger.info(
                    "Deploy %s: old resources cleaned up after %ds",
                    project_id[:8],
                    attempt * 2,
                )
                break
        except Exception:
            break
        _time.sleep(2)
    else:
        logger.warning(
            "Deploy %s: old resources still present after 90s, proceeding",
            project_id[:8],
        )


def _kubevirt_preflight_disks(
    topology,
    db,
    host,
    s3_client,
    bucket,
    s3_op,
    central_s3_client,
    central_bucket,
    central_op,
) -> None:
    """Resolve S3 paths and preflight-verify pattern/ceph/library disks."""
    _resolve_disk_s3_paths(
        topology,
        db,
        host.provider_id,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    )
    _resolve_ceph_capture_s3_paths(topology, db, host.provider_id)
    _preflight_verify_pattern_disks(
        topology,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    )
    _preflight_verify_ceph_capture(topology, s3_client, bucket, s3_op)
    _preflight_verify_library_disks(
        topology,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    )


def _kubevirt_create_or_resume_cr(
    provider,
    driver,
    project_id,
    project,
    topology,
    db,
    mtu_map,
    s3_config,
    central_s3_config,
    exec_privkey_pem,
) -> str | None:
    """Create TroshkaProject CR (or resume). Returns cr_name, or None on hard failure."""
    from app.services import native_deployment_origin as origin

    origin_intent = origin.active(db, project_id)
    if origin_intent is not None:
        try:
            if _recover_kubevirt_origin(provider, db, origin_intent):
                return origin_intent.root_name
        except Exception as exc:
            return _kubevirt_creation_failed(project, db, project_id, exc)
    existing_cr = None
    cr_name = f"project-{project_id[:8]}"
    if origin_intent is None:
        try:
            existing_cr = driver.get_project_status(provider, project_id)
        except Exception:
            pass
    from app.services.native_deployment_preflight import worker_attempt

    participating = worker_attempt.get() is not None
    if existing_cr and (origin.capture_enabled() or participating):
        from app.schemas.quota import AccountingUnavailable

        return _kubevirt_creation_failed(
            project,
            db,
            project_id,
            AccountingUnavailable(
                "Historical native root requires explicit custody recovery"
            ),
        )

    resume_poll = bool(existing_cr and existing_cr.get("phase") == "Deploying")
    if resume_poll:
        logger.info("Deploy %s: CR already deploying, resuming poll", project_id[:8])
        return cr_name
    if existing_cr and existing_cr.get("phase"):
        logger.info(
            "Deploy %s: replacing stale CR with fresh presigned URLs",
            project_id[:8],
        )
        _replace_stale_kubevirt_cr(provider, project_id)

    from app.services.deploy_topology import inject_showroom_gateway_port_forwards

    _kubevirt_prebake_showroom(topology, project_id, provider, driver)
    from app.services.showroom_scaffold import SHOWROOM_ACCESS_TOKEN_KEY

    token = topology.get(SHOWROOM_ACCESS_TOKEN_KEY)
    if token:
        # Save before long imports so recovery can reuse the token baked into
        # the CR, even if a canvas save removes it from editable topology.
        deployed = copy.deepcopy(project.deployed_topology or topology)
        deployed[SHOWROOM_ACCESS_TOKEN_KEY] = token
        project.deployed_topology = deployed
    showroom_changed = inject_showroom_gateway_port_forwards(
        topology, project.vni_map or {}, "kubevirt"
    )
    api_pf_changed = _ensure_topology_ocp_api_port_forwards(topology)
    if showroom_changed or api_pf_changed or token:
        project.topology = topology
        db.commit()
    logger.info(
        "Deploy %s: creating CR with exec_ssh_key=%s",
        project_id[:8],
        bool(exec_privkey_pem),
    )
    try:
        logger.info(
            "Deploy %s: central_s3=%s",
            project_id[:8],
            bool(central_s3_config),
        )
        return driver.deploy_project(
            provider,
            project_id,
            topology,
            s3_config,
            exec_ssh_key=exec_privkey_pem,
            central_s3_config=central_s3_config,
            db=db,
            mtu_map=mtu_map,
        )
    except Exception as e:
        if (
            "AlreadyExists" in str(e)
            and not participating
            and not origin.capture_enabled()
            and origin.active(db, project_id) is None
        ):
            logger.info("Deploy %s: CR already exists, resuming", project_id[:8])
            return cr_name
        return _kubevirt_creation_failed(project, db, project_id, e)


def _recover_kubevirt_origin(provider, db, intent):
    from app.services.providers.kubevirt import (
        _get_k8s_clients,
        _origin_api,
        _origin_resume,
    )

    custom_api, core_api, client = _get_k8s_clients(provider)
    return _origin_resume(db, _origin_api(custom_api, core_api, client), intent)


def _kubevirt_creation_failed(project, db, project_id, error):
    project.state = "error"
    project.deploy_error = f"Failed to create TroshkaProject CR: {error}"
    db.commit()
    logger.error("Deploy %s: CR creation failed: %s", project_id[:8], error)
    return None


def _deploy_kubevirt_native(project_id, project, host, topology, db, mtu_map):
    """Deploy via KubeVirt operator — create TroshkaProject CR and poll status."""
    from app.models.provider import Provider
    from app.services.providers import get_provider_driver
    from app.services.ws_pubsub import notify_project

    provider = db.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        project.state = "error"
        project.deploy_error = "No provider found for kubevirt host"
        db.commit()
        return

    driver = get_provider_driver(provider)

    (
        s3_config,
        central_s3_config,
        s3_client,
        bucket,
        s3_op,
        central_s3_client,
        central_bucket,
        central_op,
    ) = _setup_kubevirt_s3_clients()

    try:
        _kubevirt_preflight_disks(
            topology,
            db,
            host,
            s3_client,
            bucket,
            s3_op,
            central_s3_client,
            central_bucket,
            central_op,
        )
    except DeployError as e:
        project.state = "error"
        project.deploy_error = str(e)
        db.commit()
        logger.warning("Deploy %s aborted: %s", project_id[:8], e)
        return

    exec_privkey_pem, exec_pubkey = _generate_exec_ssh_keypair(project_id)
    _regenerate_kubevirt_cloud_init(topology, project, exec_pubkey)

    _update_deploy_progress(project_id, "networks", "creating operator resources")
    notify_project(
        project_id,
        {
            "type": "deploy-progress",
            "step": "networks",
            "detail": "creating operator resources",
        },
    )

    _wait_for_namespace_termination(provider, project_id)

    cr_name = _kubevirt_create_or_resume_cr(
        provider,
        driver,
        project_id,
        project,
        topology,
        db,
        mtu_map,
        s3_config,
        central_s3_config,
        exec_privkey_pem,
    )
    if cr_name is None:
        return

    logger.info(
        "Deploy %s: polling TroshkaProject CR %s",
        project_id[:8],
        cr_name,
    )

    _poll_kubevirt_deploy(project_id, project, provider, driver, topology, db)


def _build_multihost_assignments(project):
    raw_assignments = project.host_assignments or {}
    if not raw_assignments:
        return None
    host_assignments: dict[str, list[str]] = {}
    for vm_id, hid in raw_assignments.items():
        host_assignments.setdefault(hid, []).append(vm_id)
    return host_assignments or None


def _resolve_multihost_ips(host_assignments, db):
    hosts_in_mesh = []
    for hid in host_assignments:
        h = db.query(Host).filter_by(id=hid).first()
        if h:
            hosts_in_mesh.append(h)
    same_pool = (
        len({h.storage_pool_id for h in hosts_in_mesh if h.storage_pool_id}) <= 1
    )
    host_ips = {}
    for h in hosts_in_mesh:
        if same_pool and h.private_ip:
            host_ips[h.id] = h.private_ip
        else:
            host_ips[h.id] = h.ip_address
    return host_ips


def _deploy_vms_on_host(
    host, project_id, project, host_vms, topology, vni_map, db, mtu_map=None
):
    pool = _get_host_pool(host, db)
    host_label = f"{host.ip_address} ({len(host_vms)} VMs)"
    vm_node_ids = {vm["node_id"] for vm in host_vms}

    _update_deploy_progress(project_id, "images", f"caching images on {host_label}")
    logger.info("Deploy %s: caching images on %s", project_id[:8], host_label)
    _prepare_topology_library_refs(topology, db, project)
    failed = cache_library_images(topology, host, db)
    if failed:
        return (
            f"image caching failed on {host_label}: {', '.join(failed)} "
            "— disk/pattern source not reachable"
        )

    _update_deploy_progress(project_id, "seeds", f"creating seed ISOs on {host_label}")
    logger.info("Deploy %s: creating seeds on %s", project_id[:8], host_label)
    host_topo = _filter_topology_for_host(topology, vm_node_ids)
    _create_seed_isos_via_troshkad(host, project_id, host_topo, pool)

    err = _create_multihost_disks(
        host, project_id, host_vms, topology, pool, host_label
    )
    if err:
        return err

    _clean_stale_domains(host, project_id, host_vms, host_label)

    clock_offset = None
    # No clock backdating for OCP recert deploys — certs are valid 5–10y so the
    # cluster boots at real time (see _deploy_init_context).
    if project.clock_target and not (
        _is_pattern_deploy(topology) and _is_ocp_topology(topology)
    ):
        from app.services.clock_service import compute_clock_offset

        clock_offset = compute_clock_offset(project.clock_target)

    return _define_multihost_vms(
        host,
        project_id,
        host_vms,
        topology,
        vni_map,
        pool,
        clock_offset,
        host_label,
        mtu_map,
    )


def _create_multihost_disks(host, project_id, host_vms, topology, pool, host_label):
    _update_deploy_progress(project_id, "disks", f"creating disks on {host_label}")
    logger.info("Deploy %s: creating disks on %s", project_id[:8], host_label)
    disk_jobs = []
    for vm in host_vms:
        vm_disks = _find_vm_disks(vm["node_id"], topology)
        job_ids = _create_vm_disks_via_troshkad(host, project_id, vm, vm_disks, pool)
        disk_jobs.extend(job_ids if isinstance(job_ids, list) else [])
    for jid in disk_jobs:
        job = wait_for_job(host, jid, timeout=900)
        if job.get("status") == "failed":
            error = job.get("result", {}).get("error", "unknown")
            return f"Disk creation failed on {host_label}: {error}"
    return None


def _clean_stale_domains(host, project_id, host_vms, host_label):
    _update_deploy_progress(project_id, "vms", f"defining VMs on {host_label}")
    logger.info("Deploy %s: defining VMs on %s", project_id[:8], host_label)
    for vm in host_vms:
        domain_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            j = start_job(host, "/vm/info", {"name": domain_name})
            r = wait_for_job(host, j, timeout=10)
            if r.get("result", {}).get("state"):
                logger.info(
                    "Deploy %s: stale domain %s on %s, removing",
                    project_id[:8],
                    domain_name,
                    host_label,
                )
                try:
                    d = start_job(host, _VMS_DESTROY_PATH, {"domain_name": domain_name})
                    wait_for_job(host, d, timeout=60)
                except TroshkadError:
                    pass
        except TroshkadError:
            pass


def _define_multihost_vms(
    host,
    project_id,
    host_vms,
    topology,
    vni_map,
    pool,
    clock_offset,
    host_label,
    mtu_map=None,
):
    for vm in host_vms:
        job_id = _create_vm_via_troshkad(
            host,
            project_id,
            vm,
            topology,
            vni_map,
            pool,
            clock_offset=clock_offset,
            mtu_map=mtu_map,
        )
        if not job_id:
            continue
        job = wait_for_job(host, job_id, timeout=300)
        if job.get("status") == "failed":
            error = job.get("result", {}).get("error", "unknown")
            return f"VM creation failed on {host_label}: {error}"
        dom_uuid = job.get("result", {}).get("domain_uuid", "")
        if dom_uuid:
            for n in topology.get("nodes", []):
                if n["id"] == vm["node_id"]:
                    n.setdefault("data", {})["domainUuid"] = dom_uuid
                    break
    return None


def _start_multihost_vms(project_id, vm_id_set_by_host, topology, db):
    _update_deploy_progress(project_id, "starting", "starting VMs")
    logger.info(
        "Deploy %s: starting VMs across %d hosts",
        project_id[:8],
        len(vm_id_set_by_host),
    )
    for host_id, vm_node_ids in vm_id_set_by_host.items():
        host = db.query(Host).filter_by(id=host_id).first()
        if not host:
            continue
        host_topo = _filter_topology_for_host(topology, vm_node_ids)
        start_failures = _start_vms_via_troshkad(host, project_id, host_topo)
        if start_failures:
            failed_names = ", ".join(name for name, _ in start_failures)
            logger.warning(
                "Deploy %s: some VMs failed to start on %s: %s",
                project_id[:8],
                host.ip_address,
                failed_names,
            )


def _multihost_fail(project, db, project_id: str, msg: str) -> None:
    project.state = "error"
    project.deploy_error = msg
    db.commit()
    _delete_deploy_progress(project_id)


def _deploy_multihost_networks(
    db, project, project_id, network_host, topology, vni_map, host_assignments
) -> bool:
    """Set up primary + remote networks for multi-host deploy. False on failure."""
    _update_deploy_progress(
        project_id, "networks", "setting up networks on network host"
    )
    logger.info(
        "Deploy %s: setting up networks on network host %s",
        project_id[:8],
        network_host.id[:8],
    )
    with _get_network_lock(network_host.id):
        net_result = _setup_networks_via_troshkad(
            network_host, topology, vni_map, db, project_id
        )
    if net_result is not True:
        logger.error("Deploy %s: network setup failed: %s", project_id[:8], net_result)
        _multihost_fail(project, db, project_id, f"Network setup failed: {net_result}")
        return False

    _update_deploy_progress(
        project_id, "remote-networks", "setting up VXLAN on remote hosts"
    )
    logger.info("Deploy %s: setting up VXLAN on remote hosts", project_id[:8])
    if not _setup_remote_networks(db, project, host_assignments, vni_map, topology):
        _multihost_fail(project, db, project_id, "Remote network setup failed")
        return False
    return True


def _deploy_multihost_vms(
    db, project, project_id, topology, vni_map, mtu_map, all_vms, vm_id_set_by_host
) -> bool:
    """Deploy VMs on each assigned host. False on failure."""
    for host_id, vm_node_ids in vm_id_set_by_host.items():
        host = db.query(Host).filter_by(id=host_id).first()
        if not host:
            continue
        host_vms = [v for v in all_vms if v["node_id"] in vm_node_ids]
        err = _deploy_vms_on_host(
            host, project_id, project, host_vms, topology, vni_map, db, mtu_map
        )
        if err:
            _multihost_fail(project, db, project_id, err)
            return False
    return True


def _deploy_multihost(project_id: str, project, db, mtu_map: dict | None = None):
    """Multi-host deploy orchestration: mesh → networks → VMs per host."""
    logger.info("Deploy %s: starting multi-host orchestration", project_id[:8])

    host_assignments = _build_multihost_assignments(project)
    if not host_assignments:
        logger.error("Deploy %s: no host assignments found", project_id[:8])
        project.state = "error"
        project.deploy_error = "No host assignments found for multi-host deploy"
        db.commit()
        return

    host_ips = _resolve_multihost_ips(host_assignments, db)
    topology = project.topology or {}
    vni_map = project.vni_map or {}

    _update_deploy_progress(project_id, "mesh", "setting up WireGuard mesh")
    logger.info(
        "Deploy %s: setting up mesh across %d hosts",
        project_id[:8],
        len(host_assignments),
    )
    if not _setup_mesh(db, project, host_assignments, host_ips):
        _multihost_fail(project, db, project_id, "Mesh setup failed")
        return

    network_host_id = project.mesh_network_host_id
    network_host = db.query(Host).filter_by(id=network_host_id).first()
    if not network_host:
        logger.error(
            "Deploy %s: network host %s not found", project_id[:8], network_host_id[:8]
        )
        _multihost_fail(project, db, project_id, "Network host not found")
        return

    if not _deploy_multihost_networks(
        db, project, project_id, network_host, topology, vni_map, host_assignments
    ):
        return

    all_vms = _extract_vms(topology)
    vm_id_set_by_host: dict[str, set[str]] = {}
    for vm_node_id, hid in (project.host_assignments or {}).items():
        vm_id_set_by_host.setdefault(hid, set()).add(vm_node_id)

    if not _deploy_multihost_vms(
        db, project, project_id, topology, vni_map, mtu_map, all_vms, vm_id_set_by_host
    ):
        return

    project.topology = topology
    db.commit()

    _start_multihost_vms(project_id, vm_id_set_by_host, topology, db)

    project.state = "active"
    project.deploy_error = None
    _stamp_effective_dns_ips(topology, kubevirt=False)
    project.deployed_topology = topology
    db.commit()
    _delete_deploy_progress(project_id)
    logger.info("Deploy %s: multi-host deploy complete", project_id[:8])
    notify_project(project_id, {"type": "project-state", "state": "active"})


_ROUTE_ACCESS_PORTS = frozenset({80, 443, 6443})


def _is_route_access_forward(pf: dict) -> bool:
    """True when this gateway forward is served by an OpenShift Route.

    Web (80/443) and kube-apiserver (intPort 6443, any gateway listen key
    including 6444+) are Route-managed on ocpvirt/kubevirt.
    """
    ext = str(pf.get("extPort") or "").strip()
    if ext in ("80", "443", "6443"):
        return True
    return str(pf.get("intPort") or "").strip() == "6443"


def _should_skip_route_eip(provider, topology, canvas_id, project_id):
    """Skip MetalLB/EIP allocation when all forwards use OCP Routes (ocpvirt/kubevirt)."""
    if provider.type not in ("ocpvirt", "kubevirt"):
        return False
    forwards: list = []
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") == "gateway":
            forwards = node_data.get("portForwards", []) or []
            break
    bound = [pf for pf in forwards if pf.get("extIpId") == canvas_id]
    # A bound forward that isn't route-served genuinely needs the EIP.
    if any(not _is_route_access_forward(pf) for pf in bound):
        return False
    # Skip when the EIP is unused because OCP Routes handle everything: either a
    # bound forward is route-served, or nothing binds it yet the gateway still has
    # route-access forwards (all extIpId-stripped → the stray-EIP case). An empty
    # gateway (no route-access forwards) is NOT our call to skip.
    if bound or any(_is_route_access_forward(pf) for pf in forwards):
        logger.info(
            "Deploy %s: skipping EIP for %s — all ports handled by Routes",
            project_id[:8],
            canvas_id[:8],
        )
        return True
    return False


def _should_skip_ocpvirt_eip(provider, topology, canvas_id, project_id):
    """Backward-compatible alias."""
    return _should_skip_route_eip(provider, topology, canvas_id, project_id)


def _clear_route_only_eip(db, project_id, canvas_id, ext_ip):
    """Release MetalLB EIP when all forwards use OCP Routes instead."""
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import release_eip

    existing = (
        db.query(ElasticIp)
        .filter_by(project_id=project_id, canvas_eip_id=canvas_id)
        .first()
    )
    if existing:
        try:
            release_eip(db, existing)
            logger.info(
                "Deploy %s: released route-only EIP %s",
                project_id[:8],
                canvas_id[:8],
            )
        except Exception:
            logger.exception(
                "Deploy %s: failed to release route-only EIP %s (non-fatal)",
                project_id[:8],
                canvas_id[:8],
            )
    for key in ("ip", "_private_ip", "_transit_port_map", "state"):
        ext_ip.pop(key, None)


def _allocate_single_eip(s, provider, project_id, host, ext_ip, topology):
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import (
        allocate_eip,
        allocate_transit_ports,
        associate_eip,
    )
    from app.services.providers import get_provider_driver

    canvas_id = ext_ip.get("id", "")
    existing = (
        s.query(ElasticIp)
        .filter_by(project_id=project_id, canvas_eip_id=canvas_id)
        .first()
    )
    eip = (
        existing if existing else allocate_eip(s, provider, project_id, canvas_id, host)
    )
    if eip.state != "associated":
        associate_eip(s, eip, host)
    ext_ip["ip"] = eip.public_ip
    ext_ip["_private_ip"] = eip.private_ip

    if provider.type != "ec2" and not eip.port_map:
        pf_for_eip = _find_gateway_port_forwards(topology, canvas_id, provider.type)
        if pf_for_eip:
            port_map = allocate_transit_ports(s, eip, host, pf_for_eip)
            driver = get_provider_driver(provider)
            driver.update_eip_ports(
                provider,
                host,
                eip.allocation_id,
                [
                    {
                        "port": int(ep),
                        "targetPort": tp,
                        "name": f"pf-{ep}",
                    }
                    for ep, tp in port_map.items()
                ],
            )
    if eip.port_map:
        ext_ip["_transit_port_map"] = eip.port_map


def _deploy_allocate_eips(s, project_id, project, host, topology, external_ips):
    _checkpoint(s, project_id, "eips")
    _update_deploy_progress(project_id, "eips", "allocating elastic IPs")
    logger.info("Deploy %s: allocating %d EIPs", project_id[:8], len(external_ips))

    from app.models.provider import Provider

    provider = (
        s.query(Provider).filter_by(id=project.provider_id).first()
        if project.provider_id
        else None
    )
    if not provider and host.provider_id:
        provider = s.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return "No provider configured for EIP allocation"

    for ext_ip in external_ips:
        canvas_id = ext_ip.get("id", "")
        if _should_skip_route_eip(provider, topology, canvas_id, project_id):
            _clear_route_only_eip(s, project_id, canvas_id, ext_ip)
            ext_ip["_skip"] = True
            continue
        _allocate_single_eip(s, provider, project_id, host, ext_ip, topology)

    for ext_ip in external_ips:
        ext_ip.pop("_skip", None)
    project.topology = topology
    s.commit()
    notify_project(
        project_id,
        {"type": "external-ips-updated", "externalIps": external_ips},
    )
    return None


def _deploy_setup_lb(host, project_id, topology, vni_map):
    from app.services.vxlan import build_host_network_config as _build_net_config

    _net_config = _build_net_config(topology, vni_map, [])
    lb_config = _net_config.get("loadbalancer")
    if not lb_config or not lb_config.get("frontends"):
        return lb_config
    _update_deploy_progress(project_id, "load balancer", "starting HAProxy")
    logger.info("Deploy %s: setting up load balancer", project_id[:8])
    ns = f"troshka-{project_id[:8]}"
    lb_ip = lb_config.get("lb_ip", "")
    if not lb_ip:
        net_list = _net_config.get("networks", [])
        if net_list:
            import ipaddress as _ipa

            first_cidr = net_list[0].get("dhcp_config", {}).get("gateway", "")
            if first_cidr:
                try:
                    lb_ip = str(_ipa.IPv4Address(first_cidr) + 1)
                except ValueError:
                    pass
    lb_params = {
        "ns": ns,
        "project_id": project_id,
        "frontends": lb_config["frontends"],
        "backends": lb_config["backends"],
        "lb_ip": lb_ip,
    }
    try:
        lb_job = start_job(host, "/lb/setup", lb_params)
        wait_for_job(host, lb_job, timeout=30)
    except TroshkadError as e:
        logger.warning("Deploy %s: LB setup failed: %s", project_id[:8], e)
    return lb_config


def _collect_gateway_sg_rules(gateway_node, project_id):
    """Collect security group rules from gateway port forwards."""
    rules = []
    if (
        gateway_node
        and gateway_node.get("data", {}).get("gatewayMode") == "nat-portforward"
    ):
        for pf in gateway_node.get("data", {}).get("portForwards", []):
            if pf.get("extPort"):
                rules.append(
                    {
                        "project_id": project_id,
                        "ext_port": int(pf["extPort"]),
                        "protocol": "tcp",
                    }
                )
    return rules


def _deploy_sync_sg_rules(s, project_id, project, host, topology, lb_config):
    from app.models.provider import Provider as _Prov
    from app.services.eip_service import sync_security_group_rules

    _provider = (
        s.query(_Prov).filter_by(id=project.provider_id).first()
        if project.provider_id
        else None
    )
    if not _provider and host.provider_id:
        _provider = s.query(_Prov).filter_by(id=host.provider_id).first()
    if not _provider:
        return
    gateway_node = next(
        (
            n
            for n in topology.get("nodes", [])
            if n.get("type") == "networkNode"
            and n.get("data", {}).get("subtype") == "gateway"
        ),
        None,
    )
    desired_sg = _collect_gateway_sg_rules(gateway_node, project_id)
    if lb_config and lb_config.get("frontends") and lb_config.get("external", True):
        for fe in lb_config["frontends"]:
            desired_sg.append(
                {
                    "project_id": project_id,
                    "ext_port": int(fe["bindPort"]),
                    "protocol": "tcp",
                }
            )
    if desired_sg:
        sync_security_group_rules(s, _provider, desired_sg)


def _find_gateway_connected_network(topology, gateway_id):
    """Find the network node connected to a gateway node."""
    nodes_by_id = {n["id"]: n for n in topology.get("nodes", [])}
    for edge in topology.get("edges", []):
        if edge.get("source") == gateway_id:
            target = nodes_by_id.get(edge.get("target", ""))
            if target and target.get("type") == "networkNode":
                return target
    return None


def _find_gateway_ip(topology):
    """Find the gateway IP from the topology by locating the gateway node's connected network."""
    import ipaddress

    gateway = next(
        (n for n in topology.get("nodes", []) if n.get("type") == "gatewayNode"), None
    )
    if not gateway:
        return None
    net_node = _find_gateway_connected_network(topology, gateway["id"])
    if not net_node:
        return None
    cidr = net_node.get("data", {}).get("cidr", "192.168.1.0/24")
    network = ipaddress.ip_network(cidr, strict=False)
    return str(network.network_address + 1)


def _deploy_inject_gateway_ip(topology, project_id):
    gateway_ip = _find_gateway_ip(topology)
    if gateway_ip:
        for node in topology.get("nodes", []):
            if node.get("type") == "vmNode" and node.get("data", {}).get("cloudInit"):
                node["data"]["gateway_ip"] = gateway_ip
        logger.info(
            "Deploy %s: injected gateway_ip %s into VM cloud-init data",
            project_id[:8],
            gateway_ip,
        )


def _lookup_transit_port(topology, pf) -> int | None:
    """Return EIP transit port for a gateway port forward, if allocated."""
    ext_ip_id = pf.get("extIpId", "")
    ext_port = str(pf.get("extPort", ""))
    for ext_ip in topology.get("externalIps", []):
        if ext_ip.get("id") != ext_ip_id:
            continue
        port_map = ext_ip.get("_transit_port_map") or {}
        tp = port_map.get(ext_port)
        return int(tp) if tp is not None else None
    return None


def _create_one_gateway_route(
    s,
    driver,
    provider,
    host,
    project_id,
    topology,
    pf,
    lb_used,
    allocated_this_pass,
):
    """Create one OCP Route for a port-forward. Returns (endpoint, showroom_result, lb_used)."""
    from app.services.deploy_topology import is_ops_infra_ip, is_showroom_infra_ip
    from app.services.eip_service import allocate_standalone_transit_port
    from app.services.providers.ocpvirt import used_transit_ports_on_host

    ext_port = int(pf.get("extPort", 0))
    int_ip = pf.get("intIp", "")
    int_port = int(pf.get("intPort", ext_port))
    vm_name = _find_vm_name_by_ip(topology, int_ip)
    if provider.type == "ocpvirt":
        transit_port = _lookup_transit_port(topology, pf)
        setup_dnat = (
            transit_port is None
            or is_showroom_infra_ip(int_ip)
            or is_ops_infra_ip(int_ip)
        )
        if transit_port is None:
            if lb_used is None:
                lb_used = used_transit_ports_on_host(provider, host)
            transit_port = allocate_standalone_transit_port(
                s, host, extra_used=lb_used | allocated_this_pass
            )
            allocated_this_pass.add(transit_port)
        result = driver.create_route_access(
            provider,
            host,
            project_id,
            vm_name,
            int_ip,
            ext_port,
            int_port,
            transit_port=transit_port,
            setup_dnat=setup_dnat,
        )
    else:
        result = driver.create_route_access(
            provider,
            host,
            project_id,
            vm_name,
            int_ip,
            ext_port,
            int_port,
        )
    endpoint = {
        "vmName": vm_name,
        "vmIp": int_ip,
        "port": ext_port,
        "type": "route",
        "hostname": result["hostname"],
    }
    showroom = result if is_showroom_infra_ip(int_ip) else None
    logger.info(
        "Deploy %s: created Route for %s:%d → %s",
        project_id[:8],
        vm_name,
        ext_port,
        result["hostname"],
    )
    return endpoint, showroom, lb_used


def _create_routes_for_gateway(
    s, driver, provider, host, project_id, node_data, topology
):
    """Create OCP Routes for routable port forwards and return endpoint list."""
    external_endpoints = []
    showroom_route = None
    lb_used: set[int] | None = None
    allocated_this_pass: set[int] = set()
    for pf in node_data.get("portForwards", []):
        if not _is_route_access_forward(pf):
            continue
        try:
            endpoint, showroom, lb_used = _create_one_gateway_route(
                s,
                driver,
                provider,
                host,
                project_id,
                topology,
                pf,
                lb_used,
                allocated_this_pass,
            )
            external_endpoints.append(endpoint)
            if showroom:
                showroom_route = showroom
        except Exception:
            logger.warning(
                "Deploy %s: Route creation failed for %s:%s, continuing",
                project_id[:8],
                pf.get("intIp"),
                pf.get("extPort"),
                exc_info=True,
            )
    _create_app_proxy_routes(driver, provider, project_id, topology, showroom_route)
    return external_endpoints


def _ns_from_showroom_hostname(hostname: str) -> str:
    """Extract the project namespace from the showroom route's auto-generated host
    ``<route-name>-<ns>.apps.<cluster>``, so app-proxy public hosts can be computed
    as ``tpf-<pid>-<code>-<ns>.<apps-domain>``. '' if not derivable.

    Current route names omit the port (``showroom-<ns>``,
    ``troshka-pf-<pid>-showroom-<ns>``). Legacy names included the forwarded port
    (``rt-showroom-80-<ns>``, ``troshka-pf-<pid>-showroom-443-<ns>``); those still
    parse via the first pure-numeric label.
    """
    import re

    first_label = (hostname or "").split(".", 1)[0]
    if not first_label:
        return ""

    # Short kubevirt name: showroom-<ns> (not showroom-<port>-<ns>)
    m = re.match(r"^showroom-(.+)$", first_label)
    if m and not re.match(r"^showroom-\d+-", first_label):
        return m.group(1)

    # Short ocpvirt name: troshka-pf-<pid>-showroom-<ns>
    m = re.match(r"^troshka-pf-[a-f0-9]+-showroom-(.+)$", first_label)
    if m and not re.match(r"^troshka-pf-[a-f0-9]+-showroom-\d+-", first_label):
        return m.group(1)

    # Legacy: route name ends in the showroom's forwarded port
    m = re.search(r"-\d+-", first_label)
    return first_label[m.end() :] if m else ""


def _create_app_proxy_routes(driver, provider, project_id, topology, showroom_route):
    """Create a public route per app-proxy host (console/oauth) cloning the showroom
    route, and fill the console tab URL. No-op unless the showroom has proxy_hosts.

    Routes use short auto-generated hostnames (no spec.host), so no
    routes/custom-host permission is required (the restricted RHDP sandbox denies
    it). The public host OpenShift assigns is deterministic:
    ``tpf-<pid>-<code>-<ns>.<apps-domain>``."""
    from app.services.showroom_scaffold import (
        app_proxy_internal_hosts,
        app_proxy_route_name,
        derive_apps_domain,
    )

    if not showroom_route or not hasattr(driver, "create_app_proxy_route"):
        return
    showroom_node = next(
        (n for n in topology.get("nodes", []) if n.get("data", {}).get("isShowroom")),
        None,
    )
    if not showroom_node:
        return
    hosts = app_proxy_internal_hosts(showroom_node["data"].get("showroomTabs", []))
    if not hosts:
        return
    apps_domain = derive_apps_domain(showroom_route.get("hostname", ""))
    namespace = _ns_from_showroom_hostname(showroom_route.get("hostname", ""))
    src_route = showroom_route.get("route_name")
    if not apps_domain or not src_route or not namespace:
        return
    for internal in hosts:
        route_name = app_proxy_route_name(project_id, internal)
        try:
            driver.create_app_proxy_route(provider, project_id, route_name, src_route)
            logger.info(
                "Deploy %s: app-proxy route %s → %s",
                project_id[:8],
                route_name,
                internal,
            )
        except Exception:
            logger.warning(
                "Deploy %s: app-proxy route failed for %s",
                project_id[:8],
                internal,
                exc_info=True,
            )
    _fill_showroom_app_proxy_urls(
        showroom_node,
        project_id,
        apps_domain,
        namespace,
        access_token=str(
            topology.get("_showroom_access_token")
            or (showroom_node.get("data") or {}).get("_showroom_access_token")
            or ""
        ).strip()
        or None,
    )


def _fill_showroom_app_proxy_urls(
    showroom_node, project_id, apps_domain, namespace, access_token: str | None = None
):
    """Substitute the __TROSHKA_APP_PROXY__ placeholder in the showroom pod's baked
    ui-config (UI_CONFIG_B64 init env) with the deterministic public host URL."""
    import base64

    from app.services.showroom_scaffold import fill_app_proxy_tab_urls

    for ic in showroom_node.get("data", {}).get("initContainers", []):
        for ev in ic.get("envVars", []):
            if ev.get("key") != "UI_CONFIG_B64":
                continue
            try:
                ui = base64.b64decode(ev["value"]).decode()
            except Exception:
                continue
            filled = fill_app_proxy_tab_urls(
                ui, project_id, apps_domain, namespace, access_token=access_token
            )
            if filled != ui:
                ev["value"] = base64.b64encode(filled.encode()).decode()


def _fill_showroom_app_proxy_urls_eip(
    showroom_node, project_id, eip, access_token: str | None = None
) -> str | None:
    """Cloud: fill app-proxy placeholders with sslip.io hosts aimed at the EIP.

    Returns the filled ui-config yaml (or None if nothing to fill).
    """
    import base64

    from app.services.showroom_scaffold import fill_app_proxy_tab_urls_eip

    filled_out = None
    for ic in showroom_node.get("data", {}).get("initContainers", []):
        for ev in ic.get("envVars", []):
            if ev.get("key") != "UI_CONFIG_B64":
                continue
            try:
                ui = base64.b64decode(ev["value"]).decode()
            except Exception:
                continue
            filled = fill_app_proxy_tab_urls_eip(
                ui, project_id, eip, access_token=access_token
            )
            if filled != ui:
                ev["value"] = base64.b64encode(filled.encode()).decode()
                filled_out = filled
    return filled_out


def _patch_live_showroom_ui_config(host, project_id, filled_yaml: str):
    """Write filled ui-config into the running showroom volume."""
    import base64

    b64 = base64.b64encode(filled_yaml.encode()).decode()
    cname = f"troshka-{project_id[:8]}-showroom-proxy"
    try:
        jid = start_job(
            host,
            _CONTAINERS_EXEC_PATH,
            {
                "container_name": cname,
                "command": [
                    "sh",
                    "-c",
                    f"echo {b64} | base64 -d > /showroom/www/ui-config.yml && "
                    "cp /showroom/www/ui-config.yml /showroom/repo/ui-config.yml "
                    "2>/dev/null || true",
                ],
            },
            request_timeout=30,
        )
        wait_for_job(host, jid, timeout=60)
    except Exception:
        logger.warning(
            "Deploy %s: live ui-config write failed", project_id[:8], exc_info=True
        )


def _resolve_project_provider(s, host, project):
    from app.models.host import Host
    from app.models.provider import Provider

    if host and host.provider_id:
        provider = s.query(Provider).filter_by(id=host.provider_id).first()
        if provider:
            return provider
    if project and project.provider_id:
        provider = s.query(Provider).filter_by(id=project.provider_id).first()
        if provider:
            return provider
    if project and project.host_id:
        project_host = s.query(Host).filter_by(id=project.host_id).first()
        if project_host and project_host.provider_id:
            return s.query(Provider).filter_by(id=project_host.provider_id).first()
    return None


def _gateway_eip_id_for_forwards(topology: dict, node_data: dict) -> str:
    """Pick an extIpId for auto-added API port forwards on an existing gateway.

    Showroom-only gateways often have no EIP slot (Routes handle access). Still
    need a stable placeholder so ensure can attach API listen keys.
    """
    for pf in node_data.get("portForwards") or []:
        eip = str(pf.get("extIpId") or "").strip()
        if eip:
            return eip
    for eip in topology.get("externalIps") or []:
        eid = str(eip.get("id") or "").strip()
        if eid:
            return eid
    return "route-api"


def _ensure_topology_ocp_api_port_forwards(topology: dict) -> bool:
    """Add missing OCP API listen forwards on gateway nodes. Returns True if mutated."""
    from app.services.template_loader import ensure_ocp_api_port_forwards

    clusters = topology.get("clusters") or []
    if not clusters:
        return False
    changed = False
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") != "gateway":
            continue
        eip_id = _gateway_eip_id_for_forwards(topology, node_data)
        if not eip_id:
            continue
        pfs = list(node_data.get("portForwards") or [])
        before = len(pfs)
        ensure_ocp_api_port_forwards(pfs, eip_id, clusters)
        if len(pfs) != before:
            node_data["portForwards"] = pfs
            changed = True
    return changed


def _deploy_create_provider_routes(s, project_id, topology, host=None, project=None):
    """Create OCP Routes for routable port forwards on ocpvirt and kubevirt native."""
    provider = _resolve_project_provider(s, host, project)
    if not provider or provider.type not in ("ocpvirt", "kubevirt"):
        return
    from app.services.providers import get_provider_driver

    if _ensure_topology_ocp_api_port_forwards(topology):
        logger.info(
            "Deploy %s: ensured OCP API port-forwards on gateway",
            project_id[:8],
        )
    driver = get_provider_driver(provider)
    for node in topology.get("nodes", []):
        node_data = node.get("data", {})
        if node_data.get("subtype") != "gateway":
            continue
        external_endpoints = _create_routes_for_gateway(
            s, driver, provider, host, project_id, node_data, topology
        )
        if external_endpoints:
            node_data["externalEndpoints"] = external_endpoints


def _deploy_create_ocpvirt_routes(s, host, project_id, topology):
    """Backward-compatible wrapper."""
    _deploy_create_provider_routes(s, project_id, topology, host=host)


def _showroom_route_target(topology):
    """Return (node_name, ext_port) that named the showroom's OCP Route at deploy, or
    None. Mirrors _create_routes_for_gateway so redeploy resolves the same Route."""
    from app.services.deploy_topology import _is_showroom_node, is_showroom_infra_ip

    # Find showroom node name
    showroom_name = None
    for node in topology.get("nodes", []):
        if _is_showroom_node(node):
            showroom_name = node.get("data", {}).get("name", "showroom")
            break

    # Guard: no showroom node = no route (prevents (None, port) tuple on stray PF)
    if showroom_name is None:
        return None

    # Find gateway PF targeting terminator
    for node in topology.get("nodes", []):
        if node.get("data", {}).get("subtype") != "gateway":
            continue
        for pf in node["data"].get("portForwards", []):
            int_ip = pf.get("intIp", "")
            ext_port = int(pf.get("extPort", 0))
            if is_showroom_infra_ip(int_ip) and ext_port in _ROUTE_ACCESS_PORTS:
                return showroom_name, ext_port
    return None


def _recreate_showroom_app_proxy(s, host, project, project_id, topology):
    """After a showroom container redeploy, (re)create the app-proxy console/oauth
    routes and refill the showroom tab URLs. The showroom Route itself already
    exists (only the pod was recreated), so we resolve it rather than recreate it —
    recreating would re-allocate transit ports and leak DNAT rules."""
    provider = _resolve_project_provider(s, host, project)
    if not provider or provider.type not in ("ocpvirt", "kubevirt"):
        return
    from app.services.providers import get_provider_driver

    driver = get_provider_driver(provider)
    target = _showroom_route_target(topology)
    if not target:
        return
    vm_name, port = target
    showroom_route = driver.find_showroom_route(provider, project_id, vm_name, port)
    if showroom_route:
        _create_app_proxy_routes(driver, provider, project_id, topology, showroom_route)


def _detect_pattern_id(topology):
    """Return the pattern ID from the first storage node, or None."""
    for node in topology.get("nodes", []):
        if node.get("type") == "storageNode":
            pattern_id = node.get("data", {}).get("patternId")
            if pattern_id:
                return pattern_id
    return None


def _deploy_pull_container_images(host, project_id, topology, s):
    containers = _extract_containers(topology)
    logger.info(
        "Deploy %s: found %d containers to pull", project_id[:8], len(containers)
    )
    if not containers:
        return
    is_pattern_deploy = _is_pattern_deploy(topology)
    pattern_id = _detect_pattern_id(topology) if is_pattern_deploy else None

    _update_deploy_progress(
        project_id, step="container_pull", detail="Pulling container images..."
    )
    logger.info("Deploy %s: pulling container images", project_id[:8])
    for ctr in containers:
        if ctr.get("is_pod"):
            _pull_pod_images(host, ctr, s)
            continue
        if not ctr["image"]:
            continue
        if is_pattern_deploy and pattern_id:
            _load_container_from_pattern(host, project_id, ctr, pattern_id)
        else:
            _pull_single_container_image(host, ctr, s)


def _pull_pod_images(host, ctr, s):
    all_images = set()
    for ic in ctr.get("init_containers", []):
        if ic.get("image"):
            all_images.add(ic["image"])
    for pc in ctr.get("pod_containers", []):
        if pc.get("image"):
            all_images.add(pc["image"])
    for img in all_images:
        pull_params = {"image": img}
        _add_registry_creds(pull_params, ctr, s)
        job_id = start_job(host, "/containers/pull", pull_params)
        wait_for_job(host, job_id, timeout=600)


def _pull_single_container_image(host, ctr, s):
    pull_params = {"image": ctr["image"]}
    _add_registry_creds(pull_params, ctr, s)
    job_id = start_job(host, "/containers/pull", pull_params)
    wait_for_job(host, job_id, timeout=600)


def _add_registry_creds(pull_params, ctr, s):
    cred_id = ctr.get("registry_credential_id")
    if not cred_id:
        return
    from app.core.encryption import decrypt
    from app.models.registry_credential import RegistryCredential

    cred = s.query(RegistryCredential).filter_by(id=cred_id).first()
    if cred:
        pull_params["registry"] = cred.registry_url
        pull_params["username"] = cred.username
        pull_params["password"] = decrypt(cred.password)


def _load_container_from_pattern(host, project_id, ctr, pattern_id):
    from app.services.s3_storage import _bucket, s3_creds_for_host

    tar_filename = f"container-{ctr['node_id'][:8]}-image.tar.gz"
    cache_path = f"/var/lib/troshka/local/cache/patterns/{pattern_id}/{tar_filename}"
    s3_key = f"patterns/{pattern_id}/{tar_filename}"
    creds = s3_creds_for_host()
    logger.info(
        "Deploy %s: downloading container image %s from pattern cache",
        project_id[:8],
        ctr["image"],
    )
    job_id = start_job(
        host,
        "/images/cache",
        {
            "url": f"s3://{_bucket()}/{s3_key}",
            "cache_path": cache_path,
            "aws_access_key_id": creds.get("access_key_id", ""),
            "aws_secret_access_key": creds.get("secret_access_key", ""),
            "aws_region": creds.get("region", "us-east-1"),
            "aws_endpoint_url": creds.get("endpoint_url", ""),
        },
    )
    wait_for_job(host, job_id, timeout=600)
    logger.info(
        "Deploy %s: loading container image %s from cache",
        project_id[:8],
        ctr["image"],
    )
    job_id = start_job(host, "/containers/load-image", {"input_path": cache_path})
    wait_for_job(host, job_id, timeout=300)


def _deploy_validate_bmc(project_id, topology):
    _ = project_id
    bmc_network_exists = any(
        n.get("type") == "networkNode" and n.get("data", {}).get("networkType") == "bmc"
        for n in topology.get("nodes", [])
    )
    if not bmc_network_exists:
        return None
    missing_bmc_ips = [
        n["data"].get("name", n["id"][:8])
        for n in topology.get("nodes", [])
        if n.get("type") == "vmNode"
        and n.get("data", {}).get("bmcEnabled")
        and not n.get("data", {}).get("bmcIp")
    ]
    if missing_bmc_ips:
        return f"BMC-enabled VMs missing BMC IP: {', '.join(missing_bmc_ips)}"
    return None


def _enqueue_container_volume_disk_jobs(host, project_id, topology, pool, disk_jobs):
    """Enqueue /disks/create jobs for container volume disks."""
    for ctr in _extract_containers(topology):
        ctr_vols = _find_container_volumes(ctr["node_id"], topology, project_id, pool)
        for vol in ctr_vols:
            disk_node = next(
                (n for n in topology.get("nodes", []) if n["id"] == vol["node_id"]),
                None,
            )
            disk_data = (disk_node or {}).get("data", {})
            disk_info = {
                "source": disk_data.get("source"),
                "patternId": disk_data.get("patternId"),
                "patternDiskId": disk_data.get("patternDiskId"),
                "format": disk_data.get("format", "raw"),
                "node_id": vol["node_id"],
            }
            params = {
                "path": vol["disk_path"],
                "size_gb": vol["size_gb"],
                "format": "raw",
            }
            backing = _resolve_disk_backing(disk_info, pool)
            if backing:
                params["backing_file"] = backing
            disk_jobs.append(start_job(host, "/disks/create", params))


def _wait_disk_create_jobs(host, project_id, disk_jobs) -> None:
    """Wait for all disk-create jobs; raise TroshkadError on failure."""
    for di, jid in enumerate(disk_jobs):
        try:
            _update_deploy_progress(
                project_id, "creating disks", f"{di}/{len(disk_jobs)}"
            )
            job = wait_for_job(host, jid, timeout=900)
            if job.get("status") == "failed":
                raise TroshkadError(
                    f"Disk creation failed: {job.get('result', {}).get('error', 'unknown')}"
                )
        except TroshkadError as e:
            logger.exception("Deploy %s: disk creation failed: %s", project_id[:8], e)
            raise


def _deploy_create_disks(host, project_id, topology, pool):
    vms = _extract_vms(topology)
    disk_items = _build_disk_progress_items(vms)
    _update_deploy_progress(
        project_id, "creating disks", "preparing VM disks", items=disk_items
    )
    disk_jobs = []
    for vm in vms:
        vm_disks = _find_vm_disks(vm["node_id"], topology)
        job_ids = _create_vm_disks_via_troshkad(host, project_id, vm, vm_disks, pool)
        disk_jobs.extend(job_ids if isinstance(job_ids, list) else [])
    _enqueue_container_volume_disk_jobs(host, project_id, topology, pool, disk_jobs)
    _wait_disk_create_jobs(host, project_id, disk_jobs)
    return vms


def _detect_recert_from_pattern(s, topology):
    """Check if the pattern referenced by any storage node has recert enabled."""
    for node in topology.get("nodes", []):
        if node.get("type") == "storageNode":
            pid = node.get("data", {}).get("patternId")
            if pid:
                pat = s.query(Pattern).filter_by(id=pid).first()
                return bool(pat and pat.recert)
    return None


def _detect_common_password(topology):
    """Find common_password from the first cloud-init VM that has one set."""
    for n in topology.get("nodes", []):
        if n.get("type") == "vmNode" and n.get("data", {}).get("cloudInit"):
            pw = n.get("data", {}).get("ciCloudUserPassword")
            if pw:
                return pw
    return None


def _resolve_recert_settings(s, topology):
    """Resolve deploy_recert and common_password from topology markers or pattern DB."""
    deploy_recert = topology.pop("_deploy_recert", None)
    common_password = topology.pop("_deploy_common_password", None)
    if deploy_recert is None:
        deploy_recert = _detect_recert_from_pattern(s, topology)
    if not common_password:
        common_password = _detect_common_password(topology)
    return deploy_recert, common_password


def _auto_enable_recert_on_rhcos(topology, deploy_recert, project_id):
    """Prepare RHCOS VMs for an OCP pattern recert — the SAME path for ALL sizes.

    Every OCP pattern recert (SNO and multi-node alike) uses the guestfish path:
    ``_clean_kubelet_certs`` wipes only the kubelet PKI offline (preserving the
    cluster CA + service-account signing key), and the ops-pod monitor does the
    online CSR approval + kube-apiserver redeploy. We deliberately DO NOT use the
    Red Hat ``recert`` tool (``recertEnabled``) even for SNO: it regenerates the
    CA + SA-signing key + all certs, which invalidates the captured admin
    kubeconfig AND leaves the pods restored from the captured etcd (OVN, etc.)
    crashlooping on stale credentials → network Degraded → oauth/console cascade.
    Pattern redeploys keep the same domain/VIPs (no cluster rename), so that full
    regeneration is unnecessary and harmful. So we never set ``recertEnabled``;
    for SNO we still apply the monitor flags.
    """
    from app.services.ocp_topology_flags import apply_sno_ocp_vm_flags, rhcos_vms

    rhcos = rhcos_vms(topology)
    if len(rhcos) == 1:
        # SNO: set monitor flags only (recert=False → no RH recert tool).
        apply_sno_ocp_vm_flags(topology, recert=False)
    # Provider parity for the kubelet-PKI wipe: KubeVirt does it via the operator's
    # guestfish job (driven by guestfishCommands on the RHCOS node); troshkad
    # ignores guestfishCommands and does the same wipe in _clean_kubelet_certs.
    # Set the commands on every RHCOS node so both providers wipe before boot.
    for vm in rhcos:
        data = vm.setdefault("data", {})
        existing = list(data.get("guestfishCommands") or [])
        for cmd in ("rm-rf /var/lib/kubelet/pki", "rm-f /var/lib/kubelet/kubeconfig"):
            if cmd not in existing:
                existing.append(cmd)
        data["guestfishCommands"] = existing
        # Legacy patterns may still carry recertEnabled; the RH recert tool is
        # retired for all OCP sizes (guestfish kubelet-PKI wipe only). Clearing
        # the flag prevents the KubeVirt operator from running the slow recert
        # Job (etcd scan + full cert regen) and racing the VM for the boot disk.
        if data.get("recertEnabled"):
            data["recertEnabled"] = False
    if deploy_recert:
        logger.info(
            "Deploy %s: OCP pattern recert — guestfish PKI wipe + online (all node types)",
            project_id[:8],
        )


def _deploy_handle_recert(s, host, project_id, topology, pool):
    """troshkad offline recert execution for an OCP pattern deploy.

    The recert DECISION + per-RHCOS flags are set in the shared deploy prep
    (:func:`_deploy_init_context`) so both providers trigger; here we just run
    troshkad's offline recert (SNO recert tool via ``/vms/recert`` for
    recertEnabled VMs, else guestfish kubelet-PKI wipe). KubeVirt runs its own
    operator recert Job off the same flags and never reaches this function.
    """
    if not (_is_pattern_deploy(topology) and _is_ocp_topology(topology)):
        return
    _update_deploy_progress(project_id, "certs", "wiping kubelet PKI")
    _, common_password = _resolve_recert_settings(s, topology)
    _clean_kubelet_certs(
        host,
        project_id,
        topology,
        pool,
        pattern_recert=True,
        common_password=common_password,
    )


def _build_vm_progress_items(vms, current_index):
    """Build progress item list showing defined/defining/pending status for each VM."""
    items = []
    for vj, v in enumerate(vms):
        n = v.get("name", v["node_id"][:8])
        if vj < current_index:
            items.append(f"{n}: defined")
        elif vj == current_index:
            items.append(f"{n}: defining...")
        else:
            items.append(f"{n}: pending")
    return items


def _build_disk_progress_items(vms):
    """Build progress items for the disk-creation phase (runs before defining).

    Disks are created in parallel up front, so every VM shows 'creating disks'
    together — distinct from the later per-VM 'defining' phase so the UI does
    not conflate slow disk work with domain definition.
    """
    return [f"{v.get('name', v['node_id'][:8])}: creating disks..." for v in vms]


def _clean_stale_domain(host, project_id, domain_name):
    """Check for and remove a stale libvirt domain before re-creating it."""
    try:
        dom_check = start_job(host, "/vm/info", {"name": domain_name})
        dom_result = wait_for_job(host, dom_check, timeout=10)
        if dom_result.get("result", {}).get("state"):
            logger.info(
                "Deploy %s: stale domain %s exists, undefining before re-create",
                project_id[:8],
                domain_name,
            )
            try:
                j = start_job(host, _VMS_DESTROY_PATH, {"domain_name": domain_name})
                wait_for_job(host, j, timeout=60)
            except TroshkadError:
                pass
    except TroshkadError:
        pass


def _define_single_vm(
    host,
    project_id,
    vm,
    topology,
    vni_map,
    pool,
    disk_cache,
    clock_offset,
    mtu_map=None,
):
    """Define a single VM via troshkad and capture its domain UUID."""
    domain_name = f"troshka-{project_id[:8]}-{vm['node_id'][:8]}"
    _clean_stale_domain(host, project_id, domain_name)
    job_id = _create_vm_via_troshkad(
        host, project_id, vm, topology, vni_map, pool, disk_cache, clock_offset, mtu_map
    )
    if not job_id:
        return
    job = wait_for_job(host, job_id, timeout=300)
    if job.get("status") == "failed":
        raise TroshkadError(
            f"VM definition failed: {job.get('result', {}).get('error', 'unknown')}"
        )
    dom_uuid = job.get("result", {}).get("domain_uuid", "")
    if dom_uuid:
        for n in topology.get("nodes", []):
            if n["id"] == vm["node_id"]:
                n.setdefault("data", {})["domainUuid"] = dom_uuid
                break


def _deploy_define_vms(
    host,
    project_id,
    vms,
    topology,
    vni_map,
    pool,
    disk_cache,
    clock_offset,
    mtu_map=None,
):
    for vi, vm in enumerate(vms):
        items = _build_vm_progress_items(vms, vi)
        _update_deploy_progress(
            project_id, "creating VMs", f"{vi}/{len(vms)}", items=items
        )
        try:
            _define_single_vm(
                host,
                project_id,
                vm,
                topology,
                vni_map,
                pool,
                disk_cache,
                clock_offset,
                mtu_map,
            )
        except TroshkadError as e:
            logger.exception("Deploy %s: VM creation failed: %s", project_id[:8], e)
            raise


def _deploy_setup_bmc(host, project_id, topology):
    has_bmc_vms = any(
        n.get("type") == "vmNode" and n.get("data", {}).get("bmcEnabled")
        for n in topology.get("nodes", [])
    )
    bmc_config = _extract_bmc_config(topology, project_id)
    if has_bmc_vms and not bmc_config:
        return "VMs have BMC enabled but no BMC network (type: bmc) is defined", None
    if not bmc_config:
        return None, None
    _update_deploy_progress(project_id, "bmc", "starting BMC endpoints")
    notify_project(
        project_id,
        {
            "type": "deploy-progress",
            "progress": _get_deploy_progress_data(project_id) or {},
        },
    )
    logger.info(
        "Deploy %s: starting BMC endpoints for %d VMs",
        project_id[:8],
        len(bmc_config["vms"]),
    )
    bmc_result = _setup_bmc_via_troshkad(host, project_id, bmc_config)
    if bmc_result is not True:
        logger.error("Deploy %s: BMC setup failed: %s", project_id[:8], bmc_result)
        return f"BMC setup failed: {bmc_result}", None
    return None, bmc_config


def _create_ordered_containers(
    host, project_id, containers, start_order, topology, vni_map, pool
):
    """Create containers that appear in start_order. Returns set of ordered IDs."""
    ordered_ids = set()
    for entry in start_order:
        if entry.get("entryType") != "container":
            continue
        ctr_id = entry.get("containerId", entry.get("vmId", ""))
        ctr = next((c for c in containers if c["node_id"] == ctr_id), None)  # type: ignore[arg-type]
        if not ctr:
            continue
        ordered_ids.add(ctr_id)
        if ctr.get("is_pod"):
            _create_pod(host, project_id, ctr, topology, vni_map, pool)
        else:
            _create_container(host, project_id, ctr, topology, vni_map, pool)
    return ordered_ids


def _showroom_route_hostname(topology):
    """The showroom app-proxy route hostname from the gateway's externalEndpoints
    (persisted by _deploy_create_provider_routes), or None."""
    for node in topology.get("nodes", []):
        data = node.get("data", {})
        if data.get("subtype") != "gateway":
            continue
        for ep in data.get("externalEndpoints") or []:
            if ep.get("vmName") == "showroom" and ep.get("hostname"):
                return ep["hostname"]
    return None


def _network_display_name(node: dict) -> str:
    data = node.get("data") or {}
    return str(data.get("name") or data.get("label") or "")


def _cluster_network_nodes(topology) -> list:
    """Non-BMC cluster network nodes from a topology."""
    return [
        n
        for n in topology.get("nodes", [])
        if n.get("type") == "networkNode"
        and (n.get("data") or {}).get("subtype") == "network"
        and (n.get("data") or {}).get("networkType") != "bmc"
    ]


def _find_showroom_dns_network(topology, dns_net_name: str):
    """Locate the cluster network used for showroom DNS resolution."""
    nets = _cluster_network_nodes(topology)
    if dns_net_name:
        named = next(
            (n for n in nets if _network_display_name(n) == dns_net_name), None
        )
        if named is not None:
            return named
    return nets[0] if nets else None


def _showroom_resolver_ips(topology, showroom_node):
    """DNS-network dnsmasq IPs for the showroom app-proxy nginx resolver.

    Prefers the network named by the showroom's ``dnsNetwork``; else the first
    non-BMC cluster network. Returns its dnsServerIp (if set) or both ``.1``/``.2``
    (see :func:`showroom_scaffold.dns_network_resolver_ips`)."""
    from app.services.showroom_scaffold import dns_network_resolver_ips

    dns_net_name = str(
        (showroom_node.get("data") or {}).get("dnsNetwork") or ""
    ).strip()
    net = _find_showroom_dns_network(topology, dns_net_name)
    if net is None:
        return []
    d = net.get("data") or {}
    return dns_network_resolver_ips(
        str(d.get("cidr") or ""), str(d.get("dnsServerIp") or "")
    )


def _refresh_showroom_spec(topology, project_id, access_token: str | None = None):
    """Regenerate the showroom node's init/pod containers from its showroomTabs
    (the authoritative backend generator) before deploying. The frontend
    materialization is incomplete (it never emits the cluster-terminal wetty
    container) and the canvas auto-save overwrites the backend-regenerated
    podContainers, so we must rebuild from the tabs at every pod (re)deploy rather
    than trust persisted podContainers. No-op if there is no showroom node."""
    from app.services.deploy_topology import build_vms_def_from_topology
    from app.services.showroom_scaffold import (
        SHOWROOM_ACCESS_TOKEN_KEY,
        _find_showroom_container,
        derive_apps_domain,
        mint_showroom_access_token,
        regenerate_showroom_containers,
    )

    node = _find_showroom_container(topology)
    if not node:
        return
    token = (access_token or topology.get(SHOWROOM_ACCESS_TOKEN_KEY) or "").strip()
    if not token:
        token = mint_showroom_access_token()
    topology[SHOWROOM_ACCESS_TOKEN_KEY] = token
    vms_def, vm_name_to_id = build_vms_def_from_topology(topology)
    regenerate_showroom_containers(
        node,
        vms_def,
        vm_name_to_id,
        resolver_ips=_showroom_resolver_ips(topology, node),
        access_token=token,
    )
    # regen resets the app-proxy console tab URL to the __TROSHKA_APP_PROXY__
    # placeholder; re-fill it from the persisted showroom route hostname so the
    # console tab keeps working across redeploys (the Route itself is created
    # separately by _deploy_create_provider_routes).
    hostname = _showroom_route_hostname(topology)
    if hostname and project_id:
        apps_domain = derive_apps_domain(hostname)
        namespace = _ns_from_showroom_hostname(hostname)
        if apps_domain and namespace:
            _fill_showroom_app_proxy_urls(
                node, project_id, apps_domain, namespace, access_token=token
            )


def _kubevirt_prebake_showroom(topology, project_id, provider, driver):
    """Rebuild the showroom pod spec from its tabs before the KubeVirt operator bakes
    it into the pod. The frontend materialization is incomplete — it omits the
    cluster-terminal wetty sidecar (terminal tab 502s: nginx proxies /wetty_clusters
    to 127.0.0.1:8001 with no container) and the app-proxy console vhost/tab. The
    troshkad path gets this via _deploy_create_containers; KubeVirt native creates the
    pod via the operator CR and never did.

    Unlike troshkad (routes created before the showroom pod, so the console URL fills
    from route endpoints), the KubeVirt pod is baked before its Route exists — so fill
    the app-proxy console URL from the cluster apps domain (deterministic) instead."""
    from app.services.providers.kubevirt import _project_ns
    from app.services.showroom_scaffold import _find_showroom_container

    node = _find_showroom_container(topology)
    if not node:
        return
    _refresh_showroom_spec(topology, project_id)
    from app.services.showroom_scaffold import SHOWROOM_ACCESS_TOKEN_KEY

    token = str(topology.get(SHOWROOM_ACCESS_TOKEN_KEY) or "").strip() or None
    try:
        apps_domain = driver.get_apps_domain(provider)
    except Exception:
        logger.warning(
            "Deploy %s: could not resolve apps domain for showroom app-proxy fill",
            project_id[:8],
            exc_info=True,
        )
        apps_domain = ""
    if apps_domain:
        namespace = _project_ns(provider, project_id)
        _fill_showroom_app_proxy_urls(
            node, project_id, apps_domain, namespace, access_token=token
        )


def _deploy_create_containers(host, project_id, topology, vni_map, pool):
    _refresh_showroom_spec(topology, project_id)
    containers = _extract_containers(topology)
    logger.info(
        "Deploy %s: found %d containers to create", project_id[:8], len(containers)
    )
    if not containers:
        return
    _update_deploy_progress(
        project_id, step="containers", detail="Creating containers..."
    )
    logger.info("Deploy %s: creating containers", project_id[:8])
    start_order = topology.get("startOrder", [])
    ordered_ids = _create_ordered_containers(
        host, project_id, containers, start_order, topology, vni_map, pool
    )
    for ctr in containers:
        if ctr["node_id"] not in ordered_ids:
            if ctr.get("is_pod"):
                _create_pod(host, project_id, ctr, topology, vni_map, pool)
            else:
                _create_container(host, project_id, ctr, topology, vni_map, pool)


def _start_ordered_containers(
    host, project_id, containers, start_order, topology, auto_start
):
    """Start containers from start_order after VMs, respecting delays."""
    started_ids = set()
    for entry in start_order:
        if entry.get("entryType") != "container":
            continue
        if not auto_start or entry.get("autoStart", True) is False:
            continue
        ctr_id = entry.get("containerId", entry.get("vmId", ""))
        ctr = next((c for c in containers if c["node_id"] == ctr_id), None)  # type: ignore[arg-type]
        if not ctr:
            continue
        started_ids.add(ctr_id)
        delay = entry.get("delaySeconds", 0)
        if delay > 0:
            _time.sleep(delay)
        _start_unordered_container(host, project_id, ctr)
        _mark_container_node_running(topology, ctr_id)
    return started_ids


def _mark_container_node_running(topology, node_id: str) -> None:
    for node in topology.get("nodes", []):
        if node["id"] == node_id:
            node.setdefault("data", {})["status"] = "running"
            break


def _start_unordered_container(host, project_id: str, ctr: dict) -> None:
    if ctr.get("is_pod"):
        full_pod_name = f"troshka-{project_id[:8]}-{ctr['name']}"
        timeout = 900 if ctr.get("build_content", True) else 120
        _start_pod(host, full_pod_name, timeout=timeout)
    else:
        container_name = f"troshka-{project_id[:8]}-{ctr['node_id'][:8]}"
        _start_container(host, container_name)


def _deploy_start_containers(host, project_id, topology, auto_start):
    containers = _extract_containers(topology)
    if not containers or not auto_start:
        return
    start_order = topology.get("startOrder", [])
    started_ids = _start_ordered_containers(
        host, project_id, containers, start_order, topology, auto_start
    )
    for ctr in containers:
        if ctr["node_id"] in started_ids:
            continue
        _start_unordered_container(host, project_id, ctr)
        _mark_container_node_running(topology, ctr["node_id"])


def _deploy_start_vms(s, host, project_id, project, topology, auto_start):
    if not auto_start:
        return True
    _update_deploy_progress(project_id, "starting", "VMs")
    notify_project(
        project_id,
        {
            "type": "deploy-progress",
            "progress": _get_deploy_progress_data(project_id) or {},
        },
    )
    logger.info("Deploy %s: starting VMs", project_id[:8])
    start_failures = _start_vms_via_troshkad(host, project_id, topology)
    if start_failures:
        failed_names = ", ".join(name for name, _ in start_failures)
        error_msg = f"Failed to start VMs: {failed_names}"
        logger.error(_LOG_DEPLOY, project_id[:8], error_msg)
        project.state = "error"
        project.deploy_error = error_msg
        from app.services.placement import sync_host_capacity

        sync_host_capacity(s, host)
        s.commit()
        notify_project(
            project_id,
            {
                "type": "project-state",
                "state": "error",
                "deploy_error": error_msg,
            },
        )
        _delete_deploy_progress(project_id)
        return False
    return True


def _deploy_finalize_timers(project, auto_start):
    _ = auto_start
    if project.state == "active" and project.auto_stop_minutes:
        now = datetime.datetime.now(datetime.UTC)
        project.auto_stop_started_at = now
        project.auto_stop_expires_at = now + datetime.timedelta(
            minutes=project.auto_stop_minutes
        )
        project.auto_stop_warned = False
    if project.auto_delete_minutes and not project.auto_delete_started_at:
        now = datetime.datetime.now(datetime.UTC)
        project.auto_delete_started_at = now
        project.lifetime_expires_at = now + datetime.timedelta(
            minutes=project.auto_delete_minutes
        )
        project.auto_delete_warned = False


def _deploy_create_dns_records(
    s, project_id, project, topology, lb_config, external_ips
):
    _ = topology
    if not (project.dns_provider_id and project.guid and project.domain):
        return
    from app.models.dns_provider import DnsProvider
    from app.services.dns_service import create_dns_records, resolve_dns_records

    dns_provider = s.query(DnsProvider).filter_by(id=project.dns_provider_id).first()
    if not dns_provider or not lb_config:
        return
    _update_deploy_progress(
        project_id,
        "dns",
        f"creating records for {project.guid}.{project.domain}",
    )
    eip_address = None
    for ext_ip in external_ips:
        pub = ext_ip.get("ip") or ext_ip.get("_public_ip")
        if pub:
            eip_address = pub
            break
    dns_templates = lb_config.get("dns_records", [])
    if not dns_templates:
        return
    records = resolve_dns_records(
        dns_templates,
        guid=project.guid,
        domain=project.domain,
        eip=eip_address,
    )
    errors = create_dns_records(
        dns_provider.type,
        dns_provider.config,
        records,
        ttl=lb_config.get("dns_ttl", 30),
    )
    deployed_topo = project.deployed_topology or {}
    deployed_topo["_dns_records"] = [r for r in records if r.get("value")]
    project.deployed_topology = deployed_topo
    if errors:
        logger.warning(
            "Deploy %s: DNS record creation had errors: %s",
            project_id[:8],
            errors,
        )


def _deploy_store_bmc_topology(project, topology, bmc_config):
    if not bmc_config:
        return
    node_map = {n["id"]: n for n in topology.get("nodes", [])}
    deployed_topo = project.deployed_topology or {}
    deployed_topo["bmc"] = {
        "username": bmc_config["bmc_network"].get("bmcUsername", "admin"),
        "password": bmc_config["bmc_network"].get("bmcPassword", "password"),
        "vms": {
            vm["node_id"]: {
                "ip": vm["bmc_ip"],
                "redfish_url": f"redfish-virtualmedia://{vm['bmc_ip']}:8000/redfish/v1/Systems/{node_map.get(vm['node_id'], {}).get('data', {}).get('domainUuid', vm['domain_name'])}",
                "redfish_url_ssl": f"redfish-virtualmedia+https://{vm['bmc_ip']}:8443/redfish/v1/Systems/{node_map.get(vm['node_id'], {}).get('data', {}).get('domainUuid', vm['domain_name'])}",
                "ipmi_address": f"{vm['bmc_ip']}:623",
            }
            for vm in bmc_config["vms"]
        },
    }
    project.deployed_topology = deployed_topo


def _cleanup_stale_shared_cache(s, project):
    if not project.host_id:
        return
    h = s.query(Host).filter_by(id=project.host_id).first()
    if not h:
        return
    pool = _get_host_pool(h, s)
    if not pool or not pool.mode.startswith("shared"):
        return
    from app.models.storage_pool import SharedCacheEntry

    for entry in (
        s.query(SharedCacheEntry)
        .filter(
            SharedCacheEntry.storage_pool_id == pool.id,
            SharedCacheEntry.status == "downloading",
        )
        .all()
    ):
        s.delete(entry)


from app.services.quota_operations import guarded_job


@guarded_job("deploy")
def deploy_project_async(  # pyright: ignore[reportGeneralTypeIssues]
    project_id: str,
    auto_start: bool = True,
    resume_from: str | None = None,
    native_attempt_id: str | None = None,
):
    """Background thread: deploy a project's topology to a host."""
    from app.services.native_deployment_preflight import enter_worker, worker_attempt

    attempt_id = enter_worker(project_id, native_attempt_id)
    token = worker_attempt.set(attempt_id)
    try:
        return _deploy_project_guarded(project_id, auto_start, resume_from, attempt_id)
    finally:
        worker_attempt.reset(token)


def _deploy_project_guarded(project_id, auto_start, resume_from, attempt_id):
    acquired = _deploy_semaphore.acquire(timeout=1800)
    if not acquired:
        from app.core.database import SessionLocal
        from app.models.project import Project

        s = SessionLocal()
        try:
            if attempt_id:
                from app.services.native_deployment_preflight import (
                    guard_worker_session,
                )

                guard_worker_session(s, project_id, attempt_id)
            p = s.get(Project, project_id)
            if p:
                p.state = "error"
                p.deploy_error = "Too many concurrent deploys — try again shortly"
                s.commit()
                notify_project(project_id, {"type": "project-state", "state": "error"})
        finally:
            s.close()
        return
    try:
        _deploy_project_inner(
            project_id, auto_start, resume_from, native_attempt_id=attempt_id
        )
    finally:
        _deploy_semaphore.release()


# ── Deploy pipeline helpers ───────────────────────────────────────────────


def _set_deploy_error(s, project, error_msg):
    """Set project to error state without notification."""
    project.state = "error"
    project.deploy_error = error_msg
    s.commit()


def _set_deploy_error_and_notify(s, project_id, project, error_msg):
    """Set project to error state and send WS notification."""
    project.state = "error"
    project.deploy_error = error_msg
    s.commit()
    notify_project(
        project_id,
        {"type": "project-state", "state": "error", "deploy_error": error_msg},
    )


def _ensure_host_uplink_mtu(host, s):
    """Populate host.uplink_mtu synchronously if unknown, per provider.
    troshkad hosts: GET /health. KubeVirt-cluster hosts: read the cluster OVN MTU
    via the provider driver. Returns the int, or None if undeterminable."""
    if host.uplink_mtu is not None:
        return host.uplink_mtu
    if host.host_type == "kubevirt-cluster":
        return _kubevirt_uplink_mtu(host, s)
    return _troshkad_uplink_mtu(host, s)


def _kubevirt_uplink_mtu(host, s):
    try:
        from app.models.provider import Provider
        from app.services.providers import get_provider_driver

        provider = s.query(Provider).filter_by(id=host.provider_id).first()
        if provider:
            driver = get_provider_driver(provider)
            read_mtu = getattr(driver, "_read_cluster_network_mtu", None)
            if read_mtu:
                mtu = read_mtu(provider)
                if isinstance(mtu, int) and mtu > 0:
                    host.uplink_mtu = mtu
                    s.commit()
    except Exception:
        pass
    return host.uplink_mtu


def _troshkad_uplink_mtu(host, s):
    from app.services.health_poller import _apply_uplink_mtu
    from app.services.troshkad_client import check_health

    try:
        health = check_health(host)
    except Exception:
        health = None
    if health:
        _apply_uplink_mtu(host, health)
        if host.uplink_mtu is not None:
            s.commit()
    return host.uplink_mtu


def _deploy_resolve_host(s, project, project_id):
    """Resolve or auto-place a host for the project.

    Returns ``(host, error_msg)`` where *error_msg* is ``None`` on success.
    """
    from app.models.host import Host

    host = (
        s.query(Host).filter_by(id=project.host_id).first() if project.host_id else None
    )
    if not host and not project.host_id:
        from app.services.pattern_locations import pattern_disk_ids_from_topology
        from app.services.placement import (
            calculate_project_requirements,
            find_available_host,
            required_network_mtu,
        )

        reqs = calculate_project_requirements(project.topology or {})
        pattern_disk_ids = pattern_disk_ids_from_topology(project.topology or {})
        required_mtu = required_network_mtu(project.topology or {})
        host = find_available_host(
            s,
            reqs["total_vcpus"],
            reqs["total_ram_mb"],
            pattern_disk_ids=pattern_disk_ids,
            required_mtu=required_mtu,
        )
        if host:
            project.host_id = host.id
            s.commit()
            logger.info(
                "Deploy %s: auto-placed on host %s", project_id[:8], host.id[:8]
            )
    if not host or not host.ip_address:
        return host, _deploy_host_error_msg(s, project, host)
    return host, None


def _deploy_host_error_msg(s, project, host):
    """Build a human-readable error when host resolution fails.

    When auto-placement found no host, delegate to the placement diagnostic so
    the message names the real cause — CPU, RAM, or pattern-disk availability —
    rather than a blanket 'not enough capacity'.
    """
    if not project.host_id:
        from app.services.pattern_locations import pattern_disk_ids_from_topology
        from app.services.placement import (
            calculate_project_requirements,
            diagnose_placement_failure,
            topology_requires_kubevirt,
        )

        topology = project.topology or {}
        reqs = calculate_project_requirements(topology)
        pattern_disk_ids = pattern_disk_ids_from_topology(topology)
        return diagnose_placement_failure(
            s,
            reqs["total_vcpus"],
            reqs["total_ram_mb"],
            pattern_disk_ids=pattern_disk_ids,
            requires_kubevirt=topology_requires_kubevirt(topology),
        )
    if not host:
        return "Assigned host no longer exists"
    return "Assigned host has no IP address — it may still be provisioning"


def _deploy_normalize_topology_flags(s, project, topology, project_id: str) -> tuple:
    """Apply OCP flags / member fields / auto-recert. Returns (topology, is_ocp_pattern)."""
    from app.services.ocp_topology_flags import apply_cluster_ocp_flags
    from app.services.template_loader import normalize_cluster_member_fields

    changed = apply_cluster_ocp_flags(topology)
    import json as _json

    _topo_before = _json.dumps(topology, sort_keys=True)
    normalize_cluster_member_fields(topology)
    if _json.dumps(topology, sort_keys=True) != _topo_before:
        changed = True
    # Recert is an OCP-cluster property: any OCP PATTERN deploy recerts.
    is_ocp_pattern = _is_pattern_deploy(topology) and _is_ocp_topology(topology)
    if is_ocp_pattern:
        _auto_enable_recert_on_rhcos(topology, True, project_id)
        changed = True
    if changed:
        project.topology = topology
        s.commit()
    return topology, is_ocp_pattern


def _deploy_resolve_clock_offset(project, is_ocp_pattern: bool, project_id: str):
    """Compute clock offset unless this is an OCP pattern (real-time) deploy."""
    if project.clock_target and not is_ocp_pattern:
        from app.services.clock_service import compute_clock_offset

        return compute_clock_offset(project.clock_target)
    if is_ocp_pattern and project.clock_target:
        logger.info(
            "Deploy %s: OCP pattern — skipping clock backdating (real-time recert)",
            project_id[:8],
        )
    return None


def _deploy_ensure_vni_map(s, project, topology) -> dict:
    vni_map = project.vni_map or {}
    if vni_map:
        return vni_map
    from app.services.vxlan import allocate_vnis_for_project

    vni_map = allocate_vnis_for_project(s, topology)
    project.vni_map = vni_map
    s.commit()
    logger.info("Deploy %s: allocated VNIs %s", project.id[:8], vni_map)
    return vni_map


def _deploy_init_context(s, project, project_id):
    """Compute clock offset and allocate VNIs.

    Returns ``(topology, clock_offset, vni_map)``.
    """
    topology = project.topology or {}
    topology, is_ocp_pattern = _deploy_normalize_topology_flags(
        s, project, topology, project_id
    )
    clock_offset = _deploy_resolve_clock_offset(project, is_ocp_pattern, project_id)
    vni_map = _deploy_ensure_vni_map(s, project, topology)

    from app.services.deploy_topology import inject_showroom_gateway_port_forwards

    provider_type = None
    if project.host_id:
        from app.models.host import Host
        from app.models.provider import Provider

        host = s.query(Host).filter_by(id=project.host_id).first()
        if host and host.provider_id:
            prov = s.query(Provider).filter_by(id=host.provider_id).first()
            provider_type = prov.type if prov else None
    showroom_changed = inject_showroom_gateway_port_forwards(
        topology, vni_map, provider_type
    )
    api_pf_changed = _ensure_topology_ocp_api_port_forwards(topology)
    if showroom_changed or api_pf_changed:
        project.topology = topology
        s.commit()
        if showroom_changed:
            logger.info(
                "Deploy %s: injected showroom gateway port forwards", project_id[:8]
            )
        if api_pf_changed:
            logger.info(
                "Deploy %s: ensured OCP API port-forwards on gateway", project_id[:8]
            )
    return topology, clock_offset, vni_map


def _deploy_disable_guest_exec(project, topology):
    """Mark VMs with cloud-init as guest-exec disabled when project flag is off."""
    if not project.guest_exec_enabled:
        for node in topology.get("nodes", []):
            if node.get("type") == "vmNode" and node.get("data", {}).get("cloudInit"):
                node["data"]["guestExecEnabled"] = False


def _deploy_cache_images_and_pxe(host, project_id, topology, vni_map, s, project=None):
    """Download library images and set up PXE boot services."""
    _checkpoint(s, project_id, "images")
    _update_deploy_progress(project_id, "downloading images", "0%")
    logger.info("Deploy %s: caching library images", project_id[:8])

    def _progress(detail, items):
        _update_deploy_progress(
            project_id, "downloading images", str(detail), items=items
        )

    _prepare_topology_library_refs(topology, s, project)
    failed = cache_library_images(topology, host, s, progress_callback=_progress)
    if failed:
        raise TroshkadError(
            f"image caching failed: {', '.join(failed)} "
            "— disk/pattern source not reachable"
        )
    logger.info("Deploy %s: setting up PXE boot services", project_id[:8])
    _setup_pxe_via_troshkad(host, topology, vni_map, project_id)


def _deploy_create_bmc_bridge(host, project_id, topology):
    """Create BMC bridge on host if topology contains a BMC network."""
    bmc_config = _extract_bmc_config(topology, project_id)
    if bmc_config:
        net_data = bmc_config["bmc_network"]
        cidr = net_data.get("cidr", "192.168.100.0/24")
        _bj = start_job(
            host,
            "/bmc/create-bridge",
            {
                "project_id": project_id,
                "bmc_cidr": cidr,
                "bmc_gateway_ip": cidr.rsplit(".", 1)[0] + ".1",
                "vms": [{"bmc_ip": vm["bmc_ip"]} for vm in bmc_config["vms"]],
            },
        )
        wait_for_job(host, _bj, timeout=30)
        logger.info("Deploy %s: BMC bridge created", project_id[:8])


def _deploy_setup_networks_phase(
    s, host, project, topology, vni_map, project_id, external_ips
) -> tuple[bool, object]:
    """Run the networks checkpoint. Returns (ok, lb_config)."""
    _checkpoint(s, project_id, "networks")
    _update_deploy_progress(project_id, "networking", "waiting for lock")
    with _get_network_lock(host.id):
        _update_deploy_progress(project_id, "networking", "configuring VXLAN")
        logger.info(
            "Deploy %s: setting up networks on %s",
            project_id[:8],
            host.ip_address,
        )
        net_result = _setup_networks_via_troshkad(
            host, topology, vni_map, s, project_id
        )
    if net_result is not True:
        logger.error(_LOG_DEPLOY, project_id[:8], net_result)
        _set_deploy_error(s, project, net_result)
        _delete_deploy_progress(project_id)
        return False, None

    lb_config = _deploy_setup_lb(host, project_id, topology, vni_map)
    if external_ips:
        _deploy_sync_sg_rules(s, project_id, project, host, topology, lb_config)
    if _project_deleted(project_id):
        _delete_deploy_progress(project_id)
        return False, None
    _deploy_inject_gateway_ip(topology, project_id)
    _deploy_disable_guest_exec(project, topology)
    _deploy_create_provider_routes(s, project_id, topology, host=host)
    return True, lb_config


def _deploy_single_host_setup(
    s, project, host, topology, vni_map, project_id, resume_from, pool
):
    """Provision networks, seeds, images, and BMC bridge for single-host deploy.

    Returns a dict with ``lb_config`` and ``external_ips`` on success, or
    ``None`` if the deploy should stop (error state already set or project
    was deleted mid-deploy).
    """
    external_ips = topology.get("externalIps", [])
    if external_ips and not _should_skip(resume_from, "eips"):
        err = _deploy_allocate_eips(
            s, project_id, project, host, topology, external_ips
        )
        if err:
            _set_deploy_error(s, project, err)
            _delete_deploy_progress(project_id)
            return None

    _auto_assign_container_ips(topology)

    lb_config = None
    if not _should_skip(resume_from, "networks"):
        ok, lb_config = _deploy_setup_networks_phase(
            s, host, project, topology, vni_map, project_id, external_ips
        )
        if not ok:
            return None

    if not _should_skip(resume_from, "seeds"):
        _checkpoint(s, project_id, "seeds")
        _update_deploy_progress(project_id, "cloud-init", "creating seed ISOs")
        logger.info("Deploy %s: creating cloud-init seed ISOs", project_id[:8])
        _create_seed_isos_via_troshkad(host, project_id, topology, pool)

        _update_deploy_progress(project_id, "cloud-init", "deploying metadata service")
        logger.info("Deploy %s: deploying metadata service", project_id[:8])
        _setup_metadata_via_troshkad(host, project_id, topology, vni_map)

        if _project_deleted(project_id):
            _delete_deploy_progress(project_id)
            return None

    if not _should_skip(resume_from, "images"):
        _deploy_cache_images_and_pxe(host, project_id, topology, vni_map, s, project)

    if not _should_skip(resume_from, "container_pull"):
        _checkpoint(s, project_id, "container_pull")
        _deploy_pull_container_images(host, project_id, topology, s)

    if _project_deleted(project_id):
        _delete_deploy_progress(project_id)
        return None

    bmc_err = _deploy_validate_bmc(project_id, topology)
    if bmc_err:
        logger.error(_LOG_DEPLOY, project_id[:8], bmc_err)
        _set_deploy_error_and_notify(s, project_id, project, bmc_err)
        _delete_deploy_progress(project_id)
        return None

    _deploy_create_bmc_bridge(host, project_id, topology)

    if _project_deleted(project_id):
        _delete_deploy_progress(project_id)
        return None

    return {"lb_config": lb_config, "external_ips": external_ips}


def _deploy_single_host_execute(
    s,
    host,
    project_id,
    project,
    topology,
    vni_map,
    pool,
    disk_cache,
    clock_offset,
    auto_start,
    ctx_setup,
    resume_from: str | None = None,
    mtu_map: dict | None = None,
):
    """Create VMs, start them, and finalize single-host deploy."""
    lb_config = ctx_setup["lb_config"]
    external_ips = ctx_setup["external_ips"]
    vms = _extract_vms(topology)
    bmc_config = None

    if not _should_skip(resume_from, "disks"):
        _checkpoint(s, project_id, "disks")
        _update_deploy_progress(project_id, "creating", "VMs")
        logger.info("Deploy %s: creating VMs", project_id[:8])
        vms = _deploy_create_disks(host, project_id, topology, pool)
        _deploy_handle_recert(s, host, project_id, topology, pool)

    if not _should_skip(resume_from, "vms"):
        _checkpoint(s, project_id, "vms")
        _deploy_define_vms(
            host,
            project_id,
            vms,
            topology,
            vni_map,
            pool,
            disk_cache,
            clock_offset,
            mtu_map,
        )

        project.topology = topology
        s.commit()

        bmc_err, bmc_config = _deploy_setup_bmc(host, project_id, topology)
        if bmc_err:
            _set_deploy_error(s, project, bmc_err)
            _delete_deploy_progress(project_id)
            return

    if not _should_skip(resume_from, "containers"):
        _checkpoint(s, project_id, "containers")
        _deploy_create_containers(host, project_id, topology, vni_map, pool)

    if _project_deleted(project_id):
        _delete_deploy_progress(project_id)
        return

    if not _should_skip(resume_from, "starting"):
        _checkpoint(s, project_id, "starting")
        if not _deploy_start_vms(s, host, project_id, project, topology, auto_start):
            return

        _deploy_start_containers(host, project_id, topology, auto_start)
        project.topology = topology
        s.commit()

        _maybe_deploy_ops_pod(s, host, project_id, project, topology, vni_map)

    _deploy_complete_and_notify(
        s,
        project_id,
        project,
        topology,
        vms,
        lb_config,
        external_ips,
        auto_start,
        bmc_config,
        host=host,
        vni_map=vni_map,
    )


def _deploy_complete_and_notify(
    s,
    project_id,
    project,
    topology,
    vms,
    lb_config,
    external_ips,
    auto_start,
    bmc_config,
    host=None,
    vni_map=None,
):
    """Set final project state and send success notifications."""
    project.state = "active" if auto_start else "stopped"
    project.deploy_error = None
    project.deploy_step = None
    project.deploy_progress = None
    _stamp_effective_dns_ips(project.topology, kubevirt=False)
    project.deployed_topology = project.topology

    _deploy_finalize_timers(project, auto_start)
    _deploy_create_dns_records(
        s, project_id, project, topology, lb_config, external_ips
    )
    _deploy_store_bmc_topology(project, topology, bmc_config)

    if host and vni_map:
        _maybe_setup_showroom_tls(s, host, topology, project, external_ips, vni_map)

    _maybe_stamp_showroom_url_from_route(project, topology)

    s.commit()
    _notify_client_topology_update(project_id, project, s)
    _emit_deploy_complete_notifications(project_id, project, vms, external_ips)
    _delete_deploy_progress(project_id)
    logger.info("Deploy %s: complete — all VMs running", project_id[:8])

    if auto_start and _has_ocp_monitor(topology):
        project.ocp_status = "monitoring"
        project.ocp_status_detail = None
        project.ocp_install_elapsed = None
        project.ocp_monitor_started_at = datetime.datetime.now(datetime.UTC)
        s.commit()


def _maybe_stamp_showroom_url_from_route(project, topology) -> None:
    """Stamp tokenized showroom URL from the OCP Route hostname if needed."""
    route_base = _showroom_public_base_url(topology)
    if not route_base:
        return
    from app.services.showroom_scaffold import SHOWROOM_URL_KEY

    current = str((project.deployed_topology or {}).get(SHOWROOM_URL_KEY) or "")
    if not current or "token=" not in current:
        _stamp_showroom_access_url(project, route_base, topology)


def _iso_or_none(value) -> str | None:
    return value.isoformat() if value else None


def _emit_deploy_complete_notifications(project_id, project, vms, external_ips) -> None:
    notify_project(
        project_id,
        {
            "type": "project-state",
            "state": "active",
            "deploy_error": None,
            "auto_stop_expires_at": _iso_or_none(project.auto_stop_expires_at),
            "lifetime_expires_at": _iso_or_none(project.lifetime_expires_at),
        },
    )
    if external_ips:
        notify_project(
            project_id,
            {"type": "external-ips-updated", "externalIps": external_ips},
        )
    vm_states = {vm["node_id"]: "running" for vm in vms}
    notify_project(
        project_id, {"type": "vm-state", "states": vm_states, "progress": {}}
    )


def _deploy_handle_failure(s, project_id, exception):
    """Handle unexpected exception during deploy."""
    from app.services.native_deployment_preflight import worker_allowed

    # The failure may itself have aborted the transaction (a DB error such as a
    # pool timeout). Roll back first: otherwise the recovery query fails with
    # InFailedSqlTransaction and that masks the real cause in the UI.
    s.rollback()
    if not worker_allowed(project_id):
        return
    logger.exception("Deploy %s failed unexpectedly", project_id[:8])
    _delete_deploy_progress(project_id)
    try:
        from app.models.project import Project

        project = s.query(Project).filter_by(id=project_id).first()
        if project:
            project.state = "error"
            project.deploy_error = str(exception)
            _cleanup_stale_shared_cache(s, project)
            s.commit()
            notify_project(
                project_id,
                {
                    "type": "project-state",
                    "state": "error",
                    "deploy_error": project.deploy_error,
                },
            )
    except Exception:
        logger.exception("Deploy %s: failed to set error state", project_id[:8])


# ── Main deploy orchestrator ─────────────────────────────────────────────


def _deploy_resolve_mtu_map(project, topology, uplink_mtu, project_id: str) -> dict:
    """Resolve per-network MTUs and push any warnings to deploy progress."""
    from app.services.deploy_topology import network_mtu_map, resolve_topology_mtus

    spans_hosts = bool(project.mesh_network_host_id)
    for w in resolve_topology_mtus(topology, uplink_mtu, spans_hosts):
        _update_deploy_progress(project_id, "networks", w)
        logger.warning("Deploy %s: MTU: %s", project_id[:8], w)
    return network_mtu_map(topology, uplink_mtu, spans_hosts)


def _deploy_after_special_host(s, host, project_id, project, topology, vni_map) -> None:
    """Launch ops pod after multihost/kubevirt bring-up when not in error."""
    if getattr(project, "state", None) != "error":
        _maybe_deploy_ops_pod(s, host, project_id, project, topology, vni_map)


def _require_deploy_host(host):
    if host is None:
        raise RuntimeError("Deploy host resolution returned no host")
    return host


def _deploying_project(db, project_id):
    from app.models.project import Project
    from app.models.quota import QuotaReservation
    from app.services.native_managed_deploy import dispatch

    project = db.query(Project).filter_by(id=project_id).first()
    if not project or project.state != "deploying":
        return None
    from app.services.deploy_topology import validate_vm_network_connections

    network_errors = validate_vm_network_connections(project.topology or {})
    if network_errors:
        _set_deploy_error_and_notify(
            db, project_id, project, "Topology has errors: " + "; ".join(network_errors)
        )
        return None
    operation_id = quota_operations.current_operation.get()
    if operation_id:
        pending = db.query(QuotaReservation).filter_by(operation_id=operation_id).one()
        if pending.dispatch_metadata.get("native_deploy"):
            dispatch(db, project)
            return None
    return project


def _deploy_project_inner(  # pyright: ignore[reportGeneralTypeIssues]
    project_id: str,
    auto_start: bool = True,
    resume_from: str | None = None,
    native_attempt_id: str | None = None,
):
    from app.core.database import SessionLocal
    from app.services.placement import record_deploy_end, record_deploy_start

    _clear_deploy_cancelled(project_id)

    _host_id_for_inflight: str | None = None
    s = SessionLocal()
    from app.services.native_deployment_preflight import worker_session

    session_token = worker_session.set(s)
    try:
        from app.services.native_deployment_preflight import (
            check,
            current,
            guard_worker_session,
        )

        if native_attempt_id:
            check(s, project_id, native_attempt_id)
            guard_worker_session(s, project_id, native_attempt_id)
        elif current(s, project_id):
            from app.models.native_deployment_preflight import NativeDeploymentPreflight

            pointer = current(s, project_id)
            if (
                cast(
                    NativeDeploymentPreflight, s.get(NativeDeploymentPreflight, pointer)
                ).payload["mode"]
                == "origin"
            ):
                return
        project = _deploying_project(s, project_id)
        if project is None:
            return
        if project.deploy_error:
            project.deploy_error = None
            s.commit()
        if resume_from:
            logger.info(
                "Deploy %s: resuming from step '%s'", project_id[:8], resume_from
            )

        from app.services.ocp.pull_through_registry import (
            check_pull_through_registry_for_project,
        )

        ptr_err = check_pull_through_registry_for_project(s, project, project.topology)
        if ptr_err:
            _set_deploy_error_and_notify(s, project_id, project, ptr_err)
            return

        host, host_err = _deploy_resolve_host(s, project, project_id)
        if host:
            _host_id_for_inflight = host.id
            record_deploy_start(host.id)
        if host_err:
            _set_deploy_error_and_notify(s, project_id, project, host_err)
            return
        host = _require_deploy_host(host)

        topology, clock_offset, vni_map = _deploy_init_context(s, project, project_id)

        uplink_mtu = _ensure_host_uplink_mtu(host, s)
        if uplink_mtu is None:
            _set_deploy_error_and_notify(
                s,
                project_id,
                project,
                "Cannot determine host uplink MTU — refusing to deploy at an unknown MTU",
            )
            return

        mtu_map = _deploy_resolve_mtu_map(project, topology, uplink_mtu, project_id)

        if project.mesh_network_host_id:
            logger.info(
                "Deploy %s: multi-host mode (network host: %s)",
                project_id[:8],
                project.mesh_network_host_id[:8],
            )
            _deploy_multihost(project_id, project, s, mtu_map)
            _deploy_after_special_host(s, host, project_id, project, topology, vni_map)
            return

        if host.host_type == "kubevirt-cluster":
            _deploy_kubevirt_native(project_id, project, host, topology, s, mtu_map)
            _deploy_after_special_host(s, host, project_id, project, topology, vni_map)
            return

        pool = _get_host_pool(host, s)
        disk_cache = "none" if pool and pool.mode.startswith("shared") else None

        ctx_setup = _deploy_single_host_setup(
            s, project, host, topology, vni_map, project_id, resume_from, pool
        )
        if ctx_setup is None:
            return

        _deploy_single_host_execute(
            s,
            host,
            project_id,
            project,
            topology,
            vni_map,
            pool,
            disk_cache,
            clock_offset,
            auto_start,
            ctx_setup,
            resume_from,
            mtu_map,
        )
    except Exception as e:
        _deploy_handle_failure(s, project_id, e)
    finally:
        if _host_id_for_inflight:
            record_deploy_end(_host_id_for_inflight)
        worker_session.reset(session_token)
        s.close()


def _find_bastion_disk_path(vms, topology, project_id, pool):
    """Find the bastion VM's boot disk path, or None if no bastion."""
    bastion_vm = next((v for v in vms if v.get("name") == "bastion"), None)
    if not bastion_vm:
        return None
    bastion_disks = _find_vm_disks(bastion_vm["node_id"], topology)
    bastion_boot = next((d for d in bastion_disks if d.get("format") == "qcow2"), None)
    if not bastion_boot:
        return None
    return _disk_path(
        project_id,
        bastion_vm["node_id"],
        bastion_boot["node_id"],
        bastion_boot["format"],
        pool,
    )


def _build_recert_params(vm, disk, bastion_disk_path, project_id, common_password):
    """Build recert job parameters and resolve kubeadmin password."""
    vm_name = vm.get("name", vm["node_id"][:8])
    recert_params = {
        "disk": disk,
        "extend_expiration": True,
        "project_id": project_id,
        "vm_name": vm_name,
    }
    if bastion_disk_path:
        recert_params["bastion_disk"] = bastion_disk_path

    kubeadmin_pw = ""
    if common_password:
        import secrets as _secrets

        import bcrypt

        kubeadmin_pw = common_password
        if len(kubeadmin_pw) < 23:
            kubeadmin_pw = _secrets.token_urlsafe(24)
        recert_params["common_password"] = kubeadmin_pw
        pw_hash = bcrypt.hashpw(
            kubeadmin_pw.encode(), bcrypt.gensalt(rounds=12)
        ).decode()
        recert_params["kubeadmin_password_hash"] = pw_hash
    return recert_params, kubeadmin_pw


def _apply_recert_results(topology, vm_node_id, common_password, kubeadmin_pw, kc):
    """Update topology node data with recert results (kubeconfig, password)."""
    for n in topology.get("nodes", []):
        if n["id"] == vm_node_id:
            if common_password:
                n.setdefault("data", {})["ocpKubeadminPassword"] = kubeadmin_pw
            if kc:
                n.setdefault("data", {})["ocpKubeconfig"] = kc
            break


def _handle_recert_failure(pattern_recert, project_id, vm_name, err):
    """Handle a failed recert job. Raises RuntimeError if recert was required."""
    if pattern_recert:
        raise RuntimeError(
            f"Recert required (pattern has expired certs) but failed for {vm_name}: {err}"
        )
    logger.warning(
        "Deploy %s: recert failed for %s: %s — falling back to guestfish",
        project_id[:8],
        vm_name,
        err,
    )


def _run_recert_for_vm(
    host,
    project_id,
    vm,
    topology,
    pool,
    bastion_disk_path,
    pattern_recert,
    common_password,
):
    """Run recert on a single VM. Returns True if recert succeeded."""
    vm_disks = _find_vm_disks(vm["node_id"], topology)
    boot_disk = next((d for d in vm_disks if d.get("format") == "qcow2"), None)
    if not boot_disk:
        return False
    disk = _disk_path(
        project_id,
        vm["node_id"],
        boot_disk["node_id"],
        boot_disk["format"],
        pool,
    )
    vm_name = vm.get("name", vm["node_id"][:8])
    recert_params, kubeadmin_pw = _build_recert_params(
        vm,
        disk,
        bastion_disk_path,
        project_id,
        common_password,
    )
    try:
        job_id = start_job(host, "/vms/recert", recert_params)
        job = wait_for_job(host, job_id, timeout=300)
        if job.get("status") == "completed":
            logger.info("Deploy %s: recert completed for %s", project_id[:8], vm_name)
            kc = job.get("result", {}).get("kubeconfig")
            _apply_recert_results(
                topology, vm["node_id"], common_password, kubeadmin_pw, kc
            )
            return True
        err = job.get("result", {}).get("error", "unknown")
        _handle_recert_failure(pattern_recert, project_id, vm_name, err)
    except RuntimeError:
        raise
    except Exception:
        if pattern_recert:
            raise RuntimeError(
                f"Recert required (pattern has expired certs) but recert endpoint unavailable for {vm_name}"
            )
        logger.warning(
            "Deploy %s: recert error for %s — falling back to guestfish",
            project_id[:8],
            vm_name,
            exc_info=True,
        )
    return False


# Max kubelet-PKI wipe appliances to run at once. The wipes are independent per
# disk and run on the (large) host before any VM boots, so this can be generous;
# it caps only pathological node counts. Covers SNO/compact/3+2 in one batch.
_KUBELET_WIPE_MAX_PARALLEL = 6


def _start_guestfish_clean_kubelet_certs(host, project_id, vm, topology, pool):
    """Start the guestfish kubelet-PKI wipe for ONE RHCOS VM on the host agent.

    Returns ``(vm_name, job_id)`` for the caller to await, or ``None`` when there
    is no boot disk / the start failed non-fatally. Raises ``RuntimeError`` only
    when guestfish itself is missing on the host (fatal — it affects every node).
    """
    vm_disks = _find_vm_disks(vm["node_id"], topology)
    boot_disk = next(
        (d for d in vm_disks if d.get("format") == "qcow2"),
        None,
    )
    vm_name = vm.get("name", vm["node_id"][:8])
    if not boot_disk:
        logger.warning(
            "Deploy %s: no qcow2 boot disk for RHCOS VM %s, skipping cert cleanup",
            project_id[:8],
            vm_name,
        )
        return None

    disk = _disk_path(
        project_id,
        vm["node_id"],
        boot_disk["node_id"],
        boot_disk["format"],
        pool,
    )
    operations = [
        {"action": "rm-rf", "path": "/var/lib/kubelet/pki"},
        {"action": "rm-f", "path": "/var/lib/kubelet/kubeconfig"},
    ]
    logger.info("Deploy %s: cleaning kubelet certs from %s", project_id[:8], vm_name)
    try:
        job_id = start_job(
            host,
            "/vms/modify-fs",
            {"disk": disk, "operations": operations},
        )
        return (vm_name, job_id)
    except Exception as e:
        err_msg = str(e)
        if "No such file or directory" in err_msg and "guestfish" in err_msg:
            raise DeployError(
                "guestfish not installed on host — install libguestfs-tools-c"
            ) from e
        # A wipe that can't even start means the recert can't proceed. Fail hard
        # rather than boot stale-cert nodes / fall through to a fresh OCP install.
        raise DeployError(
            f"kubelet PKI wipe could not start for {vm_name}: {err_msg}"
        ) from e


def _await_guestfish_clean_kubelet_certs(host, project_id, vm_name, job_id):
    """Await a started kubelet-PKI wipe job.

    Returns an error string on failure (job failed or wait errored), or ``None``
    on success. The caller aborts the deploy on any failure — a partial/failed
    wipe must never fall through to a fresh OCP install.
    """
    try:
        job = wait_for_job(host, job_id, timeout=120)
    except Exception as e:
        logger.warning(
            "Deploy %s: cert cleanup wait error for %s",
            project_id[:8],
            vm_name,
            exc_info=True,
        )
        return f"{vm_name}: {e}"
    if job.get("status") == "failed":
        err = job.get("result", {}).get("error", "unknown")
        logger.warning(
            "Deploy %s: cert cleanup failed for %s: %s",
            project_id[:8],
            vm_name,
            err,
        )
        return f"{vm_name}: {err}"
    logger.info(
        "Deploy %s: cert cleanup complete for %s",
        project_id[:8],
        vm_name,
    )
    return None


def _clean_kubelet_certs(
    host, project_id, topology, pool, pattern_recert=False, common_password=None
):
    """Delete stale kubelet PKI from RHCOS disks before VM startup (ALL node types).

    Every OCP pattern recert now uses guestfish: wipe only the kubelet PKI so each
    node re-bootstraps a fresh client cert, while PRESERVING the cluster CA +
    service-account signing key. The online CSR approval + kube-apiserver redeploy
    happen in the ops-pod recert monitor. The Red Hat ``recert`` tool is
    retired — it regenerated the CA + SA-signing key + all certs, which invalidated
    the captured kubeconfig and left etcd-restored pods (OVN, etc.) crashlooping on
    stale creds. ``pattern_recert``/``common_password`` are accepted for signature
    compatibility but no longer drive the offline recert tool. Non-fatal.
    """
    _ = (pattern_recert, common_password)  # retained for call-site compatibility
    vms = _extract_vms(topology)
    rhcos_vms = [vm for vm in vms if vm.get("os") == "rhcos"]
    if not rhcos_vms:
        return

    # Start each node's guestfish wipe on the host agent, THEN await — batched so
    # at most _KUBELET_WIPE_MAX_PARALLEL appliances run at once. The host runs the
    # started jobs concurrently, so a multi-node cluster pays ~one appliance-boot
    # latency instead of N sequential ones (the wipe happens before any VM boots).
    step = _KUBELET_WIPE_MAX_PARALLEL
    failures: list[str] = []
    for i in range(0, len(rhcos_vms), step):
        started = []
        for vm in rhcos_vms[i : i + step]:
            job = _start_guestfish_clean_kubelet_certs(
                host, project_id, vm, topology, pool
            )
            if job:
                started.append(job)
        for vm_name, job_id in started:
            err = _await_guestfish_clean_kubelet_certs(
                host, project_id, vm_name, job_id
            )
            if err:
                failures.append(err)
    if failures:
        # A failed kubelet-PKI wipe means recert cannot bring the captured cluster
        # online. Abort — never fall through to a fresh OCP install that would
        # overwrite the pre-installed pattern disks.
        raise DeployError(
            "kubelet PKI wipe failed for pattern recert: " + "; ".join(failures)
        )


def _is_ocp_topology(topology: dict) -> bool:
    nodes = topology.get("nodes", [])
    return any(
        n.get("data", {}).get("os") == "rhcos"
        for n in nodes
        if n.get("type") == "vmNode"
    )


def _has_ocp_monitor(topology: dict) -> bool:
    """Check if any VM in the topology has ocpMonitor or configureBastionBrowser enabled."""
    return any(
        n.get("data", {}).get("ocpMonitor")
        or n.get("data", {}).get("configureBastionBrowser")
        for n in topology.get("nodes", [])
        if n.get("type") == "vmNode"
    )


def _is_pattern_deploy(topology: dict) -> bool:
    return any(
        n.get("data", {}).get("patternId")
        for n in topology.get("nodes", [])
        if n.get("type") == "storageNode"
    )


def _parse_node_readiness(result: str | None) -> tuple[list[str], int, int]:
    """Parse ``oc get nodes --no-headers`` output.

    Returns (items, ready_count, total).
    """
    if not result:
        return [], 0, 0
    items: list[str] = []
    ready_count = 0
    total = 0
    for line in result.strip().split("\n"):
        parts = line.split()
        if len(parts) >= 2:
            total += 1
            name, status = parts[0], parts[1]
            items.append(f"{name}: {status}")
            if "Ready" in status and "Not" not in status:
                ready_count += 1
    return items, ready_count, total


def _parse_operator_status(result: str | None) -> tuple[list[str], int, int]:
    """Parse ``oc get co --no-headers`` output.

    Returns (items, available_count, total).
    """
    if not result:
        return [], 0, 0
    items: list[str] = []
    available_count = 0
    total = 0
    for line in result.strip().split("\n"):
        parts = line.split()
        if len(parts) >= 4:
            name = parts[0]
            avail = parts[2]
            degraded = parts[4] if len(parts) > 4 else "False"
            total += 1
            if avail == "True":
                available_count += 1
                items.append(f"{name}: available")
            elif degraded == "True":
                items.append(f"{name}: degraded")
            else:
                items.append(f"{name}: progressing")
    return items, available_count, total


def _is_api_error(result: str | None) -> bool:
    """Return True if the oc command result indicates an API error."""
    if not result:
        return True
    lower = result.lower()
    return "error" in lower or "refused" in lower or "connection" in lower


def _resolve_monitor_context(project_id: str):
    """Validate preconditions for OCP health monitor and return context.

    Returns (project, host, topo, deploy_start) if monitor should start, else None.
    """
    from app.core.database import SessionLocal
    from app.models.project import Project

    db = SessionLocal()
    try:
        project = db.query(Project).filter_by(id=project_id).first()
        if (
            not project
            or project.ocp_status != "monitoring"
            or project.state != "active"
        ):
            logger.info(
                "OCP monitor %s: skipped (state=%s, ocp_status=%s)",
                project_id[:8],
                project.state if project else "missing",
                project.ocp_status if project else "missing",
            )
            return None
        host = db.query(Host).filter_by(id=project.host_id).first()
        if not host:
            logger.warning("OCP monitor: host not found for %s", project_id[:8])
            return None
        if host.host_type != "kubevirt-cluster" and host.agent_status != "connected":
            logger.info(
                "OCP monitor %s: skipped (host not connected: type=%s, agent=%s)",
                project_id[:8],
                host.host_type,
                host.agent_status,
            )
            return None
        topo = project.deployed_topology or project.topology or {}
        if not _has_ocp_monitor(topo):
            logger.info(
                "OCP monitor %s: skipped (no ocpMonitor in topo)", project_id[:8]
            )
            return None
        if project.ocp_install_elapsed is not None:
            logger.info("OCP monitor %s: skipped (already completed)", project_id[:8])
            return None
        if project.deploy_started_at:
            deploy_start = project.deploy_started_at.timestamp()
        elif project.ocp_monitor_started_at:
            deploy_start = project.ocp_monitor_started_at.timestamp()
        else:
            deploy_start = 0
        return project, host, topo, deploy_start
    finally:
        db.close()


def _start_vm_monitor(project_id, host_id, node, deploy_start):
    """Start a monitor thread for a single VM if not already running.

    Returns True if the VM was a monitor candidate, False otherwise.
    """
    data = node.get("data", {})
    if not data.get("ocpMonitor") and not data.get("configureBastionBrowser"):
        return False
    vm_id = node["id"]
    monitor_key = f"{project_id}:{vm_id}"
    if is_in_set(_HEALTH_MONITORS_SET, monitor_key):
        logger.info(
            "OCP monitor %s: VM %s already in monitor set, skipping",
            project_id[:8],
            data.get("label", vm_id[:8]),
        )
        return True
    vm_name = data.get("label") or data.get("name", vm_id[:8])
    kc = data.get("ocpKubeconfig")
    add_to_set(_HEALTH_MONITORS_SET, monitor_key, ttl=86400)
    threading.Thread(
        target=_monitor_ocp_vm_health,
        args=(project_id, host_id, vm_id, vm_name, kc, deploy_start),
        daemon=True,
        name=f"ocp-vm-{project_id[:8]}-{vm_name}",
    ).start()
    logger.info("OCP VM monitor started for %s/%s", project_id[:8], vm_name)
    return True


def maybe_start_ocp_health_monitor(project_id: str):
    """Start OCP health monitor if project needs it and one isn't already running."""
    logger.info("maybe_start_ocp_health_monitor called for %s", project_id[:8])
    ctx = _resolve_monitor_context(project_id)
    if not ctx:
        return
    _project, host, topo, deploy_start = ctx

    vm_candidates = 0
    for node in topo.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        if _start_vm_monitor(project_id, host.id, node, deploy_start):
            vm_candidates += 1
    if vm_candidates == 0:
        logger.info(
            "OCP monitor %s: no VMs with ocpMonitor found in topo", project_id[:8]
        )


def _exec_oc(host, project_id: str, command: str, timeout: int = 15):
    """Run an oc command directly — no bastion needed."""
    if host.host_type == "kubevirt-cluster":
        from app.core.database import SessionLocal
        from app.models.provider import Provider

        db = SessionLocal()
        try:
            provider = db.query(Provider).filter_by(id=host.provider_id).first()
            if not provider:
                raise RuntimeError("Provider not found")
            from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

            _, core_v1, _ = _get_k8s_clients(provider)
            namespace = _project_ns(provider, project_id)
            from app.services.providers.kubevirt import _find_exec_pod

            exec_pod = _find_exec_pod(core_v1, namespace, project_id)
            if not exec_pod:
                raise RuntimeError("No exec pod found")
            from kubernetes.stream import stream as k8s_stream

            result = k8s_stream(
                core_v1.connect_get_namespaced_pod_exec,
                exec_pod.metadata.name,
                namespace,
                container="exec",
                command=[
                    "sh",
                    "-c",
                    f"export KUBECONFIG=/root/.kube/config; {command}",
                ],
                stderr=True,
                stdout=True,
                stdin=False,
                tty=False,
                _preload_content=True,
                _request_timeout=timeout + 5,
            )
            return result.strip() if isinstance(result, str) else ""
        finally:
            db.close()
    else:
        from app.services.troshkad_client import start_job, wait_for_job

        job_id = start_job(
            host,
            "/oc-exec",
            {
                "project_id": project_id,
                "command": command,
                "timeout": timeout,
            },
        )
        job = wait_for_job(host, job_id, timeout=timeout + 15)
        if job.get("status") == "completed":
            result = job.get("result", {})
            if result.get("exit_code", 1) != 0:
                raise RuntimeError(
                    result.get("error") or result.get("output") or "oc-exec failed"
                )
            return result.get("output", "")
        raise RuntimeError(job.get("result", {}).get("error", "oc-exec failed"))


_ocpvirt_hosts: dict[str, bool] = {}


def _is_ocpvirt_host(host) -> bool:
    """Check if a host is on an ocpvirt provider (cached)."""
    if host.id in _ocpvirt_hosts:
        return _ocpvirt_hosts[host.id]
    from app.core.database import SessionLocal
    from app.models.provider import Provider

    db = SessionLocal()
    try:
        prov = db.query(Provider).filter_by(id=host.provider_id).first()
        result = prov.type == "ocpvirt" if prov else False
    finally:
        db.close()
    _ocpvirt_hosts[host.id] = result
    return result


def _exec_on_bastion(
    host,
    project_id: str,
    bastion_ip: str,
    password: str,
    command: str,
    timeout: int = 15,
):
    # Try direct oc for simple oc/kubectl commands (no bastion needed).
    # - kubevirt: exec pod has network access + mounted kubeconfig
    # - troshkad: oc-exec uses unshare --mount to set DNS to project dnsmasq
    # Skip shell pipelines (|, &&, ;) — those need the bastion SSH path.
    cmd_stripped = command.strip()
    if cmd_stripped.startswith(("oc ", "kubectl ")) and not any(
        c in command for c in ("|", "&&", ";")
    ):
        try:
            return _exec_oc(host, project_id, command, timeout)
        except Exception:
            pass

    if host.host_type == "kubevirt-cluster":
        return _exec_on_bastion_kubevirt(
            host, project_id, bastion_ip, password, command, timeout
        )
    return _exec_on_bastion_troshkad(
        host, project_id, bastion_ip, password, command, timeout
    )


def _exec_on_bastion_kubevirt(
    host, project_id, bastion_ip, _password, command, timeout
):
    import re as _re

    try:
        from app.core.database import SessionLocal
        from app.models.provider import Provider

        db = SessionLocal()
        try:
            provider = db.query(Provider).filter_by(id=host.provider_id).first()
        finally:
            db.close()
        if not provider:
            return None

        from kubernetes.stream import stream as k8s_stream

        from app.services.providers.kubevirt import (
            _find_exec_pod,
            _get_k8s_clients,
            _project_ns,
        )

        _, core_v1, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
        exec_pod = _find_exec_pod(core_v1, namespace, project_id)
        if not exec_pod:
            return None

        ssh_cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-o",
            f"ConnectTimeout={min(timeout, 10)}",
            "-i",
            "/root/.ssh/id_ed25519",
            f"cloud-user@{bastion_ip}",
            command,
        ]
        resp = k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            exec_pod.metadata.name,
            namespace,
            command=ssh_cmd,
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=True,
            _request_timeout=timeout + 10,
        )
        output = resp or ""
        if output:
            output = _re.sub(r"\x1b\[[0-9;]*m", "", output)
            lines = [
                l
                for l in output.split("\n")
                if l.strip()
                and not l.strip().startswith("OpenShift Console:")
                and not l.strip().startswith("Username:")
                and not l.strip().startswith("Password:")
            ]
            output = "\n".join(lines)
        return output or None
    except Exception:
        return None


def _exec_on_bastion_troshkad(host, project_id, bastion_ip, password, command, timeout):
    import re as _re

    try:
        job_id = start_job(
            host,
            "/vm/ssh-exec",
            {
                "project_id": project_id,
                "vm_ip": bastion_ip,
                "username": "cloud-user",
                "password": password,
                "command": command,
                "timeout": timeout,
            },
        )
        job = wait_for_job(host, job_id, timeout=timeout + 15)
        if job["status"] == "completed":
            result = job.get("result", {})
            if result.get("output"):
                output = _re.sub(r"\x1b\[[0-9;]*m", "", result["output"])
                lines = [
                    l
                    for l in output.split("\n")
                    if l.strip()
                    and not l.strip().startswith("OpenShift Console:")
                    and not l.strip().startswith("Username:")
                    and not l.strip().startswith("Password:")
                ]
                result["output"] = "\n".join(lines)
            if not result.get("error"):
                return result.get("output", "")
    except TroshkadError:
        pass
    return None


def _verify_bastion_browser(
    exec_fn, push_fn, project_id, vm_name=None, status_phase="browser"
):
    """Verify and fix bastion CA trust and browser credentials.

    Args:
        exec_fn: callable(command, timeout) that runs shell commands on the bastion.
        push_fn: callable(phase, detail) for progress updates.
        project_id: project ID for logging.
        vm_name: optional VM name for logging context.

    Returns True if bastion is ready, False otherwise.
    """
    import time as _t

    label = f"{project_id[:8]}/{vm_name}" if vm_name else project_id[:8]
    _VERIFY_SCRIPT = (
        "LIVE_FP=$(oc get secret -n openshift-ingress router-certs-default "
        "  -o jsonpath='{.data.tls\\.crt}' 2>/dev/null | base64 -d "
        "  | openssl x509 -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2); "
        "FILE_FP=$(openssl x509 -noout -fingerprint -sha256 "
        "  -in /etc/pki/ca-trust/source/anchors/ocp-ingress.pem 2>/dev/null | cut -d= -f2); "
        'if [ -n "$LIVE_FP" ] && [ "$LIVE_FP" = "$FILE_FP" ]; then echo "ca:ok"; '
        'elif [ -z "$LIVE_FP" ]; then echo "ca:pending"; '
        'else echo "ca:stale"; fi; '
        "LJ=$(find /home/cloud-user/.mozilla/firefox -name logins.json 2>/dev/null | head -1); "
        "PW_FILE=/home/cloud-user/ocp-install/auth/kubeadmin-password; "
        'if [ -n "$LJ" ] && grep -q encryptedUsername "$LJ" 2>/dev/null; then '
        '  if [ -f "$PW_FILE" ]; then '
        '    PW_MT=$(stat -c %Y "$PW_FILE" 2>/dev/null || echo 0); '
        '    LJ_MT=$(stat -c %Y "$LJ" 2>/dev/null || echo 0); '
        '    if [ "$LJ_MT" -ge "$PW_MT" ]; then echo "logins:ok"; else echo "logins:stale"; fi; '
        '  else echo "logins:ok"; fi; '
        'elif [ -z "$LJ" ]; then echo "logins:missing"; '
        'else echo "logins:stale"; fi'
    )
    _CA_UPDATE_CMD = (
        "oc get secret -n openshift-ingress router-certs-default "
        "-o jsonpath='{.data.tls\\.crt}' 2>/dev/null | base64 -d "
        "| sudo tee /etc/pki/ca-trust/source/anchors/ocp-ingress.pem >/dev/null "
        "&& sudo update-ca-trust"
    )
    _AUTOLOGIN_CMD = (
        "export GECKODRIVER_PATH=/usr/local/bin/geckodriver; "
        "CONSOLE_URL=$(oc whoami --show-console 2>/dev/null); "
        '[ -n "$CONSOLE_URL" ] && [ -f /home/cloud-user/ocp-autologin.py ] && '
        'python3 /home/cloud-user/ocp-autologin.py "$CONSOLE_URL" 2>&1 || true'
    )

    for _ in range(18):
        verify = exec_fn(_VERIFY_SCRIPT, timeout=20)
        if verify and "ca:ok" in verify and "logins:ok" in verify:
            return True

        if _apply_bastion_browser_fixes(
            verify, exec_fn, push_fn, _CA_UPDATE_CMD, _AUTOLOGIN_CMD, status_phase
        ):
            _t.sleep(5)
            continue
        push_fn(status_phase, "waiting for bastion setup")
        _t.sleep(10)

    logger.warning("OCP monitor %s: bastion browser setup incomplete", label)
    return False


def _apply_bastion_browser_fixes(
    verify, exec_fn, push_fn, ca_cmd, autologin_cmd, status_phase="browser"
):
    """Check for and apply CA cert / browser credential fixes. Returns True if fixes applied."""
    needs_fix = []
    if verify and "ca:stale" in verify:
        needs_fix.append(_MSG_CA_CERT)
    if verify and ("logins:stale" in verify or "logins:missing" in verify):
        needs_fix.append(_MSG_BROWSER_CREDS)
    if not needs_fix:
        return False
    push_fn(status_phase, f"bastion {', '.join(needs_fix)} stale, updating...")
    if _MSG_CA_CERT in needs_fix:
        exec_fn(ca_cmd, timeout=15)
    if _MSG_BROWSER_CREDS in needs_fix:
        exec_fn(_KILL_BROWSER_CMD, timeout=10)
        exec_fn(_CLEAR_BASTION_OCP_COOKIES_CMD, timeout=10)
        exec_fn(_ENSURE_FIREFOX_PROFILE_CMD, timeout=20)
        exec_fn(autologin_cmd, timeout=90)
    return True


def _approve_pending_csrs(host, project_id, bastion_ip, password):
    """Approve any pending OCP CSRs on the cluster. Returns count approved."""
    result = _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        "oc get csr --no-headers 2>/dev/null",
        timeout=10,
    )
    if not result:
        return 0
    pending_names = []
    for line in result.strip().split("\n"):
        parts = line.split()
        if len(parts) >= 4 and "Pending" in line:
            pending_names.append(parts[0])
    if not pending_names:
        return 0
    for name in pending_names:
        _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            f"oc adm certificate approve {name} 2>/dev/null",
            timeout=10,
        )
    logger.info(
        "Approved %d pending CSR(s) for project %s",
        len(pending_names),
        project_id[:8],
    )
    return len(pending_names)


def _monitor_ocp_health(
    project_id: str, host_id: str, topology: dict, deploy_start: float = 0
):
    from app.core.database import SessionLocal as _SL2

    _mon_db = _SL2()
    try:
        _ocp_health_inner(project_id, host_id, topology, deploy_start, _mon_db)
    except Exception as e:
        logger.exception("OCP health monitor %s failed: %s", project_id[:8], e)
    finally:
        remove_from_set(_HEALTH_MONITORS_SET, project_id)
        _mon_db.close()


def _monitor_ocp_vm_health(
    project_id: str,
    host_id: str,
    vm_id: str,
    vm_name: str,
    kubeconfig_content: str,
    deploy_start: float = 0,
):
    """Monitor a single OCP cluster identified by its kubeconfig (e.g. a SNO).

    Writes the kubeconfig to a temp file on the bastion, then monitors
    node readiness, CSR approval, and operator availability.
    """
    from app.core.database import SessionLocal as _SL3

    monitor_key = f"{project_id}:{vm_id}"
    db = _SL3()
    try:
        _ocp_vm_health_inner(
            project_id, host_id, vm_id, vm_name, kubeconfig_content, deploy_start, db
        )
    except Exception as e:
        logger.exception("OCP VM monitor %s/%s failed: %s", project_id[:8], vm_name, e)
    finally:
        remove_from_set(_HEALTH_MONITORS_SET, monitor_key)
        db.close()


def _extract_bastion_info(nodes):
    """Extract bastion node, IP, and password from topology nodes."""
    bastion = next(
        (
            n
            for n in nodes
            if n.get("type") == "vmNode" and n.get("data", {}).get("label") == "bastion"
        ),
        None,
    )
    bastion_ip = ""
    password = ""
    if bastion:
        for nic in bastion.get("data", {}).get("nics", []):
            if nic.get("ip"):
                bastion_ip = nic["ip"]
                break
        password = bastion.get("data", {}).get("ciCloudUserPassword", "")
    return bastion, bastion_ip, password


def _node_kubeadmin_password(node):
    return node.get("data", {}).get("ocpKubeadminPassword")


def _first_kubeadmin_password(nodes, predicate):
    return next(
        (
            pw
            for n in nodes
            if predicate(n)
            for pw in [_node_kubeadmin_password(n)]
            if pw
        ),
        None,
    )


def _extract_ocp_kubeadmin_password(nodes, vm_id=None):
    """Return kubeadmin password from topology (set after recert)."""
    if vm_id:
        pw = _first_kubeadmin_password(nodes, lambda n: n.get("id") == vm_id)
        if pw:
            return pw
    return _first_kubeadmin_password(nodes, lambda n: n.get("type") == "vmNode")


def _apply_kubeadmin_pw_to_topology(topo: dict, vm_id: str, pw: str) -> bool:
    """Set ocpKubeadminPassword on matching VM node. Returns True if changed."""
    for n in topo.get("nodes", []):
        if n.get("id") == vm_id and n.get("type") == "vmNode":
            data = n.setdefault("data", {})
            if data.get("ocpKubeadminPassword") != pw:
                data["ocpKubeadminPassword"] = pw
                return True
    return False


def _persist_ocp_kubeadmin_password(project_id, vm_id, pw):
    """Store the installer-generated kubeadmin password on the VM node so the UI
    shows the real value. Recert sets ocpKubeadminPassword directly; the Agent
    Installer generates it on the bastion, so the monitor reads it back here."""
    try:
        from sqlalchemy.orm.attributes import flag_modified

        from app.core.database import SessionLocal
        from app.models.project import Project

        db = SessionLocal()
        try:
            p = db.query(Project).filter_by(id=project_id).first()
            if not p:
                return
            changed = False
            for attr in ("deployed_topology", "topology"):
                topo = getattr(p, attr, None)
                if not topo:
                    continue
                if _apply_kubeadmin_pw_to_topology(topo, vm_id, pw):
                    flag_modified(p, attr)
                    changed = True
            if changed:
                db.commit()
        finally:
            db.close()
    except Exception:
        logger.exception("Failed to persist kubeadmin password for %s", project_id[:8])


def _write_bastion_kubeadmin_password(
    host, project_id, bastion_ip, ssh_password, kubeadmin_pw
):
    """Write kubeadmin password to the bastion auth directory."""
    import base64

    pw_b64 = base64.b64encode(kubeadmin_pw.encode()).decode()
    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        ssh_password,
        "mkdir -p /home/cloud-user/ocp-install/auth && "
        f"echo '{pw_b64}' | base64 -d > /home/cloud-user/ocp-install/auth/kubeadmin-password && "
        "chown cloud-user:cloud-user /home/cloud-user/ocp-install/auth/kubeadmin-password",
        timeout=10,
    )


def _ensure_bastion_geckodriver(host, project_id, bastion_ip, ssh_password):
    """Install geckodriver on bastion if missing (bastion-builder normally includes it)."""
    from app.services.ocp_autologin import GECKODRIVER_URL

    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        ssh_password,
        "GECKO=/usr/local/bin/geckodriver; "
        'if [ ! -x "$GECKO" ]; then '
        f"curl -sfL {GECKODRIVER_URL} | sudo tar xz -C /usr/local/bin/; "
        "sudo chmod +x /usr/local/bin/geckodriver; fi; "
        "test -x /usr/local/bin/geckodriver && echo geckodriver:ok || echo geckodriver:missing",
        timeout=60,
    )


def _ensure_bastion_selenium(host, project_id, bastion_ip, ssh_password):
    """Ensure selenium Python package is available on the bastion."""
    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        ssh_password,
        "python3 -c 'import selenium' 2>/dev/null || pip3 install --user selenium",
        timeout=120,
    )


def _deploy_bastion_autologin_script(host, project_id, bastion_ip, ssh_password):
    """Deploy Selenium-based ocp-autologin.py (replaces bastion-image variant)."""
    import base64

    from app.services.ocp_autologin import OCP_AUTOLOGIN_SCRIPT

    script_b64 = base64.b64encode(OCP_AUTOLOGIN_SCRIPT.encode()).decode()
    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        ssh_password,
        f"echo '{script_b64}' | base64 -d > /home/cloud-user/ocp-autologin.py && "
        "chown cloud-user:cloud-user /home/cloud-user/ocp-autologin.py && "
        "chmod 755 /home/cloud-user/ocp-autologin.py",
        timeout=10,
    )


def _approve_csrs_if_due(approve_fn, push_fn, last_check, interval=30):
    """Approve pending CSRs if enough time has elapsed. Returns updated timestamp."""
    import time as _t

    now = _t.time()
    if now - last_check < interval:
        return last_check
    approved = approve_fn()
    if approved:
        push_fn("certs", f"approved {approved} certificate(s)")
    return now


def _ocp_vm_wait_for_operators(
    oc_fn, approve_fn, push_fn, deadline, *, should_abort=None
):
    """Wait for cluster operators to become available, approving CSRs along the way.

    Returns True when every operator is available, False on deadline/abort.
    ``should_abort`` is polled each iteration so a project stop mid-wait stops
    the ``oc`` traffic immediately instead of running to the deadline.
    """
    import time as _t

    push_fn("operators", "waiting for cluster operators")
    last_csr_check_ops = 0.0
    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        last_csr_check_ops = _approve_csrs_if_due(
            approve_fn, push_fn, last_csr_check_ops
        )
        result = oc_fn("oc get co --no-headers 2>/dev/null", timeout=15)
        if not _is_api_error(result):
            items, available_count, total = _parse_operator_status(result)
            if total > 0:
                push_fn(
                    "operators",
                    f"{available_count}/{total} operators available",
                    items,
                )
                if available_count >= total:
                    return True
        else:
            push_fn("operators", _MSG_WAITING_API)
        _t.sleep(10)
    return False


def _ocp_vm_poll_with_csrs(oc_fn, approve_fn, push_fn, deadline, *, should_abort=None):
    """Poll for nodes Ready + operators available, approving CSRs along the way.

    Returns False when ``should_abort`` fires (project left ``active``), True
    otherwise. An abort returns before the operator phase so no further ``oc``
    commands run against a powered-off cluster.
    """
    import time as _t

    # Wait for nodes Ready
    push_fn("nodes", "waiting for nodes to be Ready")
    last_csr_check = 0.0
    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        last_csr_check = _approve_csrs_if_due(approve_fn, push_fn, last_csr_check)
        result = oc_fn(_CMD_GET_NODES, timeout=10)
        if not _is_api_error(result):
            items, ready_count, total = _parse_node_readiness(result)
            if total > 0:
                push_fn("nodes", f"{ready_count}/{total} ready", items)
                if ready_count >= total:
                    break
        else:
            push_fn("nodes", _MSG_WAITING_API)
        _t.sleep(5)

    # Wait for cluster operators
    if should_abort and should_abort():
        return False
    _ocp_vm_wait_for_operators(
        oc_fn, approve_fn, push_fn, deadline, should_abort=should_abort
    )
    return not (should_abort and should_abort())


def _check_vm_route_http(oc_fn, route_prefix):
    """Curl a route via oc_fn and return the HTTP status code string."""
    raw = (
        oc_fn(
            f"curl -skm 10 -o /dev/null -w '%{{http_code}}' "
            f"https://{route_prefix}."
            "$(oc whoami --show-server 2>/dev/null | sed 's|https://api\\.||;s|:6443||') "
            "2>/dev/null || echo 000",
            timeout=20,
        )
        or "000"
    ).strip()
    return raw


def _is_route_ready(code):
    """Return True if the HTTP code indicates the route is responding."""
    return code.startswith(("2", "3")) or code == "403"


def _http_suffix(code):
    """Return a formatted HTTP code suffix for status messages."""
    normalized = (code or "").strip()
    if not normalized or set(normalized) <= {"0"}:
        return ""
    return f" (HTTP {normalized})"


def _check_vm_console_and_oauth(oc_fn, push_fn, _t):
    """Check console and OAuth routes. Returns True if both ready, False otherwise."""
    push_fn("console", "console operator available, verifying route...")
    console_code = _check_vm_route_http(oc_fn, "console-openshift-console.apps")
    if not _is_route_ready(console_code):
        push_fn("console", f"waiting for console route{_http_suffix(console_code)}")
        _t.sleep(10)
        return False
    oauth_code = _check_vm_route_http(oc_fn, "oauth-openshift.apps")
    if not _is_route_ready(oauth_code):
        push_fn("console", f"waiting for OAuth route{_http_suffix(oauth_code)}")
        _t.sleep(10)
        return False
    push_fn("console", "console and OAuth ready")
    return True


def _ocp_vm_wait_for_console(
    oc_fn, approve_fn, push_fn, deadline, *, should_abort=None
):
    """Wait for console and OAuth routes to respond.

    Returns True once both routes answer, False on deadline/abort.
    """
    import time as _t

    push_fn("console", _MSG_WAITING_CONSOLE)
    last_csr_check_console = 0.0
    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        last_csr_check_console = _approve_csrs_if_due(
            approve_fn, push_fn, last_csr_check_console
        )
        result = oc_fn("oc get co console --no-headers 2>/dev/null", timeout=15)
        if result and "error" not in result.lower():
            parts = result.strip().split()
            co_available = parts[2] == "True" if len(parts) >= 4 else False
            if co_available:
                if _check_vm_console_and_oauth(oc_fn, push_fn, _t):
                    return True
                continue
        push_fn("console", _MSG_WAITING_CONSOLE)
        _t.sleep(5)
    return False


def _sync_bastion_kubeadmin_pw(
    nodes, vm_id, host, project_id, bastion_ip, password, _oc, _push, status_phase
) -> None:
    """Write kubeadmin password to bastion (or read it back into topology)."""
    kubeadmin_pw = _extract_ocp_kubeadmin_password(nodes, vm_id)
    if kubeadmin_pw:
        _push(status_phase, "syncing kubeadmin password to bastion")
        _write_bastion_kubeadmin_password(
            host, project_id, bastion_ip, password, kubeadmin_pw
        )
        return
    if not vm_id:
        return
    read_pw = _oc(
        "cat /home/cloud-user/ocp-install/auth/kubeadmin-password 2>/dev/null",
        timeout=10,
    )
    read_pw = (read_pw or "").strip()
    if read_pw:
        _push(status_phase, "reading kubeadmin password from bastion")
        _persist_ocp_kubeadmin_password(project_id, vm_id, read_pw)


def _configure_bastion_browser(
    nodes,
    vm_id,
    kc_path,
    host,
    project_id,
    bastion_ip,
    password,
    _oc,
    _push,
    vm_name,
    status_phase,
):
    """Copy kubeconfig, refresh CA, sync password, and deploy browser autologin."""
    if kc_path:
        _push(status_phase, "setting bastion kubeconfig for this cluster")
        _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            f"mkdir -p /home/cloud-user/ocp-install/auth /home/cloud-user/.kube;"
            f" cp {kc_path} /home/cloud-user/ocp-install/auth/kubeconfig;"
            f" cp {kc_path} /home/cloud-user/.kube/config;"
            f" chown -R cloud-user:cloud-user"
            " /home/cloud-user/ocp-install /home/cloud-user/.kube 2>/dev/null || true",
            timeout=10,
        )

    _push(status_phase, "refreshing bastion CA trust")
    _oc(
        "oc get secret -n openshift-ingress router-certs-default "
        "-o jsonpath='{.data.tls\\.crt}' 2>/dev/null | base64 -d "
        "| sudo tee /etc/pki/ca-trust/source/anchors/ocp-ingress.pem >/dev/null "
        "&& sudo update-ca-trust",
        timeout=15,
    )

    _sync_bastion_kubeadmin_pw(
        nodes, vm_id, host, project_id, bastion_ip, password, _oc, _push, status_phase
    )

    _push(status_phase, "deploying browser autologin script")
    _ensure_bastion_geckodriver(host, project_id, bastion_ip, password)
    _ensure_bastion_selenium(host, project_id, bastion_ip, password)
    _deploy_bastion_autologin_script(host, project_id, bastion_ip, password)

    _push(status_phase, "ensuring Firefox profile")
    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        _KILL_BROWSER_CMD
        + "; "
        + _CLEAR_BASTION_OCP_COOKIES_CMD
        + "; "
        + _ENSURE_FIREFOX_PROFILE_CMD,
        timeout=25,
    )

    _push(status_phase, "verifying bastion browser setup")
    return _verify_bastion_browser(
        _oc, _push, project_id, vm_name, status_phase=status_phase
    )


def _configure_bastion_and_cleanup(
    nodes,
    vm_id,
    kc_path,
    host,
    project_id,
    bastion_ip,
    password,
    _oc,
    _push,
    vm_name=None,
    status_phase="browser",
):
    """Configure bastion browser if flag is set, then clean up temp kubeconfig."""
    vm_node = next((n for n in nodes if n["id"] == vm_id), None)
    configure_browser = vm_node and vm_node.get("data", {}).get(
        "configureBastionBrowser"
    )
    if configure_browser:
        return _configure_bastion_browser(
            nodes,
            vm_id,
            kc_path,
            host,
            project_id,
            bastion_ip,
            password,
            _oc,
            _push,
            vm_name,
            status_phase,
        )

    if kc_path:
        _exec_on_bastion(
            host, project_id, bastion_ip, password, f"rm -f {kc_path}", timeout=5
        )
    return None


def _setup_bastion_kubeconfig(
    host, project_id, vm_id, bastion_ip, password, kubeconfig_content
):
    """Write kubeconfig to bastion if provided, return effective kc path."""
    kc_path = None
    if kubeconfig_content:
        kc_path = f"/tmp/troshka-kc-{vm_id[:8]}.yaml"
        import base64

        kc_b64 = base64.b64encode(kubeconfig_content.encode()).decode()
        _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            f"echo '{kc_b64}' | base64 -d > {kc_path}",
            timeout=10,
        )

    bastion_kc = "/home/cloud-user/ocp-install/auth/kubeconfig"
    return kc_path, kc_path or bastion_kc


def _make_oc_and_csr_helpers(
    host, project_id, bastion_ip, password, effective_kc, vm_name
):
    """Build _oc and _approve_csrs closures for bastion exec."""

    def _oc(cmd, timeout=15):
        return _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            f"export KUBECONFIG={effective_kc}; {cmd}",
            timeout=timeout,
        )

    def _approve_csrs():
        result = _oc("oc get csr --no-headers 2>/dev/null", timeout=10)
        if not result:
            return 0
        pending = [
            l.split()[0]
            for l in result.strip().split("\n")
            if l.split() and len(l.split()) >= 4 and "Pending" in l
        ]
        for name in pending:
            _oc(f"oc adm certificate approve {name} 2>/dev/null", timeout=10)
        if pending:
            logger.info(
                "VM monitor %s/%s: approved %d CSR(s)",
                project_id[:8],
                vm_name,
                len(pending),
            )
        return len(pending)

    return _oc, _approve_csrs


def _ocp_vm_wait_for_api(_oc, _push, deadline, *, should_abort=None):
    """Wait for the OCP API to answer ``oc get nodes``.

    Returns True when the API is up, False on deadline or abort. An abort does
    not push a "timeout" frame: the project was stopped on purpose, so the
    status is left for the next start to resolve.
    """
    import time as _t

    _push("oc", _MSG_WAITING_API)
    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        try:
            result = _oc(_CMD_GET_NODES, timeout=10)
            if result and "Ready" in result:
                return True
        except Exception:
            pass
        _push("oc", _MSG_WAITING_API)
        _t.sleep(10)
    _push("timeout", "OpenShift API server not reachable; check cluster install logs")
    return False


def _ocp_vm_restart_ingress(_oc, _push, skip=False):
    if skip:
        return
    _push("console", "restarting ingress router")
    _oc(
        "oc rollout restart deployment/router-default -n openshift-ingress 2>/dev/null || true",
        timeout=15,
    )


def _ocp_vm_final_csr_sweep(_approve_csrs, _push, *, should_abort=None):
    """Approve any last CSRs; stops early if the project leaves ``active``."""
    import time as _t

    for _ in range(6):
        if should_abort and should_abort():
            return
        approved = _approve_csrs()
        if not approved:
            break
        _push("certs", f"approved {approved} certificate(s)")
        _t.sleep(10)


def _ocp_vm_monitor_load_context(db, project_id, host_id, vm_name):
    """Load host/project for OCP VM monitor; return (host, topo) or None."""
    from app.models.host import Host as _Host3
    from app.models.project import Project as _VmProj

    host = db.query(_Host3).filter_by(id=host_id).first()
    if not host:
        logger.warning(
            "OCP VM monitor %s/%s: host %s not found",
            project_id[:8],
            vm_name,
            host_id[:8],
        )
        return None

    project = db.query(_VmProj).filter_by(id=project_id).first()
    if not project or project.state != "active":
        logger.warning(
            "OCP VM monitor %s/%s: project not found or not active (state=%s)",
            project_id[:8],
            vm_name,
            project.state if project else "missing",
        )
        return None

    topo = project.deployed_topology or project.topology or {}
    return host, topo


def _ocp_vm_monitor_finalize(
    project_id, vm_name, configure_browser, browser_ready, elapsed_secs, _push
):
    """Push final monitor status and persist ocp_status."""
    if configure_browser and not browser_ready:
        _push("warning", f"{vm_name} cluster ready (bastion browser not configured)")
        _ocp_update_status(project_id, "warning", elapsed_secs)
        return

    _push("ready", f"{vm_name} cluster ready")
    _ocp_update_status(project_id, "ready", elapsed_secs)


def _ocp_vm_health_inner(
    project_id, host_id, vm_id, vm_name, kubeconfig_content, deploy_start, db
):
    import time as _t

    logger.info(
        "OCP VM monitor %s/%s: inner started (host=%s)",
        project_id[:8],
        vm_name,
        host_id[:8],
    )
    loaded = _ocp_vm_monitor_load_context(db, project_id, host_id, vm_name)
    if not loaded:
        return
    host, topo = loaded

    start = deploy_start or _t.time()

    def _elapsed():
        s = int(_t.time() - start)
        return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"

    def _push(phase, detail, items=None):
        detail_with_time = f"{detail} ({_elapsed()})"
        _ocp_push_status(
            project_id,
            phase,
            detail_with_time,
            items,
            vm_id=vm_id,
            vm_name=vm_name,
        )

    def _aborted() -> bool:
        return _monitor_owner_off(project_id)

    def _stand_down():
        logger.info(
            "OCP VM monitor %s/%s: project left active — standing down",
            project_id[:8],
            vm_name,
        )

    # Find bastion for exec
    nodes = topo.get("nodes", [])
    vm_node = next((n for n in nodes if n["id"] == vm_id), None)
    is_recert = bool(vm_node and vm_node.get("data", {}).get("recertEnabled"))
    _bastion, bastion_ip, password = _extract_bastion_info(nodes)

    if not bastion_ip:
        # Bastionless is a first-class deploy path, not an error: the ops-pod
        # install monitor owns ocp_status (it runs the recert/install, approves
        # CSRs, and finalizes ready/failed). This per-VM monitor only adds
        # bastion-side extras (browser config), so it cleanly stands down here.
        logger.info(
            "OCP VM monitor %s/%s: bastionless — ops-pod monitor owns status",
            project_id[:8],
            vm_name,
        )
        return

    kc_path, effective_kc = _setup_bastion_kubeconfig(
        host, project_id, vm_id, bastion_ip, password, kubeconfig_content
    )
    _oc, _approve_csrs = _make_oc_and_csr_helpers(
        host, project_id, bastion_ip, password, effective_kc, vm_name
    )

    deadline = _t.time() + 1800
    logger.info("OCP VM monitor started for %s/%s", project_id[:8], vm_name)

    if not _ocp_vm_wait_for_api(_oc, _push, deadline, should_abort=_aborted):
        if _aborted():
            return _stand_down()
        _ocp_update_status(project_id, "error", int(_t.time() - start))
        return

    _ocp_vm_poll_with_csrs(_oc, _approve_csrs, _push, deadline, should_abort=_aborted)
    if _aborted():
        return _stand_down()
    _ocp_vm_restart_ingress(_oc, _push, skip=is_recert)
    if not is_recert:
        _t.sleep(10)
    _ocp_vm_wait_for_console(_oc, _approve_csrs, _push, deadline, should_abort=_aborted)
    if _aborted():
        return _stand_down()

    _ocp_vm_final_csr_sweep(_approve_csrs, _push, should_abort=_aborted)
    if _aborted():
        return _stand_down()

    configure_browser = bool(
        vm_node and vm_node.get("data", {}).get("configureBastionBrowser")
    )
    if _aborted():
        return _stand_down()
    browser_ready = True
    if configure_browser:
        browser_ready = bool(
            _configure_bastion_and_cleanup(
                nodes,
                vm_id,
                kc_path,
                host,
                project_id,
                bastion_ip,
                password,
                _oc,
                _push,
                vm_name=vm_name,
                status_phase="browser",
            )
        )
        if _aborted():
            return _stand_down()

    elapsed_secs = int(_t.time() - start)
    _ocp_vm_monitor_finalize(
        project_id, vm_name, configure_browser, browser_ready, elapsed_secs, _push
    )

    logger.info(
        "OCP VM monitor complete for %s/%s (%s)",
        project_id[:8],
        vm_name,
        _elapsed(),
    )


def _ocp_update_status(project_id, status, elapsed_secs=None):
    """Update ocp_status (and optionally ocp_install_elapsed) in the DB."""
    try:
        from app.core.database import SessionLocal
        from app.models.project import Project

        db = SessionLocal()
        p = db.query(Project).filter_by(id=project_id).first()
        if p:
            p.ocp_status = status
            if elapsed_secs is not None:
                p.ocp_install_elapsed = elapsed_secs
            db.commit()
        db.close()
    except Exception:
        logger.exception("Failed to update ocp_status for %s", project_id[:8])


def _persist_control_plane_usable_milestone(project_id: str, elapsed_secs: int) -> bool:
    """Persist the control-plane-usable milestone timestamp + elapsed (idempotent).

    Sets ``ocp_control_plane_usable_at`` to now and ``ocp_control_plane_usable_elapsed``
    to the given elapsed seconds (from deploy start). Only persists if not already set
    (first-time-only, idempotent).

    Returns True if the milestone was newly persisted, False if already set.
    """
    import datetime

    try:
        from app.core.database import SessionLocal
        from app.models.project import Project

        db = SessionLocal()
        p = db.query(Project).filter_by(id=project_id).first()
        if p and p.ocp_control_plane_usable_at is None:
            p.ocp_control_plane_usable_at = datetime.datetime.now(datetime.UTC)
            p.ocp_control_plane_usable_elapsed = elapsed_secs
            db.commit()
            logger.info(
                "Project %s: control-plane-usable milestone reached at %ds",
                project_id[:8],
                elapsed_secs,
            )
            db.close()
            return True
        db.close()
        return False
    except Exception:
        logger.exception(
            "Failed to persist control-plane-usable milestone for %s", project_id[:8]
        )
        return False


def _check_control_plane_usable_milestone(
    project_id: str,
    per_cluster_logs: dict[str, str],
    cluster_keys: list[str],
    elapsed_secs: int,
) -> None:
    """Detect and persist the control-plane-usable milestone (once per project).

    Scans each cluster's log for the ``control-plane-usable`` marker. On first
    detection (across all clusters), persists the milestone timestamp + elapsed and
    publishes a one-time progress notification. Idempotent: subsequent detections are
    no-ops (the persist function returns False when already set, preventing repeated
    progress notifications across monitor iterations).
    """
    from app.services.ocp.ops_pod_install import has_control_plane_usable_marker

    # Multi-cluster simplification: milestone is project-level, not per-cluster.
    # Once ANY cluster reaches control-plane-usable, the project gate opens. This
    # break means we persist the milestone on first detection and stop checking.
    for cluster_key in cluster_keys:
        log_text = per_cluster_logs.get(cluster_key, "")
        if has_control_plane_usable_marker(log_text, cluster_key):
            persisted = _persist_control_plane_usable_milestone(
                project_id, elapsed_secs
            )
            # Only publish progress if we just persisted the milestone (first time).
            if persisted:
                mins, secs = divmod(elapsed_secs, 60)
                detail = f"reached at {mins}m {secs}s"
                _update_deploy_progress(
                    project_id, "control-plane-usable", detail=detail
                )
            # Once we've found the marker in any cluster, no need to check others.
            break


def _persist_deferred_workers_joined(project_id: str, cluster: dict) -> bool:
    """Flip deferred workers to powerOnAtDeploy after join (idempotent).

    Updates both ``topology`` and ``deployed_topology`` so canvas save and
    pattern capture see ``powerOnAtDeploy: true`` / ``deferOcpInstall: false``.
    Pushes a topology-update (with deployed baseline) so an open canvas does
    not keep the pre-join flags and read as falsely dirty.
    Returns True when any node was changed.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.core.database import SessionLocal
    from app.models.project import Project
    from app.services.ocp.join_deferred_workers import mark_deferred_workers_joined
    from app.services.ws_pubsub import notify_project

    try:
        db = SessionLocal()
        try:
            p = db.query(Project).filter_by(id=project_id).first()
            if not p:
                return False
            changed = False
            for attr in ("topology", "deployed_topology"):
                topo = getattr(p, attr, None)
                if not topo:
                    continue
                if mark_deferred_workers_joined(topo, cluster):
                    flag_modified(p, attr)
                    changed = True
            if changed:
                db.commit()
                db.refresh(p)
                logger.info(
                    "Project %s: deferred workers joined — "
                    "powerOnAtDeploy=true for cluster %s",
                    project_id[:8],
                    cluster.get("id") or cluster.get("name") or "?",
                )
                from app.api.projects import _client_topology_snapshot

                notify_project(
                    project_id,
                    {
                        "type": "topology-update",
                        "topology": _client_topology_snapshot(p, db=db),
                        "deployed_topology": p.deployed_topology,
                    },
                )
            return changed
        finally:
            db.close()
    except Exception:
        logger.exception(
            "Failed to persist deferred-workers-joined for %s", project_id[:8]
        )
        return False


def _check_deferred_workers_joined(
    project_id: str,
    per_cluster_logs: dict[str, str],
    clusters: list[dict],
) -> None:
    """When ops-pod logs show workers converged, flip powerOnAtDeploy (once)."""
    from app.services.ocp.ops_pod_install import (
        _cluster_key,
        has_deferred_workers_joined_marker,
    )

    for cluster in clusters:
        key = _cluster_key(cluster)
        log_text = per_cluster_logs.get(key, "")
        if has_deferred_workers_joined_marker(log_text, key):
            _persist_deferred_workers_joined(project_id, cluster)


def _extract_dns_domain(nodes):
    """Extract DNS domain from network node records, defaulting to ocp.ocp.local."""
    for n in nodes:
        if n.get("type") != "networkNode":
            continue
        for rec in n.get("data", {}).get("dnsRecords", []):
            name = rec.get("name", "")
            if name.startswith("api."):
                return name[4:]
    return "ocp.ocp.local"


def _ocp_extract_topology_info(topology):
    """Extract bastion info, control-plane nodes, and DNS domain from topology."""
    nodes = topology.get("nodes", [])

    bastion = next(
        (
            n
            for n in nodes
            if n.get("type") == "vmNode" and n.get("data", {}).get("label") == "bastion"
        ),
        None,
    )
    bastion_ip = ""
    password = ""
    if bastion:
        for nic in bastion.get("data", {}).get("nics", []):
            if nic.get("ip"):
                bastion_ip = nic["ip"]
                break
        password = bastion.get("data", {}).get("ciCloudUserPassword", "")

    cp_nodes = [
        n
        for n in nodes
        if n.get("type") == "vmNode" and n.get("data", {}).get("os") == "rhcos"
    ]
    cp_names = [n.get("data", {}).get("label", n["id"][:8]) for n in cp_nodes]

    dns_domain = _extract_dns_domain(nodes)

    return bastion, bastion_ip, password, cp_names, dns_domain


def _ocp_wait_for_bastion_ssh(
    host,
    project_id,
    bastion,
    bastion_ip,
    password,
    push_fn,
    deadline,
    *,
    should_abort=None,
):
    """Phase 1: wait for bastion SSH to become available. Returns True if ready.

    Aborts quietly (no "timeout" frame) when ``should_abort`` fires, e.g. the
    project was stopped and its bastion VM powered off mid-wait.
    """
    import time as _t

    if host.host_type != "kubevirt-cluster":
        from app.services.troshkad_client import get_vm_state as _get_vm_st

        bastion_dom = _vm_domain_name(project_id, bastion["id"])
        try:
            vm_info = _get_vm_st(host, bastion_dom, timeout=5)
            if vm_info.get("state") in ("shut_off", "shutoff"):
                push_fn(
                    "waiting",
                    "bastion is powered off — start it to enable OCP monitoring",
                )
                return False
        except Exception:
            pass

    push_fn("ssh", "waiting for bastion")
    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        result = _exec_on_bastion(
            host, project_id, bastion_ip, password, "echo ok", timeout=5
        )
        if result and "ok" in result:
            return True
        push_fn("ssh", "waiting for bastion")
        _t.sleep(5)

    push_fn("timeout", "bastion SSH not available")
    return False


def _ocp_wait_for_direct_oc(host, project_id, push_fn, deadline, *, should_abort=None):
    """Phase 1 (no bastion): wait for direct oc access. Returns True if ready.

    Aborts quietly (no "timeout" frame) when ``should_abort`` fires.
    """
    import time as _t

    push_fn("oc", "waiting for OCP API")
    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        try:
            result = _exec_oc(host, project_id, "get nodes --no-headers", timeout=10)
            if result and "Ready" in result:
                return True
        except Exception:
            pass
        push_fn("oc", "waiting for OCP API")
        _t.sleep(10)

    push_fn("timeout", "OCP API not reachable")
    return False


def _detect_install_phases(full_text, phases_seen):
    """Detect install phases from log text markers and update phases_seen in place."""
    _phase_markers = [
        ("Downloading openshift-install", "downloading"),
        ("Downloaded openshift-install", "downloaded"),
        ("Creating agent ISO", "creating-iso"),
        ("Agent Rest API Initialized", "api-init"),
    ]
    for marker, phase in _phase_markers:
        if marker in full_text:
            phases_seen.add(phase)

    _compound_markers = [
        (["Extracting base ISO", "Base ISO obtained"], "extracting-iso"),
        (["Generated ISO at", "Agent ISO created"], "iso-ready"),
        (["Waiting for cluster install to initialize"], "waiting-init"),
        (["validation:"], "validating"),
        (["Bootstrap Kube API Initialized"], "bootstrap-api"),
        (["Bootstrap is complete", "cluster bootstrap is complete"], "bootstrap"),
        (["Working towards"], "control-plane"),
        (["Cluster is initialized"], "initialized"),
    ]
    for markers, phase in _compound_markers:
        if any(m in full_text for m in markers):
            phases_seen.add(phase)

    if "Booted" in full_text and "from ISO" in full_text:
        phases_seen.add("nodes-booted")
    if "preparing-for-installation" in full_text or "Preparing cluster" in full_text:
        phases_seen.add("validation")
        phases_seen.add("preparing")
    if "Waiting up to" in full_text and "to initialize" in full_text:
        phases_seen.add("bootstrap")


def _ocp_parse_install_phases(
    full_text, phases_seen, cp_names, tracked_ops, op_aliases
):
    """Parse install.log text and return (items, detail, phases_seen, node_status)."""
    import re as _re

    _detect_install_phases(full_text, phases_seen)

    # Parse per-node status from log
    node_status = _ocp_parse_node_status(full_text, cp_names)

    # Build progress items list
    items = _ocp_build_progress_items(
        phases_seen, cp_names, node_status, full_text, tracked_ops, op_aliases, _re
    )

    # Build summary detail line
    detail = _ocp_build_summary_detail(phases_seen, full_text)

    return items, detail, phases_seen, node_status


def _classify_node_msg(msg):
    """Classify a node log message into a status string, or None if unrecognized."""
    if "Writing image to disk: 100%" in msg:
        return "written"
    if "Writing image to disk" in msg:
        pct = (
            msg.split("Writing image to disk:")[-1].strip().rstrip("%")
            if ":" in msg
            else ""
        )
        return f"writing {pct}%"
    if "Rebooting" in msg:
        return "rebooting"
    if "Waiting for bootkube" in msg:
        return "bootkube"
    if "Configuring" in msg:
        return "configuring"
    if "Joined" in msg:
        return "joined"
    if "Done" in msg or "completing installation" in msg:
        return "done"
    return None


def _line_mentions_host(line, cp):
    """Check if a log line references a specific control-plane host."""
    return f"Host {cp}" in line or f"Host: {cp}" in line or f"Node {cp}" in line


def _update_node_status_from_line(line, cp_names, node_status):
    """Check a single log line against all CP names and update node_status."""
    for cp in cp_names:
        if not _line_mentions_host(line, cp):
            continue
        msg = line.split("msg=")[-1] if "msg=" in line else line
        status = _classify_node_msg(msg)
        if status is not None:
            if status.startswith("writing"):
                node_status.setdefault(cp, status)
            else:
                node_status[cp] = status


def _ocp_parse_node_status(full_text, cp_names):
    """Parse per-node status from install.log lines."""
    node_status = {}
    for line in full_text.split("\n"):
        _update_node_status_from_line(line, cp_names, node_status)
    return node_status


def _cluster_init_status(phases_seen):
    """Determine cluster init icon based on phases seen."""
    if "api-init" in phases_seen or "validation" in phases_seen:
        return "✓"
    if "waiting-init" in phases_seen:
        return "⏳"
    return "—"


def _build_node_install_items(node_status, cp_names):
    """Build progress items for the node installation sub-phase."""
    items = []
    all_done = all(s in ("done", "joined") for s in node_status.values())
    items.append(f"Installing nodes: {'✓' if all_done else '⏳'}")
    for cp in cp_names:
        s = node_status.get(cp, "—")
        items.append(f"  {cp}: {s}")
    return items


def _phase_icon(phases_seen, done_phase):
    """Return ✓ if done_phase is in phases_seen, else ⏳."""
    return "✓" if done_phase in phases_seen else "⏳"


def _build_early_phase_items(phases_seen, node_status, cp_names):
    """Build progress items for early phases: download, ISO, boot, validation, nodes."""
    items = []
    if "downloading" in phases_seen:
        items.append(f"Download OCP tools: {_phase_icon(phases_seen, 'downloaded')}")
    if "creating-iso" in phases_seen or "downloaded" in phases_seen:
        items.append(f"Build agent ISO: {_phase_icon(phases_seen, 'iso-ready')}")
    if "iso-ready" in phases_seen:
        items.append(f"Boot nodes from ISO: {_phase_icon(phases_seen, 'nodes-booted')}")
    if "nodes-booted" in phases_seen:
        items.append(f"Cluster init: {_cluster_init_status(phases_seen)}")

    if "validation" in phases_seen:
        items.append("Host validation: ✓")
    elif "validating" in phases_seen or "api-init" in phases_seen:
        items.append("Host validation: ⏳")

    if "preparing" in phases_seen:
        has_installing = bool(node_status)
        items.append(f"Preparing for installation: {'✓' if has_installing else '⏳'}")

    if node_status:
        items.extend(_build_node_install_items(node_status, cp_names))

    return items


def _control_plane_detail(phases_seen, full_text, _re):
    """Determine the control-plane version/status detail string."""
    cp_detail = "⏳"
    for line in reversed(full_text.split("\n")):
        if "Working towards" in line:
            msg = line.split("msg=")[-1] if "msg=" in line else line
            m = _re.search(r"([\d.]+)", msg)
            if m:
                cp_detail = f"OCP {m.group(1)} ⏳"
            break
    if "initialized" in phases_seen:
        cp_detail = cp_detail.replace(" ⏳", " ✓")
    return cp_detail


def _bootstrap_etcd_item(phases_seen, node_status) -> str | None:
    has_bootkube = any(s == "bootkube" for s in node_status.values())
    has_configuring = any(
        s in ("configuring", "joined", "done") for s in node_status.values()
    )
    if not (has_bootkube or has_configuring or "bootstrap-api" in phases_seen):
        return None
    mark = "✓" if has_configuring or "bootstrap" in phases_seen else "⏳"
    return f"etcd: {mark}"


def _bootstrap_phase_item(phases_seen, node_status) -> str | None:
    if "bootstrap" in phases_seen:
        return "Bootstrap: ✓"
    if "bootstrap-api" in phases_seen or any(
        s == "bootkube" for s in node_status.values()
    ):
        return "Bootstrap: ⏳"
    if node_status:
        return "Bootstrap: —"
    return None


def _build_bootstrap_items(phases_seen, node_status, full_text, _re):
    """Build progress items for bootstrap, API, and control-plane phases."""
    items = []
    etcd = _bootstrap_etcd_item(phases_seen, node_status)
    if etcd:
        items.append(etcd)
    boot = _bootstrap_phase_item(phases_seen, node_status)
    if boot:
        items.append(boot)
    if "bootstrap" in phases_seen and "control-plane" not in phases_seen:
        items.append("API: ⏳")
    if "control-plane" in phases_seen:
        items.append("API: ✓")
        items.append(
            f"Cluster init: {_control_plane_detail(phases_seen, full_text, _re)}"
        )
    elif "bootstrap" in phases_seen:
        items.append("Cluster init: —")
    return items


def _match_unavailable_ops(msg, tracked_ops, op_aliases):
    """Match operator names and aliases in an unavailability message."""
    not_available = set()
    for real_name, alias in op_aliases.items():
        if real_name in msg:
            not_available.add(alias)
    for op in tracked_ops:
        if op in msg:
            not_available.add(op)
    return not_available


def _parse_unavailable_operators(full_text, tracked_ops, op_aliases):
    """Parse the latest 'not available' line to find unavailable operators."""
    for line in reversed(full_text.split("\n")):
        if (
            "are not available" in line or "is not available" in line
        ) and "Cluster operator" in line:
            msg = line.split("msg=")[-1] if "msg=" in line else line
            return _match_unavailable_ops(msg, tracked_ops, op_aliases)
    return set()


def _build_operator_items(phases_seen, tracked_ops, not_available):
    """Build progress items for operator status."""
    items = []
    if "initialized" in phases_seen:
        items.append("Cluster operators: ✓")
    elif not_available:
        phases_seen.add("operators")
        avail = len(tracked_ops) - len(not_available)
        items.append(f"Cluster operators: {avail}/{len(tracked_ops)}")
        for op in tracked_ops:
            items.append(f"  {op}: {'✗' if op in not_available else '✓'}")
    elif "control-plane" in phases_seen:
        items.append("Cluster operators: ⏳")
    return items


def _ocp_build_progress_items(
    phases_seen, cp_names, node_status, full_text, tracked_ops, op_aliases, _re
):
    """Build the progress items list from detected phases and node status."""
    items = _build_early_phase_items(phases_seen, node_status, cp_names)
    items.extend(_build_bootstrap_items(phases_seen, node_status, full_text, _re))
    not_available = _parse_unavailable_operators(full_text, tracked_ops, op_aliases)
    items.extend(_build_operator_items(phases_seen, tracked_ops, not_available))
    return items


def _phase_detail_label(phases_seen):
    """Return a human-readable label for the current install phase."""
    _phase_labels = [
        (("downloading",), ("downloaded",), "downloading OCP tools"),
        (("creating-iso",), ("iso-ready",), "building agent ISO"),
        (("iso-ready",), ("nodes-booted",), "booting nodes from ISO"),
        (("waiting-init",), ("api-init",), "waiting for cluster init"),
        (("api-init",), ("validation",), "validating hosts"),
    ]
    for required, excludes, label in _phase_labels:
        if all(r in phases_seen for r in required) and all(
            e not in phases_seen for e in excludes
        ):
            return label
    return "installing"


def _ocp_build_summary_detail(phases_seen, full_text):
    """Build the summary detail line from detected phases."""
    detail = _phase_detail_label(phases_seen)
    for line in reversed(full_text.split("\n")):
        if "done (" in line:
            msg = line.split("msg=")[-1] if "msg=" in line else line
            detail = msg.strip()
            if len(detail) > 60:
                detail = detail[:57] + "..."
            break
    return detail


def _report_pre_install_status(check, push_fn):
    """Report oc-mirror / registry status while waiting for install.log."""
    parts = check.split("---")
    mirror_running = parts[0].strip() if len(parts) > 0 else ""
    registry_active = parts[1].strip() if len(parts) > 1 else ""
    if "oc-mirror" in mirror_running:
        push_fn("installing", "mirroring OCP images (oc-mirror)")
    elif registry_active == "active":
        push_fn("installing", "setting up disconnected registry")
    else:
        push_fn("installing", "preparing environment")


def _ocp_wait_for_install_log(
    host, project_id, bastion_ip, password, push_fn, *, should_abort=None
):
    """Wait for install.log to appear, reporting oc-mirror / registry activity.

    Returns True once the log exists, False when ``should_abort`` fires. This
    wait can last up to 90 minutes while images mirror, so an abort check here
    is what keeps a stopped project from polling its powered-off bastion.
    """
    import time as _t

    push_fn("installing", "preparing environment")
    pre_install_deadline = _t.time() + 5400
    while _t.time() < pre_install_deadline:
        if should_abort and should_abort():
            return False
        check = _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            "pgrep -af oc-mirror 2>/dev/null; echo '---';"
            " systemctl is-active podman-registry 2>/dev/null; echo '---';"
            " ls /home/*/install.log 2>/dev/null",
            timeout=10,
        )
        if check and "/home/" in check.split("---")[-1]:
            return True
        if check:
            _report_pre_install_status(check, push_fn)
        _t.sleep(15)
    return False


def _check_install_terminal_state(full_text, push_fn, project_id, start, _t):
    """Check for install completion or failure. Returns (result, elapsed) or None."""
    _failure_markers = [
        "Bootstrap failed to complete",
        "failed to complete",
        "context deadline exceeded",
    ]
    if any(m in full_text for m in _failure_markers):
        from app.services.ocp.ops_pod_install import install_failure_detail

        push_fn("error", install_failure_detail(full_text))
        _ocp_update_status(project_id, "error")
        logger.warning("OCP install failed for %s", project_id[:8])
        return "error", None

    _success_markers = [
        "Install complete!",
        "Install completed",
        "All cluster operators have completed",
    ]
    if any(m in full_text for m in _success_markers):
        items = [
            "Validation: ✓",
            "Bootstrap: ✓",
            "Control plane: ✓",
            "Cluster operators: ✓",
        ]
        push_fn("ready", "install complete", items=items)
        elapsed_secs = int(_t.time() - start)
        push_fn("ready", "cluster ready")
        _ocp_update_status(project_id, "ready", elapsed_secs)
        logger.info("OCP health monitor (install) complete for %s", project_id[:8])
        return "complete", elapsed_secs

    return None


def _ocp_monitor_fresh_install(
    host,
    project_id,
    bastion_ip,
    password,
    cp_names,
    push_fn,
    start,
    *,
    should_abort=None,
):
    """Monitor fresh OCP install via install.log.

    Returns ('complete', elapsed), ('error', None), ('stopped', None), or
    ('timeout', None). 'stopped' means the project left ``active`` mid-install:
    nothing is written so the next start re-attaches and re-reads the log.
    """
    import time as _t

    log_ready = _ocp_wait_for_install_log(
        host, project_id, bastion_ip, password, push_fn, should_abort=should_abort
    )
    if not log_ready and should_abort and should_abort():
        return "stopped", None

    # Monitor install.log progress with structured phases
    push_fn("installing", "waiting for OpenShift install")
    install_deadline = _t.time() + 7200
    tracked_ops = [
        "authentication",
        "console",
        "image-registry",
        "ingress",
        "monitoring",
        "openshift-apiserver",
        "openshift-samples",
        "olm-packageserver",
    ]
    op_aliases = {"operator-lifecycle-manager-packageserver": "olm-packageserver"}
    phases_seen = set()

    while _t.time() < install_deadline:
        if should_abort and should_abort():
            return "stopped", None
        result = _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            "cat /home/cloud-user/install.log 2>/dev/null"
            " || echo 'waiting for install to start'",
            timeout=15,
        )
        if not result:
            _t.sleep(15)
            continue

        full_text = result

        terminal = _check_install_terminal_state(
            full_text, push_fn, project_id, start, _t
        )
        if terminal is not None:
            return terminal

        items, detail, phases_seen, _node_status = _ocp_parse_install_phases(
            full_text, phases_seen, cp_names, tracked_ops, op_aliases
        )
        push_fn("installing", detail, items=items)
        _t.sleep(15)

    if should_abort and should_abort():
        return "stopped", None
    push_fn("timeout", "install timed out")
    _ocp_update_status(project_id, "error")
    logger.warning("OCP install timed out for %s", project_id[:8])
    return "timeout", None


def _ocp_wait_for_nodes_ready(
    host,
    project_id,
    bastion_ip,
    password,
    cp_names,
    push_fn,
    deadline,
    *,
    should_abort=None,
):
    """Phase 3: wait for nodes Ready, approve CSRs. Returns True if all ready.

    Returns False on deadline or when ``should_abort`` fires.
    """
    import time as _t

    logger.info("OCP monitor %s: waiting for nodes Ready", project_id[:8])
    push_fn("nodes", "waiting for nodes to be Ready")
    api_seen = False
    last_csr_check = 0.0

    def _do_approve():
        return _approve_pending_csrs(host, project_id, bastion_ip, password)

    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        result = _exec_on_bastion(
            host, project_id, bastion_ip, password, _CMD_GET_NODES, timeout=10
        )
        if not _is_api_error(result):
            api_seen = True
            items, ready_count, _total = _parse_node_readiness(result)
            if items:
                push_fn("nodes", f"{ready_count}/{len(cp_names)} ready", items)
                if ready_count >= len(cp_names):
                    return True
        else:
            push_fn("nodes", _MSG_WAITING_API)

        if api_seen:
            last_csr_check = _approve_csrs_if_due(_do_approve, push_fn, last_csr_check)
        _t.sleep(5)

    return False


def _ocp_wait_for_operators(
    host, project_id, bastion_ip, password, push_fn, deadline, *, should_abort=None
):
    """Phase 4: wait for cluster operators. Returns True if all available.

    Returns False on deadline or when ``should_abort`` fires.
    """
    import time as _t

    logger.info("OCP monitor %s: waiting for operators", project_id[:8])
    push_fn("operators", "waiting for cluster operators")
    last_csr_check_ops = 0.0

    def _do_approve():
        return _approve_pending_csrs(host, project_id, bastion_ip, password)

    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        last_csr_check_ops = _approve_csrs_if_due(
            _do_approve, push_fn, last_csr_check_ops
        )
        result = _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            "oc get co --no-headers 2>/dev/null",
            timeout=15,
        )
        if not _is_api_error(result):
            items, available_count, total = _parse_operator_status(result)
            if total > 0:
                push_fn(
                    "operators",
                    f"{available_count}/{total} operators available",
                    items,
                )
                if available_count >= total:
                    return True
        else:
            push_fn("operators", _MSG_WAITING_API)
        _t.sleep(10)

    return False


def _ocp_check_console_route(host, project_id, bastion_ip, password, push_fn):
    """Check if console and OAuth routes are responding. Returns True if both ready."""
    import time as _t

    push_fn("console", "console operator available, verifying route...")
    console_url_result = _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        "curl -skm 10 -o /dev/null -w '%{http_code}' "
        "https://console-openshift-console.apps."
        "$(oc whoami --show-server 2>/dev/null | sed 's|https://api\\.||;s|:6443||') "
        "2>/dev/null || echo 000",
        timeout=20,
    )
    http_code = (console_url_result or "000").strip()
    if not (
        http_code.startswith("2") or http_code.startswith("3") or http_code == "403"
    ):
        push_fn(
            "console",
            "waiting for console route" + _http_suffix(http_code),
        )
        _t.sleep(10)
        return False

    # Console responds — now verify OAuth route
    oauth_result = _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        "curl -skm 10 -o /dev/null -w '%{http_code}' "
        "https://oauth-openshift.apps."
        "$(oc whoami --show-server 2>/dev/null | sed 's|https://api\\.||;s|:6443||') "
        "2>/dev/null || echo 000",
        timeout=20,
    )
    oauth_code = (oauth_result or "000").strip()
    if not (
        oauth_code.startswith("2") or oauth_code.startswith("3") or oauth_code == "403"
    ):
        push_fn(
            "console",
            "waiting for OAuth route" + _http_suffix(oauth_code),
        )
        _t.sleep(10)
        return False

    push_fn("console", "console and OAuth ready")
    return True


def _ocp_wait_for_console_route(
    host,
    project_id,
    bastion_ip,
    password,
    push_fn,
    deadline,
    topology,
    *,
    should_abort=None,
):
    """Phase 5: wait for console route. Returns True if console ready.

    Returns False on deadline or when ``should_abort`` fires.
    """
    import time as _t

    logger.info("OCP monitor %s: waiting for console", project_id[:8])
    push_fn("console", _MSG_WAITING_CONSOLE)

    # Restart ingress router to pick up fresh certs after pattern deploy
    if _is_pattern_deploy(topology):
        push_fn("console", "restarting ingress router")
        _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            "oc rollout restart deployment/router-default"
            " -n openshift-ingress 2>/dev/null || true",
            timeout=15,
        )
        _t.sleep(10)

    last_csr_check_console = 0.0

    def _do_approve():
        return _approve_pending_csrs(host, project_id, bastion_ip, password)

    while _t.time() < deadline:
        if should_abort and should_abort():
            return False
        last_csr_check_console = _approve_csrs_if_due(
            _do_approve, push_fn, last_csr_check_console
        )
        result = _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            "oc get co console --no-headers 2>/dev/null",
            timeout=15,
        )
        if result and "error" not in result.lower():
            parts = result.strip().split()
            co_available = parts[2] == "True" if len(parts) >= 4 else False
            if co_available:
                if _ocp_check_console_route(
                    host, project_id, bastion_ip, password, push_fn
                ):
                    return True
                continue
            push_fn("console", "waiting for console operator")
        push_fn("console", _MSG_WAITING_CONSOLE)
        _t.sleep(5)

    return False


def _topology_pattern_used_recert(topology):
    """Return True if any storageNode pattern has recert enabled."""
    for node in topology.get("nodes", []):
        if node.get("type") != "storageNode":
            continue
        pid = node.get("data", {}).get("patternId")
        if not pid:
            continue
        try:
            from app.core.database import SessionLocal as _SL

            _db = _SL()
            pat = _db.query(Pattern).filter_by(id=pid).first()
            used_recert = bool(pat and pat.recert)
            _db.close()
            return used_recert
        except Exception:
            return False
    return False


def _topology_rhcos_vm_count(topology):
    return sum(
        1
        for n in topology.get("nodes", [])
        if n.get("type") == "vmNode" and n.get("data", {}).get("os") == "rhcos"
    )


def _ocp_post_pattern_cert_refresh(
    host, project_id, bastion_ip, password, topology, push_fn
):
    """Post-pattern deploy: refresh bastion certs if recert was used."""
    used_recert = _topology_pattern_used_recert(topology)
    rhcos_count = _topology_rhcos_vm_count(topology)
    if not bastion_ip or not (used_recert or rhcos_count == 1):
        return

    push_fn("certs", "refreshing bastion certificates")
    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        "export KUBECONFIG=/home/cloud-user/ocp-install/auth/kubeconfig; "
        "oc get secret -n openshift-ingress router-certs-default "
        "-o jsonpath='{.data.tls\\.crt}' 2>/dev/null | base64 -d "
        "| sudo tee /etc/pki/ca-trust/source/anchors/ocp-ingress.pem >/dev/null "
        "&& sudo update-ca-trust",
        timeout=15,
    )

    push_fn("certs", "verifying bastion setup")

    kubeadmin_pw = _extract_ocp_kubeadmin_password(topology.get("nodes", []))
    if kubeadmin_pw:
        push_fn("certs", "syncing kubeadmin password to bastion")
        _write_bastion_kubeadmin_password(
            host, project_id, bastion_ip, password, kubeadmin_pw
        )

    _deploy_bastion_autologin_script(host, project_id, bastion_ip, password)
    _ensure_bastion_geckodriver(host, project_id, bastion_ip, password)
    _ensure_bastion_selenium(host, project_id, bastion_ip, password)

    def _bastion_oc(cmd, timeout=15):
        return _exec_on_bastion(
            host,
            project_id,
            bastion_ip,
            password,
            f"export KUBECONFIG=/home/cloud-user/ocp-install/auth/kubeconfig; {cmd}",
            timeout=timeout,
        )

    _verify_bastion_browser(_bastion_oc, push_fn, project_id)


def _ocp_push_status(project_id, phase, detail, items=None, vm_id=None, vm_name=None):
    """Push OCP health status via WebSocket and persist to DB."""
    msg = {"type": "ocp-health", "phase": phase, "detail": detail}
    if items:
        msg["items"] = items
    if vm_id:
        msg["vm_id"] = vm_id
    if vm_name:
        msg["vm_name"] = vm_name
    try:
        from app.core.database import SessionLocal as _PushSL
        from app.models.project import Project as _PushProj

        _ss = _PushSL()
        _pp = _ss.get(_PushProj, project_id)
        if _pp:
            previous = _pp.ocp_status_detail
            if (
                phase not in ("ready", "warning")
                and isinstance(previous, str)
                and previous.startswith("OpenShift Install Failed:")
                and not detail.startswith("OpenShift Install Failed:")
            ):
                detail = previous
                msg["detail"] = previous
            _pp.ocp_status_detail = detail
            _ss.commit()
        _ss.close()
    except Exception:
        logger.exception("Failed to save ocp_status_detail for %s", project_id[:8])
    notify_project(project_id, msg)


def _ping_one_cp_node(host, project_id, bastion_ip, password, name, idx) -> str:
    """Return '{name}: reachable|waiting' for one control-plane ping."""
    ip_suffix = 10 + idx
    result = _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        f"ping -c1 -W2 10.0.0.{ip_suffix} >/dev/null 2>&1 && echo up || echo down",
        timeout=10,
    )
    if result and "up" in result:
        return f"{name}: reachable"
    return f"{name}: waiting"


def _maybe_approve_csrs_during_ping(
    host, project_id, bastion_ip, password, push_fn, last_csr_check_ping
) -> float:
    """Approve pending CSRs at most every 15s. Returns updated last-check time."""
    import time as _t

    now = _t.time()
    if now - last_csr_check_ping < 15:
        return last_csr_check_ping
    approved = _approve_pending_csrs(host, project_id, bastion_ip, password)
    if approved:
        push_fn("certs", f"approved {approved} certificate(s)")
    return now


def _ocp_ping_cp_nodes(
    host,
    project_id,
    bastion_ip,
    password,
    cp_names,
    push_fn,
    deadline,
    *,
    should_abort=None,
):
    """Phase 2: ping control-plane nodes and approve CSRs while waiting.

    Returns early when ``should_abort`` fires (project stopped).
    """
    import time as _t

    push_fn("nodes", "pinging control plane nodes")
    last_csr_check_ping = 0.0
    while _t.time() < deadline:
        if should_abort and should_abort():
            return
        last_csr_check_ping = _maybe_approve_csrs_during_ping(
            host, project_id, bastion_ip, password, push_fn, last_csr_check_ping
        )
        items = [
            _ping_one_cp_node(host, project_id, bastion_ip, password, name, idx)
            for idx, name in enumerate(cp_names)
        ]
        reachable = sum(1 for i in items if "reachable" in i)
        push_fn("nodes", f"{reachable}/{len(cp_names)} nodes reachable", items)
        if reachable == len(cp_names):
            break
        _t.sleep(5)


def _ocp_final_csr_sweep(
    host, project_id, bastion_ip, password, topology, push_fn, *, should_abort=None
):
    """Run final CSR approval sweep and post-pattern cert refresh.

    Stops early (including skipping the cert refresh) if the project leaves
    ``active``.
    """
    import time as _t

    for _ in range(6):
        if should_abort and should_abort():
            return
        approved = _approve_pending_csrs(host, project_id, bastion_ip, password)
        if not approved:
            break
        push_fn("certs", f"approved {approved} certificate(s)")
        _t.sleep(10)

    if should_abort and should_abort():
        return
    if _is_pattern_deploy(topology):
        _ocp_post_pattern_cert_refresh(
            host, project_id, bastion_ip, password, topology, push_fn
        )


def _ocp_report_final_status(
    project_id,
    nodes_ready,
    operators_ready,
    console_ready,
    elapsed_str,
    elapsed_secs,
    push_fn,
):
    """Determine and report final OCP health status."""
    not_ready = [
        label
        for label, ready in [
            ("nodes", nodes_ready),
            ("operators", operators_ready),
            ("console", console_ready),
        ]
        if not ready
    ]
    if not_ready:
        detail = f"timed out waiting for: {', '.join(not_ready)}"
        push_fn("warning", detail)
        logger.warning(
            "OCP health monitor %s: %s (%s)", project_id[:8], detail, elapsed_str
        )
        _ocp_update_status(project_id, "warning", elapsed_secs)
    else:
        push_fn("ready", "cluster ready")
        logger.info(
            "OCP health monitor complete for %s (%s)", project_id[:8], elapsed_str
        )
        _ocp_update_status(project_id, "ready", elapsed_secs)


def _ocp_health_inner(project_id, host_id, topology, deploy_start, _mon_db):
    import time as _t

    from app.models.host import Host as _Host2

    host = _mon_db.query(_Host2).filter_by(id=host_id).first()
    if not host:
        return

    start = deploy_start or _t.time()

    def _elapsed():
        s = int(_t.time() - start)
        return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"

    def _push(phase, detail, items=None):
        _ocp_push_status(project_id, phase, f"{detail} ({_elapsed()})", items)

    def _aborted() -> bool:
        return _monitor_owner_off(project_id)

    def _stand_down():
        logger.info(
            "OCP monitor %s: project left active — standing down", project_id[:8]
        )

    # Extract topology info
    bastion, bastion_ip, password, cp_names, dns_domain = _ocp_extract_topology_info(
        topology
    )

    deadline = _t.time() + 1800
    logger.info(
        "OCP health monitor started for %s (bastion=%s, domain=%s)",
        project_id[:8],
        bastion_ip,
        dns_domain,
    )

    # Phase 1: Wait for OCP access (bastion SSH or direct oc)
    if bastion:
        if not _ocp_wait_for_bastion_ssh(
            host,
            project_id,
            bastion,
            bastion_ip,
            password,
            _push,
            deadline,
            should_abort=_aborted,
        ):
            return
        logger.info(
            "OCP monitor %s: bastion SSH ready (%s)", project_id[:8], _elapsed()
        )
    elif not _ocp_wait_for_direct_oc(
        host, project_id, _push, deadline, should_abort=_aborted
    ):
        return

    # Fresh install path (non-pattern with bastion) — monitor and return
    is_pattern = _is_pattern_deploy(topology)
    if not is_pattern and bastion:
        _ocp_monitor_fresh_install(
            host,
            project_id,
            bastion_ip,
            password,
            cp_names,
            _push,
            start,
            should_abort=_aborted,
        )
        return

    # Phase 2: Ping CP nodes (pattern deploy path)
    if bastion:
        _ocp_ping_cp_nodes(
            host,
            project_id,
            bastion_ip,
            password,
            cp_names,
            _push,
            deadline,
            should_abort=_aborted,
        )
    if _aborted():
        return _stand_down()

    logger.info("OCP monitor %s: nodes reachable (%s)", project_id[:8], _elapsed())

    # Force kube-apiserver rollout to pick up current kubelet serving CA
    _push("certs", "refreshing API server certificates")
    _exec_on_bastion(
        host,
        project_id,
        bastion_ip,
        password,
        'oc patch kubeapiserver cluster --type=merge -p \'{"spec":{"forceRedeploymentReason":"troshka-cert-refresh-\'$(date +%s)\'"}}\' 2>/dev/null',
        timeout=10,
    )
    logger.info("Triggered kube-apiserver rollout for %s", project_id[:8])

    # Phase 3-5: nodes Ready, operators, console
    nodes_ready = _ocp_wait_for_nodes_ready(
        host,
        project_id,
        bastion_ip,
        password,
        cp_names,
        _push,
        deadline,
        should_abort=_aborted,
    )
    operators_ready = False
    console_ready = False
    if not _aborted():
        operators_ready = _ocp_wait_for_operators(
            host,
            project_id,
            bastion_ip,
            password,
            _push,
            deadline,
            should_abort=_aborted,
        )
    if not _aborted():
        console_ready = _ocp_wait_for_console_route(
            host,
            project_id,
            bastion_ip,
            password,
            _push,
            deadline,
            topology,
            should_abort=_aborted,
        )
    if _aborted():
        return _stand_down()

    # Final CSR sweep + post-pattern cert refresh
    _ocp_final_csr_sweep(
        host, project_id, bastion_ip, password, topology, _push, should_abort=_aborted
    )
    if _aborted():
        return _stand_down()

    # Final status
    elapsed_secs = int(_t.time() - start)
    _ocp_report_final_status(
        project_id,
        nodes_ready,
        operators_ready,
        console_ready,
        _elapsed(),
        elapsed_secs,
        _push,
    )


def _stop_kubevirt_vms(s, host, project_id, vms, force: bool = False):
    """Stop KubeVirt VMs via K8s API (graceful Halted, or immediate power-off)."""
    from app.models.provider import Provider
    from app.services.providers.kubevirt import (
        _get_k8s_clients,
        _project_ns,
        force_stop_kubevirt_vm,
        patch_kubevirt_run_strategy,
    )

    provider = s.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return
    custom_api, core_api, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    for vm in vms:
        kv_name = f"troshka-vm-{vm['node_id'][:8]}"
        try:
            if force:
                force_stop_kubevirt_vm(custom_api, core_api, namespace, kv_name)
            else:
                patch_kubevirt_run_strategy(custom_api, namespace, kv_name, "Halted")
        except Exception as e:
            logger.warning(
                "Stop %s: failed to stop KubeVirt VM %s: %s",
                project_id[:8],
                kv_name,
                e,
            )


def _stop_troshkad_vms(host, project_id, vms):
    """Stop VMs via troshkad."""
    for vm in vms:
        vm_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            job_id = start_job(host, "/vms/stop", {"domain_name": vm_name})
            wait_for_job(host, job_id, timeout=90)
        except TroshkadError as e:
            logger.warning(
                "Stop %s: failed to stop %s: %s",
                project_id[:8],
                vm_name,
                e,
            )


def _wait_troshkad_vm_off(host, domain_name: str, timeout: int = 90) -> None:
    """Poll until virsh reports the domain is shut off (or gone)."""
    import time

    deadline = time.time() + timeout
    last_state = "unknown"
    while time.time() < deadline:
        last_state = get_vm_state(host, domain_name).get("state", "unknown")
        if last_state in ("shut_off", "not_found"):
            return
        time.sleep(2)
    logger.warning(
        "Force-off wait: %s still %s after %ss",
        domain_name,
        last_state,
        timeout,
    )


def _force_off_troshkad_vms(host, project_id, vms):
    """Force-power-off VMs and wait for disk locks to drop before wipe."""
    for vm in vms:
        vm_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            job_id = start_job(host, "/vms/force-off", {"domain_name": vm_name})
            wait_for_job(host, job_id, timeout=60)
            _wait_troshkad_vm_off(host, vm_name)
        except TroshkadError as e:
            logger.warning(
                "Force-off %s: failed for %s: %s",
                project_id[:8],
                vm_name,
                e,
            )


def _start_troshkad_vms(host, project_id, vms):
    """Start VMs via troshkad (post-boot restart must re-power before ISO boot)."""
    for vm in vms:
        vm_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            job_id = start_job(host, _VMS_START_PATH, {"domain_name": vm_name})
            wait_for_job(host, job_id, timeout=120)
        except TroshkadError as e:
            logger.warning(
                "Start %s: failed to start %s: %s",
                project_id[:8],
                vm_name,
                e,
            )


def _set_project_error(s, project_id, error_msg, project=None):
    """Set project to error state and notify.

    If *project* is passed, uses it directly; otherwise queries the session.
    """
    if project is None:
        from app.models.project import Project

        project = s.query(Project).filter_by(id=project_id).first()
    if project:
        project.state = "error"
        project.deploy_error = error_msg
        s.commit()
        notify_project(
            project_id,
            {"type": "project-state", "state": "error", "deploy_error": error_msg},
        )


def _apply_off_action_troshkad(host, project_id, vms, off_action):
    """Dispatch the project's off_action for troshkad-managed VMs.

    ``stop`` keeps the existing graceful-stop behavior; ``pause``/``hibernate``
    delegate to the shared ``vm_power`` helpers used by the per-VM routes.
    Callers are expected to have already restricted ``vms`` to currently
    running ones for the pause/hibernate branches. Returns the node_ids that
    were actually paused/hibernated (empty for ``stop``, which notifies via
    its own path).
    """
    from app.services.vm_power import hibernate_vm_on_host, pause_vm_on_host

    succeeded = []
    if off_action == "pause":
        for vm in vms:
            try:
                pause_vm_on_host(host, project_id, vm["node_id"])
                succeeded.append(vm["node_id"])
            except Exception as e:
                logger.warning(
                    "Pause %s: failed for %s: %s", project_id[:8], vm["node_id"], e
                )
    elif off_action == "hibernate":
        for vm in vms:
            try:
                hibernate_vm_on_host(host, project_id, vm["node_id"])
                succeeded.append(vm["node_id"])
            except Exception as e:
                logger.warning(
                    "Hibernate %s: failed for %s: %s", project_id[:8], vm["node_id"], e
                )
    else:
        _stop_troshkad_vms(host, project_id, vms)
    return succeeded


def _apply_off_action_kubevirt(s, host, project_id, vms, off_action):
    """Dispatch the project's off_action for KubeVirt VMs.

    Hibernate has no KubeVirt equivalent — callers must check
    ``supports_hibernate`` before reaching here, so ``stop`` is the only
    non-pause branch handled. Callers are expected to have already
    restricted ``vms`` to currently running ones for the pause branch.
    Returns the node_ids that were actually paused.
    """
    from app.services.vm_power import pause_vm_on_host

    succeeded = []
    if off_action == "pause":
        for vm in vms:
            try:
                pause_vm_on_host(host, project_id, vm["node_id"])
                succeeded.append(vm["node_id"])
            except Exception as e:
                logger.warning(
                    "Pause %s: failed for KubeVirt VM %s: %s",
                    project_id[:8],
                    vm["node_id"],
                    e,
                )
    else:
        _stop_kubevirt_vms(s, host, project_id, vms)
    return succeeded


def _mark_project_stopped(project):
    """Shared stopped-state transition; caller owns evidence and transaction."""
    # BMC, networks, and EIPs stay intact on stop — only torn down on delete
    project.state = "stopped"
    project.deploy_error = None

    # Clear auto-stop timer (consumed; will restart on next start)
    project.auto_stop_started_at = None
    project.auto_stop_expires_at = None
    project.auto_stop_warned = False


def _finalize_project_stopped(s, project, project_id):
    """Set project to stopped and notify — shared by stop and hibernate."""
    _mark_project_stopped(project)
    s.commit()
    from app.services.metering_service import touch_metering

    touch_metering(s, project)
    notify_project(project_id, _stopped_project_message(project))


def _stopped_project_message(project):
    return {
        "type": "project-state",
        "state": "stopped",
        "deploy_error": None,
        "auto_stopped": project.auto_stopped,
        "auto_stop_expires_at": None,
        "lifetime_expires_at": (
            project.lifetime_expires_at.isoformat()
            if project.lifetime_expires_at
            else None
        ),
    }


def _finalize_project_paused(s, project, project_id, vms):
    """Pause keeps the project ``active`` — revert the transient ``stopping``
    state the sync route set and notify the per-VM ``paused`` state."""
    project.state = "active"
    project.deploy_error = None
    s.commit()
    from app.services.metering_service import touch_metering

    touch_metering(s, project)
    notify_project(
        project_id,
        {"type": "project-state", "state": "active", "deploy_error": None},
    )
    notify_project(
        project_id,
        {
            "type": "vm-state",
            "states": {vm["node_id"]: "paused" for vm in vms},
            "progress": {},
        },
    )


def _project_stop_topology(project, force_stop):
    if force_stop:
        return quota_operations.retained_topology(project)
    return project.topology or {}


def stop_project_async(project_id: str, *, force_stop: bool = False):
    """Apply off_action, or actual compute shutdown for durable quota enforcement."""
    from app.core.database import SessionLocal
    from app.models.host import Host
    from app.models.project import Project
    from app.services.vm_power import supports_hibernate

    s = SessionLocal()
    try:
        project = s.query(Project).filter_by(id=project_id).first()
        if not project:
            return

        host = s.query(Host).filter_by(id=project.host_id).first()
        if not host:
            _set_project_error(
                s,
                project_id,
                "Host is disconnected or unavailable — cannot stop VMs",
                project=project,
            )
            return

        off_action = "stop" if force_stop else (project.off_action or "stop")
        from app.services.quota_enforcement import reconcile_action, request_native_stop

        action_id = request_native_stop(s, project, off_action)
        if action_id:
            s.commit()
            reconcile_action(s, action_id, quota_operations.now())
            return
        if off_action == "hibernate" and not supports_hibernate(host):
            # Fail fast rather than leave the project stuck in "stopping".
            _set_project_error(
                s,
                project_id,
                "Hibernate is not supported on this host type",
                project=project,
            )
            return

        topology = _project_stop_topology(project, force_stop)
        vms = _extract_vms(topology)

        # Pause/hibernate only make sense for VMs that are actually running —
        # skip ones already off instead of issuing a virsh call that will
        # fail and then broadcasting a stale "paused" state for them.
        if off_action in ("pause", "hibernate"):
            vms = _filter_running_vms(project_id, vms)

        if host.host_type == "kubevirt-cluster":
            succeeded_ids = _apply_off_action_kubevirt(
                s, host, project_id, vms, off_action
            )
        elif not host.ip_address:
            _set_project_error(
                s,
                project_id,
                "Host is disconnected or unavailable — cannot stop VMs",
                project=project,
            )
            return
        else:
            succeeded_ids = _apply_off_action_troshkad(
                host, project_id, vms, off_action
            )

        if off_action == "pause":
            paused_vms = [v for v in vms if v["node_id"] in succeeded_ids]
            _finalize_project_paused(s, project, project_id, paused_vms)
            logger.info("Pause %s: complete", project_id[:8])
            return

        _finalize_project_stopped(s, project, project_id)
        logger.info("Stop %s: complete", project_id[:8])

    except Exception:
        logger.exception("Stop %s failed", project_id[:8])
        try:
            _set_project_error(
                s,
                project_id,
                "Stop failed unexpectedly. Check server logs.",
            )
        except Exception:
            pass
    finally:
        s.close()


def _cached_vm_states(project_id: str) -> dict:
    """Thin wrapper so callers get a plain ``{vm_id: state}`` dict."""
    from app.services.ws_pubsub import get_cached_vm_states

    cached = get_cached_vm_states(project_id) or {}
    return cached.get("states", {})


def _filter_running_vms(project_id: str, vms: list[dict]) -> list[dict]:
    """Restrict to VMs the WS poller currently reports as ``running``.

    Used by the pause/hibernate off_action branches so an already-off VM
    is neither sent a virsh pause/managedsave call nor included in the
    "paused" broadcast afterward.
    """
    states = _cached_vm_states(project_id)
    return [v for v in vms if states.get(v["node_id"]) == "running"]


def _start_kubevirt_vms(s, host, project_id, vms):
    """Start KubeVirt VMs via runStrategy (not deprecated spec.running).

    A VM cached as ``paused`` is resumed via the pause/unpause subresource
    instead — KubeVirt's run-strategy patch only toggles Halted/Always and
    isn't the right verb to wake a suspended (not stopped) VMI.
    """
    from app.models.provider import Provider
    from app.services.providers.kubevirt import (
        _get_k8s_clients,
        _project_ns,
        patch_kubevirt_run_strategy,
    )
    from app.services.vm_power import unpause_vm_on_host

    provider = s.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return
    custom_api, _, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    states = _cached_vm_states(project_id)
    for vm in vms:
        kv_name = f"troshka-vm-{vm['node_id'][:8]}"
        try:
            if states.get(vm["node_id"]) == "paused":
                unpause_vm_on_host(host, project_id, vm["node_id"])
            else:
                patch_kubevirt_run_strategy(custom_api, namespace, kv_name, "Always")
        except Exception as e:
            logger.warning(
                "Start %s: failed to start KubeVirt VM %s: %s",
                project_id[:8],
                kv_name,
                e,
            )


def _reassociate_eips_on_start(s, project_id, topology, host):
    """Re-associate EIPs and sync security group rules on project start.

    Returns the (possibly updated) topology dict.
    """
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import associate_eip

    project_eips = (
        s.query(ElasticIp).filter_by(project_id=project_id, state="allocated").all()
    )
    for eip in project_eips:
        try:
            associate_eip(s, eip, host)
            for ext_ip in (topology or {}).get("externalIps", []):
                if ext_ip.get("id") == eip.canvas_eip_id:
                    ext_ip["_private_ip"] = eip.private_ip
                    ext_ip["ip"] = eip.public_ip
        except Exception:
            logger.warning("Failed to re-associate EIP %s on start", eip.public_ip)

    if not project_eips:
        return topology

    import json

    from sqlalchemy import text

    from app.models.project import Project

    s.execute(
        text("UPDATE projects SET topology = :topo WHERE id = :pid"),
        {"topo": json.dumps(topology), "pid": project_id},
    )
    s.commit()
    project = s.query(Project).filter_by(id=project_id).first()
    s.refresh(project)
    topology = project.topology or {}

    _sync_sg_rules_for_start(s, project, host, topology, project_id)
    return topology


def _sync_sg_rules_for_start(s, project, host, topology, project_id):
    """Sync security group rules for port forwards after EIP re-association."""
    from app.models.provider import Provider
    from app.services.eip_service import sync_security_group_rules

    provider = (
        s.query(Provider).filter_by(id=project.provider_id).first()
        if project.provider_id
        else None
    )
    if not provider and host.provider_id:
        provider = s.query(Provider).filter_by(id=host.provider_id).first()
    if not provider:
        return
    gw_node = next(
        (
            n
            for n in (topology or {}).get("nodes", [])
            if n.get("type") == "networkNode"
            and n.get("data", {}).get("subtype") == "gateway"
            and n.get("data", {}).get("gatewayMode") == "nat-portforward"
        ),
        None,
    )
    if not gw_node:
        return
    desired_sg = [
        {
            "project_id": project_id,
            "ext_port": int(pf["extPort"]),
            "protocol": "tcp",
        }
        for pf in gw_node.get("data", {}).get("portForwards", [])
        if pf.get("extPort")
    ]
    sync_security_group_rules(s, provider, desired_sg)


def _finalize_project_active(s, project, project_id, topology):
    """Set project to active state, reset timers, and notify."""
    project.state = "active"
    project.deploy_error = None
    project.auto_stopped = False

    if project.auto_stop_minutes:
        now = datetime.datetime.now(datetime.UTC)
        project.auto_stop_started_at = now
        project.auto_stop_expires_at = now + datetime.timedelta(
            minutes=project.auto_stop_minutes
        )
        project.auto_stop_warned = False

    if _has_ocp_monitor(topology) and not _is_manual_install(topology):
        project.ocp_status = "monitoring"
        project.ocp_status_detail = None
        project.ocp_install_elapsed = None
        project.ocp_monitor_started_at = datetime.datetime.now(datetime.UTC)

    s.commit()
    from app.services.metering_service import touch_metering

    touch_metering(s, project)
    notify_project(
        project_id,
        {
            "type": "project-state",
            "state": "active",
            "deploy_error": None,
            "auto_stop_expires_at": (
                project.auto_stop_expires_at.isoformat()
                if project.auto_stop_expires_at
                else None
            ),
            "lifetime_expires_at": (
                project.lifetime_expires_at.isoformat()
                if project.lifetime_expires_at
                else None
            ),
        },
    )


def _resume_paused_vms(host, project_id, vms):
    """Unpause VMs that were paused instead of cold-starting them.

    Returns a list of ``(vm_name, error)`` for any that failed to resume.
    """
    from app.services.vm_power import unpause_vm_on_host

    failed = []
    for vm in vms:
        try:
            unpause_vm_on_host(host, project_id, vm["node_id"])
        except Exception as e:
            failed.append((_vm_domain_name(project_id, vm["node_id"]), str(e)))
    return failed


def _start_vms_respecting_pause(host, project_id, topology):
    """Start a stopped project's VMs, resuming any still-paused instead of a
    cold start.

    Hibernated/stopped VMs don't need special handling — libvirt's own
    ``virsh start`` restores a managed-save image automatically. Only VMs
    cached as ``paused`` need the dedicated unpause verb.
    """
    vms = _extract_vms(topology)
    states = _cached_vm_states(project_id)
    paused_vms = [v for v in vms if states.get(v["node_id"]) == "paused"]
    other_vms = [v for v in vms if states.get(v["node_id"]) != "paused"]

    failed = _resume_paused_vms(host, project_id, paused_vms)

    if other_vms:
        other_ids = {v["node_id"] for v in other_vms}
        remaining_topology = dict(topology)
        remaining_topology["nodes"] = [
            n
            for n in topology.get("nodes", [])
            if n.get("type") != "vmNode" or n.get("id") in other_ids
        ]
        failed.extend(_start_vms_via_troshkad(host, project_id, remaining_topology))

    return failed


def _start_troshkad_host_project(s, project, host, project_id):
    """Restart a stopped project on a troshkad-managed host.

    Returns True on success, False on error (project state already set).
    """
    topology = project.topology or {}
    vni_map = project.vni_map or {}

    topology = _reassociate_eips_on_start(s, project_id, topology, host)

    if vni_map:
        with _get_network_lock(host.id):
            net_result = _setup_networks_via_troshkad(
                host, topology, vni_map, s, project_id
            )
        if net_result is not True:
            project.state = "error"
            project.deploy_error = f"Network setup failed on restart: {net_result}"
            s.commit()
            return False

    _prepare_topology_library_refs(topology, s, project)
    failed = cache_library_images(topology, host, s)
    if failed:
        error_msg = (
            f"image caching failed: {', '.join(failed)} "
            "— disk/pattern source not reachable"
        )
        logger.error("Start %s: %s", project_id[:8], error_msg)
        _set_project_error(s, project_id, error_msg, project=project)
        return False
    _setup_pxe_via_troshkad(host, topology, vni_map, project_id)

    start_failures = _start_vms_respecting_pause(host, project_id, topology)
    if start_failures:
        failed_names = ", ".join(name for name, _ in start_failures)
        error_msg = f"Failed to start VMs: {failed_names}"
        logger.error("Start %s: %s", project_id[:8], error_msg)
        _set_project_error(s, project_id, error_msg, project=project)
        return False

    bmc_config = _extract_bmc_config(topology, project_id)
    if bmc_config:
        logger.info("Start %s: re-starting BMC endpoints", project_id[:8])
        try:
            _setup_bmc_via_troshkad(host, project_id, bmc_config)
        except Exception:
            logger.warning("Start %s: BMC setup failed (non-fatal)", project_id[:8])

    _finalize_project_active(s, project, project_id, topology)
    logger.info("Start %s: complete", project_id[:8])
    return True


@guarded_job("start")
def start_project_async(project_id: str):
    """Background thread: restart a stopped project."""
    from app.core.database import SessionLocal
    from app.models.host import Host
    from app.models.project import Project

    s = SessionLocal()
    try:
        project = s.query(Project).filter_by(id=project_id).first()
        if not project:
            return

        host = s.query(Host).filter_by(id=project.host_id).first()
        if not host:
            _set_project_error(
                s,
                project_id,
                "Host is disconnected or unavailable — cannot start VMs",
                project=project,
            )
            return

        if host.host_type == "kubevirt-cluster":
            from app.services import quota_accounting

            if quota_accounting.quotas_enabled():
                from app.services.native_managed_power import start_claimed

                start_claimed(s, project)
                return
            topology = project.topology or {}
            vms = _extract_vms(topology)
            _start_kubevirt_vms(s, host, project_id, vms)
            _finalize_project_active(s, project, project_id, topology)
            logger.info("Start %s: kubevirt VMs started", project_id[:8])
            return

        if not host.ip_address:
            _set_project_error(
                s,
                project_id,
                "Host is disconnected or unavailable — cannot start VMs",
                project=project,
            )
            return

        _start_troshkad_host_project(s, project, host, project_id)

    except Exception:
        logger.exception("Start %s failed", project_id[:8])
        try:
            _set_project_error(
                s,
                project_id,
                "Start failed unexpectedly. Check server logs.",
            )
        except Exception:
            pass
    finally:
        s.close()


def _delete_project_record(project_id: str):
    from app.core.database import SessionLocal
    from app.models.project import Project

    s = SessionLocal()
    try:
        project = s.get(Project, project_id)
        if project:
            from app.services import quota_accounting
            from app.services.quota_locks import lock_metering_project

            project, _, _ = lock_metering_project(s, project_id)

            if not quota_accounting.quotas_enabled():
                quota_accounting.accrue(
                    s,
                    project_id,
                    datetime.datetime.now(datetime.UTC),
                    attributed_only=True,
                )
            if quota_accounting.quotas_enabled():
                from app.models.metering import MeteringInterval
                from app.models.quota import QuotaReservation

                if s.query(MeteringInterval).filter_by(
                    project_id=project_id, ended_at=None
                ).first() or any(
                    any(row.observed.values())
                    or row.state in {"pending", "dispatched", "reconciling"}
                    for row in s.query(QuotaReservation).filter_by(
                        project_id=project_id
                    )
                ):
                    raise quota_accounting.AccountingUnavailable(
                        "Retained infrastructure accounting needs confirmed cleanup"
                    )
            s.delete(project)
            s.commit()
            notify_project(project_id, {"type": "project-deleted"})
            logger.info("Destroy %s: DB record deleted", project_id[:8])
    finally:
        s.close()


def _set_destroy_error(project_id: str, error: str):
    from app.core.database import SessionLocal
    from app.models.project import Project

    s = SessionLocal()
    try:
        project = s.get(Project, project_id)
        if project:
            project.state = "error"
            project.deploy_error = f"Delete failed: {error}"
            s.commit()
            notify_project(
                project_id,
                {
                    "type": "project-state",
                    "state": "error",
                    "deploy_error": project.deploy_error,
                },
            )
    finally:
        s.close()


def destroy_project_sync(ctx: dict, *, delete_record: bool = True):
    """Synchronously destroy a project's VMs and networks."""
    _deploy_semaphore.acquire()
    try:
        return _destroy_project_inner(ctx, delete_record=delete_record)
    finally:
        _deploy_semaphore.release()


def _namespace_gone_cleanup(core_api, ns_name: str, project_id: str) -> bool:
    """Cleanup PVs after namespace 404; always returns True (gone confirmed)."""
    try:
        from app.services.providers.kubevirt import _cleanup_project_persistent_volumes

        _cleanup_project_persistent_volumes(core_api, ns_name)
    except Exception:
        logger.exception(
            "Destroy %s: project PV cleanup failed (continuing)", project_id[:8]
        )
    logger.info("Destroy %s: namespace terminated", project_id[:8])
    return True


def _poll_namespace_until_gone(
    core_api, ns_name: str, project_id: str, rounds: int, sleep_s: float = 5
) -> bool | None:
    """Poll namespace. True if gone, False on unexpected error, None if still present."""
    import time as _del_time

    from kubernetes.client.exceptions import ApiException as _KApiErr

    for _ in range(rounds):
        try:
            core_api.read_namespace(name=ns_name)
            _del_time.sleep(sleep_s)
        except _KApiErr as e:
            if e.status == 404:
                return _namespace_gone_cleanup(core_api, ns_name, project_id)
            _del_time.sleep(sleep_s)
        except Exception:
            logger.warning(
                "Destroy %s: could not confirm namespace deletion", project_id[:8]
            )
            return False
    return None


def _try_clear_rook_finalizers(provider, project_id: str, label: str) -> bool:
    """Best-effort rook finalizer clear. Returns True if the call succeeded."""
    from app.services.providers.kubevirt import _force_clear_rook_finalizers

    try:
        _force_clear_rook_finalizers(provider, project_id)
        return True
    except Exception:
        logger.exception("Destroy %s: %s", project_id[:8], label)
        return False


def _namespace_deletion_timeout(core_api, ns_name: str, project_id: str) -> bool:
    """Log stuck-namespace timeout and attempt PV cleanup. Always returns False."""
    from app.services.providers.kubevirt import _cleanup_project_persistent_volumes

    logger.warning(
        "Destroy %s: namespace %s still present after timeout (stuck finalizers?)",
        project_id[:8],
        ns_name,
    )
    try:
        _cleanup_project_persistent_volumes(core_api, ns_name)
    except Exception:
        logger.exception(
            "Destroy %s: project PV cleanup after timeout failed", project_id[:8]
        )
    return False


def _try_retry_network_cleanup(provider, project_id):
    from app.services.providers.kubevirt import _retry_network_cleanup

    try:
        _retry_network_cleanup(provider, project_id)
    except Exception:
        logger.exception("Destroy %s: network cleanup retry failed", project_id[:8])


def _wait_for_namespace_deletion(provider, project_id) -> bool:
    """Poll until the project namespace is gone. Returns True only when the
    namespace is confirmed terminated (404); False if it is still present after
    the timeout (stuck finalizers) or its state could not be determined. The
    caller must NOT delete the DB record on False, or the namespace and all its
    PVCs/DataVolumes leak with no record left to retry or reconcile against."""
    import time as _del_time

    from kubernetes.client.exceptions import ApiException as _KApiErr

    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    _, core_api, _ = _get_k8s_clients(provider)
    ns_name = _project_ns(provider, project_id)
    cleared = False

    for i in range(60):
        try:
            core_api.read_namespace(name=ns_name)
            if i in (12, 36):
                _try_retry_network_cleanup(provider, project_id)
            if not cleared and i == 12:
                cleared = _try_clear_rook_finalizers(
                    provider, project_id, "rook finalizer clear failed"
                )
            _del_time.sleep(5)
        except _KApiErr as e:
            if e.status == 404:
                return _namespace_gone_cleanup(core_api, ns_name, project_id)
            _del_time.sleep(5)
        except Exception:
            logger.warning(
                "Destroy %s: could not confirm namespace deletion", project_id[:8]
            )
            return False
    if not cleared:
        _try_clear_rook_finalizers(
            provider, project_id, "final rook finalizer clear failed"
        )
        result = _poll_namespace_until_gone(core_api, ns_name, project_id, 24)
        if result is not None:
            return result
    return _namespace_deletion_timeout(core_api, ns_name, project_id)


def _destroy_kubevirt_native(project_id, host, session, delete_record):
    """Compatibility entry point for queued jobs; use verified cleanup in all modes."""
    from app.models.project import Project
    from app.services.quota_cleanup import request_native

    project = session.get(Project, project_id)
    if project is not None:
        return request_native(
            session, project, "delete" if delete_record else "undeploy"
        )


def _wait_cleanup_job(host, job_id, timeout):
    """A finished agent request is not necessarily a successful deletion."""
    job = wait_for_job(host, job_id, timeout=timeout)
    if job.get("status") != "completed":
        error = (job.get("result") or {}).get(
            "error"
        ) or "cleanup completion was not confirmed"
        raise TroshkadError(f"Cleanup job {job_id} failed: {error}")


def _destroy_container(host, project_id, ctr, topo, pool):
    """Destroy a single container or pod via troshkad."""
    volumes = _find_container_volumes(ctr["node_id"], topo, project_id, pool)
    vol_dicts = [{"mount_dir": v["mount_dir"]} for v in volumes]
    if ctr.get("is_pod"):
        name = f"troshka-{project_id[:8]}-{ctr['name']}"
        endpoint = "/pods/destroy"
        payload = {"pod_name": name, "project_id": project_id, "volumes": vol_dicts}
    else:
        name = f"troshka-{project_id[:8]}-{ctr['node_id'][:8]}"
        endpoint = "/containers/destroy"
        payload = {
            "container_name": name,
            "project_id": project_id,
            "volumes": vol_dicts,
        }
    try:
        job_id = start_job(host, endpoint, payload)
        _wait_cleanup_job(host, job_id, timeout=30)
    except TroshkadError as e:
        label = "pod" if ctr.get("is_pod") else "container"
        logger.warning(
            "Destroy %s: failed to destroy %s %s: %s", project_id[:8], label, name, e
        )
        raise


def _reap_orphan_project_domains(host, project_id: str, destroyed_domains: set) -> None:
    """Destroy leftover domains matching this project's prefix (best-effort)."""
    prefix = f"troshka-{project_id[:8]}-"
    try:
        for domain in get_all_vm_states(host) or {}:
            if not domain.startswith(prefix) or domain in destroyed_domains:
                continue
            try:
                job_id = start_job(host, _VMS_DESTROY_PATH, {"domain_name": domain})
                wait_for_job(host, job_id, timeout=60)
                logger.info(
                    "Destroy %s: reaped orphan domain %s", project_id[:8], domain
                )
            except TroshkadError as e:
                logger.warning(
                    "Destroy %s: failed to reap %s: %s", project_id[:8], domain, e
                )
    except Exception as e:  # noqa: BLE001 - reap scan is best-effort
        logger.warning(
            "Destroy %s: orphan-domain reap scan failed: %s", project_id[:8], e
        )


def _destroy_topology_vms(host, project_id, topo) -> set:
    """Destroy VMs listed in topology; return set of domain names destroyed."""
    destroyed_domains = set()
    for vm in _extract_vms(topo):
        vm_name = _vm_domain_name(project_id, vm["node_id"])
        try:
            job_id = start_job(host, _VMS_DESTROY_PATH, {"domain_name": vm_name})
            _wait_cleanup_job(host, job_id, timeout=60)
        except TroshkadError as e:
            logger.warning(
                "Destroy %s: failed to destroy %s: %s", project_id[:8], vm_name, e
            )
            raise
        destroyed_domains.add(vm_name)
    return destroyed_domains


def _destroy_troshkad_resources(host, project_id, topo, vni_map, session):
    """Tear down containers, VMs, files, metadata, BMC, and networks via troshkad."""
    pool = _get_host_pool(host, session)
    for ctr in _extract_containers(topo):
        _destroy_container(host, project_id, ctr, topo, pool)

    destroyed_domains = _destroy_topology_vms(host, project_id, topo)
    _reap_orphan_project_domains(host, project_id, destroyed_domains)

    # Remove project VM directory
    pool = _get_host_pool(host, session)
    vm_dir = _vm_dir(project_id, pool)

    # Undefine the per-project storage pool libvirt/virt-install auto-created for
    # the VM disk directory. Do this before deleting the dir so it deactivates
    # cleanly; leaked pools accumulate and wedge virt-install on new deploys.
    try:
        job_id = start_job(host, "/pools/cleanup", {"target_dir": vm_dir})
        wait_for_job(host, job_id, timeout=20)
    except TroshkadError as e:
        logger.warning("Destroy %s: pool cleanup failed: %s", project_id[:8], e)

    paths_to_remove = [vm_dir]
    if pool and pool.mode.startswith("shared"):
        paths_to_remove.append(f"/var/lib/troshka/seeds/{project_id}")
    try:
        job_id = start_job(host, "/files/remove", {"paths": paths_to_remove})
        _wait_cleanup_job(host, job_id, timeout=30)
    except TroshkadError as e:
        logger.warning("Destroy %s: failed to remove VM dir: %s", project_id[:8], e)
        raise

    # Kill metadata service and remove script/log
    try:
        job_id = start_job(
            host,
            "/files/remove",
            {
                "paths": [
                    f"/opt/troshka/metadata-{project_id[:8]}.py",
                    f"/var/log/troshka-metadata-{project_id[:8]}.log",
                ],
                "kill_pattern": f"metadata-{project_id[:8]}.py",
            },
        )
        wait_for_job(host, job_id, timeout=15)
    except TroshkadError:
        pass

    # Tear down BMC endpoints (sushy-emulator, vbmcd)
    try:
        _teardown_bmc_via_troshkad(host, project_id)
    except Exception as e:
        logger.warning(
            "Destroy %s: BMC teardown failed (non-fatal): %s", project_id[:8], e
        )

    # Tear down networks via troshkad (serialized to avoid nftables contention)
    with _get_network_lock(host.id):
        _teardown_networks_via_troshkad(host, project_id, vni_map)

    from app.services.placement import sync_host_capacity

    sync_host_capacity(session, host)
    session.commit()


def _destroy_cleanup_sg_rules(host, project_id, session):
    """Clean up AWS security group rules tagged with this project's ID."""
    try:
        from app.models.provider import Provider
        from app.services.provider_gc_service import _get_ec2_client

        provider = (
            session.query(Provider).filter_by(id=host.provider_id).first()
            if host.provider_id
            else None
        )
        if not provider or not provider.security_group_id:
            return
        ec2 = _get_ec2_client(provider)
        sg = ec2.describe_security_groups(GroupIds=[provider.security_group_id])
        for perm in sg["SecurityGroups"][0]["IpPermissions"]:
            for ip_range in perm.get("IpRanges", []):
                desc = ip_range.get("Description", "")
                if desc.startswith(f"troshka-pf:{project_id}:"):
                    try:
                        ec2.revoke_security_group_ingress(
                            GroupId=provider.security_group_id,
                            IpPermissions=[
                                {
                                    "IpProtocol": perm["IpProtocol"],
                                    "FromPort": perm["FromPort"],
                                    "ToPort": perm["ToPort"],
                                    "IpRanges": [
                                        {
                                            "CidrIp": "0.0.0.0/0",
                                            "Description": desc,
                                        }
                                    ],
                                }
                            ],
                        )
                    except Exception:
                        pass
    except Exception as e:
        logger.warning(
            "Destroy %s: SG cleanup failed (non-fatal): %s", project_id[:8], e
        )


def _destroy_cleanup_route_access(host, project_id, session):
    """Clean up OCP Route-based external access (ocpvirt + kubevirt)."""
    try:
        from app.models.provider import Provider
        from app.services.providers import get_provider_driver

        if not host or not host.provider_id:
            return
        provider = session.query(Provider).filter_by(id=host.provider_id).first()
        # Route/showroom Services often lack ownerRefs — delete explicitly so
        # they cannot outlive a stalled Namespace on either provider type.
        if not provider or provider.type not in ("ocpvirt", "kubevirt"):
            return
        driver = get_provider_driver(provider)
        driver.delete_route_access(provider, project_id)
        logger.info("Destroy %s: cleaned up Route access resources", project_id[:8])
    except Exception:
        logger.warning(
            "Destroy %s: Route cleanup failed (non-fatal)",
            project_id[:8],
            exc_info=True,
        )


def _get_connected_host(session, host_id):
    from app.models.host import Host

    host = session.query(Host).filter_by(id=host_id).first()
    if host and host.agent_status == "connected":
        return host
    return None


def _destroy_stop_all_vms(session, project_id, unique_host_ids):
    logger.info("Destroy %s: stopping VMs on all hosts", project_id[:8])
    for host_id in unique_host_ids:
        host = _get_connected_host(session, host_id)
        if not host:
            logger.warning(
                "Destroy %s: host %s not connected", project_id[:8], host_id[:8]
            )
            continue
        try:
            job_id = start_job(host, "/vms/stop-all", {"project_id": project_id})
            wait_for_job(host, job_id, timeout=120)
        except Exception as e:
            logger.warning("Failed to stop VMs on host %s: %s", host_id[:8], e)


def _destroy_remote_networks(
    session, project_id, unique_host_ids, network_host_id, vni_map
):
    logger.info("Destroy %s: tearing down remote networks", project_id[:8])
    vni_list = list(vni_map.values())
    for host_id in unique_host_ids:
        if host_id == network_host_id:
            continue
        host = _get_connected_host(session, host_id)
        if not host:
            continue
        try:
            job_id = start_job(
                host,
                "/networks/full-teardown",
                {"project_id": project_id, "vni_list": vni_list},
            )
            wait_for_job(host, job_id, timeout=120)
        except Exception as e:
            logger.warning(
                "Failed to tear down remote network on %s: %s", host_id[:8], e
            )


def _destroy_mesh_on_all_hosts(session, project_id, unique_host_ids):
    logger.info("Destroy %s: tearing down mesh on all hosts", project_id[:8])
    for host_id in unique_host_ids:
        host = _get_connected_host(session, host_id)
        if not host:
            continue
        try:
            troshkad_request(host, "DELETE", f"/mesh/teardown?project_id={project_id}")
        except Exception as e:
            logger.warning("Failed to teardown mesh on %s: %s", host_id[:8], e)


def _destroy_multihost(session, project):
    """Destroy a multi-host project: VMs, networks, mesh."""
    project_id = project.id
    host_assignments = project.host_assignments or {}
    network_host_id = project.mesh_network_host_id
    vni_map = project.vni_map or {}

    unique_host_ids = set(host_assignments.values()) if host_assignments else set()
    if project.host_id:
        unique_host_ids.add(project.host_id)

    _destroy_stop_all_vms(session, project_id, unique_host_ids)
    _destroy_remote_networks(
        session, project_id, unique_host_ids, network_host_id, vni_map
    )

    logger.info("Destroy %s: tearing down network host", project_id[:8])
    if network_host_id:
        network_host = _get_connected_host(session, network_host_id)
        if network_host:
            with _get_network_lock(network_host.id):
                _teardown_networks_via_troshkad(network_host, project_id, vni_map)

    _destroy_mesh_on_all_hosts(session, project_id, unique_host_ids)

    logger.info("Destroy %s: cleaning up mesh DB entries", project_id[:8])
    delete_mesh_peers(session, project_id)


def _destroy_cleanup_dns(s, ctx, project_id):
    """Delete DNS records if the project has a DNS provider configured."""
    if not ctx.get("dns_provider_id"):
        return
    from app.models.dns_provider import DnsProvider
    from app.services.dns_service import delete_dns_records

    topo = ctx.get("topology", {})
    dns_provider = s.query(DnsProvider).filter_by(id=ctx["dns_provider_id"]).first()
    dns_records = topo.get("_dns_records", [])
    if dns_provider and dns_records:
        logger.info("Teardown %s: deleting DNS records", project_id[:8])
        delete_dns_records(dns_provider.type, dns_provider.config, dns_records)


def _destroy_cleanup_eips(s, project_id):
    """Release all EIPs for this project."""
    from app.models.elastic_ip import ElasticIp
    from app.services.eip_service import release_eip

    project_eips = s.query(ElasticIp).filter_by(project_id=project_id).all()
    for eip in project_eips:
        try:
            release_eip(s, eip)
        except Exception:
            logger.warning("Failed to release EIP %s on destroy", eip.public_ip)


def _destroy_revoke_ops_pod_key(s, project_id: str) -> None:
    """Deactivate the project-scoped ops-pod API key on teardown (best-effort).

    Mirrors :func:`_deploy_ops_pod`'s ``mint_ops_pod_key``: once the ops pod is
    gone its ``trk_`` credential must not outlive it. Idempotent — revoke returns
    0 when there is no ops-pod key (non-OCP or bastion projects) — and wrapped so
    a revoke failure never breaks teardown.
    """
    from app.services.ocp.ops_pod_auth import revoke_ops_pod_key

    try:
        revoked = revoke_ops_pod_key(s, project_id)
        if revoked:
            logger.debug(
                "Destroy %s: revoked %d ops-pod key(s)", project_id[:8], revoked
            )
    except Exception:
        logger.debug(
            "Destroy %s: ops-pod key revoke failed (non-fatal)",
            project_id[:8],
            exc_info=True,
        )


def _destroy_single_host_resources(s, ctx, project, delete_record: bool) -> bool:
    """Tear down single-host project resources. Returns False if destroy finished
    early (missing host / kubevirt-native path handled the full destroy)."""
    from app.models.host import Host

    project_id = ctx["project_id"]
    host = s.query(Host).filter_by(id=ctx["host_id"]).first()
    if not host or not host.ip_address:
        from app.services.quota_accounting import quotas_enabled

        if delete_record and not quotas_enabled():
            _delete_project_record(project_id)
        return False

    if host.host_type == "kubevirt-cluster":
        _destroy_kubevirt_native(project_id, host, s, delete_record)
        return False

    vni_map = ctx.get("vni_map", {})
    topo = ctx.get("topology", {})
    _destroy_troshkad_resources(host, project_id, topo, vni_map, s)
    if _should_use_ops_pod(topo):
        _cancel_ops_pod_install_troshkad(host, project_id)
    _destroy_cleanup_sg_rules(host, project_id, s)
    _destroy_cleanup_route_access(host, project_id, s)

    from app.models.elastic_ip import ElasticIp
    from app.services.vxlan import _topology_has_showroom

    if not _topology_has_showroom(topo):
        return True
    project_eips = s.query(ElasticIp).filter_by(project_id=project_id).all()
    if project_eips:
        _teardown_showroom_tls(s, host, project, project_eips[0].public_ip)
    return True


def _destroy_project_inner(ctx: dict, *, delete_record: bool = True):
    """Orchestrate project destruction by delegating to focused helper functions."""
    from app.core.database import SessionLocal
    from app.models.project import Project

    project_id = ctx["project_id"]
    s = SessionLocal()
    try:
        project = s.query(Project).filter_by(id=project_id).first()
        if not project:
            if delete_record:
                _delete_project_record(project_id)
            return

        from app.services.quota_accounting import quotas_enabled
        from app.services.quota_cleanup import guard_supported_cleanup, request_native

        if (
            request_native(s, project, "delete" if delete_record else "undeploy")
            is not None
        ):
            return False
        guard_supported_cleanup(s, project)

        if quotas_enabled():
            from app.services.quota_cleanup import fence

            fence(s, project_id)
            s.commit()

        # Revoke the scoped ops-pod key before any teardown branch (covers the
        # KubeVirt-native early return below); no-op for non-ops-pod projects.
        _destroy_revoke_ops_pod_key(s, project_id)

        if project.mesh_subnet_id:
            logger.info("Destroy %s: multi-host project detected", project_id[:8])
            _destroy_multihost(s, project)
        elif not _destroy_single_host_resources(s, ctx, project, delete_record):
            return

        _destroy_cleanup_dns(s, ctx, project_id)
        _destroy_cleanup_eips(s, project_id)
        if quotas_enabled():
            from app.models.host import Host
            from app.services.quota_cleanup import complete

            host = s.get(Host, ctx.get("host_id"))
            if host is None or not complete(s, project, host):
                s.commit()
                _set_destroy_error(
                    project_id, "Resource absence is not confirmed; accounting retained"
                )
                return False
        logger.info("Destroy %s: complete, released capacity", project_id[:8])
        s.close()
        if delete_record:
            _delete_project_record(project_id)
        return True
    except Exception as e:
        logger.exception("Destroy %s failed", project_id[:8])
        s.rollback()
        _set_destroy_error(project_id, str(e))
        return False
    finally:
        s.close()
