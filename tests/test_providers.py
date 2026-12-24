"""Unit tests for Milestone 1 providers, conflict detection, and safety invariants (mocked D-Bus/sysfs)."""

import sys
import tempfile
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vatio import audit, config, core, tweaks  # noqa: E402
from vatio.providers import (  # noqa: E402
    ChargeLimitProvider, ConflictDetector, ContainerProvider, DisplayProvider,
    PowerProfilesProvider, RadiosProvider, SystemdAppProvider,
)
from vatio.providers.systemd_apps import UINT64_MAX, cpu_mask_bytes, parse_cpu_list  # noqa: E402


class TestPowerProfilesProvider(TestCase):
    def test_upower_and_ppd_030_fields(self):
        props = {
            "ActiveProfile": "balanced",
            "Profiles": [{"Profile": "power-saver"}, {"Profile": "balanced"}, {"Profile": "performance"}],
            "Actions": ["trickle_charge", "amdgpu_panel_power"],
            "Version": "0.30",
            "BatteryAware": True,
            "ActiveProfileHolds": [],
            "PerformanceDegraded": "",
        }
        p = PowerProfilesProvider()
        with mock.patch("vatio.providers.power_profiles.dbus_name_owner", side_effect=lambda n, **kw: ":1.5" if "UPower" in n else None), \
             mock.patch("vatio.providers.power_profiles.dbus_get_all", return_value=props), \
             mock.patch("vatio.providers.power_profiles.systemd_unit_active", side_effect=lambda u, **kw: u == "power-profiles-daemon.service"):
            det = p.details()
            st = p.probe()
        self.assertTrue(det["available"])
        self.assertEqual(det["owner"], "power-profiles-daemon")
        self.assertTrue(det["battery_aware"])
        self.assertIn("amdgpu_panel_power", det["actions"])
        self.assertEqual(st.version, "0.30")

    def test_legacy_hadess_fallback_and_set(self):
        props = {"ActiveProfile": "balanced", "Profiles": [{"Profile": "power-saver"}, {"Profile": "balanced"}]}
        p = PowerProfilesProvider()
        with mock.patch("vatio.providers.power_profiles.dbus_name_owner", side_effect=lambda n, **kw: ":1.9" if "hadess" in n else None), \
             mock.patch("vatio.providers.power_profiles.dbus_get_all", return_value=props), \
             mock.patch("vatio.providers.power_profiles.dbus_set_prop", return_value=None) as setter:
            self.assertEqual(p.get(), "balanced")
            self.assertIsNone(p.set("power-saver"))
            self.assertIn("not supported", p.set("turbo"))
            setter.assert_called_once()


class TestChargeLimitProvider(TestCase):
    def test_upower_threshold_and_top_up(self):
        up_props = {
            "Type": 2,
            "ChargeThresholdSupported": True,
            "ChargeThresholdEnabled": True,
            "ChargeStartThreshold": 75,
            "ChargeEndThreshold": 80,
        }
        c = ChargeLimitProvider()
        def fake_dbus(_d, _p, _i, m, *args, **kw):
            if m == "EnumerateDevices":
                return (["/org/freedesktop/UPower/devices/battery_BAT0"],)
            return None

        with mock.patch("vatio.providers.charge_limit.dbus_call", side_effect=fake_dbus) as dc, \
             mock.patch("vatio.providers.charge_limit.dbus_get_all", return_value=up_props):
            self.assertEqual(c.detect_backend()[:2], ("upower", "UPower (GNOME)"))
            self.assertEqual(c.get(), 80)
            self.assertIsNone(c.set_top_up(True, 80))
            self.assertEqual(dc.call_args[0][3], "EnableChargeThreshold")
            self.assertFalse(dc.call_args[0][4].unpack()[0])

    def test_asusd_6x_and_legacy(self):
        c = ChargeLimitProvider()
        with mock.patch.object(c, "_upower_battery", return_value=(None, None)), \
             mock.patch("vatio.providers.charge_limit.dbus_name_owner", side_effect=lambda n, **kw: n == "xyz.ljones.Asusd"), \
             mock.patch("vatio.providers.charge_limit.dbus_get_all", return_value={"ChargeControlEndThreshold": 80}), \
             mock.patch("vatio.providers.charge_limit.dbus_set_prop", return_value=None) as sp:
            self.assertEqual(c.detect_backend()[:2], ("asusd", "asusd"))
            self.assertEqual(c.get(), 80)
            self.assertIsNone(c.set(80))
            sp.assert_called_once()

        def fake_asus_legacy(_d, _p, _i, m, *args, **kw):
            if m == "Limit":
                return (80,)
            return None

        with mock.patch.object(c, "_upower_battery", return_value=(None, None)), \
             mock.patch("vatio.providers.charge_limit.dbus_name_owner", side_effect=lambda n, **kw: n == "org.asuslinux.Daemon"), \
             mock.patch("vatio.providers.charge_limit.dbus_call", side_effect=fake_asus_legacy) as dc:
            self.assertEqual(c.get(), 80)
            self.assertIsNone(c.set(90))
            self.assertEqual(dc.call_args[0][3], "SetLimit")

    def test_helper_fallback(self):
        c = ChargeLimitProvider()
        with mock.patch.object(c, "_upower_battery", return_value=(None, None)), \
             mock.patch.object(c, "_asusd_backend", return_value=(None, None)), \
             mock.patch("vatio.providers.charge_limit.sysfs_charge_limit_paths", return_value=["/sys/bat/end"]), \
             mock.patch("vatio.providers.charge_limit.read_sysfs_int", return_value=80):
            self.assertEqual(c.detect_backend()[:2], ("helper", "vatio-helper (sysfs)"))
            helper = mock.MagicMock(return_value={"charge_limit": None})
            self.assertIsNone(c.set(80, helper_fn=helper))
            helper.assert_called_once_with({"charge_limit": "80"})


