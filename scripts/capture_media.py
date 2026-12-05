#!/usr/bin/env python3
"""Render clean screenshots and an animated walkthrough GIF of Vatio's live GTK 4 UI.

Uses in-memory demo data only — never modifies ~/.config/vatio or running system state.
"""

import copy
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk  # noqa: E402
from PIL import Image, ImageFilter  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "docs" / "media"
WIN_W, WIN_H = 960, 780
sys.path.insert(0, str(ROOT))


def _pick_icon(theme, *names):
    for n in names:
        if n and theme.has_icon(n):
            return n
    return "application-x-executable-symbolic"


def build_demo_data(theme):
    now = time.time()
    # Smooth 55-minute battery curve: ~20m on Normal (~12.8 W), then ~35m on Battery Saver (~6.4 W)
    power_samples = []
    for idx in range(110):
        t = now - (109 - idx) * 30
        if idx < 42:
            prof = "normal"
            w = 12.6 + 1.1 * math.sin(idx * 0.35) + 0.4 * math.cos(idx * 0.9)
        else:
            prof = "saver"
            w = 6.3 + 0.45 * math.sin(idx * 0.4) + 0.25 * math.cos(idx * 0.8)
        power_samples.append([t, round(max(3.5, w), 2), prof])

    demo_cfg = {
        "version": 2,
        "panel_label": "watts",
        "panel_scroll": "none",
        "ui_location": "quick",
        "throttle_pct": 10,
        "show_advanced": False,
        "protected_apps": ["gnome-terminal-server", "ssh"],
        "charge_limit": 80,
        "profiles": [
            {"id": "normal", "name": "Normal", "builtin": True},
            {
                "id": "saver", "name": "Battery Saver",
                "icon": "power-profile-power-saver-symbolic", "level": "balanced",
                "freeze_others": False, "others_mode": "sleep",
                "keep_apps": ["chrome", "gnome-terminal-server"],
                "freeze_apps": ["obsidian"],
                "freeze_services": [], "containers": "pause_except",
                "keep_containers": ["postgres-dev"],
                "tweaks": {"brightness": 40, "idle_delay": 120},
            },
            {
                "id": "max-saver", "name": "Max Saver",
                "icon": "weather-clear-night-symbolic", "level": "max",
                "freeze_others": True, "others_mode": "sleep",
                "keep_apps": ["gnome-terminal-server"], "freeze_apps": [],
                "freeze_services": [], "containers": "pause_all",
                "keep_containers": [], "tweaks": {},
            },
            {
                "id": "coding", "name": "Coding on Battery",
                "icon": "utilities-terminal-symbolic", "level": "light",
                "freeze_others": True, "others_mode": "throttle",
                "keep_apps": ["gnome-terminal-server", "code", "chrome"],
                "freeze_apps": [], "freeze_services": [],
                "containers": "pause_except", "keep_containers": ["postgres-dev"],
                "tweaks": {"wifi_powersave": True},
            },
        ],
        "monitor": {
            "interval_battery": 30, "interval_ac": 120,
            "sleep_minimized": True, "sleep_minimized_apps": ["obsidian", "spotify"],
            "sleep_minimized_delay": 30, "sleep_minimized_battery_only": True,
            "sleep_minimized_mode": "sleep",
            "alert_dgpu": True, "alert_power": True, "alert_ram": True, "alert_crash": True,
            "crash_ignore": ["tracker-extract", "apport", "abrt-"],
            "suggest_on_unplug": True, "auto_profile_on_unplug": "", "restore_on_plug": False,
            "low_bat_pct": 20, "low_bat_profile": "max-saver", "thaw_on_focus": True,
            "auto_freeze_idle_min": 20, "ram_alert_pct": 8,
            "pulse_apps": ["thunderbird"], "pulse_every_min": 5, "pulse_secs": 5,
        },
        "ai": {
            "enabled": True, "provider": "codex", "analyze_alerts": False, "terminal": "",
            "providers": {
                "codex": {"label": "Codex", "model": "", "effort": "medium",
                          "command": "codex {no_mcp} -C {dir} {prompt}"},
                "claude": {"label": "Claude Code", "model": "", "effort": "",
                           "command": "claude --strict-mcp-config {prompt}"},
                "custom": {"label": "Custom", "model": "", "effort": "", "command": ""},
            },
        },
    }

    apps = [
        {"key": "chrome", "label": "Google Chrome",
         "icon": _pick_icon(theme, "google-chrome", "web-browser-symbolic"),
         "kind": "app", "frozen": False, "throttled": False, "shared": "",
         "impact": "high", "wakeups": 62, "ram_mb": 1420, "cpu": 18},
        {"key": "code", "label": "Visual Studio Code",
         "icon": _pick_icon(theme, "visual-studio-code", "code", "applications-engineering-symbolic"),
         "kind": "app", "frozen": False, "throttled": False, "shared": "",
         "impact": "medium", "wakeups": 24, "ram_mb": 1140, "cpu": 7},
        {"key": "spotify", "label": "Spotify",
         "icon": _pick_icon(theme, "spotify-client", "spotify", "multimedia-player-symbolic"),
         "kind": "app", "frozen": False, "throttled": True, "shared": "",
         "impact": "low", "wakeups": 4, "ram_mb": 420, "cpu": 2},
        {"key": "gnome-terminal-server", "label": "Terminal",
         "icon": _pick_icon(theme, "org.gnome.Terminal", "utilities-terminal-symbolic"),
         "kind": "app", "frozen": False, "throttled": False, "shared": "",
         "impact": "low", "wakeups": 8, "ram_mb": 160, "cpu": 1},
        {"key": "obsidian", "label": "Obsidian",
         "icon": _pick_icon(theme, "obsidian", "accessories-text-editor-symbolic"),
         "kind": "app", "frozen": True, "throttled": False, "shared": "",
         "impact": "low", "wakeups": 0, "ram_mb": 380, "cpu": 0},
        {"key": "tracker-miner-fs-3", "label": "File Indexer (Tracker)",
         "icon": "system-search-symbolic",
         "kind": "service", "frozen": True, "throttled": False, "shared": "",
         "impact": "low", "wakeups": 0, "ram_mb": 64, "cpu": 0},
    ]

    containers = [
        {"name": "media-stack-jellyfin-1", "paused": False},
        {"name": "media-stack-radarr-1", "paused": True},
        {"name": "media-stack-sonarr-1", "paused": True},
        {"name": "analytics-db-1", "paused": True},
        {"name": "analytics-worker-1", "paused": True},
        {"name": "postgres-dev", "paused": False},
    ]
    docker_groups = {
        "groups": [
            {"name": "media-stack", "containers": containers[:3]},
            {"name": "analytics", "containers": containers[3:5]},
        ],
        "singles": [containers[5]],
    }

    demo_state = {
        "panel_text": "6.4 W",
        "panel_scroll": "none",
        "ui_location": "quick",
        "icon": "saving",
        "summary": "76% · 6.4 W · 7h 15m",
        "notice": "",
        "notice_kind": "",
        "active": "saver",
        "base_profile": "saver",
        "modified": False,
        "mode_label": "Battery Saver",
        "short_mode_label": "Battery Saver",
        "top_up": False,
        "charge_limit_supported": True,
        "can_top_up": False,
        "work_mode": False,
        "work_mode_min": 0,
        "work_mode_blank": False,
        "rules_paused_min": 0,
        "profile_expires_min": 0,
        "helper_ok": True,
        "dgpu": {"present": True, "awake": False, "vendor": "NVIDIA", "users": []},
        "battery": {
            "present": True, "percent": 76, "watts": 6.4, "hours_left": 7.25,
            "on_battery": True, "status": "Discharging",
            "energy_wh": 46.4, "full_wh": 57.0, "design_wh": 62.0, "cycles": 142,
        },
        "peripherals": [
            {"model": "MX Master 3S", "percent": 85, "icon": "input-mouse-symbolic"},
            {"model": "WH-1000XM5", "percent": 70, "icon": "audio-headphones-symbolic"},
        ],
        "profiles": [{"id": p["id"], "name": p["name"], "icon": p.get("icon", "")} for p in demo_cfg["profiles"]],
        "suggestion": None,
        "toggles": [
            {"key": "boost", "label": "CPU Turbo", "value": False, "enabled": True},
            {"key": "animations", "label": "Animations", "value": False, "enabled": True},
        ],
        "apps": apps,
        "containers": containers,
        "docker_groups": docker_groups,
        "ai": True,
    }

    demo_stats = {
        "max-saver": {"w": 4.9, "n": 18},
        "saver": {"w": 6.4, "n": 34},
        "coding": {"w": 8.2, "n": 14},
        "normal": {"w": 12.1, "n": 27},
    }
    return demo_cfg, demo_state, power_samples, demo_stats


