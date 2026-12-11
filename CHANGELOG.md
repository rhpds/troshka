# Changelog

User-visible changes are recorded here in monthly sections, newest first, with
related work grouped by feature area. Update the current month's section in the
same commit as the implementation, consolidating related entries instead of
listing every commit. There is no separate Unreleased section. Release tags
identify builds; monthly notes describe development and do not confirm deployment.

The historical backfill below groups all development from June 4 through
November 14, 2026 into monthly summaries, including the newest releases.
These summaries describe work recorded in Git, not deployment verification or
an exhaustive list of every fix. Exact release tags and all 3,053 historical
commits are preserved in the [historical index](docs/dev/changelog-history.md).

## December 2026 — Registry move and ocpvirt TPM boot fix

- Release verification now fails when `OAuthClient/troshka.secret` differs from
  `Secret/troshka-oauth-proxy`, so a bad sync is caught by the pipeline instead
  of the login page. The infra01 override pins the oauth-proxy image by digest,
  and the Argo Namespace rule ignores `/spec` (Kubernetes adds its own
  finalizer), which stops the Namespace showing `OutOfSync` and re-triggering
  self-heal.
- Production SSO logins failed again with `unauthorized_client` on
  `/oauth/token`. An Argo self-heal sync re-rolled the oauth-proxy
  `client-secret` and then failed to update `OAuthClient/troshka`
  (`metadata.resourceVersion: Invalid value: 0x0`), so the mounted secret and
  the OAuth client disagreed. The client secret is now rendered from
  `auth.oauthClientSecret` and `auth.oauthCookieSecret`, which keeps the proxy
  Secret and the OAuthClient identical on every render, and the OAuthClient
  uses `Replace=true`, the only apply path OpenShift accepts for it. The
  bootstrap allowlist permits those two identity values while still rejecting
  every other credential in Application values. Prior attempts that did not
  work (`lookup()`, `resource-policy: keep`, ignored Secret data, server-side
  apply, consent-free service-account clients) are recorded in
  `docs/dev/argocd-bootstrap.md`.
- OpenShift agent installs no longer fail at the boot-from-ISO step when the
  operator holds a destructive change. The ops-pod boot override now waits on
  its own long timeout with bounded retries and fails only the affected BMC
  instead of aborting the whole multi-node loop (which previously killed the
  agent ISO server after the first node and left the rest unbooted). Removing
  an ephemeral `VirtualMachineInstance` no longer requires a signed origin
  checkpoint, so boot-order and power commands cannot wedge on a VMI identity
  that KubeVirt has already replaced. The install monitor now schedules the
  origin-checkpoint observer while an install runs, and boot/media failures
  report a specific reason instead of the generic "Installer reported an
  error".
- Virtual-media and power commands no longer poison a project's origin
  checkpoints. The BMC pod records each immutable `bmc-command-*` ConfigMap with
  a single `TroshkaProject` owner that omits the controller flag, and the
  ownership walk rejected that shape (`managed_ownership_unverified`). After the
  first InsertMedia, every later checkpoint ack in that namespace was refused,
  so media eject held forever with `origin_checkpoint_pending` and the affected
  VMs stayed `Reconfiguring`. The exact command-record shape (immutable,
  request label, one command key, owning root) is now accepted as retained
  custody for both cleanup admission and the inventory walk.
- Stopping a project now stands its OpenShift monitors down. A stopped project
  is no longer re-attached by the install-monitor resume scan, and the
  install-log, bastion-SSH and `oc` health loops re-check project state each
  iteration, so a powered-off cluster is not polled (and can no longer emit
  error or timeout status) until the project is started again. An interrupted
  install is left at "monitoring" and self-heals on the next start; stopping
  does not cancel or destroy the ops pod.
- Hand-run OCP installs are now a first-class mode. Setting
  `install_via: manual` (wizard: "Manual (hand-run)") tells Troshka that the
  operator is driving the install: the deploy no longer arms an install monitor,
  the resume scan clears stale `monitoring`/`error` state instead of
  re-attaching, and the cluster log panel shows a neutral MANUAL badge with no
  progress ladder, no restart button and no "No install log yet" error. `pod`
  and `bastion` installs keep their monitored progress, and `bastion` remains
  fully automatic. Previously a healthy hand-built cluster was flipped to
  `ocp_status=error` once the monitor found nothing to poll.
- The manual OCP install method of procedure is now published in the product.
  *Getting Started → Guides & Runbooks → Deploy OCP by Hand (Manual Mode)*
  renders the versioned guide (`public/guides/ocp-manual-install.md`) in-app,
  with a download link for offline use. The guide now spells out which
  reachability check belongs to whom: Redfish and ISO-server checks run on the
  bastion (the only VM with a leg on the BMC network), while the BMC-fetches-ISO
  check needs management-cluster access and is therefore an operator check —
  project users get the same answer from the `InsertMedia` result (204 vs a CDI
  502). It also records that nodes are RHCOS with no password, so a node shell
  needs the `sshKey` you installed and is never the right place for that check.
  Two earlier corrections stand: the boot-from-ISO path depends on a blank disk
  rather than on the Redfish `Cd` override, and the install method is fixed at
  project creation — there is no UI control to convert an existing project.
- Operators can now adopt one unassigned owner's existing work into their
  employer organization without deleting or redeploying projects. The new
  `scripts/adopt_unassigned_work.py` dry-runs an inventory digest, requires a
  writer fence and explicit reason, stamps only absent metering attribution
  (splitting at the fresh accounting start), moves live ledger rows and records
  an audit entry. Conflicting attribution, in-flight work and owner documents
  are left untouched; see `docs/dev/unassigned-work-adoption.md`.
- Native cleanup re-observes the live namespace when retained custody has stale
  pending PVC claims, so ephemeral vmedia CD-ROM claim lifecycles no longer block
  teardown forever. Adoption refuses live native-origin projects whose immutable
  intent records a different organization; finalize those projects first.
- Project teardown now accepts a collector snapshot scoped to the project root
  as storage coverage when the enrollment custody receipt cannot account for a
  claim recreated later (a VM restart recreates its persistent-state PVC under
  a new UID). The snapshot already carries each claim's resolved Ceph image id,
  so teardown proceeds with real identities instead of a name-only target, and
  the superseded claim's image stays an explicit absence obligation rather than
  being orphaned in Ceph. Coverage still fails closed when any live claim is
  missing from the snapshot.
