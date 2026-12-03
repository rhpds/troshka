import yaml

from app.services.ocp.agent_template import _build_install_config_legacy


def _minimal_topology():
    return {
        "nodes": [
            {
                "id": "vm1",
                "type": "vmNode",
                "data": {
                    "name": "cp0",
                    "tags": {"AnsibleGroup": "controllers"},
                    "bmcEnabled": True,
                    "bmcIp": "192.168.50.10",
                    "nics": [
                        {"id": "nic1", "mac": "52:54:00:aa:bb:cc", "ip": "10.0.0.10"}
                    ],
                    "diskControllers": [],
                },
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "net1",
                "type": "networkNode",
                "data": {
                    "subtype": "network",
                    "cidr": "10.0.0.0/24",
                    "networkType": "cluster",
                },
                "position": {"x": 0, "y": 0},
            },
        ],
        "edges": [],
    }


def test_build_install_config_with_pull_through():
    ptr = {
        "enabled": True,
        "url": "registry-quay.apps.example.com",
        "orgs": {
            "registry.redhat.io": "registry_redhat_io",
            "quay.io": "quay_io",
        },
    }
    ic = _build_install_config_legacy(
        _minimal_topology(),
        "ocp-sno",
        "sno",
        "sno.local",
        "10.0.0.10",
        "10.0.0.10",
        "password",
        '{"auths":{}}',
        "ssh-rsa AAAA",
        pull_through_registry=ptr,
    )
    parsed = yaml.safe_load(ic)
    assert "imageDigestSources" in parsed
    mirrors = parsed["imageDigestSources"]
    sources = [m["source"] for m in mirrors]
    assert "registry.redhat.io" in sources
    assert "quay.io" in sources
    rh = next(m for m in mirrors if m["source"] == "registry.redhat.io")
    assert "registry-quay.apps.example.com/registry_redhat_io" in rh["mirrors"]


def test_build_install_config_without_pull_through():
    ic = _build_install_config_legacy(
        _minimal_topology(),
        "ocp-sno",
        "sno",
        "sno.local",
        "10.0.0.10",
        "10.0.0.10",
        "password",
        '{"auths":{}}',
        "ssh-rsa AAAA",
    )
    assert "imageDigestSources" not in ic


def test_customize_cluster_stores_pull_through_itms_for_ops_pod():
    from app.services.ocp.agent_template import _customize_one_cluster

    topology = {
        "nodes": [],
        "clusters": [{"id": "source", "name": "source", "type": "sno"}],
    }
    cluster = topology["clusters"][0]
    ptr = {
        "enabled": True,
        "url": "registry-quay.apps.example.com",
        "orgs": {
            "registry.redhat.io": "registry_redhat_io",
            "quay.io": "quay_io",
        },
    }
    config = {"resolved": {"pull_through_registry": ptr}, "pull_secret_json": "{}"}
    _customize_one_cluster(topology, cluster, config, include_extras=False)
    itms = cluster["_generatedPullThroughItms"]
    assert "kind: ImageTagMirrorSet" in itms
    assert "registry-quay.apps.example.com/registry_redhat_io" in itms


def test_ops_pod_config_files_includes_pull_through_itms():
    from app.services.ocp.ops_pod_scaffold import ops_pod_config_files

    clusters = [
        {
            "id": "source",
            "_generatedInstallConfig": "apiVersion: v1\n",
            "_generatedAgentConfig": "apiVersion: v1\n",
            "_generatedPullThroughItms": (
                "apiVersion: config.openshift.io/v1\n" "kind: ImageTagMirrorSet\n"
            ),
        }
    ]
    files = ops_pod_config_files(clusters, "/workdir", "{}")
    assert "/workdir/source/.src/openshift/itms-pull-through.yaml" in files


def test_customize_cluster_opt_out_of_pull_through_registry():
    from app.services.ocp.agent_template import _customize_one_cluster

    topology = {
        "nodes": [],
        "clusters": [
            {
                "id": "ocp-a",
                "name": "ocp-a",
                "type": "sno",
                "usePullThroughRegistry": False,
            }
        ],
    }
    cluster = topology["clusters"][0]
    ptr = {
        "enabled": True,
        "url": "registry-quay.apps.example.com",
        "orgs": {"quay.io": "quay_io"},
    }
    config = {"resolved": {"pull_through_registry": ptr}, "pull_secret_json": "{}"}
    _customize_one_cluster(topology, cluster, config, include_extras=False)
    parsed = yaml.safe_load(cluster["_generatedInstallConfig"])
    assert "imageDigestSources" not in parsed
    assert "_generatedPullThroughItms" not in cluster


