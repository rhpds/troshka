"""Retain a namespace identity until admitted BMC writes have settled."""

from helpers import managed_power as power
from helpers.native_namespace_cleanup import assert_project_open, namespace_cleanup

FINALIZER = "troshka.redhat.com/bmc-command-retention"


def _namespace(api, namespace, uid):
    value = api.get("Namespace", None, namespace)
    power.require(value["metadata"]["uid"] == uid, "bmc_hold_namespace_changed")
    return value


def _apply(api, value, finalizers):
    result = api.finalize_namespace(value, finalizers)
    power.require(result["metadata"]["uid"] == value["metadata"]["uid"]
                  and result["spec"]["finalizers"] == finalizers, "bmc_hold_update_unverified")
    power.require(all(result["metadata"].get(key) == value["metadata"].get(key)
                      for key in ("annotations", "labels", "finalizers", "ownerReferences")),
                  "bmc_hold_metadata_changed")
    return result


def hold(api, namespace, uid):
    value = _namespace(api, namespace, uid)
    power.require(not value["metadata"].get("deletionTimestamp"), "bmc_hold_namespace_deleting")
    assert_project_open(api, namespace)
    finalizers = list(value.get("spec", {}).get("finalizers", []))
    if FINALIZER not in finalizers:
        value = _apply(api, value, [*finalizers, FINALIZER])
    return value


def assert_held(api, namespace, uid):
    value = _namespace(api, namespace, uid)
    power.require(FINALIZER in value.get("spec", {}).get("finalizers", []), "bmc_hold_missing")
    return value


def release(api, namespace, uid, authority):
    power.require(authority.target == namespace, "bmc_authority_scope_invalid")
    value = _namespace(api, namespace, uid)
    power.require(namespace_cleanup(api, namespace, uid) is not None, "bmc_hold_cleanup_required")
    authority.assert_drained()
    finalizers = list(value.get("spec", {}).get("finalizers", []))
    if FINALIZER in finalizers:
        _apply(api, value, [f for f in finalizers if f != FINALIZER])
