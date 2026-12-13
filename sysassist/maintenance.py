"""Updates, clean-up, network and startup information."""
import configparser
import glob
import os

import psutil

from . import storage
from .runner import run


def _lines(cmd, cancel=None, timeout=60):
    code, out = run(cmd, cancel, timeout=timeout, limit=200000, errors_too=False)
    return out.splitlines() if code == 0 else []


# ---------- updates and clean-up

def upgradable(cancel=None):
    return [ln for ln in _lines(["apt", "list", "--upgradable"], cancel) if "/" in ln]


def autoremovable(cancel=None):
    """Simulated only: -s changes nothing."""
    return [ln.split()[1] for ln in _lines(["apt-get", "-s", "autoremove"], cancel)
            if ln.startswith("Remv ")]


def updates_report(cancel=None):
    up, old = upgradable(cancel), autoremovable(cancel)
    out = [f"PENDING UPDATES: {len(up)} (from the last time package lists were refreshed)"]
    out += [f"  {ln}" for ln in up[:40]]
    out += [f"\nPACKAGES NO LONGER NEEDED: {len(old)}", "  " + ", ".join(old[:40])]
    out += ["\nCAN BE CLEANED:"] + [f"  {storage.size(n):>9}  {what}"
                                    for n, what in storage.cleanup_items(cancel)]
    return "\n".join(out)


# ---------- network

def connections():
    """(listening, established) rows. Programs of other users may be unnamed."""
    names, listening, active = {}, [], []

    def name(pid):
        if pid not in names:
            try:
                names[pid] = psutil.Process(pid).name() if pid else "(another user)"
            except psutil.Error:
                names[pid] = "?"
        return names[pid]

    for c in psutil.net_connections(kind="inet"):
        if not c.laddr:
            continue
        row = {"pid": c.pid or 0, "name": name(c.pid), "port": c.laddr.port, "local": c.laddr.ip,
               "remote": f"{c.raddr.ip}:{c.raddr.port}" if c.raddr else ""}
        if c.status == psutil.CONN_LISTEN:
            listening.append(row)
        elif c.status == psutil.CONN_ESTABLISHED:
            active.append(row)
    unique = {(r["port"], r["pid"]): r for r in listening}
    return (sorted(unique.values(), key=lambda r: r["port"]),
            sorted(active, key=lambda r: r["name"].lower()))


def network_report():
    listening, active = connections()
    out = ["LISTENING (port, program, address):"]
    out += [f"  {r['port']}  {r['name']} (PID {r['pid'] or '?'})  {r['local']}" for r in listening[:40]]
    out += [f"\nACTIVE CONNECTIONS: {len(active)}"]
    out += [f"  {r['name']} -> {r['remote']}" for r in active[:30]]
    return "\n".join(out)


# ---------- startup

USER_AUTOSTART = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                              "autostart")
SYSTEM_AUTOSTART = "/etc/xdg/autostart"


def _entry(path):
    ini = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        ini.read(path, encoding="utf-8")
        return dict(ini["Desktop Entry"])
    except (OSError, KeyError, configparser.Error, UnicodeError):
        return {}


def autostart():
    """Apps that start with your desktop. A file of yours overrides the system one."""
    files = {}
    for folder in (SYSTEM_AUTOSTART, USER_AUTOSTART):
        for path in glob.glob(os.path.join(folder, "*.desktop")):
            files.setdefault(os.path.basename(path), []).append(path)
    rows = []
    for file, paths in files.items():
        info = {}
        for path in paths:
            info.update(_entry(path))
        if info:
            off = info.get("hidden", "").lower() == "true" or \
                info.get("x-gnome-autostart-enabled", "").lower() == "false"
            rows.append({"file": file, "name": info.get("name", file), "command": info.get("exec", ""),
                         "enabled": not off})
    return sorted(rows, key=lambda r: r["name"].lower())


def set_autostart(file, enabled):
    """Writes only to your own autostart folder, so it is easy to undo."""
    if os.path.basename(file) != file or not file.endswith(".desktop"):
        raise ValueError("Not an autostart file")
    mine = os.path.join(USER_AUTOSTART, file)
    source = mine if os.path.exists(mine) else os.path.join(SYSTEM_AUTOSTART, file)
    with open(source, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    lines = [ln for ln in lines
             if not ln.startswith(("Hidden=", "X-GNOME-Autostart-enabled="))]
    at = lines.index("[Desktop Entry]") + 1
    if not enabled:
        lines.insert(at, "Hidden=true")
    os.makedirs(USER_AUTOSTART, exist_ok=True)
    with open(mine, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def enabled_services(cancel=None):
    return [ln.split()[0] for ln in _lines(
        ["systemctl", "list-unit-files", "--type=service", "--state=enabled",
         "--no-legend", "--no-pager"], cancel) if ln.split()]


def timers(cancel=None):
    return "\n".join(_lines(["systemctl", "list-timers", "--all", "--no-pager"], cancel))


def cron(cancel=None):
    return "\n".join(ln for ln in _lines(["crontab", "-l"], cancel)
                     if ln.strip() and not ln.startswith("#"))


def startup_report(cancel=None):
    apps = [f"  {r['name']}{'' if r['enabled'] else ' (off)'}" for r in autostart()]
    return "\n".join(["APPS THAT START WITH THE DESKTOP:", *apps[:60],
                      "\nSERVICES ENABLED AT BOOT:", "  " + ", ".join(enabled_services(cancel)[:80]),
                      "\nYOUR CRON JOBS:", cron(cancel) or "  none",
                      "\nTIMERS:", timers(cancel)[:2000]])
