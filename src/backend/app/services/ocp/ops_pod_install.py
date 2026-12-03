"""Per-cluster ops-pod install-runner script generator (Plan 4, Task 5).

The in-cluster *ops pod* replaces the bastion for bastionless / multi-cluster OCP
installs. This module generates the bash script the pod runs: it reproduces the
bastion's exact OpenShift agent-based install steps — download the client tools,
``openshift-install agent create image``, serve the ISO over HTTP, drive each
node's BMC over Redfish (InsertMedia + ForceRestart), ``agent wait-for
install-complete``, then eject — but once *per cluster*, in parallel, each block
consuming the per-cluster ``install-config``/``agent-config`` already materialised
into ``<workdir>/<clusterId>/`` by the pod-create runner (Task 4).

``agent create image`` runs **in parallel per cluster** with an isolated
``XDG_CACHE_HOME`` under each cluster workdir (``<workdir>/<clusterId>/.cache``).
A shared ``~/.cache/agent/files_cache`` is not concurrent-safe (parallel runs
race and fail with missing ``agent-tui``); per-cluster caches avoid that without
serializing ISO builds. Boot / wait-for / eject already run in parallel.

The Redfish/serve/wait-for/create-image command strings are shared with the
bastion installer (:mod:`app.services.ocp.agent_template`) so behavior stays one
source of truth. Everything here is pure string generation and unit-testable via
the produced script text; actual execution is a live-environment concern.
"""

from __future__ import annotations

import ipaddress
import re
import shlex

# Assisted-service poll noise from ``agent wait-for`` (every ~2s while API
# state is missing). Harmless at info level but drowns real install progress.
_INSTALL_LOG_NOISE_RE = re.compile(
    r"v2GetClusterNotFound|"
    r"Unable to retrieve cluster metadata from Agent Rest API|"
    r"Agent Rest API never initialized\. Bootstrap Kube API never initialized"
)


def filter_install_log_noise(text: str) -> str:
    """Drop repetitive assisted-service poll lines from install log text."""
    if not text:
        return text
    return "\n".join(
        line for line in text.splitlines() if not _INSTALL_LOG_NOISE_RE.search(line)
    )


from app.services.ocp.agent_template import (
    _agent_create_image_cmd,
    _cluster_members_for,
    _node_role,
    _redfish_eject_media_cmd,
    _redfish_insert_media_cmd,
    _serve_iso_cmd,
    _start_disk_write_eject_watch_cmd,
    _stop_disk_write_eject_watch_cmd,
    _wait_for_complete_cmd,
    install_member_nodes,
)

# Base HTTP port for serving each cluster's agent ISO; incremented per cluster so
# parallel installs never collide on the same listen port.
_BASE_ISO_PORT = 8080

# ── Task 7: per-cluster install-progress state machine ─────────────────────
#
# The install-runner script (:func:`build_ops_pod_install_script`) writes a
# per-cluster ``<workdir>/<clusterId>/install.log``. The live monitor
# (``deploy_service._monitor_ops_pod_install``) tails those logs — that timing /
# exec loop is a live-environment concern — but the parsing of a cluster's log
# text into an install *phase*, and the aggregation of per-cluster phases into an
# overall status + done/failed decision, is PURE and unit-tested here.

# Ordered install phases (ranked). ``failed``/``cancelled`` are terminal and sit
# outside the linear rank.
PHASE_CREATING_IMAGE = "creating-image"
PHASE_BOOTING = "booting"
PHASE_WAITING = "waiting"
PHASE_COMPLETE = "complete"
PHASE_FAILED = "failed"
PHASE_CANCELLED = "cancelled"

_PHASE_RANK = {
    PHASE_CREATING_IMAGE: 0,
    PHASE_BOOTING: 1,
    PHASE_WAITING: 2,
    PHASE_COMPLETE: 3,
}
_RANK_TO_PHASE = {rank: phase for phase, rank in _PHASE_RANK.items()}

# Any exact phase string is passed through as-is (the caller may supply an
# authoritative status — e.g. the troshkad job failed → "failed").
_KNOWN_PHASES = set(_PHASE_RANK) | {PHASE_FAILED}

# Troshka breadcrumb only — NOT openshift-install's ``msg=Install complete!``,
# which fires before ISO eject / cred harvest / deferred worker join.
_TROSHKA_INSTALL_COMPLETE_RE = re.compile(
    r"\[[^\]]+\] install (?:already )?complete", re.IGNORECASE
)

# Log markers → phase, scanned furthest-progressed first (see the install
# script's per-cluster ``echo`` breadcrumbs). Complete is handled via
# ``_TROSHKA_INSTALL_COMPLETE_RE`` above (not a bare "install complete" match).
_LOG_MARKERS = (
    ("Waiting for cluster installation to complete", PHASE_WAITING),
    ("Agent ISO created", PHASE_BOOTING),
    ("booting nodes", PHASE_BOOTING),
    ("starting agent-based install", PHASE_CREATING_IMAGE),
)

# Fatal-failure markers (only consulted when the log has NOT reached "complete").
_WORKER_JOIN_TIMED_OUT = "worker join timed out"
_NODE_IMAGE_CREATE_FAILED = "node-image create failed"
_ERROR_CANNOT_CREATE_POD = "error: cannot create pod"
_FAILURE_MARKERS = (
    "level=fatal",
    "level=error msg=bootstrap failed",
    "bootstrap process timed out",
    "install-complete command failed",
    "installation failed",
    "failed to wait for install",
    "recert failed",  # recert-mode block's fail-closed exit (kubeconfig/gate)
    _WORKER_JOIN_TIMED_OUT,
    "worker convergence timed out",
    _NODE_IMAGE_CREATE_FAILED,
    _ERROR_CANNOT_CREATE_POD,
    # Worker-join ImagePolicy admission failure. Must stay specific: a bare
    # "imagepolicy" substring-matches the benign installer bootstrap line
    # "Could not update clusterimagepolicy ..." and false-fails healthy installs.
    'imagepolicy" failed to complete mutation',
    "no iso for",
    "api not ready for worker join",
    "scc uid range not available for worker join",
    # Troshka serve/boot hard failures (ops-pod/bastion). Without these the
    # monitor stays on "booting" forever while the pod holds after exit 1 —
    # project looks Ready/monitoring instead of Error.
    # Keep these specific: "ISO HTTP server ready" must NOT match.
    "agent iso not reachable",
    "exited before becoming ready",
    "iso not reachable at",
    # Boot-from-ISO stage (per-BMC). Without these the aggregate only sees the
    # wrapper's generic "] install failed" breadcrumb.
    "boot override rejected",
    "boot override failed",
    "boot from iso failed",
    "] install failed",
)


def _worker_join_active(lowered: str) -> bool:
    return (
        ("joining" in lowered and "deferred worker" in lowered)
        or "node-image create for" in lowered
        or "node iso url:" in lowered
        or "net-booting worker" in lowered
        or "net-booted worker" in lowered
        or "worker joined (iso ejected)" in lowered
        or "waiting for worker" in lowered
        or "joining workers in parallel" in lowered
        or "worker nodes ready:" in lowered
        or ("waiting for" in lowered and "worker node" in lowered)
        or "waiting for api before worker join" in lowered
        or "deferred workers ready:" in lowered
    )


