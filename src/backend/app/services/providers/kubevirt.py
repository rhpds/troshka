import logging
import os
import re
import time
from contextlib import contextmanager
from typing import Any, cast

import yaml

from app.core.logging_utils import sanitize_log
from app.services import quota_operations
from app.services.providers.base import ProviderDriver
from app.services.providers.base_namespace_grants import (
    BaseNamespaceGrantsError,
    BaseNamespaceGrantsModeError,
    base_namespace_grants_mode,
    verify_base_binding,
    verify_existing_namespace,
)

logger = logging.getLogger(__name__)

CRD_GROUP = "troshka.redhat.com"
CRD_VERSION = "v1alpha1"
CACHE_NAMESPACE = "troshka-cache"
_KUBEMACPOOL_VM_IGNORE_LABEL = "mutatevirtualmachines.kubemacpool.io"
_KUBEVIRT_API_GROUP = "kubevirt.io"
_QEMU_SESSION_URI = "qemu:///session"
_ROUTE_API = "route.openshift.io"
_ROUTE_API_VERSION = "route.openshift.io/v1"
_HAPROXY_TIMEOUT_ANNOTATION = "haproxy.router.openshift.io/timeout"
_SNAPSHOT_API_GROUP = "snapshot.storage.k8s.io"
# Pattern capture / file-pull temp PVCs. Mid-destroy without reclaiming these
# leaves TiB on the shared Ceph pool (export-/scratch- clones + snapshots).
_CAPTURE_TEMP_PVC_PREFIXES = ("export-", "scratch-", "ceph-export-", "filepull-")
# destroy_project: wait for TroshkaProject finalizer before Namespace delete.
# 90 * 2s = 3 min — long enough for VMI/DV/Route cleanup; never delete NS early.
_PROJECT_CR_GONE_ATTEMPTS = 90
_PROJECT_CR_GONE_SLEEP_S = 2
_NS_SERVICES_GONE_ATTEMPTS = 30
_NS_SERVICES_GONE_SLEEP_S = 2
_TROSHKA_NS_PREFIX = "troshka-"
_NS_RBAC_CONTINUE_MSG = "Failed to ensure namespaced RBAC in %s (continuing)"


def patch_kubevirt_run_strategy(custom_api, namespace, kv_name, strategy: str):
    """Set KubeVirt runStrategy, clearing deprecated spec.running if present."""
    patch_ops = [{"op": "add", "path": "/spec/runStrategy", "value": strategy}]
    try:
        vm = custom_api.get_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            name=kv_name,
        )
        if vm.get("spec", {}).get("running") is not None:
            patch_ops.insert(0, {"op": "remove", "path": "/spec/running"})
    except Exception:
        pass
    custom_api.patch_namespaced_custom_object(
        group=_KUBEVIRT_API_GROUP,
        version="v1",
        namespace=namespace,
        plural="virtualmachines",
        name=kv_name,
        body=patch_ops,
        _content_type="application/json-patch+json",
    )


OPERATOR_DIR = os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "..", "operator"
)
PROVIDER_RBAC_PATH = os.path.normpath(
    os.path.join(OPERATOR_DIR, "..", "..", "infra", "ocpvirt-rbac.yaml")
)


def _operator_ns(provider):
    return provider.get_credentials().get("namespace", "troshka-operator")


def _project_ns(provider, project_id):
    creds = provider.get_credentials()
    prefix = creds.get("project_prefix", "troshka-")
    return f"{prefix}{project_id[:8]}"


