# Deploy OCP in a Troshka Project — Manual Procedure

**Scope:** manually installing OpenShift Container Platform inside a Troshka
project VM set using the Agent-Based Installer (ABI).

Create the project with **`install_via: manual`** (wizard: *Install method →
Manual (hand-run)*). Troshka then treats the cluster as hand-built: it renders a
neutral **MANUAL** badge, does not poll for an install log, and — importantly —
**never marks the project `error`** just because you are installing by hand. See
§2.1.

**Reference deployment:** OCP 4.22, cluster `ocp` / base domain `local`,
3 control plane + 2 workers, RHEL bastion, `platform: baremetal`,
`OVNKubernetes`.

**Also published in Troshka:** *Getting Started → Guides & Runbooks →
Deploy OCP by Hand*. That in-app copy is this document.

**Document version:** 2.2 (December 2026). Supersedes v2.1, v2.0 and v1.0 (October 2026),
which was written against Troshka's *dedicated CI* environment and therefore
carries the wrong addressing, the wrong DNS resolver and an outdated Redfish
sequence.

> Everything in this guide that could not be re-verified against the current
> Troshka implementation is explicitly marked
> **(unverified for the current Troshka version)**.

---

## 1. Environment overview

### 1.1 Networks

| Network | CIDR | Contents |
| --- | --- | --- |
| Cluster | `10.0.0.0/24` | Gateway/router `10.0.0.1`, DNS (dnsmasq) `10.0.0.2`, API VIP `10.0.0.4`, ingress VIP `10.0.0.5`, bastion `10.0.0.50`, OCP nodes from `10.0.0.10` up |
| BMC | `192.168.100.0/24` | Virtual BMCs `192.168.100.10`–`192.168.100.50`; VM BMC-side NICs get **DHCP from `192.168.100.51` up** |

Two separate networks, two separate roles. Do not conflate them:

- `10.0.0.1` — the project gateway. It routes and NATs. **It answers neither
  DNS nor NTP** — see §1.2 for a time source.
- `10.0.0.2` — the project dnsmasq pod. It is the **DNS resolver** for every
  node, and it serves the cluster's forward records (1.2).
- `10.0.0.4` / `10.0.0.5` — the API and ingress VIPs. Troshka's dnsmasq has
  the matching A records.
- `192.168.100.x` — the virtual BMC side. Each VM's virtual BMC is a Troshka
  pod serving Redfish on **port 8000**.

### 1.2 DNS (pre-configured by Troshka — do not recreate)

| Record | FQDN | Address |
| --- | --- | --- |
| A | `api.ocp.local` | `10.0.0.4` |
| A | `api-int.ocp.local` | `10.0.0.4` |
| A (wildcard) | `*.apps.ocp.local` | `10.0.0.5` |

These are served by **`10.0.0.2`**. Verify from the bastion before you start:

```bash
dig +short api.ocp.local      @10.0.0.2   # -> 10.0.0.4
dig +short api-int.ocp.local  @10.0.0.2   # -> 10.0.0.4
dig +short console-openshift-console.apps.ocp.local @10.0.0.2   # -> 10.0.0.5
```

If these resolve, the cluster will not need a custom `/etc/hosts` anywhere.

### 1.3 Virtual machines (reference layout — read the real values from your project)

| VM | Role | vCPU | RAM | Disk | Cluster NIC | BMC NIC |
| --- | --- | --- | --- | --- | --- | --- |
| `bastion` | Bastion (RHEL) | 4 | 16 GB | 120 GB | `10.0.0.50` | `192.168.100.51` (no BMC) |
| `cp-0` | Control plane / rendezvous | 4 | 16 GB | 120 GB | `10.0.0.10` | DHCP `.51`+ |
| `cp-1` | Control plane | 4 | 16 GB | 120 GB | `10.0.0.11` | DHCP `.51`+ |
| `cp-2` | Control plane | 4 | 16 GB | 120 GB | `10.0.0.12` | DHCP `.51`+ |
| `worker-0` | Worker | 4 | 16 GB | 120 GB | `10.0.0.20` | DHCP `.51`+ |
| `worker-1` | Worker | 4 | 16 GB | 120 GB | `10.0.0.21` | DHCP `.51`+ |

The **BMC-side NIC is not the node's IP**. Each VM has a cluster NIC on
`10.0.0.0/24` and a separate BMC-network NIC that obtains DHCP from
`192.168.100.51` up. The virtual BMC address (`192.168.100.10`–`.50`) is
assigned per node by Troshka and is a property of the project topology — it is
**not** derived from the node's cluster IP. Always read it from the project
(§3), never assume `.10`/`.11`/`.12`.

### 1.4 Key parameters

| Parameter | Value |
| --- | --- |
| Cluster name | `ocp` |
| Base domain | `local` |
| OCP version | `4.22` |
| Install method | Agent-Based Installer (ABI) |
| Platform | `baremetal` |
| Network type | `OVNKubernetes` |
| API VIP | `10.0.0.4` |
| Ingress VIP | `10.0.0.5` |
| Rendezvous IP | `10.0.0.10` (cp-0) |
| Machine network | `10.0.0.0/24` |
| Cluster DNS | `10.0.0.2` |
| NTP | none by default — see §1.2 (bastion as NTP) |
| Mirror registry (disconnected) | `https://<mirror-host>:8443` on the bastion |
| SSH user | `cloud-user` |

### 1.5 Virtual BMC / Redfish facts you must internalize

1. **The Redfish system id is the KubeVirt VM UID.** It changes every time
   Troshka recreates a VM (redeploy, stop/start of the CR, topology change).
   A UID you captured yesterday may 404 today. **Re-enumerate
   `/redfish/v1/Systems` on every run** instead of reusing a stored UUID.
2. **`/redfish/v1/Systems` is scoped per BMC IP.** One BMC pod serves the
   whole project, but a request to `192.168.100.10:8000` returns only that
   node's system. So `Members[0]` per BMC IP is safe.
