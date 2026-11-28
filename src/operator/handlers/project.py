import asyncio
import json
import logging
import time
from typing import Any, cast

import kopf
from helpers import native_snapshot_workflow as snapshot_workflow
from helpers.bmc import (
    BMC_SIGNATURE_ANNOTATION,
    bmc_signature,
    build_bmc_deployment,
)
from helpers.k8s import (
    CRD_GROUP,
    CRD_VERSION,
    build_exec_deployment,
    build_gateway_deployment,
    ensure_kubemacpool_opt_out,
    owner_ref,
    vm_disk_pvc_name,
)
from helpers.kubevirt import build_blank_pvc, set_kubevirt_vm_power
from helpers.managed_power import checked_await as managed_await
from helpers.managed_power import producer as managed_producer
from helpers.native_origin_checkpoint import (
    CheckpointHold,
    guard_client,
    participating,
    propagate_hold,
)
from helpers.native_snapshot_producer import unique_names
from helpers.stuck_pod_heal import heal_stuck_project_pods
from helpers.topology import (
    build_static_leases,
    collect_container_disk_mounts,
    container_disk_pvc_name,
    container_start_delay,
    enrich_container_nics,
    enrich_showroom_infra_networks,
    extract_ceph_cluster,
    extract_containers,
    extract_networks,
    extract_vms,
    resolve_nic_networks,
    resolve_vm_disks,
)
from helpers.topology import (
    build_vm_cr as _build_vm_cr,
)
from kubernetes import client
from kubernetes.client.exceptions import ApiException

logger = logging.getLogger(__name__)

_KUBEVIRT_GROUP = "kubevirt.io"
_SNAPSHOT_GROUP = "snapshot.storage.k8s.io"
_SECURITY_GROUP = "security.openshift.io"
_DEFAULT_SUBNET = "10.0.0.0/24"  # NOSONAR
_ROUTE_API = "route.openshift.io"
_CDI_API_GROUP = "cdi.kubevirt.io"


def _cleanup_legacy_pod(core_api, namespace, pod_name):
    """Delete a standalone Pod if it exists (migration from Pod to Deployment)."""
    try:
        pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
        owners = getattr(pod.metadata, "owner_references", None) or []
        if not any(o.kind == "ReplicaSet" for o in owners):
            core_api.delete_namespaced_pod(name=pod_name, namespace=namespace)
            logger.info(f"Deleted legacy standalone Pod {pod_name}")
    except ApiException as e:
        if e.status != 404:
            raise


async def _ensure_deployment_gone(apps_api, namespace, dep_name, max_wait=30):
    """Force-delete a deployment and wait for it to be fully gone."""
    try:
        apps_api.delete_namespaced_deployment(
            name=dep_name,
            namespace=namespace,
        )
    except ApiException as e:
        if e.status == 404:
            return
        raise

    try:
        async with asyncio.timeout(max_wait):
            while True:
                try:
                    apps_api.read_namespaced_deployment(
                        name=dep_name, namespace=namespace
                    )
                    await asyncio.sleep(1)
                except ApiException as e:
                    if e.status == 404:
                        return
                    raise
    except TimeoutError:
        logger.warning(f"Deployment {dep_name} not fully gone after {max_wait}s")


def _cleanup_recert_job(core_api, batch_api, namespace, job_name):
    try:
        pod_list = core_api.list_namespaced_pod(
            namespace=namespace, label_selector=f"job-name={job_name}"
        )
        for pod in pod_list.items or []:
            try:
                core_api.delete_namespaced_pod(
                    name=pod.metadata.name, namespace=namespace
                )
            except CheckpointHold:
                raise
            except Exception:
                pass
    except CheckpointHold:
        raise
    except Exception:
        pass
    try:
        batch_api.delete_namespaced_job(
            name=job_name, namespace=namespace, propagation_policy="Background"
        )
    except CheckpointHold:
        raise
    except Exception:
        pass


def _extract_kubeconfig_secret(
    core_api, namespace, job_name, project_name, vm_name=None
) -> str | None:
    """Read kubeconfig from recert Job logs and create Secret(s).

    Creates ocp-kubeconfig (default) and ocp-kubeconfig-{vm_name} if vm_name given.
    Returns None on success, or an error message string on failure.
    """
    import base64 as _b64
    import re

    try:
        pods = getattr(
            core_api.list_namespaced_pod(
                namespace, label_selector=f"job-name={job_name}"
            ),
            "items",
            [],
        )
        if not pods:
            return f"No pods found for recert job {job_name}"
        logs = core_api.read_namespaced_pod_log(
            name=pods[0].metadata.name,
            namespace=namespace,
            tail_lines=100,
        )
        logs_str = logs if isinstance(logs, str) else str(logs or "")
        logs_str = logs_str.replace("\\n", "\n")
        m = re.search(r"KUBECONFIG_B64_BEGIN\s+(\S+)\s+KUBECONFIG_B64_END", logs_str)
        if not m:
            return "No kubeconfig marker found in recert job logs"
        kc_data = m.group(1).strip()
        _b64.b64decode(kc_data)

        secret_names = ["ocp-kubeconfig"]
        if vm_name:
            secret_names.append(f"ocp-kubeconfig-{vm_name}")
        for secret_name in secret_names:
            secret_body = {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": secret_name, "namespace": namespace},
                "data": {"config": kc_data},
            }
            try:
                core_api.create_namespaced_secret(namespace=namespace, body=secret_body)
                logger.info(
                    f"Created kubeconfig Secret {secret_name} for {project_name}"
                )
            except ApiException as e:
                if e.status == 409:
                    core_api.replace_namespaced_secret(
                        name=secret_name, namespace=namespace, body=secret_body
                    )
                else:
                    return f"Failed to create kubeconfig secret: {e}"
    except CheckpointHold:
        raise
    except Exception as e:
        return f"Failed to extract kubeconfig: {e}"
    return None


CAPTURE_ANNOTATION = "troshka.redhat.com/capture-request"
FILE_PULL_ANNOTATION = "troshka.redhat.com/file-pull-request"


async def _stop_all_vms(custom_api, namespace):
    """Stop all KubeVirt VMs and wait for VMIs to be gone (max 120s)."""
    vms = cast(
        dict[str, Any],
        custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkavms",
        ),
    )
    for vm_item in vms.get("items", []):
        kv_name = vm_item.get("status", {}).get(
            "kubevirtVmName", f"troshka-{vm_item['metadata']['name']}"
        )
        set_kubevirt_vm_power(custom_api, namespace, kv_name, running=False)

    for _ in range(40):
        vmis = cast(
            dict[str, Any],
            custom_api.list_namespaced_custom_object(
                group=_KUBEVIRT_GROUP,
                version="v1",
                namespace=namespace,
                plural="virtualmachineinstances",
            ),
        )
        if not isinstance(vmis.get("items"), list):
            raise RuntimeError(f"Unable to verify VMI absence in {namespace}")
        if not vmis["items"]:
            return
        await asyncio.sleep(3)
    raise TimeoutError(f"VMIs still present in {namespace} after 120s; capture held")


async def _wait_volume_snapshot_ready(
    custom_api, namespace: str, snap_name: str, size_gb: int
) -> int:
    restore_size_gi = size_gb
    for _ in range(60):
        try:
            vs = cast(
                dict[str, Any],
                custom_api.get_namespaced_custom_object(
                    group=_SNAPSHOT_GROUP,
                    version="v1",
                    namespace=namespace,
                    plural="volumesnapshots",
                    name=snap_name,
                ),
            )
            if vs.get("status", {}).get("readyToUse"):
                rs = vs.get("status", {}).get("restoreSize", "")
                if rs.endswith("Gi"):
                    restore_size_gi = max(size_gb, int(rs[:-2]))
                return restore_size_gi
        except CheckpointHold:
            raise
        except Exception:
            pass
        await asyncio.sleep(5)
    from helpers.native_origin_checkpoint import participating

    if participating():
        raise CheckpointHold("origin_snapshot_readiness_unresolved")
    return restore_size_gi


def _create_namespaced_pvc(core_api, namespace: str, body: dict) -> None:
    try:
        core_api.create_namespaced_persistent_volume_claim(
            namespace=namespace, body=body
        )
    except ApiException as e:
        if e.status != 409:
            raise


def _kubevirt_vmi_fs_action(vmi_name, namespace, action):
    """PUT a KubeVirt freeze/unfreeze subresource for a running VMI. Raises on
    failure (caller decides whether that is fatal)."""
    api = client.ApiClient()
    path = (
        f"/apis/subresources.kubevirt.io/v1/namespaces/{namespace}"
        f"/virtualmachineinstances/{vmi_name}/{action}"
    )
    api.call_api(
        path,
        "PUT",
        header_params={"Content-Type": "application/json"},
        body={},
        auth_settings=["BearerToken"],
        _preload_content=False,
    )


def _freeze_vmi(vmi_name, namespace, attempts=3):
    """Freeze a running VMI's guest filesystems via the KubeVirt freeze
    subresource, retrying transient failures (agent busy under load). Returns
    True if frozen.

    Parity with troshkad's ``_freeze_domain_fs``: an unfrozen snapshot of a
    running VM captures a torn/crash-inconsistent filesystem (XFS 'Structure
    needs cleaning' on restore). Best effort — a stopped VMI (offline capture)
    or a missing agent yields False and the snapshot proceeds crash-consistent
    (caught downstream by the export-side validation gate)."""
    last = None
    for i in range(attempts):
        try:
            _kubevirt_vmi_fs_action(vmi_name, namespace, "freeze")
            if i:
                logger.info(f"Guest FS frozen for VMI {vmi_name} (attempt {i + 1})")
            return True
        except CheckpointHold:
            raise
        except Exception as e:
            last = e
        if i < attempts - 1:
            time.sleep(2)
    logger.warning(
        f"Could not freeze guest FS for VMI {vmi_name} after {attempts} attempts "
        f"({last}) — snapshot will be crash-consistent"
    )
    return False


def _thaw_vmi(vmi_name, namespace):
    """Thaw (unfreeze) a VMI's guest filesystems — best effort; never leave a
    production VM frozen."""
    try:
        _kubevirt_vmi_fs_action(vmi_name, namespace, "unfreeze")
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Could not thaw guest FS for VMI {vmi_name}: {e}")


async def _snapshot_and_export_disk(
    disk_info, s3_config, custom_api, core_api, batch_api, namespace, name
):
    """Snapshot a single disk PVC, create temp PVC + scratch PVC, launch export job."""
    from helpers.patterns import (
        build_export_job,
        build_scratch_pvc,
        build_temp_pvc_from_snapshot,
        build_volume_snapshot,
    )

    pvc_name = disk_info["pvcName"]
    disk_id = disk_info["diskId"][:8]
    vm_name = disk_info["vmName"]
    s3_key = disk_info["s3Key"]
    size_gb = disk_info.get("sizeGb", 50)
    disk_label = disk_info.get("diskLabel", f"{vm_name}-{disk_id}")
    vm_label = disk_info.get("vmLabel", vm_name)

    snap_name = f"snap-{vm_name}-{disk_id}"
    temp_pvc_name = f"export-{vm_name}-{disk_id}"
    scratch_pvc_name = f"scratch-{vm_name}-{disk_id}"
    job_name = f"{vm_name}-{disk_id}"
    snap_name, temp_pvc_name, job_name = unique_names(snap_name, temp_pvc_name, job_name)
    if participating():
        scratch_pvc_name = f"scratch-{job_name}"

    _patch_cr_status(
        custom_api,
        namespace,
        name,
        {
            "captureProgress": f"Snapshotting {vm_label}/{disk_label}",
        },
    )
    logger.info(f"Capture {name}: snapshotting PVC {pvc_name}")

    # Freeze the guest FS before the point-in-time snapshot (thawed once the
    # snapshot is ready) so a running VM's rootfs is captured consistently.
    # Offline capture (VM already stopped) freezes as a no-op.
    frozen = _freeze_vmi(vm_name, namespace)
    try:
        snapshot = build_volume_snapshot(snap_name, namespace, pvc_name)
        try:
            custom_api.create_namespaced_custom_object(
                group=_SNAPSHOT_GROUP,
                version="v1",
                namespace=namespace,
                plural="volumesnapshots",
                body=snapshot,
            )
        except ApiException as e:
            if e.status != 409:
                raise

        # Poll until snapshot is ready (max 5 min)
        restore_size_gi = await _wait_volume_snapshot_ready(
            custom_api, namespace, snap_name, size_gb
        )
    finally:
        if frozen:
            _thaw_vmi(vm_name, namespace)

    temp_pvc = build_temp_pvc_from_snapshot(
        temp_pvc_name, namespace, snap_name, restore_size_gi
    )
    _create_namespaced_pvc(core_api, namespace, temp_pvc)

    scratch = build_scratch_pvc(
        scratch_pvc_name, namespace, max(size_gb + 10, int(size_gb * 1.2))
    )
    _create_namespaced_pvc(core_api, namespace, scratch)

    export_job = build_export_job(
        job_name,
        namespace,
        temp_pvc_name,
        s3_key,
        s3_config,
        size_gb,
    )
    deadline = export_job.pop("_deadline", 3600)
    export_job.pop("_scratchPvcName", None)
    try:
        batch_api.create_namespaced_job(namespace=namespace, body=export_job)
    except ApiException as e:
        if e.status != 409:
            raise

    return {
        "jobName": f"export-{job_name}",
        "snapName": snap_name,
        "tempPvcName": temp_pvc_name,
        "scratchPvcName": scratch_pvc_name,
        "diskId": disk_info["diskId"],
        "vmId": disk_info.get("vmId", ""),
        "s3Key": s3_key,
        "format": disk_info.get("format", "qcow2"),
        "virtualSizeBytes": size_gb * 1073741824,
        "deadline": deadline,
        "displayName": f"{vm_label}/{disk_label}",
    }


async def _snapshot_and_export_ceph_device(
    device_info, s3_config, custom_api, core_api, batch_api, namespace, name
):
    """Snapshot a single Ceph mon/OSD PVC, restore to a temp PVC, and launch an
    export Job to S3.

    Unlike ``_snapshot_and_export_disk`` there is no KubeVirt guest-FS freeze
    here — Ceph-level consistency (osd flags, flush, mon/OSD scale-down) is
    ``helpers.ceph_freeze``'s job, orchestrated by the caller of this capture
    request (see module docstring note on Task 6/8 handoff) — this function
    only owns the snapshot -> temp PVC -> convert -> upload pipeline.
    """
    from helpers.patterns import (
        build_ceph_device_export_job,
        build_scratch_pvc,
        build_temp_pvc_from_snapshot,
        build_volume_snapshot,
    )

    pvc_name = device_info["pvcName"]
    kind = device_info["kind"]
    index = int(device_info.get("index", 0))
    pattern_disk_id = device_info.get("patternDiskId") or f"ceph-{kind}-{index}"
    s3_key = device_info["s3Key"]
    size_gb = int(device_info.get("sizeGb") or 1) or 1
    block_device = kind == "ceph-osd"

    snap_name = f"ceph-snap-{kind}-{index}"
    temp_pvc_name = f"ceph-export-{kind}-{index}"
    job_name = f"ceph-{kind}-{index}"
    snap_name, temp_pvc_name, job_name = unique_names(snap_name, temp_pvc_name, job_name)
    # Must match helpers.patterns.build_ceph_device_export_job scratch naming
    # (``scratch-{job_name}``). A prior ``ceph-scratch-…`` prefix left Jobs
    # Pending on missing PVCs.
    scratch_pvc_name = f"scratch-{job_name}"

    _patch_cr_status(
        custom_api,
        namespace,
        name,
        {"captureProgress": f"Snapshotting ceph {kind} {index}"},
    )
    logger.info(f"Capture {name}: snapshotting ceph PVC {pvc_name} ({kind} {index})")

    snapshot = build_volume_snapshot(snap_name, namespace, pvc_name)
    try:
        custom_api.create_namespaced_custom_object(
            group=_SNAPSHOT_GROUP,
            version="v1",
            namespace=namespace,
            plural="volumesnapshots",
            body=snapshot,
        )
    except ApiException as e:
        if e.status != 409:
            raise

    restore_size_gi = await _wait_volume_snapshot_ready(
        custom_api, namespace, snap_name, size_gb
    )

    temp_pvc = build_temp_pvc_from_snapshot(
        temp_pvc_name,
        namespace,
        snap_name,
        restore_size_gi,
        volume_mode="Block" if block_device else None,
    )
    _create_namespaced_pvc(core_api, namespace, temp_pvc)

    scratch = build_scratch_pvc(
        scratch_pvc_name, namespace, max(size_gb + 10, int(size_gb * 1.2), 5)
    )
    _create_namespaced_pvc(core_api, namespace, scratch)

    export_job = build_ceph_device_export_job(
        job_name,
        namespace,
        temp_pvc_name,
        s3_key,
        s3_config,
        size_gb,
        block_device=block_device,
    )
    deadline = export_job.pop("_deadline", 3600)
    export_job.pop("_scratchPvcName", None)
    try:
        batch_api.create_namespaced_job(namespace=namespace, body=export_job)
    except ApiException as e:
        if e.status != 409:
            raise

    return {
        "jobName": f"export-{job_name}",
        "snapName": snap_name,
        "tempPvcName": temp_pvc_name,
        "scratchPvcName": scratch_pvc_name,
        "diskId": pattern_disk_id,
        "vmId": "",
        "s3Key": s3_key,
        "format": "qcow2" if block_device else "tar.gz",
        "virtualSizeBytes": size_gb * 1073741824,
        "deadline": deadline,
        "displayName": f"{kind}-{index}",
        "cephKind": kind,
        "cephIndex": index,
    }


