"""Stable media infrastructure is created once under retained authority."""

import asyncio
from copy import deepcopy

import pytest
from helpers import managed_power as power

from tests.test_bmc_external_executor import case
from tests.test_bmc_namespace_hold import FINALIZER
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def transport(api, *, lose=None):
    original = api.request
    writes = []

    def request(method, kind, namespace, name=None, body=None, **kwargs):
        if kind not in {"Secret", "Service"}:
            return original(method, kind, namespace, name, body, **kwargs)
        assert (method, namespace, name) == ("POST", "ns", None)
        assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]
        value = deepcopy(body)
        value["metadata"].update(uid=kind + "-created-uid", resourceVersion="1")
        api.values[kind, value["metadata"]["name"]] = value
        writes.append(kind)
        if kind == lose:
            raise TimeoutError("response lost")
        return deepcopy(value)

    api.request = request
    return writes


def test_bootstrap_replay_preserves_key_and_service_without_another_post():
    from helpers.bmc_media_bootstrap import ensure

    api, authority, root, _, _ = case()
    writes = transport(api)
    first = asyncio.run(ensure(api, root, authority))
    second = asyncio.run(ensure(api, root, authority))
    assert first == second
    assert first["secretUid"] == "Secret-created-uid"  # pragma: allowlist secret -- synthetic Kubernetes UID
    assert first["serviceUid"] == "Service-created-uid"
    assert writes == ["Secret", "Service"]
    authority.assert_drained()
    for key, value in api.values.items():
        if key[0] == "ConfigMap":
            assert '"key"' not in str(value.get("data", {}))


@pytest.mark.parametrize("kind", ["Secret", "Service"])
def test_unknown_bootstrap_write_is_never_repeated(kind):
    from helpers.bmc_media_bootstrap import ensure

    api, authority, root, _, _ = case()
    writes = transport(api, lose=kind)
    with pytest.raises(TimeoutError):
        asyncio.run(ensure(api, root, authority))
    original = list(writes)
    with pytest.raises(power.ManagedPowerError, match="unresolved"):
        asyncio.run(ensure(api, root, authority))
    assert writes == original
    assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]


@pytest.mark.parametrize("kind", ["Secret", "Service"])
def test_replacement_support_resource_is_not_adopted(kind):
    from helpers.bmc_media_bootstrap import ensure

    api, authority, root, _, _ = case()
    writes = transport(api)
    result = asyncio.run(ensure(api, root, authority))
    api.values[kind, result["name"]]["metadata"]["uid"] = "replacement"
    with pytest.raises(power.ManagedPowerError, match="bmc_media_support_changed"):
        asyncio.run(ensure(api, root, authority))
    assert writes == ["Secret", "Service"]


def test_changed_service_selector_is_rejected():
    from helpers.bmc_media_bootstrap import ensure

    api, authority, root, _, _ = case()
    transport(api)
    result = asyncio.run(ensure(api, root, authority))
    api.values["Service", result["name"]]["spec"]["selector"] = {"app": "unrelated"}
    with pytest.raises(power.ManagedPowerError, match="bmc_media_support_changed"):
        asyncio.run(ensure(api, root, authority))
