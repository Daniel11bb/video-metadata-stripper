/* Video Metadata Stripper — browser edition.
 *
 * Runs ffmpeg via WebAssembly inside the tab. Nothing is uploaded: the file is
 * read into the page's memory, remuxed with every metadata source disabled, and
 * handed back as a download. That memory is also the limit — see SOFT/HARD_LIMIT.
 */

const { FFmpeg } = FFmpegWASM;

// @ffmpeg/util's UMD bundle is broken in the browser (its factory references
// `exports`, which throws), and these are the only two helpers it gave us.
const fetchFile = async file => new Uint8Array(await file.arrayBuffer());

async function toBlobURL(url, mimeType, onProgress) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${url} -> HTTP ${res.status}`);
  const total = Number(res.headers.get('Content-Length')) || 0;
  const reader = res.body.getReader();
  const chunks = [];
  let received = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    received += value.length;
    if (onProgress) onProgress(received, total);
  }
  return URL.createObjectURL(new Blob(chunks, { type: mimeType }));
}

// WebAssembly caps its address space at 2 GB and ffmpeg needs the input and the
// output in memory at once, so the practical ceiling is well under that.
const SOFT_LIMIT = 600 * 1024 * 1024;
const HARD_LIMIT = 1.2 * 1024 * 1024 * 1024;

const REMUX_ONLY = new Set(['.mp4', '.m4v', '.mov', '.m4a']);

// Fields the muxer rewrites to fixed defaults in every file it writes: spec
// required, identical across all outputs, and they say nothing about the source.
const BENIGN = new Set(['major_brand', 'minor_version', 'compatible_brands', 'duration']);
const BENIGN_VALUES = {
  handler_name: ['', 'videohandler', 'soundhandler', 'datahandler', 'subtitlehandler',
                 'core media video', 'core media audio'],
  language: ['und'],
  encoder: ['lavf'],                       // +bitexact writes a bare, version-less "Lavf"
  vendor_id: ['[0][0][0][0]', ''],         // the null vendor; a camera's real one is not benign
};

const isBenign = tag => {
  const key = tag.key.toLowerCase();
  if (BENIGN.has(key)) return true;
  const allowed = BENIGN_VALUES[key];
  return !!allowed && allowed.includes(tag.value.trim().toLowerCase());
};

// A missing element must not take the whole engine down with it — the harness in
// test.html loads this file without the app's chrome.
const NULL_EL = {
  style: {}, textContent: '', innerHTML: '',
  classList: { add() {}, remove() {}, toggle() {} },
  append() {}, addEventListener() {}, click() {},
};
const el = id => document.getElementById(id) || NULL_EL;

const drop = el('drop');
const picker = el('picker');
const list = el('list');
const engine = el('engine');
const engineTitle = el('engine-title');
const engineMsg = el('engine-msg');
const engineBar = el('engine-bar');

el('soft-limit').textContent = fmtBytes(SOFT_LIMIT);
el('hard-limit').textContent = fmtBytes(HARD_LIMIT);

function fmtBytes(n) {
  const units = ['B', 'KB', 'MB', 'GB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i > 1 ? 1 : 0)} ${units[i]}`;
}

/* ------------------------------------------------------------------ engine */

let ffmpeg = null;
let loading = null;
let logLines = [];

async function getFFmpeg() {
  if (ffmpeg) return ffmpeg;
  if (loading) return loading;

  loading = (async () => {
    engine.style.display = 'block';
    const base = new URL('vendor/', location.href).href;
    const instance = new FFmpeg();

    // Every line ffmpeg writes to stderr. This is our ffprobe: the "Input #0"
    // block lists all the metadata, which is what we report as removed.
    instance.on('log', ({ message }) => logLines.push(message));

    const coreURL = await toBlobURL(base + 'ffmpeg-core.js', 'text/javascript');
    const wasmURL = await toBlobURL(base + 'ffmpeg-core.wasm', 'application/wasm',
      (received, total) => {
        if (!total) return;
        const pct = Math.round((received / total) * 100);
        engineBar.style.width = pct + '%';
        engineMsg.textContent = `Fetching ffmpeg… ${pct}%`;
      });

    await instance.load({ coreURL, wasmURL });
    ffmpeg = instance;
    engine.style.display = 'none';
    return instance;
  })().catch(err => {
    loading = null;
    engine.classList.add('bad');
    engineTitle.textContent = 'Could not load the video engine';
    engineMsg.textContent = String(err?.message || err);
    throw err;
  });

  return loading;
}