def _ceph_device_progress_key(kind: str, index: int) -> tuple[str, int]:
    return (kind, int(index))


def _ceph_capture_disk_rows(
    ceph_devices: list, created_jobs: list, disk_statuses: dict, device_phase: dict
) -> list[dict]:
    """Build patterns-page ``captureDisks`` rows for the Ceph capture phase."""
    job_by_key = {
        _ceph_device_progress_key(ej["cephKind"], ej["cephIndex"]): ej
        for ej in created_jobs
    }
    rows: list[dict] = []
    for device in ceph_devices:
        kind = device["kind"]
        index = int(device.get("index", 0))
        key = _ceph_device_progress_key(kind, index)
        ej = job_by_key.get(key)
        if ej:
            status = disk_statuses.get(ej["jobName"], "starting")
        else:
            status = device_phase.get(key, "pending")
        rows.append({"name": f"{kind}-{index}", "status": status})
    return rows


def _patch_ceph_capture_progress(
    custom_api, namespace, name, ceph_devices, created_jobs, disk_statuses, device_phase
):
    rows = _ceph_capture_disk_rows(
        ceph_devices, created_jobs, disk_statuses, device_phase
    )
    done = sum(1 for row in rows if row["status"] == "done")
    _patch_cr_status(
        custom_api,
        namespace,
        name,
        {
            "captureProgress": f"Capturing project Ceph ({done}/{len(rows)})",
            "captureDisks": rows,
        },
    )


async def _await_ceph_export_job(
    batch_api,
    ej,
    namespace,
    custom_api,
    cr_name,
    core_api,
    disk_statuses,
    *,
    ceph_devices=None,
    created_jobs=None,
    device_phase=None,
):
    """Poll a single Ceph device export Job to completion.

    Mirrors ``_poll_export_jobs`` but scoped to one job, so the concurrency
    semaphore in ``_capture_ceph_devices`` can guard the *entire* per-device
    snapshot->export pipeline (not just the launch step). Returns None on
    success, or an error string on failure/timeout.
    """
    max_wait = ej.get("deadline", 3600) + 120
    iterations = max_wait // 10
    for _ in range(iterations):
        done, err = _export_job_poll_result(
            batch_api, ej, namespace, custom_api, cr_name, core_api, disk_statuses
        )
        if err:
            return err
        if (
            ceph_devices is not None
            and created_jobs is not None
            and device_phase is not None
        ):
            _patch_ceph_capture_progress(
                custom_api,
                namespace,
                cr_name,
                ceph_devices,
                created_jobs,
                disk_statuses,
                device_phase,
            )
        if done:
            return None
        await asyncio.sleep(10)
    return f"Ceph export {ej['jobName']} timed out after {max_wait}s"


async def _run_ceph_device_pipeline(
    device_info,
    s3_config,
    custom_api,
    core_api,
    batch_api,
    namespace,
    name,
    semaphore,
    disk_statuses,
    created_jobs,
    ceph_devices,
    device_phase,
):
    """Run one Ceph device's full snapshot->export pipeline under the
    concurrency semaphore. The job descriptor is appended to ``created_jobs``
    as soon as the export Job launches, so cleanup can find (and remove) it
    even if the job later fails or times out."""
    kind = device_info["kind"]
    index = int(device_info.get("index", 0))
    key = _ceph_device_progress_key(kind, index)
    async with semaphore:
        device_phase[key] = "snapshotting"
        _patch_ceph_capture_progress(
            custom_api,
            namespace,
            name,
            ceph_devices,
            created_jobs,
            disk_statuses,
            device_phase,
        )
        ej = await _snapshot_and_export_ceph_device(
            device_info, s3_config, custom_api, core_api, batch_api, namespace, name
        )
        created_jobs.append(ej)
        disk_statuses[ej["jobName"]] = "starting"
        device_phase.pop(key, None)
        _patch_ceph_capture_progress(
            custom_api,
            namespace,
            name,
            ceph_devices,
            created_jobs,
            disk_statuses,
            device_phase,
        )
        err = await _await_ceph_export_job(
            batch_api,
            ej,
            namespace,
            custom_api,
            name,
            core_api,
            disk_statuses,
            ceph_devices=ceph_devices,
            created_jobs=created_jobs,
            device_phase=device_phase,
        )
        if err:
            raise RuntimeError(err)
        return ej


async def _capture_ceph_devices(
    ceph_devices, s3_config, custom_api, core_api, batch_api, namespace, name
):
    """Snapshot+export all Ceph mon/OSD devices in parallel, bounded by
    ``CEPH_CAPTURE_CONCURRENCY`` (min(len(devices), 4)).

    Any device failure fails the whole Ceph capture: on error every device's
    snapshot/temp PVC/scratch PVC/export Job created so far (successful or
    not) is cleaned up and no Ceph disks are returned — no partial commit.
    """
    from helpers.patterns import CEPH_CAPTURE_CONCURRENCY

    if not ceph_devices:
        return []
    if snapshot_workflow.resume("ceph"):
        root, _, _ = snapshot_workflow._context()
        if snapshot_workflow.outcome("ceph") != "complete":
            _patch_cr_status(custom_api, namespace, name, {"phase": "CaptureError"})
            raise RuntimeError("Previously failed Ceph capture")
        return root.get("status", {}).get("capturedCephDisks", [])

    concurrency = min(len(ceph_devices), CEPH_CAPTURE_CONCURRENCY)
    semaphore = asyncio.Semaphore(concurrency)
    disk_statuses: dict[str, str] = {}
    created_jobs: list[dict] = []
    device_phase = {
        _ceph_device_progress_key(d["kind"], int(d.get("index", 0))): "pending"
        for d in ceph_devices
    }

    _patch_ceph_capture_progress(
        custom_api,
        namespace,
        name,
        ceph_devices,
        created_jobs,
        disk_statuses,
        device_phase,
    )

    tasks = [
        asyncio.create_task(
            _run_ceph_device_pipeline(
                device,
                s3_config,
                custom_api,
                core_api,
                batch_api,
                namespace,
                name,
                semaphore,
                disk_statuses,
                created_jobs,
                ceph_devices,
                device_phase,
            )
        )
        for device in ceph_devices
    ]
    from helpers.native_origin_drain import tracked_await

    results = await tracked_await(asyncio.gather(*tasks, return_exceptions=True))
    errors = [r for r in results if isinstance(r, Exception)]

    if errors:
        for error in errors:
            propagate_hold(error)
        logger.error(f"Ceph device capture failed for {name}: {errors[0]}")
        if participating():
            _patch_cr_status(custom_api, namespace, name, {"phase": "CaptureError"})
            created_jobs = snapshot_workflow.recorded_resources()
            snapshot_workflow.begin("ceph", created_jobs, outcome="failed")
        _cleanup_capture_resources(
            core_api, custom_api, batch_api, created_jobs, namespace
        )
        _patch_cr_status(
            custom_api,
            namespace,
            name,
            {
                "phase": "CaptureError",
                "captureError": f"Ceph device capture failed: {errors[0]}",
            },
        )
        raise RuntimeError(str(errors[0]))

    _read_export_sizes(core_api, created_jobs, namespace)

    captured = [
        {
            "patternDiskId": ej["diskId"],
            "kind": ej["cephKind"],
            "index": ej["cephIndex"],
            "s3Key": ej["s3Key"],
            "format": ej["format"],
            "sizeBytes": ej.get("sizeBytes", 0),
            "virtualSizeBytes": ej["virtualSizeBytes"],
        }
        for ej in created_jobs
    ]

    if participating():
        _patch_cr_status(custom_api, namespace, name, {"capturedCephDisks": captured})
        snapshot_workflow.begin("ceph", created_jobs)
    _cleanup_capture_resources(core_api, custom_api, batch_api, created_jobs, namespace)
    logger.info(f"Ceph device capture complete for {name}: {len(captured)} device(s)")
    return captured


async def _run_ceph_capture_phase(
    ceph_devices, s3_config, custom_api, core_api, batch_api, namespace, name, patch
):
    """Run the Ceph mon/OSD capture phase, if any devices were requested.

    Returns True if the caller should continue on to VM disk capture, or
    False if the whole capture request should abort (annotation already
    cleared and CR status already marked CaptureError).
    """
    if not ceph_devices:
        return True
    try:
        captured_ceph_disks = await _capture_ceph_devices(
            ceph_devices, s3_config, custom_api, core_api, batch_api, namespace, name
        )
    except CheckpointHold:
        raise
    except Exception:
        logger.exception("Ceph capture phase aborted for %s", name)
        _clear_capture_annotation(custom_api, namespace, name)
        return False
    patch.status["capturedCephDisks"] = captured_ceph_disks
    _patch_cr_status(
        custom_api, namespace, name, {"capturedCephDisks": captured_ceph_disks}
    )
    return True


def _check_export_job(batch_api, ej, namespace):
    """Check a single export Job status.

    Returns: "done" if succeeded, "failed" if permanently failed, "pending" otherwise.
    """
    try:
        job = batch_api.read_namespaced_job(
            name=ej["jobName"],
            namespace=namespace,
        )
        if job.status.succeeded and job.status.succeeded >= 1:  # type: ignore[union-attr]
            return "done"
        conditions = getattr(job.status, "conditions", None) or []
        for c in conditions:
            if c.type == "Failed" and c.status == "True":
                return "failed"
        failed = getattr(job.status, "failed", None)
        if failed is not None and failed >= 3:
            return "failed"
        return "pending"
    except CheckpointHold:
        raise
    except Exception:
        return "pending"


def _format_export_progress(data: dict) -> str:
    phase = data.get("phase", "converting")
    if phase == "done":
        return "done"
    if phase == "uploading":
        size = data.get("size", 0)
        uploaded = data.get("uploaded", 0)
        if size:
            size_label = f"{size / 1073741824:.1f} GiB"
            if uploaded:
                pct = min(99, int(uploaded * 100 / size))
                return f"uploading {size_label} {pct}%"
            return f"uploading {size_label}"
        return "uploading"
    return f"converting {data.get('percent', 0)}%"


def _read_job_progress(core_api, ej, namespace):
    """Read export progress from pod logs (last PROGRESS: line)."""
    import json as _json

    try:
        pods = core_api.list_namespaced_pod(
            namespace=namespace,
            label_selector=f"job-name={ej['jobName']}",
        )
        items = getattr(pods, "items", []) or []
        if not items:
            return "pending"
        pod = next(
            (
                p
                for p in items
                if getattr(getattr(p, "status", None), "phase", "") == "Running"
            ),
            items[-1],
        )
        logs = core_api.read_namespaced_pod_log(
            name=pod.metadata.name,
            namespace=namespace,
            tail_lines=5,
        )
        logs_str = logs if isinstance(logs, str) else str(logs or "")
        last_progress = None
        for line in reversed(logs_str.strip().split("\n")):
            if line.startswith("PROGRESS:"):
                last_progress = line[9:].strip()
                break
        if not last_progress:
            return "starting"
        data = _json.loads(last_progress)
        return _format_export_progress(data)
    except CheckpointHold:
        raise
    except Exception as _exc:
        logger.debug("Progress read failed for %s: %s", ej.get("jobName", "?"), _exc)
        return "starting"


def _export_job_poll_result(
    batch_api, ej, namespace, custom_api, cr_name, core_api, disk_statuses
):
    result = _check_export_job(batch_api, ej, namespace)
    if result == "done":
        disk_statuses[ej["jobName"]] = "done"
        return True, None
    if result == "failed":
        logger.error(f"Export job {ej['jobName']} failed")
        _patch_cr_status(
            custom_api,
            namespace,
            cr_name,
            {
                "phase": "CaptureError",
                "captureError": f"Export job {ej['jobName']} failed",
            },
        )
        return False, f"Export job {ej['jobName']} failed"
    if core_api:
        disk_statuses[ej["jobName"]] = _read_job_progress(core_api, ej, namespace)
    else:
        disk_statuses[ej["jobName"]] = "exporting"
    return False, None


def _patch_export_progress_status(
    custom_api, namespace, cr_name, export_jobs, disk_statuses
) -> None:
    done_count = sum(1 for s in disk_statuses.values() if s == "done")
    _patch_cr_status(
        custom_api,
        namespace,
        cr_name,
        {
            "captureProgress": (
                f"Exporting disks to S3 ({done_count}/{len(export_jobs)})"
            ),
            "captureDisks": [
                {
                    "name": ej.get("displayName", ej["jobName"]),
                    "status": disk_statuses[ej["jobName"]],
                }
                for ej in export_jobs
            ],
        },
    )


def _poll_export_jobs_once(
    batch_api, export_jobs, namespace, custom_api, cr_name, core_api, disk_statuses
):
    """One poll pass. Returns (all_done, error_or_None)."""
    all_done = True
    for ej in export_jobs:
        done, err = _export_job_poll_result(
            batch_api, ej, namespace, custom_api, cr_name, core_api, disk_statuses
        )
        if err:
            return False, err
        if not done:
            all_done = False
    return all_done, None


def _export_jobs_timeout_error(
    batch_api, export_jobs, namespace, custom_api, cr_name, max_wait: int
) -> str:
    pending = [
        ej["jobName"]
        for ej in export_jobs
        if _check_export_job(batch_api, ej, namespace) != "done"
    ]
    msg = f"Export timed out after {max_wait}s, jobs still pending: {pending}"
    logger.error(msg)
    _patch_cr_status(
        custom_api,
        namespace,
        cr_name,
        {"phase": "CaptureError", "captureError": msg},
    )
    return msg


async def _poll_export_jobs(
    batch_api, export_jobs, namespace, custom_api, cr_name, core_api=None
):
    """Poll export Jobs until all complete.

    Wait time scales to the longest job deadline (+ 2 min buffer).
    Returns None on success, or sets CaptureError phase and returns error string.
    """
    max_deadline = max((ej.get("deadline", 3600) for ej in export_jobs), default=3600)
    max_wait = max_deadline + 120
    iterations = max_wait // 10

    disk_statuses = {ej["jobName"]: "starting" for ej in export_jobs}
    for _ in range(iterations):
        all_done, err = _poll_export_jobs_once(
            batch_api,
            export_jobs,
            namespace,
            custom_api,
            cr_name,
            core_api,
            disk_statuses,
        )
        if err:
            return err
        _patch_export_progress_status(
            custom_api, namespace, cr_name, export_jobs, disk_statuses
        )
        if all_done:
            return None
        await asyncio.sleep(10)
    return _export_jobs_timeout_error(
        batch_api, export_jobs, namespace, custom_api, cr_name, max_wait
    )


def _read_export_sizes(core_api, export_jobs, namespace):
    """Read actual file sizes from export Job pod logs."""
    for ej in export_jobs:
        try:
            pod_items: list = getattr(
                core_api.list_namespaced_pod(
                    namespace=namespace,
                    label_selector=f"job-name={ej['jobName']}",
                ),
                "items",
                [],
            )
            if pod_items:
                logs = str(
                    core_api.read_namespaced_pod_log(
                        name=pod_items[0].metadata.name,
                        namespace=namespace,
                    )
                )
                for line in logs.splitlines():
                    if line.startswith("DISK_SIZE_BYTES="):
                        ej["sizeBytes"] = int(line.split("=")[1])
        except CheckpointHold:
            raise
        except Exception:
            pass


def _log_failed_export_pods(core_api, export_jobs, namespace):
    """Log output from failed export pods before cleanup deletes them."""
    for ej in export_jobs:
        try:
            pods = core_api.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"job-name={ej['jobName']}",
            )
            for pod in getattr(pods, "items", []):
                phase = getattr(getattr(pod, "status", None), "phase", "")
                if phase == "Failed":
                    try:
                        logs = core_api.read_namespaced_pod_log(
                            name=pod.metadata.name,
                            namespace=namespace,
                            tail_lines=20,
                        )
                        logger.error(
                            "Export pod %s failed. Logs:\n%s",
                            pod.metadata.name,
                            logs,
                        )
                    except Exception as error:
                        propagate_hold(error)
        except Exception as error:
            propagate_hold(error)


