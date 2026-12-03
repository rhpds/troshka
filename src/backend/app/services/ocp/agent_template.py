"""
OCP Agent-Based Installer template customization.

No bootstrap VM needed — the CP nodes boot from an agent ISO and
self-assemble into a cluster. No nested virtualization, no libvirt on bastion.

Flow:
1. Bastion creates agent ISO: openshift-install agent create image
2. Bastion serves ISO via HTTP
3. CP nodes boot from ISO via Redfish virtual media (sushy-emulator)
4. Nodes discover each other, form cluster
5. openshift-install agent wait-for install-complete
"""

import ipaddress
import logging
import re
import shlex
import uuid
from dataclasses import dataclass

from app.services.network_mtu import OVN_GENEVE_OVERHEAD

logger = logging.getLogger(__name__)

_MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")
_YAML_BLOCK_SCALAR = "  - |\n"
_MKDIR_OCP_INSTALL = "    mkdir -p /home/cloud-user/ocp-install/openshift\n"
_OCP_INSTALL_DIR = "/home/cloud-user/ocp-install"
_API_VIP_OFFSET = 2
_INGRESS_VIP_OFFSET = 3
_DEFAULT_BASE_DOMAIN = "ocp.local"
# Default Virtual BMC address on the lab BMC network.
_DEFAULT_BASTION_BMC_IP = "192.168.100.50"  # NOSONAR — lab BMC default
_CLOUD_INIT_INDENT_NL = "    \n"
_CLOUD_INIT_BANNER = "    echo '================================================'\n"


@dataclass
class BastionOCPConfig:
    """OCP cluster configuration for bastion cloud-init setup."""

    cluster_name: str
    base_domain: str
    ocp_version: str
    template_id: str
    auto_install_ocp: bool
    api_vip: str
    ingress_vip: str
    bastion_bmc_ip: str
    pull_through_registry: dict | None = None
    distribution: str = "ocp"


def _find_bastion_ip(topology):
    """Find the bastion's cluster network IP."""
    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        data = node.get("data", {})
        if data.get("name") == "bastion" or "bastions" in data.get("tags", {}).get(
            "AnsibleGroup", ""
        ):
            nics = data.get("nics", [])
            if nics and nics[0].get("ip"):
                return nics[0]["ip"]
    return None


def _find_cluster_cidr(topology):
    """Find the cluster network CIDR from topology."""
    default = "10.0.0.0/24"
    for node in topology.get("nodes", []):
        if node.get("type") != "networkNode":
            continue
        data = node.get("data", {})
        if data.get("subtype") == "network" and data.get("networkType") != "bmc":
            cidr = data.get("cidr", default)
            try:
                ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                return default
            return cidr
    return default


def _edge_peer_id(edge: dict, node_id: str) -> str | None:
    if edge.get("source") == node_id:
        return edge.get("target")
    if edge.get("target") == node_id:
        return edge.get("source")
    return None


def _rhcos_disk_device_for_edge(edge: dict, vm_node: dict) -> str | None:
    if vm_node.get("type") != "vmNode":
        return None
    if vm_node.get("data", {}).get("os") != "rhcos":
        return None
    handle = edge.get("targetHandle") or edge.get("sourceHandle", "")
    dcs = vm_node.get("data", {}).get("diskControllers", [])
    disk_index = next((i for i, dc in enumerate(dcs) if dc["id"] in handle), -1)
    if disk_index < 0:
        return None
    return f"/dev/vd{chr(ord('a') + disk_index)}"


def _find_ocp_mount_device(node_id, edges, nodes_by_id):
    """Find the block device path for a storage node connected to an RHCOS VM."""
    for edge in edges:
        vm_id = _edge_peer_id(edge, node_id)
        if not vm_id:
            continue
        vm_node = nodes_by_id.get(vm_id)
        if not vm_node:
            continue
        device = _rhcos_disk_device_for_edge(edge, vm_node)
        if device:
            return device
        break
    return None


def _ocp_mount_device_for_vm(storage_id, vm_node, topology):
    """Resolve the actual disk order and reject destructive root/boot mounts."""
    from app.services.deploy_topology import _find_vm_disks, _order_vm_disks_by_boot

    data = vm_node.get("data", {})
    if data.get("os") != "rhcos":
        return None
    boot_devices = data.get("bootDevices") or []
    disks = _order_vm_disks_by_boot(
        _find_vm_disks(vm_node["id"], topology), boot_devices
    )
    disks = [disk for disk in disks if disk.get("format") != "iso"]
    if not any(disk["node_id"] == storage_id for disk in disks):
        return None
    if disks[0]["node_id"] == storage_id or storage_id in boot_devices:
        raise ValueError(
            f"VM '{data.get('name', vm_node['id'])}': ocp_mount cannot target a boot disk"
        )
    bus_indexes = {}
    for disk in disks:
        prefix = _DISK_BUS_DEV_PREFIX.get(disk.get("bus", "virtio"), "vd")
        index = bus_indexes.get(prefix, 0)
        if disk["node_id"] == storage_id:
            return f"/dev/{prefix}{chr(ord('a') + index)}"
        bus_indexes[prefix] = index + 1
    return None


def _safe_ocp_mount_device(storage_id, topology):
    device = None
    for vm in topology.get("nodes", []):
        if vm.get("type") == "vmNode":
            resolved = _ocp_mount_device_for_vm(storage_id, vm, topology)
            device = resolved or device
    return device


def _collect_ocp_mounts(topology):
    """Find storage nodes with ocpMount and return list of (disk_index, mount_path).

    disk_index is the 0-based position of the disk on its parent VM (vda=0, vdb=1, etc.).
    """
    mounts = []
    for node in topology.get("nodes", []):
        if node.get("type") != "storageNode":
            continue
        mount_path = node.get("data", {}).get("ocpMount")
        if not mount_path:
            continue
        dev = _safe_ocp_mount_device(node["id"], topology)
        if dev:
            mounts.append({"device": dev, "mount": mount_path})
    return mounts


def _machine_config_role(node):
    return "worker" if _node_role(node) == "worker" else "master"


def _record_role_mount(mounts, role, mount_path, device):
    key = (role, mount_path)
    if key in mounts and mounts[key] != device:
        raise ValueError(f"Conflicting devices for {role} mount {mount_path}")
    mounts[key] = device


def _validate_role_mount_roots(mounts, members, topology):
    for vm in members:
        root = _boot_disk_device_name(vm, topology)
        role = _machine_config_role(vm)
        for (mount_role, mount_path), device in mounts.items():
            if mount_role == role and device == root:
                raise ValueError(
                    f"{role} mount {mount_path} cannot target boot disk {root} "
                    f"on VM '{vm.get('data', {}).get('name', vm['id'])}'"
                )


def _collect_role_ocp_mounts(topology):
    from app.services.deploy_topology import _find_vm_disks

    storage = {
        node["id"]: node.get("data", {})
        for node in topology.get("nodes", [])
        if node.get("type") == "storageNode"
    }
    if not any(data.get("ocpMount") for data in storage.values()):
        return []
    members = [
        node
        for node in topology.get("nodes", [])
        if node.get("type") == "vmNode" and node.get("data", {}).get("os") == "rhcos"
    ]
    mounts = {}
    for vm in members:
        role = _machine_config_role(vm)
        for disk in _find_vm_disks(vm["id"], topology):
            storage_id = disk["node_id"]
            mount_path = storage.get(storage_id, {}).get("ocpMount")
            if mount_path:
                device = _ocp_mount_device_for_vm(storage_id, vm, topology)
                if device:
                    _record_role_mount(mounts, role, mount_path, device)
    _validate_role_mount_roots(mounts, members, topology)
    return [
        {"role": role, "mount": mount, "device": device}
        for (role, mount), device in mounts.items()
    ]


def _mount_topology_for_cluster(topology, cluster, single_cluster=False):
    scoped = dict(topology)
    scoped["nodes"] = [
        node
        for node in topology.get("nodes", [])
        if node.get("type") != "vmNode"
        or node.get("data", {}).get("clusterId") == cluster.get("id")
        or (single_cluster and not node.get("data", {}).get("clusterId"))
    ]
    return scoped


def _validate_topology_ocp_mounts(topology):
    clusters = topology.get("clusters") or []
    if not clusters:
        _collect_role_ocp_mounts(topology)
    for cluster in clusters:
        _collect_role_ocp_mounts(
            _mount_topology_for_cluster(topology, cluster, len(clusters) == 1)
        )


def _generate_ocp_mount_script(topology, install_dir=_OCP_INSTALL_DIR, indent="    "):
    """Generate shell script lines to create MachineConfig extra manifests for ocp_mount disks.

    Follows the Red Hat Solution 4952011 pattern:
    - systemd-mkfs service to format the disk
    - systemd mount unit with prjquota
    - restorecon service for SELinux contexts
    """
    import base64 as _b64

    import yaml as _yaml  # type: ignore[import-untyped]

    mounts = _collect_role_ocp_mounts(topology)
    if not mounts:
        return ""

    manifest_dir = shlex.quote(f"{install_dir}/openshift")
    lines = f"{indent}# Create extra manifests for disk mounts\n"
    lines += f"{indent}mkdir -p {manifest_dir}\n"
    for m in mounts:
        dev = m["device"]
        mount_path = m["mount"]
        role = m["role"]
        mount_unit = mount_path.strip("/").replace("/", "-")
        dev_unit = dev.replace("/dev/", "dev-").replace("/", "-")
        mc = {
            "apiVersion": "machineconfiguration.openshift.io/v1",
            "kind": "MachineConfig",
            "metadata": {
                "labels": {"machineconfiguration.openshift.io/role": role},
                "name": f"98-{role}-{mount_unit}",
            },
            "spec": {
                "config": {
                    "ignition": {"version": "3.2.0"},
                    "systemd": {
                        "units": [
                            {
                                "name": f"systemd-mkfs@{dev_unit}.service",
                                "enabled": True,
                                "contents": (
                                    f"[Unit]\n"
                                    f"Description=Make File System on {dev}\n"
                                    f"DefaultDependencies=no\n"
                                    f"BindsTo={dev_unit}.device\n"
                                    f"After={dev_unit}.device var.mount\n"
                                    f"Before=systemd-fsck@{dev_unit}.service\n"
                                    f"\n"
                                    f"[Service]\n"
                                    f"Type=oneshot\n"
                                    f"RemainAfterExit=yes\n"
                                    f'ExecStart=-/bin/bash -c "/bin/rm -rf {mount_path}/*"\n'
                                    f"ExecStart=/usr/lib/systemd/systemd-makefs xfs {dev}\n"
                                    f"TimeoutSec=0\n"
                                    f"\n"
                                    f"[Install]\n"
                                    f"WantedBy={mount_unit}.mount\n"
                                ),
                            },
                            {
                                "name": f"{mount_unit}.mount",
                                "enabled": True,
                                "contents": (
                                    f"[Unit]\n"
                                    f"Description=Mount {dev} to {mount_path}\n"
                                    f"Before=local-fs.target\n"
                                    f"Requires=systemd-mkfs@{dev_unit}.service\n"
                                    f"After=systemd-mkfs@{dev_unit}.service\n"
                                    f"\n"
                                    f"[Mount]\n"
                                    f"What={dev}\n"
                                    f"Where={mount_path}\n"
                                    f"Type=xfs\n"
                                    f"Options=defaults,prjquota\n"
                                    f"\n"
                                    f"[Install]\n"
                                    f"WantedBy=local-fs.target\n"
                                ),
                            },
                            {
                                "name": f"restorecon-{mount_unit}.service",
                                "enabled": True,
                                "contents": (
                                    f"[Unit]\n"
                                    f"Description=Restore recursive SELinux security contexts\n"
                                    f"DefaultDependencies=no\n"
                                    f"After={mount_unit}.mount\n"
                                    f"Before=crio.service\n"
                                    f"\n"
                                    f"[Service]\n"
                                    f"Type=oneshot\n"
                                    f"RemainAfterExit=yes\n"
                                    f"ExecStart=/sbin/restorecon -R {mount_path}/\n"
                                    f"TimeoutSec=0\n"
                                    f"\n"
                                    f"[Install]\n"
                                    f"WantedBy=multi-user.target graphical.target\n"
                                ),
                            },
                        ]
                    },
                }
            },
        }
        mc_yaml = _yaml.dump(mc, default_flow_style=False)
        mc_b64 = _b64.b64encode(mc_yaml.encode()).decode()
        fname = f"98-{role}-{mount_unit}.yaml"
        lines += f"{indent}echo '{mc_b64}' | base64 -d > {manifest_dir}/{fname}\n"
        lines += f"{indent}echo 'Created MachineConfig for {mount_path} on {dev}'\n"
    return lines


def _generate_dns_manifests(topology, base_domain):
    """Generate extra manifests for disconnected registry DNS resolution.

    Two manifests:
    1. MachineConfig appending registry hostname to /etc/hosts (works before CoreDNS starts)
    2. DNS operator forwarder for the lab domain (works after CoreDNS takes over)
    """
    import base64 as _b64

    import yaml as _yaml

    cluster_cidr = _find_cluster_cidr(topology)
    net = ipaddress.ip_network(cluster_cidr, strict=False)
    gateway_ip = str(net.network_address + 1)

    dns_records = []
    for node in topology.get("nodes", []):
        if node.get("type") != "networkNode":
            continue
        for rec in node.get("data", {}).get("dnsRecords", []):
            if rec.get("ip") and rec.get("name") and not rec["name"].startswith("."):
                dns_records.append(rec)

    if not dns_records:
        return ""

    lines = "    # Create extra manifests for disconnected DNS resolution\n"
    lines += _MKDIR_OCP_INSTALL

    hosts_lines = "\\n".join(f"{rec['ip']} {rec['name']}" for rec in dns_records)
    mc = {
        "apiVersion": "machineconfiguration.openshift.io/v1",
        "kind": "MachineConfig",
        "metadata": {
            "labels": {"machineconfiguration.openshift.io/role": "master"},
            "name": "99-lab-etc-hosts",
        },
        "spec": {
            "config": {
                "ignition": {"version": "3.2.0"},
                "systemd": {
                    "units": [
                        {
                            "name": "lab-etc-hosts.service",
                            "enabled": True,
                            "contents": (
                                "[Unit]\n"
                                "Description=Add lab DNS entries to /etc/hosts\n"
                                "Before=crio.service kubelet.service\n"
                                "After=network-online.target\n"
                                "[Service]\n"
                                "Type=oneshot\n"
                                "RemainAfterExit=yes\n"
                                f"ExecStart=/bin/bash -c 'grep -q lab-etc-hosts /etc/hosts || echo -e \"{hosts_lines}  # lab-etc-hosts\" >> /etc/hosts'\n"
                                "[Install]\n"
                                "WantedBy=multi-user.target\n"
                            ),
                        }
                    ]
                },
            }
        },
    }
    mc_yaml = _yaml.dump(mc, default_flow_style=False)
    mc_b64 = _b64.b64encode(mc_yaml.encode()).decode()
    lines += f"    echo '{mc_b64}' | base64 -d > /home/cloud-user/ocp-install/openshift/99-lab-etc-hosts.yaml\n"

    dns_fwd = {
        "apiVersion": "operator.openshift.io/v1",
        "kind": "DNS",
        "metadata": {"name": "default"},
        "spec": {
            "servers": [
                {
                    "name": "lab-forward",
                    "zones": [base_domain],
                    "forwardPlugin": {"upstreams": [gateway_ip]},
                }
            ]
        },
    }
    dns_b64 = _b64.b64encode(
        _yaml.dump(dns_fwd, default_flow_style=False).encode()
    ).decode()
    lines += f"    echo '{dns_b64}' | base64 -d > /home/cloud-user/ocp-install/openshift/99-dns-forwarder.yaml\n"
    lines += f"    echo 'Created DNS manifests for {base_domain} (hosts + forwarder)'\n"
    return lines