class TestSystemdAppProvider(TestCase):
    def test_freeze_thaw_and_freezer_state(self):
        s = SystemdAppProvider()
        with mock.patch("vatio.providers.systemd_apps.dbus_call", side_effect=[None, None, ("/unit/x",)]) as dc, \
             mock.patch("vatio.providers.systemd_apps.dbus_get_prop", return_value="frozen"):
            self.assertIsNone(s.freeze("app-obs.scope"))
            self.assertIsNone(s.thaw("app-obs.scope"))
            self.assertEqual(s.freezer_state("app-obs.scope"), (True, "frozen"))
            self.assertEqual(dc.call_args_list[0][0][3], "FreezeUnit")
            self.assertEqual(dc.call_args_list[1][0][3], "ThawUnit")

    def test_efficiency_and_ecore_bitmask(self):
        self.assertEqual(parse_cpu_list("8-15,18"), [8, 9, 10, 11, 12, 13, 14, 15, 18])
        mask = cpu_mask_bytes([8, 9, 18])
        self.assertEqual(mask[1], 0b00000011)
        self.assertEqual(mask[2], 0b00000100)

        s = SystemdAppProvider()
        with mock.patch("vatio.providers.systemd_apps.dbus_call", return_value=None) as dc, \
             mock.patch("vatio.providers.systemd_apps.ecores_cpus", return_value=[8, 9]):
            self.assertIsNone(s.set_efficiency("app-code.scope", True, pin_ecores=True))
            variant_arg = dc.call_args[0][4].unpack()
            self.assertEqual(variant_arg[0], "app-code.scope")
            props = dict(variant_arg[2])
            self.assertEqual(props["CPUWeight"], 0)
            self.assertIn("AllowedCPUs", props)

            self.assertIsNone(s.set_efficiency("app-code.scope", False, pin_ecores=False))
            props_off = dict(dc.call_args[0][4].unpack()[2])
            self.assertEqual(props_off["CPUWeight"], UINT64_MAX)


class TestConflictsAndSafetyInvariants(TestCase):
    def test_conflicts_own_cpu_and_tlp_knobs(self):
        cd = ConflictDetector()
        with mock.patch("vatio.providers.conflicts.systemd_unit_active", side_effect=lambda u, **kw: u in ("power-profiles-daemon.service", "tlp.service")), \
             mock.patch("vatio.providers.conflicts.dbus_name_owner", return_value=None):
            tools = {t["id"] for t in cd.detect_tools()}
            self.assertIn("power-profiles-daemon", tools)
            self.assertIn("tlp", tools)
            self.assertEqual(cd.owner_of("epp"), "power-profiles-daemon")
            self.assertEqual(cd.owner_of("pcie_aspm"), "TLP")
            self.assertEqual(cd.owner_of("charge_limit"), "TLP")

    def test_levels_never_touch_helper_when_ppd_active(self):
        with mock.patch.object(tweaks, "managed_by", side_effect=lambda k: "power-profiles-daemon" if k in ("epp", "boost") else None), \
             mock.patch.object(tweaks, "hardware_available", return_value=True), \
             mock.patch.object(tweaks, "_set_user", return_value=None), \
             mock.patch.object(tweaks, "helper_set", return_value={}) as hs, \
             mock.patch.object(tweaks, "load_config", return_value={"advanced_kernel_tweaks": False}):
            for lvl in ("light", "balanced", "max"):
                tw = core.profile_tweaks({"level": lvl})
                self.assertNotIn("epp", tw)
                self.assertNotIn("boost", tw)
                self.assertNotIn("pcie_aspm", tw)
                self.assertNotIn("pci_runtime_pm", tw)
                self.assertNotIn("usb_autosuspend", tw)
                tweaks.set_many(tw)
            hs.assert_not_called()

    def test_aspm_powersupersave_never_offered_or_applied_by_default(self):
        choices = [v for v, _ in tweaks.TWEAKS["pcie_aspm"]["choices"]]
        self.assertNotIn("powersupersave", choices)
        with mock.patch.object(tweaks, "managed_by", return_value=None), \
             mock.patch.object(tweaks, "hardware_available", return_value=True), \
             mock.patch.object(tweaks, "helper_set", return_value={}) as hs, \
             mock.patch.object(tweaks, "load_config", return_value={"advanced_kernel_tweaks": True}):
            tweaks.set_many({"pcie_aspm": "powersupersave"})
            hs.assert_not_called()

    def test_fresh_install_skips_kernel_audit_tweaks(self):
        with mock.patch.object(tweaks, "managed_by", return_value=None), \
             mock.patch.object(tweaks, "hardware_available", return_value=True), \
             mock.patch.object(tweaks, "helper_set", return_value={}) as hs, \
             mock.patch.object(tweaks, "load_config", return_value={"advanced_kernel_tweaks": False}):
            tweaks.set_many({"pcie_aspm": "powersave", "pci_runtime_pm": True, "usb_autosuspend": True})
            hs.assert_not_called()


