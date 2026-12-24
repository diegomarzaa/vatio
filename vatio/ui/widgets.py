"""Reusable GTK 4 + Libadwaita 1.5 widgets and drawing helpers."""

import json
import math
import time
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from vatio.names import app_label  # noqa: E402

LEVEL_DESC = {
    "none": "Leaves all system settings untouched",
    "light": "Balanced power profile via PowerProfiles D-Bus",
    "balanced": "Power Saver mode via PowerProfiles D-Bus, disables Shell animations",
    "max": "Power Saver mode, dims screen to 25%, lowers refresh rate / OLED dark mode if supported",
}
CONTAINER_MODES = [("keep", "Leave untouched"), ("pause_all", "Pause all"), ("pause_except", "Pause except…")]
PANEL_MODES = [("none", "Icon only"), ("percent", "Battery percentage"), ("time", "Time remaining"),
               ("watts", "Power draw (W)"), ("watts_time", "Watts and time")]
PANEL_SCROLL_MODES = [("none", "Do nothing"), ("profile", "Switch profile")]
CHARGE = [(None, "No limit (100%)"), (60, "60%"), (70, "70%"), (80, "80%"), (90, "90%")]
OLED_MODES = [(None, "Auto-detect"), (True, "OLED (dark mode saves power)"), (False, "LCD (no dark-mode saving)")]
EFFORTS = ["low", "medium", "high", "xhigh"]
EVERY_BAT = [(10, "10 s"), (30, "30 s"), (60, "1 min"), (120, "2 min"), (300, "5 min")]
EVERY_AC = [(30, "30 s"), (60, "1 min"), (120, "2 min"), (300, "5 min"), (600, "10 min")]
MIN_DELAY = [(10, "10 s"), (30, "30 s"), (60, "1 min"), (300, "5 min")]
IDLE = [(0, "Never"), (10, "10 min"), (20, "20 min"), (30, "30 min"), (60, "1 hour")]
OTHERS_MODES = [("sleep", "Sleep (0% CPU)"), ("efficiency", "Efficiency (idle CPU)"), ("throttle", "Throttle (CPU cap)")]
THROTTLE = [(5, "5%"), (10, "10%"), (20, "20%"), (30, "30%"), (50, "50%")]
PULSE_EVERY = [(2, "2 min"), (5, "5 min"), (10, "10 min"), (15, "15 min"), (30, "30 min")]
LOW_BAT_PCT = [(10, "10%"), (15, "15%"), (20, "20%"), (25, "25%"), (30, "30%")]
UI_LOCATIONS = [("quick", "Quick Settings"), ("panel", "Top Bar Icon")]

PROFILE_ICONS = [
    ("", "None"),
    ("power-profile-power-saver-symbolic", "Leaf / Saver"),
    ("utilities-terminal-symbolic", "Terminal"),
    ("web-browser-symbolic", "Browser"),
    ("accessories-text-editor-symbolic", "Notes"),
    ("weather-clear-night-symbolic", "Night"),
    ("applications-science-symbolic", "Work"),
    ("battery-good-symbolic", "Battery"),
]

