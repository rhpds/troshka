"""Operator pauses use their own keys and are checked explicitly."""

from app.services import native_quiesce


class FakeRedis:
    def __init__(self):
        self.data = {}

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    def get(self, key):
        return self.data.get(key)

    def delete(self, key):
        self.data.pop(key, None)


def test_cleanup_pause_roundtrip_uses_its_own_namespace():
    redis = FakeRedis()

    native_quiesce.pause_cleanup(redis, "cleanup-1", "release")

    assert native_quiesce.cleanup_paused(redis, "cleanup-1")
    assert native_quiesce.cleanup_key("cleanup-1") in redis.data
    assert list(redis.data) == ["native:quiesce:cleanup:cleanup-1"]

    native_quiesce.resume_cleanup(redis, "cleanup-1")
    assert not native_quiesce.cleanup_paused(redis, "cleanup-1")


def test_collection_pause_roundtrip_uses_its_own_namespace():
    redis = FakeRedis()

    native_quiesce.pause_collection(redis, "domain", "project", "release")

    assert native_quiesce.collection_paused(redis, "domain", "project")
    assert list(redis.data) == ["native:quiesce:collection:domain:project"]

    native_quiesce.resume_collection(redis, "domain", "project")
    assert not native_quiesce.collection_paused(redis, "domain", "project")


def test_dispatch_pending_honors_an_operator_pause(monkeypatch):
    from app.services import native_project_namespace_cleanup as cleanup

    redis = FakeRedis()
    enqueued = []
    monkeypatch.setattr(
        "app.core.redis.enqueue_job", lambda *args, **kwargs: enqueued.append(args)
    )

    native_quiesce.pause_cleanup(redis, "cleanup-1", "release")
    assert cleanup.dispatch_pending(redis, [("cleanup-1", "fencing")]) == 0
    assert enqueued == []

    native_quiesce.resume_cleanup(redis, "cleanup-1")
    assert cleanup.dispatch_pending(redis, [("cleanup-1", "fencing")]) == 1
    assert enqueued


def test_dispatch_collection_honors_an_operator_pause():
    from app.services import native_collection_jobs as jobs

    redis = FakeRedis()
    native_quiesce.pause_collection(redis, "domain", "project", "release")

    assert jobs._dispatch_collection(redis, "domain", "project", True) == 0
    assert redis.data == {
        "native:quiesce:collection:domain:project": "operator:release"
    }
