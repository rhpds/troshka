"""Restart support remains cleanup-only and requires exact sealed identities."""

import base64
import hashlib
import json
from copy import deepcopy

import pytest
from helpers import managed_power as power
from helpers import native_custody as custody
from helpers.bmc import build_bmc_deployment
from helpers.bmc_media_bootstrap import manifest

from tests.test_managed_power import FakeAPI, resource
from tests.test_native_custody import attest


def case():
    root = resource("TroshkaProject", "project", spec={"topology": {"nodes": []}})
    vm = resource("TroshkaVM", "vm", root, {"vmId": "12345678", "bmcEnabled": True, "bmcIp": "10.0.0.5"})
    network = resource("TroshkaNetwork", "bmc-net", root, {"networkType": "bmc"}, {"nadName": "bmc-nad"})
    secret, service = [manifest(root, kind) for kind in ("Secret", "Service")]
    for value in (secret, service):
        value["metadata"].update(uid=value["kind"] + "-uid", resourceVersion="1", generation=1)
    fingerprint = hashlib.sha256(base64.b64decode(secret["data"]["key"])).hexdigest()
    media = {"name": secret["metadata"]["name"], "secretUid": "Secret-uid", "serviceUid": "Service-uid", "keySha256": fingerprint}
    deployment = build_bmc_deployment("ns", "ns", [{"vmId": "12345678", "bmcIp": "10.0.0.5"}], "bmc-nad", {},
        command_identity={"rootName": "project", "rootUid": "project-uid", "namespaceUid": "ns-uid", "media": media})
    deployment["metadata"].update(uid="bmc-uid", resourceVersion="1", generation=1)
    values = [root, vm, network, secret, service, deployment]
    attest(root, values[1:])
    return root, secret, service, deployment, {v["metadata"]["uid"]: v for v in values}


def test_restart_deployment_and_support_match_sealed_custody_without_secret_values():
    root, secret, service, deployment, by_uid = case()
    assert custody.bmc_shape(deployment, root, by_uid)
    for value in (secret, service):
        assert power.cleanup_bootstrap(value, by_uid) == {"custody": custody.identity(value)}
        assert base64.b64decode(secret["data"]["key"]).decode() not in str(custody.identity(value))


@pytest.mark.parametrize("change", ["key", "owner", "service_uid", "selector", "port", "extra_secret_key"])
def test_changed_support_is_rejected_even_if_resource_names_match(change):
    root, secret, service, deployment, by_uid = case()
    if change == "key":
        secret["data"]["key"] = base64.b64encode(base64.urlsafe_b64encode(b"x" * 32)).decode()
    elif change == "owner":
        secret["metadata"]["ownerReferences"][0]["uid"] = "other-root"
    elif change == "service_uid":
        service["metadata"]["uid"] = "replacement"
    elif change == "selector":
        service["spec"]["selector"] = {"app": "other"}
    elif change == "port":
        service["spec"]["ports"][0]["targetPort"] = 9999
    else:
        secret["data"]["unexpected"] = "value"
    assert not custody.bmc_shape(deployment, root, by_uid)
    assert power.cleanup_bootstrap(secret, by_uid) is None
    assert power.cleanup_bootstrap(service, by_uid) is None


def test_matching_shapes_without_sealed_receipts_are_not_cleanup_grants():
    root, secret, service, _, by_uid = case()
    root["metadata"]["annotations"] = {}
    for value in (secret, service):
        assert power.cleanup_bootstrap(value, by_uid) is None


def test_replaced_secret_with_identical_key_still_fails_sealed_identity():
    root, secret, _, deployment, by_uid = case()
    replacement = deepcopy(secret)
    replacement["metadata"]["uid"] = "replacement"
    by_uid.pop(secret["metadata"]["uid"])
    by_uid["replacement"] = replacement
    assert power.cleanup_bootstrap(replacement, by_uid) is None
    assert not custody.bmc_shape(deployment, root, by_uid)


