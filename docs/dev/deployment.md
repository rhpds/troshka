# Deployment (Helm / Kustomize / Ansible) Reference

For Argo setup or adoption of an existing dev Helm release, see
[Argo bootstrap](argocd-bootstrap.md). Bootstrap can let dev follow `main` with
`latest` images; adoption preserves active overlays until the first rollout is reviewed.

The full release workflow explicitly pins dev and production to the same named
release's Git revision and image digests, including carried images. Existing
Helm image-tag parameters are updated without removing unrelated parameters or
values. Matching Image Updater resources or Application annotations follow the
same named tag; shared resource selectors require explicit reconciliation.
It does not depend on dev following a mutable `latest` alias. Operator
image changes also reapply prerequisites even if an intervening release tag was
never promoted.

> Extracted from the top-level `CLAUDE.md` to keep it lean. Read this file when working on the topics below.

## Deployment

### Collector transport maintenance

Enable operator-managed [collector maintenance](collector-maintenance.md) to
renew dedicated credentials before expiry and verify toolbox pod replacements.
The fleet preflight checks live collector access and expiry as well as enrollment.
Local operators renew credentials; a dedicated central publisher pod verifies
and rolls out protected application inputs. Both require explicit configuration;
an ordinary release does not silently enable maintenance or enroll new domains.

### Full production release

From a clean, committed checkout, run `./scripts/deploy-full.sh`. It creates a
UTC release tag (`vYYYY.MM.DD-HHMMSS`), atomically pushes HEAD to `main` and the
tag, waits for the tag's image build, upgrades host prerequisites, and
promotes that release to the existing `production`
image tags. It also advances the production Argo application's Git revision to
that named release, preserving its Helm settings. `main` remains the integration
branch; Argo CD Image Updater follows the selected named release.

Release hosts are read from gitignored `scripts/deploy-hosts.local.yaml`
(copy from `scripts/deploy-hosts.local.yaml.example`). Short names expand with
`domain_suffix` into `$kubeconfig_dir/<name>.<suffix>.kubeconfig`.

Tag builds only rebuild images whose paths changed since the previous `v*` tag
and carry-forward unchanged images onto the new tag. `deploy-full` then skips
promote/host/app work for digests that already match `production`, and skips
CRD/RBAC apply when those files are unchanged. Put `[rebuild-all]` in the
release commit message to force every image rebuild.

Before promotion, the script waits for any image build for the same commit on
`main`, then pins backend/frontend and their Image Updater references to the
named release. This prevents mutable aliases from changing the selected images.
It requires dev Argo to run those exact release digests and checks every active
app worker deployment. A failed dev check exits before changing production image
tags. Collector enrollment and transport coverage are mandatory for every
configured native host. Storage accounting verification is optional; selecting `--verify-storage`,
`--fresh-accounting`, or `--accounting-project UUID` also checks existing dev
readiness and shared/project accounting evidence before promotion. With those
options, dev collector setup must already be ready, including when a setup plan
is supplied for other hosts. Existing-evidence checks report original observation
timestamps; they do not renew freshness or make old evidence eligible for quotas.

Use `--tag vNAME` to choose a release name. To resume a failed or interrupted
deployment, check out that release and run
`./scripts/deploy-full.sh --skip-push --tag vNAME`. If GitHub has not registered
the build when queried, the script reports this resume command without promoting
anything. Never move a published release tag.

After the dev checks, deployment applies host CRDs/RBAC and rolls the operators
using the named release image tag. Project helper pods are left until after app
promotion. An operator failure stops the release before production tags change;
operators already updated remain on the named release and can be verified on
resume. This stage does not request VM stops or changes to Ceph.

