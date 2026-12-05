#!/usr/bin/env python3
"""Prune failed RQ jobs from one queue's failed registry without orphaning keys.

RQ 2.12 keeps failed jobs for ``DEFAULT_FAILURE_TTL`` (1 year) and, when
``failure_ttl`` is unset, writes the failure record to ``rq:results:<id>``
*without* an expiry (``Result.save(ttl=None)`` only calls EXPIRE when a TTL is
given). ``FailedJobRegistry.cleanup()`` only drops entries whose score (failure
time + TTL) has passed, so a year-long score means nothing ever expires.

A manual purge therefore has to delete every key family a failed job owns:

    rq:failed:<queue>                 ZREM the job id (registry entry)
    rq:job:<id>                       job hash
    rq:job:<id>:dependents            dependents hash (usually absent)
    rq:job::<id>:dependencies         dependencies hash (note the double colon)
    rq:results:<id>                   result/failure stream
    rq:executions:<id>                per-job execution registry (sorted set)
    rq:execution:<id>:<exec>          individual execution hashes
    rq:group:<name>                   SREM from a group when job.group_id is set

Defaults to a DRY RUN. ``--apply`` is required to mutate anything, and each
deletion re-checks that the job is still failed and not currently executing.

Examples
--------
    # Rehearse purging everything older than two days
    src/backend/venv/bin/python3 scripts/prune_failed_jobs.py \
        --redis-url redis://127.0.0.1:16379/0 --older-than 2

    # Apply, keeping one newest failed job per distinct argument
    ... --older-than 2 --keep-latest-per-arg --apply
"""

import argparse
import ast
import binascii
import collections
import datetime
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

_root = Path(__file__).resolve().parents[1]
_backend = _root / "src/backend" if (_root / "src/backend/app").is_dir() else _root
sys.path.insert(0, str(_backend))

# RQ 2.12: registry score == failure_time + failed TTL (rq/registry.py:).
DEFAULT_FAILURE_TTL = 31536000.0
# Guard: never delete more than this many jobs in one run unless overridden.
DEFAULT_MAX_DELETE = 50000

log = logging.getLogger("prune_failed_jobs")


# ── Pure selection logic (unit tested without Redis) ──


@dataclass(frozen=True)
class JobRecord:
    """Minimal view of a failed job needed to decide whether to purge it."""

    job_id: str
    score: float
    func_name: str = ""
    args: tuple = ()
    error: str = ""

    @property
    def failed_at(self) -> float:
        """Failure wall-clock time derived from the registry score."""
        return self.score - DEFAULT_FAILURE_TTL

    @property
    def arg_key(self) -> str:
        """First call argument as text (reconcile jobs pass one UUID)."""
        return str(self.args[0]) if self.args else ""

    @property
    def day(self) -> str:
        return datetime.datetime.fromtimestamp(
            self.failed_at, datetime.timezone.utc
        ).strftime("%Y-%m-%d")


def select_jobs(
    records,
    *,
    now: float,
    older_than_days: float = 0.0,
    keep_ids=(),
    keep_projects=(),
    keep_latest_per_arg: bool = False,
):
    """Split records into (to_delete, kept) where kept is [(record, reason)].

    ``older_than_days`` of 0 (or None) selects every failed job.
    ``keep_projects`` matches the job's first argument, which for
    ``native_project_namespace_cleanup.reconcile`` is the cleanup id (pass the
    project id only when that is what the enqueuer used).
    """
    keep_ids = {str(j) for j in keep_ids if j}
    keep_projects = {str(p).lower() for p in keep_projects if p}
    keep = set(keep_ids)

    if keep_latest_per_arg:
        newest: dict[str, JobRecord] = {}
        for record in records:
            current = newest.get(record.arg_key)
            if current is None or (record.score, record.job_id) > (
                current.score,
                current.job_id,
            ):
                newest[record.arg_key] = record
        keep |= {record.job_id for record in newest.values()}

    cutoff = now - (older_than_days * 86400) if older_than_days else None
    selected: list[JobRecord] = []
    kept: list[tuple[JobRecord, str]] = []
    for record in records:
        if record.job_id in keep:
            kept.append((record, "keep-id"))
        elif record.arg_key.lower() in keep_projects:
            kept.append((record, "keep-project"))
        elif cutoff is not None and record.failed_at > cutoff:
            kept.append((record, "too-recent"))
        else:
            selected.append(record)
    return selected, kept


