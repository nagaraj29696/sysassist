"""GTK4 / libadwaita user interface."""
import os
import random
import re
import shutil
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

import psutil  # noqa: E402

from . import actions, cloud, keys, settings, system  # noqa: E402
from .agent import Agent, Events, list_models, switch_model  # noqa: E402
from .runner import Cancel, Cancelled  # noqa: E402
from .pages import HistoryPage, NetworkPage, StartupPage, UpdatesPage  # noqa: E402
from .terminal import TerminalPage  # noqa: E402
from .views import Dashboard, DockerPage, LogsPage, MemoryPage, StoragePage  # noqa: E402
from .widgets import background, box, button, label, output_view, scrolled, ui  # noqa: E402

JARGON = ["Spinning up neurons", "Tokenizing your question", "Traversing attention heads",
          "Consulting the kernel oracle", "Crunching tensors", "Warming the KV cache"]
TOOL_JARGON = {"history": "Replaying the past", "updates": "Checking packages",
               "network": "Tracing sockets", "startup": "Reading boot entries",
               "docker": "Inspecting containers", "docker_action": "Preparing your confirmation",
               "overview": "Reading system vitals", "top_processes": "Enumerating PIDs",
               "power": "Chasing watts", "list_services": "Querying systemd",
               "service_logs": "Tailing the journal", "disk": "Probing block devices",
               "ports": "Sniffing open sockets", "storage": "Measuring folders and apps",
               "run_command": "Preparing a command", "stop_process": "Preparing your confirmation",
               "manage_service": "Preparing your confirmation"}
CODE_BLOCK = re.compile(r"```(?:bash|sh|shell|console)?[ \t]*\n(.*?)```", re.S)
SUGGESTIONS = ["How is my system doing?", "What is using the most memory?",
               "What is taking up my storage?", "Are any services failed?"]


class RunEvents(Events):
    """Forwards one question's events to the window, ignoring stopped runs."""

    def __init__(self, window, cancel):
        self.window, self.cancel = window, cancel

    def _post(self, fn, *args):
        ui(lambda: None if self.cancel.event.is_set() else fn(*args))

    def token(self, text):
        self._post(self.window.on_token, text)

    def notice(self, text):
        self._post(self.window.on_notice, text)

    def thinking(self, text):
        self._post(self.window.on_thinking, text)

    def tool(self, name):
        self._post(self.window.on_tool, name)

    def result(self, name, text):
        self._post(self.window.add_data, name, text)

    def approve(self, action, cancel):
        done, outcome = threading.Event(), []

        def finish(text):
            outcome.append(text)
            done.set()

        unregister = cancel.on_cancel(done.set)
        self._post(self.window.add_card, action, cancel, finish)
        done.wait()  # the model waits here for you
        unregister()
        cancel.check()
        return outcome[0]


class Stat(Gtk.Box):
    """A header card with a value and a level bar."""

    def __init__(self, title):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        self.add_css_class("stat")
        self.value = label("–", "stat-value")
        self.sub = label("", "dim")
        self.bar = Gtk.ProgressBar()
        for w in (label(title, "stat-title"), self.value, self.bar, self.sub):
            self.append(w)

    def update(self, percent, sub):
        self.value.set_text(f"{percent:.0f}%")
        self.bar.set_fraction(min(percent / 100, 1))
        self.sub.set_text(sub)
        for c in ("warn", "crit"):
            self.bar.remove_css_class(c)
        if percent > 90:
            self.bar.add_css_class("crit")
        elif percent > 75:
            self.bar.add_css_class("warn")


