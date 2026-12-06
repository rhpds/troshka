"""Bounded teardown row-lock waits and their transient classification."""

from app.services.db_locks import LOCK_TIMEOUT_REASON, bound_lock_wait, is_lock_timeout


class _Dialect:
    def __init__(self, name):
        self.name = name


class _Bind:
    def __init__(self, name):
        self.dialect = _Dialect(name)


class _DB:
    def __init__(self, name="postgresql"):
        self.bind = _Bind(name)
        self.statements = []

    def get_bind(self):
        return self.bind

    def execute(self, statement):
        self.statements.append(str(statement))


def test_bound_lock_wait_sets_local_timeout_on_postgres():
    db = _DB("postgresql")

    bound_lock_wait(db)

    assert db.statements == ["SET LOCAL lock_timeout = '5s'"]


def test_bound_lock_wait_skips_non_postgres():
    db = _DB("sqlite")

    bound_lock_wait(db)

    assert db.statements == []


def _timeout_error(message="canceling statement due to lock timeout"):
    error = Exception(message)
    error.orig = type("Orig", (), {"pgcode": "55P03"})()
    return error


def test_is_lock_timeout_detects_sqlstate_and_message():
    assert is_lock_timeout(_timeout_error())
    assert is_lock_timeout(Exception("ERROR: lock timeout"))
    assert not is_lock_timeout(Exception("boom"))


def test_lock_timeout_is_curated_and_transient():
    from app.services.native_project_namespace_cleanup import (
        _failure_reason,
        is_transient_contention,
    )

    reason = _failure_reason(_timeout_error("SELECT secret FROM table"))

    assert reason == LOCK_TIMEOUT_REASON
    assert "SELECT" not in reason
    assert is_transient_contention(reason)
