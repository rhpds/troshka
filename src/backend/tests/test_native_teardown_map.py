"""Map-based teardown seals custody or live-namespace targets without fleet scans."""

from types import SimpleNamespace
from uuid import uuid4

from app.schemas.kubevirt_storage import ImageKey, ProjectRoot, VolumeBinding
from app.schemas.native_project_cleanup import (
    CleanupAuthority,
    ProjectNamespaceCleanup,
    StorageLiabilities,
)
from app.services import native_teardown_map as teardown
from app.services.kubevirt_storage_enrollment import digest


def _authority(**updates):
    base = dict(
        source_kind="admin_custody",
        source_id=uuid4(),
        source_digest="a" * 64,
        project_id=uuid4(),
        owner_id=uuid4(),
        host_id=uuid4(),
        provider_id=uuid4(),
        cluster_uid="cluster",
        namespace="troshka-demo",
        namespace_uid="ns-uid",
        root_uid="root-uid",
        domain_id=uuid4(),
        enrollment_id=uuid4(),
        root=None,
    )
    base.update(updates)
    return CleanupAuthority(**base)


def _work(liabilities, **authority):
    selected = _authority(**authority)
    return ProjectNamespaceCleanup(
        id=uuid4(),
        authority=selected,
        mode="delete",
        liabilities=liabilities,
        liability_digest=digest(liabilities.model_dump(mode="json")),
        prepared_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
    )


def test_hard_debts_ignore_soft_coverage_only():
    liabilities = StorageLiabilities(
        unresolved=["storage_coverage_unavailable", "pending_pvc:x"]
    )
    assert teardown.hard_debts(liabilities) == ["pending_pvc:x"]
    assert not teardown.map_sealed(
        SimpleNamespace(
            liabilities=StorageLiabilities(unresolved=["storage_coverage_incomplete"])
        )
    )


def test_seal_from_custody_clears_soft_coverage(monkeypatch):
    key = ImageKey(ceph_fsid="fsid", pool_id=1, rbd_namespace="", image_id="csi-vol-1")
    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    binding = VolumeBinding(
        root=root,
        pvc_uid="pvc",
        pv_uid="pv",
        csi_driver="rbd.csi.ceph.com",
        volume_handle="handle",
        image_key=key,
    )
    work = _work(
        StorageLiabilities(
            bindings=[binding],
            private_images=[key],
            unresolved=["storage_coverage_incomplete"],
        ),
        root=root,
    )
    saved = {}

    def _save(db, current, **updates):
        value = current.model_copy(update=updates)
        saved["work"] = value
        return value

    monkeypatch.setattr("app.services.native_project_namespace_cleanup._save", _save)
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )
    sealed = teardown.seal(SimpleNamespace(), SimpleNamespace(), work)
    assert sealed.liabilities.unresolved == []
    assert sealed.liabilities.private_images == [key]
    assert teardown.map_sealed(sealed)


def test_seal_empty_namespace_clears_soft_coverage(monkeypatch):
    work = _work(StorageLiabilities(unresolved=["storage_coverage_unavailable"]))

    class API:
        def rows(self, kind, namespace):
            return []

    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )
    sealed = teardown.seal(SimpleNamespace(), API(), work)
    assert sealed.liabilities.unresolved == []
    assert sealed.liabilities.private_images == []


def test_seal_commits_before_the_next_provider_call(monkeypatch):
    work = _work(StorageLiabilities(unresolved=["storage_coverage_unavailable"]))

    class API:
        def rows(self, kind, namespace):
            return []

    class DB:
        def __init__(self):
            self.commits = 0
            self.flushes = 0

        def flush(self):
            self.flushes += 1

        def commit(self):
            self.commits += 1

    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )
    db = DB()

    teardown.seal(db, API(), work)

    assert db.flushes == 1
    assert db.commits == 1


def test_shared_images_never_become_private(monkeypatch):
    shared = ImageKey(ceph_fsid="fsid", pool_id=1, rbd_namespace="", image_id="gold")
    work = _work(
        StorageLiabilities(
            shared_images=[shared],
            unresolved=["storage_coverage_unavailable"],
        )
    )

    class API:
        def rows(self, kind, namespace):
            return []

    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )
    sealed = teardown.seal(SimpleNamespace(), API(), work)
    assert sealed.liabilities.shared_images == [shared]
    assert shared not in sealed.liabilities.private_images


