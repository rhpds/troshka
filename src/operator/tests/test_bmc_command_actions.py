"""Real command actions preserve VM disks and use the retained write executor."""

import asyncio
from copy import deepcopy

import pytest
from helpers import managed_power as power
from helpers.bmc_command_authority import Authority
from helpers.bmc_command_requests import prepare
from helpers.bmc_external_executor import execute

from tests.test_bmc_command_requests import case, rewrite
from tests.test_bmc_namespace_hold import finalize
from tests.test_managed_power import resource
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def setup():
    api, request, payload = case()
    api.values["Namespace", "operators"] = resource("Namespace", "operators")
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    vm["spec"] = {"runStrategy": "Halted", "template": {"metadata": {"annotations": {"keep": "value"}}, "spec": {
        "volumes": [{"name": "root", "dataVolume": {"name": "root-disk"}}],
        "domain": {"devices": {"disks": [{"name": "root", "disk": {"bus": "virtio"}, "bootOrder": 1}],
                              "interfaces": [{"name": "net", "bridge": {}, "bootOrder": 2}]}}
    }}}
    finalize(api)
    original = api.request

    def request_api(method, kind, namespace, name=None, body=None, **kwargs):
        if kind == "DataVolume" and method == "POST":
            created = deepcopy(body)
            created["metadata"].update(uid=body["metadata"]["name"] + "-uid", resourceVersion="1")
            api.values[kind, created["metadata"]["name"]] = created
            return deepcopy(created)
        if method == "DELETE" and kind in {"DataVolume", "VirtualMachineInstance"}:
            live = api.values[kind, name]
            assert body["preconditions"] == {k: live["metadata"][k] for k in ("uid", "resourceVersion")}
            api.values.pop((kind, name))
            return {"kind": "Status", "status": "Success"}
        return original(method, kind, namespace, name, body, **kwargs)

    api.request = request_api
    authority = Authority(api, "operators", "operators-uid", "ns")
    return api, request, payload, authority


def run(api, request, payload, authority, action, arguments):
    from helpers.bmc_command_actions import perform

    payload.update(action=action, arguments=arguments)
    rewrite(request, payload)
    prepared = prepare(api, request)

    async def callback(session):
        return perform(session, prepared)

    return asyncio.run(execute(api, prepared["root"], prepared["command"], callback, authority))


@pytest.mark.parametrize("state,want", [("On", "Always"), ("ForceOff", "Halted"), ("ForceRestart", "Always")])
def test_power_actions_preserve_devices_and_conditionally_remove_vmi(state, want):
    api, request, payload, authority = setup()
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    original = deepcopy(vm["spec"]["template"])
    vmi = resource("VirtualMachineInstance", vm["metadata"]["name"], vm)
    api.values["VirtualMachineInstance", vmi["metadata"]["name"]] = vmi
    run(api, request, payload, authority, "power", {"state": state})
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    assert vm["spec"]["runStrategy"] == want
    assert vm["spec"]["template"] == original
    assert (("VirtualMachineInstance", vm["metadata"]["name"]) in api.values) == (state == "On")


def test_boot_once_is_retained_on_vm_and_restored_after_reset():
    api, request, payload, authority = setup()
    run(api, request, payload, authority, "boot", {"device": "Pxe", "enabled": "Once"})
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    devices = vm["spec"]["template"]["spec"]["domain"]["devices"]
    assert devices["interfaces"][0]["bootOrder"] == 1
    assert devices["disks"][0]["bootOrder"] == 2
    assert vm["spec"]["template"]["metadata"]["annotations"]["keep"] == "value"
    request["metadata"]["uid"] = "next-command"
    run(api, request, payload, authority, "power", {"state": "On"})
    devices = api.values["VirtualMachine", "troshka-vm-12345678"]["spec"]["template"]["spec"]["domain"]["devices"]
    assert devices["disks"][0]["bootOrder"] == 1
    assert devices["interfaces"][0]["bootOrder"] == 2


def test_power_off_accepts_controller_already_deleting_the_exact_vmi():
    api, request, payload, authority = setup()
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    vmi = resource("VirtualMachineInstance", vm["metadata"]["name"], vm)
    vmi["metadata"]["uid"] = "vmi-uid"
    vmi["metadata"]["deletionTimestamp"] = "2026-11-28T03:40:27Z"
    api.values["VirtualMachineInstance", vmi["metadata"]["name"]] = vmi
    outcome = run(api, request, payload, authority, "power", {"state": "ForceOff"})
    assert outcome == {"state": "succeeded"}
    assert api.values["VirtualMachine", vm["metadata"]["name"]]["spec"]["runStrategy"] == "Halted"
    assert ("VirtualMachineInstance", vmi["metadata"]["name"]) in api.values
    authority.assert_drained()