def _cluster_install_workers(cluster, topology):
    """Worker replica count for openshift-install (may differ from canvas ``workers``).

    OpenShift agent install only supports 1 CP + 0 workers (true SNO) or 3+ CP
    with workers.  ``type: sno`` with canvas ``workers`` > 0 installs as SNO
    (``installWorkers`` 0) unless ``installWorkers`` is set explicitly.
    """
    explicit = cluster.get("installWorkers")
    if explicit is not None:
        return int(explicit)
    cp, workers = _cluster_replicas(cluster, topology)
    if cluster.get("type") == "sno" and cp == 1 and workers > 0:
        return 0
    return workers


def _cluster_install_replicas(cluster, topology):
    """Resolve (control_plane, worker) counts for install-config/agent-config."""
    cp, _ = _cluster_replicas(cluster, topology)
    return cp, _cluster_install_workers(cluster, topology)


def member_defers_ocp_install(cluster, node, topology) -> bool:
    """True when a worker VM waits for post-install join (SNO + canvas workers)."""
    if _node_role(node) != "worker":
        return False
    _, install_workers = _cluster_install_replicas(cluster, topology)
    canvas_workers = _cluster_replicas(cluster, topology)[1]
    return install_workers == 0 and canvas_workers > 0


def _deferred_worker_device_name(nic_idx: int) -> str:
    """Kernel device name for a deferred worker NIC (virtio on q35 enumerates
    enp1s0, enp2s0, ... in NIC order). ``oc adm node-image create`` needs the real
    device name in networkConfig (unlike the agent installer, which accepts a
    logical name + identifier: mac-address)."""
    return f"enp{nic_idx + 1}s0"


def _deferred_worker_nic_on_network(
    _node: dict,
    net_node: dict,
    _cluster: dict,
    _topology: dict,
    nic_idx: int,
    nic: dict,
) -> dict | None:
    cidr = (net_node.get("data") or {}).get("cidr", "")
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    mac = str(nic.get("mac") or "").strip()
    ip = str(nic.get("ip") or "").strip()
    if not _MAC_RE.match(mac) or not ip:
        return None
    return {
        "mac": mac,
        "ip": ip,
        "prefix_len": net.prefixlen,
        "iface_name": _deferred_worker_device_name(nic_idx),
    }


def _deferred_worker_aux_nics(
    node: dict, cluster: dict, topology: dict, egress_network_id: str
) -> list[dict]:
    """Auxiliary L2 NICs (migration, etc.) — addressed at join, no default route."""
    from app.services.deploy_topology import (
        _is_post_install_auxiliary_network,
        _topology_nodes_by_id,
        vm_nic_for_network,
    )

    nodes_by_id = _topology_nodes_by_id(topology)
    aux: list[dict] = []
    for net_id in cluster.get("networkIds") or []:
        if net_id == egress_network_id:
            continue
        net_node = nodes_by_id.get(net_id)
        if not net_node or not _is_post_install_auxiliary_network(net_node):
            continue
        nic_match = vm_nic_for_network(node, net_id, cluster, topology)
        if not nic_match:
            continue
        nic_idx, nic = nic_match
        entry = _deferred_worker_nic_on_network(
            node, net_node, cluster, topology, nic_idx, nic
        )
        if entry:
            aux.append(entry)
    return aux


def _deferred_worker_egress_net_node(cluster: dict, topology: dict, members: list):
    from app.services.deploy_topology import cluster_egress_network_node

    net_node = cluster_egress_network_node(cluster, topology)
    if net_node:
        return net_node
    net_nodes = _cluster_machine_network_nodes(cluster, members, topology)
    return net_nodes[0] if net_nodes else None


def deferred_worker_cluster_nic(
    node: dict, cluster: dict, topology: dict, dns_ip_override: str | None = None
) -> dict | None:
    """Join-time NIC settings for a deferred worker (cluster egress + auxiliary L2).

    Workers keep every canvas NIC (cluster + migration for CCLM). NMState sets the
    default route and DNS on the gateway-connected cluster network only; auxiliary
    segments get static addresses without a default route.
    """
    from app.services.deploy_topology import (
        cluster_egress_network_id,
        vm_nic_for_network,
    )

    if not member_defers_ocp_install(cluster, node, topology):
        return None
    # Cleared after a successful join — do not treat as a join target again.
    if (node.get("data") or {}).get("deferOcpInstall") is False:
        return None
    members = _cluster_members_for(topology, cluster)
    net_node = _deferred_worker_egress_net_node(cluster, topology, members)
    if not net_node:
        return None
    network_id = net_node.get("id", (net_node.get("data") or {}).get("id", ""))
    nic_match = vm_nic_for_network(node, network_id, cluster, topology)
    if not nic_match:
        return None
    nic_idx, nic = nic_match
    cidr = net_node["data"]["cidr"]
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    mac = str(nic.get("mac") or "").strip()
    ip = str(nic.get("ip") or "").strip()
    if not _MAC_RE.match(mac) or not ip:
        return None
    gateway = net_node["data"].get("gateway") or str(net.network_address + 1)
    dns_ip = _resolve_agent_dns_ip(topology, members, gateway, dns_ip_override)
    egress_id = cluster_egress_network_id(cluster, topology) or network_id
    return {
        "mac": mac,
        "ip": ip,
        "prefix_len": net.prefixlen,
        "gateway": gateway,
        "dns_ip": dns_ip,
        "iface_name": _deferred_worker_device_name(nic_idx),
        "aux_nics": _deferred_worker_aux_nics(node, cluster, topology, egress_id),
    }


def install_member_nodes(cluster, members, topology):
    """VM nodes that participate in the agent-based install for ``cluster``.

    SNO clusters with canvas ``workers`` > 0 install as true SNO (CP only); worker
    VMs are provisioned on the canvas but excluded until post-install join.
    """
    _, install_workers = _cluster_install_replicas(cluster, topology)
    if install_workers > 0:
        return members
    return [n for n in members if _node_role(n) == "control-plane"]


# Back-compat alias for in-repo callers during transition.
_install_member_nodes = install_member_nodes


def _cluster_is_sno(cluster, members, topology=None):
    """True when install uses 1 control-plane and 0 workers (``platform: none``)."""
    topo = topology if topology is not None else {"nodes": members}
    cp, workers = _cluster_install_replicas(cluster, topo)
    return cp == 1 and workers == 0


def _cluster_control_plane_ip(members):
    """Return the first control-plane member's primary NIC IP (or None)."""
    for node in members:
        if node.get("type") != "vmNode" or _node_role(node) != "control-plane":
            continue
        nics = node.get("data", {}).get("nics", [])
        ip = nics[0].get("ip") if nics else None
        if ip:
            return ip
    return None


def _cluster_network_mtu(nic_mtu):
    if not isinstance(nic_mtu, int) or nic_mtu <= 0:
        return None
    return nic_mtu - OVN_GENEVE_OVERHEAD


def _machine_network_mtu_for_members(members, topology):
    """Return resolved MTU from the members' machine network node."""
    member_ips = [
        nic.get("ip")
        for m in members
        if m.get("type") == "vmNode"
        for nic in m.get("data", {}).get("nics", [])
        if nic.get("ip")
    ]
    for node in topology.get("nodes", []):
        if node.get("type") != "networkNode":
            continue
        data = node.get("data", {})
        if data.get("subtype") != "network" or data.get("networkType") == "bmc":
            continue
        cidr = data.get("cidr")
        if not cidr:
            continue
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if any(ipaddress.ip_address(ip) in net for ip in member_ips):
            return data.get("mtu")
    return None


def _cidr_for_members(members, topology):
    """Cluster network CIDR scoped to the members' network, else topology default.

    Prefers a cluster networkNode whose CIDR contains one of the members' NIC
    IPs (so multi-cluster topologies resolve the right subnet); falls back to
    :func:`_find_cluster_cidr` when no member IP maps to a defined network.
    """
    member_ips = [
        nic.get("ip")
        for m in members
        if m.get("type") == "vmNode"
        for nic in m.get("data", {}).get("nics", [])
        if nic.get("ip")
    ]
    for node in topology.get("nodes", []):
        if node.get("type") != "networkNode":
            continue
        data = node.get("data", {})
        if data.get("subtype") != "network" or data.get("networkType") == "bmc":
            continue
        cidr = data.get("cidr")
        if not cidr:
            continue
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if any(ipaddress.ip_address(ip) in net for ip in member_ips):
            return cidr
    return _find_cluster_cidr(topology)


def pick_unused_ips(cidr: str, used: set[str], count: int) -> list[str]:
    """Pick the first `count` unused IPs from the top-down scan of the CIDR's host range.

    Scans in reverse order (highest IP first), skips IPs in the `used` set, and
    returns the first `count` free IPs. Raises ValueError if fewer than `count`
    free IPs are available.

    Args:
        cidr: Network CIDR to scan (e.g., "10.0.0.0/24").
        used: Set of IP addresses (as strings) to skip.
        count: Number of unused IPs to return.

    Returns:
        List of `count` unused IP addresses as strings, ordered top-down.

    Raises:
        ValueError: If fewer than `count` free IPs are found.
    """
    net = ipaddress.ip_network(cidr, strict=False)
    picked: list[str] = []
    for host in reversed(list(net.hosts())):
        ip = str(host)
        if ip in used:
            continue
        picked.append(ip)
        if len(picked) == count:
            return picked
    raise ValueError(f"no {count} free IPs in {cidr} (used={len(used)})")


def _compute_dhcp_bounds(
    cidr: str, dhcp_range_start: str, dhcp_range_end: str
) -> tuple[str, str]:
    """Compute DHCP bounds if not explicitly set.

    Mirrors the logic in deploy_topology._compute_dhcp_bounds: when the CIDR has
    more than 10 hosts, default range starts at hosts[9] and ends at hosts[-1].

    Args:
        cidr: Network CIDR.
        dhcp_range_start: Explicit start IP or empty string.
        dhcp_range_end: Explicit end IP or empty string.

    Returns:
        Tuple of (start_ip, end_ip) as strings.
    """
    if not cidr:
        return dhcp_range_start, dhcp_range_end
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        hosts = list(net.hosts())
        if len(hosts) > 10:
            if not dhcp_range_start:
                dhcp_range_start = str(hosts[min(9, len(hosts) - 2)])
            if not dhcp_range_end:
                dhcp_range_end = str(hosts[-1])
    except ValueError:
        pass
    return dhcp_range_start, dhcp_range_end


def _resolve_cluster_network_node(topology: dict, cluster: dict, members: list):
    """Prefer the cluster's explicit networkIds[0], else find via members."""
    network_ids = cluster.get("networkIds")
    if network_ids:
        network_id = network_ids[0]
        for node in topology.get("nodes", []):
            if node.get("id") == network_id and node.get("type") == "networkNode":
                return node
    return _cluster_network_node(topology, members)


def _add_dhcp_range_ips(used: set[str], data: dict, cidr: str) -> None:
    if not data.get("dhcp"):
        return
    range_start = data.get("dhcpRangeStart", "")
    range_end = data.get("dhcpRangeEnd", "")
    range_start, range_end = _compute_dhcp_bounds(cidr, range_start, range_end)
    if not (range_start and range_end):
        return
    try:
        start_ip = ipaddress.ip_address(range_start)
        end_ip = ipaddress.ip_address(range_end)
        for ip_int in range(int(start_ip), int(end_ip) + 1):
            used.add(str(ipaddress.ip_address(ip_int)))
    except ValueError:
        pass


def _add_vm_nic_ips_on_net(used: set[str], topology: dict, net) -> None:
    for node in topology.get("nodes", []):
        if node.get("type") != "vmNode":
            continue
        for nic in node.get("data", {}).get("nics", []):
            ip = nic.get("ip")
            if not ip:
                continue
            try:
                if ipaddress.ip_address(ip) in net:
                    used.add(ip)
            except ValueError:
                pass


def _add_other_cluster_vips(used: set[str], topology: dict, cluster: dict, net) -> None:
    for other in topology.get("clusters", []):
        if other.get("id") == cluster.get("id"):
            continue
        for vip_key in ("apiVip", "ingressVip"):
            vip = other.get(vip_key)
            if not vip:
                continue
            try:
                if ipaddress.ip_address(vip) in net:
                    used.add(vip)
            except ValueError:
                pass


def _network_used_ips(topology: dict, cluster: dict, members: list) -> set[str]:
    """Collect all used IPs on a cluster's machine network.

    Includes:
    - Network address and broadcast address
    - Gateway (from node data or network_address + 1)
    - DHCP range (if dhcp is enabled; mirrors deploy_topology logic)
    - Every VM NIC static IP on that network
    - API/ingress VIPs from other clusters on the same network

    Args:
        topology: Full topology dict with nodes and edges.
        cluster: Single cluster dict (must have networkIds or we infer via members).
        members: VM nodes belonging to this cluster.

    Returns:
        Set of IP addresses (as strings) that are in use.
    """
    network_node = _resolve_cluster_network_node(topology, cluster, members)
    if not network_node:
        return set()

    data = network_node.get("data", {})
    cidr = data.get("cidr", "")
    if not cidr:
        return set()

    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return set()

    used = {str(net.network_address), str(net.broadcast_address)}
    gateway = data.get("gateway") or str(net.network_address + 1)
    used.add(gateway)
    _add_dhcp_range_ips(used, data, cidr)
    _add_vm_nic_ips_on_net(used, topology, net)
    _add_other_cluster_vips(used, topology, cluster, net)
    return used


def _warn_vip_collision(cluster: dict, used: set[str]) -> None:
    """Log a warning if any explicit VIP collides with the used set.

    Args:
        cluster: Cluster dict with potential apiVip/ingressVip.
        used: Set of used IP addresses.
    """
    for vip_key in ("apiVip", "ingressVip"):
        vip = cluster.get(vip_key)
        if vip and vip in used:
            logger.warning(
                f"cluster {cluster.get('name', 'unknown')} "
                f"{vip_key}={vip} collides with existing network usage"
            )


def _derive_cluster_vips(cluster, members, topology):
    """Derive VIPs when not explicitly set: SNO -> node IP, else pick unused.

    For SNO (single-node), both VIPs are the control-plane node's IP.
    For multi-node, picks the top-down pair of unused IPs from the cluster's
    machine network, excluding gateway, DHCP range, member IPs, and other
    clusters' VIPs.
    """
    if _cluster_is_sno(cluster, members, topology):
        cp_ip = _cluster_control_plane_ip(members)
        if cp_ip:
            return cp_ip, cp_ip

    cidr = _cidr_for_members(members, topology)
    used = _network_used_ips(topology, cluster, members)
    try:
        api, ingress = pick_unused_ips(cidr, used, 2)
        return api, ingress
    except ValueError:
        # Fallback to old logic if not enough free IPs
        logger.warning(
            f"cluster {cluster.get('name', 'unknown')}: "
            f"could not find 2 free IPs in {cidr}; falling back to offsets"
        )
        net = ipaddress.ip_network(cidr, strict=False)
        return (
            str(net.network_address + _API_VIP_OFFSET),
            str(net.network_address + _INGRESS_VIP_OFFSET),
        )