When storage verification is selected, deployment runs `collector_fleet_preflight.py`
after host prerequisites
against both the production and permanent dev applications. It reads configured
native hosts from each application's database, including hosts with no projects,
and requires exactly one protected profile with an existing enrollment anchor for
each provider. An inaccessible worker, malformed profile, missing enrollment, or
missing host profile blocks the release and produces a retained JSON report.
The probe runs read-only in the collection worker; no credentials are returned.
This is a configuration gate, not a fresh accounting or capacity acceptance test.
With `--collector-setup-plan /absolute/path/to/approved.json`, a read-only setup
validation and application run before promotion (and before the fleet gate when
storage verification is selected). The plan must cover both applications and
every configured native host. Existing profiles cannot be overwritten. Deployment
installs immutable protected configuration, rotates
seven-day collector-only tokens, waits for both collector worker deployments,
and enrolls explicitly authorized empty domains. Existing enrollment anchors are
validated and preserved. With storage verification selected, existing accounting
health must then pass before production app promotion. Neither scheduling nor
quota enablement is changed. If that verification finds profiles or
accepted storage-version evidence are still missing, host upgrades remain applied
and app promotion stops; deployment does not manufacture acceptance evidence.

The operator creates project namespace permissions on first deployment; it does
not create the cluster's collector profile or initial enrollment. Cluster setup
is deliberately separate so an empty host can be ready before its first project.

With `nativeCollection.enabled` or `nativeCollection.runtimeEnabled`, backend,
tunnel, and general workers use the same
existing `nativeCollection.worker.configMapName`, `secretName`, and optional
version-tagged `cliImage` as the collection worker. Protected profiles and
transport files are copied into private regular files on a memory volume, then
mounted read-only at `/etc/troshka/collection` and
`/etc/troshka/collection-transport`. This wiring remains enabled when origin
capture is disabled so retained custody and cleanup can still be verified.
Readiness workers retain their separate overrides of the shared worker settings.
Set `runtimeEnabled: true` when origin checkpoints or retained cleanup need these
files but scheduled collection must remain disabled (`enabled: false`). Runtime
mounts do not enable scans or change domain admission. Default installations with
both settings disabled need no protected inputs.

Origin custody verification uses `nativeOrigin.commandTimeoutSeconds` (45) and
`nativeOrigin.verificationTimeoutSeconds` (900), independently of routine
collection job timeouts. These bound repeated CSI, namespace ownership, and clone
ancestry checks; increasing the window does not bypass any verification.

Routine releases verify collector enrollment and transport coverage before and
after promotion. Storage accounting verification remains optional.
Application health, exact image digests, schema, operator rollouts, and helper
network prerequisites remain required. This does not disable runtime accounting,
change quota enforcement, or weaken storage deletion checks.

Use `--verify-storage` to additionally run
`collector_release_check.py --mode health` before and after promotion.
This reads the latest accepted evidence and blocks on missing or failed
observations, changed enrollment, conflicts, active cleanup, or changing inventory.
It does not launch storage jobs.

For an optional fresh audit of accounting, inventory discovery, lineage, or
collector permissions, use `--fresh-accounting` for all projects. For a narrowly
scoped check, repeat
`--accounting-project UUID` for each affected production project. Fresh checks run
once after promotion, using the new collector; dev is also freshly checked.
Selected production projects include readiness and shared storage for their
domains. Unknown project IDs fail closed. Before promotion, the existing accepted
evidence provides the health baseline; this is not a byte-for-byte usage comparison
(VM writes can legitimately change usage). Mode selection is explicit, not inferred
from changed filenames. Both fresh options also enable the existing-evidence
baseline and collector configuration checks.

The standalone checker defaults to fresh fleet validation for independent audits:
`python3 scripts/collector_release_check.py --application KUBECONFIG NAMESPACE
--output REPORT.json`. It can run as a separate background operation; no recurring
schedule is installed by deployment. Fresh checks require observations from the new
attempt, reject superseding failures, and preserve the normal accounting acceptance
rules. Neither mode grants storage-version acceptance or permission to enable quotas.

Setup uses a private retained directory, printed before preparation. It contains
credentials after apply; do not publish it. An interrupted apply is never retried
automatically. Inspect its journal, installed immutable objects, application
configuration, and enrollment before preparing a new attempt. Old configuration
and transport objects are retained for recovery; token expiry still applies.

