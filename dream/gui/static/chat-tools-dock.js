/* One adjustable home for Chat tools. Configuring an agent never runs it. */
(() => {
  'use strict';
  if(!COMPANION) return;
  const $=id=>document.getElementById(id),root=document.documentElement,body=document.body;
  const split=document.querySelector('.split'),main=$('main'),footer=document.querySelector('body>footer'),toggle=$('cw-tools-toggle');
  if(!split||!main||!footer||!toggle)return;
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
  const button=(text,fn)=>{const n=el('button',text);n.type='button';n.onclick=fn;return n;};
  const dock=el('aside',undefined,'chat-tools-dock');dock.id='chat-tools-dock';dock.hidden=true;dock.setAttribute('aria-label','Chat tools');
  const edge=el('div',undefined,'ct-resize');edge.tabIndex=0;edge.setAttribute('role','separator');edge.setAttribute('aria-orientation','vertical');edge.setAttribute('aria-label','Resize tools panel');
  const header=el('div',undefined,'ct-header'),title=el('h2','Workspace tools'),closeButton=button('×',()=>close());closeButton.setAttribute('aria-label','Collapse tools');closeButton.className='ct-close';
  // DREAM-780: New chat sits in the header beside the title, a quiet button; the tab strip follows directly.
  const fresh=button('New chat',()=>{close(false);$('studio-new')?.click();});fresh.className='ct-new';
  header.append(title,fresh,closeButton);const tabs=el('div',undefined,'ct-tabs');tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','Workspace tools');
  const content=el('div',undefined,'ct-content');content.id='ct-content';content.setAttribute('role','tabpanel');
  dock.append(edge,header,tabs,content);split.append(dock);
  // DREAM-780 (owner: [feedback]): 520 wide unless he dragged it. A saved 430 is the old default written
  // by the double-click reset, not a width he chose, so it follows the new default too.
  const DEFAULT_WIDTH=520;
  const tabButtons=new Map(), borrowed=new Map(), registered=new Map();let current='agents',width=DEFAULT_WIDTH,refreshTimer=null,opening=false;
  try{const v=Number(localStorage.getItem('dream.tools.width'));if(v>=320&&v!==430)width=v;}catch{}
  const names=[['agents','Dream Agents'],['optimizer','Prompt optimizer'],['design','Design'],['checkpoints','Checkpoints'],['metrics','Metrics']];
  for(const [key,label] of names){const b=button(label,()=>open(key));b.id='ct-tab-'+key;b.setAttribute('role','tab');b.setAttribute('aria-controls','ct-content');b.setAttribute('aria-selected','false');b.tabIndex=-1;tabs.append(b);tabButtons.set(key,b);}
  tabs.addEventListener('keydown',e=>{const list=[...tabButtons.values()],i=list.indexOf(document.activeElement);if(i<0)return;let n;if(e.key==='ArrowRight')n=(i+1)%list.length;else if(e.key==='ArrowLeft')n=(i+list.length-1)%list.length;else if(e.key==='Home')n=0;else if(e.key==='End')n=list.length-1;else return;e.preventDefault();list[n].click();list[n].focus();});
  function setWidth(value,persist=false){width=Math.max(320,Math.min(value,Math.max(320,split.clientWidth-420)));dock.style.setProperty('--ct-width',width+'px');edge.setAttribute('aria-valuemin','320');edge.setAttribute('aria-valuemax',String(Math.max(320,split.clientWidth-420)));edge.setAttribute('aria-valuenow',String(Math.round(width)));if(persist)try{localStorage.setItem('dream.tools.width',String(width));}catch{}measure();}
  edge.onpointerdown=e=>{if(e.button)return;e.preventDefault();edge.setPointerCapture(e.pointerId);const right=dock.getBoundingClientRect().right;edge.onpointermove=v=>setWidth(right-v.clientX);const end=()=>{edge.onpointermove=null;edge.onpointerup=null;edge.onpointercancel=null;setWidth(width,true);};edge.onpointerup=end;edge.onpointercancel=end;};
  edge.onkeydown=e=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;e.preventDefault();setWidth(e.key==='Home'?320:e.key==='End'?split.clientWidth-420:width+(e.key==='ArrowLeft'?1:-1)*(e.shiftKey?64:16),true);};
  edge.ondblclick=()=>setWidth(DEFAULT_WIDTH,true);
  let frame=0;
  function measure(){if(frame)return;frame=requestAnimationFrame(()=>{frame=0;if(dock.hidden||!['chat','nested'].includes(root.dataset.dreamView))return;const m=main.getBoundingClientRect(),s=split.getBoundingClientRect();body.style.setProperty('--ct-footer-right',Math.max(0,s.right-m.right)+'px');dock.style.setProperty('--ct-footer-height',footer.getBoundingClientRect().height+'px');});}
  const geometry=new ResizeObserver(measure);geometry.observe(main);geometry.observe(footer);window.addEventListener('resize',()=>setWidth(width));
  function take(node){if(!node)return;borrowed.set(node,{parent:node.parentNode,next:node.nextSibling});node.classList.add('ct-borrowed');content.append(node);}
  function release(){clearTimeout(refreshTimer);refreshTimer=null;for(const [n,home]of borrowed){if(n.id==='dream-prompt-optimizer')window.PromptOptimizer?.hide(false);if(n.id==='rail')n.classList.add('hide');if(n.tagName==='DIALOG')n.removeAttribute('open');n.classList.remove('ct-borrowed');if(home.parent)home.parent.insertBefore(n,home.next?.parentNode===home.parent?home.next:null);else n.remove();}borrowed.clear();content.replaceChildren();}
  let previousMainInert=main.inert,previousNestedInert=false;const overlay=matchMedia('(max-width:900px)');
  function syncOverlay(){main.inert=!dock.hidden&&overlay.matches?true:previousMainInert;const nested=$('dream-nested-page');if(nested)nested.inert=!dock.hidden&&root.dataset.dreamView==='nested'?true:previousNestedInert;}
  overlay.addEventListener('change',syncOverlay);
  function close(focus=true){release();dock.hidden=true;syncOverlay();body.classList.remove('chat-tools-open');body.style.removeProperty('--ct-footer-right');toggle.setAttribute('aria-expanded','false');window.dispatchEvent(new CustomEvent('dream:tools-tab',{detail:{key:current,visible:false}}));if(focus)toggle.focus();}
  function open(key='agents',options={}){if(opening)return;const firstOpen=dock.hidden;if(firstOpen){previousMainInert=main.inert;previousNestedInert=$('dream-nested-page')?.inert||false;}opening=true;try{
    if(!tabButtons.has(key))key='agents';release();current=key;dock.hidden=false;body.classList.add('chat-tools-open');body.classList.remove('cn-column');body.style.removeProperty('--cn-foot-w');body.style.removeProperty('--cn-foot-h');toggle.setAttribute('aria-expanded','true');
    // Other drawers retain their own controls; only one right-hand task panel is visible.
    window.PromptOptimizer?.hide(false);$('rail')?.classList.add('hide');if(!$('dream-understand')?.hidden)window.DreamUnderstand?.close?.();
    for(const [id,b]of tabButtons){b.setAttribute('aria-selected',String(id===key));b.tabIndex=id===key?0:-1;}content.setAttribute('aria-labelledby','ct-tab-'+key);
    setWidth(width);syncOverlay();
    if(key==='agents'){take(agents);loadAgents(options);}
    else if(key==='optimizer'){take($('dream-prompt-optimizer'));window.PromptOptimizer?.show();}
    else if(registered.has(key)){const entry=registered.get(key);take(entry.element);entry.onOpen?.(options);}
    else{const rail=$('rail');take(rail);rail?.classList.remove('hide');$('tab-'+({checkpoints:'undo',design:'design',metrics:'metrics'}[key]))?.click();}
    window.dispatchEvent(new CustomEvent('dream:tools-tab',{detail:{key,visible:true}}));
    if(firstOpen)tabButtons.get(key)?.focus();
  }finally{opening=false;}}
  toggle.onclick=()=>dock.hidden?open(current):close();
  dock.addEventListener('keydown',e=>{if(e.key==='Escape'){e.preventDefault();e.stopPropagation();close();}});
  for(const id of ['po-close'])$(id)?.addEventListener('click',()=>{if(dock.contains($(id)))close();});
  new MutationObserver(()=>{if(!['chat','nested'].includes(root.dataset.dreamView)&&!dock.hidden)close(false);else{syncOverlay();measure();}}).observe(root,{attributes:true,attributeFilter:['data-dream-view']});
  function register(key,{label,element,onOpen}={}){
    if(!/^[a-z][a-z0-9-]*$/.test(key)||tabButtons.has(key)||!(element instanceof HTMLElement))return false;
    const b=button(label||key,()=>open(key));b.id='ct-tab-'+key;b.setAttribute('role','tab');b.setAttribute('aria-controls','ct-content');b.setAttribute('aria-selected','false');b.tabIndex=-1;
    registered.set(key,{element,onOpen});tabButtons.set(key,b);tabs.append(b);return true;
  }
  window.DreamToolsDock={open,close,register,toggle:()=>dock.hidden?open(current):close()};

  // ---- Dream Agents (rebuilt 2026-11-15 for the owner: [feedback]). You pick a provider, a model and an effort, type a prompt and Send; it runs the built-in
  // general-purpose agent. Its live feed uses the main chat's rows (chat-workbench.js renderDetails). No roles,
  // templates, instructions or triggers here.
  // DREAM-780 (owner: [feedback]): the launcher now starts a SAVED agent. Agent picks which one (General
  // purpose unless he chose another); "Agent's model" runs it on the model saved with it, and a provider pill picks
  // another model for this one launch. The agents themselves are built on the Agents page ("Edit agents"). ----
  const agents=el('section',undefined,'ct-agents');agents.id='ct-agents';
  const launchForm=el('form',undefined,'ct-launch');launchForm.setAttribute('aria-label','Start an agent');
  const agentPick=el('select');agentPick.id='ct-agent-pick';
  const agentLabel=el('label','Agent');agentLabel.htmlFor=agentPick.id;
  const editAgents=button('Edit agents',()=>{close(false);window.DreamWorkspace?.navigate('agents');});editAgents.className='ct-link';editAgents.id='ct-edit-agents';
  const agentHead=el('div',undefined,'ct-field-head');agentHead.append(agentLabel,editAgents);
  const agentAbout=el('p',undefined,'ct-quiet');agentAbout.id='ct-agent-about';agentPick.setAttribute('aria-describedby',agentAbout.id);
  const agentField=el('div',undefined,'ct-field');agentField.append(agentHead,agentPick,agentAbout);
  const providerCaption=el('span','Run on','ct-caption');
  const providerBar=el('div',undefined,'ct-providers');providerBar.setAttribute('role','group');providerBar.setAttribute('aria-label','Provider');
  const runsOn=el('p',undefined,'ct-quiet');runsOn.id='ct-runs-on';
  const modelInput=el('input');modelInput.id='ct-agent-model';modelInput.setAttribute('aria-label','Model');modelInput.maxLength=256;modelInput.placeholder='Provider default';
  const effortSel=el('select');effortSel.id='ct-agent-effort';effortSel.setAttribute('aria-label','Reasoning effort');
  const modelLabel=el('label','Model');modelLabel.htmlFor=modelInput.id;modelLabel.append(modelInput);
  const effortLabel=el('label','Effort');effortLabel.htmlFor=effortSel.id;effortLabel.append(effortSel);
  const modelRow=el('div',undefined,'ct-launch-row');modelRow.append(modelLabel,effortLabel);
  const modelHost=el('div',undefined,'ct-model-host');
  const providerField=el('div',undefined,'ct-field');providerField.append(providerCaption,providerBar,runsOn,modelRow,modelHost);
  const prompt=el('textarea');prompt.id='ct-agent-prompt';prompt.setAttribute('aria-label','Prompt for this agent');prompt.required=true;prompt.rows=3;prompt.maxLength=24000;prompt.placeholder='What should this agent do?';
  const promptLabel=el('label','Task');promptLabel.htmlFor=prompt.id;
  const promptField=el('div',undefined,'ct-field');promptField.append(promptLabel,prompt);
  const send=el('button','Send to agent');send.type='submit';send.className='ct-send';
  const launchStatus=el('p',undefined,'cw-feedback');launchStatus.setAttribute('role','status');
  const launchFoot=el('div',undefined,'ct-launch-foot');launchFoot.append(launchStatus,send);
  const launchAccounts=button('Open accounts',()=>window.DreamAccounts?.open());launchAccounts.hidden=true;launchAccounts.className='ct-accounts';
  launchForm.append(agentField,providerField,promptField,launchFoot,launchAccounts);
  // Running / finished agents in this conversation: pick one to show its feed, or stop it.
  const roster=el('section',undefined,'ct-roster'),rosterHead=el('div',undefined,'ct-roster-head'),rosterTitle=el('h3','Agents in this conversation'),rosterStopAll=button('Stop all',()=>stopAllHelpers()),rosterSummary=el('p',undefined,'ct-roster-summary'),rosterList=el('div',undefined,'ct-roster-list');
  rosterStopAll.className='ct-roster-stopall';rosterStopAll.hidden=true;rosterStopAll.setAttribute('aria-label','Stop all agents');rosterSummary.setAttribute('role','status');rosterHead.append(rosterTitle,rosterStopAll);roster.append(rosterHead,rosterSummary,rosterList);
  const status=el('p',undefined,'ct-status');status.setAttribute('role','status');
  const runList=el('div',undefined,'ct-runs');runList.setAttribute('aria-label','Agent activity');
  agents.append(launchForm,roster,status,runList);

  const agentTransport=key=>['copilot','openai','xai'].includes(window.DreamModelCatalog.canonical(key))?'shared':'native';
  // selectedProvider '' is the "Agent's model" pill: the launch then carries no provider, model or effort.
  let snapshot=null,selectedProvider='',selectedAgent='',launchBusy=false,loadSequence=0,catalog=null,providerSig='',agentSig='',boundProvider='',choiceRestored=false;
  const AGENT_KEY='dream.tools.agent',PILL_KEY='dream.tools.agentModel';
  const recall=key=>{try{return localStorage.getItem(key);}catch{return null;}},remember=(key,value)=>{try{localStorage.setItem(key,value);}catch{}};
  const sessionId=()=>window.DREAM_SESSION?.session_id||'';
  async function request(payload){const sid=sessionId(),controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);try{const r=await fetch('/api/dream-agents',{method:payload?'POST':'GET',headers:{'X-Dream-Token':TOKEN,...(payload?{'Content-Type':'application/json'}:{})},body:payload?JSON.stringify(payload):undefined,cache:'no-store',signal:controller.signal});const d=await r.json();if(sid!==sessionId())throw new Error('The session changed. Open agents again.');if(!r.ok||d.ok===false)throw new Error(d.error||'Agents are unavailable.');return payload?d.result:d;}finally{clearTimeout(timer);}}
  function catalogReady(){if(!catalog)catalog=window.DreamModelCatalog.bind({model:modelInput,effort:effortSel,provider:()=>selectedProvider,transport:()=>agentTransport(selectedProvider),host:modelHost,scope:sessionId});return catalog;}
  const providerChoice=key=>snapshot?.choices?.find(c=>c.key===key);
  const definitions=()=>Array.isArray(snapshot?.definitions)?snapshot.definitions:[];
  const currentAgent=()=>definitions().find(d=>d.id===selectedAgent)||null;
  // The quiet lines under Agent and Run on. Both keep one line of room, so choosing never moves the form.
  function describeChoice(){
    const agent=currentAgent(),own=!selectedProvider,trouble=agent&&snapshot?.definition_problems?.[agent.id];
    agentAbout.textContent=agent?(trouble||agent.description||''):snapshot?'No saved agents. Add one with Edit agents.':'';agentAbout.title=agentAbout.textContent;agentAbout.dataset.problem=String(!!trouble);
    runsOn.hidden=!own;modelRow.hidden=own;modelHost.hidden=own;
    // A hidden model picker must not hold the form back: a disabled control is not checked.
    modelInput.disabled=own;effortSel.disabled=own;
    const saved=agent?.provider?[providerChoice(agent.provider)?.label||agent.provider,agent.model||null,agent.effort?agent.effort+' effort':null].filter(Boolean).join(' · '):'';
    runsOn.textContent=!agent?'':saved?'Runs on '+saved:"Runs on the main conversation's model";runsOn.title=runsOn.textContent;
  }
  function updateLaunch(){const choice=providerChoice(selectedProvider);send.disabled=launchBusy||!snapshot?.available||!currentAgent()||(!!selectedProvider&&choice?.available===false);for(const b of providerBar.children)b.setAttribute('aria-pressed',String(b.dataset.provider===selectedProvider));}
  function providerPill(key,label,logo){const b=button('',()=>pickProvider(key));b.className='ct-provider-pill';b.dataset.provider=key;b.title=label;if(logo){const img=el('img');img.src=logo;img.alt='';b.append(img);}b.append(el('span',label));return b;}
  function renderAgents(){
    const list=definitions();
    if(!list.some(d=>d.id===selectedAgent)){const saved=recall(AGENT_KEY);selectedAgent=(list.find(d=>d.id===saved)||list.find(d=>d.id==='general-purpose')||list[0])?.id||'';}
    const sig=JSON.stringify(list.map(d=>[d.id,d.name]));
    if(sig!==agentSig){agentSig=sig;agentPick.replaceChildren();if(!list.length){const none=el('option','No saved agents');none.value='';agentPick.append(none);}for(const d of list){const o=el('option',d.name||d.id);o.value=d.id;agentPick.append(o);}}
    agentPick.value=selectedAgent;agentPick.disabled=!list.length;
  }
  agentPick.onchange=()=>{selectedAgent=agentPick.value;remember(AGENT_KEY,selectedAgent);describeChoice();updateLaunch();};
  function restoreChoice(data){if(choiceRestored)return;choiceRestored=true;const saved=recall(PILL_KEY);if(saved&&(data.choices||[]).some(c=>c.key===saved&&c.available!==false))selectedProvider=saved;}
  function renderProviders(){
    const choices=snapshot?.choices||[];
    if(selectedProvider&&!choices.some(c=>c.key===selectedProvider))selectedProvider='';
    const sig=JSON.stringify(choices.map(c=>[c.key,c.label,c.available]));
    if(sig!==providerSig){providerSig=sig;providerBar.replaceChildren(providerPill('',"Agent's model"));
      for(const choice of choices){const b=providerPill(choice.key,choice.label||choice.key,helpers()?.logo(choice.key));b.disabled=choice.available===false&&choice.key!==selectedProvider;providerBar.append(b);}}
    if(selectedProvider&&selectedProvider!==boundProvider){boundProvider=selectedProvider;catalogReady().sync('');}
    renderAgents();describeChoice();updateLaunch();
  }
  // Another provider starts from its own default model: the last provider's model is not carried over.
  function pickProvider(key){if(key===selectedProvider)return;selectedProvider=key;remember(PILL_KEY,key);modelInput.value='';effortSel.value='';describeChoice();if(key){boundProvider=key;catalogReady().sync('');}updateLaunch();}
  function accept(data){const prior=new Map((snapshot?.runs||[]).map(r=>[r.run_id,r]));data.runs=(data.runs||[]).map(r=>{const old=prior.get(r.run_id);return old&&Number.isFinite(old.revision)&&(!Number.isFinite(r.revision)||old.revision>r.revision)?old:r;});restoreChoice(data);snapshot=data;renderProviders();renderRuns();}
  async function loadAgents(options={}){const seq=++loadSequence;status.textContent='Opening agents…';try{const data=await request();if(seq!==loadSequence)return;restoreChoice(data);if(options.provider&&(data.choices||[]).some(c=>c.key===options.provider))selectedProvider=options.provider;accept(data);if(options.draft)prompt.value=String(options.draft).slice(0,24000);if(options.run){focusPending=options.run;renderRuns();content.scrollTop=content.scrollHeight;}status.textContent='';if(options.draft||options.provider)prompt.focus();schedule();}catch(e){if(seq!==loadSequence)return;status.textContent=e.message;}}
  function schedule(){clearTimeout(refreshTimer);if(dock.hidden||current!=='agents')return;refreshTimer=setTimeout(async()=>{try{accept(await request());}catch(e){status.textContent='Status unavailable: '+e.message;}schedule();},4000);}
  const tell=(text,error=false)=>{launchStatus.textContent=text;launchStatus.dataset.error=String(error);};
  launchForm.onsubmit=async e=>{e.preventDefault();const agent=currentAgent();if(send.disabled||!agent||!prompt.value.trim()||(selectedProvider&&!catalogReady().valid())||!launchForm.reportValidity())return;launchBusy=true;launchAccounts.hidden=true;updateLaunch();
    // A saved agent, by id. Its own model unless a provider pill is chosen: then that model, for this launch only.
    const payload={action:'launch_agent',id:agent.id,session_id:sessionId(),request_id:crypto.randomUUID().replaceAll('-',''),prompt:prompt.value.trim()};
    if(selectedProvider)Object.assign(payload,{provider:selectedProvider,model:modelInput.value.trim(),effort:effortSel.value||null});
    try{const known=new Set(sessionRuns().map(r=>r.run_id)),data=await request(payload);accept(data);const started=sessionRuns().find(r=>!known.has(r.run_id));if(started){focusId=started.run_id;renderRuns();content.scrollTop=content.scrollHeight;}tell('Agent started. Its activity is below.');prompt.value='';}catch(error){launchAccounts.hidden=!/(auth|sign.?in|token.*expir|401|credential)/i.test(error.message||'');tell(error.message||'Could not start the agent.',true);}finally{launchBusy=false;updateLaunch();if(!dock.hidden&&current==='agents')prompt.focus();}};

  const runViews=new Map(),rosterRows=new Map();let focusId=null,focusPending=null;
  const helpers=()=>window.DreamAgentRuns;
  function sessionRuns(){return (snapshot?.runs||[]).filter(r=>r.session_id===sessionId());}
  const runName=r=>r.name||r.role_id||'Agent';
  async function stopRun(r){try{await request({action:'stop',run_id:r.run_id,session_id:r.session_id});}catch(e){status.textContent='Stop was not confirmed: '+e.message;}}
  async function stopHelper(r,control){if(control)control.disabled=true;try{if(r.state==='armed')await stopRun(r);else await helpers().stop(r);}catch(e){status.textContent='Stop was not confirmed: '+e.message;}finally{if(control)control.disabled=false;}}
  async function stopAllHelpers(){rosterStopAll.disabled=true;try{for(const r of sessionRuns().filter(r=>helpers()?.active(r)))await stopHelper(r);}finally{rosterStopAll.disabled=false;}}
  function renderRoster(list){
    const api=helpers(),present=new Set();let working=0,needs=0,done=0;
    for(const r of list){present.add(r.run_id);let row=rosterRows.get(r.run_id);
      if(!row){const id=r.run_id,wrap=el('div',undefined,'ct-roster-row'),pick=button('',()=>{focusId=id;renderRuns();content.scrollTop=content.scrollHeight;}),img=el('img'),text=el('span',undefined,'ct-roster-text'),name=el('strong'),sub=el('span',undefined,'ct-roster-sub'),state=el('span',undefined,'ct-roster-status'),stop=button('Stop',()=>{const now=sessionRuns().find(x=>x.run_id===id);if(now)stopHelper(now,stop);});
        pick.className='ct-roster-pick';stop.className='ct-roster-stop';img.alt='';text.append(name,sub);pick.append(img,text,state);wrap.append(pick,stop);rosterList.prepend(wrap);row={wrap,pick,img,name,sub,state,stop};rosterRows.set(id,row);}
      const live=!!api?.active(r),attention=!!api?.needsYou(r),a=live?api.activity(r):null,src=api?.logo(r.provider)||'';
      if(attention)needs++;else if(live)working++;else done++;
      if(src){if(row.img.getAttribute('src')!==src)row.img.src=src;row.img.hidden=false;}else row.img.hidden=true;
      const task=String(r.prompt||'').trim().split('\n')[0];
      row.name.textContent=runName(r);row.sub.textContent=task?(task.length>90?task.slice(0,90)+'…':task):(r.model||'Provider default');
      row.state.textContent=(api?.status(r.state)||r.state||'')+(live&&!attention?' · '+a.text:'');
      row.wrap.dataset.state=r.state||'';row.wrap.dataset.live=String(live);row.wrap.dataset.attention=String(attention);row.wrap.dataset.quiet=String(!!a?.quiet&&!attention);row.wrap.dataset.selected=String(r.run_id===focusId);
      row.pick.setAttribute('aria-pressed',String(r.run_id===focusId));row.pick.title=[r.model||'Provider default',Number.isFinite(r.tool_count)?r.tool_count+' steps':null].filter(Boolean).join(' · ');
      row.wrap.style.order=attention?'0':live?'1':'2';row.stop.hidden=!(live||r.state==='armed');row.stop.setAttribute('aria-label','Stop '+runName(r));}
    for(const[id,row]of rosterRows)if(!present.has(id)){row.wrap.remove();rosterRows.delete(id);}
    rosterSummary.textContent=list.length?[working?working+' working':null,needs?needs+' waiting on you':null,done?done+' finished or stopped':null].filter(Boolean).join(' · '):'No agents yet. Start one above.';
    rosterStopAll.hidden=working+needs<2;
  }
  function renderRuns(){
    // One agent's conversation at a time: the roster picks which.
    const list=sessionRuns(),present=new Set(),api=helpers(),stick=content.scrollHeight-content.scrollTop-content.clientHeight<120;
    if(focusPending&&list.some(r=>r.run_id===focusPending)){focusId=focusPending;focusPending=null;}
    if(!list.some(r=>r.run_id===focusId)){const live=list.filter(r=>api?.active(r));focusId=(live.at(-1)||list.at(-1))?.run_id||null;}
    for(const r of list){present.add(r.run_id);let view=runViews.get(r.run_id);if(!view){const row=el('article',undefined,'ct-run'),heading=el('h3'),state=el('p',undefined,'ct-run-state'),box=el('div');row.append(heading,state,box);runList.append(row);view={row,heading,state,content:box};runViews.set(r.run_id,view);}
      view.row.dataset.state=r.state;view.row.hidden=r.run_id!==focusId;view.heading.textContent=runName(r);view.state.textContent=api?.status(r.state)||r.state||'Unreported';
      if(r.state==='armed'){view.armed=true;view.content.replaceChildren(button('Disarm',()=>stopRun(r)));}
      else if(api){if(view.armed){const fresh=el('div');view.content.replaceWith(fresh);view.content=fresh;view.armed=false;}if(!view.row.hidden)api.details(view.content,r,{panel:true});api.render(r);}
    }
    for(const[id,view]of runViews)if(!present.has(id)){view.row.remove();runViews.delete(id);}
    renderRoster(list);
    if(stick&&focusId&&!dock.hidden&&current==='agents')content.scrollTop=content.scrollHeight;
  }
  function receiveRun(row){if(!snapshot||row?.session_id!==sessionId()||!row.run_id)return;snapshot.runs=snapshot.runs||[];const index=snapshot.runs.findIndex(r=>r.run_id===row.run_id);if(index<0)snapshot.runs.push(row);else{const old=snapshot.runs[index];if(Number.isFinite(old.revision)&&(!Number.isFinite(row.revision)||old.revision>row.revision))return;snapshot.runs[index]={...old,...row};}renderRuns();}
  window.addEventListener('dream:event',event=>{if(event.detail?.m?.kind==='session_agent_activity')receiveRun(event.detail.m.data);});
  window.addEventListener('dream:agent-snapshot',event=>receiveRun(event.detail));
  let activeSession=sessionId();
  window.addEventListener('dream:session',()=>{if(sessionId()===activeSession)return;activeSession=sessionId();loadSequence++;snapshot=null;selectedProvider='';boundProvider='';providerSig='';agentSig='';choiceRestored=false;launchBusy=false;tell('');prompt.value='';runList.replaceChildren();runViews.clear();rosterRows.clear();rosterList.replaceChildren();catalog?.invalidate?.();if(!dock.hidden&&current==='agents')loadAgents();});
  providerBar.append(providerPill('',"Agent's model"));describeChoice();updateLaunch();
})();
