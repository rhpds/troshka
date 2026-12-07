"""One retained namespace teardown flow, separate from storage settlement."""

import errno
import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from app.models.native_project_cleanup import NativeProjectNamespaceCleanup as State
from app.models.native_project_cleanup import NativeProjectNamespaceEvidence as Evidence
from app.models.project import Project
from app.schemas.native_project_cleanup import (
    CleanupStorageScope,
    ProjectNamespaceCleanup,
    VMTarget,
)
from app.schemas.quota import AccountingUnavailable
from app.services import native_cleanup_authority as authority
from app.services import native_deployment_origin as origin
from app.services import quota_operations
from app.services.db_locks import (
    LOCK_TIMEOUT_REASON,
    bound_lock_wait,
    is_lock_timeout,
)
from app.services.kubevirt_storage_enrollment import digest
from app.services.native_namespace_client import (
    ACK,
    ANNOTATION,
    OWN_KINDS,
    NamespaceClient,
)

logger = logging.getLogger(__name__)

# Reconcile poll while waiting on collector proof after the namespace is gone.
SETTLEMENT_POLL_SECONDS = 10
# Broader teardown phases (fencing, VM/CR drain, NS terminating).
CLEANUP_POLL_SECONDS = 60


def _verification_budget_seconds():
    """Budget the storage verification inside one tick is allowed."""
    from app.core.config import config

    try:
        return int(
            getattr(config, "native_origin", {}).get(
                "verification_timeout_seconds", 900
            )
        )
    except Exception:  # noqa: BLE001 - fall back to the documented default
        return 900


# A reconcile tick performs the storage verification inline, so the job timeout
# must exceed that verification plus the fence recheck and publication. Sizing it
# independently of the scan is how a tick came to be killed at 1200s while doing
# 15-20 minutes of work.
CLEANUP_JOB_TIMEOUT = max(1800, _verification_budget_seconds() + 900)

# Retry backoff. A teardown that cannot progress (stale toolbox identity, an
# unverifiable storage snapshot, a wedged operator finalizer) used to re-enqueue
# every CLEANUP_POLL_SECONDS with no attempt counter, so one broken project
# emitted ~1440 failed jobs a day and each one re-ran a 2-17 minute provider
# scan. Back off per cleanup and stop after CLEANUP_MAX_ATTEMPTS so a permanently
# broken scope costs ~1 attempt an hour and then leaves a single loud record for
# an operator instead of an unbounded failure stream.
CLEANUP_MAX_ATTEMPTS = 30
CLEANUP_MAX_BACKOFF_SECONDS = 3600
SETTLEMENT_MAX_BACKOFF_SECONDS = 60
# Retry bookkeeping outlives a job, a restart and a rolling deploy.
RETRY_STATE_TTL_SECONDS = 7 * 24 * 3600
_SETTLEMENT_PHASES = frozenset({"namespace_absent", "orphan_reclaim", "settled"})

# Failures that mean "the cluster moved while we were looking", not "this scope
# is broken". The retention scan takes minutes, so these are expected to fire
# occasionally; retrying promptly is correct, and penalising them with the
# exponential backoff turns a one-minute race into an hour-long stall.
TRANSIENT_CONTENTION_TOKENS = (
    "Origin enrollment predecessor changed",
    "Origin enrollment predecessor digest changed",
    "Cleanup resources changed during storage retention",
    "Origin verification must be fresh",
    "Origin prepared project identity changed",
    "Cleanup storage scope predecessor changed",
    "Origin request not independently prepared",
    # A DELETE whose resourceVersion precondition lost a race with the operator
    # re-lists next tick; treat it as contention instead of burning backoff.
    "Native origin inventory resource conflict",
    "lock timeout",
)
TRANSIENT_RETRY_SECONDS = 60
TRANSIENT_FLAG_TTL_SECONDS = 600
_exhausted_logged: set[str] = set()


def request_settlement_collection(work):
    """Kick a cleanup-priority scan as soon as settlement can consume it."""
    selected = work.authority
    if selected.domain_id is None or selected.project_id is None:
        return False
    from app.services.native_collection_jobs import enqueue_collection

    return enqueue_collection(
        str(selected.domain_id), str(selected.project_id), cleanup=True
    )


def nudge_settlement(project_id):
    """Re-run settle soon after a fresh cleanup-priority report lands."""
    from app.core.redis import enqueue_job, get_redis_raw

    with_pending = [
        work
        for work in states_for_project(project_id)
        if work.phase in {"namespace_absent", "settled"}
    ]
    if not with_pending:
        return 0
    redis = get_redis_raw()
    redis.ping()
    count = 0
    for work in with_pending:
        key = "native:namespace-cleanup:" + str(work.id)
        if redis.get(key + ":executing") is not None:
            continue
        redis.delete(key)
        if redis.set(key, "nudge", nx=True, ex=SETTLEMENT_POLL_SECONDS):
            enqueue_job(reconcile, str(work.id), job_timeout=CLEANUP_JOB_TIMEOUT)
            count += 1
    return count


def states_for_project(project_id):
    from app.core.database import SessionLocal

    with SessionLocal() as db:
        return list(states(db, project_id))


def load(row):
    origin.require(
        row is not None and digest(row.payload) == row.digest,
        "Namespace cleanup state changed",
    )
    if TYPE_CHECKING:
        assert row is not None
    return ProjectNamespaceCleanup.model_validate(row.payload)


def states(db, project_id=None, cleanup_id=None):
    query = db.query(State)
    if project_id is not None:
        query = query.filter_by(project_id=str(project_id))
    # A single-row lookup must not load and digest the whole retained history:
    # that turned every settled-key check into a multi-second scan.
    if cleanup_id is not None:
        query = query.filter_by(id=str(cleanup_id))
    return [load(row) for row in query.populate_existing()]


def pending(db, project_id):
    return any(v.phase != "finalized" for v in states(db, project_id))


def _save(db, work, **updates):
    value = ProjectNamespaceCleanup.model_validate({**work.model_dump(), **updates})
    row = db.get(State, str(value.id))
    row.payload = value.model_dump(mode="json")
    row.digest = digest(row.payload)
    project = db.get(Project, str(value.authority.project_id))
    if project is not None and value.last_error:
        project.deploy_error = value.last_error
    db.flush()
    return value


