import copy
import logging
import os
import random
import re
import uuid
from pathlib import Path

import yaml  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

_DEFAULT_TEMPLATES_DIR = os.path.join(
    os.path.dirname(__file__), "..", "..", "templates"
)
_STORAGE_EDGE_STROKE = "rgba(251,191,36,0.6)"
_NETWORK_EDGE_STROKE = "rgba(34,211,238,0.5)"

# Topology "content" sections carried verbatim from a template into the resolved
# form. Both resolve_template (quickstart by id) and resolve_inline_template
# (normal import) MUST copy the same set, or a quickstart silently drops entries
# (e.g. showroom). Keep this the single source of truth for that list.
_TEMPLATE_CONTENT_SECTIONS = (
    "ocp",
    "dns_records",
    "disconnected",
    "bastion_services",
    "start_order",
    "hidden_nodes",
    "pull_through_registry",
    "clock_target",
    "showroom",
    "workloads",
    "requirements_content",
    "workloadsDone",
    "cephCluster",
)

# Default Virtual BMC lab network CIDR when a template omits an explicit BMC net.
_DEFAULT_BMC_CIDR = "192.168.100.0/24"  # NOSONAR — lab BMC network default


def normalize_ocp_section(ocp: dict | list | None) -> list[dict]:
    """Normalize the template ``ocp:`` section to a list of cluster dicts.

    Accepts the legacy singular mapping (wrapped into a one-element list) or
    the new list form. Each cluster is guaranteed a ``name`` (from ``name`` or
    legacy ``cluster_name``, default ``"ocp"``).
    """
    if not ocp:
        return []
    entries = [ocp] if isinstance(ocp, dict) else list(ocp)
    clusters = []
    for entry in entries:
        c = dict(entry)
        c["name"] = c.get("name") or c.get("cluster_name") or "ocp"
        c.pop("cluster_name", None)
        clusters.append(c)
    return clusters


def _normalize_disk_spec(disk: dict) -> dict:
    """Map template snake_case disk keys to topology camelCase (sizeGb, ocpMount)."""
    if not isinstance(disk, dict):
        return {"sizeGb": 50}
    out: dict = {}
    size = disk.get("sizeGb", disk.get("size_gb"))
    if size is not None:
        out["sizeGb"] = size
    bus = disk.get("bus")
    if bus is not None:
        out["bus"] = bus
    if disk.get("bootable"):
        out["bootable"] = True
    mount = disk.get("ocpMount", disk.get("ocp_mount"))
    if mount:
        out["ocpMount"] = mount
    return out


def normalize_cluster_disks(cluster: dict) -> dict:
    """Upgrade legacy single-disk clusters to per-role disk lists; default networkIds.

    Legacy ``controlPlaneDisk``/``workerDisk`` (GB int) become a one-element
    bootable list. Explicit ``controlPlaneDisks``/``workerDisks`` pass through
    with snake_case disk keys (``size_gb``, ``ocp_mount``) converted to camelCase.
    Accepts both camelCase (controlPlaneDisks) and snake_case (control_plane_disks)
    from exported templates. Aligns the legacy single-disk int with the first
    list entry so sizing remains consistent.
    """
    out = dict(cluster)
    for camel, snake, legacy, default_gb in (
        ("controlPlaneDisks", "control_plane_disks", "controlPlaneDisk", 120),
        ("workerDisks", "worker_disks", "workerDisk", 100),
    ):
        disks = out.get(camel) or out.get(snake)
        if disks:
            out[camel] = [_normalize_disk_spec(d) for d in disks]
        else:
            gb = out.get(legacy) or default_gb
            out[camel] = [{"sizeGb": gb, "bootable": True}]
        first = out[camel][0] if out[camel] else None
        if first and first.get("sizeGb") is not None:
            out[legacy] = first["sizeGb"]
        out.pop(snake, None)
    out.setdefault("networkIds", out.get("networkIds") or [])
    return out


# --- OCP install-method selector (bastion vs in-cluster ops pod) -----------
# ``install_via`` is a per-PROJECT choice of HOW OCP is installed and is
# distinct from ``install_method`` (the agent installer TYPE). Valid values are
# "bastion" (install from a bastion VM) and "pod" (in-cluster ops pod). It is
# persisted on the generated topology as ``topology["ocpInstallVia"]`` so both
# project-creation (customize_topology) and deploy-time code can read it.
# "manual" = the operator hand-runs the install (see the manual ABI guide).
# Troshka must not attach an install monitor for it: there is no ops pod and no
# bastion-driven install.log, so a monitor can only flip a healthy hand-built
# cluster to ``error``.
_OCP_INSTALL_VIA_VALUES = ("bastion", "pod", "manual")


def _normalize_install_via(value) -> str:
    """Coerce ``value`` to a valid install_via; anything invalid -> ``"pod"``."""
    v = str(value or "").strip().lower()
    return v if v in _OCP_INSTALL_VIA_VALUES else "pod"


def _ocp_install_via_default() -> str:
    """Config default for ``install_via`` (``ocp.install_via_default``).

    Falls back to the legacy boolean ``ocp.install_via_pod`` for one release
    (``true`` -> ``"pod"``) when no explicit default is set, else ``"pod"``.
    """
    try:
        from app.core.config import config as app_config

        ocp_cfg = getattr(app_config, "ocp", None)
        if ocp_cfg is not None:
            explicit = getattr(ocp_cfg, "install_via_default", None)
            if explicit:
                return _normalize_install_via(explicit)
            if getattr(ocp_cfg, "install_via_pod", False):
                return "pod"
    except (ImportError, AttributeError) as exc:
        logger.debug("install_via default config lookup failed: %s", exc, exc_info=True)
    return "pod"


def resolve_install_via(source: dict, default: str | None = None) -> str:
    """Resolve a per-project ``install_via`` from a template/request dict.

    Reads the ``install_via`` key (NOT ``install_method``) and validates it to
    "bastion"|"pod". Falls back to ``default`` (or the config default) when the
    key is absent, and to ``"pod"`` when the value is invalid.
    """
    if default is None:
        default = _ocp_install_via_default()
    raw = source.get("install_via")
    if raw is None:
        return _normalize_install_via(default)
    return _normalize_install_via(raw)


def is_manual_install(topology: dict) -> bool:
    """True when the operator hand-runs the OCP install inside the project."""
    return ocp_install_via(topology) == "manual"


def ocp_install_via(topology: dict) -> str:
    """Read the OCP install method persisted on a topology.

    Returns ``topology["ocpInstallVia"]`` (validated) when set, else the config
    default. Deploy-time code (``_should_use_ops_pod``) and ``customize_topology``
    call this to decide the bastion-vs-ops-pod install path.
    """
    raw = (topology or {}).get("ocpInstallVia")
    if raw is None:
        return _ocp_install_via_default()
    return _normalize_install_via(raw)


# Canonical bastion shape used when stock OCP templates are bastionless but the
# project opts into ``install_via: bastion`` (Plan 4b retained that path).
_BASTION_PREFERRED_HOST = 50
_FALLBACK_CLUSTER_CIDR = "10.0.0.0/24"  # NOSONAR — RFC1918 lab default
_BASTION_VM_DEFAULTS = {
    "role": "bastion",
    "vcpus": 2,
    "ram_gb": 4,
    "os": "rhel",
    "disks": [{"size_gb": 80}],
}
_BASTION_TERMINAL_TAB = {
    "name": "Bastion Terminal",
    "type": "terminal",
    "vm": "bastion",
    "network": "cluster",
}


def _resolved_has_bastion_vm(vms: dict) -> bool:
    if "bastion" in vms:
        return True
    return any(cfg.get("role") == "bastion" for cfg in vms.values())


def _cluster_and_bmc_net_names(networks: dict) -> tuple[str, str]:
    """Return (cluster_net_name, bmc_net_name) from a template networks dict."""
    cluster_name = ""
    bmc_name = ""
    for name, cfg in (networks or {}).items():
        cfg = cfg or {}
        if cfg.get("type") == "bmc" or name == "bmc":
            if not bmc_name:
                bmc_name = name
            continue
        if not cluster_name or cfg.get("gateway"):
            cluster_name = name
    if not cluster_name:
        raise ValueError(
            "install_via='bastion' requires a cluster network in the template"
        )
    if not bmc_name:
        raise ValueError("install_via='bastion' requires a BMC network in the template")
    return cluster_name, bmc_name


def _collect_nic_ips_on_network(resolved: dict, network_name: str) -> set[str]:
    used: set[str] = set()
    for _, vm_cfg in template_vm_definitions(resolved):
        for nic in vm_cfg.get("nics") or []:
            if nic.get("network") == network_name and nic.get("ip"):
                used.add(str(nic["ip"]))
    return used


def _collect_ocp_vip_ips(resolved: dict) -> set[str]:
    used: set[str] = set()
    for cluster in normalize_ocp_section(resolved.get("ocp")):
        for key in ("api_vip", "ingress_vip"):
            if cluster.get(key):
                used.add(str(cluster[key]))
    return used


def _collect_dns_record_ips(resolved: dict, network_name: str) -> set[str]:
    net_cfg = (resolved.get("networks") or {}).get(network_name) or {}
    return {str(rec["ip"]) for rec in net_cfg.get("dns_records") or [] if rec.get("ip")}


def _collect_used_host_ips(resolved: dict, network_name: str) -> set[str]:
    """IPs already claimed on ``network_name`` (VM NICs + OCP VIPs + DNS)."""
    return (
        _collect_nic_ips_on_network(resolved, network_name)
        | _collect_ocp_vip_ips(resolved)
        | _collect_dns_record_ips(resolved, network_name)
    )


def _pick_bastion_cluster_ip(resolved: dict, cluster_net: str) -> str:
    """Prefer .50 on the cluster CIDR; otherwise the first free host address."""
    import ipaddress

    net_cfg = (resolved.get("networks") or {}).get(cluster_net) or {}
    cidr = net_cfg.get("cidr") or _FALLBACK_CLUSTER_CIDR
    network = ipaddress.ip_network(cidr, strict=False)
    used = _collect_used_host_ips(resolved, cluster_net)
    preferred = ipaddress.ip_address(
        f"{network.network_address + _BASTION_PREFERRED_HOST}"
    )
    if preferred in network and str(preferred) not in used:
        return str(preferred)
    for host in network.hosts():
        if str(host) not in used:
            return str(host)
    raise ValueError(f"No free IP on {cluster_net} ({cidr}) for an injected bastion VM")


def _rewrite_showroom_tabs_for_bastion(resolved: dict, cluster_net: str) -> None:
    """Swap bastionless cluster-terminal tabs for a bastion SSH terminal tab."""
    showroom = resolved.get("showroom")
    if not isinstance(showroom, dict):
        return
    tabs = showroom.get("tabs")
    if not isinstance(tabs, list):
        return
    tab = {**_BASTION_TERMINAL_TAB, "network": cluster_net}
    new_tabs: list = []
    replaced = False
    for t in tabs:
        if isinstance(t, dict) and (
            t.get("target") == "clusters"
            or (t.get("type") == "terminal" and t.get("vm") == "bastion")
        ):
            if not replaced:
                new_tabs.append(tab)
                replaced = True
            continue
        new_tabs.append(t)
    if not replaced:
        new_tabs.insert(0, tab)
    showroom["tabs"] = new_tabs


def ensure_bastion_for_install_via(resolved: dict, install_via: str) -> bool:
    """Inject a bastion VM def when ``install_via=bastion`` and none exists.

    Stock OCP templates are bastionless (ops-pod default). Selecting Bastion in
    the wizard must still materialize the classic bastion shape so image/ISO
    attach + cloud-init bake have a VM to target. Idempotent when a bastion is
    already declared. Returns True when a VM was injected.
    """
    if _normalize_install_via(install_via) != "bastion":
        return False
    vms = resolved.setdefault("vms", {})
    if not isinstance(vms, dict):
        raise ValueError("template vms must be a mapping")
    if _resolved_has_bastion_vm(vms):
        return False
    cluster_net, bmc_net = _cluster_and_bmc_net_names(resolved.get("networks") or {})
    bastion_ip = _pick_bastion_cluster_ip(resolved, cluster_net)
    vms["bastion"] = {
        **_BASTION_VM_DEFAULTS,
        "nics": [
            {"network": cluster_net, "ip": bastion_ip},
            {"network": bmc_net},
        ],
    }
    _rewrite_showroom_tabs_for_bastion(resolved, cluster_net)
    return True


_CP_SIZE_DEFAULTS = {"cpu": 8, "memory": 32768, "disk": 120}
_WORKER_SIZE_DEFAULTS = {"cpu": 4, "memory": 8192, "disk": 100}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "ocp").lower()).strip("-") or "ocp"


def _ansible_group(cfg):
    return cfg.get("tags", {}).get("AnsibleGroup", "")


def _is_control_plane(cfg):
    return cfg.get("role") == "control-plane" or "controllers" in _ansible_group(cfg)


def _is_worker(cfg):
    return cfg.get("role") == "worker" or "workers" in _ansible_group(cfg)


def _count_cluster_roles(cluster_name, vms_def, single_cluster):
    cp = wk = 0
    for cfg in (vms_def or {}).values():
        if cfg.get("os", "rhcos") != "rhcos":
            continue
        if not single_cluster and cfg.get("cluster") != cluster_name:
            continue
        if _is_control_plane(cfg):
            cp += 1
        elif _is_worker(cfg):
            wk += 1
    return cp, wk


def _infer_type(cp, wk):
    if cp <= 1 and wk == 0:
        return "sno"
    if wk == 0:
        return "compact"
    return "standard"


def _coerce_workers(workers, fallback: int) -> int:
    """Coerce an explicit ``workers:`` value to int, falling back on bad input."""
    if workers is None:
        return fallback
    try:
        return int(workers)
    except (TypeError, ValueError):
        return fallback


def _cluster_network_names(entry):
    if "networks" in entry:
        return entry["networks"]
    return list(
        dict.fromkeys(
            nic["network"]
            for cfg in (entry.get("nodes") or {}).values()
            for nic in (cfg.get("nics") or [])
            if nic.get("network")
        )
    )


def _apply_topology_cluster_optionals(entry, cluster_obj, normalized, install_workers):
    """Attach optional distribution / disks / networks onto a cluster object."""
    from app.services.ocp.client_mirror import normalize_distribution

    dist = entry.get("distribution")
    if dist:
        cluster_obj["ocpDistribution"] = normalize_distribution(dist)
    if install_workers is not None:
        cluster_obj["installWorkers"] = install_workers
    if normalized.get("controlPlaneDisks"):
        cluster_obj["controlPlaneDisks"] = normalized["controlPlaneDisks"]
    if normalized.get("workerDisks"):
        cluster_obj["workerDisks"] = normalized["workerDisks"]
    if normalized.get("networkIds"):
        cluster_obj["networkIds"] = normalized["networkIds"]
    network_names = _cluster_network_names(entry)
    if network_names or "networks" in entry:
        cluster_obj["_networkNames"] = network_names
    if entry.get("vm_defaults"):
        cluster_obj["vmDefaults"] = copy.deepcopy(entry["vm_defaults"])


def _cluster_memory_mib(entry, role, default):
    """Accept explicit GiB and legacy MiB without silently resolving conflicts."""
    gib_key, mib_key = f"{role}_memory_gb", f"{role}_memory"
    if gib_key not in entry:
        return entry.get(mib_key, default)
    mib = entry[gib_key] * 1024
    if mib_key in entry and entry[mib_key] != mib:
        raise ValueError(f"Conflicting {gib_key} and {mib_key}")
    return mib


