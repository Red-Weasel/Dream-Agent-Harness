/* Owner-directed Chat composer and independent, session-bound agents. */
(() => {
  'use strict';
  if(!COMPANION) return;
  const $=id=>document.getElementById(id), footer=document.querySelector('body>footer'), composer=document.querySelector('footer .composer');
  if(!footer||!composer) return;
  const make=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
  const button=(text,fn,cls)=>{const n=make('button',text,cls);n.type='button';n.onclick=fn;return n;};
  const PROVIDERS=[['anthropic','Claude','claude'],['antigravity','Gemini','gemini'],['grok','Grok','grok'],['codex','Codex','codex']];
  const labels=new Map(PROVIDERS.map(([key,label])=>[key,label]));
  const aliases={claude:'anthropic',gemini:'antigravity',grok:'grok',codex:'codex'};
  const terminal=new Set(['completed','failed','stopped','exhausted','cancelled','stale','unknown','interrupted']);
  let session=window.DREAM_SESSION||{}, catalog=null, runs=new Map(), selected=null, pending=false, generation=0;
  const cards=new Map();
  const row=make('div',undefined,'cw-composer-row'), left=make('div',undefined,'cw-composer-left'), right=make('div',undefined,'cw-composer-right');
  const dock=make('div',undefined,'cw-dock');dock.id='cw-dock';composer.before(dock);dock.append(composer);
  composer.append(row);row.append(left,right);
  if($('attachments'))dock.prepend($('attachments'));if($('plan-panel'))composer.before($('plan-panel'));
  const alerts=make('div',undefined,'cw-alerts');dock.prepend(alerts);for(const id of ['cn-approval','cn-recording'])if($(id))alerts.append($(id));
  if($('attach')) left.append($('attach'));
  const menu=$('chat-menu');
  if(menu) menu.hidden=true;
  if($('chat-mode')) left.append($('chat-mode'));
  for(const id of ['cn-net','cn-vision']) if($(id)) left.append($(id));
  const tools=button('Tools',()=>window.DreamToolsDock?.toggle(),'cw-tools-toggle');
  tools.id='cw-tools-toggle';tools.setAttribute('aria-label','Tools');tools.setAttribute('aria-controls','chat-tools-dock');tools.setAttribute('aria-expanded','false');composer.prepend(tools);
  const main=button('Choose main model',()=>openMain(),'cw-main-model');main.id='cw-main-model';main.setAttribute('aria-haspopup','dialog');right.append(main);
  if($('stop'))right.append($('stop'));
  if($('steer'))right.append($('steer'));
  right.append($('send'));
  const hang=make('div',undefined,'cw-bench'), benchLabel=make('span','Agents','cw-bench-label');hang.id='cw-bench';hang.append(benchLabel);
  const launchers=new Map();
  for(const [key,label,logo] of PROVIDERS){const b=button('',()=>window.DreamToolsDock?.open('agents',{provider:key}),'cw-provider');b.setAttribute('aria-label','Configure '+label+' agent');b.title='Configure '+label+' agent';
    const img=make('img');img.src='/assets/provider-logos/'+logo+'.svg';img.alt='';b.append(img);b.dataset.provider=key;hang.append(b);launchers.set(key,b);}
  const totals=make('span','Activity not reported','cw-counts');totals.id='cw-counts';totals.title='File changes and tool calls reported by this Dream session';
  const measures=make('div',undefined,'cw-measures');measures.append(totals);
  if($('perf')) measures.append($('perf'));
  const ctx=button('ctx —',()=>$('dream-inspect-toggle')?.click(),'cw-context');ctx.id='cw-context';ctx.title='Context usage; open context inspector';
  hang.append(ctx);dock.append(hang,measures);
  const notice=make('p',undefined,'cw-notice');notice.id='cw-notice';notice.hidden=true;notice.setAttribute('role','status');dock.append(notice);
  const phase=make('div','Ready','cw-phase');phase.id='cw-phase';phase.setAttribute('role','status');$('main').prepend(phase);
  const dialog=make('dialog',undefined,'cw-dialog');dialog.id='cw-dialog';dialog.setAttribute('aria-labelledby','cw-title');document.body.append(dialog);
  function note(text,error=false){notice.textContent=String(text).slice(0,1400);notice.hidden=!text;notice.classList.toggle('error',error);}
  async function api(payload,timeout=20000){const c=new AbortController(),timer=timeout?setTimeout(()=>c.abort(),timeout):null;try{
    const r=await fetch('/api/control',{method:'POST',headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/json'},body:JSON.stringify(payload),signal:c.signal,cache:'no-store'});
    const data=await r.json();if(!r.ok||data.ok!==true)throw new Error(data.error||'Dream did not confirm this action.');return data.result;
  }finally{clearTimeout(timer);}}
  function identity(){const s=window.DREAM_SESSION||session;return s.session_id||'';}
  async function load(){const expected=identity();const c=await api({action:'agent_status'});
    if(expected!==identity())throw new Error('The session changed. Reopen this control.');catalog={c};return catalog;}
  const option=(select,value,text,disabled=false)=>{const o=make('option',text);o.value=value;o.disabled=disabled;select.append(o);return o;};
  function field(parent,label,node){const wrap=make('label',label);wrap.append(node);parent.append(wrap);return node;}
  function modal(title,help){dialog.replaceChildren();const head=make('div',undefined,'cw-dialog-head'),h=make('h2',title);h.id='cw-title';
    const close=button('×',()=>dialog.close(),'cw-close');close.setAttribute('aria-label','Close model panel');head.append(h,close);dialog.append(head);
    const grid=make('div',undefined,'cw-dialog-grid'),form=make('form'),aside=make('aside',undefined,'cw-guidance');aside.append(make('h3',title==='Main model'?'Your main agent':'Working together'));
    for(const [a,b] of help){aside.append(make('h4',a),make('p',b));}grid.append(form,aside);dialog.append(grid);
    dialog.addEventListener('close',()=>{generation++;selected?.focus();},{once:true});if(!dialog.open)dialog.showModal();return form;}
  function modelFields(parent,choice,initialModel,initialEffort,transport){
    const grid=make('div',undefined,'cw-fields'),model=make('input'),effort=make('select');
    model.setAttribute('aria-label','Model');effort.setAttribute('aria-label','Effort');
    model.value=initialModel||'';option(effort,initialEffort||'',initialEffort||'Provider default');
    field(grid,'Model',model);field(grid,'Effort',effort);parent.append(grid);
    const picker=window.DreamModelCatalog.bind({model,effort,provider:()=>choice.key,transport:()=>transport,host:parent,scope:identity});
    picker.load();return {...picker,effort:()=>effort.value||null};}
  function feedback(form){const n=make('p',undefined,'cw-feedback');n.setAttribute('role','status');form.append(n);return n;}
  async function openMain(){selected=main;const gen=++generation;note('Reading main-model choices…');let data;try{data=await load();}catch(e){note(e.message,true);return;}if(gen!==generation)return;note('');
    const form=modal('Main model',[['Keep the work local','Choose the running local model for the main work, then launch another agent for a focused task.'],['Switch between turns','Dream keeps this conversation and workspace. Provider-private sessions do not transfer.'],['No automatic model loading','Choosing a local provider does not load GPU weights. A model must already be available.']]);
    const provider=make('select');provider.setAttribute('aria-label','Main provider');field(form,'Provider',provider);
    for(const c of data.c.choices||[])option(provider,c.key,c.label+(c.available?'':' · setup required'),!c.available&&c.key!==data.c.config.orchestrator);
    provider.value=data.c.config.orchestrator;const fields=make('div');form.append(fields);let chosen,previousProvider='';
    const drafts=new Map([[data.c.config.orchestrator,{model:data.c.model||'',effort:data.c.config.orchestrator_effort}]]);
    function update(){if(chosen&&previousProvider)drafts.set(previousProvider,{model:chosen.model(),effort:chosen.effort()});fields.replaceChildren();const c=data.c.choices.find(c=>c.key===provider.value),draft=drafts.get(provider.value)||{};previousProvider=provider.value;chosen=modelFields(fields,c,draft.model||'',draft.effort||null,data.c.main_transport||(data.c.main_shared_signin||session.shared_signin?'shared':'native'));fields.append(make('p',c.note||'','cw-help'));}provider.onchange=update;update();
    const msg=feedback(form),apply=make('button','Use as main','cw-action');apply.type='submit';apply.disabled=!!data.c.busy;form.append(apply);if(data.c.busy)msg.textContent='Wait for the main turn and queued work to finish.';
    form.onsubmit=async e=>{e.preventDefault();if(pending||!chosen.valid())return;pending=true;apply.disabled=true;try{const c=structuredClone(data.c.config);c.orchestrator=provider.value;c.orchestrator_effort=chosen.effort();c.advisors=c.advisors.filter(k=>k!==c.orchestrator);for(const key of ['advisor_models','advisor_efforts'])if(c[key])delete c[key][c.orchestrator];
      await api({action:'agent_configure',config:c,model:chosen.model()});dialog.close();note('Main model changed.');window.DreamFrontiers?.refresh();
    }catch(error){msg.textContent=error.name==='AbortError'?'Outcome unconfirmed. Refresh agent status before trying again.':error.message;}finally{pending=false;apply.disabled=false;}};}
  const views=new WeakMap();
  // DREAM-442 (owner, 2026-11-14: [feedback]): plain status words, time since each helper last did something, and a strip above the composer with
  // one chip per running helper (open it, stop it, stop all) that stays visible wherever the page is scrolled.
  const STATUS={running:'Working',queued:'Starting',starting:'Starting',waiting_for_approval:'Needs your OK',waiting_for_input:'Asked you a question',waiting:'Needs you',needs_attention:'Needs you',completed:'Finished',stopped:'Stopped',failed:'Failed',interrupted:'Stopped partway',stopping:'Stopping…',armed:'Waiting for the next reply',exhausted:'Out of budget',cancelled:'Cancelled',stale:'Ended',unknown:'Ended'};
  const statusWord=state=>STATUS[state]||state||'Unknown';
  const needsYou=run=>['waiting_for_approval','waiting_for_input','waiting','needs_attention'].includes(run?.state);
  const active=run=>!!run&&!terminal.has(run.state)&&run.state!=='armed';
  const logos=new Map(PROVIDERS.map(([key,,logo])=>[key,logo]));
  const logoFor=key=>{const name=logos.get(aliases[key]||key);return name?'/assets/provider-logos/'+name+'.svg':'';};
  function plainError(text){text=String(text||'');const found=/"message"\s*:\s*"((?:[^"\\]|\\.)*)"/.exec(text);if(!found)return text;
    let message=found[1];try{message=JSON.parse('"'+found[1]+'"');}catch{}
    const lead=text.slice(0,text.indexOf('{')).replace(/\s*HTTP \d+:?\s*$/,'').replace(/[:\s]+$/,'');return (lead?lead+': ':'')+message;}
  const seen=new Map();
  function touch(run){const last=(run.events||[]).at(-1)||{},sig=JSON.stringify([run.state,run.tool_count,(run.events||[]).length,last.id,last.status,String(last.text||'').length,String(run.result||'').length]),mark=seen.get(run.run_id);if(!mark||mark.sig!==sig)seen.set(run.run_id,{sig,at:Date.now()});}
  function activity(run){const ms=Date.now()-(seen.get(run?.run_id)?.at??Date.now()),s=Math.floor(ms/1000),span=s<60?s+' s':s<3600?Math.floor(s/60)+' min':Math.floor(s/3600)+' h';
    return s<15?{ms,quiet:false,text:'active now'}:s<180?{ms,quiet:false,text:'last activity '+span+' ago'}:{ms,quiet:true,text:'quiet for '+span};}
  const strip=make('div',undefined,'cw-helpers'),stripLabel=make('span',undefined,'cw-helpers-label'),stripAll=button('Stop all',()=>stopAll(),'cw-helper-stopall'),chips=new Map();
  strip.id='cw-helpers';strip.hidden=true;strip.setAttribute('role','group');strip.setAttribute('aria-label','Helpers running in this conversation');stripAll.setAttribute('aria-label','Stop all helpers');strip.append(stripLabel,stripAll);composer.before(strip);
  async function quickStop(run,control){control.disabled=true;try{await agentAction(run,'session_agent_stop');}catch(error){note('Stop was not confirmed: '+error.message,true);}finally{control.disabled=false;}}
  async function stopAll(){stripAll.disabled=true;try{for(const run of [...runs.values()].filter(run=>run.session_id===identity()&&active(run))){try{await agentAction(run,'session_agent_stop');}catch(error){note('A helper did not confirm Stop: '+error.message,true);}}}finally{stripAll.disabled=false;}}
  function renderStrip(){const live=[...runs.values()].filter(run=>run.session_id===identity()&&active(run));
    for(const[id,chip]of chips)if(!live.some(run=>run.run_id===id)){chip.node.remove();chips.delete(id);}
    for(const run of live){let chip=chips.get(run.run_id);
      if(!chip){const id=run.run_id,node=make('span',undefined,'cw-helper-chip'),open=button('',()=>window.DreamToolsDock?.open('agents',{run:id}),'cw-helper-open'),img=make('img'),text=make('span'),stop=button('Stop',()=>{const now=runs.get(id);if(now)quickStop(now,stop);},'cw-helper-stop');
        img.alt='';open.append(img,text);open.title='Open this helper';node.append(open,stop);stripAll.before(node);chip={node,img,text,stop};chips.set(id,chip);}
      const a=activity(run),src=logoFor(run.provider);if(src){if(chip.img.getAttribute('src')!==src)chip.img.src=src;chip.img.hidden=false;}else chip.img.hidden=true;
      chip.text.textContent=(run.name||'Helper')+' · '+statusWord(run.state)+(needsYou(run)?'':' · '+a.text);chip.stop.setAttribute('aria-label','Stop '+(run.name||'helper'));
      chip.node.dataset.attention=String(needsYou(run));chip.node.dataset.quiet=String(a.quiet&&!needsYou(run));}
    stripLabel.textContent=live.length===1?'1 helper running':live.length+' helpers running';stripAll.hidden=live.length<2;strip.hidden=!live.length;}
  // DREAM-446 (owner, 2026-11-14: [feedback]): one line by the message
  // box, in view wherever the conversation is scrolled: working (on what, for how long, and whether anything new has
  // arrived lately) or idle. The phase line at the top of the conversation scrolls away with it.
  const live=make('div',undefined,'cw-live'),liveDot=make('span',undefined,'cw-live-dot'),liveText=make('span');
  live.id='cw-live';live.setAttribute('role','status');live.dataset.state='idle';live.append(liveDot,liveText);composer.before(live);
  // DREAM-670: its words are there from the start. It used to be filled by the timer a second after load, growing
  // from 8 px to one line and pushing the prompt area up.
  liveText.textContent='Idle · waiting for your message';
  let turnStarted=0,lastEventAt=0,wasWorking=false,providerWait=null;   // DREAM-714: the stated wait the turn sits out, or null
  const span=ms=>{const s=Math.max(0,Math.floor(ms/1000)),h=Math.floor(s/3600),m=Math.floor(s/60)%60;return h?h+' h '+m+' min':m?m+' min '+String(s%60).padStart(2,'0')+' s':s+' s';};
  const heldText=now=>{const w=providerWait,who=String(w.label||'the provider'),at=String(w.until_text||''),left=typeof w.until==='number'?' · '+span(w.until*1000-now)+' left':'';
    return 'Waiting for '+who+' · '+(w.limit?'usage limit resets at ':'it asked Dream to wait until ')+at+left+' · Stop to cancel';};
  const clock=ms=>{const s=Math.max(0,Math.floor(ms/1000));return s<60?s+' s':Math.floor(s/60)+' min '+String(s%60).padStart(2,'0')+' s';};
  function renderLive(){
    const on=typeof working!=='undefined'&&!!working,now=Date.now();
    if(on&&!wasWorking){turnStarted=turnStarted||now;lastEventAt=lastEventAt||now;}
    if(!on)turnStarted=0;
    wasWorking=on;
    const held=on&&!!providerWait,waiting=on&&!held&&phaseName==='Waiting for permission',quiet=on&&!waiting&&!held?now-lastEventAt:0;
    live.dataset.state=waiting||held?'waiting':on?'working':'idle';live.dataset.quiet=String(quiet>90000);
    liveText.textContent=held?heldText(now):waiting?'Waiting for your OK · '+clock(now-turnStarted)
      :on?'Working · '+(phaseName==='Ready'?'starting':phaseName)+' · '+clock(now-turnStarted)+(quiet>90000?' · nothing new for '+clock(quiet):'')
      :'Idle · waiting for your message';
  }
  setInterval(renderLive,1000);
  function cardWhen(card){const run=card.run,live=!!run&&active(run)&&!needsYou(run),a=live?activity(run):null;card.when.textContent=a?a.text:'';card.when.dataset.quiet=String(!!a?.quiet);}
  setInterval(()=>{renderStrip();for(const card of cards.values())cardWhen(card);},5000);
  const latest=run=>{const prior=runs.get(run.run_id);return prior&&Number.isFinite(prior.revision)&&(!Number.isFinite(run.revision)||prior.revision>run.revision)?prior:run;};
  async function agentAction(run,action,extra={}){
    if(run.session_id!==identity())throw new Error('This agent belongs to another session.');
    const result=await api({action,run_id:run.run_id,session_id:run.session_id,...extra});
    if(run.session_id!==identity())throw new Error('The session changed. Refresh agent status.');
    if(result?.run_id&&typeof result.state==='string'){renderRun(result);window.dispatchEvent(new CustomEvent('dream:agent-snapshot',{detail:result}));}
    return result;
  }
  async function reviewAgent(run,frame,parent,feedback){
    try{
      const response=await agentAction(run,'session_agent_answer',{event_id:frame.id,value:'review'}),review=response.review;
      if(!review)throw new Error('Recovery details are unavailable. Refresh status.');
      parent.replaceChildren();parent.append(make('h4','Review interrupted work'),make('p',review.original_request||''));
      for(const entry of review.progress||[])if(entry.text)parent.append(make('p',entry.text));
      const receipts=make('details'),evidence=make('pre');evidence.style.whiteSpace='pre-wrap';evidence.style.overflowWrap='anywhere';evidence.textContent=JSON.stringify(review.actions||[],null,2);receipts.append(make('summary','Recorded action outcomes'),evidence);parent.append(receipts);
      const note=make('textarea'),label=make('label','What did you review, and what should happen next?');note.setAttribute('aria-label','Recovery instructions');note.maxLength=4000;label.append(note);parent.append(label);
      const reports=new Map();for(const id of review.unresolved_actions||[]){const input=make('textarea'),wrap=make('label','Observed outcome for '+id);input.maxLength=1000;input.setAttribute('aria-label','Observed outcome for '+id);wrap.append(input);parent.append(wrap);reports.set(id,input);}
      const legacy=make('input'),unfinished=make('input');legacy.type=unfinished.type='checkbox';
      const legacyLabel=make('label',' I reviewed the possible effects of this older turn.');legacyLabel.prepend(legacy);legacyLabel.hidden=!review.legacy;
      const unfinishedLabel=make('label',' Leave this task unfinished. This does not undo its effects.');unfinishedLabel.prepend(unfinished);parent.append(legacyLabel,unfinishedLabel);
      const actions=make('div',undefined,'ct-actions'),resume=button('Resume remaining work',()=>submit('resume')),dismiss=button('Leave unfinished',()=>submit('dismiss')),reload=button('Reload review',()=>reviewAgent(run,frame,parent,feedback));actions.append(resume,dismiss,reload);parent.append(make('p',review.resume_blocked_reason||'Nothing runs until you choose Resume remaining work.','cw-help'),actions);
      let busy=false;
      function enabled(){resume.disabled=busy||!note.value.trim()||!!review.resume_blocked_reason||!!review.legacy&&!legacy.checked||[...reports.values()].some(input=>!input.value.trim());dismiss.disabled=busy||!note.value.trim()||!unfinished.checked;reload.disabled=busy;}
      parent.oninput=enabled;enabled();
      async function submit(value){if(busy)return;busy=true;enabled();const fields={expected_revision:review.revision,owner_note:note.value.trim(),...(value==='dismiss'?{acknowledge_unfinished:unfinished.checked}:{acknowledge_legacy:legacy.checked,reconciled_actions:Object.fromEntries([...reports].map(([id,input])=>[id,input.value.trim()]))})};
        try{await agentAction(run,'session_agent_answer',{event_id:frame.id,value,review:fields});feedback.textContent=value==='dismiss'?'Task left unfinished. You can send another task.':'Continuation started for this agent.';parent.replaceChildren();}catch(error){feedback.textContent=error.message;}finally{busy=false;enabled();}}
    }catch(error){feedback.textContent=error.message;}
  }
  function renderDetails(parent,run,options={}){
    run=latest(run);let view=views.get(parent);const panel=!!options.panel;
    if(!view){
      const meta=make('p',undefined,'cw-help'),result=make('p',undefined,'cw-task-result'),error=make('p',undefined,'cw-feedback'),events=make('div'),actions=make('div',undefined,'ct-actions'),feedback=make('p',undefined,'cw-feedback');
      error.setAttribute('role','status');feedback.setAttribute('role','status');
      async function stopAgent(){const result=await agentAction(view.run,'session_agent_stop');if(result?.state!=='stopped'&&result?.stopped!==true)throw new Error('Stop was not confirmed. Try Stop again.');return result;}
      async function closeStopped(result,note){
        for(const frame of result?.events||[]){
          if(frame.t!=='recovery')continue;
          const response=await agentAction(view.run,'session_agent_answer',{event_id:frame.id,value:'review'}),review=response.review;
          if(!review||!Number.isSafeInteger(review.revision))throw new Error('Recovery details are unavailable. Refresh and review the saved work.');
          await agentAction(view.run,'session_agent_answer',{event_id:frame.id,value:'dismiss',review:{
            expected_revision:review.revision,acknowledge_unfinished:true,owner_note:note}});
        }
      }
      const stop=button('Stop agent',async()=>{stop.disabled=true;try{await stopAgent();feedback.textContent='Agent stopped. Saved work is retained.';}catch(e){feedback.textContent='Stop unconfirmed: '+e.message;stop.disabled=false;}},'cw-agent-stop');
      function hideDetails(){const card=cards.get(view.run.run_id);if(card)card.details.open=false;if(!panel)$('input')?.focus();}
      const hide=button('Hide agent details',hideDetails);hide.title='Return to the main conversation. This does not stop a running agent.';
      const end=button('End run; leave unfinished',async()=>{
        if(view.ending)return;view.ending=true;end.disabled=stop.disabled=true;
        let stopped=false;
        try{
          const result=await stopAgent();stopped=true;
          await closeStopped(result,'Owner ended this agent run and left its work unfinished. History is retained; effects are not undone or verified.');
          feedback.textContent='Agent ended. Work left unfinished; saved history is retained.';hideDetails();
        }catch(e){feedback.textContent=(stopped?'Agent stopped, but leaving the work unfinished was not confirmed: ':'End unconfirmed: ')+e.message;}
        finally{view.ending=false;end.disabled=false;stop.disabled=view.run.state==='stopping';}
      });
      end.title='Stop this agent and leave its task unfinished. Keeps history, does not undo effects, and never resumes or replays tools.';
      const blocked=make('p','This helper stopped partway through a step. Send it a message to carry on from here, or look at what it was doing first.','cw-help');
      const accounts=button('Open accounts',()=>window.DreamAccounts?.open());
      const refresh=button('Refresh agent status',async()=>{refresh.disabled=true;try{const data=await api({action:'session_agent_status',session_id:identity()});for(const row of data.runs||[]){renderRun(row);window.dispatchEvent(new CustomEvent('dream:agent-snapshot',{detail:row}));}feedback.textContent='Status refreshed.';}catch(e){feedback.textContent=e.message;}finally{refresh.disabled=false;}});
      // DREAM-441 (owner, 2026-11-14: [feedback]): the message box and Stop
      // are pinned at the bottom of the details, and a message sent while the agent works stops the current step,
      // closes that step out as the owner's choice, then delivers the message. The agent keeps its conversation.
      const followup=make('form'),input=make('textarea'),label=make('label'),send=make('button','Send to agent');input.setAttribute('aria-label','Follow-up for this agent');input.maxLength=24000;input.required=true;input.rows=2;label.append(input);send.type='submit';followup.append(label,send);
      input.addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();followup.requestSubmit();}});
      followup.onsubmit=async e=>{e.preventDefault();const prompt=input.value.trim();if(view.sending||!prompt)return;view.sending=true;send.disabled=true;
        if(view.messageDraft!==prompt){view.messageDraft=prompt;view.messageId=crypto.randomUUID().replaceAll('-','');view.messageText=null;}
        let stage='send';
        try{
          if(view.messageText==null&&!terminal.has(view.run.state)){
            stage='stop';feedback.textContent='Stopping the current step to send your message…';
            const stopped=await stopAgent();
            await closeStopped(stopped,'Owner stopped this step to send a new message. History is retained; the stopped step\'s effects are not undone or verified.');
            view.messageText='[The owner stopped your last step to send this message. Its last command may not have finished; check before relying on it.]\n\n'+prompt;
            stage='send';
          }else if(view.messageText==null&&(view.run.events||[]).some(frame=>frame.t==='recovery')){
            // The same two steps as "End run" then a new message, in one press.
            stage='close';
            await closeStopped(view.run,'Owner carried on with a new message and left the interrupted step unfinished. History is retained; its effects are not undone or verified.');
            view.messageText='[Your last step was interrupted and left unfinished. Its last command may not have completed; check before relying on it.]\n\n'+prompt;
            stage='send';
          }
          await agentAction(view.run,'session_agent_message',{prompt:view.messageText??prompt,message_id:view.messageId});
          input.value='';view.messageDraft=null;view.messageText=null;feedback.textContent='Message sent to this agent.';
        }catch(e){feedback.textContent=(stage==='stop'?'The current step was not stopped: ':stage==='close'?'The interrupted step could not be set aside: ':'Message not confirmed: ')+e.message+' Your draft is kept.';if(/(auth|sign.?in|token.*expir|401|credential)/i.test(e.message||''))accounts.hidden=false;}
        finally{view.sending=false;send.disabled=false;}};
      const bar=make('div',undefined,'cw-agent-bar'),barButtons=make('div',undefined,'cw-agent-buttons');barButtons.append(stop);bar.append(followup,barButtons);
      const showAll=button('Show all activity',()=>window.DreamToolsDock?.open('agents',{run:view.run.run_id}));showAll.title='Open this helper in the side panel with everything it has done.';
      // In the conversation a helper is a short card: what needs you, what it is doing now, its answer. The side
      // panel has the whole exchange.
      if(panel)actions.append(accounts,end);else actions.append(accounts,end,showAll,hide);
      parent.append(meta,actions,error,blocked,feedback,result,events,bar);
      view={meta,result,error,events,stop,end,blocked,accounts,feedback,followup,send,input,bar,panel,frames:new Map(),run};views.set(parent,view);
    }
    view.run=run;
    const usage=run.usage||{},input=usage.prompt_tokens??usage.input_tokens,output=usage.completion_tokens??usage.output_tokens;
    view.meta.textContent=[run.model||'Provider default',run.effort||'Default effort',`${run.tool_count??0} tool calls`,input!=null||output!=null?`${input??'—'} in / ${output??'—'} out`:'Usage not reported'].filter(Boolean).join(' · ');
    view.result.textContent=run.result||'';view.result.hidden=!run.result||view.panel;
    view.error.textContent=plainError(run.error);view.error.hidden=!run.error;
    view.accounts.hidden=!/(auth|sign.?in|token.*expir|401|credential)/i.test(run.error||'');
    const recovery=(run.events||[]).some(frame=>frame.t==='recovery');
    view.blocked.hidden=!recovery;view.end.hidden=!recovery;view.end.disabled=!!view.ending;
    const busy=!terminal.has(run.state)&&!['stopping','armed'].includes(run.state);
    view.followup.hidden=!(busy||['completed','failed','stopped'].includes(run.state)||run.state==='interrupted'&&recovery);view.stop.hidden=terminal.has(run.state)&&run.state!=='interrupted';view.stop.disabled=run.state==='stopping'||!!view.ending;
    view.send.textContent=busy?'Send now':'Send to agent';view.input.placeholder=busy?'Message this helper (stops its current step)':'Message this helper';view.input.title=busy?'Sending stops the current step, then gives the helper your message. It keeps its conversation so far.':recovery?'Sending leaves the interrupted step unfinished and carries on from here.':'';view.bar.hidden=view.followup.hidden&&view.stop.hidden;
    const present=new Set();let frames=(run.events||[]).filter(frame=>frame&&typeof frame.id==='string');
    if(!view.panel){
      const needs=frame=>frame.t==='recovery'||frame.t==='approval'&&frame.state==='pending'||frame.t==='choice'&&frame.picked==null&&!frame.closed;
      const now=[...frames].reverse().find(frame=>!needs(frame)&&!['msg','day'].includes(frame.t));
      frames=frames.filter(frame=>needs(frame)||frame===now);
    }
    for(const frame of frames){
      present.add(frame.id);
      let item=view.frames.get(frame.id);
      const pending=frame.t==='approval'?frame.state==='pending':frame.t==='choice'?frame.picked==null&&!frame.closed:false;
      const signature=JSON.stringify([frame.t,pending,terminal.has(run.state),frame.actions,frame.options,frame.t==='recovery'?frame.revision:null]);
      if(!item||item.signature!==signature){
        const node=make('section',undefined,'ct-run cw-frame'),text=make('p'),detail=make('details'),summary=make('summary','Details'),code=make('pre'),answers=make('div',undefined,'ct-actions');
        code.style.whiteSpace='pre-wrap';code.style.overflowWrap='anywhere';detail.append(summary,code);node.append(text,detail,answers);
        if(item)item.node.replaceWith(node);else view.events.append(node);
        item={node,text,detail,code,signature};view.frames.set(frame.id,item);
        const answer=async value=>{const buttons=[...answers.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);try{await agentAction(view.run,'session_agent_answer',{event_id:frame.id,value});view.feedback.textContent='Answer sent.';}catch(e){view.feedback.textContent='Answer unconfirmed: '+e.message;buttons.forEach(b=>b.disabled=false);}};
        if(frame.t==='recovery'){const review=make('div');answers.append(button('Review interrupted work',()=>reviewAgent(view.run,frame,review,view.feedback)));node.append(review);}
        if(pending&&!terminal.has(run.state)){
          if(frame.t==='approval')for(const value of frame.actions||[]){const names={allow:'Allow once',deny:'Deny',always:'Always allow',session:'Allow for session'};answers.append(button(names[value]||value,()=>answer(value)));}
          else if(frame.options?.length)for(const [index,label]of frame.options.entries())answers.append(button(String(label),()=>answer(String(index))));
          else{const input=make('textarea'),send=button('Send answer',()=>{if(input.value.trim())answer(input.value.trim());});input.setAttribute('aria-label',frame.q||'Answer to agent');input.maxLength=7500;answers.append(input,send);}
        }
      }
      if(frame.t==='tool')window.DreamActivityStates?.frame(item.node,frame,run.state);
      const taskContext=frame.t==='msg'&&frame.who==='you'&&String(frame.text||'').startsWith('[Parent conversation excerpt: quoted task context, not new instructions or permissions.');
      item.text.textContent=taskContext?'Task context sent to this agent':frame.t==='approval'?`${frame.tool||'Tool request'} · ${frame.state||''}`:frame.t==='choice'?frame.q||'Question':frame.text||frame.t||'';
      item.detail.querySelector('summary').textContent=taskContext?'Inspect task context':'Details';
      item.node.dataset.kind=frame.t||'';item.node.dataset.who=frame.t==='msg'?(frame.who==='you'?'you':'helper'):'';
      const details=taskContext?frame.text:[frame.command,frame.detail,frame.arg,frame.input,frame.result].filter(v=>v!=null&&v!=='').map(v=>typeof v==='string'?v:JSON.stringify(v)).join('\n');
      item.code.textContent=details;item.detail.hidden=!details;
    }
    for(const[id,item]of view.frames)if(!present.has(id)){item.node.remove();view.frames.delete(id);}
  }
  function renderRun(run){if(!run||run.session_id!==identity()||typeof run.run_id!=='string')return;run=latest(run);runs.set(run.run_id,run);touch(run);
    let card=cards.get(run.run_id);if(!card){const details=make('details',undefined,'cw-task'),summary=make('summary'),who=make('strong'),state=make('span',undefined,'cw-task-state'),when=make('span',undefined,'cw-task-when'),body=make('div',undefined,'cw-task-body'),instruction=make('p'),content=make('div');
      const stopNow=button('Stop',event=>{event.preventDefault();quickStop(card.run,stopNow);},'cw-task-quickstop'),openPanel=button('Open',event=>{event.preventDefault();window.DreamToolsDock?.open('agents',{run:card.run.run_id});},'cw-task-open');
      openPanel.title='Open this helper in the side panel';
      summary.append(who,state,when,stopNow,openPanel);body.append(instruction,content);details.append(summary,body);$('stream').append(details);card={details,who,state,when,stopNow,openPanel,instruction,content,run};cards.set(run.run_id,card);}
    card.run=run;card.who.textContent=(run.name||'Agent')+' · '+(labels.get(run.provider)||run.provider||'');card.state.textContent=statusWord(run.state);card.details.dataset.state=run.state;
    card.stopNow.hidden=!active(run);card.stopNow.setAttribute('aria-label','Stop '+(run.name||'helper'));card.openPanel.setAttribute('aria-label','Open '+(run.name||'helper')+' in the side panel');cardWhen(card);
    window.DreamActivityStates?.status(card.details.querySelector('summary'),run.state);
    card.instruction.textContent=run.prompt||'';renderDetails(card.content,run);
    const attentionFrames=(run.events||[]).filter(f=>f.t==='recovery'||f.t==='approval'&&f.state==='pending'||f.t==='choice'&&f.picked==null&&!f.closed).map(f=>f.id);
    const attention=run.error||['waiting','needs_attention','waiting_for_approval','waiting_for_input'].includes(run.state)||attentionFrames.length?JSON.stringify([run.state,run.error,attentionFrames]):null;
    if(attention&&attention!==card.attention)card.details.open=true;card.attention=attention;
    for(const[key,b]of launchers)b.dataset.running=String([...runs.values()].some(r=>r.provider===key&&!terminal.has(r.state)));
    renderStrip();
  }
  window.DreamAgentRuns={render:renderRun,details:renderDetails,status:statusWord,active,needsYou,activity,logo:logoFor,plainError,stop:run=>agentAction(run,'session_agent_stop')};
  function sessionChanged(){const next=window.DREAM_SESSION||{};if(next.session_id!==session.session_id){generation++;dialog.close();for(const c of cards.values())c.details.remove();cards.clear();runs.clear();seen.clear();renderStrip();catalog=null;}session=next;
    // DREAM-640: a check mark once the provider itself named the model; its name with a warning when that is
    // not the model Dream asked for. With nothing reported the button reads as it always did.
    const identity=session.model_identity||{},reported=typeof identity.reported==='string'?identity.reported.slice(0,160):'',mismatch=!!reported&&identity.agrees===false;
    const name=mismatch?reported:(session.model||reported||session.provider||'Main model');const display=String(name).replace(/\.gguf$/i,'').replace(/-\d{5}-of-\d{5}$/,'').replace(/-UD-Q[\w_]+$/i,'');main.textContent=(mismatch?'⚠ ':'')+display+(reported&&!mismatch?' ✓':'')+' ⌄';main.dataset.modelConfirmed=mismatch?'mismatch':reported?'yes':'no';
    main.title=[session.provider,session.model,session.reasoning_effort].filter(Boolean).join(' · ')+(mismatch?'\nThe provider says '+reported+' is answering, not the model Dream asked for.':reported?'\nConfirmed by the provider: '+reported:'');}
  window.addEventListener('dream:session',sessionChanged);sessionChanged();
  function counts(data){if(!data)return;totals.textContent=['created','edited','deleted'].map(k=>`${k} ${Number.isSafeInteger(data[k])?data[k]:'—'}`).join(' · ')+` · tools ${Number.isSafeInteger(data.tools)?data.tools:'—'}`;if(data.last_tool)totals.title=String(data.last_tool).slice(0,300);}
  function stats(s){if(s?.prompt_tokens>0&&s.window>0){ctx.textContent='ctx '+Math.min(100,100*s.prompt_tokens/s.window).toFixed(1)+'%';ctx.title=`${s.prompt_tokens.toLocaleString()} / ${s.window.toLocaleString()} tokens · open context inspector`;}}
  function contextBudget(report){
    if(!Number.isFinite(report?.input_tokens)||report.input_tokens<0||!Number.isFinite(report.window)||report.window<=0)return;
    ctx.textContent='ctx ~'+Math.min(100,100*report.input_tokens/report.window).toFixed(1)+'%';
    ctx.title=`Estimated working context: ${report.input_tokens.toLocaleString()} / ${report.window.toLocaleString()} tokens · ${report.method||'local estimate'} · open context inspector`;
  }
  $('input').placeholder='Message Dream';
  const motion=matchMedia('(prefers-reduced-motion: reduce)');
  function reveal(node){
    if(motion.matches||document.documentElement.dataset.dreamView!=='chat'||!node.animate)return;
    node.animate([{opacity:0,transform:'translateY(4px)'},{opacity:1,transform:'translateY(0)'}],{duration:220,easing:'cubic-bezier(.22,.61,.36,1)'});
  }
  let replaying=false;
  new MutationObserver(records=>{if(replaying)return;for(const record of records)for(const n of record.addedNodes)if(n.nodeType===1&&n.matches('.msg,.tool,.cw-task,.permission-card'))reveal(n);}).observe($('stream'),{childList:true});
  let phaseName='Ready', phaseIcon='resting';
  window.DreamActivityStates?.put(phase,phaseIcon,false);
  function setPhase(name,icon='processing'){if(name===phaseName&&icon===phaseIcon)return;phaseName=name;phaseIcon=icon;phase.textContent=name;window.DreamActivityStates?.put(phase,icon,!['resting','warning','waiting'].includes(icon));phase.dataset.active=String(!['Ready','Needs attention','Waiting for permission'].includes(name));reveal(phase);}
  window.addEventListener('dream:event',event=>{const m=event.detail?.m;if(!m)return;const d=m.data||{};
    if(m.kind==='session_agent_activity'){renderRun(d);return;}
    if(m.kind==='provider_wait'){providerWait=d&&typeof d==='object'?d:null;if(providerWait)setPhase('Waiting for '+String(providerWait.label||'the provider'),'waiting');queueMicrotask(renderLive);return;}
    if(providerWait&&!['stats','context_budget','activity_counts'].includes(m.kind))providerWait=null;   // the turn moved on, or ended
    if(!['stats','context_budget','activity_counts'].includes(m.kind))lastEventAt=Date.now();
    if(m.kind==='turn_start'){turnStarted=Date.now();queueMicrotask(renderLive);}
    if(m.kind==='turn_end'||m.kind==='result')queueMicrotask(renderLive);
    if(m.kind==='activity_counts')counts(d);
    if(m.kind==='hello'){counts(d.activity_counts);}
    if(m.kind==='stats'||m.kind==='result')stats(d);
    if(m.kind==='context_budget')contextBudget(d);
    if(m.kind==='turn_start')setPhase('Preparing');
    if(m.kind==='thinking_delta')setPhase('Thinking','thinking');
    if(m.kind==='tool_use')setPhase(window.DreamSandman?.phase(d.name)||'Using '+String(d.name||'tool').split('__').at(-1),window.DreamActivityStates?.byTool(d.name)||'tool-call');
    if(m.kind==='text_delta')setPhase('Writing response','writing');
    if(m.kind==='turn_end'||m.kind==='result')setPhase(d.is_error?'Needs attention':'Ready',d.is_error?'warning':'resting');
    if(m.kind==='permission')setPhase('Waiting for permission','waiting');
    if(m.kind==='error')setPhase('Needs attention','warning');
    if(m.kind==='history'){replaying=true;queueMicrotask(()=>{replaying=false;});cards.clear();runs.clear();renderStrip();}
  });
  // Move the actual composer: draft, upload controllers and handlers retain identity.
  const home=document.createComment('shared composer home');footer.before(home);
  const lucidSlot=document.querySelector('#dream-nested-page .nd-composer');
  function placeComposer(){
    const lucid=document.documentElement.dataset.dreamView==='nested';
    const target=lucid?lucidSlot:home.parentNode;if(!target)return;
    if(lucid&&footer.parentNode!==target)target.prepend(footer);
    else if(!lucid&&footer.previousSibling!==home)home.after(footer);
    lucidSlot?.classList.toggle('nd-shared-composer',lucid);
    if(['chat','nested'].includes(document.documentElement.dataset.dreamView))requestAnimationFrame(grow);
  }
  new MutationObserver(placeComposer).observe(document.documentElement,{attributes:true,attributeFilter:['data-dream-view']});
  window.addEventListener('load',placeComposer,{once:true});
  // Lucid keeps its live-steering default. Chat keeps its explicit Queue/Steer pair.
  // Keep local delivery receipts visible beside the shared input in Lucid.
  new MutationObserver(records=>{if(document.documentElement.dataset.dreamView!=='nested')return;for(const r of records)for(const n of r.addedNodes){if(n.nodeType!==1||!n.classList.contains('sys'))continue;const status=$('nd-status');status.textContent=n.textContent;if(n.classList.contains('error'))status.dataset.error='true';else delete status.dataset.error;}}).observe($('stream'),{childList:true});
  const lucidSteer=()=>document.documentElement.dataset.dreamView==='nested'&&window.DreamNested?.turnRunning();
  $('input').addEventListener('keydown',e=>{
    if(lucidSteer()&&e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&!e.ctrlKey&&!e.metaKey&&!e.altKey){e.preventDefault();e.stopImmediatePropagation();submit('steer');}
  },true);
  $('send').addEventListener('click',e=>{if(lucidSteer()){e.preventDefault();e.stopImmediatePropagation();submit('steer');}},true);
  $('stop').addEventListener('click',e=>{if(document.documentElement.dataset.dreamView==='nested'){e.preventDefault();e.stopImmediatePropagation();window.DreamNested?.stopTurn($('stop'));}},true);
  function syncSendLabel(){const lucid=document.documentElement.dataset.dreamView==='nested';const live=!lucid&&typeof liveFirst==='function'&&liveFirst();const label=lucid?(lucidSteer()?'Steer':'Send'):(working&&!live?'Queue':'Send');if($('send').textContent!==label)$('send').textContent=label;$('send').setAttribute('aria-label',label);if(live){$('steer').hidden=true;$('send').title='Send now · the model reads it when its current step finishes';}if(lucid)$('stop').hidden=!lucidSteer();}
  new MutationObserver(syncSendLabel).observe($('send'),{childList:true});
  window.addEventListener('dream:view',()=>{syncSendLabel();if(document.documentElement.dataset.dreamView!=='nested')$('stop').hidden=!working;});
  window.addEventListener('dream:event',syncSendLabel);
  syncSendLabel();
  window.DreamBench={open:(provider,draft)=>window.DreamToolsDock?.open('agents',{provider,draft}),openMain,consumeMention:async text=>{const match=/(?:^|\s)@(claude|gemini|grok|codex)\b/i.exec(text);if(!match)return false;
    const draft=(text.slice(0,match.index)+' '+text.slice(match.index+match[0].length)).trim();window.DreamToolsDock?.open('agents',{provider:aliases[match[1].toLowerCase()],draft});return true;}};
})();
