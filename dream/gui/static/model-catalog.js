/* Provider catalogs are observations, never implicit selections. DREAM-439: when the provider's own list cannot be
   read, the server's known list for that provider is shown, marked as suggestions; a model is never typed by hand. */
(() => {
  'use strict';
  let pickerId=0;
  const canonical = key => ({claude:'anthropic',gemini:'antigravity',local:'machx'}[key] || key || '');
  const element = (tag, text) => { const n=document.createElement(tag); if(text!=null)n.textContent=text; return n; };
  const option = (control, value, label, disabled=false) => {const n=element('option',label);n.value=value;n.disabled=disabled;control.append(n);};
  async function request(path, payload) {
    const response=await fetch(path,{method:payload?'POST':'GET',cache:'no-store',credentials:'same-origin',
      headers:{'X-Dream-Token':typeof TOKEN!=='undefined'?TOKEN:'',...(payload?{'Content-Type':'application/json'}:{})},
      ...(payload?{body:JSON.stringify(payload)}:{}),signal:AbortSignal.timeout(20000)});
    const data=await response.json();
    if(!response.ok||data.ok===false)throw Error(data.error||'The model catalog could not be read.');
    return data;
  }
  function normalize(value, provider, transport) {
    const data=value?.result||value;
    if(!data||canonical(data.provider)!==canonical(provider)||data.transport!==transport||!Array.isArray(data.models)||
      typeof data.state!=='string')throw Error('The model catalog response did not match this provider and connection.');
    const seen=new Set(),levels=row=>Array.isArray(row.efforts)?[...new Set(row.efforts.filter(level=>typeof level==='string'&&level))]:[];
    let models=['ready','cached'].includes(data.state)?data.models.filter(row=>{
      if(!row||typeof row.id!=='string'||!row.id||row.id==='__custom__'||seen.has(row.id)||!row.catalog_source||row.catalog_source==='bundled')return false;
      seen.add(row.id);return true;
    }).map(row=>({...row,efforts:levels(row)})):[];
    let suggested=false;
    if(!models.length&&Array.isArray(data.fallback)){
      models=data.fallback.filter(row=>{
        if(!row||typeof row.id!=='string'||!row.id||row.id==='__custom__'||seen.has(row.id))return false;
        seen.add(row.id);return true;
      }).map(row=>({...row,catalog_source:row.catalog_source==='remembered'?'remembered':'bundled',suggested:true,efforts:levels(row)}));
      suggested=models.length>0;
    }
    // DREAM-440: suggestions are the provider's last returned list when Dream has one.
    const seenOn=suggested?models.find(row=>row.catalog_source==='remembered'&&typeof row.seen==='string'&&row.seen)?.seen||'':'';
    return {...data,models,suggested,seenOn};
  }
  async function read(provider,transport='shared',refresh=false,fetcher=request) {
    const key=canonical(provider),path='/api/model-catalog';
    return normalize(await fetcher(refresh?path:path+'?'+new URLSearchParams({provider:key,transport}),refresh?{provider:key,transport}:undefined),key,transport);
  }
  function describe(data, selected) {
    if(!data)return 'Catalog not read. Refresh models to check available choices.';
    const row=data.models.find(item=>item.id===selected);
    const state=data.state==='empty'?'Provider returned no models. Refresh to retry, or choose provider default.':data.suggested?(data.error||'The provider\'s own model list could not be read.')+(data.seenOn?' Showing the models it listed on '+data.seenOn+'; access is checked when it runs.':' Showing Dream\'s known models for this provider; access is checked when it runs.'):data.state==='cached'?'Cached catalog; refresh to check for changes.':data.state==='ready'?(data.models.length?'Provider catalog loaded.':'Provider returned no models. Refresh to retry, or choose provider default.'):data.error||'Catalog unavailable. Refresh to retry, or choose provider default.';
    const selectedNote=selected&&!row?'The saved model is not in this list; choose one from the list.':row?.suggested?(row.catalog_source==='remembered'?'Listed by this provider on '+(row.seen||'an earlier check')+'; not confirmed now.':'Suggested by Dream; not confirmed by your account.'):row?[row.catalog_note||('Source: '+row.catalog_source.replaceAll('_',' ')+'.'),row.catalog_freshness==='stale'?'Catalog is stale.':'',row.availability_checked?'Availability checked.':'Account access has not been checked.',row.capability_note||(!row.efforts.length?'No supported effort levels reported.':'')].filter(Boolean).join(' '):'';
    return [state,data.error&&data.state==='cached'?data.error:'',selectedNote].filter(Boolean).join(' ');
  }
  function bind({model,effort,provider,transport=()=> 'shared',host,fetcher=request,scope=()=>window.DREAM_SESSION?.session_id||'',defaultLabel='Provider default',defaultEffortLabel='Provider default',effectiveModel=()=>model.value.trim(),inheritedEffort=()=>'',inheritModel=false,custom=false,onChange=()=>{}}) {
    custom=false;   // DREAM-439: never a typed model ID
    // Keep the existing input as the submission value; the visible picker makes custom IDs explicit.
    const label=model.getAttribute('aria-label')||model.labels?.[0]?.textContent?.trim()||'Model';
    const labels=[...(model.labels||[])];
    const required=model.required;model.type='hidden';model.hidden=true;model.removeAttribute('aria-label');model.required=false;
    const select=element('select'),customInput=element('input'),details=element('div'),status=element('p'),refresh=element('button','Refresh models');
    select.id='dream-model-picker-'+(++pickerId);for(const labelNode of labels)if(labelNode.htmlFor===model.id)labelNode.htmlFor=select.id;
    select.required=required;select.setAttribute('aria-label',label);select.className=model.className;select.style.maxWidth='100%';select.style.minWidth='0';
    customInput.setAttribute('aria-label','Custom '+label.toLowerCase()+' ID');customInput.placeholder='Exact model ID';customInput.maxLength=256;if(model.pattern)customInput.pattern=model.pattern;customInput.hidden=true;customInput.style.maxWidth='100%';
    details.className='model-catalog-details';status.className='model-catalog-status';status.setAttribute('role','status');status.style.overflowWrap='anywhere';
    refresh.type='button';refresh.setAttribute('aria-label','Refresh '+label.toLowerCase()+' catalog');details.append(status,refresh);
    model.after(select,customInput);(host||model.parentElement).append(details);
    let data=null,sequence=0,currentKey='',customMode=false,loading=false;
    const key=()=>JSON.stringify([canonical(provider()),transport(),scope()]);
    const selection=()=>model.value.trim();
    function efforts(saved=effort?.value||'') {
      if(!effort)return;
      const levels=data?.models.find(row=>row.id===effectiveModel())?.efforts||[];
      effort.replaceChildren();option(effort,'',defaultEffortLabel);
      for(const level of levels)option(effort,level,level);
      if(saved&&!levels.includes(saved))option(effort,saved,saved+' · unverified, choose a supported effort',true);
      effort.value=saved;
      validateEffort();
      // Keep default reachable when an old effort loses support.
    }
    function draw(savedEffort=effort?.value||'') {
      const selected=selection();select.required=required||(!inheritModel&&transport()==='shared'&&canonical(provider())!=='machx');select.replaceChildren();option(select,'',defaultLabel);
      for(const row of data?.models||[])option(select,row.id,(row.label||row.id)+(row.suggested?' · suggested':data.state==='cached'?' · cached':''));
      if(selected&&!data?.models.some(row=>row.id===selected)&&!customMode)option(select,selected,selected+' · unverified / not in catalog',true);
      if(custom)option(select,'__custom__','Custom model ID…');
      select.value=customMode?'__custom__':selected;customInput.hidden=!customMode;customInput.value=customMode?model.value:'';
      customInput.required=customMode;validateModel();efforts(savedEffort);
      status.textContent=loading?'Loading model catalog…':describe(data,selected);refresh.disabled=loading;refresh.textContent=loading?'Loading models…':'Refresh models';select.disabled=customInput.disabled=!!model.disabled;refresh.disabled=loading||!!model.disabled;
    }
    function validateModel(){
      const selected=selection(),effective=effectiveModel();
      const absent=!!selected&&!customMode&&!data?.models.some(row=>row.id===selected);
      const inheritedAbsent=inheritModel&&!selected&&!!effective&&!data?.models.some(row=>row.id===effective);
      select.setCustomValidity(absent||inheritedAbsent?'Choose a model from the list.':'');
    }
    function validateEffort(){
      if(!effort)return;
      const levels=data?.models.find(row=>row.id===effectiveModel())?.efforts||[],value=effort.value||inheritedEffort();
      effort.setCustomValidity(value&&!levels.includes(value)?(effort.value?'Choose provider default or an effort reported for this model.':'The inherited mission effort is not reported for this model. Choose a supported effort or change the mission effort.'):'');
    }
    if(effort)effort.addEventListener('change',validateEffort);
    const lock=()=>{select.disabled=customInput.disabled=!!model.disabled;refresh.disabled=loading||!!model.disabled;};
    new MutationObserver(lock).observe(model,{attributes:true,attributeFilter:['disabled']});
    function changed() {model.dispatchEvent(new Event('input',{bubbles:true}));model.dispatchEvent(new Event('change',{bubbles:true}));onChange();}
    select.onchange=()=>{customMode=select.value==='__custom__';model.value=customMode?'':select.value;if(effort)effort.value='';draw('');changed();if(customMode)customInput.focus();};
    customInput.oninput=()=>{model.value=customInput.value;validateModel();if(effort)effort.value='';efforts('');status.textContent=describe(data,selection());changed();};
    async function load(force=false) {
      const captured=key();if(!force&&captured===currentKey)return;
      currentKey=captured;const seq=++sequence,wasConnected=select.isConnected;data=null;loading=true;draw();
      try {
        const result=await read(provider(),transport(),force,fetcher);
        if(seq!==sequence||captured!==key()||(wasConnected&&!select.isConnected))return;
        data=result;
      } catch(error) {
        if(seq!==sequence||captured!==key()||(wasConnected&&!select.isConnected))return;
        data={state:'error',models:[],error:error.name==='TimeoutError'?'Model catalog timed out. Refresh to retry.':error.message};
      } finally {
        if(seq===sequence&&(!wasConnected||select.isConnected)){
          if(captured!==key()){data={state:'unavailable',models:[],error:'The session or provider changed. Refresh models for this selection.'};currentKey='';}
          loading=false;draw();
          // DREAM-480: the picker showed Dream's hand-typed fallback until the owner clicked Refresh, so a model the
          // provider had dropped (e.g. a dead Gemini id -> 404) stayed selectable. When an ordinary load lands on the
          // fallback (suggested) instead of the provider's own list, fetch the live list automatically, once. The
          // forced reload cannot re-trigger this (guarded on !force), so a provider that is offline just keeps the
          // fallback without looping.
          if(!force&&captured===key()&&data&&data.suggested&&!data.error) load(true);
        }
      }
    }
    refresh.onclick=()=>load(true);
    draw();
    return {load,select,customInput,status,refresh,model:selection,
      sync(savedEffort=effort?.value||''){if(customMode&&model.value!==customInput.value)customMode=false;draw(savedEffort);return load();},
      valid(){return select.reportValidity()&&customInput.reportValidity()&&(!effort||effort.reportValidity());},
      invalidate(){sequence++;currentKey='';data=null;loading=false;draw();}};
  }
  window.DreamModelCatalog={bind,read,normalize,describe,canonical};
})();
