# Troshka PROD slowness — Symptom D findings (2026-12-04)

Scope: **general cluster-wide slowness**, excluding the Job Queue admin page itself
(owned by a separate agent). Repo HEAD at investigation time: `2c7158df`
(release `v2026.12.03-194232`). All evidence was gathered **read-only** — no prod
mutation, no enqueues, no scaling, no Redis/DB writes, no secrets printed.

Measurement windows: backend log `--since=90m --timestamps` (n=4,298 lines) and
`--since=26h` (n=97,896 lines); Redis `INFO commandstats` deltas over fixed
10 s / 20 s windows; `pg_stat_activity`/`pg_locks` snapshots; RQ registries via
`rq:wip:<queue>` / `rq:worker:*`; `oc adm top pod`.

---

## 1. Ranked slowness contributors

| # | Contributor | Label | Measured | Where |
|---|---|---|---|---|
| 1 | `/admin/queue-status` walks the **entire 66.7k-key Redis keyspace** on every call, and the page polls it every **5 s** while a call now takes **>30 s** | [page-only] (but global Redis/CPU blast radius) | **13,100 SCAN commands per call** (measured 9,409 / 6,446 during two 30 s calls); **504 SCAN/s = 63 % of all Redis commands** (799 ops/s total); backend CPU **2,180 m** vs 250 m request | `main.py:921` `_collect_inflight_deploys` |
| 2 | **6 of 6 active kubevirt hosts** fail the Ceph capacity exec **every 30 s cycle**; the real error is swallowed by a `None.decode()` bug, and `storage_size_gb` is never refreshed | [cluster-wide] | **6 warnings per cycle, 108/133 cycles**; **665 warnings/h**; 0 successful Ceph reads ⇒ host storage capacity frozen at host-creation values | `providers/kubevirt.py:1825-1862` `_query_ceph_df` |
| 3 | Health poller is **fully serial** and rebuilds **4 new Kubernetes API clients (4 fresh TLS sessions) per host per cycle** | [cluster-wide] | cycle **min 6.10 / p50 10.73 / mean 10.83 / p90 15.4 / max 34.3 s**, **26.5 % duty cycle**; 6 hosts ⇒ ~1.8 s/host; 24 TLS handshakes + 30 REST + 6 execs per cycle | `health_poller.py:638,674,295`; `providers/kubevirt.py:981` `_get_k8s_clients` |
| 4 | **Reconcile retry storm**: 4 cleanups retry forever at ~8 min each, and each attempt is **structurally guaranteed to fail** because the verification scan (150–1,028 s) cannot satisfy a **60 s freshness window** | [cluster-wide] | durations from worker logs: **150, 164, 171, 177, 198, 212, 238, 273, 409, 476, 481, 498, 517, 555, 582, 594, 610, 619, 622, 650, 788, 1028 s** (median ≈ 510 s); **~0.87 core sustained per job**, 5 jobs ⇒ **4.3 cores**; 78 enqueues/90 min = **0.87/min** | `native_cleanup_storage.py:180-212`; `native_origin_custody.py:950` |
| 5 | Reconcile holds **Postgres transactions open across remote Kubernetes I/O** → `idle in transaction` up to **209 s** → lock convoy blocks *unrelated* reads | [cluster-wide] | 5 sessions blocked on `Lock/transactionid`+`Lock/tuple`; chain `519300 → 519356 → 519462/519377`; blocked queries: `native_reporting_targets`, `managed_groups`; `idle_in_transaction_session_timeout=0` | `native_project_namespace_cleanup.py:530` `_retain_inventory` |
| 6 | `native_collection.enabled: false` + both collection workers idle ⇒ **storage evidence can never be refreshed** | [cluster-wide] | `native_collection` queue: depth 0, **started 0, failed 0**; collectors log only `cleaning registries` every 810 s for 26 h | `native_collection_jobs.py:396` |
| 7 | Backend container killed twice (`exit 137`, `reason=Error`) — **not OOM** (727 Mi/2 Gi); consistent with liveness-probe kill under CPU starvation | [infra] | restart 04:52:20Z after 15 h; 2 restarts in 26 h | probe `timeout=1s period=30s failureThreshold=3` |