def _strip_namespaced_cr_finalizers(
    custom_api, group: str, version: str, plural: str, namespace: str, name: str
) -> None:
    """Best-effort: clear finalizers then delete a namespaced CR."""
    from kubernetes.client.exceptions import ApiException

    try:
        custom_api.patch_namespaced_custom_object(
            group=group,
            version=version,
            namespace=namespace,
            plural=plural,
            name=name,
            body={"metadata": {"finalizers": None}},
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning("Failed to strip finalizers on %s/%s: %s", plural, name, e)
    try:
        custom_api.delete_namespaced_custom_object(
            group=group,
            version=version,
            namespace=namespace,
            plural=plural,
            name=name,
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning("Failed to delete %s/%s: %s", plural, name, e)


def _list_volume_snapshots(custom_api, namespace: str):
    """List VolumeSnapshots in namespace, or None if the API is unavailable."""
    from kubernetes.client.exceptions import ApiException

    try:
        return custom_api.list_namespaced_custom_object(
            group=_SNAPSHOT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="volumesnapshots",
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning("Failed to list VolumeSnapshots in %s: %s", namespace, e)
        return None
    except Exception:
        logger.warning("Failed to list VolumeSnapshots in %s", namespace, exc_info=True)
        return None


def _clear_one_volume_snapshot(custom_api, namespace: str, name: str) -> None:
    logger.info("Clearing VolumeSnapshot %s/%s", namespace, name)
    _strip_namespaced_cr_finalizers(
        custom_api,
        _SNAPSHOT_API_GROUP,
        "v1",
        "volumesnapshots",
        namespace,
        name,
    )


def _list_volume_snapshot_contents(custom_api):
    """List cluster VolumeSnapshotContents, or None if the API is unavailable."""
    from kubernetes.client.exceptions import ApiException

    try:
        return custom_api.list_cluster_custom_object(
            group=_SNAPSHOT_API_GROUP,
            version="v1",
            plural="volumesnapshotcontents",
        )
    except ApiException as e:
        if e.status not in (404, 403):
            logger.warning("Failed to list VolumeSnapshotContents: %s", e)
        return None
    except Exception:
        logger.warning("Failed to list VolumeSnapshotContents", exc_info=True)
        return None


def _clear_one_volume_snapshot_content(custom_api, cname: str) -> None:
    from kubernetes.client.exceptions import ApiException

    try:
        custom_api.patch_cluster_custom_object(
            group=_SNAPSHOT_API_GROUP,
            version="v1",
            plural="volumesnapshotcontents",
            name=cname,
            body={"metadata": {"finalizers": None}},
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning(
                "Failed to strip VolumeSnapshotContent %s finalizers: %s",
                cname,
                e,
            )
    try:
        custom_api.delete_cluster_custom_object(
            group=_SNAPSHOT_API_GROUP,
            version="v1",
            plural="volumesnapshotcontents",
            name=cname,
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning("Failed to delete VolumeSnapshotContent %s: %s", cname, e)


def _clear_volume_snapshot_contents_for_ns(custom_api, namespace: str) -> None:
    contents = _list_volume_snapshot_contents(custom_api)
    if contents is None:
        return
    for item in dict(contents).get("items", []) or []:  # type: ignore[call-overload]
        meta = item.get("metadata") or {}
        ref = (item.get("spec") or {}).get("volumeSnapshotRef") or {}
        if ref.get("namespace") != namespace:
            continue
        cname = meta.get("name")
        if not cname:
            continue
        logger.info("Clearing VolumeSnapshotContent %s (ns=%s)", cname, namespace)
        _clear_one_volume_snapshot_content(custom_api, cname)


def _cleanup_volume_snapshots(custom_api, namespace: str) -> None:
    """Delete VolumeSnapshots (+ Contents) that block namespace / PVC reclaim.

    CSI snapshot finalizers commonly leave troshka-* namespaces Terminating
    after a mid-capture destroy; stripping them unblocks PVC→RBD reclaim.
    """
    snaps = _list_volume_snapshots(custom_api, namespace)
    if snaps is None:
        return

    for item in dict(snaps).get("items", []) or []:  # type: ignore[call-overload]
        name = (item.get("metadata") or {}).get("name")
        if name:
            _clear_one_volume_snapshot(custom_api, namespace, name)

    _clear_volume_snapshot_contents_for_ns(custom_api, namespace)


def _strip_pvc_finalizers(core_api, namespace: str, name: str) -> None:
    from kubernetes.client.exceptions import ApiException

    try:
        core_api.patch_namespaced_persistent_volume_claim(
            name=name,
            namespace=namespace,
            body={"metadata": {"finalizers": None}},
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning(
                "Failed to strip PVC %s/%s finalizers: %s",
                namespace,
                name,
                e,
            )


def _delete_one_capture_temp_pvc(core_api, namespace: str, pvc) -> None:
    """Strip finalizers and delete one capture/file-pull temp PVC."""
    from kubernetes.client.exceptions import ApiException

    name = getattr(getattr(pvc, "metadata", None), "name", None) or ""
    if not name.startswith(_CAPTURE_TEMP_PVC_PREFIXES):
        return
    fins = list(getattr(pvc.metadata, "finalizers", None) or [])
    if fins:
        _strip_pvc_finalizers(core_api, namespace, name)
    try:
        core_api.delete_namespaced_persistent_volume_claim(
            name=name, namespace=namespace
        )
        logger.info("Deleted capture temp PVC %s/%s", namespace, name)
    except ApiException as e:
        if e.status != 404:
            logger.warning(
                "Failed to delete capture temp PVC %s/%s: %s", namespace, name, e
            )


def _cleanup_capture_temp_pvcs(core_api, namespace: str) -> None:
    """Delete pattern-capture / file-pull temp PVCs (strip finalizers first)."""
    from kubernetes.client.exceptions import ApiException

    try:
        listed = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    except ApiException as e:
        if e.status != 404:
            logger.warning("Failed to list PVCs in %s: %s", namespace, e)
        return
    except Exception:
        logger.warning("Failed to list PVCs in %s", namespace, exc_info=True)
        return

    for pvc in getattr(listed, "items", None) or []:
        _delete_one_capture_temp_pvc(core_api, namespace, pvc)


def _cleanup_pattern_capture_temps(provider, namespace: str) -> None:
    """Reclaim pattern-capture temps before namespace deletion.

    Destroy while Capturing previously skipped operator ``_cleanup_capture_resources``,
    leaving export/scratch PVCs and VolumeSnapshots that stuck namespace GC and
    leaked shared Ceph capacity.
    """
    custom_api, core_api, _ = _get_k8s_clients(provider)
    logger.info("Cleaning pattern-capture temps in %s", namespace)
    _cleanup_volume_snapshots(custom_api, namespace)
    _cleanup_capture_temp_pvcs(core_api, namespace)


def _pv_rbd_target(pv) -> dict[str, str] | None:
    """Extract {pool, image, pv} from a CSI RBD PersistentVolume, or None."""
    import re

    spec = getattr(pv, "spec", None)
    csi = getattr(spec, "csi", None) if spec else None
    if not csi:
        return None
    pv_name = getattr(getattr(pv, "metadata", None), "name", "") or ""
    attrs = getattr(csi, "volume_attributes", None) or {}
    if hasattr(attrs, "items") and not isinstance(attrs, dict):
        attrs = dict(attrs)
    handle = getattr(csi, "volume_handle", None) or ""
    driver = getattr(csi, "driver", "") or ""
    if "rbd.csi.ceph.com" not in driver:
        return None
    image = attrs.get("imageName") or ""
    if not image:
        m = re.search(
            r"(csi-vol-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            handle,
        )
        image = m.group(1) if m else ""
    if not image:
        return None
    pool = attrs.get("pool") or "ocs-storagecluster-cephblockpool"
    return {"pv": pv_name, "pool": pool, "image": image}


def _delete_persistent_volume(core_api, pv_name: str) -> bool:
    """Strip finalizers and delete a PV. Returns True if deleted or already gone."""
    from kubernetes.client.exceptions import ApiException

    try:
        core_api.patch_persistent_volume(
            name=pv_name, body={"metadata": {"finalizers": None}}
        )
    except ApiException as e:
        if e.status == 404:
            return True
        logger.warning("Failed to strip PV %s finalizers: %s", pv_name, e)
    try:
        core_api.delete_persistent_volume(name=pv_name)
        logger.info("Deleted PersistentVolume %s", pv_name)
        return True
    except ApiException as e:
        if e.status == 404:
            return True
        logger.warning("Failed to delete PV %s: %s", pv_name, e)
        return False


def _cleanup_project_persistent_volumes(core_api, namespace: str) -> list[dict]:
    """Delete PVs whose claimRef.namespace matches the project namespace.

    Call after (or while) destroying a project so Released/Bound PVs do not
    leave RBD images behind once the namespace is gone. Returns RBD targets
    ``{pv, pool, image}`` for optional toolbox reclaim.
    """
    from kubernetes.client.exceptions import ApiException

    targets: list[dict] = []
    try:
        listed = core_api.list_persistent_volume()
    except ApiException as e:
        logger.warning("Failed to list PVs for %s cleanup: %s", namespace, e)
        return targets
    except Exception:
        logger.warning("Failed to list PVs for %s cleanup", namespace, exc_info=True)
        return targets

    for pv in getattr(listed, "items", None) or []:
        claim = getattr(getattr(pv, "spec", None), "claim_ref", None)
        claim_ns = getattr(claim, "namespace", None) if claim else None
        if claim_ns != namespace:
            continue
        pv_name = getattr(getattr(pv, "metadata", None), "name", "") or ""
        tgt = _pv_rbd_target(pv)
        if tgt:
            targets.append(tgt)
        if pv_name:
            _delete_persistent_volume(core_api, pv_name)
    if targets:
        logger.info("Destroy %s: removed %d project PV(s)", namespace, len(targets))
    return targets


def _troshka_orphan_ns_suffix(claim_ns: str | None) -> str | None:
    """Return the 8-hex project prefix if claim_ns looks like troshka-<8hex>."""
    if not claim_ns or not claim_ns.startswith("troshka-"):
        return None
    suffix = claim_ns[len("troshka-") :]
    if len(suffix) != 8 or any(c not in "0123456789abcdef" for c in suffix):
        return None
    return suffix


def _orphan_pv_entry(pv, phase: str, claim, claim_ns: str) -> dict:
    tgt = _pv_rbd_target(pv) or {}
    return {
        "pv": getattr(pv.metadata, "name", ""),
        "phase": phase,
        "namespace": claim_ns,
        "claim": getattr(claim, "name", "") if claim else "",
        "pool": tgt.get("pool", ""),
        "image": tgt.get("image", ""),
    }


def list_orphan_troshka_pvs(core_api, known_prefixes: set[str]) -> list[dict]:
    """Released/Failed PVs claiming a troshka-<8hex> ns with no matching project.

    These are DB-proven Troshka leftovers (claimRef names the project namespace).
    """
    from kubernetes.client.exceptions import ApiException

    orphans: list[dict] = []
    try:
        listed = core_api.list_persistent_volume()
    except ApiException:
        return orphans
    for pv in getattr(listed, "items", None) or []:
        phase = getattr(getattr(pv, "status", None), "phase", "") or ""
        if phase not in ("Released", "Failed"):
            continue
        claim = getattr(getattr(pv, "spec", None), "claim_ref", None)
        claim_ns = getattr(claim, "namespace", None) if claim else None
        suffix = _troshka_orphan_ns_suffix(claim_ns)
        if suffix is None or claim_ns is None or suffix in known_prefixes:
            continue
        orphans.append(_orphan_pv_entry(pv, phase, claim, claim_ns))
    return orphans


def _project_cr_still_present(custom_api, namespace: str, cr_name: str) -> bool:
    """True when TroshkaProject CR is still readable (finalizer may be running)."""
    try:
        custom_api.get_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
            name=cr_name,
        )
        return True
    except Exception:
        return False


def _wait_for_project_cr_gone(custom_api, namespace: str, cr_name: str) -> bool:
    """Poll until TroshkaProject is gone. Returns False on timeout."""
    for _ in range(_PROJECT_CR_GONE_ATTEMPTS):
        if not _project_cr_still_present(custom_api, namespace, cr_name):
            return True
        time.sleep(_PROJECT_CR_GONE_SLEEP_S)
    return not _project_cr_still_present(custom_api, namespace, cr_name)


def _namespace_deleting_or_gone(core_api, namespace: str) -> bool:
    """Resume namespace recovery without depending on deleted RoleBindings."""
    from kubernetes.client.exceptions import ApiException

    try:
        ns = core_api.read_namespace(name=namespace)
    except ApiException as exc:
        if exc.status == 404:
            return True
        raise
    return bool(ns.metadata and ns.metadata.deletion_timestamp)


def _wait_for_network_crs_gone(custom_api, namespace: str) -> bool:
    """Keep namespace RBAC alive until child network finalizers finish.

    The project handler requests network deletion but does not wait for it.
    API failures must propagate: an unreadable list is not an empty list.
    """
    for attempt in range(_PROJECT_CR_GONE_ATTEMPTS + 1):
        networks = custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkanetworks",
        )["items"]
        if not networks:
            return True
        if attempt < _PROJECT_CR_GONE_ATTEMPTS:
            time.sleep(_PROJECT_CR_GONE_SLEEP_S)
    return False


def _list_ns_service_names(core_api, namespace: str) -> list[str]:
    try:
        listed = core_api.list_namespaced_service(namespace=namespace)
    except Exception:
        return []
    names = []
    for svc in getattr(listed, "items", None) or []:
        name = getattr(getattr(svc, "metadata", None), "name", "") or ""
        if name:
            names.append(name)
    return names


def _delete_namespaced_services(core_api, namespace: str) -> None:
    for name in _list_ns_service_names(core_api, namespace):
        try:
            core_api.delete_namespaced_service(
                name=name, namespace=namespace, grace_period_seconds=0
            )
        except Exception:
            logger.warning(
                "Failed to delete Service %s/%s during destroy", namespace, name
            )


def _wait_for_ns_services_gone(core_api, namespace: str) -> bool:
    for _ in range(_NS_SERVICES_GONE_ATTEMPTS):
        if not _list_ns_service_names(core_api, namespace):
            return True
        time.sleep(_NS_SERVICES_GONE_SLEEP_S)
    return not _list_ns_service_names(core_api, namespace)


def _namespace_missing_cached(core_api, ns: str, cache: dict[str, bool]) -> bool:
    """Return True if namespace is 404; cache results per ns."""
    from kubernetes.client.exceptions import ApiException

    if ns in cache:
        return cache[ns]
    try:
        core_api.read_namespace(name=ns)
        cache[ns] = False
    except ApiException as e:
        cache[ns] = e.status == 404
    except Exception:
        cache[ns] = False
    return cache[ns]


def list_orphan_troshka_namespaced_services(core_api) -> list[tuple[str, str]]:
    """Return ``(namespace, name)`` for Services in missing troshka-* namespaces."""
    try:
        listed = core_api.list_service_for_all_namespaces()
    except Exception as e:
        logger.warning("List orphan Troshka Services failed: %s", e)
        return []

    orphans: list[tuple[str, str]] = []
    ns_missing: dict[str, bool] = {}
    for svc in getattr(listed, "items", None) or []:
        meta = getattr(svc, "metadata", None)
        if not meta:
            continue
        ns = getattr(meta, "namespace", "") or ""
        name = getattr(meta, "name", "") or ""
        if not ns.startswith(_TROSHKA_NS_PREFIX) or not name:
            continue
        if _namespace_missing_cached(core_api, ns, ns_missing):
            orphans.append((ns, name))
    return orphans


def gc_orphan_troshka_namespaced_services(core_api) -> int:
    """Delete Troshka Services whose Namespace object is already gone.

    Orphan Services (NS NotFound, Service still in etcd) crash OVN node gateway
    init on reboot: ``failed to get namespace "troshka-…"``.
    """
    removed = 0
    for ns, name in list_orphan_troshka_namespaced_services(core_api):
        try:
            core_api.delete_namespaced_service(
                name=name, namespace=ns, grace_period_seconds=0
            )
            removed += 1
            logger.warning(
                "GC: deleted orphan Service %s/%s (Namespace missing)", ns, name
            )
        except Exception as e:
            logger.warning("GC: failed to delete orphan Service %s/%s: %s", ns, name, e)
    return removed


def _pv_capacity_storage(pv) -> str:
    capacity = getattr(getattr(pv, "spec", None), "capacity", None) or {}
    if hasattr(capacity, "get"):
        return capacity.get("storage", "") or ""
    return getattr(capacity, "storage", "") if capacity else ""


def _available_unclaimed_rbd_entry(pv) -> dict | None:
    """Build a report entry for an Available unclaimed RBD PV, or None."""
    phase = getattr(getattr(pv, "status", None), "phase", "") or ""
    if phase != "Available":
        return None
    claim = getattr(getattr(pv, "spec", None), "claim_ref", None)
    if claim and getattr(claim, "namespace", None):
        return None
    tgt = _pv_rbd_target(pv)
    if not tgt:
        return None
    return {
        "pv": tgt["pv"],
        "phase": phase,
        "size": _pv_capacity_storage(pv),
        "pool": tgt["pool"],
        "image": tgt["image"],
    }


def list_unclaimed_available_rbd_pvs(core_api) -> list[dict]:
    """Available RBD PVs with no claimRef — report-only (not DB-proven Troshka)."""
    from kubernetes.client.exceptions import ApiException

    found: list[dict] = []
    try:
        listed = core_api.list_persistent_volume()
    except ApiException:
        return found
    for pv in getattr(listed, "items", None) or []:
        entry = _available_unclaimed_rbd_entry(pv)
        if entry:
            found.append(entry)
    return found


def _rook_toolbox_exec(core_api, command: list[str], *, timeout_s: int = 120) -> str:
    """Run a command in the openshift-storage rook-ceph-tools pod."""
    from kubernetes.stream import stream as k8s_stream

    pods = core_api.list_namespaced_pod(
        namespace="openshift-storage",
        label_selector="app=rook-ceph-tools",
    )
    items = list(getattr(pods, "items", None) or [])
    running = [
        p
        for p in items
        if getattr(getattr(p, "status", None), "phase", "") == "Running"
    ]
    if not running:
        raise RuntimeError("No running rook-ceph-tools pod in openshift-storage")
    resp = k8s_stream(
        core_api.connect_get_namespaced_pod_exec,
        running[0].metadata.name,
        "openshift-storage",
        command=command,
        stderr=True,
        stdout=True,
        stdin=False,
        tty=False,
        _preload_content=False,
    )
    stdout = ""
    stderr = ""
    while resp.is_open():
        resp.update(timeout=timeout_s)
        if resp.peek_stdout():
            stdout += resp.read_stdout()
        if resp.peek_stderr():
            stderr += resp.read_stderr()
    resp.close()
    if stderr and not stdout:
        raise RuntimeError(stderr.strip()[:500])
    return (stdout or stderr).strip()


def reclaim_rbd_images(core_api, targets: list[dict]) -> list[dict]:
    """Delete RBD images (and trash clone children) via rook-ceph-tools.

    Each target is ``{pool, image}`` from a Troshka-orphan PV. Removes CSI
    snapshot clone chains that block ``rbd rm`` after mid-capture destroy.
    """
    import shlex

    results: list[dict] = []
    for t in targets:
        pool = t.get("pool") or "ocs-storagecluster-cephblockpool"
        image = t.get("image") or ""
        if not image:
            continue
        qp, qi = shlex.quote(pool), shlex.quote(image)
        script = (
            f"POOL={qp}; IMG={qi}; "
            'if ! rbd info "$POOL/$IMG" >/dev/null 2>&1; then echo GONE; exit 0; fi; '
            'rbd children --all "$POOL/$IMG" 2>/dev/null | while read -r line; do '
            '  [ -z "$line" ] && continue; '
            "  tid=$(echo \"$line\" | sed -n 's/.*trash \\([0-9a-f]*\\).*/\\1/p'); "
            '  [ -n "$tid" ] && timeout 120 rbd trash rm "$POOL/$tid" >/dev/null 2>&1 || true; '
            "done; "
            'timeout 60 rbd snap purge "$POOL/$IMG" >/dev/null 2>&1 || true; '
            'if timeout 120 rbd rm "$POOL/$IMG" >/dev/null 2>&1; then echo OK; '
            'elif timeout 30 rbd trash mv "$POOL/$IMG" >/dev/null 2>&1; then echo TRASH; '
            "else echo FAIL; fi"
        )
        try:
            out = _rook_toolbox_exec(core_api, ["bash", "-c", script], timeout_s=300)
            status = "ok"
            for token in ("GONE", "OK", "TRASH", "FAIL"):
                if token in out.split():
                    status = token.lower()
                    break
            results.append(
                {"pool": pool, "image": image, "status": status, "detail": out[-200:]}
            )
        except Exception as e:
            results.append(
                {
                    "pool": pool,
                    "image": image,
                    "status": "error",
                    "detail": str(e)[:200],
                }
            )
    return results


def _strip_namespaced_core_finalizers(
    list_fn, patch_fn, namespace: str, kind: str
) -> None:
    """Strip finalizers from all namespaced core objects of one kind."""
    from kubernetes.client.exceptions import ApiException

    try:
        listed = list_fn(namespace=namespace)
    except ApiException as e:
        if e.status != 404:
            logger.warning("Failed to list %ss in %s: %s", kind, namespace, e)
        return
    for obj in getattr(listed, "items", None) or []:
        fins = list(getattr(obj.metadata, "finalizers", None) or [])
        if not fins:
            continue
        name = obj.metadata.name
        try:
            patch_fn(
                name=name,
                namespace=namespace,
                body={"metadata": {"finalizers": None}},
            )
            logger.info("Stripped finalizers from %s/%s", kind, name)
        except ApiException as e:
            if e.status != 404:
                logger.warning("Failed to strip %s/%s finalizers: %s", kind, name, e)


def _strip_rook_crs(custom_api, namespace: str) -> None:
    for plural, name in (
        ("cephblockpools", "troshka-ceph-pool"),
        ("cephclusters", "troshka-ceph"),
    ):
        _strip_namespaced_cr_finalizers(
            custom_api, "ceph.rook.io", "v1", plural, namespace, name
        )


def _network_dependencies_remain(custom_api, core_api, apps_api, namespace):
    """Fail closed on API errors; never release network cleanup over live users."""
    for list_fn in (
        core_api.list_namespaced_pod,
        core_api.list_namespaced_persistent_volume_claim,
        core_api.list_namespaced_config_map,
        core_api.list_namespaced_service,
        apps_api.list_namespaced_deployment,
    ):
        if list_fn(namespace=namespace).items:
            return True
    for group, version, plural in (
        (CRD_GROUP, CRD_VERSION, "troshkaprojects"),
        ("kubevirt.io", "v1", "virtualmachines"),
        ("kubevirt.io", "v1", "virtualmachineinstances"),
        ("cdi.kubevirt.io", "v1beta1", "datavolumes"),
        ("k8s.cni.cncf.io", "v1", "network-attachment-definitions"),
    ):
        if custom_api.list_namespaced_custom_object(
            group=group, version=version, plural=plural, namespace=namespace
        )["items"]:
            return True
    return False


def _remove_network_scc_users(custom_api, namespace):
    """Finish the network handler's cluster-scoped cleanup with optimistic locking."""
    from kubernetes.client.exceptions import ApiException

    sa_ref = f"system:serviceaccount:{namespace}:troshka-network"
    for name in ("troshka-network-pods", "troshka-gateway"):
        args = dict(
            group="security.openshift.io",
            version="v1",
            plural="securitycontextconstraints",
            name=name,
        )
        try:
            scc = custom_api.get_cluster_custom_object(**args)
        except ApiException as exc:
            if exc.status == 404:
                continue
            raise
        users = scc.get("users") or []
        if sa_ref in users:
            custom_api.patch_cluster_custom_object(
                **args,
                body={
                    "metadata": {"resourceVersion": scc["metadata"]["resourceVersion"]},
                    "users": [user for user in users if user != sa_ref],
                },
            )


def _retry_network_cleanup(provider, project_id) -> bool:
    """Recover orphaned network finalizers only after all dependencies are gone.

    The caller bounds retries. Errors (including conflicts) leave finalizers in
    place for the next attempt; unrelated finalizers are always preserved.
    """
    from typing import Any, cast

    from kubernetes import client

    custom_api, core_api, api_client = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    ns = cast(client.V1Namespace, core_api.read_namespace(name=namespace))
    if ns.metadata is None or not ns.metadata.deletion_timestamp:
        return False
    networks = cast(
        dict[str, Any],
        custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            plural="troshkanetworks",
            namespace=namespace,
        ),
    )["items"]
    pending = [
        n["metadata"]
        for n in networks
        if n["metadata"].get("deletionTimestamp")
        and "troshka.redhat.com/finalizer" in n["metadata"].get("finalizers", [])
    ]
    if not pending or _network_dependencies_remain(
        custom_api, core_api, client.AppsV1Api(api_client), namespace
    ):
        return False
    _remove_network_scc_users(custom_api, namespace)
    for meta in pending:
        custom_api.patch_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            plural="troshkanetworks",
            namespace=namespace,
            name=meta["name"],
            body={
                "metadata": {
                    "resourceVersion": meta["resourceVersion"],
                    "finalizers": [
                        f
                        for f in meta["finalizers"]
                        if f != "troshka.redhat.com/finalizer"
                    ],
                }
            },
        )
        logger.info("Recovered network cleanup for %s/%s", namespace, meta["name"])
    return True


def _force_clear_rook_finalizers(provider, project_id) -> None:
    """Strip Rook / snapshot / PVC finalizers that leave namespaces Terminating.

    CephCluster / CephBlockPool / disaster-protection Secret finalizers only
    clear while the per-ns rook-operator is healthy. VolumeSnapshot finalizers
    similarly stick after mid-capture destroy. Clear both so namespace GC can finish.
    """
    custom_api, core_api, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    logger.info("Clearing stuck finalizers in %s", namespace)

    _strip_rook_crs(custom_api, namespace)
    _strip_namespaced_core_finalizers(
        core_api.list_namespaced_secret,
        core_api.patch_namespaced_secret,
        namespace,
        "Secret",
    )
    _strip_namespaced_core_finalizers(
        core_api.list_namespaced_config_map,
        core_api.patch_namespaced_config_map,
        namespace,
        "ConfigMap",
    )
    _strip_namespaced_core_finalizers(
        core_api.list_namespaced_persistent_volume_claim,
        core_api.patch_namespaced_persistent_volume_claim,
        namespace,
        "PVC",
    )
    # Mid-capture leftovers: VolumeSnapshots + Contents (and any remaining
    # export-/scratch- PVCs the PVC strip above did not delete).
    _cleanup_volume_snapshots(custom_api, namespace)
    _cleanup_capture_temp_pvcs(core_api, namespace)
    # PVs claiming this namespace (Released while Terminating).
    _cleanup_project_persistent_volumes(core_api, namespace)


def _project_namespace_labels(
    project_id: str, guid: str | None = None
) -> dict[str, str]:
    labels = {
        "app": "troshka",
        "troshka-project": project_id[:8],
        _KUBEMACPOOL_VM_IGNORE_LABEL: "ignore",
    }
    # ingress-rhdp-net (and similar) select namespaces with guid Exists.
    labels["guid"] = ((guid or project_id[:8]).strip().lower() or project_id[:8])[:63]
    return labels


_GW_BLOCKED_POD_PORTS = {80: 1080, 443: 1443, 8080: 18080}


def gateway_pod_listen_port(ext_port: int) -> int:
    """TCP port the gateway pod listens on for a given external/LB port.

    OpenShift/OVN rejects inbound connections to some pod-network ports, so the
    gateway socat proxy listens on alternate ports while the LoadBalancer still
    exposes the original external port.
    """
    return _GW_BLOCKED_POD_PORTS.get(ext_port, ext_port)


def ensure_showroom_cluster_service(
    provider, project_id: str, showroom_node_id: str
) -> str:
    """ClusterIP Service for showroom nginx; returns in-namespace DNS name."""
    _, core_api, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    pid = project_id[:8]
    ctr_short = showroom_node_id[:8]
    svc_name = f"showroom-{pid}"
    svc_body = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": svc_name,
            "namespace": namespace,
            "labels": {
                "app": "troshka-showroom",
                "troshka-project": pid,
            },
        },
        "spec": {
            "type": "ClusterIP",
            "selector": {"troshka-pod": ctr_short},
            "ports": [
                {
                    "name": "http",
                    "port": 80,
                    "targetPort": 80,
                    "protocol": "TCP",
                }
            ],
        },
    }
    try:
        core_api.create_namespaced_service(namespace=namespace, body=svc_body)
    except Exception as e:
        if "AlreadyExists" not in str(e):
            raise
    return svc_name


def _get_k8s_clients(provider):
    from kubernetes import client

    creds = provider.get_credentials()
    config = client.Configuration()
    config.host = creds["api_url"]
    config.api_key = {"authorization": f"Bearer {creds['token']}"}
    config.verify_ssl = creds.get("verify_ssl", False)
    api_client = client.ApiClient(config)
    return (
        client.CustomObjectsApi(api_client),
        client.CoreV1Api(api_client),
        client.ApiClient(config),
    )


def _ensure_s3_secret(
    provider,
    namespace,
    s3_config,
    secret_name="s3-credentials",  # pragma: allowlist secret
):
    """Create or update S3 credentials Secret in the given namespace."""
    from kubernetes import client as k8s_client

    _, core_api, _ = _get_k8s_clients(provider)
    secret_data = {
        # CDI source.s3 expects these keys
        "accessKeyId": s3_config.get("access_key_id", ""),
        "secretKey": s3_config.get("secret_access_key", ""),
        # AWS env vars for export jobs
        "AWS_ACCESS_KEY_ID": s3_config.get("access_key_id", ""),
        "AWS_SECRET_ACCESS_KEY": s3_config.get("secret_access_key", ""),
        "AWS_DEFAULT_REGION": s3_config.get("region", "us-east-1"),
    }
    endpoint = s3_config.get("endpoint_url", "")
    if endpoint:
        secret_data["AWS_ENDPOINT_URL"] = endpoint

    try:
        core_api.create_namespaced_secret(
            namespace=namespace,
            body=k8s_client.V1Secret(
                metadata=k8s_client.V1ObjectMeta(name=secret_name),
                string_data=secret_data,
            ),
        )
    except Exception as e:
        if "AlreadyExists" in str(e):
            core_api.patch_namespaced_secret(
                name=secret_name,
                namespace=namespace,
                body=k8s_client.V1Secret(string_data=secret_data),
            )
        else:
            raise


def _is_namespace_terminating(exc: BaseException) -> bool:
    """True when k8s rejected a create because the namespace is being deleted."""
    msg = str(exc)
    return "being terminated" in msg or "NamespaceTerminating" in msg


def _apply_ops_pod_secret(core_api, namespace: str, secret: dict) -> bool:
    """Create-or-recreate the ops-pod/runner config Secret (idempotent).

    On a re-run the Secret already exists. The project provider SA can
    create+delete Secrets but NOT update them (it has no ``update`` verb), so a
    ``replace`` 403s ("cannot update resource secrets"). Delete-then-create
    instead — mirrors :func:`_apply_ops_pod`'s pod delete+recreate. The Secret is
    recreated immediately and before the Pod that mounts it (see
    :func:`create_ops_pod` ordering).

    Returns False when the namespace is terminating (project delete raced the
    create) so callers soft-skip instead of surfacing a 403.
    """
    name = secret["metadata"]["name"]
    try:
        core_api.create_namespaced_secret(namespace=namespace, body=secret)
        return True
    except Exception as e:
        if _is_namespace_terminating(e):
            logger.warning(
                "Ops secret %s: namespace %s terminating; skipping create",
                name,
                namespace,
            )
            return False
        if "AlreadyExists" not in str(e):
            raise
    try:
        core_api.delete_namespaced_secret(name=name, namespace=namespace)
        core_api.create_namespaced_secret(namespace=namespace, body=secret)
        return True
    except Exception as e:
        if _is_namespace_terminating(e):
            logger.warning(
                "Ops secret %s: namespace %s terminating during recreate; skipping",
                name,
                namespace,
            )
            return False
        raise


