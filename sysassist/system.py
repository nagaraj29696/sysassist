"""Read-only system information. Safe to run without asking."""
import glob
import os
import shutil
import subprocess
import time

import psutil

from .runner import run


def sh(cmd, timeout=30, cancel=None):
    return run(cmd, cancel, timeout)[1] or "(no output)"


def gb(n):
    return f"{n / 1024**3:.1f} GB"


class Sampler:
    """Keeps Process objects between calls so CPU % is measured correctly."""

    def __init__(self):
        self.cache = {}

    def sample(self):
        rows, seen = [], {}
        for pid in psutil.pids():
            try:
                p = self.cache.get(pid)
                if p is None or not p.is_running():
                    p = psutil.Process(pid)
                with p.oneshot():
                    rows.append({"pid": pid, "name": p.name(), "user": p.username(),
                                 "cpu": p.cpu_percent(None), "mem": p.memory_info().rss})
                seen[pid] = p
            except psutil.Error:
                pass
        self.cache = seen
        return rows


def timed_sample(seconds=1.0):
    s = Sampler()
    s.sample()
    time.sleep(seconds)
    return s.sample()


def overview():
    m = psutil.virtual_memory()
    s = psutil.swap_memory()
    load = os.getloadavg()
    d = shutil.disk_usage("/")
    out = [f"CPU {psutil.cpu_percent(0.5):.0f}% of {psutil.cpu_count()} cores",
           f"Load average 1/5/15 min: {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}",
           f"RAM {m.percent}% used, {gb(m.available)} available of {gb(m.total)}",
           f"Swap {s.percent}% used of {gb(s.total)}",
           f"Disk / {100 * d.used / d.total:.0f}% used, {gb(d.free)} free"]
    for chip, readings in getattr(psutil, "sensors_temperatures", dict)().items():
        out.append(f"Temp {chip}: {max(r.current for r in readings):.0f} C")
    return "\n".join(out)


def top_processes(sort_by="cpu", limit=10):
    key = "mem" if str(sort_by).lower().startswith("mem") else "cpu"
    rows = sorted(timed_sample(), key=lambda r: r[key], reverse=True)
    rows = rows[:max(1, min(int(limit), 30))]
    return "\n".join(["PID | name | user | CPU% (100 = one core) | RAM"] + [
        f"{r['pid']} | {r['name']} | {r['user']} | {r['cpu']:.1f} | {gb(r['mem'])}"
        for r in rows])


def power():
    zones = [z for z in glob.glob("/sys/class/powercap/intel-rapl:[0-9]*") if z.count(":") == 1]

    def read(path):
        with open(path) as f:
            return f.read().strip()

    before = {}
    for z in zones:
        try:
            before[z] = int(read(f"{z}/energy_uj"))
        except OSError:
            pass
    start = time.time()
    rows = timed_sample(2.0)
    elapsed = time.time() - start
    out = []
    for z, first in before.items():
        delta = int(read(f"{z}/energy_uj")) - first
        if delta < 0:
            delta += int(read(f"{z}/max_energy_range_uj"))
        out.append(f"Measured {read(f'{z}/name')}: {delta / 1e6 / elapsed:.1f} W")
    if not out:
        out.append("CPU watts not readable (needs permission, or no RAPL hardware).")
    total = sum(r["cpu"] for r in rows) or 1
    out.append("Likely top power users (ESTIMATE from CPU share, not measured):")
    for r in sorted(rows, key=lambda r: r["cpu"], reverse=True)[:6]:
        out.append(f"  PID {r['pid']} {r['name']}: {100 * r['cpu'] / total:.0f}% of CPU activity")
    return "\n".join(out)


def services():
    """All loaded services as dicts. Raises RuntimeError if systemd is unavailable."""
    try:
        p = subprocess.run(["systemctl", "list-units", "--type=service", "--all",
                            "--no-pager", "--no-legend", "--plain"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(str(e))
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or "systemctl failed")
    rows = []
    for line in p.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and parts[1] != "not-found":
            rows.append({"name": parts[0], "active": parts[2], "sub": parts[3],
                         "description": parts[4] if len(parts) > 4 else ""})
    order = {"failed": 0, "active": 1}
    return sorted(rows, key=lambda r: (order.get(r["active"], 2), r["name"].lower()))


def service_list(state="running", cancel=None):
    state = "failed" if "fail" in str(state).lower() else "running"
    return sh(["systemctl", "list-units", "--type=service", f"--state={state}",
               "--no-pager", "--no-legend", "--plain"], cancel=cancel)


def service_logs(name, cancel=None):
    name = str(name).strip()
    if not name or name.startswith("-"):
        return "Invalid service name"
    return sh(["journalctl", "-u", name, "-n", "40", "--no-pager"], cancel=cancel)


def disk(cancel=None):
    return sh(["df", "-h", "-x", "tmpfs", "-x", "devtmpfs", "-x", "squashfs"], cancel=cancel)


def ports(cancel=None):
    return sh(["ss", "-tulpnH"], cancel=cancel)
