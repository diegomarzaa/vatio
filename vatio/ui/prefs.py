"""Preferences dialog (interface, polling, alerts, assistant, and system/provider audit)."""

import json
import threading
from xml.sax.saxutils import escape

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from vatio import client, doctor, quirks, tweaks  # noqa: E402
from vatio.ui.widgets import (
    EFFORTS, EVERY_AC, EVERY_BAT, OLED_MODES, PANEL_MODES, PANEL_SCROLL_MODES,
    UI_LOCATIONS, bind_entry_autosave, button, codex_models, combo, switch,
)  # noqa: E402


def _copy_clipboard(dlg, text, toast_msg):
    disp = Gdk.Display.get_default()
    if disp:
        disp.get_clipboard().set(text)
        dlg.add_toast(Adw.Toast(title=toast_msg, timeout=3))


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
    g_al.add(switch("Abnormal suspend drain", m.get("alert_suspend_drain", True),
                    lambda v: setm("alert_suspend_drain", v)))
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
        subtitle="Installed" if tweaks.helper_available() else "Not installed — only needed for sysfs fallback / kernel audit applies",
    )
    for r in (ram, helper_row):
        adv_rows.append(r)
        r.set_visible(bool(c.get("show_advanced")))
        g_av.add(r)
    p1.add(g_av)
    dlg.add(p1)

    # ------------------------------------------------------------ System, Providers & Audit
    p_sys = Adw.PreferencesPage(title="System", icon_name="computer-symbolic")

    g_tools = Adw.PreferencesGroup(
        title="Active Power Tools",
        description="Vatio detects existing Linux power daemons and delegates or steps aside cleanly.",
    )
    g_prov = Adw.PreferencesGroup(title="Providers")
    g_hw = Adw.PreferencesGroup(title="Hardware and Display")
    g_hw.add(combo(
        "Display panel type", OLED_MODES, c.get("oled_display"),
        lambda v: setc("oled_display", v),
        "Used to enable Dark Style power saving in Max Saver and Task Templates",
    ))
    from vatio.providers.systemd_apps import ecores_cpus
    if ecores_cpus():
        g_hw.add(switch(
            "Pin Efficiency apps to E-cores", c.get("pin_efficient_to_ecores", True),
            lambda v: setc("pin_efficient_to_ecores", v),
            "Intel hybrid CPU detected: keeps Efficiency apps on efficiency cores",
        ))

    g_audit = Adw.PreferencesGroup(
        title="Kernel Power Audit",
        description="Read-only inspection. For permanent kernel policies, Vatio recommends installing TLP + tlp-pd.",
    )
    g_audit.add(switch(
        "Allow applying low-risk kernel tweaks",
        c.get("advanced_kernel_tweaks", False),
        lambda v: (setc("advanced_kernel_tweaks", v), populate_system_bg()),
        "Disabled by default: never changes ASPM, PCI, or USB policies without explicit opt-in",
    ))

    g_diag = Adw.PreferencesGroup(title="Diagnostics")
    doc_row = Adw.ActionRow(title="Integration doctor", subtitle="Providers, active daemons, conflicts, and capabilities")
    doc_btn = button("Copy output", lambda: _copy_doc())
    doc_row.add_suffix(doc_btn)
    rep_row = Adw.ActionRow(title="Anonymous savings report", subtitle="Hardware model, profile medians, and experiment results (no personal data)")
    rep_btn = button("Copy JSON", lambda: _copy_report())
    rep_row.add_suffix(rep_btn)
    g_diag.add(doc_row)
    g_diag.add(rep_row)

    for grp in (g_tools, g_prov, g_hw, g_audit, g_diag):
        p_sys.add(grp)
    dlg.add(p_sys)

    sys_dyn = {"tools": [], "prov": [], "hw": [], "audit": [], "doc": None}
    dlg_alive = {"open": True}
    dlg.connect("closed", lambda *_: dlg_alive.__setitem__("open", False))

    def _clear(grp, lst):
        for r in lst:
            grp.remove(r)
        lst.clear()

    def _copy_doc():
        def work():
            txt = doctor.format_doctor_text(sys_dyn["doc"] or client.doctor_report())
            GLib.idle_add(lambda: (_copy_clipboard(dlg, txt, "Copied vatio doctor output"), False)[-1])
        threading.Thread(target=work, daemon=True).start()

    def _copy_report():
        def work():
            txt = json.dumps(quirks.build_anonymous_report(), indent=2, ensure_ascii=False)
            GLib.idle_add(lambda: (_copy_clipboard(dlg, txt, "Copied anonymous savings report"), False)[-1])
        threading.Thread(target=work, daemon=True).start()

    def _run_tweak_test(btn, key, val):
        btn.set_sensitive(False)
        btn.set_label("Testing…")
        dlg.add_toast(Adw.Toast(title=f"Measuring {tweaks.TWEAKS[key]['label']} (~15 s)…", timeout=4))

        def work():
            res = client.test_tweak(key, val)

            def done():
                if btn.get_parent() is not None:
                    btn.set_sensitive(True)
                    btn.set_label("Test")
                if res.get("error"):
                    dlg.add_toast(Adw.Toast(title=res["error"], timeout=4))
                else:
                    dlg.add_toast(Adw.Toast(
                        title=f"{tweaks.TWEAKS[key]['label']}: {res['delta_w']:+.2f} W ({res['verdict']}, reverted)",
                        timeout=5,
                    ))
                    populate_system_bg()
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    def populate_system_bg():
        def work():
            doc = client.doctor_report()
            aud = client.kernel_audit()

            def apply():
                if not dlg_alive["open"]:
                    return False
                sys_dyn["doc"] = doc
                _clear(g_tools, sys_dyn["tools"])
                _clear(g_prov, sys_dyn["prov"])
                _clear(g_hw, sys_dyn["hw"])
                _clear(g_audit, sys_dyn["audit"])

                tools = doc.get("tools", [])
                if not tools:
                    r = Adw.ActionRow(title="No external power daemons detected",
                                      subtitle="Consider power-profiles-daemon or TLP + tlp-pd")
                    g_tools.add(r)
                    sys_dyn["tools"].append(r)
                else:
                    for t in tools:
                        owns = f" · Owns: {', '.join(t['owns'])}" if t.get("owns") else ""
                        r = Adw.ActionRow(title=escape(t["label"]), subtitle=escape(f"{t['role']}{owns}"))
                        g_tools.add(r)
                        sys_dyn["tools"].append(r)
                for rec in doc.get("recommendations", []):
                    r = Adw.ActionRow(title=escape(rec["title"]), subtitle=escape(rec["body"]))
                    r.add_prefix(Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
                    g_tools.add(r)
                    sys_dyn["tools"].append(r)

                for p in doc.get("providers", []):
                    caps = ", ".join(p.get("capabilities") or [])
                    notes = " · ".join(p.get("notes") or [])
                    sub = f"Owner: {p['owner']}"
                    if p.get("version"):
                        sub += f" (v{p['version']})"
                    if caps:
                        sub += f" · {caps}"
                    if notes:
                        sub += f" · {notes}"
                    r = Adw.ActionRow(title=escape(p["domain"].replace("_", " ").title()), subtitle=escape(sub))
                    g_prov.add(r)
                    sys_dyn["prov"].append(r)

                caps = doc.get("capabilities", {})
                if doc.get("quirk"):
                    qr = Adw.ActionRow(title=escape(f"Matched hardware quirk: {doc['quirk']['label']}"),
                                       subtitle=escape(doc["quirk"]["id"]))
                    g_hw.add(qr)
                    sys_dyn["hw"].append(qr)
                uc = caps.get("uclamp", {})
                if uc:
                    ur = Adw.ActionRow(title="Scheduler uclamp / capabilities", subtitle=escape(uc.get("note", "")))
                    g_hw.add(ur)
                    sys_dyn["hw"].append(ur)

                for it in aud:
                    bits = [f"Current: {it['current_text']}", f"Recommended: {it['recommended_text']}",
                            f"Impact: {it['expected_impact']}", f"Risk: {it['risk']}"]
                    if it.get("managed_by"):
                        bits.append(f"Managed by {it['managed_by']}")
                    if it.get("measured"):
                        mrec = it["measured"]
                        bits.append(f"Measured: {mrec['delta_w']:+.2f} W ({mrec['verdict']})")
                    r = Adw.ActionRow(title=escape(it["label"]), subtitle=escape(" · ".join(bits)))
                    r.set_tooltip_text(it.get("note", ""))
                    if it["status"] not in ("unsupported", "managed") and it.get("recommended") is not None:
                        tb = button("Test", lambda: None)
                        tb.set_tooltip_text("Run a reversible 15 s A/B battery wattage test")
                        tb.connect("clicked", lambda b, k=it["key"], v=it["recommended"]: _run_tweak_test(b, k, v))
                        r.add_suffix(tb)
                    g_audit.add(r)
                    sys_dyn["audit"].append(r)
                return False
            GLib.idle_add(apply)
        threading.Thread(target=work, daemon=True).start()

    populate_system_bg()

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
