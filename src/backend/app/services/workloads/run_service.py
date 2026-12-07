"""Orchestrate a workload run: create the record, resolve everything backend-side,
launch the runner pod, and track progress. Credential-safe (git creds + vault key
never leave the backend; see Plan 1)."""

from __future__ import annotations

import datetime
import logging
import re

from app.core.database import SessionLocal
from app.core.redis import enqueue_job
from app.models.project import Project
from app.models.workload_run import WorkloadRun
from app.services.deploy_service import _stored_cluster_creds
from app.services.workloads.inventory import (
    build_inventory_yaml,
    validate_ansible_groups,
)
from app.services.workloads.pod_launch import (
    RunPaths,
    build_artifact_files,
    build_run_command,
    launch_runner_pod,
)
from app.services.workloads.resolver import resolve_catalog_item
from app.services.workloads.run_key import mint_run_key
from app.workers.jobs import job_run_workload

logger = logging.getLogger(__name__)

_LOG_TAIL_BYTES = 256 * 1024
_TERMINAL_STATUSES = {"succeeded", "error", "timeout", "cancelled"}


def _now():
    return datetime.datetime.now(datetime.UTC)


def start_workload_run(
    db,
    *,
    project_id,
    kind,
    catalog_item=None,
    role_fqcn=None,
    target_map=None,
    requirements_content=None,
    ee_image=None,
    extra_vars=None,
    owner_id=None,
) -> WorkloadRun:
    run = WorkloadRun(
        project_id=project_id,
        kind=kind,
        catalog_item=catalog_item,
        role_fqcn=role_fqcn,
        target_map=target_map,
        requirements_content=requirements_content,
        ee_image=ee_image,
        extra_vars=extra_vars,
        owner_id=owner_id,
        status="pending",
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    enqueue_job(job_run_workload, run.id, project_id=project_id)
    return run


def _host_for_project(db, project):
    """Resolve the host for a project. Mirrors deploy_service._deploy_resolve_host."""
    from app.models.host import Host

    if not project.host_id:
        raise RuntimeError(f"Project {project.id} has no host assigned")
    host = db.query(Host).filter_by(id=project.host_id).first()
    if not host:
        raise RuntimeError(f"Host {project.host_id} not found for project {project.id}")
    return host


def _has_ocp(project) -> bool:
    topo = project.deployed_topology or project.topology or {}
    return any(
        (n.get("data") or {}).get("ocpKubeconfig") for n in (topo.get("nodes") or [])
    )


def _resolve_kubeconfig(topology: dict, target_map: dict | None) -> str | None:
    """Resolve the kubeconfig for a workload run.
    If target_map has cluster_id, return that cluster's kubeconfig;
    otherwise return the first cluster's kubeconfig (legacy behavior)."""
    creds = _stored_cluster_creds(topology)
    cluster_id = (target_map or {}).get("cluster_id")
    if cluster_id:
        # Targeted cluster run
        pw_kc = creds.get(cluster_id)
        return pw_kc[1] if pw_kc else None
    # Default: first cluster
    return next((kc for (_pw, kc) in creds.values() if kc), None)


def _run_limit(target_map: dict | None) -> str | None:
    """Build the --limit value from target_map.vm_names (comma-separated list)."""
    vm_names = (target_map or {}).get("vm_names")
    if not vm_names:
        return None
    return ",".join(vm_names)


def _inventory_connection_mode(_target_map: dict | None) -> str:
    """Always use the bastionless "troshka" inventory connection mode.

    Workloads must NEVER require a bastion. The troshka.cloud connection plugin
    proxies commands over the Troshka API (/vms/{id}/exec, server-side exec) so
    no bastion/ProxyJump is ever needed — for VM-targeted, cluster, or
    whole-project runs alike. (The alternative "ssh" mode hard-errors without a
    bastion, which we avoid at all costs.)
    """
    return "troshka"


def _validate_run_inventory(topo: dict, target_map: dict | None) -> None:
    vm_names = (target_map or {}).get("vm_names")
    if vm_names:
        from app.services.workloads.inventory import validate_vm_names

        validate_vm_names(topo, vm_names)
    elif _should_validate_inventory(target_map):
        # Never require a bastion — the troshka connection mode execs via the
        # Troshka API server-side, so no bastion/ProxyJump host is needed.
        validate_ansible_groups(topo, require_bastion=False)


def _merge_kubevirt_ceph_extra_vars(db, host, project, topo: dict, extra_vars: dict):
    """Stamp projectCeph from TroshkaCeph CR into topo/extra_vars when present."""
    if getattr(host, "host_type", None) != "kubevirt-cluster":
        return topo, extra_vars
    from app.models.provider import Provider
    from app.services.project_ceph import (
        build_project_ceph_stamp,
        fetch_troshka_ceph_cr,
        merge_project_ceph_extra_vars,
    )
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    provider = db.get(Provider, host.provider_id)
    if provider:
        _, _, api_client = _get_k8s_clients(provider)
        from kubernetes import client as k8s_client

        custom_api = k8s_client.CustomObjectsApi(api_client)
        ns = _project_ns(provider, project.id)
        ceph_cr = fetch_troshka_ceph_cr(custom_api, ns)
        if ceph_cr:
            stamp = build_project_ceph_stamp(
                namespace=ns,
                status=ceph_cr.get("status") or {},
                spec=ceph_cr.get("spec") or {},
            )
            topo = dict(topo)
            topo["projectCeph"] = stamp
    return topo, merge_project_ceph_extra_vars(topo, extra_vars)


def _build_run_extra_vars(
    item, run, db, host, project, topo: dict
) -> tuple[dict, dict]:
    extra_vars = dict(item.extra_vars)
    if run.extra_vars:
        extra_vars.update(run.extra_vars)
    topo, extra_vars = _merge_kubevirt_ceph_extra_vars(
        db, host, project, topo, extra_vars
    )
    # Thread requirements_content to the pod AFTER user vars (HARD REQUIREMENT A)
    # so user cannot clobber the real collections
    if item.requirements_content:
        extra_vars["requirements_content"] = item.requirements_content
    return topo, extra_vars


def run_workload_job(run_id: str) -> None:
    db = SessionLocal()
    try:
        run = db.get(WorkloadRun, run_id)
        if not run:
            raise RuntimeError(f"WorkloadRun {run_id} not found")
        project = db.get(Project, run.project_id)
        if not project:
            raise RuntimeError(f"Project {run.project_id} not found")

        host = _host_for_project(db, project)
        item = _resolve_item(db, run)
        key = mint_run_key(db, project)
        topo = project.deployed_topology or project.topology or {}

        _validate_run_inventory(topo, run.target_map)

        from app.core.config import config
        from app.services.workloads import repo_cache

        inv = build_inventory_yaml(
            config.app.external_url,
            key,
            project.id,
            connection_mode=_inventory_connection_mode(run.target_map),
            cluster_only=not _should_validate_inventory(run.target_map),
        )

        paths = RunPaths()
        topo, extra_vars = _build_run_extra_vars(item, run, db, host, project, topo)

        kubeconfig = _resolve_kubeconfig(topo, run.target_map)
        if _has_ocp(project) and not kubeconfig:
            raise RuntimeError(
                f"Project {project.id} targets OCP but no admin kubeconfig is "
                "resolvable from stored topology; cannot run workloads"
            )

        from app.services.workloads.template_workloads import named_cluster_kubeconfigs

        files = build_artifact_files(
            extra_vars=extra_vars,
            inventory_yaml=inv,
            cloud_creds=None,
            kubeconfig=kubeconfig,
            cluster_kubeconfigs=named_cluster_kubeconfigs(topo),
            paths=paths,
        )

        scm_ref = item.scm_ref or repo_cache.default_ref("agnosticd-v2")
        networks, dns_nameserver, net_prelude = _resolve_pod_networks(
            host, project, topo
        )
        command = build_run_command(
            item,
            paths,
            agnosticd_v2_url=config.workloads.agnosticd_v2_url,
            scm_ref=scm_ref,
            kubeconfig=kubeconfig,
            net_prelude=net_prelude,
            limit=_run_limit(run.target_map),
            cluster_only=not _should_validate_inventory(run.target_map),
        )

        from app.services.ocp.ops_pod_scaffold import kubevirt_cluster_api_host_aliases

        launch_runner_pod(
            host,
            project,
            ee_image=run.ee_image
            or item.ee_image
            or getattr(config.workloads, "default_ee_image", None)
            or "quay.io/agnosticd/ee-multicloud:chained-latest",
            command=command,
            files=files,
            networks=networks,
            dns_nameserver=dns_nameserver,
            host_aliases=kubevirt_cluster_api_host_aliases(topo),
            topology=topo,
        )
        run.status = "running"
        run.started_at = _now()
        db.commit()
        _start_workload_monitor(host, run.id)
    except Exception as exc:  # noqa: BLE001 — record and surface
        _fail_run(db, run_id, str(exc))
        raise
    finally:
        db.close()


def _resolve_item(db, run):
    if run.kind == "catalog_item":
        return resolve_catalog_item(db, run.catalog_item)
    return _synthesize_ad_hoc(db, run)


def _synthesize_ad_hoc(_db, run):
    """Build a ResolvedItem-like object for an ad-hoc single role.

    Synthesizes the minimal openshift-workloads extra_vars (``config`` +
    ``workloads: [role_fqcn]``) and threads the caller-supplied
    ``requirements_content`` through VERBATIM. This matches how AgnosticD/
    AgnosticV developers declare collections — git-sourced entries such as
    ``{name: https://github.com/rhpds/core_workloads.git, type: git, version: main}``.
    A bare Galaxy name is NOT inferred: agnosticd workload collections are
    git-hosted and not published to Galaxy, so inference would produce an
    unresolvable requirement. If the caller omits ``requirements_content``, none
    is set (the run relies on whatever the EE bundles).
    """
    from types import SimpleNamespace

    from app.core.config import config

    if not run.role_fqcn:
        raise RuntimeError("Ad-hoc run requires role_fqcn")

    # Validate FQCN shape: namespace.collection.role
    if len(run.role_fqcn.split(".")) < 3:
        raise RuntimeError(
            f"Invalid role FQCN: {run.role_fqcn} (expected namespace.collection.role)"
        )

    # Build minimal extra_vars with workloads: [role_fqcn]
    extra_vars = {
        "config": "openshift-workloads",
        "workloads": [run.role_fqcn],
    }

    return SimpleNamespace(
        extra_vars=extra_vars,
        ee_image=getattr(config.workloads, "default_ee_image", None)
        or "quay.io/agnosticd/ee-multicloud:chained-latest",
        scm_ref=None,
        requirements_content=run.requirements_content,
    )


def _resolve_pod_networks(host, project, topo):
    """Resolve runner-pod networking so it can resolve/reach the cluster API
    (``api.<cluster>.local`` via the project dnsmasq). Mirrors the ops pod on
    BOTH providers. Returns ``(networks, dns_nameserver, net_prelude)``:

    - KubeVirt: cluster NAD name(s) + the dnsmasq (``<cidr>.2``) nameserver +
      a ``net_prelude`` of ``ip addr add`` lines (OVN-L2 NADs have no IPAM, so the
      pod must self-assign its lab-net IP before any lookup).
    - troshkad: podman network entries carrying the gateway dnsmasq (``<cidr>.1``);
      podman does IPAM, so ``net_prelude`` is empty.
    """
    if getattr(host, "host_type", None) == "kubevirt-cluster":
        from app.services.deploy_service import (
            _kubevirt_ops_pod_dns,
            _kubevirt_ops_pod_net_ips,
        )
        from app.services.ocp.ops_pod_install import _self_assign_net_ips
        from app.services.ocp.ops_pod_scaffold import ops_pod_network_nads

        cluster_nads, _bmc_nad = ops_pod_network_nads(topo)
        net_ip_assignments, _serving = _kubevirt_ops_pod_net_ips(topo)
        dns = _kubevirt_ops_pod_dns(net_ip_assignments)
        return cluster_nads, dns, _self_assign_net_ips(net_ip_assignments)
    # troshkad: podman networks (IPAM) + gateway dnsmasq; no self-assign prelude.
    # Use a DISTINCT transit IP (.5) — NOT ops_pod_infra_network (.4), which would
    # collide with the (often still-running) ops pod and break the runner's egress.
    from app.services.deploy_topology import _gateway_connected_dns_nameserver
    from app.services.ocp.ops_pod_scaffold import runner_pod_infra_network

    dns = _gateway_connected_dns_nameserver(topo)
    networks = runner_pod_infra_network(project.vni_map or {}, dns_nameserver=dns)
    return networks, dns, ""


def _fail_run(db, run_id, message: str) -> None:
    row = db.get(WorkloadRun, run_id)
    if row is not None:
        row.status = "error"
        row.error = message[:2000]
        row.ended_at = _now()
        db.commit()


_INTERRUPT_MSG = (
    "Interrupted: the worker stopped before this run finished "
    "(node loss, worker restart, or job failure)"
)
_STALE_PENDING_SECONDS = 90


def mark_workload_run_interrupted(run_id: str, message: str | None = None) -> None:
    """Mark a non-terminal WorkloadRun as error/interrupted (RQ failure path)."""
    db = SessionLocal()
    try:
        row = db.get(WorkloadRun, run_id)
        if row is None:
            return
        if row.status in _TERMINAL_STATUSES:
            return
        row.status = "error"
        row.error = (message or _INTERRUPT_MSG)[:2000]
        row.ended_at = _now()
        db.commit()
    finally:
        db.close()


def reconcile_stale_workload_run(db, run: WorkloadRun) -> WorkloadRun:
    """Flip stuck pending/running rows that never got a terminal update.

    Hard node/worker kills skip run_workload_job's except path and RQ may only
    raise AbandonedJobError — leaving status=pending forever. Age-gate pending
    runs that never started; leave healthy running monitors alone.
    """
    if run.status not in ("pending", "running"):
        return run
    if run.status == "running" and run.started_at is not None:
        return run
    created = run.created_at
    if not isinstance(created, datetime.datetime):
        return run
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.UTC)
    age = (_now() - created).total_seconds()
    if age < _STALE_PENDING_SECONDS:
        return run
    _fail_run(db, run.id, _INTERRUPT_MSG)
    db.refresh(run)
    return run