def resolve_cluster_vips(cluster, members, topology):
    """Resolve (api_vip, ingress_vip) for a single OCP cluster.

    Priority: explicit ``cluster["apiVip"]``/``["ingressVip"]`` when both are
    truthy; otherwise SNO clusters use the control-plane member's IP for both
    VIPs, and multi-node clusters pick unused IPs from the machine network
    (avoiding gateway, DHCP range, member IPs, and other clusters' VIPs).
    Partial explicit values are kept and only the missing side is derived.
    Logs a warning if any explicit VIP collides with network usage.
    """
    # Check for explicit VIP collisions
    used = _network_used_ips(topology, cluster, members)
    _warn_vip_collision(cluster, used)

    api_vip = cluster.get("apiVip") or ""
    ingress_vip = cluster.get("ingressVip") or ""
    if api_vip and ingress_vip:
        return api_vip, ingress_vip
    d_api, d_ingress = _derive_cluster_vips(cluster, members, topology)
    return api_vip or d_api, ingress_vip or d_ingress


def _legacy_cluster_from_config(topology, template_id, config):
    """Build a single cluster-shaped dict for the legacy (no ``clusters``) path.

    Mirrors the pre-multicluster behavior: cluster name/domain come from the
    API/template ``config``, VIPs from the normalized ``ocp`` section, and
    replica counts from the whole topology (with the ``ocp-sno`` fallback of one
    control-plane when no controllers are tagged). Omits ``id`` so callers scope
    to the whole topology's VM nodes.
    """
    from app.services.template_loader import normalize_ocp_section

    resolved = config.get("resolved", {})
    ocp_clusters = normalize_ocp_section(resolved.get("ocp"))
    ocp_cfg = ocp_clusters[0] if ocp_clusters else {}
    cp_count = _count_ocp_nodes_by_group(topology, "controllers")
    if cp_count > 0:
        num_masters = cp_count
    elif template_id == "ocp-sno":
        num_masters = 1
    else:
        num_masters = 3
    num_workers = _count_ocp_nodes_by_group(topology, "workers")
    return {
        "name": config.get("cluster_name", "ocp"),
        "baseDomain": config.get("base_domain", _DEFAULT_BASE_DOMAIN),
        "apiVip": ocp_cfg.get("api_vip", ""),
        "ingressVip": ocp_cfg.get("ingress_vip", ""),
        "controlPlane": num_masters,
        "workers": num_workers,
        "type": "sno" if (num_masters == 1 and num_workers == 0) else None,
        "pullThroughRegistry": resolved.get("pull_through_registry"),
    }


def _cluster_members_for(topology, cluster):
    """Return a cluster's member VM nodes.

    Uses ``data.clusterId`` scoping when the cluster carries an ``id``
    (multi-cluster); otherwise falls back to every VM node in the topology
    (legacy single-cluster).
    """
    cluster_id = cluster.get("id")
    if cluster_id:
        return cluster_member_nodes(topology, cluster_id)
    return [n for n in topology.get("nodes", []) if n.get("type") == "vmNode"]


def _customize_one_cluster(topology, cluster, config, include_extras):
    """Resolve VIPs, build+store configs, and write DNS for a single cluster.

    Stores the generated ``install-config``/``agent-config`` on the cluster
    object (``_generatedInstallConfig``/``_generatedAgentConfig``) for Plan 4's
    ops pod, and writes ``api``/``api-int``/``*.apps`` records to the cluster's
    own network node. ``include_extras`` gates the resolved lab ``dns_records``
    so they are added once (not duplicated across every cluster's network).
    Updates the cluster object's apiVip/ingressVip (when derived, not explicit).
    Returns the resolved ``(api_vip, ingress_vip)``.
    """
    _collect_role_ocp_mounts(
        _mount_topology_for_cluster(
            topology, cluster, len(topology.get("clusters") or []) <= 1
        )
    )
    resolved = config.get("resolved", {})
    members = _cluster_members_for(topology, cluster)
    install_members = install_member_nodes(cluster, members, topology)
    api_vip, ingress_vip = resolve_cluster_vips(cluster, install_members, topology)

    # Store derived VIPs back on cluster so subsequent clusters can exclude them
    if not cluster.get("apiVip"):
        cluster["apiVip"] = api_vip
    if not cluster.get("ingressVip"):
        cluster["ingressVip"] = ingress_vip

    ptr = _cluster_pull_through_registry(cluster, resolved)
    cluster["_generatedInstallConfig"] = _build_install_config(
        cluster,
        install_members,
        topology,
        config.get("pull_secret_json", ""),
        config.get("ssh_pub_key", ""),
        pull_through_registry=ptr,
    )
    cluster["_generatedAgentConfig"] = _build_agent_config(
        cluster, install_members, topology
    )
    itms_yaml = build_pull_through_itms_yaml(ptr)
    if itms_yaml:
        cluster["_generatedPullThroughItms"] = itms_yaml
    else:
        cluster.pop("_generatedPullThroughItms", None)
    _setup_dns_records(
        topology,
        cluster.get("name", "ocp"),
        cluster.get("baseDomain", _DEFAULT_BASE_DOMAIN),
        api_vip,
        ingress_vip,
        resolved if include_extras else {},
        members=members,
    )
    return api_vip, ingress_vip


def _bake_single_cluster_bastion(topology, config, template_id, api_vip, ingress_vip):
    """Bake the bastion cloud-init for the single-cluster case (unchanged bake).

    Delegates to :func:`_setup_bastion_cloud_init` with the exact same inputs as
    the pre-multicluster path, so single-cluster deploys stay byte-for-byte
    identical.
    """
    resolved = config.get("resolved", {})
    _setup_bastion_cloud_init(
        topology,
        config.get("common_password", ""),
        config.get("ssh_pub_key", ""),
        config.get("ssh_key_ids", []),
        config.get("ssh_keys", []),
        config.get("bastion_iso"),
        config.get("pull_secret_json", ""),
        BastionOCPConfig(
            cluster_name=config.get("cluster_name", "ocp"),
            base_domain=config.get("base_domain", _DEFAULT_BASE_DOMAIN),
            ocp_version=config.get("ocp_version", "4.22"),
            template_id=template_id,
            auto_install_ocp=config.get("auto_install_ocp", True),
            api_vip=api_vip,
            ingress_vip=ingress_vip,
            bastion_bmc_ip=config.get("bastion_bmc_ip", _DEFAULT_BASTION_BMC_IP),
            pull_through_registry=resolved.get("pull_through_registry"),
            distribution=config.get("distribution")
            or (topology.get("clusters") or [{}])[0].get("ocpDistribution")
            or "ocp",
        ),
    )


def _apply_cluster_install_options(clusters: list, config: dict) -> None:
    install_on_deploy = config.get("auto_install_ocp", True)
    ocp_version = str(config.get("ocp_version") or "").strip()
    distribution = str(config.get("distribution") or "").strip()
    norm_dist = None
    if distribution:
        from app.services.ocp.client_mirror import normalize_distribution

        norm_dist = normalize_distribution(distribution)
    for cluster in clusters:
        cluster["installOnDeploy"] = install_on_deploy
        if ocp_version:
            cluster["ocpVersion"] = ocp_version
        if norm_dist:
            cluster["ocpDistribution"] = norm_dist


def _maybe_bake_bastion_install(
    topology: dict, config: dict, template_id: str, install_via: str, last_vips
) -> None:
    if install_via != "bastion":
        return
    api_vip, ingress_vip = last_vips
    _bake_single_cluster_bastion(topology, config, template_id, api_vip, ingress_vip)
    if not any(
        n.get("type") == "vmNode" and n.get("data", {}).get("name") == "bastion"
        for n in topology.get("nodes", [])
    ):
        raise ValueError(
            "install_via='bastion' requires a bastion VM in the topology "
            "(templates without one are injected at project create — "
            "re-create the project or add a bastion VM)."
        )


def customize_topology(topology: dict, template_id: str, config: dict) -> dict:
    """Apply OCP Agent-Based configuration to a base topology.

    Iterates ``topology["clusters"]`` (falling back to a one-element legacy
    cluster when absent), resolving per-cluster VIPs, install-config,
    agent-config, and DNS records, storing the generated
    ``_generatedInstallConfig``/``_generatedAgentConfig`` on EVERY cluster.

    The bastion cloud-init bake is decided by the project's install method
    (``install_via``), NOT the cluster count:

    * ``install_via == "bastion"`` bakes the bastion cloud-init (single-cluster
      only — a single bastion cannot install multiple clusters, so a
      multi-cluster ``bastion`` project raises ``ValueError``). The bake is
      byte-identical to the pre-Plan-4b single-cluster path.
    * ``install_via == "pod"`` NEVER bakes the bastion; the in-cluster ops pod
      consumes each cluster's ``_generated*`` configs (this closes the Plan 4
      "multi-cluster + flag-off = no installer" gap, and also leaves single
      pod-install clusters with usable ``_generated*`` instead of a bastion).
    """
    if not config.get("common_password"):
        raise ValueError(
            "No password provided. Set common_password in the API request "
            "or in the template YAML."
        )

    _validate_topology_ocp_mounts(topology)

    # Make every cluster member (backend- OR canvas-created) deploy-ready before
    # counts, BMC host entries, and rendezvous selection read their fields.
    from app.services.template_loader import (
        normalize_cluster_member_fields,
        ocp_install_via,
        resolve_install_via,
    )

    normalize_cluster_member_fields(topology)

    clusters = topology.get("clusters") or [
        _legacy_cluster_from_config(topology, template_id, config)
    ]
    _apply_cluster_install_options(clusters, config)
    if not topology.get("clusters"):
        topology["clusters"] = clusters

    # Prefer the config value (Task 1), fall back to what's persisted on the
    # topology, then the config default (all handled by resolve_install_via).
    install_via = resolve_install_via(config, default=ocp_install_via(topology))
    if install_via == "bastion" and len(clusters) > 1:
        raise ValueError(
            "install_via='bastion' supports a single cluster only "
            f"(this project has {len(clusters)} clusters); a single bastion "
            "cannot install multiple clusters. Use install_via='pod'."
        )

    last_vips = ("", "")
    for i, cluster in enumerate(clusters):
        last_vips = _customize_one_cluster(
            topology, cluster, config, include_extras=(i == 0)
        )

    _attach_bastion_image(topology, config.get("bastion_image"))
    _attach_bastion_iso(topology, config.get("bastion_iso"))
    _maybe_bake_bastion_install(topology, config, template_id, install_via, last_vips)
    # else: install_via == "pod" — ops pod consumes per-cluster _generated*
    # configs (no bastion bake; DNS + port-forwards still apply to every
    # cluster above).

    return topology


def _build_ocp_dns_records(
    cluster_name,
    base_domain,
    api_vip,
    ingress_vip,
    topology,
    resolved,
):
    """Build the full list of OCP DNS records including extras from resolved config."""
    records = [
        {"name": f"api.{cluster_name}.{base_domain}", "ip": api_vip},
        {"name": f"api-int.{cluster_name}.{base_domain}", "ip": api_vip},
        {"name": f".apps.{cluster_name}.{base_domain}", "ip": ingress_vip},
    ]
    bastion_ip = _find_bastion_ip(topology)
    for extra in resolved.get("dns_records", []):
        target = extra.get("target", "")
        ip = extra.get("ip", "")
        if target == "bastion" and bastion_ip:
            ip = bastion_ip
        if ip:
            records.append({"name": extra["name"], "ip": ip})
    return records


def _member_nic_ips(members) -> list[str]:
    """Collect static NIC IPs from vmNode members."""
    return [
        nic.get("ip")
        for m in members
        if m.get("type") == "vmNode"
        for nic in m.get("data", {}).get("nics", [])
        if nic.get("ip")
    ]


def _is_eligible_lab_network_node(node) -> bool:
    """True for non-BMC lab networkNodes (candidate for cluster DNS/VIPs)."""
    if node.get("type") != "networkNode":
        return False
    data = node.get("data", {})
    if data.get("subtype") != "network":
        return False
    return data.get("networkType") != "bmc"


def _cidr_contains_any_ip(cidr: str, ips: list[str]) -> bool:
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False
    for ip in ips:
        try:
            if ipaddress.ip_address(ip) in net:
                return True
        except ValueError:
            continue
    return False


def _cluster_network_node(topology, members):
    """Return the lab network node a cluster's DNS records belong on.

    Prefers the cluster networkNode whose CIDR contains one of ``members``' NIC
    IPs (so multi-cluster topologies write each cluster's records to its own
    network); falls back to the first eligible network node — matching the
    pre-multicluster single-cluster behavior when ``members`` is empty.
    """
    member_ips = _member_nic_ips(members)
    first = None
    for node in topology.get("nodes", []):
        if not _is_eligible_lab_network_node(node):
            continue
        if first is None:
            first = node
        cidr = node.get("data", {}).get("cidr")
        if cidr and _cidr_contains_any_ip(cidr, member_ips):
            return node
    return first


def _network_node_by_id(topology, network_id):
    for node in topology.get("nodes", []):
        if node.get("id") == network_id and node.get("type") == "networkNode":
            return node
    return None


def _is_machine_network_node(node):
    if not node or node.get("type") != "networkNode":
        return False
    data = node.get("data", {})
    if data.get("subtype") != "network":
        return False
    if data.get("networkType") == "bmc":
        return False
    return bool(data.get("cidr"))


def _is_ocp_install_machine_network(node):
    """Machine networks included in install-config/agent-config.

    Migration/auxiliary L2 segments stay on the VM for post-install NNCP but
    must not appear in openshift-install machineNetwork (breaks SNO registration).
    """
    if not _is_machine_network_node(node):
        return False
    data = node.get("data") or {}
    if data.get("networkType") == "migration":
        return False
    # Legacy CCLM templates named the segment ``migration`` before networkType existed.
    return str(data.get("name") or "").lower() != "migration"


def _infer_machine_network_nodes_from_members(members, topology):
    """Machine network nodes referenced by member NIC IPs (topology order)."""
    member_ips = [
        nic.get("ip")
        for m in members
        if m.get("type") == "vmNode"
        for nic in m.get("data", {}).get("nics", [])
        if nic.get("ip")
    ]
    if not member_ips:
        return []
    picked = []
    for node in topology.get("nodes", []):
        if not _is_ocp_install_machine_network(node):
            continue
        cidr = node["data"]["cidr"]
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if any(ipaddress.ip_address(ip) in net for ip in member_ips):
            picked.append(node)
    return picked


