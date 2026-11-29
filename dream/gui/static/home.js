/* Home explains the next action. Only an owner click may open native setup. */
(() => {
  'use strict';
  const element = (tag, text, attrs = {}) => {
    const node = document.createElement(tag);
    if(text !== null) node.textContent = text;
    for(const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    return node;
  };
  function create({navigate}) {
    const page = element('section', null, {id:'dream-home', 'aria-labelledby':'dream-home-title', hidden:''});
    page.innerHTML = `
      <div class="dh-art" role="img" aria-label="A dreamer suspended inside a circle of light"></div>
      <div class="dh-quote-wrap">
        <blockquote class="dh-quote"><p>"Dreams are neural reminders of whats possible..."</p></blockquote>
      </div>
      <div class="dh-layout">
        <div class="dh-content">
          <h1 id="dream-home-title">Welcome to Dream.</h1>
          <p class="dh-intro" id="dream-home-intro">Choose an agent and a workspace. Then open Chat to begin.</p>
          <ol class="dh-steps">
            <li><div><h2>Your agent</h2><p id="dream-home-agent">Connect an account or use a local model.</p></div>
              <button type="button" id="dream-home-connect">Choose an agent</button></li>
            <li><div><h2>Your workspace</h2><p id="dream-home-path">Choose a folder for your work.</p></div>
              <button type="button" id="dream-home-workspace">Choose workspace</button></li>
            <li><div><h2>Your conversation</h2><p id="dream-home-chat-note">Chat is ready when you are. Connect an agent before sending a message.</p></div>
              <button type="button" id="dream-resume">Open Chat</button></li>
          </ol>
          <div class="dh-shortcuts">
            <button type="button" id="dream-home-load">Load model</button>
            <button type="button" id="dream-home-accounts">Accounts and API keys</button>
          </div>
          <section id="dream-home-engine" class="dh-engine" aria-label="Local model" hidden>
            <p id="dream-home-engine-state" role="status"></p>
            <div id="dream-home-engine-list" class="dh-engine-list" role="radiogroup" aria-label="Local models" hidden></div>
            <div class="dh-engine-actions">
              <button type="button" id="dream-home-engine-load" hidden disabled>Load</button>
              <button type="button" id="dream-home-engine-unload" hidden>Unload model</button>
              <button type="button" id="dream-home-engine-use" hidden>Use it in Chat</button>
              <button type="button" id="dream-home-engine-close">Close</button>
            </div>
          </section>
          <p id="dream-home-feedback" role="status" hidden></p>
          <p id="dream-home-session" class="dh-session"></p>
        </div>
      </div>
      <div id="dream-home-project" hidden></div>
      <details class="dh-saved" id="dream-home-saved" hidden><summary>Saved runs in this workspace</summary>
        <div id="dream-recovery"></div></details>`;
    const find = id => page.querySelector('#' + id);
    let loading = null, generation = 0, sessionKey = null;
    function feedback(message) {
      find('dream-home-feedback').textContent = message;
      find('dream-home-feedback').hidden = !message;
    }
    function setup(action) {
      feedback('');
      const bridge = window.webkit?.messageHandlers?.dreamStartupAction;
      if(bridge) { bridge.postMessage(action); return; }
      // DREAM-800: in a browser (a Mac, Windows, a server: no desktop app to open) the page loads a local model itself.
      if(action === 'load-model') { engine.open(); return; }
      // DREAM-798: these two are reached only before a conversation is running; once it runs they read
      // "Change model" and "Open workspace" and work in the page.
      feedback('In a browser the agent and the folder are chosen when Dream is started (--provider, --model, '
        + '--workspace). Once a conversation is running, Change model and Open workspace change them here.');
    }
    // DREAM-800: Load model in a browser. The page asks the session, which runs the desktop window's own load
    // and unload (dream/local/page_engine.py): the same checks of the cards, the same polite stop.
    const engine = (() => {
      const box = find('dream-home-engine'), state = find('dream-home-engine-state'), list = find('dream-home-engine-list');
      const load = find('dream-home-engine-load'), unload = find('dream-home-engine-unload'), use = find('dream-home-engine-use');
      let chosen = '', timer = null, armed = false, busy = false, last = '';
      async function ask(payload) {
        const reply = await fetch('/api/control', {method:'POST',
          headers:{'Content-Type':'application/json', 'X-Dream-Token':dreamToken()}, body:JSON.stringify(payload)});
        const data = await reply.json().catch(() => ({}));
        if(!reply.ok || data.error) throw new Error(data.error || `Dream answered ${reply.status}.`);
        return data.result;
      }
      function draw(s) {
        clearTimeout(timer); armed = false;
        const models = s.models || [];
        if(!models.some(model => model.id === chosen)) chosen = '';
        state.textContent = s.message || '';
        list.replaceChildren(...models.map(model => {
          const row = document.createElement('button');
          row.type = 'button'; row.setAttribute('role', 'radio'); row.dataset.id = model.id;
          row.textContent = model.label; row.setAttribute('aria-checked', String(model.id === chosen));
          row.onclick = () => {
            chosen = model.id; load.disabled = busy;
            for(const other of list.children) other.setAttribute('aria-checked', String(other === row));
          };
          return row;
        }));
        list.hidden = !models.length;
        load.hidden = !s.load || !models.length; load.disabled = busy || !chosen;
        unload.hidden = !s.unload; unload.textContent = 'Unload model';
        use.hidden = s.state !== 'loaded';
        if(s.state === 'loading') timer = setTimeout(() => refresh(false), 1500);
        // A load that ended without a model (its reason is the message): show the models again.
        else if(s.state === 'empty' && !models.length && last === 'loading') refresh(true);
        else if(s.state === 'empty' && !models.length && s.listed)
          state.textContent = (s.message ? s.message + ' ' : '') + 'No local model files were found. Put them in '
            + '~/models, or set DREAM_MODELS_DIR, and press Load model again.';
        last = s.state;
      }
      async function refresh(models) {
        if(box.hidden) return;
        try { const s = await ask({action:'local_engine_status', models}); s.listed = models; draw(s); }
        catch(error) { state.textContent = 'Could not read the local model state: ' + error.message; }
      }
      async function act(payload) {
        if(busy) return;
        busy = true; load.disabled = unload.disabled = true;
        try { const s = await ask(payload); s.listed = payload.action === 'local_engine_unload'; draw(s); }
        catch(error) { state.textContent = error.message; }
        finally { busy = false; unload.disabled = false; load.disabled = !chosen; }
      }
      load.onclick = () => { if(chosen) act({action:'local_engine_load', id:chosen}); };
      unload.onclick = () => {
        if(!armed) { armed = true; unload.textContent = 'Press again to unload'; return; }
        act({action:'local_engine_unload'});
      };
      use.onclick = () => {
        // Chat's own Main model choice, opened with the local provider chosen in it. He still presses
        // "Use as main" there: the conversation changes model on his word, not on a load.
        navigate('chat'); document.getElementById('cw-main-model')?.click();
        let tries = 0;
        const pick = setInterval(() => {
          const provider = document.querySelector('#cw-dialog select[aria-label="Main provider"]');
          if(provider || ++tries > 60) clearInterval(pick);
          if(provider && provider.value !== 'machx' && [...provider.options].some(o => o.value === 'machx' && !o.disabled)) {
            provider.value = 'machx'; provider.dispatchEvent(new Event('change', {bubbles:true}));
          }
        }, 150);
      };
      find('dream-home-engine-close').onclick = () => { clearTimeout(timer); box.hidden = true; };
      return {open() {
        box.hidden = false; state.textContent = 'Looking for local models…';
        refresh(true); box.scrollIntoView({block:'nearest'});
      }};
    })();
    function accounts(source = 'dream-home-accounts') {
      window.dispatchEvent(new CustomEvent('dream:settings-open', {detail:{section:'accounts', source}}));
    }
    function update() {
      const session = window.DREAM_SESSION || {};
      const key = JSON.stringify([session.session_id, session.workspace, session.startup_only, session.settings_only]);
      if(key !== sessionKey) {
        sessionKey = key;
        generation++;
        loading?.abort();
        loading = null;
        find('dream-recovery').replaceChildren();
      }
      const connected = !!session.session_id && !session.startup_only && !session.settings_only;
      page.dataset.connected = String(connected);
      find('dream-home-intro').textContent = connected ? 'Your agent is connected. Open Chat to continue your work.' :
        'Choose an agent and a workspace. Then open Chat to begin.';
      find('dream-home-agent').textContent = connected ? [session.provider, session.model].filter(Boolean).join(' · ') :
        'Connect Claude, Codex, Gemini or Grok, or use a model on this computer.';
      find('dream-home-connect').textContent = connected ? 'Change model' : 'Choose an agent';
      find('dream-home-path').textContent = session.workspace || 'Choose a folder for your work.';
      find('dream-home-workspace').textContent = connected ? 'Open workspace' : 'Choose workspace';
      find('dream-home-chat-note').textContent = connected ? 'Continue this conversation. Your current connection stays open.' :
        'Connect an agent before sending a message. You can explore Chat now.';
      find('dream-home-session').textContent = connected ? 'Connected to this chat' : 'No agent connected. Browsing Home and Settings does not start a model.';
      find('dream-home-saved').hidden = !connected;
    }
    find('dream-home-connect').onclick = () => {
      if(page.dataset.connected === 'true') {
        navigate('chat');
        document.getElementById('cw-main-model')?.click();
      } else setup('setup');
    };
    find('dream-home-workspace').onclick = () => page.dataset.connected === 'true' ? navigate('projects') : setup('workspace');
    find('dream-resume').onclick = () => navigate('chat');
    find('dream-home-load').onclick = () => setup('load-model');
    find('dream-home-accounts').onclick = () => accounts();
    async function refresh() {
      update();
      if(page.dataset.connected !== 'true' || !find('dream-home-saved').open || loading) return;
      const version = generation, controller = new AbortController();
      loading = controller;
      const timer = setTimeout(() => controller.abort(), 8000);
      const box = find('dream-recovery');
      box.textContent = 'Reading saved run records…';
      try {
        const response = await fetch('/api/project/recovery', {cache:'no-store', signal:controller.signal, headers:{'X-Dream-Token':TOKEN}});
        const data = await response.json();
        if(version !== generation) return;
        if(!response.ok) throw new Error(data.error || 'Saved runs are unavailable.');
        box.replaceChildren();
        for(const run of (data.runs || []).slice(0,10)) box.append(element('p', [run.run_id, run.state || run.status || 'Outcome unreported'].filter(Boolean).join(' · ')));
        if(!box.children.length) box.append(element('p', data.message || 'No saved runs in this workspace.'));
      } catch(error) {
        if(version !== generation) return;
        box.replaceChildren(element('p', 'Saved runs could not be read. Your current chat is unchanged.'));
        const retry = element('button', 'Try again', {type:'button'});
        retry.onclick = refresh;
        box.append(retry);
      } finally { clearTimeout(timer); if(loading === controller) loading = null; }
    }
    find('dream-home-saved').addEventListener('toggle', () => { if(find('dream-home-saved').open) refresh(); });
    window.addEventListener('dream:session', () => { update(); feedback(''); if(find('dream-home-saved').open) refresh(); });
    update();
    return {element:page, refresh, setup};
  }
  window.DreamHome = {create};
})();