def _cleanup_capture_resources(core_api, custom_api, batch_api, export_jobs, namespace):
    """Cleanup temp PVCs, scratch PVCs, snapshots, and export Jobs."""
    if participating():
        snapshot_workflow.cleanup(export_jobs)
        return
    _log_failed_export_pods(core_api, export_jobs, namespace)
    for ej in export_jobs:
        try:
            core_api.delete_namespaced_persistent_volume_claim(
                name=ej["tempPvcName"],
                namespace=namespace,
            )
        except Exception as error:
            propagate_hold(error)
        if ej.get("scratchPvcName"):
            try:
                core_api.delete_namespaced_persistent_volume_claim(
                    name=ej["scratchPvcName"],
                    namespace=namespace,
                )
            except Exception as error:
                propagate_hold(error)
        try:
            # Strip snapshot finalizers first — otherwise delete hangs and the
            # namespace can stick Terminating if destroy races with capture.
            try:
                custom_api.patch_namespaced_custom_object(
                    group=_SNAPSHOT_GROUP,
                    version="v1",
                    namespace=namespace,
                    plural="volumesnapshots",
                    name=ej["snapName"],
                    body={"metadata": {"finalizers": None}},
                )
            except Exception as error:
                propagate_hold(error)
            custom_api.delete_namespaced_custom_object(
                group=_SNAPSHOT_GROUP,
                version="v1",
                namespace=namespace,
                plural="volumesnapshots",
                name=ej["snapName"],
            )
        except Exception as error:
            propagate_hold(error)
        try:
            batch_api.delete_namespaced_job(
                name=ej["jobName"],
                namespace=namespace,
                propagation_policy="Background",
            )
        except Exception as error:
            propagate_hold(error)


_CAPTURE_TEMP_PVC_PREFIXES = ("export-", "scratch-", "ceph-export-", "filepull-")


def _strip_and_delete_volume_snapshot(custom_api, namespace, snap_name):
    """Strip finalizers and delete one VolumeSnapshot."""
    try:
        custom_api.patch_namespaced_custom_object(
            group=_SNAPSHOT_GROUP,
            version="v1",
            namespace=namespace,
            plural="volumesnapshots",
            name=snap_name,
            body={"metadata": {"finalizers": None}},
        )
    except CheckpointHold:
        raise
    except Exception:
        pass
    try:
        custom_api.delete_namespaced_custom_object(
            group=_SNAPSHOT_GROUP,
            version="v1",
            namespace=namespace,
            plural="volumesnapshots",
            name=snap_name,
        )
        logger.info(f"Deleted VolumeSnapshot {snap_name}")
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to delete VolumeSnapshot {snap_name}: {e}")


def _strip_and_delete_snapshot_content(custom_api, cname):
    """Strip finalizers and delete one VolumeSnapshotContent."""
    try:
        custom_api.patch_cluster_custom_object(
            group=_SNAPSHOT_GROUP,
            version="v1",
            plural="volumesnapshotcontents",
            name=cname,
            body={"metadata": {"finalizers": None}},
        )
    except CheckpointHold:
        raise
    except Exception:
        pass
    try:
        custom_api.delete_cluster_custom_object(
            group=_SNAPSHOT_GROUP,
            version="v1",
            plural="volumesnapshotcontents",
            name=cname,
        )
        logger.info(f"Deleted VolumeSnapshotContent {cname}")
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to delete VolumeSnapshotContent {cname}: {e}")


def _delete_all_volume_snapshots(custom_api, namespace, snaps: dict) -> None:
    for item in snaps.get("items", []):
        snap_name = item.get("metadata", {}).get("name")
        if snap_name:
            _strip_and_delete_volume_snapshot(custom_api, namespace, snap_name)


def _delete_snapshot_contents_for_namespace(
    custom_api, namespace, contents: dict
) -> None:
    for item in contents.get("items", []):
        meta = item.get("metadata") or {}
        ref = (item.get("spec") or {}).get("volumeSnapshotRef") or {}
        if ref.get("namespace") != namespace:
            continue
        cname = meta.get("name")
        if cname:
            _strip_and_delete_snapshot_content(custom_api, cname)