def _cluster_machine_network_nodes(cluster, members, topology):
    """Ordered OCP install machine-network nodes (``networkIds`` order).

    Excludes migration/auxiliary networks — those NICs are configured after
    install (e.g. CCLM lm-network NNCPs), not in agent-config.
    """
    nodes = []
    for net_id in cluster.get("networkIds") or []:
        node = _network_node_by_id(topology, net_id)
        if _is_ocp_install_machine_network(node):
            nodes.append(node)
    if nodes:
        return nodes
    inferred = _infer_machine_network_nodes_from_members(members, topology)
    if inferred:
        return inferred
    primary = _cluster_network_node(topology, members)
    if primary and _is_ocp_install_machine_network(primary):
        return [primary]
    return []


def _machine_network_cidrs_for_cluster(cluster, members, topology):
    """CIDRs for install-config ``networking.machineNetwork``."""
    cidrs = [
        node["data"]["cidr"]
        for node in _cluster_machine_network_nodes(cluster, members, topology)
    ]
    if cidrs:
        return cidrs
    return [_cidr_for_members(members, topology)]


def _agent_nic_interface_name(index):
    return "cluster-nic" if index == 0 else f"net{index}-nic"


def _setup_dns_records(
    topology,
    cluster_name,
    base_domain,
    api_vip,
    ingress_vip,
    resolved=None,
    members=None,
):
    """Write a cluster's api/api-int/apps DNS records to its network node.

    ``members`` scopes which network node receives the records (see
    :func:`_cluster_network_node`); when ``None``/empty the first eligible
    network node is used (single-cluster back-compat). All clusters' records
    coexist because each writes to its own network node.
    """
    resolved = resolved or {}
    node = _cluster_network_node(topology, members or [])
    if not node:
        return
    node["data"]["dns"] = True
    node["data"]["dnsDomain"] = base_domain
    new_records = _build_ocp_dns_records(
        cluster_name,
        base_domain,
        api_vip,
        ingress_vip,
        topology,
        resolved,
    )
    node["data"]["dnsRecords"] = _merge_dns_records(
        node["data"].get("dnsRecords"), new_records
    )


def _merge_dns_records(existing, new_records):
    """Merge ``new_records`` into ``existing``, deduped by record ``name``.

    Records for different cluster names all survive when several clusters share
    one network node; same-name records are last-writer-wins. Order is stable:
    existing records keep their position, new names append in order.
    """
    merged = list(existing or [])
    by_name = {r.get("name"): i for i, r in enumerate(merged) if r.get("name")}
    for rec in new_records:
        name = rec.get("name")
        if name in by_name:
            merged[by_name[name]] = rec
        else:
            by_name[name] = len(merged)
            merged.append(rec)
    return merged


def _attach_bastion_image(topology, bastion_image):
    """Reuse from IPI template."""
    if not bastion_image:
        return
    for node in topology.get("nodes", []):
        if node.get("type") == "storageNode" and (
            node.get("data", {}).get("name") in ("bastion-disk", "bastion-disk0")
        ):
            node["data"]["source"] = "library"
            node["data"]["libraryItemId"] = bastion_image["id"]
            node["data"]["libraryItemName"] = bastion_image["name"]
            node["data"]["libraryItemSize"] = bastion_image["size_gb"]
            node["data"]["size"] = max(
                bastion_image["size_gb"], node["data"].get("size", 0)
            )
            break


def _bastion_has_iso(topology, bastion_vm_id: str) -> bool:
    """True when the bastion VM already has an ISO storage node attached.

    Templates like bastion-builder declare ``isos:`` in YAML; project create must
    not stack a second DVD from the user's default OCP ISO.
    """
    nodes_by_id = {n["id"]: n for n in topology.get("nodes", []) if n.get("id")}
    for edge in topology.get("edges", []) or []:
        if edge.get("target") != bastion_vm_id:
            continue
        src = nodes_by_id.get(edge.get("source") or "")
        if not src or src.get("type") != "storageNode":
            continue
        data = src.get("data") or {}
        if data.get("format") == "iso" or str(data.get("name", "")).endswith("-iso"):
            return True
    return False


def _attach_bastion_iso(topology, bastion_iso):
    """Attach the selected/default RHEL DVD ISO to the bastion when missing.

    No-op when the template already materialised an ISO on the bastion (e.g.
    bastion-builder's ``isos: [dvd]``) so project create does not deploy two DVDs.
    """
    if not bastion_iso:
        return
    bastion_vm = None
    for node in topology.get("nodes", []):
        if (
            node.get("type") == "vmNode"
            and node.get("data", {}).get("name") == "bastion"
        ):
            bastion_vm = node
            break
    if not bastion_vm:
        return
    if _bastion_has_iso(topology, bastion_vm["id"]):
        return

    iso_node_id = str(uuid.uuid4())
    bast_x = bastion_vm["position"]["x"]
    bast_y = bastion_vm["position"]["y"]
    dc2 = {"id": f"dp-{str(uuid.uuid4())}", "name": "cdrom0", "bus": "sata"}
    bastion_vm["data"]["diskControllers"].append(dc2)

    iso_node = {
        "id": iso_node_id,
        "type": "storageNode",
        "position": {"x": bast_x - 190, "y": bast_y + 170},
        "data": {
            "label": "rhel-dvd",
            "name": "rhel-dvd",
            "size": (
                bastion_iso["size_bytes"] // (1024**3)
                if bastion_iso.get("size_bytes")
                else 10
            ),
            "format": "iso",
            "icon": "\U0001f4bf",
            "source": "library",
            "libraryItemId": bastion_iso["id"],
            "libraryItemName": bastion_iso["name"],
        },
    }
    iso_edge = {
        "id": str(uuid.uuid4()),
        "source": iso_node_id,
        "target": bastion_vm["id"],
        "sourceHandle": "right",
        "targetHandle": f"dp-{dc2['id']}-left",
        "type": "smoothstep",
        "style": {
            "stroke": "rgba(251,191,36,0.6)",
            "strokeWidth": 2,
            "strokeDasharray": "4 4",
        },
        "animated": False,
        "className": "edge-storage-pulse",
    }
    topology["nodes"].append(iso_node)
    topology["edges"].append(iso_edge)


def _setup_bastion_no_auto_install(
    node, password, ssh_key_ids, ssh_keys, pull_through_registry
):
    """Configure bastion cloud-init when auto_install_ocp is false."""
    node["data"]["cloudInit"] = True
    cloud_user_pw = node["data"].get("ciCloudUserPassword") or password
    if cloud_user_pw:
        node["data"]["ciCloudUserPassword"] = cloud_user_pw
    if ssh_key_ids:
        node["data"]["ciSshKeyIds"] = ssh_key_ids
    if ssh_keys:
        node["data"]["ciSshKeys"] = ssh_keys

    if pull_through_registry and pull_through_registry.get("enabled"):
        if "ciUserData" not in node["data"]:
            node["data"]["ciUserData"] = "runcmd:\n"
        node["data"]["ciUserData"] += _generate_ptr_registries_conf(
            pull_through_registry
        )


def _generate_ptr_registries_conf(pull_through_registry, guard=""):
    """Generate pull-through registry config script for containers/registries.conf.d."""
    ptr_url = pull_through_registry["url"]
    result = (
        _YAML_BLOCK_SCALAR
        + guard
        + "    mkdir -p /etc/containers/registries.conf.d\n"
        + "    cat > /etc/containers/registries.conf.d/rhdp-cache.conf << 'EOF'\n"
    )
    for source, org in pull_through_registry.get("orgs", {}).items():
        result += (
            f"    [[registry]]\n"
            f'      prefix = "{source}"\n'
            f'      location = "{ptr_url}/{org}"\n'
            f"\n"
        )
    result += "    EOF\n"
    return result


def _collect_bmc_ips_and_password(topology, password):
    """Collect BMC IPs for hub cluster VMs and read BMC password from BMC network."""
    bmc_ips = []
    for tnode in topology.get("nodes", []):
        td = tnode.get("data", {})
        group = td.get("tags", {}).get("AnsibleGroup", "")
        if (
            tnode.get("type") == "vmNode"
            and td.get("bmcEnabled")
            and td.get("bmcIp")
            and group in ("controllers", "workers")
        ):
            ip = str(ipaddress.IPv4Address(td["bmcIp"]))
            bmc_ips.append(ip)

    bmc_pw = password
    for tnode in topology.get("nodes", []):
        td = tnode.get("data", {})
        if td.get("networkType") == "bmc" and td.get("bmcPassword"):
            bmc_pw = td["bmcPassword"]
            break
    return " ".join(bmc_ips), bmc_pw


def _write_ocp_config_files(node, guard, install_config, agent_config):
    """Write install-config.yaml and agent-config.yaml to bastion cloud-init."""
    if install_config:
        indented_ic = "\n".join("    " + line for line in install_config.split("\n"))
        node["data"]["ciUserData"] += (
            _YAML_BLOCK_SCALAR
            + guard
            + "    mkdir -p /home/cloud-user/ocp-install\n"
            + "    cat > /home/cloud-user/ocp-install/install-config.yaml << 'ICEOF'\n"
            f"{indented_ic}\n"
            "    ICEOF\n"
            "    chown -R cloud-user:cloud-user /home/cloud-user/ocp-install\n"
        )

    if agent_config:
        indented_ac = "\n".join("    " + line for line in agent_config.split("\n"))
        node["data"]["ciUserData"] += (
            _YAML_BLOCK_SCALAR
            + guard
            + "    cat > /home/cloud-user/ocp-install/agent-config.yaml << 'ACEOF'\n"
            f"{indented_ac}\n"
            "    ACEOF\n"
            "    chown -R cloud-user:cloud-user /home/cloud-user/ocp-install\n"
        )


def build_pull_through_itms_yaml(pull_through_registry) -> str | None:
    """ImageTagMirrorSet extra manifest for pull-through registry (tag-based pulls).

    OLM catalog index images (e.g. ``redhat-operator-index:v4.22``) are pulled by
    tag; ``imageDigestSources`` alone is not enough — clusters also need ITMS.
    """
    if not pull_through_registry or not pull_through_registry.get("enabled"):
        return None
    ptr_url = pull_through_registry["url"]
    itms_yaml = (
        "apiVersion: config.openshift.io/v1\n"
        "kind: ImageTagMirrorSet\n"
        "metadata:\n"
        "  name: pull-through-registry-tags\n"
        "spec:\n"
        "  imageTagMirrors:\n"
    )
    for source, org in pull_through_registry.get("orgs", {}).items():
        itms_yaml += (
            f"    - source: {source}\n"
            f"      mirrors:\n"
            f"        - {ptr_url}/{org}\n"
        )
    return itms_yaml


def _write_itms_manifest(node, guard, pull_through_registry):
    """Write ImageTagMirrorSet extra manifest for pull-through registry."""
    itms_yaml = build_pull_through_itms_yaml(pull_through_registry)
    if not itms_yaml:
        return
    indented_itms = "\n".join("    " + line for line in itms_yaml.split("\n"))
    node["data"]["ciUserData"] += (
        _YAML_BLOCK_SCALAR
        + guard
        + _MKDIR_OCP_INSTALL
        + "    cat > /home/cloud-user/ocp-install/openshift/itms-pull-through.yaml << 'ITMSEOF'\n"
        f"{indented_itms}\n"
        "    ITMSEOF\n"
        "    chown -R cloud-user:cloud-user /home/cloud-user/ocp-install/openshift\n"
    )


