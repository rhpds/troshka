"""BMC command records must not wedge origin-checkpoint ownership checks.

The virtual BMC owns its immutable request ConfigMaps with a single
TroshkaProject reference that omits the controller flag. The generic ownership
walk rejected them (``managed_ownership_unverified``), which refused every later
checkpoint ack in that namespace and permanently held media eject / agent-ISO
insert with ``origin_checkpoint_pending``.
"""

from copy import deepcopy

import pytest

from helpers import managed_power as power
from helpers import native_custody as custody

from tests.test_managed_power import resource

LABEL = "troshka.redhat.com/bmc-command-request"


def case():
    root = resource("TroshkaProject", "project")
    command = resource("ConfigMap", "bmc-command-" + "a" * 32, root)
    command["metadata"].update(
        immutable=True,
        labels={LABEL: "v1", "troshka.redhat.com/bmc-command-observed": "true"},
        annotations={"troshka.redhat.com/bmc-command-response": "{}"},
    )
    command["data"] = {"command": '{"action":"insert"}'}
    # The BMC pod emits this owner without the controller flag (command_client).
    command["metadata"]["ownerReferences"][0].pop("controller")
    command.pop("spec", None)
    command.pop("status", None)
    return root, command, {root["metadata"]["uid"]: root, command["metadata"]["uid"]: command}


def test_owned_command_record_is_retained_custody_and_verifies():
    root, command, by_uid = case()
    assert custody.command_request(command, by_uid)
    assert power.cleanup_bootstrap(command, by_uid) == {"custody": custody.identity(command)}
    power.verify_chain(command, root, by_uid)


@pytest.mark.parametrize(
    "change", ["mutable", "label", "name", "data", "binary", "owner", "owner_uid", "namespace"]
)
def test_shape_changes_are_not_exempted(change):
    root, command, by_uid = case()
    value = deepcopy(command)
    if change == "mutable":
        value["metadata"]["immutable"] = False
    elif change == "label":
        value["metadata"]["labels"] = {LABEL: "v2"}
    elif change == "name":
        value["metadata"]["name"] = "not-a-command"
    elif change == "data":
        value["data"]["extra"] = "value"
    elif change == "binary":
        value["binaryData"] = {"x": "eA=="}
    elif change == "owner":
        value["metadata"]["ownerReferences"][0]["kind"] = "TroshkaVM"
    elif change == "owner_uid":
        value["metadata"]["ownerReferences"][0]["uid"] = "other-root"
    else:
        value["metadata"]["namespace"] = "other"
    assert not custody.command_request(value, by_uid)
    assert power.cleanup_bootstrap(value, by_uid) is None
    with pytest.raises(power.ManagedPowerError, match="managed_ownership_unverified"):
        power.verify_chain(value, root, by_uid)
