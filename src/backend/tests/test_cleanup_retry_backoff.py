"""Native cleanup retry backoff and publication-freshness bounds.

A teardown that cannot progress used to re-enqueue every minute forever, which
produced the project_lifecycle failed-job backlog. These tests pin the two
behaviours that keep that bounded: per-scope exponential backoff with an attempt
cap, and a publication margin that charges a slow fence recheck to the recheck
rather than to the storage snapshot.
"""

from unittest.mock import patch

import pytest


class RedisMemory:
    """Atomic Redis contract fake with an explicit simulated clock."""

    def __init__(self):
        self.values = {}
        self.now = 0

    def get(self, key):
        value = self.values.get(key)
        return value[0] if value and value[1] > self.now else None

    def set(self, key, value, *, nx=False, ex, xx=False):
        if nx and self.get(key) is not None:
            return False
        if xx and self.get(key) is None:
            return False
        self.values[key] = (value, self.now + ex)
        return True


def _dispatch(redis, pending):
    from app.services import native_project_namespace_cleanup as cleanup

    with patch("app.core.redis.enqueue_job") as enqueue:
        count = cleanup.dispatch_pending(redis, pending)
    return count, enqueue.call_count


def test_backoff_is_exponential_per_phase_family():
    from app.services import native_project_namespace_cleanup as cleanup

    assert cleanup.backoff_seconds("fencing", 1) == 60
    assert cleanup.backoff_seconds("fencing", 2) == 120
    assert cleanup.backoff_seconds("fencing", 3) == 240
    # Never more than an hour between attempts for a stuck teardown.
    assert cleanup.backoff_seconds("fencing", 20) == 3600
    # Settlement polls stay tight but still gain a bounded ceiling.
    assert cleanup.backoff_seconds("namespace_absent", 1) == 10
    assert cleanup.backoff_seconds("namespace_absent", 20) == 60


def test_successive_attempts_back_off_instead_of_hammering():
    redis = RedisMemory()
    delays = []
    for _ in range(4):
        assert _dispatch(redis, [("cid", "fencing")])[0] == 1
        delays.append(redis.values["native:namespace-cleanup:cid"][1] - redis.now)
        # Advance past the poll window so the next dispatch is allowed.
        redis.now += delays[-1]
    assert delays == [60, 120, 240, 480]


def test_phase_advance_resets_backoff():
    redis = RedisMemory()
    assert _dispatch(redis, [("cid", "fencing")])[0] == 1
    redis.now += 60
    assert _dispatch(redis, [("cid", "fencing")])[0] == 1
    assert redis.values["native:namespace-cleanup:cid"][1] - redis.now == 120
    # The teardown progressed to the next phase, so its backoff starts over.
    redis.now += 120
    assert _dispatch(redis, [("cid", "vm_delete_requested")])[0] == 1
    assert redis.values["native:namespace-cleanup:cid"][1] - redis.now == 60


def test_retries_stop_after_the_attempt_cap():
    from app.services import native_project_namespace_cleanup as cleanup

    redis = RedisMemory()
    for _ in range(cleanup.CLEANUP_MAX_ATTEMPTS):
        assert _dispatch(redis, [("capped", "fencing")])[0] == 1
        redis.now += cleanup.CLEANUP_MAX_BACKOFF_SECONDS
    # Further dispatches are refused: no enqueue and no new poll window.
    assert _dispatch(redis, [("capped", "fencing")]) == (0, 0)
    assert redis.now >= redis.values["native:namespace-cleanup:capped"][1] - (
        cleanup.CLEANUP_MAX_BACKOFF_SECONDS
    )
    assert cleanup._attempt_state(redis, "capped", "fencing") == (
        cleanup.CLEANUP_MAX_ATTEMPTS + 1
    )


def test_running_job_does_not_inflate_the_attempt_count():
    from app.services import native_project_namespace_cleanup as cleanup

    redis = RedisMemory()
    redis.set("native:namespace-cleanup:cid:executing", "worker", ex=1200)
    assert _dispatch(redis, [("cid", "fencing")]) == (0, 0)
    assert redis.get(cleanup._retry_key("cid")) is None