def _worker_join_phase(lowered: str) -> str:
    if _ERROR_CANNOT_CREATE_POD in lowered or _WORKER_JOIN_TIMED_OUT in lowered:
        return PHASE_FAILED
    if _NODE_IMAGE_CREATE_FAILED in lowered and "retrying in" in lowered:
        return PHASE_WAITING
    return PHASE_WAITING


def _is_retryable_node_image_failure(lowered: str) -> bool:
    # Retry breadcrumbs are not terminal — only the final exit-1 line is.
    return (
        _NODE_IMAGE_CREATE_FAILED in lowered
        and "retrying in" in lowered
        and _ERROR_CANNOT_CREATE_POD not in lowered
        and _WORKER_JOIN_TIMED_OUT not in lowered
    )


def _phase_from_markers(lowered: str) -> str | None:
    for marker, phase in _LOG_MARKERS:
        if marker.lower() in lowered:
            return phase
    return None


def _phase_from_input(value: str) -> str:
    """Map one cluster's raw log text (or an exact phase string) to a phase.

    Priority: an exact known-phase string passes through; otherwise Troshka's
    ``[<cluster>] install complete`` breadcrumb (not openshift-install's
    ``Install complete!``) wins, then a fatal-failure marker, then the
    furthest-progressed log marker; default ``creating-image`` (started but no
    breadcrumb yet).
    """
    text = value or ""
    if text in _KNOWN_PHASES:
        return text
    lowered = text.lower()
    if "deferred workers converged" in lowered:
        return PHASE_COMPLETE
    if "deferred workers joined" in lowered:
        return PHASE_WAITING
    if _worker_join_active(lowered):
        return _worker_join_phase(lowered)
    # Troshka post-eject breadcrumb only — bare "Install complete!" is the
    # installer finishing wait-for, before eject / harvest / worker join.
    if _TROSHKA_INSTALL_COMPLETE_RE.search(text):
        return PHASE_COMPLETE
    if "msg=install complete" in lowered or "ejecting agent iso" in lowered:
        return PHASE_WAITING
    if any(marker in lowered for marker in _FAILURE_MARKERS):
        if not _is_retryable_node_image_failure(lowered):
            return PHASE_FAILED
    return _phase_from_markers(lowered) or PHASE_CREATING_IMAGE


def _cluster_has_harvested_creds(deployed: dict, cluster_key: str) -> bool:
    for node in deployed.get("nodes") or []:
        if node.get("type") != "vmNode":
            continue
        data = node.get("data") or {}
        if data.get("clusterId") != cluster_key:
            continue
        if data.get("ocpKubeconfig") or data.get("ocpKubeadminPassword"):
            return True
    return False


def cluster_needs_post_boot_restart(
    project, topology: dict, cluster_key: str, log_text: str | None
) -> bool:
    """True when a restart must wipe boot disks before re-installing.

    The install log alone is unreliable after cache clears or failed restarts;
    harvested creds or a prior install-complete marker also imply post-boot.
    """
    if log_text:
        lowered = log_text.lower()
        if "post-boot restart" in lowered or "wiped boot disk" in lowered:
            return True
    if cluster_install_post_boot(log_text):
        return True
    if cluster_install_complete_in_log(log_text, cluster_key):
        return True
    if has_control_plane_usable_marker(log_text, cluster_key):
        return True
    deployed = project.deployed_topology or topology or {}
    return _cluster_has_harvested_creds(deployed, cluster_key)


def _aggregate_in_progress(clusters: dict[str, str]) -> str:
    """Overall phase while still in progress: the least-advanced *running* cluster.

    Terminal siblings (``complete``/``failed``) are independent — they must not
    pull the aggregate backward to ``creating-image`` (failed has no rank).
    """
    if not clusters:
        return PHASE_CREATING_IMAGE
    in_flight = [
        phase
        for phase in clusters.values()
        if phase not in (PHASE_COMPLETE, PHASE_FAILED)
    ]
    if not in_flight:
        return PHASE_COMPLETE
    min_rank = min(_PHASE_RANK.get(phase, 0) for phase in in_flight)
    return _RANK_TO_PHASE[min_rank]


def install_failure_detail(log: str) -> str:
    """Summarize confirmed failures without exposing raw log credentials."""
    reasons = (
        (
            ("pullsecret: invalid", "pullsecret: required"),
            "OCP pull secret is missing or invalid",
        ),
        (("unauthorized", "authentication required"), "Registry authentication failed"),
        # Boot-from-ISO failures happen before openshift-install ever runs. They
        # used to collapse into "Installer reported an error; see install logs"
        # and sent people hunting installer logs for a BMC/authorization problem.
        (
            ("origin_checkpoint_pending", "origin checkpoint pending"),
            "Node boot blocked by a pending origin checkpoint",
        ),
        (
            ("boot override rejected", "boot override failed", "boot from iso failed"),
            "Virtual BMC refused the boot-from-ISO override",
        ),
        (
            ("virtualmedia not inserted", "media source unavailable"),
            "Agent ISO virtual media could not be served",
        ),
        (("bootstrap failed",), "Cluster bootstrap failed"),
        (("context deadline exceeded", "timed out"), "Installation timed out"),
        (
            ("agent iso not reachable", "iso not reachable at"),
            "Installation ISO could not be reached",
        ),
    )
    # Prefer the most recent specific failure, not earlier retry diagnostics.
    for line in reversed(log.lower().splitlines()):
        for markers, reason in reasons:
            if any(marker in line for marker in markers):
                return f"OpenShift Install Failed: {reason}"
    return "OpenShift Install Failed: Installer reported an error; see install logs"


def ops_pod_install_progress(
    per_cluster_log_or_status: dict[str, str], cancelled: bool = False
) -> dict:
    """Pure state machine: per-cluster log/status → aggregate install progress.

    Args:
        per_cluster_log_or_status: ``{clusterId: install.log text OR exact phase}``.
        cancelled: whether a cancel signal has fired for this project.

    Returns ``{clusters: {id: phase}, overall: phase, done: bool, failed: [...]}``.
    Decision precedence: cancelled → failed (any) → complete (all) → in-progress.
    ``done`` is True for the three terminal overalls (cancelled/failed/complete).
    """
    clusters = {
        cid: _phase_from_input(value)
        for cid, value in per_cluster_log_or_status.items()
    }
    failed = sorted(cid for cid, phase in clusters.items() if phase == PHASE_FAILED)
    terminal = {PHASE_COMPLETE, PHASE_FAILED}

    if cancelled:
        overall, done = PHASE_CANCELLED, True
    elif clusters and all(phase in terminal for phase in clusters.values()):
        # Each cluster is independent — wait until ALL are terminal, then
        # aggregate without letting one failure poison a sibling that succeeded.
        done = True
        if all(phase == PHASE_COMPLETE for phase in clusters.values()):
            overall = PHASE_COMPLETE
        else:
            # Mixed complete+failed is NOT overall success — the monitor must not
            # reap the ops pod (which would strand a sibling still converging).
            overall = PHASE_FAILED
    else:
        overall, done = _aggregate_in_progress(clusters), False

    return {"clusters": clusters, "overall": overall, "done": done, "failed": failed}


