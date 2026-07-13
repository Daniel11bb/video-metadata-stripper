# Video Metadata Stripper

Drop a video in, get it back with the metadata destroyed. Titles, camera model,
software, timestamps, GPS coordinates, chapters and telemetry streams all go. The
video and audio are stream-copied, so there is **no re-encode** — it's lossless
and fast.

There are two versions. They share the same ffmpeg flags and produce identical
output; they differ only in where ffmpeg runs.

|                | **Web** (`web/`)                | **Desktop** (`app.py`)          |
| -------------- | ------------------------------- | ------------------------------- |
| Runs ffmpeg    | in your browser tab (WebAssembly) | on your machine (native)      |
| Install        | nothing — just a URL            | app / exe, or Python            |
| Platforms      | anything with a browser         | Windows, macOS, Linux           |
| Max file size  | ~600 MB, hard stop at 1.2 GB    | no practical limit (1.75 GB tested in 18 s) |
| Several at once| no, one at a time               | yes, genuinely parallel         |
| Hosting        | free static hosting             | none needed                     |

Use the web one for phone clips and everyday files. Use the desktop one for big
4K footage the browser can't hold in memory — it streams to disk, so a 1.75 GB
video only costs it ~31 MB of RAM.

## Web version

Everything in `web/` is static. Serve it from any static host — no server code,
no build step, no special headers (it uses ffmpeg.wasm's single-threaded core, so
it does **not** need `SharedArrayBuffer` or COOP/COEP).

**GitHub Pages:** push the repo, then Settings → Pages → Source: **GitHub Actions**.
The `.github/workflows/pages.yml` workflow publishes `web/` on every push. (Pages'
"deploy from a branch" option can only serve the repo root or `/docs`, which is why
this goes through a workflow instead.)

**Cloudflare Pages:** connect the repo, set the output directory to `web` and leave
the build command empty.

Locally: serve the folder with any static server, e.g. `python -m http.server -d web`.
Opening `index.html` as a `file://` URL will not work — the WebAssembly worker needs
a real origin.

The file never leaves the device. There is no upload and no server to upload to —
that's not a promise, it's the architecture. The one cost is a ~31 MB one-time
download of the ffmpeg WebAssembly core, which the browser then caches.

Size limits are real and physical: WebAssembly caps memory at 2 GB and ffmpeg
needs the input and output in memory at once, so the app warns above 600 MB and
refuses above 1.2 GB, pointing you at the desktop app instead.

## Desktop version

**From source** (needs Python 3.9+): `python app.py`

**As an app:** double-click `VideoMetadataStripper.exe` (Windows) or
`VideoMetadataStripper.app` (macOS). Nothing else to install.

Either way the browser opens on `http://127.0.0.1:8721`. Press **Quit app** in the
page to stop it (on macOS the `.app` has no window of its own, so that button is
the way out).

ffmpeg is not bundled — the static builds are ~460 MB and would dwarf the app.
The first launch downloads a pinned static ffmpeg (~55 MB) into the app's own
folder and reuses it forever. If ffmpeg is already on your PATH it uses that.

### Using the desktop app from another device

Press **Create public link**. It starts a Cloudflare tunnel and shows a URL like
`https://something.trycloudflare.com/?k=AbC123`. Open that on a phone or another
computer and use it like the local app.

- The `?k=…` is an access key. Without it visitors get a 401 — don't post the link
  publicly. Anyone you send the full link to can use the app.
- The link dies when you press **Stop sharing** or close the app, and it's a new
  random URL and key every time.
- Videos travel over the internet to reach your machine, which is where the
  stripping happens. If that's not acceptable for a file, use the app locally —
  or use the web version, where nothing is transmitted at all.

`python app.py --share` does the same at startup.

### Building the apps

```
python build.py
```

Builds for whatever OS you run it on: `.exe` on Windows, `.app` + `.pkg` on macOS.
PyInstaller cannot cross-compile, so **a Mac build must happen on a Mac**. If you
don't have one, push this repo to GitHub and run the workflow in
`.github/workflows/build.yml` (Actions → Build apps → Run workflow) — it builds
Windows, Apple Silicon and Intel binaries on GitHub's runners.

Mac builds are unsigned, because signing needs a paid Apple Developer certificate.
macOS will refuse to open the app the first time: right-click → **Open** → **Open**,
or allow it in System Settings → Privacy & Security. It only complains once.

## Where your files go

**Web version:** nowhere. The file is read into the tab's memory and the result is
handed back as a download.

**Desktop version:** while a video is processed it lives in a temp folder. The
original is deleted the instant the stripped copy exists, and the stripped copy is
deleted as soon as you download it, or after 30 minutes if you never do. If the app
is force-killed it can't clean up after itself, so the next launch sweeps any
working folder older than two hours.

## What it can't do

If a camera burned a timestamp into the actual pixels, no metadata tool can remove
it — that's part of the picture, not the file's metadata.

Every MP4 keeps a few structural fields (`major_brand`, `handler_name`,
`language=und`, a null `vendor_id`) that the muxer writes identically into every
file it produces. They can't be removed and they say nothing about the source, so
both versions treat them as benign. If anything *identifying* survives, it's
reported in red.