def retry_workload_run(db, run: WorkloadRun, *, owner_id=None) -> WorkloadRun:
    """Enqueue a new run cloning the failed/interrupted one's parameters."""
    if run.status not in ("error", "timeout", "pending", "cancelled"):
        raise ValueError(
            f"Cannot retry run in status {run.status!r} "
            "(only error, timeout, cancelled, or pending)"
        )
    if run.status == "pending" and run.started_at is not None:
        raise ValueError("Cannot retry a pending run that has already started")
    # Supersede a stuck pending/error so the UI stops treating it as inflight.
    if run.status == "pending":
        _fail_run(db, run.id, "Superseded by retry")
    return start_workload_run(
        db,
        project_id=run.project_id,
        kind=run.kind,
        catalog_item=run.catalog_item,
        role_fqcn=run.role_fqcn,
        target_map=run.target_map,
        requirements_content=run.requirements_content,
        ee_image=run.ee_image,
        extra_vars=run.extra_vars,
        owner_id=owner_id or run.owner_id,
    )


def cancel_workload_run(db, run: WorkloadRun) -> WorkloadRun:
    """Stop an in-flight workload: kill the runner pod and mark cancelled.

    Does not continue the template chain — the operator can Resume/Retry later.
    """
    if run.status in _TERMINAL_STATUSES:
        raise ValueError(f"Run is already terminal ({run.status})")
    if run.status not in ("pending", "queued", "running"):
        raise ValueError(f"Cannot cancel run in status {run.status!r}")

    # Mark terminal first so the monitor finalize path won't overwrite as error.
    run.status = "cancelled"
    run.error = "Cancelled by user"
    run.ended_at = _now()
    # Capture whatever log we have so the detail modal isn't empty.
    try:
        if run.project_id and not run.log_ref:
            project = db.get(Project, run.project_id)
            if project and project.host_id:
                host = _host_for_project(db, project)
                tail = _read_runner_pod_logs(host, run.id)
                if tail:
                    run.log_ref = tail[-_LOG_TAIL_BYTES:]
    except Exception:  # noqa: BLE001
        pass
    db.commit()

    _release_workload_monitor_lock(run.id)
    _destroy_runner_pod_best_effort(db, run)
    db.refresh(run)
    return run