def _force_delete_volume_snapshots(custom_api, namespace):
    """Strip finalizers and delete all VolumeSnapshots (+ Contents) in a namespace."""
    try:
        snaps = cast(
            dict[str, Any],
            custom_api.list_namespaced_custom_object(
                group=_SNAPSHOT_GROUP,
                version="v1",
                namespace=namespace,
                plural="volumesnapshots",
            ),
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list VolumeSnapshots in {namespace}: {e}")
        return
    _delete_all_volume_snapshots(custom_api, namespace, snaps)

    try:
        contents = cast(
            dict[str, Any],
            custom_api.list_cluster_custom_object(
                group=_SNAPSHOT_GROUP,
                version="v1",
                plural="volumesnapshotcontents",
            ),
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list VolumeSnapshotContents: {e}")
        return
    _delete_snapshot_contents_for_namespace(custom_api, namespace, contents)


def _force_delete_capture_temp_pvcs(core_api, namespace):
    """Delete export/scratch/filepull temp PVCs left by mid-destroy capture."""
    try:
        listed = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list PVCs in {namespace}: {e}")
        return
    for pvc in getattr(listed, "items", None) or []:
        name = getattr(getattr(pvc, "metadata", None), "name", "") or ""
        if not name.startswith(_CAPTURE_TEMP_PVC_PREFIXES):
            continue
        try:
            core_api.patch_namespaced_persistent_volume_claim(
                name=name,
                namespace=namespace,
                body={"metadata": {"finalizers": None}},
            )
        except CheckpointHold:
            raise
        except Exception:
            pass
        try:
            core_api.delete_namespaced_persistent_volume_claim(
                name=name, namespace=namespace
            )
            logger.info(f"Deleted capture temp PVC {name}")
        except CheckpointHold:
            raise
        except Exception as e:
            logger.warning(f"Failed to delete capture temp PVC {name}: {e}")


def _abort_pattern_capture_temps(core_api, custom_api, batch_api, namespace):
    """Namespace-wide reclaim of pattern-capture / file-pull temps on delete.

    ``_cleanup_capture_resources`` needs the in-memory export_jobs list from an
    active capture; destroy races that path, so discover by name prefix / label.
    """
    _force_delete_volume_snapshots(custom_api, namespace)
    _force_delete_capture_temp_pvcs(core_api, namespace)
    try:
        jobs = batch_api.list_namespaced_job(
            namespace=namespace, label_selector="troshka-role=pattern-export"
        )
        for job in getattr(jobs, "items", None) or []:
            try:
                batch_api.delete_namespaced_job(
                    name=job.metadata.name,
                    namespace=namespace,
                    propagation_policy="Background",
                )
            except CheckpointHold:
                raise
            except Exception:
                pass
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to delete pattern-export Jobs in {namespace}: {e}")


def _patch_cr_status(custom_api, namespace, name, status_fields):
    """Patch TroshkaProject CR status directly via the k8s API."""
    try:
        custom_api.patch_namespaced_custom_object_status(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
            name=name,
            body={"status": status_fields},
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to patch CR status for {name}: {e}")


def _clear_capture_annotation(custom_api, namespace, name):
    """Remove the capture-request annotation so kopf sees a clean state on retry."""
    try:
        custom_api.patch_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
            name=name,
            body={"metadata": {"annotations": {CAPTURE_ANNOTATION: None}}},
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to clear capture annotation on {name}: {e}")


def _clear_file_pull_annotation(custom_api, namespace, name):
    """Remove the file-pull-request annotation so kopf sees a clean state."""
    try:
        custom_api.patch_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
            name=name,
            body={"metadata": {"annotations": {FILE_PULL_ANNOTATION: None}}},
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to clear file-pull annotation on {name}: {e}")


def _cleanup_filepull_resources(
    core_api, custom_api, namespace, pod_name, tmp_pvc, snap_name
):
    """Always remove the file-pull pod, temp PVC, and snapshot (best-effort)."""
    if participating():
        snapshot_workflow.cleanup([dict(podName=pod_name, tempPvcName=tmp_pvc, snapName=snap_name)])
        return
    try:
        core_api.delete_namespaced_pod(
            name=pod_name, namespace=namespace, propagation_policy="Background"
        )
    except CheckpointHold:
        raise
    except Exception:
        pass
    try:
        core_api.delete_namespaced_persistent_volume_claim(
            name=tmp_pvc, namespace=namespace
        )
    except CheckpointHold:
        raise
    except Exception:
        pass
    try:
        custom_api.delete_namespaced_custom_object(
            group=_SNAPSHOT_GROUP,
            version="v1",
            namespace=namespace,
            plural="volumesnapshots",
            name=snap_name,
        )
    except CheckpointHold:
        raise
    except Exception:
        pass


async def _wait_filepull_pod(core_api, namespace, pod_name, timeout_s=360):
    """Poll the file-pull pod until it emits the B64 markers (or errors/exits).
    Returns the pod log (possibly empty)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        phase = ""
        try:
            pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
            phase = getattr(pod.status, "phase", "") or ""
        except CheckpointHold:
            raise
        except Exception:
            pass
        log = ""
        try:
            log = (
                core_api.read_namespaced_pod_log(name=pod_name, namespace=namespace)
                or ""
            )
        except CheckpointHold:
            raise
        except Exception:
            pass
        if (
            "B64_END" in log
            or "FILEPULL_ERROR" in log
            or phase
            in (
                "Succeeded",
                "Failed",
            )
        ):
            return log
        await asyncio.sleep(5)
    return ""


async def _filepull_snapshot(custom_api, namespace, vm_name, snap_name, pvc_name, size_gb):
    from helpers.patterns import build_volume_snapshot

    frozen = _freeze_vmi(vm_name, namespace)
    try:
        snap = build_volume_snapshot(snap_name, namespace, pvc_name)
        try:
            custom_api.create_namespaced_custom_object(group=_SNAPSHOT_GROUP, version="v1",
                namespace=namespace, plural="volumesnapshots", body=snap)
        except ApiException as error:
            if error.status != 409:
                raise
        return await _wait_volume_snapshot_ready(custom_api, namespace, snap_name, size_gb)
    finally:
        if frozen:
            _thaw_vmi(vm_name, namespace)


async def _handle_file_pull(config, namespace, name):
    """Extract a single file from a VM's disk via a point-in-time snapshot +
    guestfish (offline read of a clone — never the live RWO disk). Writes the
    base64 content to ``status.filePull`` for the backend to harvest, and ALWAYS
    cleans up the snapshot, temp PVC, and pod."""
    import base64 as _b64

    from helpers.filepull import build_filepull_pod, parse_filepull_output
    from helpers.patterns import build_temp_pvc_from_snapshot

    req_id = str(config.get("requestId", ""))
    vm_name = config.get("vmName", "")
    pvc_name = config.get("pvcName", "")
    size_gb = int(config.get("sizeGb", 0)) or 20
    guest_path = config.get("path", "")

    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())

    suffix = (req_id or vm_name)[:8] or "fp"
    snap_name = f"filepull-snap-{suffix}"
    tmp_pvc = f"filepull-tmp-{suffix}"
    pod_name = f"filepull-{suffix}"
    snap_name, tmp_pvc, pod_name = unique_names(snap_name, tmp_pvc, pod_name)
    if snapshot_workflow.resume("filepull"):
        _clear_file_pull_annotation(custom_api, namespace, name)
        return

    result = {"requestId": req_id, "ready": True, "error": ""}
    try:
        # Consistent point-in-time snapshot of the (possibly running) root disk.
        restore_gi = await _filepull_snapshot(custom_api, namespace, vm_name, snap_name, pvc_name, size_gb)

        temp_pvc = build_temp_pvc_from_snapshot(
            tmp_pvc, namespace, snap_name, restore_gi
        )
        _create_namespaced_pvc(core_api, namespace, temp_pvc)

        pod = build_filepull_pod(pod_name, namespace, tmp_pvc, guest_path)
        try:
            core_api.create_namespaced_pod(namespace=namespace, body=pod)
        except ApiException as e:
            if e.status != 409:
                raise

        log = await _wait_filepull_pod(core_api, namespace, pod_name)
        content = parse_filepull_output(log)
        if content is None:
            result["error"] = "file not found or pull failed"
        else:
            result["contentB64"] = _b64.b64encode(content).decode()
    except CheckpointHold:
        raise
    except Exception as e:
        logger.exception(f"file-pull failed for {name}: {e}")
        result["error"] = str(e)[:200]
    finally:
        if not participating():
            _cleanup_filepull_resources(core_api, custom_api, namespace, pod_name, tmp_pvc, snap_name)

    _patch_cr_status(custom_api, namespace, name, {"filePull": result})
    if participating():
        resources = (snapshot_workflow.recorded_resources() if result["error"] else
                     [dict(podName=pod_name, tempPvcName=tmp_pvc, snapName=snap_name)])
        snapshot_workflow.begin("filepull", resources)
        snapshot_workflow.cleanup(resources)
    _clear_file_pull_annotation(custom_api, namespace, name)


async def _handle_capture(capture_config, namespace, name, patch):
    """Handle pattern capture: snapshot disks and export to S3."""
    s3_config = capture_config.get("s3Config", {})
    disk_manifest = capture_config.get("disks", [])
    ceph_devices = capture_config.get("cephDevices", [])
    restart_after = capture_config.get("restartAfter", False)

    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())
    batch_api = guard_client(client.BatchV1Api())

    if snapshot_workflow.resume("capture"):
        _clear_capture_annotation(custom_api, namespace, name)
        return

    _patch_cr_status(
        custom_api,
        namespace,
        name,
        {
            "phase": "Capturing",
            "captureProgress": "Snapshotting disks",
            "captureDisks": [
                {
                    "name": f"{d.get('vmLabel', d['vmName'])}/{d.get('diskLabel', d['diskId'][:8])}",
                    "status": "pending",
                }
                for d in disk_manifest
            ]
            + [
                {"name": f"ceph-{d['kind']}-{d['index']}", "status": "pending"}
                for d in ceph_devices
            ],
        },
    )

    if restart_after:
        _patch_cr_status(
            custom_api,
            namespace,
            name,
            {
                "captureProgress": "Stopping VMs",
            },
        )
        await _stop_all_vms(custom_api, namespace)

    _setup_export_sa(core_api, custom_api, namespace)

    # Clean up any stale export resources from previous attempts
    try:
        stale_jobs = batch_api.list_namespaced_job(
            namespace=namespace, label_selector="troshka-role=pattern-export"
        )
        for j in getattr(stale_jobs, "items", []):
            if participating():
                # Origin helpers are retained individually; label scans carry no
                # authority to adopt or remove a previous operation's Job.
                continue
            try:
                batch_api.delete_namespaced_job(
                    name=j.metadata.name,
                    namespace=namespace,
                    propagation_policy="Background",
                )
            except CheckpointHold:
                raise
            except Exception:
                pass
    except CheckpointHold:
        raise
    except Exception:
        pass

    # Ceph device capture (mon/OSD) runs first and, per plan, must fully
    # succeed before any VM disk export starts — a failed device fails the
    # whole capture request rather than partially committing Ceph disks.
    if not await _run_ceph_capture_phase(
        ceph_devices, s3_config, custom_api, core_api, batch_api, namespace, name, patch
    ):
        return

    # Snapshot and export each disk
    export_jobs = await _launch_capture_disks(
        disk_manifest, s3_config, custom_api, core_api, batch_api, namespace, name)
    if export_jobs is None:
        return

    err = await _poll_export_jobs(
        batch_api, export_jobs, namespace, custom_api, name, core_api
    )
    if err:
        snapshot_workflow.begin("capture", export_jobs)
        _cleanup_capture_resources(
            core_api, custom_api, batch_api, export_jobs, namespace
        )
        _clear_capture_annotation(custom_api, namespace, name)
        return

    _read_export_sizes(core_api, export_jobs, namespace)

    captured_disks = [
        {
            "diskId": ej["diskId"],
            "vmId": ej["vmId"],
            "s3Key": ej["s3Key"],
            "format": ej["format"],
            "sizeBytes": ej.get("sizeBytes", 0),
            "virtualSizeBytes": ej["virtualSizeBytes"],
        }
        for ej in export_jobs
    ]

    patch.status["capturedDisks"] = captured_disks
    patch.status["phase"] = "CaptureComplete"
    patch.status["captureProgress"] = "Done"
    _patch_cr_status(
        custom_api,
        namespace,
        name,
        {
            "capturedDisks": captured_disks,
            "phase": "CaptureComplete",
            "captureProgress": "Done",
        },
    )
    logger.info(f"Pattern capture complete for {name}: {len(captured_disks)} disk(s)")

    snapshot_workflow.begin("capture", export_jobs)
    _cleanup_capture_resources(core_api, custom_api, batch_api, export_jobs, namespace)
    _clear_capture_annotation(custom_api, namespace, name)


async def _launch_capture_disks(disks, s3_config, custom_api, core_api, batch_api, namespace, name):
    jobs = []
    try:
        for disk in disks:
            jobs.append(await _snapshot_and_export_disk(
                disk, s3_config, custom_api, core_api, batch_api, namespace, name))
        return jobs
    except CheckpointHold:
        raise
    except Exception as error:
        if not participating():
            raise
        _patch_cr_status(custom_api, namespace, name, {"phase": "CaptureError", "captureError": str(error)[:200]})
        resources = snapshot_workflow.recorded_resources()
        snapshot_workflow.begin("capture", resources)
        snapshot_workflow.cleanup(resources)
        _clear_capture_annotation(custom_api, namespace, name)
        return None


def _setup_recert_sa(core_api, custom_api, namespace):
    """Create recert SA and patch SCC for privileged Jobs."""
    try:
        core_api.create_namespaced_service_account(
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(name="troshka-recert"),
            ),
        )
    except ApiException as e:
        if e.status != 409:
            raise
    try:
        scc = cast(
            dict[str, Any],
            custom_api.get_cluster_custom_object(
                group=_SECURITY_GROUP,
                version="v1",
                plural="securitycontextconstraints",
                name="troshka-privileged-jobs",
            ),
        )
        sa_ref = f"system:serviceaccount:{namespace}:troshka-recert"
        users = scc.get("users", []) or []
        if sa_ref not in users:
            users.append(sa_ref)
            custom_api.patch_cluster_custom_object(
                group=_SECURITY_GROUP,
                version="v1",
                plural="securitycontextconstraints",
                name="troshka-privileged-jobs",
                body={"users": users},
            )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Could not patch SCC for recert SA in {namespace}: {e}")


def _setup_export_sa(core_api, custom_api, namespace):
    """Create export SA and patch SCC for pattern export Jobs."""
    metadata = client.V1ObjectMeta(name="troshka-export")
    if participating():
        root, _, _ = snapshot_workflow._context()
        metadata.owner_references = [client.V1OwnerReference(api_version=root["apiVersion"], kind="TroshkaProject",
            name=root["metadata"]["name"], uid=root["metadata"]["uid"], controller=True)]
    try:
        core_api.create_namespaced_service_account(
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=metadata,
            ),
        )
    except ApiException as e:
        if e.status != 409:
            raise
    try:
        scc = cast(
            dict[str, Any],
            custom_api.get_cluster_custom_object(
                group=_SECURITY_GROUP,
                version="v1",
                plural="securitycontextconstraints",
                name="troshka-privileged-jobs",
            ),
        )
        sa_ref = f"system:serviceaccount:{namespace}:troshka-export"
        users = scc.get("users", []) or []
        if sa_ref not in users:
            users.append(sa_ref)
            custom_api.patch_cluster_custom_object(
                group=_SECURITY_GROUP,
                version="v1",
                plural="securitycontextconstraints",
                name="troshka-privileged-jobs",
                body={"users": users},
            )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Could not patch SCC for export SA in {namespace}: {e}")


def _create_network_crs(
    custom_api, networks, static_leases, namespace, name, body, patch
):
    """Create TroshkaNetwork CRs for each network in the topology."""
    for i, net in enumerate(networks):
        net_name = f"net-{net['id'][:8]}"

        net_spec = {
            "networkId": net["id"],
            "cidr": net["cidr"],
            "gateway": net.get("gateway", ""),
            "dhcpRange": net.get("dhcpRange", ""),
            "networkType": net.get("networkType", "standard"),
            "dnsForwarders": net.get("dnsForwarders", []),
            "externalAccess": net.get("externalAccess", False),
            "staticLeases": static_leases.get(net["id"], []),
            "dnsRecords": net.get("dnsRecords", []),
        }
        if net.get("pxeConfig"):
            net_spec["pxeConfig"] = net["pxeConfig"]
        mtu = net.get("mtu")
        if isinstance(mtu, int) and mtu > 0:
            net_spec["mtu"] = mtu
        if net.get("allowNestedMacs"):
            net_spec["allowNestedMacs"] = True

        net_cr = {
            "apiVersion": f"{CRD_GROUP}/{CRD_VERSION}",
            "kind": "TroshkaNetwork",
            "metadata": {
                "name": net_name,
                "namespace": namespace,
                "ownerReferences": [owner_ref(body)],
                "labels": {"troshka-project": name},
            },
            "spec": net_spec,
        }

        try:
            custom_api.create_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=namespace,
                plural="troshkanetworks",
                body=net_cr,
            )
            logger.info(f"Created TroshkaNetwork {net_name}")
        except ApiException as e:
            if e.status != 409:
                raise

        patch.status["deployProgress"] = {
            "percent": 10 + int(20 * (i + 1) / max(len(networks), 1)),
            "stage": "Creating networks",
            "detail": f"{i + 1}/{len(networks)} networks",
        }


async def _materialize_ceph_restore(
    custom_api, namespace, ceph_spec, restore_capture, body, patch=None, cr_name=None
):
    """Pre-create + wait for mon PVC/Job + OSD DataVolumes before the
    restore-mode TroshkaCeph CR is created (Task 9). Stamps ``ceph_spec["restore"]``
    with the materialized PVC names so ``build_ceph_cluster()`` (Task 5) caps the
    OSD device-set count instead of minting new empty claims on top of them.

    While waiting, patches TroshkaProject ``deployProgress`` to
    ``Restoring Ceph`` so the UI shows that stage before VM image lines.
    """
    from helpers.ceph_restore import (
        materialize_ceph_restore_pvcs,
        wait_for_ceph_restore_datavolumes,
    )
    from helpers.rook_ceph import DEFAULT_OSD_STORAGE_CLASS

    project_spec = body.get("spec", {})
    s3_config = project_spec.get("s3Config", {})
    central_s3_config = project_spec.get("centralS3Config", {})
    storage_class = ceph_spec.get("osdStorageClass") or DEFAULT_OSD_STORAGE_CLASS
    core_api = guard_client(client.CoreV1Api())
    batch_api = guard_client(client.BatchV1Api())
    # Restore Job uses troshka-export SA (same as pattern capture export).
    _setup_export_sa(core_api, custom_api, namespace)

    mon_name, osd_names = materialize_ceph_restore_pvcs(
        custom_api,
        namespace,
        restore_capture,
        s3_config,
        central_s3_config,
        storage_class,
        core_api=core_api,
        batch_api=batch_api,
    )
    if not mon_name and not osd_names:
        return

    progress = {
        "percent": 12,
        "stage": "Restoring Ceph",
        "detail": "importing mon/OSD devices",
    }
    if patch is not None:
        patch.status["deployProgress"] = progress
    if cr_name:
        _patch_cr_status(custom_api, namespace, cr_name, {"deployProgress": progress})

    def _on_progress(detail: str) -> None:
        upd = {"percent": 12, "stage": "Restoring Ceph", "detail": detail}
        if patch is not None:
            patch.status["deployProgress"] = upd
        if cr_name:
            _patch_cr_status(custom_api, namespace, cr_name, {"deployProgress": upd})

    await wait_for_ceph_restore_datavolumes(
        custom_api,
        namespace,
        [mon_name] + osd_names if mon_name else osd_names,
        batch_api=batch_api,
        on_progress=_on_progress,
    )
    ceph_spec["restore"] = {
        "enabled": True,
        "monPvc": mon_name,
        "osdPvcs": osd_names,
    }
    logger.info(
        "Project Ceph restore in %s: materialized mon PVC %s + %d OSD PVC(s)",
        namespace,
        mon_name or "<none>",
        len(osd_names),
    )


def _restore_ceph_identity_objects(namespace, identity_objects):
    """Pre-create the captured identity Secrets/ConfigMap (fsid, mon/admin/
    csi cephx keys, mon-endpoints) in the project namespace before the
    restore-mode TroshkaCeph CR is created — see the identity-object capture
    matrix in docs/dev/project-ceph-pattern-restore.md and the C1 fix that
    added identity capture/restore alongside the mon/OSD PVCs. No-op (no API
    calls at all) when nothing was captured.
    """
    if not identity_objects:
        return
    from helpers.ceph_restore import restore_identity_objects

    core_api = guard_client(client.CoreV1Api())
    restore_identity_objects(core_api, namespace, identity_objects)


async def _create_ceph_cr(custom_api, topology, namespace, name, body, patch):
    """Create TroshkaCeph CR when topology includes a cephClusterNode.

    When the topology carries a resolved ``projectCephCapture.restore`` block
    (a pattern deploy whose source project's Ceph was captured — see Task 9
    brief / docs/dev/project-ceph-pattern-restore.md), the mon/OSD PVCs are
    materialized from S3 and awaited Succeeded, and the captured identity
    Secrets/ConfigMap (C1 fix) are re-created unowned, before the
    TroshkaCeph CR is created — so Rook adopts the pre-filled claims and
    matches the existing mon auth db instead of provisioning empty new ones
    and minting a fresh fsid.
    """
    ceph_spec = extract_ceph_cluster(topology)
    if not ceph_spec:
        return
    if not ceph_spec.get("networkNad"):
        logger.warning("Project Ceph skipped: networkRef not resolved")
        return

    capture = topology.get("projectCephCapture") or {}
    restore_capture = capture.get("restore")
    if restore_capture:
        _restore_ceph_identity_objects(namespace, capture.get("identityObjects"))
        await _materialize_ceph_restore(
            custom_api,
            namespace,
            ceph_spec,
            restore_capture,
            body,
            patch=patch,
            cr_name=name,
        )

    if ceph_spec.get("restore", {}).get("enabled"):
        # Boot gate (Task 10): persisted so the deploy-phase VM-start check
        # (`_handle_vm_start`, driven by the `project_status_check` timer)
        # knows — without re-reading topology — that it must hold every VM
        # power-on until this project's TroshkaCeph reports Ready.
        patch.status["cephRestoreActive"] = True

    cr_name = "project-ceph"
    ceph_cr = {
        "apiVersion": f"{CRD_GROUP}/{CRD_VERSION}",
        "kind": "TroshkaCeph",
        "metadata": {
            "name": cr_name,
            "namespace": namespace,
            "ownerReferences": [owner_ref(body)],
            "labels": {"troshka-project": name},
        },
        "spec": ceph_spec,
    }
    try:
        custom_api.create_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkancephs",
            body=ceph_cr,
        )
        logger.info("Created TroshkaCeph %s", cr_name)
    except ApiException as e:
        if e.status != 409:
            raise
    patch.status["deployProgress"] = {
        "percent": 15,
        "stage": "Creating project Ceph",
        "detail": ceph_spec.get("labIp", ""),
    }


async def _setup_gateway(core_api, apps_api, networks, namespace, name, body):
    """Create gateway deployment for externalAccess networks."""
    gateway_nads = []
    gateway_ips = {}
    for net in networks:
        if net.get("externalAccess"):
            nad_name = f"net-{net['id'][:8]}-nad"
            gateway_nads.append(nad_name)
            if net.get("gateway"):
                gateway_ips[nad_name] = {
                    "ip": net["gateway"],
                    "cidr": net.get("cidr", _DEFAULT_SUBNET),
                }

    if gateway_nads:
        port_forwards = _extract_port_forwards(body)
        _cleanup_legacy_pod(core_api, namespace, f"gateway-{namespace}")
        await _ensure_deployment_gone(apps_api, namespace, f"gateway-{namespace}")
        gw_dep = build_gateway_deployment(
            body, gateway_nads, gateway_ips, port_forwards=port_forwards
        )
        apps_api.create_namespaced_deployment(namespace=namespace, body=gw_dep)
        logger.info(f"Created gateway deployment for {name}")


def _extract_port_forwards(project_cr):
    """Extract port forwards from the topology in the TroshkaProject CR."""
    topology = project_cr.get("spec", {}).get("topology", {})
    for node in topology.get("nodes", []):
        data = node.get("data", {})
        if data.get("subtype") == "gateway":
            return data.get("portForwards", [])
    return []


async def _setup_exec_pod(
    core_api, apps_api, spec, meta, networks, namespace, name, body
):
    """Create SSH key Secret and exec deployment attached to the first standard network."""
    cluster_nad = None
    cluster_cidr = _DEFAULT_SUBNET
    for net in networks:
        if net.get("networkType", "standard") != "bmc":
            cluster_nad = f"net-{net['id'][:8]}-nad"
            cluster_cidr = net.get("cidr", _DEFAULT_SUBNET)
            break
    if not cluster_nad:
        return

    exec_ssh_key = spec.get("execSshKey", "")
    if exec_ssh_key:
        import base64 as _b64

        secret_body = client.V1Secret(
            metadata=client.V1ObjectMeta(
                name="exec-ssh-key",
                namespace=namespace,
                owner_references=[
                    client.V1OwnerReference(
                        api_version=f"{CRD_GROUP}/{CRD_VERSION}",
                        kind="TroshkaProject",
                        name=name,
                        uid=meta["uid"],
                        controller=True,
                    )
                ],
            ),
            data={
                "id_ed25519": _b64.b64encode(exec_ssh_key.encode()).decode(),
            },
        )
        try:
            core_api.create_namespaced_secret(namespace=namespace, body=secret_body)
            logger.info(f"Created exec SSH key secret for {name}")
        except ApiException as e:
            if e.status == 409:
                core_api.replace_namespaced_secret(
                    name="exec-ssh-key",
                    namespace=namespace,
                    body=secret_body,
                )
                logger.info(f"Replaced exec SSH key secret for {name}")
            else:
                raise

    exec_project_id = spec.get("projectId", namespace)[:8]
    _cleanup_legacy_pod(core_api, namespace, f"exec-{exec_project_id}")
    await _ensure_deployment_gone(apps_api, namespace, f"exec-{exec_project_id}")
    exec_dep = build_exec_deployment(
        body,
        cluster_nad,
        cidr=cluster_cidr,
        ssh_key_secret=(
            "exec-ssh-key" if exec_ssh_key else None
        ),  # pragma: allowlist secret
    )
    apps_api.create_namespaced_deployment(namespace=namespace, body=exec_dep)
    logger.info(f"Created exec deployment for {name}")


def _ensure_cache_namespace_and_secrets(
    core_api, s3_config, central_s3_config, project_namespace=None
):
    """Ensure cache namespace exists and S3 credential secrets are up to date."""
    from helpers.kubevirt import CACHE_NAMESPACE, hydrate_s3_config_from_project_secret

    try:
        core_api.create_namespace(
            body=client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=CACHE_NAMESPACE,
                    labels={"app": "troshka-cache"},
                )
            )
        )
    except ApiException as e:
        if e.status != 409:
            raise

    s3_config = hydrate_s3_config_from_project_secret(
        core_api, project_namespace, s3_config
    )
    central_s3_config = hydrate_s3_config_from_project_secret(
        core_api,
        project_namespace,
        central_s3_config,
        default_secret_name="s3-central-credentials",  # pragma: allowlist secret
    )

    for secret_name, cfg in [
        ("s3-credentials", s3_config),
        ("s3-central-credentials", central_s3_config),
    ]:
        if not cfg.get("accessKeyId"):
            continue
        _upsert_s3_secret(core_api, CACHE_NAMESPACE, secret_name, cfg)

    # Ensure OBC credentials are available in cache namespace for local RGW deploys
    try:
        from helpers.obc import get_obc_s3_config

        obc = get_obc_s3_config(core_api)
        if obc:
            _upsert_s3_secret(
                core_api,
                CACHE_NAMESPACE,
                "s3-obc-credentials",  # pragma: allowlist secret
                {
                    "accessKeyId": obc["access_key_id"],
                    "secretKey": obc["secret_access_key"],
                },
            )
    except CheckpointHold:
        raise
    except Exception:
        pass


def _upsert_s3_secret(core_api, namespace, secret_name, cfg):
    """Create or update an S3 credential secret."""
    string_data = {
        "accessKeyId": cfg.get("accessKeyId", ""),
        "secretKey": cfg.get("secretKey", ""),
    }
    try:
        core_api.create_namespaced_secret(
            namespace=namespace,
            body=client.V1Secret(
                metadata=client.V1ObjectMeta(name=secret_name),
                string_data=string_data,
            ),
        )
    except ApiException as e:
        if e.status == 409:
            core_api.patch_namespaced_secret(
                name=secret_name,
                namespace=namespace,
                body=client.V1Secret(string_data=string_data),
            )
        else:
            raise


def _get_existing_golden(custom_api, pvc_name):
    """Return the existing golden DataVolume dict, or None if absent (404)."""
    from helpers.kubevirt import CACHE_NAMESPACE

    try:
        return custom_api.get_namespaced_custom_object(
            group=_CDI_API_GROUP,
            version="v1beta1",
            namespace=CACHE_NAMESPACE,
            plural="datavolumes",
            name=pvc_name,
        )
    except ApiException as e:
        if e.status == 404:
            return None
        raise


def _container_status_crashlooping(cs) -> bool:
    """True if a container status is CrashLoopBackOff or has restarted enough times."""
    restart_count = getattr(cs, "restart_count", 0) or 0
    waiting = getattr(getattr(cs, "state", None), "waiting", None)
    reason = getattr(waiting, "reason", "") if waiting else ""
    return reason == "CrashLoopBackOff" or restart_count >= 3


def _pod_importer_crashlooping(pod, pvc_name: str) -> bool:
    """True if this pod is the importer for pvc_name and is crashlooping."""
    pod_name = getattr(pod.metadata, "name", "") or ""
    if pvc_name not in pod_name:
        return False
    for cs in getattr(pod.status, "container_statuses", None) or []:
        if _container_status_crashlooping(cs):
            return True
    return False


def _golden_importer_crashlooping(core_api, namespace, pvc_name):
    """True if the CDI importer/prime pod for this golden is crashlooping.

    A wrong-key golden's importer pod 404s on NoSuchKey and CrashLoopBackOffs
    forever, holding a scarce CDI import slot and starving real deploys.
    """
    try:
        pods = core_api.list_namespaced_pod(namespace=namespace)
        items = list(pods.items or [])
    except CheckpointHold:
        raise
    except Exception:
        return False
    return any(_pod_importer_crashlooping(pod, pvc_name) for pod in items)


def _golden_is_stuck(dv, core_api, namespace, pvc_name):
    """True if an existing golden DV is in a failed/stuck (non-recoverable) state.

    Conservative: a Succeeded or actively-importing (progressing) golden is left
    alone; only terminal conditions or a crashlooping importer count as stuck.
    """
    from handlers.vm import _is_terminal_dv_condition

    status = dv.get("status", {}) or {}
    if status.get("phase") == "Succeeded":
        return False
    if _is_terminal_dv_condition(status.get("conditions", [])):
        return True
    return _golden_importer_crashlooping(core_api, namespace, pvc_name)


# --- Golden-cache crashloop watchdog (reaper) -----------------------------
#
# The lazy stuck-golden recreate in _create_golden_pvc_for_disk only fires when a
# NEW deploy requests a golden. A golden whose source is permanently gone (e.g. a
# deleted library ISO → NoSuchKey 404) that nothing re-requests will crash-loop
# forever (a real case ran 40 days / 11k importer restarts, starving CDI import
# slots). This periodic reaper deletes such goldens proactively.
_GOLDEN_REAP_INTERVAL_SECS = 300  # scan every 5 min
_GOLDEN_REAP_GRACE_SECS = 900  # ignore goldens younger than 15 min


def _should_reap_golden(
    phase, importer_crashlooping, age_secs, referenced_by_active_clone, grace_secs
):
    """Pure decision: reap a golden cache DV only when it is a confirmed dead
    import that no active deploy needs.

    Conservative — a Succeeded golden, one still within its grace window (may be
    legitimately importing), one an active clone references, or one whose importer
    is not crash-looping (slow but progressing) is always kept.
    """
    if phase == "Succeeded":
        return False
    if referenced_by_active_clone:
        return False
    if age_secs < grace_secs:
        return False
    return bool(importer_crashlooping)


def _dv_age_secs(dv, now):
    """Age of a DataVolume in seconds from its creationTimestamp, or 0 if unknown."""
    from datetime import datetime

    created = (dv.get("metadata", {}) or {}).get("creationTimestamp")
    if not created:
        return 0.0
    try:
        ts = datetime.fromisoformat(created.replace("Z", "+00:00"))
        return max(0.0, now - ts.timestamp())
    except (ValueError, AttributeError):
        return 0.0


def _golden_referenced_by_active_clone(custom_api, golden_name):
    """True if any non-terminal clone DataVolume (any namespace) sources from this
    golden PVC in troshka-cache — so the reaper never yanks it mid-deploy."""
    from helpers.kubevirt import CACHE_NAMESPACE

    try:
        dvs = custom_api.list_cluster_custom_object(
            group=_CDI_API_GROUP, version="v1beta1", plural="datavolumes"
        )
    except CheckpointHold:
        raise
    except Exception:
        # Fail safe: if we can't tell, assume referenced (keep the golden).
        return True
    for dv in dvs.get("items", []):
        src_pvc = ((dv.get("spec", {}) or {}).get("source", {}) or {}).get("pvc", {})
        if not src_pvc:
            continue
        if (
            src_pvc.get("name") == golden_name
            and src_pvc.get("namespace") == CACHE_NAMESPACE
        ):
            phase = (dv.get("status", {}) or {}).get("phase", "")
            if phase not in ("Succeeded", "Failed"):
                return True
    return False


def reap_stuck_goldens(custom_api, core_api, now=None):
    """Delete crash-looping golden imports in troshka-cache that no active clone
    needs. Returns the number reaped. Idempotent; safe to call periodically."""
    import time as _t

    from helpers.kubevirt import CACHE_NAMESPACE, delete_golden_import

    if now is None:
        now = _t.time()
    try:
        dvs = custom_api.list_namespaced_custom_object(
            group=_CDI_API_GROUP,
            version="v1beta1",
            namespace=CACHE_NAMESPACE,
            plural="datavolumes",
        )
    except CheckpointHold:
        raise
    except Exception:
        logger.exception("golden reaper: failed to list golden DataVolumes")
        return 0

    reaped = 0
    for dv in dvs.get("items", []):
        name = (dv.get("metadata", {}) or {}).get("name", "")
        if not name.startswith("golden-"):
            continue
        phase = (dv.get("status", {}) or {}).get("phase", "")
        crashlooping = _golden_importer_crashlooping(core_api, CACHE_NAMESPACE, name)
        referenced = _golden_referenced_by_active_clone(custom_api, name)
        if _should_reap_golden(
            phase,
            crashlooping,
            _dv_age_secs(dv, now),
            referenced,
            _GOLDEN_REAP_GRACE_SECS,
        ):
            logger.warning(
                "golden reaper: reaping stuck golden %s (phase=%s) — importer "
                "crash-looping, no active clone",
                name,
                phase or "unknown",
            )
            delete_golden_import(custom_api, core_api, CACHE_NAMESPACE, name)
            reaped += 1
    return reaped


_golden_reaper_task: asyncio.Task | None = None


@kopf.on.startup()
async def _launch_golden_reaper(**_):
    """Start the background golden-cache crashloop watchdog (per operator process)."""
    global _golden_reaper_task
    _golden_reaper_task = asyncio.create_task(_golden_reaper_loop())


async def _golden_reaper_loop():
    while True:
        await asyncio.sleep(_GOLDEN_REAP_INTERVAL_SECS)
        try:
            reap_stuck_goldens(guard_client(client.CustomObjectsApi()), guard_client(client.CoreV1Api()))
        except CheckpointHold:
            raise
        except Exception:
            logger.exception("golden reaper loop error")


def _resolve_golden_s3_config(disk, s3_config, central_s3_config, use_central):
    """Pick S3 config + credentials secret for a golden import."""
    # Pattern sources: obc (local RGW), central (instance bucket), gold (central store).
    pattern_source = None
    if disk.get("patternImage"):
        pattern_source = disk["patternImage"].get("source", "central")
    obc_config = s3_config.get("obcConfig")
    if pattern_source == "obc":
        if not obc_config:
            raise ValueError("OBC image source requires OBC storage configuration")
        return obc_config, obc_config.get(
            "credentialsSecret", "s3-obc-credentials"  # pragma: allowlist secret
        )
    if pattern_source == "gold" or use_central:
        if not central_s3_config:
            raise ValueError(
                "Central image source requires central storage configuration"
            )
        return central_s3_config, "s3-central-credentials"  # pragma: allowlist secret
    return s3_config, "s3-credentials"  # pragma: allowlist secret


def _create_golden_pvc_for_disk(
    custom_api, core_api, disk, s3_config, central_s3_config
):
    """Create a single golden PVC for a disk if it doesn't already exist."""
    from helpers.k8s import golden_pvc_name
    from helpers.kubevirt import CACHE_NAMESPACE, build_datavolume_from_s3

    s3_path, use_central = _resolve_disk_s3_path(disk)
    if not s3_path:
        return

    disk_s3_config, secret_name = _resolve_golden_s3_config(
        disk, s3_config, central_s3_config, use_central
    )

    from helpers.kubevirt import delete_golden_import, golden_import_matches

    pvc_name = golden_pvc_name(s3_path)
    existing = _get_existing_golden(custom_api, pvc_name)
    if existing is not None:
        matches = golden_import_matches(existing, s3_path, disk_s3_config, secret_name)
        if matches and not _golden_is_stuck(
            existing, core_api, CACHE_NAMESPACE, pvc_name
        ):
            return
        reason = "wrong S3 source" if not matches else "stuck/failed import"
        logger.warning("Golden import %s has %s, recreating", pvc_name, reason)
        delete_golden_import(custom_api, core_api, CACHE_NAMESPACE, pvc_name)

    size_gb = disk.get("sizeGb", 20)
    source_size_gb = (
        disk.get("sourceSizeGb", 0)
        or disk.get("libraryImage", {}).get("sourceSizeGb", 0)
        or 0
    )
    dv = build_datavolume_from_s3(
        pvc_name,
        CACHE_NAMESPACE,
        s3_path,
        size_gb,
        disk_s3_config,
        secret_name=secret_name,
        source_size_gb=source_size_gb,
    )
    try:
        custom_api.create_namespaced_custom_object(
            group=_CDI_API_GROUP,
            version="v1beta1",
            namespace=CACHE_NAMESPACE,
            plural="datavolumes",
            body=dv,
        )
        logger.info(f"Pre-created golden PVC {pvc_name} for parallel download")
    except ApiException as e:
        if e.status != 409:
            raise


def _precreate_golden_pvcs(
    custom_api, core_api, spec, all_disks, patch, project_namespace=None
):
    """Pre-create golden PVCs for parallel image downloads."""
    s3_config = spec.get("s3Config", {})
    central_s3_config = spec.get("centralS3Config", {})

    _ensure_cache_namespace_and_secrets(
        core_api, s3_config, central_s3_config, project_namespace
    )

    patch.status["deployProgress"] = {
        "percent": 30,
        "stage": "Downloading images",
        "detail": f"0/{len(all_disks)} disks",
    }

    for disk in all_disks:
        _create_golden_pvc_for_disk(
            custom_api, core_api, disk, s3_config, central_s3_config
        )


def _resolve_disk_s3_path(disk):
    """Extract S3 path and central flag from a disk spec.

    Returns (s3_path, use_central) tuple.
    """
    if disk.get("libraryImage", {}).get("s3Path"):
        return disk["libraryImage"]["s3Path"], disk["libraryImage"].get(
            "central", False
        )
    if disk.get("patternImage", {}).get("s3Path"):
        return disk["patternImage"]["s3Path"], disk["patternImage"].get(
            "central", False
        )
    return None, False


def _setup_vnc_proxy(custom_api, core_api, namespace, name, body, patch):
    """Create VNC console proxy SA, RBAC, deployment, service, and route."""
    from helpers.vnc import (
        build_vnc_proxy_deployment,
        build_vnc_route,
        build_vnc_service,
    )

    try:
        core_api.create_namespaced_service_account(
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(name="troshka-vnc"),
            ),
        )
    except ApiException as e:
        if e.status != 409:
            raise

    _create_vnc_rbac(namespace)

    apps_api = guard_client(client.AppsV1Api())
    vnc_dep = build_vnc_proxy_deployment(name, namespace, owner_body=body)
    try:
        apps_api.create_namespaced_deployment(namespace=namespace, body=vnc_dep)
        logger.info(f"Created VNC proxy deployment for {name}")
    except ApiException as e:
        if e.status != 409:
            raise

    vnc_svc = build_vnc_service(name, namespace, owner_body=body)
    try:
        core_api.create_namespaced_service(namespace=namespace, body=vnc_svc)
        logger.info(f"Created VNC proxy service for {name}")
    except ApiException as e:
        if e.status != 409:
            raise

    vnc_route = build_vnc_route(name, namespace, owner_body=body)
    try:
        custom_api.create_namespaced_custom_object(
            group=_ROUTE_API,
            version="v1",
            namespace=namespace,
            plural="routes",
            body=vnc_route,
        )
        logger.info(f"Created VNC proxy route for {name}")
    except ApiException as e:
        if e.status != 409:
            raise

    # Read back the route to get the assigned hostname
    try:
        route = cast(
            dict[str, Any],
            custom_api.get_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=namespace,
                plural="routes",
                name=f"vnc-proxy-{name}",
            ),
        )
        console_host = route.get("spec", {}).get("host", "")
        if not console_host:
            console_host = (
                route.get("status", {}).get("ingress", [{}])[0].get("host", "")
            )
        if console_host:
            patch.status["consoleRoute"] = console_host
            logger.info(f"Console route: {console_host}")
    except Exception as e:
        propagate_hold(e)
        logger.warning(f"Could not read console route hostname: {e}")


def _create_vnc_rbac(namespace):
    """Create VNC Role and RoleBinding for KubeVirt VNC subresource access."""
    rbac_api = client.RbacAuthorizationV1Api()
    from helpers.vnc import build_vnc_rbac

    role_body, rb_body = build_vnc_rbac(namespace)
    try:
        rbac_api.create_namespaced_role(namespace=namespace, body=role_body)
    except ApiException as e:
        if e.status != 409:
            raise

    try:
        rbac_api.create_namespaced_role_binding(namespace=namespace, body=rb_body)
    except ApiException as e:
        if e.status != 409:
            raise


def _collect_recert_configs(vms, vm_disks_map, bastion_boot_pvc):
    """Collect recert configs for VMs that need certificate regeneration."""
    recert_configs = []
    for vm in vms:
        if not vm.get("recertEnabled"):
            continue
        vm_disks = vm_disks_map.get(vm["id"], [])
        if not any(d.get("patternImage") for d in vm_disks):
            continue
        if not vm_disks:
            continue
        rhcos_pvc = vm_disk_pvc_name(f"vm-{vm['id'][:8]}", vm_disks[0].get("id", ""))
        recert_configs.append(
            {
                "rhcosPvc": rhcos_pvc,
                "bastionPvc": bastion_boot_pvc or "",
                "vmName": vm.get("name", vm["id"][:8]),
            }
        )
    return recert_configs


def _collect_all_disks(vms, vm_disks_map, vm_cdroms_map):
    """Collect all disk specs from VMs and CDROMs for golden PVC pre-creation."""
    all_disks = []
    for vm in vms:
        all_disks.extend(vm_disks_map.get(vm["id"], []))
    for cdrom in vm_cdroms_map.values():
        if cdrom and cdrom.get("s3Path"):
            all_disks.append({"libraryImage": cdrom})
    return all_disks


def _find_bastion_boot_pvc(vms, vm_disks_map):
    """Find bastion boot disk PVC name for recert kubeconfig injection."""
    for vm in vms:
        if vm.get("name") == "bastion" and vm.get("os") != "rhcos":
            bastion_disks = vm_disks_map.get(vm["id"], [])
            if bastion_disks:
                return vm_disk_pvc_name(
                    f"vm-{vm['id'][:8]}", bastion_disks[0].get("id", "")
                )
    return None


def _create_vm_crs(
    custom_api,
    vms,
    vm_disks_map,
    vm_cdroms_map,
    nic_network_map,
    bastion_boot_pvc,
    namespace,
    name,
    body,
    patch,
    topology=None,
):
    """Create TroshkaVM CRs for each VM in the topology."""
    for i, vm in enumerate(vms):
        vm_cr = _build_vm_cr(
            vm,
            vm_disks_map,
            vm_cdroms_map,
            nic_network_map,
            bastion_boot_pvc,
            namespace,
            name,
            body,
            topology=topology,
        )
        try:
            custom_api.create_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=namespace,
                plural="troshkavms",
                body=vm_cr,
            )
            logger.info(f"Created TroshkaVM {vm_cr['metadata']['name']}")
        except ApiException as e:
            if e.status != 409:
                raise

        patch.status["deployProgress"] = {
            "percent": 30 + int(60 * (i + 1) / max(len(vms), 1)),
            "stage": "Creating VMs",
            "detail": f"{i + 1}/{len(vms)} VMs",
        }


