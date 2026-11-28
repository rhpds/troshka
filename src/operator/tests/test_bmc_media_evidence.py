"""Recorded creation is necessary evidence, not a storage/deletion grant."""

import json
from copy import deepcopy

import pytest
from helpers import managed_power as power

from tests.test_bmc_command_actions import run, setup
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def case():
    api, request, payload, authority = setup()
    run(api, request, payload, authority, "insert", {"mediaToken": "a" * 32, "mediaCiphertext": "x" * 100})
    root = api.get("TroshkaProject", "ns", "project")
    vm = api.get("VirtualMachine", "ns", "troshka-vm-12345678")
    dv = api.rows("DataVolume", "ns")[0]
    return api, authority, root, vm, dv


def test_creation_reader_returns_exact_command_without_mutating_resources():
    from helpers.bmc_media_evidence import verify_creation

    api, authority, root, vm, dv = case()
    before = deepcopy(api.values)
    identity = verify_creation(api, authority, root, "ns-uid", vm, dv)
    assert identity == json.loads(dv["metadata"]["annotations"]["troshka.redhat.com/bmc-media-command"])
    assert api.values == before
    assert "status" not in dv  # Creation proof does not claim import success.


@pytest.mark.parametrize("change", ["namespace", "root", "vm", "dv", "owner", "name", "command", "authority_scope"])
def test_creation_reader_rejects_identity_substitution(change):
    from helpers.bmc_media_evidence import verify_creation

    api, authority, root, vm, dv = case()
    if change == "namespace":
        api.values["Namespace", "ns"]["metadata"]["uid"] = "replacement"
    elif change == "root":
        root["metadata"]["uid"] = "replacement"
    elif change == "vm":
        vm["metadata"]["uid"] = "replacement"
    elif change == "dv":
        dv["metadata"]["uid"] = "replacement"
    elif change == "owner":
        dv["metadata"]["ownerReferences"] = []
    elif change == "name":
        dv["metadata"]["name"] = "unrelated"
    elif change == "command":
        dv["metadata"]["annotations"]["troshka.redhat.com/bmc-media-command"] = '{}'
    else:
        authority.target = "another-namespace"
    with pytest.raises(power.ManagedPowerError):
        verify_creation(api, authority, root, "ns-uid", vm, dv)


def test_complete_label_cannot_hide_an_unknown_write_in_creation_record():
    from helpers.bmc_media_evidence import verify_creation

    api, authority, root, vm, dv = case()
    identity = json.loads(dv["metadata"]["annotations"]["troshka.redhat.com/bmc-media-command"])
    value, record = authority.read(identity)
    record["steps"].append({"state": "dispatched", "kind": "VirtualMachine", "method": "PATCH"})
    api.values["ConfigMap", value["metadata"]["name"]]["data"]["record"] = json.dumps(record)
    with pytest.raises(power.ManagedPowerError):
        verify_creation(api, authority, root, "ns-uid", vm, dv)


def test_creation_reader_rejects_replaced_authority_namespace():
    from helpers.bmc_media_evidence import verify_creation

    api, authority, root, vm, dv = case()
    api.values["Namespace", authority.namespace]["metadata"]["uid"] = "replacement"
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_namespace_changed"):
        verify_creation(api, authority, root, "ns-uid", vm, dv)


def test_target_namespace_response_annotations_cannot_replace_external_record():
    from helpers.bmc_media_evidence import verify_creation

    api, authority, root, vm, dv = case()
    identity = json.loads(dv["metadata"]["annotations"]["troshka.redhat.com/bmc-media-command"])
    value, _ = authority.read(identity)
    api.values.pop(("ConfigMap", value["metadata"]["name"]))
    dv["metadata"]["annotations"]["troshka.redhat.com/bmc-command-response"] = '{"outcome":{"state":"succeeded"}}'
    with pytest.raises(power.ManagedPowerError):
        verify_creation(api, authority, root, "ns-uid", vm, dv)
