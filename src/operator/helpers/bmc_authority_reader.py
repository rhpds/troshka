"""Read-only facade for independently pinned retained command evidence."""

from helpers import managed_power as power
from helpers.bmc_command_authority import Authority


class Reader:
    def __init__(self, api, cluster_uid, namespace, namespace_uid, target):
        power.require(isinstance(cluster_uid, str) and bool(cluster_uid), "bmc_authority_cluster_required")
        self.api, self.target, self.cluster_uid = api, target, cluster_uid
        self._authority = Authority(api, namespace, namespace_uid, target)

    def _check_cluster(self):
        meta = self.api.get("Namespace", None, "kube-system")["metadata"]
        power.require(meta["uid"] == self.cluster_uid and not meta.get("deletionTimestamp"),
                      "bmc_authority_cluster_changed")

    def read(self, command):
        self._check_cluster()
        return self._authority.read(command)

    def assert_drained(self):
        self._check_cluster()
        self._authority.assert_drained()