def _evidence(db, work, phase, payload):
    row = (
        db.query(Evidence).filter_by(cleanup_id=str(work.id), phase=phase).one_or_none()
    )
    if row is None:
        db.add(
            Evidence(
                id=str(uuid4()),
                cleanup_id=str(work.id),
                phase=phase,
                digest=digest(payload),
                payload=payload,
            )
        )
    else:
        origin.require(
            row.payload == payload and row.digest == digest(payload),
            "Namespace cleanup evidence changed",
        )
    db.flush()


def _locked(db, cleanup_id, previous=None):
    # A row lock held across another session's provider I/O used to stall this
    # tick for 9-17 minutes. Bound the wait; the caller retries as transient.
    bound_lock_wait(db)
    work = load(
        db.query(State)
        .filter_by(id=str(cleanup_id))
        .populate_existing()
        .with_for_update()
        .one()
    )
    project = db.get(Project, str(work.authority.project_id))
    # Post-release phases own the cleanup row only; undeploy may still have a
    # draft Project without a native provider assignment.
    if work.phase in {"orphan_reclaim", "finalized"} or project is None:
        origin.require(
            work.phase in {"orphan_reclaim", "finalized"} or project is not None,
            "Cleanup project unavailable before finalization",
        )
        origin.require(
            previous is None or work == previous,
            "Namespace cleanup changed during unlocked I/O",
        )
        return project, work
    authority.lock(db, project, work.authority)
    work = load(db.query(State).filter_by(id=str(cleanup_id)).populate_existing().one())
    origin.require(
        previous is None or work == previous,
        "Namespace cleanup changed during unlocked I/O",
    )
    boundary = authority.enrollment_boundary(db, work.authority)
    if previous is not None:
        origin.require(
            boundary == previous.enrollment_boundary,
            "Cleanup live enrollment changed during unlocked I/O",
        )
    elif work.enrollment_boundary != boundary:
        work = _save(db, work, enrollment_boundary=boundary)
    return project, work


DEADLOCK_RETRIES = 3
_DEADLOCK_SQLSTATES = frozenset({"40P01", "40001"})


def request(db, project, mode):
    """Create (or resume) the retained cleanup, retrying lock-order deadlocks.

    Concurrent deletes owned by the same user take shared metering/owner locks
    in different orders, so Postgres can pick one as the deadlock victim. That
    aborted transaction used to surface as a 500 and the delete silently did
    nothing. Retry the whole request on a fresh transaction instead.
    """
    from sqlalchemy.exc import OperationalError

    project_id = str(project.id)
    for attempt in range(DEADLOCK_RETRIES):
        try:
            return _request_once(db, project, mode)
        except OperationalError as error:
            sqlstate = getattr(getattr(error, "orig", None), "pgcode", None)
            if sqlstate not in _DEADLOCK_SQLSTATES or attempt + 1 >= DEADLOCK_RETRIES:
                raise
            logger.warning(
                "cleanup request %s hit %s; retrying transaction %d/%d",
                project_id[:8],
                sqlstate,
                attempt + 1,
                DEADLOCK_RETRIES,
            )
            db.rollback()
            project = db.get(Project, project_id)
            if project is None:
                return None
    return None


def _request_once(db, project, mode):
    from app.core.redis import enqueue_job

    if quota_operations.select_adapter(db, project) != "kubevirt":
        return None
    resolved = authority.lock(db, project)
    if resolved is None:
        return None
    current = [v for v in states(db, project.id) if v.phase != "finalized"]
    if current:
        origin.require(
            len(current) == 1 and current[0].mode == mode,
            "Original cleanup mode already pending",
        )
        _, work = _locked(db, current[0].id)
    else:
        selected, liabilities = resolved
        work = ProjectNamespaceCleanup(
            id=uuid4(),
            authority=selected,
            mode=mode,
            liabilities=liabilities,
            liability_digest=digest(liabilities.model_dump(mode="json")),
            prepared_at=quota_operations.now(),
        )
        payload = work.model_dump(mode="json")
        db.add(
            State(
                id=str(work.id),
                project_id=project.id,
                payload=payload,
                digest=digest(payload),
            )
        )
        if selected.source_kind == "origin":
            origin.cancel(db, project.id)
        project.state, project.deploy_error = (
            "cleanup_pending",
            "Namespace cleanup and known-storage orphan reclaim pending",
        )
        db.flush()
        _evidence(db, work, "requested", payload)
    from app.services.quota_cleanup import freeze_cleanup_metering

    freeze_cleanup_metering(db, project)
    db.commit()
    from app.core.redis import mark_cancelled

    mark_cancelled(project.id)
    enqueue_job(reconcile, str(work.id), job_timeout=CLEANUP_JOB_TIMEOUT)
    return dict(
        status="cleanup_pending", id=project.id, mode=mode, cleanup_id=str(work.id)
    )


def _namespace(api, selected):
    cluster = api.get("Namespace", None, "kube-system")
    origin.require(
        cluster and cluster["metadata"]["uid"] == selected.cluster_uid,
        "Cleanup cluster changed",
    )
    namespace = api.get("Namespace", None, selected.namespace)
    if namespace is not None:
        origin.require(
            namespace["metadata"]["uid"] == selected.namespace_uid,
            "Cleanup namespace replaced",
        )
    cluster = api.get("Namespace", None, "kube-system")
    origin.require(
        cluster and cluster["metadata"]["uid"] == selected.cluster_uid,
        "Cleanup absence cluster changed",
    )
    return namespace


def _marker(work, pins, identity):
    selected = work.authority
    return dict(
        version=work.version,
        cleanupId=str(work.id),
        sourceKind=selected.source_kind,
        sourceId=str(selected.source_id),
        sourceDigest=selected.source_digest,
        projectId=str(selected.project_id),
        clusterUid=selected.cluster_uid,
        namespace=selected.namespace,
        namespaceUid=selected.namespace_uid,
        rootUid=selected.root_uid,
        qualification=pins,
        operator=identity,
    )


def _marker_diff(stored, computed):
    """Name the marker fields that disagree, including nested operator keys.

    A marker that never stabilises blocks every teardown, and "operator recovery
    changed marker" says nothing about which field moved.
    """
    if not isinstance(stored, dict):
        return ["<no stored marker>"]
    keys = set(stored) | set(computed)
    out = []
    for key in sorted(keys):
        old, new = stored.get(key), computed.get(key)
        if old == new:
            continue
        if isinstance(old, dict) and isinstance(new, dict):
            nested = sorted(
                f"{key}.{inner}"
                for inner in set(old) | set(new)
                if old.get(inner) != new.get(inner)
            )
            out.extend(nested or [key])
        else:
            out.append(key)
    return out


