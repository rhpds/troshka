"""Ephemeral runtime objects must not require a signed origin checkpoint.

A checkpoint request pins the exact target identity (UID + resourceVersion +
spec digest). KubeVirt recreates a VirtualMachineInstance with a new UID on every
start/restart, so a request pinned to one VMI can never be acknowledged — it
permanently wedged boot/power commands (observed as ``origin_checkpoint_pending``
on an agent-ISO boot).
"""

from copy import deepcopy

import pytest

from helpers import native_origin_checkpoint as checkpoint

from tests.test_managed_power import resource


class _NoApi:
    def __getattr__(self, name):  # pragma: no cover - only on regression
        raise AssertionError(f"non-custody removal touched the API: {name}")


def _root():
    return resource(
        "TroshkaProject",
        "project",
        spec={"originCheckpoint": {"version": 1, "intentId": "intent", "publicKey": "pk"}},
    )


def test_vmi_removal_skips_the_checkpoint_and_returns_the_target():
    root = _root()
    vm = resource("VirtualMachine", "troshka-vm-1", root)
    vmi = resource("VirtualMachineInstance", "troshka-vm-1", vm)

    live = checkpoint.authorize_remove(
        _NoApi(), root, "ns", vmi, "delete-VirtualMachineInstance"
    )

    # Same object back: the caller still sends a conditional DELETE with the
    # captured UID/resourceVersion, but no acknowledgement is awaited.
    assert live is vmi


def test_custody_kinds_still_require_the_checkpoint():
    assert {"DataVolume", "PersistentVolumeClaim", "VirtualMachine"} <= checkpoint._CUSTODY_KINDS
    assert "VirtualMachineInstance" not in checkpoint._CUSTODY_KINDS


@pytest.mark.parametrize(
    "kind", ["VolumeSnapshot", "Service", "PersistentVolumeClaim", "DataVolume"]
)
def test_only_ephemeral_kinds_skip_validation(kind):
    """A blanket "not in _CUSTODY_KINDS" exemption would also skip snapshots.

    That regressed snapshot retirements in the backend observer tests, so the
    exemption must name the ephemeral kinds explicitly.
    """
    assert checkpoint._EPHEMERAL_KINDS == frozenset({"VirtualMachineInstance", "Pod"})
    assert kind not in checkpoint._EPHEMERAL_KINDS


def test_non_ephemeral_kind_still_validates_the_checkpoint():
    """VolumeSnapshot must not be skipped: the approval path must run (and hold)."""
    root = _root()
    root["spec"]["originCheckpoint"]["publicKey"] = ""
    snapshot = resource("VolumeSnapshot", "snap-1", root)
    with pytest.raises(checkpoint.CheckpointHold):
        checkpoint.authorize_remove(
            _RowsOnly([snapshot], root), root, "ns", snapshot, "delete-VolumeSnapshot"
        )


class _RowsOnly:
    """Minimal API: enough to build a request, never enough to approve one."""

    def __init__(self, rows, root):
        self._rows = rows
        self._root = root

    def rows(self, kind, namespace):
        return [deepcopy(v) for v in self._rows if v["kind"] == kind]

    def get(self, kind, namespace, name):
        if kind == "Namespace":
            return {"kind": "Namespace", "metadata": {"name": namespace, "uid": "ns-uid"}}
        if kind == self._root["kind"] and name == self._root["metadata"]["name"]:
            return deepcopy(self._root)
        for value in self._rows:
            if value["kind"] == kind and value["metadata"]["name"] == name:
                return deepcopy(value)
        raise KeyError(kind, name)


def test_ephemeral_exemption_still_requires_conditional_delete_identity():
    """The exemption returns the object untouched; the caller keeps UID/RV."""
    root = _root()
    vm = resource("VirtualMachine", "troshka-vm-1", root)
    vmi = resource("VirtualMachineInstance", "troshka-vm-1", vm)
    live = checkpoint.authorize_remove(_NoApi(), root, "ns", vmi, "delete-VirtualMachineInstance")
    assert live is vmi
    assert live["metadata"]["uid"] and live["metadata"]["resourceVersion"]
