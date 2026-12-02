/* Shared account controls. Secrets travel only to the authenticated local account route. */
(() => {
  'use strict';
  const $=id=>document.getElementById(id), node=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
  const section=node('section',undefined,'da-accounts');section.id='dream-accounts';
  section.append(node('h2','Accounts'),node('p','Use the same sign-ins in Chat and Bots. API keys are managed separately.','da-help'));
  const status=node('p','','da-status');status.setAttribute('role','status');
  const list=node('div',undefined,'da-account-list'),keys=node('div',undefined,'da-key-list');
  const heading=node('h3','API keys'),help=node('p','Saved keys stay in the system keyring. An environment key takes precedence. Saving does not make a provider request.','da-help');
  const totals=node('div',undefined,'da-totals'),countAgain=()=>{const read=window.DreamSandman?.refresh?.();if(read)read.then(()=>{if(snapshot)render();},()=>{});};
  const refresh=button('Refresh accounts',()=>{load();loadUsage(true);countAgain();});section.append(refresh,status,list,totals,heading,help,keys);
  let statusReadFailed=false;
  // DREAM-684/688: a provider whose own Factory terminal is working (the owner, 2026-10-11). A separate fact from
  // the sign-in: {key: {detail, until}} on the page's monotonic clock. Read with the accounts, at once on entering
  // Factory, every 30 s while Factory is actually showing, and once when a held proof runs out. A proof that ran out
  // goes out before anything is fetched; a read that hangs is given up after ten seconds and the next is still set.
  // Nothing is scheduled when Factory is not showing and no proof is held.
  let terminals={},terminalTimer=null,terminalReading=0,terminalAbort=null,expiryTimer=null;
  const terminalKey=key=>key==='gemini'?'antigravity':key,tick=()=>performance.now();
  // DREAM-693: showing means the Factory view, a visible document, and (in the workspace window) the active view.
  const factoryShowing=()=>document.documentElement.dataset.dreamView==='deepsleep'&&!document.hidden&&!document.documentElement.classList.contains('workspace-view-inactive');
  function keepTerminals(map){const now=tick(),next={};for(const [key,proof] of Object.entries(map||{})){
      if(proof&&proof.working===true&&Number.isFinite(proof.expires_in)&&proof.expires_in>0)next[terminalKey(key)]={detail:String(proof.detail||'').slice(0,300),until:now+Math.min(900,proof.expires_in)*1000};}
    terminals=next;expireTerminals();watchTerminals();}
  // DREAM-693: expiry has its own timer. A read that is slow or hangs never keeps a light on past its time.
  function expireTerminals(){clearTimeout(expiryTimer);expiryTimer=null;if(dropExpired())state();
    const now=tick(),ends=Object.values(terminals).map(proof=>proof.until-now);if(ends.length)expiryTimer=setTimeout(expireTerminals,Math.max(20,Math.min(...ends)+20));}
  function dropExpired(){const now=tick();let dropped=false;for(const key of Object.keys(terminals))if(terminals[key].until<=now){delete terminals[key];dropped=true;}return dropped;}
  function watchTerminals(){clearTimeout(terminalTimer);terminalTimer=null;if(dropExpired())state();
    const now=tick(),ends=Object.values(terminals).map(proof=>proof.until-now),showing=factoryShowing();if(!showing&&!ends.length)return;
    terminalTimer=setTimeout(readTerminals,Math.max(250,Math.min(showing?30000:Infinity,ends.length?Math.min(...ends)+250:Infinity)));}
  async function readTerminals(){const seq=++terminalReading;clearTimeout(terminalTimer);terminalTimer=null;terminalAbort?.abort();
    const controller=terminalAbort=new AbortController(),limit=setTimeout(()=>controller.abort(),10000);if(dropExpired())state();
    try{const response=await fetch('/api/accounts/terminals',{headers:{'X-Dream-Token':TOKEN},signal:controller.signal}),data=await response.json();
      if(seq!==terminalReading)return;if(response.ok&&data&&data.terminals&&typeof data.terminals==='object')keepTerminals(data.terminals);else watchTerminals();
    }catch(e){if(seq===terminalReading)watchTerminals();}finally{clearTimeout(limit);if(terminalAbort===controller)terminalAbort=null;}
    if(seq===terminalReading)state();}
  const viewChanged=()=>{if(factoryShowing())readTerminals();else watchTerminals();};
  new MutationObserver(viewChanged).observe(document.documentElement,{attributes:true,attributeFilter:['data-dream-view']});
  document.addEventListener('visibilitychange',viewChanged);
  window.addEventListener('dream:workspace-visibility',viewChanged);
  let snapshot=null,login=null,busy=false,timer=null,reading=0,legacyBusy=false,legacyMessage='',busyAction='',refreshFailed=false;
  // DREAM-641: what each signed-in subscription has used and has left, as the provider itself reports it.
  let usage={},usageReading=0,usageAt=0,usagePending=false;
  const when=iso=>{const d=new Date(iso);return isNaN(d)?'':d.toLocaleString([], {weekday:'short',hour:'numeric',minute:'2-digit'});};
  // DREAM-746 (the owner, 2026-11-23, with a picture of polished account cards: [feedback], and [feedback]):
  // each account's card carries its logo, what the account says is left of its limits, and what each of its models
  // used as Dream counted it (window.DreamSandman.usage(): the week and all time). Under the accounts: models that
  // belong to no signed-in account here (the local ones), and the total that never resets.
  const LOGOS={anthropic:'claude',codex:'codex',grok:'grok',antigravity:'gemini',gemini:'gemini'};
  function logoOf(row){const file=LOGOS[row.provider];
    if(file){const img=document.createElement('img');img.src='/assets/provider-logos/'+file+'.svg';img.alt='';img.width=22;img.height=22;img.className='da-logo';return img;}
    const letter=node('span',(String(row.label||'?').trim()[0]||'?').toUpperCase(),'da-logo da-logo-letter');letter.setAttribute('aria-hidden','true');return letter;}
  const short=n=>{n=Number(n)||0;const k=Math.round(n/1000);return n>=999500?String(Math.round(n/100000)/10)+'M':n>=1000?k+'K':String(n);};
  const many=(n,word)=>n.toLocaleString()+' '+word+(n===1?'':'s');
  const counted=()=>{const data=window.DreamSandman?.usage?.();return data&&Array.isArray(data.week)&&Array.isArray(data.all)?data:null;};
  const accountKey=id=>{const key=String(id||'').split(':')[0];return key==='gemini'?'antigravity':key;};
  function modelLine(row,all){const parts=[],turns=Number(row.turns)||0,asks=Number(row.asks)||0,jobs=Number(row.jobs)||0;
    if(turns>0)parts.push(many(turns,'turn'));if(asks>0)parts.push(many(asks,'ask'));if(jobs>0)parts.push(many(jobs,'job'));
    parts.push(short(row.tokens_in)+' in',short(row.tokens_out)+' out');
    if(all&&Number(all.tokens)>Number(row.tokens))parts.push(short(all.tokens)+' all time');
    const share=Math.round((Number(row.share)||0)*100),line=node('div',undefined,'da-model'),head=node('div',undefined,'da-model-top'),bar=node('span',undefined,'da-model-bar'),fill=node('span');
    fill.style.width=Math.max(share,row.tokens?1:0)+'%';bar.append(fill);bar.setAttribute('aria-hidden','true');
    head.append(node('span',String(row.label||row.id),'da-model-name'),node('span',(share<1&&row.tokens?'<1':share)+'%','da-model-share'));
    line.append(head,node('p',parts.join(' · '),'da-model-sub'),bar);return line;}
  const span=days=>'last '+(days===1?'day':days+' days');
  function modelsBlock(row){const data=counted();if(row.status!=='signed_in'||!data)return null;
    const key=accountKey(row.provider),ever=new Map(data.all.map(r=>[r.id,r])),rows=data.week.filter(r=>accountKey(r.id)===key),box=node('div',undefined,'da-models');
    box.dataset.models=key;box.append(node('p','Tokens by model · '+span(data.days),'da-usage-title'));
    for(const r of rows)box.append(modelLine(r,ever.get(r.id)));
    if(!rows.length)box.append(node('p','None counted in the '+span(data.days)+'.','da-model-sub da-model-none'));
    return box;}
  function renderTotals(){totals.replaceChildren();const data=counted();if(!data)return;
    const ever=new Map(data.all.map(r=>[r.id,r])),shown=new Set((snapshot?.accounts||[]).filter(a=>a.status==='signed_in').map(a=>accountKey(a.provider)));
    const others=data.week.filter(r=>!shown.has(accountKey(r.id)));
    if(others.length){const card=node('div',undefined,'da-card da-others'),top=node('div',undefined,'da-account-heading');
      top.append(logoOf({provider:'',label:'Local'}),node('h3','Local and other models'),node('span',span(data.days),'da-badge'));card.append(top);
      for(const r of others)card.append(modelLine(r,ever.get(r.id)));totals.append(card);}
    const life=data.lifetime;if(life&&Number(life.tokens)>0){const card=node('div',undefined,'da-card da-lifetime'),top=node('div',undefined,'da-account-heading'),mark=document.createElement('img');
      mark.src='/assets/dream-mark.svg';mark.alt='';mark.width=24;mark.height=24;mark.className='da-logo';
      const since=Number(life.since)>0?new Date(life.since*1000).toLocaleDateString([], {day:'numeric',month:'short',year:'numeric'}):'';
      top.append(mark,node('h3','All time through Dream'),node('span','never resets','da-badge'));
      card.append(top,node('p',short(life.tokens)+' tokens','da-total-figure'),
        node('p',[short(life.tokens_in)+' in',short(life.tokens_out)+' out',many(Number(life.models)||0,'model'),since?'counted since '+since:''].filter(Boolean).join(' · '),'da-model-sub'));
      totals.append(card);}
    if(totals.children.length)totals.append(node('p','A percentage on a model is its share of all the tokens Dream counted in the '+span(data.days)+'. What is left of a limit is the account\'s own figure.','da-help da-totals-note'));}
  function usageBlock(row){const use=usage[row.provider==='gemini'?'antigravity':row.provider];if(row.managed_by||row.status!=='signed_in'||!use||use.state==='signed_out')return null;
    const box=node('div',undefined,'da-usage');box.dataset.usage=use.provider;
    if(use.state!=='ready'){box.append(node('p',use.error||'Usage is not available.','da-help'));return box;}
    box.append(node('p','Usage'+(use.plan?' · '+use.plan+' plan':''),'da-usage-title'));
    let family='';for(const[i,w]of use.windows.entries()){if(w.group&&w.group!==family)box.append(node('p',w.group,'da-usage-group'));family=w.group||'';const line=node('div',undefined,'da-usage-row'),bar=node('span',undefined,'da-usage-bar'),fill=node('span');
      fill.style.width=Math.max(0,Math.min(100,w.used_percent))+'%';bar.append(fill);bar.setAttribute('role','img');bar.setAttribute('aria-label',(w.group?w.group+' ':'')+w.label+': '+Math.round(w.used_percent)+'% used');
      const reset=w.resets_at?when(w.resets_at):'';line.dataset.level=w.left_percent<=15?'low':w.left_percent<=35?'mid':'ok';   // DREAM-746: the bar's colour
      line.append(node('span',w.label,'da-usage-label'),bar,node('span',Math.round(w.left_percent)+'% left'+(reset?' · resets '+reset:''),'da-usage-left'));
      if(w.models)line.title='Covers: '+w.models;box.append(line);
      if(w.models&&use.windows[i+1]?.models!==w.models)box.append(node('p',w.models,'da-usage-covers'));}
    if(use.models?.length)box.append(node('p','Available now: '+use.models.join(', '),'da-help'));
    return box;}
  async function loadUsage(refresh){if(!refresh&&(usagePending||Date.now()-usageAt<60000))return;usagePending=true;
    const seq=++usageReading,controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),30000);try{
    const response=await fetch('/api/accounts/usage'+(refresh?'?refresh=1':''),{cache:'no-store',signal:controller.signal,headers:{'X-Dream-Token':TOKEN}});
    const data=response.ok?await response.json():null;if(seq!==usageReading||!Array.isArray(data?.usage))return;
    usageAt=Date.now();usage=Object.fromEntries(data.usage.filter(row=>row&&typeof row.provider==='string'&&Array.isArray(row.windows)).map(row=>[row.provider,row]));if(snapshot)render();
  }catch{/* the accounts themselves stay usable */}finally{clearTimeout(timeout);if(seq===usageReading)usagePending=false;}}
  function mount(){const parent=$('dc-accounts');if(parent&&!parent.contains(section))parent.append(section);}
  function button(text,fn){const b=node('button',text);b.type='button';b.onclick=fn;return b;}
  async function api(payload){const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),payload?.action==='signin_refresh'?65000:20000);try{
    const response=await fetch('/api/accounts',{method:payload?'POST':'GET',cache:'no-store',signal:controller.signal,
      headers:{'X-Dream-Token':TOKEN,...(payload?{'Content-Type':'application/json'}:{})},...(payload?{body:JSON.stringify(payload)}:{})});
    const data=await response.json();if(!response.ok||data.ok===false||data.error)throw new Error(data.error||'Account access is unavailable.');return payload?data.result:data;
  }catch(e){if(e.name==='AbortError')throw new Error('Account request timed out. Refresh status before trying again.');throw e;}finally{clearTimeout(timeout);}}
  function frontierState(){const controls={},now=tick();
    // DREAM-688: the proof is carried whatever the sign-in read says, with the seconds it has left (the desktop header
    // gives the light it shows its own expiry). It never sets `signed_in`.
    const proofOf=key=>{const proof=terminals[key];return proof&&proof.until>now?{terminal:true,terminal_expires:Math.max(1,Math.ceil((proof.until-now)/1000)),detail:proof.detail}:null;};
    for(const row of snapshot?.accounts||[]){const key=row.provider==='gemini'?'antigravity':row.provider,proof=row.status!=='signed_in'?proofOf(key):null;
      controls[key]={signed_in:row.status==='signed_in',...(proof?{terminal:true,terminal_expires:proof.terminal_expires}:{}),status:row.status,enabled:!busy,title:(row.label||row.provider)+' · '+(proof?proof.detail:(row.detail||''))};}
    if(statusReadFailed)for(const key of ['anthropic','grok','antigravity','codex']){const proof=proofOf(key);
      controls[key]={signed_in:false,...(proof?{terminal:true,terminal_expires:proof.terminal_expires}:{}),status:'unknown',enabled:!busy,title:proof?proof.detail:'Account status could not be refreshed.'};
    }
    return {controls,statusReadFailed,loginBusy:busy||legacyBusy,message:legacyMessage};}
  function state(){window.dispatchEvent(new CustomEvent('dream:frontier-state',{detail:frontierState()}));}
  function render(){mount();const keyInputs=new Map(Array.from(keys.querySelectorAll('form[data-provider]')).map(form=>[form.dataset.provider,form.querySelector('input')]));list.replaceChildren();keys.replaceChildren();for(const row of snapshot?.accounts||[]){
    const card=node('article',undefined,'da-account'),header=node('div',undefined,'da-account-heading');header.append(node('h3',row.label),node('span',row.status==='signed_in'?'Signed in':row.status==='signed_out'?'Signed out':'Check needed','da-badge'));header.prepend(logoOf(row));card.dataset.status=row.status;card.dataset.provider=row.provider;card.append(header,node('p',row.detail,'da-help'));
    const actions=node('div',undefined,'da-actions'),provider=row.signin_provider||row.provider;
    // DREAM-834: an account that signs in inside its own program (Gemini, in Antigravity) has no sign-in controls here.
    if(row.managed_by){}
    else if(row.status==='signed_in'){
      if(provider==='codex'){
        const renew=button(busyAction==='signin_refresh'?'Refreshing sign-in…':'Refresh sign-in',()=>mutate({action:'signin_refresh',provider}));renew.dataset.accountAction='refresh';actions.append(renew,button('Sign in again',()=>start(provider)));
      }
      actions.append(button('Sign out',()=>mutate({action:'signout',provider})));
    }
    else actions.append(button(provider==='codex' && refreshFailed?'Sign in again':'Sign in with browser',()=>start(provider)));
    actions.querySelectorAll('button').forEach(n=>n.dataset.signinAction='true');card.append(actions);
    {const block=usageBlock(row);if(block)card.append(block);}
    {const block=modelsBlock(row);if(block)card.append(block);}
    if(login&&login.provider===provider){const box=node('div',undefined,'da-signin');box.append(node('p',login.message||'Approve access in your browser.'));
      if(['pending','verifying'].includes(login.state)){const url=safeUrl(login.url);if(url){const link=node('a','Open sign-in page','da-link');link.href=url;link.target='_blank';link.rel='noopener noreferrer';box.append(link);}
        if(login.user_code)box.append(node('p','Code: '+login.user_code,'da-code'));
        if(login.mode==='auth-url'){const form=node('form'),label=node('label','Return URL or code'),input=node('input');input.type='password';input.autocomplete='off';input.maxLength=8000;label.append(input);form.append(label);const submit=node('button','Finish sign-in');submit.type='submit';form.append(submit);form.onsubmit=e=>{e.preventDefault();const text=input.value;input.value='';mutate({action:'signin_submit',id:login.login_id,text});};box.append(form);}
        box.append(button('Cancel sign-in',()=>mutate({action:'signin_cancel',id:login.login_id})));}
      card.append(box);}
    list.append(card);
  }renderTotals();for(const row of snapshot?.api_keys||[]){const form=node('form',undefined,'da-api-key'),header=node('div',undefined,'da-account-heading');header.append(node('h4',row.label),node('span',row.configured?'Configured':'Not configured','da-badge'));form.dataset.provider=row.provider;form.append(header,node('p',row.detail,'da-help'));
    const label=node('label',row.label+' API key'),input=keyInputs.get(row.provider)||node('input');input.type='password';input.name='api-key';input.autocomplete='new-password';input.spellcheck=false;input.maxLength=16384;input.placeholder=row.saved?'Enter a replacement key':'Paste API key';label.append(input);form.append(label);
    const actions=node('div',undefined,'da-actions'),save=node('button','Save key');save.type='submit';actions.append(save);if(row.saved)actions.append(button('Remove saved key',()=>mutate({action:'api_key_remove',provider:row.provider})));form.append(actions);
    form.onsubmit=e=>{e.preventDefault();if(!input.value.trim())return;const key=input.value;input.value='';mutate({action:'api_key_save',provider:row.provider,key});};keys.append(form);}
    section.querySelectorAll('button,input').forEach(n=>n.disabled=busy || !!n.dataset.signinAction && ['pending','verifying'].includes(login?.state));state();}
  function safeUrl(value){try{const u=new URL(value);return u.protocol==='https:'&&u.hostname&&!u.username&&!u.password?u.href:null;}catch{return null;}}
  async function load(){const seq=++reading;try{const data=await api();if(seq!==reading)return;snapshot=data;statusReadFailed=false;
      keepTerminals(Object.fromEntries((data.accounts||[]).filter(row=>row.terminal).map(row=>[row.provider,row.terminal])));render();status.textContent='';}
    catch(e){if(seq===reading){statusReadFailed=true;status.textContent=e.message;state();}}}
  async function mutate(payload){
    if(busy || payload.action==='signin_refresh' && ['pending','verifying'].includes(login?.state))return;
    busy=true;busyAction=payload.action;if(payload.action==='signin_refresh')refreshFailed=false;reading++;render();
    if(payload.action==='signin_refresh')status.textContent='Refreshing ChatGPT sign-in… Interrupted work remains paused.';
    try{const result=await api(payload);if(payload.action==='signin_cancel'){clearTimeout(timer);login=null;}await load();
      status.textContent=result?.message || (payload.action==='api_key_save'?'API key saved for new connections.':payload.action==='api_key_remove'?'Saved API key removed.':'Account updated.');
    }catch(e){if(payload.action==='signin_refresh'){refreshFailed=true;await load();}status.textContent=payload.action==='signin_refresh' ? 'Could not refresh ChatGPT sign-in. Use Sign in again. Interrupted work remains paused.' : e.message;}
    finally{busy=false;busyAction='';render();if(payload.action==='signin_refresh' && document.activeElement===document.body)list.querySelector('[data-account-action="refresh"]')?.focus();}
  }
  async function start(provider){if(busy || ['pending','verifying'].includes(login?.state))return;const popup=window.open('about:blank','_blank');if(popup)popup.opener=null;busy=true;reading++;render();try{
    login=await api({action:'signin_start',provider,...(provider==='codex'?{method:'browser'}:{})});
    const url=safeUrl(login.url);if(url&&popup&&!popup.closed)popup.location.replace(url);else popup?.close();
    status.textContent=login.message||'Complete sign-in in your browser.';clearTimeout(timer);timer=setTimeout(poll,1500);
  }catch(e){popup?.close();status.textContent=e.message;}finally{busy=false;render();}}
  async function poll(){if(!login||login.state!=='pending')return;const id=login.login_id;try{const result=await api({action:'signin_status',id});if(login?.login_id!==id)return;Object.assign(login,result);render();if(login.state==='connected')await load();else if(login.state==='pending')timer=setTimeout(poll,1500);}catch(e){status.textContent=e.message;timer=setTimeout(poll,3000);}}
  function open(){window.DreamWorkspace?.navigate('settings');window.dispatchEvent(new CustomEvent('dream:settings-open',{detail:{section:'accounts'}}));mount();load();loadUsage();}
  async function factoryLogin(provider){
    if(legacyBusy||!['anthropic','codex','grok','antigravity'].includes(provider))return;
    legacyBusy=true;legacyMessage='Opening the native terminal sign-in…';state();
    const request=async payload=>{const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);try{
      const r=await fetch('/api/control',{method:'POST',cache:'no-store',signal:controller.signal,headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/json'},body:JSON.stringify(payload)}),data=await r.json();
      if(!r.ok||data.ok!==true||!data.result)throw new Error(data.error||'The native sign-in was not confirmed.');return data.result;
    }finally{clearTimeout(timeout);}};
    try{let result=await request({action:'provider_login',provider});for(let n=0;result.status==='queued'&&n<30;n++){
      if(typeof result.id!=='string')throw new Error('The native sign-in outcome is unknown. Check its window before retrying.');
      legacyMessage=result.message||'Waiting for the native sign-in window…';state();await new Promise(resolve=>setTimeout(resolve,1000));
      result=(await request({action:'provider_login_status',id:result.id})).request;if(!result)throw new Error('The sign-in request is no longer available.');
    }legacyMessage=result.message||'The native sign-in outcome is unknown. Check its window before retrying.';
    }catch(e){legacyMessage=e.name==='AbortError'?'The sign-in outcome is unknown. Check its window before retrying.':e.message;}finally{legacyBusy=false;state();}
  }
  function loginFromLocation(provider){if(document.documentElement.dataset.dreamView==='deepsleep')return factoryLogin(provider);open();}
  window.addEventListener('dream:accounts-open',()=>{mount();load();loadUsage();countAgain();});
  window.addEventListener('dream:frontier-login',open);
  window.DreamAccounts={open,refresh:load};window.DreamFrontiers={state:frontierState,login:loginFromLocation,refresh:load,refreshTerminals:readTerminals};
  mount();load();
})();
