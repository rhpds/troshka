import asyncio
import copy
import logging
import time
from typing import cast

import kopf
from helpers.k8s import (
    CRD_GROUP,
    CRD_VERSION,
    TOOLS_IMAGE,
    golden_pvc_name,
    owner_ref,
    short_disk_id,
    vm_disk_pvc_name,
)
from helpers.kubevirt import (
    CACHE_NAMESPACE,
    admission_api_error_summary,
    build_blank_pvc,
    build_clone_datavolume,
    build_cloudinit_secret,
    build_datavolume_from_s3,
    build_kubevirt_vm,
    build_recert_job,
    collect_kubevirt_vm_warnings,
    is_video_config_enabled,
    parse_admission_api_warnings,
    set_kubevirt_vm_power,
    storage_quantity_gi,
)
from helpers.managed_power import checked_await as managed_await
from helpers.managed_power import producer as managed_producer
from helpers.native_origin_checkpoint import (
    CheckpointHold,
    guard_client,
    propagate_hold,
)
from helpers.topology import collect_vm_nic_network_errors, enrich_vm_nics
from kubernetes import client

logger = logging.getLogger(__name__)

_CDI_API = "cdi.kubevirt.io"
_KUBEVIRT_API = "kubevirt.io"
_RBAC_API_VERSION = "rbac.authorization.k8s.io/v1"


def _cleanup_legacy_pod(core_api, namespace, pod_name):
    """Delete a standalone Pod if it exists (migration from Pod to Deployment)."""
    try:
        pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
        owners = getattr(pod.metadata, "owner_references", None) or []
        if not any(o.kind == "ReplicaSet" for o in owners):
            core_api.delete_namespaced_pod(name=pod_name, namespace=namespace)
            logger.info(f"Deleted legacy standalone Pod {pod_name}")
    except client.ApiException as e:
        if e.status != 404:
            raise


def _get_s3_config_from_project(namespace):
    custom_api = guard_client(client.CustomObjectsApi())
    projects = custom_api.list_namespaced_custom_object(
        group=CRD_GROUP,
        version=CRD_VERSION,
        namespace=namespace,
        plural="troshkaprojects",
    )
    items = projects.get("items", [])  # type: ignore[union-attr]
    if items:
        return items[0].get("spec", {}).get("s3Config", {})  # type: ignore[union-attr]
    return {}


def _get_central_s3_config_from_project(namespace):
    custom_api = guard_client(client.CustomObjectsApi())
    projects = custom_api.list_namespaced_custom_object(
        group=CRD_GROUP,
        version=CRD_VERSION,
        namespace=namespace,
        plural="troshkaprojects",
    )
    items = projects.get("items", [])  # type: ignore[union-attr]
    if items:
        return items[0].get("spec", {}).get("centralS3Config", {})  # type: ignore[union-attr]
    return {}


def _get_project_topology(custom_api, namespace):
    """Return TroshkaProject topology for a namespace, or None."""
    try:
        projects = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
        )
        items = projects.get("items", [])
        if items:
            return items[0].get("spec", {}).get("topology") or {}
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning("Could not load project topology in %s: %s", namespace, e)
    return None


def _backfill_vm_nic_network_refs(body, custom_api, namespace, vm_name):
    """Restore networkRef on VM NICs from project topology when missing."""
    spec = body.get("spec", {})
    nics = spec.get("nics") or []
    if not nics or all(n.get("networkRef") for n in nics):
        return
    topology = _get_project_topology(custom_api, namespace)
    if not topology:
        return
    enrich_vm_nics(topology, spec)
    logger.info("Backfilled networkRef on %s NICs from project topology", vm_name)


def _raise_on_missing_network_refs(spec, patch):
    """Stop reconcile with a clear error when NICs still lack networkRef."""
    errors = collect_vm_nic_network_errors(spec)
    if not errors:
        return
    message = errors[0]
    _apply_vm_warnings(patch, errors, message=message, state="Error")
    raise kopf.PermanentError(message)


def _ensure_cpu_host_model(body, namespace):
    """Return a mutable VM body inheriting the project's CPU model when missing.

    Keeps reconfigure-added VMs on the same host CPU generation as the rest of
    the project without requiring the backend to re-pick a model.
    """
    # Kopf's Body is read-only; nested dictionaries also belong to Kopf's event
    # snapshot. Detach them before CPU inheritance or NIC enrichment.
    body = copy.deepcopy(dict(body))
    spec = body.setdefault("spec", {})
    if spec.get("cpuHostModel"):
        return body
    try:
        custom_api = guard_client(client.CustomObjectsApi())
        projects = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
        )
        items = projects.get("items", [])  # type: ignore[union-attr]
        if not items:
            return body
        model = (items[0].get("status") or {}).get("cpuHostModel")
        if model:
            spec["cpuHostModel"] = model
            logger.info(
                "Inherited cpuHostModel=%s from TroshkaProject in %s",
                model,
                namespace,
            )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.debug("Could not inherit cpuHostModel in %s: %s", namespace, e)
    return body


def _check_owner_exists(custom_api, owner_name, owner_namespace):
    """Check if the owner TroshkaVM CR still exists. Returns False if deleted."""
    try:
        custom_api.get_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=owner_namespace,
            plural="troshkavms",
            name=owner_name,
        )
        return True
    except client.ApiException as e:
        if e.status == 404:
            return False
        return True
    except CheckpointHold:
        raise
    except Exception:
        return True


def _is_terminal_dv_condition(conditions):
    """Return True if a DataVolume condition indicates an unrecoverable error.

    CDI clone-validation failures leave the DataVolume in a non-terminal phase
    (e.g. CloneScheduled/Pending) forever, so we must detect them via the
    conditions rather than waiting for phase Failed/Error. Be conservative:
    only clearly-terminal conditions count, so in-progress import/clone states
    keep waiting.
    """
    for cond in conditions or []:
        if not isinstance(cond, dict):
            continue
        ctype = str(cond.get("type", ""))
        status = str(cond.get("status", ""))
        reason = str(cond.get("reason", ""))
        message = str(cond.get("message", ""))
        # Explicit clone validation failure (by reason or message).
        if "CloneValidationFailed" in reason or "CloneValidationFailed" in message:
            return True
        # A Bound/Running condition that is False with a terminal size mismatch:
        #   - clone target smaller than source, or
        #   - golden import PVC too small to contain the image.
        # Neither can grow in place, so the DV/PVC must be recreated.
        if (
            ctype in ("Bound", "Running")
            and status == "False"
            and (
                "smaller than the source" in message
                or "too small to contain image" in message
            )
        ):
            return True
    return False


def _check_datavolume_status(custom_api, name, namespace):
    """Check DataVolume phase. Returns 'ready', 'failed', 'deleted', or 'pending'."""
    try:
        dv = custom_api.get_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            name=name,
        )
        status_obj = dv.get("status", {})
        phase = status_obj.get("phase", "")
        conditions = status_obj.get("conditions", [])
        if phase == "Succeeded":
            return "ready"
        if phase in ("Failed", "Error"):
            logger.error(f"DataVolume {name} failed: {conditions}")
            return "failed"
        if _is_terminal_dv_condition(conditions):
            logger.error(
                f"DataVolume {name} is in a terminal error state, "
                f"failing fast: {conditions}"
            )
            return "failed"
        return "pending"
    except client.ApiException as e:
        if e.status == 404:
            logger.warning(f"DataVolume {name} not found, may have been deleted")
            return "deleted"
        return "pending"
    except CheckpointHold:
        raise
    except Exception:
        return "pending"