def _render_png(win, path):
    paintable = Gtk.WidgetPaintable.new(win)
    w, h = win.get_width(), win.get_height()
    snap = Gtk.Snapshot.new()
    paintable.snapshot(snap, float(w), float(h))
    node = snap.to_node()
    if node is None:
        return False
    tex = win.get_renderer().render_texture(node, Graphene.Rect().init(0, 0, float(w), float(h)))
    tex.save_to_png(str(path))
    return True


def _walk_widgets(root):
    yield root
    ch = root.get_first_child()
    while ch is not None:
        yield from _walk_widgets(ch)
        ch = ch.get_next_sibling()


def _scroll_page(win, target_y):
    nav_top = win.nav_view.get_visible_page()
    for w in _walk_widgets(nav_top.get_child().get_content()):
        if isinstance(w, Gtk.ScrolledWindow):
            w.get_vadjustment().set_value(target_y)
            return


def _composite_card(png_path, target_w=840, bg=(22, 27, 34)):
    src = Image.open(png_path).convert("RGBA")
    scale = target_w / src.width
    target_h = int(round(src.height * scale))
    resized = src.resize((target_w, target_h), Image.Resampling.LANCZOS)

    pad = 18
    canvas = Image.new("RGBA", (target_w + pad * 2, target_h + pad * 2), (*bg, 255))
    alpha = resized.getchannel("A")
    shadow = Image.new("RGBA", resized.size, (0, 0, 0, 140))
    shadow.putalpha(alpha.point(lambda a: int(a * 0.55)))
    shadow_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    shadow_layer.paste(shadow, (pad, pad + 5))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(10))

    canvas = Image.alpha_composite(canvas, shadow_layer)
    canvas.paste(resized, (pad, pad), resized)
    return canvas.convert("RGB")


