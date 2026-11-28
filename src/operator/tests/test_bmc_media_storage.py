"""Attached media cannot acquire cleanup eligibility from labels alone."""

import json
from copy import deepcopy

import pytest
from helpers import managed_power as power

from tests.test_bmc_command_actions import run, setup
from tests.test_managed_power import resource
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def storage_case():
    api, request, payload, authority = setup()
    run(api, request, payload, authority, "insert", {"mediaToken": "a" * 32, "mediaCiphertext": "x" * 100})
    request["metadata"]["ownerReferences"][0].pop("controller")
    request["metadata"]["labels"] = {"troshka.redhat.com/bmc-command-request": "v1"}
    api.values["ConfigMap", request["metadata"]["name"]] = request
    root = api.get("TroshkaProject", "ns", "project")
    vm = api.get("VirtualMachine", "ns", "troshka-vm-12345678")
    dv = api.rows("DataVolume", "ns")[0]
    root["metadata"].setdefault("annotations", {})[power.ANNOTATION] = json.dumps({
        "version": 1, "mode": "stopped", "requestId": "cleanup", "allocationGeneration": "1",
        "cleanupCustody": [],
    })
    dv["status"] = {"phase": "Succeeded", "claimName": dv["metadata"]["name"]}
    pvc = resource("PersistentVolumeClaim", dv["metadata"]["name"], dv,
                   spec={**deepcopy(dv["spec"]["pvc"]), "volumeName": "media-pv"}, status={"phase": "Bound"})
    pv = resource("PersistentVolume", "media-pv", spec={"claimRef": {
        k: pvc["metadata"][k] for k in ("name", "namespace", "uid")
    }})
    vm["spec"]["template"]["spec"]["volumes"] = [v for v in vm["spec"]["template"]["spec"]["volumes"]
                                                         if v["name"] == "vmedia-cd"]
    values = [root, vm, dv, pvc, pv]
    for value in values:
        api.values[value["kind"], value["metadata"]["name"]] = deepcopy(value)
    api.bmc_authority = lambda _: authority
    rows = {kind: [] for kind in power.INVENTORY}
    for value in (vm, dv, pvc):
        rows[value["kind"]].append(value)
    by_uid = {v["metadata"]["uid"]: v for v in api.values.values()}
    by_uid.update({v["metadata"]["uid"]: v for v in values})
    return api, root, vm, dv, pvc, rows, by_uid


def test_exact_completed_media_can_pass_storage_profile_without_writes():
    api, _, _, _, _, rows, by_uid = storage_case()
    before = deepcopy(api.values)
    power.verify_storage(rows, by_uid, api, custody=True)
    assert api.values == before


@pytest.mark.parametrize("change", ["pending", "claim", "owner", "pv", "source", "unattached", "resume", "authority"])
def test_incomplete_or_substituted_media_stays_blocked(change):
    api, root, vm, dv, pvc, rows, by_uid = storage_case()
    if change == "pending":
        dv["status"]["phase"] = "ImportInProgress"
    elif change == "claim":
        dv["status"]["claimName"] = "another-claim"
    elif change == "owner":
        pvc["metadata"]["ownerReferences"][0]["uid"] = root["metadata"]["uid"]
    elif change == "pv":
        api.values["PersistentVolume", "media-pv"]["spec"]["claimRef"]["uid"] = "replacement"
    elif change == "source":
        dv["spec"]["source"] = {"blank": {}}
    elif change == "unattached":
        vm["spec"]["template"]["spec"]["volumes"] = []
    elif change == "resume":
        value = json.loads(root["metadata"]["annotations"][power.ANNOTATION])
        value["mode"] = "running"
        root["metadata"]["annotations"][power.ANNOTATION] = json.dumps(value)
    else:
        api.bmc_authority = lambda _: None
    with pytest.raises(power.ManagedPowerError):
        power.verify_storage(rows, by_uid, api, custody=True)


def test_non_custody_media_remains_ineligible():
    api, _, _, _, _, rows, by_uid = storage_case()
    with pytest.raises(power.ManagedPowerError):
        power.verify_storage(rows, by_uid, api)


def test_generic_datavolume_mount_is_still_rejected():
    with pytest.raises(power.ManagedPowerError):
        power.verify_volumes({"volumes": [{"name": "disk", "dataVolume": {"name": "unproven"}}]}, set())


def test_another_vm_cannot_mount_qualified_media():
    api, _, vm, _, _, rows, by_uid = storage_case()
    foreign = deepcopy(vm)
    foreign["metadata"].update(name="other-vm", uid="other-vm-uid")
    rows["VirtualMachine"].append(foreign)
    with pytest.raises(power.ManagedPowerError, match="managed_volume_unsupported"):
        power.verify_storage(rows, by_uid, api, custody=True)


def test_unresolved_command_blocks_otherwise_completed_media():
    api, root, _, _, _, rows, by_uid = storage_case()
    authority = api.bmc_authority(root)
    value = api.values["ConfigMap", authority.registry_name]
    record = json.loads(value["data"]["record"])
    record["active"] = {"uid": "unresolved-command"}
    value["data"]["record"] = json.dumps(record)
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        power.verify_storage(rows, by_uid, api, custody=True)


@pytest.mark.parametrize("kind", ["VirtualMachine", "Pod"])
def test_foreign_direct_pvc_mount_cannot_bypass_media_owner(kind):
    api, root, _, _, pvc, rows, by_uid = storage_case()
    spec = {"volumes": [{"name": "vmedia-cd", "persistentVolumeClaim": {"claimName": pvc["metadata"]["name"]}}]}
    if kind == "VirtualMachine":
        spec = {"template": {"spec": spec}}
    rows[kind].append(resource(kind, "foreign", root, spec=spec))
    with pytest.raises(power.ManagedPowerError, match="bmc_media_mount_owner_changed"):
        power.verify_storage(rows, by_uid, api, custody=True)


def test_exact_launcher_lineage_can_mount_media_claim():
    api, _, vm, _, pvc, rows, by_uid = storage_case()
    vmi = resource("VirtualMachineInstance", vm["metadata"]["name"], vm,
                   spec=deepcopy(vm["spec"]["template"]["spec"]))
    vmi["metadata"]["uid"] = "vmi-uid"
    pod = resource("Pod", "virt-launcher", vmi, spec={"volumes": [
        {"name": "vmedia-cd", "persistentVolumeClaim": {"claimName": pvc["metadata"]["name"]}}
    ]})
    rows["VirtualMachineInstance"].append(vmi)
    rows["Pod"].append(pod)
    power.verify_storage(rows, by_uid, api, custody=True)