def _setup_bastion_auto_install(
    node,
    topology,
    password,
    ssh_pub_key,
    ssh_key_ids,
    ssh_keys,
    bastion_iso,
    pull_secret_json,
    ocp_config: BastionOCPConfig,
):
    node["data"]["cloudInit"] = True
    node["data"]["ciPackages"] = [
        "git",
        "ansible-core",
        "python3-pip",
        "bind-utils",
        "nmstate",
        "@Server with GUI",
        "firefox",
        "ptyxis",
        "gnome-shell-extension-dash-to-dock",
        "google-noto-sans-fonts",
        "google-noto-sans-mono-fonts",
        "dejavu-sans-fonts",
        "desktop-backgrounds-gnome",
    ]
    cloud_user_pw = node["data"].get("ciCloudUserPassword") or password
    if cloud_user_pw:
        node["data"]["ciCloudUserPassword"] = cloud_user_pw
    if ssh_key_ids:
        node["data"]["ciSshKeyIds"] = ssh_key_ids
    if ssh_keys:
        node["data"]["ciSshKeys"] = ssh_keys

    if bastion_iso:
        node["data"]["ciUserData"] = (
            "mounts:\n"
            '  - [/dev/sr0, /mnt/rhel-dvd, iso9660, "ro,nofail", "0", "0"]\n'
            "yum_repos:\n"
            "  rhel-dvd-baseos:\n"
            "    name: RHEL DVD BaseOS\n"
            "    baseurl: file:///mnt/rhel-dvd/BaseOS\n"
            "    enabled: true\n"
            "    gpgcheck: false\n"
            "  rhel-dvd-appstream:\n"
            "    name: RHEL DVD AppStream\n"
            "    baseurl: file:///mnt/rhel-dvd/AppStream\n"
            "    enabled: true\n"
            "    gpgcheck: false\n"
            "runcmd:\n"
            "  - nmcli con up cluster-nic 2>/dev/null || true\n"
        )

    if "ciUserData" not in node["data"]:
        node["data"]["ciUserData"] = "runcmd:\n"

    _guard = "    [ -f /home/cloud-user/ocp-install/auth/kubeconfig ] && exit 0\n"

    if pull_secret_json:
        node["data"]["ciUserData"] += (
            _YAML_BLOCK_SCALAR
            + _guard
            + "    cat > /home/cloud-user/pull-secret.json << 'PULLSECRETEOF'\n"
            f"    {pull_secret_json}\n"
            "    PULLSECRETEOF\n"
            "    chown cloud-user:cloud-user /home/cloud-user/pull-secret.json\n"
            "    chmod 600 /home/cloud-user/pull-secret.json\n"
        )

    if ocp_config.pull_through_registry and ocp_config.pull_through_registry.get(
        "enabled"
    ):
        node["data"]["ciUserData"] += _generate_ptr_registries_conf(
            ocp_config.pull_through_registry,
            _guard,
        )

    install_config = _build_install_config_legacy(
        topology,
        ocp_config.template_id,
        ocp_config.cluster_name,
        ocp_config.base_domain,
        ocp_config.api_vip,
        ocp_config.ingress_vip,
        password,
        pull_secret_json,
        ssh_pub_key,
        pull_through_registry=ocp_config.pull_through_registry,
    )
    agent_config = _build_agent_config_legacy(
        topology,
        ocp_config.cluster_name,
        ocp_config.base_domain,
        ocp_config.api_vip,
        ocp_config.ingress_vip,
    )

    bmc_ips_str, bmc_pw = _collect_bmc_ips_and_password(topology, password)

    node["data"]["ciUserData"] += _build_install_script(
        ocp_config.ocp_version,
        ocp_config.auto_install_ocp,
        bmc_pw,
        bmc_ips_str,
        ocp_config.cluster_name,
        ocp_config.base_domain,
        topology=topology,
        distribution=ocp_config.distribution,
    )

    _write_ocp_config_files(node, _guard, install_config, agent_config)
    _write_itms_manifest(node, _guard, ocp_config.pull_through_registry)

    node["data"][
        "ciUserData"
    ] += "  - sudo -u cloud-user nohup /home/cloud-user/install-ocp.sh > /home/cloud-user/install.log 2>&1 &\n"

    node["data"]["ciUserData"] += (
        _YAML_BLOCK_SCALAR
        + _guard
        + "    cat > /root/setup-desktop.sh << 'DESKTOPEOF'\n"
        + "    #!/bin/bash\n"
        "    set -x\n"
        "    dnf remove -y gnome-initial-setup gnome-software gnome-tour subscription-manager-cockpit 2>/dev/null\n"
        "    sed -i 's|^ExecStart=.*gsd-subman|#ExecStart=/usr/libexec/gsd-subman|' /lib/systemd/user/org.gnome.SettingsDaemon.Subscription.service 2>/dev/null\n"
        "    systemctl disable --now rhsmcertd 2>/dev/null\n"
        "    systemctl mask rhsmcertd 2>/dev/null\n"
        "    mkdir -p /etc/skel/.config\n"
        "    echo yes > /etc/skel/.config/gnome-initial-setup-done\n"
        "    for u in root cloud-user; do\n"
        "      d=$(eval echo ~$u)\n"
        "      mkdir -p $d/.config\n"
        "      echo yes > $d/.config/gnome-initial-setup-done\n"
        "      chown -R $u:$u $d/.config\n"
        "    done\n"
        "    if rpm -q ptyxis >/dev/null 2>&1; then\n"
        "      TERM_APP=org.gnome.Ptyxis.desktop\n"
        "    else\n"
        "      TERM_APP=org.gnome.Terminal.desktop\n"
        "    fi\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/shell/favorite-apps \"['$TERM_APP', 'firefox.desktop']\"\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/interface/overlay-scrolling false\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/screensaver/lock-enabled false\n"
        '    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/session/idle-delay "uint32 0"\n'
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/settings-daemon/plugins/power/sleep-inactive-ac-type \"'nothing'\"\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/settings-daemon/plugins/power/idle-dim false\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/interface/color-scheme \"'prefer-dark'\"\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/interface/gtk-theme \"'Adwaita-dark'\"\n"
        "    sudo -u cloud-user dbus-run-session gnome-extensions enable dash-to-dock@micxgx.gmail.com 2>/dev/null\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/shell/extensions/dash-to-dock/dock-fixed false\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/shell/extensions/dash-to-dock/autohide true\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/shell/extensions/dash-to-dock/intellihide true\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/shell/extensions/dash-to-dock/show-trash false\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/shell/extensions/dash-to-dock/show-mounts false\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/mutter/dynamic-workspaces false\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/wm/preferences/num-workspaces 1\n"
        "    sudo -u cloud-user dbus-run-session dconf write /org/gnome/desktop/wm/preferences/button-layout \"'appmenu:minimize,maximize,close'\"\n"
        "    # Ptyxis terminal: Hurtado palette (dark theme with readable Ansible output)\n"
        "    if rpm -q ptyxis >/dev/null 2>&1; then\n"
        '      PROFILE_UUID=$(sudo -u cloud-user dbus-run-session dconf read /org/gnome/Ptyxis/default-profile-uuid 2>/dev/null | tr -d "\'")\n'
        '      if [ -z "$PROFILE_UUID" ]; then\n'
        "        PROFILE_UUID=$(cat /proc/sys/kernel/random/uuid | tr -d '-' | head -c 32)\n"
        "        sudo -u cloud-user dbus-run-session dconf write /org/gnome/Ptyxis/default-profile-uuid \"'$PROFILE_UUID'\"\n"
        "        sudo -u cloud-user dbus-run-session dconf write /org/gnome/Ptyxis/profile-uuids \"['$PROFILE_UUID']\"\n"
        "      fi\n"
        "      sudo -u cloud-user dbus-run-session dconf write /org/gnome/Ptyxis/Profiles/$PROFILE_UUID/palette \"'Hurtado'\"\n"
        "    fi\n"
        "    MONITORS_XML='<monitors version=\"2\"><configuration><logicalmonitor><x>0</x><y>0</y><scale>1</scale><primary>yes</primary><monitor><monitorspec><connector>Virtual-1</connector><vendor>unknown</vendor><product>unknown</product><serial>unknown</serial></monitorspec><mode><width>1920</width><height>1080</height><rate>60</rate></mode></monitor></logicalmonitor></configuration></monitors>'\n"
        "    for u in root cloud-user; do\n"
        "      d=$(eval echo ~$u)\n"
        "      mkdir -p $d/.config\n"
        '      echo "$MONITORS_XML" > $d/.config/monitors.xml\n'
        "      chown -R $u:$u $d/.config\n"
        "    done\n"
        "    mkdir -p /var/lib/gdm/.config\n"
        '    echo "$MONITORS_XML" > /var/lib/gdm/.config/monitors.xml\n'
        "    chown -R gdm:gdm /var/lib/gdm/.config\n"
        "    sed -i '/^\\[daemon\\]/a AutomaticLoginEnable=True' /etc/gdm/custom.conf\n"
        "    sed -i '/^AutomaticLoginEnable/a AutomaticLogin=cloud-user' /etc/gdm/custom.conf\n"
        "    grep -q KUBECONFIG /home/cloud-user/.bashrc || echo 'export KUBECONFIG=/home/cloud-user/ocp-install/auth/kubeconfig' >> /home/cloud-user/.bashrc\n"
        "    systemctl set-default graphical.target\n"
        "    systemctl isolate graphical.target\n"
        "    DESKTOPEOF\n"
        "    chmod 755 /root/setup-desktop.sh\n"
        "    [ -f /var/log/desktop-install.log ] || nohup /root/setup-desktop.sh > /var/log/desktop-install.log 2>&1 &\n"
    )

    console_url = f"https://console-openshift-console.apps.{ocp_config.cluster_name}.{ocp_config.base_domain}"
    node["data"]["ciUserData"] += (
        _YAML_BLOCK_SCALAR
        + _guard
        + "    mkdir -p /etc/firefox/policies\n"
        + "    cat > /etc/firefox/policies/policies.json << 'FPEOF'\n"
        "    {\n"
        '      "policies": {\n'
        f'        "Homepage": {{"URL": "{console_url}", "Locked": true, "StartPage": "homepage"}},\n'
        '        "OverrideFirstRunPage": "",\n'
        '        "OverridePostUpdatePage": "",\n'
        '        "UserMessaging": {"WhatsNew": false, "ExtensionRecommendations": false, "FeatureRecommendations": false, "UrlbarInterventions": false, "SkipOnboarding": true, "MoreFromMozilla": false},\n'
        '        "DisableTelemetry": true,\n'
        '        "Certificates": {"ImportEnterpriseRoots": true},\n'
        '        "NoDefaultBookmarks": true,\n'
        '        "DontCheckDefaultBrowser": true,\n'
        '        "DisableAppUpdate": true\n'
        "      }\n"
        "    }\n"
        "    FPEOF\n"
    )
    node["data"]["ciUserData"] += (
        _YAML_BLOCK_SCALAR
        + _guard
        + "    FIREFOX_DIR=$(find /usr/lib64/firefox /usr/lib/firefox -maxdepth 0 2>/dev/null | head -1)\n"
        + '    if [ -n "$FIREFOX_DIR" ]; then\n'
        "      mkdir -p $FIREFOX_DIR/defaults/pref\n"
        "      cat > $FIREFOX_DIR/defaults/pref/autoconfig.js << 'ACEOF'\n"
        '    pref("browser.sessionstore.resume_from_crash", false);\n'
        '    pref("browser.shell.checkDefaultBrowser", false);\n'
        '    pref("browser.startup.homepage_override.mstone", "ignore");\n'
        '    pref("browser.disableResetPrompt", true);\n'
        '    pref("browser.slowStartup.notificationDisabled", true);\n'
        '    pref("browser.laterrun.enabled", false);\n'
        "    ACEOF\n"
        "    fi\n"
    )

    bmc_ip = str(ipaddress.IPv4Address(ocp_config.bastion_bmc_ip))
    nics = node["data"].get("nics", [])
    cluster_mac = nics[0]["mac"] if len(nics) > 0 else ""
    bmc_mac = nics[1]["mac"] if len(nics) > 1 else ""
    node["data"]["ciNetworkConfig"] = (
        "version: 2\n"
        "ethernets:\n"
        "  cluster-nic:\n"
        f"    match:\n"
        f'      macaddress: "{cluster_mac}"\n'
        "    dhcp4: true\n"
        "  bmc-nic:\n"
        f"    match:\n"
        f'      macaddress: "{bmc_mac}"\n'
        "    addresses:\n"
        f"      - {bmc_ip}/24\n"
    )


def _setup_bastion_cloud_init(
    topology,
    password,
    ssh_pub_key,
    ssh_key_ids,
    ssh_keys,
    bastion_iso,
    pull_secret_json,
    ocp_config: BastionOCPConfig,
):
    for node in topology.get("nodes", []):
        if (
            node.get("type") != "vmNode"
            or node.get("data", {}).get("name") != "bastion"
        ):
            continue

        if not ocp_config.auto_install_ocp:
            _setup_bastion_no_auto_install(
                node,
                password,
                ssh_key_ids,
                ssh_keys,
                ocp_config.pull_through_registry,
            )
            break

        _setup_bastion_auto_install(
            node,
            topology,
            password,
            ssh_pub_key,
            ssh_key_ids,
            ssh_keys,
            bastion_iso,
            pull_secret_json,
            ocp_config,
        )
        break


def _node_role(node):
    """Resolve a VM node's OCP cluster role ("control-plane"/"worker"/None).

    Mirrors the frontend ``memberRole``: an explicit ``data.clusterRole`` wins;
    otherwise fall back to ``data.tags.AnsibleGroup`` ("controllers" ->
    control-plane, "workers" -> worker). Returns ``None`` when neither applies
    (e.g. an AnsibleGroup of "bastions,showroom" is not a cluster member).
    """
    data = node.get("data", {})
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


def cluster_member_nodes(topology, cluster_id):
    """Return the VM nodes belonging to ``cluster_id`` (``data.clusterId`` match)."""
    return [
        n
        for n in topology.get("nodes", [])
        if n.get("type") == "vmNode"
        and n.get("data", {}).get("clusterId") == cluster_id
    ]


_GROUP_TO_ROLE = {"controllers": "control-plane", "workers": "worker"}


def _count_ocp_nodes_by_group(topology, group_name, cluster_id=None):
    """Count VM nodes matching a role group ("controllers"/"workers").

    Role is resolved via :func:`_node_role` (clusterRole or AnsibleGroup). When
    ``cluster_id`` is given, only that cluster's members (``data.clusterId``)
    are counted; when ``None``, the whole topology is counted (back-compat with
    single-cluster callers).
    """
    target_role = _GROUP_TO_ROLE.get(group_name)
    if cluster_id is not None:
        nodes = cluster_member_nodes(topology, cluster_id)
    else:
        nodes = [n for n in topology.get("nodes", []) if n.get("type") == "vmNode"]
    return sum(1 for n in nodes if _node_role(n) == target_role)


def _collect_bmc_host_entries(members):
    """Collect baremetal host entries for install-config.yaml.

    ``members`` is the list of VM nodes belonging to a single cluster (see
    :func:`cluster_member_nodes`), so hosts never leak across clusters.
    """
    entries = []
    for node in members:
        if node.get("type") != "vmNode":
            continue
        td = node.get("data", {})
        if not td.get("bmcEnabled") or not td.get("bmcIp"):
            continue
        group = td.get("tags", {}).get("AnsibleGroup", "")
        if group not in ("controllers", "workers"):
            continue
        vm_name = td.get("name", "")
        boot_mac = td.get("nics", [{}])[0].get("mac", "")
        if not _NAME_RE.match(vm_name) or not _MAC_RE.match(boot_mac):
            continue
        role = "master" if group == "controllers" else "worker"
        entries.extend(
            [
                f"      - name: {vm_name}",
                f"        role: {role}",
                f"        bootMACAddress: {boot_mac}",
            ]
        )
    return entries


def _cluster_replicas(cluster, topology):
    """Resolve (control_plane, worker) replica counts for a cluster.

    Explicit ``cluster["controlPlane"]``/``["workers"]`` win; otherwise the
    counts are derived from the cluster's member nodes (``data.clusterId``)
    via :func:`_count_ocp_nodes_by_group`.
    """
    cluster_id = cluster.get("id")
    cp = cluster.get("controlPlane")
    if cp is None:
        cp = _count_ocp_nodes_by_group(topology, "controllers", cluster_id=cluster_id)
    workers = cluster.get("workers")
    if workers is None:
        workers = _count_ocp_nodes_by_group(topology, "workers", cluster_id=cluster_id)
    return cp, workers


def _cluster_use_pull_through_registry(cluster) -> bool:
    """True when this cluster should mirror pulls through the user's PTR."""
    return cluster.get("usePullThroughRegistry", True) is not False


def _cluster_pull_through_registry(cluster, resolved):
    """Resolve pull-through config for one cluster (explicit override or user default)."""
    if not _cluster_use_pull_through_registry(cluster):
        return None
    return cluster.get("pullThroughRegistry") or resolved.get("pull_through_registry")


def _append_pull_through_digest_sources(ic_lines, pull_through_registry):
    """Append imageDigestSources entries for a pull-through registry (if enabled)."""
    if not pull_through_registry or not pull_through_registry.get("enabled"):
        return
    ptr_url = pull_through_registry["url"]
    ic_lines.append("imageDigestSources:")
    for source, org in pull_through_registry.get("orgs", {}).items():
        ic_lines.extend(
            [
                "- mirrors:",
                f"  - {ptr_url}/{org}",
                f"  source: {source}",
            ]
        )


def _build_install_config(
    cluster,
    members,
    topology,
    pull_secret,
    ssh_key,
    pull_through_registry=None,
):
    """Build a single cluster's ``install-config.yaml``.

    ``cluster`` is a cluster-shaped dict (``id``/``name``/``baseDomain`` and
    optional explicit ``controlPlane``/``workers``/``apiVip``/``ingressVip``),
    ``members`` are its VM nodes (see :func:`cluster_member_nodes`), and
    ``topology`` is the full topology used to resolve the cluster's network.
    SNO clusters emit ``platform: none``; everything else emits baremetal with
    the cluster's VIPs and BMC hosts scoped to ``members``.
    """
    cluster_name = cluster.get("name", "ocp")
    base_domain = cluster.get("baseDomain", _DEFAULT_BASE_DOMAIN)
    num_masters, num_workers = _cluster_install_replicas(cluster, topology)
    api_vip, ingress_vip = resolve_cluster_vips(cluster, members, topology)

    ic_lines = [
        "apiVersion: v1",
        f"baseDomain: {base_domain}",
        "metadata:",
        f"  name: {cluster_name}",
        "compute:",
        "  - name: worker",
        f"    replicas: {num_workers}",
        "    architecture: amd64",
        "controlPlane:",
        "  name: master",
        f"  replicas: {num_masters}",
        "  architecture: amd64",
        "networking:",
        "  networkType: OVNKubernetes",
    ]
    # openshift-install only accepts clusterNetworkMTU on AWS; baremetal/agent
    # installs on troshkad/kubevirt must omit it (OVN MTU is reconciled post-install).
    ic_lines.extend(
        [
            "  clusterNetwork:",
            "    - cidr: 10.128.0.0/14",
            "      hostPrefix: 23",
            "  serviceNetwork:",
            "    - 172.30.0.0/16",
            "  machineNetwork:",
        ]
    )
    for cidr in _machine_network_cidrs_for_cluster(cluster, members, topology):
        ic_lines.append(f"    - cidr: {cidr}")
    if _cluster_is_sno(cluster, members, topology):
        ic_lines.extend(["platform:", "  none: {}"])
    else:
        ic_lines.extend(
            [
                "platform:",
                "  baremetal:",
                "    apiVIPs:",
                f"      - {api_vip}",
                "    ingressVIPs:",
                f"      - {ingress_vip}",
                "    hosts:",
            ]
        )
        ic_lines.extend(_collect_bmc_host_entries(members))

    if pull_secret:
        ic_lines.append(f"pullSecret: '{pull_secret}'")
    else:
        # openshift-install requires the field; OKD accepts an empty object.
        from app.services.ocp.client_mirror import is_okd_scos

        if is_okd_scos(cluster.get("ocpDistribution")):
            ic_lines.append("pullSecret: '{}'")
    if ssh_key:
        ic_lines.append(f"sshKey: '{ssh_key}'")

    _append_pull_through_digest_sources(ic_lines, pull_through_registry)

    return "\n".join(ic_lines)


