"""Cleanup shape recognition only; request responses never prove execution."""

import json
import re

from helpers import managed_power as power
from helpers.bmc_command_requests import _arguments, _identity


def _payload(value, root):
    meta = value["metadata"]
    owner = {"apiVersion": root["apiVersion"], "kind": "TroshkaProject",
             "name": root["metadata"]["name"], "uid": root["metadata"]["uid"]}
    power.require(value.get("immutable") is True and value.get("apiVersion") == "v1"
                  and meta.get("ownerReferences") == [owner] and not meta.get("deletionTimestamp")
                  and meta.get("namespace") == root["metadata"]["namespace"]
                  and meta.get("labels", {}).get("troshka.redhat.com/bmc-command-request") == "v1"
                  and re.fullmatch(r"bmc-command-[0-9a-f]{32}", meta["name"])
                  and set(value["data"]) == {"command"} and not value.get("binaryData"), "bmc_request_invalid")
    raw = value["data"]["command"]
    power.require(isinstance(raw, str) and len(raw) <= 16 * 1024, "bmc_request_invalid")
    payload = json.loads(raw)
    power.require(set(payload) == {"version", "namespaceUid", "root", "vm", "actor", "action", "arguments"}
                  and type(payload["version"]) is int and payload["version"] == 1, "bmc_request_invalid")
    _identity(payload["root"], ("name", "uid"))
    _identity(payload["vm"], ("name", "uid"))
    _identity(payload["actor"], ("name", "uid", "system"))
    _arguments(payload["action"], payload["arguments"])
    if payload["action"] == "insert":
        power.require(meta["name"] == "bmc-command-" + payload["arguments"]["mediaToken"], "bmc_request_invalid")
    return payload


def shape(value, root, by_uid, deployment):
    """A missing old actor pod is expected; a foreign or replaced VM is not."""
    try:
        payload = _payload(value, root)
        env = {e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        mapping = json.loads(env["SUSHY_VM_MAP"])
        system, vm_name = payload["actor"]["system"], payload["vm"]["name"]
        # The first BMC Deployment can predate domain UUID discovery. Its exact
        # canonical VM-name alias remains valid for that same retained VM UID.
        mapped = mapping.get(system) == vm_name or (system == vm_name and vm_name in mapping.values())
        power.require(payload["root"] == {"name": root["metadata"]["name"], "uid": root["metadata"]["uid"]}
                      and payload["namespaceUid"] == env["SUSHY_NAMESPACE_UID"]
                      and mapped, "bmc_request_invalid")
        vm = by_uid[payload["vm"]["uid"]]
        power.require(vm["kind"] == "VirtualMachine" and vm["metadata"]["name"] == payload["vm"]["name"]
                      and vm["metadata"]["namespace"] == root["metadata"]["namespace"]
                      and not vm["metadata"].get("deletionTimestamp"), "bmc_request_invalid")
        power.verify_chain(vm, root, by_uid)
        return True
    except (power.ManagedPowerError, KeyError, TypeError, ValueError, AttributeError):
        return False
