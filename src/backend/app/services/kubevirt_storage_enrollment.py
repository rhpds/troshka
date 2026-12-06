"""Privileged operator-attested bootstrap, independent of report parsing.

Callers own transactions. Holders of import DB credentials are trusted operators;
these manifests are not a signed multi-tenant ingestion protocol.
"""

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from app.models.host import Host
from app.models.kubevirt_storage import (
    NativeCollectionDomain,
    NativeEnrollment,
    NativeEnrollmentRequest,
    NativePoolClaim,
    NativeProjectRoot,
    NativeReportingTarget,
)
from app.models.project import Project
from app.models.provider import Provider
from app.models.user import User
from app.schemas.kubevirt_storage_enrollment import (
    DatabaseProjectIdentity,
    EnrollmentRequest,
    VerificationPins,
    VerifiedEnrollment,
)
from app.services.quota_locks import lock_rows


def digest(value):
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def canonicalize_json_numbers(value):
    """Coerce whole-number floats to int for CR-spec and admission stability.

    Canvas/JSON often emits ``300.0`` / ``32.0`` while the Kubernetes API
    readback returns ints. ``digest()`` is type-sensitive via ``json.dumps``,
    so leave it unchanged for enrollment/storage payloads. Use this (via
    ``digest_cr_spec`` / ``k8s_admission``) for TroshkaProject digests and
    support admission equality. Non-integer floats (e.g. ``28.5``) are preserved.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: canonicalize_json_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [canonicalize_json_numbers(v) for v in value]
    return value


def digest_cr_spec(value):
    """Digest a TroshkaProject CR ``spec`` with JSON number canonicalization."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return digest(canonicalize_json_numbers(value))


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def root_identity(root):
    return root.model_dump(mode="json", exclude={"deployment_generation"})


def root_key(root):
    return digest(
        {
            "cluster_key": root.cluster_key,
            "namespace_uid": root.namespace_uid,
            "project_cr_uid": root.project_cr_uid,
        }
    )


def identity_if_live(db, project_id):
    """Database identity, or ``None`` when the project row no longer exists.

    Enrollment pins retain a root for every enrolled project, and a project that
    is deleted later leaves its root behind. That root can never be re-verified
    against a live row, so callers must be able to tell "retired" apart from
    "identity changed" instead of failing the whole verification.
    """
    try:
        return _database_identity(db, project_id)
    except ValueError as error:
        if str(error).startswith("project has no assigned native provider"):
            return None
        raise


def _database_identity(db, project_id):
    row = (
        db.query(
            Project.id,
            Project.host_id,
            Host.provider_id,
            Project.provider_id.label("project_provider_id"),
            Project.owner_id,
            User.organization_id,
            Project.updated_at,
            Provider.type,
        )
        .join(User, User.id == Project.owner_id)
        .join(Host, Host.id == Project.host_id)
        .join(Provider, Provider.id == Host.provider_id)
        .filter(Project.id == str(project_id))
        .one_or_none()
    )
    if row is None or row.type != "kubevirt":
        raise ValueError("project has no assigned native provider")
    if row.project_provider_id and row.project_provider_id != row.provider_id:
        raise ValueError("conflicting project provider")
    return DatabaseProjectIdentity(
        project_id=row.id,
        host_id=row.host_id,
        provider_id=row.provider_id,
        project_provider_id=row.project_provider_id,
        owner_id=row.owner_id,
        organization_id=row.organization_id,
        updated_at=utc(row.updated_at),
    )


def prepare_native_enrollment(db, project_ids, *, empty_domain_pins=None):
    target = db.get(NativeReportingTarget, 1)
    if target is None:
        raise ValueError("explicit reporting target UUID must be configured first")
    identities = [
        _database_identity(db, identity) for identity in sorted(set(project_ids))
    ]
    request = EnrollmentRequest(
        target_id=target.target_id,
        request_id=uuid4(),
        projects=identities,
        empty_domain_bootstrap=(
            empty_domain_pins.empty_domain_bootstrap if empty_domain_pins else None
        ),
    )
    if empty_domain_pins is not None:
        _validate_bootstrap(request, empty_domain_pins)
        _bootstrap_provider(db, request)
    db.add(
        NativeEnrollmentRequest(
            id=str(request.request_id),
            digest=digest(request),
            payload=request.model_dump(mode="json"),
        )
    )
    db.flush()
    return request


