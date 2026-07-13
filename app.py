#!/usr/bin/env python3
"""Video Metadata Stripper — a local web app that strips metadata from videos.

Runs on Windows, macOS and Linux, from source or as a frozen binary. ffmpeg and
cloudflared are not required up front: if they are missing, the app fetches
pinned static builds into its own data directory on first run.

    python app.py            # localhost only
    python app.py --share    # also expose a password-protected public URL
"""

import argparse
import atexit
import gzip
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote
from urllib.request import urlopen, Request

APP_NAME = "VideoMetadataStripper"
CHUNK = 1 << 20
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_GB", "16")) * (1 << 30)

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
NO_WINDOW = 0x08000000 if IS_WIN else 0  # don't flash a console on Windows

# Pinned so a future upstream release can never change what we download.
FFMPEG_TAG = "b6.1.1"
FFMPEG_URL = "https://github.com/eugeneware/ffmpeg-static/releases/download/{tag}/{tool}-{slug}.gz"
CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"

# ---------------------------------------------------------------- paths


def data_dir():
    if IS_WIN:
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif IS_MAC:
        root = os.path.expanduser("~/Library/Application Support")
    else:
        root = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    path = os.path.join(root, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


BIN_DIR = os.path.join(data_dir(), "bin")
WORKDIR = tempfile.mkdtemp(prefix="metastrip-")


def bundled(*parts):
    """A file shipped alongside the script, or inside the PyInstaller bundle."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def platform_slug():
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if IS_WIN:
        return "win32-x64"
    if IS_MAC:
        return "darwin-arm64" if arm else "darwin-x64"
    return "linux-arm64" if arm else "linux-x64"


def exe_name(tool):
    return tool + (".exe" if IS_WIN else "")


# ---------------------------------------------------------------- tools

_tools = {"ffmpeg": None, "ffprobe": None}
_setup = {"state": "idle", "percent": 0, "message": "", "error": None}
_setup_lock = threading.Lock()


def locate_tools():
    """Find ffmpeg/ffprobe: env override, then bundled, then cache, then PATH."""
    for tool in _tools:
        candidates = [
            os.environ.get(tool.upper()),
            bundled("bin", exe_name(tool)),
            os.path.join(BIN_DIR, exe_name(tool)),
            shutil.which(tool),
        ]
        _tools[tool] = next(
            (c for c in candidates if c and os.path.isfile(c)), None)
    return all(_tools.values())


def download(url, dest, on_progress=None):
    req = Request(url, headers={"User-Agent": APP_NAME})
    with urlopen(req) as res, open(dest, "wb") as out:
        total = int(res.headers.get("Content-Length") or 0)
        done = 0
        while True:
            block = res.read(CHUNK)
            if not block:
                break
            out.write(block)
            done += len(block)
            if on_progress and total:
                on_progress(done / total)


def make_executable(path):
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if IS_MAC:
        # Apple Silicon refuses to exec an unsigned binary; an ad-hoc signature
        # is enough. Harmless if upstream already signed it.
        subprocess.run(["codesign", "--force", "--sign", "-", path],
                       capture_output=True)


def fetch_ffmpeg():
    """Download pinned static ffmpeg + ffprobe into the app's data dir."""
    os.makedirs(BIN_DIR, exist_ok=True)
    slug = platform_slug()

    for index, tool in enumerate(("ffmpeg", "ffprobe")):
        dest = os.path.join(BIN_DIR, exe_name(tool))
        if os.path.isfile(dest):
            continue
        url = FFMPEG_URL.format(tag=FFMPEG_TAG, tool=tool, slug=slug)
        archive = dest + ".gz"

        def progress(frac, tool=tool, index=index):
            with _setup_lock:
                _setup["percent"] = int((index + frac) / 2 * 100)
                _setup["message"] = f"Downloading {tool}…"

        download(url, archive, progress)
        with gzip.open(archive, "rb") as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out, CHUNK)
        os.remove(archive)
        make_executable(dest)


def run_setup():
    with _setup_lock:
        if _setup["state"] == "working":
            return
        _setup.update(state="working", percent=0, message="Starting…", error=None)
    try:
        fetch_ffmpeg()
        if not locate_tools():
            raise RuntimeError("downloaded ffmpeg but still cannot find it")
        with _setup_lock:
            _setup.update(state="ready", percent=100, message="ffmpeg ready")
    except Exception as exc:  # network, disk, gatekeeper...
        with _setup_lock:
            _setup.update(state="error", error=f"{type(exc).__name__}: {exc}")


