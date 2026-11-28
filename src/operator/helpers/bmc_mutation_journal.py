"""Operator-only durable mutation core; not a Redfish request transport.

The caller validates the command and uses this session for every remote write.
Unknown outcomes are deliberately not retried or converted into completion.
"""

import asyncio
import json
from copy import deepcopy

from helpers import managed_power as power

ANNOTATION = "troshka.redhat.com/bmc-mutation-journal"
_LIMIT = 96 * 1024


def _read(api, namespace, namespace_uid=None):
    value = api.get("Namespace", None, namespace)
    meta = value["metadata"]
    power.require(namespace_uid in (None, meta["uid"]), "bmc_journal_identity_changed")
    raw = meta.get("annotations", {}).get(ANNOTATION)
    if raw is None:
        return value, {"version": 1, "namespaceUid": meta["uid"], "commands": {}}
    try:
        power.require(len(raw) <= _LIMIT, "bmc_journal_limit")
        journal = json.loads(raw)
        power.require(journal["version"] == 1 and journal["namespaceUid"] == meta["uid"]
                      and isinstance(journal["commands"], dict), "bmc_journal_invalid")
        return value, journal
    except (KeyError, TypeError, ValueError) as error:
        raise power.ManagedPowerError("bmc_journal_invalid") from error


def assert_drained(api, namespace):
    """Absence says nothing about legacy BMC producers; their checks still apply."""
    from helpers.bmc_command_authority import configured
    from helpers.bmc_namespace_hold import FINALIZER

    value, journal = _read(api, namespace)
    authority = configured(api, namespace)
    power.require(authority is not None or FINALIZER not in value.get("spec", {}).get("finalizers", []),
                  "bmc_authority_config_required")
    if authority is not None:
        authority.reconcile_completed()
        authority.assert_drained()
    for command in journal["commands"].values():
        power.require(isinstance(command, dict) and command.get("state") == "complete",
                      "bmc_journal_unresolved")
        steps = command.get("steps")
        power.require(isinstance(steps, list) and all(
            isinstance(step, dict) and step.get("state") == "returned" for step in steps
        ), "bmc_journal_unresolved")


def _write(api, value, journal):
    encoded = json.dumps(journal, sort_keys=True, separators=(",", ":"))
    power.require(len(encoded) <= _LIMIT, "bmc_journal_limit")
    annotations = dict(value["metadata"].get("annotations", {}))
    annotations[ANNOTATION] = encoded
    api.patch(value, [{"op": "add", "path": "/metadata/annotations", "value": annotations}])


def _open(api, root, command):
    from helpers.native_origin_drain import assert_open

    namespace = root["metadata"]["namespace"]
    power.require(root["metadata"]["uid"] == command["rootUid"], "bmc_journal_identity_changed")
    value, journal = _read(api, namespace, command["namespaceUid"])
    power.require(not value["metadata"].get("deletionTimestamp"), "bmc_journal_namespace_deleting")
    assert_open(api, root, namespace)
    return value, journal


def _validate_command(command):
    power.require(isinstance(command, dict) and set(command) == {
        "uid", "namespaceUid", "rootUid", "requestDigest",
    }, "bmc_journal_command_invalid")
    power.require(all(type(v) is str and 0 < len(v) <= 256 for v in command.values()),
                  "bmc_journal_command_invalid")
    power.require(len(command["requestDigest"]) == 64
                  and all(c in "0123456789abcdef" for c in command["requestDigest"]),
                  "bmc_journal_command_invalid")


async def execute(api, root, command, action):
    """Serialize one validated command with cleanup and retain uncertain exits."""
    _validate_command(command)
    command = deepcopy(command)
    namespace = root["metadata"]["namespace"]
    async with power._locks.setdefault(root["metadata"]["uid"], asyncio.Lock()):
        value, journal = _open(api, root, command)
        saved = journal["commands"].get(command["uid"])
        if saved is not None:
            power.require(saved.get("identity") == command, "bmc_journal_command_changed")
            assert_drained(api, namespace)
            return
        assert_drained(api, namespace)
        power.require(len(journal["commands"]) < 128, "bmc_journal_limit")
        from helpers.native_origin_drain import operator_identity

        journal["commands"][command["uid"]] = {
            "identity": command, "operator": operator_identity(api), "state": "active", "steps": [],
        }
        _write(api, value, journal)
        session = MutationSession(api, root, command)
        await action(session)
        session.complete()


