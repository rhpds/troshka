"""
Redis client singleton — shared state, distributed locks, pub/sub, and job queue.

When Redis is unavailable (dev, tests), all operations fall back to in-memory
equivalents. This gives single-process correctness without requiring Redis.

Thread-safe: redis-py uses connection pooling internally, so one client
instance is safe for both async FastAPI endpoints and sync background threads.
"""

import json
import logging
import threading
import time
import uuid

import redis as _redis

from app.core.config import config

logger = logging.getLogger(__name__)

_client: _redis.Redis | None = None
_client_raw: _redis.Redis | None = None
_redis_available = False
_pubsub_thread: threading.Thread | None = None

# In-memory fallback stores (used when Redis is unavailable)
_mem_progress: dict[str, dict] = {}
_mem_cancelled: set[str] = set()
_mem_sets: dict[str, set[str]] = {}
_mem_counters: dict[str, int] = {}
_mem_locks: dict[str, threading.Lock] = {}
_mem_locks_guard = threading.Lock()
_mem_lock = threading.Lock()

# Queue names
QUEUE_DEFAULT = "default"
QUEUE_DEPLOY = "project_lifecycle"

# Job retention. RQ's defaults are dangerous for a retried background job:
# ``failure_ttl`` unset means DEFAULT_FAILURE_TTL (1 year) for the failed
# registry *and* no expiry at all on ``rq:results:<id>`` (rq/results.py only
# calls EXPIRE when a TTL is given), while successes keep their result for
# DEFAULT_RESULT_TTL (500 s). A reconciler that retries every minute on a
# broken project therefore leaves ~1 440 permanent keys per project per day.
# Bound both so FailedJobRegistry.cleanup() can actually reap old entries.
JOB_RESULT_TTL = 600
JOB_FAILURE_TTL = 14 * 24 * 3600


def _job_retention_ttls() -> tuple[int, int]:
    """Resolve (result_ttl, failure_ttl) from config, defaulting to the caps.

    Negative or non-numeric overrides would re-introduce "keep forever", so they
    fall back to the defaults with a warning.
    """
    redis_cfg = getattr(config, "redis", None)
    if redis_cfg is None and isinstance(config, dict):
        redis_cfg = config.get("redis")
    if not isinstance(redis_cfg, dict):
        redis_cfg = {}

    def _read(key: str, default: int) -> int:
        raw = redis_cfg.get(key, default)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.warning("Ignoring non-numeric redis.%s=%r", key, raw)
            return default
        if value < 0:
            logger.warning(
                "Ignoring redis.%s=%s: unbounded job retention is not allowed",
                key,
                value,
            )
            return default
        return value

    return _read("job_result_ttl", JOB_RESULT_TTL), _read(
        "job_failure_ttl", JOB_FAILURE_TTL
    )


def _bounded_ttl(value, default: int, name: str) -> int:
    """Clamp a caller-supplied TTL so nothing is ever stored without expiry."""
    try:
        ttl = int(value)
    except (TypeError, ValueError):
        logger.warning("Ignoring non-numeric %s=%r", name, value)
        return default
    if ttl < 0:
        logger.warning("Ignoring %s=%s: unbounded retention is not allowed", name, ttl)
        return default
    return ttl


# Allow setup/cleanup plus the operator's two-hour deployment deadline and
# backend error propagation before RQ interrupts the orchestration.
DEPLOY_JOB_TIMEOUT = 10800
QUEUE_PROVISION = "host_lifecycle"


def _get_redis_url() -> str:
    url = getattr(config, "redis", {})
    if isinstance(url, dict):
        return url.get("url", "redis://localhost:6379/0")
    return getattr(url, "url", "redis://localhost:6379/0")