@kopf.on.create(CRD_GROUP, CRD_VERSION, "troshkaprojects")
@managed_producer(project=True)
async def project_create(spec, meta, namespace, name, body, patch, **_):
    from helpers.namespaced_rbac import (
        ensure_collector_namespace_grants,
        ensure_managed_base_namespace_grants,
        preflight_external_base_namespace_grants,
    )

    preflight_external_base_namespace_grants(namespace)
    action = spec.get("action", "deploy")
    logger.info(f"TroshkaProject {name} created with action={action}")

    ensure_managed_base_namespace_grants(namespace)

    if action == "capture":
        capture_config = {
            "patternId": spec.get("patternId", name),
            "s3Config": spec.get("s3Config", {}),
            "disks": spec.get("captureDisks", []),
            "cephDevices": spec.get("cephDevices", []),
        }
        await managed_await(_handle_capture(capture_config, namespace, name, patch))
        return

    if action not in ("deploy",):
        logger.warning(f"Unknown action {action} for {name}")
        return

    ensure_collector_namespace_grants(namespace)

    patch.status["phase"] = "Deploying"
    patch.status["deployStartedAt"] = time.time()
    patch.status["vmStates"] = {}
    patch.status["deployProgress"] = {
        "percent": 0,
        "stage": "Parsing topology",
        "detail": "",
    }

    topology = spec.get("topology", {})
    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())

    ensure_kubemacpool_opt_out(core_api, namespace)

    _setup_recert_sa(core_api, custom_api, namespace)

    networks = extract_networks(topology)
    static_leases = build_static_leases(topology)

    patch.status["deployProgress"] = {
        "percent": 10,
        "stage": "Creating networks",
        "detail": f"0/{len(networks)} networks",
    }

    _create_network_crs(
        custom_api, networks, static_leases, namespace, name, body, patch
    )
    await managed_await(
        _create_ceph_cr(custom_api, topology, namespace, name, body, patch)
    )

    apps_api = guard_client(client.AppsV1Api())
    await managed_await(
        _setup_gateway(core_api, apps_api, networks, namespace, name, body)
    )
    await managed_await(
        _setup_exec_pod(core_api, apps_api, spec, meta, networks, namespace, name, body)
    )

    vms = extract_vms(topology)
    vm_disks_map, vm_cdroms_map = resolve_vm_disks(topology)
    nic_network_map = resolve_nic_networks(topology)

    all_disks = _collect_all_disks(vms, vm_disks_map, vm_cdroms_map)
    if all_disks:
        _precreate_golden_pvcs(custom_api, core_api, spec, all_disks, patch, namespace)

    patch.status["deployProgress"] = {
        "percent": 40,
        "stage": "Preparing disks",
        "detail": f"cloning {len(vms)} VMs",
    }

    bastion_boot_pvc = _find_bastion_boot_pvc(vms, vm_disks_map)

    from helpers.cpu_homogeneity import choose_project_cpu_host_model

    cpu_host_model = choose_project_cpu_host_model(core_api, topology, vms)
    if cpu_host_model:
        patch.status["cpuHostModel"] = cpu_host_model
        for vm in vms:
            vm["cpuHostModel"] = cpu_host_model

    _create_vm_crs(
        custom_api,
        vms,
        vm_disks_map,
        vm_cdroms_map,
        nic_network_map,
        bastion_boot_pvc,
        namespace,
        name,
        body,
        patch,
        topology=topology,
    )

    _setup_vnc_proxy(custom_api, core_api, namespace, name, body, patch)

    recert_configs = _collect_recert_configs(vms, vm_disks_map, bastion_boot_pvc)
    if recert_configs:
        patch.status["recertConfig"] = recert_configs
        patch.status["recertIndex"] = 0
        logger.info(
            f"Recert pending for {len(recert_configs)} VM(s): "
            + ", ".join(c["vmName"] for c in recert_configs)
        )

    patch.status["phase"] = "Deploying"
    patch.status["deployProgress"] = {
        "percent": 90,
        "stage": "Waiting for VMs",
        "detail": f"0/{len(vms)} VMs ready",
    }
    logger.info(f"TroshkaProject {name} CRs created, waiting for VMs")