def ensure_cloudflared():
    """Return a path to cloudflared, downloading it if needed."""
    for candidate in (os.path.join(BIN_DIR, exe_name("cloudflared")),
                      shutil.which("cloudflared")):
        if candidate and os.path.isfile(candidate):
            return candidate

    os.makedirs(BIN_DIR, exist_ok=True)
    dest = os.path.join(BIN_DIR, exe_name("cloudflared"))
    arm = platform.machine().lower() in ("arm64", "aarch64")

    if IS_WIN:
        download(CLOUDFLARED_URL.format(asset="cloudflared-windows-amd64.exe"), dest)
    elif IS_MAC:
        asset = "cloudflared-darwin-arm64.tgz" if arm else "cloudflared-darwin-amd64.tgz"
        tgz = dest + ".tgz"
        download(CLOUDFLARED_URL.format(asset=asset), tgz)
        with tarfile.open(tgz) as tar:
            member = next(m for m in tar.getmembers()
                          if os.path.basename(m.name) == "cloudflared")
            with tar.extractfile(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, CHUNK)
        os.remove(tgz)
    else:
        asset = "cloudflared-linux-arm64" if arm else "cloudflared-linux-amd64"
        download(CLOUDFLARED_URL.format(asset=asset), dest)

    make_executable(dest)
    return dest


# ---------------------------------------------------------------- ffmpeg work


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          creationflags=NO_WINDOW)


def probe(path):
    res = run([_tools["ffprobe"], "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", "-show_chapters", path])
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def collect_tags(info):
    """Flatten every tag ffprobe found into [{scope, key, value}]."""
    tags = []
    if not info:
        return tags
    for key, value in (info.get("format", {}).get("tags") or {}).items():
        tags.append({"scope": "file", "key": key, "value": str(value)})
    for stream in info.get("streams") or []:
        kind = stream.get("codec_type", "stream")
        idx = stream.get("index", "?")
        for key, value in (stream.get("tags") or {}).items():
            tags.append({"scope": f"{kind} stream #{idx}", "key": key,
                         "value": str(value)})
    for i, chapter in enumerate(info.get("chapters") or []):
        for key, value in (chapter.get("tags") or {}).items():
            tags.append({"scope": f"chapter #{i}", "key": key, "value": str(value)})
    return tags


# Fields the muxer rewrites to fixed defaults in every file it writes. They are
# spec required, identical across all outputs, and say nothing about the source.
BENIGN = {"major_brand", "minor_version", "compatible_brands", "duration"}
BENIGN_VALUES = {
    "handler_name": {"", "videohandler", "soundhandler", "datahandler",
                     "subtitlehandler", "core media video", "core media audio"},
    "language": {"und"},
    # With +bitexact the matroska muxer writes a bare "Lavf" with no version. A
    # real encoder string (a camera's, or "Lavc… libx264") is not benign.
    "encoder": {"lavf"},
    # The mp4 muxer always writes a vendor field; [0][0][0][0] is the null
    # vendor. A camera's real vendor (e.g. "appl") must still be reported.
    "vendor_id": {"[0][0][0][0]", ""},
}


def is_benign(tag):
    key = tag["key"].lower()
    if key in BENIGN:
        return True
    if key in BENIGN_VALUES:
        return tag["value"].strip().lower() in BENIGN_VALUES[key]
    return False


