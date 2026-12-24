"""Unit tests for Phases 2–5 feature engines (advice, telemetry, experiments, suspend, goal, quirks, doctor, CLI)."""

import io
import json
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vatio import actions, advice, cli, config, core, daemon, doctor, quirks  # noqa: E402
from vatio.experiments import ExperimentRunner  # noqa: E402
from vatio.goal import GoalController, parse_target_time  # noqa: E402
from vatio.monitor import Monitor  # noqa: E402
from vatio.suspend import SuspendTracker  # noqa: E402
from vatio.telemetry import PowerEstimator  # noqa: E402


def unit(key, kind="app", shared=(), pids=(), efficient=False):
    return core.Unit(name=f"app-{key}.scope", path=f"/x/{key}", key=key, kind=kind,
                     pids=list(pids), shared=set(shared), efficient=efficient)


class TestAppStatesAndGuards(TestCase):
    def test_4_state_app_transitions(self):
        grp = {"obs": {"key": "obs", "frozen": False, "efficient": False, "units": [unit("obs")]}}
        with mock.patch.object(core, "apps_grouped", return_value=grp), \
             mock.patch.object(actions, "read_state", return_value={"throttled": [], "efficient": []}), \
             mock.patch.object(core, "set_app_efficient", return_value=None) as eff, \
             mock.patch.object(core, "set_app_throttled", return_value=None) as thr, \
             mock.patch.object(core, "set_app_frozen", return_value=None) as frz:
            self.assertIsNone(actions.execute({"type": "set_app_state", "app": "obs", "state": "efficiency"}))
            eff.assert_called_once_with("obs", True)
            self.assertIsNone(actions.execute({"type": "set_app_state", "app": "obs", "state": "throttle"}))
            thr.assert_called_once()
            self.assertIsNone(actions.execute({"type": "set_app_state", "app": "obs", "state": "sleep"}))
            frz.assert_called_once_with("obs", True)

    def test_cli_app_actions_mutually_exclusive(self):
        grp_eff = {"obs": {"key": "obs", "frozen": False, "efficient": True, "units": [unit("obs", efficient=True)]}}
        with mock.patch.object(core, "apps_grouped", return_value=grp_eff), \
             mock.patch.object(actions, "read_state", return_value={"throttled": [], "efficient": ["app-obs.scope"]}), \
             mock.patch.object(core, "set_app_efficient", return_value=None) as eff, \
             mock.patch.object(core, "set_app_throttled", return_value=None) as thr:
            self.assertIsNone(actions.execute({"type": "throttle", "app": "obs"}))
            eff.assert_called_once_with("obs", False)
            thr.assert_called_once()

        grp_thr = {"obs": {"key": "obs", "frozen": False, "efficient": False, "units": [unit("obs")]}}
        with mock.patch.object(core, "apps_grouped", return_value=grp_thr), \
             mock.patch.object(actions, "read_state", return_value={"throttled": ["app-obs.scope"], "efficient": []}), \
             mock.patch.object(core, "set_app_throttled", return_value=None) as thr, \
             mock.patch.object(core, "set_app_frozen", return_value=None) as frz:
            self.assertIsNone(actions.execute({"type": "freeze", "app": "obs"}))
            thr.assert_called_once_with("obs", False)
            frz.assert_called_once_with("obs", True)

    def test_efficiency_profile_target_and_preview(self):
        p = {"id": "read", "name": "Read", "level": "none", "freeze_others": True,
             "others_mode": "efficiency", "keep_apps": ["evince"]}
        sl, ef, th, _ = core.unit_targets(p, {"protected_apps": []}, [unit("evince"), unit("chrome")])
        self.assertEqual(([u.key for u in sl], [u.key for u in ef], th), ([], ["chrome"], []))
        pv = core.preview(p, {"protected_apps": []}, [unit("evince"), unit("chrome")], [])
        self.assertEqual(pv["efficiency"], ["chrome"])

    def test_busy_guards_call_download_print(self):
        u_zoom = unit("zoom", pids=[10])
        u_dl = unit("firefox", pids=[20])
        u_pdf = unit("evince", pids=[30])
        with mock.patch.object(core, "_audio_stream_pids", return_value=(set(), {10})), \
             mock.patch.object(core, "_pids_by_unit", side_effect=lambda p: {"app-zoom.scope"} if 10 in p else set()), \
             mock.patch.object(core, "_camera_pids", return_value=set()), \
             mock.patch.object(core, "_printing_active", return_value=True), \
             mock.patch.object(core, "_exe", return_value="app"):
            reasons = core.busy_reasons([u_zoom, u_dl, u_pdf], io_busy_keys={"firefox"})
        self.assertEqual(reasons["zoom"], "in a call / recording")
        self.assertEqual(reasons["firefox"], "active transfer")
        self.assertEqual(reasons["evince"], "printing")


