"""Read-only BMC creation evidence; never import, storage, or deletion authority."""

import json

from helpers import managed_power as power
from helpers.bmc_mutation_journal import MutationSession, _validate_command

MEDIA = "troshka.redhat.com/bmc-media"
CREATION = "troshka.redhat.com/bmc-media-command"


def _identity(dv, root, namespace_uid):
    try:
        identity = json.loads(dv["metadata"].get("annotations", {}).get(CREATION, "null"))
        _validate_command(identity)
        power.require(identity["namespaceUid"] == namespace_uid and identity["rootUid"] == root["metadata"]["uid"],
                      "bmc_media_unverified")
        return identity
    except (KeyError, TypeError, ValueError, power.ManagedPowerError):
        raise power.ManagedPowerError("bmc_media_unverified") from None


def _owner(dv, vm, namespace):
    meta, vm_meta = dv["metadata"], vm["metadata"]
    expected = {"apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine", "name": vm_meta["name"],
                "uid": vm_meta["uid"], "controller": True}
    power.require(dv.get("kind") == "DataVolume" and dv.get("apiVersion") == "cdi.kubevirt.io/v1beta1"
                  and vm.get("kind") == "VirtualMachine" and vm.get("apiVersion") == "kubevirt.io/v1"
                  and meta.get("namespace") == vm_meta.get("namespace") == namespace
                  and meta.get("labels", {}).get(MEDIA) == vm_meta["uid"]
                  and meta.get("ownerReferences") == [expected], "bmc_media_unverified")


def _returned_create(record, dv):
    steps = record.get("steps")
    power.require(record.get("state") == "complete" and isinstance(steps, list)
                  and all(isinstance(step, dict) and step.get("state") == "returned" for step in steps),
                  "bmc_media_unverified")
    meta = dv["metadata"]
    creates = [step for step in steps if step.get("method") == "POST" and step.get("kind") == "DataVolume"
               and step.get("name") == meta["name"] and step.get("result", {}).get("uid") == meta["uid"]]
    power.require(len(creates) == 1, "bmc_media_unverified")


def verify_creation(api, authority, root, namespace_uid, vm, dv):
    """Caller supplies the independently pinned authority; no target-side discovery.

    Reads only. The caller must separately establish quiescence, settled import,
    attachment, backing storage, mounts, snapshots, and any deletion permission.
    An eject may call this while its own admitted command is active.
    """
    namespace = root["metadata"]["namespace"]
    power.require(root.get("kind") == "TroshkaProject" and authority.api is api
                  and authority.target == namespace, "bmc_media_unverified")
    observed = api.get("Namespace", None, namespace)
    power.require(observed["metadata"]["uid"] == namespace_uid, "bmc_media_unverified")
    _owner(dv, vm, namespace)
    identity = _identity(dv, root, namespace_uid)
    expected_name = vm["metadata"]["name"] + "-vmedia-" + power.digest(identity["uid"])[:12]
    power.require(dv["metadata"]["name"] == expected_name, "bmc_media_unverified")
    _, record = authority.read(identity)  # Checks the independent authority namespace UID and retained identity.
    _returned_create(record, dv)
    MutationSession(api, root, identity)._target(dv)  # Owner-chain reads only; never dispatches a mutation.
    return identity