- Organization assignment now reports the actual accounting reason a transfer is
  blocked (for example, a user with live resources but no organization requires
  baseline reconciliation) and points to operator adoption of the existing work
  or stopping/deleting the projects before the move. The user and group
  administration screens no longer reuse the deploy-oriented "new growth is
  blocked" message or the generic "Request failed (503)" text for membership
  changes.
- Container images now publish to `quay.io/rhpds/troshka-*` instead of
  `quay.io/redhat-gpte/troshka-*`. CI build/promote, Helm/Compose/Kustomize
  values, Ansible inventory, Argo CD image lists, release tooling, and runtime
  image defaults all point at the new org; `app_update.repo` defaults to
  `rhpds`. The operator and stored initialization evidence still recognize
  `quay.io/redhat-gpte/troshka-*` so workloads created before the move remain
  inside the fail-closed custody gates (same component and tag; no new
  privileges) and old evidence re-validates. Images must exist in the new org
  before flipping a running cluster; see `docs/dev/deployment.md`.
- Project VMs: troshkad now passes `--tpm none` to `virt-install` unless a TPM
  is explicitly requested. Recent `virt-install` releases auto-add a `tpm-crb`
  device to UEFI guests; on hosts whose swtpm SELinux policy is missing or
  incompatible, libvirt then refuses to boot the domain with
  `cannot execute binary /usr/bin/swtpm: Permission denied`. TPM remains
  opt-in via `tpmEnabled`. Existing VM definitions are unchanged; only VMs
  created or recreated after this release are affected. Scope is troshkad-managed
  hosts (AWS, ocpvirt, and other troshkad providers); the kubevirt-native
  operator path is unaffected.
- Per-project storage collection no longer expands every other project's
  retired snapshot images into its image walk, so a small teardown is not
  billed for the whole domain's storage history. Cross-project unresolved
  producers are still observed during a cleanup, because dropping them would
  let one project's teardown delete an image another project's snapshot
  still depends on.
- Native teardown no longer turns a busy row lock into a 9-17 minute tick.
  Each step waits at most five seconds for the cleanup row, releases it
  before provider I/O, and reports a lock timeout as transient contention
  so it retries in a minute without consuming backoff. Previously a session
  that held the row across cluster calls stalled every other tick for that
  project, and the stalled tick then failed on its storage gate. Settlement
  and project release now commit the row before their namespace and PV
  reads, and the release-then-orphan-reclaim chain still runs in one tick.
- Detached virtual-media no longer blocks a teardown. When a VM no longer
  references its vmedia DataVolume and no BMC command is in flight, the
  attachment is treated as detached instead of "changed"; the DataVolume's
  PVC remains a storage binding, so the image is still absence-proven and
  reclaimed rather than orphaned. A volume that still references the
  DataVolume in any other shape remains a hard, non-transient failure.
- A per-project teardown verifies only its own enrollment root and the
  shared cache roots. It no longer re-verifies every sibling project, so a
  sibling in teardown can neither block this delete nor make a tick scale
  with the size of the domain.
- A pod-exec support outcome whose pod is verified and already closed no
  longer blocks teardown forever on a missing transport result. The exec is
  bound to the pod/namespace lifetime instead. Execs with no local exit or
  with an unknown transport and an open pod still block, exactly as before.
- A retained `unresolved_pvc:` debt for a claim that no longer exists is
  dropped when the live namespace is re-observed, symmetric with the
  existing stale `pending_pvc` handling. A debt for a claim that is still
  present continues to block.
- Every "waiting" tick now commits before it returns, and the global
  custody publication lock is bounded like the cleanup row. An open
  transaction at a tick boundary used to pin the cleanup row (and the
  reporting-target row) for the whole backoff window, serializing all
  projects behind one tick.
- Support obligations are re-derived from the ops ledger on every tick,
  even when the immutable inventory evidence already exists, so a closed
  exec or a vanished support target cannot leave a stale blocking debt.
- Single-cleanup storage-scope lookups now filter in SQL instead of loading
  and digesting the entire retained cleanup history. That lookup is on the
  collector fleet-preflight and settled-key path and had grown to tens of
  seconds as history accumulated.
- Project deletes are independent again. Every enrolled tick used to take the
  single reporting-target row and its domain row `FOR UPDATE`, so one
  project's teardown serialized every other project on the domain. Cleanup
  now relies on its own row lock, the project fence, and the predecessor
  re-check, and retries transiently if enrollment authority moved. The quota
  fence likewise locks only the project being torn down and re-checks the
  retained owner/organization identity, instead of locking the owner and
  every organization row shared by all of that owner's projects.
- The cleanup dispatcher now enqueues reconcile ticks before collection
  enumeration and degrades instead of aborting when one scope's retained
  evidence no longer matches. Previously a single inconsistent scope
  crashed the dispatcher iteration before any tick was dispatched, so no
  project could progress.
- A live-resealed teardown map is no longer treated as a predecessor change.
  The cleanup authority identity still must match, but liabilities that were
  legitimately recomputed from the live namespace are logged and used
  instead of raising and dropping that project's storage scope.
- A cleanup that loses a storage `resourceVersion` precondition now reports
  the HTTP status and retries as transient contention. The origin inventory
  client collapsed every non-2xx into "API unavailable", so a 409 raised
  while deleting a project's own CRs read as a cluster outage and consumed
  the exponential retry budget instead of re-listing on the next tick.
- The operator preflight no longer demands SCC membership for helper service
  accounts in a draining namespace (terminating, or with no TroshkaProject),
  so a project mid-teardown cannot block an unrelated operator rollout. An
  unreadable namespace state still fails closed and checks the SCC.
- A deploy failure now rolls back before recording the error, so an aborted
  transaction (for example a worker DB-pool timeout) can no longer replace
  the real cause with `InFailedSqlTransaction` in the project's error state.
- Deleting several projects at once no longer fails silently with a 500.
  Concurrent deletes owned by the same user take shared metering/owner
  locks in different orders, so Postgres can pick one as the deadlock
  victim; the cleanup request now rolls back and retries on 40P01/40001
  instead of returning an error and leaving the project untouched.
- A teardown map carrying a stale live `unresolved_pvc` debt now re-reads the
  current custody receipt instead of blocking forever, but only when that
  receipt covers every claim the namespace still has. An enrolment-time or
  partial receipt still cannot authorise deletion.
- Operator dispatch pauses now use a dedicated `native:quiesce:` key space
  and are checked explicitly by the cleanup and collection dispatchers, so a
  pause can no longer be mistaken for (or silently extend) normal backoff.
- A release no longer waits for a running OpenShift install monitor. Install
  monitors are idempotent and re-attached on deploy-worker startup, so the
  idle gate ignores them (and reports what, if anything, is still blocking);
  cleanup ticks, collections and every other job still block promotion.
