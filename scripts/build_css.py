#!/usr/bin/env python3
"""Build the prebuilt Tailwind stylesheet (speed plan WP4).

    python scripts/build_css.py            # build minified CSS
    python scripts/build_css.py --watch    # rebuild on template/JS changes

Downloads the pinned Tailwind CSS standalone binary for this OS/CPU into
``.tailwind/`` (gitignored) if it is not there yet, checks its SHA-256,
then builds ``app/static/css/tailwind.input.css`` with
``tailwind.config.js`` into ``app/static/css/tailwind.css`` (gitignored).

No Node.js needed. The Dockerfile runs this same script in a build stage,
so local builds and production builds use the same pinned binary.

When ``app/static/css/tailwind.css`` is missing the app falls back to the
Tailwind CDN automatically (and logs a warning), so running this is only
needed to see the production styling locally.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

TAILWIND_VERSION = "v3.4.17"  # same version cdn.tailwindcss.com serves today

# From the release's sha256sums.txt
# https://github.com/tailwindlabs/tailwindcss/releases/download/v3.4.17/sha256sums.txt
SHA256 = {
    "tailwindcss-linux-arm64": "69b1378b8133192d7d2feb12a116fa12d035594f58db3eff215879e4ad8cf39b",
    "tailwindcss-linux-armv7": "704e7d91afba6e1f630889afd0d7db36b4634e628512cc141d504a5beae28860",
    "tailwindcss-linux-x64": "7d24f7fa191d2193b78cd5f5a42a6093e14409521908529f42d80b11fde1f1d4",
    "tailwindcss-macos-arm64": "a1d0c7985759accca0bf12e51ac1dcbf0f6cf2fffb62e6e0f62d091c477a10a3",
    "tailwindcss-macos-x64": "6cbdad74be776c087ffa5e9a057512c54898f9fe8828d3362212dfe32fc933a3",
    "tailwindcss-windows-arm64.exe": "76f516476784c00f1562160b5758e3d8f0e6c48957efb26b5b50fbdfd76aa382",
    "tailwindcss-windows-x64.exe": "67f1c5e3f5a03406a7bf5badf5ada09b79f3ae78ec43450c15f7e983068da346",
}

ROOT = Path(__file__).resolve().parents[1]
BIN_DIR = ROOT / ".tailwind"
CONFIG = ROOT / "tailwind.config.js"
INPUT = ROOT / "app" / "static" / "css" / "tailwind.input.css"
OUTPUT = ROOT / "app" / "static" / "css" / "tailwind.css"


def binary_name() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        arch = "x64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine.startswith("armv7"):
        arch = "armv7"
    else:
        raise SystemExit(f"Unsupported CPU for the Tailwind standalone binary: {machine}")
    if system == "windows":
        name = f"tailwindcss-windows-{arch}.exe"
    elif system == "darwin":
        name = f"tailwindcss-macos-{arch}"
    elif system == "linux":
        name = f"tailwindcss-linux-{arch}"
    else:
        raise SystemExit(f"Unsupported OS for the Tailwind standalone binary: {system}")
    if name not in SHA256:
        raise SystemExit(f"No pinned checksum for {name}")
    return name


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_binary() -> Path:
    name = binary_name()
    target = BIN_DIR / TAILWIND_VERSION / name
    if target.exists() and _sha256(target) == SHA256[name]:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    url = (
        "https://github.com/tailwindlabs/tailwindcss/releases/download/"
        f"{TAILWIND_VERSION}/{name}"
    )
    print(f"Downloading {url}", flush=True)
    tmp = target.with_suffix(target.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as resp, tmp.open("wb") as out:  # noqa: S310 - pinned https URL
        while chunk := resp.read(1 << 20):
            out.write(chunk)
    digest = _sha256(tmp)
    if digest != SHA256[name]:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"Checksum mismatch for {name}: got {digest}")
    os.replace(tmp, target)
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


def build(watch: bool = False, minify: bool = True) -> int:
    binary = ensure_binary()
    cmd = [str(binary), "-c", str(CONFIG), "-i", str(INPUT), "-o", str(OUTPUT)]
    if minify:
        cmd.append("--minify")
    if watch:
        cmd.append("--watch")
    # Run from the repo root so the relative `content` globs resolve.
    result = subprocess.run(cmd, cwd=str(ROOT))  # noqa: S603 - pinned, checksummed binary
    if result.returncode == 0 and not watch:
        size = OUTPUT.stat().st_size
        print(f"Built {OUTPUT.relative_to(ROOT)} ({size / 1024:.1f} KiB)", flush=True)
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--watch", action="store_true", help="rebuild on changes")
    parser.add_argument("--no-minify", action="store_true", help="readable output")
    args = parser.parse_args()
    return build(watch=args.watch, minify=not args.no_minify)


if __name__ == "__main__":
    sys.exit(main())