def cluster_phase_to_ocp_status(phase: str) -> str | None:
    """Map an ops-pod install phase to the per-cluster ``ocpInstallStatus`` vocab."""
    if phase == PHASE_COMPLETE:
        return "ready"
    if phase in (PHASE_FAILED, PHASE_CANCELLED):
        return "error"
    if phase in _PHASE_RANK:
        return "monitoring"
    return None


def inject_dead_pod_failures(
    per_cluster_log_or_status: dict[str, str], pod_running: bool
) -> dict[str, str]:
    """Pure: force non-terminal clusters to ``failed`` when the ops pod is dead.

    If the ops pod/container is no longer running (``pod_running`` False), any
    cluster whose log/status is NOT already terminal (``complete``/``failed``)
    can never finish, so it is replaced with the exact ``"failed"`` phase. This
    feeds the state machine a terminal signal — a crashed install reports
    ``failed`` immediately instead of spinning to the install timeout. When the
    pod is still running the mapping is returned unchanged; terminal clusters are
    always preserved (a cluster that already completed is never clobbered).

    Multi-cluster installs are independent: once a cluster reaches ``waiting``
    (openshift-install wait-for / operator convergence), progress continues on the
    nodes even if the ops pod restarts or is briefly absent. Do not false-fail a
    waiting sibling while another cluster may still be installing.
    """
    if pod_running:
        return per_cluster_log_or_status
    multi_cluster = len(per_cluster_log_or_status) > 1
    result: dict[str, str] = {}
    for cid, value in per_cluster_log_or_status.items():
        phase = _phase_from_input(value)
        if phase in (PHASE_COMPLETE, PHASE_FAILED):
            result[cid] = value
        elif multi_cluster and phase == PHASE_WAITING:
            result[cid] = value
        else:
            result[cid] = PHASE_FAILED
    return result


def ops_pod_progress_items(progress: dict) -> list[str]:
    """Render a progress dict's per-cluster phases as sorted ``"id: phase"`` lines
    (the item list the deploy-progress UI shows)."""
    clusters = progress.get("clusters", {})
    return [f"{cid}: {clusters[cid]}" for cid in sorted(clusters)]


# Log markers that mean nodes have booted from the agent ISO — restart must eject
# BMC media, stop VMs, and wipe boot disks before re-installing.
_POST_BOOT_MARKERS = (
    "serving via http",
    "insertmedia",
    "forcerestart",
    "waiting for cluster install",
    "reached installation stage",
    "to installing",
    "preparing-for-installation",
    "preparing-successful",
    "writing image to disk",
    "waiting for bootkube",
    "bootstrap kube api initialized",
)


def cluster_install_complete_in_log(log_text: str | None, cluster_id: str) -> bool:
    """True when the ops-pod log shows agent install finished for this cluster.

    For SNO + deferred workers this fires before worker join — kubeconfig is
    available and should be harvested for the cluster terminal immediately.
    """
    if not log_text:
        return False
    return f"[{cluster_id}] install complete" in log_text


def cluster_install_post_boot(log_text: str | None) -> bool:
    """True when the install log shows agent ISO net-boot / node install started."""
    if not log_text:
        return False
    lowered = log_text.lower()
    return any(marker in lowered for marker in _POST_BOOT_MARKERS)


def install_stuck_reinitializing(log_text: str | None) -> bool:
    """True when openshift-install wait-for is looping without making install progress."""
    if not log_text:
        return False
    lowered = log_text.lower()
    if "waiting for cluster installation to complete" not in lowered:
        return False
    # Match the UI stuck heuristic: early init-wait lines are normal during node install.
    return lowered.count("waiting for cluster install to initialize") >= 15


def has_deferred_workers_joined_marker(log_text: str | None, cluster_id: str) -> bool:
    """True when deferred workers finished joining (or were already joined).

    Matches the ops-pod breadcrumbs emitted by
    :func:`build_join_deferred_workers_cmd` so the install monitor can flip
    ``powerOnAtDeploy`` on those VMs for pattern capture.
    """
    if not log_text:
        return False
    return (
        f"[{cluster_id}] deferred workers converged" in log_text
        or f"[{cluster_id}] deferred workers already joined" in log_text
    )


def has_control_plane_usable_marker(log_text: str | None, cluster_id: str) -> bool:
    """Pure: True if the log contains the control-plane-usable marker for this cluster.

    The recert script emits ``[<clusterId>] control-plane-usable`` when the minimal
    control-plane-usable milestone is reached (kube-apiserver + authentication
    available, no degraded operators). This parser detects that one-time marker.
    """
    if not log_text:
        return False
    marker = f"[{cluster_id}] control-plane-usable"
    return marker.lower() in log_text.lower()


def _cluster_key(cluster: dict) -> str:
    """Workdir-relative key for a cluster (id, else name), matching the scaffold."""
    return str(cluster.get("id") or cluster.get("name") or "cluster")


def _bmc_password_from_topology(topology: dict) -> str:
    """Read the BMC password from the topology's BMC network node (else '')."""
    for tnode in topology.get("nodes", []):
        td = tnode.get("data", {})
        if td.get("networkType") == "bmc" and td.get("bmcPassword"):
            return str(td["bmcPassword"])
    return ""


def bmc_for_cluster(topology: dict, cluster: dict) -> tuple[list[str], str]:
    """Collect ``(bmc_ips, bmc_password)`` scoped to one cluster's members.

    Mirrors :func:`agent_template._collect_bmc_ips_and_password` but restricts
    the BMC IPs to the given cluster's member VM nodes (via
    :func:`agent_template._cluster_member_nodes`), so a multi-cluster topology
    never leaks one cluster's BMCs into another's Redfish loop. The password is
    read from the topology's BMC network node (shared across clusters).
    """
    members = install_member_nodes(
        cluster, _cluster_members_for(topology, cluster), topology
    )
    bmc_ips: list[str] = []
    for node in members:
        td = node.get("data", {})
        if (
            td.get("bmcEnabled")
            and td.get("bmcIp")
            and _node_role(node) in ("control-plane", "worker")
        ):
            bmc_ips.append(str(ipaddress.IPv4Address(td["bmcIp"])))
    return bmc_ips, _bmc_password_from_topology(topology)


def _ensure_ptr_registries_cmd(pull_through_registry: dict | None) -> str:
    """Write ``registries.conf.d`` so ``oc``/``openshift-install`` mirror quay.io.

    The bastion path bakes this via cloud-init; the ops pod must do the same or
    ``agent create image`` fails pulling release payload layers (unauthorized).
    """
    if not pull_through_registry or not pull_through_registry.get("enabled"):
        return ""
    ptr_url = pull_through_registry["url"]
    lines = [
        "# Pull-through registry mirrors for oc/openshift-install image pulls.\n",
        "mkdir -p /etc/containers/registries.conf.d\n",
        "cat > /etc/containers/registries.conf.d/rhdp-cache.conf << 'EOF'\n",
    ]
    for source, org in pull_through_registry.get("orgs", {}).items():
        lines.append(
            f'[[registry]]\n  prefix = "{source}"\n  location = "{ptr_url}/{org}"\n\n'
        )
    lines.append("EOF\n\n")
    return "".join(lines)


