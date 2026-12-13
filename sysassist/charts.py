"""Small cairo charts. Colours match style.css."""
import math
from collections import deque

from gi.repository import Gtk

ACCENT, ACCENT2 = (0.49, 0.42, 1.0), (0.25, 0.82, 0.79)
WARN, BAD = (1.0, 0.71, 0.33), (1.0, 0.42, 0.48)
MUTED, LINE, TEXT = (0.55, 0.58, 0.65), (0.16, 0.19, 0.26), (0.90, 0.91, 0.94)
PALETTE = [ACCENT, ACCENT2, WARN, BAD, (0.36, 0.65, 1.0), (0.24, 0.86, 0.59)]


def rate(n):
    for unit in ("B/s", "KB/s", "MB/s"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} GB/s"


def _text(cr, x, y, text, size=11, color=MUTED, right=False):
    cr.select_font_face("Ubuntu")
    cr.set_font_size(size)
    cr.set_source_rgb(*color)
    if right:
        x -= cr.text_extents(text).x_advance
    cr.move_to(x, y)
    cr.show_text(text)


class Chart(Gtk.DrawingArea):
    def __init__(self, height):
        super().__init__(hexpand=True, content_height=height, content_width=220)
        self.set_draw_func(lambda _a, cr, w, h: self.draw(cr, w, h))


class LineChart(Chart):
    """History of one or more series. points=200 at 3 s each is 10 minutes."""

    def __init__(self, names, maximum=None, fmt=lambda v: f"{v:.0f}%", points=200, height=150):
        super().__init__(height)
        self.names, self.maximum, self.fmt, self.points = names, maximum, fmt, points
        self.series = [deque(maxlen=points) for _ in names]

    def push(self, *values):
        for s, v in zip(self.series, values):
            s.append(v)
        self.queue_draw()

    def draw(self, cr, w, h):
        top = self.maximum or max([1024.0] + [v for s in self.series for v in s]) * 1.15
        y0, y1 = 22, h - 6
        cr.set_line_width(1)
        for i in range(3):
            y = y0 + (y1 - y0) * i / 2
            cr.set_source_rgb(*LINE)
            cr.move_to(0, y)
            cr.line_to(w, y)
            cr.stroke()
        _text(cr, w, y0 - 7, f"max {self.fmt(top)}", 10, right=True)
        x_label = 0
        for i, (name, s) in enumerate(zip(self.names, self.series)):
            color = PALETTE[i]
            label = f"{name}  {self.fmt(s[-1]) if s else '–'}"
            _text(cr, x_label, 13, label, 12, color)
            x_label += cr.text_extents(label).x_advance + 18
            if len(s) < 2:
                continue
            step = w / (self.points - 1)
            start = w - step * (len(s) - 1)
            pts = [(start + step * n, y1 - min(v / top, 1) * (y1 - y0)) for n, v in enumerate(s)]
            cr.move_to(pts[0][0], y1)
            for p in pts:
                cr.line_to(*p)
            cr.line_to(pts[-1][0], y1)
            cr.close_path()
            cr.set_source_rgba(*color, 0.14)
            cr.fill()
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.set_source_rgb(*color)
            cr.set_line_width(2)
            cr.stroke()


class CoreBars(Chart):
    def __init__(self):
        super().__init__(130)
        self.values = []

    def set(self, values):
        self.values = values
        self.queue_draw()

    def draw(self, cr, w, h):
        if not self.values:
            return
        slot = w / len(self.values)
        for i, v in enumerate(self.values):
            x, bw, full = i * slot + slot * 0.15, slot * 0.7, h - 20
            cr.set_source_rgb(*LINE)
            cr.rectangle(x, 0, bw, full)
            cr.fill()
            cr.set_source_rgb(*(BAD if v > 90 else WARN if v > 75 else ACCENT))
            cr.rectangle(x, full * (1 - v / 100), bw, full * v / 100)
            cr.fill()
            if slot > 18:
                _text(cr, x, h - 5, str(i), 10)


class Donut(Chart):
    def __init__(self):
        super().__init__(150)
        self.parts, self.centre = [], ""

    def set(self, parts, centre):
        """parts: (value, name) pairs."""
        self.parts, self.centre = parts, centre
        self.queue_draw()

    def draw(self, cr, w, h):
        total = sum(v for v, _ in self.parts)
        if not total:
            return
        r, cx, cy, angle = h / 2 - 12, h / 2, h / 2, -math.pi / 2
        cr.set_line_width(18)
        for i, (v, name) in enumerate(self.parts):
            end = angle + 2 * math.pi * v / total
            color = PALETTE[i % len(PALETTE)] if name != "Free" else LINE
            cr.set_source_rgb(*color)
            cr.set_line_width(18)
            cr.new_path()  # or cairo joins the arc to the last text
            cr.arc(cx, cy, r, angle, end)
            cr.stroke()
            angle = end
            cr.new_path()
            cr.set_source_rgb(*(color if name != "Free" else MUTED))
            cr.arc(h + 22, 33 + i * 24, 5, 0, 2 * math.pi)
            cr.fill()
            _text(cr, h + 34, 38 + i * 24, f"{name}  {100 * v / total:.0f}%", 13, TEXT)
        cr.select_font_face("Ubuntu")
        cr.set_font_size(16)
        _text(cr, cx - cr.text_extents(self.centre).x_advance / 2, cy + 6, self.centre, 16, TEXT)