def _adopt_recovered_origin_root(db, work, root_receipt):
    """Refresh sealed cleanup authority after a late cancelled root receipt."""
    project = db.get(Project, str(work.authority.project_id))
    # Do not pass the stale null-root authority as ``expected``: resolve already
    # reflects the sealed receipt, which is the gap this recovery closes.
    resolved = authority.lock(db, project)
    origin.require(
        resolved is not None, "Origin cleanup authority unavailable after root recovery"
    )
    if TYPE_CHECKING:
        assert resolved is not None
    selected, liabilities = resolved
    origin.require(
        selected.source_kind == "origin"
        and str(selected.source_id) == str(work.authority.source_id)
        and selected.namespace_uid == work.authority.namespace_uid
        and selected.cluster_uid == work.authority.cluster_uid
        and work.authority.root_uid is None
        and selected.root_uid == root_receipt.root_uid,
        "Recovered origin root authority changed",
    )
    current = load(db.query(State).filter_by(id=str(work.id)).populate_existing().one())
    origin.require(
        current.phase == work.phase
        and current.marker is None
        and current.authority.root_uid is None
        and str(current.authority.source_id) == str(work.authority.source_id)
        and current.authority.namespace_uid == work.authority.namespace_uid,
        "Namespace cleanup changed during origin root recovery",
    )
    evidence = dict(
        previous=current.authority.model_dump(mode="json"),
        authority=selected.model_dump(mode="json"),
        root_uid=root_receipt.root_uid,
        generation=root_receipt.generation,
    )
    _evidence(db, current, "origin_root_recovered:" + digest(evidence)[:32], evidence)
    work = _save(
        db,
        current,
        authority=selected,
        liabilities=liabilities,
        liability_digest=digest(liabilities.model_dump(mode="json")),
        last_error=None,
    )
    db.commit()
    return work


def _recover_cancelled_origin_root(db, api, work):
    """Seal a late cancelled root POST and adopt it before producer fencing.

    Delete can cancel origin after the TroshkaProject create lands but before the
    root receipt is bound. Cleanup then freezes ``root_uid=None`` and fencing
    refuses to proceed while the CR remains. ``reconcile_cancelled`` already
    retains that exact late result; cleanup must invoke it and refresh authority
    before the strict lock/marker path. This does not invent UIDs or skip proof.
    """
    selected = work.authority
    if (
        selected.source_kind != "origin"
        or selected.root_uid is not None
        or work.marker is not None
        or work.phase != "fencing"
    ):
        return work
    intent = origin.active(db, str(selected.project_id))
    if intent is None or str(intent.id) != str(selected.source_id):
        return work
    from app.models.native_deployment_origin import NativeDeploymentOriginActive

    pointer = db.get(NativeDeploymentOriginActive, str(selected.project_id))
    if pointer is None or not pointer.cancelled:
        return work
    _, root_receipt = origin.receipts(db, str(intent.id))
    if root_receipt is None:
        # Unlock before remote readback / worker-idle checks.
        db.commit()
        origin.reconcile_cancelled(db, api, intent)
        _, root_receipt = origin.receipts(db, str(intent.id))
    if root_receipt is None:
        return work
    return _adopt_recovered_origin_root(db, work, root_receipt)


def _publish_marker(db, api, work, namespace, operator_namespace):
    if work.authority.root_uid is None:
        origin.require(
            not api.rows("TroshkaProject", work.authority.namespace),
            "Original root UID unresolved; producer boundary unavailable",
        )
    pins, identity = api.operator_profile(
        operator_namespace, work.authority.cluster_uid
    )
    marker = _marker(work, pins, identity)
    previous = work.marker
    history = None
    if previous is not None and previous != marker:
        history = _replacement_boundary(api, work)
    _, current = _locked(db, work.id, work)
    if history is not None:
        origin.require(
            db.query(Evidence).filter_by(cleanup_id=str(work.id)).count() < 256,
            "Cleanup operator requalification history limit",
        )
        _evidence(
            db,
            current,
            "operator_successor:" + digest(marker)[:32],
            dict(previous=previous, marker=marker, executions=history),
        )
    _evidence(db, current, "fence:" + digest(marker)[:32], marker)
    work = _save(db, current, marker=marker)
    db.commit()
    api = api.new_observation()
    namespace = _namespace(api, work.authority)
    origin.require(
        namespace is not None and not namespace["metadata"].get("deletionTimestamp"),
        "Namespace unavailable before cleanup fence publication",
    )
    if TYPE_CHECKING:
        assert namespace is not None
    pins, identity = api.operator_profile(
        operator_namespace, work.authority.cluster_uid
    )
    origin.require(_marker(work, pins, identity) == marker, "Cleanup operator changed")
    annotations = dict(namespace["metadata"].get("annotations", {}))
    existing = annotations.get(ANNOTATION)
    origin.require(
        existing is None
        or json.loads(existing) == marker
        or _marker_predecessor(db, work, json.loads(existing)),
        "Namespace has another cleanup marker",
    )
    annotations.pop(ACK, None)
    annotations[ANNOTATION] = json.dumps(marker, sort_keys=True, separators=(",", ":"))
    api.patch_namespace(
        work.authority.namespace,
        work.authority.namespace_uid,
        namespace["metadata"]["resourceVersion"],
        annotations,
    )
    return work


def _marker_predecessor(db, work, marker):
    current = work.marker
    for _ in range(256):
        row = (
            db.query(Evidence)
            .filter_by(
                cleanup_id=str(work.id),
                phase="operator_successor:" + digest(current)[:32],
            )
            .one_or_none()
        )
        if (
            row is None
            or row.digest != digest(row.payload)
            or row.payload["marker"] != current
        ):
            return False
        current = row.payload["previous"]
        if current == marker:
            return True
    return False


def _replacement_boundary(api, work):
    """A new qualified singleton cannot stand in for interrupted old work."""
    origin.require(
        not any(
            v.startswith("interrupted_operator_execution:")
            for v in work.liabilities.unresolved
        ),
        "Original operator execution remains unresolved",
    )
    rows = [
        row for kind in OWN_KINDS for row in api.rows(kind, work.authority.namespace)
    ]
    original = work.authority.root_uid
    origin.require(
        original is None
        or any(row["metadata"]["uid"] == original for row in rows)
        or any(
            target.kind == "TroshkaProject" and target.uid == original
            for target in work.cr_targets
        ),
        "Original operator root history unavailable before replacement",
    )
    history = [_diagnostic(row) for row in rows]
    origin.require(
        all(
            execution.get("state") == "complete"
            for row in history
            for execution in row["executions"].values()
        ),
        "Original operator execution remains unresolved",
    )
    return history


