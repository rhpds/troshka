"""Command routing and its restricted permissions must be selected together."""

from copy import deepcopy

import pytest
from helpers import bmc
from helpers import managed_power as power


def test_command_deployment_pins_root_namespace_and_downward_pod_identity():
    identity = {"rootName": "root", "rootUid": "root-uid", "namespaceUid": "ns-uid"}
    deployment = bmc.build_bmc_deployment("project", "ns", [], "bmc-nad", {}, command_identity=identity)
    env = {e["name"]: e for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["SUSHY_COMMANDS_ENABLED"]["value"] == "true"
    assert env["SUSHY_ROOT_UID"]["value"] == "root-uid"
    assert env["SUSHY_NAMESPACE_UID"]["value"] == "ns-uid"
    assert env["POD_UID"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.uid"
    assert env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"


def test_command_permissions_have_no_direct_workload_mutations():
    rules = bmc.bmc_role_rules(commands=True)
    for rule in rules:
        if rule["resources"] == ["configmaps"]:
            assert rule["verbs"] == ["create", "get"]
        else:
            assert set(rule["verbs"]) <= {"get", "list"}
    assert any(rule["resources"] == ["configmaps"] for rule in rules)
    assert any("patch" in rule["verbs"] for rule in bmc.bmc_role_rules())


def test_existing_deployment_mode_is_preserved(monkeypatch):
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "true")
    legacy = bmc.build_bmc_deployment("project", "ns", [], "bmc-nad", {})
    assert not bmc.command_mode(legacy)
    assert bmc.command_mode(None)
    command = deepcopy(legacy)
    command["spec"]["template"]["spec"]["containers"][0]["env"].append(
        {"name": "SUSHY_COMMANDS_ENABLED", "value": "true"}
    )
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "false")
    assert bmc.command_mode(command)


def test_command_identity_requires_managed_context():
    with pytest.raises(power.ManagedPowerError, match="managed_producer_context_required"):
        bmc.command_identity("ns")


def test_command_media_uses_project_key_projection_and_root_scoped_service_selector():
    identity = {"rootName": "root", "rootUid": "root-uid", "namespaceUid": "ns-uid",
                "media": {"name": "bmc-media-root", "secretUid": "secret-uid", "serviceUid": "service-uid", "keySha256": "a" * 64}}  # pragma: allowlist secret -- synthetic Kubernetes UID
    deployment = bmc.build_bmc_deployment("project", "ns", [], "bmc-nad", {}, command_identity=identity)
    template = deployment["spec"]["template"]
    env = {e["name"]: e for e in template["spec"]["containers"][0]["env"]}
    assert template["metadata"]["labels"]["troshka.redhat.com/bmc-root-uid"] == "root-uid"
    assert deployment["spec"]["selector"]["matchLabels"] == {"app": "troshka-bmc", "troshka-project": "project"}
    assert env["SUSHY_MEDIA_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "bmc-media-root", "key": "key"}}
    assert env["SUSHY_MEDIA_KEY_SHA256"]["value"] == "a" * 64
    assert env["SUSHY_MEDIA_SERVICE_UID"]["value"] == "service-uid"
    assert all("secrets" not in rule["resources"] for rule in bmc.bmc_role_rules(commands=True))


@pytest.mark.parametrize("legacy", [False, True])
def test_existing_role_requires_exact_command_permissions(legacy):
    from unittest.mock import MagicMock, patch

    from handlers.vm import _ensure_bmc_sa_and_rbac
    from kubernetes.client import ApiException

    core, custom, rbac = MagicMock(), MagicMock(), MagicMock()
    custom.get_cluster_custom_object.return_value = {"users": []}
    rbac.create_namespaced_role.side_effect = ApiException(status=409)
    rbac.read_namespaced_role.return_value = {"rules": bmc.bmc_role_rules(not legacy)}
    with patch("handlers.vm.client.RbacAuthorizationV1Api", return_value=rbac):
        if legacy:
            with pytest.raises(power.ManagedPowerError, match="bmc_role_cutover_required"):
                _ensure_bmc_sa_and_rbac("ns", core, custom, commands=True)
            rbac.create_namespaced_role_binding.assert_not_called()
        else:
            _ensure_bmc_sa_and_rbac("ns", core, custom, commands=True)
    rbac.patch_namespaced_role.assert_not_called()
