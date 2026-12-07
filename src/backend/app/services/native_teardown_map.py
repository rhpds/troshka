"""Seal a VM→PVC→RBD teardown map before namespace drain.

Prefer retained custody liabilities. When the receipt cannot account for every
live claim (a VM restart recreates its persistent-state PVC under a new UID, and
enrollment receipts are enrollment-time snapshots), fall back to the latest
accepted collector snapshot scoped to this project root. That snapshot already
carries the resolved ``image_key`` for each claim, so coverage is real identities
rather than name-only targets. Only then inventory the project namespace —
never a domain-wide collector scan. When CSI journal resolve is unavailable,
seal soft reclaim targets from PV volumeAttributes/handles.
"""

from app.schemas.kubevirt_storage import VolumeBinding
from app.schemas.native_project_cleanup import StorageLiabilities
from app.services import native_deployment_origin as origin
from app.services.kubevirt_storage_enrollment import digest
from app.services.kubevirt_storage_inventory import BindingError, _pvc_binding

# Soft collector debts cleared once a live map is sealed (possibly empty).
_SOFT_COVERAGE = frozenset(
    {"storage_coverage_unavailable", "storage_coverage_incomplete"}
)

# Accepted snapshots are append-only; a handful of recent reports is enough to
# find one that still covers the live claim set after a VM recreation.
_SNAPSHOT_SCAN_LIMIT = 5


def map_sealed(work):
    """True when soft coverage debts no longer block NS teardown."""
    return not (set(work.liabilities.unresolved) & _SOFT_COVERAGE)


def hard_debts(liabilities):
    """Any non-coverage debt still blocks destructive NS delete."""
    return sorted(d for d in liabilities.unresolved if d not in _SOFT_COVERAGE)


def _root_for(work):
    selected = work.authority
    if selected.root is not None:
        return selected.root
    from app.schemas.kubevirt_storage import ProjectRoot

    return ProjectRoot(
        project_id=selected.project_id,
        cluster_key=selected.cluster_uid,
        namespace=selected.namespace,
        namespace_uid=selected.namespace_uid,
        project_cr_uid=selected.root_uid or selected.namespace_uid,
        deployment_generation=None,
    )


def _pv_index(api):
    try:
        return {pv["metadata"]["name"]: pv for pv in api.rows("PersistentVolume", None)}
    except Exception:
        return {}


def _soft_target(pv):
    """Name-based reclaim target from CSI PV attrs (no journal)."""
    if not isinstance(pv, dict):
        return None
    csi = (pv.get("spec") or {}).get("csi") or {}
    driver = csi.get("driver") or ""
    if "rbd.csi.ceph.com" not in driver:
        return None
    import re

    attrs = csi.get("volumeAttributes") or {}
    handle = csi.get("volumeHandle") or ""
    image = attrs.get("imageName") or ""
    if not image:
        match = re.search(
            r"(csi-vol-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            handle,
        )
        image = match.group(1) if match else ""
    if not image:
        return None
    return {
        "pool": attrs.get("pool") or "ocs-storagecluster-cephblockpool",
        "image": image,
        "pv": pv.get("metadata", {}).get("name") or "",
    }


def _live_bindings(api, work):
    """PVC→ImageKey bindings when api.resolve_csi is available.

    Returns ``(bindings, debts, soft, covered)`` where ``covered`` names the
    claims this observation resolved (a binding, or a name-based target), so a
    retained ``unresolved_pvc`` debt for them can be retired as stale evidence.
    """
    if not hasattr(api, "resolve_csi"):
        return [], [], [], set()
    namespace = work.authority.namespace
    root = _root_for(work)
    pvs = _pv_index(api)
    bindings, debts, soft, covered = [], [], [], set()
    for pvc in api.rows("PersistentVolumeClaim", namespace):
        uid = pvc["metadata"]["uid"]
        try:
            fields, size = _pvc_binding(api, pvc, pvs, namespace)
            owners = [
                o["uid"] for o in pvc.get("metadata", {}).get("ownerReferences", [])
            ]
            bindings.append(
                VolumeBinding(
                    root=root,
                    **fields,
                    provisioned_bytes=size,
                    owner_reference_uids=owners,
                )
            )
            covered.add(uid)
        except BindingError as error:
            volume = (pvc.get("spec") or {}).get("volumeName")
            target = _soft_target(pvs.get(volume or "", {}))
            if target:
                soft.append(target)
                covered.add(uid)
            else:
                debts.append(f"pending_pvc:{uid}:{error.args[0]}")
        except (ValueError, KeyError, TypeError, AttributeError):
            volume = (pvc.get("spec") or {}).get("volumeName")
            target = _soft_target(pvs.get(volume or "", {}))
            if target:
                soft.append(target)
                covered.add(uid)
            else:
                debts.append(f"pending_pvc:{uid}:unresolved")
    return bindings, debts, soft, covered


