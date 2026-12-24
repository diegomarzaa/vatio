// Vatio — GNOME Shell interface. Talks exclusively via D-Bus to the `vatio` user daemon.
// Supports Quick Settings (default) or dedicated Top Bar indicator (config: ui_location).

import GObject from 'gi://GObject';
import St from 'gi://St';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import Shell from 'gi://Shell';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BUS = 'io.github.Vatio';
const PATH = '/io/github/Vatio';
const XML = `<node><interface name="io.github.Vatio">
  <method name="GetState"><arg type="s" direction="out"/></method>
  <method name="Refresh"/>
  <method name="MenuClosed"/>
  <method name="Call"><arg name="action" type="s" direction="in"/><arg type="s" direction="out"/></method>
  <method name="Open"><arg name="what" type="s" direction="in"/></method>
  <method name="Preview"><arg name="profile" type="s" direction="in"/><arg type="s" direction="out"/></method>
  <method name="WindowEvent"><arg name="kind" type="s" direction="in"/><arg type="i" direction="in"/>
    <arg type="b" direction="in"/></method>
  <signal name="StateChanged"><arg type="s"/></signal>
</interface></node>`;
const VatioProxy = Gio.DBusProxy.makeProxyWrapper(XML);
const TOUCH_MS = 2500; // avoid polling clobbering optimistic toggle transitions

// ---------------------------------------------------------------- reusable UI elements

function rowButton(icon, cb, tooltip = '') {
    const btn = new St.Button({
        child: new St.Icon({icon_name: icon, style_class: 'popup-menu-icon'}),
        style_class: 'vatio-edit', can_focus: true, track_hover: true,
        y_align: Clutter.ActorAlign.CENTER, accessible_name: tooltip,
    });
    btn.connect('clicked', () => cb());
    return btn;
}

function fmtMinutes(mins) {
    if (mins < 0)
        return 'indefinite';
    if (mins >= 60) {
        const h = Math.floor(mins / 60);
        const m = mins % 60;
        return m ? `${h}h ${m}m` : `${h}h`;
    }
    return `${mins}m`;
}

class ScrollMenuSection extends PopupMenu.PopupMenuSection {
    constructor() {
        super();
        this.box.y_expand = false;
        this.actor = new St.ScrollView({
            style_class: 'vatio-menu-scroll vfade',
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
            overlay_scrollbars: true,
            enable_mouse_scrolling: true,
            x_expand: true,
            y_expand: false,
            child: this.box,
        });
        this.actor._delegate = this;
        this.actor.clip_to_allocation = true;
    }

    setMaxHeight(px) {
        this.actor.style = `max-height: ${Math.max(220, Math.round(px))}px;`;
        this.actor.queue_relayout();
    }
}

const KeepItem = GObject.registerClass(
class KeepItem extends PopupMenu.PopupMenuItem {
    _init(text, cb, iconName = null, extraButtons = []) {
        super._init(text);
        if (iconName)
            this.insert_child_below(new St.Icon({icon_name: iconName, style_class: 'popup-menu-icon'}), this.label);
        this.label.x_expand = true;
        this.label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        for (const b of extraButtons)
            this.add_child(b);
        this._cb = cb;
    }

    activate(_event) {
        this._cb?.();
    }
});

const KeepSwitch = GObject.registerClass(
class KeepSwitch extends PopupMenu.PopupSwitchMenuItem {
    _init(text, active, labelClass = null) {
        super._init(text, active);
        this._hint = new St.Label({text: '', style_class: 'vatio-hint', y_align: Clutter.ActorAlign.CENTER});
        this.insert_child_above(this._hint, this.label);
        this.label.x_expand = true;
        this.label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        if (labelClass)
            this.label.add_style_class_name(labelClass);
        if (this._statusBin)
            this._statusBin.x_expand = false;
    }

    setHint(text) {
        this._hint.text = text;
    }

    activate(_event) {
        if (this.reactive)
            this.toggle();
    }
});

