"""Bounded Postgres row-lock waits for teardown work.

Teardown steps take ``SELECT ... FOR UPDATE`` on the cleanup row and then do
provider I/O. Without a bound, a session that keeps its transaction open while
it talks to a cluster makes every other tick for that row wait for minutes and
then fail on its own storage gate, which looks like a slow storage scan.
"""

from sqlalchemy import text

LOCK_WAIT_SECONDS = 5
LOCK_TIMEOUT_REASON = (
    "Database lock timeout; another teardown transaction holds the row"
)
_LOCK_TIMEOUT_TOKENS = ("lock timeout", "lock not available", "55p03")


def bound_lock_wait(db, seconds=LOCK_WAIT_SECONDS):
    """Cap how long this transaction waits for a conflicting row lock.

    ``SET LOCAL`` needs an open transaction; executing it starts one. SQLite
    (the test/development fallback) has no statement-level lock timeout and is
    skipped. The caller may then raise ``lock_timeout`` (SQLSTATE 55P03) instead
    of blocking, which the cleanup retry path treats as transient contention.
    """
    bind = db.get_bind()
    if getattr(getattr(bind, "dialect", None), "name", "") != "postgresql":
        return
    db.execute(text(f"SET LOCAL lock_timeout = '{int(seconds)}s'"))


def is_lock_timeout(error):
    """True for a Postgres statement cancelled by ``lock_timeout``."""
    if getattr(getattr(error, "orig", None), "pgcode", None) == "55P03":
        return True
    value = str(error or "").lower()
    return any(token in value for token in _LOCK_TIMEOUT_TOKENS)