def authorize_empty_domain(payload):
    """Build the explicit admin-only pins envelope; never infer from inventory."""
    profile = payload.get("initialization_evidence")
    if not profile or payload.get("empty_domain_bootstrap") is not None:
        raise ValueError(
            "fresh empty pins and explicit initialization profile required"
        )
    authorization = {
        "version": "native-empty-domain-bootstrap-v1",
        "domain_id": payload["domain_id"],
        "provider_id": profile["target"]["provider_id"],
        "profile_digest": digest(profile),
        "pins_digest": "0" * 64,
    }
    pins = VerificationPins.model_validate(
        {**payload, "empty_domain_bootstrap": authorization}
    )
    authorization["profile_digest"] = digest(pins.initialization_evidence)
    authorization["pins_digest"] = digest(
        pins.model_dump(mode="json", exclude={"empty_domain_bootstrap"})
    )
    return VerificationPins.model_validate(
        {**payload, "empty_domain_bootstrap": authorization}
    )


def _bootstrap_provider(db, request):
    bootstrap = request.empty_domain_bootstrap
    if bootstrap is None:
        return
    provider = db.get(Provider, str(bootstrap.provider_id))
    if provider is None or provider.type != "kubevirt":
        raise ValueError("empty bootstrap requires an existing native provider")


def _validate_bootstrap(request, pins):
    bootstrap = request.empty_domain_bootstrap
    if bootstrap != pins.empty_domain_bootstrap:
        raise ValueError("prepared empty bootstrap authorization mismatch")
    if bootstrap is None:
        return
    from app.services.native_initialization import implementation

    if bootstrap.pins_digest != digest(
        pins.model_dump(mode="json", exclude={"empty_domain_bootstrap"})
    ) or bootstrap.profile_digest != digest(pins.initialization_evidence):
        raise ValueError("prepared empty bootstrap pins/profile mismatch")
    implementation(pins.initialization_evidence)


def requested_providers(request):
    if request.empty_domain_bootstrap is not None:
        return {str(request.empty_domain_bootstrap.provider_id)}
    return {str(p.provider_id) for p in request.projects}


def _verify_roots(request, pins, readers, *, scope_project_id=None):
    _validate_bootstrap(request, pins)
    projects = {str(p.project_id): p for p in request.projects}
    if {str(r.project_id) for r in pins.project_roots} != set(projects):
        raise ValueError("verification roots must exactly cover requested projects")
    aliases = {str(p.provider_id): p.cluster_key for p in pins.provider_clusters}
    if len(aliases) != len(pins.provider_clusters):
        raise ValueError("duplicate provider alias")
    if set(aliases) != requested_providers(request):
        raise ValueError("provider aliases must exactly cover requested dependencies")
    for provider_id, cluster in aliases.items():
        if readers[provider_id].cluster_identity() != cluster:
            raise ValueError("cluster identity mismatch")
    roots = pins.project_roots
    if scope_project_id is not None:
        roots = [r for r in roots if str(r.project_id) == str(scope_project_id)]
        if len(roots) != 1:
            raise ValueError("scoped project root is not uniquely enrolled")
    for root in roots:
        provider_id = str(projects[str(root.project_id)].provider_id)
        kube = readers[provider_id]
        if aliases[provider_id] != root.cluster_key:
            raise ValueError("cluster identity mismatch")
        _verify_project(kube, root)
    _verify_cache_roots(pins, readers, aliases)


def _verify_cache_roots(pins, readers, aliases):
    for cache in pins.cache_roots:
        providers = [
            p for p, cluster in aliases.items() if cluster == cache.cluster_key
        ]
        if not providers:
            raise ValueError("cache cluster is not enrolled")
        for provider_id in providers:
            if (
                readers[provider_id]
                .namespace(cache.namespace)
                .get("metadata", {})
                .get("uid")
                != cache.namespace_uid
            ):
                raise ValueError("cache namespace identity mismatch")


