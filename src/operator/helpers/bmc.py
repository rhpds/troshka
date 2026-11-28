import json
import os

_IMAGE_TAG = os.environ.get("IMAGE_TAG", "latest")
SUSHY_IMAGE = f"quay.io/redhat-gpte/troshka-bmc:{_IMAGE_TAG}"

# Deployment-level annotation recording which node set the sushy Deployment was
# built for. The project reconcile (``_ensure_bmc_deployment``) compares this
# against the current desired signature to decide whether the running emulator
# is stale (e.g. created from a single VM by the per-VM path and now missing the
# other control-plane nodes) and needs patching to serve the full set.
BMC_SIGNATURE_ANNOTATION = "troshka.redhat.com/bmc-signature"


def bmc_role_rules(commands=False):
    rules = [
        {"apiGroups": ["kubevirt.io"], "resources": ["virtualmachines"],
         "verbs": ["get", "list"] if commands else ["get", "list", "patch"]},
        {"apiGroups": ["kubevirt.io"], "resources": ["virtualmachineinstances"],
         "verbs": ["get", "list"] if commands else ["get", "list", "patch", "delete"]},
        {"apiGroups": ["cdi.kubevirt.io"], "resources": ["datavolumes"],
         "verbs": ["get", "list"] if commands else ["create", "get", "list", "delete"]},
        {"apiGroups": [""], "resources": ["persistentvolumeclaims"], "verbs": ["get", "list"]},
    ]
    if commands:
        rules.append({"apiGroups": [""], "resources": ["configmaps"], "verbs": ["create", "get"]})
    return rules


def command_mode(existing):
    """Never switch an existing emulator's transport during topology reconciliation."""
    if existing is None:
        return os.environ.get("BMC_COMMANDS_ENABLED", "false").lower() == "true"
    if not isinstance(existing, dict):
        from kubernetes import client

        existing = client.ApiClient().sanitize_for_serialization(existing)
    containers = existing.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    return any(e.get("name") == "SUSHY_COMMANDS_ENABLED" and e.get("value") == "true"
               for c in containers if c.get("name") == "sushy" for e in c.get("env", []))


def command_identity(namespace):
    from helpers import managed_power as power
    from helpers.bmc_command_authority import configured

    context = power._context.get()
    power.require(context is not None and context[1] == namespace, "managed_producer_context_required")
    root, _, api = context
    power.assert_running(namespace, root["metadata"]["uid"])
    authority = configured(api, namespace)
    power.require(authority is not None, "bmc_authority_config_required")
    from helpers.bmc_media_bootstrap import read

    ns = api.get("Namespace", None, namespace)
    return {"rootName": root["metadata"]["name"], "rootUid": root["metadata"]["uid"],
            "namespaceUid": ns["metadata"]["uid"], "media": read(api, root, authority)}


def command_env(identity):
    from helpers.managed_power import require

    require(set(identity) in ({"rootName", "rootUid", "namespaceUid"}, {"rootName", "rootUid", "namespaceUid", "media"})
            and all(isinstance(identity[k], str) and identity[k] for k in ("rootName", "rootUid", "namespaceUid")), "bmc_identity_invalid")
    env = [
        {"name": "SUSHY_COMMANDS_ENABLED", "value": "true"},
        {"name": "SUSHY_ROOT_NAME", "value": identity["rootName"]},
        {"name": "SUSHY_ROOT_UID", "value": identity["rootUid"]},
        {"name": "SUSHY_NAMESPACE_UID", "value": identity["namespaceUid"]},
        *[{"name": name, "valueFrom": {"fieldRef": {"apiVersion": "v1", "fieldPath": field}}}
          for name, field in (("POD_NAME", "metadata.name"), ("POD_UID", "metadata.uid"))],
    ]
    if "media" in identity:
        media = identity["media"]
        require(set(media) == {"name", "secretUid", "serviceUid", "keySha256"}
                and all(isinstance(v, str) and v for v in media.values()), "bmc_identity_invalid")
        env.extend([
            {"name": "SUSHY_MEDIA_KEY", "valueFrom": {"secretKeyRef": {"name": media["name"], "key": "key"}}},
            {"name": "SUSHY_MEDIA_KEY_SHA256", "value": media["keySha256"]},
            {"name": "SUSHY_MEDIA_SERVICE", "value": media["name"]},
            {"name": "SUSHY_MEDIA_SERVICE_UID", "value": media["serviceUid"]},
        ])
    return env


