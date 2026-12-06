# Native teardown: handoff after the 2026-12-05 remediation

Operator handoff. Read this before touching native teardown again. It records
production state that is **not** derivable from Git, plus the findings and the
next validated step.

## 1. Production is running code that is not in any release image

Production runs image `quay.io/rhpds/troshka-backend:v2026.12.05-202023`
(sha256 `14b5e643…`) plus a **temporary source overlay**.

| Item | Value |
| --- | --- |
| Overlay ConfigMap | `troshka-hotfix-20261205-200211` (namespace `troshka`) |
| Mounted on | `troshka-backend`, `troshka-worker`, `troshka-collection-worker` |
| Mount style | three `subPath` mounts under `/opt/app-root/src/app/services/` |
| Original Deployment specs | `~/secrets/troshka-hotfix-20261205-192241/` |
| Files overlaid | `kubevirt_storage_enrollment.py`, `native_collection_jobs.py`, `native_project_namespace_cleanup.py` |

**Two behaviours in production exist only via that overlay**: the neighbour-project
identity tolerance (`3e680948`) and the reconcile job timeout derivation
(`fbb5efc0`). If someone rolls those Deployments without the mount, both silently
disappear. If a release ships them, delete the overlay or it will shadow the new
image.

Rollback (restore image-only behaviour):

```bash
K=$HOME/secrets/aap.ocpv-infra01.dal12.infra.demo.redhat.com.kubeconfig
for d in troshka-backend troshka-worker troshka-collection-worker; do
  oc patch deploy $d -n troshka --kubeconfig=$K --type=json -p \
    '[{"op":"remove","path":"/spec/template/spec/volumes/<idx of hotfix-src>"}]'
done
oc delete configmap troshka-hotfix-20261205-200211 -n troshka --kubeconfig=$K
```

Verify the overlay is what is running (do not trust a rollout alone — Python keeps
imported modules and stale `__pycache__` can shadow a mount):

```bash
P=$(oc get pods -n troshka --kubeconfig=$K --no-headers | grep ^troshka-backend | awk '{print $1}')
oc exec -n troshka $P --kubeconfig=$K -- sha256sum /opt/app-root/src/app/services/native_project_namespace_cleanup.py
oc exec -n troshka $P --kubeconfig=$K -- python3 -c \
 "from app.services import native_project_namespace_cleanup as c; print(c.CLEANUP_JOB_TIMEOUT)"
```

## 2. Provenance

Last release tag `v2026.12.05-202023` contains commit `d4623524`.
Local `main` is **3 commits ahead** of that tag and has **not** been released:

| Commit | Effect | In prod? |
| --- | --- | --- |
| `ced5ba87` | release tooling: retry the Argo pin on optimistic-lock conflict | n/a (script, not in image) |
| `3e680948` | neighbour-project identity tolerance | via overlay only |
| `fbb5efc0` | reconcile job timeout from the verification budget | via overlay only |

## 3. Project status (original seven)

| Project | State | Notes |
| --- | --- | --- |
| Project2 | **deleted** | no project row; orphan reclaim completed |
| Project1 | left the pending set | reached `namespace_delete_requested` |
| project-troshka3 | left the pending set | reached `namespace_absent` then finalized |
| project-troshka2 | `vm_delete_requested` | KubeVirt VMs gone; draining Troshka CRs, `unresolved=0` |
| Ankita-troshka | `fencing` | `TroshkaProject identity is not unique in troshka-b5cb966f: count=0 [none]`; `unresolved=21` |
| Test-OCP | `fencing` | `Verified storage coverage required`; `unresolved=3` (`pending_pvc:6ffb5929`, `storage_coverage_incomplete`, `unresolved_pvc:6ffb5929`) |
| OpenShift 4.22 | `fencing` | `Verified storage coverage required`; `unresolved=2` (`storage_coverage_incomplete`, `support_outcome_unresolved:4359612b`) |

Remediation already performed on Test-OCP: the orphaned `vmedia` DataVolume,
PVC and populating prime were deleted (the CDI import had 502'd from Troshka's
own BMC media proxy for 36 h, 666 restarts). Its PVC UID `6ffb5929…` was exactly
the UID in `pending_pvc`, and the retained liabilities still reference it — they
are **retained**, not recomputed.

