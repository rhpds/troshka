"""Namespace retention protects the name while a remote create can be in flight."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from helpers import managed_power as power
from tests.test_bmc_command_authority import setup
from tests.test_managed_power import resource
from tests.test_native_namespace_cleanup import mark
from tests.test_native_origin_drain import case

FINALIZER = "troshka.redhat.com/bmc-command-retention"


def finalize(api):
    def apply(value, finalizers):
        live = api.values["Namespace", value["metadata"]["name"]]
        assert live["metadata"]["uid"] == value["metadata"]["uid"]
        assert live["metadata"]["resourceVersion"] == value["metadata"]["resourceVersion"]
        live["spec"]["finalizers"] = list(finalizers)
        live["metadata"]["resourceVersion"] = str(int(live["metadata"]["resourceVersion"]) + 1)
        return deepcopy(live)
    api.finalize_namespace = apply


def test_hold_and_release_preserve_other_namespace_finalizers():
    from helpers.bmc_namespace_hold import hold, release

    _, api = case()
    api.values["Namespace", "ns"]["spec"]["finalizers"] = ["kubernetes", "other.example/hold"]
    finalize(api)
    hold(api, "ns", "ns-uid")
    assert api.values["Namespace", "ns"]["spec"]["finalizers"] == ["kubernetes", "other.example/hold", FINALIZER]
    mark(api)
    authority = SimpleNamespace(target="ns", assert_drained=lambda: None)
    release(api, "ns", "ns-uid", authority)
    assert api.values["Namespace", "ns"]["spec"]["finalizers"] == ["kubernetes", "other.example/hold"]


def test_unresolved_external_command_prevents_finalizer_release():
    from helpers.bmc_namespace_hold import release

    api, authority, command = setup()
    authority.admit(command, {})
    api.values["Namespace", "kube-system"] = resource("Namespace", "kube-system")
    mark(api)
    api.values["Namespace", "ns"]["spec"]["finalizers"] = ["kubernetes", FINALIZER]
    finalize(api)
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        release(api, "ns", "ns-uid", authority)
    assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]


def test_hold_rejects_namespace_replacement_or_existing_cancellation():
    from helpers.bmc_namespace_hold import hold

    _, api = case()
    finalize(api)
    with pytest.raises(power.ManagedPowerError, match="namespace_changed"):
        hold(api, "ns", "another-uid")
    mark(api)
    with pytest.raises(power.ManagedPowerError, match="production_fenced"):
        hold(api, "ns", "ns-uid")
    assert FINALIZER not in api.values["Namespace", "ns"]["spec"].get("finalizers", [])


def test_finalize_transport_is_conditional_and_never_retries():
    _, api = case()
    value = api.values["Namespace", "ns"]
    value["metadata"].pop("namespace", None)
    value["metadata"].update(annotations={"troshka.redhat.com/namespace-cleanup": "retained-fence",
                                         "openshift.io/sa.scc.uid-range": "1000/1000"},
                             labels={"keep": "label"}, finalizers=["other.example/metadata-hold"])
    transport = Mock()
    response = Mock(status=200)
    response.read.return_value = json.dumps(value).encode()
    transport.request.return_value = response
    client = power.PowerClient(SimpleNamespace(
        default_headers={}, configuration=SimpleNamespace(host="https://cluster.invalid"),
        update_params_for_auth=Mock(), rest_client=SimpleNamespace(pool_manager=transport),
    ))
    client.finalize_namespace(value, ["kubernetes", FINALIZER])
    args, kwargs = transport.request.call_args
    assert args == ("PUT", "https://cluster.invalid/api/v1/namespaces/ns/finalize")
    body = json.loads(kwargs["body"])
    assert body["metadata"] == value["metadata"]
    assert body["spec"]["finalizers"] == ["kubernetes", FINALIZER]
    assert kwargs["retries"] is False


def test_release_cannot_use_idle_observation_from_before_cleanup_fence():
    from helpers.bmc_namespace_hold import release

    _, api = case()
    api.values["Namespace", "ns"]["spec"]["finalizers"] = ["kubernetes", FINALIZER]
    finalize(api)

    def stale_idle():
        # The old implementation observes idle before cancellation, allowing
        # another admitted command to reserve this namespace before the fence.
        mark(api)
        meta = api.values["Namespace", "ns"]["metadata"]
        meta["resourceVersion"] = str(int(meta["resourceVersion"]) + 1)

    authority = SimpleNamespace(target="ns", assert_drained=stale_idle)
    with pytest.raises(power.ManagedPowerError, match="cleanup_required"):
        release(api, "ns", "ns-uid", authority)
    assert FINALIZER in api.values["Namespace", "ns"]["spec"]["finalizers"]