/** Run ffmpeg and return {code, log}. A non-zero code is normal for probing. */
async function run(args) {
  const ff = await getFFmpeg();
  logLines = [];
  let code;
  try {
    code = await ff.exec(args);
  } catch (err) {
    code = -1;
  }
  return { code, log: logLines.slice() };
}

/* ----------------------------------------------------------------- probing */

/** Pull every metadata tag out of ffmpeg's "Input #0" block. */
function parseTags(log) {
  const tags = [];
  const kinds = new Set();
  let inInput = false;
  let inMeta = false;
  let scope = 'file';

  for (const raw of log) {
    const line = raw.trim();

    if (/^Input #0/.test(line)) { inInput = true; inMeta = false; scope = 'file'; continue; }
    if (/^Output #/.test(line)) { inInput = false; continue; }
    if (!inInput) continue;

    const stream = line.match(/^Stream #0:(\d+)[^:]*:\s*(Video|Audio|Subtitle|Data|Attachment)/i);
    if (stream) {
      const kind = stream[2].toLowerCase();
      kinds.add(kind);
      scope = `${kind} stream #${stream[1]}`;
      inMeta = false;
      continue;
    }
    if (/^Metadata:$/i.test(line)) { inMeta = true; continue; }
    if (/^Duration:/i.test(line)) { inMeta = false; continue; }
    if (!inMeta) continue;

    // "  title           : Secret Vacation" — split on the FIRST colon only, so
    // values containing colons (timestamps) survive intact.
    const tag = line.match(/^([^:]+?)\s*:\s*(.*)$/);
    if (tag && tag[2] !== '') tags.push({ scope, key: tag[1].trim(), value: tag[2].trim() });
    else if (!tag) inMeta = false;
  }
  return { tags, kinds };
}

async function probe(name) {
  // No output file => ffmpeg exits non-zero after printing the input's details.
  const { log } = await run(['-i', name]);
  return parseTags(log);
}

/* ---------------------------------------------------------------- stripping */

function stripArgs(input, output, kinds) {
  const clear = ['-map_metadata', '-1', '-map_chapters', '-1'];
  for (const [spec, kind] of [['v', 'video'], ['a', 'audio'], ['s', 'subtitle']]) {
    if (kinds.has(kind)) clear.push(`-map_metadata:s:${spec}`, '-1');
  }
  // +bitexact stops ffmpeg stamping its own "encoder: Lavf…" tag back in.
  const bitexact = ['-fflags', '+bitexact', '-flags:v', '+bitexact', '-flags:a', '+bitexact'];
  const ext = output.slice(output.lastIndexOf('.')).toLowerCase();
  const faststart = REMUX_ONLY.has(ext) ? ['-movflags', '+faststart'] : [];
  const tail = [...clear, '-c', 'copy', ...bitexact, ...faststart, output];

  // Data streams (GoPro/drone telemetry, which carries GPS) and attachments are
  // never mapped across, so they get dropped along with the tags.
  return [
    ['-i', input, '-map', '0:v?', '-map', '0:a?', '-map', '0:s?', ...tail],
    ['-i', input, '-map', '0:v?', '-map', '0:a?', ...tail],   // subs the container refused
    ['-i', input, '-map_metadata', '-1', '-map_chapters', '-1', '-c', 'copy', output],
  ];
}

async function stripOne(file, ui) {
  if (file.size > HARD_LIMIT) {
    throw new Error(
      `${fmtBytes(file.size)} is too large for the browser (limit ${fmtBytes(HARD_LIMIT)}). ` +
      `Use the desktop app for a file this size — it has no practical limit.`);
  }
  if (file.size > SOFT_LIMIT) ui.warn(
    `${fmtBytes(file.size)} is near the browser's memory ceiling. If it fails, use the desktop app.`);

  const ff = await getFFmpeg();
  const dot = file.name.lastIndexOf('.');
  const ext = dot > 0 ? file.name.slice(dot).toLowerCase() : '.mp4';
  const input = 'in' + ext;
  const output = 'out' + ext;

  try {
    ui.progress(10, 'reading file');
    await ff.writeFile(input, await fetchFile(file));

    ui.progress(25, 'inspecting metadata');
    const before = await probe(input);

    ui.progress(40, 'stripping metadata');
    let ok = false;
    let lastLog = [];
    for (const args of stripArgs(input, output, before.kinds)) {
      const res = await run(args);
      if (res.code === 0) { ok = true; break; }
      lastLog = res.log;
      try { await ff.deleteFile(output); } catch {}
    }
    if (!ok) {
      const detail = lastLog.filter(Boolean).slice(-1)[0] || 'ffmpeg could not process this file';
      throw new Error(detail);
    }

    ui.progress(80, 'verifying');
    const after = await probe(output);

    const data = await ff.readFile(output);
    const blob = new Blob([data.buffer], { type: file.type || 'video/mp4' });

    const stem = dot > 0 ? file.name.slice(0, dot) : file.name;
    ui.done({
      name: `${stem}_clean${ext}`,
      size: blob.size,
      url: URL.createObjectURL(blob),
      removed: before.tags.filter(t => !isBenign(t)),
      remaining: after.tags.filter(t => !isBenign(t)),
      droppedStreams: Math.max(0, before.kinds.has('data') ? 1 : 0),
    });
  } finally {
    // Free the wasm heap before the next file, or the second one OOMs.
    try { await ff.deleteFile(input); } catch {}
    try { await ff.deleteFile(output); } catch {}
  }
}

/* --------------------------------------------------------------------- UI */

function addCard(file) {
  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML = `
    <div class="row">
      <div class="name"></div>
      <div class="state">queued</div>
    </div>
    <div class="bar"><i></i></div>
    <div class="body"></div>`;
  card.querySelector('.name').textContent = file.name;
  list.prepend(card);

  const state = card.querySelector('.state');
  const fill = card.querySelector('.bar > i');
  const body = card.querySelector('.body');

  return {
    progress(pct, label) { fill.style.width = pct + '%'; state.textContent = label; },
    warn(msg) {
      const p = document.createElement('div');
      p.className = 'warn-msg';
      p.textContent = msg;
      body.append(p);
    },
    fail(msg) {
      state.textContent = 'failed';
      state.className = 'state err';
      fill.style.width = '0';
      const p = document.createElement('div');
      p.className = 'err-msg';
      p.textContent = msg;
      body.append(p);
    },
    done(res) {
      state.textContent = res.removed.length
        ? `${res.removed.length} tag${res.removed.length > 1 ? 's' : ''} removed`
        : 'already clean';
      state.className = 'state done';
      fill.style.width = '100%';

      const row = document.createElement('div');
      row.className = 'row';
      row.style.marginTop = '14px';
      row.innerHTML = `<div class="name" style="color:var(--muted)">${fmtBytes(res.size)}</div>`;

      const link = document.createElement('a');
      link.href = res.url;
      link.download = res.name;
      const btn = document.createElement('button');
      btn.className = 'primary';
      btn.textContent = 'Save cleaned video';
      link.append(btn);
      row.append(link);
      body.append(row);

      if (res.removed.length) {
        const det = document.createElement('details');
        const sum = document.createElement('summary');
        sum.textContent = 'What was removed';
        det.append(sum);

        const table = document.createElement('table');
        for (const tag of res.removed) {
          const tr = table.insertRow();
          for (const cls of ['s', 'k', 'v']) {
            const td = tr.insertCell();
            td.className = cls;
          }
          tr.cells[0].textContent = tag.scope;
          tr.cells[1].textContent = tag.key;
          tr.cells[2].textContent = tag.value;
        }
        det.append(table);
        body.append(det);
      }

      const p = document.createElement('div');
      p.style.cssText = 'margin-top:10px;font-size:12px;line-height:1.5';
      if (res.remaining.length) {
        p.style.color = 'var(--bad)';
        p.textContent = 'Heads up — these tags survived and may still identify the file: ' +
          res.remaining.map(t => `${t.key}=${t.value}`).join(', ');
      } else {
        p.style.color = 'var(--muted)';
        p.textContent = 'No identifying metadata left. The container keeps a few fixed fields ' +
          '(major_brand, handler_name, language=und) that ffmpeg writes identically into every ' +
          'file — they say nothing about the source.';
      }
      body.append(p);
    },
  };
}

const queue = [];
let busy = false;

function handle(files) {
  for (const file of files) queue.push({ file, ui: addCard(file) });
  pump();
}

async function pump() {
  if (busy) return;
  busy = true;
  // Strictly one at a time: two ffmpeg runs at once would double the memory and
  // hit the WebAssembly ceiling twice as fast.
  while (queue.length) {
    const job = queue.shift();
    try { await stripOne(job.file, job.ui); }
    catch (err) { job.ui.fail(String(err?.message || err)); }
  }
  busy = false;
}

if (drop !== NULL_EL) {
  drop.onclick = () => picker.click();
  picker.onchange = () => { handle(picker.files); picker.value = ''; };
  drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', e => {
    e.preventDefault();
    drop.classList.remove('over');
    handle(e.dataTransfer.files);
  });
}

// Warm the engine up so the first drop isn't a 31 MB wait.
getFFmpeg().catch(() => {});

window.__strip = { stripOne, addCard, getFFmpeg };   // used by test.html