def strip_commands(src, dst, info):
    """Progressively less ambitious ffmpeg invocations, best first.

    Data streams (GoPro/drone telemetry, which carries GPS) and attachments are
    never mapped across, so they are dropped along with the tags.
    """
    kinds = {s.get("codec_type") for s in (info.get("streams") or [])} if info else set()

    clear = ["-map_metadata", "-1", "-map_chapters", "-1"]
    for spec, kind in (("v", "video"), ("a", "audio"), ("s", "subtitle")):
        if kind in kinds:
            clear += [f"-map_metadata:s:{spec}", "-1"]

    # +bitexact stops ffmpeg stamping its own "encoder: Lavf…" tag back in.
    bitexact = ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact"]
    faststart = ["-movflags", "+faststart"] if os.path.splitext(dst)[1].lower() in (
        ".mp4", ".m4v", ".mov", ".m4a") else []

    base = [_tools["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    tail = clear + ["-c", "copy"] + bitexact + faststart + [dst]

    return [
        base + ["-map", "0:v?", "-map", "0:a?", "-map", "0:s?"] + tail,
        base + ["-map", "0:v?", "-map", "0:a?"] + tail,   # subs the container refused
        base + ["-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy", dst],
    ]


def strip_file(src, dst, info):
    last = None
    for cmd in strip_commands(src, dst, info):
        res = run(cmd)
        if res.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0:
            return None
        last = (res.stderr or res.stdout or "").strip()
        if os.path.exists(dst):
            os.remove(dst)
    return last or "ffmpeg failed for an unknown reason"


def safe_name(name):
    name = os.path.basename(name or "").replace("\\", "").replace("/", "")
    return name or "video.mp4"


# ---------------------------------------------------------------- server

_jobs = {}
_jobs_lock = threading.Lock()

TOKEN = None      # set when sharing publicly; None means no auth (localhost)
SHARE_URL = None
PORT = 8721
SERVER = None


def shutdown_server():
    time.sleep(0.3)          # let the HTTP reply flush before we tear down
    if SERVER:
        SERVER.shutdown()


JOB_TTL = 30 * 60        # an output nobody downloaded is deleted after this
STALE_WORKDIR_AGE = 2 * 60 * 60


def drop_job(job_id):
    with _jobs_lock:
        job = _jobs.pop(job_id, None)
    if job:
        shutil.rmtree(job["dir"], ignore_errors=True)


def sweep_stale_workdirs():
    """Delete working dirs orphaned by a crash or a force-quit.

    atexit never runs when a process is killed, so without this a copy of every
    video processed in that session is left sitting in the temp directory. Only
    dirs older than STALE_WORKDIR_AGE are touched, so a second instance running
    right now is left alone.
    """
    parent = os.path.dirname(WORKDIR)
    cutoff = time.time() - STALE_WORKDIR_AGE
    for name in os.listdir(parent):
        path = os.path.join(parent, name)
        if not name.startswith("metastrip-") or path == WORKDIR:
            continue
        try:
            if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def janitor():
    """Expire outputs the user never downloaded, so they don't pile up."""
    while True:
        time.sleep(60)
        cutoff = time.time() - JOB_TTL
        with _jobs_lock:
            expired = [k for k, v in _jobs.items() if v["created"] < cutoff]
        for job_id in expired:
            drop_job(job_id)


class Handler(BaseHTTPRequestHandler):
    server_version = "MetadataStripper"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("  %s\n" % (fmt % args))

    # -- plumbing --------------------------------------------------------

    def reply(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # On an error we may not have read the request body (a rejected 16 GB
        # upload, say), so the connection can't be reused — close it.
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        for key, value in (extra or []):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, status=200):
        self.reply(status, json.dumps(obj).encode("utf-8"), "application/json")

    def authorized(self):
        """No token => localhost-only, no auth. Token => cookie or ?k= link."""
        if TOKEN is None:
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        if "vms_token" in cookie and secrets.compare_digest(
                cookie["vms_token"].value, TOKEN):
            return True
        supplied = parse_qs(urlparse(self.path).query).get("k", [""])[0]
        return bool(supplied) and secrets.compare_digest(supplied, TOKEN)

    def deny(self):
        body = b"<h1>401</h1><p>This link needs the access key it was shared with.</p>"
        self.reply(401, body, "text/html; charset=utf-8")

    # -- routes ----------------------------------------------------------

    def do_GET(self):
        path = urlparse(self.path).path
        if not self.authorized():
            return self.deny()

        if path == "/":
            with open(bundled("index.html"), "rb") as fh:
                body = fh.read()
            extra = []
            if TOKEN:
                # Turn the ?k=… link into a cookie so later requests carry it.
                extra.append(("Set-Cookie",
                              f"vms_token={TOKEN}; Path=/; HttpOnly; SameSite=Lax"))
            return self.reply(200, body, "text/html; charset=utf-8", extra)

        if path == "/health":
            with _setup_lock:
                setup = dict(_setup)
            local = f"http://127.0.0.1:{PORT}/"
            return self.send_json({
                "ready": all(_tools.values()),
                "ffmpeg": _tools["ffmpeg"],
                "setup": setup,
                "share": {
                    "state": _tunnel["state"],
                    "error": _tunnel["error"],
                    "url": SHARE_URL,
                    "localUrl": local + (f"?k={TOKEN}" if TOKEN else ""),
                },
            })

        if path.startswith("/download/"):
            job_id = path.rsplit("/", 1)[-1]
            with _jobs_lock:
                job = _jobs.get(job_id)
            if not job or not os.path.exists(job["path"]):
                return self.send_json({"error": "expired"}, status=404)

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.path.getsize(job["path"])))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''%s" % quote(job["name"]))
            self.end_headers()
            with open(job["path"], "rb") as fh:
                shutil.copyfileobj(fh, self.wfile, CHUNK)
            return drop_job(job_id)

        return self.send_json({"error": "not found"}, status=404)

    def do_POST(self):
        path = urlparse(self.path).path
        if not self.authorized():
            return self.deny()

        if path == "/setup":
            threading.Thread(target=run_setup, daemon=True).start()
            return self.send_json({"started": True})

        if path == "/share":
            # This caller is already authorized (no token existed, or theirs was
            # valid), so hand them the new token as a cookie — otherwise turning
            # sharing on would lock the person who turned it on out of the app.
            token = enable_share(PORT)
            body = json.dumps({"started": True}).encode("utf-8")
            return self.reply(200, body, "application/json", [
                ("Set-Cookie", f"vms_token={token}; Path=/; HttpOnly; SameSite=Lax"),
            ])

        if path == "/share/stop":
            stop_tunnel()
            return self.send_json({"stopped": True})

        if path == "/quit":
            # A macOS .app has no console and no event loop, so this button is
            # the only graceful way out. Reply first, then unblock serve_forever.
            self.send_json({"stopping": True})
            threading.Thread(target=shutdown_server, daemon=True).start()
            return

        if path != "/strip":
            return self.send_json({"error": "not found"}, status=404)

        if not all(_tools.values()):
            return self.send_json({"error": "ffmpeg is not installed yet"}, status=503)

        size = int(self.headers.get("Content-Length", 0))
        if size > MAX_UPLOAD:
            return self.send_json(
                {"error": f"file is larger than the {MAX_UPLOAD >> 30} GB limit"},
                status=413)

        name = safe_name(parse_qs(urlparse(self.path).query).get("name", [""])[0])
        stem, ext = os.path.splitext(name)
        ext = ext or ".mp4"

        job_id = uuid.uuid4().hex
        job_dir = os.path.join(WORKDIR, job_id)
        os.makedirs(job_dir, exist_ok=True)
        src = os.path.join(job_dir, "in" + ext)
        dst = os.path.join(job_dir, "out" + ext)

        # Stream the upload straight to disk; videos are too big to buffer.
        try:
            remaining = size
            with open(src, "wb") as fh:
                while remaining > 0:
                    block = self.rfile.read(min(CHUNK, remaining))
                    if not block:
                        break
                    fh.write(block)
                    remaining -= len(block)
        except OSError as exc:
            shutil.rmtree(job_dir, ignore_errors=True)
            return self.send_json({"error": f"could not save upload: {exc}"}, status=500)

        if not os.path.getsize(src):
            shutil.rmtree(job_dir, ignore_errors=True)
            return self.send_json({"error": "empty upload"}, status=400)

        before = probe(src)
        if before is None:
            shutil.rmtree(job_dir, ignore_errors=True)
            return self.send_json({"error": "not a media file ffmpeg can read"},
                                  status=400)

        error = strip_file(src, dst, before)
        if error:
            shutil.rmtree(job_dir, ignore_errors=True)
            return self.send_json({"error": error.splitlines()[-1][:400]}, status=500)

        after = probe(dst)
        dropped = len(before.get("streams") or []) - len((after or {}).get("streams") or [])

        out_name = f"{stem or 'video'}_clean{ext}"
        with _jobs_lock:
            _jobs[job_id] = {"dir": job_dir, "path": dst, "name": out_name,
                             "created": time.time()}
        os.remove(src)   # the original, metadata and all, goes immediately

        return self.send_json({
            "id": job_id,
            "name": out_name,
            "size": os.path.getsize(dst),
            "removed": [t for t in collect_tags(before) if not is_benign(t)],
            "remaining": [t for t in collect_tags(after) if not is_benign(t)],
            "chapters": len(before.get("chapters") or []),
            "droppedStreams": max(0, dropped),
        })


