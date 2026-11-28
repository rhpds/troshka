"""Small, allowlisted BMC actions; every workload write uses the retained session."""

import json
from copy import deepcopy

from helpers import managed_power as power

BOOT = "troshka.redhat.com/bmc-boot-override"
MEDIA = "troshka.redhat.com/bmc-media"
CREATION = "troshka.redhat.com/bmc-media-command"


def _vm(session, prepared):
    expected = prepared["vm"]["metadata"]
    vm = session.api.get("VirtualMachine", session.namespace, expected["name"])
    power.require(vm["metadata"]["uid"] == expected["uid"], "bmc_vm_replaced")
    return vm


def _delete_vmi(session, vm):
    vmi = session.api.find("VirtualMachineInstance", session.namespace, vm["metadata"]["name"])
    if vmi is None:
        return
    refs = vmi["metadata"].get("ownerReferences", [])
    power.require(len(refs) == 1 and refs[0].get("kind") == "VirtualMachine"
                  and refs[0].get("uid") == vm["metadata"]["uid"], "bmc_vmi_owner_changed")
    if vmi["metadata"].get("deletionTimestamp"):
        return  # The controller already accepted removal of this exact instance.
    try:
        session.delete(vmi)
    except power.ManagedAPIConflict:
        # The rejected DELETE stays recorded. Observe accepted removal without
        # retrying a mutation; another UID or an unchanged instance is not proof.
        power.require(_removal_observed(session, vmi), "bmc_vmi_removal_unconfirmed")


def _removal_observed(session, vmi):
    try:
        current = session.api.find("VirtualMachineInstance", session.namespace, vmi["metadata"]["name"])
        return current is None or (
            current["metadata"]["uid"] == vmi["metadata"]["uid"]
            and current["metadata"].get("ownerReferences") == vmi["metadata"].get("ownerReferences")
            and bool(current["metadata"].get("deletionTimestamp"))
        )
    except Exception:  # noqa: BLE001 -- an unavailable observation never establishes removal
        return False


def _template(vm):
    template = deepcopy(vm["spec"]["template"])
    annotations = template.setdefault("metadata", {}).setdefault("annotations", {})
    devices = template["spec"]["domain"]["devices"]
    return template, annotations, devices


def _orders(devices):
    return {kind: {v["name"]: v.get("bootOrder") for v in devices.get(kind, [])}
            for kind in ("disks", "interfaces")}


def _restore(devices, original):
    for kind in ("disks", "interfaces"):
        for item in devices.get(kind, []):
            item.pop("bootOrder", None)
            order = original.get(kind, {}).get(item["name"])
            if order is not None:
                item["bootOrder"] = order


def _boot_orders(devices, target):
    disks, interfaces = devices.get("disks", []), devices.get("interfaces", [])
    for item in [*disks, *interfaces]:
        item.pop("bootOrder", None)
    if target == "Pxe":
        ordered = [*interfaces, *disks]
    elif target == "Cd":
        # Preserve the existing emulator's disk-first install/reboot behavior.
        ordered = [d for d in disks if "disk" in d] + [d for d in disks if "cdrom" in d]
    else:
        ordered = [d for d in disks if "disk" in d]
    for order, item in enumerate(ordered, 1):
        item["bootOrder"] = order


def _boot(session, prepared):
    vm = _vm(session, prepared)
    template, annotations, devices = _template(vm)
    args = prepared["arguments"]
    previous = json.loads(annotations.get(BOOT, "{}"))
    original = previous.get("original") or _orders(devices)
    if args["enabled"] == "Disabled":
        _restore(devices, original)
        annotations.pop(BOOT, None)
    else:
        _boot_orders(devices, args["device"])
        annotations[BOOT] = json.dumps({**args, "original": original}, sort_keys=True)
    vm = session.patch(vm, [{"op": "add", "path": "/spec/template", "value": template}])
    _delete_vmi(session, vm)


def _restore_once(session, prepared):
    vm = _vm(session, prepared)
    template, annotations, devices = _template(vm)
    saved = json.loads(annotations.get(BOOT, "{}"))
    if saved.get("enabled") != "Once":
        return
    _restore(devices, saved["original"])
    annotations.pop(BOOT)
    session.patch(vm, [{"op": "add", "path": "/spec/template", "value": template}])


