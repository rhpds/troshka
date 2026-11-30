"""Cluster-scoped recovery reads must use the real Kubernetes transport shape."""

from unittest.mock import Mock

import pytest

from app.services.native_deployment_origin import AccountingUnavailable
from app.services.native_namespace_client import NamespaceClient


def test_node_observation_uses_cluster_path(monkeypatch):
    api = NamespaceClient(None)
    node = {"metadata": {"name": "node", "uid": "uid"}}
    path = Mock(
        return_value={
            "kind": "NodeList",
            "metadata": {"resourceVersion": "10"},
            "items": [node],
        }
    )
    monkeypatch.setattr(api, "path", path)
    assert api.nodes() == [node]
    path.assert_called_once_with("/api/v1/nodes", [("limit", "1000")])


@pytest.mark.parametrize(
    "page",
    [
        {
            "kind": "NodeList",
            "metadata": {"resourceVersion": "10", "continue": "next"},
            "items": [{}],
        },
        {"kind": "NodeList", "metadata": {"resourceVersion": "10"}, "items": []},
        {"kind": "PodList", "metadata": {"resourceVersion": "10"}, "items": [{}]},
    ],
)
def test_incomplete_node_observation_is_rejected(monkeypatch, page):
    api = NamespaceClient(None)
    monkeypatch.setattr(api, "path", Mock(return_value=page))
    with pytest.raises(AccountingUnavailable):
        api.nodes()