def test_skipped_dispatch_does_not_persist_an_attempt():
    from app.services import native_project_namespace_cleanup as cleanup

    redis = RedisMemory()
    # An outstanding poll window (another API replica won the SET NX) means this
    # dispatch did no work, so it must not consume an attempt.
    redis.set("native:namespace-cleanup:cid", "queued", ex=60)
    assert _dispatch(redis, [("cid", "fencing")]) == (0, 0)
    assert redis.get(cleanup._retry_key("cid")) is None


def test_publish_freshness_covers_one_scan_budget(monkeypatch):
    from app.services import native_cleanup_storage as storage
    from app.services import native_origin_custody as custody

    class Config:
        @staticmethod
        def get(key, default=None):
            return (
                900 if key == "native_origin.verification_timeout_seconds" else default
            )

    monkeypatch.setattr("app.core.config.config", Config)
    margin = storage._publish_freshness()
    assert margin == custody.PUBLISH_FRESHNESS_SECONDS + 900
    # Still inside the hard ceiling every caller is clamped to.
    assert custody.publication_freshness(margin) == margin


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (None, 60),  # untouched default
        (0, 60),  # cannot tighten below the default
        (150, 150),  # widened for a slow fence recheck
        (1800, 1800),
        (99999, 1800),  # hard ceiling: no caller may publish an old snapshot
    ],
)
def test_publication_freshness_is_bounded(requested, expected):
    from app.services import native_origin_custody as custody

    assert custody.publication_freshness(requested) == expected


class TestInventoryDiff:
    """The retention recheck keeps one bounded read phase, so a mismatch fails
    the reconcile. The log must say which resources moved."""

    @staticmethod
    def _row(name, kind="TroshkaVM", status=None):
        return {
            "kind": kind,
            "metadata": {"name": name, "namespace": "troshka-x", "uid": "u1"},
            "spec": {"a": 1},
            "status": status or {"state": "Ready"},
        }

    def test_identical_inventories_report_no_difference(self):
        from app.services import native_cleanup_storage as storage

        rows = [self._row("vm-a")]
        assert storage._inventory_diff(rows, rows) == "no digest difference"

    def test_names_added_removed_and_changed(self):
        from app.services import native_cleanup_storage as storage

        before = [self._row("vm-a"), self._row("vm-gone")]
        after = [
            self._row("vm-a", status={"state": "Reconfiguring"}),
            self._row("vm-new"),
        ]
        diff = storage._inventory_diff(before, after)
        assert "added=['vm-new']" in diff
        assert "removed=['vm-gone']" in diff
        assert "changed=['vm-a']" in diff

    def test_bookkeeping_only_churn_is_not_a_change(self):
        from app.services import native_cleanup_storage as storage

        # resourceVersion/managedFields are already excluded from comparison.
        before = [self._row("vm-a")]
        after = [self._row("vm-a")]
        after[0]["metadata"]["resourceVersion"] = "999"
        after[0]["metadata"]["managedFields"] = [{"manager": "kopf"}]
        assert storage._same_inventory(before, after)
        assert storage._inventory_diff(before, after) == "no digest difference"


class TestFailureReason:
    """A failed tick must be diagnosable without leaking third-party text."""

    def test_curated_domain_messages_are_surfaced(self):
        from app.schemas.quota import AccountingUnavailable
        from app.services import native_project_namespace_cleanup as cleanup

        assert (
            cleanup._failure_reason(ValueError("Origin verification must be fresh"))
            == "Origin verification must be fresh"
        )
        assert (
            cleanup._failure_reason(
                AccountingUnavailable("Verified storage coverage required")
            )
            == "Verified storage coverage required"
        )

    def test_third_party_errors_are_class_only(self):
        from app.services import native_project_namespace_cleanup as cleanup

        class ProviderApiError(Exception):
            pass

        reason = cleanup._failure_reason(
            ProviderApiError("https://api:6443/x?token=SECRET")
        )
        assert reason == "ProviderApiError: cleanup did not complete; retry required"
        assert "SECRET" not in reason

    def test_reason_is_bounded(self):
        from app.services import native_project_namespace_cleanup as cleanup

        reason = cleanup._failure_reason(ValueError("x" * 5000))
        assert len(reason) == cleanup._MAX_REASON_LENGTH