def summarize(records) -> dict:
    """Count records by function, failure day and first argument."""
    return {
        "total": len(records),
        "by_func": collections.Counter(r.func_name for r in records),
        "by_day": collections.Counter(r.day for r in records),
        "by_arg": collections.Counter(r.arg_key for r in records),
    }


def _top_line(counter: collections.Counter, limit: int = 20) -> list[tuple[str, int]]:
    return counter.most_common(limit)


# ── Redis I/O ──

YEAR = DEFAULT_FAILURE_TTL


def job_hash_keys(job_id: str) -> list[str]:
    """Every key family a single failed job may own (functional equivalents of
    Job.delete() plus the result stream RQ does not remove)."""
    return [
        f"rq:job:{job_id}",
        f"rq:job:{job_id}:dependents",
        f"rq:job::{job_id}:dependencies",
        f"rq:results:{job_id}",
    ]


def _decode_exc(fields: dict) -> str:
    import base64
    import zlib

    raw = fields.get(b"exc_string") or fields.get("exc_string")
    if not raw:
        return ""
    try:
        if isinstance(raw, bytes):
            return zlib.decompress(base64.b64decode(raw)).decode("utf-8", "replace")
        return str(raw)
    except (ValueError, TypeError, zlib.error, binascii.Error, UnicodeDecodeError):
        return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)


def _last_line(text: str, limit: int = 200) -> str:
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def _meta_from_hash(job_hash: dict) -> tuple[str, tuple]:
    """Fallback parser for the stored ``description`` (func call string)."""
    description = job_hash.get(b"description") or job_hash.get("description")
    if not description:
        return "", ()
    text = description.decode() if isinstance(description, bytes) else str(description)
    try:
        node = ast.parse(text, mode="eval").body
        func_name = ast.unparse(node.func)

        def _literal(arg):
            try:
                return ast.literal_eval(arg)
            except (ValueError, SyntaxError, TypeError):
                return ast.unparse(arg)

        return func_name, tuple(_literal(arg) for arg in node.args)
    except (SyntaxError, ValueError, TypeError, AttributeError):
        return text.split("(", 1)[0].strip(), ()


def collect_records(redis_client, queue: str) -> list[JobRecord]:
    """Read the failed registry and hydrate job metadata in pipelined batches."""
    entries = redis_client.zrange(f"rq:failed:{queue}", 0, -1, withscores=True)
    records: list[JobRecord] = []
    batch_size = 400
    for start in range(0, len(entries), batch_size):
        batch = entries[start : start + batch_size]
        pipe = redis_client.pipeline(transaction=False)
        for raw_id, _score in batch:
            job_id = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)
            pipe.hgetall(f"rq:job:{job_id}")
            pipe.xrevrange(f"rq:results:{job_id}", "+", "-", count=1)
        responses = pipe.execute()
        for index, (raw_id, score) in enumerate(batch):
            job_id = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)
            job_hash = responses[index * 2]
            results = responses[index * 2 + 1]
            func_name, args = _meta_from_hash(job_hash) if job_hash else ("", ())
            error = ""
            if results:
                error = _last_line(_decode_exc(results[0][1]))
            elif not job_hash:
                error = "(job hash missing)"
            records.append(
                JobRecord(
                    job_id=job_id,
                    score=float(score),
                    func_name=func_name,
                    args=args,
                    error=error,
                )
            )
    return records


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def active_job_ids(redis_client, queue: str) -> set[str]:
    """Job ids currently held by a worker (RQ 2.12 keeps a composite
    ``job_id:execution_id`` member in ``rq:wip:<queue>``)."""
    active: set[str] = set()
    for key in (f"rq:wip:{queue}", f"rq:started:{queue}"):
        try:
            for member in redis_client.zrange(key, 0, -1):
                text = member.decode() if isinstance(member, bytes) else str(member)
                active.add(text.split(":", 1)[0])
        except Exception:  # noqa: BLE001,S112 - a broken registry key must not abort
            continue
    return active