class MutationSession:
    """Internal command capability. All target patches use UID/RV preconditions."""

    def __init__(self, api, root, command):
        self.api, self.root, self.command = api, root, command
        self.namespace = root["metadata"]["namespace"]

    def _record(self, snapshot=None):
        value, journal = snapshot if snapshot is not None else _read(
            self.api, self.namespace, self.command["namespaceUid"],
        )
        saved = journal["commands"].get(self.command["uid"], {})
        power.require(saved.get("identity") == self.command and saved.get("state") == "active",
                      "bmc_journal_command_changed")
        return value, journal, saved

    def patch(self, target, changes):
        power.require(target["kind"] == "VirtualMachine" and isinstance(changes, list)
                      and all(c.get("op") in {"add", "remove", "replace", "test"}
                              and c.get("path", "").startswith("/spec/") for c in changes),
                      "bmc_journal_target_invalid")
        return self._dispatch("PATCH", target, changes, lambda: self.api.patch(target, changes))

    def create(self, manifest):
        # Namespace-name POST has no UID precondition. The request could reach a
        # successor namespace after this namespace-local journal disappears.
        raise power.ManagedPowerError("bmc_create_requires_external_authority")

    def delete(self, target):
        power.require(target["kind"] in {"DataVolume", "VirtualMachineInstance"}, "bmc_journal_target_invalid")
        meta = target["metadata"]
        body = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                "preconditions": {k: meta[k] for k in ("uid", "resourceVersion")}}
        return self._dispatch("DELETE", target, body, lambda: self.api.request(
            "DELETE", target["kind"], self.namespace, meta["name"], body,
        ))

    def _target(self, target, *, creating=False):
        meta = target["metadata"]
        power.require(meta.get("namespace") == self.namespace and meta.get("name")
                      and not meta.get("deletionTimestamp")
                      and all(type(meta.get(k)) is str and 0 < len(meta[k]) <= 256
                              for k in (("name",) if creating else ("uid", "resourceVersion", "name"))),
                      "bmc_journal_target_invalid")
        current = target
        for _ in range(4):
            refs = current["metadata"].get("ownerReferences", [])
            power.require(len(refs) == 1, "bmc_journal_owner_invalid")
            ref = refs[0]
            power.require(ref.get("kind") in {"TroshkaProject", "TroshkaVM", "VirtualMachine"},
                          "bmc_journal_owner_invalid")
            owner = self.api.get(ref["kind"], self.namespace, ref["name"])
            power.require(owner["metadata"]["uid"] == ref.get("uid")
                          and owner["apiVersion"] == ref.get("apiVersion")
                          and not owner["metadata"].get("deletionTimestamp"), "bmc_journal_owner_changed")
            if owner["kind"] == "TroshkaProject":
                power.require(owner["metadata"]["uid"] == self.command["rootUid"], "bmc_journal_owner_changed")
                return
            current = owner
        raise power.ManagedPowerError("bmc_journal_owner_invalid")

    def _dispatch(self, method, target, body, call):
        self._target(target)
        meta = target["metadata"]
        # Use the exact namespace RV observed before the fence checks. A marker
        # added during validation must conflict, not become a new write baseline.
        value, journal, saved = self._record(_open(self.api, self.root, self.command))
        power.require(all(s["state"] == "returned" for s in saved["steps"]), "bmc_journal_unresolved")
        step = {"state": "dispatched", "method": method, "kind": target["kind"], "name": meta["name"],
                "uid": meta.get("uid"), "resourceVersion": meta.get("resourceVersion"),
                "requestDigest": power.digest(body)}
        index = len(saved["steps"])
        saved["steps"].append(step)
        self._reserve_result(journal, index)
        _write(self.api, value, journal)
        result = call()
        evidence = self._result(method, target, result)
        value, journal, saved = self._record()
        power.require(saved["steps"][index] == step, "bmc_journal_step_changed")
        saved["steps"][index] = {**step, "state": "returned", "result": evidence}
        _write(self.api, value, journal)
        return result

    def _reserve_result(self, journal, index):
        completed = deepcopy(journal)
        command = completed["commands"][self.command["uid"]]
        command["state"] = "complete"
        command["steps"][index].update(state="returned", result={
            "uid": "x" * 256, "resourceVersion": "x" * 256, "status": "Success",
        })
        power.require(len(json.dumps(completed, sort_keys=True, separators=(",", ":"))) <= _LIMIT,
                      "bmc_journal_limit")

    def _result(self, method, target, result):
        power.require(isinstance(result, dict), "bmc_journal_response_unverified")
        if method == "DELETE" and result.get("kind") == "Status":
            power.require(result.get("status") == "Success", "bmc_journal_response_unverified")
            return {"status": "Success", "uid": target["metadata"]["uid"]}
        meta, returned = target["metadata"], result.get("metadata", {})
        power.require(result.get("kind") == target["kind"] and returned.get("uid") == meta["uid"]
                      and returned.get("name") == meta["name"]
                      and returned.get("namespace") == self.namespace
                      and type(returned.get("resourceVersion")) is str
                      and 0 < len(returned["resourceVersion"]) <= 256,
                      "bmc_journal_response_unverified")
        return {k: returned[k] for k in ("uid", "resourceVersion")}

    def complete(self):
        value, journal, saved = self._record()
        power.require(all(s["state"] == "returned" for s in saved["steps"]), "bmc_journal_unresolved")
        saved["state"] = "complete"
        _write(self.api, value, journal)