def _ensure_installers_cmd(ocp_version: str, distribution: str | None = None) -> str:
    """Ensure ``oc``/``openshift-install`` on PATH, downloading if absent.

    Always replace the EE image's tools with the selected release. Presence
    on PATH does not establish that a baked-in installer matches the selection.
    """
    from app.services.ocp.client_mirror import (
        installer_tarball_url,
        installer_version_check_cmd,
        is_okd_scos,
        uses_dev_preview_mirror,
    )

    oi_url = installer_tarball_url(
        ocp_version, "openshift-install-linux.tar.gz", distribution
    )
    oc_url = installer_tarball_url(
        ocp_version, "openshift-client-linux.tar.gz", distribution
    )
    oi_guard = "true"
    oc_guard = "true"
    if is_okd_scos(distribution):
        preview_note = "# OKD/SCOS: EE image ships OCP clients — always replace.\n"
    elif uses_dev_preview_mirror(ocp_version):
        preview_note = (
            "# Dev-preview: EE image ships GA 4.x clients — always replace.\n"
        )
    else:
        preview_note = "# Replace baked-in clients with the selected OCP release.\n"
    return (
        preview_note
        + "# Ensure oc / openshift-install present (baked into the EE image, else\n"
        + "# download from the same client mirror the bastion installer uses).\n"
        + f"if {oi_guard}; then\n"
        f'  echo "Downloading openshift-install {ocp_version}..."\n'
        f"  curl -fL -o /tmp/openshift-install.tar.gz {oi_url} || exit 1\n"
        "  tar xzf /tmp/openshift-install.tar.gz -C /usr/local/bin openshift-install || exit 1\n"
        "  rm -f /tmp/openshift-install.tar.gz\n"
        "fi\n"
        f"if {oc_guard}; then\n"
        '  echo "Downloading oc client..."\n'
        f"  curl -fL -o /tmp/openshift-client.tar.gz {oc_url} || exit 1\n"
        "  tar xzf /tmp/openshift-client.tar.gz -C /usr/local/bin oc kubectl || exit 1\n"
        "  rm -f /tmp/openshift-client.tar.gz\n"
        "fi\n" + installer_version_check_cmd(ocp_version)
    )


def _fresh_install_reset_cmd(indent: str, cluster_dir: str) -> str:
    """Drop ops-pod idempotency markers on user-initiated restart."""
    return (
        f'{indent}if [ -n "${{TROSHKA_FRESH_INSTALL_LOG:-}}" ]; then\n'
        f"{indent}  rm -f {cluster_dir}/.agent-iso-booted "
        f"{cluster_dir}/.install-complete "
        f"{cluster_dir}/agent.x86_64.iso "
        f"{cluster_dir}/.openshift_install_state.json\n"
        f"{indent}  rm -rf {cluster_dir}/auth\n"
        f"{indent}fi\n"
    )


def _install_log_open_cmd(cluster_dir: str, indent: str = "  ") -> str:
    """Open install.log: truncate on first run, append a resume marker on restart."""
    i = indent
    return (
        f"{i}# User-initiated restart truncates; pod crash-resume appends a marker.\n"
        f'{i}if [ -n "${{TROSHKA_FRESH_INSTALL_LOG:-}}" ]; then\n'
        f"{i}  : > {cluster_dir}/install.log\n"
        f'{i}  echo "=== install restart $(date -u +%Y-%m-%dT%H:%M:%SZ) ===" '
        f"> {cluster_dir}/install.log\n"
        f"{i}elif [ -f {cluster_dir}/install.log ]; then\n"
        f'{i}  echo "=== ops pod resume $(date -u +%Y-%m-%dT%H:%M:%SZ) ===" '
        f">> {cluster_dir}/install.log\n"
        f"{i}else\n"
        f"{i}  : > {cluster_dir}/install.log\n"
        f"{i}fi\n"
        f"{i}exec >> {cluster_dir}/install.log 2>&1\n"
    )


def _agent_create_image_resume_cmd(
    indent: str, cluster_dir: str, extra_manifests: str = ""
) -> str:
    """Run create-image only when the ISO and installer state are not already present.

    Each cluster gets its own ``XDG_CACHE_HOME`` under ``<cluster_dir>/.cache`` so
    parallel ``agent create image`` invocations do not share
    ``~/.cache/agent/files_cache`` (which races and fails).
    """
    i = indent
    cache_home = f"{cluster_dir}/.cache"
    create = (
        f"{i}  # Per-cluster agent cache — shared ~/.cache/agent is not concurrent-safe.\n"
        f"{i}  mkdir -p {shlex.quote(cache_home)}\n"
        f"{i}  export XDG_CACHE_HOME={shlex.quote(cache_home)}\n"
        f'{i}  echo "create-image: using isolated cache $XDG_CACHE_HOME"\n'
        f"{i}  set -o pipefail\n"
        + _agent_create_image_cmd(i + "  ", "openshift-install", "create-image.log")
    )
    return (
        f'{i}if [ -z "${{TROSHKA_FRESH_INSTALL_LOG:-}}" ] '
        f"&& [ -f agent.x86_64.iso ] && [ -f .openshift_install_state.json ]; then\n"
        f'{i}  echo "Agent ISO and installer state present, skipping create-image"\n'
        f"{i}else\n"
        f"{i}  cp -f .src/install-config.yaml .src/agent-config.yaml ./\n"
        f"{i}  if [ -d .src/openshift ]; then "
        f"mkdir -p openshift && cp -f .src/openshift/*.yaml openshift/; fi\n"
        + extra_manifests
        + create
        + f"{i}fi\n"
    )


def _boot_from_agent_iso_cmd(
    indent: str,
    cluster_dir: str,
    port: int,
    bmc_ips_str: str,
    serving_ip: str | None,
) -> str:
    """Serve the ISO and Redfish-boot nodes once; skip on pod restart mid-install."""
    return (
        f"{indent}if [ -f .agent-iso-booted ]; then\n"
        f'{indent}  echo "Nodes already booted from agent ISO, skipping serve/boot"\n'
        f"{indent}else\n"
        f'{indent}  echo "Agent ISO ready. Serving via HTTP and booting nodes..."\n'
        + _serve_iso_cmd(indent + "  ", cluster_dir, port, serving_ip=serving_ip)
        + _redfish_insert_media_cmd(indent + "  ", bmc_ips_str)
        + f"{indent}  touch .agent-iso-booted\n"
        f"{indent}fi\n"
    )


def _ops_pod_join_and_hold_cmd() -> str:
    """Wait on per-cluster subshells, then hold the container (never exit 1).

    ``restart_policy=always`` would restart on exit, truncate install.log, re-run
    create-image, and ForceRestart nodes mid-install. Holding keeps logs intact
    and lets the monitor detect failures from log markers.
    """
    return (
        "\n"
        "# Wait on each cluster individually so a failed install is detected.\n"
        "fail=0\n"
        'for p in "${pids[@]}"; do wait "$p" || fail=1; done\n'
        "# Hold on success OR failure — avoid restart_policy=always loops.\n"
        'if [ "$fail" = 0 ]; then\n'
        '  echo "All clusters installed. Holding for credential harvest..."\n'
        "else\n"
        '  echo "One or more clusters failed; holding container (no restart loop)..."\n'
        "fi\n"
        "sleep infinity\n"
    )


