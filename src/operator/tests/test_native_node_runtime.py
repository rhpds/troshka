"""The runtime probe must never widen its credentials or transport authority."""

from unittest.mock import Mock

import pytest

from helpers import native_node_runtime as runtime
from helpers.managed_power import ManagedPowerError


@pytest.fixture
def probe(monkeypatch):
    api = Mock()
    api.get.return_value = {"data": {"ca-bundle.crt": "serving-ca"}}
    context = Mock()
    create = Mock(return_value=context)
    monkeypatch.setattr(runtime.ssl, "create_default_context", create)
    pool = Mock()
    factory = Mock(return_value=pool)
    monkeypatch.setattr(runtime.urllib3, "PoolManager", factory)
    monkeypatch.setattr(runtime.Path, "read_text", lambda _: "test-token\n")
    reader = runtime.RuntimeReader(api)
    create.assert_called_once_with(cadata="serving-ca")
    factory.assert_called_once_with(ssl_context=context, cert_reqs="CERT_REQUIRED")
    response = pool.request.return_value
    response.status = 200
    response.read1.side_effect = [b'{"kind":"PodList","items":[]}', b'']
    return reader, pool, response


def test_probe_verifies_tls_and_disables_redirects_and_retries(probe):
    reader, pool, response = probe
    assert reader({"status": {"addresses": [{"type": "InternalIP", "address": "10.0.0.2"}]}})["kind"] == "PodList"
    args, kwargs = pool.request.call_args
    assert args == ("GET", "https://10.0.0.2:10250/runningpods/")
    assert kwargs["redirect"] is False and kwargs["retries"] is False
    assert kwargs["preload_content"] is False
    response.close.assert_called_once()
    reader.close()
    pool.clear.assert_called_once()


@pytest.mark.parametrize("failure", ["denied", "redirect", "oversize", "deadline", "loopback"])
def test_probe_fails_closed(probe, failure):
    reader, _, response = probe
    address = "10.0.0.2"
    if failure == "denied": response.status = 403
    if failure == "redirect": response.status = 302
    if failure == "oversize": response.read1.side_effect = [b"x" * (4 * 1024 * 1024 + 1)]
    if failure == "deadline": reader.deadline = 0
    if failure == "loopback": address = "127.0.0.1"
    with pytest.raises(ManagedPowerError):
        reader({"status": {"addresses": [{"type": "InternalIP", "address": address}]}})
    if failure in {"denied", "redirect", "oversize"}:
        response.close.assert_called_once()