def _resolve_vm_state(vm, vmi_states):
    """Resolve a single VM's state from VMI states and CR status."""
    kv_name = vm.get("status", {}).get("kubevirtVmName", "")
    if kv_name and kv_name in vmi_states:
        return vmi_states[kv_name]
    state = vm.get("status", {}).get("state", "")
    if not state:
        return "creating"
    if kv_name and kv_name not in vmi_states and state == "Running":
        return "Stopped"
    return state


def _detect_scheduling_error(core_api, namespace, kv_name):
    """Check if a Scheduling VM has unschedulable pods or volume attach failures.

    Returns error message string or None.
    """
    try:
        pods = core_api.list_namespaced_pod(
            namespace=namespace,
            label_selector=f"kubevirt.io/domain={kv_name}",
        )
        for pod in pods.items or []:  # type: ignore[union-attr]
            for cond in pod.status.conditions or []:  # type: ignore[union-attr]
                if cond.reason == "Unschedulable":
                    return cond.message or "Unschedulable"
            ev_list = core_api.list_namespaced_event(
                namespace=namespace,
                field_selector=f"involvedObject.name={pod.metadata.name},reason=FailedAttachVolume",  # type: ignore[union-attr]
            )
            for ev in ev_list.items or []:  # type: ignore[union-attr]
                return ev.message or "Volume attach failed"
    except CheckpointHold:
        raise
    except Exception:
        pass
    return None


# Stuck virt-launcher heal (ContainerCreating on sick nodes)
ANN_STUCK_NODES = "troshka.io/launcher-stuck-nodes"
ANN_ATTEMPTS = "troshka.io/launcher-reschedule-attempts"
_STUCK_LAUNCHER_MAX_ATTEMPTS = 3
_STUCK_NODE_EXCLUDE_AFTER = 2


def _is_virt_launcher_stuck_creating(pod, *, now=None, threshold_s=60):
    """True when a scheduled virt-launcher has been ContainerCreating too long."""
    if now is None:
        now = time.time()
    created = getattr(getattr(pod, "metadata", None), "creation_timestamp", None)
    if created is None:
        return False
    age = now - created.timestamp()
    if age < threshold_s:
        return False
    if not _pod_is_scheduled(pod):
        return False
    return _pod_waiting_container_creating(pod)


def _pod_is_scheduled(pod):
    for cond in getattr(getattr(pod, "status", None), "conditions", None) or []:
        if (
            getattr(cond, "type", None) == "PodScheduled"
            and getattr(cond, "status", None) == "True"
        ):
            return True
    return False


def _pod_waiting_container_creating(pod):
    for cs in getattr(getattr(pod, "status", None), "container_statuses", None) or []:
        state = getattr(cs, "state", None)
        if state is None:
            continue
        if getattr(state, "running", None) is not None:
            return False
        waiting = getattr(state, "waiting", None)
        if (
            waiting is not None
            and getattr(waiting, "reason", None) == "ContainerCreating"
        ):
            return True
    return False


def _parse_stuck_node_counts(annotations):
    """Parse ``host:count,host:count`` from the stuck-nodes annotation."""
    raw = (annotations or {}).get(ANN_STUCK_NODES, "")
    if not raw:
        return {}
    counts = {}
    for part in raw.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        host, _, n = part.partition(":")
        try:
            counts[host] = int(n)
        except ValueError:
            continue
    return counts


def _format_stuck_node_counts(counts):
    """Serialize stuck-node counts as ``host:count,host:count``."""
    return ",".join(f"{h}:{c}" for h, c in sorted(counts.items()))


def _node_hostname_not_in_affinity(hostnames):
    """Build a required NotIn affinity for kubernetes.io/hostname."""
    return {
        "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [
                    {
                        "matchExpressions": [
                            {
                                "key": "kubernetes.io/hostname",
                                "operator": "NotIn",
                                "values": list(hostnames),
                            }
                        ]
                    }
                ]
            }
        }
    }


def heal_stuck_virt_launchers(
    core_api, custom_api, vm_items, namespace, *, now=None, threshold_s=60
):
    """Delete virt-launchers stuck in ContainerCreating; avoid repeat sick nodes.

    Returns ``(details, errors)`` where details are human log lines and errors
    map vmId → message for VMs that exhausted reschedule attempts.
    """
    if now is None:
        now = time.time()
    details = []
    errors = {}
    for vm in vm_items:
        vm_id = vm.get("spec", {}).get("vmId", vm["metadata"]["name"])
        kv_name = vm.get("status", {}).get("kubevirtVmName", "")
        if not kv_name:
            continue
        outcome = _heal_one_stuck_launcher(
            core_api, custom_api, namespace, vm_id, kv_name, now, threshold_s
        )
        if outcome is None:
            continue
        kind, payload = outcome
        if kind == "error":
            errors[vm_id] = payload
        else:
            details.append(payload)
    return details, errors


def _heal_one_stuck_launcher(
    core_api, custom_api, namespace, _vm_id, kv_name, now, threshold_s
):
    """Heal a single KV VM's stuck launcher. Returns (kind, payload) or None."""
    pod = _find_stuck_launcher_pod(core_api, namespace, kv_name, now, threshold_s)
    if pod is None:
        return None
    node = getattr(getattr(pod, "spec", None), "node_name", None) or "unknown"
    try:
        kv_vm = cast(
            dict[str, Any],
            custom_api.get_namespaced_custom_object(
                group=_KUBEVIRT_GROUP,
                version="v1",
                namespace=namespace,
                plural="virtualmachines",
                name=kv_name,
            ),
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to get KV VM {kv_name} for stuck heal: {e}")
        return None

    annotations = dict((kv_vm.get("metadata") or {}).get("annotations") or {})
    attempts = int(annotations.get(ANN_ATTEMPTS, "0") or "0")
    if attempts >= _STUCK_LAUNCHER_MAX_ATTEMPTS:
        return (
            "error",
            f"virt-launcher stuck in ContainerCreating on {node} "
            f"after {attempts} reschedule attempts",
        )

    counts = _parse_stuck_node_counts(annotations)
    counts[node] = counts.get(node, 0) + 1
    attempts += 1
    annotations[ANN_STUCK_NODES] = _format_stuck_node_counts(counts)
    annotations[ANN_ATTEMPTS] = str(attempts)

    patch_body: dict[str, Any] = {"metadata": {"annotations": annotations}}
    exclude = [h for h, c in counts.items() if c >= _STUCK_NODE_EXCLUDE_AFTER]
    if exclude:
        tmpl_spec = ((kv_vm.get("spec") or {}).get("template") or {}).get("spec") or {}
        affinity = dict(tmpl_spec.get("affinity") or {})
        affinity.update(_node_hostname_not_in_affinity(exclude))
        patch_body["spec"] = {"template": {"spec": {"affinity": affinity}}}

    try:
        custom_api.patch_namespaced_custom_object(
            group=_KUBEVIRT_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            name=kv_name,
            body=patch_body,
        )
        core_api.delete_namespaced_pod(
            name=pod.metadata.name,  # type: ignore[union-attr]
            namespace=namespace,
            grace_period_seconds=0,
        )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to reschedule stuck launcher for {kv_name}: {e}")
        return None

    detail = f"rescheduled {kv_name} off {node} (attempt {attempts})"
    logger.info(f"Stuck virt-launcher heal: {detail}")
    return ("detail", detail)


def _find_stuck_launcher_pod(core_api, namespace, kv_name, now, threshold_s):
    try:
        pods = core_api.list_namespaced_pod(
            namespace=namespace,
            label_selector=f"kubevirt.io/domain={kv_name}",
        )
    except CheckpointHold:
        raise
    except Exception:
        return None
    for pod in pods.items or []:  # type: ignore[union-attr]
        if _is_virt_launcher_stuck_creating(pod, now=now, threshold_s=threshold_s):
            return pod
    return None


def _collect_vm_states(vm_items, vmi_states, core_api, namespace):
    """Collect VM states and scheduling errors from VMI states and pod conditions.

    Returns (vm_states dict, ready_count, scheduling_errors dict).
    """
    vm_states = {}
    ready_count = 0
    scheduling_errors = {}

    for vm in vm_items:
        vm_id = vm.get("spec", {}).get("vmId", vm["metadata"]["name"])
        kv_name = vm.get("status", {}).get("kubevirtVmName", "")
        state = _resolve_vm_state(vm, vmi_states)

        if state == "Scheduling" and kv_name:
            err = _detect_scheduling_error(core_api, namespace, kv_name)
            if err:
                scheduling_errors[vm_id] = err
                state = "error"

        vm_states[vm_id] = state
        if state in ("Running", "Stopped"):
            ready_count += 1

    return vm_states, ready_count, scheduling_errors


def _recert_job_name_from_cfg(cfg):
    """Derive the recert job name from a recert config entry."""
    rhcos_pvc = cfg.get("rhcosPvc", "")
    vm_part = rhcos_pvc.split("-disk-")[0] if "-disk-" in rhcos_pvc else "vm"
    return f"recert-{vm_part}", vm_part, cfg.get("vmName", "vm")


def _recert_pvc_datavolume_phase(namespace, name):
    """Return the CDI DataVolume phase populating a PVC, or None if there is no
    DataVolume (a plain/blank PVC). The clone DataVolume shares the PVC name."""
    try:
        dv = cast(
            dict[str, Any],
            guard_client(client.CustomObjectsApi()).get_namespaced_custom_object(
                group=_CDI_API_GROUP,
                version="v1beta1",
                namespace=namespace,
                plural="datavolumes",
                name=name,
            ),
        )
        return dv.get("status", {}).get("phase")
    except ApiException as e:
        if e.status == 404:
            return None
        raise
    except CheckpointHold:
        raise
    except Exception:
        return None


def _check_recert_pvcs_ready(core_api, recert_cfgs, namespace):
    """True only when every recert PVC is Bound AND its CDI clone has finished.

    Bound alone is not enough: the clone/import happens AFTER the PVC binds, and
    the CDI clone pod holds the RWO PVC until the DataVolume reaches Succeeded. If
    the recert Job starts before then it hits FailedAttachVolume: Multi-Attach.
    So we also require the DataVolume (same name as the PVC) to be Succeeded — a
    plain/blank PVC (no DataVolume) is ready once Bound.
    """
    for cfg in recert_cfgs:
        pvc_name = cfg.get("rhcosPvc", "")
        if not pvc_name:
            continue
        try:
            pvc = core_api.read_namespaced_persistent_volume_claim(
                name=pvc_name, namespace=namespace
            )
            if pvc.status.phase != "Bound":  # type: ignore[union-attr]
                return False
        except CheckpointHold:
            raise
        except Exception:
            return False
        dv_phase = _recert_pvc_datavolume_phase(namespace, pvc_name)
        if dv_phase is not None and dv_phase != "Succeeded":
            return False
    return True


def _create_recert_jobs(batch_api, recert_cfgs, namespace):
    """Create recert Jobs for all configs. Returns error string or None."""
    from helpers.kubevirt import build_recert_job

    for cfg in recert_cfgs:
        job_name, vm_part, vm_label = _recert_job_name_from_cfg(cfg)
        rhcos_pvc = cfg.get("rhcosPvc", "")
        try:
            batch_api.read_namespaced_job(name=job_name, namespace=namespace)
        except ApiException as e:
            if e.status == 404:
                job = build_recert_job(
                    vm_part,
                    namespace,
                    rhcos_pvc,
                    vm_name=vm_label,
                )
                try:
                    batch_api.create_namespaced_job(namespace=namespace, body=job)
                    logger.info(f"Created recert job {job_name}")
                except CheckpointHold:
                    raise
                except Exception as ce:
                    logger.exception(f"Recert job creation failed for {vm_label}: {ce}")
                    return f"Failed to create recert job: {ce}"
    return None


def _poll_recert_jobs(batch_api, recert_cfgs, namespace, status, patch):
    """Poll recert Jobs. Returns (all_done, should_return).

    should_return=True means the caller should return immediately (retry or error).
    """
    done_count = 0
    running_names = []
    for i, cfg in enumerate(recert_cfgs):
        job_name, _, vm_label = _recert_job_name_from_cfg(cfg)
        try:
            js = batch_api.read_namespaced_job(name=job_name, namespace=namespace)
            if js.status.succeeded:  # type: ignore[union-attr]
                done_count += 1
            elif js.status.failed:  # type: ignore[union-attr]
                attempts_key = f"recertAttempts_{i}"
                attempts = status.get(attempts_key, 0) + 1
                if attempts < 3:
                    logger.warning(
                        f"Recert failed for {vm_label} (attempt {attempts}/3)"
                    )
                    patch.status[attempts_key] = attempts
                    try:
                        batch_api.delete_namespaced_job(
                            name=job_name,
                            namespace=namespace,
                            propagation_policy="Background",
                        )
                    except Exception as error:
                        propagate_hold(error)
                    return False, True
                patch.status["phase"] = "Error"
                patch.status[
                    "error"
                ] = f"Certificate regeneration failed for {vm_label} after 3 attempts"
                return False, True
            else:
                running_names.append(vm_label)
        except ApiException:
            running_names.append(vm_label)

    if done_count < len(recert_cfgs):
        patch.status["deployProgress"] = {
            "percent": 70 + int(10 * done_count / len(recert_cfgs)),
            "stage": "Wiping kubelet PKI",
            "detail": f"recert {done_count}/{len(recert_cfgs)} ({', '.join(running_names)})",
        }
        return False, True

    return True, False


def _finalize_recert(core_api, batch_api, recert_cfgs, namespace, name):
    """Extract kubeconfigs and clean up recert Jobs."""
    logger.info(f"All {len(recert_cfgs)} recert jobs done for {name}")
    for cfg in recert_cfgs:
        job_name, _, vm_label = _recert_job_name_from_cfg(cfg)
        err = _extract_kubeconfig_secret(
            core_api,
            namespace,
            job_name,
            name,
            vm_name=vm_label,
        )
        if err:
            logger.warning(f"Kubeconfig extraction failed for {vm_label}: {err}")
        _cleanup_recert_job(core_api, batch_api, namespace, job_name)


def _find_stale_volume_attachments(storage_api, core_api, namespace):
    """Find VolumeAttachments in the namespace that are not used by any running pod.

    Returns list of stale VolumeAttachment names.
    """
    pvc_list = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    pv_names = {}
    for pvc in pvc_list.items or []:  # type: ignore[union-attr]
        vol = pvc.spec.volume_name  # type: ignore[union-attr]
        if vol:
            pv_names[vol] = pvc.metadata.name  # type: ignore[union-attr]
    if not pv_names:
        return []

    attachments = storage_api.list_volume_attachment()
    stale = []
    for va in attachments.items or []:  # type: ignore[union-attr]
        pv = va.spec.source.persistent_volume_name  # type: ignore[union-attr]
        if pv not in pv_names:
            continue
        node = va.spec.node_name  # type: ignore[union-attr]
        if not _pod_uses_pvc_on_node(core_api, namespace, node, pv_names[pv]):
            stale.append(va.metadata.name)  # type: ignore[union-attr]
    return stale


def _pod_uses_pvc_on_node(core_api, namespace, node, pvc_name):
    """Check if any non-terminating pod on the given node uses the PVC."""
    try:
        node_pods = core_api.list_namespaced_pod(
            namespace=namespace,
            field_selector=f"spec.nodeName={node}",
        )
        for p in node_pods.items or []:  # type: ignore[union-attr]
            if p.metadata.deletion_timestamp:  # type: ignore[union-attr]
                continue
            for v in p.spec.volumes or []:  # type: ignore[union-attr]
                claim = getattr(v, "persistent_volume_claim", None)
                if claim and claim.claim_name == pvc_name:
                    return True
    except CheckpointHold:
        raise
    except Exception:
        pass
    return False


def _start_kubevirt_vms(custom_api, vm_items, namespace):
    """Start KubeVirt VMs that are not already running. Returns count started."""
    started = 0
    for vm in vm_items:
        kv_name = vm.get("status", {}).get("kubevirtVmName", "")
        if not kv_name:
            continue
        power_on = vm.get("spec", {}).get("powerOnAtDeploy", True)
        if not power_on:
            started += 1
            continue
        if vm.get("status", {}).get("state") == "Running":
            started += 1
            continue
        try:
            set_kubevirt_vm_power(custom_api, namespace, kv_name, running=True)
            started += 1
        except CheckpointHold:
            raise
        except Exception:
            pass
    return started


def _fetch_vmi_states(custom_api, namespace):
    """Fetch live KubeVirt VMI states. Returns dict of {name: phase}."""
    try:
        vmis = cast(
            dict[str, Any],
            custom_api.list_namespaced_custom_object(
                group=_KUBEVIRT_GROUP,
                version="v1",
                namespace=namespace,
                plural="virtualmachineinstances",
            ),
        )
        states = {}
        for vmi in vmis.get("items", []):
            states[vmi["metadata"]["name"]] = vmi.get("status", {}).get("phase", "")
        return states
    except CheckpointHold:
        raise
    except Exception:
        return {}


def _patch_vm_states(status, patch, vm_states, scheduling_errors):
    """Update patch with VM state and scheduling error diffs."""
    old_states = status.get("vmStates", {})
    if vm_states != old_states:
        patch.status["vmStates"] = vm_states
    if scheduling_errors:
        old_errors = status.get("schedulingErrors", {})
        if scheduling_errors != old_errors:
            patch.status["schedulingErrors"] = scheduling_errors
            for vm_id, msg in scheduling_errors.items():
                logger.warning(f"VM {vm_id} scheduling error: {msg}")


def _handle_recert(status, namespace, name, patch):
    """Handle recert phase during deploy. Returns True if caller should return."""
    recert_cfgs = status.get("recertConfig")
    if not isinstance(recert_cfgs, list) or status.get("recertDone"):
        return False

    core_api = guard_client(client.CoreV1Api())
    batch_api = guard_client(client.BatchV1Api())

    if not _check_recert_pvcs_ready(core_api, recert_cfgs, namespace):
        patch.status["deployProgress"] = {
            "percent": 60,
            "stage": "Preparing disks",
            "detail": "waiting for disk clones",
        }
        return True

    err = _create_recert_jobs(batch_api, recert_cfgs, namespace)
    if err:
        patch.status["phase"] = "Error"
        patch.status["error"] = err
        return True

    all_done, should_return = _poll_recert_jobs(
        batch_api, recert_cfgs, namespace, status, patch
    )
    if should_return:
        return True

    if all_done:
        _finalize_recert(core_api, batch_api, recert_cfgs, namespace, name)
        patch.status["recertDone"] = True
    return False


def _cleanup_stale_volumes(namespace, name, patch):
    """Clean up stale VolumeAttachments. Returns True if caller should return."""
    storage_api = guard_client(client.StorageV1Api())
    core_api_pvc = guard_client(client.CoreV1Api())
    try:
        stale = _find_stale_volume_attachments(storage_api, core_api_pvc, namespace)
        for va_name in stale:
            try:
                storage_api.delete_volume_attachment(name=va_name)
                logger.info(f"Deleted stale VolumeAttachment {va_name}")
            except CheckpointHold:
                raise
            except Exception:
                pass
        if stale:
            patch.status["deployProgress"] = {
                "percent": 79,
                "stage": "Releasing disks",
                "detail": f"detached {len(stale)} stale volume(s)",
            }
            return True
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"PVC release check failed for {name}: {e}")
    return False