def collect_orphan_results(redis_client, queue: str) -> list[str]:
    """``rq:results:<id>`` streams that outlive their job hash and registry entry.

    RQ never deletes the result stream when it removes a failed job, so these
    leak forever (ttl == -1). Only streams whose job id is absent from the
    failed registry, the active (wip) registry and the queue are returned, and
    only when they are already unexpiring and either have no job hash or a job
    hash that belongs to this queue.
    """
    failed = {
        _text(job_id) for job_id in redis_client.zrange(f"rq:failed:{queue}", 0, -1)
    }
    active = active_job_ids(redis_client, queue)
    queued = {
        _text(job_id) for job_id in redis_client.lrange(f"rq:queue:{queue}", 0, -1)
    }
    candidates = []
    for key in redis_client.scan_iter(match="rq:results:*", count=2000):
        key = _text(key)
        job_id = key.split(":", 2)[2]
        if job_id in failed or job_id in active or job_id in queued:
            continue
        candidates.append(job_id)
    orphans = []
    batch_size = 400
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        pipe = redis_client.pipeline(transaction=False)
        for job_id in batch:
            pipe.hget(f"rq:job:{job_id}", "origin")
            pipe.ttl(f"rq:results:{job_id}")
        out = pipe.execute()
        for index, job_id in enumerate(batch):
            origin = out[index * 2]
            ttl = out[index * 2 + 1]
            if ttl != -1:
                continue  # already expiring, RQ will reap it
            origin = _text(origin) if origin else None
            if origin in (None, queue):
                orphans.append(job_id)
    return orphans


def apply_deletions(redis_client, queue: str, records, batch_size: int = 200) -> dict:
    """Delete the given failed jobs and every key family they own.

    Each job is re-validated immediately before deletion (still in the failed
    registry, hash status ``failed``, not currently executing), so a stale plan
    or a job that got retried concurrently cannot be deleted by mistake.
    """
    stats = collections.Counter()
    active = active_job_ids(redis_client, queue)
    for start in range(0, len(records), batch_size):
        batch = records[start : start + batch_size]
        check = redis_client.pipeline(transaction=False)
        for record in batch:
            check.zscore(f"rq:failed:{queue}", record.job_id)
            check.hget(f"rq:job:{record.job_id}", "status")
            check.hget(f"rq:job:{record.job_id}", "group_id")
            check.zrange(f"rq:executions:{record.job_id}", 0, -1)
        checked = check.execute()

        pipe = redis_client.pipeline(transaction=False)
        pending = 0
        for index, record in enumerate(batch):
            job_id = record.job_id
            score, status, group_id, exec_ids = checked[index * 4 : index * 4 + 4]
            status = status.decode() if isinstance(status, bytes) else status
            group_id = group_id.decode() if isinstance(group_id, bytes) else group_id
            if score is None:
                log.info("skipping %s: no longer failed", job_id[:8])
                stats["skipped"] += 1
                continue
            if status not in (None, "failed"):
                log.warning("skipping %s: status=%s", job_id[:8], status)
                stats["skipped"] += 1
                continue
            # ``rq:wip`` rows are a composite job_id:execution_id and can linger
            # briefly after a failure, so only block when the hash does not
            # already say the job is terminal.
            if job_id in active and status != "failed":
                log.warning("skipping %s: still executing", job_id[:8])
                stats["skipped"] += 1
                continue
            pipe.zrem(f"rq:failed:{queue}", job_id)
            for key in job_hash_keys(job_id):
                pipe.delete(key)
            for raw_exec in exec_ids or ():
                exec_id = (
                    raw_exec.decode() if isinstance(raw_exec, bytes) else str(raw_exec)
                )
                pipe.delete(f"rq:execution:{job_id}:{exec_id}")
            pipe.delete(f"rq:executions:{job_id}")
            if group_id:
                pipe.srem(f"rq:group:{group_id}", job_id)
            pending += 1
        if pending:
            pipe.execute()
            stats["deleted"] += pending
        log.info("deleted %d/%d", stats["deleted"], len(records))
    return dict(stats)


# ── CLI ──


def _resolve_redis_url(explicit: str | None) -> str:
    if explicit:
        return explicit
    for name in ("TROSHKA_REDIS_URL", "REDIS_URL"):
        value = os.environ.get(name)
        if value:
            return value
    try:
        from app.core.redis import _get_redis_url

        return _get_redis_url()
    except Exception:  # noqa: BLE001 - app config is optional for this tool
        return "redis://127.0.0.1:6379/0"


