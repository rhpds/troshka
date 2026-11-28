"""Validate immutable BMC requests before they reach operator mutation authority."""

import ipaddress
import json
import re
from urllib.parse import quote

from helpers import managed_power as power


def _require(condition):
    power.require(condition, "bmc_request_invalid")


def _identity(value, fields):
    _require(isinstance(value, dict) and set(value) == set(fields))
    _require(all(type(v) is str and 0 < len(v) <= 256 for v in value.values()))


def _live(api, kind, namespace, identity):
    value = api.get(kind, namespace, identity["name"])
    meta = value["metadata"]
    _require(meta["uid"] == identity["uid"] and meta["namespace"] == namespace
             and not meta.get("deletionTimestamp"))
    return value


def _owner(value, owner):
    refs = value["metadata"].get("ownerReferences", [])
    _require(len(refs) == 1)
    ref = refs[0]
    _require(ref.get("kind") == owner["kind"] and ref.get("apiVersion") == owner["apiVersion"]
             and ref.get("name") == owner["metadata"]["name"] and ref.get("uid") == owner["metadata"]["uid"])


def _arguments(action, args):
    _require(isinstance(args, dict))
    if action == "power":
        _require(set(args) == {"state"} and args["state"] in {
            "On", "ForceOn", "ForceOff", "GracefulShutdown", "ForceRestart",
        })
    elif action == "boot":
        _require(set(args) == {"device", "enabled"} and args["device"] in {"Pxe", "Hdd", "Cd"}
                 and args["enabled"] in {"Once", "Continuous", "Disabled"})
    elif action == "insert":
        _require(set(args) == {"mediaToken", "mediaCiphertext"} and type(args["mediaToken"]) is str
                 and len(args["mediaToken"]) == 32 and all(c in "0123456789abcdef" for c in args["mediaToken"]))
        encrypted = args["mediaCiphertext"]
        _require(isinstance(encrypted, str) and 100 <= len(encrypted) <= 14 * 1024
                 and re.fullmatch(r"[A-Za-z0-9_=-]+", encrypted))
    else:
        _require(action == "eject" and not args)


def _actor(api, namespace, actor, vm, scope):
    pod = _live(api, "Pod", namespace, actor)
    _require(pod.get("status", {}).get("phase") == "Running"
             and pod["spec"].get("serviceAccountName") == "troshka-bmc")
    refs = pod["metadata"].get("ownerReferences", [])
    _require(len(refs) == 1 and refs[0].get("kind") == "ReplicaSet")
    replica = _live(api, "ReplicaSet", namespace, refs[0])
    _owner(pod, replica)
    refs = replica["metadata"].get("ownerReferences", [])
    _require(len(refs) == 1 and refs[0].get("kind") == "Deployment")
    deployment = _live(api, "Deployment", namespace, refs[0])
    _owner(replica, deployment)
    _require(deployment["metadata"]["name"] == "bmc-" + namespace.removeprefix("troshka-"))
    containers = pod["spec"].get("containers", [])
    _require(len(containers) == 1 and containers[0].get("name") == "sushy")
    env = containers[0].get("env", [])
    values = {v["name"]: v.get("value") for v in env}
    _require(len(values) == len(env) and values.get("SUSHY_COMMANDS_ENABLED") == "true")
    _require(values.get("SUSHY_ROOT_NAME") == scope["root"]["name"]
             and values.get("SUSHY_ROOT_UID") == scope["root"]["uid"]
             and values.get("SUSHY_NAMESPACE_UID") == scope["namespaceUid"])
    mapping = json.loads(values["SUSHY_VM_MAP"])
    _require(mapping.get(actor["system"]) == vm["metadata"]["name"])
    if scope["action"] == "insert":
        return _media_proxy(api, namespace, scope, pod, env), values.get("SUSHY_STORAGE_CLASS") or ""
    address = ipaddress.ip_address(pod["status"]["podIP"])
    host = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{host}:8000/vmedia/download/{quote(actor['system'], safe='')}", values.get("SUSHY_STORAGE_CLASS") or ""


