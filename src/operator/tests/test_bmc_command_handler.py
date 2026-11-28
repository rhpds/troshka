"""Request responses come from durable outcomes, never caller annotations."""

import asyncio
import json

import pytest

from tests.test_bmc_command_actions import setup
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def configured(monkeypatch):
    api, request, payload, authority = setup()
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "true")
    monkeypatch.setenv("POD_NAMESPACE", "operators")
    monkeypatch.setenv("BMC_COMMAND_AUTHORITY_NAMESPACE_UID", "operators-uid")
    request["metadata"]["labels"] = {"troshka.redhat.com/bmc-command-request": "v1"}
    api.values["ConfigMap", request["metadata"]["name"]] = request
    return api, request, payload, authority


def test_handler_publishes_durable_success_and_does_not_repeat_on_metadata_events(monkeypatch):
    from helpers.bmc_command_handler import RESPONSE, reconcile

    api, request, _, _ = configured(monkeypatch)
    asyncio.run(reconcile(api, request))
    response = json.loads(api.values["ConfigMap", request["metadata"]["name"]]["metadata"]["annotations"][RESPONSE])
    assert response["uid"] == request["metadata"]["uid"]
    assert response["outcome"] == {"state": "succeeded"}
    vm = api.get("VirtualMachine", "ns", "troshka-vm-12345678")
    assert vm["spec"]["runStrategy"] == "Always"
    asyncio.run(reconcile(api, api.get("ConfigMap", "ns", request["metadata"]["name"])))
    assert api.get("VirtualMachine", "ns", "troshka-vm-12345678") == vm


def test_forged_response_does_not_skip_execution(monkeypatch):
    from helpers.bmc_command_handler import RESPONSE, reconcile

    api, request, _, _ = configured(monkeypatch)
    request["metadata"]["annotations"] = {RESPONSE: json.dumps({"outcome": {"state": "succeeded"}})}
    asyncio.run(reconcile(api, request))
    assert api.get("VirtualMachine", "ns", "troshka-vm-12345678")["spec"]["runStrategy"] == "Always"


def test_disabled_handler_does_not_mutate(monkeypatch):
    from helpers.bmc_command_handler import reconcile

    api, request, _, _ = configured(monkeypatch)
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "false")
    asyncio.run(reconcile(api, request))
    assert not api.calls
    assert api.get("VirtualMachine", "ns", "troshka-vm-12345678")["spec"]["runStrategy"] == "Halted"


def test_unknown_write_response_is_reported_unresolved_and_keeps_debt(monkeypatch):
    from helpers import managed_power as power
    from helpers.bmc_command_handler import RESPONSE, reconcile

    api, request, _, authority = configured(monkeypatch)
    original = api.patch

    def lost_response(value, changes, **kwargs):
        result = original(value, changes, **kwargs)
        if value["kind"] == "VirtualMachine":
            raise TimeoutError("response lost")
        return result

    api.patch = lost_response
    asyncio.run(reconcile(api, request))
    response = json.loads(api.values["ConfigMap", request["metadata"]["name"]]["metadata"]["annotations"][RESPONSE])
    assert response["outcome"]["state"] == "unresolved"
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()


@pytest.mark.parametrize("failure", ["completion_response", "registry_release"])
def test_observed_completion_recovers_after_disabled_operator_restart(monkeypatch, failure):
    from handlers import bmc_commands
    from helpers import managed_power as power
    from helpers.bmc_command_handler import OBSERVED, reconcile

    api, request, _, authority = configured(monkeypatch)
    original = api.patch

    def interrupted(value, changes, **kwargs):
        record = next((change["value"]["record"] for change in changes
                       if change["path"] == "/data"), None)
        decoded = json.loads(record) if record else {}
        if failure == "registry_release" and "active" in decoded and decoded["active"] is None:
            raise TimeoutError("release unavailable")
        result = original(value, changes, **kwargs)
        if failure == "completion_response" and decoded.get("state") == "complete":
            raise TimeoutError("completion response lost")
        return result

    api.patch = interrupted
    asyncio.run(reconcile(api, request))
    assert api.get("ConfigMap", "ns", request["metadata"]["name"])["metadata"]["labels"][OBSERVED] == "true"
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        authority.assert_drained()
    vm = api.get("VirtualMachine", "ns", "troshka-vm-12345678")
    api.patch = original
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "false")
    monkeypatch.setattr(bmc_commands, "PowerClient", lambda: api)
    import kopf

    timer = next(call.args[0] for call in reversed(kopf.on.timer.return_value.call_args_list)
                 if call.args and getattr(call.args[0], "__name__", "") == "bmc_command_poll")
    asyncio.run(timer("ns", {}))
    authority.assert_drained()
    assert api.get("VirtualMachine", "ns", "troshka-vm-12345678") == vm
