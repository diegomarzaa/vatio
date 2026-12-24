"""Per-app wattage estimator (Phase 3.1): online regression over battery draw + cgroup stats."""

import glob
import json
from pathlib import Path

from vatio.config import STATE_DIR

MODEL_FILE = STATE_DIR / "power_model.json"


def read_rapl_uj():
    """Read Intel/AMD powercap package energy in microjoules if readable, else None."""
    for path in sorted(glob.glob("/sys/class/powercap/intel-rapl:*/energy_uj")):
        try:
            val = Path(path).read_text().strip()
            if val.isdigit():
                return int(val)
        except OSError:
            continue
    return None


class PowerEstimator:
    """Fits total_w ≈ w_base + alpha_cpu * sum(cpu%) + beta_wake * sum(wakeups/100) + gamma_dgpu * dgpu."""

    def __init__(self, model_path=None):
        self.model_path = Path(model_path) if model_path else MODEL_FILE
        self.w_base = 6.0         # SoC + display + RAM + Wi-Fi baseline idle draw (W)
        self.alpha_cpu = 0.06     # W per 1% of one core CPU (bounded 0.02..0.14)
        self.beta_wake = 0.08     # W per 100 wakeups/s (bounded 0.02..0.25)
        self.gamma_dgpu = 6.0     # W when discrete GPU is awake (bounded 2.0..20.0)
        self.samples = 0
        self._load()

    def _load(self):
        try:
            d = json.loads(self.model_path.read_text())
            self.w_base = min(16.0, max(3.0, float(d.get("w_base", self.w_base))))
            self.alpha_cpu = min(0.14, max(0.02, float(d.get("alpha_cpu", self.alpha_cpu))))
            self.beta_wake = min(0.25, max(0.02, float(d.get("beta_wake", self.beta_wake))))
            self.gamma_dgpu = min(20.0, max(2.0, float(d.get("gamma_dgpu", self.gamma_dgpu))))
            self.samples = int(d.get("samples", 0))
        except (OSError, ValueError, TypeError):
            pass

    def _save(self):
        try:
            self.model_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.model_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "w_base": round(self.w_base, 4),
                "alpha_cpu": round(self.alpha_cpu, 4),
                "beta_wake": round(self.beta_wake, 4),
                "gamma_dgpu": round(self.gamma_dgpu, 4),
                "samples": self.samples,
            }, indent=2))
            tmp.replace(self.model_path)
        except OSError:
            pass

    def observe(self, total_w, cpu_pct, wakeups_s, dgpu_awake=False):
        """Update per-machine bounded linear power model from one battery observation."""
        if total_w is None or total_w <= 0.3 or total_w > 120.0:
            return
        sum_cpu = sum(max(0.0, v) for v in (cpu_pct or {}).values())
        sum_wake = sum(max(0.0, v) for v in (wakeups_s or {}).values()) / 100.0
        dg = 1.0 if dgpu_awake else 0.0

        pred = self.w_base + self.alpha_cpu * sum_cpu + self.beta_wake * sum_wake + self.gamma_dgpu * dg
        err = total_w - pred
        # Gentle bounded SGD step so transient spikes never blow up per-app weights
        lr = 0.04 if self.samples < 40 else 0.015
        norm = 1.0 + (sum_cpu / 20.0) ** 2 + (sum_wake / 5.0) ** 2 + dg
        step = lr * err / norm

        self.w_base = min(16.0, max(3.0, self.w_base + step))
        self.alpha_cpu = min(0.14, max(0.02, self.alpha_cpu + step * (sum_cpu / 20.0) * 0.25))
        self.beta_wake = min(0.25, max(0.02, self.beta_wake + step * (sum_wake / 5.0) * 0.25))
        if dg > 0:
            self.gamma_dgpu = min(20.0, max(2.0, self.gamma_dgpu + step * 2.0))

        self.samples += 1
        if self.samples % 10 == 0:
            self._save()

    def estimate_apps(self, groups, cpu_pct, wakeups_s, dgpu_users, total_w=None, dgpu_awake=False):
        """Return {app_key: est_watts} without ever inflating idle baseline onto user apps."""
        dgpu_set = {u.lower() for u in (dgpu_users or [])}
        raw = {}
        for key, g in (groups or {}).items():
            if g.get("frozen"):
                raw[key] = 0.0
                continue
            c = max(0.0, float((cpu_pct or {}).get(key, 0.0)))
            w = max(0.0, float((wakeups_s or {}).get(key, 0.0))) / 100.0
            dg_share = (self.gamma_dgpu / max(1, len(dgpu_set))) if (dgpu_awake and key in dgpu_set) else 0.0
            est = self.alpha_cpu * c + self.beta_wake * w + dg_share
            raw[key] = est

        # Never scale *up* above 1.0 (which would wrongly blame display/SoC baseline on a few apps).
        # Only scale *down* if total attributed draw exceeds actual battery draw minus minimum idle floor.
        raw_sum = sum(raw.values())
        if total_w is not None and total_w > 0.3 and raw_sum > 0.05:
            variable_cap = max(0.4, total_w - 2.5)
            scale = min(1.0, variable_cap / raw_sum)
        else:
            scale = 1.0

        return {k: round(v * scale, 2) for k, v in raw.items()}

    @staticmethod
    def estimate_state_savings(est_w):
        """Estimated watts saved by placing an app drawing `est_w` into each tier."""
        w = max(0.0, float(est_w or 0.0))
        return {
            "efficiency": round(w * 0.45, 2),
            "throttle": round(w * 0.70, 2),
            "sleep": round(w * 0.98, 2),
        }
