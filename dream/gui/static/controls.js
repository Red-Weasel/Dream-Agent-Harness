/* Authenticated user controls. This module never touches the artifact frame or
   sends model prompts; all changes pass through the shared /api/control API. */
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const number = value => typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString(undefined, {maximumFractionDigits:0}) : 'Unavailable';
  const icon = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M3 5h14M3 10h14M3 15h14"/><path d="M7 2v6m6-1v6m-6-1v6" stroke-width="3"/></svg>';
  const opener = document.createElement('button');
  opener.id = 'dream-controls-open'; opener.innerHTML = icon + '<span>Controls</span>';
  opener.setAttribute('aria-controls', 'dream-controls');
  opener.title = 'Settings';
  document.querySelector('header .status').before(opener);
  const recording = document.createElement('button');
  recording.id = 'dream-recording'; recording.hidden = true;
  recording.setAttribute('aria-controls', 'dream-controls');
  opener.before(recording);
  const dialog = document.createElement('section');
  dialog.id = 'dream-controls'; dialog.className = 'dc-dialog dc-settings-page'; dialog.hidden = true;
  Object.defineProperty(dialog, 'open', {get: () => !dialog.hidden});
  dialog.setAttribute('aria-labelledby', 'dc-title');
  dialog.innerHTML = `
    <div class="dc-page-content"><div class="dc-top"><span class="dc-mark">${icon}</span><div class="dc-heading"><h1 id="dc-title">Settings</h1><span class="dc-subtitle">Preferences, accounts and connected tools</span></div><button id="dc-close" class="dc-quiet" aria-label="Close settings">×</button></div>
    <div class="dc-tabs" role="tablist" aria-label="Settings sections">
      <button id="dc-tab-settings" role="tab" aria-controls="dc-settings" aria-selected="true">General</button>
      <button id="dc-tab-accounts" role="tab" aria-controls="dc-accounts" aria-selected="false" tabindex="-1">Accounts</button>
      <button id="dc-tab-sandman" role="tab" aria-controls="dc-sandman" aria-selected="false" tabindex="-1">Sandman</button>
      <button id="dc-tab-extensions" role="tab" aria-controls="dc-extensions" aria-selected="false" tabindex="-1">Extensions</button>
      <button id="dc-tab-learn" role="tab" aria-controls="dc-learn" aria-selected="false" tabindex="-1">Learning</button>
      <button id="dc-tab-analytics" role="tab" aria-controls="dc-analytics" aria-selected="false" tabindex="-1">Analytics</button>
      <button id="dc-tab-runtime" role="tab" aria-controls="dc-runtime" aria-selected="false" tabindex="-1">Advanced</button>
      <button id="dc-refresh" class="dc-refresh dc-quiet" aria-label="Refresh controls" title="Refresh current panel">↻</button>
    </div>
    <div id="dc-feedback" class="dc-feedback dc-notice" role="status" hidden><span></span><button id="dc-dismiss" class="dc-quiet" aria-label="Dismiss control message">×</button></div>
    <div class="dc-scroll">
      <div id="dc-accounts" role="tabpanel" aria-labelledby="dc-tab-accounts" hidden></div>
      <div id="dc-sandman" role="tabpanel" aria-labelledby="dc-tab-sandman" hidden></div>
      <div id="dc-runtime" role="tabpanel" aria-labelledby="dc-tab-runtime" hidden>
        <div id="dc-runtime-state" class="dc-notice" role="status"><span>Loading session runtime…</span></div>
        <div id="dc-runtime-content" hidden>
          <details id="dc-diagnostics"><summary>Session status and diagnostics</summary>
          <section class="dc-section" id="dc-session"></section>
          <section class="dc-section" id="dc-run-budget"></section>
          <section class="dc-section" id="dc-active-settings"><h3>Active settings</h3><p class="dc-help">Settings are not reported by this session.</p></section>
          <section class="dc-section" id="dc-provider-capabilities"><h3>Reported provider capabilities</h3><p class="dc-help">Existing session metadata only. Unknown means the provider has not supplied an explicit value; configured limits are separate.</p><dl id="dc-capability-facts" class="dc-meta"></dl><p id="dc-capability-configured" class="dc-help"></p><p id="dc-capability-warnings" class="dc-help" role="status"></p></section>
          <section class="dc-section" id="dc-coordination"><h3>Local request coordination</h3><p id="dc-coordination-status" class="dc-help" role="status"></p>
            <form id="dc-reconcile-form" hidden><fieldset id="dc-reconcile-fields"><p class="dc-help">A disconnected request may still be running on the server. Check the server before clearing its uncertain state.</p><label><input type="checkbox" id="dc-reconcile-confirm" required> I verified that this request is no longer running on the server.</label><button id="dc-reconcile-submit" type="submit" disabled>Clear reconciled request</button></fieldset></form>
          </section>
          </details>
          <section class="dc-section" id="dc-performance">
            <div class="dc-row"><h3 class="dc-grow">Performance mode</h3><span id="dc-performance-current" class="dc-pill"></span></div>
            <p class="dc-help">Applies to your next user turn in this session. Shorter output limits can cut answers short. More reasoning can take longer; task quality depends on the model.</p>
            <p id="dc-performance-state" class="dc-help" role="status"></p>
            <form id="dc-performance-form"><fieldset id="dc-performance-fields" disabled>
              <label>Session mode<select id="dc-performance-mode" aria-describedby="dc-performance-preview"><option value="custom">Custom · current settings</option></select></label>
              <p id="dc-performance-preview" class="dc-performance-preview" aria-live="polite"></p>
              <button class="dc-primary" type="submit">Apply to next turn</button>
            </fieldset></form>
          </section>
                    <section class="dc-section"><div class="dc-row"><h3 class="dc-grow">Execution scope</h3><span id="dc-scope-badge" class="dc-pill"></span></div><p id="dc-scope-status" class="dc-help"></p>
            <details id="dc-scope-details"><summary>Local red-team exercise</summary><div class="dc-danger-zone">
              <p class="dc-help">Enable a bounded exercise in one local directory. The scope expires automatically; ordinary execution policy remains in force.</p>
              <form id="dc-scope-form"><fieldset id="dc-scope-fields"><label>Target directory<input id="dc-target" required placeholder="Workspace-relative or absolute directory" autocomplete="off" spellcheck="false"></label>
                <div class="dc-fields"><label>Expires after <span class="dc-muted">· minutes</span><input id="dc-minutes" type="number" min="1" max="120" step="1" value="15" required></label></div>
                <button type="submit" class="dc-danger">Enable scoped exercise</button></fieldset></form>
              <button id="dc-scope-stop" class="dc-danger" hidden>End exercise now</button>
            </div></details>
          </section>
        </div>
      </div>
      <div id="dc-extensions" role="tabpanel" aria-labelledby="dc-tab-extensions" hidden>
        <div class="dc-row"><div class="dc-grow"><h3>Dream catalog</h3><span class="dc-subtitle">Plugins, MCP, hooks and tools</span></div></div>
        <div id="dc-ext-counts" class="dc-counts"></div>
        <div class="dc-toolbar"><input id="dc-ext-search" type="search" aria-label="Search extensions" placeholder="Find a capability…" autocomplete="off"><select id="dc-ext-kind" aria-label="Extension type"><option value="all">All types</option><option value="plugin">Plugins</option><option value="mcp">MCP</option><option value="hook">Hooks</option><option value="tool">Tools</option></select></div>
        <p class="dc-help">Disabling blocks future exposure and execution. Enabling a previously unloaded package or MCP server may require a new session.</p>
        <div id="dc-ext-state" class="dc-notice" role="status"><span>Loading Dream catalog…</span></div>
        <div id="dc-ext-warnings" hidden></div><div id="dc-ext-list"></div>
        <p id="dc-usage-note" class="dc-help"></p>
      </div>
      <div id="dc-learn" role="tabpanel" aria-labelledby="dc-tab-learn" hidden>
        <div id="dc-learn-state" class="dc-notice" role="status"><span>Checking recording status…</span></div>
        <div id="dc-active" class="dc-recording" hidden><span class="dc-record-light"></span><div class="dc-grow"><strong id="dc-active-name"></strong><p id="dc-active-detail" class="dc-help"></p></div><button id="dc-record-stop" class="dc-danger">Stop recording</button></div>
        <section class="dc-section">
          <h3>Teach by demonstration</h3><p class="dc-help">Capture a region, inspect the evidence, then review a reusable skill. Recording never starts until you press Start.</p>
          <form id="dc-record-form"><fieldset id="dc-record-fields" disabled>
            <label>Demonstration name<input id="dc-record-name" maxlength="100" required placeholder="e.g. Export a design for review" autocomplete="off"></label>
            <div class="dc-fields dc-region">
              <label>X <span class="dc-muted">· px</span><input id="dc-x" type="number" min="0" step="1" placeholder="0" required></label>
              <label>Y <span class="dc-muted">· px</span><input id="dc-y" type="number" min="0" step="1" placeholder="0" required></label>
              <label>Width<input id="dc-width" type="number" min="64" max="7680" step="1" placeholder="800" required></label>
              <label>Height<input id="dc-height" type="number" min="64" max="4320" step="1" placeholder="600" required></label>
            </div>
            <div class="dc-fields"><label>Stop after <span class="dc-muted">· seconds</span><input id="dc-seconds" type="number" min="1" max="900" step="1" value="120" required></label></div>
            <div class="dc-actions"><button class="dc-primary" type="submit">Start recording</button><span class="dc-help">Selected region + visible pointer. No keyboard event log.</span></div>
          </fieldset></form>
          <details><summary>Import a recording instead</summary><p class="dc-help">Direct capture requires X11 and ffmpeg. On Wayland, use your desktop recorder and import its video. Choose a local MKV, MP4, MOV or WebM file under 500 MB.</p>
            <form id="dc-import-form"><fieldset id="dc-import-fields"><label>Local video path<input id="dc-import-path" required placeholder="/path/to/demonstration.webm" autocomplete="off" spellcheck="false"></label><label>Name <span class="dc-muted">· optional</span><input id="dc-import-name" maxlength="100" placeholder="Use file name" autocomplete="off"></label><div class="dc-actions"><button type="submit">Import video</button></div></fieldset></form>
          </details>
        </section>
        <section class="dc-section"><div class="dc-row"><h3 class="dc-grow">Demonstrations</h3><span id="dc-demo-count" class="dc-pill" hidden></span></div>
          <p id="dc-analysis-note" class="dc-help">Model analysis is optional and uses the chosen session provider. Extracting frames does not request analysis.</p>
          <div id="dc-demos"></div><section id="dc-draft" class="dc-draft" hidden aria-label="Skill draft review"></section>
        </section>
      </div>
      <div id="dc-settings" role="tabpanel" aria-labelledby="dc-tab-settings" hidden>
        <label class="dc-settings-search">Find a setting<input id="dc-settings-search" type="search" placeholder="Context, output, tools, memory…" autocomplete="off"></label>
        <section id="dc-context-settings" class="dc-section" aria-labelledby="dc-context-title">
          <h3 id="dc-context-title">Context</h3>
          <p class="dc-help">Context is the space for instructions, conversation, tool results and the model's answer. Limits are measured in tokens.</p>
          <dl class="dc-context-facts"><div><dt>Current chat window</dt><dd id="dc-context-window">Checking…</dd></div><div><dt>Model capacity</dt><dd id="dc-context-capacity">Checking…</dd></div></dl>
          <p id="dc-context-source" class="dc-help"></p>
          <form id="dc-context-form"><fieldset id="dc-context-fields">
            <label for="dc-context-mode">Context limit</label><select id="dc-context-mode" aria-describedby="dc-context-help"><option value="auto">Automatic (model capacity)</option><option value="custom">Custom limit</option></select>
            <label id="dc-context-custom" hidden>Custom context limit · tokens<input id="dc-context-limit" type="number" min="2048" max="2000000" step="1" inputmode="numeric" aria-describedby="dc-context-help"></label>
            <p id="dc-context-help" class="dc-help">Automatic uses the capacity Dream can establish for the model. If it is unknown, Dream uses a fallback. A custom limit cannot increase the model's actual capacity.</p>
            <div class="dc-actions"><button id="dc-context-save" type="submit" disabled>Save default</button><button id="dc-context-apply" type="button" disabled>Apply to current chat</button></div>
          </fieldset></form>
          <p id="dc-context-saved" class="dc-help">Loading saved default…</p><p id="dc-context-reason" class="dc-help"></p>
          <p id="dc-context-message" class="dc-help" role="status" aria-live="polite"></p>
        </section>
        <div id="dc-settings-state" class="dc-notice" role="status"><span>Loading settings…</span></div>
        <div id="dc-settings-content" hidden></div>
<details class="dc-section dc-preferences" id="dc-profile-section"><summary>New chat defaults</summary>
            <p class="dc-help">Saved preferences apply to new sessions. This session keeps its current profile; environment overrides still take precedence.</p>
            <form id="dc-profile-form"><fieldset id="dc-profile-fields">
              <label>Runtime profile<select id="dc-profile"><option value="auto">Auto · choose for the provider</option><option value="lean">Lean · concise instructions and output</option><option value="balanced">Balanced · moderate instructions and output</option><option value="frontier">Frontier · fuller instructions and tools</option></select></label>
              <p id="dc-profile-note" class="dc-help"></p>
              <label>Image input<select id="dc-vision"><option value="auto">Auto · provider default</option><option value="true">On · image-capable model</option><option value="false">Off · text only</option></select></label>
              <p class="dc-help">Use On only for a model that accepts images. Exact model settings and DREAM_VISION can override this preference.</p>
              <details><summary>Override limits</summary><p class="dc-help">Filled fields replace these limits; blanks remove their saved overrides. Other saved limits and exact model settings are preserved.</p>
                <div class="dc-fields">
                  <label>Output reserve <span class="dc-muted">· tokens</span><input id="dc-output_tokens" type="number" min="1" step="1" placeholder="Profile default"></label>
                  <label>Idle timeout <span class="dc-muted">· seconds</span><input id="dc-idle_timeout_s" type="number" min="0.1" step="any" placeholder="Profile default"></label>
                </div>
              </details>
              <div class="dc-actions"><button class="dc-primary" type="submit">Save for next session</button></div>
            </fieldset></form>
          </details>

      </div>
      <div id="dc-analytics" role="tabpanel" aria-labelledby="dc-tab-analytics" hidden>
        <h2>Harness health</h2><p class="dc-help">Recorded tool activity across saved sessions. Refresh to check the latest observations.</p>
        <div id="dc-analytics-state" class="dc-notice" role="status">Loading activity…</div>
        <div id="dc-analytics-content" hidden></div>
      </div>
    </div><div id="dc-pending" class="dc-pending" role="status" hidden></div></div>`;
  document.querySelector('.split').appendChild(dialog);
  // Recording controls stay visible while scrolling or visiting another tab.
  // The header badge remains available again as soon as the dialog is closed.
  byId('dc-feedback').after(byId('dc-active'));

  let tab = 'settings', returnFocus = opener, busy = false, runtime = null, extensions = null;
  let extensionRuntime = null, extensionPresets = null, extensionRead = 0;
  let learning = null, learningKnown = false, profileEdited = false, profileSaved = false, settingsView = null;
  // Where the Settings tab saves (DREAM-146): the global file, or this workspace's .dream/settings.json.
  let settingsScope = 'global';
  let performanceEdited = false, profileDefaultKnown = false;
  let draftId = null, queued = new Set(), installed = new Map(), demoSignature = '', loading = {};
  let pollTimer, wasRecording = false, scopeDeadline = null, revision = 0, stopping = false;
  const overrideKeys = ['output_tokens','idle_timeout_s'];
  const tabs = ['settings','accounts','sandman','extensions','learn','analytics','runtime'];
  let analytics = null, settingsEdited = false, settingsQuery = '';
  const expandedSettings = new Set(['output','context']);
  const settingDrafts = new Map();
  let contextStatus = null, contextEdited = false, contextDefaultKnown = false, contextDefault = null;
  byId('dc-settings-content').addEventListener('input', event => {
    const row = event.target.closest('[data-key]');
    if(row && event.target.matches('[data-setting-input]')) settingDrafts.set(settingsScope + ':' + row.dataset.key, event.target.value);
    settingsEdited = settingDrafts.size > 0;
  });
  // A form belongs to the server view that produced it, even during a project switch.
  let settingsEpoch = 0;
  const browserScope = () => JSON.stringify([window.DREAM_SESSION?.workspace ?? null, window.DREAM_SESSION?.session_id ?? null]);
  let observedScope = browserScope();
  const quarantinedSettings = new Map();
  const settingsIdentity = view => view && (typeof view.workspace === 'string' || view.workspace === null) &&
    typeof view.session_id === 'string' && view.session_id ? JSON.stringify([view.workspace,view.session_id]) : null;
  function settingsFence(view) {
    if(!currentSettings(view)) throw new Error('Refresh Settings before saving: the workspace or session identity changed or is unavailable.');
    return {expected_workspace:view.workspace, expected_session_id:view.session_id};
  }
  function currentSettings(view) {
    const session = window.DREAM_SESSION;
    return settingsIdentity(view) && (!session || (view.workspace === (session.workspace ?? null) &&
      (view.settings_session_kind === 'startup' || view.session_id === session.session_id)));
  }
  function preserveSettingsDraft() {
    const key = settingsIdentity(settingsView);
    if(!key) return;
    if(!settingDrafts.size && !contextEdited && !profileEdited) { quarantinedSettings.delete(key); return; }
    quarantinedSettings.set(key, {drafts:[...settingDrafts],scope:settingsScope,contextEdited,profileEdited,
      fields:Object.fromEntries(['dc-context-mode','dc-context-limit','dc-profile','dc-output_tokens','dc-idle_timeout_s','dc-vision'].map(id => [id,byId(id).value]))});
  }
  function restoreSettingsDraft(view) {
    const saved = quarantinedSettings.get(settingsIdentity(view));
    if(!saved) return;
    settingDrafts.clear(); saved.drafts.forEach(([key,value]) => settingDrafts.set(key,value));
    settingsScope = saved.scope; contextEdited = saved.contextEdited; profileEdited = saved.profileEdited;
    for(const [id,value] of Object.entries(saved.fields)) {
      if((id.startsWith('dc-context-') && contextEdited) || (!id.startsWith('dc-context-') && profileEdited)) byId(id).value = value;
    }
    feedback('Restored unsaved settings for this workspace and session. Review them before saving.');
  }
  function invalidateSettings(force = false) {
    const next = browserScope();
    if(!force && next === observedScope) return;
    preserveSettingsDraft(); observedScope = force ? null : next; settingsEpoch++; revision++;
    settingDrafts.clear(); settingsScope = 'global'; settingsEdited = contextEdited = profileEdited = profileSaved = false;
    settingsView = runtime = contextStatus = contextDefault = null;
    contextDefaultKnown = profileDefaultKnown = false; busy = false;
    delete loading.settings; delete loading.runtime; delete loading.extensions; extensionRead++;
    extensions = extensionRuntime = extensionPresets = null;
    byId('dc-ext-list').replaceChildren(); byId('dc-ext-counts').replaceChildren();
    state('dc-ext-state', 'Loading availability for this session…');
    byId('dc-pending').hidden = true; byId('dc-settings-content').replaceChildren();
    byId('dc-runtime-content').hidden = true;
    for(const id of ['dc-context-mode','dc-profile']) byId(id).value = 'auto';
    for(const id of ['dc-context-limit','dc-output_tokens','dc-idle_timeout_s']) byId(id).value = '';
    byId('dc-vision').value = 'auto';
    contextMessage('Workspace changed. Refresh Settings for this conversation.');
    renderContextStatus(); syncDisabled();
    state('dc-settings-state','Loading settings for this workspace…');
    if(quarantinedSettings.size) feedback('Unsaved settings are kept separately for their original workspace and session. Return there to resume editing.');
    else byId('dc-feedback').hidden = true;
    if(!force && dialog.open) { loadSettings(); loadRuntime(); if(tab === 'extensions') loadExtensions(); }
  }
  window.addEventListener('dream:project-reset', () => invalidateSettings(true));
  window.addEventListener('dream:session', () => invalidateSettings());
  const isRecording = () => learning?.active?.status === 'recording';

  async function api(path, payload, raw = false) {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), payload ? 120000 : 12000);
    try {
      const response = await fetch(path, {method:payload ? 'POST' : 'GET', cache:'no-store', signal:abort.signal,
        headers:{'X-Dream-Token':TOKEN, ...(payload ? {'Content-Type':'application/json'} : {})},
        ...(payload ? {body:JSON.stringify(payload)} : {})});
      let data;
      try { data = await response.json(); } catch { throw new Error(`Studio returned an unreadable response (${response.status}). Refresh to check the current state.`); }
      if(!response.ok || data.error) {
        const message = response.status === 401 ? 'This Studio token is no longer authorized. Reopen Studio from the running terminal.' :
          response.status === 404 ? 'This feature is unavailable in this Studio session.' : data.error || `Studio request failed (${response.status}).`;
        throw new Error(String(message));
      }
      if(payload && !raw && data.ok !== true) throw new Error('Studio did not confirm this action. Refresh to check the current state.');
      return payload && !raw ? data.result : data;
    } catch(error) {
      if(error.name === 'AbortError') throw new Error('Studio took too long to respond. The action may still finish; refresh its status before trying again.');
      if(error instanceof TypeError) throw new Error('Cannot reach Studio. Keep the terminal running, then refresh to reconnect.');
      throw error;
    } finally { clearTimeout(timer); }
  }
  function feedback(message, error = false) {
    const node = byId('dc-feedback'); node.hidden = false;
    node.classList.toggle('dc-error', error); node.setAttribute('role', error ? 'alert' : 'status');
    node.querySelector('span').textContent = message;
  }
  function state(id, message, retry) {
    const node = byId(id); node.hidden = !message; node.classList.toggle('dc-error', !!retry);
    node.setAttribute('role', retry ? 'alert' : 'status'); node.replaceChildren();
    if(!message) return;
    const span = document.createElement('span'); span.textContent = message; node.appendChild(span);
    if(retry) { const button = document.createElement('button'); button.textContent = 'Retry'; button.onclick = retry; node.appendChild(button); }
  }
  async function change(payload, label, done) {
    if(busy) return;
    let focusAfter = null;
    const epoch = settingsEpoch, scope = browserScope(), origin = settingsView;
    if(payload.action === 'settings_save') {
      try { payload = {...payload,...settingsFence(origin)}; } catch(error) { feedback(error.message,true); return; }
    }
    busy = true; revision++; byId('dc-pending').hidden = false; byId('dc-pending').textContent = label + '…';
    byId('dc-feedback').hidden = true; syncDisabled();
    try {
      const result = await api('/api/control', payload);
      if(epoch !== settingsEpoch || scope !== browserScope()) return;
      if(payload.action === 'settings_save' && settingsIdentity(result?.settings) !== settingsIdentity(origin)) throw new Error('Settings response belongs to another workspace or session. Refresh Settings.');
      revision++;
      if(payload.action === 'learn_start' && result?.status === 'recording') {
        // A confirmed Start gets a visible Stop immediately, even when an old
        // status request is slow or the follow-up read cannot reach the server.
        learning = {...(learning || {demonstrations:[]}),active:result}; learningKnown = true; renderLearning();
      }
      // A poll begun before this action must not overwrite its confirmed state.
      const key = payload.action.startsWith('learn_') ? 'learning' : ['extension','module_trust'].includes(payload.action) ? 'extensions' : 'runtime';
      if(loading[key]) await loading[key];
      if(epoch !== settingsEpoch || scope !== browserScope()) return;
      focusAfter = await done(result);
    }
    catch(error) { if(epoch === settingsEpoch && scope === browserScope()) feedback(error.message, true); }
    finally { if(epoch !== settingsEpoch || scope !== browserScope()) return; busy = false; byId('dc-pending').hidden = true; syncDisabled(); if(focusAfter?.isConnected && !focusAfter.disabled) focusAfter.focus(); schedulePoll(); }
  }
  function syncDisabled() {
    byId('dc-profile-fields').disabled = busy || !profileDefaultKnown;
    for(const id of ['dc-scope-fields','dc-import-fields']) byId(id).disabled = busy;
    byId('dc-performance-fields').disabled = busy || runtime?.performance?.supported !== true;
    byId('dc-reconcile-fields').disabled = busy || runtime?.coordination?.can_reconcile !== true;
    byId('dc-reconcile-submit').disabled = busy || runtime?.coordination?.can_reconcile !== true || !byId('dc-reconcile-confirm').checked;
    byId('dc-record-fields').disabled = busy || !learningKnown || isRecording();
    byId('dc-scope-form').hidden = !!runtime?.execution?.red_team;
    byId('dc-scope-stop').hidden = !runtime?.execution?.red_team;
    byId('dc-scope-stop').disabled = busy;
    byId('dc-record-stop').disabled = stopping;
    dialog.querySelectorAll('[data-mutate]').forEach(button => { button.disabled = busy || button.dataset.blocked === 'true'; });
    dialog.querySelectorAll('#dc-settings-content :is(input,select,button)').forEach(control => { control.disabled = busy || control.dataset.keepDisabled === 'true'; });
    syncContextControls();
    const install = byId('dc-draft-install');
    if(install) install.disabled = busy || !byId('dc-draft-agree').checked || installed.has(draftId);
  }
  function selectTab(name, focus = false) {
    tab = name;
    for(const key of tabs) {
      byId('dc-' + key).hidden = key !== name;
      byId('dc-tab-' + key).setAttribute('aria-selected', String(key === name));
      byId('dc-tab-' + key).tabIndex = key === name ? 0 : -1;
    }
    dialog.querySelector('.dc-scroll').scrollTop = 0;
    if(focus) byId('dc-tab-' + name).focus();
    refresh();
  }
  function open(name = tab, source = opener) {
    returnFocus = source;
    dialog.hidden = false; dialog.setAttribute('open', '');
    window.dispatchEvent(new CustomEvent('dream:settings-visible'));
    selectTab(name, true);
    if(name !== 'runtime' && !runtime) loadRuntime();
    schedulePoll();
  }
  function refresh() { return tab === 'accounts' ? window.dispatchEvent(new CustomEvent('dream:accounts-open')) : tab === 'sandman' ? window.dispatchEvent(new CustomEvent('dream:sandman-open')) : tab === 'runtime' ? loadRuntime() : tab === 'extensions' ? loadExtensions() : tab === 'analytics' ? loadAnalytics() : tab === 'settings' ? Promise.all([loadRuntime(), loadSettings()]) : loadLearning(); }
  opener.onclick = () => open(); recording.onclick = () => open('learn', recording);
  window.addEventListener('dream:settings-open', event => open(['accounts', 'sandman', 'extensions'].includes(event.detail?.section) ? event.detail.section : 'settings', byId(event.detail?.source) || byId('dream-nav-settings') || opener));
  function hide() { dialog.hidden = true; dialog.removeAttribute('open'); schedulePoll(); }
  function close() { hide(); window.dispatchEvent(new CustomEvent('dream:settings-close')); if(returnFocus?.isConnected) returnFocus.focus(); }
  byId('dc-close').onclick = close;
  window.addEventListener('dream:view', event => { if(event.detail?.view !== 'settings') hide(); });
  // Escape returns to the prior workspace without discarding form edits.
  document.addEventListener('keydown', event => {
    if(dialog.open && event.key === 'Escape' && !document.querySelector('dialog[open]')) {
      event.preventDefault(); event.stopPropagation(); close();
    }
  }, true);
  byId('dc-dismiss').onclick = () => { byId('dc-feedback').hidden = true; byId('dc-tab-' + tab).focus(); };
  byId('dc-refresh').onclick = () => { if(!busy) refresh(); };
  for(const name of tabs) byId('dc-tab-' + name).onclick = () => selectTab(name);
  dialog.querySelector('[role=tablist]').addEventListener('keydown', event => {
    if(event.target.getAttribute('role') !== 'tab') return;
    const at = tabs.indexOf(event.target.id.replace('dc-tab-','')), n = tabs.length;
    const next = {ArrowRight:(at+1)%n,ArrowLeft:(at+n-1)%n,Home:0,End:n-1}[event.key];
    if(next !== undefined) { event.preventDefault(); selectTab(tabs[next], true); }
  });

  async function loadAnalytics() {
    if(loading.analytics) return loading.analytics;
    loading.analytics = (async () => {
      try {
        const data = await api('/api/analytics');
        if(data.version !== 1 || !data.totals || !Array.isArray(data.rows) ||
          !['top_used','high_failures','never_observed'].every(key => Array.isArray(data[key]))) {
          throw new Error('Activity data was incomplete. Refresh to try again.');
        }
        analytics = data; state('dc-analytics-state', ''); renderAnalytics();
      } catch(error) {
        byId('dc-analytics-content').hidden = true;
        state('dc-analytics-state', error.message, loadAnalytics);
      } finally { delete loading.analytics; }
    })();
    return loading.analytics;
  }
  function renderAnalytics() {
    const data = analytics, box = byId('dc-analytics-content'), totals = data.totals;
    const count = value => Number.isSafeInteger(value) && value >= 0 ? number(value) : 'Not reported';
    const summary = [['attempted','Attempts'],['completed','Completed'],['failed','Confirmed failures'],['blocked','Blocked'],['cancelled','Cancelled'],['unconfirmed','Unconfirmed']];
    const table = (rows, empty, usage = false) => rows.length ? `<div class="dc-health-table-wrap"><table class="dc-health-table"><thead><tr><th scope="col">Capability</th><th scope="col">Observed activity</th><th scope="col">Assessment</th></tr></thead><tbody>${rows.slice(0,20).map(row => {
      const c = row.counts || {};
      const counts = usage && row.kind === 'skill' ? `${count(c.opened)} opened · ${count(c.file_read)} file reads` : `${count(c.attempted)} attempts · ${count(c.completed)} completed · ${count(c.failed)} failed`;
      const severity = ['critical','warning','info','none'].includes(row.severity) ? row.severity : 'none';
      const assessment = row.history === 'unavailable' ? 'History unavailable' : row.history === 'not_observed' ? 'No recorded activity' : row.reason || 'No failure flag';
      return `<tr><th scope="row">${esc(row.name || row.id)}<small>${esc(row.kind)}</small></th><td>${counts}<small>${count(c.blocked)} blocked · ${count(c.cancelled)} cancelled · ${count(row.unconfirmed)} unconfirmed</small></td><td><span class="dc-health-severity" data-severity="${severity}">${severity === 'critical' ? 'Critical: ' : severity === 'warning' ? 'Review: ' : ''}${esc(assessment)}</span>${row.last_observed_at ? `<small>Last event ${esc(row.last_observed_at)}</small>` : ''}</td></tr>`;
    }).join('')}</tbody></table></div>` : `<p class="dc-help">${esc(empty)}</p>`;
    box.innerHTML = `<dl class="dc-health-totals">${summary.map(([key,label]) => `<div><dt>${label}</dt><dd>${count(totals[key])}</dd></div>`).join('')}</dl>
      <p class="dc-help">Execution totals count tools once. Blocked, cancelled and unconfirmed attempts are separate from confirmed failures. Missing history does not prove a capability is broken.</p>
      <section class="dc-section"><h3>High confirmed failures</h3>${table(data.high_failures,'No high confirmed failure rates were identified in the available history.')}</section>
      <section class="dc-section"><h3>Most used</h3>${table(data.top_used,'No recorded activity yet.',true)}</section>
      <section class="dc-section"><h3>Never observed</h3><p class="dc-help">These capabilities have no recorded use in the available history.</p>${data.never_observed.length ? `<ul class="dc-health-unused">${data.never_observed.slice(0,20).map(row => `<li>${esc(row.name || row.id)} <small>${esc(row.kind)}</small></li>`).join('')}</ul>` : '<p class="dc-help">None reported.</p>'}</section>
      <details class="dc-health-notes"><summary>History coverage and limitations</summary><p>${count(totals.observed)} observed capabilities · ${count(totals.not_observed)} without recorded activity</p>${[...(data.warnings || []),...(data.limitations || [])].map(text => `<p>${esc(text)}</p>`).join('')}${data.truncated ? '<p>The catalog exceeds the reporting limit. This dashboard shows a bounded sample.</p>' : ''}</details>`;
    box.hidden = false;
  }

  async function loadRuntime() {
    if(loading.runtime) return loading.runtime;
    loading.runtime = (async () => {
      const readRevision = revision, epoch = settingsEpoch, scope = browserScope();
      try {
        const data = await api('/api/runtime');
        if(readRevision !== revision || epoch !== settingsEpoch || scope !== browserScope()) return;
        contextStatus = data.context_settings || {window:data.context?.window ?? data.profile?.context_limit, source:'Reported session limit', capacity:null, can_apply:false, reason:data.available === false ? 'Start a conversation to apply a context limit.' : 'This session does not support changing context here. Save a default for the next chat.'};
        renderContextStatus();
        if(data.available === false || !data.profile) { runtime = null; state('dc-runtime-state', 'Runtime controls are unavailable until an engine session is running.'); byId('dc-runtime-content').hidden = true; return; }
        runtime = data; state('dc-runtime-state', ''); byId('dc-runtime-content').hidden = false;
        renderRuntime();
      } catch(error) { if(readRevision === revision && epoch === settingsEpoch && scope === browserScope()) { state('dc-runtime-state', error.message, loadRuntime); contextStatus = {...contextStatus,can_apply:false,reason:error.message}; renderContextStatus(); } }
      finally { if(epoch === settingsEpoch) delete loading.runtime; }
    })();
    return loading.runtime;
  }
  function renderRuntime() {
    const r = runtime, p = r.profile, c = r.context, run = r.run;
    renderPerformance(); renderCapabilities(); renderActiveSettings(); renderRunBudget(run);
    const context = c ? `${number(c.input_tokens)} / ${number(c.window)}` : 'Not reported';
    const percent = value => Math.max(0, Math.min(100, 100 * value / c.window));
    byId('dc-session').innerHTML = `
      <div class="dc-row"><div class="dc-grow"><span class="dc-kicker">Current session · ${esc(r.provider)}</span><div class="dc-model">${esc(r.model || 'Model not reported')}</div></div><span class="dc-pill dc-on">${esc(p.name)}</span></div>
      <div class="dc-subtitle dc-path">${esc(r.workspace)}</div>
      <details id="dc-runtime-build"><summary>Dream version · ${esc(r.runtime_identity?.version || 'Not reported')}</summary>
        ${r.runtime_identity ? `<dl class="dc-meta"><dt>Process</dt><dd>${esc(r.runtime_identity.pid)}</dd><dt>Started importing Dream</dt><dd>${esc(r.runtime_identity.imported_at)}</dd><dt>Startup source</dt><dd>${esc(r.runtime_identity.startup_source_id || 'Unavailable')}</dd><dt>Selected source changed</dt><dd>${r.runtime_identity.source_changed === true ? 'Yes' : r.runtime_identity.source_changed === false ? 'No' : 'Unknown'}</dd></dl><p class="dc-help">${esc(r.runtime_identity.restart_guidance)}</p><p class="dc-help">${esc(r.runtime_identity.scope)}</p>` : '<p class="dc-help">This session does not report its running source identity.</p>'}
      </details>
      <dl class="dc-stats"><div><dt>Context input${c ? ' · est.' : ''}</dt><dd>${esc(context)}</dd></div><div><dt>Output reserve</dt><dd>${number(c?.output ?? p.output_tokens)} <small>tokens</small></dd></div></dl>
      ${c && c.window > 0 ? `<div class="dc-budget" aria-hidden="true"><span class="dc-input" style="width:${percent(c.input_tokens)}%"></span><span class="dc-output" style="width:${percent(c.output)}%"></span></div><p class="dc-help">${esc(c.method || 'Estimated context accounting')} · ${number(c.remaining)} tokens remaining after output and margin.</p>` : `<p class="dc-help">Context is owned by ${esc(r.context_owner || 'the provider')}. A live breakdown is not available.</p>`}
      ${run ? `<details><summary>Observed turn usage · ${number(run.tools)} tools · ${number(run.failures)} failures</summary><dl class="dc-meta"><dt>Input tokens</dt><dd>${number(run.prompt_tokens)}</dd><dt>Output tokens</dt><dd>${number(run.output_tokens)}</dd><dt>Cached tokens</dt><dd>${number(run.cached_tokens)}</dd></dl><p class="dc-help">Runtime observations describe execution, not verified task outcomes.</p></details>` : '<p class="dc-help">No turn usage reported yet.</p>'}`;
    // Once Settings owns the defaults, runtime metadata must not revive a
    // stale form after a failed read or overwrite a confirmed profile save.
    if(!settingsView && !profileEdited && !profileSaved) {
      const saved = r.settings;
      if(saved) profileDefaultKnown = true;
      byId('dc-profile').value = saved?.profile || p.name;
      for(const key of overrideKeys) byId('dc-' + key).value = saved?.overrides?.[key] ?? '';
      byId('dc-vision').value = typeof saved?.overrides?.vision === 'boolean' ? String(saved.overrides.vision) : 'auto';
      byId('dc-profile-note').textContent = saved ? `Saved preference: ${saved.profile || 'auto'}.` : 'Saved preferences are not reported by this session. Choose a profile to replace them.';
    }
    const scope = r.execution || {};
    scopeDeadline = typeof scope.remaining_seconds === 'number' ? Date.now() + Math.max(0, scope.remaining_seconds) * 1000 : null;
    updateScope(); syncDisabled();
    byId('dc-analysis-note').textContent = `Model analysis is optional. Analyze queues a request with ${r.provider}${r.model ? ' / ' + r.model : ''} to inspect frames and draft instructions. Extracting frames does not request analysis.`;
  }
  function renderRunBudget(run) {
    const panel = byId('dc-run-budget');
    const unlimited = run?.max_active_s === null && run?.remaining_active_s === null;
    if(!run || (!unlimited && (typeof run.remaining_active_s !== 'number' || !Number.isFinite(run.remaining_active_s)))) {
      panel.innerHTML = '<h3>Runtime budget</h3><p class="dc-help">Remaining runtime budget is not reported by this session.</p>';
      return;
    }
    const duration = value => {
      if(typeof value !== 'number' || !Number.isFinite(value) || value < 0) return 'Not reported';
      const seconds = Math.ceil(value), hours = Math.floor(seconds / 3600), minutes = Math.floor(seconds % 3600 / 60);
      return (hours ? hours + 'h ' : '') + (hours || minutes ? minutes + 'm ' : '') + seconds % 60 + 's';
    };
    const state = run.finished ? 'Last turn · clock stopped' : run.approval_pending ? 'Waiting for approval · active clock paused' : 'Current turn';
    panel.innerHTML = `<h3>Runtime budget</h3><p class="dc-help">${state}</p>
      <dl class="dc-meta"><dt>Active work remaining</dt><dd>${unlimited ? 'Unlimited' : duration(run.remaining_active_s)}</dd>
      <dt>Active time used / limit</dt><dd>${duration(run.active_elapsed_s)} / ${unlimited ? 'Unlimited' : duration(run.max_active_s)}</dd>
      <dt>Approval waiting</dt><dd>${duration(run.approval_wait_s)}</dd>
      <dt>Total elapsed</dt><dd>${duration(run.elapsed_s)}</dd>
      <dt>Total wall-time limit</dt><dd>${run.max_wall_s == null ? 'Separate limit not configured' : duration(run.max_wall_s)}</dd>
      ${run.max_wall_s == null ? '' : `<dt>Wall time remaining</dt><dd>${duration(run.remaining_wall_s)}</dd>`}</dl>
      <p class="dc-help">Latest server snapshot. Approval waiting is excluded from active time. Token and tool limits are separate. Refreshes while Runtime controls are open.</p>`;
  }
  function renderCapabilities() {
    const caps = runtime?.capabilities || {};
    const labels = {tool_calling:'Tool calling', vision:'Image input', context_tokens:'Context tokens', reasoning_levels:'Reasoning levels', concurrency:'Server concurrency', cancellation:'Server cancellation'};
    byId('dc-capability-facts').innerHTML = Object.entries(labels).map(([key,label]) => {
      const fact = caps[key], known = fact?.known === true;
      const value = !known ? 'Unknown' : typeof fact.value === 'boolean' ? (fact.value ? 'Supported' : 'Unsupported') : Array.isArray(fact.value) ? (fact.value.join(', ') || 'None reported') : String(fact.value);
      return `<dt>${esc(label)}</dt><dd>${esc(value)} <small>${esc(fact?.source || 'unreported')}</small></dd>`;
    }).join('');
    byId('dc-capability-configured').textContent = 'Configured limits: ' + (Object.entries(caps.configured || {}).map(([key,value]) => key.replaceAll('_',' ') + ' ' + value).join(' · ') || 'not reported');
    byId('dc-capability-warnings').textContent = (caps.warnings || []).join(' · ');
    const coordination = runtime?.coordination || {};
    const current = coordination.request_id || '';
    const form = byId('dc-reconcile-form');
    if(form.dataset.requestId !== current || coordination.can_reconcile !== true) byId('dc-reconcile-confirm').checked = false;
    form.dataset.requestId = current;
    form.hidden = coordination.can_reconcile !== true || !current;
    // DREAM-151: an engine with lanes has several slots; say how many run and how many a cut-off request left.
    const lanes = Number.isInteger(coordination.slots) && coordination.slots > 1 ? ` · lanes: ${coordination.running ?? 0} of ${coordination.slots} running${coordination.left_over ? ', ' + coordination.left_over + ' left over' : ''}` : '';
    byId('dc-coordination-status').textContent = coordination.enabled === true ?
      `State: ${coordination.state || 'unknown'}${current ? ' · request ' + current : ''}${coordination.waiting ? ' · waiting requests ' + coordination.waiting : ''}${lanes}. ${coordination.reason || ''}` :
      coordination.reason || 'Local coordination is unavailable for this adapter.';
    syncDisabled();
  }
  function renderActiveSettings() {
    const status = runtime?.generation_settings, box = byId('dc-active-settings');
    if(status?.available !== true) {
      box.innerHTML = '<h3>Active settings</h3><p class="dc-help">' + esc(status?.reason || 'Settings are not reported by this session.') + '</p>';
      return;
    }
    const table = rows => '<dl class="dc-meta">' + (Array.isArray(rows) ? rows.slice(0,32) : []).map(row => {
      const value = row?.known !== true ? 'Unknown' : typeof row.value === 'boolean' ? (row.value ? 'On' : 'Off') :
        typeof row.value === 'number' && Number.isFinite(row.value) ? row.value.toLocaleString(undefined,{maximumFractionDigits:8}) : String(row.value ?? 'Unknown').slice(0,80);
      return `<dt>${esc(String(row.label || '').slice(0,80))}</dt><dd>${esc(value)} <small>${esc(String(row.source || '').slice(0,160))}</small></dd>`;
    }).join('') + '</dl>';
    box.innerHTML = `<h3>Active settings</h3><p class="dc-help">${esc(status.note || 'Read-only request settings. Actual admission may reduce the output allowance.')}</p>
      ${table(status.summary)}<details><summary>Sampling and session launch options</summary>${table(status.sampling)}${table(status.launch)}</details>
      <details><summary>Last prepared turn and admission</summary><h4>Last prepared turn selection</h4>${table(status.last_prepared_turn)}
      <h4>Last admission calculation</h4><p class="dc-help">This calculation may describe a refused request. It is not a live generation snapshot.</p>${table(status.last_admission)}</details>`;
  }
  byId('dc-reconcile-confirm').onchange = syncDisabled;
  byId('dc-reconcile-form').onsubmit = event => {
    event.preventDefault();
    const requestId = byId('dc-reconcile-form').dataset.requestId;
    if(!byId('dc-reconcile-confirm').checked || runtime?.coordination?.can_reconcile !== true || !requestId) return;
    change({action:'reconcile_local_request',request_id:requestId,confirmed_idle:true}, 'Reconciling local request', async () => {
      byId('dc-reconcile-confirm').checked = false;
      await loadRuntime();
      feedback('Reconciliation accepted. Current coordination status is shown above.');
    });
  };
  function performanceImpact(mode) {
    return `${number(mode.output_tokens)} output tokens · reasoning: ${mode.reasoning_effort == null ? 'provider default' : mode.reasoning_effort}`;
  }
  function renderPerformance() {
    const status = runtime?.performance, select = byId('dc-performance-mode');
    const supported = status?.supported === true && Array.isArray(status.modes);
    byId('dc-performance-current').textContent = supported ? (status.modes.find(mode => mode.name === status.current)?.label || 'Custom') : 'Unavailable';
    byId('dc-performance-state').textContent = supported ?
      `Selected for next user turn: ${performanceImpact(status.effective || {})}.${status.reasoning_supported === false ? ' Output-only modes; this model has not reported supported reasoning levels.' : ''}` :
      status?.reason || 'Performance modes are unavailable for this adapter. Generation settings remain with the provider.';
    if(!supported) { byId('dc-performance-preview').textContent = ''; return; }
    const draft = performanceEdited ? select.value : status.current;
    select.innerHTML = status.modes.map(mode => `<option value="${esc(mode.name)}">${esc(mode.label)}${mode.name === 'custom' ? ' · original session settings' : ''}</option>`).join('');
    select.value = status.modes.some(mode => mode.name === draft) ? draft : status.current;
    previewPerformance();
  }
  function previewPerformance() {
    const mode = runtime?.performance?.modes?.find(mode => mode.name === byId('dc-performance-mode').value);
    byId('dc-performance-preview').textContent = mode ? `${mode.description} ${performanceImpact(mode)}.` : '';
  }
  byId('dc-performance-mode').onchange = () => { performanceEdited = true; previewPerformance(); };
  byId('dc-performance-form').onsubmit = event => {
    event.preventDefault();
    if(runtime?.performance?.supported !== true) return;
    const mode = byId('dc-performance-mode').value;
    change({action:'performance',mode}, 'Applying performance mode', async result => {
      if(result?.supported !== true || result.current !== mode || !Array.isArray(result.modes)) throw new Error('Studio did not confirm the selected mode. Refresh to check its state.');
      runtime = {...runtime,performance:result}; performanceEdited = false; renderPerformance();
      feedback(`${result.modes.find(row => row.name === mode)?.label || mode} selected for your next user turn. The current turn keeps its settings.`);
    });
  };
  function updateScope() {
    const raw = runtime?.execution;
    const scope = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
    const check = scope.checked === false ? 'No saved check' :
      (scope.checked === true || !Object.hasOwn(scope, 'checked')) && scope.available === true ? 'Saved check passed' :
      scope.checked === true && scope.available === false ? 'Saved check unavailable' : 'Check status unreported';
    const redTeam = scope.red_team === true;
    byId('dc-scope-badge').textContent = redTeam ? 'Scoped exercise' : check;
    const remaining = scopeDeadline === null ? null : Math.max(0, Math.ceil((scopeDeadline - Date.now()) / 1000));
    const targets = Array.isArray(scope.targets) ? scope.targets.filter(target => typeof target === 'string') : [];
    const exercise = redTeam ?
      `${targets.join(', ') || 'Target not reported'} · ${remaining === null ? 'Expiry is enforced by the engine; countdown unavailable.' : remaining > 0 ? `Expires in ${Math.ceil(remaining / 60)} min.` : 'Scope expired. End the exercise to restore the default scope.'} ` :
      'No red-team exercise is enabled. ';
    const reason = typeof scope.reason === 'string' && scope.reason ? ` ${scope.reason}` : '';
    byId('dc-scope-status').textContent = exercise + `${check}.${reason} ` +
      'Saved shell check from startup, a scope change, or native-shell recovery. Commands recheck when called. ' +
      'JavaScript runtime readiness is not reported here; scripts check it when called.';
  }
  byId('dc-profile-form').addEventListener('input', () => { profileEdited = true; });
  byId('dc-profile-form').onsubmit = event => {
    event.preventDefault();
    if(!profileDefaultKnown || busy) return;
    // Only this form's fields: the server merges them into the file as it is now, so a limit saved meanwhile in the
    // Settings tab is kept (this form's copy of the saved limits can be older than the file).
    const overrides = {}, replace = [...overrideKeys, 'vision'];
    for(const key of overrideKeys) {
      const value = byId('dc-' + key).value.trim();
      if(value !== '') overrides[key] = Number(value);
    }
    if(byId('dc-vision').value !== 'auto') overrides.vision = byId('dc-vision').value === 'true';
    const profile = byId('dc-profile').value;
    change({action:'profile',profile,overrides,replace}, 'Saving profile', async () => {
      const epoch = settingsEpoch, scope = browserScope();
      profileSaved = true; profileEdited = false;
      preserveSettingsDraft();
      // The profile changes inherited defaults. Wait out an older read, then
      // fetch its new projection without discarding other unsaved fields.
      if(loading.settings) await loading.settings;
      if(epoch !== settingsEpoch || scope !== browserScope()) return;
      await loadSettings();
      if(epoch !== settingsEpoch || scope !== browserScope()) return;
      byId('dc-profile-note').textContent = `Saved for new sessions: ${profile}.`;
      feedback(`Saved ${profile} for new sessions.${runtime?.profile ? ' This session remains ' + runtime.profile.name + '.' : ' These defaults will apply when you start a chat.'}`);
    });
  };
  byId('dc-scope-form').onsubmit = event => {
    event.preventDefault();
    change({action:'red_team',enabled:true,target:byId('dc-target').value.trim(),minutes:Number(byId('dc-minutes').value)}, 'Enabling scoped exercise', async () => { await loadRuntime(); feedback('Scoped exercise enabled. The target and expiry are shown under Execution scope.'); });
  };
  byId('dc-scope-stop').onclick = () => change({action:'red_team',enabled:false}, 'Ending scoped exercise', async () => { await loadRuntime(); feedback('Scoped exercise ended.'); });

  async function loadExtensions() {
    if(loading.extensions) return loading.extensions;
    const read = ++extensionRead, epoch = settingsEpoch, scope = browserScope(), readRevision = revision;
    const current = () => read === extensionRead && epoch === settingsEpoch && scope === browserScope() && readRevision === revision;
    loading.extensions = (async () => {
      try {
        const [catalog, live, presets] = await Promise.allSettled([api('/api/extensions'), api('/api/runtime'), api('/api/presets')]);
        if(!current()) return;
        if(catalog.status !== 'fulfilled') throw catalog.reason;
        if(!Array.isArray(catalog.value.extensions)) throw new Error('Studio returned an unreadable extension catalog.');
        extensions = catalog.value;
        const mcp = live.status === 'fulfilled' ? live.value.mcp : null;
        extensionRuntime = mcp && typeof mcp.session_id === 'string' && mcp.session_id &&
          mcp.session_id === window.DREAM_SESSION?.session_id && Array.isArray(mcp.servers) ? mcp : null;
        extensionPresets = presets.status === 'fulfilled' && Array.isArray(presets.value.presets) ? presets.value : null;
        state('dc-ext-state', ''); renderExtensions();
      } catch(error) { if(current()) state('dc-ext-state', error.message, loadExtensions); }
      finally { if(read === extensionRead) delete loading.extensions; }
    })(); return loading.extensions;
  }
  const folded = value => String(value || '').toLowerCase();
  function savedMcpIncluded(row) {
    if(!extensionPresets) return null;
    if(extensionPresets.active === 'Default') return true;
    const preset = extensionPresets.presets.find(item => item.name === extensionPresets.active);
    if(!Array.isArray(preset?.items?.mcp) || !Array.isArray(preset?.items?.plugins)) return null;
    return preset.items.mcp.some(name => folded(name) === folded(row.name)) ||
      !!row.parent && preset.items.plugins.some(name => folded(name) === folded(row.parent.replace(/^plugin:/, '')));
  }
  function mcpAvailability(row, index) {
    if(row.kind !== 'mcp') return '';
    const live = extensionRuntime?.servers.find(server => folded(server.name) === folded(row.name));
    const labels = {connected:'Connected this session',failed:'Connection failed',disabled:'Disabled for this session',
      excluded:'Excluded by this session’s preset',not_loaded:'Not loaded in this session',disconnected:'Disconnected',
      unavailable:'Connected; no tools available in this session'};
    const status = labels[live?.state] || 'Session availability not verified';
    const count = value => Number.isInteger(value) && value >= 0 ? number(value) : 'Not reported';
    const included = savedMcpIncluded(row), preset = extensionPresets?.active;
    const canInclude = included === false && preset && preset !== 'Default' && typeof extensionPresets.sha256 === 'string';
    const reason = typeof live?.reason === 'string' ? live.reason.replace(/[\x00-\x1f\x7f]/g, ' ').slice(0,240) : '';
    return `<section class="dc-mcp-status" aria-label="${esc(row.name)} availability">
      <dl class="dc-meta"><dt>Preference</dt><dd>${row.enabled ? 'Enabled' : 'Disabled'} · saved configuration</dd>
      <dt>This session</dt><dd>${esc(status)}${extensionRuntime?.preset ? ' · preset: ' + esc(extensionRuntime.preset) : ''}</dd>
      <dt>Tools</dt><dd>${live ? `${count(live.available_count)} available · ${count(live.discovered_count)} discovered` : 'Availability not reported'}</dd>
      <dt>New sessions</dt><dd>${preset ? `Preset: ${esc(preset)} · ${included === true ? 'included' : included === false ? 'excluded' : 'selection unverified'}` : 'Saved preset unavailable; refresh to check'}</dd></dl>
      ${reason ? `<p>${esc(reason)}</p>` : ''}
      ${!extensionRuntime ? '<p>Connection status is unavailable. On is a saved preference, not proof that this session can use the server.</p>' : ''}
      ${included === true && live?.state === 'excluded' ? '<p>Saved inclusion applies to a new session. This session still excludes the server.</p>' : ''}
      ${canInclude ? `<div class="dc-actions"><button type="button" data-mcp-include="${index}" data-mutate>Include in ${esc(preset)}</button></div><p>Includes this server for new sessions using that preset. The current session is unchanged.${row.enabled ? '' : ' Enable its saved preference too before starting a new session.'}</p>` : ''}
      ${live?.state === 'connected' && Array.isArray(live.tools) && live.tools.length ? `<details><summary>Available tool names</summary><p>${esc(live.tools.filter(name => typeof name === 'string').slice(0,200).join(', '))}</p></details>` : ''}
    </section>`;
  }
  async function includeMcp(row) {
    if(busy || savedMcpIncluded(row) !== false || !extensionPresets || extensionPresets.active === 'Default') return;
    const epoch = settingsEpoch, scope = browserScope(), preset = extensionPresets.active, sha256 = extensionPresets.sha256;
    busy = true; revision++; syncDisabled();
    try {
      const result = await api('/api/presets', {op:'assign',preset,kind:'mcp',item:row.name,on:true,sha256}, true);
      if(epoch !== settingsEpoch || scope !== browserScope()) return;
      if(!Array.isArray(result?.presets) || !result.presets.find(item => item.name === preset)?.items?.mcp?.some(name => folded(name) === folded(row.name)))
        throw new Error('Studio did not confirm preset inclusion. Refresh before trying again.');
      extensionPresets = result; renderExtensions();
      feedback(`${row.name} included in ${preset} for new sessions. This session is unchanged.${row.enabled ? '' : ' Enable the server preference before starting a new session.'}`);
      window.dispatchEvent(new CustomEvent('dream:presets', {detail:'extensions'}));
    } catch(error) {
      if(epoch === settingsEpoch && scope === browserScope()) feedback(error.message + ' Refresh the catalog before retrying.', true);
    } finally {
      if(epoch === settingsEpoch && scope === browserScope()) { busy = false; syncDisabled(); byId('dc-ext-search').focus(); }
    }
  }
  const extensionToolGroups = {rea:'REA tools', 'understand-anything':'Understand Anything tools'};
  const openToolGroups = new Set();
  function extensionToolGroup(row) {
    if(row.kind !== 'tool') return null;
    const name = folded(row.name), id = folded(row.id).replace(/^tool:/, '');
    const provider = value => value.includes('__') ? value.split('__', 1)[0].replaceAll('_', '-') : '';
    const owners = [provider(name), provider(id), ...[row.owner, row.parent].map(value => folded(value).replace(/^(mcp|plugin):/, ''))];
    if(owners.includes('rea')) return 'rea';
    if(name === 'project_outline' || owners.some(owner => owner === 'understand-anything' || owner.startsWith('plugin/understand-anything/')))
      return 'understand-anything';
    return null;
  }
  function renderExtensions() {
    if(!extensions) return;
    const data = extensions, term = byId('dc-ext-search').value.toLowerCase().trim(), kind = byId('dc-ext-kind').value;
    const kinds = {plugin:'Plugins',mcp:'MCP',hook:'Hooks',tool:'Tools'};
    byId('dc-ext-counts').innerHTML = Object.entries(data.counts || {}).filter(([kind]) => kind !== 'skill').map(([k, v]) => `<span><b>${number(v.enabled)}/${number(v.total)}</b> ${esc(kinds[k] || k)} ${k === 'mcp' ? 'enabled' : 'on'}</span>`).join('');
    const warnings = byId('dc-ext-warnings'); warnings.hidden = !data.warnings?.length;
    warnings.innerHTML = data.warnings?.length ? `<details class="dc-notice dc-warning"><summary>${data.warnings.length} catalog warning${data.warnings.length === 1 ? '' : 's'}</summary>${data.warnings.map(w => `<p>${esc(w)}</p>`).join('')}</details>` : '';
    byId('dc-usage-note').textContent = data.usage_note || 'Usage counts cover observed runtime events only. Absent history means not observed.';
    const rows = data.extensions.filter(row => row.kind !== 'skill' && (kind === 'all' || row.kind === kind) && (!term ||
      [row.name, row.id, row.description, extensionToolGroup(row), extensionToolGroups[extensionToolGroup(row)], ...(row.capabilities || [])].join(' ').toLowerCase().includes(term)));
    const list = byId('dc-ext-list');
    const card = (row, index) => {
      const parent = data.extensions.find(item => item.id === row.parent);
      const untrustedModule = row.provenance === 'python-tool-module' && row.trust_state !== 'trusted';
      const blocked = untrustedModule || !!row.blocked_by || (row.kind === 'hook' && !row.enabled) || row.installed === false || (parent && !parent.enabled && !row.enabled);
      const reviewHook = row.kind === 'hook' && !row.enabled && Array.isArray(row.command) && row.command.length > 0 && row.command.every(v => typeof v === 'string') && typeof row.cwd === 'string' && row.cwd.length > 0 && Array.isArray(row.events) && row.events.length > 0 && ['gate','observe'].includes(row.mode) && typeof row.timeout_s === 'number' && Number.isFinite(row.timeout_s) && row.timeout_s > 0;
      const cli = 'dream extensions enable ' + "'" + row.id.replaceAll("'", "'\\''") + "' --trust";
      const count = Object.entries(row.usage?.counts || {}).map(([name, n]) => `${number(n)} ${name.replaceAll('_',' ')}`).join(' · ');
      const observed = row.usage?.state === 'unavailable' ? 'Usage unavailable' : count || 'No observed events';
      const note = untrustedModule ? `Python import blocked: source trust ${row.trust_state || 'unavailable'}. Review the source and approve its exact SHA-256 through the operator controls. Configured ${row.configured_enabled ? 'on' : 'off'}; enabling alone does not trust code.` :
        row.blocked_by ? `Unavailable until module ${row.blocked_by} is enabled and its source is reviewed.` :
        row.kind === 'hook' && !row.enabled ? reviewHook ? 'Review and trust this executable hook below to enable it.' : `Hook metadata is unavailable. Inspect its registration, then use: ${cli}` :
        row.installed === false ? 'Saved override only; this extension is not installed.' : parent && !parent.enabled ? `Parent ${parent.name} is off. Enable it first.` :
        row.operation_unverified ? `Saved override: ${row.override ? 'on' : 'off'}. Dream has not discovered this operation in the current runtime.` :
        typeof row.override === 'boolean' ? `Saved override: ${row.override ? 'on' : 'off'}.` : `Default: ${row.default_enabled ? 'on' : 'off'}.`;
      return `<article class="dc-extension" data-extension="${esc(row.id)}"><div class="dc-row"><div class="dc-grow"><h4>${esc(row.name)}</h4><span class="dc-subtitle">${esc(kinds[row.kind] || row.kind)}${row.portable ? ' · portable' : ''}${row.version ? ' · ' + esc(row.version) : ''}</span></div><button class="dc-switch" role="switch" aria-checked="${!!row.enabled}" aria-label="${esc(row.name)} enabled" aria-describedby="dc-ext-note-${index}" data-index="${index}" data-mutate data-blocked="${!!blocked}"><i aria-hidden="true"></i><span>${row.enabled ? 'On' : 'Off'}</span></button></div>
        ${row.description ? `<p>${esc(row.description)}</p>` : ''}<span class="dc-help" id="dc-ext-note-${index}">${esc(note)}</span>
        ${mcpAvailability(row, index)}
        ${row.provenance === 'python-tool-module' ? `<div class="dc-actions"><button data-source-index="${index}" aria-expanded="false" aria-controls="dc-module-${index}">Review Python source</button></div><section id="dc-module-${index}" class="dc-module-review" aria-label="${esc(row.name)} source review" hidden></section>` : ''}
        ${reviewHook ? `<details open class="dc-hook-review"><summary>Review executable hook</summary><dl class="dc-meta"><dt>Argv</dt><dd>${esc(JSON.stringify(row.command))}</dd><dt>Directory</dt><dd>${esc(row.cwd)}</dd><dt>Events</dt><dd>${esc(row.events.join(', '))}</dd><dt>Failure mode</dt><dd>${row.mode === 'gate' ? 'Gate · before-tool failures deny execution' : 'Observe · failures are reported; execution continues'}</dd><dt>Timeout</dt><dd>${esc(row.timeout_s)} seconds</dd></dl><p class="dc-help">Trust is bound to the configured command and script fingerprint. This does not grant tool permissions.</p><label class="dc-trust-label"><input type="checkbox" data-trust-index="${index}">I trust ${esc(row.name)} to run this configured command</label></details>` : ''}
        <details><summary>Source & usage · ${esc(observed)}</summary><dl class="dc-meta"><dt>ID</dt><dd>${esc(row.id)}</dd><dt>Source</dt><dd>${esc(row.path || row.source || 'Not reported')}</dd><dt>Provenance</dt><dd>${esc(row.provenance || 'Not reported')}</dd>${row.sha256 ? `<dt>SHA-256</dt><dd>${esc(row.sha256)}</dd>` : ''}${row.trust_error ? `<dt>Trust error</dt><dd>${esc(row.trust_error)}</dd>` : ''}${row.parent ? `<dt>Parent</dt><dd>${esc(row.parent)}</dd>` : ''}${row.capabilities?.length ? `<dt>Capabilities</dt><dd>${esc(row.capabilities.join(', '))}</dd>` : ''}<dt>Observed</dt><dd>${esc(observed)}</dd>${row.usage?.last_observed_at ? `<dt>Last event</dt><dd>${esc(row.usage.last_observed_at)}</dd>` : ''}</dl></details></article>`;
    };
    const groups = new Map(), layout = [];
    rows.forEach((row, index) => {
      const key = extensionToolGroup(row);
      const html = card(row, index);
      if(!key) { layout.push(html); return; }
      if(!groups.has(key)) { groups.set(key, {cards:[], on:0}); layout.push({key}); }
      const bucket = groups.get(key);
      bucket.cards.push(html);
      if(row.enabled) bucket.on++;
    });
    list.innerHTML = layout.length ? layout.map(item => {
      if(typeof item === 'string') return item;
      const {key} = item, {cards, on} = groups.get(key);
      return `<details class="dc-tool-group" data-tool-group="${key}"${term || openToolGroups.has(key) ? ' open' : ''}><summary><strong>${extensionToolGroups[key]}</strong> <span class="dc-tool-count">${number(on)}/${number(cards.length)} on</span></summary><div class="dc-tool-group-items">${cards.join('')}</div></details>`;
    }).join('') : `<div class="dc-empty"><h4>${data.extensions.some(row => row.kind !== 'skill') ? 'No matching capabilities' : 'No extensions reported'}</h4><p>${data.extensions.some(row => row.kind !== 'skill') ? 'Try a different name or choose All types.' : 'Installed plugins and connected tools will appear here.'}</p></div>`;
    list.querySelectorAll('[data-tool-group]').forEach(group => {
      group.ontoggle = () => {
        if(term || !group.isConnected) return; // Search reveals matches without changing the normal view.
        if(group.open) openToolGroups.add(group.dataset.toolGroup);
        else openToolGroups.delete(group.dataset.toolGroup);
      };
    });
    list.querySelectorAll('[data-index]').forEach(button => {
      const row = rows[Number(button.dataset.index)];
      const review = list.querySelector(`[data-trust-index="${button.dataset.index}"]`);
      if(review) review.onchange = () => {
        const parent = data.extensions.find(item => item.id === row.parent);
        button.dataset.blocked = String(!review.checked || row.installed === false || !!(parent && !parent.enabled));
        syncDisabled();
      };
      button.onclick = () => {
        const payload = {action:'extension',id:row.id,enabled:!row.enabled};
        if(row.kind === 'hook' && !row.enabled) {
          if(!review?.checked) return;
          payload.trusted = true;
        }
        change(payload, row.enabled ? 'Disabling extension' : 'Enabling extension', async () => {
          await loadExtensions(); feedback(`${row.name}: ${row.enabled ? 'off' : 'on'} saved.${row.enabled ? '' : ' Start a new session if this capability was not loaded.'}`);
          const replacement = [...list.querySelectorAll('[data-extension]')].find(node => node.dataset.extension === row.id);
          const group = replacement?.closest('[data-tool-group]');
          return group && !group.open ? group.querySelector('summary') : replacement?.querySelector('button');
        });
      };
    });
    list.querySelectorAll('[data-mcp-include]').forEach(button => {
      button.onclick = () => includeMcp(rows[Number(button.dataset.mcpInclude)]);
    });
    list.querySelectorAll('[data-source-index]').forEach(button => {
      button.onclick = () => reviewModule(rows[Number(button.dataset.sourceIndex)], byId('dc-module-' + button.dataset.sourceIndex), button);
    });
    syncDisabled();
  }
  window.addEventListener('dream:presets', event => { if(event.detail !== 'extensions' && dialog.open && tab === 'extensions' && !busy) loadExtensions(); });
  byId('dc-ext-search').oninput = renderExtensions;
  byId('dc-ext-kind').onchange = renderExtensions;

  async function reviewModule(row, box, button) {
    if(busy || button.disabled) return;
    button.disabled = true; button.setAttribute('aria-expanded', 'true');
    box.hidden = false; box.textContent = 'Reading configured source…'; box.setAttribute('aria-busy', 'true');
    try {
      const review = await api('/api/extensions/' + encodeURIComponent(row.id) + '/source');
      if(!box.isConnected) return;
      if(review.id !== row.id || typeof review.path !== 'string' || !review.path ||
        typeof review.sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(review.sha256) ||
        !Number.isInteger(review.size) || review.size < 1 || review.size > 262144 ||
        typeof review.source !== 'string' || !review.source.trim()) {
        throw new Error('Studio did not return a complete source snapshot. Reload source before approving.');
      }
      box.innerHTML = `<h4>Review before import</h4><dl class="dc-meta"><dt>File</dt><dd>${esc(review.path)}</dd><dt>SHA-256</dt><dd class="dc-source-hash">${esc(review.sha256)}</dd><dt>Size</dt><dd>${number(review.size)} bytes</dd></dl>
        <pre tabindex="0" aria-label="Python module source"></pre>
        <p class="dc-help">Approval covers this entry file. Its Python code and dependencies run as trusted host code, outside shell containment. Catalog provenance does not grant permissions.</p>
        <label class="dc-trust-label"><input type="checkbox" data-source-agree>I reviewed this source and trust the displayed SHA-256 snapshot</label>
        <div class="dc-actions"><button class="dc-primary" data-source-trust data-mutate data-blocked="true" disabled>Trust this SHA-256</button></div>
        <p class="dc-help">The configured on/off setting is preserved. Start a new session to load approved code.</p>`;
      box.querySelector('pre').textContent = review.source;
      const agree = box.querySelector('[data-source-agree]'), trust = box.querySelector('[data-source-trust]');
      agree.onchange = () => { trust.dataset.blocked = String(!agree.checked); syncDisabled(); };
      trust.onclick = () => {
        if(busy || !agree.checked || !box.isConnected) return;
        // Every attempt consumes this review. A stale hash or uncertain response
        // requires fetching source again, never silently approving newer bytes.
        agree.checked = false; agree.disabled = true; trust.dataset.blocked = 'true';
        change({action:'module_trust',id:review.id,sha256:review.sha256}, 'Approving source snapshot', async result => {
          if(result?.trusted !== true || result.id !== review.id || result.sha256 !== review.sha256) {
            throw new Error('Studio did not confirm this source hash. Refresh the catalog and review source again.');
          }
          await loadExtensions();
          feedback(`${row.name}: source snapshot trusted. The configured on/off setting was preserved. Start a new session to load approved code.`);
          const replacement = [...byId('dc-ext-list').querySelectorAll('[data-extension]')].find(node => node.dataset.extension === row.id);
          replacement?.querySelector('[data-source-index]')?.focus();
        });
      };
      syncDisabled();
      box.querySelector('pre').focus({preventScroll:true});
    } catch(error) {
      if(box.isConnected) {
        box.replaceChildren();
        const message = document.createElement('p'); message.className = 'dc-notice dc-error';
        message.setAttribute('role', 'alert'); message.textContent = error.message;
        box.appendChild(message);
      }
    } finally {
      button.disabled = false; button.textContent = 'Reload source'; box.removeAttribute('aria-busy');
    }
  }

  async function loadLearning() {
    if(loading.learning) return loading.learning;
    loading.learning = (async () => {
      const readRevision = revision;
      try {
        const data = await api('/api/learning');
        if(readRevision !== revision) return;
        if(!Array.isArray(data.demonstrations)) throw new Error('Studio returned unreadable learning status.');
        learning = data; learningKnown = true; state('dc-learn-state', ''); renderLearning();
      } catch(error) {
        if(readRevision !== revision) return;
        learningKnown = false;
        state('dc-learn-state', error.message, loadLearning);
        if(wasRecording) {
          recording.hidden = false; recording.textContent = 'Check recording'; recording.classList.add('dc-unknown'); recording.title = 'Recording status unknown. Open Learn to retry or stop.';
          byId('dc-active-name').textContent = 'Recording status unknown';
          byId('dc-active-detail').textContent = error.message + ' You can still request Stop.';
        }
        syncDisabled();
      } finally { delete loading.learning; schedulePoll(); }
    })(); return loading.learning;
  }
  function renderLearning() {
    const active = isRecording(), info = learning.active;
    wasRecording = active; recording.hidden = !active; recording.classList.remove('dc-unknown');
    recording.textContent = 'Recording'; recording.title = active ? `Recording ${info.name}. Open Learn to stop.` : '';
    byId('dc-active').hidden = !active;
    if(active) {
      byId('dc-active-name').textContent = info.name || 'Recording demonstration';
      byId('dc-active-detail').textContent = `${Array.isArray(info.region) ? info.region.join(', ') + ' px · ' : ''}Stops after ${info.maximum_seconds ?? 'the requested number of'} seconds.`;
    }
    byId('dc-demo-count').hidden = false; byId('dc-demo-count').textContent = String(learning.demonstrations.length);
    const signature = JSON.stringify([learning.demonstrations,[...queued],[...installed]]);
    if(signature !== demoSignature) { demoSignature = signature; renderDemos(); }
    syncDisabled();
  }
  function renderDemos() {
    const list = byId('dc-demos'), rows = learning.demonstrations;
    list.innerHTML = rows.length ? rows.map((row, index) => {
      const frames = Array.isArray(row.frames) ? row.frames.length : typeof row.frames === 'number' ? row.frames : null;
      const canExtract = ['recorded','ready','draft'].includes(row.status), canAnalyze = ['ready','draft'].includes(row.status), hasDraft = row.status === 'draft';
      if(hasDraft) queued.delete(row.id);
      const status = installed.has(row.id) ? 'Installed · disabled' : queued.has(row.id) ? 'Analysis queued' : row.status || 'Status unavailable';
      return `<article class="dc-demo" data-demo="${esc(row.id)}"><div class="dc-row"><h4 class="dc-grow">${esc(row.name || row.id)}</h4><span class="dc-pill">${esc(status)}</span></div><span class="dc-help">${frames === null ? 'Frame count unavailable' : `${frames} sampled frames`}${row.duration_s ? ` · ${number(row.duration_s)}s` : ''}</span>
        ${row.error ? `<p class="dc-notice dc-error">${esc(row.error)}</p>` : ''}
        <div class="dc-actions"><button data-demo-action="extract" data-index="${index}" data-mutate data-blocked="${!canExtract}">Extract frames</button><button data-demo-action="analyze" data-index="${index}" data-mutate data-blocked="${!canAnalyze || queued.has(row.id)}">Analyze with model</button><button data-demo-action="evidence" data-index="${index}" ${!canAnalyze ? 'disabled' : ''}>Annotate evidence</button><button data-demo-action="review" data-index="${index}" ${!hasDraft ? 'disabled' : ''}>Review skill draft</button></div>
        ${queued.has(row.id) ? '<p class="dc-help">Queued in the terminal session. Refresh for a draft; model analysis is not a verification result.</p>' : ''}
        ${installed.has(row.id) ? `<p class="dc-help">Installed disabled. Enable deliberately in Skills after review.</p><div class="dc-path">${esc(installed.get(row.id))}</div>` : ''}</article>`;
    }).join('') : '<div class="dc-empty"><h4>No demonstrations yet</h4><p>Record a specific workflow or import a video. Nothing is captured or analyzed automatically.</p></div>';
    list.querySelectorAll('[data-demo-action]').forEach(button => {
      const row = rows[Number(button.dataset.index)], action = button.dataset.demoAction;
      button.onclick = () => {
        if(action === 'evidence') { editEvidence(row); return; }
        if(action === 'review') { reviewDraft(row); return; }
        change({action:'learn_' + action,id:row.id}, action === 'extract' ? 'Extracting frames' : 'Queuing model analysis', async result => {
          if(action === 'analyze') { queued.add(row.id); byId('dc-draft').hidden = true; draftId = null; feedback(`Analysis queued${typeof result?.provider === 'string' ? ' with ' + result.provider : ''}. Review the resulting draft before installing.`); }
          else feedback('Frames extracted. Analysis is optional; request it when you are ready.');
          await loadLearning();
        });
      };
    });
    syncDisabled();
  }
  let evidenceRequest = 0;
  async function editEvidence(row) {
    const request = ++evidenceRequest;
    const box = byId('dc-draft'); draftId = row.id; box.hidden = false;
    box.innerHTML = '<p role="status">Loading recording evidence…</p>';
    box.scrollIntoView({block:'nearest'});
    try {
      const path = '/api/learning/' + encodeURIComponent(row.id);
      const data = await api(path + '/evidence');
      if(draftId !== row.id || request !== evidenceRequest) return;
      let selected = null, previewURL = null, previewRequest = 0;
      box.innerHTML = `<h4>Evidence · ${esc(row.name || row.id)}</h4><p class="dc-help">Manual annotations describe this recording. Observed means you saw it; inferred means uncertain. Only check confirmation after verifying the outcome. No keyboard or mouse event log is captured.</p>
        <form id="dc-evidence-form"><fieldset id="dc-evidence-fields"><label>Application<input id="dc-evidence-app" maxlength="200"></label><label>App version<input id="dc-evidence-version" maxlength="100"></label>
        <label>Saved event<select id="dc-evidence-event"><option value="">New event</option></select></label>
        <label>Frame<select id="dc-evidence-frame" required></select></label><img id="dc-evidence-image" alt="Selected recording frame" style="max-width:100%;max-height:260px" hidden>
        <label>Time (seconds)<input id="dc-evidence-time" type="number" min="0" step="0.1" required></label>
        ${['action','target','before','after','outcome'].map(key => `<label>${key[0].toUpperCase()+key.slice(1)}<textarea id="dc-evidence-${key}" maxlength="2000" ${key === 'action' ? 'required' : ''}></textarea></label>`).join('')}
        <label>Evidence basis<select id="dc-evidence-basis"><option value="inferred">Inferred</option><option value="observed">Observed by me</option><option value="user-confirmed">User-confirmed</option></select></label>
        <label><input id="dc-evidence-confirmed" type="checkbox">I verified this outcome</label>
        <div class="dc-actions"><button type="submit">Save event</button><button type="button" id="dc-evidence-new">New event</button></div></fieldset><p id="dc-evidence-status" role="status"></p></form>`;
      const field = key => byId('dc-evidence-' + key);
      field('app').value = data.application; field('version').value = data.app_version;
      field('frame').innerHTML = data.frames.map(f => `<option value="${esc(f.file)}">${esc(f.file)} · ${f.seconds}s</option>`).join('');
      const status = message => { if(draftId === row.id && request === evidenceRequest && field('status')) field('status').textContent = message; };
      function events() {
        field('event').innerHTML = '<option value="">New event</option>' + data.events.map(e => `<option value="${esc(e.id)}">${esc(e.action)} · ${e.seconds}s${e.confirmed ? ' · confirmed' : ''}</option>`).join('');
        field('event').value = selected || '';
      }
      async function preview() {
        const serial = ++previewRequest;
        const frame = data.frames.find(f => f.file === field('frame').value);
        if(!frame) return;
        field('time').value = frame.seconds;
        field('image').hidden = true;
        try {
          const response = await fetch(path + '/' + frame.file, {headers:{'X-Dream-Token':TOKEN}, cache:'no-store'});
          if(!response.ok) throw new Error('Unable to load selected frame');
          const blob = await response.blob();
          if(draftId !== row.id || request !== evidenceRequest || serial !== previewRequest || !field('image')) return;
          if(previewURL) URL.revokeObjectURL(previewURL);
          previewURL = URL.createObjectURL(blob); field('image').src = previewURL; field('image').hidden = false;
          field('image').onload = () => { URL.revokeObjectURL(previewURL); };
        } catch(error) { status(error.message); }
      }
      function selectEvent() {
        selected = field('event').value || null;
        const event = data.events.find(e => e.id === selected);
        for(const key of ['action','target','before','after','outcome']) field(key).value = event?.[key] || '';
        field('basis').value = event?.basis || 'inferred'; field('confirmed').checked = event?.confirmed || false;
        if(event) field('frame').value = event.frame;
        preview();
        if(event) field('time').value = event.seconds;
      }
      events(); preview();
      field('frame').onchange = preview; field('event').onchange = selectEvent;
      field('new').onclick = () => { field('event').value = ''; selectEvent(); };
      field('form').onsubmit = async event => {
        event.preventDefault();
        const fields = field('fields');
        if(fields.disabled) return;
        fields.disabled = true;
        const item = {id:selected || 'event-' + crypto.randomUUID(), frame:field('frame').value,
          seconds:Number(field('time').value), basis:field('basis').value, confirmed:field('confirmed').checked};
        for(const key of ['action','target','before','after','outcome']) item[key] = field(key).value;
        const updated = data.events.filter(e => e.id !== item.id); updated.push(item);
        try {
          const saved = await api(path + '/evidence', {revision:data.revision, application:field('app').value,
            app_version:field('version').value, events:updated});
          if(draftId !== row.id || request !== evidenceRequest || !field('form')) return;
          data.revision = saved.revision; data.events = saved.events; selected = item.id; events();
          status('Saved locally. Model analysis can cite these event IDs. Existing skill drafts keep their earlier evidence until recreated.');
        } catch(error) { status(error.message); }
        finally { fields.disabled = false; }
      };
    } catch(error) { if(draftId === row.id && request === evidenceRequest) box.innerHTML = `<p role="alert">${esc(error.message)}</p>`; }
  }
  async function reviewDraft(row) {
    const request = ++evidenceRequest;
    const box = byId('dc-draft'); draftId = row.id; box.hidden = false;
    box.innerHTML = '<p role="status">Loading skill draft…</p>'; box.scrollIntoView({block:'nearest'});
    try {
      const data = await api('/api/learning/' + encodeURIComponent(row.id) + '/draft');
      if(draftId !== row.id || request !== evidenceRequest) return;
      if(typeof data.body !== 'string' || !data.body.trim()) throw new Error('Studio did not return a reviewable skill draft.');
      box.innerHTML = `<div class="dc-row"><h4 class="dc-grow">Review · ${esc(row.name || row.id)}</h4><button id="dc-draft-close" class="dc-quiet" aria-label="Close skill draft">×</button></div><p class="dc-help">These instructions are a draft. Check the evidence and inferred actions. Installation keeps the skill disabled.</p><pre tabindex="0" aria-label="Skill draft text"></pre>${data.uncertainty ? `<p class="dc-help">Uncertainty: ${esc(data.uncertainty)}</p>` : ''}<label><input id="dc-draft-agree" type="checkbox">I reviewed these instructions</label><div class="dc-actions"><button id="dc-draft-install" class="dc-primary" disabled>Install disabled skill</button></div>`;
      box.querySelector('pre').textContent = data.body;
      byId('dc-draft-agree').onchange = syncDisabled;
      byId('dc-draft-close').onclick = () => { box.hidden = true; draftId = null; byId('dc-tab-learn').focus(); };
      byId('dc-draft-install').onclick = () => change({action:'learn_install',id:row.id}, 'Installing reviewed skill', async result => {
        if(result?.enabled !== false || !result?.path) throw new Error('Studio did not confirm a disabled installation. Refresh Skills to check its state.');
        installed.set(row.id, result.path); feedback('Skill installed disabled. Enable it explicitly from Skills when ready.');
        await loadLearning();
      });
      box.querySelector('pre').focus(); syncDisabled();
    } catch(error) {
      if(draftId !== row.id || request !== evidenceRequest) return;
      box.innerHTML = `<p class="dc-notice dc-error" role="alert">${esc(error.message)} Installation requires a visible draft.</p><button id="dc-draft-retry">Retry draft</button>`;
      byId('dc-draft-retry').onclick = () => reviewDraft(row);
    }
  }
  byId('dc-record-form').onsubmit = event => {
    event.preventDefault();
    change({action:'learn_start',name:byId('dc-record-name').value.trim(),region:['x','y','width','height'].map(key => Number(byId('dc-' + key).value)),seconds:Number(byId('dc-seconds').value)}, 'Starting recording', async () => {
      await loadLearning(); feedback('Recording started. Use Stop recording to finish early.');
    });
  };
  byId('dc-record-stop').onclick = async () => {
    // Stop remains available during a slow import/extraction or another setting
    // request; those actions must not hold the recording controls hostage.
    if(stopping) return;
    stopping = true; revision++; syncDisabled();
    byId('dc-record-stop').textContent = 'Stopping…';
    try {
      const result = await api('/api/control', {action:'learn_stop'});
      revision++;
      if(loading.learning) await loading.learning;
      if(result?.status && result.status !== 'recording') {
        learning = {...learning,active:null}; learningKnown = true; renderLearning();
      }
      await loadLearning(); feedback('Recording stopped. Extract frames to prepare it for review.');
    } catch(error) { feedback(error.message, true); }
    finally { stopping = false; byId('dc-record-stop').textContent = 'Stop recording'; syncDisabled(); schedulePoll(); }
  };
  byId('dc-import-form').onsubmit = event => {
    event.preventDefault();
    change({action:'learn_import',path:byId('dc-import-path').value.trim(),name:byId('dc-import-name').value.trim()}, 'Importing video', async () => { await loadLearning(); feedback('Video imported. Extract frames when ready.'); });
  };
  function readContextDefault(view) {
    contextDefaultKnown = false;
    if(!view || view.ok === false) {
      byId('dc-context-saved').textContent = 'Saved context default is unavailable. Refresh Settings to try again.';
      syncContextControls(); return;
    }
    if(view.context_default && Object.hasOwn(view.context_default, 'configured_limit')) {
      contextDefault = view.context_default.configured_limit;
      contextDefaultKnown = true;
    } else if(runtime?.settings) {
      contextDefault = runtime.settings.overrides?.context_limit ?? null;
      contextDefaultKnown = true;
    }
    if(contextDefaultKnown && !contextEdited) {
      byId('dc-context-mode').value = contextDefault === null ? 'auto' : 'custom';
      byId('dc-context-limit').value = contextDefault ?? '';
    }
    byId('dc-context-saved').textContent = contextDefaultKnown ? 'Saved default: ' + (contextDefault === null ? 'Automatic (model capacity).' : number(contextDefault) + ' tokens.') + ' Applies to new chats on this computer.' : 'Saved context default is unavailable. Refresh Settings to try again.';
    if(view.context_default?.notice) byId('dc-context-saved').textContent += ' ' + view.context_default.notice;
    syncContextControls();
  }
  function syncContextControls() {
    const custom = byId('dc-context-mode').value === 'custom';
    byId('dc-context-custom').hidden = !custom;
    byId('dc-context-limit').required = custom;
    byId('dc-context-fields').disabled = busy;
    byId('dc-context-save').disabled = busy || !contextDefaultKnown || !settingsIdentity(settingsView);
    byId('dc-context-apply').disabled = busy || contextStatus?.can_apply !== true || !contextStatus?.session_id;
  }
  function renderContextStatus() {
    const status = contextStatus || {};
    byId('dc-context-window').textContent = status.window > 0 ? number(status.window) + ' tokens' : 'No active window reported';
    byId('dc-context-capacity').textContent = status.capacity > 0 ? number(status.capacity) + ' tokens' : 'Not reported';
    byId('dc-context-source').textContent = [status.source ? 'Window source: ' + status.source + '.' : '', status.capacity_source ? 'Capacity source: ' + status.capacity_source + '.' : ''].filter(Boolean).join(' ');
    byId('dc-context-reason').textContent = status.reason || (status.can_apply ? 'Apply changes this chat only, while idle. It keeps your conversation.' : 'Start a conversation to apply a context limit.');
    syncContextControls();
  }
  function contextValue() {
    if(byId('dc-context-mode').value === 'auto') return null;
    const input = byId('dc-context-limit');
    if(!input.reportValidity()) throw new Error('Enter a whole context limit between 2,048 and 2,000,000 tokens.');
    const value = Number(input.value);
    if(!Number.isSafeInteger(value) || value < 2048 || value > 2000000) throw new Error('Enter a whole context limit between 2,048 and 2,000,000 tokens.');
    return value;
  }
  function contextMessage(message, error = false) {
    const node = byId('dc-context-message'); node.textContent = message;
    node.classList.toggle('dc-context-error', error); node.setAttribute('role', error ? 'alert' : 'status');
  }
  byId('dc-context-form').addEventListener('input', () => { contextEdited = true; syncContextControls(); contextMessage('Unsaved context selection. Choose Save default or Apply to current chat.'); });
  byId('dc-context-mode').onchange = () => { contextEdited = true; syncContextControls(); };
  async function writeContext(apply) {
    let value;
    try { value = contextValue(); } catch(error) { contextMessage(error.message, true); return; }
    if(busy || (apply && (contextStatus?.can_apply !== true || !contextStatus.session_id))) return;
    const payload = apply ? {action:'context_window',context_limit:value,session_id:contextStatus.session_id} : {action:'settings_save',key:'overrides.context_limit',value,scope:'global'};
    await change(payload, apply ? 'Applying context to current chat' : 'Saving context default', async result => {
      if(apply) {
        if(!result || !Number.isFinite(result.window) || !result.session_id) throw new Error('Studio did not confirm the current context window. Refresh to check its state.');
        contextStatus = result; renderContextStatus();
        contextMessage('Current chat now uses ' + number(result.window) + ' tokens. Your conversation was kept. The saved default is unchanged.');
      } else {
        if(result?.key !== 'overrides.context_limit' || !Array.isArray(result.settings?.sections)) throw new Error('Studio did not confirm the saved default. Refresh to check its state.');
        contextEdited = false; settingsView = result.settings; preserveSettingsDraft(); readContextDefault(result.settings);
        contextMessage('Context default saved for new chats. Use Apply to current chat to change this conversation.');
      }
    });
    // change() retains the draft and exposes any server refusal in the shared alert.
  }
  byId('dc-context-form').onsubmit = event => { event.preventDefault(); writeContext(false); };
  byId('dc-context-apply').onclick = () => writeContext(true);

  // Settings shows editable controls only. Core readers and other views keep
  // their stored values; the server validates every submitted change.
  const sourceBadge = {session:'Session', env:'Environment', project:'Project', global:'Saved', default:'Default', 'not-applied':'Not applied'};
  const resettable = row => row.origin === 'global' || row.origin === 'project';
  const relocatedSettingsSections = new Set(['models','roles','council','agents','engine','permissions','media']);
  const relocatedSettingsKeys = new Set(['behaviour.response_style','overrides.context_limit','overrides.output_tokens','overrides.idle_timeout_s']);
  const settingVisible = row => row.edit && ['switch','number','choice','text'].includes(row.edit.kind) &&
    !relocatedSettingsKeys.has(row.key) && (!row.scopes || row.scopes.includes(settingsScope));
  async function loadSettings() {
    if(loading.settings) return loading.settings;
    loading.settings = (async () => {
      const readRevision = revision, epoch = settingsEpoch, scope = browserScope();
      try {
        const data = await api('/api/control', {action:'settings_get'});
        if(readRevision !== revision || epoch !== settingsEpoch || scope !== browserScope()) return;
        if(!data || !Array.isArray(data.sections)) throw new Error('Studio returned unreadable settings.');
        if(!currentSettings(data)) throw new Error('Settings belong to a different workspace or session. Refresh Settings.');
        const returning = settingsIdentity(settingsView) !== settingsIdentity(data);
        settingsView = data; if(returning) restoreSettingsDraft(data); readContextDefault(data); readProfileDefault(data);
        if(returning) contextMessage(contextEdited ? 'Unsaved context selection restored for this workspace and session. Choose Save default or Apply to current chat.' : '');
        renderSettings();
      } catch(error) { if(readRevision === revision && epoch === settingsEpoch && scope === browserScope()) {
        readContextDefault(null); profileDefaultKnown = false;
        byId('dc-settings-content').hidden = true;
        state('dc-settings-state', error.message, loadSettings);
        filterSettings(); syncDisabled();
      } }
      finally { if(epoch === settingsEpoch) delete loading.settings; }
    })();
    return loading.settings;
  }
  function readProfileDefault(view) {
    const saved = view.profile_default || runtime?.settings;
    if(view.ok === false || !saved) { profileDefaultKnown = false; syncDisabled(); return; }
    // Availability belongs to the fresh view; a restored draft only protects values.
    profileDefaultKnown = true; profileSaved = false;
    if(profileEdited) return;
    byId('dc-profile').value = saved.profile || 'auto';
    for(const key of overrideKeys) byId('dc-' + key).value = saved.overrides?.[key] ?? '';
    byId('dc-vision').value = typeof saved.overrides?.vision === 'boolean' ? String(saved.overrides.vision) : 'auto';
    byId('dc-profile-note').textContent = 'Saved defaults apply to new chats on this computer. Current chats keep their settings.';
  }
  function settingEditor(row, id) {
    const edit = row.edit, describe = `aria-describedby="${id}-help"`;
    if(!edit) return '';
    if(edit.kind === 'text') return `<form class="dc-setting-edit" novalidate data-setting-form><input type="text" maxlength="${esc(edit.maxlength ?? 200)}" placeholder="${esc(edit.placeholder || '')}" value="${esc(edit.value ?? '')}" aria-label="${esc(row.label)}" ${describe} data-setting-input><button type="submit" class="dc-primary">Save</button>${resettable(row) ? '<button type="button" data-setting-reset>Use default</button>' : ''}</form>`;
    if(edit.kind === 'switch') return `<div class="dc-row"><button type="button" class="dc-switch" role="switch" aria-checked="${row.value === true}" aria-label="${esc(row.label)}" ${describe} data-setting-switch><i aria-hidden="true"></i><span>${row.value === true ? 'On' : 'Off'}</span></button>${resettable(row) ? '<button type="button" data-setting-reset>Use default</button>' : ''}</div>`;
    if(edit.kind === 'number') return `<form class="dc-setting-edit" novalidate data-setting-form><input type="number" inputmode="${edit.step === 'any' ? 'decimal' : 'numeric'}" step="${esc(edit.step ?? 1)}" min="${esc(edit.min)}" max="${esc(edit.max)}" placeholder="${esc(edit.placeholder)}" value="${esc(edit.value ?? '')}" aria-label="${esc(row.label)}" ${describe} data-setting-input><button type="submit" class="dc-primary">Save</button>${resettable(row) ? '<button type="button" data-setting-reset>Use default</button>' : ''}</form>`;
    if(edit.kind === 'choice') return `<form class="dc-setting-edit" novalidate data-setting-form><select aria-label="${esc(row.label)}" ${describe} data-setting-input>${edit.choices.map(c => `<option value="${esc(c)}"${c === edit.value ? ' selected' : ''}>${esc((edit.labels || {})[c] || c)}</option>`).join('')}</select><button type="submit" class="dc-primary">Save</button>${resettable(row) ? '<button type="button" data-setting-reset>Use default</button>' : ''}${edit.texts ? `<p class="dc-help dc-choice-text" data-choice-text style="white-space:pre-line;flex-basis:100%">${esc(edit.texts[edit.value] || '')}</p>` : ''}</form>`;
    return '';
  }

  // Search setting meaning and current values, not shared button/source text or
  // unselected choices. Wire once so an unavailable first read still works.
  function settingSearchText(section) {
    const copy = section.cloneNode(true);
    copy.querySelectorAll('button,select,input,.dc-setting-source,.dc-source,.dc-pill').forEach(node => node.remove());
    const values = [...section.querySelectorAll('input,select')].map(input =>
      input.tagName === 'SELECT' ? input.selectedOptions[0]?.textContent : input.value);
    return [copy.textContent,...values].join(' ').toLocaleLowerCase();
  }
  function filterSettings() {
    const box = byId('dc-settings-content'), query = settingsQuery.toLocaleLowerCase().trim();
    let matches = 0;
    box.querySelectorAll('[data-section]').forEach(section => {
      let count = 0;
      section.querySelectorAll('[data-key]').forEach(node => {
        const row = settingsView?.sections.flatMap(section => section.rows).find(row => row.key === node.dataset.key);
        const input = node.querySelector('[data-setting-input]');
        const value = input ? input.value : row?.value;
        const text = [row?.label,row?.help,row?.key,value,row?.edit?.labels?.[value]].join(' ').toLocaleLowerCase();
        node.hidden = !!query && !text.includes(query);
        if(!node.hidden) count++;
      });
      matches += count; section.hidden = count === 0;
      section.open = query ? count > 0 : expandedSettings.has(section.dataset.section);
    });
    for(const id of ['dc-context-settings','dc-profile-section']) {
      const section = byId(id);
      section.hidden = !!query && !settingSearchText(section).includes(query);
      if(!section.hidden) matches++;
      if(id === 'dc-profile-section' && query && !section.hidden) {
        section.open = true;
        section.querySelectorAll('details').forEach(detail => { detail.open = settingSearchText(detail).includes(query); });
      }
    }
    const empty = byId('dc-settings-empty');
    if(empty) empty.hidden = matches > 0;
  }
  byId('dc-settings-search').oninput = event => { settingsQuery = event.target.value; filterSettings(); };

  function renderSettings() {
    const view = settingsView, box = byId('dc-settings-content');
    const focused = document.activeElement, focusedRow = focused?.closest('[data-key]');
    const focusKey = box.contains(focusedRow) ? focusedRow.dataset.key : null;
    const focusIndex = focusKey ? [...focusedRow.querySelectorAll('input,select,button')].indexOf(focused) : -1;
    if(!view.project_file) settingsScope = 'global';
    settingsEdited = settingDrafts.size > 0;
    if(view.ok === false) {
      box.hidden = true;
      state('dc-settings-state', String(view.error || 'The settings file cannot be used.'), loadSettings);
      filterSettings(); syncDisabled(); return;
    }
    state('dc-settings-state', ''); box.hidden = false;
    let index = 0;
    const warnings = view.warnings?.length ? `<section class="dc-notice dc-warning dc-settings-warnings" aria-labelledby="dc-settings-warnings"><h4 id="dc-settings-warnings">${view.warnings.length === 1 ? 'One setting to check' : view.warnings.length + ' settings to check'}</h4><ul>${view.warnings.map(w => `<li>${esc(w)}</li>`).join('')}</ul></section>` : '';
    // The scope choice (DREAM-146): every Save and every switch writes where it points; a reset removes the value where it is saved.
    const scopeChoice = view.project_file ? `<fieldset class="dc-settings-scope"><legend>Save changes to</legend>
        <label><input type="radio" name="dc-settings-scope" value="global" data-settings-scope${settingsScope === 'global' ? ' checked' : ''}> This computer</label>
        <label><input type="radio" name="dc-settings-scope" value="project" data-settings-scope${settingsScope === 'project' ? ' checked' : ''}> This workspace</label>
        <p class="dc-help">Workspace controls show only output and behaviour settings supported in this scope. Other preferences are saved to this computer.</p></fieldset>` : '';
    box.innerHTML = `<p class="dc-help">${view.session_active === false ? esc(view.notice || 'No active conversation. Saved settings apply when a conversation starts.') : 'Resolved for ' + esc(view.provider) + (view.model ? ' · ' + esc(view.model) : '') + '.'}</p>${scopeChoice}${warnings}` +
      view.sections.filter(section => !relocatedSettingsSections.has(section.id)).map(section => {
        const visibleRows = section.rows.filter(settingVisible);
        if(!visibleRows.length) return '';
        const rows = visibleRows.map(row => {
          const id = 'dc-set-' + (index++);
          return `<article class="dc-setting" data-key="${esc(row.key)}"><div class="dc-row dc-wrap"><h4 class="dc-grow" id="${id}-label">${esc(row.label)}</h4><span class="dc-source dc-src-${esc(row.origin)}" title="${esc(row.source_text)}">${esc(sourceBadge[row.origin] || row.origin)}</span>${row.restart_label ? `<span class="dc-pill dc-restart" title="${esc(row.applies)}">${esc(row.restart_label)}</span>` : ''}</div>
            <p class="dc-help" id="${id}-help">${esc(row.help)}</p><details class="dc-setting-source"><summary>Source and when it applies</summary><p class="dc-help">${esc(row.source_text)}. ${esc(row.applies)} <code>${esc(row.key)}</code></p></details>${settingEditor(row, id)}</article>`;
        }).join('');
        return `<details class="dc-section dc-settings-section" data-section="${esc(section.id)}" ${expandedSettings.has(section.id) ? 'open' : ''}><summary><h3 id="dc-settings-${esc(section.id)}">${esc(section.title)}</h3></summary><p class="dc-help">${esc(section.intro)}</p>${rows}</details>`;
      }).join('');
    box.insertAdjacentHTML('beforeend', '<p id="dc-settings-empty" class="dc-help" role="status" hidden>No matching settings. Try another word.</p>');
    box.querySelectorAll('[data-section]').forEach(section => section.addEventListener('toggle', () => {
      if(!settingsQuery.trim()) { if(section.open) expandedSettings.add(section.dataset.section); else expandedSettings.delete(section.dataset.section); }
    }));
    box.querySelectorAll('[data-key]').forEach(node => {
      const row = view.sections.flatMap(section => section.rows).find(item => item.key === node.dataset.key);
      const input = node.querySelector('[data-setting-input]');
      const draft = settingDrafts.get(settingsScope + ':' + row.key);
      if(input && draft !== undefined) input.value = draft;
      const form = node.querySelector('[data-setting-form]');
      if(form) form.onsubmit = event => {
        event.preventDefault();
        const input = form.querySelector('[data-setting-input]');
        saveSetting(row, input.value.trim(), node, settingsScope, view);
      };
      const choice = node.querySelector('select[data-setting-input]');
      if(choice && row.edit?.texts) choice.onchange = () => { const t = node.querySelector('[data-choice-text]'); if(t) t.textContent = row.edit.texts[choice.value] || ''; };
      const toggle = node.querySelector('[data-setting-switch]');
      if(toggle) toggle.onclick = () => saveSetting(row, row.value !== true, node, settingsScope, view);
      // A reset removes the value where it is saved, preserving the other scope.
      const reset = node.querySelector('[data-setting-reset]');
      if(reset) reset.onclick = () => saveSetting(row, null, node, row.origin === 'project' ? 'project' : 'global', view);
    });
    box.querySelectorAll('[data-settings-scope]').forEach(radio => radio.onchange = () => { if(radio.checked) { settingsScope = radio.value; renderSettings(); } });
    filterSettings(); syncDisabled();
    if(focusKey && focusIndex >= 0) {
      const row = [...box.querySelectorAll('[data-key]')].find(node => node.dataset.key === focusKey);
      row?.querySelectorAll('input,select,button')[focusIndex]?.focus({preventScroll:true});
    }
  }
  function rowError(node, message) {
    let error = node.querySelector('.dc-row-error');
    if(!error) { error = document.createElement('p'); error.className = 'dc-row-error dc-notice dc-error'; error.setAttribute('role', 'alert'); node.appendChild(error); }
    error.id = error.id || 'dc-set-error-' + Math.random().toString(36).slice(2);
    error.hidden = !message; error.textContent = message || '';
    node.querySelectorAll('input,select').forEach(control => {
      const described = (control.getAttribute('aria-describedby') || '').split(' ').filter(id => id && id !== error.id);
      if(message) { control.setAttribute('aria-invalid', 'true'); described.push(error.id); } else control.removeAttribute('aria-invalid');
      control.setAttribute('aria-describedby', described.join(' '));
    });
  }
  async function saveSetting(row, value, node, scope, origin) {
    if(busy || settingsIdentity(origin) !== settingsIdentity(settingsView)) return;
    const epoch = settingsEpoch, browser = browserScope();
    let fence;
    try {
      fence = settingsFence(origin);
      if((scope || settingsScope) === 'project' && !origin.project_file) throw new Error('This workspace has no settings file. Refresh Settings before saving.');
    } catch(error) { rowError(node,error.message); return; }
    busy = true; revision++; byId('dc-pending').hidden = false; byId('dc-pending').textContent = 'Saving ' + row.label + '…';
    byId('dc-feedback').hidden = true; rowError(node, ''); syncDisabled();
    let saved = false;
    try {
      const result = await api('/api/control', {action:'settings_save', key:row.key, value, scope: scope || settingsScope, ...fence});
      if(epoch !== settingsEpoch || browser !== browserScope()) return;
      if(settingsIdentity(result?.settings) !== settingsIdentity(origin)) throw new Error('Settings response belongs to another workspace or session. Refresh Settings.');
      if(result?.key !== row.key || !Array.isArray(result.settings?.sections)) throw new Error('Studio did not confirm this setting. Refresh to check the current state.');
      revision++; settingsView = result.settings; settingDrafts.delete((scope || settingsScope) + ':' + row.key); saved = true;
      feedback(`${row.label} (${row.key}): ${result.applies}`);
    } catch(error) { if(epoch === settingsEpoch && browser === browserScope()) rowError(node, error.message); }
    finally {
      if(epoch !== settingsEpoch || browser !== browserScope()) return;
      busy = false; byId('dc-pending').hidden = true;
      if(saved) { preserveSettingsDraft(); renderSettings(); }
      syncDisabled();
      // Controls were disabled while saving; return focus to the row (the invalid field after a refusal).
      const target = saved ? [...byId('dc-settings-content').querySelectorAll('[data-key]')].find(item => item.dataset.key === row.key) : node;
      (target?.querySelector('[aria-invalid=true],input,button') || byId('dc-tab-settings')).focus();
    }
  }
  function schedulePoll() {
    clearTimeout(pollTimer);
    // Keep a visible recording indicator even while controls are closed. These
    // are metadata reads only; never start capture or model analysis on a timer.
    pollTimer = setTimeout(async () => {
      if(!busy && (wasRecording || !document.hidden)) {
        if(dialog.open && ['runtime','settings'].includes(tab)) { if(runtime) updateScope(); await loadRuntime(); }
        await loadLearning();
      }
      schedulePoll();
    }, wasRecording || (dialog.open && tab === 'learn') ? 2500 : 12000);
  }
  document.addEventListener('visibilitychange', () => { if(!document.hidden) loadLearning(); });
  loadLearning();
})();
