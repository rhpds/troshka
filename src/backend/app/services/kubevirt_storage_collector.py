"""Bounded native observations; failure is nullable evidence, never zero."""

import time
from uuid import uuid4

from app.schemas.kubevirt_storage import (
    Blocker,
    ImageKey,
    ImageObservation,
    NativeStorageReport,
    PoolKey,
    ReadResult,
    SnapshotKey,
    SourceSnapshotChildren,
)
from app.services.kubevirt_storage_graph import attribute_graph
from app.services.kubevirt_storage_inventory import inventory_digest
from app.services.kubevirt_storage_transport import parse_usage


class _ReadFailure(Exception):  # noqa: N818 -- private typed read failure
    def __init__(self, status):
        self.status = status


def _call(method, *args):
    try:
        result = method(*args)
    except Exception:
        raise _ReadFailure("unavailable") from None
    if not isinstance(result, ReadResult) or result.status != "complete":
        raise _ReadFailure(
            result.status if isinstance(result, ReadResult) else "invalid_output"
        )
    return result


def _image_key(raw, source, pools):
    pool = raw.get("pool")
    matches = [p for p in pools if p["poolname"] == pool]
    if len(matches) != 1 or not isinstance(raw.get("id"), str) or not raw["id"]:
        raise ValueError("unresolved backend identity")
    return ImageKey(
        ceph_fsid=source.ceph_fsid,
        pool_id=matches[0]["poolnum"],
        rbd_namespace=raw.get("pool_namespace", ""),
        image_id=raw["id"],
    )


def _parent(info, source, pools, reader):
    raw = info.get("parent")
    if not raw:
        return None
    parent_key = _image_key(raw, source, pools)
    if "snap_id" in raw:
        return SnapshotKey(image_key=parent_key, snapshot_id=str(raw["snap_id"]))
    result = _call(reader.image_snapshots, parent_key)
    snapshots, names = _snapshot_rows(result.value, parent_key)
    matches = [s for s, name in zip(snapshots, names) if name == raw.get("snapshot")]
    if len(matches) != 1:
        raise _ReadFailure("unsupported")
    return matches[0]


def _snapshot_rows(raw, key):
    if not isinstance(raw, list):
        raise ValueError("invalid snapshot inventory")
    snapshots, names = [], []
    for row in raw:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), int)
            or isinstance(row["id"], bool)
            or row["id"] < 0
            or not isinstance(row.get("name"), str)
        ):
            raise ValueError("invalid snapshot identity")
        namespace = row.get("namespace")
        if not _supported_snapshot_namespace(namespace):
            raise _ReadFailure("unsupported")
        snapshots.append(SnapshotKey(image_key=key, snapshot_id=str(row["id"])))
        names.append(row["name"])
    if len(set(snapshots)) != len(snapshots):
        raise ValueError("duplicate snapshot identity")
    return snapshots, names


def _supported_snapshot_namespace(namespace):
    if not isinstance(namespace, dict):
        return False
    if namespace.get("type") == "user":
        return True
    # CSI can retire a snapshot while live clones still depend on its blocks.
    return (
        namespace.get("type") == "trash"
        and namespace.get("original_namespace_type") == "user"
        and isinstance(namespace.get("original_name"), str)
        and bool(namespace["original_name"])
    )


def _children(reader, key, snapshots, pools, timestamps, object_limit):
    children = []
    for snapshot in snapshots:
        result = _call(reader.image_children, key, snapshot.snapshot_id)
        if not isinstance(result.value, list):
            raise ValueError("invalid child inventory")
        children.extend(_image_key(v, key, pools) for v in result.value)
        if len(children) > object_limit:
            raise _ReadFailure("scan_limit")
        timestamps.append(result.collected_at)
    return children


