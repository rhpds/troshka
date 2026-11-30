"""Physical termination receipts for interrupted, namespace-fenced producers."""

from copy import deepcopy
from datetime import datetime, timezone
import json

from helpers import managed_power as power

VERSION = "operator-execution-termination-v2"
OUTCOME = "verified_terminated"


def terminal(proof):
    return {**proof["execution"], "state": "complete", "outcome": OUTCOME,
            "terminationEvidenceDigest": power.digest(proof)}


def node_identities(nodes):
    power.require(isinstance(nodes, list) and 0 < len(nodes) <= 1000, "operator_runtime_nodes_unavailable")
    result = []
    for node in nodes:
        meta, status = node["metadata"], node["status"]
        power.require(not meta.get("deletionTimestamp") and any(
            c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions", [])),
            "operator_runtime_node_not_ready")
        value = dict(name=meta["name"], uid=meta["uid"], bootID=status["nodeInfo"]["bootID"])
        power.require(all(isinstance(v, str) and v for v in value.values()), "operator_runtime_node_identity_invalid")
        result.append(value)
    power.require(len({v["uid"] for v in result}) == len(result), "operator_runtime_node_identity_invalid")
    return sorted(result, key=lambda v: v["name"])


def _qualification(api, marker, identity):
    from helpers.native_origin_operator import qualify

    name = marker["qualification"]["deploymentName"]
    deployment = api.get("Deployment", identity["namespace"], name)
    pod = api.get("Pod", identity["namespace"], identity["name"])
    containers = pod.get("status", {}).get("containerStatuses", [])
    power.require(len(containers) == 1, "operator_runtime_observer_invalid")
    pins = dict(version="single-operator-recreate-v1", clusterUid=marker["clusterUid"],
                deploymentName=name, deploymentUid=deployment["metadata"]["uid"], imageId=containers[0]["imageID"])
    qualify(api, pins, identity)
    return pins


def _container_record(container, container_id):
    power.require(not (container.get("containerID") == container_id
                       and "running" in container.get("state", {})), "operator_execution_still_present")
    for state in (container.get("state", {}), container.get("lastState", {})):
        ended = state.get("terminated", {})
        if ended.get("containerID") == container_id and ended.get("finishedAt"):
            power.require(ended.get("reason") != "ContainerStatusUnknown", "operator_termination_status_unknown")
            finished = datetime.fromisoformat(ended["finishedAt"].replace("Z", "+00:00"))
            power.require(finished.tzinfo is not None and finished <= datetime.now(timezone.utc),
                          "operator_termination_time_invalid")
            return ended
    return None


def _terminated_container(pod, old):
    if pod is None or pod["metadata"]["uid"] != old["operator"]["uid"]:
        return None
    for container in pod.get("status", {}).get("containerStatuses", []):
        if container.get("name") == "operator":
            ended = _container_record(container, old["operator"]["containerId"])
            if ended:
                return dict(podUid=pod["metadata"]["uid"], **ended)
    power.require(False, "operator_execution_still_present")


def require_original_node(old, nodes):
    anchor = old.get("node")
    power.require(isinstance(anchor, dict) and all(isinstance(anchor.get(k), str) and anchor[k]
                  for k in ("name", "uid", "bootID")), "operator_original_node_identity_unavailable")
    power.require(any(all(node.get(k) == anchor[k] for k in ("name", "uid", "bootID")) for node in nodes),
                  "operator_original_node_unavailable")


def _runtime_absence(api, old, reader):
    nodes = api.nodes()
    before = node_identities(nodes)
    require_original_node(old, before)
    observations = []
    for node in nodes:
        value = reader(node)
        power.require(isinstance(value, dict) and value.get("kind") == "PodList", "operator_runtime_inventory_invalid")
        items = value.get("items")
        power.require(isinstance(items, list) and 0 < len(items) <= 10000
                      and not value.get("metadata", {}).get("continue"), "operator_runtime_inventory_incomplete")
        uids = [p.get("metadata", {}).get("uid") for p in items]
        power.require(all(isinstance(v, str) and v for v in uids) and len(set(uids)) == len(uids),
                      "operator_runtime_inventory_invalid")
        power.require(old["operator"]["uid"] not in uids, "operator_execution_still_running")
        identity = next(v for v in before if v["uid"] == node["metadata"]["uid"])
        observations.append({**identity, "runtimeDigest": power.digest(sorted(uids))})
    power.require(node_identities(api.nodes()) == before, "operator_runtime_nodes_changed")
    return sorted(observations, key=lambda v: v["name"])


def _observe(api, marker, root, old, identity, pins, reader):
    operator = old["operator"]
    power.require(old.get("state") == "active" and old.get("executionId")
                  and all(operator.get(k) for k in ("namespace", "name", "uid", "containerId", "incarnation")),
                  "operator_execution_identity_invalid")
    power.require(operator["containerId"] != identity["containerId"]
                  and operator["incarnation"] != identity["incarnation"], "operator_execution_still_present")
    pod = api.find("Pod", operator["namespace"], operator["name"])
    ended = _terminated_container(pod, old)
    proof = dict(version=VERSION, cleanupId=marker["cleanupId"], projectId=marker["projectId"],
                 clusterUid=marker["clusterUid"], namespaceUid=marker["namespaceUid"], rootUid=root["metadata"]["uid"],
                 markerDigest=power.digest(marker), execution=old, observer=identity, qualification=pins,
                 observedAt=datetime.now(timezone.utc).isoformat())
    if ended:
        return {**proof, "method": "container-terminated", "termination": ended}
    owned_reader = None
    try:
        if reader is None:
            from helpers.native_node_runtime import RuntimeReader
            owned_reader = RuntimeReader(api)
            reader = owned_reader
        return {**proof, "method": "runtime-pod-absent", "nodes": _runtime_absence(api, old, reader)}
    finally:
        if owned_reader is not None:
            owned_reader.close()


def _publish(api, namespace, marker, root, incarnation, old, proof):
    from helpers.native_namespace_cleanup import namespace_cleanup
    from helpers.native_origin_operator import qualify

    power.require(namespace_cleanup(api, namespace) == marker, "operator_termination_fence_changed")
    qualify(api, proof["qualification"], proof["observer"])
    current = api.get("TroshkaProject", namespace, root["metadata"]["name"])
    power.require(current["metadata"]["uid"] == root["metadata"]["uid"]
                  and current.get("status", {}).get("originExecutions", {}).get(incarnation) == old,
                  "operator_termination_execution_changed")
    status = deepcopy(current.get("status", {}))
    status.setdefault("originExecutionTerminations", {})[incarnation] = proof
    status["originExecutions"][incarnation] = terminal(proof)
    api.patch(current, [{"op": "add", "path": "/status", "value": status}], status=True)


def _pending(root, identity, rejected, retained):
    status = root.get("status", {})
    for key, current in status.get("originExecutions", {}).items():
        if current.get("state") != "complete":
            yield key, current, current
        elif current.get("outcome") == OUTCOME:
            proof = status.get("originExecutionTerminations", {}).get(key)
            power.require(isinstance(proof, dict) and current == terminal(proof),
                          "operator_termination_receipt_changed")
            proof_digest = power.digest(proof)
            if proof.get("version") == VERSION and retained.get(key) == proof_digest:
                continue
            if proof.get("version") != VERSION or proof.get("observer") != identity or rejected == proof_digest:
                yield key, current, proof["execution"]


def recover(api, namespace, marker, identity, *, reader=None):
    from helpers.native_namespace_cleanup import ANNOTATION

    annotations = api.get("Namespace", None, namespace)["metadata"].get("annotations", {})
    retained = json.loads(annotations.get(ANNOTATION + "-termination-retained", "{}"))
    power.require(isinstance(retained, dict), "operator_termination_retention_invalid")
    rejected = annotations.get(ANNOTATION + "-termination-retry")
    roots = api.rows("TroshkaProject", namespace)
    pending = [(root, key, current, old) for root in roots
               for key, current, old in _pending(root, identity, rejected, retained)]
    if not pending:
        return
    power.require(len(pending) <= 32, "operator_termination_batch_limit")
    api.begin_inventory()
    pins = _qualification(api, marker, identity)
    for root, key, current, old in pending:
        power.require(root["metadata"]["uid"] == marker.get("rootUid")
                      and old.get("operator", {}).get("incarnation") == key,
                      "operator_termination_root_changed")
        proof = _observe(api, marker, root, old, identity, pins, reader)
        _publish(api, namespace, marker, root, key, current, proof)