def _build_one_topology_cluster(entry, vms_def, single):
    """Build one camelCase topology cluster from a template ocp entry."""
    name = entry["name"]
    cp_count, wk_count = _count_cluster_roles(name, vms_def, single)
    ctype = entry.get("type") or _infer_type(cp_count, wk_count)
    control_plane = 1 if ctype == "sno" else 3
    workers = _coerce_workers(entry.get("workers"), wk_count)
    install_workers = entry.get("install_workers")
    if install_workers is not None:
        install_workers = _coerce_workers(install_workers, 0)

    normalized = normalize_cluster_disks(entry)
    cluster_obj = {
        "id": _slug(name),
        "name": name,
        "type": ctype,
        "controlPlane": control_plane,
        "workers": workers,
        "controlPlaneCpu": entry.get("control_plane_cpu", _CP_SIZE_DEFAULTS["cpu"]),
        "controlPlaneMemory": _cluster_memory_mib(
            entry, "control_plane", _CP_SIZE_DEFAULTS["memory"]
        ),
        # Prefer list-derived legacy ints from normalize_cluster_disks.
        "controlPlaneDisk": normalized.get(
            "controlPlaneDisk",
            entry.get("control_plane_disk", _CP_SIZE_DEFAULTS["disk"]),
        ),
        "workerCpu": entry.get("worker_cpu", _WORKER_SIZE_DEFAULTS["cpu"]),
        "workerMemory": _cluster_memory_mib(
            entry, "worker", _WORKER_SIZE_DEFAULTS["memory"]
        ),
        "workerDisk": normalized.get(
            "workerDisk",
            entry.get("worker_disk", _WORKER_SIZE_DEFAULTS["disk"]),
        ),
        "baseDomain": entry.get("base_domain", "ocp.local"),
        "apiVip": entry.get("api_vip"),
        "ingressVip": entry.get("ingress_vip"),
        "ocpVersion": entry.get("ocp_version", "4.22"),
        "pullThroughRegistry": entry.get("pull_through_registry"),
        # Cluster-level OCP flags (projected onto member VMs at deploy).
        # Defaults: recert ON for SNO (single node must regenerate certs to
        # get a unique identity), health monitoring ON for every OCP type.
        "recert": bool(entry.get("recert", ctype == "sno")),
        "monitorHealth": bool(entry.get("ocp_monitor", True)),
        "configureBastionBrowser": bool(entry.get("configure_bastion_browser", False)),
    }
    _apply_topology_cluster_optionals(entry, cluster_obj, normalized, install_workers)
    return cluster_obj


def build_topology_clusters(ocp_list: list[dict], vms_def: dict | None) -> list[dict]:
    """Build camelCase cluster objects for ``topology['clusters']``.

    Preserves controlPlaneDisks, workerDisks, and networkIds from the input
    (Task 6: cluster member fidelity). Normalizes disk lists and keeps
    network names/IDs for later resolution.
    """
    single = len(ocp_list) == 1
    out = []
    for entry in ocp_list:
        out.append(_build_one_topology_cluster(entry, vms_def, single))
    return out


def _has_role(cfg, role):
    return _is_control_plane(cfg) if role == "control-plane" else _is_worker(cfg)


def _existing_role_names(vms_def, cluster_name, role, single):
    return [
        n
        for n, c in vms_def.items()
        if c.get("os", "rhcos") == "rhcos"
        and _has_role(c, role)
        and (single or c.get("cluster") == cluster_name)
    ]


def _disk_spec_to_template(d: dict) -> dict:
    """Emit a template-format disk dict from a camelCase (or mixed) DiskSpec."""
    out = {
        "size_gb": d.get("sizeGb", d.get("size_gb", 50)),
        "bus": d.get("bus", "virtio"),
        "bootable": d.get("bootable", False),
    }
    mount = d.get("ocpMount") or d.get("ocp_mount")
    if mount:
        out["ocp_mount"] = mount
    return out


def _make_node(cluster, role, cpu, memory, disks, network_ids):
    # Emit the template-format keys that _build_vm_data actually reads (vcpus /
    # ram_gb), so count-materialized sizing survives into the final node.data
    # instead of falling back to defaults. `memory` is in MB; ram_gb is GB.
    # disks is a list of {sizeGb, bus?, bootable?}; network_ids is a list of network node IDs.
    return {
        "role": role,
        "os": "rhcos",
        "cluster": cluster["name"],
        "vcpus": cpu,
        "ram_gb": memory / 1024,
        "disks": [_disk_spec_to_template(d) for d in disks],
        "nics": [{"network": nid} for nid in (network_ids or [])],
        # Mark auto-generated so count-driven add/remove (canvas + backend) only
        # ever reaps VMs it created, never a hand-enumerated/customized member.
        "generated": True,
    }


def _topup(vms, cluster, role, want, cpu, memory, disks, network_ids, single):
    have = _existing_role_names(vms, cluster["name"], role, single)
    shortfall = want - len(have)
    if shortfall <= 0:
        return
    prefix = "cp" if role == "control-plane" else "worker"
    i = 0
    while shortfall > 0:
        name = f"{cluster['id']}-{prefix}-{i}"
        i += 1
        if name in vms:
            continue
        vms[name] = _make_node(cluster, role, cpu, memory, disks, network_ids)
        shortfall -= 1


def _inherit_disk_defaults(disks: list[dict], defaults: list[dict]) -> list[dict]:
    """Merge role defaults by disk index; fields explicitly set on a VM win."""
    inherited = []
    for index, original in enumerate(disks):
        overrides = dict(original)
        if "ocpMount" in overrides and "ocp_mount" not in overrides:
            overrides["ocp_mount"] = overrides.pop("ocpMount")
        if "sizeGb" in overrides and "size_gb" not in overrides:
            overrides["size_gb"] = overrides.pop("sizeGb")
        disk = _disk_spec_to_template(defaults[index]) if index < len(defaults) else {}
        disk.update(overrides)
        inherited.append(disk)
    return inherited


def _validate_vm_ocp_mounts(vm_name, disks):
    """Never generate a formatting mount for a VM's boot disk."""
    for index, disk in enumerate(disks):
        if (disk.get("ocp_mount") or disk.get("ocpMount")) and (
            index == 0 or disk.get("bootable")
        ):
            raise ValueError(
                f"VM '{vm_name}' disk {index}: ocp_mount cannot target a boot disk"
            )


def _canonical_vm_settings(settings):
    cfg = copy.deepcopy(settings)
    for alias, canonical in (
        ("nestedVirt", "nested_virt"),
        ("machineType", "machine_type"),
        ("legacyRootBus", "legacy_root_bus"),
        ("headless", "serial_only"),
    ):
        if alias in cfg and canonical not in cfg:
            cfg[canonical] = cfg.pop(alias)
    return cfg


def _inherit_role_settings(vms, cluster, role, defaults, single):
    prefix = "controlPlane" if role == "control-plane" else "worker"
    for name in _existing_role_names(vms, cluster["name"], role, single):
        cfg = _canonical_vm_settings(cluster.get("vmDefaults") or {})
        cfg.update(_canonical_vm_settings(vms[name]))
        cfg.setdefault("vcpus", cluster[f"{prefix}Cpu"])
        # OCP definitions store memory in MiB; VM templates use GiB.
        cfg.setdefault("ram_gb", cluster[f"{prefix}Memory"] / 1024)
        network_ids = cluster.get("_networkNames", cluster.get("networkIds", []))
        cfg.setdefault("nics", [{"network": nid} for nid in network_ids])
        disks = cfg.get("disks")
        if disks is None:
            disks = [_disk_spec_to_template(d) for d in defaults]
        cfg["disks"] = _inherit_disk_defaults(disks, defaults)
        _validate_vm_ocp_mounts(name, cfg["disks"])
        vms[name] = cfg


def materialize_cluster_vms(clusters: list[dict], vms_def: dict) -> dict:
    """Top up each cluster's control-plane/worker VMs to match its counts."""
    vms = dict(vms_def or {})
    single = len(clusters) == 1
    for cluster in clusters:
        # Normalize cluster to have controlPlaneDisks/workerDisks lists and networkIds.
        normalized = normalize_cluster_disks(cluster)

        # Use network names if available (from exported format), otherwise use resolved IDs
        network_ids = cluster.get("_networkNames", normalized.get("networkIds", []))

        _topup(
            vms,
            cluster,
            "control-plane",
            cluster["controlPlane"],
            cluster["controlPlaneCpu"],
            cluster["controlPlaneMemory"],
            normalized["controlPlaneDisks"],
            network_ids,
            single,
        )
        _topup(
            vms,
            cluster,
            "worker",
            cluster["workers"],
            cluster["workerCpu"],
            cluster["workerMemory"],
            normalized["workerDisks"],
            network_ids,
            single,
        )
        _inherit_role_settings(
            vms, cluster, "control-plane", normalized["controlPlaneDisks"], single
        )
        _inherit_role_settings(
            vms, cluster, "worker", normalized["workerDisks"], single
        )
    return vms


def _member_cluster_id(cfg, by_name, single, only_id):
    """Return the cluster id a single VM config belongs to (or None).

    Only RHCOS VMs are treated as cluster members (single- and multi-cluster).
    """
    if cfg.get("os", "rhcos") != "rhcos":
        return None
    if single:
        return only_id
    return by_name.get(cfg.get("cluster"))


def _cluster_id_for_vm(vms_def, clusters):
    """Map each VM name to its owning cluster id.

    Single-cluster templates attach every RHCOS VM to the cluster; multi-cluster
    templates map by the VM's explicit ``cluster`` field.
    """
    if not clusters:
        return {}
    by_name = {c["name"]: c["id"] for c in clusters}
    single = len(clusters) == 1
    only_id = clusters[0]["id"] if single else None
    mapping = {}
    for name, cfg in (vms_def or {}).items():
        cid = _member_cluster_id(cfg, by_name, single, only_id)
        if cid:
            mapping[name] = cid
    return mapping


def _expand_cluster_nodes(ocp_list, vms_def):
    """Flatten cluster-local VM definitions, preserving legacy global VMs."""
    vms = copy.deepcopy(vms_def or {})
    for entry in ocp_list:
        for name, cfg in (entry.get("nodes") or {}).items():
            if name in vms:
                raise ValueError(f"Duplicate VM name: {name}")
            member = copy.deepcopy(cfg)
            if member.get("cluster", entry["name"]) != entry["name"]:
                raise ValueError(f"Node {name} belongs to a different cluster")
            member["cluster"] = entry["name"]
            vms[name] = member
    return vms


def template_vm_definitions(template):
    """Yield original VM definitions from legacy and cluster-local mappings."""
    yield from (template.get("vms") or {}).items()
    for entry in normalize_ocp_section(template.get("ocp")):
        yield from (entry.get("nodes") or {}).items()


def _prepare_ocp_clusters(tmpl, vms_def):
    """Normalize the ocp section, materialize VMs, and map membership.

    Returns ``(vms_def, clusters, vm_cluster_map)``. ``vms_def`` may be replaced
    with a materialized copy that includes generated control-plane/worker VMs.
    """
    from app.services.ocp.client_mirror import normalize_distribution

    ocp_list = normalize_ocp_section(tmpl.get("ocp"))
    vms_def = _expand_cluster_nodes(ocp_list, vms_def)
    root_dist = tmpl.get("distribution")
    if root_dist:
        for entry in ocp_list:
            entry.setdefault("distribution", root_dist)
    clusters = build_topology_clusters(ocp_list, vms_def)
    # Stamp root distribution onto clusters that didn't declare one.
    if root_dist:
        canon = normalize_distribution(root_dist)
        for c in clusters:
            c.setdefault("ocpDistribution", canon)
    if clusters:
        vms_def = materialize_cluster_vms(clusters, vms_def)
        for c in clusters:
            c["nodeId"] = f"cluster-{c['id']}"
    vm_cluster_map = _cluster_id_for_vm(vms_def, clusters)
    return vms_def, clusters, vm_cluster_map


def _stamp_cluster_membership(vm_node, vm_cluster_map, vm_name):
    """Stamp cluster membership (clusterId + parentId) on a member VM node."""
    cluster_id = vm_cluster_map.get(vm_name)
    if cluster_id:
        vm_node["data"]["clusterId"] = cluster_id
        vm_node["parentId"] = f"cluster-{cluster_id}"
        # Members are laid out by the cluster (grid inside the box) and must not
        # be moved: disable dragging entirely, and keep extent as a backstop.
        vm_node["extent"] = "parent"
        vm_node["draggable"] = False


_ROLE_TO_GROUP = {"control-plane": "controllers", "worker": "workers"}


def _member_current_role(data):
    """Resolve a member's role from clusterRole or tags.AnsibleGroup (or None).

    Mirrors ``agent_template._node_role``: an explicit ``clusterRole`` wins,
    else ``tags.AnsibleGroup`` ("controllers" -> control-plane, "workers" ->
    worker). Returns ``None`` when neither applies.
    """
    # keep in sync with agent_template._node_role
    role = data.get("clusterRole")
    if role in ("control-plane", "worker"):
        return role
    group = data.get("tags", {}).get("AnsibleGroup")
    if isinstance(group, str):
        if "controllers" in group:
            return "control-plane"
        if "workers" in group:
            return "worker"
    return None


def _normalize_member_install_fields(data):
    """Stamp missing OCP install fields with role-neutral defaults (never overwrite)."""
    data.setdefault("os", "rhcos")
    data.setdefault("firmware", "uefi")
    data.setdefault("secureBoot", False)
    data.setdefault("powerOnAtDeploy", True)
    data.setdefault("bootMethod", "disk")
    # Baremetal agent install needs a BMC per node (control-plane AND worker).
    data.setdefault("bmcEnabled", True)


def _normalize_member_role(data):
    """Ensure clusterRole and tags.AnsibleGroup exist and agree (default worker)."""
    role = _member_current_role(data) or "worker"
    data["clusterRole"] = role
    group = _ROLE_TO_GROUP[role]
    tags = data.get("tags")
    if not isinstance(tags, dict):
        tags = {}
    if group not in (tags.get("AnsibleGroup") or ""):
        tags["AnsibleGroup"] = group
    data["tags"] = tags


def _edge_matches_controller_storage(e, vm_id, dc_id, storage_ids):
    """Return storage node id if edge links vm_id↔dc_id to a storage node."""
    if e.get("target") == vm_id and dc_id in e.get("targetHandle", ""):
        if e.get("source") in storage_ids:
            return e["source"]
    if e.get("source") == vm_id and dc_id in e.get("sourceHandle", ""):
        if e.get("target") in storage_ids:
            return e["target"]
    return None


def _storage_node_for_controller(vm_id, dc_id, topology):
    """Return the storageNode id wired to a VM's disk controller (or '')."""
    if not dc_id:
        return ""
    storage_ids = {
        n["id"] for n in topology.get("nodes", []) if n.get("type") == "storageNode"
    }
    for e in topology.get("edges", []):
        found = _edge_matches_controller_storage(e, vm_id, dc_id, storage_ids)
        if found:
            return found
    return ""


def _member_boot_devices(vm_node, topology):
    """Boot device ids for a member: the first non-cdrom disk's storageNode.

    Mirrors :func:`_build_vm_data` (bootDevices = [first disk node id]). Returns
    ``[]`` when the node has no data disk / no resolvable storage node — never
    invents a disk that does not exist.
    """
    data = vm_node.get("data", {})
    disk_dcs = [
        dc
        for dc in (data.get("diskControllers") or [])
        if not str(dc.get("name", "")).startswith("cdrom")
    ]
    if not disk_dcs:
        return []
    storage_id = _storage_node_for_controller(
        vm_node.get("id", ""), disk_dcs[0].get("id", ""), topology
    )
    return [storage_id] if storage_id else []


def _normalize_member_disks(vm_node, topology):
    """Ensure diskControllers include a cdrom and bootDevices exist.

    Palette materialize often stamps disk0/disk1 without a CDROM. Append
    ``cdrom0`` when missing (idempotent). Only invent a controller list when
    none exists. Never overwrite existing ``bootDevices``.
    """
    data = vm_node["data"]
    dcs = data.get("diskControllers")
    if not dcs:
        data["diskControllers"] = [_cdrom_controller()]
    elif not any(str(dc.get("name", "")).startswith("cdrom") for dc in dcs):
        data["diskControllers"] = list(dcs) + [_cdrom_controller()]
    if "bootDevices" not in data:
        data["bootDevices"] = _member_boot_devices(vm_node, topology)