def _soft_only(api, work):
    """When resolve_csi is unavailable, seal name-based reclaim targets.

    ``covered`` mirrors ``_live_bindings``: only claims with a name target are
    accounted for. An unbound claim has no backend image yet, so it neither
    clears a retained debt nor records one.
    """
    namespace = work.authority.namespace
    pvs = _pv_index(api)
    soft, debts, covered = [], [], set()
    try:
        pvcs = api.rows("PersistentVolumeClaim", namespace)
    except Exception:
        pvcs = []
    for pvc in pvcs:
        uid = pvc["metadata"]["uid"]
        volume = (pvc.get("spec") or {}).get("volumeName")
        target = _soft_target(pvs.get(volume or "", {})) if volume else None
        if target:
            soft.append(target)
            covered.add(uid)
            continue
        if not pvs:
            # Namespace client has no PV inventory; CSI reclaim follows NS delete.
            continue
        if not volume:
            # Still unbound: NS delete cannot orphan a backend image yet.
            continue
        debts.append(f"pending_pvc:{uid}:unresolved")
    return soft, debts, covered


def _clear_soft(unresolved):
    return [d for d in unresolved if d not in _SOFT_COVERAGE]


def _retained(work, live_pvcs, covered):
    """Retained hard debts that the fresh observation has not explained.

    ``unresolved_pvc:<uid>`` means "this claim could not be mapped to a backend
    image" when it was recorded. A newer observation that maps the claim (a
    resolved binding, or a name-based target) or finds it gone is better
    evidence; keeping the debt then wedges teardown forever on a claim that is
    already accounted for — exactly what a VM restart that recreates its
    persistent-state PVC under a new UID produces. An unreadable claim list
    also fails closed.
    """
    kept = []
    for debt in work.liabilities.unresolved:
        if debt in _SOFT_COVERAGE or debt.startswith("pending_pvc:"):
            continue
        if debt.startswith("unresolved_pvc:"):
            uid = debt.split(":", 1)[1]
            if uid in covered:
                continue
            if live_pvcs is not None and uid not in live_pvcs:
                continue
        kept.append(debt)
    return kept


def _liabilities_from_bindings(work, bindings, unresolved):
    """Rebuild liabilities from observed bindings, keeping retained snapshot facts.

    Mirror ``native_cleanup_authority._liabilities``: ancestry intermediates and
    snapshot/restore images are private reclaim obligations too. Dropping them
    here would let a namespace teardown finish without proving their absence.
    """
    retained = work.liabilities
    private = {b.image_key for b in bindings}
    private |= {a.intermediate for a in retained.ancestry}
    private |= {p.image for p in retained.snapshots}
    private |= {p.binding.image_key for p in retained.snapshot_restores}
    shared = {a.source.image_key for a in retained.ancestry}
    shared |= set(retained.shared_images)
    return StorageLiabilities(
        bindings=list(bindings),
        ancestry=list(retained.ancestry),
        private_images=sorted(private - shared, key=lambda k: k.model_dump_json()),
        shared_images=sorted(shared, key=lambda k: k.model_dump_json()),
        unresolved=sorted(unresolved),
        producers=list(retained.producers),
        snapshots=list(retained.snapshots),
        snapshot_restores=list(retained.snapshot_restores),
        snapshot_retirements=list(retained.snapshot_retirements),
        support_boundaries=list(retained.support_boundaries),
    )