async def _wait_for_datavolume(
    custom_api, name, namespace, *, owner_name=None, owner_namespace=None
):
    try:
        async with asyncio.timeout(3600):
            while True:
                if owner_name and owner_namespace:
                    if not _check_owner_exists(custom_api, owner_name, owner_namespace):
                        logger.warning(
                            f"Owner TroshkaVM {owner_name} deleted, "
                            f"aborting wait for {name}"
                        )
                        return False
                status = _check_datavolume_status(custom_api, name, namespace)
                if status == "ready":
                    return True
                if status in ("failed", "deleted"):
                    return False
                await asyncio.sleep(5)
    except TimeoutError:
        logger.warning(f"DataVolume {name} timed out after 3600s")
        return False


async def _ensure_golden_pvc(
    custom_api,
    core_api,
    s3_path,
    size_gb,
    s3_config,
    secret_name: str | None = "s3-credentials",  # pragma: allowlist secret
    source_size_gb=0,
):
    if not secret_name:
        secret_name = "s3-credentials"  # pragma: allowlist secret
    from helpers.kubevirt import delete_golden_import, golden_import_matches

    pvc_name = golden_pvc_name(s3_path)
    try:
        existing = custom_api.get_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=CACHE_NAMESPACE,
            plural="datavolumes",
            name=pvc_name,
        )
        if golden_import_matches(existing, s3_path, s3_config, secret_name):
            logger.info(f"Golden PVC {pvc_name} already exists")
            return pvc_name
        logger.warning(f"Golden import {pvc_name} has wrong S3 source, recreating")
        delete_golden_import(custom_api, core_api, CACHE_NAMESPACE, pvc_name)
    except client.ApiException as e:
        if e.status != 404:
            raise

    try:
        core_api.create_namespace(
            body=client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=CACHE_NAMESPACE,
                    labels={"app": "troshka-cache"},
                )
            )
        )
    except client.ApiException as e:
        if e.status != 409:
            raise

    dv = build_datavolume_from_s3(
        pvc_name,
        CACHE_NAMESPACE,
        s3_path,
        size_gb,
        s3_config,
        secret_name=secret_name,
        source_size_gb=source_size_gb,
    )
    try:
        custom_api.create_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=CACHE_NAMESPACE,
            plural="datavolumes",
            body=dv,
        )
    except client.ApiException as e:
        if e.status != 409:
            raise

    if not await _wait_for_datavolume(custom_api, pvc_name, CACHE_NAMESPACE):
        raise kopf.TemporaryError(f"Golden PVC {pvc_name} import failed", delay=30)

    logger.info(f"Golden PVC {pvc_name} ready")
    return pvc_name


def _resolve_disk_s3(disk, s3_config, central_s3_config):
    """Return (s3_path, s3_config_dict, secret_name) for a disk, or (None, None, None)."""
    s3_path = None
    use_central = False
    pattern_source = None
    if disk.get("libraryImage", {}).get("s3Path"):
        s3_path = disk["libraryImage"]["s3Path"]
        use_central = disk["libraryImage"].get("central", False)
    elif disk.get("patternImage", {}).get("s3Path"):
        s3_path = disk["patternImage"]["s3Path"]
        pattern_source = disk["patternImage"].get("source", "central")
    if not s3_path:
        return None, None, None
    if pattern_source == "obc":
        obc = (s3_config or {}).get("obcConfig")
        if not obc:
            raise ValueError("OBC image source requires OBC storage configuration")
        return (
            s3_path,
            obc,
            obc.get(
                "credentialsSecret", "s3-obc-credentials"
            ),  # pragma: allowlist secret  # NOSONAR
        )
    # gold: admin patterns in the read-only central store (not the shared
    # read/write bucket). "central" pattern disks fall through to the primary
    # config below — they live in the instance's own read/write bucket.
    if pattern_source == "gold" or use_central:
        if not central_s3_config:
            raise ValueError("Central image source requires central storage configuration")
        return (
            s3_path,
            central_s3_config,
            "s3-central-credentials",
        )  # pragma: allowlist secret  # NOSONAR
    return s3_path, s3_config, "s3-credentials"  # pragma: allowlist secret  # NOSONAR


def _recreate_failed_clone_datavolume(custom_api, namespace, pvc_name, clone_dv, phase):
    """Delete a terminally failed clone DV and recreate it."""
    logger.warning(
        f"DataVolume {pvc_name} in terminal failure (phase={phase}), " "recreating"
    )
    _try_delete_datavolume(custom_api, namespace, pvc_name)
    try:
        custom_api.create_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            body=clone_dv,
        )
    except client.ApiException as re:
        if re.status != 409:
            raise


def _handle_clone_dv_conflict(custom_api, namespace, pvc_name, clone_dv):
    """Resolve a 409 on clone DV create: skip, wait, recreate, or create-after-404."""
    try:
        existing_dv = custom_api.get_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            name=pvc_name,
        )
        existing_status = existing_dv.get("status", {})
        phase = existing_status.get("phase", "")
        if phase == "Succeeded":
            logger.info(f"DataVolume {pvc_name} already exists and succeeded, skipping")
            return
        if phase in ("Failed", "Error") or _is_terminal_dv_condition(
            existing_status.get("conditions", [])
        ):
            # A terminally failed clone (e.g. CloneValidationFailed from an
            # undersized target) never recovers on its own — delete and
            # recreate it with the current, corrected spec.
            _recreate_failed_clone_datavolume(
                custom_api, namespace, pvc_name, clone_dv, phase
            )
            return
        logger.info(f"DataVolume {pvc_name} exists (phase={phase}), waiting")
    except client.ApiException as ge:
        if ge.status != 404:
            raise
        custom_api.create_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            body=clone_dv,
        )
        logger.info(f"Created DataVolume {pvc_name} (after 404)")


def _create_clone_datavolume(custom_api, namespace, pvc_name, clone_dv):
    """Create a clone DataVolume, handling 409 conflict with retry logic."""
    try:
        custom_api.create_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            body=clone_dv,
        )
    except client.ApiException as e:
        if e.status != 409:
            raise
        _handle_clone_dv_conflict(custom_api, namespace, pvc_name, clone_dv)


def _golden_requested_gb(core_api, golden_name):
    """Return the golden PVC's storage size in GiB (0 if unavailable).

    Prefers the golden's ACTUAL bound capacity (status.capacity) over its
    requested size (spec.resources.requests): CDI validates a clone target
    against the source PVC's real capacity, which can exceed the request (Ceph
    RBD rounds up; CDI expands the import to fit the source; or the golden was
    first created under a smaller disk's sizeGb). Passed to
    build_clone_datavolume so the clone request is floored at the source size;
    otherwise CDI rejects the clone with CloneValidationFailed.
    """
    try:
        golden = core_api.read_namespaced_persistent_volume_claim(
            name=golden_name, namespace=CACHE_NAMESPACE
        )
        capacity = getattr(golden.status, "capacity", None)
        if isinstance(capacity, dict) and capacity.get("storage"):
            return int(str(capacity["storage"]).rstrip("Gi"))
        requested = golden.spec.resources.requests.get("storage", "")
        if requested:
            return int(str(requested).rstrip("Gi"))
    except CheckpointHold:
        raise
    except Exception:
        pass
    return 0


