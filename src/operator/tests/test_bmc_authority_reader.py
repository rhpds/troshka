"""Read-only evidence uses independent cluster and namespace pins."""

import pytest
from helpers import managed_power as power

from tests.test_bmc_media_evidence import case
from tests.test_managed_power import resource
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def reader_case():
    from helpers.bmc_authority_reader import Reader

    api, _, root, vm, dv = case()
    api.values["Namespace", "kube-system"] = resource("Namespace", "kube-system")
    reader = Reader(api, "kube-system-uid", "operators", "operators-uid", "ns")
    return api, reader, root, vm, dv


def test_read_only_authority_can_verify_creation_without_exposing_mutations():
    from helpers.bmc_media_evidence import verify_creation

    api, reader, root, vm, dv = reader_case()
    assert not any(hasattr(reader, name) for name in ("admit", "write", "release", "_create", "_patch"))
    reader.assert_drained()
    assert verify_creation(api, reader, root, "ns-uid", vm, dv)["rootUid"] == "project-uid"


@pytest.mark.parametrize("namespace", ["kube-system", "operators"])
def test_replacing_pinned_cluster_or_authority_namespace_rejects_reads(namespace):
    from helpers.bmc_media_evidence import verify_creation

    api, reader, root, vm, dv = reader_case()
    api.values["Namespace", namespace]["metadata"]["uid"] = "replacement"
    with pytest.raises(power.ManagedPowerError):
        verify_creation(api, reader, root, "ns-uid", vm, dv)
