"""Operator-namespace command evidence, independent of disposable workloads.

The namespace-name registry keeps uncertainty visible across namespace replacement.
Completed command records are retained as replay tombstones, never evicted here.
"""

import json
import os
from copy import deepcopy

from helpers import managed_power as power


def configured(api, target_namespace):
    """Disabling new commands must not disable the existing evidence reader."""
    uid = os.environ.get("BMC_COMMAND_AUTHORITY_NAMESPACE_UID", "")
    enabled = os.environ.get("BMC_COMMANDS_ENABLED", "false").lower() == "true"
    if not uid:
        power.require(not enabled, "bmc_authority_config_required")
        return None
    namespace = os.environ.get("POD_NAMESPACE", "")
    power.require(bool(namespace), "bmc_authority_config_required")
    return Authority(api, namespace, uid, target_namespace)


class Authority:
    def __init__(self, api, namespace, namespace_uid, target_namespace):
        power.require(all(type(v) is str and v for v in (namespace, namespace_uid, target_namespace))
                      and namespace != target_namespace, "bmc_authority_scope_invalid")
        self.api = api
        self.namespace = namespace
        self.namespace_uid = namespace_uid
        self.target = target_namespace
        self.registry_name = "bmc-registry-" + power.digest(target_namespace)[:48]

    def _check_namespace(self):
        meta = self.api.get("Namespace", None, self.namespace)["metadata"]
        power.require(meta["uid"] == self.namespace_uid and not meta.get("deletionTimestamp"),
                      "bmc_authority_namespace_changed")

    def _name(self, command):
        return "bmc-command-" + power.digest([self.target, command["uid"]])[:48]

    def _decode(self, value):
        try:
            meta = value["metadata"]
            power.require(value["kind"] == "ConfigMap" and meta["namespace"] == self.namespace
                          and meta.get("uid") and meta.get("resourceVersion")
                          and not meta.get("ownerReferences") and not meta.get("deletionTimestamp")
                          and set(value["data"]) == {"record"}, "bmc_authority_record_invalid")
            record = json.loads(value["data"]["record"])
            power.require(record["version"] == 1 and record["targetNamespace"] == self.target
                          and record["authorityNamespaceUid"] == self.namespace_uid,
                          "bmc_authority_record_invalid")
            return record
        except (KeyError, TypeError, ValueError) as error:
            raise power.ManagedPowerError("bmc_authority_record_invalid") from error

    def _encode(self, record):
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
        power.require(len(encoded) <= 128 * 1024, "bmc_authority_record_limit")
        return {"record": encoded}

    def _base(self):
        return {"version": 1, "targetNamespace": self.target, "authorityNamespaceUid": self.namespace_uid}

    def _create(self, name, record):
        manifest = {"apiVersion": "v1", "kind": "ConfigMap",
                    "metadata": {"name": name, "namespace": self.namespace,
                                 "labels": {"troshka.redhat.com/bmc-authority": "v1"}},
                    "data": self._encode(record)}
        value = self.api.request("POST", "ConfigMap", self.namespace, body=manifest)
        power.require(value["metadata"]["name"] == name and self._decode(value) == record,
                      "bmc_authority_creation_unverified")
        return value

    def _registry(self, create=False):
        self._check_namespace()
        value = self.api.find("ConfigMap", self.namespace, self.registry_name)
        if value is None and create:
            value = self._create(self.registry_name, {**self._base(), "active": None})
        if value is None:
            return None, None
        record = self._decode(value)
        power.require(set(record) == {*self._base(), "active"}, "bmc_authority_record_invalid")
        return value, record

    def assert_drained(self):
        _, registry = self._registry()
        power.require(registry is None or registry["active"] is None, "bmc_authority_unresolved")

    def reconcile_completed(self):
        """Repair interrupted registry release without replaying workload writes."""
        _, registry = self._registry()
        if registry is None or registry["active"] is None:
            return
        command = registry["active"]
        _, record = self.read(command)
        if record.get("state") == "complete":
            self.release(command)  # Revalidates returned steps and uses registry UID/RV CAS.

    def _patch(self, value, record):
        result = self.api.patch(value, [{"op": "add", "path": "/data", "value": self._encode(record)}])
        power.require(result["metadata"]["uid"] == value["metadata"]["uid"]
                      and self._decode(result) == record, "bmc_authority_write_unverified")
        return result

    def admit(self, command, operator):
        from helpers.bmc_mutation_journal import _validate_command

        _validate_command(command)
        value, registry = self._registry(create=True)
        previous = self.api.find("ConfigMap", self.namespace, self._name(command))
        if previous is not None:
            record = self._decode(previous)
            power.require(record.get("identity") == command, "bmc_authority_command_changed")
            self._complete(record)
            if registry["active"] == command:
                self.release(command)
            return False
        power.require(registry["active"] is None, "bmc_authority_unresolved")
        registry["active"] = deepcopy(command)
        self._patch(value, registry)  # Retain intent before a possibly ambiguous POST.
        self._create(self._name(command), {
            **self._base(), "identity": deepcopy(command), "operator": deepcopy(operator),
            "state": "active", "steps": [],
        })
        return True

    def read(self, command):
        self._check_namespace()
        value = self.api.find("ConfigMap", self.namespace, self._name(command))
        power.require(value is not None, "bmc_authority_record_missing")
        record = self._decode(value)
        power.require(record.get("identity") == command, "bmc_authority_command_changed")
        return value, record

    def _complete(self, record):
        power.require(record.get("state") == "complete" and isinstance(record.get("steps"), list)
                      and all(s.get("state") == "returned" for s in record["steps"]),
                      "bmc_authority_unresolved")

    def write(self, value, record):
        self._check_namespace()
        previous = self._decode(value)
        immutable = ("version", "targetNamespace", "authorityNamespaceUid", "identity", "operator")
        power.require(all(previous[k] == record[k] for k in immutable)
                      and previous["state"] == "active" and record["state"] in {"active", "complete"},
                      "bmc_authority_command_changed")
        power.require(len(record["steps"]) >= len(previous["steps"]), "bmc_authority_steps_changed")
        for index, old in enumerate(previous["steps"]):
            new = record["steps"][index]
            power.require(new == old or (old["state"] == "dispatched" and new["state"] == "returned"
                          and {k: v for k, v in new.items() if k not in {"state", "result"}}
                          == {k: v for k, v in old.items() if k != "state"}), "bmc_authority_steps_changed")
        if record["state"] == "complete":
            self._complete(record)
        return self._patch(value, record)

    def release(self, command):
        value, registry = self._registry()
        power.require(registry is not None and registry["active"] == command,
                      "bmc_authority_command_changed")
        _, record = self.read(command)
        self._complete(record)
        registry["active"] = None
        self._patch(value, registry)