async def _provision_disk_pvcs(
    spec,
    name,
    namespace,
    body,
    core_api,
    custom_api,
    s3_config,
    central_s3_config,
    patch,
):
    """Provision all disk PVCs (cloned from S3 or blank). Returns disk_pvcs dict."""
    disk_pvcs = {}
    for disk in spec.get("disks", []):
        disk_id = disk.get("id", "")
        pvc_name = vm_disk_pvc_name(name, disk_id)

        s3_path, disk_s3, secret = _resolve_disk_s3(disk, s3_config, central_s3_config)

        if s3_path:
            size_gb = disk.get("sizeGb", 20)
            golden_name = await _ensure_golden_pvc(
                custom_api,
                core_api,
                s3_path,
                size_gb,
                disk_s3,
                secret_name=secret,
                source_size_gb=disk.get("sourceSizeGb", 0),
            )
            clone_dv = build_clone_datavolume(
                pvc_name,
                namespace,
                golden_name,
                CACHE_NAMESPACE,
                size_gb,
                source_size_gb=_golden_requested_gb(core_api, golden_name),
            )
            clone_dv["metadata"]["ownerReferences"] = [owner_ref(body)]
            _create_clone_datavolume(custom_api, namespace, pvc_name, clone_dv)

            if not await _wait_for_datavolume(
                custom_api,
                pvc_name,
                namespace,
                owner_name=name,
                owner_namespace=namespace,
            ):
                # Match golden-import: retry — CloneScheduled often waits on a
                # golden PVC that is still importing/binding.
                patch.status["message"] = f"Disk clone retry for {disk_id}"
                raise kopf.TemporaryError(f"Disk clone {pvc_name} not ready", delay=60)
        elif disk.get("blank"):
            size_gb = disk.get("sizeGb", 20)
            pvc = build_blank_pvc(pvc_name, namespace, size_gb)
            pvc["metadata"]["ownerReferences"] = [owner_ref(body)]
            try:
                core_api.create_namespaced_persistent_volume_claim(
                    namespace=namespace, body=pvc
                )
            except client.ApiException as e:
                if e.status != 409:
                    raise

        disk_pvcs[disk.get("id", "")] = pvc_name
    return disk_pvcs


def _cdrom_s3_creds(cdrom, s3_config, central_s3_config):
    """Pick (s3_config, secret_name) for the cdrom golden import.

    Central-sourced ISOs live in central S4 and must import with the central
    credentials; otherwise the golden import 404s and the clone hangs forever.
    """
    if cdrom.get("central"):
        if not central_s3_config:
            raise ValueError("Central ISO source requires central storage configuration")
        return (
            central_s3_config,
            "s3-central-credentials",  # pragma: allowlist secret  # NOSONAR
        )
    return s3_config, "s3-credentials"  # pragma: allowlist secret  # NOSONAR


async def _provision_cdrom(
    spec,
    name,
    namespace,
    body,
    core_api,
    custom_api,
    s3_config,
    central_s3_config=None,
):
    """Provision CDROM PVC if spec has a cdrom s3Path. Returns pvc_name or None."""
    if not spec.get("cdrom", {}).get("s3Path"):
        return None
    cdrom_pvc = f"{name}-cdrom"
    cdrom_s3 = spec["cdrom"]["s3Path"]
    cdrom_cfg, cdrom_secret = _cdrom_s3_creds(
        spec["cdrom"], s3_config, central_s3_config
    )
    try:
        golden_name = await _ensure_golden_pvc(
            custom_api,
            core_api,
            cdrom_s3,
            10,
            cdrom_cfg,
            secret_name=cdrom_secret,
            source_size_gb=spec["cdrom"].get("sourceSizeGb", 0),
        )
        clone_dv = build_clone_datavolume(
            cdrom_pvc,
            namespace,
            golden_name,
            CACHE_NAMESPACE,
            10,
            source_size_gb=_golden_requested_gb(core_api, golden_name),
        )
        clone_dv["metadata"]["ownerReferences"] = [owner_ref(body)]
        try:
            custom_api.create_namespaced_custom_object(
                group=_CDI_API,
                version="v1beta1",
                namespace=namespace,
                plural="datavolumes",
                body=clone_dv,
            )
        except client.ApiException as e:
            if e.status != 409:
                raise
        await _wait_for_datavolume(
            custom_api,
            cdrom_pvc,
            namespace,
            owner_name=name,
            owner_namespace=namespace,
        )
        return cdrom_pvc
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(
            f"CDROM setup failed for {name} (non-fatal, VM will boot without ISO): {e}"
        )
        return None


def _build_guestfish_ops(gf_commands):
    """Build the guestfish command tail for the RHCOS kubelet-PKI wipe.

    RHCOS/ostree specifics learned the hard way:
    - ``guestfish -i`` FAILS ("no operating system was found") on the ostree
      disk, so mount the root partition (sda4) explicitly.
    - kubelet state lives at the ostree stateful-var path
      (``/ostree/deploy/<stateroot>/var/...``), NOT ``/var/...``; rewrite the
      generic ``/var/`` paths and run via ``glob`` so we're stateroot-agnostic.
    - commands join with guestfish's ``:`` separator (a shell ``;`` would run
      the rest in the shell → "rm-f: command not found").
    """
    ops = ["run", "mount /dev/sda4 /"]
    for cmd in gf_commands:
        parts = cmd.split(None, 1)
        if len(parts) == 2 and parts[1].startswith("/var/"):
            verb, path = parts
            ops.append(f'glob {verb} "/ostree/deploy/*{path}"')
        else:
            ops.append(cmd)
    return " : ".join(ops)


async def _run_guestfish_job(spec, name, namespace, body, disk_pvcs):
    """Run guestfish commands against the root disk if specified."""
    if not spec.get("guestfishCommands"):
        return
    gf_commands = spec["guestfishCommands"]
    root_disk_id = spec["disks"][0]["id"] if spec.get("disks") else ""
    root_pvc = disk_pvcs.get(root_disk_id)
    if not root_pvc or not gf_commands:
        return
    gf_job_name = f"guestfish-{name}"
    gf_cmd = _build_guestfish_ops(gf_commands)
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": gf_job_name,
            "namespace": namespace,
            "ownerReferences": [owner_ref(body)],
        },
        "spec": {
            "backoffLimit": 1,
            "template": {
                "spec": {
                    # Privileged pod → must use troshka-recert, the SA bound to the
                    # troshka-privileged-jobs SCC. Without it the pod runs as the
                    # namespace default SA, which no SCC admits, and the Job hangs
                    # forever (FailedCreate) → recert never runs → deploy stuck.
                    "serviceAccountName": "troshka-recert",
                    "containers": [
                        {
                            "name": "guestfish",
                            "image": TOOLS_IMAGE,
                            "command": [
                                "sh",
                                "-c",
                                # direct backend: no libvirtd in the pod, so the
                                # default libvirt backend errors "could not
                                # connect to libvirt".
                                "export LIBGUESTFS_BACKEND=direct; "
                                f"guestfish --rw -a /disk/disk.img {gf_cmd}",
                            ],
                            "volumeMounts": [{"name": "disk", "mountPath": "/disk"}],
                            "securityContext": {"privileged": True},
                        }
                    ],
                    "volumes": [
                        {
                            "name": "disk",
                            "persistentVolumeClaim": {"claimName": root_pvc},
                        }
                    ],
                    "restartPolicy": "Never",
                },
            },
        },
    }
    batch_api = guard_client(client.BatchV1Api())
    try:
        batch_api.create_namespaced_job(namespace=namespace, body=job)
    except client.ApiException as e:
        if e.status != 409:
            raise
    for _ in range(120):
        try:
            j = batch_api.read_namespaced_job(name=gf_job_name, namespace=namespace)
            if j.status.succeeded:  # type: ignore[union-attr]
                break
            if j.status.failed:  # type: ignore[union-attr]
                logger.error(f"Guestfish job {gf_job_name} failed")
                break
        except Exception as error:
            propagate_hold(error)
        await asyncio.sleep(5)


