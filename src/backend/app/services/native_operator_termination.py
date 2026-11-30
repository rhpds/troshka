"""Retain qualified operator termination receipts before releasing cleanup debt."""

import importlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.services import native_deployment_origin as origin
from app.services.kubevirt_storage_enrollment import digest
from app.services.native_namespace_client import ANNOTATION

PREFIX = "interrupted_operator_execution:"


def _helper():
    from app.services.native_managed_power import helpers

    helpers()
    return importlib.import_module("helpers.native_operator_termination")


def _receipt_phase(proof):
    return "operator_execution_resolved:" + digest(proof)[:32]


def _known(db, work, proof):
    from app.services import native_project_namespace_cleanup as cleanup

    row = (
        db.query(cleanup.Evidence)
        .filter_by(cleanup_id=str(work.id), phase=_receipt_phase(proof))
        .one_or_none()
    )
    if row is None:
        return _same_retained_execution(db, work, proof)
    origin.require(
        row.digest == digest(row.payload) and row.payload["proof"] == proof,
        "Operator termination receipt changed",
    )
    return True


def _same_retained_execution(db, work, proof):
    from app.services import native_project_namespace_cleanup as cleanup

    rows = db.query(cleanup.Evidence).filter(
        cleanup.Evidence.cleanup_id == str(work.id),
        cleanup.Evidence.phase.like("operator_execution_resolved:%"),
    )
    fields = (
        "version",
        "cleanupId",
        "projectId",
        "clusterUid",
        "namespaceUid",
        "rootUid",
        "execution",
    )
    for row in rows:
        origin.require(
            row.digest == digest(row.payload), "Operator termination receipt changed"
        )
        previous = row.payload["proof"]
        if all(previous.get(key) == proof.get(key) for key in fields):
            return True
    return False


def _scope(work, root, key, current, proof):
    helper = _helper()
    expected = dict(
        cleanupId=str(work.id),
        projectId=str(work.authority.project_id),
        clusterUid=work.authority.cluster_uid,
        namespaceUid=work.authority.namespace_uid,
        rootUid=work.authority.root_uid,
    )
    origin.require(
        isinstance(proof, dict)
        and proof.get("version") == helper.VERSION
        and all(proof.get(k) == v for k, v in expected.items()),
        "Operator termination scope changed",
    )
    old = proof.get("execution", {})
    operator = old.get("operator", {})
    origin.require(
        root["metadata"]["uid"] == work.authority.root_uid
        and old.get("state") == "active"
        and old.get("executionId")
        and operator.get("incarnation") == key
        and all(operator.get(k) for k in ("namespace", "name", "uid", "containerId"))
        and current == helper.terminal(proof),
        "Operator termination execution changed",
    )
    observed = datetime.fromisoformat(proof["observedAt"].replace("Z", "+00:00"))
    origin.require(
        observed.tzinfo is not None
        and work.prepared_at <= observed <= datetime.now(UTC) + timedelta(minutes=5),
        "Operator termination observation time invalid",
    )


def _history(db, work, root, key, proof):
    from app.services import native_project_namespace_cleanup as cleanup

    for evidence in cleanup._inventory_evidence(db, work):
        origin.require(
            evidence.digest == digest(evidence.payload),
            "Cleanup inventory evidence changed",
        )
        for row in evidence.payload:
            previous = row.get("executions", {}).get(key)
            if row.get("uid") == root["metadata"]["uid"] and previous:
                origin.require(
                    all(
                        previous.get(k) == proof["execution"].get(k)
                        for k in ("executionId", "operator", "node")
                    ),
                    "Original operator execution changed",
                )


def _physical(api, proof):
    old = proof["execution"]["operator"]
    pod = api.get("Pod", old["namespace"], old["name"])
    if proof.get("method") == "container-terminated":
        ended = _helper()._terminated_container(pod, proof["execution"])
        origin.require(
            ended is not None and ended == proof.get("termination"),
            "Operator container termination changed",
        )
        return
    origin.require(
        proof.get("method") == "runtime-pod-absent"
        and (pod is None or pod["metadata"]["uid"] != old["uid"]),
        "Original operator pod remains",
    )
    observations = proof.get("nodes", [])
    origin.require(
        isinstance(observations, list) and 0 < len(observations) <= 1000,
        "Operator runtime node evidence unavailable",
    )
    expected = _helper().node_identities(api.nodes())
    _helper().require_original_node(proof["execution"], expected)
    identities = [
        {k: row.get(k) for k in ("name", "uid", "bootID")} for row in observations
    ]
    origin.require(
        identities == expected
        and all(
            isinstance(row.get("runtimeDigest"), str)
            and len(row["runtimeDigest"]) == 64
            and all(c in "0123456789abcdef" for c in row["runtimeDigest"])
            for row in observations
        ),
        "Operator runtime node evidence changed",
    )


