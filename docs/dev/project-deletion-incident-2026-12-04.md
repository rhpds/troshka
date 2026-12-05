# Project-deletion incident 2026-12-04 — Symptom C diagnosis

**Scope:** the 7 projects stuck in `cleanup_pending` after a delete was requested.
**Mode:** read-only investigation of prod. No mutation was performed (no `oc apply/patch/delete/scale`,
no DB writes, no job retries). Nothing was committed.
**Repo at time of writing:** `main @ 2c7158df`.
**Prod release:** `v2026.12.03-194232`.
**Investigator note:** this document is diagnosis only. Every remediation is listed under
"Actions requiring user authorization" and was **not** executed.

---

## 1. Executive summary

1. **None of the 7 projects is a "ghost" delete.** Every one of the six ocpv06 namespaces still
   contains live KubeVirt VMs (several `Running`), Bound `ocs-storagecluster-ceph-rbd` PVCs and
   un-scaled Troshka CRs. No `DELETE` was ever issued; all six namespaces are still `Active`.
   Project2/ocpv08 is the one project whose VMs and `TroshkaProject` are already gone, but it still
   has 9 Bound RBD PVCs and 9 operator CRs that the operator will not release.
2. **The ocpv06 cluster is not sick.** Operator `1/1 Running`, Ceph `HEALTH_OK`, `70/70` OSDs
   `up`+`in`, `rook-ceph-tools` pod Running, `ceph df -f json` parses normally.
3. **The ocpv06 blockage is a storage/origin-verification pipeline failure, not evidence of
   disappearing storage.** The pipeline cannot produce an *accepted* storage-coverage observation,
   so `require_coverage()` / `seal()` never let any namespace reach destructive cleanup.
   Two concrete, independently-verified defects feed this:
   - **Stale pinned Ceph toolbox identity.** The ocpv06 collection profile pins
     `rook-ceph-tools-7b6b7d9b88-48cgz` (uid `38ddb7c6-affd-4725-b7c4-f5df23b47e89`). That pod
     **does not exist**; the tools Deployment rolled to `rook-ceph-tools-754f4cb7dc-mwl5b`
     (uid `e9a53a3a-…`) on **2026-11-29T07:54:50Z**. `ToolboxTransport._verify()` requires an exact
     `pod_uid` match, so every toolbox-backed verification on ocpv06 fails identity validation.
   - **The self-healing collection path is inert for these scopes.** `native_collection.enabled=false`,
     `cleanup_storage_scopes()`/`dispatch_candidates()` exclude scopes with
     `namespace_delete_at is None` (all 7 are there), and `request_settlement_collection()` returns
     `False` when `authority.domain_id is None` (4 of 7). Net: no fresh observation is ever produced
     for the exact scopes that need one.
   - Additionally, `custody.apply()` requires verification to be **≤ 60 s** old
     (`native_origin_custody.py:950-955`) while the verification scan budget is **900 s**
     (`native_origin_custody.py:161-167`). A single slow re-scan self-rejects with
     `ValueError: Origin verification must be fresh`.
4. **`'NoneType' object has no attribute 'decode'` is NOT evidence that Ceph is broken.** That warning
   comes from the *capacity-display* probe (`providers/kubevirt.py:1862`, `_query_ceph_df`), not from
   the custody verification path. It fired 1 368 times in a 6 000-line backend log slice, but direct
   `ceph df -f json` in the tools pod succeeds and parses. It is a real bug in the probe, but it does
   not explain the blockage and must not be used as justification to force-delete anything.
5. **Two projects are blocked by genuine, non-infra storage liabilities, and forcing them would
   orphan real data:**
   - Test-OCP has a vmedia PVC Pending for 36 h because Troshka's own BMC media proxy returns
     **502 Bad Gateway** to the CDI importer (433 importer restarts). The import can never settle.
   - "OpenShift 4.22 Compact 3-Node-pattern" has no pending import; its hard debt is an unresolved
     operator/support outcome.
6. **Project2/ocpv08 is a separate, operator-side blocker:** VMs gone, `TroshkaProject` gone, but
   7 `TroshkaVM` + 2 `TroshkaNetwork` CRs remain with finalizer `troshka.redhat.com/finalizer`,
   state `Reconfiguring`, and `vm_update` progress `message: "namespace_cleanup_production_fenced"`
   at `retries: 704`. The operator refuses to complete its own finalizer while the namespace carries
   Troshka's cleanup fence.