async def _delete_and_wait_for_kubevirt_vm(custom_api, namespace, kv_vm_name):
    """Delete a KubeVirt VM and wait for it to be fully removed."""
    try:
        custom_api.delete_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            name=kv_vm_name,
        )
    except CheckpointHold:
        raise
    except Exception:
        pass
    for _ in range(30):
        try:
            custom_api.get_namespaced_custom_object(
                group=_KUBEVIRT_API,
                version="v1",
                namespace=namespace,
                plural="virtualmachines",
                name=kv_vm_name,
            )
            await asyncio.sleep(2)
        except client.ApiException as ge:
            if ge.status == 404:
                break
            raise


async def _recreate_kubevirt_vm(
    custom_api, namespace, kv_vm, kv_vm_name, patch=None, proactive_warnings=None
):
    """Delete an existing KubeVirt VM and recreate it."""
    logger.info(f"KubeVirt VM {kv_vm_name} already exists, deleting and recreating")
    await _delete_and_wait_for_kubevirt_vm(custom_api, namespace, kv_vm_name)
    try:
        custom_api.create_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            body=kv_vm,
        )
        logger.info(f"Created KubeVirt VM {kv_vm_name} (after cleanup)")
    except client.ApiException as ce:
        if ce.status == 409:
            logger.info(f"KubeVirt VM {kv_vm_name} still exists, adopting")
        elif patch is not None and ce.status in (400, 422):
            raise _kubevirt_admission_error(
                patch, ce, proactive_warnings=proactive_warnings
            ) from ce
        else:
            raise


def _verify_created_vm_retry(custom_api, namespace, kv_vm, kv_vm_name, domain_uuid):
    """Resume only the retained VM generation owned by this TroshkaVM."""
    existing = custom_api.get_namespaced_custom_object(
        group=_KUBEVIRT_API, version="v1", namespace=namespace,
        plural="virtualmachines", name=kv_vm_name,
    )
    metadata = existing.get("metadata", {})
    expected_owners = kv_vm.get("metadata", {}).get("ownerReferences", [])
    if (
        metadata.get("uid") != domain_uuid
        or metadata.get("name") != kv_vm_name
        or metadata.get("deletionTimestamp")
        or not expected_owners
        or metadata.get("ownerReferences") != expected_owners
    ):
        raise CheckpointHold("origin_created_vm_identity_mismatch")


async def _create_or_adopt_kubevirt_vm(
    custom_api,
    namespace,
    kv_vm,
    kv_vm_name,
    existing_kv_name,
    patch=None,
    proactive_warnings=None,
    existing_domain_uuid="",
):
    """Create a KubeVirt VM, handling 409 conflict with delete-and-recreate."""
    try:
        custom_api.create_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            body=kv_vm,
        )
        logger.info(f"Created KubeVirt VM {kv_vm_name}")
    except client.ApiException as e:
        if e.status == 409:
            if existing_domain_uuid:
                _verify_created_vm_retry(
                    custom_api, namespace, kv_vm, kv_vm_name, existing_domain_uuid
                )
                return existing_domain_uuid
            if existing_kv_name:
                logger.info(
                    f"KubeVirt VM {kv_vm_name} already exists (previously created), adopting"
                )
                return
            await _recreate_kubevirt_vm(
                custom_api,
                namespace,
                kv_vm,
                kv_vm_name,
                patch=patch,
                proactive_warnings=proactive_warnings,
            )
        elif patch is not None and e.status in (400, 422):
            raise _kubevirt_admission_error(
                patch, e, proactive_warnings=proactive_warnings
            ) from e
        else:
            raise


_PROVIDER_SCC_EXEC_CLUSTER_ROLE = "system:openshift:scc:kubevirt-controller"
_PROVIDER_SCC_EXEC_BINDING = "troshka-provider-scc-exec"


def _ensure_provider_exec_rbac(namespace):
    """Let the KubeVirt provider SA exec into this project's virt-launcher pods.

    OpenShift only permits exec into a pod if the caller can USE an SCC covering
    the pod's securityContext. virt-launcher runs under `kubevirt-controller`
    (runAsUser 107, kubevirt seccomp, privileged), which the provider SA
    (`troshka:troshka`) can't use by default → exec 403 (surfacing confusingly as
    "'NoneType' object has no attribute 'decode'"), breaking console/serial VM
    exec. Grant that SCC's use to the provider SA, scoped to THIS project
    namespace via a RoleBinding (NOT cluster-wide — the SA can only exec into its
    own projects' launchers). Idempotent.

    Skip (and warn) when the SCC ClusterRole is missing: a RoleBinding that
    references a nonexistent ClusterRole poisons *all* SubjectAccessReviews for
    the SA in that namespace (destroy finalizer strip, secret list, etc.).
    """
    rbac_api = client.RbacAuthorizationV1Api()
    try:
        rbac_api.read_cluster_role(name=_PROVIDER_SCC_EXEC_CLUSTER_ROLE)
    except client.ApiException as e:
        if e.status == 404:
            logger.warning(
                "Skipping %s in %s: ClusterRole %s missing "
                "(apply infra/ocpvirt-rbac.yaml / deploy-full Step 3b)",
                _PROVIDER_SCC_EXEC_BINDING,
                namespace,
                _PROVIDER_SCC_EXEC_CLUSTER_ROLE,
            )
            return
        raise
    try:
        rbac_api.create_namespaced_role_binding(
            namespace=namespace,
            body={
                "apiVersion": _RBAC_API_VERSION,
                "kind": "RoleBinding",
                "metadata": {
                    "name": _PROVIDER_SCC_EXEC_BINDING,
                    "namespace": namespace,
                },
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "ClusterRole",
                    "name": _PROVIDER_SCC_EXEC_CLUSTER_ROLE,
                },
                "subjects": [
                    {
                        "kind": "ServiceAccount",
                        "name": "troshka",
                        "namespace": "troshka",
                    }
                ],
            },
        )
    except client.ApiException as e:
        if e.status != 409:
            raise


