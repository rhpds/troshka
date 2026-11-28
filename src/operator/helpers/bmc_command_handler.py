"""Execute immutable requests and publish bounded responses from retained evidence."""

import json
import logging
import os

from helpers import managed_power as power
from helpers.bmc_command_actions import perform
from helpers.bmc_command_authority import configured
from helpers.bmc_command_requests import prepare
from helpers.bmc_external_executor import execute

LABEL = "troshka.redhat.com/bmc-command-request"
RESPONSE = "troshka.redhat.com/bmc-command-response"
OBSERVED = "troshka.redhat.com/bmc-command-observed"
logger = logging.getLogger(__name__)
_cursors = {}


async def poll(api, namespace):
    if os.environ.get("BMC_COMMANDS_ENABLED", "false").lower() != "true":
        return
    try:
        requests, continuation = api.bmc_requests(namespace, _cursors.get(namespace))
    except Exception:
        _cursors.pop(namespace, None)  # Expired snapshots restart discovery, never execution.
        raise
    if continuation:
        _cursors[namespace] = continuation
    else:
        _cursors.pop(namespace, None)
    for request in requests:
        try:
            await reconcile(api, request)
        except power.ManagedPowerError as error:
            if str(error) == "bmc_request_invalid":
                labels = dict(request["metadata"].get("labels", {}))
                labels[OBSERVED] = "invalid"
                api.patch(request, [{"op": "add", "path": "/metadata/labels", "value": labels}])
            else:
                logger.warning("BMC request remains pending in %s", namespace)
        except Exception:  # noqa: BLE001 -- preserve pending state after transport failure
            logger.warning("BMC request observation failed in %s", namespace)


def _outcome(authority, command):
    try:
        _, record = authority.read(command)
        if record.get("state") == "complete":
            return record["outcome"]
    except Exception:  # noqa: BLE001 -- an unreadable outcome is never success
        return {"state": "unresolved", "reason": "bmc_operation_unresolved"}
    return {"state": "unresolved", "reason": "bmc_operation_unresolved"}


def _respond(api, original, command, outcome):
    meta = original["metadata"]
    current = api.get("ConfigMap", meta["namespace"], meta["name"])
    power.require(current["metadata"]["uid"] == meta["uid"] and current.get("immutable") is True
                  and current.get("data") == original["data"]
                  and current["metadata"].get("ownerReferences") == meta.get("ownerReferences"),
                  "bmc_request_replaced")
    encoded = json.dumps({"uid": command["uid"], "requestDigest": command["requestDigest"], "outcome": outcome},
                         sort_keys=True, separators=(",", ":"))
    annotations = dict(current["metadata"].get("annotations", {}))
    labels = dict(current["metadata"].get("labels", {}))
    if annotations.get(RESPONSE) == encoded and labels.get(OBSERVED) == "true":
        return
    annotations[RESPONSE] = encoded
    labels[OBSERVED] = "true"
    api.patch(current, [{"op": "add", "path": "/metadata/annotations", "value": annotations},
                        {"op": "add", "path": "/metadata/labels", "value": labels}])


async def reconcile(api, request):
    if os.environ.get("BMC_COMMANDS_ENABLED", "false").lower() != "true":
        return
    if request.get("metadata", {}).get("labels", {}).get(LABEL) != "v1":
        return
    prepared = prepare(api, request)
    authority = configured(api, request["metadata"]["namespace"])
    power.require(authority is not None, "bmc_authority_config_required")

    async def action(session):
        # Actor and VM identity may have changed while waiting for the root lock.
        return perform(session, prepare(api, request))

    try:
        outcome = await execute(api, prepared["root"], prepared["command"], action, authority)
    except Exception:  # noqa: BLE001 -- report durable failure/uncertainty without replay
        outcome = _outcome(authority, prepared["command"])
    _respond(api, request, prepared["command"], outcome)
