/* Bots (DREAM-299): your bots, one conversation each, and each bot's details: the files it follows, its engine and
   its picture. Phase 0 draws the sample bots in bots-sample.js and keeps every change in this page. Everything the
   owner does goes through act(); DREAM-300 points it at the bot runner. */
(() => {
  'use strict';
  const D = window.DreamBotsSample, START = D.start || {}, transport = window.DreamBotsTransport;
  const root = document.getElementById('dream-bots');
  const el = (tag, text, attrs = {}) => {const n = document.createElement(tag); if(text !== null && text !== undefined) n.textContent = text;
    for(const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n;};
  const btn = (text, fn, attrs = {}) => {const b = el('button', text, {type: 'button', ...attrs}); b.onclick = fn; return b;};
  const NS = 'http://www.w3.org/2000/svg';
  const svg = (tag, attrs) => {const n = document.createElementNS(NS, tag); for(const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n;};
  const PATH = {plus: 'M12 5v14M5 12h14', search: 'M11 18a7 7 0 1 1 0-14 7 7 0 0 1 0 14zM20 20l-4-4', x: 'M6 6l12 12M18 6 6 18',
    back: 'M15 6l-6 6 6 6', next: 'M9 6l6 6-6 6', down: 'M6 9l6 6 6-6', send: 'M12 19V5M6 11l6-6 6 6', file: 'M7 3h7l5 5v13H7zM14 3v5h5',
    clock: 'M12 7v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0', expand: 'M4 10V4h6M20 14v6h-6M4 4l6 6M20 20l-6-6',
    folder:'M3 7h7l2 2h9v11H3zM3 7V4h6l3 3', copy:'M8 8h12v13H8zM4 16H2V2h12v3', trash:'M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7', shield:'M12 2l8 4v6c0 5-8 10-8 10S4 17 4 12V6z', people:'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M2 21v-3a7 7 0 0 1 14 0v3M17 4a4 4 0 0 1 0 7M19 15a5 5 0 0 1 3 5',
    collapse: 'M10 4v6H4M14 20v-6h6M10 10 4 4M14 14l6 6', check: 'M5 12l5 5 9-10',
    chip: 'M8 8h8v8H8zM5 10h3M5 14h3M16 10h3M16 14h3M10 5v3M14 5v3M10 16v3M14 16v3', plug: 'M9 3v4M15 3v4M6 7h12v3a6 6 0 0 1-12 0zM12 16v5',
    gear: 'M9.95 5.31L10.17 2.58L13.83 2.58L14.05 5.31A7 7 0 0 1 16.77 6.88L19.25 5.7L21.08 8.87L18.82 10.43A7 7 0 0 1 18.82 13.57L21.08 15.13' +
      'L19.25 18.3L16.77 17.12A7 7 0 0 1 14.05 18.69L13.83 21.42L10.17 21.42L9.95 18.69A7 7 0 0 1 7.23 17.12L4.75 18.3L2.92 15.13L5.18 13.57' +
      'A7 7 0 0 1 5.18 10.43L2.92 8.87L4.75 5.7L7.23 6.88A7 7 0 0 1 9.95 5.31zM14.6 12a2.6 2.6 0 1 1-5.2 0 2.6 2.6 0 0 1 5.2 0'};
  function icon(name, size = 16){
    const s = svg('svg', {viewBox: '0 0 24 24', width: size, height: size, fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8',
      'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true'});
    s.append(svg('path', {d: PATH[name]})); return s;
  }

  // Pictures: each bot has one of twelve kinds, and the whole page draws them in one style (state.style): the owner's cloud
  // companions (clouds/<kind>.png) or a ring from Dream's eclipse in that kind's colours.
  const RINGS = {spark: ['#ffe2a3', '#f5b04a', '#ff6a3d'], echo: ['#ffd0e6', '#f0609e', '#a77bff'], nova: ['#cfc8ff', '#7c6cff', '#2f7dff'],
    wisp: ['#d4fff2', '#6fe3c1', '#2ba6c4'], dream: ['#ffffff', '#e4dcff', '#a08cff'], gronk: ['#efffc7', '#a8e05f', '#4c8f2a'],
    ember: ['#ffdf9d', '#ff843d', '#b82e28'], sage: ['#f5f1be', '#b5d299', '#6b9670'], frost: ['#ffffff', '#bbdcff', '#8299e5'],
    tempest: ['#ccf5ff', '#5acdf0', '#31568c'], aurora: ['#fff1d3', '#e9a9d4', '#88d4c6'], dusk: ['#ffd28a', '#d77884', '#724b83']};
  const NAMES = {spark: 'Spark', echo: 'Echo', nova: 'Nova', wisp: 'Wisp', dream: 'Dream', gronk: 'Gronk', ember: 'Ember', sage: 'Sage', frost: 'Frost', tempest: 'Tempest', aurora: 'Aurora', dusk: 'Dusk'};
  const KINDS = Object.keys(RINGS);
  let uid = 0;
  function ring(kind){
    const [light, mid, deep] = RINGS[kind], n = ++uid, s = svg('svg', {viewBox: '0 0 48 48', width: '100%', height: '100%', 'aria-hidden': 'true'});
    const defs = svg('defs', {}), halo = svg('radialGradient', {id: 'bt-h' + n}), edge = svg('linearGradient', {id: 'bt-r' + n, x1: '0', y1: '0', x2: '1', y2: '1'});
    for(const [o, c, a] of [['0', mid, '0'], ['.6', mid, '0'], ['.76', mid, '.55'], ['1', deep, '0']]) halo.append(svg('stop', {offset: o, 'stop-color': c, 'stop-opacity': a}));
    for(const [o, c] of [['0', light], ['.5', mid], ['1', deep]]) edge.append(svg('stop', {offset: o, 'stop-color': c}));
    defs.append(halo, edge);
    s.append(defs, svg('circle', {class: 'bt-halo', cx: 24, cy: 24, r: 23, fill: `url(#bt-h${n})`}), svg('circle', {class: 'bt-disc', cx: 24, cy: 24, r: 15}),
      svg('circle', {cx: 24, cy: 24, r: 15, fill: 'none', stroke: `url(#bt-r${n})`, 'stroke-width': '3.4'}),
      svg('circle', {class: 'bt-arc', cx: 24, cy: 24, r: 15, fill: 'none', stroke: light, 'stroke-width': '3.4', 'stroke-linecap': 'round', 'stroke-dasharray': '9 86'}),
      svg('ellipse', {cx: 20, cy: 23.5, rx: 1.8, ry: 2.5, fill: light}), svg('ellipse', {cx: 28, cy: 23.5, rx: 1.8, ry: 2.5, fill: light}));
    return s;
  }
  // Each place keeps its picture node across redraws (one per slot, such as 'row:scout'), and only what changed (status,
  // kind or style) is updated in it, so a redraw never reloads a cloud or restarts a ring.
  const pics = new Map();
  function picture(kind, size, status, slot, style){   // style: a fixed 'clouds' or 'rings' (Settings' samples), else the page's
    let k = pics.get(slot);
    if(!k){k = {node: el('span', null, {'aria-hidden': 'true'}), flag: el('i'), art: {}, cur: null}; pics.set(slot, k);}
    const p = k.node;
    k.kind = p.dataset.kind = KINDS.includes(kind) ? kind : 'spark';
    k.style = style || null;
    p.className = 'bt-pic' + (status && status !== 'idle' ? ' ' + status : '');
    p.style.width = p.style.height = size + 'px';
    dress(k);
    if(status === 'needs' || status === 'failed'){k.flag.className = 'bt-flag ' + status; p.append(k.flag);} else k.flag.remove();
    return p;
  }
  function dress(k){   // the art for the kind in the slot's style (else the page's), made once per slot and kept
    const style = k.style || state.style, want = k.kind + ':' + style;
    const art = k.art[want] || (k.art[want] = style === 'clouds' ? el('img', null, {src: 'clouds/' + k.kind + '.png', alt: ''}) : ring(k.kind));
    if(k.cur !== art){if(k.cur) k.cur.replaceWith(art); else k.node.prepend(art); k.cur = art;}
  }
  const picName = kind => NAMES[kind] + (state.style === 'clouds' ? ' cloud' : ' ring');

  // The data, checked where it enters: unknown pictures, engines, marks and states, and missing fields, never reach the
  // drawing code. DREAM-300 passes the runner's updates through the same checks.
  const STATES = ['idle', 'working', 'needs', 'failed'];
  const str = (v, fallback = '') => typeof v === 'string' ? v : fallback;
  const int = (v, lo, hi, fallback) => Number.isInteger(v) && v >= lo && v <= hi ? v : fallback;
  const PREFERENCE_DEFAULTS = {theme:'dark',accent:'gold',stream_replies:true,show_tool_activity:true,
    ask_before_external_email:true,ask_before_purchases:true,flag_unexpected_actions:true};
  function preferences(value){
    const out = {...PREFERENCE_DEFAULTS};
    for(const key of Object.keys(out)){
      if(key === 'theme' && ['dark','light','system'].includes(value?.[key])) out[key] = value[key];
      else if(key === 'accent' && ['gold','black'].includes(value?.[key])) out[key] = value[key];
      else if(typeof out[key] === 'boolean' && typeof value?.[key] === 'boolean') out[key] = value[key];
    }
    return out;
  }
  D.preferences = preferences(D.preferences);
  const systemTheme = matchMedia('(prefers-color-scheme: light)');
  function appearance(){
    root.dataset.theme = D.preferences.theme === 'system' ? (systemTheme.matches ? 'light' : 'dark') : D.preferences.theme;
    root.dataset.accent = D.preferences.accent;
  }
  systemTheme.addEventListener('change', appearance);
  const MARKS = ['claude', 'codex', 'grok', 'gemini'];   // the provider logos Dream ships
  const READ_ONLY = [['plan', 'Read-only', 'Read-only']];
  // A bot whose engine this page does not know: named as such and read-only, never quietly another engine.
  const UNKNOWN = {id: 'unknown', label: 'Unknown engine', mark: null, ready: false};
  for(const e of D.ENGINES){
    e.label = str(e.label) || e.id; if(!MARKS.includes(e.mark)) e.mark = null;
    if(!e.ready) e.reason = str(e.reason) || e.label + ': not ready';
    if(!D.PERMISSIONS[e.id]?.length) D.PERMISSIONS[e.id] = READ_ONLY;
  }
  D.PERMISSIONS.unknown = READ_ONLY;
  // Models: each engine has a default (Settings > Models), and a bot may pick its own until its engine changes. A thinking
  // Saved selections are preserved verbatim; only explicit edits change effort.
  const THINKING = {off: 'Off', minimal: 'Minimal', low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max', ultra: 'Ultra'};
  const catalogs=new Map(),catalogReads=new Map();
  const modelRows=engineId=>transport?(catalogs.get(engineId)?.models||[]).map(row=>
    [row.id,row.label||row.id,row.efforts||[],engineId==='copilot'&&row.suggested]):D.MODELS[engineId]?.choices||[];
  const choicesFor=engineId=>modelRows(engineId).filter(([, , , unavailable])=>!unavailable);
  const modelOf = (engineId, id) => choicesFor(engineId).find(([m]) => m === id) || null;
  async function loadModelCatalog(engineId,refresh=false){
    if(!transport||engineId==='local'||engineId==='unknown'||catalogReads.has(engineId))return;
    if(!refresh&&catalogs.has(engineId))return;
    const ticket={};catalogReads.set(engineId,ticket);
    // Don't keep a previously selectable list while its authentication is being checked.
    catalogs.delete(engineId);
    if(refresh)render();
    try{const result=await window.DreamModelCatalog.read(engineId,'shared',refresh,transport.catalogRequest);
      if(catalogReads.get(engineId)===ticket){
        catalogs.set(engineId,result);
        if(refresh&&['ready','cached','empty'].includes(result.state)){
          try{await transport.refresh();}catch{/* Keep the catalog if the separate state read fails. */}
        }
      }
    }catch(error){if(catalogReads.get(engineId)===ticket)catalogs.set(engineId,{state:'error',models:[],error:error.message});}
    finally{if(catalogReads.get(engineId)===ticket){catalogReads.delete(engineId);render();}}
  }
  function catalogControls(parent,engineId){
    if(!transport||engineId==='local'||engineId==='unknown')return;
    if(!catalogs.has(engineId)&&!catalogReads.has(engineId))queueMicrotask(()=>loadModelCatalog(engineId));
    const refresh=btn(catalogReads.has(engineId)?'Loading models…':'Refresh models',()=>loadModelCatalog(engineId,true),{class:'bt-pill','aria-label':'Refresh '+engine(engineId).label+' models','data-key':'catalog:'+engineId});
    refresh.disabled=catalogReads.has(engineId);parent.append(refresh);
  }
  // Retained configuration is not evidence that a model is still in the catalog.
  // Add a view-only disabled option; never add it to the eligible choices.
  function modelOptions(engineId, id){
    const rows = modelRows(engineId);
    return id && !rows.some(([model]) => model === id) ? [...rows, [id, id + ' · configured, not in catalog', [], true]] : rows;
  }
  function modelProvenance(engineId, id){
    const data=catalogs.get(engineId);
    const note=catalogReads.has(engineId)?'Loading model catalog…':window.DreamModelCatalog.describe(data,id);
    return el('p',note,{class:'bt-help bt-model-source','data-model':id||'',role:'status'});
  }
  for(const e of [...D.ENGINES, UNKNOWN]){const m = D.MODELS[e.id] = {signed: false, ...D.MODELS[e.id]};
    m.choices = (Array.isArray(m.choices) ? m.choices : []).filter(ch => Array.isArray(ch) && typeof ch[0] === 'string')   // [id, label, levels]
      .map(([id, label, levels]) => [id, str(label) || id, Array.isArray(levels) ? levels : []]);
    m.model = str(m.model) || null;
    m.effort = str(m.effort) || null;}
  // A bot without a known picture gets the least used one that is not its neighbour's, so bots side by side differ.
  function pickKind(avoid){
    const used = k => D.bots.filter(b => b.picture === k).length;
    return KINDS.filter(k => !avoid.includes(k)).sort((a, b) => used(a) - used(b))[0];
  }
  let mid = 0;
  // A request's answers: [the button, what the card says after it]. During a routine Always allow is never offered.
  const APPROVE = {allow: ['Allow once', 'Allowed once'], always: ['Always allow', 'Always allowed'], deny: ['Deny', 'Denied']};
  function stampIds(list){   // each message gets an id and a version for patching, and the fields its card reads
    for(const m of list){
      m.id = m.id || 'm' + (++mid); m.v = m.v || 0;
      if(m.t === 'choice'){m.options = Array.isArray(m.options) ? m.options : []; m.picked = typeof m.picked === 'string' ? m.picked : int(m.picked, 0, m.options.length - 1, null);}
      if((m.t === 'approval' || m.t === 'proposal') && typeof m.state !== 'string') m.state = 'pending';
      if(m.t === 'proposal'){m.line = str(m.line); m.heading = str(m.heading);}   // text, so its card shows exactly what Apply writes
      if(m.t === 'approval'){
        m.tool = str(m.tool) || 'Run a command'; m.folder = str(m.folder); m.command = str(m.command); m.detail = str(m.detail);
        const known = (Array.isArray(m.actions) ? m.actions : []).filter(a => APPROVE[a] && !(a === 'always' && m.from === 'routine'));
        m.actions = known.length ? [...new Set(known)] : m.from === 'routine' ? ['allow', 'deny'] : ['allow', 'always', 'deny'];
      }
    }
  }
  const EVERY = ['day', 'weekdays', 'week', 'month', 'hours'];
  const versionsOf = v => Array.isArray(v) ? v.filter(x => typeof x?.at === 'string' && typeof x?.text === 'string') : [];   // [{at, text}]
  function normalize(b, i){
    b.id = str(b.id) || 'bot-' + (i + 1);   // its own row, chat and drafts, even when the runner sent no id
    b.name = str(b.name).trim() || 'Unnamed bot'; b.label = str(b.label);
    b.instructions = str(b.instructions); b.memory = str(b.memory);
    b.picture = KINDS.includes(b.picture) ? b.picture : pickKind([D.bots[i - 1]?.picture, D.bots[i + 1]?.picture]);
    b.status = STATES.includes(b.status) ? b.status : 'idle';
    b.notify = !!b.notify; b.canSave = !!b.canSave;   // a switch is on or off; saving memories stays off unless it was turned on
    for(const k of ['messages', 'files', 'skills', 'routines', 'apps']) if(!Array.isArray(b[k])) b[k] = [];
    b.files = b.files.filter(f => f && typeof f === 'object').map(f => ({...f, name: str(f.name) || 'Unnamed file', size: str(f.size)}));
    b.saved = {instructions: '', memory: '', ...(b.saved || {})};
    const given = b.versions && typeof b.versions === 'object' ? b.versions : {};
    b.versions = {instructions: versionsOf(given.instructions), memory: versionsOf(given.memory)};
    b.undo = {instructions: null, memory: null, ...(b.undo || {})};
    b.skills.forEach((s, n) => {   // each SKILL.md keeps a saved line, versions and an undo on the bot, as 'skill:<id>'
      s.id = str(s.id) || 'skill-' + (n + 1); s.name = str(s.name) || 'Skill'; s.use = str(s.use); s.text = str(s.text); s.on = !!s.on;
      const file = 'skill:' + s.id; b.saved[file] = str(s.saved); b.versions[file] = versionsOf(s.versions); b.undo[file] = null;
    });
    b.routines.forEach((r, n) => {   // Sleepwalk's trigger: days 0 (Monday) to 6, a day 1 to 31 (31: the month's last), every 1 to 24 hours
      r.id = str(r.id) || 'routine-' + (n + 1); r.name = str(r.name) || 'Routine'; r.instruction = str(r.instruction);
      r.every = EVERY.includes(r.every) ? r.every : 'day'; r.at = /^([01]\d|2[0-3]):[0-5]\d$/.test(r.at) ? r.at : '09:00'; r.tz = str(r.tz) || 'UTC';
      r.days = [...new Set(Array.isArray(r.days) ? r.days.filter(d => int(d, 0, 6, null) !== null) : [])].sort((x, y) => x - y);
      if(r.every === 'week' && !r.days.length) r.days = [0];
      r.day = int(r.day, 1, 31, 1); r.n = int(r.n, 1, 24, 3); r.on = !!r.on; r.next = str(r.next) || null;
      r.runs = Array.isArray(r.runs) ? r.runs : [];
    });
    if(!D.ENGINES.some(e => e.id === b.engine)) b.engine = 'unknown';
    if(!D.PERMISSIONS[b.engine].some(([v]) => v === b.permission)) b.permission = D.PERMISSIONS[b.engine][0][0];
    b.model = str(b.model?.id) ? {id: b.model.id, effort: str(b.model.effort) || null} : null;
    stampIds(b.messages);
  }
  D.bots.forEach(normalize);
  D.groups.forEach((g, i) => {g.id = str(g.id) || 'group-' + (i + 1); g.name = str(g.name).trim() || 'Group chat';
    g.members = (Array.isArray(g.members) ? g.members : []).filter(id => D.bots.some(b => b.id === id));
    g.status = STATES.includes(g.status) ? g.status : 'idle'; g.messages = Array.isArray(g.messages) ? g.messages : []; stampIds(g.messages);});
  const engine = id => D.ENGINES.find(e => e.id === id) || UNKNOWN;
  const bot = id => D.bots.find(b => b.id === id) || null;
  const group = id => D.groups.find(g => g.id === id) || null;
  const members = g => g.members.map(bot).filter(Boolean);   // only the bots still there
  const busy = c => c.status === 'working' || c.status === 'needs';
  const PENDING = ['approval', 'proposal', 'choice', 'changed', 'setup'];
  const pending = m => PENDING.includes(m.t) && (m.t === 'choice' ? m.picked === null && !m.closed : m.state === 'pending');
  const plural = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');

  const VIEWS = ['home', 'engine', 'instructions', 'memory', 'files', 'skills', 'skill', 'routines', 'routine', 'permission', 'apps', 'picture', 'computer', 'new'];
  const WIDE = ['instructions', 'memory', 'skill', 'routine', 'new'];   // the views that can take the chat's room
  const PREFS = {general: 'General', models: 'Models', apps: 'Apps', usage: 'Usage'}, isPrefs = v => Object.keys(PREFS).includes(v);
  const WKEY = 'dream-bots-panel-width', PKEY = 'dream-bots-pictures';   // this viewer's panel width and Bot pictures choice
  const MOTION_KEY = 'dream-bots-motion';
  let motionPaused = false;
  try{motionPaused = localStorage.getItem(MOTION_KEY) === 'paused';}catch{}
  root.dataset.motion = motionPaused ? 'paused' : 'running';
  const savedWidth = () => {try{return +localStorage.getItem(WKEY) || 400;}catch{return 400;}};
  const savedStyle = () => {try{const v = localStorage.getItem(PKEY); return v === 'clouds' || v === 'rings' ? v : null;}catch{return null;}};
  const first = START.group && group(START.group) ? {kind: 'group', id: START.group}
    : {kind: 'bot', id: START.bot && bot(START.bot) ? START.bot : D.bots[0]?.id};
  const freshBot = (engine = 'claude') => ({name: '', instructions: '', engine, model: null, effort: null});
  const state = {sel: first, pane: START.pane === 'list' ? 'list' : 'chat', item: Math.max(0, parseInt(START.item, 10) || 0), wide: false,
    panel: START.newBot ? 'new' : START.settings ? (VIEWS.includes(START.settings) ? START.settings : 'home') : null,
    width: savedWidth(), edits: {}, fresh: freshBot(), pendingEngine: null, pendingPerm: null,
    search: null, focus: null, versions: null, scrollEnd: false, restored: null, removed: null, reveal: null, routineDrafts: {},
    style: D.style === 'rings' ? 'rings' : savedStyle() || 'clouds',   // ?style=rings (a screenshot switch), else this viewer's choice
    prefs: isPrefs(START.prefs) ? START.prefs : null, prefsFrom: null, addServer: null, review: null,
    preferenceSaving:false,preferenceError:'',modelQueries:{},providerQuery:'',limitDrafts:{},limitSaving:{},limitErrors:{},limitSaved:{},catalogRefreshing:{},catalogErrors:{}};
  const current = () => state.sel.kind === 'group' ? group(state.sel.id) : bot(state.sel.id);
  if(current()) current().unread = false;

  // What a row says: what needs the owner first (what blocks the bot's work before what can wait), then what the bot is
  // doing, then the last thing said, with who said it when that was not the bot itself.
  const ASK = {approval: 'run a command', proposal: 'a change to its instructions', choice: 'a question', changed: 'a file change'};
  const URGENT = ['approval', 'choice', 'proposal', 'changed'];
  const said = (m, c) => m.who === 'you' ? 'You: ' : m.who === 'bot' || m.who === c.id ? '' : (bot(m.who)?.name || 'Unknown sender') + ': ';
  function lineFor(c){
    if(c.messages.some(m => m.t === 'recovery')) return 'Needs attention: interrupted work';
    const open = URGENT.map(t => c.messages.find(m => m.t === t && pending(m))).find(Boolean);
    if(open) return 'Needs you: ' + ASK[open.t];
    if(c.status === 'working') return 'Working…';
    if(c.status === 'failed') return c.line || 'Stopped';
    const last = [...c.messages].reverse().find(m => m.t === 'msg');
    return last ? said(last, c) + last.text : (c.line || '');
  }
  function rowTime(c){
    let day = null, at = '';
    for(const m of c.messages){if(m.t === 'day') day = m.text; else if(m.at) at = m.at;}
    return day && day !== 'Today' ? day : at;
  }
  function settle(c){
    if(!c || state.sel.kind === 'group' && c === current() && !c.engine) return;
    const open = c.messages.some(pending);
    if(open && c.status !== 'failed') c.status = 'needs';
    else if(!open && c.status === 'needs') c.status = c.messages.some(m => m.queued) || c.resume ? 'working' : 'idle';   // an allowed request runs on
  }
  const live = el('div', null, {class: 'bt-sr', role: 'status', 'aria-live': 'polite'});
  function announce(text){live.textContent = text;}

  // The page: three parts that stay in place, so a redraw never moves the conversation or the box being typed in.
  const side = el('aside', null, {class: 'bt-side', 'aria-label': 'Your bots'});
  const sideTop = el('div', null, {class: 'bt-side-top'}), sideList = el('div', null, {class: 'bt-scroll', 'data-scroll': 'side'});
  sideList.style.flex = '1';
  const findBtn = btn('', () => act('search'), {class: 'bt-round', 'aria-label': 'Search bots', title: 'Search bots', 'data-key': 'side:search'});
  const newBtn = btn('', () => act('new'), {class: 'bt-round', 'aria-label': 'New bot', title: 'New bot (Ctrl+N)', 'data-key': 'side:new'});
  findBtn.append(icon('search')); newBtn.append(icon('plus')); sideTop.append(findBtn, newBtn);
  const searchBox = el('input', null, {class: 'bt-search', type: 'search', placeholder: 'Search bots', 'aria-label': 'Search bots', 'data-key': 'side:find'});
  searchBox.hidden = true; searchBox.oninput = () => {state.search = searchBox.value; drawList();};
  const sideFoot = el('div', null, {class: 'bt-side-foot'});   // what every bot shares: both rows open the Settings dialog
  for(const [view, text, ic, key] of [['apps', 'Connect apps', 'plug', 'side:apps'], ['general', 'Settings', 'gear', 'side:settings']]){
    const b = btn('', () => act('prefs', {view, from: key}), {class: 'bt-side-link', 'aria-haspopup': 'dialog', 'data-key': key});
    b.append(icon(ic, 18), el('span', text)); sideFoot.append(b);
  }
  const artifactsButton = btn('', () => transport?.artifacts(), {class:'bt-side-link','aria-haspopup':'dialog','data-key':'side:artifacts'});
  artifactsButton.append(icon('file',18),el('span','Artifacts')); artifactsButton.disabled = !transport;
  if(!transport) artifactsButton.title = 'Artifact browsing is available in running Dream.';
  sideFoot.prepend(artifactsButton);
  side.append(sideTop, searchBox, sideList, sideFoot);
  const main = el('section', null, {class: 'bt-main', 'aria-label': 'Conversation'});
  const head = el('header', null, {class: 'bt-head'}), host = el('div', null, {class: 'bt-stream-host'}), foot = el('div', null, {class: 'bt-foot'});
  const groupContext = el('section',null,{class:'bt-group-context','aria-label':'Group workspace'}); groupContext.hidden = true;
  main.append(head, groupContext, host, foot);
  const panel = el('aside', null, {class: 'bt-panel', id: 'bt-panel', 'aria-label': 'Bot details'});
  const scrim = el('div', null, {class: 'bt-scrim'});
  root.append(el('h1', 'Bots', {class: 'bt-sr'}), side, main, panel, scrim, live);
  const narrow = () => matchMedia('(max-width:700px)').matches;   // a phone: one part of the page at a time

  let toEnd = false, topOnce = !!START.top;   // keep the chat at its end; ?top=1 opens the first chat at its top, once
  function render(){
    const active = document.activeElement, was = active && root.contains(active) ? active.closest('[data-key]')?.dataset.key : null;
    const tops = [...root.querySelectorAll('[data-scroll]')].map(n => [n.dataset.scroll, n.scrollTop]);
    appearance(); drawSide(); drawMain(); drawPanel(); drawPrefs();
    for(const k of pics.values()) if(k.node.isConnected) dress(k);   // pictures in messages that were not redrawn follow the style
    root.dataset.pane = state.pane;
    for(const [k, top] of tops){const n = root.querySelector(`[data-scroll="${CSS.escape(k)}"]`); if(n) n.scrollTop = top;}
    if(stream && toEnd) stream.scrollTop = stream.scrollHeight;   // after the message box and the details have taken their room
    toEnd = false;
    if(stream && state.reveal) stream.querySelector(`[data-mkey="${CSS.escape(state.reveal)}"]`)?.scrollIntoView({block: 'center'});
    state.reveal = null;
    const moved = state.focus, want = moved || was; state.focus = null;
    const n = want && root.querySelector(`[data-key="${CSS.escape(want)}"]`);
    if(n){
      if(document.activeElement !== n) n.focus({preventScroll: true});
      if(scrim.contains(n)) (n.closest('form, li') || n).scrollIntoView({block: 'nearest'});   // in Settings, the focused row or form shows
      else if(moved && moved !== was) n.scrollIntoView({block: 'nearest'});                  // focus an action moved is brought into view
    }
  }

  // The bot list.
  function drawSide(){
    findBtn.setAttribute('aria-pressed', String(state.search !== null));
    searchBox.hidden = state.search === null; if(state.search === null) searchBox.value = '';
    drawList();
  }
  const botRows = el('ul', null, {class: 'bt-list'}), groupRows = el('ul', null, {class: 'bt-list'});
  const groupHead = el('div', 'Group chats', {class: 'bt-group-head'}), noMatch = el('p', 'No bots match.', {class: 'bt-help', style: 'padding:8px 24px'});
  function drawList(){
    const q = (state.search || '').trim().toLowerCase(), match = c => !q || (c.name + ' ' + lineFor(c)).toLowerCase().includes(q);
    const bots = D.bots.filter(match), groups = D.groups.filter(match);
    patch(botRows, bots.map(b => rowItem(b, 'bot'))); patch(groupRows, groups.map(g => rowItem(g, 'group')));
    const parts = [bots.length && botRows, groups.length && groupHead, groups.length && groupRows, q && !bots.length && !groups.length && noMatch].filter(Boolean);
    if(parts.length !== sideList.children.length || parts.some((n, i) => n !== sideList.children[i])) sideList.replaceChildren(...parts);
  }
  function rowItem(c, kind){   // a row's key, and everything it shows as its version: patch() rebuilds a row only when that changes
    const on = state.sel.kind === kind && state.sel.id === c.id, line = lineFor(c), needs = c.messages.some(pending);
    const look = kind === 'group' ? c.members.map(bot).filter(Boolean).map(b => b.picture) : [c.picture, c.status];
    return {key: kind + ':' + c.id, v: JSON.stringify([on, c.name, !!c.unread, rowTime(c), line, needs, look, state.style]),
      make: () => row(c, kind, on, line, needs)};
  }
  function row(c, kind, on, line, needs){
    const r = btn('', () => act('select', {kind, id: c.id}), {class: 'bt-row' + (c.unread ? ' unread' : ''), 'aria-current': String(on), 'data-key': `row:${kind}:${c.id}`});
    const body = el('span', null, {class: 'bt-row-main'}), top = el('span', null, {class: 'bt-row-top'}), name = el('span', c.name, {class: 'bt-row-name'});
    if(c.unread) name.append(el('span', ', unread', {class: 'bt-sr'}));
    top.append(name, el('span', rowTime(c), {class: 'bt-row-time'}));
    body.append(top, el('span', line, {class: 'bt-row-line' + (needs ? ' needs' : '')}));
    r.append(kind === 'group' ? stack(c, 'row') : picture(c.picture, 40, c.status, 'row:' + c.id), body);
    if(c.unread) r.append(el('span', null, {class: 'bt-dot', 'aria-hidden': 'true'}));
    const li = el('li'); li.append(r); return li;
  }
  function stack(g, place, size = 40){   // up to four members in a square the size of one bot's picture
    const s = el('span', null, {class: 'bt-stack', 'aria-hidden': 'true'}), ms = members(g), cell = (size - 2) / 2;
    s.style.setProperty('--bt-cell', cell + 'px');
    for(const b of ms.slice(0, ms.length > 4 ? 3 : 4)) s.append(picture(b.picture, cell, null, `${place}:${g.id}:${b.id}`));
    if(ms.length > 4) s.append(el('span', '+' + (ms.length - 3), {class: 'bt-stack-more'}));
    return s;
  }

  // The conversation: messages patched in place by id, so a reply is announced once and the reader keeps their place.
  let stream = null, streamFor = null;
  function drawMain(){
    const c = current();
    if(!c){groupContext.hidden = true;head.replaceChildren(); foot.replaceChildren(); stream = streamFor = null; host.replaceChildren(empty()); return;}
    const key = state.sel.kind + ':' + c.id, isGroup = state.sel.kind === 'group';
    const look = isGroup ? members(c).map(b => b.picture) : [c.picture, c.status, c.engine];
    patch(head, [{key: 'back', v: 0, make: () => {const b = btn('', () => act('back'), {class: 'bt-round bt-back', 'aria-label': 'All bots', 'data-key': 'head:back'}); b.append(icon('back')); return b;}},
      {key: 'who:' + key, v: JSON.stringify([c.name, look, state.style]), make: () => {
        const who = btn('', () => act('toggle-panel', {from: 'head:who'}), {class: 'bt-who', 'aria-controls': 'bt-panel', 'data-key': 'head:who'});
        if(isGroup) who.append(stack(c, 'head', 28), el('b', c.name), el('span', plural(members(c).length, 'bot'), {class: 'bt-eng'}));
        else who.append(picture(c.picture, 28, c.status, 'head:' + c.id), el('b', c.name), el('span', engine(c.engine).label, {class: 'bt-eng'}));
        who.append(icon('down', 14)); return who;}},
      ...(!isGroup ? [{key: 'manage:' + key, v: c.name, make: () => btn('Manage bot', () => act('toggle-panel', {from: 'head:manage'}),
        {class: 'bt-pill bt-manage', 'aria-label': 'Manage ' + c.name, 'aria-controls': 'bt-panel', 'data-key': 'head:manage'})}] : [])]);
    if(isGroup && transport){const settings = btn('Group settings',() => transport.groupEdit(c),{class:'bt-pill bt-group-settings','data-key':'head:group-settings'}); settings.prepend(icon('gear')); head.append(settings);}
    groupContext.hidden = !isGroup;
    if(isGroup){
      const purpose = el('p',c.instructions?.split('\n').find(line => line.trim()) || 'Give this group a shared purpose.',{class:'bt-group-summary'});
      const controls = el('div',null,{class:'bt-group-context-actions'});
      for(const [text,tab,ic] of [['Shared instructions','Instructions','file'],['Project files','Files','folder'],['Member roles','Members','people']]){
        const control = btn(text,() => transport?.groupEdit(c,tab),{class:'bt-pill','data-key':'group-context:' + tab}); control.prepend(icon(ic));controls.append(control);
      }
      groupContext.replaceChildren(purpose,controls);
    }
    const who = head.querySelector('.bt-who'), manage = head.querySelector('.bt-manage');
    if(manage) manage.setAttribute('aria-expanded', String(!!state.panel && state.panel !== 'new'));
    who.setAttribute('aria-expanded', String(!!state.panel && state.panel !== 'new')); who.title = state.panel ? 'Hide details' : 'Show details';
    let fresh = false;
    if(streamFor !== key){stream = el('div', null, {class: 'bt-stream bt-scroll', role: 'log', 'aria-label': 'Messages with ' + c.name, tabindex: '0', 'data-key': 'chat:log'});
      streamFor = key; host.replaceChildren(stream); fresh = true;}
    const atEnd = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 48;
    const visible = c.messages.filter(m => !(m.t === 'msg' && m.who !== 'you' && m.streaming === true && !D.preferences.stream_replies));
    patch(stream, activityItems(visible, c, key));
    toEnd = fresh ? !(topOnce && key === first.kind + ':' + first.id) : atEnd || state.scrollEnd;   // render() scrolls, once all is drawn
    if(fresh) topOnce = false;
    state.scrollEnd = false;
    drawFoot(c, key);
  }
  function patch(box, items){   // keeps each item's node: a changed one is redrawn, or updated in place when it can be (a card)
    const stamp = it => {const n = it.make(); n.dataset.mkey = it.key; n.dataset.v = String(it.v); return n;};
    items.forEach((it, i) => {
      let cur = box.children[i];
      if(!cur || cur.dataset.mkey !== it.key){
        const found = [...box.children].find(n => n.dataset.mkey === it.key);
        if(found){box.insertBefore(found, cur || null); cur = found;} else {box.insertBefore(stamp(it), cur || null); return;}
      }
      if(cur.dataset.v !== String(it.v)){if(cur.update?.(it)) cur.dataset.v = String(it.v); else cur.replaceWith(stamp(it));}
    });
    while(box.children.length > items.length) box.lastElementChild.remove();
  }
  // Group only uninterrupted routine activity, bound to its exact speaker and turn.
  // Decisions, failures and answers are separate timeline entries, never hidden by this disclosure.
  const activityExpanded = new Map();
  function activityItems(messages, c, conversation){
    const items = [], groups = new Map();
    for(const m of messages){
      const routine = (m.t === 'tool' && m.failed === false && (m.status === undefined || ['running','completed'].includes(m.status))) ||
        (m.t === 'approval' && ['Allowed once','Always allowed'].includes(m.state));
      if(!routine){
        groups.clear(); items.push({key:m.id, v:m.v, context:c, make:() => message(m,c)}); continue;
      }
      if(!D.preferences.show_tool_activity) continue;
      const owner = m.who || c.id, turn = m.turn_id || 'legacy', identity = JSON.stringify([owner,turn]);
      let group = groups.get(identity);
      if(!group){
        group = {key:conversation + ':activity:' + m.id, owner, rows:[]}; groups.set(identity,group);
        items.push({key:group.key, activity:group, context:c, make:() => activityGroup(group,c)});
      }
      group.rows.push(m);
    }
    for(const item of items) if(item.activity) item.v = JSON.stringify([c.status,
      bot(item.activity.owner)?.name, item.activity.rows.map(m => [m.id,m.v])]);
    return items;
  }
  function activityGroup(initial,c){
    let group = initial;
    const d = el('details',null,{class:'bt-activity'}), summary = el('summary',null,{'data-key':initial.key}),
      arrow = icon('next',12), label = el('span',null,{class:'bt-activity-label'}), count = el('span',null,{class:'bt-activity-count'}),
      history = el('div',null,{class:'bt-activity-history'});
    summary.append(arrow,label,count); d.append(summary,history); d.open = activityExpanded.get(group.key) === true;
    function drawHistory(){
      if(!d.open) return;
      patch(history,group.rows.map(m => ({key:m.id,v:m.v,context:c,make:() => message(m,c)})));
    }
    d.ontoggle = () => {activityExpanded.set(group.key,d.open);drawHistory();};
    d.update = item => {
      if(item?.activity) group = item.activity;
      if(item?.context) c = item.context;
      const latest = [...group.rows].reverse().find(m => m.t === 'tool'), last = latest || group.rows.at(-1),
        speaker = state.sel.kind === 'group' ? (bot(group.owner)?.name || 'Unknown sender') + ': ' : '',
        status = latest ? ({running:c.status === 'working' ? 'Running' : 'Unconfirmed',completed:'Completed',unknown:'Unconfirmed'}[latest.status] || 'Reported') : 'Permission recorded',
        action = latest ? (str(latest.tool_name).replaceAll('_',' ') || latest.text || 'Tool activity') : last.tool || 'Tool access';
      label.textContent = speaker + status + ' · ' + action;
      label.title = label.textContent;
      count.textContent = group.rows.length + (group.rows.length === 1 ? ' entry' : ' entries');
      summary.setAttribute('aria-label',label.textContent + '. ' + count.textContent + '. Show activity history');
      if(latest) window.DreamActivityStates?.frame(summary,latest,c.status);
      else summary.querySelector('.dai')?.remove();
      drawHistory();return true;
    };
    d.update();return d;
  }
  function message(m, c){
    const one = state.sel.kind === 'bot';
    if(m.t === 'recovery'){
      const n = el('div', null, {class:'bt-card needs',role:'group','aria-label':'Interrupted work'});
      n.append(el('div','Needs attention',{class:'bt-card-head'}),el('p',m.text || 'Review this interrupted turn before continuing.'));
      const review = btn('Review interrupted work', () => openRecovery(m), {class:'bt-pill','data-key':'recovery:' + m.id});
      review.disabled = !transport;
      n.append(review); return n;
    }
    if(m.t === 'day') return el('div', m.text, {class: 'bt-day'});
    if(m.t === 'msg'){
      const mine = m.who === 'you', speaker = mine ? null : m.who === 'bot' ? (one ? c : null) : bot(m.who);
      const name = mine ? 'You' : speaker ? speaker.name : 'Unknown sender';
      const alternate = !one && !mine && c.messages.filter(x => x.t === 'msg' && x.who !== 'you').indexOf(m) % 2 === 1;
      const n = el('div', null, {class: 'bt-msg' + (mine ? ' you' : ' assistant') + (alternate ? ' leaning-right' : '')});
      const content = el('div', null, {class:'bt-message-content'});
      if(!mine && speaker){const avatar = picture(speaker.picture, 69.6, null, 'by:' + m.id); avatar.classList.add('bt-companion-motion'); n.append(avatar);}
      if(mine){const avatar = el('span',null,{class:'bt-owner-avatar','aria-hidden':'true'});
        avatar.append(el('img',null,{src:'owner-ring.png',alt:'',class:'bt-owner-ring'}),el('img',null,{src:'owner-girl.png',alt:'',class:'bt-owner-girl'})); n.append(avatar);}
      if(!mine){const by = el('div', null, {class:'bt-by'}); by.append(el('b', name)); if(speaker?.label) by.append(el('span', speaker.label));
        // DREAM-733: each bot's name in its own colour, the same in every chat.
        // DREAM-735: by the bots' identifiers in order, so a bot has the same colour at every start.
        const place = speaker ? D.bots.map(b => String(b.id)).sort().indexOf(String(speaker.id)) : -1;
        if(place >= 0) by.style.setProperty('--bt-name', 'var(--bt-name-' + (place % 12 + 1) + ')');
        content.append(by);}
      else content.append(el('span', name + ':', {class:'bt-sr'}));
      const bubble = el('div', m.text, {class:'bt-bubble'});
      const meta = el('div', null, {class:'bt-meta'}); meta.append(el('span', m.at || ''));
      if(m.queued) meta.append(el('span', 'Queued', {class:'bt-tag'}));
      if(m.note) meta.append(el('span', m.note, {class:'bt-tag'}));
      content.append(bubble, meta); n.append(content); return n;
    }
    if(m.t === 'tool'){
      const d = el('details', null, {class: 'bt-tool'}), s = el('summary', null, {'data-key': 'tool:' + m.id}), body = el('div', null, {class: 'bt-tool-body'});
      d.open = !!m.open; d.ontoggle = () => {m.open = d.open;};
      const label = el('span'), arg = el('code'), inputTitle = el('span','Input',{class:'bt-note'}), input = el('pre',null,{class:'bt-pre'}),
        resultTitle = el('span','Result',{class:'bt-note'}), result = el('pre',null,{class:'bt-pre'});
      s.append(icon('next', 12),label,arg);body.append(inputTitle,input,resultTitle,result);d.append(s,body);
      d.update = item => {
        if(item?.context) c = item.context;
        for(const [node,text] of [[label,m.text],[arg,m.arg],[input,m.input],[result,m.result]])
          if(node.textContent !== (text || '')) node.textContent = text || '';
        inputTitle.hidden = input.hidden = !m.input;resultTitle.hidden = result.hidden = !m.result;
        window.DreamActivityStates?.frame(s,m,c.status);
        // Preserve the actual disclosure and focus even if a snapshot arrives before its toggle event.
        m.open = d.open;return true;
      };
      d.update();return d;
    }
    if(m.t === 'handoff'){const n = el('div', null, {class: 'bt-line'}); n.append(el('b', m.from), el('span', m.text + ' with'), el('b', m.to), el('span', m.at, {class: 'bt-note'})); return n;}
    if(m.t === 'routine'){const n = el('div', null, {class: 'bt-line bt-routine'}); n.append(icon('clock', 14), el('span', 'Routine'), el('b', m.name), el('span', m.at, {class: 'bt-when'})); return n;}
    if(m.t === 'line') return el('div', m.text, {class: 'bt-line'});
    if(m.t === 'memory'){
      const n = el('div', null, {class: 'bt-line'});
      n.append(el('span', 'Saved to memory:'), el('b', '“' + m.text + '”'), btn('Edit', () => act('panel', {view: 'memory'}), {class: 'bt-word', 'data-key': `card:${m.id}:edit`}),
        btn('Undo', () => act('memory-undo', {id: m.id}), {class: 'bt-word', 'data-key': `card:${m.id}:undo`}));
      return n;
    }
    if(m.t === 'setup' && transport){
      const quote = el('pre', '', {class: 'bt-pre'}), n = card(m, m.title || 'Suggested setup', ['Review this draft before applying it.'], [['apply', 'Apply'], ['edit', 'Edit'], ['discard', 'Discard']], 'needs', {quote});
      const updateCard = n.update;
      n.update = () => {const d = m.draft; quote.textContent = typeof d === 'string' ? d : m.kind === 'skill' ? d.name + '\n\n' + d.text
        : d.name + '\n\n' + d.instruction + '\n\n' + schedule({days: [], day: 1, n: 1, ...d}) + '\nStarts paused.'; return updateCard();};
      n.update(); return n;
    }
    if(m.t === 'file' && transport){
      const n = el('div', null, {class: 'bt-card bt-file'}), file = {...m, area: m.area || 'output', path: m.path || m.name};
      const id = one ? c.id : m.who;
      n.append(el('b', m.name), btn('Preview', () => transport.preview(id, file), {class: 'bt-pill'}), btn('Download', () => transport.download(id, file), {class: 'bt-pill'})); return n;
    }
    if(m.t === 'file'){
      const n = el('div', null, {class: 'bt-card bt-file'}), ic = el('span', null, {class: 'bt-file-ic'}), g = el('div', null, {class: 'bt-grow'});
      ic.append(icon('file', 18)); g.append(el('b', m.name), el('span', m.size));
      n.append(ic, g, btn('Open', () => {}, {class: 'bt-pill', 'data-key': `card:${m.id}:open`}), btn('Download', () => {}, {class: 'bt-pill', 'data-key': `card:${m.id}:download`}));
      return n;
    }
    if(m.t === 'changed') return card(m, 'File changed outside Dream', [m.file, m.text || 'Keep this change or restore the saved version.'], [['keep', 'Keep'], ['revert', 'Revert']], 'needs', {detail: m.diff || '', summary: 'Show the change', diff: true});
    if(m.t === 'failed') return card(m, 'Stopped', [m.text], [['run', 'Run now', 'Started again'], ['routines', 'Open routines', null]], 'failed');
    if(m.t === 'approval'){
      const acts = m.actions.map(a => [a, APPROVE[a][0]]);
      const extra = m.from === 'routine' ? ["Asked during a routine, so Always allow isn't offered."] : [];
      const tool = m.tool, ask = el('p', `${state.sel.kind === 'bot' ? c.name : bot(m.who)?.name || 'A bot'} wants to ${tool[0].toLowerCase() + tool.slice(1)}`);
      if(m.folder) ask.append(' in ', el('code', m.folder)); ask.append('.');
      return card(m, tool + '?', [ask], acts, 'needs', {code: command(m), detail: m.detail, summary: 'Show the full request', notes: extra});
    }
    if(m.t === 'proposal'){   // the exact text Apply writes; a bot may suggest one line of text at a time, so more, or none, is refused
      const whole = '- ' + m.line, why = refusal(m, c), quote = el('pre', null, {class: 'bt-quote'});
      quote.append(...marked(whole));
      const where = m.heading ? `to BOT.md, under “${m.heading}”` : 'at the end of BOT.md';   // a colon only when the line follows
      return card(m, 'Change to BOT.md', [`${c.name} wants to add a line ${where}${m.line.trim() ? ':' : '.'}`], !why
        ? [['apply', 'Apply', 'Applied to BOT.md'], ['edit', 'Edit first', 'Opened in Instructions'], ['discard', 'Discard', 'Discarded']] : [['discard', 'Discard', 'Discarded']],
        'needs', !why ? {quote, detail: (m.heading ? `## ${m.heading}\n` : '') + `…\nAdds: ${whole}`, summary: 'Show the change', diff: true}
          : {quote: m.line.trim() ? quote : null, notes: [why]});
    }
    if(m.t === 'choice'){   // drawn once; an answer updates it in place, so the log never reads it out again
      const n = el('div', null, {role: 'group', 'aria-label': 'Question from ' + (c.name || 'the bot')}), opts = el('div', null, {class: 'bt-opts'}), done = el('span');
      n.append(el('div', 'Question', {class: 'bt-card-head'}), el('p', m.q), opts);
      const keys = m.options.map((o, i) => {
        const letter = String.fromCharCode(65 + i), b = btn('', () => act('choose', {id: m.id, i}), {class: 'bt-opt', 'aria-keyshortcuts': letter, 'data-key': `card:${m.id}:${i}`});
        b.append(el('span', letter, {class: 'bt-key', 'aria-hidden': 'true'}), el('span', o)); opts.append(b); return b;
      });
      n.onkeydown = e => {   // a letter answers; a letter held with Ctrl, Alt or Meta (copy, select all) or still being composed does not
        if(e.ctrlKey || e.altKey || e.metaKey || e.isComposing || e.key.length !== 1 || !pending(m)) return;
        const i = e.key.toUpperCase().charCodeAt(0) - 65; if(i >= 0 && i < m.options.length){e.preventDefault(); act('choose', {id: m.id, i});}
      };
      n.update = () => {
        const open = pending(m); n.className = 'bt-card' + (open ? ' needs' : '');
        keys.forEach((b, i) => {b.disabled = !open; b.setAttribute('aria-pressed', String(m.picked === i));});
        if(open) done.remove(); else {done.className = 'bt-done'; done.textContent = m.picked === null ? m.closed : 'Answered'; n.append(done);}
        return true;
      };
      n.update(); return n;
    }
    return el('div', '', {class: 'bt-line'});
  }

  // Review drafts stay local to this page and this exact conversation/turn. They never enter a prompt until Resume.
  const recoveryDrafts = new Map();
  let recoveryDialog = null;
  function recoveryCurrent(owner){
    return recoveryDialog === owner && owner.dialog.open && state.sel.kind === owner.sel.kind && state.sel.id === owner.sel.id;
  }
  function recoveryCard(owner){return current()?.messages.find(m => m.t === 'recovery' && m.id === owner.cardId && m.turn_id === owner.turnId && m.bot_id === owner.botId);}
  function checkRecovery(){
    const owner = recoveryDialog;
    if(!owner) return;
    if(!recoveryCurrent(owner)){owner.dialog.close(); return;}
    if(owner.review && !owner.saving){
      const card = recoveryCard(owner);
      if(!card || card.revision !== owner.review.revision){owner.stale = true; owner.error.textContent = 'This interrupted work changed. Reload the review before resuming. Your draft is kept.'; owner.sync();}
    }
  }
  async function openRecovery(message){
    if(!transport || recoveryDialog) return;
    const sel = {...state.sel}, botId = sel.kind === 'group' ? message.bot_id : undefined;
    if(sel.kind === 'group' && !botId) return;
    const key = JSON.stringify([sel.kind,sel.id,botId || '',message.turn_id]);
    const draft = recoveryDrafts.get(key) || {note:'',reports:{},legacy:false,unfinished:false};
    recoveryDrafts.set(key,draft);
    const from = document.activeElement, dialog = el('dialog',null,{class:'bt-live-dialog bt-recovery-dialog','aria-labelledby':'bt-recovery-title'});
    const title = el('h2','Review interrupted work',{id:'bt-recovery-title'}), body = el('div',null,{class:'bt-recovery-body'});
    const status = el('p','Loading saved progress…',{class:'bt-help',role:'status'}), error = el('p','',{class:'bt-recovery-error',role:'alert'});
    const close = btn('Close',()=>dialog.close(),{class:'bt-pill'});
    const reload = btn('Reload review',()=>load(),{class:'bt-pill'});
    const leave = btn('Leave unfinished',()=>submit('dismiss'),{class:'bt-pill'});
    const resume = btn('Resume remaining work',()=>submit('resume'),{class:'bt-pill gold'});
    const bar = el('div',null,{class:'bt-bar'}); bar.append(close,reload,leave,resume);
    dialog.append(title,body,status,error,bar); root.append(dialog);
    const owner = {dialog,sel,cardId:message.id,turnId:message.turn_id,botId,error,review:null,loading:false,saving:false,stale:false,sync};
    recoveryDialog = owner;
    function sync(){
      reload.disabled = owner.loading || owner.saving;
      const unavailable = owner.loading || owner.saving || owner.stale || !owner.review || !!owner.review.resumed_id;
      leave.disabled = unavailable || !draft.unfinished;
      resume.disabled = unavailable || !draft.note.trim() || !!owner.review.resume_blocked_reason
        || owner.review.unresolved_actions.some(id => !draft.reports[id]?.trim()) || owner.review.legacy && !draft.legacy;
      body.querySelectorAll('textarea,input').forEach(n => {n.disabled = owner.saving;});
      resume.textContent = owner.saving === 'resume' ? 'Resuming…' : 'Resume remaining work';
      leave.textContent = owner.saving === 'dismiss' ? 'Saving review…' : 'Leave unfinished';
    }
    function field(label,value,max,change){
      const wrap = el('label',null,{class:'bt-field'}), input = el('textarea',null,{class:'bt-editor short',maxlength:String(max),rows:'3'});
      wrap.append(el('span',label,{class:'bt-label'}),input); input.value = value;
      input.oninput = () => {change(input.value); sync();}; return wrap;
    }
    function draw(review){
      body.replaceChildren(el('p','Inspect what happened before continuing. Resume starts a linked continuation of the original task.',{class:'bt-help'}));
      const affected=bot(botId || sel.id);
      body.append(el('p','Bot: ' + (affected?.name || botId || sel.id),{class:'bt-help'}));
      if(review.resume_blocked_reason) body.append(el('p','Resume unavailable: ' + review.resume_blocked_reason,{class:'bt-help warn'}));
      if(botId || message.group_origin) body.append(el('p','Only this group member will continue; the other members will not restart.',{class:'bt-help warn'}));
      body.append(el('h3','Original request'),el('pre',review.original_request,{class:'bt-pre'}),el('h3','Saved progress and failure history'),el('p','This records the interrupted turn, not the current connection status. Updating a connection does not resume work.',{class:'bt-help'}));
      if(affected?.engine === 'codex') body.append(el('p','If ChatGPT access expired, use Refresh sign-in in Settings → Models.',{class:'bt-help'}));
      if(review.progress.length) for(const p of review.progress) body.append(el('p',p.text,{class:'bt-recovery-progress'}));
      else body.append(el('p','No progress was recorded.',{class:'bt-help'}));
      body.append(el('h3','Action outcomes'));
      if(!review.actions.length) body.append(el('p',review.legacy ? 'Action history is unavailable for this older turn.' : 'No action receipts were recorded.',{class:'bt-help'}));
      const labels = {'returned-success':'Returned successfully (effect not independently verified)',intent:'Outcome unknown',error:'Returned an error; effects may remain',interrupted:'Interrupted; outcome unknown'};
      for(const action of review.actions){
        const item = el('section',null,{class:'bt-recovery-action'});
        item.append(el('b',action.tool),el('p',labels[action.disposition] || 'Outcome unknown',{class:'bt-help'}));
        const detail = el('details'); detail.append(el('summary','Action reference'),el('code',action.action_id),el('code','Arguments SHA-256: ' + action.arguments_sha256)); item.append(detail);
        if(review.unresolved_actions.includes(action.action_id)) item.append(field('Review report for ' + action.tool,draft.reports[action.action_id] || '',1000,value=>{draft.reports[action.action_id]=value;}));
        body.append(item);
      }
      if(review.unresolved_actions.length) body.append(el('p','To resume, inspect the affected files or service for each unknown outcome and record what happened. These reports guide the next turn.',{class:'bt-help'}));
      if(review.legacy && !review.resume_blocked_reason){
        const label = el('label',null,{class:'bt-recovery-ack'}), check = el('input',null,{type:'checkbox'});
        check.checked = draft.legacy; check.onchange = ()=>{draft.legacy=check.checked;sync();};
        label.append(check,el('span','I reviewed possible effects of this older turn.')); body.append(label);
      }
      const next = field('What should happen next?',draft.note,4000,value=>{draft.note=value;});
      next.querySelector('textarea').setAttribute('aria-describedby','bt-recovery-note-help');
      body.append(next,el('p','Required to resume. Optional when leaving this task unfinished.',{class:'bt-help',id:'bt-recovery-note-help'}));
      const unfinished = el('section',null,{class:'bt-recovery-action'}), label = el('label',null,{class:'bt-recovery-ack'}), check = el('input',null,{type:'checkbox'});
      check.checked = !!draft.unfinished; check.onchange=()=>{draft.unfinished=check.checked;sync();};
      label.append(check,el('span','I reviewed possible effects and want to leave this task unfinished.'));
      unfinished.append(el('p','Check the acknowledgment below to enable Leave unfinished. This saves your review without starting work or undoing any effects.',{class:'bt-help'}),label);body.append(unfinished);
    }
    async function load(){
      if(owner.loading || owner.saving || !recoveryCurrent(owner)) return;
      owner.loading=true; error.textContent=''; status.textContent='Loading saved progress…'; sync();
      try{
        const review = await transport.dispatch('recovery-review',{id:owner.turnId,...(botId ? {bot_id:botId} : {})},sel);
        if(!recoveryCurrent(owner)) return;
        if(!review) throw new Error('Could not load this review. Your draft is kept. Try Reload review.');
        if(review.turn_id !== owner.turnId || !Number.isInteger(review.revision) || !Array.isArray(review.actions) || !Array.isArray(review.progress) || !Array.isArray(review.unresolved_actions)) throw new Error('Dream returned an incomplete review. Your draft is kept.');
        const card = recoveryCard(owner);
        if(!card || card.revision !== review.revision) throw new Error('This interrupted work changed while loading. Your draft is kept. Reload the review.');
        owner.review=review; owner.stale=false; draw(review); status.textContent=review.resumed_id ? 'This turn already has a continuation. Check the conversation.' : review.resume_blocked_reason ? 'You can save this review as unfinished. No continuation will start.' : 'Nothing will run until you choose Resume remaining work.';
      }catch(err){if(recoveryCurrent(owner)){owner.stale=true;error.textContent=err.message;status.textContent='';}}
      finally{owner.loading=false;if(recoveryCurrent(owner))sync();}
    }
    async function submit(action){
      const dismiss=action==='dismiss';
      checkRecovery(); if((dismiss ? leave : resume).disabled || !recoveryCurrent(owner)) return;
      const review=owner.review;
      const note = dismiss && !draft.note.trim() ? 'Reviewed possible effects and left this task unfinished.' : draft.note;
      const p={id:owner.turnId,expected_revision:review.revision,owner_note:note,
        ...(dismiss ? {acknowledge_unfinished:true} : {reconciled_actions:Object.fromEntries(review.unresolved_actions.map(id=>[id,draft.reports[id]])),acknowledge_legacy:!!draft.legacy}),...(botId ? {bot_id:botId} : {})};
      if(!dismiss && Object.values(p.reconciled_actions).reduce((n,s)=>n+s.length,0)>12000){error.textContent='Keep the combined action reports within 12,000 characters. Your draft is kept.';return;}
      owner.saving=action;error.textContent='';status.textContent=dismiss ? 'Recording your review; no work will start…' : 'Starting the reviewed continuation…';sync();
      try{
        const result=await transport.dispatch(dismiss ? 'recovery-dismiss' : 'recovery-resume',p,sel,{
          beforeWrite(){const card=recoveryCard(owner);if(!recoveryCurrent(owner) || !card || card.revision!==review.revision) throw new Error('The selected conversation or recovery revision changed.');},
          confirm(result){if(dismiss && (result.id!==owner.turnId || result.dismissed!==true))throw new Error('Dream did not confirm this unfinished task review.');},
          failed(err){error.textContent=err.message + ' Your draft is kept. Check the conversation before trying again.';}
        });
        if(!recoveryCurrent(owner))return;
        if(!result){if(!error.textContent)error.textContent='Could not confirm the recovery action. Your draft is kept. Check the conversation before trying again.';status.textContent='';return;}
        recoveryDrafts.delete(key);dialog.close();announce(dismiss ? 'Review saved. The task remains unfinished; no continuation started.' : 'The reviewed continuation started.');
      }catch(err){if(recoveryCurrent(owner)){error.textContent=err.message + ' Your draft is kept.';status.textContent='';}}
      finally{owner.saving=false;if(recoveryCurrent(owner)){checkRecovery();sync();}}
    }
    dialog.addEventListener('close',()=>{if(recoveryDialog===owner)recoveryDialog=null;dialog.remove();
      if(state.sel.kind===sel.kind && state.sel.id===sel.id){const restored=from?.isConnected ? from : root.querySelector('[data-key="' + CSS.escape('recovery:' + owner.cardId) + '"]') || root.querySelector('[data-key="foot:text"]');restored?.focus();}});
    dialog.addEventListener('keydown',e=>{
      if(e.key!=='Tab')return;
      const nodes=[...dialog.querySelectorAll('button,input,textarea,summary')].filter(n=>!n.disabled && n.getClientRects().length && n.tabIndex>=0);
      const at=nodes.indexOf(document.activeElement),last=nodes.length-1;
      if(at<0 || (e.shiftKey ? at===0 : at===last)){e.preventDefault();nodes[e.shiftKey ? last : 0]?.focus();}
    });
    dialog.showModal(); close.focus(); await load();
  }
  // What a card offers now, by its actions' keys, and nothing once it is answered: act() takes no other answer.
  const offers = (m, c) => m.t === 'approval' ? (pending(m) ? m.actions : [])
    : m.t === 'proposal' ? (!pending(m) ? [] : refusal(m, c) ? ['discard'] : ['apply', 'edit', 'discard'])
    : m.t === 'failed' ? (m.state ? [] : ['run', 'routines']) : [];
  const BREAK = /[\n\r\v\f\u0085\u2028\u2029]/;   // a line break of any kind
  // Why a change can't be applied, or '' when it can. Apply adds one line of text; the card, act() and the focus all ask here.
  const refusal = (m, c) => !m.line.trim() ? `This change has no text, so it can't be applied. Ask ${c.name} for the line again.`
    : BREAK.test(m.line) ? `This change has more than one line, so it can't be applied. Ask ${c.name} for one line at a time.` : '';
  function card(m, label, lines, actions, tone, extra = {}){   // headed by what it is about; an answer updates it in place
    const n = el('div', null, {role: 'group', 'aria-label': label}), kind = m.t;
    n.append(el('div', label, {class: 'bt-card-head'}));
    for(const t of lines) n.append(typeof t === 'string' ? el('p', t) : t);
    if(extra.quote) n.append(extra.quote);
    if(extra.code) n.append(extra.code);
    if(extra.detail){const d = el('details'), pre = el('pre', null, {class: 'bt-pre' + (extra.diff ? ' bt-diff' : '')});
      d.open = !!m.open; d.ontoggle = () => {m.open = d.open;};
      for(const l of extra.detail.split('\n')) pre.append(el('span', l + '\n', {class: l.startsWith('Adds:') ? 'add' : l.startsWith('Removes:') ? 'del' : ''}));
      d.append(el('summary', extra.summary, {'data-key': `card:${m.id}:more`}), pre); n.append(d);}
    for(const t of extra.notes || []) n.append(el('p', t, {class: 'bt-note'}));
    const row = el('div', null, {class: 'bt-actions'}), done = el('span');
    for(const [key, text] of actions) row.append(btn(text, () => act('answer', {id: m.id, action: key}), {class: 'bt-pill', 'data-key': `card:${m.id}:${key}`}));
    n.update = () => {
      if(m.t !== kind) return false;
      const open = m.state === 'pending' || m.t === 'failed' && !m.state;
      n.className = 'bt-card' + (open ? ' ' + tone : '');
      if(open){done.remove(); n.append(row);} else {row.remove(); done.className = 'bt-done'; done.textContent = m.state; n.append(done);}
      return true;
    };
    n.update(); return n;
  }
  // A command as written: invisible and direction-changing characters drawn as markers such as ⟨U+202E⟩, long lines
  // wrapped, and past six lines a button for the rest. A cut starts at the first line with something on it.
  // Hidden: every control character but tab and line feed, format characters (bidi, zero-width, soft hyphen, BOM, the tag
  // characters that can spell out hidden text), line and paragraph separators, and what Unicode says to draw as nothing
  // (variation selectors, fillers).
  const HIDDEN = /(?![\t\n])[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}]/gu;
  function marked(text){
    const out = []; let at = 0;
    for(const x of text.matchAll(HIDDEN)){
      out.push(text.slice(at, x.index), el('span', '⟨U+' + x[0].codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + '⟩', {class: 'bt-ctl'}));
      at = x.index + x[0].length;   // a character outside the basic plane is two code units: one marker
    }
    out.push(text.slice(at)); return out;
  }
  function command(m){
    const lines = (m.command || '').split('\n'), cap = 6, from = Math.max(0, lines.findIndex(l => l.trim()));
    const cut = lines.slice(from, from + cap), box = el('div', null, {class: 'bt-cmd-box'}), pre = el('pre', null, {class: 'bt-pre bt-cmd'});
    const draw = () => pre.replaceChildren(...(m.full || lines.length <= cap ? lines : cut).flatMap((l, i) => [...(i ? ['\n'] : []), ...marked(l)]));
    draw(); box.append(pre);
    if(lines.length > cap){
      const more = btn('', () => {m.full = !m.full; draw(); name();}, {class: 'bt-word', 'data-key': `card:${m.id}:lines`});
      const name = () => {more.textContent = m.full ? 'Show fewer lines' : 'Show ' + plural(lines.length - cut.length, 'more line'); more.setAttribute('aria-expanded', String(!!m.full));};
      name(); box.append(more);
    }
    return box;
  }
  const composers = new Map();
  function drawFoot(c, key){
    if(c.history_error){foot.replaceChildren(); return;}
    const parts = [], queued = c.queue_summary || c.messages.filter(m => m.queued);
    if(queued.length){
      const w = el('div', null, {class: 'bt-waiting'}), b = busy(c);
      const groups = [...new Set(queued.filter(m => m.group).map(m => m.group_name || m.group))];
      if(groups.length) {w.setAttribute('role', 'group'); w.setAttribute('aria-label', `All ${queued.length} queued messages for ${c.name}, including ${groups.join(', ')}`);}
      const summary = b ? `${c.name} reads ${queued.length === 1 ? 'this' : 'these ' + queued.length} when it finishes its current task.`
        : `Stopped. ${plural(queued.length, 'message')} waiting.`;
      w.append(el('span', summary));
      if(c.messages.some(m => m.queued && m.id === queued[queued.length - 1].id))
        w.append(btn('Edit', () => act('queue-edit'), {class: 'bt-word', 'data-key': 'foot:q-edit'}));
      w.append(btn(groups.length ? (b ? 'Cancel all' : 'Discard all') : (b ? 'Cancel' : 'Discard'), () => act('queue-cancel'), {class: 'bt-word', 'data-key': 'foot:q-cancel'}),
        btn(b ? 'Stop and send now' : 'Send now', () => act('queue-send'), {class: 'bt-word', 'data-key': 'foot:q-send'}));
      parts.push(w);
    }
    let k = composers.get(key);
    if(!k){
      const form = el('form', null, {class: 'bt-compose'}), text = el('textarea', null, {rows: '1', placeholder: 'Message ' + c.name, 'aria-label': 'Message ' + c.name, 'data-key': 'foot:text'});
      const attach = btn('', () => transport?.upload(), {class: 'bt-round', 'aria-label': 'Attach files', title: 'Attach files', 'data-key': 'foot:attach'}); attach.append(icon('plus', 18));
      const stop = btn('Stop', () => act('stop'), {class: 'bt-stop', 'data-key': 'foot:stop'});
      const send = el('button', null, {type: 'submit', class: 'bt-send', 'aria-label': 'Send', title: 'Send', 'data-key': 'foot:send'}); send.append(icon('send', 18)); send.disabled = true;
      const fit = () => {text.style.height = 'auto'; text.style.height = Math.min(text.scrollHeight, 200) + 'px';};
      text.oninput = () => {send.disabled = !text.value.trim(); fit();};
      text.onkeydown = e => {if(e.key === 'Enter' && !e.shiftKey && !e.isComposing){e.preventDefault(); form.requestSubmit();}};
      form.onsubmit = e => {e.preventDefault(); const t = text.value.trim(); if(!t) return; if(!transport){text.value = ''; fit(); send.disabled = true;} state.focus = 'foot:text'; act('send', {text: t});};
      form.append(attach, text, stop, send); k = {form, text, stop, send, fit}; composers.set(key, k);
    }
    k.text.placeholder = 'Message ' + c.name;
    k.text.setAttribute('aria-label', 'Message ' + c.name);
    k.stop.hidden = (!transport && state.sel.kind !== 'bot') || !busy(c);
    if(transport && state.sel.kind === 'bot') parts.push(btn('Draft setup', () => transport.setupDraft(), {class: 'bt-word', 'data-key': 'foot:setup'}));
    parts.push(k.form); foot.replaceChildren(...parts);
  }
  function empty(){
    const e = el('div', null, {class: 'bt-empty'});
    e.append(picture('spark', 140, 'working', 'empty'), el('h2', 'Make your first bot'),
      el('p', 'A bot is a teammate with its own instructions, memory, files and engine. You write what it follows, and you can change it any time.'),
      btn('New bot', () => act('new'), {class: 'bt-pill gold', 'data-key': 'empty:new'}));
    return e;
  }

  // The bot's details: a short list that opens one thing at a time, each file a plain editor.
  const kept = new Map(), keep = (key, make) => {let n = kept.get(key); if(!n){n = make(); kept.set(key, n);} return n;};
  const maxWidth = () => Math.max(320, Math.min(960, window.innerWidth - 296 - 320));
  const shownWidth = () => Math.round(Math.min(Math.max(state.width, 320), maxWidth()));   // the width you chose, as far as the window allows
  function showWidth(){
    const w = shownWidth(), grip = panel.querySelector('.bt-resize');
    root.style.setProperty('--bt-panel', w + 'px');
    if(grip){grip.setAttribute('aria-valuenow', String(w)); grip.setAttribute('aria-valuemax', String(maxWidth()));}
  }
  function setWidth(w){   // a drag or a key: your new choice, kept for next time; a smaller window only narrows what shows
    state.width = Math.round(Math.min(Math.max(w, 320), maxWidth())); showWidth();
    try{localStorage.setItem(WKEY, String(state.width));}catch{}
  }
  const itemOf = list => list.find(x => x.id === state.item) || (typeof state.item === 'number' ? list[state.item] : null) || null;   // ?item=<n> is a place in the list
  const TITLES = {home: () => 'Details', engine: () => 'Engine', instructions: () => 'Instructions', memory: () => 'Memory', files: () => 'Files',
    skills: () => 'Skills', skill: c => itemOf(c.skills)?.name || 'Skill', routines: () => 'Routines', routine: c => itemOf(c.routines)?.name || 'Routine',
    computer: () => 'Computer', permission: () => 'Permission', apps: () => 'Apps', picture: () => 'Picture', new: () => 'New bot'};
  function drawPanel(){
    const c = current(), view = state.panel, on = !!view && (view === 'new' || !!c);
    panel.hidden = !on; root.classList.toggle('panel-open', on); root.classList.toggle('is-wide', on && state.wide);
    if(!on) return;
    showWidth();
    const grip = el('div', null, {class: 'bt-resize', role: 'separator', 'aria-orientation': 'vertical', 'aria-label': 'Resize details', 'aria-controls': 'bt-panel', tabindex: '0',
      'aria-valuemin': '320', 'aria-valuemax': String(maxWidth()), 'aria-valuenow': String(shownWidth()), 'data-key': 'panel:resize'});
    grip.onpointerdown = e => {e.preventDefault(); grip.setPointerCapture(e.pointerId); grip.onpointermove = ev => setWidth(window.innerWidth - ev.clientX);
      grip.onpointerup = () => {grip.onpointermove = null;};};
    grip.onkeydown = e => {const step = {ArrowLeft: 32, ArrowRight: -32}[e.key];
      if(step){e.preventDefault(); setWidth(shownWidth() + step);} else if(e.key === 'Home'){e.preventDefault(); setWidth(320);} else if(e.key === 'End'){e.preventDefault(); setWidth(maxWidth());}};
    const top = el('div', null, {class: 'bt-panel-top'}), isGroup = state.sel.kind === 'group' && view !== 'new';
    if(!['home', 'new'].includes(view)){const b = btn('', () => act('panel-back'), {class: 'bt-round', 'aria-label': 'Back', 'data-key': 'panel:back'}); b.append(icon('back')); top.append(b);}
    top.append(el('h2', isGroup ? 'Group chat' : TITLES[view](c)));
    if(WIDE.includes(view)){   // hidden on a phone, where the details already fill the screen
      const w = btn('', () => act('wide'), {class: 'bt-round bt-widen', 'aria-label': state.wide ? 'Make narrower' : 'Make wider', 'aria-pressed': String(state.wide), title: state.wide ? 'Narrower' : 'Wider', 'data-key': 'panel:wide'});
      w.append(icon(state.wide ? 'collapse' : 'expand')); top.append(w);
    }
    const x = btn('', () => act('panel-close'), {class: 'bt-round', 'aria-label': view === 'new' ? 'Cancel new bot' : 'Close details', 'data-key': 'panel:close'}); x.append(icon('x')); top.append(x);
    const primary = !isGroup && ['home', 'instructions', 'memory'].includes(view);
    const body = el('div', null, {class: 'bt-panel-body bt-scroll', 'data-scroll': 'panel:' + view});
    const parts = [grip, top];
    panel.classList.toggle('bt-companion-details', primary);
    if(primary){
      parts.push(companionHeader(c));
      const tabs = el('div', null, {class:'bt-detail-tabs',role:'tablist','aria-label':'Bot details'});
      const choices = [['home','Overview'],['instructions','Instructions'],['memory','Memory']];
      const choose = value => act('panel', {view:value,focus:'home:' + value});
      for(const [value,label] of choices){
        const tab = btn(label, () => choose(value), {role:'tab',id:'bt-detail-tab-' + value,
          'aria-selected':String(view === value),'aria-controls':'bt-detail-content',tabindex:view === value ? '0' : '-1',
          'data-key':'home:' + value});
        if(value !== 'home' && dirty(c,value)) tab.append(el('span','Unsaved changes',{class:'bt-tab-draft'}));
        tabs.append(tab);
      }
      tabs.onkeydown = event => {
        const index = choices.findIndex(([value]) => value === view);
        const step = {ArrowLeft:-1,ArrowRight:1}[event.key];
        const next = step ? (index + step + choices.length) % choices.length : event.key === 'Home' ? 0 : event.key === 'End' ? choices.length - 1 : null;
        if(next !== null){event.preventDefault();choose(choices[next][0]);}
      };
      body.id = 'bt-detail-content'; body.setAttribute('role','tabpanel');
      body.setAttribute('aria-labelledby','bt-detail-tab-' + view);
      parts.push(tabs);
    }
    (isGroup ? groupHome : VIEW[view])(c, body);
    panel.replaceChildren(...parts, body);
    if(primary && view === 'home' && transport?.computer){
      const screen = el('div', null, {class:'bt-computer-preview'});
      panel.append(screen);transport.computer(c, screen);
    }
  }
  function companionHeader(c){
    const ident = el('div', null, {class:'bt-ident bt-companion-header'});
    const art = btn('', () => act('panel', {view:'picture'}), {class:'bt-companion-picture','aria-label':'Change companion picture','data-key':'home:picture'});
    const avatar = picture(c.picture,160,c.status,'ident:' + c.id); avatar.classList.add('bt-companion-motion'); art.append(avatar);
    const name = el('h3',c.name), title = el('p',c.label || 'Add a title',{class:'bt-companion-title'});
    const identity = transport ? btn('', () => transport.identityEdit(c), {class:'bt-companion-identity','aria-label':'Edit companion identity','data-key':'home:identity'}) : el('div',null,{class:'bt-companion-identity'});
    identity.append(name);
    const ready = engine(c.engine).ready;
    const status = el('span', {idle:ready ? 'Ready' : 'Not connected',working:'Working',needs:c.messages.some(m=>m.t==='recovery') ? 'Needs attention' : 'Needs you',failed:'Needs attention'}[c.status] || 'Not connected', {class:'bt-companion-status ' + (c.status === 'idle' && ready ? 'ready' : c.status)});
    window.DreamActivityStates?.status(status,c.status);
    ident.append(art,identity,status,title);
    if(transport) ident.append(btn('Edit name and title',() => transport.identityEdit(c),{class:'bt-word bt-identity-edit','data-key':'home:identity-link'}));
    return ident;
  }
  function rows(items){const ul = el('ul', null, {class: 'bt-rows'}); for(const it of items){const li = el('li'); li.append(it); ul.append(li);} return ul;}
  function drow(label, value, view, unsaved){   // a details row; one whose file has unsaved changes says so instead of its value
    const b = btn('', () => act('panel', {view}), {class: 'bt-drow', 'data-key': 'home:' + view});
    b.append(el('b', label), el('span', unsaved ? 'Unsaved changes' : value, unsaved ? {class: 'bt-unsaved'} : {}), icon('next')); return b;
  }
  const tick = () => {const s = icon('check'); s.classList.add('bt-tick'); return s;};   // the chosen option's mark, at its right edge
  function toggle(on, label, fn, key){return btn('', fn, {class: 'bt-switch', role: 'switch', 'aria-checked': String(on), 'aria-label': label, 'data-key': key});}
  function switchRow(label, on, fn, key, help){const d = el('div', null, {class: 'bt-drow'}), g = el('div', null, {class: 'bt-grow'}); g.append(el('b', label)); if(help) g.append(el('span', help));
    d.append(g, toggle(on, label, fn, key)); return d;}
  function radios(label, items, opts = {}){
    // items: {value, key, el, disabled}. Manual groups move focus with the arrows and act on Enter or Space; others act at once.
    const g = el('div', null, {class: opts.cls || 'bt-choices', role: 'radiogroup', 'aria-label': label});
    for(const it of items){it.el.setAttribute('tabindex', it.checked ? '0' : '-1'); g.append(it.el);}
    if(!items.some(it => it.checked) && items[0]) items[0].el.setAttribute('tabindex', '0');
    g.onkeydown = e => {
      const live = items.filter(it => !it.disabled), at = live.findIndex(it => it.el === document.activeElement);
      const step = {ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1}[e.key], to = step ? live[(at + step + live.length) % live.length]
        : e.key === 'Home' ? live[0] : e.key === 'End' ? live[live.length - 1] : null;
      if(!to) return; e.preventDefault();
      if(opts.manual){for(const it of items) it.el.setAttribute('tabindex', it === to ? '0' : '-1'); to.el.focus();}
      else {state.focus = to.key; opts.choose(to.value);}
    };
    return g;
  }
  function engineChoices(chosen, choose, manual, cls, prefix){
    return radios('Engine', D.ENGINES.map(e => {
      const on = chosen === e.id, b = btn('', () => {if(e.ready) choose(e.id);}, {class: 'bt-choice', role: 'radio', 'aria-checked': String(on),
        title: e.ready ? e.label : e.reason, 'data-key': prefix + e.id});
      if(!e.ready) b.setAttribute('aria-disabled', 'true');
      const mark = el('span', null, {class: 'bt-mark'});
      mark.append(e.mark ? keep('logo:' + prefix + e.id, () => el('img', null, {src: '/assets/provider-logos/' + e.mark + '.svg', alt: ''})) : icon('chip', 18));
      if(cls){b.append(mark, el('span', e.label));}
      else {const g = el('span', null, {class: 'bt-grow'}), why = e.ready ? 'Ready' : e.reason.replace(/^[^:]+: /, '');   // "Gemini: not signed in"
        g.append(el('b', e.label), el('span', why.charAt(0).toUpperCase() + why.slice(1)));                                // reads "Not signed in"
        b.append(mark, g); if(on) b.append(tick());}
      return {value: e.id, key: prefix + e.id, el: b, disabled: !e.ready, checked: on};
    }), {manual, choose, cls});
  }
  // A permission is [value, full wording, short wording]: the short one where space is tight, such as a details row.
  const perm = c => D.PERMISSIONS[c.engine].find(([v]) => v === c.permission) || D.PERMISSIONS[c.engine][0];
  // What a bot uses: the apps it may use that are on in Settings, and its engine with the model it runs (its own, or the
  // engine's default). An app switched off in Settings is off for every bot; each bot's allowance is kept for when it is on.
  const server = id => D.APPS.servers.find(s => s.id === id);
  const appRows = c => [...D.APPS.servers, ...c.apps.filter(id => !server(id)).map(id => ({id, name: id, state: 'missing', reason: 'Connection no longer configured.'}))];
  const modelLine = c => {const id = c.model?.id || D.MODELS[c.engine].model; return engine(c.engine).label + (id ? ', ' + (modelOf(c.engine, id)?.[1] || id) : '');};
  const levels = (engineId, id, configured) => {
    const options = [['', 'Provider default'], ...(modelOf(engineId, id)?.[2] || []).map(l => [l, THINKING[l] || l])];
    if(configured && !options.some(([v]) => v === configured)) options.push([configured, (THINKING[configured] || configured) + ' · unverified, choose supported effort', [], true]);
    return options;
  };
  function selectField(label, name, options, value, pick, key, disabled){
    const l = el('div', null, {class: 'bt-sel'}), s = el('select', null, {class: 'bt-select', 'aria-label': name, 'data-key': key});
    const populate = query => {
      const q = query.trim().toLowerCase(), matches = options.filter(([v,t]) => !q || (v + ' ' + t).toLowerCase().includes(q));
      s.replaceChildren();
      for(const [v,t,,unavailable] of options.filter(o => matches.includes(o) || o[0] === (value ?? ''))){
        const o = el('option', t + (q && !matches.some(m => m[0] === v) ? ' (current)' : ''), {value:v}); o.selected = v === (value ?? ''); o.disabled = !!unavailable; s.append(o);
      }
      if(status){status.textContent = q ? (matches.length ? plural(matches.length, 'matching model') : 'No matching models. Clear the search to see all models.') : ''; status.hidden = !q;}
    };
    let status;
    l.append(el('span', label, {class:'bt-label'}));
    if(label === 'Model'){
      const search = el('input', null, {type:'search',class:'bt-input bt-model-search','aria-label':'Search ' + name + 's',placeholder:'Search models','data-key':key + ':search'});
      search.value = state.modelQueries[key] || ''; search.disabled = !!disabled;
      status = el('span', null, {class:'bt-help',role:'status'});
      search.oninput = () => {state.modelQueries[key] = search.value; populate(search.value);};
      search.onkeydown = e => {
        if(e.key === 'Escape'){e.preventDefault();e.stopPropagation();search.value = '';state.modelQueries[key] = '';populate('');}
        else if(e.key === 'ArrowDown' || e.key === 'Enter'){e.preventDefault();s.focus();}
      };
      l.append(search);
    }
    populate(label === 'Model' ? state.modelQueries[key] || '' : '');
    s.disabled = !!disabled; s.onchange = async () => {const result = await pick(s.value); if(transport && !result) render();}; l.append(s); if(status) l.append(status);
    return l;
  }
  async function savePreference(patch){
    if(state.preferenceSaving) return;
    const focus = document.activeElement?.dataset.key, view = state.prefs;
    state.preferenceSaving = true; state.preferenceError = ''; render();
    try {const result = await act('preferences', {patch}); if(transport && !result) state.preferenceError = 'Could not confirm the save. The settings shown are the last received from Dream.';}
    finally {state.preferenceSaving = false; if(state.prefs === view && document.activeElement === document.body) state.focus = focus; render();}
  }
  function preferenceChoice(key, label, options){
    return radios(label, options.map(([value,text]) => {
      const checked = D.preferences[key] === value, b = btn(text, () => savePreference({[key]:value}), {class:'bt-choice',role:'radio','aria-checked':String(checked),'data-key':'prefs:' + key + ':' + value});
      b.disabled = state.preferenceSaving;
      return {value,key:'prefs:' + key + ':' + value,el:b,checked,disabled:b.disabled};
    }), {cls:'bt-choices bt-preference-choices',choose:value => savePreference({[key]:value})});
  }
  function modelLimits(e,m){
    const form = el('form', null, {class:'bt-limits','aria-label':e.label + ' limits'}), supported = m.output_limit_supported !== false;
    const unavailable = e.id === 'copilot' && !m.signed;
    const draft = state.limitDrafts[e.id] || {context_window:String(m.context_window ?? ''),max_output_tokens:String(m.max_output_tokens ?? '')};
    for(const [key,label,min,max] of [['context_window','context budget',4096,2000000],['max_output_tokens','output limit',16,128000]]){
      const l = el('label',null,{class:'bt-sel'}), input = el('input',null,{type:'number',min,max,step:1,class:'bt-input',placeholder:'Provider default','aria-label':e.label + ' ' + label,'data-key':'prefs:limit:' + e.id + ':' + key});
      input.value = draft[key]; input.disabled = unavailable || !!state.limitSaving[e.id] || (key === 'max_output_tokens' && !supported);
      input.oninput = () => {draft[key] = input.value; state.limitDrafts[e.id] = {...draft}; delete state.limitSaved[e.id];};
      l.append(el('span',label[0].toUpperCase() + label.slice(1) + ' (tokens)',{class:'bt-label'}),input); form.append(l);
    }
    form.append(el('p', 'Context limits input retained by Dream; it does not increase provider capacity. Blank uses the default.' + (!supported ? ' This provider owns the output limit.' : ''), {class:'bt-help'}));
    const save = el('button',state.limitSaving[e.id] ? 'Saving limits…' : 'Save limits',{type:'submit',class:'bt-pill','data-key':'prefs:limits:save:' + e.id}); save.disabled = unavailable || !!state.limitSaving[e.id]; form.append(save);
    if(state.limitErrors[e.id]) form.append(el('p',state.limitErrors[e.id],{class:'bt-help warn',role:'alert'}));
    else if(state.limitSaved[e.id]) form.append(el('span','Limits saved. Applied on the next turn.',{class:'bt-help',role:'status'}));
    form.onsubmit = async event => {
      event.preventDefault(); if(unavailable || state.limitSaving[e.id]) return;
      const payload = {engine:e.id,context_window:draft.context_window === '' ? null : Number(draft.context_window),max_output_tokens:!supported || draft.max_output_tokens === '' ? null : Number(draft.max_output_tokens)};
      const c = payload.context_window, o = payload.max_output_tokens;
      if((c !== null && (!Number.isInteger(c) || c < 4096 || c > 2000000)) || (o !== null && (!Number.isInteger(o) || o < 16 || o > 128000)) || (c !== null && o !== null && o > c - 1024)){
        state.limitErrors[e.id] = 'Use whole tokens: context 4,096–2,000,000 and output 16–128,000, leaving at least 1,024 context tokens for input.'; render(); return;
      }
      const focus = document.activeElement?.dataset.key;
      state.limitSaving[e.id] = true; delete state.limitErrors[e.id]; delete state.limitSaved[e.id]; render();
      try {const result = await act('default-limits',payload);
        if(transport && !result) state.limitErrors[e.id] = 'Could not confirm the save. Your draft is kept; check the connection and provider limits, then try again.';
        else {delete state.limitDrafts[e.id]; state.limitSaved[e.id] = true;}
      } finally {state.limitSaving[e.id] = false; if(state.prefs === 'models' && document.activeElement === document.body) state.focus = focus; render();}
    };
    return form;
  }
  // A file the owner edits: BOT.md, MEMORY.md, or a skill's SKILL.md ('skill:<id>'). Each keeps its saved line, earlier
  // versions and undo on the bot under that name. The limits are the bot runner's, in characters (DREAM-300).
  const skillOf = (c, file) => c.skills.find(s => 'skill:' + s.id === file);
  const textOf = (c, file) => file.startsWith('skill:') ? skillOf(c, file)?.text ?? '' : c[file];
  const setText = (c, file, t) => {if(file.startsWith('skill:')) skillOf(c, file).text = t; else c[file] = t;};
  const dirty = (c, file) => {const d = state.edits[c.id + ':' + file]; return d !== undefined && d !== textOf(c, file);};
  const LIMITS = {instructions: 16000, memory: 8000}, count = n => n.toLocaleString('en-US');
  function editor(c, body, file, label, help){
    const key = c.id + ':' + file, wrap = el('div', null, {class: 'bt-editor-wrap'}), saved = () => textOf(c, file), limit = LIMITS[file];
    const area = keep('ed:' + key, () => el('textarea', null, {class: 'bt-editor', spellcheck: 'true', 'aria-label': label, 'data-key': 'ed:' + file.split(':')[0]}));
    const want = state.edits[key] ?? saved(); if(area.value !== want) area.value = want;   // a draft set by an action shows too
    const save = btn('Save changes', () => act('save', {file}), {class: 'bt-pill gold', 'data-key': 'ed:save'});
    const drop = btn('Discard changes', () => act('discard', {file}), {class: 'bt-word', 'data-key': 'ed:discard'});
    const undo = c.undo[file] !== null ? btn('Undo last save', () => act('undo-save', {file}), {class: 'bt-word', 'data-key': 'ed:undo'}) : null;
    const warn = el('p', 'This looks like a password or a key. Keep logins out of memory; they get their own safe place later.', {class: 'bt-help warn'});
    const size = el('p', null, {class: 'bt-help bt-size'}), status = el('span', null, {class: 'bt-help bt-file-status'});
    const sync = () => {
      const changed = state.edits[key] !== undefined && state.edits[key] !== saved(), n = area.value.length, over = !!limit && n > limit;
      save.disabled = !changed || over; drop.hidden = !changed;
      if(undo) undo.hidden = changed;   // Undo last save would throw the draft away: it waits until the draft is saved or discarded
      warn.hidden = file !== 'memory' || !/password|passcode|api[ _-]?key|secret|token|\bpin\b/i.test(area.value);
      size.hidden = !limit || n < limit * 0.9;   // only near the limit
      if(!size.hidden) size.textContent = over ? `${label} is over its limit: ${count(n)} of ${count(limit)} characters. Shorten it to save.`
        : `${label} is near its limit: ${count(n)} of ${count(limit)} characters.`;
      const r = state.restored;
      status.textContent = r?.key === key && changed ? `Loaded the version from ${r.at}. Save changes to keep it.` : c.saved[file] || '';
    };
    area.oninput = () => {state.edits[key] = area.value; sync();};
    const meta = el('div', null, {class: 'bt-bar'}), acts = el('div', null, {class: 'bt-bar'}), end = el('span', null, {class: 'bt-end'});
    meta.append(status); if(undo) meta.append(undo);   // what was saved and when, then the buttons on a row of their own
    const n = c.versions[file].length;
    if(n) meta.append(btn(plural(n, 'earlier version'), () => act('versions', {file}), {class: 'bt-word', 'aria-expanded': String(state.versions === file), 'data-key': 'ed:versions'}));
    if(file === 'instructions') acts.append(btn('Optimize instructions', () => transport?.setupDraft(false, area.value), {class: 'bt-pill', title: "Uses this bot's model and your visible draft; Save stays separate", 'data-key': 'ed:write'}));
    end.append(drop, save); acts.append(end);
    if(help) wrap.append(el('p', help, {class: 'bt-help'}));
    wrap.append(area, warn, size, meta, acts);
    if(state.versions === file){
      const ul = el('ul', null, {class: 'bt-versions'});
      c.versions[file].forEach((v, i) => {const li = el('li'); li.append(el('span', v.at), btn('Restore', () => act('restore', {file, i}),
        {class: 'bt-word', 'aria-label': 'Restore the version from ' + v.at, 'data-key': 'ed:restore:' + i})); ul.append(li);});
      wrap.append(ul);
    }
    sync(); body.append(wrap);
  }
  const VIEW = {
    computer(c, body){if(transport?.computer) transport.computer(c, body);},
    home(c, body){
      const foot = el('div', null, {class: 'bt-panel-foot bt-companion-actions'});
      foot.append(btn('Open folder', () => transport?.dispatch('open-folder'), {class: 'bt-word'}),
        btn('Duplicate', () => transport?.duplicate(c), {class: 'bt-word'}),
        btn('Delete bot', () => transport?.confirm('Delete ' + c.name + '?', () => act('delete')), {class: 'bt-word danger'}));
      const unavailableApps = c.apps.filter(id => !appRows(c).some(s => s.id === id && s.state === 'on')).length;
      const options = [drow('Engine',modelLine(c),'engine'),drow('Permission',perm(c)[2],'permission'),
        drow('Skills',plural(c.skills.filter(s => s.on).length,'enabled skill'),'skills',c.skills.some(s => dirty(c,'skill:' + s.id))),
        drow('Apps',plural(c.apps.length,'allowed app') + (unavailableApps ? ' (' + unavailableApps + ' unavailable)' : ''),'apps'),
        drow('Files',plural(c.files.length,'file'),'files'),
        drow('Routines',c.routines.length ? plural(c.routines.length,'routine') : 'None','routines',c.routines.some(r => routineChanged(c,r)))];
      options.forEach((row,index) => row.prepend(icon(['chip','shield','file','plug','folder','clock','expand'][index])));
      [...foot.children].forEach((button,index) => button.prepend(icon(['folder','copy','trash'][index])));
      body.append(rows(options),switchRow('Notify me when it finishes or needs me',c.notify,() => act('notify'),'home:notify'),foot);
    },
    apps(c, body){
      body.append(el('p', 'Choose which apps this bot may use. Connections are shared in Settings; access is allowed separately for each bot. Changes apply on its next turn.', {class: 'bt-help'}),
        rows(appRows(c).map(s => {
          const ready = s.state === 'on', allowed = c.apps.includes(s.id), r = el('label', null, {class: 'bt-drow' + (ready || allowed ? '' : ' off')}), g = el('span', null, {class: 'bt-grow'});
          const box = el('input', null, {type: 'checkbox', class: 'bt-check', 'data-key': 'apps:' + s.id});
          box.checked = allowed; box.disabled = !ready && !allowed;
          box.onchange = async () => {
            box.disabled = true;
            try {await act('app-toggle', {id: s.id});}
            finally {if(box.isConnected){const saved = bot(c.id)?.apps.includes(s.id) || false;
              box.checked = saved; box.disabled = server(s.id)?.state !== 'on' && !saved;}
              else if(!server(s.id) && state.panel === 'apps' && current()?.id === c.id && document.activeElement === document.body)
                panel.querySelector('[data-key="apps:connect"]')?.focus({preventScroll: true});}
          };
          const availability = ready ? s.about : s.reason || (s.state === 'off' ? 'Switched off in Settings; unavailable until enabled.' : 'Connect and enable it in Settings first.');
          g.append(el('b', s.name), el('span', (allowed ? 'Access allowed for this bot. ' : '') + availability));
          r.append(box, g); return r;})));
      if(!appRows(c).length) body.append(el('p', 'No apps connected yet. Connect an app, then allow this bot to use it.', {class: 'bt-help'}));
      const bar = el('div', null, {class: 'bt-bar'});
      bar.append(btn('Connect apps', () => act('prefs', {view: 'apps', from: 'apps:connect'}), {class: 'bt-pill', 'aria-haspopup': 'dialog', 'data-key': 'apps:connect'}));
      body.append(bar);
    },
    instructions(c, body){editor(c, body, 'instructions', 'BOT.md', 'The only instructions this bot follows: who it is, its job, how it works and what it must never do. The bot can suggest changes; only you apply them.');},
    memory(c, body){
      body.append(rows([switchRow('Can save memories', c.canSave, () => act('can-save'), 'memory:can',
        c.canSave ? 'It may add notes here. Each one shows in the chat with Edit and Undo.' : 'Only you write here. The bot reads this.')]));
      editor(c, body, 'memory', 'MEMORY.md', 'Notes it keeps. They never override its instructions.');
    },
    files(c, body){
      const drop = el('div', null, {class: 'bt-drop'}); drop.append(el('span', 'Drop reference documents here'), btn('Choose files', () => transport?.upload(), {class: 'bt-pill', 'data-key': 'files:choose'}));
      if(transport){drop.ondragover = e => e.preventDefault(); drop.ondrop = e => {e.preventDefault(); transport.upload(e.dataTransfer.files);};}
      body.append(el('p', 'Templates, examples and other documents this bot reads as source material, never as instructions.', {class: 'bt-help'}), drop);
      if(transport) body.append(btn('Browse outputs and references', () => transport.files(c.id), {class: 'bt-pill'}));
      if(c.files.length) body.append(rows(c.files.map(f => {const d = el('div', null, {class: 'bt-drow'}), ic = el('span', null, {class: 'bt-file-ic'}), g = el('div', null, {class: 'bt-grow'});
        ic.append(icon('file', 16)); g.append(el('b', f.name), el('span', f.size));
        d.append(ic, g);
        if(transport) d.append(btn('Preview', () => transport.preview(c.id, {...f, area: 'reference'}), {class: 'bt-word', 'aria-label': 'Preview ' + f.name}), btn('Download', () => transport.download(c.id, {...f, area: 'reference'}), {class: 'bt-word', 'aria-label': 'Download ' + f.name}));
        d.append(btn('Remove', () => act('file-remove', {name: f.name}), {class: 'bt-word', 'aria-label': 'Remove ' + f.name, 'data-key': 'files:remove:' + f.name})); return d;})));
      const gone = state.removed?.bot === c.id ? state.removed.file : null;   // a removed file can be put back at once
      if(gone){const bar = el('div', null, {class: 'bt-bar'}); bar.append(el('span', `Removed ${gone.name}.`, {class: 'bt-help'}),
        btn('Undo', () => act('file-undo'), {class: 'bt-word', 'aria-label': 'Undo removing ' + gone.name, 'data-key': 'files:undo'})); body.append(bar);}
    },
    skills(c, body){
      body.append(el('p', transport ? 'Enabled playbooks are included in this bot’s instructions.' : 'Playbooks this bot can run. Type / in the chat to run one.', {class: 'bt-help'}));
      if(c.skills.length) body.append(rows(c.skills.map(s => {
        const d = el('div', null, {class: 'bt-drow'}), open = btn('', () => act('panel', {view: 'skill', item: s.id}), {class: 'bt-open', 'data-key': 'skills:open:' + s.id});
        const g = el('span', null, {class: 'bt-grow'}), unsaved = dirty(c, 'skill:' + s.id);
        g.append(el('b', s.name), el('span', unsaved ? 'Unsaved changes' : s.use, unsaved ? {class: 'bt-unsaved'} : {}));
        if(s.from) g.append(el('span', 'From Dream', {class: 'bt-note'}));   // where it came from, under what it is for
        open.append(g, icon('next'));
        d.append(open, toggle(s.on, 'Use ' + s.name, () => act('skill-toggle', {id: s.id}), 'skills:on:' + s.id)); return d;})));
      if(!c.skills.length) body.append(el('p', 'No skills added yet. Add a playbook from Dream or write one for this bot.', {class: 'bt-help'}));
      const bar = el('div', null, {class: 'bt-bar'}); bar.append(btn("Add from Dream's skills", () => transport?.library(), {class: 'bt-pill'})); bar.append(btn('New skill', () => transport?.createForm('skill'), {class: 'bt-pill'})); body.append(bar);
    },
    skill(c, body){const s = itemOf(c.skills); if(!s){state.panel = 'skills'; VIEW.skills(c, body); return;}
      editor(c, body, 'skill:' + s.id, 'SKILL.md', 'The playbook as the bot reads it: when to use it, the steps, and what to hand back.');
      if(transport) body.append(btn('Delete skill', () => transport.confirm('Delete ' + s.name + '?', () => act('skill-delete', {id: s.id})), {class: 'bt-pill danger'}));},
    routines(c, body){
      body.append(el('p', "Jobs this bot runs on its own. Each run posts in this bot's chat. Routines run while Dream is open; a missed run happens once when Dream next opens.", {class: 'bt-help'}));
      if(c.routines.length) body.append(rows(c.routines.map(r => {
        const d = el('div', null, {class: 'bt-drow'}), open = btn('', () => act('panel', {view: 'routine', item: r.id}), {class: 'bt-open', 'data-key': 'routines:open:' + r.id});
        const g = el('span', null, {class: 'bt-grow'}), changed = routineChanged(c, r), last = changed ? 'Unsaved changes' : !r.on ? 'Paused' : r.next ? 'Next run: ' + r.next : null;
        g.append(el('b', r.name), el('span', r.instruction.split('\n')[0], {class: 'bt-first'}), el('span', schedule(r)));
        if(last) g.append(el('span', last, changed ? {class: 'bt-unsaved'} : {}));
        open.append(g, icon('next'));
        d.append(open, toggle(r.on, `Run ${r.name} on schedule`, () => act('routine-toggle', {id: r.id}), 'routines:on:' + r.id)); return d;})));
      const bar = el('div', null, {class: 'bt-bar'}); bar.append(btn('New routine', () => transport?.createForm('routine'), {class: 'bt-pill'})); body.append(bar);
    },
    routine(c, body){   // a draft until Save changes; When is written out in full as it changes
      const r = itemOf(c.routines); if(!r){state.panel = 'routines'; VIEW.routines(c, body); return;}
      const d = draftOf(c, r), k = `rt:${c.id}:${r.id}:`;
      const field = (label, control, tag = 'label', cls = 'bt-sel') => {const f = el(tag, null, {class: cls}); f.append(el('span', label, {class: 'bt-label'}), control); return f;};
      const stacked = (label, control, tag) => field(label, control, tag, 'bt-field');   // a field on a line of its own
      const pick = (label, key, options, value, chosen) => {const s = el('select', null, {class: 'bt-select', 'aria-label': label, 'data-key': key});
        for(const [v, t] of options){const o = el('option', t, {value: v}); o.selected = String(v) === String(value); s.append(o);} s.onchange = () => chosen(s.value); return s;};
      const name = keep(k + 'name', () => el('input', null, {class: 'bt-input', 'aria-label': 'Routine name', 'data-key': 'routine:name'}));
      const ins = keep(k + 'ins', () => el('textarea', null, {class: 'bt-editor short', 'aria-label': 'What it does each time', 'data-key': 'routine:ins'}));
      const time = keep(k + 'time', () => el('input', null, {class: 'bt-input', type: 'time', 'aria-label': 'Time', 'data-key': 'routine:time'}));
      for(const [n, v] of [[name, d.name], [ins, d.instruction], [time, d.at]]) if(n.value !== v) n.value = v;
      const every = pick('How often', 'routine:every', [['day', 'Every day'], ['weekdays', 'Weekdays'], ['week', 'Every week'], ['month', 'Every month'], ['hours', 'Every few hours']],
        d.every, v => act('routine-edit', {id: r.id, every: v}));
      const tz = pick('Time zone', 'routine:tz', (ZONES.includes(d.tz) ? ZONES : [...ZONES, d.tz]).map(z => [z, zone(z)]), d.tz, v => {d.tz = v; sync();});
      const line = el('p', null, {class: 'bt-when-line'}), next = el('p', null, {class: 'bt-help'});
      const save = btn('Save changes', () => act('routine-save', {id: r.id}), {class: 'bt-pill gold', 'data-key': 'routine:save'});
      const drop = btn('Discard changes', () => act('routine-discard', {id: r.id}), {class: 'bt-word', 'data-key': 'routine:discard'});
      const sync = () => {
        const ok = d.every !== 'week' || d.days.length > 0, changed = routineChanged(c, r);
        line.textContent = ok ? schedule(d) : 'Choose at least one day.';
        next.textContent = !r.on ? 'Paused' : changed || !r.next ? '' : 'Next run: ' + r.next; next.hidden = !next.textContent;
        save.disabled = !changed || !ok; drop.hidden = !changed;
      };
      name.oninput = () => {d.name = name.value; sync();}; ins.oninput = () => {d.instruction = ins.value; sync();};
      time.oninput = () => {if(time.value) d.at = time.value; sync();};
      const often = el('div', null, {class: 'bt-bar bt-when'}); often.append(field('How often', every), field('Time', time), field('Time zone', tz));
      const f1 = stacked('Name', name), f2 = stacked('What it does each time', ins), f3 = el('div', null, {class: 'bt-field'});
      f3.append(el('span', 'When', {class: 'bt-label'}), often);
      if(d.every === 'week'){   // which days: Monday first
        const g = el('div', null, {class: 'bt-days', role: 'group', 'aria-label': 'Days'});
        DAYS.forEach((day, i) => g.append(btn(day.slice(0, 3), () => act('routine-edit', {id: r.id, day: i}),
          {class: 'bt-daypick', 'aria-label': day, 'aria-pressed': String(d.days.includes(i)), 'data-key': 'routine:day:' + i})));
        f3.append(stacked('Days', g, 'div'));
      }
      if(d.every === 'month') f3.append(stacked('Day of the month', pick('Day of the month', 'routine:date',
        [...Array.from({length: 30}, (_, i) => [i + 1, ordinal(i + 1)]), [31, 'Last day']], d.day, v => {d.day = +v; sync();})));
      if(d.every === 'hours'){
        const h = keep(k + 'hours', () => el('input', null, {class: 'bt-input', type: 'number', min: '1', max: '24', step: '1', 'aria-label': 'Hours between runs', 'data-key': 'routine:hours'}));
        if(+h.value !== d.n) h.value = String(d.n);
        h.oninput = () => {const v = Number(h.value); if(Number.isInteger(v) && v >= 1 && v <= 24){d.n = v; sync();}};
        f3.append(stacked('Hours between runs', h));
      }
      f3.append(line, next);
      const acts = el('div', null, {class: 'bt-bar'}), end = el('span', null, {class: 'bt-end'});
      end.append(drop, save); acts.append(btn('Test run', () => act('test-run', {id: r.id}), {class: 'bt-pill', 'data-key': 'routine:test'}), end);
      body.append(f1, f2, f3, rows([switchRow('Runs on schedule', r.on, () => act('routine-toggle', {id: r.id}), 'routine:on')]), acts);
      if(transport) body.append(btn('Delete routine', () => transport.confirm('Delete ' + r.name + '?', () => act('routine-delete', {id: r.id})), {class: 'bt-pill danger'}));
      if(r.runs.length){   // when, then what happened; a run that stopped has a red dot
        const ul = el('ul', null, {class: 'bt-runs'});
        r.runs.forEach((run, i) => {const li = el('li'), m = runLine(c, r, run);
          li.append(el('span', null, {class: 'bt-run-dot' + (run.ok === false ? ' failed' : ''), 'aria-hidden': 'true'}),
            el('span', str(run.at), {class: 'bt-run-at'}), el('span', str(run.status), {class: 'bt-run-what'}));
          if(m) li.append(btn('View in chat', () => act('view-run', {id: m.id}), {class: 'bt-word', 'aria-label': 'View in chat, the run of ' + str(run.at), 'data-key': 'run:' + i}));
          ul.append(li);});
        body.append(el('span', 'Recent runs', {class: 'bt-label'}), ul);
      }
      sync();
    },
    engine(c, body){
      body.append(el('p', "Which AI runs this bot. Its chat, files and instructions stay when you switch.", {class: 'bt-help'}),
        engineChoices(c.engine, id => act('engine', {id}), true, null, 'engine:'));
      if(state.pendingEngine){
        const to = engine(state.pendingEngine), box = el('div', null, {class: 'bt-confirm', role: 'group', 'aria-label': 'Confirm engine switch'}), bar = el('div', null, {class: 'bt-bar'});
        bar.append(btn('Switch to ' + to.label, () => act('engine-confirm'), {class: 'bt-pill gold', 'data-key': 'engine:confirm'}),
          btn('Keep ' + engine(c.engine).label, () => act('engine-keep'), {class: 'bt-pill', 'data-key': 'engine:keep'}));
        box.append(el('p', `Switching stops ${c.name}'s current task and closes its open requests. ${to.label} starts from the bot's files and a summary of this chat.`), bar);
        body.append(box);
      }
      const m = D.MODELS[c.engine];   // the model: the engine's default from Settings, or one of its own
      const options = modelOptions(c.engine, c.model?.id);
      if(c.engine === 'local'){const f = el('div', null, {class: 'bt-field'});
        f.append(el('span', 'Model', {class: 'bt-label'}), el('p', c.engine === 'local' ? 'Uses the model loaded in Dream' : 'No models to choose from yet', {class: 'bt-help'})); body.append(f); return;}
      const def = [modelOf(c.engine, m.model)?.[1] || m.model || 'Provider default', THINKING[m.effort]].filter(Boolean).join(', '), bar = el('div', null, {class: 'bt-bar'});
      bar.append(selectField('Model', 'Model', [['', `Use the default (${def})`], ...options], c.model?.id || '', id => act('bot-model', {id}), 'engine:model', !m.signed));
      if(c.model) bar.append(selectField('Thinking', 'Thinking', levels(c.engine, c.model.id, c.model.effort), c.model.effort, v => act('bot-effort', {effort: v || null}), 'engine:effort', !m.signed));
      catalogControls(body,c.engine);
      body.append(bar, modelProvenance(c.engine, c.model?.id || m.model), el('p', 'The default comes from Settings, under Models.', {class: 'bt-help'}));
    },
    permission(c, body){
      body.append(el('p', 'What this bot may do on this PC without asking you. Always allow lasts until the bot restarts or changes engine.', {class: 'bt-help'}),
        radios('Permission', D.PERMISSIONS[c.engine].map(([v, t]) => {const on = c.permission === v, b = btn('', () => act('perm', {value: v}), {class: 'bt-choice', role: 'radio', 'aria-checked': String(on), 'data-key': 'perm:' + v});
          b.append(el('span', t)); if(on) b.append(tick()); return {value: v, key: 'perm:' + v, el: b, checked: on};}), {manual: true}));
      if(state.pendingPerm){   // the risky choice is drawn as a danger, and the safe one has focus
        const box = el('div', null, {class: 'bt-confirm danger', role: 'group', 'aria-label': 'Confirm permission'}), bar = el('div', null, {class: 'bt-bar'});
        bar.append(btn('Turn it on', () => act('perm-confirm'), {class: 'bt-pill danger', 'data-key': 'perm:confirm'}), btn('Keep current permission', () => act('perm-keep'), {class: 'bt-pill', 'data-key': 'perm:keep'}));
        box.append(el('p', `${c.name} will run any command on this PC without asking you, including during routines. Turn it on for ${c.name}?`), bar); body.append(box);}
    },
    picture(c, body){
      body.append(radios('Picture', KINDS.map(k => {const on = c.picture === k, b = btn('', () => act('picture', {value: k}), {class: 'bt-choice', role: 'radio', 'aria-checked': String(on), 'data-key': 'pic:' + k});
        b.append(picture(k, 44, null, 'pick:' + k), el('span', picName(k))); return {value: k, key: 'pic:' + k, el: b, checked: on};}), {cls: 'bt-pics', choose: k => act('picture', {value: k})}));
    },
    new(c, body){
      const f = state.fresh, wrap = el('div', null, {class: 'bt-new'});
      if(f.engine!=='local'&&!f.model&&choicesFor(f.engine).length)f.model=choicesFor(f.engine)[0][0];
      const name = keep('new:name', () => el('input', null, {class: 'bt-input', id: 'bt-new-name', maxlength: '60', placeholder: 'Name this bot', autocomplete: 'off', 'data-key': 'new:name'}));
      const ins = keep('new:ins', () => el('textarea', null, {class: 'bt-editor', id: 'bt-new-ins', spellcheck: 'true', 'data-key': 'new:ins',
        placeholder: 'Who it is, its job, how it works and what it must never do.'}));
      if(name.value !== f.name) name.value = f.name; if(ins.value !== f.instructions) ins.value = f.instructions;
      const create = btn('Create', () => act('create'), {class: 'bt-pill gold', 'data-key': 'new:create'});
      const sync = () => {create.disabled = !f.name.trim() || (f.engine!=='local'&&!modelOf(f.engine,f.model)) || !!f.effort && !(modelOf(f.engine,f.model)?.[2]||[]).includes(f.effort);}; sync();
      name.oninput = () => {f.name = name.value; sync();}; ins.oninput = () => {f.instructions = ins.value;};
      const n1 = el('div', null, {class: 'bt-field'}), n2 = el('div', null, {class: 'bt-editor-wrap'}), wbar = el('div', null, {class: 'bt-bar'}), n3 = el('div', null, {class: 'bt-field'});
      n1.append(el('label', 'Name', {class: 'bt-label', for: 'bt-new-name'}), name);
      wbar.append(el('span', 'Saved word for word as BOT.md.', {class: 'bt-help'})); wbar.append(btn('Optimize instructions', () => transport?.setupDraft(true, state.fresh.instructions), {class: 'bt-pill', title: "Review an instruction proposal before Create", 'data-key': 'new:write'}));
      n2.append(el('label', 'Instructions', {class: 'bt-label', for: 'bt-new-ins'}), ins, wbar);
      n3.append(el('span', 'Engine', {class: 'bt-label'}), engineChoices(f.engine, id => {
        if(f.engine !== id){f.engine = id; f.model=null;f.effort=null;delete state.modelQueries['new:model'];}
        render();
      }, false, 'bt-engines-row', 'new:eng:'));
      if(f.engine === 'local'){
        n3.append(el('p', 'Uses the model currently loaded in Dream. Creating a bot does not load a model.', {class: 'bt-help'}));
      } else {
        const m = D.MODELS[f.engine], def = [modelOf(f.engine, m.model)?.[1] || m.model || 'Provider default', THINKING[m.effort]].filter(Boolean).join(', ');
        // DREAM-439 (owner, 2026-11-14): the model is always chosen from the engine's list, never typed.
        const options = [['', 'Choose a model'], ...modelOptions(f.engine, f.model)];
        n3.append(selectField('Model', 'New bot model', options, f.model || '', id => {
          f.model = id || null; f.effort = null; state.focus = 'new:model'; render();
        }, 'new:model'));
        n3.append(selectField('Effort', 'New bot effort', levels(f.engine, f.model, f.effort), f.effort,
          value => {f.effort = value || null; render();}, 'new:effort', !f.model));
        if(f.effort&&!(modelOf(f.engine,f.model)?.[2]||[]).includes(f.effort))n3.append(el('p','Saved effort is unverified. Choose provider default or a supported effort before creating this bot.',{class:'bt-help',role:'status'}));
        catalogControls(n3,f.engine);
        n3.append(modelProvenance(f.engine, f.model || m.model));
        if(!f.model) n3.append(el('p', 'Model and effort follow Settings → Models. Choose a model above to set this bot’s effort.', {class: 'bt-help'}));
      }
      const acts = el('div', null, {class: 'bt-bar'}); acts.append(btn('Cancel', () => act('panel-close'), {class: 'bt-word', 'data-key': 'new:cancel'}), create);
      acts.firstChild.style.marginLeft = 'auto';
      wrap.append(n1, n2, n3, acts); body.append(wrap);
    },
  };
  function groupHome(g, body){
    const ms = members(g), ident = el('div', null, {class: 'bt-ident'}), s = stack(g, 'ident'); s.style.transform = 'scale(1.6)'; s.style.margin = '12px';
    ident.append(s, el('h3', g.name), el('p', plural(ms.length, 'bot')));
    body.append(ident);
    if(transport){const controls=el('div',null,{class:'bt-group-context-actions'});for(const [label,tab] of [['Shared instructions','Instructions'],['Project files','Files'],['Member roles','Members']]) controls.append(btn(label,()=>transport.groupEdit(g,tab),{class:'bt-pill'}));body.append(controls);}
    if(g.instructions) body.append(el('p', g.instructions, {class:'bt-help bt-group-purpose'}));
    body.append(rows(ms.map(b => {const r = btn('', () => act('select', {kind: 'bot', id: b.id, from: 'member'}), {class: 'bt-drow', 'data-key': 'group:' + b.id});
      r.append(picture(b.picture, 28, b.status, 'member:' + b.id), el('b', b.name), el('span', engine(b.engine).label), icon('next')); return r;})));
    const bar = el('div', null, {class: 'bt-bar'}); if(transport) bar.append(btn('Edit group', () => transport.groupEdit(g), {class: 'bt-pill'}), btn('Delete group', () => transport.confirm('Delete ' + g.name + '?', () => act('group-delete')), {class: 'bt-pill danger'})); else bar.append(btn('Add bot', () => {}, {class: 'bt-pill', title: 'Add one of your bots, or a quick Local, Claude, Codex, Grok or Gemini helper'})); body.append(bar);
  }

  // When a routine runs, written out in full: "Weekdays at 7:30 AM, Chicago time". Days count from Monday (0), as Sleepwalk's
  // triggers do, and a month's day 31 means its last day.
  const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const ZONES = ['America/Chicago', 'America/New_York', 'America/Denver', 'America/Los_Angeles', 'UTC'];
  const zone = z => z === 'UTC' ? 'UTC' : z.split('/').pop().replace(/_/g, ' ');   // a place, as people say it: "Chicago"
  const ordinal = n => n + ([, 'st', 'nd', 'rd'][n % 100 > 10 && n % 100 < 14 ? 0 : n % 10] || 'th');
  const clock = at => {const [h, m] = at.split(':').map(Number); return (h % 12 || 12) + ':' + String(m).padStart(2, '0') + (h < 12 ? ' AM' : ' PM');};
  const listed = xs => xs.length < 3 ? xs.join(' and ') : xs.slice(0, -1).join(', ') + ' and ' + xs.at(-1);
  function schedule(r){
    const t = clock(r.at), days = r.days.join();
    const when = r.every === 'weekdays' || r.every === 'week' && days === '0,1,2,3,4' ? 'Weekdays at ' + t
      : r.every === 'week' ? (r.days.length === 7 ? 'Every day' : listed(r.days.map(d => DAYS[d] + 's'))) + ' at ' + t
      : r.every === 'month' ? (r.day >= 31 ? 'On the last day' : 'On the ' + ordinal(r.day)) + ' of every month at ' + t
      : r.every === 'hours' ? (r.n === 1 ? 'Every hour' : `Every ${r.n} hours`) + ' from ' + t
      : 'Every day at ' + t;
    return when + ', ' + (r.tz === 'UTC' ? 'UTC' : zone(r.tz) + ' time');
  }
  // A routine being edited is a draft, kept by the bot and the routine's id, until Save changes or Discard changes.
  const draftOf = (c, r) => state.routineDrafts[c.id + ':' + r.id] ??= {name: r.name, instruction: r.instruction, every: r.every, days: [...r.days], day: r.day, n: r.n, at: r.at, tz: r.tz};
  const WHEN = ['every', 'days', 'day', 'n', 'at', 'tz'];
  const routineChanged = (c, r) => {const d = state.routineDrafts[c.id + ':' + r.id];
    return !!d && (d.name !== r.name || d.instruction !== r.instruction || WHEN.some(k => String(d[k]) !== String(r[k])));};
  function runLine(c, r, run){   // the chat line a run posted: its routine's name, on the run's day and time
    let day = null;
    for(const m of c.messages){if(m.t === 'day') day = m.text; else if(m.t === 'routine' && m.name === r.name && `${day}, ${m.at}` === run.at) return m;}
    return null;
  }

  // Settings: one dialog over the page for what every bot shares. It is modal: the page behind is inert, Tab goes round its
  // own controls, and Escape or Close gives focus back to the control that opened it.
  function drawPrefs(){
    const view = state.prefs; scrim.hidden = !view;
    for(const n of [side, main, panel]) n.inert = !!view;
    if(!view){scrim.replaceChildren(); return;}
    const box = el('div', null, {class: 'bt-dialog', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'bt-prefs-title'});
    const top = el('div', null, {class: 'bt-dialog-side'}), nav = el('nav', null, {class: 'bt-nav', 'aria-label': 'Settings pages'});
    for(const [v, t] of Object.entries(PREFS)) nav.append(btn(t, () => act('prefs-page', {view: v}), {'aria-current': String(v === view), 'data-key': 'prefs:nav:' + v}));
    top.append(el('h2', 'Settings', {id: 'bt-prefs-title'}), nav);
    const page = el('div', null, {class: 'bt-dialog-main'}), body = el('div', null, {class: 'bt-dialog-body bt-scroll', 'data-scroll': 'prefs:' + view});
    if(['general','models'].includes(view) && D.settings_problems?.length){const warning = el('div',null,{class:'bt-settings-warning',role:'alert'}); warning.append(el('b','Saved settings need attention')); for(const problem of D.settings_problems) warning.append(el('p',problem,{class:'bt-help'})); body.append(warning);}
    PAGES[view](body); page.append(el('h3', PREFS[view]), body);
    const x = btn('', () => act('prefs-close'), {class: 'bt-round bt-dialog-x', 'aria-label': 'Close settings', title: 'Close', 'data-key': 'prefs:close'}); x.append(icon('x'));
    box.append(top, page, x); scrim.replaceChildren(box);
  }
  const PAGES = {
    usage(body){if(transport) transport.usage(body); else body.append(el('p','Usage is available in running Dream. Sample conversations are not measured.',{class:'bt-help'}));},
    general(body){
      body.append(el('h4','Local account'), el('p','This workspace is protected by a local owner token. Provider sign-ins are stored in the system keyring and managed in Models. Dream has no separate account password here.',{class:'bt-help'}));
      body.append(el('h4','Appearance'),preferenceChoice('theme','Theme',[['dark','Dark'],['light','Light'],['system','System']]),preferenceChoice('accent','Accent',[['gold','Rose'],['black','Black']]));
      body.append(switchRow('Animate companions and avatar',!motionPaused,() => {
        motionPaused = !motionPaused; root.dataset.motion = motionPaused ? 'paused' : 'running';
        try{localStorage.setItem(MOTION_KEY, motionPaused ? 'paused' : 'running');}catch{}
        render();
      },'prefs:motion','Gentle motion in conversations and details. Your system’s reduced-motion setting takes priority.'));
      body.append(el('h4','Conversation'));
      const settings = [
        ['stream_replies','Stream replies','Show replies as they arrive. When off, completed and interrupted replies still appear.'],
        ['show_tool_activity','Show tool activity','Show ordinary tool calls and results. Approval requests and failures always remain visible.'],
        ['ask_before_external_email','Ask before sending external email','Requires a fresh confirmation for recognized email-sending tools. Stricter permission rules still apply.'],
        ['ask_before_purchases','Ask before purchases','Requires a fresh confirmation for recognized purchase tools. Stricter permission rules still apply.'],
        ['flag_unexpected_actions','Flag unexpected actions','Requests confirmation for tools whose effects Dream cannot classify. This does not identify every unexpected action.']
      ];
      for(const [key,label,help] of settings){
        if(key === 'ask_before_external_email') body.append(el('h4','Action confirmations'));
        const row = switchRow(label,D.preferences[key],() => savePreference({[key]:!D.preferences[key]}),'prefs:' + key,help);
        row.querySelector('button').disabled = state.preferenceSaving; body.append(row);
      }
      if(state.preferenceError) body.append(el('p',state.preferenceError,{class:'bt-help warn',role:'alert'}));
      if(state.preferenceSaving) body.append(el('p','Saving preferences…',{class:'bt-help',role:'status'}));
      const cards = ['clouds', 'rings'].map(v => {
        const on = state.style === v, b = btn('', () => act('style', {value: v}), {class: 'bt-choice', role: 'radio', 'aria-checked': String(on), 'data-key': 'prefs:style:' + v});
        const pics = el('span', null, {class: 'bt-style-pics'});
        for(const k of ['spark', 'echo', 'wisp']) pics.append(picture(k, 40, null, `prefs:${v}:${k}`, v));
        b.append(pics, el('span', v === 'clouds' ? 'Clouds' : 'Rings')); if(on) b.append(tick());
        return {value: v, key: 'prefs:style:' + v, el: b, checked: on};
      });
      body.append(el('h4', 'Bot pictures'), radios('Bot pictures', cards, {cls: 'bt-styles', choose: v => act('style', {value: v})}));
    },
    models(body){   // each engine's default, which every bot on it uses unless the bot picks its own
      const search = el('input',null,{type:'search',class:'bt-input','aria-label':'Search providers',placeholder:'Search providers','data-key':'prefs:providers:search'});
      search.value = state.providerQuery; search.oninput = () => {state.providerQuery = search.value; render();};
      body.append(search);
      const list = el('div', null, {class: 'bt-mlist'});
      for(const e of D.ENGINES){
        if(state.providerQuery && !(e.id + ' ' + e.label).toLowerCase().includes(state.providerQuery.trim().toLowerCase())) continue;
        const m = D.MODELS[e.id], row = el('div', null, {class: 'bt-mrow'}), mark = el('span', null, {class: 'bt-mark'}), g = el('div', null, {class: 'bt-grow'});
        if(e.mark) mark.append(keep('logo:prefs:' + e.id, () => el('img', null, {src: '/assets/provider-logos/' + e.mark + '.svg', alt: ''})));
        g.append(el('b', e.label)); row.append(mark, g);
        if(e.id === 'local') g.append(el('span', e.ready && m.model ? m.model : e.reason || 'No local model loaded'));
        else if(m.signed) g.append(el('span', m.account || 'Signed in'));
        const options = [['','Provider default'],...modelOptions(e.id, m.model)];
        if(e.id === 'local') g.append(el('span', e.id === 'local' ? 'Uses the model loaded in Dream' : 'No models to choose from yet'));
        else {
          row.append(selectField('Model', e.label + ' model', options, m.model, id => act('default-model', {engine: e.id, model: id}), 'prefs:model:' + e.id, !m.signed),
            selectField('Thinking', e.label + ' thinking', levels(e.id, m.model, m.effort), m.effort, v => act('default-effort', {engine: e.id, effort: v || null}), 'prefs:effort:' + e.id, !m.signed));
          if(!m.signed) row.append(el('p', transport ? e.reason || 'Sign in to this provider in Models.' : `Not signed in. Sign in to ${e.id === 'gemini' ? 'Antigravity' : e.label} in Dream's terminal, then reopen Settings.`, {class: 'bt-help'}));
        }
        if(e.id !== 'local' && options.length) row.append(modelProvenance(e.id, m.model));
        catalogControls(row,e.id);
        if(transport && e.id !== 'local') transport.signinControls(row, m, e);
        if(e.id === 'local' || m.choices.length) row.append(modelLimits(e,m));
        list.append(row);
      }
      if(!list.children.length) list.append(el('p','No matching providers. Clear the search to see all providers.',{class:'bt-help',role:'status'}));
      body.append(el('p', 'The model and thinking level every bot on that engine uses. A bot can pick its own in its Engine settings.', {class: 'bt-help'}), list);
    },
    apps(body){   // what bots can be given: apps and MCP servers, plugins, and the skills in Dream's library
      if(transport){transport.apps(body, D.APPS); return;}
      if(transport) body.append(el('p', 'Manage connections and plugin source review in Dream’s Settings. Allow connected apps separately in each bot’s details.', {class: 'bt-help'}));
      const A = D.APPS, servers = el('ul', null, {class: 'bt-plain'}), plugins = el('ul', null, {class: 'bt-plain'});
      for(const s of A.servers){
        const li = el('li', null, {class: 'bt-arow'}), g = el('div', null, {class: 'bt-grow'}); g.append(el('b', s.name), el('span', s.about));
        li.append(g, s.state === 'connect' ? btn('Connect', () => act('connect', {id: s.id}), {class: 'bt-pill', 'aria-label': 'Connect ' + s.name, 'data-key': 'prefs:connect:' + s.id})
          : toggle(s.state === 'on', s.name, () => act('server-toggle', {id: s.id}), 'prefs:server:' + s.id));
        if(transport) li.querySelectorAll('button').forEach(b => {b.disabled = true;});
        servers.append(li);
      }
      body.append(el('h4', 'Apps and MCP servers'), el('p', 'Connect an app once here. Each bot uses only the apps you allow in its details.', {class: 'bt-help'}), servers);
      if(!transport && state.addServer){
        const f = state.addServer, form = el('form', null, {class: 'bt-addform', 'aria-label': 'Add an MCP server'}), bar = el('div', null, {class: 'bt-bar'});
        const name = keep('add:name', () => el('input', null, {class: 'bt-input', autocomplete: 'off', 'data-key': 'prefs:add:name'}));
        const cmd = keep('add:cmd', () => el('input', null, {class: 'bt-input', autocomplete: 'off', spellcheck: 'false', 'data-key': 'prefs:add:cmd'}));
        const save = el('button', 'Add server', {type: 'submit', class: 'bt-pill gold', 'data-key': 'prefs:add:save'}), ready = () => {save.disabled = !(f.name.trim() && f.cmd.trim());};
        if(name.value !== f.name) name.value = f.name; if(cmd.value !== f.cmd) cmd.value = f.cmd; ready();
        name.oninput = () => {f.name = name.value; ready();}; cmd.oninput = () => {f.cmd = cmd.value; ready();};
        form.onsubmit = e => {e.preventDefault(); act('add-server-save');};
        const l1 = el('label', null, {class: 'bt-sel'}), l2 = el('label', null, {class: 'bt-sel'});
        l1.append(el('span', 'Name', {class: 'bt-label'}), name); l2.append(el('span', 'Command or URL', {class: 'bt-label'}), cmd);
        bar.append(btn('Cancel', () => act('add-server-cancel'), {class: 'bt-word', 'data-key': 'prefs:add:cancel'}), save);
        form.append(l1, l2, bar); body.append(form);
      } else if(!transport) {const bar = el('div', null, {class: 'bt-bar'}); bar.append(btn('Add an MCP server', () => act('add-server'), {class: 'bt-pill', 'data-key': 'prefs:add'})); body.append(bar);}
      for(const p of A.plugins){
        const li = el('li', null, {class: 'bt-arow'}), g = el('div', null, {class: 'bt-grow'}); g.append(el('b', p.name), el('span', p.about));
        if(p.review === 'reviewed') li.append(g, el('span', 'Reviewed', {class: 'bt-note'}), toggle(!!p.on, p.name, () => act('plugin-toggle', {id: p.id}), 'prefs:plugin:' + p.id));
        else {
          g.append(el('span', 'Needs your review before it can run', {class: 'needs'}));
          li.append(g, btn('Review', () => act('review', {id: p.id}), {class: 'bt-pill', 'aria-label': 'Review ' + p.name, 'aria-expanded': String(state.review === p.id), 'data-key': 'prefs:review:' + p.id}));
          if(state.review === p.id) li.append(el('p', "Dream shows the plugin's exact source for you to approve. Any change to the source asks again.", {class: 'bt-help'}));
        }
        if(transport) li.querySelectorAll('button').forEach(b => {b.disabled = true;});
        plugins.append(li);
      }
      body.append(el('h4', 'Plugins'), plugins, el('h4', 'Skills'), el('p', plural(A.skills, 'skill') + " in Dream's library."),
        el('p', transport ? 'Create a playbook in a bot’s Skills. Import an installed skill from a bot’s Skills panel.' : "To give a bot a skill, open the bot's Skills and choose Add from Dream's skills.", {class: 'bt-help'}));
    },
  };

  // Every change goes through here, then one redraw.
  function withLine(text, m){   // text with the proposal's line added at the end of its section, or of the file
    const lines = text.split('\n'), at = lines.findIndex(l => l.trim() === '## ' + m.heading);
    if(at < 0) return text.replace(/\n*$/, '\n') + '- ' + m.line + '\n';
    let end = at + 1; while(end < lines.length && !lines[end].startsWith('## ') && lines[end].trim() !== '') end++;
    lines.splice(end, 0, '- ' + m.line); return lines.join('\n');
  }
  function saveFile(c, file, t){   // the text it replaces becomes an earlier version, and Undo last save can bring it back
    const before = textOf(c, file); setText(c, file, t);
    c.undo[file] = before; c.saved[file] = 'Saved just now'; c.versions[file].unshift({at: 'Earlier today', text: before});
  }
  function closeOpen(c, label){for(const m of c.messages) if(pending(m)){if(m.t === 'choice') m.closed = label; else m.state = label; m.v++;}}
  function nextFocus(c, fromId){   // the next open request below the one just answered, then the nearest above it, then the message box
    const i = c.messages.findIndex(m => m.id === fromId), m = [...c.messages.slice(i + 1), ...c.messages.slice(0, Math.max(i, 0)).reverse()].find(pending);
    return m ? `card:${m.id}:${m.t === 'choice' ? 0 : m.t === 'proposal' ? (refusal(m, c) ? 'discard' : 'apply') : (m.actions || ['allow'])[0]}` : 'foot:text';
  }
  function act(type, p = {}){
    const c = current();
    if(type==='create'&&state.fresh.effort&&!(modelOf(state.fresh.engine,state.fresh.model)?.[2]||[]).includes(state.fresh.effort))return;
    if(type==='bot-effort'&&p.effort&&!(modelOf(c?.engine,c?.model?.id)?.[2]||[]).includes(p.effort))return;
    if(type==='default-effort'&&p.effort&&!(modelOf(p.engine,D.MODELS[p.engine]?.model)?.[2]||[]).includes(p.effort))return;
    if(transport && !LOCAL_ACTIONS.has(type)) return liveAct(type, p, c);
    switch(type){
      case 'select': if(recoveryDialog) recoveryDialog.dialog.close(); state.panelFrom = null; state.sel = {kind: p.kind, id: p.id}; state.pane = 'chat'; state.pendingEngine = state.pendingPerm = state.versions = state.removed = null;
        state.wide = false;   // wide mode belongs to the bot it was opened for
        if(current()) current().unread = false;
        if(state.panel && state.panel !== 'new') state.panel = 'home';
        state.focus = p.from === 'member' ? 'head:who' : narrow() ? 'chat:log' : null; break;   // on a phone the list has gone: its chat
      case 'back': state.pane = 'list'; state.focus = `row:${state.sel.kind}:${state.sel.id}`; break;
      case 'search': state.search = state.search === null ? '' : null; state.focus = state.search === null ? 'side:search' : 'side:find'; break;
      case 'new': state.panel = 'new'; state.wide = false; state.focus = 'new:name'; break;
      case 'toggle-panel': state.panel = state.panel && state.panel !== 'new' ? null : 'home'; state.wide = false;
        state.panelFrom = p.from || 'head:who'; state.focus = state.panel ? (state.sel.kind === 'bot' ? 'home:instructions' : 'panel:close') : state.panelFrom; break;
      case 'panel': if(!VIEWS.includes(p.view)) break;   // a view this page does not have changes nothing
        state.panel = p.view; state.item = p.item ?? 0; state.versions = state.removed = null; state.pendingEngine = state.pendingPerm = null;
        if(!WIDE.includes(p.view)) state.wide = false; state.focus = p.focus || 'panel:back'; break;
      case 'panel-back': {const from = state.panel; state.panel = from === 'skill' ? 'skills' : from === 'routine' ? 'routines' : 'home'; state.wide = false;
        state.versions = state.removed = state.pendingEngine = state.pendingPerm = null;
        state.focus = from === 'skill' ? 'skills:open:' + itemOf(c.skills)?.id : from === 'routine' ? 'routines:open:' + itemOf(c.routines)?.id : 'home:' + from; break;}
      case 'panel-close': state.panel = null; state.wide = false; state.removed = state.pendingEngine = state.pendingPerm = null; state.focus = c ? state.panelFrom || 'head:who' : 'side:new'; break;
      case 'wide': state.wide = !state.wide; break;
      case 'send': {
        const waiting = state.sel.kind === 'bot' && busy(c) && c.engine !== 'local' && [...c.messages].reverse().find(x => x.queued);
        if(waiting){waiting.text += '\n' + p.text; waiting.v++; state.scrollEnd = true; announce('Added to your queued message.'); break;}   // one message waits
        const m = {t: 'msg', who: 'you', at: 'Now', text: p.text, id: 'm' + (++mid), v: 0};
        if(state.sel.kind === 'bot' && busy(c)){
          if(c.engine === 'local'){m.note = 'Read at its next step'; announce(`${c.name} will read this at its next step.`);}
          else {m.queued = true; announce(`Queued. ${c.name} reads this when it finishes its current task.`);}
        } else if(state.sel.kind === 'bot'){c.status = 'working';}
        c.messages.push(m); state.scrollEnd = true; settle(c); break;
      }
      case 'stop': closeOpen(c, 'Closed: you stopped the task'); c.status = 'idle'; c.resume = false; settle(c); announce(c.name + ' stopped.'); state.focus = 'foot:text'; break;
      case 'queue-send': closeOpen(c, 'Closed: you stopped the task'); for(const m of c.messages) if(m.queued){m.queued = false; m.v++;} c.status = 'working'; state.focus = 'foot:text'; break;
      case 'queue-cancel': c.messages = c.messages.filter(m => !m.queued); settle(c); state.focus = 'foot:text'; break;
      case 'queue-edit': {const m = [...c.messages].reverse().find(x => x.queued); if(!m) break; c.messages = c.messages.filter(x => x !== m);
        const k = composers.get(state.sel.kind + ':' + c.id);   // back in the box, before anything you were already typing
        if(k){k.text.value = m.text + (k.text.value.trim() ? '\n' + k.text.value : ''); k.send.disabled = false; k.fit();} settle(c); state.focus = 'foot:text'; break;}
      case 'answer': {
        const m = c.messages.find(x => x.id === p.id); if(!m || !offers(m, c).includes(p.action)) break;   // only what its card offers
        if(m.t === 'approval'){m.state = APPROVE[p.action][1]; if(p.action !== 'deny') c.resume = true;}   // what it was allowed to do, it goes on doing
        else if(m.t === 'proposal'){
          const key = c.id + ':instructions';   // an unsaved draft of BOT.md gets the line too, so nothing typed is lost
          if(p.action === 'apply'){saveFile(c, 'instructions', withLine(c.instructions, m)); if(state.edits[key] !== undefined) state.edits[key] = withLine(state.edits[key], m); m.state = 'Applied to BOT.md';}
          else if(p.action === 'edit'){state.edits[key] = withLine(state.edits[key] ?? c.instructions, m); m.state = 'Opened in Instructions';
            state.panel = 'instructions'; state.versions = state.pendingEngine = state.pendingPerm = null; state.focus = 'ed:instructions';}
          else m.state = 'Discarded';
        } else if(m.t === 'failed'){if(p.action === 'run'){m.state = 'Started again'; c.status = 'working';} else {state.panel = 'routines'; state.focus = 'panel:back';}}
        m.v++; settle(c); if(!state.focus) state.focus = nextFocus(c, m.id); break;
      }
      case 'choose': {const m = c.messages.find(x => x.id === p.id); if(!m || !pending(m) || int(p.i, 0, m.options.length - 1, null) === null) break;
        m.picked = p.i; m.v++; settle(c); announce('Answered: ' + m.options[p.i]); state.focus = nextFocus(c, m.id); break;}
      case 'memory-undo': {const m = c.messages.find(x => x.id === p.id); if(!m) break;
        c.memory = c.memory.split('\n').filter(l => l.replace(/^- /, '').trim() !== m.text).join('\n');
        m.t = 'line'; m.text = 'Removed from memory: “' + m.text + '”'; m.v++; state.focus = 'foot:text'; break;}
      case 'save': {const key = c.id + ':' + p.file; if(!dirty(c, p.file) || state.edits[key].length > (LIMITS[p.file] ?? Infinity)) break;
        saveFile(c, p.file, state.edits[key]); delete state.edits[key]; state.restored = null; state.focus = 'ed:' + p.file.split(':')[0]; announce('Saved.'); break;}
      case 'discard': delete state.edits[c.id + ':' + p.file]; state.restored = null; state.focus = 'ed:' + p.file.split(':')[0]; break;
      case 'undo-save': {const prev = c.undo[p.file]; if(prev === null || dirty(c, p.file)) break;   // never over a draft
        const undone = textOf(c, p.file); setText(c, p.file, prev); c.undo[p.file] = null; c.saved[p.file] = 'Restored the previous version';
        c.versions[p.file][0] = {at: 'Earlier today', text: undone};   // the save it took back stays among the earlier versions
        delete state.edits[c.id + ':' + p.file]; state.focus = 'ed:' + p.file.split(':')[0]; announce('Went back to the version before your last save.'); break;}
      case 'versions': state.versions = state.versions === p.file ? null : p.file; break;
      case 'restore': {const v = c.versions[p.file]?.[p.i]; if(!v) break;   // into the editor as a draft: nothing is saved until Save changes
        const key = c.id + ':' + p.file; state.edits[key] = v.text; state.restored = {key, at: v.at}; state.focus = 'ed:' + p.file.split(':')[0];
        announce(`Loaded the version from ${v.at}. Save changes to keep it.`); break;}
      case 'engine': if(p.id === c.engine || !engine(p.id).ready) break; if(busy(c)){state.pendingEngine = p.id; state.focus = 'engine:confirm'; break;} switchEngine(c, p.id); break;
      case 'engine-confirm': if(state.pendingEngine) switchEngine(c, state.pendingEngine); state.pendingEngine = null; state.focus = 'engine:' + c.engine; break;
      case 'engine-keep': state.pendingEngine = null; state.focus = 'engine:' + c.engine; break;
      case 'perm': if(!D.PERMISSIONS[c.engine].some(([v]) => v === p.value)) break;   // only a level this engine has
        if(p.value === 'auto'){state.pendingPerm = 'auto'; state.focus = 'perm:keep'; break;} c.permission = p.value; break;
      case 'perm-confirm': c.permission = state.pendingPerm; state.pendingPerm = null; state.focus = 'perm:' + c.permission; break;
      case 'perm-keep': state.pendingPerm = null; state.focus = 'perm:' + c.permission; break;
      case 'picture': if(KINDS.includes(p.value)) c.picture = p.value; break;
      case 'style': state.style = p.value === 'rings' ? 'rings' : 'clouds'; try{localStorage.setItem(PKEY, state.style);}catch{} break;   // every picture on the page
      case 'prefs': state.prefs = isPrefs(p.view) ? p.view : 'general'; state.prefsFrom = p.from || null; state.focus = 'prefs:nav:' + state.prefs; break;
      case 'prefs-page': if(isPrefs(p.view)){state.prefs = p.view; state.addServer = state.review = null;} state.focus = 'prefs:nav:' + state.prefs; break;
      case 'prefs-close': state.focus = state.prefsFrom || 'side:settings'; state.prefs = state.prefsFrom = state.addServer = state.review = null; break;
      case 'preferences': D.preferences = preferences({...D.preferences,...p.patch}); break;
      case 'default-limits': if(D.MODELS[p.engine]) Object.assign(D.MODELS[p.engine],{context_window:p.context_window,max_output_tokens:p.max_output_tokens}); break;
      case 'default-model': {const m = D.MODELS[p.engine], to = modelOf(p.engine, p.model); if(!m?.signed || !to) break; m.model = to[0]; m.effort = null; break;}
      case 'default-effort': {const m = D.MODELS[p.engine]; if(m?.signed && (p.effort === null || modelOf(p.engine, m.model)?.[2].includes(p.effort))) m.effort = p.effort; break;}
      case 'bot-model': {const to = modelOf(c.engine, p.id); c.model = to ? {id: to[0], effort: null} : null; break;}
      case 'bot-effort': if(c.model && (p.effort === null || modelOf(c.engine, c.model.id)?.[2].includes(p.effort))) c.model.effort = p.effort; break;
      case 'app-toggle': if(c.apps.includes(p.id)) c.apps = c.apps.filter(id => id !== p.id);
        else if(server(p.id)?.state === 'on') c.apps = [...c.apps, p.id]; break;
      case 'connect': {const s = server(p.id); if(s?.state === 'connect'){s.state = 'on'; announce(s.name + ' connected.');} state.focus = 'prefs:server:' + p.id; break;}
      case 'server-toggle': {const s = server(p.id); if(s && s.state !== 'connect') s.state = s.state === 'on' ? 'off' : 'on'; break;}
      case 'add-server': state.addServer = {name: '', cmd: ''}; state.focus = 'prefs:add:name'; break;
      case 'add-server-cancel': state.addServer = null; state.focus = 'prefs:add'; break;
      case 'add-server-save': {const name = state.addServer?.name.trim(), about = state.addServer?.cmd.trim(); if(!name || !about) break;
        const id = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') + '-' + (++mid);
        D.APPS.servers.push({id, name, about, state: 'on'}); state.addServer = null; state.focus = 'prefs:server:' + id; announce(name + ' added.'); break;}
      case 'plugin-toggle': {const pl = D.APPS.plugins.find(x => x.id === p.id); if(pl?.review === 'reviewed') pl.on = !pl.on; break;}
      case 'review': state.review = state.review === p.id ? null : p.id; break;
      case 'notify': c.notify = !c.notify; break;
      case 'can-save': c.canSave = !c.canSave; break;
      case 'skill-toggle': {const s = c.skills.find(x => x.id === p.id); if(s) s.on = !s.on; break;}
      case 'routine-toggle': {const r = c.routines.find(x => x.id === p.id); if(r) r.on = !r.on; break;}
      case 'routine-edit': {const r = c.routines.find(x => x.id === p.id); if(!r) break; const d = draftOf(c, r);   // How often, or a day of the week
        if(EVERY.includes(p.every)){d.every = p.every; if(d.every === 'week' && !d.days.length) d.days = [0];}
        if(Number.isInteger(p.day)) d.days = d.days.includes(p.day) ? d.days.filter(x => x !== p.day) : [...d.days, p.day].sort((x, y) => x - y);
        break;}
      case 'routine-save': {const r = c.routines.find(x => x.id === p.id), d = r && state.routineDrafts[c.id + ':' + r.id];
        if(!d || d.every === 'week' && !d.days.length) break;
        if(WHEN.some(k => String(d[k]) !== String(r[k]))) r.next = null;   // the runner works out the next run again (DREAM-300)
        Object.assign(r, {name: d.name.trim() || r.name, instruction: d.instruction, every: d.every, days: [...d.days], day: d.day, n: d.n, at: d.at, tz: d.tz});
        delete state.routineDrafts[c.id + ':' + r.id]; state.focus = 'routine:name'; announce('Routine saved.'); break;}
      case 'routine-discard': delete state.routineDrafts[c.id + ':' + p.id]; state.focus = 'routine:name'; break;
      case 'test-run': {const r = c.routines.find(x => x.id === p.id); if(!r) break;
        c.messages.push({t: 'routine', name: r.name + ' (test run)', at: 'Now', id: 'm' + (++mid), v: 0}); c.status = 'working'; state.scrollEnd = true; announce('Test run started.'); break;}
      case 'view-run': if(c.messages.some(m => m.id === p.id)){state.panel = null; state.wide = false; state.reveal = p.id; state.focus = 'chat:log';} break;
      case 'file-remove': {const i = c.files.findIndex(f => f.name === p.name); if(i < 0) break;   // with Undo, at once, instead of a question
        state.removed = {bot: c.id, file: c.files.splice(i, 1)[0], i}; announce(`Removed ${p.name}.`); state.focus = 'files:undo'; break;}
      case 'file-undo': {const r = state.removed; if(r?.bot !== c.id) break; c.files.splice(Math.min(r.i, c.files.length), 0, r.file);
        state.removed = null; announce(`${r.file.name} is back.`); state.focus = 'files:choose'; break;}
      case 'create': {
        const f = state.fresh, name = f.name.trim(); if(!name){state.focus = 'new:name'; break;}
        const id = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') + '-' + (++mid);
        const b = {id, name, label: '', engine: f.engine, picture: pickKind([D.bots[0]?.picture]), status: 'idle', unread: false, instructions: f.instructions, memory: '', canSave: false,
          saved: {instructions: 'Saved just now', memory: ''}, notify: true, model: f.model ? {id: f.model, effort: f.effort} : null,
          messages: [{t: 'day', text: 'Today'}, {t: 'msg', who: 'bot', at: 'Now', text: `Hi, I'm ${name}. Once I'm connected I'll say back what I understood from my instructions, so you can fix anything I got wrong.`}]};
        normalize(b, D.bots.length); D.bots.unshift(b);
        state.fresh = freshBot(); kept.delete('new:name'); kept.delete('new:ins');
        state.sel = {kind: 'bot', id}; state.pane = 'chat'; state.panel = 'instructions'; state.focus = 'ed:instructions'; announce(name + ' created.'); break;
      }
    }
    render();
    if(transport && type === 'select') transport.dispatch(type, p, state.sel);
  }
  function switchEngine(c, id){
    closeOpen(c, 'Closed: switched engine');
    c.engine = id; c.status = 'idle'; c.resume = false;
    c.permission = D.PERMISSIONS[id][0][0];   // the new engine's safest level; Grok's "without asking" only through its warning
    c.model = null;                           // and the new engine's default model, from Settings
    c.messages.push({t: 'line', text: `Switched to ${engine(id).label}. ${perm(c)[1]}.`, id: 'm' + (++mid), v: 0});
    state.scrollEnd = true; settle(c); announce('Switched to ' + engine(id).label + '.');
  }

  // Local navigation and drafts never write to the host. All saved changes cross this boundary.
  const LOCAL_ACTIONS = new Set(['select', 'back', 'search', 'new', 'toggle-panel', 'panel', 'panel-back', 'panel-close',
    'wide', 'discard', 'versions', 'restore', 'engine-keep', 'perm-keep', 'prefs', 'prefs-page', 'prefs-close',
    'routine-edit', 'routine-discard', 'view-run']);
  async function liveAct(type, payload, c){
    let p = {...payload}, action = type;
    const sel = {...state.sel}, key = c && c.id + ':' + p.file;
    if(type === 'engine' && busy(c)){state.pendingEngine = p.id; state.focus = 'engine:confirm'; render(); return;}
    if(type === 'perm' && p.value === 'auto'){state.pendingPerm = p.value; state.focus = 'perm:keep'; render(); return;}
    if(type === 'engine-confirm'){action = 'engine'; p = {id: state.pendingEngine, confirm: true};}
    if(type === 'perm-confirm'){action = 'perm'; p = {value: state.pendingPerm, confirm: true};}
    if(type === 'create') p = {...state.fresh};
    if(type === 'save') p.text = state.edits[key];
    if(type === 'routine-save') p.routine = structuredClone(state.routineDrafts[c.id + ':' + p.id]);
    const compose = composers.get(sel.kind + ':' + sel.id), before = compose?.text.value;
    const lastQueued = type === 'queue-edit' ? c?.queue_summary?.at(-1) : undefined;
    const queued = type === 'queue-edit' && [...(c?.messages || [])].reverse().find(m => m.queued && (!lastQueued || m.id === lastQueued.id));
    if(type === 'queue-edit'){if(!queued) return; p.id = queued.id;}
    const cardBefore = type === 'answer' && c.messages.find(m => m.id === p.id);
    if(cardBefore?.t === 'setup' && p.action === 'edit'){transport.editSetup(cardBefore, sel); return;}
    const proposal = cardBefore?.t === 'proposal' ? {...cardBefore} : null;
    if(cardBefore?.t === 'failed'){
      if(p.action === 'routines'){act('panel', {view: 'routines'}); return;}
      const r = c.routines.find(r => r.id === cardBefore.routine_id);
      if(!r){transport.notice('Open Routines and choose a saved routine to run again.', true); return;}
      action = 'test-run'; p = {id: r.id};
    }
    const removed = type === 'file-remove' && c.files.find(f => f.name === p.name);
    const result = await transport.dispatch(action, p, sel);
    if(!result) return; // Failed drafts and pending cards stay available.
    if(type === 'send' && compose && compose.text.value === before){compose.text.value = ''; compose.send.disabled = true; compose.fit();}
    if(type === 'save' && state.edits[key] === p.text) delete state.edits[key];
    if(type === 'routine-save' && JSON.stringify(state.routineDrafts[c.id + ':' + p.id]) === JSON.stringify(p.routine)) delete state.routineDrafts[c.id + ':' + p.id];
    if(type === 'queue-edit' && queued && compose){compose.text.value = queued.text + (compose.text.value ? '\n' + compose.text.value : ''); compose.send.disabled = false; compose.fit();}
    if(proposal && p.action === 'apply' && state.edits[c.id + ':instructions'] !== undefined)
      state.edits[c.id + ':instructions'] = withLine(state.edits[c.id + ':instructions'], proposal);
    if(proposal && p.action === 'edit'){
      const k = c.id + ':instructions'; state.edits[k] = withLine(state.edits[k] ?? c.instructions, proposal);
      state.panel = 'instructions'; state.focus = 'ed:instructions';
    }
    if(type === 'file-remove') state.removed = {bot: c.id, file: removed};
    if(type === 'file-undo') state.removed = null;
    if(type === 'engine-confirm') state.pendingEngine = null;
    if(type === 'perm-confirm') state.pendingPerm = null;
    if(result.bot_id){state.sel = {kind: 'bot', id: result.bot_id}; state.panel = 'instructions'; state.pane = 'chat';
      if(type === 'create' && JSON.stringify(state.fresh) === JSON.stringify(p)) state.fresh = freshBot(p.engine);}
    if(result.group_id){state.sel = {kind: 'group', id: result.group_id}; state.panel = null; state.pane = 'chat';}
    if(type === 'routine-new' && result.id){state.panel = 'routine'; state.item = result.id;}
    if(type === 'skill-new' || type === 'skill-delete'){state.panel = 'skills';}
    if(type === 'routine-delete') state.panel = 'routines';
    if(type === 'delete' || type === 'group-delete') state.panel = null;
    state.scrollEnd = type === 'send';
    render();
    if(result.bot_id || result.group_id) await transport.dispatch('select', {...state.sel}, state.sel);
    return result;
  }
  function update(snapshot){
    // Message cards close over their objects: preserve those identities so an answered card updates in place.
    const previous = new Map([...D.bots, ...D.groups].map(c => [c.id, c]));
    for(const e of snapshot.ENGINES||[]){const before=D.MODELS[e.id],after=snapshot.MODELS?.[e.id];if(before?.signed!==after?.signed||before?.account!==after?.account){catalogs.delete(e.id);catalogReads.delete(e.id);}}
    Object.assign(D, snapshot);
    D.preferences = preferences(D.preferences);
    D.MODELS.unknown = {signed: false, choices: [], model: null, effort: null}; D.PERMISSIONS.unknown = READ_ONLY;
    D.bots.forEach(normalize);
    D.groups.forEach(g => stampIds(g.messages));
    for(const c of [...D.bots, ...D.groups]){
      const old = previous.get(c.id), messages = new Map((old?.messages || []).map(m => [m.id, m]));
      c.messages = c.messages.map(m => {
        const before = messages.get(m.id); if(!before) return m;
        const v = before.v || 0, open = before.open, full = before.full;
        for(const key of Object.keys(before)) if(!(key in m)) delete before[key];
        Object.assign(before, m, {v: v + 1, open, full}); return before;
      });
    }
    if(!current()) state.sel = {kind: 'bot', id: D.bots[0]?.id};
    state.style = D.style === 'rings' ? 'rings' : 'clouds';
    render();
    checkRecovery();
  }

  function trap(e){   // Tab and Shift+Tab go round the Settings dialog's own controls
    const all = [...scrim.querySelectorAll('button,input,select,textarea,[tabindex]')].filter(n => n.tabIndex >= 0 && !n.disabled && n.getClientRects().length);
    const i = all.indexOf(document.activeElement), last = all.length - 1;
    if(i < 0 || (e.shiftKey ? i === 0 : i === last)){e.preventDefault(); all[e.shiftKey ? last : 0]?.focus();}
  }
  document.addEventListener('keydown', e => {
    if(root.querySelector('dialog[open]')) return;
    const newBot = (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'n';
    if(state.prefs){   // Settings is modal: Escape closes it, Tab stays in it, and the page's own keys wait
      if(e.key === 'Escape'){e.preventDefault(); act('prefs-close');} else if(e.key === 'Tab') trap(e); else if(newBot) e.preventDefault();
      return;
    }
    if(newBot){e.preventDefault();
      if(state.panel === 'new'){state.focus = 'new:name'; render();} else act('new');}
    else if(e.key === 'Escape' && !e.defaultPrevented && !e.isComposing){   // Escape closes only what the focus is in
      const at = document.activeElement;
      if(at === searchBox){e.preventDefault(); act('search'); return;}
      if(at && at !== document.body && !panel.contains(at)) return;     // typing a message, say: the details stay as they are
      if(state.pendingEngine) act('engine-keep'); else if(state.pendingPerm) act('perm-keep');
      else if(state.panel && !['home', 'new'].includes(state.panel)) act('panel-back'); else if(state.panel) act('panel-close');
    }
  });
  window.addEventListener('resize', () => {if(state.panel) showWidth();});   // a smaller window narrows what shows, not your choice
  window.DreamBots = {act, state, update, render, data: D};   // the look's tests drive the page through the same door as a click
  render();
  transport?.ready(window.DreamBots);
})();