The setup plan has an `applications` array. Each entry specifies `kubeconfig`,
`namespace`, Argo `application`, `transports` (protected kubeconfig filename to
administrator kubeconfig path), and optional `additions`. Each addition contains
the normal collector `profile` and `files` mapping `pins`, `inventory`, and
`backend_config` to reviewed local JSON files. Pins must already carry accepted
initialization evidence and explicit empty-domain authorization. Setup never
invents those approvals. The transport map must cover existing and added profiles.
With no additions, the same plan rotates credentials while preserving profiles.
All referenced paths should be absolute. The applications must already have their
collector worker configuration in Helm `valuesObject`; conflicting Helm parameter
overrides are rejected. Unsupported or unapproved clusters still block release.

Run the check independently without pushing or deploying:

```bash
python3 scripts/collector_fleet_preflight.py \
  --application "$HOME/secrets/ocpv-infra01.dal12.infra.demo.redhat.com.kubeconfig" troshka \
  --application "$HOME/secrets/ocpvdev01.dal13.infra.demo.redhat.com.kubeconfig" troshka-dev \
  --output /tmp/troshka-collector-preflight.json
```

Full releases apply `infra/storage-collector-base-rbac.yaml` to every operator
cluster, including hosts with no projects. It installs the dedicated collector
account, read-only PV/snapshot inventory, and named CSI installation reads.
It does not install credentials, accounting profiles, project namespace grants,
or toolbox exec access. `--skip-operators` also skips this baseline installation.
The baseline allows GET of namespace metadata so newly created project namespaces
can be verified without editing a cluster-wide allowlist after every deployment.
`infra/storage-collector-project-rbac.yaml` defines the read-only project
ClusterRole without a ClusterRoleBinding. The operator creates its RoleBinding
only in each new deployment's project namespace and verifies any existing binding
before reuse. Cleanup recognizes that exact role and collector ServiceAccount.
Neither collector role grants Secret access. The role is never bound across
the cluster or in shared cache namespaces.

For the remaining scoped native storage collection access, add
`--collector-access-plan /absolute/path/to/approved-plan.json`. This explicitly
opts in only the provider clusters and namespaces in that administrator-reviewed
plan; it does not grant collector access on all seven operator clusters.
The plan uses the online-enrollment preflight `domains` entries: `backend.kubeconfig`,
the pinned `backend.toolbox` namespace/name/UID, and `pins.provider_clusters`,
`pins.project_roots`, and `pins.cache_roots`. Keep credentials out of this file.
Use an absolute kubeconfig path for each target. No live UIDs or credentials are
checked into the permission template.

`scripts/deploy_collector_rbac.py` renders the read-only namespace permissions
from `infra/storage-collector-rbac.yaml` (JSON syntax, valid YAML), adds inventory
access and an exact-toolbox-pod exec grant, and server-dry-runs every target.
It rechecks cluster, namespace, project, and toolbox identities before applying
the grants, ahead of image promotion. A changed toolbox UID requires a reviewed
plan update. Toolbox exec carries Ceph privileges; the API cannot restrict the
commands executed inside that pod. Project Role/RoleBinding objects are owned by
their pinned TroshkaProject; cache grants are shared and unowned. This does not
issue credentials, configure collector profiles, or enable quota enforcement.
Full project custody checks, including Secret identities and key sets, run with
the existing worker/operator credential. Collectors check the remaining workload
and storage identities without reading Secrets. They cannot approve namespace
deletion, and settlement still requires namespace absence. Shared-cache grants
also omit ConfigMaps because cache discovery does not require those checks.
CSI readiness also needs installation metadata. Set each domain's optional
`readiness_access` object with `namespace`, `storage_class`, `driver`,
`controller`, `node`, `service_accounts` (list), and `priority_classes` (list).
These are exact reviewed names. The renderer adds named GET grants plus pod and
ReplicaSet LIST grants only in that namespace; it adds no Secret reads or exec
access. Collection uses its protected TLS-verified kubeconfig for these reads,
independently of the ordinary provider credentials.
If CRI reports a configuration digest on one node and a manifest digest on
others, the protected profile can record reviewed `image_aliases` under its
`target.csi_installation.controller` or `.node` identity. Each entry specifies
`container`, `reported_digest`, `manifest_digest`, and `validation_reference`.
Both digests use `sha256:` notation; the manifest must match that container's
pinned `images` entry. Retain evidence from the node's `crictl inspecti` output
linking its `status.id` to the exact manifest in `status.repoDigests`, and use a
content-hash reference to that reviewed evidence. Never infer equivalence from
the configured image name or tag. Aliases are administrator-provided protected
configuration, not values accepted from pod metadata. Unreviewed bare digests,
unknown images, and all existing readiness/ownership checks still fail closed.
Empty alias lists are omitted from serialization so existing profile hashes
remain unchanged. Profile preparation may pass the reviewed installation to
`target_from_reads`; all installation fields are still independently observed.
For single-provider enrollment verification, `import_kubevirt_storage.py verify
--kubeconfig /absolute/path/to/collector.kubeconfig` explicitly selects the same
protected transport. It requires verified TLS and still checks the pinned cluster
identity. Without that option, verification uses the configured provider credential;
online compatibility verification checks both cluster identities and uses the
provider credential for full custody reads while retaining the collector transport
for storage reads.
New deployments receive their project binding automatically. Existing projects
without that binding, cache roots, or replacement toolbox identities need a freshly
reviewed access plan; the deploy script never expands scope through discovery.
Omitting the option leaves existing
collector grants untouched. For an online compatibility release also use
`--skip-project-pods` to avoid restarting project helper services.