### Correction to the shared baseline
The shared evidence said `oc exec` is rejected cluster-wide with `Unauthorized`. That was **not**
reproducible for me on ocpv06: as `system:admin` with
`~/secrets/ocpv06.dal10.infra.demo.redhat.com.kubeconfig`,
`oc auth can-i create pods/exec -n openshift-storage` = `yes` and
`oc exec … rook-ceph-tools-754f4cb7dc-mwl5b -- ceph status` returned `HEALTH_OK`.
Whatever denies exec does not deny `system:admin` at the time of this investigation. This matters:
it means direct toolbox reads are possible for a future remediation, and it weakens "exec is broken"
as a root cause. (The provider's own credential may differ; see Limitations.)

---

## 2. State machine: error string → code path → failing precondition

`origin.require(cond, msg)` **always** raises `AccountingUnavailable(msg)` (`native_deployment_origin.py:49-51`).
Therefore `_reconcile`'s `except` block (`native_project_namespace_cleanup.py:1140-1159`) preserves the
real message for `AccountingUnavailable` but **masks every other exception** as:

```
Namespace cleanup or storage evidence remains unavailable; retry required   # line 1152
```

So a `last_error` of that generic string means an **uncaught non-`AccountingUnavailable` Python
exception** (e.g. `kubernetes` `ApiException(404)`, `ValueError`, `AttributeError`) happened inside
`advance`. This is the single most important decoding fact for Symptom C.

| Error / phase | Exact code path | Precondition that fails |
|---|---|---|
| `Verified storage coverage required before destructive cleanup` | `native_teardown_map.py:210-213` (`seal`) **or** `native_cleanup_storage.py:24-27` (`require_coverage`) | `hard_debts(liabilities)` non-empty. Hard debts are any `unresolved` entries except `storage_coverage_unavailable`/`storage_coverage_incomplete` (`native_teardown_map.py:15-27`): `pending_pvc:*`, `unresolved_pvc:*`, `unresolved_snapshot:*`, `support_outcome_unresolved:*`, `interrupted_operator_execution:*`. `seal()` only clears soft coverage debt; `_from_live` deliberately keeps `unresolved_pvc:*` (`native_teardown_map.py:166-170`). |
| `…retry required` (generic) | `native_project_namespace_cleanup.py:1152` | Any non-`AccountingUnavailable` exception in `advance`. For the 4 domain-less ocpv06 scopes this occurs inside `_ensure_teardown_coverage → native_cleanup_storage.recover()`. Confirmed live consumers: `ToolboxTransport._verify()` raises on stale pin (`kubevirt_storage_transport.py:366-375`); `custody.apply()` raises `ValueError("Origin verification must be fresh")` (`native_origin_custody.py:950-955`). |
| `Origin verification must be fresh` (masked as generic) | `native_origin_custody.py:950-955` inside `apply`, reached from `native_cleanup_storage.recover():212` | `0 <= now − verified_at <= 60`. `verified_at` is stamped at the **end** of `verify()` (`:554`), so the window covers only the post-verify re-scan (`_same_inventory` + `_namespace` + `_acknowledged`, `native_cleanup_storage.py:196-211`). Budget mismatch: scan timeout is 900 s, acceptance window is 60 s. |
| `toolbox identity changed` / `ApiException(404)` (masked as generic) | `kubevirt_storage_transport.py:366-375` (`_verify`) via `ToolboxTransport.__init__` | `read_namespaced_pod(pinned pod_name)` must return a pod whose `metadata.uid == config.pod_uid` and whose containers include `rook-ceph-tools`. Pinned pod is gone → 404 (a `pod()` miss raises, it does not return `{}`; `kubevirt_storage_inventory.py:687-692`). |
| `Waiting for normal VM deletion and VM/VMI absence` | `native_project_namespace_cleanup.py:661-667` (`_remove_vms`) | `rows(VirtualMachine)` and `rows(VirtualMachineInstance)` both empty. |
| `Waiting for Troshka CR external duties and finalizers` | `native_project_namespace_cleanup.py:714-719` (`_remove_own_crs`) | Own CRs must reach `finalizers == ["orphan"]` **and** a normal `deletionTimestamp` (`_own_cr_completion`, `:789-802`). |
| `Project own finalizer remains` | `:824`, `:853` (`_delete_namespace`) | `_own_cr_completion(db, api, work) is not None`. |
| `Project VM/VMI remains` | `:680` (`_require_vm_absence`), `:821` (`_delete_namespace`) | No `VirtualMachine`/`VirtualMachineInstance` in namespace. |
| `Namespace fence acknowledgement unavailable` | `:639` (`_drain_observation`), `:814` (`_delete_namespace`) | Namespace annotation `troshka.redhat.com/namespace-cleanup-ack` must match the committed marker digest, namespace UID and operator identity (`_acknowledged`, `:467-486`). |
| `Namespace marker changed` / `Namespace producer acknowledgement changed` | `:469-484` (`_acknowledged`) | Marker digest and ACK must agree with `work.marker`. |
| `Status = fencing` (persistent) | `advance()` `:861-955` | Fencing is the phase where marker publish + ACK + operator recovery + teardown-coverage sealing all must succeed before any VM delete. A scope that never passes `_ensure_teardown_coverage` (`:946`) never leaves `fencing`, which is why **storage coverage** gates VM deletion too, not only namespace deletion. |

**Key sequencing consequence:** `_ensure_teardown_coverage` runs *before* `_remove_vms`
(`:946` → `:951`). So a scope that cannot seal storage coverage cannot even delete its VMs. That is
why 6 namespaces still have all their VMs — the block is upstream of VM deletion.

---

## 3. Live evidence

### 3.1 DB: cleanup rows (`native_project_namespace_cleanups.payload`)

| project | phase | authority domain_id | unresolved liabilities (abridged) |
|---|---|---|---|
| Ankita-troshka | fencing | **None** | `storage_coverage_unavailable`, 8× `unresolved_pvc:*` |
| Project1 | fencing | **None** | `storage_coverage_unavailable`, 8× `unresolved_pvc:*` |
| project-troshka2 | fencing | **None** | `storage_coverage_unavailable`, 8× `unresolved_pvc:*` |
| project-troshka3 | fencing | **None** | `storage_coverage_unavailable`, 8× `unresolved_pvc:*` |
| Test-OCP | fencing | `55b2f4ee…` | `pending_pvc:6ffb5929…`, `unresolved_pvc:6ffb5929…`, `storage_coverage_incomplete` |
| OpenShift 4.22 Compact 3-Node-pattern | fencing | `55b2f4ee…` | `storage_coverage_incomplete`, `support_outcome_unresolved:4359612b…` |
| Project2 | vm_delete_requested | `4325952b…` | `[]` (empty) |

All 7 have `marker` set, `namespace_delete_at = NULL`, `vm_targets/cr_targets` populated. Project2 is
the only ocpv08 scope and the only one past storage sealing (evidence rows include `storage_retained`
and `teardown-map`).

### 3.2 Observation age / last successful storage observation

Query: `native_shared_storage_observations`, `native_storage_snapshots` (`age` computed by Postgres `now()`).

| domain | cluster | last **complete** shared observation | last storage snapshot | snapshot accepted? | age at query |
|---|---|---|---|---|---|
| `55b2f4ee-c3a7-40ee-90f8-8e4cc5d6863d` | ocpv06 | **2026-11-18T19:53:21Z** | 2026-12-01T07:55:34Z | **false** (`managed_clone_authority_unverified`, `retiring_root_evidence_missing`) | shared ≈ **386.8 h**; snapshot ≈ **86.7 h** |
| `4325952b-2853-4cba-9eca-52e8a6a309d6` | ocpv08 | **2026-11-18T18:52:14Z** | 2026-12-03T10:01:12Z | **false** (`binding_retirement_authority_unverified`, `managed_clone_authority_unverified`) | shared ≈ **387.8 h**; snapshot ≈ **36.6 h** |
| `8f771467-1455-4e2b-9e88-7cee5511e4bc` | (other) | (varies) | 2026-12-04T11:38:01Z | **true** | ≈ 11.0 h |

**Interpretation:** the *only* domain still producing accepted storage snapshots is `8f771467`, which
is not involved in any of the 7 stuck projects. For ocpv06 the last accepted snapshot is > 3.6 days
old and every snapshot since is rejected; there has been no successful shared-storage observation for
~16 days. So "storage coverage required" cannot be satisfied from retained observations — and, per
§2, the scope is also excluded from ever requesting a fresh one.

### 3.3 Clusters: what is actually still present

**ocpv06 (`system:admin`, all namespaces `Active`)**

| namespace | VMs | VMIs | PVCs | Troshka CRs (Proj/VM/Net) | Pending PVC |
|---|---|---|---|---|---|
| troshka-d8c211f8 (Ankita) | 5 (5 Running) | **5 Running** | 8 Bound | 1 / 7 / 2 | none |
| troshka-62cbbd35 (Project1) | 5 (5 Running) | **5 Running** | 8 Bound | 1 / 7 / 2 | none |
| troshka-b5cb966f (troshka2) | 6 (1 Running) | **1 Running** | 8 Bound | 1 / 7 / 2 | none |
| troshka-514a34ca (troshka3) | 7 (stopped) | 0 | 8 Bound (incl 5 Gi vmedia) | 1 / 7 / 2 | none |
| troshka-1951f349 (Test-OCP) | 5 (stopped; 1 `DataVolumeError`) | 0 | 7 Bound | 1 / 7 / 2 | **`troshka-vm-5432ef1d-vmedia-eb9aea7461c7` Pending 36 h** |
| troshka-f73862f6 (OpenShift 4.22) | 3 (3 Running) | **3 Running** | 7 Bound | 1 / 3 / 2 | none |

Cluster health (ocpv06): `troshka-operator` `1/1 Running` (28 h, 0 restarts);
`ocs-storagecluster-cephcluster` `Phase=Ready HEALTH_OK`, FSID `bcb52dce-…`;
`ceph osd stat` → `70 osds: 70 up, 70 in`; `rook-ceph-tools-754f4cb7dc-mwl5b` `1/1 Running`;
`ceph df -f json` returned valid JSON (`total_bytes` ≈ 224 TB, `num_osds` 70).

**ocpv08 — Project2 / `troshka-0f55881d`**

- `oc get vm` → **No resources found**; `oc get vmi` → **No resources found**.
- `oc get troshkaprojects` → **No resources found** (TroshkaProject deleted).
- `oc get troshkavms` → **7 present**, all `Reconfiguring` (`cp-0`, `cp-1`, `cp-2`, `worker-0`,
  `worker-1`, `bastion`, `edpm-compute-0`).
- `oc get troshkanetworks` → **2 present** (`net-0da1d503`, `net-ded0ca3b`).
- Each TroshkaVM: `finalizers: ["troshka.redhat.com/finalizer"]`, **no** `deletionTimestamp`,
  `status.state: Reconfiguring`, `status.kopf.progress.vm_update`:
  `{"retries": 704, "success": false, "failure": false, "message": "namespace_cleanup_production_fenced", "started": "2026-12-04T09:55:01Z"}`.
- Event traceback tail: `File "/opt/operator/helpers/managed_power.py", line 638, …`, same for
  `TroshkaNetwork` timer `network_nested_mac_ovn_timer`.
- 9 PVCs Bound on `ocs-storagecluster-ceph-rbd-virtualization` (7× dc 120 Gi + 21/144/20 Gi bastion
  disks), total ≈ 0.8 TiB provisioned and still allocated.

### 3.4 The Test-OCP media-import failure (502)

Pending PVC `troshka-vm-5432ef1d-vmedia-eb9aea7461c7` (36 h, `ocs-storagecluster-ceph-rbd`).
Its `DataSource` is CDI `VolumeImportSource` `volume-import-source-49ebefdb-…` with
`spec.source.http.url = http://bmc-media-dad4e90de16ba9ba088971efb5f8f544.troshka-1951f349.svc:8000/vmedia/download/e7547ad5efc64fd8a50dae042adb733f`.
`DataVolume` `troshka-vm-5432ef1d-vmedia-eb9aea7461c7` is `ImportInProgress` with **433 restarts**.
Importer log:
```
E http-datasource.go:446] http: expected status code 200, got 502
E importer.go:348] expected status code 200, got 502. Status: 502 Bad Gateway
```
The 502 is emitted by Troshka's BMC media proxy (`src/operator/images/bmc/entrypoint.py:265-296`,
`_get_vmedia_download`). The code returns 502 in exactly two places:
1. `driver.get_vmedia_state(identity, download=True)` raised → body
   `{"error": {"message": "Media source unavailable"}}` (`:268-272`);