_OPS_POD_RECREATE_RETRIES = 12
_OPS_POD_RECREATE_SLEEP = 2.0


def _apply_ops_pod(core_api, namespace: str, pod: dict) -> bool:
    """Create the ops Pod, replacing any pre-existing one (pods are immutable).

    Pod deletion is asynchronous (a grace period elapses before the old pod is
    gone), so a naive delete+recreate can hit ``409 AlreadyExists`` while the old
    pod is still ``Terminating``. Delete with ``grace_period_seconds=0`` and
    retry the recreate through the terminating window rather than failing the
    redeploy.

    Returns False when the namespace itself is terminating (project delete race).
    """
    name = pod["metadata"]["name"]
    try:
        core_api.create_namespaced_pod(namespace=namespace, body=pod)
        return True
    except Exception as e:
        if _is_namespace_terminating(e):
            logger.warning(
                "Ops pod %s: namespace %s terminating; skipping create",
                name,
                namespace,
            )
            return False
        if "AlreadyExists" not in str(e):
            raise
    core_api.delete_namespaced_pod(
        name=name, namespace=namespace, grace_period_seconds=0
    )
    return _recreate_ops_pod(core_api, namespace, pod, name)


def _recreate_ops_pod(core_api, namespace: str, pod: dict, name: str) -> bool:
    """Retry the Pod create until the terminating old pod is fully gone."""
    last_error: Exception | None = None
    for _ in range(_OPS_POD_RECREATE_RETRIES):
        try:
            core_api.create_namespaced_pod(namespace=namespace, body=pod)
            return True
        except Exception as e:
            if _is_namespace_terminating(e):
                logger.warning(
                    "Ops pod %s: namespace %s terminating during recreate; skipping",
                    name,
                    namespace,
                )
                return False
            if "AlreadyExists" not in str(e):
                raise
            last_error = e
            time.sleep(_OPS_POD_RECREATE_SLEEP)
    raise RuntimeError(f"Ops pod {name} still terminating after retries: {last_error}")


@quota_operations.unsupported_job
def create_ops_pod(provider, project_id: str, pod: dict, secret: dict) -> str:
    """[LIVE-ENV] Create the ops-pod Secret + Pod in the project namespace.

    The manifests are built by the pure
    :func:`app.services.ocp.ops_pod_scaffold.build_ops_pod_kubevirt_manifests`;
    this only issues the live k8s calls. The Secret (per-cluster install/agent
    configs + pull secret) is created first so its volume mount resolves when the
    Pod starts. Returns the project namespace.

    If the namespace is already terminating (project delete in flight), the create
    is skipped without raising — callers must not treat that as a hard failure.
    """
    from app.services import native_origin_ops

    if native_origin_ops.participates(project_id):
        return native_origin_ops.create_pair(provider, project_id, pod, secret)
    # Serialize the entire launch with native cleanup claim. A precheck alone
    # allows a delayed create to resurrect a writer after off proof.
    with ops_writer_guard(project_id):
        return _create_ops_pod_locked(provider, project_id, pod, secret)


def create_transient_pod(provider, project_id: str, pod: dict, secret: dict) -> str:
    """Create an unpaired, ephemeral Pod + Secret in the project namespace.

    Workload runners are not the project's native support pair: they have their
    own per-run lifecycle and the run service deletes them by name. Native
    origin custody still requires the create to be serialized with cleanup, so
    reuse the writer guard without registering an origin support operation.
    """
    with ops_writer_guard(project_id):
        return _create_ops_pod_locked(provider, project_id, pod, secret)


@contextmanager
def ops_writer_guard(project_id):
    from app.core.database import SessionLocal
    from app.services.quota_cleanup import _native_lock, guard_pending

    with SessionLocal() as db:
        project, _ = _native_lock(db, project_id)
        guard_pending(db, project)
        yield


def _create_ops_pod_locked(provider, project_id, pod, secret):
    _, core_api, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    if not _apply_ops_pod_secret(core_api, namespace, secret):
        return namespace
    if _apply_ops_pod(core_api, namespace, pod):
        logger.info(
            "Ops pod %s: created Pod %s + Secret in %s",
            project_id[:8],
            pod["metadata"]["name"],
            namespace,
        )
    return namespace


def _apply_crds(ext_api, operator_dir):
    """Load CRD YAML files and create-or-update them on the cluster."""
    from kubernetes.client.exceptions import ApiException

    crd_files = [
        os.path.join(operator_dir, "crds", "troshkaproject.yaml"),
        os.path.join(operator_dir, "crds", "troshkanetwork.yaml"),
        os.path.join(operator_dir, "crds", "troshkavm.yaml"),
        os.path.join(operator_dir, "crds", "troshkanceph.yaml"),
    ]
    for crd_path in crd_files:
        with open(crd_path) as f:
            crd_body = yaml.safe_load(f)
        try:
            ext_api.create_custom_resource_definition(body=crd_body)
            logger.info(f"Created CRD {crd_body['metadata']['name']}")
        except ApiException as e:
            if e.status == 409:
                ext_api.patch_custom_resource_definition(
                    name=crd_body["metadata"]["name"], body=crd_body
                )
                logger.info(f"Updated CRD {crd_body['metadata']['name']}")
            else:
                raise


def _ensure_operator_crds(provider):
    """Create or patch Troshka CRDs before deploy/operator updates."""
    from kubernetes import client

    _, _, api_client = _get_k8s_clients(provider)
    ext_api = client.ApiextensionsV1Api(api_client)
    _apply_crds(ext_api, os.path.normpath(OPERATOR_DIR))


def _ensure_cache_s3_secrets(provider, s3_config, central_s3=None, obc_s3=None):
    """Mirror S3 credentials into troshka-cache for CDI golden-image imports."""
    from kubernetes import client as k8s_client

    _, core_api, _ = _get_k8s_clients(provider)
    try:
        core_api.create_namespace(
            body=k8s_client.V1Namespace(
                metadata=k8s_client.V1ObjectMeta(
                    name=CACHE_NAMESPACE,
                    labels={"app": "troshka-cache"},
                )
            )
        )
    except Exception as e:
        if "AlreadyExists" not in str(e):
            raise

    _ensure_s3_secret(provider, CACHE_NAMESPACE, s3_config, "s3-credentials")
    if central_s3:
        _ensure_s3_secret(
            provider, CACHE_NAMESPACE, central_s3, "s3-central-credentials"
        )
    if obc_s3:
        _ensure_s3_secret(provider, CACHE_NAMESPACE, obc_s3, "s3-obc-credentials")


class ClusterRbacMissingError(Exception):
    """Admin-owned cluster RBAC (ClusterRole/ClusterRoleBinding) is not present.

    Under the admin-owned RBAC model the provider ServiceAccount must not create
    or modify cluster-scoped RBAC: RBAC escalation prevention forbids a SA from
    writing a ClusterRole that grants permissions it does not itself hold, and the
    provider SA is intentionally *not* granted the ``escalate`` verb. The
    operator's ClusterRole/ClusterRoleBinding are bootstrapped once by a cluster
    admin; the install flow only verifies they exist and raises this otherwise.
    """


def _verify_cluster_rbac(rbac_api, kind: str, name: str) -> None:
    """Confirm an admin-bootstrapped ClusterRole/ClusterRoleBinding exists.

    Read-only: never creates, replaces, or patches. Raises
    :class:`ClusterRbacMissingError` on 404 so the caller can give the admin precise
    remediation; any other API error propagates unchanged.
    """
    from kubernetes.client.exceptions import ApiException

    try:
        if kind == "ClusterRole":
            rbac_api.read_cluster_role(name=name)
        else:
            rbac_api.read_cluster_role_binding(name=name)
    except ApiException as e:
        if e.status == 404:
            raise ClusterRbacMissingError(f"{kind} {name}") from e
        raise


def _load_provider_rbac_docs() -> list[dict]:
    """Parse infra/ocpvirt-rbac.yaml (provider SA + ClusterRoles)."""
    with open(PROVIDER_RBAC_PATH) as f:
        return [yaml.safe_load(doc) for doc in f.read().split("\n---\n") if doc.strip()]


PROVIDER_NAMESPACED_ROLE = "troshka-provider-namespaced"
OPERATOR_NAMESPACED_ROLE = "troshka-operator-namespaced"
_PROVIDER_NS_BINDING = "troshka-provider-namespaced"
_OPERATOR_NS_BINDING = "troshka-operator-namespaced"


def _rolebinding_body(
    *,
    binding_name: str,
    namespace: str,
    cluster_role: str,
    sa_name: str,
    sa_namespace: str,
) -> dict:
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": binding_name, "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": cluster_role,
        },
        "subjects": [
            {
                "kind": "ServiceAccount",
                "name": sa_name,
                "namespace": sa_namespace,
            }
        ],
    }


def _ensure_namespaced_rolebinding(
    rbac_api,
    namespace: str,
    *,
    binding_name: str,
    cluster_role: str,
    sa_name: str,
    sa_namespace: str,
) -> None:
    """Idempotent RoleBinding granting a ClusterRole in one namespace."""
    from kubernetes.client.exceptions import ApiException

    mode = base_namespace_grants_mode()
    body = _rolebinding_body(
        binding_name=binding_name,
        namespace=namespace,
        cluster_role=cluster_role,
        sa_name=sa_name,
        sa_namespace=sa_namespace,
    )
    if mode == "external":
        verify_base_binding(rbac_api, namespace, body)
        return
    try:
        rbac_api.create_namespaced_role_binding(namespace=namespace, body=body)
    except ApiException as e:
        if e.status != 409:
            raise


def ensure_troshka_namespaced_rbac(rbac_api, namespace: str) -> None:
    """Grant provider + operator namespaced mutate ClusterRoles in ``namespace``."""
    _ensure_namespaced_rolebinding(
        rbac_api,
        namespace,
        binding_name=_PROVIDER_NS_BINDING,
        cluster_role=PROVIDER_NAMESPACED_ROLE,
        sa_name="troshka",
        sa_namespace="troshka",
    )
    operator_ns = "troshka-operator"
    _ensure_namespaced_rolebinding(
        rbac_api,
        namespace,
        binding_name=_OPERATOR_NS_BINDING,
        cluster_role=OPERATOR_NAMESPACED_ROLE,
        sa_name="troshka-operator",
        sa_namespace=operator_ns,
    )


def _bootstrap_system_namespaces(
    rbac_api, core_api, apps_api, operator_ns: str
) -> None:
    """Create system namespaces and bind namespaced mutate roles into each."""
    for ns in ("troshka", CACHE_NAMESPACE, operator_ns):
        try:
            _apply_manifest(
                "Namespace",
                ns,
                None,
                {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}},
                core_api,
                apps_api,
            )
            ensure_troshka_namespaced_rbac(rbac_api, ns)
        except (BaseNamespaceGrantsError, BaseNamespaceGrantsModeError):
            raise
        except Exception:
            logger.warning(_NS_RBAC_CONTINUE_MSG, ns, exc_info=True)


def _ensure_provider_rbac(provider) -> None:
    """Ensure namespaced provider resources exist and verify cluster RBAC.

    Cluster-scoped RBAC (ClusterRole/ClusterRoleBinding) and SCCs are admin-owned
    bootstrap: the provider SA only verifies the ClusterRole/ClusterRoleBinding are
    present (it cannot legally write them). Namespaced resources it has rights to
    (Namespace, ServiceAccount) are (re)applied. Per-NS RoleBindings for namespaced
    mutate roles are ensured on system namespaces.

    Fresh clusters must bind namespaced mutate roles before creating ServiceAccounts:
    without that RoleBinding, create SA returns 403 (not 409) even if the SA exists.
    """
    from kubernetes import client

    mode = base_namespace_grants_mode()
    _, core_api, api_client = _get_k8s_clients(provider)
    rbac_api = client.RbacAuthorizationV1Api(api_client)
    apps_api = client.AppsV1Api(api_client)

    docs = _load_provider_rbac_docs()
    if mode == "external":
        _verify_external_provider_rbac(provider, core_api, rbac_api, docs)
        return

    for doc in docs:
        kind = doc.get("kind")
        if kind == "SecurityContextConstraints":
            continue
        name = doc["metadata"]["name"]
        ns = doc["metadata"].get("namespace")
        if kind in ("ClusterRole", "ClusterRoleBinding"):
            _verify_cluster_rbac(rbac_api, kind, name)
        elif kind == "Namespace":
            _apply_manifest(kind, name, ns, doc, core_api, apps_api)

    operator_ns = provider.get_credentials().get("namespace", "troshka-operator")
    _bootstrap_system_namespaces(rbac_api, core_api, apps_api, operator_ns)

    for doc in docs:
        if doc.get("kind") != "ServiceAccount":
            continue
        _apply_manifest(
            "ServiceAccount",
            doc["metadata"]["name"],
            doc["metadata"].get("namespace"),
            doc,
            core_api,
            apps_api,
        )


def _verify_external_provider_rbac(provider, core_api, rbac_api, docs) -> None:
    for ns in ("troshka", CACHE_NAMESPACE, _operator_ns(provider)):
        verify_existing_namespace(core_api, ns)
        ensure_troshka_namespaced_rbac(rbac_api, ns)
    for doc in docs:
        if doc.get("kind") in ("ClusterRole", "ClusterRoleBinding"):
            try:
                _verify_cluster_rbac(rbac_api, doc["kind"], doc["metadata"]["name"])
            except Exception:
                raise BaseNamespaceGrantsError(
                    "Cannot verify administrator-prepared cluster RBAC"
                ) from None


def _handle_create_conflict(kind, name, ns, body, apps_api):
    """Patch a Deployment on 409 Conflict during creation."""
    if kind == "Deployment":
        apps_api.patch_namespaced_deployment(name=name, namespace=ns, body=body)
    logger.info(f"Updated {kind} {name}")


def _apply_manifest(kind, name, ns, body, core_api, apps_api):
    """Create or patch a namespaced manifest (Namespace, ServiceAccount, Deployment).

    Cluster-scoped RBAC is admin-owned and verified via :func:`_verify_cluster_rbac`,
    never written here.
    """
    from kubernetes.client.exceptions import ApiException

    try:
        if kind == "Namespace":
            core_api.create_namespace(body=body)
        elif kind == "ServiceAccount":
            core_api.create_namespaced_service_account(namespace=ns, body=body)
        elif kind == "Deployment":
            apps_api.create_namespaced_deployment(namespace=ns, body=body)
        logger.info(f"Created {kind} {name}")
    except ApiException as e:
        if e.status == 409:
            _handle_create_conflict(kind, name, ns, body, apps_api)
        else:
            raise


def _apply_one_operator_manifest(body, operator_ns, rbac_api, core_api, apps_api):
    """Apply or verify one operator deploy manifest document."""
    if not body:
        return
    kind = body["kind"]
    name = body["metadata"]["name"]
    ns = body["metadata"].get("namespace")

    if ns:
        body["metadata"]["namespace"] = operator_ns
        ns = operator_ns
    if kind == "Namespace":
        body["metadata"]["name"] = operator_ns
        name = operator_ns
    # Cluster-scoped RBAC is admin-owned bootstrap — the provider SA can only
    # verify it exists, never create/replace it (escalation prevention).
    if kind in ("ClusterRole", "ClusterRoleBinding"):
        _verify_cluster_rbac(rbac_api, kind, name)
        return

    _apply_manifest(kind, name, ns, body, core_api, apps_api)


def _deploy_operator(provider):
    if base_namespace_grants_mode() == "external":
        raise BaseNamespaceGrantsError(
            "External base namespace grants require an independently administered "
            "operator installation; automatic installation and new host bootstrap "
            "are unavailable"
        )
    from kubernetes import client

    _ensure_provider_rbac(provider)

    _custom_api, core_api, api_client = _get_k8s_clients(provider)
    apps_api = client.AppsV1Api(api_client)
    rbac_api = client.RbacAuthorizationV1Api(api_client)
    ext_api = client.ApiextensionsV1Api(api_client)

    creds = provider.get_credentials()
    operator_ns = creds.get("namespace", "troshka-operator")

    operator_dir = os.path.normpath(OPERATOR_DIR)

    _apply_crds(ext_api, operator_dir)  # same helper as _ensure_operator_crds

    deploy_dir = os.path.join(operator_dir, "deploy")
    manifest_order = [
        "namespace.yaml",
        "serviceaccount.yaml",
        "clusterrole.yaml",
        "clusterrolebinding.yaml",
        "deployment.yaml",
    ]

    for filename in manifest_order:
        path = os.path.join(deploy_dir, filename)
        with open(path) as f:
            docs = list(yaml.safe_load_all(f))

        for body in docs:
            _apply_one_operator_manifest(
                body, operator_ns, rbac_api, core_api, apps_api
            )

    # Operator + provider namespaced mutate bindings in the operator NS.
    try:
        ensure_troshka_namespaced_rbac(rbac_api, operator_ns)
    except (BaseNamespaceGrantsError, BaseNamespaceGrantsModeError):
        raise
    except Exception:
        logger.warning(_NS_RBAC_CONTINUE_MSG, operator_ns, exc_info=True)

    logger.info("Operator deployed successfully")


def _stop_vms_gracefully(custom_api, namespace):
    """Halt all VMs so QEMU flushes I/O and releases RBD watchers."""
    try:
        vms = custom_api.list_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
        )
        for vm in dict(vms).get("items", []):  # type: ignore[call-overload]
            try:
                patch_kubevirt_run_strategy(
                    custom_api, namespace, vm["metadata"]["name"], "Halted"
                )
            except Exception:
                pass
    except Exception:
        pass


