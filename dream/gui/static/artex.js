/* DREAM-776 (the owner, 2026-11-27: [feedback]): the ARTEX page, in Dream's menu after
   Sleepwalk. One line: the name, what ARTEX is doing, Start or Stop; ARTEX's own page under it, the full width.
   Start points ARTEX at the model Dream has loaded (dream/artex.py); Dream never loads another. The first time, the
   folder of the ARTEX copy is asked for once. Nothing is polled unless this page shows. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const root = document.documentElement;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = String(text ?? ''); if (cls) n.className = cls; return n; };
  const page = el('section', undefined, 'dream-library ax');
  page.id = 'dream-artex-page'; page.hidden = true; page.setAttribute('aria-label', 'ARTEX');
  const bar = el('div', undefined, 'ax-bar');
  const name = el('h1', 'ARTEX', 'ax-name');
  const state = el('span', '', 'ax-state'); state.id = 'ax-state'; state.setAttribute('role', 'status');
  const go = el('button', 'Start', 'ax-go'); go.type = 'button'; go.id = 'ax-go'; go.hidden = true;
  bar.append(name, state, go);
  const problem = el('p', '', 'ax-problem'); problem.id = 'ax-problem'; problem.setAttribute('role', 'alert'); problem.hidden = true;
  const setup = el('form', undefined, 'ax-setup'); setup.id = 'ax-setup'; setup.hidden = true;
  const field = el('input', undefined, 'ax-folder'); field.type = 'text'; field.id = 'ax-folder';
  field.placeholder = 'Full path of your ARTEX folder (the one with docker-compose.yml)'; field.setAttribute('aria-label', 'ARTEX folder');
  const save = el('button', 'Save', 'ax-save'); save.type = 'submit';
  setup.append(field, save);
  const first = el('p', undefined, 'ax-first'); first.id = 'ax-first'; first.hidden = true;
  const token = el('code', '', 'ax-token'); token.id = 'ax-token';
  const copy = el('button', 'Copy', 'ax-copy'); copy.type = 'button';
  first.append(el('span', 'First time: ARTEX asks for a setup token. Here it is: '), token, copy);
  copy.addEventListener('click', async () => { try { await navigator.clipboard.writeText(token.textContent); copy.textContent = 'Copied'; } catch { getSelection().selectAllChildren(token); } });
  const frame = document.createElement('iframe'); frame.id = 'ax-page'; frame.className = 'ax-page'; frame.title = 'ARTEX'; frame.hidden = true;
  frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads');   // never allow-top-navigation: ARTEX cannot move Dream's page (the desktop window lets this frame load)
  page.append(bar, problem, setup, first, frame);
  document.querySelector('.split')?.append(page);

  async function ask(body) {
    const response = await fetch('/api/artex', body
      ? {method: 'POST', cache: 'no-store', headers: {'X-Dream-Token': TOKEN, 'Content-Type': 'application/json'}, body: JSON.stringify(body)}
      : {cache: 'no-store', headers: {'X-Dream-Token': TOKEN}});
    let answer = null;
    try { answer = await response.json(); } catch { /* said below */ }
    if (!response.ok) throw new Error(typeof answer?.error === 'string' && answer.error ? answer.error : 'Dream could not do that just now.');
    return answer;
  }
  let status = null, busy = '', timer = null;
  const say = text => { problem.textContent = text || ''; problem.hidden = !text; };
  function words(s) {
    if (busy) return busy;
    if (!s) return 'Looking…';
    if (!s.folder) return 'Choose the folder of your ARTEX copy.';
    if (s.running && s.page && !s.linked) return 'Running, but not on the model Dream has loaded: press Stop, then Start, to connect it';
    if (s.running && s.page) {
      const switched = s.model && s.uses && s.model !== s.uses ? ` · Dream now has ${s.model} loaded: Stop and Start to use it` : '';
      return `Running${s.uses ? ' · using ' + s.uses : ''}${switched}`;
    }
    if (s.running) return 'Starting…';
    return 'Stopped' + (s.model ? ` · Start uses ${s.model}, the model Dream has loaded` : ' · load a model in Dream first');
  }
  function render() {
    const s = status;
    state.textContent = words(s);
    setup.hidden = !s || !!s.folder;
    go.hidden = !s || !s.folder;
    go.textContent = s && s.running ? 'Stop' : 'Start';
    go.disabled = !!busy;
    const live = !!(s && s.running && s.page && s.url);
    if (live && frame.getAttribute('src') !== s.url) frame.setAttribute('src', s.url);
    frame.hidden = !live;
    first.hidden = !(live && s.setup_token);
    if (!first.hidden && token.textContent !== s.setup_token) { token.textContent = s.setup_token; copy.textContent = 'Copy'; }
  }
  const shown = () => !page.hidden && !document.hidden;
  function schedule() {
    clearTimeout(timer);
    if (shown()) timer = setTimeout(load, status && status.running && !status.page ? 2000 : 10000);
  }
  async function load() {
    try { status = await ask(); } catch (error) { say(error.message); }
    render(); schedule();
  }
  async function act(body, word) {
    busy = word; say(''); render();
    try { status = await ask(body); } catch (error) { say(error.message); }
    busy = ''; render(); schedule();
  }
  go.addEventListener('click', () => act({action: status && status.running ? 'stop' : 'start'}, status && status.running ? 'Stopping…' : 'Starting…'));
  setup.addEventListener('submit', event => { event.preventDefault(); act({action: 'folder', folder: field.value.trim()}, 'Saving…'); });

  function follow() {
    const on = root.dataset.dreamView === 'artex';
    if (on === !page.hidden) return;
    page.hidden = !on;
    if (on) load(); else clearTimeout(timer);
  }
  new MutationObserver(follow).observe(root, {attributes: true, attributeFilter: ['data-dream-view']});
  document.addEventListener('visibilitychange', () => { if (shown()) load(); else clearTimeout(timer); });
  follow();
})();