def _source_metadata(reader, key, selected, pools, limits, timestamps=None):
    """Read complete child sets only for the immutable selected source snapshots."""
    timestamps = [] if timestamps is None else timestamps
    info = _call(reader.image_info, key)
    if not isinstance(info.value, dict) or info.value.get("id") != key.image_id:
        raise _ReadFailure("identity_changed")
    parent = _parent(info.value, key, pools, reader)
    result = _call(reader.image_snapshots, key)
    snapshots, _ = _snapshot_rows(result.value, key)
    if len(snapshots) > limits.max_objects:
        raise _ReadFailure("scan_limit")
    timestamps.extend([info.collected_at, result.collected_at])
    edges, child_count = [], 0
    for snapshot in sorted(selected, key=lambda s: s.snapshot_id):
        children = (
            _children(reader, key, [snapshot], pools, timestamps, limits.max_objects)
            if snapshot in snapshots
            else []
        )
        if len(children) != len(set(children)):
            raise ValueError("duplicate source snapshot child")
        child_count += len(children)
        if len(snapshots) + child_count > limits.max_objects:
            raise _ReadFailure("scan_limit")
        edges.append(
            SourceSnapshotChildren(
                snapshot=snapshot,
                present=snapshot in snapshots,
                children=sorted(children, key=lambda c: c.model_dump_json()),
            )
        )
    return info.value["id"], parent, edges


def _observe_source(
    reader, key, selected, pools, capability_ok, version, clock, limits
):
    timestamps = []
    try:
        before = _source_metadata(reader, key, selected, pools, limits, timestamps)
        if not capability_ok:
            raise _ReadFailure("unsupported")
        usage = _call(reader.image_usage, key)
        timestamps.append(usage.collected_at)
        allocated, provisioned = parse_usage(usage.value, key.image_id)
        after = _source_metadata(reader, key, selected, pools, limits, timestamps)
        if before != after:
            raise _ReadFailure("identity_changed")
        _, parent, edges = before
        return ImageObservation(
            key=key,
            parent=parent,
            source_snapshot_children=edges,
            snapshots=[e.snapshot for e in edges if e.present],
            children=list(dict.fromkeys(c for e in edges for c in e.children)),
            collected_at=min(timestamps),
            allocated_bytes=allocated,
            provisioned_bytes=provisioned,
            measurement_status="complete",
            command_version=version,
            measurement_semantics_version="kubevirt-rbd-allocated-v1",
        )
    except (_ReadFailure, ValueError, KeyError, TypeError, AttributeError) as error:
        return ImageObservation(
            key=key,
            collected_at=min(timestamps, default=clock()),
            allocated_bytes=None,
            provisioned_bytes=None,
            measurement_status=error.status
            if isinstance(error, _ReadFailure)
            else "invalid_output",
            command_version=version,
            measurement_semantics_version=None,
        )


def _observe(reader, key, pools, capability_ok, version, clock, limits):
    parent, snapshots, children, timestamps = None, [], [], []
    try:
        before = _call(reader.image_info, key)
        timestamps.append(before.collected_at)
        if not isinstance(before.value, dict):
            raise ValueError("invalid image metadata")
        if before.value.get("id") != key.image_id:
            raise _ReadFailure("identity_changed")
        parent = _parent(before.value, key, pools, reader)
        snap_before = _call(reader.image_snapshots, key)
        snapshots, _ = _snapshot_rows(snap_before.value, key)
        if len(snapshots) > limits.max_objects:
            raise _ReadFailure("scan_limit")
        timestamps.append(snap_before.collected_at)
        children = _children(
            reader,
            key,
            snapshots,
            pools,
            timestamps,
            limits.max_objects - len(snapshots),
        )
        if not capability_ok:
            raise _ReadFailure("unsupported")
        usage = _call(reader.image_usage, key)
        timestamps.append(usage.collected_at)
        allocated, provisioned = parse_usage(usage.value, key.image_id)
        after = _call(reader.image_info, key)
        snap_after = _call(reader.image_snapshots, key)
        timestamps.extend([after.collected_at, snap_after.collected_at])
        if (
            not isinstance(after.value, dict)
            or after.value.get("id") != key.image_id
            or _parent(after.value, key, pools, reader) != parent
            or snap_after.value != snap_before.value
        ):
            raise _ReadFailure("identity_changed")
        # Recheck children to invalidate consumers added during du.
        final_children = _children(
            reader,
            key,
            snapshots,
            pools,
            timestamps,
            limits.max_objects - len(snapshots),
        )
        if set(final_children) != set(children):
            raise _ReadFailure("identity_changed")
        status = "complete"
    except _ReadFailure as error:
        status, allocated, provisioned = error.status, None, None
    except (ValueError, KeyError, TypeError, AttributeError):
        status, allocated, provisioned = "invalid_output", None, None
    # Original source age survives graph traversal and report serialization.
    observed = min(timestamps, default=clock())
    try:
        return ImageObservation(
            key=key,
            parent=parent,
            snapshots=snapshots,
            children=list(dict.fromkeys(children)),
            collected_at=observed,
            allocated_bytes=allocated,
            provisioned_bytes=provisioned,
            measurement_status=status,
            command_version=version,
            measurement_semantics_version=(
                "kubevirt-rbd-allocated-v1" if status == "complete" else None
            ),
        )
    except ValueError:
        return ImageObservation(
            key=key,
            collected_at=clock(),
            allocated_bytes=None,
            provisioned_bytes=None,
            measurement_status="invalid_output",
            command_version=version,
            measurement_semantics_version=None,
        )