def test_bastion_cloud_init_pull_through_registry():
    """When pull_through_registry is enabled, bastion cloud-init should contain registries.conf.d config."""
    from app.services.ocp.agent_template import customize_topology
    from app.services.template_loader import (
        generate_topology_from_template,
        resolve_inline_template,
    )

    tmpl = {
        "template_name": "test-ptr",
        "install_method": "agent",
        "networks": {
            "cluster": {"cidr": "10.0.0.0/24", "dhcp": True, "domain": "test.local"},
            "bmc": {"cidr": "192.168.50.0/24", "type": "bmc"},
        },
        "ocp": {
            "cluster_name": "test",
            "base_domain": "test.local",
            "api_vip": "10.0.0.2",
            "ingress_vip": "10.0.0.3",
        },
        "pull_through_registry": {
            "enabled": True,
            "url": "registry-quay.apps.example.com",
            "orgs": {"registry.redhat.io": "registry_redhat_io", "quay.io": "quay_io"},
        },
        "vms": {
            "bastion": {
                "role": "bastion",
                "vcpus": 2,
                "ram_gb": 4,
                "os": "rhel9",
                "disks": [{"size_gb": 50}],
                "nics": [
                    {"network": "cluster", "ip": "10.0.0.50"},
                    {"network": "bmc", "ip": "192.168.50.50"},
                ],
            },
        },
    }
    resolved = resolve_inline_template(tmpl)
    topo = generate_topology_from_template(resolved)
    config = {
        "cluster_name": "test",
        "base_domain": "test.local",
        "ocp_version": "4.20",
        "common_password": "testpass",
        "pull_secret_json": '{"auths":{}}',
        "ssh_pub_key": "ssh-rsa AAAA",
        "auto_install_ocp": True,
        "install_via": "bastion",
        "resolved": resolved,
    }
    customize_topology(topo, "test-ptr", config)

    bastion = next(
        n for n in topo["nodes"] if n.get("data", {}).get("name") == "bastion"
    )
    user_data = bastion["data"].get("ciUserData", "")
    assert "registries.conf.d/rhdp-cache.conf" in user_data
    assert "registry-quay.apps.example.com/registry_redhat_io" in user_data
    assert "registry-quay.apps.example.com/quay_io" in user_data


def test_bastion_network_check_uses_tcp_not_icmp():
    """The install network-wait must not use ICMP ping (gateway egress may block
    icmp); it should test a TCP DNS reach to 8.8.8.8 instead."""
    from app.services.ocp.agent_template import customize_topology
    from app.services.template_loader import (
        generate_topology_from_template,
        resolve_inline_template,
    )

    tmpl = {
        "template_name": "test-net",
        "install_method": "agent",
        "networks": {
            "cluster": {"cidr": "10.0.0.0/24", "dhcp": True, "domain": "test.local"},
            "bmc": {"cidr": "192.168.50.0/24", "type": "bmc"},
        },
        "ocp": {
            "cluster_name": "test",
            "base_domain": "test.local",
            "api_vip": "10.0.0.2",
            "ingress_vip": "10.0.0.3",
        },
        "vms": {
            "bastion": {
                "role": "bastion",
                "vcpus": 2,
                "ram_gb": 4,
                "os": "rhel9",
                "disks": [{"size_gb": 50}],
                "nics": [
                    {"network": "cluster", "ip": "10.0.0.50"},
                    {"network": "bmc", "ip": "192.168.50.50"},
                ],
            },
        },
    }
    resolved = resolve_inline_template(tmpl)
    topo = generate_topology_from_template(resolved)
    customize_topology(
        topo,
        "test-net",
        {
            "cluster_name": "test",
            "base_domain": "test.local",
            "ocp_version": "4.20",
            "common_password": "testpass",
            "auto_install_ocp": True,
            "install_via": "bastion",
            "resolved": resolved,
        },
    )
    bastion = next(
        n for n in topo["nodes"] if n.get("data", {}).get("name") == "bastion"
    )
    user_data = bastion["data"].get("ciUserData", "")
    assert "ping -c1 -W2 8.8.8.8" not in user_data
    assert "/dev/tcp/8.8.8.8/53" in user_data


