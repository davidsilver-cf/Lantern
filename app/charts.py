"""Small server-rendered SVG charts for the staff pages.

Every chart is plain SVG with one axis, thin marks and a hover layer
(static/charts.js reads the data-tip attributes). Every chart sits next to a
table with the same numbers, so hover is never the only way to read a value.

Colors are the validated default categorical order (blue, orange, aqua, yellow,
magenta, green, violet, red), assigned in that order and never cycled.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from decimal import Decimal
from html import escape

from markupsafe import Markup

# Colors are CSS custom properties (see static/style.css), so every chart follows the
# light, dark or auto theme. Light: blue #257de0, orange #f47230, aqua #00b894,
# yellow #f2a600, magenta #ee7fac, green #008a17, violet #6a4ce2, red #ec4647; the dark
# theme uses the same hues stepped for the dark surface. SVG marks take them through
# style="", because presentation attributes don't read var().
SERIES = [f"var(--series-{i})" for i in range(1, 9)]
OTHER = "var(--series-other)"
INK, INK2, GRID, AXIS, SURFACE = ("var(--chart-ink)", "var(--chart-ink-2)", "var(--chart-grid)",
                                  "var(--chart-axis)", "var(--panel)")
# Text inside a filled block: near-black on yellow, white elsewhere.
INSIDE_INK = {SERIES[3]: "#0b0b0b"}


@dataclass
class Series:
    name: str
    color: str
    values: list  # one per x; None = no point


def _f(v) -> float | None:
    return None if v is None else float(v)


def compact_money(v: float, signed: bool = False) -> str:
    sign = ("+" if v > 0 else "−" if v < 0 else "") if signed else ("−" if v < 0 else "")
    a = abs(v)
    if a >= 1_000_000:
        s = f"{a / 1_000_000:.1f}M"
    elif a >= 10_000:
        s = f"{int(a / 1_000 + 0.5)}K"
    elif a >= 1_000:
        s = f"{a / 1_000:.1f}K"
    else:
        s = f"{a:,.0f}"
    return f"{sign}${s.replace('.0M', 'M').replace('.0K', 'K')}"


def full_money(v, signed: bool = False) -> str:
    v = float(v)
    sign = ("+" if v > 0 else "−" if v < 0 else "") if signed else ("−" if v < 0 else "")
    return f"{sign}${abs(v):,.2f}"


def nice_ticks(lo: float, hi: float, count: int = 4) -> list[float]:
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / count
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks, t = [], start
    while t < hi + step * 0.999:
        ticks.append(round(t, 10) + 0.0)  # + 0.0 turns -0.0 into 0.0
        t += step
    return ticks


def _labelled(i: int, n: int, step: int) -> bool:
    """Every step-th period plus the last one, leaving out a label that would run into the last."""
    return i == n - 1 or (i % step == 0 and n - 1 - i >= step * 0.7)


def _tip(title: str, rows: list[tuple[str, str, str]]) -> str:
    return escape(json.dumps({"t": title, "r": rows}), quote=True)


def _legend(items: list[tuple[str, str, str]]) -> str:
    """items: (name, color, kind) with kind 'line' or 'box'."""
    out = []
    for name, color, kind in items:
        key = (f'<span class="key line" style="background:{color}"></span>' if kind == "line"
               else f'<span class="key box" style="background:{color}"></span>')
        out.append(f'<span class="item">{key}{escape(name)}</span>')
    return f'<div class="legend">{"".join(out)}</div>'


def _frame(svg: str, w: int, h: int, label: str, legend: str = "") -> Markup:
    return Markup(
        f'<figure class="chart">{legend}<svg viewBox="0 0 {w} {h}" role="img" aria-label="{escape(label)}" '
        f'preserveAspectRatio="xMidYMid meet">{svg}</svg><div class="tip" hidden></div></figure>')


def nav(v) -> str:
    return f"${float(v):,.2f}"


def nav_full(v) -> str:
    return f"${float(v):,.4f}"


def line_chart(labels: list[str], series: list[Series], label: str, area_first: bool = True,
               w: int = 640, h: int = 240, per_share: bool = False) -> Markup:
    """Lines over time on one money axis, with a crosshair tooltip. The first series gets a light area wash."""
    if not labels:
        return Markup('<p class="muted">Not enough data yet.</p>')
    left, right, top, bottom = 56, 76, 14, 26
    pw, ph = w - left - right, h - top - bottom
    tick_fmt, full_fmt = (nav, nav_full) if per_share else (compact_money, full_money)
    vals = [v for s in series for v in map(_f, s.values) if v is not None]
    if per_share:  # a price line doesn't need a zero baseline
        spread = (max(vals) - min(vals)) or max(vals) * 0.05
        lo, hi = min(vals) - spread * 0.2, max(vals) + spread * 0.2
    else:
        lo, hi = min(0.0, min(vals)), max(vals) * 1.05
    ticks = nice_ticks(lo, hi)
    lo, hi = ticks[0], ticks[-1]
    n = len(labels)

    def x(i):
        return left + (pw / 2 if n == 1 else pw * i / (n - 1))

    def y(v):
        return top + ph - (v - lo) / (hi - lo) * ph

    parts = []
    for t in ticks:
        parts.append(f'<line x1="{left}" x2="{left + pw}" y1="{y(t):.1f}" y2="{y(t):.1f}" style="stroke:{AXIS if t == lo and not per_share else GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end" class="tick">{tick_fmt(t)}</text>')
    step = max(1, math.ceil(n / 6))
    for i, lab in enumerate(labels):
        if _labelled(i, n, step):
            parts.append(f'<text x="{x(i):.1f}" y="{h - 6}" text-anchor="middle" class="tick">{escape(lab)}</text>')
    ends = []
    for k, s in enumerate(series):
        pts = [(x(i), y(float(v))) for i, v in enumerate(s.values) if v is not None]
        if not pts:
            continue
        d = " ".join(f"{'M' if j == 0 else 'L'}{px:.1f},{py:.1f}" for j, (px, py) in enumerate(pts))
        if k == 0 and area_first and len(pts) > 1:
            parts.append(f'<path d="{d} L{pts[-1][0]:.1f},{y(max(lo, 0)):.1f} L{pts[0][0]:.1f},{y(max(lo, 0)):.1f} Z" '
                         f'style="fill:{s.color}" opacity="0.10"/>')
        parts.append(f'<path d="{d}" fill="none" style="stroke:{s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
        px, py = pts[-1]
        parts.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" style="fill:{s.color};stroke:{SURFACE}" stroke-width="2"/>')
        last = next(float(v) for v in reversed(s.values) if v is not None)
        ends.append([py, tick_fmt(last) if per_share else compact_money(last)])
    # End labels (value only; the legend names the series). Skip one that would collide.
    ends.sort()
    placed = []
    for py, text in ends:
        if all(abs(py - q) >= 14 for q in placed):
            parts.append(f'<text x="{left + pw + 8}" y="{py + 4:.1f}" class="end">{text}</text>')
            placed.append(py)
    # Crosshair hit columns, one per x.
    parts.append(f'<line class="xhair" x1="0" x2="0" y1="{top}" y2="{top + ph}" style="stroke:{AXIS}" stroke-width="1" visibility="hidden"/>')
    colw = pw / max(n - 1, 1)
    for i, lab in enumerate(labels):
        rows = [[s.name, full_fmt(s.values[i]), s.color] for s in series if s.values[i] is not None]
        x0 = max(left, x(i) - colw / 2) if n > 1 else left
        x1 = min(left + pw, x(i) + colw / 2) if n > 1 else left + pw
        parts.append(f'<rect class="hit" data-x="{x(i):.1f}" data-tip="{_tip(lab, rows)}" x="{x0:.1f}" y="{top}" '
                     f'width="{x1 - x0:.1f}" height="{ph}" fill="transparent" tabindex="0"/>')
    legend = _legend([(s.name, s.color, "line") for s in series]) if len(series) > 1 else ""
    return _frame("".join(parts), w, h, label, legend)


def stacked_columns(labels: list[str], series: list[Series], label: str, w: int = 640, h: int = 240,
                    total_name: str = "Net change", filterable: bool = False) -> Markup:
    """Columns stacked up from zero for positive parts and down for negative parts.

    With filterable, the legend names are buttons: the first click shows only that series, the second
    hides it, the third shows everything again. Each view is drawn here, with its own scale, and waits
    in a <template> that static/charts.js swaps in.
    """
    if not labels:
        return Markup('<p class="muted">Not enough data yet.</p>')
    svg = _stack_svg(labels, series, series, w, h, total_name)
    if not filterable or len(series) < 2:
        return _frame(svg, w, h, label, _legend([(s.name, s.color, "box") for s in series]))
    buttons, views = [], []
    for k, s in enumerate(series):
        buttons.append(f'<button type="button" class="item" data-series="{k}" data-name="{escape(s.name)}">'
                       f'<span class="key box" style="background:{s.color}"></span>'
                       f'<span class="name">{escape(s.name)}</span></button>')
        others = [o for o in series if o is not s]
        for mode, shown in (("only", [s]), ("hide", others)):
            views.append(f'<template data-view="{mode}-{k}"><svg>'
                         f'{_stack_svg(labels, series, shown, w, h, total_name)}</svg></template>')
    legend = (f'<div class="legend filter" role="group" aria-label="Filter the chart by color">{"".join(buttons)}</div>'
              f'<div class="filter-note"><span role="status">{FILTER_HINT}</span>'
              '<button type="button" class="reset" hidden>Show all</button></div>')
    return _frame(svg, w, h, label, legend + "".join(views))


FILTER_HINT = "Click a color to show only that one."


def _stack_svg(labels: list[str], series: list[Series], shown: list[Series], w: int, h: int, total_name: str) -> str:
    """The marks of a stacked column chart, drawing only the shown series; the tooltip keeps the full total."""
    left, right, top, bottom = 56, 12, 14, 26
    pw, ph = w - left - right, h - top - bottom
    n = len(labels)
    pos = [sum(max(_f(s.values[i]) or 0, 0) for s in shown) for i in range(n)]
    neg = [sum(min(_f(s.values[i]) or 0, 0) for s in shown) for i in range(n)]
    ticks = nice_ticks(min(0.0, min(neg)), max(0.0, max(pos)))
    lo, hi = ticks[0], ticks[-1]

    def y(v):
        return top + ph - (v - lo) / (hi - lo) * ph

    parts = []
    for t in ticks:
        parts.append(f'<line x1="{left}" x2="{left + pw}" y1="{y(t):.1f}" y2="{y(t):.1f}" style="stroke:{AXIS if t == 0 else GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end" class="tick">{compact_money(t)}</text>')
    band = pw / n
    bw = min(24.0, band * 0.6)
    step = max(1, math.ceil(n / 8))
    for i, lab in enumerate(labels):
        cx = left + band * (i + 0.5)
        if _labelled(i, n, step):
            parts.append(f'<text x="{cx:.1f}" y="{h - 6}" text-anchor="middle" class="tick">{escape(lab)}</text>')
        up, down = 0.0, 0.0
        segs = []
        for s in shown:
            v = _f(s.values[i]) or 0
            if v == 0:
                continue
            if v > 0:
                y0, y1 = y(up), y(up + v)
                up += v
            else:
                y0, y1 = y(down + v), y(down)
                down += v
            segs.append((v > 0, min(y0, y1), abs(y1 - y0), s))
        for direction in (True, False):
            group = [g for g in segs if g[0] == direction]
            for j, (_, sy, sh, s) in enumerate(group):
                # 2px surface gap between touching segments; round only the outer data end.
                gap = 2 if j < len(group) - 1 else 0
                # The next segment sits further from zero, so leave the gap on the outer side.
                if direction:
                    sy, sh = sy + gap, max(sh - gap, 0.5)
                else:
                    sh = max(sh - gap, 0.5)
                outer = j == len(group) - 1
                bar = _bar(cx - bw / 2, sy, bw, sh, s.color, outer, up=direction)
                parts.append(f'<g data-series="{series.index(s)}">{bar}</g>')
        total = sum(_f(s.values[i]) or 0 for s in series)
        rows = [[s.name, full_money(s.values[i] or 0, signed=True), s.color] for s in shown]
        partial = len(shown) < len(series)
        if partial and len(shown) > 1:
            rows.append(["Total shown", full_money(sum(_f(s.values[i]) or 0 for s in shown), signed=True), ""])
        rows.append([f"{total_name}, all colors" if partial else total_name, full_money(total, signed=True), ""])
        parts.append(f'<rect class="hit bar" data-tip="{_tip(lab, rows)}" x="{left + band * i:.1f}" y="{top}" '
                     f'width="{band:.1f}" height="{ph}" fill="transparent" tabindex="0"/>')
    return "".join(parts)


def bar_columns(labels: list[str], values: list, label: str, color: str = SERIES[0], pct: bool = False,
                w: int = 640, h: int = 240) -> Markup:
    """One series of columns around zero (used for period returns)."""
    vals = [_f(v) or 0 for v in values]
    if not labels:
        return Markup('<p class="muted">Not enough data yet.</p>')
    left, right, top, bottom = 56, 12, 18, 26
    pw, ph = w - left - right, h - top - bottom
    ticks = nice_ticks(min(0.0, min(vals)), max(0.0001, max(vals)))
    lo, hi = ticks[0], ticks[-1]

    def y(v):
        return top + ph - (v - lo) / (hi - lo) * ph

    fmt = (lambda v: f"{v * 100:.1f}%") if pct else compact_money
    parts = []
    for t in ticks:
        parts.append(f'<line x1="{left}" x2="{left + pw}" y1="{y(t):.1f}" y2="{y(t):.1f}" style="stroke:{AXIS if t == 0 else GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end" class="tick">{fmt(t)}</text>')
    n = len(labels)
    band = pw / n
    bw = min(24.0, band * 0.6)
    step = max(1, math.ceil(n / 8))
    for i, (lab, v) in enumerate(zip(labels, vals)):
        cx = left + band * (i + 0.5)
        if _labelled(i, n, step):
            parts.append(f'<text x="{cx:.1f}" y="{h - 6}" text-anchor="middle" class="tick">{escape(lab)}</text>')
        y0, y1 = sorted((y(0), y(v)))
        parts.append(_bar(cx - bw / 2, y0, bw, max(y1 - y0, 0.5), color, True, up=v >= 0))
        if i == n - 1 or v == max(vals):
            ty = y(v) - 6 if v >= 0 else y(v) + 14
            parts.append(f'<text x="{cx:.1f}" y="{ty:.1f}" text-anchor="middle" class="end">{fmt(v)}</text>')
        parts.append(f'<rect class="hit bar" data-tip="{_tip(lab, [[label, fmt(v) if pct else full_money(v), color]])}" '
                     f'x="{left + band * i:.1f}" y="{top}" width="{band:.1f}" height="{ph}" fill="transparent" tabindex="0"/>')
    return _frame("".join(parts), w, h, label)


def _bar(x: float, y: float, w: float, h: float, color: str, round_end: bool, up: bool) -> str:
    """A column with a 4px rounded data end and a square baseline end."""
    r = min(4.0, h / 2, w / 2) if round_end else 0
    if r <= 0:
        return f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" style="fill:{color}"/>'
    if up:
        d = (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} H{x + w - r:.1f} "
             f"Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z")
    else:
        d = (f"M{x:.1f},{y:.1f} V{y + h - r:.1f} Q{x:.1f},{y + h:.1f} {x + r:.1f},{y + h:.1f} H{x + w - r:.1f} "
             f"Q{x + w:.1f},{y + h:.1f} {x + w:.1f},{y + h - r:.1f} V{y:.1f} Z")
    return f'<path d="{d}" style="fill:{color}"/>'


def fold(parts: list[tuple[str, object]], max_parts: int = 8) -> list[tuple[str, object, str]]:
    """(name, value, color) for each part above zero, in order; past max_parts the smallest fold into Other."""
    items = [(name, v) for name, v in parts if v and v > 0]
    other = 0
    if len(items) > max_parts:
        keep = {name for name, _ in sorted(items, key=lambda c: -c[1])[: max_parts - 1]}
        other = sum(v for name, v in items if name not in keep)
        items = [(name, v) for name, v in items if name in keep]
    colored = [(name, v, SERIES[i]) for i, (name, v) in enumerate(items)]
    return colored + ([("Other", other, OTHER)] if other else [])


def segmented_bar(parts: list[tuple[str, object]], label: str, max_parts: int = 8, legend: bool = True) -> Markup:
    """One whole split into parts: a tall 28px bar with shares printed inside, plus a legend.

    Parts keep their order (color follows the entity); past max_parts the smallest fold into Other.
    """
    colored = [(name, float(v), color) for name, v, color in fold(parts, max_parts)]
    if not colored:
        return Markup('<p class="muted">Nothing to show yet.</p>')
    total = sum(v for _, v, _ in colored)
    blocks, legend_items = [], []
    for name, v, color in colored:
        share = v / total
        ink = INSIDE_INK.get(color, "#ffffff")
        text = f"{share * 100:.0f}%"
        tip = _tip(name, [[f"{share * 100:.1f}% of total", full_money(v), color]])
        blocks.append(
            f'<div class="seg hit" tabindex="0" data-tip="{tip}" style="flex:{share:.6f};background:{color};color:{ink}" '
            f'aria-label="{escape(name)}: {full_money(v)}, {share * 100:.1f}%">'
            f'<span>{text if share >= 0.07 else ""}</span></div>')
        legend_items.append((name, color, "box"))
    keys = _legend(legend_items) if legend else ""
    return Markup(f'<figure class="chart">{keys}<div class="segbar" role="img" aria-label="{escape(label)}">'
                  f'{"".join(blocks)}</div><div class="tip" hidden></div></figure>')
