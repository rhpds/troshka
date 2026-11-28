# BMC mutation ownership and cleanup fencing

Status: implemented and validated in dev; production activation remains a separate release step.

## Implementation checkpoint

The executor, immutable request transport, Redfish routing, and opt-in deployment
wiring passed disposable-project validation in dev using source overlays.
They are not enabled in production; live findings below remain release gates.

- Requests bind the root, VM, namespace, and live emulator pod identities. Actor
  configuration is revalidated inside the root lock. Request annotations cannot
  authorize a mutation or substitute for retained execution evidence.
- Existing project timers discover pending requests using namespaced,
  server-filtered ConfigMap lists limited to 32 items. There is no cluster-wide
  ConfigMap watch. Response labels remove observed requests from the queue;
  durable command records remain the execution authority.
- Command-mode BMC roles allow workload reads and ConfigMap create/get only.
  Existing deployments retain their selected mode during topology reconciliation;
  a legacy role is rejected rather than silently replaced during command setup.
- Media deletion requires both exact direct VM ownership and retained creation
  identity. Known validation rejections release the registry only when all earlier
  writes returned. Uncertain writes retain debt.
- Media submit/cleanup is serialized in the emulator. Immutable encrypted requests
  retain source data across restarts and uncertain outcomes. Download eligibility
  also requires the current exact VM and import; deleted media is not revived.
  Redfish power, boot, and eject failures return errors.

- `bmc_command_authority.py` retains one active-command registry per target
  namespace **name** in the operator namespace. Separate command ConfigMaps retain
  completed outcomes as replay tombstones, without a lifetime command-count cap.
  The authority namespace UID is explicitly pinned. Unknown outcomes survive
  target namespace replacement and block commands and cleanup for the same name.
- `bmc_external_executor.py` joins the root lock, records dispatch before mutation,
  checks owner ancestry, and records returned identities before completing a
  command. Patch/delete requests retain target UID/resourceVersion preconditions.
  A conditional namespace reservation uses the snapshot checked for cancellation.
- `bmc_namespace_hold.py` retains namespace identity with the
  `troshka.redhat.com/bmc-command-retention` spec finalizer before media creation.
  Unknown calls retain that hold. Qualified namespace cleanup validates its fence,
  then the external drain state, before conditionally removing only this finalizer.
  Server-side dry runs accepted `/finalize`, rejected a stale resourceVersion,
  and left the namespace spec unchanged; this is transport verification, not a
  live BMC rollout or proof of operator service-account permissions.
- Origin media creation advances existing create epochs. Origin deletion checks
  the signed storage checkpoint before dispatch. Known pre-dispatch checkpoint
  rejections may be retained as rejected terminal commands only when every earlier
  write returned; replay preserves rejection. Unknown writes never become success.
- Namespace cleanup, origin drain, and managed stop check retained debt. Evidence
  reading remains active when new command admission is disabled. A retained
  namespace hold with missing authority configuration fails closed.

The original namespace-annotation journal remains a patch/delete-only foundation;
it cannot authorize creation. A second GET or VM ownerReference cannot atomically
bind a namespace-name POST to a namespace UID. External evidence and namespace
retention are both required by the new executor.

Per-command records remain bounded, with room reserved for returned results before
dispatch. Completed ConfigMaps are not automatically deleted or compacted. Future
archival must preserve replay tombstones. Do not delete retained authority records
or remove their pinned namespace as a cleanup shortcut. An empty or newly created
journal never closes historical BMC debt.

### Activation requirements

Release wiring must pin both the operator image and its `IMAGE_TAG` environment
setting to the selected named release. The latter selects newly generated BMC,
tools, DNS, gateway, and VNC images. Helper-only image changes must therefore
reconcile the operator environment, and the final fleet pass must retain the same
named tag. This synchronization preserves BMC command enablement and authority
pins; it does not migrate legacy producers.

A read-only fleet audit on November 28, 2026 found all seven production operators
ready with singleton Recreate deployments, but with `IMAGE_TAG=production` and
without command-mode enablement or authority namespace UID pins. Thirteen BMC
deployments remained legacy (eleven on ocpv06, one each on ocpv07 and ocpv08).
This is a dated snapshot, not activation or cleanup acceptance. The release-script
correction was tested locally; it was not applied to these operators during the
audit. New command-mode activation still requires the consolidated, verified BMC
image and protected authority configuration. Debug source mounts are deliberately
rejected by custody manifest validation and cannot substitute for that image.