- Workload runs launch their runner pod again on native-origin KubeVirt
  projects. The runner is an ephemeral Pod + config Secret with its own
  per-run lifecycle, so it is created through the cleanup writer guard
  instead of the project's single native support pair. Since the native
  custody gate landed, every such run failed immediately with "Native
  support body scope unavailable"; the validation message now also names
  the rejected object.
- Deleting a project now cancels its active workload runs first. Their runner
  pod dies with the namespace, so a run left running used to finalize as an
  error on a pod that no longer existed; it now records `cancelled` with the
  log tail it had collected, and the runner pod is removed explicitly.

## November 2026 — Groups, quotas, and native storage accounting

- Native project cleanup remains available after collector configuration updates
  when the protected target and enrollment still match. In-flight custody
  publication keeps its exact configuration check; invalid retained cleanup
  authority returns an accounting denial instead of an internal server error.
  Slow local authority validation no longer exhausts the next remote cleanup
  phase's time budget; fresh observations recheck cleanup acknowledgements and
  resource identities before publishing markers or deleting resources.
  Interrupted operator executions now recover automatically after verified
  container termination or complete node-runtime observations. Cleanup retains
  the evidence before releasing the matching hold; live or uncertain executions
  remain protected across operator replacements.
  Runtime recovery binds new executions to their original node UID, so removing
  an unreachable node from the cluster cannot falsely establish termination.

- BMC recovery clears interrupted registry releases only for fully completed
  command records, including during cancellation and with new commands disabled.
  Retained media follows the exact VM UID across Redfish discovery alias changes;
  replacement VMs and unresolved writes remain blocked.
  Collectors receive read-only access to retained BMC authority records; explicit
  provisioning validates the pinned authority namespace before granting access.

- Release tooling pins the operator's generated BMC and helper image references
  to the selected release tag, preserving BMC mode and retained authority pins.

- VM creation retries retain the created VM identity before BMC setup and resume
  an exact UID-and-owner match, avoiding unnecessary recreation when BMC bootstrap
  is delayed.
  Cleanup's early mount verification also checks completed BMC media authority
  before accepting its exact VM attachment, matching the later storage verifier.

- Native storage checkpoints: a separate `nativeCollection.runtimeEnabled`
  setting supplies protected verification files to application processes while
  scheduled collection remains disabled, preventing VM changes from waiting
  indefinitely for acknowledgements because those files are missing.
  Cleanup storage verification tolerates the network resume handler's fenced
  retry schedule while preserving exact ownership, storage, and outcome checks.
  Retired-map receipts validate their own cleanup scope without recursively
  resolving unrelated active projects through enrollment validation.
  Finalized cleanup roots without independent storage retirement remain on the
  cleanup collection queue, even when routine collection is disabled. Redeploy
  waits for that proof instead of reusing a namespace before its previous
  enrolled identity has retired.
  Empty-image retirement skips an invalid empty backend query while retaining
  namespace, PV, snapshot-content and backend-identity verification.
  Legacy BMC cleanup recognizes the exact VM-name system IDs created before
  domain UUID discovery, retaining strict VM, IP, and workload shape checks.
  New BMC virtual-media imports record the exact VM owner UID and attach only
  while that VM's UID and resource version still match. This identity protection
  does not clear legacy media or replace producer fencing during cleanup.
  Opt-in BMC command execution retains outcomes outside project namespaces,
  preserves namespace identity during uncertain writes, and keeps signed storage
  checks on media removal. Cleanup checks reject unresolved command debt;
  Immutable requests bind the exact project, VM, namespace, and emulator pod;
  command-mode emulators receive request creation and read permissions instead of
  direct VM and disk writes. Restart recovery adds root-scoped media Services and
  retained encryption-key identities, with encrypted source requests recoverable
  by replacement BMC pods; this path remains under dev validation.
  Cleanup custody recognizes these media support objects and immutable requests
  only with matching sealed identities and exact key, routing, and VM scope;
  storage and unresolved-command checks remain required.
  Media removal shares a read-only creation-evidence check that rejects replaced
  identities and completed records containing unresolved writes; this evidence
  alone does not qualify attached media for storage cleanup.
  Attached-media custody additionally checks completed imports, exact claim/PV
  relationships, retained insert requests and sources, and VM-owned mounts.
  Direct PVC mounts enforce the same owner checks. Backend evidence readers use
  explicit cluster and authority-namespace pins from protected configuration;
  this cleanup-only path does not authorize VM resume.
  Verified conditional VMI-delete conflicts are retained as rejected operations
  rather than unknown writes, allowing the command lock to release without
  retrying a mutation. Power operations tolerate an exact VMI already being
  deleted by KubeVirt; shutdown completion still requires its disappearance.
  Failed commands return Redfish errors, and uncertain
  media requests retain their download sources. Request discovery uses bounded,
  server-filtered project-local polling. Namespace finalizer updates preserve
  cancellation markers and other namespace metadata. Existing deployments retain their
  transport until an explicit permission cutover; activation is not deployed yet.
  Legacy installer cleanup also recognizes topology-bound recert credential
  files left after installer pod removal, retaining exact Secret identity checks.
  VM drain, CR drain, final namespace deletion, and project release use separate bounded
  observation phases, rechecking the fence and resource absence after slower
  retention and earlier drain work.
  Full releases require collector enrollment and transport coverage for every
  configured native host; storage accounting scans remain separately opt-in.
  Cancelled deployments can retain cleanup-only storage custody without becoming
  eligible to run; missing claims, ownership changes, and producer fences still
  block teardown. Released delete and undeploy requests verify immutable storage
  identities on the collector worker before finalizing. Name-only orphan targets
  remain pending instead of treating image IDs as names or claiming reclamation
  from incomplete reads.
  Cleanup retries use one bounded execution lease per request, preventing
  overlapping retention attempts. Fenced VM create/update retry counters and
  schedules no longer invalidate otherwise unchanged storage observations.
  Initial cleanup inventory checks retain newly observed storage and interrupted
  producer debts even when earlier custody is complete. Recovered custody waits
  for acknowledgement of its updated authority before deletion. Unfinished
  legacy cleanups retain their allocation generation even after measured usage
  reaches zero, until verified settlement releases it.
  An explicit map-retirement recovery can independently verify already released
  projects, preserve shared images, and retain absence receipts without inventing
  collector settlement reports or deleting provider resources.
  Ownership verification uses the configured provider's read-only interface
  after matching its cluster identity to the storage collector and protected
  pins, so checkpoint checks do not require broader collector permissions.
  Checkpoint verification has its own bounded timeout, independent of routine
  collection, to allow repeated CSI and clone-ancestry checks to finish.
  VM reconfiguration retries tolerate an already removed VM while still proving
  its VMI has terminated before recreating it with retained disks.
  Ceph connection timeouts apply only to Ceph CLI calls, leaving RADOS journal
  and directory reads free of unsupported global options.
  Collector fleet checks detect expired and near-expiry credentials, failed live
  access, and missing or replaced toolbox pods. Opt-in cluster operators renew
  dedicated credentials and verify toolbox replacements against approved
  Deployment identities before updating exact-name permissions. A separate
  central publisher updates Argo configuration using verified operator outputs.
  Updates preserve rollback evidence, defer around active jobs,
  verify every consuming deployment, and hold partial attempts for review.
  Full releases also verify the enabled maintenance publisher's image digest
  and rollout alongside the application workers, pin the same named release on
  dev before production, and reinstall prerequisites when the operator changes.
  Publisher access to its named Argo Application is installed by the release
  workflow, keeping application charts within their permitted namespaces.
  Release pins also update Image Updater references so its reconciliation cannot
  restore a previous release over the selected images.
  Abandoned pod-based OpenShift installs can also be cancelled while their
  project is stopped, preserving VM disks and completed-cluster safeguards.

