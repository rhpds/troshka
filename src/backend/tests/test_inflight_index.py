"""Inflight deploy index: keep the admin reader off the Redis keyspace."""

from unittest.mock import MagicMock, patch

import pytest

from app.services import placement


def test_inflight_counter_key_format():
    assert placement.inflight_counter_key("host-1") == "inflight:deploys:host-1"
    assert placement.INFLIGHT_INDEX_KEY == "inflight_tracker:deploys"


def test_record_deploy_start_increments_and_tracks():
    redis = MagicMock()
    with patch("app.core.redis.increment_counter", return_value=1) as inc, patch(
        "app.core.redis.get_redis", return_value=redis
    ):
        placement.record_deploy_start("host-1")

    inc.assert_called_once_with("inflight:deploys:host-1", ttl=7200)
    redis.sadd.assert_called_once_with(placement.INFLIGHT_INDEX_KEY, "host-1")


def test_record_deploy_start_skips_tracking_when_increment_fails():
    redis = MagicMock()
    with patch(
        "app.core.redis.increment_counter", side_effect=RuntimeError("redis down")
    ), patch("app.core.redis.get_redis", return_value=redis):
        placement.record_deploy_start("host-1")  # must not raise

    redis.sadd.assert_not_called()


def test_record_deploy_end_untracks_at_zero_keeping_sentinel():
    redis = MagicMock()
    pipe = redis.pipeline.return_value
    with patch("app.core.redis.decrement_counter") as dec, patch(
        "app.core.redis.get_counter", return_value=0
    ), patch("app.core.redis.get_redis", return_value=redis):
        placement.record_deploy_end("host-1")

    dec.assert_called_once_with("inflight:deploys:host-1")
    pipe.srem.assert_called_once_with(placement.INFLIGHT_INDEX_KEY, "host-1")
    pipe.sadd.assert_called_once_with(
        placement.INFLIGHT_INDEX_KEY, placement.INFLIGHT_INDEX_SENTINEL
    )
    pipe.execute.assert_called_once()


def test_record_deploy_end_keeps_tracking_when_still_inflight():
    redis = MagicMock()
    with patch("app.core.redis.decrement_counter"), patch(
        "app.core.redis.get_counter", return_value=2
    ), patch("app.core.redis.get_redis", return_value=redis):
        placement.record_deploy_end("host-1")

    redis.pipeline.assert_not_called()


def test_record_deploy_end_negative_leftover_is_untracked():
    """DECR on an expired key creates -1 with no TTL; the index still drops it."""
    redis = MagicMock()
    with patch("app.core.redis.decrement_counter"), patch(
        "app.core.redis.get_counter", return_value=-1
    ), patch("app.core.redis.get_redis", return_value=redis):
        placement.record_deploy_end("host-1")

    redis.pipeline.return_value.srem.assert_called_once()


def test_tracking_helpers_never_raise():
    with patch("app.core.redis.get_redis", side_effect=RuntimeError("no redis")):
        placement._track_inflight_host("host-1")
        placement._untrack_inflight_host("host-1")


def test_get_inflight_deploys_uses_counter_key():
    with patch("app.core.redis.get_counter", return_value=4) as get_counter:
        assert placement._get_inflight_deploys("host-1") == 4
    get_counter.assert_called_once_with("inflight:deploys:host-1")


def test_get_inflight_deploys_swallows_errors():
    with patch("app.core.redis.get_counter", side_effect=RuntimeError("down")):
        assert placement._get_inflight_deploys("host-1") == 0


@pytest.mark.parametrize("count", [0])
def test_counter_zero_is_zero(count):
    with patch("app.core.redis.get_counter", return_value=count):
        assert placement._get_inflight_deploys("host-1") == 0


