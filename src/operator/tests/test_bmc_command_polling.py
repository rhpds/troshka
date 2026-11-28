"""Command discovery must never list or watch cluster-wide ConfigMap contents."""

import asyncio
import json
from unittest.mock import MagicMock

import pytest
from helpers import managed_power as power

from tests.test_bmc_command_handler import configured
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def test_request_batch_is_server_filtered_namespaced_and_bounded():
    transport = MagicMock()
    transport.configuration.host = "https://api.invalid"
    transport.default_headers = {}
    response = transport.rest_client.pool_manager.request.return_value
    response.status = 200
    response.read.return_value = json.dumps({"metadata": {"continue": "more"}, "items": []}).encode()
    api = power.PowerClient(transport)
    assert api.bmc_requests("project-ns") == ([], "more")
    call = transport.rest_client.pool_manager.request.call_args
    assert call.args[:2] == ("GET", "https://api.invalid/api/v1/namespaces/project-ns/configmaps")
    fields = dict(call.kwargs["fields"])
    assert fields["limit"] == "32"
    assert fields["labelSelector"] == "troshka.redhat.com/bmc-command-request=v1,!troshka.redhat.com/bmc-command-observed"
    with pytest.raises(power.ManagedPowerError):
        api.bmc_requests(None)


def test_disabled_poll_does_not_query_api(monkeypatch):
    from helpers.bmc_command_handler import poll

    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "false")
    api = MagicMock()
    asyncio.run(poll(api, "ns"))
    api.bmc_requests.assert_not_called()


def test_invalid_request_does_not_starve_valid_request(monkeypatch):
    from copy import deepcopy

    from helpers.bmc_command_handler import OBSERVED, poll

    api, valid, _, authority = configured(monkeypatch)
    invalid = deepcopy(valid)
    invalid["metadata"].update(name="invalid-request", uid="invalid-uid")
    invalid["data"]["command"] = "not json"
    api.values["ConfigMap", "invalid-request"] = invalid
    api.bmc_requests = lambda ns, continuation=None: ([invalid, valid], None)
    asyncio.run(poll(api, "ns"))
    assert api.values["ConfigMap", "invalid-request"]["metadata"]["labels"][OBSERVED] == "invalid"
    assert api.values["ConfigMap", valid["metadata"]["name"]]["metadata"]["labels"][OBSERVED] == "true"
    authority.assert_drained()


def test_pending_errors_cannot_starve_later_pages(monkeypatch):
    from helpers import bmc_command_handler as handler

    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "true")
    monkeypatch.setattr(handler, "_cursors", {})
    api = MagicMock()
    api.bmc_requests.side_effect = [([{"pending": True}] * 32, "page-two"), ([{"pending": False}], None)]
    completed = []

    async def reconcile(api, request):
        if request["pending"]:
            raise power.ManagedPowerError("managed_api_unavailable")
        completed.append(request)

    monkeypatch.setattr(handler, "reconcile", reconcile)
    asyncio.run(handler.poll(api, "paging-ns"))
    asyncio.run(handler.poll(api, "paging-ns"))
    assert completed == [{"pending": False}]
    assert api.bmc_requests.call_args_list[1].args == ("paging-ns", "page-two")
