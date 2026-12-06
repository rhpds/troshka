"""Narrow attached-media custody checks; backend ancestry remains mandatory."""

from urllib.parse import urlsplit

from helpers import managed_power as power
from helpers.bmc_custody_requests import _payload
from helpers.bmc_media_bootstrap import name as support_name
from helpers.bmc_media_evidence import verify_creation


def _request(api, root, vm, dv, identity):
    source = dv["spec"].get("source", {})
    url = source.get("http", {}).get("url", "")
    token = urlsplit(url).path.rsplit("/", 1)[-1]
    power.require(len(token) == 32 and all(c in "0123456789abcdef" for c in token), "bmc_media_source_changed")
    namespace = root["metadata"]["namespace"]
    expected = f"http://{support_name(root)}.{namespace}.svc:8000/vmedia/download/{token}"
    power.require(source == {"http": {"url": expected}}, "bmc_media_source_changed")
    request = api.get("ConfigMap", namespace, "bmc-command-" + token)
    payload = _payload(request, root)
    power.require(request.get("kind") == "ConfigMap" and request["metadata"]["uid"] == identity["uid"]
                  and power.digest(payload) == identity["requestDigest"] and payload["action"] == "insert"
                  and payload["namespaceUid"] == identity["namespaceUid"]
                  and payload["root"] == {"name": root["metadata"]["name"], "uid": identity["rootUid"]}
                  and payload["vm"] == {"name": vm["metadata"]["name"], "uid": vm["metadata"]["uid"]},
                  "bmc_media_request_changed")


def _claim(dv, rows):
    meta = dv["metadata"]
    power.require(dv.get("status", {}).get("phase") == "Succeeded"
                  and dv["status"].get("claimName") == meta["name"], "bmc_media_import_unsettled")
    claims = [v for v in rows["PersistentVolumeClaim"] if v["metadata"]["name"] == meta["name"]]
    power.require(len(claims) == 1, "bmc_media_claim_changed")
    pvc = claims[0]
    refs = pvc["metadata"].get("ownerReferences", [])
    expected = {"apiVersion": dv["apiVersion"], "kind": "DataVolume", "name": meta["name"],
                "uid": meta["uid"], "controller": True}
    power.require(len(refs) == 1 and {k: v for k, v in refs[0].items() if k != "blockOwnerDeletion"} == expected
                  and pvc["metadata"]["namespace"] == meta["namespace"]
                  and not pvc["metadata"].get("deletionTimestamp"), "bmc_media_claim_changed")
    spec = dv["spec"].get("pvc", {})
    power.require(set(dv["spec"]) == {"pvc", "source"}
                  and set(spec) <= {"accessModes", "volumeMode", "resources", "storageClassName"}
                  and spec.get("accessModes") == ["ReadWriteOnce"] and spec.get("volumeMode") == "Filesystem"
                  and spec.get("resources") == {"requests": {"storage": "5Gi"}}
                  and all(pvc["spec"].get(k) == v for k, v in spec.items()), "bmc_media_spec_changed")
    return pvc


def _attachment(volumes, dv_name):
    """Classify one VM volume list against one vmedia DataVolume.

    ``mounted`` is the recorded shape. ``detached`` means no volume references
    the DV at all, which is the safe end state after an eject. ``tampered``
    means something still refers to the DV, but not as the exact vmedia-cd
    mount, so ownership can no longer be proven.
    """
    attached = [v for v in (volumes or []) if v.get("name") == "vmedia-cd"]
    if attached == [{"name": "vmedia-cd", "dataVolume": {"name": dv_name}}]:
        return "mounted"
    if attached:
        return "tampered"
    referenced = any(
        (v.get("dataVolume") or {}).get("name") == dv_name
        or (v.get("persistentVolumeClaim") or {}).get("claimName") == dv_name
        for v in (volumes or [])
    )
    return "tampered" if referenced else "detached"


def qualify(rows, by_uid, api):
    """Return mounted media plus drained detached DVs after read-only checks.

    A detached DV no longer appears in its VM, so it cannot be proven attached
    but it is also not unsafe: the command authority is asserted drained before
    and after. Returning it separately lets custody accept it as accounted
    storage (its PVC is already a binding, so teardown proves image absence)
    instead of failing the whole project with ``bmc_media_attachment_changed``.
    """
    candidates = [(dv, by_uid.get(dv["metadata"].get("ownerReferences", [{}])[0].get("uid")))
                  for dv in rows["DataVolume"]]
    candidates = [(dv, vm) for dv, vm in candidates if vm is not None and vm["kind"] == "VirtualMachine"]
    if not candidates:
        return {}
    roots = [v for v in by_uid.values() if v["kind"] == "TroshkaProject"]
    power.require(len(roots) == 1, "bmc_media_root_ambiguous")
    root = roots[0]
    request = power.intent(root) or {}
    power.require(request.get("mode") == "stopped" and "cleanupCustody" in request, "bmc_media_cleanup_only")
    reader = getattr(api, "bmc_authority", None)
    power.require(callable(reader), "bmc_media_authority_required")
    authority = reader(root)
    power.require(authority is not None, "bmc_media_authority_required")
    authority.assert_drained()
    namespace_uid = api.get("Namespace", None, root["metadata"]["namespace"])["metadata"]["uid"]
    qualified, detached = {}, {}
    for dv, vm in candidates:
        identity = verify_creation(api, authority, root, namespace_uid, vm, dv)
        _request(api, root, vm, dv, identity)
        pvc = _claim(dv, rows)
        power.verify_pvc(pvc, api)
        volumes = vm["spec"]["template"]["spec"].get("volumes", [])
        name = dv["metadata"]["name"]
        state = _attachment(volumes, name)
        power.require(state != "tampered", "bmc_media_attachment_changed")
        if state == "mounted":
            qualified[name] = vm["metadata"]["uid"]
        else:
            detached[name] = vm["metadata"]["uid"]
    authority.assert_drained()
    return qualified, detached


def mount_owner(value, by_uid):
    """Only the VM itself or its exact VMI/launcher lineage may mount media."""
    for _ in range(3):
        if value["kind"] == "VirtualMachine":
            return value["metadata"]["uid"]
        expected = {"Pod": "VirtualMachineInstance", "VirtualMachineInstance": "VirtualMachine"}.get(value["kind"])
        refs = value["metadata"].get("ownerReferences", [])
        if expected is None or len(refs) != 1:
            return None
        ref = refs[0]
        parent = by_uid.get(ref.get("uid"))
        if parent is None or parent["kind"] != expected:
            return None
        if not (ref.get("kind") == expected and ref.get("controller") is True
                and ref.get("apiVersion") == parent["apiVersion"]
                and ref.get("name") == parent["metadata"]["name"]
                and parent["metadata"]["namespace"] == value["metadata"]["namespace"]):
            return None
        value = parent
    return None
