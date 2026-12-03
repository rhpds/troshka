"use client";
import { useEffect, useRef, useState } from "react";
import { Alert, Button, Popover } from "@patternfly/react-core";
import InfoCircleIcon from "@patternfly/react-icons/dist/esm/icons/info-circle-icon";
import { formatTransferError, Organization, QuotaApiError, quotaFetch } from "@/lib/quotas";
export const transferHelp = "Transfers preserve assets, ownership, user/project limits and lifetime spending. Future charges belong to the destination group; previously attributed charges stay with their group. Enabled quotas check destination capacity and budgets. Configured limits are inactive while enforcement is disabled; accounting and capacity still require verification. Unassignment requires no retained infrastructure.";

export default function OrganizationAssignment({ user, organizations, onChanged }: { user: { id: string; email: string; organization_id?: string | null }; organizations: Organization[]; onChanged: (message: string) => void }) {
  const [selected, setSelected] = useState(user.organization_id || ""), [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const live = useRef(true);
  useEffect(() => { live.current = true; return () => { live.current = false; }; }, []);
  async function assign() {
    if (busy || selected === (user.organization_id || "")) return;
    setBusy(true); setError("");
    try {
      const result = await quotaFetch<{ spending_state: string }>(`/users/${encodeURIComponent(user.id)}/organization`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ organization_id: selected || null }) });
      if (live.current) {
        const notice = result.spending_state === "budget_exceeded_shutdown_pending" ? "Budget exceeded—shutdown pending" : result.spending_state === "accounting_unavailable" ? "Organization saved. Accounting unavailable; readiness still requires verification." : "Organization assignment saved. Historical charges retain their original organization.";
        onChanged(notice);
      }
    } catch (e) { if (live.current) { setSelected(user.organization_id || ""); setError(e instanceof QuotaApiError ? formatTransferError(e.detail) : (e as Error).message); } }
    finally { if (live.current) setBusy(false); }
  }
  return <div><p>Organization: {organizations.find(org => org.id === user.organization_id)?.name || (user.organization_id ? user.organization_id : "Unassigned")}</p>
    <label>Organization <select aria-label={`Organization for ${user.email}`} disabled={busy} value={selected} onChange={e => setSelected(e.target.value)}><option value="">Unassigned</option>{organizations.map(org => <option key={org.id} value={org.id}>{org.name}</option>)}</select></label>{" "}
    <Button variant="secondary" aria-label={`${user.organization_id ? "Transfer" : "Assign"} organization for ${user.email}`} isDisabled={busy || selected === (user.organization_id || "")} onClick={() => void assign()}>{user.organization_id ? "Transfer organization" : "Assign organization"}</Button>
    {user.organization_id && <Popover
      headerContent="Organization transfers"
      bodyContent={transferHelp}
    >
      <Button variant="plain" aria-label="About organization transfers" icon={<InfoCircleIcon />} />
    </Popover>}
    {error && <Alert isInline variant="danger" title={error} />}
  </div>;
}
