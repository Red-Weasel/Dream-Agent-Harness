/* Sandman (DREAM-739): the owner's two switches and his list of helper models. This one module holds what the server
   says (/api/sandman) for the rail switch, the Settings tab and the desktop window, so they always agree. It only
   shows and saves the owner's choices; it never asks a model anything. */
(() => {
  'use strict';
  const TIP = 'Auto Sandman lets your main model ask your other models for help, or to check its work, without asking you first. Choose the helpers in Settings, Sandman.';
  const node = (tag, text, className) => {
    const el = document.createElement(tag);
    if(text !== undefined) el.textContent = text;
    if(className) el.className = className;
    return el;
  };

  // ------------------------------------------------------------------------------------------ what the server says
  let shot = null, loaded = false, wanted = false, stale = false, pending = 0, epoch = 0, reading = null, readAt = 0, problem = '';
  const listeners = new Set();
  // `pending`: a change is on its way to the server, or this page is reading again after being away. The desktop
  // window's switch waits for it to be false before it follows what this page says.
  const state = () => ({on: shot?.on === true, auto: shot?.auto === true, loaded, pending: pending > 0 || stale});
  function tell() { for(const fn of [...listeners]) { try { fn(state()); } catch(error) { console.error(error); } } }
  const usable = data => !!data && typeof data === 'object' && typeof data.on === 'boolean' && typeof data.auto === 'boolean' && Array.isArray(data.helpers);
  async function call(payload) {
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch('/api/sandman', {method:payload ? 'POST' : 'GET', cache:'no-store', signal:controller.signal,
        headers:{'X-Dream-Token':typeof TOKEN === 'string' ? TOKEN : '', ...(payload ? {'Content-Type':'application/json'} : {})},
        ...(payload ? {body:JSON.stringify(payload)} : {})});
      let data = null;
      try { data = await response.json(); } catch { /* said below */ }
      if(!response.ok || !usable(data)) throw new Error(typeof data?.error === 'string' && data.error ? data.error : 'Sandman settings are not available here.');
      return data;
    } catch(error) {
      if(error.name === 'AbortError') throw new Error('Dream took too long to answer. Try again.');
      if(error instanceof TypeError) throw new Error('Dream could not be reached. Try again.');
      throw error;
    } finally { clearTimeout(timer); }
  }
  // A read that began before a change was saved never replaces what that change returned.
  function refresh() {
    wanted = true;
    if(reading) return reading;
    const mine = epoch;
    reading = call().then(data => { if(mine === epoch) { shot = data; loaded = true; problem = ''; } },
      error => { if(mine === epoch) problem = error.message; })
      .then(() => { reading = null; readAt = Date.now(); tell(); return state(); });
    return reading;
  }
  // Never rejects: the answer says whether it was saved, and the server's own sentence when it was not.
  async function send(payload) {
    pending++; epoch++; tell();
    let said = {ok:true, error:''};
    try { shot = await call(payload); loaded = true; problem = ''; }
    catch(error) { problem = error.message; said = {ok:false, error:error.message}; }
    pending--; epoch++; tell();                       // a read still on its way began before this answer: it is dropped
    return {...state(), ...said};
  }
  // DREAM-745: what each signed-in account itself says is left of its limits (the reading the Accounts tab shows).
  // Read when the Sandman tab is opened, at most once a minute; the tab works without it.
  let limits = null, limitsAt = 0, limitsReading = false;
  async function readLimits() {
    if(limitsReading || Date.now() - limitsAt < 60000) return;
    limitsReading = true;
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 30000);
    try {
      const response = await fetch('/api/accounts/usage', {cache:'no-store', signal:controller.signal,
        headers:{'X-Dream-Token':typeof TOKEN === 'string' ? TOKEN : ''}});
      const data = response.ok ? await response.json() : null;
      limits = Array.isArray(data?.usage) ? data.usage.filter(row => row && typeof row.label === 'string' && Array.isArray(row.windows)) : [];
    } catch { limits = limits || []; }
    finally { clearTimeout(timer); limitsReading = false; limitsAt = Date.now(); tell(); }
  }
  const setAuto = on => send({action:'auto', on:on === true});
  const setOn = on => send({action:'on', on:on === true});
  function subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); }
  // Another window, the terminal or the model's own turn may have changed the switches: look again when this page
  // is looked at again and when a turn ends. Nothing runs on a timer.
  const lookAgain = () => { if(wanted && !document.hidden && Date.now() - readAt > 2000) refresh(); };
  document.addEventListener('visibilitychange', lookAgain);
  window.addEventListener('focus', lookAgain);
  window.addEventListener('dream:work-state', event => { if(event.detail?.working === false) lookAgain(); });
  // The desktop window shows one conversation's page at a time: the one brought to the front may have been away while
  // another changed the switch, so it reads again before it is believed.
  window.addEventListener('dream:workspace-visibility', event => {
    if(event.detail?.active !== true || !wanted) return;
    stale = true; refresh().then(() => { stale = false; tell(); });
  });

  // --------------------------------------------------------------------------------------------- the conversation
  // The two tools read as one plain line: what is happening, then the first line of what came back.
  const RUNNING = {sandman_advise:'Sandman · Advising…', sandman_verify:'Sandman · Checking the work…'};
  const bare = name => String(name || '').split('__').pop();
  const words = content => typeof content === 'string' ? content
    : Array.isArray(content) ? content.map(part => typeof part === 'string' ? part : typeof part?.text === 'string' ? part.text : '').join('\n') : '';
  function toolLine(name, result) {
    const running = RUNNING[bare(name)];
    if(!running) return null;
    if(result === undefined) return running;
    const first = words(result).trimStart().split('\n', 1)[0].trim();
    return first.startsWith('Sandman · ') ? first.slice(0, 300) : 'Sandman · Not asked';
  }
  const phase = name => RUNNING[bare(name)] ? 'Asking Sandman' : null;

  // ----------------------------------------------------------------------------------------------------- the rail
  let tip = null, tipTimer = 0;
  function showTip(anchor, text) {
    if(!tip) { tip = node('div', TIP); tip.id = 'dream-sandman-tip'; tip.setAttribute('role', 'tooltip'); tip.hidden = true; document.body.append(tip); }
    clearTimeout(tipTimer); tip.textContent = text || TIP; tip.hidden = false;
    const at = anchor.getBoundingClientRect(), box = tip.getBoundingClientRect(), gap = 8;
    let left = at.right + gap, top = at.top;
    if(left + box.width > innerWidth - gap) { left = Math.max(gap, Math.min(at.left, innerWidth - box.width - gap)); top = at.bottom + gap; }
    tip.style.left = Math.round(left) + 'px';
    tip.style.top = Math.round(Math.max(gap, Math.min(top, innerHeight - box.height - gap))) + 'px';
  }
  function hideTip() { clearTimeout(tipTimer); if(tip) { tip.hidden = true; tip.textContent = TIP; } }
  function railToggle() {
    const button = node('button', undefined, 'dream-nav-toggle dream-nav-sandman'), info = node('i', 'i', 'dream-nav-info');
    button.type = 'button'; button.id = 'dream-nav-sandman';
    button.setAttribute('aria-label', 'Auto Sandman'); button.setAttribute('aria-pressed', 'false');
    button.setAttribute('aria-describedby', 'dream-sandman-tip');
    info.setAttribute('aria-hidden', 'true');
    button.append(info, node('span', 'Auto Sandman'));
    showTip(button); hideTip();                       // the words exist for a screen reader before the first hover
    info.addEventListener('mouseenter', () => showTip(button));
    info.addEventListener('mouseleave', hideTip);
    button.addEventListener('focus', () => { if(button.matches(':focus-visible')) showTip(button); });
    button.addEventListener('blur', hideTip);
    button.addEventListener('keydown', event => { if(event.key === 'Escape') hideTip(); });
    button.onclick = async () => {
      hideTip();
      if(pending) return;
      const said = await setAuto(!state().auto);
      if(!said.ok) { showTip(button, said.error); tipTimer = setTimeout(hideTip, 6000); }
    };
    subscribe(now => button.setAttribute('aria-pressed', String(now.auto)));
    return button;
  }

  // ------------------------------------------------------------------------------------------- the Settings tab
  const panel = node('div', undefined, 'sm-panel'); panel.id = 'dream-sandman';
  let wordsTimer = 0, wordsDue = false;
  function mount() { const parent = document.getElementById('dc-sandman'); if(parent && !parent.contains(panel)) parent.append(panel); return !!parent; }
  const amount = n => { n = Number(n) || 0; const k = Math.round(n / 1000); return n >= 999500 ? String(Math.round(n / 100000) / 10) + 'M' : n >= 1000 ? k + 'K' : String(n); };
  const many = (n, word) => n.toLocaleString() + ' ' + word + (n === 1 ? '' : 's');
  const helperName = row => row.provider_label + ' · ' + row.model_label;
  // The list as it is saved: the server's rows, with any words the owner is still typing for a Custom role.
  function rowsNow() {
    return (shot?.helpers || []).map(row => {
      const typed = [...panel.querySelectorAll('.sm-words')].find(input => input.dataset.helper === row.id);
      return {provider:row.provider, model:row.model, on:row.on, role:row.role, role_text:typed ? typed.value : row.role_text, effort:row.effort};
    });
  }
  function save(rows, verifier) {
    if(pending) return Promise.resolve({...state(), ok:false, error:''});
    clearTimeout(wordsTimer); wordsDue = false;
    return send({action:'save', helpers:rows, verifier:verifier ?? shot?.verifier ?? ''});
  }
  function change(index, patch) { const rows = rowsNow(); Object.assign(rows[index], patch); return save(rows); }
  function move(index, by) { const rows = rowsNow(), [row] = rows.splice(index, 1); rows.splice(index + by, 0, row); return save(rows); }
  function remove(index) {
    const rows = rowsNow(), [gone] = rows.splice(index, 1);
    return save(rows, shot.verifier === gone.provider + ':' + gone.model ? '' : shot.verifier);
  }
  function switchButton(label, on, act, key) {
    const button = node('button', undefined, 'dc-switch'), knob = node('i');
    button.type = 'button'; button.setAttribute('role', 'switch'); button.setAttribute('aria-checked', String(on));
    button.setAttribute('aria-label', label); button.dataset.smKey = key;
    knob.setAttribute('aria-hidden', 'true'); button.append(knob, node('span', on ? 'On' : 'Off'));
    button.onclick = () => { if(!pending) act(); };
    return button;
  }
  function select(label, choices, value, act, key) {
    const box = document.createElement('select');
    box.setAttribute('aria-label', label); box.dataset.smKey = key;
    for(const [id, text] of choices) box.append(new Option(text, id));
    box.value = value; box.onchange = () => act(box.value);
    return box;
  }
  function field(title, control) { const label = node('label', title, 'sm-field'); label.append(control); return label; }
  function small(text, label, act, key, off) {
    const button = node('button', text, 'dc-quiet');
    button.type = 'button'; button.setAttribute('aria-label', label); button.title = label; button.dataset.smKey = key;
    button.disabled = !!off; button.onclick = () => { if(!pending) act(); };
    return button;
  }
  function switchLine(title, help, on, act, key) {
    const line = node('div', undefined, 'dc-row sm-line'), text = node('div', undefined, 'dc-grow'), note = node('p', help, 'dc-help');
    note.id = 'sm-help-' + key;
    text.append(node('h3', title), note);
    const button = switchButton(title, on, act, key); button.setAttribute('aria-describedby', note.id);
    line.append(text, button);
    return line;
  }
  function helperRow(row, index, count) {
    const name = helperName(row), line = node('div', undefined, 'sm-row');
    line.dataset.helper = row.id; line.dataset.state = row.state; line.setAttribute('role', 'listitem');
    line.append(switchButton(name, row.on, () => change(index, {on:!row.on}), 'on:' + row.id), node('span', name, 'sm-name'));
    line.append(field('Role', select('Role for ' + name, (shot.roles || []).map(role => [role.id, role.label]), row.role,
      value => change(index, {role:value}), 'role:' + row.id)));
    const efforts = Array.isArray(row.efforts) ? row.efforts : [];
    if(efforts.length) {
      const levels = [['', 'Default'], ...efforts.map(level => [level, level])];
      if(row.effort && !efforts.includes(row.effort)) levels.push([row.effort, row.effort]);
      line.append(field('Effort', select('Effort for ' + name, levels, row.effort || '', value => change(index, {effort:value}), 'effort:' + row.id)));
    } else line.append(node('span', undefined, 'sm-field'));
    const moves = node('span', undefined, 'sm-moves');
    moves.append(small('↑', 'Move ' + name + ' up', () => move(index, -1), 'up:' + row.id, index === 0),
      small('↓', 'Move ' + name + ' down', () => move(index, 1), 'down:' + row.id, index === count - 1),
      small('×', 'Remove ' + name, () => remove(index), 'remove:' + row.id));
    line.append(moves);
    if(row.role === 'custom') {
      const input = node('input', undefined, 'sm-words');
      input.type = 'text'; input.maxLength = 400; input.autocomplete = 'off'; input.value = row.role_text || '';
      input.placeholder = 'What this model is for, in your words';
      input.setAttribute('aria-label', 'What ' + name + ' is for'); input.dataset.helper = row.id; input.dataset.smKey = 'words:' + row.id;
      // Saved a moment after the field is left, so a click on another control is one save that carries these words too.
      input.onchange = () => {
        clearTimeout(wordsTimer); wordsDue = true;
        wordsTimer = setTimeout(function later() { if(pending) wordsTimer = setTimeout(later, 150); else save(rowsNow()); }, 250);
      };
      line.append(input);
    }
    if(row.state !== 'ready' && row.note) line.append(node('p', row.note, 'dc-help sm-note'));
    return line;
  }
  function render() {
    if(!panel.isConnected) return;
    const focused = panel.contains(document.activeElement) ? document.activeElement : null;
    const held = focused ? {key:focused.dataset.smKey, typed:focused.classList.contains('sm-words') ? focused.value : null} : null;
    const drafts = new Map([...panel.querySelectorAll('.sm-words')].map(input => [input.dataset.helper, input.value]));
    panel.replaceChildren();
    if(problem) { const notice = node('div', undefined, 'dc-notice dc-error sm-problem'); notice.setAttribute('role', 'alert'); notice.append(node('span', problem)); panel.append(notice); }
    if(!shot) { if(!problem) panel.append(node('p', 'Loading…', 'dc-help')); return; }
    const top = node('section', undefined, 'dc-section');
    top.append(switchLine('Sandman', 'Your main model may ask the models below for help by itself.', shot.on, () => setOn(!shot.on), 'on'),
      switchLine('Auto Sandman', 'Calls go without asking you. When this is off, Dream asks you to allow each call.', shot.auto, () => setAuto(!shot.auto), 'auto'));
    const helpers = node('section', undefined, 'dc-section'), list = node('div', undefined, 'sm-list');
    list.setAttribute('role', 'list'); list.setAttribute('aria-label', 'Helpers');
    shot.helpers.forEach((row, index) => list.append(helperRow(row, index, shot.helpers.length)));
    helpers.append(node('h3', 'Helpers'), node('p', 'Asked in this order.', 'dc-help'), list);
    const listed = new Set(shot.helpers.map(row => row.id)), choices = [];
    for(const account of shot.providers || []) if(account.signed_in) for(const model of account.models || [])
      if(!listed.has(account.key + ':' + model.id)) choices.push([account.key + ':' + model.id, account.label + ' · ' + model.label]);
    const add = select('Add a model', [['', choices.length ? 'Choose a model…' : 'Every model you can use is already a helper'], ...choices], '', value => {
      const cut = value.indexOf(':');
      if(cut > 0) save([...rowsNow(), {provider:value.slice(0, cut), model:value.slice(cut + 1), on:true, role:'anything', role_text:'', effort:''}]);
    }, 'add');
    add.id = 'sm-add'; add.disabled = !choices.length;
    helpers.append(field('Add a model', add));
    for(const account of shot.providers || []) if(!account.signed_in)
      helpers.append(node('p', account.label + (account.key === 'machx' ? ' · no model loaded' : ' · not signed in'), 'dc-help sm-out'));
    const check = node('section', undefined, 'dc-section');
    const verifier = select('Check finished work with', [['', 'Dream picks'], ...shot.helpers.map(row => [row.id, helperName(row)])], shot.verifier || '',
      value => save(rowsNow(), value), 'verifier');
    verifier.id = 'sm-verifier';
    check.append(field('Check finished work with', verifier));
    const used = node('section', undefined, 'dc-section sm-used'), days = Number(shot.usage_days) || 7;
    // DREAM-746 (the owner: [feedback]): usage
    // is one card for each account, in the style of his picture (a logo and a name, a small badge, a thin bar). A
    // card holds what the account itself says is left of its limit, and under it what each of its models used in
    // the week and since counting began. Then the total that never resets.
    const LOGOS = {anthropic:'claude', codex:'codex', grok:'grok', antigravity:'gemini', gemini:'gemini'};
    const logoOf = (key, name) => {
      if(LOGOS[key]) {
        const logo = document.createElement('img');
        logo.src = '/assets/provider-logos/' + LOGOS[key] + '.svg'; logo.alt = ''; logo.width = 18; logo.height = 18; logo.className = 'sm-card-logo';
        return logo;
      }
      const letter = node('span', (String(name).trim()[0] || '?').toUpperCase(), 'sm-card-logo sm-card-letter');
      letter.setAttribute('aria-hidden', 'true');
      return letter;
    };
    const barOf = percent => {
      const bar = node('span', undefined, 'sm-usage-bar'), fill = node('i');
      fill.style.width = Math.max(0, Math.min(100, percent)) + '%';
      bar.append(fill); bar.setAttribute('aria-hidden', 'true');
      return bar;
    };
    const levelOf = left => left === null ? 'none' : left <= 15 ? 'low' : left <= 35 ? 'mid' : 'ok';
    const when = iso => { const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}); };
    const keyOf = id => { const key = String(id || '').split(':')[0]; return key === 'gemini' ? 'antigravity' : key; };
    const ever = new Map((shot.usage_all || []).map(row => [row.id, row]));
    const names = new Map((shot.providers || []).map(p => [p.key, p.label]));
    const accounts = new Map();
    const accountOf = key => { if(!accounts.has(key)) accounts.set(key, {label:names.get(key) || key, use:null, rows:[]}); return accounts.get(key); };
    for(const use of limits || []) if(use.state !== 'signed_out') { const held = accountOf(use.provider); held.use = use; held.label = use.label; }
    for(const row of shot.usage || []) accountOf(keyOf(row.id)).rows.push(row);

    used.append(node('h3', 'Usage'));
    used.append(node('p', 'By account: what is left before its limit, and what each model used in the last ' + (days === 1 ? 'day' : days + ' days'), 'dc-help sm-cards-title'));
    const grid = node('div', undefined, 'sm-cards sm-accounts');
    for(const [key, held] of accounts) {
      const box = node('div', undefined, 'sm-card sm-account'), top = node('div', undefined, 'sm-card-top'), use = held.use;
      box.dataset.account = key;
      top.append(logoOf(key, held.label), node('span', held.label, 'sm-card-name'));
      // What the account itself says is left: one line and bar for each family of limits, its longest (weekly) window.
      const longest = new Map();
      if(use && use.state === 'ready') for(const w of use.windows) {
        if(!w || typeof w.left_percent !== 'number') continue;
        const before = longest.get(w.group || '');
        if(!before || (Number(w.window_minutes) || 0) > (Number(before.window_minutes) || 0)) longest.set(w.group || '', w);
      }
      let lowest = null;
      const limitLines = [];
      for(const w of longest.values()) {
        const pct = Math.max(0, Math.min(100, Math.round(w.left_percent))), reset = w.resets_at ? when(w.resets_at) : '';
        lowest = lowest === null ? pct : Math.min(lowest, pct);
        const line = node('div', undefined, 'sm-limit');
        line.dataset.level = levelOf(pct);
        line.append(node('p', [longest.size > 1 ? (w.group || 'Other') : '', longest.size > 1 ? pct + '% left' : '',
          /limit/i.test(w.label || '') ? w.label : (w.label || 'Its') + ' limit', reset ? 'resets ' + reset : ''].filter(Boolean).join(' · '), 'sm-card-sub'), barOf(100 - pct));
        limitLines.push(line);
      }
      const badge = node('span', lowest !== null ? lowest + '% left' : use ? 'No reading' : key === 'machx' ? 'On this computer' : 'No limit reading', 'sm-card-badge');
      box.dataset.level = levelOf(lowest);
      top.append(badge);
      box.append(top, ...limitLines);
      if(use && use.state !== 'ready') box.append(node('p', use.error || 'This account did not report its limits.', 'sm-card-sub sm-card-said'));
      if(use && use.limit_reached) box.append(node('p', 'A limit is reached now.', 'sm-card-sub sm-card-said'));
      // What each of its models used: its share of all tokens counted this week, how it was used, tokens in and out.
      const models = node('div', undefined, 'sm-card-models');
      for(const row of held.rows) {
        const parts = [], turns = Number(row.turns) || 0, asks = Number(row.asks) || 0, jobs = Number(row.jobs) || 0;
        if(turns > 0) parts.push(many(turns, 'turn'));
        if(asks > 0 || (jobs === 0 && turns === 0)) parts.push(many(asks, 'ask'));
        if(jobs > 0) parts.push(many(jobs, 'job'));
        parts.push(amount(row.tokens_in) + ' in', amount(row.tokens_out) + ' out');
        const all = ever.get(row.id);
        if(all && Number(all.tokens) > Number(row.tokens)) parts.push(amount(all.tokens) + ' all time');
        const share = Math.round((Number(row.share) || 0) * 100), line = node('div', undefined, 'sm-model'), head = node('div', undefined, 'sm-model-top');
        head.append(node('span', String(row.label || row.id), 'sm-model-name'), node('span', (share < 1 && row.tokens ? '<1' : share) + '%', 'sm-model-share'));
        line.append(head, node('p', parts.join(' · '), 'sm-model-sub'), barOf(Math.max(share, row.tokens ? 1 : 0)));
        models.append(line);
      }
      if(!held.rows.length) models.append(node('p', 'No tokens counted in the last ' + (days === 1 ? 'day' : days + ' days') + '.', 'sm-model-sub sm-model-none'));
      box.append(models);
      grid.append(box);
    }
    if(grid.children.length) used.append(grid, node('p', 'A percentage on a model is its share of all the tokens Dream counted. Turns are your own conversations; asks are Sandman calls. '
      + 'What is left is each account\'s own figure; every limit is in Settings, Accounts.', 'dc-help sm-usage-note'));
    else used.append(node('p', 'Nothing yet.', 'dc-help sm-usage'));
    if(limits === null) used.append(node('p', 'Reading your accounts\' limits…', 'dc-help sm-limit-note'));

    // The total that never resets.
    const life = shot.lifetime || {};
    if(Number(life.tokens) > 0) {
      const since = Number(life.since) > 0 ? new Date(life.since * 1000).toLocaleDateString([], {day:'numeric', month:'short', year:'numeric'}) : '';
      const all = node('div', undefined, 'sm-card sm-lifetime'), top = node('div', undefined, 'sm-card-top');
      const mark = document.createElement('img');
      mark.src = '/assets/dream-mark.svg'; mark.alt = ''; mark.width = 22; mark.height = 22; mark.className = 'sm-card-logo';
      top.append(mark, node('span', 'All time through Dream', 'sm-card-name'), node('span', 'never resets', 'sm-card-badge'));
      all.append(top, node('p', amount(life.tokens) + ' tokens', 'sm-lifetime-total'),
        node('p', [amount(life.tokens_in) + ' in', amount(life.tokens_out) + ' out', many(Number(life.models) || 0, 'model'), since ? 'counted since ' + since : ''].filter(Boolean).join(' · '), 'sm-card-sub'));
      used.append(all);
    }
    panel.append(top, helpers, check, used);
    // What the owner was typing, and where he was, survive a redraw.
    for(const input of panel.querySelectorAll('.sm-words')) if(wordsDue && drafts.has(input.dataset.helper)) input.value = drafts.get(input.dataset.helper);
    if(held?.key) {
      const [kind, ...rest] = held.key.split(':'), id = rest.join(':'), other = {up:'down', down:'up', remove:'add'}[kind];
      const find = key => [...panel.querySelectorAll('[data-sm-key]')].find(el => el.dataset.smKey === key && !el.disabled);
      const again = find(held.key) || (other && find(other === 'add' ? 'add' : other + ':' + id));
      if(again) { if(held.typed !== null && again.classList.contains('sm-words')) again.value = held.typed; again.focus({preventScroll:true}); }
    }
  }
  subscribe(render);
  window.addEventListener('dream:sandman-open', () => { if(mount()) { render(); refresh(); readLimits(); } });

  // DREAM-746: Dream's own count, for the Accounts tab's cards: per model for the week and for all time, and the total.
  const usage = () => shot ? {week:shot.usage || [], all:shot.usage_all || [], lifetime:shot.lifetime || null, days:Number(shot.usage_days) || 7} : null;
  window.DreamSandman = Object.freeze({state, refresh, setAuto, setOn, subscribe, railToggle, toolLine, phase, usage, tip:TIP});
  // The rail and the desktop window show the switch from the start; the plain page reads when the tab is opened.
  if(typeof COMPANION !== 'undefined' && COMPANION) refresh();
})();