def test_stale_pending_claims_reobserve_the_live_namespace(monkeypatch):
    key = ImageKey(ceph_fsid="fsid", pool_id=1, rbd_namespace="", image_id="csi-vol-1")
    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    binding = VolumeBinding(
        root=root,
        pvc_uid="pvc",
        pv_uid="pv",
        csi_driver="rbd.csi.ceph.com",
        volume_handle="handle",
        image_key=key,
    )
    work = _work(
        StorageLiabilities(
            bindings=[binding],
            private_images=[key],
            unresolved=["pending_pvc:gone", "storage_coverage_incomplete"],
        ),
        root=root,
    )

    class API:
        def rows(self, kind, namespace):
            return []

    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )
    sealed = teardown.seal(SimpleNamespace(), API(), work)
    assert sealed.liabilities.unresolved == []
    assert teardown.map_sealed(sealed)


def test_stale_unresolved_pvc_debt_is_dropped_when_claim_is_gone(monkeypatch):
    work = _work(StorageLiabilities(unresolved=["unresolved_pvc:gone"]))

    class API:
        def rows(self, kind, namespace):
            return []

    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )

    sealed = teardown.seal(SimpleNamespace(), API(), work)

    assert sealed.liabilities.unresolved == []


def test_live_unresolved_pvc_debt_still_blocks(monkeypatch):
    import pytest

    from app.schemas.quota import AccountingUnavailable

    work = _work(StorageLiabilities(unresolved=["unresolved_pvc:live"]))

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [{"metadata": {"uid": "live"}}]
            return []

    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )

    with pytest.raises(AccountingUnavailable, match="Verified storage coverage"):
        teardown.seal(SimpleNamespace(), API(), work)


def test_stale_unresolved_pvc_uses_the_current_receipt(monkeypatch):
    from app.services import native_cleanup_authority

    key = ImageKey(ceph_fsid="fsid", pool_id=1, rbd_namespace="", image_id="csi-vol-1")
    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    binding = VolumeBinding(
        root=root,
        pvc_uid="pvc",
        pv_uid="pv",
        csi_driver="rbd.csi.ceph.com",
        volume_handle="handle",
        image_key=key,
    )
    work = _work(
        StorageLiabilities(
            bindings=[binding],
            private_images=[key],
            unresolved=["unresolved_pvc:pvc"],
        ),
        root=root,
    )
    clean = StorageLiabilities(bindings=[binding], private_images=[key], unresolved=[])

    monkeypatch.setattr(
        native_cleanup_authority,
        "resolve",
        lambda db, project: (work.authority, clean),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )

    class DB:
        def get(self, model, key):
            return SimpleNamespace(id=key)

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [{"metadata": {"uid": "pvc"}}]
            return []

    sealed = teardown.seal(DB(), API(), work)

    assert sealed.liabilities.unresolved == []
    assert sealed.liabilities.bindings == [binding]


def _binding(root, pvc_uid, image_id):
    return VolumeBinding(
        root=root,
        pvc_uid=pvc_uid,
        pv_uid="pv-" + pvc_uid,
        csi_driver="openshift-storage.rbd.csi.ceph.com",
        volume_handle="0001-0011-pool-" + pvc_uid,
        image_key=ImageKey(
            ceph_fsid="fsid", pool_id=4, rbd_namespace="", image_id=image_id
        ),
    )


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def filter_by(self, **kwargs):
        return self

    def order_by(self, *args):
        return self

    def limit(self, count):
        return self

    def all(self):
        return self._rows


class _SnapshotDB:
    """Minimal query surface used by ``_from_snapshot``."""

    def __init__(self, reports):
        self.reports = reports

    def query(self, model):
        return _Query(self.reports)

    def get(self, model, key):
        return SimpleNamespace(id=key)


def _snapshot(domain_id, bindings, project_scope=None, retained=None):
    return SimpleNamespace(
        domain_id=domain_id,
        accepted=True,
        payload=dict(
            project_scope=str(project_scope) if project_scope is not None else None,
            volume_bindings=[b.model_dump(mode="json") for b in bindings],
            retained_bindings=[
                b.model_dump(mode="json") for b in (retained or bindings)
            ],
        ),
    )


def test_seal_uses_the_accepted_snapshot_for_a_replaced_claim(monkeypatch):
    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    old = _binding(root, "old", "csi-vol-old")
    new = _binding(root, "new", "csi-vol-new")
    work = _work(
        StorageLiabilities(
            bindings=[old],
            private_images=[old.image_key],
            unresolved=["storage_coverage_incomplete", "unresolved_pvc:new"],
        ),
        root=root,
    )
    db = _SnapshotDB(
        [_snapshot(work.authority.domain_id, [old, new], work.authority.project_id)]
    )
    evidence = []
    monkeypatch.setattr(teardown, "_from_authority", lambda *a: None)
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda db, current, phase, payload: evidence.append(payload),
    )

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [{"metadata": {"uid": "new"}}]
            return []

    sealed = teardown.seal(db, API(), work)

    assert {b.pvc_uid for b in sealed.liabilities.bindings} == {"old", "new"}
    # The replaced claim is covered, and the superseded claim's image stays a
    # private absence obligation instead of silently dropping out of the map.
    assert {k.image_id for k in sealed.liabilities.private_images} == {
        "csi-vol-old",
        "csi-vol-new",
    }
    assert sealed.liabilities.unresolved == []
    assert evidence[0]["source"] == "collector-snapshot"
    assert teardown.map_sealed(sealed)


