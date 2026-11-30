"""Read only kubelet pod inventories, with serving-CA and IP verification."""

import ipaddress
import json
import ssl
import time
from pathlib import Path

import urllib3

from helpers.managed_power import require


class RuntimeReader:
    def __init__(self, api):
        ca = api.get("ConfigMap", "openshift-config-managed", "kubelet-serving-ca")
        context = ssl.create_default_context(cadata=ca["data"]["ca-bundle.crt"])
        self.pool = urllib3.PoolManager(ssl_context=context, cert_reqs="CERT_REQUIRED")
        self.deadline = time.monotonic() + 45

    def __call__(self, node):
        addresses = [v["address"] for v in node["status"].get("addresses", []) if v["type"] == "InternalIP"]
        require(bool(addresses), "operator_runtime_node_address_unavailable")
        address = ipaddress.ip_address(addresses[0])
        require(not address.is_loopback and not address.is_unspecified and not address.is_multicast,
                "operator_runtime_node_address_invalid")
        host = f"[{address}]" if address.version == 6 else str(address)
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "operator_runtime_observation_timeout")
        token = Path("/var/run/secrets/kubernetes.io/serviceaccount/token").read_text().strip()
        response = self.pool.request("GET", f"https://{host}:10250/runningpods/",
            headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
            preload_content=False, redirect=False, retries=False,
            timeout=urllib3.Timeout(total=min(5, remaining)))
        try:
            require(response.status == 200, "operator_runtime_inventory_unavailable")
            raw = bytearray()
            while True:
                require(time.monotonic() < self.deadline, "operator_runtime_observation_timeout")
                chunk = response.read1(64 * 1024)
                if not chunk:
                    break
                raw.extend(chunk)
                require(len(raw) <= 4 * 1024 * 1024, "operator_runtime_response_limit")
            return json.loads(raw)
        finally:
            response.close()

    def close(self):
        self.pool.clear()