# Late-convergence tolerance for `wait-for install-complete` (see
# :func:`_resilient_wait_for_complete_cmd`). Slow nested/preview clusters can
# converge AFTER openshift-install's fixed wait-for timeout; we then poll
# ClusterVersion up to _LATE_CONVERGE_DEADLINE_SECS overall, but give up early if
# progress stalls for _LATE_CONVERGE_STALL_SECS (no drop in unavailable-operator
# count) so a genuinely-dead cluster still fails fast.
_LATE_CONVERGE_DEADLINE_SECS = 3600
_LATE_CONVERGE_STALL_SECS = 900


def _resilient_wait_for_complete_cmd(
    indent: str, oi_bin: str, install_dir: str, cluster_key: str
) -> str:
    """`wait-for install-complete`, tolerant of late convergence but fail-fast.

    Runs openshift-install's own `wait-for install-complete` first (unchanged
    fast path). If it exits non-zero (its fixed timeout elapsed), we do NOT treat
    that as a hard failure — instead we poll the cluster's own ClusterVersion and
    proceed ONLY when it reports ``Available=True``. To stay "tolerant only when
    sure it can recover", we keep waiting solely while there is live progress
    (the count of not-yet-available cluster operators is trending down); if
    progress stalls for _LATE_CONVERGE_STALL_SECS or the overall deadline passes,
    we emit the fatal ``install-complete command failed`` marker and exit 1. A
    persistently-unreachable API reports a high sentinel (not 0), so it too trips
    the stall guard rather than looking "fully converged".

    The kubeconfig lives at ``<install_dir>/auth/kubeconfig`` (the block has
    already ``cd``'d into the cluster dir, so ``install_dir`` is ``.``).
    """
    i = indent
    kc = f"{install_dir}/auth/kubeconfig"
    heavy = _wait_for_complete_cmd(i, oi_bin, install_dir)
    return (
        f"{i}set +e\n"
        f"{heavy}"
        f"{i}_wfc_rc=${{PIPESTATUS[0]}}\n"
        f"{i}set -e\n"
        f'{i}if [ "$_wfc_rc" != "0" ]; then\n'
        f'{i}  echo "[{cluster_key}] installer wait elapsed; polling ClusterVersion for late convergence"\n'
        f"{i}  _cv_avail() {{ oc --kubeconfig {kc} get clusterversion version "
        f"-o jsonpath='{{.status.conditions[?(@.type==\"Available\")].status}}' 2>/dev/null; }}\n"
        f"{i}  _co_unavail() {{ local o; o=$(oc --kubeconfig {kc} get clusteroperators "
        f'--no-headers 2>/dev/null) || {{ echo 9999; return; }}; [ -n "$o" ] || {{ echo 9999; return; }}; '
        f'echo "$o" | awk \'{{ if ($3!="True" || $5=="True") c++ }} END {{ print c+0 }}\'; }}\n'
        f"{i}  _deadline=$(( $(date +%s) + {_LATE_CONVERGE_DEADLINE_SECS} ))\n"
        f"{i}  _stall=$(( $(date +%s) + {_LATE_CONVERGE_STALL_SECS} ))\n"
        f"{i}  _best=9999\n"
        f'{i}  while [ "$(_cv_avail)" != "True" ]; do\n'
        f"{i}    _now=$(date +%s)\n"
        f"{i}    _cur=$(_co_unavail)\n"
        f'{i}    if [ "$_cur" -lt "$_best" ]; then _best=$_cur; _stall=$(( _now + {_LATE_CONVERGE_STALL_SECS} )); fi\n'
        f'{i}    if [ "$_now" -ge "$_deadline" ] || [ "$_now" -ge "$_stall" ]; then\n'
        f'{i}      echo "[{cluster_key}] install-complete command failed: cluster did not converge (unavailable operators=$_cur)"\n'
        f"{i}      exit 1\n"
        f"{i}    fi\n"
        f'{i}    echo "[{cluster_key}] still converging (unavailable operators=$_cur); re-checking in 30s"\n'
        f"{i}    sleep 30\n"
        f"{i}  done\n"
        f'{i}  echo "[{cluster_key}] cluster reached Available after extended wait"\n'
        f"{i}fi\n"
    )


def _cluster_install_block(
    cluster_key: str,
    bmc_ips: list[str],
    bmc_password: str,
    port: int,
    workdir: str,
    serving_ip: str | None = None,
    deferred_workers: list[dict] | None = None,
    *,
    early_disk_eject: bool = True,
    extra_manifests: str = "",
) -> str:
    """One cluster's install steps, wrapped in a backgrounded subshell.

    The subshell isolates the per-cluster shell state (``BMC_PASS``,
    ``HTTP_PID``, ``ISO_URL``, ``SYS_ID``) so parallel clusters never clobber
    each other, redirects its output to a per-cluster log, and reuses the exact
    bastion command strings (create-image / serve / Redfish / wait-for / eject).

    ``set -e`` + ``set -o pipefail`` make a failed ``wait-for install-complete``
    fatal for THIS cluster (mirroring the bastion's ``PIPESTATUS``/``exit 1``):
    the awk pipeline no longer masks openshift-install's non-zero exit, so the
    subshell exits non-zero and its ``$!`` wait propagates the failure. A
    ``trap`` reaps the ISO HTTP server on any exit (success or failure). The
    trailing ``pids+=($!)`` records this cluster's PID for the top-level join.
    """
    from app.services.ocp.join_deferred_workers import build_join_deferred_workers_cmd

    cluster_dir = f"{workdir}/{cluster_key}"
    bmc_ips_str = " ".join(bmc_ips)
    workers = deferred_workers or []
    install_body = (
        f'  echo "[{cluster_key}] starting agent-based install"\n'
        + _fresh_install_reset_cmd("  ", cluster_dir)
        + '  HTTP_PID=""\n'
        # On any non-zero exit, stamp a Troshka failure breadcrumb so the monitor
        # finalizes ocpInstallStatus=error (plain ERROR: lines alone used to leave
        # the phase stuck on "booting" while the pod held forever).
        + "  trap '"
        + "_rc=$?; kill $HTTP_PID 2>/dev/null || true; "
        + f'if [ "$_rc" -ne 0 ]; then echo "[{cluster_key}] install failed"; fi; '
        + "exit $_rc' EXIT\n"
        + _agent_create_image_resume_cmd("  ", cluster_dir, extra_manifests)
        + _boot_from_agent_iso_cmd("  ", cluster_dir, port, bmc_ips_str, serving_ip)
        + "  echo 'Waiting for cluster installation to complete...'\n"
        + _start_disk_write_eject_watch_cmd(
            "  ",
            bmc_ips_str,
            f"{cluster_dir}/install.log",
            early_eject=early_disk_eject,
        )
        + _resilient_wait_for_complete_cmd("  ", "openshift-install", ".", cluster_key)
        + _stop_disk_write_eject_watch_cmd("  ")
        + "  echo 'Ejecting agent ISO from nodes...'\n"
        + _redfish_eject_media_cmd("  ", bmc_ips_str)
        + f"  touch {cluster_dir}/.install-complete\n"
        + f'  echo "[{cluster_key}] install complete"\n'
    )
    post_install = (
        f'  echo "[{cluster_key}] control-plane-usable"\n'
        + build_join_deferred_workers_cmd(
            "  ", cluster_key, workers, bmc_password, port, serving_ip
        )
    )
    return (
        f"# ===== cluster {cluster_key} =====\n"
        "(\n"
        + _install_log_open_cmd(cluster_dir)
        + "  set -e\n"
        + "  set -o pipefail\n"
        + f"  cd {cluster_dir}\n"
        + f"  BMC_PASS={shlex.quote(bmc_password)}\n"
        + f"  if [ -f {cluster_dir}/.install-complete ]; then\n"
        + f'    echo "[{cluster_key}] install already complete, skipping agent install"\n'
        + "  else\n"
        + install_body
        + "  fi\n"
        + post_install
        + ") &\n"
        + "pids+=($!)\n"
    )