- Project troubleshooting assistant: opt-in MaaS-backed guidance with explicit
  expiring project consent, separately approved guest checks, scoped diagnostic
  evidence, cancellation and private history. Networking, installation and
  cleanup checks explain observed blockers without executing repairs. Responses
  render formatted headings, lists, tables and code while blocking raw HTML and
  model-provided links or images. An animated spinner and live status make active
  requests visible while answers are being prepared. Disabled
  by default; requires a dedicated MaaS credential and dev acceptance before use.

- Origin map-seal deletes no longer hang at `vm_delete_requested` with
  `Cleanup CR finalizer registration proof unavailable`: teardown always
  retains CR/PVC inventory (including `domain_id=null` soft-seal) before drain
  so orphan completion can prove `troshka.redhat.com/finalizer`. Metering also
  treats `cleanup_pending` / `deleting` like stop — topology disks no longer
  reopen intervals after delete freeze.

- Job Queue surfaces stuck `cleanup_pending` / `deleting` projects in a Failed
  Deletes panel (with delete/cleanup RQ failures sorted first). Admin nav shows
  a red warning on Job Queue while any failed deletes remain.

- Prod SSO login 500 on `/oauth/callback`: Argo re-rolled oauth-proxy Secret
  `stringData` while `OAuthClient/troshka.secret` stayed ignored
  (`unauthorized_client`). Aligned live secrets, kept static `OAuthClient`
  with `grantMethod: auto` (skips Allow), and Argo ignoreDifferences now cover
  Secret `/stringData` as well as `/data` so sync cannot desync them again.

- Deploy hardening after the `v2026.11.21-032001` SCC/Argo hang incident: apply
  SCCs via `scripts/apply_scc.py` (preserves live `users`); `deploy_release`
  fail-fasts when project-pod SAs are missing from required SCCs; operator
  re-ensures network SCC membership on resume/timer; Argo verify deletes known
  `troshka-group-reader` orphans and fails with an OutOfSync list instead of a
  10-minute wait; `deploy-full` tees to `/tmp/troshka-deploy-full-<tag>.log`
  without masking exit codes.

- User access is database-only: OpenShift group lookup no longer gates login or
  roles. Admin → Users can set optional `access_starts_at` / `access_ends_at`;
  outside the window, sign-in and deploy/start/redeploy of owned projects are
  blocked, and reaching the end date auto-stops owned active projects.

- KubeVirt **Install Operator** on a fresh cluster no longer 403s creating the
  `troshka` ServiceAccount: namespaced mutate RoleBindings are bound before SA
  create (K8s returns Forbidden—not Conflict—when create is denied on an
  already-present SA).

- `deploy-full` is faster for partial releases: tag builds only rebuild changed
  images and carry-forward the rest from the previous `v*` tag; promote/host
  rollouts/app waits skip unchanged roles; CRD/RBAC apply is skipped when those
  paths are unchanged. Cluster kubeconfigs come from gitignored
  `scripts/deploy-hosts.local.yaml` (see `.example`). Use `[rebuild-all]` in the
  release commit message to force a full image rebuild.

- OpenShift deploy/restart preflight now probes the saved pull secret against
  `quay.io` (when not using a pull-through registry) and blocks cluster creation
  if the secret is missing, malformed, or rejected; error text includes
  https://console.redhat.com/openshift/downloads for a fresh pull secret. The
  create wizard validates the saved secret before Create, Settings rejects
  invalid secrets on save, and OKD/SCOS templates remain exempt.

- Projects list hides `deleting` / `cleanup_pending` cards until the Project row
  is released (after namespace absence), instead of clearing the “Deleting…”
  state as soon as DELETE returns and leaving the card visible for the full
  native teardown.

- `deploy-full.sh` polls for the tagged `build-images.yml` GitHub Actions run
  after tag push (default 5 minutes) instead of exiting immediately when Actions
  has not registered the workflow yet; `--skip-push --tag` remains the timeout
  resume path.

- Native delete is map-based: metering freezes when delete/undeploy is accepted,
  a VM→PVC→RBD teardown map is sealed before namespace drain (custody or
  live-namespace inventory — no domain-wide collector scan as a gate), the
  Project row is released after namespace absence, and known private images are
  reclaimed asynchronously (`orphan_reclaim`). Soft
  `storage_coverage_unavailable` / `incomplete` debts no longer hold the
  Project hostage; collector settlement remains optional audit. Origin recover
  that hits missing collection pins on the lifecycle worker
  (`FileNotFoundError` for `*-authorized-pins.json`) soft-fails into the same
  live-map seal, and sealed cleanups no longer re-enter recover on later
  reconcile ticks.

- Native storage discovery matches retiring cleanup intents by `root_key` (not
  full `ProjectRoot` equality), so namespace-absent roots still produce retiring
  evidence when `deployment_generation` drifted between enrollment and cleanup.
  Toolbox Ceph identity (`ceph fsid`) uses `oc --request-timeout` plus the
  existing remote `timeout --kill-after` / `command_timeout_seconds` bound so a
  stuck tools CLI fails fast instead of hanging collection workers.