class TestProjectIdentityDiagnostic:
    """'absent' and 'duplicated' need different investigations."""

    @staticmethod
    def _root(namespace="troshka-x"):
        return type(
            "R",
            (),
            {
                "namespace": namespace,
                "namespace_uid": "ns-uid",
                "project_cr_uid": "cr-uid",
                "project_id": "p-1",
                "deployment_generation": None,
            },
        )()

    def test_server_reports_absent(self):
        from app.services import kubevirt_storage_enrollment as enrollment

        class Kube:
            @staticmethod
            def namespace(name):
                return {"metadata": {"uid": "ns-uid"}}

            @staticmethod
            def projects(name):
                return []

        with patch.object(enrollment, "_project_in_teardown", return_value=False):
            with pytest.raises(ValueError) as excinfo:
                enrollment._verify_project(Kube(), self._root())
        message = str(excinfo.value)
        assert "count=0" in message
        assert "troshka-x" in message

    def test_server_reports_duplicates_with_names(self):
        from app.services import kubevirt_storage_enrollment as enrollment

        class Kube:
            @staticmethod
            def namespace(name):
                return {"metadata": {"uid": "ns-uid"}}

            @staticmethod
            def projects(name):
                return [
                    {"metadata": {"name": "a", "uid": "aaaaaaaa-1"}},
                    {"metadata": {"name": "b", "uid": "bbbbbbbb-2"}},
                ]

        with pytest.raises(ValueError) as excinfo:
            enrollment._verify_project(Kube(), self._root())
        message = str(excinfo.value)
        assert "count=2" in message
        assert "a@aaaaaaaa" in message and "b@bbbbbbbb" in message


class TestRetiredPinRoots:
    """A deleted project leaves its root in the enrollment pins; that must not
    block cleanups for other projects on the same cluster."""

    @staticmethod
    def _identity(pid):
        return type(
            "I",
            (),
            {
                "project_id": pid,
                "host_id": "h",
                "provider_id": "p",
                "owner_id": "o",
                "organization_id": None,
                "updated_at": None,
            },
        )()

    def test_retired_unrelated_root_is_tolerated(self):
        from unittest.mock import patch

        from app.services import native_origin_custody as custody

        subject = self._identity("live-1")
        retired = self._identity("gone-1")
        live = subject

        def identity_if_live(db, pid):
            return None if pid == "gone-1" else live

        with patch(
            "app.services.kubevirt_storage_enrollment.identity_if_live",
            identity_if_live,
        ):
            custody._require_live_identities(None, [subject, retired], "live-1")

    def test_retired_subject_root_fails(self):
        from unittest.mock import patch

        import pytest as _pytest

        from app.services import native_origin_custody as custody

        subject = self._identity("gone-1")
        with patch(
            "app.services.kubevirt_storage_enrollment.identity_if_live",
            lambda db, pid: None,
        ):
            with _pytest.raises(ValueError):
                custody._require_live_identities(None, [subject], "gone-1")

    def test_changed_live_identity_still_fails(self):
        from unittest.mock import patch

        import pytest as _pytest

        from app.services import native_origin_custody as custody

        stored = self._identity("live-1")
        changed = type(
            "I",
            (),
            {
                "project_id": "live-1",
                "host_id": "DIFFERENT",
                "provider_id": "p",
                "owner_id": "o",
                "organization_id": None,
                "updated_at": None,
            },
        )()
        with patch(
            "app.services.kubevirt_storage_enrollment.identity_if_live",
            lambda db, pid: changed,
        ):
            with _pytest.raises(ValueError):
                custody._require_live_identities(None, [stored], "live-1")


