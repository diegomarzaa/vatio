"""Display provider: Mutter DisplayConfig refresh rate, gsd-power brightness, OLED dark style."""

import glob
import math
from pathlib import Path

from gi.repository import Gio, GLib

from vatio.providers.base import Provider, ProviderStatus, dbus_call, dbus_get_prop, dbus_set_prop

DISPLAY_CFG = ("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig")
GSD_POWER = ("org.gnome.SettingsDaemon.Power", "/org/gnome/SettingsDaemon/Power")


def _gs_interface():
    src = Gio.SettingsSchemaSource.get_default()
    return Gio.Settings.new("org.gnome.desktop.interface") if src and src.lookup("org.gnome.desktop.interface", True) else None


class DisplayProvider(Provider):
    """Controls panel refresh rate (Mutter DisplayConfig), dark style (OLED), and screen brightness."""

    domain = "display"

    def _current_state(self):
        try:
            return dbus_call(DISPLAY_CFG[0], DISPLAY_CFG[1], DISPLAY_CFG[0], "GetCurrentState", None, None, system=False)
        except Exception:  # noqa: BLE001
            return None

    def _builtin_monitor(self, state=None):
        st = state if state is not None else self._current_state()
        if not st:
            return None, None
        _serial, monitors, _logical, _props = st
        for m in monitors:
            spec, modes, mprops = m
            conn = spec[0]
            if mprops.get("is-builtin") or conn.startswith(("eDP", "LVDS", "DSI")):
                return st, m
        return st, None

    def builtin_monitor_info(self):
        st, mon = self._builtin_monitor()
        if not mon:
            return None
        spec, modes, mprops = mon
        cur = next((md for md in modes if md[6].get("is-current")), None)
        if not cur:
            return {"connector": spec[0], "vendor": spec[1], "product": spec[2], "rates": [], "current_hz": None}
        w, h = cur[1], cur[2]
        same_res = [md for md in modes if md[1] == w and md[2] == h]
        # Deduplicate close rates (e.g., 59.997 and 60.0 -> 60) while keeping mode ids
        by_hz = {}
        for md in sorted(same_res, key=lambda x: x[3]):
            hz_round = round(md[3], 2)
            by_hz.setdefault(hz_round, md[0])
        return {
            "connector": spec[0],
            "vendor": spec[1],
            "product": spec[2],
            "width": w,
            "height": h,
            "current_mode": cur[0],
            "current_hz": round(cur[3], 2),
            "rates": sorted(by_hz.keys()),
            "mode_by_hz": by_hz,
            "is_builtin": bool(mprops.get("is-builtin")),
        }

    def builtin_refresh_rates(self):
        info = self.builtin_monitor_info()
        return info["rates"] if info else []

    def refresh_rate_supported(self):
        rates = self.builtin_refresh_rates()
        # Only expose refresh control if panel has >= 2 distinct refresh rates (> 2 Hz apart)
        if len(rates) < 2:
            return False
        return (max(rates) - min(rates)) >= 2.0

    def get_refresh_rate(self):
        info = self.builtin_monitor_info()
        return info["current_hz"] if info else None

    def set_refresh_rate(self, target):
        """Set built-in panel refresh rate temporarily (method=1) via Mutter DisplayConfig."""
        st, mon = self._builtin_monitor()
        if not st or not mon:
            return "no built-in display found"
        serial, _monitors, logical, _props = st
        spec, modes, _mprops = mon
        conn = spec[0]
        cur = next((md for md in modes if md[6].get("is-current")), None)
        if not cur:
            return "could not read current display mode"
        same_res = sorted((md for md in modes if md[1] == cur[1] and md[2] == cur[2]), key=lambda md: md[3])
        if not same_res:
            return "no compatible refresh modes"

        if str(target) == "lowest":
            chosen = same_res[0]
        elif str(target) == "highest":
            chosen = same_res[-1]
        else:
            try:
                want = float(target)
            except (TypeError, ValueError):
                return f"invalid refresh rate: {target}"
            chosen = min(same_res, key=lambda md: abs(md[3] - want))

        if chosen[0] == cur[0]:
            return None

        # Map each connector across monitors to its current mode id (replacing built-in with chosen[0])
        current_mode_map = {}
        for m in _monitors:
            mspec, mmodes, _ = m
            mc = next((md[0] for md in mmodes if md[6].get("is-current")), None)
            if mc:
                current_mode_map[mspec[0]] = mc
        current_mode_map[conn] = chosen[0]

        logical_payload = []
        for lm in logical:
            x, y, scale, transform, primary, mons, _lprops = lm
            assigned = [(c[0], current_mode_map.get(c[0], chosen[0]), {}) for c in mons if c[0] in current_mode_map]
            if assigned:
                logical_payload.append((int(x), int(y), float(scale), int(transform), bool(primary), assigned))

        try:
            # method=1: temporary (does not overwrite monitors.xml or pop confirmation UI)
            dbus_call(
                DISPLAY_CFG[0], DISPLAY_CFG[1], DISPLAY_CFG[0], "ApplyMonitorsConfig",
                GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})", (int(serial), 1, logical_payload, {})),
                None, system=False, timeout=4000,
            )
            return None
        except GLib.Error as e:
            return e.message
        except Exception as e:  # noqa: BLE001
            return str(e)

    def detect_oled(self, quirk=None, cfg=None):
        """Return (is_oled: bool, source: str)."""
        if cfg and cfg.get("oled_display") is not None:
            val = bool(cfg["oled_display"])
            return val, "user setting"
        if quirk and quirk.get("oled") is not None:
            val = bool(quirk["oled"])
            return val, "hardware quirk"
        # Check EDID strings for explicit OLED/AMOLED tags or Samsung AMOLED panels (ATNA*)
        for edid_path in sorted(glob.glob("/sys/class/drm/*eDP*/edid")):
            try:
                raw = Path(edid_path).read_bytes()
            except OSError:
                continue
            upper = raw.upper()
            if b"OLED" in upper or b"AMOLED" in upper or b"ATNA" in upper:
                return True, "EDID"
        return False, "auto (LCD assumed)"

    def get_dark_style(self):
        s = _gs_interface()
        if not s:
            return None
        try:
            return s.get_string("color-scheme") == "prefer-dark"
        except Exception:  # noqa: BLE001
            return None

    def set_dark_style(self, on):
        s = _gs_interface()
        if not s:
            return "GNOME interface schema unavailable"
        ok = s.set_string("color-scheme", "prefer-dark" if on else "default")
        Gio.Settings.sync()
        return None if ok else "could not update color-scheme"

    def get_brightness(self):
        v = dbus_get_prop(*GSD_POWER, "org.gnome.SettingsDaemon.Power.Screen", "Brightness", system=False)
        return None if v is None or v < 0 else v

    def set_brightness(self, value):
        return dbus_set_prop(
            *GSD_POWER, "org.gnome.SettingsDaemon.Power.Screen",
            "Brightness", GLib.Variant("i", int(value)), system=False,
        )

    def probe(self) -> ProviderStatus:
        info = self.builtin_monitor_info()
        caps = []
        notes = []
        if self.get_brightness() is not None:
            caps.append("brightness(gsd-power)")
        if info:
            caps.append(f"panel({info['connector']}@{int(round(info['current_hz'] or 60))}Hz)")
            if self.refresh_rate_supported():
                caps.append("refresh-switch(" + "/".join(f"{int(round(r))}Hz" for r in info["rates"]) + ")")
            else:
                notes.append("Single refresh rate exposed by panel")
        if self.get_dark_style() is not None:
            caps.append("color-scheme")
        return ProviderStatus(
            name="DisplayProvider",
            domain=self.domain,
            available=bool(caps),
            owner="Mutter + gsd-power",
            capabilities=caps,
            notes=notes,
        )