- Shared `k8s_admission` normalize for native support admission and CR digests:
  whole-number float/int equality (`structural_contains` / `canonical_equal`),
  and OpenShift's 4-source `kube-api-access-*` projection (adds
  `openshift-service-ca.crt`) so ops-pod create no longer fails with
  "service-account projection changed" on OCP. CSI install observation reuses
  the same SA recognizer. Cancelled origin delete recovery treats a GC'd RQ
  original job as terminal when the project has no in-flight job reference;
  `load_launch` / custody / checkpoint root checks accept legacy raw digests
  and match live API ints through the protected launch under `digest_cr_spec`,
  so fencing can seal a late TroshkaProject root after worker rollouts.

- Operations: the SonarQube pre-push hook is opt-in and disabled by default.
  Export `RUN_SONAR=1` (or `SONAR=1`) to run the gate; ordinary pushes skip it.

- Native origin CR-spec digests canonicalize whole-number JSON floats to ints
  before hashing (`digest_cr_spec`), so canvas/topology values like
  `position.x: 300.0` match Kubernetes API readback ints (`300`) on first bind.
  Non-integer floats stay distinct. Enrollment and other storage digests are
  unchanged.

- Project delete immediately cancels in-flight deploy/start/ops work and locks
  the canvas read-only for `deleting` and `cleanup_pending` (palette, properties,
  topology saves). The API rejects topology writes in those states as well.
  After the namespace is gone, cleanup-priority collection starts immediately and
  settlement re-runs as soon as a fresh report lands (10s poll while settling,
  instead of waiting up to a minute), without relaxing storage proof requirements.
  When delete cancels a native origin deploy after the TroshkaProject create
  lands but before the root receipt is bound, cleanup now seals that late root
  via `reconcile_cancelled` and adopts the exact UID into fencing authority so
  producer fencing is not stuck forever on `root_uid=None` while the CR remains.
  Cancelled recovery also matches protected launch specs through
  `digest_cr_spec`, so already-stuck intents that still store a raw float digest
  can seal the live CR without inventing a new root.

- Native origin capture enabled for local, troshka-dev, and infra01 while quotas
  stay off, so new generic kubevirt deploys retain namespace/root birth provenance
  for guarded cleanup. Per-domain `origin_admission` is set on prod collection
  profiles to match troshka-dev; existing projects still need reviewed online
  enrollment/reconciliation for delete authority.

- Online ancestry verification now resolves only the shared-cache images that
  clone parents require, instead of CSI-scanning every golden PVC in
  `troshka-cache`.

- Deployment: storage verification is opt-in. Use `--verify-storage` for existing
  evidence, `--fresh-accounting` for a fresh fleet audit, or `--accounting-project`
  for selected projects. Image and application health checks remain required.

- Shared storage accounting accepts removed historical clone links when a full
  cache scan confirms their absence, while rejecting unknown or incomplete edges.
  Manually deleted projects can reconcile retained accounting through an explicit
  operator verification of namespace and private-storage absence, preserving
  shared storage and the original cleanup audit history.
  Older roots without cleanup records use separate retrospective receipts tied to
  the original operator audit and complete preserved PVC inventory, including
  temporary VM disks; these receipts do not grant deletion authority.
  Custody reconciliation honors verified retired sibling roots when extending
  accounting enrollment for surviving projects.

- Networking: reserve lab/BMC host `.6` for ops pods, avoiding bastion `.50`
  collisions. Showroom uses only `.9` and reports conflicts instead of choosing
  another low address. Infrastructure transit addresses remain unchanged.

- Native deployment recovery retains fresh creation proof and a deployment
  attempt before dispatch. Failures proven to precede project resource submission
  can use Undeploy to return to draft or Delete locally. Historical and ambiguous
  failures remain held; retries and delayed workers retain their original identity.

- VM capture and disk reconfiguration use compatible KubeVirt power intent for
  modern and legacy VMs, and require verified VM shutdown before continuing.
  Failed stop requests, unavailable observations, and shutdown timeouts hold work.
  Origin captures resume retained checkpoints after acknowledgement or operator
  restart, preserving submission ambiguity and original producer identity fences.
  Snapshot custody reads share the collection scan deadline across Ceph checks,
  retaining bounded individual API requests instead of expiring early under the
  shorter ordinary inventory deadline. Snapshot accounting verification tolerates
  completed controller retry bookkeeping while preserving checks on active
  executions, operator identity, checkpoints and storage producer identities.
  Snapshot reconciliation preserves enrolled domain references after unrelated
  projects settle or are deleted, without proposing an unpublished enrollment
  transition; only its own project identity is prepared and locked.

- Native project cleanup fences late producers, waits for VM/VMI absence and
  Troshka finalizers, then deletes the namespace normally. An exact terminating
  CR with only Kubernetes' orphan finalizer can proceed after retained inventory
  proves Troshka finalization and the completion transition is recorded.
  Retained cleanup state
  resumes retries and keeps storage or external cleanup blockers visible until
  independent settlement completes.
  Verified storage identities and complete coverage are retained before deletion;
  cancelled cleanup with missing custody can recover it while original resources
  remain, preserving the original request and requiring a renewed producer fence.
  Existing namespaces need only required storage and producer inventory access.
  Completed operator replacements resume retained cleanup, checkpoint observers
  no longer strand deployment completion, and successful support work can settle
  through its exact namespace and storage boundary. Unknown outcomes remain held.
  Verified terminal storage retirement can settle alongside another project's
  unresolved snapshot only after fresh head and snapshot dependency evidence proves private
  storage independence, including independently rechecked dependencies when a
  descendant's allocation read times out; its allocation remains unknown.
  Shared cache survival and unresolved ownership stay checked.
  Successor storage custody excludes exactly settled historical roots, preserving
  their receipts and rechecking settlement authority before publication.
  Snapshot journal configuration accepts the explicitly pinned downstream
  ODF 4.20 build pair alongside the upstream fixture profile; mixed pairs reject.
  Schema acceptance requires separate installed snapshot/restore and retirement
  qualification before enablement.
  Helm exposes an explicit native origin capture opt-in after qualification,
  disabled by default and independent of domain admission and quota enforcement.
  Enabled native collection also supplies protected profiles, transport, and the
  configured CLI to API, tunnel, and lifecycle workers for custody verification
  and retained cleanup when capture is disabled.
  Unverified discovered snapshots hold their pinned project's storage accounting;
  conflicting protected evidence and unknown root identities keep global holds.
  Fresh native deployments and namespace-only recovery read the exact project root
  through existing list access before namespace grants exist; incomplete reads hold.
  Origin storage custody follows authenticated cache enrollment history while
  preserving protected configuration, exact predecessors, and live cache checks.

