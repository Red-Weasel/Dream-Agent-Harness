/* User-owned skills and projects. Opening a page never sends a model prompt. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const node = (tag, text, attrs = {}) => {
    const n = document.createElement(tag);
    if (text !== null) n.textContent = text;
    for (const [key, value] of Object.entries(attrs)) n.setAttribute(key, value);
    return n;
  };
  const button = (text, fn, attrs = {}) => {
    const b = node('button', text, {type:'button', ...attrs}); b.onclick = fn; return b;
  };
  async function api(path, payload) {
    const response = await fetch(path, {method:payload === undefined ? 'GET' : 'POST',
      headers:{'X-Dream-Token':TOKEN, ...(payload === undefined ? {} : {'Content-Type':'application/json'})},
      cache:'no-store', ...(payload === undefined ? {} : {body:JSON.stringify(payload)})});
    let data;
    try { data = await response.json(); }
    catch { throw Error(response.ok ? 'The server returned an invalid response.' : 'Request failed (' + response.status + ')'); }
    if (!response.ok) throw Error(data?.error || 'Request failed (' + response.status + ')');
    return data;
  }
  const pages = {};
  // The list column: search, Show and Sort, count, keyboard hint and rows.
  function sidebar(view, title, key=view, cls='library-sidebar') {
    const aside = node('aside',null,{class:cls,'aria-label':title+' list'});
    const search = node('input',null,{type:'search',placeholder:'Search '+title.toLowerCase(),'aria-label':'Search '+title.toLowerCase()});
    const list = node('div',null,{class:'library-list'});
    const filters=node('div',null,{class:'library-filters'});
    const filter=field(filters,'Show','select',{'aria-label':'Filter '+title.toLowerCase()}),sort=field(filters,'Sort','select',{'aria-label':'Sort '+title.toLowerCase()});
    const choices=view==='skills'?[['all','All skills'],['managed','Your versions'],['installed','Installed originals'],['enabled','Enabled'],['disabled','Disabled'],['plugins','Plugins'],['mcp','MCP servers'],['tools','Tool groups']]:view==='memory'?[['all','All memories'],['current','This project'],['everywhere','Everywhere'],['project','Project notebooks']]:view==='files'?[['workspace','Project folder'],['dream','Dream setup']]:[['all','All projects'],['current','Current workspace'],['conversations','With conversations']];
    for(const [value,label] of choices)filter.append(node('option',label,{value}));
    for(const [value,label] of view==='memory'?[['recent','Recently changed'],['name','Name A–Z']]:[['name','Name A–Z'],['reverse','Name Z–A'],...(view==='projects'?[['conversations','Most conversations']]:[])])sort.append(node('option',label,{value}));
    const count=node('p','',{class:'library-count',role:'status','aria-live':'polite'});
    const hint=node('p','Use ↑ and ↓ to browse, Enter to open.',{class:'library-keyboard-hint',id:'library-'+key+'-keys'});list.setAttribute('aria-describedby',hint.id);
    list.onkeydown=event=>{const items=[...list.querySelectorAll('button:not(.library-assign)')],index=items.indexOf(document.activeElement);if(index<0)return;let next;if(event.key==='ArrowDown')next=Math.min(index+1,items.length-1);else if(event.key==='ArrowUp')next=Math.max(0,index-1);else if(event.key==='Home')next=0;else if(event.key==='End')next=items.length-1;else return;event.preventDefault();items[next]?.focus();};
    search.onkeydown=event=>{if(event.key==='ArrowDown'){event.preventDefault();list.querySelector('button')?.focus();}};
    aside.append(search,filters,count,hint,list);
    return {aside, search, filter, sort, count, list};
  }
  function page(view, title, description) {
    const root = node('section', null, {id:'dream-' + view + '-page', class:'dream-library', 'aria-label':title});
    root.hidden = true;
    const header = node('div', null, {class:'library-heading'}), intro = node('div', null);
    intro.append(node('span','Your workspace',{class:'library-eyebrow'}),node('h1',title),node('p',description));
    const actions = node('div',null,{class:'library-actions'});
    header.append(intro, actions);
    const status = node('p','',{class:'library-status',role:'status','aria-live':'polite'});
    const layout = node('div',null,{class:'library-layout'}), detail = node('div',null,{class:'library-detail'});
    const side = sidebar(view, title);
    layout.append(side.aside,detail);root.append(header,status,layout);document.querySelector('.split').append(root);
    const state = {root, actions, status, ...side, detail, loaded:false};pages[view] = state;
    return state;
  }
  function report(p, text, error = false) { p.status.textContent = text;p.status.dataset.error = String(error); }
  function safe(p, fn) { return async event => {
    event?.preventDefault();const b=event?.currentTarget;
    if (b?.dataset.busy) return;
    if(b){b.dataset.busy='true';if(b.tagName==='BUTTON')b.disabled=true;}
    try { await fn(event); } catch(e) { report(p,e.message,true); }
    finally {if(b){delete b.dataset.busy;if(b.tagName==='BUTTON')b.disabled=false;}}
  }; }
  function field(container, text, tag='input', attrs={}) {
    const label=node('label',text),input=node(tag,null,attrs);label.append(input);container.append(label);return input;
  }
  function empty(p, title, text, action) {
    const box=node('div',null,{class:'library-empty'});box.append(node('h2',title),node('p',text));if(action)box.append(action);p.detail.replaceChildren(box);
  }
  function hide() {++handoffRequest;for(const p of Object.values(pages))p.root.hidden=true;}
  function show(view) {
    const p=pages[view];if(!p)return;
    hide();for(const id of ['dream-home','dream-inspector'])if($(id))$(id).hidden=true;
    document.documentElement.classList.remove('dream-expanded');document.documentElement.dataset.dreamView=view;
    document.querySelectorAll('#dream-nav [aria-current]').forEach(n=>n.removeAttribute('aria-current'));
    $('dream-nav-'+view)?.setAttribute('aria-current','page');p.root.hidden=false;
    document.querySelectorAll('dialog[open]').forEach(d=>d.close());
    if(!p.loaded||view==='projects'||(view==='skills'&&!skillDraft&&!selectedSkill))p.refresh();
  }
  function chatDraft(text) {
    hide();$('studio-interactions')?.click();companion?.compose();
    input.value = input.value ? input.value+'\n\n'+text : text;grow();draftAttachments.save();input.focus();
  }
  window.DreamLibrary = {show,hide};

  // Skills: raw Markdown remains inert and edits stay in the form while navigating.
  const skills=page('skills','Skills','Read the full instructions, make them your own, or build a reusable skill.');
  let skillRows=[], appSkillRows=[], selectedSkill=null, selectedAppSkill=null, skillDraft=false, skillRequest=0, skillSaving=false;
  const removingSkills=new Set();
  skills.actions.append(button('Refresh',safe(skills,()=>skills.refresh())),button('New skill',()=>newSkill(),{class:'primary'}));
  // One shared row owns both cells, so search, wrapping and scrolling cannot misalign them.
  let skillNotes=[],selection=null,selectionBusy=false;
  let skillRefreshBusy=false,skillRefreshRequest=0,selectionEpoch=0,selectionTask=null;
  const selectionPending=()=>selectionBusy||skillRefreshBusy;
  const layout=skills.root.querySelector('.library-layout');
  layout.classList.add('skills-workspace','skills-selection-workspace');
  const workspace=node('div',null,{class:'skills-selection'});
  const controls=node('div',null,{class:'skills-search-toolbar'});
  const headings=node('div',null,{class:'skills-pair skills-column-headings'});
  const allHeading=node('h2','All Skills'),activeHeading=node('h2','Active Skills');
  headings.append(allHeading,activeHeading);
  const help=node('p','Available to this session; instructions load when needed.',{class:'skills-help'});
  const policy=node('p','New sessions start with every enabled skill active. Removing a skill does not erase instructions already read in this conversation.',{class:'skills-help'});
  const count=skills.count;
  const searchLabel=node('label','Search skills');searchLabel.append(skills.search);
  controls.append(searchLabel,skills.aside.querySelector('.library-filters'));
  skills.filter.replaceChildren(...[['all','All skills'],['active','Active skills'],['managed','Your versions'],['installed','Installed originals']].map(([value,label])=>node('option',label,{value})));
  const table=node('div',null,{class:'skills-table'});table.append(headings,skills.list);
  // DREAM-822: read-only session-scoped connected-app skills (never editable or approved here).
  const appSection=node('section',null,{id:'dream-connected-app-skills',class:'skills-app-section',hidden:'','aria-label':'Connected-app skills'});
  const appHeading=node('h2','Connected-app skills');
  const appHelp=node('p','Read-only metadata from apps connected to this session. Opening a skill still follows the normal conversation approval flow.',{class:'skills-help'});
  const appList=node('div',null,{class:'skills-app-list'});
  appSection.append(appHeading,appHelp,appList);
  workspace.append(controls,help,count,skills.aside.querySelector('.library-keyboard-hint'),table,appSection,policy);
  skills.aside.replaceWith(workspace);
  const same=(a,b)=>String(a).toLowerCase()===String(b).toLowerCase();
  const activeNames=()=>new Set((selection?.names||[]).map(n=>n.toLowerCase()));
  const APP_APPROVAL_LABELS={
    local:'Opens without asking (local app)',
    approved_session:'Approved for this conversation',
    approved_system:'Approved on this machine',
    ask_on_open:'Asks before opening',
    ask_each_read:'Asks on every read',
  };
  function renderAppSkillDetail(item){
    const panel=node('article',null,{class:'library-editor skills-app-detail','aria-label':'Connected-app skill metadata'});
    const header=node('div',null,{class:'skills-app-detail-head'});
    header.append(node('h2',item.full_name),node('span','Read-only · Connected app',{class:'skills-app-badge'}));
    panel.append(header);
    panel.append(node('p',item.description||'No description provided by this connected app.',{class:'library-meta'}));
    const facts=node('dl',null,{class:'skill-activity-facts'});
    const files=Array.isArray(item.supporting_files)&&item.supporting_files.length?item.supporting_files.join(', '):'None listed';
    for(const [label,value] of [
      ['Connected app',item.app],
      ['Source',item.remote?'Remote connected app (session-scoped)':'Local connected app (session-scoped)'],
      ['Manifest',item.dynamic?'Dynamic (generated on demand)':'Static manifest'],
      ['Approval',APP_APPROVAL_LABELS[item.approval]||'Asks before opening'],
      ['Supporting files',files],
    ])facts.append(node('dt',label),node('dd',String(value)));
    panel.append(facts);
    if(item.shadowed){
      panel.append(node('p','An installed Dream skill uses this same name and takes precedence over this connected-app skill.',{class:'library-meta'}));
    }
    panel.append(node('p','Connected-app skills cannot be edited or approved from this page. Dream fetches instructions only when you open the skill through the normal conversation approval flow.',{class:'library-meta'}));
    const bar=node('div',null,{class:'library-savebar'});
    const use=button('Draft a task',()=>chatDraft('Use the '+item.full_name+' skill.'));
    use.disabled=Boolean(item.shadowed);
    bar.append(use,button('Close',()=>{selectedAppSkill=null;skillsEmpty();drawSkills();}));
    panel.append(bar);
    skills.detail.hidden=false;skills.detail.replaceChildren(panel);
  }
  function drawAppSkills(query){
    if(!skills.loaded||!appSkillRows.length){
      appSection.hidden=true;appList.replaceChildren();
      if(selectedAppSkill){selectedAppSkill=null;if(!selectedSkill&&!skillDraft)skillsEmpty();}
      return;
    }
    if(selectedAppSkill){
      const fresh=appSkillRows.find(item=>same(item.full_name,selectedAppSkill.full_name));
      if(fresh){
        selectedAppSkill=fresh;
        if(skills.detail.querySelector('.skills-app-detail'))renderAppSkillDetail(fresh);
      }else{selectedAppSkill=null;if(!selectedSkill&&!skillDraft)skillsEmpty();}
    }
    const matches=appSkillRows.filter(item=>(item.full_name+' '+item.app+' '+(item.description||'')).toLowerCase().includes(query))
      .sort((a,b)=>a.full_name.localeCompare(b.full_name)*(skills.sort.value==='reverse'?-1:1));
    appHeading.textContent='Connected-app skills · '+appSkillRows.length;
    appSection.hidden=false;
    appList.replaceChildren(...matches.map(item=>{
      const row=button('',()=>viewAppSkill(item),{
        class:'skills-app-row',
        'data-app-skill':item.full_name,
        'aria-current':String(selectedAppSkill?.full_name===item.full_name),
      });
      const badges=[item.remote?'Remote app':'Local app',item.dynamic?'Dynamic':'Static',APP_APPROVAL_LABELS[item.approval]||'Asks before opening'];
      if(item.shadowed)badges.push('Shadowed by installed skill');
      row.append(
        node('strong',item.full_name),
        node('small',item.description||'No description'),
        node('small',badges.join(' · '),{class:'skills-app-meta'}),
      );
      return row;
    }));
    if(!matches.length)appList.append(node('p','No connected-app skills match this search.',{class:'skills-list-empty'}));
  }
  function viewAppSkill(item){
    if(!mayChangeSkill())return;
    ++skillRequest;selectedSkill=null;selectedAppSkill=item;drawSkills();
    renderAppSkillDetail(item);skills.detail.scrollIntoView({block:'nearest'});
    report(skills,'Showing read-only metadata for connected-app skill '+item.full_name+'.');
  }
  function drawSkills(){
    if(!skills.loaded){
      allHeading.textContent='All Skills';activeHeading.textContent='Active Skills';
      count.textContent=skillRefreshBusy?'Loading skills…':'Skill library unavailable. Refresh to retry.';
      skills.list.replaceChildren();return;
    }
    const focused=document.activeElement,focusKey=skills.list.contains(focused)?focused.dataset.assign||focused.dataset.key:null;
    const active=activeNames(),query=skills.search.value.trim().toLowerCase(),f=skills.filter.value;
    const rows=skillRows.filter(s=>(f==='all'||(f==='active'?active.has(s.name.toLowerCase()):f==='managed'?s.managed:!s.managed))
      &&(s.name+' '+s.description).toLowerCase().includes(query)).sort((a,b)=>a.name.localeCompare(b.name)*(skills.sort.value==='reverse'?-1:1));
    allHeading.textContent='All Skills · '+skillRows.length;activeHeading.textContent='Active Skills · '+active.size;
    const draftHelp=skills.detail.querySelector('.skills-draft-help');
    if(draftHelp)draftHelp.textContent=active.has((selectedSkill?.name||'').toLowerCase())?'Draft a task fills the chat composer; it does not send a message.':'Activate this skill in Active Skills before sending the draft.';
    count.textContent=rows.length+' of '+skillRows.length+' skills';
    skills.list.replaceChildren(...rows.map(s=>{
      const on=active.has(s.name.toLowerCase()),pair=node('div',null,{class:'skills-pair','data-skill':s.name});
      const cell=node('div',null,{class:'skills-catalog-cell'});
      const open=button('',safe(skills,()=>openSkill(s.name)),{'data-key':s.name,'aria-current':String(selectedSkill?.name===s.name)});
      open.append(node('strong',s.name),node('small',s.description||'No description'),node('small',s.managed?'Your version':s.origin==='plugin'?'Plugin':'Installed skill'));
      cell.append(open);
      const right=node('div',null,{class:'skills-active-cell'}),copy=node('div',null);
      if(on){
        const read=button('',safe(skills,()=>openSkill(s.name)),{class:'skills-active-open','aria-label':'Read '+s.name});
        read.append(node('strong',s.name));copy.append(read);
      }else copy.append(node('strong','Not active'));
      copy.append(node('small',s.enabled===false?'Disabled in Extensions':on?'Available in this session':'Choose to make available'));
      const toggle=button(on?'✓':'+',safe(skills,()=>changeSelection(s.name,!on)),{class:'library-assign skills-activate','aria-pressed':String(on),
        'data-assign':s.name,'aria-label':(on?'Deactivate ':'Activate ')+s.name});
      toggle.disabled=selectionPending()||!selection||s.enabled===false;
      right.append(copy,toggle);pair.append(cell,right);return pair;
    }));
    if(!rows.length)skills.list.append(node('p',f==='active'?'No active skills match. Choose All skills to activate one.':skillRows.length?'No matching skills. Change the search or filter.':'No skills installed. Create a skill to get started.',{class:'skills-list-empty'}));
    drawAppSkills(query);
    if(focusKey)skills.list.querySelector(`[data-${focused.dataset.assign?'assign':'key'}="${CSS.escape(focusKey)}"]`)?.focus();
  }
  for(const c of [skills.search,skills.filter,skills.sort])c[c===skills.search?'oninput':'onchange']=drawSkills;
  async function applyNames(names){
    if(selectionPending()||!selection)throw Error('Skill selection is unavailable. Refresh to reconnect.');
    selectionBusy=true;drawSkills();
    selectionTask=(async()=>{try{
      selection=await api('/api/skill-selection',{names,revision:selection.revision,session_id:selection.session_id});
      report(skills,'Active skills updated for the next request. Previously read instructions remain in conversation history.');
      window.dispatchEvent(new CustomEvent('dream:skills-selection',{detail:selection}));
    }catch(e){
      try{selection=await api('/api/skill-selection');}catch{selection=null;}
      throw e;
    }finally{selectionBusy=false;drawSkills();}})();
    try{await selectionTask;}finally{selectionTask=null;}
  }
  async function changeSelection(name,on){
    const names=(selection.names||[]).filter(n=>!same(n,name));if(on)names.push(name);
    await applyNames(names);skills.list.querySelector(`[data-assign="${CSS.escape(name)}"]`)?.focus();
  }
  window.addEventListener('dream:skills-selection',e=>{if(!skills.loaded||!e.detail)return;++selectionEpoch;selection=e.detail;if(Array.isArray(e.detail.app_skills))appSkillRows=e.detail.app_skills;drawSkills();});
  // Each refresh supersedes earlier reads. Save always gets a post-write listing,
  // even when an owner's earlier Refresh has not answered yet.
  skills.refresh=async()=>{
    if(selectionTask)await selectionTask.catch(()=>{});
    const request=++skillRefreshRequest,currentEpoch=selectionEpoch;
    skillRefreshBusy=true;drawSkills();
    try{
      const [data,current]=await Promise.all([api('/api/skills'),api('/api/skill-selection').catch(e=>({error:e.message}))]);
      if(request!==skillRefreshRequest)return false;
      skillRows=data.skills||[];skillNotes=data.notes||[];
      if(currentEpoch===selectionEpoch){selection=current.error?null:current;appSkillRows=!current.error&&Array.isArray(current.app_skills)?current.app_skills:[];}
      skills.loaded=true;
      const problem=data.warnings?.length?'Library warnings: '+data.warnings.join(' · '):(currentEpoch===selectionEpoch&&current.error)||selection?.warning;
      report(skills,problem||skillNotes.join('. ')||'Skill library refreshed.',!!problem);
      return true;
    }catch(error){
      if(request!==skillRefreshRequest)return false;
      report(skills,error.message,true);return false;
    }finally{if(request===skillRefreshRequest){skillRefreshBusy=false;drawSkills();}}
  };
  function mayChangeSkill() {
    if(skillSaving){report(skills,'Wait for this skill to finish saving before changing instructions.',true);return false;}
    if(!skillDraft)return true;
    report(skills,'Save this draft or choose Discard changes before opening another skill.',true);return false;
  }
  async function openSkill(name) {
    if(removingSkills.has(name)){report(skills,'Wait for removal of "'+name+'" to finish before reopening it.',true);return;}
    if(!mayChangeSkill())return;
    const request=++skillRequest;
    report(skills,'Reading full skill…');
    let data;
    try{data=await api('/api/skills/'+encodeURIComponent(name));}
    catch(error){if(request===skillRequest)report(skills,error.message,true);return;}
    if(request!==skillRequest)return;
    if(!mayChangeSkill())return;
    selectedAppSkill=null;selectedSkill=data;drawSkills();editSkill(data);report(skills,'Full instructions loaded.');
  }
  function newSkill() {
    if(!mayChangeSkill())return;
    ++skillRequest;selectedSkill=null;selectedAppSkill=null;drawSkills();
    editSkill({name:'',content:'---\nname: my-skill\ndescription: Describe when Dream should use this skill.\n---\n\n# My skill\n\n## When to use\n\nDescribe the task this skill helps with.\n\n## Instructions\n\n1. Inspect the relevant input.\n2. Complete the task.\n3. Verify the result and explain any limitations.\n',managed:true},true);
    report(skills,'Choose a unique skill name and edit its Markdown instructions.');
  }
  function skillActivity(data, host) {
    const status=node('p','Loading recorded activity…',{class:'library-meta',role:'status'});
    host.append(status);
    async function load() {
      status.textContent='Loading recorded activity…';
      host.querySelector('button')?.remove();
      try {
        const catalog=await api('/api/extensions');
        if(!host.isConnected)return;
        if(!Array.isArray(catalog.extensions))throw Error('Activity data is unavailable.');
        const matches=catalog.extensions.filter(row=>row.kind==='skill' && (data.extension_id?row.id===data.extension_id:row.name===data.name||row.id==='skill:'+data.name.trim().toLowerCase()));
        if(matches.length!==1) {status.textContent='No matching activity record. The editor is ready.';return;}
        const row=matches[0],usage=row.usage||{},facts=node('dl',null,{class:'skill-activity-facts'});
        const count=Object.entries(usage.counts||{}).filter(([,value])=>Number.isSafeInteger(value)&&value>=0).map(([key,value])=>value.toLocaleString()+' '+key.replaceAll('_',' ')).join(' · ');
        const observed=usage.state==='unavailable'?'History unavailable':count||'No recorded activity';
        for(const [label,value] of [['Observed',observed],['Provenance',row.provenance||'Not reported'],['Capabilities',Array.isArray(row.capabilities)&&row.capabilities.length?row.capabilities.join(', '):'None reported'],['Last event',usage.last_observed_at||'Not reported']])facts.append(node('dt',label),node('dd',String(value)));
        const details=node('details',null,{class:'skill-activity-source'});details.append(node('summary','Source details'));
        const source=node('dl',null,{class:'skill-activity-facts'});
        for(const [label,value] of [['ID',row.id],['Source',row.path||row.source||data.path||data.source||'Not reported']])source.append(node('dt',label),node('dd',String(value)));
        details.append(source);host.replaceChildren(node('h3','Source & usage'),facts,details);
      } catch(error) {
        if(!host.isConnected)return;
        status.textContent='Activity unavailable. '+error.message;
        host.append(button('Retry activity',load));
      }
    }
    // Editing remains available if the independent usage request fails.
    queueMicrotask(load);
  }

  function editSkill(data, creating=false, draft=null) {
    skillDraft=false;
    const form=node('form',null,{class:'library-editor'});
    const heading=node('div',null,{class:'skill-editor-heading'}), intro=node('div',null,{class:'skill-editor-intro'});
    intro.append(node('h2',creating?'Build a skill':data.name));heading.append(intro);form.append(heading);
    if(!creating){const activity=node('aside',null,{class:'skill-activity','aria-label':'Skill source and usage'});heading.append(activity);skillActivity(data,activity);}
    const name=field(intro,'Skill name','input',{required:'',maxlength:'80',pattern:'[a-z0-9][a-z0-9\\-]{0,79}',placeholder:'my-skill'});name.value=data.name||'';name.readOnly=!creating;
    const modes=Array.isArray(data.save_modes)?data.save_modes.filter(mode=>['global','personal'].includes(mode)):['personal'];
    let saveMode=modes.includes(data.save_mode)?data.save_mode:'personal';
    const destination=node('p','',{class:'library-meta skill-save-destination'}), location=node('details',null,{class:'skill-save-location'}), path=node('p','',{class:'library-meta'});
    location.append(node('summary','Save location'),path);
    function showDestination(){destination.textContent=creating?'Saved in your personal skill library.':saveMode==='global'?'Updates the global skill file.':data.managed?'Updates this skill.':'Saves a personal copy.';path.textContent=(saveMode==='global'?data.global_target:data.edit_target)||data.path||data.source||'Your personal skill library';}
    if(!creating&&modes.length>1){const target=field(intro,'Save to','select',{'aria-label':'Skill save destination'});for(const mode of modes)target.append(node('option',mode==='global'?'Global skill file':'Personal copy',{value:mode}));target.value=saveMode;target.onchange=()=>{saveMode=target.value;showDestination();};}
    showDestination();intro.append(destination,location);
    const content=field(form,'Full SKILL.md · Markdown','textarea',{required:'',maxlength:'120000',class:'skill-markdown',spellcheck:'false','aria-label':'Skill Markdown'});content.value=data.content||'';
    const notice=node('p','Changes become available to Dream through its skill catalog. Supporting files remain part of the skill package.',{class:'library-meta'});form.append(notice);
    const bar=node('div',null,{class:'library-savebar'}),saved=node('span','No unsaved changes',{role:'status'});
    const saveError=node('p','',{role:'alert',class:'library-save-error',hidden:''});saveError.dataset.error='true';
    const save=node('button','Save skill',{type:'submit',class:'primary'});
    bar.append(save,button('Discard changes',()=>{++skillRequest;skillDraft=false;if(creating)newSkill();else editSkill(data);report(skills,'Draft discarded.');}),saved);
    if(!creating){
      const use=button('Draft a task',()=>chatDraft('Use the '+data.name+' skill.'));use.disabled=data.enabled===false;bar.append(use);
      form.append(node('p',activeNames().has(data.name.toLowerCase())?'Draft a task fills the chat composer; it does not send a message.':'Activate this skill in Active Skills before sending the draft.',{class:'library-meta skills-draft-help'}));
    }
    // Personal versions can be removed to restore the installed original. Global edits
    // use the explicit destination and the backend's revision-checked file write.
    const mine=data.origin==='yours'||data.origin==='copy';
    if(!creating&&mine)bar.append(button(data.origin==='yours'?'Delete':'Remove your version',safe(skills,async()=>{
      if(!confirm(data.origin==='yours'?'Delete "'+data.name+'"? It moves to the skills trash.':'Remove your version of "'+data.name+'"? The installed original returns.'))return;
      const locked=[...form.querySelectorAll('button,select')].map(el=>[el,el.disabled]);
      for(const [el] of locked)el.disabled=true;
      const wasReadOnly=content.readOnly;content.readOnly=true;
      removingSkills.add(data.name);++skillRequest;
      try{
        const r=await api('/api/skills/'+encodeURIComponent(data.name)+'/remove',{expected_sha256:data.sha256});
        // This response owns only its original editor. Another skill's draft may
        // have been opened while removal was pending and must remain untouched.
        if(form.isConnected&&skills.detail.firstElementChild===form){skillDraft=false;selectedSkill=null;skillsEmpty();}
        const refreshed=await skills.refresh();
        report(skills,(r.restored?'Your version of "'+data.name+'" was removed; the installed original is back.':'Skill "'+data.name+'" moved to the trash.')+
          (refreshed?'':' Refresh to check the latest listing.'),!refreshed);
      }catch(error){throw Error('Could not remove "'+data.name+'": '+error.message);}
      finally{removingSkills.delete(data.name);content.readOnly=wasReadOnly;for(const [el,disabled] of locked)el.disabled=disabled;}
    })));
    if(data.origin==='plugin'){
      const toggle=button(data.enabled===false?'Turn on':'Turn off',safe(skills,async()=>{await api('/api/control',{action:'extension',id:data.extension_id||'skill:'+data.name.toLowerCase(),enabled:data.enabled===false});await skills.refresh();await openSkill(data.name);}));
      if(data.parent_enabled===false){
        toggle.disabled=true;
        intro.append(node('p','Plugin "'+data.plugin+'" is off. Turn it on in Extensions before using this skill.',{class:'library-meta skill-plugin-status'}));
        bar.append(button('Open plugin settings',()=>window.dispatchEvent(new CustomEvent('dream:settings-open',{detail:{section:'extensions'}}))));
      }
      bar.append(toggle);
    }
    bar.append(button('Close instructions',()=>{if(!mayChangeSkill())return;++skillRequest;selectedSkill=null;skillsEmpty();drawSkills();}));
    form.append(bar,saveError);skills.detail.hidden=false;skills.detail.replaceChildren(form);skills.detail.scrollIntoView({block:'nearest'});
    form.oninput=()=>{skillDraft=true;saved.textContent='Unsaved changes';saveError.hidden=true;};
    content.oninput=()=>{
      if(!creating||name.value.trim())return;
      const header=content.value.replace(/^\uFEFF/,'').match(/^(?:---[ \t]*\r?\n)?([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/);
      const match=header?.[1].match(/^name:[ \t]*["']?([a-z0-9][a-z0-9-]{0,79})["']?[ \t]*$/m);
      if(match)name.value=match[1];
    };
    name.oninput=()=>{
      if(creating)content.value=content.value.replace(/^(\uFEFF?(?:---[ \t]*\r?\n)?)([\s\S]*?)(\r?\n---[ \t]*(?:\r?\n|$))/,(full,start,header,end)=>start+header.replace(/^(name:[ \t]*)[^\r\n]*$/m,(_,prefix)=>prefix+name.value)+end);
    };
    if(draft){
      content.value=draft.content;skillDraft=true;saved.textContent='Saved earlier version · newer edits unsaved';
      if(draft.focus){content.focus();content.setSelectionRange(draft.start,draft.end);content.scrollTop=draft.scroll;}
    }
    form.onsubmit=safe(skills,async()=>{
      if(skillSaving)return;
      skillSaving=true;++skillRequest;
      const locked=[...form.querySelectorAll('button,select')].map(el=>[el,el.disabled]);
      for(const [el] of locked)el.disabled=true;
      name.readOnly=true;
      const snapshot=content.value,skillName=name.value,sentMode=saveMode;
      try {
        const result=await api(creating?'/api/skills':'/api/skills/'+encodeURIComponent(data.name),
          {name:skillName,content:snapshot,...(creating?{}:{expected_sha256:data.sha256,save_mode:sentMode})});
        saved.textContent='Skill saved. Refreshing the library…';
        const refreshed=await skills.refresh();
        const newer=content.value!==snapshot?{content:content.value,start:content.selectionStart,end:content.selectionEnd,
          scroll:content.scrollTop,focus:document.activeElement===content}:null;
        data={...data,...result,name:result.name||skillName,content:result.content??snapshot};
        selectedSkill=data;drawSkills();
        // Rebuild from the saved metadata/revision, carrying newer typing forward.
        // Old destinations and actions must not survive creation of a personal copy.
        editSkill(data,false,newer);
        const message=(newer?'Saved. Your newer edits are still unsaved.':sentMode==='global'?'Global skill file saved.':'Skill saved.')+' '+(result.notices||[]).join(' ');
        report(skills,message+(refreshed?'':' Library refresh failed or was superseded. Refresh to check the latest listing.'),!refreshed);
      }catch(error){
        saveError.textContent=error.message;saveError.hidden=false;
        saved.textContent='Not saved. Your draft is still here.';
        report(skills,error.message,true);
      }finally{
        skillSaving=false;
        for(const [el,disabled] of locked)el.disabled=disabled;
        name.readOnly=!creating;
      }
    });
  }

  function skillsEmpty(){skills.detail.hidden=false;empty(skills,'Instructions you can shape','Choose a skill to read all of it, or create one for a workflow you repeat.',button('Create a skill',newSkill,{class:'primary'}));}
  skillsEmpty();

  const projects=page('projects','Projects','A place for each body of work. Return to its files, instructions, and conversations.');
  let projectRows=[],selectedProject=null,projectDraft=false,projectCatalogRequest=0,projectRequest=0,conversationRequest=0,documentRequest=0,handoffRequest=0;
  projects.filter.replaceChildren(...[['all','Active projects'],['favorite','Favorites'],['archived','Archived projects'],['current','Current workspace']].map(([value,label])=>node('option',label,{value})));
  projects.sort.prepend(node('option','Recently updated',{value:'recent'}));projects.sort.value='recent';
  const projectReturn=button('',safe(projects,async()=>{if(!mayChangeProject())return;show('projects');await openProject(projectReturn.dataset.project);}),{id:'dream-project-return',hidden:'','aria-label':'Return to project'});
  $('main').prepend(projectReturn);projectReturn.style.cssText='margin:12px 20px;max-width:calc(100% - 40px);overflow-wrap:anywhere';
  function updateProjectReturn(){const current=projectRows.find(p=>p.workspace===window.DREAM_SESSION?.workspace);projectReturn.hidden=!current;if(current){projectReturn.textContent=current.name;projectReturn.dataset.project=current.id;projectReturn.title='Return to '+current.name;}}
  function projectHome(){if(selectedProject||projectDraft||projects.detail.firstElementChild?.tagName==='FORM')return;const home=node('section',null,{class:'library-editor project-home'});home.append(node('h2','Your projects'),node('p','Keep conversations, sources and instructions together.',{class:'library-meta'}));const rows=projectRows.filter(p=>!p.archived).sort((a,b)=>String(b.updated_at||'').localeCompare(String(a.updated_at||'')));for(const p of rows){const card=button('',safe(projects,()=>openProject(p.id)),{class:'project-home-row'});card.append(node('strong',(p.favorite?'☆ ':'')+p.name),node('p',p.description||'Open conversations and shared context.'),node('small',(p.session_count||0)+' conversations'));home.append(card);}if(!rows.length)home.append(node('p','Start with a name. Dream can create a working folder for you.'),button('Create a project',newProject,{class:'primary'}));projects.detail.replaceChildren(home);}
  async function saveProjectMetadata(p,changes){if(!mayChangeProject())return;const request=projectRequest;const result=await api('/api/projects/'+encodeURIComponent(p.id),{expected_revision:p.revision,...changes});if(result.project?.id!==p.id)throw Error('The project update was not confirmed. Refresh before retrying.');await loadProjects();if(request===projectRequest&&selectedProject?.id===p.id)await openProject(p.id);}

  projects.actions.append(button('Refresh',safe(projects,()=>projects.refresh())),button('New project',()=>newProject(),{class:'primary'}));
  function drawProjects() {
    const focused=projects.list.contains(document.activeElement)?document.activeElement.dataset.key:null;
    const query=projects.search.value.trim().toLowerCase();projects.list.replaceChildren();
    const rows=projectRows.filter(p=>(p.name+' '+p.workspace+' '+(p.description||'')).toLowerCase().includes(query)).filter(p=>projects.filter.value==='archived'?p.archived:!p.archived&&(projects.filter.value==='favorite'?p.favorite:projects.filter.value==='current'?p.workspace===window.DREAM_SESSION?.workspace:true));
    rows.sort((a,b)=>(projects.sort.value==='recent'?String(b.updated_at||'').localeCompare(String(a.updated_at||'')):projects.sort.value==='conversations'?(b.session_count||0)-(a.session_count||0):0)||a.name.localeCompare(b.name)*(projects.sort.value==='reverse'?-1:1));
    projects.count.textContent=rows.length+' of '+projectRows.length+' projects';
    for(const p of rows){
      const b=button('',safe(projects,()=>openProject(p.id)),{'aria-current':String(selectedProject?.id===p.id),'data-key':p.id});
      b.append(node('strong',(p.favorite?'☆ ':'')+p.name),node('small',p.description||p.workspace),node('small',(p.session_count??0)+' conversations'+(p.workspace===window.DREAM_SESSION?.workspace?' · Current workspace':'')));projects.list.append(b);
    }
    if(!projects.list.children.length)projects.list.append(node('p',query||projects.filter.value!=='all'?'No matching projects. Change the search or filter.':'Your saved projects will appear here.'));
    [...projects.list.querySelectorAll('button')].find(b=>b.dataset.key===focused)?.focus();
  }
  projects.search.oninput=drawProjects;projects.filter.onchange=drawProjects;projects.sort.onchange=drawProjects;
  async function loadProjects(){const request=++projectCatalogRequest;try{const data=await api('/api/projects');if(request!==projectCatalogRequest)return;if(!Array.isArray(data.projects))throw Error('The saved project list was not confirmed. Refresh before continuing.');projectRows=data.projects;projects.loaded=true;drawProjects();projectHome();updateProjectReturn();report(projects,'Project library refreshed.');}catch(e){if(request===projectCatalogRequest)throw e;}}
  projects.refresh=safe(projects,loadProjects);
  function mayChangeProject() {
    if(!projectDraft)return true;
    report(projects,'Save this project draft or choose Discard changes before opening another project.',true);return false;
  }
  async function openProject(id) {
    if(!mayChangeProject())return;
    ++conversationRequest;++documentRequest;++handoffRequest;
    const request=++projectRequest;report(projects,'Reading saved project…');
    const data=await api('/api/projects/'+encodeURIComponent(id));if(request!==projectRequest)return;
    if(!mayChangeProject())return;
    selectedProject=data.project;drawProjects();projectDetail(data);report(projects,'Project loaded. Opening a conversation does not run its tools.');
  }
  function newProject() {
    if(!mayChangeProject())return;
    ++projectRequest;++conversationRequest;++documentRequest;++handoffRequest;selectedProject=null;drawProjects();
    projectForm({name:'',workspace:'',description:'',instructions:''},true);
  }
  function projectForm(data, creating=false) {
    ++conversationRequest;++documentRequest;++handoffRequest;projectDraft=false;
    const form=node('form',null,{class:'library-editor'});form.append(node('h2',creating?'Create a project':'Project settings'));
    const name=field(form,'Project name','input',{required:'',maxlength:'120',placeholder:'What are you working on?'});name.value=data.name;
    const description=field(form,'Description','textarea',{maxlength:'2000',rows:'2',placeholder:'What is this project for?'});description.value=data.description||'';
    let managed=null;if(creating){managed=field(form,'Create a working folder for me','input',{type:'checkbox'});managed.checked=true;}
    const folder=node('div',null),path=field(folder,'Workspace folder','input',{placeholder:'/path/to/your/project'});path.value=data.workspace||'';path.readOnly=!creating;path.required=!creating;folder.hidden=creating;form.append(folder);
    if(managed)managed.onchange=()=>{folder.hidden=managed.checked;path.required=!managed.checked;};
    form.append(node('p',creating?'Dream creates a private working folder by default. Uncheck the option to use an existing folder.':'This project’s files and tools use this working folder.',{class:'library-meta'}));
    let uncertainSave=false;
    const instructions=field(form,'Project instructions','textarea',{maxlength:'12000',rows:'8',placeholder:'What should Dream know about this project? Goals, preferences, and constraints…'});instructions.value=data.instructions||'';
    const bar=node('div',null,{class:'library-savebar'}),state=node('span','No unsaved changes',{role:'status'}),save=node('button','Save project',{type:'submit',class:'primary'});
    bar.append(save,button('Refresh saved projects',safe(projects,async()=>{await loadProjects();if(uncertainSave)state.textContent='Review the saved project list. This draft is kept; discard it before opening a saved project.';})),button('Discard changes',()=>{projectDraft=false;if(creating)newProject();else openProject(data.id).catch(e=>report(projects,e.message,true));}),state);form.append(bar);projects.detail.replaceChildren(form);
    form.oninput=()=>{projectDraft=true;state.textContent='Unsaved changes';};
    form.onsubmit=safe(projects,async()=>{
      if(uncertainSave)throw Error('The earlier save outcome is unknown. Refresh saved projects and review the list before starting another project.');
      save.disabled=true;const payload={name:name.value,description:description.value,...(creating&&managed.checked?{managed_workspace:true}:{workspace:path.value}),instructions:instructions.value,...(creating?{}:{expected_revision:data.revision})};
      try{
        uncertainSave=creating&&payload.managed_workspace===true;
        const response=await fetch(creating?'/api/projects':'/api/projects/'+encodeURIComponent(data.id),{method:'POST',headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/json'},body:JSON.stringify(payload)});
        if(!response.ok){const failed=await response.json();throw Error(failed.error||'Project save failed.');}
        const result=await response.json(),saved=result.project||result;
        if(!saved?.id||typeof saved.workspace!=='string')throw Error('Project save was not confirmed.');
        uncertainSave=false;
        if(!form.isConnected){await loadProjects();return;}
        const unchanged=name.value===payload.name&&description.value===payload.description&&(payload.managed_workspace?managed.checked:!managed?.checked&&path.value===payload.workspace)&&instructions.value===payload.instructions;
        data=saved;creating=false;path.value=saved.workspace;path.readOnly=true;if(managed){managed.disabled=true;managed.checked=false;}folder.hidden=false;
        if(unchanged){projectDraft=false;await loadProjects();if(!form.isConnected)return;await openProject(saved.id);}
        else{state.textContent='Saved earlier version · newer edits unsaved';await loadProjects();}
        report(projects,projectDraft?'Saved. Your newer edits are still unsaved.':'Project saved. Open it to start working.');
      }catch(e){if(uncertainSave){projectDraft=true;state.textContent='Save outcome unknown. Your draft is kept. Refresh saved projects before continuing.';}throw e;}finally{save.disabled=uncertainSave;}
    });
  }
  async function activateProject(project, sessionId) {
    if(input.value.trim() || document.querySelector('#attachments .attachment, .attachment-chip'))throw Error('Your chat has an unsent draft or attachment. Return to Chat and send or clear it before changing conversations.');
    if(document.querySelector('.permission-card'))throw Error('Resolve the pending approval before changing projects.');
    if(window.DREAM_PROJECT_SWITCHING)throw Error('A project is already opening.');
    const footer=document.querySelector('footer'),wasInert=footer.inert,wasReadOnly=input.readOnly;
    const notice=node('span','Opening project…',{id:'dream-project-opening',role:'status'});
    ($('dream-workbar')||document.querySelector('header')).append(notice);
    window.DREAM_PROJECT_SWITCHING=true;footer.inert=true;input.readOnly=true;
    report(projects,'Opening project…');
    try {
      const data=await api('/api/control',{action:'project_open',project_id:project.id,...(sessionId?{session_id:sessionId}:{})});
      const result=data.result||data;
      if(result.project_id!==project.id || !result.session?.session_id || result.session.workspace!==project.workspace)throw Error('Dream did not confirm the selected project. Check the current workspace before retrying.');
      companion?.session(result.session);
      hide();$('studio-interactions')?.click();companion?.compose();
    } finally {
      window.DREAM_PROJECT_SWITCHING=false;footer.inert=wasInert;input.readOnly=wasReadOnly;notice.remove();
    }
    input.focus();
  }
  function projectDetail(data) {
    projectDraft=false;const p=data.project,box=node('section',null,{class:'library-editor project-detail'});
    const back=button('All projects',()=>{if(!mayChangeProject())return;++projectRequest;++conversationRequest;++handoffRequest;selectedProject=null;drawProjects();projectHome();projects.search.focus();},{class:'project-back'});
    const heading=node('div',null,{class:'project-detail-heading'}),intro=node('div',null);intro.append(node('h2',p.name),node('p',p.description||'Conversations and shared context for this project.',{class:'library-meta'}));
    const actions=node('div',null,{class:'library-actions'});actions.append(button('New chat in project',safe(projects,()=>activateProject(p)),{class:'primary'}));
    const settings=node('details',null,{class:'project-menu'});settings.append(node('summary','Project options'),button('Edit project',()=>{if(mayChangeProject())projectForm(p);}),button(p.favorite?'Remove favorite':'Add to favorites',safe(projects,()=>saveProjectMetadata(p,{favorite:!p.favorite}))),button(p.archived?'Restore project':'Archive project',safe(projects,()=>saveProjectMetadata(p,{archived:!p.archived}))));actions.append(settings);heading.append(intro,actions);box.append(back,heading);
    const layout=node('div',null,{class:'project-detail-layout'}),main=node('div',null,{class:'project-main'}),rail=node('aside',null,{class:'project-context','aria-label':'Shared project context'});
    const tabs=node('div',null,{class:'library-tabs project-resource-tabs',role:'tablist','aria-label':'Project details'}),panels={};
    for(const [key,label] of [['conversations','Conversations'],['documents','Documents'],['memory','Memory'],['files','Files & context'],['instructions','Instructions']]){
      const panel=node('section',null,{class:'library-subpanel',id:'project-'+key,role:'tabpanel','aria-label':label});panels[key]=panel;panel.hidden=key!=='conversations';
      const b=button(label,()=>{++handoffRequest;for(const [name,part]of Object.entries(panels))part.hidden=name!==key;tabs.querySelectorAll('button').forEach(n=>{n.setAttribute('aria-selected',String(n===b));n.tabIndex=n===b?0:-1;});},{role:'tab','aria-controls':'project-'+key,'aria-selected':String(key==='conversations'),tabindex:key==='conversations'?'0':'-1'});tabs.append(b);
    }
    tabs.onkeydown=e=>{const buttons=[...tabs.querySelectorAll('button')],i=buttons.indexOf(document.activeElement);if(i<0)return;let next;if(e.key==='ArrowRight')next=(i+1)%buttons.length;else if(e.key==='ArrowLeft')next=(i+buttons.length-1)%buttons.length;else if(e.key==='Home')next=0;else if(e.key==='End')next=buttons.length-1;else return;e.preventDefault();buttons[next].click();buttons[next].focus();};
    main.append(tabs,...Object.values(panels));layout.append(main,rail);box.append(layout);
    rail.append(node('h3','Sources'),node('p','Shared references for this project. Choose what to include in chat context.',{class:'library-meta'}));
    const sourceHost=node('div',null);rail.append(sourceHost);sourcePanel(p,sourceHost,()=>draftDocument.reload(),async id=>{if(!mayChangeProject())return;tabs.querySelector('[aria-controls="project-documents"]').click();await draftDocument.openId(id);});
    rail.append(button('Manage documents',()=>tabs.querySelector('[aria-controls="project-documents"]').click()),node('h3','Instructions'),node('p',p.instructions||'Add goals, preferences and constraints for project chats.',{class:'project-instructions'}),button('Edit instructions',()=>{if(mayChangeProject())projectForm(p);}),node('h3','Working folder'),node('p',p.workspace,{class:'library-meta'}),button('Browse files & context',()=>tabs.querySelector('[aria-controls="project-files"]').click()));
    let sessions=data.sessions||[];
    function drawConversations(){
      ++conversationRequest;++handoffRequest;const panel=panels.conversations;panel.replaceChildren(node('h3','Conversations'));
      const toolbar=node('div',null,{class:'project-conversation-tools'}),search=node('input',null,{type:'search',placeholder:'Search conversations','aria-label':'Search conversations'}),archive=node('select',null,{'aria-label':'Show conversations'});archive.append(node('option','Active conversations',{value:'exclude'}),node('option','Archived conversations',{value:'only'}),node('option','All conversations',{value:'include'}));toolbar.append(search,archive);panel.append(toolbar);
      const notice=node('p',data.sessions_partial?(data.sessions_scope||'Showing a bounded set of conversations. Search to find older chats.'):'',{class:'library-meta',role:'status'}),list=node('div',null,{class:'project-conversations-list'}),linker=node('div',null);panel.append(notice,list,button('Link past conversation',safe(projects,()=>linkConversation(p,linker))),linker);
      let searchVersion=0,timer;
      function render(rows){list.replaceChildren();for(const s of rows){
        const row=node('div',null,{class:'library-session project-conversation-row'}),info=node('div',null);info.append(node('strong',(s.pinned?'☆ ':'')+(s.title||s.id)),node('p',[s.started_at||s.created_at,s.turn_count===undefined?'':s.turn_count+' turns',s.archived?'Archived':''].filter(Boolean).join(' · ')));
        const menu=node('details',null,{class:'project-menu'});menu.append(node('summary','Conversation options'));
        menu.append(button('Rename',()=>conversationRename(p,s,menu)),button(s.pinned?'Unpin conversation':'Pin conversation',safe(projects,()=>updateConversation(p,s,{pinned:!s.pinned}))),button(s.archived?'Restore conversation':'Archive conversation',safe(projects,()=>updateConversation(p,s,{archived:!s.archived}))),button('Move to project',safe(projects,()=>conversationMove(p,s,menu))));
        row.append(info,button('Open conversation',safe(projects,()=>conversation(p,s,panel,openHandoff,drawConversations))),menu);list.append(row);
      }if(!rows.length)list.append(node('p','No conversations here yet. Start a new chat or change the search.'));}
      render(sessions.filter(s=>!s.archived));
      async function searchNow(){const version=++searchVersion;notice.textContent='Searching…';try{const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/search?q='+encodeURIComponent(search.value)+'&archived='+archive.value);if(version!==searchVersion||!search.isConnected||selectedProject?.id!==p.id)return;render(result.sessions||[]);notice.textContent=result.partial?(result.scope||'Showing a bounded set of matching conversations.') : '';}catch(e){if(version===searchVersion&&search.isConnected)notice.textContent=e.message;}}
      search.oninput=()=>{++searchVersion;clearTimeout(timer);timer=setTimeout(searchNow,180);};archive.onchange=()=>{clearTimeout(timer);searchNow();};
    }
    drawConversations();
    panels.instructions.append(node('h3','Project instructions'),node('pre',p.instructions||'No project instructions saved.',{class:'library-message'}),button('Edit project instructions',()=>{if(mayChangeProject())projectForm(p);}));
    if(p.workspace===window.DREAM_SESSION?.workspace)ProjectPanel.mount(panels.files,{token:TOKEN,onHandoff:chatDraft,onResumePreview:run=>chatDraft('/loop-resume '+run.run_id)});
    else panels.files.append(node('p','Open a chat in this project to browse its workspace files, pin context, and inspect saved runs.'),button('Open project workspace',safe(projects,()=>activateProject(p))));
    const draftDocument=documentPanel(p,panels.documents);
    function openHandoff(draft,notice){tabs.querySelector('[aria-controls="project-documents"]').click();draftDocument(draft);report(projects,notice||'Review this partial draft before saving.');}
    memoryPanel(p,panels.memory);projects.detail.replaceChildren(box);
  }
  async function updateConversation(p,s,changes){
    if(!mayChangeProject())return;const request=projectRequest;
    const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/'+encodeURIComponent(s.id),{expected_revision:p.revision,...changes});
    if(result.project?.id!==p.id||result.session?.id!==s.id)throw Error('Conversation update was not confirmed. Refresh before retrying.');
    await loadProjects();if(request===projectRequest&&selectedProject?.id===p.id)await openProject(p.id);
  }
  function conversationRename(p,s,container){
    if(!mayChangeProject())return;const form=node('form',null),title=field(form,'Conversation name','input',{required:'',maxlength:'500'});title.value=s.title||'';
    form.append(node('button','Save name',{type:'submit'}),button('Cancel rename',()=>{projectDraft=false;form.remove();}));container.append(form);title.focus();form.oninput=()=>{projectDraft=true;};
    form.onsubmit=safe(projects,async()=>{const desired=title.value;const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/'+encodeURIComponent(s.id),{expected_revision:p.revision,title:desired});if(result.project?.id!==p.id||result.session?.id!==s.id)throw Error('Conversation update was not confirmed. Refresh before retrying.');if(!form.isConnected)return;if(title.value!==desired){p.revision=result.project.revision;report(projects,'Saved earlier name. Your newer edit is still unsaved.');return;}projectDraft=false;await loadProjects();await openProject(p.id);});
  }
  async function conversationMove(p,s,container){
    if(!mayChangeProject())return;if(s.id===window.DREAM_SESSION?.session_id)throw Error('The current conversation cannot be moved while it is active.');
    const form=node('form',null),target=field(form,'Destination project','select',{required:'','aria-label':'Destination project'});target.append(node('option','Choose a project',{value:''}));
    const choices=projectRows.filter(row=>row.id!==p.id&&!row.archived);for(const row of choices)target.append(node('option',row.name,{value:row.id}));
    form.append(node('p','Moves the conversation and its source-linked history views. Workspace files, project notes and underlying memory records are not moved.'),node('button','Move conversation',{type:'submit'}),button('Cancel move',()=>{projectDraft=false;form.remove();}));container.append(form);target.focus();form.onchange=()=>{projectDraft=true;};
    form.onsubmit=safe(projects,async()=>{const destination=choices.find(row=>row.id===target.value);if(!destination)return;const request=projectRequest;const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/'+encodeURIComponent(s.id)+'/move',{target_project_id:destination.id,expected_revision:p.revision,target_expected_revision:destination.revision,confirmed:true});if(result.project?.id!==p.id||result.target_project?.id!==destination.id)throw Error('Move was not confirmed. Refresh both projects before retrying.');if(!form.isConnected||request!==projectRequest)return;projectDraft=false;await loadProjects();await openProject(p.id);report(projects,'Conversation moved. '+(result.notice||'Workspace files, project notes and underlying memory records were not moved.'));});
  }
  function sourcePanel(p,container,reloadDocuments,openReference){
    const files=node('input',null,{type:'file',multiple:'','aria-label':'Add source files'}),drop=node('div',null,{class:'project-source-drop'}),state=node('p','Files up to 2 MiB. Add files here or drop them below.',{role:'status',class:'library-meta'}),list=node('div',null);drop.append(files,state);container.append(drop,list);
    async function reload(){const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sources');if(!Array.isArray(result.sources))throw Error('Source list was not confirmed. Refresh again before adding files.');if(!container.isConnected)return;list.replaceChildren();for(const source of result.sources||[]){const row=node('div',null,{class:'project-source-row'});row.append(node('strong',source.name),node('small',source.state==='extracted'?'Text extracted':source.state==='partial'?'Partial extraction':'Text unavailable'));if(source.error)row.append(node('p',source.error));row.append(node('small',source.document_id?'Review the extracted reference and choose context inclusion.':'Original saved; no text included in context.'));if(source.document_id)row.append(button('Review reference',safe(projects,()=>openReference(source.document_id))));list.append(row);}if(!list.children.length)list.append(node('p','No imported files yet.',{class:'library-meta'}));}
    let pending=false,uncertain=false;
    async function upload(selection){if(pending||uncertain||!selection.length)return;if(!mayChangeProject())return;pending=true;files.disabled=true;const request=projectRequest;try{for(const file of selection){if(!container.isConnected||request!==projectRequest)break;if(file.size>2*1024*1024)throw Error(file.name+' exceeds the 2 MiB limit.');if(!window.crypto?.subtle)throw Error('File verification requires localhost or HTTPS. Open Dream through its local address before adding files.');state.textContent='Adding '+file.name+'…';const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',await file.arrayBuffer())),byte=>byte.toString(16).padStart(2,'0')).join('');uncertain=true;const response=await fetch('/api/projects/'+encodeURIComponent(p.id)+'/sources?name='+encodeURIComponent(file.name),{method:'POST',headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/octet-stream'},body:file});const result=await response.json();if(!response.ok){throw Error(result.error||'File import failed.');}if(!result.source?.id||result.source.sha256!==digest||result.source.size!==file.size)throw Error('Import was not confirmed. Refresh sources before retrying.');uncertain=false;if(!container.isConnected||request!==projectRequest)break;state.textContent=result.source.state==='extracted'?'Saved. Choose whether to include the extracted document in context.':'Saved with '+result.source.state+' text extraction. Review the source details.';await reload();await reloadDocuments();}}catch(e){if(container.isConnected)state.textContent=e.message+(uncertain?' The save outcome is unknown. Refresh sources before adding files again.':'');}finally{pending=false;files.disabled=uncertain;if(!uncertain)files.value='';}}
    files.onchange=()=>upload([...files.files]);drop.ondragover=e=>{if(e.dataTransfer.types.includes('Files')){e.preventDefault();drop.classList.add('dragover');}};drop.ondragleave=()=>drop.classList.remove('dragover');drop.ondrop=e=>{e.preventDefault();drop.classList.remove('dragover');upload([...e.dataTransfer.files]);};
    container.append(button('Refresh sources',safe(projects,async()=>{if(pending)return;await reload();uncertain=false;files.disabled=false;files.value='';state.textContent='Sources refreshed. Review saved files before adding more.';})));safe(projects,reload)();
  }
  async function conversation(p,s,container,openHandoff,back) {
    ++handoffRequest;
    const expected=selectedProject?.id,request=++conversationRequest;
    const data=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/'+encodeURIComponent(s.id));
    if(selectedProject?.id!==expected || request!==conversationRequest)return;
    container.replaceChildren(button('Back to conversations',()=>{++conversationRequest;back();container.querySelector('input')?.focus();}),node('h3',s.title||s.id));
    container.append(node('p',data.recovery?.summary||'Saved chat outcome is unknown. Inspect existing results before continuing.',{class:'library-notice',role:'status','data-chat-recovery':''}));
    container.append(button('Continue conversation',safe(projects,()=>activateProject(p,s.id)),{class:'primary'}),node('p','Continue restores saved context into a new model session. Previously executed tools are not replayed.',{class:'library-notice'}));
    container.append(button('Draft project handoff',safe(projects,async()=>{
      if(!mayChangeProject())return;
      const handoff=++handoffRequest,sourceRequest=conversationRequest;
      const current=()=>handoff===handoffRequest && sourceRequest===conversationRequest && selectedProject?.id===p.id && container.isConnected && !container.hidden && !projects.root.hidden;
      report(projects,'Reading saved evidence for a handoff…');
      try {
        const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/'+encodeURIComponent(s.id)+'/handoff');
        if(!current() || !mayChangeProject())return;
        if(result.source?.project_id!==p.id || result.source?.session_id!==s.id || typeof result.document?.content!=='string')throw Error('Handoff source did not match this conversation. Try again.');
        openHandoff({title:result.document.title,content:result.document.content,kind:'memory',include:false},result.notice);
      } catch(e) {if(current())throw e;}
    })));
    if(data.summary)container.append(node('p',data.summary));
    const messages=node('div',null,{class:'library-conversation'});
    for(const turn of data.turns||[]){if(turn.role==='turn_status')continue;const row=node('article',null,{class:'library-message'});row.append(node('strong',turn.role==='assistant_partial'?'Partial assistant reply':turn.role),node('pre',turn.content||''));messages.append(row);}
    if(data.partial)messages.prepend(node('p','Showing a bounded excerpt of this conversation.'));
    if(!messages.children.length)messages.append(node('p','No saved messages are available.'));
    container.append(messages);
    let offset=(data.offset||0)+(data.turns||[]).length;
    if(offset<(data.total||0)){const earlier=button('Load earlier messages',safe(projects,async()=>{const result=await api('/api/projects/'+encodeURIComponent(p.id)+'/sessions/'+encodeURIComponent(s.id)+'?offset='+offset+'&limit=100');if(selectedProject?.id!==expected||request!==conversationRequest||!messages.isConnected)return;for(const turn of [...(result.turns||[])].reverse()){if(turn.role==='turn_status')continue;const row=node('article',null,{class:'library-message'});row.append(node('strong',turn.role==='assistant_partial'?'Partial assistant reply':turn.role),node('pre',turn.content||''));messages.prepend(row);}offset+=(result.turns||[]).length;if(offset>=(result.total||0)||!(result.turns||[]).length)earlier.remove();}));container.insertBefore(earlier,messages);}
  }

  async function linkConversation(project,container) {
    const data=await api('/api/projects/unassigned-sessions');
    container.replaceChildren(node('p',data.scope||'Older conversations have no reliable workspace label. Link only a conversation that belongs to this project.',{class:'library-notice'}));
    const form=node('form',null),select=field(form,'Past conversation','select',{required:''});
    select.append(node('option','Choose a conversation',{value:''}));
    for(const s of data.sessions||[])select.append(node('option',(s.title||s.id)+' · '+(s.started_at||s.id),{value:s.id}));
    if(!(data.sessions||[]).length){container.append(node('p','No unassigned conversations found in the recent archive.'));return;}
    form.append(node('p','Linking makes this conversation and its saved summary visible in this project. It does not run the conversation again.'));
    const save=node('button','Link to this project',{type:'submit'});form.append(save);container.append(form);
    form.onsubmit=safe(projects,async()=>{
      if(!mayChangeProject())return;
      await api('/api/projects/'+encodeURIComponent(project.id)+'/sessions',{session_id:select.value,confirmed_project:true});
      await loadProjects();await openProject(project.id);report(projects,'Conversation linked to this project.');
    });
  }
  function documentPanel(project, container) {
    const actions=node('div',null,{class:'library-actions'}),list=node('div',null),editor=node('div',null);
    actions.append(button('New document',()=>{if(mayChangeProject())editDocument(project,editor,{},reload);}),button('New handoff',()=>{
      if(mayChangeProject())editDocument(project,editor,{title:'Project handoff',kind:'memory',include:false,content:'## Goal\n\n\n## Current artifacts\n\n\n## Checks performed\n\nRecord checks actually performed and their observed results.\n\n## Known defects\n\n\n## Next action\n\n\n## Source\n\nRecord source sessions, files, or observations.\n'},reload);
    }),button('Refresh documents',safe(projects,()=>reload())));
    container.append(node('p','Your private Markdown documents and memory notes. Select a note for project context to recall it in future messages.'),actions,list,editor);
    async function reload() {
      const data=await api('/api/projects/'+encodeURIComponent(project.id)+'/documents');
      list.replaceChildren();
      for(const d of data.documents||[]){const row=node('div',null,{class:'library-session'});row.append(node('span',d.title+' · '+d.kind+(d.include?' · In project context':'')),button('Edit document',safe(projects,()=>openId(d.id))));list.append(row);}
      if(!list.children.length)list.append(node('p','No documents yet. Add a reference, decision log, or project memory note.'));
    }
    safe(projects,reload)();
    async function openId(id){
      if(!mayChangeProject())return;const request=++documentRequest,owner=projectRequest;
      const full=await api('/api/projects/'+encodeURIComponent(project.id)+'/documents/'+encodeURIComponent(id));
      if(request!==documentRequest||owner!==projectRequest||selectedProject?.id!==project.id||!container.isConnected||!mayChangeProject())return;
      editDocument(project,editor,full,reload);
    }
    const open=draft=>editDocument(project,editor,draft,reload);open.reload=reload;open.openId=openId;return open;
  }
  function editDocument(project,container,initial,reload) {
    ++documentRequest;++handoffRequest;
    projectDraft=!initial.id && !!(initial.title || initial.content);
    // One project editor across the two tabs: a clean hidden form cannot later
    // reset another form's dirty state. Callers guard dirty edits before entry.
    projects.detail.querySelectorAll('[data-document-editor]').forEach(form=>form.remove());
    let data=initial;
    const form=node('form',null,{class:'library-editor','data-document-editor':''});
    const title=field(form,'Document title','input',{required:'',maxlength:'160'});title.value=data.title||'';
    const kind=field(form,'Document type','select');kind.append(node('option','Reference',{value:'reference'}),node('option','Project memory',{value:'memory'}));kind.value=data.kind||'reference';
    const body=field(form,'Document Markdown','textarea',{maxlength:'120000',rows:'12'});body.value=data.content||'';
    const include=field(form,'Include in project context','input',{type:'checkbox'});include.checked=data.include===true;include.style.width='auto';
    form.append(node('p','Selected notes are included in project messages, up to 6,000 characters total. Other documents remain available here without filling the model context.',{class:'library-meta'}));
    const state=node('p',projectDraft?'Unsaved changes':'No unsaved changes',{role:'status'}),bar=node('div',null,{class:'library-savebar'}),save=node('button','Save document',{type:'submit',class:'primary'});
    bar.append(save,button('Close editor',()=>{if(mayChangeProject())container.replaceChildren();}),button('Discard changes',()=>{projectDraft=false;container.replaceChildren();}));form.append(state,bar);container.replaceChildren(form);
    form.oninput=()=>{projectDraft=true;state.textContent='Unsaved changes';};
    form.onsubmit=safe(projects,async()=>{
      save.disabled=true;const payload={title:title.value,kind:kind.value,content:body.value,include:include.checked,...(data.id?{expected_sha256:data.sha256}:{})};
      try{
        const result=await api('/api/projects/'+encodeURIComponent(project.id)+'/documents'+(data.id?'/'+encodeURIComponent(data.id):''),payload);data=result;
        if(!form.isConnected){await reload();return;}
        const unchanged=title.value===payload.title&&kind.value===payload.kind&&body.value===payload.content&&include.checked===payload.include;
        projectDraft=!unchanged;state.textContent=unchanged?'Document saved':'Saved earlier version · newer edits unsaved';await reload();report(projects,'Private project document saved.');
      }finally{save.disabled=false;}
    });
  }
  function memoryPanel(project, container) {
    container.append(node('p','Saved session summaries and memories linked to this project. Original consolidation records are preserved; copy a lesson into a project note to revise or select it for recall.'));
    const list=node('div',null),editor=node('div',null);container.append(list,editor);
    container.append(button('New project memory',()=>{if(mayChangeProject())editDocument(project,editor,{kind:'memory'},async()=>{});}));
    safe(projects,async()=>{
      const data=await api('/api/projects/'+encodeURIComponent(project.id)+'/memory');
      const rows=[...(data.summaries||[]).map(s=>({title:s.title||'Session summary',body:s.summary,source_session:s.session_id||s.id})),...(data.memories||[])];
      for(const m of rows){const item=node('details',null,{class:'library-message'});item.append(node('summary',m.title||'Saved memory'),node('p','Source session: '+(m.source_session||'Unreported')));
        const text=node('pre',m.body||'');item.append(text,button('Copy to project memory',()=>{if(mayChangeProject())editDocument(project,editor,{title:m.title||'Session lesson',content:(m.body||'')+'\n\nSource session: '+(m.source_session||'Unreported'),kind:'memory'},async()=>{});}));list.append(item);}
      if(!rows.length)list.append(node('p','No consolidated summaries or linked memories found for this project. Ordinary conversations are still saved in Conversations.'));
      if(data.provenance)list.append(node('p',data.provenance,{class:'library-meta'}));
    })();
  }
  empty(projects,'Pick up where you left off','Save a workspace as a project. Its conversations and instructions stay together across visits.',button('Create a project',newProject,{class:'primary'}));
  window.addEventListener('dream:session',()=>{
    ++handoffRequest;drawProjects();updateProjectReturn();projects.loaded=false;if(!projectRows.length)projects.refresh();
    const files=projects.detail.querySelector('#project-files');
    if(files){
      if(selectedProject?.workspace!==window.DREAM_SESSION?.workspace)files.replaceChildren(node('p','Open this project to browse its workspace files and context.'));
      else if(!files.querySelector('.project-panel')){files.replaceChildren();ProjectPanel.mount(files,{token:TOKEN,onHandoff:chatDraft,onResumePreview:run=>chatDraft('/loop-resume '+run.run_id)});}
    }
  });
  window.addEventListener('dream:project-reset',()=>{hide();document.documentElement.dataset.dreamView='chat';});
  window.addEventListener('beforeunload',e=>{if(skillDraft||projectDraft||memoryDirty){e.preventDefault();e.returnValue='';}});
  // Memory (owner request): read, edit, delete and consolidate what Dream remembers --
  // global memories and per-project notebooks. Saving writes the file; nothing runs.
  // DREAM-183: Memories -- the files that shape what Dream knows and how it answers, in one place: Global and
  // Current Project columns with the response styles (the board), and the memories list. Opening a file or a memory
  // swaps the board for its editor; "Back to Memories" returns.
  const memory=page('memory','Memories','What Dream knows and how it answers: your instructions, this project\'s files, the response style and every memory, in one place.');
  memory.root.classList.add('lucid');
  memory.aside.prepend(node('h2','Memories',{class:'lucid-heading'}));
  let lucidReturn=null;   // the card a file or memory was opened from: focus goes back there
  let lucidView=0;        // bumped on every navigation: a late answer for an earlier view is dropped (Codex re-review #7)
  memory.search.placeholder='Search memories';memory.search.setAttribute('aria-label','Search memories');
  let memoryRows=[], openMemory=null, memoryDirty=false;
  const picked=new Set();
  memory.actions.append(button('Refresh',safe(memory,()=>memory.refresh())));
  memory.aside.append(button('Consolidate selected',()=>consolidateMemories(),{class:'primary lucid-consolidate'}));
  // DREAM-185: the memories grouped by the project they belong to -- this project first, then the ones Dream uses
  // everywhere, then other projects by name, then unassigned -- newest first (or by name) inside each group.
  function drawMemory(){
    const query=memory.search.value.trim().toLowerCase();memory.list.replaceChildren();
    const show=memory.filter.value;
    const rows=memoryRows.filter(m=>(m.title+' '+m.description+' '+m.name+' '+(m.project_label||'')).toLowerCase().includes(query))
      .filter(m=>show==='all'||(show==='current'?m.current:show==='everywhere'?m.project==='user':show==='project'?m.scope==='project':true));
    rows.sort((a,b)=>memory.sort.value==='name'?a.title.localeCompare(b.title):String(b.updated).localeCompare(String(a.updated)));
    memory.count.textContent=rows.length+' of '+memoryRows.length+' memories';
    const rank=m=>m.current?0:m.project==='user'?1:m.project==='unassigned'?3:2;
    const groups=new Map();
    for(const m of [...rows].sort((a,b)=>rank(a)-rank(b)||(rank(a)===2?String(a.project_label).localeCompare(String(b.project_label)):0))){
      const name=m.current?'This project · '+(m.project_label||''):m.project==='user'?'Everywhere':m.project==='unassigned'?'Unassigned':(m.project_label||m.project);
      const id=m.current?'':m.project;        // keyed by project, so two same-named folders stay apart
      if(!groups.has(id))groups.set(id,{name,items:[]});groups.get(id).items.push(m);
    }
    for(const {name,items} of groups.values()){
      memory.list.append(node('h3',name+' ('+items.length+')',{class:'lucid-group'}));
      for(const m of items){
        const key=m.scope+'/'+m.name, row=node('div',null,{class:'memory-row'});
        const tick=node('input',null,{type:'checkbox','aria-label':'Select '+m.title});tick.checked=picked.has(key);
        tick.onchange=()=>{tick.checked?picked.add(key):picked.delete(key);};
        const b=button('',safe(memory,()=>openMem(m)),{'aria-current':String(openMemory?.key===key),'data-key':key});
        const when=String(m.updated||'').replace('T',' ');
        b.append(node('strong',m.title),node('small',(m.scope==='project'?'Project notebook':(m.kind||'memory'))+' · updated '+when+(m.created?' · created '+m.created:'')));
        row.append(tick,b);memory.list.append(row);
      }
    }
    if(!memory.list.children.length)memory.list.append(node('p',query?'No matching memories.':'Dream has not saved any memories yet.'));
  }
  memory.search.oninput=drawMemory;memory.filter.onchange=drawMemory;memory.sort.onchange=drawMemory;
  memory.refresh=safe(memory,async()=>{const data=await api('/api/memory');memoryRows=data.items||[];memory.loaded=true;drawMemory();
    if(!openMemory)await drawLucidBoard();report(memory,'Memory folder: '+(data.memory_dir||''));});
  // DREAM-257: Effective context -- what this session's HTTP requests to a model actually carried, read from the
  // server's memory only when the owner presses Refresh context (never polled). Everything the server sends goes
  // into the page as text (node / textContent), never as markup. An answer is dropped when the owner has moved on:
  // another view, another session, a newer request, or a board that is no longer on the page.
  const CONTEXT_WHY={
    tokenizer_not_configured:'no local tokenizer is configured (DREAM_CONTEXT_TOKENIZER)',
    tokenizer_model_not_bound:'the configured tokenizer is not bound to a model (DREAM_CONTEXT_TOKENIZER_MODEL)',
    tokenizer_model_mismatch:'the configured tokenizer is bound to a different model than this request used',
    tokenizer_file_unavailable:'the configured tokenizer file could not be read',
    tokenizer_file_too_large:'the configured tokenizer file is too large',
    tokenizer_file_changed_during_load:'the tokenizer file changed while it was loading',
    tokenizers_not_installed:'the tokenizers package is not installed',
    tokenizer_load_failed:'the tokenizer file could not be loaded',
    tokenizer_encode_failed:'the tokenizer could not encode this text',
    component_too_large_to_count:'this section is too large to count',
    component_has_no_text:'this section has no text',
    no_usage_reported_by_this_attempt:'this attempt\'s response reported no usage',
    not_reported:'the server did not report it',
    not_a_non_negative_integer:'the server sent something that is not a count',
    usage_not_an_object:'the server\'s usage could not be read',
    multipart_text_counted_per_part:'this message has several parts; each text part is counted on its own below',
    count_budget_exhausted:'this request\'s tokenizing allowance was used up before this piece',
    work_budget_exhausted:'this request\'s inspection allowance was used up before this piece, so it was not hashed or counted',
    merged_not_counted:'these pieces were merged into one entry and not counted',
    request_has_no_tools:'this request carried no tool schemas',
    counter_mode_unknown:'DREAM_CONTEXT_COUNTER names a counter this version does not have',
    counter_not_configured:'the CPU helper counter is chosen but its helper or GGUF file is not configured',
    counter_model_not_bound:'the CPU helper counter is not bound to a model (DREAM_CONTEXT_COUNTER_MODEL)',
    counter_model_mismatch:'the CPU helper counter is bound to a different model than this request used; no helper was started for it',
    counter_config_invalid:'the CPU helper counter\'s configuration is not valid',
    counter_path_mode_unsupported:'path mode cannot verify GGUF identity; use pinned mode',
    counter_platform_unsupported:'the CPU helper counter is not supported on this system',
    counter_helper_unavailable:'the configured helper program could not be read',
    counter_helper_untrusted:'the configured helper program is not a file this user may safely run',
    counter_gguf_unavailable:'the configured GGUF file could not be read',
    counter_gguf_untrusted:'the configured GGUF file is writable by anyone',
    counter_gguf_load_failed:'the helper could not load a tokenizer from the configured GGUF file',
    counter_source_changed:'the helper program or the GGUF file changed while the helper was starting',
    counter_identity_mismatch:'the helper reported a different GGUF file than the one configured',
    counter_bos_policy_unsupported:'this tokenizer adds a start token by itself, so its counts are not used',
    counter_ready_invalid:'the helper did not start as its protocol requires',
    counter_helper_starting:'the CPU helper was still starting; this request was not counted',
    counter_helper_stopping:'the previous CPU helper has not exited; replacement is waiting',
    counter_helper_failed:'the CPU helper failed',
    counter_helper_exited:'the CPU helper stopped before answering',
    counter_deadline:'the CPU helper did not answer within the time allowed',
    counter_busy:'the CPU helper was busy with another request for the time allowed',
    counter_response_invalid:'the CPU helper\'s answer was not a valid count',
    counter_response_oversized:'the CPU helper\'s answer was too long',
    counter_encode_failed:'the CPU helper could not encode this text',
    counter_interrupted:'the CPU helper was interrupted and stopped',
    counter_closed:'the CPU helper was closed',
    component_not_utf8:'this text cannot be sent as UTF-8, so it was not counted',
    provider_total_only:'the provider reports the whole input only; individual component counts are unknown'};
  const CONTEXT_REDUCED={previews_dropped:'previews dropped',tool_listing_dropped:'per-tool listing dropped',components_dropped:'sections dropped'};
  const contextTitle=c=>c.kind==='responses_input'?'advisor · host-approved input'
    :c.kind==='system_section'?'system · '+(c.source||'unknown')
    :c.kind==='tool_call'?'tool call · '+(c.name||'unnamed')+' · arguments · message '+c.message_index
    :c.kind==='message_part'?(c.role||'message')+' · text part '+c.part_index+' · message '+c.message_index
    :c.kind==='merged_components'?(c.role||'message')+' · '+c.merged+' further pieces merged · message '+c.message_index
    :(c.role||'message')+(c.name?' · '+c.name:'')+' · message '+c.message_index;
  const contextScope={content_text_only:'of this message\'s content text alone, not the whole message',part_text_only:'of this text part alone',
    arguments_text_only:'of the call\'s arguments text alone; its name, id and the template\'s wrapper are not counted',
    merged_text_as_one_piece:'of the merged text as one piece',schema_json_text_only:'of this schema\'s canonical JSON text, not the form the chat template renders',
    tools_array_json_text_only:'of the whole tools array\'s canonical JSON text, not the form the chat template renders'};
  // The label names the counter that was actually used: the CPU helper's counts are never called tokenizer_text.
  const contextTokens=(c,method)=>c.tokens_reason==='provider_total_only'
    ?'Component tokens: '+tokenCount(c.tokens,c.tokens_reason)
    :'Tokens ('+(method==='engine_source_tokenizer_text'?'engine_source_tokenizer_text':'tokenizer_text')+', '+(contextScope[c.tokens_scope]||'of this text alone')+'): '+tokenCount(c.tokens,c.tokens_reason);
  const contextPreviewNote=c=>c.preview_reason==='arguments_not_shown'?'Arguments are never shown here. The hash, size and count are of the arguments as sent.'
    :c.preview_reason==='see_parts'?'This message has several parts; its text parts are listed separately.'
    :c.preview_reason==='no_text'?'This message has no content text.'
    :c.preview_reason==='merged'?'Merged entry: no preview is kept for it.'
    :c.preview_reason==='record_byte_limit'?'Preview dropped to keep this record inside the journal\'s size limit. The original text is not retained.'
    :'Preview left out: this request\'s preview allowance was used up. The hash and size are of the whole text.';
  const contextWhy=code=>CONTEXT_WHY[code]||String(code||'no reason recorded');
  const tokenCount=(value,reason)=>Number.isInteger(value)?value.toLocaleString('en-US'):'unknown ('+contextWhy(reason)+')';
  const contextSize=n=>Number.isFinite(n)?bytes(n):'unknown size';
  const contextLabel=r=>[r.recipient||'unknown recipient',r.protocol==='openai_responses'&&('Responses · '+(r.purpose==='input_tokens'?'input count':'inference')),r.agent,r.model||'model unknown','attempt '+r.attempt,r.status,
    Number.isFinite(r.created_at)?new Date(r.created_at*1000).toLocaleTimeString():''].filter(Boolean).map(String).join(' · ');
  let contextEpoch=0,contextClear=null,liveContextClear=null;     // drop stale session previews immediately
  window.addEventListener('dream:session',()=>{++contextEpoch;contextClear?.();liveContextClear?.();});
  function contextDetail(data){
    const r=data.record,u=r.usage||{},t=r.tokenizer||{},q=r.request||{},out=[node('h3',contextLabel(r))];
    const responses=r.protocol==='openai_responses';
    const line=(label,value)=>out.push(node('p',label+': '+value,{class:'library-meta'}));
    line('Recipient',[r.recipient||'unknown',r.origin&&'origin '+r.origin,r.agent&&'agent '+r.agent,r.worker_id&&'worker '+r.worker_id,
      Number.isInteger(r.turn)&&'turn '+r.turn].filter(Boolean).join(' · '));
    line('Model',(r.model||'unknown')+(r.provider?' · provider '+r.provider:'')+' · attempt '+r.attempt+' of request group '+String(r.group_id).slice(0,12));
    line('HTTP exchange',[r.transport,r.status,Number.isInteger(r.http_status)&&'HTTP '+r.http_status,r.body,r.error_type].filter(Boolean).join(' · ')
      +'. This says how the exchange went, not whether the task was completed');
    line('Context window',Number.isInteger(r.window)?r.window.toLocaleString('en-US')+' tokens ('+(r.window_basis||'basis not recorded')+')':'unknown ('+(r.window_basis||'not recorded')+')');
    if(responses){
      const count=r.provider_count||{};
      line('Protocol','OpenAI Responses · '+(r.purpose==='input_tokens'?'input count preflight':'advisory inference'));
      line('Whole input counted by the provider',tokenCount(count.input_tokens,count.reason)+' · '+String(count.method||'not reported')+'. A count preflight is separate from inference usage');
      line('Inference input tokens reported',tokenCount(u.input_tokens,u.observed?u.input_tokens_reason:u.reason));
      line('Inference cached input tokens reported',tokenCount(u.cached_tokens,u.observed?u.cached_tokens_reason:u.reason));
      line('Inference output tokens reported',tokenCount(u.output_tokens,u.observed?u.output_tokens_reason:u.reason));
      line('Effective input SHA-256',String(q.input_sha256||'unknown')+' (model, input and the same four input controls in count and inference)');
      line('POST body SHA-256',String(q.body_sha256||'unknown'));
      line('Input controls',JSON.stringify(r.params||{}));
    }else{
      line('Prompt tokens the server reported for this attempt',tokenCount(u.prompt_tokens,u.observed?u.prompt_tokens_reason:u.reason));
      line('Cached prompt tokens the server reported',tokenCount(u.cached_tokens,u.observed?u.cached_tokens_reason:u.reason));
      line('Completion tokens the server reported',tokenCount(u.completion_tokens,u.observed?u.completion_tokens_reason:u.reason));
    }
    line('Dream version',(r.package_version||'unknown')+' (the package\'s version string; it does not identify uncommitted source) · inspector '+String(r.harness||data.harness||'unknown'));
    line('Text token counts',responses?'unknown per component: the provider reports the whole input only. No local tokenizer is started and no total is apportioned to components':t.method==='tokenizer_text'
      ?'tokenizer_text: a local tokenizer\'s count of each piece of text alone (tokenizer file sha256 '+String(t.digest).slice(0,12)+'…, bound by you to '+t.bound_model+'). Text-derived, not the engine\'s own count, and not additive: only the server\'s reported usage is the request\'s cost'
      :t.method==='engine_source_tokenizer_text'
      ?'engine_source_tokenizer_text: a local CPU helper built from the engine\'s tokenizer source counted each piece of text alone, using the tokenizer metadata of a GGUF file you bound to '+t.bound_model
        +' (counter identity '+String(t.digest).slice(0,12)+'…, GGUF metadata sha256 '+String(t.counter?.gguf_metadata_sha256).slice(0,12)+'…, helper sha256 '+String(t.counter?.helper_sha256).slice(0,12)+'…, vocabulary '+String(t.counter?.vocab_size)+', pre-tokenizer '+String(t.counter?.pre)+(t.counter?.declared_build?', build label you declared: '+String(t.counter.declared_build):'')
        +'). This is not a tokenizer.json count. It is not shown to be the serving engine\'s binary or checkpoint: the binding is your declaration. It leaves out the chat template, role markers, special tokens and tool and image formatting, and it is not additive: only the server\'s reported usage is the request\'s cost'
      :'unknown: '+contextWhy(t.reason)+(t.counter?.kind==='gguf_cpu_helper'?' (CPU helper counter)':'')+'. Nothing is estimated');
    line('Request',responses?'host-approved input · '+contextSize(q.bytes)+' canonical POST body · no chat messages, tools or images':[q.messages+' messages',q.tools+' tools',q.images+' images (never shown here)',contextSize(q.bytes)+(q.complete===false?' (of the messages that were hashed)':''),
      q.messages_omitted&&q.messages_omitted+' messages in the middle are not listed (hashed and sized only, not token-counted)',
      q.messages_not_digested&&q.messages_not_digested+' messages were not hashed: the inspection allowance was used up',
      q.components_dropped_for_bytes&&q.components_dropped_for_bytes+' sections dropped to fit the journal'].filter(Boolean).join(' · '));
    const reduced=(Array.isArray(r.reduced)?r.reduced:[]).map(x=>CONTEXT_REDUCED[x]||String(x));
    if(reduced.length)line('Reduced to fit the journal',reduced.join(', ')+'. The original content is not retained');
    const skipped=Object.entries(r.work?.skipped||{}).map(([why,n])=>n+' × '+contextWhy(why));
    if(skipped.length)line('Skipped while recording',skipped.join(' · '));
    const notCounted=Array.isArray(data.not_counted)?data.not_counted.map(String):[];
    if(notCounted.length)line('Not covered by any count here',notCounted.join('; '));
    for(const c of Array.isArray(r.components)?r.components:[]){
      const box=node('details',null,{class:'library-message'}),system=c.kind==='system_section';
      box.append(node('summary',contextTitle(c)
        +(c.sha256?' · '+contextSize(c.bytes)+' · sha256 '+String(c.sha256).slice(0,12)+'…':'')+(c.preview_omitted?' · no preview':c.preview_truncated?' · truncated':'')));
      const meta=text=>box.append(node('p',text,{class:'library-meta'}));
      meta('Source: '+(c.kind==='responses_input'?'host_approved_packet (the actual approved advisory input; no private recovery capsule or provider output is retained)':system?(c.source||'unknown')+(c.detail?' '+JSON.stringify(c.detail).slice(0,400):'')+' (recorded when the prompt was assembled; characters '+c.start+' to '+c.end+' of the system message)':'conversation'));
      meta(c.sha256?'SHA-256 of the actual text: '+c.sha256+' · '+contextSize(c.bytes)+' · '+c.chars+' characters':'No text hash for this entry'+(c.message_sha256?'; the whole message\'s SHA-256 is '+c.message_sha256:''));
      meta(contextTokens(c,t.method));
      if(c.kind==='tool_call')meta('Representation: '+String(c.representation||'unknown')+'.');
      if(c.kind==='merged_components')meta('Merged: '+Object.entries(c.merged_kinds||{}).map(([k,n])=>n+' '+k).join(', ')+'. This message had more pieces than one record lists.');
      if(c.kind==='message')meta([c.images?c.images+' images (not shown, not counted)':'',c.tool_call_count?c.tool_call_count+' tool calls (each listed separately below)':'',
        c.reasoning_chars?c.reasoning_chars+' characters of reasoning_content (not counted)':'',c.other_parts?c.other_parts+' other parts (not counted)':''].filter(Boolean).join(' · ')||'No images, tool calls or reasoning.');
      meta(c.preview_omitted?contextPreviewNote(c)
        :c.preview_truncated?'The preview below is truncated and redacted; the hash and size are of the whole text.'
        :'The preview below is the whole text, redacted where needed.');
      if(!c.preview_omitted){const pre=node('pre',String(c.preview||''));pre.style.whiteSpace='pre-wrap';pre.style.overflowWrap='anywhere';box.append(pre);}
      out.push(box);
    }
    const tools=r.tools&&typeof r.tools==='object'?r.tools:null;
    if(tools&&tools.count){
      const box=node('details',null,{class:'library-message'});
      box.append(node('summary','tool schemas · '+tools.count+(tools.sha256?' · '+contextSize(tools.bytes)+' · sha256 '+String(tools.sha256).slice(0,12)+'…':'')));
      const meta=text=>box.append(node('p',text,{class:'library-meta'}));
      meta('Source: the request\'s tools array. Representation: canonical JSON text (sorted keys), not the form the chat template renders.');
      meta(contextTokens(tools,t.method));
      if(tools.listed_dropped_for_bytes)meta('The per-tool listing ('+tools.listed_dropped_for_bytes+' schemas) was dropped to fit the journal.');
      for(const s of Array.isArray(tools.listed)?tools.listed:[]){
        meta(String(s.name||'unnamed')+' · '+(s.sha256?contextSize(s.bytes)+' · sha256 '+String(s.sha256).slice(0,12)+'…':'not hashed')+' · '+contextTokens(s,t.method)
          +(Array.isArray(s.parameters)&&s.parameters.length?' · parameters: '+s.parameters.map(String).join(', ')+(s.parameters_omitted?' and '+s.parameters_omitted+' more':''):''));
        if(s.preview){const pre=node('pre',String(s.preview)+(s.preview_truncated?' …':''));pre.style.whiteSpace='pre-wrap';pre.style.overflowWrap='anywhere';box.append(pre);}
      }
      if(tools.listed_omitted)meta(tools.listed_omitted+' more schemas are in the array\'s hash and count but are not listed.');
      out.push(box);
    }
    for(const text of Array.isArray(data.caveats)?data.caveats:[])out.push(node('p',String(text),{class:'lucid-note'}));
    return out;
  }
  function contextPanel(){
    const panel=node('section',null,{class:'lucid-styles lucid-context dream-panel','aria-label':'Effective context'});
    panel.style.overflowWrap='anywhere';
    const idle='Not read yet. Press Refresh context to see what this session\'s HTTP requests to a model carried. Nothing is read until you do.';
    const status=node('p',idle,{class:'lucid-note',role:'status','aria-live':'polite'});
    const picker=node('div',null),detail=node('div',null);
    let turn=0,listed=null,summary=idle;
    const say=(text,error=false)=>{status.textContent=text;status.dataset.error=String(error);};
    // The session this page believes it is showing, when it knows one. An answer is kept only if nothing moved since
    // its request began: the same request turn, Lucid view, session epoch (so A -> B -> A is still a change) and
    // client session id, with the panel still on the page. A stale answer is dropped whether it succeeded or failed.
    const clientSession=()=>{const id=window.DREAM_SESSION?.session_id;return typeof id==='string'&&id?id:null;};
    const guard=()=>{const mine=++turn,view=lucidView,epoch=contextEpoch,sid=clientSession();
      const current=()=>mine===turn&&view===lucidView&&epoch===contextEpoch&&sid===clientSession()&&panel.isConnected;
      current.session=sid;return current;};
    const clear=()=>{++turn;listed=null;summary=idle;picker.replaceChildren();detail.replaceChildren();say(idle);};
    // The server answers for the session IT is showing. When that is not the one this page was showing as the request
    // began (the server moved on before this page heard of it), nothing of the answer is shown.
    const foreign=(data,current)=>{const server=typeof data?.session_id==='string'?data.session_id:null;
      return current.session!==null&&server!==current.session;};
    const moved='The session changed while this was loading, so nothing is shown. Press Refresh context.';
    async function open(id){
      const current=guard(),session=listed;
      detail.replaceChildren();      // the earlier choice's preview goes at once, not when the new one arrives
      try{
        if(!/^[0-9a-f]{32}$/.test(id))throw Error('That request id is not valid. Press Refresh context.');
        const data=await api('/api/lucid/context/'+encodeURIComponent(id));
        if(!current())return;
        if(foreign(data,current)||(data.session_id??null)!==session){clear();say(moved,true);return;}
        if(data.record?.request_id!==id)throw Error('The server answered for a different request. Press Refresh context.');
        detail.replaceChildren(...contextDetail(data));say(summary);
      }catch(e){if(current()){detail.replaceChildren();say(e.message,true);}}
    }
    async function load(){
      const current=guard();listed=null;picker.replaceChildren();detail.replaceChildren();say('Reading the recorded requests…');
      try{
        const data=await api('/api/lucid/context');
        if(!current())return;
        if(foreign(data,current)){clear();say(moved,true);return;}
        listed=data.session_id??null;
        const rows=(Array.isArray(data.records)?data.records:[]).filter(r=>r&&/^[0-9a-f]{32}$/.test(r.request_id));
        if(!rows.length){summary=String(data.empty_note||'No request context has been recorded for this session yet.');say(summary);return;}
        const select=field(picker,'Request (recipient · model · attempt)','select',{'aria-label':'Recorded request'});select.style.maxWidth='100%';
        for(const r of rows)select.append(node('option',contextLabel(r),{value:r.request_id}));
        select.onchange=()=>open(select.value);
        summary=rows.length+' recorded request attempt'+(rows.length===1?'':'s')+', newest first. '+String(data.coverage?.note||'');
        say(summary);await open(select.value);
      }catch(e){if(current())say(e.message,true);}
    }
    contextClear=clear;     // the newest panel is the one on the page
    const actions=node('div',null,{class:'library-actions'});actions.append(button('Refresh context',()=>load(),{class:'lucid-context-refresh'}));
    panel.append(node('h2','Effective context'),node('p','A bounded preview journal of what each HTTP request this session sent to a model carried: the sections of its prompt with their sources, hashes and sizes captured as it left, short redacted previews, and the token counts the server reported. It is not a copy of the request: text a preview leaves out is not retained. Requests a provider\'s own SDK or CLI assembles are not observed.',{class:'lucid-note'}),actions,status,picker,detail);
    return panel;
  }
  // Context rewriting is a live, session-bound control; saved defaults are separate.
  const contextRewrite = {data:null, busy:false, epoch:0, request:0, error:'', readError:'', notice:'', listeners:new Set()};
  const rewriteIdentity=()=>window.DREAM_SESSION?.session_id||'';
  const rewriteLabel=data=>!data?'…':data.mode==='off'?'Off':({auto:'Auto',manual:'Manual',turn:'Every turn',step:'Every step',
    threshold:'At '+(Number(data.rewrite_tokens)>=1000?(Number(data.rewrite_tokens)/1000).toLocaleString()+'k':data.rewrite_tokens)})[data.schedule]||'Manual';
  function notifyRewrite(){for(const listener of contextRewrite.listeners)listener();}
  async function rewriteRequest(op, values={}){
    const sid=rewriteIdentity(),epoch=contextRewrite.epoch,request=++contextRewrite.request;
    if(!sid)throw Error('Connect an agent to manage its context.');
    const reply=await api('/api/control',{action:'context_management',op,session_id:sid,...values});
    if(epoch!==contextRewrite.epoch||request!==contextRewrite.request||sid!==rewriteIdentity())return null;
    if(reply.ok!==true)throw Error(reply.error||'Dream did not confirm the context change.');
    const data=reply.result;
    if(!data||data.session_id!==sid)throw Error('Context response belongs to another session. Refresh before trying again.');
    contextRewrite.data=data;contextRewrite.readError='';if(op!=='status')contextRewrite.error='';
    // A local rewrite can change working context without a model turn/statistics
    // event. Use only this session's validated estimate, never provider usage.
    if(data.supported!==false&&data.available===true&&Number.isFinite(data.tokens)&&data.tokens>=0&&Number.isFinite(data.window)&&data.window>0){
      window.dispatchEvent(new CustomEvent('dream:event',{detail:{m:{kind:'context_budget',data:{input_tokens:data.tokens,window:data.window,estimated:true,method:'current working context estimate'}},replay:false}}));
    }
    notifyRewrite();return data;
  }
  async function changeRewrite(op,values){
    if(contextRewrite.busy)return null;
    const epoch=contextRewrite.epoch;contextRewrite.busy=true;contextRewrite.error='';contextRewrite.notice='';notifyRewrite();
    try{return await rewriteRequest(op,values);}
    catch(error){if(epoch===contextRewrite.epoch){contextRewrite.error=error.message;notifyRewrite();}return null;}
    finally{if(epoch===contextRewrite.epoch){contextRewrite.busy=false;notifyRewrite();}}
  }
  async function readRewrite(){
    if(contextRewrite.busy||!rewriteIdentity())return;
    const epoch=contextRewrite.epoch,request=contextRewrite.request+1;
    try{await rewriteRequest('status');}
    catch(error){
      if(epoch===contextRewrite.epoch&&request===contextRewrite.request){
        contextRewrite.readError=error.message;notifyRewrite();
      }
    }
  }
  function rewriteValues(data){return {mode:data.mode||'off',schedule:data.schedule||'auto',
    rewrite_at:data.rewrite_at??50,rewrite_tokens:data.rewrite_tokens??64000,target:data.target??25,
    companion_model:data.companion_model||''};}
  function resetRewrite(){contextRewrite.epoch++;contextRewrite.data=null;contextRewrite.error='';contextRewrite.readError='';contextRewrite.notice='';contextRewrite.busy=false;document.getElementById('ctx-reset-dialog')?.close();notifyRewrite();readRewrite();}
  async function recoverContext(operation){
    if(contextRewrite.busy)return;
    const sid=rewriteIdentity(),epoch=contextRewrite.epoch;
    if(!sid)return;
    contextRewrite.busy=true;contextRewrite.error='';contextRewrite.notice=operation==='reset'?'Resetting working context…':'Compacting working context…';notifyRewrite();
    try{
      const reply=await api('/api/control',{action:'session_recovery',operation,argument:'',session_id:sid});
      if(epoch!==contextRewrite.epoch||sid!==rewriteIdentity())return;
      if(reply.ok!==true||!Array.isArray(reply.result?.notices))throw Error(reply.error||'Dream did not confirm recovery. Check the chat before retrying.');
      // The backend publishes history and notices through the shared event bus.
      // Keep this receipt separate: replaying it here would duplicate the chat.
      contextRewrite.notice=reply.result.notices.join(' ')||(operation==='reset'?'Working context reset. Saved history and files remain.':'Context compacted.');
    }catch(error){if(epoch===contextRewrite.epoch&&sid===rewriteIdentity()){contextRewrite.notice='';contextRewrite.error=error.message;}}
    finally{if(epoch===contextRewrite.epoch&&sid===rewriteIdentity()){contextRewrite.busy=false;notifyRewrite();}}
  }
  function confirmContextReset(){
    if(contextRewrite.busy||!rewriteIdentity())return;
    document.getElementById('ctx-reset-dialog')?.remove();
    const sid=rewriteIdentity(),epoch=contextRewrite.epoch;
    const dialog=node('dialog',null,{id:'ctx-reset-dialog',class:'cw-dialog ctx-reset-dialog','aria-labelledby':'ctx-reset-title','aria-describedby':'ctx-reset-description'});
    const cancel=button('Cancel',()=>dialog.close());
    const confirm=button('Reset working context',()=>{
      dialog.close();
      if(epoch===contextRewrite.epoch&&sid===rewriteIdentity())recoverContext('reset');
    });
    const actions=node('div',null,{class:'library-actions'});actions.append(cancel,confirm);
    dialog.append(node('h2','Reset context?',{id:'ctx-reset-title'}),node('p','Start with empty working context for this session. Saved conversation history and project files remain. Your unsent draft is kept. This does not restart Dream or reload the model.',{id:'ctx-reset-description'}),actions);
    dialog.addEventListener('close',()=>{dialog.remove();$('ctx-reset-now')?.focus();},{once:true});
    document.body.append(dialog);dialog.showModal();cancel.focus();
  }
  let rewriteSession=rewriteIdentity();
  window.addEventListener('dream:session',()=>{const next=rewriteIdentity();if(next!==rewriteSession){rewriteSession=next;resetRewrite();}});
  window.addEventListener('dream:project-reset',()=>{rewriteSession='';resetRewrite();});
  function mountRewriteControl(){
    const anchor=$('cw-context')||$('perf');if(!anchor||$('ctx-rewrite'))return;
    const wrap=node('span',null,{class:'ctx-rewrite-controls'});
    const cycle=button('Ctx Rewrite · …',async()=>{
      const data=contextRewrite.data;if(!data||contextRewrite.busy)return;
      const values=rewriteValues(data),order=['off','auto','manual','turn','threshold'];
      const previous=data.mode==='off'?'off':data.schedule;
      const next=order[(Math.max(0,order.indexOf(previous))+1)%order.length];
      values.mode=next==='off'?'off':data.manager==='companion'?'companion':'self';
      if(next!=='off')values.schedule=next;
      await changeRewrite('configure',values);
    },{id:'ctx-rewrite',class:'cw-context','aria-label':'Ctx Rewrite: loading','aria-describedby':'ctx-rewrite-feedback'});
    const details=button('⚙',()=>openRewriteDetails(),{id:'ctx-rewrite-settings',class:'cw-context',
      'aria-label':'Context rewrite settings and history','aria-haspopup':'dialog',title:'Context rewrite settings, Review now, and history'});
    const feedback=node('span','',{id:'ctx-rewrite-feedback',class:'ctx-rewrite-feedback',role:'status','aria-live':'polite'});
    const recovery=node('span',null,{class:'ctx-recovery-actions',role:'group','aria-label':'Context actions'});
    const compact=button('Compact',()=>recoverContext('compact'),{id:'ctx-compact-now',class:'cw-context',title:'Reduce working context locally, without a model request.'});
    const rewrite=button('Rewrite',async()=>{
      const data=await changeRewrite('review');
      if(data){
        const attempt=data.maintenance||{},result=String(attempt.result||'').replaceAll('_',' ');
        if(attempt.error||['unavailable','error','failed'].includes(attempt.result)||['error','failed'].includes(attempt.state)){
          contextRewrite.error=String(attempt.error||'Rewrite did not run: '+(result||attempt.state)+'. Check context rewrite settings.');contextRewrite.notice='';
        }else if(data.mode==='off'){
          contextRewrite.error='Rewriting is off. Choose Auto or Manual with the Ctx Rewrite control, then try again.';contextRewrite.notice='';
        }else contextRewrite.notice=['no_change','rewritten'].includes(attempt.result)?'Rewrite review completed: '+result+'.':'Rewrite status: '+String(result||attempt.state||'No result reported. Check context rewrite settings.').replaceAll('_',' ');
        notifyRewrite();
      }
    },{id:'ctx-review-now',class:'cw-context','aria-describedby':'ctx-rewrite-action-help'});
    const rewriteHelp=node('span','Rewriting is off. Choose Auto or Manual with the Ctx Rewrite control to use Rewrite.',{id:'ctx-rewrite-action-help',class:'ctx-action-help'});
    const reset=button('Clear ctx',confirmContextReset,{id:'ctx-reset-now',class:'cw-context','aria-haspopup':'dialog'});
    recovery.append(compact,rewrite,reset);
    wrap.append(cycle,details,recovery,rewriteHelp,feedback);anchor.after(wrap);
    // DREAM-458 (owner, 2026-11-15): a conversation on Claude, Codex, Grok or Gemini keeps its own context, so Dream
    // cannot rewrite, compact or clear it -- every control here stays off for it. DREAM-487 (owner, 2026-11-17): the
    // explanatory sentence wrapped and disturbed the prompt area, so it is gone; the greyed controls plus the pill's
    // "not available" label and tooltip carry the meaning without any visible body text.
    // DREAM-642 (owner, 2026-11-19): the off-guidance sentence did the same, and so did a result message. Nothing
    // written here may change the layout under the prompt box: the guidance is for screen readers (the disabled
    // Rewrite button's tooltip says it), and a result message floats over the page and goes away by itself.
    const OFF_HELP=rewriteHelp.textContent;
    let feedbackTimer=0,feedbackSaid='';feedback.hidden=true;
    const placeFeedback=()=>{if(feedback.hidden)return;const at=cycle.getBoundingClientRect(),high=feedback.offsetHeight,below=at.bottom+6;
      feedback.style.left=Math.max(8,Math.min(at.left,innerWidth-feedback.offsetWidth-8))+'px';
      feedback.style.top=(below+high+8<=innerHeight?below:Math.max(8,at.top-6-high))+'px';};
    window.addEventListener('resize',placeFeedback);
    const update=()=>{const data=contextRewrite.data,unsupported=data?.supported===false,label=unsupported?'not available':rewriteLabel(data);
      cycle.textContent='Ctx Rewrite · '+(data?label:rewriteIdentity()?'…':'Off');
      wrap.dataset.unsupported=String(unsupported);   // DREAM-642: its three switched-off actions give way in a narrow window
      cycle.setAttribute('aria-label',unsupported?'Ctx Rewrite: not available in this conversation.':'Ctx Rewrite: '+(data?label:'unavailable')+'. Activate to cycle Off, Auto, Manual, Every turn, At threshold.');
      cycle.setAttribute('aria-busy',String(contextRewrite.busy));
      cycle.dataset.enabled=String(Boolean(data&&!unsupported&&data.mode!=='off'));
      cycle.disabled=contextRewrite.busy||!data||data.supported===false;
      cycle.title=data?.supported===false?(data.reason||data.error||'This session does not expose its context to Dream.'):
        'Cycle Off → Auto → Manual → Every turn → At threshold. Reviews use model requests. Open settings for the file and actual results.';
      for(const action of [compact,rewrite,reset])action.disabled=contextRewrite.busy||!rewriteIdentity()||data?.supported===false;
      rewrite.disabled=rewrite.disabled||!data||data.mode==='off';
      rewriteHelp.textContent=OFF_HELP;
      rewriteHelp.hidden=unsupported||data?.mode!=='off';
      rewrite.title=data?.mode==='off'?rewriteHelp.textContent:'Ask the configured context manager to review and rewrite eligible context.';
      details.disabled=contextRewrite.busy;
      const error=contextRewrite.error||contextRewrite.readError,said=error||contextRewrite.notice;
      if(said!==feedbackSaid){feedbackSaid=said;feedback.textContent=said;feedback.hidden=!said;clearTimeout(feedbackTimer);placeFeedback();
        if(said&&!contextRewrite.busy)feedbackTimer=setTimeout(()=>{feedback.hidden=true;},error?12000:6000);}
      feedback.dataset.error=String(Boolean(error));
    };
    contextRewrite.listeners.add(update);update();readRewrite();
    setInterval(()=>{if(!document.hidden&&rewriteIdentity())readRewrite();},5000);
  }
  let rewriteDialog=null;
  function openRewriteDetails(){
    if(!rewriteDialog){
      rewriteDialog=node('dialog',null,{class:'cw-dialog ctx-rewrite-dialog','aria-label':'Context rewrite settings and history'});
      const close=button('Close',()=>rewriteDialog.close(),{'aria-label':'Close context rewrite settings'});
      rewriteDialog.append(close);document.body.append(rewriteDialog);
      rewriteDialog.addEventListener('close',()=>{$('ctx-rewrite-settings')?.focus();});
    }
    rewriteDialog.querySelector('.lucid-live-context')?.remove();
    rewriteDialog.append(liveContextPanel({inDialog:true}));rewriteDialog.showModal();readRewrite();
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',mountRewriteControl,{once:true});
  else mountRewriteControl();
  function liveContextPanel({inDialog=false}={}){
    const number=value=>typeof value==='number'&&Number.isFinite(value)?value.toLocaleString():'Unavailable';
    const panel=node('section',null,{class:'lucid-styles lucid-live-context dream-panel','aria-label':'Live model context'});
    const status=node('p','Reading this session’s live context…',{class:'lucid-note',role:'status','aria-live':'polite'});
    const identity=node('p','',{class:'lucid-note','aria-label':'Context owner'});
    const path=node('p','',{class:'lucid-note','aria-label':'Context file path'}),text=node('pre','',{'aria-label':'Live context file',tabindex:'0'});
    const history=node('div','',{'aria-label':'Context edit history'}),outcome=node('div','',{'aria-label':'Last context review'});
    const details=node('details'),summary=node('summary','Context file contents');details.append(summary,text);
    const form=node('form',null,{class:'ctx-rewrite-form','aria-label':'Context rewrite configuration'});
    const mode=field(form,'Manager','select',{'aria-label':'Context rewrite manager'});
    for(const [key,label] of [['off','Off'],['self','Main model'],['companion','Companion']])mode.append(node('option',label,{value:key}));
    const schedule=field(form,'Schedule','select',{'aria-label':'Context rewrite schedule'});
    for(const [key,label] of [['auto','Auto'],['manual','Manual — Review now'],['turn','Every completed turn'],['step','Every model step'],['threshold','At token threshold']])schedule.append(node('option',label,{value:key}));
    const threshold=field(form,'At threshold (tokens)','input',{type:'number',min:'4096',max:'2000000',step:'1',required:'','aria-label':'Context rewrite token threshold'});
    const auto=field(form,'Auto pressure point (% of window)','input',{type:'number',min:'10',max:'90',step:'1',required:'','aria-label':'Auto review percentage'});
    const target=field(form,'Rewrite target (% of window)','input',{type:'number',min:'5',max:'80',step:'1',required:'','aria-label':'Context rewrite target percentage'});
    // DREAM-439 (owner, 2026-11-14): the companion is chosen from this session provider's model list, never typed.
    // The list is read only once Companion is in use; a saved model missing from it stays selectable.
    const companion=field(form,'Companion model (optional)','select',{'aria-label':'Context companion model'});
    const companionNote=node('p','',{class:'lucid-note'});companion.parentElement.append(companionNote);
    let companionCatalog=null,companionKey='';
    function drawCompanion(selected){
      const rows=companionCatalog?.models||[];
      companion.replaceChildren(node('option','Same as conversation model',{value:''}));
      for(const row of rows)companion.append(node('option',(row.label||row.id)+(row.suggested?' · suggested':''),{value:row.id}));
      if(selected&&!rows.some(row=>row.id===selected))companion.append(node('option',selected+' · saved',{value:selected}));
      companion.value=selected||'';
      if(companionCatalog&&window.DreamModelCatalog)companionNote.textContent=window.DreamModelCatalog.describe(companionCatalog,selected);
    }
    async function loadCompanion(){
      const provider=contextRewrite.data?.provider,key=JSON.stringify([provider,rewriteIdentity()]);
      if(companion.disabled||!provider||!window.DreamModelCatalog||key===companionKey)return;
      companionKey=key;companionCatalog=null;companionNote.textContent='Loading models…';
      let result;
      try{result=await window.DreamModelCatalog.read(provider,'shared');}
      catch(error){result={state:'error',models:[],error:error.message};}
      if(key!==companionKey)return;
      companionCatalog=result;drawCompanion(companion.value);
    }
    drawCompanion('');
    const help=node('p','Manual reviews only when you choose Review now. Every turn reviews after a completed user turn; Every model step reviews between model requests, including tool loops. Auto adapts to context growth and window pressure, and can review before its pressure point. At threshold uses the token count. Reviews may use paid provider requests.',{class:'lucid-note'});
    let dirty=false,observedSession=rewriteIdentity(),historyVersion=null;
    const adapt=()=>{threshold.disabled=schedule.value!=='threshold';auto.disabled=schedule.value!=='auto';companion.disabled=mode.value!=='companion';loadCompanion();};
    form.oninput=()=>{dirty=true;adapt();};form.onchange=()=>{dirty=true;adapt();};
    const apply=node('button','Apply to this session',{type:'submit'});form.append(apply);
    form.onsubmit=async event=>{event.preventDefault();if(!form.reportValidity())return;
      if(Number(target.value)>=Number(auto.value)){status.textContent='The rewrite target must be below the Auto review percentage.';return;}
      const applied=await changeRewrite('configure',{mode:mode.value,schedule:schedule.value,
        rewrite_at:Number(auto.value),rewrite_tokens:Number(threshold.value),target:Number(target.value),companion_model:companion.value});
      if(applied){dirty=false;render();}
    };
    const actions=node('div',null,{class:'library-actions'});
    const review=button('Review now',()=>changeRewrite('review',{}));
    actions.append(review,button('Refresh live context',()=>readRewrite()));
    const view=lucidView;
    function render(){
      if(!panel.isConnected)return;
      const data=contextRewrite.data,sid=rewriteIdentity();
      if(sid!==observedSession){dirty=false;observedSession=sid;historyVersion=null;companionCatalog=null;companionKey='';companionNote.textContent='';identity.textContent='';text.textContent='';path.textContent='';history.replaceChildren();outcome.replaceChildren();}
      const values=rewriteValues(data||{});
      if(!dirty){mode.value=values.mode;schedule.value=values.schedule;
        threshold.value=values.rewrite_tokens;auto.value=values.rewrite_at;target.value=values.target;drawCompanion(values.companion_model);adapt();}
      const locked=contextRewrite.busy||!data||data.supported===false;
      apply.disabled=locked;mode.disabled=locked;schedule.disabled=locked;target.disabled=locked;
      threshold.disabled=locked||schedule.value!=='threshold';auto.disabled=locked||schedule.value!=='auto';
      companion.disabled=locked||mode.value!=='companion';loadCompanion();
      review.disabled=locked||data.mode==='off';
      form.setAttribute('aria-busy',String(contextRewrite.busy));
      const error=contextRewrite.error||contextRewrite.readError;
      if(!data){status.textContent=error||(sid?'Reading this session’s live context…':'Connect an agent to manage its context.');return;}
      status.textContent=error||(data.supported===false?(data.reason||data.error||'This native SDK/CLI session does not expose its context to Dream.'):
        'Selected: '+rewriteLabel(data)+' · '+(data.manager==='companion'?'Companion':'Main model')+'. '+
        (data.available?`${number(data.tokens)} of ${number(data.window)} estimated tokens · ${number(data.message_count)} blocks · revision ${number(data.revision)}`:
          data.mode==='off'?'Rewriting is off. No review will be scheduled.':'No context file yet. It is created when this agent starts its next turn.'));
      identity.textContent='Chat context: '+[data.provider||'Provider unreported',data.model||'Model unreported'].join(' · ')+' · Session '+sid;
      path.textContent=data.path||'';if(text.textContent!==(data.text||''))text.textContent=data.text||'';
      summary.textContent='Working context Markdown'+(data.truncated?' (preview truncated)':'');
      const attempt=data.maintenance||{};outcome.replaceChildren(node('h3','Last review'));
      const result=attempt.result;
      outcome.append(node('p',`Status: ${String(attempt.state||'idle').replaceAll('_',' ')}${result?' · Last result: '+String(result).replaceAll('_',' '):' · No review result yet.'}${attempt.last_attempt?' · '+attempt.last_attempt:''}`,{class:'lucid-note'}));
      if(attempt.model)outcome.append(node('p','Reviewed by '+attempt.model+(attempt.manager==='companion'?' (companion)':''),{class:'lucid-note'}));
      if(attempt.before!==undefined||attempt.after!==undefined)outcome.append(node('p',`${number(attempt.before)} → ${number(attempt.after)} estimated tokens · revision ${number(attempt.revision)}`,{class:'lucid-note'}));
      if(attempt.error)outcome.append(node('p',String(attempt.error),{class:'lucid-note'}));
      const diff=attempt.diff||data.diff;
      if(typeof diff==='string'&&diff){const expand=node('details');expand.append(node('summary','Review diff'),node('pre',diff,{tabindex:'0'}));outcome.append(expand);}
      const version=JSON.stringify([data.history||[],data.maintenance_history||[]]);
      if(version!==historyVersion){
        historyVersion=version;
        const opened=new Set([...history.querySelectorAll('details[open][data-context-edit]')].map(n=>n.dataset.contextEdit));
        history.replaceChildren(node('h3','Recent edits'));
        for(const edit of (Array.isArray(data.history)?data.history:[]).slice(-20).reverse()){
          const entry=node('details',null,{'data-context-edit':String(edit.revision)});
          entry.open=opened.has(String(edit.revision));
          entry.append(node('summary',`${edit.undo?'Undo':'Edit'} ${number(edit.revision)} · ${number(edit.tokens_before)} → ${number(edit.tokens_after)} estimated tokens`));
          entry.append(node('p',`${(edit.pinned_restored||[]).length} locked blocks restored · ${(edit.deleted||[]).length} removed · ${(edit.added||[]).length} added`,{class:'lucid-note'}));
          const changes=Array.isArray(edit.changes)?edit.changes:[];
          if(!changes.length)entry.append(node('p','Before/after previews were not recorded for this edit.',{class:'lucid-note'}));
          for(const change of changes){
            const block=node('section',null,{'aria-label':'Changed context block '+String(change.id||'')});
            block.append(node('h4','Block '+String(change.id||'')),node('p','Before'),
              node('pre',String(change.before??''),{tabindex:'0','aria-label':'Before context edit'}),node('p','After'),
              node('pre',String(change.after??''),{tabindex:'0','aria-label':'After context edit'}));
            if(change.truncated)block.append(node('p','Preview truncated. Full context versions are retained on disk.',{class:'lucid-note'}));
            entry.append(block);
          }
          if(Array.isArray(edit.edited)&&edit.edited.length>changes.length)entry.append(node('p',
            `Showing ${changes.length} of ${edit.edited.length} edited blocks.`,{class:'lucid-note'}));
          history.append(entry);
        }
        if(!data.history?.length)history.append(node('p','No context edits applied yet.',{class:'lucid-note'}));
        if(data.maintenance_history?.length){const journal=node('details',null,{'data-context-edit':'attempts'});journal.open=opened.has('attempts');journal.append(node('summary','Review attempts'));
          for(const item of data.maintenance_history.slice(-20).reverse())journal.append(node('p',
            [item.time||item.last_attempt, item.event||item.result||item.state, item.error].filter(Boolean).join(' · '),{class:'lucid-note'}));
          history.append(journal);}
      }
    }
    contextRewrite.listeners.add(render);
    const clear=()=>{historyVersion=null;identity.textContent='';text.textContent='';path.textContent='';history.replaceChildren();outcome.replaceChildren();status.textContent='Session changed. Waiting for its live context.';};
    if(!inDialog)liveContextClear=clear;
    panel.append(node('h2','Ctx Rewrite'),node('p','Working context is kept in a Markdown file on disk, separate from durable Memories. Dream rewrites only eligible history; protected instructions stay. Viewing or refreshing sends no model request. Overflow handling remains a separate safety net.',{class:'lucid-note'}),identity,status,form,help,actions,outcome,path,details,history);
    const timer=setInterval(()=>{if(!panel.isConnected||(!inDialog&&view!==lucidView)){clearInterval(timer);contextRewrite.listeners.delete(render);return;}
      if(!document.hidden&&(inDialog?rewriteDialog?.open:document.documentElement.dataset.dreamView==='memory'))readRewrite();},3000);
    setTimeout(()=>{render();readRewrite();},0);return panel;
  }
  const styleScope=()=>JSON.stringify([window.DREAM_SESSION?.workspace??null,window.DREAM_SESSION?.session_id??null]);
  let styleEpoch=0,styleObserved=styleScope();
  function resetStyleScope(force=false){
    const next=styleScope();if(!force&&next===styleObserved)return;styleObserved=force?null:next;styleEpoch++;
    // Keep an open file editor intact; only the response-style controls are invalidated.
    memory.detail.querySelector('.lucid-styles[aria-label="Response style"]')?.replaceChildren(node('h2','Response style'),node('p','Loading response styles for this workspace…',{role:'status'}));
    if(!force&&!memory.root.hidden&&!openMemory)drawLucidBoard().catch(error=>report(memory,error.message,true));
  }
  window.addEventListener('dream:project-reset',()=>resetStyleScope(true));
  window.addEventListener('dream:session',()=>resetStyleScope());
  async function drawLucidBoard(){
    const view=lucidView,epoch=styleEpoch,scope=styleScope();
    let data,settingsReply;
    try{[data,settingsReply]=await Promise.all([api('/api/lucid'),api('/api/control',{action:'settings_get'}).catch(()=>null)]);}
    catch(error){if(epoch!==styleEpoch||scope!==styleScope()||view!==lucidView)return;throw error;}
    if(epoch!==styleEpoch||scope!==styleScope()||view!==lucidView||openMemory)return;
    const origin=settingsReply?.ok===true?settingsReply.result:null,session=window.DREAM_SESSION;
    const identityReady=origin&&(typeof origin.workspace==='string'||origin.workspace===null)&&typeof origin.session_id==='string'&&origin.session_id&&
      origin.workspace===(data.workspace||null)&&(!session||(origin.workspace===(session.workspace??null)&&(origin.settings_session_kind==='startup'||origin.session_id===session.session_id)));
    const board=node('div',null,{class:'lucid-board'});
    const column=(title,note,files)=>{const col=node('section',null,{class:'lucid-column dream-panel','aria-label':title});
      col.append(node('h2',title),node('p',note,{class:'lucid-note'}));
      for(const f of files){const card=button('',safe(memory,()=>openLucidFile(f)),{class:'lucid-file dream-card','data-key':f.scope+'/'+f.key});
        card.append(node('strong',f.label),node('span',f.problem||f.about),node('small',f.problem?'Unavailable':(f.exists?(f.size+' bytes'):'Not created yet')+(f.editable?'':' · read-only')));
        if(f.problem)card.disabled=true;
        col.append(card);}
      if(!files.length)col.append(node('p','Start Dream in a project folder to see its files here.',{class:'lucid-note'}));
      return col;};
    board.append(column('Global','Read in every session, whatever the project.',data.global),
                 column('Current project',data.workspace||'No project open',data.project),
                 liveContextPanel(),contextPanel());
    const styles=node('section',null,{class:'lucid-styles dream-panel','aria-label':'Response style'});
    styles.append(node('h2','Response style'),node('p','How Dream words its replies. A change applies to the next session.',{class:'lucid-note'}));
    if(!identityReady)styles.append(node('p','Refresh Memories to change response style: the workspace identity is unavailable.',{class:'lucid-note',role:'status'}));
    const shown=node('div',null,{class:'lucid-style-text',role:'region','aria-live':'polite'});
    const grid=node('div',null,{class:'lucid-style-grid'});
    for(const st of data.styles){const card=button('',()=>{grid.querySelectorAll('[aria-pressed]').forEach(n=>n.setAttribute('aria-pressed','false'));
        card.setAttribute('aria-pressed','true');shown.replaceChildren(node('h3',st.label),node('p',st.summary),...(st.text?[node('pre',st.text)]:[]),
          st.active?node('p','In use for new sessions.',{class:'lucid-note'}):button('Use for new sessions',safe(memory,async()=>{
            // saved where the style in use comes from: a project value wins over the global one (Codex re-review #8)
            if(!identityReady||epoch!==styleEpoch||scope!==styleScope())return;
            const saveScope=data.style_source==='project'?'project':'global';
            let answer;
            try{answer=await api('/api/control',{action:'settings_save',key:'behaviour.response_style',value:st.key,scope:saveScope,expected_workspace:origin.workspace,expected_session_id:origin.session_id});}
            catch(error){if(epoch!==styleEpoch||scope!==styleScope())return;throw error;}
            if(epoch!==styleEpoch||scope!==styleScope())return;
            if(answer?.ok!==true||answer.result?.settings?.workspace!==origin.workspace||answer.result?.settings?.session_id!==origin.session_id)throw new Error('Refresh Memories: the settings response belongs to another workspace or session.');
            report(memory,st.label+' will be used from the next session (/new starts one)'+(saveScope==='project'?' in this project.':'.'));await drawLucidBoard();}),{class:'primary',...(!identityReady?{disabled:''}:{})}));},
        {class:'lucid-style dream-card','aria-pressed':'false','data-style':st.key});
      card.append(node('strong',st.label),node('small',st.active?'In use':st.summary));if(st.active)card.classList.add('lucid-active');grid.append(card);}
    styles.append(grid,shown);board.append(styles);memory.detail.replaceChildren(board);
  }
  async function openLucidFile(f){
    if(memoryDirty&&!confirm('Discard your unsaved changes?'))return;
    memoryDirty=false;const view=++lucidView;
    lucidReturn='.lucid-file[data-key="'+CSS.escape(f.scope+'/'+f.key)+'"]';
    const data=await api('/api/lucid/'+f.scope+'/'+f.key);if(view!==lucidView)return;
    if(memoryDirty&&!confirm('Discard your unsaved changes?'))return;   // typed while this was loading
    openMemory={key:'file/'+f.scope+'/'+f.key};memoryDirty=false;
    const box=node('div',null,{class:'memory-editor lucid-editor'});
    const text=node('textarea',null,{'aria-label':f.label+' text',spellcheck:'false'});text.value=data.text;text.readOnly=!data.editable;
    text.oninput=()=>{memoryDirty=true;};let stamp=data.stamp;
    const back=button('Back to Memories',safe(memory,async()=>{if(memoryDirty&&!confirm('Discard your unsaved changes?'))return;
      memoryDirty=false;openMemory=null;lucidView++;drawMemory();await drawLucidBoard();refocus();}));
    const actions=node('div',null,{class:'library-actions'});
    if(data.editable)actions.append(button('Save',safe(memory,async()=>{const sent=text.value,mine=openMemory;
      const saved=await api('/api/lucid/'+f.scope+'/'+f.key,{text:sent,stamp});
      stamp=saved.stamp;if(openMemory===mine)memoryDirty=text.value!==sent;   // this editor's typing only (Codex re-review #6)
      report(memory,saved.warning||('Saved '+saved.path),Boolean(saved.warning));}),{class:'primary'}));
    actions.append(back);
    box.append(node('h2',f.label),node('p',data.about,{class:'lucid-note'}),node('p',data.path,{class:'memory-path'}),text,actions);
    memory.detail.replaceChildren(box);drawMemory();text.focus();
  }
  function refocus(){const target=lucidReturn&&memory.root.querySelector(lucidReturn);lucidReturn=null;target?.focus();}
  async function openMem(m){
    if(memoryDirty&&!confirm('Discard your unsaved changes?'))return;
    lucidReturn='.memory-row [data-key="'+CSS.escape(m.scope+'/'+m.name)+'"]';
    memoryDirty=false;const view=++lucidView;const data=await api('/api/memory/'+m.scope+'/'+encodeURIComponent(m.name));if(view!==lucidView)return;
    if(memoryDirty&&!confirm('Discard your unsaved changes?'))return;
    openMemory={key:m.scope+'/'+m.name,...m};memoryDirty=false;
    const editor=openMemory;
    let version=data.version;
    const box=node('div',null,{class:'memory-editor'});
    const text=node('textarea',null,{'aria-label':'Memory text',spellcheck:'false'});text.value=data.text;text.oninput=()=>{memoryDirty=true;};
    const save=button('Save',safe(memory,async()=>{const sent=text.value;const saved=await api('/api/memory/'+m.scope+'/'+encodeURIComponent(m.name),{text:sent,expected_version:version});version=saved.version;
      if(openMemory===editor&&lucidView===view)memoryDirty=text.value!==sent;await memory.refresh();
      if(openMemory===editor&&lucidView===view)report(memory,saved.warning||('Saved '+data.path),Boolean(saved.warning));}),{class:'primary'});
    const del=button('Delete',safe(memory,async()=>{if(!confirm('Delete "'+m.title+'"? This removes the file.'))return;
      const deleted=await api('/api/memory/'+m.scope+'/'+encodeURIComponent(m.name),{delete:true,expected_version:version});
      if(openMemory===editor&&lucidView===view){memoryDirty=false;openMemory=null;}
      picked.delete(m.scope+'/'+m.name);await memory.refresh();
      if(lucidView===view)report(memory,deleted.warning||('Deleted '+data.path),Boolean(deleted.warning));}));
    const back=button('Back to Memories',safe(memory,async()=>{if(memoryDirty&&!confirm('Discard your unsaved changes?'))return;
      memoryDirty=false;openMemory=null;lucidView++;drawMemory();await drawLucidBoard();refocus();}));
    box.append(node('h2',m.title),node('p',data.path,{class:'memory-path'}),text,node('div',null,{class:'library-actions'}));
    box.lastChild.append(save,del,back);memory.detail.replaceChildren(box);drawMemory();text.focus();
  }
  function consolidateMemories(){
    const chosen=memoryRows.filter(m=>picked.has(m.scope+'/'+m.name));
    if(chosen.length<1){report(memory,'Tick the memories to consolidate first.',true);return;}
    chatDraft('Consolidate these memories into fewer, shorter ones without losing anything that still matters:\n'
      +chosen.map(m=>'- '+m.path).join('\n')
      +'\nRead each file, then show me the proposed result (what merges, what goes, the new text) and WAIT for my '
      +'approval before writing or deleting anything.');
  }

  // Files (owner request): the project folder and Dream's own setup folders as a tree.
  // Reading only -- this page never writes, and a folder's children load when it opens.
  const files=page('files','Files','Browse the project folder and Dream\'s own setup folders. Reading only — nothing here changes a file.');
  files.actions.append(button('Refresh',safe(files,()=>files.refresh())));
  const joinPath=(base,name)=>base?base+'/'+name:name;
  const bytes=n=>n>=1048576?(n/1048576).toFixed(1)+' MB':n>=1024?Math.round(n/1024)+' KB':n+' B';
  function entryNodes(data){
    const query=files.search.value.trim().toLowerCase();
    const rows=(data.entries||[]).filter(e=>!query||e.name.toLowerCase().includes(query));
    rows.sort((a,b)=>a.type!==b.type?(a.type==='dir'?-1:1)
      :files.sort.value==='reverse'?b.name.localeCompare(a.name):a.name.localeCompare(b.name));
    return rows.map(e=>{
      const path=joinPath(data.path,e.name);
      return e.type==='dir'?folderNode(data.root,path,e.name):fileNode(data.root,path,e);
    });
  }
  function folderNode(root,path,name){
    const box=node('details',null,{class:'file-folder','data-path':path});
    box.append(node('summary',name));
    let loaded=false;
    box.ontoggle=safe(files,async()=>{
      if(!box.open||loaded)return;
      loaded=true;
      const data=await api('/api/files?root='+root+'&path='+encodeURIComponent(path));
      const children=entryNodes(data);
      box.append(...(children.length?children:[node('p','Empty folder.',{class:'library-meta'})]));
    });
    return box;
  }
  function fileNode(root,path,entry){
    const b=button('',safe(files,()=>openFile(root,path)),{class:'file-entry','data-path':path});
    b.append(node('span',entry.name),node('small',bytes(entry.size)));
    return b;
  }
  async function openFile(root,path){
    const data=await api('/api/files/read?root='+root+'&path='+encodeURIComponent(path));
    const box=node('div',null,{class:'file-view'});
    box.append(node('h2',path.split('/').pop()),node('p',path,{class:'memory-path'}));
    if(data.binary)box.append(node('p','Not a text file ('+bytes(data.size)+').'));
    else{
      box.append(node('pre',data.text,{class:'file-text'}));
      if(data.truncated)box.append(node('p','Showing the first '+bytes(data.text.length)+' of '+bytes(data.size)+'.',{class:'library-meta'}));
    }
    const actions=node('div',null,{class:'library-actions'});
    actions.append(button('Ask about this file',()=>chatDraft('Read `'+path+'` in the '
      +(root==='dream'?'Dream folder':'project folder')+' and tell me what it does.')));
    box.append(actions);
    files.detail.replaceChildren(box);
    files.list.querySelectorAll('[aria-current]').forEach(n=>n.removeAttribute('aria-current'));
    files.list.querySelector('.file-entry[data-path="'+CSS.escape(path)+'"]')?.setAttribute('aria-current','true');
  }
  files.refresh=safe(files,async()=>{
    files.loaded=true;
    const data=await api('/api/files?root='+files.filter.value);
    const children=entryNodes(data);
    files.list.replaceChildren(...(children.length?children:[node('p','Nothing to show here.')]));
    files.count.textContent=children.length+(children.length===1?' item':' items');
    report(files,data.base||'');
  });
  files.search.oninput=()=>files.refresh();
  files.filter.onchange=()=>{files.detail.replaceChildren();files.refresh();};
  files.sort.onchange=()=>files.refresh();

})();