class TestTransientContention:
    """A read race must not consume exponential backoff."""

    def test_classification(self):
        from app.services import native_project_namespace_cleanup as cleanup

        assert cleanup.is_transient_contention("Origin enrollment predecessor changed")
        assert cleanup.is_transient_contention(
            "Cleanup resources changed during storage retention"
        )
        assert cleanup.is_transient_contention("Origin verification must be fresh")
        assert not cleanup.is_transient_contention("bmc_media_attachment_changed")
        assert not cleanup.is_transient_contention("")

    def test_transient_retries_quickly_and_keeps_the_attempt_count(self):
        from app.services import native_project_namespace_cleanup as cleanup

        redis = RedisMemory()
        redis.set(cleanup._transient_key("cid"), "1", ex=600)
        assert _dispatch(redis, [("cid", "fencing")])[0] == 1
        # 60s poll, and no attempt recorded.
        assert redis.values["native:namespace-cleanup:cid"][1] - redis.now == (
            cleanup.TRANSIENT_RETRY_SECONDS
        )
        assert redis.get(cleanup._retry_key("cid")) is None

    def test_transient_bypasses_the_attempt_cap(self):
        from app.services import native_project_namespace_cleanup as cleanup

        redis = RedisMemory()
        # Pretend backoff had already exhausted this scope.
        redis.set(
            cleanup._retry_key("cid"),
            f"fencing|{cleanup.CLEANUP_MAX_ATTEMPTS + 1}",
            ex=600,
        )
        assert _dispatch(redis, [("cid", "fencing")])[0] == 0
        redis.set(cleanup._transient_key("cid"), "1", ex=600)
        assert _dispatch(redis, [("cid", "fencing")])[0] == 1


class TestSuccessResetsBackoff:
    """Only failures should back off; a progressing tick polls at the base rate."""

    def test_successful_tick_clears_retry_state(self):
        import redis as _redis

        from app.services import native_project_namespace_cleanup as cleanup

        class FakeRedis:
            def __init__(self):
                self.deleted = []

            def delete(self, *keys):
                self.deleted.extend(keys)
                return len(keys)

        fake = FakeRedis()
        with patch.object(_redis.Redis, "from_url", return_value=fake, create=True):
            with patch("app.core.redis.get_redis_raw", return_value=fake):
                cleanup._reset_backoff("cid-1")
        assert fake.deleted == [cleanup._retry_key("cid-1")]

    def test_reset_never_raises(self):
        from app.services import native_project_namespace_cleanup as cleanup

        with patch("app.core.redis.get_redis_raw", side_effect=RuntimeError("down")):
            cleanup._reset_backoff("cid-1")


class TestMarkerDiff:
    """A marker that never stabilises names the field that moved."""

    def test_top_level_field(self):
        from app.services import native_project_namespace_cleanup as cleanup

        stored = {"version": 1, "rootUid": "a", "operator": {"uid": "x"}}
        computed = {"version": 1, "rootUid": "b", "operator": {"uid": "x"}}
        assert cleanup._marker_diff(stored, computed) == ["rootUid"]

    def test_nested_operator_field(self):
        from app.services import native_project_namespace_cleanup as cleanup

        stored = {"qualification": {"imageId": "sha256:1"}, "operator": {"uid": "p"}}
        computed = {"qualification": {"imageId": "sha256:2"}, "operator": {"uid": "p"}}
        assert cleanup._marker_diff(stored, computed) == ["qualification.imageId"]

    def test_identical_and_missing(self):
        from app.services import native_project_namespace_cleanup as cleanup

        same = {"version": 1, "operator": {"uid": "x"}}
        assert cleanup._marker_diff(same, dict(same)) == []
        assert cleanup._marker_diff(None, same) == ["<no stored marker>"]