The request handler and command-mode manifest shape have local regression coverage.
Before activation, verify the complete Redfish path in a disposable dev project,
including actual CDI proxy downloads, namespace cancellation, lost responses, and
operator/emulator restarts. Remove legacy direct VM/VMI/DV permissions only after
quiescence and previous writes are accounted for; role revocation alone does not
settle an already admitted write. No automatic legacy cutover is implemented.

Pin `BMC_COMMAND_AUTHORITY_NAMESPACE_UID` with `POD_NAMESPACE` in the operator
deployment. Retain these evidence-reader settings when disabling new commands;
`BMC_COMMANDS_ENABLED=false` is not permission to forget existing debt. Verify the
operator's ConfigMap write access in its own namespace and the new narrowly scoped
`namespaces/finalize` update permission before dev activation. Fleet rollout also
needs backend/operator qualification of the new source overlays and storage
inventory recognition of the new request/evidence resources.

Read-only checks on the dev cluster on 2026-11-27 confirmed the current operator
uses `Recreate` and its service account can create ConfigMaps in its namespace and
update `namespaces/finalize`. No workload or permission was changed by those checks.

The first dev source-overlay trial opened a cluster-wide ConfigMap watch through
Kopf and the operator was repeatedly OOM-killed. The overlay was rolled back,
the original operator returned with zero restarts, and the canary emulator was
scaled to zero. The failed request had no retained authority record or namespace
hold. Request discovery was changed to bounded project-local polling before the
next trial. Production was not changed by this trial.

The next trial exposed missing live `namespaces/finalize` permission. A real
service-account dry run returned HTTP 403; the earlier slash-form `can-i` query
had not tested the subresource as intended. A resource-name-restricted grant was
created for the second canary only. Explicit permission denials before any
workload dispatch now produce a retained rejection; unknown transport failures
still retain debt. The earlier unresolved canary record was not rewritten.

The second canary completed power-off, CDI media import, replay without VM/DV
resource-version changes, and eject with DV/PVC removal. Cancellation testing
then exposed that a minimal `/finalize` PUT discarded namespace metadata,
including the cancellation marker, allowing a subsequent boot command. Admission
was disabled and the canary emulator stopped. Finalize now preserves the full
observed metadata and spec, changes only `spec.finalizers`, and checks returned
annotations, labels, metadata finalizers, and owners. A real service-account
server dry run confirmed metadata preservation without changing the namespace.
The repeated live cancellation test passed: Redfish returned an error, the VM
resource version stayed unchanged, no command was admitted, the cancellation
marker and canary label survived, the ACK matched the marker, and the hold was
released. Eject removed the canary DV/PVCs, and recorded PV resources were absent.
This exercised a synthetic administrative cancellation marker, not the backend's
full custody/qualification workflow or physical storage accounting.

The earlier dev overlay was `bmc-command-hotfix-ecf038947643`; all 17 mounted source
hashes were verified. The operator image remains
`v2026.11.27-collector-maintenance-r12`. The complete local operator suite passed
2,282 tests. The earlier failed canary retains its unresolved authority record;
its emulator is scaled to zero. No production overlay, permission, or image was
changed. Guest Multus connectivity, restart during an active import, backend
qualification, and historical producer recovery remain activation gates.
The successful canary namespace and its resource-name-restricted ClusterRole and
binding were deleted after verification; completed authority records remain.
New admission is disabled again (`BMC_COMMANDS_ENABLED=false`) while the dev
overlay and pinned authority reader remain installed for continued validation.
Private deployment backups, runtime hashes, request outcomes, and canary evidence
are retained in `~/secrets/troshka-bmc-dev-hotfix-20261127/`.

### Restart recovery follow-up

A third disposable dev canary completed an import across an operator pod
replacement. Replacing the BMC pod during a second import exposed two failures:
the DataVolume still referenced the old pod IP, and the replacement BMC returned
404 for the token whose source URL existed only in process memory. The failed
import and retained command records were preserved. New admission remains off.

The local recovery implementation introduces a root-specific ClusterIP Service
and an immutable random media-key Secret. Internal bootstrap runs under the
external command executor and namespace hold. Completed bootstrap pins both
resource UIDs and the key fingerprint; unknown creates retain debt and are not
retried. A rejected or partial bootstrap requires investigation rather than
silently regenerating its resources. The Service selects the root UID on pod
labels without changing the Deployment's immutable selector.