def _ensure_bmc_sa_and_rbac(namespace, core_api, custom_api, *, commands=False):
    """Create BMC service account, patch SCC, and create RBAC role/binding."""
    from helpers.bmc import bmc_role_rules
    from helpers.managed_power import require

    try:
        core_api.create_namespaced_service_account(
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(name="troshka-bmc"),
            ),
        )
    except client.ApiException as e:
        if e.status != 409:
            raise

    sa_ref = f"system:serviceaccount:{namespace}:troshka-bmc"
    try:
        scc = custom_api.get_cluster_custom_object(
            group="security.openshift.io",
            version="v1",
            plural="securitycontextconstraints",
            name="troshka-gateway",
        )
        users = scc.get("users", []) or []
        if sa_ref not in users:
            users.append(sa_ref)
            custom_api.patch_cluster_custom_object(
                group="security.openshift.io",
                version="v1",
                plural="securitycontextconstraints",
                name="troshka-gateway",
                body={"users": users},
            )
            logger.info(f"Added {sa_ref} to troshka-gateway SCC")
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Could not patch SCC for BMC in {namespace}: {e}")

    rbac_api = client.RbacAuthorizationV1Api()
    try:
        rbac_api.create_namespaced_role(
            namespace=namespace,
            body={
                "apiVersion": _RBAC_API_VERSION,
                "kind": "Role",
                "metadata": {"name": "troshka-bmc", "namespace": namespace},
                "rules": bmc_role_rules(commands),
            },
        )
    except client.ApiException as e:
        if e.status != 409:
            raise
        if commands:
            existing = rbac_api.read_namespaced_role("troshka-bmc", namespace)
            serialized = client.ApiClient().sanitize_for_serialization(existing)
            require(serialized.get("rules") == bmc_role_rules(True), "bmc_role_cutover_required")
    try:
        rbac_api.create_namespaced_role_binding(
            namespace=namespace,
            body={
                "apiVersion": _RBAC_API_VERSION,
                "kind": "RoleBinding",
                "metadata": {"name": "troshka-bmc", "namespace": namespace},
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "Role",
                    "name": "troshka-bmc",
                },
                "subjects": [
                    {
                        "kind": "ServiceAccount",
                        "name": "troshka-bmc",
                        "namespace": namespace,
                    },
                ],
            },
        )
    except client.ApiException as e:
        if e.status != 409:
            raise


def _find_bmc_nad(namespace, custom_api):
    """Find the NAD name for the BMC network in the namespace. Returns None if not found."""
    try:
        nets = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkanetworks",
        )
        for net in nets.get("items", []):
            if net.get("spec", {}).get("networkType") == "bmc":
                return net.get("status", {}).get(
                    "nadName", f"{net['metadata']['name']}-nad"
                )
    except CheckpointHold:
        raise
    except Exception:
        pass
    return None


def _setup_bmc(spec, namespace, core_api, custom_api, _domain_uuid=""):
    """Reconcile the project's sushy BMC Deployment whenever a BMC-enabled VM is
    (re)created, serving EVERY BMC-enabled node — not just this one.

    Previously this built the Deployment from the single reconciling VM and
    skipped once it existed, so a multi-node cluster only ever served the first
    node's BMC (the other nodes' Redfish endpoints were never listening, which
    crashed the ops-pod install on node #1). It now delegates to the
    authoritative project-level reconcile over the FULL TroshkaVM set, matching
    troshkad's all-nodes-at-once BMC setup and converging the two providers.
    """
    if not spec.get("bmcEnabled"):
        return

    from handlers.project import _ensure_bmc_deployment

    _cleanup_legacy_pod(core_api, namespace, f"bmc-{namespace.replace('troshka-', '')}")
    vms = custom_api.list_namespaced_custom_object(
        group=CRD_GROUP,
        version=CRD_VERSION,
        namespace=namespace,
        plural="troshkavms",
    )
    _ensure_bmc_deployment(vms.get("items", []), namespace)


def _resolve_nad_refs(custom_api, namespace):
    """Build a dict mapping TroshkaNetwork names to their NAD names."""
    nad_refs = {}
    try:
        networks = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkanetworks",
        )
        for net in networks.get("items", []):
            net_name = net["metadata"]["name"]
            nad_name = net.get("status", {}).get("nadName", f"{net_name}-nad")
            nad_refs[net_name] = nad_name
    except CheckpointHold:
        raise
    except Exception:
        pass
    return nad_refs


def _resolve_network_net_features(custom_api, namespace):
    """Per TroshkaNetwork CR name: flags for virtio / OVN nested-MAC attachments."""
    from helpers.k8s import network_allow_nested_macs

    features: dict[str, dict[str, bool]] = {}
    try:
        networks = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkanetworks",
        )
        for net in networks.get("items", []):
            net_name = net["metadata"]["name"]
            spec = net.get("spec") or {}
            if network_allow_nested_macs(spec):
                features[net_name] = {"allowNestedMacs": True}
    except CheckpointHold:
        raise
    except Exception:
        pass
    return features


def _apply_vm_warnings(
    patch,
    warnings: list[str],
    *,
    message: str | None = None,
    state: str | None = None,
) -> None:
    """Log and persist user-visible VM spec warnings on the TroshkaVM status."""
    patch.status["warnings"] = warnings
    for msg in warnings:
        logger.warning(msg)
    if message is not None:
        patch.status["message"] = message
    if state is not None:
        patch.status["state"] = state


def _merge_vm_warnings(
    proactive_warnings: list[str] | None, admission_warnings: list[str]
) -> list[str]:
    merged = list(proactive_warnings or [])
    for msg in admission_warnings:
        if msg not in merged:
            merged.append(msg)
    return merged


def _kubevirt_admission_error(
    patch,
    exc: client.ApiException,
    *,
    proactive_warnings: list[str] | None = None,
) -> kopf.PermanentError:
    """Record admission failure on TroshkaVM status and stop reconciling."""
    admission = parse_admission_api_warnings(exc)
    summary = admission_api_error_summary(exc)
    _apply_vm_warnings(
        patch,
        _merge_vm_warnings(proactive_warnings, admission),
        message=summary,
        state="Error",
    )
    return kopf.PermanentError(summary)


def _mark_observed(patch, meta):
    """Record the reconciled spec generation on the CR status.

    The reconfigure waiter (_wait_kubevirt_vms_ready) treats a changed VM as
    settled once observedGeneration >= metadata.generation. Writing it at the end
    of every reconcile — including the no-op path — makes that wait deterministic
    instead of burning the full deadline when a reconcile changes nothing.
    """
    generation = meta.get("generation")
    if generation is not None:
        patch.status["observedGeneration"] = generation


@kopf.on.resume(CRD_GROUP, CRD_VERSION, "troshkavms")
async def vm_resume(meta, status, patch, **_):
    """Backfill observedGeneration for VMs reconciled before this field existed,
    so the reconfigure waiter has a signal immediately after an operator restart."""
    if status.get("observedGeneration") is None:
        _mark_observed(patch, meta)