def _project_in_teardown(project_id):
    """Whether this project is mid-teardown (or already released)."""
    from app.core.database import SessionLocal
    from app.models.project import Project

    try:
        with SessionLocal() as db:
            row = db.get(Project, str(project_id))
            return row is None or row.state in {"cleanup_pending", "deleting"}
    except Exception:  # noqa: BLE001 - unknown state must not widen the guard
        return False


def _verify_project(kube, root):
    if (
        kube.namespace(root.namespace).get("metadata", {}).get("uid")
        != root.namespace_uid
    ):
        raise ValueError("namespace identity mismatch")
    projects = kube.projects(root.namespace)
    if not projects and _project_in_teardown(root.project_id):
        # This root's own project is being torn down and its CR was deleted as a
        # deliberate step of that teardown. Requiring it to still exist made one
        # finished project break verification for every other project on the
        # cluster, so the fleet could never converge.
        return
    if len(projects) != 1:
        # Distinguish "absent" from "duplicated". The old single message sent
        # investigations looking for duplicate CRs when the list was empty.
        shown = (
            ", ".join(
                f"{p.get('metadata', {}).get('name')}"
                f"@{str(p.get('metadata', {}).get('uid'))[:8]}"
                for p in projects[:3]
            )
            or "none"
        )
        raise ValueError(
            f"TroshkaProject identity is not unique in {root.namespace}: "
            f"count={len(projects)} [{shown}]"
        )
    project = projects[0]
    generation = project.get("metadata", {}).get("generation")
    if root.deployment_generation is not None and (
        type(generation) is not int or generation != root.deployment_generation
    ):
        raise ValueError("TroshkaProject generation mismatch")
    if project.get("metadata", {}).get("uid") != root.project_cr_uid or project.get(
        "spec", {}
    ).get("projectId") != str(root.project_id):
        raise ValueError("full TroshkaProject identity mismatch")


def _verify_pools(pins, backend):
    for pool in set(pins.pool_keys):
        reader = backend[pool.ceph_fsid] if isinstance(backend, dict) else backend
        fsid, pools = reader.cluster_identity(), reader.pool_identity()
        if fsid.status != "complete" or str(fsid.value).strip() != pool.ceph_fsid:
            raise ValueError("Ceph identity mismatch")
        if pools.status != "complete" or not any(
            p.get("poolnum") == pool.pool_id for p in pools.value
        ):
            raise ValueError("pool identity mismatch")


def verify_native_enrollment(
    request,
    kube_readers,
    backend_identity_reader,
    *,
    pins,
    scope_project_id=None,
):
    """Read only independently selected API identities; never consume a report.

    ``scope_project_id`` limits root verification to one enrolled project. A
    per-project cleanup must not re-verify every sibling root: a sibling in
    teardown would otherwise block this project, and one tick would pay for the
    whole domain.
    """
    _verify_roots(request, pins, kube_readers, scope_project_id=scope_project_id)
    _verify_pools(pins, backend_identity_reader)
    if request.empty_domain_bootstrap is not None:
        from app.services.native_initialization import observe

        profile = pins.initialization_evidence
        backend = (
            backend_identity_reader[profile.target.ceph_fsid]
            if isinstance(backend_identity_reader, dict)
            else backend_identity_reader
        )
        observe(profile, kube_readers[str(profile.target.provider_id)], backend)
    manifest = VerifiedEnrollment(
        request=request, pins=pins, verified_at=datetime.now(UTC), digest="0" * 64
    )
    return manifest.model_copy(
        update={"digest": digest(manifest.model_dump(mode="json", exclude={"digest"}))}
    )


def _validate_manifest(db, manifest, expected_target_id):
    if manifest.version != "native-enrollment-v1" or manifest.digest != digest(
        manifest.model_dump(mode="json", exclude={"digest"})
    ):
        raise ValueError("enrollment digest mismatch")
    # Serialize rare bootstrap/enrollment writes before the shared identity tiers.
    target = (
        db.query(NativeReportingTarget).filter_by(id=1).with_for_update().one_or_none()
    )
    if (
        target is None
        or target.target_id != expected_target_id
        or str(manifest.request.target_id) != expected_target_id
    ):
        raise ValueError("reporting target identity mismatch")
    prepared = db.get(NativeEnrollmentRequest, str(manifest.request.request_id))
    if prepared is None or prepared.digest != digest(manifest.request):
        raise ValueError("enrollment was not independently prepared for this database")
    _validate_bootstrap(manifest.request, manifest.pins)
    _bootstrap_provider(db, manifest.request)
    identities = manifest.request.projects
    lock_rows(
        db,
        user_ids=[str(p.owner_id) for p in identities],
        organization_ids=[
            str(p.organization_id) for p in identities if p.organization_id
        ],
        project_ids=[str(p.project_id) for p in identities],
    )
    if any(_database_identity(db, p.project_id) != p for p in identities):
        raise ValueError("prepared project identity changed; prepare and verify again")