def get_redis() -> _redis.Redis:
    global _client, _redis_available
    if _client is None:
        url = _get_redis_url()
        _client = _redis.from_url(url, decode_responses=True)
        try:
            _client.ping()
            _redis_available = True
            logger.info("Redis connected: %s", url)
        except _redis.ConnectionError:
            _redis_available = False
            logger.warning("Redis not available at %s — using in-memory fallback", url)
    return _client


def get_redis_raw() -> _redis.Redis:
    """Get a Redis client WITHOUT decode_responses — needed for RQ (binary pickle data)."""
    global _client_raw
    if _client_raw is None:
        url = _get_redis_url()
        _client_raw = _redis.from_url(url, decode_responses=False)
    return _client_raw


def is_redis_available() -> bool:
    if _client is None:
        try:
            get_redis()
        except Exception:
            pass
    return _redis_available


def close_redis():
    global _client, _redis_available
    if _client:
        try:
            _client.close()
        except Exception:
            pass
        _client = None
        _redis_available = False
        logger.info("Redis client closed")


def _release_stale_lock(key: str):
    """Force-delete a lock key. Used by failure callbacks to clean up after crashes."""
    if _redis_available:
        try:
            get_redis().delete(key)
        except Exception:
            pass


# ── Job enqueue helpers ──


def _on_job_success(job, connection, result, *args, **kwargs):
    """Called by RQ when a job completes successfully."""
    project_id = job.meta.get("project_id")
    attempt_id = (getattr(job, "kwargs", None) or {}).get("native_attempt_id")
    if attempt_id:
        from app.services.native_deployment_preflight import finish_job

        finish_job(project_id, attempt_id, connection, host_id=job.meta.get("host_id"))
        return
    host_id = job.meta.get("host_id")
    if host_id:
        try:
            from app.services.placement import record_deploy_end

            record_deploy_end(host_id)
        except Exception:
            pass
    if project_id:
        try:
            connection.delete(f"job:project:{project_id}")
        except Exception:
            pass


def _cleanup_host_locks(host_id: str | None, project_id: str | None):
    """Release deploy tracking and network locks for a host after job failure."""
    if host_id:
        try:
            from app.services.placement import record_deploy_end

            record_deploy_end(host_id)
        except Exception:
            pass
        try:
            _release_stale_lock(f"lock:network:{host_id}")
        except Exception:
            pass
    # If no host_id was on the job, try to find it from the project
    if not host_id and project_id:
        try:
            from app.core.database import SessionLocal
            from app.models.project import Project as _P

            _s = SessionLocal()
            _proj = _s.get(_P, project_id)
            if _proj and _proj.host_id:
                _release_stale_lock(f"lock:network:{_proj.host_id}")
            _s.close()
        except Exception:
            pass


def _fail_workload_run_from_job(job, exc_type, exc_value) -> None:
    """If this RQ job was a workload run, mark the WorkloadRun terminal.

    Worker/node deaths raise AbandonedJobError without entering run_workload_job's
    except path — without this, status stays pending forever.
    """
    func_name = getattr(job, "func_name", None) or ""
    if "job_run_workload" not in func_name:
        return
    args = getattr(job, "args", None) or ()
    if not args:
        return
    run_id = args[0]
    if not isinstance(run_id, str):
        return
    is_abandoned = exc_type and getattr(exc_type, "__name__", "") == "AbandonedJobError"
    if is_abandoned:
        message = (
            "Interrupted: the worker restarted or the node was lost "
            "before this workload finished"
        )
    elif exc_value:
        message = f"Failed: {exc_value}"
    else:
        message = "Failed: workload job ended unexpectedly"
    try:
        from app.services.workloads.run_service import mark_workload_run_interrupted

        mark_workload_run_interrupted(run_id, message)
    except Exception:
        logger.exception("Failed to mark WorkloadRun %s interrupted", str(run_id)[:8])


