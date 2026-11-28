"""A returned conditional-delete rejection is not an unknown write."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from helpers import managed_power as power

from tests.test_bmc_external_executor import case
from tests.test_managed_power import resource
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def transport(status=409, reason="Conflict", name="vm"):
    response = Mock(status=status)
    response.read.return_value = json.dumps({"apiVersion": "v1", "kind": "Status", "status": "Failure",
        "reason": reason, "code": status, "details": {"name": name, "kind": "VirtualMachineInstance", "group": "kubevirt.io"}}).encode()
    pool = Mock()
    pool.request.return_value = response
    api = power.PowerClient(SimpleNamespace(default_headers={}, configuration=SimpleNamespace(host="https://cluster.invalid"),
        update_params_for_auth=Mock(), rest_client=SimpleNamespace(pool_manager=pool)))
    return api, pool


def test_conditional_delete_conflict_has_explicit_rejection_type_and_no_retry():
    api, pool = transport()
    with pytest.raises(power.ManagedAPIConflict):
        api.request("DELETE", "VirtualMachineInstance", "ns", "vm",
                    {"preconditions": {"uid": "vmi-uid", "resourceVersion": "7"}})
    assert pool.request.call_count == 1
    assert pool.request.call_args.kwargs["retries"] is False


@pytest.mark.parametrize("status,reason,name", [(500, "InternalError", "vm"), (409, "Conflict", "foreign"), (409, "Unknown", "vm")])
def test_unverified_error_does_not_become_explicit_rejection(status, reason, name):
    api, _ = transport(status, reason, name)
    with pytest.raises(power.ManagedPowerError) as error:
        api.request("DELETE", "VirtualMachineInstance", "ns", "vm",
                    {"preconditions": {"uid": "vmi-uid", "resourceVersion": "7"}})
    assert not isinstance(error.value, power.ManagedAPIConflict)


def test_rejected_delete_completes_as_failure_and_releases_authority_without_retry():
    from helpers.bmc_external_executor import execute

    api, authority, root, command, _ = case()
    vm = api.get("VirtualMachine", "ns", "vm")
    vmi = resource("VirtualMachineInstance", "vmi", vm)
    api.values["VirtualMachineInstance", "vmi"] = vmi
    original = api.request
    calls = []

    def request(method, kind, namespace, name=None, body=None, **kwargs):
        if method == "DELETE":
            calls.append(name)
            raise power.ManagedAPIConflict("managed_api_delete_conflict")
        return original(method, kind, namespace, name, body, **kwargs)

    api.request = request

    async def action(session):
        session.delete(vmi)

    with pytest.raises(power.ManagedAPIConflict):
        asyncio.run(execute(api, root, command, action, authority))
    authority.assert_drained()
    _, record = authority.read(command)
    assert record["outcome"] == {"state": "rejected", "reason": "managed_api_delete_conflict"}
    assert record["steps"][0]["result"] == {"status": "Rejected", "code": 409, "uid": "vmi-uid"}
    asyncio.run(execute(api, root, command, action, authority))
    assert calls == ["vmi"]
