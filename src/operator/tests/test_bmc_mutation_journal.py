"""Durable write outcomes, rather than handler exit, control cleanup admission."""

import asyncio
import json

import pytest

from helpers import managed_power as power
from helpers import native_namespace_cleanup as cleanup
from tests.test_managed_power import resource
from tests.test_native_namespace_cleanup import ack
from tests.test_native_namespace_cleanup import mark as cleanup_mark
from tests.test_native_origin_drain import case
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture

JOURNAL = "troshka.redhat.com/bmc-mutation-journal"


def mark(api):
    annotations = dict(api.values["Namespace", "ns"]["metadata"].get("annotations", {}))
    result = cleanup_mark(api)
    annotations.update(api.values["Namespace", "ns"]["metadata"]["annotations"])
    api.values["Namespace", "ns"]["metadata"]["annotations"] = annotations
    return result


def test_namespace_ack_rejects_unresolved_bmc_write_even_without_root():
    _, api = case()
    mark(api)
    api.values.pop(("TroshkaProject", "project"))
    api.values["Namespace", "ns"]["metadata"]["annotations"][JOURNAL] = json.dumps({
        "version": 1, "namespaceUid": "ns-uid", "commands": {
            "command-uid": {"state": "active"},
        },
    })
    with pytest.raises(power.ManagedPowerError, match="bmc_journal"):
        asyncio.run(cleanup.acknowledge(api, "ns"))
    assert ack(api) is None


def fixture():
    root, api = case()
    vm = resource("VirtualMachine", "vm", root, spec={"runStrategy": "Halted"})
    api.values["VirtualMachine", "vm"] = vm
    command = {"uid": "command-uid", "namespaceUid": "ns-uid", "rootUid": "project-uid",
               "requestDigest": "a" * 64}
    return root, api, vm, command


def journal(api):
    return json.loads(api.values["Namespace", "ns"]["metadata"]["annotations"][JOURNAL])


def test_completed_command_replay_does_not_repeat_remote_write():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    calls = []

    async def action(session):
        calls.append("write")
        session.patch(vm, [{"op": "add", "path": "/spec/runStrategy", "value": "Always"}])

    asyncio.run(bmc.execute(api, root, command, action))
    asyncio.run(bmc.execute(api, root, command, action))
    assert calls == ["write"]
    assert api.values["VirtualMachine", "vm"]["spec"]["runStrategy"] == "Always"
    assert journal(api)["commands"]["command-uid"]["state"] == "complete"
    mark(api)
    asyncio.run(cleanup.acknowledge(api, "ns"))
    assert ack(api)


def test_lost_remote_response_survives_restart_and_blocks_replay_and_ack():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    original = api.patch

    def lost_response(value, changes, **kwargs):
        if value["kind"] == "VirtualMachine":
            assert journal(api)["commands"]["command-uid"]["steps"][0]["state"] == "dispatched"
            original(value, changes, **kwargs)
            raise TimeoutError("response lost after write")
        return original(value, changes, **kwargs)

    api.patch = lost_response

    async def action(session):
        session.patch(vm, [{"op": "add", "path": "/spec/runStrategy", "value": "Always"}])

    with pytest.raises(TimeoutError):
        asyncio.run(bmc.execute(api, root, command, action))
    api.patch = original
    power._locks = {}  # New local process state cannot erase the remote journal.
    with pytest.raises(power.ManagedPowerError, match="bmc_journal_unresolved"):
        asyncio.run(bmc.execute(api, root, command, action))
    mark(api)
    with pytest.raises(power.ManagedPowerError, match="bmc_journal_unresolved"):
        asyncio.run(cleanup.acknowledge(api, "ns"))
    assert ack(api) is None