The script preflights all ten images and cluster access, requires idle RQ queues,
promotes and verifies every destination digest, applies CRDs and RBAC without
overwriting SCC membership, and rolls operators and persistent project services
across the seven configured clusters. It checks every running replica, including
all workers and tunnels, then compares the runtime template schema with the
release checkout and checks backend HTTP health. Transient ops-pod and terminal
images are promoted for subsequent jobs; active jobs are not forcibly restarted.

A failed cluster or unhealthy deployment makes the command fail, even if that
failure predates the release. Inspect its errors before resuming. The existing
`--skip-operators`, `--skip-project-pods`, and `--sync-ns-rbac` options remain
available for deliberately narrower runs. Standalone promotion now requires an
explicit source: `./scripts/promote-to-production.sh vNAME`; it never defaults
to `latest`.

### Installation methods

For a fresh SSO deployment, supply the first admin's SSO identity using Helm
`--set auth.oauthEnabled=true --set-string auth.initialAdmin=person@example.com`
or Ansible `-e troshka_oauth_enabled=true -e troshka_initial_admin=person@example.com`.
The migration job seeds that enabled admin account in the database. Once access
has been initialized, this option cannot restore a deleted admin or override role
changes; manage all later access through **Admin → Users**. Without an initial
admin or a legacy policy to import, SSO logins are denied until an admin is seeded.
Dedicated CI supplies the requester identity to the same bootstrap command during
its one-time provision. Infrastructure configuration remains in `troshka-config`.

Existing deployments import their old allowlists/group-derived access once, then
ignore those settings for authorization. The database is authoritative for roles
and enabled/disabled state. No login-group write permission is required.

Three deployment methods — all produce equivalent results:
### Helm Chart (`deploy/helm/`)
```bash
helm install troshka deploy/helm/ -n troshka \
  --set postgres.deploy=true \
  --set auth.oauthEnabled=true \
  --set-string auth.initialAdmin=person@example.com \
  --set route.host=troshka.apps.cluster.example.com
```
- Full-stack chart: backend, frontend, **troshka-tunnel**, PostgreSQL, S4, OAuth proxy, RBAC, migration Job
- All components conditional via `values.yaml` toggles (`postgres.deploy`, `s4.deploy`, `auth.oauthEnabled`, `tunnel.enabled`)
- **troshka-tunnel**: dedicated Deployment/Service/Route/HPA for nested-OCP `troshka-oc` WebSockets (`app.tunnel_main:app`). Route host is `route.host` with `troshka.` → `troshka-tunnel.`. Isolates port-forward load from the API worker — see [`troshka-oc.md`](troshka-oc.md)
- Global `deploy: false` suppresses all resources (ArgoCD pattern)
- Migration runs as Helm post-install/post-upgrade hook
- Secrets auto-generated on first install, preserved on upgrade (`helm.sh/resource-policy: keep`)
- ConfigMap changes trigger pod restart via `checksum/config` annotation
- Native origin capture defaults to disabled (`nativeOrigin.captureEnabled: false`).
  After snapshot/restore and retirement qualification, explicitly opt in with
  `nativeOrigin.captureEnabled: true` in the release's Helm values (for Argo CD,
  use the managed Helm values so self-heal preserves it). This renders Boolean
  `native_origin.capture_enabled` in the shared `troshka-config` config.yaml;
  the API, tunnel, and worker deployments mount it and roll via their existing
  checksums. Protected per-domain `origin_admission` remains a separate explicit
  setting; this opt-in neither changes collector profiles nor enables quotas.