def test_build_install_script_uses_selenium_autologin_not_nss():
    from app.services.ocp.agent_template import _build_install_script

    script = _build_install_script(
        "4.22",
        auto_install=True,
        bmc_password="pass",
        bmc_ips_str="192.168.100.10",
        cluster_name="ocp",
        base_domain="ocp.local",
    )
    assert "PK11SDR_Encrypt" not in script
    assert "PWSAVEEOF" not in script
    assert "geckodriver" in script
    assert "ocp-autologin.py" in script
    assert "console-openshift-console.apps.ocp.ocp.local" in script


def test_serve_iso_waits_for_http_server_ready():
    """Serve must not hand ISO_URL to Redfish before python -m http.server binds.

    Rebuild often finds the BMC already ready, so the old single-shot curl raced
    server startup and failed with a false 'ISO not reachable'.
    """
    from app.services.ocp.agent_template import _serve_iso_cmd

    cmd = _serve_iso_cmd("  ", "/workdir/ocp", 8080, serving_ip="192.168.100.50")
    assert "waiting for ISO HTTP server" in cmd
    assert "ISO HTTP server ready" in cmd
    assert 'kill -0 "$HTTP_PID"' in cmd


def test_redfish_insert_media_retries_bmc_readiness():
    """A not-yet-ready BMC must not crash the set -e subshell on the first node.

    The SYS_ID fetch (curl|python3) is unguarded, so under set -e/pipefail a
    single unreachable BMC in a multi-node loop killed the whole install. It now
    retries until the BMC answers and skips (continue) a BMC that never does.
    """
    from app.services.ocp.agent_template import _redfish_insert_media_cmd

    cmd = _redfish_insert_media_cmd("  ", "192.168.100.10 192.168.100.11")
    # Bounded readiness retry around the SYS_ID fetch.
    assert "for _try in $(seq 1" in cmd
    # set -e safe: the failing pipeline is guarded by && (not the last command in
    # the list), so its non-zero status does not abort the subshell.
    assert "SYS_ID=$(curl" in cmd
    assert '&& [ -n "$SYS_ID" ] && break' in cmd
    # Timeouts so a wedged BMC cannot stall a retry forever.
    assert "--connect-timeout 5" in cmd
    assert "--max-time 15" in cmd
    # InsertMedia must wait for sushy to fetch the full agent ISO (~1.4GB).
    assert "--max-time 900" in cmd
    assert "agent ISO not reachable" in cmd
    # InsertMedia alone leaves BootSourceOverride on Hdd — force Cd before Reset.
    assert "BootSourceOverrideTarget" in cmd
    assert '"Cd"' in cmd or '\\"Cd\\"' in cmd
    # Continuous is required so ForceRestart actually hits the agent ISO (Once can
    # clear on Reset). Must be paired with early eject at disk-write 100%.
    assert "Continuous" in cmd
    # A BMC that never becomes ready is skipped, not fatal.
    assert "continue" in cmd
    # The BootSourceOverride PATCH blocks on the operator's boot command (60s
    # server-side wait), so it needs its own long timeout: the shared 15s one
    # aborted the whole multi-node install after the first BMC.
    assert "--max-time 240" in cmd
    assert "for _boot_try in $(seq 1 3)" in cmd
    # curl 22 (HTTP error, e.g. a rejected boot command) must fail fast.
    assert '"22"' in cmd
    # One node's failure is recorded and the loop continues; the cluster fails
    # afterwards with a named reason instead of a bare "install failed".
    assert 'BOOT_FAILED="$BOOT_FAILED $BMC_IP"' in cmd
    assert "boot from ISO failed on nodes:" in cmd


