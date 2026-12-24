"""CLI entry point. Everything goes through the Vatio daemon via D-Bus.

Usage:
  vatio                                         background service (started by systemd)
  vatio settings [--profile ID] [--page PAGE]   main window (overview|profiles|apps|automation)
  vatio ask                                     open AI assistant in a terminal
  vatio status [--json]                         current battery/apps status (--json: full context)
  vatio apps                                    list running apps & user services with keys
  vatio doctor [--json]                         check providers, active power daemons, conflicts & capabilities
  vatio audit [--json]                          read-only kernel power audit (with TLP/risk notes)
  vatio report [--json]                         anonymized savings & hardware compatibility report
  vatio profile NAME                            apply a profile ('normal' restores everything)
  vatio restore                                 restore everything back to Normal
  vatio freeze|thaw APP                         sleep / wake an app (0% CPU)
  vatio efficiency|unefficiency APP             idle-schedule an app (CPUWeight=idle) / restore normal
  vatio throttle|unthrottle APP                 CPU-cap / uncap an app
  vatio docker pause|unpause NAME...|--all      pause / resume Docker/Podman containers
  vatio tweak KEY VALUE                         change a system tweak
  vatio test-tweak KEY [VALUE]                  run a reversible A/B battery wattage test for a tweak
  vatio goal <HH:MM|MINUTES|off|status>         reach-a-time battery budget mode
  vatio top-up [on|off]                         charge to 100% once (reverts on unplug)
  vatio keep-awake [MINUTES|off] [--screen-on]  prevent suspend (default 240 min; blanks display unless --screen-on)
  vatio pause-rules [MINUTES|off]               temporarily pause automatic rules
  vatio save-current NAME                       save current state as a new profile
  vatio dismiss-alert                           dismiss the active notice in the menu
  vatio --version | --help                      show version or this help
"""

import json
import sys

from vatio import __version__


def _value(text):
    low = text.strip().lower()
    if low in ("on", "true", "si", "sí", "yes"):
        return True
    if low in ("off", "false", "no"):
        return False
    try:
        return json.loads(text)
    except ValueError:
        return text


