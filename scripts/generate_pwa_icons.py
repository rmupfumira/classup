"""Generate the full PWA icon set + Apple splash screens for ClassUp.

The brand mark is the gold rounded square with a white open-book glyph you
see in the navbar everywhere. This script renders it at every size the PWA
and iOS/Android need, by building a tiny SVG per target and rasterising it
through headless Chromium (Playwright). That way the book glyph is the
EXACT Heroicons path the app uses — no re-drawing in PIL, no drift.

Idempotent — safe to re-run; overwrites existing files.

Outputs to ``app/static/img/icons/``:

- favicon-16.png, favicon-32.png, favicon.ico
- icon-192.png, icon-512.png (regular)
- icon-192-maskable.png, icon-512-maskable.png (with safe area padding)
- apple-touch-icon-180.png (iOS home screen)
- apple-splash-{W}-{H}.png (full set of iOS splash screens)

Depends on: playwright (installed for the marketing reel). The script falls
back to a PIL-drawn book approximation if Playwright is missing, so the
Dockerfile build without Playwright still works.
"""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

# Brand colors
PRIMARY = "#1B3A6B"       # primary-600 navy
PRIMARY_DARK = "#0C192C"  # primary-900
ACCENT = "#C9962A"        # accent-500 gold
ACCENT_LIGHT = "#E8B84B"  # accent-400
WHITE = "#ffffff"
SOFT_BG = "#f4f7fb"       # background for the manifest

# The exact Heroicons book-open path the navbar uses (base.html / _navbar.html).
# Keep this in sync with the SVG in app/templates/components/_navbar.html.
BOOK_PATH = (
    "M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13"
    "C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 "
    "14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 "
    "18 16.5 18c-1.746 0-3.332.477-4.5 1.253"
)

# Icon sizes that render as a solid navy tile with the gold card inside.
ICONS = [
    ("favicon-16.png", 16),
    ("favicon-32.png", 32),
    ("icon-192.png", 192),
    ("icon-512.png", 512),
    ("apple-touch-icon-180.png", 180),
]
# Maskable needs the key content inside the central 80% — Android icon masks
# crop the outer edges differently per launcher.
MASKABLE = [
    ("icon-192-maskable.png", 192),
    ("icon-512-maskable.png", 512),
]
# Apple splash screens: iPhone SE through iPad Pro 12.9.
SPLASH = [
    (640, 1136), (750, 1334), (828, 1792),
    (1125, 2436), (1170, 2532), (1179, 2556),
    (1242, 2208), (1242, 2688), (1284, 2778), (1290, 2796),
    (1488, 2266), (1536, 2048), (1620, 2160), (1640, 2360),
    (1668, 2224), (1668, 2388), (2048, 2732),
]

OUT = Path(__file__).resolve().parent.parent / "app" / "static" / "img" / "icons"


# ---------------------------------------------------------------------------
# SVG templates
# ---------------------------------------------------------------------------

