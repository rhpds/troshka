"""A fresh BMC process recovers only encrypted, identity-bound media sources."""

import hashlib
import json
from copy import deepcopy

import pytest
from cryptography.fernet import Fernet

from tests.test_bmc_command_client import client_module, configured


def scope():
    return {"namespaceUid": "namespace-uid", "rootUid": "root-uid",
            "vmName": "vm", "vmUid": "vm-uid", "system": "system", "token": "a" * 32}


def codec(key=None):
    module = client_module()
    key = key or Fernet.generate_key().decode()
    return module, key, module.MediaCipher(key, hashlib.sha256(key.encode()).hexdigest())


def test_fresh_process_recovers_source_without_plaintext_in_request():
    _, key, original = codec()
    url = "https://images.example/boot.iso?signature=private-download-credential"
    encrypted = original.seal(scope(), url)
    assert url not in encrypted
    assert "private-download-credential" not in encrypted
    _, _, replacement = codec(key)
    assert replacement.open(scope(), encrypted) == url


@pytest.mark.parametrize("field", list(scope()))
def test_encrypted_source_cannot_cross_identity_boundaries(field):
    module, _, cipher = codec()
    encrypted = cipher.seal(scope(), "https://images.example/boot.iso")
    changed = {**scope(), field: "b" * 32 if field == "token" else "replacement"}
    with pytest.raises(module.CommandError, match="media_source_invalid"):
        cipher.open(changed, encrypted)


def test_replaced_key_fails_closed_without_exposing_key():
    module, key, _ = codec()
    with pytest.raises(module.CommandError, match="media_key_invalid") as error:
        module.MediaCipher(Fernet.generate_key().decode(), hashlib.sha256(key.encode()).hexdigest())
    assert key not in str(error.value)


@pytest.mark.parametrize("url", ["", "file:///etc/passwd", "ftp://host/image", "https://", "https://host/\nsecret", "https://host/" + "x" * 8192])
def test_unusable_or_oversized_source_is_rejected_before_persistence(url):
    module, _, cipher = codec()
    with pytest.raises(module.CommandError, match="media_source_invalid"):
        cipher.seal(scope(), url)


def test_tampered_ciphertext_never_returns_source_or_credentials():
    module, _, cipher = codec()
    encrypted = cipher.seal(scope(), "https://images.example/private")
    damaged = encrypted[:40] + ("A" if encrypted[40] != "A" else "B") + encrypted[41:]
    with pytest.raises(module.CommandError, match="media_source_invalid") as error:
        cipher.open(scope(), damaged)
    assert "images.example" not in str(error.value)


def test_authenticated_but_malformed_payload_is_rejected():
    module, key, cipher = codec()
    payload = {"version": 1, "scope": deepcopy(scope()), "url": "file:///etc/passwd"}
    encrypted = Fernet(key).encrypt(json.dumps(payload).encode()).decode()
    with pytest.raises(module.CommandError, match="media_source_invalid"):
        cipher.open(scope(), encrypted)


def recovery_case(monkeypatch):
    """Persist an actual command body; replace the client and its pod identity."""
    api, core, module, original, vm = configured(monkeypatch)
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("SUSHY_MEDIA_KEY", key)
    monkeypatch.setenv("SUSHY_MEDIA_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    arguments = original.media_arguments("a" * 32, "system", vm, "https://images.example/private.iso")
    # This test exercises transport durability without dispatching an import.
    core.create_namespaced_config_map = lambda namespace, body, **_: persist(api, body)
    original._wait = lambda *args: {"dvName": "media"}
    original.submit("system", vm, "insert", arguments)
    replacement = module.CommandClient(core, "ns", "ns-uid", "project", "project-uid", "new-pod", "new-pod-uid")
    return api, module, replacement, vm


def persist(api, body):
    value = deepcopy(body)
    value["metadata"].update(uid="request-uid", resourceVersion="1")
    api.values["ConfigMap", value["metadata"]["name"]] = value
    return deepcopy(value)


def test_replacement_client_recovers_original_request_without_resubmission(monkeypatch):
    api, _, replacement, vm = recovery_case(monkeypatch)
    state = replacement.media_source("a" * 32, lambda system: vm)
    assert state == {"url": "https://images.example/private.iso", "system": "system", "requestUid": "request-uid",
                     "vm": {"name": vm["metadata"]["name"], "uid": vm["metadata"]["uid"]}}
    assert len([key for key in api.values if key[0] == "ConfigMap" and key[1].startswith("bmc-command-")]) == 1


@pytest.mark.parametrize("change", ["vm", "root", "namespace", "mutable", "token", "name", "ciphertext"])
def test_recovery_rejects_replaced_or_tampered_source(monkeypatch, change):
    api, module, replacement, vm = recovery_case(monkeypatch)
    request = api.values["ConfigMap", "bmc-command-" + "a" * 32]
    payload = json.loads(request["data"]["command"])
    if change == "vm":
        vm["metadata"]["uid"] = "replacement"
    elif change == "root":
        request["metadata"]["ownerReferences"][0]["uid"] = "replacement"
    elif change == "namespace":
        payload["namespaceUid"] = "replacement"
    elif change == "mutable":
        request["immutable"] = False
    elif change == "token":
        payload["arguments"]["mediaToken"] = "b" * 32
    elif change == "name":
        request["metadata"]["name"] = "unrelated"
    else:
        payload["arguments"]["mediaCiphertext"] = "invalid"
    request["data"]["command"] = json.dumps(payload)
    with pytest.raises(module.CommandError, match="media_source_invalid"):
        replacement.media_source("a" * 32, lambda system: vm)