def normalize_cluster_member_fields(topology: dict) -> dict:
    """Stamp OCP install fields on every cluster-member VM node (idempotent).

    A cluster member is any ``vmNode`` with ``data.clusterId`` set — whether the
    node was backend-generated or hand-created on the canvas. For each member,
    ensures the OCP install fields exist with role-correct defaults ONLY IF
    MISSING (never overwrites an existing value): ``os``/``firmware``/
    ``secureBoot``/``powerOnAtDeploy``/``bootMethod``/``bmcEnabled``,
    ``diskControllers`` (appending a cdrom for agent ISO boot when missing),
    ``bootDevices`` (first data disk's storage node, else empty), and the role
    pair ``clusterRole``/``tags.AnsibleGroup`` — synced to each other, defaulting
    to worker when neither is set. Non-member VMs are left untouched.

    SNO clusters with canvas workers > 0 defer worker install: those VMs are
    marked ``deferOcpInstall`` and default to ``powerOnAtDeploy: false`` so the
    agent ISO is not served to them until a post-install join step.

    After a successful join the install monitor clears ``deferOcpInstall`` to
    ``false`` and sets ``powerOnAtDeploy: true`` so pattern capture boots
    workers on redeploy — do not re-stamp those nodes.
    """
    from app.services.ocp.agent_template import member_defers_ocp_install

    clusters_by_id = {
        c["id"]: c for c in (topology.get("clusters") or []) if c.get("id")
    }
    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        data = node.get("data")
        if not isinstance(data, dict) or not data.get("clusterId"):
            continue
        _normalize_member_install_fields(data)
        _normalize_member_role(data)
        _normalize_member_disks(node, topology)
        cluster = clusters_by_id.get(data.get("clusterId"))
        if cluster and member_defers_ocp_install(cluster, node, topology):
            # Explicit False = already joined (monitor cleared the defer bit).
            if data.get("deferOcpInstall") is False:
                continue
            data["deferOcpInstall"] = True
            data["powerOnAtDeploy"] = False
    return topology


def _build_cluster_boundary_nodes(clusters):
    """Build React Flow group (``clusterNode``) nodes for each cluster."""
    cnodes = []
    for i, c in enumerate(clusters):
        cnodes.append(
            {
                "id": f"cluster-{c['id']}",
                "type": "clusterNode",
                "position": {"x": 100 + i * 900, "y": 250},
                "data": {
                    # Canonical cluster key (matches clusters[].id). The install-log
                    # endpoint keys per-cluster logs by this id; the UI reads it from
                    # here. Set explicitly so it survives pattern remap (which gives
                    # the node a bare UUID id the UI can't parse back to the key).
                    "clusterId": c["id"],
                    "name": c["name"],
                    "type": c["type"],
                    "controlPlane": c["controlPlane"],
                    "workers": c["workers"],
                    "baseDomain": c["baseDomain"],
                    "apiVip": c["apiVip"],
                    "ingressVip": c["ingressVip"],
                },
            }
        )
    return cnodes


def _cluster_boundary_anchor_edge(net_id, boundary_id, use_bottom):
    """Build one display-only network→cluster-boundary edge."""
    return {
        "id": _id(),
        "source": net_id,
        "target": boundary_id,
        "sourceHandle": "top" if use_bottom else "bottom",
        "targetHandle": ("cluster-net-bottom" if use_bottom else "cluster-net-top"),
        "type": "clusterAnchor",
        "style": {
            "stroke": _NETWORK_EDGE_STROKE,
            "strokeWidth": 2,
            "strokeDasharray": "6 4",
        },
        "animated": True,
    }


def _append_boundary_edges_for_cluster(c, node_by_id, node_ids, linked, edges):
    """Append network→boundary edges for one cluster; mutates edges/linked."""
    boundary_id = f"cluster-{c['id']}"
    if boundary_id not in node_ids:
        return
    for idx, net_id in enumerate(c.get("networkIds") or []):
        if net_id not in node_ids or (net_id, boundary_id) in linked:
            continue
        net_data = node_by_id.get(net_id, {}).get("data", {})
        is_bmc = net_data.get("networkType") == "bmc"
        use_bottom = idx > 0 or is_bmc
        edges.append(_cluster_boundary_anchor_edge(net_id, boundary_id, use_bottom))
        linked.add((net_id, boundary_id))


def _add_cluster_boundary_network_edges(clusters, nodes, edges):
    """Add a visual network→boundary anchor edge per cluster network.

    A cluster member VM's NIC handles are intentionally NOT rendered (wiring is
    managed via the OCP box, not per-VM), so the ``network→member-NIC`` edges —
    which stay because deploy's nic→network map is built from them — don't draw.
    Add a display edge to the boundary's ``cluster-net-top`` / ``cluster-net-bottom``
    handle so the box visibly connects to its network(s). Deploy ignores it (its
    handle is not a ``nic-`` handle). Only cluster networks are in ``networkIds``
    (BMC excluded). Matches the canvas UI: primary network above, additional nets
    (and BMC) below the cluster box.
    """
    node_by_id = {n["id"]: n for n in nodes}
    node_ids = set(node_by_id)
    linked = {(e.get("source"), e.get("target")) for e in edges}
    for c in clusters:
        _append_boundary_edges_for_cluster(c, node_by_id, node_ids, linked, edges)


def _template_requires_kubevirt(tmpl: dict) -> bool:
    """True when template placement restricts deploy to kubevirt-cluster hosts."""
    placement = tmpl.get("placement") or {}
    return bool(placement.get("requires_kubevirt") or placement.get("requiresKubevirt"))


def _copy_template_content_sections(tmpl: dict, resolved: dict) -> None:
    """Copy vms/containers and all topology content sections from tmpl."""
    if tmpl.get("vms"):
        resolved["vms"] = tmpl["vms"]
    if tmpl.get("containers"):
        resolved["containers"] = tmpl["containers"]
    if tmpl.get("placement"):
        resolved["placement"] = tmpl["placement"]
    for section in _TEMPLATE_CONTENT_SECTIONS:
        if tmpl.get(section):
            if section == "ocp":
                resolved["ocp"] = normalize_ocp_section(tmpl["ocp"])
            else:
                resolved[section] = tmpl[section]


def load_template(name: str, templates_dir: str = _DEFAULT_TEMPLATES_DIR) -> dict:
    base = Path(templates_dir).resolve()
    path = (base / f"{name}.yaml").resolve()
    if not path.is_relative_to(base):
        raise ValueError(f"Invalid template name: '{name}'")
    if not path.exists():
        raise FileNotFoundError(f"Template '{name}' not found at {path}")
    with open(path) as f:
        return yaml.safe_load(f)


def _resolve_params(base_params, overrides, preset_defaults):
    """Resolve parameter values from overrides, presets, and defaults."""
    resolved = {}
    for param_name, param_def in base_params.items():
        if param_name in overrides:
            value = overrides[param_name]
        elif param_name in preset_defaults:
            value = preset_defaults[param_name]
        else:
            value = param_def["default"]
        resolved[param_name] = value
    return resolved


def _validate_params(resolved, base_params, overrides):
    """Validate resolved parameters and reject unknown overrides."""
    unknown = set(overrides.keys()) - set(base_params.keys())
    if unknown:
        raise ValueError(f"Unknown parameter(s): {', '.join(sorted(unknown))}")

    for param_name, value in resolved.items():
        param_def = base_params[param_name]
        if "min" in param_def and isinstance(value, (int, float)):
            if value < param_def["min"]:
                raise ValueError(
                    f"Parameter '{param_name}' value {value} is below minimum {param_def['min']}"
                )


def resolve_template(
    name: str,
    overrides: dict | None = None,
    version: str | None = None,
    templates_dir: str = _DEFAULT_TEMPLATES_DIR,
) -> dict:
    tmpl = load_template(name, templates_dir)
    overrides = overrides or {}

    base_params = {}
    if tmpl.get("extends"):
        base = load_template(tmpl["extends"], templates_dir)
        base_params = base.get("parameters", {})
    else:
        base_params = tmpl.get("parameters", {})

    preset_defaults = tmpl.get("defaults", {})
    resolved = _resolve_params(base_params, overrides, preset_defaults)
    _validate_params(resolved, base_params, overrides)

    base_for_versions = load_template(tmpl.get("extends", name), templates_dir)
    versions = base_for_versions.get("versions", [])
    if version is not None:
        if version not in versions:
            raise ValueError(f"Version '{version}' not available. Options: {versions}")
        resolved["version"] = version

    resolved["parameters"] = base_params
    resolved["name"] = tmpl["name"]
    resolved["display_name"] = tmpl.get("display_name", tmpl["name"])
    resolved["description"] = tmpl.get("description", "")
    resolved["category"] = tmpl.get("category", "")
    resolved["install_method"] = tmpl.get("install_method", "agent")
    # install_via (bastion|pod) is a distinct per-project selector from the
    # install_method agent TYPE — carry it through so a template's top-level
    # install_via propagates (agnosticd ships template YAML). None => use default.
    resolved["install_via"] = tmpl.get("install_via")
    resolved["deploy_time"] = tmpl.get("deploy_time", "")
    resolved["distribution"] = _template_distribution(tmpl)
    resolved["bastion"] = base_for_versions.get("bastion", {})
    resolved["networks"] = tmpl.get("networks") or base_for_versions.get("networks", {})
    resolved["gateway"] = tmpl.get("gateway") or base_for_versions.get("gateway", {})

    _copy_template_content_sections(tmpl, resolved)

    return resolved


def resolve_inline_template(template_yaml: str | dict) -> dict:
    """Resolve a template from inline YAML content (string or dict).

    Used when the template comes from an external source (e.g. agnosticv)
    rather than from a file in the templates directory.
    """
    if isinstance(template_yaml, str):
        tmpl = yaml.safe_load(template_yaml)
    else:
        tmpl = template_yaml

    if not isinstance(tmpl, dict):
        raise ValueError("Invalid template YAML")

    resolved = {}
    resolved["name"] = tmpl.get("template_name", tmpl.get("name", "inline"))
    resolved["display_name"] = tmpl.get("display_name", resolved["name"])
    resolved["description"] = tmpl.get("description", "")
    resolved["category"] = tmpl.get("category", "")
    resolved["install_method"] = tmpl.get("install_method", "agent")
    # install_via (bastion|pod) — carry through so template-level selection
    # propagates (see resolve_template). None => fall back to config default.
    resolved["install_via"] = tmpl.get("install_via")
    resolved["deploy_time"] = tmpl.get("deploy_time", "")
    resolved["bastion"] = tmpl.get("bastion", {})
    resolved["networks"] = tmpl.get("networks", {})
    resolved["gateway"] = tmpl.get("gateway", {})
    resolved["parameters"] = tmpl.get("parameters", {})

    _copy_template_content_sections(tmpl, resolved)

    return resolved


def _find_bastion_image_name(tmpl: dict) -> str:
    """Find the bastion VM's library image name from a template."""
    for vm_cfg in (tmpl.get("vms") or {}).values():
        if vm_cfg.get("role") != "bastion":
            continue
        for disk in vm_cfg.get("disks", []):
            if disk.get("library_item_name"):
                return disk["library_item_name"]
        break
    return ""


def _template_distribution(tmpl: dict) -> str:
    """Resolve distribution from template root or first ocp entry."""
    from app.services.ocp.client_mirror import normalize_distribution

    dist = tmpl.get("distribution")
    if not dist:
        ocp_list = tmpl.get("ocp") or []
        if ocp_list and isinstance(ocp_list[0], dict):
            dist = ocp_list[0].get("distribution")
    return normalize_distribution(dist)


def _parse_template_entry(f, tmpl: dict) -> dict:
    """Build a template listing entry from a parsed template dict."""
    from app.services.ocp.client_mirror import is_okd_scos

    bastion_image_name = _find_bastion_image_name(tmpl)
    category = tmpl.get("category", "")
    distribution = _template_distribution(tmpl)
    if "requires_pull_secret" in tmpl:
        requires_pull_secret = bool(tmpl["requires_pull_secret"])
    else:
        requires_pull_secret = category == "openshift" and not is_okd_scos(distribution)
    entry = {
        "id": tmpl.get("name", f.stem),
        "name": tmpl.get("display_name", tmpl.get("name", f.stem)),
        "description": tmpl.get("description", ""),
        "category": category,
        "install_method": tmpl.get("install_method", ""),
        "deploy_time": tmpl.get("deploy_time", ""),
        "distribution": distribution,
        "requires_pull_secret": requires_pull_secret,
        "requires_kubevirt": _template_requires_kubevirt(tmpl),
    }
    versions = tmpl.get("versions")
    if isinstance(versions, list) and versions:
        entry["versions"] = [str(v) for v in versions]
    if bastion_image_name:
        entry["bastion_image_name"] = bastion_image_name
    return entry


def list_yaml_templates(templates_dir: str = _DEFAULT_TEMPLATES_DIR) -> list[dict]:
    result = []
    templates_path = Path(templates_dir)
    for f in sorted(templates_path.glob("*.yaml")):
        try:
            tmpl = yaml.safe_load(f.read_text())
            if not isinstance(tmpl, dict):
                continue
            if not (
                tmpl.get("extends")
                or tmpl.get("vms")
                or tmpl.get("ocp")
                or tmpl.get("containers")
            ):
                continue
            result.append(_parse_template_entry(f, tmpl))
        except Exception as e:
            result.append(
                {
                    "id": f.stem,
                    "name": f"{f.stem} (error)",
                    "description": f"Failed to load: {e}",
                    "category": "error",
                    "install_method": "",
                    "deploy_time": "",
                }
            )
    return result


# ---------------------------------------------------------------------------
# Topology generation from resolved templates
# ---------------------------------------------------------------------------


def _id():
    return str(uuid.uuid4())


def _mac():
    return "52:54:00:%02x:%02x:%02x" % (
        random.randint(0, 255),
        random.randint(0, 255),
        random.randint(0, 255),
    )


def _bmc_mac():
    return "52:54:01:%02x:%02x:%02x" % (
        random.randint(0, 255),
        random.randint(0, 255),
        random.randint(0, 255),
    )


def _net_edge(net_id, vm_node, nic_index=0, vm_handle="top"):
    nic = vm_node["data"]["nics"][nic_index]
    return _workload_net_edge(net_id, vm_node["id"], nic["id"], vm_handle)


def _workload_net_edge(net_id, workload_id, nic_id, workload_handle="top"):
    """Network-to-workload edge (VM or container): network above, workload below."""
    return {
        "id": _id(),
        "source": net_id,
        "target": workload_id,
        "sourceHandle": "bottom" if workload_handle == "top" else "top",
        "targetHandle": f"nic-{nic_id}-{workload_handle}",
        "type": "smoothstep",
        "style": {
            "stroke": _NETWORK_EDGE_STROKE,
            "strokeWidth": 2,
            "strokeDasharray": "6 4",
        },
        "animated": True,
    }


def _gw_net_edge(gw_id, net_id):
    return {
        "id": _id(),
        "source": gw_id,
        "target": net_id,
        "sourceHandle": "bottom",
        "targetHandle": "top",
        "type": "smoothstep",
        "style": {
            "stroke": _NETWORK_EDGE_STROKE,
            "strokeWidth": 2,
            "strokeDasharray": "6 4",
        },
        "animated": True,
    }


def _bmc_cidr_from_nets(nets_def: dict) -> str:
    for net_cfg in nets_def.values():
        if net_cfg.get("type") == "bmc":
            return str(net_cfg.get("cidr") or _DEFAULT_BMC_CIDR)
    return _DEFAULT_BMC_CIDR


def _next_free_bmc_ip(used: set[str], cidr: str) -> str:
    """Next host in the BMC CIDR from .11 upward (.1 is typically gateway)."""
    base = cidr.split("/")[0].split(".")[:3]
    prefix = ".".join(base) if len(base) == 3 else "192.168.100"
    for host in range(11, 250):
        candidate = f"{prefix}.{host}"
        if candidate not in used:
            return candidate
    return f"{prefix}.11"


def _assign_bmc_ips(nodes: list[dict], nets_def: dict) -> None:
    """Fill bmcIp on BMC-enabled VMs that lack an explicit address."""
    cidr = _bmc_cidr_from_nets(nets_def)
    used: set[str] = set()
    for node in nodes:
        if node.get("type") != "vmNode":
            continue
        ip = node.get("data", {}).get("bmcIp")
        if ip:
            used.add(str(ip))
    for node in nodes:
        if node.get("type") != "vmNode":
            continue
        data = node.setdefault("data", {})
        if not data.get("bmcEnabled"):
            continue
        if data.get("bmcIp"):
            continue
        ip = _next_free_bmc_ip(used, cidr)
        used.add(ip)
        data["bmcIp"] = ip


