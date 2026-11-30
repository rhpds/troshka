"""Interrupted producers require physical termination evidence, never a timer."""

from copy import deepcopy
import asyncio

import pytest

from helpers import managed_power as power
from helpers import native_operator_termination as termination
from tests.test_native_namespace_cleanup import mark
from tests.test_native_origin_drain import OPERATOR, case


def setup_case():
    root, api = case()
    marker = mark(api)
    old = {"operator": {**OPERATOR, "name": "old-operator", "uid": "old-pod", "containerId": "old-container", "incarnation": "old-process"},
           "executionId": "old-execution", "state": "active", "node": {"name": "node", "uid": "node-uid", "bootID": "boot"}}
    api.values["TroshkaProject", "project"]["status"]["originExecutions"] = {"old-process": old}
    nodes = [{"metadata": {"name": "node", "uid": "node-uid"}, "status": {"nodeInfo": {"bootID": "boot"},
              "conditions": [{"type": "Ready", "status": "True"}], "addresses": [{"type": "InternalIP", "address": "10.0.0.1"}]}}]
    api.nodes = lambda: deepcopy(nodes)
    api.begin_inventory = lambda: None
    return api, marker, old, nodes


def runtime_absent(node):
    return {"kind": "PodList", "items": [{"metadata": {"uid": "some-live-pod"}}]}


def test_absent_old_pod_requires_every_ready_node_and_retains_exact_execution():
    api, marker, old, _ = setup_case()
    termination.recover(api, "ns", marker, OPERATOR, reader=runtime_absent)
    status = api.values["TroshkaProject", "project"]["status"]
    proof = status["originExecutionTerminations"]["old-process"]
    assert proof["execution"] == old
    assert proof["method"] == "runtime-pod-absent"
    assert proof["nodes"][0]["uid"] == "node-uid"
    assert status["originExecutions"]["old-process"] == termination.terminal(proof)
    assert proof["markerDigest"] == power.digest(marker)


@pytest.mark.parametrize("failure", ["live-runtime", "unreachable", "not-ready", "node-replaced", "malformed", "empty", "same-container"])
def test_uncertain_or_live_execution_is_never_completed(failure):
    api, marker, old, nodes = setup_case()
    if failure == "not-ready":
        nodes[0]["status"]["conditions"][0]["status"] = "Unknown"
    if failure == "same-container":
        old["operator"] = {**OPERATOR, "incarnation": "old-process"}
    def read(node):
        if failure == "live-runtime": return {"kind": "PodList", "items": [{"metadata": {"uid": "old-pod"}}]}
        if failure == "unreachable": raise TimeoutError("node unavailable")
        if failure == "node-replaced": nodes[0]["metadata"]["uid"] = "replacement"
        if failure == "malformed": return {"kind": "PodList"}
        if failure == "empty": return {"kind": "PodList", "items": []}
        return runtime_absent(node)
    with pytest.raises((power.ManagedPowerError, TimeoutError)):
        termination.recover(api, "ns", marker, OPERATOR, reader=read)
    assert api.values["TroshkaProject", "project"]["status"]["originExecutions"]["old-process"] == old
    assert not api.calls


def test_exact_old_container_termination_works_without_node_access():
    api, marker, old, _ = setup_case()
    api.values["Pod", "old-operator"] = {"kind": "Pod", "metadata": {"name": "old-operator", "namespace": "operators", "uid": "old-pod"},
        "status": {"containerStatuses": [{"name": "operator", "containerID": "new-container", "state": {"running": {}},
        "lastState": {"terminated": {"containerID": "old-container", "finishedAt": "2026-11-30T10:00:00Z", "exitCode": 137}}}]}}
    def deny(node): raise AssertionError("no runtime query needed")
    termination.recover(api, "ns", marker, OPERATOR, reader=deny)
    proof = api.values["TroshkaProject", "project"]["status"]["originExecutionTerminations"]["old-process"]
    assert proof["method"] == "container-terminated"
    assert proof["termination"]["containerID"] == "old-container"


def test_namespace_replacement_during_observation_cannot_publish_proof():
    api, marker, old, _ = setup_case()
    def read(node):
        api.values["Namespace", "ns"]["metadata"]["uid"] = "replacement"
        return runtime_absent(node)
    with pytest.raises(power.ManagedPowerError):
        termination.recover(api, "ns", marker, OPERATOR, reader=read)
    assert not api.calls


def test_replacement_observer_resolves_old_execution_before_successor_ack(monkeypatch):
    from helpers import native_namespace_cleanup as cleanup
    from helpers import native_origin_drain as drain
    import json

    api, marker, _, _ = setup_case()
    marker["qualification"]["imageId"] = "previous-image"
    api.values["Namespace", "ns"]["metadata"]["annotations"][cleanup.ANNOTATION] = json.dumps(marker)
    monkeypatch.setattr(drain, "operator_identity", lambda _: deepcopy(OPERATOR))
    monkeypatch.setattr(power, "_locks", {})
    monkeypatch.setattr(drain, "_unfinished_children", {})
    real = termination.recover
    monkeypatch.setattr(termination, "recover", lambda a,n,m,i: real(a,n,m,i,reader=runtime_absent))
    with pytest.raises(power.ManagedPowerError):
        asyncio.run(cleanup.acknowledge(api, "ns"))
    assert api.values["TroshkaProject", "project"]["status"]["originExecutions"]["old-process"]["state"] == "complete"


