/* Live evaluations. Opening this view only reads evidence; every run needs a reviewed start. */
(() => {
  'use strict';
  if (!COMPANION) return;
  const page = document.getElementById('dream-nested-page');
  if (!page) return;
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = String(text ?? '');
    if (cls) node.className = cls;
    return node;
  };
  const button = (text, action) => { const b = el('button', text, 'nd-pill'); b.type = 'button'; b.onclick = action; return b; };
  const field = (label, control) => { control.setAttribute('aria-label',label); const n = el('label', undefined, 'nd-eval-field'); n.append(el('span', label), control); return n; };
  const option = (value, text) => { const n = el('option', text); n.value = value; return n; };
  const kindName = kind => ({software_check: 'Software check', software: 'Software check', agent_evaluation: 'Agent evaluation', agent: 'Agent evaluation', improvement_experiment: 'Improvement experiment', optimization: 'Optimization', action_comparison: 'Tool action comparison', training: 'Training'}[kind] || kind || 'Unreported kind');
  const software = kind => ['software', 'software_check'].includes(kind);
  const display = value => value === null || value === undefined ? 'Not reported' : String(value);
  const panel = el('section', undefined, 'nd-wf nd-evaluations');
  panel.id = 'nd-evaluations'; panel.hidden = true; panel.setAttribute('role', 'tabpanel'); panel.setAttribute('aria-labelledby', 'nd-tab-evaluations');
  panel.append(el('h2', 'Evaluations'), el('p', 'Run repeatable tasks, watch their progress and inspect the evidence behind each result.', 'nd-eval-muted'));
  const notice = el('p', '', 'nd-eval-notice'); notice.setAttribute('role', 'status');
  const error = el('p', '', 'nd-eval-error'); error.setAttribute('role', 'alert'); error.hidden = true;
  const form = el('form'); form.setAttribute('aria-label', 'Configure evaluation');
  const suites = el('select'); suites.id = 'nd-eval-suite';
  const description = el('p', '', 'nd-eval-muted');
  const available = el('p', '', 'nd-eval-muted');
  const source = el('input'); source.type = 'text'; source.placeholder = 'runs/training-metrics.jsonl';
  const sourceField = field('Training metrics file (relative to workspace)', source); sourceField.hidden = true;
  const modelFields = el('fieldset'); modelFields.append(el('legend', 'Agent for this evaluation'));
  const modelGrid = el('div', undefined, 'nd-eval-fields');
  const provider = el('select');
  provider.append(option('', 'Choose a provider'));
  for (const name of ['machx', 'codex', 'anthropic', 'gemini', 'grok', 'antigravity', 'copilot']) provider.append(option(name, {machx:'Local / Mach-X',codex:'Codex',anthropic:'Claude',gemini:'Gemini',grok:'Grok',antigravity:'Antigravity',copilot:'Copilot'}[name]));
  const model = el('input'); model.type = 'text'; model.maxLength = 200;
  const profile = el('select'); for (const name of ['lean','balanced','frontier']) profile.append(option(name,name)); profile.value = 'frontier';
  const effort = el('select'); effort.append(option('', 'Provider default'));
  const endpoint = el('input'); endpoint.type = 'url'; endpoint.placeholder = 'http://127.0.0.1:11435/v1';
  const endpointField = field('Local endpoint', endpoint); endpointField.hidden = true;
  const modelNotice = el('p', '', 'nd-eval-muted'); modelNotice.setAttribute('role', 'status');
  const useCurrent = button('Use current model', () => { copyCurrentModel(); clearPreview(); });
  modelGrid.append(field('Provider', provider), field('Model', model), field('Profile', profile), field('Reasoning effort', effort)); modelFields.append(modelGrid, endpointField, useCurrent, modelNotice, el('p', 'Selection does not load a model. Local evaluations require an already running server and its explicit numeric loopback endpoint.', 'nd-eval-muted'));
  const limits = el('fieldset'); limits.append(el('legend', 'Run limits'));
  const limitGrid = el('div', undefined, 'nd-eval-fields');
  const dispatches = el('input'); dispatches.type = 'number'; dispatches.min = '1'; dispatches.max = '32'; dispatches.value = '8';
  const timeout = el('input'); timeout.type = 'number'; timeout.min = '1'; timeout.max = '900'; timeout.value = '180';
  const requestLimitField = field('Managed dispatches per case', dispatches);
  limitGrid.append(requestLimitField, field('Seconds per case', timeout)); limits.append(limitGrid);
  const experimentFields = el('fieldset'); experimentFields.hidden = true; experimentFields.append(el('legend', 'Improvement experiment'));
  const experimentGrid = el('div', undefined, 'nd-eval-fields');
  const candidates = el('select'); for (const n of [1,2]) candidates.append(option(n, n)); candidates.value = '2';
  const repetitions = el('select'); for (const n of [1,2,3]) repetitions.append(option(n,n));
  const compose = el('input'); compose.type = 'checkbox'; compose.checked = true;
  experimentGrid.append(field('Candidate bundles', candidates), field('Repetitions per task', repetitions));
  const composeLabel = field('Try a composed candidate', compose); composeLabel.classList.add('nd-eval-check');
  experimentFields.append(experimentGrid, composeLabel, el('p', 'Test the current guidance, propose changes, and check candidates on separate development and held-out tasks. The current guidance can win. Nothing is adopted automatically.', 'nd-eval-muted'));
  const actionFields = el('fieldset'); actionFields.hidden = true; actionFields.append(el('legend', 'Auto versus Required actions'));
  const actionGrid = el('div', undefined, 'nd-eval-fields');
  const actionRepetitions = el('select'); for (const n of [1,2,3]) actionRepetitions.append(option(n,n));
  const discovery = el('select'); discovery.append(option('descriptions', 'Compact descriptions'), option('default', 'Full tool schemas'));
  actionGrid.append(field('Paired repetitions', actionRepetitions), field('Tool discovery', discovery));
  actionFields.append(actionGrid, el('p', 'Both arms receive identical prompts, fixture tools and limits. Only tool choice changes: Auto allows text; Required actions uses tools, including Ask for clarification and Finish for an answer. Three task families check artifact work, clarification and direct answers. Repetitions run both arms; no mode is adopted automatically.', 'nd-eval-muted'));
  const previewButton = button('Preview evaluation', () => form.requestSubmit());
  const review = el('section', undefined, 'nd-eval-review'); review.hidden = true; review.setAttribute('aria-label', 'Reviewed evaluation');
  const planText = el('p'); const planDetails = el('details'); planDetails.append(el('summary', 'Cases, settings and limits'));
  const planJSON = el('pre', '', 'nd-eval-json'); planDetails.append(planJSON);
  const startButton = button('Start evaluation', () => start()); review.append(el('h3', 'Ready to start'), planText, planDetails, startButton);
  form.append(field('Evaluation suite', suites), description, sourceField, modelFields, limits, experimentFields, actionFields, previewButton, review);
  const training = el('p', 'Evaluations measure behavior. A training monitor can read metrics from an existing job; it does not launch training or change model weights. Improvement experiments test text guidance with fixed checks; adoption is a separate reviewed action.', 'nd-eval-muted');
  const setup = el('details', undefined, 'nd-eval-setup'); setup.open = true; setup.append(el('summary', 'New evaluation'), form, available);
  panel.append(notice, error, setup, training);
  const saved = el('section', undefined, 'nd-eval-section');
  const runPicker = el('select'); runPicker.id = 'nd-eval-run';
  const refreshButton = button('Refresh evaluations', () => load(true));
  const runRow = el('div', undefined, 'nd-eval-row'); runRow.append(runPicker, refreshButton);
  const runLabel = el('label', 'Saved runs', 'nd-eval-muted'); runLabel.htmlFor = runPicker.id;
  const empty = el('p', 'No saved evaluations in this workspace. Preview a suite to begin.', 'nd-eval-muted');
  const runView = el('section'); runView.hidden = true; runView.setAttribute('aria-label', 'Selected evaluation');
  const runHeading = el('h3'); const runStatus = el('p'); runStatus.id = 'nd-eval-run-status'; runStatus.setAttribute('role', 'status');
  const runIdentity=el('p','','nd-eval-muted');runIdentity.classList.add('nd-eval-run-identity');
  const runSettings=el('details');runSettings.append(el('summary','Captured run settings'));
  const settingsFacts=el('dl',undefined,'nd-eval-settings-facts');runSettings.append(settingsFacts);
  const latestProgress = el('p', '', 'nd-eval-latest'); latestProgress.setAttribute('role', 'status');
  const actionResults = el('section', undefined, 'nd-eval-action-results'); actionResults.hidden = true; actionResults.setAttribute('aria-label', 'Auto versus Required action results');
  const controlScope = el('p', '', 'nd-eval-muted');
  const progress = el('progress', undefined, 'nd-eval-progress'); progress.setAttribute('aria-label', 'Completed evaluation cases');
  const facts = el('dl', undefined, 'nd-eval-facts');
  const metrics = {};
  for (const title of ['Cases passed', 'Cases failed', 'Elapsed', 'Input tokens', 'Output tokens', 'Cost']) { const cell = el('div'), value = el('dd', 'Not reported'); cell.append(el('dt', title), value); facts.append(cell); metrics[title] = value; }
  const actions = el('div', undefined, 'nd-eval-row');
  const controlButtons = {};
  for (const action of ['pause','resume','stop']) { const b = button(action[0].toUpperCase() + action.slice(1) + ' evaluation', () => control(action)); actions.append(b); controlButtons[action] = b; }
  const caseList = el('ul', undefined, 'nd-eval-cases'); caseList.setAttribute('aria-label', 'Evaluation cases');
  const trace = el('details'); trace.append(el('summary', 'Live trace'));
  const traceList = el('ol', undefined, 'nd-eval-trace'); trace.append(traceList);
  const trainingView = el('section', undefined, 'nd-eval-training'); trainingView.hidden = true;
  trainingView.append(el('h3', 'Reported training metrics'));
  const trainingNotice = el('p', '', 'nd-eval-muted');
  const trainingPlots = el('div', undefined, 'nd-eval-plots');
  const trainingTable = el('div', undefined, 'nd-eval-table-wrap'); trainingView.append(trainingNotice, trainingPlots, trainingTable);
  const experimentView = el('section', undefined, 'nd-eval-experiment'); experimentView.hidden = true; experimentView.setAttribute('aria-label', 'Improvement experiment evidence');
  const experimentStage = el('p'); experimentStage.setAttribute('role','status');
  const experimentEvidence = el('div');
  const adoptionView = el('section',undefined,'nd-eval-review'); adoptionView.setAttribute('aria-label','Guidance adoption');
  const adoptionStatus = el('p'); adoptionStatus.setAttribute('role','status');
  const adoptionScope = el('p','','nd-eval-muted');
  const adoptionCheck = el('input'); adoptionCheck.type='checkbox';
  const adoptionCheckLabel = field('I reviewed the bundle, trial evidence and scope below.',adoptionCheck); adoptionCheckLabel.classList.add('nd-eval-check');
  const adoptionReview = el('div');
  const adoptionRefresh = button('Refresh active guidance',()=>refreshAdoption());
  const adoptButton = button('Adopt reviewed candidate',()=>changeAdoption('adopt'));
  const rollbackButton = button('Restore previous guidance',()=>changeAdoption('rollback'));
  const adoptionActions=el('div',undefined,'nd-eval-row'); adoptionActions.append(adoptionRefresh,adoptButton,rollbackButton);
  adoptionView.append(el('h3','Review guidance for future chats'),adoptionStatus,adoptionScope,adoptionReview,adoptionCheckLabel,adoptionActions);
  experimentView.append(el('h3','Improvement evidence'),experimentStage,experimentEvidence,adoptionView);
  runView.append(runHeading, runIdentity, runStatus, latestProgress, controlScope, runSettings, progress, facts, actions, actionResults, experimentView, trainingView, caseList, trace); saved.append(runLabel, runRow, empty, runView);
  const comparison = el('section', undefined, 'nd-eval-section nd-eval-compare'); comparison.append(el('h3', 'Compare with a baseline'));
  const baseline = el('select'); baseline.id = 'nd-eval-baseline';
  const compareButton = button('Compare runs', () => compare()); const compareRow = el('div', undefined, 'nd-eval-row'); compareRow.append(baseline, compareButton);
  const compareLabel = el('label', 'Baseline run', 'nd-eval-muted'); compareLabel.htmlFor = baseline.id;
  const compareResult = el('div'); compareResult.append(el('p', 'Choose a saved baseline to compare the same cases and suite version.', 'nd-eval-muted'));
  comparison.append(compareLabel, compareRow, compareResult); saved.append(comparison); panel.append(saved);

  let identity = '', generation = 0, timer = 0, visibleBefore = false, switchingBefore = false;
  let busy = false, loading = false, catalog = [], runs = [], selected = '', run = null, preview = null, listSignature = '';
  let modelDirty = false, modelSignature = '';
  let adoption = null, adoptionIdentity = '', adoptionLoading = false, pendingAdoption = null;
  const controllers = new Set();
  const scope = () => ({workspace:window.DREAM_SESSION?.workspace || '', session_id:window.DREAM_SESSION?.session_id || ''});
  const scopeKey = () => JSON.stringify(scope());
  const visible = () => panel.isConnected && !panel.hidden && !page.hidden && !document.hidden;
  const current = (seq, key) => generation === seq && identity === key && scopeKey() === key && !window.DREAM_PROJECT_SWITCHING;
  const showError = text => { error.textContent = text; error.hidden = !text; };
  const suite = () => catalog.find(s => s.id === suites.value);
  function controls() {
    const locked = busy || !scope().workspace || !scope().session_id || !!window.DREAM_PROJECT_SWITCHING;
    for (const n of form.querySelectorAll('input,select,button')) n.disabled = locked;
    previewButton.disabled = locked || loading || !suite()?.available || (!modelFields.hidden && !supportedProvider());
    startButton.disabled = locked || !preview;
    runPicker.disabled = locked || !runs.length;
    refreshButton.disabled = locked || loading;
    baseline.disabled = locked || !runs.some(r => r.id !== selected);
    compareButton.disabled = locked || loading || !selected || !baseline.value;
    for (const action of Object.keys(controlButtons)) {
      controlButtons[action].disabled = locked || run?.capabilities?.[action] !== true;
      controlButtons[action].textContent = action[0].toUpperCase() + action.slice(1) + (run?.kind === 'training' ? ' monitor' : ' evaluation');
    }
    const candidate = eligibleCandidate();
    adoptionRefresh.disabled = locked || adoptionLoading || !run || run.kind !== 'improvement_experiment';
    adoptButton.disabled = locked || adoptionLoading || !adoption || !candidate || (adoption.runtime_compatible!==false && adoption.active?.bundle_sha256===candidate?.bundle_sha256) || !adoptionCheck.checked;
    rollbackButton.disabled = locked || adoptionLoading || !adoption?.can_rollback || !adoptionCheck.checked;
    adoptionCheck.disabled = locked || adoptionLoading || !adoption;
    panel.setAttribute('aria-busy', String(busy || loading));
  }
  function invalidate() { generation++; controllers.forEach(c => c.abort()); controllers.clear(); clearTimeout(timer); loading = busy = adoptionLoading = false; }
  function clearPreview() { preview = null; review.hidden = true; controls(); }
  function supportedProvider() {
    return ['codex','anthropic','gemini','grok','antigravity','copilot'].includes(provider.value) || (suite()?.kind === 'action_comparison' && provider.value === 'machx');
  }
  function updateProvider() {
    if(evaluationCatalog)evaluationCatalog.load();
    endpointField.hidden = modelFields.hidden || provider.value !== 'machx'; endpoint.required = !endpointField.hidden;
    modelNotice.textContent = !modelFields.hidden && !supportedProvider() ? 'This provider is not supported by this suite. Select a supported provider explicitly; no fallback will be used.' : modelDirty ? 'Using your evaluation draft. Session model changes will not overwrite it.' : 'Using the current session model. Edit these settings to evaluate another model.';
    controls();
  }
  let evaluationCatalog;
  function catalogPicker(){if(!evaluationCatalog)evaluationCatalog=window.DreamModelCatalog.bind({model,effort,provider:()=>provider.value,host:modelFields,scope:scopeKey});return evaluationCatalog;}
  function currentModelSignature() { const value=window.DREAM_SESSION || {}; return JSON.stringify([value.provider,value.model,value.profile,value.reasoning_effort]); }
  function copyCurrentModel() {
    const value=window.DREAM_SESSION || {}, name=value.provider || '';
    if(name && ![...provider.options].some(o=>o.value===name)) provider.append(option(name, name+' (unsupported)'));
    provider.value=name; model.value=value.model || '';
    profile.value=value.profile || 'frontier';
    catalogPicker().sync(value.reasoning_effort || '');
    modelDirty=false; modelSignature=currentModelSignature(); updateProvider();
  }
  function updateSuite() {
    clearPreview(); const item = suite();
    description.textContent = item ? `${kindName(item.kind)}. ${item.description || ''}` : 'No evaluation suites are available.';
    available.textContent = item && !item.available ? item.reason || 'This suite is currently unavailable.' : '';
    sourceField.hidden = item?.kind !== 'training'; source.required = !sourceField.hidden;
    modelFields.hidden = !item || !['agent','agent_evaluation','improvement_experiment','action_comparison'].includes(item.kind); limits.hidden = modelFields.hidden;
    experimentFields.hidden = item?.kind !== 'improvement_experiment';
    actionFields.hidden = item?.kind !== 'action_comparison';
    // DREAM-636: a section that is not shown is switched off too. Left live, the catalog picker inside the hidden
    // agent section marked an empty or unlisted model invalid and the browser refused the form without a word,
    // so a software check or a training monitor (which use no model) could not be previewed.
    for (const section of [modelFields, limits, experimentFields, actionFields]) section.disabled = section.hidden;
    const actionMode = !actionFields.hidden;
    requestLimitField.firstElementChild.textContent = actionMode ? 'Model requests per case' : 'Managed dispatches per case';
    dispatches.setAttribute('aria-label', requestLimitField.firstElementChild.textContent);
    timeout.max = actionMode ? '600' : '900';
    startButton.textContent = experimentFields.hidden ? 'Start evaluation' : 'Start experiment';
    model.required = !modelFields.hidden; provider.required = !modelFields.hidden; updateProvider();
  }
  function resetScope() {
    if (identity === scopeKey()) return false;
    invalidate(); identity = scopeKey(); catalog = []; runs = []; selected = ''; run = null; listSignature = '';
    setup.open = true; suites.replaceChildren(); runPicker.replaceChildren(); baseline.replaceChildren(); clearPreview(); showError('');
    clearAdoption();
    source.value = '';
    endpoint.value = ''; copyCurrentModel();
    compareResult.replaceChildren(el('p', 'Choose a saved baseline to compare the same cases and suite version.', 'nd-eval-muted'));
    renderRun(); return true;
  }
  async function request(action, payload = {}, seq = generation, key = identity) {
    if (!current(seq,key)) throw Error('The workspace or conversation changed.');
    const read = ['catalog','runs','status','compare','adoption'].includes(action);
    const controller = new AbortController(); controllers.add(controller);
    const abort = setTimeout(() => controller.abort(), 20000);
    const options = {signal:controller.signal,cache:'no-store',headers:{'X-Dream-Token':typeof TOKEN !== 'undefined' ? TOKEN : ''}};
    let query = '';
    if (read) query = '?' + new URLSearchParams({...payload,...scope()});
    else { options.method = 'POST'; options.headers['Content-Type'] = 'application/json'; options.body = JSON.stringify({...payload,...scope()}); }
    try {
      const response = await fetch('/api/evaluations/' + action + query, options);
      const data = await response.json();
      if (!current(seq,key)) throw Error('The workspace or conversation changed.');
      if (!response.ok) throw Error(data.error || 'Evaluation request failed. Refresh to check the saved state.');
      if (data.workspace !== scope().workspace || data.session_id !== scope().session_id) throw Error('The response belongs to another workspace or conversation. Refresh to try again.');
      return data;
    } finally { clearTimeout(abort); controllers.delete(controller); }
  }
  function schedule() { clearTimeout(timer); if (visible()) timer = setTimeout(() => load(false), 2500); }
  function renderPickers() {
    const signature = JSON.stringify(runs.map(r => [r.id,r.status,r.suite_id,r.created_at]));
    if (signature !== listSignature) {
      listSignature = signature; const previous = baseline.value;
      runPicker.replaceChildren(); baseline.replaceChildren(option('', 'Choose a baseline'));
      if (!runs.length) runPicker.append(option('', 'No saved runs'));
      for (const r of runs) {
        const label = `${catalog.find(item=>item.id===r.suite_id)?.title || r.suite_id}${r.selection?.model?' · '+r.selection.model:''} · ${r.status} · ${r.id}`;
        runPicker.append(option(r.id, label)); baseline.append(option(r.id, label));
      }
      baseline.value = previous;
    }
    runPicker.value = selected;
    for (const o of baseline.options) o.disabled = o.value === selected;
    if (baseline.value === selected) baseline.value = '';
  }
  async function load(manual) {
    resetScope();
    if (!visible() || busy || loading || window.DREAM_PROJECT_SWITCHING) return;
    if (!scope().workspace || !scope().session_id) { notice.textContent = 'Choose a workspace and conversation to view evaluations. Software checks do not need a model.'; controls(); schedule(); return; }
    const seq = generation, key = identity;
    loading = true; controls(); if (manual || !catalog.length) notice.textContent = 'Loading evaluations…';
    try {
      if (!catalog.length) {
        const data = await request('catalog', {}, seq, key); catalog = data.suites || [];
        suites.replaceChildren(...catalog.map(s => option(s.id,s.title || s.id)));
        suites.value = catalog.find(s => s.available && software(s.kind))?.id || catalog[0]?.id || '';
        updateSuite();
      }
      const data = await request('runs', {}, seq, key); runs = (data.runs || []).map(normalizeRun);
      if (!selected || !runs.some(r => r.id === selected)) selected = runs[0]?.id || '';
      renderPickers();
      run = selected ? normalizeRun((await request('status', {run_id:selected}, seq, key)).run) : null;
      renderRun(); notice.textContent = 'Saved results are up to date.'; showError('');
      if (run?.kind === 'improvement_experiment' && !adoption) await refreshAdoption();
    } catch (e) { if (current(seq,key)) { showError(e.name === 'AbortError' ? 'The evaluation request timed out. Refresh to check its saved state.' : e.message); notice.textContent = 'Updates unavailable. Displayed results may be out of date.'; } }
    finally { if (current(seq,key)) { loading = false; controls(); schedule(); } }
  }
  const normalizeRun = value => value ? {...value,id:value.id || value.run_id,counts:value.counts || {},usage:value.usage || {},cases:value.cases || [],events:value.events || []} : null;
  function renderRun() {
    empty.hidden = !!run; runView.hidden = !run; comparison.hidden = !runs.length;
    experimentView.hidden = run?.kind !== 'improvement_experiment';
    if (!run) { caseList.replaceChildren(); traceList.replaceChildren(); return; }
    runHeading.textContent = `${kindName(run.kind)} · ${catalog.find(item=>item.id===run.suite_id)?.title || run.suite_id}`;
    const selection=run.selection || {},profileSnapshot=run.runtime_profile || selection.runtime_profile || {};
    runIdentity.textContent = run.kind==='training'?'Metrics file: '+(run.training?.source?.path || 'Not reported'):
      ['agent_evaluation','improvement_experiment','action_comparison'].includes(run.kind)?`${selection.provider || 'Provider not reported'} · ${selection.model || 'Model not reported'} · ${selection.profile || 'Profile not reported'} · effort ${selection.reasoning_effort || 'not reported'}`:'Native software checks. No model calls.';
    runSettings.hidden=!['agent_evaluation','improvement_experiment','action_comparison'].includes(run.kind);
    const settingsSignature=JSON.stringify([selection,profileSnapshot,run.limits,run.experiment]);
    if(settingsFacts.dataset.signature!==settingsSignature){
      settingsFacts.dataset.signature=settingsSignature;settingsFacts.replaceChildren();
      const configuredContext=profileSnapshot.context_limit ?? profileSnapshot.model_context_limit;
      for(const [label,value] of [[configuredContext==null?'Context (assumed)':'Context limit',configuredContext ?? profileSnapshot.assumed_context],['Output token limit',profileSnapshot.output_tokens],[run.kind==='action_comparison'?'Model requests per case':'Managed dispatches per case',run.limits?.max_requests_per_case ?? run.limits?.max_dispatches_per_case],['Seconds per case',run.limits?.max_wall_seconds_per_case]]){
        const item=el('div');item.append(el('dt',label),el('dd',display(value)));settingsFacts.append(item);
      }
      if(run.kind==='action_comparison') {
        for(const [label,value] of [['Endpoint',selection.endpoint],['Tool discovery',run.experiment?.discovery_mode],['Paired repetitions',run.experiment?.repetitions]]) {
          if(label==='Endpoint' && !value) continue;
          const item=el('div');item.append(el('dt',label),el('dd',display(value)));settingsFacts.append(item);
        }
      }
    }
    controlScope.textContent = run.kind === 'training' ? 'Read-only monitor. These controls affect this monitor only; the training process continues independently.' : 'Pause and Stop affect only this evaluation. Chat, other evaluations and the model server keep running.';
    const latest=run.events.at(-1), activeCase=run.cases.find(item=>item.status==='running');
    latestProgress.textContent = [activeCase ? 'Current case: '+(activeCase.title || activeCase.id) : run.experiment?.stage ? 'Current phase: '+run.experiment.stage : '', latest ? 'Latest event: '+[latest.case_id,latest.tool,latest.message || latest.kind].filter(Boolean).join(' · ') : 'Waiting for recorded progress.'].filter(Boolean).join(' — ');
    actionResults.hidden = run.kind !== 'action_comparison';
    if(!actionResults.hidden) renderActionResults();
    progress.hidden = run.kind === 'training'; facts.hidden = run.kind === 'training'; caseList.hidden = run.kind === 'training';
    runStatus.textContent = run.kind === 'training' ? `${run.status || 'Unknown'} — training monitor` : `${run.status || 'Unknown'} — ${display(run.counts.completed)} of ${display(run.counts.total)} cases complete`;
    trainingView.hidden = run.kind !== 'training';
    if (!trainingView.hidden) renderTraining(run.training || {});
    progress.max = Math.max(1,Number(run.counts.total) || 1); progress.value = Number(run.counts.completed) || 0;
    metrics['Cases passed'].textContent = display(run.counts.passed); metrics['Cases failed'].textContent = display(run.counts.failed);
    metrics.Elapsed.textContent = typeof run.elapsed_seconds === 'number' ? `${run.elapsed_seconds.toFixed(1)}s` : 'Not reported';
    metrics['Input tokens'].textContent = display(run.usage.input_tokens); metrics['Output tokens'].textContent = display(run.usage.output_tokens);
    metrics.Cost.textContent = typeof run.usage.cost === 'number' ? `$${run.usage.cost.toFixed(4)}` : 'Not reported';
    if (!experimentView.hidden) renderExperiment();
    const keep = new Set();
    for (const item of run.cases) {
      const id = String(item.id); keep.add(id);
      let li = [...caseList.children].find(n => n.dataset.caseId === id);
      if (!li) { li = el('li', undefined, 'nd-eval-case'); li.dataset.caseId = id; li.id = 'nd-eval-case-' + encodeURIComponent(id); const details = el('details'); details.append(el('summary'),el('div',undefined,'nd-eval-evidence')); li.append(details); caseList.append(li); }
      const signature = JSON.stringify(item); if (li.dataset.signature === signature) continue;
      li.dataset.signature = signature; li.dataset.status = item.status || '';
      const summary = li.querySelector('summary'); summary.replaceChildren(document.createTextNode(item.title || id), el('span',item.status || 'Pending','nd-eval-state'));
      const evidence = li.querySelector('.nd-eval-evidence'); evidence.replaceChildren();
      if(run.kind==='action_comparison') evidence.append(el('p',`Host task: ${item.task_passed===true?'Passed':item.task_passed===false?'Failed':'Not reported'}. Protocol: ${item.protocol_passed===true?'Passed':item.protocol_passed===false?'Failed':'Not reported'}. Case status combines both checks.`));
      if(item.metrics) { const measured=el('dl',undefined,'nd-eval-settings-facts'); appendActionMetrics(measured,item.metrics); evidence.append(measured); }
      if(item.candidate_id) evidence.append(el('p', [item.candidate_id,item.stage,item.split,item.repetition != null ? 'Repetition '+item.repetition : ''].filter(Boolean).join(' · ')));
      evidence.append(el('strong','Checks')); const checks=el('ul');
      if (!(item.checks || []).length) checks.append(el('li','None reported yet.'));
      for (const check of item.checks || []) {
        const row=el('li',typeof check==='string'?check:`${check.name || 'Outcome check'} · ${check.passed===true?'Passed':check.passed===false?'Failed':'Not reported'}`);
        for(const failure of check.failures || []) row.append(el('p',String(failure)));
        checks.append(row);
      }
      evidence.append(checks,el('strong','Artifacts')); const artifacts=el('ul');
      if (!(item.artifacts || []).length) artifacts.append(el('li','None reported yet.'));
      for(const artifact of item.artifacts || []) {
        const row=el('li');
        if(typeof artifact==='string') row.textContent=artifact;
        else {
          const details=el('details');details.append(el('summary',artifact.name || 'Generated output'));
          if(typeof artifact.text==='string') details.append(el('pre',artifact.text,'nd-eval-json'));
          if(artifact.truncated) details.append(el('p','This preview is truncated. The recorded hash identifies the full output.','nd-eval-muted'));
          const metadata=el('details');metadata.append(el('summary','Verification details'),el('pre',JSON.stringify({sha256:artifact.sha256,bytes:artifact.bytes},null,2),'nd-eval-json'));
          details.append(metadata);row.append(details);
        }
        artifacts.append(row);
      }
      evidence.append(artifacts);
      if (item.error) evidence.append(el('p', item.error));
    }
    for (const child of [...caseList.children]) if (!keep.has(child.dataset.caseId)) child.remove();
    const signature = JSON.stringify(run.events);
    if (traceList.dataset.signature !== signature) {
      traceList.dataset.signature = signature; traceList.replaceChildren();
      if (!run.events.length) traceList.append(el('li','No events recorded yet.'));
      for (const event of run.events) traceList.append(el('li', [event.at,event.case_id,event.tool,event.message || event.kind].filter(Boolean).join(' · ')));
    }
  }
  function appendActionMetrics(target, value) {
    for(const [key,label] of [['requests','Model requests'],['tool_calls','Tool calls'],['structured_calls','Structured calls'],['recovered_calls','Recovered text calls'],['forbidden_attempts','Refused attempts'],['tool_errors','Tool errors'],['ask_calls','Ask calls'],['finish_calls','Finish calls'],['input_tokens','Input tokens'],['output_tokens','Output tokens'],['elapsed_seconds','Elapsed seconds'],['protocol_failure','Protocol failure'],['failure_detail','What the engine reported']]) {
      if((key==='protocol_failure' || key==='failure_detail') && !value[key]) continue;
      const item=el('div'); item.append(el('dt',label),el('dd',display(value[key])));target.append(item);
    }
  }
  function renderActionResults() {
    const data=run.comparison || {}, signature=JSON.stringify([run.id,data]);
    if(actionResults.dataset.signature===signature) return;
    actionResults.dataset.signature=signature;actionResults.replaceChildren(el('h3','Auto versus Required actions'));
    const arms=el('div',undefined,'nd-eval-arms');
    for(const mode of ['auto','required']) {
      const value=data.arms?.[mode] || {}, card=el('section',undefined,'nd-eval-arm');
      card.setAttribute('aria-label',mode==='auto'?'Auto results':'Required action results');
      card.append(el('h4',mode==='auto'?'Auto':'Required actions'),el('p',`Host task success: ${display(value.task_passed)} / ${display(value.total)} planned trials`),el('p',`Protocol compliance: ${display(value.protocol_passed)} / ${display(value.total)} planned trials`));
      const measured=el('dl',undefined,'nd-eval-settings-facts');appendActionMetrics(measured,value);card.append(measured,el('p',`Failed cases: ${display(value.failed)}. Protocol failures: ${display(value.protocol_failures)}`));arms.append(card);
    }
    actionResults.append(arms,el('p',data.limitation || 'Host task success grades the saved outcome. Protocol compliance grades the response format separately. Missing usage remains unreported; these fixtures do not establish general model quality.','nd-eval-muted'));
  }
  function clearAdoption() {
    adoption=null; adoptionIdentity=''; pendingAdoption=null; adoptionCheck.checked=false;
    adoptionReview.replaceChildren(); adoptionStatus.textContent='Active guidance has not been loaded.';
  }
  const eligibleCandidate = () => {
    const exp=run?.experiment, recommendation=exp?.recommendation;
    if(run?.status!=='completed' || recommendation?.eligible!==true || recommendation.candidate_id==='baseline') return null;
    return exp.candidates?.find(c=>c.id===recommendation.candidate_id && c.bundle_sha256) || null;
  };
  function evidenceLinks(ids) {
    const row=el('div',undefined,'nd-eval-row');
    for(const id of ids || []) {
      const item=run.cases.find(c=>c.id===id);
      if(!item) { row.append(el('span',`${id} (evidence unavailable)`)); continue; }
      const link=el('a',item.title || id); link.href='#nd-eval-case-'+encodeURIComponent(id);
      link.onclick=e=>{e.preventDefault();const target=document.getElementById('nd-eval-case-'+encodeURIComponent(id)); if(target){target.querySelector('details').open=true;target.querySelector('summary').focus();target.scrollIntoView({block:'nearest'});} };
      row.append(link);
    }
    return row;
  }
  function bundleDetails(candidate, baselineBundle) {
    const details=el('details');details.append(el('summary',candidate.label || candidate.id));
    if(candidate.hypothesis) details.append(el('p',candidate.hypothesis));
    if(candidate.parents?.length) details.append(el('p','Combined from: '+candidate.parents.join(', '),'nd-eval-muted'));
    for(const name of ['prompt','tool_guidance','skills']) {
      const text=candidate.bundle?.[name] || '', before=baselineBundle?.[name] || '';
      const section=el('details');section.append(el('summary',name.replaceAll('_',' ') + (baselineBundle ? text===before?' · unchanged':' · changed':'')));
      if(baselineBundle && before!==text) section.append(el('p','Before'),el('pre',before || '(empty)','nd-eval-json'),el('p','Proposed'));
      section.append(el('pre',text || '(empty)','nd-eval-json'));details.append(section);
    }
    details.append(el('p','Bundle SHA-256: '+display(candidate.bundle_sha256),'nd-eval-muted'));
    return details;
  }
  function renderExperiment() {
    const exp=run.experiment || {};
    const key=JSON.stringify([run.id,run.selection,run.runtime_profile]);
    if(adoptionIdentity!==key) {clearAdoption();adoptionIdentity=key;}
    experimentStage.textContent='Stage: '+(exp.stage || 'Waiting for recorded progress');
    const signature=JSON.stringify([run.id,exp,run.status]);
    if(experimentEvidence.dataset.signature!==signature) {
      experimentEvidence.dataset.signature=signature;experimentEvidence.replaceChildren();
      const table=el('table'),head=el('thead'),header=el('tr'),body=el('tbody');
      table.append(el('caption','Observed trials by guidance bundle'));
      for(const label of ['Bundle','Development','Held-out','Adoption evidence']) {const th=el('th',label);th.scope='col';header.append(th);}head.append(header);
      const score=value=>value ? `${display(value.passed)} passed / ${display(value.total)} planned (${display(value.observed)} observed)` : 'Not reported';
      for(const item of exp.scoreboard || []) {
        const row=el('tr');row.append(el('th',item.label || item.candidate_id),el('td',score(item.development)),el('td',score(item.heldout)),el('td',item.eligible?'Eligible':(item.reasons || []).join(' ') || 'Not established'));row.firstChild.scope='row';body.append(row);
      }
      table.append(head,body);const wrap=el('div',undefined,'nd-eval-table-wrap');wrap.append(table);experimentEvidence.append(wrap);
      if(!(exp.scoreboard || []).length) experimentEvidence.append(el('p','No trial results recorded yet.','nd-eval-muted'));
      const rec=exp.recommendation;
      experimentEvidence.append(el('p',rec ? (rec.candidate_id==='baseline'?'Keep current guidance. ':rec.eligible?'Candidate ready for review. ':'No candidate eligible for adoption. ')+(rec.reasons || []).join(' ') : 'The current guidance stays in place while evidence is collected.'));
      if(rec) experimentEvidence.append(evidenceLinks(rec.evidence_case_ids));
      const bundles=el('details');bundles.append(el('summary','Guidance bundles and changes'));
      if(exp.baseline) bundles.append(bundleDetails(exp.baseline));
      for(const candidate of exp.candidates || []) bundles.append(bundleDetails(candidate,exp.baseline?.bundle || {}));
      experimentEvidence.append(bundles);
      const lessons=el('details');lessons.append(el('summary','Evidence-linked lessons'));
      if(!(exp.lessons || []).length) lessons.append(el('p','No lessons recorded yet.'));
      for(const lesson of exp.lessons || []) {
        const item=el('section');item.append(el('h4',`${lesson.candidate_id} · ${lesson.component} · ${lesson.verdict}`),el('p',lesson.reason || 'No explanation reported.'),evidenceLinks(lesson.evidence_case_ids));lessons.append(item);
      }
      experimentEvidence.append(lessons,el('p','These are observations from fixed tasks. Missing token counts and cost remain unreported. Lessons do not become global memory.','nd-eval-muted'));
    }
    renderAdoption();
  }
  function renderAdoption() {
    const selection=run?.selection || {};
    adoptionScope.textContent=`Scope: ${scope().workspace} · ${selection.provider || 'unknown provider'} · ${selection.model || 'unknown model'} · ${selection.profile || 'unknown profile'} · effort ${selection.reasoning_effort || 'not reported'}. Applies only to new ordinary frontier Chat sessions with these settings and the same captured runtime profile. Existing chats, Bots, Missions, local models and permissions do not change.`;
    if(adoption) adoptionStatus.textContent=`Revision ${adoption.revision}. ${adoption.active ? (adoption.runtime_compatible===false ? 'Inactive with current runtime settings: ' : 'Active: ')+(adoption.active.candidate_id || 'approved guidance')+' · '+adoption.active.bundle_sha256 : 'No approved guidance is active.'}`;
    const candidate=eligibleCandidate();adoptButton.hidden=!candidate;
    rollbackButton.hidden=!adoption?.can_rollback;
    const signature=JSON.stringify([candidate,adoption]);
    if(adoptionReview.dataset.signature!==signature) {
      adoptionReview.dataset.signature=signature;adoptionReview.replaceChildren();adoptionCheck.checked=false;
      if(candidate) adoptionReview.append(bundleDetails(candidate,run.experiment?.baseline?.bundle || {}));
      if(adoption?.active) adoptionReview.append(bundleDetails({...adoption.active,label:adoption.runtime_compatible===false?'Approved guidance (inactive with current settings)':'Currently active guidance'}));
      if(adoption?.can_rollback) {
        adoptionReview.append(el('p',adoption.previous ? 'Restore returns to the exact previous guidance below in new matching Chat sessions.' : 'Restore removes the active guidance. New matching Chat sessions will use no experimentally approved guidance.', 'nd-eval-muted'));
        if(adoption.previous) adoptionReview.append(bundleDetails({...adoption.previous,label:'Previous guidance to restore'}));
      }
    }
    controls();
  }
  async function refreshAdoption() {
    if(run?.kind!=='improvement_experiment' || adoptionLoading || busy) return false;
    const seq=generation,key=identity,id=run.id;adoptionLoading=true;controls();
    try {
      const data=await request('adoption',{selection:JSON.stringify(run.selection || {})},seq,key);
      if(!current(seq,key) || run?.id!==id) return false;
      adoption=data.adoption;renderAdoption();return true;
    } catch(e) {if(current(seq,key)){adoption=null;adoptionCheck.checked=false;adoptionStatus.textContent='Active guidance could not be confirmed. Refresh before adopting or restoring.';showError(e.message);}return false;}
    finally {if(current(seq,key)){adoptionLoading=false;controls();}}
  }
  adoptionCheck.onchange=controls;
  async function changeAdoption(action) {
    if(busy || adoptionLoading || !adoption || !adoptionCheck.checked || !visible()) return;
    const candidate=eligibleCandidate();if(action==='adopt'&&!candidate || action==='rollback'&&!adoption.can_rollback) return;
    const payload=action==='adopt'?{run_id:run.id,candidate_id:candidate.id,bundle_sha256:candidate.bundle_sha256,expected_revision:adoption.revision}:{selection:run.selection,expected_revision:adoption.revision};
    // Keep one idempotency key for an uncertain request; always reload durable state before another attempt.
    const signature=JSON.stringify([action,payload]);
    if(!pendingAdoption || pendingAdoption.signature!==signature) pendingAdoption={signature,request_id:crypto.randomUUID()};
    const requestId=pendingAdoption.request_id;
    invalidate();const seq=generation,key=identity,id=run.id;busy=true;controls();showError('');
    adoptionStatus.textContent=action==='adopt'?'Saving reviewed guidance…':'Restoring previous guidance…';
    try {
      const data=await request(action,{...payload,request_id:requestId},seq,key);
      if(run?.id!==id || !data.adoption) throw Error('Guidance change was not confirmed. Refresh active guidance.');
      adoption=data.adoption;pendingAdoption=null;adoptionCheck.checked=false;renderAdoption();
      notice.textContent=action==='adopt'?'Guidance adopted for new matching Chat sessions.':'Previous guidance restored for new matching Chat sessions.';
    } catch(e) {
      if(current(seq,key)) {
        adoption=null;adoptionCheck.checked=false;showError(e.name==='AbortError'?'The response timed out. The change may have completed; checking saved guidance before retry.':e.message);
        notice.textContent='Guidance change not confirmed. Review the refreshed state before trying again.';
        busy=false;await refreshAdoption();
      }
    } finally {if(current(seq,key)){busy=false;controls();schedule();}}
  }
  function renderTraining(trainingData) {
    const points = Array.isArray(trainingData.points) ? trainingData.points.slice(-2000) : [];
    trainingNotice.textContent = trainingData.reason || (points.length ? `Showing the latest ${Math.min(20,points.length)} reported points. Missing measurements are not reported.${trainingData.truncated ? ' Earlier points were omitted from this bounded view.' : ''}` : 'Waiting for the training job to append metrics. This monitor does not start that job.');
    const signature = JSON.stringify(points);
    if (trainingTable.dataset.signature === signature) return;
    trainingTable.dataset.signature = signature; trainingTable.replaceChildren(); trainingPlots.replaceChildren();
    if (!points.length) return;
    for (const [key,label] of [['loss','Loss'],['reward','Reward']]) {
      const measured = points.filter(p => typeof p.step === 'number' && Number.isFinite(p.step) && typeof p[key] === 'number' && Number.isFinite(p[key]));
      if (!measured.length) continue;
      const svgNode = (tag, attributes={}) => { const node=document.createElementNS('http://www.w3.org/2000/svg',tag); for(const [name,value] of Object.entries(attributes)) node.setAttribute(name,String(value)); return node; };
      const figure=el('figure'), caption=el('figcaption',label+' · reported samples');
      const svg=svgNode('svg',{viewBox:'0 0 360 160',role:'img','aria-label':`Reported ${key} by training step`});
      const first=measured[0].step,last=measured[measured.length-1].step;
      const low=Math.min(0,...measured.map(p=>p[key])),high=Math.max(0,...measured.map(p=>p[key]));
      const upper=high===low?low+1:high;
      const scale=Math.max(Math.abs(low),Math.abs(upper),1),span=upper/scale-low/scale;
      const x=step=>48+300*(step-first)/(last-first||1), y=value=>130-112*(value/scale-low/scale)/span;
      svg.append(svgNode('path',{d:'M48 14V130H348',class:'nd-eval-axis'}));
      const text=(value,px,py,anchor='start')=>{ const node=svgNode('text',{x:px,y:py,'text-anchor':anchor});node.textContent=value;svg.append(node); };
      const number=value=>Number(value.toPrecision(4)).toString();
      text(number(upper),42,18,'end'); text(number(low),42,133,'end');
      text('Step '+first,48,153); text(String(last),348,153,'end');
      let path='', connected=false;
      for(const p of points){
        if(typeof p.step!=='number'||!Number.isFinite(p.step)||typeof p[key]!=='number'||!Number.isFinite(p[key])){connected=false;continue;}
        path+=(connected?'L':'M')+x(p.step).toFixed(2)+' '+y(p[key]).toFixed(2);connected=true;
      }
      svg.append(svgNode('path',{d:path,class:'nd-eval-metric-line'}));
      const latest=measured[measured.length-1];
      svg.append(svgNode('circle',{cx:x(latest.step),cy:y(latest[key]),r:3,class:'nd-eval-metric-point'}));
      const description=el('p',`${measured.length} observed ${key} samples. Latest: ${number(latest[key])} at step ${latest.step}. Missing measurements leave gaps.`,'nd-eval-muted');
      figure.append(caption,svg,description);trainingPlots.append(figure);
    }
    const columns = [['step','Step'],['loss','Loss'],['reward','Reward'],['learning_rate','Learning rate'],['eval_success_rate','Evaluation success rate'],['elapsed_seconds','Elapsed (seconds)']];
    const table = el('table'); table.append(el('caption','Observed samples from the training metrics file'));
    const head = el('thead'), header = el('tr');
    for (const [,label] of columns) { const th = el('th',label); th.scope = 'col'; header.append(th); }
    head.append(header); const body = el('tbody');
    for (const point of points.slice(-20)) { const row = el('tr'); for (const [key] of columns) row.append(el('td',display(point[key]))); body.append(row); }
    table.append(head,body); trainingTable.append(table);
  }
  async function mutate(action, payload, pending, receive) {
    if (busy || window.DREAM_PROJECT_SWITCHING) return;
    // Fence a polling response before the mutation changes selection or review state.
    invalidate(); const seq = generation, key = identity; busy = true; controls(); showError(''); notice.textContent = pending;
    try { const data = await request(action, {...payload,request_id:crypto.randomUUID()},seq,key); receive(data); }
    catch (e) { if (current(seq,key)) { showError(e.name === 'AbortError' ? 'The request timed out. Refresh saved runs before trying again; the action may have completed.' : e.message); notice.textContent = 'Action not confirmed. Your settings are kept.'; } }
    finally { if (current(seq,key)) { busy = false; controls(); schedule(); } }
  }
  form.onsubmit = e => {
    e.preventDefault(); if (!suite()?.available || (!modelFields.hidden && !supportedProvider()) || !form.reportValidity() || (!modelFields.hidden&&!catalogPicker().valid())) return;
    clearPreview();
    const payload = {suite_id:suites.value};
    if (suite().kind === 'training') payload.source = {path:source.value.trim()};
    else if (!software(suite().kind)) {
      payload.selection = {provider:provider.value,model:model.value.trim(),profile:profile.value.trim(),reasoning_effort:effort.value||null};
      payload.limits = {[suite().kind==='action_comparison'?'max_requests_per_case':'max_dispatches_per_case']:Number(dispatches.value),max_wall_seconds_per_case:Number(timeout.value)};
      if(suite().kind==='action_comparison' && provider.value==='machx') payload.selection.endpoint=endpoint.value.trim();
    }
    if (suite().kind === 'action_comparison') payload.experiment = {repetitions:Number(actionRepetitions.value),discovery_mode:discovery.value};
    if (suite().kind === 'improvement_experiment') payload.experiment = {candidates:Number(candidates.value),repetitions:Number(repetitions.value),compose:compose.checked};
    mutate('preview',payload,'Preparing evaluation preview…',data => {
      preview = data; planJSON.textContent = JSON.stringify(data.plan,null,2);
      planText.textContent = (data.plan?.kind || suite().kind) === 'training' ? 'This monitors reported metrics from the selected file. Starting, pausing or stopping this monitor does not control the training process.' : software(data.plan?.kind || suite().kind) ? 'This runs software checks without loading or calling a model.' : 'This will make model requests using the reviewed agent and limits. It does not train the model.';
      if (data.plan?.kind === 'improvement_experiment') {
        const bounds=data.plan.limits || {}, stages=data.plan.experiment?.budget?.max_cases ?? bounds.max_cases;
        planText.textContent = `This will make model requests for up to ${display(stages)} trial and proposal stages, at most ${display(bounds.total_max_dispatches)} managed dispatches and ${display(bounds.total_max_wall_seconds)} seconds including shutdown time. Actual token usage and cost may be unreported. This tests guidance; it does not train model weights or adopt changes.`;
      }
      if(data.plan?.kind==='action_comparison') planText.textContent='This runs Auto and Required actions on matching isolated fixtures using the selected model. Both arms use identical prompts and tools. It makes model requests within the reviewed limits; it does not load a model, train weights, change Chat settings or adopt a mode.';
      review.hidden = false; notice.textContent = 'Preview ready. Nothing has started.';
    });
  };
  form.addEventListener('input', event => {
    if(modelFields.contains(event.target)) {modelDirty=true;updateProvider();}
    clearPreview();
  });
  form.addEventListener('change', clearPreview);
  provider.onchange = updateProvider;
  suites.onchange = updateSuite;
  function start() {
    if (!preview) return;
    const approved = preview; clearPreview();
    mutate('start',{preview_id:approved.preview_id,plan_sha256:approved.plan_sha256},'Starting evaluation…',data => {
      run = normalizeRun(data.run); selected = run?.id || ''; clearPreview(); setup.open = false;
      if (run) { runs = [run,...runs.filter(r => r.id !== run.id)]; renderPickers(); renderRun(); }
      notice.textContent = 'Evaluation started. Progress appears below.';
    });
  }
  function control(action) {
    if (!run || run.capabilities?.[action] !== true) return;
    const id = run.id;
    mutate('control',{run_id:id,action},`${action === 'stop' ? 'Stop' : action === 'pause' ? 'Pause' : 'Resume'} requested for the selected evaluation…`,data => {
      if (selected !== id) return;
      if (data.run) { run = normalizeRun(data.run); runs = runs.map(item => item.id === run.id ? run : item); renderPickers(); }
      renderRun(); notice.textContent = 'Control request recorded. The run status shows its confirmed state.';
    });
  }
  runPicker.onchange = () => { invalidate(); clearAdoption(); selected = runPicker.value; run = runs.find(r => r.id === selected) || null; renderPickers(); renderRun(); compareResult.replaceChildren(); load(false); };
  baseline.onchange = () => { compareResult.replaceChildren(); controls(); };
  async function compare() {
    const candidateId = selected, baselineId = baseline.value;
    if (!candidateId || !baselineId || busy) return;
    invalidate(); const seq = generation,key = identity; busy = true; controls(); showError(''); notice.textContent = 'Comparing saved evidence…';
    try {
      const data = await request('compare',{baseline_id:baselineId,candidate_id:candidateId},seq,key);
      if (candidateId !== selected || baselineId !== baseline.value) return;
      const value = data.comparison || {}; compareResult.replaceChildren();
      compareResult.append(el('p',value.compatible ? 'Comparable suite and case results.' : value.reason || 'These runs cannot be compared.'));
      if (value.compatible) {
        const delta = value.deltas || {};
        compareResult.append(el('p', `Change in passed cases: ${display(delta.passed)}. Change in elapsed seconds: ${display(delta.elapsed_seconds)}.`, 'nd-eval-muted'));
        const table = el('table'), head = el('thead'), row = el('tr');
        for (const label of ['Case','Baseline','Selected run']) { const th = el('th',label); th.scope = 'col'; row.append(th); }
        head.append(row); const body = el('tbody');
        for (const item of value.case_results || []) { const tr = el('tr'); tr.append(el('td',item.title || item.id),el('td',display(item.baseline)),el('td',display(item.candidate))); body.append(tr); }
        table.append(head,body); compareResult.append(table);
        compareResult.append(el('p','A faster run or higher pass count is an observation from these cases, not proof of a general improvement.','nd-eval-muted'));
      }
      notice.textContent = 'Comparison loaded. Missing measurements remain unreported.';
    } catch (e) { if (current(seq,key)) showError(e.message); }
    finally { if (current(seq,key)) { busy = false; controls(); schedule(); } }
  }
  function sync() {
    const changed = resetScope(), on = visible(), switching = !!window.DREAM_PROJECT_SWITCHING;
    if(!changed && currentModelSignature()!==modelSignature) {
      if(!modelDirty && !busy) {copyCurrentModel();clearPreview();}
      else if(modelDirty) {modelSignature=currentModelSignature();updateProvider();}
    }
    const switchChanged = switching !== switchingBefore;
    if ((!on && visibleBefore) || switchChanged) { invalidate(); clearAdoption(); }
    switchingBefore = switching;
    if (on && (!visibleBefore || changed || switchChanged) && !switching) load(false);
    visibleBefore = on; controls();
  }
  function mount() { if (!panel.isConnected) { const main = page.querySelector('.nd-main'); if (main) main.after(panel); panel.hidden = page.dataset.ndSubview !== 'evaluations'; } sync(); }
  new MutationObserver(sync).observe(panel,{attributes:true,attributeFilter:['hidden']});
  new MutationObserver(sync).observe(page,{attributes:true,attributeFilter:['hidden']});
  const footer = document.querySelector('footer'); if (footer) new MutationObserver(sync).observe(footer,{attributes:true,attributeFilter:['inert']});
  document.addEventListener('visibilitychange',sync); window.addEventListener('dream:session',sync); window.addEventListener('dream:view',sync);
  window.addEventListener('pagehide',invalidate); window.DreamNested?.subscribe(mount); mount();
})();