class ProcessRow(Gtk.Box):
    def __init__(self, window):
        super().__init__(spacing=12)
        self.add_css_class("row")
        self.pid = 0
        self.name = label(css="title", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.info = label(css="dim", ellipsize=Pango.EllipsizeMode.END)
        names = box("v", 2, None, self.name, self.info)
        names.set_hexpand(True)
        self.cpu = label(css="num", xalign=1, width_chars=7)
        self.mem = label(css="num", xalign=1, width_chars=9)
        self.append(names)
        self.append(self.cpu)
        self.append(self.mem)
        self.append(button("Stop", lambda: window.request_process(self.pid, False), "soft"))
        self.append(button("Kill", lambda: window.request_process(self.pid, True), "danger"))

    def update(self, r):
        self.pid = r["pid"]
        self.name.set_text(r["name"])
        self.info.set_text(f"PID {r['pid']} · {r['user']}")
        self.cpu.set_text(f"{r['cpu']:.1f}%")
        self.mem.set_text(f"{r['mem'] / 1024**2:,.0f} MB")


class Window(Adw.ApplicationWindow):
    ROWS = 60

    def __init__(self, app):
        super().__init__(application=app, title="System Assistant",
                         default_width=1100, default_height=760)
        options = settings.load()
        self.agent = Agent(os.environ.get("AGENT_MODEL") or options["model"] or "llama3.2:latest", options)
        self.switching = False
        self.cancel = None
        self.models = []
        self.sampler = system.Sampler()
        self.processes = []
        self.sort_key = "cpu"
        self.services = []
        self.busy = False
        self.sampling = False

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               vexpand=True, hexpand=True)
        self.stack.add_named(self.build_chat(), "chat")
        self.stack.add_named(self.build_processes(), "processes")
        self.stack.add_named(self.build_services(), "services")
        self.dashboard = Dashboard()
        self.storage_page = StoragePage()
        self.memory_page = MemoryPage(self)
        self.logs_page = LogsPage(self)
        self.docker_page = DockerPage(self)
        self.terminal = TerminalPage(self)
        self.extra_pages = {"history": HistoryPage(self), "updates": UpdatesPage(self),
                            "network": NetworkPage(self), "startup": StartupPage(self)}
        for name, page in (*self.extra_pages.items(), ("terminal", self.terminal)):
            self.stack.add_named(page, name)
        for name, page in (("dashboard", self.dashboard), ("storage", self.storage_page),
                           ("memory", self.memory_page), ("logs", self.logs_page),
                           ("docker", self.docker_page)):
            self.stack.add_named(page, name)

        self.stats = [Stat("CPU"), Stat("MEMORY"), Stat("DISK")]
        self.stats_bar = box("h", 12, "stats", *self.stats)
        main = box("v", 0, "main", self.stats_bar, self.stack)
        main.set_hexpand(True)
        body = box("h", 0, None, self.build_sidebar(), main)

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="System Assistant"))
        self.model_list = Gtk.StringList.new([self.agent.model])
        self.picker = Gtk.DropDown(model=self.model_list, tooltip_text="Ollama model")
        self.picker_handler = self.picker.connect("notify::selected", self.on_model)
        reload_models = Gtk.Button(icon_name="view-refresh-symbolic",
                                   tooltip_text="Reload the model list")
        reload_models.connect("clicked", lambda _b: self.load_models())
        header.pack_start(self.picker)
        header.pack_start(reload_models)
        keys_button = Gtk.Button(icon_name="dialog-password-symbolic",
                                 tooltip_text="Gemini and Claude API keys")
        keys_button.connect("clicked", lambda _b: self.key_dialog())
        header.pack_start(keys_button)
        self.cloud_badge = label("☁ Cloud model: data leaves this computer", "cloud")
        self.cloud_badge.set_visible(False)
        header.pack_end(self.cloud_badge)
        self.toasts = Adw.ToastOverlay(child=body)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)

        psutil.cpu_percent(None)
        self.load_models()
        self.restore_chat()
        self.refresh()
        GLib.timeout_add_seconds(3, self.refresh)

    # ---------- layout ----------

    def build_sidebar(self):
        nav = Gtk.ListBox(css_classes=["nav"])
        for name, title, icon in (("chat", "Chat", "mail-unread-symbolic"),
                                  ("dashboard", "Dashboard", "view-grid-symbolic"),
                                  ("processes", "Processes", "view-list-symbolic"),
                                  ("services", "Services", "emblem-system-symbolic"),
                                  ("docker", "Docker", "application-x-addon-symbolic"),
                                  ("terminal", "Terminal", "utilities-terminal-symbolic"),
                                  ("history", "History", "document-open-recent-symbolic"),
                                  ("network", "Network", "network-workgroup-symbolic"),
                                  ("updates", "Updates", "software-update-available-symbolic"),
                                  ("startup", "Startup", "system-run-symbolic"),
                                  ("storage", "Storage", "drive-harddisk-symbolic"),
                                  ("memory", "Memory", "edit-paste-symbolic"),
                                  ("logs", "Logs", "text-x-generic-symbolic")):
            row = Gtk.ListBoxRow(child=box("h", 12, None,
                                           Gtk.Image.new_from_icon_name(icon), label(title)))
            row.page = name
            nav.append(row)
        nav.select_row(nav.get_row_at_index(0))
        nav.connect("row-selected", self.on_nav)
        foot = label("Changes always need\nyour approval.", "dim foot")
        auto = Gtk.Switch(active=self.agent.options["auto_read"], halign=Gtk.Align.START)
        auto.connect("notify::active", lambda sw, _p: self.set_option("auto_read", sw.get_active()))
        read = box("v", 6, "foot", label("Run read-only\ncommands without asking", "dim"), auto)
        side = box("v", 12, "sidebar", scrolled(nav), read, foot)
        side.set_hexpand(False)
        self.nav = nav
        return side

    def on_nav(self, _nav, row):
        if row:
            self.stack.set_visible_child_name(row.page)
            if row.page == "terminal" and self.terminal.term:
                self.terminal.term.grab_focus()
            self.stats_bar.set_visible(row.page in ("chat", "processes", "services"))
            if row.page == "services":
                self.load_services()
            elif row.page == "memory":
                self.memory_page.refresh()
            elif row.page in self.extra_pages:
                self.extra_pages[row.page].refresh()
            elif row.page == "docker":
                self.docker_page.refresh()
            elif row.page == "logs":
                self.logs_page.refresh()

    def go(self, page):
        i = 0
        while row := self.nav.get_row_at_index(i):
            if row.page == page:
                self.nav.select_row(row)
            i += 1

    def to_terminal(self, command):
        self.go("terminal")
        if self.terminal.type_command(command):
            return True
        self.toast("The terminal is busy or unavailable. Finish what is running there first.")
        return False

    def build_chat(self):
        self.chat = box("v", 12, "chat")
        chips = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2,
                            column_spacing=8, row_spacing=8, homogeneous=True)
        for s in SUGGESTIONS:
            chips.insert(button(s, lambda q=s: self.send(q), "chip"), -1)
        self.welcome = box("v", 14, "welcome",
                           label("What's happening on your machine?", "hero", True, 0.5,
                                 justify=Gtk.Justification.CENTER),
                           label("Ask in plain words. The model reads your system and explains it.",
                                 "dim", True, 0.5, justify=Gtk.Justification.CENTER),
                           chips)
        self.chat.append(self.welcome)
        self.chat_scroll = scrolled(self.chat)
        self.chat_scroll.get_vadjustment().connect("changed", self.stick_bottom)

        self.spinner = Gtk.Spinner()
        self.status = label("", "thinking")
        self.status_box = box("h", 8, "status", self.spinner, self.status)
        self.status_box.set_visible(False)

        self.entry = Gtk.Entry(placeholder_text="Ask about your system…", hexpand=True)
        self.entry.connect("activate", lambda _e: self.send(self.entry.get_text()))
        self.send_button = button("Send", lambda: self.send(self.entry.get_text()), "primary")
        self.stop_button = button("■ Stop", self.stop, "danger")
        self.stop_button.set_visible(False)
        composer = box("h", 8, "composer", self.entry, self.send_button, self.stop_button)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        self.add_controller(keys)
        return box("v", 0, None, self.chat_scroll, self.status_box, composer)

    def build_processes(self):
        self.proc_search = Gtk.SearchEntry(placeholder_text="Filter by name or PID", hexpand=True)
        self.proc_search.connect("search-changed", lambda _e: self.show_processes())
        sort = Gtk.DropDown.new_from_strings(["Sort by CPU", "Sort by memory"])
        sort.connect("notify::selected", self.on_sort)
        self.proc_rows = [ProcessRow(self) for _ in range(self.ROWS)]
        rows = box("v", 6, "list", *self.proc_rows)
        return box("v", 0, None, box("h", 8, "toolbar", self.proc_search, sort), scrolled(rows))

    def build_services(self):
        self.svc_search = Gtk.SearchEntry(placeholder_text="Filter services", hexpand=True)
        self.svc_search.connect("search-changed", lambda _e: self.show_services())
        self.svc_list = box("v", 6, "list")
        bar = box("h", 8, "toolbar", self.svc_search, button("Refresh", self.load_services, "soft"))
        return box("v", 0, None, bar, scrolled(self.svc_list))

    # ---------- models ----------

    def load_models(self):
        def work():
            models, problems = [], []
            try:
                models += list_models()
            except Exception as e:
                problems.append(f"Ollama: {e}")
            for provider in keys.PROVIDERS:
                if keys.get(provider):
                    try:
                        models += cloud.list_models(provider)
                    except Exception as e:
                        problems.append(str(e))
            ui(self.set_models, models, problems)
        background(work)

    def allowed(self, model):
        provider = cloud.split(model)[0]
        return provider is None or provider in self.agent.options["cloud_ok"].split()

    def set_models(self, models, problems=()):
        if problems:
            self.toast(problems[-1])
        names = [m["name"] for m in models]
        self.models = models
        if not models:
            self.cloud_badge.set_visible(False)
            if not any(keys.get(p) for p in keys.PROVIDERS):
                self.key_dialog("No local model was found. Start Ollama, or add a cloud API key.")
            return
        if self.agent.model not in names:
            # prefer a local model; a cloud one is only used once you have agreed
            usable = [n for n in names if self.allowed(n)]
            if usable:
                self.toast(f"{self.agent.model} is not available. Using {usable[0]}.")
                self.agent.model = usable[0]
        labels = []
        for m in models:
            provider, name = cloud.split(m["name"])
            labels.append(f"☁ {name}" if provider else f"{name}  ({m['size'] / 1e9:.1f} GB)"
                          + ("  · no tools" if m["tools"] is False else ""))
        with self.picker.handler_block(self.picker_handler):
            self.model_list.splice(0, self.model_list.get_n_items(), labels)
            if self.agent.model in names:
                self.picker.set_selected(names.index(self.agent.model))
            else:
                self.picker.set_selected(Gtk.INVALID_LIST_POSITION)
        self.cloud_badge.set_visible(cloud.is_cloud(self.agent.model) and self.agent.model in names)
        if self.agent.model not in names or not self.allowed(self.agent.model):
            first = names[self.picker.get_selected()] if self.agent.model in names else names[0]
            self.consent(first, lambda: self.use_model(first))

    def consent(self, model, then, refused=None):
        provider = cloud.split(model)[0]
        if self.allowed(model):
            then()
            return
        name = cloud.NAMES[provider]
        body = (f"Your questions, the chat memory and the output of tools and commands (process "
                f"names, file paths, logs) will be sent to {name}. Passwords and keys that are "
                "recognised are hidden, but not everything can be.")
        if provider == "gemini":
            body += ("\n\nOn Gemini's unpaid tier, Google may use this to improve its products and "
                     "people may review it. The terms differ for paid use and some regions.")
        else:
            body += "\n\nThe Claude API is billed by use, separately from a Claude.ai subscription."
        dialog = Adw.MessageDialog(transient_for=self, heading=f"Send system data to {name}?", body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", "I agree")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

        def answered(_d, response):
            if response == "ok":
                agreed = set(self.agent.options["cloud_ok"].split()) | {provider}
                self.set_option("cloud_ok", " ".join(sorted(agreed)))
                then()
            elif refused:
                refused()
        dialog.connect("response", answered)
        dialog.present()

    def on_model(self, picker, _param):
        i = picker.get_selected()
        if i >= len(self.models) or self.busy or self.switching:
            return
        new = self.models[i]["name"]
        if new != self.agent.model:
            self.consent(new, lambda: self.use_model(new), self.show_current_model)

    def show_current_model(self):
        names = [m["name"] for m in self.models]
        with self.picker.handler_block(self.picker_handler):
            self.picker.set_selected(names.index(self.agent.model) if self.agent.model in names
                                     else Gtk.INVALID_LIST_POSITION)

    def use_model(self, new):
        old = self.agent.model
        self.switching = True
        self.agent.model = new
        self.agent.used_tokens = 0
        self.set_option("model", new)
        self.show_current_model()
        self.cloud_badge.set_visible(cloud.is_cloud(new))
        self.picker.set_sensitive(False)
        self.send_button.set_sensitive(False)
        self.status_box.set_visible(True)
        self.status.set_text("Switching…")
        self.spinner.start()

        def work():
            try:
                switch_model(old, new, self.agent.options["context"],
                             lambda text: ui(self.status.set_text, f"{text}…"))
                message = f"Now using {cloud.split(new)[1]}"
            except Exception as e:
                message = f"Could not load {new}: {e}"
            ui(self.switched, message)
        background(work)

    def key_dialog(self, reason=""):
        dialog = Adw.MessageDialog(
            transient_for=self, heading="Cloud model API keys",
            body=(reason + "\n\n" if reason else "") +
                 "Create a key at aistudio.google.com (Gemini) or platform.claude.com (Claude). "
                 "Keys are stored in your Ubuntu keyring.")
        fields, content = {}, box("v", 8)
        for provider in keys.PROVIDERS:
            saved = bool(keys.get(provider))
            entry = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True)
            entry.set_property("placeholder-text",
                               "Saved. Leave empty to keep it" if saved else "Paste API key")
            remove = Gtk.CheckButton(label="Remove")
            remove.set_visible(saved)
            content.append(label(cloud.NAMES[provider], "title"))
            content.append(box("h", 8, None, entry, remove))
            fields[provider] = (entry, remove)
        dialog.set_extra_child(content)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", "Save")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

        def answered(_d, response):
            if response != "ok":
                return
            changes = {p: "" if remove.get_active() else entry.get_text().strip()
                       for p, (entry, remove) in fields.items()
                       if remove.get_active() or entry.get_text().strip()}

            def work():
                try:
                    for provider, key in changes.items():
                        where = keys.put(provider, key)
                        ui(self.toast, f"{cloud.NAMES[provider]} key " +
                           (f"saved in {where}" if key else "removed"))
                except OSError as e:
                    ui(self.toast, f"Could not save the key: {e}")
                ui(self.load_models)
            if changes:
                background(work)
        dialog.connect("response", answered)
        dialog.present()

    def switched(self, message):
        self.switching = False
        self.spinner.stop()
        self.status_box.set_visible(False)
        self.picker.set_sensitive(True)
        self.send_button.set_sensitive(True)
        self.toast(message)
        self.memory_page.refresh_loaded()

    # ---------- options and memory ----------

    def set_option(self, key, value):
        self.agent.options[key] = value
        settings.save(self.agent.options)
        if key in ("remember", "persist") and not self.busy:
            self.agent.save_memory()

    def restore_chat(self):
        for m in self.agent.memory():
            if m["role"] in ("user", "assistant") and m["content"].strip():
                self.welcome.set_visible(False)
                self.bubble(m["content"], m["role"])

    def clear_chat(self):
        child = self.chat.get_first_child()
        while child:
            following = child.get_next_sibling()
            if child is not self.welcome:
                self.chat.remove(child)
            child = following
        self.welcome.set_visible(True)

    # ---------- live data ----------

    def refresh(self):
        if not self.sampling:
            self.sampling = True

            def work():
                try:
                    data = (psutil.cpu_percent(None), psutil.virtual_memory(),
                            shutil.disk_usage("/"), self.sampler.sample())
                    ui(self.apply_sample, *data)
                finally:
                    self.sampling = False
            background(work)
        return True

    def apply_sample(self, cpu, mem, disk, processes):
        self.stats[0].update(cpu, f"{psutil.cpu_count()} cores · load {os.getloadavg()[0]:.2f}")
        self.stats[1].update(mem.percent, f"{system.gb(mem.total - mem.available)} of {system.gb(mem.total)}")
        self.stats[2].update(100 * disk.used / disk.total, f"{system.gb(disk.free)} free on /")
        self.processes = processes
        self.dashboard.update(cpu, mem, disk, processes)
        self.show_processes()

    def on_sort(self, dropdown, _param):
        self.sort_key = "mem" if dropdown.get_selected() == 1 else "cpu"
        self.show_processes()

    def show_processes(self):
        q = self.proc_search.get_text().lower()
        rows = [r for r in self.processes if r["mem"] and (q in r["name"].lower() or q == str(r["pid"]))]
        rows.sort(key=lambda r: r[self.sort_key], reverse=True)
        for i, widget in enumerate(self.proc_rows):
            widget.set_visible(i < len(rows))
            if i < len(rows):
                widget.update(rows[i])

    def load_services(self):
        def work():
            try:
                ui(self.set_services, system.services(), None)
            except RuntimeError as e:
                ui(self.set_services, [], str(e))
        background(work)

    def set_services(self, services, error):
        self.services = services
        self.show_services(error)

    def show_services(self, error=None):
        while child := self.svc_list.get_first_child():
            self.svc_list.remove(child)
        if error:
            self.svc_list.append(label(f"Could not list services: {error}", "dim", True))
            return
        q = self.svc_search.get_text().lower()
        for s in [s for s in self.services if q in s["name"].lower()][:200]:
            state = s["active"] if s["active"] in ("active", "failed") else "inactive"
            names = box("v", 2, None,
                        label(s["name"], "title", ellipsize=Pango.EllipsizeMode.END),
                        label(s["description"], "dim", ellipsize=Pango.EllipsizeMode.END))
            names.set_hexpand(True)
            row = box("h", 12, "row", label("●", f"dot {state}"), names, label(s["sub"], "dim"))
            verbs = ("restart", "stop") if state == "active" else ("start",)
            for verb in verbs:
                row.append(button(verb.capitalize(),
                                  lambda v=verb, n=s["name"]: self.request_service(v, n),
                                  "danger" if verb == "stop" else "soft"))
            self.svc_list.append(row)

    # ---------- actions from buttons ----------

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text[:200]), timeout=5))

    def request_process(self, pid, force):
        try:
            self.confirm(actions.process_action(pid, force))
        except actions.Refused as e:
            self.toast(str(e))

    def request_service(self, verb, name):
        try:
            self.confirm(actions.service_action(verb, name))
        except actions.Refused as e:
            self.toast(str(e))

    def confirm(self, action, on_result=None, on_start=None, cancel=None):
        dialog = Adw.MessageDialog(transient_for=self, heading=action.title, body=action.detail)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", "Confirm")
        dialog.set_close_response("cancel")
        dialog.set_default_response("cancel")
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        if action.confirm_word:
            entry = Gtk.Entry(placeholder_text=f"Type “{action.confirm_word}” to confirm")
            entry.connect("changed", lambda e: dialog.set_response_enabled(
                "ok", e.get_text().strip() == action.confirm_word))
            dialog.set_extra_child(entry)
            dialog.set_response_enabled("ok", False)

        def answered(_d, response):
            if response != "ok":
                if on_result:
                    on_result(None, "Cancelled.")
                return

            if on_start:
                on_start()

            def work():
                ok, message = actions.execute(action, cancel)
                ui(self.after_action, action, ok, message, on_result)
            background(work)

        dialog.connect("response", answered)
        dialog.present()
        return dialog

    def after_action(self, action, ok, message, on_result):
        if on_result:
            on_result(ok, message)
        else:
            self.toast(message)
        self.refresh()
        if action.kind == "service":
            self.load_services()
        elif action.kind == "docker":
            self.docker_page.refresh()

    # ---------- chat ----------

    def stick_bottom(self, adj):
        adj.set_value(adj.get_upper() - adj.get_page_size())

    def bubble(self, text, who):
        w = label(text, f"bubble {who}", True, selectable=True)
        w.set_halign(Gtk.Align.END if who == "user" else Gtk.Align.START)
        w.set_max_width_chars(72)
        self.chat.append(w)
        return w

    def add_card(self, action, cancel, finish):
        note = label("", "dim", True)
        note.set_visible(False)
        card = box("v", 8, f"card {action.risk}",
                   label(action.title, "title", True), label(action.detail, "dim", True))
        buttons = box("h", 8)
        state = {"dialog": None, "started": False}

        def close(text):
            buttons.set_visible(False)
            note.set_visible(True)
            note.set_text(text)

        def started():
            state["started"] = True
            close("Running…")
            self.set_status("Running")

        def result(ok, message):
            if ok is None:  # dialog cancelled: keep waiting, user can retry
                return
            note.set_text("✓ Finished" if ok else "✕ Did not succeed")
            card.append(output_view(message))
            self.set_status("Reading the result")
            finish(f"The user approved. {'Succeeded' if ok else 'FAILED'}. Output:\n{message[:6000]}")

        def review():
            state["dialog"] = self.confirm(action, result, started, cancel)

        def reject():
            close("Rejected.")
            self.set_status("Thinking")
            finish("The user rejected this. It was NOT run.")

        def stopped():
            self.terminal.cancel_wait()
            if state["dialog"] and not state["started"]:
                state["dialog"].force_close()
            if not state["started"]:
                close("Stopped. Nothing was run.")

        cancel.on_cancel(lambda: ui(stopped))
        if action.risk == "read":
            card.add_css_class("read")
        def got(text):
            close("✓ Result sent to the assistant")
            card.append(output_view(text or "(nothing was printed)"))
            self.go("chat")
            self.set_status("Reading the result")
            finish(f"The user ran it in the terminal. What the terminal showed:\n{text}")

        def in_terminal():
            if self.to_terminal(action.target):
                state["started"] = True
                buttons.set_visible(False)
                note.set_visible(True)
                note.set_text("Waiting for you in the Terminal page.")
                self.terminal.wait_for_result(action.target, got)
                self.set_status("Waiting for you in the Terminal")

        if action.risk == "terminal":
            buttons.append(button("Open in Terminal", in_terminal, "primary"))
        else:
            buttons.append(button("Review and run", review, "primary"))
            if action.kind == "command" and action.risk != "read":
                buttons.append(button("Use Terminal instead", in_terminal, "soft"))
        buttons.append(button("Reject", reject, "soft"))
        card.append(buttons)
        card.append(note)
        card.set_halign(Gtk.Align.START)
        self.chat.append(card)
        self.set_status("Waiting for your approval")

    def add_data(self, name, text):
        expander = Gtk.Expander(label=f"View data from {name[:80]}", css_classes=["data"])
        expander.set_child(output_view(text))
        expander.set_halign(Gtk.Align.START)
        expander.set_expanded(name == "storage")  # exact sizes, straight from the system
        self.chat.append(expander)

    def offer_commands(self, text):
        """If the model wrote a command in its answer, offer to run it here."""
        for found in CODE_BLOCK.findall(text)[:4]:
            lines = [ln.strip().removeprefix("$ ") for ln in found.splitlines()]
            for command in [ln for ln in lines if ln and not ln.startswith("#")][:3]:
                row = box("h", 10, "suggest", label(command, "num", ellipsize=Pango.EllipsizeMode.END,
                                                    max_width_chars=60, tooltip_text=command))
                row.append(button("Run and explain", lambda c=command: self.run_suggested(c), "soft"))
                row.append(button("To Terminal", lambda c=command: self.to_terminal(c), "soft"))
                row.set_halign(Gtk.Align.START)
                self.chat.append(row)

    def run_suggested(self, command):
        if self.busy:
            self.toast("Wait for the current answer, or press Stop.")
            return
        self.send(f"Run `{command}` and explain the output.", command=command)

    def set_status(self, text):
        self.phrase = text
        self.since = time.monotonic()

    def tick(self, cancel):
        if cancel is not self.cancel or not self.busy:
            return False
        waited = time.monotonic() - self.since
        if waited > 3 and self.phrase in JARGON:
            self.set_status(random.choice(JARGON))
        self.status.set_text(f"{self.phrase}… {time.monotonic() - self.started:.0f}s")
        return True

    def send(self, question, command=None):
        question = question.strip()
        if not question or self.busy or self.switching:
            return
        if not self.allowed(self.agent.model):
            self.consent(self.agent.model, lambda: self.send(question, command))
            return
        self.busy = True
        cancel = self.cancel = Cancel()
        self.welcome.set_visible(False)
        self.entry.set_text("")
        self.send_button.set_visible(False)
        self.stop_button.set_visible(True)
        self.picker.set_sensitive(False)
        self.bubble(question, "user")
        self.answer = self.thought = None
        self.reply_text = ""
        self.started = time.monotonic()
        self.set_status(random.choice(JARGON))
        self.tick(cancel)
        self.status_box.set_visible(True)
        self.spinner.start()
        GLib.timeout_add(250, self.tick, cancel)
        events = RunEvents(self, cancel)

        def work():
            try:
                self.agent.ask(question, events, cancel, command)
            except Cancelled:
                pass
            except Exception as e:
                events._post(self.bubble, str(e), "error")
            finally:
                ui(self.finish, cancel)
        background(work)

    def stop(self):
        if not self.busy:
            return
        self.cancel.set()
        pill = label("■ Stopped", "tool")
        pill.set_halign(Gtk.Align.START)
        self.chat.append(pill)
        self.finish(self.cancel)

    def on_key(self, _controller, key, _code, _state):
        if key == Gdk.KEY_Escape and self.busy and self.stack.get_visible_child_name() == "chat":
            self.stop()
            return True
        return False

    def on_notice(self, text):
        self.answer = None
        note = label(text, "tool", True)
        note.set_halign(Gtk.Align.START)
        self.chat.append(note)

    def on_thinking(self, text):
        if self.thought is None:
            self.thought = self.bubble("", "thought")
        self.thought.set_text(self.thought.get_text() + text)

    def on_token(self, token):
        if self.answer is None:
            self.answer = self.bubble("", "assistant")
        self.answer.set_text(self.answer.get_text() + token)
        self.reply_text += token

    def on_tool(self, name):
        self.answer = self.thought = None
        pill = label(f"⚙ {name}", "tool")
        pill.set_halign(Gtk.Align.START)
        self.chat.append(pill)
        self.set_status(TOOL_JARGON.get(name, "Preparing your confirmation"))

    def finish(self, cancel):
        if cancel is not self.cancel or not self.busy:
            return  # a stopped run reporting late
        self.busy = False
        self.spinner.stop()
        self.status_box.set_visible(False)
        self.stop_button.set_visible(False)
        self.send_button.set_visible(True)
        self.picker.set_sensitive(True)
        if not cancel.event.is_set():
            self.offer_commands(self.reply_text)
        self.entry.grab_focus()


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="io.github.sysassist",
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.get_style_manager().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        css = Gtk.CssProvider()
        css.load_from_path(os.path.join(os.path.dirname(__file__), "style.css"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        (self.get_active_window() or Window(self)).present()


def main():
    return App().run(sys.argv)