def _acknowledged(api, work, namespace):
    annotations = namespace["metadata"].get("annotations", {})
    origin.require(
        json.loads(annotations.get(ANNOTATION, "null")) == work.marker,
        "Namespace marker changed",
    )
    ack = json.loads(annotations.get(ACK, "null"))
    if ack is None:
        return False
    identity = ack.get("operator", {})
    origin.require(
        ack.get("markerDigest") == digest(work.marker)
        and ack.get("namespaceUid") == work.authority.namespace_uid
        and identity.get("incarnation")
        and {k: v for k, v in identity.items() if k != "incarnation"}
        == work.marker["operator"],
        "Namespace producer acknowledgement changed",
    )
    api.qualify_operator(work.marker["qualification"], identity)
    return True


def _targets(api, work, kinds):
    return [
        VMTarget(
            kind=kind,
            name=row["metadata"]["name"],
            uid=row["metadata"]["uid"],
            resource_version=row["metadata"]["resourceVersion"],
        )
        for kind in kinds
        for row in api.rows(kind, work.authority.namespace)
    ]


def _delete_targets(api, work, targets, *, orphan=False):
    for target in targets:
        current = api.get(target.kind, work.authority.namespace, target.name)
        if current is None:
            continue
        meta = current["metadata"]
        origin.require(meta["uid"] == target.uid, "Original cleanup target replaced")
        if not meta.get("deletionTimestamp"):
            # Retry only the original persisted UID/RV. Conflicts require a fresh
            # request evidence record rather than widening a previous DELETE.
            api.delete(
                target.kind,
                work.authority.namespace,
                target.name,
                target.uid,
                target.resource_version,
                orphan=orphan,
            )


def _inventory_evidence(db, work):
    return [
        row
        for row in db.query(Evidence).filter_by(cleanup_id=str(work.id)).all()
        if row.phase.startswith("inventory:")
    ]


def _retain_inventory(db, api, work):
    # Dedicated namespace authority does not require LIST on unrelated children.
    # These exact storage and participating-controller lists remain mandatory.
    # Skip once evidence exists: re-running after live-map soft-seal (empty
    # bindings) would re-add unresolved_pvc debts and block require_coverage.
    if _inventory_evidence(db, work):
        # Inventory evidence is immutable, but support obligations are derived
        # from the ops ledger and do change without a new inventory (an exec
        # closes, a target disappears). Refresh them every tick, or a settled
        # exec debt would block teardown forever on stale evidence.
        liabilities = _support_liabilities(db, work)
        if liabilities != work.liabilities:
            _, current = _locked(db, work.id, work)
            work = _save(
                db,
                current,
                liabilities=liabilities,
                liability_digest=digest(liabilities.model_dump(mode="json")),
            )
            db.commit()
        return work
    rows = _required_inventory(api, work.authority.namespace)
    _, current = _locked(db, work.id, work)
    diagnostics = [_diagnostic(r) for r in rows]
    _evidence(db, current, "inventory:" + digest(diagnostics)[:32], diagnostics)
    # Retained custody is not a live inventory check. Even a complete retained
    # map must account for newly observed claims and interrupted producers.
    liabilities = _support_liabilities(db, current)
    known_pvcs = {b.pvc_uid for b in liabilities.bindings}
    known_snapshots = {s.snapshot_uid for s in liabilities.snapshots}
    debt = set(liabilities.unresolved)
    for row in rows:
        kind, uid = row["kind"], row["metadata"]["uid"]
        if kind == "PersistentVolumeClaim" and uid not in known_pvcs:
            debt.add("unresolved_pvc:" + uid)
        if kind == "VolumeSnapshot" and uid not in known_snapshots:
            debt.add("unresolved_snapshot:" + uid)
        for execution_id, execution in (
            row.get("status", {}).get("originExecutions", {}).items()
        ):
            if execution.get("state") != "complete":
                debt.add("interrupted_operator_execution:" + execution_id)
    liabilities = liabilities.model_copy(update={"unresolved": sorted(debt)})
    work = _save(
        db,
        current,
        liabilities=liabilities,
        liability_digest=digest(liabilities.model_dump(mode="json")),
    )
    db.commit()
    return work


def _required_inventory(api, namespace):
    rows, seen = [], set()
    for kind in ("PersistentVolumeClaim", "VolumeSnapshot", *OWN_KINDS):
        values = api.rows(kind, namespace)
        origin.require(
            isinstance(values, list) and len(values) <= 1000,
            "Namespace required inventory incomplete",
        )
        for row in values:
            meta = row.get("metadata", {})
            key = kind, meta.get("uid")
            origin.require(
                row.get("kind") == kind
                and meta.get("name")
                and meta.get("uid")
                and meta.get("namespace") == namespace
                and key not in seen,
                "Namespace required inventory identity incomplete",
            )
            seen.add(key)
            rows.append(row)
    return rows


def _support_liabilities(db, work):
    if work.authority.source_kind != "origin":
        return work.liabilities
    from app.services.native_origin_ops_state import cleanup_obligations

    debt, boundaries = cleanup_obligations(db, str(work.authority.source_id))
    unresolved = [
        v
        for v in work.liabilities.unresolved
        if not v.startswith("support_outcome_unresolved:")
    ]
    result = work.liabilities.model_copy(
        update={
            "unresolved": sorted(set(unresolved + debt)),
            "support_boundaries": boundaries,
        }
    )
    payload = result.model_dump(mode="json")
    _evidence(db, work, "support_scope:" + digest(payload)[:32], payload)
    return result


def _diagnostic(row):
    executions = row.get("status", {}).get("originExecutions", {})
    return dict(
        kind=row["kind"],
        name=row["metadata"]["name"],
        uid=row["metadata"]["uid"],
        finalizers=row["metadata"].get("finalizers", []),
        volume_name=row.get("spec", {}).get("volumeName"),
        executions={
            key: {
                field: value.get(field)
                for field in ("executionId", "state", "outcome", "operator", "node")
            }
            for key, value in executions.items()
        },
    )


def _drain_observation(api, work):
    """Start one bounded drain phase only after independently rechecking its fence."""
    api = api.new_observation()
    namespace = _namespace(api, work.authority)
    origin.require(
        namespace is not None and _acknowledged(api, work, namespace),
        "Namespace fence acknowledgement unavailable",
    )
    return api