CSS = b"""
.chip { border-radius: 999px; padding: 3px 10px; background: alpha(currentColor, 0.08); font-size: 0.92em; }
.chip.sleep { background: alpha(@accent_bg_color, 0.22); }
.chip.efficiency { background: alpha(@success_bg_color, 0.22); }
.chip.throttle { background: alpha(@warning_bg_color, 0.22); }
.chip.warn { background: alpha(@error_bg_color, 0.22); }
.chip.system { background: alpha(@success_bg_color, 0.20); }
.chip.docker { background: alpha(@purple_3, 0.25); }
.chip.energy { background: alpha(@success_bg_color, 0.35); font-weight: bold; }
.preview-head { font-size: 0.85em; font-weight: bold; opacity: 0.6; margin-top: 6px; }
.vatio-hero { padding: 18px; }
.vatio-hero-btn,
menubutton.vatio-hero-btn > button {
    border-radius: 999px;
    padding: 5px 14px;
    font-weight: 600;
}
menubutton.vatio-mode-btn > button {
    border-radius: 999px;
    padding: 2px 11px;
    min-height: 26px;
    font-size: 0.88em;
    font-weight: 600;
}
menubutton.vatio-mode-active > button {
    background: alpha(@accent_bg_color, 0.22);
    color: @accent_color;
}
menubutton.vatio-mode-mod > button {
    background: alpha(@warning_bg_color, 0.22);
    color: @warning_color;
}
.vatio-profile-card { padding: 14px 16px; }
.vatio-preview-card { padding: 12px 14px; }
.vatio-chart-card { padding: 8px 6px 4px 6px; }
.pill-badge { border-radius: 999px; padding: 2px 9px; font-size: 0.82em; font-weight: 600; }
.pill-active { background: alpha(@accent_bg_color, 0.22); color: @accent_color; }
.pill-mod { background: alpha(@warning_bg_color, 0.22); color: @warning_color; }
.impact-high { background: alpha(@warning_bg_color, 0.24); color: @warning_color; }
.impact-medium { background: alpha(@accent_bg_color, 0.16); color: @accent_color; }
.vatio-row-asleep { opacity: 0.65; }
.vatio-watt-pill { font-variant-numeric: tabular-nums; font-size: 0.88em; opacity: 0.72; margin-right: 4px; }
.vatio-sidebar-foot { padding: 8px 14px 10px 14px; font-size: 0.88em; opacity: 0.78; }
.vatio-sidebar-ai { margin: 6px 8px 4px 8px; padding: 6px 8px; }
.linked > button.seg-awake:checked { background: alpha(currentColor, 0.14); }
.linked > button.seg-efficiency:checked { background: alpha(@success_bg_color, 0.28); color: @success_color; }
.linked > button.seg-throttle:checked { background: alpha(@warning_bg_color, 0.28); color: @warning_color; }
.linked > button.seg-sleep:checked { background: alpha(@accent_bg_color, 0.30); color: @accent_color; }
"""


def fmt_mem(mb):
    mb = int(mb or 0)
    return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB"


def chip(text, icon=None, style=None, tooltip=None):
    b = Gtk.Box(spacing=6, css_classes=["chip"] + ([style] if style else []))
    if icon:
        b.append(Gtk.Image.new_from_icon_name(icon))
    b.append(Gtk.Label(label=text))
    if tooltip:
        b.set_tooltip_text(tooltip)
    return b


def _fmt_shared(text):
    if " + " in text:
        return text
    return " + ".join(app_label(k) for k in text.split("+"))


def _detailed_preview_sections(pv):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=6, margin_bottom=2)

    def section(title, chips):
        if not chips:
            return
        box.append(Gtk.Label(label=title, xalign=0, css_classes=["preview-head"]))
        fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4,
                         column_spacing=6, row_spacing=6, homogeneous=False, hexpand=True)
        for c in chips:
            fb.append(c)
        box.append(fb)

    section("Will sleep", [chip(n, "weather-clear-night-symbolic", "sleep") for n in pv.get("sleep", [])])
    section("Efficiency (idle CPU)", [chip(n, "power-profile-power-saver-symbolic", "efficiency") for n in pv.get("efficiency", [])])
    section("Will throttle", [chip(n, "speedometer-symbolic", "throttle") for n in pv.get("throttle", [])])
    section("Stay awake", [chip(n) for n in pv.get("keep", [])])
    section("Shared cgroup (untouched)",
            [chip(_fmt_shared(n), "dialog-warning-symbolic", "warn") for n in pv.get("shared", [])])
    if pv.get("containers"):
        section("Docker", [chip(f"{pv['containers']} paused containers", "package-x-generic-symbolic", "docker")])
    section("System", [chip(t["text"], t.get("icon"), "system") for t in pv.get("tweaks", [])])
    return box


