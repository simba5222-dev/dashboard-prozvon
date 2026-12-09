"""Простые SVG-графики для страниц дашборда (без внешних библиотек): кривые по нескольким рядам и столбцы."""
from __future__ import annotations

from html import escape

PALETTE = ["#0f6b78", "#d9822b", "#7b5ea7", "#c0392b", "#3a8f4b", "#6c7a89", "#b8860b", "#2a6fdb"]


def _fmt(v: float, unit: str = "") -> str:
    s = f"{v:,.0f}".replace(",", " ")
    return f"{s} {unit}".strip()


def multi_line(series: list[tuple[str, list[float]]], labels: list[str], unit: str = "", partial_last: bool = True,
               height: int = 220, width: int = 720) -> str:
    """Несколько кривых на одной оси. Последняя точка — идущий период: пунктир и пустой кружок."""
    W, H, L, R, T, B = width, height, 42, 12, 14, 26
    n = len(labels)
    mx = max([v for _, vals in series for v in vals] + [1])
    step = (W - L - R) / max(n - 1, 1)
    xy = lambda i, v: (L + i * step, T + (H - T - B) * (1 - v / mx))  # noqa: E731
    out = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" preserveAspectRatio="xMidYMid meet" style="display:block">']
    for k in range(5):
        v = mx * k / 4
        y = T + (H - T - B) * (1 - k / 4)
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}" stroke="var(--line-2,#e3e8ea)"/>'
                   f'<text x="{L - 6}" y="{y + 3:.1f}" text-anchor="end" font-size="10" fill="var(--ink-3,#778)">{escape(_fmt(v))}</text>')
    every = 1 if n <= 10 else 2
    for i, lab in enumerate(labels):
        if i % every == 0 or i == n - 1:
            out.append(f'<text x="{L + i * step:.1f}" y="{H - 8}" text-anchor="middle" font-size="10" fill="var(--ink-3,#778)">{escape(lab)}</text>')
    for si, (name, vals) in enumerate(series):
        col = PALETTE[si % len(PALETTE)]
        pts = [xy(i, v) for i, v in enumerate(vals)]
        solid = pts[:-1] if partial_last and len(pts) > 2 else pts
        out.append(f'<polyline points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in solid)}" fill="none" stroke="{col}" stroke-width="2" stroke-linejoin="round"><title>{escape(name)}</title></polyline>')
        if partial_last and len(pts) > 2:
            (x0, y0), (x1, y1) = pts[-2], pts[-1]
            out.append(f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" stroke="{col}" stroke-width="2" stroke-dasharray="4 3"/>')
        for i, (x, y) in enumerate(pts):
            last = partial_last and i == len(pts) - 1
            fill = "var(--surface,#fff)" if last else col
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{3.6 if last else 2.6}" fill="{fill}" stroke="{col}" stroke-width="1.6"><title>{escape(name)}, {escape(labels[i])}: {escape(_fmt(vals[i], unit))}</title></circle>')
    out.append("</svg>")
    legend = "".join(f'<span style="display:inline-flex;align-items:center;gap:5px;margin:0 14px 4px 0;font-size:12px">'
                     f'<i style="width:14px;height:3px;background:{PALETTE[i % len(PALETTE)]};display:inline-block;border-radius:2px"></i>{escape(n_)}</span>'
                     for i, (n_, _) in enumerate(series))
    return f'<div>{"".join(out)}<div style="margin-top:6px">{legend}</div></div>'


def bars(items: list[tuple[str, float]], unit: str = "", height: int = 200, color: str | None = None,
         last_partial: bool = False, width: int = 720) -> str:
    """Столбцы с подписями значений; последний можно показать штриховкой (месяц ещё идёт)."""
    W, H, L, R, T, B = width, height, 12, 12, 20, 26
    n = len(items)
    mx = max([v for _, v in items] + [1])
    slot = (W - L - R) / max(n, 1)
    bw = slot * 0.62
    col = color or PALETTE[0]
    out = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" preserveAspectRatio="xMidYMid meet" style="display:block">',
           f'<line x1="{L}" x2="{W - R}" y1="{H - B}" y2="{H - B}" stroke="var(--line-2,#e3e8ea)"/>']
    for i, (lab, v) in enumerate(items):
        h = (H - T - B) * v / mx
        x = L + i * slot + (slot - bw) / 2
        y = H - B - h
        partial = last_partial and i == n - 1
        out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{max(h, 0.5):.1f}" rx="3" fill="{col}" opacity="{0.45 if partial else 0.9}"'
                   f'{" stroke=%s stroke-dasharray=%s" % (chr(34) + col + chr(34), chr(34) + "4 3" + chr(34)) if partial else ""}><title>{escape(lab)}: {escape(_fmt(v, unit))}</title></rect>')
        out.append(f'<text x="{x + bw / 2:.1f}" y="{y - 5:.1f}" text-anchor="middle" font-size="10" font-weight="600" fill="var(--ink,#123)">{escape(_fmt(v))}</text>')
        out.append(f'<text x="{x + bw / 2:.1f}" y="{H - 8}" text-anchor="middle" font-size="10" fill="var(--ink-3,#778)">{escape(lab)}</text>')
    out.append("</svg>")
    return "".join(out)


def hbars_grouped(rows: list[tuple[str, list[float]]], names: list[str], height_per: int = 46) -> str:
    """Горизонтальные столбцы: на каждую строку (канал) по одному столбцу на показатель воронки."""
    W, L, R, T = 720, 150, 50, 6
    gh = 11
    rh = height_per
    H = T + rh * len(rows) + 8
    mx = max([v for _, vs in rows for v in vs] + [1])
    out = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" preserveAspectRatio="xMidYMid meet" style="display:block">']
    for ri, (lab, vals) in enumerate(rows):
        y0 = T + ri * rh
        out.append(f'<text x="{L - 8}" y="{y0 + rh / 2 + 3:.1f}" text-anchor="end" font-size="12" fill="var(--ink,#123)">{escape(lab)}</text>')
        for vi, v in enumerate(vals):
            w = (W - L - R) * v / mx
            y = y0 + 4 + vi * (gh + 2)
            out.append(f'<rect x="{L}" y="{y}" width="{max(w, 0.5):.1f}" height="{gh}" rx="2" fill="{PALETTE[vi % len(PALETTE)]}"><title>{escape(lab)} · {escape(names[vi])}: {_fmt(v)}</title></rect>'
                       f'<text x="{L + w + 5:.1f}" y="{y + 9}" font-size="10" fill="var(--ink-3,#778)">{_fmt(v)}</text>')
    out.append("</svg>")
    legend = "".join(f'<span style="display:inline-flex;align-items:center;gap:5px;margin:0 14px 4px 0;font-size:12px">'
                     f'<i style="width:12px;height:9px;background:{PALETTE[i % len(PALETTE)]};display:inline-block;border-radius:2px"></i>{escape(n_)}</span>'
                     for i, n_ in enumerate(names))
    return f'<div>{"".join(out)}<div style="margin-top:6px">{legend}</div></div>'