def _remove_vms(db, api, work):
    api = _drain_observation(api, work)
    targets = _targets(api, work, ("VirtualMachine",))
    previous = {t.name: t.uid for t in work.vm_targets}
    origin.require(
        work.phase == "fencing" or all(previous.get(t.name) == t.uid for t in targets),
        "Cleanup VM replaced or recreated",
    )
    _, current = _locked(db, work.id, work)
    _evidence(
        db,
        current,
        "vm_request:" + digest([t.model_dump() for t in targets])[:32],
        [t.model_dump() for t in targets],
    )
    retained = {t.name: t for t in work.vm_targets}
    retained.update({t.name: t for t in targets})
    work = _save(
        db,
        current,
        phase="vm_delete_requested",
        vm_targets=list(retained.values()),
        last_error="Waiting for normal VM deletion and VM/VMI absence",
    )
    db.commit()
    api = _drain_observation(api, work)
    _delete_targets(api, work, targets)
    empty = not api.rows("VirtualMachine", work.authority.namespace)
    empty &= not api.rows("VirtualMachineInstance", work.authority.namespace)
    return work, empty


def _require_vm_absence(api, work):
    origin.require(
        not api.rows("VirtualMachine", work.authority.namespace)
        and not api.rows("VirtualMachineInstance", work.authority.namespace),
        "Project VM/VMI remains",
    )


def _remove_own_crs(db, api, work):
    """Finish only our finalizers before namespace GC removes their RBAC."""
    api = _drain_observation(api, work)
    _require_vm_absence(api, work)
    targets = _targets(api, work, OWN_KINDS)
    previous = {(t.kind, t.name): t.uid for t in work.cr_targets}
    origin.require(
        not previous or all(previous.get((t.kind, t.name)) == t.uid for t in targets),
        "Cleanup CR replaced",
    )
    # A terminating object discovered for the first time is not our retained
    # DELETE target, even if an older inventory happened to see its finalizer.
    for target in targets:
        row = api.get(target.kind, work.authority.namespace, target.name)
        origin.require(
            row is not None and row["metadata"]["uid"] == target.uid,
            "Cleanup CR observation changed",
        )
        if TYPE_CHECKING:
            assert row is not None
        origin.require(
            not row["metadata"].get("deletionTimestamp")
            or previous.get((target.kind, target.name)) == target.uid,
            "Terminating cleanup CR has no persisted target",
        )
    _, current = _locked(db, work.id, work)
    payload = [t.model_dump() for t in targets]
    _evidence(db, current, "cr_request:" + digest(payload)[:32], payload)
    retained = {(t.kind, t.name): t for t in work.cr_targets}
    retained.update({(t.kind, t.name): t for t in targets})
    work = _save(
        db,
        current,
        cr_targets=list(retained.values()),
        last_error="Waiting for Troshka CR external duties and finalizers",
    )
    db.commit()
    api = _drain_observation(api, work)
    _require_vm_absence(api, work)
    _delete_targets(api, work, targets, orphan=True)
    return work, _own_cr_completion(db, api, work) is not None


def _normal_deletion_timestamp(value):
    try:
        return (
            isinstance(value, str)
            and datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset()
            is not None
        )
    except ValueError:
        return False


def _cr_registration(db, work, target):
    """Use existing immutable pre-delete diagnostics, including pending requests."""
    inventory, request = None, None
    for row in (
        db.query(Evidence).filter_by(cleanup_id=str(work.id)).order_by(Evidence.phase)
    ):
        if not row.phase.startswith(("inventory:", "cr_request:")):
            continue
        origin.require(
            row.digest == digest(row.payload),
            "Cleanup CR registration evidence changed",
        )
        matches = [
            v
            for v in row.payload
            if all(v.get(k) == target[k] for k in ("kind", "name", "uid"))
        ]
        if row.phase.startswith("inventory:") and any(
            "troshka.redhat.com/finalizer" in v.get("finalizers", []) for v in matches
        ):
            inventory = row
        if row.phase.startswith("cr_request:") and matches:
            request = row
    origin.require(
        inventory is not None and request is not None,
        "Cleanup CR finalizer registration proof unavailable",
    )
    if TYPE_CHECKING:
        assert inventory is not None and request is not None
    return dict(
        registration_phase=inventory.phase,
        registration_digest=inventory.digest,
        request_phase=request.phase,
        request_digest=request.digest,
    )


def _own_cr_completion(db, api, work):
    """Only a proven finalizer transition may leave Kubernetes orphan GC pending."""
    targets = {(t.kind, t.name): t.uid for t in work.cr_targets}
    observations = []
    for kind in OWN_KINDS:
        for row in api.rows(kind, work.authority.namespace):
            meta = row["metadata"]
            origin.require(
                row.get("kind") == kind
                and meta.get("namespace") == work.authority.namespace
                and targets.get((kind, meta.get("name"))) == meta.get("uid")
                and meta.get("uid"),
                "Cleanup CR replaced or not retained",
            )
            if meta.get("finalizers") != ["orphan"] or not _normal_deletion_timestamp(
                meta.get("deletionTimestamp")
            ):
                return None
            observed = dict(
                kind=kind,
                name=meta["name"],
                uid=meta["uid"],
                resource_version=meta["resourceVersion"],
                deletion_timestamp=meta["deletionTimestamp"],
                finalizers=meta["finalizers"],
            )
            observations.append({**observed, **_cr_registration(db, work, observed)})
    return observations


def _delete_namespace(db, api, work):
    from app.services.native_cleanup_storage import require_coverage

    # Final deletion independently re-observes every live prerequisite. Earlier
    # retention and VM/CR drain must not consume this phase's bounded budget.
    api = api.new_observation()
    namespace = _namespace(api, work.authority)
    origin.require(
        namespace is not None and _acknowledged(api, work, namespace),
        "Namespace fence acknowledgement unavailable",
    )
    if TYPE_CHECKING:
        assert namespace is not None
    origin.require(
        not api.rows("VirtualMachine", work.authority.namespace)
        and not api.rows("VirtualMachineInstance", work.authority.namespace),
        "Project VM/VMI remains",
    )
    completed = _own_cr_completion(db, api, work)
    origin.require(completed is not None, "Project own finalizer remains")
    rv = namespace["metadata"]["resourceVersion"]
    _, current = _locked(db, work.id, work)
    authority.local_writers_closed(db, current.authority)
    require_coverage(current)
    if completed:
        _evidence(
            db, current, "cr_external_complete:" + digest(completed)[:32], completed
        )
    payload = dict(
        namespace_uid=work.authority.namespace_uid,
        resource_version=rv,
        liability_digest=work.liability_digest,
        marker_digest=digest(work.marker),
        cr_completion_digest=digest(completed),
    )
    _evidence(db, current, "namespace_request:" + digest(payload)[:32], payload)
    work = _save(
        db,
        current,
        phase="namespace_delete_requested",
        namespace_resource_version=rv,
        namespace_delete_at=quota_operations.now(),
        last_error="Waiting for namespace termination",
    )
    db.commit()
    api = _drain_observation(api, work)
    _require_vm_absence(api, work)
    origin.require(
        _own_cr_completion(db, api, work) is not None, "Project own finalizer remains"
    )
    api.delete_namespace(work.authority.namespace, work.authority.namespace_uid, rv)
    # Cleanup scopes become visible here; start priority collection during NS GC.
    request_settlement_collection(work)
    return work