def _from_authority(db, api, work):
    """Fresh liabilities from the current custody receipt, or None.

    A retained map can carry stale claim debts (``pending_pvc``/``unresolved_pvc``)
    for a claim that has since been re-observed. The receipt already holds the
    authoritative bindings and an empty debt set; prefer it to the stale payload
    (and to the live namespace, which cannot resolve images).
    """
    from app.models.project import Project
    from app.services import native_cleanup_authority as authority

    try:
        project = db.get(Project, str(work.authority.project_id))
        if project is None:
            return None
        resolved = authority.resolve(db, project)
    except Exception:  # noqa: BLE001 - fall back to the live/collection path
        return None
    if resolved is None or resolved[0] != work.authority:
        return None
    liabilities = resolved[1]
    # Coverage, not provenance: only accept the receipt when it accounts for
    # every claim the namespace still has. An enrolment-time or partial receipt
    # must never authorise deletion.
    try:
        live = {
            row["metadata"]["uid"]
            for row in api.rows("PersistentVolumeClaim", work.authority.namespace)
        }
    except Exception:  # noqa: BLE001 - unreadable namespace must not authorise
        return None
    if not live <= {binding.pvc_uid for binding in liabilities.bindings}:
        return None
    return liabilities


def _same_root(row_root, root):
    """Identity, not name: namespace UID and project id must both match."""
    return (
        isinstance(row_root, dict)
        and str(row_root.get("project_id")) == str(root.project_id)
        and row_root.get("cluster_key") == root.cluster_key
        and row_root.get("namespace") == root.namespace
        and row_root.get("namespace_uid") == root.namespace_uid
    )


def _from_snapshot(db, work, live_pvcs):
    """Cleanup-scoped bindings from the latest accepted collector snapshot.

    Custody receipts are enrolment-level. A claim recreated after enrolment —
    a VM restart recreating its persistent-state PVC under a new UID — can never
    appear in one, so ``_from_authority`` is right to refuse it and every tick
    then blocks on coverage the receipts structurally cannot provide.

    The collector's accepted snapshot is a raw scan of the same namespace and
    already carries the resolved ``image_key`` per claim, so it can account for
    the replacement without a second domain-wide resolve. Only a report the
    collector scoped to *this* project counts (``project_scope`` is set by the
    cleanup-priority request); a domain-wide or enrolment report is not evidence
    that this teardown's claims were observed on purpose. Accept one only when
    every live claim is present, the same fail-closed rule the receipt path
    uses; missing or unreadable evidence simply falls through to the live scan.

    The report carries two claim sets and neither is a superset:
    ``volume_bindings`` is the live scan (a recreated claim appears here only)
    and ``retained_bindings`` is the custody-held set (a superseded claim
    appears here only). Take their union keyed by claim UID, or the replacement
    claim that caused the block is the one claim excluded.
    """
    from app.models.kubevirt_storage import NativeStorageSnapshot

    selected = work.authority
    if selected.domain_id is None or not live_pvcs or not hasattr(db, "query"):
        return None
    root = _root_for(work)
    try:
        reports = (
            db.query(NativeStorageSnapshot)
            .filter_by(domain_id=str(selected.domain_id), accepted=True)
            .order_by(NativeStorageSnapshot.started_at.desc())
            .limit(_SNAPSHOT_SCAN_LIMIT)
            .all()
        )
    except Exception:  # noqa: BLE001 - unreadable evidence is not coverage
        return None
    for report in reports:
        payload = report.payload or {}
        if str(payload.get("project_scope")) != str(selected.project_id):
            continue
        rows, seen = [], set()
        for field in ("volume_bindings", "retained_bindings"):
            for row in payload.get(field) or []:
                uid = row.get("pvc_uid")
                if uid in seen:
                    continue
                seen.add(uid)
                rows.append(row)
        matched = [row for row in rows if _same_root(row.get("root"), root)]
        if not matched:
            continue
        try:
            bindings = [VolumeBinding.model_validate(row) for row in matched]
        except Exception:  # noqa: BLE001 - a malformed snapshot must not authorise
            continue
        covered = {binding.pvc_uid for binding in bindings}
        if not live_pvcs <= covered:
            continue
        return _liabilities_from_bindings(
            work, bindings, _retained(work, live_pvcs, covered)
        )
    return None