def _ceph_cr_ready(custom_api, namespace, cr_name="project-ceph") -> bool:
    """Return True once TroshkaCeph's own status.phase reports "Ready".

    Boot gate (Task 10): a restore-mode TroshkaCeph adopts pre-filled mon/OSD
    PVCs (Task 9) but Rook still needs real reconcile time before RBD is
    usable — a VM consumer powering on against a not-yet-Ready cluster would
    fail its initial RBD attach or race the restored identity/data. A missing
    CR (not yet created, or deleted) is treated as not-ready.
    """
    try:
        ceph_cr = custom_api.get_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkancephs",
            name=cr_name,
        )
    except ApiException as e:
        if e.status == 404:
            return False
        raise
    return (ceph_cr.get("status") or {}).get("phase") == "Ready"


def _handle_vm_start(status, namespace, name, patch, custom_api, vm_items):
    """Handle VM start phase during deploy. Returns True if caller should return."""
    if status.get("recertConfig") and not status.get("recertCleaned"):
        return True
    if status.get("vmsStarted"):
        return False

    if status.get("cephRestoreActive") and not _ceph_cr_ready(custom_api, namespace):
        # Safest general-purpose rule (Task 10 brief): hold *every* VM's
        # power-on for this project, not just Ceph consumers, until the
        # restored TroshkaCeph is Ready. project_status_check re-runs this
        # every 10s, so we just defer rather than blocking the handler.
        patch.status["deployProgress"] = {
            "percent": 85,
            "stage": "Waiting for restored Ceph",
            "detail": "TroshkaCeph not yet Ready",
        }
        return True

    if status.get("cephRestoreActive"):
        # Ceph is Ready — clear the sticky flag so progress UIs stop claiming
        # "restoring ceph" while later stages (Starting VMs) are active.
        patch.status["cephRestoreActive"] = False

    if _cleanup_stale_volumes(namespace, name, patch):
        return True

    started = _start_kubevirt_vms(custom_api, vm_items, namespace)
    if started == len(vm_items):
        patch.status["vmsStarted"] = True
        logger.info(f"TroshkaProject {name}: started {started} VMs")
        return False

    patch.status["deployProgress"] = {
        "percent": 80,
        "stage": "Starting VMs",
        "detail": f"{started}/{len(vm_items)} started",
    }
    return True


def _provision_container_pvcs(core_api, namespace, topology, body):
    """Create blank PVCs for disks mounted by container pods."""
    disk_pvcs = {}
    for ctr_id, disk_id, size_gb in collect_container_disk_mounts(topology):
        pvc_name = container_disk_pvc_name(ctr_id, disk_id)
        pvc = build_blank_pvc(pvc_name, namespace, size_gb)
        pvc["metadata"]["ownerReferences"] = [owner_ref(body)]
        try:
            core_api.create_namespaced_persistent_volume_claim(
                namespace=namespace, body=pvc
            )
            logger.info("Created container PVC %s", pvc_name)
        except ApiException as e:
            if e.status != 409:
                raise
        disk_pvcs[disk_id] = pvc_name
    return disk_pvcs


def _ensure_project_containers(spec, status, namespace, name, body, patch):
    """Start container/pod workloads after VMs are ready."""
    topology = spec.get("topology", {})
    containers = extract_containers(topology)
    if not containers:
        return

    if status.get("containersStarted"):
        return

    delay = container_start_delay(topology)
    start_at = status.get("containersStartAt")
    if not start_at:
        patch.status["containersStartAt"] = time.time() + delay
        patch.status["deployProgress"] = {
            "percent": 95,
            "stage": "Starting containers",
            "detail": f"waiting {delay}s",
        }
        return
    if time.time() < start_at:
        return

    from handlers.container import create_container_pods
    from handlers.vm import _resolve_nad_refs

    core_api = guard_client(client.CoreV1Api())
    custom_api = guard_client(client.CustomObjectsApi())
    disk_pvcs = _provision_container_pvcs(core_api, namespace, topology, body)
    enrich_container_nics(topology, containers)
    enrich_showroom_infra_networks(topology, containers)
    nad_refs = _resolve_nad_refs(custom_api, namespace)
    create_container_pods(namespace, containers, nad_refs, owner_ref(body), disk_pvcs)
    patch.status["containersStarted"] = True
    patch.status["deployProgress"] = {
        "percent": 100,
        "stage": "Done",
        "detail": "",
    }
    logger.info("TroshkaProject %s: started %d container(s)", name, len(containers))


def _deployment_vm_error(vm_items):
    """Promote terminal child errors, preserving the VM name and diagnostic."""
    for vm in vm_items:
        vm_status = vm.get("status", {})
        if vm_status.get("state") == "Error":
            name = vm.get("spec", {}).get("name") or vm.get("metadata", {}).get("name", "unknown")
            message = vm_status.get("message") or "VM reconciliation failed"
            return f"VM {name}: {message}"
    return None


def _check_deploy_failure(status, namespace, patch, custom_api, vm_items=()):
    """Stop waiting on missing images, failed disks, or an expired deployment."""
    from helpers.disk_health import deployment_disk_error

    error = _deployment_vm_error(vm_items) or deployment_disk_error(custom_api, namespace)
    started_at = status.get("deployStartedAt")
    if not started_at:
        patch.status["deployStartedAt"] = time.time()
    elif time.time() - float(started_at) > 7200:
        error = error or "Deployment timed out after 2 hours waiting for disks and VMs"
    if error:
        patch.status["phase"] = "Error"
        patch.status["error"] = error
        patch.status["deployProgress"] = {"stage": "Failed", "detail": error}
        return True
    return False


def _handle_deploying_phase(
    spec, status, namespace, name, body, patch, custom_api, vm_items, ready_count
):
    """Handle all sub-phases of the Deploying state."""
    if _check_deploy_failure(status, namespace, patch, custom_api, vm_items):
        return

    if _handle_recert(status, namespace, name, patch):
        return

    if status.get("recertDone") and not status.get("recertCleaned"):
        patch.status["recertCleaned"] = True

    if _handle_vm_start(status, namespace, name, patch, custom_api, vm_items):
        return

    patch.status["deployProgress"] = {
        "percent": 90 + int(10 * ready_count / max(len(vm_items), 1)),
        "stage": "Waiting for VMs",
        "detail": f"{ready_count}/{len(vm_items)} VMs ready",
    }

    if ready_count == len(vm_items):
        _ensure_project_containers(spec, status, namespace, name, body, patch)
        topology = spec.get("topology", {})
        if extract_containers(topology) and not (
            status.get("containersStarted") or patch.status.get("containersStarted")
        ):
            return
        patch.status["phase"] = "Running"
        patch.status["deployProgress"] = {
            "percent": 100,
            "stage": "Done",
            "detail": "",
        }
        logger.info(f"TroshkaProject {name} all VMs ready — phase: Running")


@kopf.timer(CRD_GROUP, CRD_VERSION, "troshkaprojects", interval=10, idle=10)
@managed_producer(project=True, reconcile=True)
async def project_status_check(spec, status, namespace, name, body, patch, **_):
    phase = status.get("phase", "")
    if phase not in ("Deploying", "Running"):
        return

    core_api_ev = guard_client(client.CoreV1Api())
    apps_api_ev = guard_client(client.AppsV1Api())
    # Unstick gateway/showroom/etc. hung on NotReady nodes (Multus Terminating /
    # ContainerCreating). Independent of VM list — run every tick.
    heal_details, heal_errs = heal_stuck_project_pods(
        core_api_ev, apps_api_ev, namespace
    )
    for line in heal_details:
        logger.info("TroshkaProject %s stuck-pod heal: %s", name, line)
    for err in heal_errs:
        logger.warning("TroshkaProject %s stuck-pod heal: %s", name, err)

    custom_api = guard_client(client.CustomObjectsApi())

    vms = cast(
        dict[str, Any],
        custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkavms",
        ),
    )
    vm_items = vms.get("items", [])
    if not vm_items:
        if extract_containers(spec.get("topology", {})):
            _ensure_project_containers(spec, status, namespace, name, body, patch)
            if status.get("containersStarted") or patch.status.get("containersStarted"):
                patch.status["phase"] = "Running"
        elif phase == "Deploying":
            _check_deploy_failure(status, namespace, patch, custom_api)
        return

    vmi_states = _fetch_vmi_states(custom_api, namespace)

    vm_states, ready_count, scheduling_errors = _collect_vm_states(
        vm_items, vmi_states, core_api_ev, namespace
    )

    if phase == "Deploying":
        _, heal_errors = heal_stuck_virt_launchers(
            core_api_ev, custom_api, vm_items, namespace
        )
        if heal_errors:
            scheduling_errors.update(heal_errors)

    _patch_vm_states(status, patch, vm_states, scheduling_errors)

    if phase == "Running":
        _ensure_bmc_deployment(vm_items, namespace)
        _ensure_project_containers(spec, status, namespace, name, body, patch)

    if phase == "Deploying":
        _handle_deploying_phase(
            spec,
            status,
            namespace,
            name,
            body,
            patch,
            custom_api,
            vm_items,
            ready_count,
        )


def _collect_bmc_vms(vm_items):
    """Collect BMC-enabled VM specs from TroshkaVM items."""
    bmc_vms = []
    for vm in vm_items:
        spec = vm.get("spec", {})
        if spec.get("bmcEnabled"):
            bmc_vms.append(
                {
                    "vmId": spec.get("vmId", ""),
                    "smbiosUuid": spec.get("smbiosUuid", ""),
                    "bmcIp": spec.get("bmcIp", ""),
                    "domainUuid": vm.get("status", {}).get("domainUuid", ""),
                }
            )
    return bmc_vms


def _enrich_bmc_ips(bmc_vms, custom_api, namespace):
    """Fill in missing bmcIp values from the TroshkaProject CR topology."""
    if not any(not v["bmcIp"] for v in bmc_vms):
        return
    topo_ips = _get_bmc_ips_from_topology(custom_api, namespace)
    for v in bmc_vms:
        if not v["bmcIp"] and v["vmId"] in topo_ips:
            v["bmcIp"] = topo_ips[v["vmId"]]


def _build_bmc_deployment_body(bmc_vms, namespace, *, commands=False):
    """Assemble the sushy Deployment body for the full BMC-enabled VM set.

    Enriches missing BMC IPs from the topology and ensures SA/RBAC first.
    Returns ``None`` when the BMC NAD is not yet present (prerequisite missing).
    """
    from handlers.vm import _ensure_bmc_sa_and_rbac, _find_bmc_nad
    from helpers.bmc import command_identity

    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())
    project_label = namespace.replace("troshka-", "")

    _enrich_bmc_ips(bmc_vms, custom_api, namespace)
    identity = command_identity(namespace) if commands else None
    if commands:
        _ensure_bmc_sa_and_rbac(namespace, core_api, custom_api, commands=True)
    else:
        _ensure_bmc_sa_and_rbac(namespace, core_api, custom_api)

    bmc_nad = _find_bmc_nad(namespace, custom_api)
    if not bmc_nad:
        return None

    credentials = _get_bmc_credentials(custom_api, namespace)
    if commands:
        return build_bmc_deployment(project_label, namespace, bmc_vms, bmc_nad, credentials,
                                    command_identity=identity)
    return build_bmc_deployment(project_label, namespace, bmc_vms, bmc_nad, credentials)