def _waiting(db, work, reason):
    """Record where one tick stopped, so a stuck teardown is observable.

    Every branch below is a legitimate "not yet"; without this the only signal an
    operator has is a phase that never changes.

    Commit before returning: an open transaction here keeps the cleanup row
    locked for the whole backoff window and serializes every other project's
    tick behind this one.
    """
    logger.info(
        "cleanup %s phase=%s waiting: %s",
        str(work.id)[:8],
        work.phase,
        reason,
    )
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - bookkeeping must not fail a good tick
        logger.warning("cleanup %s could not close its transaction", str(work.id)[:8])
        db.rollback()
    return work


def advance(db, api, cleanup_id, *, operator_namespace="troshka-operator"):
    work = load(db.get(State, cleanup_id))
    # Adopt a late sealed root before the strict predecessor lock; otherwise a
    # cleanup frozen at root_uid=None can never match resolve() after binding.
    if work.phase == "fencing" and work.authority.root_uid is None:
        work = _recover_cancelled_origin_root(db, api, work)
    _, work = _locked(db, cleanup_id)
    authority.local_writers_closed(db, work.authority)
    db.commit()
    if work.phase in {
        "namespace_absent",
        "orphan_reclaim",
        "settled",
        "finalized",
    }:
        return _waiting(db, work, "terminal phase")
    # Local authority validation can outlast a remote observation budget. Start
    # the bounded provider phase only after its database transaction has ended.
    api = api.new_observation()
    namespace = _namespace(api, work.authority)
    if namespace is None:
        origin.require(
            work.phase == "namespace_delete_requested",
            "Namespace disappeared without retained DELETE request",
        )
        _, current = _locked(db, work.id, work)
        _evidence(
            db,
            current,
            "namespace_absent",
            dict(
                namespace_uid=work.authority.namespace_uid,
                liability_digest=work.liability_digest,
                cleanup_id=str(work.id),
            ),
        )
        work = _save(
            db,
            current,
            phase="namespace_absent",
            last_error="Namespace absent; releasing project and reclaiming known orphans",
        )
        db.commit()
        return _waiting(db, work, "namespace absent; recorded absence")
    if namespace["metadata"].get("deletionTimestamp"):
        origin.require(
            work.phase == "namespace_delete_requested",
            "Unexpected namespace termination",
        )
        return _waiting(db, work, "namespace already terminating")
    if work.marker is None or ANNOTATION not in namespace["metadata"].get(
        "annotations", {}
    ):
        logger.info("cleanup %s waiting: publishing marker", str(work.id)[:8])
        return _publish_marker(db, api, work, namespace, operator_namespace)
    published = json.loads(namespace["metadata"]["annotations"][ANNOTATION])
    if published != work.marker and _marker_predecessor(db, work, published):
        logger.info(
            "cleanup %s waiting: republishing marker predecessor", str(work.id)[:8]
        )
        return _publish_marker(db, api, work, namespace, operator_namespace)
    pins, identity = api.operator_profile(
        operator_namespace, work.authority.cluster_uid
    )
    from app.services.native_operator_termination import recover

    work = recover(db, api, work, pins, identity)
    api = api.new_observation()
    namespace = _namespace(api, work.authority)
    origin.require(
        namespace is not None and not namespace["metadata"].get("deletionTimestamp"),
        "Namespace changed during operator recovery",
    )
    if TYPE_CHECKING:
        assert namespace is not None
    recomputed = _marker(work, pins, identity)
    if recomputed != work.marker:
        logger.info(
            "cleanup %s waiting: operator recovery changed marker (differs: %s)",
            str(work.id)[:8],
            ", ".join(_marker_diff(work.marker, recomputed)) or "unknown",
        )
        return _publish_marker(db, api, work, namespace, operator_namespace)
    if not _acknowledged(api, work, namespace):
        # Raw event handlers add no finalizer and have no durable retry. A new
        # non-authoritative nonce resends the same committed marker after failure.
        annotations = dict(namespace["metadata"].get("annotations", {}))
        annotations[ANNOTATION + "-retry"] = str(uuid4())
        api.patch_namespace(
            work.authority.namespace,
            work.authority.namespace_uid,
            namespace["metadata"]["resourceVersion"],
            annotations,
        )
        return _waiting(db, work, "awaiting operator ACK")
    work = _ensure_teardown_coverage(db, api, work)
    # Custody recovery changes the authority covered by the marker. Publish its
    # successor and obtain a new ACK on later ticks before any destructive phase.
    if _marker(work, pins, identity) != work.marker:
        return _waiting(db, work, "teardown coverage changed marker")
    work, empty = _remove_vms(db, api, work)
    if not empty:
        return _waiting(db, work, "VMs not yet absent")
    work, empty = _remove_own_crs(db, api, work)
    if not empty:
        return _waiting(db, work, "own CRs not yet absent")
    return _delete_namespace(db, api, work)


_SOFT_RECOVERY_TOKENS = (
    "storage coverage",
    "capture unavailable",
    "read failed",
    "unavailable",
    "timeout",
    "no such file",
    "authorized-pins",
)


def _soft_recovery_failure(error):
    """True when origin recover failed for collector/coverage availability."""
    message = str(error).lower()
    return any(token in message for token in _SOFT_RECOVERY_TOKENS)


def _seal_with_collection(db, api, work, seal, require_coverage):
    """Seal the teardown map, asking the collector for coverage if it is missing.

    This branch never runs the inline custody verify, and routine collection is
    disabled, so nothing would ever produce the storage observation ``seal()``
    needs - a domain-bound teardown could wait forever while holding no actual
    debt. Request one cleanup-priority scan and let the next tick seal; a real
    debt still fails after that.
    """

    try:
        return seal(db, api, work)
    except AccountingUnavailable:
        if request_settlement_collection(work):
            logger.info(
                "cleanup %s requested a storage collection to seal coverage",
                str(work.id)[:8],
            )
        raise


