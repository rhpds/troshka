"""Untrusted BMC requests grant only bounded actions on their live managed VM."""

import json

import pytest
from helpers import managed_power as power

from tests.test_bmc_command_authority import StoreAPI
from tests.test_managed_power import resource


def case(action="power", arguments=None):
    from helpers.bmc_media_bootstrap import ROOT_LABEL, name

    root = resource("TroshkaProject", "project")
    child = resource("TroshkaVM", "child", root, spec={"vmId": "12345678-rest", "bmcEnabled": True})
    vm = resource("VirtualMachine", "troshka-vm-12345678", child)
    deployment = resource("Deployment", "bmc-ns")
    replica = resource("ReplicaSet", "bmc-rs", deployment)
    pod = resource("Pod", "bmc-pod", replica, spec={
        "serviceAccountName": "troshka-bmc", "containers": [{"name": "sushy", "env": [
            {"name": "SUSHY_COMMANDS_ENABLED", "value": "true"},
            {"name": "SUSHY_VM_MAP", "value": json.dumps({"system": "troshka-vm-12345678"})},
            {"name": "SUSHY_ROOT_NAME", "value": "project"},
            {"name": "SUSHY_ROOT_UID", "value": "project-uid"},
            {"name": "SUSHY_NAMESPACE_UID", "value": "ns-uid"},
            {"name": "SUSHY_MEDIA_SERVICE", "value": name(root)},
            {"name": "SUSHY_MEDIA_SERVICE_UID", "value": "service-uid"},
            {"name": "SUSHY_MEDIA_KEY_SHA256", "value": "f" * 64},
            {"name": "SUSHY_MEDIA_KEY", "valueFrom": {"secretKeyRef": {"name": name(root), "key": "key"}}},
        ]}],
    }, status={"phase": "Running", "podIP": "10.1.2.3"})
    pod["metadata"]["labels"] = {"app": "troshka-bmc", ROOT_LABEL: root["metadata"]["uid"]}
    service = resource("Service", name(root), root, spec={"type": "ClusterIP",
        "selector": dict(pod["metadata"]["labels"]),
        "ports": [{"name": "media", "port": 8000, "targetPort": 8000, "protocol": "TCP"}]})
    service["metadata"]["uid"] = "service-uid"
    api = StoreAPI([root, child, vm, deployment, replica, pod, service, resource("Namespace", "ns")])
    payload = {"version": 1, "namespaceUid": "ns-uid", "root": {"name": "project", "uid": "project-uid"},
               "vm": {"name": "troshka-vm-12345678", "uid": "troshka-vm-12345678-uid"},
               "actor": {"name": "bmc-pod", "uid": "bmc-pod-uid", "system": "system"},
               "action": action, "arguments": arguments or {"state": "On"}}
    request = resource("ConfigMap", "bmc-command-request", root)
    request.update(immutable=True, data={"command": json.dumps(payload)})
    return api, request, payload


def rewrite(request, payload):
    if payload["action"] == "insert" and "mediaToken" in payload["arguments"]:
        request["metadata"]["name"] = "bmc-command-" + payload["arguments"]["mediaToken"]
    request["data"]["command"] = json.dumps(payload)


def test_power_request_binds_live_actor_namespace_root_and_vm():
    from helpers.bmc_command_requests import prepare

    api, request, _ = case()
    prepared = prepare(api, request)
    assert prepared["command"]["uid"] == "bmc-command-request-uid"
    assert prepared["command"]["namespaceUid"] == "ns-uid"
    assert prepared["root"]["metadata"]["uid"] == "project-uid"
    assert prepared["vm"]["metadata"]["uid"] == "troshka-vm-12345678-uid"
    assert prepared["arguments"] == {"state": "On"}
    assert prepared["proxyUrl"] == "http://10.1.2.3:8000/vmedia/download/system"
    assert not api.calls


@pytest.mark.parametrize("field", ["root", "vm", "actor"])
def test_replaced_identities_are_rejected(field):
    from helpers.bmc_command_requests import prepare

    api, request, payload = case()
    payload[field]["uid"] = "replacement"
    rewrite(request, payload)
    with pytest.raises(power.ManagedPowerError):
        prepare(api, request)
    assert not api.calls


