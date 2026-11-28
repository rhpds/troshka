"""One retained bootstrap for a root's stable media endpoint and encryption key."""

import base64
import hashlib
import os

from helpers import managed_power as power

ROOT_LABEL = "troshka.redhat.com/bmc-root-uid"


def name(root):
    return "bmc-media-" + power.digest(root["metadata"]["uid"])[:32]


def selector(root):
    return {"app": "troshka-bmc", ROOT_LABEL: root["metadata"]["uid"]}


def manifest(root, kind):
    """Internal only: no user-supplied names, selectors, ports, or key material."""
    power.require(kind in {"Secret", "Service"}, "bmc_media_support_invalid")
    meta = root["metadata"]
    value = {"apiVersion": "v1", "kind": kind, "metadata": {
        "name": name(root), "namespace": meta["namespace"],
        "ownerReferences": [{"apiVersion": root["apiVersion"], "kind": "TroshkaProject",
                             "name": meta["name"], "uid": meta["uid"]}],
    }}
    if kind == "Secret":
        key = base64.urlsafe_b64encode(os.urandom(32))
        value.update(immutable=True, type="Opaque", data={"key": base64.b64encode(key).decode()})
    else:
        value["spec"] = {"type": "ClusterIP", "selector": selector(root),
                         "ports": [{"name": "media", "port": 8000, "targetPort": 8000, "protocol": "TCP"}]}
    return value


def command(api, root):
    ns = api.get("Namespace", None, root["metadata"]["namespace"])
    identity = {"version": 1, "namespaceUid": ns["metadata"]["uid"], "rootUid": root["metadata"]["uid"]}
    return {"uid": "media-bootstrap-" + power.digest(identity), "namespaceUid": identity["namespaceUid"],
            "rootUid": identity["rootUid"], "requestDigest": power.digest(["bmc-media-bootstrap", identity])}


def _key_fingerprint(secret):
    try:
        power.require(secret.get("immutable") is True and secret.get("type") == "Opaque"
                      and set(secret["data"]) == {"key"}, "bmc_media_support_changed")
        key = base64.b64decode(secret["data"]["key"], validate=True)
        decoded = base64.b64decode(key, altchars=b"-_", validate=True)
        power.require(len(decoded) == 32, "bmc_media_support_changed")
        return hashlib.sha256(key).hexdigest()
    except (KeyError, TypeError, ValueError):
        raise power.ManagedPowerError("bmc_media_support_changed") from None


def _verify_resource(value, root, expected_uid):
    meta = value["metadata"]
    expected_owner = {"apiVersion": root["apiVersion"], "kind": "TroshkaProject",
                      "name": root["metadata"]["name"], "uid": root["metadata"]["uid"]}
    power.require(meta["uid"] == expected_uid and meta["name"] == name(root)
                  and meta["namespace"] == root["metadata"]["namespace"]
                  and not meta.get("deletionTimestamp") and meta.get("ownerReferences") == [expected_owner],
                  "bmc_media_support_changed")


def describe_support(root, secret, service):
    """Shape only; callers must separately verify retained or sealed identities."""
    power.require(secret.get("kind") == "Secret" and service.get("kind") == "Service"
                  and secret.get("apiVersion") == service.get("apiVersion") == "v1"
                  and not secret.get("stringData"), "bmc_media_support_changed")
    _verify_resource(secret, root, secret["metadata"]["uid"])
    _verify_resource(service, root, service["metadata"]["uid"])
    spec = service["spec"]
    power.require(spec.get("type", "ClusterIP") == "ClusterIP" and spec.get("selector") == selector(root)
                  and spec.get("ports") == [{"name": "media", "port": 8000, "targetPort": 8000, "protocol": "TCP"}]
                  and not spec.get("publishNotReadyAddresses") and not spec.get("externalIPs")
                  and spec.get("clusterIP") != "None", "bmc_media_support_changed")
    return {"name": name(root), "secretUid": secret["metadata"]["uid"],
            "serviceUid": service["metadata"]["uid"], "keySha256": _key_fingerprint(secret)}


def read(api, root, authority):
    """Completed bootstrap is immutable identity evidence, never permission to recreate."""
    _, record = authority.read(command(api, root))
    outcome = record.get("outcome", {})
    power.require(record["state"] == "complete" and outcome.get("state") == "succeeded", "bmc_media_support_pending")
    result = outcome["result"]
    namespace = root["metadata"]["namespace"]
    secret = api.get("Secret", namespace, result["name"])
    service = api.get("Service", namespace, result["name"])
    power.require(describe_support(root, secret, service) == result, "bmc_media_support_changed")
    return result


async def ensure(api, root, authority):
    from helpers.bmc_external_executor import execute

    async def create(session):
        secret = session.create_media_support("Secret")
        service = session.create_media_support("Service")
        return {"name": name(root), "secretUid": secret["metadata"]["uid"],
                "serviceUid": service["metadata"]["uid"], "keySha256": _key_fingerprint(secret)}

    await execute(api, root, command(api, root), create, authority)
    return read(api, root, authority)
