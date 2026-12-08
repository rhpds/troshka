"use client";

import ModalBackdrop from "@/components/ModalBackdrop";

import React, { useEffect, useRef, useState } from "react";
import { useCanvasStore, type ClusterConfig } from "@/stores/canvasStore";

/**
 * Per-cluster OCP install log + status modal, opened from a cluster box's
 * "Log" button (store `clusterLogTarget`). Polls
 * `GET /projects/{id}/ocp/install-log?cluster=<key>` while open so the log and
 * derived status update live during the (long) agent-based install.
 */
// Ordered agent-based install stages, each recognised by a marker in the ops-pod
// install log. Derived from the log (not the bastion health monitor, which does
// not run for pod/bastionless installs), so the checklist progresses live from
// "building ISO" all the way to "install complete".
type InstallStage = { label: string; re: Pick<RegExp, "test"> };

function operatorStagePresent(log: string): boolean {
  return log.split("\n").some(line =>
    !/waiting for the cluster to initialize/i.test(line) &&
    /Working towards|Could not update|Cluster operators/i.test(line));
}

const INSTALL_STAGES: InstallStage[] = [
  { label: "Fetching release image", re: /Fetching image from OCP release|Extracting base ISO|internal constant for release image/i },
  { label: "Building agent ISO", re: /Fetching Agent Installer ISO|Generating.*ISO/i },
  { label: "Agent ISO ready", re: /Generated ISO|Agent ISO created/i },
  { label: "Net booting node", re: /Serving via HTTP|Booting nodes|InsertMedia|ForceRestart|Waiting for cluster install/i },
  { label: "Node installing", re: /reached installation stage|to installing|preparing-for-installation|preparing-successful/i },
  { label: "Writing image to disk", re: /Writing image to disk/i },
  { label: "Bootstrap Kube API", re: /Waiting for bootkube|Bootstrap Kube API Initialized/i },
  { label: "Waiting for the cluster to initialize", re: /waiting for the cluster to initialize/i },
  // Initialization messages also contain CVO progress/operator details. Only
  // separate operator messages should advance past cluster initialization.
  { label: "Cluster operators", re: { test: operatorStagePresent } },
  { label: "Install complete", re: /install complete|Cluster is installed|Install is complete|installation completed/i },
];

// SNO + deferred workers: control plane installs first; workers join after via
// ``oc adm node-image create`` (see join_deferred_workers.py breadcrumbs).
const WORKER_JOIN_STAGES: { label: string; re: RegExp }[] = [
  { label: "Joining worker nodes", re: /joining \d+ deferred worker/i },
  { label: "Building worker ISO", re: /node-image create for/i },
  { label: "Booting worker nodes", re: /Node ISO URL|net-booting worker/i },
  {
    label: "Worker nodes joined",
    re: /deferred workers joined/i,
  },
  {
    label: "Worker nodes converged",
    re: /deferred workers converged/i,
  },
];

// PATTERN (recert) deploys don't reinstall — the disks are already installed and
// were recerted offline (kubelet-PKI wipe), then the ops pod recerts online. The
// steps are completely different from a fresh agent install, matched against the
// recert block's breadcrumbs (ops_pod_install._recert_cluster_block + the backend
// delivery thread's log lines). Selected when the log carries the "(recert)" marker.
const RECERT_STAGES: { label: string; re: RegExp }[] = [
  { label: "Waiting for control-plane API", re: /waiting for the control-plane API|Waiting for cluster installation to complete/i },
  { label: "Extracting admin kubeconfig", re: /extracting admin kubeconfig|admin kubeconfig received/i },
  { label: "Approving CSRs", re: /approving pending CSRs|approving CSRs:/i },
  { label: "Cluster operators", re: /waiting for cluster operators|waiting on operators/i },
  { label: "Recert complete", re: /install complete/i },
];

export function clusterHasDeferredWorkers(cluster?: ClusterConfig): boolean {
  return cluster?.type === "sno" && (cluster?.workers ?? 0) > 0;
}

function deferredWorkersInLog(log: string): boolean {
  return /joining \d+ deferred worker|node-image create for|deferred workers joined|deferred workers converged|deferred workers Ready:|waiting for worker/i.test(
    log,
  );
}

/** Pattern deploys recert (never reinstall); the ops-pod log carries "(recert)". */
export function stagesFor(
  log: string,
  cluster?: ClusterConfig,
): InstallStage[] {
  if (/\(recert\)/i.test(log)) return RECERT_STAGES;
  if (clusterHasDeferredWorkers(cluster) || deferredWorkersInLog(log)) {
    const snoComplete = INSTALL_STAGES.at(-1)!;
    return [...INSTALL_STAGES.slice(0, -1), snoComplete, ...WORKER_JOIN_STAGES];
  }
  return INSTALL_STAGES;
}

