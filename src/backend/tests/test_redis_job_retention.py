"""enqueue_job must always bound failure/result retention (no keep-forever)."""

from unittest.mock import MagicMock, patch

from app.core import redis as redis_mod


def test_retention_defaults_are_bounded():
    result_ttl, failure_ttl = redis_mod._job_retention_ttls()
    assert result_ttl == redis_mod.JOB_RESULT_TTL
    assert failure_ttl == redis_mod.JOB_FAILURE_TTL
    assert 0 < failure_ttl <= 30 * 86400


def test_config_can_override_retention():
    with patch.object(
        redis_mod, "config", {"redis": {"job_result_ttl": 60, "job_failure_ttl": 3600}}
    ):
        assert redis_mod._job_retention_ttls() == (60, 3600)


def test_negative_config_falls_back_to_defaults():
    with patch.object(redis_mod, "config", {"redis": {"job_failure_ttl": -1}}):
        _, failure_ttl = redis_mod._job_retention_ttls()
        assert failure_ttl == redis_mod.JOB_FAILURE_TTL


def test_bounded_ttl_rejects_keep_forever():
    assert redis_mod._bounded_ttl(-1, 900, "result_ttl") == 900
    assert redis_mod._bounded_ttl("junk", 900, "result_ttl") == 900
    assert redis_mod._bounded_ttl(120, 900, "result_ttl") == 120


@patch("app.services.quota_operations.record_delivery")
@patch("app.core.redis.get_redis")
@patch("app.core.redis.get_redis_raw")
@patch("app.core.redis.is_redis_available", return_value=True)
@patch("rq.Queue")
def test_enqueue_job_passes_bounded_ttls(
    mock_queue, _avail, mock_raw, mock_redis, _record
):
    job = MagicMock()
    job.id = "abcdef1234567890"
    mock_queue.return_value.enqueue.return_value = job
    mock_redis.return_value = MagicMock()

    def work(project_id):
        return project_id

    result = redis_mod.enqueue_job(work, "p1", project_id="p1")
    assert result is job

    kwargs = mock_queue.return_value.enqueue.call_args.kwargs
    assert kwargs["failure_ttl"] == redis_mod.JOB_FAILURE_TTL
    assert kwargs["result_ttl"] == redis_mod.JOB_RESULT_TTL


@patch("app.services.quota_operations.record_delivery")
@patch("app.core.redis.get_redis")
@patch("app.core.redis.get_redis_raw")
@patch("app.core.redis.is_redis_available", return_value=True)
@patch("rq.Queue")
def test_enqueue_job_honours_explicit_ttls(
    mock_queue, _avail, mock_raw, mock_redis, _record
):
    job = MagicMock()
    job.id = "abcdef1234567890"
    mock_queue.return_value.enqueue.return_value = job
    mock_redis.return_value = MagicMock()

    def work(project_id):
        return project_id

    redis_mod.enqueue_job(work, "p1", result_ttl=0, failure_ttl=3600)
    kwargs = mock_queue.return_value.enqueue.call_args.kwargs
    assert kwargs["result_ttl"] == 0
    assert kwargs["failure_ttl"] == 3600
