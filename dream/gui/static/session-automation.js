/* Session automation status. Only explicit controls mutate the current session. */
(() => {
  'use strict';
  if(!window.DreamToolsDock || document.getElementById('session-automation'))return;
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const panel=el('section',undefined,'sa-panel');panel.id='session-automation';panel.setAttribute('aria-label','Session automation');
  const heading=el('h3','Loops and goals'),help=el('p','Loops run on a schedule. A goal continues until its completion condition is evaluated. Both use this session and its permission mode. Use Chat Stop to interrupt the current lead turn.','sa-help');
  const details=el('details',undefined,'sa-explanation');details.append(el('summary','Scheduling and stopping'));details.append(help);
  const notice=el('p','Closing this session stops its automation. Fixed loops and active goals can return when you explicitly resume the same session; self-paced loops do not.','sa-help');
  const status=el('p',undefined,'sa-status');status.setAttribute('role','status');status.setAttribute('aria-live','polite');
  const actions=el('div',undefined,'sa-actions'),contents=el('div');
  const button=(label,fn,key)=>{const b=el('button',label);b.type='button';b.onclick=fn;if(key)b.dataset.saFocus=key;return b;};
  const refresh=button('Refresh status',()=>load(),'refresh');actions.append(refresh);
  details.append(notice);panel.append(heading,el('p','Current session. Existing permissions apply.','sa-help'),status,actions,contents,details);
  let visible=false,snapshot=null,valid=false,busy=false,timer=null,sequence=0,epoch=0,pending=null;
  const sessionId=()=>window.DREAM_SESSION?.session_id||'';
  let activeSession=sessionId();
  const text=value=>value===null||value===undefined||value===''?'Not reported':String(value);
  const number=value=>Number.isFinite(Number(value))&&value!==null?Number(value):null;
  const duration=value=>{const n=number(value);if(n===null)return 'Not reported';const s=Math.max(0,Math.floor(n));return s<60?s+'s':s<3600?Math.floor(s/60)+'m '+s%60+'s':Math.floor(s/3600)+'h '+Math.floor(s%3600/60)+'m';};
  const terminal=new Set(['achieved','met','impossible','failed','cleared','stopped','cancelled','complete','completed','expired','none','idle']);
  function field(parent,label,value){const row=el('div');row.append(el('dt',label),el('dd',text(value)));parent.append(row);}
  function control(label,action,extra,key){const b=button(label,()=>mutate(action,extra),key);b.disabled=busy||!valid||snapshot?.available!==true||(action==='automation_resume_goal'&&snapshot?.goals_disabled===true);return b;}
  function render(){
    const focus=panel.contains(document.activeElement)?document.activeElement.dataset.saFocus:null;
    contents.replaceChildren();actions.replaceChildren(refresh);refresh.disabled=busy;
    if(!snapshot){contents.append(el('p','Use /loop 5m <task> or /goal <completion condition> in Chat to begin.','sa-help'));return;}
    const jobs=Array.isArray(snapshot.jobs)?snapshot.jobs:[],goal=snapshot.goal;
    const hasGoal=goal&&goal.condition&&!terminal.has(goal.state);
    if(jobs.length||hasGoal)actions.append(control('Stop future runs','automation_stop_all',{},'stop-all'));
    if(jobs.some(j=>['dynamic','self-paced','self_paced'].includes(j.mode)&&!terminal.has(j.status)))actions.append(control('Cancel pending self-paced loops','automation_cancel_dynamic',{},'cancel-dynamic'));
    if(snapshot.disabled)contents.append(el('p','New loops are disabled. Existing loops can still be cancelled.','sa-warning'));
    else if(snapshot.available!==true)contents.append(el('p','Session automation is unavailable. Start or reconnect to a lead session, then refresh.','sa-warning'));
    if(snapshot.goals_disabled)contents.append(el('p','New goal work is disabled. Existing goals can still be paused or cleared.','sa-warning'));
    if(snapshot.warning)contents.append(el('p',snapshot.warning,'sa-warning'));
    const section=el('section',undefined,'sa-goal');section.append(el('h4','Goal'));
    if(!goal?.condition)section.append(el('p','No goal is set. Use /goal <completion condition> in Chat.','sa-help'));
    else{
      section.dataset.state=goal.state||'unknown';section.append(el('p',goal.condition,'sa-condition'),el('p',text(goal.state),'sa-state'));
      const stats=el('dl',undefined,'sa-stats');field(stats,'Elapsed',duration(goal.elapsed_s));field(stats,'Turns',goal.turns);field(stats,'Evaluated turns',goal.turns_evaluated);field(stats,'Tokens',goal.tokens);field(stats,'Evaluator',goal.model);if(goal.next_in_s!=null)field(stats,'Next check',duration(goal.next_in_s));section.append(stats);
      if(goal.evaluator_warning)section.append(el('p',goal.evaluator_warning,'sa-warning'));
      if(goal.reason)section.append(el('p',goal.reason,'sa-reason'));
      const controls=el('div',undefined,'sa-actions');
      if(!terminal.has(goal.state))controls.append(control(goal.state==='paused'?'Resume goal':'Pause goal',goal.state==='paused'?'automation_resume_goal':'automation_pause_goal',{},'goal-toggle'));
      controls.append(control('Clear goal','automation_clear_goal',{},'goal-clear'));section.append(controls);
    }
    contents.append(section);
    const loops=el('section',undefined,'sa-loops');loops.append(el('h4','Loops'));
    if(!jobs.length)loops.append(el('p','No loops are scheduled. Use /loop 5m <task> for a fixed interval, or /loop <task> for a self-paced loop.','sa-help'));
    for(const job of jobs){
      const row=el('article',undefined,'sa-job');row.dataset.state=job.status||'unknown';row.append(el('h5',text(job.id)),el('p',job.prompt||'Maintenance prompt, resolved at each run.','sa-condition'));
      const details=el('dl',undefined,'sa-stats');field(details,'Status',job.status);field(details,'Mode',job.mode);field(details,'Schedule',job.cron|| (job.interval_seconds? 'Every '+duration(job.interval_seconds):'Chosen after each run'));
      const next=number(job.next_at);field(details,'Next run',next===null?'Not scheduled':new Date(next*1000).toLocaleString());row.append(details);
      if(job.reason)row.append(el('p',job.reason,'sa-reason'));
      if(job.id)row.append(control(job.status==='running'?'Cancel future runs':'Delete loop','automation_delete',{id:job.id},'job-'+job.id));loops.append(row);
    }
    contents.append(loops);
    if(focus)Array.from(panel.querySelectorAll('[data-sa-focus]')).find(n=>n.dataset.saFocus===focus)?.focus({preventScroll:true});
  }
  function stopPolling(){clearTimeout(timer);timer=null;}
  function schedule(){stopPolling();if(visible&&!document.hidden)timer=setTimeout(()=>load(true),5000);}
  async function request(action,extra,sid){
    const controller=new AbortController();pending=controller;const timeout=setTimeout(()=>controller.abort(),12000);
    try{
      const response=await fetch('/api/control',{method:'POST',headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/json'},body:JSON.stringify({action,...extra,session_id:sid}),cache:'no-store',signal:controller.signal});
      const data=await response.json();if(!response.ok||data.ok===false)throw new Error(data.error||'Automation status is unavailable.');
      if(!data.result||data.result.session_id!==sid)throw new Error('The session changed. Refresh status before continuing.');return data.result;
    }finally{clearTimeout(timeout);if(pending===controller)pending=null;}
  }
  async function load(quiet=false){
    if(busy)return;stopPolling();const seq=++sequence,version=epoch,sid=sessionId();
    if(!sid){valid=false;snapshot=null;status.textContent='No active session.';render();return;}
    pending?.abort();if(!quiet)status.textContent='Reading session automation…';
    try{const data=await request('automation_status',{},sid);if(seq!==sequence||version!==epoch||sid!==sessionId())return;snapshot=data;valid=true;status.textContent='';render();schedule();}
    catch(error){if(seq!==sequence||version!==epoch||sid!==sessionId())return;valid=false;status.textContent=error.name==='AbortError'?'Status timed out. Refresh to try again.':error.message;render();}
  }
  async function mutate(action,extra){
    if(busy||!valid)return;stopPolling();sequence++;pending?.abort();const version=epoch,sid=sessionId();busy=true;render();status.textContent='Updating session automation…';
    try{const data=await request(action,extra,sid);if(version!==epoch||sid!==sessionId())return;snapshot=data;valid=true;status.textContent='Session automation updated.';}
    catch(error){if(version!==epoch||sid!==sessionId())return;valid=false;status.textContent=error.name==='AbortError'||error instanceof TypeError?'Outcome unconfirmed. Refresh status before another action.':error.message;}
    finally{if(version===epoch&&sid===sessionId()){busy=false;render();if(valid)schedule();}}
  }
  window.addEventListener('dream:tools-tab',event=>{visible=event.detail?.visible===true&&event.detail.key==='automation';if(visible)load();else{stopPolling();if(!busy){sequence++;pending?.abort();}}});
  window.addEventListener('dream:session',()=>{if(activeSession===sessionId())return;activeSession=sessionId();epoch++;sequence++;stopPolling();pending?.abort();busy=false;valid=false;snapshot=null;status.textContent='';render();if(visible)load();});
  window.addEventListener('dream:automation',()=>{if(visible&&!busy)load(true);});
  document.addEventListener('visibilitychange',()=>{if(document.hidden)stopPolling();else if(visible)load(true);});
  window.DreamToolsDock.register('automation',{label:'Automation',element:panel});
  render();
})();