def _backend_identity(inventory, identity, pools):
    expected = {
        b.image_key.ceph_fsid
        for b in inventory.volume_bindings
        + inventory.retained_bindings
        + inventory.cache_bindings
    }
    scope = inventory.backend_scope
    if scope is not None:
        expected |= {p.ceph_fsid for p in scope.pool_keys}
        actual = {p["poolnum"] for p in pools}
        if any(p.pool_id not in actual for p in scope.pool_keys):
            raise _ReadFailure("identity_changed")
    if expected != {identity}:
        raise _ReadFailure("identity_changed")


def _backend_profile(inventory, rbd_reader, errors):
    pools, version, capability_ok = [], "unavailable", False
    try:
        identity = _call(rbd_reader.cluster_identity)
        pools_result = _call(rbd_reader.pool_identity)
        pools = pools_result.value
        actual_version = _call(rbd_reader.command_version).value
        _backend_identity(inventory, identity.value, pools)
        profile = rbd_reader.capability
        version = (
            actual_version
            if actual_version == profile.command_version
            else "unavailable"
        )
        capability_ok = bool(
            profile.merge_snapshots_validated
            and profile.validation_reference
            and profile.command_version == version
            and profile.semantics_version == "kubevirt-rbd-allocated-v1"
        )
    except (AttributeError, _ReadFailure, ValueError, TypeError, KeyError):
        errors.append(Blocker(code="backend_identity_or_capability_unavailable"))
    return pools, version, capability_ok


def _trash_ids(reader, key, errors):
    try:
        result = _call(reader.trash_inventory, key)
        if not isinstance(result.value, list):
            raise _ReadFailure("invalid_output")
        ids = {row["id"] for row in result.value}
        if any(not isinstance(image_id, str) for image_id in ids):
            raise _ReadFailure("invalid_output")
        return ids
    except (_ReadFailure, ValueError, TypeError, KeyError):
        errors.append(Blocker(code="trash_inventory_unavailable"))
        return set()


def _facts_for_scope(snapshot_facts, project_scope):
    """Retained custody facts describing one project, never the whole domain.

    A per-project collection must not expand sibling projects' retired images
    into its working set: that turns a small teardown into a domain-wide
    catalog. Full-domain scans (``project_scope is None``) still use every fact.
    """
    if project_scope is None:
        return list(snapshot_facts)
    scope = str(project_scope)

    def root_project(value):
        return str(getattr(getattr(value, "root", None), "project_id", ""))

    selected = []
    for facts in snapshot_facts:
        publication = getattr(facts, "publication", None)
        if root_project(publication) == scope:
            selected.append(facts)
            continue
        # A fact may be owned by another root yet reference this project's
        # binding as the source of a resolved snapshot or an unfinished
        # producer; both are required to seal this project's teardown.
        if any(
            root_project(getattr(proof, "source", None)) == scope
            for proof in (getattr(facts, "snapshots", None) or ())
        ) or any(
            root_project(getattr(producer, "source_binding", None)) == scope
            for producer in (getattr(facts, "producers", None) or ())
        ):
            selected.append(facts)
    return selected


def _cleanup_snapshot_sources(snapshot_facts, project_cleanup_scopes):
    from app.services.native_clone_graph import binding_identity
    from app.services.native_snapshot_graph import unresolved_producers

    if not project_cleanup_scopes:
        return []
    # The ordinary bounded parent walker and final metadata recheck apply.
    keys = set()
    for facts, producer in unresolved_producers(snapshot_facts):
        source = producer.source_binding
        if source is None:
            continue
        keys.add(source.image_key)
        for lineage in facts.ancestry:
            if binding_identity(lineage.binding) == binding_identity(source):
                keys.update((lineage.intermediate, lineage.source.image_key))
    return [(key, 0) for key in keys]


