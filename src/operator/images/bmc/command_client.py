"""Submit one immutable operator command; never retry an ambiguous submission."""

import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

LABEL = "troshka.redhat.com/bmc-command-request"
RESPONSE = "troshka.redhat.com/bmc-command-response"


class CommandError(RuntimeError):
    pass


class MediaCipher:
    """Encrypt download sources, never mutation authority, for pod replacement."""

    def __init__(self, key, fingerprint):
        from cryptography.fernet import Fernet

        try:
            if not isinstance(key, str) or hashlib.sha256(key.encode()).hexdigest() != fingerprint:
                raise ValueError
            self._fernet = Fernet(key.encode())
        except (TypeError, ValueError):
            raise CommandError("bmc_media_key_invalid") from None

    @staticmethod
    def _validate(scope, url):
        valid = isinstance(scope, dict) and set(scope) == {
            "namespaceUid", "rootUid", "vmName", "vmUid", "system", "token",
        }
        if not valid or not all(type(v) is str and 0 < len(v) <= 256 for v in scope.values()):
            raise CommandError("bmc_media_source_invalid")
        if not re.fullmatch(r"[0-9a-f]{32}", scope["token"]):
            raise CommandError("bmc_media_source_invalid")
        if not isinstance(url, str) or not 0 < len(url) <= 8192 or any(ord(c) < 32 or ord(c) == 127 for c in url):
            raise CommandError("bmc_media_source_invalid")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise CommandError("bmc_media_source_invalid")

    def seal(self, scope, url):
        try:
            self._validate(scope, url)
            payload = json.dumps({"version": 1, "scope": scope, "url": url}, sort_keys=True, separators=(",", ":"))
            encrypted = self._fernet.encrypt(payload.encode()).decode()
            if len(encrypted) > 14 * 1024:
                raise ValueError
            return encrypted
        except (TypeError, ValueError):
            raise CommandError("bmc_media_source_invalid") from None

    def open(self, scope, encrypted):
        from cryptography.fernet import InvalidToken

        try:
            if not isinstance(encrypted, str) or not 0 < len(encrypted) <= 14 * 1024:
                raise ValueError
            # No TTL: an admitted import can outlive the original BMC process.
            payload = json.loads(self._fernet.decrypt(encrypted.encode()))
            if (not isinstance(payload, dict) or set(payload) != {"version", "scope", "url"}
                    or type(payload["version"]) is not int or payload["version"] != 1
                    or payload["scope"] != scope):
                raise ValueError
            self._validate(scope, payload["url"])
            return payload["url"]
        except (InvalidToken, KeyError, TypeError, ValueError, UnicodeError):
            raise CommandError("bmc_media_source_invalid") from None


