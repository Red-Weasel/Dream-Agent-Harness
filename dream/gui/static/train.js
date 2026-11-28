/* DREAM-747 (the owner, 2026-11-23: [feedback]): the
   Train view of Lucid Dream, beside Evaluations. Three choices and one button: a model from the ones on this
   computer, a data file picked by looking through folders, how much of it to use; Start. While it runs: the step,
   the loss, the speed, the time left, a chart, Stop. When it ends: the new model's name. The engine does the
   training (dream/train_runs.py starts its command); nothing here polls unless a run is going and this view shows. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const page = document.getElementById('dream-nested-page');
  if (!page) return;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = String(text ?? ''); if (cls) n.className = cls; return n; };
  const panel = el('section', undefined, 'nd-wf nd-train');
  panel.id = 'nd-train'; panel.hidden = true; panel.setAttribute('role', 'tabpanel'); panel.setAttribute('aria-labelledby', 'nd-tab-train');
  panel.append(el('h2', 'Train'), el('p', 'Teach one of your local models from a data file. The result is a new model in your model list; the one you start from is not changed.', 'tr-lead'));
  const notice = el('p', '', 'tr-notice'); notice.setAttribute('role', 'status'); notice.hidden = true;
  const card = el('div', undefined, 'tr-card'); card.id = 'tr-card';

  // ---- 1: the model
  const step = (number, title) => { const box = el('div', undefined, 'tr-step'), head = el('div', undefined, 'tr-step-head'); head.append(el('span', number, 'tr-number'), el('strong', title)); box.append(head); return box; };
  const modelStep = step('1', 'Model'), model = el('select'); model.id = 'tr-model'; model.setAttribute('aria-label', 'Model to train');
  const modelSaid = el('p', '', 'tr-said'); modelSaid.id = 'tr-model-said';
  // DREAM-755: a loaded model is the only model shown. The list is for when nothing is loaded.
  const loadedLine = el('div', undefined, 'tr-loaded'); loadedLine.id = 'tr-loaded'; loadedLine.hidden = true;
  const loadedName = el('strong', '', 'tr-loaded-name'), loadedMark = el('span', 'Loaded', 'tr-loaded-mark'), loadedWhat = el('span', '', 'tr-loaded-what');
  loadedLine.append(loadedName, loadedMark, loadedWhat);
  const more = el('div', undefined, 'tr-more'); more.id = 'tr-more'; more.hidden = true;
  const moreSaid = el('span', '', 'tr-said'), moreShow = el('button', '', 'tr-button tr-quiet'); moreShow.type = 'button'; moreShow.id = 'tr-more-show';
  more.append(moreSaid, moreShow);
  const confirmBox = el('div', undefined, 'tr-confirm'); confirmBox.id = 'tr-confirm'; confirmBox.hidden = true; confirmBox.setAttribute('role', 'alertdialog');
  const confirmText = el('p', '', 'tr-confirm-text'), confirmButtons = el('div', undefined, 'tr-confirm-buttons');
  const confirmYes = el('button', '', 'tr-button tr-yes'), confirmNo = el('button', 'Cancel', 'tr-button tr-quiet');
  confirmYes.type = confirmNo.type = 'button'; confirmYes.id = 'tr-confirm-yes'; confirmNo.id = 'tr-confirm-no';
  confirmBox.setAttribute('aria-labelledby', 'tr-confirm-text'); confirmText.id = 'tr-confirm-text';
  confirmButtons.append(confirmYes, confirmNo);
  const confirmNote = el('p', '', 'tr-said');
  confirmBox.append(confirmText, confirmNote, confirmButtons);
  modelStep.append(loadedLine, model, more, modelSaid);

  // ---- 2: the data, picked by looking
  const dataStep = step('2', 'Training data');
  const pickLine = (id, label, optional) => {
    const line = el('div', undefined, 'tr-pick'), name = el('span', optional ? 'None chosen (optional)' : 'No file chosen', 'tr-file'), choose = el('button', 'Choose file…', 'tr-button');
    choose.type = 'button'; choose.id = id; name.id = id + '-name';
    const clear = el('button', 'Remove', 'tr-button tr-quiet'); clear.type = 'button'; clear.hidden = true;
    line.append(el('span', label, 'tr-pick-label'), name, choose, clear);
    return {line, name, choose, clear, path: '', optional};
  };
  const data = pickLine('tr-data', 'Learn from', false), heldOut = pickLine('tr-eval', 'Check against', true);
  const browser = el('div', undefined, 'tr-browser'); browser.id = 'tr-browser'; browser.hidden = true;
  dataStep.append(data.line, heldOut.line, browser);

  // ---- 3: how much
  const sizeStep = step('3', 'How much'), fields = el('div', undefined, 'tr-fields');
  const number = (id, label, hint) => { const wrap = el('label', undefined, 'tr-field'), box = el('input'); box.type = 'number'; box.min = '1'; box.id = id; box.placeholder = hint; wrap.append(el('span', label), box); fields.append(wrap); return box; };
  const maxSteps = number('tr-steps', 'Stop after this many steps', 'all of it'), maxExamples = number('tr-examples', 'Use at most this many examples', 'all of them');
  sizeStep.append(fields, el('p', 'Leave both empty to learn from the whole file. A short run first shows how long the whole one would take.', 'tr-said'));

  const start = el('button', 'Start training', 'tr-start'); start.type = 'button'; start.id = 'tr-start';
  const problem = el('p', '', 'tr-problem'); problem.setAttribute('role', 'alert'); problem.hidden = true;
  const setup = el('div', undefined, 'tr-setup'); setup.append(modelStep, dataStep, sizeStep, start, problem);

  // ---- a run
  const run = el('div', undefined, 'tr-run'); run.id = 'tr-run'; run.hidden = true;
  const runTitle = el('strong', '', 'tr-run-title'), runLine = el('p', '', 'tr-run-line'); runLine.id = 'tr-run-line'; runLine.setAttribute('role', 'status');
  const stop = el('button', 'Stop', 'tr-stop'); stop.type = 'button'; stop.id = 'tr-stop';
  const runHead = el('div', undefined, 'tr-run-head'), runWhat = el('div', undefined, 'tr-run-what'); runWhat.append(runTitle, runLine); runHead.append(runWhat, stop);
  const bar = el('div', undefined, 'tr-bar'), fill = el('i'); bar.append(fill); bar.setAttribute('aria-hidden', 'true');
  const charts = el('div', undefined, 'tr-charts');
  const result = el('p', '', 'tr-result'); result.id = 'tr-result'; result.hidden = true;
  const again = el('button', 'Train another', 'tr-button'); again.type = 'button'; again.id = 'tr-again'; again.hidden = true;
  // DREAM-753: a step takes minutes, so what moves between steps is shown: the clock, the wait for the next step, the cards.
  const activity = el('div', undefined, 'tr-activity'); activity.id = 'tr-activity'; activity.hidden = true;
  const activityTop = el('div', undefined, 'tr-activity-top'), pulse = el('i', undefined, 'tr-pulse'), activityWhat = el('strong', '', 'tr-activity-what'), activityWhen = el('span', '', 'tr-activity-when');
  const stepBar = el('div', undefined, 'tr-stepbar'), stepFill = el('i'); stepBar.append(stepFill); stepBar.setAttribute('aria-hidden', 'true');
  pulse.setAttribute('aria-hidden', 'true'); activityTop.append(pulse, activityWhat, activityWhen); activity.append(activityTop, stepBar);
  const tiles = el('div', undefined, 'tr-tiles'); tiles.id = 'tr-tiles';
  const tileOf = {};
  for (const [key, label] of [['step', 'Step'], ['loss', 'Loss'], ['heldout', 'Held-out accuracy'], ['speed', 'Speed'], ['running', 'Time running'], ['left', 'Time left'], ['finish', 'Finishes around'], ['pace', 'Time per step']]) {
    const box = el('div', undefined, 'tr-tile'), value = el('strong', '—', 'tr-tile-value'), sub = el('span', '', 'tr-tile-sub');
    box.dataset.tile = key; box.append(el('span', label, 'tr-tile-label'), value, sub); tiles.append(box); tileOf[key] = {box, value, sub};
  }
  const gpuBox = el('div', undefined, 'tr-gpus'); gpuBox.id = 'tr-gpus'; gpuBox.hidden = true;
  run.append(runHead, activity, bar, tiles, gpuBox, charts, result, again);
  card.append(setup, run);
  const past = el('div', undefined, 'tr-past'); past.id = 'tr-past';
  panel.append(notice, card, past);

  // ---------------------------------------------------------------------------------------------------- the server
  let state = null, said = {}, watching = null, points = [], after = 0, timer = null, target = null, showSetup = true, lastFolder = '';
  let picks = null, standing = '', opened = true, showOutside = false, saidFor = null, onYes = null, onNo = null, busyWord = 'Unloading…', runExternal = false, stopProblem = '', quiet = null, quietAt = 0, gpus = [], view = null, clockTimer = null;
  const headers = () => ({'X-Dream-Token': typeof TOKEN === 'string' ? TOKEN : ''});
  async function ask(query, body) {
    const response = await fetch('/api/train' + (query || ''), body
      ? {method: 'POST', cache: 'no-store', headers: {...headers(), 'Content-Type': 'application/json'}, body: JSON.stringify(body)}
      : {cache: 'no-store', headers: headers()});
    let answer = null;
    try { answer = await response.json(); } catch { /* said below */ }
    if (!response.ok) throw new Error(typeof answer?.error === 'string' && answer.error ? answer.error : 'Dream could not do that just now.');
    return answer;
  }
  const say = text => { problem.textContent = text || ''; problem.hidden = !text; };

  // ---------------------------------------------------------------------------------------------------- the model
  const size = gb => gb >= 1 ? (Math.round(gb * 10) / 10) + ' GB' : Math.round(gb * 1024) + ' MB';
  const labelOf = row => `${row.label || row.name}${row.what ? ' — ' + row.what : ''} · ${size(row.size_gb)}`;
  const loadedRow = () => state?.loaded_path ? (state.models || []).find(row => row.path === state.loaded_path) || null : null;
  function fillModels() {
    const here = loadedRow(), can = (picks?.rows || []).filter(row => row.path !== here?.path);
    const main = can.filter(row => row.kind !== 'outside'), outside = can.filter(row => row.kind === 'outside');
    const none = !!picks && !can.length && !here;
    model.textContent = '';
    model.append(new Option(none ? 'No model on this computer can be trained yet' : 'Choose a model…', ''));
    if (here) model.append(new Option(labelOf(here) + ' · loaded', here.path));
    for (const row of main) model.append(new Option(labelOf(row), row.path));
    if (showOutside && outside.length) {
      const group = document.createElement('optgroup'); group.label = 'Trained outside Dream';
      for (const row of outside) group.append(new Option(labelOf(row), row.path));
      model.append(group);
    }
    model.value = [...model.options].some(option => option.value === standing) ? standing : '';
    model.disabled = none || !confirmBox.hidden;
    const others = picks?.others || 0;
    moreSaid.textContent = others ? `${others.toLocaleString()} other model${others === 1 ? '' : 's'} on this computer cannot be trained yet.` : '';
    moreShow.textContent = `Show ${outside.length} trained outside Dream`;
    moreShow.hidden = showOutside || !outside.length;
    more.hidden = !opened || !picks || (!others && moreShow.hidden);
    loadedLine.hidden = !state?.loaded;
    loadedName.textContent = here?.label || here?.name || state?.loaded || '';
    loadedWhat.textContent = here?.what || '';
    model.hidden = !opened;
  }
  async function refreshPicks() {
    try { picks = await ask('?choices=1'); } catch (error) { say(error.message); }
    fillModels();
    if (model.value !== saidFor) askModel(); else ready();
  }
  async function askModel() {
    const path = model.value;
    saidFor = path;
    modelSaid.textContent = ''; modelSaid.dataset.can = '';
    if (!path) {
      if (state?.loaded) { modelSaid.dataset.can = 'no'; modelSaid.textContent = 'Dream cannot tell which of your model folders this is, so it cannot be trained from here.'; }
      ready(); return;
    }
    if (!said[path]) {
      modelSaid.textContent = 'Asking the engine whether it can train this model…';
      try { said[path] = await ask('?probe=' + encodeURIComponent(path)); } catch (error) { said[path] = {supported: false, reason: error.message}; }
      if (model.value !== path) return;
    }
    const can = said[path];
    modelSaid.dataset.can = can.supported ? 'yes' : 'no';
    modelSaid.textContent = can.supported
      ? 'This model can be trained.' + (can.needs_gib_per_card ? ` It needs about ${Math.round(can.needs_gib_per_card)} GB on each graphics card.` : '')
      : 'This model cannot be trained yet: ' + (can.reason || 'the engine cannot train this kind of model.');
    ready();
  }
  // DREAM-756: the one question left here is stopping a run that was started outside Dream.
  function askFirst(place, text, yes, act, back, note, busy) {
    confirmText.textContent = text; confirmNote.textContent = note; busyWord = busy;
    confirmYes.textContent = yes; confirmYes.disabled = confirmNo.disabled = false;
    onYes = act; onNo = back || null;
    place(confirmBox); confirmBox.hidden = false; model.disabled = true; ready(); confirmNo.focus();
  }
  function closeAsk() { confirmBox.hidden = true; onYes = onNo = null; fillModels(); ready(); }
  confirmNo.onclick = () => { const back = onNo; closeAsk(); back?.(); };
  confirmYes.onclick = async () => {
    const act = onYes;
    confirmYes.disabled = confirmNo.disabled = true; confirmYes.textContent = busyWord;
    try { await act(); closeAsk(); }
    catch (error) { closeAsk(); await load(); say(error.message); }
  };
  model.onchange = () => { say(''); standing = model.value; askModel(); };
  moreShow.onclick = () => { showOutside = true; fillModels(); };

  // ------------------------------------------------------------------------------------------------- picking a file
  async function open(where) {
    let view;
    try { view = await ask('?browse=' + encodeURIComponent(where || '')); } catch (error) { say(error.message); return; }
    browser.textContent = ''; browser.hidden = false; lastFolder = view.path;     // looking again starts where he was
    const top = el('div', undefined, 'tr-browser-top'), close = el('button', 'Close', 'tr-button tr-quiet'); close.type = 'button'; close.onclick = () => { browser.hidden = true; target = null; };
    top.append(el('strong', target === heldOut ? 'Choose the file to check against' : 'Choose the file to learn from'), close);
    const places = el('div', undefined, 'tr-places');
    for (const place of view.places || []) { const b = el('button', place.name, 'tr-chip'); b.type = 'button'; b.onclick = () => open(place.path); places.append(b); }
    const where_ = el('div', undefined, 'tr-where');
    if (view.parent) { const up = el('button', '↑ Up', 'tr-button tr-quiet'); up.type = 'button'; up.id = 'tr-up'; up.onclick = () => open(view.parent); where_.append(up); }
    where_.append(el('span', view.path, 'tr-path'));
    const list = el('div', undefined, 'tr-list'); list.setAttribute('role', 'list');
    if ((view.recent || []).length) {
      list.append(el('p', 'Used before', 'tr-list-title'));
      for (const file of view.recent) { const b = el('button', file.name, 'tr-entry tr-entry-file'); b.type = 'button'; b.title = file.path; b.onclick = () => choose(file.path); list.append(b); }
      list.append(el('p', 'In this folder', 'tr-list-title'));
    }
    for (const name of view.folders) { const b = el('button', name, 'tr-entry tr-entry-folder'); b.type = 'button'; b.onclick = () => open(view.path.replace(/\/$/, '') + '/' + name); list.append(b); }
    for (const file of view.files) { const b = el('button', undefined, 'tr-entry tr-entry-file'); b.type = 'button'; b.append(el('span', file.name), el('span', file.mb + ' MB', 'tr-entry-size')); b.onclick = () => choose(file.path); list.append(b); }
    if (!view.folders.length && !view.files.length) list.append(el('p', 'No folders and no data files (.jsonl) here.', 'tr-said'));
    browser.append(top, places, where_, list);
  }
  async function choose(path) {
    const slot = target || data;
    browser.hidden = true; target = null; say('');
    slot.name.textContent = 'Looking at the file…';
    try {
      const seen = await ask('?look=' + encodeURIComponent(path));
      slot.path = seen.ok ? seen.path : '';
      slot.name.textContent = seen.ok ? `${seen.name} · ${Number(seen.examples).toLocaleString()} example${seen.examples === 1 ? '' : 's'}` : `${seen.name}: ${seen.why}`;
      slot.name.dataset.ok = seen.ok ? 'yes' : 'no'; slot.name.title = seen.path;
    } catch (error) { slot.path = ''; slot.name.textContent = error.message; slot.name.dataset.ok = 'no'; }
    slot.clear.hidden = !slot.path || !slot.optional;
    ready();
  }
  for (const slot of [data, heldOut]) {
    slot.choose.onclick = () => { target = slot; open(lastFolder); };
    slot.clear.onclick = () => { slot.path = ''; slot.name.textContent = 'None chosen (optional)'; slot.name.dataset.ok = ''; slot.clear.hidden = true; ready(); };
  }

  // ------------------------------------------------------------------------------------------------------ starting
  function ready() {
    const can = said[model.value];
    const blocked = !state?.available ? state?.why : '';
    notice.textContent = blocked || ''; notice.hidden = !blocked;
    start.disabled = !!blocked || !model.value || !can?.supported || !data.path || !!state?.active || !confirmBox.hidden;
  }
  async function begin(unloading) {
    const settings = {model: model.value, data: data.path};
    if (heldOut.path) settings.eval = heldOut.path;
    if (maxSteps.value) settings.max_steps = Number(maxSteps.value);
    if (maxExamples.value) settings.max_examples = Number(maxExamples.value);
    const body = {action: 'start', settings};
    if (unloading) body.unload = unloading;
    const made = await ask('', body); watch(made.run.id, true); await load();
  }
  start.onclick = async () => {
    say(''); start.disabled = true;
    // A model may have been loaded since this page last looked: it is then the model here, and he sees that first.
    const picked = model.value;
    if (!await load()) { ready(); return; }
    if (state.loaded && model.value !== picked) { say(`${state.loaded} is loaded now, so Train shows it. Press Start to train it.`); ready(); return; }
    // DREAM-756: pressing Start on the loaded model is the decision. The server checks everything, then frees the cards.
    start.textContent = 'Starting…';
    try { await begin(state.loaded || undefined); }
    catch (error) { await load(); say(error.message); ready(); }
    finally { start.textContent = 'Start training'; }
  };
  const stopRun = async () => { stop.disabled = true; stopProblem = ''; try { await ask('', {action: 'stop', id: watching}); } catch (error) { stopProblem = error.message; } tick(); };
  // DREAM-752: a run started outside Dream is stopped through its service, after a yes.
  stop.onclick = () => runExternal
    ? askFirst(box => runHead.after(box), 'Stop this training?', 'Stop training', stopRun, null, 'The engine stops at its next step and writes what it has learned.', 'Stopping…')
    : stopRun();
  again.onclick = () => { keepClock(false); view = null; watching = null; showSetup = true; show(); drawPast(); ready(); load(); };

  // ----------------------------------------------------------------------------------------------------- watching
  const span = seconds => { seconds = Math.max(0, Math.round(seconds)); const minutes = Math.round(seconds / 60), h = Math.floor(minutes / 60), m = minutes % 60;
    return h ? `${h} h ${m} min` : m ? `${m} min` : `${seconds} s`; };
  const fixed = (value, digits) => Number(value).toLocaleString(undefined, {maximumFractionDigits: digits, minimumFractionDigits: 0});
  const clockText = seconds => { seconds = Math.max(0, Math.round(seconds)); const h = Math.floor(seconds / 3600), m = Math.floor(seconds % 3600 / 60), s = seconds % 60; return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`; };
  const setTile = (key, value, sub, tone) => { const tile = tileOf[key]; tile.value.textContent = value ?? '—'; tile.sub.textContent = sub || ''; tile.box.dataset.tone = tone || ''; };
  function stepPace(last, wanted) {
    const steps = points.filter(p => (typeof p.loss === 'number' || typeof p.reward === 'number') && typeof p.elapsed_seconds === 'number'), gaps = [];
    for (let i = Math.max(1, steps.length - 5); i < steps.length; i++) { const by = steps[i].step - steps[i - 1].step; if (by > 0) gaps.push((steps[i].elapsed_seconds - steps[i - 1].elapsed_seconds) / by); }
    if (gaps.length) return gaps.reduce((a, b) => a + b) / gaps.length;
    return typeof last.eta_seconds === 'number' && wanted && wanted > last.step ? last.eta_seconds / (wanted - last.step) : null;
  }
  function drawGpus() {
    gpuBox.textContent = ''; gpuBox.hidden = !gpus.length;
    const meter = (label, share, text) => { const row = el('div', undefined, 'tr-meter'), track = el('div', undefined, 'tr-meter-track'), fillIn = el('i'); fillIn.style.width = Math.max(0, Math.min(100, share || 0)) + '%'; track.append(fillIn); row.append(el('span', label), track, el('span', text, 'tr-meter-now')); return row; };
    gpus.forEach((card, index) => {
      const box = el('div', undefined, 'tr-gpu'), head = el('div', undefined, 'tr-gpu-head');
      head.append(el('strong', `Graphics card ${index + 1}`), el('span', card.name || '', 'tr-gpu-name'));
      const facts = [typeof card.temp_c === 'number' ? Math.round(card.temp_c) + ' °C' : '', typeof card.power_w === 'number' ? Math.round(card.power_w) + ' W' : ''].filter(Boolean).join(' · ');
      head.append(el('span', facts, 'tr-gpu-facts'));
      box.append(head, meter('Busy', card.util, typeof card.util === 'number' ? Math.round(card.util) + '%' : '—'),
        meter('Memory', card.total_gb ? card.used_gb / card.total_gb * 100 : 0, typeof card.used_gb === 'number' ? `${fixed(card.used_gb, 1)} of ${fixed(card.total_gb, 0)} GB` : '—'));
      gpuBox.append(box);
    });
  }
  function drawClock() {
    if (!view) return;
    const {info, last, wanted, going, pace} = view, step = typeof last.step === 'number' ? last.step : null;
    const since = going && quiet !== null ? quiet + (Date.now() - quietAt) / 1000 : 0;
    const spent = typeof last.elapsed_seconds === 'number' ? last.elapsed_seconds + since : info.seconds ?? null;
    const left = going && typeof last.eta_seconds === 'number' && quiet !== null ? Math.max(0, last.eta_seconds - since) : null;
    setTile('running', spent === null ? '—' : clockText(spent));
    setTile('left', left === null ? '—' : clockText(left));
    setTile('finish', left === null ? '—' : new Date(Date.now() + left * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}));
    if (!going) return;
    const busy = gpus.some(card => (card.util ?? 0) >= 20), still = !!pace && quiet !== null && since > pace * 2 && gpus.length > 0 && !busy;
    activityWhat.textContent = /Stopping/.test(info.message || '') ? info.message
      : phaseNow && !phaseDone ? phaseNow                                                           // DREAM-761: what the trainer says it is doing
      : step === null ? (phaseNow || (info.status === 'starting' ? 'Starting…' : 'Loading the model…'))     // DREAM-760
      : wanted && step >= wanted ? 'Saving the new model'
      : `Working on step ${step + 1}${wanted ? ` of ${wanted}` : ''}`;
    activityWhen.textContent = still ? `No update for ${span(since)}, and the graphics cards are quiet`
      : !pace || quiet === null ? 'The first timing arrives after a step'
      : since < pace ? `Next update in about ${span(pace - since)}` : 'Next update any moment';
    stepFill.style.width = pace && quiet !== null ? Math.min(100, since / pace * 100) + '%' : '0%';
    activity.dataset.state = still ? 'quiet' : 'working';
    nowWhat.textContent = activityWhat.textContent; feedNow.dataset.state = activity.dataset.state;
    nowWhen.textContent = phaseNow && phaseNow !== activityWhat.textContent ? phaseNow : activityWhen.textContent;
  }
  function keepClock(on) {
    if (on && !clockTimer) clockTimer = setInterval(() => { if (!panel.hidden && !document.hidden && watching) drawClock(); }, 1000);
    if (!on && clockTimer) { clearInterval(clockTimer); clockTimer = null; }
  }
  function drawLive(info, last, wanted, going) {
    view = {info, last, wanted, going, pace: stepPace(last, wanted)};
    activity.hidden = !going;
    const step = typeof last.step === 'number' ? last.step : null;
    setTile('step', step === null ? '—' : wanted ? `${step} / ${wanted}` : String(step), step !== null && wanted ? `${fixed(step / wanted * 100, 0)}% done` : '');
    const losses = points.filter(p => typeof p.loss === 'number'), rewards = points.filter(p => typeof p.reward === 'number');
    const rl = !losses.length && (!!rewards.length || sawAttempts);
    tileOf.loss.box.querySelector('.tr-tile-label').textContent = rl ? 'Reward' : 'Loss';
    if (losses.length) {
      const first = losses[0].loss, now = losses[losses.length - 1].loss, change = first ? Math.round((now - first) / first * 100) : 0;
      setTile('loss', fixed(now, 3), losses.length < 2 ? 'first reading' : `started at ${fixed(first, 3)}${change ? ` · ${change < 0 ? 'down' : 'up'} ${Math.abs(change)}%` : ''}`, change < 0 ? 'good' : '');
    } else if (rewards.length) {
      const first = rewards[0].reward, now = rewards[rewards.length - 1].reward;
      setTile('loss', fixed(now, 2), rewards.length < 2 ? 'mean reward, first step' : `mean reward · started at ${fixed(first, 2)}`, rewards.length > 1 && now > first ? 'good' : '');
    } else setTile('loss', '—');
    const held = heldPoints();
    if (held.length) {
      const first = held[0].eval_success_rate, now = held[held.length - 1].eval_success_rate;
      const right = rl ? 'passed' : 'tokens right';
      setTile('heldout', fixed(now * 100, 1) + '%', held.length < 2 ? `${right}, before training` : `${right} · started at ${fixed(first * 100, 1)}%`, held.length > 1 && now > first ? 'good' : '');
    } else setTile('heldout', '—');
    setTile('speed', typeof last.tokens_per_second === 'number' ? fixed(last.tokens_per_second, 0) : '—', 'tokens a second');
    setTile('pace', view.pace ? span(view.pace) : '—');
    drawGpus(); drawClock(); keepClock(going);
  }
  // DREAM-762: held-out accuracy at each check: the metrics' numbers, and for a reinforcement run the mean reward of
  // its held-out attempts (DREAM-764; its metrics carry only the check before training).
  function heldPoints() {
    const byStep = new Map(points.filter(p => typeof p.eval_success_rate === 'number').map(p => [p.step, p]));
    for (const [step, [passed, total]] of Object.entries(heldBy)) if (total) byStep.set(Number(step), {step: Number(step), eval_success_rate: passed / total});
    return [...byStep.values()].sort((a, b) => a.step - b.step);
  }
  function chart(title, key, low, high, show = value => fixed(value, 3), source = points) {
    const have = source.filter(p => typeof p[key] === 'number');
    if (have.length < 2) return null;
    const box = el('div', undefined, 'tr-chart'), W = 520, H = 120, first = have[0].step, last = have[have.length - 1].step;
    const values = have.map(p => p[key]), min = low ?? Math.min(...values), max = high ?? Math.max(...values), spread = max - min || 1, across = last - first || 1;
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    const xOf = p => (p.step - first) / across * W, yOf = p => H - 6 - (p[key] - min) / spread * (H - 12);
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('preserveAspectRatio', 'none'); svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', `${title}: ${show(values[0])} at step ${first}, ${show(values[values.length - 1])} at step ${last}`);
    line.setAttribute('points', have.map(p => `${xOf(p).toFixed(1)},${yOf(p).toFixed(1)}`).join(' '));
    line.setAttribute('fill', 'none'); line.setAttribute('vector-effect', 'non-scaling-stroke');
    svg.append(line);
    const plot = el('div', undefined, 'tr-plot'); plot.append(svg, el('span', show(max), 'tr-y tr-y-top'), el('span', show(min), 'tr-y tr-y-low'));
    if (have.length <= 60) for (const p of have) { const dot = el('i', undefined, 'tr-dot'); dot.style.left = xOf(p) / W * 100 + '%'; dot.style.top = yOf(p) / H * 100 + '%'; dot.title = `Step ${p.step}: ${show(p[key])}`; plot.append(dot); }
    const head = el('div', undefined, 'tr-chart-head'); head.append(el('span', title), el('span', show(values[values.length - 1]), 'tr-chart-now'));
    const axis = el('div', undefined, 'tr-axis'); axis.append(el('span', `Step ${first}`), el('span', `Step ${last}`));
    box.dataset.chart = key; box.append(head, plot, axis);
    return box;
  }
  function draw(info) {
    const going = info.status === 'starting' || info.status === 'running', last = Object.assign({}, info.last, ...points);     // each number's newest value
    runExternal = !!info.external;
    const wanted = info.settings?.max_steps || null;
    runTitle.textContent = `${info.model} · ${info.data}`;
    const parts = [];
    if (going) {
      if (typeof last.step === 'number') parts.push(wanted ? `Step ${last.step.toLocaleString()} of ${wanted.toLocaleString()}` : `Step ${last.step.toLocaleString()}`);
      else parts.push(info.status === 'starting' ? 'Starting…' : phaseNow || 'Loading the model…');
      if (typeof last.loss === 'number') parts.push('loss ' + fixed(last.loss, 3));
      else if (typeof last.reward === 'number') parts.push('mean reward ' + fixed(last.reward, 2));
      if (typeof last.tokens_per_second === 'number') parts.push(fixed(last.tokens_per_second, 0) + ' tokens a second');
      if (typeof last.eta_seconds === 'number') parts.push('about ' + span(last.eta_seconds) + ' left');
      else if (typeof last.step === 'number' && last.step > 0 && wanted && typeof last.elapsed_seconds === 'number') parts.push('about ' + span(last.elapsed_seconds / last.step * (wanted - last.step)) + ' left');
      if (info.message) parts.push(info.message);
      if (stopProblem) parts.push(stopProblem);
    } else parts.push(info.status === 'finished' ? `Finished in ${span(info.seconds || 0)}` : info.status === 'stopped' ? 'Stopped' : 'Did not finish');
    const passed = typeof last.eval_success_rate === 'number' ? fixed(last.eval_success_rate * 100, 1) + '%' : '', heldLoss = typeof last.eval_loss === 'number' ? 'loss ' + fixed(last.eval_loss, 3) : '';
    if (passed || heldLoss) parts.push('held-out accuracy ' + [passed, heldLoss].filter(Boolean).join(', '));
    runLine.textContent = parts.join(' · ');
    if (!going && !confirmBox.hidden && run.contains(confirmBox)) closeAsk();
    stop.hidden = !going; stop.disabled = /Stopping/.test(info.message || '');
    const share = going && wanted && typeof last.step === 'number' ? Math.min(100, last.step / wanted * 100) : going ? 0 : 100;
    bar.hidden = !going || !wanted; fill.style.width = share + '%';
    charts.textContent = '';
    for (const made of [chart('Loss', 'loss'), chart('Reward', 'reward', undefined, undefined, value => fixed(value, 2)), chart('Held-out accuracy', 'eval_success_rate', undefined, undefined, value => fixed(value * 100, 1) + '%', heldPoints()), chart('Held-out loss', 'eval_loss'), chart('Speed, tokens a second', 'tokens_per_second', undefined, undefined, value => fixed(value, 0))]) if (made) charts.append(made);
    result.hidden = going; again.hidden = going; run.dataset.status = info.status;
    drawLive(info, last, wanted, going);
    if (!going) result.textContent = info.status === 'finished'
      ? `New model: ${info.out_name}. It is in your model list now; load it like any other.`
      : (info.message || 'The training ended.');
  }
  async function tick() {
    clearTimeout(timer); timer = null;
    if (!watching || panel.hidden || document.hidden) return;
    let live;
    try { live = await ask(`?live=${encodeURIComponent(watching)}&after=${after}&out=${outAfter}&err=${errAfter}&attempts=${tryAfter}`); } catch { timer = setTimeout(tick, 4000); return; }
    if (!live || live.run.id !== watching) return;
    points = points.concat(live.points || []); after = live.after;
    quiet = typeof live.quiet_seconds === 'number' ? live.quiet_seconds : null; quietAt = Date.now(); gpus = live.cards || [];
    if (points.length > 4000) points = points.filter((_, index) => index % 2 === 0 || index === points.length - 1);
    feedUpdate(live); draw(live.run); show();      // the trainer's phase is read before the lines are drawn
    if (live.run.status === 'starting' || live.run.status === 'running') timer = setTimeout(tick, 2000);
    else load();
  }
  function watch(id, fresh) { if (watching !== id || fresh) { watching = id; points = []; after = 0; feedReset(); } showSetup = false; show(); tick(); }
  function show() { setup.hidden = !showSetup; run.hidden = showSetup || !watching; feedShow(); }

  // ------------------------------------------------------------------------------------------- the left column (DREAM-757)
  // The owner, 2026-11-24: [feedback]. While this view
  // shows a run, Lucid Dream's left column tells it: when it started, each step, each held-out check, each attempt a
  // reinforcement run scores (opened for the reply and the thinking), what is happening now, the trainer's own output,
  // and how it ended. It is filled from the same reads as the view; nothing here asks the server on its own.
  const feed = el('section', undefined, 'tr-feed'); feed.id = 'tr-feed'; feed.hidden = true; feed.setAttribute('aria-labelledby', 'tr-feed-h');
  const feedHead = el('div', undefined, 'tr-feed-head'), feedH = el('h2', 'Training', 'nd-sec tr-feed-h'), feedWhat = el('span', '', 'tr-feed-what');
  feedH.id = 'tr-feed-h'; feedHead.append(feedH, feedWhat);
  const feedScroll = el('div', undefined, 'tr-feed-scroll'), feedList = el('div', undefined, 'tr-feed-list');
  feedScroll.id = 'tr-feed-scroll'; feedList.id = 'tr-feed-list'; feedList.setAttribute('role', 'log');
  const feedNow = el('div', undefined, 'tr-feed-now'), nowPulse = el('i', undefined, 'tr-pulse'), nowWhat = el('strong', '', 'tr-feed-now-what'), nowWhen = el('span', '', 'tr-feed-when');
  feedNow.id = 'tr-feed-now'; feedNow.hidden = true; nowPulse.setAttribute('aria-hidden', 'true'); feedNow.append(nowPulse, nowWhat, nowWhen);
  feedScroll.append(feedList, feedNow);
  const outBox = el('div', undefined, 'tr-out'), outHead = el('div', undefined, 'tr-out-head'), outPre = el('pre', '', 'tr-out-text');
  outBox.id = 'tr-out'; outBox.hidden = true; outHead.append(el('strong', 'Trainer output'), el('span', 'what the trainer prints, as it prints it', 'tr-out-note'));
  outBox.append(outHead, outPre);
  feed.append(feedHead, feedScroll, outBox);
  let fedFor = null, fedEnd = false, outAfter = 0, errAfter = 0, tryAfter = 0, outLines = [], lastElapsed = null, lastLoss = null, lastStepAt = null, phaseNow = '', phaseAt = null, phaseDone = false, sawAttempts = false, heldBy = {};
  const clock = ms => new Date(ms).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  // DREAM-760: step 0 is the held-out check the trainer runs before it trains.
  const stepName = (step, wanted) => step === 0 ? 'Before training' : `Step ${Number(step).toLocaleString()}${wanted ? ` of ${Number(wanted).toLocaleString()}` : ''}`;
  function feedReset() {
    fedFor = null; fedEnd = false; outAfter = errAfter = tryAfter = 0; outLines = []; lastElapsed = lastLoss = lastStepAt = phaseAt = null; phaseNow = ''; phaseDone = false; sawAttempts = false; heldBy = {};
    feedList.textContent = ''; outPre.textContent = ''; outBox.hidden = true; feedNow.hidden = true;
  }
  function entry(kind, by, text, at) {
    const box = el('div', undefined, 'tr-entry'), head = el('div', undefined, 'tr-entry-by');
    box.dataset.kind = kind; head.append(el('b', by));
    if (at && isFinite(at)) head.append(el('span', clock(at), 'tr-when'));
    box.append(head);
    if (text) box.append(el('p', text, 'tr-entry-text'));
    return box;
  }
  function add(node) {
    const stick = feedScroll.scrollHeight - feedScroll.scrollTop - feedScroll.clientHeight < 60;
    feedList.append(node);
    if (stick) feedScroll.scrollTop = feedScroll.scrollHeight;
  }
  const count = value => Number(value).toLocaleString();
  function feedPoints(rows, wanted) {
    const timed = rows.filter(p => typeof p.elapsed_seconds === 'number');
    if (!timed.length && !rows.length) return;
    const top = Math.max(lastElapsed ?? -Infinity, ...timed.map(p => p.elapsed_seconds));
    const wroteAt = Date.now() - (quiet ?? 0) * 1000;           // the newest number was written when the file last changed
    const at = p => typeof p.elapsed_seconds === 'number' && isFinite(top) ? wroteAt - (top - p.elapsed_seconds) * 1000 : null;
    for (const p of rows) {
      const when = at(p);
      if (!sawAttempts && (typeof p.loss === 'number' || typeof p.reward === 'number')) {
        const bits = [];
        if (typeof p.loss === 'number') bits.push(`loss ${fixed(p.loss, 3)}` + (lastLoss !== null ? `, ${p.loss <= lastLoss ? 'down' : 'up'} from ${fixed(lastLoss, 3)}` : ''));
        else bits.push(`mean reward ${fixed(p.reward, 2)}`);
        if (typeof p.groups_used === 'number' && typeof p.groups === 'number') bits.push(`${p.groups_used} of ${p.groups} tasks taught something`);
        if (typeof p.cut_off === 'number' && p.cut_off > 0) bits.push(`${count(p.cut_off)} cut off at the token limit`);
        if (typeof p.tokens_per_second === 'number') bits.push(`${fixed(p.tokens_per_second, 0)} tokens a second`);
        if (typeof p.elapsed_seconds === 'number' && lastStepAt !== null && p.elapsed_seconds > lastStepAt) bits.push(`took ${span(p.elapsed_seconds - lastStepAt)}`);
        add(entry('step', `Step ${count(p.step)}${wanted ? ` of ${count(wanted)}` : ''}`, bits.join(' · '), when));
        if (typeof p.loss === 'number') lastLoss = p.loss;
      }
      if (!sawAttempts && (typeof p.eval_success_rate === 'number' || typeof p.eval_loss === 'number')) {
        const bits = [];
        if (typeof p.eval_success_rate === 'number') bits.push(`${fixed(p.eval_success_rate * 100, 1)}% ${typeof p.reward === 'number' ? 'passed' : 'of tokens right'}`);
        if (typeof p.eval_loss === 'number') bits.push(`loss ${fixed(p.eval_loss, 3)}`);
        add(entry('check', p.step ? `Held-out check after step ${count(p.step)}` : 'Held-out check before training', bits.join(' · '), when));
      }
      if (typeof p.elapsed_seconds === 'number') lastStepAt = Math.max(lastStepAt ?? -Infinity, p.elapsed_seconds);
    }
    if (isFinite(top)) lastElapsed = top;
  }
  function attemptEntry(a) {
    const box = el('details', undefined, 'tr-attempt'), line = el('summary');
    // DREAM-764: the reward decides, whatever the reason's wording ("passed", "exact", "matched", "command")
    const held = a.phase === 'heldout', score = typeof a.reward === 'number' ? a.reward : (a.reason === 'passed' ? 1 : 0), passed = score >= 1;
    box.dataset.kind = 'attempt'; box.dataset.result = passed ? 'pass' : score > 0 ? 'part' : 'fail';
    line.append(el('b', held ? 'Held-out' : `Attempt ${a.attempt ?? '?'} of ${a.of ?? '?'}`), el('span', a.task_id || a.family || '', 'tr-attempt-task'),
      el('span', (a.reason || (passed ? 'passed' : 'not passed')) + (typeof a.reward === 'number' ? ` · reward ${fixed(a.reward, 2)}` : ''), 'tr-attempt-result'));
    const meta = [];
    if (typeof a.tokens === 'number') meta.push(`${count(a.tokens)} tokens`);
    if (!held && a.advantage === null) meta.push('taught nothing: every attempt at this task scored the same');
    if (meta.length) line.append(el('span', meta.join(' · '), 'tr-attempt-meta'));
    box.append(line);
    box.addEventListener('toggle', () => {                       // the reply and the thinking are drawn when opened
      if (!box.open || box.dataset.filled) return;
      box.dataset.filled = '1';
      if (a.reasoning) box.append(el('span', 'Thinking', 'tr-attempt-label'), el('pre', a.reasoning, 'tr-attempt-text'));
      box.append(el('span', 'Reply', 'tr-attempt-label'), el('pre', a.content || '(no reply)', 'tr-attempt-text'));
    });
    return box;
  }
  function feedAttempts(rows, wanted) {
    for (const a of rows) {
      sawAttempts = true;
      const at = typeof a.t === 'number' ? a.t * 1000 : Date.now();
      if (a.type === 'phase') {
        phaseNow = `${stepName(a.step, wanted)}: ${a.phase}`; phaseAt = a; phaseDone = false;
        add(entry('phase', `${stepName(a.step, wanted)} · ${a.phase}`, '', at));
      } else if (a.type === 'step') {
        const bits = [];
        if (typeof a.mean_reward === 'number') bits.push(`mean reward ${fixed(a.mean_reward, 2)}`);
        if (typeof a.groups_used === 'number' && typeof a.groups === 'number') bits.push(`${a.groups_used} of ${a.groups} tasks taught something`);
        if (a.cut_off) bits.push(`${count(a.cut_off)} cut off at the token limit`);
        if (typeof a.heldout_pass === 'number') {                // DREAM-763: measured before this step's update
          const at = typeof a.heldout_step === 'number' ? a.heldout_step : a.step - 1;
          bits.push(`held-out ${at === 0 ? 'before training' : `at step ${count(at)}`}: ${fixed(a.heldout_pass * 100, 1)}%`);
        }
        if (typeof a.seconds === 'number') bits.push(`took ${span(a.seconds)}`);
        add(entry('step', `Step ${count(a.step)}${wanted ? ` of ${count(wanted)}` : ''} done`, bits.join(' · '), Date.now()));
      } else {
        // the last phase of a run is its held-out check; once its attempts are in, the trainer is saving
        if (a.phase === 'heldout' && phaseAt?.phase === 'held-out check' && a.step === phaseAt.step) phaseDone = true;
        if (a.phase === 'heldout' && typeof a.step === 'number') {
          const tally = heldBy[a.step] || (heldBy[a.step] = [0, 0]);
          tally[1] += 1; if (typeof a.reward === 'number') tally[0] += a.reward;      // DREAM-764: the mean reward, as the trainer counts it
        }
        add(attemptEntry(a));
      }
    }
  }
  function feedOutput(output) {
    if (!output) return;
    outAfter = output.out_after ?? outAfter; errAfter = output.err_after ?? errAfter;
    if (!output.lines || !output.lines.length) return;
    const stick = outPre.scrollHeight - outPre.scrollTop - outPre.clientHeight < 40;
    outLines.push(...output.lines);
    if (outLines.length > 1500) outLines = outLines.slice(-1000);                // the view keeps the newest; the files keep all
    outPre.textContent = outLines.join('\n'); outBox.hidden = false;
    if (stick) outPre.scrollTop = outPre.scrollHeight;
  }
  function feedUpdate(live) {
    const info = live.run, wanted = info.settings?.max_steps || null, going = info.status === 'starting' || info.status === 'running';
    if (fedFor !== info.id) {
      feedReset(); fedFor = info.id;
      const what = [`${info.model} on ${info.data}`];
      if (typeof info.examples === 'number') what.push(`${count(info.examples)} examples`);
      if (wanted) what.push(`${count(wanted)} steps`);
      add(entry('start', info.external ? 'Following a run started outside Dream' : 'Started', what.join(' · '), Date.parse(info.created)));
    }
    feedWhat.textContent = `${info.model} · ${info.data}`;
    if (live.attempts) { tryAfter = live.attempts.after ?? tryAfter; feedAttempts(live.attempts.rows || [], wanted); }
    feedPoints(live.points || [], wanted);
    feedOutput(live.output);
    feedNow.hidden = !going;
    if (!going && !fedEnd) {
      fedEnd = true;
      const said = info.status === 'finished' ? `New model: ${info.out_name}. It is in your model list now.` : (info.message || 'The training ended.');
      add(entry('end', info.status === 'finished' ? `Finished in ${span(info.seconds || 0)}` : info.status === 'stopped' ? 'Stopped' : 'Did not finish', said, Date.now()));
    }
    feedShow();
  }
  function feedShow() {
    const on = page.dataset.ndSubview === 'train' && panel.isConnected && !panel.hidden && !page.hidden && !showSetup && !!watching && fedFor === watching;
    feed.hidden = !on;
    const orch = page.querySelector('.nd-orch');
    if (orch) orch.classList.toggle('tr-feeding', on);
  }

  // ------------------------------------------------------------------------------------------------------ the list
  const when = text => { const d = new Date(text); return isNaN(d) ? '' : d.toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}); };
  function drawPast() {
    past.textContent = '';
    const rows = (state?.runs || []).filter(row => row.id !== watching || showSetup);
    if (!rows.length) return;
    past.append(el('h3', 'Earlier training'));
    for (const row of rows) {
      const line = el('button', undefined, 'tr-past-row'); line.type = 'button'; line.dataset.status = row.status;
      const outcome = row.status === 'finished' ? `made ${row.out_name}` : row.status === 'stopped' ? 'stopped' : row.status === 'failed' ? 'did not finish' : 'running';
      line.append(el('span', `${when(row.created)} · ${row.model} · ${row.data}`), el('span', outcome + (row.seconds ? ` · ${span(row.seconds)}` : ''), 'tr-past-how'));
      line.onclick = () => watch(row.id, true);
      past.append(line);
    }
  }
  async function load() {
    try { state = await ask(''); } catch (error) { notice.textContent = error.message; notice.hidden = false; return false; }
    if (state.loaded) standing = state.loaded_path || '';                 // a loaded model is the model here
    opened = !state.loaded;
    fillModels();
    if (opened) await refreshPicks(); else askModel();
    if (state.active && watching !== state.active.id) watch(state.active.id, true);
    ready(); drawPast(); show();
    return true;
  }

  // ------------------------------------------------------------------------------------------------------ mounting
  let shown = false;
  function sync() {
    const on = panel.isConnected && !panel.hidden && !page.hidden && !document.hidden;
    if (on && !shown) { load(); tick(); }
    shown = on;
    feedShow();
  }
  function mount() {
    if (!panel.isConnected) { const main = page.querySelector('.nd-main'); if (main) { main.after(panel); panel.hidden = page.dataset.ndSubview !== 'train'; } }
    const body = page.querySelector('#nd-orch-body');                      // DREAM-757: the feed sits where the conversation is
    if (body && feed.parentNode !== body) { const needs = body.querySelector('#nd-needs-sec'); if (needs) needs.after(feed); else body.append(feed); }
    sync();
  }
  new MutationObserver(sync).observe(panel, {attributes: true, attributeFilter: ['hidden']});
  new MutationObserver(mount).observe(page, {attributes: true, attributeFilter: ['hidden'], childList: true, subtree: false});
  document.addEventListener('visibilitychange', sync); window.addEventListener('dream:view', mount); window.addEventListener('dream:session', mount);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount); else mount();
  window.DreamTrain = Object.freeze({mount});
})();