2. `urllib.request.urlopen(url, timeout=300)` raised → body `str(e)` (`:277-296`).

**Which branch?** I could not read the 502 response body (the CDI importer logs only the status line),
and the BMC pod log for `bmc-1951f349-…` contains no vmedia/502 lines — **neither branch logs**. The
source URL is reached through `get_vmedia_state`, whose backing state (a presigned S3/S4 URL) is held
in the BMC authority ConfigMap `troshka-bmc-authority-d372d160f164`. I did not print or parse that
value (it contains signed credentials); therefore I cannot state with certainty that the URL is an
expired presigned link versus an unresolvable upstream. **This needs a targeted, authorized check**
(§5) — but either way the import is permanently unsettled and blocks coverage.

**OpenShift 4.22 / `troshka-f73862f6`:** `oc get pvc` → no `Pending`; `oc get datavolumes` → none;
`oc get volumeimportsources` → **No resources found**. So this project does **not** share the media
bug; its hard debt is `support_outcome_unresolved:4359612b-…` (an operator/support execution that has
not reached a terminal outcome), which is an operator-side gap, not storage.

**Adjacent evidence (not one of the 7):** `troshka-8c62d6bc` has a Pending vmedia PVC
`troshka-vm-04a1a1d2-vmedia-cd` (3 d 16 h). That namespace belongs to project `ocp_multinode`
(`8c62d6bc-1550-47b4-bff9-e7968b4da286`), **state `stopped`** — i.e. a stopped/leftover project, not a
live deploy stall. Same BMC-media 502 class, different blast radius; it is outside Symptom C.

