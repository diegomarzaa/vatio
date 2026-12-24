"""Automatic A/B tweak experiments (Phase 3.2): measure real wattage impact and always revert."""

import json
import statistics
import time

from vatio import core, tweaks
from vatio.config import STATE_DIR

EXPERIMENTS_FILE = STATE_DIR / "experiments.json"


def load_experiments():
    try:
        data = json.loads(EXPERIMENTS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_experiment(key, record):
    data = load_experiments()
    data[key] = record
    EXPERIMENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = EXPERIMENTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(EXPERIMENTS_FILE)


class ExperimentRunner:
    """Runs short A/B battery measurements for a single tweak and reverts unconditionally."""

    def __init__(self, sample_fn=None, sleep_fn=time.sleep):
        self._sample = sample_fn or core.battery_status
        self._sleep = sleep_fn

    def _collect_watts(self, duration_s, interval_s=1.0):
        samples = []
        steps = max(2, int(round(duration_s / max(0.2, interval_s))))
        for i in range(steps):
            bat = self._sample()
            if not bat.get("on_battery"):
                return None, "Must be on battery to measure power impact"
            w = bat.get("watts")
            if w is not None and w > 0:
                samples.append(float(w))
            if i + 1 < steps:
                self._sleep(interval_s)
        if len(samples) < 2:
            return None, "Battery wattage telemetry is unavailable"
        return statistics.median(samples), None

    def run(self, key, value, baseline_secs=6, settle_secs=3, test_secs=6, allow_advanced=True):
        """Measure baseline watts, apply `(key, value)`, measure again, and always revert."""
        if key not in tweaks.TWEAKS:
            return {"error": f"Unknown tweak: {key}"}
        owner = tweaks.managed_by(key)
        if owner:
            return {"error": f"Managed by {owner}; Vatio will not override it"}
        if not tweaks.hardware_available(key):
            return {"error": f"{key} is not supported on this hardware"}
        if key == "pcie_aspm" and str(value) == "powersupersave":
            return {"error": "ASPM powersupersave is disabled by safety policy"}

        orig = tweaks.get(key)
        if orig == value:
            return {"error": f"{tweaks.TWEAKS[key]['label']} is already set to {value}"}

        baseline_w, err = self._collect_watts(baseline_secs)
        if err:
            return {"error": err}

        apply_errs = tweaks.set_many({key: value}, allow_advanced=allow_advanced)
        if apply_errs:
            return {"error": "; ".join(apply_errs.values())}

        try:
            self._sleep(settle_secs)
            applied_w, err = self._collect_watts(test_secs)
            if err:
                return {"error": err}
        finally:
            if orig is not None:
                tweaks.set_many({key: orig}, allow_advanced=True)

        delta_w = round(applied_w - baseline_w, 2)
        saved_w = round(-delta_w, 2)
        if saved_w >= 0.2:
            verdict = "saves"
        elif saved_w <= -0.2:
            verdict = "worse"
        else:
            verdict = "neutral"

        rec = {
            "key": key,
            "value": value,
            "previous": orig,
            "baseline_w": round(baseline_w, 2),
            "applied_w": round(applied_w, 2),
            "delta_w": delta_w,
            "saved_w": saved_w,
            "verdict": verdict,
            "ts": int(time.time()),
        }
        save_experiment(key, rec)
        return rec