class TestAdviceAndTelemetry(TestCase):
    def test_advice_vaapi_chrome_electron(self):
        mon = Monitor()
        mon.groups = {
            "vlc": {"key": "vlc", "kind": "app", "frozen": False, "efficient": False, "units": [unit("vlc")]},
            "chrome": {"key": "chrome", "kind": "app", "frozen": False, "efficient": False, "units": [unit("chrome")]},
            "zen": {"key": "zen", "kind": "app", "frozen": False, "efficient": False, "units": [unit("zen")]},
            "discord": {"key": "discord", "kind": "app", "frozen": False, "efficient": False, "units": [unit("discord")]},
        }
        mon.cpu_pct = {"vlc": 42.0, "chrome": 15.0, "zen": 2.0, "discord": 7.0}
        mon.wakeups_s = {"vlc": 15.0, "chrome": 95.0, "zen": 120.0, "discord": 60.0}
        mon.focus = {"discord": time.time() - 300}
        with mock.patch.object(advice, "_playing_mpris", return_value=[("org.mpris.MediaPlayer2.vlc", "VLC")]):
            tips = advice.analyze_apps(mon, on_battery=True)
        ids = [t["id"] for t in tips]
        self.assertIn("vaapi:vlc", ids)
        self.assertIn("browser-saver:chrome", ids)
        self.assertIn("browser-saver:zen", ids)
        self.assertIn("electron-idle:discord", ids)

    def test_power_estimator_and_savings(self):
        with tempfile.TemporaryDirectory() as td:
            est = PowerEstimator(Path(td) / "model.json")
            for _ in range(12):
                est.observe(11.0, {"chrome": 25.0, "code": 5.0}, {"chrome": 100.0, "code": 20.0}, dgpu_awake=False)
            groups = {
                "chrome": {"frozen": False},
                "code": {"frozen": False},
                "idle": {"frozen": True},
            }
            apps_w = est.estimate_apps(groups, {"chrome": 25.0, "code": 5.0}, {"chrome": 100.0, "code": 20.0}, [], total_w=11.0)
            self.assertGreater(apps_w["chrome"], apps_w["code"])
            self.assertEqual(apps_w["idle"], 0.0)
            # Low CPU apps must NOT absorb baseline display/SoC watts (regression check)
            low_w = est.estimate_apps(
                {"tmux": {"frozen": False}, "antigravity": {"frozen": False}},
                {"tmux": 5.0, "antigravity": 2.0}, {"tmux": 50.0, "antigravity": 30.0},
                [], total_w=17.0,
            )
            self.assertLess(low_w["tmux"], 1.5)
            self.assertLess(low_w["antigravity"], 1.0)
            sav = est.estimate_state_savings(apps_w["chrome"])
            self.assertGreater(sav["sleep"], sav["throttle"])
            self.assertGreater(sav["throttle"], sav["efficiency"])