def _collect_images(
    inventory,
    rbd_reader,
    pools,
    version,
    capability_ok,
    limits,
    clock,
    errors,
    deadline,
    binding_retirements=(),
    clone_lineages=(),
    snapshot_facts=(),
    project_cleanup_scopes=(),
):
    images, seen, expanded = {}, set(), set()
    scoped_facts = _facts_for_scope(snapshot_facts, inventory.project_scope)
    queue = [
        (b.image_key, 0)
        for b in inventory.volume_bindings
        + inventory.retained_bindings
        + inventory.cache_bindings
    ]
    retiring_keys = {
        key for root in inventory.retiring_roots for key in root.owned_images
    }
    retiring_keys.update(
        key
        for r in binding_retirements
        if inventory.project_scope in (None, r.root.project_id)
        for key in r.private_images
    )
    from app.services.native_snapshot_graph import retired_images

    retiring_keys.update(retired_images(scoped_facts))
    # Project teardown needs physical absence proof. Unrelated platform cache
    # uncertainty stays nullable; measured tenant quotas do not require its retirement.
    queue.extend((key, 0) for key in retiring_keys)
    queue.extend(
        (p.image, 0) for facts in scoped_facts for p in facts.snapshots
    )
    # Terminal accounting needs current ancestry for unresolved source heads.
    cleanup_sources = _cleanup_snapshot_sources(snapshot_facts, project_cleanup_scopes)
    isolating = {key for key, _ in cleanup_sources}
    cache = {b.image_key for b in inventory.cache_bindings}
    queue.extend(cleanup_sources)
    checked_pools = {}
    selected_sources = _selected_cleanup_sources(inventory, clone_lineages)
    for key in cache & isolating:
        selected_sources.setdefault(key, set())
    while queue:
        key, depth = queue.pop(0)
        if key in seen and (key not in isolating or key in expanded):
            continue
        if (
            key not in seen and len(seen) >= limits.max_objects
        ) or time.monotonic() >= deadline:
            errors.append(Blocker(code="scan_limit"))
            break
        seen.add(key)
        if depth > limits.max_parent_depth:
            errors.append(Blocker(code="parent_depth_limit", image_key=key))
            continue
        image = _queued_image(
            rbd_reader,
            key,
            selected_sources,
            isolating - cache,
            retiring_keys,
            checked_pools,
            pools,
            capability_ok,
            version,
            clock,
            limits,
            errors,
        )
        images[key] = image
        _queue_image_edges(
            queue,
            image,
            depth,
            isolating,
            expanded,
            cache,
            inventory.project_scope is None and key not in selected_sources,
        )
    from app.services.native_dependency_collection import cache_boundaries

    cache_boundaries(
        rbd_reader,
        images,
        cache & isolating,
        selected_sources,
        pools,
        capability_ok,
        version,
        clock,
        limits,
    )
    return list(images.values())


def _selected_cleanup_sources(inventory, clone_lineages):
    selected = {}
    for proof in clone_lineages:
        if inventory.project_scope in (None, proof.binding.root.project_id):
            selected.setdefault(proof.source.image_key, set()).add(
                proof.intermediate_parent
            )
    return selected


def _queued_image(
    reader,
    key,
    selected,
    isolating,
    retiring,
    checked_pools,
    pools,
    capability_ok,
    version,
    clock,
    limits,
    errors,
):
    from app.services.native_dependency_collection import enrich

    pool_key = (key.ceph_fsid, key.pool_id, key.rbd_namespace)
    if pool_key not in checked_pools:
        checked_pools[pool_key] = _trash_ids(reader, key, errors)
    if key in selected:
        image = _observe_source(
            reader, key, selected[key], pools, capability_ok, version, clock, limits
        )
    else:
        image = _collect_image(
            reader, key, retiring, pools, capability_ok, version, clock, limits
        )
    if key.image_id in checked_pools[pool_key]:
        return image.model_copy(
            update={
                "measurement_status": "unsupported",
                "allocated_bytes": None,
                "measurement_semantics_version": None,
            }
        )
    return (
        enrich(reader, image, pools, limits)
        if key in isolating and capability_ok
        else image
    )


def _queue_image_edges(queue, image, depth, isolating, expanded, cache, full):
    from app.services.native_dependency_collection import related

    if image.key in isolating:
        expanded.add(image.key)
        edges = related(image) if image.key not in cache else set()
        isolating.update(edges)
        queue.extend((child, depth + 1) for child in edges)
    if image.parent:
        queue.append((image.parent.image_key, depth + 1))
    # Ordinary scoped accounting still never follows descendants. Terminal
    # isolation expands only its explicit component above, stopping at cache.
    if full:
        queue.extend((child, depth + 1) for child in image.children)