@pytest.mark.parametrize("observed", ["deleting", "absent", "replacement", "unchanged", "owner", "unreadable"])
def test_power_off_resolves_known_delete_conflict_only_from_exact_live_state(observed):
    api, request, payload, authority = setup()
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    vmi = resource("VirtualMachineInstance", vm["metadata"]["name"], vm)
    vmi["metadata"]["uid"] = "vmi-uid"
    key = "VirtualMachineInstance", vmi["metadata"]["name"]
    api.values[key] = vmi
    original = api.request
    deletes = []

    def conflict(method, kind, namespace, name=None, body=None, **kwargs):
        if method == "DELETE" and kind == "VirtualMachineInstance":
            deletes.append(name)
            if observed == "absent":
                api.values.pop(key)
            elif observed != "unchanged":
                api.values[key]["metadata"]["deletionTimestamp"] = "2026-11-28T03:40:27Z"
                if observed == "replacement":
                    api.values[key]["metadata"]["uid"] = "replacement"
                if observed == "owner":
                    api.values[key]["metadata"]["ownerReferences"][0]["uid"] = "foreign-owner"
            raise power.ManagedAPIConflict("managed_api_delete_conflict")
        return original(method, kind, namespace, name, body, **kwargs)

    api.request = conflict
    find = api.find

    def read(kind, namespace, name):
        if deletes and observed == "unreadable" and kind == "VirtualMachineInstance":
            raise TimeoutError("follow-up read unavailable")
        return find(kind, namespace, name)

    api.find = read
    if observed in {"replacement", "unchanged", "owner", "unreadable"}:
        with pytest.raises(power.ManagedPowerError):
            run(api, request, payload, authority, "power", {"state": "ForceOff"})
    else:
        assert run(api, request, payload, authority, "power", {"state": "ForceOff"})["state"] == "succeeded"
    assert deletes == [vm["metadata"]["name"]]
    authority.assert_drained()
    identity = {"uid": request["metadata"]["uid"], "namespaceUid": "ns-uid", "rootUid": "project-uid",
                "requestDigest": power.digest(payload)}
    _, record = authority.read(identity)
    assert record["steps"][-1]["result"] == {"status": "Rejected", "code": 409, "uid": "vmi-uid"}


def test_insert_and_eject_preserve_root_disk_and_retained_media_identity():
    api, request, payload, authority = setup()
    outcome = run(api, request, payload, authority, "insert", {"mediaToken": "a" * 32, "mediaCiphertext": "x" * 100})
    dvs = api.rows("DataVolume", "ns")
    assert len(dvs) == 1
    dv = dvs[0]
    service_name = next(name for kind, name in api.values if kind == "Service")
    assert dv["spec"]["source"]["http"]["url"] == f"http://{service_name}.ns.svc:8000/vmedia/download/" + "a" * 32
    assert dv["metadata"]["ownerReferences"][0]["uid"] == "troshka-vm-12345678-uid"
    assert outcome["result"]["dvName"] == dv["metadata"]["name"]
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    assert vm["spec"]["template"]["spec"]["volumes"][0] == {"name": "root", "dataVolume": {"name": "root-disk"}}
    request["metadata"]["uid"] = "eject-command"
    run(api, request, payload, authority, "eject", {})
    assert not api.rows("DataVolume", "ns")
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    assert vm["spec"]["template"]["spec"]["volumes"] == [{"name": "root", "dataVolume": {"name": "root-disk"}}]
    assert vm["spec"]["template"]["spec"]["domain"]["devices"]["disks"] == [{"name": "root", "disk": {"bus": "virtio"}, "bootOrder": 1}]


def test_eject_rejects_media_without_exact_retained_creation_identity():
    api, request, payload, authority = setup()
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    dv = resource("DataVolume", "unverified-media", vm)
    api.values["DataVolume", "unverified-media"] = dv
    vm["spec"]["template"]["spec"]["volumes"].append({"name": "vmedia-cd", "dataVolume": {"name": "unverified-media"}})
    before = deepcopy(vm["spec"])
    with pytest.raises(power.ManagedPowerError, match="bmc_media_unverified"):
        run(api, request, payload, authority, "eject", {})
    assert api.values["VirtualMachine", "troshka-vm-12345678"]["spec"] == before
    assert ("DataVolume", "unverified-media") in api.values
    authority.assert_drained()
    _, record = authority.read(prepare(api, request)["command"])
    assert record["outcome"] == {"state": "rejected", "reason": "bmc_media_unverified"}


def test_eject_rejects_retained_media_owned_by_another_vm_before_detaching():
    api, request, payload, authority = setup()
    run(api, request, payload, authority, "insert", {"mediaToken": "b" * 32, "mediaCiphertext": "x" * 100})
    vm = api.values["VirtualMachine", "troshka-vm-12345678"]
    dv = next(v for (kind, _), v in api.values.items() if kind == "DataVolume")
    other = deepcopy(vm)
    other["metadata"].update(name="other-vm", uid="other-vm-uid")
    api.values["VirtualMachine", "other-vm"] = other
    dv["metadata"]["ownerReferences"][0].update(name="other-vm", uid="other-vm-uid")
    before = deepcopy(vm["spec"])
    request["metadata"]["uid"] = "eject-other-media"
    with pytest.raises(power.ManagedPowerError, match="bmc_media_unverified"):
        run(api, request, payload, authority, "eject", {})
    assert api.values["VirtualMachine", vm["metadata"]["name"]]["spec"] == before
    assert ("DataVolume", dv["metadata"]["name"]) in api.values
