#!/usr/bin/env python3
"""Build a standalone binary for whichever OS you run this on.

    python build.py

Windows -> dist/VideoMetadataStripper.exe   (double-click, nothing to install)
macOS   -> dist/VideoMetadataStripper.app   and a .pkg installer
Linux   -> dist/VideoMetadataStripper

ffmpeg is deliberately NOT bundled: the static builds are ~460 MB and would
dwarf the app. It is fetched once on first run instead (see app.py).
"""

import os
import shutil
import subprocess
import sys

NAME = "VideoMetadataStripper"
HERE = os.path.dirname(os.path.abspath(__file__))
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

# PyInstaller wants os.pathsep between source and destination.
DATA = f"index.html{os.pathsep}."


def main():
    for stale in ("build", "dist"):
        shutil.rmtree(os.path.join(HERE, stale), ignore_errors=True)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", NAME,
        "--add-data", DATA,
    ]
    if IS_MAC:
        # A .app is what users expect to drag into /Applications. It has no
        # console, so the app's own UI carries the share link and the Quit button.
        cmd += ["--windowed", "--osx-bundle-identifier", "com.local.videometadatastripper"]
    else:
        cmd += ["--console"]
    cmd += [os.path.join(HERE, "app.py")]

    print("running:", " ".join(cmd), "\n")
    subprocess.run(cmd, cwd=HERE, check=True)

    if IS_MAC:
        build_pkg()

    print("\nbuilt into", os.path.join(HERE, "dist"))


def build_pkg():
    """Wrap the .app in a double-clickable installer."""
    app = os.path.join(HERE, "dist", f"{NAME}.app")
    pkg = os.path.join(HERE, "dist", f"{NAME}.pkg")
    if not os.path.isdir(app):
        print("no .app was produced, skipping .pkg")
        return

    staging = os.path.join(HERE, "build", "pkgroot", "Applications")
    os.makedirs(staging, exist_ok=True)
    shutil.copytree(app, os.path.join(staging, f"{NAME}.app"), symlinks=True)

    subprocess.run([
        "pkgbuild",
        "--root", os.path.join(HERE, "build", "pkgroot"),
        "--identifier", "com.local.videometadatastripper",
        "--version", "1.0",
        "--install-location", "/",
        pkg,
    ], check=True)
    print("installer:", pkg)


if __name__ == "__main__":
    main()