def _validate(db, api, work, root, key, current, proof, pins, identity):
    _scope(work, root, key, current, proof)
    _history(db, work, root, key, proof)
    if _known(db, work, proof):
        return
    observer = proof.get("observer", {})
    origin.require(
        proof.get("markerDigest") == digest(work.marker)
        and proof.get("qualification") == pins
        and observer.get("incarnation")
        and {k: v for k, v in observer.items() if k != "incarnation"} == identity,
        "Operator termination observer changed",
    )
    origin.require(
        proof["execution"]["operator"]["containerId"] != identity["containerId"],
        "Original operator container remains",
    )
    api.qualify_operator(pins, observer)
    _physical(api, proof)


def _notify(api, work, *, rejected=None, retained=None):
    from app.services import native_project_namespace_cleanup as cleanup

    namespace = cleanup._namespace(api, work.authority)
    origin.require(
        namespace is not None and not namespace["metadata"].get("deletionTimestamp"),
        "Cleanup namespace unavailable during operator recovery",
    )
    assert namespace is not None
    annotations = dict(namespace["metadata"].get("annotations", {}))
    origin.require(
        json.loads(annotations.get(ANNOTATION, "null")) == work.marker,
        "Cleanup fence changed",
    )
    if retained is not None:
        encoded = json.dumps(retained, sort_keys=True, separators=(",", ":"))
        if annotations.get(ANNOTATION + "-termination-retained") == encoded:
            return
        annotations[ANNOTATION + "-termination-retained"] = encoded
    else:
        if rejected is not None:
            annotations[ANNOTATION + "-termination-retry"] = digest(rejected)
        annotations[ANNOTATION + "-retry"] = str(uuid4())
    api.patch_namespace(
        work.authority.namespace,
        work.authority.namespace_uid,
        namespace["metadata"]["resourceVersion"],
        annotations,
    )


def _executions(api, work):
    for root in api.rows("TroshkaProject", work.authority.namespace):
        status = root.get("status", {})
        for key, current in status.get("originExecutions", {}).items():
            yield root, key, current, status.get("originExecutionTerminations", {}).get(
                key
            )


def _validate_or_refresh(db, api, work, root, key, current, proof, pins, identity):
    try:
        _validate(db, api, work, root, key, current, proof, pins, identity)
    except (origin.AccountingUnavailable, _helper().power.ManagedPowerError) as error:
        if isinstance(proof, dict) and not _known(db, work, proof):
            _notify(api.new_observation(), work, rejected=proof)
        raise origin.AccountingUnavailable(str(error)) from error


def recover(db, api, work, pins, identity):
    if work.phase != "fencing":
        return work
    candidates, active, receipts = [], False, {}
    for root, key, current, proof in _executions(api, work):
        active |= current.get("state") != "complete"
        if current.get("outcome") != _helper().OUTCOME:
            continue
        _validate_or_refresh(db, api, work, root, key, current, proof, pins, identity)
        receipts[key] = digest(proof)
        if not _known(db, work, proof) or PREFIX + key in work.liabilities.unresolved:
            candidates.append((root, key, current, proof))
    if candidates:
        work = _retain(db, api, work, candidates, pins, identity)
    if receipts:
        _notify(api.new_observation(), work, retained=receipts)
    if active or any(v.startswith(PREFIX) for v in work.liabilities.unresolved):
        _notify(api.new_observation(), work)
    return work


def _retain(db, api, work, candidates, pins, identity):
    from app.services import native_project_namespace_cleanup as cleanup

    _, work = cleanup._locked(db, work.id, work)
    cleanup.authority.local_writers_closed(db, work.authority)
    api = api.new_observation()
    namespace = cleanup._namespace(api, work.authority)
    origin.require(
        namespace is not None
        and not namespace["metadata"].get("deletionTimestamp")
        and json.loads(
            namespace["metadata"].get("annotations", {}).get(ANNOTATION, "null")
        )
        == work.marker,
        "Cleanup fence changed during operator recovery",
    )
    for previous, key, execution, proof in candidates:
        root = api.get(
            "TroshkaProject", work.authority.namespace, previous["metadata"]["name"]
        )
        origin.require(
            root is not None
            and root["metadata"]["uid"] == previous["metadata"]["uid"]
            and root.get("status", {}).get("originExecutions", {}).get(key) == execution
            and root.get("status", {}).get("originExecutionTerminations", {}).get(key)
            == proof,
            "Operator termination changed during retention",
        )
        _validate(db, api, work, root, key, execution, proof, pins, identity)
        if not _known(db, work, proof):
            cleanup._evidence(db, work, _receipt_phase(proof), dict(proof=proof))
    resolved = {PREFIX + key for _, key, _, _ in candidates}
    liabilities = work.liabilities.model_copy(
        update={
            "unresolved": [v for v in work.liabilities.unresolved if v not in resolved]
        }
    )
    work = cleanup._save(
        db,
        work,
        liabilities=liabilities,
        liability_digest=digest(liabilities.model_dump(mode="json")),
        last_error=None,
    )
    db.commit()
    return work