def _bmc_maps(bmc_vms):
    """Build (vm_map, bmc_ips, system_ips) from the full BMC-enabled VM list.

    ``vm_map``: {system_id -> kubevirt VM name} (system_id = domainUuid when
    known, else the derived kv name). ``bmc_ips``: every VM's BMC IP.
    ``system_ips``: {system_id -> BMC IP}, so the emulator can return a per-IP
    scoped Systems collection (one system per BMC IP) exactly like troshkad's
    per-VM sushy instances — keeping the shared install client (``Members[0]``)
    correct for multi-node clusters.
    """
    vm_map = {}
    bmc_ips = []
    system_ips = {}
    for vm in bmc_vms:
        domain_uuid = vm.get("domainUuid", "")
        kv_name = f"troshka-vm-{vm.get('vmId', '')[:8]}"
        system_id = domain_uuid if domain_uuid else kv_name
        vm_map[system_id] = kv_name
        if vm.get("bmcIp"):
            bmc_ips.append(vm["bmcIp"])
            system_ips[system_id] = vm["bmcIp"]
    return vm_map, bmc_ips, system_ips


def bmc_signature(bmc_vms):
    """Stable signature of the served (system_id, BMC IP) set for drift checks."""
    _, _, system_ips = _bmc_maps(bmc_vms)
    return ",".join(f"{sid}={system_ips[sid]}" for sid in sorted(system_ips))


def build_bmc_deployment(
    project_name, namespace, bmc_vms, bmc_network_nad, credentials, *, command_identity=None
):
    dep_name = f"bmc-{project_name}"

    vm_map, bmc_ips, system_ips = _bmc_maps(bmc_vms)

    env = [
        {"name": "SUSHY_VM_MAP", "value": json.dumps(vm_map)},
        {"name": "SUSHY_NAMESPACE", "value": namespace},
        {"name": "SUSHY_LISTEN_PORT", "value": "8000"},
    ]
    if command_identity is not None:
        env.extend(command_env(command_identity))

    storage_class = os.environ.get("SUSHY_STORAGE_CLASS", "")
    if storage_class:
        env.append({"name": "SUSHY_STORAGE_CLASS", "value": storage_class})

    if bmc_ips:
        env.append({"name": "SUSHY_BMC_IPS", "value": ",".join(bmc_ips)})

    if system_ips:
        env.append({"name": "SUSHY_SYSTEM_IPS", "value": json.dumps(system_ips)})

    if credentials.get("username") and credentials.get("password"):
        env.append(
            {
                "name": "SUSHY_USERNAME",
                "value": credentials["username"],
            }
        )
        env.append(
            {
                "name": "SUSHY_PASSWORD",
                "value": credentials["password"],
            }
        )

    labels = {
        "app": "troshka-bmc",
        "troshka-project": project_name,
    }
    pod_labels = dict(labels)
    if command_identity is not None:
        from helpers.bmc_media_bootstrap import ROOT_LABEL

        pod_labels[ROOT_LABEL] = command_identity["rootUid"]

    annotations = {
        "k8s.v1.cni.cncf.io/networks": bmc_network_nad,
    }

    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": dep_name,
            "namespace": namespace,
            "labels": labels,
            "annotations": {BMC_SIGNATURE_ANNOTATION: bmc_signature(bmc_vms)},
        },
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": labels},
            "template": {
                "metadata": {
                    "labels": pod_labels,
                    "annotations": annotations,
                },
                "spec": {
                    "serviceAccountName": "troshka-bmc",
                    "containers": [
                        {
                            "name": "sushy",
                            "image": SUSHY_IMAGE,
                            "imagePullPolicy": "Always",
                            "ports": [
                                {
                                    "containerPort": 8000,
                                    "protocol": "TCP",
                                },
                                {
                                    "containerPort": 8443,
                                    "protocol": "TCP",
                                },
                            ],
                            "env": env,
                            "securityContext": {
                                "capabilities": {"add": ["NET_ADMIN", "NET_RAW"]},
                                "privileged": True,
                            },
                            "resources": {
                                "requests": {
                                    "cpu": "100m",
                                    "memory": "128Mi",
                                },
                                "limits": {
                                    "cpu": "500m",
                                    "memory": "256Mi",
                                },
                            },
                        }
                    ],
                },
            },
        },
    }
