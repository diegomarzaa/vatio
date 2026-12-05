"""Preferences dialog (interface, polling, alerts, advanced & terminal assistant)."""

import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from vatio import client, tweaks  # noqa: E402
from vatio.ui.widgets import (EFFORTS, EVERY_AC, EVERY_BAT, PANEL_MODES, PANEL_SCROLL_MODES,
                              UI_LOCATIONS, bind_entry_autosave, button, codex_models, combo, switch)  # noqa: E402


def show_preferences_dialog(win):
    """Open Preferences as a native Adw.PreferencesDialog."""
    c = win.cfg
    m = c["monitor"]
    a = c["ai"]
    dlg = Adw.PreferencesDialog(title="Preferences")
    adv_rows = []
    cmd_row_ref = {"row": None}

    def setc(k, v):
        c[k] = v
        win.save()

    def setm(k, v):
        m[k] = v
        win.save()

    def set_adv_local(on):
        for r in adv_rows:
            r.set_visible(bool(on))
        if cmd_row_ref["row"] is not None:
            cmd_row_ref["row"].set_visible(bool(on) or a.get("provider") == "custom")

    # ------------------------------------------------------------ Interface & Alerts
    p1 = Adw.PreferencesPage(title="Interface and Alerts", icon_name="preferences-system-symbolic")

    g_bar = Adw.PreferencesGroup(title="Menu and Indicator")
    loc = c.get("ui_location", "quick")
    label_row = combo("Top bar label", PANEL_MODES, c.get("panel_label"), lambda v: setc("panel_label", v),
                      "Optional live reading shown beside the panel icon")
    scroll_row = combo("Scroll on panel icon", PANEL_SCROLL_MODES, c.get("panel_scroll", "none"),
                       lambda v: setc("panel_scroll", v))
    scroll_row.set_visible(loc == "panel")
    g_bar.add(combo(
        "Show in", UI_LOCATIONS, loc,
        lambda v: (setc("ui_location", v), scroll_row.set_visible(v == "panel")),
        "Quick Settings integrates with GNOME's system menu; Top Bar Icon adds a dedicated menu"))
    g_bar.add(label_row)
    g_bar.add(scroll_row)
    p1.add(g_bar)

    g_chk = Adw.PreferencesGroup(title="Polling interval",
                                 description="Updates live while the menu or main window is open.")
    g_chk.add(combo("On battery", EVERY_BAT, m.get("interval_battery", 30), lambda v: setm("interval_battery", v)))
    g_chk.add(combo("Plugged in", EVERY_AC, m.get("interval_ac", 120), lambda v: setm("interval_ac", v)))
    p1.add(g_chk)

    g_al = Adw.PreferencesGroup(title="Alerts")
    g_al.add(switch("Discrete GPU awake", m.get("alert_dgpu"), lambda v: setm("alert_dgpu", v)))
    g_al.add(switch("High power draw", m.get("alert_power"), lambda v: setm("alert_power", v)))
    g_al.add(switch("Low RAM", m.get("alert_ram"), lambda v: setm("alert_ram", v)))
    g_al.add(switch("App crashes", m.get("alert_crash"), lambda v: setm("alert_crash", v)))
    p1.add(g_al)

    g_av = Adw.PreferencesGroup(title="Advanced")
    g_av.add(switch("Show advanced options", c.get("show_advanced"),
                    lambda v: (setc("show_advanced", v), set_adv_local(v), win.set_advanced(v))))
    ram = Adw.SpinRow.new_with_range(2, 30, 1)
    ram.set_title("Low RAM threshold (%)")
    ram.set_value(m.get("ram_alert_pct", 8))
    ram.connect("notify::value", lambda r, _p: setm("ram_alert_pct", int(r.get_value())))
    helper_row = Adw.ActionRow(
        title="System helper",
        subtitle="Installed" if tweaks.helper_available() else "Not installed — run install.sh or install the system package",
    )
    for r in (ram, helper_row):
        adv_rows.append(r)
        r.set_visible(bool(c.get("show_advanced")))
        g_av.add(r)
    p1.add(g_av)
    dlg.add(p1)

    # ------------------------------------------------------------ Assistant
    p2 = Adw.PreferencesPage(title="Assistant", icon_name="utilities-terminal-symbolic")

    def save_ai(k, v, prov=False):
        (a["providers"][a["provider"]] if prov else a)[k] = v
        win.save()

    ai_dep_groups = []

    def sync_ai_sensitive():
        en = bool(a.get("enabled"))
        for w in ai_dep_groups:
            w.set_sensitive(en)
        win.sync_ai_visibility()

    g_ai = Adw.PreferencesGroup(
        description="Opens your terminal CLI in ~/.local/state/vatio with context.json. "
                    "It acts via the vatio CLI and you approve every command.")
    g_ai.add(switch("Enabled", a.get("enabled"),
                    lambda v: (save_ai("enabled", v), sync_ai_sensitive())))
    provs = [(k, v.get("label", k)) for k, v in a["providers"].items()]
    prov_row = combo("Provider", provs, a.get("provider"), lambda v: (save_ai("provider", v), fill_provider()))
    ai_dep_groups.append(prov_row)
    g_ai.add(prov_row)
    p2.add(g_ai)

    gp = Adw.PreferencesGroup()
    ai_dep_groups.append(gp)
    prov_rows = []

    def fill_provider():
        for r in prov_rows:
            gp.remove(r)
        prov_rows.clear()
        cmd_row_ref["row"] = None
        cur_prov = a.get("provider", "codex")
        p = a["providers"].get(cur_prov, {})
        models = codex_models() if cur_prov == "codex" else []
        if models:
            models = [("", "Default (from CLI config)")] + models
            if p.get("model") and p["model"] not in [mm for mm, _ in models]:
                models.insert(1, (p["model"], p["model"]))
            prov_rows.append(combo("Model", models, p.get("model", ""), lambda v: save_ai("model", v, True)))
        else:
            model = Adw.EntryRow(title="Model (blank = CLI default)", text=p.get("model", ""), show_apply_button=True)
            bind_entry_autosave(model, lambda: p.get("model", ""), lambda v: save_ai("model", v, True))
            prov_rows.append(model)

        effort_row = combo("Reasoning effort", [(e, e) for e in EFFORTS], p.get("effort", "medium"),
                           lambda v: save_ai("effort", v, True))
        effort_row.set_visible("{effort}" in p.get("command", ""))
        prov_rows.append(effort_row)

        cmd = Adw.EntryRow(title="Command", text=p.get("command", ""), show_apply_button=True)
        cmd.set_tooltip_text("{model} {effort} {prompt} {context_file} {dir} {no_mcp}")

        def on_cmd_save(v):
            save_ai("command", v, True)
            effort_row.set_visible("{effort}" in v)

        bind_entry_autosave(cmd, lambda: p.get("command", ""), on_cmd_save)
        cmd.set_visible(bool(c.get("show_advanced")) or cur_prov == "custom")
        cmd_row_ref["row"] = cmd
        prov_rows.append(cmd)
        for r in prov_rows:
            gp.add(r)

    fill_provider()
    p2.add(gp)

    g2 = Adw.PreferencesGroup()
    ai_dep_groups.append(g2)
    term = Adw.EntryRow(title="Terminal (blank = auto-detect)", text=a.get("terminal", ""), show_apply_button=True)
    term.set_tooltip_text("Command prefix before /bin/sh, e.g. 'ptyxis --', 'kgx --', or 'gnome-terminal --'")
    bind_entry_autosave(term, lambda: a.get("terminal", ""), lambda v: save_ai("terminal", v))
    term.set_visible(bool(c.get("show_advanced")))
    adv_rows.append(term)
    g2.add(term)
    g2.add(switch("Auto-open on every alert", a.get("analyze_alerts"),
                  lambda v: save_ai("analyze_alerts", v),
                  "Launches a terminal when an alert triggers (uses tokens)"))

    opener = Adw.ActionRow(title="Launch assistant")
    open_btn = button("Open now", lambda: None)

    def open_now():
        open_btn.set_sensitive(False)
        dlg.add_toast(Adw.Toast(title="Opening assistant…", timeout=2))

        def work():
            err = client.open_ui("assistant")

            def after():
                open_btn.set_sensitive(True)
                if err:
                    dlg.add_toast(Adw.Toast(title=f"Could not launch: {err}", timeout=4))
                return False
            GLib.idle_add(after)
        threading.Thread(target=work, daemon=True).start()

    open_btn.connect("clicked", lambda *_: open_now())
    opener.add_suffix(open_btn)
    g2.add(opener)
    p2.add(g2)
    dlg.add(p2)

    sync_ai_sensitive()
    dlg.present(win)
