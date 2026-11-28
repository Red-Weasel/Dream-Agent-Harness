/* DREAM-697 (the owner, 2026-11-21): the coding quiz in Lucid Dream's Evaluations. One button for the common case;
   plain words; progress while it runs; the score at a glance; details only on a click; two runs compared with a tick
   each. DREAM-699: while a run is going each problem is a card among the agent cards, live (its thinking, its words,
   every tool call), and Run opens them. Nothing here polls unless a run is going and Lucid Dream is showing. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const panel = document.getElementById('nd-evaluations');
  if (!panel) return;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = String(text ?? ''); if (cls) n.className = cls; return n; };
  const card = el('section', undefined, 'qz-card'); card.id = 'qz-card'; card.setAttribute('aria-label', 'Coding quiz');
  const head = el('div', undefined, 'qz-head');
  const what = el('div', undefined, 'qz-what');
  const title = el('strong', 'Coding quiz'), line = el('span', '', 'qz-line');
  what.append(title, line);
  const run = el('button', 'Run', 'qz-run'); run.type = 'button'; run.id = 'qz-run';
  const stop = el('button', 'Stop', 'qz-stop'); stop.type = 'button'; stop.id = 'qz-stop'; stop.hidden = true;
  head.append(what, run, stop);
  const options = el('details', undefined, 'qz-options'); options.append(el('summary', 'Options'));
  const fields = el('div', undefined, 'qz-fields');
  const input = (label, type, id) => { const wrap = el('label', undefined, 'qz-field'), box = el('input'); box.type = type; box.id = id; wrap.append(el('span', label), box); fields.append(wrap); return box; };
  const model = input('Model to quiz', 'text', 'qz-model'), port = input('Model server port (blank: the usual one)', 'number', 'qz-port');
  const atOnce = input('Problems at once', 'number', 'qz-parallel'), minutes = input('Minutes allowed per problem', 'number', 'qz-minutes');
  const warmth = input('Temperature', 'number', 'qz-temperature'), thinking = input('Let the model think first', 'checkbox', 'qz-thinking');
  warmth.step = '0.1'; warmth.min = '0'; warmth.max = '2'; atOnce.min = '1'; atOnce.max = '8'; minutes.min = '1'; minutes.max = '240';
  // DREAM-741: the same quiz with the model's helpers on, to compare with a run without them.
  const withHelp = input('With Sandman (your other models may help)', 'checkbox', 'qz-sandman');
  options.append(fields);
  // DREAM-710: which model takes the quiz -- where it runs, the model, its effort. A row of its own, always in view.
  const pick = el('div', undefined, 'qz-pick');
  const select = (label, id) => { const wrap = el('label', undefined, 'qz-field'), box = el('select'); box.id = id; wrap.append(el('span', label), box); pick.append(wrap); return box; };
  const where = select('Run the quiz on', 'qz-provider'), which = select('Model', 'qz-model-pick'), level = select('Effort', 'qz-effort');
  const remembered = () => { try { return JSON.parse(localStorage.getItem('dream.quiz.pick') || 'null') || {}; } catch (e) { return {}; } };
  const remember = () => { try { localStorage.setItem('dream.quiz.pick', JSON.stringify({provider: where.value, model: which.value, effort: level.value})); } catch (e) { /* the choice is then for this visit only */ } };
  const picks = remembered(); let pickKey = null;
  const note = el('p', '', 'qz-note'); note.setAttribute('role', 'status'); note.hidden = true;
  const hint = el('p', '', 'qz-hint'); hint.hidden = true;
  const progress = el('div', undefined, 'qz-progress'); progress.hidden = true;
  const progressLine = el('span', ''), bar = el('progress'); bar.max = 1; bar.value = 0; bar.setAttribute('aria-label', 'Quiz progress');
  const watch = el('button', 'Watch the work', 'qz-watch'); watch.type = 'button'; watch.id = 'qz-watch';
  const top = el('div', undefined, 'qz-progress-top'); top.append(progressLine, watch);
  const liveRows = el('div', undefined, 'qz-live'); liveRows.id = 'qz-live';
  progress.append(top, bar, liveRows);
  // The quiz's place in the workers' bar while it runs: how far it is, and the way back to its score and Stop.
  const chip = el('button', '', 'nd-pill qz-chip'); chip.type = 'button'; chip.id = 'qz-chip'; chip.hidden = true;
  chip.onclick = () => document.getElementById('nd-tab-evaluations')?.click();
  const lucid = () => document.getElementById('dream-nested-page');
  const showing = () => { const page = lucid(); return !!page && !page.hidden && !document.hidden; };
  const cards = () => document.getElementById('nd-tab-agents')?.click();
  watch.onclick = cards;
  const result = el('div', undefined, 'qz-result'); result.hidden = true;
  const past = el('div', undefined, 'qz-past'); past.hidden = true;
  const versus = el('div', undefined, 'qz-versus'); versus.hidden = true;
  card.append(head, pick, options, note, hint, progress, result, past, versus);
  const intro = panel.querySelector('p');
  (intro || panel.firstElementChild).after(card);

  let state = null, timer = null, touched = false, picked = new Set(), shownRun = null, ticks = 0;
  const RAN = ['finished', 'timed_out', 'error'];
  const clock = seconds => { const s = Math.max(0, Math.round(seconds)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
  // --- the live cards: the run's live lines, fed to the agent cards as they are written ---------------------------
  const live = {run: null, next: 0, busy: false, epoch: 0, settled: false};
  function give(run, model, e) {
    const N = window.DreamNested, id = `quiz-${run}-${e.p}`;
    // A session that ended and is not checked yet has no outcome: yellow on the cards, never the green of a pass.
    const unchecked = e.kind === 'status' && e.status === 'completed' && /waiting to be checked$/.test(e.text || '');
    N.feed({...e, ...(unchecked ? {status: 'unknown'} : {}), run_id: id, agent: e.p, model: model || '', external: true});
    const lane = N.lane(id);
    if (!lane || e.kind !== 'status' || typeof e.at !== 'number') return;
    if (e.status === 'running') { if (!lane.quizBegan) { lane.quizBegan = true; lane.since = e.at; } lane.until = null; lane.quizEnd = false; }   // the clock is the problem's own; a resume does not restart it
    else if (e.status === 'paused') { /* still going: neither a start nor an end */ }
    else if (!lane.quizEnd) { lane.quizEnd = true; if (lane.until != null) lane.until = e.at; }
  }
  // DREAM-707: each problem's own Pause, Resume and Stop, from its row or its feed.
  const wire = () => { const N = window.DreamNested; if (!N || !N.setExternalControl || wire.done) return; wire.done = true;
    N.setExternalControl(async (laneId, action) => { const run = live.run, head = `quiz-${run}-`;
      if (!run || !laneId.startsWith(head)) throw new Error('That problem is not part of the quiz that is running.');
      await api('', {action: 'problem', id: run, problem: laneId.slice(head.length), do: action === 'agent_stop' ? 'stop' : action === 'agent_pause' ? 'pause' : 'resume'}); }); };
  async function feed() {
    wire();
    const N = window.DreamNested, id = state?.active?.id || live.run;
    if (!id || !N || !N.feed || live.busy) return;
    if (live.run !== id) { N.dropExternal('quiz-'); Object.assign(live, {run: id, next: 0, settled: false}); live.epoch++; }
    live.busy = true;
    try {
      for (let round = 0; round < 40; round++) {
        const epoch = live.epoch, data = await api(`?live=${id}&after=${live.next}`);
        if (epoch !== live.epoch) continue;                    // the cards were rebuilt meanwhile: from the start again
        const events = Array.isArray(data.events) ? data.events : [];
        for (const e of events) give(id, data.model, e);
        const moved = typeof data.next === 'number' && data.next > live.next;
        if (moved) live.next = data.next;
        if (!moved) break;
      }
    } catch (e) { /* the next look tries again */ } finally { live.busy = false; }
  }
  // The page rebuilt its cards from the conversation's history (a reconnect): the quiz's go back in from the start.
  window.addEventListener('dream:event', e => { if (e.detail?.m?.kind === 'history' && live.run) { live.next = 0; live.epoch++; live.settled = false; setTimeout(() => { if (showing()) feed(); }, 60); } });
  const api = async (query, body) => {
    const response = await fetch('/api/quiz' + (query || ''), {method: body ? 'POST' : 'GET',
      headers: {'X-Dream-Token': TOKEN, ...(body ? {'Content-Type': 'application/json'} : {})}, ...(body ? {body: JSON.stringify(body)} : {})});
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.error) throw new Error(data.error || 'The quiz is unavailable right now.');
    return data;
  };
  const say = text => { note.textContent = text || ''; note.hidden = !text; };
  const took = seconds => seconds == null ? '' : seconds < 90 ? `${seconds} seconds` : `${Math.round(seconds / 60)} minutes`;
  const when = stamp => { const d = new Date(stamp); return isNaN(d) ? '' : d.toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}); };
  const passed = rows => rows.filter(r => r.pass === true).length;
  // DREAM-712: what a run used, said short: 1,240,000 -> 1.2M, 80,400 -> 80K
  const short = n => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}K` : String(n || 0);
  const used = (sent, got) => sent || got ? `used ${short(sent)} tokens in, ${short(got)} out` : '';
  // DREAM-724: tok/s and prefill, as the engine measured them: one task's, and a run's (all its tokens over all its time)
  const speed = r => [r.gen_tps ? `${r.gen_tps} tok/s` : '', r.prefill_tps ? `prefill ${Math.round(r.prefill_tps).toLocaleString('en-US')} tok/s` : ''].filter(Boolean).join(' · ');
  const runSpeed = rows => { const sum = k => rows.reduce((t, r) => t + (r[k] || 0), 0), g = sum('gen_seconds'), p = sum('prefill_seconds');
    return speed({gen_tps: g > 0 ? Math.round(10 * sum('gen_tokens') / g) / 10 : 0, prefill_tps: p > 0 ? Math.round(sum('prefill_tokens') / p) : 0}); };
  const ranOn = (model, effort, helped) => model ? model + (effort ? ` at ${effort} effort` : '') + (helped ? ' with Sandman' : '') : '';
  const helpers = (asks, tokens) => asks ? `helpers asked ${asks} time${asks === 1 ? '' : 's'}, ${short(tokens)} tokens` : '';   // DREAM-741

  function showProgress(active) {
    const rows = active.problems || [], done = rows.filter(r => !['waiting', 'running', 'paused'].includes(r.state)), going = rows.filter(r => r.state === 'running' || r.state === 'paused');
    progress.hidden = false; bar.value = rows.length ? done.length / rows.length : 0;
    const lanes = Math.max(1, active.lanes || (active.settings || {}).parallel || 1), left = rows.length - done.length;
    const first = Math.min(rows.length, done.length + 1), last = Math.min(rows.length, done.length + Math.max(1, going.length));
    const where = last > first ? `Problems ${first} to ${last} of ${rows.length}` : `Problem ${first} of ${rows.length}`;
    const checked = rows.filter(r => typeof r.pass === 'boolean'), good = checked.filter(r => r.pass).length;
    chip.hidden = false; chip.textContent = `Quiz ${done.length} / ${rows.length}` + (checked.length ? ` · ${good} passed` : '');
    chip.title = `Coding quiz: ${done.length} of ${rows.length} problems finished. Click for its score and Stop.`;
    if (!chip.isConnected) document.getElementById('nd-drawer-btn')?.before(chip);
    liveRows.textContent = '';
    if (active.status === 'grading') { progressLine.textContent = 'Checking the answers…'; return; }
    if (active.status === 'starting') { progressLine.textContent = 'Getting the quiz ready…'; return; }
    const average = done.length ? done.reduce((sum, r) => sum + (r.seconds || 0), 0) / done.length : 0;
    const remaining = average ? ` · about ${took(Math.round(average * left / lanes))} left` : '';
    progressLine.textContent = `${where} · ${lanes === 1 ? 'one at a time' : lanes + ' at a time'}` + remaining;
    const now = Date.now() / 1000;
    for (const r of going) liveRows.append(el('div', r.state === 'paused' ? `${r.id} · paused by you` : `${r.id} · working ${r.started_at ? clock(now - r.started_at) : ''}`, 'qz-live-row qz-going'));
    for (const r of done.slice().reverse()) {
      const how = r.state === 'timed_out' ? 'ran out of time' : r.state === 'error' ? 'the session failed' : r.state !== 'finished' ? 'stopped' : r.pass === true ? 'passed' : r.pass === false ? 'did not pass' : 'finished, being checked';
      liveRows.append(el('div', [r.id, how, r.seconds != null ? took(r.seconds) : '', r.tool_calls ? `${r.tool_calls} tool calls` : ''].filter(Boolean).join(' · '), 'qz-live-row' + (r.state === 'finished' && r.pass === true ? ' qz-row-pass' : r.state === 'finished' && r.pass === false ? ' qz-row-fail' : '')));
    }
  }

  function showResult(latest, runs) {
    result.textContent = ''; result.hidden = !latest; shownRun = latest ? latest.id : null;
    if (!latest) return;
    // A stopped run scores what ran: a problem that never ran is "not run", never a failure.
    const rows = latest.problems || [], cut = latest.status === 'stopped', ran = cut ? rows.filter(r => RAN.includes(r.state)) : rows, score = passed(ran);
    const top = el('div', undefined, 'qz-score');
    top.append(el('strong', !cut ? `Passed ${score} of ${rows.length}` : ran.length ? `Passed ${score} of the ${ran.length} that finished` : 'Stopped before any problem finished'));
    if (cut) top.append(el('span', `Stopped after ${ran.length} of ${rows.length} problems finished${ran.length ? '' : '; nothing was scored'}.`, 'qz-same'));
    const earlier = cut ? null : (runs || []).find(r => r.id !== latest.id && r.status === 'done' && r.of === rows.length && r.created < latest.created && r.model === latest.settings?.model);   // the same model's last run
    if (earlier) { const change = score - earlier.passed; top.append(el('span', change > 0 ? `Better than last run: +${change}` : change < 0 ? `Worse than last run: ${change}` : 'Same as last run', change > 0 ? 'qz-up' : change < 0 ? 'qz-down' : 'qz-same')); }
    const total = key => rows.reduce((sum, r) => sum + (r[key] || 0), 0);
    top.append(el('span', [ranOn(latest.settings?.model, latest.settings?.effort, latest.settings?.sandman), latest.seconds != null ? `took ${took(latest.seconds)}` : '', used(total('input_tokens'), total('output_tokens')), latest.settings?.sandman ? (helpers(total('sandman_asks'), total('sandman_tokens')) || 'no helper was asked') : '', runSpeed(rows), when(latest.created)].filter(Boolean).join(' · '), 'qz-meta'));
    result.append(top);
    if (latest.message && !cut) result.append(el('p', latest.message, 'qz-note'));
    const areas = el('div', undefined, 'qz-areas');
    for (const area of [...new Set(rows.map(r => r.area))].sort()) {
      const mine = rows.filter(r => r.area === area), did = mine.filter(r => ran.includes(r)), ok = passed(did), rowEl = el('div', undefined, 'qz-area');
      const said = !did.length ? 'not run' : did.length < mine.length ? `${ok} of ${did.length} · ${mine.length - did.length} not run` : `${ok} of ${mine.length}`;
      const meter = el('meter'); meter.min = 0; meter.max = mine.length; meter.value = ok; meter.setAttribute('aria-label', `${area}: ${said}`);
      rowEl.append(el('span', area), meter, el('span', said)); areas.append(rowEl);
    }
    result.append(areas);
    const details = el('details', undefined, 'qz-problems'); details.append(el('summary', 'Each problem'));
    for (const r of rows) {
      const counted = ran.includes(r), good = counted && r.pass === true;
      const item = el('details', undefined, 'qz-problem ' + (good ? 'qz-pass' : counted ? 'qz-fail' : 'qz-skip'));
      const how = !counted ? (r.started ? 'stopped before it finished' : 'not run') : r.state === 'timed_out' ? 'ran out of time' : r.state === 'error' ? 'the session failed' : good ? 'passed' : 'did not pass';
      item.append(el('summary', `${good ? '✓' : counted ? '✗' : '–'} ${r.id} · ${how}`));
      const facts = [r.detail || r.error || '', [r.turns != null ? `${r.turns} turns` : '', r.tool_calls != null ? `${r.tool_calls} tool calls` : '', r.failed_tool_calls ? `${r.failed_tool_calls} tool calls failed` : '', r.wrong_calls ? `${r.wrong_calls} with wrong arguments` : '', r.nonzero_exits ? `${r.nonzero_exits} commands ended with an error (normal while debugging)` : '', r.recovered_calls ? `${r.recovered_calls} recovered from text` : '', speed(r), r.seconds != null ? took(r.seconds) : ''].filter(Boolean).join(' · ')].filter(Boolean);
      for (const fact of facts) item.append(el('p', fact, 'qz-detail'));
      const open = el('button', 'Show the conversation', 'qz-link'); open.type = 'button';
      open.onclick = async () => { open.disabled = true; try { const data = await api(`?run=${latest.id}&transcript=${encodeURIComponent(r.id)}`); const box = el('pre', JSON.stringify(data.unfinished_reply ? {messages: data.messages, cut_off_in_the_middle_of: data.unfinished_reply} : (data.messages || data), null, 1).slice(0, 200000), 'qz-transcript'); open.replaceWith(box); } catch (e) { open.disabled = false; say(e.message); } };
      item.append(open); details.append(item);
    }
    result.append(details);
  }

  function showPast(runs) {
    const finished = (runs || []).filter(r => ['done', 'stopped', 'failed'].includes(r.status));
    past.textContent = ''; past.hidden = finished.length < 2;
    if (past.hidden) { versus.hidden = true; return; }
    past.append(el('strong', 'Earlier runs'), el('span', 'Tick two to compare them.', 'qz-meta'));
    for (const r of finished.slice(0, 12)) {
      const row = el('label', undefined, 'qz-run-row'), box = el('input'); box.type = 'checkbox'; box.checked = picked.has(r.id); box.setAttribute('aria-label', `Compare the run from ${when(r.created)}`);
      box.onchange = () => { box.checked ? picked.add(r.id) : picked.delete(r.id); if (picked.size > 2) { picked.delete([...picked][0]); showPast(state.runs); } showVersus(); };
      row.append(box, el('span', `${when(r.created)} · ${ranOn(r.model, r.effort, r.sandman)} · ${r.status === 'failed' ? 'did not run' : r.status === 'stopped' ? `stopped after ${r.ran ?? 0} of ${r.of}${r.ran ? ` · passed ${r.passed}` : ''}` : `passed ${r.passed} of ${r.of}`}${r.seconds != null ? ` · ${took(r.seconds)}` : ''}${used(r.input_tokens, r.output_tokens) ? ' · ' + used(r.input_tokens, r.output_tokens) : ''}${helpers(r.sandman_asks, r.sandman_tokens) ? ' · ' + helpers(r.sandman_asks, r.sandman_tokens) : ''}`));
      past.append(row);
    }
  }

  async function showVersus() {
    versus.textContent = ''; versus.hidden = picked.size !== 2;
    if (versus.hidden) return;
    try {
      const data = await api('?compare=' + [...picked].join(','));
      versus.append(el('strong', `${when(data.before.created)}: ${data.before.passed} of ${data.before.of}  →  ${when(data.after.created)}: ${data.after.passed} of ${data.after.of}`));
      versus.append(el('p', data.fixed.length ? `Now passing: ${data.fixed.join(', ')}` : 'Nothing newly passing.', 'qz-up'));
      versus.append(el('p', data.broke.length ? `No longer passing: ${data.broke.join(', ')}` : 'Nothing newly failing.', data.broke.length ? 'qz-down' : 'qz-same'));
    } catch (e) { say(e.message); }
  }

  const local = () => where.value === 'machx' || !where.value;
  const account = () => (state?.choices || []).find(c => c.key === where.value);
  const chosenModel = () => local() ? model.value.trim() : which.value;
  function fillEfforts(first) {
    const entry = (account()?.models || []).find(m => m.id === which.value), efforts = entry ? entry.efforts : [];
    level.textContent = ''; level.append(new Option(efforts.length ? "The provider's default" : 'This model has no effort setting', ''));
    for (const e of efforts) level.append(new Option(e, e));
    level.disabled = !efforts.length;
    if (first && efforts.includes(picks.effort)) level.value = picks.effort;
  }
  function fillModels(first) {
    const models = account()?.models || [];
    which.textContent = ''; for (const m of models) which.append(new Option(m.label && m.label !== m.id ? `${m.label} · ${m.id}` : m.id, m.id));
    if (first && models.some(m => m.id === picks.model)) which.value = picks.model;
    fillEfforts(first);
  }
  function fillPick() {
    const list = state.choices || [], key = JSON.stringify(list.map(c => [c.key, c.models.map(m => [m.id, m.efforts])]));
    if (key !== pickKey) {                                        // built once, and again only if the lists change
      const first = pickKey === null, keep = first ? picks.provider : where.value; pickKey = key;
      where.textContent = ''; where.append(new Option('The local model on this computer', 'machx'));
      for (const c of list) where.append(new Option(c.label, c.key));
      where.value = [...where.options].some(o => o.value === keep) ? keep : 'machx';
      fillModels(first);
    }
    const here = local();
    which.parentElement.hidden = here; level.parentElement.hidden = here;
    for (const box of [model, port, warmth, thinking]) box.parentElement.hidden = !here;   // these belong to the local model
  }
  where.onchange = () => { fillModels(false); remember(); render(); };
  which.onchange = () => { fillEfforts(false); remember(); render(); };
  level.onchange = remember;

  function render() {
    if (!state) return;
    const active = state.active, count = (state.problems || []).length, defaults = state.defaults || {};
    if (!touched) { model.value = defaults.model || ''; atOnce.value = defaults.parallel; minutes.value = defaults.minutes; warmth.value = defaults.temperature; thinking.checked = !!defaults.thinking; }
    fillPick();
    for (const box of [where, which, level]) box.disabled = !!active || (box === level && level.options.length < 2);
    line.textContent = !state.available ? 'The coding quiz is not installed on this computer.'
      : `${active?.settings?.model || chosenModel() || (local() ? 'No local model is being served' : 'Choose a model')} · Coding quiz (${active ? (active.problems || []).length : count})`;
    run.hidden = !!active; run.disabled = !state.available || !chosenModel(); stop.hidden = !active;
    if (active) showProgress(active); else { progress.hidden = true; chip.hidden = true; }
    // Said before Run: a model serving one request at a time runs the quiz one problem at a time.
    const wanted = Number(atOnce.value) || 3, lanes = state.lanes;
    const slow = !active && state.available && local() && lanes && lanes < wanted;
    const paid = !active && state.available && !local() && !!chosenModel();
    hint.hidden = !slow && !paid;
    if (paid) hint.textContent = `This runs all ${count} problems on your ${account()?.label || 'account'} sign-in, ${wanted} at a time, and uses that subscription.`;
    if (slow) hint.textContent = `Your model is serving ${lanes === 1 ? 'one request' : lanes + ' requests'} at a time, so the quiz will run ${lanes === 1 ? 'one problem' : lanes + ' problems'} at a time. To run ${wanted} at once, load the model with Parallel requests set to ${wanted}.`;
    if (!active || shownRun !== (state.latest || {}).id) showResult(state.latest, state.runs);
    showPast(state.runs);
    schedule();
  }
  // One clock while a run is going and Lucid Dream is on screen: the cards are fed each time, the run's state is read
  // every third time, and the working problems' clocks move in between.
  function schedule() {
    clearTimeout(timer); timer = null;
    if (state?.active && showing()) timer = setTimeout(beat, 700);
  }
  async function beat() {
    timer = null; ticks++;
    if (ticks % 3 === 0) return refresh();
    await feed();
    if (state?.active && !panel.hidden) showProgress(state.active);
    schedule();
  }

  async function refresh() {
    try { state = await api(); say(state.active?.message || ''); } catch (e) { say(e.message); schedule(); return; }
    await feed();
    if (!state.active && live.run && !live.settled) { live.settled = true; await feed(); }   // the checked answers, once
    render();
  }

  for (const box of [model, port, atOnce, minutes, warmth, thinking, withHelp]) box.addEventListener('input', () => { touched = true; if (box === model) render(); });
  run.onclick = async () => {
    run.disabled = true; say('');
    const settings = local()
      ? {provider: 'machx', model: model.value.trim(), parallel: Number(atOnce.value) || 3,
         minutes: Number(minutes.value) || 30, temperature: Number(warmth.value), thinking: thinking.checked, ...(port.value ? {port: Number(port.value)} : {})}
      : {provider: where.value, model: which.value, parallel: Number(atOnce.value) || 3, minutes: Number(minutes.value) || 30,
         ...(level.value ? {effort: level.value} : {})};   // DREAM-710: the account, model and effort chosen
    if (withHelp.checked) settings.sandman = true;          // DREAM-741
    let began = false;
    try { await api('', {action: 'start', settings}); began = true; } catch (e) { say(e.message); }
    await refresh();
    if (began) cards();                                          // the work itself: each problem on a card, live
  };
  stop.onclick = async () => { stop.disabled = true; try { await api('', {action: 'stop', id: state.active.id}); say('Stopping after the problems that are running…'); } catch (e) { say(e.message); } stop.disabled = false; };
  new MutationObserver(() => { if (!panel.hidden) refresh(); else schedule(); }).observe(panel, {attributes: true, attributeFilter: ['hidden']});
  document.addEventListener('visibilitychange', () => { if (showing()) refresh(); });
  // Lucid Dream opened (or the page loaded on it): one look, so a run already going shows its cards without a click.
  const page = lucid();
  if (page) new MutationObserver(() => { if (showing()) refresh(); else { clearTimeout(timer); timer = null; } }).observe(page, {attributes: true, attributeFilter: ['hidden']});
  if (showing()) refresh();
})();