def cancel_project_runs(db, project_id: str) -> int:
    """Cancel every non-terminal workload run attached to one project.

    Project delete destroys the namespace and its runner pod. A run left
    active would otherwise vanish under that pod and finalize as an error;
    marking it cancelled first records the log tail it managed to collect.
    """
    from app.models.workload_run import WorkloadRun

    runs = (
        db.query(WorkloadRun)
        .filter(
            WorkloadRun.project_id == project_id,
            WorkloadRun.status.in_(("pending", "queued", "running")),
        )
        .all()
    )
    for run in runs:
        try:
            cancel_workload_run(db, run)
        except ValueError:
            # A concurrent finalizer already made it terminal; nothing to do.
            continue
    return len(runs)


def _destroy_runner_pod_best_effort(db, run: WorkloadRun) -> None:
    """Delete the KubeVirt/troshkad workload-runner for this project."""
    if not run.project_id:
        return
    try:
        project = db.get(Project, run.project_id)
        if not project or not project.host_id:
            return
        host = _host_for_project(db, project)
    except Exception:  # noqa: BLE001
        logger.exception("Cancel %s: resolve host failed", run.id[:8])
        return

    if getattr(host, "host_type", None) == "kubevirt-cluster":
        _destroy_runner_pod_kubevirt(host, run.id)
    else:
        _destroy_runner_pod_troshkad(host, project.id)