def _wait_for_vmis_terminated(custom_api, namespace):
    """Wait up to 90s for VMIs to terminate gracefully."""
    for _ in range(45):
        try:
            vmis = custom_api.list_namespaced_custom_object(
                group=_KUBEVIRT_API_GROUP,
                version="v1",
                namespace=namespace,
                plural="virtualmachineinstances",
            )
            if not dict(vmis).get("items", []):  # type: ignore[call-overload]
                break
        except Exception:
            break
        time.sleep(2)


def _force_delete_vmis(custom_api, namespace):
    """Force-delete any remaining VMIs that didn't stop gracefully."""
    try:
        vmis = custom_api.list_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachineinstances",
        )
        for vmi in dict(vmis).get("items", []):  # type: ignore[call-overload]
            try:
                custom_api.delete_namespaced_custom_object(
                    group=_KUBEVIRT_API_GROUP,
                    version="v1",
                    namespace=namespace,
                    plural="virtualmachineinstances",
                    name=vmi["metadata"]["name"],
                    grace_period_seconds=0,
                )
            except Exception:
                pass
    except Exception:
        pass


def _force_delete_virt_launcher_pods(core_api, namespace):
    """Force-delete virt-launcher pods directly."""
    try:
        pods = core_api.list_namespaced_pod(
            namespace=namespace,
            label_selector="kubevirt.io=virt-launcher",
        )
        for pod in getattr(pods, "items", []):
            try:
                core_api.delete_namespaced_pod(
                    name=pod.metadata.name,
                    namespace=namespace,
                    grace_period_seconds=0,
                )
            except Exception:
                pass
    except Exception:
        pass


def _wait_for_virt_launchers_gone(custom_api, core_api, namespace):
    """Wait for virt-launcher pods and VMIs to be fully gone."""
    for _ in range(30):
        try:
            pods = core_api.list_namespaced_pod(
                namespace=namespace,
                label_selector="kubevirt.io=virt-launcher",
            )
            vmis = custom_api.list_namespaced_custom_object(
                group=_KUBEVIRT_API_GROUP,
                version="v1",
                namespace=namespace,
                plural="virtualmachineinstances",
            )
            if not getattr(pods, "items", []) and not dict(vmis).get("items", []):  # type: ignore[call-overload]
                break
        except Exception:
            break
        time.sleep(2)


def _collect_pv_names(core_api, namespace):
    """Collect PersistentVolume names bound to PVCs in the given namespace."""
    pvcs = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    pv_names = set()
    for pvc in getattr(pvcs, "items", []):
        if pvc.spec.volume_name:
            pv_names.add(pvc.spec.volume_name)
    return pv_names


def _delete_detached_volume_attachments(storage_api, matching):
    """Delete VolumeAttachments that have completed CSI detach (attached=false)."""
    for va in matching:
        attached = getattr(getattr(va, "status", None), "attached", True)
        if not attached:
            try:
                storage_api.delete_volume_attachment(name=va.metadata.name)
            except Exception:
                pass


def _poll_and_cleanup_attachments(storage_api, pv_names):
    """Poll for VolumeAttachments matching the given PV names and clean up detached ones."""
    for _ in range(30):
        was = storage_api.list_volume_attachment()
        matching = [
            va
            for va in getattr(was, "items", [])
            if getattr(va.spec.source, "persistent_volume_name", None) in pv_names
        ]
        if not matching:
            break
        _delete_detached_volume_attachments(storage_api, matching)
        time.sleep(2)


def _cleanup_volume_attachments(core_api, namespace):
    """Clean up cluster-scoped VolumeAttachments that survive namespace deletion.

    Only deletes attachments whose CSI detach has completed (status.attached=false)
    to avoid confusing the attach-detach controller on RWO volumes.
    """
    try:
        from kubernetes import client as _kc

        storage_api = _kc.StorageV1Api(core_api.api_client)
        pv_names = _collect_pv_names(core_api, namespace)
        if pv_names:
            _poll_and_cleanup_attachments(storage_api, pv_names)
    except Exception:
        pass


def _delete_vm_crs(custom_api, namespace):
    """Delete VirtualMachine custom resources."""
    try:
        vms = custom_api.list_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
        )
        for vm in dict(vms).get("items", []):  # type: ignore[call-overload]
            try:
                custom_api.delete_namespaced_custom_object(
                    group=_KUBEVIRT_API_GROUP,
                    version="v1",
                    namespace=namespace,
                    plural="virtualmachines",
                    name=vm["metadata"]["name"],
                    grace_period_seconds=0,
                )
            except Exception:
                pass
    except Exception:
        pass


def _delete_namespace_jobs(provider, namespace):
    """Delete all Jobs (recert, guestfish, export) in the namespace."""
    try:
        from kubernetes import client as _kc

        _, _, api_client = _get_k8s_clients(provider)
        batch_api = _kc.BatchV1Api(api_client)
        jobs = batch_api.list_namespaced_job(namespace=namespace)
        for job in getattr(jobs, "items", []):
            try:
                batch_api.delete_namespaced_job(
                    name=job.metadata.name,
                    namespace=namespace,
                    propagation_policy="Background",
                )
            except Exception:
                pass
    except Exception:
        pass


def _node_is_schedulable_worker(node) -> bool:
    labels = node.metadata.labels or {}
    taints = node.spec.taints or []
    is_worker = "node-role.kubernetes.io/worker" in labels
    is_unschedulable = node.spec.unschedulable or False
    has_noschedule = any(t.effect == "NoSchedule" for t in taints)
    return bool(is_worker and not is_unschedulable and not has_noschedule)


def _node_allocatable_vcpus_ram_mb(node) -> tuple[int, int]:
    from kubernetes.utils.quantity import parse_quantity

    alloc = node.status.allocatable or {}
    cpu_str = alloc.get("cpu", "0")
    mem_str = alloc.get("memory", "0")
    cpu = parse_quantity(cpu_str)
    if not cpu.is_finite() or cpu < 0:
        raise ValueError("Invalid allocatable CPU quantity")
    vcpus = int(cpu)
    if mem_str.endswith("Ki"):
        ram_mb = int(mem_str[:-2]) // 1024
    elif mem_str.endswith("Mi"):
        ram_mb = int(mem_str[:-2])
    elif mem_str.endswith("Gi"):
        ram_mb = int(mem_str[:-2]) * 1024
    else:
        ram_mb = 0
    return vcpus, ram_mb


def _query_cluster_capacity(core_api, *, strict=False):
    """Sum allocatable vCPUs and RAM across schedulable worker nodes.

    Returns ``(total_vcpus, total_ram_mb)`` or ``(256, 1048576)`` as fallback.
    """
    total_vcpus = 0
    total_ram_mb = 0
    try:
        nodes = core_api.list_node(**({"_request_timeout": 10} if strict else {}))
        for node in getattr(nodes, "items", []):
            if not _node_is_schedulable_worker(node):
                continue
            vcpus, ram_mb = _node_allocatable_vcpus_ram_mb(node)
            total_vcpus += vcpus
            total_ram_mb += ram_mb
    except Exception as e:
        if strict:
            raise
        logger.warning(f"Failed to query cluster capacity: {e}")
        total_vcpus = 256
        total_ram_mb = 1024 * 1024
    return total_vcpus, total_ram_mb


def _query_ceph_df(core_api) -> dict | None:
    """Query Ceph cluster df via rook-ceph-tools. Returns stats dict or None."""
    try:
        toolbox_pods = core_api.list_namespaced_pod(
            namespace="openshift-storage",
            label_selector="app=rook-ceph-tools",
        )
        if not getattr(toolbox_pods, "items", []):
            return None

        from kubernetes.stream import stream as k8s_stream

        resp = k8s_stream(
            core_api.connect_get_namespaced_pod_exec,
            getattr(toolbox_pods, "items", [])[0].metadata.name,
            "openshift-storage",
            command=["ceph", "df", "-f", "json"],
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=False,
        )
        stdout = ""
        while resp.is_open():
            resp.update(timeout=10)
            if resp.peek_stdout():
                stdout += resp.read_stdout()
            if resp.peek_stderr():
                resp.read_stderr()
        resp.close()

        import json

        ceph_df = json.loads(stdout)
        return ceph_df.get("stats") or {}
    except Exception as e:
        logger.warning(f"Failed to query Ceph storage capacity: {e}")
        return None


def _query_ceph_storage_gb(core_api):
    """Query total Ceph storage via the rook-ceph-tools pod. Returns 0 on failure."""
    stats = _query_ceph_df(core_api)
    if not stats:
        return 0
    return int(stats.get("total_bytes", 0) / (1024**3))


def _query_ceph_storage_usage(core_api) -> dict | None:
    """Return used_pct / free_gb / total_gb from Ceph df, or None on failure."""
    stats = _query_ceph_df(core_api)
    if not stats:
        return None
    total_bytes = stats.get("total_bytes", 0) or 0
    used_bytes = stats.get("total_used_bytes", 0) or 0
    if not total_bytes:
        return None
    free_bytes = total_bytes - used_bytes
    return {
        "used_pct": round(used_bytes / total_bytes * 100, 1),
        "free_gb": round(free_bytes / (1024**3), 1),
        "total_gb": round(total_bytes / (1024**3), 1),
    }


def _count_addresses(addr: str) -> int:
    """Count IPs in a single MetalLB address entry (CIDR, range, or single IP)."""
    import ipaddress

    addr = addr.strip()
    try:
        if "-" in addr:
            start_s, end_s = addr.split("-", 1)
            start = int(ipaddress.ip_address(start_s.strip()))
            end = int(ipaddress.ip_address(end_s.strip()))
            return max(0, end - start + 1)
        if "/" in addr:
            return ipaddress.ip_network(addr, strict=False).num_addresses
        ipaddress.ip_address(addr)  # validate single IP
        return 1
    except ValueError:
        return 0


def _query_metallb_capacity(custom_api, *, strict=False):
    """Sum assignable external IPs across auto-assign MetalLB IPAddressPools.

    Troshka's EIP LoadBalancer services don't pin a pool, so only pools with
    ``autoAssign`` enabled (the default) are eligible. Returns the total number
    of external IPs MetalLB can hand out, or 0 if MetalLB isn't installed.
    """
    try:
        pools = custom_api.list_cluster_custom_object(
            group="metallb.io",
            version="v1beta1",
            plural="ipaddresspools",
            **({"_request_timeout": 10} if strict else {}),
        )
    except Exception as e:
        if strict:
            raise
        logger.warning(f"Failed to query MetalLB IPAddressPools: {e}")
        return 0

    total = 0
    for pool in pools.get("items", []):
        spec = pool.get("spec", {})
        if spec.get("autoAssign") is False:
            continue
        for addr in spec.get("addresses", []):
            total += _count_addresses(addr)
    return total


def _query_metallb_usage(core_api):
    """Count assigned external IPs across LoadBalancer Services cluster-wide.

    Returns ``(total_used, troshka_used)``:
      * ``total_used`` — every LoadBalancer Service currently holding an
        ingress IP (Troshka EIPs plus any other MetalLB consumer, e.g. the
        cluster ingress router).
      * ``troshka_used`` — the subset labeled ``app=troshka-eip``.

    The difference (external consumers) is what eats into the pool capacity
    available for new Troshka EIPs. Returns ``(0, 0)`` if the API can't be read.
    """
    try:
        svcs = core_api.list_service_for_all_namespaces()
    except Exception as e:
        logger.warning(f"Failed to list LoadBalancer services: {e}")
        return 0, 0

    total_used = 0
    troshka_used = 0
    for svc in svcs.items:
        spec = getattr(svc, "spec", None)
        if not spec or spec.type != "LoadBalancer":
            continue
        assigned = _count_assigned_ingress(svc)
        if assigned == 0:
            continue
        total_used += assigned
        meta = getattr(svc, "metadata", None)
        labels = (getattr(meta, "labels", None) or {}) if meta else {}
        if labels.get("app") == "troshka-eip":
            troshka_used += assigned
    return total_used, troshka_used


def _count_assigned_ingress(svc) -> int:
    """Count ingress entries on a Service that carry an assigned IP."""
    status = getattr(svc, "status", None)
    lb = getattr(status, "load_balancer", None) if status else None
    ingress = getattr(lb, "ingress", None) if lb else None
    return sum(1 for ing in (ingress or []) if getattr(ing, "ip", None))


def _resolve_vm_root_pvc(custom_api, core_api, namespace, vm_name):
    """Return ``(root_pvc_name, size_gb)`` for a KubeVirt VM's boot disk."""
    vm = custom_api.get_namespaced_custom_object(
        group=_KUBEVIRT_API_GROUP,
        version="v1",
        namespace=namespace,
        plural="virtualmachines",
        name=vm_name,
    )
    spec = ((dict(vm).get("spec") or {}).get("template") or {}).get("spec") or {}
    pvc_name = ""
    for v in spec.get("volumes") or []:
        claim = (v.get("persistentVolumeClaim") or {}).get("claimName")
        if claim:
            pvc_name = claim
            break
    if not pvc_name:
        raise RuntimeError(f"no root PVC found for VM {vm_name}")
    pvc = core_api.read_namespaced_persistent_volume_claim(
        name=pvc_name, namespace=namespace
    )
    size_str = str((pvc.spec.resources.requests or {}).get("storage", "20Gi"))
    digits = "".join(c for c in size_str if c.isdigit())
    return pvc_name, int(digits or "20")


def _create_or_update_route(custom_api, namespace: str, route_body: dict) -> str:
    """Create a Route; on conflict return existing host, optionally re-pinning host."""
    route_name = route_body["metadata"]["name"]
    desired_host = (route_body.get("spec") or {}).get("host")
    try:
        result = custom_api.create_namespaced_custom_object(
            group=_ROUTE_API,
            version="v1",
            namespace=namespace,
            plural="routes",
            body=route_body,
        )
        return dict(result).get("spec", {}).get("host", "")  # type: ignore[call-overload]
    except Exception as e:
        if "AlreadyExists" not in str(e):
            raise
    existing = custom_api.get_namespaced_custom_object(
        group=_ROUTE_API,
        version="v1",
        namespace=namespace,
        plural="routes",
        name=route_name,
    )
    hostname = dict(existing).get("spec", {}).get("host", "")  # type: ignore[call-overload]
    if desired_host and hostname != desired_host:
        try:
            custom_api.patch_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=namespace,
                plural="routes",
                name=route_name,
                body={"spec": {"host": desired_host}},
            )
            return desired_host
        except Exception:
            pass
    return hostname


def _route_apps_domain(custom_api, core_api, provider, namespace: str, project_id: str):
    """Label namespace for secondary ICs and resolve the apps wildcard domain."""
    from app.services.openshift_ingress import (
        ensure_namespace_guid_label,
        resolve_apps_domain,
    )

    ensure_namespace_guid_label(core_api, namespace, project_id[:8])
    return resolve_apps_domain(
        custom_api, provider.get_credentials().get("api_url", "")
    )


def _ensure_project_namespace(core_api, namespace: str, project_id: str) -> None:
    from kubernetes import client as k8s_client

    if base_namespace_grants_mode() == "external":
        verify_existing_namespace(core_api, namespace)
        rbac_api = k8s_client.RbacAuthorizationV1Api(core_api.api_client)
        ensure_troshka_namespaced_rbac(rbac_api, namespace)
        return

    labels = _project_namespace_labels(project_id)
    try:
        core_api.create_namespace(
            body=k8s_client.V1Namespace(
                metadata=k8s_client.V1ObjectMeta(
                    name=namespace,
                    labels=labels,
                )
            )
        )
    except Exception as e:
        if "AlreadyExists" not in str(e):
            raise
        # Keep guid (and other labels) current for secondary IngressControllers.
        try:
            from app.services.openshift_ingress import ensure_namespace_guid_label

            ensure_namespace_guid_label(core_api, namespace, labels["guid"])
        except Exception:
            pass

    # Provider + operator namespaced mutate RoleBindings (idempotent).
    try:
        rbac_api = k8s_client.RbacAuthorizationV1Api(core_api.api_client)
        ensure_troshka_namespaced_rbac(rbac_api, namespace)
    except (BaseNamespaceGrantsError, BaseNamespaceGrantsModeError):
        raise
    except Exception:
        logger.warning(_NS_RBAC_CONTINUE_MSG, namespace, exc_info=True)


def _obc_s3_dict(cluster_s3: dict) -> dict:
    return {
        "access_key_id": cluster_s3.get("access_key_id", ""),
        "secret_access_key": cluster_s3.get("secret_access_key", ""),
        "region": cluster_s3.get("region", "us-east-1"),
        "endpoint_url": cluster_s3.get("endpoint", ""),
        "bucket": cluster_s3.get("bucket", ""),
    }


def _build_project_s3_cr_config(s3_config: dict, cluster_s3: dict | None) -> dict:
    s3_cr_config = {
        "bucket": s3_config.get("bucket", ""),
        "endpoint": s3_config.get("endpoint_url", "") or s3_config.get("endpoint", ""),
        "region": s3_config.get("region", ""),
        "credentialsSecret": "s3-credentials",  # pragma: allowlist secret
        "accessKeyId": s3_config.get("access_key_id", ""),
        "secretKey": s3_config.get("secret_access_key", ""),
    }
    if cluster_s3:
        s3_cr_config["obcConfig"] = {
            "bucket": cluster_s3.get("bucket", ""),
            "endpoint": cluster_s3.get("endpoint", ""),
            "region": cluster_s3.get("region", "us-east-1"),
            "credentialsSecret": "s3-obc-credentials",  # pragma: allowlist secret
        }
    return s3_cr_config


def _apply_mtu_map(topology: dict, mtu_map: dict) -> None:
    if not mtu_map:
        return
    for node in topology.get("nodes", []):
        if node.get("type") != "networkNode":
            continue
        net_id = node.get("id")
        if net_id in mtu_map:
            node.setdefault("data", {})["mtu"] = mtu_map[net_id]


