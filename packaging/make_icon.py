# -*- coding: utf-8 -*-
"""Generate assets/winftpx.ico from code (no binary asset in the repo).

Why a script instead of a checked-in .ico: the GitHub snapshot push
rejects non-UTF-8 files, so a binary .ico cannot be pushed with the
normal flow. This script draws the icon deterministically with Pillow
and is run by build-exe.bat and the GitHub Actions workflow before
the Nuitka / PyInstaller step. The generated .ico is also shipped as
a standalone file on Drive for convenience.

Design: deep-blue rounded square, white bold "W", small up/down
transfer chevrons underneath. Sizes 16/32/48/64/128/256 in one .ico.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    print("需要 Pillow：pip install Pillow", file=sys.stderr)
    raise SystemExit(1)

HERE = Path(__file__).resolve().parent.parent
OUT = HERE / "assets" / "winftpx.ico"
SIZES = [16, 32, 48, 64, 128, 256]
BLUE = (29, 78, 216, 255)      # #1D4ED8
BLUE_DARK = (30, 58, 138, 255)  # #1E3A8A
WHITE = (255, 255, 255, 255)


def _bold_font(size: int) -> ImageFont.FreeTypeFont:
    candidates = [
        # Windows (CI runner / user machines)
        r"C:\Windows\Fonts\arialbd.ttf",
        # Linux
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def draw(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = max(1, size // 32)
    d.rounded_rectangle([pad, pad, size - pad, size - pad],
                        radius=size // 6, fill=BLUE)
    # Subtle bottom shade for depth.
    d.rounded_rectangle([pad, size - size // 3, size - pad, size - pad],
                        radius=size // 6, fill=BLUE_DARK)
    d.rounded_rectangle([pad, pad, size - pad, size - size // 3],
                        radius=size // 6, fill=BLUE)
    # White bold "W", centred in the upper ~2/3.
    font = _bold_font(int(size * 0.52))
    d.text((size / 2, size * 0.34), "W", font=font, fill=WHITE,
           anchor="mm")
    # Up/down transfer chevrons underneath.
    cx, cy = size / 2, size * 0.76
    w, h = size * 0.16, size * 0.075
    gap = size * 0.02
    d.polygon([(cx - w, cy - gap), (cx + w, cy - gap), (cx, cy - gap - h)],
              fill=WHITE)
    d.polygon([(cx - w, cy + gap), (cx + w, cy + gap), (cx, cy + gap + h)],
              fill=WHITE)
    return img


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    images = [draw(s) for s in SIZES]
    largest = images[-1]
    largest.save(OUT, format="ICO", sizes=[(s, s) for s in SIZES])
    print(f"已生成 {OUT} ({OUT.stat().st_size} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