The BMC receives the key through a specific Secret projection; its service account
does not gain Secret read permissions. Immutable insert requests contain an
authenticated encrypted source URL bound to namespace, root, VM, system, and
random token. Request names derive from that token, allowing replacement pods to
recover download data with their existing ConfigMap get permission. These data
are not mutation authority: all workload changes still require external retained
execution evidence. Encryption has no short TTL that would expire an active
import. A missing or replaced key fails startup; source-read failures return a
sanitized retryable HTTP error.

The fourth disposable dev canary passed the interrupted-transfer test with source
overlay `bmc-command-hotfix-dbd7444354ec` (18 verified operator files and three
verified BMC files; images unchanged). After an ordinary UID-conditional pod
deletion, the replacement had a different IP but served the original token with
HTTP 200. The old pod was absent before release of the gated source. CDI completed
the same DataVolume with its unchanged Service URL; retained bootstrap and insert
records were unchanged. A system-ID request to the public download route returned
404, preserving the random-token boundary.

Authenticated Redfish recovered the attached media state from Kubernetes after
the restart. Eject returned 204; the token then returned 404, no PVCs remained,
and the recorded PV resource was absent. This establishes resource removal, not
physical storage-accounting settlement. The local operator suite passed 2,325
tests. Full custody recognition, guest Multus connectivity, and historical
producer recovery remain fleet-activation gates. No production change or image
push is implied by this dev evidence.

The same canary's synthetic administrative cancellation marker was acknowledged;
a later boot request returned 502, the VM resource version stayed unchanged, and
the external authority retained only the completed bootstrap, insert, and eject
commands. Marker metadata survived hold release. This is still a transport and
fencing test, not backend custody qualification. Dev command admission was
disabled again, with the authority reader and source overlay retained.

The disposable scaffold then exposed a test-cleanup ordering mistake: namespace
GC removed its namespaced RoleBinding before Kopf could patch the final project
finalizer. The project deletion callback had completed, but its patch received
403. The backend's existing `_remove_own_crs` path avoids this by completing CRs
before namespace deletion; future canary cleanup must use that same order.
For this already-terminating canary only, workload absence, SCC membership
removal, exact root/namespace identities, and external authority drain were
rechecked and saved privately before UID/RV-conditional completion of the one
Troshka project finalizer. Kubernetes' namespace finalizer was not modified.

### Custody recognition follow-up

Local validation recognizes the recovery-enabled BMC Deployment with its exact
root-owned immutable key Secret, root-scoped Service, and immutable requests.
Cleanup grants require sealed custody identities and the matching sealed
Deployment. Key values stay out of custody receipts; the observed fingerprint
must match the Deployment pin. A replacement Secret with the same key still
fails its sealed UID check. Changed routing, owners, and identities fail closed.

The former actor pod need not remain alive. Request recognition requires the
original namespace/root scope, current exact VM UID and owner chain, bounded
allowlisted arguments, and matching system mapping. An exact canonical VM-name
system ID remains valid after domain UUID discovery; arbitrary aliases do not.
Response annotations never establish execution completion. External command
journal and drain requirements remain unchanged.

Only the root-derived media Service is added to the custody inventory index;
other Services remain under the existing managed support inventory. Backend and
operator images package the same helper directory. Verification passed 2,348
operator tests and 395 selected backend tests; 323 backend cases were skipped
because their PostgreSQL test configuration or locking requirements were absent.

These custody changes are included in the dev source overlay, not production.
Attached media DataVolumes still face the existing storage checks: support
recognition does not prove import completion, PVC/backend ownership,
snapshot/mount coverage, or storage settlement.

### Shared media creation evidence

Media eject now uses `bmc_media_evidence.verify_creation`, a read-only check
with an explicitly supplied authority reader. It verifies namespace, root, VM,
deterministic DataVolume name, exact owner and returned creation UID. The
retained command must be complete with every write returned; a complete label
cannot conceal an unresolved step. The authority namespace UID is rechecked.
Target-side response annotations cannot replace the external record.