def _destroy_runner_pod_kubevirt(host, run_id: str) -> None:
    from kubernetes.client.exceptions import ApiException

    ctx = _runner_pod_kubevirt_ctx(host, run_id)
    if not ctx:
        return
    core_v1, namespace, pod_name = ctx
    try:
        core_v1.delete_namespaced_pod(
            name=pod_name, namespace=namespace, grace_period_seconds=0
        )
    except ApiException as e:
        if e.status != 404:
            logger.warning(
                "Cancel %s: delete pod %s/%s failed: %s",
                run_id[:8],
                namespace,
                pod_name,
                e,
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("Cancel %s: delete pod failed: %s", run_id[:8], e)

    # Config secret is named <pod>-config (ops_pod_scaffold).
    secret_name = f"{pod_name}-config"
    try:
        core_v1.delete_namespaced_secret(name=secret_name, namespace=namespace)
    except Exception:  # noqa: BLE001 — best-effort
        pass


def _destroy_runner_pod_troshkad(host, project_id: str) -> None:
    from app.services.troshkad_client import TroshkadError, start_job, wait_for_job
    from app.services.workloads.pod_launch import _troshkad_runner_pod_name

    pod_name = _troshkad_runner_pod_name(project_id)
    try:
        job_id = start_job(
            host,
            "/pods/destroy",
            {"pod_name": pod_name, "project_id": project_id, "volumes": []},
        )
        wait_for_job(host, job_id, timeout=60)
    except TroshkadError as e:
        logger.warning(
            "Cancel: destroy troshkad runner %s failed: %s", project_id[:8], e
        )


# ── Workload monitor (Plan 2, Task 7) ──────────────────────────────────────

_WORKLOAD_MONITOR_TTL = 120


def _workload_monitor_lock_key(run_id: str) -> str:
    return f"workload-monitor:{run_id}"


def _acquire_workload_monitor_lock(run_id: str) -> bool:
    """True if this caller may run the monitor. Redis SET NX; if Redis is
    unavailable (in-memory, not shared), allow (single-process fallback)."""
    from app.core.redis import get_redis, is_redis_available

    if not is_redis_available():
        return True
    try:
        return bool(
            get_redis().set(
                _workload_monitor_lock_key(run_id),
                "1",
                nx=True,
                ex=_WORKLOAD_MONITOR_TTL,
            )
        )
    except Exception:
        return True


def _refresh_workload_monitor_lock(run_id: str) -> None:
    from app.core.redis import get_redis, is_redis_available

    if not is_redis_available():
        return
    try:
        get_redis().set(
            _workload_monitor_lock_key(run_id), "1", ex=_WORKLOAD_MONITOR_TTL
        )
    except Exception:
        pass


def _release_workload_monitor_lock(run_id: str) -> None:
    from app.core.redis import get_redis, is_redis_available

    if not is_redis_available():
        return
    try:
        get_redis().delete(_workload_monitor_lock_key(run_id))
    except Exception:
        pass


def _detached_host_copy(host_id: str):
    """Return a session-detached Host with all columns eager-loaded.

    Background monitor jobs must never touch the run job's Session — sharing
    the ORM object raises SQLAlchemy "This session is provisioning a new
    connection; concurrent operations are not permitted". Loading every mapped
    column and expunging yields a plain object safe to use off-thread.
    """
    from sqlalchemy import inspect as sa_inspect

    from app.models.host import Host

    s = SessionLocal()
    try:
        host = s.query(Host).filter_by(id=host_id).first()
        if host is not None:
            for col in sa_inspect(host).mapper.column_attrs:
                getattr(host, col.key)  # force-load before detaching
            s.expunge(host)
        return host
    finally:
        s.close()


def parse_workload_progress(log_text: str) -> dict:
    """PURE: extract Ansible task name from log text for progress display.

    Searches for "TASK [role_name : task_description]" patterns and returns
    the most recent task name found. Returns empty dict if no task found.
    """
    # Match "TASK [role : description]" or "TASK [description]"
    # Take the last match (most recent task in the log)
    matches = re.findall(r"TASK \[(.*?)\]", log_text)
    if matches:
        return {"step": matches[-1]}
    return {}


def _enqueue_monitor(host, run_id: str) -> None:
    """Start the workload run monitor as its own RQ job.

    Enqueues a background job that tails the runner pod logs, publishes
    progress, and sets terminal status. One monitor per run across workers
    via Redis lock (acquired here, refreshed by loop, released on exit).
    """
    from app.workers.jobs import job_workload_monitor

    if not _acquire_workload_monitor_lock(run_id):
        logger.info(
            "Workload monitor %s: already running elsewhere, not starting",
            run_id[:8],
        )
        return
    enqueue_job(
        job_workload_monitor,
        run_id,
        host.id,
        job_timeout=14400,
    )


def _start_workload_monitor(host, run_id: str) -> None:
    """Start monitoring a workload run (enqueued RQ job)."""
    _enqueue_monitor(host, run_id)


def _publish_workload_progress(run_id: str, progress: dict) -> None:
    """Publish workload progress to WebSocket channel and persist to DB."""
    from app.core.redis import set_progress
    from app.services.ws_pubsub import notify_project

    payload = {**progress, "run_id": run_id}
    set_progress(f"workload:{run_id}", payload)

    # Get project_id for WebSocket notification
    db = SessionLocal()
    try:
        run = db.get(WorkloadRun, run_id)
        if run and run.project_id:
            notify_project(
                run.project_id, {"type": "workload-progress", "progress": payload}
            )
    finally:
        db.close()


def _get_project_id_for_run(run_id: str) -> str | None:
    """Get project_id from a WorkloadRun (for KubeVirt namespace resolution)."""
    db = SessionLocal()
    try:
        run = db.get(WorkloadRun, run_id)
        return run.project_id if run else None
    finally:
        db.close()


def _read_runner_pod_logs(host, run_id: str) -> str:
    """Read logs from the runner pod via troshkad containers/exec (cat logfile)."""
    if host.host_type == "kubevirt-cluster":
        return _read_runner_logs_kubevirt(host, run_id)
    return _read_runner_logs_troshkad(host, _troshkad_container_for_run(run_id))


def _troshkad_container_for_run(run_id: str) -> str:
    """Full podman container name of the troshkad runner for this run.

    troshkad prefixes a pod's containers (troshka-<pid8>-<pod>-<container>), so the
    monitor must NOT look up the bare "runner" — it won't match /containers/states.
    """
    from app.services.workloads.pod_launch import troshkad_runner_container_name

    project_id = _get_project_id_for_run(run_id) or ""
    return troshkad_runner_container_name(project_id)


def _read_runner_logs_troshkad(host, container_name: str) -> str:
    """[LIVE-ENV] Read runner logs via troshkad `containers/logs` (podman logs).

    Uses `podman logs` (not `exec cat`) because the monitor reads the log at
    FINALIZATION too — when the runner container has EXITED and exec can no longer
    reach it (exec requires a running container). The runner tees its output to
    both stdout and /workdir/run.log, so `podman logs` returns the same content and
    works whether the container is running or stopped. Empty string on failure.
    """
    from app.services.troshkad_client import TroshkadError, start_job, wait_for_job

    try:
        job_id = start_job(
            host,
            "/containers/logs",
            {"container_name": container_name, "tail": 2000},
        )
        job = wait_for_job(host, job_id, timeout=30)
        if job.get("status") == "completed":
            return (job.get("result") or {}).get("logs", "")
    except TroshkadError:
        pass
    return ""


def _sanitize_runner_log_text(text: str) -> str:
    """Drop exec-cat noise when ``/workdir/run.log`` does not exist yet.

    Early in a run (git clone / install_dynamic_dependencies) the logfile has
    not been created — ``cat`` stderr was previously shown as the run log and
    looked like a hard failure even though the playbook was still starting.
    """
    t = (text or "").strip()
    if not t:
        return ""
    if t.startswith("cat:") and "run.log" in t and "No such file" in t:
        return ""
    return text


def _read_runner_logs_kubevirt(host, run_id: str) -> str:
    """[LIVE-ENV] Read runner logs via the k8s Pod logs API.

    Prefer ``read_namespaced_pod_log`` (works after Succeeded/Failed) over
    ``exec cat /workdir/run.log``, which fails once the container has exited —
    that race was emptying ``log_ref`` on finalize for KubeVirt runs.
    Falls back to exec cat while the container is still running if the logs
    API is unavailable.
    """
    ctx = _runner_pod_kubevirt_ctx(host, run_id)
    if not ctx:
        return ""
    core_v1, namespace, pod_name = ctx

    try:
        result = core_v1.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            container="ops",
            tail_lines=20000,
        )
        if isinstance(result, str) and result:
            return result
    except Exception:  # noqa: BLE001
        pass

    from kubernetes.stream import stream as k8s_stream

    try:
        # Prefer test+cat so a missing logfile returns empty stdout (not cat stderr).
        result = k8s_stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container="ops",
            command=[
                "bash",
                "-lc",
                "test -f /workdir/run.log && cat /workdir/run.log || true",
            ],
            stderr=True,
            stdout=True,
            stdin=False,
            tty=False,
            _preload_content=True,
            _request_timeout=35,
        )
        return _sanitize_runner_log_text(result if isinstance(result, str) else "")
    except Exception:  # noqa: BLE001
        logger.warning(
            "Unable to read workload runner log for %s", run_id[:8], exc_info=True
        )
        return ""