def _build_install_config_legacy(
    topology,
    template_id,
    cluster_name,
    base_domain,
    api_vip,
    ingress_vip,
    _password,
    pull_secret_json,
    ssh_pub_key,
    pull_through_registry=None,
):
    """Single-cluster back-compat wrapper for :func:`_build_install_config`.

    Reconstructs a cluster-shaped dict — replica counts from the whole topology
    plus the legacy ``ocp-sno`` fallback (num_masters=1 when no controllers are
    present) — and whole-topology members, so single-cluster callers get
    byte-identical output to the pre-multicluster implementation.
    """
    cp_count = _count_ocp_nodes_by_group(topology, "controllers")
    if cp_count > 0:
        num_masters = cp_count
    elif template_id == "ocp-sno":
        num_masters = 1
    else:
        num_masters = 3
    cluster = {
        "name": cluster_name,
        "baseDomain": base_domain,
        "apiVip": api_vip,
        "ingressVip": ingress_vip,
        "controlPlane": num_masters,
        "workers": _count_ocp_nodes_by_group(topology, "workers"),
    }
    topo_clusters = topology.get("clusters") or []
    if topo_clusters and topo_clusters[0].get("ocpDistribution"):
        cluster["ocpDistribution"] = topo_clusters[0]["ocpDistribution"]
    members = [n for n in topology.get("nodes", []) if n.get("type") == "vmNode"]
    return _build_install_config(
        cluster,
        members,
        topology,
        pull_secret_json,
        ssh_pub_key,
        pull_through_registry=pull_through_registry,
    )


_DISK_BUS_DEV_PREFIX = {
    "virtio": "vd",
    "sata": "sd",
    "scsi": "sd",
    "usb": "sd",
    "ide": "hd",
}


def _boot_disk_device_name(node, topology):
    """Linux device name (e.g. ``/dev/vda``) of a VM's boot disk.

    Used for the agent-config ``rootDeviceHints`` so OpenShift installs RHCOS on
    the boot disk instead of picking a disk itself (which, on multi-disk nodes,
    can land the OS on a non-boot disk and leave the boot disk empty -> OVMF
    "Boot Option Restoration" loop). The boot disk is the first disk after the
    Boot Order is honored; the first disk of its bus is letter ``a``.
    """
    from app.services.deploy_topology import _find_vm_disks, _order_vm_disks_by_boot

    data = node.get("data", {})
    node_id = node.get("id") or data.get("id")
    if not node_id:
        return None
    disks = _order_vm_disks_by_boot(
        _find_vm_disks(node_id, topology), data.get("bootDevices", [])
    )
    boot = next((d for d in disks if d.get("format") != "iso"), None)
    if not boot:
        return None
    prefix = _DISK_BUS_DEV_PREFIX.get(boot.get("bus", "virtio"), "vd")
    return f"/dev/{prefix}a"


def _build_agent_host_yaml(vm_name, role, nic_configs, dns_ip, root_device=None):
    """Build a single host entry for agent-config.yaml.

    ``nic_configs`` is an ordered list of dicts with keys ``iface_name``, ``mac``,
    ``ip``, ``prefix_len``, and optional ``gateway``/``default_route`` (primary
    NIC only). ``dns_ip`` is the nameserver the node uses (may differ from the
    primary gateway: on KubeVirt the dnsmasq is a separate pod at ``<cidr>.2``).
    ``root_device`` (e.g. ``/dev/vda``), when set, pins the RHCOS install disk via
    ``rootDeviceHints`` so the OS lands on the boot disk.
    """
    lines = [
        f"    - hostname: {vm_name}",
        f"      role: {role}",
    ]
    if root_device:
        lines.append("      rootDeviceHints:")
        lines.append(f"        deviceName: {root_device}")
    lines.append("      interfaces:")
    for cfg in nic_configs:
        lines.append(f"        - name: {cfg['iface_name']}")
        lines.append(f"          macAddress: {cfg['mac']}")
    lines.append("      networkConfig:")
    lines.append("        interfaces:")
    for cfg in nic_configs:
        lines.extend(
            [
                f"          - name: {cfg['iface_name']}",
                "            type: ethernet",
                "            state: up",
                "            identifier: mac-address",
                f"            mac-address: {cfg['mac']}",
                "            ipv4:",
                "              enabled: true",
                "              address:",
                f"                - ip: {cfg['ip']}",
                f"                  prefix-length: {cfg['prefix_len']}",
                "              dhcp: false",
            ]
        )
    primary = next(c for c in nic_configs if c.get("default_route"))
    lines.extend(
        [
            "        dns-resolver:",
            "          config:",
            "            server:",
            f"              - {dns_ip}",
            "        routes:",
            "          config:",
            "            - destination: 0.0.0.0/0",
            f"              next-hop-address: {primary['gateway']}",
            f"              next-hop-interface: {primary['iface_name']}",
        ]
    )
    return "\n".join(lines) + "\n"


def _agent_host_nic_configs(node, cluster, members, topology):
    """Build per-NIC agent-config entries aligned with ``networkIds`` order."""
    td = node.get("data", {})
    nics = td.get("nics", [])
    network_nodes = _cluster_machine_network_nodes(cluster, members, topology)
    nic_configs = []
    for idx, net_node in enumerate(network_nodes):
        nic = nics[idx] if idx < len(nics) else {}
        mac = nic.get("mac", "")
        ip = nic.get("ip", "")
        if not _MAC_RE.match(mac) or not ip:
            continue
        cidr = net_node["data"]["cidr"]
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        gateway = net_node["data"].get("gateway") or str(net.network_address + 1)
        nic_configs.append(
            {
                "iface_name": _agent_nic_interface_name(idx),
                "mac": mac,
                "ip": ip,
                "prefix_len": net.prefixlen,
                "gateway": gateway,
                "default_route": idx == 0,
            }
        )
    return nic_configs


def _extract_agent_host(node, cluster, members, topology, dns_ip):
    if node.get("type") != "vmNode":
        return None
    td = node.get("data", {})
    if not td.get("bmcEnabled") or not td.get("bmcIp"):
        return None
    group = td.get("tags", {}).get("AnsibleGroup", "")
    if group not in ("controllers", "workers"):
        return None
    vm_name = td.get("name", "")
    if not _NAME_RE.match(vm_name):
        return None
    nic_configs = _agent_host_nic_configs(node, cluster, members, topology)
    if not nic_configs:
        return None
    role = "master" if group == "controllers" else "worker"
    root_device = _boot_disk_device_name(node, topology)
    host_yaml = _build_agent_host_yaml(vm_name, role, nic_configs, dns_ip, root_device)
    return host_yaml, nic_configs[0]["ip"]


def _resolve_agent_dns_ip(topology, members, gateway_ip, dns_ip_override=None):
    """Nameserver for a cluster's nodes (agent-config ``dns-resolver.server``).

    Precedence:
      1. explicit ``dnsServerIp`` on the cluster's network node — honored for
         every provider (a user override always wins);
      2. ``dns_ip_override`` — the provider default when nothing is hardcoded
         (e.g. the KubeVirt dnsmasq pod at ``<cidr>.2``, passed at deploy time);
      3. ``effectiveDnsIp`` — deploy-stamped provider default on the network node
         (KubeVirt dnsmasq ``.2``); this is what carries the ``.2`` to callers
         that pass no override, e.g. the deferred-worker join.
      4. ``gateway_ip`` — the troshkad/host dnsmasq at ``.1`` (default).
    """
    data = (_cluster_network_node(topology, members) or {}).get("data") or {}
    explicit = str(data.get("dnsServerIp") or "").strip()
    if explicit:
        return explicit
    if dns_ip_override:
        return dns_ip_override
    effective = str(data.get("effectiveDnsIp") or "").strip()
    if effective:
        return effective
    return gateway_ip


def _build_agent_config(cluster, members, topology, dns_ip_override=None):
    """Build a single cluster's ``agent-config.yaml`` (scoped to ``members``).

    ``cluster`` is a cluster-shaped dict (``name`` used for ``metadata.name``),
    ``members`` are its VM nodes (see :func:`cluster_member_nodes`), and
    ``topology`` is the full topology used only to resolve the cluster's
    network. Per-host NMState entries (static IP/MAC/gateway/DNS) come from
    ``members`` alone, so hosts never leak across clusters. ``rendezvousIP`` is
    the cluster's first control-plane member IP (falling back to ``network+10``
    when no control-plane IP is present).
    """
    cluster_name = cluster.get("name", "ocp")
    net = ipaddress.ip_network(_cidr_for_members(members, topology), strict=False)
    gateway_ip = str(net.network_address + 1)
    dns_ip = _resolve_agent_dns_ip(topology, members, gateway_ip, dns_ip_override)

    hosts_yaml = ""
    for node in members:
        result = _extract_agent_host(node, cluster, members, topology, dns_ip)
        if result:
            hosts_yaml += result[0]

    rendezvous_ip = _cluster_control_plane_ip(members) or str(net.network_address + 10)

    # Prefer the project-netns chronyd Troshkad binds on the gateway (.1):
    # nested labs often cannot reach public NTP (NAT/UDP 123), which leaves the
    # host ``insufficient`` until chrony lucks into an upstream. Gateway first,
    # public pools as fallback when outbound works.
    ac_lines = [
        "apiVersion: v1beta1",
        "kind: AgentConfig",
        "metadata:",
        f"  name: {cluster_name}",
        f"rendezvousIP: {rendezvous_ip}",
        "additionalNTPSources:",
        f"  - {gateway_ip}",
        "  - clock.redhat.com",
        "  - pool.ntp.org",
        "hosts:",
    ]
    ac_lines.append(hosts_yaml.rstrip())

    return "\n".join(ac_lines)


def _build_agent_config_legacy(
    topology,
    cluster_name,
    base_domain,
    _api_vip_override="",
    _ingress_vip_override="",
):
    """Single-cluster back-compat wrapper for :func:`_build_agent_config`.

    Reconstructs a cluster-shaped dict and treats the whole topology's VM nodes
    as the cluster members, so single-cluster callers get output equivalent to
    the pre-multicluster implementation. The VIP override args are accepted for
    call-site compatibility but unused (they never affected agent-config
    output).
    """
    cluster = {"name": cluster_name, "baseDomain": base_domain}
    members = [n for n in topology.get("nodes", []) if n.get("type") == "vmNode"]
    return _build_agent_config(cluster, members, topology)


def _build_bastion_autologin_steps(cluster_name: str, base_domain: str) -> str:
    """Shell steps to stash kubeadmin creds in Firefox via Selenium (not NSS ctypes)."""
    import base64

    from app.services.ocp_autologin import GECKODRIVER_URL, OCP_AUTOLOGIN_SCRIPT

    script_b64 = base64.b64encode(OCP_AUTOLOGIN_SCRIPT.encode()).decode()
    console_url = f"https://console-openshift-console.apps.{cluster_name}.{base_domain}"
    return (
        "    # Save kubeadmin password into Firefox via headless Selenium\n"
        "    if ! find /home/cloud-user/.mozilla/firefox -maxdepth 2 "
        "-name cert9.db 2>/dev/null | grep -q .; then\n"
        "      firefox --headless --no-remote >/dev/null 2>&1 &\n"
        "      FXPID=$!\n"
        "      sleep 5\n"
        "      kill $FXPID 2>/dev/null; wait $FXPID 2>/dev/null || true\n"
        "      sleep 2\n"
        "    fi\n"
        "    if [ ! -x /usr/local/bin/geckodriver ]; then\n"
        f"      curl -sfL {GECKODRIVER_URL} | sudo tar xz -C /usr/local/bin/ || true\n"
        "      sudo chmod +x /usr/local/bin/geckodriver 2>/dev/null || true\n"
        "    fi\n"
        "    python3 -c 'import selenium' 2>/dev/null "
        "|| pip3 install --user selenium 2>/dev/null || true\n"
        f"    echo '{script_b64}' | base64 -d > /home/cloud-user/ocp-autologin.py\n"
        "    chown cloud-user:cloud-user /home/cloud-user/ocp-autologin.py\n"
        "    chmod 755 /home/cloud-user/ocp-autologin.py\n"
        "    pkill -x firefox 2>/dev/null || true\n"
        "    sleep 2\n"
        "    export GECKODRIVER_PATH=/usr/local/bin/geckodriver\n"
        f"    python3 /home/cloud-user/ocp-autologin.py {shlex.quote(console_url)} 2>&1 || true\n"
    )


# Shared source of truth for the OCP client mirror + agent-install command
# strings. Both the bastion cloud-init installer (:func:`_build_install_script`)
# and the ops-pod install runner (`ops_pod_install`) build their steps from these
# helpers, so the Redfish/serve/wait-for/create-image behavior stays identical.
from app.services.ocp.client_mirror import (
    installer_tarball_url as _installer_tarball_url,
)
from app.services.ocp.client_mirror import (
    installer_version_check_cmd,
)


def _openshift_install_log_awk_pipe() -> str:
    """Pipe awk stage: timestamp lines, drop assisted-service poll noise.

    Also emits a one-shot breadcrumb after ``Writing image to disk: 100%`` —
    the node then reboots into the written OS and ``wait-for`` can go quiet
    for several minutes, which looks like a hang without this note.
    """
    return (
        "awk '"
        "/v2GetClusterNotFound/ { next } "
        "/Unable to retrieve cluster metadata from Agent Rest API/ { next } "
        "/Agent Rest API never initialized\\. Bootstrap Kube API never initialized/ { next } "
        "/Writing image to disk: 100%/ && !_disk_done++ { "
        'print strftime("[%H:%M:%S]") " " $0; '
        'print strftime("[%H:%M:%S]") " Disk image written; node will reboot into the installed OS. '
        'Progress may pause for several minutes."; '
        "fflush(); next } "
        '{ print strftime("[%H:%M:%S]") " " $0; fflush() }\''
    )


