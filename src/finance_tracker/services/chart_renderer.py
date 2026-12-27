"""Retina PNG chart renderer for TFSA & FHSA asset history inside emails."""

from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from finance_tracker.money import format_cad
from finance_tracker.services.categorization import category_tone
from finance_tracker.services.investments import RegisteredPortfolioReport
from finance_tracker.services.reporting import CategoryBreakdownItem


def _load_font(size: int) -> Any:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _format_axis_dollars(cents: int) -> str:
    dollars = Decimal(cents) / Decimal(100)
    if abs(dollars) >= Decimal(1_000_000):
        return f"${dollars / Decimal(1_000_000):.1f}M"
    if abs(dollars) >= Decimal(1_000):
        return f"${dollars / Decimal(1_000):.1f}k"
    return f"${dollars:,.0f}"


def render_tfsa_fhsa_chart_png(
    portfolio: RegisteredPortfolioReport,
    highlight_start: dt.date,
    highlight_end: dt.date,
) -> bytes:
    """Render a crisp 2x supersampled Wealthsimple-styled PNG chart of TFSA + FHSA assets."""
    # Draw at 1680x840 and downsample to 1120x560 for sharp Retina email rendering.
    width, height = 1680, 840
    pad_left, pad_right, pad_top, pad_bottom = 148, 56, 152, 86

    img = Image.new("RGBA", (width, height), "#FFFFFF")
    draw = ImageDraw.Draw(img, "RGBA")

    font_title = _load_font(28)
    font_legend = _load_font(24)
    font_axis = _load_font(22)
    font_caption = _load_font(20)

    history = portfolio.history
    if not history:
        draw.text(
            (pad_left, height // 2), "No portfolio history yet", fill="#6E6B65", font=font_axis
        )
        final_empty = img.convert("RGB").resize((1120, 560), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        final_empty.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    n = len(history)
    spans_years = history[0].date.year != history[-1].date.year

    all_vals = [v for p in history for v in (p.total_cents, p.tfsa_cents, p.fhsa_cents)]
    max_val = max(all_vals)
    min_val = min(0, min(all_vals))
    if max_val == min_val:
        max_val = min_val + 100_00
    raw_span = max_val - min_val
    y_max = int(max_val + raw_span * 0.12)
    y_min = int(min_val - (raw_span * 0.08 if min_val < 0 else 0))
    y_span = max(y_max - y_min, 1)

    def x_for(idx: int) -> float:
        if n <= 1:
            return float(pad_left + plot_w / 2)
        return pad_left + (idx / (n - 1)) * plot_w

    def y_for(cents: int) -> float:
        ratio = (cents - y_min) / y_span
        return pad_top + plot_h * (1.0 - ratio)

    # Report period highlight band (clamped cleanly inside plot & away from edges)
    hl_indices = [i for i, p in enumerate(history) if highlight_start <= p.date <= highlight_end]
    if hl_indices:
        x0 = max(x_for(hl_indices[0]), float(pad_left))
        x1 = min(x_for(hl_indices[-1]), float(width - pad_right))
        if x1 - x0 < 10:
            center = (x0 + x1) / 2
            x0 = max(float(pad_left), center - 5)
            x1 = min(float(width - pad_right), center + 5)
        draw.rectangle([x0, pad_top, x1, pad_top + plot_h], fill=(244, 242, 237, 255))
        draw.line([(x0, pad_top), (x0, pad_top + plot_h)], fill="#DDD9D0", width=2)
        draw.line([(x1, pad_top), (x1, pad_top + plot_h)], fill="#DDD9D0", width=2)
        caption = "Report period"
        cb = draw.textbbox((0, 0), caption, font=font_caption)
        cw = cb[2] - cb[0]
        label_x = min(max(x0, float(pad_left)), float(width - pad_right - cw))
        draw.text((label_x, pad_top - 30), caption, fill="#6E6B65", font=font_caption)

    # Horizontal gridlines & Y-axis labels (4 steps)
    steps = 4
    for step in range(steps + 1):
        val = int(y_min + (y_span * step / steps))
        y = y_for(val)
        draw.line([(pad_left, y), (width - pad_right, y)], fill="#F0EDE6", width=2)
        label = _format_axis_dollars(val)
        bbox = draw.textbbox((0, 0), label, font=font_axis)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.text((pad_left - tw - 18, y - th / 2 - 2), label, fill="#6E6B65", font=font_axis)

    # X-axis date labels (include year when spanning multiple calendar years)
    date_fmt = "%b %d '%y" if spans_years else "%b %d"
    tick_indices = (
        [0] if n == 1 else [round(k * (n - 1) / (min(5, n) - 1)) for k in range(min(5, n))]
    )
    for idx in tick_indices:
        d_label = history[idx].date.strftime(date_fmt)
        x = x_for(idx)
        bbox = draw.textbbox((0, 0), d_label, font=font_axis)
        tw = bbox[2] - bbox[0]
        draw.text(
            (
                min(max(x - tw / 2, float(pad_left)), float(width - pad_right - tw)),
                pad_top + plot_h + 22,
            ),
            d_label,
            fill="#6E6B65",
            font=font_axis,
        )

    # Build coordinate arrays
    total_pts = [(x_for(i), y_for(p.total_cents)) for i, p in enumerate(history)]
    tfsa_pts = [(x_for(i), y_for(p.tfsa_cents)) for i, p in enumerate(history)]
    fhsa_pts = [(x_for(i), y_for(p.fhsa_cents)) for i, p in enumerate(history)]

    baseline_y = y_for(0) if y_min <= 0 <= y_max else float(pad_top + plot_h)
    if len(total_pts) >= 2:
        area_pts = [
            (total_pts[0][0], baseline_y),
            *total_pts,
            (total_pts[-1][0], baseline_y),
        ]
        draw.polygon(area_pts, fill=(50, 48, 47, 18))

    has_tfsa = any(p.tfsa_cents != 0 for p in history)
    has_fhsa = any(p.fhsa_cents != 0 for p in history)

    if len(tfsa_pts) >= 2 and has_tfsa:
        draw.line(tfsa_pts, fill="#1F9D68", width=4, joint="curve")
    if len(fhsa_pts) >= 2 and has_fhsa:
        draw.line(fhsa_pts, fill="#5561D6", width=4, joint="curve")
    if len(total_pts) >= 2:
        draw.line(total_pts, fill="#32302F", width=5, joint="curve")

    # End marker dot on Total line
    last_x, last_y = total_pts[-1]
    draw.ellipse(
        [last_x - 8, last_y - 8, last_x + 8, last_y + 8],
        fill="#32302F",
        outline="#FFFFFF",
        width=3,
    )

    # Title & clean top legend
    draw.text((pad_left, 26), "TFSA & FHSA Asset History", fill="#1F1E1D", font=font_title)

    latest = history[-1]
    legend_items: list[tuple[str, str]] = [
        ("#32302F", f"Total {format_cad(latest.total_cents)}"),
    ]
    if has_tfsa:
        legend_items.append(("#1F9D68", f"TFSA {format_cad(latest.tfsa_cents)}"))
    if has_fhsa:
        legend_items.append(("#5561D6", f"FHSA {format_cad(latest.fhsa_cents)}"))

    lx = float(pad_left)
    ly = 72
    for color, text in legend_items:
        bbox = draw.textbbox((0, 0), text, font=font_legend)
        item_w = (bbox[2] - bbox[0]) + 56
        if lx > pad_left and lx + item_w > width - pad_right:
            lx = float(pad_left)
            ly += 30
        draw.ellipse([lx, ly + 5, lx + 14, ly + 19], fill=color)
        draw.text((lx + 22, ly), text, fill="#6E6B65", font=font_legend)
        lx += item_w

    final = img.convert("RGB").resize((1120, 560), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


_TONE_HEX: dict[str, str] = {
    "emerald": "#1F9D68",
    "amber": "#D98A12",
    "sky": "#1A88C9",
    "indigo": "#5561D6",
    "teal": "#1D9B93",
    "rose": "#D64572",
    "violet": "#7E55D9",
    "purple": "#A543CC",
    "pink": "#D4479B",
    "red": "#D14B3F",
    "cyan": "#189CB2",
    "blue": "#3B73DA",
    "orange": "#DB6F21",
    "mint": "#1BA378",
    "stone": "#8C877E",
}
_MAX_PIE_SLICES = 7


def render_category_pie_png(categories: list[CategoryBreakdownItem]) -> bytes | None:
    """Render a donut chart of positive category spending; None when nothing to show."""
    slices = [(c.label, c.amount_cents, category_tone(c.category)) for c in categories]
    slices = [s for s in slices if s[1] > 0]
    if not slices:
        return None
    slices.sort(key=lambda s: s[1], reverse=True)
    if len(slices) > _MAX_PIE_SLICES:
        rest = sum(s[1] for s in slices[_MAX_PIE_SLICES - 1 :])
        slices = [*slices[: _MAX_PIE_SLICES - 1], ("Other", rest, "stone")]
    total = sum(s[1] for s in slices)

    width, height = 1680, 640
    img = Image.new("RGB", (width, height), "#FFFFFF")
    draw = ImageDraw.Draw(img)
    font_row = _load_font(26)
    font_small = _load_font(22)
    font_total = _load_font(40)

    cx, cy, radius = 340, 320, 250
    box = [cx - radius, cy - radius, cx + radius, cy + radius]
    start = -90.0
    for _label, cents, tone in slices:
        sweep = 360.0 * cents / total
        draw.pieslice(box, start, start + sweep, fill=_TONE_HEX.get(tone, "#8C877E"))
        start += sweep
    if len(slices) > 1:
        start = -90.0
        for _label, cents, _tone in slices:
            draw.pieslice(box, start, start + 0.01, fill="#FFFFFF", outline="#FFFFFF", width=3)
            start += 360.0 * cents / total
    hole = int(radius * 0.62)
    draw.ellipse([cx - hole, cy - hole, cx + hole, cy + hole], fill="#FFFFFF")

    total_label = format_cad(total)
    tb = draw.textbbox((0, 0), total_label, font=font_total)
    draw.text((cx - (tb[2] - tb[0]) / 2, cy - 36), total_label, fill="#1F1E1D", font=font_total)
    sb = draw.textbbox((0, 0), "spent", font=font_small)
    draw.text((cx - (sb[2] - sb[0]) / 2, cy + 20), "spent", fill="#6E6B65", font=font_small)

    legend_x, row_h = 720, 74
    legend_y = max(40, cy - (len(slices) * row_h) // 2)
    for i, (label, cents, tone) in enumerate(slices):
        y = legend_y + i * row_h
        draw.ellipse([legend_x, y + 8, legend_x + 26, y + 34], fill=_TONE_HEX.get(tone, "#8C877E"))
        draw.text((legend_x + 46, y), label, fill="#1F1E1D", font=font_row)
        pct = f"{cents * 100 / total:.1f}%"
        amount = format_cad(cents)
        ab = draw.textbbox((0, 0), amount, font=font_row)
        draw.text((width - 56 - (ab[2] - ab[0]), y), amount, fill="#1F1E1D", font=font_row)
        draw.text((legend_x + 46, y + 32), pct, fill="#6E6B65", font=font_small)

    final = img.resize((1120, 427), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
