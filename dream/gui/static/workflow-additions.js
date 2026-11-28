/* Owner-invoked side questions and read-only/context-review workspace tools. */
(() => {
  'use strict';
  if(!window.DreamToolsDock || window.DreamQuickTools)return;
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const sid=()=>window.DREAM_SESSION?.session_id||'';
  let sideSeq=0,epoch=0,active='',sideVisible=false,sideTimer=null,sidePending=false,plan=null;
  const panels={};
  function button(text,fn){const b=el('button',text);b.type='button';b.onclick=fn;return b;}
  function panel(key,label,help){
    const p=el('section',undefined,'qa-panel');p.id='quick-'+key;p.append(el('h3',label),el('p',help,'qa-help'));
    const status=el('p','','qa-status');status.setAttribute('role','status');status.setAttribute('aria-live','polite');p.append(status);
    panels[key]={p,status};if(key!=='conversation')window.DreamToolsDock.register(key,{label,element:p});return panels[key];
  }
  async function request(action,extra={},timeout=15000){
    const session=sid(),generation=epoch,controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);
    if(!session)throw new Error('No active session.');
    try{
      const response=await fetch('/api/control',{method:'POST',cache:'no-store',signal:controller.signal,
        headers:{'Content-Type':'application/json','X-Dream-Token':TOKEN},body:JSON.stringify({action,...extra,session_id:session})});
      const data=await response.json();
      if(!response.ok||data.ok===false)throw new Error(data.error||'Workspace tool unavailable.');
      if(generation!==epoch||session!==sid()||data.result?.session_id!==session)throw new Error('The session changed. Refresh before retrying.');
      return data.result;
    }catch(error){if(error.name==='AbortError')throw new Error('Request timed out. Refresh status before retrying.');throw error;}
    finally{clearTimeout(timer);}
  }
  const side=panel('btw','Side question','Uses the current lead model without tools. Questions and answers stay outside the conversation and are discarded when the session ends.');
  const form=el('form'),label=el('label','Your side question'),question=el('textarea');question.id='qa-question';question.maxLength=8000;question.rows=3;label.htmlFor=question.id;
  const ask=button('Ask side question',()=>{});ask.type='submit';
  const cancel=button('Cancel side question',()=>sideAction('btw_cancel'));
  const clear=button('Clear side question',()=>sideAction('btw_clear'));
  const sideRefresh=button('Refresh side question',()=>loadSide());
  const sideActions=el('div',undefined,'qa-actions');sideActions.append(ask,cancel,clear,sideRefresh);form.append(label,question,sideActions);side.p.append(form);
  const identity=el('p','','qa-help'),asked=el('p','','qa-question'),answer=el('pre','','qa-answer'),cache=el('p','','qa-help');side.p.append(identity,asked,answer,cache);
  function renderSide(data){
    side.status.textContent=data.error||data.state||'No side question yet.';
    identity.textContent=[data.provider,data.model].filter(Boolean).join(' · ');
    asked.textContent=data.question||'';answer.textContent=data.answer||'';
    cache.textContent=Number.isInteger(data.cached_tokens)?'Server reported '+data.cached_tokens.toLocaleString()+' cached prompt tokens.':(data.cache_note||'Cache reuse has not been reported.');
    ask.disabled=sidePending||data.state==='running'||data.supported===false;
    cancel.disabled=sidePending||data.state!=='running';
    if(data.supported===false)side.status.textContent='This provider keeps its context inside its CLI/SDK. A Dream-owned HTTP conversation is required.';
    clearTimeout(sideTimer);if(sideVisible&&data.state==='running'&&!document.hidden)sideTimer=setTimeout(loadSide,1200);
  }
  async function loadSide(){
    if(sidePending)return;const version=epoch,sequence=++sideSeq;
    try{const data=await request('btw_status');if(version===epoch&&sequence===sideSeq)renderSide(data);}
    catch(error){if(version===epoch&&sequence===sideSeq)side.status.textContent=error.message;}
  }
  async function sideAction(action,extra={}){
    if(sidePending)return false;
    sideSeq++;sidePending=true;ask.disabled=true;cancel.disabled=true;clearTimeout(sideTimer);const version=epoch;
    try{const data=await request(action,extra);if(version!==epoch)return false;sidePending=false;if(action==='btw_clear')question.value='';renderSide(data);return true;}
    catch(error){if(version===epoch){side.status.textContent=error.message;sidePending=false;ask.disabled=false;cancel.disabled=false;}return false;}
  }
  form.onsubmit=event=>{event.preventDefault();sideAction('btw_start',{question:question.value});};
  const checkup=panel('checkup','Checkup','Local diagnostic report. Opening this pane makes no model request and changes no instructions. Token estimates are separate from provider counts.');
  const checkBody=el('div',undefined,'qa-report');const checkRefresh=button('Refresh checkup',loadCheckup);checkup.p.append(checkRefresh,checkBody);
  function table(headers,rows){const t=el('table');const head=el('tr');headers.forEach(h=>head.append(el('th',h)));const thead=el('thead');thead.append(head);t.append(thead);const body=el('tbody');rows.forEach(row=>{const tr=el('tr');row.forEach(v=>tr.append(el('td',v==null?'Unknown':v)));body.append(tr);});t.append(body);return t;}
  function section(title,note){const d=el('section');d.append(el('h4',title));if(note)d.append(el('p',note,'qa-help'));checkBody.append(d);return d;}
  async function loadCheckup(){
    const version=epoch;checkRefresh.setAttribute('aria-disabled','true');checkup.status.textContent='Reading captured context and recorded usage…';
    try{
      const data=await request('checkup');if(version!==epoch)return;checkBody.replaceChildren();checkup.status.textContent='Read-only report for '+(data.model||'current lead');
      const prompt=section('Prompt layers','Approximate text tokens. These figures exclude chat-template and image overhead.');
      if(data.prompt?.layers?.length)prompt.append(table(['Layer','Characters','Estimated tokens'],data.prompt.layers.map(r=>[r.file||r.source,r.chars,r.tokens_estimated])));
      else prompt.append(el('p','Assembled prompt layers have not been captured.'));
      const latest=data.prompt?.latest_request;
      if(latest)prompt.append(el('p','Latest provider prompt count: '+(latest.provider_prompt_tokens??'Unknown')));
      const skills=section('Skills without observed activation',data.skills?.note);skills.append(el('p',(data.skills?.never_observed||[]).join(', ')||'None in the available catalog and history.'));
      const hooks=section('Hook time',data.hooks?.note);hooks.append(data.hooks?.rows?.length?table(['Hook','Timed runs','Total seconds'],data.hooks.rows.map(r=>[r.id||r.name||r.event||r.hook,r.timed_count,r.total_duration_s])):el('p','No hook timing records were found.'));
      const duplicates=section('Repeated tool guidance',data.duplicates?.note);
      for(const row of data.duplicates?.matches||[]){const d=el('details');d.append(el('summary',row.tool),el('p',row.text));duplicates.append(d);}
      if(!data.duplicates?.matches?.length)duplicates.append(el('p','No exact repeated sentences were found within the inspected bounds.'));
      const raw=el('details');raw.append(el('summary','Coverage and full report'),el('pre',JSON.stringify(data,null,2),'qa-answer'));checkBody.append(raw);
    }catch(error){if(version===epoch)checkup.status.textContent=error.message;}
    finally{if(version===epoch)checkRefresh.removeAttribute('aria-disabled');}
  }
  const conversation=panel('conversation','Conversation','Summarize the conversation from a selected point. Preview and approve the exact summary. This changes live context. Project files and the saved transcript stay as they are.');
  const pointsLabel=el('label','Summarize from'),points=el('select');points.id='qa-points';pointsLabel.htmlFor=points.id;
  const hintLabel=el('label','Steering hint, optional'),hint=el('textarea');hint.id='qa-hint';hintLabel.htmlFor=hint.id;hint.rows=2;hint.maxLength=4000;
  const summaryLabel=el('label','Proposed summary'),summary=el('textarea');summary.id='qa-summary';summaryLabel.htmlFor=summary.id;summary.readOnly=true;summary.rows=12;
  const preview=button('Preview summary',previewSummary),apply=button('Replace tail with summary',applySummary),undo=button('Undo conversation summary',undoSummary),pointsRefresh=button('Refresh conversation points',loadPoints);
  const rewindActions=el('div',undefined,'qa-actions');rewindActions.append(pointsRefresh,preview,apply,undo);conversation.p.append(pointsLabel,points,hintLabel,hint,rewindActions,summaryLabel,summary);
  function clearPlan(){plan=null;apply.disabled=true;summary.value='';}
  points.onchange=clearPlan;hint.oninput=clearPlan;apply.disabled=true;
  async function loadPoints(){
    const version=epoch;conversation.status.textContent='Reading current conversation points…';clearPlan();
    try{const data=await request('conversation_points');if(version!==epoch)return;points.replaceChildren();
      for(const row of data.points||[]){const option=el('option',row.preview||row.id);option.value=row.id;points.append(option);}
      preview.disabled=!data.supported||!data.points?.length;undo.disabled=!data.can_undo;conversation.status.textContent=data.reason||(data.supported?'Choose a point. Summary generation uses the selected lead model.':'Conversation history is unavailable.');
    }catch(error){if(version===epoch){conversation.status.textContent=error.message;preview.disabled=true;undo.disabled=true;}}
  }
  async function previewSummary(){
    if(preview.disabled)return;const version=epoch;clearPlan();const originalPoint=points.value,originalHint=hint.value;preview.disabled=true;conversation.status.textContent='Generating a tool-free summary for review…';
    try{const data=await request('conversation_preview',{point_id:points.value,hint:hint.value},180000);if(version!==epoch)return;if(points.value!==originalPoint||hint.value!==originalHint){conversation.status.textContent='The selection or steering hint changed. Preview the summary again.';return;}plan=data.plan_id;summary.value=data.summary;apply.disabled=false;conversation.status.textContent='Review the summary. No conversation has changed.';}
    catch(error){if(version===epoch)conversation.status.textContent=error.message;}
    finally{if(version===epoch)preview.disabled=false;}
  }
  async function applySummary(){
    if(!plan||apply.disabled)return;const version=epoch;apply.disabled=true;
    try{const data=await request('conversation_apply',{plan_id:plan});if(version!==epoch)return;plan=null;undo.disabled=!data.can_undo;conversation.status.textContent='Conversation summary applied. Files and saved transcript were not changed.';}
    catch(error){if(version===epoch)conversation.status.textContent=error.message;}
  }
  async function undoSummary(){
    const version=epoch;undo.disabled=true;
    try{await request('conversation_undo');if(version!==epoch)return;await loadPoints();conversation.status.textContent='Conversation restored. Files were not changed.';}
    catch(error){if(version===epoch)conversation.status.textContent=error.message;}
  }
  window.DreamQuickTools={openCheckup(attachments=[],delivery='queue'){
    window.DreamToolsDock.open('checkup');
    if(attachments.length||delivery!=='queue'){checkup.status.textContent='Checkup reads local diagnostics and has no attachments or steering.';return false;}
    return true;
  },async askBtw(text,attachments=[],delivery='queue'){
    window.DreamToolsDock.open('btw');question.value=text;
    if(attachments.length||delivery!=='queue'){side.status.textContent='A side question has no attachments or live steering.';return false;}
    return text?sideAction('btw_start',{question:text}):(await loadSide(),true);
  }};
  window.addEventListener('dream:tools-tab',event=>{
    sideVisible=event.detail?.visible===true&&event.detail.key==='btw';clearTimeout(sideTimer);
    if(!event.detail?.visible)return;
    if(event.detail.key==='btw')loadSide();
    if(event.detail.key==='checkup')loadCheckup();
    if(event.detail.key==='conversation')loadPoints();
  });
  window.addEventListener('dream:session',()=>{
    if(active===sid())return;active=sid();epoch++;sideSeq++;clearTimeout(sideTimer);sidePending=false;clearPlan();
    question.value='';asked.textContent='';answer.textContent='';identity.textContent='';cache.textContent='';checkBody.replaceChildren();points.replaceChildren();hint.value='';
    Object.values(panels).forEach(p=>p.status.textContent='Session changed. Open or refresh this tool.');
  });
  document.addEventListener('visibilitychange',()=>{clearTimeout(sideTimer);if(!document.hidden&&sideVisible)loadSide();});
})();