def _enroll_pool_claims(db, manifest):
    domain_id = str(manifest.pins.domain_id)
    for pool in set(manifest.pins.pool_keys):
        key = digest(pool)
        claim = db.get(NativePoolClaim, key)
        if claim is not None and claim.domain_id != domain_id:
            raise ValueError(
                "physical pool already belongs to another collection domain"
            )
        if claim is None:
            db.add(
                NativePoolClaim(
                    key=key, domain_id=domain_id, payload=pool.model_dump(mode="json")
                )
            )


def _enroll_roots(db, manifest, enrollment_id):
    projects = {str(p.project_id): p for p in manifest.request.projects}
    domain_id = str(manifest.pins.domain_id)
    claims = {
        (r.payload["cluster_key"], r.payload["namespace_uid"]): (
            r.project_id,
            r.domain_id,
        )
        for r in db.query(NativeProjectRoot)
    }
    for root in manifest.pins.project_roots:
        claim = claims.get((root.cluster_key, root.namespace_uid))
        if claim is not None and claim != (str(root.project_id), domain_id):
            raise ValueError("namespace already belongs to another project or domain")
        key = root_key(root)
        existing = db.get(NativeProjectRoot, key)
        if existing is not None:
            if (
                existing.payload != root_identity(root)
                or existing.domain_id != domain_id
            ):
                raise ValueError("namespace root already bound to another identity")
            continue
        db.add(
            NativeProjectRoot(
                key=key,
                domain_id=domain_id,
                project_id=str(root.project_id),
                provider_id=str(projects[str(root.project_id)].provider_id),
                enrollment_id=enrollment_id,
                payload=root_identity(root),
            )
        )


def validated_enrollment(row):
    manifest = VerifiedEnrollment.model_validate(row.payload)
    if (
        manifest.version != "native-enrollment-v1"
        or str(manifest.pins.domain_id) != row.domain_id
        or manifest.digest != row.digest
        or manifest.digest
        != digest(manifest.model_dump(mode="json", exclude={"digest"}))
    ):
        raise ValueError("enrollment content identity mismatch")
    return manifest


def root_transitions(old, new):
    """Exact changed roots, in deterministic project order; never drops or adoption."""
    before = {str(r.project_id): r for r in old.project_roots}
    after = {str(r.project_id): r for r in new.project_roots}
    if (
        len(before) != len(old.project_roots)
        or len(after) != len(new.project_roots)
        or not before.keys() <= after.keys()
    ):
        raise ValueError("root transition cannot drop or duplicate roots")
    changes = []
    for project_id in sorted(before):
        first, last = before[project_id], after[project_id]
        if first == last:
            continue
        if (
            root_identity(first) != root_identity(last)
            or first.deployment_generation is None
            or last.deployment_generation is None
            or last.deployment_generation <= first.deployment_generation
        ):
            raise ValueError(
                "root transition requires the same identity and increasing generation"
            )
        changes.append(
            {
                "before": first.model_dump(mode="json"),
                "after": last.model_dump(mode="json"),
            }
        )
    return changes


def root_transition_digest(old, new):
    """Review token for exact before/after roots, not permission to change identity."""
    changes = root_transitions(old, new)
    if not changes:
        raise ValueError("root transition requires changed generations")
    return digest(changes)


def _validate_root_transition(old, new):
    authorization = (
        new.domain_extension.root_transition_digest if new.domain_extension else None
    )
    if authorization is None:
        return set()
    if authorization != root_transition_digest(old, new):
        raise ValueError("explicit reviewed root transition digest mismatch")
    return {c["before"]["project_id"] for c in root_transitions(old, new)}


