/* DREAM-717 (the owner, 2026-11-21): the DeepSWE benchmark in Lucid Dream's Evaluations, beside the coding quiz. One
   Run; the tasks go one at a time, each in a container of its own with Dream inside; while one works it is a worker in
   the agent list, live (its thinking, its words, every tool call, its context), with its own Pause and Stop. Whether a
   task passed is the benchmark's own check. Nothing here polls unless a run is going and Lucid Dream is showing. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const panel = document.getElementById('nd-evaluations');
  if (!panel) return;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = String(text ?? ''); if (cls) n.className = cls; return n; };
  const card = el('section', undefined, 'qz-card ds-card'); card.id = 'ds-card'; card.setAttribute('aria-label', 'DeepSWE benchmark');
  const head = el('div', undefined, 'qz-head'), what = el('div', undefined, 'qz-what');
  const line = el('span', '', 'qz-line');
  what.append(el('strong', 'DeepSWE benchmark'), line);
  const run = el('button', 'Run', 'qz-run'); run.type = 'button'; run.id = 'ds-run';
  const stop = el('button', 'Stop', 'qz-stop'); stop.type = 'button'; stop.id = 'ds-stop'; stop.hidden = true;
  head.append(what, run, stop);
  const pick = el('div', undefined, 'qz-pick'), wrap = el('label', undefined, 'qz-field'), which = el('select'); which.id = 'ds-tasks';
  wrap.append(el('span', 'Which tasks'), which); pick.append(wrap);
  // DREAM-723: the thinking effort of the run: sent with every request of every task, and kept in the run's record
  const wrapEffort = el('label', undefined, 'qz-field'), effort = el('select'); effort.id = 'ds-effort';
  wrapEffort.append(el('span', 'Thinking effort'), effort); pick.append(wrapEffort);
  const keptEffort = () => { try { return localStorage.getItem('dream.deepswe.effort') || ''; } catch (e) { return ''; } };
  effort.onchange = () => { try { localStorage.setItem('dream.deepswe.effort', effort.value); } catch (e) { /* for this visit only */ } render(); };
  const note = el('p', '', 'qz-note'); note.setAttribute('role', 'status'); note.hidden = true;
  const hint = el('p', '', 'qz-hint'); hint.hidden = true;
  const loaded = el('p', '', 'qz-hint'); loaded.id = 'ds-loaded'; loaded.hidden = true;      // DREAM-718: how the model is loaded
  const overall = el('p', '', 'qz-hint'); overall.id = 'ds-overall'; overall.hidden = true;   // DREAM-722: the whole benchmark so far
  const progress = el('div', undefined, 'qz-progress'); progress.hidden = true;
  const progressLine = el('span', ''), bar = el('progress'); bar.max = 1; bar.value = 0; bar.setAttribute('aria-label', 'DeepSWE progress');
  const watch = el('button', 'Watch the work', 'qz-watch'); watch.type = 'button'; watch.id = 'ds-watch';
  const top = el('div', undefined, 'qz-progress-top'); top.append(progressLine, watch);
  const liveRows = el('div', undefined, 'qz-live'); liveRows.id = 'ds-live';
  progress.append(top, bar, liveRows);
  const chip = el('button', '', 'nd-pill qz-chip'); chip.type = 'button'; chip.id = 'ds-chip'; chip.hidden = true;
  chip.onclick = () => document.getElementById('nd-tab-evaluations')?.click();
  const lucid = () => document.getElementById('dream-nested-page');
  const showing = () => { const page = lucid(); return !!page && !page.hidden && !document.hidden; };
  const workers = () => document.getElementById('nd-tab-agents')?.click();
  watch.onclick = workers;
  const result = el('div', undefined, 'qz-result'); result.hidden = true;
  const past = el('div', undefined, 'qz-past'); past.hidden = true;
  card.append(head, pick, overall, note, hint, loaded, progress, result, past);
  (document.getElementById('qz-card') || panel.querySelector('p') || panel.firstElementChild).after(card);

  let state = null, timer = null, shownRun = null, ticks = 0, optionsKey = null;
  const ENDED = ['passed', 'failed', 'error', 'stopped'], GOING = ['preparing', 'running', 'paused', 'checking'];
  const clock = seconds => { const s = Math.max(0, Math.round(seconds)); return s >= 3600 ? `${Math.floor(s / 3600)}:${String(Math.floor(s % 3600 / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}` : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
  const took = seconds => seconds == null ? '' : seconds < 90 ? `${seconds} seconds` : seconds < 5400 ? `${Math.round(seconds / 60)} minutes` : `${(seconds / 3600).toFixed(1)} hours`;
  const when = stamp => { const d = new Date(stamp); return isNaN(d) ? '' : d.toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}); };
  const short = n => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}K` : String(n || 0);
  const used = (sent, got) => sent || got ? `used ${short(sent)} tokens in, ${short(got)} out` : '';
  // DREAM-724: tok/s and prefill, as the engine measured them: one task's, and a run's (all its tokens over all its time)
  const speed = r => [r.gen_tps ? `${r.gen_tps} tok/s` : '', r.prefill_tps ? `prefill ${Math.round(r.prefill_tps).toLocaleString('en-US')} tok/s` : ''].filter(Boolean).join(' · ');
  const runSpeed = rows => { const sum = k => rows.reduce((t, r) => t + (r[k] || 0), 0), g = sum('gen_seconds'), p = sum('prefill_seconds');
    return speed({gen_tps: g > 0 ? Math.round(10 * sum('gen_tokens') / g) / 10 : 0, prefill_tps: p > 0 ? Math.round(sum('prefill_tokens') / p) : 0}); };
  const say = text => { note.textContent = text || ''; note.hidden = !text; };
  const api = async (query, body) => {
    const response = await fetch('/api/deepswe' + (query || ''), {method: body ? 'POST' : 'GET',
      headers: {'X-Dream-Token': TOKEN, ...(body ? {'Content-Type': 'application/json'} : {})}, ...(body ? {body: JSON.stringify(body)} : {})});
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.error) throw new Error(data.error || 'The benchmark is unavailable right now.');
    return data;
  };

  // --- the live work: a run's live lines, fed to the agent list as they are written -------------------------------
  const live = {run: null, next: '', busy: false, epoch: 0, settled: false};
  const HEAD = 'deepswe-';
  function give(runId, model, e) {
    const N = window.DreamNested, id = `${HEAD}${runId}-${e.p}`;
    N.feed({...e, run_id: id, agent: e.p, model: model || '', external: true});
    const lane = N.lane(id);
    if (!lane || e.kind !== 'status' || typeof e.at !== 'number') return;
    if (e.status === 'running') { if (!lane.quizBegan) { lane.quizBegan = true; lane.since = e.at; } lane.until = null; lane.quizEnd = false; }   // the clock is the task's own; a resume does not restart it
    else if (e.status === 'paused') { /* still going: neither a start nor an end */ }
    else if (!lane.quizEnd) { lane.quizEnd = true; if (lane.until != null) lane.until = e.at; }
  }
  const wire = () => { const N = window.DreamNested; if (!N || !N.setExternalControl || wire.done) return; wire.done = true;
    N.setExternalControl(async (laneId, action) => { const runId = live.run, start = `${HEAD}${runId}-`;
      if (!runId || !laneId.startsWith(start)) throw new Error('That task is not part of the benchmark run that is going.');
      await api('', {action: 'task', id: runId, task: laneId.slice(start.length), do: action === 'agent_stop' ? 'stop' : action === 'agent_pause' ? 'pause' : 'resume'}); }, HEAD); };
  async function feed(only) {
    wire();
    const N = window.DreamNested, id = only || state?.active?.id || live.run;
    if (!id || !N || !N.feed || live.busy) return;
    if (live.run !== id) { N.dropExternal(HEAD); Object.assign(live, {run: id, next: '', settled: false}); live.epoch++; }
    live.busy = true;
    try {
      for (let round = 0; round < 40; round++) {
        const epoch = live.epoch, data = await api(`?live=${id}&after=${encodeURIComponent(live.next)}`);
        if (epoch !== live.epoch) continue;                    // the list was rebuilt meanwhile: from the start again
        for (const e of Array.isArray(data.events) ? data.events : []) give(id, data.model, e);
        const moved = typeof data.next === 'string' && data.next !== live.next;
        if (moved) live.next = data.next;
        if (!moved) break;
      }
    } catch (e) { /* the next look tries again */ } finally { live.busy = false; }
  }
  // The page rebuilt its workers from the conversation's history (a reconnect): the benchmark's go back in from the start.
  window.addEventListener('dream:event', e => { if (e.detail?.m?.kind === 'history' && live.run) { live.next = ''; live.epoch++; live.settled = false; setTimeout(() => { if (showing()) feed(); }, 60); } });

  const how = r => r.state === 'passed' ? 'passed' : r.state === 'failed' ? 'did not pass' : r.state === 'error' ? 'could not be run' : r.state === 'stopped' ? (r.started_at ? 'stopped' : 'not run') : r.state === 'preparing' ? 'its container is being set up' : r.state === 'checking' ? 'finished, being checked' : r.state === 'paused' ? 'paused by you' : r.state === 'running' ? 'working' : 'waiting';
  const tests = r => [r.f2p_total ? `${r.f2p_passed} of ${r.f2p_total} new tests` : '', r.p2p_total ? `${r.p2p_passed} of ${r.p2p_total} existing tests` : ''].filter(Boolean).join(' · ');

  function showProgress(active) {
    const rows = active.tasks || [], done = rows.filter(r => ENDED.includes(r.state)), going = rows.filter(r => GOING.includes(r.state));
    progress.hidden = false; bar.value = rows.length ? done.length / rows.length : 0;
    const good = done.filter(r => r.pass === true).length;
    chip.hidden = false; chip.textContent = `DeepSWE ${done.length} / ${rows.length}` + (done.length ? ` · ${good} passed` : '');
    chip.title = `DeepSWE benchmark: ${done.length} of ${rows.length} tasks finished. Click for its score and Stop.`;
    if (!chip.isConnected) document.getElementById('nd-drawer-btn')?.before(chip);
    liveRows.textContent = '';
    if (active.status === 'starting') { progressLine.textContent = active.message || 'Getting the benchmark ready…'; return; }
    progressLine.textContent = `Task ${Math.min(rows.length, done.length + 1)} of ${rows.length} · one at a time`;
    const now = Date.now() / 1000;
    for (const r of going) liveRows.append(el('div', `${r.id} · ${how(r)}${r.started_at && r.state !== 'paused' ? ' ' + clock(now - r.started_at) : ''}${r.tool_calls ? ` · ${r.tool_calls} tool calls` : ''}`, 'qz-live-row qz-going'));
    for (const r of done.slice().reverse()) liveRows.append(el('div', [r.id, how(r), tests(r), r.seconds != null ? took(r.seconds) : '', speed(r)].filter(Boolean).join(' · '), 'qz-live-row' + (r.state === 'passed' ? ' qz-row-pass' : r.state === 'failed' ? ' qz-row-fail' : '')));
  }

  function showResult(latest) {
    result.textContent = ''; result.hidden = !latest; shownRun = latest ? latest.id : null;
    if (!latest) return;
    const rows = latest.tasks || [], checked = rows.filter(r => r.state === 'passed' || r.state === 'failed'), score = checked.filter(r => r.pass === true).length, cut = checked.length < rows.length;
    const top = el('div', undefined, 'qz-score');
    top.append(el('strong', !cut ? `Passed ${score} of ${rows.length}` : checked.length ? `Passed ${score} of the ${checked.length} that were checked` : 'No task was checked'));
    if (cut) top.append(el('span', `${rows.length - checked.length} of ${rows.length} tasks were not run or could not be run.`, 'qz-same'));
    const total = key => rows.reduce((sum, r) => sum + (r[key] || 0), 0);
    top.append(el('span', [(latest.settings?.model || '') + (latest.settings?.effort ? ` at ${latest.settings.effort} effort` : ''), latest.seconds != null ? `took ${took(latest.seconds)}` : '', used(total('input_tokens'), total('output_tokens')), runSpeed(rows), when(latest.created)].filter(Boolean).join(' · '), 'qz-meta'));
    const again = el('button', 'Watch the work', 'qz-link'); again.type = 'button'; again.id = 'ds-rewatch';
    again.onclick = async () => { again.disabled = true; await feed(latest.id); again.disabled = false; workers(); };
    top.append(again);
    result.append(top);
    if (latest.message) result.append(el('p', latest.message, 'qz-note'));
    const areas = el('div', undefined, 'qz-areas');
    for (const language of [...new Set(rows.map(r => r.language || 'other'))].sort()) {
      const mine = rows.filter(r => (r.language || 'other') === language), did = mine.filter(r => checked.includes(r)), ok = did.filter(r => r.pass === true).length, rowEl = el('div', undefined, 'qz-area');
      const said = !did.length ? 'not run' : did.length < mine.length ? `${ok} of ${did.length} · ${mine.length - did.length} not run` : `${ok} of ${mine.length}`;
      const meter = el('meter'); meter.min = 0; meter.max = mine.length; meter.value = ok; meter.setAttribute('aria-label', `${language}: ${said}`);
      rowEl.append(el('span', language), meter, el('span', said)); areas.append(rowEl);
    }
    result.append(areas);
    const details = el('details', undefined, 'qz-problems'); details.append(el('summary', 'Each task'));
    for (const r of rows) {
      const counted = checked.includes(r), good = r.pass === true;
      const item = el('details', undefined, 'qz-problem ' + (good ? 'qz-pass' : counted ? 'qz-fail' : 'qz-skip'));
      item.append(el('summary', `${good ? '✓' : counted ? '✗' : '–'} ${r.id} · ${how(r)}`));
      const facts = [tests(r), r.detail || '', r.session && r.session !== 'finished' ? `Its session ${r.session === 'time_limit' ? 'ran out of time' : r.session === 'stopped' ? 'was stopped' : 'failed'}${r.session_error ? ': ' + r.session_error : ''}` : '',
        [r.requests != null ? `${r.requests} requests` : '', r.tool_calls != null ? `${r.tool_calls} tool calls` : '', r.failed_tool_calls ? `${r.failed_tool_calls} tool calls failed` : '', r.wrong_calls ? `${r.wrong_calls} with wrong arguments` : '', r.nonzero_exits ? `${r.nonzero_exits} commands ended with an error (normal while debugging)` : '', r.peak_prompt_tokens ? `largest prompt ${short(r.peak_prompt_tokens)} tokens` : '', speed(r), used(r.input_tokens, r.output_tokens), r.seconds != null ? took(r.seconds) : ''].filter(Boolean).join(' · ')].filter(Boolean);
      for (const fact of facts) item.append(el('p', fact, 'qz-detail'));
      if (r.trial) { const open = el('button', 'Show the conversation', 'qz-link'); open.type = 'button';
        open.onclick = async () => { open.disabled = true; try { const data = await api(`?run=${latest.id}&transcript=${encodeURIComponent(r.id)}`); const box = el('pre', JSON.stringify(data.unfinished_reply ? {messages: data.messages, cut_off_in_the_middle_of: data.unfinished_reply} : (data.messages || data), null, 1).slice(0, 200000), 'qz-transcript'); open.replaceWith(box); } catch (e) { open.disabled = false; say(e.message); } };
        item.append(open); }
      details.append(item);
    }
    result.append(details);
  }

  function showPast(runs) {
    const finished = (runs || []).filter(r => ['done', 'stopped', 'failed'].includes(r.status));
    past.textContent = ''; past.hidden = finished.length < 2;
    if (past.hidden) return;
    past.append(el('strong', 'Earlier runs'));
    for (const r of finished.slice(0, 12)) past.append(el('div', `${when(r.created)} · ${r.model || ''}${r.effort ? ` at ${r.effort} effort` : ''} · ${r.status === 'failed' ? 'did not run' : r.ran < r.of ? `passed ${r.passed} of the ${r.ran} checked (${r.of} chosen)` : `passed ${r.passed} of ${r.of}`}${r.seconds != null ? ` · ${took(r.seconds)}` : ''}${used(r.input_tokens, r.output_tokens) ? ' · ' + used(r.input_tokens, r.output_tokens) : ''}${speed(r) ? ' · ' + speed(r) : ''}`, 'qz-run-row'));
  }

  function fillTasks() {
    const rows = state.tasks || [], left = state.remaining || [], key = rows.length + ':' + (state.trio || []).join(',') + ':' + left.length;
    if (key === optionsKey) return;
    const first = optionsKey === null; optionsKey = key; const kept = which.value; which.textContent = '';
    // DREAM-722: once some tasks are done, the rest is the choice offered first (a task whose session broke off is in it)
    const some = left.length > 0 && left.length < rows.length;
    if (some) which.append(new Option(`The ${left.length} ${left.length === 1 ? 'task' : 'tasks'} not done yet`, 'remaining'));
    if ((state.trio || []).length) which.append(new Option(`${state.trio.length} tasks for a first look (${[...new Set(state.trio.map(id => rows.find(r => r.id === id)?.language))].filter(Boolean).join(', ')})`, 'trio'));
    which.append(new Option(`All ${rows.length} tasks`, 'all'));
    for (const language of [...new Set(rows.map(r => r.language).filter(Boolean))].sort()) which.append(new Option(`${language} only (${rows.filter(r => r.language === language).length} tasks)`, 'language:' + language));
    const one = el('optgroup'); one.label = 'One task'; for (const r of rows) one.append(new Option(r.id, 'task:' + r.id)); which.append(one);
    if (some && (first || kept === 'trio')) which.value = 'remaining';
    else if ([...which.options].some(o => o.value === kept)) which.value = kept;
  }
  const chosen = () => { const rows = state?.tasks || [], v = which.value;
    return v === 'remaining' ? (state.remaining || []) : v === 'trio' ? (state.trio || []) : v === 'all' ? rows.map(r => r.id) : v.startsWith('language:') ? rows.filter(r => r.language === v.slice(9)).map(r => r.id) : v.startsWith('task:') ? [v.slice(5)] : []; };
  which.onchange = () => render();

  function render() {
    if (!state) return;
    const active = state.active;
    fillTasks(); which.disabled = !!active;
    const levels = state.efforts || [];
    if (effort.options.length !== levels.length) {
      const was = effort.value || keptEffort(); effort.textContent = '';
      for (const level of levels) effort.append(new Option(level === levels[0] ? `${level} (the published runs' level)` : level, level));
      if (levels.includes(was)) effort.value = was;
    }
    effort.disabled = !!active;
    const count = active ? (active.tasks || []).length : chosen().length;
    line.textContent = !state.available ? state.why : `${active?.settings?.model || state.model || 'No local model is being served'} · DeepSWE (${count} ${count === 1 ? 'task' : 'tasks'})`;
    pick.hidden = !state.available;
    run.hidden = !!active; run.disabled = !state.available || !state.model || !count; stop.hidden = !active;
    if (active) showProgress(active); else { progress.hidden = true; chip.hidden = true; }
    hint.hidden = !!active || !state.available;
    hint.textContent = `The tasks run one at a time on your local model, each in a container of its own. A task may take up to 3 hours${count > 1 ? `, so ${count} tasks can take up to ${count * 3} hours` : ''}. You can stop at any time; what was checked is kept.`;
    const all = state.overall;
    overall.hidden = !state.available || !all || !all.done;
    if (!overall.hidden) overall.textContent = `The whole benchmark so far: passed ${all.passed} of the ${all.done} ${all.done === 1 ? 'task' : 'tasks'} done · ${all.of - all.done} of ${all.of} still to run.`;
    // DREAM-718: said before Run, never a refusal: the context each task will have, and the benchmark's settings.
    const served = state.served, full = state.full_context || 200000, s = state.sampling || {};
    loaded.hidden = !!active || !state.available || !state.model;
    if (!loaded.hidden) {
      const each = served && served.context ? `${served.context.toLocaleString('en-US')} tokens of context for each task` : 'the model did not say how much context a task gets';
      const lanes = served && served.lanes > 1 ? `${served.lanes} lanes, ` : '';
      const short = served && ((served.lanes || 1) > 1 || (served.context && served.context < full));
      loaded.textContent = `Your model is loaded with ${lanes}${each}.` + (short ? ' The benchmark is meant for one lane with the full context (about 262,000 tokens): load the model with Parallel requests 1 and the whole context for a score that compares with published ones. It will still run as it is.' : '')
        + ` Settings: the benchmark's published ones (temperature ${s.temperature}, top-p ${s.top_p}, top-k ${s.top_k}, no repetition penalty, thinking ${s.thinking ? 'on' : 'off'})`
        + (effort.value && effort.value !== levels[0] ? `, except the thinking effort: ${effort.value} instead of ${levels[0]}. That is faster, and the score no longer compares directly with published ones.` : `, at ${levels[0] || 'the engine\'s own'} thinking effort.`);
      loaded.classList.toggle('ds-short', !!short);
    }
    if (!active || shownRun !== (state.latest || {}).id) showResult(state.latest);
    showPast(state.runs);
    schedule();
  }
  function schedule() { clearTimeout(timer); timer = null; if (state?.active && showing()) timer = setTimeout(beat, 700); }
  async function beat() {
    timer = null; ticks++;
    if (ticks % 3 === 0) return refresh();
    await feed();
    if (state?.active && !panel.hidden) showProgress(state.active);
    schedule();
  }
  async function refresh() {
    try { state = await api(); say(state.active?.status === 'running' ? state.active.message || '' : ''); } catch (e) { say(e.message); schedule(); return; }
    if (state.active || live.run) await feed();
    if (!state.active && live.run && !live.settled) { live.settled = true; await feed(); }   // the checked outcome, once
    render();
  }

  run.onclick = async () => {
    run.disabled = true; say('');
    let began = false;
    try { await api('', {action: 'start', settings: {tasks: chosen(), ...(effort.value ? {effort: effort.value} : {})}}); began = true; } catch (e) { say(e.message); }
    await refresh();
    if (began) workers();                                        // the work itself: each task a worker, live
  };
  stop.onclick = async () => { stop.disabled = true; try { await api('', {action: 'stop', id: state.active.id}); say('Stopping the task that is working…'); } catch (e) { say(e.message); } stop.disabled = false; };
  new MutationObserver(() => { if (!panel.hidden) refresh(); else schedule(); }).observe(panel, {attributes: true, attributeFilter: ['hidden']});
  document.addEventListener('visibilitychange', () => { if (showing()) refresh(); });
  const page = lucid();
  if (page) new MutationObserver(() => { if (showing()) refresh(); else { clearTimeout(timer); timer = null; } }).observe(page, {attributes: true, attributeFilter: ['hidden']});
  if (showing()) refresh();
})();