def _collect_image(
    reader, key, retiring_keys, pools, capability_ok, version, clock, limits
):
    if key in retiring_keys and capability_ok:
        image = _retiring_image(reader, key, version, limits, clock)
        if image is not None:
            return image
    return _observe(reader, key, pools, capability_ok, version, clock, limits)


def _retiring_image(reader, key, version, limits, clock):
    """Only a successful complete directory/trash proof may represent absence."""
    try:
        result = reader.image_inventory(key, max_objects=limits.max_objects)
        if result.status != "complete":
            raise _ReadFailure(result.status)
        proof = result.value
        if not proof.excludes(key):
            return None
        return ImageObservation(
            key=key,
            collected_at=proof.collected_at,
            allocated_bytes=0,
            provisioned_bytes=0,
            measurement_status="complete",
            command_version=version,
            measurement_semantics_version="kubevirt-rbd-absence-v1",
            absence=proof,
        )
    except Exception:
        return ImageObservation(
            key=key,
            collected_at=clock(),
            allocated_bytes=None,
            provisioned_bytes=None,
            measurement_status="unavailable",
            command_version=version,
            measurement_semantics_version=None,
        )


def _final_checks(inventory, rbd_reader, errors):
    try:
        final_identity = _call(rbd_reader.cluster_identity)
        final_pools = _call(rbd_reader.pool_identity)
        _backend_identity(inventory, final_identity.value, final_pools.value)
    except Exception:
        errors.append(Blocker(code="backend_identity_recheck_unavailable"))
    try:
        rechecked = rbd_reader.recheck_inventory()
        if inventory_digest(rechecked) != inventory_digest(inventory):
            errors.append(Blocker(code="inventory_changed"))
    except Exception:
        errors.append(Blocker(code="inventory_recheck_unavailable"))


def _graph_metadata(reader, image, pools, limits, timestamps=None):
    timestamps = [] if timestamps is None else timestamps
    info = _call(reader.image_info, image.key)
    if not isinstance(info.value, dict):
        raise ValueError("invalid image metadata")
    parent = _parent(info.value, image.key, pools, reader)
    result = _call(reader.image_snapshots, image.key)
    timestamps.extend([info.collected_at, result.collected_at])
    snapshots, _ = _snapshot_rows(result.value, image.key)
    if len(snapshots) > limits.max_objects:
        raise _ReadFailure("scan_limit")
    children = _children(
        reader,
        image.key,
        snapshots,
        pools,
        timestamps,
        limits.max_objects - len(snapshots),
    )
    return info.value.get("id"), parent, set(snapshots), set(children)


def _final_graph_check(reader, images, pools, limits, deadline, errors, clock):
    verified = []
    for image in images:
        if (
            image.measurement_status != "complete"
            and image.current_dependencies is None
        ):
            verified.append(image)
            continue
        try:
            observed = _verify_image_graph(
                reader, image, pools, limits, deadline, clock
            )
            if image.measurement_status == "timeout":
                image = image.model_copy(
                    update={
                        "dependency_graph_verified_at": clock(),
                        "collected_at": min(image.collected_at, observed),
                    }
                )
            verified.append(image)
        except (_ReadFailure, ValueError, KeyError, TypeError, AttributeError) as error:
            status = (
                error.status if isinstance(error, _ReadFailure) else "invalid_output"
            )
            code = (
                "backend_graph_changed"
                if status == "identity_changed"
                else "backend_graph_recheck_unavailable"
            )
            errors.append(Blocker(code=code, image_key=image.key))
            verified.append(
                image.model_copy(
                    update={
                        "measurement_status": status,
                        "allocated_bytes": None,
                        "measurement_semantics_version": None,
                        "absence": None,
                        "current_dependencies": None,
                        "dependency_graph_verified_at": None,
                    }
                )
            )
    return verified