**Not problems** (do not chase): Postgres connections, Redis capacity/latency,
CPU throttling, worker-replica count, and the Ceph warning as a *cause* of the
11 s cycle.

---

## 2. Q1 — `lifecycle: health_poller: done (11.10s)`

### What one cycle does

`_poller_loop` (`health_poller.py:828`) sleeps `interval_seconds=30`, then calls
`_poll_hosts()` (`:674`) which loads **all** `Host` rows with
`state='active' AND agent_token IS NOT NULL` and iterates them **serially** in one
thread. Non-kubevirt hosts do one HTTP `GET /health` (with a skip-cache). For each
**kubevirt-cluster** host, `_poll_kubevirt_host` (`:295`) does:

| step | call | client |
|---|---|---|
| 1 | `driver.get_host_status()` → `read_namespace(op_ns)` | **new ApiClient #1** |
| 2 | `_read_cluster_network_mtu()` → `get config.openshift.io/v1 networks/cluster` | **new ApiClient #2** |
| 3 | `_refresh_kubevirt_eip_capacity()` → `list metallb ipaddresspools` + `list_service_for_all_namespaces` | **new ApiClient #3** |
| 4 | `_kubevirt_ceph_storage_warnings()` → `list_namespaced_pod(openshift-storage)` + **websocket `oc exec` `ceph df -f json`** | **new ApiClient #4** |

`_get_k8s_clients()` (`providers/kubevirt.py:981`) constructs a **brand-new
`client.Configuration` + `ApiClient` on every call**, so each of the four steps
gets its own urllib3 pool ⇒ **its own TCP+TLS handshake**, and nothing is reused
across hosts or cycles. The `ceph` exec is the only call with a real deadline
(`resp.update(timeout=10)`), and it is *not* what makes the cycle slow (see below).

### Is 11–13 s expected?

Partly — it is **serialisation**, not timeouts.

* There are **6** active kubevirt hosts, not 7 (`ocpv04`'s Host row is
  `state=error`, empty `instance_id`, therefore filtered out). `GET /api/v1/hosts`
  confirms 6 active + 1 error.
* Measured cycle: **median 10.73 s**, mean 10.83 s, p90 15.4 s, **max 34.3 s**
  (8/1,009 cycles ≥ 30 s). Cycle spacing is **40.8 s** (30 s sleep + 10.8 s work),
  i.e. a **26.5 % duty cycle**; the useful sample rate is 88 cycles/h, not 120.
* Warning offsets inside a cycle (measured, 8 sampled cycles) are
  `~0.7 → 1.4 → 4.9 → 5.6 → 6.2 → 6.9 s`: one cluster finishes roughly every
  **0.7–3.5 s**, cleanly serial. The Ceph exec **fails fast** (≈0.5–1 s), so
  `resp.update(timeout=10)` is **not** being hit — no timeout retries.
* Cost per REST call measured against a comparable OpenShift cluster
  (`ocpv-infra01`, 576 services): `read_namespace` 0.07 s, `list_service_for_all_namespaces`
  **0.16 s for 1.1 MB of JSON**, `list namespaced pod` 0.02 s, `list ipaddresspools` 0.02 s.
  Warm in-datacentre that is ~0.3 s/host; prod is **1.8 s/host** because the
  provider clusters are remote and every one of the four clients re-handshakes.

**Verdict:** 11 s is *explained* (6 hosts × 4 cold TLS clients × ~5 REST calls,
serial), and it is avoidable. It is not a timeout, and it is not the Ceph failure.

### Fixes

1. Build **one** `ApiClient` per provider per cycle (cache it on the driver/process
   with a TTL, or hoist `_get_k8s_clients` out of `get_host_status` /
   `_read_cluster_network_mtu` / `get_external_ip_capacity` / `_kubevirt_ceph_storage_warnings`).
   Expected: 24 handshakes/cycle → 6, saving ~3–5 s.
2. Poll kubevirt hosts **concurrently** (`ThreadPoolExecutor(max_workers=4)` around
   the `for host in hosts` loop) — the cycle becomes the slowest host, not the sum.
   Expected: 10.7 s → ~2 s.