def _ensure_teardown_coverage(db, api, work):
    """Retain or seal storage coverage before VM/CR/NS drain.

    Origin recover needs collection pins (mounted on collection-worker, not the
    lifecycle worker). Missing pins and other soft coverage failures seal a
    live-namespace teardown map instead. Once sealed, later phases must not
    re-enter recover — that reintroduced the pins FileNotFoundError hang.

    Always snapshot inventory first. Origin soft-seal (domain_id null) used to
    skip this, so orphan CR completion could not prove
    ``troshka.redhat.com/finalizer`` registration and hung forever.
    """
    from app.services.native_cleanup_storage import recover, require_coverage
    from app.services.native_teardown_map import hard_debts, map_sealed, seal

    work = _retain_inventory(db, api, work)

    if work.authority.domain_id is not None or work.authority.source_kind != "origin":
        work = _seal_with_collection(db, api, work, seal, require_coverage)
        require_coverage(work)
        return work

    if map_sealed(work) and not hard_debts(work.liabilities):
        require_coverage(work)
        return work

    if work.phase == "fencing" and not map_sealed(work):
        soft_error = None
        try:
            work = recover(db, api, work)
            require_coverage(work)
            return work
        except AccountingUnavailable as error:
            if not _soft_recovery_failure(error):
                raise
            soft_error = error
        except FileNotFoundError as error:
            soft_error = AccountingUnavailable(
                "storage coverage capture unavailable: missing collection pins "
                f"({error})"
            )
        except OSError as error:
            if getattr(error, "errno", None) != errno.ENOENT:
                raise
            soft_error = AccountingUnavailable(
                "storage coverage capture unavailable: missing collection pins "
                f"({error})"
            )
        work = seal(db, api, work)
        if not (map_sealed(work) and not hard_debts(work.liabilities)):
            raise soft_error
        require_coverage(work)
        return work

    if not map_sealed(work):
        work = seal(db, api, work)
    require_coverage(work)
    return work


def storage_scopes(db, domain_id=None, *, settled_only=False, cleanup_id=None):
    result = []
    for work in states(db, cleanup_id=cleanup_id):
        if cleanup_id is not None and str(work.id) != str(cleanup_id):
            continue
        if settled_only and work.phase not in {"settled", "finalized"}:
            continue
        selected = work.authority
        if (
            selected.root is None
            or selected.domain_id is None
            or work.namespace_delete_at is None
        ):
            continue
        if domain_id is not None and str(selected.domain_id) != str(domain_id):
            continue
        if work.phase not in {"orphan_reclaim", "settled", "finalized"}:
            project = db.get(Project, str(selected.project_id))
            if project is None:
                continue
            resolved = authority.resolve(db, project)
            # The authority identity is the predecessor: it must not change.
            origin.require(
                resolved is not None, "Cleanup storage scope predecessor changed"
            )
            if TYPE_CHECKING:
                assert resolved is not None
            origin.require(
                resolved[0] == selected, "Cleanup storage scope predecessor changed"
            )
            # The liabilities may legitimately differ: a tick reseals the map
            # from the live namespace (dropping stale claims, detached media),
            # while the receipt still describes the enrolment-time snapshot.
            # That is progress, not a predecessor change, and must be recorded
            # rather than turning one project's scope into a dispatcher outage.
            if resolved[1].model_dump(
                exclude={"unresolved"}
            ) != work.liabilities.model_dump(exclude={"unresolved"}):
                logger.info(
                    "cleanup %s storage map differs from receipt liabilities; "
                    "using the resealed live map",
                    str(work.id)[:8],
                )
        result.append(
            CleanupStorageScope(
                intent_id=work.id,
                operation_id="namespace-cleanup:" + str(work.id),
                domain_id=selected.domain_id,
                root=selected.root,
                phase=work.phase,
                inventory_digest=work.liability_digest,
                owned_images=work.liabilities.private_images,
                bindings=work.liabilities.bindings,
                teardown_at=work.namespace_delete_at,
                liabilities=work.liabilities,
                settlement_report_id=work.settlement_report_id,
                settled_at=work.settled_at,
            )
        )
    return result


def reconcile(cleanup_id):
    """One RQ execution per cleanup, including across poll intervals."""
    from rq import get_current_job

    from app.core.redis import get_redis_raw
    from app.services.native_collection_jobs import release_lease

    job = get_current_job()
    if job is None:
        return _reconcile(cleanup_id)
    timeout = int(job.timeout or CLEANUP_JOB_TIMEOUT)
    origin.require(timeout > 0, "Cleanup requires a bounded job timeout")
    redis = get_redis_raw()
    key = "native:namespace-cleanup:" + str(cleanup_id) + ":executing"
    if not redis.set(key, job.id, nx=True, ex=timeout + 60):
        # A lease left by a killed worker makes every later tick a silent no-op
        # that RQ still records as success. Say so instead of vanishing.
        holder, remaining = None, None
        try:
            holder, remaining = redis.get(key), redis.ttl(key)
        except Exception:  # noqa: BLE001 - diagnostics must never break a tick
            pass
        logger.info(
            "cleanup %s skipped: executing lease held by %s (ttl=%ss)",
            str(cleanup_id)[:8],
            holder,
            remaining,
        )
        return
    try:
        return _reconcile(cleanup_id)
    finally:
        release_lease(redis, key, job.id)


def _reconcile(cleanup_id):
    from app.core.database import SessionLocal
    from app.models.provider import Provider
    from app.services.providers.kubevirt import _get_k8s_clients

    with SessionLocal() as db:
        work = load(db.get(State, cleanup_id))
        logger.info(
            "cleanup %s reconcile entry phase=%s", str(cleanup_id)[:8], work.phase
        )
        if work.phase == "finalized":
            return
        client = None
        try:
            provider = db.get(Provider, str(work.authority.provider_id))
            operator_namespace = (
                cast(Provider, provider)
                .get_credentials()
                .get("namespace", "troshka-operator")
            )
            db.commit()
            _, _, client = _get_k8s_clients(provider)
            api = NamespaceClient(client)
            work = advance(
                db,
                api,
                cleanup_id,
                operator_namespace=operator_namespace,
            )
            if work.phase in {"namespace_absent", "orphan_reclaim", "settled"}:
                from app.services.native_project_retirement import settle

                settle(db, cleanup_id, api=api)
            _reset_backoff(cleanup_id)
        except Exception as error:
            db.rollback()
            reason = _failure_reason(error)
            if is_transient_contention(reason) or is_lock_timeout(error):
                _mark_transient(cleanup_id)
            try:
                _, work = _locked(db, cleanup_id)
            except Exception:
                # Still contested: retry-transient is the only safe action, and
                # a second timeout must not hide the original failure.
                raise error
            if work.phase == "finalized":
                # A collector may have recorded immutable retirement evidence
                # while this worker was waiting on provider I/O.
                return
            _save(db, work, last_error=reason)
            db.commit()
            if work.phase in {"namespace_absent", "orphan_reclaim"}:
                # Keep polling orphan reclaim; optional collector audit may still help.
                request_settlement_collection(work)
            raise
        finally:
            if client is not None:
                client.close()