def test_caught_transport_failure_cannot_complete_command():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    original = api.patch

    def unavailable(value, changes, **kwargs):
        if value["kind"] == "VirtualMachine":
            raise TimeoutError("unavailable")
        return original(value, changes, **kwargs)

    api.patch = unavailable

    async def action(session):
        try:
            session.patch(vm, [])
        except TimeoutError:
            pass

    with pytest.raises(power.ManagedPowerError, match="bmc_journal_unresolved"):
        asyncio.run(bmc.execute(api, root, command, action))
    assert journal(api)["commands"]["command-uid"]["state"] == "active"


@pytest.mark.parametrize("field", ["namespaceUid", "rootUid"])
def test_replacement_identity_rejected_before_admission(field):
    from helpers import bmc_mutation_journal as bmc

    root, api, _, command = fixture()
    command[field] = "replacement"

    async def action(_):
        pytest.fail("replacement must never execute")

    with pytest.raises(power.ManagedPowerError, match="bmc_journal_identity"):
        asyncio.run(bmc.execute(api, root, command, action))
    assert not api.calls


def test_cancellation_between_steps_prevents_next_write():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()

    async def action(session):
        session.patch(vm, [{"op": "add", "path": "/spec/runStrategy", "value": "Always"}])
        mark(api)
        session.patch(api.get("VirtualMachine", "ns", "vm"), [])

    with pytest.raises(power.ManagedPowerError, match="production_fenced"):
        asyncio.run(bmc.execute(api, root, command, action))
    assert len(journal(api)["commands"]["command-uid"]["steps"]) == 1


def test_mutated_replay_payload_rejected():
    from helpers import bmc_mutation_journal as bmc

    root, api, _, command = fixture()

    async def action(_):
        return None

    asyncio.run(bmc.execute(api, root, command, action))
    changed = {**command, "requestDigest": "b" * 64}
    with pytest.raises(power.ManagedPowerError, match="bmc_journal_command_changed"):
        asyncio.run(bmc.execute(api, root, changed, action))


def test_cleanup_waits_for_admitted_command():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def action(session):
            session.patch(vm, [])
            started.set()
            await release.wait()

        task = asyncio.create_task(bmc.execute(api, root, command, action))
        await started.wait()
        mark(api)
        waiter = asyncio.create_task(cleanup.acknowledge(api, "ns"))
        await asyncio.sleep(0)
        assert ack(api) is None
        release.set()
        await task
        await waiter
        assert ack(api)

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["owner", "metadata", "namespace"])
def test_session_rejects_unowned_or_out_of_scope_mutations(change):
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    changes = [{"op": "add", "path": "/spec/runStrategy", "value": "Always"}]
    if change == "owner":
        vm["metadata"]["ownerReferences"][0]["uid"] = "foreign-root"
    elif change == "namespace":
        vm["metadata"]["namespace"] = "other"
    else:
        changes = [{"op": "add", "path": "/metadata/finalizers", "value": []}]

    async def action(session):
        session.patch(vm, changes)

    with pytest.raises(power.ManagedPowerError):
        asyncio.run(bmc.execute(api, root, command, action))
    assert api.values["VirtualMachine", "vm"]["spec"] == {"runStrategy": "Halted"}
    assert journal(api)["commands"]["command-uid"]["steps"] == []


def test_media_creation_requires_authority_outside_target_namespace():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    media = resource("DataVolume", "media", vm)
    for key in ("uid", "resourceVersion", "generation"):
        media["metadata"].pop(key)
    api.request = lambda *args, **kwargs: pytest.fail("creation must not reach the API")

    async def action(session):
        session.create(media)

    with pytest.raises(power.ManagedPowerError, match="bmc_create_requires_external_authority"):
        asyncio.run(bmc.execute(api, root, command, action))
    assert ("DataVolume", "media") not in api.values
    assert journal(api)["commands"]["command-uid"]["steps"] == []


