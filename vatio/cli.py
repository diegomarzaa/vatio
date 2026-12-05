"""CLI entry point. Everything goes through the Vatio daemon via D-Bus.

Usage:
  vatio                                         background service (started by systemd)
  vatio settings [--profile ID] [--page PAGE]   main window (overview|profiles|apps|automation)
  vatio ask                                     open AI assistant in a terminal
  vatio status [--json]                         current battery/apps status (--json: full context)
  vatio apps                                    list running apps & user services with keys
  vatio profile NAME                            apply a profile ('normal' restores everything)
  vatio restore                                 restore everything back to Normal
  vatio freeze|thaw APP                         sleep / wake an app (0% CPU)
  vatio throttle|unthrottle APP                 CPU-cap / uncap an app
  vatio docker pause|unpause NAME...|--all      pause / resume Docker containers
  vatio tweak KEY VALUE                         change a system tweak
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

    if cmd == "profile" and rest:
        return _do({"type": "apply_profile", "profile": " ".join(rest)})
    if cmd == "restore":
        return _do({"type": "restore"})
    if cmd in ("freeze", "thaw", "throttle", "unthrottle") and rest:
        return _do({"type": cmd, "app": rest[0].lower()})
    if cmd == "docker" and len(rest) >= 2 and rest[0] in ("pause", "unpause"):
        names = "all" if rest[1] == "--all" else rest[1:]
        return _do({"type": "pause_containers", "names": names, "paused": rest[0] == "pause"})
    if cmd == "tweak" and len(rest) >= 2:
        return _do({"type": "set_tweak", "key": rest[0], "value": _value(" ".join(rest[1:]))})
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
            print(f"Apps asleep: {states.count('asleep')} · throttled: {states.count('throttled')} · "
                  f"paused containers: {sum(c['paused'] for c in ctx['containers'])}")
        return None
    if cmd == "apps":
        from vatio import core
        from vatio.config import read_state
        throttled = set(read_state().get("throttled", []))
        for k, g in sorted(core.apps_grouped().items()):
            st = "asleep" if g["frozen"] else "throttled" if any(u.name in throttled for u in g["units"]) else ""
            extra = f"  (shared with {', '.join(sorted(g['shared']))})" if g["shared"] else ""
            print(f"{g['kind']:8} {st:10} {k:40} {g['mem'] // 2**20:6} MB{extra}")
        return None
    print(__doc__.strip())
    return sys.exit(2)