- Project deletion and undeploy use verified original resource custody even after
  canvas or installation metadata changes, preserving live ownership and storage
  settlement checks. Single and bulk deletion now display rejected requests;
  failed deletion keeps the project and its saved canvas available. Retained disk
  ancestry no longer depends on editable canvas metadata. Cleanup tolerates a
  rollout restart timestamp when every other attested helper identity matches.
  Stale or missing storage observations can request a scoped evidence refresh
  even when periodic collection is disabled; users retry cleanup after collection.
  The refresh does not run trash cleanup or allocation reconciliation.
  Administrator-reviewed custody successors preserve original receipts and
  require explicit cleanup-authority selection, fresh verification, and an exact
  review digest before application. Replaced disks require explicit retirement
  evidence for their original identities; collection continues checking their
  absence before cleanup can settle storage. Failed observation refreshes can
  be retried without enabling periodic collection. Shared-cache verification
  checks each selected snapshot's exact children so unrelated projects can use
  the same cache without blocking cleanup. Disk-retirement verification preserves
  its freshness limit and rechecks Kubernetes identities and CSI mappings before
  accepting the evidence. Retirement reconciliation requires a subsequent storage
  scan and preserves conflict markers across enrollment changes; older in-flight
  reports remain audit history without restoring outdated cleanup evidence.

- Routine releases check existing storage-accounting health without launching
  fleet scans. Accounting changes can request fresh validation once after promotion,
  across the fleet or selected production projects and their shared-storage domains.
  Collector configuration, application health, and accounting acceptance guards remain.

- Online storage enrollment can reconcile newly deployed projects sharing cached
  base images while preserving matching existing ownership receipts. Reconciliation
  independently verifies all sibling clones and rejects changed ownership evidence.
  Explicit accounting-only enrollment can include failed deployments while retaining
  their failure state and denying cleanup authority from the new receipts.
  Previously attested network support omissions can be reconciled for accounting
  only when each missing identity is explicitly selected; retained receipts,
  storage validation, runtime restrictions, and strict cleanup checks are preserved.

- Release builds run the eight operator and helper images in parallel, while
  keeping production promotion gated on the complete image build.
  Native host builds transfer registry credentials into private temporary files,
  remove them after pushing, and report push failures instead of false success.
  Build archives exclude macOS metadata files so migration scripts remain loadable.
  Release accounting checks run at most two project scans concurrently, retaining
  freshness and final inventory checks and stopping new scans after a failure.
  Native storage readiness allows 50 seconds for sequential identity checks,
  with aligned worker deadlines and leases, while retaining the 60-second
  evidence freshness requirement.
  Project accounting scans resolve only their protected shared-image sources,
  avoiding repeated discovery of unrelated cache volumes while retaining fresh
  source identity and clone-graph checks; domain scans still inspect the full cache.

- Deployment validation identifies disconnected VM NICs in the canvas and rejects
  them before provisioning. Native deployments surface terminal VM errors without
  waiting two hours; worker deadlines allow time to report operator failures.
  Redeploy stops unless cleanup explicitly confirms success, preserving cleanup
  diagnostics and the existing host assignment.
  KubeVirt reconfiguration correctly handles removed VM nodes, preventing a
  slice error after network changes have already been applied.
  Apply Changes checks live network consumers before removing networks, and
  releases verify helper network attachments before restarting workloads.

- Project status badges use neutral gray for stopped projects in the project list
  and project detail view.

- CSI identity validation supports explicitly reviewed, container-scoped CRI
  configuration-to-manifest digest aliases without accepting unknown images or
  changing existing collector profile hashes.

- Added a private, reviewable Argo bootstrap with protected Helm adoption and
  explicit interrupted-sync recovery. Dev can follow `main` and watch `latest`
  application images through the OpenShift GitOps image updater.

- Full deployment can install approved collector profiles, rotate dedicated
  credentials, and enroll empty storage domains without replacing existing
  enrollments. Release verification now requires fresh accounting through the
  normal worker queues, including configured hosts with no projects. Dev must run
  the exact release images and pass fresh accounting before production promotion.
  Deployment aligns dev's `latest` images after concurrent builds finish and pins
  production's Argo Git revision to the promoted release without replacing Helm settings.

- Collector release preflight: full deployment upgrades host operators and RBAC using the named release before configuring and checking collectors. Every configured native host, including empty hosts, must have an unambiguous protected profile, enrollment anchor, and fresh accounting before production app promotion; failed host rollouts or incomplete accounting block promotion.

- OpenShift deployment validation: reject fresh OCP installs before placement or job submission when the project owner has no pull secret; direct users to configure an OCP pull secret or pull-through registry credentials, while allowing OKD and captured-cluster re-certification. Bulk Deploy reports failures by project while continuing other deployments. Confirmed installer failures show “OpenShift Install Failed” with a safe reason, and API timeouts explicitly identify OpenShift without replacing a confirmed install failure.
- About and release history: added an About overlay above Getting Started with the build version, author information, and expandable monthly release notes; reconstructed development history back to June 4. Notes reload each time About opens, so local changelog edits need no frontend restart; production reads the file packaged in its deployed image.
- Group administration and billing: added managed groups, delegated managers, searchable membership pickers, team billing, and a unified Groups interface for membership, quotas, and reporting.
- Usage attribution: preserved asset ownership and historical attribution during group transfers and fresh accounting setup; corrected invoice month boundaries and marked active spend unavailable when interval evidence was missing.
- Access control: made the database authoritative for user access and roles, and preserved quota access revocation during native usage reporting.
- Quotas: added delegated quotas, copy-on-write accounting, staged migration, startup allowances, and measured settlement; kept tenant quotas independent of platform cache totals.
- Native storage evidence: introduced a read-only KubeVirt collector and allocation reporting, verified enrollment and live PVC bindings, tracked clone lineage and retained snapshots, and preserved unknown usage when evidence was incomplete.
- Native lifecycle safety: added guarded deployment, observation, maintenance halt, quarantine tooling, verified cleanup, and recovery for interrupted initialization and teardown; tied restart verification to the corresponding stop episode.
  Pending cleanup continues through the dedicated queue even when routine native
  collection is disabled, so deletion still settles storage and removes owned trash.
- Native lifecycle validation: made guarded non-null storage ancestry, stop intents,
  baseline records, and cleanup roots explicit for CI type checking.