def test_snapshot_without_full_live_coverage_cannot_seal(monkeypatch):
    import pytest

    from app.schemas.quota import AccountingUnavailable

    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    old = _binding(root, "old", "csi-vol-old")
    work = _work(
        StorageLiabilities(
            bindings=[old],
            private_images=[old.image_key],
            unresolved=["unresolved_pvc:new"],
        ),
        root=root,
    )
    db = _SnapshotDB(
        [_snapshot(work.authority.domain_id, [old], work.authority.project_id)]
    )
    monkeypatch.setattr(teardown, "_from_authority", lambda *a: None)
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [{"metadata": {"uid": "new"}}]
            return []

    with pytest.raises(AccountingUnavailable, match="Verified storage coverage"):
        teardown.seal(db, API(), work)


def test_live_scan_retires_unresolved_pvc_debt_with_a_name_target(monkeypatch):
    work = _work(StorageLiabilities(unresolved=["unresolved_pvc:live"]))
    evidence = []
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda db, current, phase, payload: evidence.append(payload),
    )

    pv = {
        "metadata": {"name": "pv-live"},
        "spec": {
            "csi": {
                "driver": "openshift-storage.rbd.csi.ceph.com",
                "volumeHandle": "0001-0011-pool-handle",
                "volumeAttributes": {"imageName": "csi-vol-live", "pool": "ceph"},
            }
        },
    }

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [
                    {"metadata": {"uid": "live"}, "spec": {"volumeName": "pv-live"}}
                ]
            if kind == "PersistentVolume":
                return [pv]
            return []

    sealed = teardown.seal(SimpleNamespace(), API(), work)

    assert sealed.liabilities.unresolved == []
    assert evidence[0]["source"] == "live-namespace"
    assert evidence[0]["reclaim_targets"][0]["image"] == "csi-vol-live"


def test_domain_wide_snapshot_is_not_cleanup_scoped_coverage(monkeypatch):
    import pytest

    from app.schemas.quota import AccountingUnavailable

    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    live = _binding(root, "new", "csi-vol-new")
    work = _work(StorageLiabilities(unresolved=["unresolved_pvc:new"]), root=root)
    # Same binding, but the collector scanned the whole domain: nothing here
    # proves this teardown's claims were the subject of the scan.
    db = _SnapshotDB([_snapshot(work.authority.domain_id, [live])])
    monkeypatch.setattr(teardown, "_from_authority", lambda *a: None)
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [{"metadata": {"uid": "new"}}]
            return []

    with pytest.raises(AccountingUnavailable, match="Verified storage coverage"):
        teardown.seal(db, API(), work)


def test_snapshot_union_covers_a_replacement_only_in_the_live_scan(monkeypatch):
    """volume_bindings has the recreated claim; retained_bindings has the old one."""
    root = ProjectRoot(
        project_id=uuid4(),
        cluster_key="c",
        namespace="ns",
        namespace_uid="u",
        project_cr_uid="r",
    )
    old = _binding(root, "old", "csi-vol-old")
    new = _binding(root, "new", "csi-vol-new")
    work = _work(
        StorageLiabilities(
            bindings=[old],
            private_images=[old.image_key],
            unresolved=["unresolved_pvc:new"],
        ),
        root=root,
    )
    db = _SnapshotDB(
        [
            _snapshot(
                work.authority.domain_id,
                [new],
                work.authority.project_id,
                retained=[old],
            )
        ]
    )
    monkeypatch.setattr(teardown, "_from_authority", lambda *a: None)
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._save",
        lambda db, current, **updates: current.model_copy(update=updates),
    )
    monkeypatch.setattr(
        "app.services.native_project_namespace_cleanup._evidence",
        lambda *a, **k: None,
    )

    class API:
        def rows(self, kind, namespace):
            if kind == "PersistentVolumeClaim":
                return [{"metadata": {"uid": "new"}}]
            return []

    sealed = teardown.seal(db, API(), work)

    assert {b.pvc_uid for b in sealed.liabilities.bindings} == {"old", "new"}
    assert {k.image_id for k in sealed.liabilities.private_images} == {
        "csi-vol-old",
        "csi-vol-new",
    }
    assert sealed.liabilities.unresolved == []