def _agent_create_image_cmd(indent: str, oi_bin: str, log_path: str) -> str:
    """`openshift-install agent create image` with timestamped, tee'd output."""
    return (
        f"{indent}{oi_bin} agent create image --dir . --log-level debug 2>&1 | "
        f"{_openshift_install_log_awk_pipe()} | "
        f"tee {log_path}\n"
    )


# Remote-host log path in generated bash (ops-pod / bastion), not backend /tmp.
_REMOTE_HTTP_SERVER_LOG = "/tmp/http-server.log"  # NOSONAR — remote staging log


def _wait_for_iso_http_ready_cmd(
    indent: str, log_path: str = _REMOTE_HTTP_SERVER_LOG
) -> str:
    """Poll ``$ISO_URL`` until HEAD succeeds or ``$HTTP_PID`` dies.

    Shared by control-plane agent ISO serve and deferred-worker ``node.iso``
    serve. Without this wait, Redfish can race ``python -m http.server`` startup
    (especially when the BMC is already up) and fail with a false
    'ISO not reachable'.
    """
    i = indent
    return (
        f"{i}# Wait until the server actually listens. On rebuild the BMC is often\n"
        f"{i}# already up, so the Redfish path can race python -m http.server startup\n"
        f"{i}# and fail with a false 'ISO not reachable' before bind completes.\n"
        f"{i}for _iso_try in $(seq 1 30); do\n"
        f'{i}  if curl -sfI --connect-timeout 1 --max-time 3 "$ISO_URL" >/dev/null; then\n'
        f'{i}    echo "ISO HTTP server ready"\n'
        f"{i}    break\n"
        f"{i}  fi\n"
        f'{i}  if ! kill -0 "$HTTP_PID" 2>/dev/null; then\n'
        f'{i}    echo "ERROR: ISO HTTP server (pid $HTTP_PID) exited before becoming ready"\n'
        f"{i}    cat {log_path} 2>/dev/null || true\n"
        f"{i}    exit 1\n"
        f"{i}  fi\n"
        f'{i}  echo "  waiting for ISO HTTP server (attempt $_iso_try)..."\n'
        f"{i}  sleep 1\n"
        f"{i}done\n"
        f'{i}if ! curl -sfI --connect-timeout 1 --max-time 3 "$ISO_URL" >/dev/null; then\n'
        f'{i}  echo "ERROR: agent ISO not reachable at $ISO_URL after waiting"\n'
        f"{i}  cat {log_path} 2>/dev/null || true\n"
        f"{i}  exit 1\n"
        f"{i}fi\n"
    )


def _serve_iso_cmd(
    indent: str, workdir: str, port: int, serving_ip: str | None = None
) -> str:
    """Serve the agent ISO over HTTP and compute ``ISO_URL`` for Redfish.

    ``serving_ip`` overrides the auto-detected host IP. The KubeVirt ops pod's
    first ``hostname -I`` address is its OVN pod IP (10.128.x, unreachable by the
    cluster node), so it passes the self-assigned cluster-network IP explicitly;
    bastion and troshkad callers leave it None and use ``hostname -I`` (their
    first address IS a lab-network IP the node can reach).
    """
    i = indent
    if serving_ip:
        bastion_ip_line = f"{i}BASTION_IP={serving_ip}\n"
    else:
        bastion_ip_line = f"{i}BASTION_IP=$(hostname -I | awk '{{print $1}}')\n"
    return (
        f"{i}# Open firewall for ISO serving (script runs as cloud-user)\n"
        f"{i}sudo firewall-cmd --add-port={port}/tcp --permanent 2>/dev/null && "
        "sudo firewall-cmd --reload 2>/dev/null || true\n"
        f"{i}cd {workdir}\n"
        f"{i}nohup python3 -m http.server {port} > {_REMOTE_HTTP_SERVER_LOG} 2>&1 &\n"
        f"{i}HTTP_PID=$!\n"
        f'{i}echo "HTTP server PID: $HTTP_PID"\n'
        f"{i}\n"
        f"{i}# Boot each CP node via Redfish virtual media\n"
        f"{bastion_ip_line}"
        f'{i}ISO_URL="http://${{BASTION_IP}}:{port}/agent.x86_64.iso"\n'
        f'{i}echo "ISO URL: $ISO_URL"\n'
        + _wait_for_iso_http_ready_cmd(i, _REMOTE_HTTP_SERVER_LOG)
    )


# BMC/sushy curls must not hang forever: a wedged Virtual BMC previously
# blocked ISO eject after Install complete!, so the ops-pod never emitted
# ``[<cluster>] install complete`` → no kubeconfig harvest / worker join.
# Status/eject stay short. InsertMedia is longer: sushy fetches the whole
# agent ISO (~1.4GB) synchronously before returning, and --max-time 15 left
# the install hung/failed mid-mount with CDROM half-attached.
_REDFISH_CURL = "curl -s --connect-timeout 5 --max-time 15"
# The BootSourceOverride PATCH is not a cheap status call: the operator
# applies it by patching the VM boot order and deleting the running VMI, and
# the BMC blocks on that command for up to 60s before answering. The 15s
# client timeout above aborted the whole multi-node install after the first
# BMC — the EXIT trap then killed the ISO HTTP server, so no other node ever
# got media and the one that did fell through to the UEFI shell.
_REDFISH_CURL_BOOT = "curl -s -f --connect-timeout 5 --max-time 240"
_BOOT_OVERRIDE_ATTEMPTS = 3
_REDFISH_CURL_INSERT = "curl -s --connect-timeout 5 --max-time 900"
# After InsertMedia POST (success or curl flake), poll Inserted this long
# before failing hard. Covers nested CI where sushy finishes attach after
# the client times out / drops — without this, wait-for never starts.
_INSERT_POLL_DEADLINE_SECS = 900
_INSERT_POLL_SLEEP_SECS = 15


def _redfish_insert_media_cmd(indent: str, bmc_ips_str: str) -> str:
    """Redfish loop: InsertMedia + ComputerSystem.Reset (ForceRestart) per BMC."""
    b = indent
    b2 = indent + "  "
    b4 = indent + "    "
    c = _REDFISH_CURL
    c_ins = _REDFISH_CURL_INSERT
    c_boot = _REDFISH_CURL_BOOT
    return (
        f'{b}BOOT_FAILED=""\n'
        f"{b}for BMC_IP in {bmc_ips_str}; do\n"
        f'{b2}echo "Mounting ISO on BMC $BMC_IP..."\n'
        f"{b2}# Get system UUID from sushy. Retry until the BMC answers: the BMC\n"
        f"{b2}# emulator (pod/process) may not be ready the instant this runs, and\n"
        f"{b2}# this pipeline is otherwise unguarded — under set -e/pipefail a\n"
        f"{b2}# single not-ready BMC would abort the whole (multi-node) install.\n"
        f"{b2}# The `&&` list is set -e safe (only its last command can abort).\n"
        f"{b2}# curl timeouts so a half-open BMC cannot stall a retry forever.\n"
        f'{b2}SYS_ID=""\n'
        f"{b2}for _try in $(seq 1 30); do\n"
        f"{b4}SYS_ID=$({c} -u admin:$BMC_PASS http://${{BMC_IP}}:8000/redfish/v1/Systems | python3 -c \"import json,sys; print(json.load(sys.stdin)['Members'][0]['@odata.id'].split('/')[-1])\" 2>/dev/null) && [ -n \"$SYS_ID\" ] && break\n"
        f'{b4}echo "  BMC $BMC_IP not ready yet (attempt $_try); retrying..."\n'
        f"{b4}sleep 5\n"
        f"{b2}done\n"
        f'{b2}if [ -z "$SYS_ID" ]; then echo "  WARNING: BMC $BMC_IP never became ready; skipping"; continue; fi\n'
        f'{b2}echo "  System: $SYS_ID"\n'
        f"{b2}# Confirm the ISO HTTP server is still alive before asking sushy to fetch.\n"
        f'{b2}if ! curl -sfI --connect-timeout 3 --max-time 10 "$ISO_URL" >/dev/null; then\n'
        f'{b4}echo "ERROR: agent ISO not reachable at $ISO_URL (HTTP server dead?)"\n'
        f"{b4}exit 1\n"
        f"{b2}fi\n"
        f"{b2}# Insert virtual media (Systems path, HTTP, with auth).\n"
        f"{b2}# Long max-time: sushy downloads the full ISO before answering.\n"
        f"{b2}# POST curl failure/timeout is NON-fatal: on nested CI the client can\n"
        f"{b2}# drop while sushy still finishes attaching. We poll Inserted below\n"
        f"{b2}# and only exit 1 if media never becomes Inserted (fail-fast) — that\n"
        f"{b2}# way wait-for still runs when the node actually booted the agent.\n"
        f"{b2}set +e\n"
        f'{b2}{c_ins} -u admin:$BMC_PASS -X POST "http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}/VirtualMedia/Cd/Actions/VirtualMedia.InsertMedia" \\\n'
        f"{b4}-H 'Content-Type: application/json' \\\n"
        f'{b4}-d "{{\\"Image\\": \\"${{ISO_URL}}\\", \\"Inserted\\": true, \\"WriteProtected\\": true}}"\n'
        f"{b2}_ins_rc=$?\n"
        f"{b2}set -e\n"
        f'{b2}if [ "$_ins_rc" != "0" ]; then\n'
        f'{b4}echo "  WARNING: InsertMedia POST returned $_ins_rc on $BMC_IP; polling Inserted..."\n'
        f"{b2}fi\n"
        f"{b2}_ins_deadline=$(( $(date +%s) + {_INSERT_POLL_DEADLINE_SECS} ))\n"
        f'{b2}INSERTED=""\n'
        f"{b2}while true; do\n"
        f'{b4}INSERTED=$({c} -u admin:$BMC_PASS "http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}/VirtualMedia/Cd" | python3 -c "import json,sys; print(json.load(sys.stdin).get(\'Inserted\',\'\'))" 2>/dev/null || echo "")\n'
        f'{b4}if [ "$INSERTED" = "True" ] || [ "$INSERTED" = "true" ]; then\n'
        f'{b4}  echo "  VirtualMedia Inserted on $BMC_IP"\n'
        f"{b4}  break\n"
        f"{b4}fi\n"
        f'{b4}if [ "$(date +%s)" -ge "$_ins_deadline" ]; then\n'
        f'{b4}  echo "ERROR: VirtualMedia not Inserted on $BMC_IP after {_INSERT_POLL_DEADLINE_SECS}s (Inserted=$INSERTED ISO_URL=$ISO_URL)"\n'
        f"{b4}  exit 1\n"
        f"{b4}fi\n"
        f'{b4}echo "  waiting for VirtualMedia Inserted on $BMC_IP (Inserted=$INSERTED)..."\n'
        f"{b4}sleep {_INSERT_POLL_SLEEP_SECS}\n"
        f"{b2}done\n"
        f"{b2}# InsertMedia attaches the CDROM but leaves BootSourceOverride on Hdd.\n"
        f"{b2}# Without Cd override the node reboots into an empty disk (agent never\n"
        f"{b2}# starts). Continuous (not Once): some BMCs revert Once on Reset.\n"
        f"{b2}# Continuous MUST be cleared + ISO ejected at disk-write 100% (see\n"
        f"{b2}# _start_disk_write_eject_watch_cmd) — otherwise the post-disk guest\n"
        f"{b2}# reboot re-enters the agent ISO. Final eject after install-complete\n"
        f"{b2}# remains as a safety net.\n"
        f"{b2}# Long timeout + bounded retry: a slow/rejected boot command must\n"
        f"{b2}# never abort the loop for the remaining nodes.\n"
        f'{b2}BOOT_OK=""\n'
        f"{b2}for _boot_try in $(seq 1 {_BOOT_OVERRIDE_ATTEMPTS}); do\n"
        f"{b4}set +e\n"
        f'{b4}{c_boot} -u admin:$BMC_PASS -X PATCH "http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}" \\\n'
        f"{b4}  -H 'Content-Type: application/json' \\\n"
        f'{b4}  -d "{{\\"Boot\\": {{\\"BootSourceOverrideEnabled\\": \\"Continuous\\", \\"BootSourceOverrideTarget\\": \\"Cd\\"}}}}" >/dev/null\n'
        f"{b4}_boot_rc=$?\n"
        f"{b4}set -e\n"
        f'{b4}if [ "$_boot_rc" = "0" ]; then BOOT_OK=1; break; fi\n'
        f"{b4}# curl 22 = the BMC answered with an HTTP error status. A retry\n"
        f"{b4}# cannot fix that (e.g. the boot command was rejected); fail fast\n"
        f"{b4}# with a reason the monitor can report instead of a generic error.\n"
        f'{b4}if [ "$_boot_rc" = "22" ]; then echo "  ERROR: boot override rejected on $BMC_IP"; break; fi\n'
        f'{b4}echo "  WARNING: boot override PATCH rc=$_boot_rc on $BMC_IP (attempt $_boot_try/{_BOOT_OVERRIDE_ATTEMPTS})"\n'
        f"{b4}sleep 5\n"
        f"{b2}done\n"
        f'{b2}if [ -z "$BOOT_OK" ]; then\n'
        f'{b4}echo "ERROR: boot override failed on $BMC_IP"\n'
        f'{b4}BOOT_FAILED="$BOOT_FAILED $BMC_IP"\n'
        f"{b4}continue\n"
        f"{b2}fi\n"
        f"{b2}# Power on from ISO when off; reboot when already running (ForceRestart\n"
        f"{b2}# is a no-op on a shut-off libvirt domain).\n"
        f'{b2}POWER=$({c} -u admin:$BMC_PASS "http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}" | python3 -c "import json,sys; print(json.load(sys.stdin).get('
        "'"
        "PowerState"
        "'"
        ","
        "'"
        ""
        "'"
        '))" 2>/dev/null || echo "")\n'
        f'{b2}case "$POWER" in Off|PoweringOff) RESET=On;; *) RESET=ForceRestart;; esac\n'
        f'{b2}{c} -u admin:$BMC_PASS -X POST "http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}/Actions/ComputerSystem.Reset" \\\n'
        f"{b4}-H 'Content-Type: application/json' \\\n"
        f'{b4}-d "{{\\"ResetType\\": \\"${{RESET}}\\"}}" || true\n'
        f'{b2}echo "Booted $BMC_IP from ISO (ResetType=$RESET, was $POWER)"\n'
        f"{b}done\n"
        f'{b}if [ -n "$BOOT_FAILED" ]; then\n'
        f'{b2}echo "ERROR: boot from ISO failed on nodes:$BOOT_FAILED"\n'
        f"{b2}exit 1\n"
        f"{b}fi\n"
    )


