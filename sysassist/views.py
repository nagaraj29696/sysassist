"""Dashboard, Storage, Memory and Logs pages."""
import json
import os
import shutil
import time

import psutil
from gi.repository import Gtk, Pango

from . import actions, charts, docker, store, storage
from .agent import loaded_models, unload_model
from .runner import Cancel, Cancelled
from .widgets import background, box, button, label, output_view, scrolled, ui


def card(title, *children):
    return box("v", 8, "panel", label(title.upper(), "stat-title"), *children)


def clear(container):
    while child := container.get_first_child():
        container.remove(child)


def disk_parts(d):
    reserved = max(d.total - d.used - d.free, 0)  # kept back by the filesystem for root
    return [(d.used, "Used"), (d.free, "Free"), (reserved, "Reserved")]


def bar_list(container, rows, fmt, action=None):
    """rows: (value, name). Draws one labelled bar per row."""
    clear(container)
    top = max((v for v, _ in rows), default=0) or 1
    for value, name in rows:
        title = label(name, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE, tooltip_text=name)
        line = box("h", 8, None, title, label(fmt(value), "num", xalign=1))
        if action:
            line.append(button("Look inside", lambda n=name: action(n), "soft small"))
        bar = Gtk.ProgressBar(fraction=value / top, css_classes=["meter"])
        container.append(box("v", 3, None, line, bar))
    if not rows:
        container.append(label("Nothing found.", "dim"))