def _verify_image_graph(reader, image, pools, limits, deadline, clock):
    if time.monotonic() >= deadline:
        raise _ReadFailure("scan_limit")
    if image.absence is not None:
        observed = _retiring_image(
            reader, image.key, image.command_version, limits, clock
        )
        if (
            observed is None
            or observed.absence is None
            or observed.absence.model_dump(exclude={"collected_at"})
            != image.absence.model_dump(exclude={"collected_at"})
        ):
            raise _ReadFailure("identity_changed")
        return image.collected_at
    timestamps = [image.collected_at]
    if image.source_snapshot_children is not None:
        observed = _source_metadata(
            reader,
            image.key,
            {e.snapshot for e in image.source_snapshot_children},
            pools,
            limits,
            timestamps,
        )
        if observed != (
            image.key.image_id,
            image.parent,
            image.source_snapshot_children,
        ):
            raise _ReadFailure("identity_changed")
        return min(*timestamps, _verify_dependencies(reader, image, pools, limits))
    observed = _graph_metadata(reader, image, pools, limits, timestamps)
    expected = (
        image.key.image_id,
        image.parent,
        set(image.snapshots),
        set(image.children),
    )
    if observed != expected:
        raise _ReadFailure("identity_changed")
    return min(*timestamps, _verify_dependencies(reader, image, pools, limits))


def _verify_dependencies(reader, image, pools, limits):
    if image.current_dependencies is not None:
        from app.services.native_dependency_collection import metadata

        current, observed = metadata(
            reader, image, pools, limits, image.current_dependencies.cache_boundary
        )
        if current != image.current_dependencies:
            raise _ReadFailure("identity_changed")
        return observed
    return image.collected_at


def collect_report(
    inventory,
    rbd_reader,
    *,
    limits,
    clock,
    clone_lineages=(),
    binding_retirements=(),
    snapshot_facts=(),
    project_cleanup_scopes=(),
):
    started = getattr(rbd_reader, "scan_started_at", clock())
    deadline = time.monotonic() + limits.scan_timeout_seconds
    errors = list(inventory.blockers)
    pools, version, capability_ok = _backend_profile(inventory, rbd_reader, errors)
    images = _collect_images(
        inventory,
        rbd_reader,
        pools,
        version,
        capability_ok,
        limits,
        clock,
        errors,
        deadline,
        binding_retirements,
        clone_lineages,
        snapshot_facts,
        project_cleanup_scopes,
    )
    _final_checks(inventory, rbd_reader, errors)
    images = _final_graph_check(
        rbd_reader, images, pools, limits, deadline, errors, clock
    )
    working = inventory.model_copy(update={"blockers": errors})
    attributed = attribute_graph(
        working,
        images,
        max_parent_depth=limits.max_parent_depth,
        clone_lineages=clone_lineages,
        binding_retirements=binding_retirements,
        snapshot_facts=snapshot_facts,
        project_cleanup_scopes=project_cleanup_scopes,
    )
    # Inventory was acquired before any image; include its age in every total.
    projects = [
        p.model_copy(
            update={
                "oldest_observed_at": min(
                    [inventory.collected_at, *[i.collected_at for i in images]]
                )
            }
        )
        for p in attributed.projects
    ]
    return NativeStorageReport(
        **attributed.model_dump(exclude={"projects"}),
        projects=projects,
        report_id=uuid4(),
        project_scope=inventory.project_scope,
        collector_id=inventory.collector_id,
        started_at=started,
        completed_at=clock(),
        inventory_digest=inventory_digest(inventory),
        backend_scope=inventory.backend_scope,
        cluster_keys=sorted(
            {r.cluster_key for r in inventory.project_roots}
            | {b.cluster_key for b in inventory.cache_bindings}
            | set(
                inventory.backend_scope.cluster_keys if inventory.backend_scope else []
            )
        ),
        pool_keys=[
            PoolKey(ceph_fsid=fsid, pool_id=pool_id)
            for fsid, pool_id in sorted(
                {(i.key.ceph_fsid, i.key.pool_id) for i in images}
                | {
                    (p.ceph_fsid, p.pool_id)
                    for p in (
                        inventory.backend_scope.pool_keys
                        if inventory.backend_scope
                        else []
                    )
                }
            )
        ],
        project_roots=inventory.project_roots,
        volume_bindings=inventory.volume_bindings,
        cache_bindings=inventory.cache_bindings,
        absent_cache_bindings=inventory.absent_cache_bindings,
        retained_bindings=inventory.retained_bindings,
        snapshot_evidence=inventory.snapshot_evidence,
        retiring_roots=inventory.retiring_roots,
        clone_references=inventory.clone_references,
        binding_retirements=inventory.binding_retirements,
        inventory_blockers=inventory.blockers,
        images=images,
        collection_errors=errors,
    )
