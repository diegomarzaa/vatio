"""Main Vatio window (Adw.ApplicationWindow + NavigationSplitView, GTK 4 + Libadwaita 1.5)."""

import copy
import os
import subprocess
import threading
import time
from xml.sax.saxutils import escape

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from vatio import __version__, actions, client, core, tweaks  # noqa: E402
from vatio.config import (CONFIG_FILE, DEFAULT_PROFILE, LEVEL_LABELS, LEVELS, TASK_TEMPLATES,
                          load_config, normalize_level, save_config)  # noqa: E402
from vatio.monitor import profile_power_stats  # noqa: E402
from vatio.names import app_icon, app_label  # noqa: E402
from vatio.suspend import SuspendTracker  # noqa: E402
from vatio.ui.prefs import show_preferences_dialog  # noqa: E402
from vatio.ui.widgets import (CHARGE, CONTAINER_MODES, CSS, IDLE, LEVEL_DESC, LOW_BAT_PCT,
                              MIN_DELAY, OTHERS_MODES, PROFILE_ICONS, PULSE_EVERY, THROTTLE,
                              add_search, app_image, bind_entry_autosave, button, combo, draw_curve,
                              fmt_mem, preview_box, prompt_name_dialog, set_combo_options,
                              set_combo_quiet, state_buttons, switch, toggle_in)  # noqa: E402

NAV_ITEMS = [
    ("overview", "Overview", "battery-good-symbolic"),
    ("profiles", "Profiles", "view-list-symbolic"),
    ("apps", "Apps & Docker", "application-x-executable-symbolic"),
    ("automation", "Automation", "preferences-system-time-symbolic"),
]
TOUCH_SEC = 2.5

SHORTCUTS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<interface>
  <object class="GtkShortcutsWindow" id="shortcuts">
    <property name="modal">1</property>
    <child>
      <object class="GtkShortcutsSection">
        <property name="section-name">shortcuts</property>
        <child>
          <object class="GtkShortcutsGroup">
            <property name="title">General</property>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="title">Search apps and containers</property>
                <property name="accelerator">&lt;Control&gt;f</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="title">New profile</property>
                <property name="accelerator">&lt;Control&gt;n</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="title">Refresh live state</property>
                <property name="accelerator">F5</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="title">Preferences</property>
                <property name="accelerator">&lt;Control&gt;comma</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="title">Keyboard shortcuts</property>
                <property name="accelerator">&lt;Control&gt;question</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="title">Close window</property>
                <property name="accelerator">&lt;Control&gt;w</property>
              </object>
            </child>
          </object>
        </child>
      </object>
    </child>
  </object>