def _coalesce_runner_logs(current: str, previous: str) -> str:
    """Prefer the latest non-empty log so finalize does not wipe a good tail."""
    return current or previous or ""


def _persist_workload_log(run_id: str, logs: str) -> None:
    """Checkpoint the bounded tail before a restart or runner replacement."""
    if not logs:
        return
    with SessionLocal() as db:
        run = db.get(WorkloadRun, run_id)
        if run is not None and run.status not in _TERMINAL_STATUSES:
            run.log_ref = logs[-_LOG_TAIL_BYTES:]
            db.commit()


def _runner_pod_kubevirt_ctx(host, run_id: str):
    """Resolve (core_v1, namespace, pod_name) for a KubeVirt runner pod.

    Mirrors _kubevirt_ops_pod_ctx. Returns None if provider missing.
    """
    from app.core.database import SessionLocal
    from app.models.provider import Provider
    from app.services.providers.kubevirt import _get_k8s_clients, _project_ns

    project_id = _get_project_id_for_run(run_id)
    if not project_id:
        return None

    db = SessionLocal()
    try:
        provider = db.query(Provider).filter_by(id=host.provider_id).first()
        if not provider:
            return None
        _, core_v1, _ = _get_k8s_clients(provider)
        namespace = _project_ns(provider, project_id)
    finally:
        db.close()
    return core_v1, namespace, "workload-runner"