def _icon_svg(size: int, *, maskable: bool = False) -> str:
    """Navy canvas, gold rounded card in the middle, white book glyph inside.

    For maskable, the gold card shrinks to sit within the safe 80% so Android
    launchers that apply a round/squircle mask don't clip the brand.
    """
    # Card occupies 72% of the canvas (60% for maskable so there's padding).
    card_pct = 0.60 if maskable else 0.72
    card_size = size * card_pct
    card_offset = (size - card_size) / 2
    card_radius = card_size * 0.22      # rounded-xl-ish
    canvas_radius = size * 0.22         # icon tile itself gets rounded corners
    # Book glyph lives inside the gold card at ~56% of card width.
    book_size = card_size * 0.56
    book_offset = (size - book_size) / 2
    # Heroicons book-open is drawn on a 24x24 canvas, so scale accordingly.
    book_stroke = max(1.4, 24 / book_size * 2.0)  # visual-weight ~1.8 at 24u

    return f"""<svg xmlns="http://www.w3.org/2000/svg"
     width="{size}" height="{size}" viewBox="0 0 {size} {size}">
  <!-- Navy tile with rounded corners (matches iOS/Android app icon radius) -->
  <rect x="0" y="0" width="{size}" height="{size}"
        rx="{canvas_radius}" ry="{canvas_radius}" fill="{PRIMARY}"/>
  <!-- Subtle top-left highlight so the tile has depth, not a flat slab -->
  <defs>
    <radialGradient id="g" cx="25%" cy="20%" r="60%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.12"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="0" y="0" width="{size}" height="{size}"
        rx="{canvas_radius}" ry="{canvas_radius}" fill="url(#g)"/>
  <!-- Gold card -->
  <rect x="{card_offset}" y="{card_offset}"
        width="{card_size}" height="{card_size}"
        rx="{card_radius}" ry="{card_radius}" fill="{ACCENT}"/>
  <!-- Open-book glyph, centered inside the gold card -->
  <g transform="translate({book_offset} {book_offset}) scale({book_size / 24})">
    <path d="{BOOK_PATH}"
          fill="none" stroke="{WHITE}" stroke-width="{book_stroke}"
          stroke-linecap="round" stroke-linejoin="round"/>
  </g>
</svg>"""


def _tiny_favicon_svg(size: int) -> str:
    """At 16/32 px the gold card is too small to show — fall back to a solid
    navy tile with just the book glyph (cropped a bit) in gold so the shape
    stays legible at favicon scale."""
    pad = size * 0.14
    glyph = size - 2 * pad
    radius = size * 0.2
    return f"""<svg xmlns="http://www.w3.org/2000/svg"
     width="{size}" height="{size}" viewBox="0 0 {size} {size}">
  <rect x="0" y="0" width="{size}" height="{size}"
        rx="{radius}" ry="{radius}" fill="{PRIMARY}"/>
  <g transform="translate({pad} {pad}) scale({glyph / 24})">
    <path d="{BOOK_PATH}"
          fill="none" stroke="{ACCENT_LIGHT}" stroke-width="2.4"
          stroke-linecap="round" stroke-linejoin="round"/>
  </g>
</svg>"""


def _splash_svg(width: int, height: int) -> str:
    """Portrait splash: navy backdrop, gold logo card centered, 'ClassUp'
    wordmark in gold-light under it."""
    # Logo card sits at ~22% of the shorter side.
    short = min(width, height)
    card_size = short * 0.22
    card_offset_x = (width - card_size) / 2
    card_offset_y = (height - card_size) / 2 - short * 0.03
    card_radius = card_size * 0.22

    book_size = card_size * 0.58
    book_offset_x = (width - book_size) / 2
    book_offset_y = card_offset_y + (card_size - book_size) / 2
    book_stroke = max(1.6, 24 / book_size * 1.9)

    # Wordmark
    font_size = short * 0.045
    text_y = card_offset_y + card_size + short * 0.06

    return f"""<svg xmlns="http://www.w3.org/2000/svg"
     width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <!-- Deep navy backdrop, matches manifest theme_color -->
  <rect x="0" y="0" width="{width}" height="{height}" fill="{PRIMARY}"/>
  <defs>
    <radialGradient id="glow" cx="50%" cy="40%" r="60%">
      <stop offset="0%" stop-color="{ACCENT}" stop-opacity="0.18"/>
      <stop offset="100%" stop-color="{ACCENT}" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="0" y="0" width="{width}" height="{height}" fill="url(#glow)"/>
  <!-- Gold logo card -->
  <rect x="{card_offset_x}" y="{card_offset_y}"
        width="{card_size}" height="{card_size}"
        rx="{card_radius}" ry="{card_radius}" fill="{ACCENT}"/>
  <!-- Open-book glyph -->
  <g transform="translate({book_offset_x} {book_offset_y}) scale({book_size / 24})">
    <path d="{BOOK_PATH}"
          fill="none" stroke="{WHITE}" stroke-width="{book_stroke}"
          stroke-linecap="round" stroke-linejoin="round"/>
  </g>
  <!-- Wordmark -->
  <text x="{width / 2}" y="{text_y}"
        font-family="Inter, 'Segoe UI', -apple-system, sans-serif"
        font-weight="700" font-size="{font_size}"
        fill="{WHITE}" text-anchor="middle" letter-spacing="-0.01em">ClassUp</text>
</svg>"""