def _ensure_bmc_deployment(vm_items, namespace):
    """Reconcile the project's sushy BMC Deployment against the FULL BMC-enabled
    VM set — create it if missing, patch it if the running one is stale.

    Converges with troshkad, which stands up a BMC endpoint for every node in a
    single pass. The per-VM create path (``handlers.vm._setup_bmc``) can only
    ever capture the first node, so this project-level reconcile is the
    authoritative writer: it rebuilds from all VMs and patches whenever the
    served node set drifts (later control-plane nodes appearing after the
    deployment was first created — the multi-node crashloop root cause).
    """
    bmc_vms = _collect_bmc_vms(vm_items)
    if not bmc_vms:
        return

    apps_api = guard_client(client.AppsV1Api())
    project_label = namespace.replace("troshka-", "")
    dep_name = f"bmc-{project_label}"

    try:
        existing = apps_api.read_namespaced_deployment(
            name=dep_name, namespace=namespace
        )
    except ApiException as e:
        if e.status != 404:
            return
        existing = None

    if existing is not None:
        meta = getattr(cast(Any, existing), "metadata", None)
        annotations = getattr(meta, "annotations", None) or {}
        if annotations.get(BMC_SIGNATURE_ANNOTATION) == bmc_signature(bmc_vms):
            return  # running emulator already serves the full node set

    from helpers.bmc import command_mode

    if command_mode(existing):
        body = _build_bmc_deployment_body(bmc_vms, namespace, commands=True)
    else:
        body = _build_bmc_deployment_body(bmc_vms, namespace)
    if body is None:
        return

    if existing is None:
        _create_bmc_deployment(apps_api, namespace, body)
    else:
        _patch_bmc_deployment(apps_api, dep_name, namespace, body, len(bmc_vms))


def _create_bmc_deployment(apps_api, namespace, body):
    """Create the sushy Deployment; a concurrent create (409) is not an error."""
    try:
        apps_api.create_namespaced_deployment(namespace=namespace, body=body)
        logger.info(f"Created BMC deployment for {namespace}")
    except ApiException as e:
        if e.status != 409:
            logger.warning(f"Failed to create BMC deployment for {namespace}: {e}")


def _patch_bmc_deployment(apps_api, dep_name, namespace, body, node_count):
    """Patch the sushy Deployment so it serves the full BMC-enabled node set."""
    try:
        apps_api.patch_namespaced_deployment(
            name=dep_name, namespace=namespace, body=body
        )
        logger.info(
            f"Reconciled BMC deployment for {namespace} to serve {node_count} node(s)"
        )
    except ApiException as e:
        logger.warning(f"Failed to patch BMC deployment for {namespace}: {e}")


def _get_bmc_credentials(custom_api, namespace):
    """Extract BMC credentials from the TroshkaProject CR topology."""
    try:
        projects = cast(
            dict[str, Any],
            custom_api.list_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=namespace,
                plural="troshkaprojects",
            ),
        )
        for proj in projects.get("items", []):
            topology = proj.get("spec", {}).get("topology", {})
            for node in topology.get("nodes", []):
                data = node.get("data", {})
                if data.get("networkType") == "bmc":
                    return {
                        "username": data.get("bmcUsername", ""),
                        "password": data.get("bmcPassword", ""),
                    }
    except CheckpointHold:
        raise
    except Exception:
        pass
    return {}


def _get_bmc_ips_from_topology(custom_api, namespace):
    """Extract per-VM bmcIp from the TroshkaProject CR topology."""
    try:
        projects = cast(
            dict[str, Any],
            custom_api.list_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=namespace,
                plural="troshkaprojects",
            ),
        )
        for proj in projects.get("items", []):
            topology = proj.get("spec", {}).get("topology", {})
            ips = {}
            for node in topology.get("nodes", []):
                data = node.get("data", {})
                if node.get("type") == "vmNode" and data.get("bmcIp"):
                    vm_id = data.get("id", node.get("id", ""))
                    ips[vm_id] = data["bmcIp"]
            if ips:
                return ips
    except CheckpointHold:
        raise
    except Exception:
        pass
    return {}


def _delete_custom_resources(
    custom_api,
    group,
    version,
    plural,
    namespace,
    resource_label="resource",
    grace_period=None,
):
    """List and delete all custom resources of a given type in a namespace."""
    try:
        resources = cast(
            dict[str, Any],
            custom_api.list_namespaced_custom_object(
                group=group,
                version=version,
                namespace=namespace,
                plural=plural,
            ),
        )
        for item in resources.get("items", []):
            item_name = item["metadata"]["name"]
            try:
                kwargs: dict[str, Any] = {
                    "group": group,
                    "version": version,
                    "namespace": namespace,
                    "plural": plural,
                    "name": item_name,
                }
                if grace_period is not None:
                    kwargs["grace_period_seconds"] = grace_period
                custom_api.delete_namespaced_custom_object(**kwargs)
                logger.info(f"Deleted {resource_label} {item_name}")
            except ApiException as e:
                if e.status != 404:
                    logger.warning(
                        f"Failed to delete {resource_label} {item_name}: {e}"
                    )
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list {resource_label}s in {namespace}: {e}")


def _delete_namespaced_deployments(namespace: str) -> None:
    """Delete all Deployments in the project namespace (vnc-proxy, gateway, …)."""
    apps_api = guard_client(client.AppsV1Api())
    try:
        deps = apps_api.list_namespaced_deployment(namespace=namespace)
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list Deployments in {namespace}: {e}")
        return
    for dep in getattr(deps, "items", None) or []:
        name = getattr(getattr(dep, "metadata", None), "name", "") or ""
        if not name:
            continue
        try:
            apps_api.delete_namespaced_deployment(
                name=name, namespace=namespace, grace_period_seconds=0
            )
            logger.info(f"Deleted Deployment {name}")
        except ApiException as e:
            if e.status != 404:
                logger.warning(f"Failed to delete Deployment {name}: {e}")


def _force_delete_namespaced_pods(namespace: str) -> None:
    """Force-delete pods so Multus CNI DEL runs while NADs still exist."""
    core_api = guard_client(client.CoreV1Api())
    try:
        pods = core_api.list_namespaced_pod(namespace=namespace)
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list pods in {namespace}: {e}")
        return
    for pod in getattr(pods, "items", None) or []:
        name = getattr(getattr(pod, "metadata", None), "name", "") or ""
        if not name:
            continue
        try:
            core_api.delete_namespaced_pod(
                name=name, namespace=namespace, grace_period_seconds=0
            )
        except ApiException as e:
            if e.status != 404:
                logger.warning(f"Failed to force-delete pod {name}: {e}")


def _wait_namespaced_pods_gone(namespace: str, attempts: int = 30) -> None:
    """Block NAD teardown until Multus-attached pods are gone."""
    core_api = guard_client(client.CoreV1Api())
    for _ in range(attempts):
        try:
            pods = core_api.list_namespaced_pod(namespace=namespace)
            if not getattr(pods, "items", None):
                return
        except ApiException as e:
            if e.status == 404:
                return
        except CheckpointHold:
            raise
        except Exception:
            return
        time.sleep(2)
    raise kopf.TemporaryError(
        f"Pods still present in {namespace}; holding finalizer before NAD delete",
        delay=15,
    )


def _delete_namespaced_services(namespace: str) -> None:
    """Delete all Services before Namespace teardown (OVN orphan guard)."""
    core_api = guard_client(client.CoreV1Api())
    try:
        svcs = core_api.list_namespaced_service(namespace=namespace)
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list Services in {namespace}: {e}")
        return
    for svc in getattr(svcs, "items", None) or []:
        name = getattr(getattr(svc, "metadata", None), "name", "") or ""
        if not name:
            continue
        try:
            core_api.delete_namespaced_service(
                name=name, namespace=namespace, grace_period_seconds=0
            )
            logger.info(f"Deleted Service {name}")
        except ApiException as e:
            if e.status != 404:
                logger.warning(f"Failed to delete Service {name}: {e}")


def _delete_namespaced_pvcs(namespace: str) -> None:
    core_api = guard_client(client.CoreV1Api())
    try:
        pvcs = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    except CheckpointHold:
        raise
    except Exception as e:
        logger.warning(f"Failed to list PVCs in {namespace}: {e}")
        return
    for pvc in getattr(pvcs, "items", None) or []:
        name = getattr(getattr(pvc, "metadata", None), "name", "") or ""
        if not name:
            continue
        try:
            core_api.delete_namespaced_persistent_volume_claim(
                name=name, namespace=namespace
            )
            logger.info(f"Deleted PVC {name}")
        except ApiException as e:
            if e.status != 404:
                logger.warning(f"Failed to delete PVC {name}: {e}")


def _wait_namespaced_services_gone(namespace: str, attempts: int = 30) -> None:
    """Block TroshkaProject finalizer until no Services remain.

    Clearing the finalizer while Services linger lets Namespace deletion race
    ahead and orphan them — OVN then crashloops on ``namespace not found``.
    """
    core_api = guard_client(client.CoreV1Api())
    for _ in range(attempts):
        try:
            svcs = core_api.list_namespaced_service(namespace=namespace)
            if not getattr(svcs, "items", None):
                return
        except ApiException as e:
            if e.status == 404:
                return
        except CheckpointHold:
            raise
        except Exception:
            return
        time.sleep(2)
    raise kopf.TemporaryError(
        f"Services still present in {namespace}; holding TroshkaProject finalizer",
        delay=15,
    )


def _remove_sa_from_sccs(custom_api, namespace, sa_name, scc_names):
    """Remove a service account reference from the specified SCCs."""
    sa_ref = f"system:serviceaccount:{namespace}:{sa_name}"
    for scc_name in scc_names:
        try:
            scc = cast(
                dict[str, Any],
                custom_api.get_cluster_custom_object(
                    group=_SECURITY_GROUP,
                    version="v1",
                    plural="securitycontextconstraints",
                    name=scc_name,
                ),
            )
            users = scc.get("users", []) or []
            if sa_ref in users:
                users.remove(sa_ref)
                custom_api.patch_cluster_custom_object(
                    group=_SECURITY_GROUP,
                    version="v1",
                    plural="securitycontextconstraints",
                    name=scc_name,
                    body={"users": users},
                )
                logger.info(f"Removed {sa_ref} from {scc_name} SCC")
        except CheckpointHold:
            raise
        except Exception as e:
            logger.warning(f"Could not clean SCC {scc_name} for {namespace}: {e}")


@kopf.on.delete(CRD_GROUP, CRD_VERSION, "troshkaprojects")
async def project_delete(namespace, name, **_):
    from helpers.managed_power import PowerClient, cleanup_delete, cleanup_intent
    from helpers.native_namespace_cleanup import finish_external

    if finish_external(PowerClient(), namespace, "TroshkaProject"):
        return
    body = _.get("body", {})
    if "troshka.redhat.com/managed-cleanup" in body.get("metadata", {}).get("annotations", {}):
        api = PowerClient()
        root = api.get("TroshkaProject", namespace, name)
        cleanup_intent(root)
        if not cleanup_delete(api, root):
            raise kopf.TemporaryError("Original managed cleanup remains pending", delay=5)
        return
    if "originCheckpoint" in body.get("spec", {}):
        raise CheckpointHold("origin_root_requires_sealed_cleanup")
    logger.info(
        f"TroshkaProject {name} deleting — cleaning up all resources in {namespace}"
    )
    custom_api = guard_client(client.CustomObjectsApi())
    core_api = guard_client(client.CoreV1Api())
    batch_api = guard_client(client.BatchV1Api())

    # Reclaim mid-capture temps BEFORE other deletes — VolumeSnapshot finalizers
    # otherwise stick the namespace Terminating and leak Ceph capacity.
    _abort_pattern_capture_temps(core_api, custom_api, batch_api, namespace)

    # Force-delete VMIs first (immediate, no graceful shutdown wait)
    _delete_custom_resources(
        custom_api,
        _KUBEVIRT_GROUP,
        "v1",
        "virtualmachineinstances",
        namespace,
        "VMI",
        grace_period=0,
    )
    _delete_custom_resources(
        custom_api,
        _KUBEVIRT_GROUP,
        "v1",
        "virtualmachines",
        namespace,
        "KubeVirt VM",
    )
    _delete_custom_resources(
        custom_api,
        _CDI_API_GROUP,
        "v1beta1",
        "datavolumes",
        namespace,
        "DataVolume",
    )
    # Child TroshkaVM first (disk/PVC reclaim) — TroshkaNetwork later, after
    # Multus pods are drained, so network_delete does not remove NADs early.
    _delete_custom_resources(
        custom_api,
        CRD_GROUP,
        CRD_VERSION,
        "troshkavms",
        namespace,
        "TroshkaVM",
    )

    # Drain Multus-attached workloads BEFORE deleting NADs — CNI DEL against a
    # missing OVN secondary NAD is a known OVN-K failure mode.
    _delete_namespaced_deployments(namespace)
    _force_delete_namespaced_pods(namespace)
    _wait_namespaced_pods_gone(namespace)

    _delete_custom_resources(
        custom_api,
        CRD_GROUP,
        CRD_VERSION,
        "troshkanetworks",
        namespace,
        "TroshkaNetwork",
    )
    _delete_custom_resources(
        custom_api,
        "k8s.cni.cncf.io",
        "v1",
        "network-attachment-definitions",
        namespace,
        "NAD",
    )
    _delete_custom_resources(
        custom_api,
        _ROUTE_API,
        "v1",
        "routes",
        namespace,
        "Route",
    )
    _delete_custom_resources(
        custom_api,
        CRD_GROUP,
        CRD_VERSION,
        "troshkancephs",
        namespace,
        "TroshkaCeph",
    )

    _delete_namespaced_services(namespace)
    _delete_namespaced_pvcs(namespace)
    _wait_namespaced_services_gone(namespace)

    _remove_sa_from_sccs(
        custom_api,
        namespace,
        "troshka-network",
        ("troshka-network-pods", "troshka-gateway"),
    )
    _remove_sa_from_sccs(custom_api, namespace, "troshka-bmc", ("troshka-gateway",))
    _remove_sa_from_sccs(
        custom_api, namespace, "troshka-recert", ("troshka-privileged-jobs",)
    )

    logger.info(f"TroshkaProject {name} cleanup complete")


@kopf.on.update(CRD_GROUP, CRD_VERSION, "troshkaprojects")
@managed_producer(project=True, reconcile=True)
async def project_update(status, meta, namespace, name, patch, **_):
    annotations = meta.get("annotations", {}) or {}

    file_pull_json = annotations.get(FILE_PULL_ANNOTATION)
    if file_pull_json:
        try:
            fp_config = json.loads(file_pull_json)
        except (json.JSONDecodeError, TypeError) as e:
            logger.exception(f"Invalid file-pull annotation JSON on {name}: {e}")
            return
        # Idempotency: skip if this exact request was already serviced.
        served = (status.get("filePull") or {}).get("requestId")
        if served and served == fp_config.get("requestId"):
            return
        await _handle_file_pull(fp_config, namespace, name)
        return

    await _dispatch_capture(status, annotations, namespace, name, patch)


async def _dispatch_capture(status, annotations, namespace, name, patch):
    capture_json = annotations.get(CAPTURE_ANNOTATION)
    if not capture_json:
        return

    phase = status.get("phase", "")
    if (phase in {"CaptureComplete", "CaptureError"} and participating()
            and snapshot_workflow.pending("capture") is None):
        return
    if phase == "Capturing":
        if not participating():
            return
        root, _, _ = snapshot_workflow._context()
        if not snapshot_workflow.capture_resumable(root):
            return

    logger.info(f"Capture annotation detected on {name}, starting capture")
    try:
        capture_config = json.loads(capture_json)
    except (json.JSONDecodeError, TypeError) as e:
        logger.exception(f"Invalid capture annotation JSON on {name}: {e}")
        return

    await _handle_capture(capture_config, namespace, name, patch)


@kopf.on.resume(CRD_GROUP, CRD_VERSION, "troshkaprojects")
@managed_producer(project=True, reconcile=True)
async def project_managed_power_resume(body, namespace, **_):
    """Recover durable stop intent before any timer or child producer runs."""
    if not participating():
        return
    root, _namespace, _api = snapshot_workflow._context()
    if root.get("status", {}).get("phase") not in {"Capturing", "CaptureComplete", "CaptureError"}:
        return
    if snapshot_workflow.capture_resumable(root):
        await _dispatch_capture(root.get("status", {}),
                                root["metadata"].get("annotations", {}),
                                namespace, root["metadata"]["name"], _["patch"])
