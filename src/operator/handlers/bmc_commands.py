"""Bounded request polling on the existing project watch; no ConfigMap watch."""

import os

import kopf
from helpers.bmc_command_handler import poll
from helpers.managed_power import PowerClient


@kopf.on.timer("troshka.redhat.com", "v1alpha1", "troshkaprojects", interval=2.0)
async def bmc_command_poll(namespace, body, **_):
    from helpers.bmc_command_authority import configured

    api = PowerClient()
    authority = configured(api, namespace)
    if authority is not None:
        authority.reconcile_completed()
    if os.environ.get("BMC_COMMANDS_ENABLED", "false").lower() == "true":
        await _media_support(api, namespace, body)
    await poll(api, namespace)


async def _media_support(api, namespace, body):
    from helpers.bmc import command_mode
    from helpers.bmc_command_authority import configured
    from helpers.bmc_media_bootstrap import ensure
    from helpers.managed_power import require, root_for

    deployment = api.find("Deployment", namespace, "bmc-" + namespace.removeprefix("troshka-"))
    if not command_mode(deployment):
        return  # Legacy producers require a separate verified cutover.
    root = root_for(body, namespace, api)
    children = api.rows("TroshkaVM", namespace)
    if not any(child.get("spec", {}).get("bmcEnabled") is True and any(
        ref.get("kind") == "TroshkaProject" and ref.get("uid") == root["metadata"]["uid"]
        for ref in child["metadata"].get("ownerReferences", [])
    ) for child in children):
        return
    authority = configured(api, namespace)
    require(authority is not None, "bmc_authority_config_required")
    await ensure(api, root, authority)