def _from_custody(work):
    liabilities = work.liabilities
    if not liabilities.bindings and not liabilities.private_images:
        return None
    return liabilities.model_copy(
        update={"unresolved": sorted(_clear_soft(liabilities.unresolved))}
    )


def _live_pvc_uids(api, namespace):
    """Claim UIDs currently present, or None when the namespace cannot be read."""
    try:
        return {
            row["metadata"]["uid"]
            for row in api.rows("PersistentVolumeClaim", namespace)
        }
    except Exception:  # noqa: BLE001 - unreadable list must fail closed
        return None


def _from_live(api, work):
    bindings, debts, soft, covered = _live_bindings(api, work)
    if not hasattr(api, "resolve_csi"):
        soft, debts, covered = _soft_only(api, work)
        bindings = []
    live_pvcs = _live_pvc_uids(api, work.authority.namespace)
    liabilities = _liabilities_from_bindings(
        work,
        bindings,
        set(_retained(work, live_pvcs, covered)) | set(debts),
    )
    return liabilities, soft


def seal(db, api, work):
    """Persist a teardown map on the cleanup row before VM/NS deletion."""
    from app.services import native_project_namespace_cleanup as cleanup

    if map_sealed(work) and not hard_debts(work.liabilities):
        return work
    soft = []
    # Ephemeral PVC lifecycles (for example vmedia CD-ROM attachments) can leave
    # pending claims for UIDs that no longer exist. Re-observe the live namespace
    # instead of treating those stale claims as permanent hard debt; the live
    # scan still records debts for currently unbound PVCs.
    stale_claims = any(
        debt.startswith(("pending_pvc:", "unresolved_pvc:"))
        for debt in work.liabilities.unresolved
    )
    liabilities = None if stale_claims else _from_custody(work)
    source = "custody"
    if liabilities is None and stale_claims:
        liabilities = _from_authority(db, api, work)
        if liabilities is not None and hard_debts(liabilities):
            liabilities = None
    if liabilities is None and stale_claims:
        # Receipts are enrolment-level and cannot cover a claim recreated after
        # enrolment. The collector's accepted snapshot can, with real image ids.
        liabilities = _from_snapshot(
            db, work, _live_pvc_uids(api, work.authority.namespace)
        )
        if liabilities is not None:
            source = "collector-snapshot"
        if liabilities is not None and hard_debts(liabilities):
            liabilities = None
    if liabilities is None:
        liabilities, soft = _from_live(api, work)
        source = "live-namespace"
    # Empty NS / only soft coverage → empty map is valid.
    if not hard_debts(liabilities):
        liabilities = liabilities.model_copy(
            update={"unresolved": sorted(_clear_soft(liabilities.unresolved))}
        )
    origin.require(
        not hard_debts(liabilities),
        "Verified storage coverage required before destructive cleanup",
    )
    payload = dict(
        source=source,
        private_images=[k.model_dump(mode="json") for k in liabilities.private_images],
        shared_images=[k.model_dump(mode="json") for k in liabilities.shared_images],
        binding_count=len(liabilities.bindings),
        reclaim_targets=soft,
        unresolved=list(liabilities.unresolved),
    )
    work = cleanup._save(
        db,
        work,
        liabilities=liabilities,
        liability_digest=digest(liabilities.model_dump(mode="json")),
        last_error=None,
    )
    cleanup._evidence(db, work, "teardown-map", payload)
    if hasattr(db, "flush"):
        db.flush()
    # Release the cleanup row before the caller's next provider call: holding
    # it across VM/CR I/O serializes every other tick on the same row.
    if hasattr(db, "commit"):
        db.commit()
    return work


def reclaim_targets(db, work):
    """Soft name-based targets sealed on the teardown-map evidence row."""
    from app.models.native_project_cleanup import (
        NativeProjectNamespaceEvidence as Evidence,
    )

    row = (
        db.query(Evidence)
        .filter_by(cleanup_id=str(work.id), phase="teardown-map")
        .one_or_none()
    )
    if row is None:
        return []
    return list(row.payload.get("reclaim_targets") or [])
