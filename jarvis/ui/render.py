"""Orb rendering utilities – generate PNG previews for the three colour palettes.

The orb is a circular glowing element. Each palette defines the colour of the
outer glow and the inner glass body. The function renders a 200 px square PNG
with a transparent background that can be used both for the live orb window and
for preview images shown to the user during the wizard.
"""
from __future__ import annotations

import pathlib

import cairo

# ---------------------------------------------------------------------------
# Palette definitions – same colour scheme that the live orb will use.
# Each entry provides:
#   glow_start_rgba, glow_end_rgba, body_start_rgba, body_end_rgba
# Colours are expressed as (r, g, b, a) with values 0‑1.
# ---------------------------------------------------------------------------
PALETTES = {
    "teal": {
        "glow_start": (0.31, 0.82, 0.77, 0.34),
        "glow_end":   (0.31, 0.82, 0.77, 0.0),
        "body_start": (0.42, 0.95, 0.90, 0.92),
        "body_end":   (0.04, 0.10, 0.18, 0.95),
    },
    "amber": {
        "glow_start": (0.98, 0.78, 0.31, 0.34),
        "glow_end":   (0.98, 0.78, 0.31, 0.0),
        "body_start": (0.99, 0.90, 0.42, 0.92),
        "body_end":   (0.18, 0.10, 0.04, 0.95),
    },
    "mono": {
        "glow_start": (0.6, 0.6, 0.6, 0.34),
        "glow_end":   (0.6, 0.6, 0.6, 0.0),
        "body_start": (0.9, 0.9, 0.9, 0.92),
        "body_end":   (0.2, 0.2, 0.2, 0.95),
    },
    "cyan": {
        "glow_start": (0.00, 0.90, 1.00, 0.38),
        "glow_end":   (0.00, 0.90, 1.00, 0.0),
        "body_start": (0.20, 0.95, 1.00, 0.92),
        "body_end":   (0.00, 0.15, 0.25, 0.95),
    },
}


def _draw_orb(ctx: cairo.Context, size: int, palette: dict) -> None:
    cx, cy = size / 2.0, size / 2.0
    r = min(size, size) / 2.0 - 24.0

    # outer glow
    gs, ge = palette["glow_start"], palette["glow_end"]
    glow = cairo.RadialGradient(cx, cy, r * 0.55, cx, cy, r + 26)
    glow.add_color_stop_rgba(0.0, *gs)
    glow.add_color_stop_rgba(0.55, gs[0], gs[1], gs[2], gs[3] * 0.45)
    glow.add_color_stop_rgba(1.0, ge[0], ge[1], ge[2], 0.0)
    ctx.set_source(glow)
    ctx.arc(cx, cy, r + 26, 0, 2 * 3.1415926535)
    ctx.fill()

    # glass body
    bs, be = palette["body_start"], palette["body_end"]
    ctx.save()
    ctx.arc(cx, cy, r, 0, 2 * 3.1415926535)
    ctx.clip()

    body = cairo.RadialGradient(cx - r * 0.30, cy - r * 0.36, r * 0.08, cx, cy, r * 1.05)
    body.add_color_stop_rgba(
        0.0, min(1.0, bs[0] * 1.15), min(1.0, bs[1] * 1.10), min(1.0, bs[2] * 1.05), bs[3]
    )
    body.add_color_stop_rgba(0.45, *bs)
    body.add_color_stop_rgba(1.0, *be)
    ctx.set_source(body)
    ctx.paint()

    shadow = cairo.RadialGradient(cx, cy + r * 0.50, r * 0.10, cx, cy + r * 0.50, r * 1.05)
    shadow.add_color_stop_rgba(0.0, 0.0, 0.0, 0.0, 0.38)
    shadow.add_color_stop_rgba(0.7, 0.0, 0.0, 0.0, 0.12)
    shadow.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.0)
    ctx.set_source(shadow)
    ctx.paint()

    hx, hy = cx - r * 0.34, cy - r * 0.42
    hl = cairo.RadialGradient(hx, hy, 0.0, hx, hy, r * 0.46)
    hl.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.50)
    hl.add_color_stop_rgba(0.35, 1.0, 1.0, 1.0, 0.16)
    hl.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
    ctx.set_source(hl)
    ctx.arc(hx, hy, r * 0.46, 0, 2 * 3.1415926535)
    ctx.fill()
    ctx.restore()

    rim = palette.get("rim", (1.0, 1.0, 1.0, 0.55))
    ctx.set_line_width(max(1.0, r * 0.018))
    ctx.set_source_rgba(rim[0], rim[1], rim[2], rim[3] * 0.55)
    ctx.arc(cx, cy, r - 0.8, 0, 2 * 3.1415926535)
    ctx.stroke()

    ctx.set_line_width(max(1.2, r * 0.025))
    ctx.set_source_rgba(*rim)
    ctx.arc(cx, cy, r - 1.0, 3.55, 5.55)
    ctx.stroke()


def render_orb(palette_name: str, size: int = 200, output_path: str | pathlib.Path | None = None) -> pathlib.Path:
    """Render a PNG image of the orb for *palette_name*.

    Returns the absolute :class:`pathlib.Path` to the created file. If *output_path*
    is ``None`` the image is written to ``~/.local/share/jarvis-rk-800/assets``
    using the name ``orb_<palette>.png``.
    """
    if palette_name not in PALETTES:
        raise ValueError(f"unknown palette {palette_name!r}; known: {list(PALETTES)}")

    palette = PALETTES[palette_name]
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)

    # clear to transparent (alpha=0)
    ctx.set_operator(cairo.OPERATOR_CLEAR)
    ctx.paint()
    ctx.set_operator(cairo.OPERATOR_OVER)

    _draw_orb(ctx, size, palette)

    if output_path is None:
        base = pathlib.Path.home() / ".local" / "share" / "jarvis-rk-800" / "assets"
        base.mkdir(parents=True, exist_ok=True)
        output_path = base / f"orb_{palette_name}.png"
    else:
        output_path = pathlib.Path(output_path).expanduser()
        output_path.parent.mkdir(parents=True, exist_ok=True)

    surface.write_to_png(str(output_path))
    return pathlib.Path(output_path).resolve()


if __name__ == "__main__":
    # quick test – generate all three previews in the current directory
    for name in PALETTES:
        p = render_orb(name, size=200)
        print(f"generated {p}")
