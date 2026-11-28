/* Git-only inspection. Never submits a prompt or edits a file. */
(() => {
  'use strict';
  if(!window.DreamToolsDock || document.getElementById('git-diff-panel'))return;
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const panel=el('section',undefined,'gd-panel');panel.id='git-diff-panel';panel.setAttribute('aria-label','Live Git diff');
  const title=el('h3','Working changes'),help=el('p','Read directly from Git and your files. No model tokens. Refreshes while this pane is open.','gd-help');
  const status=el('p','Open Diff to inspect this workspace.','gd-status');status.setAttribute('role','status');status.setAttribute('aria-live','polite');
  const refresh=el('button','Refresh diff');refresh.type='button';
  const files=el('div',undefined,'gd-files'),details=el('details',undefined,'gd-help');details.append(el('summary','About this preview'),el('p','Compares raw file bytes. Git clean filters and text converters are not run, so normalized line endings may appear changed. Symbolic links and untracked contents are not read. Large repositories and patches are bounded and marked when incomplete.'));panel.append(title,help,refresh,status,files,details);
  let visible=false,timer=null,pending=null,sequence=0,activeSession='',fingerprint='';
  const sid=()=>window.DREAM_SESSION?.session_id||'';
  const stop=()=>{clearTimeout(timer);timer=null;};
  const abort=()=>{sequence++;pending?.abort();pending=null;};
  function render(data){
    const next=JSON.stringify([data.is_git,data.files,data.counts,data.warnings,data.truncated]);
    if(next===fingerprint)return;fingerprint=next;
    const focused=files.contains(document.activeElement)?{key:document.activeElement.closest('details')?.dataset.key,tag:document.activeElement.tagName.toLowerCase()}:null;
    const expanded=new Set(Array.from(files.querySelectorAll('details[open]')).map(n=>n.dataset.key));
    files.replaceChildren();
    if(!data.is_git){files.append(el('p','This workspace is not a Git repository. Choose a repository to see its changes.','gd-help'));return;}
    for(const warning of data.warnings||[])files.append(el('p',warning,'gd-warning'));
    if(!data.files?.length){files.append(el('p','No changes found in the inspected files.','gd-empty'));return;}
    for(const area of ['staged','unstaged','untracked']){
      const rows=data.files.filter(f=>f.area===area);if(!rows.length)continue;
      const section=el('section',undefined,'gd-group');section.append(el('h4',area[0].toUpperCase()+area.slice(1)+' · '+(data.counts?.[area]??rows.length)));
      for(const file of rows){
        const row=el('details',undefined,'gd-file');row.dataset.key=area+'\0'+file.path;row.open=expanded.has(row.dataset.key);
        const heading=el('summary');heading.append(el('span',file.path,'gd-path'),el('span',file.change,'gd-change'));row.append(heading);
        if(file.note)row.append(el('p',file.note,'gd-help'));
        if(file.patch){const pre=el('pre',undefined,'gd-patch');pre.tabIndex=0;pre.setAttribute('aria-label','Diff for '+file.path);
          for(const line of file.patch.split('\n'))pre.append(el('span',line+'\n',line.startsWith('@@')?'gd-hunk':line.startsWith('+')&&!line.startsWith('+++')?'gd-add':line.startsWith('-')&&!line.startsWith('---')?'gd-remove':''));
          row.append(pre);
        }
        section.append(row);
      }
      files.append(section);
    }
    if(focused){const row=Array.from(files.querySelectorAll('details')).find(n=>n.dataset.key===focused.key);(row?.querySelector(focused.tag==='pre'?'pre':'summary')||refresh).focus({preventScroll:true});}
  }
  async function load(quiet=false){
    stop();abort();const token=sequence,session=sid();
    if(!session){status.textContent='No active workspace session.';files.replaceChildren();fingerprint='';return;}
    const controller=new AbortController();pending=controller;const timeout=setTimeout(()=>controller.abort(),15000);
    if(!quiet)status.textContent='Reading Git changes…';refresh.setAttribute('aria-disabled','true');
    try{
      const response=await fetch('/api/control',{method:'POST',headers:{'X-Dream-Token':TOKEN,'Content-Type':'application/json'},body:JSON.stringify({action:'git_diff',session_id:session}),cache:'no-store',signal:controller.signal});
      const data=await response.json();if(!response.ok||data.ok===false)throw new Error(data.error||'Git inspection is unavailable.');
      if(token!==sequence||session!==sid()||!visible)return;
      if(data.result?.session_id!==session)throw new Error('The workspace changed. Refresh to inspect the current session.');
      render(data.result);status.textContent='Updated '+new Date().toLocaleTimeString()+'.';
      if(visible&&!document.hidden)timer=setTimeout(()=>load(true),5000);
    }catch(error){if(token!==sequence||session!==sid()||!visible)return;status.textContent=error.name==='AbortError'?'Git inspection timed out. Refresh to try again.':error.message;files.replaceChildren();fingerprint='';}
    finally{clearTimeout(timeout);if(token===sequence){pending=null;refresh.setAttribute('aria-disabled','false');}}
  }
  refresh.onclick=()=>{if(!pending)load();};
  window.addEventListener('dream:tools-tab',event=>{visible=event.detail?.visible===true&&event.detail.key==='diff';if(visible)load();else{stop();abort();refresh.setAttribute('aria-disabled','false');}});
  window.addEventListener('dream:session',()=>{if(activeSession===sid())return;activeSession=sid();stop();abort();fingerprint='';files.replaceChildren();status.textContent='';refresh.setAttribute('aria-disabled','false');if(visible)load();});
  document.addEventListener('visibilitychange',()=>{if(document.hidden){stop();abort();refresh.setAttribute('aria-disabled','false');}else if(visible)load(true);});
  window.DreamToolsDock.register('diff',{label:'Diff',element:panel});
})();
