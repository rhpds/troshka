"""Cleanup cannot silently overlook external evidence or namespace retention."""

import asyncio

import pytest
from helpers import bmc_mutation_journal as journal
from helpers import managed_power as power
from helpers import native_namespace_cleanup as cleanup

from tests.test_bmc_command_authority import StoreAPI
from tests.test_bmc_namespace_hold import FINALIZER, finalize
from tests.test_managed_power import resource
from tests.test_native_namespace_cleanup import ack, mark
from tests.test_native_origin_drain import case
from tests.test_native_origin_drain import (
    operator_identity as operator_identity_fixture,
)

operator_identity = operator_identity_fixture


def configured_case(monkeypatch):
    from helpers.bmc_command_authority import Authority

    monkeypatch.setenv("POD_NAMESPACE", "operators")
    monkeypatch.setenv("BMC_COMMAND_AUTHORITY_NAMESPACE_UID", "operators-uid")
    _, original = case()
    api = StoreAPI([*original.values.values(), resource("Namespace", "operators")])
    finalize(api)
    authority = Authority(api, "operators", "operators-uid", "ns")
    command = {"uid": "cmd", "namespaceUid": "ns-uid", "rootUid": "project-uid", "requestDigest": "a" * 64}
    return api, authority, command


def test_external_debt_blocks_namespace_ack_even_after_target_replacement(monkeypatch):
    api, authority, command = configured_case(monkeypatch)
    authority.admit(command, {})
    api.values["Namespace", "ns"]["metadata"]["uid"] = "replacement"
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        journal.assert_drained(api, "ns")


def test_completed_commands_allow_qualified_cleanup_to_release_only_own_hold(monkeypatch):
    api, authority, command = configured_case(monkeypatch)
    authority.admit(command, {})
    value, record = authority.read(command)
    record["state"] = "complete"
    authority.write(value, record)
    # Simulate a lost completion response / crash before registry release.
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "false")
    api.values["Namespace", "ns"]["spec"]["finalizers"] = ["kubernetes", FINALIZER, "other.example/hold"]
    mark(api)
    asyncio.run(cleanup.acknowledge(api, "ns"))
    assert ack(api)
    assert api.values["Namespace", "ns"]["spec"]["finalizers"] == ["kubernetes", "other.example/hold"]


def test_missing_authority_configuration_cannot_ignore_existing_hold(monkeypatch):
    monkeypatch.delenv("BMC_COMMAND_AUTHORITY_NAMESPACE_UID", raising=False)
    _, api = case()
    api.values["Namespace", "ns"]["spec"]["finalizers"] = [FINALIZER]
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_config_required"):
        journal.assert_drained(api, "ns")


def test_disabling_new_commands_keeps_existing_debt_visible(monkeypatch):
    api, authority, command = configured_case(monkeypatch)
    monkeypatch.setenv("BMC_COMMANDS_ENABLED", "false")
    authority.admit(command, {})
    with pytest.raises(power.ManagedPowerError, match="bmc_authority_unresolved"):
        journal.assert_drained(api, "ns")
