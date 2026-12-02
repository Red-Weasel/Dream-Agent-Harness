/* Model Lab observes the session's existing GPU sampler and the active workspace. No job controls. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const root = document.documentElement;
  const page = document.createElement('section');
  page.id = 'model-lab'; page.className = 'dream-library'; page.hidden = true;
  page.setAttribute('aria-label', 'Model Lab');
  page.innerHTML = `<div class="ml-shell"><div class="ml-eyebrow">Workspace instruments</div>
    <h1>Model Lab</h1><p class="ml-intro">Watch the hardware, compare runs and inspect the model.</p>
    <section><div class="ml-heading"><h2>GPU telemetry</h2><span class="ml-meta" id="ml-sampled"></span></div><div id="ml-devices"></div></section>
    <div class="ml-columns"><section class="ml-stream"><div class="ml-heading"><h2>Run stream</h2><span class="ml-tag">Snapshot</span></div>
    <label>Run source<select id="ml-source"></select></label><p id="ml-notice" role="status"></p><div id="ml-run"></div>
    <h3>Completion log</h3><pre id="ml-log" tabindex="0" aria-label="Recent completions"></pre></section>
    <section><div class="ml-heading"><h2>Process explorer</h2><span class="ml-tag">HTML</span></div>
    <label>Workspace visualization<select id="ml-viewer"></select></label><p id="ml-view-note"></p><div id="ml-preview"></div></section></div></div>`;
  document.querySelector('.split')?.append(page);
  const $ = id => document.getElementById('ml-' + id);
  const source = /** @type {HTMLSelectElement} */ ($('source'));
  const viewer = /** @type {HTMLSelectElement} */ ($('viewer'));
  const el = (tag, text = '', cls = '') => {
    const n = document.createElement(tag); n.textContent = text; if (cls) n.className = cls; return n;
  };
  const number = n => typeof n === 'number' && Number.isFinite(n);
  const fmt = (n, digits = 0) => number(n) ? n.toFixed(digits) : '—';
  const field = n => typeof n === 'string' || number(n) ? String(n).slice(0, 4000) : '—';
  const rows = a => Array.isArray(a) ? a.slice(0, 64).filter(g => g && typeof g === 'object') : [];
  const ratio = (a, b) => number(a) && number(b) ? `${a}/${b}` : '—';
  function meter(label, done, total) {
    const line = el('div', '', 'ml-meter'); line.setAttribute('role', 'meter'); line.setAttribute('aria-label', label);
    if (number(done) && number(total) && total > 0) {
      const pct = Math.min(100, Math.max(0, 100 * done / total)); const fill = el('i'); fill.style.width = pct + '%';
      line.append(fill); line.setAttribute('aria-valuemin', '0'); line.setAttribute('aria-valuemax', '100'); line.setAttribute('aria-valuenow', String(Math.round(pct)));
    } else { line.classList.add('unknown'); line.removeAttribute('role'); line.title = 'Not reported'; }
    return line;
  }
  const unit = (n, label, digits = 0) => number(n) ? fmt(n, digits) + label : '—';
  function devices(response) {
    const snap = response.gpu, all = rows(snap?.devices), discrete = all.filter(d => !d.integrated);
    const cards = (discrete.length ? discrete : all).map(d => {
      const card = el('article', '', 'ml-device'), head = el('div', '', 'ml-heading');
      head.append(el('h3', field(d.name)), el('code', field(d.bdf)));
      const gib = n => number(n) ? fmt(n / 1024, 2) : '—';
      card.append(head, el('div', `${gib(d.vram_used_mib)} / ${gib(d.vram_total_mib)} GiB`, 'ml-reading'),
        meter('VRAM used', d.vram_used_mib, d.vram_total_mib),
        el('div', `Util ${unit(d.util_pct, '%')}   ·   Power ${unit(d.power_w, ' W', 1)}   ·   Temp ${unit(d.temp_c, ' °C')}`, 'ml-sensors'));
      const procs = rows(d.procs);
      card.append(el('div', procs.length ? procs.map(p => `${field(p.name)} [${field(p.pid)}] · ${fmt(p.vram_mib)} MiB`).join('\n') : 'No GPU processes reported', 'ml-procs'));
      return card;
    });
    $('sampled').textContent = snap?.ok ? `Read ${new Date().toLocaleTimeString()}` : 'Unavailable';
    $('devices').replaceChildren(...(snap?.ok && cards.length ? cards : [el('p', snap?.reason || 'GPU sampler unavailable. If disabled, use /monitor on in this session.') ]));
  }
  function choices(select, paths, placeholder, selected) {
    const key = JSON.stringify(paths);
    if (select.dataset.list !== key) {
      select.replaceChildren(...(placeholder ? [new Option(placeholder, '')] : []), ...paths.map(p => new Option(p, p)));
      select.dataset.list = key;
    }
    select.value = selected; select.disabled = !paths.length;
  }
  function render(result) {
    choices(source, result.sources, result.sources.length ? '' : 'No runs discovered', result.source);
    choices(viewer, result.pages, 'Select a diagram or dashboard…', viewer.value);
    if (!viewer.value && frame) closePreview();
    $('view-note').textContent = viewer.value ? viewNote : result.pages.length ? 'Choose a workspace page to open its interactive preview.' : 'No HTML visualizations found in this workspace.';
    const s = result.run?.data, notice = result.run?.error || (!s ? 'Waiting for a workspace live_status.json.' : '');
    $('notice').textContent = [notice, result.limited ? 'Discovery limit reached; showing a partial list.' : ''].filter(Boolean).join(' ');
    const box = $('run'), log = $('log');
    const signature = JSON.stringify([result.source, result.run]);
    if (signature === lastRender) return;
    lastRender = signature; box.replaceChildren();
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.textContent = Array.isArray(s?.recent) && s.recent.length ? s.recent.slice(-150).map(field).join('\n') : 'No completions reported.';
    if (atEnd) log.scrollTop = log.scrollHeight;
    if (!s) return;
    const arms = rows(s.gpus);
    box.append(el('h3', field(s.title ?? 'Workspace run')), el('p', `${field(s.state)} · File updated ${new Date(result.run.mtime * 1000).toLocaleString()}`, 'ml-meta'));
    const detail = obj => [['Layer', obj.current_layer ?? obj.layer], ['Tensor', obj.current_tensor ?? obj.tensor], ['Step', obj.step], ['Epoch', obj.epoch], ['Loss', obj.loss]].filter(([, v]) => v != null).map(([k, v]) => `${k}: ${field(v)}`).join(' · ');
    if (detail(s)) box.append(el('p', detail(s)));
    if (number(s.step) && number(s.total_steps)) box.append(el('small', `Training steps · ${ratio(s.step, s.total_steps)}`), meter('Training steps', s.step, s.total_steps));
    for (const g of arms) {
      const lane = el('div', '', 'ml-lane');
      const done = g.done_tasks ?? g.step, total = g.total_tasks ?? g.total_steps;
      lane.append(el('strong', `GPU ${field(g.device_id)} · ${field(g.arm ?? g.state)}`),
        el('span', `${ratio(done, total)} · ${field(g.state)}`, 'ml-meta'), meter('Work completed', done, total));
      const note = [detail(g), typeof g.note === 'string' ? g.note : ''].filter(Boolean).join(' · ');
      if (note) lane.append(el('small', note)); box.append(lane);
    }
    if (!arms.length) return;
    const references = arms.filter(g => g.is_reference === true || /\b(ref|reference)\b/i.test(typeof g.arm === 'string' ? g.arm : ''));
    const ref = references.length === 1 ? references[0] : null;
    const table = document.createElement('table'); table.createCaption().textContent = 'Head-to-head · reported by the run';
    const head = table.createTHead().insertRow(), body = table.createTBody();
    for (const text of ['Metric', ...arms.map(g => `GPU ${field(g.device_id)}`)]) { const th = document.createElement('th'); th.scope = 'col'; th.textContent = text; head.append(th); }
    const metrics = {
      'Plan48 · passed/run': g => ratio(g.plan48_pass, g.plan48_done),
      'Sys48-Reasoning · passed/run': g => ratio(g.sys48_pass, g.sys48_done),
      'PPL': g => fmt(g.ppl ?? g.perplexity, 3), 'tok/s': g => fmt(g.tok_per_s, 2),
      'VRAM · GiB': g => fmt(g.vram_gib, 2),
      'VRAM saved vs ref': g => number(g.vram_savings_pct) ? fmt(g.vram_savings_pct, 1) + '%' : !ref || !number(ref.vram_gib) || ref.vram_gib <= 0 || !number(g.vram_gib) ? '—' : g === ref ? 'Reference' : fmt(100 * (1 - g.vram_gib / ref.vram_gib), 1) + '%'
    };
    for (const [metric, value] of Object.entries(metrics)) {
      const row = body.insertRow(), th = document.createElement('th'); th.textContent = metric; th.scope = 'row'; row.append(th);
      for (const arm of arms) row.insertCell().textContent = value(arm);
    }
    const scroll = el('div', '', 'ml-table'); scroll.append(table); box.append(scroll);
  }

  let frame = null, port = null, peer = null, peerReady = false, viewNote = '', previewRequest = null;
  // The child receives only its sibling live_status.json, through a one-way MessagePort. No file proxy or Dream token.
  function previewBootstrap() {
    const channel = new MessageChannel(); let current = null, resolve;
    const first = new Promise(ok => { resolve = ok; });
    channel.port1.onmessage = e => { current = e.data; resolve(); };
    parent.postMessage('model-lab:ready', '*', [channel.port2]);
    const ordinary = window.fetch.bind(window);
    window.fetch = async (url, options) => {
      if (typeof url !== 'string' || !/^(?:\.\/)?live_status\.json(?:[?#].*)?$/.test(url)) return ordinary(url, options);
      await first; return new Response(JSON.stringify(current), {status: current ? 200 : 404, headers: {'Content-Type': 'application/json'}});
    };
  }
  window.addEventListener('message', event => {
    if (frame && event.source === frame.contentWindow && event.origin === 'null' && event.data === 'model-lab:ready' && !port && event.ports[0]) {
      port = event.ports[0]; if (peerReady) port.postMessage(peer);
    }
  });
  function closePreview() { previewRequest?.abort(); previewRequest = null; port?.close(); port = peer = null; peerReady = false; frame?.remove(); frame = null; viewNote = ''; }
  async function get(url, signal) {
    const response = await fetch(url, {headers: {'X-Dream-Token': TOKEN}, cache: 'no-store', signal});
    const data = await response.json(); if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`); return data;
  }
  async function openPreview() {
    closePreview(); const path = viewer.value; if (!path || !visible()) return;
    const request = new AbortController(); previewRequest = request;
    viewNote = 'Opening workspace page…'; $('view-note').textContent = viewNote;
    try {
      const data = await get('/api/model-lab?page=' + encodeURIComponent(path), request.signal);
      if (request !== previewRequest) return;
      frame = document.createElement('iframe'); frame.title = path; frame.referrerPolicy = 'no-referrer';
      frame.setAttribute('sandbox', 'allow-scripts');
      frame.srcdoc = `<!doctype html><meta http-equiv="Content-Security-Policy" content="${ART_CSP}; base-uri about:; form-action 'none'"><base href="about:blank"><script>(${previewBootstrap.toString()})();<\/script>` + data.html;
      $('preview').append(frame); viewNote = 'Isolated preview · network off';
    } catch (e) { if (request === previewRequest) viewNote = e.message; }
    if (request === previewRequest) $('view-note').textContent = viewNote;
  }
  let poll = null, timer = 0, lastRender = '', active = false, session = '';
  const visible = () => !page.hidden && !document.hidden && !root.classList.contains('workspace-view-inactive');
  function cancel() { window.clearTimeout(timer); poll?.abort(); poll = null; }
  async function refresh() {
    cancel(); if (!visible()) return;
    const request = new AbortController(); poll = request;
    const timeout = setTimeout(() => request.abort(), 10000);
    const params = new URLSearchParams({source: source.value, viewer: viewer.value});
    const run = get('/api/model-lab?' + params, request.signal).then(result => {
      if (poll !== request) return; peer = result.viewer_data ?? null; peerReady = true; port?.postMessage(peer); render(result);
    }).catch(e => { if (poll === request) { peer = null; peerReady = true; port?.postMessage(null); $('notice').textContent = `Run feed unavailable · ${e.message}`; } });
    const hardware = get('/api/telemetry', request.signal).then(t => { if (poll === request) devices(t); }).catch(() => { if (poll === request) devices({}); });
    await Promise.all([run, hardware]); clearTimeout(timeout);
    if (poll === request && visible()) timer = window.setTimeout(refresh, 2500);
  }
  function follow() {
    page.hidden = root.dataset.dreamView !== 'lab'; const on = visible();
    if (on === active) return; active = on;
    if (on) { openPreview(); refresh(); } else { cancel(); closePreview(); }
  }
  function reset() {
    cancel(); closePreview(); source.replaceChildren(); viewer.replaceChildren(); delete source.dataset.list; delete viewer.dataset.list;
    lastRender = ''; for (const id of ['devices','sampled','run','notice','log','view-note']) $(id).replaceChildren(); refresh();
  }
  source.onchange = () => { lastRender = ''; refresh(); };
  viewer.onchange = () => { openPreview(); refresh(); };
  new MutationObserver(follow).observe(root, {attributes: true, attributeFilter: ['data-dream-view']});
  document.addEventListener('visibilitychange', follow); window.addEventListener('dream:workspace-visibility', follow);
  window.addEventListener('dream:project-reset', reset);
  window.addEventListener('dream:session', () => {
    const s = window['DREAM_SESSION'], next = JSON.stringify([s?.session_id, s?.workspace]);
    if (session !== next) { session = next; reset(); }
  });
  follow();
})();