def _set_project_error_state(project_id: str, exc_value):
    """Set a project to error state after a job failure."""
    try:
        from app.core.database import SessionLocal
        from app.models.project import Project

        s = SessionLocal()
        p = s.get(Project, project_id)
        if p and p.state in ("deploying", "starting", "stopping", "deleting"):
            p.state = "error"
            err_msg = str(exc_value).strip() if exc_value else ""
            p.deploy_error = (
                f"{err_msg}. Please retry."
                if err_msg
                else "Job failed unexpectedly. Please retry."
            )
            s.commit()
        s.close()
    except Exception:
        pass


def _on_job_failure(job, connection, exc_type, exc_value, traceback):
    """Called by RQ when a job fails (exception, timeout, or worker crash)."""
    project_id = job.meta.get("project_id")
    host_id = job.meta.get("host_id")
    attempt_id = (getattr(job, "kwargs", None) or {}).get("native_attempt_id")
    if attempt_id:
        from app.services.native_deployment_preflight import fail_job

        fail_job(
            project_id,
            attempt_id,
            exc_value,
            connection,
            host_id=host_id,
            abandoned=bool(exc_type and exc_type.__name__ == "AbandonedJobError"),
        )
        return
    logger.error(
        "Job %s failed: %s: %s",
        job.id[:8],
        exc_type.__name__ if exc_type else "unknown",
        exc_value,
    )
    _fail_workload_run_from_job(job, exc_type, exc_value)
    _cleanup_host_locks(host_id, project_id)
    is_abandoned = exc_type and exc_type.__name__ == "AbandonedJobError"
    if not project_id:
        return
    if not is_abandoned:
        try:
            delete_progress(f"deploy:{project_id}")
            connection.delete(f"job:project:{project_id}")
        except Exception:
            pass
        _set_project_error_state(project_id, exc_value)
    else:
        logger.info(
            "Job %s abandoned by worker restart, leaving project %s in transient state for recovery",
            job.id[:8],
            project_id[:8],
        )


def enqueue_job(
    func,
    *args,
    queue_name: str = QUEUE_DEPLOY,
    job_timeout: int = 7200,
    project_id: str | None = None,
    host_id: str | None = None,
    **kwargs,
):
    """Enqueue a function for execution by an RQ worker.

    Falls back to running in a daemon thread when Redis is unavailable.
    Pass project_id/host_id to track queue position and enable job routing logs.
    """
    if is_redis_available():
        try:
            from rq import Queue
            from rq.job import Callback

            r = get_redis_raw()
            q = Queue(queue_name, connection=r, default_timeout=job_timeout)
            # Bound failure/result retention unless the caller overrides it.
            default_result_ttl, default_failure_ttl = _job_retention_ttls()
            result_ttl = _bounded_ttl(
                kwargs.pop("result_ttl", default_result_ttl),
                default_result_ttl,
                "result_ttl",
            )
            failure_ttl = _bounded_ttl(
                kwargs.pop("failure_ttl", default_failure_ttl),
                default_failure_ttl,
                "failure_ttl",
            )
            meta = {}
            if project_id:
                meta["project_id"] = project_id
            if host_id:
                meta["host_id"] = host_id
            if kwargs.get("quota_operation_id"):
                meta["quota_operation_id"] = kwargs["quota_operation_id"]
            job = q.enqueue(
                func,
                *args,
                job_timeout=job_timeout,
                on_success=Callback(_on_job_success),
                on_failure=Callback(_on_job_failure),
                result_ttl=result_ttl,
                failure_ttl=failure_ttl,
                meta=meta,
                **kwargs,
            )
            logger.info(  # NOSONAR — internal IDs, not user input
                "Enqueued job %s: %s.%s (queue=%s, project=%s, host=%s)",
                job.id[:8],
                func.__module__,
                func.__qualname__,
                queue_name,
                (project_id or "")[:8],
                (host_id or "")[:8],
            )
            if project_id:
                get_redis().set(
                    f"job:project:{project_id}", job.id, ex=max(7200, job_timeout + 300)
                )
            from app.services.quota_operations import record_delivery

            record_delivery(kwargs.get("quota_operation_id"), job.id, "rq")
            return job
        except Exception:
            logger.warning("RQ enqueue failed, falling back to thread")

    # Fallback: run in a daemon thread (single-process mode)
    t = threading.Thread(target=func, args=args, kwargs=kwargs, daemon=True)
    from app.services.quota_operations import record_delivery

    record_delivery(kwargs.get("quota_operation_id"), t.name, "thread")
    t.start()
    return t