def _central_s3_cr_config(central_s3: dict) -> dict:
    return {
        "bucket": central_s3.get("bucket", ""),
        "endpoint": central_s3.get("endpoint_url", "")
        or central_s3.get("endpoint", ""),
        "region": central_s3.get("region", ""),
        "credentialsSecret": "s3-central-credentials",  # pragma: allowlist secret
        "accessKeyId": central_s3.get("access_key_id", ""),
        "secretKey": central_s3.get("secret_access_key", ""),
    }


def _build_troshka_project_cr(
    project_id: str,
    namespace: str,
    topology: dict,
    s3_cr_config: dict,
    central_s3: dict | None,
    kwargs: dict,
) -> dict:
    project_cr = {
        "apiVersion": f"{CRD_GROUP}/{CRD_VERSION}",
        "kind": "TroshkaProject",
        "metadata": {
            "name": f"project-{project_id[:8]}",
            "namespace": namespace,
        },
        "spec": {
            "projectId": project_id,
            "topology": topology,
            "s3Config": s3_cr_config,
            "action": "deploy",
        },
    }
    if central_s3:
        project_cr["spec"]["centralS3Config"] = _central_s3_cr_config(central_s3)
    if kwargs.get("common_password"):
        project_cr["spec"]["commonPassword"] = kwargs["common_password"]
    if kwargs.get("registry_credentials"):
        project_cr["spec"]["registryCredentials"] = kwargs["registry_credentials"]
    if kwargs.get("exec_ssh_key"):
        project_cr["spec"]["execSshKey"] = kwargs["exec_ssh_key"]
        logger.info(
            "deploy_project: execSshKey set, length=%d",
            len(kwargs["exec_ssh_key"]),
        )
    return project_cr


def _ensure_project_s3_secrets(
    provider, namespace: str, s3_config: dict, kwargs: dict
) -> tuple[dict | None, dict | None]:
    """Create project S3 secrets; return (cluster_s3, obc_s3)."""
    cluster_s3, central_s3 = _resolve_project_s3_config(provider, kwargs)
    _write_project_s3_secrets(provider, namespace, s3_config, cluster_s3, central_s3)
    return cluster_s3, central_s3


def _resolve_project_s3_config(provider, kwargs):
    """Resolve all launch inputs without project-namespace side effects."""
    from app.services.s3_storage import get_cluster_s3_config

    db = kwargs.get("db")
    cluster_s3 = get_cluster_s3_config(db, provider.id) if db else None
    return cluster_s3, kwargs.get("central_s3_config")


def _write_project_s3_secrets(provider, namespace, s3_config, cluster_s3, central_s3):
    obc_s3 = None
    if cluster_s3:
        obc_s3 = _obc_s3_dict(cluster_s3)
        _ensure_s3_secret(provider, namespace, obc_s3, "s3-obc-credentials")

    _ensure_s3_secret(provider, namespace, s3_config, "s3-credentials")

    if central_s3:
        _ensure_s3_secret(provider, namespace, central_s3, "s3-central-credentials")

    _ensure_cache_s3_secrets(provider, s3_config, central_s3, obc_s3)


def _deny_legacy_origin_destroy(project_id):
    from app.core.database import SessionLocal
    from app.models.native_deployment_origin import NativeDeploymentOriginIntent
    from app.schemas.quota import AccountingUnavailable

    with SessionLocal() as db:
        if (
            db.query(NativeDeploymentOriginIntent.id)
            .filter_by(project_id=project_id)
            .first()
        ):
            raise AccountingUnavailable(
                "Native origin cleanup requires retained drain authority; legacy destruction denied"
            )


def _origin_api(custom_api, core_api, api_client):
    """Exact reads; root absence needs a complete LIST, other kinds a named 404."""
    return _OriginApi(custom_api, core_api, api_client)


class _OriginApi:
    def __init__(self, custom_api, core_api, api_client):
        self.custom_api, self.core_api, self.api_client = (
            custom_api,
            core_api,
            api_client,
        )

    def _serialize(self, value):
        return (
            value
            if isinstance(value, dict)
            else self.api_client.sanitize_for_serialization(value)
        )

    def _support_method(self, kind, action):
        from kubernetes import client

        if kind == "Secret":
            return getattr(self.core_api, action + "_namespaced_secret")
        if kind == "RoleBinding":
            return getattr(
                client.RbacAuthorizationV1Api(self.api_client),
                action + "_namespaced_role_binding",
            )
        raise ValueError("Unsupported origin resource kind")

    def get(self, kind, namespace, name):
        if kind == "TroshkaProject":
            return self._root(namespace, name)
        try:
            if kind == "Namespace":
                return self._serialize(self.core_api.read_namespace(name=name))
            return self._serialize(
                self._support_method(kind, "read")(namespace=namespace, name=name)
            )
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return None
            raise

    def _root(self, namespace, name):
        from app.services.native_deployment_origin import require

        # Cluster-wide LIST already exists; named GET needs a binding that may
        # not exist yet during first deploy or namespace-only recovery.
        response = self.custom_api.list_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
            field_selector=f"metadata.name={name}",
            limit=2,
            _request_timeout=10,
        )
        require(
            isinstance(response, dict), "Native origin root LIST response unavailable"
        )
        metadata = response.get("metadata")
        require(
            isinstance(metadata, dict), "Native origin root LIST metadata unavailable"
        )
        require(
            isinstance(metadata.get("resourceVersion"), str)
            and bool(metadata["resourceVersion"])
            and metadata.get("continue", "") == ""
            and metadata.get("remainingItemCount", 0) == 0,
            "Native origin root LIST incomplete",
        )
        items = response.get("items")
        require(
            isinstance(items, list) and len(items) <= 1,
            "Native origin root LIST ambiguous or incomplete",
        )
        if not items:
            return None
        root = items[0]
        require(isinstance(root, dict), "Native origin root LIST item unavailable")
        meta = root.get("metadata")
        require(
            isinstance(meta, dict), "Native origin root LIST item metadata unavailable"
        )
        require(
            meta.get("namespace") == namespace
            and meta.get("name") == name
            and isinstance(meta.get("uid"), str)
            and bool(meta["uid"]),
            "Native origin root LIST identity changed",
        )
        return root

    def post(self, kind, body):
        if kind == "Namespace":
            return self._serialize(self.core_api.create_namespace(body=body))
        if kind == "TroshkaProject":
            return self.custom_api.create_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=body["metadata"]["namespace"],
                plural="troshkaprojects",
                body=body,
            )
        return self._serialize(
            self._support_method(kind, "create")(
                namespace=body["metadata"]["namespace"], body=body
            )
        )


def _origin_namespace_grants(core_api, namespace):
    from kubernetes import client as k8s

    ensure_troshka_namespaced_rbac(
        k8s.RbacAuthorizationV1Api(core_api.api_client), namespace
    )


def _origin_observation(api, intent):
    return {
        "cluster_uid": api.get("Namespace", None, "kube-system")["metadata"]["uid"],
        "namespace": api.get("Namespace", None, intent.namespace),
    }


def _origin_resume(db, api, intent):
    from app.services import native_deployment_origin as origin

    # Refresh and validate attempt identity under locks, then perform reads unlocked.
    origin._locked(db, str(intent.id))
    retained = origin.receipts(db, str(intent.id))
    db.commit()
    phase, token = origin.recover_handoff(db, intent)
    observed = origin.recover(api, intent, retained)
    if observed is None:
        origin.retry_handoff(db, intent, phase, token)
        return False
    origin.bind_namespace(
        db, str(intent.id), observed, io_token=token if phase == "namespace" else None
    )
    db.commit()
    if "root" not in observed:
        if phase == "root":
            origin.retry_handoff(db, intent, phase, token)
        return False
    origin.bind_root(
        db, str(intent.id), observed, io_token=token if phase == "root" else None
    )
    db.commit()
    return True


def _origin_post(api, kind, body):
    """A timeout/409 can recover only through a fresh exact readback."""
    response = None
    try:
        response = api.post(kind, body)
    except Exception:
        meta = body["metadata"]
        observed = api.get(kind, meta.get("namespace"), meta["name"])
        if observed is None:
            raise
        return observed
    meta = body["metadata"]
    observed = api.get(kind, meta.get("namespace"), meta["name"])
    if not observed or response["metadata"].get("uid") != observed["metadata"].get(
        "uid"
    ):
        from app.schemas.quota import AccountingUnavailable

        raise AccountingUnavailable("Native origin POST/readback UID changed")
    return observed


def _origin_support_intents(s3_config, cluster_s3, central_s3):
    from app.services.kubevirt_storage_enrollment import digest

    entries = [("s3-credentials", s3_config)]
    if cluster_s3:
        entries.append(("s3-obc-credentials", _obc_s3_dict(cluster_s3)))
    if central_s3:
        entries.append(("s3-central-credentials", central_s3))
    return [
        {"kind": "Secret", "name": name, "digest": digest(value)}
        for name, value in entries
    ]


def _origin_create_namespace(db, api, core_api, intent):
    from app.services import native_deployment_origin as origin

    ns = api.get("Namespace", None, intent.namespace)
    token = None
    created = None
    if ns is None and intent.namespace_mode == "managed":
        token = origin.begin_io(db, str(intent.id), "namespace")
        db.commit()
        created = _origin_post(
            api,
            "Namespace",
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {
                    "name": intent.namespace,
                    "labels": _project_namespace_labels(str(intent.project_id)),
                    "annotations": origin.annotations(intent),
                },
            },
        )
    observed = _origin_observation(api, intent)
    if created:
        origin.require(
            created["metadata"]["uid"] == observed["namespace"]["metadata"]["uid"],
            "Native origin created namespace UID changed",
        )
    origin.bind_namespace(db, str(intent.id), observed, io_token=token)
    db.commit()
    # Exact support is dispatched separately, after the birth UID is committed.


def _deploy_project_with_origin(
    provider,
    project_id,
    project_cr,
    s3_config,
    cluster_s3,
    central_s3,
    db,
    api,
    core_api,
):
    from app.models.project import Project
    from app.schemas.quota import AccountingUnavailable
    from app.services import native_deployment_origin as origin
    from app.services import native_origin_support as support
    from app.services.kubevirt_storage_enrollment import digest_cr_spec

    namespace = project_cr["metadata"]["namespace"]
    intent = origin.active(db, project_id)
    if intent is None:
        cluster_uid = api.get("Namespace", None, "kube-system")["metadata"]["uid"]
        mode = base_namespace_grants_mode()
        if (
            api.get("TroshkaProject", namespace, project_cr["metadata"]["name"])
            is not None
        ):
            raise AccountingUnavailable(
                "Historical native root requires explicit custody recovery"
            )
        if mode != "external" and api.get("Namespace", None, namespace) is not None:
            raise AccountingUnavailable(
                "Existing namespace has no original creation intent"
            )
    else:
        cluster_uid, mode = intent.cluster_uid, intent.namespace_mode
    from app.services import native_origin_checkpoints as checkpoints

    origin_id = (
        str(intent.id) if intent else checkpoints.initialize(db, project_cr["spec"])
    )
    bodies = (
        support.original_bodies(db, intent)
        if intent
        else support.render(
            namespace, mode, s3_config, cluster_s3, central_s3, origin_id
        )
    )
    descriptor = dict(
        origin_id=origin_id,
        cluster_uid=cluster_uid,
        namespace=namespace,
        root_name=project_cr["metadata"]["name"],
        namespace_mode=mode,
        cr_spec_digest=digest_cr_spec(project_cr["spec"]),
        support_intents=support.manifest(bodies),
    )
    from app.services.native_deployment_preflight import handoff

    handoff(db, project_id)
    from app.services.native_deployment_preflight import worker_attempt

    if worker_attempt.get():
        descriptor["attempt_id"] = cast(str, worker_attempt.get())
    intent = origin.prepare(db, db.get(Project, project_id), provider, descriptor)
    origin.retain_launch(
        db,
        intent,
        dict(
            project_cr=project_cr,
            s3_config=s3_config,
            cluster_s3=cluster_s3,
            central_s3=central_s3,
            support_bodies=bodies,
        ),
    )
    db.commit()
    project_cr["metadata"]["annotations"] = origin.annotations(intent)
    _, pointer = origin._locked(db, str(intent.id))
    retry_root = pointer.io_phase == "root"
    db.commit()
    if not retry_root:
        _origin_create_namespace(db, api, core_api, intent)
        _origin_write_support(
            db, api, intent, provider, bodies, s3_config, cluster_s3, central_s3
        )
    else:
        origin.bind_namespace(db, str(intent.id), _origin_observation(api, intent))
        db.commit()
    token = origin.begin_io(db, str(intent.id), "root")
    db.commit()
    created = _origin_post(api, "TroshkaProject", project_cr)
    observed = origin.recover(api, intent, origin.receipts(db, str(intent.id)))
    origin.require(
        observed is not None
        and "root" in observed
        and all(
            created["metadata"].get(key) == observed["root"]["metadata"].get(key)
            for key in ("uid", "generation")
        )
        and digest_cr_spec(created.get("spec"))
        == digest_cr_spec(observed["root"].get("spec")),
        "Native origin created root UID/generation/spec changed",
    )
    origin.bind_root(db, str(intent.id), observed, io_token=token)
    db.commit()
    return intent.root_name


def _origin_write_support(
    db, api, intent, provider, bodies, s3_config, cluster_s3, central_s3
):
    from app.services import native_origin_support as support

    for body in bodies:
        support.write(db, api, intent, body)
    token = support.begin(db, intent)
    _ensure_cache_s3_secrets(
        provider,
        s3_config,
        central_s3,
        _obc_s3_dict(cluster_s3) if cluster_s3 else None,
    )
    support.finish(db, intent, token, None)


def _native_managed_dispatch(db, project_id, enforcement):
    """A managed operation retains its admission path across an enforcement toggle."""
    from app.models.quota import QuotaReservation
    from app.services.quota_operations import current_operation

    operation_id = current_operation.get()
    if db is not None and operation_id:
        row = (
            db.query(QuotaReservation)
            .filter_by(project_id=project_id, operation_id=operation_id)
            .first()
        )
        if row and (row.dispatch_metadata or {}).get("native_deploy"):
            return True
    return enforcement


def _submit_file_pull(custom_api, provider, project_id, namespace, cr_name, payload):
    import json

    from app.services import native_origin_ops, native_origin_remote

    if native_origin_ops.participates(project_id):
        return native_origin_remote.request_file(provider, project_id, payload)
    custom_api.patch_namespaced_custom_object(
        group=CRD_GROUP,
        version=CRD_VERSION,
        namespace=namespace,
        plural="troshkaprojects",
        name=cr_name,
        body={
            "metadata": {
                "annotations": {
                    "troshka.redhat.com/file-pull-request": json.dumps(payload)
                }
            }
        },
    )
    return None


