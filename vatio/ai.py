"""Terminal AI assistant: opens Codex CLI, Claude Code, or a custom agent with live context.

Vatio never talks to an LLM API directly. Instead, it writes context.json plus AGENTS.md /
CLAUDE.md into ~/.local/state/vatio and launches your terminal CLI there. You review and approve
every command the agent proposes.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from gi.repository import Gio

from vatio import core, tweaks
from vatio.config import CONTEXT_FILE, EVENTS_FILE, STATE_DIR, load_config, read_jsonl, read_state
from vatio.names import app_label

INSTRUCTIONS = """# Vatio Assistant

Vatio is a reversible battery-saving manager for GNOME/Linux. Help the user reduce power draw
and diagnose battery/performance issues clearly and concisely. Reply in English unless the user
writes to you in another language.

## Context & Logs
- `context.json` (in this directory): system snapshot captured when opening the assistant.
  Run `vatio status --json` anytime to refresh and print it.
- If triggered from a notification/alert, see `context.json -> alert` (including crash headers).
- Read-only diagnostics you may inspect: `coredumpctl list`, `coredumpctl info`,
  `journalctl --user -n 200`, `journalctl -b -p warning`, `/var/crash/*.crash`, `ps`, `top -bn1`.

## Actions (always use Vatio CLI; everything is reversible with `vatio restore`)
- `vatio profile <name|id>`                apply a profile (`normal` = restore everything)
- `vatio restore`                          undo all active savings
- `vatio freeze|thaw <app>`                sleep / wake an app (0% CPU, preserves state)
- `vatio efficiency|unefficiency <app>`    idle-schedule an app (`CPUWeight=idle`) / restore
- `vatio throttle|unthrottle <app>`        cap / uncap an app's CPU quota (keeps responding)
- `vatio docker pause|unpause <name|--all>` pause or resume Docker/Podman containers
- `vatio tweak <key> <value>`              change a system tweak (keys in `context.json -> settings`)
- `vatio test-tweak <key> [value]`         run a reversible A/B wattage test on battery
- `vatio goal <HH:MM|MINUTES|off>`         reach-a-time battery budget mode
- `vatio doctor`                           check detected power daemons, providers, and conflicts
- `vatio audit`                            read-only kernel power audit
- `vatio top-up [on|off]`                  charge to 100% once (reverts to limit when unplugged)
- `vatio keep-awake [MINUTES|off] [--screen-on]` prevent sleep/suspend (optionally blanking display)
- `vatio pause-rules [MINUTES|off]`        temporarily pause automatic rules
- `vatio save-current <name>`              save the current state as a new profile
- `vatio dismiss-alert`                    clear the active notice banner
- `vatio apps`                             list running apps with keys and state

