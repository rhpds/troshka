"""Explicit adoption stamps absent attribution without rewriting owner history."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.managed_group import ManagedGroup
from app.models.metering import MeteringInterval
from app.models.project import Project
from app.models.quota import (
    QuotaAllocation,
    QuotaAudit,
    QuotaCharge,
    QuotaReadiness,
    QuotaReservation,
)
from app.models.user import User
from app.schemas.quota import AccountingUnavailable
from app.services import quota_accounting as accounting
from app.services import unassigned_adoption
from app.services.unassigned_adoption import adopt, restore_origin_membership

ERA = datetime(2026, 1, 1, tzinfo=UTC)


def _interval(project, start, end=None, attribution=None):
    return MeteringInterval(
        project_id=project.id,
        kind="vcpu",
        resource_id=f"vm-{uuid4()}",
        qty=Decimal("2"),
        unit_rate=Decimal("0.5"),
        started_at=start,
        ended_at=end,
        quota_attribution=attribution,
    )


@pytest.fixture
def case(isolated_quota_database):
    sessions = isolated_quota_database
    with sessions() as db:
        db.add(
            QuotaReadiness(
                id="unified-groups-v1",
                ready=False,
                details={"accounting_started_at": ERA.isoformat()},
            )
        )
        org = ManagedGroup(
            name="OpenShift Services",
            normalized_name=f"openshift services {uuid4()}",
            is_organization=True,
        )
        other = ManagedGroup(
            name=f"Other {uuid4()}",
            normalized_name=f"other {uuid4()}",
            is_organization=True,
        )
        admin = User(email=f"admin-{uuid4()}@example.com", role="admin")
        user = User(
            email=f"user-{uuid4()}@example.com", role="user", organization_id=None
        )
        db.add_all([org, other, admin, user])
        db.commit()
        project = Project(name="existing work", owner_id=user.id, state="active")
        db.add(project)
        db.commit()
        closed = _interval(project, ERA + timedelta(days=1), ERA + timedelta(days=2))
        closed.quota_accrued_through = closed.ended_at
        open_row = _interval(project, datetime.now(UTC) - timedelta(hours=1))
        db.add_all([closed, open_row])
        db.flush()
        allocation = QuotaAllocation(
            operation_id=f"op-{uuid4()}",
            project_id=project.id,
            owner_id=user.id,
            organization_id=org.id,
            state="active",
        )
        reservation = QuotaReservation(
            operation_id=f"res-{uuid4()}",
            project_id=project.id,
            owner_id=user.id,
            organization_id=org.id,
            state="confirmed",
        )
        charge = QuotaCharge(
            project_id=project.id,
            project_name=project.name,
            owner_id=user.id,
            owner_name=user.email,
            organization_id=org.id,
            organization_name="stale name",
            source="interval",
            source_id=closed.id,
            start_at=closed.started_at,
            end_at=closed.ended_at,
            kind="vcpu",
            quantity=Decimal("2"),
            rate=Decimal("0.5"),
            amount=Decimal("0.5"),
        )
        db.add_all([allocation, reservation, charge])
        db.commit()
        ids = SimpleNamespace(
            org=org.id, other=other.id, admin=admin.id, user=user.id, project=project.id
        )
    return sessions, ids


def _call(sessions, ids, **kwargs):
    options = {
        "user_ref": ids.user,
        "organization_ref": ids.org,
        "actor_ref": ids.admin,
        "reason": "Employer confirmed as OpenShift Services since onboarding",
    }
    options.update(kwargs)
    with sessions() as db:
        return adopt(db, **options)


def test_dry_run_then_apply_stamps_sources_and_preserves_history(case):
    sessions, ids = case
    dry = _call(sessions, ids)
    assert dry["changed"] is True and dry["source_count"] == 2
    with sessions() as db:
        assert db.get(User, ids.user).organization_id is None
        assert all(row.quota_attribution is None for row in db.query(MeteringInterval))
    applied = _call(
        sessions,
        ids,
        apply=True,
        writers_fenced=True,
        expected_digest=dry["inventory_digest"],
    )
    assert applied["changed"] is True and applied["stamped_source_count"] == 2
    with sessions() as db:
        user = db.get(User, ids.user)
        rows = db.query(MeteringInterval).order_by(MeteringInterval.started_at).all()
        assert user.organization_id == ids.org
        assert all(row.quota_attribution["organization_id"] == ids.org for row in rows)
        assert all(
            row.quota_attribution["organization_name"] == "OpenShift Services"
            for row in rows
        )
        charges = db.query(QuotaCharge).all()
        assert len(charges) == 2
        assert all(
            charge.organization_name == "OpenShift Services" for charge in charges
        )
        audit = db.query(QuotaAudit).filter_by(action="unassigned_work_adoption").one()
        assert audit.actor_id == ids.admin and audit.before["organization_id"] is None


def test_reapply_is_idempotent(case):
    sessions, ids = case
    dry = _call(sessions, ids)
    _call(
        sessions,
        ids,
        apply=True,
        writers_fenced=True,
        expected_digest=dry["inventory_digest"],
    )
    again = _call(sessions, ids)
    assert again["changed"] is False
    with sessions() as db:
        assert (
            db.query(QuotaAudit).filter_by(action="unassigned_work_adoption").count()
            == 1
        )


def test_conflicting_attribution_requires_review(case):
    sessions, ids = case
    with sessions() as db:
        row = db.query(MeteringInterval).first()
        row.quota_attribution = {
            "project_id": ids.project,
            "project_name": "existing work",
            "owner_id": ids.user,
            "owner_name": "user",
            "organization_id": ids.other,
            "organization_name": "Other",
        }
        db.commit()
    with pytest.raises(AccountingUnavailable, match="Conflicting attributed history"):
        _call(sessions, ids)


def test_pending_reservation_rejects_adoption(case):
    sessions, ids = case
    with sessions() as db:
        db.add(
            QuotaReservation(
                operation_id=f"pending-{uuid4()}",
                project_id=ids.project,
                owner_id=ids.user,
                organization_id=ids.org,
                state="pending",
            )
        )
        db.commit()
    with pytest.raises(AccountingUnavailable, match="in-flight"):
        _call(sessions, ids)


def test_requires_platform_administrator(case, monkeypatch):
    sessions, ids = case
    with sessions() as db:
        non_admin = User(email=f"user-{uuid4()}@example.com", role="user")
        db.add(non_admin)
        db.commit()
        actor = non_admin.id
    with pytest.raises(AccountingUnavailable, match="administrator"):
        _call(sessions, ids, actor_ref=actor)


def test_requires_disabled_enforcement(case, monkeypatch):
    sessions, ids = case
    monkeypatch.setattr(accounting, "quotas_enabled", lambda: True)
    with pytest.raises(AccountingUnavailable, match="enforcement disabled"):
        _call(sessions, ids)


def test_refuses_live_native_project_with_different_origin_organization(
    case, monkeypatch
):
    sessions, ids = case
    monkeypatch.setattr(
        unassigned_adoption.origin,
        "active",
        lambda db, project_id: SimpleNamespace(organization_id=None),
    )
    with pytest.raises(AccountingUnavailable, match="deploy-time organization"):
        _call(sessions, ids)


def test_source_crossing_era_is_split_at_accounting_start(case):
    sessions, ids = case
    with sessions() as db:
        db.query(MeteringInterval).delete()
        db.add(_interval(db.get(Project, ids.project), ERA - timedelta(days=2)))
        db.query(QuotaCharge).delete()
        db.commit()
    dry = _call(sessions, ids)
    result = _call(
        sessions,
        ids,
        apply=True,
        writers_fenced=True,
        expected_digest=dry["inventory_digest"],
    )
    assert result["split_source_count"] == 1
    with sessions() as db:
        rows = db.query(MeteringInterval).order_by(MeteringInterval.started_at).all()
        assert len(rows) == 2
        assert (
            rows[0].ended_at.replace(tzinfo=UTC) == ERA
            and rows[0].quota_attribution is None
        )
        assert rows[1].started_at.replace(tzinfo=UTC) == ERA
        assert rows[1].quota_attribution["organization_id"] == ids.org


def test_restore_origin_membership_keeps_attribution(case, monkeypatch):
    sessions, ids = case
    dry = _call(sessions, ids)
    _call(
        sessions,
        ids,
        apply=True,
        writers_fenced=True,
        expected_digest=dry["inventory_digest"],
    )
    monkeypatch.setattr(
        unassigned_adoption.origin,
        "active",
        lambda db, project_id: SimpleNamespace(organization_id=None),
    )
    with sessions() as db:
        result = restore_origin_membership(
            db,
            user_ref=ids.user,
            actor_ref=ids.admin,
            reason="Native origin intent requires the deploy-time organization",
            expected_organization=ids.org,
            apply=True,
            writers_fenced=True,
        )
    assert result["changed"] is True and result["organization_id"] is None
    with sessions() as db:
        assert db.get(User, ids.user).organization_id is None
        assert db.query(QuotaCharge).filter_by(owner_id=ids.user).count() == 2
        assert all(
            row.quota_attribution["organization_id"] == ids.org
            for row in db.query(MeteringInterval)
        )
        assert (
            db.query(QuotaAudit)
            .filter_by(action="unassigned_work_adoption_membership_restored")
            .count()
            == 1
        )