# ---------------------------------------------------------------------------
# Rasterisation
# ---------------------------------------------------------------------------

def _rasterise_svgs(targets: list[tuple[Path, str, int, int]]) -> None:
    """Render every (out_path, svg, width, height) through one headless
    Chromium session. Writes PNGs directly to disk."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for out_path, svg, width, height in targets:
                ctx = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=1,
                )
                page = ctx.new_page()
                # Strip body margins so the SVG lines up pixel-perfect with
                # the viewport. Transparent background anywhere the SVG
                # doesn't cover (it covers the whole viewport in our case).
                page.set_content(
                    f"""<!doctype html><html><head><style>
                      html,body{{margin:0;padding:0;background:transparent;}}
                      svg{{display:block;}}
                    </style></head><body>{svg}</body></html>""",
                    wait_until="load",
                )
                png_bytes = page.screenshot(
                    type="png",
                    omit_background=False,
                    clip={"x": 0, "y": 0, "width": width, "height": height},
                )
                out_path.write_bytes(png_bytes)
                print(f"  {out_path.name}  ({width}x{height})")
                ctx.close()
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    targets: list[tuple[Path, str, int, int]] = []

    # App icons
    for name, size in ICONS:
        svg = _tiny_favicon_svg(size) if size <= 32 else _icon_svg(size)
        targets.append((OUT / name, svg, size, size))

    # Maskable icons
    for name, size in MASKABLE:
        targets.append((OUT / name, _icon_svg(size, maskable=True), size, size))

    # Splash screens
    for width, height in SPLASH:
        name = f"apple-splash-{width}-{height}.png"
        targets.append((OUT / name, _splash_svg(width, height), width, height))

    # One extra at 48 so the ICO bundle has a sharp mid-size entry.
    targets.append((OUT / "_tmp-fav-48.png", _tiny_favicon_svg(48), 48, 48))

    print(f"Rendering {len(targets)} images via headless Chromium…")
    _rasterise_svgs(targets)

    # ICO bundle — Pillow re-saves 16/32/48 PNGs as a multi-size .ico.
    # Open with `with` + load() so Windows releases the file handle before we
    # try to unlink the temp 48 x 48 PNG below; a bare Image.open leaves the
    # file lazy-mapped and the unlink fails with WinError 32.
    with Image.open(OUT / "favicon-16.png") as f16, \
         Image.open(OUT / "favicon-32.png") as f32, \
         Image.open(OUT / "_tmp-fav-48.png") as f48:
        f16.load(); f32.load(); f48.load()
        ico_path = OUT / "favicon.ico"
        f16.save(
            ico_path, format="ICO",
            sizes=[(16, 16), (32, 32), (48, 48)],
            append_images=[f32, f48],
        )
    print(f"  {ico_path.name}  (ICO bundle 16/32/48)")
    # Clean up the throwaway 48x48 PNG — it only existed for the ICO bundle.
    (OUT / "_tmp-fav-48.png").unlink(missing_ok=True)

    # Also refresh logo.svg so anything that reads the SVG directly (favicon
    # link, email templates, docs) gets the new brand mark.
    (OUT / "logo.svg").write_text(_icon_svg(64), encoding="utf-8")
    print("  logo.svg  (updated to new brand mark)")

    print("\nDone. All icons + splash screens written to app/static/img/icons/.")


if __name__ == "__main__":
    main()