App keys come from `context.json -> apps[].key`. Do not invent keys or edit config files manually.
Explain what you plan to do before running state-changing commands unless asked directly.
"""

TERMINAL_CANDIDATES = [
    ("ptyxis", ["ptyxis", "--title=Vatio", "--"]),
    ("kgx", ["kgx", "--title=Vatio", "--"]),
    ("gnome-terminal", ["gnome-terminal", "--title=Vatio", "--"]),
    ("ghostty", ["ghostty", "-e"]),
    ("kitty", ["kitty", "--title=Vatio", "--"]),
    ("alacritty", ["alacritty", "--title", "Vatio", "-e"]),
    ("wezterm", ["wezterm", "start", "--"]),
    ("konsole", ["konsole", "-e"]),
    ("foot", ["foot", "--"]),
    ("tilix", ["tilix", "-e"]),
    ("xfce4-terminal", ["xfce4-terminal", "-x"]),
    ("x-terminal-emulator", ["x-terminal-emulator", "-e"]),
    ("xterm", ["xterm", "-e"]),
]


def _power_curve(power, minutes=60):
    """Per-minute median watts over the last `minutes` minutes: [[HH:MM, W, profile], ...]."""
    now, by = time.time(), {}
    for t, w, p in power:
        if now - t <= minutes * 60:
            by.setdefault(int(t // 60), []).append((w, p))
    out = []
    for m in sorted(by):
        ws = sorted(w for w, _ in by[m])
        out.append([time.strftime("%H:%M", time.localtime(m * 60)), round(ws[len(ws) // 2], 2), by[m][-1][1]])
    return out


def crash_details(path):
    """Readable header of an apport .crash file or systemd-coredump entry (without core dump blob)."""
    from vatio.monitor import crash_exe
    lines = []
    if path and path.endswith(".crash"):
        try:
            with open(path, errors="replace") as f:
                for line in f:
                    if line.startswith(("CoreDump:", " ")):
                        if line.startswith("CoreDump:"):
                            break
                        continue
                    lines.append(line.rstrip())
                    if len(lines) > 40:
                        break
        except OSError:
            pass
    if not lines:
        exe = crash_exe(path) if path else ""
        cmd = ["coredumpctl", "info", exe or "-1", "--no-pager"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if r.returncode != 0 and exe:
                r = subprocess.run(["coredumpctl", "info", "-1", "--no-pager"],
                                   capture_output=True, text=True, timeout=10)
            lines = r.stdout.splitlines()[:40]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "\n".join(lines)


def build_context(mon=None, extra=None):
    """Complete system snapshot. With `mon` (running daemon Monitor), includes live watts & CPU."""
    from vatio import advice, audit
    from vatio.monitor import profile_power_stats
    from vatio.providers import ConflictDetector
    from vatio.suspend import suspend_summary
    cfg = load_config()
    st = read_state()
    bat = core.battery_status()
    units = mon.units if mon and mon.units else core.scan_units()
    groups = core.apps_grouped(units)
    cpu = mon.cpu_pct if mon else {}
    est_watts = mon.est_watts if mon else {}
    impact = mon.impact_tier if mon else {}
    wake = mon.wakeups_s if mon else {}
    containers = mon.containers if mon and mon.containers else core.list_containers()
    names = {p["id"]: p["name"] for p in cfg["profiles"]}
    throttled = set(st.get("throttled", []))
    efficient = set(st.get("efficient", []))
    power = list(mon.power) if mon else []
    recent = sorted(w for t, w, _p in power if time.time() - t < 300)

    def state_of(g):
        if g["frozen"]:
            return "asleep"
        if g.get("efficient") or any(u.name in efficient for u in g["units"]):
            return "efficiency"
        if any(u.name in throttled for u in g["units"]):
            return "throttled"
        return "awake"

    health = round(bat["full_wh"] * 100 / bat["design_wh"]) if bat.get("full_wh") and bat.get("design_wh") else None
    return {
        "time": time.strftime("%Y-%m-%d %H:%M"),
        "battery": {
            "present": bat["present"],
            "percent": bat["percent"],
            "status": bat["status"],
            "on_battery": bat["on_battery"],
            "watts_now": round(bat["watts"], 2) if bat["watts"] is not None else None,
            "watts_median_5min": round(recent[len(recent) // 2], 2) if recent else None,
            "hours_left": round(bat["hours_left"], 2) if bat["hours_left"] else None,
            "energy_wh": bat["energy_wh"],
            "full_wh": bat["full_wh"],
            "design_wh": bat["design_wh"],
            "health_pct": health,
            "cycles": bat.get("cycles"),
        },
        "power_last_hour": _power_curve(power),
        "power_by_profile": {names.get(p, p): {"watts_median": v["w"], "samples_5min": v["n"]}
                             for p, v in profile_power_stats().items()},
        "memory_free_pct": round(core.mem_status()["avail_pct"], 1),
        "dgpu": core.dgpu_status(),
        "peripherals": core.peripheral_batteries(),
        "active_profile": names.get(st["active_profile"], st["active_profile"]),
        "goal": st.get("goal"),
        "suspend_drain": suspend_summary(),
        "active_power_tools": ConflictDetector().detect_tools(),
        "advice": advice.analyze_apps(mon, cfg, bat["on_battery"]) if mon else [],
        "kernel_audit": audit.run_audit(),
        "apps": [{"key": k, "name": app_label(k), "kind": g["kind"], "state": state_of(g),
                  "cpu_pct": round(cpu.get(k, 0), 1), "est_watts": round(est_watts.get(k, 0.0), 2),
                  "wakeups_s": round(wake.get(k, 0)),
                  "impact": impact.get(k, "low"), "ram_mb": g["mem"] // 2**20,
                  **({"shared_cgroup_with": sorted(g["shared"])} if g.get("shared") else {})}
                 for k, g in sorted(groups.items())],
        "containers": [{"name": c["name"], "paused": c["paused"], "ram_mb": c["mem"] // 2**20}
                       for c in containers],
        "settings": {k: {"label": t["label"], "value": tweaks.get(k), "advanced": t["advanced"],
                         "options": [c[0] for c in t.get("choices", [])] or [True, False]}
                     for k, t in tweaks.TWEAKS.items()},
        "snapshot_tweaks": st["snapshot"],
        "profiles": cfg["profiles"],
        "protected_apps": cfg.get("protected_apps", []),
        "recent_events": read_jsonl(EVENTS_FILE, 15),
        **(extra or {}),
    }


def write_context(mon=None, event=None):
    extra = {}
    if event:
        extra["alert"] = {k: v for k, v in event.items() if k in ("type", "title", "body", "file", "exe")}
        if event.get("type") == "crash":
            extra["alert"]["details"] = crash_details(event.get("file"))
    ctx = build_context(mon, extra)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONTEXT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(ctx, indent=1, ensure_ascii=False, default=str))
    tmp.replace(CONTEXT_FILE)
    for name in ("AGENTS.md", "CLAUDE.md"):
        (STATE_DIR / name).write_text(INSTRUCTIONS)
    return ctx


def codex_no_mcp():
    """Overrides so Codex starts fast without loading MCP servers or plugins from ~/.codex/config.toml."""
    args = ["-c", "features.plugins=false"]
    try:
        import tomllib
        home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        data = tomllib.loads((home / "config.toml").read_text())
    except (OSError, ValueError, ImportError):
        return args
    for name in data.get("mcp_servers", {}):
        q = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)
        args += ["-c", f"mcp_servers.{q}.enabled=false"]
    return args


def enriched_path():
    """Build a reliable PATH containing user CLI tools (npm-global, nvm, cargo, ~/.local/bin)
    without invoking an interactive shell (which can trigger byobu/tmux hooks and swallow the command).
    """
    parts = [p for p in os.environ.get("PATH", "").split(":") if p]
    shell = os.environ.get("SHELL") or ""
    if shell and Path(shell).is_file():
        probe_cmd = "string join : $PATH" if os.path.basename(shell) == "fish" else 'printf "%s" "$PATH"'
        try:
            env = {**os.environ, "BYOBU_DISABLE": "1", "LC_BYOBU": "0", "TMUX": "1"}
            r = subprocess.run([shell, "-lc", probe_cmd], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                for p in r.stdout.strip().splitlines()[-1].split(":"):
                    if p and p not in parts:
                        parts.append(p)
        except (OSError, subprocess.TimeoutExpired):
            pass

    home = Path.home()
    extra = [
        home / ".local/bin",
        home / ".npm-global/bin",
        home / ".bun/bin",
        home / ".volta/bin",
        home / ".cargo/bin",
        home / ".local/share/mise/shims",
        home / ".asdf/shims",
        Path("/home/linuxbrew/.linuxbrew/bin"),
        *sorted((home / ".nvm/versions/node").glob("*/bin"), reverse=True)[:1],
        Path("/usr/local/bin"),
        Path("/usr/bin"),
        Path("/bin"),
    ]
    for d in extra:
        s = str(d)
        if d.is_dir() and s not in parts:
            parts.append(s)
    return ":".join(parts)


def _gsettings_terminal():
    try:
        src = Gio.SettingsSchemaSource.get_default()
        if not (src and src.lookup("org.gnome.desktop.default-applications.terminal", True)):
            return None
        s = Gio.Settings.new("org.gnome.desktop.default-applications.terminal")
        exe = (s.get_string("exec") or "").strip()
        if not exe:
            return None
        flag = (s.get_string("exec-arg") or "").strip()
        return [exe, flag] if flag else [exe]
    except Exception:  # noqa: BLE001
        return None


def detect_terminal(configured="", path=None):
    """Resolve terminal emulator command prefix `[bin, ...flags, '--'|'-e']`."""
    configured = (configured or "").strip()
    if configured:
        parts = shlex.split(configured)
        if parts and shutil.which(parts[0], path=path):
            return parts
        if parts:
            raise RuntimeError(f"Configured terminal '{parts[0]}' was not found. Check Preferences -> Assistant.")

    env_term = (os.environ.get("TERMINAL") or "").strip()
    if env_term:
        parts = shlex.split(env_term)
        if parts and shutil.which(parts[0], path=path):
            return [*parts, "-e"] if parts[0] not in ("ptyxis", "kgx", "gnome-terminal", "foot") else [*parts, "--"]

    gs_term = _gsettings_terminal()
    if gs_term and shutil.which(gs_term[0], path=path):
        for name, argv in TERMINAL_CANDIDATES:
            if os.path.basename(gs_term[0]) == name:
                return argv
        return gs_term if len(gs_term) > 1 else [gs_term[0], "-e"]

    for exe, argv in TERMINAL_CANDIDATES:
        if shutil.which(exe, path=path):
            return list(argv)

    raise RuntimeError("No terminal emulator found. Configure one in Preferences -> Assistant.")


def prompt_for(event=None):
    if event:
        return (f"Vatio triggered this alert: \"{event.get('title')}\". {event.get('body', '')}\n"
                "Read context.json (alert field) and any needed logs, explain the likely cause "
                "briefly, and propose concrete vatio commands to fix or verify it.")
    return ("Read context.json and summarize in two lines the current battery state and top power draws. "
            "Then wait for my instructions.")


def _substitute_template(tmpl, subs):
    args = []
    for tok in shlex.split(tmpl):
        if tok == "{no_mcp}":
            args += codex_no_mcp()
            continue
        had_model = "{model}" in tok
        had_effort = "{effort}" in tok
        val = tok
        for k, v in subs.items():
            val = val.replace(k, v)
        if had_model and not subs["{model}"]:
            if args and args[-1] in ("-m", "--model"):
                args.pop()
            continue
        if had_effort and not subs["{effort}"]:
            if args and args[-1] == "-c":
                args.pop()
            continue
        if val:
            args.append(val)
    return args


def command(event=None, cfg=None):
    """Build argv list to launch the terminal assistant cleanly without shell-init hijacking."""
    cfg = cfg or load_config()
    ai = cfg["ai"]
    p = ai["providers"].get(ai["provider"]) or {}
    tmpl = (p.get("command") or "").strip()
    if not tmpl:
        raise RuntimeError("No assistant command configured. Set one in Preferences -> Assistant.")
    subs = {
        "{model}": (p.get("model") or "").strip(),
        "{effort}": (p.get("effort") or "").strip(),
        "{prompt}": prompt_for(event),
        "{context_file}": str(CONTEXT_FILE),
        "{dir}": str(STATE_DIR),
    }
    args = _substitute_template(tmpl, subs)
    if not args:
        raise RuntimeError("Assistant command resolved to empty arguments.")

    path = enriched_path()
    term = detect_terminal(ai.get("terminal", ""), path=path)
    exe = shlex.quote(args[0])
    inner = (
        f"cd {shlex.quote(str(STATE_DIR))} || exit 1; "
        f"if ! command -v {exe} >/dev/null 2>&1; then "
        f"echo \"[Vatio] Assistant CLI '{args[0]}' was not found in PATH.\"; "
        f"echo \"Install it or choose another provider in Vatio Preferences -> Assistant.\"; "
        f"echo \"\"; printf \"Press Enter to close...\"; read _; exit 127; fi; "
        f"{shlex.join(args)}; _rc=$?; "
        f"if [ $_rc -ne 0 ]; then echo \"\"; "
        f"echo \"[Vatio] Assistant exited with status $_rc. Press Enter to close...\"; read _; fi"
    )
    # Run via /bin/sh -c inside env BYOBU_DISABLE=1 LC_BYOBU=0 so login shells like
    # ~/.zprofile -> byobu-launch cannot intercept and replace the assistant process.
    return [*term, "env", "BYOBU_DISABLE=1", "LC_BYOBU=0", f"PATH={path}", "/bin/sh", "-c", inner]
