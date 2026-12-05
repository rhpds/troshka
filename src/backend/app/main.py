import os

# macOS: must be set before any threads start — otherwise subprocess.Popen from
# the running backend (e.g. app_updater restart) can abort the whole process.
os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")

from app.core.crash_report import install_crash_reporting

install_crash_reporting()

import faulthandler
import logging
import signal
import sys
import time

faulthandler.enable()
faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("uvicorn.access").handlers = []
logging.getLogger("uvicorn.access").propagate = True

from contextlib import asynccontextmanager
from datetime import UTC
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.core.auth import require_role
from app.core.config import config
from app.core.database import init_db

logger = logging.getLogger(__name__)

init_db()

from app.models.user import User  # noqa: E402

AdminUser = Annotated[User, Depends(require_role("admin"))]


def _startup_clear_health_monitors():
    """Clear stale OCP health monitor set entries from previous pod."""
    from app.core.redis import is_redis_available

    if not is_redis_available():
        return
    try:
        from app.core.redis import get_redis

        r = get_redis()
        r.delete("deploy:health_monitors")
        logger.info("Startup: cleared health monitor set")
    except Exception:
        pass


def _is_stale_abandoned_job(j, now_utc) -> bool:
    """Return True if the abandoned job ended more than 1 hour ago."""

    job_ended = j.ended_at
    if not job_ended:
        return False
    if job_ended.tzinfo is None:
        job_ended = job_ended.replace(tzinfo=UTC)
    return (now_utc - job_ended).total_seconds() > 3600


def _should_discard_for_project(j, db) -> bool:
    """Return True if the job's project is gone or no longer in a transient state."""
    from app.models.project import Project

    pid = j.meta.get("project_id")
    if not pid:
        return False
    proj = db.get(Project, pid)
    if not proj:
        return True
    return proj.state not in ("deploying", "starting", "stopping", "reconfiguring")


def _handle_abandoned_job(j, registry, db, now_utc):
    """Process a single abandoned job: discard if stale/irrelevant, otherwise re-queue."""
    if "AbandonedJobError" not in str(j.exc_info or ""):
        return

    func_label = (j.func_name or "unknown").split(".")[-1]
    jid = j.id

    if _is_stale_abandoned_job(j, now_utc):
        logger.info(
            "Startup: discarding stale abandoned job %s (%s)",
            jid[:8],
            func_label,
        )
        registry.remove(j)
        j.delete()
        return

    if _should_discard_for_project(j, db):
        pid = j.meta.get("project_id", "")
        logger.info(
            "Startup: discarding abandoned job %s — project %s not applicable",
            jid[:8],
            pid[:8] if pid else "none",
        )
        registry.remove(j)
        j.delete()
        return

    logger.warning(
        "Startup: re-queuing abandoned job %s (%s)",
        jid[:8],
        func_label,
    )
    registry.remove(j)
    j.requeue()


def _startup_recover_abandoned_jobs():
    """Clean up abandoned RQ jobs (workers killed during rollout)."""
    from app.core.redis import is_redis_available

    if not is_redis_available():
        return
    try:
        from datetime import datetime

        from rq import Queue
        from rq.job import Job

        from app.core.database import SessionLocal
        from app.core.redis import get_redis_raw

        r = get_redis_raw()
        db = SessionLocal()
        try:
            now_utc = datetime.now(UTC)
            for qname in ["project_lifecycle", "host_lifecycle", "default"]:
                q = Queue(qname, connection=r)
                registry = q.failed_job_registry
                abandoned_ids = registry.get_job_ids()
                for jid in abandoned_ids:
                    try:
                        j = Job.fetch(jid, connection=r)
                        _handle_abandoned_job(j, registry, db, now_utc)
                    except Exception:
                        pass
        finally:
            db.close()
    except Exception:
        logger.warning("Startup: failed to check abandoned jobs")


def _project_has_active_rq_job(project_id: str) -> bool:
    from app.core.redis import get_job_info, is_redis_available

    if not is_redis_available():
        return False
    job_info = get_job_info(project_id)
    return bool(job_info and job_info.get("status") in ("queued", "started"))


def _resume_or_skip_deploying(project, enqueue_job) -> None:
    """Resume a crash-interrupted deploy (or skip if an RQ job is already active)."""
    if _project_has_active_rq_job(project.id):
        logger.info(
            "Startup: project %s (%s) has active RQ job, skipping resume",
            project.name,
            project.id[:8],
        )
        return
    from app.services import quota_accounting, quota_operations

    if quota_accounting.quotas_enabled():
        try:
            quota_operations.recover(project.id)
        except quota_operations.AccountingUnavailable:
            logger.warning(
                "Quota operation for %s requires reconciliation; no duplicate deployment issued",
                project.id,
            )
        return
    logger.info(
        "Startup: resuming deploy for %s (%s) from step '%s'",
        project.name,
        project.id[:8],
        project.deploy_step,
    )
    from app.core.redis import DEPLOY_JOB_TIMEOUT
    from app.services.deploy_service import deploy_project_async

    enqueue_job(
        deploy_project_async,
        project.id,
        resume_from=project.deploy_step,
        job_timeout=DEPLOY_JOB_TIMEOUT,
    )


