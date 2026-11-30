# Interrupted operator execution recovery

Native namespace cleanup retains unfinished operator executions as liabilities.
An operator restart does not itself prove that an earlier producer stopped. While
the namespace cleanup fence is held, the replacement operator can now publish a
termination receipt for the exact earlier execution, pod UID, and container ID.

Recovery accepts either an exact terminated-container status or the old pod's
absence from both the API and every current Ready node's kubelet runtime inventory.
New producer executions record their original node name, UID, and boot ID before
starting. The boot ID must match the operator's own kernel boot ID, preventing
a reused node name from binding an old process to a replacement machine.
That exact node must participate in runtime verification: a stable current node
list alone cannot exclude an old process on a removed node. Node UIDs and boot
IDs must remain stable throughout that observation. Missing,
unreachable, unready, or changing nodes keep cleanup pending. An execution still
running in the current container also remains pending.
An original-node reboot also holds runtime-absence recovery; an exact retained
container-termination record remains usable. Synthetic `ContainerStatusUnknown`
termination statuses are not sufficient.

Legacy executions without a recorded node identity cannot use runtime-absence
recovery. They require an exact terminated-container record or independently
verified administrative termination evidence. Version 2 receipts enforce this
boundary; version 1 runtime receipts are not accepted as retained authority.

Runtime checks use the operator service account, the OpenShift kubelet serving CA
in `openshift-config-managed/kubelet-serving-ca`, and verified HTTPS to node
InternalIPs on port 10250. The operator ClusterRole grants only `get nodes/pods`
for this request. Kubelets must support fine-grained authorization for
`/runningpods/`; permission failures are held for retry. Do not substitute
`nodes/proxy`, which also permits remote execution, or disable TLS verification.

The backend validates the observer, cleanup fence, exact execution history, and
live identities before retaining immutable receipt evidence and releasing only
the matching interrupted-execution liability. Rejected unretained receipts are
refreshed by exact digest, including when nodes change between observation and
retention. The backend acknowledges retained execution evidence to the operator;
later restarts preserve that proof even after old container status disappears.
If acknowledgement was interrupted and an intermediate observer refreshed the
receipt, the original immutable evidence remains authority for the exact same
execution and cleanup scope. Normal namespace deletion and storage-settlement
checks then continue; recovery does not remove finalizers or bypass storage proof.

Deploy the backend and operator images plus operator RBAC with `deploy-full.sh`.
No database migration or manual project reset is required. If a project remains
held, inspect its cleanup error and operator logs for the unavailable evidence;
do not clear the liability based only on elapsed time or the pod disappearing.
