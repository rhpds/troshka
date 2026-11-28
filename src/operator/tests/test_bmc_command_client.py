"""Exercise the BMC client against the real request handler and action executor."""

import asyncio
import importlib.util
from copy import deepcopy
from pathlib import Path

import pytest

from tests.test_bmc_command_actions import setup
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def client_module():
    spec = importlib.util.spec_from_file_location("bmc_command_client_test", Path(__file__).parents[1] / "images/bmc/command_client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Core:
    def __init__(self, api):
        self.api = api
        self.submissions = []
        self.lose = False
        self.replace = False

    def create_namespaced_config_map(self, namespace, body, **_):
        from helpers.bmc_command_handler import reconcile

        request = deepcopy(body)
        request["metadata"].update(uid="client-request-uid", resourceVersion="1")
        self.submissions.append(request)
        self.api.values["ConfigMap", request["metadata"]["name"]] = request
        asyncio.run(reconcile(self.api, request))
        if self.lose:
            raise TimeoutError("response lost")
        return deepcopy(request)

    def read_namespaced_config_map(self, name, namespace, **_):
        value = self.api.get("ConfigMap", namespace, name)
        if self.replace:
            value["metadata"]["uid"] = "replacement"
        return value


def configured(monkeypatch):
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "true")
    monkeypatch.setenv("POD_NAMESPACE", "operators")
    monkeypatch.setenv("BMC_COMMAND_AUTHORITY_NAMESPACE_UID", "operators-uid")
    api, _, _, _ = setup()
    core = Core(api)
    module = client_module()
    client = module.CommandClient(core, "ns", "ns-uid", "project", "project-uid", "bmc-pod", "bmc-pod-uid")
    vm = api.get("VirtualMachine", "ns", "troshka-vm-12345678")
    return api, core, module, client, vm


def test_client_routes_power_through_real_handler_and_retained_executor(monkeypatch):
    api, core, _, client, vm = configured(monkeypatch)
    result = client.submit("system", vm, "power", {"state": "On"})
    assert result == {}
    assert len(core.submissions) == 1
    assert core.submissions[0]["immutable"] is True
    assert api.get("VirtualMachine", "ns", vm["metadata"]["name"])["spec"]["runStrategy"] == "Always"


def test_client_does_not_resubmit_after_ambiguous_submission(monkeypatch):
    api, core, module, client, vm = configured(monkeypatch)
    core.lose = True
    with pytest.raises(module.CommandError, match="submission_unknown"):
        client.submit("system", vm, "power", {"state": "On"})
    assert len(core.submissions) == 1
    assert api.get("VirtualMachine", "ns", vm["metadata"]["name"])["spec"]["runStrategy"] == "Always"


def test_client_rejects_replaced_request_response(monkeypatch):
    _, core, module, client, vm = configured(monkeypatch)
    core.replace = True
    with pytest.raises(module.CommandError, match="replaced"):
        client.submit("system", vm, "power", {"state": "On"})
    assert len(core.submissions) == 1