class TestDisplayRadiosContainers(TestCase):
    def test_display_refresh_and_oled_detection(self):
        state = (
            7,
            [(("eDP-1", "SDC", "0x4161", "0"), [
                ("1920x1080@120", 1920, 1080, 120.0, 1.0, [1.0], {"is-current": True}),
                ("1920x1080@60", 1920, 1080, 60.0, 1.0, [1.0], {}),
            ], {"is-builtin": True})],
            [(0, 0, 1.0, 0, True, [("eDP-1", "SDC", "0x4161", "0")], {})],
            {},
        )
        d = DisplayProvider()
        def fake_disp(_d, _p, _i, m, *args, **kw):
            if m == "GetCurrentState":
                return state
            return None

        with mock.patch("vatio.providers.display.dbus_call", side_effect=fake_disp) as dc:
            self.assertEqual(d.builtin_refresh_rates(), [60.0, 120.0])
            self.assertTrue(d.refresh_rate_supported())
            self.assertIsNone(d.set_refresh_rate("lowest"))
            self.assertEqual(dc.call_args[0][3], "ApplyMonitorsConfig")
            args = dc.call_args[0][4].unpack()
            self.assertEqual(args[1], 1)  # temporary config (method=1)
            self.assertEqual(args[2][0][5][0][1], "1920x1080@60")

        self.assertEqual(d.detect_oled(quirk={"oled": True}, cfg={"oled_display": None}), (True, "hardware quirk"))
        self.assertEqual(d.detect_oled(quirk={"oled": True}, cfg={"oled_display": False}), (False, "user setting"))
        with tempfile.TemporaryDirectory() as td:
            edid_file = Path(td) / "edid"
            edid_file.write_bytes(b"\x00" * 108 + b"\x00\x00\x00\xfe\x00ATNA56YX03-0\n")
            with mock.patch("vatio.providers.display.glob.glob", return_value=[str(edid_file)]):
                self.assertEqual(d.detect_oled(quirk=None, cfg={"oled_display": None}), (True, "EDID"))

    def test_bluez_connected_and_containers(self):
        objs = {"/org/bluez/hci0/dev_1": {"org.bluez.Device1": {"Connected": True, "Alias": "Logi M650"}}}
        with mock.patch("vatio.providers.radios.dbus_call", return_value=(objs,)):
            from vatio.providers.radios import bluetooth_connected_devices
            self.assertEqual(bluetooth_connected_devices(), ["Logi M650"])

        cp = ContainerProvider()
        with mock.patch.object(ContainerProvider, "runtimes", return_value=["podman"]), \
             mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=0, stdout="abc\tweb-1\trunning\n")):
            ctrs = cp.list_containers()
            self.assertEqual(len(ctrs), 1)
            self.assertEqual(ctrs[0]["runtime"], "podman")

    def test_dgpu_users_orders_apps_before_xorg(self):
        from vatio.providers import dgpu
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "0000:01:00.0"
            (p / "drm" / "card1").mkdir(parents=True)
            (p / "vendor").write_text("0x10de")
            def fake_listdir(path):
                s = str(path)
                if s.endswith("/drm"):
                    return ["card1"]
                if s == "/proc":
                    return ["10", "20"]
                return ["0"]

            def fake_readlink(path):
                return "/dev/dri/card1" if "/10/" in path else "/dev/nvidia0"

            with mock.patch("vatio.providers.dgpu.os.listdir", side_effect=fake_listdir), \
                 mock.patch("vatio.providers.dgpu.os.readlink", side_effect=fake_readlink), \
                 mock.patch("vatio.providers.dgpu._exe_of", side_effect=lambda pid: "Xorg" if pid == 10 else "obsidian"):
                users = dgpu.dgpu_users([p])
        self.assertEqual(users, ["obsidian", "Xorg"])
