"""
The app mark, matching the web dashboard's sidebar logo: the white Apex "A"
(assets/ApexLogo.png, the same file the dashboard serves) on a rounded tile with
the dashboard's red gradient (#e63946 -> #ff5a5f, to the bottom-right) and its
soft red glow.

Pillow only (already bundled for the OCR), drawn once at startup. Run this file
to regenerate assets/app.ico, the exe icon used by apextracker.spec:

    python brand.py
"""

import os
import sys

from PIL import Image, ImageDraw, ImageFilter

APEX = "#e63946"        # web --color-apex
APEX_2 = "#ff5a5f"      # web --color-apex-2
GLOW = (230, 57, 70)    # web --color-apex-glow (at 0.35 alpha)
GLOW_ALPHA = 0.35

RADIUS = 12 / 36        # Tailwind rounded-xl on the 36 px tile
MARK = 22 / 36          # the 22 px logo inside it

ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def _base_dir():
    # Frozen (PyInstaller): data files sit under sys._MEIPASS (the _internal folder).
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


LOGO_PATH = os.path.join(_base_dir(), "assets", "ApexLogo.png")
ICO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "app.ico")

_logo_alpha = None


def _logo():
    """The logo's alpha channel (the mark's shape), or None if the file is missing."""
    global _logo_alpha
    if _logo_alpha is None:
        try:
            im = Image.open(LOGO_PATH).convert("RGBA")
            _logo_alpha = im.getchannel("A").crop(im.getbbox())
        except (OSError, ValueError):
            _logo_alpha = False
    return _logo_alpha or None


def _hex(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def tile(size):
    """The mark on its gradient tile, size x size RGBA (transparent corners)."""
    ss = 4
    s = size * ss
    # 2x2 bilinear upscale = a clean top-left -> bottom-right linear gradient.
    a, b = _hex(APEX), _hex(APEX_2)
    mid = tuple((x + y) // 2 for x, y in zip(a, b))
    seed = Image.new("RGB", (2, 2))
    seed.putdata([a, mid, mid, b])
    grad = seed.resize((s, s), Image.BILINEAR)

    out = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s - 1, s - 1), round(s * RADIUS), fill=255)
    out.paste(grad, (0, 0), mask)

    logo = _logo()
    if logo is not None:
        # Tiny icons (title bar / taskbar) get a slightly bigger mark to stay legible.
        box = round(s * (0.70 if size <= 24 else 0.66 if size <= 32 else MARK))
        lw, lh = logo.size
        k = box / max(lw, lh)
        shape = logo.resize((max(1, round(lw * k)), max(1, round(lh * k))), Image.LANCZOS)
        white = Image.new("RGBA", shape.size, (255, 255, 255, 255))
        out.paste(white, ((s - shape.width) // 2, (s - shape.height) // 2), shape)
    return out.resize((size, size), Image.LANCZOS)


def header_image(size, bg):
    """The tile with the dashboard's glow (Tailwind shadow-lg in the glow colour),
    flattened onto *bg*. Returns (RGB image, margin) - the tile starts *margin* px
    in from the left/top so callers can line it up."""
    m = max(6, round(size * 0.32))
    w, h = size + 2 * m, size + 2 * m
    canvas = Image.new("RGB", (w, h), bg)
    shadow = Image.new("L", (w, h), 0)
    spread = round(size * 0.08)
    drop = round(size * 0.22)
    ImageDraw.Draw(shadow).rounded_rectangle(
        (m + spread, m + spread + drop, m + size - spread, m + size - spread + drop),
        round(size * RADIUS), fill=round(255 * GLOW_ALPHA))
    shadow = shadow.filter(ImageFilter.GaussianBlur(size * 0.2))
    canvas.paste(Image.new("RGB", (w, h), GLOW), (0, 0), shadow)
    t = tile(size)
    canvas.paste(t, (m, m), t)
    return canvas, m


def write_ico(path=ICO_PATH):
    """Multi-size .ico, each size drawn natively (not scaled from 256)."""
    frames = [tile(n) for n in ICO_SIZES]
    frames[-1].save(path, format="ICO", sizes=[(n, n) for n in ICO_SIZES],
                    append_images=frames[:-1])
    return path


if __name__ == "__main__":
    print("wrote", write_ico())
