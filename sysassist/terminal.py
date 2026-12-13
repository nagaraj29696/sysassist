"""The Terminal page: a real shell that only you can press Enter in."""
import os
import pwd

import gi
from gi.repository import Gdk, GLib, Gtk, Pango

from .widgets import box, button, label

try:
    gi.require_version("Vte", "3.91")
    from gi.repository import Vte
except (ValueError, ImportError):
    Vte = None


def _rgba(value):
    color = Gdk.RGBA()
    color.parse(value)
    return color


class TerminalPage(Gtk.Box):
    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window, self.term, self.pid = window, None, 0
        self.pending = None  # (command, start_row, finish) while the model waits
        if Vte is None:
            self.append(label("Install gir1.2-vte-3.91 to use the terminal.", "dim hero"))
            return
        self.term = Vte.Terminal(hexpand=True, vexpand=True, scrollback_lines=5000)
        self.term.set_font(Pango.FontDescription("Ubuntu Mono 12"))
        palette = [_rgba(c) for c in (
            "#1d2430", "#ff6b7a", "#3ddc97", "#ffb454", "#5ca8ff", "#7c6cff", "#3fd0c9", "#e6e9ef",
            "#8b95a7", "#ff8a96", "#6ee7b0", "#ffc97d", "#86bfff", "#9d91ff", "#6ee0da", "#ffffff")]
        self.term.set_colors(_rgba("#e6e9ef"), _rgba("#0a0d12"), palette)
        self.term.connect("child-exited", lambda *_a: self.spawn())
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        self.term.add_controller(keys)

        self.hint = label("You press Enter. sudo asks for your password here as usual.", "dim",
                          hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.done_button = button("Send result to chat", self.send_result, "primary")
        self.done_button.set_visible(False)
        self.append(box("h", 8, "toolbar", self.hint, self.done_button,
                        button("Explain selection", self.explain, "soft")))
        frame = box("v", 0, "terminal", self.term)
        frame.set_vexpand(True)
        self.append(frame)
        self.spawn()

    def spawn(self):
        shell = pwd.getpwuid(os.getuid()).pw_shell or "/bin/bash"

        def started(_term, pid, _error, *_a):
            self.pid = pid

        self.term.spawn_async(Vte.PtyFlags.DEFAULT, os.path.expanduser("~"), [shell], None,
                              GLib.SpawnFlags.DEFAULT, None, None, -1, None, started)

    def on_key(self, _c, key, _code, state):
        both = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        if state & both == both and key in (Gdk.KEY_C, Gdk.KEY_c):
            self.term.copy_clipboard_format(Vte.Format.TEXT)
            return True
        if state & both == both and key in (Gdk.KEY_V, Gdk.KEY_v):
            self.term.paste_clipboard()
            return True
        return False

    def busy(self):
        """True while a program other than the shell has the terminal."""
        try:
            return os.tcgetpgrp(self.term.get_pty().get_fd()) != self.pid
        except (OSError, AttributeError):
            return True

    def type_command(self, command):
        """Put a command on the prompt WITHOUT pressing Enter. Returns success."""
        if not self.term or not command.isprintable() or self.busy():
            return False
        self.term.feed_child(b"\x15" + command.encode())  # Ctrl-U clears the line first
        self.term.grab_focus()
        return True

    def wait_for_result(self, command, finish):
        row = self.term.get_cursor_position()[1]
        self.pending = (command, row, finish)
        self.done_button.set_visible(True)
        self.hint.set_text("Press Enter, answer any questions, then click Send result to chat.")

    def cancel_wait(self):
        self.pending = None
        if self.term:
            self.done_button.set_visible(False)

    def output_since(self, row):
        end = self.term.get_cursor_position()[1]
        text = self.term.get_text_range_format(
            Vte.Format.TEXT, row, 0, end, self.term.get_column_count())[0]
        return (text or "").strip()[-6000:]

    def send_result(self):
        if not self.pending:
            return
        _command, row, finish = self.pending
        text = self.output_since(row)
        self.cancel_wait()
        finish(text)

    def explain(self):
        if not self.term.get_has_selection():
            self.window.toast("Select some terminal text first.")
            return
        text = self.term.get_text_selected(Vte.Format.TEXT).strip()[-5000:]
        if self.window.busy:
            self.window.toast("Wait for the current answer, or press Stop.")
            return
        self.window.go("chat")
        self.window.send(f"Explain this terminal output:\n{text}")