class KubeVirtDriver(ProviderDriver):
    def provision_host(
        self, provider, host_id, instance_type, storage_size_gb, **kwargs
    ):
        _deploy_operator(provider)

        custom_api, core_api, _ = _get_k8s_clients(provider)
        creds = provider.get_credentials()
        api_url = creds["api_url"]

        total_vcpus, total_ram_mb = _query_cluster_capacity(core_api)
        storage_gb = _query_ceph_storage_gb(core_api)
        max_eips = _query_metallb_capacity(custom_api)

        return {
            "host_id": host_id,
            "instance_id": api_url,
            "instance_type": "kubevirt-cluster",
            "public_ip": api_url.replace("https://", "").split(":")[0],  # NOSONAR
            "private_ip": api_url.replace("https://", "").split(":")[0],
            "total_vcpus": total_vcpus,
            "total_ram_mb": total_ram_mb,
            "private_key": "",
            "key_pair_name": "",
            "storage_size_gb": storage_gb or storage_size_gb or 0,
            "max_eips": max_eips,
        }

    def terminate_host(self, provider, instance_id):
        # No-op: KubeVirt virtual host represents the cluster, not a provisionable instance
        pass

    def get_external_ip_capacity(self, provider):
        """Discover MetalLB external-IP pool size and live usage for the cluster.

        Returns ``{total, used, troshka_used, external_used, available}`` or
        ``None`` if the cluster can't be reached. ``external_used`` is capacity
        consumed by non-Troshka LoadBalancer services; the effective ceiling
        Troshka should honor for placement is ``total - external_used``.
        """
        try:
            custom_api, core_api, _ = _get_k8s_clients(provider)
        except Exception as e:
            logger.warning(f"Failed to reach cluster for EIP capacity: {e}")
            return None
        total = _query_metallb_capacity(custom_api)
        used, troshka_used = _query_metallb_usage(core_api)
        external_used = max(0, used - troshka_used)
        return {
            "total": total,
            "used": used,
            "troshka_used": troshka_used,
            "external_used": external_used,
            "available": max(0, total - used),
        }

    def _read_cluster_network_mtu(self, provider):
        """Cluster OVN MTU (config.openshift.io networks/cluster .status.clusterNetworkMTU), or None."""
        try:
            custom_api, _, _ = _get_k8s_clients(provider)
            net = custom_api.get_cluster_custom_object(
                "config.openshift.io", "v1", "networks", "cluster"
            )
            if not isinstance(net, dict):
                return None
            status = net.get("status")
            if not isinstance(status, dict):
                return None
            mtu = status.get("clusterNetworkMTU")
            return int(mtu) if mtu else None
        except Exception:
            return None

    def get_host_status(self, provider, instance_id):
        try:
            _, core_api, _ = _get_k8s_clients(provider)
            creds = provider.get_credentials()
            op_ns = creds.get("namespace", "troshka-operator")
            core_api.read_namespace(name=op_ns)
            return {
                "instance_id": instance_id,
                "state": "running",
                "public_ip": instance_id.replace("https://", "").split(":")[0],
                "private_ip": instance_id.replace("https://", "").split(":")[0],
                "uplink_mtu": self._read_cluster_network_mtu(provider),
            }
        except Exception:
            return None

    def resize_host(self, provider, instance_id, new_instance_type):
        return {}

    def extend_host_storage(self, provider, host, db, increment_gb=None):
        return {}

    def get_host_powerstate(self, provider, instance_id):
        return "running"

    def start_host(self, provider, instance_id):
        # No-op: KubeVirt virtual host is always running (cluster-level)
        pass

    def stop_host(self, provider, instance_id):
        # No-op: KubeVirt virtual host is always running (cluster-level)
        pass

    def setup_console(self, provider, base_domain):
        return {
            "console_base_domain": base_domain,
            "console_zone_id": "",
            "console_nameservers": [],
        }

    def create_console_record(self, provider, host, hostname, ip_address):
        custom_api, core_api, _ = _get_k8s_clients(provider)
        namespace = _operator_ns(provider)

        svc_name = f"vnc-{hostname}"
        svc_body = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": svc_name,
                "namespace": namespace,
                "labels": {"app": "troshka-vnc", "troshka-host": hostname},
            },
            "spec": {
                "type": "ClusterIP",
                "ports": [{"port": 8080, "targetPort": 8080, "protocol": "TCP"}],
                "selector": {"app": f"vnc-proxy-{hostname}"},
            },
        }
        try:
            core_api.create_namespaced_service(namespace=namespace, body=svc_body)
        except Exception as e:
            if "AlreadyExists" not in str(e):
                raise

        route_body = {
            "apiVersion": _ROUTE_API_VERSION,
            "kind": "Route",
            "metadata": {
                "name": f"console-{hostname}",
                "namespace": namespace,
                "labels": {"app": "troshka-vnc", "troshka-host": hostname},
                "annotations": {_HAPROXY_TIMEOUT_ANNOTATION: "3600s"},
            },
            "spec": {
                "host": hostname,
                "to": {"kind": "Service", "name": svc_name},
                "port": {"targetPort": 8080},
                "tls": {
                    "termination": "edge",
                    "insecureEdgeTerminationPolicy": "Redirect",
                },
            },
        }
        try:
            custom_api.create_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=namespace,
                plural="routes",
                body=route_body,
            )
        except Exception as e:
            if "AlreadyExists" not in str(e):
                raise

    def delete_console_record(self, provider, host, hostname, ip_address):
        custom_api, core_api, _ = _get_k8s_clients(provider)
        namespace = _operator_ns(provider)
        try:
            core_api.delete_namespaced_service(
                name=f"vnc-{hostname}", namespace=namespace
            )
        except Exception:
            pass
        try:
            custom_api.delete_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=namespace,
                plural="routes",
                name=f"console-{hostname}",
            )
        except Exception:
            pass

    def delete_console(self, provider):
        custom_api, core_api, _ = _get_k8s_clients(provider)
        namespace = _operator_ns(provider)
        try:
            svcs = core_api.list_namespaced_service(
                namespace=namespace, label_selector="app=troshka-vnc"
            )
            for svc in getattr(svcs, "items", []):
                core_api.delete_namespaced_service(
                    name=svc.metadata.name, namespace=namespace
                )
        except Exception:
            pass
        try:
            routes = custom_api.list_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=namespace,
                plural="routes",
                label_selector="app=troshka-vnc",
            )
            for route in dict(routes).get("items", []):  # type: ignore[call-overload]
                custom_api.delete_namespaced_custom_object(
                    group=_ROUTE_API,
                    version="v1",
                    namespace=namespace,
                    plural="routes",
                    name=route["metadata"]["name"],
                )
        except Exception:
            pass

    def allocate_eip(self, provider, host, eip_id, project_id=None):
        _, core_api, _ = _get_k8s_clients(provider)
        namespace = (
            _project_ns(provider, project_id) if project_id else _operator_ns(provider)
        )
        project_short = project_id[:8] if project_id else eip_id[:8]

        svc_name = f"troshka-eip-{eip_id[:8]}"
        svc_body = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": svc_name,
                "namespace": namespace,
                "labels": {
                    "app": "troshka-eip",
                    "troshka-eip-id": eip_id[:8],
                },
            },
            "spec": {
                "type": "LoadBalancer",
                "ports": [{"port": 443, "targetPort": 443, "protocol": "TCP"}],
                "selector": {"app": f"troshka-gateway-{project_short}"},
            },
        }
        core_api.create_namespaced_service(namespace=namespace, body=svc_body)

        for _ in range(60):
            svc = core_api.read_namespaced_service(name=svc_name, namespace=namespace)
            ingress = svc.status.load_balancer.ingress  # type: ignore[union-attr]
            if ingress and ingress[0].ip:
                return {"public_ip": ingress[0].ip, "allocation_id": svc_name}
            time.sleep(2)

        raise TimeoutError(f"MetalLB did not assign IP to {svc_name} within 120s")

    def associate_eip(self, provider, host, allocation_id):
        return {}

    def release_eip(self, provider, allocation_id, namespace=None):
        _, core_api, _ = _get_k8s_clients(provider)
        ns = namespace or _operator_ns(provider)
        try:
            core_api.delete_namespaced_service(name=allocation_id, namespace=ns)
        except Exception:
            pass

    def update_eip_ports(self, provider, host, allocation_id, ports, namespace=None):
        _, core_api, _ = _get_k8s_clients(provider)
        ns = namespace or _operator_ns(provider)
        svc_ports = []
        for p in ports:
            ext_port = int(p["port"])
            target_port = p.get("target_port", ext_port)
            if target_port == ext_port:
                target_port = gateway_pod_listen_port(ext_port)
            svc_ports.append(
                {
                    "name": p.get("name", f"port-{ext_port}"),
                    "port": ext_port,
                    "targetPort": target_port,
                    "protocol": p.get("protocol", "TCP"),
                }
            )
        core_api.patch_namespaced_service(
            name=allocation_id,
            namespace=ns,
            body={"spec": {"ports": svc_ports}},
            _content_type="application/merge-patch+json",
        )

    def create_route_access(
        self, provider, host, project_id, vm_name, int_ip, port, target_port=None
    ):
        custom_api, core_api, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
        ext_port = int(port)
        # Service always targets the gateway pod listen port for this external
        # key. ``target_port`` is the guest/VIP destination (socat target) and
        # only drives TLS termination — never the Service→pod port.
        pod_port = gateway_pod_listen_port(ext_port)
        guest_port = int(target_port) if target_port is not None else ext_port

        # Name by the LOGICAL destination port (guest_port), not the internal
        # gateway listen key (ext_port). The vm name already disambiguates
        # clusters, so e.g. dest's API is rt-dest-cp-0-6443 (not ...-6444); the
        # 6444 listen key stays internal to the Service target/gateway DNAT.
        # Showroom is the project lab UI — keep the public hostname short
        # (showroom-<ns>.apps…) without a port suffix.
        if (vm_name or "").lower() == "showroom":
            svc_name = "showroom"
        else:
            svc_name = f"rt-{vm_name}-{guest_port}"[:63]
        route_name = svc_name

        svc_body = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": svc_name,
                "namespace": namespace,
                "labels": {
                    "app": "troshka-route-access",
                    "troshka-project": project_id[:8],
                },
            },
            "spec": {
                "type": "ClusterIP",
                "ports": [
                    {"port": pod_port, "targetPort": pod_port, "protocol": "TCP"}
                ],
                "selector": {"app": f"troshka-gateway-{project_id[:8]}"},
            },
        }
        try:
            core_api.create_namespaced_service(namespace=namespace, body=svc_body)
        except Exception as e:
            if "AlreadyExists" not in str(e):
                raise

        # Edge termination uses the cluster wildcard cert on the router. Kube
        # API (guest 6443) needs passthrough — including secondary listen keys
        # like ext 6444 → VIP:6443.
        passthrough = guest_port == 6443
        from app.services.openshift_ingress import route_public_host

        apps_domain = _route_apps_domain(
            custom_api, core_api, provider, namespace, project_id
        )
        route_spec: dict = {
            "to": {"kind": "Service", "name": svc_name},
            "port": {"targetPort": pod_port},
            "tls": (
                {"termination": "passthrough"}
                if passthrough
                else {
                    "termination": "edge",
                    "insecureEdgeTerminationPolicy": "Redirect",
                }
            ),
        }
        if apps_domain:
            route_spec["host"] = route_public_host(route_name, namespace, apps_domain)
        route_body = {
            "apiVersion": _ROUTE_API_VERSION,
            "kind": "Route",
            "metadata": {
                "name": route_name,
                "namespace": namespace,
                "labels": {
                    "app": "troshka-route-access",
                    "troshka-project": project_id[:8],
                },
                "annotations": {_HAPROXY_TIMEOUT_ANNOTATION: "3600s"},
            },
            "spec": route_spec,
        }
        hostname = _create_or_update_route(custom_api, namespace, route_body)

        return {
            "hostname": hostname,
            "route_name": route_name,
            "service_name": svc_name,
        }

    def create_app_proxy_route(
        self, provider, project_id, route_name, source_route_name
    ):
        """Clone the showroom route under a short route name with an explicit
        host on the configured IngressController domain so app-proxy nginx can
        Host-route console/oauth. Returns the route name."""
        custom_api, core_api, _ = _get_k8s_clients(provider)
        ns = _project_ns(provider, project_id)
        try:
            raw = custom_api.get_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=ns,
                plural="routes",
                name=source_route_name,
            )
        except Exception:
            logger.warning(
                "App-proxy route: source route %s not found", source_route_name
            )
            return ""
        src_spec: dict = {}
        if isinstance(raw, dict):
            _s = raw.get("spec")
            if isinstance(_s, dict):
                src_spec = _s
        name = route_name[:63]
        from app.services.openshift_ingress import route_public_host

        apps_domain = _route_apps_domain(custom_api, core_api, provider, ns, project_id)
        route_spec: dict = {
            "to": src_spec.get("to"),
            "port": src_spec.get("port"),
            "tls": src_spec.get("tls"),
        }
        if apps_domain:
            route_spec["host"] = route_public_host(name, ns, apps_domain)
        route_body = {
            "apiVersion": _ROUTE_API_VERSION,
            "kind": "Route",
            "metadata": {
                "name": name,
                "namespace": ns,
                "labels": {
                    "app": "troshka-route-access",
                    "troshka-project": project_id[:8],
                },
                "annotations": {_HAPROXY_TIMEOUT_ANNOTATION: "3600s"},
            },
            "spec": route_spec,
        }
        _create_or_update_route(custom_api, ns, route_body)
        return name

    def find_showroom_route(self, provider, project_id, vm_name, port):
        """Return {"hostname", "route_name"} for the existing showroom Route, or None.

        Prefers the short ``showroom`` name; falls back to legacy
        ``rt-showroom-<port>`` so redeploy finds routes created before the rename.
        """
        custom_api, _core_api, _ = _get_k8s_clients(provider)
        ns = _project_ns(provider, project_id)
        candidates = []
        if (vm_name or "").lower() == "showroom":
            candidates.append("showroom")
        candidates.append(f"rt-{vm_name}-{port}"[:63])
        # Historical edge/passthrough ports used in older deploys
        for legacy_port in (80, 443):
            candidates.append(f"rt-showroom-{legacy_port}"[:63])
        seen: set[str] = set()
        for route_name in candidates:
            if route_name in seen:
                continue
            seen.add(route_name)
            try:
                raw = custom_api.get_namespaced_custom_object(
                    group=_ROUTE_API,
                    version="v1",
                    namespace=ns,
                    plural="routes",
                    name=route_name,
                )
            except Exception:
                continue
            spec: dict = {}
            if isinstance(raw, dict):
                _s = raw.get("spec")
                if isinstance(_s, dict):
                    spec = _s
            return {"hostname": spec.get("host", ""), "route_name": route_name}
        return None

    def get_apps_domain(self, provider) -> str:
        """Cluster apps wildcard for the configured IngressController.

        Reads ``IngressController.status.domain`` for the admin-selected
        controller (default → cluster apps domain; ingress-rhdp-net →
        ``apps.<cluster>.rhdp.net``). Falls back to cluster ingress config /
        api_url derivation when the controller is ``default``.
        """
        custom_api, _core_api, _ = _get_k8s_clients(provider)
        from app.services.openshift_ingress import resolve_apps_domain

        return resolve_apps_domain(
            custom_api, provider.get_credentials().get("api_url", "")
        )

    def delete_route_access(self, provider, project_id, namespace=None):
        custom_api, core_api, _ = _get_k8s_clients(provider)
        ns = namespace or _project_ns(provider, project_id)
        label = f"troshka-project={project_id[:8]}"
        try:
            svcs = core_api.list_namespaced_service(namespace=ns, label_selector=label)
            for svc in getattr(svcs, "items", []):
                core_api.delete_namespaced_service(name=svc.metadata.name, namespace=ns)
        except Exception:
            pass
        try:
            routes = custom_api.list_namespaced_custom_object(
                group=_ROUTE_API,
                version="v1",
                namespace=ns,
                plural="routes",
                label_selector=label,
            )
            for route in dict(routes).get("items", []):  # type: ignore[call-overload]
                custom_api.delete_namespaced_custom_object(
                    group=_ROUTE_API,
                    version="v1",
                    namespace=ns,
                    plural="routes",
                    name=route["metadata"]["name"],
                )
        except Exception:
            pass

    def deploy_project(self, provider, project_id, topology, s3_config, **kwargs):
        from app.services import native_deployment_origin as origin
        from app.services.native_deployment_preflight import worker_attempt
        from app.services.quota_accounting import quotas_enabled

        db = kwargs.get("db")
        intent = origin.active(db, project_id) if db is not None else None
        if (
            intent is None
            and worker_attempt.get() is None
            and _native_managed_dispatch(db, project_id, quotas_enabled())
        ):
            from app.services.native_managed_deploy import create_pending

            create_pending(provider, project_id)
            return f"project-{project_id[:8]}"
        _ensure_operator_crds(provider)

        custom_api, core_api, api_client = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
        from app.services.native_deployment_preflight import worker_attempt

        capturing = (
            intent is not None
            or worker_attempt.get() is not None
            or origin.capture_enabled()
        )
        api = _origin_api(custom_api, core_api, api_client) if capturing else None
        if intent is not None and _origin_resume(db, api, intent):
            return intent.root_name
        if intent is not None:
            launch = origin.load_launch(db, intent)
            return _deploy_project_with_origin(
                provider,
                project_id,
                launch["project_cr"],
                launch["s3_config"],
                launch["cluster_s3"],
                launch["central_s3"],
                db,
                api,
                core_api,
            )
        cluster_s3, central_s3 = _resolve_project_s3_config(provider, kwargs)
        s3_cr_config = _build_project_s3_cr_config(s3_config, cluster_s3)
        _apply_mtu_map(topology, kwargs.get("mtu_map", {}))
        project_cr = _build_troshka_project_cr(
            project_id, namespace, topology, s3_cr_config, central_s3, kwargs
        )
        if capturing:
            if db is None:
                from app.schemas.quota import AccountingUnavailable

                raise AccountingUnavailable(
                    "Native origin capture requires database session"
                )
            return _deploy_project_with_origin(
                provider,
                project_id,
                project_cr,
                s3_config,
                cluster_s3,
                central_s3,
                db,
                api,
                core_api,
            )

        _ensure_project_namespace(core_api, namespace, project_id)
        _write_project_s3_secrets(
            provider, namespace, s3_config, cluster_s3, central_s3
        )

        custom_api.create_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural="troshkaprojects",
            body=project_cr,
        )
        return f"project-{project_id[:8]}"

    def destroy_project(self, provider, project_id):
        _deny_legacy_origin_destroy(project_id)
        custom_api, core_api, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)

        if _namespace_deleting_or_gone(core_api, namespace):
            # The caller polls namespace deletion and runs guarded recovery.
            # Namespace-local permissions may already have been garbage collected.
            return

        _stop_vms_gracefully(custom_api, namespace)
        _wait_for_vmis_terminated(custom_api, namespace)
        _force_delete_vmis(custom_api, namespace)
        _force_delete_virt_launcher_pods(core_api, namespace)
        _wait_for_virt_launchers_gone(custom_api, core_api, namespace)
        _cleanup_volume_attachments(core_api, namespace)
        _delete_vm_crs(custom_api, namespace)
        _delete_namespace_jobs(provider, namespace)
        # Mid-Capturing destroy: reclaim export/scratch PVCs + VolumeSnapshots
        # before namespace delete, or CSI finalizers stick Terminating forever.
        try:
            _cleanup_pattern_capture_temps(provider, namespace)
        except Exception:
            logger.exception(
                "Destroy %s: pattern-capture temp cleanup failed (continuing)",
                project_id[:8],
            )

        # Delete TroshkaProject CR; wait until finalizer finishes. Never delete
        # the Namespace while the CR still exists — that races past Services and
        # can leave orphans that crash OVN (namespace not found on service sync).
        cr_name = f"project-{project_id[:8]}"
        try:
            custom_api.delete_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=namespace,
                plural="troshkaprojects",
                name=cr_name,
            )
        except Exception:
            pass

        if not _wait_for_project_cr_gone(custom_api, namespace, cr_name):
            raise RuntimeError(
                f"TroshkaProject {cr_name} still present after cleanup wait; "
                "refusing to delete namespace (would orphan Services / OVN risk)"
            )

        if not _wait_for_network_crs_gone(custom_api, namespace):
            raise RuntimeError(
                f"TroshkaNetworks still present in {namespace} after cleanup wait; "
                "refusing to delete namespace while network finalizers need its RBAC"
            )

        # Belt-and-suspenders: clear any leftover Services before NS delete.
        _delete_namespaced_services(core_api, namespace)
        if not _wait_for_ns_services_gone(core_api, namespace):
            raise RuntimeError(
                f"Services still present in {namespace} after CR gone; "
                "refusing to delete namespace"
            )

        try:
            core_api.delete_namespace(name=namespace)
        except Exception:
            pass

    def pull_file(
        self, provider, project_id, vm_id, guest_path, *, timeout_s=420, **kwargs
    ):
        """Pull a file from a VM disk via the operator's snapshot+guestfish path.

        Sets a ``file-pull-request`` annotation on the TroshkaProject CR (the
        operator freezes/snapshots the VM's root PVC, guestfish-reads the file
        off a clone, and cleans up), then polls ``status.filePull`` for the
        base64 result keyed by our requestId."""
        import base64
        import time as _time
        import uuid

        custom_api, core_api, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
        cr_name = f"project-{project_id[:8]}"
        vm_name = f"troshka-vm-{vm_id[:8]}"
        pvc_name, size_gb = _resolve_vm_root_pvc(
            custom_api, core_api, namespace, vm_name
        )

        req_id = uuid.uuid4().hex[:12]
        payload = {
            "requestId": req_id,
            "vmName": vm_name,
            "pvcName": pvc_name,
            "sizeGb": size_gb,
            "path": guest_path,
        }
        support_operation = _submit_file_pull(
            custom_api, provider, project_id, namespace, cr_name, payload
        )

        deadline = _time.time() + timeout_s
        while _time.time() < deadline:
            observation: tuple[dict[str, Any], Any] | None = None
            try:
                cr = cast(
                    dict[str, Any],
                    custom_api.get_namespaced_custom_object(
                        group=CRD_GROUP,
                        version=CRD_VERSION,
                        namespace=namespace,
                        plural="troshkaprojects",
                        name=cr_name,
                    ),
                )
                fp = (dict(cr).get("status") or {}).get("filePull") or {}
                observation = (cr, fp)
            except Exception:
                fp = {}
            if (
                observation is not None
                and fp.get("requestId") == req_id
                and fp.get("ready")
            ):
                cr, _ = observation
                if fp.get("error"):
                    raise RuntimeError(f"file-pull failed: {fp['error']}")
                if support_operation is not None:
                    from app.services.native_origin_remote import file_result

                    file_result(support_operation, dict(cr))
                return base64.b64decode(fp.get("contentB64", ""))
            _time.sleep(5)
        raise TimeoutError(f"file-pull timed out for {vm_name}:{guest_path}")

    def get_project_status(self, provider, project_id):
        custom_api, _, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
        try:
            cr = custom_api.get_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=namespace,
                plural="troshkaprojects",
                name=f"project-{project_id[:8]}",
            )
            s = dict(cr).get("status", {})  # type: ignore[call-overload]
            if not isinstance(s, dict):
                s = {}
            # Include DataVolumes from the project namespace
            dvs = []
            try:
                project_dvs = custom_api.list_namespaced_custom_object(
                    group="cdi.kubevirt.io",
                    version="v1beta1",
                    namespace=namespace,
                    plural="datavolumes",
                )
                dvs.extend(dict(project_dvs).get("items", []))  # type: ignore[call-overload]
            except Exception:
                pass
            # Include cache DVs only for golden PVCs this project references
            try:
                # Build set of golden names from project's clone DVs
                golden_refs = set()
                for dv in dvs:
                    source = dv.get("spec", {}).get("source", {})
                    pvc_src = source.get("pvc", {})
                    if pvc_src.get("namespace") == "troshka-cache":
                        golden_refs.add(pvc_src.get("name", ""))
                if golden_refs:
                    cache_dvs = custom_api.list_namespaced_custom_object(
                        group="cdi.kubevirt.io",
                        version="v1beta1",
                        namespace="troshka-cache",
                        plural="datavolumes",
                    )
                    for cdv in dict(cache_dvs).get("items", []):  # type: ignore[call-overload]
                        if cdv.get("metadata", {}).get("name") in golden_refs:
                            dvs.append(cdv)
            except Exception:
                pass
            s["dataVolumes"] = dvs
            return s
        except Exception:
            return {}

    def get_vm_states(self, provider, project_id):
        status = self.get_project_status(provider, project_id)
        return status.get("vmStates", {})