def _recert_mtu_fastfail(cluster_key: str) -> str:
    """Bash fragment to fast-fail the recert gate when the network operator is
    Degraded due to 'MTU too small for specified overlay MTU'.

    Returns a case statement that inspects the network operator's degraded message
    and exits with a legible breadcrumb on MTU mismatch, instead of looping through
    the full timeout.
    """
    return (
        "netmsg=$(oc get co network -o jsonpath="
        '"{.status.conditions[?(@.type==\\"Degraded\\")].message}" 2>/dev/null); '
        'case "$netmsg" in '
        '*"too small for specified overlay MTU"*) '
        f'echo "[{cluster_key}] recert failed: cluster OVN MTU exceeds node '
        'interface MTU - $netmsg"; exit 1;; esac; '
    )


def _recert_cluster_block(cluster_key: str, workdir: str, mode: str) -> str:
    """One cluster's RECERT (pattern-deploy) steps, backgrounded.

    NO fresh install — the disks are already installed and were recerted offline
    (guestfish kubelet-PKI wipe). This block:

    - waits for the backend to deliver the node's live ``lb-ext.kubeconfig`` at
      ``<dir>/auth/kubeconfig`` (pulled via an offline snapshot+guestfish read).
      Both the captured kubeconfig's server AND client CAs roll on recert and
      oauth (ingress :443) is typically down, so the delivered admin cert — which
      authenticates to :6443 with NO oauth — is the only usable credential. Waits
      for it to appear AND authenticate; FAILS CLOSED (no fallback) if it never
      arrives;
    - approves pending CSRs until nodes go Ready (kubelets re-bootstrap after the
      PKI wipe), and keeps approving them (per-CSR) in the readiness loop;
    - restarts the stale captured control plane in order so the console comes up
      fast/deterministically instead of waiting 13-16min for the operators to
      reconcile: (1) static CP scheduler + kcm (they come up wedged -> the
      scheduler never runs -> nothing schedules), then (2) the aggregated apiservers
      openshift-apiserver + oauth-apiserver (they cache the OLD requestheader CA ->
      401 -> route.openshift.io / console down; restarting re-reads the current CA).
      NEVER touches the *-operators (recreating them mid-rotation wedges them),
      etcd, or the kube-apiserver static pods, and never mass-reaps;
    - FAIL-CLOSED readiness gate on cluster operators: every operator
      Available=True / Degraded=False (skipping slow-settling monitoring + OLM
      packageserver) INCLUDING ``authentication`` (oauth) and ``console`` (whose
      Available already includes a route-health probe) — an empty/failed ``oc`` is
      NEVER treated as healthy;
    - only on genuine success writes ``<dir>/auth/kubeadmin-password`` and emits
      ``install complete`` (so ``_store_ops_pod_creds`` harvests the FRESH
      kubeconfig into the showroom terminal); otherwise exits non-zero.

    Writes to ``<dir>/install.log`` (same as the install path) so the live
    monitor tails it unchanged.
    """
    cluster_dir = f"{workdir}/{cluster_key}"
    _ = mode  # (unused: recert flow is the same for SNO and multi-node)
    head = (
        f"# ===== cluster {cluster_key} =====\n"
        "(\n"
        # Truncate once on (re)start, then reopen in APPEND mode: the kubeconfig
        # delivery thread appends breadcrumbs with '>>' (O_APPEND) concurrently, and
        # a non-append 'exec >' here would overwrite its bytes at our stale offset.
        f"  : > {cluster_dir}/install.log\n"
        f"  exec >> {cluster_dir}/install.log 2>&1\n"
        f'  echo "[{cluster_key}] Waiting for cluster installation to complete (recert)"\n'
        f"  mkdir -p {cluster_dir}/auth\n"
        # oauth (ingress :443) is typically down on a freshly-recert'd cluster, so
        # we CANNOT oc-login — we need a client-cert admin kubeconfig. Two arrive:
        # the CAPTURED one ({dir}/kubeconfig, long-lived admin-kubeconfig-signer
        # client cert) and the DELIVERED lb-ext one ({dir}/auth/kubeconfig, pulled
        # via offline snapshot+guestfish). NEITHER is universally valid: server and
        # client CAs roll differently per provider (on ocpvirt the captured one
        # works while lb-ext is stale; on KubeVirt it's the reverse). So try BOTH
        # and use whichever authenticates. Strip the embedded CA + set insecure so
        # a rotated SERVER cert never fails selection (auth rests on the client
        # cert; the nested endpoint is trusted). The winner is written to
        # auth/kubeconfig so _store_ops_pod_creds harvests it for the terminal.
        f"  export KUBECONFIG={cluster_dir}/auth/kubeconfig\n"
        "  li=''\n"
        "  for i in $(seq 1 180); do "
        f"for src in {cluster_dir}/kubeconfig {cluster_dir}/auth/kubeconfig; do "
        '[ -s "$src" ] || continue; '
        f'cp "$src" {cluster_dir}/.recert-try 2>/dev/null || continue; '
        f"cl=$(KUBECONFIG={cluster_dir}/.recert-try oc config view "
        "-o jsonpath='{.clusters[0].name}' 2>/dev/null); "
        '[ -n "$cl" ] || continue; '
        f"KUBECONFIG={cluster_dir}/.recert-try oc config unset "
        '"clusters.$cl.certificate-authority-data" >/dev/null 2>&1; '
        f'KUBECONFIG={cluster_dir}/.recert-try oc config set-cluster "$cl" '
        "--insecure-skip-tls-verify=true >/dev/null 2>&1; "
        f"KUBECONFIG={cluster_dir}/.recert-try oc get nodes >/dev/null 2>&1 && "
        f'{{ mv {cluster_dir}/.recert-try "$KUBECONFIG"; li=1; break; }}; '
        "done; "
        '[ -n "$li" ] && break; '
        "sleep 10; done\n"
        f"  rm -f {cluster_dir}/.recert-try\n"
        # No fallback: if NEITHER kubeconfig ever authenticates, fail closed.
        f'  [ -n "$li" ] || {{ echo "[{cluster_key}] recert failed: no working '
        'admin kubeconfig (captured or delivered)"; exit 1; }\n'
        f'  echo "[{cluster_key}] admin kubeconfig received; approving pending CSRs"\n'
        # Approve CSRs until all nodes are Ready (kubelet re-bootstrap after wipe).
        # Filter to Pending then approve EACH with -n 1: the batch form passes all
        # names to one `oc` invocation, where a single already-approved/racing CSR
        # makes it bail and approve NONE of the rest — silently starving kubelets.
        "  for i in $(seq 1 120); do "
        "oc get csr --no-headers 2>/dev/null | awk '/Pending/{print $1}' "
        "| xargs -r -n 1 oc adm certificate approve >/dev/null 2>&1 || true; "
        "total=$(oc get nodes --no-headers 2>/dev/null | wc -l); "
        "notready=$(oc get nodes --no-headers 2>/dev/null | grep -vc ' Ready'); "
        '[ "$total" -gt 0 ] && [ "$notready" = 0 ] && '
        f'{{ echo "[{cluster_key}] all $total node(s) Ready"; break; }}; '
        f'echo "[{cluster_key}] approving CSRs: $notready/$total node(s) not Ready"; '
        "sleep 10; done\n"
        # ORDERED RECOVERY of the stale captured control plane (do NOT wait for the
        # operators to reconcile — that's slow/variable, 13-16min, and sometimes
        # wedges). Restarting these workload/static pods (kubelet recreates them
        # fresh) with CSR approval flowing shed the captured in-memory state. We
        # NEVER touch the *-operators (recreating them mid-rotation wedges them) and
        # NEVER touch etcd.
        #
        # Step 1: static control-plane (scheduler + kcm). After recert these come up
        # wedged/churning (stuck revision rollout, guards stuck Terminating), so the
        # SCHEDULER never runs -> nothing schedules -> everything below stays Pending.
        # This is the actual stuck point. The kubelet recreates them from the on-disk
        # manifests.
        f'  echo "[{cluster_key}] restarting static control-plane (scheduler + kcm) to unwedge scheduling"\n'
        "  oc delete pod -n openshift-kube-scheduler --all --force --grace-period=0 "
        ">/dev/null 2>&1 || true\n"
        "  oc delete pod -n openshift-kube-controller-manager --all --force "
        "--grace-period=0 >/dev/null 2>&1 || true\n"
        # Wait for the scheduler to come back Running (approving CSRs meanwhile) so
        # the aggregated apiservers below can actually be scheduled.
        "  for i in $(seq 1 30); do "
        "oc get csr --no-headers 2>/dev/null | awk '/Pending/{print $1}' "
        "| xargs -r -n 1 oc adm certificate approve >/dev/null 2>&1 || true; "
        "sr=$(oc get pods -n openshift-kube-scheduler --no-headers 2>/dev/null "
        "| grep 'kube-scheduler-cp-' | grep -c ' Running '); "
        '[ "${sr:-0}" -ge 1 ] 2>/dev/null && break; '
        "sleep 10; done\n"
        # Step 2: aggregated apiservers (openshift-apiserver + oauth-apiserver).
        # Restored from captured etcd, they cache the OLD requestheader CA and
        # reject the kube-apiserver aggregator with 401 -> route.openshift.io /
        # oauth well-known unavailable -> router can't serve -> console + login down.
        # Restart them (now schedulable) so they re-read the CURRENT CA and clear
        # the 401.
        f'  echo "[{cluster_key}] restarting aggregated apiservers (openshift-apiserver + oauth) to clear stale trust"\n'
        "  oc delete pod -n openshift-apiserver --all --force --grace-period=0 "
        ">/dev/null 2>&1 || true\n"
        "  oc delete pod -n openshift-oauth-apiserver --all --force --grace-period=0 "
        ">/dev/null 2>&1 || true\n"
        f'  echo "[{cluster_key}] nodes ready; waiting for cluster operators (incl oauth + console)"\n'
    )
    gate = (
        # FAIL-CLOSED: oc must WORK (non-empty co list) AND all operators healthy,
        # incl authentication (oauth/login) + console. Empty output != healthy.
        "  ready=''\n"
        "  cp_usable=''\n"
        "  for i in $(seq 1 160); do "
        # Keep approving CSRs EVERY iteration (Pending only, -n 1 per-CSR): after
        # the PKI wipe the kubelets continuously issue client/serving CSRs; if
        # approval stops or under-approves (batch form), the kubelets starve and
        # freeze pod lifecycle (pods stuck Pending/Terminating) — which stalls the
        # whole self-heal. This loop is the cluster's lifeline until genuinely ready.
        "oc get csr --no-headers 2>/dev/null | awk '/Pending/{print $1}' "
        "| xargs -r -n 1 oc adm certificate approve >/dev/null 2>&1 || true; "
        "out=$(oc get co --no-headers 2>/dev/null); "
        '[ -z "$out" ] && { sleep 15; continue; }; '
        # Don't block on slow-settling operators that aren't needed for a usable
        # console/login: monitoring (prometheus/metrics-server) and OLM
        # packageserver (catalog-dependent). They converge on their own; gating on
        # them just delays "ready" for no user-visible benefit.
        'bad=$(echo "$out" | awk \'$1=="monitoring"||$1=="operator-lifecycle-manager-packageserver"{next} $3!="True"||$5=="True"{c++} END{print c+0}\'); '
        'auth=$(echo "$out" | awk \'$1=="authentication"&&$3=="True"&&$5=="False"{c++} END{print c+0}\'); '
        'con=$(echo "$out" | awk \'$1=="console"&&$3=="True"&&$5=="False"{c++} END{print c+0}\'); '
        # Minimal control-plane-usable milestone (D13): kube-apiserver Available=True
        # + Progressing=False + no degraded operators, authentication Available=True.
        # SNO tolerance for cosmetic Progressing applies to OTHER operators (OLM,
        # monitoring), NOT kube-apiserver itself. Emit once when first reached (weaker
        # than full-ready, which also requires console + route-api).
        'kapisa=$(echo "$out" | awk \'$1=="kube-apiserver"&&$3=="True"&&$4=="False"&&$5=="False"{c++} END{print c+0}\'); '
        '[ "$bad" = 0 ] && [ "$auth" = 1 ] && [ "$kapisa" = 1 ] && [ -z "$cp_usable" ] && '
        f'{{ cp_usable=1; echo "[{cluster_key}] control-plane-usable"; }}; '
        # The `oc get co` status can be STALE (restored from the captured etcd)
        # right after recert — it reads Available before the operators re-evaluate.
        # So ALSO require the aggregated route.openshift.io API to actually serve
        # (oc get route succeeds): it's down while the openshift-apiserver hasn't
        # restarted with fresh certs, and it's the reliable "aggregation recovered
        # -> console will serve" signal. API-level (no curl/DNS to *.apps).
        "raok=0; oc get route console -n openshift-console "
        ">/dev/null 2>&1 && raok=1; "
        '[ "$bad" = 0 ] && [ "$auth" = 1 ] && [ "$con" = 1 ] && [ "$raok" = 1 ] && '
        "{ ready=1; break; }; "
        # Log which operators are still not ready so the showroom log is informative;
        # surface a stuck aggregated API as a pending item too.
        'nr=$(echo "$out" | awk \'$1=="monitoring"||$1=="operator-lifecycle-manager-packageserver"{next} $3!="True"||$5=="True"{printf "%s ",$1}\'); '
        '[ "$raok" = 1 ] || nr="${nr}route-api "; '
        f'echo "[{cluster_key}] waiting on operators: ${{nr:-none}}"; '
        # Fast-fail on OVN MTU mismatch instead of looping through full timeout.
        + _recert_mtu_fastfail(cluster_key) + "sleep 15; done\n"
    )
    tail = (
        '  if [ -n "$li" ] && [ -n "$ready" ]; then\n'
        f"    cp {cluster_dir}/kubeadmin-password {cluster_dir}/auth/kubeadmin-password "
        "2>/dev/null || true\n"
        f'    echo "[{cluster_key}] install complete"\n'
        "  else\n"
        f'    echo "[{cluster_key}] recert failed: cluster not ready '
        '(login=$li operators=$ready)"\n'
        "    exit 1\n"
        "  fi\n"
        ") &\n"
        "pids+=($!)\n"
    )
    return head + gate + tail