def _is_runner_pod_running(host, run_id: str) -> bool:
    """Check if the runner pod/container is still running.

    Mirrors _ops_pod_running: conservative on uncertainty (transient errors
    assume running). Only terminal states (container stopped, pod Succeeded/Failed)
    count as dead.
    """
    if host.host_type == "kubevirt-cluster":
        return _runner_pod_running_kubevirt(host, run_id)
    return _runner_pod_running_troshkad(host, _troshkad_container_for_run(run_id))


# Explicit terminal container states — anything else (running, created, configured,
# starting, or transient/unknown) is treated as still-alive so the monitor doesn't
# finalize during the create→running startup window.
_TROSHKAD_DEAD_STATES = {"exited", "stopped", "died"}


def _runner_pod_running_troshkad(host, container_name: str) -> bool:
    """[LIVE-ENV] Whether the runner container is still alive.

    Mirrors _ops_pod_running: conservative — only an EXPLICIT terminal state
    (exited/stopped/died) counts as dead. A just-started container reports
    "created"/"configured" briefly before "running"; treating those as dead
    finalized runs prematurely. None states (transient API error) → alive.
    """
    from app.services.troshkad_client import get_all_container_states

    states = get_all_container_states(host)
    if states is None:
        return True
    info = states.get(container_name)
    if info is None:
        return True  # not yet registered / transient — do not declare dead
    return str(info.get("state", "")).lower() not in _TROSHKAD_DEAD_STATES


def _runner_pod_running_kubevirt(host, run_id: str) -> bool:
    """[LIVE-ENV] Whether the runner Pod is in Running phase.

    Mirrors _ops_pod_running_kubevirt: conservative (transient API error → True).
    Only terminal phases (Succeeded/Failed) or 404 count as dead.
    """
    from kubernetes.client.exceptions import ApiException

    ctx = _runner_pod_kubevirt_ctx(host, run_id)
    if not ctx:
        return True
    core_v1, namespace, pod_name = ctx
    try:
        pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)
    except ApiException as e:
        return e.status != 404
    except Exception:  # noqa: BLE001
        return True
    phase = str(getattr(getattr(pod, "status", None), "phase", "") or "").lower()
    return phase not in ("succeeded", "failed")


