"""Unit tests without modifying system state: profiles, tweaks, helper, AI launcher, and CLI."""

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vatio import actions, ai, config, core, tweaks  # noqa: E402
from vatio.cli import _value  # noqa: E402
from vatio.monitor import crash_exe  # noqa: E402


def unit(key, kind="app", shared=(), pids=()):
    return core.Unit(name=f"app-{key}.scope", path=f"/x/{key}", key=key, kind=kind,
                     pids=list(pids), shared=set(shared))


class Profiles(unittest.TestCase):
    cfg = {"protected_apps": ["keepassxc"]}

    def test_allowlist_apps(self):
        p = {"freeze_others": True, "keep_apps": ["codex"], "others_mode": "sleep"}
        sleep, throttle, shared = core._unit_targets(p, self.cfg, [unit("codex"), unit("chrome"), unit("keepassxc")])
        self.assertEqual([u.key for u in sleep], ["chrome"])
        self.assertEqual((throttle, shared), ([], []))

    def test_freeze_apps_ignored_in_allowlist_mode(self):
        p = {"freeze_others": True, "keep_apps": ["chrome"], "freeze_apps": ["chrome"], "others_mode": "sleep"}
        sleep, throttle, _ = core._unit_targets(p, self.cfg, [unit("chrome"), unit("obsidian")])
        self.assertEqual([u.key for u in sleep], ["obsidian"])
        self.assertEqual(throttle, [])

    def test_throttle_others(self):
        p = {"freeze_others": True, "keep_apps": [], "others_mode": "throttle"}
        sleep, throttle, _ = core._unit_targets(p, self.cfg, [unit("obsidian")])
        self.assertEqual(([u.key for u in throttle], sleep), (["obsidian"], []))

    def test_shared_cgroup_not_frozen(self):
        p = {"freeze_others": True, "keep_apps": ["chrome"]}
        sleep, _, shared = core._unit_targets(p, self.cfg, [unit("obsidian", shared={"chrome"})])
        self.assertEqual((sleep, [u.key for u in shared]), ([], ["obsidian"]))

    def test_level_and_overrides(self):
        with mock.patch.object(tweaks, "available", return_value=True):
            t = core.profile_tweaks({"level": "max", "tweaks": {"brightness": 40, "epp": None}})
            self.assertEqual(t["brightness"], 40)
            self.assertNotIn("epp", t)
            self.assertNotIn("max_freq_pct", core.profile_tweaks({"level": "max"}))
            # Legacy Spanish level alias still resolves cleanly
            self.assertEqual(core.profile_tweaks({"level": "equilibrado"}), core.profile_tweaks({"level": "balanced"}))

    def test_legacy_config_migration(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "config.json"
            cfg_file.write_text(json.dumps({
                "panel_scroll": "brightness",
                "profiles": [
                    {"id": "normal", "name": "Normal", "builtin": True},
                    {"id": "ahorro", "name": "Ahorro", "level": "equilibrado"},
                ],
                "ai": {"providers": {"custom": {"label": "Personalizado", "command": "echo hi"}}},
            }))
            with mock.patch.object(config, "CONFIG_FILE", cfg_file):
                loaded = config.load_config()
            self.assertEqual(loaded["panel_scroll"], "none")
            self.assertEqual(loaded["profiles"][1]["id"], "ahorro")
            self.assertEqual(loaded["profiles"][1]["level"], "balanced")
            self.assertEqual(loaded["ai"]["providers"]["custom"]["label"], "Custom")

    def test_unique_id(self):
        cfg = {"profiles": [{"id": "saver"}, {"id": "saver-2"}]}
        self.assertEqual(actions.unique_id(cfg, "Saver"), "saver-3")
        self.assertEqual(actions.unique_id(cfg, "Codex only (copy)"), "codex-only-copy")


class Tweaks(unittest.TestCase):
    def test_short(self):
        self.assertEqual(tweaks.short("boost", False), "CPU Turbo: off")
        self.assertEqual(tweaks.short("brightness", 25), "Brightness: 25%")

    def test_kbd_backlight_snaps_to_level(self):
        with mock.patch.object(tweaks, "_kbd_led", return_value="/led"), \
             mock.patch.object(tweaks, "_int", side_effect=lambda p: 2 if p.endswith("/brightness") else 3):
            self.assertEqual(tweaks.get_kbd(), 66)
        self.assertIn(66, [v for v, _ in tweaks.TWEAKS["kbd_backlight"]["choices"]])


class Helper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("vatio_helper", str(ROOT / "system" / "vatio-helper"))
        spec = importlib.util.spec_from_loader("vatio_helper", loader)
        cls.h = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.h)

    def test_disallowed_values(self):
        with mock.patch.object(self.h, "write") as w:
            self.assertEqual(self.h.set_one("boost", "2"), "value not allowed")
            self.assertEqual(self.h.set_one("charge_limit", "20"), "value not allowed")
            self.assertEqual(self.h.set_one("epp", "fast"), "value not allowed")
            self.assertEqual(self.h.set_one("rm", "-rf"), "key not allowed")
            w.assert_not_called()

    def test_boost_intel_polarity(self):
        writes = []
        with mock.patch.object(self.h.os.path, "exists", side_effect=lambda p: p.endswith("no_turbo")), \
             mock.patch.object(self.h, "write", side_effect=lambda p, v: writes.append((p, v))):
            self.assertIsNone(self.h.set_one("boost", "0"))
            self.assertIsNone(self.h.set_one("boost", "1"))
        self.assertEqual(writes, [
            ("/sys/devices/system/cpu/intel_pstate/no_turbo", "1"),
            ("/sys/devices/system/cpu/intel_pstate/no_turbo", "0"),
        ])

    def test_charge_limit_thinkpad_start_threshold(self):
        writes = []
        end_p = "/sys/class/power_supply/BAT0/charge_control_end_threshold"
        start_p = "/sys/class/power_supply/BAT0/charge_control_start_threshold"
        with mock.patch.object(self.h, "_charge_limit_paths", return_value=[end_p]), \
             mock.patch.object(self.h.os.path, "exists", side_effect=lambda p: p == start_p), \
             mock.patch.object(self.h, "read", return_value="85"), \
             mock.patch.object(self.h, "write", side_effect=lambda p, v: writes.append((p, v))):
            self.assertIsNone(self.h.set_one("charge_limit", "80"))
        self.assertEqual(writes, [(start_p, "75"), (end_p, "80")])

    def test_pci_excludes_sensitive_devices(self):
        cands = self.h.pci_candidates()
        for path in cands:
            d = os.path.dirname(os.path.dirname(path))
            cls = Path(d, "class").read_text().strip()
            self.assertFalse(cls.startswith(self.h.PCI_SKIP_CLASS), path)