def _build_gif(keyframe_paths, out_gif):
    frames = [_composite_card(p) for p in keyframe_paths]
    dwell_ticks = [24, 22, 24, 24, 26, 22]
    xfade = 4

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        frame_idx = 0
        for idx, cur in enumerate(frames):
            for _ in range(dwell_ticks[idx]):
                cur.save(td_path / f"f_{frame_idx:04d}.png")
                frame_idx += 1
            nxt = frames[(idx + 1) % len(frames)]
            for step in range(1, xfade + 1):
                blended = Image.blend(cur, nxt, step / (xfade + 1))
                blended.save(td_path / f"f_{frame_idx:04d}.png")
                frame_idx += 1

        cmd = [
            "ffmpeg", "-y", "-framerate", "15",
            "-i", str(td_path / "f_%04d.png"),
            "-vf", "split[s0][s1];[s0]palettegen=max_colors=128:stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=4",
            str(out_gif),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    display = Gdk.Display.get_default()
    theme = Gtk.IconTheme.get_for_display(display) if display else None
    demo_cfg, demo_state, power_samples, demo_stats = build_demo_data(theme)

    import vatio.tweaks as vtweaks
    import vatio.ui.window as vw
    from vatio import client, config, monitor

    def demo_preview(profile):
        lvl = config.normalize_level(profile.get("level", "none"))
        if profile.get("builtin"):
            return {"sleep": [], "throttle": [], "keep": [], "containers": 0, "tweaks": [], "normal": True}
        tw_map = {**config.LEVELS.get(lvl, {})}
        for k, v in (profile.get("tweaks") or {}).items():
            if v is None:
                tw_map.pop(k, None)
            else:
                tw_map[k] = v
        tw = [{"key": k, "icon": vtweaks.TWEAKS[k].get("icon", ""), "text": vtweaks.short(k, v)}
              for k, v in tw_map.items() if k in vtweaks.TWEAKS]
        return {
            "watts": "4.9 W" if lvl == "max" else "6.4 W",
            "hours": "11h 35m" if lvl == "max" else "7h 15m",
            "sleep": ["Obsidian", "Slack"] if lvl != "max" else ["Google Chrome", "Obsidian", "VS Code"],
            "throttle": ["Spotify"] if lvl != "max" else [],
            "keep": ["Terminal"],
            "shared": [],
            "containers": 5 if lvl == "max" else 4,
            "tweaks": tw,
            "normal": False,
        }

    td = tempfile.TemporaryDirectory()
    tmp_max = Path(td.name) / "editor-max.png"

    def setup_editor(win, lvl_id):
        if lvl_id == "max":
            nav_top = win.nav_view.get_visible_page()
            for w in _walk_widgets(nav_top.get_child().get_content()):
                if isinstance(w, Adw.ComboRow) and w.get_title() == "Level":
                    w.set_selected(w._vals.index("max"))
                    break

    def setup_apps(win):
        for row in getattr(win, "_docker_top_rows", []):
            if isinstance(row, Adw.ExpanderRow) and "media-stack" in row.get_title():
                row.set_expanded(True)
                break

    shots = [
        ("dark", "overview", None, None, OUT_DIR / "overview-dark.png", 380),
        ("light", "overview", None, None, OUT_DIR / "overview-light.png", 380),
        ("dark", "profiles", None, None, OUT_DIR / "profiles-dark.png", 380),
        ("dark", "profiles", "saver", lambda w: setup_editor(w, "balanced"), OUT_DIR / "profile-editor-dark.png", 520),
        ("dark", "profiles", "saver", lambda w: setup_editor(w, "max"), tmp_max, 520),
        ("dark", "apps", None, setup_apps, OUT_DIR / "apps-docker-dark.png", 380),
        ("dark", "automation", None, None, OUT_DIR / "automation-dark.png", 380),
    ]

    app = Adw.Application(application_id="io.github.vatio.MediaCapture", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def on_act(a):
        a.hold()
        Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
        sm = Adw.StyleManager.get_default()
        idx = {"i": 0}

        def run_next():
            if idx["i"] >= len(shots):
                _build_gif(
                    [
                        OUT_DIR / "overview-dark.png",
                        OUT_DIR / "profiles-dark.png",
                        OUT_DIR / "profile-editor-dark.png",
                        tmp_max,
                        OUT_DIR / "apps-docker-dark.png",
                        OUT_DIR / "automation-dark.png",
                    ],
                    OUT_DIR / "demo.gif",
                )
                td.cleanup()
                a.release()
                return False

            scheme, page_id, prof_id, hook, out_path, delay = shots[idx["i"]]
            sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK if scheme == "dark" else Adw.ColorScheme.FORCE_LIGHT)
            win = vw.VatioWindow(a, profile_id=prof_id, page_id=page_id)
            win.set_default_size(WIN_W, WIN_H)
            win.present()
            if hook:
                hook(win)

            retries = {"n": 0}

            def snap():
                if not _render_png(win, out_path):
                    retries["n"] += 1
                    if retries["n"] > 15:
                        win.close()
                        td.cleanup()
                        a.release()
                        raise RuntimeError(f"Failed rendering {out_path}")
                    GLib.timeout_add(120, snap)
                    return False
                win.close()
                idx["i"] += 1
                GLib.idle_add(run_next)
                return False

            GLib.timeout_add(delay, snap)
            return False

        run_next()

    with mock.patch.object(config, "load_config", side_effect=lambda: copy.deepcopy(demo_cfg)), \
         mock.patch.object(vw, "load_config", side_effect=lambda: copy.deepcopy(demo_cfg)), \
         mock.patch.object(vw, "save_config", lambda _c: None), \
         mock.patch.object(client, "state", side_effect=lambda: copy.deepcopy(demo_state)), \
         mock.patch.object(client, "power_history", side_effect=lambda: copy.deepcopy(power_samples)), \
         mock.patch.object(client, "preview", side_effect=demo_preview), \
         mock.patch.object(client, "set_window_active", lambda _a: None), \
         mock.patch.object(monitor, "profile_power_stats", lambda: copy.deepcopy(demo_stats)), \
         mock.patch.object(vw, "profile_power_stats", lambda: copy.deepcopy(demo_stats)), \
         mock.patch.object(vtweaks, "helper_available", return_value=True), \
         mock.patch.object(vtweaks, "charge_limit_supported", return_value=True), \
         mock.patch.object(vtweaks, "available", side_effect=lambda k: k in {
             "power_profile", "brightness", "boost", "bluetooth", "kbd_backlight",
             "animations", "idle_delay", "wifi_powersave", "max_freq_pct", "epp",
             "audio_powersave", "pci_runtime_pm", "usb_autosuspend", "pcie_aspm",
             "nmi_watchdog", "dirty_writeback",
         }):
        app.connect("activate", on_act)
        app.run([])

    for p in sorted(OUT_DIR.iterdir()):
        size_kb = p.stat().st_size / 1024
        print(f"Generated {p.relative_to(ROOT)} ({size_kb:.1f} KB)")
    tmp_old = Path("/tmp/vatio_snap_test.png")
    if tmp_old.exists():
        tmp_old.unlink()


if __name__ == "__main__":
    main()
