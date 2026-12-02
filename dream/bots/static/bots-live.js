/* Live Bots: authenticated snapshots, serialized writes, and local drafts. Never replay a write on reconnect. */
(() => {
  'use strict';
  const root = document.getElementById('dream-bots');
  root.classList.add('bt-live');
  let token = new URLSearchParams(location.hash.slice(1)).get('token') || '';
  try {if(token) sessionStorage.setItem('dream-bots-token', token); else token = sessionStorage.getItem('dream-bots-token') || '';} catch {}
  history.replaceState(null, '', location.pathname + location.search);
  let ui, socket, reconnect, watchdog, poll, login = null, writes = Promise.resolve(), loading = false;
  let readSequence = 0, appliedRead = 0, snapshotVersion = 0;
  let signinBusy = false, signinRefreshing = false, signinMessage = '';
  const signinPending = () => ['pending','verifying'].includes(login?.state);
  // The timing hook keeps silence tests fast; production allows 45 seconds without a frame.
  const heartbeatOverride = window.DreamBotsLiveTiming?.heartbeatMs;
  const HEARTBEAT_MS = Number.isInteger(heartbeatOverride) && heartbeatOverride > 0 ? heartbeatOverride : 45000;
  const inFlight = new Set();
  const node = (tag, text, attrs = {}) => {
    const n = document.createElement(tag); if(text) n.textContent = text;
    for(const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n;
  };
  const button = (text, fn, attrs = {}) => {const n = node('button', text, {type: 'button', class: 'bt-pill', ...attrs}); n.onclick = fn; return n;};
  const status = node('div', '', {class: 'bt-connection', role: 'status', 'aria-live': 'polite'});
  const error = node('div', '', {class: 'bt-live-error', role: 'alert'}); error.hidden = true;
  function notice(text, failed = false){
    const target = failed ? error : status; target.textContent = text; target.hidden = !text;
    if(failed) target.append(button('Dismiss', () => {target.hidden = true;}, {'aria-label': 'Dismiss error'}));
  }
  function requestError(message, retryable){return Object.assign(new Error(message), {retryable});}
  async function request(path, body){
    let response;
    try {
      response = await fetch(path, {method: body ? 'POST' : 'GET', cache: 'no-store', credentials: 'same-origin',
        headers: {'X-Dream-Token': token, ...(body ? {'Content-Type': 'application/json'} : {})},
        ...(body ? {body: JSON.stringify(body)} : {}), signal: AbortSignal.timeout(body?.type === 'signin-refresh' ? 65000 : 30000)});
    } catch(err){throw requestError('Could not reach Dream. ' + err.message, true);}
    const clientError = response.status >= 400 && response.status < 500;
    let value;
    try {value = await response.json();}
    catch {throw requestError(`Dream returned an unreadable response (${response.status}).`, !clientError);}
    if(!response.ok) throw requestError(value?.error || `Dream answered ${response.status}.`, response.status >= 500);
    if(!value || typeof value !== 'object' || Array.isArray(value)) throw requestError('Dream returned an unreadable response.', true);
    if(value.error) throw requestError(value.error, false);
    return value;
  }
  async function writeAction(body){
    try {return await request('/api/act', body);}
    catch(err){
      if(!['send', 'create'].includes(body.type) || !err.retryable) throw err;
      notice('Connection interrupted. Retrying once…');
      await new Promise(resolve => setTimeout(resolve, 1000));
      // The host can return the first result if that request reached it. Never mint another nonce here.
      return await request('/api/act', body);
    }
  }
  async function refresh(){
    const sequence = ++readSequence, version = snapshotVersion;
    const data = await request('/api/state');
    if(sequence >= appliedRead && version === snapshotVersion){appliedRead = sequence; if(ui) ui.update(data); else window.DreamBotsSample = data;}
    return data;
  }
  function dispatch(type, p = {}, sel = ui?.state.sel, checks = null){
    // Capture selection and payload before waiting for earlier writes, so changing bots cannot redirect an action.
    const body = structuredClone({type, p, sel: sel?.id ? sel : null});
    const fingerprint = JSON.stringify(body);
    if(inFlight.has(fingerprint)) return Promise.resolve(null);
    inFlight.add(fingerprint);
    if(['send', 'create', 'group-create'].includes(type)) body.p.nonce = crypto.randomUUID();
    const task = writes.then(async () => {
      notice('Saving…');
      try {
        if(checks?.beforeWrite) await checks.beforeWrite();
        const result = await writeAction(body); error.hidden = true;
        if(checks){
          const data = await refresh();
          checks.confirm(result, data);
          notice('Connected');
          return result;
        }
        try {await refresh(); notice('Connected');}
        catch(err){notice('Saved, but the latest state could not be loaded. Reconnecting…'); scheduleReconnect();}
        return result;
      } catch(err){
        if(checks?.failed) checks.failed(err);
        notice(checks ? 'Access update could not be confirmed: ' + err.message : 'Action failed: ' + err.message.replace(/[.!]$/, '') + '. Your draft is kept. If the connection was interrupted, check the conversation before sending again.', true);
        notice(socket?.readyState === WebSocket.OPEN ? 'Connected' : 'Disconnected');
        return null;
      } finally {inFlight.delete(fingerprint);}
    });
    writes = task.catch(() => {});
    return task;
  }
  function scheduleReconnect(){
    if(reconnect) return;
    reconnect = setTimeout(async () => {reconnect = null; try {await refresh(); connect();} catch(err){notice('Disconnected. Retrying…'); scheduleReconnect();}}, 2000);
  }
  function touchSocket(ws){
    clearTimeout(watchdog);
    watchdog = setTimeout(() => {
      if(socket !== ws) return;
      notice('No updates from Dream. Reconnecting…');
      socket = null; // A dead peer may never finish the close handshake. Do not wait for onclose.
      ws.close();
      scheduleReconnect();
    }, HEARTBEAT_MS);
  }
  function connect(){
    if(socket && [WebSocket.OPEN, WebSocket.CONNECTING].includes(socket.readyState)) return;
    const ws = socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws?token=${encodeURIComponent(token)}`);
    touchSocket(ws);
    ws.onopen = () => {if(socket === ws){touchSocket(ws); notice('Connected');}};
    ws.onmessage = event => {
      if(socket !== ws) return;
      touchSocket(ws); // hello, ping and every other frame prove the connection is still alive.
      try {const msg = JSON.parse(event.data); if(msg.kind === 'snapshot'){snapshotVersion++; ui.update(msg.data);}}
      catch(err){notice('Could not read an update. Reconnecting…'); ws.close();}
    };
    ws.onclose = () => {if(socket === ws){clearTimeout(watchdog); notice('Disconnected. Retrying…'); scheduleReconnect();}};
    ws.onerror = () => ws.close();
  }
  // Native dialogs provide keyboard focus containment and Escape without competing with the page's Settings modal.
  function form(title, fields, submit, label = 'Create'){
    const dialog = node('dialog', '', {class: 'bt-live-dialog', 'aria-label': title});
    const f = node('form'), heading = node('h2', title), err = node('p', '', {role: 'alert'}), controls = {};
    f.append(heading);
    for(const field of fields){
      const l = node('label', field.label, {class: 'bt-field'});
      let input;
      if(field.options){input = node('select', '', {class: 'bt-select', ...(field.multiple ? {multiple: '', size: '5'} : {})});
        for(const [value, text] of field.options) input.append(node('option', text, {value}));}
      else input = node(field.long ? 'textarea' : 'input', '', {class: field.long ? 'bt-editor short' : 'bt-input'});
      input.name = field.key; input.required = field.required !== false; if(field.max) input.maxLength = field.max;
      if(field.multiple){for(const option of input.options) option.selected = (field.value || []).includes(option.value);}
      else input.value = field.value || ''; l.append(input); f.append(l); controls[field.key] = input;
    }
    const actions = node('div', '', {class: 'bt-bar'}), save = node('button', label, {type: 'submit', class: 'bt-pill gold'});
    actions.append(button('Cancel', () => dialog.close()), save); f.append(err, actions);
    f.onsubmit = async event => {
      event.preventDefault(); save.disabled = true; err.textContent = '';
      const values = Object.fromEntries(Object.entries(controls).map(([key, n]) => [key, n.multiple ? [...n.selectedOptions].map(o => o.value) : n.value]));
      try {const result = await submit(values); if(result && result !== 'continue') dialog.close(); else if(result !== 'continue') err.textContent = 'Could not save. Your entries are kept. See the error message.';}
      catch(e){err.textContent = e.message;} finally {save.disabled = false;}
    };
    dialog.append(f); root.append(dialog); dialog.addEventListener('close', () => dialog.remove()); dialog.showModal();
    return dialog;
  }
  function confirm(title, action){return form(title, [], action, 'Confirm');}
  function createForm(kind){
    const sel = {...ui.state.sel};
    const fields = [{key: 'name', label: 'Name', max: 60}];
    if(kind === 'group') fields.push({key:'instructions',label:'Group purpose and instructions',long:true,max:20000,required:false}, {key: 'members', label: 'Bots (select two or more)', multiple: true, options: ui.data.bots.map(b => [b.id, b.name])});
    else fields.push({key: kind === 'skill' ? 'text' : 'instruction', label: kind === 'skill' ? 'Playbook' : 'What it does each time', long: true, max: kind === 'skill' ? 16000 : 4000});
    return form('New ' + kind, fields, async values => {
      if(kind === 'group' && values.members.length < 2) throw new Error('Choose at least two bots.');
      // UI navigation may move while a dialog is open; its action belongs to its original bot.
      ui.state.sel = sel;
      const payload = kind === 'routine' ? {routine: {...values, every: 'day', at: '09:00', tz: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC', on: false}} : values;
      return await ui.act(kind === 'group' ? 'group-create' : kind + '-new', payload);
    });
  }
  function groupEdit(group, initial = 'Instructions'){
    const sel = {kind:'group',id:group.id};
    const fields = [{key:'name',label:'Name',value:group.name,max:60},
      {key:'instructions',label:'Group purpose and instructions',long:true,max:20000,required:false,value:group.instructions || ''},
      {key:'members',label:'Bots (select two or more)',multiple:true,value:group.members,options:ui.data.bots.map(b => [b.id,b.name])},
      ...ui.data.bots.map(b => ({key:'role:' + b.id,label:b.name + ' group role',value:group.roles?.[b.id] || '',max:500,required:false}))];
    const dialog = form('Group settings',fields,async values => {
      if(values.members.length < 2) throw new Error('Choose at least two bots.');
      return dispatch('group-save',{name:values.name,instructions:values.instructions,members:values.members,
        roles:Object.fromEntries(values.members.map(id => [id,values['role:' + id] || '']))},sel);
    },'Save changes');
    dialog.classList.add('bt-group-workspace');
    const f = dialog.querySelector('form'), heading = f.querySelector('h2');
    const tabs = node('div','',{class:'bt-detail-tabs',role:'tablist','aria-label':'Group workspace'});
    const help = node('p','',{class:'bt-help'}), files = node('section','',{'aria-label':'Project files'});
    heading.after(tabs,help); f.querySelector('[role=alert]').before(files);
    let chosen = initial, filesLoaded = false;
    const select = (tab,focus=false) => {
      chosen = tab;
      for(const button of tabs.children){const active = button.textContent === tab;button.setAttribute('aria-selected',String(active));button.tabIndex=active?0:-1;if(active && focus) button.focus();}
      for(const label of f.querySelectorAll(':scope > .bt-field')){
        const input = label.querySelector('[name]'), key=input.name;
        label.hidden = tab === 'Files' || (tab === 'Instructions' ? !['name','instructions'].includes(key) : ['name','instructions'].includes(key));
        if(key.startsWith('role:')) label.hidden ||= ![...f.elements.members.selectedOptions].some(o => o.value === key.slice(5));
      }
      help.textContent = tab === 'Instructions' ? 'Shared purpose and instructions reach every member on each group turn. Personal permissions still apply.' : tab === 'Members' ? 'Roles apply within this group. Each companion keeps its own instructions and memory.' : 'Shared project references are available to group members. Adding or removing a file takes effect immediately for future messages.';
      files.hidden = tab !== 'Files';
      if(tab === 'Files' && !filesLoaded){filesLoaded=true;groupFiles(group,files);}
    };
    for(const tab of ['Instructions','Members','Files']) tabs.append(button(tab,()=>select(tab),{role:'tab',class:''}));
    tabs.onkeydown = e => {const names=['Instructions','Members','Files'],step={ArrowLeft:-1,ArrowRight:1}[e.key];const i=step?(names.indexOf(chosen)+step+3)%3:e.key==='Home'?0:e.key==='End'?2:null;if(i!==null){e.preventDefault();select(names[i],true);}};
    f.elements.members.onchange=()=>select(chosen);
    select(initial,true); return dialog;
  }
  function groupFiles(group,container){
    const sel={kind:'group',id:group.id}, list=node('ul','',{class:'bt-group-file-list'}), status=node('p','',{role:'status',class:'bt-help'}), err=node('p','',{role:'alert',class:'bt-help warn'});
    const preview=node('pre','',{class:'bt-group-file-preview'});preview.hidden=true;
    const input=node('input','',{type:'file',accept:'.md,.txt,.csv,.json','aria-label':'Choose project reference'});
    const add=button('Add project reference',()=>input.click()), retry=button('Refresh files',()=>refresh());input.hidden=true;
    container.append(add,input,retry,status,err,list,preview);
    async function refresh(){
      status.textContent='Loading project files…';err.textContent='';
      const result=await dispatch('group-files',{},sel);
      if(!container.isConnected)return;
      if(!result){status.textContent='';err.textContent='Could not load project files. Try Refresh files.';return;}
      list.replaceChildren();status.textContent=result.files.length?'':'No project files yet. Add a text, Markdown, CSV or JSON reference.';
      for(const file of result.files){
        const li=node('li'),name=node('span',file.name),read=button('View',async()=>{
          read.disabled=true;const value=await dispatch('group-file-read',{name:file.name},sel);read.disabled=false;
          if(value){preview.textContent=value.text;preview.hidden=false;}else err.textContent='Could not read this file. Refresh the list and try again.';
        },{'aria-label':'View '+file.name});
        const remove=button('Remove',()=>confirm('Remove '+file.name+' from this group?',async()=>{
          const result=await dispatch('group-file-remove',{name:file.name},sel);if(result){preview.hidden=true;await refresh();}return result;
        }),{'aria-label':'Remove '+file.name});li.append(name,read,remove);list.append(li);
      }
    }
    input.onchange=async()=>{
      const file=input.files[0];if(!file)return;err.textContent='';
      if(!/\.(md|txt|csv|json)$/i.test(file.name)||file.size>128*1024){err.textContent='Choose a Markdown, text, CSV or JSON file up to 128 KiB.';input.value='';return;}
      add.disabled=true;status.textContent='Adding project reference…';
      try{const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());const result=await dispatch('group-file-add',{name:file.name,text},sel);if(result){input.value='';await refresh();}else {status.textContent='';err.textContent='Could not add this file. Choose it again to retry.';}}
      catch{status.textContent='';err.textContent='This file is not readable UTF-8 text. Choose a text reference.';}
      finally{add.disabled=false;input.value='';}
    };
    refresh();
  }
  function identityEdit(bot){
    return form('Edit name and title', [{key:'name',label:'Name',max:60,value:bot.name},
      {key:'label',label:'Title',max:160,value:bot.label || '',required:false}],
      values => dispatch('identity-save', values, {kind:'bot',id:bot.id}), 'Save changes');
  }
  function library(){
    const sel = {...ui.state.sel}, skills = ui.data.LIBRARY || [];
    if(!skills.length){const d = form('Dream skills', [], () => true, 'Close');
      d.querySelector('h2').after(node('p', 'No installed skills are available to import.')); return d;}
    const d = form('Add from Dream’s skills', [{key: 'id', label: 'Skill', options: skills.map(s => [s.id, s.name]), value: skills[0].id}],
      values => dispatch('library-skill-import', values, sel), 'Import skill');
    const about = node('p', skills[0].about || '', {class: 'bt-help'}), select = d.querySelector('select');
    select.after(about); select.onchange = () => {about.textContent = skills.find(s => s.id === select.value)?.about || '';};
    return d;
  }
  function viewer(title){
    const d = node('dialog', '', {class: 'bt-live-dialog bt-file-dialog', 'aria-label': title}), body = node('div', '', {class: 'bt-resource-body'});
    d.append(node('h2', title), body, button('Close', () => d.close()));
    root.append(d); d.addEventListener('close', () => d.remove()); d.showModal(); return {d, body};
  }
  const fileQuery = (bot, file) => new URLSearchParams({bot, area: file.area || 'reference', path: file.path || file.name});
  async function download(bot, file, onError){
    try {
      const response = await fetch('/api/file?' + fileQuery(bot, file) + '&download=1', {headers: {'X-Dream-Token': token}, cache: 'no-store', signal: AbortSignal.timeout(30000)});
      if(!response.ok){const value = await response.json(); throw new Error(value.error || 'Download failed.');}
      const url = URL.createObjectURL(await response.blob()), a = node('a', '', {href: url, download: file.name || file.path.split('/').pop()});
      root.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch(err){if(onError) onError(err.message); else notice('Could not download: ' + err.message, true);}
  }
  async function preview(bot, file){
    const {d, body} = viewer(file.name || file.path); body.textContent = 'Loading preview…';
    try {
      const data = await request((file.artifact ? '/api/artifact?' : '/api/file?') + fileQuery(bot, file)); if(!d.open) return;
      body.replaceChildren();
      if(data.preview === 'text') body.append(node('pre', data.text || '', {class: 'bt-pre'}));
      else if(data.preview === 'image' && /^image\/(png|jpeg|gif|webp)$/.test(data.mime)){
        const bytes = Uint8Array.from(atob(data.base64), c => c.charCodeAt(0)), url = URL.createObjectURL(new Blob([bytes], {type: data.mime}));
        body.append(node('img', '', {src: url, alt: file.name || file.path, class: 'bt-preview-image'}));
        d.addEventListener('close', () => URL.revokeObjectURL(url), {once: true});
      } else if(file.artifact && data.preview === 'html' && typeof data.html === 'string'){
        body.append(node('p','Static preview · scripts and network disabled',{class:'bt-help'}),node('iframe','',{sandbox:'',srcdoc:data.html,referrerpolicy:'no-referrer',title:'Static preview of ' + (file.name || file.path),class:'bt-static-preview'}));
      } else if(file.artifact && ['audio','video'].includes(data.preview) && /^(audio|video)\/[a-z0-9.+-]+$/i.test(data.mime) && typeof data.base64 === 'string'){
        const bytes = Uint8Array.from(atob(data.base64),c=>c.charCodeAt(0)), url = URL.createObjectURL(new Blob([bytes],{type:data.mime}));
        const media=node(data.preview,'',{controls:'',preload:'metadata',src:url,class:'bt-media-preview'});
        media.onerror=()=>{if(d.open)body.append(node('p','This media could not be decoded. Download it to open it in another app.',{role:'alert'}));};body.append(media);
        d.addEventListener('close',()=>URL.revokeObjectURL(url),{once:true});
      } else body.append(node('p', 'This file has no preview. Download it to open it in an appropriate app.'));
      if(data.reason) body.append(node('p',data.reason,{class:'bt-help'}));
      if(data.truncated) body.append(node('p', 'Preview shortened. Download the file for its full contents.', {class: 'bt-help'}));
      const error = node('p','',{role:'alert'});
      body.append(button('Download', () => download(bot, file, message => {if(d.open) error.textContent = 'Could not download: ' + message;})),error);
    } catch(err){body.replaceChildren(node('p', err.message, {role: 'alert'}), button('Retry preview', () => {d.close(); preview(bot, file);}));}
  }
  async function files(bot){
    const {d, body} = viewer('Bot files'); body.textContent = 'Loading files…';
    try {
      const result = await request('/api/files?' + new URLSearchParams({bot})); if(!d.open) return;
      body.replaceChildren();
      for(const [area, title] of [['output', 'Outputs'], ['reference', 'References']]){
        body.append(node('h3', title)); const items = result.files.filter(f => f.area === area);
        if(!items.length) body.append(node('p', 'No ' + title.toLowerCase() + ' yet.', {class: 'bt-help'}));
        for(const file of items){const row = node('div', '', {class: 'bt-resource-row'});
          row.append(node('span', file.path + ' · ' + file.size.toLocaleString() + ' bytes'),
            button('Preview', () => preview(bot, file), {'aria-label': 'Preview ' + file.path}),
            button('Download', () => download(bot, file), {'aria-label': 'Download ' + file.path})); body.append(row);}
      }
      if(result.truncated) body.append(node('p', 'This list was shortened. Open the bot folder to browse all files.', {class: 'bt-help'}));
    } catch(err){body.replaceChildren(node('p', err.message, {role: 'alert'}), button('Retry files', () => {d.close(); files(bot);}));}
  }
  // Expensive summaries are fetched on opening or explicit refresh, never on chat snapshots.
  const measured = value => Number.isFinite(value) && value >= 0 ? value.toLocaleString() : 'Unknown';
  const botName = id => ui.data.bots.find(b => b.id === id)?.name || ('Unavailable bot (' + id + ')');
  const dateLabel = value => {const d = new Date(typeof value === 'number' ? value * 1000 : value); return value != null && Number.isFinite(d.getTime()) ? d.toLocaleString() : 'Unknown time';};
  let usageView;
  function usage(mount){
    if(!usageView){
      const box = node('section','',{class:'bt-usage','aria-label':'Observed usage'}), bar = node('div','',{class:'bt-bar'}), content = node('div','',{class:'bt-usage-content'});
      const status = node('p','',{class:'bt-help',role:'status'}), error = node('p','',{class:'bt-help warn',role:'alert'});
      const view = {box, sequence:0, busy:false};
      const refresh = button('Refresh usage',()=>load(),{'data-key':'prefs:usage:refresh'});
      bar.append(refresh,status); box.append(node('p','Observed request usage retained by Dream. Missing reports remain unknown. These numbers are not billing, prices, or remaining quota.',{class:'bt-help'}),bar,error,content);
      function tokens(t){
        const list = node('dl','',{class:'bt-usage-tokens'});
        for(const [key,label,short] of [['input_tokens','Input tokens','input'],['output_tokens','Output tokens','output'],['cache_read_tokens','Cache read tokens','cache_read'],['cache_creation_tokens','Cache creation tokens','cache_creation']]){
          const item = node('div'), help = [];
          item.append(node('dt',label),node('dd',measured(t?.[key])));
          for(const [suffix,text] of [['reported_requests','reported'],['missing_requests','missing'],['partial_requests','partial']]){
            const count = t?.[short + '_' + suffix]; if(Number.isFinite(count) && count > 0) help.push(count.toLocaleString() + ' ' + text);
          }
          item.append(node('p',help.join(' · ') || (t?.[key] == null ? 'No report available' : 'Observed'),{class:'bt-help'})); list.append(item);
        }
        return list;
      }
      function render(data){
        content.replaceChildren();
        const totals = data.totals || {}, statuses = Object.entries(totals.statuses || {}).map(([key,value]) => key + ': ' + measured(value)).join(' · ');
        content.append(node('h4',measured(totals.runs) + ' observed runs'),node('p',statuses,{class:'bt-help'}),tokens(totals.tokens));
        content.append(node('p','Cache counts are separate reported components; do not add them again to input tokens. Partial reports may omit usage.',{class:'bt-help'}));
        if(totals.unknown_runs) content.append(node('p',measured(totals.unknown_runs) + ' runs have unknown usage coverage.',{class:'bt-help'}));
        content.append(node('h4','By bot and model'));
        if(!data.groups?.length) content.append(node('p','No observed runs yet.',{class:'bt-help'}));
        for(const group of data.groups || []){
          const row = node('section','',{class:'bt-usage-group'});
          row.append(node('h5',botName(group.bot_id)),node('p',[group.provider || 'Unknown provider',group.model || 'Unknown model',measured(group.runs) + ' runs'].join(' · '),{class:'bt-help'}),tokens(group.tokens));
          if(group.unknown_runs) row.append(node('p',measured(group.unknown_runs) + ' runs have unknown usage coverage.',{class:'bt-help'}));
          content.append(row);
        }
        content.append(node('h4','Recent runs'));
        const recent = node('ol','',{class:'bt-usage-recent'});
        for(const run of data.recent || []){const item = node('li');item.append(node('b',botName(run.bot_id)),node('span',[run.provider || 'Unknown provider',run.model || 'Unknown model',run.status || 'Unknown status',dateLabel(run.started_at)].join(' · ')),node('span','Input: ' + measured(run.tokens?.input_tokens) + ' · Output: ' + measured(run.tokens?.output_tokens)));recent.append(item);}
        content.append(recent);
        if(data.retention) content.append(node('p','Retention: up to ' + measured(data.retention.max_runs) + ' runs. ' + measured(data.retention.pruned_runs) + ' older runs pruned.',{class:'bt-help'}));
      }
      async function load(){
        const sequence = ++view.sequence; view.busy = true; refresh.disabled = true; error.textContent = ''; status.textContent = 'Loading usage…';
        try {const data = await request('/api/usage'); if(sequence !== view.sequence || ui.state.prefs !== 'usage') return; render(data); status.textContent = 'Usage updated.';}
        catch(err){if(sequence === view.sequence && ui.state.prefs === 'usage'){error.textContent = 'Could not load usage: ' + err.message; status.textContent = 'Use Refresh usage to retry. Previous figures, if any, are unchanged.';}}
        finally {if(sequence === view.sequence){view.busy = false;refresh.disabled = false;}}
      }
      view.load = load; usageView = view;
    }
    const opening = !usageView.box.isConnected;
    mount.append(usageView.box);
    if(opening) usageView.load();
  }
  function artifacts(){
    const d = node('dialog','',{class:'bt-live-dialog bt-artifacts-dialog','aria-label':'All bot artifacts'});
    const head = node('header','',{class:'bt-artifacts-head'}), back = button('Back to Bots',()=>d.close()), title = node('h2','Artifacts');
    head.append(back,title); d.append(head);
    const filters = node('div','',{class:'bt-artifact-filters'}), search = node('input','',{type:'search',class:'bt-input',placeholder:'Search artifacts','aria-label':'Search artifacts'});
    const bot = node('select','',{class:'bt-select','aria-label':'Filter by bot'}), type = node('select','',{class:'bt-select','aria-label':'Filter by file type'});
    const layout = node('div','',{class:'bt-bar','aria-label':'Artifact layout'}), grid = button('Grid',()=>setLayout('grid'),{'aria-pressed':'true'}), list = button('List',()=>setLayout('list'),{'aria-pressed':'false'});
    const refresh = button('Refresh artifacts',()=>load()), status = node('p','',{class:'bt-help',role:'status'}), errors = node('div','',{class:'bt-help warn',role:'alert'}), content = node('div','',{class:'bt-artifact-items','data-layout':'grid'});
    layout.append(grid,list); filters.append(search,bot,type,layout,refresh); d.append(filters,status,errors,content);
    let rows = [], sequence = 0, loaded = false, busy = false;
    function setLayout(value){content.dataset.layout = value;grid.setAttribute('aria-pressed',String(value==='grid'));list.setAttribute('aria-pressed',String(value==='list'));}
    function options(select, items, label){const chosen=select.value;select.replaceChildren(node('option',label,{value:''}));for(const [value,text]of items)select.append(node('option',text,{value}));if([...select.options].some(o=>o.value===chosen))select.value=chosen;}
    options(bot,[],'All bots');options(type,[],'All file types');
    function render(){
      const q=search.value.trim().toLowerCase(), matches=rows.filter(r=>(!bot.value||r.bot_id===bot.value)&&(!type.value||r.type===type.value)&&(!q||[r.title,r.name,r.path,r.bot_name].join(' ').toLowerCase().includes(q)));
      content.replaceChildren();
      if(!matches.length && loaded) content.append(node('p',rows.length ? 'No artifacts match these filters.' : 'No output artifacts yet. Files created by bots will appear here.',{class:'bt-artifact-empty'}));
      for(const row of matches){
        const item=node('article','',{class:'bt-artifact-item'}), actions=node('div','',{class:'bt-bar'}), error=node('p','',{class:'bt-help warn',role:'alert'});
        item.append(node('h3',row.title||row.name),node('p',row.bot_name||'Unknown bot',{class:'bt-help'}),node('p',row.path,{class:'bt-artifact-path'}),node('p',[row.type||'File',measured(row.size)+' bytes',dateLabel(row.modified)].join(' · '),{class:'bt-help'}));
        const file={...row,area:'output',artifact:true}, previewButton=button('Preview',()=>preview(row.bot_id,file),{'aria-label':'Preview '+row.name}), downloadButton=button('Download',async()=>{
          downloadButton.disabled=true;error.textContent='';
          try {await download(row.bot_id,file,message=>{if(d.open)error.textContent='Could not download: '+message;});}
          finally {downloadButton.disabled=false;}
        },{'aria-label':'Download '+row.name});
        actions.append(previewButton,downloadButton);item.append(actions,error);content.append(item);
      }
      if(loaded&&!busy) status.textContent=matches.length.toLocaleString()+' of '+rows.length.toLocaleString()+' artifacts shown.';
    }
    search.oninput=render;bot.onchange=render;type.onchange=render;
    search.onkeydown=e=>{if(e.key==='Escape'&&search.value){e.preventDefault();e.stopPropagation();search.value='';render();}};
    async function load(){
      const mine=++sequence;busy=true;refresh.disabled=true;status.textContent='Loading artifacts…';errors.replaceChildren();
      try {const data=await request('/api/artifacts');if(!d.open||mine!==sequence)return;
        rows=Array.isArray(data.artifacts)?data.artifacts:[];loaded=true;busy=false;
        options(bot,[...new Map(rows.map(r=>[r.bot_id,r.bot_name||'Unknown bot'])).entries()],'All bots');
        options(type,[...new Set(rows.map(r=>r.type||'file'))].sort().map(t=>[t,t]),'All file types');
        render();
        if(data.truncated)errors.append(node('p','The artifact list was shortened. Refine your outputs or open an individual bot’s files to browse more.'));
        for(const problem of data.problems||[])errors.append(node('p',problem));
      } catch(err){if(d.open&&mine===sequence){errors.append(node('p','Could not load artifacts: '+err.message),button('Retry artifacts',()=>load()));status.textContent=loaded?'Previous results are unchanged.':'Artifacts could not be loaded.';}}
      finally {if(mine===sequence){busy=false;refresh.disabled=false;}}
    }
    root.append(d);d.addEventListener('close',()=>{sequence++;d.remove();const opener=root.querySelector('[data-key="side:artifacts"]');if(opener && !opener.getClientRects().length)ui.act('back');opener?.focus();});d.showModal();load();
  }

  function editSetup(message, sel){
    const value = message.draft;
    let fields;
    if(message.kind === 'instructions') fields = [{key: 'text', label: 'Instructions', value, long: true, max: 16000}];
    else if(message.kind === 'skill') fields = [{key: 'name', label: 'Name', value: value.name, max: 60}, {key: 'text', label: 'Playbook', value: value.text, long: true, max: 16000}];
    else fields = [{key: 'name', label: 'Name', value: value.name, max: 60}, {key: 'instruction', label: 'What it does each time', value: value.instruction, long: true, max: 4000},
      {key: 'at', label: 'Time (24-hour HH:MM)', value: value.at}, {key: 'tz', label: 'Time zone', value: value.tz}];
    const d = form('Edit ' + message.title, fields, values => dispatch('answer', {id: message.id, action: 'apply',
      draft: message.kind === 'instructions' ? values.text : {...value, ...values}}, sel), 'Apply changes');
    if(message.kind === 'routine') d.querySelector('h2').after(node('p', 'The proposed schedule is kept. This routine starts paused; adjust its frequency in Routines after applying it.', {class: 'bt-help'}));
    return d;
  }
  let appsMessage = '';
  const appAction = (type, p) => request('/api/act', {type, p, sel:null});
  async function reloadApps(){try {await refresh();} catch {scheduleReconnect();}}
  function appDialog(title, focusKey){
    const d = node('dialog', '', {class:'bt-live-dialog bt-app-dialog', 'aria-label':title});
    d.append(node('h2', title));
    d.addEventListener('keydown', event => {
      // WebKitGTK can report native reverse Tab as Unidentified while retaining
      // its Tab code/keyCode. Restrict the fallback to that shifted event.
      const reverseTab = event.key === 'Unidentified' && event.shiftKey && (event.code === 'Tab' || event.keyCode === 9);
      if(event.key !== 'Tab' && !reverseTab) return;
      const controls = [...d.querySelectorAll('button,input,select,textarea,a[href],[tabindex]')].filter(n=>n.tabIndex >= 0 && !n.disabled && n.getClientRects().length);
      const index = controls.indexOf(document.activeElement);
      if(index < 0 || (event.shiftKey ? index === 0 : index === controls.length - 1)){
        event.preventDefault();controls[event.shiftKey ? controls.length - 1 : 0]?.focus();
      }
    });
    const clearInputs = () => {for(const input of d.querySelectorAll('input')) input.value = '';};
    // Escape's cancel event precedes hiding; close is queued by the browser.
    d.addEventListener('cancel', clearInputs);
    d.addEventListener('close', () => {
      clearInputs();
      d.remove();
      const opener = [...root.querySelectorAll('[data-key]')].find(n => n.dataset.key === focusKey);
      (opener || root.querySelector('[data-key="prefs:apps:add"]'))?.focus();
    });
    root.append(d);
    return d;
  }
  function appConnection(server = null){
    const editing = !!server, d = appDialog(editing ? 'Edit ' + server.name : 'Add an MCP server', editing ? 'prefs:apps:edit:' + server.id : 'prefs:apps:add');
    const f = node('form'), err = node('p', '', {role:'alert', class:'bt-help warn'}), status = node('p', '', {role:'status', class:'bt-help'});
    const field = (label, input) => {const wrap = node('label', '', {class:'bt-field'}); input.setAttribute('aria-label',label); wrap.append(node('span', label), input); f.append(wrap); return wrap;};
    const select = choices => {const n = node('select', '', {class:'bt-select'}); for(const [value,label] of choices) n.append(node('option',label,{value})); return n;};
    const name = node('input', '', {class:'bt-input', required:'', maxlength:'64', autocomplete:'off', name:'name'});
    name.value = server?.id || ''; name.readOnly = editing; field('Server ID', name);
    if(editing) f.append(node('p', server.about || 'Saved connection', {class:'bt-help'}));
    else f.append(node('p','New connections are saved disabled. Enable them separately, then allow them for a bot.',{class:'bt-help'}));
    const replace = node('input', '', {type:'checkbox', class:'bt-check'});
    if(editing){const label = node('label', '', {class:'bt-app-replace'}); label.append(replace, node('span','Replace connection target')); f.append(label);}
    const transport = select([['http','Streamable HTTP'],['sse','SSE'],['stdio','Local command (stdio)']]);
    transport.value = server?.transport || 'http'; field('Transport', transport);
    const target = node('input', '', {class:'bt-input', maxlength:'4096', autocomplete:'off', spellcheck:'false', name:'target'}), targetField = field('Endpoint URL',target);
    const targetLabel = targetField.querySelector('span'), targetHelp = node('p','',{class:'bt-help'}); f.append(targetHelp);
    const auth = select([...(editing ? [['keep','Keep existing authentication']] : []), ['none','No authentication'],['bearer',editing ? 'Replace with bearer token' : 'Bearer token'],['header',editing ? 'Replace with custom header' : 'Custom header']]);
    field('Authentication', auth);
    const header = node('input', '', {class:'bt-input', maxlength:'128', autocomplete:'off', spellcheck:'false'}), headerField = field('Header name',header);
    const secret = node('input', '', {type:'password', class:'bt-input', maxlength:'8192', autocomplete:'new-password', spellcheck:'false'}), secretField = field('New credential',secret);
    const credentialHelp = node('p', editing && server.credential_configured ? 'A credential is configured. Its value is never shown. Replacing the target requires a new credential or explicit removal.' : 'Credentials are stored in the system keyring. Existing secrets are never shown.', {class:'bt-help'}); f.append(credentialHelp);
    const save = node('button',editing ? 'Save changes' : 'Add server',{type:'submit',class:'bt-pill gold'}), cancel = button('Cancel',()=>d.close()), actions = node('div','',{class:'bt-bar'});
    actions.append(cancel,save); f.append(err,status,actions); d.append(f);
    function controls(){
      const changing = !editing || replace.checked, local = transport.value === 'stdio';
      transport.disabled = !changing; targetField.hidden = !changing; target.disabled = !changing; target.required = changing;
      targetLabel.textContent = local ? 'Command and arguments' : 'Endpoint URL';
      target.setAttribute('aria-label',targetLabel.textContent);
      targetHelp.textContent = !changing ? 'The saved target is kept. Select Replace connection target to enter a new one.' : local ? 'Local commands run as trusted host integrations.' + (editing ? ' Replacing a command clears its previous environment overrides.' : '') : 'Enter the MCP endpoint supplied by the server developer, for example https://your-provider.example/mcp. A website address such as gmail.com is not a tool server. Use HTTPS, or HTTP on loopback.';
      for(const option of auth.options) if(['bearer','header'].includes(option.value))option.disabled = local;
      if(local && ['bearer','header'].includes(auth.value))auth.value = editing ? 'keep' : 'none';
      headerField.hidden = auth.value !== 'header'; header.required = auth.value === 'header'; header.disabled = headerField.hidden;
      secretField.hidden = !['bearer','header'].includes(auth.value); secret.required = !secretField.hidden; secret.disabled = secretField.hidden;
      if(secretField.hidden) secret.value = '';
      credentialHelp.textContent = editing && server.auth === 'legacy' && server.transport === 'stdio' && auth.value === 'none' ? 'No authentication also clears this command’s saved environment overrides.' : editing && server.credential_configured ? 'A credential is configured. Its value is never shown. Replacing the target requires a new credential or explicit removal.' : 'Credentials are stored in the system keyring. Existing secrets are never shown.';
      if(local)credentialHelp.textContent += ' Bearer tokens and custom headers are available for HTTP and SSE connections.';
    }
    replace.onchange = () => {if(!replace.checked){transport.value = server.transport; target.value = '';} controls();};
    transport.onchange = controls; auth.onchange = controls; controls();
    f.onsubmit = async event => {
      event.preventDefault(); err.textContent = ''; status.textContent = '';
      const changing = !editing || replace.checked;
      if(editing && changing && server.credential_configured && auth.value === 'keep'){
        err.textContent = 'Replacing the target requires a new credential or No authentication to remove the existing credential.'; auth.focus(); return;
      }
      const payload = editing ? {id:server.id,expected_revision:server.revision} : {name:name.value.trim()};
      if(changing){payload.transport = transport.value; payload.target = target.value.trim();}
      if(['bearer','header'].includes(auth.value)) payload.credential = {kind:auth.value,value:secret.value,...(auth.value === 'header' ? {name:header.value.trim()} : {})};
      else if(editing && auth.value === 'none') payload.clear_credential = true;
      save.disabled = true; status.textContent = 'Saving connection…';
      try {
        const result = await appAction(editing ? 'server-edit' : 'server-add',payload);
        appsMessage = result.message || (editing ? 'Connection saved. Any earlier check applies only to its previous revision.' : 'Server saved disabled.');
        if(result.cleanup_warning) appsMessage += ' ' + result.cleanup_warning;
        secret.value = ''; await reloadApps(); if(d.open) d.close();
      } catch(e){if(d.open){err.textContent = e.message + ' Your draft is kept. If the request was interrupted, check the saved connection before trying again.';status.textContent = '';}}
      finally {save.disabled = false; if(payload.credential) payload.credential.value = '';}
    };
    d.showModal();
  }
  function appDelete(server){
    const d = appDialog('Delete ' + server.name, 'prefs:apps:delete:' + server.id), err = node('p','',{role:'alert',class:'bt-help warn'});
    d.append(node('p','Delete this saved connection and revoke its tools? This does not uninstall its server program.',{class:'bt-help'}));
    const actions = node('div','',{class:'bt-bar'}), remove = button('Delete connection',async()=>{
      remove.disabled = true; err.textContent = '';
      try {const result = await appAction('server-delete',{id:server.id,expected_revision:server.revision});appsMessage = result.message || 'Connection deleted.';if(result.cleanup_warning) appsMessage += ' ' + result.cleanup_warning;await reloadApps();if(d.open)d.close();}
      catch(e){if(d.open)err.textContent = e.message;} finally {remove.disabled = false;}
    });
    actions.append(button('Cancel',()=>d.close()),remove);d.append(err,actions);d.showModal();
  }
  const appCheckText = record => {
    const labels = {running:'Checking initialize and tool listing…',cancelling:'Cancellation requested. Waiting for cleanup…',passed:'Recorded check passed',failed:'Recorded check failed',cancelled:'Check cancelled; cleanup completed.',stale:'Check is stale. The saved connection changed.'};
    let text = labels[record.state] || 'Check status unavailable.';
    if(record.state === 'passed' && Number.isInteger(record.tool_count)) text += ' · ' + record.tool_count + ' tools listed';
    if(record.finished_at) text += ' · ' + dateLabel(record.finished_at);
    return text;
  };
  function appVerify(server){
    const d = appDialog('Verify ' + server.name, 'prefs:apps:verify:' + server.id), status = node('p','',{role:'status','aria-live':'polite',class:'bt-help'}), err = node('p','',{role:'alert',class:'bt-help warn'});
    d.append(node('p','This records an initialize/list check, not continuous connection health. No tools are invoked. Disabled connections can be checked.',{class:'bt-help'}));
    if(server.transport === 'stdio') d.append(node('p','Verification starts this local command as a trusted host integration.',{class:'bt-help warn'}));
    d.append(node('p',server.about || server.name,{class:'bt-help'}),status,err);
    let job = null, starting = false, closed = false, timer = null, cancelling = false;
    const active = () => job && ['running','cancelling'].includes(job.state);
    const actions = node('div','',{class:'bt-bar'}), start = button('Start check',begin), cancel = button('Cancel check',()=>cancelJob()), retry = button('Refresh check status',()=>pollStatus()), close = button('Close',()=>d.close());
    actions.append(close,retry,cancel,start);d.append(actions);cancel.hidden = true;retry.hidden = true;
    function show(record){
      if(!record || record.id !== server.id || record.revision !== server.revision || (job && record.job_id !== job.job_id)) throw new Error('The check response does not match this connection revision. Close and reopen the connection.');
      // An older in-flight poll must not resurrect a check after cancellation finished.
      if(job && !active() && ['running','cancelling'].includes(record.state)) return;
      const current = ui.data.APPS.servers.find(s=>s.id === server.id);
      if(!current || current.revision !== server.revision) record = {...record,state:'stale',tool_count:null};
      if(cancelling && record.state === 'running') record = {...record,state:'cancelling'};
      job = record; status.textContent = appCheckText(job); err.textContent = ['failed','stale'].includes(job.state) ? job.message || '' : '';
      cancel.hidden = !active();cancel.disabled = cancelling || job.state === 'cancelling';start.disabled = active() || job.state === 'stale';start.textContent = 'Check again';
      retry.hidden = true;
    }
    function schedule(){clearTimeout(timer);if(!closed && active())timer = setTimeout(pollStatus,750);}
    async function pollStatus(){
      if(closed || !job)return;retry.disabled = true;
      try {const result = await appAction('server-verify-status',{job_id:job.job_id});if(closed)return;show(result);schedule();}
      catch(e){if(!closed){err.textContent = 'Could not read check status: ' + e.message;retry.hidden = false;}}
      finally {retry.disabled = false;}
    }
    async function cancelJob(){
      if(!job || !active() || cancelling)return;cancelling = true;cancel.disabled = true;clearTimeout(timer);
      if(!closed)status.textContent = 'Requesting cancellation…';
      try {const result = await appAction('server-verify-cancel',{job_id:job.job_id});if(!closed){show(result);schedule();}}
      catch(e){cancelling = false;if(!closed){err.textContent = 'Could not confirm cancellation: ' + e.message;cancel.disabled = false;retry.hidden = false;}}
    }
    async function begin(){
      if(starting || active())return;starting = true;job = null;cancelling = false;start.disabled = true;err.textContent = '';status.textContent = 'Starting check…';
      try {const result = await appAction('server-verify-start',{id:server.id,expected_revision:server.revision});show(result);if(closed){await cancelJob();return;}schedule();}
      catch(e){if(!closed){status.textContent = 'Check could not be started.';err.textContent = e.message;start.disabled = false;}}
      finally {starting = false;}
    }
    if(server.verification && server.verification.revision === server.revision){try {show(server.verification);schedule();} catch {status.textContent = 'No recorded check for this revision.';}}
    else status.textContent = 'No recorded check for this revision.';
    d.addEventListener('close',()=>{closed = true;clearTimeout(timer);if(active())cancelJob();});d.showModal();
  }
  // Authorization is independent of chat/settings writes. Keep an attempt owned
  // after its dialog closes until cancellation is confirmed or explicitly retried.
  const appAuthorizations = new Map();
  const oauthPending = state => ['discovering','authorizing','finishing','stopping','cleanup-required'].includes(state);
  function oauthUrl(record){
    const raw = record.authorization_url;
    if(typeof raw !== 'string' || /[\s\\]/.test(raw)) return null;
    try {const u = new URL(raw); return u.protocol === 'https:' && !u.username && !u.password && !u.hash && u.hostname === record.authorization_host ? u.href : null;} catch {return null;}
  }
  function appOAuth(server){
    const key = server.id + ':' + server.revision;
    let r = appAuthorizations.get(key);
    if(r?.dialog?.open){r.dialog.focus();return;}
    if(!r){
      r = {server, record:null, discovery:null, issuer:'', busy:false, cancelBusy:false, cancelRequested:false, cancelAttempted:false, sourceCancel:false, uncertain:false, error:'', timer:null, polls:0, popup:null, handoffDone:false, paint:null};
      appAuthorizations.set(key,r);
    }
    const d = appDialog('Sign in to ' + server.name,'prefs:apps:oauth:' + server.id);
    r.dialog = d;
    const status = node('p','',{role:'status','aria-live':'polite',class:'bt-help'}), err = node('p','',{role:'alert',class:'bt-help warn'}), disclosure = node('div','',{style:'overflow-wrap:anywhere'}), fields = node('div'), actions = node('div','',{class:'bt-bar'});
    d.append(node('p','Authorize this saved app connection. Signing in does not enable it or allow any bot to use it. Authorization status is not a live service check.',{class:'bt-help'}),disclosure,fields,status,err,actions);
    let client = '', dynamic = false, drawn = '';
    const publicationRevision = record => typeof record?.publication_revision === 'string' && /^[a-f0-9]{64}$/.test(record.publication_revision) ? record.publication_revision : null;
    const currentSource = (record = r.record) => {
      const revision = ui.data.APPS.servers.find(s=>s.id === server.id)?.revision;
      return revision === server.revision || ['finishing','connected'].includes(record?.state) && revision === publicationRevision(record);
    };
    const pending = () => oauthPending(r.record?.state);
    const closePopup = () => {try{if(r.popup && !r.popup.closed)r.popup.close();}catch{}r.popup = null;};
    function paint(){
      if(!d.open)return;
      const state = r.record?.state || (r.discovery ? 'ready' : 'idle');
      status.textContent = r.busy ? 'Loading authorization details…' : r.record?.message || ({ready:'Review the service and permissions before authorizing.',idle:'Checking for an existing authorization…',connected:'Authorization saved. Enable and allow this app separately.',cancelled:'Authorization cancelled.'}[state] || 'Authorization in progress.');
      if(r.cancelRequested && pending() && r.record.state !== 'cleanup-required')status.textContent = 'Cancellation requested. Waiting for cleanup confirmation.';
      if(r.record?.connection_cleanup_pending && r.record.cleanup_warning)status.textContent += ' ' + r.record.cleanup_warning;
      err.textContent = r.error;
      const signature = JSON.stringify([state,r.discovery,r.busy,r.cancelBusy,r.cancelRequested,r.uncertain,r.error,r.record?.authorization_url]);
      if(signature === drawn)return;drawn = signature;
      const focus = d.contains(document.activeElement) ? document.activeElement?.getAttribute('aria-label') || document.activeElement?.textContent : null;
      disclosure.replaceChildren();fields.replaceChildren();actions.replaceChildren();
      const metadata = r.discovery || r.record;
      if(metadata){
        for(const [label,value] of [['App server',metadata.resource_host],['Authorization service',metadata.authorization_host]]) if(value) disclosure.append(node('p',label + ': ' + value,{class:'bt-help'}));
        disclosure.append(node('p','Requested permissions: ' + ((metadata.scopes || []).join(', ') || 'No scopes advertised'),{class:'bt-help'}));
      }
      if(state === 'ready' && !r.busy && !r.uncertain){
        if(r.discovery.requires_issuer_choice){
          const label = node('label','Authorization service',{class:'bt-field'}), select = node('select','',{'aria-label':'Authorization service',class:'bt-select'});
          select.append(node('option','Choose a service',{value:''}));
          for(const choice of r.discovery.issuer_choices || [])select.append(node('option',choice.host,{value:choice.id}));
          select.value = r.issuer;select.onchange = () => {r.issuer = select.value;choose.disabled = !r.issuer;};label.append(select);fields.append(label);
          const choose = button('Review selected service',()=>discover(),{disabled:''});choose.disabled = !r.issuer;actions.append(choose);
        } else {
          const label = node('label','Public client ID',{class:'bt-field'}), input = node('input','',{'aria-label':'Public client ID',class:'bt-input',autocomplete:'off',maxlength:'2048'});
          input.value = client;input.oninput = () => {client = input.value;start.disabled = !dynamic && !client.trim();};label.append(input);fields.append(label);
          fields.append(node('p','Use the public client ID registered with this service. Do not enter a client secret.',{class:'bt-help'}));
          if(r.discovery.registration?.dynamic_advertised){
            const choice = node('label','',{class:'bt-app-replace'}), check = node('input','',{type:'checkbox',class:'bt-check','aria-label':'Register a new client with this service'});
            check.checked = dynamic;check.onchange = () => {dynamic = check.checked;input.disabled = dynamic;start.disabled = !dynamic && !client.trim();};choice.append(check,node('span','Register a new client with this service'));fields.append(choice);
          }
          input.disabled = dynamic;
          const start = button('Start authorization',begin);start.disabled = !dynamic && !client.trim();actions.append(start);
        }
      }
      if(r.record?.state === 'authorizing' && !r.cancelRequested){
        const url = oauthUrl(r.record);
        if(url) fields.append(node('a','Open authorization page',{href:url,target:'_blank',rel:'noopener noreferrer',class:'bt-pill'}),node('p','If no browser opened, use Open authorization page. It continues this same attempt.',{class:'bt-help'}));
      }
      if(pending()){
        const cancel = button(r.record.state === 'cleanup-required' || r.error && r.cancelRequested ? 'Retry cancellation' : 'Cancel authorization',()=>cancelAttempt());
        cancel.disabled = r.cancelBusy;actions.append(cancel);
      }
      if(r.uncertain || r.error || r.record && !pending())actions.append(button('Refresh authorization status',()=>recover()));
      if(r.record && ['cancelled','error','choose-issuer'].includes(state) && !r.uncertain && !r.busy)actions.append(button('Review new authorization',async()=>{
        await recover();
        if(!r.uncertain && r.record && ['cancelled','error','choose-issuer'].includes(r.record.state)){r.record = null;r.cancelRequested = false;await discover();}
      }));
      actions.append(button('Close',()=>d.close()));
      if(focus){const target = [...d.querySelectorAll('button,input,select,a')].find(n=>(n.getAttribute('aria-label') || n.textContent) === focus && !n.disabled);(target || actions.querySelector('button:not(:disabled)'))?.focus({preventScroll:true});}
    }
    r.paint = paint;
    function notify(){r.paint?.();ui.render();}
    function accept(record){
      if(!record || record.connection_id !== server.id || record.revision !== server.revision || (record.state !== 'idle' && typeof record.id !== 'string') || (r.record && record.state !== 'idle' && r.record.id !== record.id)) throw new Error('Authorization response does not match this connection and attempt. Refresh status before continuing.');
      if(!['idle','discovering','authorizing','finishing','stopping','cleanup-required','connected','error','cancelled','choose-issuer'].includes(record.state))throw new Error('Unrecognized authorization status. Refresh status before continuing.');
      if(r.record && !pending() && oauthPending(record.state))return;
      if(record.state === 'idle'){if(pending())throw new Error('An owned authorization is still unresolved. Retry cancellation before starting another.');r.record = null;return;}
      if(record.state === 'authorizing' && (!oauthUrl(record) || r.discovery?.authorization_host && record.authorization_host !== r.discovery.authorization_host))throw new Error('The authorization link is invalid or does not match the disclosed service. Cancel this attempt and review the connection.');
      r.record = record;
      // Publication can push a new connection snapshot before its commit receipt
      // reaches status. Keep polling during that gap; only the broker's exact
      // receipt may identify this attempt's own published revision afterward.
      const awaitingPublication = record.state === 'finishing' && !publicationRevision(record);
      if(!currentSource(record) && !awaitingPublication && record.state !== 'connected'){r.sourceCancel = !r.cancelAttempted;r.cancelRequested = true;r.error = 'The saved connection changed. This attempt will be cancelled; reopen the connection afterward.';}
      if(!pending()){
        closePopup();clearTimeout(r.timer);
        if(record.state === 'connected'){
          appsMessage = 'App authorization saved. Enable and allow this app separately.';
          if(record.connection_cleanup_pending && record.cleanup_warning)appsMessage += ' ' + record.cleanup_warning;
          reloadApps();
        }
      }
      else if(record.state === 'authorizing' && !r.cancelRequested && r.dialog?.open && !r.handoffDone){
        r.handoffDone = true;
        try{if(r.popup && !r.popup.closed)r.popup.location.replace(oauthUrl(record));}
        catch{r.error = 'The browser could not be opened. Use Open authorization page.';closePopup();}
      }
    }
    function schedule(){
      clearTimeout(r.timer);
      // A bounded owner poll is retained even when the modal is closed. Cleanup
      // failures remain in the Apps row, requiring an explicit cancellation retry.
      if(pending() && r.record.state !== 'cleanup-required' && r.polls < 120)r.timer = setTimeout(pollAttempt,1000);
      else if(pending() && r.polls >= 120){r.error = 'Automatic status checks paused. Refresh authorization status or retry cancellation.';notify();}
    }
    async function pollAttempt(){
      if(!r.record || !pending())return;
      r.polls++;
      try{accept(await appAction('server-oauth-status',{attempt_id:r.record.id}));r.uncertain = false;}
      catch(e){r.error = 'Could not confirm authorization status: ' + e.message;r.uncertain = true;}
      notify();
      if(r.sourceCancel && pending() && !['stopping','cleanup-required'].includes(r.record.state) && !r.uncertain){r.sourceCancel = false;await cancelAttempt();}
      else schedule();
    }
    async function cancelAttempt(){
      r.cancelRequested = true;closePopup();clearTimeout(r.timer);
      if(!r.record || !pending() || r.cancelBusy)return;
      r.cancelBusy = true;r.cancelAttempted = true;notify();
      try{accept(await appAction('server-oauth-cancel',{attempt_id:r.record.id}));r.error = '';r.uncertain = false;}
      catch(e){r.error = 'Could not confirm cancellation: ' + e.message;r.uncertain = true;}
      finally{r.cancelBusy = false;notify();schedule();}
    }
    async function discover(){
      if(r.busy)return;r.busy = true;r.error = '';r.discovery = null;notify();
      try{
        if(!currentSource())throw new Error('The saved connection changed. Close and reopen it.');
        const result = await appAction('server-oauth-discover',{id:server.id,expected_revision:server.revision,...(r.issuer ? {issuer_id:r.issuer} : {})});
        if(!currentSource())throw new Error('The saved connection changed. Close and reopen it.');
        r.discovery = result;dynamic = false;
      }catch(e){r.error = e.message;}
      finally{r.busy = false;notify();}
    }
    async function recover(){
      if(r.busy)return;r.busy = true;r.error = '';r.uncertain = true;notify();
      try{
        accept(await appAction('server-oauth-current',{id:server.id,expected_revision:server.revision}));r.uncertain = false;
      }catch(e){r.error = 'Could not recover authorization status: ' + e.message;}
      finally{r.busy = false;notify();}
      if(r.uncertain)return;
      if(pending()){if(r.record.state === 'cleanup-required'){notify();return;}if((r.cancelRequested || !d.open) && !r.cancelAttempted)await cancelAttempt();else schedule();}
      else if(!r.record && d.open)await discover();
    }
    async function begin(){
      if(r.busy || pending() || r.uncertain || !r.discovery || r.discovery.requires_issuer_choice)return;
      if(!currentSource()){r.error = 'The saved connection changed. Close and reopen it.';notify();return;}
      if(!dynamic && !client.trim())return;
      // Reserve the browser while still in the owner's click; never navigate it
      // before the controller returns the validated, attempt-bound URL.
      try{r.popup = window.open('about:blank','_blank');if(r.popup)r.popup.opener = null;}catch{r.popup = null;}
      r.busy = true;r.cancelRequested = false;r.cancelAttempted = false;r.sourceCancel = false;r.handoffDone = false;r.polls = 0;r.error = '';notify();
      let startFailure = '';
      try{
        const result = await appAction('server-oauth-start',{id:server.id,expected_revision:server.revision,...(r.issuer ? {issuer_id:r.issuer} : {}),registration:dynamic ? 'dynamic' : 'preregistered',...(!dynamic ? {client_id:client.trim()} : {})});
        // Retain the exact attempt even if its URL is rejected so cancellation
        // still targets the broker-owned attempt, never a replacement.
        if(result.connection_id === server.id && result.revision === server.revision && typeof result.id === 'string')r.record = {...result,authorization_url:null};
        accept(result);
        if(!d.open || r.cancelRequested){await cancelAttempt();return;}
        schedule();
      }catch(e){startFailure = e.message;r.error = e.message;r.uncertain = true;closePopup();}
      finally{r.busy = false;notify();}
      if(r.uncertain)await recover(); // Read-only recovery, never replay Start.
      if(startFailure && !r.record && !r.uncertain){r.error = 'Authorization did not start: ' + startFailure;notify();}
    }
    d.addEventListener('close',()=>{r.paint = null;r.cancelRequested = true;closePopup();if(pending() && r.record.state !== 'cleanup-required' && !r.cancelAttempted)cancelAttempt();});
    d.showModal();paint();recover();
  }
  function appOAuthDisconnect(server){
    const d = appDialog('Disconnect ' + server.name,'prefs:apps:oauth-disconnect:' + server.id), err = node('p','',{role:'alert',class:'bt-help warn'});
    d.append(node('p','Remove this app’s saved authorization and cancel its pending sign-in. This does not enable the connection or add access for any bot.',{class:'bt-help'}));
    const remove = button('Disconnect authorization',async()=>{
      remove.disabled = true;err.textContent = '';
      try{const result = await appAction('server-oauth-disconnect',{id:server.id,expected_revision:server.revision});appsMessage = result.message || 'App authorization removed.';if(result.cleanup_warning)appsMessage += ' ' + result.cleanup_warning;await reloadApps();if(d.open)d.close();}
      catch(e){err.textContent = e.message;}finally{remove.disabled = false;}
    }), actions = node('div','',{class:'bt-bar'});actions.append(button('Cancel',()=>d.close()),remove);d.append(err,actions);d.showModal();
  }
  function googleSetup(service){
    const guide=service.guide, {body}=viewer(service.name + ' setup guide');
    body.append(node('p','Setup instructions only. This guide does not connect an account or provide built-in Google sign-in.',{class:'bt-help'}));
    body.append(node('p',guide.message,{class:'bt-help'}));
    const requirements=node('ul'); for(const text of guide.requirements)requirements.append(node('li',text));body.append(requirements);
    const docs=node('a','Google setup documentation',{href:guide.documentation_url,target:'_blank',rel:'noopener noreferrer'});body.append(docs);
    body.append(node('h3','Use an existing MCP provider'),node('p',guide.alternative.message,{class:'bt-help'}));
    const steps=node('ol');for(const text of guide.next_steps)steps.append(node('li',text));body.append(steps);
    body.append(node('p','Already have a saved connection? Close this guide and use Bot access on that connection.',{class:'bt-help'}));
  }
  function appAccess(server){
    // A dialog is a draft for these IDs and this exact source, never the current chat selection.
    const source = {id:server.id, revision:server.revision};
    const entries = ui.data.bots.map(bot=>({id:bot.id, identity:bot.app_access_identity, name:bot.name,
      saved:bot.apps.includes(source.id), desired:bot.apps.includes(source.id)}));
    const d = appDialog('Bot access — ' + server.name, 'prefs:apps:access:' + source.id);
    d.classList.add('bt-app-access');
    const summary = node('p','Choose from the bots you have now. New bots are not included. Saving changed access stops current work for those bots; the new access applies on their next turn.',{class:'bt-help'});
    const availability = node('p','',{class:'bt-help'}), feedback = node('p','',{role:'status','aria-live':'polite',class:'bt-help'});
    const err = node('p','',{role:'alert',class:'bt-help warn'}), list = node('div','',{class:'bt-app-access-list'});
    let busy = false, needsRefresh = false, stale = false, enabled = server.state === 'on', confirmed = 0;
    const selected = node('p','',{class:'bt-help'});
    const controls = node('div','',{class:'bt-bar'}), actions = node('div','',{class:'bt-bar bt-app-access-footer'});
    function paint(){
      for(const entry of entries){entry.input.checked = entry.desired; entry.input.disabled = busy || stale || (!enabled && !entry.saved);}
      all.disabled = busy || stale || !enabled || !entries.length;
      clear.disabled = busy || stale || !entries.length;
      save.disabled = busy || stale || needsRefresh || !entries.some(e=>e.saved !== e.desired);
      reload.disabled = busy || stale;
      close.disabled = busy;
      selected.textContent = entries.filter(e=>e.desired).length + ' of ' + entries.length + ' bots selected';
      availability.textContent = enabled ? '' : 'This connection is off or unavailable. Existing access can be removed; enable the connection before adding bots.';
      availability.hidden = enabled;
    }
    function validate(data, reconcile = false){
      const current = data.APPS?.servers?.find(s=>s.id === source.id);
      if(!current || current.revision !== source.revision){stale = true; throw new Error('Connection changed or was removed. Reopen Bot access to review its current source.');}
      enabled = current.state === 'on';
      for(const entry of entries){
        const bot = data.bots?.find(b=>b.id === entry.id);
        if(!bot || !entry.identity || bot.app_access_identity !== entry.identity){stale = true; throw new Error('A bot was removed or replaced. Reopen Bot access to review the current bots.');}
        const allowed = bot.apps.includes(source.id);
        if(reconcile) entry.saved = allowed;
        else if(allowed !== entry.saved) throw new Error('Bot access changed elsewhere. Refresh saved access and review your selections.');
      }
    }
    const all = button('Select all',()=>{for(const e of entries)e.desired=true;feedback.textContent='Selection changed. Save access to apply it.';paint();});
    const clear = button('Clear selection',()=>{for(const e of entries)e.desired=false;feedback.textContent='Selection cleared. Save access to apply it.';paint();});
    const close = button('Cancel',()=>d.close());
    const reload = button('Refresh saved access',async()=>{
      busy=true;err.textContent='';paint();
      try {validate(await refresh(),true);needsRefresh=false;feedback.textContent='Saved access refreshed. Your selections are kept; review them before saving.';}
      catch(e){needsRefresh=true;err.textContent=e.message;}
      finally{busy=false;paint();}
    });
    const save = button('Save access',async()=>{
      if(busy || stale || needsRefresh)return;
      busy=true;confirmed=0;err.textContent='';feedback.textContent='Checking saved access…';paint();
      const changes = entries.filter(e=>e.saved !== e.desired).map(e=>({entry:e,value:e.desired}));
      try {
        // Preflight every captured bot before the first mutation. Draft values stay unchanged on refresh.
        validate(await refresh());
        for(const {entry,value} of changes){
          let failure = '';
          const result = await dispatch('app-set',{id:source.id,value,expected_revision:source.revision,expected_bot_identity:entry.identity},{kind:'bot',id:entry.id},{
            beforeWrite:async()=>{
              validate(await refresh());
              if(value && !enabled)throw new Error('Connection is off. Enable it before adding bots.');
            },
            failed:error=>{failure=error.message;},
            confirm:(ack,data)=>{
              if(!ack || ack.id !== source.id || ack.bot_id !== entry.id || ack.value !== value || typeof ack.changed !== 'boolean')
                throw new Error('The access change did not return a matching confirmation.');
              const bot = data.bots?.find(b=>b.id === entry.id);
              if(!bot || bot.apps.includes(source.id) !== value)throw new Error('Saved access could not be confirmed.');
              entry.saved=value;
              validate(data);
            }
          });
          if(!result)throw new Error('The last change could not be confirmed. ' + failure + ' Refresh saved access before saving again.');
          confirmed++;feedback.textContent=confirmed + ' change' + (confirmed===1?'':'s') + ' confirmed…';
        }
        feedback.textContent='Access saved for the selected bots.';
        close.textContent='Done';
      } catch(e){
        needsRefresh=true;feedback.textContent='';
        err.textContent=confirmed + ' change' + (confirmed===1?'':'s') + ' confirmed. ' + e.message + ' Your selections are kept.';
      } finally{busy=false;paint();}
    },{class:'bt-pill gold'});
    for(const entry of entries){
      const label=node('label','',{class:'bt-app-access-row'}), input=node('input','',{type:'checkbox',class:'bt-check','aria-label':entry.name});
      entry.input=input;input.onchange=()=>{entry.desired=input.checked;feedback.textContent='';paint();};
      label.append(input,node('span',entry.name));list.append(label);
    }
    if(!entries.length)list.append(node('p','No bots yet. Create a bot, then return here to give it access.',{class:'bt-help'}));
    controls.append(all,clear);actions.append(close,save);
    d.append(summary,availability,controls,selected,list,feedback,err,reload,actions);
    d.addEventListener('cancel',event=>{if(busy)event.preventDefault();});
    paint();d.showModal();
  }
  function apps(body, data){
    body.classList.add('bt-apps-settings');
    body.append(node('p', 'Manage your connections and choose which bots can use them. Enabled means configured; Verify records a connection check.', {class: 'bt-help'}), node('h4', 'Saved connections'));
    if(!data.servers.length) body.append(node('p', 'No saved connections yet. Add an MCP server below, or read a setup guide.', {class: 'bt-help'}));
    if(appsMessage)body.append(node('p',appsMessage,{role:'status',class:'bt-help'}));
    const toggle = (label, on, fn) => button(on ? 'Enabled' : 'Off', fn, {role: 'switch', 'aria-checked': String(on), 'aria-label': label});
    for(const server of data.servers){
      const row = node('div', '', {class: 'bt-arow bt-app-connection'}), info = node('div', '', {class: 'bt-grow'});
      info.append(node('b', server.name), node('span', server.about || ''), node('span', server.reason || (server.on ? 'Available to allowed bots on their next turn' : 'Off')));
      if(server.verification?.revision === server.revision) info.append(node('span',appCheckText(server.verification)));
      else info.append(node('span','No recorded check for this revision.'));
      const controls = node('div','',{class:'bt-bar bt-app-actions'});
      controls.append(toggle(server.name, !!server.configured, () => dispatch('server-toggle', {id: server.id, expected_revision: server.revision, value: !server.configured})));
      const allowed = ui.data.bots.filter(bot=>bot.apps.includes(server.id)).length;
      const access = button('Bot access · ' + allowed + ' of ' + ui.data.bots.length,()=>appAccess(server),{'aria-label':'Bot access for ' + server.name,'aria-haspopup':'dialog','data-key':'prefs:apps:access:' + server.id});
      access.disabled = !server.revision;
      controls.append(access);
      if(!server.parent && server.revision){
        if(['http','sse'].includes(server.transport)){
          const owned = appAuthorizations.get(server.id + ':' + server.revision);
          if(owned?.record)info.append(node('span','Authorization: ' + owned.record.state + (owned.error ? ' · ' + owned.error : '')));
          if(server.auth === 'oauth'){
            info.append(node('span','Saved app authorization. Service access has not been checked.'));
            controls.append(button('Disconnect',()=>appOAuthDisconnect(server),{'aria-label':'Disconnect ' + server.name,'data-key':'prefs:apps:oauth-disconnect:' + server.id}));
          }else if(!server.credential_configured && server.auth === 'none'){
            controls.append(button(owned && (owned.record || owned.uncertain) ? 'Authorization status' : 'Sign in',()=>appOAuth(server),{'aria-label':'Sign in to ' + server.name,'data-key':'prefs:apps:oauth:' + server.id}));
          }else info.append(node('span','Remove manual authentication in Edit before using browser sign-in.'));
        }
        controls.append(button('Verify',()=>appVerify(server),{'aria-label':'Verify ' + server.name,'data-key':'prefs:apps:verify:' + server.id}));
        if(server.editable)controls.append(button('Edit',()=>appConnection(server),{'aria-label':'Edit ' + server.name,'data-key':'prefs:apps:edit:' + server.id}));
        if(server.deletable)controls.append(button('Delete',()=>appDelete(server),{'aria-label':'Delete ' + server.name,'data-key':'prefs:apps:delete:' + server.id}));
      } else info.append(node('span',server.parent ? 'Managed by its plugin. Connection editing and verification are unavailable here.' : 'Connection editing and verification are unavailable.'));
      row.append(info, controls); body.append(row);
    }
    // A replacement/deletion cannot make an earlier owned cleanup disappear.
    for(const owned of appAuthorizations.values()){
      if(!oauthPending(owned.record?.state) && !owned.uncertain)continue;
      const visible = data.servers.some(s=>s.id === owned.server.id && s.revision === owned.server.revision && s.auth === 'none' && !s.credential_configured);
      if(visible)continue;
      body.append(node('p','Previous authorization for ' + owned.server.name + ': ' + (owned.record?.state || 'status unresolved'),{class:'bt-help'}),button('Review previous authorization for ' + owned.server.name,()=>appOAuth(owned.server),{'data-key':'prefs:apps:oauth:' + owned.server.id}));
    }
    if(data.catalog?.length){
      const help=node('details','',{class:'bt-app-setup-guides'});
      help.append(node('summary','Google setup guides'),node('p','Setup instructions only. These guides do not connect an account or provide built-in sign-in.',{class:'bt-help'}));
      for(const service of data.catalog){
        const row=node('div','',{class:'bt-app-setup-guide'});
        const logo=['gmail','google-calendar'].includes(service.id) ? 'icons/' + service.id + '.svg' : null;
        if(logo)row.append(node('img','',{src:logo,alt:'',width:'24',height:'24'}));
        row.append(button(service.name + ' setup guide',()=>googleSetup(service)));
        help.append(row);
      }
      body.append(help);
    }
    body.append(node('p','Custom MCP is for a tool server supplied by an app developer or integration provider. A website URL such as gmail.com will not work. The server exposes actions; authorization grants it access to your account.',{class:'bt-help'}));
    body.append(button('Add an MCP server', () => appConnection(),{'data-key':'prefs:apps:add'}));
    body.append(button('Retry credential cleanup',async event=>{
      event.currentTarget.disabled = true;
      try{const result = await appAction('server-oauth-cleanup',{});appsMessage = result.message || 'Known retired credentials checked.';if(result.cleanup_warning)appsMessage += ' ' + result.cleanup_warning;}
      catch(e){appsMessage = 'Credential cleanup could not be confirmed: ' + e.message;}
      finally{ui.render();}
    },{'data-key':'prefs:apps:oauth-cleanup'}));
    body.append(node('h4', 'Plugins'));
    if(!data.plugins.length) body.append(node('p', 'No plugins installed.', {class: 'bt-help'}));
    for(const plugin of data.plugins){
      const row = node('div', '', {class: 'bt-arow'}), info = node('div', '', {class: 'bt-grow'});
      info.append(node('b', plugin.name), node('span', plugin.about || ''), node('span', plugin.reason || (plugin.review === 'reviewed' ? 'Source reviewed' : 'Review its source before enabling'))); row.append(info);
      if(plugin.review === 'reviewed') row.append(toggle(plugin.name, !!plugin.on, () => dispatch('plugin-toggle', {id: plugin.id, value: !plugin.on})));
      else row.append(button('Review', () => reviewPlugin(plugin), {'aria-label': 'Review ' + plugin.name}));
      body.append(row);
    }
    body.append(node('h4', 'Skills'), node('p', (data.skills || 0) + ' installed skills. Import a private copy from a bot’s Skills panel.', {class: 'bt-help'}));
  }
  async function reviewPlugin(plugin){
    const {d, body} = viewer('Review ' + plugin.name); body.textContent = 'Loading exact plugin source…';
    const result = await dispatch('plugin-review', {id: plugin.id}); if(!d.open) return;
    if(!result){body.textContent = 'Could not load source. Close and retry; no approval was saved.'; return;}
    body.replaceChildren(node('p', result.message || 'Review every module below before allowing this plugin to run.'));
    for(const module of result.modules){const details = node('details'); details.append(node('summary', module.name), node('pre', module.source, {class:'bt-pre'}), node('p', 'SHA-256: ' + module.sha256, {class:'bt-help'})); body.append(details);}
    const approve = button('Approve and enable', async () => {
      approve.disabled = true;
      const saved = await dispatch('plugin-approve', {id: plugin.id, hashes: Object.fromEntries(result.modules.map(m => [m.id, m.sha256]))});
      if(saved) d.close(); else {approve.disabled = false; body.append(node('p', 'Approval failed. Review the error and reload source before trying again.', {role:'alert'}));}
    }); body.append(approve);
  }

  function setupDraft(isNew = false, currentInstructions){
    const instructionsOnly = typeof currentInstructions === 'string';
    const sel = isNew ? null : {...ui.state.sel}, fresh = isNew ? ui.state.fresh : null;
    if(isNew && !fresh.name.trim()){notice('Give your bot a name before drafting its setup.', true); return;}
    const current = ui.data.bots.find(b => b.id === sel?.id), requestKey = isNew ? 'new' : sel.id;
    ui.state.setupRequests ||= {};
    let job, closed = false, candidate = null, preview;
    const d = form(instructionsOnly ? 'Optimize instructions' : 'Draft bot setup', [{key: 'request', label: instructionsOnly ? 'What should improve?' : 'What should this bot do?', long: true, max: 12000,
      value: instructionsOnly ? 'Improve clarity, purpose, and actionable guidance while preserving my intent.' : ui.state.setupRequests[requestKey] || (isNew ? fresh.instructions : '')}], async values => {
      if(candidate){
        if(isNew){fresh.instructions=preview.value; delete fresh.setup_job;}
        else {ui.state.edits[sel.id + ':instructions']=preview.value; if(ui.state.sel.id===sel.id) ui.state.panel='instructions';}
        ui.render(); notice('Draft placed in Instructions. Review it and Save when ready.'); return true;
      }
      ui.state.setupRequests[requestKey] = values.request;
      const save = d.querySelector('[type=submit]'), info = d.querySelector('[role=status]'); info.textContent = 'Drafting setup for your review…';
      const result = await dispatch('setup-draft', {request: values.request, ...(instructionsOnly ? {current_instructions:currentInstructions,instructions_only:true} : {}), ...(isNew ? {name: fresh.name, engine: fresh.engine} : {})}, sel);
      if(!result) {info.textContent = ''; return false;}
      job = result.job_id;
      if(closed){await dispatch('setup-cancel', {job_id: job}, sel); return false;}
      while(!closed){
        await new Promise(resolve => setTimeout(resolve, 1000)); if(closed) break;
        let status;
        try {status = await request('/api/act', {type: 'setup-status', p: {job_id: job}, sel});}
        catch(err){info.textContent = ''; throw err;}
        if(status.status === 'failed'){info.textContent = ''; throw new Error(status.error || 'Setup drafting failed. Your request is kept.');}
        if(status.status !== 'done') continue;
        job = null;
        const questions = status.draft.questions || [];
        if(questions.length){
          const question = typeof questions[0] === 'string' ? questions[0] : questions[0].question;
          info.textContent = question + (questions[0].reason ? ' ' + questions[0].reason : '');
          const input = d.querySelector('[name=request]');
          input.value = values.request + '\n\nQuestion: ' + question + '\nAnswer: ';
          ui.state.setupRequests[requestKey] = input.value; input.focus(); save.textContent = 'Continue drafting';
          return 'continue';
        }
        if(instructionsOnly){
          candidate = status.draft; preview = node('textarea', '', {class:'bt-editor', 'aria-label':'Draft instructions', maxlength:'16000'}); preview.value=candidate.instructions;
          const label=node('label','Proposed instructions',{class:'bt-field'});label.append(preview);
          d.querySelector('form').insertBefore(label, d.querySelector('form > .bt-bar'));
          info.textContent='Drafted with ' + [status.drafting_model?.provider || current?.engine || fresh?.engine, status.drafting_model?.model].filter(Boolean).join(' · ') + '. Your saved instructions are unchanged.';
          save.textContent='Use draft'; d.querySelector('[name=request]').disabled=true; preview.focus(); return 'continue';
        }
        if(isNew){fresh.instructions = status.draft.instructions; fresh.setup_job = result.job_id; ui.render();}
        else {await refresh(); ui.state.panel = null; ui.state.scrollEnd = true; ui.render();}
        return true;
      }
      return false;
    }, instructionsOnly ? 'Optimize instructions' : 'Draft setup');
    const info = node('p', '', {role: 'status', 'aria-live': 'polite'}); d.querySelector('h2').after(node('p', instructionsOnly ? 'Uses this bot’s selected model. Review the proposal, use it in the editor, then Save separately. Cancel keeps your original draft.' : isNew ? 'Review and edit the instructions before creating the bot. Suggested skills and routines are added as review cards after creation.' : 'Drafts appear in this conversation. Apply, edit, or discard each suggestion.'), info);
    d.addEventListener('close', () => {closed = true; if(job) dispatch('setup-cancel', {job_id: job}, sel);});
    d.querySelector('[name=request]').addEventListener('input', e => {ui.state.setupRequests[requestKey] = e.target.value;});
    return d;
  }
  async function upload(files){
    if(ui.state.sel.kind !== 'bot'){notice('Add reference files to an individual bot.', true); return;}
    const sel = {...ui.state.sel};
    if(!files){const input = node('input', '', {type: 'file', multiple: ''}); input.onchange = () => {ui.state.sel = sel; upload(input.files);}; input.click(); return;}
    for(const file of files){
      if(file.size > 50 * 1024 * 1024){notice(file.name + ' exceeds the 50 MiB upload limit.', true); continue;}
      try {
        const data = await new Promise((resolve, reject) => {const reader = new FileReader(); reader.onerror = () => reject(new Error('Could not read ' + file.name));
          reader.onload = () => resolve(String(reader.result).split(',')[1]); reader.readAsDataURL(file);});
        await dispatch('file-add', {name: file.name, data}, sel);
      } catch(err){notice(err.message, true);}
    }
  }
  // One screen per bot: a passive preview in Details and an explicitly controlled expanded view.
  const computers = new Map();
  function computer(bot, mount){
    let c = computers.get(bot.id);
    if(!c){c = makeComputer(bot); computers.set(bot.id, c);}
    c.mount = mount;
    if(!c.dialog?.open) mount.append(c.box);
    queueMicrotask(c.visible);
  }
  function makeComputer(bot){
    const endpoint = '/api/computer/' + encodeURIComponent(bot.id);
    const box = node('section', '', {class:'bt-computer', 'aria-label':bot.name + ' computer'});
    const info = node('p', 'Checking computer…', {class:'bt-sr', role:'status', 'aria-live':'polite'});
    const viewport = node('div', '', {class:'bt-computer-viewport'});
    const frame = node('img', '', {class:'bt-computer-screen', alt:bot.name + ' computer screen', tabindex:'-1'}); frame.hidden = true;
    const remote = node('iframe', '', {class:'bt-computer-remote', title:bot.name + ' interactive computer', referrerpolicy:'no-referrer'}); remote.hidden = true;
    const placeholder = node('div', '', {class:'bt-computer-placeholder'});
    const message = node('p', 'Checking computer…');
    const failure = node('p', '', {role:'alert', class:'bt-computer-error'});
    const c = {box, mount:null, dialog:null, viewer:null, capability:null, control:false, expires:0,
      timer:null, expiryTimer:null, url:null, busy:false, sequence:0, checked:false, state:'checking',
      mode:'normal', modeRevision:null, humanControl:false,
      imageKnown:false, imageId:null, availableImageId:null, imageUpdate:null, updatePending:false, running:null};
    const op = (name, args = {}) => request(endpoint, {op:name, ...args});
    const mounted = () => !!c.mount?.isConnected && !!c.mount.getClientRects().length && !document.hidden;
    const current = generation => generation === c.sequence && mounted();
    const releaseCapability = capability => capability ? op('end_session', {capability}) : Promise.resolve();
    function fitScreen(){
      const ratio = (frame.naturalWidth || 1280) / (frame.naturalHeight || 800);
      if(!c.dialog?.open){
        viewport.style.aspectRatio = String(ratio);
        for(const surface of [frame, remote]){surface.style.removeProperty('width');surface.style.removeProperty('height');}
        return;
      }
      viewport.style.removeProperty('aspect-ratio');
      const width = Math.max(1, Math.min(viewport.clientWidth, viewport.clientHeight * ratio));
      // DREAM-731: the picture, the live view in control, and the bar above them all have the picture's width.
      for(const surface of [frame, remote]){surface.style.width = width + 'px'; surface.style.height = width / ratio + 'px';}
      c.dialog.style.setProperty('--bt-screen-w', width + 'px');
    }
    const screenResize = new ResizeObserver(fitScreen);
    frame.onload = fitScreen;
    function controls(){
      const live = !!c.capability;
      box.classList.toggle('is-expanded', !!c.dialog?.open);
      box.classList.toggle('has-screen', live && !!c.url);
      frame.tabIndex = c.control && c.dialog?.open ? 0 : -1;
      frame.classList.toggle('has-control', c.control);
      frame.setAttribute('aria-label', c.control ? 'Computer screen. Click or use keyboard to send input. Escape minimizes.' : 'Computer screen. View only.');
      open.hidden = !live || !!c.dialog?.open;
      open.disabled = c.busy;
      wake.hidden = c.state !== 'asleep'; wake.disabled = c.busy || c.updatePending;
      retry.hidden = c.state !== 'error'; retry.disabled = c.busy;
      placeholder.hidden = live && !!c.url;
      failure.hidden = !failure.textContent;
      toggle.hidden = !c.dialog?.open;
      toggle.disabled = c.busy || !live;
      // DREAM-731: one pill under the screen: the state, and the button for the other one.
      pillbar.hidden = !c.dialog?.open;
      pillState.textContent = !live ? 'Connecting…' : c.control ? 'You’re in control' : 'Watching';
      toggle.textContent = c.control ? 'Stop' : 'Take control';
      toggle.setAttribute('aria-label', c.control ? 'Stop controlling and watch' : 'Take control');
      toggle.setAttribute('aria-pressed', String(c.control));
      toggle.title = c.control ? 'Release input control and watch the screen' : 'Use your mouse and keyboard on this computer';
      maintenanceOpen.hidden = !c.imageKnown || !!c.dialog?.open;
      maintenanceOpen.disabled = c.busy;
      maintenanceError.textContent = failure.textContent;
      maintenanceError.hidden = !failure.textContent;
      maintenanceRefresh.disabled = c.busy;
      const stopped = c.state === 'asleep' && c.running === false && !live && !c.humanControl;
      const eligible = stopped && !c.busy && !c.updatePending && c.modeRevision !== null &&
        c.imageUpdate === true && c.imageId && c.availableImageId;
      updateStatus.textContent = c.updatePending
        ? 'Computer update needs inspection. Wake and update are disabled until its outcome is resolved.'
        : c.exists === false ? 'The current computer image will be used when you first wake this bot.'
        : c.imageUpdate === true
          ? (c.running ? 'Computer update available. Stop the computer before updating.' : 'Computer update available.')
          : c.imageUpdate === false ? 'Computer is up to date.' : 'Computer update availability could not be checked.';
      updateConsent.hidden = c.imageUpdate !== true || c.updatePending;
      updateAck.disabled = !eligible;
      updateButton.hidden = c.imageUpdate !== true || c.updatePending;
      updateButton.disabled = !eligible || !updateAck.checked;
      stopConsent.hidden = c.running !== true;
      stopAck.disabled = c.busy || c.control || c.humanControl;
      stopButton.hidden = stopConsent.hidden;
      stopButton.disabled = stopAck.disabled || !stopAck.checked;

    }
    function state(value, text){c.state = value; message.textContent = text; info.textContent = text; controls();}
    function detachRemote(){remote.hidden = true; remote.removeAttribute('src');}
    function forget(){
      const old = c.capability;
      c.sequence++; c.capability = null; c.control = false; c.viewer = null; c.expires = 0; c.busy = false;
      clearTimeout(c.timer); c.timer = null;clearTimeout(c.expiryTimer);c.expiryTimer = null;detachRemote(); frame.hidden = true; controls();
      return old;
    }
    function fail(err){
      const old = forget(); failure.textContent = err.message;
      state('error', 'Computer connection needs attention.');info.textContent = err.message;
      releaseCapability(old).catch(() => {});
    }
    async function run(fn){
      if(c.busy) return;
      const generation = ++c.sequence;
      clearTimeout(c.timer);c.timer = null;
      c.busy = true; failure.textContent = ''; controls();
      try {await fn(generation);}
      catch(err){if(current(generation)){
        // An acquisition failure keeps the existing watch session. Never steal another window's lease.
        if(c.capability && !c.control){failure.textContent = err.message; controls(); c.visible();}
        else fail(err);
      }}
      finally {if(generation === c.sequence){c.busy = false; controls(); c.visible();}}
    }
    function showRemote(){
      const show = !!(c.dialog?.open && c.control && c.viewer);
      remote.hidden = !show;
      if(show){if(remote.getAttribute('src') !== c.viewer) remote.src = c.viewer; frame.hidden = true;}
      else {detachRemote();frame.hidden = !c.url || !c.capability;}
    }
    remote.onload = () => {
      try {remote.contentDocument?.addEventListener('keydown', event => {
        if(event.key === 'Escape'){event.preventDefault();event.stopImmediatePropagation();c.dialog?.close();}
      }, true);} catch {}
    };
    async function session(control, generation){
      let result;
      try {result = await op('session', {control});}
      catch(err){
        if(control && err.retryable) throw new Error('Control could not be confirmed. You can keep watching; input may remain reserved until the session expires. ' + err.message);
        throw err;
      }
      if(!current(generation)){await releaseCapability(result.capability).catch(() => {});return;}
      let viewer = null;
      try {
        if(typeof result.capability !== 'string' || !result.capability || !Number.isFinite(result.expires_in) || result.expires_in <= 0 || result.control !== control) throw new Error('Invalid computer session response.');
        if(result.viewer){
          const url = new URL(result.viewer, location.origin);
          if(url.origin !== location.origin || !url.pathname.startsWith(endpoint + '/view/') || url.username || url.password) throw new Error('Invalid computer viewer address.');
          url.searchParams.set('token', token); viewer = url.href;
        }
      } catch(err){await releaseCapability(result.capability).catch(() => {});throw err;}
      const old = c.capability;
      c.capability = result.capability; c.control = control;
      c.expires = Date.now() + result.expires_in * 1000; c.viewer = viewer;
      clearTimeout(c.expiryTimer);
      c.expiryTimer = setTimeout(() => {
        if(c.capability === result.capability) fail(new Error('Session expired. Retry to watch again.'));
      }, result.expires_in * 1000);
      if(old && old !== c.capability) await releaseCapability(old).catch(() => {});
      if(!current(generation)) return;
      c.running = true;
      state('awake', control ? 'You have control.' : 'Watching.'); showRemote();
    }
    function applyStatus(result){
      if(typeof result.running !== 'boolean') throw new Error('Could not determine whether the computer is awake.');
      if(c.modeRevision !== null && result.mode === undefined) throw new Error('Computer status is unavailable. Retry to check it.');
      if(result.mode !== undefined){
        if(result.mode !== 'normal' || !Number.isSafeInteger(result.mode_revision) || result.mode_revision < 0) throw new Error('Invalid computer status.');
        c.mode = result.mode; c.modeRevision = result.mode_revision;
      }
      c.humanControl = result.human_control === true;
      const imageKey = JSON.stringify([result.image_id, result.available_image_id, result.mode_revision, result.running, result.update_pending]);
      if(c.imageKey !== imageKey){updateAck.checked = false;stopAck.checked = false;c.imageKey = imageKey;}
      c.running = result.running;
      c.exists = result.exists;
      c.imageKnown = Object.hasOwn(result, 'image_update_available') || Object.hasOwn(result, 'update_pending');
      c.imageId = /^sha256:[a-f0-9]{64}$/.test(result.image_id || '') ? result.image_id : null;
      c.availableImageId = /^sha256:[a-f0-9]{64}$/.test(result.available_image_id || '') ? result.available_image_id : null;
      c.imageUpdate = typeof result.image_update_available === 'boolean' ? result.image_update_available : null;
      c.updatePending = result.update_pending === true;
      controls();
    }
    async function check(generation){
      state('checking', 'Checking computer…');
      const result = await op('status');
      if(!current(generation)) return;
      applyStatus(result);
      c.checked = true;
      if(result.running) await session(false, generation);
      else state('asleep', 'Computer is asleep');
    }
    async function refreshScreen(){
      clearTimeout(c.timer); c.timer = null;
      if(!mounted()){c.visible();return;}
      if(c.busy){c.timer = setTimeout(refreshScreen, 250);return;}
      if(!c.capability){if(c.state === 'asleep') run(check);return;}
      if(Date.now() >= c.expires){fail(new Error('Session expired. Retry to watch again.'));return;}
      const capability = c.capability, generation = c.sequence;
      try {
        const response = await fetch(endpoint + '/screen?' + new URLSearchParams({capability}), {headers:{'X-Dream-Token':token}, cache:'no-store', signal:AbortSignal.timeout(15000)});
        if(!response.ok) throw new Error('Screen unavailable (' + response.status + '). Retry to check the connection.');
        const blob = await response.blob();
        if(c.capability !== capability || !current(generation)) return;
        if(!blob.type.startsWith('image/')) throw new Error('Dream returned an unreadable screen.');
        const old = c.url; c.url = URL.createObjectURL(blob); frame.src = c.url; if(old) URL.revokeObjectURL(old);
        frame.hidden = !!(c.dialog?.open && c.control && c.viewer); controls();
      } catch(err){if(c.capability === capability && current(generation)) fail(err);return;}
      c.timer = setTimeout(refreshScreen, 1000);
    }
    c.visible = () => {
      if(!mounted()){
        if(c.dialog?.open){c.dialog.close();return;}
        if(c.capability || c.busy){const old = forget();releaseCapability(old).catch(() => {});}
        clearTimeout(c.timer);c.timer = null;c.checked = false;return;
      }
      if(!c.checked && !c.busy){c.checked = true;run(check);}
      else if(!c.timer && !c.busy && (c.capability || c.state === 'asleep')) c.timer = setTimeout(refreshScreen, c.capability ? 0 : 5000);
    };
    let inputQueue = Promise.resolve(), pendingInput = 0;
    function input(events){
      if(!c.control || !c.dialog?.open || Date.now() >= c.expires || c.busy) return;
      if(pendingInput >= 128){failure.textContent = 'Input is arriving too quickly. Wait for the computer to catch up.';controls();return;}
      const capability = c.capability, generation = c.sequence; pendingInput++;
      inputQueue = inputQueue.then(async () => {
        if(!current(generation) || capability !== c.capability || !c.control || Date.now() >= c.expires) return;
        try {await op('input', {capability, events});}
        catch(err){if(current(generation)) fail(err);}
      }).finally(() => {pendingInput--;});
    }
    const wake = button('Wake', () => run(async generation => {
      if(c.updatePending) return;
      state('starting', 'Waking computer…');
      await op('start');
      if(current(generation)) await session(false, generation);
    }), {'aria-label':'Wake computer'});
    const retry = button('Retry', () => run(check), {'aria-label':'Retry computer'});
    const toggle = button('Take control', () => {
      if(c.control){
        const old = forget();state('connecting', 'Releasing control…');
        // DREAM-731: a control session that has already ended (its view was closed first) is released: never an error.
        run(async generation => {await releaseCapability(old).catch(() => {});if(current(generation)) await session(false, generation);});
      } else run(generation => session(true, generation));
    }, {class:'bt-pill bt-computer-toggle', 'aria-label':'Take control', 'aria-pressed':'false'});
    const pillState = node('span', 'Watching', {class:'bt-computer-state'});
    const pillbar = node('div', '', {class:'bt-computer-pillbar'});pillbar.append(pillState, toggle);pillbar.hidden = true;
    const open = button('', () => {
      if(!c.capability || c.dialog?.open || c.busy) return;
      const d = c.dialog = node('dialog', '', {class:'bt-live-dialog bt-computer-dialog', 'aria-label':bot.name + ' computer'});
      const toolbar = node('div', '', {class:'bt-computer-toolbar'});
      const fit = button('Fit screen', () => {
        fitScreen();
        // Ask the existing viewer to remeasure its surface, never resize the remote desktop.
        try {remote.contentWindow?.dispatchEvent(new Event('resize'));} catch {}
      }, {class:'bt-pill',title:'Fit the whole computer screen in this view'});
      const minimize = button('↙', () => d.close(), {class:'bt-round bt-computer-close', 'aria-label':'Minimize computer', title:'Minimize computer'});
      toolbar.append(node('b',bot.name + ' computer'),fit,minimize);
      d.addEventListener('keydown', event => {
        if(event.key === 'Escape'){event.preventDefault();d.close();return;}
        if(event.key !== 'Tab') return;
        const nodes = [...d.querySelectorAll('button,input,select,textarea,summary,iframe,[tabindex]')].filter(n => !n.disabled && n.tabIndex >= 0 && n.getClientRects().length);
        const first = nodes[0], last = nodes[nodes.length - 1];
        if(event.shiftKey && document.activeElement === first){event.preventDefault();last?.focus();}
        else if(!event.shiftKey && document.activeElement === last){event.preventDefault();first?.focus();}
      });
      d.append(toolbar, box); root.append(d);d.showModal();controls();showRemote();screenResize.observe(viewport);fitScreen();
      requestAnimationFrame(() => {if(d.open) fitScreen();});
      d.addEventListener('close', () => {
        // Invalidate queued input and late control grants before returning to the preview.
        const needsRetry = c.state === 'error', old = forget();
        c.dialog = null;screenResize.disconnect();
        if(c.mount?.isConnected) c.mount.append(box);else box.remove();
        d.remove();fitScreen();
        if(needsRetry){releaseCapability(old).catch(() => {});controls();retry.focus({preventScroll:true});}
        else if(mounted()){
          state('connecting', 'Returning to preview…');
          run(async generation => {
            await releaseCapability(old).catch(() => {});
            if(current(generation)) await session(false, generation);
          }).then(() => {if(mounted() && !c.dialog?.open) (c.capability ? open : retry).focus({preventScroll:true});});
        } else {releaseCapability(old).catch(() => {});c.checked = false;}
      }, {once:true});
    }, {class:'bt-computer-open', 'aria-label':'Open computer'});
    open.append(node('span', '↗ Expand'));
    function point(event){
      const r = frame.getBoundingClientRect();
      return {x:Math.min(frame.naturalWidth - 1, Math.max(0, Math.floor((event.clientX - r.left) * frame.naturalWidth / r.width))),
        y:Math.min(frame.naturalHeight - 1, Math.max(0, Math.floor((event.clientY - r.top) * frame.naturalHeight / r.height)))};
    }
    frame.onclick = event => {if(c.control && frame.naturalWidth) input([{type:'click', ...point(event), button:1}]);};
    frame.oncontextmenu = event => {event.preventDefault();if(c.control && frame.naturalWidth) input([{type:'click', ...point(event), button:3}]);};
    frame.onwheel = event => {if(c.control){event.preventDefault();input([{type:'scroll', direction:event.deltaY < 0 ? 'up' : 'down', clicks:Math.min(5, Math.max(1, Math.ceil(Math.abs(event.deltaY) / 100)))}]);}};
    frame.onkeydown = event => {
      if(!c.control || event.key === 'Escape' || event.key === 'Tab' || event.isComposing || event.repeat) return;
      const names = {Enter:'Return', Backspace:'BackSpace', Delete:'Delete', ArrowLeft:'Left', ArrowRight:'Right', ArrowUp:'Up', ArrowDown:'Down', Home:'Home', End:'End', PageUp:'Prior', PageDown:'Next'};
      const key = names[event.key] || (/^[a-zA-Z0-9]$/.test(event.key) ? event.key : null);
      if(key && (event.ctrlKey || event.altKey || names[event.key])){event.preventDefault();input([{type:'key', key:(event.ctrlKey?'ctrl+':'')+(event.altKey?'alt+':'')+(event.shiftKey?'shift+':'')+key}]);}
      else if(event.key.length === 1 && !event.metaKey){event.preventDefault();input([{type:'text',text:event.key}]);}
    };
    const maintenance = node('section', '', {class:'bt-computer-maintenance', 'aria-label':'Desktop version'});
    let maintenanceDialog = null;
    const maintenanceOpen = button('Desktop version', () => {
      if(maintenanceDialog) return;
      maintenanceDialog = node('dialog', '', {class:'bt-live-dialog', 'aria-label':'Desktop version'});
      const close = button('Close', () => maintenanceDialog.close(), {class:'bt-pill'});
      maintenanceDialog.append(node('h2', 'Desktop version'), maintenance, close);
      maintenanceDialog.addEventListener('close', () => {
        updateAck.checked = false;stopAck.checked = false;
        maintenanceDialog.remove();maintenanceDialog = null;controls();
      });
      root.append(maintenanceDialog);maintenanceDialog.showModal();controls();
    }, {class:'bt-pill'});
    const maintenanceError = node('p', '', {role:'alert'});
    const maintenanceRefresh = button('Check computer status', () => run(check), {class:'bt-pill'});
    const updateStatus = node('p', '', {role:'status', 'aria-live':'polite'});
    const updateResult = node('p', '', {role:'status', 'aria-live':'polite'});
    const updateConsent = node('label', '', {class:'bt-drow'});
    const updateAck = node('input', '', {type:'checkbox', class:'bt-check'});
    updateConsent.append(updateAck, node('span', 'I understand: home files and browser profiles are kept; other files and installed software inside this bot desktop are replaced.', {class:'bt-grow'}));
    const updateButton = button('Update bot desktop', () => {
      if(updateButton.disabled) return;
      const args = {expected_revision:c.modeRevision, expected_image_id:c.imageId,
        expected_available_image_id:c.availableImageId, acknowledge_disposable_state:true};
      const mode = c.mode;
      updateAck.checked = false;updateResult.textContent = '';
      run(async generation => {
        const result = await op('update', args);
        if(!current(generation)) return;
        if(result.updated !== true || result.running !== false || result.image_id !== args.expected_available_image_id ||
            result.image_update_available !== false || result.update_pending !== false || result.mode !== mode ||
            result.mode_revision !== args.expected_revision) throw new Error('Computer update was not confirmed. Retry checks its status; it does not repeat the update.');
        // The status is fetched separately; a failure there must never turn a confirmed replacement into an
        // invitation to replay it.
        updateResult.textContent = 'Computer updated. Home files and browser profiles were kept.';
        try {await check(generation);}
        catch(err){throw new Error('Update completed, but computer status could not be checked. Check status before continuing. ' + err.message);}
        if(current(generation) && c.state === 'asleep') updateResult.textContent += ' Wake when ready.';
      });
    }, {class:'bt-pill'});
    updateAck.onchange = controls;
    const stopConsent = node('label', '', {class:'bt-drow'});
    const stopAck = node('input', '', {type:'checkbox', class:'bt-check'});
    stopConsent.append(stopAck, node('span', 'Stop this computer and close its apps. Unsaved work may be lost.', {class:'bt-grow'}));
    const stopButton = button('Stop computer', () => {
      if(stopButton.disabled) return;
      stopAck.checked = false;updateResult.textContent = '';
      run(async generation => {
        await op('stop');
        if(!current(generation)) return;
        c.capability = null;c.control = false;c.viewer = null;clearTimeout(c.expiryTimer);detachRemote();frame.hidden = true;
        if(c.url){URL.revokeObjectURL(c.url);c.url = null;frame.removeAttribute('src');}
        await check(generation);
      });
    }, {class:'bt-pill'});
    stopAck.onchange = controls;
    maintenance.append(node('p', 'This updates only this bot’s local sandbox desktop: its bundled browser, desktop apps and operating-system files. It does not update your PC or connect to a cloud server.'), node('p', 'The bot desktop must be stopped first. Updating recreates it from the installed desktop version and preserves its home folder and browser profiles. Files and software outside that home folder are replaced.'), updateStatus, maintenanceError, maintenanceRefresh, stopConsent, stopButton, updateConsent, updateButton, updateResult);
    placeholder.append(message, wake, retry);viewport.append(frame, remote, placeholder, open, failure);
    box.append(info, maintenanceOpen, viewport, pillbar);controls();
    // Redraws move the stable surface synchronously; observe after the move, never revoke mid-redraw.
    new MutationObserver(() => {if(!mounted()) c.visible();}).observe(root, {childList:true, subtree:true, attributes:true, attributeFilter:['hidden','style','class']});
    document.addEventListener('visibilitychange', c.visible);
    return c;
  }

  function signinControls(row, model, engine){
    if(engine.id === 'gemini') return;   // DREAM-834: Gemini signs in inside Google's own Antigravity program, never here
    const provider = engine.id === 'codex' ? 'ChatGPT' : engine.label;
    const bar = node('div', '', {class: 'bt-bar'});
    if(model.signed){
      if(engine.id === 'codex') bar.append(
        button(signinRefreshing ? 'Refreshing sign-in…' : 'Refresh sign-in', refreshSignin, {'data-key':'signin:refresh:codex'}),
        button('Sign in again', () => startSignin(engine.id, 'device')),
        button('Use browser sign-in', () => startSignin(engine.id, 'browser')));
      bar.append(button('Sign out of ' + provider, () => confirm('Sign out of ' + provider + '?', () => dispatch('signout', {engine: engine.id}))));
    }
    else {bar.append(button(engine.id === 'codex' && signinMessage ? 'Sign in again' : 'Sign in to ' + provider, () => startSignin(engine.id, engine.id === 'codex' ? 'device' : null)));
      if(engine.id === 'codex') bar.append(button('Use browser sign-in', () => startSignin(engine.id, 'browser')));}
    bar.querySelectorAll('button').forEach(n => {n.disabled = signinBusy || signinPending();});
    row.append(bar);
    if(engine.id === 'codex') row.append(node('p', signinMessage, {class:'bt-help',role:'status'}));
    if(!login || login.engine !== engine.id || (login.state === 'connected' && !model.signed)) return;
    const card = node('div', '', {class: 'bt-signin', role: 'group', 'aria-label': provider + ' sign-in'});
    card.append(node('p', login.message || 'Complete sign-in in your browser.', {role:'status'}));
    if(['pending', 'verifying'].includes(login.state)){
      // Only an owner click opens the provider page. Never interpolate it as HTML or auto-open a popup.
      if(login.url && /^https:\/\//.test(login.url)) card.append(node('a', 'Open sign-in page', {href: login.url, target: '_blank', rel: 'noopener noreferrer', class: 'bt-pill'}));
      if(login.user_code) card.append(node('p', 'Code: ' + login.user_code));
      if(login.mode === 'auth-url') bar.append(button('Paste return URL', () => form('Finish ' + provider + ' sign-in', [{key: 'text', label: 'Return URL or code', max: 8000}],
        v => dispatch('signin-submit', {id: login.login_id, text: v.text}), 'Submit')));
      const cancel = button('Cancel sign-in', async () => {
        if(signinBusy) return; signinBusy=true; ui.render();
        try {const result=await dispatch('signin-cancel',{id:login.login_id});if(result){clearTimeout(poll);login=null;}}
        finally{signinBusy=false;ui.render();}
      }); cancel.disabled=signinBusy;card.append(cancel);
    }
    row.append(card);
  }
  async function refreshSignin(){
    if(signinBusy || signinPending()) return;
    signinBusy=true;signinRefreshing=true;signinMessage='Refreshing ChatGPT sign-in… Interrupted work remains paused.';ui.render();
    try {
      const result=await dispatch('signin-refresh',{engine:'codex'});
      if(!result){try{await refresh();}catch{/* Keep the actionable refresh failure visible. */}}
      signinMessage=result?.message || 'Could not refresh ChatGPT sign-in. Use Sign in again. Interrupted work remains paused.';
    } finally {
      signinBusy=false;signinRefreshing=false;ui.render();
      if(document.activeElement===document.body)root.querySelector('[data-key="signin:refresh:codex"]')?.focus();
    }
  }
  async function startSignin(engine, method){
    if(signinBusy || signinPending()) return;
    // Reserve a browsing context during the click, before the async login request consumes its gesture.
    const popup = window.open('about:blank', '_blank');
    if(popup) popup.opener = null;
    signinBusy=true;signinMessage='';ui.render();
    try {
      const result = await dispatch('signin-start', {engine, method});
      if(!result){popup?.close(); return;}
      try {const url = new URL(result.url); if(url.protocol !== 'https:' || !url.hostname || url.username || url.password) throw new Error('Invalid sign-in URL');
        if(popup && !popup.closed) popup.location.replace(url.href);
      } catch {popup?.close();}
      login = {...result, engine}; clearTimeout(poll); poll = setTimeout(pollSignin, 1500);
    } finally {signinBusy=false;ui.render();}
  }
  async function pollSignin(){
    if(!login || !['pending', 'verifying'].includes(login.state)) return;
    const id = login.login_id;
    try {
      const result = await request('/api/act', {type: 'signin-status', p: {id}});
      if(login?.login_id !== id) return;
      if(result.state === 'connected'){
        await refresh();
        if(!ui.data.MODELS[login.engine]?.signed){Object.assign(login, {state: 'verifying', message: 'Waiting for Dream to verify sign-in…'}); ui.render(); poll = setTimeout(pollSignin, 1500); return;}
      }
      Object.assign(login, result); ui.render();
      if(result.state === 'pending') poll = setTimeout(pollSignin, 1500);
      else {await refresh(); if(result.state === 'error') notice(result.message, true);}
    } catch(err){notice('Could not check sign-in: ' + err.message, true); poll = setTimeout(pollSignin, 3000);}
  }
  async function boot(){
    if(loading || ui) return; loading = true; root.replaceChildren(status, error); notice('Connecting to Dream…');
    try {
      if(!token) throw new Error('Open Bots from Dream or run dream bots open to get an authenticated link.');
      await refresh();
      const script = node('script', '', {src: 'bots.js'}); script.onerror = () => {loading = false; notice('The Bots renderer could not load. Reload this page.', true);};
      document.body.append(script);
    } catch(err){loading = false; notice(err.message, true); status.replaceChildren(button('Retry connection', boot));}
  }
  window.DreamBotsTransport = {catalogRequest:request,refresh,usage, artifacts, computer, dispatch, upload, createForm, confirm, signinControls, notice, groupEdit, identityEdit, library, files, preview, download, setupDraft, editSetup, apps,
    duplicate(c){return form('Duplicate ' + c.name, [{key: 'name', label: 'New bot name', value: (c.name + ' copy').slice(0, 60), max: 60}], values => ui.act('duplicate', values));},
    ready(value){ui = value; loading = false; root.append(status, error);
      const group = button('New group', () => createForm('group'), {'data-key': 'side:group'}); root.querySelector('.bt-side-foot').prepend(group); connect();
      if(ui.state.sel.id) dispatch('select', {...ui.state.sel}, ui.state.sel);}
  };
  window.addEventListener('beforeunload', () => {
    for(const [id,c] of computers){clearTimeout(c.timer);clearTimeout(c.expiryTimer); if(c.url) URL.revokeObjectURL(c.url);
      if(c.capability) fetch('/api/computer/'+encodeURIComponent(id), {method:'POST',keepalive:true,headers:{'X-Dream-Token':token,'Content-Type':'application/json'},body:JSON.stringify({op:'end_session',capability:c.capability})}).catch(()=>{});}
    clearTimeout(reconnect); clearTimeout(watchdog); clearTimeout(poll); if(socket){socket.onclose = null; socket.close();}});
  boot();
})();