def validate_domain_extension(previous, current, *, retired=()):
    """Preserve measurement identity; initialization authority is separately explicit."""
    old, new = previous.pins, current.pins
    transitioned = _validate_root_transition(old, new)
    old_roots = {
        str(r.project_id): r for r in old.project_roots if root_key(r) not in retired
    }
    new_roots = {str(r.project_id): r for r in new.project_roots}
    if (
        old.domain_id != new.domain_id
        or previous.request.target_id != current.request.target_id
        or len({str(r.project_id) for r in old.project_roots}) != len(old.project_roots)
        or len(new_roots) != len(new.project_roots)
        or not set(old_roots) <= set(new_roots)
        or any(
            new_roots.get(key) != value
            for key, value in old_roots.items()
            if key not in transitioned
        )
        or {str(p.project_id) for p in current.request.projects} != set(new_roots)
    ):
        raise ValueError("domain extension must retain every exact old root")
    for field in ("collector_ids", "provider_clusters", "pool_keys"):
        before, after = getattr(old, field), getattr(new, field)
        if sorted(map(digest, before)) != sorted(map(digest, after)):
            raise ValueError("domain extension cannot change collection identities")
    _validate_cache_authorization(old, new)
    _validate_initialization_authorization(old, new)
    before = {
        str(p.project_id): p
        for p in previous.request.projects
        if str(p.project_id) in old_roots
    }
    after = {str(p.project_id): p for p in current.request.projects}
    for project_id, identity in before.items():
        # Authorized owner/org transfers remain governed by live operation checks.
        fields = ("host_id", "provider_id", "project_provider_id")
        if project_id not in after or any(
            getattr(identity, key) != getattr(after[project_id], key) for key in fields
        ):
            raise ValueError("domain extension changed retained provider placement")


def _validate_initialization_authorization(old, new):
    extension = new.domain_extension
    authorization = extension.initialization_authorization_digest if extension else None
    changed = old.initialization_evidence != new.initialization_evidence
    if authorization is None:
        if changed:
            raise ValueError(
                "root extension cannot change initialization authorization"
            )
        if set(old.project_roots) == set(new.project_roots) and not (
            extension and extension.cache_authorization_digest
        ):
            raise ValueError("root extension must add a new project root")
        return
    if (
        not changed
        or new.initialization_evidence is None
        or digest(new.initialization_evidence) != authorization
    ):
        raise ValueError("explicit reviewed initialization authorization mismatch")


def cache_authorization_digest(pins):
    return digest(
        {
            "cache_roots": [c.model_dump(mode="json") for c in pins.cache_roots],
            "cache_birth_receipts": [
                r.model_dump(mode="json") for r in pins.cache_birth_receipts
            ],
        }
    )


def _validate_cache_authorization(old, new):
    extension = new.domain_extension
    authorization = extension.cache_authorization_digest if extension else None
    fields = ("cache_roots", "cache_birth_receipts")
    before = {f: set(map(digest, getattr(old, f))) for f in fields}
    after = {f: set(map(digest, getattr(new, f))) for f in fields}
    if authorization is None:
        if before != after:
            raise ValueError("ordinary extension cannot change cache authority")
        return
    if (
        authorization != cache_authorization_digest(new)
        or before == after
        or any(not before[f] <= after[f] for f in fields)
    ):
        raise ValueError("explicit additive cache authorization mismatch")


def _validate_cache_receipts(db, manifest):
    from app.services.native_cache_birth import validated_receipt

    pins = manifest.pins
    seen = set()
    for ref in pins.cache_birth_receipts:
        intent, receipt = validated_receipt(db, ref.operation_id, ref.digest)
        cache = {
            "cluster_key": intent.target.cluster_key,
            "namespace": intent.namespace,
            "namespace_uid": intent.namespace_uid,
        }
        if (
            ref.operation_id in seen
            or intent.domain_id != pins.domain_id
            or intent.target_id != manifest.request.target_id
            or cache not in [c.model_dump(mode="json") for c in pins.cache_roots]
            or not any(
                p.provider_id == intent.target.provider_id
                and p.cluster_key == intent.target.cluster_key
                for p in pins.provider_clusters
            )
            or not any(
                p.ceph_fsid == receipt.image_key.ceph_fsid
                and p.pool_id == receipt.image_key.pool_id
                for p in pins.pool_keys
            )
        ):
            raise ValueError("cache receipt outside protected enrollment scope")
        seen.add(ref.operation_id)


