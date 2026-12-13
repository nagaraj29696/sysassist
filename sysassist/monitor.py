"""Background recorder and alerts. Runs as a systemd *user* service.

    python3 -m sysassist.monitor
"""
import os
import shutil
import sqlite3
import subprocess
import time

import psutil

from . import store

INTERVAL, KEEP_DAYS = 30, 7
UNIT = "sysassist-monitor.service"


def database(create=False):
    path = os.path.join(store.DIR, "history.db")
    if not create and not os.path.exists(path):
        return None
    os.makedirs(store.DIR, mode=0o700, exist_ok=True)
    if not os.path.exists(path):
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    db = sqlite3.connect(path, timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS samples (t REAL, cpu REAL, mem REAL, disk REAL, "
               "load REAL, temp REAL, top TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS events (t REAL, message TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS samples_t ON samples (t)")
    return db


class Alerts:
    """Reports each problem once, and again only after it has cleared."""

    def __init__(self):
        self.active, self.high_memory = set(), 0

    def check(self, mem, disk, failed):
        self.high_memory = self.high_memory + 1 if mem > 92 else 0
        now = {}
        if disk > 90:
            now["disk"] = f"Disk is {disk:.0f}% full"
        if self.high_memory >= 3:
            now["memory"] = f"Memory has stayed above 92% (now {mem:.0f}%)"
        for name in failed:
            now[f"service:{name}"] = f"Service failed: {name}"
        new = [text for key, text in now.items() if key not in self.active]
        self.active = set(now)
        return new


def failed_services():
    try:
        out = subprocess.run(["systemctl", "list-units", "--type=service", "--state=failed",
                              "--no-legend", "--plain"], capture_output=True, text=True, timeout=20)
        return [ln.split()[0] for ln in out.stdout.splitlines() if ln.split()]
    except (OSError, subprocess.TimeoutExpired):
        return []


def notify(message):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "--app-name=System Assistant", "System Assistant", message],
                       check=False, timeout=10)


class Recorder:
    def __init__(self):
        self.procs, self.alerts, self.failed, self.count = {}, Alerts(), [], 0
        psutil.cpu_percent(None)

    def top(self):
        """The three busiest processes since the last sample. Names only."""
        rows, seen = [], {}
        for p in psutil.process_iter():
            try:
                p = self.procs.get(p.pid, p)
                seen[p.pid] = p
                rows.append((p.cpu_percent(None), p.memory_info().rss, p.name()))
            except psutil.Error:
                pass
        self.procs = seen
        cpu = ", ".join(f"{n} {c:.0f}%" for c, _, n in sorted(rows, reverse=True)[:3])
        mem = ", ".join(f"{n} {m / 1024**2:.0f}MB" for _, m, n in
                        sorted(rows, key=lambda r: r[1], reverse=True)[:3])
        return f"cpu: {cpu} | memory: {mem}"

    def record(self, db):
        temps = getattr(psutil, "sensors_temperatures", dict)()
        temp = max((r.current for rs in temps.values() for r in rs), default=0)
        disk = shutil.disk_usage("/")
        mem = psutil.virtual_memory().percent
        full = 100 * disk.used / (disk.used + disk.free)
        now = time.time()
        if self.count % 10 == 0:
            self.failed = failed_services()
        self.count += 1
        with db:
            db.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                       (now, psutil.cpu_percent(None), mem, full, os.getloadavg()[0], temp, self.top()))
            for message in self.alerts.check(mem, full, self.failed):
                db.execute("INSERT INTO events VALUES (?,?)", (now, message))
                notify(message)
            for table in ("samples", "events"):
                db.execute(f"DELETE FROM {table} WHERE t < ?", (now - KEEP_DAYS * 86400,))


def load(hours):
    """(samples, events) for the last `hours`."""
    db = database()
    if not db:
        return [], []
    since = time.time() - hours * 3600
    try:
        return (db.execute("SELECT * FROM samples WHERE t > ? ORDER BY t", (since,)).fetchall(),
                db.execute("SELECT * FROM events WHERE t > ? ORDER BY t", (since,)).fetchall())
    finally:
        db.close()


def summary(hours):
    try:
        hours = min(max(float(hours), 0.1), 24 * KEEP_DAYS)
    except ValueError:
        hours = 1
    samples, events = load(hours)
    if not samples:
        return ("No history for that period. Background recording is turned on in the "
                "History page; it only knows about time after that.")

    def at(t):
        return time.strftime("%d %b %H:%M", time.localtime(t))

    out = [f"HISTORY from {at(samples[0][0])} to {at(samples[-1][0])}, {len(samples)} samples"]
    for i, title in ((1, "CPU %"), (2, "Memory %"), (5, "Temperature C")):
        peak = max(samples, key=lambda s: s[i])
        if peak[i]:
            average = sum(s[i] for s in samples) / len(samples)
            out.append(f"{title}: average {average:.0f}, peak {peak[i]:.0f} at {at(peak[0])}")
    out.append("\nBusiest moments:")
    for s in sorted(sorted(samples, key=lambda s: s[1], reverse=True)[:5]):
        out.append(f"  {at(s[0])}  CPU {s[1]:.0f}% mem {s[2]:.0f}%  {s[6]}")
    out.append("\nAlerts:")
    out += [f"  {at(t)}  {m}" for t, m in events[-20:]] or ["  none"]
    return "\n".join(out)


def is_enabled():
    try:
        return subprocess.run(["systemctl", "--user", "is-active", "--quiet", UNIT],
                              timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def set_enabled(on):
    """Returns an error message, or ''."""
    verb = "enable" if on else "disable"
    try:
        r = subprocess.run(["systemctl", "--user", verb, "--now", UNIT],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return "" if r.returncode == 0 else (r.stderr.strip() or "systemctl failed")


def main():
    recorder, db = Recorder(), database(create=True)
    while True:
        time.sleep(INTERVAL)
        try:
            recorder.record(db)
        except (OSError, sqlite3.Error) as e:
            print("record failed:", e, flush=True)


if __name__ == "__main__":
    main()