def _create_network_nodes(nets_def, bmc_password, net_row_y, vm_spacing):
    """Create network nodes from template networks definition."""
    net_ids = {}
    nodes = []
    net_x = 150
    for net_name, net_cfg in nets_def.items():
        is_bmc = net_cfg.get("type") == "bmc"
        is_migration = net_cfg.get("type") == "migration"
        net_data = {
            "name": net_name,
            "label": net_name,
            "subtype": "network",
            "cidr": net_cfg.get("cidr", "10.0.0.0/24"),
            "dhcp": net_cfg.get("dhcp", not is_bmc),
            "icon": "\U0001f310",
        }
        if net_cfg.get("domain"):
            net_data["dns"] = True
            net_data["dnsDomain"] = net_cfg["domain"]
        elif net_cfg.get("dns") or net_cfg.get("dns_records"):
            # Multi-domain / shared L2 templates may omit domain but still need dnsmasq.
            net_data["dns"] = True
        if net_cfg.get("dns_records"):
            net_data["dnsRecords"] = net_cfg["dns_records"]
        if net_cfg.get("dns_upstream"):
            net_data["dnsUpstream"] = True
        if is_bmc:
            net_data["networkType"] = "bmc"
            net_data["bmcUsername"] = net_cfg.get("bmc_username", "admin")
            net_data["bmcPassword"] = net_cfg.get("bmc_password", bmc_password)
        elif is_migration:
            net_data["networkType"] = "migration"
            net_data["allowNestedMacs"] = net_cfg.get("allow_nested_macs", True)
        elif net_cfg.get("allow_nested_macs"):
            net_data["allowNestedMacs"] = True
        net_node = {
            "id": _id(),
            "type": "networkNode",
            "position": {"x": net_x, "y": net_row_y},
            "data": net_data,
        }
        net_ids[net_name] = net_node["id"]
        nodes.append(net_node)
        net_x += vm_spacing
    return nodes, net_ids


def _find_bastion_ip(vms_def):
    """Return the first bastion VM's NIC IP, or '' if none."""
    for _vm_name, vm_cfg in vms_def.items():
        if vm_cfg.get("role") == "bastion":
            for nic_cfg in vm_cfg.get("nics", []):
                if nic_cfg.get("ip"):
                    return nic_cfg["ip"]
            break
    return ""


def _cluster_api_ext_port(index: int) -> int:
    """Gateway listen / Route key for cluster ``index`` API (6443, 6444, …)."""
    return 6443 + index


def _cluster_api_vip(cluster: dict) -> str:
    """API VIP from snake_case template or camelCase topology cluster dict."""
    return str(cluster.get("api_vip") or cluster.get("apiVip") or "").strip()


def _has_api_forward_for_vip(port_forwards: list, api_vip: str) -> bool:
    for pf in port_forwards:
        if str(pf.get("intIp") or "") != api_vip:
            continue
        if str(pf.get("intPort") or "").strip() == "6443":
            return True
    return False


def _allocate_api_ext_port(preferred: int, used_ext: set[str]) -> str:
    """Pick a free gateway listen port, preferring ``6443+index``."""
    port = preferred
    while str(port) in used_ext:
        port += 1
    return str(port)


def ensure_ocp_api_port_forwards(port_forwards: list, eip_id: str, clusters) -> list:
    """Ensure every OCP cluster with an API VIP has a gateway→VIP:6443 forward.

    Custom/showroom port forwards must not suppress API publication — dial via
    Route needs a listen key on the gateway. Mutates ``port_forwards`` in place
    and returns it. Idempotent: skips VIPs that already have intPort 6443.
    """
    if not clusters:
        return port_forwards
    used_ext = {str(pf.get("extPort") or "") for pf in port_forwards}
    for index, ocp_cfg in enumerate(clusters):
        api_vip = _cluster_api_vip(ocp_cfg)
        if not api_vip or _has_api_forward_for_vip(port_forwards, api_vip):
            continue
        ext_port = _allocate_api_ext_port(_cluster_api_ext_port(index), used_ext)
        used_ext.add(ext_port)
        port_forwards.append(
            {
                "extIpId": eip_id,
                "extPort": ext_port,
                "intIp": api_vip,
                "intPort": "6443",
                "proto": "tcp",
            }
        )
    return port_forwards


def _generate_ocp_port_forwards(eip_id, vms_def, clusters):
    """Generate OCP bastion SSH + API port forwards.

    Emits one bastion SSH forward (2222→22) plus one API forward per cluster.
    Consoles/ingress go through showroom (proxy tabs) — we do **not** publish
    per-cluster HTTP(S) external ports. Each cluster gets a distinct gateway
    listen port (6443+index) so socat can bind once per VIP; OpenShift Routes
    are created for those API forwards (passthrough to VIP:6443).
    """
    port_forwards = []
    bastion_ip = _find_bastion_ip(vms_def)
    if bastion_ip:
        port_forwards.append(
            {
                "extIpId": eip_id,
                "extPort": "2222",
                "intIp": bastion_ip,
                "intPort": "22",
                "proto": "tcp",
            }
        )
    ensure_ocp_api_port_forwards(port_forwards, eip_id, clusters)
    return port_forwards


def _create_gateway_node(gw_def, vms_def, tmpl, external_access, gw_y, nets_def):
    """Create gateway node from template gateway definition."""
    gw_outbound = gw_def.get("outbound_ports", [])
    gw_external = external_access or gw_def.get("external_access", False)
    port_forwards = []
    external_ips = []

    if gw_external:
        eip_id = _id()
        external_ips = [{"id": eip_id, "name": "IP-1"}]

        # Custom port forwards from template gateway section
        for pf in gw_def.get("port_forwards", []):
            port_forwards.append(
                {
                    "extIpId": eip_id,
                    "extPort": str(pf["ext_port"]),
                    "intIp": pf["int_ip"],
                    "intPort": str(pf["int_port"]),
                    "proto": pf.get("proto", "tcp"),
                }
            )

        ocp_clusters = normalize_ocp_section(tmpl.get("ocp"))
        if not port_forwards:
            # Bastion SSH + API when the template listed no custom forwards.
            port_forwards = _generate_ocp_port_forwards(eip_id, vms_def, ocp_clusters)
        else:
            # Custom/showroom-only lists still get per-cluster API listen keys.
            ensure_ocp_api_port_forwards(port_forwards, eip_id, ocp_clusters)

    gw_node = {
        "id": _id(),
        "type": "networkNode",
        "position": {"x": 150, "y": gw_y},
        "data": {
            "name": "gateway",
            "label": "gateway",
            "subtype": "gateway",
            "gatewayMode": "nat-portforward" if gw_external else "nat",
            "portForwards": port_forwards,
            "outboundPolicy": "restrict" if gw_outbound else "allow-all",
            "outboundPorts": ",".join(str(p) for p in gw_outbound),
            "icon": "\U0001f310",
        },
    }

    # Create edge to gateway network
    gw_edges = []
    gw_net_name = gw_def.get("network")
    if not gw_net_name:
        for nn, nc in nets_def.items():
            if nc.get("type") != "bmc":
                gw_net_name = nn
                break

    return gw_node, external_ips, gw_edges, gw_net_name


def _parse_pod_sub_container(sc_cfg, default_name, disk_name_to_id):
    """Parse sub-container config for pod init/main containers."""
    sc_env = [{"key": k, "value": str(v)} for k, v in (sc_cfg.get("env") or {}).items()]
    sc_ports = []
    for p in sc_cfg.get("ports", []):
        if isinstance(p, int):
            sc_ports.append({"containerPort": p, "hostPort": None, "protocol": "tcp"})
        else:
            sc_ports.append(
                {
                    "containerPort": p.get("container_port", 0),
                    "hostPort": p.get("host_port"),
                    "protocol": p.get("protocol", "tcp"),
                }
            )
    sc_mounts = []
    for m in sc_cfg.get("mounts", []):
        disk_name = m.get("disk", "")
        sc_mounts.append(
            {
                "diskNodeId": disk_name_to_id.get(disk_name, ""),
                "mountPath": m.get("mount_path", ""),
            }
        )
    return {
        "name": sc_cfg.get("name", default_name),
        "image": sc_cfg.get("image", ""),
        "registryCredentialId": None,
        "cpus": sc_cfg.get("cpus", 1),
        "memory": sc_cfg.get("memory_mb", 512),
        "envVars": sc_env,
        "ports": sc_ports,
        "command": sc_cfg.get("command"),
        "mounts": sc_mounts,
    }


def _build_vm_nics(nics_cfg, nets_def):
    nics = []
    for i, nic_cfg in enumerate(nics_cfg):
        mac_fn = (
            _bmc_mac
            if nets_def.get(nic_cfg.get("network", ""), {}).get("type") == "bmc"
            else _mac
        )
        nic = {
            "id": f"nic-{_id()}",
            "name": f"eth{i}",
            "mac": mac_fn(),
            "model": nic_cfg.get("model", "virtio"),
        }
        if nic_cfg.get("ip"):
            nic["ip"] = nic_cfg["ip"]
        nics.append(nic)
    return nics


def _cdrom_controller():
    """Build the default cdrom (sata) disk controller for agent ISO boot.

    Shared by :func:`_build_vm_data` and :func:`normalize_cluster_member_fields`
    so both stamp an identical cdrom controller — keep the shape in one place to
    avoid drift.
    """
    return {"id": f"dp-{_id()}", "name": "cdrom0", "bus": "sata"}


_VM_SETTING_FIELDS = (
    ("cloud_init", "cloudInit"),
    ("minimal_cloud_init", "ciMinimalCloudInit"),
    ("login_user", "ciLoginUser"),
    ("cloud_user_password", "ciCloudUserPassword"),
    ("userdata_only", "ciUserDataOnly"),
    ("user_data", "ciUserData"),
    ("packages", "ciPackages"),
    ("network_config", "ciNetworkConfig"),
    ("affinity_group", "affinityGroup"),
    ("machine_type", "machineType"),
    ("separate_host", "separateHost"),
)


def _apply_vm_cloud_init_fields(vm_cfg, vm_data):
    """Preserve explicitly empty settings as well as nonempty VM values."""
    for source, target in _VM_SETTING_FIELDS:
        if source in vm_cfg:
            vm_data[target] = copy.deepcopy(vm_cfg[source])


def _apply_vm_smbios_uuid(vm_name, vm_cfg, vm_data):
    """Validate and set smbiosUuid from template uuid when present."""
    if not vm_cfg.get("uuid"):
        return
    try:
        uuid.UUID(vm_cfg["uuid"])
    except ValueError:
        raise ValueError(
            f"VM '{vm_name}': invalid uuid '{vm_cfg['uuid']}' — must be UUID format"
        )
    vm_data["smbiosUuid"] = vm_cfg["uuid"]


def _apply_vm_pxe_and_serial(vm_cfg, vm_data):
    """Apply PXE ISO refs and serial/headless flags onto vm_data."""
    if vm_cfg.get("pxe_boot_iso_id"):
        vm_data["pxeBootIsoId"] = vm_cfg["pxe_boot_iso_id"]
    if vm_cfg.get("pxe_boot_iso_name"):
        vm_data["pxeBootIsoName"] = vm_cfg["pxe_boot_iso_name"]
    if vm_cfg.get("serial_exec"):
        serial_exec = vm_cfg["serial_exec"]
        vm_data["serialExecType"] = (
            "linux" if serial_exec is True else str(serial_exec).lower()
        )
    elif "serial_exec" in vm_cfg:
        vm_data["serialExecType"] = ""
    # serial_only (template) ↔ headless (topology / TroshkaVM). Accept headless alias.
    serial_only = vm_cfg.get("serial_only")
    if serial_only is None:
        serial_only = vm_cfg.get("headless")
    if serial_only is not None:
        vm_data["headless"] = bool(serial_only)


def _apply_vm_machine_and_bus(vm_cfg, vm_data):
    """Apply machine type and legacy root bus onto vm_data."""
    machine_type = vm_cfg.get("machine_type") or vm_cfg.get("machineType")
    if machine_type:
        vm_data["machineType"] = str(machine_type)
    legacy_root_bus = vm_cfg.get("legacy_root_bus")
    if legacy_root_bus is None:
        legacy_root_bus = vm_cfg.get("legacyRootBus")
    if legacy_root_bus is not None:
        vm_data["legacyRootBus"] = bool(legacy_root_bus)


def _apply_vm_role_tags(vm_cfg, vm_data, role):
    """Set tags from config or role-based AnsibleGroup defaults."""
    if "tags" in vm_cfg:
        vm_data["tags"] = vm_cfg["tags"]
    elif role == "control-plane":
        vm_data["tags"] = {"AnsibleGroup": "controllers"}
    elif role == "worker":
        vm_data["tags"] = {"AnsibleGroup": "workers"}
    elif role == "bastion":
        vm_data["tags"] = {"AnsibleGroup": "bastions,showroom"}


def _apply_vm_optional_fields(vm_name, vm_cfg, vm_data, role, bmc_ip):
    _apply_vm_smbios_uuid(vm_name, vm_cfg, vm_data)
    if bmc_ip:
        vm_data["bmcIp"] = bmc_ip
    _apply_vm_pxe_and_serial(vm_cfg, vm_data)
    _apply_vm_machine_and_bus(vm_cfg, vm_data)
    _apply_vm_role_tags(vm_cfg, vm_data, role)
    _apply_vm_cloud_init_fields(vm_cfg, vm_data)
    if vm_cfg.get("affinity_group"):
        vm_data["affinityGroup"] = vm_cfg["affinity_group"]
    if "separate_host" in vm_cfg:
        vm_data["separateHost"] = bool(vm_cfg["separate_host"])
    if "nested_virt" in vm_cfg or "nestedVirt" in vm_cfg:
        vm_data["nestedVirt"] = vm_cfg.get("nested_virt", vm_cfg.get("nestedVirt"))


def _build_vm_iso_nodes(
    vm_cfg, vm_name, vm_node_id, disk_controllers, disks_cfg, vm_x, vm_row_y
):
    iso_nodes_edges = []
    cdrom_dc = next(
        (dc for dc in disk_controllers if dc.get("name", "").startswith("cdrom")),
        None,
    )
    for iso_cfg in vm_cfg.get("isos", []):
        if not cdrom_dc:
            break
        iso_id = _id()
        iso_node_name = iso_cfg.get("name", f"{vm_name}-iso")
        iso_data = {
            "label": iso_node_name,
            "name": iso_node_name,
            "size": 10,
            "format": "iso",
            "source": "library",
            "icon": "\U0001f4bf",
        }
        if iso_cfg.get("library_item_id"):
            iso_data["libraryItemId"] = iso_cfg["library_item_id"]
        if iso_cfg.get("library_item_name"):
            iso_data["libraryItemName"] = iso_cfg["library_item_name"]
        # Config-only bootstrap ISOs (IOS-XE CVAC, Junos KVM) must not become boot device.
        iso_data["bootableIso"] = bool(iso_cfg.get("boot", False))
        iso_node = {
            "id": iso_id,
            "type": "storageNode",
            "position": {
                "x": vm_x - 190,
                "y": vm_row_y + 70 + len(disks_cfg) * 100,
            },
            "data": iso_data,
        }
        iso_edge = {
            "id": _id(),
            "source": iso_id,
            "target": vm_node_id,
            "sourceHandle": "right",
            "targetHandle": f"dp-{cdrom_dc['id']}-left",
            "type": "smoothstep",
            "style": {
                "stroke": _STORAGE_EDGE_STROKE,
                "strokeWidth": 2,
                "strokeDasharray": "4 4",
            },
            "animated": False,
            "className": "edge-storage-pulse",
        }
        iso_nodes_edges.append((iso_node, iso_edge))
    return iso_nodes_edges