This extraction does not enable attached-media custody or relax volume sources.
Backend qualification still needs an independently configured authority scope
and must join the existing PVC/PV/CSI binding and ancestry checks, including
their repeated observations. Import completion, mount and snapshot coverage,
quiescence and storage settlement remain separate requirements. These shared
helpers are included in the dev source overlay.
Verification passed all 2,360 operator tests, targeted Ruff checks and whitespace
checks. A separate code review found no correctness regression in the extraction.

## Attached-media storage qualification

`bmc_media_storage` qualifies only succeeded imports attached as `vmedia-cd` to
their recorded VM. It verifies retained creation evidence, the immutable insert
request and exact root-derived source URL, supported DV specification, exact
DV-to-PVC ownership, bound PVC and PV claim identity. It checks drained authority
before and after qualification. Both `dataVolume` and direct PVC mounts are
limited to that VM or its exact VMI/launcher ownership chain. Other import and
scratch resources remain subject to the existing restrictive storage checks.

Backend protected backend-config documents may supply `bmc_authorities`, with
one `{cluster_key, namespace, namespace_uid}` object per cluster. Omitted pins
leave attached media ineligible; environment variables and workload data are
not fallback authority. The reader checks the kube-system and authority namespace
UIDs on evidence reads. Configuration changes must preserve existing transport,
pool and snapshot pins.

This check runs within the existing repeated namespace verification and
PVC/PV/CSI binding and ancestry observations. It does not replace them or enable
snapshot adoption. Custody intent must be stopped, never running. Legacy
ownerless media remains blocked. Unit verification is not production activation
or proof that a legacy project is safe to delete.

### Live storage and conditional-delete validation

The November 28 dev canary verified completed media against actual CDI and PV
objects, including its running VMI and launcher Pod. CDI briefly retained its
prime PVC after rebinding the PV; verification correctly rejected that interval
and passed after the temporary claims disappeared.

Power-off exposed a controller race: setting the VM to Halted caused KubeVirt to
delete the VMI before the BMC's conditional delete. API audit evidence identified
the exact operator pod and a 409 resource-version rejection. The old transport
lost that distinction and left an unresolved record. A narrowly scoped
administrative reconciliation correlated the retained request digest, exact
operator pod, target UID and resource version with the API's positive
ResponseComplete 409 audit event. It recorded a rejected operation, never a
successful delete, and retained the original record and audit evidence. After
authority drain and successful eject, that disposable canary namespace and its
specific grants were retired. This does not authorize recovery of historical
operations that lack equivalent positive evidence.

The corrected transport recognizes only matching Kubernetes Status failures for
UID/RV-conditional DELETEEs. The executor retains that returned rejection and
never retries the write. A follow-up read may establish accepted removal only
when the instance is absent or the exact same UID and owners are deleting.
Replaced, unchanged or unreadable instances cannot establish success. This does
not prove shutdown completion; quiescence still requires resource disappearance.

The subsequent disposable Fedora guest returned HTTP 200 from
`192.168.100.51` to Redfish at `192.168.100.50:8000` on an OVN secondary
network. Both guest probes, their 30 GiB clone, CDI temporary claims, the canary
namespace and its specific cluster grants were retired after verification. The
temporary guest SSH keypair was removed; completed command records remain.

The dev application now runs the 20-file `bmc-custody-hotfix-51c8068999fc`
overlay alongside the existing cleanup overlay. Runtime hashes and imports were
verified on backend, lifecycle, collection, readiness and maintenance pods,
including after publication of the protected authority profile. This remains a
source-overlay validation, not a production image release. An account-owned
end-to-end project is still being validated; its first fixture had an invalid
NIC ID and entered normal undeploy cleanup before creating a VM. That attempt
completed namespace deletion and backend settlement through normal tracked
cleanup jobs, reached `finalized`, and returned the project to `draft` without
a retained error. The corrected fixture passed both topology parsers before
redeployment.

The selected backend regression suite completed against a disposable PostgreSQL
16 database: 748 passed, with five expected skips for SQLite variants of
PostgreSQL-only tests. The concurrency adoption fixture now completes the earlier
inventory CAS before placing both workers at the custody-verification barrier;
the product's stale-state rejection remains unchanged. The disposable test
database and its private credentials were removed after completion.

### Redeploy retirement gate found by end-to-end validation

Reusing the disposable project exposed a separate lifecycle gap: an empty
teardown map could finalize cleanup and release the project to draft without a
`map-storage-verified` receipt. The old enrolled root remained unretired, while
the next deployment could reuse the namespace name. The strict origin generation
check then correctly refused custody of the successor.

