"""Explicit operator adoption of one unassigned owner's existing work.

Adoption is an attested correction, never an inferred employer: the operator
names the user, destination organization and reason. Only absent source stamps
are filled, matching live ledger rows are moved, and owner documents are never
rewritten. Any conflicting identity aborts the whole transaction.
"""

import json
import uuid
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import or_, text

from app.models.managed_group import ManagedGroup
from app.models.metering import MeteringInterval
from app.models.project import Project
from app.models.quota import (
    QuotaAction,
    QuotaAllocation,
    QuotaAudit,
    QuotaCharge,
    QuotaReservation,
)
from app.models.user import User
from app.models.workload_run import WorkloadRun
from app.schemas.quota import AccountingUnavailable
from app.services import native_deployment_origin as origin
from app.services import quota_accounting as accounting
from app.services.quota_locks import lock_rows

ACTION = "unassigned_work_adoption"
TRANSIENT_PROJECT_STATES = ("deploying", "destroying", "starting", "stopping")
BLOCKING_RESERVATIONS = ("pending", "dispatched", "reconciling")
BLOCKING_ACTIONS = ("pending", "issued", "failed")
# Row locks cover user/group/project/ledger identity. Only new source writers need
# a table-level block; a full-table EXCLUSIVE lock conflicts with unrelated FK
# key-share traffic and is not required for one owner's adoption.
WRITE_BLOCKED_TABLES = ("metering_intervals",)
STAMP_KEYS = {
    "project_id",
    "project_name",
    "owner_id",
    "owner_name",
    "organization_id",
    "organization_name",
}


def _utc(value):
    return accounting.utc(value)


def _digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _as_uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError):
        return None


def _resolve_user(db, reference):
    identity = _as_uuid(reference)
    user = db.get(User, identity) if identity else None
    if user is None and isinstance(reference, str):
        user = (
            db.query(User)
            .filter(User.email == reference.strip().lower())
            .populate_existing()
            .first()
        )
    if user is None:
        raise AccountingUnavailable("User not found")
    return user


def _resolve_organization(db, reference):
    identity = _as_uuid(reference)
    group = db.get(ManagedGroup, identity) if identity else None
    if group is None and isinstance(reference, str):
        group = (
            db.query(ManagedGroup)
            .filter(ManagedGroup.normalized_name == reference.strip().casefold())
            .populate_existing()
            .first()
        )
    if group is None:
        raise AccountingUnavailable("Organization not found")
    if not group.is_organization:
        raise AccountingUnavailable("Target group is not an organization")
    return group