def build_ops_pod_recert_script(
    clusters: list[dict],
    workdir: str,
    mode_by_cluster: dict[str, str],
    net_ip_assignments: list[tuple[str, str]] | None = None,
) -> str:
    """Ops-pod script for a PATTERN (recert) deploy — recert, never reinstall.

    Mirrors :func:`build_ops_pod_install_script`'s structure (parallel per-cluster
    subshells, per-PID join, hold-on-success for credential handling) but each
    block runs :func:`_recert_cluster_block` instead of a fresh agent install.
    ``mode_by_cluster`` maps a cluster key to ``"sno"`` or ``"multinode"`` — only
    multi-node forces the kube-apiserver redeploy. The admin kubeconfig is
    injected per cluster at ``<workdir>/<key>/kubeconfig``.
    """
    parts: list[str] = [
        "#!/bin/bash\n",
        "# Per-cluster OCP recert runner (ops pod) — pattern deploy, no reinstall.\n",
        "set -u\n",
        "\n",
        _self_assign_net_ips(net_ip_assignments),
        _ensure_installers_cmd("4.22"),
        "\n",
        "pids=()\n",
    ]
    for cluster in clusters:
        key = _cluster_key(cluster)
        parts.append(
            _recert_cluster_block(key, workdir, mode_by_cluster.get(key, "multinode"))
        )
    parts.append("\n")
    parts.append("fail=0\n")
    parts.append('for p in "${pids[@]}"; do wait "$p" || fail=1; done\n')
    # Hold on success (like the install path) so the monitor can mark ready and
    # reap the pod without racing a restart loop.
    parts.append('if [ "$fail" = 0 ]; then\n')
    parts.append('  echo "All clusters recerted. Holding..."\n')
    parts.append("  sleep infinity\n")
    parts.append("fi\n")
    parts.append("exit 1\n")
    return "".join(parts)