class Dashboard(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.usage = charts.LineChart(["CPU", "Memory"], maximum=100, height=170)
        self.net = charts.LineChart(["Download", "Upload"], fmt=charts.rate)
        self.io = charts.LineChart(["Disk read", "Disk write"], fmt=charts.rate)
        self.cores = charts.CoreBars()
        self.donut = charts.Donut()
        self.top_cpu, self.top_mem = box("v", 8), box("v", 8)
        pair = lambda a, b: box("h", 12, None, a, b)  # noqa: E731
        page = box("v", 12, "list",
                   card("CPU and memory, last 10 minutes", self.usage),
                   pair(card("Network", self.net), card("Disk activity", self.io)),
                   pair(card("Each CPU core", self.cores), card("Disk space on /", self.donut)),
                   pair(card("Top CPU", self.top_cpu), card("Top memory", self.top_mem)))
        for row in (page,):
            child = row.get_first_child()
            while child:
                child.set_hexpand(True)
                if isinstance(child, Gtk.Box) and child.get_orientation() == Gtk.Orientation.HORIZONTAL:
                    child.set_homogeneous(True)
                child = child.get_next_sibling()
        self.append(scrolled(page))
        self.last = None
        psutil.cpu_percent(None, percpu=True)

    def update(self, cpu, mem, disk, processes):
        now = time.monotonic()
        net, io = psutil.net_io_counters(), psutil.disk_io_counters()
        current = (now, net.bytes_recv, net.bytes_sent,
                   io.read_bytes if io else 0, io.write_bytes if io else 0)
        if self.last:
            dt = max(now - self.last[0], 0.001)
            d = [max(a - b, 0) / dt for a, b in zip(current[1:], self.last[1:])]
            self.net.push(d[0], d[1])
            self.io.push(d[2], d[3])
        self.last = current
        self.usage.push(cpu, mem.percent)
        self.cores.set(psutil.cpu_percent(None, percpu=True))
        self.donut.set(disk_parts(disk), storage.size(disk.total))
        live = [p for p in processes if p["mem"]]
        for target, key, fmt in ((self.top_cpu, "cpu", lambda v: f"{v:.1f}%"),
                                 (self.top_mem, "mem", lambda v: f"{v / 1024**2:,.0f} MB")):
            top = sorted(live, key=lambda r: r[key], reverse=True)[:5]
            bar_list(target, [(r[key], f"{r['name']}  ·  {r['pid']}") for r in top], fmt)


class StoragePage(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.cancel = None
        self.status = label("Press Scan to see what is using your disk.", "dim", hexpand=True)
        self.scan_button = button("Scan", self.scan, "primary")
        self.stop_button = button("■ Stop", self.stop, "danger")
        self.stop_button.set_visible(False)
        self.results = box("v", 12, "list")
        self.append(box("h", 8, "toolbar", self.status, self.scan_button, self.stop_button))
        self.append(scrolled(self.results))

    def _start(self, work, done):
        if self.cancel:
            return
        cancel = self.cancel = Cancel()
        self.status.set_text("Measuring… large folders take a while.")
        self.scan_button.set_visible(False)
        self.stop_button.set_visible(True)

        def run():
            try:
                data = work(cancel)
                ui(self._finish, cancel, done, data, "")
            except Cancelled:
                pass
            except Exception as e:
                ui(self._finish, cancel, None, None, f"Scan failed: {e}")
        background(run)

    def _finish(self, cancel, done, data, error):
        if cancel is not self.cancel:
            return
        self.cancel = None
        self.stop_button.set_visible(False)
        self.scan_button.set_visible(True)
        self.status.set_text(error or time.strftime("Scanned at %H:%M"))
        if done:
            done(data)

    def stop(self):
        if self.cancel:
            self.cancel.set()
            self.cancel = None
            self.stop_button.set_visible(False)
            self.scan_button.set_visible(True)
            self.status.set_text("Scan stopped.")

    def scan(self):
        self._start(storage.collect, self.show_overview)

    def show_overview(self, data):
        clear(self.results)
        d = shutil.disk_usage("/")
        donut = charts.Donut()
        donut.set(disk_parts(d), storage.size(d.total))
        self.results.append(card("Disk /", donut))
        for title, rows in data.items():
            if not rows:
                continue
            content = box("v", 8)
            bar_list(content, rows, storage.size,
                     self.look if title == "Your folders" else None)
            self.results.append(card(title, content))

    def look(self, path):
        def done(data):
            clear(self.results)
            self.results.append(button("← Back to overview", self.scan, "soft"))
            for title, rows, action in (("Folders", data[0], self.look), ("Big files", data[1], None)):
                content = box("v", 8)
                bar_list(content, rows, storage.size, action)
                self.results.append(card(f"{title} in {path}", content))
        self._start(lambda c: (storage.folder_sizes(path, c), storage.big_files(path, c)), done)


class DockerPage(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.loading = False
        self.status = label("", "dim", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.containers, self.images, self.logs = box("v", 6), box("v", 6), box("v", 6)
        self.log_card = card("Logs", self.logs)
        self.projects = box("v", 6)
        self.project_card = card("Compose projects", self.projects)
        self.project_card.set_visible(False)
        self.log_card.set_visible(False)
        self.append(box("h", 8, "toolbar", self.status,
                        button("Clean up", lambda: self.act("prune"), "danger"),
                        button("Refresh", self.refresh, "soft")))
        self.append(scrolled(box("v", 12, "list", self.project_card, card("Containers", self.containers),
                                 self.log_card, card("Images", self.images))))

    def refresh(self):
        if self.loading:
            return
        self.loading = True
        self.status.set_text("Asking Docker…")

        def work():
            try:
                data = (docker.containers(), docker.images(), "")
            except RuntimeError as e:
                data = ([], [], str(e))
            ui(self.fill, *data)
        background(work)

    def fill(self, containers, images, error):
        self.loading = False
        running = sum(c.get("State") == "running" for c in containers)
        self.status.set_text(error or f"{running} running · {len(containers)} containers · {len(images)} images")
        self.status.set_tooltip_text(error or None)
        self.status.set_wrap(bool(error))
        self.status.set_ellipsize(Pango.EllipsizeMode.NONE if error else Pango.EllipsizeMode.END)
        clear(self.containers)
        for c in containers:
            name, state = c.get("Names", "?"), c.get("State", "")
            row = self.row("active" if state == "running" else "inactive", name,
                           " · ".join(x for x in (c.get("Image"), c.get("Status"), c.get("Ports")) if x))
            row.append(button("Logs", lambda n=name: self.show_logs(n), "soft"))
            if state == "running":
                verbs = (("Restart", "restart", "soft"), ("Stop", "stop", "danger"))
            elif state == "paused":
                verbs = (("Unpause", "unpause", "soft"),)
            else:
                verbs = (("Start", "start", "soft"), ("Remove", "remove", "danger"))
            for text, verb, css in verbs:
                row.append(button(text, lambda v=verb, n=name: self.act(v, n), css))
            self.containers.append(row)
        clear(self.projects)
        for p in docker.projects():
            name = p.get("Name", "?")
            status = p.get("Status", "")
            line = self.row("active" if "running" in status else "inactive", name, status)
            for text, verb, css in (("Start", "compose-start", "soft"), ("Stop", "compose-stop", "soft"),
                                    ("Restart", "compose-restart", "soft"), ("Down", "compose-down", "danger")):
                line.append(button(text, lambda v=verb, n=name: self.act(v, n), css))
            self.projects.append(line)
        self.project_card.set_visible(self.projects.get_first_child() is not None)
        clear(self.images)
        for i in images:
            tagged = i.get("Repository", "<none>") != "<none>" and i.get("Tag", "<none>") != "<none>"
            name = f"{i['Repository']}:{i['Tag']}" if tagged else i.get("ID", "?")
            row = self.row("inactive", name, f"{i.get('Size', '')} · created {i.get('CreatedSince', '')}")
            row.append(button("Remove", lambda n=name: self.act("remove-image", n), "danger"))
            self.images.append(row)
        for target, rows in ((self.containers, containers), (self.images, images)):
            if not rows:
                target.append(label("Nothing to show.", "dim"))

    def row(self, state, title, sub):
        names = box("v", 2, None, label(title, "title", ellipsize=Pango.EllipsizeMode.END),
                    label(sub, "dim", ellipsize=Pango.EllipsizeMode.END, tooltip_text=sub))
        names.set_hexpand(True)
        return box("h", 10, "row", label("●", f"dot {state}"), names)

    def act(self, verb, name=""):
        try:
            self.window.confirm(actions.docker_action(verb, name))
        except actions.Refused as e:
            self.window.toast(str(e))

    def show_logs(self, name):
        def show(text):
            clear(self.logs)
            self.logs.append(label(name, "title"))
            self.logs.append(output_view(text))
            self.logs.append(button("Close", lambda: self.log_card.set_visible(False), "soft"))
            self.log_card.set_visible(True)

        def work():
            try:
                text = docker.logs(name)
            except RuntimeError as e:
                text = str(e)
            ui(show, text)
        background(work)


class MemoryPage(Gtk.Box):
    SIZES = [4096, 8192, 16384, 32768]

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        agent = window.agent

        self.meter = Gtk.ProgressBar(css_classes=["meter"])
        self.meter_text = label("", "dim", True)
        size = Gtk.DropDown.new_from_strings([f"{n:,} tokens" for n in self.SIZES])
        current = agent.options["context"]
        size.set_selected(self.SIZES.index(current) if current in self.SIZES else 1)
        size.connect("notify::selected", lambda d, _p: window.set_option("context", self.SIZES[d.get_selected()]))

        self.loaded = box("v", 8)
        self.items = box("v", 6)
        page = box("v", 12, "list",
                   card("Chat memory",
                        self.switch("Remember the conversation", "Off: every question starts fresh", "remember"),
                        self.switch("Keep memory after closing", "Saved on this computer only", "persist"),
                        self.meter, self.meter_text,
                        box("h", 8, None, label("Context size (bigger uses more RAM)", hexpand=True), size),
                        box("h", 8, None, button("Clear memory", self.clear_memory, "danger"))),
                   card("Models in RAM now", self.loaded),
                   card("What the model remembers", self.items))
        self.append(scrolled(page))

    def switch(self, title, sub, key):
        toggle = Gtk.Switch(active=self.window.agent.options[key], valign=Gtk.Align.CENTER)
        toggle.connect("notify::active", lambda s, _p: (self.window.set_option(key, s.get_active()),
                                                        self.refresh()))
        names = box("v", 2, None, label(title, "title"), label(sub, "dim"))
        names.set_hexpand(True)
        return box("h", 12, None, names, toggle)

    def clear_memory(self):
        if self.window.busy:
            self.window.toast("Press Stop or wait for the answer first.")
            return
        self.window.agent.clear_memory()
        self.window.clear_chat()
        self.refresh()

    def refresh(self):
        agent = self.window.agent
        limit = agent.options["context"]
        self.meter.set_fraction(min(agent.used_tokens / limit, 1))
        self.meter_text.set_text(f"Last request used {agent.used_tokens:,} of {limit:,} tokens. "
                                 "Older messages are dropped as it fills up.")
        clear(self.items)
        memory = [m for m in agent.memory() if m["content"].strip()]
        for m in memory[-30:]:
            who = {"user": "You", "assistant": "AI", "tool": "Data"}[m["role"]]
            text = " ".join(m["content"].split())
            self.items.append(box("h", 10, "row", label(who, "title", width_chars=4),
                                  label(text[:300], "dim", ellipsize=Pango.EllipsizeMode.END, hexpand=True)))
        if not memory:
            self.items.append(label("Nothing yet.", "dim"))
        self.refresh_loaded()

    def refresh_loaded(self):
        def work():
            try:
                ui(self.show_loaded, loaded_models(), "")
            except Exception as e:
                ui(self.show_loaded, [], str(e))
        background(work)

    def show_loaded(self, models, error):
        clear(self.loaded)
        for m in models:
            gpu = f" ({m['vram'] / 1e9:.1f} GB on GPU)" if m["vram"] else ""
            row = box("h", 10, "row", label("●", "dot active"), label(m["name"], "title", hexpand=True),
                      label(f"{m['size'] / 1e9:.1f} GB{gpu}", "num"))
            row.append(button("Remove from RAM", lambda n=m["name"]: self.unload(n), "soft"))
            self.loaded.append(row)
        if not models:
            self.loaded.append(label(error or "No model is loaded.", "dim", True))

    def unload(self, name):
        if self.window.busy:
            self.window.toast("Press Stop or wait for the answer first.")
            return

        def work():
            try:
                unload_model(name)
                time.sleep(0.5)
            except Exception as e:
                ui(self.window.toast, f"Could not remove it: {e}")
            ui(self.refresh_loaded)
        background(work)


class LogsPage(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.search = Gtk.SearchEntry(placeholder_text="Search questions, tools and commands", hexpand=True)
        self.search.connect("search-changed", lambda _e: self.render())
        toggle = Gtk.Switch(active=window.agent.options["logging"], valign=Gtk.Align.CENTER)
        toggle.connect("notify::active", lambda s, _p: window.set_option("logging", s.get_active()))
        self.summary = label("", "dim")
        self.entries = box("v", 8)
        self.records = []
        self.append(box("h", 8, "toolbar", self.search, label("Record", "dim"), toggle,
                        button("Export", self.export, "soft"), button("Clear", self.clear_logs, "danger")))
        self.append(scrolled(box("v", 10, "list", self.summary, self.entries)))

    def refresh(self):
        self.records = store.logs()
        self.render()

    def render(self):
        clear(self.entries)
        q = self.search.get_text().lower()
        rows = [r for r in reversed(self.records) if q in json.dumps(r).lower()]
        times = [r.get("seconds", 0) for r in rows]
        self.summary.set_text(f"{len(rows)} queries · average {sum(times) / len(times):.1f}s"
                              if rows else "No queries recorded.")
        for r in rows[:100]:
            status = str(r.get("status", "?"))
            mark = {"ok": "✓", "stopped": "■"}.get(status, "✕")
            when = time.strftime("%d %b %H:%M:%S", time.localtime(r.get("time", 0)))
            question = " ".join(str(r.get("question", "")).split())[:80]
            expander = Gtk.Expander(label=f"{mark}  {when}   {question}   ·  {r.get('seconds', 0)}s",
                                    css_classes=["row"])
            expander.connect("notify::expanded", self.fill, r)
            self.entries.append(expander)

    def fill(self, expander, _param, r):
        if not expander.get_expanded() or expander.get_child():
            return
        lines = [f"Model    {r.get('model')}", f"Status   {r.get('status')}",
                 f"Time     {r.get('seconds')}s",
                 f"Tokens   {r.get('tokens_in', 0)} in, {r.get('tokens_out', 0)} out", ""]
        for i, s in enumerate(r.get("steps", []), 1):
            lines += [f"Step {i}: {s.get('tool')} {json.dumps(s.get('args', {}))}  ({s.get('seconds')}s)"]
            if s.get("approval"):
                lines.append(f"Approval: {s['approval']}")
            lines += [s.get("output", ""), ""]
        lines += ["Answer:", r.get("answer", "")]
        if r.get("notes"):
            lines += ["", "Diagnostics:", *r["notes"]]
        expander.set_child(output_view("\n".join(lines)))

    def export(self):
        path = os.path.expanduser(time.strftime("~/sysassist-logs-%Y%m%d-%H%M%S.json"))
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                json.dump(store.logs(), f, indent=2)
            self.window.toast(f"Saved to {path}")
        except OSError as e:
            self.window.toast(f"Could not export: {e}")

    def clear_logs(self):
        store.clear_logs()
        self.refresh()
