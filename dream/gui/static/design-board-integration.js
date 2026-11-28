/* Host-owned Chat/board workspace. Feedback only stages an existing chat draft. */
(() => {
  'use strict';
  const root = document.documentElement;
  let layout = {open: false, docked: false}, frame = 0;
  function arrange() {
    frame = 0;
    const host = document.getElementById('design-board');
    const active = !!host && !host.hidden && layout.open && layout.docked;
    const inChat = root.dataset.dreamView === 'chat';
    root.classList.toggle('dream-board-docked', active);
    if (!host) return;
    host.classList.toggle('db-workspace-suspended', active && !inChat);
    host.setAttribute('role', active ? 'region' : 'dialog');
    if (active) host.removeAttribute('aria-modal'); else host.setAttribute('aria-modal', 'true');
    const close = host.querySelector('.db-header button:last-child');
    const compact = document.documentElement.clientWidth < 850;
    if (close) close.textContent = active && compact ? 'Back to chat' : 'Close';
    if (!active || !inChat) return;
    const split = document.querySelector('.split');
    const bounds = split?.getBoundingClientRect();
    if (!bounds) return;
    // The split's left edge remains fixed when its right margin reserves the board.
    const available = root.clientWidth - bounds.left;
    const chatWidth = Math.max(320, Math.min(680, Math.round(available * .42)));
    const left = compact ? Math.max(8, bounds.left + 8) : bounds.left + chatWidth + 12;
    root.style.setProperty('--db-board-left', left + 'px');
    root.style.setProperty('--db-board-top', Math.max(8, bounds.top + 8) + 'px');
    root.style.setProperty('--db-board-reserve', compact ? '0px' : root.clientWidth - left + 12 + 'px');
  }
  function schedule() { if (!frame) frame = requestAnimationFrame(arrange); }
  window.addEventListener('dream:design-layout', event => {
    const wasDocked = layout.open && layout.docked;
    layout = event.detail || {open: false, docked: false};
    if (layout.open && layout.docked && !wasDocked && root.dataset.dreamView !== 'chat') window.DreamWorkspace?.navigate('chat');
    arrange();
  });
  window.addEventListener('dream:view', schedule);
  window.addEventListener('resize', schedule);
  function install() {
    // DREAM-460 (owner, 2026-11-15): the button wrapped to its own line in the composer controls when the
    // preview was open. It belongs on the stats line (right-aligned), which has room and wraps cleanly.
    const bench = document.querySelector('.cw-measures') || document.getElementById('cw-bench');
    if (bench && !document.getElementById('chat-design-board')) {
      const entry = document.createElement('button');
      entry.id = 'chat-design-board'; entry.type = 'button'; entry.textContent = 'Design board';
      entry.title = 'Open your repository design board beside Chat';
      entry.addEventListener('click', () => window.DreamDesignBoard?.open({docked: true}));
      bench.append(entry);
      // DREAM-642: pinned to the right end of the counts line, so a long line wraps beside it, not it under the line
      if (bench.classList.contains('cw-measures')) bench.classList.add('has-design-board');
    }
    const split = document.querySelector('.split');
    if (split) new ResizeObserver(schedule).observe(split);
    schedule();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install, {once: true}); else install();
  let comparisonStaging = false;
  window.addEventListener('dream:design-compare-feedback', event => {
    const detail = event.detail || {};
    detail.completion = (async () => {
      if (comparisonStaging) throw Error('Another comparison is being added. Your review is kept.');
      const session = window.DREAM_SESSION, composer = document.getElementById('input');
      const identityMatches = () => detail.workspace && detail.session_id && window.DREAM_SESSION?.workspace === detail.workspace && window.DREAM_SESSION?.session_id === detail.session_id;
      const available = () => identityMatches() && typeof detail.stillCurrent === 'function' && detail.stillCurrent()
        && composer && !composer.disabled && !composer.readOnly && !window.DREAM_PROJECT_SWITCHING && !document.querySelector('footer')?.inert && !(typeof sending !== 'undefined' && sending);
      if (!session?.session_id || !available() || typeof detail.verifyCurrent !== 'function') throw Error('The conversation changed or Chat is busy. Your review is kept.');
      if (typeof detail.text !== 'string' || !detail.text.trim() || detail.text.length > 24000) throw Error('Shorten the comparison findings before adding them. Your review is kept.');
      if (!(detail.image instanceof Blob) || detail.image.type !== 'image/png' || detail.image.size > 20 * 1024 * 1024) throw Error('The comparison needs a confirmed PNG screenshot under 20 MiB.');
      if (typeof draftAttachments === 'undefined') throw Error('Screenshot attachments need Dream Chat. Your review is kept.');
      const combined = () => {
        const text = composer.value ? composer.value + '\n\n' + detail.text : detail.text;
        if (text.length > 64000) throw Error('The chat draft and findings exceed 64,000 characters. Your review is kept.');
        return text;
      };
      combined();
      if (draftAttachments.ids().length >= 8) throw Error('Chat already has 8 attachments. Remove one; your review is kept.');
      comparisonStaging = true;
      try {
        const response = await fetch('/api/upload?name=design-comparison.png', {method: 'POST', signal: detail.signal,
          headers: {'Content-Type': 'application/octet-stream', 'X-Dream-Token': typeof TOKEN !== 'undefined' ? TOKEN : '',
            'X-Dream-Workspace': encodeURIComponent(detail.workspace), 'X-Dream-Session': encodeURIComponent(detail.session_id)}, body: detail.image});
        const uploaded = await response.json();
        if (!response.ok) throw Error(uploaded.error || 'The comparison screenshot could not be attached. Your review is kept.');
        await detail.verifyCurrent();
        if (!available() || uploaded.workspace !== detail.workspace || uploaded.session_id !== detail.session_id) throw Error('The design or conversation changed. Your review is kept.');
        const text = combined();
        if (draftAttachments.ids().length >= 8) throw Error('Chat already has 8 attachments. Your review is kept.');
        draftAttachments.adopt([uploaded]);
        composer.value = text; composer.dispatchEvent(new Event('input', {bubbles: true}));
        if (typeof grow === 'function') grow(); draftAttachments.save();
        window.DreamWorkspace?.navigate('chat');
        return true;
      } finally {comparisonStaging = false;}
    })();
  });
  window.addEventListener('dream:design-feedback', event => {
    const detail = event.detail || {};
    const refuse = message => { detail.error = message; event.preventDefault(); };
    const session = window.DREAM_SESSION;
    const composer = document.getElementById('input');
    if(!session?.session_id || !detail.workspace || detail.workspace !== session.workspace)
      return refuse('The conversation changed. Reopen the board in the intended repository before adding feedback.');
    if(!composer || composer.disabled || composer.readOnly || window.DREAM_PROJECT_SWITCHING
        || document.querySelector('footer')?.inert || (typeof sending !== 'undefined' && sending))
      return refuse('Wait until the chat draft is available. Your board request is kept.');
    if(typeof detail.text !== 'string' || !detail.text.trim() || detail.text.length > 24000)
      return refuse('Write a shorter design request before adding it to Chat.');
    const before = composer.value;
    const combined = before ? before + '\n\n' + detail.text : detail.text;
    if(combined.length > 64000)
      return refuse('The chat draft and design request exceed 64,000 characters. Shorten the draft; your request is kept.');
    composer.value = combined;
    composer.dispatchEvent(new Event('input', {bubbles: true}));
    if(typeof grow === 'function') grow();
    if(typeof draftAttachments !== 'undefined') draftAttachments.save();
    window.DreamWorkspace?.navigate('chat');
    if(typeof companion !== 'undefined') companion?.compose();
    window.DreamDesignBoard?.setDocked(true);
    arrange();
    composer.focus();
    detail.accepted = true;
  });
})();