def _project_has_native_handoff(db, project) -> bool:
    from app.core.redis import get_job_info, is_redis_available
    from app.services.native_managed_deploy import has_pending_handoff

    if project.state != "deploying":
        return False
    job_info = get_job_info(project.id) if is_redis_available() else None
    return has_pending_handoff(db, project, (job_info or {}).get("status") or "")


def _handle_stuck_project(db, project, enqueue_job, delete_progress) -> None:
    if _project_has_native_handoff(db, project):
        return  # The original worker handed ownership to durable reconciliation.
    old_state = project.state
    if old_state == "deploying" and project.deploy_step:
        _resume_or_skip_deploying(project, enqueue_job)
        return
    if _project_has_active_rq_job(project.id):
        logger.info(
            "Startup: project %s (%s) has active RQ job, skipping",
            project.name,
            project.id[:8],
        )
        return
    _reset_stuck_project_to_error(project, old_state, delete_progress)


def _startup_reset_stuck_projects():
    """Reset projects stuck in transient states from a previous crash/restart."""
    from app.core.database import SessionLocal
    from app.core.redis import enqueue_job
    from app.models.project import Project
    from app.services.deploy_service import _delete_deploy_progress

    db = SessionLocal()
    try:
        stuck = (
            db.query(Project)
            .filter(
                Project.state.in_(
                    ("deploying", "reconfiguring", "starting", "stopping")
                )
            )
            .all()
        )
        for p in stuck:
            _handle_stuck_project(db, p, enqueue_job, _delete_deploy_progress)
        if stuck:
            db.commit()
    finally:
        db.close()


def _reset_stuck_project_to_error(project, old_state: str, delete_progress) -> None:
    """Mark a crash-interrupted project as error and clear leftover deploy progress."""
    logger.warning(
        "Startup: resetting stuck project %s (%s) from %s to error",
        project.name,
        project.id[:8],
        old_state,
    )
    project.state = "error"
    project.deploy_error = f"Server restarted while project was {old_state}"
    delete_progress(project.id)


def _startup_reset_stuck_hosts():
    """Reset hosts stuck in transient agent states from a previous crash/restart."""
    from app.core.database import SessionLocal
    from app.models.host import Host

    db = SessionLocal()
    try:
        stuck_hosts = (
            db.query(Host)
            .filter(
                Host.agent_status.in_(("waiting_ssh", "installing", "install_failed"))
            )
            .all()
        )
        for h in stuck_hosts:
            logger.warning(
                "Startup: resetting stuck host %s agent_status from %s to disconnected",
                h.id[:8],
                h.agent_status,
            )
            h.agent_status = "disconnected"
        if stuck_hosts:
            db.commit()
    finally:
        db.close()


def _startup_resume_pattern_captures():
    """Resume stuck pattern captures."""
    from app.core.database import SessionLocal
    from app.core.redis import enqueue_job
    from app.models.pattern import Pattern

    db = SessionLocal()
    try:
        stuck_patterns = db.query(Pattern).filter(Pattern.state == "capturing").all()
        for pat in stuck_patterns:
            logger.info(
                "Startup: resuming pattern capture %s (%s)",
                pat.name,
                pat.id[:8],
            )
            from app.services.pattern_service import capture_pattern_disks

            enqueue_job(capture_pattern_disks, pat.id, pat.source_project_id, False)
    finally:
        db.close()


def _resume_creating_pools(db, enqueue_job, provider_model):
    """Resume FSx pollers for pools stuck in 'creating' state."""
    from app.models.storage_pool import StoragePool

    creating_pools = (
        db.query(StoragePool).filter(StoragePool.status == "creating").all()
    )
    for pool in creating_pools:
        if not pool.fsx_filesystem_id:
            logger.warning(
                "Startup: pool %s stuck in creating with no FSx ID, marking error",
                pool.name,
            )
            pool.status = "error"
            continue
        provider = db.get(provider_model, pool.provider_id)
        if not provider:
            continue
        creds = provider.get_credentials()
        from app.services.storage_pool_service import (
            _poll_fsx_until_available,
        )

        logger.info(
            "Startup: resuming FSx poller for pool %s (%s)",
            pool.name,
            pool.fsx_filesystem_id,
        )
        enqueue_job(
            _poll_fsx_until_available,
            pool.id,
            creds,
            provider.default_region,
            pool.fsx_filesystem_id,
            queue_name="host_lifecycle",
        )


