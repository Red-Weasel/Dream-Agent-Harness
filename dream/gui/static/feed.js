/* Display only. This module never requests model reasoning or dispatches tools. */
(() => {
  'use strict';
  const MAX_TEXT = 65536, MAX_TOOL = 20000, MAX_ITEMS = 100;
  // DREAM-609: the Chat page keeps every row for the whole session, so it cannot also keep every row's full text: a
  // run of thousands of tool calls held all of it in hidden elements, more the longer Dream worked. Only the newest
  // KEEP_FULL finished tool cards, and the newest KEEP_FULL finished thinking rows, keep theirs. An older row stays
  // in place with its line and its preview: tool text longer than the preview is dropped, a longer thought keeps its
  // first THINK_HEAD characters (enough to fill its box, so nothing on screen moves), and the row says so.
  const KEEP_FULL = 200, PREVIEW = 800, THINK_HEAD = 4000, ADVICE = 6000;
  const modes = new Set(['compact', 'detailed']);
  const node = (tag, text, className) => {
    const el = document.createElement(tag); el.textContent = text ?? '';
    if(className) el.className = className;
    return el;
  };
  const stringify = value => typeof value === 'string' ? value : JSON.stringify(value ?? {}, null, 2);
  // A tool row names the one thing the call touched (a path, a command, a query) and carries the kind of call for its
  // icon, as the Nested view's rows do (nested.js: the same keys in the same order); any other input shows as given.
  const DELEGATE = new Set(['task', 'Task', 'Agent']);
  const toolKind = n => { const t = String(n).split('__').pop().toLowerCase();
    return /^(read|read_file|read_many_files|view|cat|open_file|notebookread)$/.test(t) ? 'read' : /(write|edit|replace|patch|create_file|notebookedit)/.test(t) ? 'edit'
      : /(bash|shell|exec|terminal|command)/.test(t) ? 'run' : /(search|grep|glob|find|fetch|browse|web)/.test(t) ? 'search' : 'tool'; };
  function target(name, v) {
    const cut = s => { s = s.trim().replace(/\s+/g, ' '); return s.length > 160 ? s.slice(0, 160) + '…' : s; };
    if(v && typeof v === 'object' && !Array.isArray(v)) {
      if(DELEGATE.has(String(name).split('__').pop())) { const what = [v.description, v.prompt].find(x => typeof x === 'string' && x.trim()); if(what) return cut((typeof v.subagent_type === 'string' && v.subagent_type ? v.subagent_type + ': ' : '') + what); }
      for(const k of ['path', 'file_path', 'filePath', 'file', 'notebook_path', 'command', 'cmd', 'query', 'pattern', 'url']) if(typeof v[k] === 'string' && v[k].trim()) return cut(v[k]);
    }
    const args = stringify(v ?? {});
    return args.slice(0, 110) + (args.length > 110 ? '…' : '');
  }
  function mount(stream) {
    // The desktop's Chat reads as the Nested view does (the owner, 2026-10-04): thinking and tool calls are one line
    // each until opened, so its starting choice is Compact; the plain browser page starts Detailed. A saved choice wins.
    let mode = typeof COMPANION !== 'undefined' && COMPANION ? 'compact' : 'detailed';
    try { const saved = localStorage.getItem('dream.feed.detail'); if(modes.has(saved)) mode = saved; } catch {}
    const toolbar = node('div', '', 'feed-toolbar');
    const label = node('label', 'Feed detail '), select = document.createElement('select');
    select.id = 'feed-detail'; select.setAttribute('aria-label', 'Feed detail');
    select.append(new Option('Detailed', 'detailed'), new Option('Compact', 'compact')); select.value = mode;
    label.append(select); toolbar.append(label, node('span', 'Only activity reported by the agent is shown.', 'feed-note'));
    stream.before(toolbar);
    const workers = new Map(), textState = new WeakMap();
    function applyMode() {
      stream.dataset.feedDetail = mode;
      stream.querySelectorAll('details[data-feed-auto]').forEach(el => { el.open = mode === 'detailed'; });
    }
    select.onchange = () => { mode = select.value; try { localStorage.setItem('dream.feed.detail', mode); } catch {} applyMode(); };
    applyMode();
    function detail(className, title) {
      const el = node('details', '', className); el.dataset.feedAuto = 'true'; el.open = mode === 'detailed';
      el.append(node('summary', title)); return el;
    }
    // DREAM-452 (owner, 2026-11-14: [feedback]): a row whose work is still going shows three moving dots and how
    // long it has run since this page saw it start. A row rebuilt from saved history gets no clock: when it began
    // is not known here.
    const going = new Set(); let ticker = 0;
    const lasted = seconds => seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} m ${String(seconds % 60).padStart(2, '0')} s`;
    function tick() {
      for(const el of [...going]) {
        if(!el.isConnected || el.dataset.active !== 'true') { going.delete(el); continue; }
        const clock = el.querySelector(':scope > summary .feed-clock'), seconds = Math.floor((performance.now() - el._began) / 1000);
        if(clock && seconds >= 1) clock.textContent = lasted(seconds);
      }
      if(!going.size) { clearInterval(ticker); ticker = 0; }
    }
    function alive(el, after) {
      const dots = node('span', '', 'feed-alive'); dots.setAttribute('aria-hidden', 'true');
      dots.append(node('i', ''), node('i', ''), node('i', ''));
      const parts = [dots];
      if(!(typeof replayingHistory !== 'undefined' && replayingHistory)) {
        el._began = performance.now(); parts.push(node('span', '', 'feed-clock'));
        going.add(el); if(!ticker) ticker = setInterval(tick, 1000);
      }
      after.after(...parts);
    }
    function settle(el) { going.delete(el); el.querySelector(':scope > summary .feed-alive')?.remove(); }
    // DREAM-609: the conversation's own finished rows, in the order they finished. Each one pushes at most one older
    // row out, so the work per row is the same however long the feed is. A row the owner opened by hand, or whose
    // full text is showing, is left alone until it is closed. A helper's card is not counted: those have their own
    // bound (32 workers, 100 items each).
    const doneTools = [], doneThoughts = [];
    const inUse = el => el.open && (el._owner || !!el._full?.some(pane => !pane.pre.hidden));
    function watch(el, parent, drop) {
      if(parent !== stream) return;
      el._drop = drop;
      el.querySelector('summary').addEventListener('click', () => { el._owner = !el.open; });
      el.addEventListener('toggle', () => { if(!el.open) { el._owner = false; if(el._due) drop(el); } });
    }
    function finished(done, el) {
      if(!el._drop || el._done) return;
      el._done = true; done.push(el);
      if(done.length > KEEP_FULL) { const old = done.shift(); old._drop(old); }
    }
    function dropFull(el) {
      if((el._due = inUse(el))) return;
      for(const pane of el._full) if(pane.kept > PREVIEW) {
        pane.kept = 0; pane.pre.textContent = '[The full text of this older step is no longer kept in this view.]';
        pane.button.textContent = pane.size + ' · full text no longer kept in this view';
      }
    }
    function dropThought(el) {
      if((el._due = inUse(el))) return;
      const body = el.querySelector('div'), state = textState.get(body);
      if(!state || state.text.length <= THINK_HEAD) return;
      textState.delete(body);
      body.textContent = `[Only the first ${THINK_HEAD.toLocaleString()} characters of this older thinking are kept in this view; ${state.total.toLocaleString()} were received.]\n` + state.text.slice(0, THINK_HEAD);
    }
    function appendText(el, delta, limit = MAX_TEXT) {
      const state = textState.get(el) || {text:'', total:0};
      const value = String(delta ?? ''); state.total += value.length;
      state.text += value.slice(0, Math.max(0, limit - state.text.length));
      textState.set(el, state);
      el.textContent = state.text + (state.total > limit ? `\n[Display truncated at ${limit.toLocaleString()} characters; ${state.total.toLocaleString()} received.]` : '');
    }
    function thinking(parent) {
      // The summary: the label, where the text comes from, the latest line (.think-live) and the END of the whole text
      // (.think-tail, the collapsed line of the desktop's Chat: chat-nested.css shows it instead of the latest line).
      const el = detail('think', ''), tail = node('span', '', 'think-tail');
      el.dataset.active = 'true';
      tail.append(node('bdi', ''));
      el.querySelector('summary').append(node('span', 'Thinking', 'think-label'), node('span', ' · reported by the model', 'think-src'), node('span', '', 'think-live'), tail);
      window.DreamActivityStates?.put(el.querySelector('summary'), 'thinking');
      alive(el, el.querySelector('summary .think-label'));
      el.append(node('div', ''));
      // Opened while its text still arrives (the desktop's Chat starts it as one line), the box shows its newest line
      // and follows from there; a finished block opens at its beginning, to be read.
      el.addEventListener('toggle', () => { if(el.open && performance.now() - (el._at || 0) < 3000) { const body = el.querySelector('div'); body.scrollTop = body.scrollHeight; } });
      watch(el, parent, dropThought);
      parent.append(el); return el;
    }
    function finishThinking(el) { if(el) { el.dataset.active = 'false'; settle(el); window.DreamActivityStates?.put(el.querySelector('summary'), 'thinking', false); finished(doneThoughts, el); } }
    function finishTool(el, label) {
      el.dataset.active = 'false'; settle(el);
      el.querySelector('.badge').textContent = label;
      el.classList.add('incomplete');
      window.DreamActivityStates?.tool(el.querySelector('summary'), '', label === 'Interrupted' ? 'interrupted' : 'unknown');
      finished(doneTools, el);
    }
    // Append reasoning and show its latest line on the summary, so a collapsed
    // block still shows the model working (Dream fix #21).
    // The box is capped and scrolls by itself (feed.css): it follows its newest line while the reasoning
    // streams, so the reader always sees the text being written -- unless they scrolled up inside it to
    // read, then it stays put until they return to the end (the owner, 2026-10-03).
    function thought(el, delta) {
      const body = el.querySelector('div');
      el._at = performance.now();
      const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight <= 24;
      appendText(body, delta);
      if(atEnd) body.scrollTop = body.scrollHeight;
      const text = (textState.get(body) || {text: ''}).text;
      const lines = text.split('\n').map(l => l.trim()).filter(Boolean);
      const live = el.querySelector('summary .think-live');
      if(live) live.textContent = lines.length ? ' · ' + lines[lines.length - 1].slice(-160) : '';
      const tail = el.querySelector('summary .think-tail bdi');
      if(tail) tail.textContent = text.slice(-1200).replace(/\s+/g, ' ').trim().slice(-600);
    }
    function inspectable(parent, label, raw, preview = false, advice = false) {
      const value = stringify(raw), retained = value.slice(0, MAX_TOOL), truncated = value.length > MAX_TOOL;
      if(preview) {
        // DREAM-739: a Sandman line opens on the advice itself, not on its first ten lines.
        const excerpt = advice ? retained.slice(0, ADVICE) + (value.length > ADVICE ? '\n[The rest is under "Inspect result" below.]' : '')
          : retained.split('\n').slice(0, 10).join('\n').slice(0, PREVIEW);
        parent.append(node('pre', excerpt || '[Empty tool result]', advice ? 'feed-preview feed-advice' : 'feed-preview'));
      }
      const size = `${label} · ${value.length.toLocaleString()} ${preview ? 'returned characters' : 'request characters'}`;
      const button = node('button', size + (truncated ? ' · display limited to 20,000' : ''), 'feed-inspect');
      button.type = 'button'; button.setAttribute('aria-expanded', 'false');
      button.title = preview ? 'Size of the returned tool text, before display truncation.' : 'Size of the tool arguments (such as the file path), not the amount of file content read.';
      const pre = node('pre', retained + (truncated ? '\n[Display truncated. The full payload is not retained in this view.]' : ''), 'feed-full');
      pre.hidden = true;
      // DREAM-609: hiding the full text again lets a card that aged out while it was showing give it up.
      button.onclick = () => { pre.hidden = !pre.hidden; button.setAttribute('aria-expanded', String(!pre.hidden)); if(pre.hidden && parent._due) parent._drop(parent); };
      parent.append(button, pre);
      (parent._full ||= []).push({button, pre, size, kept: retained.length});
    }
    function tool(parent, data) {
      const el = detail('tool', '');
      el.dataset.active = 'true';
      const summary = el.querySelector('summary');
      const args = stringify(data.input ?? {}), name = String(data.name || 'tool');
      el.dataset.kind = toolKind(name);
      // DREAM-739: asking another model reads as one plain line ("Sandman · Advising…"), then the line that came back.
      const sandman = window.DreamSandman?.toolLine(name);
      if(sandman) el.dataset.sandman = name;
      summary.append(node('span', sandman || name, 'tname'), node('span', sandman ? '' : target(name, data.input), 'targ'), node('span', sandman ? '' : 'Running', 'badge'));
      window.DreamActivityStates?.tool(summary, name);
      alive(el, summary.querySelector('.badge'));
      inspectable(el, 'Inspect arguments', args);
      watch(el, parent, dropFull);
      parent.append(el); return el;
    }
    function result(el, data) {
      el.dataset.active = 'false'; settle(el);
      el.classList.toggle('err', !!data.is_error);
      if(data.is_error && mode === 'compact') el.open = true;
      const sandman = el.dataset.sandman ? window.DreamSandman?.toolLine(el.dataset.sandman, data.content ?? '') : null;
      if(sandman) el.querySelector('.tname').textContent = sandman;
      el.querySelector('.badge').textContent = data.status === 'interrupted' ? 'Interrupted' : sandman ? '' : data.is_error ? 'Failed' : 'Completed';
      window.DreamActivityStates?.tool(el.querySelector('summary'), '', data.status === 'interrupted' ? 'interrupted' : data.is_error ? 'failed' : 'completed');
      inspectable(el, 'Inspect result', data.content ?? '', true, !!sandman);
      finished(doneTools, el);
    }
    // DREAM-609: a rebuild draws the rows again, so the removed ones are let go here and the count starts over.
    function reset() { workers.clear(); doneTools.length = 0; doneThoughts.length = 0; stream.querySelectorAll('.agent-card,.agent-feed-limit').forEach(el => el.remove()); }
    function activity(data) {
      if(!data || typeof data.run_id !== 'string' || !data.run_id || data.run_id.length > 200) return;
      let worker = workers.get(data.run_id);
      if(!worker) {
        if(workers.size >= 32) {
          const finished = [...workers].find(([,value]) => value.terminal);
          if(finished) { finished[1].card.remove(); workers.delete(finished[0]); }
          if(!stream.querySelector('.agent-feed-limit')) stream.append(node('p', 'Agent activity display is limited to 32 workers; older completed activity or additional concurrent workers may be omitted.', 'sys agent-feed-limit'));
          if(!finished) return;
        }
        const card = detail('agent-card', ''); card.dataset.runId = data.run_id;
        const summary = card.querySelector('summary');
        summary.append(node('strong', String(data.agent || data.name || 'Agent').slice(0, 160), 'agent-name'), node('span', 'Activity reported', 'agent-state'));
        const body = node('div', '', 'agent-body'), statusDetail = node('p', '', 'agent-status-detail');
        statusDetail.hidden = true; body.append(statusDetail); card.append(body); stream.append(card);
        worker = {card, body, statusDetail, tools:new Map(), thinking:null, answer:null, count:0}; workers.set(data.run_id, worker);
      }
      const event = data.kind || data.event || data.phase;
      if(event === 'status') {
        const allowed = {queued:'Queued', request:'Request started · awaiting response', running:'Running', complete:'Completed', completed:'Completed', failed:'Failed', interrupted:'Interrupted', unknown:'Unknown'};
        const label = allowed[data.status];
        if(label) { worker.card.querySelector('.agent-state').textContent = label; window.DreamActivityStates?.status(worker.card.querySelector('summary'), data.status); }
        if(typeof data.text === 'string') { worker.statusDetail.textContent = data.text.slice(0, 1000); worker.statusDetail.hidden = !data.text; }
        if(mode === 'compact' && ['failed','interrupted','unknown'].includes(data.status)) worker.card.open = true;
        if(['complete','completed','failed','interrupted','unknown'].includes(data.status)) {
          for(const el of worker.tools.values()) finishTool(el, data.status === 'interrupted' ? 'Interrupted' : 'No result reported');
          finishThinking(worker.thinking);
          worker.tools.clear(); worker.thinking = null; worker.answer = null; worker.terminal = true;
        }
        return;
      }
      // A display cap may omit the next record, but must still settle the one
      // already shown. Clear closed stream pointers before the early return too.
      if(['text_delta','tool_use','request','thinking_report','response'].includes(event)) finishThinking(worker.thinking);
      if(['text_delta','tool_use','request'].includes(event)) worker.thinking = null;
      if(['tool_use','request'].includes(event)) worker.answer = null;
      // Bound one worker's rendered records, including repeated request cycles.
      if(worker.count >= MAX_ITEMS && !['tool_result','response'].includes(event)
          && !(event === 'thinking_delta' && worker.thinking) && !(event === 'text_delta' && worker.answer)) {
        if(!worker.body.querySelector('.agent-item-limit')) worker.body.append(node('p', 'Further activity records omitted after 100 items.', 'agent-item-limit'));
        return;
      }
      if(event === 'thinking_delta' || event === 'thinking_report') {
        if(!worker.thinking) { if(worker.count++ >= MAX_ITEMS) return; worker.thinking = thinking(worker.body); }
        if(event === 'thinking_report') worker.thinking.querySelector('summary').textContent = 'Thinking · reported after response';
        thought(worker.thinking, data.text ?? data.delta ?? data.data);
        if(event === 'thinking_report') finishThinking(worker.thinking);
      } else if(event === 'text_delta') {
        if(!worker.answer) { if(worker.count++ >= MAX_ITEMS) return; worker.answer = node('pre', '', 'agent-answer'); worker.body.append(worker.answer); }
        appendText(worker.answer, data.text ?? data.delta ?? data.data);
      } else if(event === 'tool_use') {
        worker.count++;
        const payload = data.tool || data.data || data;
        const el = tool(worker.body, payload);
        el.querySelector('.badge').textContent = 'Requested';
        if(payload.id) worker.tools.set(payload.id, el);
      } else if(event === 'tool_result') {
        const payload = data.tool || data.data || data, el = worker.tools.get(payload.id);
        if(el) {
          worker.tools.delete(payload.id); result(el, payload);
          if(payload.is_error && mode === 'compact') worker.card.open = true;
          if(data.status === 'interrupted') { el.querySelector('.badge').textContent = 'Interrupted'; window.DreamActivityStates?.tool(el.querySelector('summary'), '', 'interrupted'); }
        }
      } else if(event === 'response') {
        worker.card.querySelector('.agent-state').textContent = 'Response received';
      } else if(event === 'request') {
        worker.count++;
        worker.card.querySelector('.agent-state').textContent = 'Request started · awaiting response';
        worker.body.append(node('p', 'Request ' + String(data.request ?? data.request_index ?? '').slice(0, 30), 'agent-request'));
      }
    }
    return {thinking, thought, finishThinking, finishTool, appendText, tool, result, activity, reset};
  }
  window.DreamFeed = {mount};
})();