@pytest.mark.parametrize("field", ["SUSHY_ROOT_NAME", "SUSHY_ROOT_UID", "SUSHY_NAMESPACE_UID"])
def test_actor_must_be_configured_for_exact_request_scope(field):
    from helpers.bmc_command_requests import prepare

    api, request, _ = case()
    env = api.values["Pod", "bmc-pod"]["spec"]["containers"][0]["env"]
    next(e for e in env if e["name"] == field)["value"] = "old-identity"
    with pytest.raises(power.ManagedPowerError, match="bmc_request_invalid"):
        prepare(api, request)
    assert not api.calls


@pytest.mark.parametrize("change", ["mutable", "namespace", "owner", "disabled_vm", "actor_sa", "actor_map", "extra_field"])
def test_invalid_authority_is_rejected_before_admission(change):
    from helpers.bmc_command_requests import prepare

    api, request, payload = case()
    if change == "mutable":
        request["immutable"] = False
    elif change == "namespace":
        payload["namespaceUid"] = "replacement"
    elif change == "owner":
        request["metadata"]["ownerReferences"][0]["uid"] = "other-root"
    elif change == "disabled_vm":
        api.values["TroshkaVM", "child"]["spec"]["bmcEnabled"] = False
    elif change == "actor_sa":
        api.values["Pod", "bmc-pod"]["spec"]["serviceAccountName"] = "other"
    elif change == "actor_map":
        api.values["Pod", "bmc-pod"]["spec"]["containers"][0]["env"][1]["value"] = '{}'
    else:
        payload["patch"] = {"arbitrary": "kubernetes mutation"}
    rewrite(request, payload)
    with pytest.raises(power.ManagedPowerError):
        prepare(api, request)
    assert not api.calls


@pytest.mark.parametrize("action,arguments", [
    ("power", {"state": "EraseEverything"}),
    ("power", {"state": "On", "patch": {}}),
    ("boot", {"device": "Cd", "enabled": "unknown"}),
    ("insert", {"url": "http://unverified.invalid"}),
    ("eject", {"name": "unrelated-disk"}),
    ("patch", {}),
])
def test_actions_cannot_supply_arbitrary_mutations_or_proxy_urls(action, arguments):
    from helpers.bmc_command_requests import prepare

    api, request, payload = case()
    payload.update(action=action, arguments=arguments)
    rewrite(request, payload)
    with pytest.raises(power.ManagedPowerError):
        prepare(api, request)


def test_request_size_is_bounded_before_parsing():
    from helpers.bmc_command_requests import prepare

    api, request, _ = case()
    request["data"]["command"] = " " * (16 * 1024 + 1)
    with pytest.raises(power.ManagedPowerError):
        prepare(api, request)


def test_media_proxy_uses_unique_token_bound_to_live_actor():
    from helpers.bmc_command_requests import prepare
    from helpers.bmc_media_bootstrap import name

    api, request, payload = case("insert", {"mediaToken": "a" * 32, "mediaCiphertext": "x" * 100})
    rewrite(request, payload)
    prepared = prepare(api, request)
    assert prepared["proxyUrl"] == "http://" + name(prepared["root"]) + ".ns.svc:8000/vmedia/download/" + "a" * 32


@pytest.mark.parametrize("change", ["uid", "owner", "selector", "port", "unready"])
def test_media_service_replacement_or_route_change_is_rejected(change):
    from helpers.bmc_command_requests import prepare

    api, request, payload = case("insert", {"mediaToken": "a" * 32, "mediaCiphertext": "x" * 100})
    rewrite(request, payload)
    service = next(v for (kind, _), v in api.values.items() if kind == "Service")
    if change == "uid":
        service["metadata"]["uid"] = "replacement"
    elif change == "owner":
        service["metadata"]["ownerReferences"][0]["uid"] = "replacement"
    elif change == "selector":
        service["spec"]["selector"] = {"app": "unrelated"}
    elif change == "port":
        service["spec"]["ports"][0]["targetPort"] = 8080
    else:
        service["spec"]["publishNotReadyAddresses"] = True
    with pytest.raises(power.ManagedPowerError):
        prepare(api, request)
