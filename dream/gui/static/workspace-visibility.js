/* Native workspace selection affects presentation, never backend execution. */
(() => {
  const schedule=window.requestAnimationFrame.bind(window),cancel=window.cancelAnimationFrame.bind(window);
  const pending=new Map();let active=true,next=0,connectionState=null,oldInert=false,nativeConnected=true,synchronized=true,noteTimer=null;
  // DREAM-695 (the owner, 2026-11-20): a connection that drops and is back within NOTE_AFTER shows nothing. One that
  // stays down gets a small pill fixed in the corner. Nothing is put in the page's column, so the chat never jumps.
  const NOTE_AFTER=2500;
  function showNote(){
    noteTimer=null;if(connectionState!==false||document.getElementById('workspace-offline-note'))return;
    const note=document.createElement('div');note.id='workspace-offline-note';note.setAttribute('role','status');
    note.textContent='Disconnected · use Reconnect or Recover in the sidebar';
    note.style.cssText='position:fixed;top:14px;right:18px;z-index:2147483000;padding:6px 12px;border-radius:999px;'
      +'color:#f5c56a;background:#17130c;border:1px solid #5a4520;font:12px/1.3 system-ui,sans-serif;white-space:nowrap;pointer-events:none';
    document.body.append(note);
  }
  function renderConnection(){
    const on=nativeConnected&&synchronized;if(connectionState===on)return;connectionState=on;
    const footer=document.querySelector('footer');if(!footer)return;
    clearTimeout(noteTimer);noteTimer=null;
    if(!on){
      oldInert=footer.inert;footer.inert=true;         // locked at once, as before; only the notice waits
      noteTimer=setTimeout(showNote,NOTE_AFTER);
    }else{footer.inert=oldInert;document.getElementById('workspace-offline-note')?.remove();}
  }
  window.requestAnimationFrame=callback=>{
    const id=++next,item={callback,native:null};pending.set(id,item);
    if(active)item.native=schedule(time=>{if(!active)return;pending.delete(id);callback(time);});
    return id;
  };
  window.cancelAnimationFrame=id=>{const item=pending.get(id);if(item?.native!=null)cancel(item.native);pending.delete(id);};
  window.DreamWorkspaceVisibility={
    setActive(on){
      on=!!on;if(on===active)return;active=on;
      document.documentElement.classList.toggle('workspace-view-inactive',!on);
      for(const [id,item] of pending){
        if(item.native!=null)cancel(item.native);item.native=null;
        if(on)item.native=schedule(time=>{if(!active)return;pending.delete(id);item.callback(time);});
      }
      window.dispatchEvent(new CustomEvent('dream:workspace-visibility',{detail:{active:on}}));
    },
    setConnected(on){
      nativeConnected=!!on;renderConnection();
    },
    setSynchronized(on){synchronized=!!on;document.documentElement.dataset.workspaceSynchronized=String(synchronized);renderConnection();}
  };
  const style=document.createElement('style');style.textContent='.workspace-view-inactive *{animation-play-state:paused!important}';document.head.append(style);
})();