def _normalize_rq_status(status) -> str:
    """RQ may return str or JobStatus enum — always compare as plain text."""
    if status is None:
        return ""
    value = getattr(status, "value", status)
    return str(value)


def _clear_project_job_ref(project_id: str, job_id: str | None = None) -> None:
    """Drop the project→job pointer (and optional RQ job) for a dead/zombie job."""
    try:
        r = get_redis()
        r.delete(f"job:project:{project_id}")
        if job_id:
            from rq.job import Job

            try:
                Job.fetch(str(job_id), connection=get_redis_raw()).delete()
            except Exception:
                pass
    except Exception:
        logger.debug(
            "Failed to clear job ref for project %s", project_id[:8], exc_info=True
        )


def get_job_info(project_id: str) -> dict | None:
    """Get job status and queue position for a project's active job.

    Returns None when there is no job, or when a ``started`` job is a zombie
    (no worker_name, or worker no longer registered) so stuck-project recovery
    can unblock the UI.
    """
    if not _redis_available:
        return None
    try:
        raw_job_id = get_redis().get(f"job:project:{project_id}")
        if not raw_job_id:
            return None
        job_id = str(raw_job_id)

        from rq import Queue
        from rq.job import Job

        r_raw = get_redis_raw()
        job = Job.fetch(job_id, connection=r_raw)
        status = _normalize_rq_status(job.get_status())

        if status == "started":
            worker_name = (job.worker_name or "").strip()
            if not worker_name:
                _clear_project_job_ref(project_id, job_id)
                return None
            from rq import Worker

            worker_names = {w.name for w in Worker.all(connection=r_raw)}
            if worker_name not in worker_names:
                _clear_project_job_ref(project_id, job_id)
                return None

        result: dict = {"job_id": job_id, "status": status}

        if status == "queued":
            q = Queue(job.origin, connection=r_raw)
            job_ids = q.get_job_ids()
            try:
                position = job_ids.index(job_id) + 1
            except ValueError:
                position = 0
            result["queue_position"] = position
            result["queue_length"] = len(job_ids)

        return result
    except Exception:
        return None


# ── State helpers (replace in-memory dicts) ──


def set_progress(key: str, data: dict, ttl: int = 7200):
    if is_redis_available():
        try:
            get_redis().set(f"progress:{key}", json.dumps(data), ex=ttl)
            return
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        _mem_progress[key] = data


def get_progress(key: str) -> dict | None:
    if is_redis_available():
        try:
            raw = get_redis().get(f"progress:{key}")
            if raw:
                return json.loads(raw)
            return None
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        return _mem_progress.get(key)


def delete_progress(key: str):
    if is_redis_available():
        try:
            get_redis().delete(f"progress:{key}")
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        _mem_progress.pop(key, None)


def mark_cancelled(key: str, ttl: int = 3600):
    if _redis_available:
        try:
            get_redis().set(f"cancelled:{key}", "1", ex=ttl)
            return
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        _mem_cancelled.add(key)


def is_cancelled(key: str) -> bool:
    if _redis_available:
        try:
            return get_redis().get(f"cancelled:{key}") is not None
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        return key in _mem_cancelled


def clear_cancelled(key: str):
    if _redis_available:
        try:
            get_redis().delete(f"cancelled:{key}")
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        _mem_cancelled.discard(key)