3. Replace the per-cycle `list_service_for_all_namespaces` with the MetalLB
   `IPAddressPool.status` / a label-scoped `fieldSelector` list; 1.1 MB of JSON per
   cluster per 30 s is pure waste.
4. Make the interval reflect reality: either raise `interval_seconds` to 60 (the
   data only drives a UI badge) or fix (1)+(2) and keep 30 s.

---

## 3. Q2 — `WARNI Failed to query Ceph storage capacity: 'NoneType' object has no attribute 'decode'`

### Exact site and root cause

`providers/kubevirt.py:1825` `_query_ceph_df()`:

```python
toolbox_pods = core_api.list_namespaced_pod(namespace="openshift-storage",
                                            label_selector="app=rook-ceph-tools")
if not getattr(toolbox_pods, "items", []):
    return None
resp = k8s_stream(core_api.connect_get_namespaced_pod_exec, ...,   # websocket
                  command=["ceph", "df", "-f", "json"], _preload_content=False)
...
except Exception as e:
    logger.warning(f"Failed to query Ceph storage capacity: {e}")   # line 1862
```

The exception is **not** a Ceph or JSON error. It is raised inside the Kubernetes
Python client while it is formatting a *different*, underlying error:

`kubernetes/client/api_client.py:190`

```python
except ApiException as e:
    e.body = e.body.decode('utf-8') if six.PY3 else e.body
    raise e
```

`e.body` is **`None`** for a websocket request (the API server rejected/aborted the
`pods/exec` upgrade and there is no HTTP response body to read), so the client
itself raises `AttributeError: 'NoneType' object has no attribute 'decode'`. The
**original `ApiException` — the one that says 403 / 404 / "pod is terminating" /
"unable to upgrade connection" — is destroyed** and only the AttributeError
survives into our `logger.warning`.

So: **`None` is `ApiException.body`.** We are not looking at a `None` Ceph
document, a `None` stdout, or a bad JSON payload — the `decode` call belongs to
`api_client.py`, not to Troshka.