def monitor_workload_run(run_id: str, host_id: str) -> None:
    """[LIVE-ENV loop] Poll runner pod logs and stream workload progress.

    Loops until the pod completes (exits successfully), fails, or times out.
    Each iteration reads logs, extracts progress, publishes updates, and checks
    for terminal conditions. On success sets status=succeeded; on failure sets
    status=error. Always releases the monitor lock before returning.
    """
    import time as _t

    host = _detached_host_copy(host_id)
    if host is None:
        logger.warning(
            "Workload monitor %s: host %s not found; monitor not started",
            run_id[:8],
            str(host_id)[:8],
        )
        _release_workload_monitor_lock(run_id)
        return

    timeout = 7200  # 2 hours
    poll_interval = 15
    deadline = _t.time() + timeout
    last_progress = {}
    last_logs = ""

    while _t.time() < deadline:
        _refresh_workload_monitor_lock(run_id)

        # Exit quietly if the user cancelled (or another path finalized).
        db_check = SessionLocal()
        try:
            row = db_check.get(WorkloadRun, run_id)
            if row is not None and row.status in _TERMINAL_STATUSES:
                _release_workload_monitor_lock(run_id)
                return
            if row is not None:
                last_logs = last_logs or row.log_ref or ""
        finally:
            db_check.close()

        # Read logs and extract progress. Keep the last non-empty tail so a
        # post-exit empty read (KubeVirt exec race) does not wipe finalize.
        logs = _coalesce_runner_logs(_read_runner_pod_logs(host, run_id), last_logs)
        if logs and logs != last_logs:
            _persist_workload_log(run_id, logs)
            last_logs = logs
        progress = parse_workload_progress(logs)

        # Publish if progress changed
        if progress != last_progress:
            _publish_workload_progress(run_id, progress)
            last_progress = progress

        # Check if pod is still running
        pod_running = _is_runner_pod_running(host, run_id)

        if not pod_running:
            # Pod stopped — check exit status to determine success/failure
            terminal_status = _check_runner_pod_exit_status(host, run_id, logs)
            _finalize_workload_run(run_id, terminal_status, logs)
            _release_workload_monitor_lock(run_id)
            return

        _t.sleep(poll_interval)

    # Timeout
    logger.warning("Workload monitor %s: timed out", run_id[:8])
    _finalize_workload_run(
        run_id, "timeout", last_logs + "\nMonitor timeout after 2 hours"
    )
    _release_workload_monitor_lock(run_id)


def _check_runner_pod_exit_status(host, run_id: str, logs: str) -> str:
    """Check pod exit status to determine success or failure.

    Prefers real exit code over log inference. Falls back to log inspection
    only if API check fails.
    """
    if host.host_type == "kubevirt-cluster":
        return _check_exit_status_kubevirt(host, run_id, logs)
    return _check_exit_status_troshkad(host, logs, _troshkad_container_for_run(run_id))


def _check_exit_status_troshkad(host, logs: str, container_name: str) -> str:
    """[LIVE-ENV] Get runner container exit code via troshkad states.

    Mirrors ops-pod exit-code check. Returns "succeeded" if exit_code == 0,
    "error" otherwise. Falls back to log inference on any failure.
    """
    from app.services.troshkad_client import get_all_container_states

    states = get_all_container_states(host)
    if states:
        info = states.get(container_name)
        if info:
            exit_code = info.get("exit_code")
            if exit_code is not None:
                return "succeeded" if exit_code == 0 else "error"
    return _infer_status_from_logs(logs)


def _exit_code_from_container_statuses(container_statuses) -> int | None:
    if not container_statuses:
        return None
    for cs in container_statuses:
        terminated = getattr(getattr(cs, "state", None), "terminated", None)
        if not terminated:
            continue
        exit_code = getattr(terminated, "exit_code", None)
        if exit_code is not None:
            return exit_code
    return None


def _check_exit_status_kubevirt(host, run_id: str, logs: str) -> str:
    """[LIVE-ENV] Get runner Pod exit code via k8s container status.

    Reads pod.status.container_statuses[0].state.terminated.exit_code. Returns
    "succeeded" if 0, "error" otherwise. Falls back to log inference on failure.
    """
    ctx = _runner_pod_kubevirt_ctx(host, run_id)
    if not ctx:
        return _infer_status_from_logs(logs)
    core_v1, namespace, pod_name = ctx
    try:
        pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)
        container_statuses = getattr(
            getattr(pod, "status", None), "container_statuses", None
        )
        exit_code = _exit_code_from_container_statuses(container_statuses)
        if exit_code is not None:
            return "succeeded" if exit_code == 0 else "error"
    except Exception:  # noqa: BLE001
        pass
    return _infer_status_from_logs(logs)


