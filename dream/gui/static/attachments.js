/* User-selected files belong to the draft until the server accepts the message. */
const draftAttachments = (() => {
  const footer = document.querySelector('footer');
  footer.insertAdjacentHTML('afterbegin', '<div id="attachments" aria-label="Attached files" aria-live="polite"></div>');
  document.querySelector('.composer').insertAdjacentHTML('afterbegin', '<button id="attach" type="button" aria-label="Attach files" title="Attach files · up to 8 files, 25 MiB each">＋</button><input id="file-input" type="file" multiple hidden>');
  const picker = $('file-input'), list = $('attachments'), attach = $('attach');
  const key = 'dream-draft:' + TOKEN;
  let files = [];
  // Stable managed conversation identity is independent of its backend token.
  // Pending text stays in this view until an exact revision is acknowledged.
  let owner = null, generation = 0, revision = 0, edit = 0, acknowledged = 0;
  let initialized = false, loading = null, saving = null, timer = null, error = '';
  let retries = 0, retryTimer = null, quiet = false;     // DREAM-453: a passing storage failure is retried quietly
  let modelDraft = {};
  // DREAM-443: the server's copy when it differs from unsaved text kept in this view. Held until the owner picks one;
  // it never stops Send.
  let conflict = null;
  // DREAM-449 (owner, 2026-11-14, blocked again after switching models: [feedback]): the
  // other view was this one. A save that reached the server while the conversation was reconnecting, or whose
  // answer timed out, left this view one revision behind, and every later save was refused. A saved copy that is
  // empty, or is text this view sent, or is the start of what is in the box now, is this view's own: it is saved
  // over. Only text from somewhere else is a clash, and that never stops Send (DREAM-443).
  const CLASH = 'A different draft was saved for this conversation in another view. What you typed here is kept and can still be sent.';
  const sentTexts = [];
  const ours = text => !text.trim() || sentTexts.includes(text) || input.value.startsWith(text);
  const status = document.createElement('div');
  status.id = 'workspace-draft-status'; status.setAttribute('role', 'status'); status.hidden = true;
  footer.appendChild(status);
  function body(){
    return {text:input.value, files:files.filter(f => f.id).map(({id,name,size,path,workspace,session_id}) =>
      ({id,name,size,path,workspace,session_id})), ...modelDraft};
  }
  const scopeKey = identity => 'dream-workspace-draft:' + JSON.stringify([identity.workspace_session_id, identity.workspace]);
  const incomplete = () => files.some(f => !f.id);
  const dirty = () => edit !== acknowledged || incomplete();
  function displayStatus(){
    status.hidden = !owner;
    status.textContent = !owner ? '' : error || (!initialized ? 'Loading saved draft…' :
      saving ? 'Saving draft…' : dirty() ? 'Draft not saved yet' : 'Draft saved');
    status.dataset.state = error && !quiet ? 'error' : !initialized || saving || dirty() || quiet ? 'pending' : 'saved';
    status.style.color = error && !quiet ? 'var(--error, #ff8c9a)' : '';
    if(owner && conflict){
      const has = !!input.value.trim() || files.length > 0;
      const mine = document.createElement('button'); mine.type = 'button'; mine.textContent = has ? 'Keep what I typed' : 'Discard the saved draft';
      mine.onclick = () => { revision = conflict.revision; conflict = null; error = ''; edit++; remember(); flush(); };
      const theirs = document.createElement('button'); theirs.type = 'button'; theirs.textContent = 'Use the saved draft';
      theirs.onclick = () => { const saved = conflict; revision = saved.revision; conflict = null; error = ''; restoreDraft(saved); acknowledged = edit; remember(); displayStatus(); };
      status.append(' ', mine, ' ', theirs);
    } else if(owner && error && !quiet){
      const retry = document.createElement('button'); retry.type = 'button'; retry.textContent = 'Retry draft storage';
      retry.onclick = () => initialized ? flush() : bindSession(true);
      status.appendChild(retry);
    }
  }
  function remember(){
    try {
      sessionStorage.setItem(owner ? scopeKey(owner) : key,
        JSON.stringify(owner ? {body:body(), revision, pending:dirty()} : body()));
    } catch(e) {
      if(owner && dirty()) { error = 'Draft backup unavailable. Keep this view open until the server saves it.'; displayStatus(); }
    }
  }
  function save(){
    edit++;
    remember();
    if(owner){ clearTimeout(timer); timer = setTimeout(flush, 250); displayStatus(); }
  }
  async function request(method, payload){
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch('/api/workspace-draft', {method, signal:controller.signal,
        headers:{'X-Dream-Token':TOKEN, 'Content-Type':'application/json'},
        ...(payload ? {body:JSON.stringify(payload)} : {})});
      let data;
      try { data = await response.json(); } catch(e) {
        const failure = Error('Draft storage returned an unreadable response. Your text is kept here.');
        failure.passing = true; throw failure;
      }
      if(!response.ok){
        const failure = Error(data.error || 'Draft could not be saved. Your text is kept here.');
        failure.status = response.status; failure.passing = response.status === 503; throw failure;
      }
      return data;
    } finally { clearTimeout(timeout); }
  }
  // DREAM-453 (the owner's window, 2026-11-14: a red "Draft storage returned an unreadable response" line with a
  // Retry button stayed under the message box until the next keystroke): a failure that passes by itself -- no
  // readable answer, a timeout, no connection, storage busy -- is retried here, quietly, until it goes through.
  // Nothing is lost meanwhile and Send never waits for it. A failure with a reason (disk full, another
  // conversation) is still shown.
  const passing = e => !!e && (e.passing === true || e.name === 'AbortError' || e instanceof TypeError);
  function retryLater(){
    clearTimeout(retryTimer);
    const wait = [2000, 5000, 15000][retries] ?? 30000; retries++;
    retryTimer = setTimeout(() => { if(owner && !conflict) initialized ? flush() : bindSession(true); }, wait);
  }
  function settled(){ retries = 0; quiet = false; clearTimeout(retryTimer); }
  function validResponse(data, identity){
    if(data?.conversation_id !== identity.workspace_session_id || data?.workspace !== identity.workspace ||
       !Number.isSafeInteger(data?.revision) || data.revision < 0 || typeof data.text !== 'string' || !Array.isArray(data.files))
      throw Error('Draft response belongs to another conversation or is invalid. Your current text is kept here.');
  }
  function restoreDraft(draft){
    input.value = draft.text;
    files = draft.files.slice(0,8).filter(f => f && typeof f.id === 'string' && typeof f.name === 'string').map(f => ({...f,
      reattach_required:!!f.reattach_required || f.workspace !== owner.workspace || f.session_id !== owner.session_id}));
    modelDraft = {};
    for(const k of ['model','effort']) if(typeof draft[k] === 'string') modelDraft[k] = draft[k];
    grow(); render();
  }
  async function bindSession(force = false){
    const session = window.DREAM_SESSION;
    if(!session?.workspace_session_id || !session.workspace || !session.session_id) return;
    if(force !== true && owner && scopeKey(owner) === scopeKey(session) && owner.session_id === session.session_id) return;
    const previous = owner;
    const preserve = previous ? scopeKey(previous) === scopeKey(session) && dirty() : edit > 0;
    if(previous) remember();
    owner = {workspace_session_id:session.workspace_session_id,workspace:session.workspace,session_id:session.session_id};
    const identity = owner, epoch = ++generation;
    clearTimeout(timer); saving = null; initialized = false; error = ''; revision = 0; conflict = null;
    clearTimeout(retryTimer); quiet = false;
    if(!preserve){
      files.forEach(f => f.controller?.abort()); files = []; input.value = ''; modelDraft = {}; edit = acknowledged = 0;
    } else {
      files.forEach(f => { if(f.id && f.session_id !== owner.session_id) f.reattach_required = true; });
    }
    let cached = null;
    try { cached = JSON.parse(sessionStorage.getItem(scopeKey(identity)) || 'null'); } catch(e) { /* Server remains authoritative. */ }
    if(!preserve && cached?.pending && typeof cached.body?.text === 'string' && Array.isArray(cached.body.files)){
      restoreDraft(cached.body); edit++;
    }
    const initialEdit = edit;
    const hasLocal = preserve || !!cached?.pending;
    render(); displayStatus();
    loading = (async () => {
      try {
        const draft = await request('GET');
        if(epoch !== generation) return false;
        validResponse(draft, identity); revision = draft.revision; initialized = true; settled();
        if(!hasLocal && edit === initialEdit){ restoreDraft(draft); acknowledged = edit; }
        else if(cached?.pending && cached.revision !== draft.revision){
          // DREAM-443 (owner, 2026-11-14: [feedback]): this left the view
          // unable to send, and Retry only repeated the same check. Now the same text is no clash, an empty box
          // takes the saved draft, and otherwise both copies are kept, Send still works, and the status line
          // offers one press for either copy.
          const same = draft.text === input.value && !files.length && !draft.files.length;
          if(same) acknowledged = edit;
          else if(!input.value.trim() && !files.length){ restoreDraft(draft); acknowledged = edit; }
          else if(ours(draft.text) && !draft.files.length){ /* this view's own earlier save: what is here is saved over it below */ }
          else { conflict = draft; error = CLASH; }
        }
        remember(); displayStatus();
        if(dirty()) { clearTimeout(timer); timer = setTimeout(flush, 0); }
        return true;
      } catch(e){
        if(epoch === generation){
          if(passing(e)){ quiet = true; error = 'Saved draft not loaded yet. What you type is kept here; Dream keeps trying.'; retryLater(); }
          else error = e.message;
          displayStatus();
        }
        return false;
      } finally { if(epoch === generation){ loading = null; render(); displayStatus(); } }
    })();
    return loading;
  }
  async function flush(){
    clearTimeout(timer);
    if(!owner) return false;  // Legacy tabs have no durable-eviction guarantee.
    if(loading) await loading;
    if(!initialized || conflict) { displayStatus(); return false; }   // a clash is never overwritten unasked
    if(saving) return saving;
    if(!dirty()) return !error;
    if(edit === acknowledged) { displayStatus(); return false; } // Uploads still in flight; no write to acknowledge.
    const epoch = generation, identity = owner;
    saving = (async () => {
      try {
        let healed = false;
        while(edit !== acknowledged){
          const submittedEdit = edit, payload = body(), expected = revision;
          sentTexts.push(payload.text); if(sentTexts.length > 40) sentTexts.shift();
          let draft;
          try {
            draft = await request('PUT', {expected_revision:expected, body:payload,
              conversation_id:identity.workspace_session_id,workspace:identity.workspace,session_id:identity.session_id});
          } catch(e){
            if(e.status !== 409 || healed) throw e;
            healed = true;      // once per save: read what is stored and decide whose it is
            const current = await request('GET');
            if(epoch !== generation) return false;
            validResponse(current, identity);
            // A real clash keeps this view's older revision, so a reload still sees the clash and never overwrites it.
            if(!ours(current.text) || current.files.length){ conflict = current; throw Error(CLASH); }
            revision = current.revision;
            continue;
          }
          if(epoch !== generation) return false;
          validResponse(draft, identity);
          if(draft.revision !== expected + 1) throw Error('Draft revision was not acknowledged. Your text is kept here.');
          const confirmedFiles = draft.files.map(({id,name,size,path,workspace,session_id}) => ({id,name,size,path,workspace,session_id}));
          if(draft.text !== payload.text || JSON.stringify(confirmedFiles) !== JSON.stringify(payload.files) ||
             ['model','effort'].some(k => (draft[k] ?? null) !== (payload[k] ?? null)))
            throw Error('Saved draft did not match your edits. Your text is kept here.');
          revision = draft.revision; acknowledged = submittedEdit; error = ''; settled(); remember();
        }
        return !incomplete();
      } catch(e){
        if(epoch === generation){
          if(passing(e) && !conflict){ quiet = true; error = 'Draft not saved yet. Your text is kept here; Dream keeps trying.'; retryLater(); }
          else { quiet = false; error = e.message; }
          remember();
        }
        return false;
      } finally { if(epoch === generation){ saving = null; displayStatus(); } }
    })();
    displayStatus();
    return saving;
  }
  // DREAM-446 (owner, 2026-11-14: [feedback]): a picture
  // shows as a picture, in the draft and in the sent message. The file just picked is shown from memory; a stored
  // one is read back through the workspace download route.
  const IMAGE = /\.(png|jpe?g|gif|webp|bmp)$/i, thumbs = new Map();
  function thumbFor(key, source){
    let entry = thumbs.get(key);
    if(!entry){
      entry = {url:null, wait:null};
      if(source instanceof Blob) entry.url = URL.createObjectURL(source);
      else entry.wait = fetch('/api/download?path=' + encodeURIComponent(source), {headers:{'X-Dream-Token':TOKEN}})
        .then(response => response.ok ? response.blob() : null)
        .then(blob => (entry.url = blob && /^image\//.test(blob.type) ? URL.createObjectURL(blob) : null))
        .catch(() => null);
      thumbs.set(key, entry);
    }
    const img = document.createElement('img'); img.className = 'attachment-thumb'; img.alt = ''; img.hidden = true;
    img.onload = () => { img.hidden = false; }; img.onerror = () => img.remove();
    if(entry.url) img.src = entry.url;
    else if(entry.wait) entry.wait.then(url => { if(url) img.src = url; else img.remove(); });
    else img.remove();
    return img;
  }
  function render(){
    list.replaceChildren();
    for(const file of files){
      const chip = document.createElement('div'); chip.className = 'attachment' + (file.error || file.reattach_required ? ' failed' : '');
      const name = document.createElement('span'); name.className='attachment-name'; name.textContent=file.name;
      const state = document.createElement('span'); state.className='attachment-state';
      state.textContent = file.reattach_required ? 'Attach again after session restart' : file.error || (file.id ? 'Ready' : 'Uploading…');
      chip.append(name, state);
      if(IMAGE.test(file.name) && (file.file || file.path)) chip.prepend(thumbFor(file, file.file || file.path));
      if(file.error && file.file){
        const retry = document.createElement('button'); retry.textContent='Retry'; retry.disabled=sending;
        retry.onclick = () => upload(file); chip.appendChild(retry);
      }
      const remove = document.createElement('button'); remove.textContent='×'; remove.setAttribute('aria-label','Remove ' + file.name); remove.disabled=sending;
      remove.onclick = () => { file.controller?.abort(); files = files.filter(f => f !== file); render(); save(); };
      chip.appendChild(remove); list.appendChild(chip);
    }
    list.hidden = files.length === 0;
    attach.disabled = sending || files.length >= 8;
    // Only a file that needs attention holds Send, and its chip says so; draft storage never does (DREAM-443).
    send.disabled = sending || files.some(f => !f.id || f.reattach_required);
  }
  async function upload(item){
    const epoch = generation, identity = owner;
    item.error = ''; item.controller = new AbortController(); render();
    // A saved conversation's draft storage accepts only a file tied to its workspace and session, and the server
    // ties an upload to them only for a request that names both (server.py `_upload`). Without the two headers
    // every draft holding a file was refused, so Send stayed blocked (the owner, 2026-11-10).
    const headers = {'Content-Type':'application/octet-stream','X-Dream-Token':TOKEN};
    if(identity){
      headers['X-Dream-Workspace'] = encodeURIComponent(identity.workspace);
      headers['X-Dream-Session'] = encodeURIComponent(identity.session_id);
    }
    try {
      const response = await fetch('/api/upload?name=' + encodeURIComponent(item.name), {method:'POST', headers, body:item.file, signal:item.controller.signal});
      const data = await response.json();
      if(epoch !== generation || !files.includes(item)) return;
      if(!response.ok) throw new Error(data.error || 'Upload failed. Retry or remove this file.');
      if(typeof data.id !== 'string' || typeof data.path !== 'string') throw new Error('Dream did not confirm the uploaded file. Retry or remove it.');
      // Never keep a file the draft cannot save: say so on the file, where Retry and Remove are.
      if(identity && (data.workspace !== identity.workspace || data.session_id !== identity.session_id))
        throw new Error('Dream did not confirm this file for the current conversation. Retry or remove it.');
      Object.assign(item, data); item.file = null;
    } catch(e){ if(epoch !== generation || !files.includes(item)) return; if(e.name !== 'AbortError') item.error = e.message || 'Upload failed. Retry or remove this file.'; }
    render(); save();
  }
  function add(selected){
    if(window.DREAM_PROJECT_SWITCHING){sysline('Wait for the project switch before attaching files.', 'error');return;}
    if(sending) return;
    for(const file of selected){
      if(files.length >= 8){ sysline('Attach at most 8 files per message. Send these first or remove a file.', 'error'); break; }
      const item = {name:file.name, size:file.size, file}; files.push(item);
      if(file.size > 25*1024*1024){ item.error='Over 25 MiB. Choose a smaller file.'; item.file=null; render(); }
      else upload(item);
    }
    save();
  }
  attach.onclick = () => picker.click();
  picker.onchange = () => { add(picker.files); picker.value=''; };
  // Files dropped anywhere on the window join the draft (the owner, 2026-10-03: [feedback]),
  // while the composer is on screen and usable. Only a drag that carries files counts: the skill library and
  // the Nested windows drag their own types. A veil over the page (attachments.css) says what a drop does and
  // sits above the preview frame, which would otherwise swallow the drop.
  const carriesFiles = e => !!e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
  const droppable = () => footer.offsetParent !== null && !footer.closest('[inert]') && !input.readOnly;
  let dragDepth = 0;
  const dragging = on => { footer.classList.toggle('file-drag', on); document.body.classList.toggle('file-drag-page', on); };
  document.addEventListener('dragenter', e => { if(carriesFiles(e) && droppable()){ dragDepth++; dragging(true); } });
  document.addEventListener('dragover', e => { if(carriesFiles(e) && droppable()){ e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; } });
  document.addEventListener('dragleave', e => { if(carriesFiles(e) && --dragDepth <= 0){ dragDepth = 0; dragging(false); } });
  document.addEventListener('drop', e => {
    // DREAM-445: the desktop web view offers a dragged local file as a link whose location is hidden from the page;
    // left alone it would type the file's location into the box and look attached. The desktop window takes such
    // drops itself; a window that has not been restarted yet reaches here, and the drop is refused in words.
    const types = Array.from(e.dataTransfer?.types || []);
    if(!types.includes('Files') && types.includes('text/uri-list') && !e.dataTransfer.getData('text/uri-list') && !e.dataTransfer.getData('text/plain')){
      e.preventDefault();
      sysline('That file was not attached. Press ＋ beside the message box to attach it, or reopen the Dream window so dropped files attach.', 'error');
      return;
    }
    if(!carriesFiles(e)) return;
    dragDepth = 0; dragging(false);
    if(!droppable()) return;
    e.preventDefault();
    if(e.dataTransfer.files.length) add(e.dataTransfer.files);
  });
  input.addEventListener('paste', e => { if(e.clipboardData?.files.length){ e.preventDefault(); add(e.clipboardData.files); } });
  input.addEventListener('input', save);
  try {
    const draft = JSON.parse(sessionStorage.getItem(key) || 'null');
    if(draft && typeof draft.text === 'string') input.value = draft.text;
    files = (Array.isArray(draft?.files) ? draft.files : []).filter(f => typeof f.id === 'string' && typeof f.name === 'string').slice(0,8);
  } catch(e) { /* An invalid saved draft does not block a new conversation. */ }
  grow(); render();
  window.addEventListener('dream:session', bindSession);
  document.addEventListener('visibilitychange', () => { if(document.hidden && owner) flush(); });
  window.addEventListener('pagehide', () => { remember(); if(owner) flush(); });
  function captureRecovery(){
    if(!owner)return null;
    return {conversation_id:owner.workspace_session_id,workspace:owner.workspace,session_id:owner.session_id,
            revision,body:body(),incomplete:incomplete(),dirty:dirty()};
  }
  window.DreamDraftPersistence = {flush,captureRecovery, status:() => ({dirty:!initialized || dirty(),saving:!!saving || !!loading,error}),
    metadata:() => ({...modelDraft}),
    setMetadata(value){
      for(const k of ['model','effort']) if(typeof value?.[k] === 'string' && value[k].length <= 256) modelDraft[k] = value[k];
      save();
    }};
  bindSession();
  function adopt(records){
    if(sending || window.DREAM_PROJECT_SWITCHING || input.readOnly || footer.closest('[inert]')) throw Error('Wait until the chat draft is available before adding this prompt.');
    if(!Array.isArray(records) || records.length>8) throw Error('Attach at most 8 files to a chat draft.');
    const session=window.DREAM_SESSION;
    if(!session?.workspace || !session?.session_id) throw Error('Wait for the active session before transferring files.');
    const merged=[...files], seen=new Map(files.filter(f=>f.id).map(f=>[f.id,f]));
    for(const record of records){
      if(!record || typeof record.id!=='string' || !/^[A-Za-z0-9_-]{1,256}$/.test(record.id)
        || typeof record.name!=='string' || !record.name || record.name.length>200
        || typeof record.path!=='string' || !record.path.startsWith('uploads/') || record.path.includes('\\') || record.path.split('/').includes('..')
        || !Number.isSafeInteger(record.size) || record.size<0 || record.size>25*1024*1024
        || record.workspace!==session.workspace || record.session_id!==session.session_id)
        throw Error('A reference file belongs to another session or was not confirmed. Attach it again in the current workspace.');
      const previous=seen.get(record.id);
      if(previous){
        if(previous.path!==record.path || previous.name!==record.name || previous.size!==record.size) throw Error('Conflicting attachment metadata. Keep the existing draft and attach the file again.');
        continue;
      }
      const copy={id:record.id,name:record.name,size:record.size,path:record.path,workspace:record.workspace,session_id:record.session_id};
      merged.push(copy); seen.set(copy.id,copy);
    }
    if(merged.length>8) throw Error('The chat draft would have more than 8 files. Remove a file before adding this prompt.');
    files=merged;render();save();
  }
  return {render, save, adopt, ready:() => files.every(f => f.id && !f.reattach_required), ids:() => files.map(f => f.id),
    // The files of a sent message as chips with the same words as before ("a.png, b.pdf"); pictures get thumbnails.
    sentRow(names){
      const row = document.createElement('span'); row.className = 'sent-attachments';
      names.forEach((name, index) => {
        if(index) row.append(', ');
        const chip = document.createElement('span'); chip.className = 'sent-attachment';
        if(IMAGE.test(name)) chip.append(thumbFor('sent:' + name, 'uploads/' + name));
        chip.append(name); row.append(chip);
      });
      return row;
    },
    // What exactly is holding Send, in words that point at the control that clears it.
    blocker(){
      if(files.some(f => f.reattach_required)) return 'A file above the message box is from before the restart. Press × beside it to remove it, or attach it again, then send.';
      if(files.some(f => f.error)) return 'A file above the message box did not upload. Press Retry or × beside it, then send.';
      if(files.some(f => !f.id)) return 'A file above the message box is still uploading. Wait a moment, or press × beside it to send without it.';
      return '';
    },
    captureSubmission(){ return {generation,edit,text:input.value,files:[...files]}; },
    captureRecovery,
    acknowledgeSubmission(ticket){
      if(!ticket || ticket.generation !== generation) return false;
      if(edit === ticket.edit && input.value === ticket.text) input.value = '';
      files = files.filter(f => !ticket.files.includes(f));
      render(); grow(); save(); return true;
    },
    sent(ids){ files = files.filter(f => !ids.includes(f.id)); render(); save(); }};
})();