</interface>"""


def _fmt_w(w):
    return f"{w:.1f} W" if w is not None else "— W"


def _fmt_h(h):
    if not h:
        return ""
    hh, mm = int(h), int(round((h - int(h)) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{hh}h {mm}m" if hh else f"{mm}m"


def _fmt_mins(mins):
    if mins < 0:
        return "indefinite"
    if mins >= 60:
        h, m = divmod(mins, 60)
        return f"{h}h {m}m" if m else f"{h}h"
    return f"{mins}m"


def _cfg_mtime():
    try:
        return os.path.getmtime(CONFIG_FILE)
    except OSError:
        return 0.0


def _app_state(a):
    return a.get("state") or (
        "sleep" if a.get("frozen")
        else ("efficiency" if a.get("efficient") else ("throttle" if a.get("throttled") else "awake"))
    )


def _app_subtitle(a):
    mem = fmt_mem(a.get("ram_mb", 0))
    st = _app_state(a)
    w = f"≈ {a['est_watts']:.1f} W" if a.get("est_watts", 0) >= 0.1 else ""
    if st == "sleep":
        return f"Asleep · {mem}"
    if st == "efficiency":
        parts = ["Efficiency", w, mem, f"{a['cpu']}% CPU"]
        return " · ".join(p for p in parts if p)
    if st == "throttle":
        parts = ["Throttled", w, mem, f"{a['cpu']}% CPU"]
        return " · ".join(p for p in parts if p)
    parts = [w, mem, f"{a['cpu']}% CPU"]
    return " · ".join(p for p in parts if p)


class VatioWindow(Adw.ApplicationWindow):
    def __init__(self, app, profile_id=None, page_id=None):
        super().__init__(application=app, title="Vatio", default_width=940, default_height=690,
                         width_request=360, height_request=294)
        css = Gtk.CssProvider()
        css.load_from_data(CSS, -1)
        Gtk.StyleContext.add_provider_for_display(self.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.cfg = load_config()
        self._cfg_mtime = _cfg_mtime()
        self.live_state = client.state()
        self.power_samples = client.power_history() if self.live_state else []
        self.groups = {} if self.live_state else core.apps_grouped()
        self.containers = []
        self.adv_widgets = []
        self._apps_sig = None
        self._app_rows = {}
        self._app_filter = "all"
        self._docker_top_rows = []
        self._docker_rows = {}
        self._banner_refs = []
        self._touched = {}
        self._poll_id = 0

        self._register_actions()
        self._install_shortcuts()

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        self.split = Adw.NavigationSplitView()
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 680sp"))
        bp.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(bp)

        # --- Sidebar (GNOME Circle style: primary menu + clear Assistant row at footer)
        side_bar = Adw.HeaderBar()
        primary_menu = Gio.Menu()
        primary_menu.append("Preferences", "win.preferences")
        primary_menu.append("Keyboard Shortcuts", "win.shortcuts")
        sec = Gio.Menu()
        sec.append("About Vatio", "win.about")
        primary_menu.append_section(None, sec)
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=primary_menu, tooltip_text="Main Menu")
        side_bar.pack_end(menu_btn)

        self.sidebar_list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.sidebar_rows = {}
        for pid, label, icon in NAV_ITEMS:
            box = Gtk.Box(spacing=10, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
            box.append(Gtk.Image.new_from_icon_name(icon))
            box.append(Gtk.Label(label=label, xalign=0))
            row = Gtk.ListBoxRow(child=box)
            row._page_id = pid
            self.sidebar_rows[pid] = row
            self.sidebar_list.append(row)

        ai_box = Gtk.Box(spacing=10)
        ai_box.append(Gtk.Image.new_from_icon_name("utilities-terminal-symbolic"))
        ai_box.append(Gtk.Label(label="AI Assistant", xalign=0, hexpand=True))
        self._ai_foot_btn = Gtk.Button(child=ai_box, css_classes=["flat", "vatio-sidebar-ai"],
                                       tooltip_text="Open AI assistant in your terminal")
        self._ai_foot_btn.connect("clicked", lambda *_: self.open_assistant())

        self.sidebar_foot = Gtk.Label(xalign=0, css_classes=["vatio-sidebar-foot"])
        self.sidebar_foot.set_ellipsize(3)  # Pango.EllipsizeMode.END

        foot_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        foot_wrap.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        foot_wrap.append(self._ai_foot_btn)
        foot_wrap.append(self.sidebar_foot)

        side_tv = Adw.ToolbarView()
        side_tv.add_top_bar(side_bar)
        side_tv.set_content(Gtk.ScrolledWindow(child=self.sidebar_list, vexpand=True))
        side_tv.add_bottom_bar(foot_wrap)
        self.split.set_sidebar(Adw.NavigationPage(title="Vatio", child=side_tv))

        # --- Content NavigationView
        self.nav_view = Adw.NavigationView()
        self.split.set_content(Adw.NavigationPage(title="Vatio", child=self.nav_view))
        self.toast_overlay.set_child(self.split)

        self.sync_ai_visibility()

        start = "profiles" if profile_id else (page_id if page_id in self.sidebar_rows else "overview")
        self.current_page_id = start
        self.sidebar_list.select_row(self.sidebar_rows[start])
        self.sidebar_list.connect("row-selected", self._on_nav_select)
        self.sidebar_list.connect("row-activated", self._on_nav_activate)
        self._load_page(start)

        if profile_id or page_id:
            self.split.set_show_content(True)
        if profile_id:
            p = next((x for x in self.cfg["profiles"] if x["id"] == profile_id and not x.get("builtin")), None)
            if p:
                self.edit_profile(p)

        self._update_sidebar_foot()
        self._dark_id = Adw.StyleManager.get_default().connect("notify::dark", lambda *_: self._redraw_curve())
        self._poll_id = GLib.timeout_add_seconds(4, self._bg_poll)
        self.connect("close-request", self._on_close)
        threading.Thread(target=self._on_window_open_bg, daemon=True).start()

    def _on_window_open_bg(self):
        client.set_window_active(True)
        if self.live_state is None:
            st = client.state()
            hist = client.power_history() if st else []
            ctrs = core.list_containers() if not st and core.docker_available() else []

            def done():
                self.containers = ctrs
                if st is not None:
                    self.live_state = st
                    self.power_samples = hist
                    self._load_page(self.current_page_id)
                elif self.current_page_id == "apps":
                    self._populate_apps_view()
                self._update_sidebar_foot()
                return False
            GLib.idle_add(done)

    def _register_actions(self):
        def add(name, fn):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", lambda *_: fn())
            self.add_action(act)

        add("preferences", lambda: show_preferences_dialog(self))
        add("shortcuts", self._show_shortcuts_dialog)
        add("about", self._show_about_dialog)
        add("keep-awake-4h", lambda: self.run_action(
            {"type": "work_screen_off", "minutes": 240, "blank": True}, "Keep awake active (4h, screen off)"))
        add("keep-awake-1h", lambda: self.run_action(
            {"type": "work_screen_off", "minutes": 60, "blank": True}, "Keep awake active (1h, screen off)"))
        add("keep-awake-on-2h", lambda: self.run_action(
            {"type": "work_screen_off", "minutes": 120, "blank": False}, "Keep awake active (2h, screen on)"))

        apply_act = Gio.SimpleAction.new("apply-profile", GLib.VariantType.new("s"))
        apply_act.connect("activate", lambda _a, param: self.apply(param.get_string()))
        self.add_action(apply_act)

        tpl_act = Gio.SimpleAction.new("create-template", GLib.VariantType.new("s"))
        tpl_act.connect("activate", lambda _a, param: self.new_from_template(param.get_string()))
        self.add_action(tpl_act)

        self._ka_menu = Gio.Menu()
        self._ka_menu.append("Keep awake + screen off · 4h", "win.keep-awake-4h")
        self._ka_menu.append("Keep awake + screen off · 1h", "win.keep-awake-1h")
        self._ka_menu.append("Keep awake (screen on) · 2h", "win.keep-awake-on-2h")

    def _install_shortcuts(self):
        sc = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)

        def reg(accel, fn):
            sc.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string(accel),
                Gtk.CallbackAction.new(lambda *_: (fn(), True)[-1])))

        reg("<Control>comma", lambda: show_preferences_dialog(self))
        reg("<Control>question", self._show_shortcuts_dialog)
        reg("<Control><Shift>slash", self._show_shortcuts_dialog)
        reg("<Control>w", self.close)
        reg("<Control>q", self.close)
        reg("<Control>n", lambda: (self.select_page("profiles"), self.new_profile()))
        reg("<Control>f", self._focus_search)
        reg("F5", self._manual_refresh)
        reg("<Control>r", self._manual_refresh)
        self.add_controller(sc)

    def _show_shortcuts_dialog(self):
        b = Gtk.Builder.new_from_string(SHORTCUTS_XML, -1)
        w = b.get_object("shortcuts")
        w.set_transient_for(self)
        w.present()

    def _show_about_dialog(self):
        d = Adw.AboutDialog(
            application_name="Vatio",
            application_icon="vatio",
            developer_name="Diego Marzá Fuertes",
            version=__version__,
            license_type=Gtk.License.GPL_3_0,
            website="https://github.com/diegomarzaa/vatio",
            issue_url="https://github.com/diegomarzaa/vatio/issues",
            comments="Reversible battery-saving profiles for GNOME.",
        )
        d.present(self)

    def _focus_search(self):
        if self.current_page_id != "apps":
            self.select_page("apps")
        if hasattr(self, "_apps_sbar") and hasattr(self, "_apps_search_entry"):
            self._apps_sbar.set_search_mode(True)
            self._apps_search_entry.grab_focus()

    def _manual_refresh(self):
        threading.Thread(target=self._poll_once, args=(True,), daemon=True).start()

    def navigate_to(self, profile_id=None, page_id=None):
        self.split.set_show_content(True)
        if profile_id:
            self.select_page("profiles")
            p = next((x for x in self.cfg["profiles"] if x["id"] == profile_id and not x.get("builtin")), None)
            if p:
                self.edit_profile(p)
        elif page_id and page_id in self.sidebar_rows:
            self.select_page(page_id)

    def sync_ai_visibility(self):
        en = bool(self.cfg["ai"].get("enabled"))
        self._ai_foot_btn.set_visible(en)

    def _on_close(self, *_):
        if self._poll_id:
            GLib.Source.remove(self._poll_id)
            self._poll_id = 0
        if getattr(self, "_dark_id", 0):
            Adw.StyleManager.get_default().disconnect(self._dark_id)
            self._dark_id = 0
        threading.Thread(target=lambda: client.set_window_active(False), daemon=True).start()
        return False

    def save(self):
        save_config(self.cfg)
        self._cfg_mtime = _cfg_mtime()

    def toast(self, text, action_label=None, on_action=None, timeout=3):
        t = Adw.Toast(title=text, timeout=timeout)
        if action_label and on_action:
            t.set_button_label(action_label)
            t.connect("button-clicked", lambda *_: on_action())
        self.toast_overlay.add_toast(t)

    def set_advanced(self, on):
        self.adv_widgets = [w for w in self.adv_widgets if w.get_parent() is not None]
        for w in self.adv_widgets:
            if isinstance(w, Adw.ExpanderRow):
                w.set_expanded(bool(on))
            else:
                w.set_visible(bool(on))

    def _touch(self, key):
        self._touched[key] = time.time()

    def _fresh(self, key):
        return time.time() - self._touched.get(key, 0.0) > TOUCH_SEC

    def run_action(self, action, ok_text=None, touch_key=None):
        if touch_key:
            self._touch(touch_key)

        def work():
            try:
                err = client.call(action)
            except Exception as e:  # noqa: BLE001
                err = str(e)
            st = client.state()

            def done():
                if err and touch_key:
                    self._touched.pop(touch_key, None)
                if st is not None:
                    self.live_state = st
                if err:
                    self.toast(f"Notice: {err[:160]}", timeout=4)
                elif ok_text:
                    self.toast(ok_text)
                self._sync_live_views()
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    def open_assistant(self, kind="assistant"):
        self._ai_foot_btn.set_sensitive(False)
        self.toast("Opening assistant…", timeout=2)

        def work():
            err = client.open_ui(kind)

            def after():
                self._ai_foot_btn.set_sensitive(True)
                if err:
                    self.toast(f"Could not launch assistant: {err}", timeout=4)
                return False
            GLib.idle_add(after)
        threading.Thread(target=work, daemon=True).start()

    def known_apps(self):
        keys = {a["key"] for a in (self.live_state or {}).get("apps", []) if a.get("kind") == "app"}
        keys |= {k for k, g in self.groups.items() if g["kind"] == "app"}
        for p in self.cfg["profiles"]:
            keys |= set(p.get("keep_apps", [])) | set(p.get("freeze_apps", []))
        keys |= set(self.cfg.get("protected_apps", [])) | set(self.cfg["monitor"].get("sleep_minimized_apps", []))
        keys |= set(self.cfg["monitor"].get("pulse_apps", []))
        return sorted(keys, key=lambda k: app_label(k).lower())

    def known_services(self):
        keys = {a["key"] for a in (self.live_state or {}).get("apps", []) if a.get("kind") != "app"}
        keys |= {k for k, g in self.groups.items() if g["kind"] == "service"}
        for p in self.cfg["profiles"]:
            keys |= set(p.get("freeze_services", []))
        return sorted(keys, key=lambda k: app_label(k).lower())

    def _known_containers(self):
        s_ctrs = (self.live_state or {}).get("containers")
        return s_ctrs if s_ctrs is not None else self.containers

    def app_switches(self, expander, keys, lst, save=None, on_change=None):
        save = save or self.save
        rows = []
        add_search(expander, rows, show=len(keys) >= 8)
        for k in keys:
            def cb(on, k=k):
                toggle_in(lst, k, on)
                save()
                if on_change:
                    on_change()
            r = switch(app_label(k), k in lst, cb, icon=app_icon(k))
            rows.append(r)
            expander.add_row(r)
        return rows

    # ------------------------------------------------------------ navigation & live refresh

    def _on_nav_select(self, _lb, row):
        if row is None or row._page_id == self.current_page_id:
            return
        self.select_page(row._page_id)
        self.split.set_show_content(True)

    def _on_nav_activate(self, _lb, row):
        if row is None:
            return
        if row._page_id == self.current_page_id and len(self.nav_view.get_navigation_stack()) > 1:
            self._load_page(row._page_id)
        self.split.set_show_content(True)

    def select_page(self, pid):
        self.current_page_id = pid
        if self.sidebar_list.get_selected_row() is not self.sidebar_rows[pid]:
            self.sidebar_list.select_row(self.sidebar_rows[pid])
        self._load_page(pid)

    def _make_banner(self):
        b = Adw.Banner()
        b.connect("button-clicked", self._on_banner_click)
        self._banner_refs = [x for x in self._banner_refs if x.get_parent() is not None] + [b]
        self._apply_banner(b)
        return b

    def _apply_banner(self, b):
        s = self.live_state
        if s is None:
            b.set_title("Vatio background service is stopped")
            b.set_button_label("Start")
            b.set_revealed(True)
            b._kind = "offline"
        elif (self.cfg["monitor"].get("alert_dgpu", True)
              and s.get("dgpu", {}).get("awake") and s.get("battery", {}).get("on_battery")):
            vendor = s["dgpu"].get("vendor", "Discrete")
            users = ", ".join(app_label(u.lower()) for u in s["dgpu"].get("users", [])) or "system process"
            b.set_title(f"{vendor} GPU awake on battery ({users})")
            if self.cfg["ai"].get("enabled"):
                b.set_button_label("Diagnose")
                b._kind = "dgpu"
            else:
                b.set_button_label("Dismiss")
                b._kind = "dgpu_dismiss"
            b.set_revealed(True)
        elif s.get("modified"):
            b.set_title(f"Active state: {s.get('mode_label', 'Custom')}")
            b.set_button_label("Save profile")
            b.set_revealed(True)
            b._kind = "modified"
        else:
            b.set_revealed(False)
            b._kind = None

    def _on_banner_click(self, b):
        k = getattr(b, "_kind", None)
        if k == "offline":
            self._start_daemon()
        elif k == "dgpu":
            self.open_assistant("assistant_dgpu")
        elif k == "dgpu_dismiss":
            self.run_action({"type": "dismiss_alert", "dgpu": True})
        elif k == "modified":
            self.prompt_save_current()

    def _start_daemon(self):
        def work():
            r = subprocess.run(["systemctl", "--user", "start", "vatio.service"], capture_output=True, text=True)
            err = r.stderr.strip() if r.returncode != 0 else None
            st = client.state() if not err else None

            def done():
                if err:
                    self.toast(f"Could not start: {err}", timeout=4)
                else:
                    self.live_state = st
                    self.power_samples = client.power_history()
                    self._load_page(self.current_page_id)
                    threading.Thread(target=lambda: client.set_window_active(True), daemon=True).start()
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    def _load_page(self, pid):
        builders = {
            "overview": self._build_overview_page,
            "profiles": self._build_profiles_page,
            "apps": self._build_apps_page,
            "automation": self._build_automation_page,
        }
        page = builders[pid]()
        self.nav_view.replace([page])

    def _poll_once(self, notify=False):
        st = client.state()
        hist = client.power_history() if self.current_page_id == "overview" else self.power_samples
        GLib.idle_add(self._on_poll_done, st, hist, notify)

    def _bg_poll(self):
        if not self.get_visible():
            return True
        threading.Thread(target=self._poll_once, args=(False,), daemon=True).start()
        return True

    def _on_poll_done(self, st, hist, notify=False):
        mt = _cfg_mtime()
        if mt and mt != self._cfg_mtime and len(self.nav_view.get_navigation_stack()) <= 1:
            self.cfg = load_config()
            self._cfg_mtime = mt
            self.sync_ai_visibility()
        was_none = self.live_state is None
        self.live_state = st
        self.power_samples = hist
        if was_none and st is not None and self.current_page_id in ("overview", "apps"):
            self._load_page(self.current_page_id)
            return False
        self._sync_live_views()
        if notify:
            self.toast("Refreshed")
        return False

    def _sync_live_views(self):
        self._update_sidebar_foot()
        for b in list(self._banner_refs):
            if b.get_parent() is not None:
                self._apply_banner(b)
        if len(self.nav_view.get_navigation_stack()) > 1:
            return
        if self.current_page_id == "overview":
            self._update_overview_live()
        elif self.current_page_id == "profiles":
            self.refresh_profiles()
        elif self.current_page_id == "apps":
            self._update_apps_live()

    def _update_sidebar_foot(self):
        s = self.live_state
        if not s:
            self.sidebar_foot.set_text("○  Service stopped")
            return
        dot = "●" if (s.get("active") != "normal" or s.get("modified") or s.get("work_mode")) else "○"
        bat = s.get("battery", {})
        if not bat.get("present"):
            self.sidebar_foot.set_text(f"{dot}  AC · {s.get('mode_label', '')}")
        elif bat.get("on_battery"):
            self.sidebar_foot.set_text(f"{dot}  {_fmt_w(bat.get('watts'))} · {s.get('mode_label', '')}")
        else:
            self.sidebar_foot.set_text(f"{dot}  {bat.get('percent', 0)}% · {s.get('mode_label', '')}")

    def _redraw_curve(self):
        if hasattr(self, "_curve_area") and self._curve_area.get_parent() is not None:
            self._curve_area.queue_draw()

    # ------------------------------------------------------------ Page 1: Overview

    def _build_overview_page(self):
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.add_top_bar(self._make_banner())

        s = self.live_state
        if s is None:
            sp = Adw.StatusPage(
                icon_name="battery-good-symbolic",
                title="Service is stopped",
                description="Start Vatio to control power profiles, live draw, and automation rules.",
            )
            btn = Gtk.Button(label="Start service", halign=Gtk.Align.CENTER,
                             css_classes=["pill", "suggested-action"])
            btn.connect("clicked", lambda *_: self._start_daemon())
            sp.set_child(btn)
            tv.set_content(sp)
            return Adw.NavigationPage(title="Overview", child=tv)

        page = Adw.PreferencesPage()

        # Hero card with interactive profile switcher pill
        hero_grp = Adw.PreferencesGroup()
        hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["card", "vatio-hero"])
        top = Gtk.Box(spacing=10)
        self._hero_title = Gtk.Label(xalign=0, hexpand=True, css_classes=["title-1", "numeric"])
        self._hero_right = Gtk.Label(xalign=1, css_classes=["title-3", "dimmed", "numeric"])
        self._hero_mode_btn = Gtk.MenuButton(
            label="Normal", valign=Gtk.Align.CENTER,
            tooltip_text="Switch power profile",
            css_classes=["vatio-mode-btn", "vatio-mode-active"],
        )
        top.append(self._hero_title)
        top.append(self._hero_right)
        top.append(self._hero_mode_btn)
        hero_card.append(top)

        self._hero_sub = Gtk.Label(xalign=0, wrap=True, css_classes=["dimmed"])
        hero_card.append(self._hero_sub)
        self._hero_mods = Gtk.Label(xalign=0, wrap=True)
        hero_card.append(self._hero_mods)

        self._hero_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                                     halign=Gtk.Align.START, margin_top=4)
        hero_card.append(self._hero_actions)
        hero_grp.add(hero_card)
        page.add(hero_grp)

        # Missing system helper onboarding hint (only shown when helper is actually needed)
        provs = s.get("providers", {})
        needs_helper = (not provs.get("ppd_available")) or (s.get("charge_owner") == "vatio-helper (sysfs)")
        if not s.get("helper_ok") and needs_helper:
            hg = Adw.PreferencesGroup()
            hrow = Adw.ActionRow(
                title="System helper not installed",
                subtitle="App sleep/efficiency/throttling works now; sysfs charge-limit fallback and kernel applies require ./install.sh.",
            )
            hrow.add_prefix(Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
            hg.add(hrow)
            page.add(hg)

        # Smart per-app advice
        self._advice_grp = Adw.PreferencesGroup(title="Recommendations")
        self._advice_rows = []
        self._advice_sig = None
        self._advice_grp.set_visible(False)
        page.add(self._advice_grp)

        # Top power impact apps
        self._top_grp = Adw.PreferencesGroup(title="Top power impact")
        see_all = button("View all", lambda: self.select_page("apps"), "flat")
        self._top_grp.set_header_suffix(see_all)
        self._top_rows = []
        self._top_sig = None
        self._top_map = {}
        self._hero_act_sig = None
        self._hero_menu_sig = None
        page.add(self._top_grp)

        # 1h power curve (card surface, no double border)
        stats = profile_power_stats()
        names = {p["id"]: p["name"] for p in self.cfg["profiles"]}
        gc = Adw.PreferencesGroup(title="Last hour",
                                  description="Battery power draw (W). Vertical markers show profile changes.")
        self._curve_area = Gtk.DrawingArea(content_height=165, hexpand=True)
        self._curve_area.set_draw_func(lambda a, cr, w, h: draw_curve(a, cr, w, h, self.power_samples, names))
        self._curve_frame = Gtk.Box(css_classes=["card", "vatio-chart-card"], margin_top=4)
        self._curve_frame.append(self._curve_area)
        self._curve_empty = Adw.ActionRow(
            title="No battery telemetry yet" if not stats else "No data in the last hour",
            subtitle="Appears automatically as you use your laptop on battery",
        )
        gc.add(self._curve_frame)
        gc.add(self._curve_empty)
        page.add(gc)

        bat = s.get("battery", {})
        if stats:
            gp = Adw.PreferencesGroup(title="By profile", description="Median draw on battery (last 30 days).")
            top_w = max(v["w"] for v in stats.values()) or 1
            for pid, v in sorted(stats.items(), key=lambda kv: kv[1]["w"]):
                w_txt = _fmt_w(v["w"])
                hrs = f" · ≈ {_fmt_h(bat['full_wh'] / v['w'])} on full charge" if bat.get("full_wh") else ""
                row = Adw.ActionRow(title=names.get(pid, pid), subtitle=f"{w_txt}{hrs}")
                row.add_suffix(Gtk.LevelBar(min_value=0, max_value=top_w, value=v["w"],
                                            valign=Gtk.Align.CENTER, width_request=140))
                gp.add(row)
            page.add(gp)

        if bat.get("present"):
            gh = Adw.PreferencesGroup(title="Battery")
            has_bat_rows = False
            if bat.get("full_wh") and bat.get("design_wh"):
                pct = bat["full_wh"] * 100 / bat["design_wh"]
                row = Adw.ActionRow(
                    title=f"Health {pct:.0f}%",
                    subtitle=f"{bat['full_wh']:.1f} Wh of {bat['design_wh']:.1f} Wh design capacity")
                row.add_suffix(Gtk.LevelBar(min_value=0, max_value=100, value=pct,
                                            valign=Gtk.Align.CENTER, width_request=140))
                gh.add(row)
                has_bat_rows = True
            if bat.get("cycles"):
                gh.add(Adw.ActionRow(title="Charge cycles", subtitle=str(bat["cycles"])))
                has_bat_rows = True
            sus = s.get("suspend")
            if sus and sus.get("latest"):
                lat = sus["latest"]
                est_w = lat.get("watts_avg")
                if est_w is None and lat.get("pct_per_hour") is not None and bat.get("full_wh"):
                    est_w = round(bat["full_wh"] * (lat["pct_per_hour"] / 100.0), 2)
                w_part = f"≈ {est_w:.2f} W" if est_w is not None else "—"
                p_part = f"{lat['pct_per_hour']:.1f}%/h" if lat.get("pct_per_hour") is not None else ""
                med_w = sus.get("median_watts")
                if med_w is None and sus.get("median_pct_per_hour") is not None and bat.get("full_wh"):
                    med_w = round(bat["full_wh"] * (sus["median_pct_per_hour"] / 100.0), 2)
                med_part = f" · median {med_w:.2f} W ({sus['count']} sleeps)" if med_w is not None else ""
                sub_txt = f"Last ({lat['hours']:.1f}h in {lat.get('mem_sleep', 's2idle')}): {w_part}"
                if p_part:
                    sub_txt += f" · {p_part}"
                sub_txt += med_part
                srow = Adw.ActionRow(title="Suspend drain", subtitle=sub_txt)
                if lat.get("abnormal"):
                    lbl = Gtk.Label(label="High", valign=Gtk.Align.CENTER, css_classes=["pill-badge", "impact-high"])
                    srow.add_suffix(lbl)
                det_btn = button("Details", self._show_suspend_dialog, "flat")
                srow.add_suffix(det_btn)
                gh.add(srow)
                has_bat_rows = True
            if has_bat_rows:
                page.add(gh)

        self._periph_grp = Adw.PreferencesGroup(title="Peripherals")
        self._periph_rows = []
        self._periph_sig = None
        page.add(self._periph_grp)

        self._update_overview_live()
        tv.set_content(page)
        return Adw.NavigationPage(title="Overview", child=tv)

    def _update_overview_live(self):
        s = self.live_state
        if not s or not hasattr(self, "_hero_title") or self._hero_title.get_parent() is None:
            return
        bat = s.get("battery", {})
        if not bat.get("present"):
            self._hero_title.set_text("AC Power")
            self._hero_right.set_text("")
            state_txt = "Desktop / no battery"
        elif bat.get("on_battery"):
            self._hero_title.set_text(_fmt_w(bat.get("watts")))
            h = _fmt_h(bat.get("hours_left"))
            self._hero_right.set_text(f"≈ {h}" if h else "")
            state_txt = f"Battery {bat.get('percent', 0)}%"
        else:
            st_word = {"Charging": "Charging", "Full": "Full"}.get(bat.get("status"), "Plugged in")
            self._hero_title.set_text(f"{bat.get('percent', 0)}%")
            self._hero_right.set_text(st_word)
            state_txt = st_word

        self._hero_mode_btn.set_label(s.get("mode_label", "Normal"))
        self._hero_mode_btn.set_css_classes(
            ["vatio-mode-btn", "vatio-mode-mod" if s.get("modified") else "vatio-mode-active"])
        profs = s.get("profiles", [])
        menu_sig = tuple((p["id"], p["name"]) for p in profs)
        if getattr(self, "_hero_menu_sig", None) != menu_sig:
            self._hero_menu_sig = menu_sig
            pm = Gio.Menu()
            for p in profs:
                mi = Gio.MenuItem.new(p["name"], None)
                mi.set_action_and_target_value("win.apply-profile", GLib.Variant.new_string(p["id"]))
                pm.append_item(mi)
            self._hero_mode_btn.set_menu_model(pm)

        dgpu = s.get("dgpu", {})
        if dgpu.get("present"):
            vendor = dgpu.get("vendor", "Discrete")
            if dgpu.get("awake"):
                who = ", ".join(app_label(u.lower()) for u in dgpu.get("users", [])) or "process"
                nv_txt = f"{vendor} GPU awake ({who})"
            else:
                nv_txt = f"{vendor} GPU asleep"
        else:
            nv_txt = ""
        self._hero_sub.set_text(" · ".join(x for x in (state_txt, nv_txt) if x))

        mods = []
        g = s.get("goal")
        if g and g.get("active"):
            warn = f" · {g['warning']}" if g.get("warning") else ""
            mods.append(f"Goal {g['target_label']} · budget ≤ {g['budget_w']:.1f} W (tier {g['tier']}){warn}")
        if s.get("top_up"):
            mods.append("Charging to 100% this time")
        if s.get("work_mode"):
            left = _fmt_mins(s.get("work_mode_min", 0))
            mods.append(f"Keeping awake ({left} left)" if s.get("work_mode_min", 0) > 0 else "Keeping awake (indefinite)")
        if s.get("rules_paused_min"):
            mods.append(f"Automatic rules paused ({s['rules_paused_min']}m)")
        if s.get("profile_expires_min"):
            mods.append(f"Temporary profile ({s['profile_expires_min']}m)")
        self._hero_mods.set_text(" · ".join(mods))
        self._hero_mods.set_visible(bool(mods))

        # Concise hero action bar (Pause rules moved to Automation; only Resume shows when paused)
        act_sig = (s.get("active") != "normal" or s.get("modified"),
                   s.get("can_top_up"), s.get("top_up"), s.get("work_mode"),
                   s.get("rules_paused_min", 0) > 0, bool(g and g.get("active")), bool(bat.get("on_battery")))
        if getattr(self, "_hero_act_sig", None) != act_sig:
            self._hero_act_sig = act_sig
            while (ch := self._hero_actions.get_first_child()) is not None:
                self._hero_actions.remove(ch)

            def add_pill(label, cb, suggested=False):
                b = Gtk.Button(label=label, halign=Gtk.Align.START,
                               css_classes=["vatio-hero-btn"] + (["suggested-action"] if suggested else []))
                b.connect("clicked", lambda *_: cb())
                self._hero_actions.append(b)

            if act_sig[0]:
                add_pill("Restore Normal", lambda: self.run_action({"type": "apply_profile", "profile": "normal"},
                                                                     "Restored to Normal"))
            if g and g.get("active"):
                add_pill("Cancel Goal", lambda: self.run_action({"type": "cancel_goal"}, "Battery goal cancelled"), True)
            elif bat.get("on_battery"):
                gmb = Gtk.MenuButton(label="Reach a time", halign=Gtk.Align.START,
                                     css_classes=["vatio-hero-btn"],
                                     tooltip_text="Continuously adjust power to last until a target time")
                gmb.set_popover(self._build_goal_popover(gmb))
                self._hero_actions.append(gmb)
            if s.get("top_up"):
                add_pill("Restore charge limit", lambda: self.run_action({"type": "top_up", "enabled": False},
                                                                           "Charge limit restored"))
            elif s.get("can_top_up"):
                add_pill("Charge to 100%", lambda: self.run_action({"type": "top_up", "enabled": True},
                                                                   "Charging to 100% once"))
            if s.get("work_mode"):
                add_pill("Screen Off", lambda: self.run_action({"type": "screen_off"}))
                add_pill("Stop Keep Awake",
                         lambda: self.run_action({"type": "cancel_work_screen_off"}, "Keep awake stopped"), True)
            else:
                mb = Gtk.MenuButton(label="Keep Awake", menu_model=self._ka_menu, halign=Gtk.Align.START,
                                    css_classes=["vatio-hero-btn"],
                                    tooltip_text="Prevent suspend while running long tasks")
                self._hero_actions.append(mb)
                add_pill("Screen Off", lambda: self.run_action({"type": "screen_off"}))
            if s.get("rules_paused_min", 0) > 0:
                add_pill("Resume rules", lambda: self.run_action({"type": "pause_rules", "minutes": 0},
                                                                   "Rules resumed"))

        # Smart advice
        adv_list = s.get("advice", [])
        adv_sig = tuple((a["id"], a["title"]) for a in adv_list)
        if getattr(self, "_advice_sig", None) != adv_sig:
            self._advice_sig = adv_sig
            for r in self._advice_rows:
                self._advice_grp.remove(r)
            self._advice_rows = []
            self._advice_grp.set_visible(bool(adv_list))
            for item in adv_list:
                row = Adw.ActionRow(title=escape(item["title"]), subtitle=escape(item["body"]))
                row.add_prefix(Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
                if item.get("action") and item.get("action_label"):
                    ab = button(item["action_label"], lambda act=item["action"]: self.run_action(act, "Applied"), "suggested-action")
                    row.add_suffix(ab)
                self._advice_grp.add(row)
                self._advice_rows.append(row)

        # Top 4 active apps
        fg_active = [a for a in s.get("apps", []) if not a["frozen"] and (
            a.get("kind") == "app" or a.get("cpu", 0) > 0 or a.get("impact") != "low" or a.get("ram_mb", 0) >= 50)]
        top_apps = (fg_active or [a for a in s.get("apps", []) if not a["frozen"]])[:4]
        top_sig = tuple(a["key"] for a in top_apps)
        if getattr(self, "_top_sig", None) != top_sig or not hasattr(self, "_top_map"):
            self._top_sig = top_sig
            for r in self._top_rows:
                self._top_grp.remove(r)
            self._top_rows = []
            self._top_map = {}
            if not top_apps:
                r = Adw.ActionRow(title="No active apps to highlight")
                self._top_grp.add(r)
                self._top_rows.append(r)
            for a in top_apps:
                row = Adw.ActionRow(title=escape(a["label"]))
                row.add_prefix(app_image(a.get("icon") or app_icon(a["key"])))
                badge = Gtk.Label(valign=Gtk.Align.CENTER, css_classes=["pill-badge"])
                row.add_suffix(badge)
                btns = state_buttons("awake", lambda st, k=a["key"]: self._set_app_state(k, st))
                row.add_suffix(btns)
                self._top_grp.add(row)
                self._top_rows.append(row)
                self._top_map[a["key"]] = (row, badge, btns)
        for a in top_apps:
            row, badge, btns = self._top_map[a["key"]]
            row.set_subtitle(escape(_app_subtitle(a)))
            if a.get("wakeups", 0) >= 10:
                row.set_tooltip_text(f"{a['wakeups']} wakeups/s")
            else:
                row.set_tooltip_text(None)
            if a["frozen"]:
                row.add_css_class("vatio-row-asleep")
            else:
                row.remove_css_class("vatio-row-asleep")
            imp = a.get("impact", "low")
            badge.set_visible(imp != "low" and not a["frozen"])
            if imp != "low":
                badge.set_text(imp.capitalize())
                badge.set_css_classes(["pill-badge", f"impact-{imp}"])
            if self._fresh(f"a:{a['key']}"):
                btns.set_state(_app_state(a))

        # Curve
        has_curve = any(time.time() - s_[0] < 3600 for s_ in self.power_samples)
        self._curve_frame.set_visible(has_curve)
        self._curve_empty.set_visible(not has_curve)
        if has_curve:
            self._curve_area.queue_draw()

        # Peripherals
        periphs = s.get("peripherals", [])
        periph_sig = tuple((d["model"], d["percent"], d["icon"]) for d in periphs)
        if getattr(self, "_periph_sig", None) != periph_sig:
            self._periph_sig = periph_sig
            for r in self._periph_rows:
                self._periph_grp.remove(r)
            self._periph_rows = []
            self._periph_grp.set_visible(bool(periphs))
            for d in periphs:
                row = Adw.ActionRow(title=escape(d["model"]), subtitle=f"{d['percent']}%")
                row.add_prefix(Gtk.Image.new_from_icon_name(d["icon"]))
                row.add_suffix(Gtk.LevelBar(min_value=0, max_value=100, value=d["percent"],
                                            valign=Gtk.Align.CENTER, width_request=120))
                self._periph_grp.add(row)
                self._periph_rows.append(row)

    def _build_goal_popover(self, btn):
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=10, margin_bottom=10, margin_start=10, margin_end=10)
        box.append(Gtk.Label(label="Stretch battery until:", xalign=0, css_classes=["heading"]))
        presets = Gtk.Box(spacing=6)
        for lbl, mins in (("+2h", 120), ("+4h", 240), ("+6h", 360)):
            b = Gtk.Button(label=lbl)
            b.connect("clicked", lambda _b, m=mins: (
                pop.popdown(),
                self.run_action({"type": "set_goal", "target": str(m)}, f"Goal set (+{m // 60}h)"),
            ))
            presets.append(b)
        box.append(presets)

        row = Gtk.Box(spacing=6)
        entry = Gtk.Entry(placeholder_text="HH:MM (e.g. 19:00)", width_chars=14)

        def go_custom(*_):
            txt = entry.get_text().strip()
            if txt:
                pop.popdown()
                self.run_action({"type": "set_goal", "target": txt}, f"Goal set for {txt}")

        entry.connect("activate", go_custom)
        go_btn = Gtk.Button(label="Start", css_classes=["suggested-action"])
        go_btn.connect("clicked", go_custom)
        row.append(entry)
        row.append(go_btn)
        box.append(row)
        pop.set_child(box)
        return pop

    def _show_suspend_dialog(self):
        diag = SuspendTracker.diagnostics()
        lines = [
            f"Sleep mode: {diag['mem_sleep']}",
            f"RAM: {diag['ram_gb']} GB · Swap: {diag['swap_gb']} GB",
            f"Secure Boot: {'enabled' if diag['secure_boot'] else ('disabled' if diag['secure_boot'] is False else 'unknown')}",
            diag["suspend_then_hibernate_note"],
        ]
        if diag["enabled_wakeups"]:
            lines.append(f"Enabled ACPI wakeups: {', '.join(diag['enabled_wakeups'][:10])}")
        if diag["tools"]:
            lines.append("\nDiagnostic commands:\n" + "\n".join(diag["tools"]))
        d = Adw.AlertDialog(heading="Suspend Drain Diagnostics", body="\n".join(lines))
        d.add_response("ok", "Close")
        d.set_default_response("ok")
        d.set_close_response("ok")
        d.present(self)

    # ------------------------------------------------------------ Page 2: Profiles

    def _build_profiles_page(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        cur_btn = Gtk.Button(label="Save live state", tooltip_text="Save current apps, containers, and tweaks as a profile")
        cur_btn.connect("clicked", lambda *_: self.prompt_save_current())

        tpl_menu = Gio.Menu()
        for tid, tpl in TASK_TEMPLATES.items():
            mi = Gio.MenuItem.new(tpl["name"], None)
            mi.set_action_and_target_value("win.create-template", GLib.Variant.new_string(tid))
            tpl_menu.append_item(mi)
        tpl_btn = Gtk.MenuButton(label="Templates", menu_model=tpl_menu, tooltip_text="Create profile from a task template")

        add_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label="New"),
                             tooltip_text="New profile (Ctrl+N)")
        add_btn.connect("clicked", lambda *_: self.new_profile())
        hb.pack_end(add_btn)
        hb.pack_end(tpl_btn)
        hb.pack_end(cur_btn)
        tv.add_top_bar(hb)
        tv.add_top_bar(self._make_banner())

        page = Adw.PreferencesPage()
        self.prof_group = Adw.PreferencesGroup(
            description="Switch modes anytime — everything reverts cleanly when you return to Normal.")
        self.prof_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.prof_group.add(self.prof_holder)
        page.add(self.prof_group)
        self._prof_sig = None
        self.refresh_profiles(force=True)
        tv.set_content(page)
        return Adw.NavigationPage(title="Profiles", child=tv)

    def refresh_profiles(self, force=False):
        if not hasattr(self, "prof_holder") or self.prof_holder.get_parent() is None:
            return
        stats = profile_power_stats()
        active_id = (self.live_state or {}).get("base_profile", "normal")
        is_mod = (self.live_state or {}).get("modified", False)
        can_restore = active_id != "normal" or is_mod
        sig = (active_id, is_mod,
               tuple((p["id"], p["name"], p.get("icon", ""), self.summary(p)) for p in self.cfg["profiles"]),
               tuple((k, v["w"]) for k, v in sorted(stats.items())))
        if not force and getattr(self, "_prof_sig", None) == sig:
            return
        self._prof_sig = sig
        while (ch := self.prof_holder.get_first_child()) is not None:
            self.prof_holder.remove(ch)

        for p in self.cfg["profiles"]:
            card = Gtk.Box(spacing=12, css_classes=["card", "vatio-profile-card"])
            icon_name = p.get("icon") or ("edit-undo-symbolic" if p.get("builtin")
                                          else "power-profile-power-saver-symbolic")
            card.append(Gtk.Image(icon_name=icon_name, pixel_size=24, valign=Gtk.Align.CENTER))

            mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True, valign=Gtk.Align.CENTER)
            tbox = Gtk.Box(spacing=8)
            tbox.append(Gtk.Label(label=p["name"], xalign=0, css_classes=["heading"]))
            is_cur = p["id"] == active_id and not (p["id"] == "normal" and is_mod)
            if is_cur and not p.get("builtin"):
                txt = "Modified" if is_mod else "Active"
                cls = "pill-mod" if is_mod else "pill-active"
                tbox.append(Gtk.Label(label=txt, css_classes=["pill-badge", cls]))
            mid.append(tbox)
            mid.append(Gtk.Label(label=self.summary(p), xalign=0, wrap=True, css_classes=["dimmed", "caption"]))
            card.append(mid)

            acts = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
            st = stats.get(p["id"])
            if st and st["n"] >= 3:
                acts.append(Gtk.Label(label=f"≈ {_fmt_w(st['w'])}", css_classes=["vatio-watt-pill"]))
            if p.get("builtin"):
                if can_restore:
                    acts.append(button("Restore", lambda pid=p["id"]: self.apply(pid), "suggested-action"))
                else:
                    acts.append(Gtk.Label(label="Current", css_classes=["dimmed", "caption"]))
            elif not is_cur or is_mod:
                acts.append(button("Apply", lambda pid=p["id"]: self.apply(pid)))
            if not p.get("builtin"):
                eb = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Edit profile",
                                css_classes=["flat"])
                eb.connect("clicked", lambda _b, p=p: self.edit_profile(p))
                acts.append(eb)
            card.append(acts)
            self.prof_holder.append(card)

    def summary(self, p):
        if p.get("builtin"):
            return "Restores apps, Docker containers, and system settings"
        lvl = normalize_level(p.get("level", "none"))
        bits = [LEVEL_LABELS.get(lvl, "")]
        if p.get("freeze_others"):
            om = p.get("others_mode", "sleep")
            verb = "throttles" if om == "throttle" else ("puts in Efficiency" if om == "efficiency" else "sleeps")
            keep = ", ".join(app_label(k) for k in p.get("keep_apps", [])) or "none"
            bits.append(f"keep {keep} ({verb} others)")
        elif p.get("freeze_apps"):
            n_sleep = len(p["freeze_apps"])
            bits.append(f"sleeps {n_sleep} app{'s' if n_sleep != 1 else ''}")
        if p.get("containers") != "keep":
            bits.append("pauses Docker")
        n_over = len(p.get("tweaks") or {})
        if n_over:
            bits.append(f"{n_over} override{'s' if n_over != 1 else ''}")
        return " · ".join(b for b in bits if b)

    def apply(self, pid):
        msg = "Restored to Normal" if pid == "normal" else "Profile applied"
        self.run_action({"type": "apply_profile", "profile": pid}, msg)

    def prompt_save_current(self):
        prompt_name_dialog(
            self, "Save live state as profile",
            "Captures sleeping/throttled apps, paused containers, and active system tweaks.",
            "My profile", self._do_save_current)

    def _do_save_current(self, name):
        pid = actions.unique_id(self.cfg, name)

        def work():
            err = client.call({"type": "save_current", "name": name, "id": pid})
            st = client.state()

            def after():
                if err:
                    self.toast(err, timeout=4)
                    return False
                self.cfg = load_config()
                self._cfg_mtime = _cfg_mtime()
                if st is not None:
                    self.live_state = st
                self.refresh_profiles()
                p = next((x for x in self.cfg["profiles"] if x["id"] == pid), None)
                if p:
                    self.select_page("profiles")
                    self.edit_profile(p)
                return False
            GLib.idle_add(after)
        threading.Thread(target=work, daemon=True).start()

    def new_profile(self):
        pid = actions.unique_id(self.cfg, "profile")
        p = copy.deepcopy(DEFAULT_PROFILE)
        p.update({"id": pid, "name": f"Profile {pid.rsplit('-', 1)[-1] if '-' in pid else 1}"})
        self.cfg["profiles"].append(p)
        self.save()
        self.refresh_profiles()
        self.edit_profile(p)

    def new_from_template(self, tid):
        tpl = TASK_TEMPLATES.get(tid)
        if not tpl:
            return
        p = copy.deepcopy(tpl["profile"])
        p["id"] = actions.unique_id(self.cfg, tid)
        self.cfg["profiles"].append(p)
        self.save()
        self.select_page("profiles")
        self.edit_profile(p)
        self.toast(f"Created profile from template \"{tpl['name']}\"")

    def edit_profile(self, p):
        page = Adw.PreferencesPage()
        gpv = Adw.PreferencesGroup(title="Live preview")
        holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=2)
        holder.append(Gtk.Label(label="Calculating…", xalign=0, css_classes=["dimmed"]))
        gpv.add(holder)
        pending = {"id": 0}
        nav_holder = {"nav": None}

        def refresh_preview():
            pending["id"] = 0

            def work():
                pv = client.preview(p)

                def show():
                    if holder.get_parent() is None:
                        return False
                    child = holder.get_first_child()
                    if child:
                        holder.remove(child)
                    holder.append(preview_box(pv, compact=True))
                    return False
                GLib.idle_add(show)
            threading.Thread(target=work, daemon=True).start()
            return False

        def psave():
            self.save()
            if not pending["id"]:
                pending["id"] = GLib.timeout_add(250, refresh_preview)

        refresh_preview()
        page.add(gpv)

        # --- General
        g = Adw.PreferencesGroup()
        name = Adw.EntryRow(title="Name", text=p["name"], show_apply_button=False)

        def set_name(txt):
            if not txt:
                return
            p["name"] = txt
            psave()
            if nav_holder["nav"]:
                nav_holder["nav"].set_title(txt)
        bind_entry_autosave(name, lambda: p["name"], set_name)
        g.add(name)

        g.add(combo("Icon", PROFILE_ICONS, p.get("icon", ""),
                    lambda v: (p.__setitem__("icon", v), psave())))

        cur_lvl = normalize_level(p.get("level", "none"))
        p["level"] = cur_lvl
        tweak_specs = []
        sync_ref = {"fn": None}

        def on_level_change(v):
            p["level"] = v
            lv.set_subtitle(LEVEL_DESC.get(v, ""))
            if sync_ref["fn"]:
                sync_ref["fn"]()
            psave()

        lv = combo("Level", [(k, LEVEL_LABELS[k]) for k in LEVELS], cur_lvl,
                   on_level_change, LEVEL_DESC.get(cur_lvl, ""))
        g.add(lv)
        page.add(g)

        # --- Apps
        ga = Adw.PreferencesGroup(title="Apps")
        exp = Adw.ExpanderRow()
        app_rows = []
        search_box_row = {"row": None}

        def fill_apps():
            for r in app_rows:
                exp.remove(r)
            app_rows.clear()
            if search_box_row["row"] is not None:
                exp.remove(search_box_row["row"])
                search_box_row["row"] = None
            field = "keep_apps" if p.get("freeze_others") else "freeze_apps"
            selected = p.setdefault(field, [])
            exp.set_title("Keep awake" if p.get("freeze_others") else "Apps to sleep")
            exp.set_subtitle(f"{len(selected)} selected" if selected else "None")
            exp.set_expanded(bool(p.get("freeze_others")))
            keys = self.known_apps()
            search_box_row["row"] = add_search(exp, app_rows, show=len(keys) >= 8)
            for k in keys:
                def cb(on, k=k, field=field):
                    lst = p.setdefault(field, [])
                    toggle_in(lst, k, on)
                    exp.set_subtitle(f"{len(lst)} selected" if lst else "None")
                    psave()
                r = switch(app_label(k), k in selected, cb, icon=app_icon(k))
                app_rows.append(r)
                exp.add_row(r)

        pct = self.cfg.get("throttle_pct", 10)
        others_mode = combo("Other apps", OTHERS_MODES, p.get("others_mode", "sleep"),
                            lambda v: (p.__setitem__("others_mode", v), psave()),
                            f"Throttle caps CPU at {pct}% while staying responsive")
        ga.add(switch("Allowlist mode", p.get("freeze_others"),
                      lambda v: (p.__setitem__("freeze_others", v), psave(), fill_apps(),
                                 others_mode.set_visible(v)),
                      "Sleep or throttle everything except selected apps"))
        others_mode.set_visible(bool(p.get("freeze_others")))
        ga.add(others_mode)
        ga.add(exp)
        fill_apps()

        svcs = self.known_services()
        svc_lst = p.setdefault("freeze_services", [])
        svc = Adw.ExpanderRow(title="Background services",
                              subtitle=f"{len(svc_lst)} selected" if svc_lst else "None")
        self.app_switches(svc, svcs, svc_lst, save=psave,
                          on_change=lambda: svc.set_subtitle(f"{len(svc_lst)} selected" if svc_lst else "None"))
        ga.add(svc)
        ga.add(combo("Auto-idle unfocused apps", IDLE, p.get("auto_freeze_idle_min", 0),
                     lambda v: (p.__setitem__("auto_freeze_idle_min", v), psave()),
                     "Overrides global idle timeout while this profile is active (0 = use global)"))
        page.add(ga)

        # --- Docker
        ctrs = self._known_containers()
        if ctrs or p.get("containers") != "keep":
            gd = Adw.PreferencesGroup(title="Docker")
            keep = p.setdefault("keep_containers", [])
            keep_exp = Adw.ExpanderRow(title="Keep running",
                                       subtitle=f"{len(keep)} kept running" if keep else "None")
            gd.add(combo("Containers", CONTAINER_MODES, p.get("containers", "keep"),
                         lambda v: (p.__setitem__("containers", v), psave(),
                                    keep_exp.set_visible(v == "pause_except"))))
            names = sorted({c["name"] for c in ctrs} | set(keep))
            rows_d = []
            add_search(keep_exp, rows_d, show=len(names) >= 8)
            for n in names:
                def ccb(on, n=n):
                    toggle_in(keep, n, on)
                    keep_exp.set_subtitle(f"{len(keep)} kept running" if keep else "None")
                    psave()
                r = switch(n, n in keep, ccb)
                rows_d.append(r)
                keep_exp.add_row(r)
            keep_exp.set_visible(p.get("containers") == "pause_except")
            gd.add(keep_exp)
            page.add(gd)

        # --- System tweaks ("From level" inheritance + live sync + Reset overrides)
        gt = Adw.PreferencesGroup(
            title="System",
            description="By default each setting follows the Level above. Change only overrides.",
        )
        reset_all_btn = Gtk.Button(label="Reset overrides", css_classes=["flat"], valign=Gtk.Align.CENTER)

        def reset_all_overrides():
            cur = p.get("tweaks") or {}
            if not cur:
                return
            snapshot = copy.deepcopy(cur)
            p["tweaks"] = {}
            sync_tweak_rows()
            psave()

            def undo():
                p["tweaks"] = snapshot
                sync_tweak_rows()
                psave()
            self.toast("Overrides cleared to level defaults", action_label="Undo", on_action=undo, timeout=4)

        reset_all_btn.connect("clicked", lambda *_: reset_all_overrides())
        gt.set_header_suffix(reset_all_btn)

        helper = tweaks.helper_available()
        owners = tweaks.ownership_map()
        adv_kernel_ok = bool(self.cfg.get("advanced_kernel_tweaks", False))
        adv_exp = Adw.ExpanderRow(title="Advanced",
                                  subtitle="Kernel power settings",
                                  expanded=bool(self.cfg.get("show_advanced")))
        self.adv_widgets.append(adv_exp)

        if tweaks.hardware_available("bluetooth") and "bluetooth" not in owners:
            gt.add(switch(
                "Turn off Bluetooth if unused", p.get("bluetooth_if_unused", False),
                lambda v: (p.__setitem__("bluetooth_if_unused", v), psave()),
                "Only turns Bluetooth off when no mouse, keyboard, or audio device is connected",
            ))

        def build_options(key, meta, lvl_val):
            opts = [(True, "On"), (False, "Off")] if meta["kind"] == "bool" else list(meta["choices"])
            if lvl_val is not None:
                lvl_txt = next((txt for v, txt in opts if v == lvl_val), str(lvl_val))
                return [("__level__", f"From level · {lvl_txt}"), ("__none__", "Ignore level (leave as-is)")] + opts
            return [("__level__", "Unchanged")] + opts

        def sync_tweak_rows():
            lvl_map = LEVELS.get(normalize_level(p.get("level", "none")), {})
            cur = p.setdefault("tweaks", {})
            adv_over = 0
            for key, meta, row, undo_btn, owner in tweak_specs:
                lvl_val = lvl_map.get(key)
                if lvl_val is None and key in cur and cur[key] is None:
                    cur.pop(key, None)
                opts = build_options(key, meta, lvl_val)
                sel = "__level__" if key not in cur else ("__none__" if cur[key] is None else cur[key])
                set_combo_options(row, opts, sel)
                is_over = key in cur
                undo_btn.set_visible(is_over and not owner)
                if meta["advanced"] and is_over:
                    adv_over += 1
                if owner:
                    row.set_subtitle(f"Managed by {owner}")
                    row.set_sensitive(False)
                elif meta["backend"] == "root" and not helper:
                    row.set_subtitle("Custom · requires system helper" if is_over else "Requires system helper")
                elif is_over:
                    row.set_subtitle("Custom override")
                else:
                    row.set_subtitle("")
            adv_sub = "Kernel power knobs (opt-in)" if adv_kernel_ok else "Audit-only (opt in under Preferences → System)"
            if adv_over:
                adv_sub += f" · {adv_over} custom"
            adv_exp.set_subtitle(adv_sub)
            n_over = len(cur)
            reset_all_btn.set_visible(n_over > 0)
            reset_all_btn.set_label(f"Reset overrides ({n_over})")

        sync_ref["fn"] = sync_tweak_rows

        adv_added = 0
        for key, meta in tweaks.TWEAKS.items():
            if not tweaks.hardware_available(key):
                continue
            owner = owners.get(key)
            if meta.get("audit_only") and not adv_kernel_ok and not owner:
                continue

            def set_tw(v, key=key):
                tw = p.setdefault("tweaks", {})
                if v == "__level__":
                    tw.pop(key, None)
                else:
                    tw[key] = None if v == "__none__" else v
                sync_tweak_rows()
                psave()

            row = combo(meta["label"], [("__level__", "From level")], "__level__", set_tw)
            row.set_tooltip_text(meta["desc"])
            undo_btn = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Reset to level default",
                                  css_classes=["flat"], valign=Gtk.Align.CENTER)
            undo_btn.connect("clicked", lambda _b, key=key: (p.setdefault("tweaks", {}).pop(key, None),
                                                             sync_tweak_rows(), psave()))
            row.add_suffix(undo_btn)
            tweak_specs.append((key, meta, row, undo_btn, owner))
            if meta["advanced"]:
                adv_exp.add_row(row)
                adv_added += 1
            else:
                gt.add(row)

        if adv_added == 0:
            adv_exp.add_row(Adw.ActionRow(
                title="Kernel knobs are audit-only by default",
                subtitle="Inspect or enable low-risk kernel tweaks in Preferences → System",
            ))

        sync_tweak_rows()
        gt.add(adv_exp)
        page.add(gt)

        # --- Actions
        gb = Adw.PreferencesGroup()
        box = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=6, margin_bottom=12)
        box.append(button("Apply", lambda: self.apply(p["id"]), "suggested-action"))
        box.append(button("Duplicate", lambda: self.duplicate(p)))
        box.append(button("Delete", lambda: self.delete(p), "destructive-action"))
        gb.add(box)
        page.add(gb)

        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(page)
        nav = Adw.NavigationPage(title=p["name"], child=tv)
        nav_holder["nav"] = nav
        nav.connect("hidden", lambda *_: self.refresh_profiles())
        self.nav_view.push(nav)

    def duplicate(self, p):
        q = copy.deepcopy(p)
        q["name"] = p["name"] + " (copy)"
        q["id"] = actions.unique_id(self.cfg, q["name"])
        self.cfg["profiles"].append(q)
        self.save()
        self.nav_view.pop()
        self.refresh_profiles()
        self.toast("Profile duplicated")

    def delete(self, p):
        profs = self.cfg["profiles"]
        idx = next((i for i, x in enumerate(profs) if x["id"] == p["id"]), -1)
        if idx < 0:
            return
        was_active = (self.live_state or {}).get("base_profile") == p["id"]
        snapshot = copy.deepcopy(profs[idx])
        profs.pop(idx)
        self.save()
        if was_active:
            self.run_action({"type": "apply_profile", "profile": "normal"})
        self.nav_view.pop()
        self.refresh_profiles()

        def undo():
            pos = min(idx, len(self.cfg["profiles"]))
            self.cfg["profiles"].insert(pos, snapshot)
            self.save()
            self.refresh_profiles()
            self.toast("Profile restored")

        self.toast(f"\"{p['name']}\" deleted", action_label="Undo", on_action=undo, timeout=5)

    # ------------------------------------------------------------ Page 3: Apps & Docker

    def _set_app_state(self, key, st):
        self.run_action({"type": "set_app_state", "app": key, "state": st}, touch_key=f"a:{key}")

    def _build_apps_page(self):
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        sbtn = Gtk.ToggleButton(icon_name="edit-find-symbolic", tooltip_text="Search (Ctrl+F)")
        hb.pack_end(sbtn)
        tv.add_top_bar(hb)

        sbar = Gtk.SearchBar()
        sentry = Gtk.SearchEntry(placeholder_text="Search apps, services, or containers…", hexpand=True)
        sbar.set_child(sentry)
        sbar.connect_entry(sentry)
        sbtn.bind_property("active", sbar, "search-mode-enabled", GObject.BindingFlags.BIDIRECTIONAL)
        tv.add_top_bar(sbar)
        tv.add_top_bar(self._make_banner())
        self._apps_sbar = sbar
        self._apps_search_entry = sentry

        if self.live_state is None:
            sp = Adw.StatusPage(
                icon_name="application-x-executable-symbolic",
                title="Service is stopped",
                description="Start Vatio to view and control running apps, services, and Docker containers.",
            )
            btn = Gtk.Button(label="Start service", halign=Gtk.Align.CENTER,
                             css_classes=["pill", "suggested-action"])
            btn.connect("clicked", lambda *_: self._start_daemon())
            sp.set_child(btn)
            tv.set_content(sp)
            return Adw.NavigationPage(title="Apps & Docker", child=tv)

        page = Adw.PreferencesPage()
        self._apps_empty_grp = Adw.PreferencesGroup()
        self._apps_empty_sp = Adw.StatusPage(
            icon_name="edit-find-symbolic",
            title="No matches",
            description="No running apps, services, or containers match your filter.",
        )
        self._apps_empty_grp.add(self._apps_empty_sp)
        self._apps_empty_grp.set_visible(False)

        self._apps_grp = Adw.PreferencesGroup(title="Running apps")
        fbox = Gtk.Box(css_classes=["linked"], valign=Gtk.Align.CENTER)
        first_f = None
        self._app_filter_btns = {}
        for fid, flabel in (("all", "All"), ("active", "Active"), ("held", "Held")):
            fb = Gtk.ToggleButton(label=flabel, active=(self._app_filter == fid))
            if first_f is None:
                first_f = fb
            else:
                fb.set_group(first_f)
            fb.connect("toggled", lambda btn, fid=fid: self._on_app_filter(btn, fid))
            self._app_filter_btns[fid] = fb
            fbox.append(fb)
        self._apps_grp.set_header_suffix(fbox)

        self._docker_grp = Adw.PreferencesGroup(title="Docker")
        dhb = Gtk.Box(css_classes=["linked"], valign=Gtk.Align.CENTER)
        self._pause_all_btn = Gtk.Button(
            child=Adw.ButtonContent(icon_name="media-playback-pause-symbolic", label="Pause all"))
        self._pause_all_btn.connect("clicked", lambda *_: self.run_action(
            {"type": "pause_containers", "names": "all", "paused": True}, "All containers paused",
            touch_key="d:all"))
        self._resume_all_btn = Gtk.Button(
            child=Adw.ButtonContent(icon_name="media-playback-start-symbolic", label="Resume all"))
        self._resume_all_btn.connect("clicked", lambda *_: self.run_action(
            {"type": "pause_containers", "names": "all", "paused": False}, "All containers resumed",
            touch_key="d:all"))
        dhb.append(self._pause_all_btn)
        dhb.append(self._resume_all_btn)
        self._docker_grp.set_header_suffix(dhb)

        self._svc_grp = Adw.PreferencesGroup(title="Background")
        self._svc_exp = Adw.ExpanderRow(title="User services")
        self._svc_grp.add(self._svc_exp)

        page.add(self._apps_empty_grp)
        page.add(self._apps_grp)
        page.add(self._docker_grp)
        page.add(self._svc_grp)

        self._apps_sig = None
        self._app_rows = {}
        self._docker_top_rows = []
        self._docker_rows = {}
        sentry.connect("search-changed", lambda *_: self._filter_apps_view())
        self._populate_apps_view()

        tv.set_content(page)
        return Adw.NavigationPage(title="Apps & Docker", child=tv)

    def _on_app_filter(self, btn, fid):
        if btn.get_active() and self._app_filter != fid:
            self._app_filter = fid
            self._filter_apps_view()

    def _apps_signature(self, s):
        dg = s.get("docker_groups") or core.docker_groups(self._known_containers())
        return (
            tuple(a["key"] for a in s.get("apps", [])),
            tuple((g["name"], tuple(c["name"] for c in g["containers"])) for g in dg.get("groups", [])),
            tuple(c["name"] for c in dg.get("singles", [])),
        )

    def _populate_apps_view(self):
        s = self.live_state or {}
        apps_list = s.get("apps", [])
        dg = s.get("docker_groups") or core.docker_groups(self._known_containers())
        sig = self._apps_signature(s)
        if sig == self._apps_sig:
            self._update_apps_live()
            return
        self._apps_sig = sig

        for r in list(self._app_rows.values()):
            r["group"].remove(r["row"])
        self._app_rows = {}
        for r in getattr(self, "_docker_top_rows", []):
            self._docker_grp.remove(r)
        self._docker_top_rows = []
        self._docker_rows = {}

        fg = [a for a in apps_list if a["kind"] == "app"]
        bg = [a for a in apps_list if a["kind"] != "app"]
        for a, _grp, is_exp in [*[(x, self._apps_grp, False) for x in fg],
                                *[(x, self._svc_grp, True) for x in bg]]:
            cur_st = _app_state(a)
            row = Adw.ActionRow(title=escape(a["label"]))
            row.add_prefix(app_image(a.get("icon") or app_icon(a["key"])))
            imp = a.get("impact", "low")
            badge = Gtk.Label(label=imp.capitalize(), valign=Gtk.Align.CENTER,
                              css_classes=["pill-badge", f"impact-{imp}"] if imp != "low" else ["pill-badge"])
            badge.set_visible(imp != "low" and not a["frozen"])
            row.add_suffix(badge)
            btns = state_buttons(cur_st, lambda st, k=a["key"]: self._set_app_state(k, st))
            row.add_suffix(btns)
            if is_exp:
                self._svc_exp.add_row(row)
                parent_grp = self._svc_exp
            else:
                self._apps_grp.add(row)
                parent_grp = self._apps_grp
            self._app_rows[a["key"]] = {
                "row": row, "btns": btns, "badge": badge, "group": parent_grp,
                "label": a["label"].lower(), "state": cur_st,
            }

        self._apps_grp.set_visible(bool(fg))
        self._svc_grp.set_visible(bool(bg))
        self._svc_exp.set_subtitle(f"{len(bg)} services" if bg else "")

        has_docker = bool(dg.get("groups") or dg.get("singles"))
        self._docker_grp.set_visible(has_docker)
        for grp in dg.get("groups", []):
            names = [c["name"] for c in grp["containers"]]
            exp = Adw.ExpanderRow(title=escape(f"{grp['name']} · {len(names)} containers"))
            gsw = Gtk.Switch(valign=Gtk.Align.CENTER, active=any(not c["paused"] for c in grp["containers"]))
            gsw._quiet = False

            def _toggle_grp(sw, _p, gname=grp["name"], names=names):
                if not sw._quiet:
                    self.run_action({"type": "pause_containers", "names": names, "paused": not sw.get_active()},
                                    touch_key=f"dg:{gname}")
            gsw.connect("notify::active", _toggle_grp)
            exp.add_suffix(gsw)
            child_rows = []
            for c in grp["containers"]:
                r = Adw.SwitchRow(title=escape(c["name"]), active=not c["paused"])
                r._quiet = False

                def _toggle_one(sw, _p, cname=c["name"]):
                    if not sw._quiet:
                        self.run_action({"type": "unpause_container" if sw.get_active() else "pause_container",
                                         "name": cname}, touch_key=f"d:{cname}")
                r.connect("notify::active", _toggle_one)
                exp.add_row(r)
                child_rows.append(r)
                self._docker_rows[c["name"]] = r
            exp._gsw = gsw
            exp._gname = grp["name"]
            exp._names = names
            exp._children = child_rows
            self._docker_grp.add(exp)
            self._docker_top_rows.append(exp)

        for c in dg.get("singles", []):
            r = Adw.SwitchRow(title=escape(c["name"]), active=not c["paused"])
            r._quiet = False

            def _toggle_s(sw, _p, cname=c["name"]):
                if not sw._quiet:
                    self.run_action({"type": "unpause_container" if sw.get_active() else "pause_container",
                                     "name": cname}, touch_key=f"d:{cname}")
            r.connect("notify::active", _toggle_s)
            self._docker_grp.add(r)
            self._docker_top_rows.append(r)
            self._docker_rows[c["name"]] = r

        self._update_apps_live()
        self._filter_apps_view()

    def _update_apps_live(self):
        if not hasattr(self, "_apps_grp") or self._apps_grp.get_parent() is None:
            return
        s = self.live_state
        if not s:
            return
        if self._apps_sig and self._apps_signature(s) != self._apps_sig:
            self._populate_apps_view()
            return
        apps_all = s.get("apps", [])
        fg_apps = [a for a in apps_all if a.get("kind") == "app"]
        n_eff = sum(1 for a in fg_apps if _app_state(a) == "efficiency")
        n_throt = sum(1 for a in fg_apps if _app_state(a) == "throttle")
        n_sleep = sum(1 for a in fg_apps if _app_state(a) == "sleep")
        counts = [f"{len(fg_apps)} app{'s' if len(fg_apps) != 1 else ''}"]
        if n_eff:
            counts.append(f"{n_eff} efficiency")
        if n_throt:
            counts.append(f"{n_throt} throttled")
        if n_sleep:
            counts.append(f"{n_sleep} asleep")
        self._apps_grp.set_description(f"{' · '.join(counts)} — Sleep = 0% CPU · Efficiency = idle CPU · Throttle = cap")

        for a in apps_all:
            rec = self._app_rows.get(a["key"])
            if not rec:
                continue
            sub = _app_subtitle(a)
            if a.get("shared"):
                sub += f" · Shared cgroup with {a['shared']}"
            rec["row"].set_subtitle(escape(sub))
            if a.get("wakeups", 0) >= 10:
                rec["row"].set_tooltip_text(f"{a['wakeups']} wakeups/s")
            else:
                rec["row"].set_tooltip_text(None)
            if a["frozen"]:
                rec["row"].add_css_class("vatio-row-asleep")
            else:
                rec["row"].remove_css_class("vatio-row-asleep")
            cur_st = _app_state(a)
            rec["state"] = cur_st
            if self._fresh(f"a:{a['key']}"):
                rec["btns"].set_state(cur_st)
            imp = a.get("impact", "low")
            rec["badge"].set_visible(imp != "low" and not a["frozen"])
            if imp != "low":
                rec["badge"].set_text(imp.capitalize())
                rec["badge"].set_css_classes(["pill-badge", f"impact-{imp}"])
        paused_map = {c["name"]: c["paused"] for c in s.get("containers", [])}
        for cname, row in self._docker_rows.items():
            if cname in paused_map and self._fresh(f"d:{cname}") and self._fresh("d:all"):
                row._quiet = True
                row.set_active(not paused_map[cname])
                row._quiet = False
        for top_row in getattr(self, "_docker_top_rows", []):
            if hasattr(top_row, "_gsw"):
                running_cnt = sum(1 for n in top_row._names if not paused_map.get(n, False))
                total_cnt = len(top_row._names)
                if running_cnt == 0:
                    top_row.set_subtitle("All paused")
                elif running_cnt < total_cnt:
                    top_row.set_subtitle(f"{running_cnt}/{total_cnt} running")
                else:
                    top_row.set_subtitle("All running")
                if self._fresh(f"dg:{top_row._gname}") and self._fresh("d:all"):
                    top_row._gsw._quiet = True
                    top_row._gsw.set_active(running_cnt > 0)
                    top_row._gsw._quiet = False
        ctrs = s.get("containers", [])
        if hasattr(self, "_pause_all_btn"):
            any_running = any(not c["paused"] for c in ctrs)
            any_paused = any(c["paused"] for c in ctrs)
            self._pause_all_btn.set_sensitive(any_running)
            self._resume_all_btn.set_sensitive(any_paused)

    def _filter_apps_view(self):
        q = self._apps_search_entry.get_text().strip().lower() if hasattr(self, "_apps_search_entry") else ""
        flt = getattr(self, "_app_filter", "all")

        def match_filter(st):
            if flt == "active":
                return st == "awake"
            if flt == "held":
                return st in ("efficiency", "throttle", "sleep")
            return True

        fg_vis, bg_vis, dk_vis = False, False, False
        for k, rec in self._app_rows.items():
            vis = (not q or q in rec["label"] or q in k) and match_filter(rec["state"])
            rec["row"].set_visible(vis)
            if vis:
                if rec["group"] is self._svc_exp:
                    bg_vis = True
                else:
                    fg_vis = True
        if hasattr(self, "_svc_exp") and q and bg_vis:
            self._svc_exp.set_expanded(True)

        show_docker = flt != "held" or bool(q)
        for top_row in getattr(self, "_docker_top_rows", []):
            if hasattr(top_row, "_children"):
                any_vis = False
                grp_match = q in top_row.get_title().lower()
                for ch in top_row._children:
                    vis = (not q or grp_match or q in ch.get_title().lower()) and (
                        flt != "held" or not ch.get_active()) and (flt != "active" or ch.get_active())
                    ch.set_visible(vis)
                    any_vis = any_vis or vis
                top_row.set_visible(any_vis)
                if q and any_vis and not grp_match:
                    top_row.set_expanded(True)
                dk_vis = dk_vis or any_vis
            else:
                vis = (not q or q in top_row.get_title().lower()) and (
                    flt == "all" or (flt == "active" and top_row.get_active())
                    or (flt == "held" and not top_row.get_active()))
                top_row.set_visible(vis)
                dk_vis = dk_vis or vis or (not show_docker and False)

        # Keep Running apps header visible when switching filter pills so user can switch back to All
        self._apps_grp.set_visible(fg_vis or flt != "all")
        self._svc_grp.set_visible(bg_vis)
        self._docker_grp.set_visible(dk_vis)
        if hasattr(self, "_apps_empty_grp"):
            none_visible = not (fg_vis or bg_vis or dk_vis)
            if none_visible and q:
                self._apps_empty_sp.set_title("No matches")
                self._apps_empty_sp.set_description(f"Nothing matches \"{q}\".")
                self._apps_empty_grp.set_visible(True)
            elif none_visible and flt != "all":
                self._apps_empty_sp.set_title("No apps or containers in this filter")
                self._apps_empty_sp.set_description("Switch back to All to see everything.")
                self._apps_empty_grp.set_visible(True)
            elif none_visible:
                self._apps_empty_sp.set_title("Nothing active")
                self._apps_empty_sp.set_description("No controllable user apps, services, or containers detected.")
                self._apps_empty_grp.set_visible(True)
            else:
                self._apps_empty_grp.set_visible(False)

    # ------------------------------------------------------------ Page 4: Automation

    def _build_automation_page(self):
        c, m = self.cfg, self.cfg["monitor"]
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.add_top_bar(self._make_banner())

        page = Adw.PreferencesPage()

        def setc(k, v):
            c[k] = v
            self.save()

        def setm(k, v):
            m[k] = v
            self.save()

        # Battery and Charger (+ Pause/Resume automatic rules)
        gb = Adw.PreferencesGroup(title="Battery and Charger")
        paused_min = (self.live_state or {}).get("rules_paused_min", 0)
        if paused_min > 0:
            pause_btn = Gtk.Button(
                child=Adw.ButtonContent(icon_name="media-playback-start-symbolic",
                                        label=f"Resume rules ({paused_min}m left)"),
                css_classes=["flat"], valign=Gtk.Align.CENTER)
            pause_btn.connect("clicked", lambda *_: self.run_action(
                {"type": "pause_rules", "minutes": 0}, "Automatic rules resumed"))
        else:
            pause_btn = Gtk.Button(
                child=Adw.ButtonContent(icon_name="media-playback-pause-symbolic", label="Pause rules 1h"),
                css_classes=["flat"], valign=Gtk.Align.CENTER,
                tooltip_text="Temporarily pause all automatic profile and minimize rules")
            pause_btn.connect("clicked", lambda *_: self.run_action(
                {"type": "pause_rules", "minutes": 60}, "Automatic rules paused for 1h"))
        gb.set_header_suffix(pause_btn)

        prev_charge = {"v": c.get("charge_limit")}
        charge_row = None

        def set_charge(v):
            def work():
                err = client.call({"type": "set_tweak", "key": "charge_limit", "value": v})

                def done():
                    if err:
                        set_combo_quiet(charge_row, prev_charge["v"])
                        self.toast(f"Could not update limit: {err}", timeout=4)
                    else:
                        prev_charge["v"] = v
                        c["charge_limit"] = v
                        self.save()
                        self.toast(f"Charge limit set to {v or 100}%")
                    return False
                GLib.idle_add(done)
            threading.Thread(target=work, daemon=True).start()

        charge_ok = tweaks.charge_limit_supported()
        charge_owner = tweaks.charge_limit_owner()
        charge_conflict = tweaks.managed_by("charge_limit")
        if charge_conflict:
            charge_sub = f"Managed by {charge_conflict}"
        elif not charge_ok:
            charge_sub = "Not supported by this laptop's firmware/driver"
        elif charge_owner == "vatio-helper (sysfs)" and not tweaks.helper_available():
            charge_sub = "Requires system helper (sysfs fallback)"
        else:
            charge_sub = f"Owner: {charge_owner}"
        charge_row = combo("Charge limit", CHARGE, c.get("charge_limit"), set_charge, charge_sub)
        charge_row.set_sensitive(charge_ok and not charge_conflict)
        gb.add(charge_row)

        unplug_opts = [("__none__", "Do nothing"), ("__suggest__", "Suggest a profile")] + [
            (p["id"], f"Apply {p['name']}") for p in c["profiles"] if p["id"] != "normal"
        ]
        cur_unplug = m.get("auto_profile_on_unplug") or ("__suggest__" if m.get("suggest_on_unplug", True) else "__none__")

        def set_unplug(v):
            if v == "__none__":
                m["auto_profile_on_unplug"] = ""
                m["suggest_on_unplug"] = False
            elif v == "__suggest__":
                m["auto_profile_on_unplug"] = ""
                m["suggest_on_unplug"] = True
            else:
                m["auto_profile_on_unplug"] = v
                m["suggest_on_unplug"] = False
            self.save()

        gb.add(combo("When unplugged", unplug_opts, cur_unplug, set_unplug))
        gb.add(switch("Restore Normal when plugged in", m.get("restore_on_plug"),
                      lambda v: setm("restore_on_plug", v)))

        low_profs = [("", "Notify only")] + [(p["id"], f"Apply {p['name']}") for p in c["profiles"] if p["id"] != "normal"]
        low_exp = Adw.ExpanderRow(title="Low battery")
        prof_names = {p["id"]: p["name"] for p in c["profiles"]}

        def update_low_sub():
            pct = m.get("low_bat_pct", 20)
            lp = m.get("low_bat_profile", "")
            act_txt = f"Apply {prof_names[lp]}" if lp in prof_names else "Notify only"
            low_exp.set_subtitle(f"At {pct}% → {act_txt}")

        low_exp.add_row(combo("Threshold", LOW_BAT_PCT, m.get("low_bat_pct", 20),
                              lambda v: (setm("low_bat_pct", v), update_low_sub())))
        low_exp.add_row(combo("Action", low_profs, m.get("low_bat_profile", ""),
                              lambda v: (setm("low_bat_profile", v), update_low_sub())))
        update_low_sub()
        gb.add(low_exp)
        page.add(gb)

        # App behavior
        ga = Adw.PreferencesGroup(title="App Behavior")
        ga.add(switch("Wake apps when focused", m.get("thaw_on_focus"), lambda v: setm("thaw_on_focus", v)))
        ga.add(combo("Idle unfocused apps", IDLE, m.get("auto_freeze_idle_min", 0),
                     lambda v: setm("auto_freeze_idle_min", v),
                     "Runs on battery while a saving profile is active"))
        ga.add(combo("Idle auto-action", OTHERS_MODES, m.get("auto_freeze_mode", "sleep"),
                     lambda v: setm("auto_freeze_mode", v)))
        ga.add(combo("CPU throttle limit", THROTTLE, c.get("throttle_pct", 10), lambda v: setc("throttle_pct", v),
                     "CPU quota used when throttling apps in profiles, menu, or on minimize"))
        page.add(ga)

        # On minimize
        gm = Adw.PreferencesGroup(title="On Minimize")
        min_rows = []
        gm.add(switch("Save power on minimized apps", m.get("sleep_minimized"),
                      lambda v: (setm("sleep_minimized", v), [r.set_sensitive(v) for r in min_rows])))
        min_rows.append(combo("Action", OTHERS_MODES, m.get("sleep_minimized_mode", "sleep"),
                              lambda v: setm("sleep_minimized_mode", v)))
        min_rows.append(combo("Delay", MIN_DELAY, m.get("sleep_minimized_delay", 30),
                              lambda v: setm("sleep_minimized_delay", v)))
        min_rows.append(switch("Only on battery", m.get("sleep_minimized_battery_only", True),
                               lambda v: setm("sleep_minimized_battery_only", v)))
        min_apps = m.setdefault("sleep_minimized_apps", [])
        mexp = Adw.ExpanderRow(title="Apps",
                               subtitle=f"{len(min_apps)} selected" if min_apps else "None selected")
        self.app_switches(mexp, self.known_apps(), min_apps,
                          on_change=lambda: mexp.set_subtitle(f"{len(min_apps)} selected" if min_apps else "None selected"))
        min_rows.append(mexp)
        for r in min_rows:
            r.set_sensitive(bool(m.get("sleep_minimized")))
            gm.add(r)
        page.add(gm)

        # Periodic wake (pulse)
        gp = Adw.PreferencesGroup(
            title="Periodic Wake (Pulse)",
            description="Sleeping messaging or email apps briefly wake up for a few seconds to sync notifications.",
        )
        gp.add(combo("Every", PULSE_EVERY, m.get("pulse_every_min", 5), lambda v: setm("pulse_every_min", v)))
        pulse_apps = m.setdefault("pulse_apps", [])
        pexp = Adw.ExpanderRow(title="Apps",
                               subtitle=f"{len(pulse_apps)} selected" if pulse_apps else "None")
        self.app_switches(pexp, self.known_apps(), pulse_apps,
                          on_change=lambda: pexp.set_subtitle(f"{len(pulse_apps)} selected" if pulse_apps else "None"))
        gp.add(pexp)
        page.add(gp)

        # Protected
        pr = Adw.PreferencesGroup(title="Protected")
        prot = c.setdefault("protected_apps", [])
        exp = Adw.ExpanderRow(title="Never sleep or throttle",
                              subtitle=f"{len(prot)} protected" if prot else "None")
        self.app_switches(exp, self.known_apps() + self.known_services(), prot,
                          on_change=lambda: exp.set_subtitle(f"{len(prot)} protected" if prot else "None"))
        pr.add(exp)
        page.add(pr)

        tv.set_content(page)
        return Adw.NavigationPage(title="Automation", child=tv)


def main(profile_id=None, page_id=None):
    app = Adw.Application(application_id="io.github.vatio.Vatio",
                          flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)

    def on_activate(a):
        win = a.get_active_window() or VatioWindow(a)
        win.present()
        return win

    def on_cmd(a, cmdline):
        args = cmdline.get_arguments()[1:]
        prof = args[args.index("--profile") + 1] if "--profile" in args and args.index("--profile") + 1 < len(args) else None
        page = args[args.index("--page") + 1] if "--page" in args and args.index("--page") + 1 < len(args) else None
        win = on_activate(a)
        if prof or page:
            win.navigate_to(prof, page)
        return 0

    app.connect("activate", on_activate)
    app.connect("command-line", on_cmd)
    argv = ["vatio"]
    if profile_id:
        argv += ["--profile", profile_id]
    if page_id:
        argv += ["--page", page_id]
    app.run(argv)