class AssistantAndHardware(unittest.TestCase):
    def test_assistant_command_bypasses_byobu_and_empty_model(self):
        cfg = json.loads(json.dumps(config.DEFAULT_CONFIG))
        cfg["ai"]["terminal"] = ""
        with mock.patch.object(ai, "enriched_path", return_value="/usr/local/bin:/usr/bin"), \
             mock.patch.object(ai, "detect_terminal", return_value=["ptyxis", "--"]), \
             mock.patch.object(ai, "codex_no_mcp", return_value=["-c", "features.plugins=false"]):
            argv = ai.command(None, cfg)
        self.assertEqual(argv[:6], ["ptyxis", "--", "env", "BYOBU_DISABLE=1", "LC_BYOBU=0", "PATH=/usr/local/bin:/usr/bin"])
        self.assertEqual(argv[6], "/bin/sh")
        self.assertEqual(argv[7], "-c")
        self.assertNotIn("-lic", argv)
        # Default empty model omits "-m"
        self.assertNotIn(" -m ", argv[8])
        self.assertIn("codex", argv[8])

    def test_charge_uah_battery_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bat = td / "BAT1"
            ac = td / "ADP1"
            bat.mkdir()
            ac.mkdir()
            (bat / "type").write_text("Battery")
            (bat / "status").write_text("Discharging")
            (bat / "capacity").write_text("50")
            (bat / "charge_now").write_text("2000000")          # 2.0 Ah
            (bat / "charge_full").write_text("4000000")         # 4.0 Ah
            (bat / "charge_full_design").write_text("5000000")  # 5.0 Ah
            (bat / "voltage_min_design").write_text("15000000") # 15 V -> 30/60/75 Wh
            (bat / "current_now").write_text("1000000")         # 1 A
            (bat / "voltage_now").write_text("15000000")        # 15 V -> 15 W
            (ac / "type").write_text("Mains")
            (ac / "online").write_text("0")
            with mock.patch.object(core, "_power_supplies", return_value=([bat], [ac])):
                st = core.battery_status()
        self.assertTrue(st["present"])
        self.assertTrue(st["on_battery"])
        self.assertAlmostEqual(st["energy_wh"], 30.0)
        self.assertAlmostEqual(st["full_wh"], 60.0)
        self.assertAlmostEqual(st["design_wh"], 75.0)
        self.assertAlmostEqual(st["watts"], 15.0)
        self.assertAlmostEqual(st["hours_left"], 2.0)

    def test_flatpak_app_id(self):
        self.assertEqual(core._flatpak_app_id("app-flatpak-org.gnome.Boxes-12345.scope"), "org.gnome.boxes")
        self.assertIsNone(core._flatpak_app_id("app-gnome-firefox-123.scope"))