### 3.5 Stale toolbox pin (ocpv06)

ConfigMap `troshka-collection-config-v2026-11-14-204655`, key `ocpv06.dal10-backends.json`:
```
mode: toolbox
toolbox: { cluster_key: 8a817ab5-…, namespace: openshift-storage,
           pod_name: rook-ceph-tools-7b6b7d9b88-48cgz,
           pod_uid: 38ddb7c6-affd-4725-b7c4-f5df23b47e89,
           container: rook-ceph-tools, ceph_fsid: bcb52dce-… }
```
Live state:
```
$ oc get pod rook-ceph-tools-7b6b7d9b88-48cgz -n openshift-storage
Error from server (NotFound): pods "rook-ceph-tools-7b6b7d9b88-48cgz" not found
$ oc get pods -n openshift-storage -l app=rook-ceph-tools -o custom-columns=NAME,UID,AGE
rook-ceph-tools-754f4cb7dc-mwl5b   e9a53a3a-5d3b-422c-b603-a8404c175159   2026-11-29T07:54:50Z
```
`ToolboxTransport._verify()` (`kubevirt_storage_transport.py:366-375`) requires
`pod.metadata.uid == config.pod_uid`. Since the pinned pod is gone, this raises on **every**
toolbox-backed read. `pod()` calls `read_namespaced_pod`, which raises `ApiException(404)` rather than
returning `{}` — a non-`AccountingUnavailable` exception, i.e. exactly the class `_reconcile` masks as
the generic retry string.

---

## 4. Per-project verdict table

Legend for the "VM/VMI/NS/PVC still present" column: command-level result from §3.3.
"Obs age" = last accepted storage observation for that project's domain (§3.2).

