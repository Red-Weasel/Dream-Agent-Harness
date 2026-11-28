/* Factory: independently connected terminals on a persistent workflow board. */
(() => {
  'use strict';
  const root = document.documentElement;
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
  const button = (text, title, fn) => { const b = el('button', text); b.type = 'button'; b.setAttribute('aria-label', title || text); b.title = title || text; b.onclick = fn; return b; };
  const select = label => { const n = el('select'); n.setAttribute('aria-label', label); return n; };
  const page = el('section', null, 'ds-page'); page.id = 'dream-deepsleep'; page.setAttribute('aria-label', 'Factory terminal workspace'); page.hidden = true;
  const toolbar = el('header', null, 'ds-toolbar');
  const brand = el('div', null, 'ds-brand'); brand.append(el('span', 'FACTORY', 'ds-eyebrow'), el('h1', 'Your models, connected.'));
  const controls = el('div', null, 'ds-controls');
  const provider = select('New terminal provider'), model = el('input'), profile = select('Terminal experience'), terminalEffort = select('New terminal effort');
  model.setAttribute('aria-label','New terminal model');
  for (const [value, label] of [['native', 'Native CLI'], ['dream', 'Dream workflow']]) { const option = el('option', label); option.value = value; profile.append(option); }
  const terminalName = el('input', null, 'ds-terminal-name'); terminalName.type = 'text'; terminalName.maxLength = 100;
  terminalName.placeholder = 'e.g. Research'; terminalName.setAttribute('aria-label', 'Nickname (optional)');
  terminalName.title = 'Name this terminal before opening it, for example Claude · Research';
  const terminalRepo = el('input'); terminalRepo.type = 'text'; terminalRepo.required = true;
  terminalRepo.autocomplete = 'off'; terminalRepo.spellcheck = false;
  terminalRepo.setAttribute('aria-label', 'Session repository folder');
  terminalRepo.placeholder = '/absolute/path/to/project';
  const savedRepos = select('Saved repository');
  const repoStatus = el('p', '', 'ds-repo-picker-status'); repoStatus.setAttribute('role', 'status');
  let terminalDraft = false, repoRequest = 0, repoProjects = [], repoProjectsLoaded = false, folderRequest = null;
  const browseRepo = button('Browse…', 'Browse for repository folder', browseRepository);
  for (const field of [terminalRepo, terminalName, provider, model, profile, terminalEffort]) field.addEventListener('input', () => { terminalDraft = true; });
  terminalRepo.addEventListener('input', () => { terminalRepo.setCustomValidity(''); savedRepos.value = [...savedRepos.options].some(option=>option.value===terminalRepo.value)?terminalRepo.value:''; });
  savedRepos.onchange = () => { if (savedRepos.value) terminalRepo.value = savedRepos.value; terminalRepo.setCustomValidity(''); terminalDraft = true; terminalRepo.focus(); };
  const labeled = (label, control) => { const row=el('label',label);row.append(control);return row; };
  function makeDialog(title, cls, opener) {
    const dialog=el('dialog',null,'ds-dialog '+cls);dialog.setAttribute('aria-label',title);dialog.append(el('h2',title));
    dialog.addEventListener('close',()=>{
      const focused=document.activeElement;
      // Native dialogs restore their opener. Do not steal focus back after
      // the user has already moved into a terminal while close was queued.
      if(!page.querySelector('dialog[open]')&&!selectedFactory&&(!focused||focused===document.body||dialog.contains(focused)))opener()?.focus();
    });return dialog;
  }
  const add = button('Add terminal', 'Add terminal', () => openTerminalDialog()); add.className = 'ds-primary';
  const tileButton = button('Arrange', 'Tile terminals', () => tileNodes());
  const refreshButton = button('Sync workspace', 'Sync workspace', async() => { if(await refresh())message('Workspace synced. Running sessions are unchanged.');menuStatus.textContent=feedback.textContent; });
  const groupButton = button('Group task', 'Plan a group task', () => { updateGroup();groupPanel.showModal();groupPrompt.focus(); });
  const connectionsButton = button('Message board', 'Message Board: show connections and delivery activity', () => setChannelOpen(activity.hidden));
  const workspaceButton=button('Workspace settings','Workspace settings',()=>{menuDialog.close();workspaceName.value=displayName;loadPresets();workspaceDialog.showModal();});
  const menuButton=button('Workspace ▾','Workspace menu',()=>menuDialog.showModal());
  const terminalDialog=makeDialog('New terminal','ds-terminal-dialog',()=>add);
  const repoFields=el('section',null,'ds-repo-picker ds-terminal-group');repoFields.setAttribute('aria-label','Folder');
  const repoHelp=el('p','Each terminal keeps its own repository. Changing directory in a terminal does not change other sessions. To use another repository later, create a new session.','ds-repo-help');repoHelp.id='ds-repo-help';terminalRepo.setAttribute('aria-describedby',repoHelp.id);
  const repoPathRow=el('div',null,'ds-repo-path-row');repoPathRow.append(terminalRepo,browseRepo);
  terminalRepo.id='ds-terminal-folder';const folderLabel=el('label','Folder');folderLabel.htmlFor=terminalRepo.id;
  const savedFoldersEmpty=el('p','No saved folders. Browse to a folder or enter its path.','ds-saved-folders-empty');savedFoldersEmpty.hidden=true;
  const savedFolders=el('details',null,'ds-terminal-disclosure');savedFolders.append(el('summary','Saved folders'),labeled('Saved repository',savedRepos),savedFoldersEmpty,repoHelp);
  repoFields.append(folderLabel,repoPathRow,el('p','Each terminal keeps its own folder.','ds-terminal-folder-note'),repoStatus,savedFolders);
  const modelGroup=el('section',null,'ds-terminal-group');modelGroup.setAttribute('aria-label','Model settings');
  // The catalog owns the visible picker, custom ID and status/refresh nodes.
  // Keep its host inside this group so asynchronous updates cannot reorder fields.
  const terminalFields=el('div',null,'ds-terminal-model-fields');
  const effortField=labeled('Effort',terminalEffort);effortField.className='ds-terminal-effort';
  terminalFields.append(labeled('Model',model),effortField);
  const terminalAdvanced=el('details',null,'ds-terminal-disclosure ds-terminal-advanced');
  const terminalSummary=el('summary'),terminalConnection=el('span',null,'ds-terminal-connection');
  const terminalChange=el('span','Change','ds-terminal-change');terminalSummary.append(terminalConnection,terminalChange);
  const connectionFields=el('div',null,'ds-form-grid');connectionFields.append(labeled('Provider',provider),labeled('Experience',profile));
  terminalAdvanced.append(terminalSummary,connectionFields,el('p','Native CLI uses the provider’s own terminal. Dream workflow adds structured messages, group tasks and runnable instruction nodes; set its effort with /effort after launch.'));
  modelGroup.append(terminalFields,terminalAdvanced);
  const nicknameGroup=el('section',null,'ds-terminal-group');nicknameGroup.setAttribute('aria-label','Nickname');nicknameGroup.append(labeled('Nickname (optional)',terminalName));
  const createTerminal=button('Create terminal','Create terminal',()=>createNode());createTerminal.className='ds-primary';
  const terminalStatus=el('p','','ds-dialog-status');terminalStatus.setAttribute('role','status');
  const terminalActions=el('div',null,'ds-dialog-actions');terminalActions.append(button('Cancel','Cancel add terminal',()=>terminalDialog.close()),createTerminal);
  terminalDialog.append(repoFields,modelGroup,nicknameGroup,terminalStatus,terminalActions);
  const menuDialog=makeDialog('Workspace menu','ds-menu-dialog',()=>menuButton);
  const menuStatus=el('p','','ds-dialog-status');menuStatus.setAttribute('role','status');
  menuDialog.append(workspaceButton,refreshButton,el('p','Sync reads the latest board state. It does not restart terminals or reload sessions.'),menuStatus,button('Close','Close workspace menu',()=>menuDialog.close()));
  const workspaceDialog=makeDialog('Workspace settings','ds-workspace-dialog',()=>menuButton);
  const workspaceName=el('input');workspaceName.maxLength=60;workspaceName.setAttribute('aria-label','Your message label');workspaceName.onchange=()=>setDisplayName(workspaceName.value,true);
  const workspacePreset={presetSelect:select('Skill preset for new sessions'),presetCost:el('p','','ds-preset-cost'),note:el('p','','ds-dialog-status')};
  workspacePreset.note.setAttribute('role','status');workspacePreset.presetSelect.onchange=()=>usePreset(workspacePreset);
  workspaceDialog.append(labeled('Your message label',workspaceName),labeled('Skill preset for new sessions',workspacePreset.presetSelect),el('p','The preset also applies to new sessions opened from Chat. Existing sessions keep their current tools and skills.'),workspacePreset.presetCost,workspacePreset.note,button('Done','Close workspace settings',()=>{setDisplayName(workspaceName.value,true);workspaceDialog.close();}));
  const creationControls=el('div',null,'ds-toolbar-create'),organizeControls=el('div',null,'ds-toolbar-organize');creationControls.append(add);organizeControls.append(tileButton,groupButton,connectionsButton,menuButton);
  controls.append(creationControls,organizeControls);toolbar.append(brand,controls);
  const feedback = el('p', 'Add terminals to work, or instruction nodes to prepare and connect steps.', 'ds-feedback'); feedback.setAttribute('role', 'status');
  const factoryError=el('p','','ds-factory-error');factoryError.setAttribute('role','alert');factoryError.dataset.error='true';factoryError.hidden=true;
  const groupPanel = makeDialog('Group task','ds-group-dialog',()=>groupButton);
  const targets = select('Research terminals'); targets.multiple = true;targets.hidden=true;
  const participants=el('fieldset',null,'ds-group-participants');participants.append(el('legend','Participants'));const participantList=el('div',null,'ds-participant-list');participants.append(participantList);
  const synthesis = select('Synthesis terminal');
  const groupPrompt = el('textarea'); groupPrompt.rows = 4; groupPrompt.placeholder = 'What should the group work on?'; groupPrompt.setAttribute('aria-label', 'Group task prompt');
  const groupRun = button('Run group', 'Run group task', () => runGroup()); groupRun.className = 'ds-primary';
  const groupStatus=el('p','','ds-dialog-status');groupStatus.setAttribute('role','status');
  const groupActions=el('div',null,'ds-dialog-actions');groupActions.append(button('Cancel','Close group task',()=>groupPanel.close()),groupRun);
  groupPanel.append(el('p','Send one task to selected Dream workflow terminals, then collect their results in a different Workflow terminal.'),targets,participants,labeled('Collect results in',synthesis),labeled('Task',groupPrompt),groupStatus,groupActions);
  synthesis.onchange=()=>updateGroup();groupPrompt.addEventListener('input',()=>updateGroup());
  const viewport = el('div', null, 'ds-viewport'); viewport.setAttribute('aria-label', 'Terminal board'); viewport.tabIndex = 0;
  const canvas = el('div', null, 'ds-canvas');
  const surface = el('div', null, 'ds-surface');
  const board = el('div', null, 'ds-board');
  let zoom = 1, cameraWorkspace = null, pan = null, cameraFloor={width:0,height:0};
  const canvasTools = el('div', null, 'ds-canvas-tools'); canvasTools.setAttribute('role','group'); canvasTools.setAttribute('aria-label','Factory canvas controls');
  const zoomOut = button('−','Zoom out',()=>setZoom(zoom / 1.25));
  const zoomReset = button('100%','Reset zoom to 100%',()=>setZoom(1));
  const zoomIn = button('+','Zoom in',()=>setZoom(zoom * 1.25));
  const zoomFit = button('Fit','Fit all nodes',()=>fitBoard());
  const newStep=button('+ Node','Add instruction node',()=>openOperationPicker());
  const starter=button('Templates','Create software factory template',()=>{refreshTemplateRunners();templateDialog.showModal();});
  const templateDialog=makeDialog('Templates','ds-template-dialog',()=>starter);
  const templateStatus=el('p','','ds-dialog-status');templateStatus.setAttribute('role','status');
  templateDialog.append(el('h3','Software factory'),el('p','Brief → Plan → Build → Test → Review → Approval → Deploy → Maintenance. Creates editable instruction nodes; nothing runs until you assign a Workflow terminal and choose Run step.'),templateStatus,button('Add template','Add software factory template',async()=>{if(await mutate({action:'factory_template',template:'software'},'Software factory created. Assign Workflow terminals and run steps explicitly.')){templateDialog.close();fitBoard();}else templateStatus.textContent=feedback.textContent;}),button('Cancel','Close templates',()=>templateDialog.close()));
  const templateBuilder=select('Template builder terminal'),templateReviewer=select('Template reviewer terminal');
  function refreshTemplateRunners(){const choices=[['','Choose Workflow terminal…'],...Array.from(nodes.values()).filter(n=>automatic(n.data)&&linked(n.data)).map(n=>[n.data.id,n.data.title||n.data.provider])];replaceOptions(templateBuilder,choices,templateBuilder.value);replaceOptions(templateReviewer,choices,templateReviewer.value);}
  const reviewTemplate=el('section',null,'ds-review-template');reviewTemplate.append(el('h3','Build and review loop'),el('p','Build → Review → Route. Passing work goes to Tests and Output. Changes repeat within a limit; invalid reviews or exhausted attempts wait for you. Uses two existing Workflow sessions and starts nothing.'),labeled('Builder and tester',templateBuilder),labeled('Reviewer',templateReviewer),button('Add build and review loop','Add build and review loop',async()=>{if(!templateBuilder.value||!templateReviewer.value||templateBuilder.value===templateReviewer.value){templateStatus.textContent='Choose two different Workflow terminals.';return;}if(await mutate({action:'factory_template',template:'build-review',builder:templateBuilder.value,reviewer:templateReviewer.value,revision:snapshot.factory_revision},'Build and review loop created. Inspect its instructions, then choose Run workflow.',true)){templateDialog.close();fitBoard();}else templateStatus.textContent=feedback.textContent;}));templateDialog.insertBefore(reviewTemplate,templateDialog.children[1]);
  creationControls.append(newStep,starter);
  canvasTools.append(zoomOut,zoomReset,zoomIn,zoomFit);
  surface.append(board); viewport.append(surface); canvas.append(viewport,canvasTools);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); svg.classList.add('ds-wires'); svg.setAttribute('aria-hidden', 'true');
  const defs = document.createElementNS(svg.namespaceURI, 'defs'); const marker = document.createElementNS(svg.namespaceURI, 'marker');
  for (const [k,v] of Object.entries({id:'ds-arrow',viewBox:'0 0 10 10',refX:'9',refY:'5',markerWidth:'7',markerHeight:'7',orient:'auto-start-reverse'})) marker.setAttribute(k,v);
  const arrow = document.createElementNS(svg.namespaceURI, 'path'); arrow.setAttribute('d','M 0 0 L 10 5 L 0 10 z'); marker.append(arrow); defs.append(marker); svg.append(defs); board.append(svg);
  const empty = el('div', null, 'ds-empty'); empty.append(el('span', '✦', 'ds-empty-mark'), el('h2', 'Give every model a seat.'), el('p', 'Add a terminal for Claude, Gemini, Grok, Codex, or your local model. Work separately, connect two sessions, or give the group a shared task.')); board.append(empty);
  const activity = el('aside', null, 'ds-activity'); activity.hidden = true;
  const linksList = el('div', null, 'ds-links-list'), receipts = el('div', null, 'ds-receipts');
  const channelHead=el('header',null,'ds-channel-head');
  const channelMove=button('⠿','Move board channel; arrow keys move, Home resets',null);channelMove.className='ds-channel-move';
  channelHead.append(channelMove,el('h2','Message Board'),button('Close','Close board channel',()=>setChannelOpen(false)));
  const channelAbout=el('p','Posts belong to this board’s repository. @name sends a task to the selected terminal; @everyone explicitly sends to all ready Workflow terminals, including other repositories.','ds-channel-about');
  const channelRepo=el('p','','ds-session-repo-path');channelRepo.setAttribute('aria-label','Message board repository');
  const channelEmpty=el('p','No messages yet. Mention a Workflow terminal to start.','ds-channel-empty');
  const channelHistory=el('div',null,'ds-channel-history');channelHistory.tabIndex=0;channelHistory.setAttribute('aria-label','Board conversation history');
  const connectionDetails=el('details',null,'ds-channel-connections');connectionDetails.append(el('summary','Connections and delivery details'),linksList,receipts);
  const channelComposer=el('div',null,'ds-channel-composer');
  const channelSuggestions=el('div',null,'ds-channel-suggestions');channelSuggestions.hidden=true;channelSuggestions.setAttribute('aria-label','Terminal mention suggestions');
  const channelPrompt=el('textarea');channelPrompt.rows=3;channelPrompt.placeholder='Post to the board, or @name a terminal…';channelPrompt.setAttribute('aria-label','Board channel message');
  const channelStatus=el('p','No @: posts to this repository’s board. @name also sends a task to that terminal.','ds-channel-status');channelStatus.setAttribute('role','status');
  const channelSend=button('Send','Send board channel message',()=>sendChannel());channelSend.className='ds-primary';channelSend.disabled=true;
  channelComposer.append(channelSuggestions,channelPrompt,channelStatus,channelSend);activity.append(channelHead,channelRepo,channelAbout,channelEmpty,channelHistory,connectionDetails,channelComposer);
  const channelGrip=button('◣','Resize message board; arrow keys resize, Home resets',null);channelGrip.className='ds-channel-size';activity.append(channelGrip);
  channelPrompt.addEventListener('input',mentionSuggestions);
  channelPrompt.addEventListener('keydown',event=>{if(event.key==='ArrowDown'&&!channelSuggestions.hidden){event.preventDefault();channelSuggestions.querySelector('button:not(:disabled)')?.focus();}if((event.ctrlKey||event.metaKey)&&event.key==='Enter'&&!event.isComposing){event.preventDefault();sendChannel();}if(event.key==='Escape'&&!channelSuggestions.hidden){event.preventDefault();event.stopPropagation();channelSuggestions.hidden=true;}});
  moveChannel();
  const forwarding = el('input'); forwarding.type = 'checkbox'; forwarding.id = 'ds-forward';
  const forwardLabel = el('label', null, 'ds-forward-label'); forwardLabel.append(forwarding, el('span', 'Automatically forward completed replies on new links'));
  connectionDetails.insertBefore(forwardLabel, linksList);
  connectionDetails.insertBefore(el('p','Automatic links and shared workflows stay within one repository. Use separate workflows for different repositories.'),linksList);
  page.append(toolbar, feedback, factoryError, terminalDialog,groupPanel,workspaceDialog,menuDialog,templateDialog, canvas, activity); document.body.append(page);
  const companions = el('div',null,'ds-companions'); board.append(companions);
  const factoryNodes = new Map();
  let sourcePort='out', selectedFactory=null;
  const nodes = new Map(); let snapshot = {nodes:[],links:[],receipts:[],providers:[]}, pending = false, uncertain = false, reading = false, epoch = 0, source = null, readAgain = false, tiling = false, maximized = null;
  // Layouts are world units. Only the surface and scroll offsets use screen pixels.
  function worldPoint(event) {
    const rect=viewport.getBoundingClientRect();
    return {x:(event.clientX-rect.left+viewport.scrollLeft)/zoom,y:(event.clientY-rect.top+viewport.scrollTop)/zoom};
  }
  function cameraKey() { return appearanceKey('camera'); }
  function saveCamera() { if(cameraWorkspace!==null&&!maximized)saveAppearance(cameraKey(),JSON.stringify({zoom,x:viewport.scrollLeft/zoom,y:viewport.scrollTop/zoom})); }
  function setZoom(value, clientX, clientY, persist=true, fitting=false) {
    if(maximized||pan||[...nodes.values(),...factoryNodes.values()].some(n=>n.gestureActive))return;
    const rect=viewport.getBoundingClientRect(),x=clientX==null?viewport.clientWidth/2:clientX-rect.left,y=clientY==null?viewport.clientHeight/2:clientY-rect.top;
    const anchor={x:(viewport.scrollLeft+x)/zoom,y:(viewport.scrollTop+y)/zoom};
    zoom=Math.max(fitting?.01:Math.min(.25,zoom),Math.min(2,value));
    cameraFloor={width:anchor.x+(viewport.clientWidth-x)/zoom,height:anchor.y+(viewport.clientHeight-y)/zoom};
    board.style.transform=`scale(${zoom})`;viewport.dataset.zoom=String(zoom);
    zoomReset.textContent=Math.round(zoom*100)+'%';zoomOut.disabled=zoom<=.25;zoomIn.disabled=zoom>=2;
    dimensions();viewport.scrollTo(Math.max(0,anchor.x*zoom-x),Math.max(0,anchor.y*zoom-y));
    wires(); if(persist)saveCamera();
  }
  function fitBoard() {
    if(maximized)return;
    const entries=[...nodes.values(),...factoryNodes.values()];
    if(!entries.length){setZoom(1);viewport.scrollTo(0,0);saveCamera();return;}
    const left=Math.min(...entries.map(n=>n.layout.x)),top=Math.min(...entries.map(n=>n.layout.y));
    const right=Math.max(...entries.map(n=>n.layout.x+n.element.offsetWidth)),bottom=Math.max(...entries.map(n=>n.layout.y+n.element.offsetHeight));
    setZoom(Math.min((viewport.clientWidth-48)/(right-left),(viewport.clientHeight-70)/(bottom-top)),undefined,undefined,true,true);
    viewport.scrollTo(Math.max(0,left*zoom-24),Math.max(0,top*zoom-24));saveCamera();
  }
  function cancelPan() {
    if(!pan)return;const old=pan;pan=null;viewport.classList.remove('ds-panning');
    viewport.scrollTo(old.left,old.top);if(viewport.hasPointerCapture(old.id))viewport.releasePointerCapture(old.id);
  }
  viewport.addEventListener('pointerdown',event=>{
    if(event.button!==0||maximized||event.target.closest('.ds-node,.ds-factory-node,.ds-avatar-anchor,button,input,textarea,select,a,[contenteditable]'))return;
    event.preventDefault();viewport.focus({preventScroll:true});
    pan={id:event.pointerId,x:event.clientX,y:event.clientY,left:viewport.scrollLeft,top:viewport.scrollTop};
    viewport.setPointerCapture(event.pointerId);viewport.classList.add('ds-panning');
  });
  viewport.addEventListener('pointermove',event=>{if(pan&&event.pointerId===pan.id)viewport.scrollTo(pan.left+pan.x-event.clientX,pan.top+pan.y-event.clientY);});
  viewport.addEventListener('pointerup',event=>{if(!pan||event.pointerId!==pan.id)return;pan=null;viewport.classList.remove('ds-panning');if(viewport.hasPointerCapture(event.pointerId))viewport.releasePointerCapture(event.pointerId);saveCamera();});
  viewport.addEventListener('pointercancel',cancelPan);viewport.addEventListener('lostpointercapture',cancelPan);
  viewport.addEventListener('wheel',event=>{
    if(!(event.ctrlKey||event.metaKey)||event.target.closest('.ds-terminal,input,textarea,select,[contenteditable]'))return;
    event.preventDefault();setZoom(zoom*Math.exp(-event.deltaY*.002),event.clientX,event.clientY);
  },{passive:false});
  viewport.addEventListener('keydown',event=>{
    if(event.target!==viewport)return;
    if(event.key==='Escape'){cancelPan();return;}
    if(['+','=','-','0','f','F'].includes(event.key)){
      event.preventDefault();if(event.key==='f'||event.key==='F')fitBoard();else setZoom(event.key==='0'?1:zoom*(event.key==='-'?.8:1.25));
    } else if(['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key)){
      event.preventDefault();const step=event.shiftKey?160:40;viewport.scrollBy(event.key==='ArrowLeft'?-step:event.key==='ArrowRight'?step:0,event.key==='ArrowUp'?-step:event.key==='ArrowDown'?step:0);saveCamera();
    }
  });
  viewport.title='Drag empty canvas to pan. Ctrl/⌘ + wheel to zoom. On canvas: +, −, 0, F or arrow keys.';
  const characters = ['penguin','fox','wolf','robot','rabbit'];
  const defaultCharacter = {codex:'penguin',anthropic:'robot',antigravity:'fox',gemini:'fox',grok:'wolf',machx:'rabbit'};
  let handoffFlow=null;
  let channelPosition=null,channelPositionKey=null,channelSize=null,channelAttempt=null,channelSupported=false,channelWorkspace=null,channelFollow=true,channelRestoreScroll=null;
  const channelDrafts=new Map();
  const channelRows=new Map(),channelMentions=new Map();
  let skin = 'terminal', textLayout='terminal', displayName='You', appearanceWorkspace = null, openSessionNode=null;
  function appearanceKey(kind, node) { return 'dream.deepsleep.' + kind + ':' + JSON.stringify(node ? [node.data.workspace || snapshot.workspace || 'default',node.data.id] : snapshot.workspace || 'default'); }
  function readAppearance(key) { try { return localStorage.getItem(key); } catch { return null; } }
  function saveAppearance(key, value) { try { localStorage.setItem(key,value); } catch { message('Appearance changed for this view. Browser storage is unavailable, so it may reset after reload.'); } }
  function setSkin(value, persist = false) {
    skin = 'terminal';
    page.dataset.skin = skin;
    if (persist) saveAppearance(appearanceKey('skin'),skin);
    for(const node of nodes.values())placeAvatar(node);
    // Floating characters never reserve terminal cells.
  }
  function raiseNode(node) {
    // Keep panes below decorative/flow overlays and the existing drawers.
    const ordered=[...nodes.values(),...factoryNodes.values()].filter(n=>n!==node).sort((a,b)=>(Number(a.element.style.zIndex)||0)-(Number(b.element.style.zIndex)||0));
    ordered.push(node);ordered.forEach((n,i)=>n.element.style.zIndex=String(Math.min(190,i+1)));
  }
  function avatarBounds(node) {
    return {width:node.avatarAnchor.offsetWidth||84,height:node.avatarAnchor.offsetHeight||40,
      boardWidth:board.clientWidth,boardHeight:board.clientHeight};
  }
  function setAvatarSize(node,value,persist=false) {
    node.avatarSize=['small','medium','large'].includes(value)?value:'medium';
    node.avatarSizeKey=appearanceKey('avatar-size',node);
    node.avatarSizeSelect.value=node.avatarSize;
    if(node.avatarAnchor)node.avatarAnchor.dataset.size=node.avatarSize;
    if(persist)saveAppearance(node.avatarSizeKey,node.avatarSize);
    if(node.avatarAnchor)placeAvatar(node);
  }
  function placeAvatar(node) {
    if(!node.avatar)return;
    if(node.avatarSizeKey!==appearanceKey('avatar-size',node))setAvatarSize(node,readAppearance(appearanceKey('avatar-size',node)));
    const key=appearanceKey('avatar-position',node);
    if(node.avatarPositionKey!==key) {
      node.avatarPositionKey=key;node.avatarPosition=null;
      try {const value=JSON.parse(readAppearance(key));if(value&&Number.isFinite(value.x)&&Number.isFinite(value.y)&&value.x>=0&&value.y>=0&&value.x<=1000000&&value.y<=1000000)node.avatarPosition={x:value.x,y:value.y};} catch {}
    }
    if(skin!=='characters')node.cancelAvatarDrag?.();
    const origin=board.getBoundingClientRect(),title=node.title.getBoundingClientRect(),head=node.head.getBoundingClientRect();
    const sx=origin.width?board.offsetWidth/origin.width:1,sy=origin.height?board.offsetHeight/origin.height:1;
    const titleRange=document.createRange();titleRange.selectNodeContents(node.title);
    // The header's free strip runs from the title's text to its first button (2026-10-10: the In pill sits in it,
    // and steps aside while a character, which has its own In and Out, is shown there).
    const controls=[...node.headEnd.children].find(element=>element.offsetWidth>0)?.getBoundingClientRect();
    const freeRight=controls?controls.left-8:title.right;
    const spareHeader=(freeRight-titleRange.getBoundingClientRect().right)*sx;
    node.avatarAnchor.hidden=skin!=='characters'||!!(maximized&&maximized!==node);
    node.avatar.hidden=node.avatarAnchor.hidden;
    const b=avatarBounds(node);
    const desired=node.avatarPosition||{x:(freeRight-origin.left)*sx-b.width-4,
      y:(head.top-origin.top)*sy+Math.min((head.height*sy-b.height)/2,head.height*sy-b.height)};
    // Automatic characters stay clear of title text, buttons and terminal rows.
    // At a tight board edge the existing header ports remain available instead.
    if(!node.avatarPosition&&(spareHeader<b.width+8||desired.y<0))node.avatarAnchor.hidden=node.avatar.hidden=true;
    node.element.classList.toggle('ds-character-shown',!node.avatarAnchor.hidden);
    node.avatarAnchor.classList.toggle('ds-avatar-auto',!node.avatarPosition);
    const x=Math.max(0,Math.min(desired.x,b.boardWidth-b.width)),y=Math.max(0,Math.min(desired.y,b.boardHeight-b.height));
    Object.assign(node.avatarAnchor.style,{left:x+'px',top:y+'px'});
    node.avatar.title=(node.data.title||node.data.provider)+' character — drag anywhere; arrow keys move, Home resets';
    wires();handoffFlow?.place();
  }
  function resetAvatar(node) {
    node.cancelAvatarDrag?.();node.avatarPosition=null;
    saveAppearance(appearanceKey('avatar-position',node),'');placeAvatar(node);
  }
  function setChannelOpen(value) {
    if(!value&&!activity.hidden){channelFollow=channelHistory.scrollHeight-channelHistory.scrollTop-channelHistory.clientHeight<32;channelRestoreScroll=channelHistory.scrollTop;}
    activity.hidden=!value;connectionsButton.setAttribute('aria-expanded',String(value));
    if(value){positionChannel();if(channelFollow)channelHistory.scrollTop=channelHistory.scrollHeight;else if(channelRestoreScroll!==null)channelHistory.scrollTop=channelRestoreScroll;channelRestoreScroll=null;channelPrompt.focus();}else connectionsButton.focus();
  }
  function positionChannel() {
    const key=appearanceKey('channel-position');
    if(channelPositionKey!==key){channelPositionKey=key;channelPosition=null;channelSize=null;try{const value=JSON.parse(readAppearance(key));if(Number.isFinite(value?.x)&&Number.isFinite(value?.y))channelPosition=value;}catch{}
      try{const value=JSON.parse(readAppearance(appearanceKey('channel-size')));if(Number.isFinite(value?.w)&&Number.isFinite(value?.h))channelSize=value;}catch{}}
    const width=Math.min(channelSize?Math.max(260,channelSize.w):440,Math.max(260,page.clientWidth-16));
    const x=Math.max(8,Math.min(channelPosition?.x??page.clientWidth-width-8,page.clientWidth-width-8));
    // Measure wrapping at the requested width, including the history's padding
    // and panel border. The composer must remain inside the smallest window.
    activity.style.width=width+'px';
    const historyStyle=getComputedStyle(channelHistory),panelStyle=getComputedStyle(activity);
    const pixels=(style,name)=>parseFloat(style[name])||0;
    const historyMinimum=pixels(historyStyle,'minHeight')+pixels(historyStyle,'paddingTop')+pixels(historyStyle,'paddingBottom');
    const fixed=channelHead.offsetHeight+channelRepo.offsetHeight+channelAbout.offsetHeight+(channelEmpty.hidden?0:channelEmpty.offsetHeight)+channelComposer.offsetHeight+historyMinimum+pixels(panelStyle,'borderTopWidth')+pixels(panelStyle,'borderBottomWidth');
    const fits=connectionDetails.open?fixed/.72:fixed+connectionDetails.offsetHeight,minimum=Math.max(420,fits);
    const tall=channelSize?Math.max(fits,channelSize.h):minimum;   // a chosen height, never below what the window needs
    const y=Math.max(canvas.offsetTop+8,Math.min(channelPosition?.y??canvas.offsetTop+8,page.clientHeight-tall-8));
    const room=page.clientHeight-y-8;
    activity.style.overflowY=room<tall?'auto':'hidden';
    Object.assign(activity.style,{left:x+'px',right:'auto',top:y+'px',width:width+'px',height:Math.max(180,channelSize?Math.min(room,tall):room)+'px',maxHeight:'none'});
  }
  function moveChannel() {
    let drag=null;
    const save=()=>saveAppearance(appearanceKey('channel-position'),JSON.stringify(channelPosition));
    channelMove.addEventListener('pointerdown',event=>{if(event.button!==0)return;event.preventDefault();channelMove.focus();drag={id:event.pointerId,x:event.clientX,y:event.clientY,left:parseFloat(activity.style.left),top:parseFloat(activity.style.top),previous:channelPosition};channelMove.setPointerCapture(event.pointerId);});
    channelMove.addEventListener('pointermove',event=>{if(!drag)return;channelPosition={x:drag.left+event.clientX-drag.x,y:drag.top+event.clientY-drag.y};positionChannel();});
    channelMove.addEventListener('pointerup',event=>{if(!drag)return;drag=null;if(channelMove.hasPointerCapture(event.pointerId))channelMove.releasePointerCapture(event.pointerId);save();});
    const cancel=()=>{if(!drag)return;channelPosition=drag.previous;drag=null;positionChannel();};
    channelMove.addEventListener('pointercancel',cancel);channelMove.addEventListener('lostpointercapture',cancel);
    channelMove.addEventListener('keydown',event=>{
      if(event.key==='Escape'&&drag){event.preventDefault();event.stopPropagation();cancel();return;}
      if(event.key==='Home'){event.preventDefault();channelPosition=null;save();positionChannel();return;}
      if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;
      event.preventDefault();const step=event.shiftKey?40:10;
      channelPosition={x:parseFloat(activity.style.left)+(event.key==='ArrowLeft'?-step:event.key==='ArrowRight'?step:0),y:parseFloat(activity.style.top)+(event.key==='ArrowUp'?-step:event.key==='ArrowDown'?step:0)};positionChannel();save();
    });
    // The corner grip: its left edge and its bottom edge follow the pointer; the right edge stays where it is.
    let sizing=null;
    const box=()=>({x:parseFloat(activity.style.left),y:parseFloat(activity.style.top),w:parseFloat(activity.style.width),h:parseFloat(activity.style.height)});
    const resize=(from,w,h)=>{w=Math.max(260,Math.min(w,from.x+from.w-8));channelSize={w,h};channelPosition={x:from.x+from.w-w,y:from.y};positionChannel();};
    const keep=()=>{const now=box();channelSize={w:now.w,h:now.h};save();saveAppearance(appearanceKey('channel-size'),JSON.stringify(channelSize));};
    channelGrip.addEventListener('pointerdown',event=>{if(event.button!==0)return;event.preventDefault();channelGrip.focus();sizing={x:event.clientX,y:event.clientY,from:box(),position:channelPosition,size:channelSize};channelGrip.setPointerCapture(event.pointerId);});
    channelGrip.addEventListener('pointermove',event=>{if(sizing)resize(sizing.from,sizing.from.w-(event.clientX-sizing.x),sizing.from.h+event.clientY-sizing.y);});
    channelGrip.addEventListener('pointerup',event=>{if(!sizing)return;sizing=null;if(channelGrip.hasPointerCapture(event.pointerId))channelGrip.releasePointerCapture(event.pointerId);keep();});
    const cancelSize=()=>{if(!sizing)return;channelPosition=sizing.position;channelSize=sizing.size;sizing=null;positionChannel();};
    channelGrip.addEventListener('pointercancel',cancelSize);channelGrip.addEventListener('lostpointercapture',cancelSize);
    channelGrip.addEventListener('keydown',event=>{
      if(event.key==='Escape'&&sizing){event.preventDefault();event.stopPropagation();cancelSize();return;}
      if(event.key==='Home'){event.preventDefault();const from=box();channelSize=null;channelPosition=channelPosition&&{x:from.x+from.w-Math.min(440,Math.max(260,page.clientWidth-16)),y:from.y};positionChannel();save();saveAppearance(appearanceKey('channel-size'),'null');return;}
      if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;
      event.preventDefault();const step=event.shiftKey?40:10,from=box();
      resize(from,from.w+(event.key==='ArrowLeft'?step:event.key==='ArrowRight'?-step:0),from.h+(event.key==='ArrowDown'?step:event.key==='ArrowUp'?-step:0));keep();
    });
  }
  function channelRecipients() {
    const selected=new Set();let broadcast=false;
    for(const match of channelPrompt.value.matchAll(/@("(?:\\.|[^"\\])*"|[^\s@]+)/g)) {
      if(match.index>0&&!/[\s([{]/.test(channelPrompt.value[match.index-1]))continue;
      let label;try{label=match[1][0]==='"'?JSON.parse(match[1]):match[1];}catch{return {error:'Choose a terminal from the @ suggestions.'};}
      if(label.toLowerCase()==='everyone') {broadcast=true;for(const n of nodes.values())if(automatic(n.data)&&linked(n.data)&&n.data.state==='ready')selected.add(n.data.id);continue;}
      const picked=channelMentions.get(match[0]);
      const candidates=picked?[nodes.get(picked)].filter(Boolean):[...nodes.values()].filter(n=>receiverLabel(n.data).toLowerCase()===label.toLowerCase());
      if(candidates.length!==1)return {error:candidates.length?'That name belongs to more than one terminal. Choose an exact terminal from @ suggestions.':'Unknown terminal '+match[0]+'. Choose a terminal from @ suggestions.'};
      const node=candidates[0];
      if(!automatic(node.data)||!linked(node.data))return {error:receiverLabel(node.data)+' is a native CLI: type in its terminal. Board posts are shared only within the board’s repository.'};
      if(node.data.state!=='ready')return {error:receiverLabel(node.data)+' is not ready. Reconnect its terminal before sending.'};
      selected.add(node.data.id);
    }
    if(!selected.size)return {error:broadcast?'No ready Workflow terminals are available for @everyone.':'Mention @terminalname or @everyone to choose who receives this message.'};
    return {targets:[...selected],broadcast};
  }
  function syncChannelWorkspace(workspace) {
    if(channelWorkspace===workspace)return;
    if(channelWorkspace!==null)channelDrafts.set(channelWorkspace,{text:channelPrompt.value,mentions:[...channelMentions],attempt:channelAttempt,follow:activity.hidden?channelFollow:channelHistory.scrollHeight-channelHistory.scrollTop-channelHistory.clientHeight<32,scroll:activity.hidden?(channelRestoreScroll??channelHistory.scrollTop):channelHistory.scrollTop});
    channelWorkspace=workspace;channelRepo.textContent='Board repository: '+(workspace||'Unavailable');const draft=channelDrafts.get(workspace);
    channelPrompt.value=draft?.text||'';channelMentions.clear();for(const [token,id] of draft?.mentions||[])channelMentions.set(token,id);
    channelAttempt=draft?.attempt||null;channelFollow=draft?.follow??true;channelRestoreScroll=draft?.scroll||0;
    channelSuggestions.hidden=true;channelStatus.textContent=draft?.text?'Draft restored for this workspace.':'No @: posts to this repository’s board. @name also sends a task to that terminal.';
    channelHistory.replaceChildren();channelRows.clear();
  }
  function mentionSuggestions() {
    const tokens=new Set([...channelPrompt.value.matchAll(/@("(?:\\.|[^"\\])*"|[^\s@]+)/g)].filter(match=>match.index===0||/[\s([{]/.test(channelPrompt.value[match.index-1])).map(match=>match[0]));
    for(const token of channelMentions.keys())if(!tokens.has(token))channelMentions.delete(token);
    if(channelAttempt&&channelAttempt.prompt!==channelPrompt.value.trim())channelAttempt=null;
    const tail=channelPrompt.value.slice(0,channelPrompt.selectionStart).match(/@([^@\n]*)$/);
    channelSuggestions.replaceChildren();channelSuggestions.hidden=!tail;
    if(!tail || (tail.index>0&&!/[\s([{]/.test(channelPrompt.value[tail.index-1]))){channelSuggestions.hidden=true;return;}
    const query=tail[1].replace(/^"/,'').toLowerCase();
    const choices=[{label:'everyone',id:null,detail:'All ready Workflow terminals'},...[...nodes.values()].map(n=>({label:receiverLabel(n.data).toLowerCase()==='everyone'?receiverLabel(n.data)+' · '+n.data.id.slice(-6):receiverLabel(n.data),id:n.data.id,detail:automatic(n.data)?n.data.state:'Native CLI · reads the board',disabled:!automatic(n.data)||!linked(n.data)||n.data.state!=='ready'}))].filter(choice=>choice.label.toLowerCase().includes(query));
    if(!choices.length&&/\s/.test(query)){channelSuggestions.hidden=true;return;}
    for(const choice of choices) {
      const item=button('@'+choice.label+' · '+choice.detail,'Mention '+choice.label,()=>{
        const token='@'+(/^[\w.-]+$/.test(choice.label)?choice.label:JSON.stringify(choice.label));
        const start=channelPrompt.selectionStart-tail[0].length,end=channelPrompt.selectionStart;
        channelPrompt.setRangeText(token+' ',start,end,'end');if(choice.id)channelMentions.set(token,choice.id);
        channelSuggestions.hidden=true;channelPrompt.focus();channelStatus.textContent=choice.id?'Recipient: '+choice.label:'Broadcast to all ready Workflow terminals when you Send.';
      });
      item.disabled=!!choice.disabled;channelSuggestions.append(item);
    }
    if(!choices.length)channelSuggestions.append(el('p','No matching terminal.'));
  }
  // An @ at a word's start (an email address is not one): the same test channelRecipients makes.
  const mentions=text=>[...text.matchAll(/@("(?:\\.|[^"\\])*"|[^\s@]+)/g)].some(match=>match.index===0||/[\s([{]/.test(text[match.index-1]));
  async function sendChannel() {
    const prompt=channelPrompt.value.trim();if(!prompt){channelStatus.textContent='Write a message: no @ posts it to the board, @name also sends it to that terminal.';channelPrompt.focus();return;}
    if(!mentions(prompt)) {   // Repository-scoped board; no task is sent.
      channelSend.disabled=true;
      if(await mutate({action:'board_post',text:prompt},'Posted to the board.')) {
        if(channelPrompt.value.trim()===prompt){channelPrompt.value='';channelMentions.clear();}
        channelAttempt=null;channelSuggestions.hidden=true;channelStatus.textContent='Posted to this repository’s board. Terminals in other repositories do not receive this post.';
      } else channelStatus.textContent=feedback.textContent;
      channelSend.disabled=pending||uncertain||!channelSupported;return;
    }
    const recipients=channelAttempt?.prompt===prompt?{targets:channelAttempt.targets}:channelRecipients();if(recipients.error){channelStatus.textContent=recipients.error;return;}
    const signature=JSON.stringify([prompt,recipients.targets]);
    if(channelAttempt?.signature!==signature){const bytes=crypto.getRandomValues(new Uint8Array(16));channelAttempt={signature,prompt,targets:[...recipients.targets],id:'channel-'+Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('')};}
    channelStatus.textContent='Sending to '+recipients.targets.map(id=>nodes.has(id)?receiverLabel(nodes.get(id).data):id).join(', ')+'…';
    channelSend.disabled=true;
    if(await mutate({action:'channel_send',id:channelAttempt.id,targets:recipients.targets,prompt},'Channel message recorded. Check each receiver’s delivery state.')) {
      if(channelPrompt.value.trim()===prompt){channelPrompt.value='';channelMentions.clear();}
      channelAttempt=null;channelSuggestions.hidden=true;channelStatus.textContent='Message recorded. Delivery states appear above.';
    } else channelStatus.textContent=feedback.textContent;
    channelSend.disabled=pending||uncertain||!channelSupported;
  }
  function renderChannel() {
    const follow=activity.hidden?channelFollow:channelHistory.scrollHeight-channelHistory.scrollTop-channelHistory.clientHeight<32;
    const selected=window.getSelection(),selecting=selected&&!selected.isCollapsed&&channelHistory.contains(selected.anchorNode);
    const next=new Set();let position=channelHistory.firstChild;
    const append=(key,label,text,state,kind='')=>{
      next.add(key);let row=channelRows.get(key);
      if(!row){const element=el('article',null,'ds-channel-message'),heading=el('div',null,'ds-channel-author'),body=el('p'),status=el('span',null,'ds-channel-state');element.append(heading,body,status);row={element,heading,body,status};channelRows.set(key,row);}
      row.element.classList.toggle('ds-channel-request',kind==='request');row.element.classList.toggle('ds-channel-board',kind==='board');row.element.classList.toggle('ds-channel-direct',kind==='direct');row.element.dataset.state=state||'recorded';
      if(row.heading.textContent!==label)row.heading.textContent=label;const body=String(text||'').slice(0,4000);if(row.body.textContent!==body)row.body.textContent=body;row.body.hidden=!text;if(row.status.textContent!==(state||'recorded'))row.status.textContent=state||'recorded';
      if(row.element!==position)channelHistory.insertBefore(row.element,position);position=row.element.nextSibling;
    };
    const label=id=>nodes.has(id)?receiverLabel(nodes.get(id).data):id||'Unknown terminal';
    const author=post=>post.author==='owner'?(displayName||'You'):post.node&&nodes.has(post.node)?label(post.node):'Session '+String(post.author||'').slice(-6);
    const entries=[...(snapshot.channel||[]).map(item=>({at:item.at||0,item})),...(snapshot.board?.posts||[]).map(post=>({at:post.at||0,post}))];
    entries.sort((a,b)=>a.at-b.at);   // stable: equal times keep the server's own order
    for(const {item,post} of entries) {
      if(post){append('board:'+post.id,'Board · '+author(post)+(post.kind==='help'?' · asks for help':'')+(post.reply_to?' · reply to #'+post.reply_to:''),post.text,'#'+post.id,'board');continue;}
      const owner=item.source==='owner',direct=item.direct===true||!owner;
      const route=label(item.source)+' → '+(item.targets||[]).map(id=>label(id)).join(', ');
      append(item.id+':request',direct?'Direct · '+route:'You → '+(item.targets||[]).map(id=>'@'+label(id)).join(', '),item.text,item.state,direct?'direct':'request');
      for(const receipt of item.receipts||[])append(item.id+':'+receipt.id,(direct?'Direct · ':'')+label(receipt.target),receipt.error||receipt.result||(receipt.state==='prepared'?'Prepared handoff. Review it in the receiver’s Tools.':''),receipt.state+(receipt.result_truncated?' · response shortened':''),direct?'direct':'');
      if(item.trimmed)append(item.id+':trimmed','History note','This entry was shortened for display. Review the terminal for the complete record.','shortened');
    }
    if(snapshot.board?.error)append('board:error','Board · unavailable',snapshot.board.error,'error','board');
    for(const [key,row] of channelRows)if(!next.has(key)){row.element.remove();channelRows.delete(key);}
    channelEmpty.textContent=channelSupported?'No messages yet. Post to the board, or @mention a terminal.':'Board messaging is unavailable. Refresh after updating Dream; terminal handoffs remain available.';
    channelEmpty.hidden=next.size>0;
    channelFollow=follow;
    if(!activity.hidden){if(follow&&!selecting)channelHistory.scrollTop=channelHistory.scrollHeight;else if(channelRestoreScroll!==null)channelHistory.scrollTop=channelRestoreScroll;channelRestoreScroll=null;}
    channelSend.disabled=pending||uncertain||!channelSupported;
  }
  function revealAvatar(node) {
    setSkin('characters',true);
    node.avatarPosition={x:node.layout.x+20,y:node.layout.y+45};
    saveAppearance(appearanceKey('avatar-position',node),JSON.stringify(node.avatarPosition));
    placeAvatar(node);node.avatar.scrollIntoView({block:'nearest',inline:'nearest'});node.avatar.focus();
  }
  async function renameTerminal(node) {
    const title=node.nameInput.value.trim();
    if(!title || title.length>100){node.nameStatus.textContent='Enter a terminal name with 1–100 characters.';node.nameInput.focus();return;}
    if(node.nameSaving)return;
    node.nameSaving=true;node.nameSave.disabled=true;node.nameStatus.textContent='Saving terminal name…';
    const saved=await mutate({action:'rename',node:node.data.id,title},'Terminal name saved.');
    node.nameSaving=false;node.nameSave.disabled=pending||uncertain;
    node.nameStatus.textContent=saved?'Terminal name saved.':feedback.textContent;
    if(saved && node.nameInput.value.trim()===title){node.nameDirty=false;node.nameInput.value=node.data.title;}
  }
  function updateTerminalName(node,item) {
    const previous=node.data.title||node.data.provider,next=item.title||item.provider;
    if(previous!==next) {
      node.element.setAttribute('aria-label',next);
      const templates=['Move {}; use arrow keys','Sign in to {}','Collapse {} to header','Expand {} terminal','Expand {} terminal; new output','Close {}','Maximize {}','Restore {}','Session details for {}','Link to {}','Link from {}','Terminal {}','Follow latest output in {}','Reconnect {}','Restart {}','Prompt {}','Send to {}','Copy draft for {}','Agents in {}','Resize {}; use arrow keys','Move {} character; arrow keys move, Home resets','Link to {} character','Link from {} character','Recorded activity for {}','Display for {}','Terminal tools for {}','Handoff receiver for {}','Send selected text from {}','Prepared handoffs for {}','Files in {}','File explorer for {}','Voice controls in {}','Character for {}','Character size for {}','Reset character position for {}','Place character for {}','Model in {}','Effort in {}','Permissions in {}','Remote control in {}','Changes in {}'];
      const labels=new Map(templates.map(template=>[template.replace('{}',previous),template.replace('{}',next)]));
      for(const container of [node.element,node.avatarAnchor,node.sessionDrawer?.element].filter(Boolean)) {
        for(const control of [container,...container.querySelectorAll('[aria-label],[title]')]) {
          for(const attribute of ['aria-label','title']) {
            const value=control.getAttribute(attribute);
            if(labels.has(value))control.setAttribute(attribute,labels.get(value));
          }
        }
      }
      const label=node.sessionDrawer?.element.querySelector('.ds-session-title');if(label)label.textContent=next;
    }
    if(!node.nameDirty)node.nameInput.value=next;
  }
  function movableAvatar(node) {
    const handle=node.avatar;let gesture=null;
    const persist=()=>saveAppearance(appearanceKey('avatar-position',node),JSON.stringify(node.avatarPosition));
    const cancel=()=>{if(!gesture)return;const old=gesture;gesture=null;node.avatarPosition=old.position;if(handle.hasPointerCapture(old.pointer))handle.releasePointerCapture(old.pointer);handle.classList.remove('ds-avatar-dragging');placeAvatar(node);};
    node.cancelAvatarDrag=cancel;
    handle.addEventListener('pointerdown',event=>{
      if(event.button!==0)return;event.preventDefault();event.stopPropagation();handle.focus();
      gesture={pointer:event.pointerId,...worldPoint(event),
        left:parseFloat(node.avatarAnchor.style.left)||0,top:parseFloat(node.avatarAnchor.style.top)||0,position:node.avatarPosition?{...node.avatarPosition}:null};
      handle.setPointerCapture(event.pointerId);handle.classList.add('ds-avatar-dragging');
    });
    handle.addEventListener('pointermove',event=>{
      if(!gesture||gesture.pointer!==event.pointerId)return;
      const b=avatarBounds(node);
      node.avatarPosition={x:Math.max(0,Math.min(b.boardWidth-b.width,gesture.left+worldPoint(event).x-gesture.x)),
        y:Math.max(0,Math.min(b.boardHeight-b.height,gesture.top+worldPoint(event).y-gesture.y))};placeAvatar(node);
    });
    handle.addEventListener('pointerup',event=>{
      if(!gesture||gesture.pointer!==event.pointerId)return;gesture=null;handle.classList.remove('ds-avatar-dragging');
      if(handle.hasPointerCapture(event.pointerId))handle.releasePointerCapture(event.pointerId);
      if(node.avatarPosition)persist();
    });
    handle.addEventListener('pointercancel',cancel);handle.addEventListener('lostpointercapture',cancel);
    handle.addEventListener('keydown',event=>{
      if(event.key==='Escape'&&gesture){event.preventDefault();event.stopPropagation();cancel();return;}
      if(event.key==='Home'){event.preventDefault();event.stopPropagation();resetAvatar(node);return;}
      if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;
      event.preventDefault();event.stopPropagation();const step=event.shiftKey?40:10,b=avatarBounds(node);
      node.avatarPosition={x:Math.max(0,Math.min(b.boardWidth-b.width,(parseFloat(node.avatarAnchor.style.left)||0)+(event.key==='ArrowLeft'?-step:event.key==='ArrowRight'?step:0))),
        y:Math.max(0,Math.min(b.boardHeight-b.height,(parseFloat(node.avatarAnchor.style.top)||0)+(event.key==='ArrowUp'?-step:event.key==='ArrowDown'?step:0)))};
      placeAvatar(node);persist();
    });
  }
  function setDisplayName(value,persist=false) {
    displayName=(typeof value==='string'?value.trim().slice(0,60).trim():'')||'You';
    for(const node of nodes.values()) {
      if(node.displayNameInput)node.displayNameInput.value=displayName;
      node.activityView?.setUserLabel(displayName);
    }
    workspaceName.value=displayName;   // DREAM-645: the settings field shows the label as it is used, not as it was typed
    if(persist)saveAppearance(appearanceKey('display-name'),displayName);
  }
  function setTextLayout(value,persist=false) {
    textLayout=['conversation','activity'].includes(value)?value:'terminal';
    for(const node of nodes.values()) updateTextLayout(node);
    if(persist)saveAppearance(appearanceKey('text-layout'),textLayout);
  }
  function updateTextLayout(node) {
    if(!node.content)return;
    const display=native(node.data)?'terminal':(node.display||'terminal');
    const structured=display!=='terminal', showActivity=!native(node.data)&&(structured || !!node.activityOpen);
    const hasEvents=showActivity && node.activityHasContent===true;
    // Capture scrollback before DOM sizing changes can move xterm's viewport.
    if(node.terminal && !native(node.data) && !node.followOutput && node.historyRow==null) node.historyRow=node.terminal.buffer.active.viewportY;
    node.element.dataset.textLayout=display;
    node.activityToggle.textContent=node.activityOpen?'Hide activity':'Activity';
    node.activityToggle.hidden=true; node.activityToggle.setAttribute('aria-expanded',String(showActivity));
    node.terminalToggle.hidden=!hasEvents;
    const terminalVisible=!hasEvents || node.activityAvailable!==true || node.terminalOpen!==false;
    node.terminalHost.hidden=!terminalVisible;
    node.terminalToggle.textContent=terminalVisible?'Hide terminal':'Show terminal';
    node.terminalToggle.disabled=node.activityAvailable!==true;
    node.terminalToggle.setAttribute('aria-expanded',String(terminalVisible));
    node.content.classList.toggle('ds-with-events',hasEvents);
    node.content.classList.toggle('ds-events-empty',showActivity && !hasEvents);
    node.content.classList.toggle('ds-events-unavailable',node.activityAvailable===false);
    node.activityView?.setLayout(display);
    node.activityView?.setVisible(showActivity && live() && !node.collapsed);
    node.activityView?.setActive(((!node.collapsed && showActivity) || !!node.sessionOpen) && live());
    if(node.activityFallback)node.activityFallback.hidden=!showActivity||native(node.data);
    if(node.element.isConnected)layout(node,node.layout);
    else fit(node);
  }
  function setCharacter(node, choice, persist = false) {
    const selected = characters.includes(choice) ? choice : defaultCharacter[node.data.provider] || 'rabbit';
    node.character = selected; node.characterSelect.value = selected; node.element.dataset.character = selected;
    node.appearanceKey = appearanceKey('avatar',node);
    node.avatarFallback.hidden = true; node.avatarImage.hidden = false;
    node.avatarImage.alt = selected[0].toUpperCase() + selected.slice(1) + ' character';
    node.avatarImage.src = '/assets/avatars/' + selected + '.png';
    if (persist) saveAppearance(appearanceKey('avatar',node),selected);
  }
  const live = () => root.dataset.dreamView === 'deepsleep';
  handoffFlow=window.DreamHandoffFlow?.create({board,viewport,isVisible:()=>live()&&!maximized,getNodes:()=>nodes,anchor:(node,out)=>cordEnd(node,out),path:(a,b)=>cordPath(a,b)});
  function message(text, bad = false) { feedback.textContent = text; feedback.dataset.error = String(bad); }
  let layoutReloads = 0;
  async function api(payload) {
    const controller = new AbortController(); const timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch('/api/deepsleep', {method: payload ? 'POST' : 'GET', headers: {'X-Dream-Token': TOKEN, ...(payload ? {'Content-Type':'application/json'} : {})}, cache: 'no-store', signal: controller.signal, ...(payload ? {body:JSON.stringify(payload)} : {})});
      const body = await response.json();
      if (response.status === 409 && Array.isArray(body.layout?.nodes)) {
        layoutReloads++;
        reconcile(body.layout);
      }
      if (!response.ok || body.ok === false) { const error = new Error(typeof body.error === 'string' ? body.error : 'The workspace request was refused.'); error.known = true; throw error; }
      return body.result || body;
    } catch (error) { if (error.name === 'AbortError') throw new Error('The request timed out. Use Workspace → Sync workspace to check its result before trying again.'); throw error; }
    finally { clearTimeout(timer); }
  }
  function busy(value) { pending = value; const locked = value || tiling; tileButton.disabled = locked || uncertain || nodes.size < 2; add.disabled = locked || uncertain || !provider.value; groupRun.disabled = locked || uncertain; for (const n of nodes.values()) { n.close.disabled = locked || uncertain; if(n.nameSave)n.nameSave.disabled=locked||uncertain||!!n.nameSaving; } channelSend.disabled=locked||uncertain||!channelSupported;factoryBusy();updateGroup();createTerminal.disabled=locked||uncertain||!!folderRequest||!provider.value;browseRepo.disabled=locked||!!folderRequest;for(const field of [terminalRepo,savedRepos,terminalName,provider,model])field.disabled=locked;terminalEffort.disabled=locked||profile.value!=='native';profile.disabled=locked||provider.value==='machx'; }
  async function mutate(payload, success, strict=false) {
    if (pending || uncertain) { message(uncertain ? 'Use Workspace → Sync workspace to check the previous request before making another change.' : 'Wait for the current workspace change to finish.', true); return false; }
    busy(true); epoch++;
    try { const data = await api(payload); if (Array.isArray(data.nodes)) reconcile(data); else { const refreshed = await refresh(); if (refreshed !== true) { if(strict)uncertain=true;message('Change accepted, but the board could not refresh. Use Workspace → Sync workspace to see its result.', true); return !strict; } } if (success) message(success); return true; }
    catch (error) { if (!error.known) uncertain = true; message(error.message || 'Workspace request failed. Use Workspace → Sync workspace to check the current state.', true); return false; }
    finally { busy(false); }
  }
  async function refresh() {
    if (reading) { readAgain = true; return; }
    reading = true; const readEpoch = epoch; refreshButton.disabled = true;
    try { const data = await api(); if (!Array.isArray(data.nodes) || !Array.isArray(data.links)) throw new Error('The workspace returned an unreadable state.'); if (readEpoch === epoch) { reconcile(data); uncertain = false; busy(pending); } return true; }
    catch (error) { handoffFlow?.reset();channelStatus.textContent='Channel could not refresh. Displayed messages may be stale. Use Workspace → Sync workspace to retry.';message(error.message || 'The workspace could not load. Use Workspace → Sync workspace to try again.', true); return false; }
    finally { reading = false; refreshButton.disabled = false; if (readAgain) { readAgain = false; refresh(); } }
  }
  function receiverLabel(data) {
    const title=data.title||data.provider||data.id;
    const peers=[...nodes.values()].map(node=>node.data).filter(item=>(item.title||item.provider||item.id)===title);
    if(peers.length<2)return title;
    let length=6;
    while(peers.some(item=>item.id!==data.id&&item.id.slice(-length)===data.id.slice(-length)))length+=4;
    return title+' · '+data.id.slice(-length);
  }
  function replaceOptions(control, values, selectedValue) {
    const selected = control.multiple ? new Set([...control.selectedOptions].map(o => o.value)) : null;
    control.replaceChildren();
    for (const [value,label] of values) { const option = el('option', label); option.value = value; if (selected) option.selected = selected.has(value); control.append(option); }
    if (!selected && values.some(([v]) => v === selectedValue)) control.value = selectedValue;
  }
  let terminalCatalog;
  function models() {
    if(!terminalCatalog)terminalCatalog=window.DreamModelCatalog.bind({model,effort:terminalEffort,provider:()=>provider.value,transport:()=>profile.value==='native'?'native':'shared',host:terminalFields,scope:()=>snapshot.workspace||''});
    effortField.hidden=profile.value!=='native';terminalEffort.disabled=model.disabled||effortField.hidden;
    if(effortField.hidden)terminalEffort.value='';
    terminalConnection.textContent=[provider.selectedOptions[0]?.textContent||'Choose provider',profile.selectedOptions[0]?.textContent||'Choose experience'].join(' · ');
    terminalCatalog.sync();
  }
  function profiles(reset = false) { const local = provider.value === 'machx'; profile.disabled = local; if (reset || local) profile.value = local ? 'dream' : 'native'; }
  // DREAM-621: a model id belongs to its provider. Kept across a provider change, the last provider's model sat in
  // the new provider's list as "unverified / not in catalog" and Create refused until it was cleared by hand.
  provider.onchange = () => { profiles(true);model.value='';terminalEffort.value='';models(); };
  profile.addEventListener('change',()=>models());
  function repoChoices(projects = []) {
    const current = snapshot.default_workspace || snapshot.workspace || '';
    const choices = [['', 'Choose a saved folder…']];
    const seen = new Set();
    if (current) { choices.push([current, 'Current Chat repository · ' + current]); seen.add(current); }
    for (const project of projects) {
      if (project.archived || typeof project.workspace !== 'string' || !project.workspace || seen.has(project.workspace)) continue;
      seen.add(project.workspace); choices.push([project.workspace, (project.name || 'Project') + ' · ' + project.workspace]);
    }
    replaceOptions(savedRepos, choices, terminalRepo.value);
    savedFoldersEmpty.hidden=!repoProjectsLoaded||choices.length>1;
  }
  async function openTerminalDialog() {
    if (pending || uncertain) return;
    if (!terminalDraft) { terminalRepo.value = snapshot.default_workspace || snapshot.workspace || ''; terminalStatus.textContent = ''; }
    terminalRepo.setCustomValidity(''); repoProjects=[];repoProjectsLoaded=false;repoChoices();
    terminalDialog.showModal(); terminalRepo.focus();
    const request = ++repoRequest;
    repoStatus.textContent = 'Loading saved repositories…';
    // Refresh the new-session default after a main Chat project switch. Never
    // overwrite edits made while this read is pending, or a failed launch draft.
    refresh().then(() => {
      if (request !== repoRequest || !terminalDialog.open || terminalDraft) return;
      terminalRepo.value = snapshot.default_workspace || snapshot.workspace || '';
      repoChoices(repoProjects);
    });
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch('/api/projects', {headers:{'X-Dream-Token':TOKEN},cache:'no-store',signal:controller.signal});
      const data = await response.json();
      if (!response.ok || !Array.isArray(data.projects)) throw Error('Saved repositories are unavailable.');
      if (request !== repoRequest || !terminalDialog.open) return;
      repoProjects=data.projects;repoProjectsLoaded=true;repoChoices(repoProjects);
      repoStatus.textContent = '';
    } catch {
      if (request === repoRequest && terminalDialog.open) repoStatus.textContent = 'Saved repositories could not load. You can still enter an existing folder.';
    } finally { clearTimeout(timer); }
  }
  function finishFolderRequest() {
    folderRequest=null; browseRepo.disabled=pending||tiling;
    createTerminal.disabled=pending||tiling||uncertain||!provider.value;
  }
  terminalDialog.addEventListener('close',finishFolderRequest);
  function browseRepository() {
    if (folderRequest || pending || uncertain) return;
    const bridge=window.webkit?.messageHandlers?.dreamChooseTerminalFolder;
    if (!bridge?.postMessage) {
      repoStatus.textContent='Folder browsing is available in Dream desktop. You can also choose a saved repository or enter a folder path.';
      return;
    }
    terminalDraft=true;
    folderRequest={request_id:[...crypto.getRandomValues(new Uint32Array(4))].map(n=>n.toString(16)).join('-'),folder:terminalRepo.value};
    browseRepo.disabled=true;createTerminal.disabled=true;
    repoStatus.textContent='Choose a folder in the folder browser.';
    const payload={...folderRequest,folder:terminalRepo.value.length<=4096&&!terminalRepo.value.includes('\0')?terminalRepo.value:''};
    if (JSON.stringify(payload).length>8192) payload.folder='';
    try { bridge.postMessage(JSON.stringify(payload)); }
    catch { finishFolderRequest();repoStatus.textContent='The folder browser could not open. Try again or enter a folder path.'; }
  }
  window.addEventListener('dream:terminal-folder-picked',event=>{
    const result=event.detail,request=folderRequest;
    if (!request || result?.request_id!==request.request_id) return;
    finishFolderRequest();
    if (!terminalDialog.open || terminalRepo.value!==request.folder) return;
    if (typeof result.error==='string') {repoStatus.textContent='The folder browser could not open. Try again or enter a folder path.';return;}
    if (typeof result.folder!=='string' || !result.folder.startsWith('/') || result.folder.includes('\0')) {
      repoStatus.textContent='Folder selection cancelled.';return;
    }
    terminalRepo.value=result.folder;
    terminalRepo.dispatchEvent(new Event('input',{bubbles:true}));
    repoStatus.textContent='Folder selected. Create terminal to start a session here.';
    terminalRepo.focus();
  });
  async function createNode() {
    if(terminalCatalog&&!terminalCatalog.valid())return;
    if (pending || uncertain || folderRequest) return;
    if (!terminalRepo.value.trim()) {
      terminalRepo.setCustomValidity('Choose a repository folder.'); terminalRepo.reportValidity();
      terminalStatus.textContent = 'Choose a repository folder before creating a terminal.'; return;
    }
    // A trailing space can be part of the real folder name; validate, never trim.
    const workspace = terminalRepo.value;
    terminalDraft = true;
    const title = terminalName.value.trim();createTerminal.disabled=true;terminalStatus.textContent='Opening terminal…';
    if (await mutate({action:'create',provider:provider.value,model:model.value,profile:profile.value,workspace,...(profile.value==='native'&&terminalEffort.value&&{initial_effort:terminalEffort.value}),...(title && {title})}, 'Terminal created. Use Sign in if the provider asks for authentication.')) {
      if (terminalName.value.trim() === title) terminalName.value = '';
      terminalDraft = false; terminalDialog.close();terminalStatus.textContent='';
      const last = [...nodes.values()].at(-1); last?.element.scrollIntoView({block:'nearest', inline:'nearest'}); last?.terminal?.focus();
    }else terminalStatus.textContent=feedback.textContent+(uncertain?' Close this dialog and use Workspace → Sync workspace to check whether the terminal opened before trying again.':'');
    createTerminal.disabled=pending||uncertain;
  }
  async function runGroup() {
    if(!updateGroup())return;
    const chosen = [...targets.selectedOptions].map(o => o.value), prompt = groupPrompt.value.trim();
    if (!chosen.length || !synthesis.value || !prompt) { groupStatus.textContent='Choose participants, a separate collector, and a task.'; return; }
    if (chosen.includes(synthesis.value)) { groupStatus.textContent='Choose a separate terminal to collect the results.'; return; }
    if (await mutate({action:'group',targets:chosen,synthesis_target:synthesis.value,prompt}, 'Group task sent. Delivery activity shows each handoff.')) { if (groupPrompt.value.trim() === prompt) groupPrompt.value = ''; groupPanel.close();setChannelOpen(true); }else groupStatus.textContent=feedback.textContent;
  }
  function updateGroup() {
    const eligible=[...nodes.values()].map(n=>n.data).filter(n=>automatic(n)&&linked(n));
    const selected=new Set([...targets.selectedOptions].map(o=>o.value));
    const signature=eligible.map(n=>n.id+':'+receiverLabel(n)+':'+n.state).join('|');
    if(participantList.dataset.signature!==signature){participantList.dataset.signature=signature;participantList.replaceChildren();
      for(const item of eligible){const checkbox=el('input');checkbox.type='checkbox';checkbox.value=item.id;checkbox.checked=selected.has(item.id);checkbox.onchange=()=>{const option=[...targets.options].find(o=>o.value===item.id);if(option)option.selected=checkbox.checked;updateGroup();};const label=el('label');label.append(checkbox,el('span',receiverLabel(item)+(item.state==='ready'?'':' · '+(item.state||'unavailable'))));participantList.append(label);}}
    for(const check of participantList.querySelectorAll('input')){check.checked=selected.has(check.value);check.disabled=pending||uncertain||!workflowReady(nodes.get(check.value))&&!check.checked||check.value===synthesis.value&&!check.checked;}
    for(const option of synthesis.options)option.disabled=!!option.value&&!workflowReady(nodes.get(option.value));
    const unavailable=[...selected,synthesis.value].filter(id=>id&&!workflowReady(nodes.get(id)));
    const missing=[...selected].filter(id=>!snapshot.links.some(link=>link.source===id&&link.target===synthesis.value));
    const repositories=new Set([...selected,synthesis.value].filter(Boolean).map(id=>nodes.get(id)?.data.workspace||snapshot.workspace));
    const reason=eligible.length<2?'Add at least two Dream workflow terminals: participants plus a separate terminal to collect results. Native CLI terminals cannot run group tasks.':!selected.size?'Select one or more participants.':!synthesis.value?'Choose a separate terminal to collect results.':selected.has(synthesis.value)?'The collector must be different from the participants.':repositories.size>1?'Group tasks must stay within one repository. Choose participants and a collector from the same repository.':unavailable.length?'Not ready: '+unavailable.map(id=>nodes.get(id)?.data.title||id).join(', ')+'. Reconnect or restart those terminals before running the group.':missing.length?'Connect Out on each participant to In on the collector first. Missing: '+missing.map(id=>nodes.get(id)?.data.title||id).join(', ')+'.':!groupPrompt.value.trim()?'Describe the shared task.':'';
    groupStatus.textContent=reason||'Ready. Run group sends this task to the selected terminals.';groupRun.disabled=pending||uncertain||!!reason;return !groupRun.disabled;
  }
  const historyLine = (node,fallback=0) => node.historyMarker ? (node.historyMarker.isDisposed?0:node.historyMarker.line) : (node.historyRow??fallback);
  function captureHistory(node) {
    const buffer=node.terminal.buffer.active;
    node.historyRow=buffer.viewportY;
    node.historyMarker?.dispose();node.historyMarker=null;
    if(buffer.type==='normal')node.historyMarker=node.terminal.registerMarker(buffer.viewportY-buffer.baseY-buffer.cursorY);
  }
  function fit(node) {
    if (!node.fit || !live() || !node.element.isConnected) return;
    if(node.fitPending || node.writing>0){node.fitWanted=true;return;}
    if(node.fitFrame)return;
    node.fitFrame = requestAnimationFrame(() => {
      node.fitFrame = null;
      if (!live() || node.collapsed || !node.element.isConnected || !node.terminalHost.clientWidth || !node.terminalHost.clientHeight) return;
      if(node.writing>0){node.fitWanted=true;return;}
      node.fitWanted=false;node.fitting = true;
      const terminal=node.terminal, buffer=terminal.buffer.active;
      const historyRow=node.historyRow ?? buffer.viewportY;
      // xterm can shift the cursor below its tracked line when wrapping rows
      // below a prompt. Preserve that physical line before Dream redraws it.
      const marker=!native(node.data) && buffer.type==='normal' ? terminal.registerMarker(0) : null;
      const cursorX=buffer.cursorX;
      const finish=()=>{
        try {
          if(node.followOutput)terminal.scrollToBottom();
          else if(!native(node.data)) {
            terminal.scrollToLine(historyLine(node,historyRow));
            requestAnimationFrame(()=>{if(node.element.isConnected&&!node.followOutput){node.fitting=true;terminal.scrollToLine(historyLine(node,historyRow));node.fitting=false;}});
          }
          const size=`${terminal.cols}:${terminal.rows}`;
          if(node.socket?.readyState===WebSocket.OPEN&&node.transport==='ready'&&node.lastSize!==size) {
            node.socket.send(JSON.stringify({type:'resize',cols:terminal.cols,rows:terminal.rows}));node.lastSize=size;
          }
        } finally {marker?.dispose();node.fitPending=false;node.fitting=false;const queued=node.fitOutput||[];node.fitOutput=[];for(const item of queued)output(node,item.text,item.segment);if(node.fitWanted)fit(node);}
      };
      const resize=()=>{
        try {
          node.fit.fit();
          const row=marker && !marker.isDisposed ? marker.line-terminal.buffer.active.baseY : -1;
          if(row>=0 && row<terminal.rows && row!==terminal.buffer.active.cursorY) {
            node.fitPending=true;
            terminal.write(`\x1b[${row+1};${Math.min(cursorX,terminal.cols-1)+1}H`,finish);
          } else finish();
        } catch(error) {marker?.dispose();node.fitPending=false;node.fitting=false;throw error;}
      };
      const proposed=node.fit.proposeDimensions();
      const changing=proposed && (proposed.cols!==terminal.cols || proposed.rows!==terminal.rows);
      const promptRow=node.promptMarker && !node.promptMarker.isDisposed && buffer.type==='normal' ? node.promptMarker.line-buffer.baseY : -1;
      if(changing && inputReady(node) && promptRow>=0 && promptRow<=buffer.cursorY && promptRow<terminal.rows) {
        // Dream reports only the active, unsent prompt region. Remove its
        // transient paint before reflow; PTY resize redraws the retained draft.
        node.fitPending=true;
        terminal.write(`\x1b[${promptRow+1};1H\x1b[J\x1b[${buffer.cursorY+1};${cursorX+1}H`,resize);
      } else resize();

    });
  }
  function output(node, text, segment=null) {
    // Until structured approval state exists, any new PTY output must remain
    // visible: it may contain an interactive permission prompt.
    if(text && node.collapsed && !node.collapsedUnread){node.collapsedUnread=true;node.collapsedNotice.hidden=false;node.collapseButton.setAttribute('aria-label','Expand '+(node.data.title||node.data.provider)+' terminal; new output');node.collapseButton.title='New output received. Expand to review input and approval requests.';}
    if(text && !node.collapsed && node.terminalHost.hidden){node.terminalOpen=true;updateTextLayout(node);node.note.textContent='Terminal reopened for new output. Review input and approval requests here.';}
    if (native(node.data)) { writeTerminalSegment(node,text,segment); return; }
    if(node.fitPending){(node.fitOutput ||= []).push({text,segment});return;}
    node.writing++;
    writeTerminalSegment(node,text,segment,() => {
      node.writing--;
      if (!node.element.isConnected) return;
      if (node.followOutput) node.terminal.scrollToBottom();
      else if(node.historyRow!=null&&!node.scrollIntent&&!node.pointerScrolling)node.terminal.scrollToLine(historyLine(node));
      node.latest.hidden = node.followOutput;
      if(!node.writing&&node.fitWanted)fit(node);
    });
  }
  function followOutput(node) {
    node.followOutput=true;node.writing=0;
    const atBottom=()=>node.terminal.buffer.active.viewportY>=node.terminal.buffer.active.baseY;
    const capture=()=>{node.followOutput=atBottom()&&!node.terminal.hasSelection();if(node.followOutput){node.historyRow=null;node.historyMarker?.dispose();node.historyMarker=null;}else captureHistory(node);node.latest.hidden=node.followOutput;};
    let settleTimer=null;
    const settle=()=>{clearTimeout(settleTimer);settleTimer=setTimeout(()=>{if(!node.element.isConnected)return;if(!node.pointerScrolling){if(node.writing||node.fitting){settle();return;}capture();node.scrollIntent=false;}},250);};
    node.terminal.onScroll(()=>{
      if(node.fitting || node.writing)return;
      if(node.scrollIntent || node.pointerScrolling){capture();settle();}
    });
    const scrollIntent=()=>{node.followOutput=false;captureHistory(node);node.scrollIntent=true;node.latest.hidden=false;settle();};
    node.terminalHost.addEventListener('wheel',scrollIntent,{passive:true,capture:true});
    node.terminalHost.addEventListener('touchmove',scrollIntent,{passive:true,capture:true});
    node.terminalHost.addEventListener('pointerdown',event=>{
      const viewport=event.target.closest('.xterm-viewport');
      const gutter=viewport && event.clientX>=viewport.getBoundingClientRect().left+viewport.clientLeft+viewport.clientWidth;
      if(gutter || event.target.closest('.scrollbar')){node.pointerScrolling=true;scrollIntent();}
    },{capture:true});
    // xterm clears selection during resize; that is not a new reading position.
    const selection=node.terminal.onSelectionChange(()=>{if(node.fitting||node.fitPending)return;if(node.terminal.hasSelection()){node.followOutput=false;captureHistory(node);node.latest.hidden=false;}else capture();});
    const pointerFinish=()=>{if(!node.pointerScrolling)return;node.pointerScrolling=false;settle();};
    window.addEventListener('pointerup',pointerFinish);window.addEventListener('pointercancel',pointerFinish);
    node.terminalHost.addEventListener('keydown',event=>{if(event.shiftKey&&['PageUp','PageDown','Home','End'].includes(event.key))scrollIntent();},{capture:true});
    node.disposeScrollTracking=()=>{selection.dispose();clearTimeout(settleTimer);node.historyMarker?.dispose();window.removeEventListener('pointerup',pointerFinish);window.removeEventListener('pointercancel',pointerFinish);};
  }
  const blockedInputNote = 'Terminal is not ready; input was not sent. Reconnect or restart the process.';
  const ownsTerminal = node => !node.disposed && nodes.get(node.data.id) === node && node.element.isConnected;
  const transportReady = node => ownsTerminal(node) && !node.closing && !node.restarting && node.socket?.readyState === WebSocket.OPEN && node.transport === 'ready' && ['starting','ready'].includes(node.processState);
  const inputReady = node => transportReady(node) && !node.snapshotRestore && !node.snapshotPending;
  const reconnectDelays = [1000, 2000, 4000];
  function clearReconnect(node) {
    clearTimeout(node.retryTimer); node.retryTimer = null;
    clearTimeout(node.stableTimer); node.stableTimer = null;
    clearTimeout(node.connectTimer); node.connectTimer = null;
  }
  function detachTerminal(node) {
    clearReconnect(node);
    const socket=node.socket; node.socket=null; socket?.close();
  }
  function reconnectTerminal(node) {
    if(!ownsTerminal(node) || node.closing || node.restarting)return;
    node.retryAttempts=0; node.disconnectReason=''; clearReconnect(node); connect(node);
  }
  // Stable output segment IDs let the server deduplicate parser replies, even
  // when an attachment or its response is lost. Owner keystrokes are separate.
  function writeTerminalSegment(node,text,segment,done=()=>{}) {
    node.terminal.write('',()=>{node.activeSegment=segment;node.parserReply=null;});
    node.terminal.write(text,()=>{
      if(node.activeSegment===segment)node.activeSegment=null;
      node.parserReply=null;done();
    });
  }
  function installTerminalReplyHooks(node) {
    // Public parser hooks run just before xterm's built-in synchronous handlers.
    // Returning false preserves its protocol implementation. The microtask fence
    // ends before owner keyboard/paste/focus events, including long live writes.
    const mark=()=>{
      const segment=node.activeSegment;
      if(segment){const reply={segment};node.parserReply=reply;queueMicrotask(()=>{if(node.parserReply===reply)node.parserReply=null;});}
      return false;
    };
    const parser=node.terminal.parser;
    node.replyHooks=[
      ...[{final:'n'},{prefix:'?',final:'n'},{final:'c'},{prefix:'>',final:'c'},
        {final:'t'},{intermediates:'$',final:'p'},{prefix:'?',intermediates:'$',final:'p'},
        {prefix:'?',final:'h'}].map(id=>parser.registerCsiHandler(id,mark)),
      ...[4,10,11,12].map(id=>parser.registerOscHandler(id,mark)),
      parser.registerDcsHandler({intermediates:'$',final:'q'},mark)
    ];
  }
  const validSequence=value=>Number.isSafeInteger(value) && value>=0;
  function restoreTerminalOutput(node,data,reattach,socket) {
    const segmented=Array.isArray(data.segments);
    const restore={socket,reattach,segmented,focused:node.snapshotFocus || node.terminalHost.contains(document.activeElement)};
    node.snapshotPending=false;node.snapshotFocus=false;clearTimeout(node.connectTimer);node.connectTimer=null;
    node.snapshotRestore=restore;node.terminalHost.inert=true;
    node.writing=(node.writing||0)+1;updateConnection(node);
    const finish=()=>{
      node.writing=Math.max(0,node.writing-1);
      if(node.snapshotRestore!==restore)return;
      node.snapshotRestore=null;node.activeSnapshot=null;node.terminalHost.inert=!!node.snapshotPending;
      if(!ownsTerminal(node))return;
      if(restore.focused && document.activeElement===document.body){node.restoringFocus=true;try{node.terminal.focus();}finally{node.restoringFocus=false;}}
      updateConnection(node);fit(node);
    };
    if(segmented) {
      // A discarded ANSI prefix can change parsing across several segments.
      // Withhold replies from all truncated history; only new live output is
      // authoritative. Complete snapshots still answer new offline queries.
      if(data.truncated===true)node.note.textContent='Earlier terminal output was discarded; responses from restored history were withheld. New output remains interactive.';
      if(!data.segments.length){writeTerminalSegment(node,'',null,finish);return;}
      data.segments.forEach((item,index)=>writeTerminalSegment(node,item.data,
        {socket,generation:data.launch_generation,sequence:item.sequence,ordinal:0,suppress:data.truncated===true},
        index===data.segments.length-1?finish:()=>{}));
    } else {
      // Older servers have no stable reply identities; retain their existing
      // first-attachment behavior without waiting for unsupported metadata.
      node.terminal.write('',()=>{if(node.snapshotRestore===restore)node.activeSnapshot=restore;});
      node.terminal.write(data.data,finish);
    }
  }
  function connect(node) {
    if(!ownsTerminal(node) || node.closing || node.restarting || !node.terminal)return;
    if(node.socket && [WebSocket.OPEN,WebSocket.CONNECTING].includes(node.socket.readyState))return;
    clearReconnect(node);
    node.processState=null; node.transport='connecting'; node.lastSize=null; updateConnection(node);
    const socket=new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws/deepsleep/${encodeURIComponent(node.data.id)}`);
    node.socket=socket;
    const current=()=>ownsTerminal(node) && node.socket===socket && !node.closing && !node.restarting;
    let authenticated=false,firstOutput=true;
    const generation=node.data.launch_generation;
    const reattaching=node.attached && node.attachedGeneration===generation;
    node.connectTimer=setTimeout(()=>{
      if(!current() || authenticated)return;
      node.disconnectReason='Connection did not finish. Reconnect to try again.';
      socket.close(4000,'Connection did not finish');
    },15000);
    socket.onopen=()=>{if(!current())return;socket.send(JSON.stringify({token:TOKEN}));node.transport='authorizing';updateConnection(node);};
    socket.onmessage=event=>{
      if(!current())return;
      let data;try{data=JSON.parse(event.data);}catch{node.note.textContent='Unreadable terminal event.';return;}
      if(data.type==='state' && typeof data.state==='string') {
        if(!authenticated) {
          authenticated=true;node.attached=true;node.attachedGeneration=generation;clearTimeout(node.connectTimer);node.connectTimer=null;
          // Each authenticated connection begins with state, then a full retained
          // output snapshot. Queue RIS with xterm writes: reset before replay,
          // never append the same history or submit the retained prompt again.
          node.promptMarker?.dispose();node.promptMarker=null;
          node.historyMarker?.dispose();node.historyMarker=null;node.historyRow=null;
          node.followOutput=true;node.latest.hidden=true;node.fitOutput=[];
          node.terminal.write('\x1bc');
          node.disconnectReason='';
          if(data.snapshot_pending===true) {
            node.snapshotPending=true;node.snapshotFocus=node.terminalHost.contains(document.activeElement);node.terminalHost.inert=true;
            node.connectTimer=setTimeout(()=>{if(current() && node.snapshotPending){node.disconnectReason='Retained output did not arrive. Reconnect to try again.';socket.close(4000,'Output restore did not finish');}},15000);
          }
          node.stableTimer=setTimeout(()=>{if(current() && node.transport==='ready')node.retryAttempts=0;},15000);
        }
        node.transport='ready';node.processState=data.state;node.data.state=data.state;updateConnection(node);fit(node);
      } else if(data.type==='output' && typeof data.data==='string' && authenticated) {
        if(data.snapshot===true || firstOutput) {
          const reattach=typeof data.reattach==='boolean'?data.reattach:!!reattaching;
          if(Array.isArray(data.segments) && (!validSequence(data.launch_generation) || !data.segments.every(item=>item && validSequence(item.sequence) && typeof item.data==='string'))){
            node.note.textContent='Terminal output identity is invalid. Reconnect after checking the server.';socket.close(4000,'Invalid output identity');return;
          }
          restoreTerminalOutput(node,data,reattach,socket);
          if(Number.isInteger(data.launch_generation))node.attachedGeneration=data.launch_generation;
        } else {
          if(data.sequence!==undefined && (!validSequence(data.sequence) || !validSequence(data.launch_generation))){node.note.textContent='Terminal output identity is invalid.';socket.close(4000,'Invalid output identity');return;}
          output(node,data.data,data.sequence===undefined?null:{socket,generation:data.launch_generation,sequence:data.sequence,ordinal:0,suppress:false});
        }
        firstOutput=false;
      }
      else if(data.type==='error')node.note.textContent=typeof data.message==='string'?data.message:'Terminal connection error.';
    };
    socket.onerror=()=>{if(current())node.disconnectReason='Terminal connection failed. Reconnect to the same session.';};
    socket.onclose=event=>{
      if(!current())return;
      clearReconnect(node);node.transport='disconnected';node.snapshotPending=false;if(!node.snapshotRestore)node.terminalHost.inert=false;
      const denied=[4401,4403].includes(event.code);
      if(denied)node.disconnectReason='Terminal access was rejected. Check Dream access, then Reconnect. Automatic retries are off.';
      else if(event.code===4410)node.disconnectReason='Terminal process changed. Reconnect to inspect the new conversation; input is not replayed.';
      else if(event.code===4404)node.disconnectReason='This terminal is no longer available. Sync the workspace.';
      const transient=[1006,1011,1012,1013].includes(event.code);
      const stopped=['failed','exited'].includes(node.processState);
      const attempts=node.retryAttempts||0;
      if(transient && !stopped && attempts<reconnectDelays.length) {
        node.retryAttempts=attempts+1;
        node.disconnectReason=`Connection lost. Reconnecting (${attempts+1}/${reconnectDelays.length})… You can Reconnect now.`;
        node.retryTimer=setTimeout(()=>{node.retryTimer=null;if(current())connect(node);},reconnectDelays[attempts]);
      } else if(transient && !stopped)node.disconnectReason='Automatic reconnect stopped after three attempts. Use Reconnect to try again.';
      else if(!node.disconnectReason)node.disconnectReason='Connection closed. Reconnect to the same session.';
      updateConnection(node);
    };
  }
  function reviewRestart(node,opener=node.restart) {
    if(!ownsTerminal(node) || node.restarting)return;
    if(node.restartDialog?.open){node.restartDialog.focus();return;}
    const knownStopped=node.transport==='ready' && ['failed','exited'].includes(node.processState);
    const generation=node.data.launch_generation;
    const replacement=!knownStopped;
    const dialog=node.restartDialog=makeDialog('Restart terminal','ds-restart-dialog',()=>opener);
    dialog.append(el('p','Restart starts a new terminal and a new conversation in this repository. It does not replay your prompt or automatically resume the old conversation.'),
      el('p',replacement?'The process may still be running. Restart will stop it, including any active work. Reconnect only restores the connection to the same process.':'The terminal process has ended. Reconnect cannot start it again.'),
      el('p',node.data.workspace||'Repository unavailable','ds-restart-repo'));
    if(!native(node.data))dialog.append(el('p','If Dream is still accepting commands but its provider disconnected, use /reconnect in that terminal to recover the provider first.'));
    const note=el('p','','ds-dialog-status');note.setAttribute('role','status');
    const start=button('Restart terminal','Confirm restart terminal',async()=>{
      if(!ownsTerminal(node)){note.textContent='This terminal has closed.';start.disabled=true;return;}
      if(pending || uncertain){note.textContent=uncertain?'Sync the workspace to check the previous change before restarting.':'Wait for the current workspace change to finish.';return;}
      start.disabled=true;cancel.textContent='Close';cancel.setAttribute('aria-label','Close');
      note.textContent='Restart requested. Closing this dialog will not cancel it.';
      node.restarting=true;detachTerminal(node);node.transport='disconnected';node.disconnectReason='Restart requested. Waiting for the process to restart; input is not replayed.';updateConnection(node);
      const payload={action:'restart',node:node.data.id,...(replacement?{replace:true,expected_generation:generation}:{})};
      const ok=await mutate(payload,'New terminal started. Previous input was not replayed.',true);
      node.restarting=false;
      if(!ownsTerminal(node))return;
      if(ok){dialog.close();reconnectTerminal(node);}
      else{note.textContent=feedback.textContent;node.disconnectReason='Restart was not confirmed. Reconnect to inspect the current terminal; no input is replayed.';start.disabled=true;updateConnection(node);}
    });
    if(replacement && (!Number.isInteger(generation) || generation<0)){
      note.textContent='Restart needs the current terminal identity. Sync the workspace or update Dream before replacing this process.';start.disabled=true;
    }
    const cancel=button('Cancel','Cancel',()=>dialog.close());
    const actions=el('div',null,'ds-dialog-actions');actions.append(cancel,start);
    dialog.append(note,actions);dialog.addEventListener('close',()=>{dialog.remove();if(node.restartDialog===dialog)node.restartDialog=null;});
    page.append(dialog);dialog.showModal();actions.firstChild.focus();
  }
  function updateConnection(node) {
    const state = node.data.state || 'unknown', stopped = ['failed','exited'].includes(state);
    if(stopped){node.promptMarker?.dispose();node.promptMarker=null;}
    node.state.textContent = node.transport==='disconnected' ? 'Disconnected' : native(node.data) && state === 'ready' ? 'Running' : state;
    node.state.title = node.transport==='disconnected' ? `Current process state is unconfirmed. Last reported: ${state}.` : 'Process state. Account access is checked separately.';
    node.element.dataset.state = state;
    const transport = node.snapshotPending || node.snapshotRestore ? 'Restoring output…' : {connecting:'Connecting…',authorizing:'Checking access…',ready:'Transport ready',disconnected:'Disconnected'}[node.transport] || 'Not connected';
    node.connection.textContent = stopped ? `Process ${state} · ${transport.toLowerCase()}` : transport;
    node.connection.title = 'Terminal transport only; not provider sign-in status.';
    node.status.hidden = !native(node.data) && node.transport === 'ready' && !stopped && !node.snapshotPending && !node.snapshotRestore;
    node.reconnect.disabled = ['connecting','authorizing','ready'].includes(node.transport);
    node.reconnect.hidden = node.transport === 'ready';
    const problem=node.transport==='disconnected' || stopped || !!node.disconnectReason;
    node.recovery.hidden=!problem;
    node.recoveryText.textContent=stopped && node.transport==='ready'
      ? `Process ${state}. Restart terminal starts a new conversation; previous input is not replayed.`
      : (node.disconnectReason || 'Disconnected. Reconnect restores the same session; input is not replayed.');
    const actions=problem?node.recoveryActions:node.status;
    if(node.reconnect.parentElement!==actions)actions.append(node.reconnect,node.restart);
    node.restart.hidden=!problem;
    node.restart.disabled=!!node.restarting;node.restartControl.disabled=!!node.restarting;
    if(node.restarting)node.reconnect.disabled=true;
    if(node.collapsed && problem){node.collapsedNotice.hidden=false;node.collapsedNotice.textContent='Needs connection';}
    else if(!node.collapsedUnread){node.collapsedNotice.hidden=true;node.collapsedNotice.textContent='New output';}
    updateGroup();factoryBusy();for(const step of factoryNodes.values())updateRunner(step);
    if (inputReady(node) && node.inputBlockedNote) {
      if (node.note.textContent === blockedInputNote) node.note.textContent = '';
      node.inputBlockedNote = false;
    }
  }
  function setTools(node, open) {
    node.element.classList.toggle('ds-compact', !open);
    node.drawer.hidden = !open;
    node.toolsButton.setAttribute('aria-expanded', String(open));
    node.toolsButton.textContent = open ? 'Controls ▴' : 'Controls ▾';
    if (!open) abortDictation(node);
    layout(node, node.layout);
  }
  function setCollapsed(node,value) {
    if(pending || uncertain || tiling || node.gestureActive || !!node.collapsed===value)return;
    if(value && node.maximized)maximize(node);
    if(!value && node.collapsedUnread)node.terminalOpen=true;
    node.collapsed=value;node.element.classList.toggle('ds-collapsed',value);
    node.collapsedUnread=false;node.collapsedNotice.hidden=true;
    node.collapseButton.textContent=value?'▾':'▴';
    node.collapseButton.setAttribute('aria-expanded',String(!value));
    node.collapseButton.setAttribute('aria-label',(value?'Expand ':'Collapse ')+(node.data.title||node.data.provider)+(value?' terminal':' to header'));
    node.collapseButton.title=node.collapseButton.getAttribute('aria-label');
    if(value)abortDictation(node);
    updateTextLayout(node);node.collapseButton.focus();
  }
  function maximize(node) {
    if (tiling || pending || uncertain) return;
    if(node.collapsed)setCollapsed(node,false);
    if (maximized && maximized !== node) maximize(maximized);
    if (maximized === node) {
      maximized = null; node.maximized = false; page.classList.remove('ds-has-maximized'); node.element.classList.remove('ds-maximized');
      layout(node, node.restoreLayout); setZoom(node.restoreCamera.zoom,undefined,undefined,false);viewport.scrollTo(node.restoreCamera.x,node.restoreCamera.y); node.maximizeButton.textContent = '⛶'; node.maximizeButton.setAttribute('aria-label', 'Maximize ' + node.data.title);
    } else {
      node.restoreCamera={zoom,x:viewport.scrollLeft,y:viewport.scrollTop};setZoom(1,undefined,undefined,false);node.restoreLayout = {...node.layout}; node.maximized = true; maximized = node;
      page.classList.add('ds-has-maximized'); node.element.classList.add('ds-maximized');
      node.maximizeButton.textContent = '⤢'; node.maximizeButton.setAttribute('aria-label', 'Restore ' + node.data.title);
      viewport.scrollTo(0,0); layout(node,{x:6,y:6,width:viewport.clientWidth-12,height:viewport.clientHeight-12});
    }
    node.maximizeButton.title = node.maximizeButton.getAttribute('aria-label'); node.terminal?.focus();
  }
  async function tileNodes() {
    if (tiling || pending || uncertain || nodes.size < 2) return;
    if (maximized) maximize(maximized);
    const list = [...nodes.values()];
    if (list.some(node => node.editing)) { message('Finish moving the current terminal before tiling.', true); return; }
    tiling = true; busy(false); activity.hidden = true; groupPanel.close();
    const gap = 6, columns = Math.min(list.length, Math.max(1, Math.min(3, Math.floor((viewport.clientWidth/zoom-gap)/366))));
    const rows = Math.ceil(list.length / columns);
    const width = Math.floor((viewport.clientWidth/zoom-gap*(columns+1))/columns), height = Math.floor((viewport.clientHeight/zoom-gap*(rows+1))/rows);
    for (const node of list) { node.editing = true; setTools(node,false); }
    let completed=0, rowY=gap, rowHeight=0;
    try {
      for (let i=0; i<list.length; i++) {
        const node=list[i];
        if(i>0&&i%columns===0){rowY+=rowHeight+gap;rowHeight=0;}
        layout(node,{x:gap+(i%columns)*(width+gap),y:rowY,width,height:Math.max(300,height)});
        rowHeight=Math.max(rowHeight,node.layout.height);
        if (!await mutate({action:'layout',node:node.data.id,...node.layout})) break;
        completed++;
      }
      if (completed===list.length) message('Terminals tiled. Drag or resize any pane to adjust it.');
    } finally {
      for (const node of list) { node.editing=false; const saved=snapshot.nodes.find(item=>item.id===node.data.id); if(saved)layout(node,saved.layout); }
      tiling=false; busy(false); viewport.scrollTo(0,0);
    }
  }
  function layout(node, values) {
    if(node.factory){node.layout={x:Math.max(0,values?.x||0),y:Math.max(0,values?.y||0),width:Math.max(240,values?.width||280),height:Math.max(180,values?.height||190)};Object.assign(node.element.style,{left:node.layout.x+'px',top:node.layout.y+'px',width:node.layout.width+'px',height:node.layout.height+'px'});dimensions();wires();return;}
    const fallback = {x:40,y:40,width:600,height:470};
    const numbers = {};
    for (const key of ['x','y','width','height']) numbers[key] = Number.isFinite(values?.[key]) ? values[key] : fallback[key];
    numbers.x = Math.max(0, numbers.x); numbers.y = Math.max(0, numbers.y); numbers.width = Math.max(340, numbers.width); numbers.height = Math.max(300, numbers.height);
    // Keep the controls reachable when narrow cards wrap their footer rows.
    node.element.style.width = numbers.width + 'px';
    const controlsHeight = [...node.element.children].filter(child => !child.classList.contains('ds-content') && !child.classList.contains('ds-resize') && !child.classList.contains('ds-avatar-slot')).reduce((sum, child) => sum + child.offsetHeight, 0);
    const statusHeight=node.content?.querySelector('.ds-event-panel:not([hidden]) .ds-event-status')?.offsetHeight||0;
    const contentMinimum=node.content?.classList.contains('ds-with-events') ? Math.max(260,190+statusHeight+(node.terminalToggle.hidden?0:node.terminalToggle.offsetHeight)) : Math.max(82,78+statusHeight);
    if(!node.collapsed)numbers.height = Math.max(numbers.height, Math.ceil(controlsHeight + contentMinimum));
    node.layout = numbers;
    const shownWidth=node.collapsed?Math.min(numbers.width,Math.max(340,Math.min(420,viewport.clientWidth/zoom-12))):numbers.width;
    Object.assign(node.element.style, {left:numbers.x+'px',top:numbers.y+'px',width:shownWidth+'px',height:(node.collapsed?44:numbers.height)+'px'});
    node.placeExplorer?.();dimensions(); wires(); fit(node); node.sessionDrawer?.place();
  }
  function dimensions() {
    positionChannel();let w=Math.max(viewport.clientWidth/zoom,cameraFloor.width),h=Math.max(viewport.clientHeight/zoom,cameraFloor.height);
    for(const n of maximized?[maximized]:[...nodes.values(),...factoryNodes.values()]){w=Math.max(w,n.layout.x+n.element.offsetWidth+6);h=Math.max(h,n.layout.y+n.element.offsetHeight+6);}
    if(!maximized&&(nodes.size||factoryNodes.size)){w+=240/zoom;h+=160/zoom;}
    board.style.width=w+'px';board.style.height=h+'px';surface.style.width=Math.ceil(w*zoom)+'px';surface.style.height=Math.ceil(h*zoom)+'px';
    for(const node of nodes.values())placeAvatar(node);handoffFlow?.place();
  }
  async function saveLayout(node, previous) {
    node.queuedLayout = {desired:{...node.layout},previous,revision:node.gestureRevision??snapshot.factory_revision};
    node.editing = true;
    if(node.savingLayout)return;
    node.savingLayout=true;
    try {
      while(node.queuedLayout){
        while(pending&&!uncertain)await new Promise(resolve=>setTimeout(resolve,20));
        const beforeReload=layoutReloads;
        const queued=node.queuedLayout;node.queuedLayout=null;
        const ok=await mutate(node.factory?{action:'factory_update',node:node.data.id,layout:queued.desired,revision:queued.revision}:{action:'layout',node:node.data.id,...queued.desired});
        if(!ok){node.queuedLayout=null;if(!node.gestureActive){const saved=!node.factory&&beforeReload!==layoutReloads&&snapshot.nodes.find(n=>n.id===node.data.id);layout(node,saved?.layout||queued.previous);}break;}
        if(!node.queuedLayout&&!node.gestureActive){const saved=(node.factory?snapshot.factory_nodes:snapshot.nodes).find(n=>n.id===node.data.id);if(saved?.layout)layout(node,saved.layout);}
      }
    } finally {node.editing=!!node.gestureActive;node.savingLayout=false;}
  }
  function movable(node, handle, resize) {
    let gesture=null;
    const interactive=event=>!resize&&event.target.closest('button,input,textarea,select,a,[contenteditable]')&&!event.target.closest('.ds-move');
    const cancel=()=>{if(!gesture)return;const old=gesture;gesture=null;node.gestureActive=false;node.editing=!!node.savingLayout;layout(node,old.initial);if(handle.hasPointerCapture(old.pointer))handle.releasePointerCapture(old.pointer);};
    const previousCancel=node.cancelMove;node.cancelMove=()=>{previousCancel?.();cancel();};
    handle.addEventListener('pointerdown',event=>{
      if(event.button!==0||interactive(event)||uncertain||tiling||node.maximized)return;
      event.preventDefault();raiseNode(node);node.editing=true;node.gestureActive=true;node.gestureRevision=snapshot.factory_revision;
      gesture={...worldPoint(event),initial:{...node.layout},pointer:event.pointerId};handle.setPointerCapture(event.pointerId);
    });
    handle.addEventListener('pointermove',event=>{
      if(!gesture||event.pointerId!==gesture.pointer)return;
      const point=worldPoint(event),dx=point.x-gesture.x,dy=point.y-gesture.y;
      layout(node,{...gesture.initial,...(resize?{width:gesture.initial.width+dx,height:gesture.initial.height+dy}:{x:gesture.initial.x+dx,y:gesture.initial.y+dy})});
    });
    handle.addEventListener('pointerup',event=>{
      if(!gesture||event.pointerId!==gesture.pointer)return;const old=gesture.initial;gesture=null;node.gestureActive=false;
      if(handle.hasPointerCapture(event.pointerId))handle.releasePointerCapture(event.pointerId);
      if(JSON.stringify(old)!==JSON.stringify(node.layout))saveLayout(node,old);else node.editing=!!node.savingLayout;
    });
    handle.addEventListener('pointercancel',cancel);handle.addEventListener('lostpointercapture',cancel);
    handle.addEventListener('keydown',event=>{
      if(event.key==='Escape'&&gesture){event.preventDefault();event.stopPropagation();cancel();return;}
      if(interactive(event)||!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key)||uncertain||tiling||node.maximized)return;
      event.preventDefault();event.stopPropagation();const old={...node.layout},step=event.shiftKey?40:10;
      const dx=event.key==='ArrowLeft'?-step:event.key==='ArrowRight'?step:0,dy=event.key==='ArrowUp'?-step:event.key==='ArrowDown'?step:0;
      layout(node,{...old,...(resize?{width:old.width+dx,height:old.height+dy}:{x:old.x+dx,y:old.y+dy})});saveLayout(node,old);
    });
  }
  const native = data => data.profile === 'native';
  const linked = data => !!data && data.capabilities?.linked !== false;
  const automatic = data => !!data && !native(data) && data.capabilities?.automatic !== false;
  function abortDictation(node) { if (node.recognition) { try { node.recognition.abort(); } catch { /* Already stopped. */ } } }
  // The terminal's own prompt is the one place to type (the owner, 2026-10-10: no draft box). A shortcut, a file path
  // or dictation goes there as a paste would, and nothing is submitted.
  function stage(node, text) {
    if (!node.terminal || !inputReady(node)) { node.note.textContent = `The terminal is not connected yet; type ${text} in it when it is. Nothing was sent.`; return; }
    node.terminal.paste(text); node.terminal.focus();
    node.note.textContent = 'Added to the terminal’s prompt. Nothing has been sent.';
  }
  async function prepareCommand(node, command) {
    if (native(node.data)) { stage(node, command); return; }
    try {
      if (!navigator.clipboard?.writeText) throw Error('clipboard unavailable');
      await navigator.clipboard.writeText(command);
      node.note.textContent = `${command} copied · paste in the terminal.`;
    } catch {
      node.note.textContent = `Type ${command} in the terminal.`;
    }
    node.terminal?.focus();
  }
  function fileReference(node, result) {
    const workspace = node.data.workspace || snapshot.workspace;
    if (!workspace || result.workspace !== workspace || typeof result.path !== 'string'
        || result.path.startsWith('/') || result.path.split('/').some(p => p === '..' || p === '.')) {
      throw Error('The file does not belong to this terminal’s launch workspace. Sync workspace and try again.');
    }
    return JSON.stringify(workspace.replace(/\/$/, '') + '/' + result.path);
  }
  const TERMINAL_BUTTONS = [[/\[S\] Send/g,'s'],[/\[E\] Edit/g,'e'],[/\[ Optimizer: (?:on|off) \]/g,'\x0f'],[/\[ Skip next: (?:on|off) \]/g,'\x1d']];
  async function tileControl(node, action) {
    const response = await fetch('/api/deepsleep/control', {method:'POST', headers:{'Content-Type':'application/json','X-Dream-Token':TOKEN},
      body:JSON.stringify({node:node.data.id, action})});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(data.error || 'The terminal did not answer.');
    return data.result;
  }
  function showMode(node, state) {
    const label = state?.labels?.[state?.mode];
    node.modeChip.textContent = label || 'Mode unavailable';
    if (label) node.modeChip.dataset.mode = state.mode; else delete node.modeChip.dataset.mode;
  }
  async function cycleMode(node) {
    node.modeChip.disabled = true;
    try { showMode(node, await tileControl(node, 'permission_mode')); node.modeReadAt = Date.now(); }
    catch (error) { node.note.textContent = error.message; }
    finally { node.modeChip.disabled = false; }
  }
  function showTile(node, state) {
    showMode(node, state);
    const on = state?.read_twice === true;
    node.readTwiceChip.setAttribute('aria-pressed', String(on)); node.readTwiceChip.classList.toggle('on', on);
    node.ctxInfo.textContent = typeof state?.context === 'string' ? state.context : '';
  }
  // Shift+Tab in the terminal changes the mode too, and its context grows: read the row again at most every
  // 15 seconds while the board refreshes, in one call (tile_status).
  async function readMode(node) {
    if (!node.modeChip || node.modeReading || node.data.state !== 'ready' || Date.now() - (node.modeReadAt || 0) < 15000) return;
    node.modeReading = true;
    try { showTile(node, await tileControl(node, 'tile_status')); } catch { showTile(node, null); }
    finally { node.modeReading = false; node.modeReadAt = Date.now(); }
  }
  async function toggleReadTwice(node) {
    node.readTwiceChip.disabled = true;
    try {
      const on = (await tileControl(node, 'read_twice'))?.read_twice === true;
      node.readTwiceChip.setAttribute('aria-pressed', String(on)); node.readTwiceChip.classList.toggle('on', on);
      node.note.textContent = on ? 'Read ×2 on: what you type in this terminal is read twice.' : 'Read ×2 off.';
    } catch (error) { node.note.textContent = error.message; }
    finally { node.readTwiceChip.disabled = false; }
  }
  async function handoff(node) {
    node.handoffButton.disabled = true;
    try { await tileControl(node, 'fresh_start'); node.note.textContent = 'Handoff done: this terminal now goes on from a short summary.'; }
    catch (error) { node.note.textContent = error.message; }
    finally { node.handoffButton.disabled = false; }
  }
  // Presets: the Chat tab's own route (/api/presets); each tells the other through the dream:presets event.
  let presetState = null, presetLoad = null;
  async function presetCall(body) {
    const response = await fetch('/api/presets', body ? {method:'POST', headers:{'Content-Type':'application/json','X-Dream-Token':TOKEN}, body:JSON.stringify(body)}
                                                : {headers:{'X-Dream-Token':TOKEN}, cache:'no-store'});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(data.error || 'Presets are unavailable.');
    return data;
  }
  function loadPresets() {
    presetLoad ||= presetCall().then(data => { presetState = data; }, error => { presetState = {error: error.message, presets: []}; })
      .finally(() => { presetLoad = null; drawPreset(workspacePreset); });
    return presetLoad;
  }
  function drawPreset(node) {
    if (!node.presetSelect) return;
    if (!presetState) { loadPresets(); return; }
    const list = Array.isArray(presetState.presets) ? presetState.presets : [];
    replaceOptions(node.presetSelect, list.map(p => [p.name, p.name]), presetState.active);
    const cost = list.find(p => p.name === node.presetSelect.value)?.cost;
    node.presetCost.textContent = presetState.error || (cost ? `${cost.skills} skills · ${cost.tools} tools · ~${(cost.tokens / 1000).toFixed(1)}K tokens` : '');
    node.presetCost.title = node.presetSelect.title = node.presetCost.textContent;
    node.presetSelect.disabled = !list.length;
  }
  async function usePreset(node) {
    try {
      await presetCall({op:'use', preset:node.presetSelect.value, sha256:presetState?.sha256});
      node.note.textContent = `Skill preset ${node.presetSelect.value} applies to new sessions.`;
      window.dispatchEvent(new CustomEvent('dream:presets', {detail:'deepsleep'}));
    } catch (error) { node.note.textContent = error.message; }
    presetState = null; loadPresets();
  }
  window.addEventListener('dream:presets', event => { if (event.detail !== 'deepsleep') { presetState = null; loadPresets(); } });
  function footer(node) {
    const tools = el('div', null, 'ds-footer-tools');
    const drawer = node.drawer = el('div', null, 'ds-tools-drawer');
    const repoBar = el('div', null, 'ds-repo-bar');
    const toggle = node.toolsButton = button('Controls ▾', 'Terminal tools for ' + (node.data.title || node.data.provider), () => setTools(node, node.drawer.hidden));
    toggle.setAttribute('aria-expanded', 'false');
    const repo = el('div', null, 'ds-repo');
    const workspace = node.data.workspace || snapshot.workspace || '';
    repo.setAttribute('aria-label', 'Session repository'); repo.textContent = '⌁ ' + (workspace.split('/').filter(Boolean).at(-1) || 'Repository'); repo.title = 'Session repository: ' + (workspace || 'Unavailable') + '\nFixed at launch; this is not the terminal’s live working directory.';
    node.repo = repo;
    const section=(title)=>{const group=el('section',null,'ds-control-section');group.append(el('h3',title));return group;};
    const commandSection=section('Commands'),fileSection=section('Files and attachments'),sessionSection=section('Session settings');
    const actions = el('div', null, 'ds-inline-controls ds-footer-actions');
    const fileActions=el('div',null,'ds-inline-controls');
    node.commandButtons = [];
    for (const [key, label] of [['model','Model'], ['effort','Effort'], ['permissions','Permissions'], ['remote','Remote control'], ...(!native(node.data) ? [['changes','Changes']] : [])]) {
      const shortcut = button(label, `${label} in ${node.data.title || node.data.provider}`, () => {
        const command = node.data.capabilities?.commands?.[key];
        if (command) prepareCommand(node, command);
      });
      shortcut.dataset.command = key;
      node.commandButtons.push(shortcut); actions.append(shortcut);
    }
    const filePicker = el('input'); filePicker.type = 'file'; filePicker.multiple = true; filePicker.hidden = true;
    const attach = button('＋', 'Reference attached files in the prompt', () => filePicker.click());
    attach.title = 'Attach up to 8 files, 25 MiB each. Their paths go into the terminal’s prompt.';
    filePicker.onchange = async () => {
      const files = [...filePicker.files]; filePicker.value = '';
      if (files.length > 8) { node.note.textContent = 'Choose at most 8 files at a time. Nothing was uploaded.'; return; }
      if (files.some(file => file.size > 25 * 1024 * 1024)) { node.note.textContent = 'Each file must be 25 MiB or smaller. Nothing was uploaded.'; return; }
      attach.disabled = true;
      try {
        for (const file of files) {
          node.note.textContent = `Attaching ${file.name}…`;
          const response = await fetch('/api/deepsleep/upload?node=' + encodeURIComponent(node.data.id) + '&name=' + encodeURIComponent(file.name), {method:'POST', headers:{'Content-Type':'application/octet-stream','X-Dream-Token':TOKEN}, body:file});
          const result = await response.json();
          if (!response.ok || typeof result.path !== 'string') throw Error(result.error || 'Upload failed. Nothing was added.');
          stage(node, fileReference(node, result));
          node.note.textContent = 'File reference added. Provider attachment and image handling depend on the native CLI.';
        }
      } catch (error) { node.note.textContent = error.message || 'Upload failed. Nothing was added.'; }
      finally { attach.disabled = false; }
    };
    const explorer = node.fileExplorer = el('section', null, 'ds-file-explorer'); explorer.hidden = true; explorer.setAttribute('aria-label', 'Files in ' + (node.data.title || node.data.provider));
    explorer.id='ds-files-'+node.data.id;
    const explorerBody = el('div', null, 'ds-file-list');
    explorerBody.setAttribute('aria-live','polite');
    const explorerPath = el('span', 'Workspace', 'ds-file-path');
    const fileButton = button('Files', 'File explorer for ' + (node.data.title || node.data.provider), () => setExplorer(explorer.hidden));
    fileButton.setAttribute('aria-expanded', 'false');fileButton.setAttribute('aria-controls',explorer.id);
    let fileEpoch = 0, filePath = '', fileLoaded = false, fileWidth = Number(readAppearance(appearanceKey('files-width',node))) || 280;
    function setExplorer(open) {
      explorer.hidden=!open;fileButton.setAttribute('aria-expanded',String(open));
      node.content.classList.toggle('ds-files-open',open);
      if(open){setTools(node,false);node.placeExplorer();if(!fileLoaded)browse(filePath);explorerClose.focus();}
      else fileButton.focus();
      fit(node);
    }
    node.placeExplorer=()=>{
      if(!node.content)return;
      const width=node.content.clientWidth;if(!width)return;
      const overlay=width<700,max=Math.max(180,overlay?width-24:width-260),shown=Math.max(180,Math.min(fileWidth,max));
      node.content.classList.toggle('ds-files-overlay',overlay);node.content.style.setProperty('--ds-files-width',shown+'px');
      fileResize.setAttribute('aria-valuemax',String(Math.floor(max)));fileResize.setAttribute('aria-valuenow',String(Math.round(shown)));
      explorerExpand.textContent=node.maximized?'Restore terminal':'Expand terminal';
    };
    async function browse(path) {
      filePath=path;
      const requestEpoch = ++fileEpoch;
      explorerBody.replaceChildren(el('p', 'Loading files…'));
      try {
        const response = await fetch('/api/deepsleep/files', {method:'POST',headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/json'},body:JSON.stringify({node:node.data.id,path})});
        const data = await response.json();
        if (!response.ok || !Array.isArray(data.entries)) throw Error(data.error || 'Files could not load.');
        if (requestEpoch !== fileEpoch) return;
        fileLoaded=true;
        explorerPath.textContent = data.path || 'Workspace';
        explorerBody.replaceChildren();
        if (data.path) explorerBody.append(button('↑ Workspace', 'Return to workspace root', () => browse('')));
        for (const entry of data.entries) {
          const item = button((entry.directory ? '▸ ' : '') + entry.name, (entry.directory ? 'Open folder ' : 'Add file ') + entry.name, () => {
            if (entry.directory) browse(entry.path);
            else { try { stage(node, fileReference(node, {workspace:data.workspace,path:entry.path})); node.note.textContent='File reference added to this terminal’s prompt. Nothing was sent.'; } catch(error) { node.note.textContent = error.message; } }
          });
          explorerBody.append(item);
        }
        if (!data.entries.length) explorerBody.append(el('p', 'This folder is empty.'));
        if (data.truncated) explorerBody.append(el('p', 'This listing is limited. Open a subfolder to browse further.'));
      } catch(error) {
        if (requestEpoch !== fileEpoch) return;
        explorerBody.replaceChildren(el('p', error.message || 'Files could not load.'), button('Retry', 'Retry loading files', () => browse(path)));
      }
    }
    const explorerClose=button('×','Close file explorer',()=>setExplorer(false));
    const explorerExpand=button('Expand terminal','Expand or restore terminal for files',()=>{maximize(node);explorerExpand.focus();});
    const explorerHead = el('div', null, 'ds-file-head'); explorerHead.append(el('strong','Files'),explorerClose);
    const explorerRepo=el('p',workspace||'Repository unavailable','ds-file-repo');explorerRepo.title='Session repository: '+workspace;
    const explorerActions=el('div',null,'ds-file-actions');explorerActions.append(explorerExpand,button('Refresh','Refresh session files',()=>browse(filePath)));
    const fileResize=el('div',null,'ds-file-resize');fileResize.tabIndex=0;fileResize.setAttribute('role','separator');fileResize.setAttribute('aria-label','Resize file explorer');fileResize.setAttribute('aria-orientation','vertical');fileResize.setAttribute('aria-valuemin','180');fileResize.setAttribute('aria-controls',explorer.id);
    const resizeFiles=value=>{fileWidth=Math.max(180,Math.min(value,Number(fileResize.getAttribute('aria-valuemax'))||600));node.placeExplorer();saveAppearance(appearanceKey('files-width',node),String(fileWidth));fit(node);};
    let fileDrag=null;
    fileResize.addEventListener('pointerdown',event=>{if(event.button!==0)return;event.preventDefault();event.stopPropagation();fileResize.focus();fileDrag={x:event.clientX,width:Number(fileResize.getAttribute('aria-valuenow'))};fileResize.setPointerCapture(event.pointerId);});
    fileResize.addEventListener('pointermove',event=>{if(fileDrag)resizeFiles(fileDrag.width+(event.clientX-fileDrag.x)/zoom);});
    fileResize.addEventListener('pointerup',event=>{fileDrag=null;if(fileResize.hasPointerCapture(event.pointerId))fileResize.releasePointerCapture(event.pointerId);});
    fileResize.addEventListener('pointercancel',()=>{fileDrag=null;});fileResize.addEventListener('lostpointercapture',()=>{fileDrag=null;});
    fileResize.addEventListener('keydown',event=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();event.stopPropagation();resizeFiles(event.key==='Home'?180:event.key==='End'?Number(fileResize.getAttribute('aria-valuemax')):Number(fileResize.getAttribute('aria-valuenow'))+(event.key==='ArrowRight'?1:-1)*(event.shiftKey?50:20));});
    explorer.append(explorerHead,explorerRepo,explorerActions,explorerPath,explorerBody,fileResize);
    explorer.addEventListener('keydown', event => { if (event.key === 'Escape') { event.preventDefault();event.stopPropagation();setExplorer(false); } });
    const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
    const mic = button('Mic', node.data.capabilities?.commands?.voice ? 'Voice controls in ' + (node.data.title || node.data.provider) : 'Dictate into the prompt', () => {
      if (node.data.capabilities?.commands?.voice) { prepareCommand(node, node.data.capabilities.commands.voice); return; }
      if (!Speech) return;
      if (node.recognition) { node.recognition.stop(); return; }
      const recognition = new Speech(); node.recognition = recognition; recognition.interimResults = false;
      mic.setAttribute('aria-pressed','true'); mic.textContent = 'Stop mic';
      node.note.textContent = 'Listening through your browser’s speech service. Words go into the terminal’s prompt; nothing is sent.';
      recognition.onresult = event => { for (let i = event.resultIndex; i < event.results.length; i++) if (event.results[i].isFinal) stage(node, event.results[i][0].transcript); };
      recognition.onerror = event => { node.note.textContent = 'Dictation unavailable: ' + (event.error || 'microphone error') + '.'; };
      recognition.onend = () => { node.recognition = null; mic.textContent = 'Mic'; mic.setAttribute('aria-pressed','false'); };
      try { recognition.start(); } catch { recognition.onend(); node.note.textContent = 'Microphone could not start.'; }
    });
    mic.disabled = !Speech && !node.data.capabilities?.commands?.voice;
    mic.title = node.data.capabilities?.commands?.voice ? 'Prepare the provider voice command' : Speech ? 'Dictate using your browser speech service; may require microphone permission and network access' : 'Microphone input is unavailable in this browser and provider';
    mic.setAttribute('aria-pressed','false');
    fileActions.append(attach, mic, filePicker);
    const launch = node.launchInfo = el('span', '', 'ds-launch-info');
    const folder = document.createElementNS(svg.namespaceURI, 'svg');
    folder.setAttribute('viewBox','0 0 20 20'); folder.setAttribute('aria-hidden','true');
    const outline = document.createElementNS(svg.namespaceURI, 'path');
    outline.setAttribute('d','M2 5V4h6l2 2h8v10H2V5Z'); folder.append(outline);
    repo.classList.add('ds-repo-badge');
    repo.replaceChildren(folder,el('span',workspace.split('/').filter(Boolean).at(-1) || 'Workspace'));
    const effort = node.commandButtons.find(item => item.dataset.command === 'effort');
    effort.className = 'ds-effort';
    const toolsRepo=el('div',null,'ds-tools-repo');toolsRepo.append(toggle,repo,fileButton);
    node.sessionTag=el('span','Terminal '+node.data.id.slice(-6),'ds-session-id');node.sessionTag.title='Terminal ID: '+node.data.id;
    const barStart=el('div',null,'ds-bar-side ds-bar-start'),barEnd=el('div',null,'ds-bar-side ds-bar-end');
    barStart.append(toolsRepo);barEnd.append(node.sessionTag,node.status);
    repoBar.append(barStart,node.outputPort,barEnd);
    node.permissionsInfo=el('span','','ds-permissions-info');
    const repoPath=el('p',workspace||'Repository unavailable','ds-session-repo-path');repoPath.setAttribute('aria-label','Session repository path');
    const newRepo=button('New session in another folder','New session in another folder',()=>openTerminalDialog());
    node.restartControl=button('Restart terminal…','Restart terminal…',()=>reviewRestart(node,node.restartControl));
    sessionSection.append(node.restartControl);
    node.commandEmpty=el('p','No verified command shortcuts for this provider. Use its terminal commands.');commandSection.append(actions,node.commandEmpty);fileSection.append(fileActions);sessionSection.append(launch,repoPath,el('p','This repository stays fixed for this session, including restarts. Terminal directory changes do not retarget other sessions.'),newRepo);drawer.append(commandSection,fileSection,sessionSection);
    tools.append(repoBar);
    // The Chat tab's own controls, under the bar beside the repo (the owner, 2026-10-10): this terminal's permission
    // mode and Handoff, through DeepSleep's relay to it, and the skill preset new sessions start with (Dream-wide,
    // as the Chat tab's Preset), with what it costs. A native CLI keeps its own, in its terminal.
    if (!native(node.data)) {
      const title = node.data.title || node.data.provider, row = node.chatRow = el('div', null, 'ds-chat-row');
      node.modeChip = button('Mode…', 'Cycle permission mode in ' + title, () => cycleMode(node)); node.modeChip.className = 'ds-chip ds-mode-chip';
      node.modeChip.title = 'This terminal’s permission mode; click for the next one (Shift+Tab in the terminal does the same)';
      node.ctxInfo = el('span', '', 'ds-ctx-info'); node.ctxInfo.title = 'This terminal’s context: used of its window';
      node.readTwiceChip = button('Read ×2', 'Read ×2 in ' + title, () => toggleReadTwice(node)); node.readTwiceChip.className = 'ds-chip ds-read-chip';
      node.readTwiceChip.setAttribute('aria-pressed', 'false');
      node.readTwiceChip.title = 'Read ×2: the model reads each message you type in this terminal twice (only your words, never the history)';
      node.handoffButton = button('Handoff', 'Handoff in ' + title, () => handoff(node)); node.handoffButton.className = 'ds-chip';
      node.handoffButton.title = 'Rewrite this terminal’s conversation as one short handoff now; between turns only (/handoff does the same)';
      const group = (...items) => { const g = el('div', null, 'ds-chip-group'); g.append(...items); return g; };
      row.append(group(node.modeChip, node.ctxInfo), group(node.readTwiceChip, node.handoffButton));
      sessionSection.append(row);
    }
    tools.append(drawer);
    drawer.hidden = true;
    // Detached legacy appearance values keep old layout records readable; no character UI is exposed.
    node.characterSelect=select('Legacy character');node.avatarSizeSelect=select('Legacy character size');
    const terminalLabel=el('label','Terminal name','ds-display-name');
    node.nameInput=el('input');node.nameInput.type='text';node.nameInput.maxLength=100;node.nameInput.value=node.data.title||node.data.provider;
    node.nameInput.title='Name only this terminal. Its running session and connections stay the same.';
    node.nameInput.addEventListener('input',()=>{node.nameDirty=true;node.nameStatus.textContent='';});
    node.nameInput.addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.isComposing){event.preventDefault();event.stopPropagation();renameTerminal(node);}});
    terminalLabel.append(node.nameInput);
    node.nameSave=button('Save name','Save terminal name',()=>renameTerminal(node));
    node.nameStatus=el('span','','ds-name-status');node.nameStatus.setAttribute('role','status');
    const terminalNameRow=el('div',null,'ds-terminal-name-row');terminalNameRow.append(terminalLabel,node.nameSave,node.nameStatus);
    sessionSection.append(terminalNameRow);

    return tools;
  }
  function updateFooter(node) {
    const commands = node.data.capabilities?.commands || {};
    for (const item of node.commandButtons) {
      const command = commands[item.dataset.command]; item.disabled = !command; item.hidden = !command;
      item.title = command ? (native(node.data) ? `Prepare ${command} in your draft; paste into the terminal when ready` : `Copy ${command} for terminal paste; does not submit`) : 'This provider has no verified shortcut for this control';
      if (!native(node.data) && item.dataset.command === 'remote') {
        item.disabled = true; item.hidden=true;
        item.title = 'Remote control is not available for Dream workflow';
      }
      if (item.dataset.command === 'changes' && command) item.title = `Show files changed in this session: copy ${command}, paste into terminal`;
      if (item.dataset.command === 'effort') {
        item.textContent = 'Effort ↗';
        item.title += ' Launch effort is not a live setting.';
      }
    }
    if(node.commandEmpty)node.commandEmpty.hidden=node.commandButtons.some(item=>!item.hidden);
    const values = [node.data.initial_effort && `effort ${node.data.initial_effort}`, node.data.initial_permissions && `permissions ${node.data.initial_permissions}`].filter(Boolean);
    node.launchInfo.textContent = values.length ? 'At launch: ' + values.join(' · ') : '';
    node.launchInfo.hidden = !values.length;
    if (node.permissionsInfo) {
      node.permissionsInfo.textContent = '';
      node.permissionsInfo.title = 'Launch permissions only. The terminal shows current permission changes.';
    }
  }
  function addNode(data) {
    const node = {data,layout:{x:0,y:0,width:600,height:470},editing:false}; nodes.set(data.id,node);
    const card = node.element = el('article',null,'ds-node'); card.dataset.node = data.id; card.classList.toggle('ds-native-pane',native(data)); card.classList.add('ds-compact'); card.setAttribute('aria-label',data.title || data.provider);
    const head = node.head = el('div',null,'ds-node-head');
    const move = button('⠿','Move '+(data.title || data.provider)+'; use arrow keys',null); move.className='ds-move'; movable(node,head,false);
    const title = node.title = el('h2',data.title || data.provider); const state = node.state = el('span',data.state || 'starting','ds-state');
    const login = button('Sign in','Sign in to '+(data.title || data.provider),() => { if (window.DreamFrontiers?.login) window.DreamFrontiers.login(node.data.provider); else node.note.textContent = 'Sign-in controls are unavailable. Refresh Dream to reconnect them.'; });
    login.className='ds-login';
    node.collapseButton=button('▴','Collapse '+(data.title||data.provider)+' to header',()=>setCollapsed(node,!node.collapsed));node.collapseButton.setAttribute('aria-expanded','true');
    node.collapsedNotice=el('span','New output','ds-collapsed-output');node.collapsedNotice.hidden=true;node.collapsedNotice.setAttribute('role','status');
    node.close = button('×','Close '+(data.title || data.provider),async () => {
      node.closing=true;clearReconnect(node);
      const ok=await mutate({action:'close',node:data.id},'Terminal closed.');
      if(!ok && ownsTerminal(node)){node.closing=false;if(node.socket?.readyState!==WebSocket.OPEN)node.transport='disconnected';updateConnection(node);}
    });
    if (['local','openai','machx'].includes(data.provider)) { login.textContent='Local'; login.disabled=true; login.title='Local models do not need a frontier account sign-in.'; }
    node.maximizeButton = button('⛶', 'Maximize ' + (data.title || data.provider), () => maximize(node));
    node.sessionButton=button('▤','Session details for '+(data.title||data.provider),()=>node.sessionDrawer?.setOpen(!node.sessionOpen));
    node.sessionButton.setAttribute('aria-expanded','false');node.sessionButton.disabled=!window.DreamSessionDrawer?.create;
    // The top and bottom bars are a left side, a pill in the middle (In / Out) and a right side (2026-10-10).
    const headStart=el('div',null,'ds-bar-side ds-bar-start'),headEnd=el('div',null,'ds-bar-side ds-bar-end');
    const titleGroup=el('div',null,'ds-title-group'),repoTitle=el('span',(data.workspace||snapshot.workspace||'').split('/').filter(Boolean).at(-1)||'Repository unavailable','ds-title-repo');
    repoTitle.title='Session repository: '+(data.workspace||snapshot.workspace||'Unavailable');titleGroup.append(title,repoTitle);
    headStart.append(move,titleGroup);headEnd.append(state,node.collapsedNotice,node.sessionButton,login,node.collapseButton,node.maximizeButton,node.close);
    head.append(headStart,headEnd);node.headEnd=headEnd;
    const ports = node.ports = el('div',null,'ds-ports'); ports.hidden=true;
    const inputPort = button('● Input','Link to '+(data.title || data.provider),()=>finishConnection(node));
    const outputPort = button('Output ●','Link from '+(data.title || data.provider),()=>startConnection(node));
    node.inputPort = inputPort; node.outputPort = outputPort;
    ports.append(inputPort,el('span',(native(data) ? 'Native CLI · ' : '') + (data.model || 'Provider default'),'ds-model'),outputPort);
    for (const port of [inputPort,outputPort]) { port.disabled = !linked(data); if (port.disabled) port.title = 'Links are unavailable for this terminal.'; }
    // In: a wide pill in the middle of the top bar; Out: the same in the middle of the bottom bar (footer, below).
    {inputPort.textContent='In';outputPort.textContent='Out';inputPort.classList.add('ds-port-pill');outputPort.classList.add('ds-port-pill');head.insertBefore(inputPort,headEnd);}
    const terminalHost = node.terminalHost = el('div',null,'ds-terminal'); terminalHost.setAttribute('aria-label','Terminal '+(data.title || data.provider));
    node.latest = button('↓ Latest', 'Follow latest output in '+(data.title || data.provider), () => { node.followOutput = true;node.historyRow=null;node.historyMarker?.dispose();node.historyMarker=null; node.terminal?.scrollToBottom(); node.latest.hidden = true; node.terminal?.focus(); });
    node.latest.className = 'ds-latest'; node.latest.hidden = true; terminalHost.append(node.latest);
    const status=node.status=el('div',null,'ds-terminal-status');node.connection=el('span','Not connected');
    node.reconnect=button('Reconnect','Reconnect '+(data.title||data.provider),()=>reconnectTerminal(node));
    node.reconnect.title='Reconnect to the same terminal. Does not restart the process or replay input.';
    node.restart=button('Restart terminal…','Restart '+(data.title||data.provider),()=>reviewRestart(node));
    node.restart.hidden=true;status.append(node.connection,node.reconnect,node.restart);
    node.recovery=el('div',null,'ds-recovery');node.recovery.hidden=true;
    node.recoveryText=el('p');node.recoveryText.setAttribute('role','status');
    node.recoveryActions=el('div',null,'ds-recovery-actions');node.recovery.append(node.recoveryText,node.recoveryActions);
    node.agents=el('ul',null,'ds-agents'); node.agents.setAttribute('aria-label','Agents in '+(data.title || data.provider));
    node.note=el('p','','ds-node-note'); node.note.setAttribute('role','status');
    const resize=button('◢','Resize '+(data.title || data.provider)+'; use arrow keys',null); resize.className='ds-resize'; movable(node,resize,true);
    const tools = footer(node);
    if(!native(data)){
      node.displaySelect=select('Display for '+(data.title||data.provider));
      for(const [value,label] of [['terminal','Terminal'],['conversation','Messages'],['activity','Event log']]){const option=el('option',label);option.value=value;node.displaySelect.append(option);}
      const saved=readAppearance(appearanceKey('text-layout',node));node.display=['conversation','activity'].includes(saved)?saved:'terminal';node.displaySelect.value=node.display;
      node.displaySelect.onchange=()=>{node.display=node.displaySelect.value;node.activityOpen=false;saveAppearance(appearanceKey('text-layout',node),node.display);updateTextLayout(node);};
      const displayLabel=labeled('Display',node.displaySelect);displayLabel.className='ds-terminal-display';displayLabel.title='Terminal is interactive. Messages shows recorded conversation. Event log includes recorded tool activity. Terminal input remains available.';
      (tools.querySelector('.ds-repo-bar>.ds-bar-end')||tools.querySelector('.ds-repo-bar')).append(displayLabel);   // DREAM-646: on the right side, so Out stays in the middle
    }

    node.avatarAnchor=el('div',null,'ds-avatar-anchor');node.avatarAnchor.dataset.avatarNode=data.id;
    const avatar = node.avatar = button('', 'Move '+(data.title||data.provider)+' character; arrow keys move, Home resets',null);avatar.className='ds-avatar-slot';avatar.dataset.avatarNode=data.id;movableAvatar(node);
    node.avatarImage = el('img'); node.avatarImage.draggable = false;
    node.avatarFallback = el('span','','ds-avatar-fallback'); node.avatarFallback.hidden = true;
    node.avatarImage.onerror = () => { node.avatarImage.hidden=true; node.avatarFallback.hidden=false; node.avatarFallback.textContent=node.character[0].toUpperCase(); node.avatarFallback.setAttribute('aria-label',node.character+' character image unavailable'); };
    node.avatarImage.onload = () => { node.avatarImage.hidden=false; node.avatarFallback.hidden=true; };
    node.avatarInputPort=button('In','Link to '+(data.title||data.provider)+' character',()=>inputPort.click());
    node.avatarOutputPort=button('Out','Link from '+(data.title||data.provider)+' character',()=>outputPort.click());
    for(const [port,original] of [[node.avatarInputPort,inputPort],[node.avatarOutputPort,outputPort]]){port.className='ds-avatar-port';port.disabled=original.disabled;port.title=original.title;}
    avatar.append(node.avatarImage,node.avatarFallback);
    node.avatarAnchor.append(node.avatarInputPort,avatar,node.avatarOutputPort);companions.append(node.avatarAnchor);
    setAvatarSize(node,readAppearance(appearanceKey('avatar-size',node)));
    setCharacter(node,readAppearance(appearanceKey('avatar',node)));
    const content=node.content=el('div',null,'ds-content');content.id='ds-content-'+data.id;node.collapseButton.setAttribute('aria-controls',content.id);
    node.terminalToggle=button('Hide terminal','Toggle terminal input and approvals',()=>{node.terminalOpen=node.terminalHost.hidden;updateTextLayout(node);if(!node.terminalHost.hidden)node.terminal?.focus();});
    node.terminalToggle.className='ds-terminal-toggle';
    node.activityToggle=button('Activity','Recorded activity for '+(data.title||data.provider),()=>{node.activityOpen=!node.activityOpen;updateTextLayout(node);});
    node.drawer.append(node.activityToggle);
    if(window.DreamSessionDrawer?.create) {
      node.sessionDrawer=window.DreamSessionDrawer.create({title:data.title||data.provider,workspace:data.workspace||snapshot.workspace||'',anchor:node.sessionButton,pane:card,bounds:viewport,
        onOpenChange:value=>{if(value && openSessionNode && openSessionNode!==node)openSessionNode.sessionDrawer.setOpen(false,false);node.sessionOpen=value;openSessionNode=value?node:null;node.sessionButton.setAttribute('aria-expanded',String(value));updateTextLayout(node);}});
      page.append(node.sessionDrawer.element);
    }
    if(window.DreamActivity?.create) {
      node.activityView=window.DreamActivity.create({nodeId:data.id,token:TOKEN,userLabel:displayName,
        canPoll:()=>{const r=content.getBoundingClientRect(),v=viewport.getBoundingClientRect();return live()&&!document.hidden&&(node.sessionOpen||(!node.collapsed&&(!maximized||maximized===node)&&r.bottom>v.top&&r.top<v.bottom&&r.right>v.left&&r.left<v.right));},
        onAvailability:(value,state)=>{node.activityAvailable=value;node.activityHasContent=state?.hasContent===true;updateTextLayout(node);},
        onSnapshot:value=>{node.sessionDrawer?.update(value);const id=value.session?.session_id;if(id){node.sessionTag.textContent='Session '+id.slice(-6);node.sessionTag.title='Session ID: '+id;}},onError:text=>node.sessionDrawer?.error(text)});
      if(!native(data))content.append(node.activityView.element);
    } else {node.activityAvailable=false;if(!native(data)){node.activityFallback=el('p','Recorded messages are unavailable. Use the terminal.','ds-event-status');content.append(node.activityFallback);}}
    content.append(node.terminalToggle,terminalHost,node.fileExplorer);
    card.append(head,node.recovery,ports,content);
    if(native(data)) card.append(tools); else card.append(status,tools);
    card.append(node.agents,node.note,resize); updateFooter(node); board.append(card);
    card.addEventListener('pointerdown',()=>{raiseNode(node);});
    if(typeof window.Terminal==='function' && window.FitAddon?.FitAddon) {
      node.terminal=new window.Terminal({cursorBlink:true,fontSize:native(data)?12:13,fontFamily:'ui-monospace, SFMono-Regular, monospace',scrollback:5000,theme:{background:'#101010',foreground:'#f2f2f2',cursor:'#f0609e',selectionBackground:'#f0609e33',...(!native(data)&&{magenta:'#f0609e',brightMagenta:'#ffb5d4',blue:'#78b9ff',brightBlue:'#a8d0ff'})},allowProposedApi:!native(data)});
      node.fit=new window.FitAddon.FitAddon(); node.terminal.loadAddon(node.fit); node.terminal.open(terminalHost);
      if(!native(data))node.promptProtocol=node.terminal.parser.registerOscHandler(777,payload=>{
        if(!payload.startsWith('dream-prompt;'))return false;
        node.promptMarker?.dispose();node.promptMarker=null;
        const value=payload.slice('dream-prompt;'.length);
        if(/^(0|[1-9]\d{0,3})$/.test(value) && Number(value)<node.terminal.rows && node.terminal.buffer.active.type==='normal')
          node.promptMarker=node.terminal.registerMarker(-Number(value));
        return true;
      });
      if (!native(data)) followOutput(node);
      const sendInput=text=>{if(inputReady(node))node.socket.send(JSON.stringify({type:'input',data:text}));else{node.inputBlockedNote=true;node.note.textContent=blockedInputNote;}};
      installTerminalReplyHooks(node);
      node.terminal.onData(text=>{
        if(node.restoringFocus)return;
        const segment=node.parserReply?.segment;
        if(segment) {
          const ordinal=segment.ordinal++;
          if(ordinal>255 || text.length>4096){node.note.textContent='Terminal protocol reply exceeded its limit; it was not sent.';return;}
          if(!segment.suppress && node.socket===segment.socket && transportReady(node))
            segment.socket.send(JSON.stringify({type:'terminal_reply',launch_generation:segment.generation,sequence:segment.sequence,ordinal,data:text}));
          return;
        }
        const restore=node.snapshotRestore;
        if(restore) {
          // Historical device queries must not write fresh cursor/status replies
          // into the retained PTY draft. The first attachment still answers them.
          if(!restore.segmented && node.activeSnapshot===restore && !restore.reattach && node.socket===restore.socket && transportReady(node))
            restore.socket.send(JSON.stringify({type:'input',data:text}));
          return;
        }
        sendInput(text);
      });
      if(!native(data)) {
        // Dream's own buttons in its terminal text (the owner, 2026-10-11): the rewrite's Send and Edit, and the
        // prompt optimizer's two switches on the prompt box's line. A click sends that button's key, as if typed.
        // Read from the clicked cell, not xterm's link hover: Dream redraws those rows every second (8 times a
        // second during a turn), and each redraw drops a hovered link.
        const buttonAt=event=>{
          const t=node.terminal, screen=terminalHost.querySelector('.xterm-screen'), r=screen?.getBoundingClientRect();
          if(!r||!r.width||!r.height)return null;
          const col=Math.floor((event.clientX-r.left)/(r.width/t.cols)), row=Math.floor((event.clientY-r.top)/(r.height/t.rows));
          const line=t.buffer.active.getLine(t.buffer.active.viewportY+row)?.translateToString(true)||'';
          for(const [pattern,key] of TERMINAL_BUTTONS) for(const found of line.matchAll(pattern))
            if(col>=found.index&&col<found.index+found[0].length)return key;
          return null;
        };
        terminalHost.addEventListener('click',event=>{
          const key=!node.terminal.hasSelection()&&buttonAt(event);
          if(key){event.preventDefault();sendInput(key);}
        });
        terminalHost.addEventListener('mousemove',event=>{
          const screen=terminalHost.querySelector('.xterm-screen');
          if(screen)screen.style.cursor=buttonAt(event)?'pointer':'';
        });
        terminalHost.addEventListener('compositionstart',()=>{node.composing=true;},true);
        terminalHost.addEventListener('compositionend',()=>{node.composing=false;},true);
        node.terminal.attachCustomKeyEventHandler(event=>{
          if(native(node.data)||event.key!=='Enter'||!event.shiftKey||event.ctrlKey||event.altKey||event.metaKey||event.isComposing||event.keyCode===229||node.composing)return true;
          event.preventDefault();event.stopPropagation();
          // Preserve a distinct modified key through PTY transport. A bare LF/CR
          // could accept an approval prompt instead of inserting a draft newline.
          if(event.type==='keydown')sendInput('\x1b[13;2u');
          return false;
        });
      }
      node.observer=new ResizeObserver(()=>fit(node)); node.observer.observe(terminalHost); connect(node);
    } else { node.note.textContent='Terminal renderer unavailable. Refresh Dream after its assets finish loading.'; node.reconnect.disabled=true; }
    updateTextLayout(node); layout(node,data.layout); return node;
  }
  function connectionAllowed(from,to) {
    if(!from||from===to||from.factory&&from.data.kind==='note'||to.factory&&to.data.kind==='note')return false;
    return (from.factory||automatic(from.data)&&linked(from.data))&&(to.factory||automatic(to.data)&&linked(to.data)) || (!from.factory&&!to.factory&&linked(from.data)&&linked(to.data));
  }
  function startConnection(node,port='out') {
    const cancel=source===node.data.id&&sourcePort===port;source=cancel?null:node.data.id;sourcePort=port;markSource();
    message(!source?'Connection selection cancelled.':node.factory?'Choose In on the next operation or Workflow terminal. Run workflow starts this execution flow.':'Choose In on a terminal for a message connection, or on an operation for an execution flow. Native CLI connections stay manual.');
  }
  async function finishConnection(node) {
    const from=factoryNodes.get(source)||nodes.get(source);
    if(!from){message('Choose an output port first.');return;}
    if(!from.factory&&!node.factory&&(from.data.workspace||snapshot.workspace)!==(node.data.workspace||snapshot.workspace)){
      message('Automatic links must stay within one repository. Create separate workflows for different repositories.',true);return;
    }
    if(!connectionAllowed(from,node)){message('Use a Workflow terminal for executable flows. Native CLI links are manual terminal connections.',true);return;}
    if(activeWorkflow()){message('Pause or stop the workflow and finish its active run before changing connections.',true);return;}
    const manual=!from.factory&&!node.factory;
    const existing=!from.factory&&!node.factory&&snapshot.links.find(link=>link.source===from.data.id&&link.target===node.data.id);
    if(existing&&automatic(from.data)&&automatic(node.data)){openOperationPicker({kind:'terminal',link:existing});source=null;markSource();return;}
    const body=manual?{action:'link',source,target:node.data.id,auto_forward:automatic(from.data)&&automatic(node.data)&&forwarding.checked}:{action:'factory_flow_link',source,target:node.data.id,source_port:sourcePort,revision:snapshot.factory_revision};
    if(await mutate(body,manual?'Terminals connected. Insert an operation on the wire to build a workflow.':'Execution flow connected. Use Run workflow to start.',true)){source=null;markSource();}
  }
  function markSource() {
    const from=factoryNodes.get(source)||nodes.get(source);
    for(const [id,node] of [...nodes,...factoryNodes]){
      const valid=!!from&&connectionAllowed(from,node),unavailable=!!from&&from!==node&&!valid;
      node.element.dataset.linking=String(source===id);node.outputPort?.setAttribute('aria-pressed',String(source===id));node.avatarOutputPort?.setAttribute('aria-pressed',String(source===id));
      for(const [port,control] of node.outputPorts||[])control.setAttribute('aria-pressed',String(source===id&&sourcePort===port));
      node.inputPort?.classList.toggle('ds-link-target',valid);node.inputPort?.classList.toggle('ds-link-unavailable',unavailable);
      node.inputPort?.setAttribute('aria-disabled',String(unavailable));
      if(node.inputPort)node.inputPort.title=unavailable?'Executable flows need a Workflow terminal.':'Connect execution flow to '+(node.data.title||node.data.provider);
    }
  }
  // Where a cord ends (2026-10-10): a shown character's port; else Out in the middle of the bottom bar and In in the
  // middle of the top bar. A collapsed tile hides its bottom bar, so its Out leaves from the bottom of its top bar.
  function cordEnd(node,out){
    const shown=element=>{if(!element?.isConnected||element.hidden||getComputedStyle(element).visibility==='hidden')return false;const r=element.getBoundingClientRect();return r.width>0&&r.height>0;};
    const avatarPort=out?node.avatarOutputPort:node.avatarInputPort;
    let element=out?node.outputPort:node.inputPort,side=out?'bottom':'top',edge=false;
    if(shown(node.avatar)&&shown(avatarPort)){element=avatarPort;side=out?'right':'left';}
    else if(!shown(element)){if(!out||!node.collapsed||!shown(node.head))return null;element=node.head;edge=true;}
    const r=element.getBoundingClientRect(),origin=board.getBoundingClientRect();if(!origin.width||!origin.height)return null;
    // A pill's cord leaves from its bottom edge and lands on its top edge, so the arrow never covers its label.
    const y=edge||side==='bottom'?r.bottom:side==='top'?r.top:r.top+r.height/2;
    return {x:(r.left+r.width/2-origin.left)*board.offsetWidth/origin.width,y:(y-origin.top)*board.offsetHeight/origin.height,side,character:side==='left'||side==='right'};
  }
  // A cord leaves Out downward (a character's sideways) and enters In from above (a character's from the left).
  function cordPath(a,b){
    const across=end=>end.side==='left'||end.side==='right';
    const reach=across(a)&&across(b)?Math.max(70,Math.abs(b.x-a.x)*.45):Math.max(60,Math.hypot(b.x-a.x,b.y-a.y)*.4);
    const c1=across(a)?[a.x+reach,a.y]:[a.x,a.y+reach],c2=across(b)?[b.x-reach,b.y]:[b.x,b.y-reach];
    return `M ${a.x} ${a.y} C ${c1[0]} ${c1[1]}, ${c2[0]} ${c2[1]}, ${b.x} ${b.y}`;
  }
  // DREAM-674: where a cord's "+" goes. The middle between its two ends when no card covers it; else the nearest
  // point along the cord itself that is free. Under a card it could not be clicked, and raised above the cards it
  // would take clicks meant for them.
  let cordObstacles=null;       // DREAM-676: card and character boxes, read once for all the cords of one redraw
  function insertSpot(path,from,to){
    const middle={x:(from.x+to.x)/2,y:(from.y+to.y)/2};
    if(typeof path.getTotalLength!=='function')return middle;
    if(!cordObstacles){
      const origin=board.getBoundingClientRect();
      if(!origin.width||!origin.height)return middle;
      const sx=board.offsetWidth/origin.width,sy=board.offsetHeight/origin.height,pad=16;
      cordObstacles=Array.from(board.querySelectorAll('article, .ds-companions > *')).map(node=>node.getBoundingClientRect()).filter(r=>r.width>0&&r.height>0)
        .map(r=>({l:(r.left-origin.left)*sx-pad,t:(r.top-origin.top)*sy-pad,r:(r.right-origin.left)*sx+pad,b:(r.bottom-origin.top)*sy+pad}));
      queueMicrotask(()=>{cordObstacles=null;});       // good for this redraw only
    }
    const cards=cordObstacles,free=p=>!cards.some(c=>p.x>c.l&&p.x<c.r&&p.y>c.t&&p.y<c.b);
    if(free(middle))return middle;
    try{
      // outwards from the cord's middle in 12 px steps, to within 14 px of each end: a gap of any size is found
      const total=path.getTotalLength(),half=total/2;
      for(let d=0;d<=half-14&&d<=3000;d+=12)for(const at of d?[half-d,half+d]:[half]){const p=path.getPointAtLength(at);if(Number.isFinite(p.x)&&Number.isFinite(p.y)&&free(p))return {x:p.x,y:p.y};}
    }catch{}
    return middle;
  }
  function drawFlowWire(link,kind,from,to,manual=false){
    if(!from||!to)return;
    const path=document.createElementNS(svg.namespaceURI,'path');path.classList.add('ds-wire');if(manual)path.classList.add('ds-wire-manual');
    path.setAttribute('d',cordPath(from,to));path.setAttribute('marker-end','url(#ds-arrow)');svg.append(path);
    if(kind==='dependency')return;
    const hit=document.createElementNS(svg.namespaceURI,'path');hit.classList.add('ds-wire-hit');hit.setAttribute('d',cordPath(from,to));hit.dataset.linkId=link.id;
    hit.addEventListener('pointerdown',event=>event.stopPropagation());hit.addEventListener('click',event=>{event.stopPropagation();openOperationPicker({kind,link,point:worldPoint(event)});});svg.append(hit);
    const spot=insertSpot(path,from,to);
    const control=button('+','Insert operation between '+vertexName(link.source)+' and '+vertexName(link.target),()=>openOperationPicker({kind,link,point:{x:spot.x,y:spot.y}}));
    control.className='ds-wire-insert';control.dataset.linkId=link.id;control.style.left=spot.x+'px';control.style.top=spot.y+'px';control.disabled=!!activeWorkflow()||pending||uncertain;board.append(control);
    if(link.source_port&&link.source_port!=='out'){
      const label=el('span',portLabel(link.source_port),'ds-wire-label');label.style.left=(spot.x+18)+'px';label.style.top=(spot.y-8)+'px';board.append(label);
    }
  }
  function wires() {
    const focusedLink=document.activeElement?.classList.contains('ds-wire-insert')?document.activeElement.dataset.linkId:null;
    svg.querySelectorAll('.ds-wire,.ds-wire-hit').forEach(n=>n.remove());board.querySelectorAll('.ds-wire-insert,.ds-wire-label').forEach(n=>n.remove());
    let characterAnchors=false;
    for(const link of snapshot.links) {
      if(wireReserved(link.id))continue;
      const a=nodes.get(link.source),b=nodes.get(link.target);if(!a||!b)continue;
      const from=cordEnd(a,true),to=cordEnd(b,false);characterAnchors ||= !!(from?.character||to?.character);
      drawFlowWire(link,'terminal',from,to,link.delivery==='manual'||!automatic(a.data)||!automatic(b.data));
    }
    factoryWires();svg.classList.toggle('ds-character-wires',characterAnchors);if(focusedLink)Array.from(board.querySelectorAll('.ds-wire-insert')).find(n=>n.dataset.linkId===focusedLink)?.focus({preventScroll:true});
  }
  function workflowReady(node) { return !!node&&automatic(node.data)&&linked(node.data)&&node.data.state==='ready'; }
  const OPERATION_KINDS=[['task','Agent task','Run instructions in an existing Workflow terminal.'],['route','Route by condition','Choose a branch from text or a JSON field.'],['prompt','Format input','Build the next prompt using {{input}}.'],['approval','Wait for a person','Pause for approval, rejection or a response.'],['delay','Delay','Wait for a bounded number of seconds.'],['retry','Retry limit','Repeat a path a limited number of times.'],['output','Output','Finish the run and keep its result.'],['note','Note','Keep a note on the canvas; it does not run.']];
  const operationName=kind=>OPERATION_KINDS.find(k=>k[0]===kind)?.[1]||kind;
  const vertexName=id=>factoryNodes.get(id)?.data.title||nodes.get(id)?.data.title||id;
  const operationPorts=kind=>kind==='route'?['true','false','error']:kind==='approval'?['approved','rejected']:kind==='retry'?['again','exhausted']:['note','output'].includes(kind)?[]:['out'];
  const portLabel=port=>({out:'Out',true:'Matches',false:'Otherwise',error:'Invalid input',approved:'Approved',rejected:'Rejected',again:'Again',exhausted:'Limit reached'})[port]||port;
  const wireReserved=id=>(snapshot.factory_wire_overrides||[]).some(item=>item.legacy_id===id);
  const activeWorkflow=()=>(snapshot.factory_workflow_runs||[]).find(run=>['running','waiting','paused','uncertain'].includes(run.state));
  const inspector=el('aside',null,'ds-operation-inspector');inspector.hidden=true;inspector.setAttribute('aria-label','Operation settings');
  const inspectorTitle=el('h2','Operation settings'),inspectorBody=el('div',null,'ds-inspector-body');
  const inspectorClose=button('Close','Close operation settings',()=>closeInspector());
  const inspectorHeader=el('header');inspectorHeader.append(inspectorTitle,inspectorClose);inspector.append(inspectorHeader,inspectorBody);page.append(inspector);
  function closeInspector(){
    const previous=selectedFactory&&factoryNodes.get(selectedFactory);
    if(previous){previous.editor.remove();previous.element.dataset.selected='false';}
    selectedFactory=null;inspector.hidden=true;page.classList.remove('ds-inspecting');previous?.configure.focus();
  }
  function inspectOperation(node){
    if(selectedFactory&&factoryNodes.has(selectedFactory)){const old=factoryNodes.get(selectedFactory);old.editor.remove();old.element.dataset.selected='false';}
    runPanel.hidden=true;selectedFactory=node.data.id;node.element.dataset.selected='true';inspectorTitle.textContent=node.data.title;inspectorBody.replaceChildren(node.editor);inspector.hidden=false;page.classList.add('ds-inspecting');
    node.fields.title.focus({preventScroll:true});factoryBusy();
  }
  function factoryBusy() {
    const locked=pending||uncertain||tiling||!!snapshot.factory_error||!!activeWorkflow();
    newStep.disabled=starter.disabled=locked;
    for(const node of factoryNodes.values()){
      for(const control of [...node.actions,...node.linkList.querySelectorAll('button')])control.disabled=locked;
      for(const control of node.editor.querySelectorAll('input,select,textarea'))control.disabled=locked;
      node.fields.refreshRunners();
      node.run.disabled=locked||node.dirty||!workflowReady(nodes.get(node.runTarget.value))||node.data.kind!=='task'||['queued','running','uncertain'].includes(node.data.status);
      node.approve.disabled=node.reject.disabled=locked||node.dirty;
      node.connect.disabled=locked||!node.linkTarget.value;
      for(const control of node.outputPorts.values())control.disabled=locked;
      node.inputPort.disabled=locked||node.data.kind==='note';
    }
    updateWorkflowControls();
  }
  function stepFields(titleValue='',promptValue='',kindValue='task',configValue={}) {
    const title=el('input');title.maxLength=100;title.value=titleValue;title.setAttribute('aria-label','Step title');
    const kind=select('Step kind');for(const [value,label] of OPERATION_KINDS){const option=el('option',label);option.value=value;kind.append(option);}kind.value=kindValue;
    const prompt=el('textarea');prompt.rows=4;prompt.maxLength=24000;prompt.value=promptValue;prompt.setAttribute('aria-label','Step instructions');
    const help=el('p','','ds-operation-help'),config=el('div',null,'ds-operation-config');
    const runner=select('Run in Workflow terminal'),operator=select('Route operator');
    for(const [value,text] of [['text_equals','Text equals'],['text_contains','Text contains'],['json_equals','JSON field equals']]){const option=el('option',text);option.value=value;operator.append(option);}
    const field=el('input');field.setAttribute('aria-label','JSON field');field.placeholder='decision';
    const value=el('input');value.setAttribute('aria-label','Match value');
    const seconds=el('input');seconds.type='number';seconds.min='0';seconds.max='60';seconds.step='1';seconds.setAttribute('aria-label','Delay seconds');
    const limit=el('input');limit.type='number';limit.min='1';limit.max='5';limit.step='1';limit.setAttribute('aria-label','Repeat limit');
    const titleLabel=labeled('Title',title),kindLabel=labeled('Operation',kind),promptLabel=labeled('Instructions',prompt);
    const runnerLabel=labeled('Run in Workflow terminal',runner),operatorLabel=labeled('Condition',operator),fieldLabel=labeled('JSON field',field),valueLabel=labeled('Match value',value),secondsLabel=labeled('Seconds (0–60)',seconds),limitLabel=labeled('Repeat attempts (1–5)',limit);
    config.append(runnerLabel,operatorLabel,fieldLabel,valueLabel,secondsLabel,limitLabel);
    const refreshRunners=()=>{const saved=runner.value;const choices=[['','Choose Workflow terminal…'],...Array.from(nodes.values()).filter(n=>automatic(n.data)&&linked(n.data)).map(n=>[n.data.id,receiverLabel(n.data)])];if(saved&&!choices.some(c=>c[0]===saved))choices.push([saved,'Unavailable terminal · '+saved]);replaceOptions(runner,choices,saved);for(const option of runner.options)option.disabled=!!option.value&&!workflowReady(nodes.get(option.value));};
    const paint=()=>{
      const type=kind.value;runnerLabel.hidden=type!=='task';operatorLabel.hidden=valueLabel.hidden=type!=='route';fieldLabel.hidden=type!=='route'||operator.value!=='json_equals';secondsLabel.hidden=type!=='delay';limitLabel.hidden=type!=='retry';
      promptLabel.hidden=!['task','prompt','approval','note'].includes(type);
      promptLabel.firstChild.textContent=type==='prompt'?'Prompt template':type==='note'?'Note':'Instructions';
      help.textContent=type==='task'?'Uses the selected terminal’s provider, model and session. No second agent is launched.':type==='route'?'Matches and Otherwise choose one branch. Invalid JSON follows Invalid input; without a matching connection the run stops. JSON field values are compared as text.':type==='prompt'?'Every literal {{input}} is replaced by the incoming result. This operation does not call a model.':type==='approval'?'The workflow waits here until you approve or reject it. You can include a response for the next step.':type==='retry'?'Again repeats the connected path up to this limit. Limit reached follows a separate branch. The whole run also has an activation limit.':OPERATION_KINDS.find(k=>k[0]===type)?.[2]||'';
    };
    const loadConfig=cfg=>{refreshRunners();if(cfg.runner&&!Array.from(runner.options).some(o=>o.value===cfg.runner)){const o=el('option','Unavailable terminal · '+cfg.runner);o.value=cfg.runner;runner.append(o);}runner.value=cfg.runner||'';operator.value=cfg.operator||'text_equals';field.value=cfg.field||'decision';value.value=cfg.value??'pass';seconds.value=cfg.seconds??1;limit.value=cfg.limit??2;paint();};
    const readConfig=()=>kind.value==='task'?(runner.value?{runner:runner.value}:{}):kind.value==='route'?{operator:operator.value,...(operator.value==='json_equals'?{field:field.value.trim()}:{}),value:value.value}:kind.value==='delay'?{seconds:Number(seconds.value)}:kind.value==='retry'?{limit:Number(limit.value)}:{};
    const validate=()=>{if(!title.value.trim())return 'Give the operation a title.';if(kind.value==='delay'&&(!Number.isFinite(Number(seconds.value))||Number(seconds.value)<0||Number(seconds.value)>60))return 'Choose a delay from 0 to 60 seconds.';if(kind.value==='retry'&&(!Number.isInteger(Number(limit.value))||Number(limit.value)<1||Number(limit.value)>5))return 'Choose a repeat limit from 1 to 5.';return '';};
    kind.addEventListener('change',paint);operator.addEventListener('change',paint);loadConfig(configValue);
    return {title,kind,prompt,runner,help,labels:[titleLabel,kindLabel,help,promptLabel,config],controls:[title,kind,prompt,runner,operator,field,value,seconds,limit],paint,loadConfig,readConfig,refreshRunners,validate};
  }
  function openOperationPicker(edge=null){
    if(page.querySelector('.ds-operation-picker'))return;
    const original=edge?{kind:edge.kind,link:structuredClone(edge.link),point:edge.point,revision:snapshot.factory_revision,workspace:snapshot.workspace}:null;
    const dialog=makeDialog(edge?'Insert operation':'Add operation','ds-operation-picker',()=>newStep);
    const native=edge&&[edge.link.source,edge.link.target].some(id=>nodes.has(id)&&!automatic(nodes.get(id).data));
    dialog.append(el('p',edge?'Between '+vertexName(edge.link.source)+' and '+vertexName(edge.link.target)+(edge.kind==='terminal'?'. The original direct connection is reserved while this flow owns it.':'. This splits the selected flow connection around the new operation.'):'Choose an operation, then connect its named output to the next step.'));
    if(native)dialog.append(el('p','Native CLI connections stay manual. Use Workflow terminals to run an automatic flow.'));
    const list=el('div',null,'ds-operation-palette');
    for(const [kind,label,about] of OPERATION_KINDS){if(edge&&['note','output'].includes(kind))continue;const choice=button('',label,()=>{dialog.close();openStepComposer(kind,original);});choice.append(el('strong',label),el('span',about));choice.disabled=native||!!activeWorkflow()||pending||uncertain;list.append(choice);}
    dialog.append(list);
    if(original?.kind==='flow'){
      const status=el('p','','ds-dialog-status');status.setAttribute('role','status');
      const remove=button('Remove flow connection','Remove flow connection',async()=>{
        if(original.workspace!==snapshot.workspace){status.textContent='The workspace changed. Close this picker and select the connection again.';return;}
        if(pending||uncertain||activeWorkflow()){status.textContent='Finish or stop the current workflow and sync any uncertain change before editing connections.';return;}
        remove.disabled=true;
        const ok=await mutate({action:'factory_flow_unlink',id:original.link.id,revision:original.revision},'Flow connection removed. Any reserved direct connection stays reserved until you explicitly restore it.',true);
        if(ok)dialog.close();else{status.textContent=feedback.textContent+' The selected connection is kept here. Close and select it again after reviewing the current board.';remove.disabled=uncertain||!!activeWorkflow();}
      });remove.disabled=pending||uncertain||!!activeWorkflow();dialog.append(remove,status);
    }
    dialog.append(button('Cancel','Close operation picker',()=>dialog.close()));dialog.addEventListener('close',()=>dialog.remove());page.append(dialog);dialog.showModal();
  }
  function openStepComposer(kind='task',edge=null) {
    if(page.querySelector('.ds-step-dialog'))return;
    const dialog=makeDialog(edge?'Insert '+operationName(kind):'New operation','ds-step-dialog',()=>newStep);
    const fields=stepFields(operationName(kind),kind==='prompt'?'{{input}}':'',kind),status=el('p','','ds-step-status');status.setAttribute('role','status');
    const revision=edge?.revision??snapshot.factory_revision,workspace=edge?.workspace??snapshot.workspace;
    const id='op-'+(window.crypto?.randomUUID?.()||Date.now().toString(36));
    const point=edge?.point||{x:viewport.scrollLeft/zoom+40,y:viewport.scrollTop/zoom+40};
    if(edge)dialog.append(el('p','Insert between '+vertexName(edge.link.source)+' and '+vertexName(edge.link.target)+'. Nothing runs until you start a workflow.'));
    const create=button(edge?'Insert operation':'Create node',edge?'Insert operation':'Create instruction node',async()=>{
      const invalid=fields.validate();if(invalid){status.textContent=invalid;return;}
      if(workspace!==snapshot.workspace){status.textContent='The workspace changed. Close this form and reopen it in the current workspace.';return;}
      create.disabled=true;
      const draft={id,title:fields.title.value.trim(),kind:fields.kind.value,prompt:fields.prompt.value,config:fields.readConfig(),layout:{x:Math.max(0,Math.round(point.x)),y:Math.max(0,Math.round(point.y)),width:280,height:190}};
      const payload=edge?{action:'factory_insert',edge_kind:edge.kind,link_id:edge.link.id,expected_source:edge.link.source,expected_target:edge.link.target,node:draft,revision}:{action:'factory_create',...draft,revision};
      const ok=await mutate(payload,edge?'Operation inserted. Configure its branches before starting.':'Operation created. Connect its flow before starting.',true);
      if(ok){dialog.close();const node=factoryNodes.get(id);if(node)inspectOperation(node);}else{status.textContent=feedback.textContent+' Your entries are kept. If the graph changed, reopen this form to use the new connection.';create.disabled=uncertain;}
    });
    dialog.append(...fields.labels,status,create,button('Cancel','Cancel new instruction node',()=>dialog.close()));dialog.addEventListener('close',()=>dialog.remove());page.append(dialog);dialog.showModal();fields.title.focus();fields.title.select();
  }
  function addFactoryNode(data) {
    const node={factory:true,data,layout:data.layout,editing:false,dirty:false,runAttempt:null,outputPorts:new Map()};factoryNodes.set(data.id,node);
    const card=node.element=el('article',null,'ds-factory-node ds-compact-operation');card.dataset.factoryNode=data.id;card.setAttribute('aria-label',data.title);
    const head=el('header',null,'ds-node-head');node.title=el('h2',data.title);
    const move=button('⠿','Move '+data.title+'; use arrow keys',null);move.className='ds-move';node.move=move;
    const close=button('×','Delete '+data.title,async()=>{if(await mutate({action:'factory_delete',node:data.id,revision:snapshot.factory_revision},'Operation deleted. Reserved direct links stay reserved until explicitly restored.',true))newStep.focus();});node.close=close;
    head.append(move,node.title,close);movable(node,head,false);
    const fields=node.fields=stepFields(data.title,data.prompt,data.kind,data.config||{}),body=el('div',null,'ds-step-body');body.append(...fields.labels);
    node.editor=el('div',null,'ds-operation-editor');
    const status=node.status=el('p','','ds-step-status');status.setAttribute('role','status');
    const save=node.save=button('Save operation','Save step',async()=>{
      const invalid=fields.validate();if(invalid){status.textContent=invalid;return;}
      const values={title:fields.title.value.trim(),prompt:fields.prompt.value,kind:fields.kind.value,config:fields.readConfig()};
      if(await mutate({action:'factory_update',node:data.id,...values,revision:node.draftRevision??snapshot.factory_revision},'Operation saved.',true)){
        node.dirty=JSON.stringify({...values,title:fields.title.value.trim(),prompt:fields.prompt.value,kind:fields.kind.value,config:fields.readConfig()})!==JSON.stringify(values);
        updateFactoryNode(node,node.data);factoryBusy();wires();
      }else{const error=feedback.textContent;await refresh();node.draftRevision=snapshot.factory_revision;status.textContent=error+' Your draft is kept. Review the refreshed board before saving again.';}
    });save.className='ds-primary';
    for(const field of fields.controls)field.addEventListener('input',()=>{if(!node.dirty)node.draftRevision=snapshot.factory_revision;node.dirty=true;status.textContent='Unsaved changes';updateRunner(node);factoryBusy();});
    const linkTarget=node.linkTarget=select('Connect step to');const connect=node.connect=button('Connect','Connect manual dependency or runner',async()=>{if(await mutate({action:'factory_link',source:data.id,target:linkTarget.value,revision:snapshot.factory_revision},'Manual dependency or runner assignment saved.',true))node.status.textContent='Connection saved.';else node.status.textContent=feedback.textContent;});
    const connectRow=el('div',null,'ds-step-row');connectRow.append(linkTarget,connect);
    const linkList=node.linkList=el('div',null,'ds-step-links');
    const runTarget=node.runTarget=fields.runner;
    const run=node.run=button('Run step','Run step',async()=>{
      if(node.dirty){status.textContent='Save instructions and runner before running.';return;}
      if(!workflowReady(nodes.get(runTarget.value))){updateRunner(node);return;}
      if(!node.runAttempt)node.runAttempt={target:runTarget.value,revision:snapshot.factory_revision,id:window.crypto?.randomUUID?.()||('step-'+Date.now())};
      if(node.runAttempt.target!==runTarget.value){status.textContent='Sync workspace and resolve the previous run before choosing another terminal.';return;}
      const ok=await mutate({action:'factory_dispatch',node:data.id,target:node.runAttempt.target,message_id:node.runAttempt.id,revision:node.runAttempt.revision},'Step submitted. This manual action does not start the workflow.',true);
      if(ok){node.runAttempt=null;updateFactoryNode(node,node.data);}else{status.textContent=feedback.textContent;if(!uncertain)node.runAttempt=null;}
    });
    const runRow=node.runRow=el('section',null,'ds-step-execution');node.runnerSummary=el('p','','ds-runner-summary');node.runnerSummary.setAttribute('role','status');runRow.append(run);
    const approval=node.approval=el('div',null,'ds-step-row');
    node.approve=button('Approve','Approve step',async()=>{if(!await mutate({action:'factory_approve',node:data.id,approved:true,revision:snapshot.factory_revision},'Manual step approved.',true))status.textContent=feedback.textContent;});
    node.reject=button('Reject','Reject step',async()=>{if(!await mutate({action:'factory_approve',node:data.id,approved:false,revision:snapshot.factory_revision},'Manual approval withheld.',true))status.textContent=feedback.textContent;});approval.append(node.approve,node.reject);
    const result=node.result=el('details',null,'ds-step-result');node.resultText=el('pre');result.append(el('summary','Last manual run result'),node.resultText);
    node.resolve=button('Mark interrupted','Mark uncertain step interrupted',async()=>{if(!window.confirm('Check the target terminal first. Mark this run interrupted? This does not stop the terminal or undo its work.'))return;if(await mutate({action:'factory_resolve',node:data.id,message_id:node.data.last_run?.id,revision:snapshot.factory_revision,decision:'interrupted'},'Run marked interrupted. No stop command was sent.',true))node.runAttempt=null;else status.textContent=feedback.textContent;});
    const manual=el('details',null,'ds-manual-step');manual.append(el('summary','Manual step actions'),el('p','These preserved controls run one step or record a manual dependency. They do not follow execution flow links.'),connectRow,linkList,runRow,approval,node.resolve,result);
    body.append(node.runnerSummary,status,save,manual);node.editor.append(body);
    node.summary=el('p','','ds-operation-summary');node.kindLabel=el('span','','ds-operation-kind');node.configure=button('Configure','Configure '+data.title,()=>inspectOperation(node));node.configure.className='ds-operation-configure';
    const ports=node.ports=el('div',null,'ds-step-ports');node.inputPort=button('In','Link to '+data.title,()=>finishConnection(node));ports.append(node.inputPort);
    const resize=button('◢','Resize '+data.title+'; use arrow keys',null);resize.className='ds-resize';node.resize=resize;movable(node,resize,true);
    card.append(head,node.kindLabel,node.summary,node.configure,ports,resize);board.append(card);
    node.actions=[save,connect,run,node.approve,node.reject,close,node.resolve];card.addEventListener('pointerdown',()=>raiseNode(node));raiseNode(node);
    return node;
  }
  function updateRunner(node) {
    node.runnerSummary.hidden=node.fields.kind.value!=='task';
    const runner=nodes.get(node.runTarget.value);
    node.runnerSummary.textContent=runner?`${runner.data.title||runner.data.provider} · ${runner.data.provider} · model at launch: ${runner.data.model||'Provider default (not reported)'}. Uses this terminal’s current session.${workflowReady(runner)?'':' Not ready: '+(runner.data.state||'unavailable')+'.'}`:'Choose an existing Workflow terminal. Its provider and model run this task.';
  }
  function operationSummary(data){
    const config=data.config||{};
    if(data.kind==='task'){const runner=nodes.get(config.runner);return runner?(runner.data.title||runner.data.provider)+' · '+runner.data.provider+' · '+(runner.data.model||'Provider default'):'Choose a Workflow terminal in Configure.';}
    if(data.kind==='route')return (config.operator==='json_equals'?'JSON '+config.field:config.operator==='text_contains'?'Text contains':'Text equals')+' “'+(config.value??'')+'”';
    if(data.kind==='delay')return 'Wait '+(config.seconds??1)+' seconds';
    if(data.kind==='retry')return 'Repeat up to '+(config.limit??2)+' times; then follow Limit reached.';
    if(data.kind==='output')return 'Finish the run and keep this result.';
    return data.prompt||OPERATION_KINDS.find(k=>k[0]===data.kind)?.[2]||'';
  }
  function updateFactoryNode(node,data) {
    node.data=data;node.title.textContent=data.title;node.element.setAttribute('aria-label',data.title);
    node.move.setAttribute('aria-label','Move '+data.title+'; use arrow keys');node.resize.setAttribute('aria-label','Resize '+data.title+'; use arrow keys');node.close.setAttribute('aria-label','Delete '+data.title);node.configure.setAttribute('aria-label','Configure '+data.title);
    node.inputPort.setAttribute('aria-label','Link to '+data.title);
    if(!node.dirty){node.fields.title.value=data.title;node.fields.prompt.value=data.prompt;node.fields.kind.value=data.kind;node.fields.loadConfig(data.config||{});node.status.textContent=data.status||'draft';}
    node.kindLabel.textContent=operationName(data.kind)+(node.dirty?' · unsaved':' · '+(data.status||'draft'));node.summary.textContent=operationSummary(data);
    if(selectedFactory===data.id)inspectorTitle.textContent=data.title;
    const ports=operationPorts(data.kind);
    if([...node.outputPorts.keys()].join()!==ports.join()){
      for(const control of node.outputPorts.values())control.remove();node.outputPorts.clear();
      for(const port of ports){const control=button(portLabel(port),'Link '+portLabel(port)+' from '+data.title,()=>startConnection(node,port));node.outputPorts.set(port,control);node.ports.append(control);}
    }
    for(const [port,control] of node.outputPorts)control.setAttribute('aria-label',port==='out'?'Link from '+data.title:'Link '+portLabel(port)+' from '+data.title);
    node.outputPort=node.outputPorts.values().next().value;
    node.runnerSummary.hidden=node.fields.kind.value!=='task';node.resolve.hidden=data.status!=='uncertain';node.runRow.hidden=data.kind!=='task';node.approval.hidden=data.kind!=='approval';
    const outgoing=(snapshot.factory_links||[]).filter(link=>link.source===data.id);
    const destinations=[...factoryNodes.values(),...nodes.values()].filter(n=>n!==node&&(n.factory||automatic(n.data)&&linked(n.data))&&!outgoing.some(link=>link.target===n.data.id));
    replaceOptions(node.linkTarget,[['','Choose manual connection…'],...destinations.map(n=>[n.data.id,n.data.title||n.data.provider])],node.linkTarget.value);node.linkTarget.onchange=factoryBusy;
    updateRunner(node);
    node.linkList.replaceChildren();for(const link of outgoing){const row=el('div',null,'ds-step-row');row.append(el('span','Manual → '+vertexName(link.target)),button('Remove','Remove manual connection to '+vertexName(link.target),()=>mutate({action:'factory_unlink',id:link.id,revision:snapshot.factory_revision},'Manual connection removed.',true)));node.linkList.append(row);}
    const flows=(snapshot.factory_flow_links||[]).filter(link=>link.source===data.id);
    for(const link of flows){const row=el('div',null,'ds-step-row');row.append(el('span',portLabel(link.source_port)+' → '+vertexName(link.target)),button('Remove','Remove flow to '+vertexName(link.target),()=>mutate({action:'factory_flow_unlink',id:link.id,revision:snapshot.factory_revision},'Flow connection removed.',true)));node.linkList.append(row);}
    node.result.hidden=!data.last_run;node.resultText.textContent=data.last_run?[data.last_run.state,data.last_run.error,data.last_run.result].filter(Boolean).join('\n\n'):'';
    if(!node.editing)layout(node,data.layout);
  }
  function reconcileFactory() {
    factoryError.hidden=!snapshot.factory_error;factoryError.textContent=snapshot.factory_error?'Factory operations are unavailable: '+snapshot.factory_error:'';
    const ids=new Set((snapshot.factory_nodes||[]).map(n=>n.id));
    for(const [id,node] of factoryNodes)if(!ids.has(id)){if(selectedFactory===id)closeInspector();node.cancelMove?.();node.element.remove();factoryNodes.delete(id);if(source===id)source=null;}
    for(const data of snapshot.factory_nodes||[])if(!factoryNodes.has(data.id))addFactoryNode(data);
    for(const data of snapshot.factory_nodes||[])updateFactoryNode(factoryNodes.get(data.id),data);
    factoryBusy();renderWorkflowRuns();
  }
  function factoryEnd(node,out,port='out'){
    if(!node.factory)return cordEnd(node,out);
    const element=out?(node.outputPorts.get(port)||node.outputPort||node.element):node.inputPort;
    const rect=element.getBoundingClientRect(),origin=board.getBoundingClientRect();
    return {x:(rect.left+rect.width/2-origin.left)/zoom,y:((out?rect.bottom:rect.top)-origin.top)/zoom,side:out?'bottom':'top'};
  }
  function factoryWires() {
    for(const link of snapshot.factory_links||[]){const a=factoryNodes.get(link.source),b=factoryNodes.get(link.target)||nodes.get(link.target);if(a&&b)drawFlowWire(link,'dependency',factoryEnd(a,true),factoryEnd(b,false),true);}
    for(const link of snapshot.factory_flow_links||[]){const a=factoryNodes.get(link.source)||nodes.get(link.source),b=factoryNodes.get(link.target)||nodes.get(link.target);if(a&&b)drawFlowWire(link,'flow',factoryEnd(a,true,link.source_port),factoryEnd(b,false));}
  }
  // Kept outside the promoted native toolbar so execution controls stay visible.
  const workflowBar=el('section',null,'ds-workflow-bar');workflowBar.setAttribute('aria-label','Workflow execution');
  const workflowStart=button('▶ Run workflow','Run workflow',()=>openWorkflowStart());workflowStart.className='ds-primary';
  const workflowPause=button('Pause','Pause workflow',()=>controlWorkflow('pause'));
  const workflowResume=button('Resume','Resume workflow',()=>controlWorkflow('resume'));
  const workflowStop=button('Stop','Stop workflow',()=>controlWorkflow('stop'));
  const workflowStatus=el('span','Connect operations, then run.','ds-workflow-status');workflowStatus.setAttribute('role','status');
  const workflowHistory=button('Runs','Show workflow runs',()=>{runPanel.hidden=!runPanel.hidden;if(!runPanel.hidden){closeInspector();renderWorkflowRuns();runClose.focus();}});
  workflowBar.append(workflowStart,workflowPause,workflowResume,workflowStop,workflowStatus,workflowHistory);page.insertBefore(workflowBar,canvas);
  const runPanel=el('aside',null,'ds-workflow-runs');runPanel.hidden=true;runPanel.setAttribute('aria-label','Workflow runs');
  const runClose=button('Close','Close workflow runs',()=>{runPanel.hidden=true;workflowHistory.focus();});const runHead=el('header');runHead.append(el('h2','Workflow runs'),runClose);
  const runBody=el('div',null,'ds-run-body');runPanel.append(runHead,el('p','Stop prevents the next dispatch. Work already sent to a terminal may continue.','ds-run-stop-note'),runBody);page.append(runPanel);
  const decisionDrafts=new Map();let runRenderSignature='';
  function updateWorkflowControls(){
    const run=activeWorkflow(),locked=pending||uncertain||!!snapshot.factory_error;
    // A native-terminal-only board has no executable workflow. Reclaim that
    // row until a Workflow terminal, instruction node, or recorded run exists.
    workflowBar.hidden=nodes.size>0&&![...nodes.values()].some(n=>automatic(n.data))&&!factoryNodes.size&&!(snapshot.factory_workflow_runs||[]).length;
    workflowStart.disabled=locked||!!run||!([...nodes.values()].some(workflowReady)||[...factoryNodes.values()].some(n=>n.data.kind!=='note'));
    workflowPause.hidden=!run||run.state==='paused'||run.state==='uncertain';workflowResume.hidden=!run||run.state!=='paused';workflowStop.hidden=!run;
    workflowPause.disabled=workflowResume.disabled=workflowStop.disabled=locked;
    const current=run?.activations?.at(-1);
    workflowStatus.textContent=run?`Run ${run.state}${current?' · '+vertexName(current.vertex):''} · ${run.activations?.length||0} steps`:(snapshot.factory_workflow_runs||[]).length?'Last run: '+snapshot.factory_workflow_runs.at(-1).state:'Connect operations, then run.';
    for(const control of runBody.querySelectorAll('button'))control.disabled=locked||!run||run.state!=='waiting';
    const latest=run||(snapshot.factory_workflow_runs||[]).at(-1),states=new Map();
    for(const activation of latest?.activations||[]){states.set(activation.vertex,activation.state);if(activation.terminal_id)states.set(activation.terminal_id,activation.state);}
    for(const [id,node] of [...nodes,...factoryNodes]){
      const state=states.get(id)||'';node.element.dataset.workflowState=state;
      if(node.factory)node.kindLabel.textContent=operationName(node.data.kind)+(node.dirty?' · unsaved':'')+(state?' · workflow '+state:' · '+(node.data.status||'draft'));
    }
  }
  async function controlWorkflow(command){
    const run=activeWorkflow();if(!run)return;
    await mutate({action:'factory_workflow_control',run_id:run.id,command,revision:snapshot.factory_revision},command==='stop'?'Workflow stopped. Already dispatched terminal work may continue.':'Workflow '+(command==='pause'?'paused.':'resumed.'),true);
  }
  function openWorkflowStart(){
    const dialog=makeDialog('Run workflow','ds-run-dialog',()=>workflowStart),entry=select('Start at'),input=el('textarea');input.rows=5;input.setAttribute('aria-label','Initial input');
    const choices=[...nodes.values()].filter(workflowReady).map(n=>[n.data.id,n.data.title+' · Workflow terminal']);
    choices.push(...[...factoryNodes.values()].filter(n=>n.data.kind!=='note').map(n=>[n.data.id,n.data.title+' · '+operationName(n.data.kind)]));replaceOptions(entry,[['','Choose a starting step…'],...choices],'');
    const status=el('p','','ds-dialog-status');status.setAttribute('role','status');const revision=snapshot.factory_revision,workspace=snapshot.workspace,runId='run-'+(window.crypto?.randomUUID?.()||Date.now().toString(36)+'-'+Math.random().toString(36).slice(2));
    const start=button('Start run','Start workflow run',async()=>{
      if(!entry.value){status.textContent='Choose a starting terminal or operation.';return;}
      if(workspace!==snapshot.workspace){status.textContent='The workspace changed. Close this form and start from the current workspace.';return;}
      start.disabled=true;
      const ok=await mutate({action:'factory_workflow_start',run_id:runId,start:entry.value,input:input.value,max_activations:64,revision},'Workflow started.',true);
      if(ok){dialog.close();runPanel.hidden=false;closeInspector();renderWorkflowRuns();runClose.focus();}else{status.textContent=feedback.textContent+' Your input is kept. Sync before trying again; an uncertain run is never replayed automatically.';start.disabled=uncertain||!!activeWorkflow();}
    });start.className='ds-primary';
    dialog.append(el('p','Follow the connected branches using existing Workflow sessions. Native CLI terminals and notes do not run automatically. One run at a time, up to 64 activations.'),labeled('Start at',entry),labeled('Initial input',input),status,start,button('Cancel','Cancel workflow run',()=>dialog.close()));dialog.addEventListener('close',()=>dialog.remove());page.append(dialog);dialog.showModal();entry.focus();
  }
  function renderWorkflowRuns(){
    const runs=snapshot.factory_workflow_runs||[],signature=JSON.stringify(runs);
    if(signature===runRenderSignature){updateWorkflowControls();return;}runRenderSignature=signature;
    const focused=document.activeElement?.dataset.decisionKey,selection=focused?document.activeElement.selectionStart:null;
    runBody.replaceChildren();
    if(!runs.length)runBody.append(el('p','No runs yet. Connect a flow, then choose Run workflow.'));
    for(const run of [...runs].reverse()){
      const frozen=run.graph_snapshot||{nodes:[],terminals:[]},savedVertices=[...frozen.nodes,...frozen.terminals],runName=id=>savedVertices.find(n=>n.id===id)?.title||vertexName(id);
      const section=el('section',null,'ds-run-record');section.dataset.runId=run.id;section.append(el('h3',runName(run.start)+' · '+run.state));
      const settings=el('details');settings.append(el('summary','Settings used for this run'),el('pre',JSON.stringify(frozen,null,2)));section.append(settings);
      const context=el('details');context.append(el('summary','Initial input'),el('pre',run.input||'(empty)'));section.append(context);
      if(run.error){const alert=el('p',run.error,'ds-run-error');alert.setAttribute('role','alert');section.append(alert);}
      for(const activation of run.activations||[]){
        const item=el('section',null,'ds-activation');item.dataset.activationId=activation.id;item.append(el('h4',runName(activation.vertex)+' · '+activation.state+(activation.chosen_port?' · '+portLabel(activation.chosen_port):'')));
        const evidence=el('details');evidence.append(el('summary','Input and output'),el('h5','Input'),el('pre',activation.input||'(empty)'),el('h5','Output'),el('pre',activation.output||'(none yet)'));item.append(evidence);
        if(activation.error)item.append(el('p',activation.error,'ds-run-error'));
        if(activation.state==='waiting'&&frozen.nodes.find(n=>n.id===activation.vertex)?.kind==='approval'){
          const key=run.id+':'+activation.id,response=el('textarea');response.rows=3;response.dataset.decisionKey=key;response.setAttribute('aria-label','Response for '+runName(activation.vertex));response.value=decisionDrafts.get(key)||'';response.oninput=()=>decisionDrafts.set(key,response.value);
          const status=el('p','','ds-dialog-status');status.setAttribute('role','status');const actions=el('div',null,'ds-step-row');
          for(const approved of [true,false])actions.append(button(approved?'Approve':'Reject',(approved?'Approve ':'Reject ')+runName(activation.vertex),async()=>{
            const current=(snapshot.factory_workflow_runs||[]).find(r=>r.id===run.id),step=current?.activations?.find(a=>a.id===activation.id);
            if(current?.state!=='waiting'||step?.state!=='waiting'){status.textContent='This decision is no longer waiting. Your response is kept.';return;}
            const ok=await mutate({action:'factory_workflow_decide',run_id:run.id,activation_id:activation.id,approved,...(response.value.trim()?{text:response.value}:{}),revision:snapshot.factory_revision},'Decision recorded.',true);
            if(ok)decisionDrafts.delete(key);else{status.textContent=feedback.textContent+' Your response is kept.';}
          }));item.append(labeled('Response (optional)',response),actions,status);
        }
        section.append(item);
      }
      if(run.output){const output=el('details');output.open=true;output.append(el('summary','Run output'),el('pre',run.output));section.append(output);}
      runBody.append(section);
    }
    if(focused){const target=Array.from(runBody.querySelectorAll('textarea')).find(n=>n.dataset.decisionKey===focused);if(target){target.focus({preventScroll:true});target.setSelectionRange(selection,selection);}}
    updateWorkflowControls();
  }

  function reconcile(data) {
    if(data.workspace && data.workspace!==snapshot.workspace){handoffFlow?.reset();cancelPan();for(const node of [...nodes.values(),...factoryNodes.values()]){node.cancelAvatarDrag?.();node.cancelMove?.();}}
    syncChannelWorkspace(data.workspace||snapshot.workspace||'');
    channelSupported=Array.isArray(data.channel);
    snapshot={channel:data.channel||[],board:data.board||{posts:[],error:''},workspace:data.workspace||snapshot.workspace||'',default_workspace:data.default_workspace??data.workspace??snapshot.default_workspace??'',nodes:data.nodes,links:data.links,factory_nodes:data.factory_nodes||[],factory_links:data.factory_links||[],factory_flow_links:data.factory_flow_links||[],factory_wire_overrides:data.factory_wire_overrides||[],factory_workflow_runs:data.factory_workflow_runs||[],factory_revision:data.factory_revision??0,factory_error:data.factory_error||'',handoffs:data.handoffs||[],receipts:data.receipts||[],groups:data.groups||[],providers:data.providers||snapshot.providers};
    const cameraChanged=cameraWorkspace!==snapshot.workspace;
    if (appearanceWorkspace !== snapshot.workspace) { appearanceWorkspace = snapshot.workspace; setSkin(readAppearance(appearanceKey('skin'))); setTextLayout(readAppearance(appearanceKey('text-layout'))); setDisplayName(readAppearance(appearanceKey('display-name'))); }
    replaceOptions(provider,snapshot.providers.map(p=>[p.key,p.label]),provider.value); profiles(); models(); add.disabled=pending||uncertain||!provider.value;
    const ids=new Set(snapshot.nodes.map(n=>n.id));
    for(const [id,node] of nodes) if(!ids.has(id)){node.cancelMove?.();abortDictation(node);node.sessionDrawer?.dispose();node.activityView?.dispose();node.disposed=true;detachTerminal(node);node.restartDialog?.close();node.observer?.disconnect();node.disposeScrollTracking?.();node.promptProtocol?.dispose();node.promptMarker?.dispose();node.replyHooks?.forEach(hook=>hook.dispose());node.terminal?.dispose();node.cancelAvatarDrag?.();node.avatarAnchor?.remove();node.element.remove();nodes.delete(id);if(maximized===node){maximized=null;page.classList.remove('ds-has-maximized');}if(source===id)source=null;}
    for(const raw of snapshot.nodes) {
      const node=nodes.get(raw.id)||addNode(raw);
      // A connected authenticated socket owns process state; REST snapshots
      // still carry layout and metadata, but may predate its latest event.
      const item=node.transport==='ready'&&node.socket?.readyState===WebSocket.OPEN&&node.processState ? {...raw,state:node.processState} : raw;
      updateTerminalName(node,item);node.data=item;node.title.textContent=item.title||item.provider;updateConnection(node);
      if (node.appearanceKey !== appearanceKey('avatar',node)) setCharacter(node,readAppearance(appearanceKey('avatar',node)));
      updateFooter(node); if(item.error&&!node.inputBlockedNote)node.note.textContent=item.error;
      node.agents.replaceChildren();for(const agent of item.agents||[]){const li=el('li',typeof agent==='string'?agent:`${agent.name||agent.id||'Agent'} · ${agent.state||agent.status||'working'}`);node.agents.append(li);}node.agents.hidden=!node.agents.children.length;
      if(!node.editing&&!node.maximized)layout(node,item.layout);
    }
    reconcileFactory();
    tileButton.disabled=pending||tiling||uncertain||nodes.size<2; empty.hidden=nodes.size+factoryNodes.size>0; markSource();dimensions();wires();
    for(const node of nodes.values())readMode(node);
    const choices=snapshot.nodes.filter(n=>automatic(n)&&linked(n)).map(n=>[n.id,receiverLabel(n)]);replaceOptions(targets,choices);replaceOptions(synthesis,[['','Choose collector…'],...choices],synthesis.value);updateGroup();
    linksList.replaceChildren();
    if(!snapshot.links.length)linksList.append(el('p','No connections yet. Choose Out on a terminal, then In on its receiver.'));
    for(const link of snapshot.links){const row=el('div',null,'ds-link-row'),reserved=wireReserved(link.id);row.append(el('span',`${vertexName(link.source)} → ${vertexName(link.target)}${reserved?' · Managed by workflow; direct delivery reserved':!automatic(nodes.get(link.target)?.data)?' · native receiver: link inbox':!automatic(nodes.get(link.source)?.data)?' · native sender: link tools':link.auto_forward?' · automatic':''}`));const action=reserved?button('Restore direct connection','Restore direct connection '+link.id,()=>mutate({action:'factory_restore_wire',legacy_id:link.id,revision:snapshot.factory_revision},'Direct connection restored. Replacement flow links removed.',true)):button('Unlink','Unlink '+link.id,()=>mutate({action:'unlink',id:link.id},'Connection removed.'));action.disabled=pending||uncertain||!!activeWorkflow();row.append(action);linksList.append(row);}
    receipts.replaceChildren();
    if(!snapshot.receipts.length)receipts.append(el('p','No deliveries yet. Prompts and linked handoffs will appear here.'));
    for(const group of snapshot.groups||[]) receipts.append(el('p',`Group · ${group.state} · ${group.error||`${group.messages?.length||0} researchers → ${nodes.get(group.synthesis_target)?.title.textContent||group.synthesis_target}`}`));
    for(const receipt of snapshot.receipts.slice(-30).reverse()) {const route=receipt.target ? `${nodes.get(receipt.source)?.title.textContent||receipt.source||'You'} → ${nodes.get(receipt.target)?.title.textContent||receipt.target} · ` : '';receipts.append(el('p',`${route}${receipt.state||receipt.status||'recorded'} · ${receipt.error||receipt.routing_error||receipt.message||receipt.summary||receipt.id||'Delivery recorded'}`));
      if(receipt.result){const answer=el('details');answer.append(el('summary','Read response'+(receipt.result_truncated?' (truncated)':'')),el('pre',receipt.result));receipts.append(answer);}}
    if(cameraChanged){cameraWorkspace=snapshot.workspace;cameraFloor={width:0,height:0};let camera=null;try{camera=JSON.parse(readAppearance(cameraKey()));}catch{}setZoom(Number.isFinite(camera?.zoom)?camera.zoom:1,undefined,undefined,false,true);viewport.scrollTo(Number.isFinite(camera?.x)?Math.max(0,camera.x*zoom):0,Number.isFinite(camera?.y)?Math.max(0,camera.y*zoom):0);}
    renderChannel();handoffFlow?.update(snapshot);
  }
  function view() {page.hidden=!live();if(!live()){for(const dialog of page.querySelectorAll('dialog[open]'))dialog.close();handoffFlow?.reset();openSessionNode?.sessionDrawer?.setOpen(false,false);cancelPan();for(const node of [...nodes.values(),...factoryNodes.values()]){node.cancelAvatarDrag?.();node.cancelMove?.();}}for(const node of nodes.values())updateTextLayout(node);if(live()){refresh();requestAnimationFrame(()=>{dimensions();for(const node of nodes.values())fit(node);});}else{for(const node of nodes.values())abortDictation(node);}}
  new MutationObserver(view).observe(root,{attributes:true,attributeFilter:['data-dream-view']});
  window.addEventListener('resize',()=>{if(maximized)layout(maximized,{x:6,y:6,width:viewport.clientWidth-12,height:viewport.clientHeight-12});dimensions();for(const node of nodes.values())fit(node);});
  new ResizeObserver(() => { if(maximized)layout(maximized,{x:6,y:6,width:viewport.clientWidth-12,height:viewport.clientHeight-12}); else dimensions(); }).observe(viewport);
  page.addEventListener('keydown',e=>{if(e.key!=='Escape')return;if(source){source=null;markSource();message('Connection selection cancelled.');}else if(!activity.hidden){setChannelOpen(false);}});
  setInterval(()=>{if(live()&&!pending)refresh();},4000);
  window.addEventListener('beforeunload',()=>{handoffFlow?.dispose();for(const n of nodes.values()){abortDictation(n);n.sessionDrawer?.dispose();n.activityView?.dispose();n.disposed=true;detachTerminal(n);}});
  view();
})();
