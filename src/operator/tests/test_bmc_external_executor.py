"""Media creates cannot outlive their namespace retention or durable authority."""

import asyncio
import json
from copy import deepcopy

import pytest

from helpers import managed_power as power
from tests.test_bmc_command_authority import StoreAPI
from tests.test_bmc_namespace_hold import FINALIZER, finalize
from tests.test_managed_power import resource
from tests.test_native_origin_drain import OPERATOR
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def test_explicit_retention_permission_denial_rejects_without_workload_dispatch():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, _ = case()

    def denied(*args):
        raise power.ManagedAPIDenied("managed_api_forbidden")

    api.finalize_namespace = denied

    async def action(session):
        raise AssertionError("workload action must not run without retention")

    with pytest.raises(power.ManagedAPIDenied):
        asyncio.run(execute(api, root, command, action, authority))
    authority.assert_drained()
    _, record = authority.read(command)
    assert record["steps"] == []
    assert record["outcome"] == {"state": "rejected", "reason": "managed_api_forbidden"}


def case():
    from helpers.bmc_command_authority import Authority

    root = resource("TroshkaProject", "project")
    vm = resource("VirtualMachine", "vm", root)
    api = StoreAPI([root, vm, resource("Namespace", "operators"), resource("Namespace", "ns")])
    finalize(api)
    authority = Authority(api, "operators", "operators-uid", "ns")
    command = {"uid": "command", "namespaceUid": "ns-uid", "rootUid": "project-uid", "requestDigest": "a" * 64}
    media = resource("DataVolume", "media", vm, spec={"source": {"http": {"url": "http://proxy.invalid/media"}}})
    for key in ("uid", "resourceVersion", "generation"):
        media["metadata"].pop(key)
    return api, authority, root, command, media


def create_transport(api, authority, command, *, lose=False):
    original = api.request

    def request(method, kind, namespace, name=None, body=None, **kwargs):
        if kind != "DataVolume":
            return original(method, kind, namespace, name, body, **kwargs)
        assert (method, namespace, name) == ("POST", "ns", None)
        assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]
        _, record = authority.read(command)
        assert record["steps"][-1]["state"] == "dispatched"
        created = deepcopy(body)
        created["metadata"].update(uid="media-created-uid", resourceVersion="77")
        api.values[kind, body["metadata"]["name"]] = created
        if lose:
            raise TimeoutError("write returned no result")
        return deepcopy(created)

    api.request = request


def test_creation_retains_identity_and_completed_replay_is_read_only():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()
    create_transport(api, authority, command)
    calls = []

    async def action(session):
        calls.append("create")
        session.create(media)

    asyncio.run(execute(api, root, command, action, authority))
    asyncio.run(execute(api, root, command, action, authority))
    assert calls == ["create"]
    authority.assert_drained()
    _, record = authority.read(command)
    assert record["operator"] == OPERATOR
    assert record["steps"][0]["result"]["uid"] == "media-created-uid"
    assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]


def test_lost_create_response_never_releases_retention_or_authority():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()
    create_transport(api, authority, command, lose=True)

    async def action(session):
        session.create(media)

    with pytest.raises(TimeoutError):
        asyncio.run(execute(api, root, command, action, authority))
    assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        asyncio.run(execute(api, root, command, action, authority))


def test_removed_hold_prevents_creation_without_discarding_evidence():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()

    async def action(session):
        api.values["Namespace", "ns"]["spec"]["finalizers"] = []
        session.create(media)

    with pytest.raises(power.ManagedPowerError, match="bmc_hold_missing"):
        asyncio.run(execute(api, root, command, action, authority))
    assert ("DataVolume", "media") not in api.values
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()