type StageState = "done" | "active" | "pending" | "failed";

function hasTaggedMessage(log: string, message: string, strictTag = false): boolean {
  return log.toLowerCase().split("\n").some(line => {
    const end = line.indexOf(`] ${message}`);
    if (end < 0) return false;
    const start = line.lastIndexOf("[", end);
    if (!strictTag) return start >= 0;
    return start >= 0 && end > start + 1 && line.indexOf("]", start) === end;
  });
}

/** True when the install log (or backend status) indicates a terminal failure. */
export function installLogIndicatesFailure(
  log: string,
  clusterStatus?: string | null,
): boolean {
  if (clusterStatus === "error") return true;
  if (/level=fatal|worker join timed out/i.test(log) || hasTaggedMessage(log, "install failed")) {
    return true;
  }
  if (/error: cannot create pod/i.test(log)) return true;
  if (hasTaggedMessage(log, "restart failed:")) return true;
  // Terminal worker-join failure (not a retry breadcrumb).
  return hasTaggedMessage(log, "node-image create failed for ", true) && !/retrying in \d+s/i.test(log);
}

/** True when openshift-install wait-for is looping without making install progress. */
export function installLogIndicatesStuck(log: string): boolean {
  // Only after ISO net-boot + wait-for starts — not during create-image or node boot.
  if (!/Waiting for cluster installation to complete/i.test(log)) {
    return false;
  }
  const initWaits = log.match(/Waiting for cluster install to initialize/gi);
  // 15 × 30s ≈ 7.5 min in the init loop; early lines are normal while the node installs.
  return (initWaits?.length ?? 0) >= 15;
}

function fmtElapsed(total: number): string {
  return `${Math.floor(total / 60)}m ${(total % 60).toString().padStart(2, "0")}s`;
}

/** Operators still initializing, from the newest "Cluster operators X, Y are not
 *  available" line. (The "N of M done (P%)" figure openshift-install prints is
 *  intentionally ignored — it oscillates wildly as manifests retry.) */
function parseOperators(log: string): { pending: string[] } {
  let pending: string[] = [];
  for (const line of log.split("\n")) {
    const op = /Cluster operators? (.+?) (?:is|are) not available/i.exec(line);
    if (op) {
      pending = op[1]
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
    }
    // recert block breadcrumb: "waiting on operators: monitoring console" (or
    // "none"). Stop at "(" so a trailing "(console http=200)" from older logs
    // isn't wrongly split into fake operator names.
    const marker = "waiting on operators:";
    const markerIndex = line.toLowerCase().indexOf(marker);
    if (markerIndex >= 0) {
      const v = line.slice(markerIndex + marker.length).split("(", 1)[0].trim();
      if (!v) continue;
      pending = v === "none" ? [] : v.split(/\s+/).filter(Boolean);
    }
  }
  return { pending };
}

/** Latest worker Ready count from poll breadcrumbs. */
export function parseWorkerReady(log: string): { ready: number; expected: number } | null {
  let last: { ready: number; expected: number } | null = null;
  for (const line of log.split("\n")) {
    const m =
      /deferred workers Ready:\s*(\d+)\/(\d+)/i.exec(line) ||
      /workers stabilizing:\s*(\d+)\/(\d+)/i.exec(line) ||
      /worker nodes Ready:\s*(\d+)\/(\d+)/i.exec(line);
    if (m) last = { ready: Number.parseInt(m[1], 10), expected: Number.parseInt(m[2], 10) };
  }
  return last;
}

export function workerStageLabel(label: string, state: StageState): string {
  if (label !== "Worker nodes converged") return label;
  if (state === "active") return "Workers stabilizing";
  return state === "done" ? "Workers ready" : "Worker stability check";
}

export function deriveStages(
  log: string,
  cluster?: ClusterConfig,
  failed = false,
  clusterStatus?: string | null,
): { label: string; state: StageState }[] {
  const stages = stagesFor(log, cluster);
  let last = -1;
  stages.forEach((s, i) => {
    if (s.re.test(log)) last = i;
  });
  const completeIdx = stages.length - 1;
  const workersJoined = /deferred workers joined/i.test(log);
  const workersConverged = /deferred workers converged/i.test(log);
  const workersReadyPoll = /deferred workers Ready:|workers stabilizing:/i.test(log);
  const clusterReady = clusterStatus === "ready";
  return stages.map((s, i) => {
    let state: StageState = "pending";
    if (
      clusterReady &&
      workersJoined &&
      (s.label === "Worker nodes joined" || s.label === "Worker nodes converged")
    ) {
      state = "done";
    } else if (
      s.label === "Worker nodes joined" &&
      workersJoined &&
      !workersConverged
    ) {
      state = "done";
    } else if (
      s.label === "Worker nodes converged" &&
      workersJoined &&
      !workersConverged
    ) {
      state = "active";
    } else if (
      s.label === "Worker nodes joined" &&
      workersReadyPoll &&
      !workersJoined
    ) {
      state = "active";
    } else if (
      s.label === "Booting worker nodes" &&
      workersReadyPoll &&
      !workersJoined
    ) {
      state = "done";
    } else if (i < last || (i === last && last === completeIdx)) {
      state = "done";
    } else if (i === last) {
      state = "active";
    }
    if (failed && state === "active") {
      state = "failed";
    }
    return { label: s.label, state };
  });
}