_MAX_REASON_LENGTH = 200


def _failure_reason(error):
    """Operator-facing reason for a failed reconcile tick.

    Domain failures raise ``AccountingUnavailable`` or ``ValueError`` with
    curated, credential-free messages, so those are surfaced verbatim. Anything
    else is reported by exception class only: third-party errors (for example a
    Kubernetes ``ApiException``) can embed request URLs or kubeconfig paths, and
    this string is persisted and rendered in the admin UI.
    """

    if is_lock_timeout(error):
        return LOCK_TIMEOUT_REASON
    if isinstance(error, (AccountingUnavailable, ValueError)):
        text = str(error).strip()
        if text:
            return text[:_MAX_REASON_LENGTH]
    return f"{type(error).__name__}: cleanup did not complete; retry required"


def is_transient_contention(reason):
    """Whether a failure is a read-race rather than a broken scope."""
    text = str(reason or "")
    return any(token in text for token in TRANSIENT_CONTENTION_TOKENS)


def _transient_key(cleanup_id):
    return "native:namespace-cleanup:" + str(cleanup_id) + ":transient"


def _mark_transient(cleanup_id):
    """Retry soon without consuming backoff for a read race or lock timeout."""
    try:
        from app.core.redis import get_redis_raw

        get_redis_raw().set(
            _transient_key(cleanup_id),
            "1",
            ex=TRANSIENT_FLAG_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001 - never mask the original failure
        logger.warning("cleanup %s could not mark transient", str(cleanup_id)[:8])


def _reset_backoff(cleanup_id):
    """Clear backoff after a tick that completed.

    Backoff exists to slow down *failures*. A tick that returned is making
    progress one bounded step at a time (publish marker, obtain ACK, seal
    coverage, delete VMs), so poll at the base interval instead of waiting out an
    hour per step. Never raises: bookkeeping must not fail a good tick.
    """
    try:
        from app.core.redis import get_redis_raw

        get_redis_raw().delete(_retry_key(cleanup_id))
    except Exception:  # noqa: BLE001 - bookkeeping is not worth a failed tick
        logger.warning("cleanup %s could not reset retry state", str(cleanup_id)[:8])


def _retry_key(cleanup_id):
    return "native:namespace-cleanup:" + str(cleanup_id) + ":retry"


def _attempt_state(redis, cleanup_id, phase):
    """Next attempt number for this cleanup, resetting when the phase advances.

    A phase change means the previous attempt made progress, so its backoff does
    not carry over. Never mutates Redis; ``_record_attempt`` persists the value
    only once a dispatch is actually enqueued.
    """
    raw = redis.get(_retry_key(cleanup_id))
    if raw is None:
        return 1
    text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
    stored_phase, _, stored_attempt = text.partition("|")
    if stored_phase != phase:
        return 1
    try:
        return int(stored_attempt or 0) + 1
    except ValueError:
        return 1


def _record_attempt(redis, cleanup_id, phase, attempt):
    redis.set(
        _retry_key(cleanup_id),
        f"{phase}|{attempt}",
        ex=RETRY_STATE_TTL_SECONDS,
    )


def backoff_seconds(phase, attempt):
    """Exponential poll delay for one cleanup attempt, capped per phase family."""
    base = (
        SETTLEMENT_POLL_SECONDS if phase in _SETTLEMENT_PHASES else CLEANUP_POLL_SECONDS
    )
    ceiling = (
        SETTLEMENT_MAX_BACKOFF_SECONDS
        if phase in _SETTLEMENT_PHASES
        else CLEANUP_MAX_BACKOFF_SECONDS
    )
    return min(base * (2 ** max(0, int(attempt) - 1)), ceiling)


def _retries_exhausted(cleanup_id, phase, attempt):
    """Log once per cleanup when backoff stops scheduling further attempts."""
    if attempt != CLEANUP_MAX_ATTEMPTS + 1 or cleanup_id in _exhausted_logged:
        return False
    _exhausted_logged.add(cleanup_id)
    logger.error(
        "Native cleanup %s stopped retrying after %d attempts (phase %s); "
        "an operator must resolve the blocking prerequisite",
        str(cleanup_id)[:8],
        CLEANUP_MAX_ATTEMPTS,
        phase,
    )
    return True


def dispatch_pending(redis, pending):
    """Resume retained cleanup after restart, including scopes without a domain.

    ``pending`` is an iterable of ``(cleanup_id, phase)``. Settlement phases poll
    faster so a complete report is consumed soon after it lands. Each scope backs
    off exponentially and stops after ``CLEANUP_MAX_ATTEMPTS`` so a permanently
    broken cleanup cannot emit an unbounded failure stream.
    """
    from app.core.redis import enqueue_job
    from app.services.native_quiesce import cleanup_paused

    count = 0
    for cleanup_id, phase in pending:
        key = "native:namespace-cleanup:" + cleanup_id
        if redis.get(key + ":executing") is not None:
            continue
        # An operator pause is explicit and separate from the backoff marker.
        if cleanup_paused(redis, cleanup_id):
            continue
        transient = redis.get(_transient_key(cleanup_id)) is not None
        attempt = _attempt_state(redis, cleanup_id, phase)
        if not transient:
            if _retries_exhausted(cleanup_id, phase, attempt):
                continue
            if attempt > CLEANUP_MAX_ATTEMPTS:
                continue
        ttl = TRANSIENT_RETRY_SECONDS if transient else backoff_seconds(phase, attempt)
        if redis.set(key, "queued", nx=True, ex=ttl):
            if not transient:
                _record_attempt(redis, cleanup_id, phase, attempt)
            enqueue_job(reconcile, cleanup_id, job_timeout=CLEANUP_JOB_TIMEOUT)
            count += 1
    return count