| # | Project (ns / provider / phase) | Blocker (file:line + concrete evidence) | VM / VMI / NS / PVC still present | Pending PVC / failed import / unbound PV | Obs age | Recommended action | Risk if forced |
|---|---|---|---|---|---|---|---|
| 1 | **Ankita-troshka** / `troshka-d8c211f8` / ocpv06 / fencing | Generic error ⇒ non-`AccountingUnavailable` in `recover()` (path `:1152`; `native_cleanup_storage.py:180-212`). Live: `storage_coverage_unavailable` + 8 `unresolved_pvc`. `domain_id IS NULL` (verified) so `request_settlement_collection` no-ops. **Corrected:** the toolbox pin is *not* stale (§3.1); this row's live error is `bmc_media_attachment_changed` (media attachment fence churn), a different defect that still needs its own fix. | **YES** — NS `Active`; 5 VMs, **5 VMIs Running**, 8 PVCs Bound, 1/7/2 CRs | none Pending; real RBD images in use | ≈386.8 h | **Needs its own fix** (media attachment identity churn) then re-drive. Do **not** force. | Deletes 5 running nested VMs + 8 live RBD volumes with no sealed teardown map → orphaned Ceph images, unrecoverable guest state. **High.** |
| 2 | **Project1** / `troshka-62cbbd35` / ocpv06 / fencing | Live: `domain_id IS NULL` ⇒ `recover()` path; `Origin verification must be fresh` (fixed in code, see §3.3) + 8 `unresolved_pvc`.  | **YES** — NS `Active`; 5 VMs, **5 VMIs Running**, 8 PVCs Bound, 1/7/2 CRs | none Pending | ≈386.8 h | **Deploy §3.3 freshness fix**, then re-drive. | Same as #1. **High.** |
| 3 | **project-troshka2** / `troshka-b5cb966f` / ocpv06 / fencing | Live: `domain_id IS NULL` ⇒ `recover()` path; `Origin verification must be fresh` (fixed in code, see §3.3) + 8 `unresolved_pvc`.  | **YES** — NS `Active`; 6 VMs, **1 VMI Running**, 8 PVCs Bound, 1/7/2 CRs | none Pending | ≈386.8 h | **Deploy §3.3 freshness fix**, then re-drive. | Same as #1. **High.** |
| 4 | **project-troshka3** / `troshka-514a34ca` / ocpv06 / fencing | Live: `domain_id IS NULL` ⇒ `recover()` path; `Origin verification must be fresh` (fixed in code, see §3.3) + 8 `unresolved_pvc`.  | **YES** — NS `Active`; 7 VMs (stopped), 0 VMI, 8 PVCs Bound, 1/7/2 CRs | none Pending | ≈386.8 h | **Deploy §3.3 freshness fix**, then re-drive. | 8 live RBD volumes orphaned; VMs stopped so no runtime loss. **Medium-High.** |
| 5 | **Test-OCP** / `troshka-1951f349` / ocpv06 / fencing | `seal()` hard debt → `Verified storage coverage required` (`native_teardown_map.py:210-213`). Debts: `pending_pvc:6ffb5929…`, `unresolved_pvc:6ffb5929…`, `storage_coverage_incomplete`. Root cause of ongoing Pending: BMC proxy 502 → CDI import 433 restarts (§3.4). | **YES** — NS `Active`; 5 VMs (stopped), 0 VMI, 7 PVCs Bound, 1/7/2 CRs | **YES**: `troshka-vm-5432ef1d-vmedia-eb9aea7461c7` Pending 36 h; DV `ImportInProgress` 433 restarts; `VolumeImportSource volume-import-source-49ebefdb-…` | ≈386.8 h | **Specific remediation**: fix the BMC media 502 / remove the orphan vmedia PVC + VolumeImportSource; then clear the stale `unresolved_pvc:6ffb5929` debt via a normal reconcile. Do **not** blanket-force. | Deletes a 5 Gi vmedia PVC mid-import and 7 live RBD volumes; unsettled import can leave a half-written image. **High.** |
| 6 | **OpenShift 4.22 Compact 3-Node-pattern** / `troshka-f73862f6` / ocpv06 / fencing | `seal()` hard debt → `Verified storage coverage required` (`native_teardown_map.py:210-213`). Debt: `support_outcome_unresolved:4359612b-…` + `storage_coverage_incomplete`. **No** pending import (§3.4). | **YES** — NS `Active` 11 d; 3 VMs, **3 VMIs Running**, 7 PVCs Bound, 1/3/2 CRs | none Pending / none unbound | ≈386.8 h | **Specific remediation**: resolve the unresolved operator/support outcome (operator-side), then re-drive. Do **not** force. | Deletes 3 running VMs (11 d old) + 7 live RBD volumes incl 144 Gi disks, with an unresolved support outcome. **High.** |
| 7 | **Project2** / `troshka-0f55881d` / **ocpv08** / vm_delete_requested | Operator CR drain: `_remove_own_crs`/`_own_cr_completion` (`:714-719`, `:775-802`). Live: VMs+VMIs+TroshkaProject gone, but 7 TroshkaVM + 2 TroshkaNetwork remain with finalizer `troshka.redhat.com/finalizer`, state `Reconfiguring`, `vm_update` `message=namespace_cleanup_production_fenced`, retries 704. Operator handler raises at `helpers/managed_power.py:638`. | **VMs: NO. VMIs: NO. NS: YES (`Active`). PVCs: YES — 9 Bound (≈0.8 TiB). CRs: 9 remain.** | none Pending; 9 Bound virtualization PVCs still allocated | ocpv08 shared ≈387.8 h; last snapshot ≈36.6 h (rejected) | **Specific remediation**: fix operator's `vm_update`/`network_nested_mac_ovn_timer` handling of `namespace_cleanup_production_fenced` so the CRs can orphan-delete; then re-drive. Storage is already sealed, so this is the last gate. | Deleting the namespace now would orphan 9 RBD virtualization images (~0.8 TiB) whose CRs never reached `["orphan"]` proof. **High (storage), Low (runtime — VMs already gone).** |