def _extension_predecessor(db, manifest, domain):
    extension = manifest.pins.domain_extension
    if extension is None:
        if domain is not None:
            raise ValueError(
                "existing domain advancement requires an explicit domain extension"
            )
        return
    if domain is None or domain.enrollment_id != str(extension.previous_enrollment_id):
        raise ValueError("domain extension predecessor is no longer current")
    previous = db.get(NativeEnrollment, domain.enrollment_id)
    if previous is None or previous.digest != extension.previous_enrollment_digest:
        raise ValueError("domain extension predecessor digest mismatch")
    original = validated_enrollment(previous)
    if extension.root_transition_digest is not None:
        _guard_root_transitions(db, root_transitions(original.pins, manifest.pins))
    from app.services.quota_cleanup import settled_root_keys

    retired = settled_root_keys(db)
    validate_domain_extension(original, manifest, retired=retired)
    # Reject before advancing a version that would orphan an oldest operation.
    list(_enrollment_chain(db, domain, previous.id, maximum=63))
    stored = db.query(NativeProjectRoot).filter_by(domain_id=domain.id).all()
    if {r.key for r in stored if r.key not in retired} != {
        root_key(r) for r in original.pins.project_roots if root_key(r) not in retired
    }:
        raise ValueError("domain extension does not cover retained domain roots")


def _guard_root_transitions(db, changes):
    """Current-work fence applies only to enrollment, never historical validation."""
    from app.models.quota import QuotaAction, QuotaAllocation, QuotaReservation
    from app.models.workload_run import WorkloadRun

    for change in changes:
        project_id = change["before"]["project_id"]
        project = db.get(Project, project_id)
        if project is None or project.state not in {"active", "stopped", "error"}:
            raise ValueError("root transition requires a settled project")
        # Cleanup intents are stored on reservations; even released history must
        # remain on its original enrollment, rather than migrate to a new root.
        if any(
            db.query(model).filter_by(project_id=project_id).first()
            for model in (QuotaReservation, QuotaAllocation)
        ):
            raise ValueError(
                "root transition requires no reservations, allocations or cleanup intents"
            )
        if (
            db.query(QuotaAction)
            .filter(
                QuotaAction.project_id == project_id,
                QuotaAction.state.in_(["pending", "issued"]),
            )
            .first()
        ):
            raise ValueError("root transition has an in-flight action")
        if (
            db.query(WorkloadRun)
            .filter(
                WorkloadRun.project_id == project_id,
                WorkloadRun.status.in_(["pending", "running"]),
            )
            .first()
        ):
            raise ValueError("root transition has an in-flight workload")
        _root_transition_queue_idle(project_id)


def _root_transition_queue_idle(project_id):
    """Read tracking without get_job_info's mutating zombie recovery."""
    from app.core import redis

    try:
        if not redis.is_redis_available():
            raise ValueError("root transition job tracking unavailable")
        reference = redis.get_redis().get(f"job:project:{project_id}")
    except Exception as exc:
        raise ValueError("root transition job tracking unavailable") from exc
    if reference:
        raise ValueError("root transition has an in-flight job reference")


def _enrollment_chain(db, domain, enrollment_id, *, maximum=64):
    current = db.get(NativeEnrollment, enrollment_id)
    seen = set()
    for _ in range(maximum):
        if current is None or current.id in seen or current.domain_id != domain.id:
            raise ValueError("invalid domain extension ancestry")
        seen.add(current.id)
        manifest = validated_enrollment(current)
        yield current, manifest
        extension = manifest.pins.domain_extension
        if extension is None:
            return
        previous = db.get(NativeEnrollment, str(extension.previous_enrollment_id))
        if previous is None or previous.digest != extension.previous_enrollment_digest:
            raise ValueError("domain extension predecessor unavailable")
        original = validated_enrollment(previous)
        from app.services.quota_cleanup import settled_root_keys

        validate_domain_extension(original, manifest, retired=settled_root_keys(db))
        current = previous
    raise ValueError("domain extension depth limit exceeded")


