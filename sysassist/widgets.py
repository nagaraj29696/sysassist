"""Small GTK helpers shared by all pages."""
import threading

from gi.repository import GLib, Gtk, Pango


def ui(fn, *args):
    """Run fn on the GTK main thread."""
    GLib.idle_add(lambda: fn(*args) and False)


def background(fn):
    threading.Thread(target=fn, daemon=True).start()


def label(text="", css=None, wrap=False, xalign=0.0, **kw):
    w = Gtk.Label(label=text, xalign=xalign, **kw)
    if wrap:
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if css:
        for c in css.split():
            w.add_css_class(c)
    return w


def box(orientation="h", spacing=8, css=None, *children):
    b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if orientation == "h"
                else Gtk.Orientation.VERTICAL, spacing=spacing)
    if css:
        for c in css.split():
            b.add_css_class(c)
    for child in children:
        b.append(child)
    return b


def button(text, on_click, css=None):
    b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
    for c in (css or "").split():
        b.add_css_class(c)
    b.connect("clicked", lambda _b: on_click())
    return b


def output_view(text):
    view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False,
                        wrap_mode=Gtk.WrapMode.WORD_CHAR, css_classes=["output"])
    view.get_buffer().set_text(text)
    height = min(300, 20 + 17 * (text.count("\n") + 1))
    s = Gtk.ScrolledWindow(min_content_height=height, min_content_width=560)
    s.set_child(view)
    return s


def scrolled(child):
    s = Gtk.ScrolledWindow(vexpand=True, hexpand=True,
                           hscrollbar_policy=Gtk.PolicyType.NEVER)
    s.set_child(child)
    return s