def test_custody_inventory_includes_media_service_for_deployment_validation():
    root, _, service, _, by_uid = case()
    _, indexed = power.inventory(FakeAPI(list(by_uid.values())), root)
    assert service["metadata"]["uid"] in indexed


def test_custody_inventory_leaves_other_services_for_managed_support_inventory():
    root, _, _, _, by_uid = case()
    other = resource("Service", "managed-vnc", root)
    api = FakeAPI([*by_uid.values(), other])
    _, indexed = power.inventory(api, root)
    assert other["metadata"]["uid"] not in indexed


def request_case(action="insert", arguments=None):
    root, _, _, _, by_uid = case()
    child = by_uid["vm-uid"]
    vm = resource("VirtualMachine", "troshka-vm-12345678", child)
    by_uid[vm["metadata"]["uid"]] = vm
    payload = {"version": 1, "namespaceUid": "ns-uid", "root": {"name": "project", "uid": "project-uid"},
               "vm": {"name": "troshka-vm-12345678", "uid": vm["metadata"]["uid"]},
               "actor": {"name": "former-bmc-pod", "uid": "former-pod-uid", "system": "troshka-vm-12345678"},
               "action": action, "arguments": arguments if arguments is not None else {"mediaToken": "a" * 32, "mediaCiphertext": "x" * 100}}
    request = resource("ConfigMap", "bmc-command-" + "a" * 32)
    request["metadata"]["ownerReferences"] = [{"apiVersion": root["apiVersion"], "kind": root["kind"],
                                                 "name": root["metadata"]["name"], "uid": root["metadata"]["uid"]}]
    request["metadata"]["labels"] = {"troshka.redhat.com/bmc-command-request": "v1"}
    request.update(immutable=True, data={"command": json.dumps(payload)})
    by_uid[request["metadata"]["uid"]] = request
    attest(root, [v for v in by_uid.values() if v is not root])
    return root, request, payload, by_uid


@pytest.mark.parametrize("action,args", [("insert", None), ("power", {"state": "On"}), ("boot", {"device": "Pxe", "enabled": "Once"}), ("eject", {})])
def test_sealed_command_request_recognized_after_actor_pod_replacement(action, args):
    _, request, _, by_uid = request_case(action, args)
    assert power.cleanup_bootstrap(request, by_uid) == {"custody": custody.identity(request)}


def test_request_from_canonical_system_survives_later_uuid_discovery():
    root, request, _, by_uid = request_case()
    domain = "281c12f9-32cb-4f37-a053-db2411e8c522"
    by_uid["vm-uid"]["status"]["domainUuid"] = domain
    env = by_uid["bmc-uid"]["spec"]["template"]["spec"]["containers"][0]["env"]
    next(e for e in env if e["name"] == "SUSHY_VM_MAP")["value"] = json.dumps({domain: "troshka-vm-12345678"})
    next(e for e in env if e["name"] == "SUSHY_SYSTEM_IPS")["value"] = json.dumps({domain: "10.0.0.5"})
    attest(root, [v for v in by_uid.values() if v is not root])
    assert power.cleanup_bootstrap(request, by_uid) == {"custody": custody.identity(request)}


@pytest.mark.parametrize("change", ["namespace", "root", "vm", "system", "action", "plaintext", "mutable"])
def test_command_request_with_invalid_scope_is_not_a_custody_grant(change):
    root, request, payload, by_uid = request_case()
    if change == "namespace":
        payload["namespaceUid"] = "replacement"
    elif change in {"root", "vm"}:
        payload[change]["uid"] = "replacement"
    elif change == "system":
        payload["actor"]["system"] = "unrelated"
    elif change == "action":
        payload["action"] = "patch-anything"
    elif change == "plaintext":
        payload["arguments"] = {"mediaToken": "a" * 32, "url": "https://private.invalid/secret"}
    else:
        request["immutable"] = False
    request["data"]["command"] = json.dumps(payload)
    # A new seal cannot legitimize an unsupported shape or foreign target.
    attest(root, [v for v in by_uid.values() if v is not root])
    assert power.cleanup_bootstrap(request, by_uid) is None