def _power(session, prepared):
    state = prepared["arguments"]["state"]
    vm = _vm(session, prepared)
    if state == "ForceRestart":
        _delete_vmi(session, vm)
    running = state in {"On", "ForceOn", "ForceRestart"}
    field = "runStrategy" if "runStrategy" in vm["spec"] else "running"
    desired = ("Always" if running else "Halted") if field == "runStrategy" else running
    session.patch(vm, [{"op": "add", "path": "/spec/" + field, "value": desired}])
    if state in {"ForceOff", "GracefulShutdown"}:
        _delete_vmi(session, vm)
    _restore_once(session, prepared)


def _media_proof(session, vm, dv):
    from helpers.bmc_media_evidence import verify_creation

    verify_creation(session.api, session.authority, session.root, session.command["namespaceUid"], vm, dv)


def _media_candidates(session, vm):
    volumes = vm["spec"]["template"]["spec"].get("volumes", [])
    attached = [v for v in volumes if v.get("name") == "vmedia-cd"]
    power.require(len(attached) <= 1, "bmc_media_ambiguous")
    names = {v["dataVolume"]["name"] for v in attached}
    rows = session.api.rows("DataVolume", session.namespace)
    selected = [v for v in rows if v["metadata"]["name"] in names
                or v["metadata"].get("labels", {}).get(MEDIA) == vm["metadata"]["uid"]]
    power.require(names <= {v["metadata"]["name"] for v in selected}, "bmc_media_identity_unresolved")
    for dv in selected:
        _media_proof(session, vm, dv)
    return selected


def _eject(session, prepared):
    vm = _vm(session, prepared)
    candidates = _media_candidates(session, vm)  # Validate all before detaching.
    template, annotations, devices = _template(vm)
    volumes = template["spec"].get("volumes", [])
    disks = devices.get("disks", [])
    changed = any(v.get("name") == "vmedia-cd" for v in [*volumes, *disks])
    if changed:
        template["spec"]["volumes"] = [v for v in volumes if v.get("name") != "vmedia-cd"]
        devices["disks"] = [d for d in disks if d.get("name") != "vmedia-cd"]
        annotations.pop(BOOT, None)
        vm = session.patch(vm, [{"op": "add", "path": "/spec/template", "value": template}])
        _delete_vmi(session, vm)
    for dv in candidates:
        session.delete(dv)
    return {"dvName": ""}


def _insert(session, prepared):
    _eject(session, prepared)
    vm = _vm(session, prepared)
    name = vm["metadata"]["name"] + "-vmedia-" + power.digest(session.command["uid"])[:12]
    pvc = {"accessModes": ["ReadWriteOnce"], "volumeMode": "Filesystem", "resources": {"requests": {"storage": "5Gi"}}}
    if prepared["storageClass"]:
        pvc["storageClassName"] = prepared["storageClass"]
    dv = {"apiVersion": "cdi.kubevirt.io/v1beta1", "kind": "DataVolume", "metadata": {
        "name": name, "namespace": session.namespace, "labels": {MEDIA: vm["metadata"]["uid"]},
        "annotations": {CREATION: json.dumps(session.command, sort_keys=True)},
        "ownerReferences": [{"apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine",
                             "name": vm["metadata"]["name"], "uid": vm["metadata"]["uid"], "controller": True}],
    }, "spec": {"source": {"http": {"url": prepared["proxyUrl"]}}, "pvc": pvc}}
    created = session.create(dv)
    current = session.api.get("DataVolume", session.namespace, name)
    power.require(current["metadata"]["uid"] == created["metadata"]["uid"], "bmc_media_replaced")
    vm = _vm(session, prepared)
    template, _, devices = _template(vm)
    template["spec"].setdefault("volumes", []).append({"name": "vmedia-cd", "dataVolume": {"name": name}})
    devices.setdefault("disks", []).append({"name": "vmedia-cd", "cdrom": {"bus": "sata"}})
    session.patch(vm, [{"op": "add", "path": "/spec/template", "value": template}])
    return {"dvName": name}


def perform(session, prepared):
    actions = {"power": _power, "boot": _boot, "insert": _insert, "eject": _eject}
    power.require(prepared["action"] in actions, "bmc_action_unsupported")
    return actions[prepared["action"]](session, prepared)