# ---------------------------------------------------------------- tunnel


_tunnel = {"proc": None, "state": "off", "error": None}


def start_tunnel(port, on_url):
    """Run a cloudflared quick tunnel and hand back its public https URL."""
    try:
        binary = ensure_cloudflared()
    except Exception as exc:
        _tunnel.update(state="error", error=f"could not fetch cloudflared: {exc}")
        return

    proc = subprocess.Popen(
        [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    _tunnel["proc"] = proc
    atexit.register(stop_tunnel)

    host = re.compile(r"https://[-\w.]+\.trycloudflare\.com")
    url = None
    tail = []

    # cloudflared prints the URL as soon as it is *assigned*, several seconds
    # before the hostname actually works. "Registered tunnel connection" is the
    # real signal — announcing on the URL alone hands out a link that 404s in DNS.
    for line in proc.stdout:
        tail = (tail + [line.strip()])[-12:]
        found = host.search(line)
        if found and not url:
            url = found.group(0)
        if url and "Registered tunnel connection" in line:
            _tunnel["state"] = "on"
            on_url(url)
            break
    else:
        detail = " | ".join(t for t in tail if t) or "cloudflared exited immediately"
        _tunnel.update(state="error", error=f"tunnel never came up: {detail[-300:]}")
        return

    for _ in proc.stdout:      # keep draining so the pipe never fills up
        pass
    # We only get here if cloudflared quit on its own — the link is dead now.
    if _tunnel["proc"] is proc:
        _tunnel.update(state="error", error="the tunnel dropped; create a new link")


def stop_tunnel():
    global TOKEN, SHARE_URL
    proc = _tunnel.get("proc")
    if proc and proc.poll() is None:
        proc.terminate()
    _tunnel.update(proc=None, state="off", error=None)
    TOKEN = None
    SHARE_URL = None


def enable_share(port):
    """Turn on public sharing at runtime (the in-app 'Share' button)."""
    global TOKEN
    if _tunnel["state"] in ("on", "starting"):
        return TOKEN
    TOKEN = secrets.token_urlsafe(12)
    _tunnel.update(state="starting", error=None)

    def announce(url):
        global SHARE_URL
        SHARE_URL = f"{url}/?k={TOKEN}"
        print(f"\n  public   {SHARE_URL}\n")

    threading.Thread(target=start_tunnel, args=(port, announce), daemon=True).start()
    return TOKEN


# ---------------------------------------------------------------- main


def main():
    parser = argparse.ArgumentParser(description="Strip metadata from videos.")
    parser.add_argument("--share", action="store_true",
                        help="also publish a password-protected public URL")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8721)))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    global PORT
    PORT = args.port

    # Consoles default to a legacy code page on many Windows installs (cp949,
    # cp1252...) which cannot encode the characters we print; line_buffering so
    # the banner and tunnel URL appear immediately instead of sitting in a buffer.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace",
                               line_buffering=True)
        except (AttributeError, ValueError):
            pass

    atexit.register(shutil.rmtree, WORKDIR, True)
    sweep_stale_workdirs()
    threading.Thread(target=janitor, daemon=True).start()
    locate_tools()

    # --share is just the in-app Share button, pressed for you at startup.
    if args.share:
        enable_share(args.port)

    # cloudflared proxies from 127.0.0.1, so a localhost client is not proof of
    # anything: the key is required locally too once sharing is on.
    local = f"http://127.0.0.1:{args.port}/"
    if TOKEN:
        local += f"?k={TOKEN}"

    print(f"\n  {APP_NAME}")
    print("  " + "-" * 52)
    if all(_tools.values()):
        print(f"  ffmpeg   {_tools['ffmpeg']}")
    else:
        print("  ffmpeg   missing - the app will download it on first use")
    print(f"  local    {local}")
    if args.share:
        print("  public   starting tunnel, link appears here and in the app...")
    print("  stop     Ctrl+C")
    print("  " + "-" * 52 + "\n")

    # Always localhost-only. cloudflared reaches the app from inside this
    # machine, so sharing never requires opening a port to the network.
    global SERVER
    SERVER = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    SERVER.daemon_threads = True

    if not args.no_browser:
        threading.Timer(0.6, webbrowser.open, args=(local,)).start()
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_tunnel()
        SERVER.server_close()
        print("\n  bye\n")


if __name__ == "__main__":
    main()