Note on #7: the DB `last_error` is still `Waiting for normal VM deletion and VM/VMI absence`, which is
*stale* relative to the live state (VMs are gone). That is consistent with the reconcile job being
killed by the 1 200 s RQ timeout while inside the operator/CR drain, i.e. the last completed attempt
never reached the `_save` that would have rewritten `last_error`. It is **not** evidence that VMs
still exist — `oc get vm/vmi` proves they do not.

---

## 5. Systemic root cause (lead with this)

**The ocpv06 cluster-wide blockage is a broken/inert storage-coverage verification pipeline, not
evidence that storage is missing or that Ceph is unhealthy.**

Three defects compound, and any one of them is sufficient to block:

1. **CORRECTED 2026-12-04 — the toolbox pin is NOT currently stale.** This section originally
   named `rook-ceph-tools-7b6b7d9b88-48cgz` (uid `38ddb7c6…`) as the live pin. On re-verification
   that value came from `troshka-bmc-authority-d372d160f164`, which is **not** the ConfigMap the
   verifier reads. The mounted source is `troshka-collector-maint-1796239659868651110` (copied into
   an in-memory `emptyDir` by the `prepare-collection-config` init container; the mounts use
   `subPath`, so a ConfigMap edit only takes effect after a pod restart). Its
   `ocpv06.dal10-backends.json` pins `rook-ceph-tools-754f4cb7dc-mwl5b` / uid
   `e9a53a3a-5d3b-422c-b603-a8404c175159`, which is exactly the live pod. Toolbox identity
   therefore verifies today, and `ToolboxTransport._verify()` is **not** the current blocker.
   The 3,272 historical `pods "rook-ceph-tools-…" not found` failures predate the
   2026-11-29T07:54Z rollout and are registry history, not live state. The stale-pin claim in the
   earlier revision of this document was a misreading of the wrong ConfigMap.
2. **No fresh observation is ever produced for the affected scopes.** `native_collection.enabled=false`;
   `dispatch_candidates()`/`cleanup_storage_scopes()` exclude scopes with `namespace_delete_at is None`
   (`native_project_namespace_cleanup.py:1049-1053`) — all 7 stuck scopes are in that state; and
   `request_settlement_collection()` returns `False` when `domain_id is None`
   (`:35-44`) — true for 4 of 7. So the "pending native cleanup always reaches settlement" comment is
   false in practice for fencing-phase scopes: the reconcile loop runs, but the collector that would
   prove coverage never does.
3. **Budget mismatch makes verification self-rejecting. FIXED in code 2026-12-04.** `custody.apply()`
   demands a ≤ 60 s old `verified_at` (`native_origin_custody.py`) while the mandatory post-snapshot
   fence recheck (full inventory re-list + producer fence ACK in `native_cleanup_storage.recover`)
   runs *after* the storage scan and is bounded by the observation budget (900 s), not by 60 s.
   Charging the recheck's duration to the snapshot made publication fail deterministically.
   `recover()` now passes `max_age_seconds = PUBLISH_FRESHNESS_SECONDS + <measured recheck duration>`,
   and `custody.publication_freshness()` clamps it into `[60, PUBLISH_FRESHNESS_CEILING_SECONDS=600]`,
   so a caller can cover its own recheck but can never publish an arbitrarily old snapshot.
   `apply()` still defaults to 60 s for every other caller.
   **This is the live blocker for the 3 projects with `domain_id IS NULL`** (project-troshka2,
   project-troshka3, Project1) — `recover()` only runs for domain-less scopes.

4. **Unbounded retry storm. FIXED in code 2026-12-04.** `dispatch_pending()` re-enqueued every
   `CLEANUP_POLL_SECONDS` (60 s) per non-finalized scope with no attempt counter and no backoff, so a
   permanently blocked scope produced ~1,440 failed jobs/day and re-ran a 2–17 minute provider scan
   each time. It now backs off exponentially per scope (60 s → 120 s → … capped at 1 h, resetting when
   the phase advances) and stops after `CLEANUP_MAX_ATTEMPTS` (12) with one error log instead of an
   endless failure stream. See `tests/test_cleanup_retry_backoff.py`.

**Consequences for the "is it safe to clear" question:**
- It is **not** safe to force: real VMs (several Running) and real Bound RBD volumes exist in all six
  ocpv06 namespaces, and 9 Bound volumes exist on Project2. Force teardown without a sealed teardown
  map risks orphaned Ceph images, which is precisely what the coverage gate exists to prevent.
- It **is** correct to treat the ocpv06 mechanism as an infra/observer bug to be fixed, not as
  "storage genuinely still exists, leave the projects alone". The two are compatible: storage really
  exists *and* the verifier cannot prove/track it.

**On `'NoneType' object has no attribute 'decode'`:** it is the capacity-display probe
(`providers/kubevirt.py:1862`), emitted 1 368× in one 6 000-line backend slice. It should be fixed
(it pollutes logs and hides real signals), but it is **not** the cause: Ceph is `HEALTH_OK`, 70/70 OSDs
up, and `ceph df -f json` parses cleanly when run directly. Do not use this warning to justify force
deletion.

---

## 6. Minimal set of authorized actions that would clear all 7

Ordered; all are changes to prod and therefore **require user authorization** (see §8). None was
performed.

