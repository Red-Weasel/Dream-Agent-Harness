/* Repository session selection is a local control. It never submits a model prompt. */
(() => {
  'use strict';
  const node = (tag, text, cls) => { const n = document.createElement(tag); if(text !== undefined)n.textContent=text; if(cls)n.className=cls; return n; };
  const dialog=node('dialog',undefined,'session-picker'); dialog.id='session-picker';dialog.setAttribute('aria-labelledby','session-picker-title');
  const header=node('div',undefined,'sp-header'),heading=node('h2','Resume a conversation');heading.id='session-picker-title';
  const close=node('button','Close');close.type='button';close.setAttribute('aria-label','Close saved conversations');header.append(heading,close);
  const bounds=node('p','Uses your selected model and waits for your next message. Saved conversation text is restored for reference. Shows the 200 most recently updated conversations per category.','sp-bounds');
  const workspace=node('p','','sp-workspace'),search=node('input');search.type='search';search.placeholder='Search saved conversations';search.setAttribute('aria-label','Search saved conversations');
  const filters=node('div',undefined,'sp-filters'),label=node('label'),background=node('input');background.type='checkbox';label.append(background,document.createTextNode('Include background sessions'));
  const sort=node('select');sort.setAttribute('aria-label','Sort saved conversations');sort.append(new Option('Recently updated','updated_at'),new Option('Recently created','started_at'));filters.append(label,sort);
  const status=node('p','','sp-status');status.setAttribute('role','status');
  const list=node('div',undefined,'sp-list');list.id='session-picker-list';list.setAttribute('role','listbox');list.setAttribute('aria-label','Saved conversations');list.tabIndex=0;
  const footer=node('div',undefined,'sp-footer'),hint=node('span','↑ ↓ Select · Enter Resume · Esc Close'),refresh=node('button','Refresh'),resume=node('button','Resume conversation','sp-primary');refresh.type=resume.type='button';
  footer.append(hint,refresh,resume);dialog.append(header,workspace,search,filters,status,list,bounds,footer);document.body.append(dialog);
  let rows=[],filtered=[],selected='',session='',generation=0,pending=null,loading=false,resuming=false,previousFocus=null;
  const sid=()=>window.DREAM_SESSION?.session_id || vitals.session;
  const stale=(id,seq)=>!dialog.open||id!==sid()||id!==session||seq!==generation;
  function controls(){resume.disabled=loading||resuming||!selected||working;refresh.disabled=resuming||loading;close.disabled=resuming;search.disabled=resuming;sort.disabled=resuming;background.disabled=resuming;}
  function paint(){
    const query=search.value.trim().toLocaleLowerCase();
    filtered=rows.filter(row=>(background.checked||!row.background)&&(`${row.title} ${row.id}`).toLocaleLowerCase().includes(query))
      .sort((a,b)=>String(b[sort.value]||'').localeCompare(String(a[sort.value]||''))||(b.updated_order||0)-(a.updated_order||0)||b.id.localeCompare(a.id));
    if(!filtered.some(row=>row.id===selected))selected=filtered[0]?.id||'';
    list.replaceChildren();
    for(const row of filtered){
      const item=node('div',undefined,'sp-row');item.id='sp-row-'+filtered.indexOf(row);item.dataset.sessionId=row.id;item.setAttribute('role','option');item.setAttribute('aria-selected',String(row.id===selected));
      const date=new Date(row.updated_at||row.started_at||'');
      item.append(node('strong',row.title||'Untitled conversation'),node('span',`${Number.isNaN(date.getTime())?'Date unavailable':date.toLocaleString()} · ${row.turn_count||0} record${row.turn_count===1?'':'s'}${row.background?' · Background session':''}`),node('small',row.id));
      item.addEventListener('click',()=>{selected=row.id;paint();list.focus();});list.append(item);
    }
    const chosen=list.querySelector('[aria-selected="true"]');if(chosen){list.setAttribute('aria-activedescendant',chosen.id);chosen.scrollIntoView({block:'nearest'});}else list.removeAttribute('aria-activedescendant');
    if(!loading&&!resuming)status.textContent=working?'An agent is working. You can browse now and resume when it finishes.':!rows.length?'No saved sessions in this repository.':!filtered.length?'No conversations match these filters.':`${filtered.length} saved conversation${filtered.length===1?'':'s'} in this repository.`;
    controls();
  }
  async function request(prompt, controller){
    const response=await fetch('/api/prompt',{method:'POST',cache:'no-store',signal:controller.signal,headers:{'Content-Type':'application/json','X-Dream-Token':TOKEN},body:JSON.stringify({prompt,attachments:[],session_id:session})});
    const data=await response.json().catch(()=>null);
    if(!response.ok)throw Error(data?.error||`Could not read saved conversations (HTTP ${response.status}).`);
    if(data?.ok!==true||!Array.isArray(data.result?.notices))throw Error('Dream did not confirm the operation. Check the chat before retrying.');
    return data.result;
  }
  async function load(){
    pending?.abort();const seq=++generation,id=session;pending=new AbortController();const controller=pending,timeout=setTimeout(()=>controller.abort(),15000);
    loading=true;rows=[];selected='';paint();status.textContent='Reading saved conversations…';
    try{
      const result=await request('/resume',controller);if(stale(id,seq))return;
      if(!Array.isArray(result.sessions)||result.session_id&&result.session_id!==id)throw Error('The workspace changed. Close and reopen saved conversations.');
      rows=result.sessions.filter(row=>row&&typeof row.id==='string'&&typeof row.title==='string');
      workspace.textContent=result.workspace||window.DREAM_SESSION?.workspace||'Current repository';loading=false;paint();
    }catch(error){if(stale(id,seq))return;loading=false;paint();status.textContent=error.name==='AbortError'?'Reading sessions timed out. Refresh to try again.':error.message;}
    finally{clearTimeout(timeout);if(seq===generation){pending=null;controls();}}
  }
  async function restore(){
    if(loading||resuming||!selected||working||session!==sid())return;
    const id=session,seq=generation,chosen=selected;resuming=true;controls();status.textContent='Restoring saved conversation…';
    const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),20000);pending=controller;
    try{
      const result=await request('/resume '+chosen,controller);if(stale(id,seq))return;
      if(result.source_session_id!==chosen)throw Error('Dream did not confirm the selected conversation. Check the chat before retrying.');
      resuming=false;dismiss();window.DreamWorkspace?.navigate('chat');document.getElementById('input')?.focus();
    }catch(error){if(stale(id,seq))return;status.textContent=error.name==='AbortError'?'Recovery outcome is unknown. Check the chat before retrying.':error.message;}
    finally{clearTimeout(timeout);resuming=false;pending=null;controls();}
  }
  function dismiss(){if(resuming)return;generation++;pending?.abort();pending=null;dialog.close();if(previousFocus?.isConnected)previousFocus.focus({preventScroll:true});}
  dialog.addEventListener('cancel',event=>{event.preventDefault();dismiss();});close.addEventListener('click',dismiss);refresh.addEventListener('click',load);resume.addEventListener('click',restore);
  search.addEventListener('input',paint);background.addEventListener('change',paint);sort.addEventListener('change',paint);
  dialog.addEventListener('keydown',event=>{
    if(event.isComposing||event.repeat)return;
    if(['ArrowDown','ArrowUp'].includes(event.key)&&!['SELECT','BUTTON'].includes(event.target.tagName)){
      event.preventDefault();const idx=filtered.findIndex(row=>row.id===selected),delta=event.key==='ArrowDown'?1:-1;
      selected=filtered[Math.max(0,Math.min(filtered.length-1,idx+delta))]?.id||'';paint();
    }else if(event.key==='Enter'&&(event.target===search||event.target===list)){event.preventDefault();restore();}
  });
  window.addEventListener('dream:event',event=>{if(!dialog.open)return;if(event.detail?.m?.kind==='hello'&&event.detail.m.data?.session_id!==session){resuming=false;dismiss();}else if(['turn_start','turn_end','result'].includes(event.detail?.m?.kind))setTimeout(()=>{if(dialog.open)paint();},0);});
  window.DreamSessionPicker={open(){previousFocus=document.activeElement;session=sid();if(!session)return false;search.value='';background.checked=false;sort.value='updated_at';dialog.showModal();load();search.focus();return true;}};
})();