def kubevirt_vm_is_headless(provider, project_id, vm_id, vm_node_data=None) -> bool:
    """True when the VM has no graphical display (serial-only console)."""
    namespace = _project_ns(provider, project_id)
    kv_name = f"troshka-vm-{vm_id[:8]}"
    try:
        custom_api, _, _ = _get_k8s_clients(provider)
        vm = custom_api.get_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachines",
            name=kv_name,
        )
        vm_body = dict(vm) if isinstance(vm, dict) else {}
        spec = vm_body.get("spec") or {}
        template = spec.get("template") if isinstance(spec, dict) else {}
        template = template if isinstance(template, dict) else {}
        template_spec = template.get("spec") if isinstance(template, dict) else {}
        template_spec = template_spec if isinstance(template_spec, dict) else {}
        domain = template_spec.get("domain") if isinstance(template_spec, dict) else {}
        domain = domain if isinstance(domain, dict) else {}
        devices = domain.get("devices") if isinstance(domain, dict) else {}
        devices = devices if isinstance(devices, dict) else {}
        graphics = devices.get("autoattachGraphicsDevice")
        if graphics is False:
            return True
        return False
    except Exception:
        pass
    from app.services.headless import serial_exec_needs_headless

    return serial_exec_needs_headless(
        headless=(vm_node_data or {}).get("headless"),
        serial_exec_type=(vm_node_data or {}).get("serialExecType") or "",
    )


def _virt_launcher_compute_ready(pod) -> bool:
    """True when the virt-launcher ``compute`` container is running."""
    for cs in pod.status.container_statuses or []:
        if cs.name == "compute" and cs.ready:
            return True
    return False


def wait_virt_launcher_gone(
    core_v1, namespace: str, kv_name: str, timeout: int = 60
) -> bool:
    """Wait until no virt-launcher pod exists for the VM."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pods = core_v1.list_namespaced_pod(
            namespace=namespace,
            label_selector=f"vm.kubevirt.io/name={kv_name}",
        )
        running = [
            p
            for p in pods.items or []
            if (p.metadata.name or "").startswith("virt-launcher-")
        ]
        if not running:
            return True
        time.sleep(2)
    return False


def force_stop_kubevirt_vm(custom_api, core_api, namespace: str, kv_name: str) -> None:
    """Power off a VM immediately (no ACPI graceful shutdown).

    Do NOT patch runStrategy=Halted while a VMI is still running — that sends
    ACPI shutdown to the guest. Kill the VMI/launcher first, then set Halted so
    the VM does not immediately respawn.
    """
    try:
        custom_api.delete_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version="v1",
            namespace=namespace,
            plural="virtualmachineinstances",
            name=kv_name,
            grace_period_seconds=0,
        )
    except Exception:
        pass
    try:
        pods = core_api.list_namespaced_pod(
            namespace=namespace,
            label_selector=f"vm.kubevirt.io/name={kv_name}",
        )
        for pod in pods.items or []:
            name = pod.metadata.name or ""
            if not name.startswith("virt-launcher-"):
                continue
            try:
                core_api.delete_namespaced_pod(
                    name=name,
                    namespace=namespace,
                    grace_period_seconds=0,
                )
            except Exception:
                pass
    except Exception:
        pass
    if not wait_virt_launcher_gone(core_api, namespace, kv_name, timeout=30):
        logger.warning(
            "Timed out waiting for virt-launcher to terminate (namespace=%s)",
            sanitize_log(namespace),
        )
    try:
        patch_kubevirt_run_strategy(custom_api, namespace, kv_name, "Halted")
    except Exception:
        pass
    logger.info("Force-stopped KubeVirt VM (namespace=%s)", sanitize_log(namespace))


def wait_virt_launcher_compute_ready(
    core_v1, namespace: str, kv_name: str, timeout: int = 180
) -> str | None:
    """Wait for a virt-launcher pod with a ready ``compute`` container.

    Pod phase ``Running`` alone is insufficient — exec without ``container=compute``
    fails with "container not found" until the compute container is ready.
    Returns the pod name, or None on timeout.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        pods = core_v1.list_namespaced_pod(
            namespace=namespace,
            label_selector=f"vm.kubevirt.io/name={kv_name}",
        )
        for pod in pods.items or []:
            name = pod.metadata.name or ""
            if not name.startswith("virt-launcher-"):
                continue
            if pod.status.phase == "Running" and _virt_launcher_compute_ready(pod):
                return name
        time.sleep(2)
    return None


def wipe_boot_disk_in_virt_launcher(
    core_v1, namespace: str, pod_name: str, disk_path: str
) -> None:
    """Zero the first 1 MiB of a disk image inside the virt-launcher compute container."""
    from kubernetes import stream
    from kubernetes.client.exceptions import ApiException

    cmd = [
        "dd",
        "if=/dev/zero",
        f"of={disk_path}",
        "bs=1M",
        "count=1",
        "conv=notrunc",
    ]
    try:
        resp = stream.stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container="compute",
            command=cmd,
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
        )
    except ApiException as e:
        reason = getattr(e, "reason", None) or str(e)
        raise RuntimeError(
            f"exec dd in {pod_name} failed for {disk_path}: {reason}"
        ) from e
    except Exception as e:
        raise RuntimeError(f"exec dd in {pod_name} failed for {disk_path}: {e}") from e
    logger.info(
        "Wiped boot disk %s in %s: %s", disk_path, pod_name, (resp or "").strip()
    )


def _find_virt_launcher(core_v1, namespace, vm_name):
    """Find the running virt-launcher pod for a VM, or raise RuntimeError."""
    pod_list: list = getattr(
        core_v1.list_namespaced_pod(
            namespace, label_selector=f"vm.kubevirt.io/name={vm_name}"
        ),
        "items",
        [],
    )
    for p in pod_list:
        if (
            p.metadata.name.startswith("virt-launcher-")
            and p.status.phase == "Running"
            and _virt_launcher_compute_ready(p)
        ):
            return p
    raise RuntimeError(f"No running virt-launcher pod for {vm_name}")


def _poll_guest_exec(pod_exec_fn, domain, pid, timeout):
    """Poll guest-exec-status until the command completes or times out."""
    import base64
    import json

    status_payload = json.dumps(
        {
            "execute": "guest-exec-status",
            "arguments": {"pid": pid},
        }
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        sr = pod_exec_fn(
            ["virsh", "qemu-agent-command", domain, status_payload, "--timeout", "10"],
        )
        status = json.loads(sr).get("return", {})
        if status.get("exited"):
            stdout = ""
            stderr = ""
            if status.get("out-data"):
                stdout = base64.b64decode(status["out-data"]).decode(
                    "utf-8", errors="replace"
                )
            if status.get("err-data"):
                stderr = base64.b64decode(status["err-data"]).decode(
                    "utf-8", errors="replace"
                )
            return {
                "output": stdout,
                "error": stderr,
                "exit_code": status.get("exitcode", -1),
                "method": "guest-agent",
            }
        time.sleep(0.5)

    raise RuntimeError(f"guest-exec timed out after {timeout}s (pid={pid})")


def kubevirt_exec_guest_agent(provider, project_id, vm_id, command, timeout=600):
    """Execute command via qemu-guest-agent inside the virt-launcher pod."""
    import json

    _, core_v1, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    vm_name = f"troshka-vm-{vm_id[:8]}"

    launcher = _find_virt_launcher(core_v1, namespace, vm_name)

    from kubernetes.stream import stream as k8s_stream

    def _pod_exec_raw(pod_name, ns, cmd, req_timeout=30):
        """Exec in pod and return raw stdout (not Python-parsed)."""
        ws = k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            ns,
            container="compute",
            command=cmd,
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=False,
            _request_timeout=req_timeout,
        )
        out = ""
        while ws.is_open():
            ws.update(timeout=req_timeout)
            if ws.peek_stdout():
                out += ws.read_stdout()
            if ws.peek_stderr():
                ws.read_stderr()
        ws.close()
        return out

    # Discover the libvirt domain name inside the pod
    resp = k8s_stream(
        core_v1.connect_get_namespaced_pod_exec,
        launcher.metadata.name,
        namespace,
        container="compute",
        command=["virsh", "list", "--name"],
        stderr=True,
        stdout=True,
        stdin=False,
        tty=False,
        _preload_content=True,
        _request_timeout=30,
    )
    domain = resp.strip().split("\n")[0].strip()
    if not domain:
        raise RuntimeError("No libvirt domain found in virt-launcher pod")

    # Check guest agent availability
    check_resp = _pod_exec_raw(
        launcher.metadata.name,
        namespace,
        [
            "virsh",
            "qemu-agent-command",
            domain,
            '{"execute":"guest-info"}',
            "--timeout",
            "10",
        ],
    )
    if "error" in check_resp.lower() and "guest agent" in check_resp.lower():
        raise RuntimeError(f"Guest agent not available: {check_resp}")

    try:
        info = json.loads(check_resp)
        cmds = info.get("return", {}).get("supported_commands", [])
        exec_cmd = next((c for c in cmds if c.get("name") == "guest-exec"), None)
        if exec_cmd and not exec_cmd.get("enabled", False):
            raise RuntimeError("guest-exec is disabled (blocked by guest agent config)")
    except (json.JSONDecodeError, StopIteration):
        pass

    # Execute command
    exec_payload = json.dumps(
        {
            "execute": "guest-exec",
            "arguments": {
                "path": "/bin/sh",
                "arg": ["-c", command],
                "capture-output": True,
            },
        }
    )
    exec_resp = _pod_exec_raw(
        launcher.metadata.name,
        namespace,
        ["virsh", "qemu-agent-command", domain, exec_payload, "--timeout", "10"],
    )
    parsed = json.loads(exec_resp)
    pid = parsed.get("return", {}).get("pid")
    if pid is None:
        raise RuntimeError(f"No PID in guest-exec response: {exec_resp}")

    # Poll for completion via extracted helper
    def _bound_exec(cmd):
        return _pod_exec_raw(launcher.metadata.name, namespace, cmd)

    return _poll_guest_exec(_bound_exec, domain, pid, timeout)


def _find_exec_pod(core_v1, namespace, project_id):
    """Find the exec pod for a project, falling back to dnsmasq pod."""
    project_name = f"project-{project_id[:8]}"
    exec_pods: list = getattr(
        core_v1.list_namespaced_pod(
            namespace,
            label_selector=f"app=troshka-exec,troshka-project={project_name}",
        ),
        "items",
        [],
    )
    for p in exec_pods:
        if p.status.phase == "Running":
            return p
    dns_pods: list = getattr(
        core_v1.list_namespaced_pod(namespace, label_selector="app=troshka-dnsmasq"),
        "items",
        [],
    )
    for p in dns_pods:
        if p.status.phase == "Running":
            return p
    return None


def kubevirt_exec_ssh(
    provider, project_id, _vm_id, vm_ip, username, password, command, timeout=600
):
    """Execute command via SSH from the exec pod (or dnsmasq pod fallback)."""
    _, core_v1, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)

    exec_pod = _find_exec_pod(core_v1, namespace, project_id)
    if not exec_pod:
        raise RuntimeError("No running exec pod found")

    if not vm_ip:
        raise RuntimeError("No VM IP for SSH exec")
    if not password:
        raise RuntimeError(
            "No password for SSH exec (key auth not supported on KubeVirt)"
        )

    ssh_cmd = [
        "sshpass",
        "-p",
        password,
        "ssh",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        f"ConnectTimeout={min(timeout, 10)}",
        f"{username}@{vm_ip}",
        command,
    ]
    resp = _kubevirt_ws_pod_exec(
        core_v1, exec_pod.metadata.name, namespace, ssh_cmd, timeout
    )
    return {
        "output": resp,
        "error": "",
        "exit_code": 0,
        "method": "ssh",
    }


def _kubevirt_ws_pod_exec(core_v1, pod_name, namespace, command, timeout, attempts=3):
    """Run a pod-exec websocket stream, tolerating transient empty responses.

    k8s_stream(_preload_content=True) raises AttributeError("'NoneType' object has
    no attribute 'decode'") when the websocket yields no body — e.g. the API
    server closed the stream or the exec outlived its idle timeout (seen when a
    long-running SSH wait_for holds the exec open). Retry briefly, then surface a
    clean error instead of the confusing NoneType crash. Returns "" if the stream
    legitimately produced no output.
    """
    import time

    from kubernetes.stream import stream as k8s_stream

    last_err = None
    for attempt in range(attempts):
        try:
            resp = k8s_stream(
                core_v1.connect_get_namespaced_pod_exec,
                pod_name,
                namespace,
                command=command,
                stderr=True,
                stdout=True,
                stdin=False,
                tty=False,
                _preload_content=True,
                _request_timeout=timeout + 10,
            )
            return resp or ""
        except AttributeError as e:
            # 'NoneType' object has no attribute 'decode' — empty/closed stream.
            last_err = e
            if attempt + 1 < attempts:
                time.sleep(1 + attempt)
    raise RuntimeError(
        "pod exec stream returned no data (websocket closed or idle timeout)"
    ) from last_err


def _safe_ssh_remote_path(remote_path: str) -> str:
    """Reject shell metacharacters before building remote SSH commands."""
    path = (remote_path or "").strip()
    if not path or path.startswith("-") or any(c in path for c in "\n\r\0"):
        raise ValueError("invalid remote path")
    if not re.match(r"^[/\w.@+-]+$", path):
        raise ValueError("invalid remote path")
    return path