def test_successor_refreshes_unadopted_receipt_and_replay_is_read_only():
    api, marker, old, _ = setup_case()
    termination.recover(api, "ns", marker, OPERATOR, reader=runtime_absent)
    status = api.values["TroshkaProject", "project"]["status"]
    original = deepcopy(status["originExecutionTerminations"]["old-process"])
    successor = {**OPERATOR, "incarnation": "next-process"}
    termination.recover(api, "ns", marker, successor, reader=runtime_absent)
    status = api.values["TroshkaProject", "project"]["status"]
    proof = status["originExecutionTerminations"]["old-process"]
    assert proof["execution"] == old
    assert proof["observer"] == successor
    assert proof != original
    calls = deepcopy(api.calls)
    termination.recover(api, "ns", marker, successor, reader=lambda _: pytest.fail("receipt already current"))
    assert api.calls == calls


def test_cancelled_recovery_thread_remains_tracked(monkeypatch):
    import threading
    from helpers import native_namespace_cleanup as cleanup
    from helpers import native_origin_drain as drain

    started, release = threading.Event(), threading.Event()
    def recover(*args):
        started.set()
        assert release.wait(5)
    monkeypatch.setattr(termination, "recover", recover)
    monkeypatch.setattr(drain, "_unfinished_children", {})
    async def run():
        task = asyncio.create_task(cleanup._recover_executions(None, "ns", {}, {}, "root"))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        child, = drain._unfinished_children["root"]
        assert not child.done()
        release.set()
        await child
    asyncio.run(run())


def test_backend_can_request_exact_stale_receipt_refresh_from_same_observer():
    from helpers.native_namespace_cleanup import ANNOTATION
    api, marker, old, nodes = setup_case()
    other = deepcopy(nodes[0])
    other["metadata"].update(name="other", uid="other-uid")
    nodes.append(other)
    termination.recover(api, "ns", marker, OPERATOR, reader=runtime_absent)
    original = deepcopy(api.values["TroshkaProject", "project"]["status"]["originExecutionTerminations"]["old-process"])
    nodes[1]["status"]["nodeInfo"]["bootID"] = "rebooted"
    api.values["Namespace", "ns"]["metadata"]["annotations"][ANNOTATION + "-termination-retry"] = power.digest(original)
    termination.recover(api, "ns", marker, OPERATOR, reader=runtime_absent)
    proof = api.values["TroshkaProject", "project"]["status"]["originExecutionTerminations"]["old-process"]
    assert proof["execution"] == old
    assert proof["nodes"][1]["bootID"] == "rebooted"
    termination.recover(api, "ns", marker, OPERATOR, reader=lambda _: pytest.fail("old request must not refresh a new receipt"))


def test_ack_preserves_adopted_receipt_after_container_status_is_discarded(monkeypatch):
    import json
    from helpers import native_namespace_cleanup as cleanup
    from helpers import native_origin_drain as drain

    api, marker, _, _ = setup_case()
    api.values["Pod", "old-operator"] = {
        "metadata": {"uid": "old-pod"},
        "status": {"containerStatuses": [{"name": "operator", "lastState": {
            "terminated": {"containerID": "old-container", "finishedAt": "2026-11-30T10:00:00Z"}}}]}}
    termination.recover(api, "ns", marker, OPERATOR)
    proof = deepcopy(api.values["TroshkaProject", "project"]["status"]["originExecutionTerminations"]["old-process"])
    annotations = api.values["Namespace", "ns"]["metadata"]["annotations"]
    annotations[cleanup.ANNOTATION + "-termination-retained"] = json.dumps({"old-process": power.digest(proof)})
    api.values["Pod", "old-operator"]["status"]["containerStatuses"][0]["lastState"] = {}
    successor = {**OPERATOR, "incarnation": "third-process"}
    monkeypatch.setattr(drain, "operator_identity", lambda _: successor)
    monkeypatch.setattr(power, "_locks", {})
    monkeypatch.setattr(drain, "_unfinished_children", {})
    asyncio.run(cleanup.acknowledge(api, "ns"))
    retained = api.values["TroshkaProject", "project"]["status"]["originExecutionTerminations"]["old-process"]
    assert retained == proof
    ack = json.loads(api.values["Namespace", "ns"]["metadata"]["annotations"][cleanup.ACK])
    assert ack["operator"] == successor


@pytest.mark.parametrize("change", ["missing-anchor", "removed-node", "replaced-node", "rebooted-node"])
def test_original_node_must_participate_in_runtime_proof(change):
    api, marker, old, nodes = setup_case()
    if change == "missing-anchor": old.pop("node")
    if change == "removed-node": nodes[0]["metadata"].update(name="other", uid="other-uid")
    if change == "replaced-node": nodes[0]["metadata"]["uid"] = "replacement-uid"
    if change == "rebooted-node": nodes[0]["status"]["nodeInfo"]["bootID"] = "replacement-boot"
    with pytest.raises(power.ManagedPowerError, match="original_node"):
        termination.recover(api, "ns", marker, OPERATOR, reader=runtime_absent)
    assert not api.calls


def test_unknown_container_status_is_not_physical_termination():
    api, marker, _, _ = setup_case()
    api.values["Pod", "old-operator"] = {"metadata": {"uid": "old-pod"}, "status": {
        "containerStatuses": [{"name": "operator", "lastState": {"terminated": {
            "containerID": "old-container", "finishedAt": "2026-11-30T10:00:00Z",
            "reason": "ContainerStatusUnknown", "exitCode": 137}}}]}}
    with pytest.raises(power.ManagedPowerError, match="status_unknown"):
        termination.recover(api, "ns", marker, OPERATOR, reader=runtime_absent)
    assert not api.calls