- infra01's expanded S4 PVC is recorded in the non-secret
  `deploy/helm/values-infra01.yaml` override. Include it with `-f` for Helm, or
  reference it in Argo CD's Helm `valueFiles` once the file is on the configured
  Git revision. Supply secrets separately; do not commit private Argo values.
- S4 image selection is configurable through Helm `s4.image`, Ansible
  `troshka_s4_image`, or the standalone central-S4 playbook's `s4_image`. Pin a
  validated image digest when deploying the server fix; the existing upstream
  default is not a claim that its multipart bug is fixed. Use the same image for
  RGW and `radosgw-admin` initialization. Kustomize can override the image in its
  `images` section. All S4 deployment paths use `Recreate` for the single RWO PVC.
- **OAuth proxy has NO auto-rollout** — changing `--skip-auth-regex` or other args requires a manual `oc rollout restart deployment/troshka-oauth-proxy`. Do NOT add a checksum annotation to the OAuth proxy pod template — the template contains `randAlphaNum` for secrets, so any re-render regenerates the client-secret and breaks OAuth login.
- ArgoCD should ignore `/spec` on the `troshka` Namespace only: Kubernetes
  retains its namespace finalizer even when Helm omits the field, and ignoring
  only `/spec/finalizers` leaves the Namespace permanently `OutOfSync`, which
  keeps self-heal firing.
  See `deploy/argocd/application-helm.yaml.example`. For an existing Application,
  append this pointer to its Namespace rule, preserving other ignore rules and
  private Helm values. This changes drift detection, not namespace finalizers
  or OAuth credentials.
- **OAuth Allow screen:** use static `OAuthClient` with `grantMethod: auto` and
  `--client-id=troshka` / `--client-secret-file` (plus `--openshift-service-account`
  for API access). Pure SA client_id always shows Allow. Keep
  `OAuthClient.secret` equal to Secret `client-secret`.
- **OAuth secrets must stay stable under Argo CD.** Helm `lookup` is empty in
  Argo CD renders, so each sync would re-roll `randAlphaNum` into Secret
  `stringData` while `OAuthClient.secret` stays ignored → `unauthorized_client`
  on `/oauth/callback`. Ignore Secret `/data` **and** `/stringData`, ignore
  OAuthClient `/secret`, set `RespectIgnoreDifferences=true`
  (see `application-helm.yaml.example` / `scripts/bootstrap_argocd.py`).
### Kustomize (`deploy/base/` + `deploy/overlays/`)
```bash
oc apply -k deploy/overlays/postgres   # base + in-cluster PostgreSQL
oc apply -k deploy/overlays/sso        # base + OAuth proxy
oc apply -k deploy/overlays/s4         # base + in-cluster S4
```
- Base: namespace, backend (Deployment + Service + ConfigMap + Secret), frontend (Deployment + Service + Route), RBAC (ServiceAccount + ClusterRole + ClusterRoleBinding)
- Overlays compose additively — apply multiple overlays by creating a new overlay that references them
### Ansible (`deploy/ansible/`)
```bash
ansible-playbook deploy/ansible/deploy.yaml \
  -e kubeconfig=~/secrets/cluster.kubeconfig \
  -e troshka_deploy_postgres=true \
  -e troshka_oauth_enabled=true \
  -e troshka_initial_admin=person@example.com
```
- Variables in `deploy/ansible/inventory/group_vars/all.yaml`
- Task order: namespace → RBAC → secrets → PostgreSQL → S4 → backend → migration → frontend → OAuth
- Secrets auto-generated on first deploy, preserved on re-deploy
- Undeploy: `ansible-playbook deploy/ansible/undeploy.yaml`

### CDI importer CPU tuning on provider clusters

