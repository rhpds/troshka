"""Tests for scripts/prune_failed_jobs.py selection logic (no Redis needed)."""

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "prune_failed_jobs.py"


def _load():
    spec = importlib.util.spec_from_file_location("prune_failed_jobs", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prune = _load()
YEAR = prune.DEFAULT_FAILURE_TTL


def _record(
    job_id,
    arg,
    failed_at,
    func="app.services.native_project_namespace_cleanup.reconcile",
):
    return prune.JobRecord(
        job_id=job_id, score=failed_at + YEAR, func_name=func, args=(arg,)
    )


NOW = 1_800_000_000.0
DAY = 86400.0


def test_failure_time_is_score_minus_registry_ttl():
    record = _record("j1", "p1", NOW - 3 * DAY)
    assert record.failed_at == pytest.approx(NOW - 3 * DAY)
    assert record.day.startswith("20")


def test_older_than_selects_only_old_jobs():
    records = [_record("old", "p1", NOW - 5 * DAY), _record("new", "p1", NOW - 1 * DAY)]
    selected, kept = prune.select_jobs(records, now=NOW, older_than_days=2)
    assert [r.job_id for r in selected] == ["old"]
    assert [(r.job_id, why) for r, why in kept] == [("new", "too-recent")]


def test_zero_days_selects_everything():
    records = [_record("a", "p1", NOW - 0.5 * DAY)]
    selected, kept = prune.select_jobs(records, now=NOW, older_than_days=0)
    assert len(selected) == 1 and not kept


def test_keep_ids_protects_evidence():
    records = [
        _record("keepme", "p1", NOW - 9 * DAY),
        _record("drop", "p1", NOW - 9 * DAY),
    ]
    selected, kept = prune.select_jobs(records, now=NOW, keep_ids=["keepme"])
    assert [r.job_id for r in selected] == ["drop"]
    assert kept[0][0].job_id == "keepme" and kept[0][1] == "keep-id"


def test_keep_project_matches_first_argument():
    records = [
        _record("a", "project-uuid", NOW - 9 * DAY),
        _record("b", "other", NOW - 9 * DAY),
    ]
    selected, kept = prune.select_jobs(records, now=NOW, keep_projects=["PROJECT-UUID"])
    assert [record.job_id for record, _ in kept] == ["a"]
    assert [r.job_id for r in selected] == ["b"]


def test_keep_latest_per_arg_keeps_newest_only():
    records = [
        _record("old1", "p1", NOW - 9 * DAY),
        _record("new1", "p1", NOW - 2 * DAY),
        _record("only2", "p2", NOW - 9 * DAY),
    ]
    selected, kept = prune.select_jobs(
        records, now=NOW, older_than_days=0, keep_latest_per_arg=True
    )
    assert [r.job_id for r in selected] == ["old1"]
    assert sorted(record.job_id for record, _ in kept) == ["new1", "only2"]


def test_summarize_counts_functions_days_and_args():
    records = [
        _record("a", "p1", NOW - 1 * DAY),
        _record("b", "p1", NOW - 1 * DAY, func="other.func"),
        _record("c", "p2", NOW - 2 * DAY),
    ]
    stats = prune.summarize(records)
    assert stats["total"] == 3
    assert stats["by_arg"]["p1"] == 2
    assert stats["by_func"]["other.func"] == 1
    assert sum(stats["by_day"].values()) == 3


def test_job_hash_keys_cover_every_owned_family():
    keys = prune.job_hash_keys("abc")
    assert "rq:job:abc" in keys
    assert "rq:job:abc:dependents" in keys
    assert "rq:job::abc:dependencies" in keys  # double colon matches RQ 2.12
    assert "rq:results:abc" in keys


def test_meta_parser_handles_description_fallback():
    record = prune._meta_from_hash(
        {
            b"description": b"app.services.x.reconcile('595d7454-e156-4885-a36a-aedcf7a0aabf')"
        }
    )
    assert record == (
        "app.services.x.reconcile",
        ("595d7454-e156-4885-a36a-aedcf7a0aabf",),
    )


def test_meta_parser_survives_odd_calls():
    assert prune._meta_from_hash({b"description": b"x.f(a, 'b', 3)"}) == (
        "x.f",
        ("a", "b", 3),
    )
    assert prune._meta_from_hash({}) == ("", ())