def preview_box(pv, compact=True):
    """Compact summary card (+ expandable details) showing what a profile will affect right now."""
    if not compact:
        box = _detailed_preview_sections(pv)
        if pv.get("normal"):
            box.prepend(chip("Restores everything back to Normal", "edit-undo-symbolic"))
        return box

    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["card", "vatio-preview-card"])
    if pv.get("normal"):
        card.append(chip("Restores everything back to Normal", "edit-undo-symbolic"))
        return card

    top_bits = []
    if pv.get("watts"):
        top_bits.append(f"Typical draw: {pv['watts']}")
    if pv.get("hours"):
        top_bits.append(f"≈ {pv['hours']} at current charge")
    if top_bits:
        card.append(Gtk.Label(label=" · ".join(top_bits), xalign=0, css_classes=["heading"]))

    summary = []
    sl, ef, th, sh, tw = (
        pv.get("sleep", []), pv.get("efficiency", []), pv.get("throttle", []),
        pv.get("shared", []), pv.get("tweaks", []),
    )
    ctrs = pv.get("containers", 0)
    if sl:
        summary.append(chip(f"Sleep {len(sl)} app{'s' if len(sl) != 1 else ''}",
                            "weather-clear-night-symbolic", "sleep", ", ".join(sl)))
    if ef:
        summary.append(chip(f"Efficiency {len(ef)} app{'s' if len(ef) != 1 else ''}",
                            "power-profile-power-saver-symbolic", "efficiency", ", ".join(ef)))
    if th:
        summary.append(chip(f"Throttle {len(th)} app{'s' if len(th) != 1 else ''}",
                            "speedometer-symbolic", "throttle", ", ".join(th)))
    if ctrs:
        summary.append(chip(f"Pause {ctrs} container{'s' if ctrs != 1 else ''}",
                            "package-x-generic-symbolic", "docker"))
    if tw:
        summary.append(chip(f"{len(tw)} system tweak{'s' if len(tw) != 1 else ''}",
                            "preferences-system-symbolic", "system", ", ".join(t["text"] for t in tw)))
    if sh:
        summary.append(chip(f"{len(sh)} shared (untouched)", "dialog-warning-symbolic", "warn",
                            ", ".join(_fmt_shared(x) for x in sh)))

    if summary:
        fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=5,
                         column_spacing=6, row_spacing=6, homogeneous=False, hexpand=True)
        for c in summary:
            fb.append(c)
        card.append(fb)
        exp = Gtk.Expander(label="Details", expanded=False)
        exp.set_child(_detailed_preview_sections(pv))
        card.append(exp)
    elif not top_bits:
        card.append(chip("No changes right now", "emblem-ok-symbolic"))
    return card


def codex_models():
    """Models visible in local Codex CLI cache (if present)."""
    try:
        data = json.loads((Path.home() / ".codex/models_cache.json").read_text())
    except (OSError, ValueError):
        return []
    out = []
    for m in data.get("models", data) if isinstance(data, dict) else data:
        if isinstance(m, dict) and m.get("visibility", "list") == "list" and m.get("slug"):
            desc = (m.get("description") or "").split(".")[0]
            out.append((m["slug"], f"{m.get('display_name') or m['slug']} — {desc}" if desc else m["slug"]))
    return out


def combo(title, options, current, on_change, subtitle=None):
    """options: [(value, label)]"""
    row = Adw.ComboRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    row.set_model(Gtk.StringList.new([t for _, t in options]))
    row._vals = [v for v, _ in options]
    row._quiet = False
    row.set_selected(row._vals.index(current) if current in row._vals else 0)

    def _changed(r, _p):
        if not r._quiet and r.get_selected() < len(r._vals):
            on_change(r._vals[r.get_selected()])
    row.connect("notify::selected", _changed)
    return row


def set_combo_quiet(row, value):
    vals = getattr(row, "_vals", [])
    if value not in vals:
        return
    row._quiet = True
    row.set_selected(vals.index(value))
    row._quiet = False


def set_combo_options(row, options, current):
    """Update a ComboRow's option labels/values in place without triggering on_change."""
    row._quiet = True
    row._vals = [v for v, _ in options]
    row.set_model(Gtk.StringList.new([t for _, t in options]))
    row.set_selected(row._vals.index(current) if current in row._vals else 0)
    row._quiet = False


def app_image(icon_name, pixel_size=24):
    """Build a Gtk.Image supporting both themed icon names and absolute icon file paths."""
    icon = icon_name or "application-x-executable"
    if isinstance(icon, str) and icon.startswith("/") and Path(icon).is_file():
        img = Gtk.Image.new_from_file(icon)
        img.set_pixel_size(pixel_size)
        return img
    return Gtk.Image.new_from_icon_name(icon)


