"""History, Updates, Network and Startup pages."""
import time

from gi.repository import Gtk, Pango

from . import actions, charts, maintenance, monitor
from .views import card, clear
from .widgets import background, box, button, label, output_view, scrolled, ui


def row(title, sub="", *widgets, state=None):
    names = box("v", 2, None, label(title, "title", ellipsize=Pango.EllipsizeMode.END))
    if sub:
        names.append(label(sub, "dim", ellipsize=Pango.EllipsizeMode.END, tooltip_text=sub))
    names.set_hexpand(True)
    line = box("h", 10, "row", names, *widgets)
    if state:
        line.prepend(label("●", f"dot {state}"))
    return line


def load_in_background(page, fetch, show):
    """Run fetch() off the main thread and hand the result to show()."""
    if page.loading:
        return
    page.loading = True

    def work():
        try:
            data, error = fetch(), ""
        except Exception as e:
            data, error = None, str(e)

        def done():
            page.loading = False
            if error:
                page.window.toast(error)
            else:
                show(data)
        ui(done)
    background(work)


class Page(Gtk.Box):
    def __init__(self, window, *toolbar):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window, self.loading = window, False
        self.body = box("v", 12, "list")
        self.append(box("h", 8, "toolbar", *toolbar, button("Refresh", self.refresh, "soft")))
        self.append(scrolled(self.body))