const NoticeItem = GObject.registerClass(
class NoticeItem extends PopupMenu.PopupBaseMenuItem {
    _init(onOpen, onDismiss) {
        super._init();
        this._onOpen = onOpen;
        this.add_child(new St.Icon({
            icon_name: 'dialog-warning-symbolic',
            style_class: 'popup-menu-icon vatio-notice-icon',
        }));
        this.label = new St.Label({
            text: '', style_class: 'vatio-notice', x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        this.label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        this.add_child(this.label);
        this.add_child(rowButton('window-close-symbolic', onDismiss, 'Dismiss'));
    }

    activate(event) {
        this._onOpen?.();
        super.activate(event);
    }
});

// 4-state app row: Awake · Efficiency · Throttle · Sleep. Keeps the menu open on click.
const STATES = [
    ['awake', 'weather-clear-symbolic', 'Awake', 'vatio-seg-awake'],
    ['efficiency', 'power-profile-power-saver-symbolic', 'Efficiency', 'vatio-seg-efficiency'],
    ['throttle', 'speedometer-symbolic', 'Throttle', 'vatio-seg-throttle'],
    ['sleep', 'weather-clear-night-symbolic', 'Sleep', 'vatio-seg-sleep'],
];

const AppItem = GObject.registerClass(
class AppItem extends PopupMenu.PopupBaseMenuItem {
    _init(text, onState) {
        super._init();
        this.label = new St.Label({
            text, style_class: 'vatio-app-label', x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        this.label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        this._hint = new St.Label({text: '', style_class: 'vatio-hint', y_align: Clutter.ActorAlign.CENTER});
        this.add_child(this.label);
        this.add_child(this._hint);
        this._baseHint = '';
        this._baseAlert = false;

        const seg = new St.BoxLayout({style_class: 'vatio-seg', y_align: Clutter.ActorAlign.CENTER});
        this._btns = {};
        const order = [];
        for (const [st, icon, name] of STATES) {
            const b = new St.Button({
                child: new St.Icon({icon_name: icon, icon_size: 14}),
                style_class: 'vatio-seg-btn', can_focus: true, track_hover: true, accessible_name: name,
            });
            b.connect('clicked', () => onState(st));
            b.connect('notify::hover', () => {
                if (b.hover) {
                    this._hint.text = name;
                    this._hint.remove_style_class_name('vatio-impact-high');
                } else {
                    this._applyHint();
                }
            });
            this._btns[st] = b;
            order.push(b);
            seg.add_child(b);
        }
        seg.connect('key-press-event', (_a, ev) => {
            const sym = ev.get_key_symbol();
            const cur = order.findIndex(b => b.has_key_focus());
            if (cur === -1 || (sym !== Clutter.KEY_Left && sym !== Clutter.KEY_Right))
                return Clutter.EVENT_PROPAGATE;
            const nxt = (cur + (sym === Clutter.KEY_Right ? 1 : -1) + order.length) % order.length;
            order[nxt].grab_key_focus();
            return Clutter.EVENT_STOP;
        });
        this.add_child(seg);
        this._state = 'awake';
        this._onState = onState;
    }

    setState(st) {
        this._state = st;
        for (const [k, _icon, _n, cls] of STATES) {
            const b = this._btns[k];
            if (k === st) {
                b.add_style_class_name('vatio-seg-on');
                b.add_style_class_name(cls);
            } else {
                b.remove_style_class_name('vatio-seg-on');
                b.remove_style_class_name(cls);
            }
        }
    }

    _applyHint() {
        this._hint.text = this._baseHint;
        if (this._baseAlert)
            this._hint.add_style_class_name('vatio-impact-high');
        else
            this._hint.remove_style_class_name('vatio-impact-high');
    }

    setHint(text, alert = false) {
        this._baseHint = text;
        this._baseAlert = alert;
        if (!Object.values(this._btns).some(b => b.hover))
            this._applyHint();
    }

    activate(_event) {
        this._onState(this._state === 'awake' ? 'sleep' : 'awake');
    }
});

const ProfileItem = GObject.registerClass(
class ProfileItem extends PopupMenu.PopupMenuItem {
    _init(text, cb, {icon = '', badge = '', onEdit = null, extraButtons = []} = {}) {
        super._init(text);
        this._cb = cb;
        if (icon)
            this.insert_child_below(new St.Icon({icon_name: icon, style_class: 'popup-menu-icon'}), this.label);
        this.label.x_expand = true;
        this.label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        if (badge) {
            this.add_child(new St.Label({
                text: badge, style_class: 'vatio-badge',
                y_align: Clutter.ActorAlign.CENTER,
            }));
        }
        for (const b of extraButtons)
            this.add_child(b);
        if (onEdit)
            this.add_child(rowButton('emblem-system-symbolic', onEdit, 'Edit profile'));
    }

    activate(_event) {
        this._cb?.();
    }
});

// Single-row pinned footer so Assistant and Open Vatio never clip off bottom of Quick Settings.
const FooterItem = GObject.registerClass(
class FooterItem extends PopupMenu.PopupBaseMenuItem {
    _init(onAssistant, onSettings) {
        super._init({reactive: false, can_focus: false, style_class: 'vatio-footer-item'});
        const box = new St.BoxLayout({style_class: 'vatio-footer', x_expand: true});

        const makeBtn = (iconName, labelText, cb) => {
            const inner = new St.BoxLayout({style_class: 'vatio-footer-btn-box', x_align: Clutter.ActorAlign.CENTER});
            inner.add_child(new St.Icon({icon_name: iconName, icon_size: 15, y_align: Clutter.ActorAlign.CENTER}));
            inner.add_child(new St.Label({text: labelText, y_align: Clutter.ActorAlign.CENTER}));
            const b = new St.Button({
                child: inner,
                style_class: 'vatio-footer-btn',
                can_focus: true,
                track_hover: true,
                x_expand: true,
            });
            b.connect('clicked', () => cb());
            return b;
        };

        this.assistantBtn = makeBtn('utilities-terminal-symbolic', 'Assistant', onAssistant);
        this.settingsBtn = makeBtn('preferences-system-symbolic', 'Open Vatio', onSettings);
        box.add_child(this.assistantBtn);
        box.add_child(this.settingsBtn);
        this.add_child(box);
    }

    setShowAssistant(show) {
        this.assistantBtn.visible = !!show;
    }
});

function chip(text, icon, kind) {
    const box = new St.BoxLayout({style_class: `vatio-chip vatio-chip-${kind}`});
    if (icon)
        box.add_child(new St.Icon({icon_name: icon, icon_size: 12, style_class: 'vatio-chip-icon'}));
    box.add_child(new St.Label({text, y_align: Clutter.ActorAlign.CENTER}));
    return box;
}

function names(list, max = 3) {
    if (list.length <= max)
        return list.join(', ');
    return `${list.slice(0, max).join(', ')} +${list.length - max}`;
}

function safeRemoveAll(section) {
    if (!section)
        return;
    for (let p = section; p; p = p._parent)
        p._activeMenuItem = null;
    const top = section._getTopMenu?.();
    if (top)
        top._activeMenuItem = null;
    section.removeAll();
}

// ---------------------------------------------------------------- hosts (Quick Settings or Top Bar)

const PanelButton = GObject.registerClass(
class PanelButton extends PanelMenu.Button {
    _init(gicon, onMiddle, onScroll) {
        super._init(0.0, 'Vatio');
        this._onMiddle = onMiddle;
        this._onScroll = onScroll;
        const box = new St.BoxLayout({style_class: 'panel-status-menu-box'});
        this.icon = new St.Icon({gicon, style_class: 'system-status-icon'});
        this.text = new St.Label({
            text: '', y_align: Clutter.ActorAlign.CENTER,
            style_class: 'vatio-panel-label', visible: false,
        });
        box.add_child(this.icon);
        box.add_child(this.text);
        this.add_child(box);
    }

    vfunc_event(event) {
        if (event.type() === Clutter.EventType.BUTTON_PRESS && event.get_button() === Clutter.BUTTON_MIDDLE) {
            this._onMiddle?.();
            return Clutter.EVENT_STOP;
        }
        if (event.type() === Clutter.EventType.SCROLL) {
            const dir = event.get_scroll_direction();
            const step = dir === Clutter.ScrollDirection.UP ? 1 : dir === Clutter.ScrollDirection.DOWN ? -1 : 0;
            if (step && this._onScroll?.(step))
                return Clutter.EVENT_STOP;
        }
        return super.vfunc_event(event);
    }
});

class PanelHost {
    constructor(ctrl, uuid) {
        this.kind = 'panel';
        this.button = new PanelButton(ctrl.icons.normal, () => ctrl.quickToggle(), s => ctrl.onScroll(s));
        this.menu = this.button.menu;
        this.menu.actor.add_style_class_name('vatio-menu');
        Main.panel.addToStatusArea(uuid, this.button);
    }

    update(s, gicon) {
        this.button.icon.gicon = gicon;
        this.button.text.text = s.panel_text || '';
        this.button.text.visible = !!s.panel_text;
    }

    destroy() {
        this.button.destroy();
    }
}

const VatioToggle = GObject.registerClass(
class VatioToggle extends QuickSettings.QuickMenuToggle {
    _init(gicon, onClick) {
        super._init({title: 'Vatio', gicon, toggleMode: false});
        this.menu.setHeader(gicon, 'Vatio', '');
        this.connect('clicked', () => onClick());
    }
});

const VatioIndicator = GObject.registerClass(
class VatioIndicator extends QuickSettings.SystemIndicator {
    _init(gicon, onClick) {
        super._init();
        this.dot = this._addIndicator();
        this.dot.gicon = gicon;
        this.dot.visible = false;
        this.panelLabel = new St.Label({
            text: '',
            y_align: Clutter.ActorAlign.CENTER,
            style_class: 'vatio-panel-qs-label',
            visible: false,
        });
        this.add_child(this.panelLabel);
        this.toggle = new VatioToggle(gicon, onClick);
        this.quickSettingsItems.push(this.toggle);
    }
});

class QuickHost {
    constructor(ctrl) {
        this.kind = 'quick';
        this.ind = new VatioIndicator(ctrl.icons.normal, () => ctrl.quickToggle());
        this.menu = this.ind.toggle.menu;
        Main.panel.statusArea.quickSettings.addExternalIndicator(this.ind);
    }

    update(s, gicon) {
        const t = this.ind.toggle;
        t.gicon = gicon;
        if (!s.online) {
            t.checked = false;
            t.subtitle = 'Stopped';
            this.menu.setHeader(gicon, 'Vatio', 'Service is stopped');
            this.ind.dot.visible = false;
            this.ind.panelLabel.visible = false;
            return;
        }
        t.checked = s.active !== 'normal' || !!s.modified || !!s.work_mode || !!s.goal?.active;
        const w = s.battery?.on_battery && typeof s.battery?.watts === 'number'
            ? ` · ${s.battery.watts.toFixed(1)} W` : '';
        if (s.goal?.active) {
            t.subtitle = `Goal ${s.goal.target_label}${w}`;
        } else if (s.work_mode && s.active === 'normal' && !s.modified) {
            t.subtitle = s.work_mode_min > 0 ? `Awake · ${fmtMinutes(s.work_mode_min)}` : 'Keep Awake';
        } else {
            t.subtitle = `${s.short_mode_label || s.mode_label}${w}`;
        }
        this.menu.setHeader(gicon, 'Vatio', s.summary);
        this.ind.dot.gicon = gicon;
        this.ind.dot.visible = s.icon !== 'normal' || !!s.work_mode || !!s.top_up || !!s.panel_text || !!s.goal?.active;
        this.ind.panelLabel.text = s.panel_text || '';
        this.ind.panelLabel.visible = !!s.panel_text;
    }

    destroy() {
        this.ind.quickSettingsItems.forEach(i => i.destroy());
        this.ind.destroy();
    }
}

// ---------------------------------------------------------------- controller

class Controller {
    constructor(ext) {
        this.uuid = ext.uuid;
        this.icons = {
            normal: Gio.icon_new_for_string(`${ext.path}/icons/vatio-symbolic.svg`),
            saving: Gio.icon_new_for_string(`${ext.path}/icons/vatio-saving-symbolic.svg`),
            alert: Gio.icon_new_for_string(`${ext.path}/icons/vatio-alert-symbolic.svg`),
        };
        this._cancellable = new Gio.Cancellable();
        this._proxy = null;
        this._signalId = 0;
        this._state = null;
        this._touched = {};
        this._timeouts = new Set();
        this._lastProfile = null;
        this._dockerExpanded = {};
        this._previewTimer = null;
        this._hovered = null;
        this._attach('quick');
        this._watchWindows();
        this._watch = Gio.bus_watch_name(Gio.BusType.SESSION, BUS, Gio.BusNameWatcherFlags.NONE,
            () => this._connectProxy(), () => this._setOffline());
    }

    _attach(kind) {
        if (this._host?.menu)
            this._host.menu.disconnectObject(this);
        this._host?.destroy();
        this._host = kind === 'quick' ? new QuickHost(this) : new PanelHost(this, this.uuid);
        this._sig = {};
        this._buildMenu(this._host.menu);
        this._syncScrollHeight();
        this._host.menu.connectObject('open-state-changed', (_m, open) => this._onOpen(open), this);
        if (this._state)
            this._render(this._state);
        else
            this._setOffline();
    }

    _syncScrollHeight() {
        if (!this._scrollSection)
            return;
        const monH = Main.layoutManager.primaryMonitor?.height ?? 900;
        const ratio = this._host?.kind === 'quick' ? 0.42 : 0.68;
        this._scrollSection.setMaxHeight(monH * ratio);
    }

    _onOpen(open) {
        if (open)
            this._syncScrollHeight();
        if (!this._proxy)
            return;
        if (open) {
            this._sig.apps = null;
            if (this._state)
                this._render(this._state);
            this._proxy.RefreshRemote(() => {});
        } else {
            this._proxy.MenuClosedRemote(() => {});
        }
    }

    quickToggle() {
        const s = this._state;
        if (!s) {
            this._startDaemon();
            return;
        }
        if (s.active !== 'normal' || s.modified)
            this._applyProfile('normal');
        else
            this._applyProfile(this._lastProfile ?? s.profiles.find(p => p.id !== 'normal')?.id ?? 'normal');
    }

    onScroll(step) {
        const s = this._state;
        if (!s || s.panel_scroll !== 'profile' || !s.profiles?.length)
            return false;
        const idx = Math.max(0, s.profiles.findIndex(p => p.id === s.base_profile));
        const next = s.profiles[(idx - step + s.profiles.length) % s.profiles.length];
        if (next)
            this._applyProfile(next.id);
        return true;
    }

    // ------------------------------------------------------------ window events -> daemon

    _watchWindows() {
        const send = (kind, win) => {
            if (!this._proxy || !win)
                return;
            let flag = false;
            if (kind === 'focus' || kind === 'fullscreen') {
                flag = win.is_fullscreen();
            } else if (kind === 'minimize') {
                const app = Shell.WindowTracker.get_default().get_window_app(win);
                flag = app ? app.get_windows().every(w => w.minimized) : true;
            }
            this._proxy.WindowEventRemote(kind, win.get_pid(), flag, () => {});
        };
        const follow = win => {
            if (this._fsWin)
                this._fsWin.disconnectObject(this);
            this._fsWin = win;
            if (win)
                win.connectObject('notify::fullscreen', () => send('fullscreen', win), this);
        };
        this._unfollow = () => follow(null);
        global.display.connectObject(
            'notify::focus-window', () => {
                follow(global.display.focus_window);
                send('focus', global.display.focus_window);
            },
            'window-created', (_d, win) => send('created', win),
            this,
        );
        global.window_manager.connectObject(
            'minimize', (_wm, actor) => send('minimize', actor.meta_window),
            'unminimize', (_wm, actor) => send('unminimize', actor.meta_window),
            this,
        );
    }

    // ------------------------------------------------------------ menu structure

    _buildMenu(m) {
        this._scrollSection = new ScrollMenuSection();
        const sc = this._scrollSection;

        this._summaryItem = new PopupMenu.PopupMenuItem('…', {reactive: false, can_focus: false});
        this._summaryItem.label.add_style_class_name('vatio-summary');
        this._noticeItem = new NoticeItem(
            () => this._open(!this._state?.ai ? 'settings'
                : this._state.notice_kind === 'dgpu' ? 'assistant_dgpu' : 'assistant_event'),
            () => this._call({type: 'dismiss_alert', dgpu: this._state?.notice_kind === 'dgpu'}));
        this._offlineItem = new PopupMenu.PopupMenuItem('Vatio service is stopped · Start');
        this._offlineItem.connect('activate', () => this._startDaemon());
        this._contextSection = new PopupMenu.PopupMenuSection();
        [this._summaryItem, this._noticeItem, this._offlineItem].forEach(i => sc.addMenuItem(i));
        sc.addMenuItem(this._contextSection);

        this._sepContext = new PopupMenu.PopupSeparatorMenuItem();
        sc.addMenuItem(this._sepContext);
        this._profilesSection = new PopupMenu.PopupMenuSection();
        sc.addMenuItem(this._profilesSection);
        this._previewItem = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        this._previewBox = new St.Widget({
            layout_manager: new Clutter.FlowLayout({column_spacing: 6, row_spacing: 6, snap_to_grid: false}),
            x_expand: true, style_class: 'vatio-preview',
        });
        this._previewItem.add_child(this._previewBox);
        sc.addMenuItem(this._previewItem);

        this._sep2 = new PopupMenu.PopupSeparatorMenuItem();
        sc.addMenuItem(this._sep2);

        this._appsSub = new PopupMenu.PopupSubMenuMenuItem('Apps');
        this._dockerSub = new PopupMenu.PopupSubMenuMenuItem('Docker');
        for (const sub of [this._appsSub, this._dockerSub]) {
            sub.menu.actor.add_style_class_name('vatio-scroll');
            sub.menu.actor.add_style_class_name('vfade');
            sub.menu.actor.vscrollbar_policy = St.PolicyType.AUTOMATIC;
            sub.menu.actor.hscrollbar_policy = St.PolicyType.NEVER;
            sub.menu._needsScrollbar = () => true;
            sc.addMenuItem(sub);
        }
        this._togglesSection = new PopupMenu.PopupMenuSection();
        sc.addMenuItem(this._togglesSection);

        this._sep3 = new PopupMenu.PopupSeparatorMenuItem();
        sc.addMenuItem(this._sep3);
        this._screenItem = new PopupMenu.PopupImageMenuItem('Turn Off Screen', 'video-display-symbolic');
        this._screenItem.connect('activate', () => this._call({type: 'screen_off'}));
        sc.addMenuItem(this._screenItem);

        this._keepAwakeSub = new PopupMenu.PopupSubMenuMenuItem('Keep Awake', true);
        this._keepAwakeSub.icon.icon_name = 'alarm-symbolic';
        const kaOpts = [
            ['Keep awake + screen off · 4h', 240, true],
            ['Keep awake + screen off · 1h', 60, true],
            ['Keep awake (screen on) · 2h', 120, false],
        ];
        for (const [label, mins, blank] of kaOpts) {
            const it = new PopupMenu.PopupMenuItem(label);
            it.connect('activate', () => this._call({type: 'work_screen_off', minutes: mins, blank}));
            this._keepAwakeSub.menu.addMenuItem(it);
        }
        sc.addMenuItem(this._keepAwakeSub);

        m.addMenuItem(sc);

        this._sepFooter = new PopupMenu.PopupSeparatorMenuItem();
        m.addMenuItem(this._sepFooter);
        this._footerItem = new FooterItem(
            () => this._open('assistant'),
            () => this._open('settings'),
        );
        m.addMenuItem(this._footerItem);
    }

    _onlineItems() {
        const isPanel = this._host.kind === 'panel';
        return [
            [this._summaryItem, isPanel],
            [this._contextSection, true],
            [this._profilesSection, true],
            [this._sep2, true],
            [this._appsSub, true],
            [this._togglesSection, true],
            [this._sep3, true],
            [this._screenItem, true],
            [this._sepFooter, true],
            [this._footerItem, true],
        ];
    }

    // ------------------------------------------------------------ D-Bus

    _connectProxy() {
        new VatioProxy(Gio.DBus.session, BUS, PATH, (proxy, error) => {
            if (error || this._cancellable?.is_cancelled())
                return;
            if (this._proxy && this._signalId)
                this._proxy.disconnectSignal(this._signalId);
            this._proxy = proxy;
            this._signalId = proxy.connectSignal('StateChanged', (_p, _s, [json]) => this._renderJson(json));
            proxy.GetStateRemote((res, err) => {
                if (!err && !this._cancellable?.is_cancelled())
                    this._renderJson(res[0]);
            });
        });
    }

    _setOffline() {
        if (this._proxy && this._signalId)
            this._proxy.disconnectSignal(this._signalId);
        this._proxy = null;
        this._signalId = 0;
        this._state = null;
        this._offlineItem.visible = true;
        this._noticeItem.visible = false;
        this._sepContext.visible = false;
        this._previewItem.visible = false;
        this._dockerSub.visible = false;
        this._keepAwakeSub.visible = false;
        safeRemoveAll(this._contextSection);
        this._onlineItems().forEach(([i]) => (i.visible = false));
        this._sepFooter.visible = true;
        this._footerItem.visible = true;
        this._footerItem.setShowAssistant(false);
        safeRemoveAll(this._profilesSection);
        safeRemoveAll(this._togglesSection);
        this._sig = {};
        this._host.update({online: false, panel_text: '', active: 'normal', mode_label: 'Stopped',
            summary: '', icon: 'normal'}, this.icons.normal);
    }

    _call(action, touchKeys = [], onDone = null) {
        if (!this._proxy)
            return;
        this._proxy.CallRemote(JSON.stringify(action), (res, err) => {
            if (this._cancellable?.is_cancelled())
                return;
            const msg = err ? err.message : res[0];
            if (msg) {
                for (const k of touchKeys)
                    delete this._touched[k];
                Main.notify('Vatio', msg);
                if (this._state)
                    this._render(this._state);
            }
            onDone?.(msg);
        });
    }

    _open(what) {
        if (this._proxy) {
            this._proxy.OpenRemote(what, () => {});
        } else if (what === 'settings' || what.startsWith('profile:') || what.startsWith('page:')) {
            const bin = GLib.find_program_in_path('vatio') ?? `${GLib.get_home_dir()}/.local/bin/vatio`;
            const argv = [bin, 'settings'];
            if (what.startsWith('profile:'))
                argv.push('--profile', what.slice('profile:'.length));
            else if (what.startsWith('page:'))
                argv.push('--page', what.slice('page:'.length));
            try {
                Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE);
            } catch (e) {
                Main.notify('Vatio', `Could not launch Vatio (${bin}): ${e.message}`);
            }
        } else {
            this._startDaemon();
        }
        this._host.menu.close();
    }

    _startDaemon() {
        try {
            const p = Gio.Subprocess.new(['systemctl', '--user', 'start', 'vatio.service'],
                Gio.SubprocessFlags.NONE);
            p.wait_check_async(this._cancellable, (_proc, res) => {
                if (this._cancellable?.is_cancelled())
                    return;
                try {
                    _proc.wait_check_finish(res);
                } catch (e) {
                    if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        Main.notify('Vatio', `Could not start daemon: ${e.message}`);
                }
            });
        } catch (e) {
            Main.notify('Vatio', `Could not start daemon: ${e.message}`);
        }
    }

    _later(ms, fn) {
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._timeouts?.delete(id);
            fn();
            return GLib.SOURCE_REMOVE;
        });
        this._timeouts.add(id);
        return id;
    }

    _touch(key) {
        this._touched[key] = Date.now();
    }

    _fresh(key) {
        return Date.now() - (this._touched[key] ?? 0) > TOUCH_MS;
    }

    // ------------------------------------------------------------ render state

    _renderJson(json) {
        try {
            const s = JSON.parse(json);
            s.online = true;
            if (s.ui_location && s.ui_location !== this._host.kind) {
                this._state = s;
                this._attach(s.ui_location);
                return;
            }
            this._render(s);
        } catch (e) {
            console.error(`Vatio: ${e}`);
        }
    }

    _render(s) {
        this._state = s;
        if (s.base_profile && s.base_profile !== 'normal')
            this._lastProfile = s.base_profile;
        this._host.update(s, this.icons[s.icon] ?? this.icons.normal);

        // Keep lightweight structural items up to date even when closed so Quick Settings
        // measures exact target height before starting its open animation.
        this._offlineItem.visible = false;
        this._onlineItems().forEach(([i, show]) => (i.visible = show));
        this._footerItem.setShowAssistant(!!s.ai);
        this._keepAwakeSub.visible = !s.work_mode;
        this._dockerSub.visible = s.containers.length > 0;
        this._summaryItem.label.text = s.summary;
        this._noticeItem.visible = !!s.notice;
        this._noticeItem.label.text = s.notice || '';

        this._renderContext(s);
        this._sepContext.visible = this._noticeItem.visible || this._contextSection.numMenuItems > 0;
        this._renderProfiles(s);
        this._renderQuick(s);

        if (!this._host.menu.isOpen && this._sig.apps && this._sig.docker)
            return;

        this._renderApps(s);
        this._renderDocker(s);
    }

    _renderContext(s) {
        const gSig = s.goal?.active ? `${s.goal.target_label}:${s.goal.budget_w}` : '';
        const sig = `${s.can_top_up}|${s.top_up}|${s.work_mode}|${s.work_mode_min}|${s.rules_paused_min}|${s.profile_expires_min}|${gSig}`;
        if (sig === this._sig.context)
            return;
        this._sig.context = sig;
        safeRemoveAll(this._contextSection);
        if (s.goal?.active) {
            const cancelBtn = rowButton('window-close-symbolic', () => this._call({type: 'cancel_goal'}), 'Cancel goal');
            this._contextSection.addMenuItem(new KeepItem(
                `Goal ${s.goal.target_label} · ≤ ${s.goal.budget_w.toFixed(1)} W`,
                () => this._open('page:overview'),
                'preferences-system-time-symbolic',
                [cancelBtn]));
        }
        if (s.top_up) {
            this._contextSection.addMenuItem(new KeepItem(
                'Charging to 100% · Restore limit',
                () => this._call({type: 'top_up', enabled: false}),
                'battery-level-100-charged-symbolic'));
        } else if (s.can_top_up) {
            this._contextSection.addMenuItem(new KeepItem(
                'Charge to 100% this time',
                () => this._call({type: 'top_up', enabled: true}),
                'battery-level-100-charged-symbolic'));
        }
        if (s.work_mode) {
            const left = s.work_mode_min > 0 ? ` (${fmtMinutes(s.work_mode_min)} left)` : ' (indefinite)';
            const btns = [
                rowButton('video-display-symbolic', () => this._call({type: 'screen_off'}), 'Turn off screen now'),
                rowButton('window-close-symbolic', () => this._call({type: 'cancel_work_screen_off'}), 'Stop keep awake'),
            ];
            this._contextSection.addMenuItem(new KeepItem(
                `Keep awake${left}`,
                () => this._call({type: 'cancel_work_screen_off'}),
                'alarm-symbolic',
                btns));
        }
        if (s.rules_paused_min > 0) {
            this._contextSection.addMenuItem(new KeepItem(
                `Rules paused (${s.rules_paused_min}m) · Resume`,
                () => this._call({type: 'pause_rules', minutes: 0}),
                'media-playback-start-symbolic'));
        }
        if (s.profile_expires_min > 0) {
            this._contextSection.addMenuItem(new KeepItem(
                `Temporary profile (${s.profile_expires_min}m) · Normal`,
                () => this._applyProfile('normal'),
                'preferences-system-time-symbolic'));
        }
    }

    _renderProfiles(s) {
        const sig = JSON.stringify(s.profiles) + (s.suggestion?.id ?? '') + `${s.active === 'custom'}|${s.modified}`;
        if (sig !== this._sig.profiles) {
            this._sig.profiles = sig;
            safeRemoveAll(this._profilesSection);
            this._profileItems = {};
            if (s.modified) {
                const btns = [];
                if (s.active !== 'custom') {
                    btns.push(rowButton('document-save-symbolic',
                        () => this._call({type: 'update_current_profile'}), 'Update current profile'));
                }
                btns.push(rowButton('list-add-symbolic', () => {
                    const id = `profile-${GLib.DateTime.new_now_local().format('%H%M%S')}`;
                    this._call({type: 'save_current', name: 'My profile', id}, [], err => {
                        if (!err)
                            this._open(`profile:${id}`);
                    });
                }, 'Save as new profile'));
                btns.push(rowButton('edit-undo-symbolic', () => this._applyProfile('normal'), 'Restore Normal'));
                const label = s.active === 'custom' ? 'Custom' : 'Unsaved changes';
                const it = new ProfileItem(label, () => {}, {extraButtons: btns});
                if (s.active === 'custom')
                    it.setOrnament(PopupMenu.Ornament.DOT);
                else
                    it.label.add_style_class_name('vatio-sub-indent');
                this._profilesSection.addMenuItem(it);
            }
            for (const p of s.profiles) {
                const edit = p.id === 'normal' ? null : () => this._open(`profile:${p.id}`);
                const badge = s.suggestion?.id === p.id ? 'suggested' : '';
                const it = new ProfileItem(p.name, () => this._applyProfile(p.id),
                    {icon: p.icon || '', badge, onEdit: edit});
                it.connect('notify::active', () => this._schedulePreview(it.active ? p.id : null));
                this._profileItems[p.id] = it;
                this._profilesSection.addMenuItem(it);
            }
        }
        if (this._fresh('profile'))
            this._markProfile(s.active);
        this._showPreview(this._hovered ?? null);
    }

    _markProfile(active) {
        for (const [id, it] of Object.entries(this._profileItems ?? {}))
            it.setOrnament(id === active ? PopupMenu.Ornament.DOT : PopupMenu.Ornament.NONE);
    }

    _schedulePreview(id) {
        if (this._previewTimer) {
            GLib.Source.remove(this._previewTimer);
            this._timeouts.delete(this._previewTimer);
            this._previewTimer = null;
        }
        if (id) {
            this._showPreview(id);
        } else {
            this._previewTimer = this._later(90, () => {
                this._previewTimer = null;
                this._showPreview(null);
            });
        }
    }

    _showPreview(id) {
        this._hovered = id;
        const s = this._state;
        const target = id ?? (s?.active !== 'normal' && s?.active !== 'custom' ? s?.active : null);
        const pv = target ? s?.previews?.[target] : null;
        this._previewBox.destroy_all_children();
        if (!target) {
            this._previewItem.visible = false;
            return;
        }
        this._previewItem.visible = true;
        if (!pv) {
            this._previewBox.add_child(new St.Label({
                text: 'Calculating…',
                style_class: 'vatio-hint', y_align: Clutter.ActorAlign.CENTER,
            }));
            return;
        }
        const chips = [];
        if (pv.normal) {
            chips.push(chip('Restore everything back to Normal', 'edit-undo-symbolic', 'neutral'));
        } else {
            if (pv.watts)
                chips.push(chip(pv.hours ? `${pv.watts} · ≈ ${pv.hours}` : pv.watts, 'battery-good-symbolic', 'energy'));
            if (pv.sleep.length)
                chips.push(chip(`Sleep ${names(pv.sleep)}`, 'weather-clear-night-symbolic', 'sleep'));
            if (pv.efficiency?.length)
                chips.push(chip(`Efficiency ${names(pv.efficiency)}`, 'power-profile-power-saver-symbolic', 'efficiency'));
            if (pv.throttle.length)
                chips.push(chip(`Throttle ${names(pv.throttle)}`, 'speedometer-symbolic', 'throttle'));
            if (pv.containers)
                chips.push(chip(`${pv.containers} paused containers`, 'package-x-generic-symbolic', 'docker'));
            if (pv.shared?.length)
                chips.push(chip(`Shared cgroup: ${pv.shared.length}`, 'dialog-warning-symbolic', 'warn'));
            const room = Math.max(0, 4 - chips.length);
            for (const t of pv.tweaks.slice(0, pv.tweaks.length > room && room > 0 ? room - 1 : room))
                chips.push(chip(t.text, t.icon, 'system'));
            if (pv.tweaks.length > room && room > 0)
                chips.push(chip(`+${pv.tweaks.length - room + 1} more`, null, 'system'));
            if (!chips.length)
                chips.push(chip('No changes right now', 'emblem-ok-symbolic', 'neutral'));
        }
        chips.forEach(c => this._previewBox.add_child(c));
        this._previewBox.opacity = 160;
        this._previewBox.ease({opacity: 255, duration: 110, mode: Clutter.AnimationMode.EASE_OUT_QUAD});
    }

    _applyProfile(id) {
        this._touch('profile');
        this._markProfile(id);
        this._call({type: 'apply_profile', profile: id}, ['profile']);
    }

    _renderQuick(s) {
        const sig = s.toggles.map(t => t.key).join();
        if (sig !== this._sig.toggles) {
            this._sig.toggles = sig;
            safeRemoveAll(this._togglesSection);
            this._toggleItems = {};
            for (const t of s.toggles) {
                const it = new KeepSwitch(t.label, t.value);
                it.connect('toggled', (_i, on) => {
                    this._touch(`t:${t.key}`);
                    this._call({type: 'set_tweak', key: t.key, value: on, track: true}, [`t:${t.key}`]);
                });
                this._toggleItems[t.key] = it;
                this._togglesSection.addMenuItem(it);
            }
        }
        this._togglesSection.visible = s.toggles.length > 0;
        for (const t of s.toggles) {
            const it = this._toggleItems[t.key];
            if (!it)
                continue;
            it.setSensitive(t.enabled);
            it.setHint(!t.enabled && !s.helper_ok && t.key === 'boost' ? 'no helper' : '');
            if (this._fresh(`t:${t.key}`))
                it.setToggleState(t.value);
        }
    }

    _renderApps(s) {
        const sig = s.apps.map(a => a.key).sort().join();
        if (sig !== this._sig.apps) {
            this._sig.apps = sig;
            const menu = this._appsSub.menu;
            safeRemoveAll(menu);
            this._appItems = {};
            let kind = 'app';
            for (const a of s.apps) {
                if (a.kind !== kind) {
                    kind = a.kind;
                    menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem('Background'));
                }
                const it = new AppItem(a.label, st => this._setAppState(a.key, st));
                this._appItems[a.key] = it;
                menu.addMenuItem(it);
            }
        }
        for (const a of s.apps) {
            const it = this._appItems[a.key];
            if (!it)
                continue;
            const st = a.state ?? (a.frozen ? 'sleep' : a.efficient ? 'efficiency' : a.throttled ? 'throttle' : 'awake');
            const alert = !a.frozen && a.impact === 'high';
            const wTxt = (a.est_watts ?? 0) >= 0.1 ? `${a.est_watts.toFixed(1)} W` : '';
            const hint = a.shared ? `with ${a.shared}`
                : st === 'sleep' ? 'asleep'
                    : st === 'efficiency' ? (wTxt ? `eco · ${wTxt}` : 'efficiency')
                        : st === 'throttle' ? (wTxt ? `cap · ${wTxt}` : 'throttled')
                            : alert ? (wTxt ? `${wTxt} · ${a.cpu}%` : `High · ${a.cpu}%`)
                                : (wTxt ? `≈ ${wTxt}` : (a.cpu >= 1 ? `${a.cpu}%` : ''));
            it.setHint(hint, alert);
            if (this._fresh(`a:${a.key}`))
                it.setState(st);
        }
        const asleep = s.apps.filter(a => a.frozen).length;
        const eff = s.apps.filter(a => !a.frozen && a.efficient).length;
        const slow = s.apps.filter(a => !a.frozen && !a.efficient && a.throttled).length;
        const bits = [
            asleep ? `${asleep} asleep` : '',
            eff ? `${eff} eco` : '',
            slow ? `${slow} throttled` : '',
        ].filter(Boolean);
        this._appsSub.label.text = bits.length ? `Apps · ${bits.join(' · ')}` : 'Apps';
    }

    _setAppState(key, st) {
        const a = this._state?.apps.find(x => x.key === key);
        if (!a)
            return;
        this._touch(`a:${key}`);
        this._appItems[key]?.setState(st);
        this._call({type: 'set_app_state', app: key, state: st}, [`a:${key}`]);
    }

    _renderDocker(s) {
        this._dockerSub.visible = s.containers.length > 0;
        const dg = s.docker_groups ?? {groups: [], singles: s.containers};
        const sig = JSON.stringify([dg.groups.map(g => [g.name, g.containers.map(c => c.name)]),
            dg.singles.map(c => c.name)]);
        if (sig !== this._sig.docker) {
            this._sig.docker = sig;
            const menu = this._dockerSub.menu;
            safeRemoveAll(menu);
            this._dockerItems = {};
            this._dockerGroupItems = {};
            this._dockerAllItem = new KeepSwitch('All containers', true);
            this._dockerAllItem.connect('toggled', (_i, on) => this._dockerAll(on));
            menu.addMenuItem(this._dockerAllItem);
            menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

            for (const grp of dg.groups) {
                const expanded = !!this._dockerExpanded[grp.name];
                const gItem = new KeepSwitch(`${grp.name} · ${grp.containers.length}`, true, 'vatio-docker-label');
                const children = [];
                const arrow = rowButton(expanded ? 'pan-down-symbolic' : 'pan-end-symbolic', () => {
                    const next = !this._dockerExpanded[grp.name];
                    this._dockerExpanded[grp.name] = next;
                    arrow.child.icon_name = next ? 'pan-down-symbolic' : 'pan-end-symbolic';
                    children.forEach(ch => (ch.visible = next));
                }, 'Show containers');
                gItem.insert_child_below(arrow, gItem.label);
                gItem.connect('toggled', (_i, on) => this._dockerGroup(grp.name, on));
                this._dockerGroupItems[grp.name] = gItem;
                menu.addMenuItem(gItem);
                for (const c of grp.containers) {
                    const it = new KeepSwitch(c.name, !c.paused, 'vatio-docker-label');
                    it.add_style_class_name('vatio-sub-indent');
                    it.visible = expanded;
                    it.connect('toggled', (_i, on) => {
                        this._touch(`d:${c.name}`);
                        this._call({type: on ? 'unpause_container' : 'pause_container', name: c.name},
                            [`d:${c.name}`]);
                    });
                    children.push(it);
                    this._dockerItems[c.name] = it;
                    menu.addMenuItem(it);
                }
            }
            for (const c of dg.singles) {
                const it = new KeepSwitch(c.name, !c.paused, 'vatio-docker-label');
                it.connect('toggled', (_i, on) => {
                    this._touch(`d:${c.name}`);
                    this._call({type: on ? 'unpause_container' : 'pause_container', name: c.name},
                        [`d:${c.name}`]);
                });
                this._dockerItems[c.name] = it;
                menu.addMenuItem(it);
            }
        }
        for (const c of s.containers) {
            if (this._fresh(`d:${c.name}`))
                this._dockerItems[c.name]?.setToggleState(!c.paused);
        }
        for (const grp of dg.groups) {
            const gItem = this._dockerGroupItems[grp.name];
            if (!gItem)
                continue;
            const total = grp.containers.length;
            const running = grp.containers.filter(c => !c.paused).length;
            gItem.setHint(running === 0 ? 'paused' : (running < total ? `${running}/${total} on` : ''));
            if (this._fresh(`dg:${grp.name}`))
                gItem.setToggleState(running > 0);
        }
        const paused = s.containers.filter(c => c.paused).length;
        if (this._fresh('d:all'))
            this._dockerAllItem?.setToggleState(paused < s.containers.length);
        this._dockerSub.label.text = paused ? `Docker · ${paused} paused` : 'Docker';
    }

    _dockerGroup(grpName, run) {
        const grp = this._state?.docker_groups?.groups?.find(g => g.name === grpName);
        if (!grp)
            return;
        this._touch(`dg:${grpName}`);
        const list = grp.containers.filter(c => c.paused === run).map(c => c.name);
        const touchKeys = [`dg:${grpName}`, ...list.map(n => `d:${n}`)];
        for (const n of list) {
            this._touch(`d:${n}`);
            this._dockerItems[n]?.setToggleState(run);
        }
        if (list.length)
            this._call({type: 'pause_containers', names: list, paused: !run}, touchKeys);
    }

    _dockerAll(run) {
        this._touch('d:all');
        const list = (this._state?.containers ?? []).filter(c => c.paused === run).map(c => c.name);
        const touchKeys = ['d:all', ...list.map(n => `d:${n}`),
            ...Object.keys(this._dockerGroupItems ?? {}).map(g => `dg:${g}`)];
        for (const n of list) {
            this._touch(`d:${n}`);
            this._dockerItems[n]?.setToggleState(run);
        }
        for (const [gName, gItem] of Object.entries(this._dockerGroupItems ?? {})) {
            this._touch(`dg:${gName}`);
            gItem.setToggleState(run);
        }
        if (list.length)
            this._call({type: 'pause_containers', names: list, paused: !run}, touchKeys);
    }

    destroy() {
        this._cancellable?.cancel();
        this._cancellable = null;
        this._unfollow?.();
        this._unfollow = null;
        this._fsWin = null;
        global.display.disconnectObject(this);
        global.window_manager.disconnectObject(this);
        if (this._host?.menu)
            this._host.menu.disconnectObject(this);
        if (this._watch)
            Gio.bus_unwatch_name(this._watch);
        this._watch = 0;
        if (this._proxy && this._signalId)
            this._proxy.disconnectSignal(this._signalId);
        this._signalId = 0;
        this._proxy = null;
        for (const id of this._timeouts)
            GLib.Source.remove(id);
        this._timeouts = null;
        this._previewTimer = null;
        this._state = null;
        this._sig = null;
        this._scrollSection = null;
        this._footerItem = null;
        this._profileItems = null;
        this._toggleItems = null;
        this._appItems = null;
        this._dockerItems = null;
        this._dockerGroupItems = null;
        this.icons = null;
        this._host?.destroy();
        this._host = null;
    }
}

export default class VatioExtension extends Extension {
    enable() {
        this._ctrl = new Controller(this);
    }

    disable() {
        this._ctrl?.destroy();
        this._ctrl = null;
    }
}