def switch(title, active, on_change, subtitle=None, icon=None):
    row = Adw.SwitchRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    if icon:
        row.add_prefix(app_image(icon))
    row.set_active(bool(active))
    row.connect("notify::active", lambda r, _p: on_change(r.get_active()))
    return row


def button(label, cb, style=None):
    b = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
    if style:
        b.add_css_class(style)
    b.connect("clicked", lambda *_: cb())
    return b


def add_search(expander, rows, show=True):
    """Search box at the top of a long ExpanderRow."""
    entry = Gtk.SearchEntry(placeholder_text="Search…", margin_top=6, margin_bottom=6,
                            margin_start=12, margin_end=12)

    def changed(e):
        q = e.get_text().strip().lower()
        for r in rows:
            r.set_visible(not q or q in r.get_title().lower())
    entry.connect("search-changed", changed)
    row = Gtk.ListBoxRow(activatable=False, selectable=False, child=entry)
    expander.add_row(row)
    row.set_visible(bool(show))
    return row


def toggle_in(lst, key, on):
    if on and key not in lst:
        lst.append(key)
    if not on and key in lst:
        lst.remove(key)


def state_buttons(current, on_change):
    """4-state segmented control for apps and services: awake · efficiency · throttle · sleep."""
    box = Gtk.Box(css_classes=["linked"], valign=Gtk.Align.CENTER)
    specs = [
        ("awake", "weather-clear-symbolic", "Awake (normal)"),
        ("efficiency", "power-profile-power-saver-symbolic", "Efficiency (idle CPU)"),
        ("throttle", "speedometer-symbolic", "Throttle (CPU cap)"),
        ("sleep", "weather-clear-night-symbolic", "Sleep (0% CPU)"),
    ]
    btns = {}
    first = None
    guard = {"busy": False}
    for st, icon, tip in specs:
        b = Gtk.ToggleButton(icon_name=icon, tooltip_text=tip, active=(st == current),
                             css_classes=[f"seg-{st}"])
        if first is None:
            first = b
        else:
            b.set_group(first)

        def _toggled(btn, st=st):
            if not guard["busy"] and btn.get_active():
                on_change(st)
        b.connect("toggled", _toggled)
        btns[st] = b
        box.append(b)

    def set_state(st):
        guard["busy"] = True
        for k, b in btns.items():
            b.set_active(k == st)
        guard["busy"] = False
    box.set_state = set_state
    return box


def prompt_name_dialog(parent, title, body, initial, on_confirm):
    """Lightweight dialog prompting for a profile name before saving."""
    d = Adw.AlertDialog(heading=title, body=body)
    d.add_response("cancel", "Cancel")
    d.add_response("ok", "Save")
    d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    d.set_default_response("ok")
    d.set_close_response("cancel")
    entry = Gtk.Entry(text=initial, hexpand=True)
    entry.set_activates_default(True)
    d.set_extra_child(entry)
    d.set_response_enabled("ok", bool(initial.strip()))
    entry.connect("changed", lambda e: d.set_response_enabled("ok", bool(e.get_text().strip())))

    def _resp(_d, resp):
        if resp == "ok":
            txt = entry.get_text().strip()
            if txt:
                on_confirm(txt)
    d.connect("response", _resp)
    d.present(parent)
    entry.grab_focus()
    entry.select_region(0, -1)


def bind_entry_autosave(entry, get_cur, on_save):
    """Save EntryRow on Apply OR on pause/focus loss; cancel timer on widget destroy."""
    pending = {"id": 0, "alive": True}

    def commit():
        if pending["id"]:
            GLib.Source.remove(pending["id"])
            pending["id"] = 0
        if not pending["alive"]:
            return
        txt = entry.get_text().strip()
        if txt != get_cur():
            on_save(txt)

    def on_changed(*_):
        if pending["id"]:
            GLib.Source.remove(pending["id"])
        pending["id"] = GLib.timeout_add(450, lambda: (commit(), False)[-1])

    def on_destroy(*_):
        pending["alive"] = False
        if pending["id"]:
            GLib.Source.remove(pending["id"])
            pending["id"] = 0

    entry.connect("apply", lambda *_: commit())
    entry.connect("changed", on_changed)
    entry.connect("destroy", on_destroy)
    fc = Gtk.EventControllerFocus()
    fc.connect("leave", lambda *_: commit())
    entry.add_controller(fc)