def test_redfish_eject_clears_continuous_cd_override():
    """Eject must disable Continuous Cd — override survives EjectMedia alone.

    sushy rejects Disabled without BootSourceOverrideTarget (HTTP 400).
    """
    from app.services.ocp.agent_template import _redfish_eject_media_cmd

    cmd = _redfish_eject_media_cmd("  ", "192.168.100.10")
    assert "BootSourceOverrideEnabled" in cmd
    assert "Disabled" in cmd
    assert "Hdd" in cmd
    assert cmd.index("Disabled") < cmd.index("VirtualMedia.EjectMedia")


def test_disk_write_watch_libvirt_ejects_and_force_restarts():
    """troshkad/libvirt: eject + ForceRestart at disk-write 100% (ae766856)."""
    from app.services.ocp.agent_template import (
        _start_disk_write_eject_watch_cmd,
        _stop_disk_write_eject_watch_cmd,
    )

    start = _start_disk_write_eject_watch_cmd(
        "  ", "192.168.100.10", "/workdir/ocp/install.log", early_eject=True
    )
    assert "Writing image to disk: 100%" in start
    assert "_DISK_EJECT_WATCH_PID" in start
    assert "clearing Continuous Cd" in start
    assert "VirtualMedia.EjectMedia" in start
    assert 'ResetType\\": \\"ForceRestart' in start
    stop = _stop_disk_write_eject_watch_cmd("  ")
    assert "kill $_DISK_EJECT_WATCH_PID" in stop


def test_disk_write_watch_kubevirt_leaves_media_alone():
    """KubeVirt BMC: no Redfish at 100% (eject/boot would delete the live VMI)."""
    from app.services.ocp.agent_template import (
        _start_disk_write_eject_watch_cmd,
        _stop_disk_write_eject_watch_cmd,
    )

    start = _start_disk_write_eject_watch_cmd(
        "  ", "192.168.100.10", "/workdir/ocp/install.log", early_eject=False
    )
    assert "leaving BMC media alone" in start
    assert "VirtualMedia.EjectMedia" not in start
    assert "ResetType" not in start
    stop = _stop_disk_write_eject_watch_cmd("  ")
    assert "kill $_DISK_EJECT_WATCH_PID" in stop


def test_install_complete_eject_does_not_force_restart():
    """Final safety-net eject must not destroy+create mid-bootstrap."""
    from app.services.ocp.agent_template import _redfish_eject_media_cmd

    cmd = _redfish_eject_media_cmd("  ", "192.168.100.10")
    assert "VirtualMedia.EjectMedia" in cmd
    assert "ForceRestart" not in cmd


def test_redfish_insert_media_polls_inserted_after_post_flake():
    """InsertMedia curl timeout must not abort before VirtualMedia is Inserted.

    Dedicated CI saw the ops runner die mid-InsertMedia while sushy still
    attached the ISO — wait-for never started even though the node booted.
    POST failures are non-fatal; we poll Inserted with a hard deadline, then
    ForceRestart only once media is confirmed (or exit 1 if never Inserted).
    """
    from app.services.ocp.agent_template import _redfish_insert_media_cmd

    cmd = _redfish_insert_media_cmd("  ", "192.168.100.11")
    # POST curl non-zero must not kill the set -e subshell (capture rc, not || true).
    assert "_ins_rc" in cmd
    assert "set +e" in cmd
    # Poll loop with heartbeat + deadline fail-fast.
    assert "waiting for VirtualMedia Inserted" in cmd
    assert "sleep 15" in cmd
    assert "_ins_deadline" in cmd
    assert "VirtualMedia not Inserted" in cmd
    assert "exit 1" in cmd
    # Still ForceRestart only after Inserted confirmed (Reset after poll).
    assert cmd.index("waiting for VirtualMedia Inserted") < cmd.index(
        "ComputerSystem.Reset"
    )