@kopf.on.create(CRD_GROUP, CRD_VERSION, "troshkavms")
@managed_producer()
async def vm_create(meta, namespace, name, body, patch, **_):
    from helpers.namespaced_rbac import (
        ensure_managed_base_namespace_grants,
        preflight_external_base_namespace_grants,
    )

    preflight_external_base_namespace_grants(namespace)
    body = _ensure_cpu_host_model(body, namespace)
    spec = body["spec"]
    logger.info(f"Creating VM {name} in {namespace}")
    patch.status["state"] = "Creating"

    core_api = guard_client(client.CoreV1Api())
    custom_api = guard_client(client.CustomObjectsApi())

    # Ensure the provider SA can exec into this project's virt-launcher pods
    # (console/serial VM exec) — scoped SCC-use RoleBinding, idempotent.
    _ensure_provider_exec_rbac(namespace)
    ensure_managed_base_namespace_grants(namespace)

    s3_config = _get_s3_config_from_project(namespace)
    central_s3_config = _get_central_s3_config_from_project(namespace)

    disk_pvcs = await managed_await(_provision_disk_pvcs(
        spec,
        name,
        namespace,
        body,
        core_api,
        custom_api,
        s3_config,
        central_s3_config,
        patch,
    ))

    cdrom_pvc = await managed_await(_provision_cdrom(
        spec,
        name,
        namespace,
        body,
        core_api,
        custom_api,
        s3_config,
        central_s3_config,
    ))
    if cdrom_pvc:
        disk_pvcs["cdrom"] = cdrom_pvc

    # Recert (when recertEnabled) runs in the project handler after disks exist.
    # The KubeVirt VM is created Halted so recert keeps exclusive RWO access.

    cloudinit_secret_name = None
    ci_secret = build_cloudinit_secret(body)
    if ci_secret:
        ci_secret["metadata"]["ownerReferences"] = [owner_ref(body)]
        cloudinit_secret_name = ci_secret["metadata"]["name"]
        try:
            core_api.create_namespaced_secret(namespace=namespace, body=ci_secret)
        except client.ApiException as e:
            if e.status != 409:
                raise

    await managed_await(_run_guestfish_job(spec, name, namespace, body, disk_pvcs))

    _backfill_vm_nic_network_refs(body, custom_api, namespace, name)
    _raise_on_missing_network_refs(spec, patch)

    nad_refs = _resolve_nad_refs(custom_api, namespace)
    network_net_features = _resolve_network_net_features(custom_api, namespace)

    video_config_enabled = is_video_config_enabled(custom_api)
    proactive_warnings = collect_kubevirt_vm_warnings(
        spec, video_config_enabled=video_config_enabled
    )
    _apply_vm_warnings(patch, proactive_warnings)
    kv_vm = build_kubevirt_vm(
        body,
        disk_pvcs,
        nad_refs,
        cloudinit_secret_name,
        video_config_enabled=video_config_enabled,
        network_net_features=network_net_features,
    )
    kv_vm["metadata"]["ownerReferences"] = [owner_ref(body)]

    kv_vm_name = kv_vm["metadata"]["name"]
    existing_kv_name = body.get("status", {}).get("kubevirtVmName", "")
    verified_domain_uuid = await managed_await(_create_or_adopt_kubevirt_vm(
        custom_api,
        namespace,
        kv_vm,
        kv_vm_name,
        existing_kv_name,
        patch=patch,
        proactive_warnings=proactive_warnings,
        existing_domain_uuid=body.get("status", {}).get("domainUuid", ""),
    ))

    # Read back the KubeVirt VM's UID as the domain UUID (same pattern as
    # troshkad reading domain_uuid from virsh define)
    try:
        created_vm = {"metadata": {"uid": verified_domain_uuid}} if verified_domain_uuid else cast(
            dict,
            custom_api.get_namespaced_custom_object(
                group=_KUBEVIRT_API,
                version="v1",
                namespace=namespace,
                plural="virtualmachines",
                name=kv_vm_name,
            ),
        )
        domain_uuid = created_vm["metadata"]["uid"]
    except CheckpointHold:
        raise
    except Exception:
        domain_uuid = ""
    patch.status["domainUuid"] = domain_uuid
    if domain_uuid:
        patch.status["kubevirtVmName"] = kv_vm_name

    _setup_bmc(spec, namespace, core_api, custom_api)

    awaiting_recert = spec.get("recertEnabled", False)
    power_on = spec.get("powerOnAtDeploy", True) and not awaiting_recert
    patch.status["state"] = "Running" if power_on else "Stopped"
    patch.status["kubevirtVmName"] = kv_vm["metadata"]["name"]
    patch.status.pop("message", None)
    _mark_observed(patch, meta)
    logger.info(f"TroshkaVM {name} reconciled")


async def _clone_s3_disk(
    disk_id,
    pvc_name,
    disk,
    name,
    namespace,
    body,
    core_api,
    custom_api,
    s3_config,
    central_s3_config,
    patch,
):
    """Clone a single S3-backed disk to a PVC. Raises on failure."""
    s3_path, disk_s3, secret = _resolve_disk_s3(disk, s3_config, central_s3_config)
    if not s3_path:
        return False

    size_gb = disk.get("sizeGb", 20)
    golden_name = await _ensure_golden_pvc(
        custom_api,
        core_api,
        s3_path,
        size_gb,
        disk_s3,
        secret_name=secret,
        source_size_gb=disk.get("sourceSizeGb", 0),
    )
    clone_dv = build_clone_datavolume(
        pvc_name,
        namespace,
        golden_name,
        CACHE_NAMESPACE,
        size_gb,
        source_size_gb=_golden_requested_gb(core_api, golden_name),
    )
    clone_dv["metadata"]["ownerReferences"] = [owner_ref(body)]
    try:
        custom_api.create_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            body=clone_dv,
        )
    except client.ApiException as e:
        if e.status != 409:
            raise
    if not await _wait_for_datavolume(
        custom_api,
        pvc_name,
        namespace,
        owner_name=name,
        owner_namespace=namespace,
    ):
        patch.status["message"] = f"Disk clone retry for {short_disk_id(disk_id)}"
        raise kopf.TemporaryError(f"Disk clone {pvc_name} not ready", delay=60)
    return True


def _disk_needs_reprovision(custom_api, core_api, namespace, pvc_name):
    """True when a disk's backing volume is missing or terminally failed.

    Without this, an unchanged disk whose DataVolume clone died (e.g. an
    undersized clone stuck in CloneValidationFailed, or a DV deleted out of
    band) is never re-provisioned on reconcile, so the VM is left referencing a
    PVC that never appears and KubeVirt reports ErrorPvcNotFound — the VM can't
    power on. A bound PVC (import/clone done, or a blank disk) or a Succeeded
    DataVolume is healthy; an in-progress clone (pending) is left alone.
    """
    try:
        pvc = core_api.read_namespaced_persistent_volume_claim(
            name=pvc_name, namespace=namespace
        )
        if getattr(pvc.status, "phase", "") == "Bound":
            return False
    except client.ApiException as e:
        if e.status != 404:
            raise

    status = _check_datavolume_status(custom_api, pvc_name, namespace)
    return status in ("failed", "deleted")


def _create_blank_disk_pvc(core_api, namespace, pvc_name, size_gb, body):
    """Create a blank PVC for a disk, ignoring 409 conflicts."""
    pvc = build_blank_pvc(pvc_name, namespace, size_gb)
    pvc["metadata"]["ownerReferences"] = [owner_ref(body)]
    try:
        core_api.create_namespaced_persistent_volume_claim(
            namespace=namespace, body=pvc
        )
    except client.ApiException as e:
        if e.status != 409:
            raise


