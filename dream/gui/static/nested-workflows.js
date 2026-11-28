/* Lucid missions: saved planning plus explicitly reviewed isolated execution. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const $ = id => document.getElementById(id);
  const page = $('dream-nested-page');
  if (!page) return;
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = String(text ?? '');
    if (cls) n.className = cls;
    return n;
  };
  const button = (text, action) => {
    const b = el('button', text, 'nd-pill'); b.type = 'button'; b.onclick = action; return b;
  };
  const panel = el('section', undefined, 'nd-wf nd-missions');
  panel.id = 'nd-workflows'; panel.hidden = true;
  panel.setAttribute('role', 'tabpanel'); panel.setAttribute('aria-labelledby', 'nd-tab-workflows');
  const toolbar = el('div', undefined, 'nd-mission-toolbar');
  const pickerLabel = el('label', 'Saved mission');
  const picker = el('select'); picker.id = 'nd-mission-picker'; pickerLabel.htmlFor = picker.id;
  const create = button('New mission', () => editMission(true));
  const refresh = button('Refresh', () => load(true));
  const notice = el('p', '', 'nd-mission-notice'); notice.setAttribute('role', 'status');
  const alert = el('p', '', 'nd-mission-error'); alert.setAttribute('role', 'alert'); alert.hidden = true;
  const layout = el('div', undefined, 'nd-mission-layout');
  const content = el('div', undefined, 'nd-mission-content');
  const inspector = el('aside', undefined, 'nd-mission-inspector'); inspector.hidden = true;
  inspector.setAttribute('aria-label', 'Mission editor');
  const recovery = el('section', undefined, 'nd-mission-recovery'); recovery.setAttribute('aria-label', 'Run recovery records');
  toolbar.append(pickerLabel, picker, create, refresh); layout.append(content, inspector);
  panel.append(toolbar, notice, alert, layout, recovery);
  const columns = [['open', 'Ready'], ['active', 'Working'], ['blocked', 'Blocked'], ['review', 'Review'], ['verified', 'Checked record'], ['reported_done', 'Reported done']];
  let identity = '', generation = 0, selected = '', mission = null, listings = [], editor = null;
  let loading = false, busy = false, timer = 0, backoff = 10000, visibleBefore = false, lastPicker = '';
  let restoreFormControls = null, switchingBefore = false, dragged = null;
  const controllers = new Set();
  const scope = () => ({workspace: window.DREAM_SESSION?.workspace || '', session_id: window.DREAM_SESSION?.session_id || ''});
  const scopeKey = () => JSON.stringify(scope());
  const visible = () => panel.isConnected && !panel.hidden && !page.hidden && !document.hidden;
  const lineage = (seq, key) => seq === generation && key === identity && key === scopeKey();
  const current = (seq, key) => lineage(seq, key) && !window.DREAM_PROJECT_SWITCHING;
  const message = text => { notice.textContent = text; };
  function error(text) { alert.textContent = text; alert.hidden = !text; }
  function controls() {
    const unavailable = busy || loading || !scope().workspace || !scope().session_id || !!window.DREAM_PROJECT_SWITCHING;
    create.disabled = unavailable || !!editor;
    picker.disabled = unavailable || !!editor || !listings.length;
    refresh.disabled = unavailable;
    panel.setAttribute('aria-busy', String(busy || loading));
    runPane.querySelectorAll('button,select').forEach(b => { b.disabled = unavailable || !!editor || b.dataset.runLocked === 'true'; });
    content.querySelectorAll('button').forEach(b => { b.disabled = unavailable || !!editor; if (b.classList.contains('nd-mission-task')) b.draggable = !b.disabled; });
  }
  async function request(action, payload, seq = generation, key = identity) {
    if (!current(seq, key)) throw Error('The workspace or conversation changed.');
    const controller = new AbortController(); controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const read = ['list', 'detail', 'run_list', 'run_status', 'run_review'].includes(action);
      const params = new URLSearchParams(scope());
      if (read && payload) for (const [name, value] of Object.entries(payload)) params.set(name, value);
      const query = read ? '?' + params.toString() : '';
      const options = {signal: controller.signal, cache: 'no-store', headers: {'X-Dream-Token': typeof TOKEN !== 'undefined' ? TOKEN : ''}};
      if (payload && !read) {
        options.method = 'POST'; options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify({...payload, ...scope()});
      }
      const response = await fetch('/api/missions/' + action + query, options);
      const data = await response.json();
      if (!current(seq, key)) throw Error('The workspace or conversation changed.');
      if (!response.ok) throw Error(data.error || 'Mission request failed. Your entered text is kept.');
      const s = scope();
      if (data.workspace !== s.workspace || data.session_id !== s.session_id) throw Error('The response belongs to another workspace or conversation. Refresh to try again.');
      return data;
    } finally { clearTimeout(timeout); controllers.delete(controller); }
  }
  function schedule() {
    clearTimeout(timer);
    if (visible()) timer = setTimeout(() => load(false), backoff);
  }
  function invalidate() {
    generation++; controllers.forEach(c => c.abort()); controllers.clear(); clearTimeout(timer);
    if (restoreFormControls) { restoreFormControls(); restoreFormControls = null; }
    loading = busy = false; dragged = null;
  }
  function identityChanged() {
    const next = scopeKey();
    if (next === identity) return false;
    invalidate(); identity = next; selected = ''; mission = null; listings = []; lastPicker = ''; editor = null;
    inspector.replaceChildren(); inspector.hidden = true; runPane.replaceChildren(); runsVisible = false; runs = []; runState = null; runSignature = ''; runError = ''; recovery.replaceChildren(); delete recovery.dataset.signature; picker.replaceChildren();
    content.replaceChildren(el('p', 'Loading saved missions…', 'nd-muted')); error(''); return true;
  }
  function syncVisibility() {
    const changed = identityChanged();
    const on = visible(), switching = !!window.DREAM_PROJECT_SWITCHING;
    const switchChanged = switching !== switchingBefore;
    if ((!on && visibleBefore) || switchChanged) invalidate();
    switchingBefore = switching;
    if (on && (!visibleBefore || changed || switchChanged) && !switching) load(false);
    visibleBefore = on; controls();
  }
  function renderPicker() {
    const signature = JSON.stringify([selected, listings.map(m => [m.id, m.title])]);
    if (signature === lastPicker) return;
    lastPicker = signature; picker.replaceChildren();
    if (!listings.length) { const o = el('option', 'No saved missions'); o.value = ''; picker.append(o); }
    for (const m of listings) { const o = el('option', m.title || m.goal || 'Untitled mission'); o.value = m.id; picker.append(o); }
    picker.value = selected;
  }
  async function load(manual) {
    identityChanged();
    if (!visible() || busy || loading) return;
    if (!scope().workspace || !scope().session_id || window.DREAM_PROJECT_SWITCHING) {
      message('Waiting for a confirmed workspace and conversation.'); controls(); schedule(); return;
    }
    const seq = generation, key = identity;
    loading = true; controls(); if (manual || !mission) message('Loading missions…');
    try {
      const data = await request('list', null, seq, key);
      listings = data.missions || [];
      if (!selected && !editor) selected = listings[0]?.id || '';
      renderPicker(); renderRecoveries(data);
      if (selected && !editor) {
        const result = await request('detail', {mission_id: selected}, seq, key);
        const changed = !mission || mission.revision !== result.mission.revision || mission.id !== result.mission.id;
        mission = result.mission;
        if (changed) renderMission();
      } else if (!editor && !selected) { mission = null; renderMission(); }
      await loadRuns(seq, key);
      backoff = 10000;
      if (editor) {
        const latest = listings.find(m => m.id === selected);
        message(latest && mission && latest.revision !== mission.revision ? 'Saved data changed. Your edit is kept; save may require refreshing after you copy your changes.' : 'Your open edit is kept. Save or cancel to refresh its details.');
      } else message('Saved in this workspace. Planning edits do not start agents.');
      if (manual) error('');
    } catch (e) {
      if (current(seq, key)) { error(e.name === 'AbortError' ? 'The mission request timed out. Refresh to try again.' : e.message); message(mission ? 'Showing the last loaded mission.' : 'Missions could not be loaded.'); backoff = Math.min(backoff * 2, 60000); }
    } finally { if (lineage(seq, key)) { loading = false; controls(); schedule(); } }
  }
  function textBlock(title, value, parent) {
    if (!value) return;
    const d = el('details'); d.append(el('summary', title), el('p', value, 'nd-mission-prose')); parent.append(d);
  }
  function renderMission() {
    content.replaceChildren(); renderRuns();
    if (!mission) {
      content.append(el('h2', 'Start a mission'), el('p', 'Save a goal and its success criteria, then add tasks. Return here to continue the work across conversations.', 'nd-muted'));
      return;
    }
    const head = el('div', undefined, 'nd-mission-heading'); head.append(el('h2', mission.title));
    const actions = el('div', undefined, 'nd-mission-actions');
    actions.append(button('Review launch', launchEditor), button('Edit mission', () => editMission(false)), button('Add continuation to draft', stage));
    head.append(actions); content.append(head, el('p', mission.goal, 'nd-mission-goal'));
    const details = el('div', undefined, 'nd-mission-context');
    textBlock('Success criteria', mission.acceptance, details); textBlock('Accepted decisions', mission.decisions, details);
    content.append(details);
    const taskActions = el('div', undefined, 'nd-mission-actions');
    taskActions.append(button('Add task', () => editTask(null)), button('Link existing task', linkTask)); content.append(taskActions);
    const board = el('div', undefined, 'nd-mission-board'); board.setAttribute('aria-label', 'Mission tasks');
    for (const [key, label] of columns) {
      const group = el('section', undefined, 'nd-mission-column'); group.dataset.column = key; group.setAttribute('aria-label', label);
      const tasks = (mission.tasks || []).filter(t => t.column === key);
      group.append(el('h3', label + ' · ' + tasks.length));
      if (!tasks.length) group.append(el('p', 'No tasks', 'nd-muted'));
      for (const t of tasks) {
        const b = button('', () => editTask(t)); b.className = 'nd-mission-task'; b.dataset.taskId = t.id;
        b.title = 'Open task details. Drag within this column to change priority.';
        b.draggable = true;
        b.ondragstart = e => {
          if (busy || loading || editor) { e.preventDefault(); return; }
          dragged = {id: t.id, column: key, revision: mission.revision, identity};
          e.dataTransfer.effectAllowed = 'move'; e.dataTransfer.setData('text/plain', String(t.id));
        };
        b.ondragover = e => {
          if (dragged && dragged.column === key && dragged.id !== t.id) { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; }
        };
        b.ondrop = e => {
          e.preventDefault();
          const from = dragged; dragged = null;
          if (!from || from.column !== key || from.id === t.id) return;
          if (from.identity !== identity || from.revision !== mission.revision || busy || loading || editor) { error('The task board changed. Try reordering again.'); return; }
          const ids = mission.tasks.map(task => task.id), old = ids.indexOf(from.id), target = ids.indexOf(t.id);
          ids.splice(old, 1); ids.splice(target, 0, from.id); mutate('task_order', {task_ids: ids});
        };
        b.ondragend = () => { dragged = null; };
        b.append(el('strong', t.title), el('span', '#' + t.id + (t.owner ? ' · ' + t.owner : ''), 'nd-muted'));
        if (t.deliverable) b.append(el('span', t.deliverable));
        if (t.depends_on?.length) b.append(el('span', 'After ' + t.depends_on.map(id => '#' + id).join(', '), 'nd-muted'));
        group.append(b);
      }
      board.append(group);
    }
    content.append(board, el('p', 'Reported done is a task status. Checked record requires stored completion evidence; this view does not independently rerun its checks.', 'nd-muted'));
    updateExecutionBadges(); controls();
  }
  function renderRecoveries(data) {
    // Preserve expanded details and keyboard focus when a refresh reports no change.
    const signature = JSON.stringify([data.recoveries, data.recovery_available]);
    if (recovery.dataset.signature === signature) return;
    recovery.dataset.signature = signature; recovery.replaceChildren();
    const list = el('details'); list.append(el('summary', 'Run recovery records · ' + (data.recoveries || []).length));
    list.append(el('p', 'Inspection only. A held run lock does not establish useful progress. Unsettled effects need reconciliation before continuation.', 'nd-muted'));
    if (!data.recovery_available) list.append(el('p', 'Run recovery records are unavailable in this session.', 'nd-muted'));
    else if (!data.recoveries?.length) list.append(el('p', 'No saved runs found in the bounded scan.', 'nd-muted'));
    for (const run of data.recoveries || []) {
      const row = el('details'); row.append(el('summary', run.goal || run.run_id));
      const facts = el('dl');
      for (const [label, value] of [['Run', run.run_id], ['Observed state', run.status], ['Recorded state', run.recorded_status], ['Ownership', run.ownership], ['Continuation', run.continuation], ['Reconciliation', run.requires_reconciliation ? 'Required' : 'Not reported as required'], ['Summary', run.summary], ['Requirements', run.requirements]]) {
        facts.append(el('dt', label), el('dd', typeof value === 'object' ? JSON.stringify(value) : value || 'Unreported'));
      }
      row.append(facts); list.append(row);
    }
    recovery.append(list);
  }
  function openEditor(title) {
    if (busy || loading || editor) return null;
    editor = {dirty: false, trigger: document.activeElement}; inspector.replaceChildren(); inspector.hidden = false;
    const heading = el('h3', title); heading.tabIndex = -1;
    const form = el('form'); form.setAttribute('aria-label', title); form.addEventListener('input', () => { editor.dirty = true; });
    inspector.append(heading, form); controls(); heading.focus({preventScroll: true});
    inspector.scrollIntoView({block: 'nearest', inline: 'nearest'}); return form;
  }
  function field(form, label, value = '', multiline = false) {
    const wrap = el('label', label, 'nd-mission-field'), input = el(multiline ? 'textarea' : 'input');
    input.value = value || ''; if (multiline) input.rows = 4;
    wrap.append(input); form.append(wrap); return input;
  }
  function closeEditor() {
    const trigger = editor?.trigger; editor = null; inspector.replaceChildren(); inspector.hidden = true; controls();
    if (trigger?.isConnected) trigger.focus({preventScroll: true}); else picker.focus({preventScroll: true});
    schedule();
  }
  function finishForm(form, label, submit) {
    const actions = el('div', undefined, 'nd-mission-actions');
    const save = el('button', label, 'nd-pill'); save.type = 'submit';
    actions.append(save, button('Cancel edit', closeEditor)); form.append(actions);
    form.onsubmit = e => { e.preventDefault(); submit(); };
  }
  async function mutate(action, payload, form) {
    if (busy || loading) return;
    const seq = generation, key = identity;
    busy = true; error(''); controls(); message('Saving…');
    let focusAfterSave = null;
    const fields = form ? [...form.querySelectorAll('input,textarea,button,select')] : [];
    const disabled = fields.map(f => f.disabled); fields.forEach(f => { f.disabled = true; });
    restoreFormControls = () => fields.forEach((f, i) => { f.disabled = disabled[i]; });
    try {
      const data = await request(action, {...payload, ...(action === 'create' ? {} : {mission_id: mission.id, expected_revision: mission.revision})}, seq, key);
      mission = data.mission; selected = mission.id;
      if (!listings.some(m => m.id === selected)) listings.push(mission);
      else listings = listings.map(m => m.id === selected ? mission : m);
      closeEditor(); renderPicker(); renderMission(); message('Saved. No agent was started.');
      const savedTask = payload.task_id && content.querySelector('[data-task-id="' + Number(payload.task_id) + '"]');
      focusAfterSave = savedTask || picker;
    } catch (e) {
      if (current(seq, key)) { error(e.name === 'AbortError' ? 'Save confirmation was not received. Your text is kept; check saved state before retrying.' : e.message); message('Save was not confirmed. Your entered text is kept.'); }
    } finally {
      if (lineage(seq, key)) { busy = false; if (restoreFormControls) restoreFormControls(); restoreFormControls = null; controls(); focusAfterSave?.focus({preventScroll: true}); schedule(); }
    }
  }
  function editMission(isNew) {
    const form = openEditor(isNew ? 'New mission' : 'Edit mission'); if (!form) return;
    const m = isNew ? {} : mission;
    const requestId = isNew ? crypto.randomUUID() : null;
    const title = field(form, 'Mission title', m.title); title.required = true; title.maxLength = 200;
    const goal = field(form, 'Goal', m.goal, true); goal.required = true;
    const acceptance = field(form, 'Success criteria', m.acceptance, true);
    const decisions = field(form, 'Accepted decisions', m.decisions, true);
    finishForm(form, isNew ? 'Create mission' : 'Save mission', () => mutate(isNew ? 'create' : 'update', {title: title.value, goal: goal.value, acceptance: acceptance.value, decisions: decisions.value, ...(isNew ? {request_id: requestId} : {})}, form));
    title.focus();
  }
  function editTask(task) {
    const form = openEditor(task ? 'Edit task #' + task.id : 'Add task'); if (!form) return;
    const title = field(form, 'Task title', task?.title); title.required = true;
    const owner = field(form, 'Owner (planning label)', task?.owner);
    form.append(el('p', 'An owner label records responsibility; it does not launch or assign a live worker.', 'nd-muted'));
    const deliverable = field(form, 'Deliverable', task?.deliverable, true);
    const notes = field(form, 'Notes', task?.notes, true);
    const dependencies = el('fieldset'); dependencies.append(el('legend', 'Depends on'));
    const checks = [];
    for (const t of mission.tasks || []) {
      if (task && t.id === task.id) continue;
      const label = el('label', undefined, 'nd-mission-dependency'), check = el('input'); check.type = 'checkbox'; check.value = t.id;
      check.checked = (task?.depends_on || []).includes(t.id); checks.push(check);
      label.append(check, document.createTextNode('#' + t.id + ' ' + t.title)); dependencies.append(label);
    }
    if (!checks.length) dependencies.append(el('p', 'No other tasks in this mission.', 'nd-muted'));
    form.append(dependencies);
    let status;
    if (task) {
      const label = el('label', 'Task status', 'nd-mission-field'); status = el('select');
      for (const [value, name] of [['open', 'Ready'], ['active', 'Working'], ['blocked', 'Blocked'], ['done', 'Reported done']]) {
        const option = el('option', name); option.value = value; status.append(option);
      }
      status.value = task.status; label.append(status); form.append(label);
      form.append(el('p', 'Checked completion is recorded by the managed run’s evidence flow. It cannot be granted here.', 'nd-muted'));
      if (task.managed_run || task.completion_basis) {
        const evidence = el('details'); evidence.append(el('summary', 'Completion record'));
        const facts = el('dl');
        for (const [labelText, value] of [['Basis', task.completion_basis], ['Run', task.managed_run], ['State', task.managed_state], ['Receipt', task.managed_receipt]]) {
          if (value) facts.append(el('dt', labelText), el('dd', value));
        }
        evidence.append(facts); form.append(evidence);
      }
      const ordered = [...mission.tasks].sort((a, b) => a.position - b.position).map(t => t.id), index = ordered.indexOf(task.id);
      const moves = el('div', undefined, 'nd-mission-actions');
      for (const [labelText, step] of [['Move earlier', -1], ['Move later', 1]]) {
        const b = button(labelText, () => {
          if (editor?.dirty) { error('Save or cancel your task edits before changing its order.'); return; }
          const next = [...ordered]; [next[index], next[index + step]] = [next[index + step], next[index]];
          mutate('task_order', {task_ids: next}, form);
        }); b.disabled = index + step < 0 || index + step >= ordered.length; moves.append(b);
      }
      form.append(moves);
    }
    finishForm(form, task ? 'Save task' : 'Create task', () => {
      const payload = {title: title.value, owner: owner.value, deliverable: deliverable.value, notes: notes.value, depends_on: checks.filter(c => c.checked).map(c => Number(c.value))};
      if (task) { payload.task_id = task.id; if (status.value !== task.status) payload.status = status.value; }
      mutate(task ? 'task_update' : 'task_add', payload, form);
    }); title.focus();
  }
  function linkTask() {
    const form = openEditor('Link existing task'); if (!form) return;
    const id = field(form, 'Existing task ID'); id.type = 'number'; id.min = '1'; id.step = '1'; id.required = true;
    form.append(el('p', 'Link a task from this workspace by its ID. Its existing status and evidence are preserved.', 'nd-muted'));
    finishForm(form, 'Link task', () => mutate('task_link', {task_id: Number(id.value)}, form)); id.focus();
  }
  async function stage() {
    if (busy || loading || editor || !mission) return;
    const seq = generation, key = identity, id = mission.id, revision = mission.revision;
    const composer = $('input');
    const available = () => current(seq, key) && visible() && mission?.id === id && mission.revision === revision && composer?.isConnected && !composer.disabled && !composer.readOnly && !composer.closest('[inert]') && !document.querySelector('footer')?.inert && !(typeof sending !== 'undefined' && sending);
    if (!available()) { error('Wait until the chat draft is available.'); return; }
    busy = true; controls(); error(''); message('Preparing continuation…');
    try {
      const data = await request('handoff', {mission_id: id, expected_revision: revision}, seq, key);
      const checked = await request('detail', {mission_id: id}, seq, key);
      if (!available() || data.mission_id !== id || data.revision !== revision || checked.mission.revision !== revision) throw Error('The mission changed. Refresh it before adding a continuation.');
      if (typeof data.text !== 'string' || !data.text.trim()) throw Error('No continuation was returned.');
      // Read at the moment of adoption: newer text typed during the request wins.
      const combined = composer.value ? composer.value + '\n\n' + data.text : data.text;
      if (combined.length > 64000) throw Error('The combined draft exceeds 64,000 characters. Shorten the draft and try again.');
      composer.value = combined; composer.dispatchEvent(new Event('input', {bubbles: true}));
      if (typeof grow === 'function') grow();
      if (typeof draftAttachments !== 'undefined') draftAttachments.save();
      message('Continuation added to your draft. Review it and send when ready.'); composer.focus();
    } catch (e) { if (current(seq, key)) { error(e.name === 'AbortError' ? 'Continuation timed out. Your chat draft is unchanged.' : e.message); message('Continuation was not added.'); } }
    finally { if (lineage(seq, key)) { busy = false; controls(); schedule(); } }
  }
  // Execution has its own pane and immutable preview. Planning edits never dispatch.
  const runPane = el('section', undefined, 'nd-mission-runs');
  runPane.setAttribute('aria-label', 'Mission execution');
  layout.after(runPane);
  let runsVisible = false, runs = [], runState = null, runSignature = '', runError = '';
  const launchDrafts = new Map();
  const showJSON = (title, value, parent, expanded = false) => {
    const details = el('details'); details.open = expanded;
    details.append(el('summary', title), el('pre', JSON.stringify(value, null, 2), 'nd-run-json'));
    parent.append(details); return details;
  };
  const runValue = data => data.run || data;
  function runButton(label, action, enabled = true) {
    const b = button(label, action); b.dataset.runLocked = String(!enabled); b.disabled = !enabled; return b;
  }
  function selectField(form, label, choices, value = '') {
    const wrap = el('label', label, 'nd-mission-field'), input = el('select');
    for (const [id, text] of choices) { const option = el('option', text); option.value = id; input.append(option); }
    input.value = value; wrap.append(input); form.append(wrap); return input;
  }
  function numberField(form, label, value, min, max) {
    const input = field(form, label, String(value)); input.type = 'number'; input.min = String(min); input.max = String(max); input.step = '1'; input.required = true; return input;
  }
  function runPayload(extra = {}, target = mission) {
    return {mission_id: target.id, expected_revision: target.revision, request_id: crypto.randomUUID(), ...extra};
  }
  async function runCall(action, payload, form, adopt) {
    if (busy || loading) return;
    const seq = generation, key = identity;
    busy = true; error(''); controls();
    const inputs = form ? [...form.querySelectorAll('input,textarea,select,button')] : [];
    const disabled = inputs.map(input => input.disabled);
    restoreFormControls = () => inputs.forEach((input, i) => { input.disabled = disabled[i]; });
    inputs.forEach(input => { input.disabled = true; });
    try {
      const data = await request(action, payload, seq, key);
      if (current(seq, key)) adopt(data);
    } catch (e) {
      if (current(seq, key)) {
        error(e.name === 'AbortError' ? 'Confirmation was not received. Your draft is kept. Refresh runs before retrying; the action may have completed.' : e.message);
        message('Action was not confirmed. Your entered text is kept.');
      }
    } finally {
      if (lineage(seq, key)) {
        busy = false; restoreFormControls?.(); restoreFormControls = null; controls(); schedule();
      }
    }
  }
  async function loadRuns(seq = generation, key = identity) {
    if (!runsVisible || !mission) return;
    try {
      const data = await request('run_list', {mission_id: mission.id}, seq, key);
      runs = (data.runs || []).filter(run => run.mission_id === mission.id);
      const id = runs.some(run => run.run_id === runState?.run_id) ? runState.run_id : runs[0]?.run_id;
      runState = id ? runValue(await request('run_status', {mission_id: mission.id, run_id: id}, seq, key)) : null;
      runError = ''; renderRuns();
    } catch (e) {
      if (current(seq, key)) { runError = e.name === 'AbortError' ? 'Run refresh timed out.' : e.message; renderRuns(); }
    }
  }
  function executionAssignments(run = runState) {
    return Array.isArray(run?.coordination?.assignments) ? run.coordination.assignments.filter(item => item && typeof item === 'object') : [];
  }
  const executionLabel = status => ({pending: 'queued', accepted: 'task checked', needs_attention: 'needs attention'}[status] || String(status || 'unreported').replaceAll('_', ' '));
  function updateExecutionBadges() {
    const assignments = runState?.mission_id === mission?.id ? executionAssignments() : [];
    for (const card of content.querySelectorAll('.nd-mission-task')) {
      card.querySelector('.nd-execution-badge')?.remove();
      const assignment = assignments.find(item => String(item.task_id) === card.dataset.taskId);
      if (!assignment) continue;
      const badge = el('span', 'Execution: ' + executionLabel(assignment.status), 'nd-execution-badge');
      badge.dataset.state = assignment.status || 'unreported';
      badge.title = [assignment.worker_id ? 'Worker ' + assignment.worker_id : '', assignment.receipt_id ? 'Receipt ' + assignment.receipt_id : ''].filter(Boolean).join(' · ');
      card.append(badge);
    }
  }
  function renderCoordination(run) {
    const coordination = run.coordination;
    if (!coordination && run.options?.strategy !== 'swarm') return;
    const section = el('section', undefined, 'nd-coordination'); section.setAttribute('aria-label', 'Task execution assignments');
    section.append(el('h3', 'Task execution'));
    section.append(el('p', 'These are recorded execution states. The planning board keeps its saved statuses. A checked task does not complete the mission until final verification passes.', 'nd-muted'));
    if (!coordination) { section.append(el('p', 'Waiting for observed task assignments. No workers have been reported yet.', 'nd-muted')); runPane.append(section); return; }
    const facts = el('dl', undefined, 'nd-run-facts');
    const active = Array.isArray(coordination.active_workers) ? coordination.active_workers.length : Number.isFinite(coordination.active_workers) ? coordination.active_workers : 'Not reported';
    const dispatches = Number.isFinite(coordination.dispatches) ? coordination.dispatches : 'Not reported';
    const maximum = coordination.max_dispatches ?? run.options?.limits?.max_dispatches;
    const deadline = Number.isFinite(coordination.deadline) ? new Date(coordination.deadline * 1000).toLocaleString() : coordination.deadline || 'Not reported';
    facts.append(el('dt', 'Current workers'), el('dd', active), el('dt', 'Shared dispatch budget'), el('dd', dispatches + (maximum != null ? ' / ' + maximum : '')),
      el('dt', 'Shared deadline'), el('dd', deadline), el('dt', 'Per-provider limit'), el('dd', run.options?.per_provider_limit ?? 'Not reported'));
    section.append(facts);
    const grid = el('div', undefined, 'nd-assignment-grid');
    for (const assignment of executionAssignments(run)) {
      const item = el('section', undefined, 'nd-assignment'); item.dataset.taskId = String(assignment.task_id); item.dataset.state = assignment.status || 'unreported';
      const task = mission?.tasks?.find(task => task.id === assignment.task_id);
      const reviewedTask = run.plan?.tasks?.find(task => task.task_id === assignment.task_id);
      const allowedPaths = Array.isArray(assignment.allowed_paths) ? assignment.allowed_paths : reviewedTask?.allowed_paths || [];
      item.append(el('h4', '#' + assignment.task_id + ' · ' + (task?.title || assignment.title || 'Task')),
        el('p', executionLabel(assignment.status), 'nd-assignment-state'));
      const facts = el('dl', undefined, 'nd-run-facts');
      for (const [label, value] of [['Worker', assignment.worker_id], ['Agent', [assignment.provider, assignment.model].filter(Boolean).join(' · ')],
        ['Attempt', assignment.attempt], ['Claim', assignment.claim_id], ['Checked receipt', assignment.receipt_id]]) {
        if (value != null && value !== '') facts.append(el('dt', label), el('dd', value));
      }
      item.append(facts);
      if (Array.isArray(assignment.blocked_by) && assignment.blocked_by.length) item.append(el('p', 'Waiting for: ' + assignment.blocked_by.map(value => { const dependency = mission?.tasks?.find(task => String(task.id) === String(value)); return typeof value === 'object' ? JSON.stringify(value) : '#' + value + (dependency ? ' ' + dependency.title : ''); }).join(', ') + (assignment.blocked_by_count > assignment.blocked_by.length ? ` · ${assignment.blocked_by_count} blockers total; inspect the reviewed dependency plan.` : ''), 'nd-assignment-blocker'));
      if (assignment.error) item.append(el('p', typeof assignment.error === 'string' ? assignment.error : JSON.stringify(assignment.error), 'nd-mission-error'));
      if (Array.isArray(allowedPaths) && allowedPaths.length) {
        const details = el('details'); details.dataset.runDetail = 'paths-' + assignment.task_id;
        details.append(el('summary', assignment.claim_id ? 'Claimed file scope' : 'Reviewed file scope'), el('pre', allowedPaths.join('\n'), 'nd-run-json')); item.append(details);
      }
      grid.append(item);
    }
    if (!grid.children.length) section.append(el('p', 'No task assignments recorded yet.', 'nd-muted'));
    else section.append(grid);
    for (const captain of Array.isArray(coordination.captains) ? coordination.captains : []) {
      const details = el('details', undefined, 'nd-captain-assessment'); details.dataset.runDetail = 'captain-' + captain.id;
      details.append(el('summary', 'Captain ' + captain.id + ' · ' + (captain.status === 'accepted' ? 'assessment checked' : executionLabel(captain.status))),
        el('p', 'Read-only advisory assessment. Captains do not grant checked completion.', 'nd-muted'));
      details.append(el('p', 'Assigned tasks: ' + (captain.task_ids || []).map(id => '#' + id).join(', ')));
      if (captain.provider || captain.model) details.append(el('p', [captain.provider, captain.model].filter(Boolean).join(' · ')));
      if (captain.assessment) details.append(el('pre', typeof captain.assessment === 'string' ? captain.assessment : JSON.stringify(captain.assessment, null, 2), 'nd-run-json'));
      else details.append(el('p', 'No assessment recorded yet.', 'nd-muted'));
      section.append(details);
    }
    runPane.append(section);
  }

  function renderRuns() {
    if (!mission) { runPane.replaceChildren(); return; }
    if (runState && runState.mission_id !== mission.id) { runState = null; runs = []; runSignature = ''; }
    if (!runsVisible) {
      runPane.replaceChildren(button('View mission runs', () => { runsVisible = true; runSignature = ''; load(false); })); return;
    }
    // A polling refresh must never discard a permission/recovery draft or keyboard focus.
    const signature = JSON.stringify([mission.id, runs, runState, runError]);
    if (signature === runSignature) return;
    runSignature = signature;
    const previousFocus = runPane.contains(document.activeElement) ? document.activeElement?.dataset?.runControl : null;
    const expanded = new Set([...runPane.querySelectorAll('details[open]')].map(node => node.dataset.runDetail || node.querySelector('summary')?.textContent));
    runPane.replaceChildren(el('h3', 'Mission execution'));
    if (runError) { const warning = el('p', 'Showing the last observed run. ' + runError, 'nd-mission-error'); warning.setAttribute('role', 'alert'); runPane.append(warning); }
    if (!runs.length && !runState) { runPane.append(el('p', 'No runs for this mission. Review launch to choose an agent and check the plan.', 'nd-muted')); controls(); return; }
    const runPicker = selectField(runPane, 'Saved run', runs.map(run => [run.run_id, `${Number.isFinite(run.created_at) ? new Date(run.created_at * 1000).toLocaleString() : run.run_id.slice(0, 8)} · ${String(run.status).replaceAll('_', ' ')}`]), runState?.run_id);
    runPicker.dataset.runControl = 'picker';
    runPicker.onchange = async () => {
      if (busy || loading) return;
      await runCall('run_status', {mission_id: mission.id, run_id: runPicker.value}, null, data => { runState = runValue(data); renderRuns(); });
    };
    const run = runState;
    if (!run) return;
    const pausing = run.status === 'pausing' || (run.status === 'running' && run.pending_command?.action === 'pause');
    const stopping = run.status === 'stopping' || (['starting', 'running', 'paused', 'pausing'].includes(run.status) && run.pending_command?.action === 'stop');
    const status = stopping ? 'Stopping — waiting for the mission worker' : pausing ? 'Pausing — waiting for a safe boundary' : String(run.status || 'State unreported').replaceAll('_', ' ');
    const state = el('p', status, 'nd-run-status'); state.setAttribute('role', 'status'); runPane.append(state);
    const facts = el('dl', undefined, 'nd-run-facts');
    const options = run.options || {}, limits = options.limits || options;
    for (const [name, value] of [
      ['Original project', run.origin_workspace || run.workspace || scope().workspace],
      ['Isolated working copy', run.execution_workspace || run.isolated_workspace || 'Not reported'],
      ['Agent', [options.provider, options.model].filter(Boolean).join(' · ') || 'Not reported'],
      ['Profile / effort', [options.profile, options.effort].filter(Boolean).join(' / ') || 'Provider default'],
      ['Permission mode', options.mode || 'Not reported'],
      ['Execution style', options.strategy === 'swarm' ? 'Swarm' : 'Sequence'],
      ['Limits', limits.max_dispatches ? `${limits.max_dispatches} dispatches · ${limits.max_wall_seconds} seconds · ${options.concurrency || 1} worker` : 'Not reported'],
      ['Progress', run.summary || run.message || run.reason || 'See observed events below'],
    ]) facts.append(el('dt', name), el('dd', value));
    runPane.append(facts);
    if (run.error) runPane.append(el('p', typeof run.error === 'string' ? run.error : JSON.stringify(run.error), 'nd-mission-error'));
    const actions = el('div', undefined, 'nd-mission-actions');
    const live = ['starting', 'running', 'waiting_permission', 'pausing'].includes(run.status);
    const capable = (name, fallback) => !stopping && (name !== 'pause' || !pausing) && (typeof run.capabilities?.[name] === 'boolean' ? run.capabilities[name] : fallback);
    actions.append(runButton('Pause mission', () => controlRun('run_pause'), capable('pause', ['starting', 'running', 'waiting_permission'].includes(run.status))),
      runButton('Stop mission', () => controlRun('run_stop'), capable('stop', live || run.status === 'paused')),
      runButton('Review recovery', recoveryEditor, ['paused', 'interrupted', 'failed', 'stopped', 'needs_review', 'needs_attention', 'blocked', 'unfinished'].includes(run.status)),
      runButton('Review changes', reviewChanges, capable('review', !live)));
    [...actions.children].forEach((b, index) => { b.dataset.runControl = 'action-' + index; });
    runPane.append(actions, el('p', 'Pause waits for a safe boundary. Stop affects this mission only. Chat remains separate.', 'nd-muted'));
    for (const permission of run.permissions || []) {
      if (permission.status && permission.status !== 'pending') continue;
      const box = el('section', undefined, 'nd-run-permission');
      box.append(el('h4', 'Permission requested'), el('p', permission.description || permission.reason || permission.tool || 'Review the exact requested action.'));
      showJSON('Requested action', permission, box, true);
      const id = permission.permission_id || permission.id;
      const reviewPermission = runButton('Review permission', () => permissionEditor(permission), !!id); reviewPermission.dataset.runControl = 'permission-' + id; box.append(reviewPermission); runPane.append(box);
    }
    renderCoordination(run); updateExecutionBadges();
    if (run.capabilities) showJSON('Execution capabilities', run.capabilities, runPane);
    const events = el('details'); events.dataset.runDetail = 'events'; events.append(el('summary', 'Observed events · ' + (run.events || []).length));
    const log = el('ol', undefined, 'nd-run-events');
    for (const event of (run.events || []).slice(-100)) log.append(el('li', typeof event === 'string' ? event : JSON.stringify(event)));
    if (!log.children.length) events.append(el('p', 'No events recorded yet.', 'nd-muted'));
    else events.append(log);
    runPane.append(events); controls();
    for (const node of runPane.querySelectorAll('details')) if (expanded.has(node.dataset.runDetail || node.querySelector('summary')?.textContent)) node.open = true;
    if (previousFocus) [...runPane.querySelectorAll('[data-run-control]')].find(node => node.dataset.runControl === previousFocus)?.focus({preventScroll: true});
  }
  function controlRun(action) {
    if (!runState || !mission) return;
    runCall(action, runPayload({run_id: runState.run_id}), null, data => {
      runState = runValue(data); runSignature = ''; renderRuns(); message('Mission state updated.');
    });
  }
  function launchEditor() {
    if (!mission?.tasks?.length) { error('Add at least one task before reviewing a launch.'); return; }
    const form = openEditor('Review mission launch'); if (!form) return;
    const target = {id: mission.id, revision: mission.revision};
    const draftKey = identity + ':' + mission.id;
    const saved = launchDrafts.get(draftKey) || {};
    const session = window.DREAM_SESSION || {};
    form.append(el('p', 'Run in an isolated copy of this project. Review executable checks and commands before starting. Your original project changes only after reviewed integration.', 'nd-muted'));
    const provider = selectField(form, 'Mission provider', [['', 'Choose provider'], ['anthropic', 'Claude'], ['codex', 'Codex'], ['grok', 'Grok'], ['gemini', 'Gemini'], ['copilot', 'Copilot']], saved.provider ?? session.provider);
    provider.required = true;
    const model = field(form, 'Mission model', saved.model ?? session.model); model.required = true;
    form.append(el('p', 'Use a model available to the selected provider through your configured sign-in.', 'nd-muted'));
    const profile = selectField(form, 'Mission profile', [['', 'Choose profile'], ['frontier', 'Frontier'], ['balanced', 'Balanced'], ['lean', 'Lean']], saved.profile ?? session.profile ?? ''); profile.required = true;
    const effort = selectField(form, 'Reasoning effort', [[saved.effort ?? session.reasoning_effort ?? '', 'Saved effort']], saved.effort ?? session.reasoning_effort ?? '');
    const missionCatalog=window.DreamModelCatalog.bind({model,effort,provider:()=>provider.value,host:form,scope:scopeKey});
    missionCatalog.load();provider.addEventListener('change',()=>missionCatalog.load());

    const mode = field(form, 'Permission mode', 'accept-edits'); mode.readOnly = true;
    const dispatches = numberField(form, 'Maximum dispatches', saved.max_dispatches ?? 64, 1, 512);
    const seconds = numberField(form, 'Maximum duration (seconds)', saved.max_wall_seconds ?? 3600, 1, 86400);
    const strategy = selectField(form, 'Execution style', [['sequence', 'Sequence — one task at a time'], ['swarm', 'Swarm — coordinate independent tasks']], saved.strategy || 'sequence');
    const swarmSettings = el('fieldset', undefined, 'nd-swarm-settings'); swarmSettings.append(el('legend', 'Swarm limits'));
    const concurrency = numberField(swarmSettings, 'Maximum simultaneous workers', saved.concurrency ?? 2, 1, 32);
    const providerLimit = numberField(swarmSettings, 'Maximum workers per provider', saved.per_provider_limit ?? saved.concurrency ?? 2, 1, 32);
    let providerLimitEdited = saved.per_provider_limit != null;
    providerLimit.addEventListener('input', () => { providerLimitEdited = true; });
    concurrency.addEventListener('input', () => { if (!providerLimitEdited) providerLimit.value = concurrency.value; });
    swarmSettings.append(el('p', 'All workers share the mission dispatch budget and deadline. Dependencies and file ownership can reduce parallel work.', 'nd-muted'));
    form.append(swarmSettings);
    const executionHint = el('p', '', 'nd-muted'); form.append(executionHint);
    const swarmOnly = [];
    function workerFields(container, prefix, prior = {}) {
      const workerProvider = selectField(container, prefix + ' provider', [['', 'Inherit mission provider'], ['anthropic', 'Claude'], ['codex', 'Codex'], ['grok', 'Grok'], ['gemini', 'Gemini'], ['copilot', 'Copilot']], prior.provider || '');
      const workerModel = field(container, prefix + ' model', prior.model || ''); workerModel.placeholder = 'Inherit mission model';
      workerModel.setAttribute('aria-label', prefix + ' model');   // DREAM-644: not yet on the page, so it has no label for the picker to read
      const workerProfile = selectField(container, prefix + ' profile', [['', 'Inherit mission profile'], ['frontier', 'Frontier'], ['balanced', 'Balanced'], ['lean', 'Lean']], prior.profile || '');
      const workerEffort = selectField(container, prefix + ' effort', [[prior.effort || '', 'Saved effort']], prior.effort || '');
      const catalog=window.DreamModelCatalog.bind({model:workerModel,effort:workerEffort,provider:()=>workerProvider.value||provider.value,host:container,scope:scopeKey,defaultLabel:'Inherit mission model',defaultEffortLabel:'Inherit mission effort',inheritModel:true,effectiveModel:()=>workerModel.value.trim()||model.value.trim(),inheritedEffort:()=>effort.value});
      catalog.load();
      workerProvider.addEventListener('change',()=>catalog.load());provider.addEventListener('change',()=>catalog.load());model.addEventListener('change',()=>catalog.sync());effort.addEventListener('change',()=>catalog.sync());
      return () => Object.fromEntries([['provider', workerProvider.value], ['model', workerModel.value.trim()], ['profile', workerProfile.value], ['effort', workerEffort.value]].filter(([, value]) => value));
    }

    const taskForms = [];
    function addPredicate(container, value = {}) {
      const row = el('div', undefined, 'nd-run-check');
      const path = field(row, 'File path', value.path || ''); path.placeholder = 'Relative to the isolated project'; path.required = true;
      const known = ['min_bytes', 'sha256', 'text', 'lines', 'nonempty_lines'];
      const kind = known.find(name => Object.hasOwn(value, name)) || 'min_bytes';
      const predicate = selectField(row, 'Check', [['min_bytes', 'Minimum bytes'], ['text', 'Exact file text'], ['lines', 'Exact line count'], ['nonempty_lines', 'Exact nonempty line count'], ['sha256', 'Exact SHA-256']], kind);
      const expected = field(row, 'Expected value', String(value[kind] ?? '1'), true);
      const predicateRequired = () => { expected.required = predicate.value !== 'text'; };
      predicate.addEventListener('change', predicateRequired); predicateRequired();
      row.append(button('Remove file check', () => { row.remove(); form.dispatchEvent(new Event('input')); })); container.append(row);
      return {row, read: () => ({path: path.value.trim(), [predicate.value]: ['min_bytes', 'lines', 'nonempty_lines'].includes(predicate.value) ? Number(expected.value) : expected.value})};
    }
    function addCommand(container, value = {}) {
      const row = el('div', undefined, 'nd-run-check');
      const executable = field(row, 'Program', value.argv?.[0] || ''); executable.required = true; executable.placeholder = 'For example: python';
      const argumentsInput = field(row, 'Arguments — one per line', (value.argv || []).slice(1).join('\n'), true);
      const timeout = numberField(row, 'Command timeout (seconds)', value.timeout ?? 120, 1, 300);
      row.append(el('p', 'Arguments are passed directly. Shell operators are not expanded.', 'nd-muted'), button('Remove command', () => { row.remove(); form.dispatchEvent(new Event('input')); })); container.append(row);
      return {row, read: () => ({argv: [executable.value.trim(), ...(argumentsInput.value ? argumentsInput.value.split('\n') : [])], timeout: Number(timeout.value)})};
    }
    for (const task of mission.tasks) {
      const group = el('fieldset'); group.append(el('legend', '#' + task.id + ' ' + task.title));
      const includeLabel = el('label', 'Include this task', 'nd-mission-dependency'), include = el('input'); include.type = 'checkbox';
      const prior = (saved.all_tasks || saved.tasks)?.find(t => t.task_id === task.id);
      include.checked = saved.all_tasks ? prior?.included !== false : saved.tasks ? !!prior : task.column !== 'verified'; includeLabel.prepend(include); group.append(includeLabel);
      const allowedPaths = field(group, 'Allowed file paths — one per line', (prior?.allowed_paths || []).join('\n'), true); allowedPaths.required = true; allowedPaths.placeholder = 'Relative paths this task may change';
      const workerBox = el('details'); workerBox.append(el('summary', 'Worker override — optional'));
      workerBox.append(el('p', 'Blank fields inherit the mission selection. The launch review shows the resolved worker for each task.', 'nd-muted'));
      const readWorker = workerFields(workerBox, 'Task worker', prior?.worker); group.append(workerBox); swarmOnly.push(workerBox);
      const checks = el('div'), commands = el('div'), checkRows = [], commandRows = [];
      for (const predicate of prior?.acceptance || []) checkRows.push(addPredicate(checks, predicate));
      for (const command of prior?.commands || []) commandRows.push(addCommand(commands, command));
      group.append(checks, button('Add file check', () => { checkRows.push(addPredicate(checks)); form.dispatchEvent(new Event('input')); }), commands,
        button('Add test command', () => { commandRows.push(addCommand(commands)); form.dispatchEvent(new Event('input')); }));
      group.append(el('p', 'Add at least one file check, plus any test commands. Planning success criteria are not proof of completion.', 'nd-muted')); form.append(group);
      const setIncluded = () => { group.querySelectorAll('input,textarea,select,button').forEach(input => { if (input !== include) input.disabled = !include.checked || (workerBox.contains(input) && strategy.value !== 'swarm'); }); };
      include.addEventListener('change', setIncluded); setIncluded();
      taskForms.push({include, setIncluded, read: () => ({task_id: task.id, ...(Object.keys(readWorker()).length ? {worker: readWorker()} : {}), allowed_paths: allowedPaths.value.split('\n').map(path => path.trim()).filter(Boolean), acceptance: checkRows.filter(c => c.row.isConnected).map(c => c.read()), commands: commandRows.filter(c => c.row.isConnected).map(c => c.read())})});
    }
    const captainSection = el('fieldset', undefined, 'nd-swarm-captains'); captainSection.append(el('legend', 'Team captains — optional'));
    captainSection.append(el('p', 'A captain assesses its assigned tasks without editing files. Choose at most four captains and one captain per task. Captains cannot create nested teams.', 'nd-muted'));
    const captainRows = [];
    function addCaptain(prior = {}) {
      if (captainRows.filter(item => item.row.isConnected).length >= 4) { error('A swarm supports at most four team captains.'); return; }
      const row = el('fieldset', undefined, 'nd-run-check'); row.append(el('legend', 'Team captain'));
      const id = field(row, 'Captain ID', prior.id || ''); id.required = true; id.maxLength = 48; id.pattern = '[A-Za-z0-9][A-Za-z0-9_-]*';
      const readWorker = workerFields(row, 'Captain', prior);
      const assigned = el('fieldset'); assigned.append(el('legend', 'Captain tasks')); const memberships = [];
      for (const task of mission.tasks) {
        const label = el('label', undefined, 'nd-mission-dependency'), check = el('input'); check.type = 'checkbox'; check.value = String(task.id); check.checked = (prior.task_ids || []).includes(task.id);
        label.append(check, document.createTextNode('#' + task.id + ' ' + task.title)); assigned.append(label); memberships.push(check);
      }
      row.append(assigned, button('Remove captain', () => { row.remove(); updateCaptains(); form.dispatchEvent(new Event('input')); }));
      row.addEventListener('change', updateCaptains); captainSection.append(row);
      captainRows.push({row, memberships, read: () => ({id: id.value.trim(), task_ids: memberships.filter(check => check.checked).map(check => Number(check.value)), ...readWorker()})});
      updateCaptains();
    }
    const addCaptainButton = button('Add team captain', () => { addCaptain(); syncStrategy(); form.dispatchEvent(new Event('input')); });
    captainSection.append(addCaptainButton); form.append(captainSection); swarmOnly.push(captainSection);
    function updateCaptains() {
      const rows = captainRows.filter(item => item.row.isConnected);
      addCaptainButton.disabled = rows.length >= 4 || strategy.value !== 'swarm';
      for (const row of rows) for (const check of row.memberships) {
        check.disabled = strategy.value !== 'swarm' || rows.some(other => other !== row && other.memberships.some(peer => peer.checked && peer.value === check.value));
      }
    }
    for (const captain of saved.captains || []) addCaptain(captain);
    function syncStrategy() {
      const swarm = strategy.value === 'swarm'; swarmSettings.hidden = !swarm;
      concurrency.disabled = providerLimit.disabled = !swarm;
      for (const box of swarmOnly) { box.hidden = !swarm; box.querySelectorAll('input,textarea,select,button').forEach(input => { input.disabled = !swarm; }); }
      taskForms.forEach(task => task.setIncluded()); updateCaptains();
      executionHint.textContent = swarm ? 'Workers use separate task copies. Claimed files and dependencies are enforced by the mission host.' : 'One worker runs at a time. Commands require explicit permission.';
    }
    strategy.addEventListener('change', syncStrategy); syncStrategy();
    const read = () => ({provider: provider.value, model: model.value.trim(), profile: profile.value.trim(), effort: effort.value.trim()||null, max_dispatches: Number(dispatches.value), max_wall_seconds: Number(seconds.value), strategy: strategy.value, concurrency: Number(concurrency.value), per_provider_limit: Number(providerLimit.value), captains: captainRows.filter(item => item.row.isConnected).map(item => item.read()), all_tasks: taskForms.map(task => ({...task.read(), included: task.include.checked})), tasks: taskForms.filter(t => t.include.checked).map(t => t.read())});
    const budgetHint = el('p', '', 'nd-muted'); dispatches.parentElement.after(budgetHint);
    const updateBudget = () => {
      const count = taskForms.filter(task => task.include.checked).length, captains = captainRows.filter(item => item.row.isConnected).length;
      budgetHint.hidden = strategy.value !== 'swarm';
      budgetHint.textContent = `These selections need at least ${count * 4 + captains * 2} dispatches: four per task, plus two per captain. The server checks the exact plan before launch.`;
    };
    form.addEventListener('input', () => { launchDrafts.set(draftKey, read()); updateBudget(); }); updateBudget();
    finishForm(form, 'Review launch', () => {
      if(!missionCatalog.valid())return;
      const draft = read(); launchDrafts.set(draftKey, draft);
      if (!draft.tasks.length || draft.tasks.some(t => !t.acceptance.length || !t.allowed_paths.length)) { error('Select at least one task and add allowed file paths and a file check to every selected task.'); return; }
      const {tasks, all_tasks: _draftTasks, ...options} = draft;
      options.captains = options.captains.map(captain => ({...captain, task_ids: [...captain.task_ids]}));
      if (draft.strategy === 'swarm') {
        const selectedIds = new Set(tasks.map(task => task.task_id)), ownedIds = new Set(), captainIds = new Set();
        for (const captain of options.captains) {
          if (!captain.id || captainIds.has(captain.id) || !captain.task_ids.length || captain.task_ids.some(id => !selectedIds.has(id) || ownedIds.has(id))) { error('Each captain needs a unique ID and at least one included task. A task can belong to only one captain.'); return; }
          captainIds.add(captain.id); captain.task_ids.forEach(id => ownedIds.add(id));
          for (const key of ['provider', 'model', 'profile', 'effort']) captain[key] ||= options[key];
        }
      } else {
        options.concurrency = 1; options.per_provider_limit = 1; options.captains = [];
        tasks.forEach(task => { delete task.worker; });
      }
      runCall('run_preview', runPayload({tasks, options: {...options, mode: 'accept-edits'}}, target), form, data => launchReview(data, target, draftKey));
    });
    provider.focus();
  }
  function launchReview(preview, target, draftKey) {
    // The preview is immutable. Going back retains the local draft; any edit needs a fresh preview.
    const form = el('form'); form.setAttribute('aria-label', 'Confirm mission launch');
    const startRequestId = crypto.randomUUID();
    inspector.replaceChildren(el('h3', 'Confirm mission launch'), form);
    form.append(el('p', 'Nothing has started. Confirm this exact plan to start a separate mission worker.', 'nd-muted'));
    showJSON('Agent and limits', preview.options, form, true);
    if (preview.minimum_dispatches != null) form.append(el('p', 'Minimum required dispatches: ' + preview.minimum_dispatches, 'nd-muted'));
    showJSON('Tasks and executable checks', preview.tasks, form, true);
    showJSON('Original project snapshot', preview.source || preview.source_summary, form, true);
    const label = el('label', undefined, 'nd-mission-dependency'), check = el('input'); check.type = 'checkbox'; check.required = true;
    label.append(check, document.createTextNode('I reviewed the model, limits, file checks and command arguments.')); form.append(label);
    const actions = el('div', undefined, 'nd-mission-actions');
    const start = el('button', 'Start mission', 'nd-pill'); start.type = 'submit';
    actions.append(start, button('Back to launch settings', () => { closeEditor(); launchEditor(); })); form.append(actions);
    form.onsubmit = e => {
      e.preventDefault(); if (!check.checked) return;
      runCall('run_start', runPayload({preview_id: preview.preview_id, plan_sha256: preview.plan_sha256, request_id: startRequestId}, target), form, data => {
        runState = runValue(data); runsVisible = true; runs = [runState]; launchDrafts.delete(draftKey);
        closeEditor(); runSignature = ''; renderRuns(); message('Mission started in its isolated copy.');
      });
    };
    check.focus();
  }
  function permissionEditor(permission) {
    const form = openEditor('Review mission permission'); if (!form) return;
    const runId = runState.run_id;
    showJSON('Exact requested action', permission, form, true);
    form.append(el('p', 'This decision applies only to this request in this mission.', 'nd-muted'));
    const actions = el('div', undefined, 'nd-mission-actions');
    for (const [label, decision] of [['Allow once', 'allow'], ['Deny', 'deny']]) actions.append(button(label, () => {
      runCall('run_permission', runPayload({run_id: runId, permission_id: permission.permission_id || permission.id, decision}), form, data => { runState = runValue(data); closeEditor(); runSignature = ''; renderRuns(); });
    }));
    actions.append(button('Cancel', closeEditor)); form.append(actions);
  }
  function recoveryEditor() {
    const form = openEditor('Review mission recovery'); if (!form) return;
    const run = runState;
    showJSON('Recorded work and recovery requirements', {status: run.status, recovery: run.recovery || run.recovery_requirements, events: run.events, error: run.error}, form, true);
    form.append(el('p', 'Review uncertain actions and check results before resuming. Nothing is replayed automatically.', 'nd-muted'));
    if (run.capabilities?.resume !== true) form.append(el('p', run.recovery?.reason || run.reason || 'This run cannot safely resume yet. Review the recorded state; use Stop mission to leave its work unfinished when available.', 'nd-mission-error'));
    const notes = field(form, 'Recovery notes', '', true); notes.required = run.status !== 'paused'; notes.maxLength = 8192;
    const reconciliation = kind => {
      const group = el('fieldset'); group.append(el('legend', 'Reconciled ' + kind + 's'));
      const rows = [], records = run.recovery?.[kind + 's'] || [];
      if (!records.length) group.append(el('p', run.recovery?.available ? 'No saved ' + kind + ' records to review.' : 'Saved ' + kind + ' IDs are unavailable.', 'nd-muted'));
      const add = button('Add ' + kind + ' review', () => {
        const row = el('div', undefined, 'nd-run-check');
        const id = selectField(row, 'Saved ' + kind + ' ID', [['', 'Choose a saved ' + kind], ...records.map(record => [record.id, record.id + (record.tool || record.check_name ? ' · ' + (record.tool || record.check_name) : '')])]); id.required = true;
        const note = field(row, kind === 'action' ? 'Observed action effects' : 'Observed check result', '', true); note.required = true; note.maxLength = 4096;
        row.append(button('Remove review', () => row.remove())); group.append(row); rows.push({row, id, note}); id.focus();
      }); add.disabled = !records.length; group.append(add); form.append(group);
      return () => {
        const result = {};
        for (const entry of rows.filter(item => item.row.isConnected)) {
          const id = entry.id.value.trim();
          if (!id || !entry.note.value.trim() || Object.hasOwn(result, id)) throw Error('Use each exact saved ' + kind + ' ID once and record its observed result.');
          Object.defineProperty(result, id, {value: entry.note.value.trim(), enumerable: true});
        }
        return result;
      };
    };
    const actions = reconciliation('action'), checks = reconciliation('check');
    const label = el('label', undefined, 'nd-mission-dependency'), reviewed = el('input'); reviewed.type = 'checkbox'; reviewed.required = true;
    label.append(reviewed, document.createTextNode('I reviewed the recorded actions and their possible effects.')); form.append(label);
    finishForm(form, 'Resume mission', () => {
      if (!reviewed.checked) return;
      try {
        runCall('run_resume', runPayload({run_id: run.run_id, note: notes.value, reconciled_actions: actions(), reconciled_checks: checks()}), form, data => { runState = runValue(data); closeEditor(); runSignature = ''; renderRuns(); });
      } catch (e) { error(e.message); }
    });
    form.querySelector('button[type="submit"]').disabled = run.capabilities?.resume !== true || (run.status !== 'paused' && run.recovery?.available === false);
    if (run.capabilities?.abandon === true) {
      const box = el('fieldset'); box.append(el('legend', 'Leave this work unfinished'));
      box.append(el('p', 'This records your decision and preserves the run evidence. It does not stop an unconfirmed process or undo its effects.', 'nd-muted'));
      const label = el('label', undefined, 'nd-mission-dependency'), acknowledge = el('input'); acknowledge.type = 'checkbox';
      label.append(acknowledge, document.createTextNode('I understand that an unconfirmed process may still be running.')); box.append(label);
      box.append(button('Leave unfinished', () => {
        if (!acknowledge.checked || !notes.value.trim()) { error('Add recovery notes and acknowledge the unconfirmed process before leaving this work unfinished.'); return; }
        runCall('run_abandon', runPayload({run_id: run.run_id, note: notes.value, acknowledge_runtime_uncertainty: true}), form, data => {
          runState = runValue(data); closeEditor(); runSignature = ''; renderRuns();
          message('Work recorded as unfinished. No unconfirmed process was stopped.');
        });
      })); form.append(box);
    }
  }
  function reviewChanges() {
    if (!runState) return;
    runCall('run_review', {mission_id: mission.id, run_id: runState.run_id}, null, data => {
      // Release the request lock before creating its editor, which owns subsequent mutations.
      busy = false;
      const form = openEditor('Review isolated changes'); if (!form) return;
      const runId = runState.run_id, review = data.review;
      if (!review) { form.append(el('p', 'No review was returned. Refresh the run before trying again.', 'nd-mission-error'), button('Close', closeEditor)); return; }
      form.append(el('p', 'Review these changes before applying them to the original project. Integration checks that the original files still match the reviewed snapshot.', 'nd-muted'));
      const changes = review.changes || [];
      if (!changes.length) form.append(el('p', 'No changed files.'));
      for (const change of changes) {
        const details = el('details'); details.open = true; details.append(el('summary', change.path));
        if (typeof change.diff === 'string') details.append(el('pre', change.diff, 'nd-run-json'));
        else details.append(el('p', change.binary ? 'Binary file: review its hash and size before applying.' : 'Content diff is unavailable. Review the isolated file before applying.', 'nd-muted'));
        showJSON('File evidence', change, details); form.append(details);
      }
      const label = el('label', undefined, 'nd-mission-dependency'), check = el('input'); check.type = 'checkbox'; check.required = true;
      label.append(check, document.createTextNode('Apply these reviewed changes to the original project.')); form.append(label);
      finishForm(form, 'Integrate reviewed changes', () => {
        if (!check.checked) return;
        runCall('run_integrate', runPayload({run_id: runId, review_sha256: review.review_sha256}), form, result => { runState = runValue(result); closeEditor(); runSignature = ''; renderRuns(); message('Reviewed changes integrated.'); });
      });
      form.querySelector('button[type="submit"]').disabled = !changes.length || data.run?.capabilities?.integrate === false;
    });
  }

  picker.onchange = () => { selected = picker.value; mission = null; runs = []; runState = null; runSignature = ''; load(false); };
  function mount() {
    if (!panel.isConnected) { const main = page.querySelector('.nd-main'); if (main) main.after(panel); }
    syncVisibility();
  }
  new MutationObserver(syncVisibility).observe(panel, {attributes: true, attributeFilter: ['hidden']});
  new MutationObserver(syncVisibility).observe(page, {attributes: true, attributeFilter: ['hidden']});
  const footer = document.querySelector('footer');
  if (footer) new MutationObserver(syncVisibility).observe(footer, {attributes: true, attributeFilter: ['inert']});
  document.addEventListener('visibilitychange', syncVisibility);
  window.addEventListener('dream:session', syncVisibility);
  window.addEventListener('dream:view', syncVisibility);
  window.addEventListener('pagehide', invalidate);
  window.DreamNested?.subscribe(mount);
  mount();
})();