def test_namespace_replacement_after_return_keeps_external_debt():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()
    create_transport(api, authority, command)
    original = api.request

    def replace_after_return(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[1] == "DataVolume":
            api.values["Namespace", "ns"]["metadata"]["uid"] = "replacement"
        return result

    api.request = replace_after_return

    async def action(session):
        session.create(media)

    with pytest.raises(power.ManagedPowerError, match="namespace_changed"):
        asyncio.run(execute(api, root, command, action, authority))
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()
    _, record = authority.read(command)
    assert record["steps"][0]["result"]["uid"] == "media-created-uid"


def test_lost_completion_response_replays_without_repeating_create():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()
    create_transport(api, authority, command)
    original = api.patch
    calls = []
    fail = True

    def lose_completion(value, changes, **kwargs):
        nonlocal fail
        result = original(value, changes, **kwargs)
        if fail and value["kind"] == "ConfigMap":
            record = json.loads(result["data"]["record"])
            if record.get("state") == "complete":
                fail = False
                raise TimeoutError("completion response lost")
        return result

    api.patch = lose_completion

    async def action(session):
        calls.append("create")
        session.create(media)

    with pytest.raises(TimeoutError):
        asyncio.run(execute(api, root, command, action, authority))
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()
    asyncio.run(execute(api, root, command, action, authority))
    assert calls == ["create"]
    authority.assert_drained()


@pytest.mark.parametrize("stale_snapshot", [False, True])
def test_origin_media_delete_waits_for_storage_checkpoint_without_dispatch(stale_snapshot):
    from helpers.bmc_external_executor import execute
    from helpers.native_origin_checkpoint import CheckpointHold

    api, authority, root, command, media = case()
    live = deepcopy(root)
    live["spec"]["originCheckpoint"] = {"intentId": "intent", "publicKey": ""}
    api.values["TroshkaProject", "project"] = live
    if not stale_snapshot:
        root = deepcopy(live)
    media["metadata"].update(uid="media-uid", resourceVersion="1")
    api.values["DataVolume", "media"] = media
    api.values["PersistentVolumeClaim", "media"] = resource("PersistentVolumeClaim", "media", media)
    original = api.request
    deletes = []

    def request(method, kind, namespace, name=None, body=None, **kwargs):
        if method == "DELETE":
            deletes.append(name)
            return {"kind": "Status", "status": "Success"}
        return original(method, kind, namespace, name, body, **kwargs)

    api.request = request

    async def action(session):
        session.delete(media)

    with pytest.raises(CheckpointHold, match="pending"):
        asyncio.run(execute(api, root, command, action, authority))
    assert not deletes
    authority.assert_drained()  # A known rejection before dispatch is terminal.
    replay = asyncio.run(execute(api, root, command, action, authority))
    assert replay == {"state": "rejected", "reason": "origin_checkpoint_pending"}
    assert not deletes


@pytest.mark.parametrize("stale_snapshot", [False, True])
def test_origin_create_invalidates_old_absence_epochs_before_post(stale_snapshot):
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()
    live = deepcopy(root)
    live["spec"]["originCheckpoint"] = {"intentId": "intent", "publicKey": ""}
    api.values["TroshkaProject", "project"] = live
    if not stale_snapshot:
        root = deepcopy(live)
    create_transport(api, authority, command)
    original = api.request

    def request(method, kind, namespace, name=None, body=None, **kwargs):
        if kind == "DataVolume":
            epochs = api.values["TroshkaProject", "project"]["status"].get("originCreateEpochs", {})
            assert len(epochs) == 2 and all(epochs.values())
        return original(method, kind, namespace, name, body, **kwargs)

    api.request = request

    async def action(session):
        session.create(media)

    asyncio.run(execute(api, root, command, action, authority))


def test_checkpoint_configuration_change_during_command_blocks_dispatch():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, media = case()

    async def action(session):
        api.values["TroshkaProject", "project"]["spec"]["originCheckpoint"] = {"intentId": "new"}
        session.create(media)

    with pytest.raises(power.ManagedPowerError, match="bmc_checkpoint_config_changed"):
        asyncio.run(execute(api, root, command, action, authority))
    assert ("DataVolume", "media") not in api.values
