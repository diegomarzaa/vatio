"""Goal-driven saving ('Reach a time' mode, Phase 4.1)."""

import datetime
import re
import time

from vatio import core, tweaks
from vatio.config import load_config, read_state, state_lock


def parse_target_time(spec, now=None):
    """Parse 'HH:MM' or integer minutes into (epoch_ts, display_label). Raises ValueError on bad input."""
    now = now if now is not None else time.time()
    txt = str(spec or "").strip()
    if not txt:
        raise ValueError("target time is required (e.g. '19:00' or '180' minutes)")
    if re.fullmatch(r"\d+", txt):
        mins = int(txt)
        if mins < 10 or mins > 24 * 60:
            raise ValueError("goal duration must be between 10 minutes and 24 hours")
        ts = now + mins * 60
        lbl = time.strftime("%H:%M", time.localtime(ts))
        return ts, lbl
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", txt)
    if not m:
        raise ValueError("use HH:MM (e.g. 19:00) or minutes (e.g. 180)")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("invalid clock time")
    dt_now = datetime.datetime.fromtimestamp(now)
    target_dt = dt_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target_dt.timestamp() <= now + 60:
        target_dt += datetime.timedelta(days=1)
    return target_dt.timestamp(), f"{hh:02d}:{mm:02d}"


class GoalController:
    """Computes allowable watt budget to reach target_ts and steps aggressiveness smoothly."""

    RESERVE = 0.95  # keep 5% energy safety margin

    def start(self, target_spec, bat):
        if not bat.get("present"):
            return None, "No battery present"
        if not bat.get("on_battery"):
            return None, "Unplug charger to start a battery target goal"
        target_ts, label = parse_target_time(target_spec)
        hours = max(0.1, (target_ts - time.time()) / 3600.0)
        en = bat.get("energy_wh") or 0.0
        if en <= 0:
            return None, "Battery energy reading unavailable"
        budget_w = round((en * self.RESERVE) / hours, 2)
        goal = {
            "active": True,
            "target_ts": int(target_ts),
            "target_label": label,
            "budget_w": budget_w,
            "tier": 0,
            "snapshot": {},
            "idle_minutes": 0,
            "warning": "",
        }
        with state_lock() as st:
            # Restore any prior goal snapshot first
            if st.get("goal") and st["goal"].get("snapshot"):
                tweaks.set_many(st["goal"]["snapshot"], allow_advanced=True)
            st["goal"] = goal
        return goal, None

    def cancel(self):
        with state_lock() as st:
            goal = st.get("goal")
            snap = dict((goal or {}).get("snapshot") or {})
            st["goal"] = None
        if snap:
            tweaks.set_many(snap, allow_advanced=True)
        return None

    def _apply_tier(self, tier, goal):
        """Apply tiered settings for tier 0..3 while preserving snapshot for clean restore."""
        want = {}
        idle_min = 0
        if tier >= 1:
            want["power_profile"] = "power-saver"
            want["refresh_rate"] = "lowest"
            idle_min = 5
        if tier >= 2:
            want["animations"] = False
            want["dark_style"] = True
            cur_b = tweaks.get("brightness")
            if isinstance(cur_b, (int, float)) and cur_b > 40:
                want["brightness"] = 40
            idle_min = 3
        if tier >= 3:
            cur_b = tweaks.get("brightness")
            if isinstance(cur_b, (int, float)) and cur_b > 25:
                want["brightness"] = 25
            idle_min = 2

        want = {k: v for k, v in want.items() if tweaks.available(k)}
        snap = dict(goal.get("snapshot") or {})

        # Restore tweaks no longer needed if stepping down
        back = {k: v for k, v in snap.items() if k not in want}
        for k in want:
            if k not in snap:
                cur = tweaks.get(k)
                if cur is not None:
                    snap[k] = cur
        errs = tweaks.set_many({**back, **want})
        for k in back:
            if k not in errs:
                snap.pop(k, None)

        if tier >= 3 and core.docker_available():
            running = [c["name"] for c in core.list_containers() if not c["paused"]]
            if running:
                core.set_containers_paused(running, True)

        goal["tier"] = tier
        goal["snapshot"] = snap
        goal["idle_minutes"] = idle_min

    def evaluate(self, bat, current_w, mon=None, fullscreen_keys=()):
        """Periodic check on battery. Returns (status_dict_or_None, reached_or_cancelled_msg)."""
        st_data = read_state()
        goal = st_data.get("goal")
        if not goal or not goal.get("active"):
            return None, None

        now = time.time()
        if not bat.get("on_battery"):
            self.cancel()
            return None, "Goal cancelled (plugged into AC)"
        if now >= goal["target_ts"]:
            self.cancel()
            return None, f"Reached target time {goal['target_label']}!"

        hours_left = max(0.05, (goal["target_ts"] - now) / 3600.0)
        en = bat.get("energy_wh") or 0.0
        budget_w = round((en * self.RESERVE) / hours_left, 2) if en > 0 else goal["budget_w"]
        goal["budget_w"] = budget_w

        w = current_w if (current_w is not None and current_w > 0.2) else budget_w
        ratio = w / max(0.5, budget_w)
        cur_tier = int(goal.get("tier", 0))
        new_tier = cur_tier

        # Hysteresis: escalate promptly when over budget, relax gently when comfortably under
        if ratio > 1.45:
            new_tier = 3
        elif ratio > 1.20:
            new_tier = max(cur_tier, 2)
        elif ratio > 1.02:
            new_tier = max(cur_tier, 1)
        elif ratio < 0.85 and cur_tier > 0:
            new_tier = cur_tier - 1

        if new_tier != cur_tier or (new_tier > 0 and not goal.get("snapshot")):
            self._apply_tier(new_tier, goal)

        # Tier >= 1 also moves unfocused apps into efficiency or sleep
        if goal.get("idle_minutes", 0) > 0 and mon is not None:
            cfg = load_config()
            idle_keys = mon.idle_apps(cfg, {}, goal["idle_minutes"])
            if idle_keys:
                busy = core.busy_reasons(mon.units, fullscreen_keys, mon.io_busy_keys())
                for k in idle_keys:
                    if k in busy:
                        continue
                    if new_tier >= 2:
                        core.set_app_frozen(k, True)
                    else:
                        core.set_app_efficient(k, True)

        warning = ""
        if new_tier == 3 and ratio > 1.35:
            warning = f"Drawing {w:.1f} W exceeds {budget_w:.1f} W budget — freeze heavy apps or dim screen"
        goal["warning"] = warning

        with state_lock() as cur:
            cur["goal"] = goal

        return {
            "active": True,
            "target_label": goal["target_label"],
            "hours_left": round(hours_left, 2),
            "budget_w": budget_w,
            "current_w": round(w, 2) if current_w is not None else None,
            "tier": new_tier,
            "on_track": ratio <= 1.05,
            "warning": warning,
        }, None