class TestExperimentsSuspendGoal(TestCase):
    def test_experiment_reverts_on_success_and_error(self):
        with tempfile.TemporaryDirectory() as td:
            exp_file = Path(td) / "experiments.json"
            bat_vals = iter([
                {"on_battery": True, "watts": 10.0},
                {"on_battery": True, "watts": 10.2},
                {"on_battery": True, "watts": 8.0},
                {"on_battery": True, "watts": 8.2},
            ])
            calls = []
            with mock.patch("vatio.experiments.EXPERIMENTS_FILE", exp_file), \
                 mock.patch("vatio.experiments.tweaks.managed_by", return_value=None), \
                 mock.patch("vatio.experiments.tweaks.hardware_available", return_value=True), \
                 mock.patch("vatio.experiments.tweaks.get", return_value=False), \
                 mock.patch("vatio.experiments.tweaks.set_many", side_effect=lambda d, **kw: (calls.append(d), {})[1]):
                runner = ExperimentRunner(sample_fn=lambda: next(bat_vals), sleep_fn=lambda _s: None)
                res = runner.run("audio_powersave", True, baseline_secs=2, settle_secs=1, test_secs=2)
            self.assertEqual(res["verdict"], "saves")
            self.assertLess(res["delta_w"], 0)
            self.assertEqual(calls, [{"audio_powersave": True}, {"audio_powersave": False}])

            # Also verify revert happens if test sampling fails halfway (e.g. plugged in mid-test)
            calls2 = []
            bat_err = iter([
                {"on_battery": True, "watts": 10.0},
                {"on_battery": True, "watts": 10.0},
                {"on_battery": False, "watts": 0.0},
            ])
            with mock.patch("vatio.experiments.EXPERIMENTS_FILE", exp_file), \
                 mock.patch("vatio.experiments.tweaks.managed_by", return_value=None), \
                 mock.patch("vatio.experiments.tweaks.hardware_available", return_value=True), \
                 mock.patch("vatio.experiments.tweaks.get", return_value=False), \
                 mock.patch("vatio.experiments.tweaks.set_many", side_effect=lambda d, **kw: (calls2.append(d), {})[1]):
                res2 = ExperimentRunner(sample_fn=lambda: next(bat_err), sleep_fn=lambda _s: None).run(
                    "audio_powersave", True, baseline_secs=2, settle_secs=1, test_secs=2)
            self.assertIn("error", res2)
            self.assertEqual(calls2[-1], {"audio_powersave": False})

    def test_suspend_drain_tracking(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            tr = SuspendTracker(td / "suspend.jsonl", td / "pending.json")
            with mock.patch("vatio.suspend.time.time", return_value=1000.0):
                tr.on_prepare_sleep(True, {"energy_wh": 35.0, "percent": 90, "on_battery": True})
            with mock.patch("vatio.suspend.time.time", return_value=1000.0 + 10 * 3600):
                rec = tr.on_prepare_sleep(False, {"energy_wh": 25.0, "percent": 64, "on_battery": True})
            self.assertIsNotNone(rec)
            self.assertAlmostEqual(rec["watts_avg"], 1.0)
            self.assertTrue(rec["abnormal"])

            tr2 = SuspendTracker(td / "suspend2.jsonl", td / "pending2.json")
            hist = [(1000, 90.0, 2), (1000 + 10 * 3600, 82.0, 2)]
            with mock.patch("vatio.suspend.dbus_call", side_effect=[(["/org/freedesktop/UPower/devices/battery_BAT0"],), (hist,)]):
                added = tr2.backfill_from_upower(full_wh=37.27)
            self.assertEqual(added, 1)
            row = json.loads((td / "suspend2.jsonl").read_text().strip())
            self.assertGreater(row["watts_avg"], 0.2)
            self.assertLess(row["watts_avg"], 0.4)

    def test_goal_controller_budget_and_restore(self):
        ts, lbl = parse_target_time("180", now=1000.0)
        self.assertEqual(ts, 1000.0 + 180 * 60)
        self.assertTrue(lbl)

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            sf = td / "state.json"
            lf = td / "lock"
            with mock.patch.object(config, "STATE_DIR", td), \
                 mock.patch.object(config, "STATE_FILE", sf), \
                 mock.patch.object(config, "LOCK_FILE", lf), \
                 mock.patch("vatio.goal.tweaks.available", return_value=True), \
                 mock.patch("vatio.goal.tweaks.get", side_effect=lambda k: {"brightness": 80, "animations": True}.get(k, "balanced")), \
                 mock.patch("vatio.goal.tweaks.set_many", return_value={}) as sm, \
                 mock.patch("vatio.goal.core.docker_available", return_value=False):
                gc = GoalController()
                bat = {"present": True, "on_battery": True, "energy_wh": 30.0}
                g, err = gc.start("240", bat)  # 4h -> budget ~7.12 W
                self.assertIsNone(err)
                self.assertLess(g["budget_w"], 7.5)
                st, msg = gc.evaluate(bat, 11.0)  # well over budget -> escalates
                self.assertIsNone(msg)
                self.assertGreaterEqual(st["tier"], 2)
                self.assertTrue(sm.called)
                gc.cancel()
                self.assertIsNone(config.read_state().get("goal"))


class TestQuirksDoctorCli(TestCase):
    def test_quirk_match_and_anonymous_report(self):
        q = quirks.match_quirk({"sys_vendor": "ASUSTeK COMPUTER INC.", "product_name": "Vivobook_ASUSLaptop M3500QC_M3500QC"})
        self.assertIsNotNone(q)
        self.assertEqual(q["id"], "asus-vivobook-m3500qc")
        self.assertTrue(q["oled"])

        rep = quirks.build_anonymous_report()
        raw = json.dumps(rep)
        self.assertNotIn("/home/", raw)
        self.assertNotIn("apps", rep)

    def test_doctor_and_cli_commands(self):
        rep = doctor.run_doctor()
        self.assertIn("providers", rep)
        self.assertIn("audit_summary", rep)
        txt = doctor.format_doctor_text(rep)
        self.assertIn("Providers:", txt)

        buf = io.StringIO()
        with mock.patch("vatio.client.kernel_audit", return_value=[{
            "key": "nmi_watchdog", "status": "optimal", "current_text": "off",
            "recommended_text": "off", "risk": "low", "managed_by": None,
        }]):
            with redirect_stdout(buf):
                cli.main(["audit"])
        self.assertIn("nmi_watchdog", buf.getvalue())


class TestDaemonSignals(TestCase):
    @staticmethod
    def _sig_param(iface, changed):
        return type("SigParam", (), {"unpack": staticmethod(lambda: (iface, changed, []))})()

    def test_on_ppd_change_deduplicates_and_refreshes(self):
        d = daemon.Daemon.__new__(daemon.Daemon)
        d.provider_meta = {"ppd_active": "power-saver"}
        d._refresh_provider_meta = mock.MagicMock()
        d.emit = mock.MagicMock()

        # Duplicate ActiveProfile -> ignored
        d._on_ppd_change(self._sig_param("org.freedesktop.UPower.PowerProfiles", {"ActiveProfile": "power-saver"}))
        d._refresh_provider_meta.assert_not_called()
        d.emit.assert_not_called()

        # Unrelated key -> ignored
        d._on_ppd_change(self._sig_param("org.freedesktop.UPower.PowerProfiles", {"Version": "0.21"}))
        d._refresh_provider_meta.assert_not_called()

        # Changed ActiveProfile -> refreshes & emits
        d._on_ppd_change(self._sig_param("org.freedesktop.UPower.PowerProfiles", {"ActiveProfile": "balanced"}))
        d._refresh_provider_meta.assert_called_once()
        d.emit.assert_called_once_with(force=False)

    def test_on_upower_change_filters_percentage_and_path(self):
        d = daemon.Daemon.__new__(daemon.Daemon)
        d.mon = type("Mon", (), {"bat": {"percent": 80}})()
        d._refresh_provider_meta = mock.MagicMock()
        d._reschedule = mock.MagicMock()

        # Redundant DisplayDevice percentage or battery_BAT0 percentage -> ignored
        d._on_upower_change("/org/freedesktop/UPower/devices/battery_BAT0",
                            self._sig_param("org.freedesktop.UPower.Device", {"Percentage": 79.0}))
        d._on_upower_change("/org/freedesktop/UPower/devices/DisplayDevice",
                            self._sig_param("org.freedesktop.UPower.Device", {"Percentage": 80.2}))
        d._reschedule.assert_not_called()

        # Changed DisplayDevice percentage -> reschedules
        d._on_upower_change("/org/freedesktop/UPower/devices/DisplayDevice",
                            self._sig_param("org.freedesktop.UPower.Device", {"Percentage": 79.0}))
        d._reschedule.assert_called_once_with(1)

        # ChargeThresholdEnd -> refreshes provider meta & reschedules
        d._reschedule.reset_mock()
        d._on_upower_change("/org/freedesktop/UPower/devices/battery_BAT0",
                            self._sig_param("org.freedesktop.UPower.Device", {"ChargeEndThreshold": 80}))
        d._refresh_provider_meta.assert_called_once()
        d._reschedule.assert_called_once_with(1)