def test_redfish_eject_media_retries_and_is_set_e_safe():
    """Eject MUST happen (a stuck ISO risks a node re-booting from media), so a
    transiently-unreachable BMC is retried, not skipped. The retry is also set -e
    safe (guarded && list) so it never aborts the subshell before the completion
    breadcrumb/sentinel — which previously made the pod exit 1, restart, and race
    the monitor's cred harvest + cluster-terminal kubeconfig injection (a 3+2's 5
    BMCs made this likely). curl timeouts keep each attempt bounded so the loop
    can reach the WARNING / install-complete breadcrumb.
    """
    from app.services.ocp.agent_template import _redfish_eject_media_cmd

    cmd = _redfish_eject_media_cmd("  ", "192.168.100.10 192.168.100.11")
    assert "for _try in $(seq 1" in cmd  # bounded readiness retry
    assert '&& [ -n "$SYS_ID" ] && break' in cmd  # set -e safe retry
    assert "--connect-timeout 5" in cmd
    assert "--max-time 15" in cmd
    assert "VirtualMedia.EjectMedia" in cmd
    assert "BMC $BMC_IP not ready yet" in cmd
    assert "Disabled" in cmd


def test_openshift_install_log_awk_notes_post_disk_write_pause():
    """After Writing image to disk: 100% the node reboots; log goes quiet.

    Emit a one-shot Troshka breadcrumb so operators don't treat the pause as a hang.
    """
    from app.services.ocp.agent_template import _openshift_install_log_awk_pipe

    awk = _openshift_install_log_awk_pipe()
    assert "Writing image to disk: 100%" in awk
    assert "Disk image written" in awk
    assert "reboot" in awk.lower()


def test_build_install_script_golden():
    """Full-output snapshot of the bastion agent-based installer.

    The Redfish/serve/wait-for/create-image command strings are now shared with
    the ops-pod runner (`ops_pod_install`) via helpers in `agent_template`. This
    golden guards the BASTION side: a future edit to any shared helper that would
    change the bastion's generated script must update the golden deliberately
    (regenerate `tests/golden/ocp_bastion_install_script.txt`), not slip through.
    """
    from pathlib import Path

    from app.services.ocp.agent_template import _build_install_script

    script = _build_install_script(
        "4.20",
        auto_install=True,
        bmc_password="pw",
        bmc_ips_str="192.168.100.10 192.168.100.11",
        cluster_name="ocp",
        base_domain="ocp.local",
    )
    golden = Path(__file__).parent / "golden" / "ocp_bastion_install_script.txt"
    assert script == golden.read_text()


def test_filter_install_log_noise_drops_assisted_service_poll_spam():
    from app.services.ocp.ops_pod_install import filter_install_log_noise

    raw = (
        "[13:29:57] level=info msg=Host: ocp-cp-0, reached installation stage Writing image to disk: 100%\n"
        "[13:33:45] level=info msg=Unable to retrieve cluster metadata from Agent Rest API: "
        "[GET /v2/clusters/{cluster_id}][404] v2GetClusterNotFound\n"
        "[13:33:47] level=debug msg=Agent Rest API never initialized. Bootstrap Kube API never initialized\n"
        "[13:33:49] level=info msg=Cluster installation in progress\n"
    )
    filtered = filter_install_log_noise(raw)
    assert "v2GetClusterNotFound" not in filtered
    assert "Unable to retrieve cluster metadata" not in filtered
    assert "Agent Rest API never initialized" not in filtered
    assert "Writing image to disk: 100%" in filtered
    assert "Cluster installation in progress" in filtered


