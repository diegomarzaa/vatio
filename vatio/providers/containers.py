"""Container provider: unified Docker + Podman container inspection and pause/unpause."""

import os
import re
import shutil
import subprocess

from vatio.providers.base import Provider, ProviderStatus, read_sysfs


def _cg_cpu_usec(path):
    for line in (read_sysfs(f"{path}/cpu.stat", "") or "").splitlines():
        if line.startswith("usage_usec"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return 0
    return 0


def _container_cg(cid, runtime):
    uid = os.getuid()
    candidates = (
        f"/sys/fs/cgroup/system.slice/{runtime}-{cid}.scope",
        f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/user.slice/libpod-{cid}.scope",
        f"/sys/fs/cgroup/system.slice/docker-{cid}.scope",
        f"/sys/fs/cgroup/docker/{cid}",
    )
    for p in candidates:
        if os.path.exists(p):
            return p
    return candidates[0]


def container_prefix(name):
    m = re.match(r"^(.+?)-[^-]+-\d+$", name)
    if m:
        return m.group(1)
    if "_" in name:
        return name.split("_", 1)[0]
    if "-" in name:
        return name.split("-", 1)[0]
    return ""


def group_containers(containers):
    """Group containers by Compose project/prefix (>=2 containers); standalone ones in `singles`."""
    buckets, counts = {}, {}
    for c in containers:
        pref = container_prefix(c["name"])
        buckets.setdefault(pref, []).append(c)
        if pref:
            counts[pref] = counts.get(pref, 0) + 1
    groups, singles = [], []
    for pref, items in sorted(buckets.items()):
        ordered = sorted(items, key=lambda c: c["name"])
        if pref and counts.get(pref, 0) >= 2:
            groups.append({"name": pref, "containers": ordered})
        else:
            singles.extend(ordered)
    singles.sort(key=lambda c: c["name"])
    return {"groups": groups, "singles": singles}


class ContainerProvider(Provider):
    """Inspects and pauses/unpauses Docker and Podman containers."""

    domain = "containers"

    @staticmethod
    def runtimes():
        return [rt for rt in ("docker", "podman") if shutil.which(rt) is not None]

    def available(self):
        return bool(self.runtimes())

    def list_containers(self):
        out = []
        seen = set()
        for rt in self.runtimes():
            try:
                r = subprocess.run(
                    [rt, "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.State}}"],
                    capture_output=True, text=True, timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if r.returncode != 0:
                continue
            for line in r.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) != 3:
                    continue
                cid, name, st = parts
                if name in seen:
                    continue
                seen.add(name)
                cg = _container_cg(cid, rt)
                mem_txt = read_sysfs(f"{cg}/memory.current", "0") or "0"
                out.append({
                    "id": cid,
                    "name": name,
                    "runtime": rt,
                    "paused": st.strip().lower() == "paused",
                    "cpu_usec": _cg_cpu_usec(cg),
                    "mem": int(mem_txt) if mem_txt.isdigit() else 0,
                })
        return out

    def cmd(self, action, names):
        names = [n for n in (names or []) if n]
        if not names:
            return None
        rts = self.runtimes()
        if not rts:
            return "no container runtime installed"
        if len(rts) == 1:
            by_rt = {rts[0]: names}
        else:
            rt_map = {c["name"]: c["runtime"] for c in self.list_containers()}
            by_rt = {}
            for n in names:
                by_rt.setdefault(rt_map.get(n, rts[0]), []).append(n)
        errs = []
        for rt, batch in by_rt.items():
            try:
                r = subprocess.run([rt, action, *batch], capture_output=True, text=True, timeout=60)
                if r.returncode != 0 and r.stderr.strip():
                    errs.append(r.stderr.strip())
            except (OSError, subprocess.TimeoutExpired) as e:
                errs.append(str(e))
        return "; ".join(errs) if errs else None

    def get(self):
        return self.list_containers()

    def probe(self) -> ProviderStatus:
        rts = self.runtimes()
        return ProviderStatus(
            name="ContainerProvider",
            domain=self.domain,
            available=bool(rts),
            owner=" + ".join(rts) if rts else "none",
            capabilities=rts,
        )