def _redfish_eject_media_cmd(
    indent: str, bmc_ips_str: str, *, force_restart: bool = False
) -> str:
    """Clear Continuous Cd override + EjectMedia per BMC.

    Called at disk-write 100% (early) and again after install-complete. Clearing
    BootSourceOverride is required: Continuous survives EjectMedia and would
    still prefer an empty CD on the next guest reboot.

    ``force_restart``: sushy EjectMedia only ``defineXML``s the *inactive*
    domain. The live domain keeps the agent ISO at boot order 1, so an assisted
    soft-reboot re-enters the installer. Redfish ForceRestart is destroy+create
    and reloads inactive (disk-first). Use only on the disk-write watcher — not
    the install-complete safety net (would interrupt bootstrap).
    """
    b = indent
    b2 = indent + "  "
    b4 = indent + "    "
    c = _REDFISH_CURL
    restart = ""
    if force_restart:
        restart = (
            f'{b2}echo "  ForceRestart $BMC_IP so live domain drops CDROM '
            f'(inactive already disk-first)"\n'
            f"{b2}{c} -u admin:$BMC_PASS -X POST "
            f'"http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}'
            f'/Actions/ComputerSystem.Reset" \\\n'
            f"{b4}-H 'Content-Type: application/json' \\\n"
            f'{b4}-d "{{\\"ResetType\\": \\"ForceRestart\\"}}" '
            f">/dev/null 2>&1 || true\n"
        )
    return (
        f"{b}for BMC_IP in {bmc_ips_str}; do\n"
        f'{b2}echo "Ejecting agent ISO from BMC $BMC_IP..."\n'
        # Eject MUST happen: a CDROM left inserted lets the node boot from the ISO
        # again on its next reboot. So retry a transiently-unreachable BMC (the
        # && list is set -e safe, so it never aborts the subshell before the
        # completion breadcrumb/sentinel — which would make the pod exit 1,
        # restart, and race the cred harvest). Only warn if a BMC is still
        # unreachable after the full retry window (the node boots disk-first now
        # that CoreOS is written, so we proceed rather than hang/abort).
        # curl timeouts: without them a wedged BMC hangs forever on attempt 1 and
        # never reaches the WARNING / [cluster] install complete breadcrumb.
        f'{b2}SYS_ID=""\n'
        f"{b2}for _try in $(seq 1 30); do\n"
        f"{b4}SYS_ID=$({c} -u admin:$BMC_PASS http://${{BMC_IP}}:8000/redfish/v1/Systems | python3 -c \"import json,sys; print(json.load(sys.stdin)['Members'][0]['@odata.id'].split('/')[-1])\" 2>/dev/null) && [ -n \"$SYS_ID\" ] && break\n"
        f'{b4}echo "  BMC $BMC_IP not ready yet (attempt $_try); retrying..."\n'
        f"{b4}sleep 5\n"
        f"{b2}done\n"
        f'{b2}if [ -z "$SYS_ID" ]; then echo "  WARNING: BMC $BMC_IP unreachable; ISO NOT ejected (node may re-boot from CD)"; continue; fi\n'
        f'{b2}{c} -u admin:$BMC_PASS -X PATCH "http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}" \\\n'
        f"{b4}-H 'Content-Type: application/json' \\\n"
        f'{b4}-d "{{\\"Boot\\": {{\\"BootSourceOverrideEnabled\\": \\"Disabled\\", \\"BootSourceOverrideTarget\\": \\"Hdd\\"}}}}" >/dev/null 2>&1 || true\n'
        f"{b2}{c} -u admin:$BMC_PASS -X POST \"http://${{BMC_IP}}:8000/redfish/v1/Systems/${{SYS_ID}}/VirtualMedia/Cd/Actions/VirtualMedia.EjectMedia\" -H 'Content-Type: application/json' -d '{{}}' >/dev/null 2>&1 || true\n"
        f"{restart}"
        f"{b}done\n"
    )


def _start_disk_write_eject_watch_cmd(
    indent: str,
    bmc_ips_str: str,
    log_path: str,
    *,
    early_eject: bool = True,
) -> str:
    """Background watcher at disk-write 100%.

    ``early_eject=True`` (troshkad/libvirt BMC): clear Continuous Cd + eject +
    ForceRestart immediately. EjectMedia only rewrites inactive XML; without
    ForceRestart the live domain keeps the agent ISO and soft-reboot re-enters
    the installer (ae766856 / 552ef598).

    ``early_eject=False`` (KubeVirt BMC): log only. KubeVirt ``set_boot_device`` /
    ``eject_image`` delete the live VMI, which cuts assisted before Rebooting
    and leaves bare RHCOS. That BMC already uses disk-first boot order under
    Continuous Cd, so soft-reboot hits the installed OS; ISO cleanup stays on
    the install-complete eject.
    """
    b = indent
    b2 = indent + "  "
    if not early_eject:
        return (
            f"{b}# Disk-write 100%: leave BMC media alone (KubeVirt BMC VMI delete "
            f"would cut the assisted pivot).\n"
            f"{b}(\n"
            f"{b2}for _dw in $(seq 1 360); do\n"
            f"{b2}  if grep -q 'Writing image to disk: 100%' {log_path} 2>/dev/null; then\n"
            f"{b2}    echo 'Disk image written — leaving BMC media alone so assisted "
            f"can finalize and soft-reboot into the installed OS'\n"
            f"{b2}    break\n"
            f"{b2}  fi\n"
            f"{b2}  sleep 5\n"
            f"{b2}done\n"
            f"{b}) &\n"
            f"{b}_DISK_EJECT_WATCH_PID=$!\n"
        )
    eject = _redfish_eject_media_cmd(b2, bmc_ips_str, force_restart=True)
    return (
        f"{b}# Clear Continuous Cd + eject ISO at disk-write 100% + ForceRestart "
        f"(libvirt live domain keeps CDROM otherwise).\n"
        f"{b}(\n"
        f"{b2}for _dw in $(seq 1 360); do\n"
        f"{b2}  if grep -q 'Writing image to disk: 100%' {log_path} 2>/dev/null; then\n"
        f"{b2}    echo 'Disk image written — clearing Continuous Cd + ejecting ISO + "
        f"ForceRestart so live boots disk'\n"
        f"{eject}"
        f"{b2}    break\n"
        f"{b2}  fi\n"
        f"{b2}  sleep 5\n"
        f"{b2}done\n"
        f"{b}) &\n"
        f"{b}_DISK_EJECT_WATCH_PID=$!\n"
    )


def _stop_disk_write_eject_watch_cmd(indent: str) -> str:
    """Reap the background disk-write eject watcher (idempotent)."""
    return f"{indent}kill $_DISK_EJECT_WATCH_PID 2>/dev/null || true\n"


def _wait_for_complete_cmd(
    indent: str, oi_bin: str, install_dir: str, tee_path: str | None = None
) -> str:
    """`openshift-install agent wait-for install-complete` with timestamped output.

    ``tee_path`` appends the same stream to a file the disk-write eject watcher
    greps (bastion); ops-pod already ``exec >> install.log`` so tee is optional.
    """
    cmd = (
        f"{indent}{oi_bin} agent wait-for install-complete --dir {install_dir} "
        f"--log-level debug 2>&1 | {_openshift_install_log_awk_pipe()}"
    )
    if tee_path:
        cmd += f" | tee -a {tee_path}"
    return cmd + "\n"


def _build_install_script(
    ocp_version,
    auto_install,
    bmc_password="",
    bmc_ips_str="",
    cluster_name="ocp",
    base_domain=_DEFAULT_BASE_DOMAIN,
    topology=None,
    distribution=None,
):
    oi_url = _installer_tarball_url(
        ocp_version, "openshift-install-linux.tar.gz", distribution
    )
    oc_url = _installer_tarball_url(
        ocp_version, "openshift-client-linux.tar.gz", distribution
    )
    return (
        _YAML_BLOCK_SCALAR
        + "    cat > /home/cloud-user/install-ocp.sh << 'SCRIPTEOF'\n"
        "    #!/bin/bash\n"
        "    set -e\n"
        "    cd /home/cloud-user\n"
        "    \n"
        "    # Skip if cluster is already installed (pattern deploy)\n"
        "    if [ -f /home/cloud-user/ocp-install/auth/kubeconfig ]; then\n"
        "      echo 'Cluster already installed, skipping.'\n"
        "      exit 0\n"
        "    fi\n"
        "    \n"
        "    # Wait for network. Test DNS reachability to 8.8.8.8 (a TCP/UDP:53\n"
        "    # resolve) rather than ICMP ping, since gateway egress policy may\n"
        "    # block icmp while still allowing DNS/HTTPS the install needs.\n"
        "    echo 'Waiting for network...'\n"
        "    net_ok() { timeout 2 bash -c '</dev/tcp/8.8.8.8/53' &>/dev/null; }\n"
        "    for i in $(seq 1 15); do\n"
        "      net_ok && break\n"
        "      sleep 2\n"
        "    done\n"
        "    if ! net_ok; then\n"
        "      echo 'ERROR: No network connectivity after 30 seconds'\n"
        "      exit 1\n"
        "    fi\n"
        "    echo 'Network OK'\n"
        "    \n"
        f"    OCP_VERSION={ocp_version}\n"
        "    \n"
        "    # Download openshift-install and oc if not present\n"
        "    if [ ! -f openshift-install ]; then\n"
        '      echo "Downloading openshift-install $OCP_VERSION..."\n'
        f"      curl -fL -o /tmp/openshift-install.tar.gz {oi_url} || exit 1\n"
        "      tar xzf /tmp/openshift-install.tar.gz && rm -f /tmp/openshift-install.tar.gz\n"
        '      echo "Downloading oc client..."\n'
        f"      curl -fL -o /tmp/openshift-client.tar.gz {oc_url} || exit 1\n"
        "      tar xzf /tmp/openshift-client.tar.gz && rm -f /tmp/openshift-client.tar.gz\n"
        "      sudo mv oc kubectl /usr/bin/\n"
        '      echo "Downloaded openshift-install and oc"\n'
        "    fi\n"
        + "".join(
            "    " + line + "\n"
            for line in installer_version_check_cmd(
                ocp_version, "./openshift-install"
            ).splitlines()
        )
        + "    \n"
        "    echo ''\n"
        "    echo '================================================'\n"
        "    echo 'OCP Agent-Based Installer Ready'\n"
        "    echo '================================================'\n"
        "    echo ''\n"
        "    echo 'install-config.yaml:  ~/ocp-install/install-config.yaml'\n"
        "    echo 'agent-config.yaml:    ~/ocp-install/agent-config.yaml'\n"
        "    echo 'Pull secret:          ~/pull-secret.json'\n"
        "    echo 'openshift-install:    ~/openshift-install'\n"
        "    echo ''\n"
        "    echo 'To create agent ISO and install:'\n"
        "    echo '  cd ~/ocp-install'\n"
        "    echo '  ~/openshift-install agent create image --dir .'\n"
        "    echo '  # Serve ISO and boot nodes via BMC'\n"
        "    echo '  ~/openshift-install agent wait-for install-complete --dir . --log-level debug'\n"
        "    echo ''\n"
        "    echo ''\n"
        + (
            "    # Auto-run agent-based installer\n"
            "    INSTALL_START=$(date +%s)\n"
            '    echo "Install started at $(date)"\n'
            f"    BMC_PASS='{bmc_password}'\n"
            "    echo 'Creating agent ISO...'\n"
            "    cd /home/cloud-user/ocp-install\n"
            "    cp install-config.yaml install-config.yaml.bak\n"
            "    cp agent-config.yaml agent-config.yaml.bak\n"
            "    [ -d openshift ] && cp -a openshift openshift.bak\n"
            + _generate_ocp_mount_script(topology or {})
            + _generate_dns_manifests(topology or {}, base_domain)
            + _agent_create_image_cmd(
                "    ",
                "/home/cloud-user/openshift-install",
                "/home/cloud-user/create-image.log",
            )
            + _CLOUD_INIT_INDENT_NL
            + "    echo 'Agent ISO created. Serving via HTTP and booting nodes...'\n"
            + _serve_iso_cmd("    ", _OCP_INSTALL_DIR, 8080)
            + _CLOUD_INIT_INDENT_NL
            + _redfish_insert_media_cmd("    ", bmc_ips_str)
            + _CLOUD_INIT_INDENT_NL
            + _CLOUD_INIT_INDENT_NL
            + "    echo 'Waiting for cluster installation to complete...'\n"
            + _start_disk_write_eject_watch_cmd(
                "    ",
                bmc_ips_str,
                "/home/cloud-user/ocp-install/install.log",
            )
            + _wait_for_complete_cmd(
                "    ",
                "/home/cloud-user/openshift-install",
                _OCP_INSTALL_DIR,
                tee_path="/home/cloud-user/ocp-install/install.log",
            )
            + "    OCP_EXIT=${PIPESTATUS[0]}\n"
            + _stop_disk_write_eject_watch_cmd("    ")
            + "    INSTALL_END=$(date +%s)\n"
            + "    ELAPSED=$(( INSTALL_END - INSTALL_START ))\n"
            + "    echo ''\n"
            + _CLOUD_INIT_BANNER
            + "    if [ $OCP_EXIT -ne 0 ]; then\n"
            + '    echo "Install FAILED at $(date) (exit code $OCP_EXIT)"\n'
            + '    echo "Total time: $(( ELAPSED / 60 )) min $(( ELAPSED % 60 )) sec"\n'
            + _CLOUD_INIT_BANNER
            + "    kill $HTTP_PID 2>/dev/null\n"
            + "    exit 1\n"
            + "    fi\n"
            + '    echo "Install completed at $(date)"\n'
            + '    echo "Total time: $(( ELAPSED / 60 )) min $(( ELAPSED % 60 )) sec"\n'
            + _CLOUD_INIT_BANNER
            + "    # Eject agent ISO via Redfish virtual media\n"
            + "    echo 'Ejecting agent ISO from nodes...'\n"
            + _redfish_eject_media_cmd("    ", bmc_ips_str)
            + "    # Write static MOTD with cluster credentials\n"
            + "    KUBEADMIN_PW=$(cat /home/cloud-user/ocp-install/auth/kubeadmin-password)\n"
            + f"    printf '\\nOpenShift Console: https://console-openshift-console.apps.{cluster_name}.{base_domain}\\nUsername:          kubeadmin\\nPassword:          %s\\n\\n' \"$KUBEADMIN_PW\" | sudo tee /etc/motd >/dev/null\n"
            + "    # Trust the OCP CA so Firefox doesn't show cert warnings\n"
            + "    export KUBECONFIG=/home/cloud-user/ocp-install/auth/kubeconfig\n"
            + "    oc get secret -n openshift-ingress router-certs-default -o jsonpath='{.data.tls\\.crt}' 2>/dev/null | base64 -d | sudo tee /etc/pki/ca-trust/source/anchors/ocp-ingress.pem >/dev/null && sudo update-ca-trust\n"
            + _build_bastion_autologin_steps(cluster_name, base_domain)
            + "    # Cleanup: remove cached ISO, temp files, and pull secret from disk\n"
            + "    rm -f /home/cloud-user/pull-secret.json\n"
            + "    rm -rf /home/cloud-user/.cache/agent/ /tmp/http-server.log /tmp/cookies /tmp/*.zip /var/tmp/dnf-*\n"
            + "    dnf clean all 2>/dev/null\n"
            + "    # Kill the HTTP server used to serve the agent ISO\n"
            + "    kill $HTTP_PID 2>/dev/null\n"
            if auto_install
            else ""
        )
        + "    SCRIPTEOF\n"
        "    chown cloud-user:cloud-user /home/cloud-user/install-ocp.sh\n"
        "    chmod 755 /home/cloud-user/install-ocp.sh\n"
    )