def _sync_shared_pool_sg_rules(db, provider_model):
    """Ensure SG rules are up-to-date for all available shared-fsx pools."""
    from app.models.storage_pool import StoragePool
    from app.services.storage_pool_service import add_sg_rules_for_shared_storage

    available_pools = (
        db.query(StoragePool)
        .filter(StoragePool.status == "available", StoragePool.mode == "shared-fsx")
        .all()
    )
    for pool in available_pools:
        provider = db.get(provider_model, pool.provider_id)
        if not provider or not provider.security_group_id:
            continue
        try:
            creds = provider.get_credentials()
            add_sg_rules_for_shared_storage(
                creds,
                provider.default_region or "",
                provider.security_group_id,
            )
            logger.info("Startup: synced SG rules for pool %s", pool.name)
        except Exception as e:
            logger.warning(
                "Startup: failed to sync SG rules for pool %s: %s", pool.name, e
            )


def _retry_stuck_pattern_buffer_installs(db, enqueue_job, host_model):
    """Retry agent install on pattern buffer hosts that are active but disconnected."""
    from app.models.storage_pool import StoragePool

    pb_pools = (
        db.query(StoragePool).filter(StoragePool.worker_host_id.isnot(None)).all()
    )
    for pool in pb_pools:
        pb_host = db.query(host_model).filter_by(id=pool.worker_host_id).first()
        if (
            pb_host
            and pb_host.state == "active"
            and pb_host.agent_status != "connected"
        ):
            logger.info(
                "Startup: retrying agent install on pattern buffer %s for pool %s",
                pb_host.id[:8],
                pool.name,
            )
            enqueue_job(
                _retry_pb_agent_install,
                pb_host.id,
                pool.id,
                queue_name="host_lifecycle",
            )


def _startup_resume_storage_pools():
    """Resume storage pool operations, sync SG rules, and retry pattern buffer installs."""
    from app.core.database import SessionLocal
    from app.core.redis import enqueue_job
    from app.models.host import Host
    from app.models.provider import Provider

    db = SessionLocal()
    try:
        _resume_creating_pools(db, enqueue_job, Provider)
        _sync_shared_pool_sg_rules(db, Provider)
        _retry_stuck_pattern_buffer_installs(db, enqueue_job, Host)
        db.commit()
    finally:
        db.close()


def _startup_sync_obc_credentials():
    """Sync OBC S3 credentials from each KubeVirt cluster into provider records."""
    from app.core.database import SessionLocal
    from app.models.provider import Provider

    db = SessionLocal()
    try:
        providers = (
            db.query(Provider)
            .filter(
                Provider.type.in_(("kubevirt", "kubevirt_native", "ocpvirt")),
                Provider.state == "active",
            )
            .all()
        )
        for provider in providers:
            try:
                from app.services.s3_storage import sync_provider_obc_credentials

                sync_provider_obc_credentials(provider)
            except Exception:
                logger.debug(
                    "OBC sync skipped for %s (cluster may be unreachable)",
                    provider.name,
                )
        db.commit()
    except Exception:
        logger.debug("OBC credential sync failed", exc_info=True)
    finally:
        db.close()


def _run_deferred_startup():
    """Startup work that does remote I/O (k8s / cloud APIs).

    These hooks must NOT run on the FastAPI lifespan path: a single unreachable
    provider cluster makes their synchronous calls retry with backoff, which
    would block uvicorn from binding the port for minutes. Each hook handles its
    own errors; guard again defensively so one failure can't skip the rest.
    """
    from app.core.lifecycle import audit
    from app.services.app_updater import resolve_mode

    hooks = [_startup_resume_storage_pools]
    if resolve_mode() != "dev":
        hooks.append(_startup_sync_obc_credentials)
    else:
        audit("deferred _startup_sync_obc_credentials: skipped (dev mode)")

    for hook in hooks:
        try:
            t = time.monotonic()
            audit(f"deferred {hook.__name__}: begin")
            hook()
            audit(f"deferred {hook.__name__}: done ({time.monotonic() - t:.2f}s)")
        except Exception:
            audit(f"deferred {hook.__name__}: failed")
            logger.warning(
                "Deferred startup hook %s failed", hook.__name__, exc_info=True
            )


def _start_deferred_startup():
    """Run the remote-I/O startup hooks in a background daemon thread so they
    never block the port bind (mirrors start_operator_updater)."""
    import threading

    threading.Thread(
        target=_run_deferred_startup, daemon=True, name="deferred-startup"
    ).start()