def test_agent_config_pins_root_device_to_boot_disk():
    """agent-config rootDeviceHints targets the boot disk so RHCOS installs
    there (not a non-boot disk the installer might otherwise pick)."""
    from app.services.ocp.agent_template import _build_agent_config

    topo = {
        "nodes": [
            {
                "id": "vm1",
                "type": "vmNode",
                "data": {
                    "name": "cp0",
                    "tags": {"AnsibleGroup": "controllers"},
                    "bmcEnabled": True,
                    "bmcIp": "192.168.50.10",
                    "bootDevices": ["os-disk"],
                    "nics": [
                        {"id": "nic1", "mac": "52:54:00:aa:bb:cc", "ip": "10.0.0.10"}
                    ],
                    "diskControllers": [
                        {"id": "dp-c0", "bus": "virtio", "name": "disk0"},
                        {"id": "dp-c1", "bus": "virtio", "name": "disk1"},
                    ],
                },
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "empty-disk",
                "type": "storageNode",
                "data": {"id": "empty-disk", "format": "qcow2", "size": 120},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "os-disk",
                "type": "storageNode",
                "data": {"id": "os-disk", "format": "qcow2", "size": 100},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "net1",
                "type": "networkNode",
                "data": {
                    "subtype": "network",
                    "cidr": "10.0.0.0/24",
                    "networkType": "cluster",
                },
                "position": {"x": 0, "y": 0},
            },
        ],
        # Edge order lists the empty disk first; boot order picks os-disk.
        "edges": [
            {"source": "vm1", "target": "empty-disk", "sourceHandle": "dp-dp-c0-left"},
            {"source": "vm1", "target": "os-disk", "sourceHandle": "dp-dp-c1-left"},
        ],
    }
    cluster = {"name": "ocp", "baseDomain": "ocp.local"}
    members = [n for n in topo["nodes"] if n.get("type") == "vmNode"]
    ac = yaml.safe_load(_build_agent_config(cluster, members, topo))
    assert ac["hosts"][0]["rootDeviceHints"]["deviceName"] == "/dev/vda"
    # Gateway chronyd (.1) first — public NTP is often unreachable in nested labs.
    assert ac["additionalNTPSources"][0] == "10.0.0.1"
    assert "pool.ntp.org" in ac["additionalNTPSources"]


def test_attach_bastion_iso_skips_when_template_already_has_iso():
    """Bastion Builder (and similar) declare isos: in YAML — do not add a second DVD."""
    from app.services.ocp.agent_template import _attach_bastion_iso

    topology = {
        "nodes": [
            {
                "id": "bastion",
                "type": "vmNode",
                "position": {"x": 100, "y": 100},
                "data": {
                    "name": "bastion",
                    "diskControllers": [
                        {"id": "dp-disk0", "name": "disk0", "bus": "virtio"},
                        {"id": "dp-cdrom0", "name": "cdrom0", "bus": "sata"},
                    ],
                },
            },
            {
                "id": "dvd",
                "type": "storageNode",
                "position": {"x": 0, "y": 0},
                "data": {
                    "name": "dvd",
                    "label": "dvd",
                    "format": "iso",
                    "libraryItemName": "RHEL 10.2 Binary DVD",
                },
            },
        ],
        "edges": [
            {
                "id": "e-dvd",
                "source": "dvd",
                "target": "bastion",
                "targetHandle": "dp-dp-cdrom0-left",
            }
        ],
    }
    bastion_iso = {
        "id": "lib-iso-1",
        "name": "RHEL 10.2 Binary DVD",
        "size_bytes": 10 * 1024**3,
    }
    _attach_bastion_iso(topology, bastion_iso)
    iso_nodes = [
        n
        for n in topology["nodes"]
        if n.get("type") == "storageNode" and n.get("data", {}).get("format") == "iso"
    ]
    assert len(iso_nodes) == 1
    assert iso_nodes[0]["data"]["name"] == "dvd"
    # Must not append a second cdrom controller either.
    bastion = next(n for n in topology["nodes"] if n["id"] == "bastion")
    cdroms = [
        dc
        for dc in bastion["data"]["diskControllers"]
        if str(dc.get("name", "")).startswith("cdrom")
    ]
    assert len(cdroms) == 1


def test_attach_bastion_iso_adds_when_missing():
    """OCP templates without a declared DVD still get the default bastion ISO."""
    from app.services.ocp.agent_template import _attach_bastion_iso

    topology = {
        "nodes": [
            {
                "id": "bastion",
                "type": "vmNode",
                "position": {"x": 100, "y": 100},
                "data": {
                    "name": "bastion",
                    "diskControllers": [
                        {"id": "dp-disk0", "name": "disk0", "bus": "virtio"},
                    ],
                },
            },
        ],
        "edges": [],
    }
    bastion_iso = {
        "id": "lib-iso-1",
        "name": "RHEL 10.2 Binary DVD",
        "size_bytes": 10 * 1024**3,
    }
    _attach_bastion_iso(topology, bastion_iso)
    iso_nodes = [
        n
        for n in topology["nodes"]
        if n.get("type") == "storageNode" and n.get("data", {}).get("format") == "iso"
    ]
    assert len(iso_nodes) == 1
    assert iso_nodes[0]["data"]["name"] == "rhel-dvd"