`support_outcome_unresolved:4359612b` is a recorded **pod exec** operation
(`kind=exec`, namespace `troshka-f73862f6`), not a cluster uninstall. Teardown
never uninstalls OCP: it deletes VMs, then Troshka CRs, then the namespace.

## 4. Why it was hard: one defect class, repeated

Every failure observed is an instance of two mistakes:

1. **Expensive evidence computed inside the mutation.** A teardown tick does the
   storage verification inline: one `ceph` exec per PersistentVolume, serialized.
   ocpv06 has **1,277 PVs**; Test-OCP has **15 claims**. A tick therefore pays for
   a cluster census to delete a handful of volumes.
2. **Timeouts smaller than the work they bound.** Fixed for freshness (60 s), the
   collection job (900 s cap), the collection config (2400 s), and the reconcile
   job (1200 s → derived). Each was plausible alone; together they made success
   impossible.

Compounding operator-facing issues, all now fixed:

- Unbounded cleanup retries produced 32,367 failed jobs, which blocked the
  collector-credential publisher (`deferred_jobs_active`), which blocked releases.
- Failure messages hid their cause: one generic "retry required" for every
  exception, and "ambiguous" for both zero and duplicate CRs.
- Deleting one project broke its neighbours: enrollment pins were verified for
  every root, so a project's own CR removal failed unrelated projects.
- Configuration had three sources of truth (chart defaults, overlay values files,
  inline Argo `valuesObject`), and Argo reports `Synced` for whichever it used.

## 5. Validated next step: scope the storage proof to the project

Prototype result (read-only, ocpv06, Test-OCP):

- Scoped enumeration is trivial: one API call returns the 15 claims; PV CSI
  handles decode in milliseconds.
- **Correction to an early assumption:** `decode_csi_handle()` returns the CSI
  *request* UUID, not the Ceph image ID. Image identity requires one
  `resolve_csi`/`image_info` call per binding. So the floor is ~15–30 Ceph calls
  per teardown, not zero — still ~85× less than 1,277.
- The adjacency question ("is any image of mine a parent elsewhere?") is a
  **query**, not a measurement: `backend.image_children(key)` runs
  `ceph rbd children --all`. No new primitive needed.
- **Open discrepancy:** Test-OCP's retained liabilities hold **16** bindings
  against **15** current claims. A scoped implementation must reconcile against
  the retained set and surface the extra binding rather than losing it.

Intended shape: enumerate the project's claims → resolve each to a Ceph image →
`image_children` per image → diff against retained liabilities → seal the
teardown map. Validate by computing both the scoped and cluster-wide answers for
one project and requiring an **exact** match before wiring it into teardown.

## 6. Gotchas for the next operator

- **Never pipe `deploy-full.sh`.** `| tail` swallows its exit code; a failed
  release looks like success. Redirect to a file and check `$?`.
- **Argo pin conflicts** now retry (`ced5ba87`), but only in the current working
  tree — the deployed release script is older. If pinning fails, resume with
  `--skip-push --tag <tag>`.
- **Prod config lives in the Argo Application's `helm.valuesObject`**, not in
  `deploy/helm/values*.yaml`. Editing those files does nothing for prod.
- **`tips`**: `typos` rewrites real Kubernetes identifiers. The incident log is
  excluded in `_typos.toml` for that reason; check any "fix" it makes to names.
- **`oc port-forward` sessions die often**; start them in the same shell as the
  command that uses them.
- **Draining 100 workers**: do not kill pods mid-job; stale `:executing` leases
  make every later tick a silent no-op. Use the procedure in
  `docs/dev/production-hotpatching.md`.
- **`oc get application` resolves to the wrong CRD**; always use
  `applications.argoproj.io`.

## 7. Immediate next steps

1. Release `3e680948` and `fbb5efc0` (they are already carrying behaviour in
   prod via the overlay), then delete the overlay.
2. Build the scoped storage proof per section 5, starting with the 16-vs-15
   reconciliation.
3. Only then revisit the "defer instead of fail" idea for missing coverage. It was
   prototyped and dropped: returning a waiting value does not stop `advance()`
   before VM deletion, and deferring on the shared "storage coverage required"
   message also masked genuine proof mismatches that the suite asserts must block.