- Collector operation: moved native collection into scoped RQ workers and installed explicit collector permissions during releases. Collector roles now exclude Secrets; full Secret custody checks remain with the worker/operator, while storage settlement still requires namespace and disk absence. Use protected TLS-verified collector credentials for CSI readiness and confirm receipt-backed cache sources through discovery on the first scan. Full deployment now applies the common read-only collector RBAC YAML across the OCPV host fleet, including empty hosts. New project deployments receive scoped collector bindings automatically; single-provider enrollment can explicitly use the protected collector transport.
- Existing environments: added enrollment of existing native projects without downtime, support for explicitly reviewed legacy topology pairs, and preservation of edited foundation organizations during database preparation.
- Deployment and networking: added exact searchable OpenShift release selection, aligned the CI RQ dependency with the worker API, and repaired orphaned-network cleanup retries and permissions during namespace deletion.
- Release milestones: includes the November 2–3, November 11–12, and November 14 tagged releases, through v2026.11.14-214005. Test-only releases are recorded in the historical index.

## October 2026 — Metering, power controls, and workshop access

- Metering and billing: introduced project metering, reconciliation, budget auto-stop, dedicated-host and nested usage factors, monthly invoices, owner-scoped reporting, and invoice export improvements.
- Power controls: added per-VM pause, resume, and hibernate, plus a project Off mode selector; aligned state reporting and ensured paused VMs continued to accrue compute usage.
- OpenShift access: added laptop oc access through Troshka API tunnels, moved long-lived relays to a dedicated tunnel service, and improved reconnect behavior, authentication, and API forwarding.
- Workshop experience: refreshed Showroom access on open, preserved workload logs during recovery, provisioned workshop VS Code, and routed AAP access by hostname.
- Canvas and libraries: added ownership filters, an OpenShift Info flyout, clearer template validation errors, stop confirmation, and light/dark theme repairs for previews and canvas views.
- Nested networking: added nested-MAC network controls, OVN forwarding repairs, and a consistent host CPU model for nested-virtualization project VMs.
- OpenShift lifecycle: clarified rebuild versus re-certification choices, replayed template workload chains on redeploy, and improved disk-write completion, media eject, and installer recovery behavior.
- Operations: added an AgnosticV-to-Troshka migration skill, complete tagged-release deployment and rollout verification, dependency updates, and more reliable pre-push and CI quality checks.
- Release milestone: v2026.10.27-workshop-web-tabs; later October fixes were included in the November release sequence.

## September 2026 — Multi-cluster canvas and automated workloads

- Cluster canvas: introduced resizable OpenShift cluster boundaries, drag-and-drop membership, count-driven VM creation, per-role disks, network attachment, shared DNS configuration, and cluster-aware template import/export.
- OpenShift installation: made ops-pod installation available across host types, added bastionless templates, per-cluster logs and progress, elapsed timers, credentials display, and recovery of interrupted install monitors.
- Re-certification: automated pattern re-certification and health monitoring, added a usable-control-plane milestone, and improved credential delivery, console readiness checks, and stale-pod recovery.
- Workload execution: added ad-hoc AgnosticD runs with configurable execution environments, cluster or VM targeting, Ansible groups, extra variables, run history, live logs, and restart recovery.
- Scoped access: added project-scoped API keys and workload access permissions, mounted ops-pod secrets as files, and narrowed provider/operator mutations through namespace bindings and resource-specific permissions.
- Networking: added per-network MTU configuration and host-aware placement, propagated MTU settings into OpenShift and KubeVirt, and added Showroom TLS termination and certificate handling.
- Showroom and terminals: added cluster terminal tabs with oc and merged kubeconfigs, persistent terminal sessions, service-starting feedback, and automatic console-proxy configuration.
- Patterns and storage: expanded pattern-location tracking and synchronization, exposed capture progress, and improved cleanup of abandoned imports, images, and namespaces.
- Operational controls: added semantic Apply Changes previews, host-agent update warnings, database-aware worker scaling, a host placement toggle, ingress-domain settings, and native-host container build scripts.
- Reliability and validation: improved KubeVirt teardown, BMC media handling, stuck-pod recovery, dependency maintenance, and sharded test execution for constrained CI runners.

## August 2026 — Multi-host deployment and pattern portability

- Multi-host projects: added WireGuard mesh orchestration, capacity-based placement across hosts, affinity and anti-affinity groups, cross-host state polling, console routing, and coordinated teardown.
- Placement reliability: corrected stale capacity accounting, host assignment formats, per-host topology handling, and private-IP mesh endpoint selection.
- KubeVirt access: expanded Redfish virtual-media support and improved boot-order updates and BMC recovery.
- Console sessions: introduced session gating and Force Connect, reduced reconnect loops, and improved multi-viewer behavior on troshkad hosts.
- Pattern portability: introduced local object-store capture, per-disk progress, pattern locations, central synchronization, storage-readiness checks, and public or per-user sharing controls.
- Storage tools: added asynchronous disk wipe with progress reporting and improved scratch-space handling during capture.
- App updates: added update availability and image-digest details in the UI, rollout actions, and development restart support for backend workers.
- Provider setup: added optional host provisioning on provider registration and centralized package delivery for dedicated OpenShift Virtualization hosts.
- Release milestone: v1.1.0 on August 6 combined the early-August deployment and console improvements with a broad test and code-quality sweep; subsequent August development is included in later tags.

## July 2026 — KubeVirt-native environments and scalable workers

- KubeVirt-native provider: introduced the Troshka operator and custom resources, provider administration, automatic operator installation, configurable namespaces, and native project deployment and teardown.
- Native VM lifecycle: added start, stop, restart, Apply Changes, routed VNC consoles, guest-agent/SSH/console execution, and deployment progress from DataVolume downloads.
- External access: added MetalLB external IPs and gateway port forwarding for KubeVirt-native projects.
- Native storage: added golden-image PVC caching, authenticated image downloads, capacity reporting, and pattern capture through VolumeSnapshots and object-storage exports.
- OpenShift support: added native cluster monitoring, optional bastion use, re-certification jobs before VM boot, deploy-time cloud-init regeneration, and clearer status and elapsed-time reporting.
- Host resilience: added mutual TLS and rate limiting to troshkad, NFS resilience, and automatic networking and BMC restoration when hosts reconnect.
- Background work: introduced Redis/RQ job queues, horizontal worker scaling, queue positions, failed-job management, in-flight deployment tracking, and an admin Job Queue page.
- Deployment operations: added Helm packaging, OpenShift group-based access controls, operator update controls, image-update integration, a full-release deployment script, and improved concurrent deployment feedback.
- Release milestone: v1.0.0 on July 31 captured the initial June–July development period, alongside testing and code-quality improvements.