This is the same class of failure already diagnosed in this very file for
`_kubevirt_ws_pod_exec` (`providers/kubevirt.py:3842-3873`, comment: *"raises
AttributeError('NoneType' object has no attribute 'decode') when the websocket
yields no body"*). `_query_ceph_df` simply never got the hardened helper.

### Frequency

* **6 warnings per poller cycle** — measured distribution over 133 cycles:
  `{6: 108, 12: 14, 18: 7, 24: 1, 13: 1, 17: 1, 0: 1}`. The multiples of 6 are
  cycles where a browser also loaded `GET /api/v1/hosts` (which calls
  `_get_ceph_storage` → the same function, once per kubevirt host).
* Base rate: **665 warnings/h** over the 90-minute window; **7,611 occurrences**
  in the current backend container's log.
* Since there are exactly **6** pollable kubevirt hosts and we see **6** failures
  per cycle, **100 % of Ceph capacity queries fail, on every cycle, on every
  cluster.** No cluster is succeeding.

### User-visible degradation

| path | effect |
|---|---|
| `Hosts` page Ceph column (`api/hosts.py:198 _get_ceph_storage`) | returns `None` → storage shown as unknown |
| `host.storage_size_gb` (`providers/kubevirt.py:2641` in `provision_host`) | set once at host registration (`250,346 GB` for ocpv01/02, `208,657 GB` for ocpv06–09) and **never refreshed**; `sync_host_capacity` only recomputes *used* vCPU/RAM |
| `host.storage_warnings` (nav/Hosts red badge) | never populated → a cluster at 95 % Ceph can never turn red. **Silent capacity-exhaustion risk** |
| placement / quota that reads free Ceph space | frozen values |
| delete verification | see below |

### Correlation with the storage-coverage cleanup failures

Same dependency, different transport. Both need a live, authorized
`rook-ceph-tools` pod:

* capacity: python client websocket `ceph df` through `app=rook-ceph-tools`
* teardown coverage: `ToolboxBackend` pins `pod_uid`+`container` and runs
  `oc --kubeconfig=<pin> exec -n <ns> <pod> -- timeout --kill-after=2s 45s ceph/rbd …`
  (`kubevirt_storage_transport.py:370-418`); `_verify()` raises
  `ValueError("toolbox identity changed")` if the pod was replaced
  (`kubevirt_storage_transport.py:366-375`).

Because the AttributeError **masks the real reason**, we cannot yet say whether the
toolbox pod is missing, was rolled (identity changed), or the exec is forbidden.
**That is the single highest-value thing to fix here: it is currently impossible to
diagnose the storage-coverage failures from the logs at all.**

### Fixes

1. Wrap the exec in the existing hardened helper, or catch the masking error:

```python
except AttributeError as e:            # kubernetes client masks ApiException.body=None
    logger.warning("Ceph df exec failed (client masked the real error): %s", e)
    return None
```

   Better: call `k8s_stream(...)` on a client whose `ApiException` we can inspect,
   or use `_kubevirt_ws_pod_exec` (`providers/kubevirt.py:3842`) which already
   retries this exact AttributeError and raises a clean `RuntimeError`.
2. Stop querying Ceph **per health cycle per cluster**: it is a UI badge. Cache for
   300 s (keyed per provider) and refresh on demand when the Hosts page is opened.
3. Log the toolbox pod identity once per cycle at DEBUG (`pod_name`, `uid`,
   `phase`) so a future incident is diagnosable.

---

## 4. Q3 — where the ~8 minutes go in `reconcile`

### Config / timeout chain (verified)

* `CLEANUP_JOB_TIMEOUT = 1200` (`native_project_namespace_cleanup.py:32`), passed as
  `job_timeout=` at `:67`, `:221`, `:1184`. Confirmed in Redis: every in-flight job
  hash has `timeout: 1200`.
* `enqueue_job()` default is `job_timeout=7200` (`core/redis.py:264`); the reconcile
  callers override with 1200, so **1200 s is not the limiter — the job dies at ~500 s
  on its own exception**, 700 s before RQ would interrupt.
* Prod ConfigMap `troshka-config`: `native_origin.verification_timeout_seconds: 900`,
  `native_origin.command_timeout_seconds: 45`, `native_collection.enabled: false`,
  `native_collection.job_timeout_seconds: 900`, `provider_slots: 2`, `interval_seconds: 60`.

### The attempt, step by step

`reconcile(cleanup_id)` → `_reconcile` → `advance()` (`:861`) →
`_ensure_teardown_coverage()` (`:975`) → `recover()` (`native_cleanup_storage.py:180`):

| # | step | cost |
|---|---|---|
| 1 | `_retain_inventory` → `_required_inventory(api, ns)` — 1 LIST per kind (`PVC`, `VolumeSnapshot`, `*OWN_KINDS`) | remote, **inside an open DB transaction** |
| 2 | `custody.prepare()` (DB) + `db.commit()` | ms |
| 3 | **`custody.verify_configured(prepared)`** → `_verify_configured` (`native_origin_custody.py:618`) builds `CollectionLimits(command_timeout_seconds=45, scan_timeout_seconds=900)`, `deadline = monotonic() + 900`, then `KubernetesReader` reads **all cluster PVs**, **all VolumeSnapshotContents**, and calls `resolve_csi` **once per PV** — each one an `oc exec … timeout 45s rbd/ceph …` **subprocess** | **this is the 150–1,028 s** |
| 4 | `api.new_observation()` + `_required_inventory` again (fence recheck) | remote |
| 5 | `custody.apply(db, verified)` (`native_origin_custody.py:~950`) | ms |

Step 5 contains:

```python
require(0 <= (datetime.now(UTC) - enrollment.utc(value.verified_at)).total_seconds() <= 60,
        "Origin verification must be fresh")
```

### Why every attempt fails, deterministically

`verified_at` is stamped at the **start** of the scan (step 3). The scan takes
**150–1,028 s** (median ≈ 510 s). The freshness window is **60 s**. Therefore
`apply()` rejects the result on essentially **every** run, with
`ValueError: Origin verification must be fresh`, which `_reconcile`'s handler
rewrites to the generic
`"Namespace cleanup or storage evidence remains unavailable; retry required"`
(`native_project_namespace_cleanup.py:1152`).

Observed phase distribution right now (`native_project_namespace_cleanups`, 60 rows /
53 finalized / 7 open): **4 × `fencing` "Namespace cleanup or storage evidence remains
unavailable"** (the freshness bug), **2 × `fencing` "Verified storage coverage required
before destructive cleanup"** (hard PVC/producer debt, `native_teardown_map.py:210`),
**1 × `vm_delete_requested` "Native origin inventory API unavailable"`
(`native_origin_namespace_cleanup.py:89`).

### CPU-bound or remote-bound?

Both, and the CPU share is the surprise.

* Measured per-attempt durations (worker pod logs, START→FAIL pairs, last 4 h):
  **150, 164, 171, 177, 198, 212, 238, 273, 409, 476, 481, 498, 517, 555, 582, 594,
  610, 619, 622, 650, 788, 1,028 s** — median ≈ 510 s. This matches the incident
  note ("started 22:25:45, failed 22:33:22" = 457 s).
* `oc adm top pod`: the in-flight reconcile pods burn **811 / 850 / 870 / 890 / 892 m**
  each — **4.3 cores** across 5 pods. A pure remote wait would be ~1 m. The CPU is the
  per-PV `oc exec` fan-out (one `oc` subprocess, one TLS+SPDY upgrade and one
  `ceph/rbd` invocation per PV) plus repeated `digest()`/`model_validate()` over the
  inventory on every pass.
* Redis/DB are not the bottleneck for the job itself (~1.2 enqueues/min, a handful of
  transactions per attempt) — but see Q5 for the lock side-effects.

### Historical vs current — the shape changed on 2026-12-03

The 32,379 failed jobs in `rq:failed:project_lifecycle` have **median duration 1 s**
(p50 1, p90 7, only 4.3 % > 120 s, 0.4 % > 600 s), i.e. the historic storm was
**fast-failing** (`FileNotFoundError: missing collection pins` → soft error → `seal()`
→ hard debt), not 8-minute scans. Today's attempts are 8-minute scans. The install
that changed the shape is the collection profile injection: the backend/worker pod
spec now carries init containers `prepare-collection-cli` (copies `oc` to
`/opt/collection-bin`) and `prepare-collection-config`, and `PATH` starts with
`/opt/collection-bin`. With pins present, `recover()` now reaches
`verify_configured()` instead of short-circuiting — which is exactly when the 900 s
scan and the 60 s freshness veto start biting.

### Fixes (in priority order)

1. **Make the freshness window cover the scan.** Stamp `verified_at` at the **end** of
   `verify_configured`, or scope the 60 s window to "the verification we just
   performed" rather than wall-clock age. This alone converts 4 permanently-stuck
   cleanups into one-shot successes.
2. **Do not do a full-cluster PV/VSC scan to verify one namespace.** Restrict the
   inventory to `prepared.pins`/enrolled roots and the target namespace, and reuse the
   collector's already-enumerated binding ledger instead of re-reading the cluster.
3. **Cap the per-PV exec fan-out** (batch `rbd ls`/`ceph` per pool, ≤ N concurrent
   execs, hard wall-clock budget ≪ job_timeout), and lower
   `verification_timeout_seconds` from 900 to something that cannot outlive the
   freshness contract.
4. **Fix Q6 first** (enable collection): until the collector refreshes storage
   evidence, every reconcile attempt must recompute it from scratch.

---

## 5. Q4 — is 100 worker replicas a load source?

### Sizing logic (what is and is not checked)

`worker_scaling.compute_max_workers()` (`worker_scaling.py:16`) derives
`max_workers` **purely from the Postgres connection budget**:

```
budget = 264 (max_connections) - 10 (reserve) - 1*30 (backend 10+20)
         - 2*2 (collection) - 1*2 (readiness) = 218
max_workers = 218 // 2 (worker pool_size 2 + overflow 0) = 109
```

That reproduces the reported `max_workers: 109` exactly. **There is no load-based
sanity check anywhere** — nothing looks at queue depth, job arrival rate, or worker
utilisation. The 100 replicas are a hard-coded Helm default
(`deploy/helm/values.yaml:278  worker: replicas: 100`) justified only by the comment
*"Each RQ worker runs one job at a time, so a tiny pool is plenty."*

### Is the fleet idle? Yes — 3.5 %

| metric | value |
|---|---|
| registered RQ workers | 103 (100 lifecycle + 2 collection + 1 readiness) |
| worker states | **96 idle, 7 busy** |
| queue depth | `project_lifecycle` 0, `native_collection` 0, `native_cleanup` 0, `native_readiness` 0, `host_lifecycle` 0, `default` 0 |
| aggregate `total_working_time` | 93.8 h over a 103 × 26 h fleet = **3.50 % duty cycle** |
| mean `total_working_time` per worker | 3,278 s in 26 h |
| CPU (`oc adm top pod`) | 4,329 m total, of which **~4.3 cores in 5 busy pods**; the other 95 pods total ≈ **30 m** |
| memory | 24,066 MiB across 100 pods (avg 240 MiB), limit 2 Gi each |

### Quantified per-worker Redis cost

Measured with the admin page **closed** (so the numbers are the fleet, not the page),
`INFO commandstats` delta over 20 s:

```
total 122 ops/s
  HGETALL  92.0/s
  EXISTS   15.0/s
  GET       8.9/s
  HSET      1.3/s   EXPIRE 1.0/s   ZADD 0.6/s   PING 0.4/s ...
connected_clients 359   blocked_clients 96
```

* **≈122 ops/s for the entire idle fleet ⇒ ~1.2 ops/s per worker.** `blocked_clients=96`
  confirms the idle workers sit in a single blocking `BLPOP` (one command, then wait —
  `cmdstat_blpop` measures ~0/s), so the "each worker polls a queue" fear is **not**
  what is happening on RQ 2.12; the cost is the pubsub/heartbeat connection
  (~412 `subscribe`/`ping` clients) plus job-hash reads.
* The dominant 92 HGETALL/s ≈ **13/s per in-flight reconcile**, i.e. the *busy* jobs'
  metadata/checkpoint reads, not the idle fleet.
* `clean_registries()` runs **every 810 s per worker per queue** (measured from worker
  and collection-worker logs). 100 workers × 3 queues / 810 s ≈ **0.37 calls/s**, each
  a `ZREMRANGEBYSCORE` + `LLEN` — noise.
* **Redis itself is healthy:** 207 MB used, `maxmemory 0`, no eviction, sub-ms
  latencies, 22 mCPU.

**Verdict:** 100 replicas is **not** a meaningful Redis or DB load source
(~122 ops/s and 53/264 DB connections), and it is **not** CPU load when idle
(~30 m for 95 pods). It *is* over-provisioned by ~14× against observed demand
(≤ 7 concurrent jobs) and it reserves 200 GiB of scheduling headroom plus 200
potential DB connections, which is what forces `max_connections=264` and the whole
connection-budget apparatus. Keep it only if burst capacity is expected; otherwise
bind `worker.replicas` to queue depth.

### DB connection note (correcting a common assumption)

Workers set `TROSHKA_DATABASE__POOL_SIZE=2`, `MAX_OVERFLOW=0`, and SQLAlchemy pools
are **lazy**: measured `pg_stat_activity` has **53 client backends** (42 idle, 6
active, 5 idle-in-transaction) with 100 worker pods running. The fleet therefore does
**not** hold 200 connections in practice — the budget is worst-case only.

---

## 6. Q5 — is Postgres contributing?

```
select count(*), state from pg_stat_activity group by 2
  45 idle | 5 null(bg) | 5 active | 2 idle in transaction      (later: 42/6/5 of 53 client backends)
SHOW max_connections = 264
shared_buffers = 512 MB | work_mem = 4 MB | effective_cache_size = 1 GB
statement_timeout = 0 | idle_in_transaction_session_timeout = 0
```

* **Connection pressure: no.** 53/264 (20 %). `pg_stat_statements` is **not
  installed**, so no query-level stats exist — that is itself worth enabling.
* **Lock pressure: yes, and it is caused by the cleanup path.** Sampled chain:

```
pid 519300  idle in transaction  209 s   (last stmt: SELECT native_project_namespace_cleanups…)
  └─ blocks 519356  active  Lock/transactionid  181 s   SELECT native_reporting_targets…
       ├─ blocks 519462  active  Lock/tuple  139 s
       └─ blocks 519377  active  Lock/tuple  145 s
  └─ blocks 519322  active  Lock/transactionid  36 s   SELECT managed_groups…
       └─ blocks 519453  active Lock/tuple  24 s
```

  A single `idle in transaction` session opened by a reconcile worker serialises
  **unrelated** reporting/group reads for **minutes**. Five sessions were blocked at
  the time of sampling, and `idle_in_transaction_session_timeout = 0` means nothing
  ever reaps them.
* Mechanism: `_retain_inventory` (`native_project_namespace_cleanup.py:530`) calls
  `_inventory_evidence(db, work)` (opens a transaction) and then
  `_required_inventory(api, …)` — **remote Kubernetes LISTs while the transaction is
  open**. Same shape in `_ensure_teardown_coverage` → `seal()`.
* Postgres also fired `Readiness probe failed: command timed out` 43 min before
  sampling — the exec-based probe is feeling the same contention.

**Fix:** perform remote observations **outside** any DB transaction (snapshot the
rows needed, `db.commit()`/close, do the remote reads, reopen), and set
`idle_in_transaction_session_timeout = 60s` as a guard. Also enable
`pg_stat_statements`.

---

## 7. Q6 — pods, throttling, restarts

* `deploy/troshka-backend`: requests `cpu 250m / mem 512Mi`, limits **`memory 2Gi` only
  — no CPU limit**. `deploy/troshka-worker`: requests `cpu 250m / mem 512Mi`, limits
  `memory 2Gi` only. ⇒ **CFS CPU throttling is structurally impossible**; nothing is
  being throttled. The trade-off is that a run-away workload can consume whole cores
  (see `2,180 m` backend, `4.3` cores of reconcile).
* Backend pod `troshka-backend-64d5b7f479-pcz8t`: `restarts=2`, last state
  `terminated{exitCode:137, reason:"Error", startedAt:2026-12-03T19:50:19Z,
  finishedAt:2026-12-04T10:52:20Z}` — i.e. **SIGKILL after 15 h**, not `OOMKilled`.
  Live memory is **727 MiB against a 2 Gi limit** (`oc adm top pod`), so OOM is not
  plausible. The liveness probe is `http-get :8200/api/v1/health, timeout=1s,
  period=30s, failureThreshold=3`, and `/api/v1/health` is a **sync `def`**
  (`main.py:829`) that runs in the anyio threadpool and must win the GIL against
  ~8 concurrent full-keyspace SCAN loops (contributor #1) at 2.18 cores. Three
  consecutive 1 s timeouts ⇒ kubelet SIGKILL ⇒ `exit 137 / reason Error`.
  **Probable liveness-probe kill from CPU/GIL starvation; not proven** — namespace
  events have a 1 h TTL and the kill is 11 h old, and `oc exec` is Unauthorized so the
  previous container's cgroup counters are unreachable.
* Only one event exists in the namespace at sampling time (postgres readiness timeout).
  `oc get events` for OOM/evict: **none**.
* Nodes are not saturated: `ceph0X` 79.5 cores / `worker0X` 95.5 cores allocatable;
  6.5 cores of Troshka load is nothing.

**Fixes:** raise the liveness `timeoutSeconds` to 5 and `failureThreshold` to 4 (a 1 s
budget for a FastAPI handler is far too tight), and add a startup probe. Fixing
contributor #1 removes the starvation in the first place.

---

## 8. What is NOT a problem (explicitly)

| Suspect | Verdict | Evidence |
|---|---|---|
| Redis capacity / eviction / persistence | healthy | 207 MB, `maxmemory 0`, no eviction, p50 1 µs |
| Redis "instantaneous_ops_per_sec ≈ 100" (from the incident note) | **invalid measurement** — the tunnel is not a valid ops/sec gauge | `INFO commandstats` deltas: **122 ops/s idle**, **725–799 ops/s** with the admin page open; `INFO stats` instantaneous read 10,178 during a burst |
| Postgres connections exhausted | no | 53/264 |
| CPU throttling | impossible — no CPU limits set | `oc describe deploy` |
| 100 worker replicas hammering Redis/DB | no | 1.2 ops/s/worker; workers open DB connections only while running a job |
| `clean_registries()` | negligible | 0.37 calls/s fleet-wide; 810 s interval |
| The Ceph `decode` warning **causing** the 11 s health cycle | no — the exec fails fast (~0.5–1 s) | warning offsets 0.7–6.9 s inside an 10.7 s cycle |
| The 900 s `verification_timeout_seconds` being *hit* | no — scans finish in 150–1,028 s, then fail the 60 s check | job durations |
| `job_timeout=1200` being hit | no — jobs die at ~500 s on their own exception | job hashes `timeout: 1200`; observed 150–1,028 s |
| The 32 k failed-job backlog being 8-minute scans | no — median **1 s**; the 8-minute shape is new (post 2026-12-03 pins mount) | RQ job hashes |
| `troshka-s4` using 13.6 GiB | unrelated (object store) | `oc adm top` |
| Node saturation | no | 79.5/95.5 cores allocatable vs ~7 cores of load |

---

## 9. Consolidated recommendation order

1. **[cluster-wide] Fix the 60 s freshness veto** in `native_origin_custody.apply()`
   (stamp `verified_at` at scan end). Unblocks 4 stuck deletes; removes ~4.3 cores of
   perpetual reconcile load and the DB lock convoy.
2. **[cluster-wide] Enable `native_collection` again** (or accept that coverage can
   never be refreshed and mark the 7 cleanups as permanently blocked). Nothing else in
   the storage-evidence chain can work while it is `false`.
3. **[cluster-wide] Stop masking the exec error** in `_query_ceph_df` so the toolbox
   failure that blocks both the Ceph badge and storage coverage becomes diagnosable;
   then cache Ceph df for 300 s.
4. **[cluster-wide] Do remote Kubernetes I/O outside DB transactions**; set
   `idle_in_transaction_session_timeout`; enable `pg_stat_statements`.
5. **[cluster-wide] De-serialise + client-cache the health poller** (one ApiClient per
   provider per cycle, concurrent host polls): 10.7 s → ~2 s. Optionally raise
   `health.interval_seconds` to 60.
6. **[page-only]** Remove the keyspace `SCAN` from `/admin/queue-status` (an index is
   already being prepared in this worktree) **and** fix the 5 s-poll / 30 s-response
   pile-up (server-side deadline, or skip a tick while one request is in flight).
   This is also the likely cause of the backend liveness kills.
7. **[infra]** Liveness probe `timeoutSeconds>=5`, `failureThreshold>=4`, add a startup
   probe; keep `p99` GC/CPU headroom in mind before scaling the fleet up further.
8. **Right-size** `worker.replicas` (100 → demand-based) once (1)–(5) are in: at 3.5 %
   duty cycle the fleet is 14× over-provisioned and its worst-case connection budget is
   what forces `max_connections=264`.

---

## Appendix — how each number was obtained (read-only)

```bash
# health poller cadence and duration
oc logs -n troshka deploy/troshka-backend --timestamps --since=90m \
  | grep -E 'health_poller: (begin|done)'
# Ceph warning rate and per-cycle count
oc logs ... | grep -c 'Failed to query Ceph storage capacity'
# reconcile durations
oc logs -n troshka pod/troshka-worker-<x> --timestamps --since=4h \
  | grep -E '>> START|<< FAIL'
# fleet state / queue depth
redis> SMEMBERS rq:workers ; HGET rq:worker:* state ; ZCARD rq:wip:project_lifecycle
# Redis command mix (valid method — fixed window, not instantaneous)
redis> INFO commandstats   # diff over 10/20 s
# DB
psql> select count(*), state from pg_stat_activity group by 2;
psql> select pid, state, wait_event_type, pg_blocking_pids(pid), xact_start from pg_stat_activity;
# pod resources / throttling / restarts
oc adm top pod -n troshka ; oc describe pod troshka-backend-<x> -n troshka
```

No prod writes, no enqueues, no retries, no scaling, no `oc apply/patch/exec`.