def retained_enrollment(db, domain, identity):
    """Resolve only an explicit bounded chain; never equate unrelated enrollments."""
    for current, manifest in _enrollment_chain(db, domain, domain.enrollment_id):
        if current.id == identity.get("enrollment_id"):
            pinned = [r.model_dump(mode="json") for r in manifest.pins.project_roots]
            if identity.get("root") not in pinned:
                raise ValueError("original retained root identity changed")
            return
    raise ValueError("native enrollment changed without a supported domain extension")


def enroll_native_roots(db, manifest, *, expected_target_id):
    """Recheck prepared DB identities under canonical user -> org -> project locks."""
    # model_copy is not validation. Preserve strict bool/int distinctions while
    # rechecking the entire trusted document before any enrollment write.
    manifest = VerifiedEnrollment.model_validate(
        manifest.model_dump(mode="python", warnings=False)
    )
    _validate_manifest(db, manifest, expected_target_id)
    _validate_cache_receipts(db, manifest)
    previous = (
        db.query(NativeEnrollment).filter_by(digest=manifest.digest).one_or_none()
    )
    if previous:
        return previous.id
    if manifest.request.empty_domain_bootstrap is not None and not (
        0 <= (datetime.now(UTC) - utc(manifest.verified_at)).total_seconds() <= 60
    ):
        raise ValueError("empty bootstrap verification must be fresh")
    enrollment_id, domain_id = str(uuid4()), str(manifest.pins.domain_id)
    domain = (
        db.query(NativeCollectionDomain)
        .filter_by(id=domain_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    _fresh_bootstrap_domain(db, manifest, domain)
    _extension_predecessor(db, manifest, domain)
    _reset_transition_cursors(db, manifest, enrollment_id)
    _enroll_pool_claims(db, manifest)
    _enroll_roots(db, manifest, enrollment_id)
    db.add(
        NativeEnrollment(
            id=enrollment_id,
            domain_id=domain_id,
            digest=manifest.digest,
            payload=manifest.model_dump(mode="json"),
        )
    )
    if domain is None:
        db.add(NativeCollectionDomain(id=domain_id, enrollment_id=enrollment_id))
    else:
        # Prior observations survive but cannot certify a changed domain version.
        domain.enrollment_id = enrollment_id
        domain.latest_report_id = None
        domain.latest_started_at = None
        domain.conflicted = False
    db.flush()
    return enrollment_id


def _reset_transition_cursors(db, manifest, enrollment_id):
    """Only an authorized generation change invalidates its scoped cursor."""
    from app.models.kubevirt_storage import NativeProjectAttempt

    extension = manifest.pins.domain_extension
    if extension is None or extension.root_transition_digest is None:
        return
    previous = validated_enrollment(
        db.get(NativeEnrollment, str(extension.previous_enrollment_id))
    )
    for change in root_transitions(previous.pins, manifest.pins):
        attempt = db.get(
            NativeProjectAttempt,
            (str(manifest.pins.domain_id), change["before"]["project_id"]),
        )
        if attempt is not None:
            attempt.enrollment_id = enrollment_id
            attempt.latest_report_id = None
            attempt.latest_started_at = None
            attempt.conflicted = False


def _fresh_bootstrap_domain(db, manifest, domain):
    if manifest.request.empty_domain_bootstrap is None or domain is not None:
        return
    from app.models.kubevirt_cache_birth import NativeCacheBirth
    from app.models.kubevirt_storage import NativeRetainedBinding, NativeStorageSnapshot
    from app.models.native_clone_lineage import NativeCloneLineage

    domain_id = str(manifest.pins.domain_id)
    for model in (
        NativeEnrollment,
        NativeProjectRoot,
        NativeRetainedBinding,
        NativePoolClaim,
        NativeStorageSnapshot,
        NativeCacheBirth,
        NativeCloneLineage,
    ):
        if db.query(model).filter_by(domain_id=domain_id).first() is not None:
            raise ValueError("empty bootstrap cannot adopt existing domain accounting")