export function openClusterInstallLogWindow(
  projectId: string,
  clusterKey: string,
  name: string,
): void {
  const winName = `installlog_${projectId.replaceAll("-", "")}_${clusterKey.replaceAll(/[^a-zA-Z0-9]/g, "")}`;
  window.open(
    `/console/install-log?project=${encodeURIComponent(projectId)}&cluster=${encodeURIComponent(clusterKey)}&name=${encodeURIComponent(name)}`,
    winName,
    "width=1100,height=800,menubar=no,toolbar=no,location=no",
  );
}

export type ClusterInstallLogPanelProps = {
  projectId: string;
  clusterKey: string;
  clusterName: string;
  cluster?: ClusterConfig;
  nodes?: ReturnType<typeof useCanvasStore.getState>["nodes"];
  standalone?: boolean;
  onClose?: () => void;
  onPopOut?: () => void;
};

type InstallLogResponse = {
  output?: string;
  install_via?: string;
  cluster_status?: string;
  deploy_started_at?: number;
  install_started_at?: number;
  ocp_install_elapsed?: number;
  ocp_control_plane_usable_elapsed?: number;
  kubeadmin_password?: string;
  kubeconfig_available?: boolean;
  vm_name?: string;
};

function installStatusBadge(flags: { cancelling: boolean; failed: boolean; stuck: boolean; installed: boolean; isRecert: boolean }) {
  if (flags.cancelling) return { label: "Cancelling", fg: "#fbbf24", bg: "rgba(251,191,36,0.14)", bd: "rgba(251,191,36,0.45)" };
  if (flags.failed) return { label: "Error", fg: "#f87171", bg: "rgba(248,113,113,0.14)", bd: "rgba(248,113,113,0.45)" };
  if (flags.stuck) return { label: "Stuck", fg: "#fb923c", bg: "rgba(251,146,60,0.14)", bd: "rgba(251,146,60,0.45)" };
  if (flags.installed) return { label: flags.isRecert ? "Re-Certified" : "Complete", fg: "#4ade80", bg: "rgba(74,222,128,0.14)", bd: "rgba(74,222,128,0.45)" };
  if (flags.isRecert) return { label: "Re-Certing", fg: "#c084fc", bg: "rgba(192,132,252,0.14)", bd: "rgba(192,132,252,0.45)" };
  return { label: "Installing", fg: "#60a5fa", bg: "rgba(96,165,250,0.14)", bd: "rgba(96,165,250,0.45)" };
}

function elapsedSince(base: number | null, now: number): number | null {
  return base == null ? null : Math.max(0, Math.floor(now / 1000 - base));
}

const STAGE_COLORS: Record<StageState, string> = {
  done: "var(--pf-t--global--text--color--regular)",
  failed: "#f87171",
  active: "#22d3ee",
  pending: "var(--pf-t--global--text--color--subtle)",
};

function StageIcon({ state }: Readonly<{ state: StageState }>) {
  if (state === "done") return <span style={{ color: "#4ade80" }}>✓</span>;
  if (state === "failed") return <span style={{ color: "#f87171" }}>✗</span>;
  if (state === "active") return <span className="project-btn-spinner" style={{ width: 10, height: 10, display: "inline-block", verticalAlign: "middle" }} />;
  return <span style={{ color: "var(--troshka-text-dim, #64748b)" }}>○</span>;
}

function installLoadingText(restarting: boolean, loading: boolean): string {
  if (restarting) return "Restarting install…";
  return loading ? "Loading install log…" : "No install log yet.";
}