def _infer_status_from_logs(logs: str) -> str:
    """Infer status from log content when API checks unavailable."""
    # Look for common Ansible success/failure markers
    # Require PLAY RECAP presence AND no failed=[1-9]+ to infer success
    if "PLAY RECAP" in logs and not re.search(r"failed=[1-9]\d*", logs):
        return "succeeded"
    if "fatal:" in logs or "ERROR" in logs:
        return "error"
    return "error"


def _finalize_workload_run(run_id: str, status: str, error_or_logs: str) -> None:
    """Set terminal status on WorkloadRun."""
    db = SessionLocal()
    project_id = None
    role_fqcn = None
    try:
        run = db.get(WorkloadRun, run_id)
        if run is not None:
            if run.status in _TERMINAL_STATUSES:
                # User cancel (or prior finalize) wins — do not overwrite.
                return
            run.status = status
            run.ended_at = _now()
            run.log_ref = (error_or_logs or run.log_ref or "")[-_LOG_TAIL_BYTES:]
            if status == "error" or status == "timeout":
                run.error = error_or_logs[:2000]
            project_id = run.project_id
            role_fqcn = run.role_fqcn
            db.commit()
            logger.info("Workload run %s finalized: %s", run_id[:8], status)
    finally:
        db.close()

    # Continue ordered template workloads: after success of role N, start N+1.
    if status == "succeeded" and project_id:
        try:
            from app.services.workloads.template_workloads import (
                maybe_enqueue_template_workloads,
                stamp_run_once_role_done,
            )

            if role_fqcn:
                stamp_run_once_role_done(project_id, role_fqcn)

            maybe_enqueue_template_workloads(project_id)
        except Exception:  # noqa: BLE001
            logger.exception(
                "Template workload chain continue failed for %s", project_id[:8]
            )


def get_workload_log(db, run) -> str:
    """Return the runner log: persisted tail for terminal/orphan runs, live otherwise."""
    if run.status in _TERMINAL_STATUSES or not run.project_id:
        return run.log_ref or ""
    try:
        project = db.get(Project, run.project_id)
        if not project or not project.host_id:
            return run.log_ref or ""
        host = _host_for_project(db, project)
        return _read_runner_pod_logs(host, run.id) or run.log_ref or ""
    except Exception:  # noqa: BLE001 — transient pod-read failure → persisted tail
        return run.log_ref or ""


def _should_validate_inventory(target_map) -> bool:
    """Skip the whole-project AnsibleGroup contract only for cluster-only runs."""
    return (target_map or {}).get("mode") != "cluster"


def _enqueue_monitor_by_ids(run_id: str, host_id: str) -> None:
    """Enqueue monitor given run_id and host_id (for resume)."""
    from app.workers.jobs import job_workload_monitor

    if not _acquire_workload_monitor_lock(run_id):
        logger.info(
            "Workload monitor %s: already running elsewhere, not resuming",
            run_id[:8],
        )
        return
    enqueue_job(
        job_workload_monitor,
        run_id,
        host_id,
        job_timeout=14400,
    )


def resume_workload_monitors() -> None:
    """[worker startup] Re-attach monitors for stranded workload runs.

    Covers workload runs stuck at status='running' (a prior worker died
    mid-run, leaving no finalization). The per-run lock makes this safe
    across all worker processes. The monitor is idempotent: it re-reads
    logs and finalizes if the run already completed.
    """
    from sqlalchemy import text

    db = SessionLocal()
    try:
        # Use a raw query to avoid UUID conversion issues in test DB
        result = db.execute(
            text(
                "SELECT wr.id, p.host_id "
                "FROM workload_runs wr "
                "JOIN projects p ON wr.project_id = p.id "
                "WHERE wr.status = 'running' AND p.host_id IS NOT NULL"
            )
        )
        for row in result:
            try:
                run_id = str(row[0])
                host_id = str(row[1])
                logger.info("Resuming workload monitor for %s", run_id[:8])
                _enqueue_monitor_by_ids(run_id, host_id)
            except Exception as exc:
                logger.exception("Failed to resume monitor: %s", exc)
                continue
    except Exception:
        logger.exception("resume_workload_monitors failed")
    finally:
        db.close()


def prune_workload_runs(
    db, *, retention_days: int, now: datetime.datetime | None = None
) -> int:
    """Delete terminal WorkloadRun records older than the retention window.

    Deletes runs with status in ("succeeded", "error", "timeout") and ended_at
    older than (now - retention_days). Never deletes running or pending runs.
    Returns count of deleted runs.

    Args:
        db: SQLAlchemy session.
        retention_days: Number of days to retain terminal runs.
        now: Reference time (defaults to UTC now if not provided).

    Returns:
        Number of WorkloadRun records deleted.
    """
    if now is None:
        now = _now()

    cutoff = now - datetime.timedelta(days=retention_days)

    runs_to_delete = (
        db.query(WorkloadRun)
        .filter(
            WorkloadRun.status.in_(("succeeded", "error", "timeout", "cancelled")),
            WorkloadRun.ended_at < cutoff,
        )
        .all()
    )

    count = len(runs_to_delete)
    for run in runs_to_delete:
        db.delete(run)
    if count > 0:
        db.commit()
        logger.info(
            "Pruned %d WorkloadRun records older than %d days", count, retention_days
        )

    return count
