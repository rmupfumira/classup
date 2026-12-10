"""Draw the iOS app icon (1024, full bleed - iOS rounds the corners) and
the launch image (2732 square, navy) from the logo.svg geometry, the
same mark the Android launcher icon uses. Run from mobile/:
    python scripts/ios_assets.py
"""
import math
from pathlib import Path

from PIL import Image, ImageDraw

NAVY, GOLD, WHITE = (27, 58, 107), (201, 169, 42), (255, 255, 255)
OUT = Path(__file__).resolve().parent.parent / "ios/App/App/Assets.xcassets"


def mark(draw, ox, oy, s):
    """logo.svg (viewBox 40) drawn at offset (ox, oy), scale s."""
    p = lambda x, y: (ox + x * s, oy + y * s)
    # Gold "C": arc r=11 from (25,11) round the left to (25,29).
    cx, cy, r, w = 25 - math.sqrt(121 - 81), 20, 11, 3.5
    a = math.degrees(math.atan2(9, 25 - cx))
    # PIL strokes inward from the box: grow it by half a stroke so the
    # stroke is centred on r, like SVG.
    box = [p(cx - r - w / 2, cy - r - w / 2), p(cx + r + w / 2, cy + r + w / 2)]
    draw.arc(box, a, 360 - a, fill=GOLD, width=round(w * s))
    for y in (11, 29):
        x0, y0 = p(25, y)
        # Round caps sit on the stroke centre line.
        draw.ellipse([x0 - w * s / 2, y0 - w * s / 2, x0 + w * s / 2, y0 + w * s / 2], fill=GOLD)
    # White arrow: (25,25)->(25,15), and the head to (21,19) / (29,19).
    lw = 2.5
    pts = [(25, 25), (25, 15), (21, 19), (25, 15), (29, 19)]
    for a1, b1 in [((25, 25), (25, 15)), ((25, 15), (21, 19)), ((25, 15), (29, 19))]:
        draw.line([p(*a1), p(*b1)], fill=WHITE, width=round(lw * s))
    for x, y in set(pts):
        x0, y0 = p(x, y)
        draw.ellipse([x0 - lw * s / 2, y0 - lw * s / 2, x0 + lw * s / 2, y0 + lw * s / 2], fill=WHITE)


def render(size, glyph, ss=4):
    big = size * ss
    img = Image.new("RGB", (big, big), NAVY)
    s = glyph * ss / 40
    mark(ImageDraw.Draw(img), (big - 40 * s) / 2, (big - 40 * s) / 2, s)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    render(1024, 820).save(OUT / "AppIcon.appiconset/AppIcon-512@2x.png")
    splash = render(2732, 420, ss=1)
    for name in ("splash-2732x2732.png", "splash-2732x2732-1.png", "splash-2732x2732-2.png"):
        splash.save(OUT / "Splash.imageset" / name)
    print("iOS icon + splash written")