def add_to_set(set_name: str, value: str, ttl: int | None = None):
    if _redis_available:
        try:
            r = get_redis()
            r.sadd(set_name, value)
            if ttl:
                r.expire(set_name, ttl)
            return
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        if set_name not in _mem_sets:
            _mem_sets[set_name] = set()
        _mem_sets[set_name].add(value)


def remove_from_set(set_name: str, value: str):
    if _redis_available:
        try:
            get_redis().srem(set_name, value)
            return
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        s = _mem_sets.get(set_name)
        if s:
            s.discard(value)


def is_in_set(set_name: str, value: str) -> bool:
    if _redis_available:
        try:
            return bool(get_redis().sismember(set_name, value))
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        return value in _mem_sets.get(set_name, set())


# ── Distributed lock (falls back to threading.Lock) ──


class _InMemoryLock:
    def __init__(self, name: str, timeout: int = 300):
        self.name = name
        self.timeout = timeout
        with _mem_locks_guard:
            if name not in _mem_locks:
                _mem_locks[name] = threading.Lock()
            self._lock = _mem_locks[name]

    def acquire(self, blocking: bool = True) -> bool:
        return self._lock.acquire(blocking=blocking, timeout=self.timeout)

    def release(self):
        try:
            self._lock.release()
        except RuntimeError:
            pass

    def __enter__(self):
        if not self.acquire():
            raise TimeoutError(f"Could not acquire lock {self.name}")
        return self

    def __exit__(self, *exc):
        self.release()