def _media_proxy(api, namespace, scope, pod, env):
    from helpers.bmc_media_bootstrap import name, selector

    root = api.get("TroshkaProject", namespace, scope["root"]["name"])
    _require(root["metadata"]["uid"] == scope["root"]["uid"])
    values = {entry["name"]: entry.get("value") for entry in env}
    service_name = name(root)
    _require(values.get("SUSHY_MEDIA_SERVICE") == service_name)
    service = _live(api, "Service", namespace, {"name": service_name, "uid": values.get("SUSHY_MEDIA_SERVICE_UID")})
    _owner(service, root)
    spec = service["spec"]
    _require(spec.get("type", "ClusterIP") == "ClusterIP" and spec.get("selector") == selector(root)
             and all(pod["metadata"].get("labels", {}).get(k) == v for k, v in selector(root).items())
             and spec.get("ports") == [{"name": "media", "port": 8000, "targetPort": 8000, "protocol": "TCP"}]
             and not spec.get("publishNotReadyAddresses") and not spec.get("externalIPs")
             and spec.get("clusterIP") != "None")
    key_env = next((entry for entry in env if entry["name"] == "SUSHY_MEDIA_KEY"), {})
    _require(key_env.get("valueFrom") == {"secretKeyRef": {"name": service_name, "key": "key"}}
             and isinstance(values.get("SUSHY_MEDIA_KEY_SHA256"), str)
             and re.fullmatch(r"[0-9a-f]{64}", values["SUSHY_MEDIA_KEY_SHA256"]))
    return f"http://{service_name}.{namespace}.svc:8000/vmedia/download/{scope['arguments']['mediaToken']}"


def prepare(api, request):
    """Request annotations are never used as completion or authorization proof."""
    try:
        return _prepare(api, request)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise power.ManagedPowerError("bmc_request_invalid") from error


def _prepare(api, request):
    meta = request["metadata"]
    _require(request.get("kind") == "ConfigMap" and request.get("immutable") is True
             and meta.get("uid") and not meta.get("deletionTimestamp")
             and set(request["data"]) == {"command"} and not request.get("binaryData"))
    raw = request["data"]["command"]
    _require(type(raw) is str and len(raw) <= 16 * 1024)
    payload = json.loads(raw)
    _require(set(payload) == {"version", "namespaceUid", "root", "vm", "actor", "action", "arguments"}
             and type(payload["version"]) is int and payload["version"] == 1)
    _identity(payload["root"], ("name", "uid"))
    _identity(payload["vm"], ("name", "uid"))
    _identity(payload["actor"], ("name", "uid", "system"))
    _arguments(payload["action"], payload["arguments"])
    namespace = meta["namespace"]
    ns = api.get("Namespace", None, namespace)
    _require(ns["metadata"]["uid"] == payload["namespaceUid"] and not ns["metadata"].get("deletionTimestamp"))
    root = _live(api, "TroshkaProject", namespace, payload["root"])
    _owner(request, root)
    vm = _live(api, "VirtualMachine", namespace, payload["vm"])
    refs = vm["metadata"].get("ownerReferences", [])
    _require(len(refs) == 1 and refs[0].get("kind") == "TroshkaVM")
    child = _live(api, "TroshkaVM", namespace, refs[0])
    _owner(vm, child)
    _owner(child, root)
    _require(child["spec"].get("bmcEnabled") is True
             and vm["metadata"]["name"] == "troshka-vm-" + child["spec"]["vmId"][:8])
    proxy, storage = _actor(api, namespace, payload["actor"], vm, payload)
    if payload["action"] == "insert":
        _require(meta["name"] == "bmc-command-" + payload["arguments"]["mediaToken"])
    command = {"uid": meta["uid"], "namespaceUid": payload["namespaceUid"],
               "rootUid": root["metadata"]["uid"], "requestDigest": power.digest(payload)}
    return {"command": command, "root": root, "vm": vm, "action": payload["action"],
            "arguments": payload["arguments"], "proxyUrl": proxy, "storageClass": storage}