class _FakeRedis:
    """Minimal in-memory stand-in for the handful of commands we use."""

    def __init__(self):
        self.sets: dict[str, set] = {}
        self.strings: dict[str, str] = {}
        self.scans = 0
        self.pipeline_ops: list = []

    # -- sets --
    def sadd(self, key, *values):
        bucket = self.sets.setdefault(key, set())
        for v in values:
            bucket.add(v)
        return len(values)

    def srem(self, key, *values):
        bucket = self.sets.get(key, set()) - set(values)
        if bucket:
            self.sets[key] = bucket
        else:
            self.sets.pop(key, None)
        return len(values)

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    # -- strings --
    def incr(self, key):
        self.strings[key] = str(int(self.strings.get(key, 0)) + 1)
        return int(self.strings[key])

    def decr(self, key):
        self.strings[key] = str(int(self.strings.get(key, 0)) - 1)
        return int(self.strings[key])

    def get(self, key):
        return self.strings.get(key)

    def mget(self, keys):
        return [self.strings.get(k) for k in keys]

    def expire(self, key, ttl):
        return True

    def pipeline(self):
        fake = self

        class _Pipe:
            def srem(self, key, *values):
                fake.pipeline_ops.append(("srem", key, values))

            def sadd(self, key, *values):
                fake.pipeline_ops.append(("sadd", key, values))

            def execute(self):
                for op, key, values in fake.pipeline_ops:
                    getattr(fake, op)(key, *values)
                fake.pipeline_ops = []

        return _Pipe()

    def scan_iter(self, match=None, count=None):
        from fnmatch import fnmatch

        self.scans += 1
        assert count == 1000, "only the bounded seed scan may run"
        for key in list(self.strings) + list(self.sets):
            if match is None or fnmatch(key, match):
                yield key


def _wire_fake_redis(monkeypatch, fake):
    import app.core.redis as core_redis

    monkeypatch.setattr(core_redis, "get_redis", lambda: fake)
    monkeypatch.setattr(
        core_redis, "increment_counter", lambda key, ttl=60: fake.incr(key)
    )
    monkeypatch.setattr(core_redis, "decrement_counter", lambda key: fake.decr(key))
    monkeypatch.setattr(core_redis, "get_counter", lambda key: int(fake.get(key) or 0))


def test_end_to_end_index_keeps_reader_off_the_keyspace(monkeypatch):
    """Start -> read -> end -> read without ever scanning the keyspace."""
    from app.main import _collect_inflight_deploys

    fake = _FakeRedis()
    _wire_fake_redis(monkeypatch, fake)

    placement.record_deploy_start("host-a1")
    placement.record_deploy_start("host-b2")

    assert _collect_inflight_deploys(fake) == {"host-a1": 1, "host-b2": 1}
    assert fake.scans == 0  # the index was maintained by record_deploy_start

    # second read: index exists, still no scan
    assert _collect_inflight_deploys(fake) == {"host-a1": 1, "host-b2": 1}
    assert fake.scans == 0

    placement.record_deploy_end("host-a1")
    assert _collect_inflight_deploys(fake) == {"host-b2": 1}
    assert fake.scans == 0

    placement.record_deploy_end("host-b2")
    assert _collect_inflight_deploys(fake) == {}
    assert fake.scans == 0
    # sentinel keeps the index key present so no future seed scan is needed
    assert placement.INFLIGHT_INDEX_SENTINEL in fake.smembers(
        placement.INFLIGHT_INDEX_KEY
    )


def test_seed_adopts_counters_created_before_upgrade(monkeypatch):
    """A pre-existing inflight counter is found once by the bounded seed scan."""
    from app.main import _collect_inflight_deploys

    fake = _FakeRedis()
    fake.strings["inflight:deploys:legacy-1"] = "3"
    _wire_fake_redis(monkeypatch, fake)

    assert _collect_inflight_deploys(fake) == {"legacy-1": 3}
    assert fake.scans == 1
    assert "legacy-1" in fake.smembers(placement.INFLIGHT_INDEX_KEY)

    assert _collect_inflight_deploys(fake) == {"legacy-1": 3}
    assert fake.scans == 1
