"""Backend custody cannot discover authority from the workload being checked."""

from types import SimpleNamespace

import pytest

from app.schemas.quota import AccountingUnavailable
from app.services import native_managed_power, native_online_enrollment


def test_backend_reader_uses_protected_pins_and_exposes_only_reads(monkeypatch):
    from app.services.native_collection_config import BmcAuthorityProfile

    module = native_managed_power.helpers()

    class Transport:
        def __init__(self, api):
            pass

        def begin_inventory(self):
            pass

        def get(self, kind, namespace, name):
            assert (kind, namespace, name) == ("Namespace", None, "kube-system")
            return {"metadata": {"uid": "cluster-one"}}

    monkeypatch.setattr(module, "PowerClient", Transport)
    monkeypatch.setenv(
        "BMC_COMMAND_AUTHORITY_NAMESPACE_UID", "untrusted-incidental-env"
    )
    profile = BmcAuthorityProfile(
        cluster_key="cluster-one", namespace="operators", namespace_uid="pinned-uid"
    )
    kube = SimpleNamespace(
        api=object(), rbd_reader=SimpleNamespace(bmc_authorities=[profile])
    )
    reader = native_online_enrollment.ReadOnlyManaged(kube)
    authority = reader.bmc_authority({"metadata": {"namespace": "project-ns"}})
    assert authority.target == "project-ns"
    assert authority.cluster_uid == "cluster-one"
    assert authority._authority.namespace_uid == "pinned-uid"
    assert not hasattr(reader, "request") and not hasattr(authority, "admit")


@pytest.mark.parametrize(
    "profiles",
    [[], [dict(cluster_key="other", namespace="operators", namespace_uid="uid")]],
)
def test_missing_or_wrong_cluster_profile_does_not_use_environment(
    monkeypatch, profiles
):
    from app.services.native_collection_config import BmcAuthorityProfile

    module = native_managed_power.helpers()
    transport = SimpleNamespace(
        begin_inventory=lambda: None,
        get=lambda *_: {"metadata": {"uid": "cluster-one"}},
    )
    monkeypatch.setattr(module, "PowerClient", lambda _: transport)
    monkeypatch.setenv("BMC_COMMAND_AUTHORITY_NAMESPACE_UID", "environment-uid")
    kube = SimpleNamespace(
        api=object(),
        rbd_reader=SimpleNamespace(
            bmc_authorities=[BmcAuthorityProfile(**value) for value in profiles]
        ),
    )
    reader = native_online_enrollment.ReadOnlyManaged(kube)
    with pytest.raises(AccountingUnavailable, match="authority"):
        reader.bmc_authority({"metadata": {"namespace": "project-ns"}})


def test_bmc_attachment_classifies_mounted_detached_and_tampered():
    from helpers.bmc_media_storage import _attachment

    assert (
        _attachment([{"name": "vmedia-cd", "dataVolume": {"name": "media"}}], "media")
        == "mounted"
    )
    assert _attachment([{"name": "disk-1"}], "media") == "detached"
    assert (
        _attachment([{"name": "vmedia-cd", "dataVolume": {"name": "other"}}], "media")
        == "tampered"
    )
    assert (
        _attachment(
            [{"name": "x", "persistentVolumeClaim": {"claimName": "media"}}], "media"
        )
        == "tampered"
    )


@pytest.mark.parametrize("case", ["qualified", "unproven", "foreign_vm"])
def test_cleanup_ownership_mount_check_requires_qualified_media(monkeypatch, case):
    from copy import deepcopy

    from app.services import quota_cleanup

    module = native_managed_power.helpers()
    from helpers import bmc_media_storage

    root = {
        "apiVersion": "troshka.redhat.com/v1alpha1",
        "kind": "TroshkaProject",
        "metadata": {"name": "project", "namespace": "ns", "uid": "root"},
    }
    owner = {
        "apiVersion": root["apiVersion"],
        "kind": root["kind"],
        "name": "project",
        "uid": "root",
        "controller": True,
    }
    vm = {
        "apiVersion": "kubevirt.io/v1",
        "kind": "VirtualMachine",
        "metadata": {
            "name": "vm",
            "namespace": "ns",
            "uid": "vm-uid",
            "ownerReferences": [owner],
        },
        "spec": {
            "template": {
                "spec": {
                    "volumes": [{"name": "vmedia-cd", "dataVolume": {"name": "media"}}]
                }
            }
        },
    }
    rows = {kind: [] for kind in module.INVENTORY}
    rows["VirtualMachine"] = [vm]
    if case == "foreign_vm":
        other = deepcopy(vm)
        other["metadata"].update(name="other", uid="other-uid")
        rows["VirtualMachine"].append(other)
    reader = object()
    monkeypatch.setattr(native_online_enrollment, "ReadOnlyManaged", lambda _: reader)
    monkeypatch.setattr(quota_cleanup, "_namespace_rows", lambda *_: rows)

    def qualify(observed, identities, api):
        assert observed is rows and api is reader
        assert identities["root"]["metadata"]["uid"] == "root"
        if case == "unproven":
            raise module.ManagedPowerError("bmc_media_authority_required")
        return {"media": "vm-uid"}, {}

    monkeypatch.setattr(bmc_media_storage, "qualify", qualify)
    kube = SimpleNamespace(projects=lambda _: [root])
    if case == "qualified":
        pins = native_online_enrollment.verify_namespace_ownership(
            kube, SimpleNamespace(namespace="ns"), require_mounts=True
        )
        assert any(pin["uid"] == "vm-uid" for pin in pins)
    else:
        error = (
            "bmc_media_authority_required"
            if case == "unproven"
            else "managed_volume_unsupported"
        )
        with pytest.raises(module.ManagedPowerError, match=error):
            native_online_enrollment.verify_namespace_ownership(
                kube, SimpleNamespace(namespace="ns"), require_mounts=True
            )
