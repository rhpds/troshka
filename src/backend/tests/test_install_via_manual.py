"""``install_via=manual`` must never attach an OCP install monitor.

A hand-run agent install has no ops pod and no bastion-driven ``install.log``, so
a monitor re-attached by ``resume_ops_pod_monitors`` can only poll nothing and
eventually flip a healthy cluster to ``ocp_status=error``.
"""

from unittest.mock import patch

import pytest

from app.services import deploy_service
from app.services.template_loader import (
    is_manual_install,
    ocp_install_via,
    resolve_install_via,
)


def test_manual_is_a_valid_install_via():
    assert resolve_install_via({"install_via": "manual"}) == "manual"
    assert ocp_install_via({"ocpInstallVia": "manual"}) == "manual"


@pytest.mark.parametrize(
    "value,expected",
    [("pod", "pod"), ("bastion", "bastion"), (None, "pod"), ("bogus", "pod")],
)
def test_other_modes_unchanged(value, expected):
    topology = {} if value is None else {"ocpInstallVia": value}
    assert ocp_install_via(topology) == expected


def test_is_manual_install_only_for_manual():
    assert is_manual_install({"ocpInstallVia": "manual"}) is True
    assert is_manual_install({"ocpInstallVia": "bastion"}) is False
    assert is_manual_install({"ocpInstallVia": "pod"}) is False
    assert is_manual_install({}) is False


def test_monitor_stands_down_for_manual_projects():
    """The monitor must exit before it reads anything or touches status."""
    with patch.object(
        deploy_service, "_project_install_is_manual", return_value=True
    ), patch.object(deploy_service, "_release_ops_monitor_lock") as release:
        result = deploy_service._monitor_ops_pod_install(
            "p" * 8, host=object(), clusters=[{"key": "ocp"}]
        )
    assert result == "stopped"
    release.assert_called_once()
