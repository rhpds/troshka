"""Execute trusted BMC actions with external evidence and namespace retention."""

import asyncio
from copy import deepcopy

from helpers import bmc_namespace_hold as retention
from helpers import managed_power as power
from helpers import native_origin_checkpoint as checkpoint
from helpers.bmc_mutation_journal import MutationSession, _open, _validate_command

DISPATCH = "troshka.redhat.com/bmc-command-dispatch"


async def execute(api, root, command, action, authority):
    from helpers.native_origin_drain import operator_identity

    _validate_command(command)
    command = deepcopy(command)
    namespace = root["metadata"]["namespace"]
    power.require(authority.target == namespace and authority.api is api, "bmc_authority_scope_invalid")
    async with power._locks.setdefault(root["metadata"]["uid"], asyncio.Lock()):
        root = power.root_for(root, namespace, api)
        _open(api, root, command)
        if not authority.admit(command, operator_identity(api)):
            return authority.read(command)[1].get("outcome", {"state": "succeeded"})
        try:
            retention.hold(api, namespace, command["namespaceUid"])
        except power.ManagedAPIDenied:
            # No workload action has begun. Only an explicit API denial may
            # close this admission; timeouts and unknown responses retain debt.
            value, record = authority.read(command)
            power.require(record["state"] == "active" and record["steps"] == [], "bmc_authority_unresolved")
            record.update(state="complete", outcome={"state": "rejected", "reason": "managed_api_forbidden"})
            authority.write(value, record)
            authority.release(command)
            raise
        session = ExternalSession(api, root, command, authority)
        try:
            result = await action(session)
        except (checkpoint.CheckpointHold, power.ManagedPowerError) as error:
            # A known rejection may complete only when every dispatched write
            # has returned. complete() retains debt for any unknown write.
            reason = str(error)
            power.require(len(reason) <= 256, "bmc_rejection_reason_invalid")
            session.complete({"state": "rejected", "reason": reason})
            authority.release(command)
            raise
        outcome = {"state": "succeeded"}
        if result is not None:
            import json

            power.require(isinstance(result, dict) and len(json.dumps(result)) <= 4096, "bmc_result_invalid")
            outcome["result"] = result
        session.complete(outcome)
        authority.release(command)
        return outcome


class ExternalSession(MutationSession):
    def __init__(self, api, root, command, authority):
        super().__init__(api, root, command)
        self.authority = authority

    def _current_root(self):
        current = power.root_for(self.root, self.namespace, self.api)
        power.require(current.get("spec", {}).get("originCheckpoint")
                      == self.root.get("spec", {}).get("originCheckpoint"), "bmc_checkpoint_config_changed")
        return current

    def _record(self):
        value, record = self.authority.read(self.command)
        power.require(record["state"] == "active", "bmc_authority_command_changed")
        return value, record

    def create(self, manifest):
        manifest = deepcopy(manifest)
        refs = manifest["metadata"].get("ownerReferences", [])
        power.require(manifest["kind"] == "DataVolume" and len(refs) == 1
                      and refs[0].get("kind") == "VirtualMachine" and not any(
                          k in manifest["metadata"] for k in ("uid", "resourceVersion", "generateName")
                      ), "bmc_journal_target_invalid")
        return self._create_owned(manifest)

    def create_media_support(self, kind):
        # Only internal bootstrap constructs these resources. Redfish cannot
        # supply a manifest, selector, port, name, or secret value.
        from helpers.bmc_media_bootstrap import manifest

        return self._create_owned(manifest(self._current_root(), kind))

    def _create_owned(self, manifest):
        root = self._current_root()
        kind = manifest["kind"]
        if "originCheckpoint" in root.get("spec", {}):
            self._target(manifest, creating=True)
            checkpoint.begin_create(self.api, root, kind, self.namespace, manifest["metadata"]["name"])
        return self._dispatch("POST", manifest, manifest, lambda: self.api.request(
            "POST", kind, self.namespace, body=manifest,
        ))

    def delete(self, target):
        root = self._current_root()
        if "originCheckpoint" in root.get("spec", {}):
            self._target(target)
            target = checkpoint.authorize_remove(
                self.api, root, self.namespace, target, "delete-" + target["kind"],
            )
        return super().delete(target)

    def _dispatch(self, method, target, body, call):
        self._current_root()
        self._target(target, creating=method == "POST")
        namespace, _ = _open(self.api, self.root, self.command)
        power.require(retention.FINALIZER in namespace.get("spec", {}).get("finalizers", []), "bmc_hold_missing")
        value, record = self._record()
        power.require(all(s["state"] == "returned" for s in record["steps"]), "bmc_authority_unresolved")
        meta = target["metadata"]
        step = {"state": "dispatched", "method": method, "kind": target["kind"], "name": meta["name"],
                "uid": meta.get("uid"), "resourceVersion": meta.get("resourceVersion"),
                "requestDigest": power.digest(body)}
        index = len(record["steps"])
        record["steps"].append(step)
        self._reserve_result({"commands": {self.command["uid"]: record}}, index)
        self.authority.write(value, record)
        self._reserve_namespace(namespace, step)
        try:
            result = call()
        except power.ManagedAPIConflict:
            # Only a verified conditional DELETE rejection reaches this type.
            power.require(method == "DELETE", "bmc_journal_response_unverified")
            self._returned(index, step, {"status": "Rejected", "code": 409, "uid": meta["uid"]})
            raise
        evidence = self._result(method, target, result)
        self._returned(index, step, evidence)
        return result

    def _returned(self, index, step, evidence):
        value, record = self._record()
        power.require(record["steps"][index] == step, "bmc_journal_step_changed")
        record["steps"][index] = {**step, "state": "returned", "result": evidence}
        self.authority.write(value, record)
        retention.assert_held(self.api, self.namespace, self.command["namespaceUid"])

    def _reserve_namespace(self, namespace, step):
        annotations = dict(namespace["metadata"].get("annotations", {}))
        stamp = power.digest({"command": self.command, "step": step})
        annotations[DISPATCH] = stamp
        result = self.api.patch(namespace, [{"op": "add", "path": "/metadata/annotations", "value": annotations}])
        power.require(result["metadata"]["uid"] == self.command["namespaceUid"]
                      and result["metadata"].get("annotations", {}).get(DISPATCH) == stamp,
                      "bmc_dispatch_reservation_unverified")

    def _result(self, method, target, result):
        if method != "POST":
            return super()._result(method, target, result)
        power.require(isinstance(result, dict), "bmc_journal_response_unverified")
        meta = result.get("metadata", {})
        power.require(type(meta.get("uid")) is str and 0 < len(meta["uid"]) <= 256
                      and meta.get("ownerReferences") == target["metadata"].get("ownerReferences"),
                      "bmc_journal_response_unverified")
        original = deepcopy(target)
        original["metadata"]["uid"] = meta["uid"]
        return super()._result(method, original, result)

    def complete(self, outcome=None):
        retention.assert_held(self.api, self.namespace, self.command["namespaceUid"])
        value, record = self._record()
        power.require(all(s["state"] == "returned" for s in record["steps"]), "bmc_authority_unresolved")
        record["state"] = "complete"
        record["outcome"] = outcome or {"state": "succeeded"}
        self.authority.write(value, record)
