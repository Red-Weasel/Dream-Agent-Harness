/* Shared presentation mapping. These icons describe reported events, never inferred cognition. */
(() => {
  'use strict';
  const rules = [
    [/^(task|agent|spawn_agent|delegate|session_agent_start|agent_work)$/, 'delegating'],
    [/(^|_)(memory|remember|recall)(_|$)/, 'memory'],
    [/(^|_)(context|compact)(_|$)/, 'context'],
    [/(^|_)(download)(_|$)/, 'download'],
    [/(^|_)(upload)(_|$)/, 'upload'],
    [/(^|_)(test|pytest|lint)(_|$)/, 'testing'],
    [/(^|_)(bash|shell|exec|terminal|command)(_|$)/, 'terminal'],
    [/(^|_)(search|grep|glob|find)(_|$)/, 'searching'],
    [/(^|_)(fetch|http|request)(_|$)/, 'fetching'],
    [/(^|_)(browser|browse|navigate|web)(_|$)/, 'browsing'],
    [/(^|_)(read|cat|view|open_file|list_dir)(_|$)/, 'reading'],
    [/(^|_)(edit|patch|replace)(_|$)/, 'editing'],
    [/(^|_)(write|create_file)(_|$)/, 'writing'],
    [/(^|_)(plan)(_|$)/, 'planning'],
  ];
  function byTool(name) {
    const key = String(name || '').split('__').pop().replace(/([a-z])([A-Z])/g, '$1_$2').toLowerCase();
    return rules.find(([pattern]) => pattern.test(key))?.[1] || 'tool-call';
  }
  const states = Object.freeze({
    queued:'waiting', waiting:'waiting', needs:'waiting', needs_attention:'warning',
    waiting_for_approval:'waiting', waiting_for_input:'waiting',
    running:'running', working:'running', preparing:'processing',
    thinking:'thinking', writing:'writing', streaming:'streaming',
    complete:'complete', completed:'complete', done:'complete',
    failed:'error', error:'error', exhausted:'warning', unknown:'warning',
    stopped:'interrupted', interrupted:'interrupted', cancelled:'interrupted', stale:'interrupted',
    paused:'paused', pausing:'paused', stopping:'interrupted',
    idle:'resting', ready:'resting', retrying:'retrying',
  });
  const settled = new Set(['complete', 'error', 'interrupted', 'warning', 'paused', 'resting']);
  function byState(state) { return states[String(state || '').toLowerCase()] || 'warning'; }
  function put(host, name, animated = true) {
    if (!host) return;
    const old = host.querySelector(':scope > [data-dream-activity-icon]');
    if (old?.dataset.icon === name && old.dataset.animated === String(animated)) return;
    window.DreamActivityIcons?.set(host, name, {size:18, animated, label:''});
  }
  function status(host, state) { const name = byState(state); put(host, name, !settled.has(name)); }
  function tool(host, name, outcome) {
    if (outcome === undefined) put(host, byTool(name));
    else put(host, outcome === 'completed' ? 'complete' : outcome === 'failed' ? 'error' : outcome === 'interrupted' ? 'interrupted' : 'warning', false);
  }
  function frame(host, record, parentState) {
    const status = record.status;
    const active = status === 'running' && ['working','running'].includes(parentState);
    const outcome = active ? undefined : ['completed','failed','interrupted'].includes(status) ? status : ['stopped','interrupted','cancelled'].includes(parentState) ? 'interrupted' : 'unknown';
    tool(host, record.tool_name, outcome);
  }
  // Generated markup contains only this fixed catalog. Caller content stays outside it.
  function html(name, animated = true) {
    return window.DreamActivityIcons?.create(name, {size:18, animated, label:''}).outerHTML || '';
  }
  window.DreamActivityStates = Object.freeze({byTool, byState, status, tool, frame, put, html});
})();