def draw_curve(area, cr, w, h, samples, names):
    """Last-hour battery power curve with gap splitting, gradient fill, and profile markers."""
    t1 = time.time()
    t0 = t1 - 3600
    samples = [s for s in (samples or []) if s[0] >= t0]
    if not samples:
        return
    fg = area.get_color()
    dark = Adw.StyleManager.get_default().get_dark()
    pad_l, pad_r, pad_b, pad_t = 38, 10, 18, 12
    top = max(5.0, math.ceil(max(s_[1] for s_ in samples) / 5) * 5)
    x = lambda t: pad_l + max(0.0, min(1.0, (t - t0) / 3600)) * (w - pad_l - pad_r)  # noqa: E731
    y = lambda v: pad_t + (1 - v / top) * (h - pad_t - pad_b)  # noqa: E731

    cr.set_line_width(1)
    cr.set_font_size(10)
    step = 5 if top <= 30 else 10
    for v in range(0, int(top) + 1, step):
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.14)
        cr.move_to(pad_l, y(v))
        cr.line_to(w - pad_r, y(v))
        cr.stroke()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.65)
        cr.move_to(4, y(v) + 3)
        cr.show_text(f"{v} W")

    for mins in (60, 45, 30, 15, 0):
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.65)
        tx = x(t1 - mins * 60) - (22 if mins == 0 else 10)
        cr.move_to(max(pad_l, tx), h - 3)
        cr.show_text(f"-{mins}m" if mins else "now")

    # Non-overlapping profile labels
    last_label_x = -999
    prev = None
    marker_col = (0.34, 0.82, 0.48) if dark else (0.15, 0.60, 0.35)
    for t, _w, prof in samples:
        if prev is None or prof != prev:
            px = x(t)
            if prev is not None:
                cr.set_source_rgba(*marker_col, 0.55)
                cr.move_to(px, pad_t)
                cr.line_to(px, h - pad_b)
                cr.stroke()
            if px - last_label_x >= 72 and px < w - 45:
                cr.set_source_rgba(*marker_col, 0.9)
                cr.move_to(px + 3, pad_t + 9)
                cr.show_text(names.get(prof, prof)[:14])
                last_label_x = px
        prev = prof

    # Continuous segments (split on >180s gaps from suspend/AC)
    segments, cur = [], []
    prev_t = None
    for t, v, _p in samples:
        if prev_t is not None and t - prev_t > 180:
            if cur:
                segments.append(cur)
                cur = []
        cur.append((x(t), y(v)))
        prev_t = t
    if cur:
        segments.append(cur)

    line_col = (0.38, 0.68, 0.98) if dark else (0.18, 0.48, 0.85)
    base_y = y(0)
    for seg in segments:
        if len(seg) >= 2:
            grad = cairo.LinearGradient(0, pad_t, 0, base_y)
            grad.add_color_stop_rgba(0, *line_col, 0.28)
            grad.add_color_stop_rgba(1, *line_col, 0.0)
            cr.set_source(grad)
            cr.move_to(seg[0][0], base_y)
            for px, py in seg:
                cr.line_to(px, py)
            cr.line_to(seg[-1][0], base_y)
            cr.close_path()
            cr.fill()

            cr.set_source_rgba(*line_col, 1.0)
            cr.set_line_width(2.0)
            for i, (px, py) in enumerate(seg):
                (cr.line_to if i else cr.move_to)(px, py)
            cr.stroke()
        else:
            cr.set_source_rgba(*line_col, 1.0)
            cr.arc(seg[0][0], seg[0][1], 2.5, 0, math.tau)
            cr.fill()

    if segments and segments[-1]:
        lx, ly = segments[-1][-1]
        cr.set_source_rgba(*line_col, 1.0)
        cr.arc(lx, ly, 3.2, 0, math.tau)
        cr.fill()