def kubevirt_upload_to_vm(
    provider,
    project_id,
    vm_ip,
    username,
    password,
    file_bytes,
    remote_path,
    mode="0644",
    timeout=600,
):
    """Upload a file to a VM via SSH from the project exec pod."""
    import base64
    import shlex
    import uuid

    if not password:
        raise RuntimeError("No password for KubeVirt file upload")

    remote_path = _safe_ssh_remote_path(remote_path)
    # Guest VM ephemeral staging; moved to dest then removed (not host /tmp).
    tmp = f"/tmp/troshka-up-{uuid.uuid4().hex}"  # NOSONAR — guest staging path
    tmp_q = shlex.quote(tmp)
    dest_q = shlex.quote(remote_path)
    parent_q = shlex.quote(os.path.dirname(remote_path) or ".")

    payload = base64.b64encode(file_bytes).decode("ascii")
    chunk_size = 24000
    for idx in range(0, len(payload), chunk_size):
        chunk = payload[idx : idx + chunk_size]
        redir = ">" if idx == 0 else ">>"
        cmd = f"printf '%s' {shlex.quote(chunk)} | base64 -d {redir} {tmp_q}"
        kubevirt_exec_ssh(
            provider,
            project_id,
            None,
            vm_ip,
            username,
            password,
            cmd,
            timeout=timeout,
        )

    finalize = f"mkdir -p {parent_q} && mv {tmp_q} {dest_q} && chmod {mode} {dest_q}"
    return kubevirt_exec_ssh(
        provider,
        project_id,
        None,
        vm_ip,
        username,
        password,
        finalize,
        timeout=timeout,
    )


def kubevirt_download_from_vm(
    provider, project_id, vm_ip, username, password, remote_path, timeout=600
):
    """Download a file from a VM via SSH from the project exec pod."""
    import base64
    import shlex

    if not password:
        raise RuntimeError("No password for KubeVirt file download")

    remote_path = _safe_ssh_remote_path(remote_path)
    cmd = f"base64 -w0 {shlex.quote(remote_path)}"
    result = kubevirt_exec_ssh(
        provider,
        project_id,
        None,
        vm_ip,
        username,
        password,
        cmd,
        timeout=timeout,
    )
    raw = (result.get("output") or "").strip()
    return base64.b64decode(raw)


_CHAR_TO_KEYS = {}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _CHAR_TO_KEYS[_c] = [f"KEY_{_c.upper()}"]
    _CHAR_TO_KEYS[_c.upper()] = ["KEY_LEFTSHIFT", f"KEY_{_c.upper()}"]
for _c in "1234567890":
    _CHAR_TO_KEYS[_c] = [f"KEY_{_c}"]
_CHAR_TO_KEYS.update(
    {
        "!": ["KEY_LEFTSHIFT", "KEY_1"],
        "@": ["KEY_LEFTSHIFT", "KEY_2"],
        "#": ["KEY_LEFTSHIFT", "KEY_3"],
        "$": ["KEY_LEFTSHIFT", "KEY_4"],
        "%": ["KEY_LEFTSHIFT", "KEY_5"],
        "^": ["KEY_LEFTSHIFT", "KEY_6"],
        "&": ["KEY_LEFTSHIFT", "KEY_7"],
        "*": ["KEY_LEFTSHIFT", "KEY_8"],
        "(": ["KEY_LEFTSHIFT", "KEY_9"],
        ")": ["KEY_LEFTSHIFT", "KEY_0"],
        " ": ["KEY_SPACE"],
        "\n": ["KEY_ENTER"],
        "\t": ["KEY_TAB"],
        "-": ["KEY_MINUS"],
        "=": ["KEY_EQUAL"],
        "[": ["KEY_LEFTBRACE"],
        "]": ["KEY_RIGHTBRACE"],
        "\\": ["KEY_BACKSLASH"],
        ";": ["KEY_SEMICOLON"],
        "'": ["KEY_APOSTROPHE"],
        "`": ["KEY_GRAVE"],
        ",": ["KEY_COMMA"],
        ".": ["KEY_DOT"],
        "/": ["KEY_SLASH"],
        "_": ["KEY_LEFTSHIFT", "KEY_MINUS"],
        "+": ["KEY_LEFTSHIFT", "KEY_EQUAL"],
        "{": ["KEY_LEFTSHIFT", "KEY_LEFTBRACE"],
        "}": ["KEY_LEFTSHIFT", "KEY_RIGHTBRACE"],
        "|": ["KEY_LEFTSHIFT", "KEY_BACKSLASH"],
        ":": ["KEY_LEFTSHIFT", "KEY_SEMICOLON"],
        '"': ["KEY_LEFTSHIFT", "KEY_APOSTROPHE"],
        "~": ["KEY_LEFTSHIFT", "KEY_GRAVE"],
        "<": ["KEY_LEFTSHIFT", "KEY_COMMA"],
        ">": ["KEY_LEFTSHIFT", "KEY_DOT"],
        "?": ["KEY_LEFTSHIFT", "KEY_SLASH"],
    }
)


def _vnc_login(
    send_keys_fn, send_text_fn, screenshot_ocr_fn, detect_state_fn, username, password
):
    """Handle the VNC login loop. Returns True if shell prompt is reached."""
    for _ in range(6):
        ocr = screenshot_ocr_fn()
        state = detect_state_fn(ocr)

        if state == "shell":
            return True
        if state == "unknown":
            send_keys_fn("KEY_ENTER")
            time.sleep(1)
            continue
        if state == "login":
            send_text_fn(username + "\n")
            time.sleep(2)
            continue
        if state == "login_submit":
            send_keys_fn("KEY_ENTER")
            time.sleep(2)
            continue
        if state == "password":
            send_text_fn(password + "\n")
            time.sleep(3)
            if detect_state_fn(screenshot_ocr_fn()) == "shell":
                return True
    return False


def _find_vnc_pods(core_v1, namespace, vm_name):
    """Find the virt-launcher and exec pods for VNC operations."""
    all_pods: list = getattr(core_v1.list_namespaced_pod(namespace), "items", [])
    launcher = None
    exec_pod = None
    for p in all_pods:
        if not p.status or p.status.phase != "Running":
            continue
        if p.metadata.name.startswith("virt-launcher-") and vm_name in p.metadata.name:
            launcher = p
        if p.metadata.name.startswith("exec-"):
            exec_pod = p
    if not launcher:
        raise RuntimeError(f"No running virt-launcher pod for {vm_name}")
    if not exec_pod:
        raise RuntimeError("No running exec pod for VNC OCR")
    return launcher, exec_pod


def _make_pod_exec_fn(core_v1, pod_name, namespace, container):
    """Create a callable that executes commands in a specific pod container."""
    from kubernetes.stream import stream as k8s_stream

    def _exec(cmd, req_timeout=15):
        # Use _preload_content=False + an explicit read loop. _preload_content=True
        # is flaky: it raises "'NoneType' object has no attribute 'decode'" both
        # for no-stdout commands (virsh send-key/rm) AND intermittently for
        # commands that DO have output (virsh list), so catching that error loses
        # real output. The streaming read reliably returns "" for empty and the
        # full text otherwise.
        resp = k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container=container,
            command=cmd,
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=False,
            _request_timeout=req_timeout,
        )
        out = ""
        try:
            while resp.is_open():
                resp.update(timeout=req_timeout)
                if resp.peek_stdout():
                    out += resp.read_stdout()
                if resp.peek_stderr():
                    resp.read_stderr()
        finally:
            resp.close()
        return out.strip()

    return _exec


def _detect_vnc_state(ocr_text):
    """Detect console state from OCR text: login, password, shell, or unknown."""
    import re

    text = ocr_text.strip()
    if not text or len(text) < 3:
        return "unknown"
    last_lines = "\n".join(text.split("\n")[-5:])
    if re.search(r"[Pp]ass[wvu]ord(?:\s*:)?\s*$", last_lines, re.MULTILINE):
        return "password"
    if re.search(r"[\]$#~]\s*$", last_lines, re.MULTILINE):
        return "shell"
    if re.search(
        r"\blogin(?:\s*:)?\s*[\w.-]+\s*$", last_lines, re.IGNORECASE | re.MULTILINE
    ):
        return "login_submit"
    if re.search(r"\blogin\s*:?", last_lines, re.IGNORECASE | re.MULTILINE):
        return "login"
    return "unknown"


def _vnc_screenshot_ocr(launcher_exec_fn, tools_exec_fn, domain):
    """Take a screenshot via virsh and OCR it via the tools pod."""
    img_path = "/tmp/troshka-screen.ppm"
    launcher_exec_fn(["virsh", "-c", _QEMU_SESSION_URI, "screenshot", domain, img_path])
    b64 = launcher_exec_fn(["base64", "-w0", img_path], req_timeout=10)
    launcher_exec_fn(["rm", "-f", img_path])
    if not b64:
        return ""
    tools_exec_fn(
        ["bash", "-c", f"cat > /tmp/screen.b64 << 'ENDOFB64'\n{b64}\nENDOFB64"],
        req_timeout=10,
    )
    result = tools_exec_fn(
        [
            "bash",
            "-c",
            "base64 -d /tmp/screen.b64 | tesseract stdin stdout 2>/dev/null;"
            " rm -f /tmp/screen.b64",
        ],
        req_timeout=15,
    )
    return result


def _vnc_send_text(send_keys_fn, text):
    """Send text character-by-character via virsh send-key."""
    for ch in text:
        keys = _CHAR_TO_KEYS.get(ch)
        if keys:
            send_keys_fn(*keys)


def _parse_vnc_markers(text):
    """Extract output and exit code from VNC OCR text between markers."""
    import re

    m = re.search(
        r"TROSHKA_BEGIN[^\S\n]*\n(.*?)TROSHKA_EXIT[^\S\n]*(\d+)?", text, re.DOTALL
    )
    if m:
        output = m.group(1).strip()
        exit_code = int(m.group(2)) if m.group(2) else None
    else:
        output = text.strip()
        exit_code = None
    return output, exit_code


def kubevirt_exec_vnc(
    provider, project_id, vm_id, username, password, command, timeout=600
):
    """Execute command via VNC console: virsh send-key + screenshot + OCR.

    Screenshot taken in virt-launcher pod, OCR runs in the exec/tools pod
    (which has tesseract installed).
    """
    import time

    if not password:
        raise RuntimeError("Password required for VNC console exec")

    _, core_v1, _ = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    vm_name = f"troshka-vm-{vm_id[:8]}"

    launcher, exec_pod = _find_vnc_pods(core_v1, namespace, vm_name)

    _launcher_exec = _make_pod_exec_fn(
        core_v1, launcher.metadata.name, namespace, "compute"
    )
    _tools_exec = _make_pod_exec_fn(core_v1, exec_pod.metadata.name, namespace, "exec")

    resp = _launcher_exec(["virsh", "-c", _QEMU_SESSION_URI, "list", "--name"])
    domain = resp.split("\n")[0].strip()
    if not domain:
        raise RuntimeError("No libvirt domain found in virt-launcher pod")

    def _send_keys(*keys):
        _launcher_exec(
            ["virsh", "-c", _QEMU_SESSION_URI, "send-key", domain] + list(keys)
        )

    def send_text_fn(text):
        return _vnc_send_text(_send_keys, text)

    def screenshot_fn():
        return _vnc_screenshot_ocr(_launcher_exec, _tools_exec, domain)

    _send_keys("KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_F3")
    time.sleep(2)

    logged_in = _vnc_login(
        _send_keys, send_text_fn, screenshot_fn, _detect_vnc_state, username, password
    )

    if not logged_in:
        return {
            "output": "",
            "error": "Could not reach shell prompt via VNC console",
            "exit_code": None,
            "method": "vnc",
        }

    send_text_fn("clear\n")
    time.sleep(0.5)
    wrapped = f"echo TROSHKA_BEGIN; {command} 2>&1; echo TROSHKA_EXIT $?"
    send_text_fn(wrapped + "\n")

    ocr = ""
    deadline = time.time() + min(timeout, 60)
    while time.time() < deadline:
        time.sleep(2)
        ocr = screenshot_fn()
        if "TROSHKA_EXIT" in ocr:
            break

    output, exit_code = _parse_vnc_markers(ocr)

    _send_keys("KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_F1")

    return {
        "output": output,
        "error": "",
        "exit_code": exit_code,
        "method": "vnc",
    }


class _VirtLauncherSerialConnection:
    """Bidirectional serial stream via virt-launcher pod exec + socat."""

    def __init__(self, stream):
        self._stream = stream
        self._timeout = 0.5

    def settimeout(self, timeout):
        self._timeout = timeout

    def send(self, data):
        if isinstance(data, bytes):
            data = data.decode("utf-8", errors="replace")
        self._stream.write_stdin(data)

    def recv(self):
        import websocket

        deadline = time.time() + self._timeout
        while time.time() < deadline:
            if not self._stream.is_open():
                raise websocket.WebSocketConnectionClosedException(
                    "serial stream closed"
                )
            remaining = max(0.1, deadline - time.time())
            self._stream.update(timeout=remaining)
            if self._stream.peek_stdout():
                chunk = self._stream.read_stdout()
                if isinstance(chunk, bytes):
                    return chunk.decode("utf-8", errors="replace")
                return chunk
        raise websocket.WebSocketTimeoutException("serial read timed out")

    def close(self):
        try:
            self._stream.close()
        except Exception:
            pass


def _serial_socket_path(custom_api, namespace, vm_name):
    """Return the virt-serial0 unix socket path inside the virt-launcher pod."""
    vmi = custom_api.get_namespaced_custom_object(
        group=_KUBEVIRT_API_GROUP,
        version="v1",
        namespace=namespace,
        plural="virtualmachineinstances",
        name=vm_name,
    )
    uid = (vmi.get("metadata") or {}).get("uid")
    if not uid:
        raise RuntimeError(f"VMI {vm_name} has no UID")
    return f"/var/run/kubevirt-private/{uid}/virt-serial0"


def _open_virt_launcher_serial_stream(provider, namespace, vm_name, timeout):
    """Open a raw exec stream to virt-serial0 inside the virt-launcher pod."""
    from kubernetes.stream import stream as k8s_stream

    custom_api, core_v1, _ = _get_k8s_clients(provider)
    launcher = _find_virt_launcher(core_v1, namespace, vm_name)
    socket_path = _serial_socket_path(custom_api, namespace, vm_name)
    req_timeout = min(timeout, 30)
    return k8s_stream(
        core_v1.connect_get_namespaced_pod_exec,
        launcher.metadata.name,
        namespace,
        container="compute",
        command=["socat", "-", f"UNIX-CONNECT:{socket_path}"],
        stderr=True,
        stdout=True,
        stdin=True,
        tty=False,
        _preload_content=False,
        _request_timeout=req_timeout,
    )


def _create_console_ws(provider, namespace, vm_name, timeout):
    """Open a serial console stream to a KubeVirt VMI.

    The KubeVirt API WebSocket console subresource does not reliably deliver
    guest output through the apiserver proxy (virtctl works via client-go's
    wrapped dialer).  Connect directly to virt-serial0 in the virt-launcher
    pod instead — same socket virt-handler proxies for the API console.
    """
    return _VirtLauncherSerialConnection(
        _open_virt_launcher_serial_stream(provider, namespace, vm_name, timeout)
    )


def _console_ws_read(ws, secs):
    """Read all available data from WebSocket within timeout."""
    import time

    import websocket

    buf = ""
    deadline = time.time() + secs
    ws.settimeout(0.5)
    while time.time() < deadline:
        try:
            data = ws.recv()
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            buf += data
        except websocket.WebSocketTimeoutException:
            if buf:
                break
    return buf


def _console_ws_send(ws, text):
    """Send text data over WebSocket."""
    ws.send(text.encode("utf-8") if isinstance(text, str) else text)


def _console_handle_login(ws, combined, username, password):
    """Detect and handle login/password prompts on the serial console."""
    if "login:" in combined.lower():
        _console_ws_send(ws, f"{username}\n")
        _console_ws_read(ws, 2)
        _console_ws_send(ws, f"{password}\n")
        login_resp = _console_ws_read(ws, 3)
        if "login incorrect" in login_resp.lower():
            raise RuntimeError("Console login failed")
    elif "password:" in combined.lower():
        _console_ws_send(ws, f"{password}\n")
        login_resp = _console_ws_read(ws, 3)
        if "login incorrect" in login_resp.lower():
            raise RuntimeError("Console login failed")


def _parse_console_output(raw_output):
    """Strip ANSI codes and extract output between TROSHKA markers."""
    import sys
    from pathlib import Path

    src = Path(__file__).resolve().parents[4]
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from troshka_serial.linux import parse_marker_output

    return parse_marker_output(raw_output)


def kubevirt_exec_console(
    provider, project_id, vm_id, username, password, command, timeout=600
):
    """Execute command via KubeVirt serial console (WebSocket-based)."""
    import time

    _, _core_v1, _api_client = _get_k8s_clients(provider)
    namespace = _project_ns(provider, project_id)
    vm_name = f"troshka-vm-{vm_id[:8]}"

    if not password:
        raise RuntimeError("Password required for console exec")

    ws = None
    try:
        ws = _create_console_ws(provider, namespace, vm_name, timeout)

        initial = _console_ws_read(ws, 3)
        _console_ws_send(ws, "\n")
        prompt_check = _console_ws_read(ws, 3)
        combined = initial + prompt_check

        _console_handle_login(ws, combined, username, password)

        _console_ws_send(ws, "echo TROSHKA_BEGIN\n")
        _console_ws_read(ws, 1)
        _console_ws_send(ws, f"({command}) 2>&1; echo TROSHKA_END $?\n")

        output = ""
        deadline = time.time() + min(timeout, 300)
        while time.time() < deadline:
            chunk = _console_ws_read(ws, 2)
            output += chunk
            if "TROSHKA_END" in output:
                break

        body, exit_code = _parse_console_output(output)

        return {
            "output": body,
            "error": "",
            "exit_code": exit_code,
            "method": "console",
        }
    finally:
        if ws:
            try:
                ws.close()
            except Exception:
                pass
