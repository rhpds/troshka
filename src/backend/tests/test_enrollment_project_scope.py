"""Per-project verification must not re-verify sibling roots."""

from types import SimpleNamespace

import pytest


def _pins():
    return SimpleNamespace(
        project_roots=[
            SimpleNamespace(project_id="p1", cluster_key="c", namespace="ns1"),
            SimpleNamespace(project_id="p2", cluster_key="c", namespace="ns2"),
        ],
        provider_clusters=[SimpleNamespace(provider_id="prov", cluster_key="c")],
    )


def _request():
    return SimpleNamespace(
        projects=[
            SimpleNamespace(project_id="p1", provider_id="prov"),
            SimpleNamespace(project_id="p2", provider_id="prov"),
        ]
    )


class _Reader:
    def cluster_identity(self):
        return "c"


def test_verify_roots_scopes_to_one_project(monkeypatch):
    from app.services import kubevirt_storage_enrollment as enrollment

    checked = []
    monkeypatch.setattr(enrollment, "_validate_bootstrap", lambda *a: None)
    monkeypatch.setattr(enrollment, "_verify_cache_roots", lambda *a: None)
    monkeypatch.setattr(
        enrollment,
        "_verify_project",
        lambda kube, root: checked.append(str(root.project_id)),
    )
    monkeypatch.setattr(enrollment, "requested_providers", lambda request: {"prov"})

    enrollment._verify_roots(
        _request(), _pins(), {"prov": _Reader()}, scope_project_id="p1"
    )

    assert checked == ["p1"]


def test_verify_roots_rejects_unknown_scope(monkeypatch):
    from app.services import kubevirt_storage_enrollment as enrollment

    monkeypatch.setattr(enrollment, "_validate_bootstrap", lambda *a: None)
    monkeypatch.setattr(enrollment, "_verify_cache_roots", lambda *a: None)
    monkeypatch.setattr(enrollment, "_verify_project", lambda *a: None)
    monkeypatch.setattr(enrollment, "requested_providers", lambda request: {"prov"})

    with pytest.raises(ValueError, match="scoped project root"):
        enrollment._verify_roots(
            _request(), _pins(), {"prov": _Reader()}, scope_project_id="p9"
        )