The follow-up fix keeps finalized-but-unverified roots on cleanup-priority
collection, sends them through the existing independent retirement verifier,
and blocks project reuse until that verifier records proof. It preserves the
namespace-replacement rejection. Focused PostgreSQL validation passed 184 tests;
broader cleanup regression checks passed 297 tests with 271 database-dependent
skips. The three-file `native-retirement-hotfix-ad83c917791f` overlay is verified
on every dev application workload, preserving the other overlays. The live
redeploy guard returned HTTP 409 while the predecessor was unretired, and one
tracked cleanup-priority retirement job started. Production is unchanged.

That live job also exercised the zero-image case: the RBD batch reader rejects
an empty selection. Retirement now omits that batch when no private images are
selected, preserving all surrounding provider identity and repeated namespace,
PV and snapshot-content checks. Regression coverage includes namespace
reappearance during otherwise empty retirement; it remains rejected.
The one-file `empty-retirement-hotfix-78867bc64d98` overlay was verified on all
dev workloads. The live collector then recorded `map-storage-verified` evidence
for the predecessor and cleared the pending retirement; only afterward was the
account-owned project redeployed. The unrelated running dev project remained
running throughout.

For the already-created disposable successor, independently reviewed recovery
verified its exact namespace/root, qualified cancellation ACK, closed producers,
drained BMC registry and complete empty storage inventory. A conditional
administrative evidence record sealed an empty teardown map for normal cleanup.
It did not publish custody, change the predecessor's retirement status, or force
finalizers. Predecessor retirement still requires actual post-absence verification.

### VM creation retry after delayed BMC bootstrap

The account-owned dev project also exposed a partial creation retry: the VM UID
was saved before BMC setup, but its name was saved afterward. A bootstrap delay
left only the UID; retry attempted recreation and the storage checkpoint safely
rejected deletion without allocation identity. Retry now verifies the retained
UID, exact owner references, name and absence of deletion before reusing that
VM. It carries the verified UID forward without a redundant read and saves the
name before BMC setup. Mismatches remain blocked.

The final operator suite passed 2,395 tests. The dev-only immutable overlay
`bmc-command-hotfix-dd2adef3b87b` changes only the VM handler relative to the
previous overlay; all 22 runtime hashes were verified. The live retry retained
VM UID `bd5cbc38-ef60-4fb3-a25b-36bb14bae2ae`, reached Stopped, created the BMC
deployment, and the application project reached active. This establishes retry
recovery, not completion of media custody and retirement acceptance.

The account-owned project then completed an actual CDI media import with the
exact VM attachment and drained external command authority. Normal undeploy
correctly rejected the temporary BMC debug mounts; the disposable BMC was
scaled to zero and those mounts removed before continuing custody validation.
Its early ownership/mount preflight exposed a missing integration: it called
`verify_mounts` without the qualified media mapping. That path now calls the
same read-only `bmc_media_storage.qualify` verifier used by managed storage
checks. The generic DataVolume restriction remains intact. Backend regression
checks passed 178 tests with 178 database-dependent skips. The dev application
overlay `bmc-custody-hotfix-697d6c2b740b` changed only that backend module and
preserved the other 19 files; all 20 runtime hashes were verified on six pods.

Normal undeploy then retained the media's exact PVC/PV/Ceph image binding in
origin receipt `22b1c0da-d3cc-48fd-bcfd-0b23f008f989`, obtained the operator's
cancellation ACK, and removed VM, DV, PVC, project CRs and namespace without
forced finalizers. Cleanup `17b398be-e0b5-4727-8334-a9f4894fdd5b` finalized with
`map-storage-verified` evidence `cfb716f8-d19f-4a5d-ab68-92724625575c` and zero
pending retirements. The project returned to draft. This completes the
account-owned media-retention/cleanup/retirement canary, with its debug overlay
removed before custody verification. New command-mode enrollment was disabled
again in dev; retained authority records remain active evidence. Production
was not changed. A subsequent shared collection attempt reported incomplete
shared-cache discovery: the collector service account lacked PVC list access
in both pinned cache namespaces. Their live UIDs matched the protected pins.
The existing read-only collector role was bound in those two namespaces after
its rules were compared with the repository manifest; no role rules changed.
The explicit collector-access-plan renderer already includes pinned cache
namespaces. The subsequent tracked shared collection completed successfully at
2026-11-28 05:05:08 UTC and persisted a complete shared-storage observation.
Dev Argo remained Synced/Healthy; the unrelated project remained Running.