## June 2026 — Initial platform and lab-building capabilities

- Project foundation: started the repository on June 4 with the monorepo scaffold, configuration, database models, test infrastructure, and a canvas editor synchronized with the backend API.
- VM lifecycle: added host provisioning, automatic capacity expansion, deploy and Apply Changes flows, per-VM power controls, VNC consoles, cloud-init, SSH keys, boot-order controls, and deployment progress.
- Canvas editing: added undo/redo, topology validation, unique-name checks, automatic layout, snapshots, reusable patterns, bulk deployment, and template YAML import/export.
- Libraries: added S3-backed images and ISOs, URL imports, multipart transfers, sharing, central read-only libraries, pattern synchronization, and S4 object storage support.
- Isolated networking: added VXLAN networking, per-project network namespaces, DHCP/static addressing, gateways, external IP lifecycle management, port forwarding, DNS providers, and HAProxy load balancers.
- Host agents: introduced troshkad with authenticated TLS endpoints, background jobs, health checks, self-update, diagnostics, garbage collection, and real-time VM state updates.
- Hardware-style controls: added PXE and UEFI boot support, virtual BMC/Redfish integration, live boot-order display, serial access, VM file transfer, and offline guest-filesystem modification.
- Shared storage: added storage pools, shared caches, live and cold migration, migration certificates, pattern-buffer workers, storage warnings, and automatic or manual capacity extension.
- Cloud providers: expanded AWS provisioning and added OpenShift Virtualization, GCP, and Azure support, provider image discovery, managed storage integration, and Red Hat Image Builder workflows.
- OpenShift labs: added agent-based installation templates, version selection, health monitoring, pattern capture preparation, clock backdating, registry mirrors, and SNO re-certification integration.
- Lab delivery: added container and pod canvas nodes, AgnosticD integration, Showroom access, auto-stop/delete timers, multi-VM console views, and the Getting Started guide.
- App deployment: introduced backend/frontend container definitions, OpenShift manifests, deployment playbooks, SSO-related overlays, and runtime API proxying for standalone frontend builds.
- The admin Job Queue page no longer stalls on a large failed-job backlog. The
  queue-status response used to walk the whole Redis keyspace on every 5-second
  poll (thousands of `SCAN` round-trips against a 66k-key database, for zero
  matching keys); the in-flight-deploy panel now reads a maintained host index
  with two round-trips, and the DB-capacity scaling read is cached briefly. Job
  retention is bounded as well: enqueued jobs now always carry an explicit
  result and failure TTL, so failed entries finally age out of the registry and
  result streams stop accumulating without an expiry. `scripts/prune_failed_jobs.py`
  adds a dry-run-first purge for an existing backlog, keeping one newest failure
  per cleanup by default. Worker enumeration (one RQ `Worker` object per
  replica) is now cached for slightly longer than the page's poll interval, so a
  large idle fleet no longer makes every poll rebuild the whole worker table.
- A native cleanup that cannot make progress no longer re-enqueues every minute
  forever. Teardown retries now back off exponentially per cleanup (60 s doubling
  to a one-hour cap, resetting whenever the teardown advances a phase) and stop
  after a bounded number of attempts with a single error record instead of an
  endless failed-job stream. Storage-custody publication also no longer fails
  deterministically on a slow cluster: the mandatory post-snapshot fence recheck
  is charged to its own budget instead of the storage snapshot's freshness
  margin, with a hard ceiling so an old snapshot can never be published. The
  post-retention inventory recheck now names what moved: a mismatch still blocks
  the teardown, but the log records which resources were added, removed or
  changed instead of failing with an opaque error. A failed cleanup tick also
  reports its real reason now: curated domain messages are surfaced verbatim and
  third-party errors are reported by exception class only, so the admin view
  stops hiding every cause behind one generic "retry required" string. Cleanup
  retries also keep a longer bounded runway before they stop for operator
  attention. The project-identity check now distinguishes an absent
  TroshkaProject from duplicate ones and reports the namespace, count and UIDs,
  instead of one "ambiguous" message that sent investigations after duplicates
  that did not exist. Deleting a project no longer blocks cleanups for the
  others: enrollment pins keep a root for every enrolled project, and a deleted
  project's leftover root is now treated as retired instead of failing identity
  verification for every teardown on that cluster. The project a cleanup acts on
  must still exist and match exactly. Publication also no longer rejects a
  snapshot merely because the mandatory post-snapshot recheck took longer than
  ten minutes: the bound now covers the slowest legitimate recheck instead of
  the fastest, and the producer-receipt path charges its own live recheck to
  itself rather than to the storage snapshot. Each reconcile tick now logs which
  waiting branch it stopped at (awaiting ACK, VMs not yet absent, own CRs not
  yet absent, and so on), so a teardown that keeps succeeding without advancing
  is diagnosable instead of appearing as a phase that never changes. Publication
  now sizes its freshness margin from the configured verification budget rather
  than from the post-check duration: the snapshot timestamp is stamped partway
  through verification, so the observed age at publication approaches a whole
  scan and a 60-second margin could never hold on a large namespace. Failures
  caused by the cluster moving during a scan (a superseded enrollment, a changed
  inventory, an aged snapshot) are now classified as transient: they retry after
  a minute and do not consume the exponential backoff, so a read race costs one
  minute instead of stalling the teardown for an hour and burning an attempt. A
  tick that completes also resets the backoff, because teardown advances one
  bounded step at a time (publish marker, obtain ACK, seal coverage, delete VMs)
  and each step was otherwise paying the failure backoff. A domain-bound
  teardown that cannot seal its storage coverage now asks the collector for one
  cleanup-priority scan: that branch never ran the inline verification, so with
  routine collection disabled nothing could ever produce the observation the
  seal requires and the project waited indefinitely while holding no real debt.
  Collection jobs are no longer capped at fifteen minutes: a full scan of a large
  native namespace runs longer than that, so the worker was killed just before it
  produced the observation the seal waits for. The budget is now honoured up to
  one hour, with prod configured for forty minutes. The release tooling also
  retries the Argo pin when a concurrent writer (Image Updater or Argo self-heal)
  bumps the Application's resourceVersion between read and patch, instead of
  failing the release mid-promotion and requiring a manual resume. Verifying the
  enrollment pins no longer requires a neighbour's TroshkaProject to still exist
  while that neighbour is mid-teardown, so one finished project can no longer
  block every other project's cleanups; a live project with a missing CR still
  fails. Collection jobs are also sized from the verification budget rather than
  from a literal, so a collection can never be shorter than the scan it runs.