def _build_disk_node_and_edge(vm_name, disk_cfg, di, vm_x, vm_row_y):
    disk_bus = disk_cfg.get("bus", "virtio")
    dc = {"id": f"dp-{_id()}", "name": f"disk{di}", "bus": disk_bus}
    if disk_bus in ("scsi", "sata", "ide"):
        dc["rotationRate"] = disk_cfg.get("rotation_rate", 1)
    disk_id = _id()
    disk_data = {
        "label": disk_cfg.get("name", f"{vm_name}-disk{di}"),
        "name": disk_cfg.get("name", f"{vm_name}-disk{di}"),
        "size": disk_cfg.get("size_gb", 50),
        "format": "qcow2",
        "icon": "\U0001f6e2",
    }
    if disk_cfg.get("library_item_id"):
        disk_data["libraryItemId"] = disk_cfg["library_item_id"]
    if disk_cfg.get("library_item_name"):
        disk_data["libraryItemName"] = disk_cfg["library_item_name"]
    if disk_cfg.get("library_item_id") or disk_cfg.get("library_item_name"):
        disk_data["source"] = "library"
    if disk_cfg.get("ocp_mount"):
        disk_data["ocpMount"] = disk_cfg["ocp_mount"]
    disk_node = {
        "id": disk_id,
        "type": "storageNode",
        "position": {"x": vm_x - 190, "y": vm_row_y + 70 + di * 100},
        "data": disk_data,
    }
    disk_edge = {
        "id": _id(),
        "source": disk_id,
        "target": "",
        "sourceHandle": "right",
        "targetHandle": f"dp-{dc['id']}-left",
        "type": "smoothstep",
        "style": {
            "stroke": _STORAGE_EDGE_STROKE,
            "strokeWidth": 2,
            "strokeDasharray": "4 4",
        },
        "animated": False,
        "className": "edge-storage-pulse",
    }
    return dc, disk_id, disk_node, disk_edge


def _vm_icon_for_os(os_type):
    if os_type == "blank":
        return "\U0001f4e6"
    return "\U0001f5a5"


def _build_vm_disk_set(vm_name, disks_cfg, vm_x, vm_row_y, is_cluster_member):
    """Build disk controllers/nodes/edges and boot device ids for a VM."""
    _validate_vm_ocp_mounts(vm_name, disks_cfg)
    disk_controllers = []
    disk_nodes = []
    disk_edges_list = []
    boot_device_ids = []
    first_bootable_disk_id = None
    for di, disk_cfg in enumerate(disks_cfg):
        dc, disk_id, disk_node, disk_edge = _build_disk_node_and_edge(
            vm_name, disk_cfg, di, vm_x, vm_row_y
        )
        disk_controllers.append(dc)
        # Set boot device to the first bootable disk, or the first disk (di==0) as fallback.
        if first_bootable_disk_id is None and disk_cfg.get("bootable", False):
            first_bootable_disk_id = disk_id
        if di == 0 and first_bootable_disk_id is None:
            first_bootable_disk_id = disk_id
        disk_nodes.append(disk_node)
        # Hide disk storageNode and its edge for cluster members (visual parity with frontend)
        if is_cluster_member:
            disk_node["hidden"] = True
            disk_edge["hidden"] = True
        disk_edges_list.append(disk_edge)

    if first_bootable_disk_id is not None:
        boot_device_ids.append(first_bootable_disk_id)
    return disk_controllers, disk_nodes, disk_edges_list, boot_device_ids


def _base_vm_data_dict(
    vm_name,
    vm_cfg,
    os_type,
    icon,
    nics,
    disk_controllers,
    has_bmc,
    boot_device_ids,
    power_on,
):
    return {
        "label": vm_name,
        "name": vm_name,
        "vcpus": vm_cfg.get("vcpus", 2),
        "ram": vm_cfg.get("ram_gb", 4),
        "os": os_type,
        "icon": icon,
        "nics": nics,
        "diskControllers": disk_controllers,
        "bmcEnabled": has_bmc,
        "recertEnabled": vm_cfg.get("recert", False),
        "ocpMonitor": vm_cfg.get("ocp_monitor", False),
        "configureBastionBrowser": vm_cfg.get("configure_bastion_browser", False),
        "firmware": vm_cfg.get("firmware", "uefi"),
        "secureBoot": vm_cfg.get("secure_boot", False),
        "bootDevices": boot_device_ids,
        "bootMethod": "disk",
        "powerOnAtDeploy": power_on,
    }


def _build_vm_nic_edges(nics_cfg, net_ids, vm_node, is_cluster_member):
    """Build NIC→network edges for a VM node."""
    nic_edges = []
    for ni, nic_cfg in enumerate(nics_cfg):
        net_identifier = nic_cfg.get("network", "")
        # net_identifier can be either a network name (template) or a network node ID
        # (cluster materialized). Prefer name lookup; fall back to raw id.
        net_node_id = net_ids.get(net_identifier, net_identifier)
        if net_node_id:
            handle = "top" if ni == 0 else "bottom"
            nic_edge = _net_edge(net_node_id, vm_node, ni, handle)
            if is_cluster_member:
                nic_edge["hidden"] = True
            nic_edges.append(nic_edge)
    return nic_edges


def _build_vm_data(
    vm_name,
    vm_cfg,
    _vms_def,
    nets_def,
    net_ids,
    vm_x,
    vm_row_y,
    force_nested_virt=False,
):
    """Build VM node and associated disk/iso/edge nodes from VM config."""
    role = vm_cfg.get("role", "")
    os_type = vm_cfg.get("os", "rhcos")
    power_on = vm_cfg.get("power_on", True)
    has_bmc = vm_cfg.get("bmc", role == "control-plane")
    bmc_ip = vm_cfg.get("bmc_ip", "")
    disks_cfg = vm_cfg.get("disks", [{"size_gb": 50}])
    nics_cfg = vm_cfg.get("nics", [])
    is_cluster_member = role in ("control-plane", "worker")

    icon = _vm_icon_for_os(os_type)
    nics = _build_vm_nics(nics_cfg, nets_def)
    disk_controllers, disk_nodes, disk_edges_list, boot_device_ids = _build_vm_disk_set(
        vm_name, disks_cfg, vm_x, vm_row_y, is_cluster_member
    )

    isos_cfg = vm_cfg.get("isos", [])
    if os_type != "blank" or isos_cfg:
        disk_controllers.append(_cdrom_controller())

    vm_data = _base_vm_data_dict(
        vm_name,
        vm_cfg,
        os_type,
        icon,
        nics,
        disk_controllers,
        has_bmc,
        boot_device_ids,
        power_on,
    )

    if role in ("control-plane", "worker"):
        vm_data["clusterRole"] = role

    _apply_vm_optional_fields(vm_name, vm_cfg, vm_data, role, bmc_ip)

    if force_nested_virt and os_type == "rhcos" and "nestedVirt" not in vm_data:
        vm_data["nestedVirt"] = True

    # Propagate the auto-generated marker (Ruling B) so a template-materialized
    # cluster loaded on the canvas exposes data.generated for count-driven reaping.
    if vm_cfg.get("generated"):
        vm_data["generated"] = True

    vm_node = {
        "id": _id(),
        "type": "vmNode",
        "position": {"x": vm_x, "y": vm_row_y},
        "data": vm_data,
    }

    for de in disk_edges_list:
        de["target"] = vm_node["id"]

    iso_nodes_edges = _build_vm_iso_nodes(
        vm_cfg, vm_name, vm_node["id"], disk_controllers, disks_cfg, vm_x, vm_row_y
    )
    nic_edges = _build_vm_nic_edges(nics_cfg, net_ids, vm_node, is_cluster_member)

    return vm_node, disk_nodes, disk_edges_list, iso_nodes_edges, nic_edges


def _build_container_nics_and_edges(ctr_id, ctr_cfg, net_ids):
    ctr_nics = []
    nic_edges = []
    for i, nic_cfg in enumerate(ctr_cfg.get("nics", [])):
        nic_id = f"nic-{_id()}"
        mac = _mac()
        if nic_cfg.get("mac"):
            mac = nic_cfg["mac"]
        ctr_nics.append(
            {
                "id": nic_id,
                "name": f"eth{i}",
                "mac": mac,
                "model": nic_cfg.get("model", "virtio"),
                "ip": nic_cfg.get("ip", ""),
            }
        )

        net_name = nic_cfg.get("network", "")
        net_node_id = net_ids.get(net_name)
        if net_node_id:
            nic_edges.append(_workload_net_edge(net_node_id, ctr_id, nic_id, "top"))
    return ctr_nics, nic_edges


def _build_container_node(ctr_key, ctr_cfg, net_ids, _nets_def, vm_x, vm_row_y):
    """Build container node and associated disk/edge nodes from container config."""
    ctr_id = _id()
    is_pod = ctr_cfg.get("type") == "pod"

    ctr_nics, nic_edges = _build_container_nics_and_edges(ctr_id, ctr_cfg, net_ids)

    disk_name_to_id = {}
    disk_nodes = []
    disk_edges = []
    ctr_mounts = []
    for disk_idx, disk_cfg in enumerate(ctr_cfg.get("disks", [])):
        disk_id = _id()
        disk_name = f"{ctr_key}-vol{disk_idx}"
        disk_node = {
            "id": disk_id,
            "type": "storageNode",
            "position": {"x": vm_x - 190, "y": vm_row_y + 70 + disk_idx * 100},
            "data": {
                "label": disk_name,
                "name": disk_name,
                "size": disk_cfg.get("size_gb", 10),
                "format": "raw",
                "icon": "\U0001f6e2",
            },
        }
        disk_nodes.append(disk_node)
        disk_name_to_id[disk_name] = disk_id
        ctr_mounts.append(
            {
                "diskNodeId": disk_id,
                "mountPath": disk_cfg.get("mount_path", ""),
            }
        )
        disk_edges.append(
            {
                "id": _id(),
                "source": disk_id,
                "target": ctr_id,
                "sourceHandle": "right",
                "targetHandle": f"mnt-{disk_id}-left",
                "type": "smoothstep",
                "style": {
                    "stroke": _STORAGE_EDGE_STROKE,
                    "strokeWidth": 2,
                    "strokeDasharray": "4 4",
                },
            }
        )

    env_vars = []
    for k, v in (ctr_cfg.get("env") or {}).items():
        env_vars.append({"key": k, "value": str(v)})

    ports = []
    for p in ctr_cfg.get("ports", []):
        if isinstance(p, int):
            ports.append({"containerPort": p, "hostPort": None, "protocol": "tcp"})
        else:
            ports.append(
                {
                    "containerPort": p.get("container_port", 0),
                    "hostPort": p.get("host_port"),
                    "protocol": p.get("protocol", "tcp"),
                }
            )

    ctr_node = {
        "id": ctr_id,
        "type": "containerNode",
        "position": {"x": vm_x, "y": vm_row_y},
        "data": {
            "label": ctr_key,
            "name": ctr_key,
            "image": ctr_cfg.get("image", ""),
            "registryCredentialId": None,
            "registryCredentialName": ctr_cfg.get("registry_credential"),
            "cpus": ctr_cfg.get("cpus", 1),
            "memory": ctr_cfg.get("memory_mb", 512),
            "nics": ctr_nics,
            "envVars": env_vars,
            "ports": ports,
            "command": ctr_cfg.get("command"),
            "restartPolicy": ctr_cfg.get("restart_policy", "always"),
            "privileged": ctr_cfg.get("privileged", False),
            "mounts": ctr_mounts,
            "status": "stopped",
            "icon": "\U0001f4e6",
        },
    }

    if is_pod:
        ctr_node["data"]["isPod"] = True
        ctr_node["data"]["icon"] = "\U0001fadb"
        if "build_content" in ctr_cfg:
            ctr_node["data"]["buildContent"] = bool(ctr_cfg["build_content"])

        init_ctrs = []
        for ic_cfg in ctr_cfg.get("init_containers", []):
            init_ctrs.append(
                _parse_pod_sub_container(
                    ic_cfg, f"init-{len(init_ctrs)}", disk_name_to_id
                )
            )
        ctr_node["data"]["initContainers"] = init_ctrs

        pod_ctrs = []
        for pc_cfg in ctr_cfg.get("containers", []):
            pod_ctrs.append(
                _parse_pod_sub_container(
                    pc_cfg, f"ctr-{len(pod_ctrs)}", disk_name_to_id
                )
            )
        ctr_node["data"]["podContainers"] = pod_ctrs

    return ctr_node, disk_nodes, disk_edges, nic_edges


def _build_container_start_entry(entry, container_name_to_id):
    ctr_id = container_name_to_id.get(entry["container"], "")
    if not ctr_id:
        return None
    return {
        "vmId": ctr_id,
        "containerId": ctr_id,
        "entryType": "container",
        "autoStart": True,
        "waitForVm": None,
        "waitForService": "none",
        "waitForPort": "",
        "delaySeconds": entry.get("delay", 0),
    }


def _build_vm_start_entry(entry, vm_name_to_id):
    vm_id = vm_name_to_id.get(entry.get("vm", ""), "")
    if not vm_id:
        return None
    so = {"vmId": vm_id, "autoStart": entry.get("auto_start", True)}
    wait_name = entry.get("wait_for", "")
    if wait_name and wait_name in vm_name_to_id:
        so["waitForVm"] = vm_name_to_id[wait_name]
    if entry.get("delay"):
        so["delay"] = entry["delay"]
    return so


def _build_start_order(tmpl, vm_name_to_id, container_name_to_id):
    """Build startOrder array from template start_order section."""
    start_order = []
    for entry in tmpl.get("start_order", []):
        if "container" in entry:
            so = _build_container_start_entry(entry, container_name_to_id)
        elif "vm" in entry:
            so = _build_vm_start_entry(entry, vm_name_to_id)
        else:
            so = None
        if so:
            start_order.append(so)
    return start_order


def _generate_ocp_cluster_dns_records(ocp_cfg, top_dns):
    cn = ocp_cfg.get("name")
    bd = ocp_cfg.get("base_domain")
    if not (cn and bd):
        return
    api_vip = ocp_cfg.get("api_vip", "")
    ingress_vip = ocp_cfg.get("ingress_vip", api_vip)
    if not api_vip:
        return
    for rec_name in [f"api.{cn}.{bd}", f"api-int.{cn}.{bd}"]:
        if not any(r.get("name") == rec_name for r in top_dns):
            top_dns.append({"name": rec_name, "ip": api_vip})
    apps_name = f".apps.{cn}.{bd}"
    if not any(r.get("name") == apps_name for r in top_dns):
        top_dns.append({"name": apps_name, "ip": ingress_vip})


def _generate_ocp_dns_records(ocp_section, top_dns):
    """Generate api/api-int/apps DNS records for each normalized OCP cluster."""
    for ocp_cfg in normalize_ocp_section(ocp_section):
        _generate_ocp_cluster_dns_records(ocp_cfg, top_dns)


def _collect_workload_ips(nodes: list) -> dict[str, str]:
    """Map VM/container name (and label) to first static NIC IP."""
    ips: dict[str, str] = {}
    for n in nodes:
        if n.get("type") not in ("vmNode", "containerNode"):
            continue
        data = n.get("data", {})
        ip = ""
        for nic in data.get("nics", []):
            if nic.get("ip"):
                ip = nic["ip"]
                break
        if not ip:
            continue
        name = data.get("name", "")
        label = data.get("label", "")
        if name:
            ips[name] = ip
        if label:
            ips[label] = ip
    return ips


def _resolve_dns_record_entry(rec: dict, workload_ips: dict[str, str]) -> dict:
    """Resolve template target=vm_name to ip when ip is omitted."""
    name = rec.get("name", "")
    if not name:
        return dict(rec)
    ip = str(rec.get("ip") or "").strip()
    target = str(rec.get("target") or "").strip()
    if not ip and target:
        ip = workload_ips.get(target, "")
    out = dict(rec)
    out["ip"] = ip
    return out


def _resolve_dns_records_on_networks(nodes: list) -> None:
    """Resolve dnsRecords targets on each lab network after VMs are built."""
    workload_ips = _collect_workload_ips(nodes)
    for net_node in nodes:
        if net_node.get("type") != "networkNode":
            continue
        data = net_node.get("data", {})
        if data.get("subtype", "network") != "network":
            continue
        if data.get("networkType") == "bmc":
            continue
        records = data.get("dnsRecords")
        if not records:
            continue
        data["dnsRecords"] = [
            _resolve_dns_record_entry(r, workload_ips) for r in records
        ]


