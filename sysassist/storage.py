"""What is using the disk, split into apps, your files, caches and system."""
import glob
import os
import shutil

from .runner import run


def size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def folder_sizes(path, cancel, top=12):
    """(bytes, path) for the biggest direct children folders of path."""
    _, out = run(["du", "-x", "-B1", "--max-depth=1", "--", path], cancel,
                 timeout=120, limit=200000, errors_too=False)
    rows = []
    for line in out.splitlines():
        n, _, p = line.partition("\t")
        if n.isdigit() and p != path:
            rows.append((int(n), p))
    return sorted(rows, reverse=True)[:top]


def big_files(path, cancel, top=12):
    _, out = run(["find", path, "-xdev", "-type", "f", "-size", "+50M", "-printf", "%s\t%p\n"],
                 cancel, timeout=120, limit=500000, errors_too=False)
    rows = []
    for line in out.splitlines():
        n, _, p = line.partition("\t")
        if n.isdigit():
            rows.append((int(n), p))
    return sorted(rows, reverse=True)[:top]


def apt_packages(cancel, top=12):
    _, out = run(["dpkg-query", "-W", "-f=${Installed-Size}\t${Package}\n"], cancel,
                 limit=500000, errors_too=False)
    rows = []
    for line in out.splitlines():
        n, _, name = line.partition("\t")
        if n.isdigit():
            rows.append((int(n) * 1024, name))
    return sorted(rows, reverse=True)[:top]


def snaps(top=10):
    total = {}
    for f in glob.glob("/var/lib/snapd/snaps/*.snap"):
        name = os.path.basename(f).rsplit("_", 1)[0]
        try:
            n, count = total.get(name, (0, 0))
            total[name] = (n + os.path.getsize(f), count + 1)
        except OSError:
            pass
    return sorted(((n, f"{name} ({count} version(s) kept)") for name, (n, count) in total.items()),
                  reverse=True)[:top]


def _lines(rows, empty="  none found"):
    return "\n".join(f"  {size(n):>9}  {p}" for n, p in rows) or empty


def _used(path, cancel):
    if not os.path.isdir(path):
        return 0
    _, out = run(["du", "-x", "-s", "-B1", "--", path], cancel, errors_too=False)
    first = out.split("\t")[0]
    return int(first) if first.isdigit() else 0


def cleanup_items(cancel):
    home = os.path.expanduser("~")
    rows = ((_used(f"{home}/.cache", cancel), "~/.cache (app caches, rebuilt when needed)"),
            (_used(f"{home}/.local/share/Trash", cancel), "Trash"),
            (_used("/var/cache/apt/archives", cancel), "downloaded .deb files (apt clean)"),
            (_used("/var/log", cancel), "/var/log (system logs)"))
    return sorted((r for r in rows if r[0]), reverse=True)


def collect(cancel=None):
    """Everything the Storage page draws, as (bytes, name) lists."""
    home = os.path.expanduser("~")
    return {"Your folders": folder_sizes(home, cancel), "Your biggest files": big_files(home, cancel),
            "Installed packages (apt)": apt_packages(cancel), "Snap apps": snaps(),
            "Possibly reclaimable": cleanup_items(cancel)}


def report(area="all", path="", cancel=None):
    home = os.path.expanduser("~")
    if path:
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            return f"{path} is not a folder."
        return (f"INSIDE {path}\nBiggest folders:\n{_lines(folder_sizes(path, cancel))}\n"
                f"Biggest files (over 50 MB):\n{_lines(big_files(path, cancel))}")
    area = area if area in ("apps", "files", "cleanup") else "all"
    d = shutil.disk_usage("/")
    out = [f"DISK /: {size(d.used)} used, {size(d.free)} free, {size(d.total)} total"]
    if area in ("all", "apps"):
        out += ["\nINSTALLED APPS AND PACKAGES (apt, installed size):", _lines(apt_packages(cancel))]
        if s := snaps():
            out += ["\nSNAP APPS:", _lines(s)]
        if shutil.which("flatpak"):
            _, text = run(["flatpak", "list", "--app", "--columns=name,size"], cancel)
            out += ["\nFLATPAK APPS:", text or "  none"]
    if area in ("all", "files"):
        out += [f"\nYOUR FOLDERS (inside {home}, hidden ones hold app data):",
                _lines(folder_sizes(home, cancel)),
                "\nYOUR BIGGEST FILES (over 50 MB):", _lines(big_files(home, cancel))]
    if area in ("all", "cleanup"):
        out += ["\nPOSSIBLY RECLAIMABLE:", _lines(cleanup_items(cancel))]
        if shutil.which("docker"):
            code, text = run(["docker", "system", "df"], cancel, timeout=30)
            out += ["\nDOCKER:", text if code == 0 else "  no permission to query Docker"]
    if area == "all":
        out += ["\nSYSTEM FOLDERS:",
                _lines(sorted(((_used(p, cancel), p) for p in ("/usr", "/var", "/opt", "/snap")),
                              reverse=True))]
    out.append("\nSizes overlap between sections (apps live in /usr). Some system files are "
               "unreadable without root, so system totals can be low.")
    return "\n".join(out)
