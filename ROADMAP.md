# Vatio Roadmap

This document records where Vatio should go next and why. It is a plan, not a promise: items are ordered by impact and by how much they reduce risk, and each one says what "done" looks like.

The guiding question for every item is: **does Linux already have an owner for this?** If yes, Vatio should talk to that owner instead of doing the work itself.

---

## Guiding principles

1. **Orchestrate, don't reimplement.** Vatio's value is deciding *what* to save based on what the user is doing, not re-writing sysfs knobs that other daemons already manage better.
2. **Never fight the system.** If power-profiles-daemon, TuneD, TLP, UPower, asusd or supergfxd own a setting, Vatio uses their API or steps aside and says so in the UI.
3. **Measure, don't guess.** A tweak is only worth applying if it measurably saves power on *this* machine.
4. **Everything reversible.** Runtime state only; switching to Normal or rebooting always restores the system.
5. **Thin shell extension, smart daemon.** GNOME's extension API changes every release, so logic lives in the daemon.

---

## Where Vatio stands today

**What nobody else covers (Vatio's real niche):**

- Freezing or throttling apps based on context (focus, audio, webcam, calls, builds), with a polished GNOME UI. The closest prior art is [app-powerd](https://github.com/johnlepikhin/app-powerd) (a daemon with no UI), plus macOS App Nap and Windows 11 Efficiency Mode on other platforms.
- Grouping and pausing Docker Compose stacks.
- Explaining *why* power is being drawn (dGPU wakeups, spikes, crashes).

**What overlaps with existing owners (to be delegated):**

| Area | Existing owner | Current Vatio behaviour | Problem |
|---|---|---|---|
| CPU EPP / boost / platform profile | power-profiles-daemon (Ubuntu default), tuned-ppd (Fedora 41+), tlp-pd (TLP 1.9+) | `vatio-helper` writes EPP directly | Fights PPD; changing the GNOME power mode overwrites Vatio and vice versa |
| Battery charge limit | UPower `EnableChargeThreshold` (GNOME 48+ "Preserve Battery Health"), `asusd` on ASUS | Helper writes `charge_control_*` | Duplicates GNOME 48+ and vendor daemons |
| USB autosuspend, PCI runtime PM, PCIe ASPM, audio power save, NMI watchdog, dirty writeback | TLP, powertop | Helper applies them | Small gains (tenths of a watt, estimated), real risk (ASPM `powersupersave` can hang some Wi-Fi/NVMe) |
| Wi-Fi power save | NetworkManager (likely enabled by default on Ubuntu — to verify) | Helper toggles it via `iw` | Probably a no-op |
| Hybrid-core parking (Intel) | intel-lpmd (Ubuntu 24.04+) | Not handled | Should be detected and recommended, not reimplemented |
| dGPU power | NVIDIA runtime D3, `supergfxctl` on ASUS | Monitoring only | Good: keep detecting *who* wakes it |
| App freezing | systemd `FreezeUnit` / `ThawUnit` | Writes `cgroup.freeze` directly | systemd's `FreezerState` drifts out of sync |

---

## Phase 1 — Stop fighting the system (robustness)

### 1.1 Use the PowerProfiles D-Bus API for CPU profiles

- **Why:** PPD, tuned-ppd and tlp-pd all expose the same interface (`org.freedesktop.UPower.PowerProfiles`, legacy `net.hadess.PowerProfiles`). Using it makes Vatio work with any of them and ends the EPP tug-of-war.
- **Steps:**
  1. Add a `PowerProfilesProvider` that reads/sets `ActiveProfile` and lists `Profiles`.
  2. Map Vatio levels to `power-saver` / `balanced` / `performance` instead of raw EPP values.
  3. Remove `epp` from the helper allowlist when a PowerProfiles provider is present; keep it only as a fallback when none exists.
  4. On PPD ≥ 0.30, read `list-actions` / battery-aware state and show them in Vatio instead of duplicating them (e.g. amdgpu panel power savings).
  5. Treat CPU boost the same way: only write `boost` / `no_turbo` when no daemon manages it.
- **Done when:** switching power mode in GNOME and in Vatio never overwrites each other, and `vatio-helper` is not called for CPU settings on a stock Ubuntu install.

### 1.2 Delegate the charge limit

- **Steps:**
  1. Probe UPower for `ChargeThresholdSupported` / `EnableChargeThreshold`; if available, use it.
  2. On ASUS, if `asusd` is running, use its D-Bus API.
  3. Keep the helper path only as a fallback (older GNOME, unsupported vendors).
  4. Keep Vatio's unique feature: **"Charge to 100% once"**, then restore the limit when unplugged.
- **Done when:** on GNOME 48+ Vatio and GNOME Settings show the same state, and changing one updates the other.

### 1.3 Freeze through systemd, not raw cgroup files

- **Steps:**
  1. Replace writes to `cgroup.freeze` with `FreezeUnit` / `ThawUnit` on the user systemd manager.
  2. Read `FreezerState` / `CanFreeze` for status instead of guessing.
  3. Keep the raw cgroup path only as a fallback for very old systemd.
- **Done when:** `systemctl --user show -p FreezerState <scope>` always matches what Vatio shows.

### 1.4 Detect conflicts and step aside

- **Steps:**
  1. Detect active TLP, auto-cpufreq, TuneD, laptop-mode-tools, asusd, supergfxd, intel-lpmd, system76-scheduler.
  2. For each overlapping setting, hide or disable it and show "Managed by X".
  3. Add a "System" section in Preferences listing detected power tools and what each one owns.
- **Done when:** installing TLP next to Vatio never causes two tools to write the same knob.

### 1.5 Turn kernel tweaks into an audit

- **Steps:**
  1. Replace "apply" with "check": show current value, recommended value, expected impact and risk.
  2. Recommend TLP (+ tlp-pd) for users who want these applied permanently.
  3. Keep apply only for low-risk items, behind an "Advanced" toggle; never offer ASPM `powersupersave` by default.
- **Done when:** a fresh install never changes ASPM, PCI or USB policy without an explicit advanced opt-in.

---

## Phase 2 — Make the core feature smarter (app control)

### 2.1 Add an "Efficiency" state between Normal and Throttle

- **Why:** Mirrors Windows EcoQoS: the app keeps running but only uses idle CPU.
- **Steps:**
  1. Implement via `CPUWeight=idle` (cgroup `cpu.idle`, kernel 5.15+).
  2. Investigate `cpu.uclamp.max` to cap frequency per app. **Caveat:** only honoured with the `schedutil` governor; likely ignored by `amd-pstate-epp` active mode — verify before shipping.
  3. On Intel hybrid CPUs, optionally pin efficient apps to E-cores via `AllowedCPUs`.
- **Done when:** apps have four states (Normal / Efficiency / Throttle / Sleep), with measured savings shown for each.

### 2.2 Automatic freezing based on focus and context

- **Steps:**
  1. Freeze apps after N minutes unfocused (configurable per app and per profile).
  2. Keep existing guards (audio, webcam, fullscreen, builds, SSH, AI agents) and add calls (PipeWire capture), downloads (network throughput) and printing.
  3. "Pulse wake" for messengers so notifications still arrive.
  4. Study app-powerd's rules and consider contributing guards upstream instead of diverging.
- **Done when:** a typical session (browser, editor, chat, music) saves power without the user ever seeing a broken app.

### 2.3 App-specific advice

- Detect video playing (MPRIS) with high CPU → suggest enabling VA-API hardware decoding.
- Detect Chrome/Chromium → suggest Energy Saver / Memory Saver.
- Detect Electron apps with constant wakeups → suggest Sleep or Efficiency.

---

## Phase 3 — Measure everything (the real differentiator)

### 3.1 Per-app power estimate

- **Steps:**
  1. Combine per-cgroup CPU time (`cpu.stat`), wakeups and GPU usage with total battery watts.
  2. Fit a simple per-machine model (regression over the existing power history).
  3. Show "≈ 1.2 W" next to each app and in the Overview.
  4. Use RAPL / powercap package energy when available (Intel, and AMD Zen on recent kernels — to verify) for finer resolution.
- **Done when:** users can see which app costs the most, in watts, not just CPU %.

### 3.2 Automatic experiments

- **Steps:**
  1. "Test this tweak": wait for stable idle, measure baseline, apply, measure again, revert.
  2. Keep a per-machine record of which tweaks actually save power.
  3. Hide or flag tweaks that measured no gain on this hardware.
- **Done when:** every recommended tweak has a measured number on the user's own machine.

### 3.3 Suspend drain tracking

- **Steps:**
  1. Record battery level before/after each suspend (UPower history / logind signals).
  2. Warn when drain per hour asleep is abnormal (s2idle problems are common).
  3. Suggest suspend-then-hibernate when supported, explaining the trade-offs (swap size, Secure Boot).
  4. Link to diagnosis tools (`turbostat` package C-states, Intel S0ixSelftestTool, `/proc/acpi/wakeup`).
- **Done when:** Vatio tells the user how much battery they lose overnight and why.

---

## Phase 4 — Goal-driven saving (ambitious)

### 4.1 "Reach a time" mode

- User says "I need to last until 19:00". Vatio computes the average watts allowed and adjusts aggressiveness continuously (freeze earlier, lower brightness, switch power profile) using the power history as feedback.
- **Done when:** the battery reaches the target time with a small margin, adapting to what the user actually does.

### 4.2 Task-based profiles

Replace "levels" as the main concept with goals:

- **Notes in class:** everything frozen except editor and browser, dGPU off, dark theme, brightness ~40%, Bluetooth off if unused.
- **Reading a PDF:** maximum freezing, lowest refresh rate, Efficiency for everything.
- **Coding:** builds allowed, language servers and Docker throttled when idle.
- **Video:** hardware decoding check, media guard, brightness control.
- **Call:** camera/mic apps protected, everything else in Efficiency.
- **In the bag:** suspend-drain watch, aggressive freeze before sleep.

### 4.3 Display control (gap in GNOME)

- Lower refresh rate on battery via Mutter's DisplayConfig D-Bus API (GNOME does not do this automatically).
- On OLED panels, offer dark style as part of saving profiles (real savings on OLED).
- Brightness via gsd-power instead of direct backlight writes.

---

## Phase 5 — Long-term robustness

### 5.1 Provider architecture

Each owner gets an adapter with the same contract: `probe()`, `get()`, `set()`, `restore()`, `conflicts()`.

| Domain | Provider |
|---|---|
| CPU profile | PowerProfiles D-Bus (PPD / tuned-ppd / tlp-pd) |
| Charge limit | UPower, asusd, helper fallback |
| dGPU | supergfxd, NVIDIA runtime PM status |
| Apps | systemd user manager (Freeze, SetUnitProperties) |
| Display | Mutter DisplayConfig, gsd-power |
| Radios | NetworkManager, BlueZ |
| Containers | Docker / Podman API |
| Leftovers | `vatio-helper` (should shrink over time) |

### 5.2 Community hardware quirks

- A data file (similar to TLP's exceptions or UPower's hwdb) where users contribute model-specific notes: broken ASPM, ignored charge limits, s2idle issues.
- Optional, anonymous "savings report" export so users can share measured results.

### 5.3 Track upstream

- Ubuntu 26.04 LTS ships a much newer GNOME (native charge limit UI, stable VRR). Vatio must hand those features back to GNOME when present.
- Re-test the extension on every GNOME release; keep it a thin client of the daemon.

### 5.4 Testing

- Unit tests for every provider with mocked D-Bus.
- A hardware matrix in CI where possible (at least Intel + AMD, with and without dGPU, with PPD / TuneD / TLP).
- An "integration doctor" command (`vatio doctor`) that prints detected providers, conflicts and capabilities, for bug reports.

---

## Verification status of the facts above

- **Confirmed:** PPD 0.30 battery-aware actions (Feb 2025); GNOME 48 charge limit via UPower; Ubuntu still defaults to PPD; Fedora 41+ uses tuned-ppd; tlp-pd exists (TLP 1.9+); intel-lpmd packaged since Ubuntu 24.04; Vatio's helper writes EPP directly and its core writes `cgroup.freeze` directly.
- **To verify:** maturity of app-powerd; Wi-Fi power save default on Ubuntu; `uclamp` behaviour with `amd-pstate-epp`; AMD RAPL availability; per-component watt figures (estimates only).