async def _provision_new_disks(
    new_disks,
    old_disks,
    name,
    namespace,
    body,
    core_api,
    custom_api,
    s3_config,
    central_s3_config,
    patch,
):
    """Provision PVCs for newly added disks, and re-provision existing disks whose
    backing volume is missing or terminally failed (self-heal ErrorPvcNotFound)."""
    disk_pvcs = {}
    for disk_id, disk in new_disks.items():
        pvc_name = vm_disk_pvc_name(name, disk_id)
        if disk_id in old_disks:
            if not _disk_needs_reprovision(custom_api, core_api, namespace, pvc_name):
                disk_pvcs[disk_id] = pvc_name
                continue
            # Stale/failed volume would strand the VM at ErrorPvcNotFound. Clear
            # the dead objects and fall through to re-provision from scratch.
            logger.warning(f"Disk {pvc_name} has no healthy volume — re-provisioning")
            _try_delete_datavolume(custom_api, namespace, pvc_name)
            _try_delete_pvc(core_api, namespace, pvc_name)

        cloned = await _clone_s3_disk(
            disk_id,
            pvc_name,
            disk,
            name,
            namespace,
            body,
            core_api,
            custom_api,
            s3_config,
            central_s3_config,
            patch,
        )

        if not cloned and disk.get("blank"):
            _create_blank_disk_pvc(
                core_api, namespace, pvc_name, disk.get("sizeGb", 20), body
            )

        disk_pvcs[disk_id] = pvc_name
    return disk_pvcs


def _try_delete_datavolume(custom_api, namespace, pvc_name):
    """Attempt to delete a DataVolume, ignoring 404."""
    try:
        custom_api.delete_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            name=pvc_name,
        )
    except client.ApiException as e:
        if e.status != 404:
            logger.warning(f"Failed to delete datavolumes/{pvc_name}: {e}")


def _try_delete_pvc(core_api, namespace, pvc_name):
    """Attempt to delete a PVC, ignoring 404."""
    try:
        core_api.delete_namespaced_persistent_volume_claim(
            name=pvc_name, namespace=namespace
        )
    except client.ApiException as e:
        if e.status != 404:
            logger.warning(f"Failed to delete persistentvolumeclaims/{pvc_name}: {e}")


def _delete_removed_disks(old_disks, new_disks, name, namespace, core_api, custom_api):
    """Delete PVCs and DataVolumes for disks that were removed."""
    removed = set(old_disks) - set(new_disks)
    for disk_id in removed:
        old_pvc = vm_disk_pvc_name(name, disk_id)
        _try_delete_datavolume(custom_api, namespace, old_pvc)
        _try_delete_pvc(core_api, namespace, old_pvc)


def _resize_existing_pvcs(old_disks, new_disks, name, namespace, core_api):
    """Expand PVCs when an existing disk's sizeGb grows."""
    expanded: list[tuple[str, int]] = []
    for disk_id, new_disk in new_disks.items():
        if disk_id not in old_disks:
            continue
        old_size = int(old_disks[disk_id].get("sizeGb", 20) or 20)
        new_size = int(new_disk.get("sizeGb", 20) or 20)
        if new_size <= old_size:
            continue

        pvc_name = vm_disk_pvc_name(name, disk_id)
        try:
            pvc = core_api.read_namespaced_persistent_volume_claim(
                name=pvc_name, namespace=namespace
            )
        except client.ApiException as e:
            if e.status == 404:
                logger.warning(f"PVC {pvc_name} not found for disk resize")
            else:
                raise
            continue

        current_qty = pvc.spec.resources.requests.get("storage", "0Gi")
        current_gi = storage_quantity_gi(current_qty)
        if new_size <= current_gi:
            continue

        core_api.patch_namespaced_persistent_volume_claim(
            name=pvc_name,
            namespace=namespace,
            body={
                "spec": {
                    "resources": {"requests": {"storage": f"{new_size}Gi"}},
                }
            },
        )
        logger.info(f"Expanded PVC {pvc_name} from {current_qty} to {new_size}Gi")
        expanded.append((pvc_name, new_size))
    return expanded


async def _wait_for_pvc_expansion(
    core_api, namespace, pvc_name, target_gi, timeout_secs=120
):
    """Wait until PVC status capacity reflects the requested expansion."""
    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        pvc = core_api.read_namespaced_persistent_volume_claim(
            name=pvc_name, namespace=namespace
        )
        status_qty = ""
        if pvc.status and pvc.status.capacity:
            status_qty = pvc.status.capacity.get("storage", "")
        if storage_quantity_gi(status_qty) >= target_gi:
            return True
        await asyncio.sleep(2)
    logger.warning(
        f"PVC {pvc_name} expansion to {target_gi}Gi not confirmed after {timeout_secs}s"
    )
    return False


async def _stop_kubevirt_vm(custom_api, namespace, kv_name):
    """Stop a KubeVirt VM and wait for the VMI to terminate."""
    try:
        set_kubevirt_vm_power(custom_api, namespace, kv_name, running=False)
    except client.ApiException as error:
        # A checkpoint retry can resume after VM deletion. Any surviving VMI
        # must still be observed absent before reconciliation can continue.
        if error.status != 404:
            raise
    for _ in range(60):
        try:
            custom_api.get_namespaced_custom_object(
                group=_KUBEVIRT_API,
                version="v1",
                namespace=namespace,
                plural="virtualmachineinstances",
                name=kv_name,
            )
            await asyncio.sleep(2)
        except client.ApiException as e:
            if e.status == 404:
                logger.info(f"VM {kv_name} stopped for reconfigure")
                return
            raise
    raise TimeoutError(f"VMI {kv_name} still present after 120s; reconfigure held")


def _upsert_cloudinit_secret(body, namespace, core_api):
    """Create or replace the cloud-init secret. Returns the secret name or None."""
    ci_secret = build_cloudinit_secret(body)
    if not ci_secret:
        return None
    ci_secret["metadata"]["ownerReferences"] = [owner_ref(body)]
    secret_name = ci_secret["metadata"]["name"]
    try:
        core_api.replace_namespaced_secret(
            name=secret_name, namespace=namespace, body=ci_secret
        )
    except client.ApiException as e:
        if e.status == 404:
            core_api.create_namespaced_secret(namespace=namespace, body=ci_secret)
        elif e.status != 409:
            raise
    return secret_name


async def _reconcile_disks(
    old_spec, new_spec, name, namespace, body, core_api, custom_api, patch
):
    """Handle disk provisioning and removal for a VM update. Returns disk_pvcs dict."""
    old_disks = {d.get("id", ""): d for d in old_spec.get("disks", [])}
    new_disks = {d.get("id", ""): d for d in new_spec.get("disks", [])}

    s3_config = _get_s3_config_from_project(namespace)
    central_s3_config = _get_central_s3_config_from_project(namespace)

    disk_pvcs = await _provision_new_disks(
        new_disks,
        old_disks,
        name,
        namespace,
        body,
        core_api,
        custom_api,
        s3_config,
        central_s3_config,
        patch,
    )
    expanded_pvcs = _resize_existing_pvcs(
        old_disks, new_disks, name, namespace, core_api
    )
    for pvc_name, new_size in expanded_pvcs:
        await _wait_for_pvc_expansion(core_api, namespace, pvc_name, new_size)
    _delete_removed_disks(old_disks, new_disks, name, namespace, core_api, custom_api)
    return disk_pvcs