class CommandClient:
    def __init__(self, core, namespace, namespace_uid, root_name, root_uid, pod_name, pod_uid):
        identities = (namespace, namespace_uid, root_name, root_uid, pod_name, pod_uid)
        if not all(type(v) is str and 0 < len(v) <= 256 for v in identities):
            raise CommandError("bmc_command_configuration_invalid")
        self.core = core
        self.namespace = namespace
        self.namespace_uid = namespace_uid
        self.root = {"name": root_name, "uid": root_uid}
        self.pod = {"name": pod_name, "uid": pod_uid}

    @classmethod
    def from_env(cls, core):
        instance = cls(core, *(os.environ.get(key, "") for key in (
            "SUSHY_NAMESPACE", "SUSHY_NAMESPACE_UID", "SUSHY_ROOT_NAME", "SUSHY_ROOT_UID", "POD_NAME", "POD_UID",
        )))
        instance._media_cipher()  # Fail startup before serving with a replaced/missing key.
        return instance

    def _dict(self, value):
        if isinstance(value, dict):
            return value
        return self.core.api_client.sanitize_for_serialization(value)

    @staticmethod
    def _media_cipher():
        return MediaCipher(os.environ.get("SUSHY_MEDIA_KEY", ""), os.environ.get("SUSHY_MEDIA_KEY_SHA256", ""))

    def _media_scope(self, token, system, vm):
        return {"namespaceUid": self.namespace_uid, "rootUid": self.root["uid"],
                "vmName": vm["metadata"]["name"], "vmUid": vm["metadata"]["uid"],
                "system": system, "token": token}

    def media_arguments(self, token, system, vm, url):
        encrypted = self._media_cipher().seal(self._media_scope(token, system, vm), url)
        return {"mediaToken": token, "mediaCiphertext": encrypted}

    def media_source(self, token, vm_lookup):
        """Recover download data only. This never authorizes or replays a write."""
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            return {}
        try:
            request = self._dict(self.core.read_namespaced_config_map(
                name="bmc-command-" + token, namespace=self.namespace, _request_timeout=(5, 10),
            ))
        except Exception as error:  # noqa: BLE001 -- never expose upstream response/credentials
            if getattr(error, "status", None) == 404:
                return {}
            raise CommandError("bmc_media_source_unavailable") from None
        try:
            payload = self._media_request(request, token)
            system = payload["actor"]["system"]
            vm = vm_lookup(system)
            if payload["vm"] != {k: vm["metadata"][k] for k in ("name", "uid")} or vm["metadata"].get("deletionTimestamp"):
                raise ValueError
            url = self._media_cipher().open(self._media_scope(token, system, vm), payload["arguments"]["mediaCiphertext"])
            return {"url": url, "system": system, "requestUid": request["metadata"]["uid"], "vm": payload["vm"]}
        except (KeyError, TypeError, ValueError, AttributeError):
            raise CommandError("bmc_media_source_invalid") from None

    def _media_request(self, request, token):
        meta = request["metadata"]
        owner = {"apiVersion": "troshka.redhat.com/v1alpha1", "kind": "TroshkaProject", **self.root}
        if (request.get("kind") != "ConfigMap" or request.get("immutable") is not True
                or meta.get("name") != "bmc-command-" + token or meta.get("namespace") != self.namespace
                or not meta.get("uid") or meta.get("deletionTimestamp")
                or meta.get("ownerReferences") != [owner] or set(request["data"]) != {"command"}
                or request.get("binaryData")):
            raise ValueError
        raw = request["data"]["command"]
        if not isinstance(raw, str) or len(raw) > 16 * 1024:
            raise ValueError
        payload = json.loads(raw)
        if (set(payload) != {"version", "namespaceUid", "root", "vm", "actor", "action", "arguments"}
                or type(payload["version"]) is not int or payload["version"] != 1
                or payload["namespaceUid"] != self.namespace_uid or payload["root"] != self.root
                or payload["action"] != "insert" or set(payload["arguments"]) != {"mediaToken", "mediaCiphertext"}
                or payload["arguments"]["mediaToken"] != token):
            raise ValueError
        return payload

    def submit(self, system, vm, action, arguments):
        payload = {"version": 1, "namespaceUid": self.namespace_uid, "root": self.root,
                   "vm": {k: vm["metadata"][k] for k in ("name", "uid")},
                   "actor": {**self.pod, "system": system}, "action": action, "arguments": arguments}
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        request_id = arguments["mediaToken"] if action == "insert" else uuid4().hex
        if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id) or len(encoded) > 16 * 1024:
            raise CommandError("bmc_command_request_invalid")
        body = {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
                "metadata": {"name": "bmc-command-" + request_id, "namespace": self.namespace,
                             "labels": {LABEL: "v1"}, "ownerReferences": [{
                                 "apiVersion": "troshka.redhat.com/v1alpha1", "kind": "TroshkaProject", **self.root,
                             }]}, "data": {"command": encoded}}
        try:
            created = self._dict(self.core.create_namespaced_config_map(
                namespace=self.namespace, body=body, _request_timeout=(5, 10),
            ))
        except Exception:  # noqa: BLE001 -- never resubmit an uncertain POST
            raise CommandError("bmc_command_submission_unknown") from None
        uid = created.get("metadata", {}).get("uid")
        if not uid or created.get("data") != body["data"]:
            raise CommandError("bmc_command_submission_unverified")
        return self._wait(body["metadata"]["name"], uid, digest)

    def _wait(self, name, uid, digest):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                current = self._dict(self.core.read_namespaced_config_map(
                    name=name, namespace=self.namespace, _request_timeout=(5, 10),
                ))
            except Exception:  # noqa: BLE001 -- preserve the request for operator recovery
                raise CommandError("bmc_command_observation_unknown") from None
            if current.get("metadata", {}).get("uid") != uid:
                raise CommandError("bmc_command_request_replaced")
            raw = current["metadata"].get("annotations", {}).get(RESPONSE)
            if raw is not None:
                return self._response(raw, uid, digest)
            time.sleep(0.25)
        raise CommandError("bmc_command_outcome_unknown")

    @staticmethod
    def _response(raw, uid, digest):
        try:
            response = json.loads(raw)
            if response["uid"] != uid or response["requestDigest"] != digest:
                raise CommandError("bmc_command_response_unverified")
            outcome = response["outcome"]
            if outcome["state"] == "succeeded":
                result = outcome.get("result", {})
                if not isinstance(result, dict):
                    raise CommandError("bmc_command_response_unverified")
                return result
            reason = outcome.get("reason", "bmc_command_failed")
            if not isinstance(reason, str) or not re.fullmatch(r"[a-z0-9_]{1,256}", reason):
                reason = "bmc_command_failed"
            raise CommandError(reason)
        except (KeyError, TypeError, ValueError):
            raise CommandError("bmc_command_response_unverified") from None