class RedisLock:
    def __init__(self, name: str, timeout: int = 300):
        self.name = f"lock:{name}"
        self.timeout = timeout
        self._token = str(uuid.uuid4())

    def acquire(self, blocking: bool = True, poll_interval: float = 0.2) -> bool:
        r = get_redis()
        if r.set(self.name, self._token, nx=True, ex=self.timeout):
            return True
        if not blocking:
            return False
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            time.sleep(poll_interval)
            if r.set(self.name, self._token, nx=True, ex=self.timeout):
                return True
        return False

    def release(self):
        r = get_redis()
        lua = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("del", KEYS[1])
        else
            return 0
        end
        """
        r.eval(lua, 1, self.name, self._token)

    def __enter__(self):
        if not self.acquire():
            raise TimeoutError(f"Could not acquire lock {self.name}")
        return self

    def __exit__(self, *exc):
        self.release()


def get_lock(name: str, timeout: int = 300):
    if _redis_available:
        return RedisLock(name, timeout)
    return _InMemoryLock(name, timeout)


# ── Pub/Sub bridge for WebSocket notifications ──


_pubsub_callbacks: dict[str, list] = {}
_pubsub_lock = threading.Lock()


def publish(channel: str, message: dict):
    if _redis_available:
        try:
            get_redis().publish(channel, json.dumps(message))
            return
        except _redis.ConnectionError:
            pass
    # No fallback needed — local delivery handled by ws_pubsub directly


def subscribe_channel(channel: str, callback):
    with _pubsub_lock:
        if channel not in _pubsub_callbacks:
            _pubsub_callbacks[channel] = []
        _pubsub_callbacks[channel].append(callback)
    if _redis_available:
        _ensure_pubsub_listener()


def _ensure_pubsub_listener():
    global _pubsub_thread
    if _pubsub_thread and _pubsub_thread.is_alive():
        return
    _pubsub_thread = threading.Thread(
        target=_pubsub_listen_loop, daemon=True, name="redis-pubsub"
    )
    _pubsub_thread.start()


def _collect_pubsub_callbacks(channel: str) -> list:
    """Collect all registered callbacks matching a channel (exact + wildcard)."""
    with _pubsub_lock:
        cbs = list(_pubsub_callbacks.get(channel, []))
        for pattern, callbacks in _pubsub_callbacks.items():
            if pattern.endswith("*") and channel.startswith(pattern[:-1]):
                cbs.extend(callbacks)
    return cbs


def _pubsub_listen_loop():
    try:
        r = get_redis()
        ps = r.pubsub()
        ps.psubscribe("project:*", "pattern:*")
        logger.info("Redis pub/sub listener started")

        for msg in ps.listen():
            if msg["type"] != "pmessage":
                continue
            try:
                data = json.loads(msg["data"])
            except (json.JSONDecodeError, TypeError):
                continue
            for cb in _collect_pubsub_callbacks(msg["channel"]):
                try:
                    cb(msg["channel"], data)
                except Exception:
                    logger.exception("Pub/sub callback error on %s", msg["channel"])
    except Exception:
        logger.exception("Redis pub/sub listener crashed")


# ── Rate limiting helpers ──


def increment_counter(key: str, ttl: int = 60) -> int:
    if _redis_available:
        try:
            r = get_redis()
            pipe = r.pipeline()
            pipe.incr(key)
            pipe.expire(key, ttl)
            result = pipe.execute()
            return result[0]
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        _mem_counters[key] = _mem_counters.get(key, 0) + 1
        return _mem_counters[key]


def get_counter(key: str) -> int:
    if _redis_available:
        try:
            val = get_redis().get(key)
            return int(val) if val else 0
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        return _mem_counters.get(key, 0)


def decrement_counter(key: str):
    if _redis_available:
        try:
            get_redis().decr(key)
            return
        except _redis.ConnectionError:
            pass
    with _mem_lock:
        _mem_counters[key] = max(0, _mem_counters.get(key, 0) - 1)


def sliding_window_rate(
    key: str, window: int = 60, limit: int = 100
) -> tuple[bool, int]:
    if _redis_available:
        try:
            r = get_redis()
            now = time.time()
            pipe = r.pipeline()
            pipe.zremrangebyscore(key, 0, now - window)
            pipe.zadd(key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
            pipe.zcard(key)
            pipe.expire(key, window + 1)
            results = pipe.execute()
            count = results[2]
            if count > limit:
                return False, count
            return True, count
        except _redis.ConnectionError:
            pass
    return True, 0


# ── Semaphore (falls back to threading.Semaphore) ──


class RedisSemaphore:
    def __init__(self, name: str, limit: int = 100, ttl: int = 7200):
        self.name = f"semaphore:{name}"
        self.limit = limit
        self.ttl = ttl
        self._token: str | None = None
        self._fallback = threading.Semaphore(limit)

    def acquire(self, timeout: float = 1800) -> bool:
        if not _redis_available:
            return self._fallback.acquire(timeout=timeout)

        r = get_redis()
        self._token = str(uuid.uuid4())
        now = time.time()
        deadline = now + timeout

        while time.time() < deadline:
            try:
                pipe = r.pipeline()
                pipe.zremrangebyscore(self.name, 0, now - self.ttl)
                pipe.zcard(self.name)
                results = pipe.execute()
                count = results[1]

                if count < self.limit:
                    added = r.zadd(self.name, {self._token: time.time()}, nx=True)
                    if added:
                        if r.zcard(self.name) <= self.limit:
                            return True
                        r.zrem(self.name, self._token)
            except _redis.ConnectionError:
                return self._fallback.acquire(timeout=timeout)

            time.sleep(0.5)

        self._token = None
        return False

    def release(self):
        if self._token and _redis_available:
            try:
                get_redis().zrem(self.name, self._token)
            except _redis.ConnectionError:
                self._fallback.release()
            self._token = None
        else:
            try:
                self._fallback.release()
            except ValueError:
                pass

    def count(self) -> int:
        if not _redis_available:
            return 0
        try:
            r = get_redis()
            r.zremrangebyscore(self.name, 0, time.time() - self.ttl)
            return r.zcard(self.name)
        except _redis.ConnectionError:
            return 0

    def __enter__(self):
        if not self.acquire():
            raise TimeoutError(f"Could not acquire semaphore {self.name}")
        return self

    def __exit__(self, *exc):
        self.release()