def _merge_dns_to_network(net_node, top_dns, workload_ips):
    existing = net_node["data"].get("dnsRecords", [])
    existing_names = {r["name"] for r in existing}
    for rec in top_dns:
        resolved = _resolve_dns_record_entry(rec, workload_ips)
        ip = resolved.get("ip", "")
        if ip and resolved.get("name") and resolved["name"] not in existing_names:
            existing.append({"name": resolved["name"], "ip": ip})
    if existing:
        net_node["data"]["dnsRecords"] = existing


def _apply_dns_records(tmpl, nodes):
    """Apply top-level DNS records to network nodes, with OCP auto-generation."""
    top_dns = list(tmpl.get("dns_records", []))
    _generate_ocp_dns_records(tmpl.get("ocp", {}), top_dns)

    if not top_dns:
        return

    workload_ips = _collect_workload_ips(nodes)
    for net_node in nodes:
        if (
            net_node.get("type") == "networkNode"
            and net_node.get("data", {}).get("subtype") == "network"
            and net_node.get("data", {}).get("networkType") != "bmc"
        ):
            _merge_dns_to_network(net_node, top_dns, workload_ips)
            break


def _validate_uuid_uniqueness(nodes):
    seen_uuids = {}
    for n in nodes:
        d = n.get("data", {})
        u = d.get("smbiosUuid") or d.get("uuid")
        if n.get("type") == "vmNode" and u:
            if u in seen_uuids:
                raise ValueError(
                    f"Duplicate uuid '{u}' on VMs '{seen_uuids[u]}' and '{d.get('name')}'"
                )
            seen_uuids[u] = d.get("name", "")


def _append_nic_network_id(nic, nets_def, net_ids, ids):
    """Append a non-BMC NIC network id to ids if not already present."""
    net = nic.get("network", "")
    if (nets_def.get(net) or {}).get("type") == "bmc":
        return
    nid = net_ids.get(net, net)
    if nid and nid not in ids:
        ids.append(nid)


def _network_ids_from_cluster_members(
    cid, vms_def, vm_cluster_map, net_ids, nets_def
) -> list[str]:
    """Collect unique non-BMC network node IDs from a cluster's member VMs."""
    ids: list[str] = []
    for vm_name, vm_cfg in (vms_def or {}).items():
        if vm_cluster_map.get(vm_name) != cid:
            continue
        for nic in vm_cfg.get("nics", []) or []:
            _append_nic_network_id(nic, nets_def, net_ids, ids)
    return ids


def _infer_cluster_network_ids(
    clusters: list[dict],
    vms_def: dict,
    vm_cluster_map: dict,
    net_ids: dict[str, str],
    nets_def: dict,
) -> None:
    """Populate a cluster's ``networkIds`` from its member VMs' NIC networks when
    not explicitly set.

    Template cluster membership is expressed via member VM NICs (the ``ocp:``
    block has no ``networks`` list), so without this the cluster editor shows no
    member network and the DNS-network prerequisite errors. BMC networks are
    excluded (they are not a cluster member network).
    """
    for cluster in clusters:
        if cluster.get("networkIds"):
            continue
        ids = _network_ids_from_cluster_members(
            cluster.get("id"), vms_def, vm_cluster_map, net_ids, nets_def
        )
        if ids:
            cluster["networkIds"] = ids


def _resolve_cluster_network_names(
    clusters: list[dict], net_ids: dict[str, str]
) -> None:
    """Resolve exported network names in clusters to actual network node IDs.

    After network nodes are created, their actual IDs are available. For clusters
    that have network names (from exported templates), resolve them to the
    corresponding node IDs.
    """
    for cluster in clusters:
        if "_networkNames" in cluster:
            network_ids = []
            for net_name in cluster["_networkNames"]:
                # Try to resolve by name; if not found, assume it's already an ID
                nid = net_ids.get(net_name, net_name)
                network_ids.append(nid)
            if network_ids:
                cluster["networkIds"] = network_ids
            del cluster["_networkNames"]


def _default_dns_network_name(
    nets_def: dict, gateway_network: str | None = None
) -> str:
    """Gateway-outbound default: gateway.network when it has DNS enabled."""
    gw_net = (gateway_network or "").strip()
    if gw_net and gw_net in nets_def:
        net_cfg = nets_def[gw_net]
        if net_cfg.get("type") != "bmc" and (
            net_cfg.get("domain") or net_cfg.get("dns") or net_cfg.get("dns_upstream")
        ):
            return gw_net
    return ""


def _maybe_append_ceph_scaffold(tmpl, clusters, net_ids, nets_def, nodes, edges):
    """Append Ceph scaffold node/edges when kubevirt placement requires it."""
    ceph_cfg = tmpl.get("cephCluster") or tmpl.get("ceph_cluster")
    if not (ceph_cfg and _template_requires_kubevirt(tmpl)):
        return
    from app.services.ceph_scaffold import build_ceph_from_config

    cluster_name_to_id = {
        c["name"]: f"cluster-{c['id']}" for c in clusters if c.get("name")
    }
    ceph_node, ceph_edges = build_ceph_from_config(
        ceph_cfg,
        net_ids=net_ids,
        nets_def=nets_def,
        cluster_name_to_id=cluster_name_to_id,
    )
    nodes.append(ceph_node)
    edges.extend(ceph_edges)


def _materialize_vm_nodes(
    vms_def,
    nets_def,
    net_ids,
    vm_cluster_map,
    requires_kubevirt,
    nodes,
    edges,
    vm_x,
    vm_row_y,
    vm_spacing,
):
    """Materialize VM nodes (+ disks/isos/nics); returns (vm_name_to_id, vm_x)."""
    vm_name_to_id = {}
    for vm_name, vm_cfg in vms_def.items():
        vm_node, disk_nodes, disk_edges, iso_nodes_edges, nic_edges = _build_vm_data(
            vm_name,
            vm_cfg,
            vms_def,
            nets_def,
            net_ids,
            vm_x,
            vm_row_y,
            force_nested_virt=requires_kubevirt,
        )
        _stamp_cluster_membership(vm_node, vm_cluster_map, vm_name)
        nodes.append(vm_node)
        nodes.extend(disk_nodes)
        edges.extend(disk_edges)
        for iso_node, iso_edge in iso_nodes_edges:
            nodes.append(iso_node)
            edges.append(iso_edge)
        edges.extend(nic_edges)
        vm_name_to_id[vm_name] = vm_node["id"]
        vm_x += vm_spacing
    return vm_name_to_id, vm_x


def _showroom_resolver_ips(showroom_cfg, nets_def, gw_net_name):
    """Resolve dnsmasq IPs for showroom app-proxy from the DNS network."""
    from app.services.showroom_scaffold import dns_network_resolver_ips

    dns_net = str(showroom_cfg.get("dns_network") or "").strip() or (
        _default_dns_network_name(nets_def, gw_net_name) or ""
    )
    dns_net_cfg = nets_def.get(dns_net, {}) if dns_net else {}
    return dns_network_resolver_ips(
        str(dns_net_cfg.get("cidr") or ""),
        str(dns_net_cfg.get("dns_server_ip") or dns_net_cfg.get("dnsServerIp") or ""),
    )


def _ensure_showroom_dns_network(showroom_meta, ctr_node, nets_def, gw_net_name):
    """Fill dns_network on showroom meta/node when scaffold omitted it."""
    if showroom_meta.get("dns_network"):
        return
    default_dns = _default_dns_network_name(nets_def, gw_net_name)
    if default_dns:
        showroom_meta["dns_network"] = default_dns
        ctr_node["data"]["dnsNetwork"] = default_dns


def _append_showroom_scaffold(
    tmpl,
    nets_def,
    gw_net_name,
    vm_name_to_id,
    vms_def,
    net_ids,
    gw_node,
    clusters,
    nodes,
    edges,
    container_name_to_id,
    vm_x,
    vm_spacing,
):
    """Scaffold showroom container when enabled and not already in containers."""
    showroom_cfg = tmpl.get("showroom") or {}
    containers_def = tmpl.get("containers", {})
    if not (bool(showroom_cfg.get("enabled")) and "showroom" not in containers_def):
        return None, vm_x

    # Resolve the DNS network up front so the showroom app-proxy nginx gets a
    # request-time resolver (dnsmasq) for the embedded console/oauth upstreams
    # — otherwise nginx does a startup DNS lookup of a not-yet-existent
    # .apps.<cluster> host and crashloops (KubeVirt).
    from app.services.showroom_scaffold import build_showroom_from_config

    resolver_ips = _showroom_resolver_ips(showroom_cfg, nets_def, gw_net_name)
    (
        ctr_node,
        disk_nodes,
        disk_edges,
        nic_edges,
        showroom_meta,
    ) = build_showroom_from_config(
        showroom_cfg,
        vm_name_to_id,
        vms_def,
        net_ids,
        gw_node["position"]["x"] - vm_spacing,
        gw_node["position"]["y"],
        clusters,
        resolver_ips=resolver_ips,
    )
    nodes.append(ctr_node)
    nodes.extend(disk_nodes)
    edges.extend(disk_edges)
    edges.extend(nic_edges)
    container_name_to_id["showroom"] = ctr_node["id"]
    _ensure_showroom_dns_network(showroom_meta, ctr_node, nets_def, gw_net_name)
    return showroom_meta, vm_x + vm_spacing


def _materialize_container_nodes(
    containers_def,
    net_ids,
    nets_def,
    nodes,
    edges,
    container_name_to_id,
    vm_x,
    vm_row_y,
    vm_spacing,
):
    """Materialize explicit container nodes; returns updated vm_x."""
    for ctr_key, ctr_cfg in containers_def.items():
        ctr_node, disk_nodes, disk_edges, nic_edges = _build_container_node(
            ctr_key, ctr_cfg, net_ids, nets_def, vm_x, vm_row_y
        )
        nodes.append(ctr_node)
        nodes.extend(disk_nodes)
        edges.extend(disk_edges)
        edges.extend(nic_edges)
        container_name_to_id[ctr_key] = ctr_node["id"]
        vm_x += vm_spacing
    return vm_x


def _collect_hidden_node_ids(tmpl, all_name_to_id):
    """Resolve template hidden_nodes names to node IDs."""
    hidden_ids = []
    for name in tmpl.get("hidden_nodes", []):
        nid = all_name_to_id.get(name)
        if nid:
            hidden_ids.append(nid)
    return hidden_ids


def _assemble_topology_result(
    nodes, edges, external_ips, start_order, hidden_ids, clusters, showroom_meta, tmpl
):
    """Assemble the final topology dict with optional template sections."""
    result = {
        "nodes": nodes,
        "edges": edges,
        "externalIps": external_ips,
        "startOrder": start_order,
        "hiddenNodeIds": hidden_ids,
        "clusters": clusters,
    }
    if showroom_meta is not None:
        result["showroom"] = showroom_meta
    elif tmpl.get("showroom"):
        result["showroom"] = tmpl["showroom"]
    if tmpl.get("placement"):
        result["placement"] = tmpl["placement"]
    if tmpl.get("workloads"):
        result["workloads"] = tmpl["workloads"]
    if tmpl.get("requirements_content"):
        result["requirements_content"] = tmpl["requirements_content"]
    if tmpl.get("workloadsDone"):
        result["workloadsDone"] = tmpl["workloadsDone"]
    return result


def _generate_topology_from_vms(
    tmpl,
    bmc_password="password",  # pragma: allowlist secret
    external_access=False,
):
    """Generic YAML-driven topology generator.

    Reads the ``vms`` and ``networks`` sections from a fully-declarative
    template YAML and converts them to canvas JSONB (nodes + edges).
    """
    nodes = []
    edges = []

    vms_def = tmpl.get("vms", {})
    nets_def = tmpl.get("networks", {})
    gw_def = tmpl.get("gateway", {})

    # Multi-cluster OCP: normalize the ocp section, materialize any missing
    # control-plane/worker VMs, and stamp cluster membership on member nodes.
    vms_def, clusters, vm_cluster_map = _prepare_ocp_clusters(tmpl, vms_def)

    VM_SPACING = 400
    GW_Y = 0
    NET_ROW_Y = 150
    VM_ROW_Y = 350

    net_nodes, net_ids = _create_network_nodes(
        nets_def, bmc_password, NET_ROW_Y, VM_SPACING
    )
    nodes.extend(net_nodes)

    # Resolve exported network names in clusters to actual network node IDs
    _resolve_cluster_network_names(clusters, net_ids)
    _infer_cluster_network_ids(clusters, vms_def, vm_cluster_map, net_ids, nets_def)

    gw_node, external_ips, gw_edges, gw_net_name = _create_gateway_node(
        gw_def, vms_def, tmpl, external_access, GW_Y, nets_def
    )
    nodes.append(gw_node)
    edges.extend(gw_edges)
    if gw_net_name and gw_net_name in net_ids:
        edges.append(_gw_net_edge(gw_node["id"], net_ids[gw_net_name]))

    # Cluster boundary group nodes must precede their child VM nodes.
    nodes.extend(_build_cluster_boundary_nodes(clusters))
    _add_cluster_boundary_network_edges(clusters, nodes, edges)
    _maybe_append_ceph_scaffold(tmpl, clusters, net_ids, nets_def, nodes, edges)

    requires_kubevirt = _template_requires_kubevirt(tmpl)
    vm_name_to_id, vm_x = _materialize_vm_nodes(
        vms_def,
        nets_def,
        net_ids,
        vm_cluster_map,
        requires_kubevirt,
        nodes,
        edges,
        150,
        VM_ROW_Y,
        VM_SPACING,
    )

    container_name_to_id = {}
    showroom_meta, vm_x = _append_showroom_scaffold(
        tmpl,
        nets_def,
        gw_net_name,
        vm_name_to_id,
        vms_def,
        net_ids,
        gw_node,
        clusters,
        nodes,
        edges,
        container_name_to_id,
        vm_x,
        VM_SPACING,
    )
    vm_x = _materialize_container_nodes(
        tmpl.get("containers", {}),
        net_ids,
        nets_def,
        nodes,
        edges,
        container_name_to_id,
        vm_x,
        VM_ROW_Y,
        VM_SPACING,
    )

    start_order = _build_start_order(tmpl, vm_name_to_id, container_name_to_id)
    _apply_dns_records(tmpl, nodes)
    _resolve_dns_records_on_networks(nodes)
    _validate_uuid_uniqueness(nodes)
    _assign_bmc_ips(nodes, nets_def)

    all_name_to_id = {**vm_name_to_id, **container_name_to_id, **net_ids}
    hidden_ids = _collect_hidden_node_ids(tmpl, all_name_to_id)
    return _assemble_topology_result(
        nodes,
        edges,
        external_ips,
        start_order,
        hidden_ids,
        clusters,
        showroom_meta,
        tmpl,
    )


def _library_ids_from_storage_nodes(nodes: list[dict]) -> list[str]:
    """Collect libraryItemId values from storage nodes."""
    lib_ids = []
    for n in nodes:
        if n.get("type") != "storageNode":
            continue
        lid = n.get("data", {}).get("libraryItemId")
        if lid:
            lib_ids.append(lid)
    return lib_ids


def _collect_iso_item_ids(nodes: list[dict], db) -> set[str]:
    """Build set of library item IDs that are actually ISOs (check DB)."""
    if not db:
        return set()
    from app.models.library import LibraryItem

    lib_ids = _library_ids_from_storage_nodes(nodes)
    if not lib_ids:
        return set()
    items = (
        db.query(LibraryItem.id, LibraryItem.format)
        .filter(LibraryItem.id.in_(lib_ids))
        .all()
    )
    return {i.id for i in items if i.format == "iso"}


