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
      // DREAM-798: a person in a browser may have no desktop app to open (a Mac, Windows, a server).
      feedback('In a browser these are chosen when Dream is started: the agent with --provider and --model, the folder '
        + 'with --workspace, a local model with "dream local --gui" in a terminal. The desktop app changes them from here.');
    }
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