@asynccontextmanager
async def lifespan(app):
    import asyncio

    from app.core.lifecycle import (
        audit,
        install_signal_audit,
        run_startup_step,
        start_heartbeat,
    )
    from app.core.redis import get_redis
    from app.services.health_poller import start_health_poller
    from app.services.project_timer import start_project_timer
    from app.services.workload_timer import start_workload_timer
    from app.services.ws_pubsub import (
        set_event_loop,
        start_redis_listener,
        start_state_poller,
    )

    audit("lifespan startup begin")
    install_signal_audit()
    start_heartbeat()

    set_event_loop(asyncio.get_running_loop())

    # Initialize Redis connection
    try:
        r = get_redis()
        r.ping()
        logger.info("Redis connected")
    except Exception as e:
        logger.warning("Redis not available — falling back to local-only mode: %s", e)

    from app.services.agent_ca_service import ensure_agent_ca

    ensure_agent_ca()

    start_health_poller()
    start_project_timer()
    start_workload_timer()
    from app.services.metering_service import start_metering_poll

    start_metering_poll()
    start_state_poller()
    start_redis_listener()
    from app.services.quota_enforcement import start_enforcement_poll

    start_enforcement_poll()

    from app.services.operator_updater import start_operator_updater

    start_operator_updater()

    from app.services.app_updater import start_app_updater

    start_app_updater()

    run_startup_step("clear_health_monitors", _startup_clear_health_monitors)
    run_startup_step("recover_abandoned_jobs", _startup_recover_abandoned_jobs)
    run_startup_step("reset_stuck_projects", _startup_reset_stuck_projects)
    run_startup_step("reset_stuck_hosts", _startup_reset_stuck_hosts)
    run_startup_step("resume_pattern_captures", _startup_resume_pattern_captures)

    # Remote-I/O hooks run in the background so an unreachable provider cluster
    # can't block the port bind (see _run_deferred_startup).
    _start_deferred_startup()

    from app.services.database_access import start_access_bootstrap

    access_bootstrap_stop = start_access_bootstrap()
    from app.services.native_collection_jobs import start_collection_dispatcher

    collection_dispatch_stop = start_collection_dispatcher()

    from app.services.assistant.retention import start_retention

    assistant_retention_stop = start_retention()

    audit("lifespan startup complete")
    yield

    audit("lifespan shutdown begin")
    access_bootstrap_stop.set()
    collection_dispatch_stop.set()
    assistant_retention_stop.set()
    # Shutdown
    from app.core.redis import close_redis

    close_redis()
    audit("lifespan shutdown complete")


def _resolve_pool_nfs_config(pool) -> tuple:
    """Extract NFS server and path from a storage pool's endpoint config."""
    if pool.fsx_dns_name:
        return pool.fsx_dns_name, "/fsx"
    endpoint = pool.azure_file_share_url or pool.nfs_endpoint
    if endpoint:
        parts = endpoint.split(":", 1)
        return parts[0], parts[1] if len(parts) > 1 else "/"
    return "", ""


def _resolve_pool_tls_certs(pool, host) -> tuple:
    """Sign a host TLS cert from the pool CA, returning (cert, key, ca) PEM strings."""
    if not pool.ca_cert or not pool.ca_key:
        return "", "", ""
    from app.services.storage_pool_service import sign_host_cert

    cert_pem, key_pem = sign_host_cert(
        pool.ca_cert,
        pool.ca_key,
        host.ip_address or "",
        host.private_ip or "",
    )
    return cert_pem, key_pem, pool.ca_cert


def _retry_pb_agent_install(host_id: str, pool_id: str):
    """Retry agent install on a pattern buffer host that got stuck."""
    from app.core.database import SessionLocal
    from app.models.host import Host
    from app.models.storage_pool import StoragePool
    from app.services.agent_deployer import (
        AgentDeployConfig,
        deploy_agent,
        get_provider_data_disk,
        get_provider_ssh_port,
        get_provider_ssh_user,
        wait_for_ssh,
    )

    db = SessionLocal()
    try:
        host = db.query(Host).filter_by(id=host_id).first()
        pool = db.query(StoragePool).filter_by(id=pool_id).first()
        if not host or not pool or not pool.provider:
            return

        provider = pool.provider
        ssh_user = get_provider_ssh_user(provider.type)
        ssh_host = host.ip_address
        ssh_port = get_provider_ssh_port(provider.type)

        if not wait_for_ssh(
            ssh_host or "",
            host.private_key or "",
            port=ssh_port,
            ssh_user=ssh_user,
            timeout=120,
        ):
            logger.warning("PB retry: SSH not available on %s", host_id[:8])
            return

        data_disk = get_provider_data_disk(provider.type)
        storage_mode = (
            "shared"
            if pool.nfs_endpoint or pool.fsx_dns_name or pool.azure_file_share_url
            else "local"
        )
        cert_pem, key_pem, ca_pem = _resolve_pool_tls_certs(pool, host)
        nfs_server, nfs_path = _resolve_pool_nfs_config(pool)

        from app.services.agent_ca_service import get_agent_ca_cert

        deploy_agent(
            ssh_host or "",
            host.private_key or "",
            host_id=host_id,
            config=AgentDeployConfig(
                storage_mode=storage_mode,
                host_cert=cert_pem,
                host_key=key_pem,
                ca_cert=ca_pem,
                ssh_port=ssh_port,
                ssh_user=ssh_user,
                data_disk_device=data_disk,
                nfs_server=nfs_server,
                nfs_path=nfs_path,
                nfs_port=pool.nfs_port or 0,
                agent_ca_cert=get_agent_ca_cert(),
            ),
        )
        logger.info("PB retry: agent installed on %s", host_id[:8])
    except Exception:
        logger.exception("PB retry: failed for %s", host_id[:8])
    finally:
        db.close()


