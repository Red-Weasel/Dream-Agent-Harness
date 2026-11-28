/* DREAM-780 (the owner: [feedback]): the Agents page, in Dream's menu after Chat. The saved agents on the left, one
   agent's settings on the right, one field per row. Everything is kept by /api/dream-agents; nothing here runs an
   agent except "Try it", which starts the SAVED agent in the open conversation. An edit that is not saved yet stays
   with its agent while another is looked at; it is never dropped by switching. Nothing is read unless the page shows. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const root = document.documentElement;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = String(text ?? ''); if (cls) n.className = cls; return n; };
  const btn = (text, cls, fn) => { const n = el('button', text, cls); n.type = 'button'; if (fn) n.addEventListener('click', fn); return n; };
  const TOOLS = [
    ['internet', 'Internet', 'Search and open web pages'],
    ['shell', 'Shell commands', 'Run commands on this computer'],
    ['edit', 'Edit files', 'Write, change and delete files'],
    ['computer', 'Its own computer', 'A private computer with a screen, browser and shell'],
    ['media', 'Images and media', 'Look at images and read media files'],
    ['apps', 'Connected apps', 'Use the apps connected to Dream']];
  const ACCESS = [['', 'Same as the conversation'], ['plan', 'Read only'], ['ask', 'Ask before changes'],
    ['accept-edits', 'May edit files'], ['auto', 'Full auto']];
  const SKILL_NAME = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/;   // what a saved agent may name (dream_agents.py)
  const MAX_SKILLS = 12, MAX_INSTRUCTIONS = 16000;

  // ---- the page ----
  const page = el('section', undefined, 'dream-library ag');
  page.id = 'dream-agents-page'; page.hidden = true; page.setAttribute('aria-label', 'Agents');
  const side = el('aside', undefined, 'ag-side');
  const sideHead = el('div', undefined, 'ag-side-head');
  const fresh = btn('New agent', 'ag-new', () => create(blank(), true)); fresh.id = 'ag-new';
  sideHead.append(el('h1', 'Agents'), fresh);
  const list = el('ul', undefined, 'ag-list'); list.id = 'ag-list'; list.setAttribute('aria-label', 'Saved agents');
  side.append(sideHead, list);

  const main = el('div', undefined, 'ag-main');
  const wait = el('div', undefined, 'ag-wait');
  const waitText = el('p', 'Loading agents…'); waitText.id = 'ag-wait'; waitText.setAttribute('role', 'status');
  const loadProblem = el('p', '', 'ag-load-problem'); loadProblem.id = 'ag-load-problem'; loadProblem.setAttribute('role', 'alert'); loadProblem.hidden = true;
  const retry = btn('Retry', 'ag-retry', () => load()); retry.hidden = true;
  wait.append(waitText, loadProblem, retry);
  const form = el('form', undefined, 'ag-editor'); form.id = 'ag-editor'; form.noValidate = true; form.hidden = true;
  form.setAttribute('aria-label', 'Agent settings');
  main.append(wait, form);
  page.append(side, main);
  document.querySelector('.split')?.append(page);

  const row = (labelNode, ...controls) => { const r = el('div', undefined, 'ag-row'), c = el('div', undefined, 'ag-control'); c.append(...controls); r.append(labelNode, c); return r; };
  const labelFor = (text, control) => { const l = el('label', text, 'ag-label'); l.htmlFor = control.id; return l; };
  const caption = (text, id) => { const s = el('span', text, 'ag-label'); s.id = id; return s; };

  const problem = el('p', '', 'ag-problem'); problem.id = 'ag-problem'; problem.setAttribute('role', 'status'); problem.hidden = true;

  const nameInput = el('input'); nameInput.id = 'ag-name'; nameInput.type = 'text'; nameInput.maxLength = 80; nameInput.autocomplete = 'off';
  const about = el('input'); about.id = 'ag-about'; about.type = 'text'; about.maxLength = 200; about.autocomplete = 'off';
  about.placeholder = 'What this agent is for, in one line';
  const instructions = el('textarea'); instructions.id = 'ag-instructions'; instructions.rows = 16; instructions.maxLength = MAX_INSTRUCTIONS; instructions.spellcheck = true;
  const counter = el('p', '0 / 16,000', 'ag-quiet ag-counter'); counter.id = 'ag-counter';
  instructions.setAttribute('aria-describedby', counter.id);

  // Model: the main conversation's, or one chosen here (the same provider pills and catalog as Workspace tools).
  const modeGroup = el('div', undefined, 'ag-seg'); modeGroup.setAttribute('role', 'radiogroup'); modeGroup.setAttribute('aria-labelledby', 'ag-model-label');
  const modeRadio = (id, value, text) => { const wrap = el('label', undefined, 'ag-seg-item'), input = el('input'); input.type = 'radio'; input.name = 'ag-model-mode'; input.id = id; input.value = value; wrap.append(input, el('span', text)); modeGroup.append(wrap); return input; };
  const modeSame = modeRadio('ag-model-same', 'same', 'Same as the main conversation');
  const modeChoose = modeRadio('ag-model-choose', 'choose', 'Choose a model');
  const chooser = el('div', undefined, 'ag-chooser'); chooser.hidden = true;
  const providerBar = el('div', undefined, 'ag-providers'); providerBar.setAttribute('role', 'group'); providerBar.setAttribute('aria-label', "This agent's provider");
  const modelInput = el('input'); modelInput.id = 'ag-model'; modelInput.setAttribute('aria-label', 'Model'); modelInput.maxLength = 256;
  const effortSel = el('select'); effortSel.id = 'ag-effort'; effortSel.setAttribute('aria-label', 'Effort');
  const modelLabel = el('label', 'Model', 'ag-sublabel'); modelLabel.htmlFor = modelInput.id; modelLabel.append(modelInput);
  const effortLabel = el('label', 'Effort', 'ag-sublabel'); effortLabel.htmlFor = effortSel.id; effortLabel.append(effortSel);
  const modelPair = el('div', undefined, 'ag-pair'); modelPair.append(modelLabel, effortLabel);
  const modelHost = el('div', undefined, 'ag-model-host');
  chooser.append(providerBar, modelPair, modelHost);

  const access = el('select'); access.id = 'ag-access';
  for (const [value, text] of ACCESS) { const o = el('option', text); o.value = value; access.append(o); }
  const accessNote = el('p', 'An agent can never do more than the conversation it runs in.', 'ag-quiet'); accessNote.id = 'ag-access-note';
  access.setAttribute('aria-describedby', accessNote.id);
  // Read only is stricter than it sounds: Dream runs no command at all for it, so such an agent cannot run a test.
  const noteAccess = () => { accessNote.textContent = (access.value === 'plan'
    ? 'Read only: it can read and search, but cannot run any command or test. ' : '') + 'An agent can never do more than the conversation it runs in.'; };
  access.addEventListener('change', noteAccess);

  const toolBox = el('div', undefined, 'ag-tools'); toolBox.setAttribute('role', 'group'); toolBox.setAttribute('aria-labelledby', 'ag-tools-label');
  const switches = new Map();
  for (const [key, text, hint] of TOOLS) {
    const s = btn(undefined, 'ag-switch', () => { s.setAttribute('aria-checked', String(s.getAttribute('aria-checked') !== 'true')); changed(); });
    s.id = 'ag-tool-' + key; s.setAttribute('role', 'switch'); s.setAttribute('aria-checked', 'true'); s.setAttribute('aria-label', text);
    const track = el('span', undefined, 'ag-track'); track.setAttribute('aria-hidden', 'true'); track.append(el('span', undefined, 'ag-knob'));
    const words = el('span', undefined, 'ag-switch-text'), small = el('small', hint); small.id = 'ag-tool-' + key + '-hint';
    s.setAttribute('aria-describedby', small.id); words.append(el('strong', text), small);
    s.append(track, words); toolBox.append(s); switches.set(key, s);
  }

  const chips = el('ul', undefined, 'ag-chips'); chips.id = 'ag-skills'; chips.setAttribute('aria-label', 'Chosen skills');
  const noSkills = el('p', 'No skills. The agent can still find skills by itself.', 'ag-quiet'); noSkills.id = 'ag-skills-empty';
  const picker = el('div', undefined, 'ag-picker');
  const skillSearch = el('input'); skillSearch.id = 'ag-skill-search'; skillSearch.type = 'text'; skillSearch.autocomplete = 'off';
  skillSearch.placeholder = 'Add a skill…'; skillSearch.setAttribute('role', 'combobox'); skillSearch.setAttribute('aria-label', 'Add a skill');
  skillSearch.setAttribute('aria-autocomplete', 'list'); skillSearch.setAttribute('aria-expanded', 'false');
  const skillMenu = el('ul', undefined, 'ag-skill-menu'); skillMenu.id = 'ag-skill-menu'; skillMenu.setAttribute('role', 'listbox'); skillMenu.setAttribute('aria-label', 'Installed skills'); skillMenu.hidden = true;
  skillSearch.setAttribute('aria-controls', skillMenu.id);
  picker.append(skillSearch, skillMenu);

  const actions = el('div', undefined, 'ag-actions');
  const buttons = el('div', undefined, 'ag-buttons');
  const save = el('button', 'Save', 'ag-primary'); save.type = 'submit'; save.id = 'ag-save';
  const duplicate = btn('Duplicate', 'ag-ghost', () => { const d = collect(); create({ ...d, name: ((d.name.trim() || 'Agent') + ' copy').slice(0, 80) }, true); }); duplicate.id = 'ag-duplicate';
  const remove = btn('Delete', 'ag-ghost', () => removeAsked()); remove.id = 'ag-delete';
  const discard = btn('Discard changes', 'ag-link', () => { drafts.delete(selected); fill(current()); say('Changes discarded.'); }); discard.id = 'ag-discard'; discard.style.visibility = 'hidden';
  buttons.append(save, duplicate, remove, discard);
  const confirmBox = el('div', undefined, 'ag-confirm'); confirmBox.id = 'ag-confirm'; confirmBox.setAttribute('role', 'group'); confirmBox.hidden = true;
  const confirmText = el('span', '', 'ag-confirm-text'); confirmText.id = 'ag-confirm-text'; confirmBox.setAttribute('aria-labelledby', confirmText.id);
  const confirmYes = btn('Delete', 'ag-danger', () => confirmed()); confirmYes.id = 'ag-confirm-yes';
  const confirmNo = btn('Cancel', 'ag-ghost', () => { confirming = ''; draw(); remove.focus(); }); confirmNo.id = 'ag-confirm-no';
  confirmBox.append(confirmText, confirmYes, confirmNo);
  const notes = el('div', undefined, 'ag-notes');
  const savedNote = el('span', '', 'ag-saved'); savedNote.id = 'ag-status'; savedNote.setAttribute('role', 'status');
  const errorNote = el('span', '', 'ag-error'); errorNote.id = 'ag-error'; errorNote.setAttribute('role', 'alert');
  notes.append(savedNote, errorNote);
  actions.append(buttons, confirmBox, notes);

  const task = el('textarea'); task.id = 'ag-try-task'; task.rows = 3; task.maxLength = 24000; task.placeholder = 'What should it do?';
  const start = btn('Start in this conversation', 'ag-ghost ag-start', () => launch()); start.id = 'ag-try-start';
  const tryNote = el('span', '', 'ag-try-note'); tryNote.id = 'ag-try-note'; tryNote.setAttribute('role', 'status');
  const tryError = el('span', '', 'ag-error'); tryError.id = 'ag-try-error'; tryError.setAttribute('role', 'alert');
  const tryFoot = el('div', undefined, 'ag-try-foot'); tryFoot.append(start, tryNote, tryError);

  const group = (...rows) => { const g = el('div', undefined, 'ag-group'); g.append(...rows); return g; };
  form.append(problem,
    group(row(labelFor('Name', nameInput), nameInput),
      row(labelFor('Use it for', about), about),
      row(labelFor('Instructions', instructions), instructions, counter)),
    group(row(caption('Model', 'ag-model-label'), modeGroup, chooser),
      row(labelFor('Access', access), access, accessNote),
      row(caption('Tools', 'ag-tools-label'), toolBox),
      row(caption('Skills', 'ag-skills-label'), chips, noSkills, picker)),
    actions,
    group(row(labelFor('Try it', task), task, tryFoot)));
  picker.setAttribute('aria-labelledby', 'ag-skills-label');

  // ---- what is kept ----
  let status = null, selected = '', busy = '', confirming = '', newCount = 0, loadSeq = 0, filling = false;
  let installed = null, skillsProblem = '', chosenProvider = '', catalog = null, activeOption = -1, tried = '';
  const drafts = new Map();          // an agent's id, or 'new:N' for one not saved yet -> its edited settings
  const isNew = key => key.startsWith('new:');
  const blank = () => ({ name: '', description: '', instructions: '', provider: '', model: '', effort: null, permission: '', tools_off: [], skills: [] });
  const clean = d => ({ name: String(d?.name || ''), description: String(d?.description || ''), instructions: String(d?.instructions || ''),
    provider: String(d?.provider || ''), model: d?.provider ? String(d?.model || '') : '', effort: d?.provider && d?.effort ? String(d.effort) : null,
    permission: ACCESS.some(a => a[0] === d?.permission) ? d.permission : '',
    tools_off: TOOLS.map(t => t[0]).filter(k => (d?.tools_off || []).includes(k)), skills: [...(d?.skills || [])].map(String) });
  const definitions = () => Array.isArray(status?.definitions) ? status.definitions : [];
  const savedAgent = id => definitions().find(d => d.id === id) || null;
  const current = () => drafts.get(selected) || clean(savedAgent(selected));
  const dirty = key => isNew(key) || drafts.has(key);
  const keys = () => [...definitions().map(d => d.id), ...[...drafts.keys()].filter(isNew)];
  const hex = () => crypto.randomUUID().replaceAll('-', '');
  const transportFor = key => ['copilot', 'openai', 'xai'].includes(window.DreamModelCatalog.canonical(key)) ? 'shared' : 'native';

  async function ask(body) {
    let response;
    try {
      response = await fetch('/api/dream-agents', body
        ? { method: 'POST', cache: 'no-store', headers: { 'X-Dream-Token': TOKEN, 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
        : { cache: 'no-store', headers: { 'X-Dream-Token': TOKEN } });
    } catch { throw new Error('Dream did not answer. Check that it is still running, then try again.'); }
    let answer = null;
    try { answer = await response.json(); } catch { /* said below */ }
    if (!response.ok || answer?.ok === false) throw new Error(typeof answer?.error === 'string' && answer.error ? answer.error : 'Dream could not do that just now.');
    return body ? answer.result : answer;
  }
  const noted = () => notes.classList.toggle('on', !!(savedNote.textContent || errorNote.textContent));
  const say = text => { savedNote.textContent = text || ''; errorNote.textContent = ''; noted(); };
  const fail = (text, focus) => { errorNote.textContent = text || ''; savedNote.textContent = ''; noted(); focus?.focus(); };

  // ---- the list ----
  // Rows are kept and changed in place: a row that is being pressed is never swapped for a new one under the pointer.
  const rows = new Map();
  function drawList() {
    const wanted = keys();
    for (const [key, entry] of rows) if (!wanted.includes(key)) { entry.item.remove(); rows.delete(key); }
    wanted.forEach((key, index) => {
      let entry = rows.get(key);
      if (!entry) {
        const item = el('li'), pick = btn(undefined, 'ag-item', () => choose(key)), top = el('span', undefined, 'ag-item-top');
        const name = el('strong'), edit = el('span', '', 'ag-tag ag-tag-edit'), ready = el('span', 'Ready-made', 'ag-tag'), aboutLine = el('span', '', 'ag-item-about');
        pick.dataset.key = key; top.append(name, edit, ready); pick.append(top, aboutLine); item.append(pick);
        entry = { item, pick, name, edit, ready, about: aboutLine }; rows.set(key, entry);
      }
      const agent = savedAgent(key), draft = drafts.get(key), shown = draft || agent;
      entry.name.textContent = (shown.name || '').trim() || 'New agent';
      entry.about.textContent = (shown.description || '').trim() || 'No description yet';
      entry.edit.textContent = isNew(key) ? 'Not saved' : 'Edited'; entry.edit.hidden = !isNew(key) && !draft;
      entry.ready.hidden = !agent?.builtin;
      if (key === selected) entry.pick.setAttribute('aria-current', 'true'); else entry.pick.removeAttribute('aria-current');
      if (list.children[index] !== entry.item) list.insertBefore(entry.item, list.children[index] || null);
    });
  }
  list.addEventListener('keydown', event => {
    const items = [...list.querySelectorAll('.ag-item')], at = items.indexOf(document.activeElement);
    if (at < 0) return;
    const next = event.key === 'ArrowDown' ? Math.min(items.length - 1, at + 1) : event.key === 'ArrowUp' ? Math.max(0, at - 1)
      : event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : -1;
    if (next < 0) return;
    event.preventDefault(); choose(items[next].dataset.key); list.querySelector('[aria-current=true]')?.focus();
  });
  function choose(key) {
    if (key === selected) return;
    selected = key; confirming = ''; tried = ''; say(''); tryError.textContent = '';
    fill(current());
  }
  function create(draft, focus) {
    const key = 'new:' + (++newCount);
    drafts.set(key, clean(draft)); selected = key; confirming = ''; tried = ''; say(''); tryError.textContent = '';
    fill(current());
    if (focus) { nameInput.focus(); nameInput.select(); }
  }

  // ---- the editor ----
  function catalogReady() {
    if (!catalog) catalog = window.DreamModelCatalog.bind({ model: modelInput, effort: effortSel, provider: () => chosenProvider, transport: () => transportFor(chosenProvider), host: modelHost });
    return catalog;
  }
  function drawProviders() {
    providerBar.replaceChildren();
    for (const choice of status?.choices || []) {
      const pill = btn(undefined, 'ag-provider-pill', () => { if (choice.key === chosenProvider) return; chosenProvider = choice.key; modelInput.value = ''; drawProviders(); catalogReady().sync(''); changed(); });
      pill.dataset.provider = choice.key; pill.setAttribute('aria-pressed', String(choice.key === chosenProvider));
      pill.disabled = choice.available === false && choice.key !== chosenProvider; pill.title = choice.label || choice.key;
      const logo = window.DreamAgentRuns?.logo(choice.key);
      if (logo) { const img = el('img'); img.src = logo; img.alt = ''; pill.append(img); }
      pill.append(el('span', choice.label || choice.key)); providerBar.append(pill);
    }
  }
  function showModel(provider, model, effort) {
    chosenProvider = provider; modeSame.checked = !provider; modeChoose.checked = !!provider; chooser.hidden = !provider;
    modelInput.value = provider ? model : ''; drawProviders();
    if (provider) catalogReady().sync(effort || ''); else effortSel.value = '';
  }
  function drawSkills(names) {
    chips.replaceChildren();
    for (const name of names) {
      const chip = el('li', undefined, 'ag-chip'); chip.dataset.skill = name;
      const drop = btn('×', 'ag-chip-x', () => { chip.remove(); skillState(); changed(); skillSearch.focus(); }); drop.setAttribute('aria-label', 'Remove ' + name);
      chip.append(el('span', name), drop); chips.append(chip);
    }
    skillState();
  }
  const chosenSkills = () => [...chips.children].map(chip => chip.dataset.skill);
  function skillState() {
    const count = chips.children.length, full = count >= MAX_SKILLS;
    chips.hidden = !count; noSkills.hidden = !!count;
    skillSearch.disabled = full || !!skillsProblem;
    skillSearch.placeholder = full ? 'An agent can have 12 skills at most' : skillsProblem ? skillsProblem : 'Add a skill…';
    if (skillSearch.disabled) closeMenu();
  }
  function fill(d) {
    filling = true;
    try {
      nameInput.value = d.name; about.value = d.description; instructions.value = d.instructions;
      access.value = d.permission; noteAccess();
      for (const [key, s] of switches) s.setAttribute('aria-checked', String(!d.tools_off.includes(key)));
      showModel(d.provider, d.model, d.effort);
      drawSkills(d.skills); skillSearch.value = ''; closeMenu();
    } finally { filling = false; }
    draw();
  }
  function collect() {
    const provider = modeChoose.checked ? chosenProvider : '';
    return { name: nameInput.value, description: about.value, instructions: instructions.value, provider,
      model: provider ? modelInput.value.trim() : '', effort: provider ? (effortSel.value || null) : null, permission: access.value,
      tools_off: TOOLS.map(t => t[0]).filter(key => switches.get(key).getAttribute('aria-checked') !== 'true'), skills: chosenSkills() };
  }
  function changed() {
    if (filling || !status || !selected) return;
    const d = collect(), agent = savedAgent(selected), was = JSON.stringify(current());
    if (isNew(selected) || JSON.stringify(d) !== JSON.stringify(clean(agent))) drafts.set(selected, d); else drafts.delete(selected);
    // Nothing changed (a field only lost the focus): no message is cleared and nothing is redrawn, so the bar
    // never changes height under a pointer that is on its way to Save.
    if (JSON.stringify(d) === was && (drafts.has(selected) || !isNew(selected))) return;
    say(''); tried = ''; tryError.textContent = ''; draw();
  }
  form.addEventListener('input', changed); form.addEventListener('change', changed);
  // A control reached by keyboard is never left under the action bar that stays at the bottom, or cut off at the
  // bottom of the editor: whatever scrolls (the editor, or the page in a narrow window) is moved by what is hidden,
  // after the browser's own scroll. Never after a click: the page must not move under the pointer.
  let byKeyboard = false;
  page.addEventListener('keydown', event => { if (event.key === 'Tab') byKeyboard = true; }, true);
  page.addEventListener('pointerdown', () => { byKeyboard = false; }, true);
  form.addEventListener('focusin', event => {
    const target = event.target;
    if (!byKeyboard || !(target instanceof Element) || actions.contains(target)) return;
    requestAnimationFrame(() => {
      let scroller = null;
      for (let node = target.parentElement; node && !scroller; node = node.parentElement) {
        if (/auto|scroll/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight + 1) scroller = node;
      }
      const bar = actions.getBoundingClientRect(), box = target.getBoundingClientRect();
      const edge = scroller ? scroller.getBoundingClientRect().bottom : innerHeight;
      const limit = box.top < bar.bottom ? Math.min(bar.top, edge) : edge;      // the bar counts when it is over this control
      const over = Math.min(box.bottom, box.top + 120) + 12 - limit;
      if (over > 0) (scroller || document.scrollingElement || document.documentElement).scrollBy(0, over);
    });
  });
  for (const radio of [modeSame, modeChoose]) radio.addEventListener('change', () => {
    if (filling) return;
    if (modeChoose.checked && !chosenProvider) {
      const choices = status?.choices || [], mine = window.DreamModelCatalog.canonical(window.DREAM_SESSION?.provider);
      chosenProvider = (choices.find(c => c.key === mine && c.available !== false) || choices.find(c => c.available !== false) || choices[0])?.key || '';
    }
    chooser.hidden = !modeChoose.checked; drawProviders();
    if (modeChoose.checked && chosenProvider) catalogReady().sync(effortSel.value || '');
    changed();
  });

  // What the buttons and notes say for the agent on show. Nothing here moves a control.
  function draw() {
    const has = !!status && !!selected;
    wait.hidden = has; form.hidden = !has; fresh.disabled = !status;
    if (status && !has && !loadProblem.textContent) { waitText.hidden = false; waitText.textContent = 'No agents yet. Press New agent to make one.'; }
    drawList();
    if (!has) return;
    const agent = savedAgent(selected), unsavedNew = isNew(selected), unsaved = dirty(selected), length = instructions.value.length;
    counter.textContent = length.toLocaleString('en-US') + ' / 16,000';
    const trouble = unsavedNew ? '' : status.definition_problems?.[selected];
    problem.textContent = trouble || ''; problem.hidden = !trouble;
    save.disabled = !!busy || !unsaved; duplicate.disabled = !!busy;
    remove.textContent = unsavedNew ? 'Discard' : agent?.builtin ? 'Reset to default' : 'Delete'; remove.disabled = !!busy;
    discard.style.visibility = unsavedNew || !drafts.has(selected) ? 'hidden' : 'visible'; discard.disabled = !!busy;
    buttons.hidden = !!confirming; confirmBox.hidden = !confirming;
    if (confirming) {
      const name = (agent?.name || 'this agent');
      confirmText.textContent = confirming === 'reset' ? 'Put "' + name + '" back to how it came? Your changes to it are lost.' : 'Delete "' + name + '"? This cannot be undone.';
      confirmYes.textContent = confirming === 'reset' ? 'Reset' : 'Delete'; confirmYes.disabled = confirmNo.disabled = !!busy;
    }
    const hint = unsaved ? 'Save first' : !status.available ? 'Open a conversation to start an agent.' : '';
    start.disabled = !!busy || !!hint; task.disabled = !!busy;
    if (hint) tryError.textContent = '';
    tryNote.textContent = tryError.textContent ? '' : hint || tried;
  }

  // ---- skills picker ----
  const options = () => { const have = new Set(chosenSkills()), q = skillSearch.value.trim().toLowerCase(); return (installed || []).filter(s => !have.has(s.name) && (!q || s.name.toLowerCase().includes(q) || s.about.toLowerCase().includes(q))).slice(0, 60); };
  function closeMenu() { skillMenu.hidden = true; skillSearch.setAttribute('aria-expanded', 'false'); skillSearch.removeAttribute('aria-activedescendant'); activeOption = -1; }
  function openMenu() {
    if (skillSearch.disabled) return;
    const found = options(); skillMenu.replaceChildren(); activeOption = found.length ? Math.max(0, Math.min(activeOption, found.length - 1)) : -1;
    if (!found.length) { const none = el('li', installed === null ? 'Reading your skills…' : installed.length ? 'No skill matches.' : 'No skills are installed.', 'ag-skill-none'); none.setAttribute('role', 'presentation'); skillMenu.append(none); }
    found.forEach((skill, index) => {
      const option = el('li', undefined, 'ag-skill-option'); option.id = 'ag-skill-option-' + index; option.setAttribute('role', 'option'); option.dataset.skill = skill.name;
      option.setAttribute('aria-selected', String(index === activeOption)); option.append(el('strong', skill.name)); if (skill.about) option.append(el('small', skill.about));
      option.addEventListener('mousedown', event => { event.preventDefault(); addSkill(skill.name); });
      skillMenu.append(option);
    });
    const opening = skillMenu.hidden;
    skillMenu.hidden = false; skillSearch.setAttribute('aria-expanded', 'true');
    if (opening) skillMenu.scrollIntoView({ block: 'nearest' });      // near the bottom of the editor the list is brought into sight
    if (activeOption >= 0) { skillSearch.setAttribute('aria-activedescendant', 'ag-skill-option-' + activeOption); skillMenu.children[activeOption]?.scrollIntoView({ block: 'nearest' }); }
    else skillSearch.removeAttribute('aria-activedescendant');
  }
  function addSkill(name) {
    if (chosenSkills().includes(name) || chips.children.length >= MAX_SKILLS) return;
    drawSkills([...chosenSkills(), name]); skillSearch.value = ''; changed();
    closeMenu();          // the list never stays open over Save; typing, a click or the down arrow opens it again
  }
  // A click, typing or the down arrow opens the list; merely arriving by Tab does not put it over the page.
  skillSearch.addEventListener('click', () => { if (skillMenu.hidden) { activeOption = 0; openMenu(); } });
  skillSearch.addEventListener('input', event => { event.stopPropagation(); activeOption = 0; openMenu(); });
  skillSearch.addEventListener('change', event => event.stopPropagation());
  skillSearch.addEventListener('blur', closeMenu);
  skillSearch.addEventListener('keydown', event => {
    const found = skillMenu.querySelectorAll('.ag-skill-option');
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') { event.preventDefault(); if (skillMenu.hidden) { activeOption = 0; openMenu(); return; } if (!found.length) return; activeOption = (activeOption + (event.key === 'ArrowDown' ? 1 : found.length - 1)) % found.length; openMenu(); }
    else if (event.key === 'Enter') { event.preventDefault(); const pick = found[activeOption]; if (!skillMenu.hidden && pick) addSkill(pick.dataset.skill); }
    else if (event.key === 'Escape' && !skillMenu.hidden) { event.preventDefault(); event.stopPropagation(); closeMenu(); }
    else if (event.key === 'Backspace' && !skillSearch.value && chips.lastElementChild) { chips.lastElementChild.remove(); skillState(); changed(); openMenu(); }
  });
  async function loadSkills() {
    try {
      const response = await fetch('/api/skills', { cache: 'no-store', headers: { 'X-Dream-Token': TOKEN } });
      const data = await response.json();
      if (!response.ok) throw new Error(data?.error || '');
      installed = (data.skills || []).filter(s => typeof s?.name === 'string' && SKILL_NAME.test(s.name))
        .map(s => ({ name: s.name, about: typeof s.description === 'string' ? s.description : '' })).sort((a, b) => a.name.localeCompare(b.name));
      skillsProblem = '';
    } catch { if (installed === null) { installed = []; skillsProblem = 'Your skills could not be read just now'; } }
    skillState(); if (!skillMenu.hidden) openMenu();
  }

  // ---- saving, deleting, starting ----
  // The list changed somewhere else since it was read: read it again so the next press works; the edit stays.
  async function stale(error) { if (/refresh/i.test(error.message || '')) { try { status = await ask(); } catch { /* the sentence below still says what to do */ } return ' The list has been read again: try once more.'; } return ''; }
  async function act(word, work) {
    busy = word; say(''); draw();
    try { await work(); } catch (error) { const more = await stale(error); fail((error.message || 'Dream could not do that just now.') + more); }
    busy = ''; draw();
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (busy || !status || !selected || !dirty(selected)) return;
    const d = collect();
    if (!d.name.trim()) return fail('Give the agent a name.', nameInput);
    if (!d.instructions.trim()) return fail('Write the instructions for this agent.', instructions);
    if (d.provider && !catalogReady().valid()) return fail("Choose a model from this provider's list.");
    const key = selected, definition = { ...(isNew(key) ? {} : { id: key }), name: d.name.trim(), description: d.description.trim(), instructions: d.instructions.trim(),
      provider: d.provider, model: d.model, effort: d.effort, permission: d.permission, tools_off: d.tools_off, skills: d.skills, trigger: 'manual', mode: 'work' };
    act('save', async () => {
      status = await ask({ action: 'save', revision: status.revision, definition });
      // What was typed after Save was pressed: in the fields, or in the draft if another agent is on show now.
      const now = selected === key ? collect() : drafts.get(key);
      const typed = now && JSON.stringify(now) !== JSON.stringify(d) ? now : null;
      let saved = key;
      if (isNew(key)) { const wanted = definition.name.split(/\s+/).join(' ').toLowerCase(); saved = (definitions().find(a => a.name.split(/\s+/).join(' ').toLowerCase() === wanted) || definitions().at(-1))?.id || ''; }
      drafts.delete(key);
      if (typed && saved) drafts.set(saved, typed);        // kept as a new edit of the saved agent, never written over
      if (selected !== key) return;          // another agent was opened meanwhile: its editor stays as it is
      selected = saved;
      if (typed && selected) { draw(); say('Saved. What you typed since is not saved yet.'); return; }
      fill(current()); say('Saved');
    });
  });
  function removeAsked() {
    if (isNew(selected)) { drafts.delete(selected); selected = keys()[0] || ''; say(''); if (selected) fill(current()); else draw(); return; }
    confirming = savedAgent(selected)?.builtin ? 'reset' : 'delete'; say(''); draw(); confirmNo.focus();
  }
  function confirmed() {
    const key = selected, what = confirming;
    act(what, async () => {
      const at = keys().indexOf(key);
      status = await ask({ action: what, revision: status.revision, id: key });
      confirming = ''; drafts.delete(key);
      if (selected !== key) return;
      if (what === 'delete') { const left = keys(); selected = left[Math.min(at, left.length - 1)] || ''; }
      if (selected) fill(current());
      say(what === 'reset' ? 'Back to the default' : 'Deleted');
    }).then(() => { if (confirming) { confirming = ''; draw(); } (selected ? remove : fresh).focus(); });
  }
  form.addEventListener('keydown', event => { if (event.key === 'Escape' && confirming) { event.preventDefault(); confirmNo.click(); } });
  async function launch() {
    const text = task.value.trim();
    tryError.textContent = ''; tried = '';
    if (!text) { tryError.textContent = 'Write the task first.'; draw(); task.focus(); return; }
    busy = 'start'; draw();
    try {
      status = await ask({ action: 'launch_agent', id: selected, session_id: status.session_id, request_id: hex(), prompt: text });
      task.value = ''; tried = 'Started. It appears under Workspace tools, Dream Agents.';
    } catch (error) {
      tryError.textContent = error.message || 'Dream could not start it just now.';
      if (/refresh|session changed/i.test(tryError.textContent)) { try { status = await ask(); } catch { /* said above */ } }
    }
    busy = ''; draw();
  }

  // ---- reading ----
  async function load() {
    const seq = ++loadSeq, first = !status;
    if (first) { waitText.hidden = false; waitText.textContent = 'Loading agents…'; loadProblem.hidden = true; loadProblem.textContent = ''; retry.hidden = true; draw(); }
    loadSkills();
    try {
      const data = await ask();
      if (seq !== loadSeq) return;
      status = data; loadProblem.textContent = ''; loadProblem.hidden = true; retry.hidden = true; waitText.hidden = false;
      // An edit of an agent that is gone becomes a new one, not saved yet: the work is not lost.
      for (const [key, draft] of [...drafts]) if (!isNew(key) && !savedAgent(key)) { drafts.delete(key); const moved = 'new:' + (++newCount); drafts.set(moved, draft); if (selected === key) selected = moved; }
      const had = selected && keys().includes(selected);
      if (!had) selected = keys()[0] || '';
      if (selected && (first || !had || !form.contains(document.activeElement))) fill(current()); else draw();
    } catch (error) {
      if (seq !== loadSeq) return;
      if (!status) { waitText.hidden = true; loadProblem.textContent = error.message || 'The agents could not be read.'; loadProblem.hidden = false; retry.hidden = false; }
      draw();
    }
  }
  function follow() {
    const on = root.dataset.dreamView === 'agents';
    if (on === !page.hidden) return;
    page.hidden = !on;
    if (on) { say(''); tryError.textContent = ''; tried = ''; load(); }
  }
  new MutationObserver(follow).observe(root, { attributes: true, attributeFilter: ['data-dream-view'] });
  window.addEventListener('dream:session', () => { if (!page.hidden) load(); });
  follow();
})();