def _build_nic_to_net_map(
    edges: list[dict], net_names: dict[str, str]
) -> dict[str, str]:
    """Build NIC -> network mapping from edges."""
    nic_to_net = {}

    def _extract_nic_id(handle: str) -> str:
        h = handle.removeprefix("nic-")
        for suffix in ("-top", "-bottom"):
            if h.endswith(suffix):
                h = h.removesuffix(suffix)
                break
        return h

    for e in edges:
        src = e.get("source", "")
        tgt = e.get("target", "")
        src_h = e.get("sourceHandle", "")
        tgt_h = e.get("targetHandle", "")
        if src in net_names and tgt_h.startswith("nic-"):
            nic_to_net[_extract_nic_id(tgt_h)] = net_names[src]
        elif tgt in net_names and src_h.startswith("nic-"):
            nic_to_net[_extract_nic_id(src_h)] = net_names[tgt]
    return nic_to_net


def _export_dns_record(rec: dict) -> dict | None:
    """Emit only schema-allowed dns_records fields (name/ip/target)."""
    if not isinstance(rec, dict):
        return None
    item: dict = {}
    if rec.get("name") is not None:
        item["name"] = rec["name"]
    if rec.get("ip") is not None:
        item["ip"] = rec["ip"]
    if rec.get("target") is not None:
        item["target"] = rec["target"]
    return item if item.get("name") else None


def _export_dns_records(records) -> list[dict]:
    out: list[dict] = []
    for rec in records or []:
        item = _export_dns_record(rec)
        if item:
            out.append(item)
    return out


def apply_topology_export_metadata(result: dict, topology: dict) -> None:
    """Preserve legacy OCP metadata and shared project/pattern export settings."""
    if "ocp" not in result:
        ocp_meta = topology.get("ocpMeta", {})
        if ocp_meta.get("clusterName"):
            result["ocp"] = {
                "name": ocp_meta["clusterName"],
                "base_domain": ocp_meta.get("baseDomain", "ocp.local"),
            }
    for key in ("disconnected", "bastion_services"):
        if topology.get(key):
            result[key] = topology[key]
    if topology.get("dns_records"):
        result["dns_records"] = sanitize_template_dns_records(topology["dns_records"])


def sanitize_template_dns_records(records) -> list[dict]:
    """Public helper: keep only schema-allowed dns_records fields."""
    return _export_dns_records(records)


def _export_single_network(d):
    net_out = {}
    if d.get("cidr"):
        net_out["cidr"] = d["cidr"]
    if d.get("dhcp"):
        net_out["dhcp"] = True
    if d.get("dnsDomain"):
        net_out["domain"] = d["dnsDomain"]
    if d.get("dnsRecords"):
        net_out["dns_records"] = _export_dns_records(d["dnsRecords"])
    if d.get("dnsUpstream"):
        net_out["dns_upstream"] = True
    if d.get("networkType") == "bmc":
        net_out["type"] = "bmc"
        if d.get("bmcUsername"):
            net_out["bmc_username"] = d["bmcUsername"]
        if d.get("bmcPassword"):
            net_out["bmc_password"] = d["bmcPassword"]
    elif d.get("networkType") == "migration":
        net_out["type"] = "migration"
    if d.get("allowNestedMacs") and d.get("networkType") != "migration":
        # migration implies nested MACs on import; only export the explicit toggle
        net_out["allow_nested_macs"] = True
    return net_out


def _export_networks(net_nodes: dict, net_names: dict[str, str]) -> dict:
    """Export networks section from network nodes."""
    networks = {}
    for nid, nn in net_nodes.items():
        d = nn.get("data", {})
        if d.get("subtype") == "gateway":
            continue
        networks[net_names[nid]] = _export_single_network(d)
    return networks


def _parse_outbound_ports(d):
    ports_str = d.get("outboundPorts", "")
    if not ports_str or d.get("outboundPolicy") != "restrict":
        return []
    ports: list[int | str] = []
    for p in ports_str.split(","):
        p = p.strip()
        if p.isdigit():
            ports.append(int(p))
        elif p:
            ports.append(p)
    return ports


def _export_port_forwards(d):
    pfs = d.get("portForwards", [])
    if not pfs:
        return []
    return [
        {
            "ext_port": int(pf.get("extPort", 0)),
            "int_ip": pf.get("intIp", ""),
            "int_port": int(pf.get("intPort", 0)),
            "proto": pf.get("proto", "tcp"),
        }
        for pf in pfs
        if pf.get("extPort") and pf.get("intIp")
    ]


def _find_gateway_network(gw_id, edges, net_names):
    for e in edges:
        if e.get("source") == gw_id and e.get("target") in net_names:
            return net_names[e["target"]]
        if e.get("target") == gw_id and e.get("source") in net_names:
            return net_names[e["source"]]
    return None


def _export_gateway(
    net_nodes: dict, edges: list[dict], net_names: dict[str, str]
) -> dict:
    """Export gateway section from gateway node."""
    gateway: dict[str, object] = {}
    for nn in net_nodes.values():
        d = nn.get("data", {})
        if d.get("subtype") != "gateway":
            continue
        ports = _parse_outbound_ports(d)
        if ports:
            gateway["outbound_ports"] = ports
        if d.get("gatewayMode") == "nat-portforward":
            gateway["external_access"] = True
            port_forwards = _export_port_forwards(d)
            if port_forwards:
                gateway["port_forwards"] = port_forwards
        net_name = _find_gateway_network(nn["id"], edges, net_names)
        if net_name:
            gateway["network"] = net_name
        break
    return gateway


def _is_iso_storage_node(snode, _iso_item_ids):
    sd = snode.get("data", {})
    if sd.get("format") == "iso":
        return True
    lid = sd.get("libraryItemId", "")
    return lid in _iso_item_ids


def _build_disk_output(sn, dc=None):
    sd = sn.get("data", {})
    disk_out = {}
    disk_name = sd.get("name", "")
    if disk_name:
        disk_out["name"] = disk_name
    disk_out["size_gb"] = sd.get("size", 50)
    if dc and dc.get("bus") and dc["bus"] != "virtio":
        disk_out["bus"] = dc["bus"]
    if dc and dc.get("rotationRate") is not None:
        disk_out["rotation_rate"] = dc["rotationRate"]
    if sd.get("libraryItemId"):
        disk_out["library_item_id"] = sd["libraryItemId"]
    if sd.get("libraryItemName"):
        disk_out["library_item_name"] = sd["libraryItemName"]
    return disk_out


def _find_disk_for_controller(dc, storage_ids, storage_nodes, vm_edges, _iso_item_ids):
    for sid in storage_ids:
        sn = storage_nodes.get(sid)
        if not sn:
            continue
        for e in vm_edges:
            th = e.get("targetHandle", "")
            sh = e.get("sourceHandle", "")
            if (e["source"] == sid and dc["id"] in th) or (
                e["target"] == sid and dc["id"] in sh
            ):
                if _is_iso_storage_node(sn, _iso_item_ids):
                    break
                return _build_disk_output(sn, dc)
    return None


def _export_vm_disks(
    vm: dict,
    vm_edges: list[dict],
    storage_ids: list[str],
    storage_nodes: dict,
    _iso_item_ids: set[str],
) -> list[dict]:
    """Export disks for a VM."""
    d = vm.get("data", {})
    disk_controllers = d.get("diskControllers", [])
    disks = []

    for dc in disk_controllers:
        if dc.get("name", "").startswith("cdrom"):
            continue
        disk_out = _find_disk_for_controller(
            dc, storage_ids, storage_nodes, vm_edges, _iso_item_ids
        )
        if disk_out:
            disks.append(disk_out)
    if not disks:
        for dc in disk_controllers:
            if not dc.get("name", "").startswith("cdrom"):
                disks.append({"size_gb": 50})
    return disks


def _extract_iso_entry(sn, is_cdrom, _iso_item_ids):
    if not (is_cdrom or _is_iso_storage_node(sn, _iso_item_ids)):
        return None
    sd = sn.get("data", {})
    if not sd.get("libraryItemId"):
        return None
    return {
        "name": sd.get("name", "iso"),
        "library_item_id": sd["libraryItemId"],
        "library_item_name": sd.get("libraryItemName", ""),
    }


def _check_iso_from_controller(dc, storage_ids, storage_nodes, vm_edges, _iso_item_ids):
    is_cdrom = dc.get("name", "").startswith("cdrom")
    isos = []
    for sid in storage_ids:
        sn = storage_nodes.get(sid)
        if not sn:
            continue
        for e in vm_edges:
            th = e.get("targetHandle", "")
            sh = e.get("sourceHandle", "")
            if (e["source"] == sid and dc["id"] in th) or (
                e["target"] == sid and dc["id"] in sh
            ):
                entry = _extract_iso_entry(sn, is_cdrom, _iso_item_ids)
                if entry:
                    isos.append(entry)
                break
    return isos


def _export_vm_isos(
    vm: dict,
    vm_edges: list[dict],
    storage_ids: list[str],
    storage_nodes: dict,
    _iso_item_ids: set[str],
) -> list[dict]:
    """Export ISOs for a VM."""
    d = vm.get("data", {})
    disk_controllers = d.get("diskControllers", [])
    isos = []
    for dc in disk_controllers:
        isos.extend(
            _check_iso_from_controller(
                dc, storage_ids, storage_nodes, vm_edges, _iso_item_ids
            )
        )
    return isos


def _export_vm_role(d):
    if d.get("clusterRole") in ("control-plane", "worker"):
        return d["clusterRole"]
    tags = d.get("tags", {})
    ag = tags.get("AnsibleGroup", "")
    if "bastions" in ag:
        return "bastion"
    if "controllers" in ag:
        return "control-plane"
    if "workers" in ag:
        return "worker"
    if d.get("os") == "blank":
        return "blank"
    return ""


def _export_standalone_ocp_vm_flags(d, vm_out):
    """Export per-VM OCP flags for non-cluster-member (standalone) VMs."""
    if d.get("clusterId"):
        return
    if d.get("recertEnabled"):
        vm_out["recert"] = True
    if d.get("ocpMonitor"):
        vm_out["ocp_monitor"] = True
    if d.get("configureBastionBrowser"):
        vm_out["configure_bastion_browser"] = True


def _export_vm_bmc_fields(d, vm_out):
    """Keep explicit BMC values so shared defaults cannot change a roundtrip."""
    if "bmcEnabled" in d:
        vm_out["bmc"] = bool(d["bmcEnabled"])
    if d.get("bmcIp"):
        vm_out["bmc_ip"] = d["bmcIp"]


def _export_vm_tags_if_custom(d, vm_out):
    """Keep explicit tags, including empty overrides of shared defaults."""
    if "tags" in d:
        vm_out["tags"] = copy.deepcopy(d["tags"])


def _export_vm_flags(d, vm_out):
    if "nestedVirt" in d:
        vm_out["nested_virt"] = d["nestedVirt"]
    if "secureBoot" in d:
        vm_out["secure_boot"] = bool(d["secureBoot"])
    smbios_uuid = d.get("smbiosUuid") or d.get("uuid")
    if smbios_uuid:
        vm_out["uuid"] = smbios_uuid
    if "powerOnAtDeploy" in d:
        vm_out["power_on"] = bool(d["powerOnAtDeploy"])
    # OCP flags (recert/ocp_monitor/configure_bastion_browser) are cluster-level
    # now — exported on the ``ocp:`` cluster, not per-VM — for cluster members.
    # Non-member VMs (legacy standalone RHCOS) still export them per-VM.
    _export_standalone_ocp_vm_flags(d, vm_out)
    if "serialExecType" in d:
        vm_out["serial_exec"] = d["serialExecType"] or False
    if "headless" in d:
        vm_out["serial_only"] = bool(d["headless"])
    if d.get("machineType"):
        vm_out["machine_type"] = d["machineType"]
    if "legacyRootBus" in d:
        vm_out["legacy_root_bus"] = bool(d["legacyRootBus"])
    _export_vm_bmc_fields(d, vm_out)
    _export_vm_tags_if_custom(d, vm_out)


def _export_vm_cloud_init(d, vm_out):
    for target, source in _VM_SETTING_FIELDS:
        if source in d:
            vm_out[target] = copy.deepcopy(d[source])


def _export_vm_nics(d, nic_to_net):
    nics_out = []
    for nic in d.get("nics", []):
        nic_out = {}
        net_name = nic_to_net.get(nic["id"], "")
        if net_name:
            nic_out["network"] = net_name
        model = nic.get("model", "virtio")
        nic_out["model"] = model
        if nic.get("ip"):
            nic_out["ip"] = nic["ip"]
        nics_out.append(nic_out)
    return nics_out


def _export_vm(
    vm: dict,
    edge_by_target: dict,
    nodes: list[dict],
    _net_names: dict[str, str],
    nic_to_net: dict[str, str],
    _iso_item_ids: set[str],
    cluster_names: dict[str, str] | None = None,
) -> dict:
    """Export a single VM to template dict format."""
    d = vm.get("data", {})
    vm_out: dict[str, object] = {}

    role = _export_vm_role(d)
    if role:
        vm_out["role"] = role

    cluster_id = d.get("clusterId")
    if cluster_id:
        vm_out["cluster"] = (cluster_names or {}).get(cluster_id, cluster_id)

    vm_out["vcpus"] = d.get("vcpus", 2)
    vm_out["ram_gb"] = d.get("ram", 4)
    vm_out["os"] = d.get("os", "rhcos")
    vm_out["firmware"] = d.get("firmware", "uefi")

    _export_vm_flags(d, vm_out)
    _export_vm_cloud_init(d, vm_out)

    vm_edges = edge_by_target.get(vm["id"], [])
    storage_ids = []
    for e in vm_edges:
        if e.get("targetHandle", "").startswith("dp-"):
            storage_ids.append(e["source"])
        elif e.get("sourceHandle", "").startswith("dp-"):
            storage_ids.append(e["target"])
    storage_nodes = {n["id"]: n for n in nodes if n.get("type") == "storageNode"}

    vm_out["disks"] = _export_vm_disks(
        vm, vm_edges, storage_ids, storage_nodes, _iso_item_ids
    )

    isos = _export_vm_isos(vm, vm_edges, storage_ids, storage_nodes, _iso_item_ids)
    if isos:
        vm_out["isos"] = isos

    if d.get("pxeBootIsoId"):
        vm_out["pxe_boot_iso_id"] = d["pxeBootIsoId"]
    if d.get("pxeBootIsoName"):
        vm_out["pxe_boot_iso_name"] = d["pxeBootIsoName"]

    vm_out["nics"] = _export_vm_nics(d, nic_to_net)

    return vm_out


def _resolve_disk_name(disk_node_id, all_storage_nodes):
    node = all_storage_nodes.get(disk_node_id)
    if node:
        return node.get("data", {}).get("name", disk_node_id[:8])
    return disk_node_id[:8]


def _find_container_nic_net_name(nic_id, ctr_node_id, edges, net_nodes):
    handle_top = f"nic-{nic_id}-top"
    handle_bottom = f"nic-{nic_id}-bottom"
    for edge in edges:
        if edge.get("source") == ctr_node_id and edge.get("sourceHandle") in (
            handle_top,
            handle_bottom,
        ):
            net_node = net_nodes.get(edge["target"])
            if net_node:
                return net_node.get("data", {}).get("name")
        elif edge.get("target") == ctr_node_id and edge.get("targetHandle") in (
            handle_top,
            handle_bottom,
        ):
            net_node = net_nodes.get(edge["source"])
            if net_node:
                return net_node.get("data", {}).get("name")
    return None


def _export_container_nics(cd, ctr_node_id, edges, net_nodes):
    nics_export = []
    for nic in cd.get("nics", []):
        nic_id = nic.get("id", "")
        net_name = _find_container_nic_net_name(nic_id, ctr_node_id, edges, net_nodes)
        nic_entry = {}
        if net_name:
            nic_entry["network"] = net_name
        if nic.get("ip"):
            nic_entry["ip"] = nic["ip"]
        if nic.get("model") and nic["model"] != "virtio":
            nic_entry["model"] = nic["model"]
        if nic_entry:
            nics_export.append(nic_entry)
    return nics_export


def _export_container_disks(cd, all_storage_nodes):
    disks_export = []
    for mount in cd.get("mounts", []):
        disk_node = all_storage_nodes.get(mount.get("diskNodeId", ""))
        if disk_node:
            dd = disk_node.get("data", {})
            disks_export.append(
                {
                    "size_gb": dd.get("size", 10),
                    "mount_path": mount.get("mountPath", ""),
                }
            )
    return disks_export