### Final consolidation recovery review

Review found a crash window after a command result was durably completed but
before its active registry entry was cleared. The request could already be
marked observed, preventing ordinary polling from revisiting it. The operator
now reconciles completed registry entries before command polling and in cleanup
drain checks, including when command admission is disabled. Release revalidates
that every step returned and conditionally patches the matching registry UID and
resource version. Incomplete records remain blocked; backend readers remain
read-only. Failure injection covers loss of the completion response and failure
before registry release, with no replay of the VM operation.

A separate media-read correction validates the retained VM name/UID instead of
its historical Redfish alias, preserving the exact DataVolume-name check. Tests
allow discovery to change a name alias to a UUID while rejecting a replacement
VM. The full operator suite passed 2,401 tests; backend authority tests passed six.

Dev overlay `bmc-command-hotfix-377a7af505ef` updates the three registry recovery
modules and preserves the other 19. Rollout and all 22 runtime hashes passed;
the image is unchanged and new command admission remains disabled. This verifies
source delivery, not a live failure-injection exercise. The BMC media alias fix
was subsequently verified on the account-owned disposable project. With immutable
BMC overlay `bmc-source-cf15e7c0d992`, InsertMedia through the VM-name alias returned
204 and CDI imported successfully. After switching discovery to the same VM's UID
and replacing the BMC pod, Redfish returned 200 with `Inserted: true`; all three
BMC runtime hashes matched. The initial exec transport encountered a TLS handshake
failure; inspection found no admitted request or DataVolume before the successful
submission. Debug mounts and the test source were removed before normal undeploy.
Cleanup `c20df768-2571-4060-9e94-210c4ca3b6ab` subsequently finalized and the project
returned to draft. The VM, DataVolume, PVC, original PV and namespace were absent;
collector evidence `08a1e2dd-77b2-431e-93a5-70e1aa50b1a3` recorded
`map-storage-verified` with zero pending retirements. No finalizers were forced.
Command admission was disabled again after the test, retaining the authority
namespace pin. All 22 operator runtime hashes were verified after that rollout;
the operator was Ready with zero restarts and the unrelated dev project remained
Running.

Production authority configuration was prepared privately from independent live
cluster and operator namespace UID reads for all seven enrolled profiles. All
seven configurations passed the backend schema validator; collector credentials
and other configuration were preserved. ConfigMap `troshka-bmc-authority-d372d160f164`
is a prepared artifact only, not a published resource. Revalidate live identities
and Application/ConfigMap versions before applying. Production BMC activation and
image publication have not occurred.

### Production retirement guard hotpatch

The four backend retirement modules were promoted separately from BMC command
activation using immutable overlay `native-retirement-hotfix-07d30266c706`.
Fresh targeted regression checks passed 76 tests with 44 database-dependent
skips. The production preview found no finalized roots awaiting retirement.
After a bounded, owned RQ pause, all 103 workers were observed suspended and all
started-job registries were empty before rollout. In-flight cleanup jobs were
allowed to return; queued deliveries were preserved.

The rollout verified all four source hashes and imports across 105 application
pods, unchanged image references, and registration of 103 replacement workers.
Argo subsequently reported Synced/Healthy. The pause was conditionally released;
workers resumed with 100 idle and three busy, with no queued backlog at that
observation. Production's three historical cleanup roots remained fenced, and
no new BMC command-mode activation or image push occurred.

## Problem and boundary

The BMC process currently patches VMs, deletes VMIs, and creates/deletes CDI
DataVolumes directly. Namespace cleanup joins the operator's per-project lock,
but this lock does not include BMC HTTP threads. Checking a namespace marker once,
restarting a pod, expiring a lease, or revoking RBAC does not prove that a remote
write admitted earlier has finished.

The independently tested first change attaches newly created virtual-media DVs
to the exact VM UID and makes attachment conditional on the same VM UID and
resourceVersion. This does not fence BMC, repair legacy ownerless DVs, or make
existing name-addressed eject/removal safe.

## Selected approach: durable operator commands