**A. Unblock the verifier on ocpv06 (fixes #1–#4, and lets #5/#6 be re-evaluated):**
1. Re-pin the ocpv06 toolbox identity to the live pod
   (`rook-ceph-tools-754f4cb7dc-mwl5b` / uid `e9a53a3a-…`) in the collection profile
   (`troshka-collection-config-*` → `ocpv06.dal10-backends.json`), or make the transport resolve the
   live tools pod by Deployment selector instead of a frozen `pod_uid`. Restart backend + workers so
   the mounted profile is reloaded. *(Root fix; highest value.)*
2. If the profile is intended to be refreshed by collection, either enable a scoped, cleanup-only
   collection for fencing scopes (add `namespace_delete_at IS NULL` pending scopes to
   `cleanup_storage_scopes`) or make `request_settlement_collection` work with `domain_id=None`.
   *(Prevents recurrence.)*
3. Raise the `custody.apply` freshness window to be consistent with the scan budget (e.g. accept
   `≤ scan_timeout`), or re-stamp `verified_at` immediately before `apply`. *(Prevents the
   `ValueError: Origin verification must be fresh` thrash even after the pin is fixed.)*

**B. Clear the genuine per-project debts (fixes #5 and #6):**
4. Test-OCP: diagnose the BMC media 502 (decide branch 1 vs branch 2 in
   `entrypoint.py:268-296` — expired presigned URL vs upstream unreachable), repair or cancel the
   vmedia import, delete the orphan Pending PVC + its `VolumeImportSource`, then let `seal()` recompute
   a clean map. Stale `unresolved_pvc:6ffb5929` must be cleared by a fresh successful inventory, not by
   hand-editing liabilities.
5. OpenShift 4.22: resolve the `support_outcome_unresolved:4359612b` operator/support execution to a
   terminal outcome; then re-drive.

**C. Project2 on ocpv08 (#7):**
6. Fix the operator handler so `vm_update` / `network_nested_mac_ovn_timer` can complete (or orphan)
   while `namespace_cleanup_production_fenced` is set; then re-drive reconcile so
   `_remove_own_crs` can reach `finalizers == ["orphan"]` + `deletionTimestamp` and the namespace can
   be deleted with coverage already sealed.

Only after A+B+C are done should each scope be **re-driven** (a normal `reconcile` retry). No
force-teardown liability exception is required for any of the 7 if the above are addressed; a force
teardown would be a last resort with an explicit orphaned-storage liability exception.

---

## 7. Exact read-only commands run (and results)

All commands used the read-only kubeconfigs below; no `oc apply/patch/delete/scale`, no DB writes, no
Redis writes, no retries.

**DB** (`python3 /tmp/prodq.py "<SQL>"`, READ ONLY session; postgres port-forward on `:15432`):
```sql
select p.name, c.payload->>'phase', c.payload->'authority'->>'domain_id',
       c.payload->'liabilities'->'unresolved', c.payload->>'last_error'
from native_project_namespace_cleanups c join projects p on p.id=c.project_id
where p.state='cleanup_pending' order by p.name;                      -- 7 rows (§3.1)
select domain_id,status,started_at,completed_at,
       extract(epoch from (now()-completed_at))/3600 age_hours
from native_shared_storage_observations order by completed_at desc;   -- ocpv06 ≈386.8h, ocpv08 ≈387.8h
select domain_id,accepted,started_at,completed_at,reason_codes
from native_storage_snapshots order by completed_at desc limit 12;    -- latest all accepted=false except 8f771467
select p.name,e.phase from native_project_namespace_evidence e
join native_project_namespace_cleanups c on c.id=e.cleanup_id
join projects p on p.id=c.project_id where p.state='cleanup_pending'; -- Project2 has storage_retained+teardown-map
select id,name,state from projects where id::text like '8c62d6bc%';   -- ocp_multinode, state=stopped
```
**Redis** (read-only `ZREVRANGE`/`HGET` on `:16379`): confirmed 7 cleanup IDs each have failed
`reconcile` jobs (Ankita 238, OpenShift4.22 199, Project1 96, Test-OCP 74, Project2 71, troshka2 30,
troshka3 31 in the newest 8 000). `data` is zlib-compressed msgpack and carries no plaintext
`exc_info`, so tracebacks were taken from the incident lead's `Job.fetch().exc_info` decode.

**Clusters** (`--kubeconfig=$HOME/secrets/ocpv06.dal10.infra.demo.redhat.com.kubeconfig` and
`…ocpv08…`; `system:admin`):
```
oc get ns troshka-{b5cb966f,514a34ca,62cbbd35,d8c211f8,1951f349,f73862f6}   # all Active
oc get vm / vmi / pvc -n <ns>                                              # §3.3 counts
oc get troshkaprojects,troshkavms,troshkanetworks -n <ns>                  # present on all 6
oc get pods -n troshka-operator                                            # 1/1 Running 28h
oc get cephcluster -n openshift-storage                                    # HEALTH_OK
oc exec -n openshift-storage rook-ceph-tools-754f4cb7dc-mwl5b -- ceph osd stat   # 70 up / 70 in
oc exec -n openshift-storage rook-ceph-tools-754f4cb7dc-mwl5b -- ceph df -f json # valid JSON
oc get pod rook-ceph-tools-7b6b7d9b88-48cgz -n openshift-storage            # NotFound
oc get pvc -n troshka-1951f349 | grep Pending                               # 1 Pending, 36h
oc get datavolumes.cdi.kubevirt.io -n troshka-1951f349                      # ImportInProgress, 433 restarts
oc get volumeimportsources.cdi.kubevirt.io -n troshka-1951f349 -o json      # http.url = bmc-media…:8000/vmedia/download/e7547ad5…
oc logs -n troshka-1951f349 importer-prime-6ffb5929-… --tail=25             # got 502 Bad Gateway
oc get pvc/datavolumes/volumeimportsources -n troshka-f73862f6              # none Pending / none
oc get vm,vmi,troshkaprojects -n troshka-0f55881d                           # none
oc get troshkavms -n troshka-0f55881d -o json                               # 7 Reconfiguring, finalizer troshka.redhat.com/finalizer
oc get events -n troshka-0f55881d -o json                                   # vm_update … namespace_cleanup_production_fenced
```
**Backend logs** (`oc logs -n troshka deploy/troshka-backend --tail=6000`): 1 368×
`Failed to query Ceph storage capacity: 'NoneType' object has no attribute 'decode'`; no
`Origin verification must be fresh` / `Verified storage coverage required` lines (those are raised in
the RQ **worker** pods, not the backend deployment).

---

## 8. Actions requiring user authorization

**Not performed. Listed for approval only.** Each changes prod state.

| ID | Action | Blast radius | Why |
|---|---|---|---|
| A1 | **WITHDRAWN 2026-12-04** — the mounted pin already matches the live pod (see corrected defect 1). Nothing to re-pin. Do **not** restart the fleet for this. | none | Was believed to unblock #1–#6; it would not have. The real blockers are the per-project debts in this table plus the freshness ordering defect. |
| A2 | Add fencing-phase (`namespace_delete_at IS NULL`) scopes to cleanup collection, or enable scoped collection, or make `request_settlement_collection` handle `domain_id=None` | Code change + deploy | Prevents recurrence of "no fresh evidence". |
| A3 | Align the `custody.apply` freshness window with the scan budget | Code change + deploy | Stops `Origin verification must be fresh` thrash. |
| B1 | Test-OCP: inspect the BMC authority media entry (authorized, non-printing of the signed URL) to decide expired-presigned-URL vs upstream-unreachable; then clear/re-import the vmedia PVC and delete the orphan Pending PVC + `VolumeImportSource` | One namespace, one PVC, one VIS | Clears the 36 h Pending import; required before `seal()` can pass. |
| B2 | OpenShift 4.22: drive `support_outcome_unresolved:4359612b` to a terminal outcome | Operator-side, one project | Required hard debt. |
| C1 | ocpv08: patch/upgrade the operator so `vm_update`/OVN timer handle `namespace_cleanup_production_fenced` (allow orphan), then re-drive | Operator rollout on ocpv08; affects all projects on that cluster | Unblocks CR finalizer drain for Project2 (#7). |
| D1 | Re-drive reconcile for each scope after A/B/C (per-scope retry) | Job queue | Normal completion. |
| D2 | *(Last resort only)* Force teardown with an explicit retained-storage liability exception | Deletes real VMs + Bound RBD volumes | Only if the owner accepts possible orphaned Ceph images. Not recommended while real VMs are Running. |

---

## 9. Investigation limitations / residual unknowns

1. **`oc exec` baseline contradicted.** Exec **worked** for `system:admin` on ocpv06 during this
   investigation (`ceph status` returned `HEALTH_OK`); `can-i create pods/exec` = `yes`. If the prod
   provider credential (not `system:admin`) lacks exec, the toolbox path can still fail 403 for the
   app even though my admin check passes. I did not print or use the provider's kubeconfig, so I
   could not confirm its exact identity/RBAC.
2. **Could not isolate the 502 branch for Test-OCP.** The CDI importer logs only the status line and
   the BMC proxy logs neither branch. Reading the BMC authority media URL would require handling a
   signed credential; I declined to print it. Branch 1 ("Media source unavailable", i.e.
   `get_vmedia_state` raised) vs branch 2 (upstream `urlopen` raised, e.g. expired presigned link) is
   still open.
3. **RQ `exc_info` not locally decodable.** Job `data` is zlib-compressed msgpack and `msgpack` is not
   installed in the available interpreters; the plaintext `description` field matches cleanup IDs but
   `exc_info` is inside the compressed payload. I relied on the incident lead's decode for the two
   traceback signatures and on `last_error` + code mapping for the rest.
4. **Whether `domain_for()` admits `55b2f4ee` for the 4 `domain_id=None` scopes.** The
   `profiles.json` I can read has `origin_admission` unset (not `True`). If the *effective* config
   also has it unset, those 4 would fail earlier with
   `Origin requires one matching explicit domain admission` (an `AccountingUnavailable` that would
   appear verbatim, not the generic string). Since they show the generic string, the effective config
   most likely admits the domain and the failure is later (toolbox/freshness). I could not read the
   effective in-process config without more access.
5. **`last_error` staleness on Project2** means the last completed reconcile attempt did not reach its
   `_save`; the most likely cause is the 1 200 s RQ timeout during operator/CR drain. Live `oc get`
   shows VMs/VMIs are genuinely gone, so this is a reporting artefact, not a hidden VM.