export function ClusterInstallLogPanel({
  projectId,
  clusterKey,
  clusterName,
  cluster: clusterProp,
  nodes: nodesProp,
  standalone = false,
  onClose,
  onPopOut,
}: Readonly<ClusterInstallLogPanelProps>) {
  const [resolvedCluster, setResolvedCluster] = useState<ClusterConfig | undefined>(clusterProp);
  const [resolvedNodes, setResolvedNodes] = useState(nodesProp);
  const [resolvedProjectName, setResolvedProjectName] = useState("");
  const displayProjectName = resolvedProjectName || projectId;
  const displayClusterName = resolvedCluster?.name?.trim() || clusterName.trim() || clusterKey;
  const panelIdentity = [displayProjectName, displayClusterName].filter(Boolean).join(": ");
  const panelTitle = `${panelIdentity} — Status & Log`;
  const [log, setLog] = useState("");
  const [clusterStatus, setClusterStatus] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [revealPw, setRevealPw] = useState(false);
  // Timer basis: per-attempt install_started_at when present (recert ops-pod
  // start / install restart), else project deploy start. Frozen at the backend's
  // total once terminal. Recert must NOT elapse from deploy start — that includes
  // VM boot/offline prep and makes RE-CERTING show a multi-hour clock.
  const [deployStartedAt, setDeployStartedAt] = useState<number | null>(null);
  const [installStartedAt, setInstallStartedAt] = useState<number | null>(null);
  const [installElapsed, setInstallElapsed] = useState<number | null>(null);
  const [controlPlaneUsableElapsed, setControlPlaneUsableElapsed] = useState<number | null>(null);
  // "pod" | "bastion" installs are Troshka-driven and monitored. "manual" is
  // hand-run: there is no log to stream and no status to report, so the panel
  // must not claim a failure.
  const [installVia, setInstallVia] = useState<string | null>(null);
  // kubeadmin password + kubeconfig availability, polled live from the backend
  // (harvested from the ops pod after install) so credentials appear without a
  // project reload. Null until the first poll returns.
  const [access, setAccess] = useState<{
    kubeadmin_password: string;
    kubeconfig_available: boolean;
    vm_name: string;
  } | null>(null);
  const [restarting, setRestarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [now, setNow] = useState(Date.now);
  const preRef = useRef<HTMLPreElement>(null);
  const restartGuardRef = useRef<number | null>(null);
  const cancellingRef = useRef(false);

  useEffect(() => {
    setResolvedCluster(clusterProp);
  }, [clusterProp]);

  useEffect(() => {
    setResolvedNodes(nodesProp);
  }, [nodesProp]);

  useEffect(() => {
    setResolvedProjectName("");
  }, [projectId]);

  useEffect(() => {
    if (standalone) document.title = panelTitle;
  }, [standalone, panelTitle]);

  useEffect(() => {
    if (!projectId) return;
    let cancelled = false;
    fetch(`/api/v1/projects/${projectId}`)
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (cancelled || !data) return;
        setResolvedProjectName(typeof data.name === "string" ? data.name.trim() : "");
        if (!data.topology) return;
        if (!clusterProp) {
          const clusters = Array.isArray(data.topology.clusters) ? data.topology.clusters : [];
          const found = clusters.find(
            (c: ClusterConfig) => c.id === clusterKey || c.name === clusterKey,
          );
          if (found) setResolvedCluster(found);
        }
        if (!nodesProp && Array.isArray(data.topology.nodes)) {
          setResolvedNodes(data.topology.nodes);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [projectId, clusterKey, clusterProp, nodesProp]);

  useEffect(() => {
    if (!projectId || !clusterKey) return;
    let cancelled = false;
    setLog("");
    setAccess(null);
    setDeployStartedAt(null);
    setInstallStartedAt(null);
    setInstallElapsed(null);
    setControlPlaneUsableElapsed(null);
    setClusterStatus(null);
    setLoading(true);
    const shouldApplyLog = (data: InstallLogResponse): boolean => {
    // Freeze the log while cancel is in flight — the ops pod may still append
    // for up to ~20s until the worker tears it down.
    if (cancellingRef.current) {
      if (data.cluster_status === "error") {
        cancellingRef.current = false;
        setCancelling(false);
        setClusterStatus("error");
      }
      return false;
    }
    // Ignore stale logs briefly after restart — the dying ops pod can still
    // serve the old install.log until the worker recycles it.
    if (restartGuardRef.current) {
      const out = data.output || "";
      const freshAttempt = /starting agent-based install|=== install restart/i.test(
        out,
      );
      if (
        out &&
        !freshAttempt &&
        Date.now() - restartGuardRef.current < 120000
      ) {
        return false;
      }
      if (freshAttempt) restartGuardRef.current = null;
    }
      return true;
    };
    const applyLog = (data: InstallLogResponse) => {
    setLog(data.output || "");
    setDeployStartedAt(
      typeof data.deploy_started_at === "number" ? data.deploy_started_at : null,
    );
    setInstallStartedAt(
      typeof data.install_started_at === "number" ? data.install_started_at : null,
    );
    setInstallElapsed(
      typeof data.ocp_install_elapsed === "number" ? data.ocp_install_elapsed : null,
    );
    setControlPlaneUsableElapsed(
      typeof data.ocp_control_plane_usable_elapsed === "number"
        ? data.ocp_control_plane_usable_elapsed
        : null,
    );
    if (typeof data.cluster_status === "string") {
      setClusterStatus(data.cluster_status);
      setInstallVia(data.install_via ?? null);
      if (data.cluster_status === "error") {
        cancellingRef.current = false;
        setCancelling(false);
      }
    }
    if (data.kubeadmin_password || data.kubeconfig_available) {
      setAccess({
        kubeadmin_password: data.kubeadmin_password || "",
        kubeconfig_available: !!data.kubeconfig_available,
        vm_name: data.vm_name || "",
      });
    }
    };
    const fetchLog = async () => {
      try {
        const response = await fetch(
          `/api/v1/projects/${projectId}/ocp/install-log?cluster=${encodeURIComponent(clusterKey)}`,
        );
        if (!response.ok || cancelled) return;
        const data: InstallLogResponse = await response.json();
        if (!cancelled && shouldApplyLog(data)) applyLog(data);
      } catch {
        /* transient — keep the last log */
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    fetchLog();
    const timer = setInterval(fetchLog, 4000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [projectId, clusterKey]);

  // Tick every second so the elapsed timer advances live between log polls.
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  // Auto-scroll to the newest line as the log grows.
  useEffect(() => {
    if (preRef.current) preRef.current.scrollTop = preRef.current.scrollHeight;
  }, [log]);

  const cluster = resolvedCluster;
  const nodes = resolvedNodes ?? [];
  const failed =
    !restarting && !cancelling && installLogIndicatesFailure(log, clusterStatus);
  const stuck =
    !restarting && !cancelling && !failed && installLogIndicatesStuck(log);
  const stages = deriveStages(log, cluster, failed || cancelling, clusterStatus);
  const ops = parseOperators(log);
  const workerReady = parseWorkerReady(log);
  const installed = stages.at(-1)?.state === "done";
  // Terminal = complete, failed, or cancelling: stop advancing the timer.
  const manual = installVia === "manual";
  const terminal = installed || failed || cancelling || manual;

  // Prominent header status badge — mirrors the canvas/project-list OCP status
  // so the outcome is obvious from the log view itself, not just the palette.
  // Pattern deploys recert (never reinstall) — surface that distinctly (violet)
  // so it's not mistaken for a fresh install.
  const isRecert = /\(recert\)/i.test(log);
  const statusBadge = manual
    ? { label: "Manual", fg: "#22d3ee", bg: "rgba(34,211,238,0.10)", bd: "rgba(34,211,238,0.40)" }
    : installStatusBadge({ cancelling, failed, stuck, installed, isRecert });

  // Prefer per-attempt install_started_at (reset on restart) over project deploy start.
  const timerBase = installStartedAt ?? deployStartedAt;
  const elapsedSecs = installElapsed ?? elapsedSince(timerBase, now);
  const elapsed = elapsedSecs == null ? null : fmtElapsed(elapsedSecs);

  // kubeadmin password + kubeconfig live on the cluster's member VM nodes; show
  // them here (the palette OCP panel is gone for pod installs) once present.
  const members = nodes.filter(
    (n) => n.type === "vmNode" && (n.data as Record<string, unknown>).clusterId === clusterKey,
  );
  const storePw = members
    .map((n) => (n.data as Record<string, unknown>).ocpKubeadminPassword as string | undefined)
    .find(Boolean);
  const storeKubeconfigVm = members.find((n) => (n.data as Record<string, unknown>).ocpKubeconfig);
  // Prefer the live-polled creds (no reload needed); fall back to store state
  // (populated on project load) so an already-deployed cluster still shows them.
  const kubeadminPw = access?.kubeadmin_password || storePw;
  const hasKubeconfig = access?.kubeconfig_available || !!storeKubeconfigVm;

  const handleCancelInstall = async () => {
    if (!projectId || cancelling || terminal) return;
    if (!confirm(`Cancel the ${clusterName} cluster install? This cannot be undone.`)) {
      return;
    }
    setCancelling(true);
    cancellingRef.current = true;
    setLog(
      (prev) =>
        `${prev}${prev.endsWith("\n") || !prev ? "" : "\n"}[${clusterKey}] install cancel requested — log frozen pending teardown\n`,
    );
    try {
      const r = await fetch(
        `/api/v1/projects/${projectId}/ocp/cancel-install?cluster=${encodeURIComponent(clusterKey)}`,
        { method: "POST" },
      );
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        alert(typeof data.detail === "string" ? data.detail : "Failed to cancel install");
        cancellingRef.current = false;
        setCancelling(false);
        return;
      }
      setClusterStatus("error");
      if (installElapsed == null && timerBase != null) {
        setInstallElapsed(Math.max(0, Math.floor(Date.now() / 1000 - timerBase)));
      }
    } catch {
      alert("Failed to cancel install");
      cancellingRef.current = false;
      setCancelling(false);
    }
  };

  const handleRestartInstall = async () => {
    if (!projectId || restarting) return;
    setRestarting(true);
    setLoading(true);
    try {
      const r = await fetch(
        `/api/v1/projects/${projectId}/ocp/restart-install?cluster=${encodeURIComponent(clusterKey)}`,
        { method: "POST" },
      );
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        alert(typeof data.detail === "string" ? data.detail : "Failed to restart install");
        return;
      }
      const data = await r.json();
      const startedAt =
        typeof data.install_started_at === "number"
          ? data.install_started_at
          : Math.floor(Date.now() / 1000);
      restartGuardRef.current = Date.now();
      setLog("");
      setAccess(null);
      setClusterStatus("monitoring");
      setInstallStartedAt(startedAt);
      setInstallElapsed(null);
      setControlPlaneUsableElapsed(null);
      // Pull fresh (empty) log + timing immediately instead of waiting for the poll interval.
      try {
        const lr = await fetch(
          `/api/v1/projects/${projectId}/ocp/install-log?cluster=${encodeURIComponent(clusterKey)}`,
        );
        if (lr.ok) {
          const fresh = await lr.json();
          setLog(fresh.output || "");
          if (typeof fresh.install_started_at === "number") {
            setInstallStartedAt(fresh.install_started_at);
          }
          if (typeof fresh.cluster_status === "string") {
            setClusterStatus(fresh.cluster_status);
          }
        }
      } catch {
        /* poll will catch up */
      }
    } catch {
      alert("Failed to restart install");
    } finally {
      setRestarting(false);
      setLoading(false);
    }
  };

  const handleClose = () => {
    if (standalone) {
      window.close();
    }
    onClose?.();
  };

  const panelStyle: React.CSSProperties = standalone
    ? {
        background: "var(--pf-t--global--background--color--primary--default)",
        height: "100vh",
        width: "100vw",
        padding: 16,
        display: "flex",
        flexDirection: "column",
        boxSizing: "border-box",
      }
    : {
        background: "var(--pf-t--global--background--color--primary--default)",
        borderRadius: 12,
        padding: 24,
        width: "80vw",
        maxWidth: 900,
        maxHeight: "80vh",
        boxShadow: "0 8px 32px rgba(0,0,0,0.5)",
        border: "1px solid var(--pf-t--global--border--color--default)",
        display: "flex",
        flexDirection: "column",
      };

  return (
      <div style={panelStyle}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
          <h3 style={{ margin: 0, display: "flex", alignItems: "center", gap: 10 }}>
            <span>
              <span style={{ fontWeight: 600, color: "var(--pf-t--global--text--color--regular)" }}>{displayProjectName}</span>
              {": "}
              <span style={{ fontWeight: 500, color: "var(--troshka-cyan, var(--pf-t--global--color--brand--default))" }}>{displayClusterName}</span>
            </span>
            <span
              style={{
                fontSize: 12,
                fontWeight: 700,
                letterSpacing: 0.4,
                textTransform: "uppercase",
                padding: "3px 10px",
                borderRadius: 999,
                color: statusBadge.fg,
                background: statusBadge.bg,
                border: `1px solid ${statusBadge.bd}`,
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
              }}
            >
              {!terminal && (
                <span
                  style={{
                    width: 7,
                    height: 7,
                    borderRadius: "50%",
                    background: statusBadge.fg,
                    animation: "pulse 1.4s ease-in-out infinite",
                  }}
                />
              )}
              {statusBadge.label}
            </span>
            {elapsed != null && (
              <span style={{ fontSize: 12, fontWeight: 400, color: "var(--troshka-text-dim, #94a3b8)" }}>
                · {elapsed}
              </span>
            )}
          </h3>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            {!terminal && !isRecert && !manual && (
              <button type="button"
                onClick={handleCancelInstall}
                disabled={cancelling || restarting}
                style={{
                  background: "rgba(248,113,113,0.14)",
                  border: "1px solid rgba(248,113,113,0.45)",
                  color: "#f87171",
                  cursor: cancelling || restarting ? "wait" : "pointer",
                  fontSize: 11,
                  padding: "4px 10px",
                  borderRadius: 4,
                  fontWeight: 600,
                }}
              >
                {cancelling ? "Cancelling…" : "Cancel build"}
              </button>
            )}
            {(failed || stuck) && !isRecert && !manual && (
              <button type="button"
                onClick={handleRestartInstall}
                disabled={restarting || cancelling}
                style={{
                  background: "rgba(248,113,113,0.14)",
                  border: "1px solid rgba(248,113,113,0.45)",
                  color: "#f87171",
                  cursor: restarting ? "wait" : "pointer",
                  fontSize: 11,
                  padding: "4px 10px",
                  borderRadius: 4,
                  fontWeight: 600,
                }}
              >
                {restarting ? "Restarting…" : "Restart install"}
              </button>
            )}
            {onPopOut && (
              <button type="button"
                onClick={onPopOut}
                title="Open in a separate window"
                style={{
                  background: "rgba(255,255,255,0.08)",
                  border: "1px solid rgba(255,255,255,0.15)",
                  color: "var(--pf-t--global--text--color--regular)",
                  cursor: "pointer",
                  fontSize: 11,
                  padding: "4px 10px",
                  borderRadius: 4,
                }}
              >
                Pop out
              </button>
            )}
            {log && (
              <button type="button"
                onClick={(e) => {
                  navigator.clipboard.writeText(log);
                  const btn = e.currentTarget;
                  btn.textContent = "Copied!";
                  setTimeout(() => {
                    btn.textContent = "Copy All";
                  }, 1500);
                }}
                style={{
                  background: "rgba(255,255,255,0.08)",
                  border: "1px solid rgba(255,255,255,0.15)",
                  color: "var(--pf-t--global--text--color--regular)",
                  cursor: "pointer",
                  fontSize: 11,
                  padding: "4px 10px",
                  borderRadius: 4,
                }}
              >
                Copy All
              </button>
            )}
            <button type="button"
              onClick={handleClose}
              style={{
                background: "transparent",
                border: "none",
                color: "var(--pf-t--global--text--color--regular)",
                cursor: "pointer",
                fontSize: 18,
              }}
            >
              ✕
            </button>
          </div>
        </div>
        {controlPlaneUsableElapsed != null &&
          log.toLowerCase().includes(`[${clusterKey}] control-plane-usable`.toLowerCase()) && (
          <div
            style={{
              fontSize: 11,
              color: "var(--troshka-text-dim, #94a3b8)",
              marginBottom: 8,
              paddingLeft: 4,
            }}
          >
            minimal control-plane-usable reached at {fmtElapsed(controlPlaneUsableElapsed)}
          </div>
        )}
        {/* Status (left) beside the log (right). */}
        <div style={{ display: "flex", gap: 12, flex: 1, minHeight: 0 }}>
          <div
            style={{
              width: 240,
              flexShrink: 0,
              overflowY: "auto",
              fontSize: 11,
              padding: 10,
              borderRadius: 6,
              background: "rgba(34,211,238,0.06)",
              border: "1px solid rgba(34,211,238,0.2)",
            }}
          >
            <div style={{ fontWeight: 600, marginBottom: 8, color: "var(--troshka-text-dim, #94a3b8)" }}>
              Install progress
            </div>
            {/* Install stages derived from the log — no bastion/cluster access
                needed. Each stage: ✓ done, ⟳ active, ✗ failed, ○ pending. */}
            <div style={{ fontSize: 11, lineHeight: 1.9 }}>
              {stages.map((s) => (
                <React.Fragment key={s.label}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <span style={{ width: 14, flexShrink: 0, textAlign: "center" }}>
                    <StageIcon state={s.state} />
                  </span>
                  <span
                    style={{
                      color: STAGE_COLORS[s.state],
                    }}
                  >
                    {workerStageLabel(s.label, s.state)}
                  </span>
                </div>
                {/* Operators still initializing (from the log) render UNDER the
                    active "Cluster operators" stage, so "Install complete" stays
                    last. One ⟳ line each. */}
                {s.label === "Cluster operators" && s.state === "active" && ops.pending.length > 0 && (
                  <div style={{ fontSize: 10, marginTop: 2, marginBottom: 2, lineHeight: 1.8, paddingLeft: 22 }}>
                    <div style={{ color: "var(--troshka-text-dim, #94a3b8)", marginBottom: 2 }}>Operators pending:</div>
                    {ops.pending.map((op) => (
                      <div key={op} style={{ display: "flex", alignItems: "center", gap: 6, color: "#22d3ee" }}>
                        <span
                          className="project-btn-spinner"
                          style={{ width: 8, height: 8, display: "inline-block", verticalAlign: "middle" }}
                        />
                        {op}
                      </div>
                    ))}
                  </div>
                )}
                {(s.label === "Worker nodes joined" ||
                  s.label === "Worker nodes converged") &&
                  s.state === "active" &&
                  workerReady && (
                  <div style={{ fontSize: 10, marginTop: 2, marginBottom: 2, lineHeight: 1.8, paddingLeft: 22 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 6, color: "#22d3ee" }}>
                      <span
                        className="project-btn-spinner"
                        style={{ width: 8, height: 8, display: "inline-block", verticalAlign: "middle" }}
                      />
                      {workerReady.ready}/{workerReady.expected} currently reporting Ready
                    </div>
                    {s.label === "Worker nodes converged" && (
                      <div style={{ color: "var(--troshka-text-dim, #94a3b8)" }}>Confirming stable readiness</div>
                    )}
                  </div>
                )}
                </React.Fragment>
              ))}
            </div>
            {/* Access — kubeadmin password + kubeconfig once the cluster is up. */}
            {(kubeadminPw || hasKubeconfig) && (
              <div style={{ marginTop: 12, borderTop: "1px solid rgba(255,255,255,0.1)", paddingTop: 10 }}>
                <div style={{ fontWeight: 600, marginBottom: 6, color: "var(--troshka-text-dim, #94a3b8)" }}>Access</div>
                {kubeadminPw && (
                  <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: 4 }}>
                    <span style={{ color: "var(--pf-t--global--text--color--subtle)" }}>kubeadmin</span>
                    <button type="button" style={{ fontSize: 11, cursor: "pointer", userSelect: "all" }} onClick={() => setRevealPw((v) => !v)} className="plain-button code-action">
                      {revealPw ? kubeadminPw : "••••••"}
                    </button>
                    <button type="button"
                      style={{ cursor: "pointer", fontSize: 10, opacity: 0.6 }}
                      onClick={() => navigator.clipboard.writeText(kubeadminPw)}
                      title="Copy" className="plain-button"
                    >
                      Copy
                    </button>
                  </div>
                )}
                {hasKubeconfig && (
                  <button type="button"
                    style={{ cursor: "pointer", fontSize: 10, opacity: 0.7, textDecoration: "underline" }}
                    onClick={async () => {
                      // Download live from the backend (deployed_topology) so it
                      // works without the project being reloaded into the store.
                      const vm = access?.vm_name;
                      const kc = vm
                        ? await fetch(
                            `/api/v1/projects/${projectId}/kubeconfig?vm=${encodeURIComponent(vm)}`,
                          )
                            .then((r) => (r.ok ? r.text() : ""))
                            .catch(() => "")
                        : ((storeKubeconfigVm?.data as Record<string, unknown>)?.ocpKubeconfig as string) || "";
                      if (!kc) return;
                      const blob = new Blob([kc], { type: "application/x-yaml" });
                      const url = URL.createObjectURL(blob);
                      const a = document.createElement("a");
                      a.href = url;
                      a.download = `kubeconfig-${clusterName}.yaml`;
                      a.click();
                      URL.revokeObjectURL(url);
                    }} className="plain-button"
                  >
                    Download kubeconfig
                  </button>
                )}
              </div>
            )}
          </div>
          <pre
            ref={preRef}
            style={{
              fontSize: 11,
              fontFamily: "monospace",
              whiteSpace: "pre-wrap",
              overflowY: "auto",
              flex: 1,
              margin: 0,
              padding: 8,
              background: "rgba(0,0,0,0.2)",
              borderRadius: 6,
              lineHeight: 1.5,
            }}
          >
            {log || (
              <span style={{ opacity: 0.5 }}>
                <span
                  className="project-btn-spinner"
                  style={{ width: 12, height: 12, display: "inline-block", verticalAlign: "middle", marginRight: 6 }}
                />
                {manual
                  ? "Manual install (install_via=manual). You are running the install yourself, so Troshka does not track progress or the log."
                  : installLoadingText(restarting, loading)}
              </span>
            )}
          </pre>
        </div>
      </div>
  );
}

export default function ClusterInstallLogModal() {
  const target = useCanvasStore((s) => s.clusterLogTarget);
  const close = useCanvasStore((s) => s.closeClusterLog);
  const projectId = useCanvasStore((s) => s.currentProjectId);
  const nodes = useCanvasStore((s) => s.nodes);
  const clusters = useCanvasStore((s) => s.clusters);

  if (!target || !projectId) return null;

  const cluster = clusters.find(
    (c) => c.id === target.clusterKey || c.name === target.clusterKey,
  );

  const handlePopOut = () => {
    openClusterInstallLogWindow(projectId, target.clusterKey, target.name);
    close();
  };

  return (
    <ModalBackdrop label="OpenShift details"
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 10000,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "rgba(0,0,0,0.6)",
      }}
      onClose={() => { close(); }}
    >
      <div >
        <ClusterInstallLogPanel
          projectId={projectId}
          clusterKey={target.clusterKey}
          clusterName={target.name}
          cluster={cluster}
          nodes={nodes}
          onClose={close}
          onPopOut={handlePopOut}
        />
      </div>
    </ModalBackdrop>
  );
}