The measured conversion knee was approximately 2 CPUs: a fully populated 2 GiB
QCOW2 converted in 6.05 s at 2 CPUs, 5.88 s at 4, and 5.65 s at 10 (two runs per
limit). The earlier 750m baseline averaged 12.24 s. Larger disks and concurrent
imports require their own measurements; these are not guaranteed production rates.

`infra/ocpvirt-cdi-storage-resources.patch.yaml` records the recommended 2-CPU
limit using `HyperConverged.spec.resourceRequirements.storageWorkloads`. This is
an explicit, **cluster-wide** OpenShift Virtualization setting, including CDI
pods outside Troshka. It is not applied automatically by the Troshka chart or
operator. The patch preserves existing requests and memory settings, and does
not resize pods already running. Review its scope before applying:

```bash
oc --kubeconfig=$HOME/secrets/<provider-cluster>.kubeconfig patch \
  hyperconverged kubevirt-hyperconverged -n openshift-cnv --type=merge \
  --patch-file infra/ocpvirt-cdi-storage-resources.patch.yaml
```

See [temporary production hotpatching](production-hotpatching.md) for source
overlays, their removal after an image rollout, and safe in-place importer CPU
resizing. The current production importer was individually resized to 4 CPUs;
the cluster-wide default has not been changed.

### OCP Virt package repo
Standalone playbook (not part of `deploy.yaml`) for dedicated-CI ocpvirt hosts:

```bash
# route_host and iso_library_item_name: see ocpvirt.pkg_repo in src/backend/config/config.yaml
ansible-playbook deploy/ansible/pkg-repo.yaml \
  -e pkg_repo_password='<from-vault>' \
  -e pkg_repo_route_host='<from config.yaml>' \
  -e pkg_repo_iso_library_item_name='<from config.yaml>'
```

Extracts RHEL `BaseOS`/`AppStream` from the central-S4 DVD ISO onto a PVC and serves them via nginx + basic auth. Backend host provisioning reads `ocpvirt.pkg_repo` from config (provider overrides optional). Full design: [`ocpvirt-package-repo.md`](ocpvirt-package-repo.md).
### Container Images
- Built by GitHub Actions on push to `main` or version tags
- Images at `quay.io/rhpds/troshka-{backend,frontend,operator,dnsmasq,gateway,tools,bmc,vnc-proxy,ops-pod}`
- Containerfiles in `deploy/containerfiles/` (backend, frontend) and `src/operator/images/` (operator components)
- `ops-pod` is the multi-cluster OCP bastionless install execution-environment (EE): `oc`/`openshift-install` + `ansible-core`/`ansible-navigator` + the `troshka.cloud` collection + Redfish/`curl` tooling. Built in the `build-operator` job (`--build-arg OCP_VERSION=<x.y.z>` to pin). Backend resolves the ref from config `ocp.ops_pod_image`. See `src/operator/images/ops-pod/README.md`.

### Registry org move (`redhat-gpte` → `rhpds`)

Images are published under `quay.io/rhpds` as of December 2026. Existing tags in
`quay.io/redhat-gpte` are not rewritten, so copy them before flipping a running
cluster:

```bash
for img in backend frontend operator dnsmasq gateway tools bmc vnc-proxy ops-pod terminal; do
  skopeo copy --all \
    docker://quay.io/redhat-gpte/troshka-$img:production \
    docker://quay.io/rhpds/troshka-$img:production
done
```

Order matters: `operator_updater` and `app_updater` poll the registry for digests
using `app_update.repo` / `IMAGE`; if the new org is empty they report stale
digests and the apply-update action cannot roll forward. The operator and stored
initialization evidence still accept pre-move `quay.io/redhat-gpte/troshka-*`
refs (same component and tag), so custody and restart verification keep working
for objects created before the move. Set the GitHub Actions `QUAY_USERNAME` /
`QUAY_PASSWORD` secrets to a robot account with push access to the `rhpds` org,
and update any cluster pull secrets or Argo CD image lists that named the old org.

## App Update Notification