def _export_sub_mounts(sc, all_storage_nodes) -> list:
    return [
        {
            "disk": _resolve_disk_name(m.get("diskNodeId", ""), all_storage_nodes),
            "mount_path": m.get("mountPath", ""),
        }
        for m in sc.get("mounts", [])
        if m.get("diskNodeId")
    ]


def _export_sub_container(sc, all_storage_nodes):
    entry: dict = {"name": sc["name"], "image": sc.get("image", "")}
    if sc.get("command"):
        entry["command"] = sc["command"]
    if sc.get("envVars"):
        entry["env"] = {ev["key"]: ev["value"] for ev in sc["envVars"] if ev.get("key")}
    mounts = _export_sub_mounts(sc, all_storage_nodes)
    if mounts:
        entry["mounts"] = mounts
    if sc.get("ports"):
        entry["ports"] = [
            p["containerPort"] for p in sc["ports"] if p.get("containerPort")
        ]
    return entry


def _export_pod_container(cd, nics_export, disks_export, all_storage_nodes):
    ctr_export: dict = {"type": "pod"}
    if "buildContent" in cd:
        ctr_export["build_content"] = bool(cd["buildContent"])
    if nics_export:
        ctr_export["nics"] = nics_export
    if cd.get("restartPolicy", "always") != "always":
        ctr_export["restart_policy"] = cd["restartPolicy"]
    if cd.get("privileged"):
        ctr_export["privileged"] = True

    init_ctrs_export = []
    for ic in cd.get("initContainers", []):
        init_ctrs_export.append(_export_sub_container(ic, all_storage_nodes))
    if init_ctrs_export:
        ctr_export["init_containers"] = init_ctrs_export

    pod_ctrs_export = []
    for pc in cd.get("podContainers", []):
        pc_entry = _export_sub_container(pc, all_storage_nodes)
        if pc.get("cpus", 1) != 1:
            pc_entry["cpus"] = pc["cpus"]
        if pc.get("memory", 512) != 512:
            pc_entry["memory_mb"] = pc["memory"]
        pod_ctrs_export.append(pc_entry)
    if pod_ctrs_export:
        ctr_export["containers"] = pod_ctrs_export

    if disks_export:
        ctr_export["disks"] = disks_export

    return ctr_export


def _export_single_container_ports(cd) -> list:
    ports = []
    for p in cd.get("ports", []):
        entry = {"container_port": p["containerPort"]}
        if p.get("hostPort"):
            entry["host_port"] = p["hostPort"]
        if p.get("protocol", "tcp") != "tcp":
            entry["protocol"] = p["protocol"]
        ports.append(entry)
    return ports


def _apply_single_container_resources(ctr_export: dict, cd: dict) -> None:
    if cd.get("registryCredentialName"):
        ctr_export["registry_credential"] = cd["registryCredentialName"]
    if cd.get("cpus", 1) != 1:
        ctr_export["cpus"] = cd["cpus"]
    if cd.get("memory", 512) != 512:
        ctr_export["memory_mb"] = cd["memory"]
    if cd.get("privileged"):
        ctr_export["privileged"] = True
    if cd.get("restartPolicy", "always") != "always":
        ctr_export["restart_policy"] = cd["restartPolicy"]
    if cd.get("command"):
        ctr_export["command"] = cd["command"]


def _export_single_container(cd, nics_export, disks_export):
    ctr_export: dict = {"image": cd.get("image", "")}
    _apply_single_container_resources(ctr_export, cd)
    if nics_export:
        ctr_export["nics"] = nics_export
    if cd.get("envVars"):
        ctr_export["env"] = {
            ev["key"]: ev["value"] for ev in cd["envVars"] if ev.get("key")
        }
    if cd.get("ports"):
        ctr_export["ports"] = _export_single_container_ports(cd)
    if disks_export:
        ctr_export["disks"] = disks_export
    return ctr_export


def _export_containers(
    container_nodes: list[dict],
    edges: list[dict],
    net_nodes: dict,
    all_storage_nodes: dict,
) -> dict:
    """Export containers section from container nodes."""
    containers = {}
    for ctr_node in container_nodes:
        cd = ctr_node.get("data", {})
        ctr_name = cd.get("name", "container")

        nics_export = _export_container_nics(cd, ctr_node["id"], edges, net_nodes)
        disks_export = _export_container_disks(cd, all_storage_nodes)

        if cd.get("isPod"):
            containers[ctr_name] = _export_pod_container(
                cd, nics_export, disks_export, all_storage_nodes
            )
        else:
            containers[ctr_name] = _export_single_container(
                cd, nics_export, disks_export
            )

    return containers


def _export_container_start_entry(entry, container_nodes):
    ctr_node = next(
        (
            n
            for n in container_nodes
            if n["id"] == entry.get("containerId", entry.get("vmId", ""))
        ),
        None,
    )
    if not ctr_node:
        return None
    so_entry = {"container": ctr_node["data"]["name"]}
    if entry.get("delaySeconds"):
        so_entry["delay"] = entry["delaySeconds"]
    return so_entry


def _export_vm_start_entry(entry, id_to_name):
    so_entry = {"vm": id_to_name.get(entry.get("vmId", ""), "")}
    if entry.get("waitForVm"):
        so_entry["wait_for"] = id_to_name.get(entry["waitForVm"], "")
    if "autoStart" in entry:
        so_entry["auto_start"] = entry["autoStart"]
    if entry.get("delay"):
        so_entry["delay"] = entry["delay"]
    return so_entry


def _export_start_order(
    topology: dict, container_nodes: list[dict], id_to_name: dict[str, str]
) -> list[dict]:
    """Export start_order section from topology."""
    start_order = topology.get("startOrder", [])
    if not start_order:
        return []

    so_out = []
    for entry in start_order:
        if entry.get("entryType") == "container":
            so_entry = _export_container_start_entry(entry, container_nodes)
            if so_entry:
                so_out.append(so_entry)
        else:
            so_out.append(_export_vm_start_entry(entry, id_to_name))
    return so_out


# camelCase topology cluster key -> snake_case template ``ocp:`` key.
_OCP_EXPORT_FIELDS = [
    ("name", "name"),
    ("type", "type"),
    ("baseDomain", "base_domain"),
    ("apiVip", "api_vip"),
    ("ingressVip", "ingress_vip"),
    ("workers", "workers"),
    ("controlPlaneCpu", "control_plane_cpu"),
    ("controlPlaneMemory", "control_plane_memory_gb"),
    # Legacy scalar control_plane_disk / worker_disk are not in the template
    # schema — disk lists below are the supported shape.
    ("workerCpu", "worker_cpu"),
    ("workerMemory", "worker_memory_gb"),
    ("ocpVersion", "ocp_version"),
    ("ocpDistribution", "distribution"),
    ("pullThroughRegistry", "pull_through_registry"),
    ("vmDefaults", "vm_defaults"),
]


def _resolve_network_ids_to_names(
    network_ids: list[str], net_id_to_name: dict[str, str]
) -> list[str]:
    """Resolve network node IDs to their names for export."""
    names = []
    for nid in network_ids:
        name = net_id_to_name.get(nid, nid)
        names.append(name)
    return names


def _copy_ocp_export_fields(cluster, entry):
    """Copy mapped camelCase→snake_case fields, omitting missing/None values."""
    for src, dst in _OCP_EXPORT_FIELDS:
        if src not in cluster:
            continue
        val = cluster[src]
        if val is None:
            continue
        entry[dst] = val / 1024 if dst.endswith("_memory_gb") else copy.deepcopy(val)


def _normalize_export_cluster_disk(disk: dict) -> dict:
    """Map topology camelCase disk dicts to schema snake_case (size_gb, …)."""
    out: dict = {}
    size = disk.get("size_gb", disk.get("sizeGb"))
    if size is not None:
        out["size_gb"] = size
    if disk.get("bootable"):
        out["bootable"] = True
    mount = disk.get("ocp_mount", disk.get("ocpMount"))
    if mount:
        out["ocp_mount"] = mount
    return out


def _normalize_export_cluster_disks(disks) -> list[dict]:
    return [
        _normalize_export_cluster_disk(d)
        for d in (disks or [])
        if isinstance(d, dict) and _normalize_export_cluster_disk(d)
    ]


def _export_ocp_cluster_flags_and_disks(cluster, entry):
    """Export cluster-level OCP flags and per-role disk lists when set."""
    if cluster.get("recert"):
        entry["recert"] = True
    if cluster.get("monitorHealth"):
        entry["ocp_monitor"] = True
    if cluster.get("configureBastionBrowser"):
        entry["configure_bastion_browser"] = True
    if cluster.get("controlPlaneDisks"):
        entry["control_plane_disks"] = _normalize_export_cluster_disks(
            cluster["controlPlaneDisks"]
        )
    if cluster.get("workerDisks"):
        entry["worker_disks"] = _normalize_export_cluster_disks(cluster["workerDisks"])


def _export_one_ocp_cluster(cluster, net_id_to_name):
    """Map one camelCase topology cluster to a snake_case template ocp entry."""
    entry: dict[str, object] = {}
    _copy_ocp_export_fields(cluster, entry)
    _export_ocp_cluster_flags_and_disks(cluster, entry)
    if cluster.get("networkIds"):
        network_names = _resolve_network_ids_to_names(
            cluster["networkIds"], net_id_to_name
        )
        if network_names:
            entry["networks"] = network_names
    return entry


def _export_ocp_clusters(
    topology: dict, net_id_to_name: dict[str, str] | None = None
) -> list[dict]:
    """Emit the template ``ocp:`` list from ``topology['clusters']``.

    Maps each camelCase cluster object to snake_case template keys. Includes
    per-role disk lists (controlPlaneDisks/workerDisks) and network names
    (resolved from networkIds). Returns an empty list for non-OCP topologies
    (no ``clusters``) so exports stay unchanged. Any field whose value is ``None``
    is omitted so round-trip treats absent == ``None`` (rather than exporting
    a literal ``null``).
    """
    if net_id_to_name is None:
        net_id_to_name = {}

    out = []
    for cluster in topology.get("clusters", []) or []:
        out.append(_export_one_ocp_cluster(cluster, net_id_to_name))
    return out


def _index_topology_for_export(topology, db):
    """Index nodes/edges and collect ISO library IDs for template export."""
    nodes = topology.get("nodes", [])
    edges = topology.get("edges", [])
    iso_item_ids = _collect_iso_item_ids(nodes, db)
    net_nodes = {n["id"]: n for n in nodes if n.get("type") == "networkNode"}
    vm_nodes = [n for n in nodes if n.get("type") == "vmNode"]
    edge_by_target: dict[str, list] = {}
    for e in edges:
        edge_by_target.setdefault(e["target"], []).append(e)
    net_names = {}
    for nid, nn in net_nodes.items():
        d = nn.get("data", {})
        if d.get("subtype") == "gateway":
            continue
        net_names[nid] = d.get("name", d.get("label", nid[:8]))
    return nodes, edges, iso_item_ids, net_nodes, vm_nodes, edge_by_target, net_names


def _export_topology_vms(
    topology, vm_nodes, edge_by_target, nodes, net_names, nic_to_net, iso_item_ids
):
    """Export all VM nodes to a name→config mapping."""
    cluster_names = {
        c["id"]: c.get("name", c["id"])
        for c in (topology.get("clusters") or [])
        if c.get("id")
    }
    vms = {}
    for vm in vm_nodes:
        d = vm.get("data", {})
        name = d.get("name", d.get("label", vm["id"][:8]))
        vms[name] = _export_vm(
            vm,
            edge_by_target,
            nodes,
            net_names,
            nic_to_net,
            iso_item_ids,
            cluster_names,
        )
    return vms


def _partition_container_nodes(nodes):
    """Split container nodes into non-showroom vs showroom lists."""
    container_nodes = [
        n
        for n in nodes
        if n.get("type") == "containerNode" and not n.get("data", {}).get("isShowroom")
    ]
    showroom_nodes = [
        n
        for n in nodes
        if n.get("type") == "containerNode" and n.get("data", {}).get("isShowroom")
    ]
    return container_nodes, showroom_nodes


def _node_id_to_name_map(nodes):
    """Map node IDs to friendly names for start_order / hidden_nodes."""
    id_to_name = {}
    for n in nodes:
        d = n.get("data", {})
        id_to_name[n["id"]] = d.get("name", d.get("label", n["id"][:8]))
    return id_to_name


def _attach_export_optional_sections(
    result,
    topology,
    nodes,
    edges,
    net_nodes,
    net_id_to_name,
    container_nodes,
    showroom_nodes,
    id_to_name,
):
    """Attach containers, start_order, hidden, showroom, ceph, workloads sections."""
    if container_nodes:
        all_storage_nodes = {
            n["id"]: n for n in nodes if n.get("type") == "storageNode"
        }
        result["containers"] = _export_containers(
            container_nodes, edges, net_nodes, all_storage_nodes
        )

    so_out = _export_start_order(topology, container_nodes + showroom_nodes, id_to_name)
    if so_out:
        result["start_order"] = so_out

    hidden = topology.get("hiddenNodeIds", [])
    if hidden:
        result["hidden_nodes"] = [id_to_name.get(h, h) for h in hidden]

    from app.services.showroom_scaffold import export_showroom_section

    showroom_export = export_showroom_section(
        topology, showroom_nodes, id_to_name, edges, net_nodes
    )
    if showroom_export:
        result["showroom"] = showroom_export

    from app.services.ceph_scaffold import export_ceph_section

    ceph_export = export_ceph_section(topology, net_id_to_name)
    if ceph_export:
        result["cephCluster"] = ceph_export

    if topology.get("workloads"):
        result["workloads"] = topology["workloads"]
    if topology.get("requirements_content"):
        result["requirements_content"] = topology["requirements_content"]
    if topology.get("workloadsDone"):
        result["workloadsDone"] = topology["workloadsDone"]


def export_topology_to_template(topology: dict, db=None) -> dict:
    """Reverse-map a canvas topology JSONB to a simple infra_template YAML dict."""
    (
        nodes,
        edges,
        iso_item_ids,
        net_nodes,
        vm_nodes,
        edge_by_target,
        net_names,
    ) = _index_topology_for_export(topology, db)

    nic_to_net = _build_nic_to_net_map(edges, net_names)
    networks = _export_networks(net_nodes, net_names)
    gateway = _export_gateway(net_nodes, edges, net_names)
    vms = _export_topology_vms(
        topology, vm_nodes, edge_by_target, nodes, net_names, nic_to_net, iso_item_ids
    )

    result: dict = {"networks": networks}
    net_id_to_name = dict(net_names)
    ocp_clusters = _export_ocp_clusters(topology, net_id_to_name)
    if ocp_clusters:
        result["ocp"] = ocp_clusters
    if gateway:
        result["gateway"] = gateway
    result["vms"] = vms

    container_nodes, showroom_nodes = _partition_container_nodes(nodes)
    id_to_name = _node_id_to_name_map(nodes)
    _attach_export_optional_sections(
        result,
        topology,
        nodes,
        edges,
        net_nodes,
        net_id_to_name,
        container_nodes,
        showroom_nodes,
        id_to_name,
    )
    return result


def generate_topology_from_template(
    resolved: dict,
    bmc_password: str = "password",
    external_access: bool = False,  # pragma: allowlist secret
) -> dict:
    if (
        not resolved.get("vms")
        and not resolved.get("containers")
        and not resolved.get("ocp")
    ):
        showroom = resolved.get("showroom") or {}
        if not showroom.get("enabled"):
            raise ValueError("Template must have a 'vms' or 'containers' section")

    topo = _generate_topology_from_vms(
        copy.deepcopy(resolved), bmc_password, external_access
    )
    from app.services.auto_layout import auto_layout

    # auto_layout is cluster-aware: it re-lays cluster members inside their
    # boundary and sizes the box (members render relative to the parent boundary
    # in React Flow), so no separate reflow pass is needed here.
    topo["nodes"], topo["edges"] = auto_layout(topo["nodes"], topo["edges"])
    return topo