3. **Virtual media is proxied server-side by the BMC pod.** The
   `InsertMedia` call creates a CDI `DataVolume` whose source is the BMC pod's
   own download proxy. That pod — not your laptop, and not the node — fetches
   the ISO. Consequences:
   - the ISO URL must be reachable **from the `192.168.100.0/24` network**
     (use the bastion's `192.168.100.51` address, not `10.0.0.50`);
   - a host firewall blocking the port surfaces as a CDI error
     `expected status code 200, got 502`;
   - the backing `DataVolume` is **5 GiB** and the pod waits ~**300 s**, so the
     download must finish in about five minutes.
4. **"Cd" is disk-first in Troshka.** See §11.1 — an agent ISO will *not* boot
   a node that already has a bootable OS on its disk.

---

## 1.2 NTP (Troshka does not provide one)

The project gateway `10.0.0.1` is a router; `10.0.0.2` is dnsmasq. Neither
answers on UDP/123 (measured from the node network), so the installer logs:

```
warning Host cp-0 validation: Host couldn't synchronize with any NTP server
warning Host cp-0: updated status from discovering to insufficient
```

**In practice this is a warning, not a blocker** — an install was observed to
proceed and pull the release while it was showing. Treat the fix below as
optional hygiene; it makes the host validation clean.

Make the bastion the project NTP source (it already syncs upstream):

```bash
echo 'allow 10.0.0.0/24' | sudo tee -a /etc/chrony.conf
sudo systemctl restart chronyd

# prove it from anything on 10.0.0.0/24 (e.g. a pod): expect stratum 3
python3 -c 'import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout(4);s.sendto(b"\x1b"+47*b"\0",("10.0.0.50",123));print(s.recvfrom(48)[0][1])'
```

Then set `additionalNTPSources: [10.0.0.50]` in `agent-config.yaml` and rebuild
the ISO. A public pool also works if the nodes have egress.

## 2. Prerequisites

- A Troshka project deployed with an OCP-capable template that matches the OCP
  version you intend to install (v1 of this document said
  `OCP-4.20-CPAT-RHOSO` while the body claimed 4.22 — pick the template whose
  version matches the release you will mirror).
- The project's VM set is deployed and running, and you can reach the bastion.
- Project DNS is serving `api` / `api-int` / `*.apps` (§1.2).
- A Red Hat pull secret (your own account, or the project's). **Do not paste
  pull secrets into tickets, chat or this document.**
- **Connected install:** the nodes/bastion can reach `quay.io` (no mirror
  needed). **Disconnected install:** you need a mirror — §6.
- The following artifacts, matching **the same** OCP version:

| Artifact | Source | Filename |
| --- | --- | --- |
| `openshift-install` | `mirror.openshift.io/pub/openshift-v4/clients/ocp/stable-4.22/` | `openshift-install-linux.tar.gz` |
| `oc` / `kubectl` | same path | `openshift-client-linux.tar.gz` |
| `oc-mirror` plugin | same path | `oc-mirror.tar.gz` |
| `mirror-registry` (disconnected) | console.redhat.com → *Mirror Registry for Red Hat OpenShift* | `mirror-registry.tar.gz` |
| Pull secret | console.redhat.com/openshift/downloads | `pull-secret.json` |

`openshift-install` **must** match the release you mirror, or `agent create
image` embeds a payload that will never pull.

---

## 2.1 Tell Troshka this is a manual install (required)

Troshka has three OCP install modes:

| `install_via` | Who runs the install | Troshka tracks progress / log | Failure badge |
| --- | --- | --- | --- |
| `pod` (default) | Troshka ops pod | yes — live log + 9-step ladder | yes |
| `bastion` | Troshka, from the project bastion (automatic) | yes — reads the bastion's `~/ocp-install/install.log` | yes |
| **`manual`** | **you, following this guide** | **no — manual is not monitored** | **never** |

`manual` is available from release **`v2026.12.09-011354`** and later (Troshka
PR #67). On older builds the mode is silently coerced to `pod`.

If you skip this, Troshka assumes a Troshka-driven install, finds no ops pod and
no bastion install log, and eventually shows the cluster box as **ERROR** with
"No install log yet." — even though your cluster is installing perfectly.

Set it when you **create** the project — this is a creation-time choice, not a
setting you can flip later (see the last note below):

- **UI:** New project → *Install method* → **Manual (hand-run)**.
- **Template / API:** `install_via: manual` (persisted as
  `topology.ocpInstallVia: "manual"`).

Verify it stuck:

```bash
# from the Troshka UI: cluster box → Log. You should see a MANUAL badge and
# "Manual install (install_via=manual)…", with no progress ladder and no
# Restart install button.
```

Notes:

- `manual` does not require the bastion image/ISO fields in the wizard, but you
  still need a bastion VM in the topology to build and serve the ISO (§5–§10).
- Because nothing is monitored, the cluster box will not show install progress,
  elapsed time, or harvested kubeadmin credentials. Get them yourself from
  `~/ocp-install/auth/` (§12, §13).
- The install method is fixed at creation. There is deliberately **no UI
  control to change it on an existing project**, because the mode is what
  decides whether Troshka arms an install monitor — flipping it under a running
  install is not something the product supports. If a project was created with
  the wrong method, delete it while it is still a draft and create it again;
  do not ask for the existing project to be converted.

## 3. Get the project's real addresses, MACs and BMC credentials

Troshka assigns node IPs, BMC IPs and MACs from the topology. Read them instead
of inventing them — dnsmasq pins static leases from these values, so a mismatch
produces duplicate addressing and a failed install.

### 3.1 From the UI

Open the project → **Topology**. Each VM node shows its NICs with `ip` and
`mac`; the project settings show the BMC username/password used by the virtual
BMC pods. Note for each node:

- cluster NIC `ip` and `mac` (this is what `agent-config.yaml` needs),
- the node's `bmc_ip` (the `192.168.100.x` address you will curl).

### 3.2 From the API (read-only, convenient for scripting)

```bash
PROJECT_ID=<project-id>
curl -s "$TROSHKA/api/v1/projects/$PROJECT_ID" \
  | jq -r '.topology.nodes[] | select(.data.kind=="vm" or .data.vm==true)
           | [.data.name, (.data.nics[]? | "\(.ip // "") \(.mac // "")")] | @tsv'
```

Field names vary by template generation; if the projection returns nothing,
inspect `.topology.nodes[].data.nics` directly and read `ip` / `mac` by eye.

### 3.3 BMC credentials

The virtual BMC pods authenticate with the **project's** BMC credentials
(configured in project network settings, or auto-generated per project). Read
them from the project, export them once, and never write them into a file:

```bash
export BMC_USER='<bmc-username>'
export BMC_PASS='<bmc-password>'
```

The username is **not** guaranteed to be `admin` and the password is **not**
`password` — v1 of this guide hardcoded both, which only worked in the CI lab.

---

## 4. Access the bastion

Troshka exposes the project through a per-deployment gateway. Take the gateway
address/hostname and the forwarded SSH port from the project's **Access** panel
— it is deployment-specific and changes on redeploy. v1's
`cloud-user@150.238.17.63 -p 2222` is the old dedicated-CI address and will not
work for your project.

```bash
export BASTION_GW='<gateway-host-from-access-panel>'
export BASTION_PORT='<forwarded-ssh-port>'

ssh -o ServerAliveInterval=15 -p "$BASTION_PORT" cloud-user@"$BASTION_GW"
```

Use `ServerAliveInterval=15`: the gateway NAT drops idle sessions and the
terminal otherwise freezes mid-install.

Verify the bastion before doing anything else:

```bash
hostname
ip -br addr                       # expect 10.0.0.50 on the cluster NIC, 192.168.100.51 on the BMC NIC
cat /etc/redhat-release
dig +short api.ocp.local @10.0.0.2
```

> The interface names in this guide (`enp1s0` for the cluster NIC) are the
> current template default. Confirm the order in the project topology; if the
> cluster NIC is named differently, change every `enp1s0` below.
> **(unverified for every template variant)**

---

## 5. Pre-stage artifacts on the bastion

```bash
mkdir -p ~/ocp-install && cd ~/ocp-install
```

From your workstation:

```bash
scp -P "$BASTION_PORT" openshift-install-linux.tar.gz \
    openshift-client-linux.tar.gz oc-mirror.tar.gz \
    cloud-user@"$BASTION_GW":~/ocp-install/
# disconnected only:
scp -P "$BASTION_PORT" mirror-registry.tar.gz mirror-output.tar \
    cloud-user@"$BASTION_GW":~/ocp-install/
scp -P "$BASTION_PORT" pull-secret.json cloud-user@"$BASTION_GW":~/ocp-install/
```

Install the binaries:

```bash
cd ~/ocp-install
tar xf openshift-install-linux.tar.gz
sudo mv openshift-install /usr/local/bin/ && sudo chmod +x /usr/local/bin/openshift-install
openshift-install version

tar xf openshift-client-linux.tar.gz
sudo mv oc kubectl /usr/local/bin/ && sudo chmod +x /usr/local/bin/oc /usr/local/bin/kubectl
oc version --client

sudo tar xf oc-mirror.tar.gz -C /usr/local/bin/ oc-mirror
sudo chmod +x /usr/local/bin/oc-mirror
oc-mirror version
```

SSH key (skip if the template already injected one):

```bash
ls ~/.ssh/id_ed25519.pub || ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519 -C cpat@bastion
```

---

## 6. Mirror registry (disconnected installs only)

Skip this whole section for a connected install — the nodes will pull from
`quay.io` directly and you do not need `imageContentSources`,
`additionalTrustBundle` or mirror credentials.

### 6.1 Install the mirror registry

```bash
cd ~/ocp-install
tar xf mirror-registry.tar.gz
sudo ./mirror-registry install \
  --quayHostname <mirror-host> \
  --quayRoot /opt/quay
```

- `<mirror-host>` must be a name the **cluster nodes** can resolve. `bastion`
  is not a record Troshka's dnsmasq serves, so either use an FQDN you added to
  DNS or use the bastion's IP (`10.0.0.50`). The TLS certificate is issued for
  whatever you pass here, so `imageContentSources` and the trust bundle must use
  the *same* string.
  **(unverified — exact hostname choice is environment-specific)**
- Do **not** pass `--initPassword` on a shared terminal; the installer prompts,
  or you set it from a secret store afterwards. Never record it here.

### 6.2 Verify

```bash
sudo podman ps --filter name=quay
curl -sk https://<mirror-host>:8443/health/instance
```

Expect HTTP 200 and `quay-app` / `quay-postgres` / `quay-redis` running.

### 6.3 Trust the Quay CA on the bastion

```bash
sudo cp /opt/quay/quay-rootCA/rootCA.pem /etc/pki/ca-trust/source/anchors/quay-rootCA.pem
sudo update-ca-trust
```

### 6.4 Merge mirror credentials into the pull secret

```bash
QUAY_USER='<mirror-user>'
QUAY_PASS='<mirror-password>'
QUAY_AUTH=$(printf '%s:%s' "$QUAY_USER" "$QUAY_PASS" | base64)

jq --arg auth "$QUAY_AUTH" --arg host '<mirror-host>:8443' \
   '.auths[$host] = {"auth": $auth}' \
   ~/ocp-install/pull-secret.json > ~/ocp-install/mirror-pull-secret.json

mkdir -p ~/.docker && chmod 700 ~/.docker
cp ~/ocp-install/mirror-pull-secret.json ~/.docker/config.json
chmod 600 ~/.docker/config.json ~/ocp-install/mirror-pull-secret.json
```

### 6.5 Mirror the release (from a pre-built archive)

On a connected machine, build the archive:

```bash
cat > imageset-config.yaml << 'EOF'
apiVersion: mirror.openshift.io/v2alpha1
kind: ImageSetConfiguration
mirror:
  platform:
    channels:
    - name: stable-4.22
      type: ocp
      minVersion: 4.22.0
      maxVersion: 4.22.0
    graph: false
  operators:
  - catalog: registry.redhat.io/redhat/redhat-operator-index:v4.22
    packages:
    - name: kubernetes-nmstate-operator
    - name: metallb-operator
    - name: openshift-cert-manager-operator
  additionalImages: []
  helm: {}
EOF

oc-mirror -c imageset-config.yaml file://./mirror-output --v2
```

Then on the bastion, push it into the local registry:

```bash
cd ~/ocp-install
oc-mirror -c imageset-config.yaml \
  --from file://./mirror-output \
  docker://<mirror-host>:8443 \
  --dest-tls-verify=false --v2 2>&1 | tee oc-mirror.log
```

> v1 of this guide passed `--from mirror_seq1_000000.tar` (a bare tarball).
> `oc-mirror` v2 mirroring *from* a disk archive takes the **archive
> directory** produced by the `file://` run, not an individual `.tar`. Confirm
> the exact flag for your `oc-mirror` build with `oc-mirror --help`.
> **(unverified — oc-mirror CLI surface differs between builds)**

Verify:

```bash
curl -sk https://<mirror-host>:8443/v2/_catalog | jq '.repositories | length'
curl -sk https://<mirror-host>:8443/v2/_catalog | jq '.repositories[:5]'
ls ~/ocp-install/oc-mirror-workspace/results-*/   # IDMS/ITMS YAML + mapping
```

---

## 7. `install-config.yaml`

```bash
mkdir -p ~/ocp-install/cluster && cd ~/ocp-install/cluster
```

Create `install-config.yaml`. Replace `<...>` placeholders — **never commit the
filled-in file**; it contains the pull secret.

```yaml
apiVersion: v1
metadata:
  name: ocp
baseDomain: local
compute:
- architecture: amd64
  name: worker
  replicas: 2
controlPlane:
  architecture: amd64
  name: master
  replicas: 3
networking:
  networkType: OVNKubernetes
  clusterNetwork:
  - cidr: 10.128.0.0/14
    hostPrefix: 23
  serviceNetwork:
  - 172.30.0.0/16
  machineNetwork:
  - cidr: 10.0.0.0/24
platform:
  baremetal:
    apiVIPs:
    - 10.0.0.4
    ingressVIPs:
    - 10.0.0.5
    hosts:
    - name: cp-0
      role: master
      bmc:
        address: redfish-virtualmedia://<BMC-IP-cp0>:8000/redfish/v1/Systems/<SYSTEM-ID-cp0>
        username: <bmc-username>
        password: <bmc-password>
        disableCertificateVerification: true
      bootMACAddress: <MAC-cp0>
      rootDeviceHints:
        deviceName: /dev/vda
    # cp-1, cp-2, worker-0, worker-1: same shape, different BMC IP / system id / MAC
fips: false
pullSecret: '<contents of pull-secret.json or mirror-pull-secret.json, one line>'
sshKey: '<contents of ~/.ssh/id_ed25519.pub>'
# disconnected installs only:
imageContentSources:
- mirrors:
  - <mirror-host>:8443/openshift/release-images
  source: quay.io/openshift-release-dev/ocp-release
- mirrors:
  - <mirror-host>:8443/openshift/release
  source: quay.io/openshift-release-dev/ocp-v4.0-art-dev
additionalTrustBundle: |
  <contents of /opt/quay/quay-rootCA/rootCA.pem>
```

Notes:

- **`hosts[].bmc` is optional for this flow.** You are booting the nodes
  yourself (§11), so the installer never has to reach Redfish. Keep it if you
  want the association recorded, but understand that a hardcoded
  `.../Systems/<uid>` **breaks silently the moment Troshka recreates that VM**
  (§1.5.1). If you keep it, plan to re-run `agent create image` after any VM
  recreation.
- `bootMACAddress` and `rootDeviceHints` must agree with `agent-config.yaml`
  (§8) and with the topology values from §3.
- `clusterNetwork` must not overlap `machineNetwork` (`10.0.0.0/24`).
- `hyperthreading` is removed: it is deprecated and no longer influences the
  resulting machine config.
- `rootDeviceHints.deviceName: /dev/vda` assumes a virtio-blk OS disk, which is
  the template default. Confirm with `lsblk` in the node console if the
  template uses a different disk model. **(unverified per template)**

Resolve placeholders:

```bash
export PULL_SECRET=$(jq -c . ~/ocp-install/mirror-pull-secret.json)   # or pull-secret.json (connected)
export SSH_KEY=$(cat ~/.ssh/id_ed25519.pub)
# fill the YAML with yq, or by hand — do not use sed
```

Back it up before generating anything; `agent create image` **consumes**
`install-config.yaml`:

```bash
cp install-config.yaml install-config.yaml.bak && chmod 600 install-config.yaml*
```

---

## 8. `agent-config.yaml`

```yaml
apiVersion: v1beta1
kind: AgentConfig
metadata:
  name: ocp
rendezvousIP: 10.0.0.10
additionalNTPSources:
- 10.0.0.1
hosts:
- hostname: cp-0
  role: master
  interfaces:
  - name: enp1s0
    macAddress: <MAC-cp0>
  rootDeviceHints:
    deviceName: /dev/vda
  networkConfig:
    interfaces:
    - name: enp1s0
      type: ethernet
      state: up
      ipv4:
        enabled: true
        address:
        - ip: 10.0.0.10
          prefix-length: 24
        dhcp: false
    dns-resolver:
      config:
        server:
        - 10.0.0.2          # Troshka dnsmasq. NOT 10.0.0.1.
    routes:
      config:
      - destination: 0.0.0.0/0
        next-hop-address: 10.0.0.1
        next-hop-interface: enp1s0
# cp-1 (10.0.0.11), cp-2 (10.0.0.12), worker-0 (10.0.0.20), worker-1 (10.0.0.21):
# identical structure, changing hostname / MAC / static ip only.
```

Hard requirements:

- **`dns-resolver.config.server` must be `10.0.0.2`.** `10.0.0.1` is a router
  and refuses DNS; using it makes the agent installer's network check fail with
  `lookup quay.io on 10.0.0.1:53: connection refused`. This applies to **every**
  host block.
- **`additionalNTPSources: 10.0.0.1` is fine — leave it alone.** Troshka has no
  NTP server and `.1` answers nothing on UDP/123, so the installer logs a
  per-host "couldn't synchronize with any NTP server" warning and marks the host
  `insufficient`. That warning does **not** stop the install (observed). Only
  switch to `10.0.0.50` if you opt into §1.2, and then rebuild the ISO.
- `next-hop-address` **is** `10.0.0.1` (gateway), unlike the DNS field.
- `interfaces[].macAddress` is the **cluster NIC** MAC from §3, not the BMC NIC.
- Static IPs must match what the topology and dnsmasq leases expect.

---

## 9. Create the agent ISO

```bash
cd ~/ocp-install/cluster
ls -l install-config.yaml agent-config.yaml
openshift-install --dir . agent create image 2>&1 | tee agent-create-image.log
ls -lh agent.x86_64.iso
```

The ISO is roughly 1.2–1.5 GB and embeds the RHCOS image plus ignition for all
five nodes. It must be **smaller than 5 GiB** (the BMC media `DataVolume`
size).

Confirm the embedded network config before booting:

```bash
grep -A3 dns-resolver agent-config.yaml     # must show 10.0.0.2 in every host
```

---

## 10. Serve the ISO so the BMC pods can fetch it

### 10.1 Open the bastion firewall (do this first)

The RHEL bastion runs **firewalld**, whose default zone allows only SSH and
DHCPv6-client. Everything this procedure serves is blocked until you open it.
Troshka's own automated install does exactly this
(`sudo firewall-cmd --add-port=<port>/tcp --permanent && sudo firewall-cmd --reload`)
before it starts the ISO server — treat it as required, not optional.

Two ports matter:

| Port | Serves | Source |
| --- | --- | --- |
| `8089` | the agent ISO | BMC pods, `192.168.100.0/24` |
| `8443` | the Quay mirror registry (disconnected only) | cluster nodes, `10.0.0.0/24` |

```bash
# 1. is firewalld actually running? (if not, skip this section)
systemctl is-active firewalld

# 2. which zone owns which NIC — the BMC NIC and cluster NIC can differ
sudo firewall-cmd --get-active-zones
# public
#   interfaces: enp1s0 enp2s0     <- both legs in one zone is the common case

# 3. ISO port (the BMC pods fetch from you)
sudo firewall-cmd --add-port=8089/tcp --permanent
sudo firewall-cmd --reload

# 4. disconnected only: let the cluster nodes reach the mirror
sudo firewall-cmd --add-port=8443/tcp --permanent
sudo firewall-cmd --reload

# 5. verify runtime AND permanent config
sudo firewall-cmd --list-all
sudo firewall-cmd --permanent --list-all
```

If step 2 shows the BMC NIC in its own zone, add the port there too:

```bash
sudo firewall-cmd --zone=<bmc-zone> --add-port=8089/tcp --permanent
sudo firewall-cmd --reload
```

Rules of thumb:

- `--permanent` does nothing until `--reload`. Adding a port **without**
  `--permanent` (what the original guide did) survives only until the next
  reload or reboot.
- No `--zone` means *default zone*, which is what the product relies on. Whether
  the bastion's BMC NIC falls into the default zone is template-dependent —
  check `--get-active-zones` instead of assuming.
- `8443` is mandatory for a disconnected install: both the installer and the
  nodes pull `https://<mirror-host>:8443` directly.
- This is host firewalld on the bastion only. The gateway port forwards (§4) are
  DNAT rules on the Troshka gateway pod and are unrelated.

### 10.2 Serve the ISO

The BMC pod pulls the ISO server-side, over `192.168.100.0/24`. Serve it on the
bastion and advertise the **BMC-network** address.

```bash
cd ~/ocp-install/cluster
nohup python3 -m http.server 8089 --bind 0.0.0.0 > /tmp/ocp-iso-http.log 2>&1 &

# proves the listener and the file (run from the bastion itself)
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.100.51:8089/agent.x86_64.iso   # -> 200
curl -s -o /dev/null -w '%{http_code}\n' http://10.0.0.50:8089/agent.x86_64.iso        # -> 200
```

These curls run *from the bastion*, so they confirm the server and file only —
they do **not** prove the BMC pod can reach it (nor that firewalld lets it).
That is proven by `InsertMedia` succeeding (§11.2), or by the CDI `502` error if
it cannot.

`8089` is chosen deliberately: Troshka's own install serves agent ISOs from
`8080` upward, so a deploy running at the same time cannot collide with you.

Use `http://192.168.100.51:8089/agent.x86_64.iso` as `ISO_URL` in §11.

Do **not** use `10.0.0.50` here. Verified on a live deployment the BMC pod has no
route to the cluster network:

```bash
# run INSIDE the BMC pod
curl -s -o /dev/null -w '%{http_code}\n' --max-time 6 http://10.0.0.50:8089/agent.x86_64.iso   # -> 000
curl -sk -o /dev/null -w '%{http_code}\n' --max-time 6 https://10.0.0.50:8443/v2/               # -> 000
curl -s  -o /dev/null -w '%{http_code}\n' --max-time 6 http://192.168.100.51:8089/agent.x86_64.iso # -> 200
```

The `.50` curl in the previous block only proves the listener is bound on all
interfaces; it never exercises the BMC leg. `10.0.0.50` *is* correct for the
mirror host used by the cluster nodes (`https://10.0.0.50:8443`), which is a
different consumer.
**(verified 2026-12-08)**

### 10.3 Who can run which check (and what "inside the BMC pod" means)

The reachability is directional, and only one direction is yours to test:

| Test | Who can run it | What it proves |
| --- | --- | --- |
| bastion -> `http://192.168.100.<n>:8000/redfish/v1/Systems` | **you, on the bastion** | the BMC endpoint you will drive in §11 is reachable from the only VM with a leg on the BMC network |
| bastion -> `http://192.168.100.51:8089/agent.x86_64.iso` | you, on the bastion | your ISO server is listening and the file is there (it curls itself) |
| BMC pod -> `http://192.168.100.51:8089/agent.x86_64.iso` | **Troshka operator only** | the BMC can actually fetch your ISO |

The bastion holds `192.168.100.51` on the project's BMC bridge, so it is the
place you run every Redfish call in this guide. `InsertMedia` is the case where
the *other* direction matters — the BMC fetches the ISO server-side — and that
check lives in the virtual BMC pod on the Troshka **management** cluster
(`oc exec -n troshka-<project> deploy/bmc-<project> -- curl ...`). **Project
users have no access to that cluster**, so treat it as an operator check.

You have an equivalent, and it is the authoritative one: run `InsertMedia`
(§11.2). **204 means the BMC fetched the ISO; a CDI `expected status code 200,
got 502` means it could not.** Same information, no operator access needed.

Two things this section is **not**:

- **Not the node shell.** The nodes are RHCOS — there is no password and no
  console login. `ssh core@10.0.0.10` works only with the key you put in
  `sshKey` in `install-config.yaml` (the bastion's `~/.ssh/id_ed25519` if you
  generated it in §5); if the key came from the template or from someone else,
  you cannot log in. Use the Troshka **VNC console** (project -> VM -> Console)
  when you need a node shell.
- **Not a valid test from a node anyway.** Nodes sit on the cluster network
  (`10.0.0.0/24`) and have no route to `192.168.100.0/24`; a `curl` from there
  proves nothing about the BMC leg.

---

## 11. Boot each node via Redfish

### 11.1 The boot-order pitfall — read this first

Troshka maps the Redfish boot target **`Cd`** to **disk first, CD second**: an
empty disk falls through to the CD on first boot, and post-install reboots go
back to the disk. That is deliberate, and it means:

> **An agent ISO will not boot on a node that already has a bootable OS.**
> The node boots its installed OS, never the CD, and your install silently
> stalls.

**Blank the disk. That is the supported way, and the only reliable one.**

- **Recommended:** wipe the OS disk(s) first, keep Troshka's disk-first ordering,
  and just boot. Firmware skips the empty disk, boots the CD, the installer
  writes the disk, and the post-install reboot lands on the installed OS. This
  is the flow that produced a verified 3-CP + 2-worker cluster.
- **Do *not* hand-set `cdrom: bootOrder 1`.** It looks like it works — the
  installer runs and writes the disk — but the guest then reboots *inside the
  same domain*, which still has the CD at boot index 1, so it re-enters the
  installer. The installer reports exactly this and stops:

```
Host cp-1 Expected the host to boot from disk, but it booted the installation
image - please reboot and fix boot order to boot from disk
Host cp-1: installing-in-progress -> installing-pending-user-action
cluster has stopped installing... working to recover installation
```

  By the time you could restore the ordering, those hosts have been reset
  mid-install and their disks are not bootable, so a restart falls through to
  the CD again — you get a reinstall loop. KubeVirt cannot auto-revert a domain's
  boot order (`rebootPolicy: Terminate` is not available), which is why Troshka's
  driver keeps `Cd` disk-first in the first place.

If you already booted CD-first and hit that message: ForceOff those hosts, wipe
the disks, set the ordering back to disk-first, and boot again. Patch the
`VirtualMachine` template (`disk: 1`, `cdrom: 2`) so the recreated domain uses
it — remember Troshka's operator can reconcile that spec, and a redeploy replaces
it.

### 11.2 Per-node sequence

Run these **on the bastion** (it is the only VM with a leg on the BMC
network, §10.3). For each node, re-enumerate the system id first (never reuse a
cached one):

```bash
BMC_IP=192.168.100.10
ISO_URL='http://192.168.100.51:8089/agent.x86_64.iso'

SYS=$(curl -s "http://$BMC_IP:8000/redfish/v1/Systems" \
      | jq -r '.Members[0]["@odata.id"]' | xargs basename)
echo "BMC $BMC_IP -> system id $SYS"
```

Eject any stale media, then insert:

```bash
curl -sk -u "$BMC_USER:$BMC_PASS" -X POST \
  "http://$BMC_IP:8000/redfish/v1/Systems/$SYS/VirtualMedia/Cd/Actions/VirtualMedia.EjectMedia" \
  -H 'Content-Type: application/json' -d '{}'

curl -sk -u "$BMC_USER:$BMC_PASS" -X POST \
  "http://$BMC_IP:8000/redfish/v1/Systems/$SYS/VirtualMedia/Cd/Actions/VirtualMedia.InsertMedia" \
  -H 'Content-Type: application/json' \
  -d "{\"Image\":\"$ISO_URL\",\"Inserted\":true}"
```

InsertMedia returns 204 only after the CDI import succeeds (the 5 GiB /
~300 s limit from §1.5 applies). Then set a one-shot CD boot and **restart**:

```bash
curl -sk -u "$BMC_USER:$BMC_PASS" -X PATCH \
  "http://$BMC_IP:8000/redfish/v1/Systems/$SYS" \
  -H 'Content-Type: application/json' \
  -d '{"Boot":{"BootSourceOverrideTarget":"Cd","BootSourceOverrideEnabled":"Once"}}'

curl -sk -u "$BMC_USER:$BMC_PASS" -X POST \
  "http://$BMC_IP:8000/redfish/v1/Systems/$SYS/Actions/ComputerSystem.Reset" \
  -H 'Content-Type: application/json' \
  -d '{"ResetType":"ForceRestart"}'
```

Why these exact values:

- **`ForceRestart`, not `On`.** `On` on an already-running VM is a no-op in
  Troshka's BMC emulator — the new boot order never takes effect. v1 used
  `On`.
- **No `BootSourceOverrideMode`.** The emulator ignores it; UEFI/legacy comes
  from the VM firmware. v1 sent `"UEFI"`, which did nothing.
- **`Once` does not give you CD-first today.** The current operator maps a `Cd`
  target to *disk-first* `bootOrder` (§11.1), and restores the temporary
  ordering on the **next power command** — it does not hold CD-first for the
  boot you just requested. On a node with a bootable OS this PATCH+restart is
  therefore just a reboot: use one of the two §11.1 workarounds (blank disk, or
  hand-set `cdrom: 1` / disk `2`) and restore the ordering afterwards.

Check the state:

```bash
curl -sk -u "$BMC_USER:$BMC_PASS" "http://$BMC_IP:8000/redfish/v1/Systems/$SYS" \
  | jq '{PowerState, Boot}'
```

Repeat for cp-1 `192.168.100.11`, cp-2 `192.168.100.12`, worker-0,
worker-1 — **using the `bmc_ip` values from §3**, which may not follow that
pattern.

---

## 12. Monitor the installation

> **In `manual` mode Troshka has no progress panel.** The cluster box shows a
> neutral **MANUAL** badge and states that Troshka does not track the install —
> no log, no elapsed time, no harvested credentials. Watch it with the commands
> below (run on the bastion) or on the node console. The live log + step ladder
> only exist for `pod` and `bastion` installs (§2.1).

```bash
cd ~/ocp-install/cluster

# optional, if your openshift-install supports it for agent installs
openshift-install --dir . agent wait-for bootstrap-complete --log-level=info \
  2>&1 | tee bootstrap.log

openshift-install --dir . agent wait-for install-complete --log-level=info \
  2>&1 | tee install-complete.log
```

Expect roughly 20–40 minutes to bootstrap and 30–60 minutes to full install on
this VM sizing.

From a second terminal:

```bash
export KUBECONFIG=~/ocp-install/cluster/auth/kubeconfig
watch -n 10 'oc get nodes'
watch -n 10 'oc get clusteroperators'

# fallback if CSRs are left pending (the installer normally approves them)
oc get csr | grep Pending
oc get csr -o go-template='{{range .items}}{{if not .status}}{{.metadata.name}}{{"\n"}}{{end}}{{end}}' \
  | xargs -r oc adm certificate approve
```

---

## 13. Post-install verification

```bash
export KUBECONFIG=~/ocp-install/cluster/auth/kubeconfig

oc get nodes -o wide                 # all Ready
oc get clusterversion                # Available=True, Progressing=False
oc get clusteroperators              # all Available=True, Degraded=False
oc get pods -A | grep -v Running | grep -v Completed
oc whoami --show-console
sudo cat ~/ocp-install/cluster/auth/kubeadmin-password   # store in a vault, then delete
```

Disconnected installs only:

```bash
oc get imagedigestmirrorset
oc get imagetagmirrorset
oc get imagecontentsourcepolicy      # legacy; empty on modern clusters is expected
```

### 13.1 Console access from your workstation

Do **not** edit `/etc/hosts` to point `*.apps.ocp.local` at the old CI gateway
IP — that address belongs to a different environment. Two working options:

```bash
# Option A (reliable): tunnel the ingress VIP through the bastion
ssh -N -L 8443:10.0.0.5:443 -p "$BASTION_PORT" cloud-user@"$BASTION_GW"
# then browse https://localhost:8443 with Host: console-openshift-console.apps.ocp.local
# (use a browser extension or curl -H to set the Host header)
```

```bash
# Option B: if your deployment's gateway forwards 443 -> 10.0.0.5:443,
# add the gateway hostname to /etc/hosts for the console FQDN.
```

Option B depends on the per-deployment port-forward map, which changes between
deployments and cannot be assumed.
**(unverified — gateway port-forward table is site-specific)**

---

## 14. Day-2 operators

Only after the cluster is healthy and — for disconnected installs — after you
have confirmed the catalogs were mirrored.

```bash
cat << 'EOF' | oc apply -f -
apiVersion: v1
kind: Namespace
metadata:
  name: openshift-nmstate
---
apiVersion: operators.coreos.com/v1
kind: OperatorGroup
metadata:
  name: openshift-nmstate
  namespace: openshift-nmstate
spec:
  targetNamespaces:
  - openshift-nmstate
---
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: kubernetes-nmstate-operator
  namespace: openshift-nmstate
spec:
  channel: stable
  installPlanApproval: Automatic
  name: kubernetes-nmstate-operator
  source: redhat-operators
  sourceNamespace: openshift-marketplace
EOF
```

```bash
cat << 'EOF' | oc apply -f -
apiVersion: v1
kind: Namespace
metadata:
  name: metallb-system
---
apiVersion: operators.coreos.com/v1
kind: OperatorGroup
metadata:
  name: metallb-operator
  namespace: metallb-system
spec:
  targetNamespaces:
  - metallb-system
---
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: metallb-operator
  namespace: metallb-system
spec:
  channel: stable
  installPlanApproval: Automatic
  name: metallb-operator
  source: redhat-operators
  sourceNamespace: openshift-marketplace
EOF
```

Wait for the CSVs:

```bash
oc get csv -A | grep -E 'nmstate|metallb'
```

---

## 15. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `lookup quay.io on 10.0.0.1:53: connection refused` during install | `agent-config.yaml` has `dns-resolver: 10.0.0.1`. Change to `10.0.0.2` in **every** host and rebuild the ISO. |
| `InsertMedia` returns 500 / CDI reports `expected status code 200, got 502` | The BMC pod could not fetch the ISO. Use `http://192.168.100.51:8089/...`, confirm the bastion firewall allows 8089 on the BMC-network zone, and confirm the URL works with `curl -I`. |
| `InsertMedia` returns 502 / import times out (~300 s) | Download too slow or ISO > 5 GiB (the media `DataVolume` is 5 GiB). |
| Node boots its old OS instead of the ISO | Cd is disk-first (§11.1). **Blank the OS disk** — do not hand-set `cdrom: 1`, which produces the reinstall loop described in §11.1. |
| `ForceRestart`/boot override seems ignored | You used `ResetType: "On"` on a running VM — that is a no-op. Use `ForceRestart`. |
| Redfish 404 on `/redfish/v1/Systems/<old-uid>` | The VM was recreated; the system id (VM UID) changed. Re-enumerate `/redfish/v1/Systems` on that BMC IP. |
| Insert/boot rejected with `origin_checkpoint_pending` | The operator is holding the command until a signed custody checkpoint is acknowledged. **Do not hand-edit project status.** Wait for the checkpoint to settle (or let Troshka reconcile it), then retry. |
| 404 fetching MACs from `/redfish/v1/Systems/<id>/EthernetInterfaces/1` | The Troshka Redfish emulator does not serve `EthernetInterfaces`. Read MACs from the project topology/UI (§3). |
| SSH to bastion freezes | `-o ServerAliveInterval=15`. If the session is unstable, check the bastion MTU. |
| Bootstrap stuck | Watch the rendezvous node (cp-0) console via the Troshka VNC console. Check DNS from the node: `dig api.ocp.local @10.0.0.2`. |
| Cluster box shows **ERROR** + "No install log yet." during a hand-run install | The project is not marked manual, so Troshka armed an install monitor with nothing to poll. Set `install_via: manual` (§2.1) and clear the stale status. |
| `Power command did not complete` (502) — and every later power/boot call fails the same way | A previous power command left an unclosed `dispatched` step in Troshka's BMC authority record, which pins the namespace guard. You cannot clear it from Redfish: report it with the timestamp, and an operator must release the registry entry (`bmc-registry-*` in the `troshka-operator` namespace). |
| Host marked `insufficient` — "Host couldn't synchronize with any NTP server" | **Expected, non-blocking.** Troshka provides no NTP server (`10.0.0.1`/`.2` answer nothing on UDP/123) and the install proceeds anyway. Ignore it, or opt into §1.2 (bastion as NTP) and rebuild with `additionalNTPSources: [10.0.0.50]`. |
| Mirror unreachable | `curl -sk https://<mirror-host>:8443/health/instance`; `sudo podman ps`; restart `quay-app quay-postgres quay-redis`. |
| `ImagePullBackOff` on a disconnected cluster | `oc get imagedigestmirrorset`, `oc get imagetagmirrorset`; verify the mirror has the image: `curl -sk https://<mirror-host>:8443/v2/_catalog`. |
| Operators degraded | `oc get co <name> -o yaml`; `oc get events -A --sort-by=.lastTimestamp \| tail -20`. |
| `openshift-install` version mismatch | `openshift-install version` must equal the mirrored release exactly. |
| Cluster DNS wrong *inside* the cluster after install | Nodes must resolve via `10.0.0.2`; a node with `10.0.0.1` in `/etc/resolv.conf` was built from a bad `agent-config.yaml`. |

---

## 16. Cleanup

```bash
# 1. stop the ISO server
pkill -f 'python3 -m http.server 8089'

# 2. power off every node (re-enumerating ids — they may have changed)
for BMC_IP in <bmc-ip-cp0> <bmc-ip-cp1> <bmc-ip-cp2> <bmc-ip-w0> <bmc-ip-w1>; do
  SYS=$(curl -s "http://$BMC_IP:8000/redfish/v1/Systems" \
        | jq -r '.Members[0]["@odata.id"]' | xargs basename)
  curl -sk -u "$BMC_USER:$BMC_PASS" -X POST \
    "http://$BMC_IP:8000/redfish/v1/Systems/$SYS/Actions/ComputerSystem.Reset" \
    -H 'Content-Type: application/json' -d '{"ResetType":"ForceOff"}'
  echo "powered off $BMC_IP ($SYS)"
done
```

Then remove the artifacts and, for disconnected installs, the registry:

```bash
rm -rf ~/ocp-install/cluster && mkdir -p ~/ocp-install/cluster
sudo ~/ocp-install/mirror-registry uninstall --quayRoot /opt/quay -v
```

Restore any boot-order changes you made in §11.1 (remove the temporary
`bootOrder` entries, or let the project redeploy reset the VM spec).

> `openshift-install destroy cluster --dir .` was the v1 teardown step for an
> **agent-based** install. It has not been verified for the current Troshka
> version: `agent create image` consumes `install-config.yaml`, and the
> authoritative cleanup for a Troshka project is to **wipe the node disks and
> delete/undeploy the project**, letting Troshka reclaim the VMs, BMCs and
> storage.
> **(unverified for the current Troshka version — do not rely on it as the
> primary path)**

---

## 17. What changed vs the original guide

Old → new, with the reason. Everything here was either contradicted by the
current Troshka implementation or was specific to the old dedicated-CI lab.

| # | Topic | Original | Updated | Why |
| --- | --- | --- | --- | --- |
| 1 | Node DNS resolver (agent-config, all 5 hosts) | `10.0.0.1` | `10.0.0.2` | `10.0.0.1` is a router that refuses DNS; dnsmasq is `.2`. The wrong value aborts the install with `lookup quay.io on 10.0.0.1:53: connection refused`. |
| 2 | DNS check in troubleshooting | `dig api.ocp.local @10.0.0.1` | `@10.0.0.2` | Same reason — the resolver is `.2`. |
| 3 | NTP source (`additionalNTPSources`) | `10.0.0.1` | **`10.0.0.1` — unchanged** (optional: bastion via §1.2) | Troshka provides **no** NTP: measured from the node network, `10.0.0.1:123` and `10.0.0.2:123` time out. The installer warns (`insufficient`) but proceeds (observed), so no change is required — v2.0 wrongly called this value "verified"; it is harmless, not authoritative. |
| 4 | Bastion addressing | "BMC IP `192.168.100.50`" | Bastion has **no BMC**; its BMC-side NIC is `192.168.100.51` | `192.168.100.10–.50` are virtual BMC addresses; VM NICs get DHCP from `.51`. |
| 5 | Node BMC IPs | Fixed pattern `.10/.11/.12` and `.20/.21` | Per-node `bmc_ip` read from the project topology | Troshka assigns BMC addresses per node; assuming the offset pattern collides or 404s. |
| 6 | Gateway SSH endpoint | `cloud-user@150.238.17.63 -p 2222` | `<gateway-host>` / `<forwarded-port>` from the project Access panel | The old address belongs to the dedicated CI deployment; each project gets its own gateway. |
| 7 | Bastion password | an inline plaintext CI password | Removed — operator-supplied or key-injected | No credentials belong in a runbook. |
| 8 | BMC credentials | hardcoded `admin` / default password | Project BMC credentials in `$BMC_USER` / `$BMC_PASS` | The virtual BMC pods use per-project credentials, not a fixed CI pair. |
| 9 | Mirror registry password | `--initPassword <plaintext>` | Flag removed; set from a secret store | Same — never record secrets. |
| 10 | Redfish system id | "Sushy/libvirt UUID … from the Troshka dashboard" | KubeVirt **VM UID**, changes on every VM recreate; re-enumerate each run | Reusing a captured UID is the single most common cause of Redfish 404s after a redeploy. |
| 11 | Virtual media path | `/redfish/v1/Managers/<id>/VirtualMedia/Cd/Actions/...` | `/redfish/v1/Systems/<id>/VirtualMedia/Cd/Actions/...` | The Systems tree is the canonical, documented path (Managers is also served, but Systems is what to use). |
| 12 | Boot override payload | Included `"BootSourceOverrideMode":"UEFI"` | Removed; send only `BootSourceOverrideTarget` + `BootSourceOverrideEnabled` | The emulator ignores the mode field; firmware comes from the VM spec. |
| 13 | Power action after boot override | `{"ResetType":"On"}` | `{"ResetType":"ForceRestart"}` | `On` is a no-op on a running VM, so the one-shot CD boot never took effect. |
| 14 | Booting the ISO on an installed node | (not addressed) | New §11.1: Cd is **disk-first**; **blank the disk** and boot | Troshka deliberately makes `Cd` a fallback. v2.1 also offered `cdrom: 1`; a live run showed that produces a reinstall loop (the guest reboots inside the same CD-first domain and re-enters the installer), so v2.2 removes it. |
| 15 | ISO URL | `http://10.0.0.50:8089/agent.x86_64.iso` | `http://192.168.100.51:8089/agent.x86_64.iso` | The BMC pod fetches the ISO server-side and must reach it over `192.168.100.0/24`. |
| 16 | ISO hosting failure mode | (not addressed) | New: firewall/502 note, 5 GiB `DataVolume`, ~300 s import window | A blocked port surfaces as CDI `expected status code 200, got 502`; the media volume is only 5 GiB. |
| 17 | MAC discovery | `virsh domiflist` and Redfish `EthernetInterfaces/1` | Project topology / UI `nics[].mac` | Troshka is KubeVirt (no `virsh` on the node host), and its Redfish emulator does not serve `EthernetInterfaces`. |
| 18 | `hyperthreading: Enabled` | Present in compute/controlPlane | Removed | Deprecated and no longer influences the machine config. |
| 19 | `install-config.yaml` `hosts[].bmc` | Presented as required | Marked optional for a manual (externally booted) flow, with a UID-churn warning | The installer never contacts Redfish in this flow; hardcoded UIDs rot on VM recreation. |
| 20 | oc-mirror archive flag | `--from mirror_seq1_000000.tar` | `--from file://./mirror-output` (archive **directory**) | oc-mirror v2 mirrors from the workspace directory produced by the `file://` run, not a single tarball. |
| 21 | Mirror hostname | `bastion` | `<mirror-host>` resolvable by the nodes (FQDN or `10.0.0.50`) | dnsmasq does not serve a `bastion` record; the TLS cert is issued for the string you pass. |
| 22 | Image-source check | `oc get imagecontentsourcepolicy` only | `oc get imagedigestmirrorset,imagetagmirrorset` (ICSP noted as legacy) | Modern installs emit IDMS/ITMS, not ICSP. |
| 23 | Console access | `/etc/hosts` → `150.238.17.63` | SSH tunnel to `10.0.0.5:443`, or the deployment's own gateway | The old gateway IP belongs to another environment; `*.apps` resolves to the ingress VIP. |
| 24 | Template reference | `OCP-4.20-CPAT-RHOSO` while the body said 4.22 | "Use the template matching the OCP version you will install" | v1 was internally inconsistent about the release. |
| 25 | Teardown | `openshift-install destroy cluster --dir .` | Wipe node disks + undeploy/delete the project (**destroy marked unverified**) | `agent create image` consumes `install-config.yaml`; project deletion is the authoritative cleanup. |
| 26 | `origin_checkpoint_pending` | (not addressed) | New troubleshooting row: wait, do not hand-edit project status | The operator holds boot/media commands until a signed custody checkpoint is acknowledged. |
| 27 | Bastion firewall | `--add-port=8089/tcp` (runtime only), no `8443` rule | `--permanent` + `--reload` for `8089` **and** `8443`, plus a `--get-active-zones` check | v1's rule vanished on the next reload and never opened the mirror port, so nodes could not pull from `:8443`. |
| 28 | Install mode | *(none — every project was assumed Troshka-driven)* | `install_via: manual` (§2.1) | Without it a hand-run install gets an install monitor with nothing to poll and is flipped to `ocp_status=error`. |
| 29 | §11.2 claim that a `Once` override "returns to normal disk boot" | implied CD-first worked | corrected: `Cd` is disk-first and the ordering is restored on the next power command | Contradicted §11.1 and the operator code (`_boot_orders`). |
| 30 | §12 monitoring | implied the Troshka panel tracks any install | corrected: manual installs have no panel; use `agent wait-for install-complete` | Follows from #28. |

**Could not verify (kept, marked in-line):** the per-deployment gateway
port-forward table (2222/80/6443/443); whether the deployment gateway forwards
`443 → 10.0.0.5`; exact `oc-mirror`
`--from` flag for your build; `openshift-install destroy cluster` for agent
installs; `agent wait-for bootstrap-complete` on your `openshift-install`
version; interface naming (`enp1s0`) and disk device (`/dev/vda`) per template;
`mirror-registry --quayHostname` choice; bastion OS release (`RHEL 10.2`); whether the bastion's BMC NIC is in firewalld's default zone; whether `mirror-registry install` opens `8443` itself.