def _self_assign_net_ips(net_ip_assignments: list[tuple[str, str]] | None) -> str:
    """`ip addr add` lines for the ops pod's lab-net interfaces.

    KubeVirt secondary networks are OVN-L2 NADs with no IPAM, so a pod attached
    to them gets no IP unless it self-assigns one (the ops pod has NET_ADMIN,
    mirroring how the BMC/sushy pod adds SUSHY_BMC_IPS to net1). Without this the
    ops pod can't reach the node BMC or serve the agent ISO on the lab network.
    Empty for the troshkad path (its ops pod already has bridge IPs).
    """
    if not net_ip_assignments:
        return ""
    lines = ["# Self-assign lab-network IPs (OVN-L2 NADs have no IPAM).\n"]
    for iface, cidr in net_ip_assignments:
        lines.append(f"ip addr add {cidr} dev {iface} 2>/dev/null || true\n")
        lines.append(f"ip link set {iface} up 2>/dev/null || true\n")
    return "".join(lines)


def _cluster_mount_manifests(topology, cluster, workdir, single_cluster):
    from app.services.ocp.agent_template import (
        _generate_ocp_mount_script,
        _mount_topology_for_cluster,
    )

    scoped = _mount_topology_for_cluster(topology, cluster, single_cluster)
    return _generate_ocp_mount_script(
        scoped, f"{workdir}/{_cluster_key(cluster)}", "    "
    )


def build_ops_pod_install_script(
    clusters: list[dict],
    bmc_by_cluster: dict[str, tuple[list[str], str]],
    ocp_version: str,
    workdir: str,
    net_ip_assignments: list[tuple[str, str]] | None = None,
    serving_ip: str | None = None,
    topology: dict | None = None,
    distribution: str | None = None,
    early_disk_eject: bool = True,
) -> str:
    """Generate the ops-pod bash script that installs every cluster in parallel.

    ``clusters`` are the cluster-shaped dicts (``id``/``name``); their
    install-config/agent-config are assumed already materialised into
    ``<workdir>/<clusterId>/`` by the pod-create runner. ``bmc_by_cluster`` maps
    each cluster key to its ``(bmc_ips, bmc_password)`` (see
    :func:`bmc_for_cluster`). Each cluster gets its own HTTP port
    (``8080 + index``) so the ISO servers don't collide, and each install block
    is a backgrounded subshell whose PID is captured; a final loop waits on each
    PID individually and propagates failure, so the script exits non-zero if ANY
    cluster install failed (Task 7's monitor relies on this — a bare ``wait``
    would always return 0 and mask a failed install).

    ``early_disk_eject``: troshkad/libvirt BMCs need eject+ForceRestart at
    disk-write 100%; KubeVirt BMCs must leave media alone (VMI delete).
    """
    parts: list[str] = [
        "#!/bin/bash\n",
        "# Per-cluster OCP agent-based install runner (ops pod).\n",
        "# Each cluster installs in parallel; see <workdir>/<clusterId>/install.log.\n",
        "set -u\n",
        "set -o pipefail\n",
        f"OCP_VERSION={ocp_version}\n",
        "\n",
        _self_assign_net_ips(net_ip_assignments),
        _ensure_installers_cmd(ocp_version, distribution),
        "\n",
        "pids=()\n",
    ]
    from app.services.ocp.join_deferred_workers import deferred_workers_for_cluster

    topo = topology or {}
    for index, cluster in enumerate(clusters):
        key = _cluster_key(cluster)
        bmc_ips, bmc_password = bmc_by_cluster.get(key, ([], ""))
        parts.append(
            _cluster_install_block(
                key,
                bmc_ips,
                bmc_password,
                _BASE_ISO_PORT + index,
                workdir,
                serving_ip=serving_ip,
                deferred_workers=deferred_workers_for_cluster(topo, cluster),
                early_disk_eject=early_disk_eject,
                extra_manifests=_cluster_mount_manifests(
                    topo, cluster, workdir, len(clusters) == 1
                ),
            )
        )
    parts.append(_ops_pod_join_and_hold_cmd())
    return "".join(parts)
