/* Explicit feedback on a frozen preview. Artifact frames never receive this API. */
(() => {
  'use strict';
  const host = document.getElementById('artpanel'), body = document.getElementById('artbody');
  if (!host || !body) return;
  const make = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  const button = (text, action, cls) => {
    const b = make('button', cls, text); b.type = 'button'; b.addEventListener('click', action); return b;
  };
  const start = button('Markup', begin, 'artmode pm-open');
  start.id = 'preview-markup'; start.title = 'Mark the preview and add feedback to your chat draft';
  // DREAM-672: inside the bar's actions element, first. On a wide bar that is the same place as before (right
  // after Open in browser); on a narrow one it is in the More menu with the other secondary actions, so the
  // title keeps its room.
  document.getElementById('artmenu').prepend(start);
  const pane = make('section', 'pm-workspace'); pane.hidden = true;
  pane.setAttribute('aria-label', 'Preview feedback');
  const toolbar = make('div', 'pm-toolbar'); toolbar.setAttribute('role', 'group'); toolbar.setAttribute('aria-label', 'Markup tools');
  const tools = new Map();
  for (const [id, label] of [['pin', 'Note'], ['rect', 'Region'], ['draw', 'Draw']]) {
    const b = button(label, () => selectTool(id)); b.dataset.tool = id; tools.set(id, b); toolbar.append(b);
  }
  const undo = button('Undo', () => { if (!draft || busy) return; draft.marks.pop(); redraw(); });
  const done = button('Done', close, 'pm-done');
  toolbar.append(undo, done);
  const stage = make('div', 'pm-stage');
  const picture = make('div', 'pm-picture');
  const image = make('img'); image.alt = 'Frozen preview for feedback'; image.draggable = false;
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 1000 1000'); svg.setAttribute('preserveAspectRatio', 'none');
  svg.setAttribute('tabindex', '0'); svg.setAttribute('role', 'application');
  svg.setAttribute('aria-label', 'Markup image. Arrow keys move the note position. Enter adds a note.');
  picture.append(image, svg); stage.append(picture);
  const empty = make('div', 'pm-empty');
  empty.append(make('strong', '', 'Attach a screenshot to mark up this preview'),
    make('p', '', 'You can also write feedback below without an image.'));
  const importButton = button('Attach screenshot', () => picker.click());
  const retry = button('Capture preview', capture);
  const picker = make('input'); picker.type = 'file'; picker.accept = 'image/png,image/jpeg,image/webp'; picker.hidden = true;
  empty.append(importButton, retry, picker); stage.append(empty);
  const status = make('p', 'pm-status'); status.setAttribute('role', 'status');
  const notes = make('div', 'pm-notes');
  const meta = make('div', 'pm-meta');
  const list = make('div', 'pm-notes-list');
  const general = make('textarea'); general.placeholder = 'What should change?'; general.maxLength = 4000;
  general.setAttribute('aria-label', 'Overall preview feedback'); general.rows = 2;
  general.addEventListener('input', () => { if (draft) draft.note = general.value; updateButtons(); });
  const actions = make('div', 'pm-actions');
  const clear = button('Clear feedback', () => {
    if (busy) return;
    generation++; pending = null; draft = null; begin();
  });
  const add = button('Add feedback to chat', stageFeedback, 'pm-add');
  const hint = make('span', 'pm-draft-hint', 'Added as a draft. You choose when to send.');
  actions.append(clear, hint, add); notes.append(meta, status, list, general);
  pane.append(toolbar, stage, notes, actions); body.after(pane);
  let draft = null, pending = null, native = false, busy = false, tool = 'pin', generation = 0;
  let gesture = null, keyboardPoint = {x: 0.5, y: 0.5};

  function identity() {
    const session = window.DREAM_SESSION, artifact = artifacts.get(artOpen);
    if (!session?.session_id || !session?.workspace || !artifact || artView !== 'preview' || !host.classList.contains('open')) return null;
    return {session_id: session.session_id, workspace: session.workspace, key: artifact.key,
      version: artVerIdx + 1, digest: studioDigest(String(artifact.versions[artVerIdx] || ''))};
  }
  const same = (a, b) => !!a && !!b && ['session_id', 'workspace', 'key', 'version', 'digest'].every(k => a[k] === b[k]);
  const current = () => draft && same(draft.identity, identity());
  function say(text, error = false) { status.textContent = text; status.classList.toggle('error', error); }
  // DREAM-676: on a narrow bar Markup is a row of the More menu, which closes when it is chosen. Focus then goes to
  // the markup pane (its tools are disabled until there is a picture), and back to More when markup ends, instead
  // of being lost with the hidden row.
  const showing = node => !!node && node.getClientRects().length > 0;
  function visible(on) { pane.hidden = !on; host.classList.toggle('pm-active', on); start.setAttribute('aria-pressed', String(on));
    if (on && (start.closest('#artmenu.open') || !showing(start))) { pane.tabIndex = -1; pane.focus({preventScroll: true}); } }
  function close() { generation++; pending = null; busy = false; gesture = null; visible(false);
    (showing(start) ? start : document.getElementById('artmore') || start).focus(); }
  function begin() {
    if (busy) return;
    const id = identity();
    if (!id) return;
    if (draft) {
      visible(true); general.value = draft.note; redraw();
      if (!current()) say('This feedback belongs to another preview or version. Clear feedback to start on the current preview.', true);
      return;
    }
    const artifact = artifacts.get(id.key);
    draft = {identity: id, title: String(artifact.title || 'Preview').slice(0, 300), marks: [], note: '', image: null, source: ''};
    general.value = ''; selectTool('pin'); capture();
  }
  async function capture() {
    if (!draft || busy) return;
    if (!current()) { visible(true); say('The preview changed. Clear feedback to start on its current version.', true); return; }
    const turn = ++generation;
    busy = true; visible(false); start.disabled = true;
    try {
      // A document's pages (DREAM-431) are pictures one under another: the page in view, not always page 1.
      const pics = [...body.querySelectorAll('img')], frame = body.getBoundingClientRect();
      const live = pics.find(i => { const r = i.getBoundingClientRect(); return r.bottom > frame.top + 40 && r.top < frame.bottom; }) || pics[0];
      if (live && new URL(live.currentSrc || live.src, location.href).origin === location.origin) {
        if (!live.complete || !live.naturalWidth) throw Error('The image is still loading. Try Capture preview again.');
        if (live.naturalWidth * live.naturalHeight > 8_000_000) throw Error('The image is too large. Attach a smaller screenshot.');
        const c = document.createElement('canvas'); c.width = live.naturalWidth; c.height = live.naturalHeight;
        c.getContext('2d').drawImage(live, 0, 0);
        await setImage(c.toDataURL('image/png'), 'Preview image', turn);
      } else if (native) {
        pending = {id: crypto.randomUUID(), identity: {...draft.identity}};
        const id = pending.id;
        setTimeout(() => {
          if (pending?.id !== id || generation !== turn) return;
          pending = null; busy = false; visible(true); redraw();
          say('Capture timed out. Try Capture preview again or attach a screenshot.', true);
        }, 12000);
        return;
      } else { visible(true); say('Attach a screenshot to mark up this preview, or write feedback below.'); }
    } catch (error) { if (turn === generation) { visible(true); say(error.message, true); } }
    finally { if (!pending && turn === generation) { busy = false; redraw(); } }
  }
  async function setImage(url, source, turn) {
    const img = new Image();
    img.src = url;
    await img.decode();
    if (turn !== generation || !current()) throw Error('The preview changed during capture. Clear feedback to start again.');
    if (!img.naturalWidth || img.naturalWidth * img.naturalHeight > 8_000_000) throw Error('Use an image smaller than 8 million pixels.');
    draft.image = img; draft.source = source; image.src = url;
    await image.decode();
    if (turn !== generation || !current()) throw Error('The preview changed during capture. Clear feedback to start again.');
    visible(true); fit();
    say(source === 'Imported screenshot' ? 'Imported screenshot. Check that it matches this preview version before adding feedback.' : 'Frozen preview. Click to leave a note, or drag to mark a region.');
  }
  picker.addEventListener('change', async () => {
    const file = picker.files[0]; picker.value = '';
    if (!file || busy || !draft) return;
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type) || file.size > 20 * 1024 * 1024) {
      say('Choose a PNG, JPEG or WebP screenshot under 20 MB.', true); return;
    }
    const turn = ++generation, url = URL.createObjectURL(file); busy = true; updateButtons();
    try { await setImage(url, 'Imported screenshot', turn); }
    catch (error) { if (turn === generation) say(error.message || 'That screenshot could not be opened.', true); }
    finally { URL.revokeObjectURL(url); if (turn === generation) { busy = false; redraw(); } }
  });
  function selectTool(value) { tool = value; tools.forEach((b, id) => b.setAttribute('aria-pressed', String(id === value))); }
  function fit() {
    if (!draft?.image) return;
    const style = getComputedStyle(stage);
    const width = stage.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
    const height = stage.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
    const scale = Math.min(width / draft.image.naturalWidth, height / draft.image.naturalHeight);
    picture.style.width = Math.max(1, draft.image.naturalWidth * scale) + 'px';
    picture.style.height = Math.max(1, draft.image.naturalHeight * scale) + 'px';
    drawMarks();
  }
  new ResizeObserver(fit).observe(stage);
  const clamp = n => Math.max(0, Math.min(1, n));
  function point(e) { const r = svg.getBoundingClientRect(); return {x: clamp((e.clientX - r.x) / r.width), y: clamp((e.clientY - r.y) / r.height)}; }
  function addMark(mark) {
    if (draft.marks.length >= 20) { say('Keep up to 20 marks in one feedback draft.', true); return; }
    draft.marks.push({...mark, note: ''}); redraw(); list.lastElementChild?.querySelector('textarea')?.focus();
  }
  svg.addEventListener('pointerdown', e => {
    if (busy || !draft?.image || e.button !== 0) return;
    e.preventDefault(); const p = point(e); svg.setPointerCapture(e.pointerId);
    gesture = {kind: tool, start: p, end: p, points: [p], pointer: e.pointerId}; drawMarks();
  });
  svg.addEventListener('pointermove', e => {
    if (!gesture || gesture.pointer !== e.pointerId) return;
    gesture.end = point(e);
    if (gesture.kind === 'draw' && gesture.points.length < 500) gesture.points.push(gesture.end);
    drawMarks();
  });
  svg.addEventListener('pointerup', e => {
    if (!gesture || gesture.pointer !== e.pointerId) return;
    const g = gesture; gesture = null; svg.releasePointerCapture(e.pointerId);
    const end = point(e);
    if (g.kind === 'pin') addMark({kind: 'pin', x: end.x, y: end.y});
    else if (g.kind === 'rect' && Math.abs(end.x - g.start.x) > 0.005 && Math.abs(end.y - g.start.y) > 0.005)
      addMark({kind: 'rect', x: Math.min(g.start.x, end.x), y: Math.min(g.start.y, end.y), width: Math.abs(end.x - g.start.x), height: Math.abs(end.y - g.start.y)});
    else if (g.kind === 'draw' && g.points.length > 1) addMark({kind: 'draw', points: g.points});
    else drawMarks();
  });
  const cancelGesture = () => { gesture = null; drawMarks(); };
  svg.addEventListener('pointercancel', cancelGesture);
  svg.addEventListener('lostpointercapture', cancelGesture);
  svg.addEventListener('keydown', e => {
    if (busy || !draft?.image) return;
    const directions = {ArrowLeft: [-0.02, 0], ArrowRight: [0.02, 0], ArrowUp: [0, -0.02], ArrowDown: [0, 0.02]};
    if (directions[e.key]) {
      e.preventDefault(); const [x, y] = directions[e.key];
      keyboardPoint = {x: clamp(keyboardPoint.x + x), y: clamp(keyboardPoint.y + y)}; drawMarks();
    } else if (e.key === 'Enter') { e.preventDefault(); addMark({kind: 'pin', ...keyboardPoint}); }
    else if (e.key === 'Escape') { e.preventDefault(); close(); }
  });
  svg.addEventListener('focus', drawMarks); svg.addEventListener('blur', drawMarks);
  function shape(tag, attrs) { const n = document.createElementNS(NS, tag); Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, String(v))); return n; }
  function markShape(mark, number) {
    const group = shape('g', {'class': 'pm-mark'});
    let p = mark.kind === 'draw' ? mark.points[0] : mark;
    if (mark.kind === 'rect') group.append(shape('rect', {x: mark.x * 1000, y: mark.y * 1000, width: mark.width * 1000, height: mark.height * 1000, rx: 3, 'class': 'pm-region'}));
    if (mark.kind === 'draw') group.append(shape('polyline', {points: mark.points.map(p => `${p.x * 1000},${p.y * 1000}`).join(' '), 'class': 'pm-line'}));
    // Fixed CSS-pixel pins stay circular even when the image is not square.
    const sx = 1000 / Math.max(1, picture.clientWidth), sy = 1000 / Math.max(1, picture.clientHeight);
    const badge = shape('g', {transform: `translate(${p.x * 1000} ${p.y * 1000}) scale(${sx} ${sy})`});
    badge.append(shape('circle', {r: 12}));
    const text = shape('text', {'text-anchor': 'middle', y: 4}); text.textContent = number; badge.append(text); group.append(badge);
    return group;
  }
  function drawMarks() {
    svg.replaceChildren();
    if (!draft) return;
    draft.marks.forEach((m, i) => svg.append(markShape(m, i + 1)));
    if (gesture) {
      const g = gesture;
      const m = g.kind === 'rect' ? {kind: 'rect', x: Math.min(g.start.x, g.end.x), y: Math.min(g.start.y, g.end.y), width: Math.abs(g.end.x - g.start.x), height: Math.abs(g.end.y - g.start.y)}
        : g.kind === 'draw' ? g : {kind: 'pin', ...g.end};
      svg.append(markShape(m, '+'));
    }
    if (document.activeElement === svg) svg.append(shape('path', {d: `M${keyboardPoint.x * 1000 - 9} ${keyboardPoint.y * 1000}h18M${keyboardPoint.x * 1000} ${keyboardPoint.y * 1000 - 9}v18`, 'class': 'pm-cursor'}));
  }
  function updateButtons() {
    start.disabled = busy || !identity();
    add.disabled = busy || !draft || (!draft.note.trim() && !draft.marks.length);
    undo.disabled = busy || !draft?.marks.length; clear.disabled = busy;
    tools.forEach(b => b.disabled = busy || !draft?.image);
    retry.hidden = !native; retry.disabled = busy;
    importButton.disabled = busy; general.disabled = busy;
  }
  function redraw() {
    if (!draft) { updateButtons(); return; }
    picture.hidden = !draft.image; empty.hidden = !!draft.image;
    meta.textContent = `${draft.title} · v${draft.identity.version}${draft.source ? ' · ' + draft.source : ''}`;
    list.replaceChildren();
    draft.marks.forEach((mark, i) => {
      const row = make('div', 'pm-note-row'), badge = make('span', 'pm-note-number', i + 1);
      const text = make('textarea'); text.rows = 1; text.maxLength = 2000; text.value = mark.note;
      text.placeholder = 'Describe this change'; text.setAttribute('aria-label', `Note ${i + 1}`); text.disabled = busy;
      text.addEventListener('input', () => { mark.note = text.value; });
      const remove = button('×', () => { draft.marks.splice(i, 1); redraw(); });
      remove.setAttribute('aria-label', `Remove note ${i + 1}`); remove.disabled = busy;
      row.append(badge, text, remove); list.append(row);
    });
    fit(); drawMarks(); updateButtons();
  }
  function feedbackText() {
    const d = draft;
    const lines = [`Preview feedback: ${d.title}`, `Artifact: ${d.identity.key}`, `Version: ${d.identity.version}; content digest: ${d.identity.digest}`,
      d.image ? `${d.source}; image size ${d.image.naturalWidth} × ${d.image.naturalHeight}. Mark numbers match the attached image.` : 'Text feedback only; no screenshot attached.',
      'Coordinates below are normalized to the attached image: 0 is left/top, 1 is right/bottom.'];
    if (d.note.trim()) lines.push('', d.note.trim());
    d.marks.forEach((mark, i) => {
      const {note, ...anchor} = mark;
      lines.push('', `${i + 1}. ${note.trim() || 'Review the marked area.'}`, JSON.stringify(anchor, (key, value) => typeof value === 'number' ? Math.round(value * 10000) / 10000 : value));
    });
    return lines.join('\n');
  }
  function feedbackBlob() {
    const d = draft, canvas = document.createElement('canvas');
    canvas.width = d.image.naturalWidth; canvas.height = d.image.naturalHeight;
    const c = canvas.getContext('2d'); c.drawImage(d.image, 0, 0);
    const scale = Math.max(1, canvas.width / 1000), size = 13 * scale;
    c.lineWidth = 2.5 * scale; c.strokeStyle = '#f35caa'; c.lineJoin = 'round'; c.lineCap = 'round';
    d.marks.forEach((m, i) => {
      const p = m.kind === 'draw' ? m.points[0] : m;
      if (m.kind === 'rect') c.strokeRect(m.x * canvas.width, m.y * canvas.height, m.width * canvas.width, m.height * canvas.height);
      if (m.kind === 'draw') { c.beginPath(); m.points.forEach((p, n) => c[n ? 'lineTo' : 'moveTo'](p.x * canvas.width, p.y * canvas.height)); c.stroke(); }
      c.beginPath(); c.arc(p.x * canvas.width, p.y * canvas.height, size, 0, Math.PI * 2);
      c.fillStyle = '#f35caa'; c.fill(); c.strokeStyle = '#ffffff'; c.stroke(); c.strokeStyle = '#f35caa';
      c.fillStyle = '#141017'; c.font = `bold ${13 * scale}px sans-serif`; c.textAlign = 'center'; c.textBaseline = 'middle';
      c.fillText(String(i + 1), p.x * canvas.width, p.y * canvas.height);
    });
    return new Promise((resolve, reject) => canvas.toBlob(blob => blob ? resolve(blob) : reject(Error('Could not prepare the marked screenshot.')), 'image/png'));
  }
  const chatUnavailable = () => sending || window.DREAM_PROJECT_SWITCHING || input.readOnly || document.querySelector('footer').inert;
  function combinedFeedback(text) {
    const combined = input.value.trim() ? input.value + '\n\n' + text : text;
    // Match the steering character ceiling (core/steering.py). Queue accepts
    // more, but feedback must remain usable through either chat delivery mode.
    if (Array.from(combined).length > 64000)
      throw Error('Chat draft and preview feedback exceed 64,000 characters. Shorten the draft or remove some marks; your feedback is kept.');
    return combined;
  }
  async function stageFeedback() {
    if (!draft || busy) return;
    if (!current()) { say('The preview or conversation changed. Your feedback is kept; reopen its original version or clear it to start again.', true); return; }
    if (chatUnavailable()) { say('Wait until the chat draft is available. Your feedback is kept.', true); return; }
    const turn = ++generation; busy = true; redraw(); say('Preparing feedback…');
    try {
      const text = feedbackText(); let uploaded = null;
      combinedFeedback(text);
      if (draft.image) {
        if (draftAttachments.ids().length >= 8) throw Error('The chat already has 8 attachments. Remove one before adding feedback.');
        const blob = await feedbackBlob();
        if (turn !== generation || !current()) throw Error('The preview changed. Your feedback has not been added.');
        const response = await fetch('/api/upload?name=preview-feedback-v' + draft.identity.version + '.png', {
          method: 'POST', headers: {'Content-Type': 'application/octet-stream', 'X-Dream-Token': TOKEN}, body: blob});
        uploaded = await response.json();
        if (!response.ok) throw Error(uploaded.error || 'The screenshot could not be attached. Try again.');
      }
      if (turn !== generation || !current()) throw Error('The preview changed. Your feedback has not been added.');
      // Sending or switching can begin while the screenshot is uploading.
      // Keep the feedback draft rather than adopting into an in-flight chat.
      if (chatUnavailable()) throw Error('Wait until the chat draft is available. Your feedback is kept.');
      const combined = combinedFeedback(text);
      if (uploaded && draftAttachments.ids().length >= 8)
        throw Error('The chat already has 8 attachments. Remove one before adding feedback.');
      if (uploaded) draftAttachments.adopt([{...uploaded, workspace: draft.identity.workspace, session_id: draft.identity.session_id}]);
      input.value = combined;
      input.dispatchEvent(new Event('input', {bubbles: true}));
      companion?.compose(); grow(); draftAttachments.save();
      draft = null; close(); input.focus();
    } catch (error) { if (turn === generation) say(error.message || 'Feedback could not be added. Your notes are kept.', true); }
    finally { if (turn === generation) { busy = false; redraw(); } }
  }
  window.DreamPreviewMarkup = Object.freeze({
    nativeReady() { native = true; retry.hidden = false; },
    captureRequest() { return pending && current() && pane.hidden ? pending : null; },
    async captureResult(result) {
      if (!pending || result?.id !== pending.id || !same(result.identity, pending.identity)) return;
      const turn = generation; pending = null;
      try {
        if (!current()) throw Error('The preview changed during capture. Your notes are kept.');
        const r = body.getBoundingClientRect(), rect = result.rect, viewport = result.viewport;
        if (!rect || !viewport || Math.abs(innerWidth - viewport.width) > 1 || Math.abs(innerHeight - viewport.height) > 1
          || ['x', 'y', 'width', 'height'].some(k => Math.abs(r[k] - rect[k]) > 1)) throw Error('The preview moved during capture. Try again.');
        if (result.error) throw Error(result.error);
        if (typeof result.image !== 'string' || !result.image.startsWith('data:image/png;base64,') || result.image.length > 28_000_000) throw Error('Dream returned an invalid preview image. Try again.');
        await setImage(result.image, 'Captured preview', turn);
      } catch (error) { if (turn === generation) { visible(true); say(error.message, true); } }
      finally { if (turn === generation) { busy = false; redraw(); } }
    }
  });
  const changed = () => { updateButtons(); if (draft && !pane.hidden && !current()) say('The preview changed. Your feedback still belongs to the version shown above.', true); };
  new MutationObserver(changed).observe(body, {childList: true, attributes: true, attributeFilter: ['class']});
  new MutationObserver(changed).observe(host, {attributes: true, attributeFilter: ['class']});
  window.addEventListener('dream:artifact', changed);
  window.addEventListener('dream:session', changed);
  window.addEventListener('dream:project-reset', () => { generation++; pending = null; draft = null; busy = false; visible(false); });
  document.getElementById('artclose').addEventListener('click', () => { generation++; pending = null; busy = false; visible(false); });
  updateButtons();
})();