class Misc(unittest.TestCase):
    def test_cli_value(self):
        self.assertIs(_value("off"), False)
        self.assertEqual(_value("25"), 25)
        self.assertEqual(_value("power-saver"), "power-saver")

    def test_crash_exe(self):
        self.assertEqual(crash_exe("/var/crash/_usr_libexec_tracker-extract-3.1000.crash"), "tracker-extract-3")
        self.assertEqual(crash_exe("/var/crash/_usr_bin_foo_bar.1000.crash"), "foo_bar")
        self.assertEqual(crash_exe("/var/lib/systemd/coredump/core.obsidian.1000.b.1.2.zst"), "obsidian")

    def test_docker_groups(self):
        containers = [
            {"name": "cvat_server", "paused": False},
            {"name": "cvat_db", "paused": True},
            {"name": "rss-feed-db-1", "paused": False},
            {"name": "rss-feed-miniflux-1", "paused": False},
            {"name": "traefik", "paused": False},
            {"name": "jellyfin", "paused": True},
        ]
        dg = core.docker_groups(containers)
        self.assertEqual([g["name"] for g in dg["groups"]], ["cvat", "rss-feed"])
        self.assertEqual([c["name"] for c in dg["groups"][0]["containers"]], ["cvat_db", "cvat_server"])
        self.assertEqual([c["name"] for c in dg["singles"]], ["jellyfin", "traefik"])

    def test_dev_work_guard(self):
        u_term = unit("gnome-terminal-server", pids=[100, 101])
        u_obs = unit("obsidian", pids=[200])
        exes = {100: "gnome-terminal-server", 101: "ssh", 200: "obsidian"}
        with mock.patch.object(core, "_audio_pids", return_value=set()), \
             mock.patch.object(core, "_camera_pids", return_value=set()), \
             mock.patch.object(core, "_exe", side_effect=lambda p: exes[p]):
            reasons = core.busy_reasons([u_term, u_obs])
        self.assertEqual(reasons, {"gnome-terminal-server": "active task (ssh)"})

        u_code = unit("code", pids=[300, 301])
        with mock.patch.object(core, "_audio_pids", return_value=set()), \
             mock.patch.object(core, "_camera_pids", return_value=set()), \
             mock.patch.object(core, "_exe", side_effect=lambda p: {300: "code", 301: "cargo"}[p]):
            reasons = core.busy_reasons([u_code])
        self.assertEqual(reasons, {"code": "active task (cargo)"})

    def test_set_app_state_action(self):
        grp = {"obs": {"key": "obs", "frozen": False, "units": [unit("obs")]}}
        with mock.patch.object(core, "apps_grouped", return_value=grp), \
             mock.patch.object(actions, "read_state", return_value={"throttled": []}), \
             mock.patch.object(core, "set_app_throttled", return_value=None) as throt, \
             mock.patch.object(core, "set_app_frozen", return_value=None) as frz:
            self.assertIsNone(actions.execute({"type": "set_app_state", "app": "obs", "state": "throttle"}))
            throt.assert_called_once()
            self.assertIsNone(actions.execute({"type": "set_app_state", "app": "obs", "state": "sleep"}))
            frz.assert_called_once_with("obs", True)

    def test_save_current_and_charge_limit(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            cfg_file = td / "config.json"
            state_file = td / "state.json"
            lock_file = td / "lock"
            cfg_file.write_text(json.dumps({"profiles": [{"id": "normal", "name": "Normal", "builtin": True}]}))
            state_file.write_text(json.dumps({"boot_id": "b1", "active_profile": "normal",
                                              "modified": True, "snapshot": {}, "frozen": [],
                                              "paused": [], "thawed": [], "throttled": []}))
            with mock.patch.object(config, "CONFIG_DIR", td), \
                 mock.patch.object(config, "STATE_DIR", td), \
                 mock.patch.object(config, "CONFIG_FILE", cfg_file), \
                 mock.patch.object(config, "STATE_FILE", state_file), \
                 mock.patch.object(config, "LOCK_FILE", lock_file), \
                 mock.patch.object(core, "apps_grouped", return_value={}), \
                 mock.patch.object(core, "list_containers", return_value=[]):
                err = actions.execute({"type": "save_current", "name": "Travel"})
                self.assertIsNone(err)
                st = config.read_state()
                self.assertEqual(st["active_profile"], "travel")
                self.assertFalse(st["modified"])

                with mock.patch.object(tweaks, "set_many", return_value={}) as sm:
                    err2 = actions.execute({"type": "set_tweak", "key": "charge_limit", "value": 80})
                self.assertIsNone(err2)
                sm.assert_called_once_with({"charge_limit": 80})
                self.assertEqual(json.loads(cfg_file.read_text())["charge_limit"], 80)

    def test_ui_imports(self):
        import vatio.settings
        import vatio.ui.prefs
        import vatio.ui.widgets
        import vatio.ui.window
        self.assertTrue(callable(vatio.settings.main))
        self.assertTrue(callable(vatio.ui.prefs.show_preferences_dialog))
        self.assertTrue(callable(vatio.ui.widgets.draw_curve))
        self.assertTrue(hasattr(vatio.ui.window, "VatioWindow"))


if __name__ == "__main__":
    unittest.main()
