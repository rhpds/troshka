"""sushy KubeVirt driver — translates Redfish to KubeVirt API calls."""

import json
import os
import re
import time
from hashlib import sha256
from threading import RLock

from kubernetes import client, config

_KUBEVIRT_API_GROUP = "kubevirt.io"
_KUBEVIRT_API_VERSION = "v1"
_VM_PLURAL = "virtualmachines"
_VMI_PLURAL = "virtualmachineinstances"

_CDI_API_GROUP = "cdi.kubevirt.io"
_CDI_API_VERSION = "v1beta1"
_DV_PLURAL = "datavolumes"

_VMEDIA_VOL_NAME = "vmedia-cd"
_VMEDIA_DV_SUFFIX = "-vmedia-cd"
_VMEDIA_DV_SIZE = "5Gi"
_VMEDIA_POLL_INTERVAL = 5
_VMEDIA_POLL_TIMEOUT = 300


class KubeVirtDriver:
    def __init__(self):
        config.load_incluster_config()
        self.custom_api = client.CustomObjectsApi()
        self.core_api = client.CoreV1Api()
        self.namespace = os.environ.get("SUSHY_NAMESPACE", "default")
        self.vm_map = json.loads(os.environ.get("SUSHY_VM_MAP", "{}"))
        # {system_id -> BMC IP}: lets the emulator present a per-IP scoped Systems
        # collection so each BMC IP behaves like a troshkad per-VM sushy instance.
        self.system_ips = json.loads(os.environ.get("SUSHY_SYSTEM_IPS", "{}"))
        self.storage_class = os.environ.get("SUSHY_STORAGE_CLASS", "")
        self._vmedia_state = {}
        self._command_media_lock = RLock()
        self.commands = None
        if os.environ.get("SUSHY_COMMANDS_ENABLED", "false").lower() == "true":
            from command_client import CommandClient

            self.commands = CommandClient.from_env(self.core_api)

    def _kv_name(self, identity):
        identity = identity.strip("/")
        return self.vm_map.get(identity, identity)

    def _get_vm(self, identity) -> dict:
        name = self._kv_name(identity)
        return self.custom_api.get_namespaced_custom_object(  # type: ignore[return-value]
            group=_KUBEVIRT_API_GROUP,
            version=_KUBEVIRT_API_VERSION,
            namespace=self.namespace,
            plural=_VM_PLURAL,
            name=name,
        )

    def _get_vmi(self, identity) -> dict | None:
        name = self._kv_name(identity)
        try:
            return self.custom_api.get_namespaced_custom_object(  # type: ignore[return-value]
                group=_KUBEVIRT_API_GROUP,
                version=_KUBEVIRT_API_VERSION,
                namespace=self.namespace,
                plural=_VMI_PLURAL,
                name=name,
            )
        except client.ApiException as e:
            if e.status == 404:
                return None
            raise

    def _get_vm_devices(self, identity):
        """Extract the devices dict from a VM spec."""
        vm = self._get_vm(identity)
        return (
            vm.get("spec", {})  # type: ignore[union-attr]  # type: ignore[union-attr]
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("devices", {})
        )

    def _patch_vm_devices(self, identity, disks, interfaces):
        """Build and apply a patch to update VM disk/interface boot order."""
        name = self._kv_name(identity)
        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "devices": {
                                "disks": disks,
                                "interfaces": interfaces,
                            }
                        }
                    }
                }
            }
        }
        self.custom_api.patch_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version=_KUBEVIRT_API_VERSION,
            namespace=self.namespace,
            plural=_VM_PLURAL,
            name=name,
            body=patch,
        )

    def get_power_state(self, identity):
        vmi = self._get_vmi(identity)
        if not vmi:
            return "Off"
        phase = vmi.get("status", {}).get("phase", "")  # type: ignore[union-attr]
        return "On" if phase == "Running" else "Off"

    def _delete_vmi(self, identity):
        """Delete a VMI (best-effort, ignores 404)."""
        name = self._kv_name(identity)
        try:
            self.custom_api.delete_namespaced_custom_object(
                group=_KUBEVIRT_API_GROUP,
                version=_KUBEVIRT_API_VERSION,
                namespace=self.namespace,
                plural=_VMI_PLURAL,
                name=name,
            )
        except client.ApiException:
            pass

    def _patch_vm_running(self, identity, running):
        """Set the VM's run state via whichever field the VM uses.

        KubeVirt rejects a VM that carries both spec.running and spec.runStrategy
        ("Running and RunStrategy are mutually exclusive"), so patch spec.runStrategy
        when the VM was created with it (modern VMs, e.g. runStrategy=Always) and fall
        back to the deprecated spec.running otherwise.
        """
        name = self._kv_name(identity)
        vm = self._get_vm(identity)
        spec = vm.get("spec", {}) if isinstance(vm, dict) else {}
        if spec.get("runStrategy"):
            body = {"spec": {"runStrategy": "Always" if running else "Halted"}}
        else:
            body = {"spec": {"running": running}}
        self.custom_api.patch_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version=_KUBEVIRT_API_VERSION,
            namespace=self.namespace,
            plural=_VM_PLURAL,
            name=name,
            body=body,
        )

    def set_power_state(self, identity, state):
        if self.commands is not None:
            self.commands.submit(identity, self._get_vm(identity), "power", {"state": state})
            return
        if state == "ForceRestart":
            self._delete_vmi(identity)
            self._patch_vm_running(identity, True)
            return
        running = state in ("On", "ForceOn")
        self._patch_vm_running(identity, running)
        if state in ("ForceOff", "GracefulShutdown"):
            self._delete_vmi(identity)

    def get_boot_device(self, identity):
        if self.commands is not None:
            override = self._command_boot_state(identity).get("device")
            if override:
                return override
        name = self._kv_name(identity)
        override = self._boot_device_override.get(name)
        if override:
            return override
        devices = self._get_vm_devices(identity)
        disks = devices.get("disks", [])
        interfaces = devices.get("interfaces", [])
        boot_items = []
        for d in disks:
            order = d.get("bootOrder")
            if order:
                boot_items.append((order, "Hdd" if "disk" in d else "Cd"))
        for iface in interfaces:
            order = iface.get("bootOrder")
            if order:
                boot_items.append((order, "Pxe"))
        boot_items.sort()
        return boot_items[0][1] if boot_items else "Hdd"

    _boot_once_overrides = {}
    _boot_device_override = {}

    @staticmethod
    def _strip_boot_orders(disks, interfaces):
        """Return copies of disks and interfaces with bootOrder removed."""
        clean_disks = []
        for d in disks:
            d_copy = dict(d)
            d_copy.pop("bootOrder", None)
            clean_disks.append(d_copy)
        clean_ifaces = []
        for i in interfaces:
            i_copy = dict(i)
            i_copy.pop("bootOrder", None)
            clean_ifaces.append(i_copy)
        return clean_disks, clean_ifaces

    @staticmethod
    def _set_boot_order_on(items, predicate, start_order):
        """Assign incrementing bootOrder to items matching predicate.

        Returns the next available order number.
        """
        order = start_order
        for item in items:
            if predicate(item):
                item["bootOrder"] = order
                order += 1
        return order

    @staticmethod
    def _assign_boot_orders(patch_disks, patch_ifaces, target_type):
        """Assign boot order numbers based on the target boot device type."""
        assign = KubeVirtDriver._set_boot_order_on
        if target_type == "interface":
            order = assign(patch_ifaces, lambda _: True, 1)
            assign(patch_disks, lambda d: "disk" in d or "cdrom" in d, order)
        elif target_type == "cdrom":
            # Disk first: empty disk falls through to CDROM on initial boot,
            # and reboots after install go to disk.  Revert to CD-first once
            # KubeVirt supports rebootPolicy: Terminate (guest reboots will
            # recreate the VMI from the reverted boot order).
            order = assign(patch_disks, lambda d: "disk" in d, 1)
            assign(patch_disks, lambda d: "cdrom" in d, order)
        else:
            assign(patch_disks, lambda d: "disk" in d, 1)

    _DEVICE_MAP = {"Pxe": "interface", "Hdd": "disk", "Cd": "cdrom"}

    def set_boot_device(self, identity, device, boot_enabled=None):
        if self.commands is not None:
            self.commands.submit(identity, self._get_vm(identity), "boot", {
                "device": device, "enabled": boot_enabled or "Continuous",
            })
            return
        name = self._kv_name(identity)
        devices = self._get_vm_devices(identity)
        disks = devices.get("disks", [])
        interfaces = devices.get("interfaces", [])

        if boot_enabled == "Once":
            self._boot_once_overrides[name] = {
                "disks": [
                    {d["name"]: d.get("bootOrder")} for d in disks if d.get("bootOrder")
                ],
                "interfaces": [
                    {i["name"]: i.get("bootOrder")}
                    for i in interfaces
                    if i.get("bootOrder")
                ],
            }
        else:
            self._boot_once_overrides.pop(name, None)

        self._boot_device_override[name] = device

        target_type = self._DEVICE_MAP.get(device, "disk")
        patch_disks, patch_ifaces = self._strip_boot_orders(disks, interfaces)
        self._assign_boot_orders(patch_disks, patch_ifaces, target_type)
        self._patch_vm_devices(identity, patch_disks, patch_ifaces)

        # KubeVirt can't change boot order on a running VMI — delete it so the
        # controller recreates it from the updated template.
        vmi = self._get_vmi(identity)
        if vmi:
            self._delete_vmi(identity)

    def get_boot_override_enabled(self, identity):
        if self.commands is not None:
            return self._command_boot_state(identity).get("enabled", "Continuous")
        name = self._kv_name(identity)
        return "Once" if name in self._boot_once_overrides else "Continuous"

    @staticmethod
    def _restore_boot_orders(items, saved_entries):
        """Restore saved boot orders onto a list of disks or interfaces."""
        for entry in saved_entries:
            for item_name, order in entry.items():
                if not order:
                    continue
                for item in items:
                    if item["name"] == item_name:
                        item["bootOrder"] = order

    def revert_boot_once(self, identity):
        if self.commands is not None:
            return  # The operator resets the retained override in the power command.
        name = self._kv_name(identity)
        self._boot_device_override.pop(name, None)
        saved = self._boot_once_overrides.pop(name, None)
        if saved is None:
            return

        devices = self._get_vm_devices(identity)
        disks = devices.get("disks", [])
        interfaces = devices.get("interfaces", [])

        for d in disks:
            d.pop("bootOrder", None)
        for i in interfaces:
            i.pop("bootOrder", None)

        self._restore_boot_orders(disks, saved.get("disks", []))
        self._restore_boot_orders(interfaces, saved.get("interfaces", []))
        self._patch_vm_devices(identity, disks, interfaces)

    def get_boot_mode(self, identity):
        vm = self._get_vm(identity)
        fw = (
            vm.get("spec", {})  # type: ignore[union-attr]
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("firmware", {})
        )
        if fw.get("bootloader", {}).get("efi"):
            return "UEFI"
        return "Legacy"

    def set_boot_mode(self, identity, mode):
        # No-op: boot mode is set at VM creation time via KubeVirt spec, not changeable at runtime
        pass

    def get_total_memory(self, identity):
        vm = self._get_vm(identity)
        res = (
            vm.get("spec", {})  # type: ignore[union-attr]
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("resources", {})
        )
        mem = res.get("requests", {}).get("memory", "0Mi")
        if mem.endswith("Mi"):
            return int(mem[:-2])
        if mem.endswith("Gi"):
            return int(mem[:-2]) * 1024
        return 0

    def get_total_cpus(self, identity):
        vm = self._get_vm(identity)
        cpu = (
            vm.get("spec", {})  # type: ignore[union-attr]
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("cpu", {})
        )
        return cpu.get("cores", 1)

    def get_nics(self, identity):
        vm = self._get_vm(identity)
        interfaces = (
            vm.get("spec", {})  # type: ignore[union-attr]
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("devices", {})
            .get("interfaces", [])
        )
        return [
            {"id": iface["name"], "mac": iface.get("macAddress", "")}
            for iface in interfaces
        ]

    def get_uuid(self, identity):
        vm = self._get_vm(identity)
        return (
            vm.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("firmware", {})
            .get("uuid", identity)
        )

    def get_bios_version(self, _identity):
        return "KubeVirt BIOS"

    def get_systems(self):
        vms: dict = self.custom_api.list_namespaced_custom_object(  # type: ignore[assignment]
            group=_KUBEVIRT_API_GROUP,
            version=_KUBEVIRT_API_VERSION,
            namespace=self.namespace,
            plural=_VM_PLURAL,
            label_selector="app=troshka",
        )
        if self.vm_map:
            return list(self.vm_map.keys())
        systems = []
        for vm in vms.get("items", []):  # type: ignore[union-attr]
            systems.append(vm["metadata"]["uid"])
        return systems

    def get_systems_for_ip(self, local_ip):
        """Return only the system(s) whose BMC IP is ``local_ip``.

        A multi-node cluster runs ONE sushy pod holding every node's BMC IP on
        net1, but the shared install client picks ``Members[0]`` per BMC IP — so
        each IP must present a single-system collection (exactly like troshkad's
        one-sushy-per-VM). Scopes by the destination IP the request arrived on.
        Falls back to all systems when no IP map is configured (SNO / legacy).
        """
        if self.system_ips and local_ip:
            scoped = [sid for sid, ip in self.system_ips.items() if ip == local_ip]
            if scoped:
                return scoped
        return self.get_systems()

    # ── Virtual Media ──

    def get_vmedia_state(self, identity, *, download=False):
        if self.commands is not None:
            if re.fullmatch(r"[0-9a-f]{32}", identity):
                return self._command_media_source(identity)
            if download:
                return {}  # Public download paths require the unguessable token.
            return self._command_media_state(identity)
        return self._vmedia_state.get(identity, {})

    def _command_media_state(self, identity):
        vm = self._media_vm(identity)
        attached = [v for v in vm["spec"]["template"]["spec"].get("volumes", []) if v.get("name") == "vmedia-cd"]
        if not attached:
            return {}
        if len(attached) != 1:
            raise RuntimeError("bmc_media_import_changed")
        dv_name = attached[0]["dataVolume"]["name"]
        dv = self.custom_api.get_namespaced_custom_object(
            group=_CDI_API_GROUP, version=_CDI_API_VERSION, namespace=self.namespace, plural=_DV_PLURAL, name=dv_name,
        )
        token = dv["spec"]["source"]["http"]["url"].rsplit("/", 1)[-1]
        state = self._command_media_source(token)
        current_vm = {key: vm["metadata"][key] for key in ("name", "uid")}
        if state and (state["vm"] != current_vm or state["dv_name"] != dv_name):
            raise RuntimeError("bmc_media_import_changed")
        return {**state, "inserted": bool(state)}

    def _command_media_source(self, token):
        state = self.commands.media_source(token, self._media_vm)
        if not state:
            return {}
        suffix = sha256(json.dumps(state["requestUid"], separators=(",", ":")).encode()).hexdigest()[:12]
        name = state["vm"]["name"] + "-vmedia-" + suffix
        try:
            dv = self.custom_api.get_namespaced_custom_object(
                group=_CDI_API_GROUP, version=_CDI_API_VERSION, namespace=self.namespace, plural=_DV_PLURAL, name=name,
            )
        except client.ApiException as error:
            if error.status == 404:
                return {}  # Ejected/retired media must not reappear after restart.
            raise RuntimeError("bmc_media_source_unavailable") from None
        if dv["metadata"].get("deletionTimestamp"):
            return {}
        self._verify_command_media(dv, state, token, name)
        return {**state, "dv_name": name}

    def _verify_command_media(self, dv, state, token, name):
        try:
            owner = {"apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine", **state["vm"], "controller": True}
            meta = dv["metadata"]
            creation = json.loads(meta["annotations"]["troshka.redhat.com/bmc-media-command"])
            expected_url = f"http://{os.environ['SUSHY_MEDIA_SERVICE']}.{self.namespace}.svc:8000/vmedia/download/{token}"
            if (meta["name"] != name or not meta["uid"] or meta.get("ownerReferences") != [owner]
                    or creation["uid"] != state["requestUid"] or creation["namespaceUid"] != self.commands.namespace_uid
                    or creation["rootUid"] != self.commands.root["uid"]
                    or dv["spec"]["source"] != {"http": {"url": expected_url}}):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("bmc_media_import_changed") from None

    def _command_boot_state(self, identity):
        annotations = self._get_vm(identity).get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
        return json.loads(annotations.get("troshka.redhat.com/bmc-boot-override", "{}"))

    def _insert_command(self, identity, image_url):
        from uuid import uuid4

        vm = self._media_vm(identity)
        token = uuid4().hex
        arguments = self.commands.media_arguments(token, identity, vm, image_url)
        # The immutable request retains encrypted source data on an unknown outcome.
        result = self.commands.submit(identity, vm, "insert", arguments)
        dv_name = result["dvName"]
        event, observed = self._wait_for_dv(dv_name)
        self._vmedia_state[identity] = {"url": image_url, "inserted": True, "dv_name": dv_name,
                                       "_dv_event": event, "_dv_result": observed}

    def _cleanup_stale_vmedia(self, identity, dv_name):
        """Remove leftover DV and CDROM from a previous attempt."""
        try:
            self.custom_api.delete_namespaced_custom_object(
                group=_CDI_API_GROUP,
                version=_CDI_API_VERSION,
                namespace=self.namespace,
                plural=_DV_PLURAL,
                name=dv_name,
            )
            time.sleep(2)
        except Exception:
            pass

        try:
            name = self._kv_name(identity)
            vm = self._get_vm(identity)
            volumes = vm.get("spec", {}).get("template", {}).get("spec", {}).get("volumes", [])  # type: ignore[union-attr]
            disks = vm.get("spec", {}).get("template", {}).get("spec", {}).get("domain", {}).get("devices", {}).get("disks", [])  # type: ignore[union-attr]
            new_volumes = [v for v in volumes if v.get("name") != _VMEDIA_VOL_NAME]
            new_disks = [d for d in disks if d.get("name") != _VMEDIA_VOL_NAME]
            if len(new_volumes) != len(volumes) or len(new_disks) != len(disks):
                self.custom_api.patch_namespaced_custom_object(
                    group=_KUBEVIRT_API_GROUP,
                    version=_KUBEVIRT_API_VERSION,
                    namespace=self.namespace,
                    plural=_VM_PLURAL,
                    name=name,
                    body={
                        "spec": {
                            "template": {
                                "spec": {
                                    "volumes": new_volumes,
                                    "domain": {"devices": {"disks": new_disks}},
                                }
                            }
                        }
                    },
                )
        except Exception:
            pass

    def _wait_for_dv(self, dv_name):
        """Poll a DataVolume until Succeeded, Failed, or timeout."""
        import threading

        event = threading.Event()
        result = {"phase": "Pending", "error": ""}

        def _poll():
            deadline = time.monotonic() + _VMEDIA_POLL_TIMEOUT
            while time.monotonic() < deadline:
                try:
                    dv = self.custom_api.get_namespaced_custom_object(
                        group=_CDI_API_GROUP,
                        version=_CDI_API_VERSION,
                        namespace=self.namespace,
                        plural=_DV_PLURAL,
                        name=dv_name,
                    )
                    phase = dv.get("status", {}).get("phase", "")  # type: ignore[union-attr]
                    result["phase"] = phase
                    if phase == "Succeeded":
                        event.set()
                        return
                    if phase in ("Failed", "Error"):
                        result["error"] = f"DataVolume {dv_name} failed: {phase}"
                        event.set()
                        return
                except Exception:
                    pass
                time.sleep(_VMEDIA_POLL_INTERVAL)
            result["error"] = f"DataVolume {dv_name} timed out"
            event.set()

        t = threading.Thread(target=_poll, daemon=True)
        t.start()
        return event, result

    def _media_vm(self, identity, expected_uid=None):
        vm = self._get_vm(identity)
        metadata = vm.get("metadata", {})
        if (
            metadata.get("name") != self._kv_name(identity)
            or not metadata.get("uid")
            or not metadata.get("resourceVersion")
            or metadata.get("deletionTimestamp")
        ):
            raise ValueError("Virtual machine identity unavailable for virtual media")
        if expected_uid is not None and metadata["uid"] != expected_uid:
            raise ValueError("Virtual machine identity changed during virtual media insertion")
        return vm

    def insert_image(self, identity, image_url, proxy_base_url):
        """Create CDI DataVolume, attach CDROM to VM, return immediately."""
        if self.commands is not None:
            with self._command_media_lock:
                self._insert_command(identity, image_url)
            return
        name = self._kv_name(identity)
        dv_name = f"{name}{_VMEDIA_DV_SUFFIX}"
        original = self._media_vm(identity)["metadata"]

        self.eject_image(identity)
        self._cleanup_stale_vmedia(identity, dv_name)

        proxy_url = f"{proxy_base_url}/vmedia/download/{identity}"

        dv_spec = {
            "apiVersion": f"{_CDI_API_GROUP}/{_CDI_API_VERSION}",
            "kind": "DataVolume",
            "metadata": {
                "name": dv_name,
                "namespace": self.namespace,
                "ownerReferences": [{
                    "apiVersion": f"{_KUBEVIRT_API_GROUP}/{_KUBEVIRT_API_VERSION}",
                    "kind": "VirtualMachine",
                    "name": name,
                    "uid": original["uid"],
                    "controller": True,
                }],
            },
            "spec": {
                "source": {"http": {"url": proxy_url}},
                "pvc": {
                    "accessModes": ["ReadWriteOnce"],
                    "volumeMode": "Filesystem",
                    "resources": {"requests": {"storage": _VMEDIA_DV_SIZE}},
                },
            },
        }
        if self.storage_class:
            dv_spec["spec"]["pvc"]["storageClassName"] = self.storage_class

        self.custom_api.create_namespaced_custom_object(
            group=_CDI_API_GROUP,
            version=_CDI_API_VERSION,
            namespace=self.namespace,
            plural=_DV_PLURAL,
            body=dv_spec,
        )

        event, result = self._wait_for_dv(dv_name)

        vm = self._media_vm(identity, expected_uid=original["uid"])
        volumes = list(
            vm.get("spec", {}).get("template", {}).get("spec", {}).get("volumes", [])
        )
        disks = list(
            vm.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("domain", {})
            .get("devices", {})
            .get("disks", [])
        )

        volumes.append(
            {
                "name": _VMEDIA_VOL_NAME,
                "dataVolume": {"name": dv_name},
            }
        )
        disks.append(
            {
                "name": _VMEDIA_VOL_NAME,
                "cdrom": {"bus": "sata"},
            }
        )

        self.custom_api.patch_namespaced_custom_object(
            group=_KUBEVIRT_API_GROUP,
            version=_KUBEVIRT_API_VERSION,
            namespace=self.namespace,
            plural=_VM_PLURAL,
            name=name,
            body={
                "metadata": {
                    "uid": original["uid"],
                    "resourceVersion": vm["metadata"]["resourceVersion"],
                },
                "spec": {
                    "template": {
                        "spec": {
                            "volumes": volumes,
                            "domain": {"devices": {"disks": disks}},
                        }
                    }
                }
            },
        )

        self._vmedia_state[identity] = {
            "url": image_url,
            "inserted": True,
            "dv_name": dv_name,
            "_dv_event": event,
            "_dv_result": result,
        }

    def eject_image(self, identity):
        """Remove CDROM from VM, delete DataVolume, and restart VMI if running.

        Checks the VM spec directly instead of relying on in-memory state,
        so ejecting works even if the BMC pod restarted since InsertMedia.
        """
        if self.commands is not None:
            with self._command_media_lock:
                self.commands.submit(identity, self._get_vm(identity), "eject", {})
                self._vmedia_state.pop(identity, None)
            return
        self._vmedia_state.pop(identity, None)
        name = self._kv_name(identity)
        self._boot_device_override.pop(name, None)
        dv_name = f"{name}{_VMEDIA_DV_SUFFIX}"
        removed = False

        try:
            vm = self._get_vm(identity)
            volumes = vm.get("spec", {}).get("template", {}).get("spec", {}).get("volumes", [])  # type: ignore[union-attr]
            disks = vm.get("spec", {}).get("template", {}).get("spec", {}).get("domain", {}).get("devices", {}).get("disks", [])  # type: ignore[union-attr]
            new_volumes = [v for v in volumes if v.get("name") != _VMEDIA_VOL_NAME]
            new_disks = [d for d in disks if d.get("name") != _VMEDIA_VOL_NAME]
            if len(new_volumes) != len(volumes) or len(new_disks) != len(disks):
                self.custom_api.patch_namespaced_custom_object(
                    group=_KUBEVIRT_API_GROUP,
                    version=_KUBEVIRT_API_VERSION,
                    namespace=self.namespace,
                    plural=_VM_PLURAL,
                    name=name,
                    body={
                        "spec": {
                            "template": {
                                "spec": {
                                    "volumes": new_volumes,
                                    "domain": {"devices": {"disks": new_disks}},
                                }
                            }
                        }
                    },
                )
                removed = True
        except Exception:
            pass

        try:
            self.custom_api.delete_namespaced_custom_object(
                group=_CDI_API_GROUP,
                version=_CDI_API_VERSION,
                namespace=self.namespace,
                plural=_DV_PLURAL,
                name=dv_name,
            )
        except Exception:
            pass

        if removed:
            self._delete_vmi(identity)