class TestSealWithCollection:
    """A domain-bound teardown must ask for the observation seal() needs."""

    def test_requests_collection_when_coverage_is_missing(self):
        from app.schemas.quota import AccountingUnavailable
        from app.services import native_project_namespace_cleanup as cleanup

        calls = []

        def seal(db, api, work):
            raise AccountingUnavailable(
                "Verified storage coverage required before destructive cleanup"
            )

        work = type("W", (), {"id": "cleanup-1", "authority": object()})()
        with patch.object(
            cleanup, "request_settlement_collection", return_value=True
        ) as req:
            with pytest.raises(AccountingUnavailable):
                cleanup._seal_with_collection(None, None, work, seal, lambda w: None)
        req.assert_called_once()
        calls.append(1)

    def test_does_not_request_when_seal_succeeds(self):
        from app.services import native_project_namespace_cleanup as cleanup

        work = type("W", (), {"id": "cleanup-1"})()
        with patch.object(cleanup, "request_settlement_collection") as req:
            assert (
                cleanup._seal_with_collection(
                    None, None, work, lambda d, a, w: "sealed", None
                )
                == "sealed"
            )
        req.assert_not_called()

    def test_real_debt_still_propagates(self):
        from app.schemas.quota import AccountingUnavailable
        from app.services import native_project_namespace_cleanup as cleanup

        def seal(db, api, work):
            raise AccountingUnavailable("pending_pvc:abc")

        work = type("W", (), {"id": "c"})()
        with patch.object(cleanup, "request_settlement_collection", return_value=True):
            with pytest.raises(AccountingUnavailable):
                cleanup._seal_with_collection(None, None, work, seal, None)


class TestCollectionTimeoutCeiling:
    """The collection budget must exceed a real namespace scan."""

    def test_ceiling_allows_a_full_scan(self):
        from app.services import native_collection_jobs as jobs

        assert jobs.MAX_COLLECTION_JOB_TIMEOUT >= 1800

    def test_configured_budget_is_honoured_up_to_the_ceiling(self):
        from app.services import native_collection_jobs as jobs

        with patch.object(jobs, "settings", return_value={"job_timeout_seconds": 2400}):
            assert jobs._timeout() == 2400
        with patch.object(
            jobs, "settings", return_value={"job_timeout_seconds": 99999}
        ):
            assert jobs._timeout() == jobs.MAX_COLLECTION_JOB_TIMEOUT
        with patch.object(jobs, "settings", return_value={}):
            assert jobs._timeout() == jobs._scan_budget() + 120


class TestConvergeInsteadOfDeadlock:
    """One project finishing must not break verification for its neighbours."""

    @staticmethod
    def _root(namespace="troshka-x", project_id="p-1"):
        return type(
            "R",
            (),
            {
                "namespace": namespace,
                "namespace_uid": "ns-uid",
                "project_cr_uid": "cr-uid",
                "project_id": project_id,
                "deployment_generation": None,
            },
        )()

    @staticmethod
    def _kube(projects):
        class K:
            @staticmethod
            def namespace(name):
                return {"metadata": {"uid": "ns-uid"}}

            @staticmethod
            def projects(name):
                return projects

        return K()

    def test_absent_cr_is_tolerated_while_its_project_is_in_teardown(self):
        from app.services import kubevirt_storage_enrollment as enrollment

        with patch.object(enrollment, "_project_in_teardown", return_value=True):
            enrollment._verify_project(self._kube([]), self._root())

    def test_absent_cr_for_a_live_project_still_fails(self):
        from app.services import kubevirt_storage_enrollment as enrollment

        with patch.object(enrollment, "_project_in_teardown", return_value=False):
            with pytest.raises(ValueError, match="count=0"):
                enrollment._verify_project(self._kube([]), self._root())

    def test_duplicates_still_fail_even_in_teardown(self):
        from app.services import kubevirt_storage_enrollment as enrollment

        dupes = [
            {"metadata": {"name": "a", "uid": "u1"}},
            {"metadata": {"name": "b", "uid": "u2"}},
        ]
        with patch.object(enrollment, "_project_in_teardown", return_value=True):
            with pytest.raises(ValueError, match="count=2"):
                enrollment._verify_project(self._kube(dupes), self._root())


class TestCleanupJobTimeout:
    """The tick does the scan inline, so its timeout must exceed the scan."""

    def test_timeout_exceeds_the_verification_budget(self):
        from app.services import native_project_namespace_cleanup as cleanup

        assert cleanup.CLEANUP_JOB_TIMEOUT > cleanup._verification_budget_seconds()
        assert cleanup.CLEANUP_JOB_TIMEOUT >= 1800

    def test_budget_falls_back_when_config_is_odd(self):
        from app.services import native_project_namespace_cleanup as cleanup

        with patch(
            "app.core.config.config",
            type("C", (), {"native_origin": {"verification_timeout_seconds": "x"}})(),
        ):
            assert cleanup._verification_budget_seconds() == 900