Move mutations behind the operator's existing per-project serialization and
namespace cancellation boundary. Keep Redfish reads and media-download proxying
in the BMC service. A separate process-local acknowledgement protocol would need
an additional distributed fencing system; an expiring Lease cannot safely clear
an unknown remote write. Reusing operator admission avoids a second authority.

Commands use immutable, namespace-local request objects with unique IDs, exact
namespace/root/VM UIDs, an allowlisted operation and bounded arguments. A
ConfigMap request transport is sufficient; it must not grant BMC permission to
patch project topology, operator status, namespace fences, or command outcomes.
The operator validates the request's ownership and identity against the current
managed project before admission. It constructs resource names and proxy URLs
from verified identities rather than accepting arbitrary Kubernetes requests.

Operator-owned durable evidence records admission, each remote dispatch, exact
returned resource identities, and completion. Request objects supplied by BMC
cannot themselves attest completion. Commands are idempotent by immutable request
UID and digest; changed payloads or conflicting outcomes fail closed.

For each command, acquire the same root lock as namespace cleanup, reread the
namespace marker and root identity, then admit only while open. Serialize media
replacement, boot changes and power operations through that path. Capture and
check UID/resourceVersion at every destructive boundary. Track the created DV
UID and the corresponding PVC binding, not just a reusable volume name.

Cancellation closes admission. Previously admitted operations must reach an
observed terminal outcome or remain explicit producer debt. A client timeout,
lost connection, process crash, or missing callback is not completion. Cleanup
acknowledgement covers the retained command set and operator incarnation; it is
published only after outstanding work is drained or conclusively reconciled.
After cancellation, reconciliation may observe and account for admitted work;
it must not create replacement infrastructure.

## Transition and legacy projects

Qualify both the operator command handler and BMC command client, including exact
source-overlay identities when using hotpatches. Verify the new path on dev
before granting it authority in production. Preserve existing overlays.

Reduce BMC RBAC from direct VM/VMI/DV mutations to the command transport only
after the new path is verified. The transition must retain the identities and
outcomes of historical direct requests. A newly started command client with an
empty journal cannot certify an older process's history.

Innovation's five ownerless media DVs stay blocked until this historical producer
boundary is proven. Subsequent cleanup recognition must require exact managed VM
attachment, DV and PVC UIDs, succeeded import, supported source/spec shape,
PV/CSI/backend identity, ownership ancestry, snapshots, and mount coverage. It is
cleanup-only evidence and must never authorize starting a VM. Do not rewrite
ownerReferences to manufacture that evidence.

The two ambiguous installer execs are independent of BMC. They need containment
or reconciliation of the original pod and possible same-name successor, because
exec dispatch is name-addressed. Original-pod absence alone does not close that
debt. No failed/unknown operation is changed to successful for convenience.

### Recovery evidence checked on November 27, 2026

OpenShift pattern test and FC_24Nov each retain an installer exec with local exit
but no returned result. Each has one recorded original pod creation; original-pod
absence and closed exec evidence do not establish the absence of an unrecorded
same-name successor. Both writer records use `native-joined-child-v1` and have
no execution timestamp. These observations are insufficient to clear either debt.

The first control-plane API server's local audit directory contains a rolling
set of ten approximately 200 MiB archives plus the current log. File timestamps
alone do not prove event coverage. An audit-based recovery needs a trustworthy
execution interval and complete records across all API servers, including any
external archive; a negative search of the current local logs is insufficient.

## Acceptance tests

- A command admitted before cancellation blocks ACK until its actual write returns.
- A command arriving after cancellation performs no VM, VMI, DV or PVC mutation.
- Cancellation races at every dispatch boundary leave a durable, reconcilable result.
- Operator/BMC restart with an unknown operation preserves debt; timeout and lease
  expiry never erase it.
- Command replay is idempotent; replacement request/root/namespace/VM/DV/PVC UIDs
  are rejected, including replacement after the last GET.
- Legacy and command producers cannot overlap an unverified transition.
- All Redfish mutation paths use command admission; no direct mutation permission
  remains after transition.
- Media ownership and retirement proofs include the DV/PVC/backend graph and
  preserve shared storage. Runtime health is not substituted for storage proof.
- Hotpatch rollout preserves job tracking and verifies file hashes, permissions,
  command progress and cleanup ACK behavior in dev before production.

The final consolidated image release removes overlays only after it contains the
verified implementation. It does not automatically clear unresolved legacy facts.