def _lock_boundary(db, apply):
    if not apply:
        return  # Dry runs take no writer locks; apply revalidates under them.
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        tables = ", ".join('"' + name + '"' for name in WRITE_BLOCKED_TABLES)
        db.execute(text(f"LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    elif dialect == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        raise AccountingUnavailable(
            "Unassigned adoption requires PostgreSQL (SQLite rehearsal only)"
        )


def _projects(db, user):
    return (
        db.query(Project)
        .filter(Project.owner_id == user.id)
        .order_by(Project.id)
        .populate_existing()
        .all()
    )


def _sources(db, project_ids):
    if not project_ids:
        return []
    return (
        db.query(MeteringInterval)
        .filter(MeteringInterval.project_id.in_(project_ids))
        .order_by(MeteringInterval.started_at, MeteringInterval.id)
        .with_for_update()
        .populate_existing()
        .all()
    )


def _ledger(db, user, project_ids):
    owner_or_project = or_(
        QuotaAllocation.owner_id == user.id,
        QuotaAllocation.project_id.in_(project_ids),
    )
    allocations = (
        db.query(QuotaAllocation)
        .filter(owner_or_project, QuotaAllocation.state != "released")
        .with_for_update()
        .populate_existing()
        .all()
    )
    owner_or_project = or_(
        QuotaReservation.owner_id == user.id,
        QuotaReservation.project_id.in_(project_ids),
    )
    reservations = (
        db.query(QuotaReservation)
        .filter(owner_or_project, QuotaReservation.state != "released")
        .with_for_update()
        .populate_existing()
        .all()
    )
    return allocations, reservations


def _charges(db, project_ids):
    if not project_ids:
        return []
    return (
        db.query(QuotaCharge)
        .filter(QuotaCharge.project_id.in_(project_ids))
        .with_for_update()
        .populate_existing()
        .all()
    )


def _pending_work(db, user, projects):
    ids = [project.id for project in projects]
    if any(project.state in TRANSIENT_PROJECT_STATES for project in projects):
        raise AccountingUnavailable(
            "Adoption rejects pending or ambiguous in-flight project work"
        )
    checks = (
        db.query(QuotaReservation).filter(
            or_(
                QuotaReservation.owner_id == user.id,
                QuotaReservation.project_id.in_(ids),
            ),
            QuotaReservation.state.in_(BLOCKING_RESERVATIONS),
        ),
        db.query(QuotaAllocation).filter(
            or_(
                QuotaAllocation.owner_id == user.id,
                QuotaAllocation.project_id.in_(ids),
            ),
            QuotaAllocation.state == "reconciling",
        ),
        db.query(QuotaAction).filter(
            or_(
                (QuotaAction.scope == "user") & (QuotaAction.scope_id == user.id),
                (QuotaAction.scope == "project") & (QuotaAction.scope_id.in_(ids)),
            ),
            QuotaAction.state.in_(BLOCKING_ACTIONS),
        ),
        db.query(WorkloadRun).filter(
            WorkloadRun.project_id.in_(ids),
            WorkloadRun.status.in_(("pending", "running")),
        ),
    )
    if any(query.first() is not None for query in checks):
        raise AccountingUnavailable(
            "Adoption rejects pending or ambiguous in-flight project work"
        )


def _validate_sources(sources, organization_id, era_start, charge_ends):
    for row in sources:
        if row.quota_attribution is not None:
            stamp = row.quota_attribution
            if not isinstance(stamp, dict) or set(stamp) != STAMP_KEYS:
                raise AccountingUnavailable(
                    "Existing source attribution requires reconciliation"
                )
            if stamp["organization_id"] != organization_id:
                raise AccountingUnavailable(
                    "Conflicting attributed history requires review"
                )
        if row.quota_accrued_through is not None:
            if _utc(row.quota_accrued_through) > _utc(row.started_at):
                if row.id not in charge_ends:
                    raise AccountingUnavailable(
                        "Materialized source cursor requires reconciliation"
                    )
        if row.id in charge_ends and (
            row.quota_accrued_through is None
            or _utc(row.quota_accrued_through) != charge_ends[row.id]
        ):
            raise AccountingUnavailable("Materialized charges require reconciliation")
        if era_start is not None and _utc(row.started_at) < era_start:
            end = _utc(row.ended_at) if row.ended_at else None
            crosses = end is None or end > era_start
            if crosses and (
                row.quota_accrued_through is not None or row.id in charge_ends
            ):
                raise AccountingUnavailable(
                    "Source crossing accounting start requires reconciliation"
                )


def _validate(
    db,
    user,
    organization,
    projects,
    sources,
    allocations,
    reservations,
    charges,
    era_start,
):
    if user.organization_id not in (None, organization.id):
        raise AccountingUnavailable(
            "User belongs to another organization; transfer requires review"
        )
    charge_ends = {}
    for row in charges:
        if row.source == "interval":
            charge_ends[row.source_id] = max(
                charge_ends.get(row.source_id, _utc(row.end_at)), _utc(row.end_at)
            )
    _validate_sources(sources, organization.id, era_start, charge_ends)
    if any(row.organization_id != organization.id for row in charges):
        raise AccountingUnavailable("Charges belong to another organization")
    for row in [*allocations, *reservations]:
        if row.organization_id != organization.id:
            raise AccountingUnavailable("Live ledger belongs to another organization")
    _pending_work(db, user, projects)


def _source_state(row):
    stamp = row.quota_attribution
    return {
        "id": row.id,
        "project_id": row.project_id,
        "kind": row.kind,
        "resource_id": row.resource_id,
        "started_at": _utc(row.started_at).isoformat(),
        "ended_at": _utc(row.ended_at).isoformat() if row.ended_at else None,
        "cursor": _utc(row.quota_accrued_through).isoformat()
        if row.quota_accrued_through
        else None,
        "organization_id": stamp.get("organization_id") if stamp else None,
    }


def _inventory(
    user, organization, era_start, projects, sources, allocations, reservations, charges
):
    state = {
        "user_id": user.id,
        "organization_id": organization.id,
        "accounting_started_at": era_start.isoformat() if era_start else None,
        "project_ids": [project.id for project in projects],
        "sources": [_source_state(row) for row in sources],
        "allocations": sorted((row.id, row.organization_id) for row in allocations),
        "reservations": sorted((row.id, row.organization_id) for row in reservations),
        "charges": sorted((row.id, row.organization_id) for row in charges),
    }
    return {
        "inventory_digest": _digest(state),
        "project_count": len(projects),
        "source_count": len(sources),
        "allocation_count": len(allocations),
        "reservation_count": len(reservations),
        "charge_count": len(charges),
        "accounting_started_at": state["accounting_started_at"],
    }


def _needs_change(
    user, organization, sources, allocations, reservations, charges, era_start
):
    if user.organization_id != organization.id:
        return True
    if any(row.organization_id != organization.id for row in charges):
        return True
    for row in [*allocations, *reservations]:
        if row.organization_id != organization.id:
            return True
    for row in sources:
        if _pre_era(row, era_start):
            continue
        if era_start is not None and _utc(row.started_at) < era_start:
            return True
        if row.quota_attribution is None:
            return True
        if row.quota_attribution.get("organization_id") != organization.id:
            return True
    return False


def _pre_era(row, era_start):
    if not era_start or row.ended_at is None:
        return False
    return _utc(row.started_at) < era_start and _utc(row.ended_at) <= era_start


def _stamp_sources(db, projects, sources, organization, era_start):
    stamps = {}
    split = stamped = 0
    for project in projects:
        stamps[project.id] = accounting.attribution(db, project, organization.id)
    for row in sources:
        if _pre_era(row, era_start):
            continue
        stamp = stamps[row.project_id]
        if era_start is not None and _utc(row.started_at) < era_start:
            row.ended_at = era_start
            db.add(
                MeteringInterval(
                    project_id=row.project_id,
                    kind=row.kind,
                    resource_id=row.resource_id,
                    qty=row.qty,
                    unit_rate=row.unit_rate,
                    host_id=row.host_id,
                    provider_type=row.provider_type,
                    started_at=era_start,
                    quota_attribution=stamp,
                )
            )
            split += 1
        elif row.quota_attribution is None:
            row.quota_attribution = stamp
            stamped += 1
    db.flush()
    return stamped, split


def _move_ledger(allocations, reservations, charges, organization, now):
    for row in [*allocations, *reservations]:
        if row.organization_id != organization.id:
            row.organization_id = organization.id
            row.updated_at = now
    for row in charges:
        row.organization_id = organization.id
        row.organization_name = organization.name
    return len(allocations) + len(reservations) + len(charges)


def _accrue(db, projects, now):
    before = (
        db.query(QuotaCharge)
        .filter(QuotaCharge.project_id.in_([project.id for project in projects]))
        .count()
    )
    for project in projects:
        accounting.accrue(db, project.id, now)
    db.flush()
    after = (
        db.query(QuotaCharge)
        .filter(QuotaCharge.project_id.in_([project.id for project in projects]))
        .count()
    )
    return after - before


def _result(
    mode, user, organization, inventory, stamped, split, moved, charges, changed
):
    return {
        "mode": mode,
        "user_id": user.id,
        "organization_id": organization.id,
        "changed": changed,
        "stamped_source_count": stamped,
        "split_source_count": split,
        "moved_ledger_count": moved,
        "materialized_charge_count": charges,
        **inventory,
    }


def adopt(
    db,
    *,
    user_ref,
    organization_ref,
    actor_ref,
    reason,
    expected_digest=None,
    apply=False,
    writers_fenced=False,
):
    """Fill absent attribution for one owner, atomically and idempotently."""
    if not isinstance(reason, str) or not reason.strip():
        raise AccountingUnavailable("Explicit adoption reason is required")
    if accounting.quotas_enabled():
        raise AccountingUnavailable("Adoption requires quota enforcement disabled")
    if apply and (not writers_fenced or not expected_digest):
        raise AccountingUnavailable(
            "Apply requires writer fence and the reviewed inventory digest"
        )
    if db.get_bind().dialect.name == "postgresql":
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    actor = _resolve_user(db, actor_ref)
    if actor.role != "admin":
        raise AccountingUnavailable("Platform administrator required for adoption")
    user = _resolve_user(db, user_ref)
    organization = _resolve_organization(db, organization_ref)
    for project in _projects(db, user):
        intent = origin.active(db, project.id)
        if (
            intent is not None
            and getattr(intent, "organization_id", None) != organization.id
        ):
            raise AccountingUnavailable(
                "Native origin intent records a different deploy-time organization; "
                "adopt only after finalization or with an operator intent rebase"
            )
    try:
        return _adopt_locked(
            db, actor, user, organization, reason.strip(), expected_digest, apply
        )
    except BaseException:
        db.rollback()
        raise


def _origin_organizations(db, projects):
    values = {}
    for project in projects:
        intent = origin.active(db, project.id)
        values[project.id] = (
            getattr(intent, "organization_id", None) if intent else None
        )
    return values


def restore_origin_membership(
    db,
    *,
    user_ref,
    actor_ref,
    reason,
    expected_organization,
    apply=False,
    writers_fenced=False,
):
    """Undo only the membership half of an adoption for live native projects.

    Attribution stamps and materialized charges are preserved. Native origin
    intents record the deploy-time organization and are immutable; a live
    project cannot outlive that identity. Re-run assignment after finalization.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise AccountingUnavailable("Explicit restoration reason is required")
    if accounting.quotas_enabled():
        raise AccountingUnavailable("Membership restoration requires quotas disabled")
    if apply and not writers_fenced:
        raise AccountingUnavailable("Apply requires the writer fence attestation")
    actor = _resolve_user(db, actor_ref)
    if actor.role != "admin":
        raise AccountingUnavailable("Platform administrator required")
    user = _resolve_user(db, user_ref)
    if db.get_bind().dialect.name == "postgresql":
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    try:
        projects = _projects(db, user)
        targets = _origin_organizations(db, projects)
        if len(set(targets.values())) > 1:
            raise AccountingUnavailable("Projects have conflicting deployment origins")
        target = next(iter(targets.values()), None)
        lock_rows(
            db,
            user_ids=[user.id],
            organization_ids=[
                value for value in (user.organization_id, target) if value
            ],
            project_ids=[project.id for project in projects],
        )
        user = db.get(User, user.id)
        if user.organization_id != expected_organization:
            raise AccountingUnavailable("Membership changed; re-run the dry check")
        if user.organization_id == target:
            db.rollback()
            return {
                "mode": "apply" if apply else "dry-run",
                "changed": False,
                "user_id": user.id,
                "organization_id": target,
            }
        if not apply:
            db.rollback()
            return {
                "mode": "dry-run",
                "changed": True,
                "user_id": user.id,
                "organization_id": target,
                "project_ids": list(targets),
            }
        before = user.organization_id
        user.organization_id = target
        db.add(
            QuotaAudit(
                actor_id=actor.id,
                scope="user",
                scope_id=user.id,
                action="unassigned_work_adoption_membership_restored",
                before={"organization_id": before},
                after={
                    "organization_id": target,
                    "reason": reason.strip(),
                    "project_ids": list(targets),
                },
                effective_at=datetime.now(UTC),
            )
        )
        db.flush()
        db.commit()
        return {
            "mode": "apply",
            "changed": True,
            "user_id": user.id,
            "organization_id": target,
            "project_ids": list(targets),
        }
    except BaseException:
        db.rollback()
        raise


def _adopt_locked(db, actor, user, organization, reason, expected_digest, apply):
    _lock_boundary(db, apply)
    now = datetime.now(UTC)
    era_start = accounting.accounting_started_at(db)
    projects = _projects(db, user)
    ids = [project.id for project in projects]
    lock_rows(
        db, user_ids=[user.id], organization_ids=[organization.id], project_ids=ids
    )
    user = db.get(User, user.id)
    organization = db.get(ManagedGroup, organization.id)
    sources = _sources(db, ids)
    allocations, reservations = _ledger(db, user, ids)
    charges = _charges(db, ids)
    _validate(
        db,
        user,
        organization,
        projects,
        sources,
        allocations,
        reservations,
        charges,
        era_start,
    )
    inventory = _inventory(
        user,
        organization,
        era_start,
        projects,
        sources,
        allocations,
        reservations,
        charges,
    )
    if expected_digest is not None and expected_digest != inventory["inventory_digest"]:
        raise AccountingUnavailable("Adoption inventory changed; re-inventory")
    if not _needs_change(
        user, organization, sources, allocations, reservations, charges, era_start
    ):
        db.rollback()
        return _result(
            "apply" if apply else "dry-run",
            user,
            organization,
            inventory,
            0,
            0,
            0,
            0,
            False,
        )
    if not apply:
        db.rollback()
        return _result("dry-run", user, organization, inventory, 0, 0, 0, 0, True)
    stamped, split = _stamp_sources(db, projects, sources, organization, era_start)
    materialized = _accrue(db, projects, now)
    moved = _move_ledger(allocations, reservations, charges, organization, now)
    before_org = user.organization_id
    user.organization_id = organization.id
    db.add(
        QuotaAudit(
            actor_id=actor.id,
            scope="user",
            scope_id=user.id,
            action=ACTION,
            before={
                "organization_id": before_org,
                "project_ids": ids,
                "source_count": len(sources),
            },
            after={
                "organization_id": organization.id,
                "reason": reason,
                "accounting_started_at": era_start.isoformat() if era_start else None,
                "split_source_count": split,
            },
            effective_at=now,
        )
    )
    db.flush()
    db.commit()
    return _result(
        "apply",
        user,
        organization,
        inventory,
        stamped,
        split,
        moved,
        materialized,
        True,
    )