app = FastAPI(
    title=config.app.name,
    description="Nested VM Environment Builder",
    version="0.1.2",
    root_path=config.app.root_path,
    lifespan=lifespan,
)

from app.core.rate_limit import RateLimitMiddleware  # noqa: E402

app.add_middleware(RateLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from app.api import admin_settings as admin_settings_routes  # noqa: E402
from app.api import api_keys as api_key_routes  # noqa: E402
from app.api import auth as auth_routes  # noqa: E402
from app.api import disks as disk_routes  # noqa: E402
from app.api import dns_providers as dns_provider_routes  # noqa: E402
from app.api import eips as eip_routes  # noqa: E402
from app.api import group_metering as group_metering_routes  # noqa: E402
from app.api import groups as group_routes  # noqa: E402
from app.api import hosts as host_routes  # noqa: E402
from app.api import library as library_routes  # noqa: E402
from app.api import metering as metering_routes  # noqa: E402
from app.api import networks as network_routes  # noqa: E402
from app.api import ocp_versions as ocp_version_routes  # noqa: E402
from app.api import patterns as pattern_routes  # noqa: E402
from app.api import portal as portal_routes  # noqa: E402
from app.api import projects as project_routes  # noqa: E402
from app.api import providers as provider_routes  # noqa: E402
from app.api import quotas as quota_routes  # noqa: E402
from app.api import registry_credential_routes as registry_cred_routes  # noqa: E402
from app.api import storage_pools as storage_pool_routes  # noqa: E402
from app.api import templates as template_routes  # noqa: E402
from app.api import updates as update_routes  # noqa: E402
from app.api import users as user_routes  # noqa: E402
from app.api import vms as vm_routes  # noqa: E402
from app.api import workloads as workload_routes  # noqa: E402
from app.api import ws as ws_routes  # noqa: E402

_API_PREFIX = "/api/v1"

# NOTE: project-scoped API key default-deny is enforced globally inside
# get_current_user (see app/core/auth._enforce_scoped_key_access), so every
# authenticated route is covered without per-router opt-in. The /ws websocket,
# which bypasses HTTP dependencies, enforces the denial inline.
app.include_router(auth_routes.router, prefix=_API_PREFIX)
from app.api import assistant as assistant_routes

app.include_router(assistant_routes.router, prefix=_API_PREFIX)
app.include_router(project_routes.router, prefix=_API_PREFIX)
app.include_router(vm_routes.router, prefix=_API_PREFIX)
app.include_router(network_routes.router, prefix=_API_PREFIX)
app.include_router(ocp_version_routes.router, prefix=_API_PREFIX)
app.include_router(disk_routes.router, prefix=_API_PREFIX)
app.include_router(api_key_routes.router, prefix=_API_PREFIX)
app.include_router(host_routes.router, prefix=_API_PREFIX)
app.include_router(provider_routes.router, prefix=_API_PREFIX)
app.include_router(library_routes.router, prefix=_API_PREFIX)
app.include_router(metering_routes.router, prefix=_API_PREFIX)
app.include_router(group_routes.router, prefix=_API_PREFIX)
app.include_router(quota_routes.router, prefix=_API_PREFIX)
app.include_router(group_metering_routes.router, prefix=_API_PREFIX)
app.include_router(pattern_routes.router, prefix=_API_PREFIX)
app.include_router(eip_routes.router, prefix=_API_PREFIX)
app.include_router(workload_routes.router, prefix=_API_PREFIX)
app.include_router(ws_routes.router)
app.include_router(storage_pool_routes.router, prefix=_API_PREFIX)
app.include_router(dns_provider_routes.router, prefix=_API_PREFIX)
app.include_router(admin_settings_routes.router, prefix=_API_PREFIX)
app.include_router(portal_routes.router, prefix=_API_PREFIX)
app.include_router(template_routes.router, prefix=_API_PREFIX)
app.include_router(registry_cred_routes.router, prefix=_API_PREFIX)
app.include_router(user_routes.router, prefix=_API_PREFIX)
app.include_router(update_routes.router, prefix=_API_PREFIX)


def custom_openapi():
    """Inject TroshkaTemplate JSON Schema into the generated OpenAPI document."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    from app.services.template_schema import load_template_schema

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    components = openapi_schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    try:
        schemas["TroshkaTemplate"] = load_template_schema()
    except FileNotFoundError:
        logger.warning("TroshkaTemplate schema file missing; OpenAPI omit")
    # Point import-template request body at TroshkaTemplate when present.
    paths = openapi_schema.get("paths") or {}
    import_path = paths.get(f"{_API_PREFIX}/projects/{{project_id}}/import-template")
    if import_path and "TroshkaTemplate" in schemas:
        post = import_path.get("post") or {}
        post["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["template_yaml"],
                        "properties": {
                            "template_yaml": {
                                "$ref": "#/components/schemas/TroshkaTemplate"
                            }
                        },
                    }
                }
            },
        }
        import_path["post"] = post
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi


@app.get(f"{_API_PREFIX}/health")
def health_check():
    return {"status": "healthy", "app": config.app.name, "version": "0.1.2"}


@app.get(f"{_API_PREFIX}/ocp/versions")
def ocp_versions():
    """Creation-form compatibility shape, backed by the same release catalog as canvas."""
    from app.api.ocp_versions import list_ocp_versions

    return [
        {
            "channel": (
                "dev-preview"
                if v.support == "Dev Preview"
                else "stable-" + ".".join(v.name.split(".")[:2])
            ),
            "minor": v.name,
            "latest": v.name,
            "count": 1,
        }
        for v in list_ocp_versions().versions
    ]


@app.get(f"{_API_PREFIX}/debug/threads")
def debug_threads(user: AdminUser):
    import threading

    threads = []
    for t in threading.enumerate():
        threads.append({"name": t.name, "daemon": t.daemon, "alive": t.is_alive()})
    return {"count": len(threads), "threads": threads}


_SCALING_CACHE_TTL = 10.0
_scaling_cache: dict = {"at": 0.0, "value": None, "valid": False}


def _invalidate_scaling_cache():
    """Force the next queue-status call to re-read the scaling facts."""
    _scaling_cache.update(at=0.0, value=None, valid=False)


def _collect_scaling_info():
    """Cached ``worker_scaling_status()``; ``None`` off-cluster/on error.

    Each live read costs 4 Kubernetes Deployment GETs plus a Postgres
    ``SHOW max_connections`` — far too much for a page that polls every 5s.
    """
    now = time.monotonic()
    if _scaling_cache["valid"] and now - _scaling_cache["at"] < _SCALING_CACHE_TTL:
        return _scaling_cache["value"]
    try:
        from app.services.worker_scaling import worker_scaling_status

        value = worker_scaling_status()
    except Exception:  # noqa: BLE001
        value = None
    _scaling_cache.update(at=now, value=value, valid=True)
    return value


def _collect_queue_info(r):
    """Collect depth/status info for each RQ queue."""
    from rq import Queue

    queues_info = []
    for qname in [
        "project_lifecycle",
        "host_lifecycle",
        "default",
        "native_cleanup",
        "native_collection",
        "native_readiness",
    ]:
        try:
            q = Queue(qname, connection=r)
            queues_info.append(
                {
                    "name": qname,
                    "queued": q.count,
                    "started": q.started_job_registry.count,
                    "failed": q.failed_job_registry.count,
                    "deferred": q.deferred_job_registry.count,
                }
            )
        except Exception:
            queues_info.append({"name": qname, "error": "could not read queue"})
    return queues_info


_WORKER_CACHE_TTL = 6.0
_worker_cache: dict = {"at": 0.0, "value": None, "valid": False}


def _collect_worker_info_cached(r):
    """Short-TTL cache around ``_collect_worker_info``.

    Every worker costs three Redis round-trips (its hash, its state, its current
    job id). With a 100-replica fleet that is ~400 round-trips per request, which
    became the whole cost of this endpoint once the keyspace walk was removed:
    rq builds one Worker object per replica, so it is CPU-bound in the API
    process, not Redis. The admin page polls every 5s, so the window must exceed
    that poll or every request misses.
    """
    now = time.monotonic()
    if _worker_cache["valid"] and now - _worker_cache["at"] < _WORKER_CACHE_TTL:
        return _worker_cache["value"]
    value = _collect_worker_info(r)
    _worker_cache.update(at=now, value=value, valid=True)
    return value


def _collect_worker_info(r):
    """Collect status info for all RQ workers."""
    from rq import Worker

    workers = []
    try:
        for w in Worker.all(connection=r):
            cj = w.get_current_job()
            info: dict = {
                "name": w.name,
                "state": w.get_state(),
                "queues": [q.name for q in w.queues],
                "current_job": str(w.get_current_job_id() or ""),
                "current_queue": cj.origin if cj else "",
                "current_func": (str(cj.func_name or "").split(".")[-1] if cj else ""),
                "successful_count": w.successful_job_count,
                "failed_count": w.failed_job_count,
                "total_working_time": w.total_working_time,
            }
            if cj:
                meta = cj.meta or {}
                info["current_project"] = (meta.get("project_id") or "")[:8]
                info["current_host"] = (meta.get("host_id") or "")[:8]
            workers.append(info)
    except Exception:
        pass
    return workers


_INFLIGHT_SCAN_COUNT = 1000


def _seed_inflight_index(r_str):
    """Index inflight host ids once, from a bounded SCAN.

    Only runs when the index key is absent (first request after deploying this
    code, or after a Redis flush). Bounded COUNT keeps even that walk to ~N/1000
    round-trips instead of one per 10 keys.
    """
    from app.services.placement import (
        INFLIGHT_DEPLOY_PREFIX,
        INFLIGHT_INDEX_KEY,
        INFLIGHT_INDEX_SENTINEL,
    )

    prefix_len = len(INFLIGHT_DEPLOY_PREFIX)
    host_ids = [
        str(key)[prefix_len:]
        for key in r_str.scan_iter(
            f"{INFLIGHT_DEPLOY_PREFIX}*", count=_INFLIGHT_SCAN_COUNT
        )
    ]
    r_str.sadd(INFLIGHT_INDEX_KEY, *(host_ids or [INFLIGHT_INDEX_SENTINEL]))
    return host_ids


def _inflight_host_ids(r_str):
    """Host ids currently tracked as in-flight (no keyspace walk in steady state)."""
    from app.services.placement import INFLIGHT_INDEX_KEY, INFLIGHT_INDEX_SENTINEL

    members = list(r_str.smembers(INFLIGHT_INDEX_KEY) or [])
    host_ids = sorted(m for m in members if m != INFLIGHT_INDEX_SENTINEL)
    if members:
        return host_ids
    return _seed_inflight_index(r_str)


def _inflight_counts(r_str, host_ids):
    """Map truncated host id -> positive inflight count via a single MGET."""
    from app.services.placement import inflight_counter_key

    keys = [inflight_counter_key(h) for h in host_ids]
    inflight = {}
    for host_id, raw in zip(host_ids, r_str.mget(keys) or [], strict=False):
        try:
            count = int(raw or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            inflight[str(host_id)[:8]] = count
    return inflight


def _collect_inflight_deploys(r_str):
    """Collect per-host in-flight deploy counts from Redis.

    Reads an explicitly maintained index of host ids, so the cost is 2 Redis
    round-trips (SMEMBERS + MGET) regardless of total keyspace size. The old
    implementation walked the whole keyspace with ``scan_iter`` (default
    COUNT=10) — ~6.5k sequential round-trips against prod's 66k keys.
    """
    try:
        host_ids = _inflight_host_ids(r_str)
        if not host_ids:
            return {}
        return _inflight_counts(r_str, host_ids)
    except Exception:
        return {}


_DELETE_FUNC_TOKENS = ("cleanup", "delete", "destroy", "undeploy", "retire")


def _func_is_delete(func_name: str) -> bool:
    lower = (func_name or "").lower()
    return any(token in lower for token in _DELETE_FUNC_TOKENS)


def _collect_failed_deletes():
    """Projects stuck in native delete/cleanup — still billable until released."""
    from app.core.database import SessionLocal
    from app.models.native_project_cleanup import NativeProjectNamespaceCleanup
    from app.models.project import Project
    from app.models.user import User

    db = SessionLocal()
    try:
        rows = (
            db.query(Project)
            .filter(Project.state.in_(("cleanup_pending", "deleting")))
            .order_by(Project.updated_at.desc())
            .limit(100)
            .all()
        )
        items = []
        for project in rows:
            owner = db.get(User, project.owner_id) if project.owner_id else None
            cleanup = (
                db.query(NativeProjectNamespaceCleanup)
                .filter_by(project_id=project.id)
                .order_by(NativeProjectNamespaceCleanup.id.desc())
                .first()
            )
            phase = None
            cleanup_id = None
            if cleanup and isinstance(cleanup.payload, dict):
                phase = cleanup.payload.get("phase")
                cleanup_id = str(cleanup.id)
            items.append(
                {
                    "project_id": project.id,
                    "name": project.name,
                    "state": project.state,
                    "owner": getattr(owner, "email", None),
                    "error": (project.deploy_error or "")[:300] or None,
                    "phase": phase,
                    "cleanup_id": cleanup_id,
                    "updated_at": (
                        project.updated_at.isoformat() if project.updated_at else None
                    ),
                    "created_at": (
                        project.created_at.isoformat() if project.created_at else None
                    ),
                }
            )
        return items
    finally:
        db.close()


@app.get(f"{_API_PREFIX}/admin/queue-status")
def queue_status(user: AdminUser):
    """Show job queue depths, active workers, and failed jobs."""
    from app.core.redis import is_redis_available

    failed_deletes = _collect_failed_deletes()
    if not is_redis_available():
        return {
            "redis": False,
            "message": "Redis not available — running in single-process mode",
            "failed_deletes": failed_deletes,
            "failed_delete_count": len(failed_deletes),
        }

    from app.core.redis import get_redis, get_redis_raw

    r = get_redis_raw()
    workers = _collect_worker_info_cached(r)

    # DB-capacity-aware scaling info (Kubernetes only, short-TTL cached so the
    # 5s admin poll does not hit 4 Deployment GETs + SHOW max_connections each
    # time). Best-effort: on a non-k8s / single-process deploy this is simply
    # absent and the UI hides the scaling controls.
    scaling = _collect_scaling_info()

    return {
        "redis": True,
        "queues": _collect_queue_info(r),
        "workers": workers,
        "worker_count": len(workers),
        "inflight_deploys": _collect_inflight_deploys(get_redis()),
        "scaling": scaling,
        "failed_deletes": failed_deletes,
        "failed_delete_count": len(failed_deletes),
    }


@app.get(f"{_API_PREFIX}/admin/delete-alerts")
def delete_alerts(user: AdminUser):
    """Lightweight count for admin nav warning on Job Queue."""
    items = _collect_failed_deletes()
    return {"count": len(items), "failed_deletes": items}


@app.post(
    f"{_API_PREFIX}/admin/workers/scale",
    responses={400: {}, 409: {}},
)
def scale_workers_endpoint(user: AdminUser, body: dict):
    """Scale the worker Deployment by ``delta`` (+1/-1), clamped to the DB-safe
    max. Kubernetes only."""
    from app.services.worker_scaling import scale_workers

    delta = int(body.get("delta", 0))
    if delta == 0:
        raise HTTPException(status_code=400, detail="delta must be non-zero")
    try:
        result = scale_workers(delta)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=409,
            detail=f"Worker scaling unavailable (Kubernetes only): {e}",
        )
    _invalidate_scaling_cache()
    return result


@app.post(
    f"{_API_PREFIX}/admin/db-pool",
    responses={400: {}, 409: {}},
)
def set_db_pool_endpoint(user: AdminUser, body: dict):
    """Set the per-process DB pool (pool_size/max_overflow) on backend+worker
    Deployments; triggers a rolling restart. Rejected if it would exceed Postgres
    max_connections. Kubernetes only."""
    from app.services.worker_scaling import set_db_pool

    try:
        pool_size = int(body["pool_size"])
        max_overflow = int(body["max_overflow"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="pool_size and max_overflow (ints) required"
        )
    if pool_size < 1 or max_overflow < 0:
        raise HTTPException(status_code=400, detail="pool_size>=1, max_overflow>=0")
    try:
        result = set_db_pool(pool_size, max_overflow)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=409, detail=f"DB pool change unavailable (Kubernetes only): {e}"
        )
    _invalidate_scaling_cache()
    return result


def _failed_job_entry(job, jid: str) -> dict:
    meta = job.meta or {}
    func = job.func_name or ""
    return {
        "id": jid,
        "func": func,
        "args": [str(a)[:100] for a in (job.args or [])],
        "error": str(job.exc_info or "")[:500],
        "enqueued_at": (job.enqueued_at.isoformat() if job.enqueued_at else None),
        "ended_at": job.ended_at.isoformat() if job.ended_at else None,
        "project": (meta.get("project_id") or "")[:8],
        "host": (meta.get("host_id") or "")[:8],
        "worker_pod": meta.get("worker_pod", ""),
        "is_delete": _func_is_delete(func),
    }


@app.get(f"{_API_PREFIX}/admin/failed-jobs")
def list_failed_jobs(
    _user: AdminUser,
    queue_name: str = "deploy",
):
    """List failed jobs with error details."""
    from app.core.redis import is_redis_available

    if not is_redis_available():
        return {"jobs": []}

    from app.core.redis import get_redis_raw

    r = get_redis_raw()
    try:
        from rq import Queue
        from rq.job import Job

        q = Queue(queue_name, connection=r)
        failed_ids = q.failed_job_registry.get_job_ids()
        jobs = []
        for jid in failed_ids[:50]:
            try:
                job = Job.fetch(jid, connection=r)
                jobs.append(_failed_job_entry(job, jid))
            except Exception:
                jobs.append({"id": jid, "error": "could not fetch", "is_delete": False})
        # Surface delete/cleanup failures first in the Job Queue UI.
        jobs.sort(
            key=lambda row: (0 if row.get("is_delete") else 1, row.get("id") or "")
        )
        return {"queue": queue_name, "count": len(failed_ids), "jobs": jobs}
    except Exception as e:
        return {"error": str(e)}


@app.post(
    f"{_API_PREFIX}/admin/failed-jobs/{{job_id}}/retry",
    responses={400: {"description": "Redis unavailable or job retry failed"}},
)
def retry_failed_job(job_id: str, user: AdminUser):
    """Re-queue a failed job."""
    from app.core.redis import get_redis_raw, is_redis_available

    if not is_redis_available():
        raise HTTPException(400, "Redis not available")

    r = get_redis_raw()
    try:
        from rq.job import Job

        job = Job.fetch(job_id, connection=r)
        job.requeue()
        return {"status": "requeued", "job_id": job_id}
    except Exception as e:
        raise HTTPException(400, f"Failed to retry job: {e}")


@app.delete(
    f"{_API_PREFIX}/admin/failed-jobs/{{job_id}}",
    responses={400: {"description": "Redis unavailable or job deletion failed"}},
)
def delete_failed_job(job_id: str, user: AdminUser):
    """Delete a failed job permanently."""
    from app.core.redis import get_redis_raw, is_redis_available

    if not is_redis_available():
        raise HTTPException(400, "Redis not available")

    r = get_redis_raw()
    try:
        from rq.job import Job

        job = Job.fetch(job_id, connection=r)
        job.delete()
        return {"status": "deleted", "job_id": job_id}
    except Exception as e:
        raise HTTPException(400, f"Failed to delete job: {e}")