def _print_summary(title: str, records, project_map: dict, limit: int = 20) -> None:
    stats = summarize(records)
    print(f"\n== {title}: {stats['total']} jobs ==")
    print("-- by func_name --")
    for name, count in _top_line(stats["by_func"]):
        print(f"{count:7d}  {name or '(unknown)'}")
    print("-- by failure day --")
    for day, count in sorted(stats["by_day"].items()):
        print(f"{count:7d}  {day}")
    print(f"-- by argument (top {limit}) --")
    for arg, count in _top_line(stats["by_arg"], limit):
        label = project_map.get(arg, "")
        suffix = f"  {label}" if label else ""
        print(f"{count:7d}  {arg or '(none)'}{suffix}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Prune failed RQ jobs from one queue (dry run by default).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--queue", default="project_lifecycle")
    parser.add_argument(
        "--redis-url", default=None, help="default: TROSHKA_REDIS_URL or app config"
    )
    parser.add_argument(
        "--older-than",
        type=float,
        default=0.0,
        metavar="DAYS",
        help="only jobs that failed more than DAYS ago (0 = all)",
    )
    parser.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="JOB_ID",
        help="never delete this failed job id (repeatable)",
    )
    parser.add_argument(
        "--keep-project",
        action="append",
        default=[],
        metavar="UUID",
        help="never delete jobs whose first argument matches UUID (repeatable)",
    )
    parser.add_argument(
        "--keep-latest-per-arg",
        action="store_true",
        help="keep the newest failed job for every distinct first argument",
    )
    parser.add_argument(
        "--project-map",
        default=None,
        metavar="JSON",
        help="JSON file mapping argument UUID -> project label for reporting",
    )
    parser.add_argument(
        "--max-delete",
        type=int,
        default=DEFAULT_MAX_DELETE,
        help=f"refuse to delete more than this many jobs (default {DEFAULT_MAX_DELETE})",
    )
    parser.add_argument(
        "--sweep-orphan-results",
        action="store_true",
        help="also delete unexpiring rq:results:<id> whose job hash/registry entry is gone",
    )
    parser.add_argument(
        "--apply", action="store_true", help="actually delete (default: dry run)"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    project_map = {}
    if args.project_map:
        with open(args.project_map) as handle:
            project_map = {str(k): str(v) for k, v in json.load(handle).items()}

    import redis

    url = _resolve_redis_url(args.redis_url)
    safe_url = url.rsplit("@", 1)[-1]
    client = redis.Redis.from_url(
        url, decode_responses=False, socket_timeout=120, health_check_interval=30
    )
    client.ping()
    print(f"queue={args.queue} redis={safe_url}")
    print(f"registry entries={client.zcard(f'rq:failed:{args.queue}')}")

    records = collect_records(client, args.queue)
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    selected, kept = select_jobs(
        records,
        now=now,
        older_than_days=args.older_than,
        keep_ids=args.keep,
        keep_projects=args.keep_project,
        keep_latest_per_arg=args.keep_latest_per_arg,
    )

    _print_summary("SELECTED FOR PURGE", selected, project_map)
    _print_summary("KEPT", [record for record, _ in kept], project_map, limit=10)
    if args.keep_latest_per_arg:
        print("\n-- newest kept job per argument --")
        for record, _reason in sorted(kept, key=lambda item: item[0].arg_key):
            print(
                f"{record.job_id}  {record.arg_key}  {record.day}  {record.func_name}"
            )

    orphans = []
    if args.sweep_orphan_results:
        orphans = collect_orphan_results(client, args.queue)
        print(
            f"\norphaned rq:results streams (no registry entry, ttl=-1): {len(orphans)}"
        )

    print(
        f"\nkeys to delete: {len(selected)} registry entries + "
        f"{len(selected)} rq:job + {len(selected)} rq:results (+ optional "
        f"dependents/dependencies/executions)"
        + (f" + {len(orphans)} orphan results" if orphans else "")
    )
    if not args.apply:
        print("DRY RUN — nothing was deleted. Re-run with --apply to purge.")
        return 0

    if len(selected) > args.max_delete:
        print(
            f"REFUSING: {len(selected)} jobs exceeds --max-delete {args.max_delete}",
            file=sys.stderr,
        )
        return 2

    stats = apply_deletions(client, args.queue, selected)
    if orphans:
        for key in range(0, len(orphans), 500):
            batch = orphans[key : key + 500]
            client.delete(*[f"rq:results:{job_id}" for job_id in batch])
        stats["orphan_results"] = len(orphans)
    print(
        f"\nAPPLIED: {stats.get('deleted', 0)} deleted, "
        f"{stats.get('skipped', 0)} skipped, "
        f"{stats.get('orphan_results', 0)} orphan results removed"
    )
    print(f"registry entries remaining: {client.zcard(f'rq:failed:{args.queue}')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