@kopf.on.update(CRD_GROUP, CRD_VERSION, "troshkavms")
@managed_producer()
async def vm_update(
    spec, old, new, diff, status, meta, namespace, name, body, patch, **_
):
    """Reconcile TroshkaVM spec changes by rebuilding the KubeVirt VM."""
    old_spec = (old or {}).get("spec", {})
    new_spec = (new or {}).get("spec", {})
    if old_spec == new_spec:
        _mark_observed(patch, meta)
        return

    body = _ensure_cpu_host_model(body, namespace)
    new_spec = body["spec"]

    kv_name = status.get("kubevirtVmName", f"troshka-{name}")
    logger.info(f"TroshkaVM {name} updated — reconciling KubeVirt VM {kv_name}")
    patch.status["state"] = "Reconfiguring"

    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())

    await managed_await(_stop_kubevirt_vm(custom_api, namespace, kv_name))

    disk_pvcs = await managed_await(_reconcile_disks(
        old_spec,
        new_spec,
        name,
        namespace,
        body,
        core_api,
        custom_api,
        patch,
    ))

    await managed_await(_delete_and_wait_for_kubevirt_vm(custom_api, namespace, kv_name))

    nad_refs = _resolve_nad_refs(custom_api, namespace)
    cloudinit_secret_name = _upsert_cloudinit_secret(body, namespace, core_api)

    _backfill_vm_nic_network_refs(body, custom_api, namespace, name)
    _raise_on_missing_network_refs(new_spec, patch)

    # Rebuild and create KubeVirt VM with new spec
    network_net_features = _resolve_network_net_features(custom_api, namespace)
    video_config_enabled = is_video_config_enabled(custom_api)
    proactive_warnings = collect_kubevirt_vm_warnings(
        new_spec, video_config_enabled=video_config_enabled
    )
    _apply_vm_warnings(patch, proactive_warnings)
    kv_vm = build_kubevirt_vm(
        body,
        disk_pvcs,
        nad_refs,
        cloudinit_secret_name,
        video_config_enabled=video_config_enabled,
        network_net_features=network_net_features,
    )
    kv_vm["metadata"]["ownerReferences"] = [owner_ref(body)]
    try:
        custom_api.create_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            body=kv_vm,
        )
        logger.info(f"Recreated KubeVirt VM {kv_name} with updated spec")
    except client.ApiException as e:
        if e.status == 409:
            logger.info(f"KubeVirt VM {kv_name} already exists after reconfigure")
        elif e.status in (400, 422):
            raise _kubevirt_admission_error(
                patch, e, proactive_warnings=proactive_warnings
            ) from e
        else:
            raise

    try:
        recreated_vm = cast(
            dict,
            custom_api.get_namespaced_custom_object(
                group=_KUBEVIRT_API,
                version="v1",
                namespace=namespace,
                plural="virtualmachines",
                name=kv_name,
            ),
        )
        domain_uuid = recreated_vm["metadata"]["uid"]
    except CheckpointHold:
        raise
    except Exception:
        domain_uuid = status.get("domainUuid", "")
    patch.status["domainUuid"] = domain_uuid

    _setup_bmc(new_spec, namespace, core_api, custom_api)

    power_on = new_spec.get("powerOnAtDeploy", True)
    patch.status["state"] = "Running" if power_on else "Stopped"
    patch.status["kubevirtVmName"] = kv_vm["metadata"]["name"]
    patch.status.pop("message", None)
    _mark_observed(patch, meta)
    logger.info(f"TroshkaVM {name} reconfigure complete")


def _delete_kubevirt_vm(custom_api, namespace, kv_name):
    """Delete the KubeVirt VM resource."""
    try:
        custom_api.delete_namespaced_custom_object(
            group=_KUBEVIRT_API,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            name=kv_name,
        )
        logger.info(f"Deleted KubeVirt VM {kv_name}")
    except client.ApiException as e:
        if e.status != 404:
            logger.warning(f"Failed to delete KubeVirt VM {kv_name}: {e}")


def _delete_datavolume(custom_api, namespace, pvc_name):
    """Delete a CDI DataVolume."""
    try:
        custom_api.delete_namespaced_custom_object(
            group=_CDI_API,
            version="v1beta1",
            namespace=namespace,
            plural="datavolumes",
            name=pvc_name,
        )
    except client.ApiException as e:
        if e.status != 404:
            logger.warning(f"Failed to delete datavolume/{pvc_name}: {e}")


def _delete_pvc(core_api, namespace, pvc_name):
    """Delete a PersistentVolumeClaim."""
    try:
        core_api.delete_namespaced_persistent_volume_claim(
            name=pvc_name, namespace=namespace
        )
    except client.ApiException as e:
        if e.status != 404:
            logger.warning(f"Failed to delete PVC/{pvc_name}: {e}")


def _delete_disk_resources(spec, name, custom_api, core_api, namespace):
    """Delete all disk DataVolumes and PVCs."""
    for disk in spec.get("disks", []):
        disk_id = disk.get("id", "")
        pvc_name = vm_disk_pvc_name(name, disk_id)
        _delete_datavolume(custom_api, namespace, pvc_name)
        _delete_pvc(core_api, namespace, pvc_name)


def _delete_cdrom_if_present(spec, name, core_api, namespace):
    """Delete CDROM PVC if configured."""
    if not spec.get("cdrom", {}).get("s3Path"):
        return
    cdrom_pvc = f"{name}-cdrom"
    _delete_pvc(core_api, namespace, cdrom_pvc)


def _delete_cloudinit_secret(name, core_api, namespace):
    """Delete cloud-init secret."""
    ci_secret_name = f"cloudinit-{name}"
    try:
        core_api.delete_namespaced_secret(name=ci_secret_name, namespace=namespace)
    except client.ApiException as e:
        if e.status != 404:
            logger.warning(f"Failed to delete cloud-init secret {ci_secret_name}: {e}")


@kopf.on.delete(CRD_GROUP, CRD_VERSION, "troshkavms")
async def vm_delete(spec, status, meta, namespace, name, **_):
    from helpers.managed_power import PowerClient, cleanup_child
    from helpers.native_namespace_cleanup import finish_external

    if finish_external(PowerClient(), namespace, "TroshkaVM"):
        return
    from helpers.native_origin_checkpoint import finalizer

    if cleanup_child(PowerClient(), meta, namespace):
        return
    logger.info(f"TroshkaVM {name} deleting — cleaning up KubeVirt resources")
    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())

    kv_name = status.get("kubevirtVmName", f"troshka-{name}")
    with finalizer(meta, namespace, spec):
        _delete_kubevirt_vm(custom_api, namespace, kv_name)
        _delete_disk_resources(spec, name, custom_api, core_api, namespace)
        _delete_cdrom_if_present(spec, name, core_api, namespace)
        _delete_cloudinit_secret(name, core_api, namespace)