def test_media_delete_retains_exact_identity():
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    media = resource("DataVolume", "media", vm, spec={"source": {"http": {"url": "http://proxy.invalid/media"}}})
    media["metadata"].update(uid="assigned-uid", resourceVersion="11")
    api.values["DataVolume", "media"] = media
    requests = []

    def request(method, kind, namespace, name=None, body=None):
        # API boundary: require the exact retained UID/version for deletion.
        requests.append(method)
        assert method == "DELETE" and (kind, namespace, name) == ("DataVolume", "ns", "media")
        assert body["preconditions"] == {"uid": "assigned-uid", "resourceVersion": "11"}
        api.values.pop((kind, name))
        return {"apiVersion": "v1", "kind": "Status", "status": "Success"}

    api.request = request

    async def action(session):
        session.delete(media)

    asyncio.run(bmc.execute(api, root, command, action))
    assert requests == ["DELETE"]
    assert ("DataVolume", "media") not in api.values
    steps = journal(api)["commands"]["command-uid"]["steps"]
    assert steps[0]["result"]["uid"] == "assigned-uid"
    assert steps[0]["uid"] == "assigned-uid"


@pytest.mark.parametrize("path", ["origin", "managed"])
def test_other_cleanup_paths_block_unresolved_journal(path):
    from helpers import native_origin_drain as drain
    from tests.test_native_origin_drain import mark as origin_mark

    root, api, _, _ = fixture()
    api.values["Namespace", "ns"]["metadata"].setdefault("annotations", {})[JOURNAL] = json.dumps({
        "version": 1, "namespaceUid": "ns-uid", "commands": {"command-uid": {"state": "active"}},
    })
    if path == "origin":
        origin_mark(api)
        root = api.get("TroshkaProject", "ns", "project")
        with pytest.raises(power.ManagedPowerError, match="bmc_journal_unresolved"):
            drain.reconcile(api, root, "ns")
        assert "originDrain" not in api.values["TroshkaProject", "project"]["status"]
    else:
        power.reconcile_stop(api, root)
        state = api.values["TroshkaProject", "project"]["status"]["managedPower"]
        assert state["state"] == "blocked" and state["producerDrained"] is False


@pytest.mark.parametrize("root_read", [1, 2])
def test_cancellation_during_target_or_fence_validation_prevents_dispatch(root_read):
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()
    get = api.get
    armed = False
    reads = 0

    def get_and_cancel(kind, namespace, name):
        nonlocal armed, reads
        result = get(kind, namespace, name)
        if armed and kind == "TroshkaProject":
            reads += 1
            if reads == root_read:
                armed = False
                mark(api)
                meta = api.values["Namespace", "ns"]["metadata"]
                meta["resourceVersion"] = str(int(meta["resourceVersion"]) + 1)
        return result

    api.get = get_and_cancel

    async def action(session):
        nonlocal armed
        armed = True
        session.patch(vm, [{"op": "add", "path": "/spec/runStrategy", "value": "Always"}])

    with pytest.raises((power.ManagedPowerError, AssertionError)):
        asyncio.run(bmc.execute(api, root, command, action))
    assert api.values["VirtualMachine", "vm"]["spec"]["runStrategy"] == "Halted"
    assert journal(api)["commands"]["command-uid"]["steps"] == []


def test_capacity_for_returned_evidence_is_reserved_before_dispatch(monkeypatch):
    from helpers import bmc_mutation_journal as bmc

    root, api, vm, command = fixture()

    async def action(session):
        # Enough room for the dispatched entry, but not its bounded result.
        current = len(json.dumps(journal(api), sort_keys=True, separators=(",", ":")))
        monkeypatch.setattr(bmc, "_LIMIT", current + 350)
        session.patch(vm, [{"op": "add", "path": "/spec/runStrategy", "value": "Always"}])

    with pytest.raises(power.ManagedPowerError, match="bmc_journal_limit"):
        asyncio.run(bmc.execute(api, root, command, action))
    assert api.values["VirtualMachine", "vm"]["spec"]["runStrategy"] == "Halted"
    assert journal(api)["commands"]["command-uid"]["steps"] == []