def _do(action):
    from vatio import client
    err = client.call(action)
    print(err or "ok")
    return sys.exit(1 if err else 0)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "daemon"
    rest = argv[1:]

    if cmd in ("-V", "--version", "version"):
        print(f"vatio {__version__}")
        return None
    if cmd in ("-h", "--help", "help"):
        print(__doc__.strip())
        return None

    if cmd in ("daemon", "indicator"):
        from vatio.daemon import main as run
        return run()
    if cmd == "settings":
        from vatio.settings import main as run
        prof = argv[argv.index("--profile") + 1] if "--profile" in argv and argv.index("--profile") + 1 < len(argv) else None
        page = argv[argv.index("--page") + 1] if "--page" in argv and argv.index("--page") + 1 < len(argv) else None
        return run(prof, page)
    if cmd == "ask":
        from vatio import client
        err = client.open_ui("assistant")
        if err:
            print(f"Service is not responding: {err}")
            return sys.exit(1)
        return None

    if cmd == "doctor":
        from vatio import client, doctor
        rep = client.doctor_report()
        if "--json" in rest:
            print(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
        else:
            print(doctor.format_doctor_text(rep))
        return None

    if cmd == "audit":
        from vatio import client
        items = client.kernel_audit()
        if "--json" in rest:
            print(json.dumps(items, indent=2, ensure_ascii=False, default=str))
        else:
            for it in items:
                mgr = f" (managed by {it['managed_by']})" if it["managed_by"] else ""
                meas = f" [measured: {it['measured']['delta_w']:+.2f} W]" if it.get("measured") else ""
                print(f"{it['key']:18} {it['status']:11} cur={it['current_text']:16} rec={it['recommended_text']:12} risk={it['risk']}{mgr}{meas}")
        return None

    if cmd == "report":
        from vatio.quirks import build_anonymous_report
        rep = build_anonymous_report()
        print(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
        return None

    if cmd == "profile" and rest:
        return _do({"type": "apply_profile", "profile": " ".join(rest)})
    if cmd == "restore":
        return _do({"type": "restore"})
    if cmd in ("freeze", "thaw", "efficiency", "unefficiency", "throttle", "unthrottle") and rest:
        return _do({"type": cmd, "app": rest[0].lower()})
    if cmd == "docker" and len(rest) >= 2 and rest[0] in ("pause", "unpause"):
        names = "all" if rest[1] == "--all" else rest[1:]
        return _do({"type": "pause_containers", "names": names, "paused": rest[0] == "pause"})
    if cmd == "tweak" and len(rest) >= 2:
        return _do({"type": "set_tweak", "key": rest[0], "value": _value(" ".join(rest[1:]))})
    if cmd == "test-tweak" and rest:
        from vatio import audit, client
        key = rest[0]
        if len(rest) >= 2:
            val = _value(" ".join(rest[1:]))
        else:
            spec = next((s for s in audit.AUDIT_SPECS if s["key"] == key), None)
            if not spec:
                print(f"Specify a value: vatio test-tweak {key} VALUE")
                return sys.exit(2)
            val = spec["recommended"]
        res = client.test_tweak(key, val)
        if res.get("error"):
            print(res["error"])
            return sys.exit(1)
        print(f"{res['key']}={res['value']}: baseline {res['baseline_w']} W -> {res['applied_w']} W "
              f"(delta {res['delta_w']:+.2f} W, {res['verdict']}; reverted to {res['previous']})")
        return None
    if cmd == "goal":
        if not rest or rest[0] == "status":
            from vatio import client
            st = client.state() or {}
            g = st.get("goal")
            if not g:
                print("No active goal")
            else:
                print(f"Target {g['target_label']} · budget {g['budget_w']} W · now {g.get('current_w', '—')} W · tier {g['tier']}")
            return None
        if rest[0].lower() in ("off", "stop", "cancel", "false", "no"):
            return _do({"type": "cancel_goal"})
        return _do({"type": "set_goal", "target": rest[0]})
    if cmd == "top-up":
        enabled = True if not rest else bool(_value(rest[0]))
        return _do({"type": "top_up", "enabled": enabled})
    if cmd in ("keep-awake", "screen-work"):
        blank = "--screen-on" not in rest
        args = [r for r in rest if r != "--screen-on"]
        if args and args[0].lower() in ("off", "stop", "false", "no"):
            return _do({"type": "cancel_work_screen_off"})
        mins = int(args[0]) if args and args[0].isdigit() else 240
        return _do({"type": "work_screen_off", "minutes": mins, "blank": blank})
    if cmd == "pause-rules":
        if rest and rest[0].lower() in ("off", "stop", "0", "false", "no"):
            mins = 0
        else:
            mins = int(rest[0]) if rest and rest[0].isdigit() else 60
        return _do({"type": "pause_rules", "minutes": mins})
    if cmd == "save-current" and rest:
        return _do({"type": "save_current", "name": " ".join(rest)})
    if cmd == "dismiss-alert":
        return _do({"type": "dismiss_alert"})

    if cmd == "status":
        from vatio import ai, client
        from vatio.config import CONTEXT_FILE
        if client.call({"type": "write_context"}) is None:
            ctx = json.loads(CONTEXT_FILE.read_text())
        else:
            ctx = ai.build_context()
        if "--json" in argv:
            print(json.dumps(ctx, indent=2, ensure_ascii=False, default=str))
        else:
            b = ctx["battery"]
            if b.get("present"):
                w_str = f"{b['watts_now']} W" if b.get("watts_now") is not None else "— W"
                print(f"Battery {b['percent']}% · {b['status']} · {w_str} · profile {ctx['active_profile']}")
                if b.get("health_pct"):
                    cyc = f" · {b['cycles']} cycles" if b.get("cycles") else ""
                    print(f"Health {b['health_pct']}%{cyc}")
            else:
                print(f"AC power · profile {ctx['active_profile']}")
            gpu = ctx["dgpu"]
            if gpu.get("present"):
                vendor = gpu.get("vendor", "Discrete")
                print(f"{vendor} GPU: {'awake (' + ', '.join(gpu['users']) + ')' if gpu['awake'] else 'asleep'}")
            states = [a["state"] for a in ctx["apps"]]
            print(
                f"Apps asleep: {states.count('asleep')} · efficiency: {states.count('efficiency')} · "
                f"throttled: {states.count('throttled')} · paused containers: {sum(c['paused'] for c in ctx['containers'])}"
            )
            if ctx.get("goal"):
                g = ctx["goal"]
                print(f"Goal {g['target_label']}: budget {g['budget_w']} W (tier {g['tier']})")
        return None
    if cmd == "apps":
        from vatio import core
        from vatio.config import read_state
        st_data = read_state()
        throttled = set(st_data.get("throttled", []))
        efficient = set(st_data.get("efficient", []))
        for k, g in sorted(core.apps_grouped().items()):
            st = (
                "asleep" if g["frozen"]
                else "efficiency" if (g.get("efficient") or any(u.name in efficient for u in g["units"]))
                else "throttled" if any(u.name in throttled for u in g["units"])
                else ""
            )
            extra = f"  (shared with {', '.join(sorted(g['shared']))})" if g["shared"] else ""
            print(f"{g['kind']:8} {st:10} {k:40} {g['mem'] // 2**20:6} MB{extra}")
        return None
    print(__doc__.strip())
    return sys.exit(2)
