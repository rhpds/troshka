"""Retained command identity and uncertainty survive disposable namespaces."""

from copy import deepcopy

import pytest
from helpers import managed_power as power

from tests.test_managed_power import FakeAPI, resource


class StoreAPI(FakeAPI):
    def find(self, kind, namespace, name):
        value = self.values.get((kind, name))
        if value is not None:
            assert value["metadata"].get("namespace") == namespace
        return deepcopy(value)

    def request(self, method, kind, namespace, name=None, body=None, **kwargs):
        assert (method, kind, namespace, name) == ("POST", "ConfigMap", "operators", None)
        value = deepcopy(body)
        meta = value["metadata"]
        assert not meta.get("ownerReferences")
        key = kind, meta["name"]
        assert key not in self.values
        meta.update(uid=meta["name"] + "-uid", resourceVersion="1")
        self.values[key] = value
        return deepcopy(value)


def setup():
    from helpers.bmc_command_authority import Authority

    api = StoreAPI([resource("Namespace", "operators"), resource("Namespace", "ns")])
    authority = Authority(api, "operators", "operators-uid", "ns")
    command = {"uid": "command-uid", "namespaceUid": "ns-uid", "rootUid": "root-uid", "requestDigest": "a" * 64}
    return api, authority, command


def test_uncertain_command_blocks_replacement_namespace_after_restart():
    from helpers.bmc_command_authority import Authority

    api, authority, command = setup()
    assert authority.admit(command, {"incarnation": "original"}) is True
    api.values["Namespace", "ns"]["metadata"]["uid"] = "replacement"
    successor = Authority(api, "operators", "operators-uid", "ns")
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        successor.assert_drained()
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        successor.admit({**command, "uid": "another", "namespaceUid": "replacement"}, {})


def test_completed_record_prevents_replay_without_lifetime_command_cap():
    api, authority, command = setup()
    for index in range(140):
        identity = {**command, "uid": f"command-{index}"}
        assert authority.admit(identity, {})
        value, record = authority.read(identity)
        record["state"] = "complete"
        authority.write(value, record)
        authority.release(identity)
    authority.assert_drained()
    assert authority.admit({**command, "uid": "command-0"}, {}) is False
    assert len([key for key in api.values if key[0] == "ConfigMap"]) == 141


@pytest.mark.parametrize("complete", [False, True])
def test_registry_reconciliation_preserves_unknown_and_recovers_completed(complete):
    _, authority, command = setup()
    authority.admit(command, {})
    value, record = authority.read(command)
    if complete:
        record.update(state="complete", outcome={"state": "succeeded"})
        authority.write(value, record)
    before = authority.read(command)
    authority.reconcile_completed()
    assert authority.read(command) == before
    if complete:
        authority.assert_drained()
        authority.reconcile_completed()  # Repeated observation is harmless.
    else:
        with pytest.raises(power.ManagedPowerError, match="unresolved"):
            authority.assert_drained()


def test_changed_payload_cannot_reuse_completed_command_uid():
    _, authority, command = setup()
    authority.admit(command, {})
    value, record = authority.read(command)
    record["state"] = "complete"
    authority.write(value, record)
    authority.release(command)
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_command_changed"):
        authority.admit({**command, "requestDigest": "b" * 64}, {})


def test_lost_command_creation_response_leaves_registry_debt():
    api, authority, command = setup()
    request = api.request
    creates = 0

    def lose_result(*args, **kwargs):
        nonlocal creates
        result = request(*args, **kwargs)
        creates += 1
        if creates == 2:
            raise TimeoutError("command creation response lost")
        return result

    api.request = lose_result
    with pytest.raises(TimeoutError):
        authority.admit(command, {})
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        authority.assert_drained()
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        authority.admit(command, {})


def test_returned_steps_required_before_releasing_active_registry():
    _, authority, command = setup()
    authority.admit(command, {})
    value, record = authority.read(command)
    record.update(state="complete", steps=[{"state": "dispatched"}])
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        authority.write(value, record)
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        authority.release(command)


def test_completed_record_can_finish_interrupted_registry_release():
    _, authority, command = setup()
    authority.admit(command, {})
    value, record = authority.read(command)
    record["state"] = "complete"
    authority.write(value, record)
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        authority.assert_drained()
    assert authority.admit(command, {}) is False
    authority.assert_drained()


def test_authority_namespace_replacement_never_means_empty_history():
    api, authority, command = setup()
    api.values["Namespace", "operators"]["metadata"]["uid"] = "replacement"
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_namespace_changed"):
        authority.admit(command, {})
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_namespace_changed"):
        authority.assert_drained()


def test_competing_admissions_cannot_both_claim_registry():
    api, authority, command = setup()
    other = {**command, "uid": "other"}
    find = api.find
    armed = True

    def competing_find(kind, namespace, name):
        nonlocal armed
        if armed and name.startswith("bmc-command-"):
            armed = False
            authority.admit(other, {})
        return find(kind, namespace, name)

    api.find = competing_find
    with pytest.raises(AssertionError):  # Fake API's resourceVersion conflict.
        authority.admit(command, {})
    assert authority.read(other)[1]["state"] == "active"
    with pytest.raises(power.ManagedPowerError, match="record_missing"):
        authority.read(command)


def test_stale_release_cannot_clear_newer_active_command():
    api, authority, command = setup()
    other = {**command, "uid": "other"}
    authority.admit(command, {})
    value, record = authority.read(command)
    record["state"] = "complete"
    authority.write(value, record)
    find = api.find
    armed = True

    def competing_release(kind, namespace, name):
        nonlocal armed
        if armed and name.startswith("bmc-command-"):
            armed = False
            authority.release(command)
            authority.admit(other, {})
        return find(kind, namespace, name)

    api.find = competing_release
    with pytest.raises(AssertionError):
        authority.release(command)
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()
    assert authority.read(other)[1]["state"] == "active"