Admin-visible banner announcing that a newer Troshka backend/frontend is available, plus a one-click apply. Service: `src/backend/app/services/app_updater.py`; router: `src/backend/app/api/updates.py` (prefix `/update`, registered in `main.py`). Mirrors `operator_updater` but targets the app's *own* images in-cluster (pod ServiceAccount) rather than a remote provider cluster.
### Modes
Resolved once at startup by `resolve_mode()`. Config `mode: auto` (default) auto-detects; an explicit `dev`/`image`/`disabled` overrides detection.
- **`dev`** — auto-selected when `auth.oauth_enabled` is false (the canonical dev-mode signal). No polling; status is computed on demand by comparing the newest `*.py` mtime under `src/backend` against the backend process start time (`up_to_date` when nothing changed since start).
- **`image`** — deployed with OAuth on and no ArgoCD label. A daemon thread polls every `poll_interval` seconds, comparing the running pod image digest (label selector `app=troshka-backend` / `app=troshka-frontend`, own namespace) against the registry digest on quay.io for both components. The **comparison tag is auto-detected per component from each running Deployment's image** (`_read_deployment_tag`): the tag after the last `:` in `spec.template.spec.containers[0].image` — e.g. `latest` for dedicated-CI deploys, `production` for production-pinned deploys. Parsing is registry-port- and digest-safe (only the final path segment can carry a tag; `@sha256:` pins and un-tagged refs fall back to `app_update.tag`). `up_to_date` is false only when a component's current and available digests both resolve and differ — digest fetch failures keep the last snapshot, never a false "update available". Also tracks `rolling_out` from Deployment replica readiness.
- **`disabled`** — auto-selected when the backend's own Deployment carries the `argocd.argoproj.io/instance` label (Argo owns updates). Feature is fully off; status returns `{"mode": "disabled"}` and the UI renders nothing.
### Config (`app_update` block in `config.yaml`)
```yaml
app_update:
  mode: auto          # auto | dev | image | disabled
  registry: quay.io
  repo: rhpds
  tag: production      # fallback comparison tag; the tag is normally auto-detected per component from the running Deployment's image (e.g. latest for dedicated CI), and this value is used only when detection fails or the image has no tag
  poll_interval: 300
```
- Env overrides via Dynaconf: `TROSHKA_APP_UPDATE__MODE`, `TROSHKA_APP_UPDATE__TAG`, etc.
- Key is `app_update` (not `update`) to avoid colliding with Dynaconf's `.update()` method.
### Endpoints (both `AdminUser` — 403 for non-admins)
- `GET /api/v1/update/status` — feeds the banner: `{mode, up_to_date, rolling_out, components{backend,frontend:{current,available}}}`.
- `POST /api/v1/update/apply` — mode-specific; returns `400` in `disabled` mode.
### Apply behavior
- **image** — in-cluster rollout-restart of `troshka-backend` and `troshka-frontend` Deployments (patch `kubectl.kubernetes.io/restartedAt` annotation); the repull of the running tag (auto-detected, e.g. `latest` or `production`) picks up the new digest. Also rolls `troshka-worker` and `troshka-tunnel` when present — both run the **backend** image (`app.tunnel_main` for tunnel) and must stay in sync with the API. Returns `{"status": "rolling_out"}`. Requires the `troshka-self-update` Role/RoleBinding bound to the backend ServiceAccount, scoping `get`/`patch` to the named `troshka-backend`/`troshka-frontend`/`troshka-worker`/`troshka-tunnel` deployments plus `get`/`list` on `pods`, and the `POD_NAMESPACE` downward-API env var on the backend Deployment for own-namespace discovery (falls back to the SA namespace file, then `troshka`). Missing RBAC surfaces the k8s `403` to the admin rather than a false success.
- **dev** — spawns a detached `./dev-services.sh restart backend` (`Popen(start_new_session=True)` from repo root); returns `{"status": "restarting"}` before uvicorn is killed. Frontend hot-reloads independently.
### Frontend banner (`src/frontend/src/app/layout.tsx`)
- Admin-only (`user?.role === "admin"`), polls `/update/status` every 60s. When `up_to_date` is false, renders a dismissible info banner in the existing `backendDown` slot with an "Apply update" (image) / "Restart backend" (dev) button; shows "Update in progress" while `rolling_out`. Dismissal persists in `localStorage` keyed by target digest / process-change marker, so a newer update re-shows it.