class HistoryPage(Page):
    RANGES = [("Last hour", 1), ("Last 6 hours", 6), ("Last 24 hours", 24), ("Last 7 days", 168)]

    def __init__(self, window):
        self.range = Gtk.DropDown.new_from_strings([name for name, _ in self.RANGES])
        self.switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        super().__init__(window, label("Record in background and alert me", "dim", hexpand=True),
                         self.switch, self.range)
        self.handler = self.switch.connect("notify::active", self.toggle)
        self.range.connect("notify::selected", lambda *_a: self.refresh())

    def toggle(self, switch, _param):
        on = switch.get_active()

        def work():
            error = monitor.set_enabled(on)

            def done():
                if error:
                    self.window.toast(f"Could not change recording: {error}")
                else:
                    self.window.toast("Recording every 30 seconds, kept for 7 days" if on
                                      else "Recording stopped")
                self.refresh()
            ui(done)
        background(work)

    def refresh(self):
        hours = self.RANGES[self.range.get_selected()][1]
        load_in_background(self, lambda: (*monitor.load(hours), monitor.is_enabled()), self.show_data)

    def show_data(self, data):
        samples, events, enabled = data
        with self.switch.handler_block(self.handler):
            self.switch.set_active(enabled)
        clear(self.body)
        if len(samples) < 2:
            self.body.append(label("No history yet. Turn recording on, then come back in a few minutes.",
                                   "dim", True))
        else:
            step = max(len(samples) // 400, 1)
            points = [max(samples[i:i + step], key=lambda s: s[1]) for i in range(0, len(samples), step)]
            chart = charts.LineChart(["CPU", "Memory"], maximum=100, points=max(len(points), 2), height=200)
            for s in points:
                chart.push(s[1], s[2])
            span = (f"{time.strftime('%d %b %H:%M', time.localtime(samples[0][0]))} to "
                    f"{time.strftime('%d %b %H:%M', time.localtime(samples[-1][0]))}")
            self.body.append(card("CPU and memory", chart, label(span, "dim")))
            busiest = box("v", 6)
            for s in sorted(samples, key=lambda s: s[1], reverse=True)[:8]:
                when = time.strftime("%d %b %H:%M", time.localtime(s[0]))
                busiest.append(row(f"{when}   CPU {s[1]:.0f}%   memory {s[2]:.0f}%", s[6]))
            self.body.append(card("Busiest moments", busiest))
        alerts = box("v", 6)
        for t, message in reversed(events[-30:]):
            alerts.append(row(message, time.strftime("%d %b %H:%M", time.localtime(t)), state="failed"))
        if not events:
            alerts.append(label("No alerts.", "dim"))
        self.body.append(card("Alerts", alerts))


class UpdatesPage(Page):
    def __init__(self, window):
        super().__init__(window, label("Updates and clean-up", "title", hexpand=True),
                         button("Check for updates", lambda: self.act("sudo apt-get update"), "soft"),
                         button("Install updates",
                                lambda: self.act("sudo apt update && sudo apt upgrade"), "primary"))

    def act(self, command):
        action = actions.command_action(command)
        if action.risk == "terminal":
            self.window.to_terminal(command)
        else:
            self.window.confirm(action, lambda ok, message: (
                None if ok is None else (self.window.toast(message[-200:]), self.refresh())))

    def refresh(self):
        def fetch():
            return (maintenance.upgradable(), maintenance.autoremovable(),
                    maintenance.storage.cleanup_items(None))
        load_in_background(self, fetch, self.show_data)

    def show_data(self, data):
        updates, old, cleanable = data
        clear(self.body)
        clean = box("v", 6)
        if old:
            clean.append(row(f"{len(old)} packages no longer needed", ", ".join(old),
                             button("Review in Terminal",
                                    lambda: self.act("sudo apt autoremove"), "soft")))
        fixes = {"apt clean": "sudo apt-get clean", "Trash": "gio trash --empty",
                 "system logs": "sudo journalctl --vacuum-time=7d"}
        for size, what in cleanable:
            command = next((c for key, c in fixes.items() if key in what), "")
            extra = [button("Clean", lambda c=command: self.act(c), "danger")] if command else []
            clean.append(row(what, "", label(maintenance.storage.size(size), "num"), *extra))
        self.body.append(card("Clean up", clean))
        pending = box("v", 6)
        for line in updates[:100]:
            name, _, rest = line.partition("/")
            pending.append(row(name, rest))
        if not updates:
            pending.append(label("Nothing pending since the last check.", "dim"))
        self.body.append(card(f"{len(updates)} pending updates", pending))


class NetworkPage(Page):
    def __init__(self, window):
        super().__init__(window, label("Who is using the network", "title", hexpand=True))

    def refresh(self):
        load_in_background(self, maintenance.connections, self.show_data)

    def show_data(self, data):
        listening, active = data
        clear(self.body)
        ports = box("v", 6)
        for r in listening:
            extra = [button("Stop", lambda p=r["pid"]: self.window.request_process(p, False), "danger")] \
                if r["pid"] else []
            reach = "this computer only" if r["local"].startswith(("127.", "::1")) else "reachable from the network"
            ports.append(row(f"Port {r['port']}  ·  {r['name']}", f"{r['local']} · {reach}", *extra))
        self.body.append(card("Listening ports", ports))
        live = box("v", 6)
        for r in active[:80]:
            live.append(row(r["name"], f"port {r['port']} → {r['remote']}"))
        self.body.append(card(f"{len(active)} active connections", live))


class StartupPage(Page):
    def __init__(self, window):
        super().__init__(window, label("What runs automatically", "title", hexpand=True))

    def refresh(self):
        def fetch():
            return (maintenance.autostart(), maintenance.enabled_services(),
                    maintenance.cron(), maintenance.timers())
        load_in_background(self, fetch, self.show_data)

    def show_data(self, data):
        apps, services, cron, timers = data
        clear(self.body)
        listing = box("v", 6)
        for app in apps:
            switch = Gtk.Switch(active=app["enabled"], valign=Gtk.Align.CENTER)
            switch.connect("notify::active", self.toggle, app)
            listing.append(row(app["name"], app["command"], switch))
        if not apps:
            listing.append(label("None found.", "dim"))
        self.body.append(card("Apps that start with your desktop", listing))
        boot = box("v", 6)
        for name in services:
            boot.append(row(name, "", button(
                "Disable", lambda n=name: self.window.request_service("disable", n), "danger")))
        self.body.append(card("Services enabled at boot", boot))
        self.body.append(card("Your cron jobs", output_view(cron or "None.")))
        self.body.append(card("System timers", output_view(timers or "Not available.")))

    def toggle(self, switch, _param, app):
        try:
            maintenance.set_autostart(app["file"], switch.get_active())
            self.window.toast(f"{app['name']} will {'' if switch.get_active() else 'not '}start next login")
        except (OSError, ValueError) as e:
            self.window.toast(str(e))
