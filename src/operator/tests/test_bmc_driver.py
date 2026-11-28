"""Tests for KubeVirtDriver (images/bmc/kubevirt_driver.py)."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest


class TestInsertImageIdentity:
    @staticmethod
    def vm(uid="original-vm", rv="17"):
        return {
            "metadata": {"name": "kv-vm-1", "uid": uid, "resourceVersion": rv},
            "spec": {"template": {"spec": {"volumes": [], "domain": {"devices": {"disks": []}}}}},
        }

    def prepare(self):
        drv, api, _ = _make_driver()
        # Earlier media removal has its own tests; isolate the create/attach
        # boundary so this test can model replacement between those operations.
        drv.eject_image = MagicMock()
        drv._cleanup_stale_vmedia = MagicMock()
        drv._wait_for_dv = MagicMock(return_value=(None, {}))
        return drv, api

    def test_new_media_owned_by_exact_vm_and_attachment_is_conditional(self):
        drv, api = self.prepare()
        api.get_namespaced_custom_object.side_effect = [self.vm(), self.vm(rv="19")]
        drv.insert_image("vm-uuid-1", "https://images.example/boot.iso", "http://proxy")
        created = api.create_namespaced_custom_object.call_args.kwargs["body"]
        assert created["metadata"]["ownerReferences"] == [{
            "apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine",
            "name": "kv-vm-1", "uid": "original-vm", "controller": True,
        }]
        attached = api.patch_namespaced_custom_object.call_args.kwargs["body"]
        assert attached["metadata"] == {"uid": "original-vm", "resourceVersion": "19"}
        assert attached["spec"]["template"]["spec"]["volumes"] == [
            {"name": "vmedia-cd", "dataVolume": {"name": "kv-vm-1-vmedia-cd"}}
        ]

    def test_vm_replacement_cannot_receive_original_media(self):
        drv, api = self.prepare()
        api.get_namespaced_custom_object.side_effect = [self.vm(), self.vm(uid="replacement")]
        with pytest.raises(ValueError, match="identity changed"):
            drv.insert_image("vm-uuid-1", "https://images.example/boot.iso", "http://proxy")
        api.patch_namespaced_custom_object.assert_not_called()
        assert not drv.get_vmedia_state("vm-uuid-1")

    def test_missing_vm_identity_blocks_media_creation(self):
        drv, api = self.prepare()
        vm = self.vm()
        vm["metadata"].pop("uid")
        api.get_namespaced_custom_object.return_value = vm
        with pytest.raises(ValueError, match="identity unavailable"):
            drv.insert_image("vm-uuid-1", "https://images.example/boot.iso", "http://proxy")
        drv.eject_image.assert_not_called()
        api.create_namespaced_custom_object.assert_not_called()


class TestOperatorCommands:
    @pytest.mark.parametrize("first_action", ["insert", "eject"])
    def test_media_commands_serialize_submission_and_source_cleanup(self, first_action):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        drv, _ = self.driver()
        first_entered, release_first, second_entered = Event(), Event(), Event()
        tokens = []

        def submit(identity, vm, action, arguments):
            if not first_entered.is_set():
                first_entered.set()
                assert release_first.wait(2)
            else:
                tokens.append(arguments["mediaToken"])
                second_entered.set()
            return {"dvName": "retained-media"}

        drv.commands.submit.side_effect = submit
        with ThreadPoolExecutor(max_workers=2) as pool:
            if first_action == "insert":
                first = pool.submit(drv.insert_image, "vm-uuid-1", "https://first.iso", "unused")
            else:
                first = pool.submit(drv.eject_image, "vm-uuid-1")
            assert first_entered.wait(2)
            second = pool.submit(drv.insert_image, "vm-uuid-1", "https://second.iso", "unused")
            try:
                assert not second_entered.wait(0.05)
            finally:
                release_first.set()
            first.result(timeout=2)
            second.result(timeout=2)
        assert drv._vmedia_state["vm-uuid-1"]["url"] == "https://second.iso"
        assert len(tokens) == 1

    @staticmethod
    def driver():
        drv, api, _ = _make_driver()
        api.get_namespaced_custom_object.return_value = TestInsertImageIdentity.vm()
        drv.commands = MagicMock()
        drv.commands.media_arguments.side_effect = lambda token, system, vm, url: {"mediaToken": token, "mediaCiphertext": "encrypted-source"}
        drv.commands.submit.return_value = {"dvName": "retained-media"}
        drv._wait_for_dv = MagicMock(return_value=(None, {}))
        return drv, api

    def recovery_driver(self, monkeypatch):
        from hashlib import sha256

        drv, api = self.driver()
        monkeypatch.setenv("SUSHY_MEDIA_SERVICE", "bmc-media-test")
        vm = {"name": "kv-vm-1", "uid": "original-vm"}
        name = "kv-vm-1-vmedia-" + sha256(b'"request-uid"').hexdigest()[:12]
        drv.commands.namespace_uid = "ns-uid"
        drv.commands.root = {"uid": "root-uid"}
        drv.commands.media_source.return_value = {"url": "https://images.example/recovered.iso", "system": "vm-uuid-1",
                                                   "requestUid": "request-uid", "vm": vm}
        dv = {"metadata": {"name": name, "uid": "dv-uid", "ownerReferences": [
            {"apiVersion": "kubevirt.io/v1", "kind": "VirtualMachine", **vm, "controller": True}],
            "annotations": {"troshka.redhat.com/bmc-media-command": json.dumps({
                "uid": "request-uid", "namespaceUid": "ns-uid", "rootUid": "root-uid"})}},
            "spec": {"source": {"http": {"url": f"http://bmc-media-test.{drv.namespace}.svc:8000/vmedia/download/" + "a" * 32}}}}
        api.get_namespaced_custom_object.return_value = dv
        return drv, api, dv

    def test_replacement_driver_reads_durable_source_when_memory_is_empty(self, monkeypatch):
        drv, _, _ = self.recovery_driver(monkeypatch)
        assert drv.get_vmedia_state("a" * 32)["url"] == "https://images.example/recovered.iso"

    def test_ejected_source_cannot_reappear_after_restart(self, monkeypatch):
        from kubernetes.client import ApiException

        drv, api, _ = self.recovery_driver(monkeypatch)
        api.get_namespaced_custom_object.side_effect = ApiException(status=404)
        assert drv.get_vmedia_state("a" * 32) == {}

    def test_redfish_media_state_recovers_from_current_attachment(self, monkeypatch):
        drv, api, dv = self.recovery_driver(monkeypatch)
        vm = TestInsertImageIdentity.vm()
        vm["spec"]["template"]["spec"]["volumes"] = [{"name": "vmedia-cd", "dataVolume": {"name": dv["metadata"]["name"]}}]
        api.get_namespaced_custom_object.side_effect = [vm, dv, dv]
        state = drv.get_vmedia_state("vm-uuid-1")
        assert state["inserted"] is True
        assert state["url"] == "https://images.example/recovered.iso"

    def test_public_download_cannot_use_a_known_system_id_instead_of_token(self):
        drv, api = self.driver()
        assert drv.get_vmedia_state("vm-uuid-1", download=True) == {}
        api.get_namespaced_custom_object.assert_not_called()

    @pytest.mark.parametrize("replacement", [False, True])
    def test_media_alias_transition_requires_same_vm_uid(self, monkeypatch, replacement):
        drv, api, dv = self.recovery_driver(monkeypatch)
        drv.commands.media_source.return_value["system"] = "kv-vm-1"
        vm = TestInsertImageIdentity.vm(uid="replacement" if replacement else "original-vm")
        vm["spec"]["template"]["spec"]["volumes"] = [{"name": "vmedia-cd", "dataVolume": {"name": dv["metadata"]["name"]}}]
        api.get_namespaced_custom_object.side_effect = [vm, dv, dv]
        if replacement:
            with pytest.raises(RuntimeError, match="media_import_changed"):
                drv.get_vmedia_state("vm-uuid-1")
        else:
            assert drv.get_vmedia_state("vm-uuid-1")["inserted"] is True

    @pytest.mark.parametrize("change", ["owner", "url", "request"])
    def test_recovery_does_not_serve_media_for_changed_import(self, monkeypatch, change):
        drv, _, dv = self.recovery_driver(monkeypatch)
        if change == "owner":
            dv["metadata"]["ownerReferences"][0]["uid"] = "replacement"
        elif change == "url":
            dv["spec"]["source"]["http"]["url"] = "http://unrelated"
        else:
            dv["metadata"]["annotations"]["troshka.redhat.com/bmc-media-command"] = '{}'
        with pytest.raises(RuntimeError, match="media_import_changed"):
            drv.get_vmedia_state("a" * 32)

    def test_missing_media_key_prevents_submission(self):
        drv, api = self.driver()
        drv.commands.media_arguments.side_effect = RuntimeError("bmc_media_key_invalid")
        with pytest.raises(RuntimeError, match="key_invalid"):
            drv.insert_image("vm-uuid-1", "https://images.example/boot.iso", "unused")
        drv.commands.submit.assert_not_called()
        api.create_namespaced_custom_object.assert_not_called()

    @pytest.mark.parametrize("method,args,action", [
        ("set_power_state", ("On",), "power"),
        ("set_boot_device", ("Cd",), "boot"),
        ("eject_image", (), "eject"),
    ])
    def test_mutations_use_command_submission_only(self, method, args, action):
        drv, api = self.driver()
        getattr(drv, method)("vm-uuid-1", *args)
        assert drv.commands.submit.call_args.args[2] == action
        assert not api.create_namespaced_custom_object.called
        assert not api.patch_namespaced_custom_object.called
        assert not api.delete_namespaced_custom_object.called

    def test_each_insert_has_an_immutable_proxy_token(self):
        drv, api = self.driver()
        drv.insert_image("vm-uuid-1", "https://images.example/first.iso", "http://unused")
        first = drv.commands.submit.call_args.args[3]["mediaToken"]
        assert drv.commands.media_arguments.call_args.args[3] == "https://images.example/first.iso"
        # Keep the earlier source on an unknown second outcome; no fallback writes.
        drv.commands.submit.side_effect = RuntimeError("unknown")
        with pytest.raises(RuntimeError):
            drv.insert_image("vm-uuid-1", "https://images.example/second.iso", "http://unused")
        second = drv.commands.submit.call_args.args[3]["mediaToken"]
        assert first != second
        assert drv.commands.media_arguments.call_args.args[3] == "https://images.example/second.iso"
        assert not api.create_namespaced_custom_object.called
        assert not api.patch_namespaced_custom_object.called

    def test_failed_command_does_not_fall_back_to_direct_mutations(self):
        drv, api = self.driver()
        drv.commands.submit.side_effect = RuntimeError("unknown")
        with pytest.raises(RuntimeError):
            drv.set_power_state("vm-uuid-1", "ForceRestart")
        assert not api.patch_namespaced_custom_object.called
        assert not api.delete_namespaced_custom_object.called

def _load_driver_module():
    """Import kubevirt_driver from images/bmc/ without it being on sys.path."""
    import importlib.util

    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "images",
        "bmc",
        "kubevirt_driver.py",
    )
    spec = importlib.util.spec_from_file_location("kubevirt_driver", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@patch("kubernetes.config.load_incluster_config")
@patch("kubernetes.client.CustomObjectsApi")
def _make_driver(mock_api_cls, mock_config):
    mod = _load_driver_module()
    mock_api = MagicMock()
    mock_api_cls.return_value = mock_api
    os.environ["SUSHY_NAMESPACE"] = "test-ns"
    os.environ["SUSHY_VM_MAP"] = json.dumps({"vm-uuid-1": "kv-vm-1"})
    drv = mod.KubeVirtDriver()
    return drv, mock_api, mod


class TestKvName:
    def test_maps_known_identity(self):
        drv, _, _ = _make_driver()
        assert drv._kv_name("vm-uuid-1") == "kv-vm-1"

    def test_strips_slashes(self):
        drv, _, _ = _make_driver()
        assert drv._kv_name("/vm-uuid-1/") == "kv-vm-1"

    def test_unmapped_identity_passthrough(self):
        drv, _, _ = _make_driver()
        assert drv._kv_name("unknown-vm") == "unknown-vm"


class TestGetSystemsForIp:
    @staticmethod
    @patch("kubernetes.config.load_incluster_config")
    @patch("kubernetes.client.CustomObjectsApi")
    def _driver_with_ips(mock_api_cls, mock_config):
        mod = _load_driver_module()
        mock_api_cls.return_value = MagicMock()
        os.environ["SUSHY_NAMESPACE"] = "test-ns"
        os.environ["SUSHY_VM_MAP"] = json.dumps(
            {"u1": "kv-1", "u2": "kv-2", "u3": "kv-3"}
        )
        os.environ["SUSHY_SYSTEM_IPS"] = json.dumps(
            {"u1": "192.168.100.10", "u2": "192.168.100.11", "u3": "192.168.100.12"}
        )
        drv = mod.KubeVirtDriver()
        os.environ.pop("SUSHY_SYSTEM_IPS", None)
        return drv

    def test_returns_only_the_system_bound_to_the_ip(self):
        drv = self._driver_with_ips()
        assert drv.get_systems_for_ip("192.168.100.11") == ["u2"]

    def test_falls_back_to_all_systems_when_no_ip_map(self):
        drv, _, _ = _make_driver()  # no SUSHY_SYSTEM_IPS configured
        assert drv.get_systems_for_ip("192.168.100.11") == ["vm-uuid-1"]


class TestGetPowerState:
    def test_on_when_running(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "status": {"phase": "Running"}
        }
        assert drv.get_power_state("vm-uuid-1") == "On"

    def test_off_when_no_vmi(self):
        drv, mock_api, mod = _make_driver()
        from kubernetes import client

        mock_api.get_namespaced_custom_object.side_effect = client.ApiException(
            status=404
        )
        assert drv.get_power_state("vm-uuid-1") == "Off"

    def test_off_when_not_running(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "status": {"phase": "Scheduling"}
        }
        assert drv.get_power_state("vm-uuid-1") == "Off"


class TestSetPowerState:
    def test_on(self):
        drv, mock_api, _ = _make_driver()
        # Legacy VM (uses spec.running, no runStrategy)
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"running": False}
        }
        drv.set_power_state("vm-uuid-1", "On")
        mock_api.patch_namespaced_custom_object.assert_called_once()
        body = mock_api.patch_namespaced_custom_object.call_args[1]["body"]
        assert body["spec"]["running"] is True

    def test_force_off_deletes_vmi(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {"spec": {"running": True}}
        drv.set_power_state("vm-uuid-1", "ForceOff")
        assert mock_api.patch_namespaced_custom_object.call_count == 1
        assert mock_api.delete_namespaced_custom_object.call_count == 1

    def test_force_restart(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"running": False}
        }
        drv.set_power_state("vm-uuid-1", "ForceRestart")
        assert mock_api.delete_namespaced_custom_object.call_count == 1
        assert mock_api.patch_namespaced_custom_object.call_count == 1
        body = mock_api.patch_namespaced_custom_object.call_args[1]["body"]
        assert body["spec"]["running"] is True

    def test_graceful_shutdown(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {"spec": {"running": True}}
        drv.set_power_state("vm-uuid-1", "GracefulShutdown")
        assert mock_api.delete_namespaced_custom_object.call_count == 1
        body = mock_api.patch_namespaced_custom_object.call_args[1]["body"]
        assert body["spec"]["running"] is False


class TestSetPowerStateRunStrategy:
    """Modern VMs use spec.runStrategy; patching spec.running would 422
    ('Running and RunStrategy are mutually exclusive')."""

    def test_on_uses_runstrategy_always(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"runStrategy": "Always"}
        }
        drv.set_power_state("vm-uuid-1", "On")
        body = mock_api.patch_namespaced_custom_object.call_args[1]["body"]
        assert body["spec"]["runStrategy"] == "Always"
        assert "running" not in body["spec"]

    def test_off_uses_runstrategy_halted(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"runStrategy": "Halted"}
        }
        drv.set_power_state("vm-uuid-1", "ForceOff")
        body = mock_api.patch_namespaced_custom_object.call_args[1]["body"]
        assert body["spec"]["runStrategy"] == "Halted"
        assert "running" not in body["spec"]

    def test_force_restart_deletes_vmi_and_sets_always(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"runStrategy": "Always"}
        }
        drv.set_power_state("vm-uuid-1", "ForceRestart")
        assert mock_api.delete_namespaced_custom_object.call_count == 1
        body = mock_api.patch_namespaced_custom_object.call_args[1]["body"]
        assert body["spec"]["runStrategy"] == "Always"
        assert "running" not in body["spec"]


class TestDeleteVmi:
    def test_ignores_api_exception(self):
        drv, mock_api, _ = _make_driver()
        from kubernetes import client

        mock_api.delete_namespaced_custom_object.side_effect = client.ApiException(
            status=404
        )
        drv._delete_vmi("vm-uuid-1")


class TestGetBootDevice:
    def test_hdd_from_disk(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "devices": {
                                "disks": [{"name": "root", "disk": {}, "bootOrder": 1}],
                                "interfaces": [],
                            }
                        }
                    }
                }
            }
        }
        assert drv.get_boot_device("vm-uuid-1") == "Hdd"

    def test_pxe_from_interface(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "devices": {
                                "disks": [],
                                "interfaces": [{"name": "nic0", "bootOrder": 1}],
                            }
                        }
                    }
                }
            }
        }
        assert drv.get_boot_device("vm-uuid-1") == "Pxe"

    def test_default_hdd_no_boot_orders(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {"domain": {"devices": {"disks": [], "interfaces": []}}}
                }
            }
        }
        assert drv.get_boot_device("vm-uuid-1") == "Hdd"


class TestStripBootOrders:
    def test_removes_boot_order(self):
        _, _, mod = _make_driver()
        disks = [{"name": "root", "disk": {}, "bootOrder": 1}]
        ifaces = [{"name": "nic0", "bootOrder": 2}]
        clean_d, clean_i = mod.KubeVirtDriver._strip_boot_orders(disks, ifaces)
        assert "bootOrder" not in clean_d[0]
        assert "bootOrder" not in clean_i[0]
        assert disks[0]["bootOrder"] == 1


class TestAssignBootOrders:
    def test_pxe_sets_interface_first(self):
        _, _, mod = _make_driver()
        disks = [{"name": "root", "disk": {}}]
        ifaces = [{"name": "nic0"}]
        mod.KubeVirtDriver._assign_boot_orders(disks, ifaces, "interface")
        assert ifaces[0]["bootOrder"] == 1
        assert disks[0]["bootOrder"] == 2

    def test_cdrom_sets_disk_first(self):
        _, _, mod = _make_driver()
        disks = [{"name": "root", "disk": {}}, {"name": "iso", "cdrom": {}}]
        ifaces = []
        mod.KubeVirtDriver._assign_boot_orders(disks, ifaces, "cdrom")
        assert disks[0]["bootOrder"] == 1
        assert disks[1]["bootOrder"] == 2

    def test_disk_default(self):
        _, _, mod = _make_driver()
        disks = [{"name": "root", "disk": {}}]
        ifaces = []
        mod.KubeVirtDriver._assign_boot_orders(disks, ifaces, "disk")
        assert disks[0]["bootOrder"] == 1


class TestSetBootDevice:
    def _vm_spec(self, disks=None, interfaces=None):
        return {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "devices": {
                                "disks": disks or [],
                                "interfaces": interfaces or [],
                            }
                        }
                    }
                }
            }
        }

    def _running_vmi(self):
        return {"status": {"phase": "Running"}}

    def test_boot_once_stores_override(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.side_effect = [
            self._vm_spec(
                disks=[{"name": "root", "disk": {}, "bootOrder": 1}],
                interfaces=[{"name": "nic0", "bootOrder": 2}],
            ),
            self._running_vmi(),
        ]
        drv.set_boot_device("vm-uuid-1", "Pxe", boot_enabled="Once")
        assert "kv-vm-1" in drv._boot_once_overrides
        drv._boot_once_overrides.clear()

    def test_continuous_clears_override(self):
        drv, mock_api, _ = _make_driver()
        drv._boot_once_overrides["kv-vm-1"] = {"disks": [], "interfaces": []}
        mock_api.get_namespaced_custom_object.side_effect = [
            self._vm_spec(),
            self._running_vmi(),
        ]
        drv.set_boot_device("vm-uuid-1", "Hdd", boot_enabled="Continuous")
        assert "kv-vm-1" not in drv._boot_once_overrides

    def test_deletes_vmi_when_running(self):
        """set_boot_device restarts the VMI so boot order takes effect."""
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.side_effect = [
            self._vm_spec(disks=[{"name": "root", "disk": {}, "bootOrder": 1}]),
            self._running_vmi(),
        ]
        drv.set_boot_device("vm-uuid-1", "Hdd")
        vmi_deleted = any(
            call[1].get("plural") == "virtualmachineinstances"
            for call in mock_api.delete_namespaced_custom_object.call_args_list
        )
        assert vmi_deleted

    def test_skips_vmi_delete_when_not_running(self):
        """set_boot_device does NOT restart if no VMI exists."""
        drv, mock_api, mod = _make_driver()
        from kubernetes import client

        mock_api.get_namespaced_custom_object.side_effect = [
            self._vm_spec(disks=[{"name": "root", "disk": {}}]),
            client.ApiException(status=404),
        ]
        drv.set_boot_device("vm-uuid-1", "Hdd")
        mock_api.delete_namespaced_custom_object.assert_not_called()


class TestGetBootOverrideEnabled:
    def test_once_when_in_overrides(self):
        drv, _, _ = _make_driver()
        drv._boot_once_overrides["kv-vm-1"] = {}
        assert drv.get_boot_override_enabled("vm-uuid-1") == "Once"
        drv._boot_once_overrides.clear()

    def test_continuous_when_not_in_overrides(self):
        drv, _, _ = _make_driver()
        assert drv.get_boot_override_enabled("vm-uuid-1") == "Continuous"


class TestRevertBootOnce:
    def test_restores_saved_boot_orders(self):
        drv, mock_api, _ = _make_driver()
        drv._boot_once_overrides["kv-vm-1"] = {
            "disks": [{"root": 1}],
            "interfaces": [{"nic0": 2}],
        }
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "devices": {
                                "disks": [{"name": "root", "disk": {}, "bootOrder": 5}],
                                "interfaces": [{"name": "nic0", "bootOrder": 5}],
                            }
                        }
                    }
                }
            }
        }
        drv.revert_boot_once("vm-uuid-1")
        assert "kv-vm-1" not in drv._boot_once_overrides
        mock_api.patch_namespaced_custom_object.assert_called_once()

    def test_noop_when_no_saved(self):
        drv, mock_api, _ = _make_driver()
        drv.revert_boot_once("vm-uuid-1")
        mock_api.patch_namespaced_custom_object.assert_not_called()


class TestGetBootMode:
    def test_uefi(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "firmware": {"bootloader": {"efi": {"secureBoot": False}}}
                        }
                    }
                }
            }
        }
        assert drv.get_boot_mode("vm-uuid-1") == "UEFI"

    def test_legacy(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"template": {"spec": {"domain": {"firmware": {}}}}}
        }
        assert drv.get_boot_mode("vm-uuid-1") == "Legacy"


class TestGetTotalMemory:
    def test_mi(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {"resources": {"requests": {"memory": "8192Mi"}}}
                    }
                }
            }
        }
        assert drv.get_total_memory("vm-uuid-1") == 8192

    def test_gi(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {"domain": {"resources": {"requests": {"memory": "16Gi"}}}}
                }
            }
        }
        assert drv.get_total_memory("vm-uuid-1") == 16384


class TestGetTotalCpus:
    def test_returns_cores(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {"template": {"spec": {"domain": {"cpu": {"cores": 4}}}}}
        }
        assert drv.get_total_cpus("vm-uuid-1") == 4


class TestGetNics:
    def test_returns_interfaces(self):
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = {
            "spec": {
                "template": {
                    "spec": {
                        "domain": {
                            "devices": {
                                "interfaces": [
                                    {"name": "nic0", "macAddress": "aa:bb:cc:dd:ee:ff"}
                                ]
                            }
                        }
                    }
                }
            }
        }
        nics = drv.get_nics("vm-uuid-1")
        assert nics == [{"id": "nic0", "mac": "aa:bb:cc:dd:ee:ff"}]


class TestGetSystems:
    def test_returns_vm_map_keys_when_mapped(self):
        drv, mock_api, _ = _make_driver()
        assert drv.get_systems() == ["vm-uuid-1"]


class TestGetBiosVersion:
    def test_static(self):
        drv, _, _ = _make_driver()
        assert drv.get_bios_version("vm-uuid-1") == "KubeVirt BIOS"


class TestSetBootMode:
    def test_noop(self):
        drv, mock_api, _ = _make_driver()
        drv.set_boot_mode("vm-uuid-1", "UEFI")
        mock_api.patch_namespaced_custom_object.assert_not_called()


class TestEjectImage:
    """eject_image checks VM spec directly — works even after pod restart."""

    def _vm_with_vmedia(self):
        return {
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [
                            {
                                "name": "disk-root",
                                "persistentVolumeClaim": {"claimName": "root"},
                            },
                            {
                                "name": "vmedia-cd",
                                "dataVolume": {"name": "kv-vm-1-vmedia-cd"},
                            },
                        ],
                        "domain": {
                            "devices": {
                                "disks": [
                                    {"name": "disk-root", "disk": {"bus": "virtio"}},
                                    {"name": "vmedia-cd", "cdrom": {"bus": "sata"}},
                                ],
                            }
                        },
                    }
                }
            }
        }

    def _vm_without_vmedia(self):
        return {
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [
                            {
                                "name": "disk-root",
                                "persistentVolumeClaim": {"claimName": "root"},
                            },
                        ],
                        "domain": {
                            "devices": {
                                "disks": [
                                    {"name": "disk-root", "disk": {"bus": "virtio"}},
                                ],
                            }
                        },
                    }
                }
            }
        }

    def test_eject_without_inmemory_state(self):
        """Eject works even when _vmedia_state is empty (pod restarted)."""
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = self._vm_with_vmedia()
        drv.eject_image("vm-uuid-1")
        patch_call = mock_api.patch_namespaced_custom_object.call_args[1]
        volumes = patch_call["body"]["spec"]["template"]["spec"]["volumes"]
        disks = patch_call["body"]["spec"]["template"]["spec"]["domain"]["devices"][
            "disks"
        ]
        assert all(v["name"] != "vmedia-cd" for v in volumes)
        assert all(d["name"] != "vmedia-cd" for d in disks)
        assert mock_api.delete_namespaced_custom_object.call_count >= 1

    def test_eject_deletes_vmi_when_cdrom_removed(self):
        """After removing CDROM from template, VMI is deleted to force restart."""
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = self._vm_with_vmedia()
        drv.eject_image("vm-uuid-1")
        delete_calls = mock_api.delete_namespaced_custom_object.call_args_list
        vmi_deleted = any(
            call[1].get("plural") == "virtualmachineinstances" for call in delete_calls
        )
        assert vmi_deleted

    def test_eject_noop_when_no_cdrom(self):
        """No patch or VMI delete when VM has no virtual media attached."""
        drv, mock_api, _ = _make_driver()
        mock_api.get_namespaced_custom_object.return_value = self._vm_without_vmedia()
        drv.eject_image("vm-uuid-1")
        patch_calls = [
            c for c in mock_api.patch_namespaced_custom_object.call_args_list
        ]
        assert len(patch_calls) == 0
