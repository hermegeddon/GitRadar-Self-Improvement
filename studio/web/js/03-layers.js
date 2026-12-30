/* Layers: modal (one at a time), popover, peek, toasts, palette, shortcuts, tour, notifications, confirm,
   compare, pickers, new idea, which-matters-more. Each layer: one dismissal (Esc), focus returns to its opener. */
const LAYER = {modal: null, popover: null, opener: null, popOpener: null};

function openModal(html, opts = {}) {
  closeModal(true);
  LAYER.opener = document.activeElement;
  const root = $('#layer-root');
  root.innerHTML = `<div class="scrim ${opts.center ? 'center' : ''}" data-scrim="1"><div class="${opts.cls || 'dialog'}" role="dialog" aria-modal="true" aria-label="${attr(opts.label || '')}">${html}</div></div>`;
  const scrim = root.firstElementChild;
  scrim.addEventListener('mousedown', e => { if (e.target === scrim) closeModal(); });
  LAYER.modal = {el: scrim.firstElementChild, onClose: opts.onClose, onKey: opts.onKey, name: opts.name};
  const f = scrim.querySelector('[autofocus]') || scrim.querySelector('input,textarea,select,button.primary,button');
  if (f) { f.focus(); setTimeout(() => { if (document.activeElement !== f && scrim.contains(f)) f.focus(); }, 0); }
  return scrim.firstElementChild;
}
function closeModal(silent) {
  if (!LAYER.modal) return false;
  const m = LAYER.modal; LAYER.modal = null; $('#layer-root').innerHTML = '';
  if (m.onClose) m.onClose();
  if (!silent && LAYER.opener && document.contains(LAYER.opener)) LAYER.opener.focus();
  return true;
}
function closeTopLayer() {
  if (tipFor) { const b = tipFor; hideTip(); if (document.contains(b)) b.focus(); return true; }
  if (LAYER.modal) { closeModal(); return true; }
  if (LAYER.popover) { closePopover(); return true; }
  if (!$('#peek').hidden) { hidePeek(); return true; }
  if (AGENT.open && document.activeElement && $('#agent').contains(document.activeElement)) { toggleAgent(false); return true; }
  return false;
}
ACT.close = () => closeModal();

/* ---- popover anchored to its trigger ---- */
function openPopover(trigger, html, label) {
  closePopover(); LAYER.popOpener = trigger;
  const el = document.createElement('div'); el.className = 'popover'; el.setAttribute('role', 'dialog'); el.setAttribute('aria-label', label);
  el.innerHTML = html; document.body.appendChild(el);
  const r = trigger.getBoundingClientRect(); const w = el.offsetWidth;
  el.style.top = (r.bottom + 6) + 'px'; el.style.left = Math.max(8, Math.min(innerWidth - w - 8, r.right - w)) + 'px';
  LAYER.popover = el;
  setTimeout(() => document.addEventListener('mousedown', popOutside, true), 0);
  const f = el.querySelector('button,a'); if (f) f.focus();
}
function popOutside(e) { if (LAYER.popover && !LAYER.popover.contains(e.target) && !(LAYER.popOpener && LAYER.popOpener.contains(e.target))) closePopover(); }
function closePopover() {
  if (!LAYER.popover) return; LAYER.popover.remove(); LAYER.popover = null;
  document.removeEventListener('mousedown', popOutside, true);
  if (LAYER.popOpener && document.contains(LAYER.popOpener)) LAYER.popOpener.focus();
}

/* ---- toasts with undo (5 s), chrome only ---- */
function toast(text, undo) {
  const box = $('#toasts'); const el = document.createElement('div'); el.className = 'toast'; el.setAttribute('role', 'status');
  el.innerHTML = `<span>${esc(text)}</span>${undo ? '<button class="btn sm" type="button">Undo</button>' : ''}<button class="btn ghost icon sm" type="button" aria-label="Dismiss">${icon('x')}</button>`;
  const kill = () => el.remove();
  if (undo) el.querySelector('.btn:not(.ghost)').addEventListener('click', () => { kill(); undo(); });
  el.querySelector('.btn.ghost').addEventListener('click', kill);
  box.appendChild(el); while (box.children.length > 3) box.firstChild.remove();
  setTimeout(kill, 5000);
}

/* ---- repo hover preview ---- */
let peekTimer = null, peekFor = null;
function peekHtml(name) {
  const r = name.includes('::') ? subjectRecord(name) : compareRecord(name); if (!r) return '';
  const note = !r.noRepo && marksOf(r.full_name).note;
  return `<h3>${esc(r.full_name)}</h3><div class="d">${esc(r.description || 'No description.')}</div>
    <dl class="facts small"><dt>Stars</dt><dd>${n(r.stars)}</dd><dt>Language</dt><dd>${esc(r.language || 'unknown')}</dd>
    <dt>Kind</dt><dd>${esc(classWord(r.classification))}</dd><dt>Your marks</dt><dd>${esc(r.noRepo ? EMPTY : markWords(r.full_name))}</dd>${note ? `<dt>Your note</dt><dd class="note-text">${esc(note)}</dd>` : ''}
    ${!r.noRepo && deferralOf(r.full_name) ? `<dt>Deferral</dt><dd>${deferralDetails(r.full_name)}</dd>` : ''}
    <dt>In your library</dt><dd>${mainSlug(r) ? 'Yes' : 'Not yet'}</dd></dl>
    <p class="small ink2" style="margin:8px 0 0">Why it was picked: ${esc(pickedBecause(r))}</p>`;
}
function showPeek(anchor, name) {
  const p = $('#peek'); p.innerHTML = peekHtml(name); p.hidden = false; peekFor = anchor;
  const r = anchor.getBoundingClientRect(); const h = p.offsetHeight, w = p.offsetWidth;
  let top = r.bottom + 6; if (top + h > innerHeight - 8) top = Math.max(8, r.top - h - 6);
  p.style.top = top + 'px'; p.style.left = Math.max(8, Math.min(innerWidth - w - 8, r.left)) + 'px';
}
function hidePeek() { const p = $('#peek'); if (p) p.hidden = true; peekFor = null; clearTimeout(peekTimer); }
document.addEventListener('mouseover', e => {
  const a = e.target.closest('[data-peek]');
  if (!a) { if (peekFor && !e.target.closest('#peek')) { clearTimeout(peekTimer); peekTimer = setTimeout(hidePeek, 150); } return; }
  if (a === peekFor) { clearTimeout(peekTimer); return; }
  clearTimeout(peekTimer); peekTimer = setTimeout(() => showPeek(a, a.dataset.peek), 400);
});

/* ---- confirm dialog ---- */
function confirmDialog({title, body, ok, danger, onOk}) {
  openModal(`<div class="dialog-head"><h2>${esc(title)}</h2></div><div class="dialog-body">${body}</div>
    <div class="dialog-foot"><button class="btn" data-act="close">Cancel</button><button class="btn ${danger ? 'danger solid' : 'primary'}" data-act="confirm-ok">${esc(ok)}</button></div>`, {label: title, center: true, name: 'confirm'});
  ACT['confirm-ok'] = () => { closeModal(); onOk(); };
}

/* ---- keyboard shortcuts sheet: generated from BINDINGS ---- */
function openShortcuts() {
  const scopes = [...new Set(BINDINGS.map(b => b.scope))];
  openModal(`<div class="dialog-head"><h2>Keyboard shortcuts</h2><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="dialog-body"><div class="kbd-grid">${scopes.map(s => `<h3>${esc(s)}</h3>${BINDINGS.filter(b => b.scope === s).map(b => `<div class="krow"><span>${esc(b.label)}</span><span class="keys">${b.keys.map(k => k.startsWith('then') ? `<span class="muted small">${esc(k)}</span>` : `<kbd>${esc(k)}</kbd>`).join('')}</span></div>`).join('')}`).join('')}</div>
    <p class="muted small">Single-letter keys are switched off while you are typing in a box.</p></div>`, {cls: 'dialog wide', label: 'Keyboard shortcuts', name: 'shortcuts'});
}
ACT.shortcuts = () => openShortcuts();

/* ---- welcome tour: one sentence per place, skippable ---- */
function openTour(step = 0) {
  const loop = [
    ['finds', "Every morning GitRadar finds repos on GitHub that match your interests: these are today's finds."],
    ['useful', 'You give each find a Verdict, Useful or Not for me, and can add Want to try, Tried or Already known. One click or one key each.'],
    ['interests', 'Check Activity for qualifying marks and training readiness.'],
    ['ideas', 'You keep your own product ideas in Ideas, in your order of importance.'],
    ['run', 'An idea check searches for repos that already do your idea, parts to build it from and people asking for it.'],
    ['activity', `The weekly score says how well that search works: in a test of ${D.score.outOf} ideas with known answers, it found ${D.score.latest}; the target is ${D.score.pass_}.`],
  ];
  const steps = [
    {title: 'How GitRadar works', body: `<p class="ink2" style="margin-top:0">Six steps, in the order they happen.</p>
      <ol class="loop">${loop.map(([ic, t]) => `<li>${icon(ic)}<span>${esc(t)}</span></li>`).join('')}</ol>`},
    {title: 'Where things are', body: `<p class="ink2" style="margin-top:0">Each place in the sidebar does one job.</p>
      <div class="tour-list">${PLACES.map(p => `<span class="nm">${icon(p.icon)}${p.label}</span><span class="ink2">${esc(p.job)}</span>`).join('')}</div>`},
    {title: 'At the top of every page', body: `<div class="tour-list">
      <span class="nm">${icon('search')}Search box</span><span class="ink2">Type anything and press Enter to search repos, ideas and notes.</span>
      <span class="nm">${icon('command')}Ctrl K</span><span class="ink2">Opens the command palette: go anywhere or do anything by typing its name.</span>
      <span class="nm">${icon('run')}Run idea check</span><span class="ink2">Describe an idea and GitRadar looks for repos that already do it.</span>
      <span class="nm">${icon('bell')}Notifications</span><span class="ink2">Runs, refreshes, finished checks and the weekly score.</span>
      <span class="nm">${icon('agent')}Ask agent</span><span class="ink2">Opens your Hermes agent on the right. It knows what you are looking at.</span>
      <span class="nm">${icon('info')}The (i) buttons</span><span class="ink2">Explain a word where you meet it: idea check, marks, weekly score, rank and so on.</span>
      <span class="nm">${icon('keyboard')}Shortcuts</span><span class="ink2">Press ? at any time to see every keyboard shortcut.</span></div>`},
  ];
  const s = steps[step];
  openModal(`<div class="dialog-head"><h2>${esc(s.title)}</h2><span class="muted small">Step ${step + 1} of ${steps.length}</span></div>
    <div class="dialog-body">${s.body}</div>
    <div class="dialog-foot"><button class="btn ghost" data-act="tour-skip">Skip tour</button><span class="grow"></span>
      ${step > 0 ? '<button class="btn" data-act="tour-prev">Previous</button>' : ''}
      ${step < steps.length - 1 ? '<button class="btn primary" data-act="tour-next" autofocus>Next</button>' : '<button class="btn primary" data-act="tour-done" autofocus>Start with Today\'s finds</button>'}</div>`,
  {cls: 'dialog mid', label: 'Welcome tour', center: true, name: 'tour', onClose: () => { S.tourDone = true; save(); }});
  ACT['tour-next'] = () => openTour(step + 1); ACT['tour-prev'] = () => openTour(step - 1);
}
ACT.tour = () => openTour(0);
ACT['tour-skip'] = () => { S.tourDone = true; save(); closeModal(); };
ACT['tour-done'] = () => { S.tourDone = true; save(); closeModal(true); go('#/today'); };

/* ---- notifications ---- */
ACT.notifs = el => {
  if (LAYER.popover) { closePopover(); return; }
  const list = notifications();
  openPopover(el, `<div class="dialog-head"><h2>Notifications</h2><button class="btn ghost sm" data-act="notifs-read">Mark all read</button></div>
    <div class="dialog-body">${list.map(x => `<div class="notif ${S.notifRead[x.id] ? '' : 'unread'}" data-act="notif-open" data-id="${x.id}" data-to="${x.href}" role="button" tabindex="0">
      ${icon(x.icon)}<div class="main"><div class="t">${esc(x.t)}</div><div class="ink2 small">${esc(x.d)}</div><div class="when">${esc(x.when)}</div></div></div>`).join('')}</div>`, 'Notifications');
};
ACT['notif-open'] = el => { S.notifRead[el.dataset.id] = true; save(); closePopover(); go(el.dataset.to); render(); };
ACT['notifs-read'] = () => { notifications().forEach(x => { S.notifRead[x.id] = true; }); save(); closePopover(); render(); };

/* ---- command palette ---- */
function paletteItems(q) {
  const items = [];
  PLACES.forEach(p => items.push({grp: 'Go to', label: p.label, icon: p.icon, run: () => go('#/' + p.id), keys: ['G', Object.keys(PLACE_KEYS).find(k => PLACE_KEYS[k] === p.id).toUpperCase()]}));
  [['Run an idea check', 'run', openCheck, ['Ctrl', 'I']], ['New idea', 'plus', openNewIdea, ['N']], ['Ask agent', 'agent', () => toggleAgent(true), ['Ctrl', 'J']],
    ['Which idea matters more?', 'sort', () => openPairwise(), ['R']], ['Keyboard shortcuts', 'keyboard', openShortcuts, ['?']], ['Welcome tour', 'info', () => openTour(0), []],
    ['Switch to light theme', 'sun', () => setTheme('light'), []], ['Switch to dark theme', 'moon', () => setTheme('dark'), []],
    ['Effects: automatic', 'activity', () => setEffects('auto'), []], ['Effects: lite', 'off', () => setEffects('lite'), []], ['Effects: full', 'star', () => setEffects('full'), []],
    ['Review possible duplicates', 'merge', () => go('#/library?dups=1'), []], ["See last week's score", 'activity', () => go('#/activity/scores'), []]]
    .forEach(([label, ic, run, keys]) => items.push({grp: 'Actions', label, icon: ic, run, keys}));
  ideasOrdered().forEach(i => items.push({grp: 'Ideas', label: i.title, d: i.pitch, icon: 'ideas', run: () => go('#/ideas/' + i.id)}));
  const ql = q.toLowerCase();
  if (ql.length > 1) {
    let k = 0;
    for (const r of REPOS.values()) {
      if ((r.full_name + ' ' + (r.description || '')).toLowerCase().includes(ql)) { items.push({grp: 'Repos', label: r.full_name, d: r.description, icon: 'library', run: () => go(repoHref(r.full_name))}); if (++k >= 8) break; }
    }
    items.push({grp: 'Search', label: `Search everything for "${q}"`, icon: 'search', run: () => go('#/search?q=' + encodeURIComponent(q))});
  }
  return ql ? items.filter(i => i.grp === 'Search' || i.grp === 'Repos' || (i.label + ' ' + (i.d || '')).toLowerCase().includes(ql)) : items.filter(i => i.grp !== 'Ideas' || ideasOrdered().indexOf(idea(i.label)) < 5);
}
function openPalette() {
  if (LAYER.modal && LAYER.modal.name === 'palette') { closeModal(); return; }
  let q = '', sel = 0, items = paletteItems('');
  const el = openModal(`<div class="pin">${icon('search')}<input id="pal-in" placeholder="Type a place, an action, an idea or a repo" aria-label="Type a place, action, idea or repo" autocomplete="off" autofocus></div><div class="plist" role="listbox" id="pal-list"></div>
    <div class="pfoot"><span><kbd>Enter</kbd> to run</span><span><kbd>Esc</kbd> to close</span></div>`, {cls: 'palette', label: 'Command palette', name: 'palette'});
  const list = $('#pal-list', el), input = $('#pal-in', el);
  const draw = () => {
    let grp = ''; list.innerHTML = items.map((it, i) => `${it.grp !== grp ? `<div class="grp">${esc(grp = it.grp)}</div>` : ''}<div class="pitem" role="option" id="pal-${i}" aria-selected="${i === sel}" data-i="${i}">${icon(it.icon)}<span>${esc(it.label)}</span><span class="d">${esc(it.d || '')}</span>${(it.keys || []).map(k => `<kbd>${esc(k)}</kbd>`).join('')}</div>`).join('') || '<div class="grp">Nothing yet for that. Press Enter to search everything.</div>';
    const s = $('#pal-' + sel, list); if (s) s.scrollIntoView({block: 'nearest'});
  };
  draw();
  input.addEventListener('input', () => { q = input.value; items = paletteItems(q); sel = 0; draw(); });
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); sel = Math.min(items.length - 1, sel + 1); draw(); }
    if (e.key === 'ArrowUp') { e.preventDefault(); sel = Math.max(0, sel - 1); draw(); }
    if (e.key === 'Enter') { e.preventDefault(); const it = items[sel]; closeModal(true); if (it) it.run(); else if (q) go('#/search?q=' + encodeURIComponent(q)); }
  });
  list.addEventListener('click', e => { const p = e.target.closest('.pitem'); if (!p) return; const it = items[+p.dataset.i]; closeModal(true); it.run(); });
  list.addEventListener('mousemove', e => { const p = e.target.closest('.pitem'); if (p && +p.dataset.i !== sel) { sel = +p.dataset.i; $$('.pitem', list).forEach(x => x.setAttribute('aria-selected', x === p)); } });
}
ACT.palette = () => openPalette();
function setTheme(t) { S.settings.theme = t; save(); render(); }
function setEffects(mode) { if (!EFFECTS_MODES.includes(mode)) return; S.settings.effects = mode; save(); render(); }

/* ---- compare 2 to 4 repos ---- */
function routeButtons(id, canDefer) {
  const name = attr(id);
  return `${canDefer ? `<button class="btn" data-act="defer-repo" data-name="${name}">Defer / Watch</button>` : ''}
    <button class="btn" data-act="route-repo" data-name="${attr(id.split('::')[0])}">Route action...</button>`;
}
function deferralDetails(name) {
  const d = deferralOf(name);
  return d ? `<p class="note-text">${deferralChip(name)} ${esc(d.reason)}</p>` : '';
}
function deferDate(days) {
  const date = new Date((D.now || D.today) + 'T00:00:00Z');
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}
function openDeferDialog(name) {
  const d = marksOf(name).deferral;
  const until = d ? d.until || '' : deferDate(30);
  const trigger = d?.on_activity || (d ? 'none' : 'any_push');
  const triggers = {any_push: 'Any push', substantive_update: 'Substantive update', none: 'Date only'};
  openModal(`<div class="dialog-head"><h2>Defer / Watch</h2></div>
    <form class="dialog-body" id="defer-form" data-submit="defer-save" data-name="${attr(name)}">
      <strong>${esc(name)}</strong><p class="ink2">Return to review on the first matching date or activity.</p>
      <div class="defer-presets">${[14, 30, 60, 90].map(days => `<button type="button" class="btn sm" data-act="defer-days" data-days="${days}">${days}d</button>`).join('')}
        <button type="button" class="btn sm" data-act="defer-days" data-days="0">Activity only</button></div>
      <label class="field">Custom date<input class="input" type="date" id="defer-until" value="${attr(until)}"></label>
      <label class="field">Wake on activity<select class="input" id="defer-activity">${Object.entries(triggers).map(([key, label]) =>
        `<option value="${key}" ${trigger === key ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
      <label class="field">Reason (optional)<textarea class="input" id="defer-reason" maxlength="500">${esc(d?.reason)}</textarea></label>
    </form><div class="dialog-foot">${d ? `<button class="btn" data-act="defer-clear" data-name="${attr(name)}">Clear deferral</button>` : ''}
      <button class="btn" data-act="close">Cancel</button><button class="btn primary" type="submit" form="defer-form">Save deferral</button></div>`,
    {label: 'Defer / Watch', center: true});
}
ACT['defer-repo'] = el => openDeferDialog(el.dataset.name);
ACT['defer-days'] = el => {
  const days = Number(el.dataset.days);
  $('#defer-until').value = days ? deferDate(days) : '';
  if (!days && $('#defer-activity').value === 'none') $('#defer-activity').value = 'any_push';
};
ACT['defer-clear'] = el => {
  const name = el.dataset.name;
  closeModal();
  changeMarks([name], 'deferral', null, 'Cleared deferral on ' + name);
};
SUB['defer-save'] = form => {
  const name = form.dataset.name;
  const row = name.includes('::') ? subjectRecord(name) : compareRecord(name) || deferredSignalRow(name);
  const until = $('#defer-until').value || null, on_activity = $('#defer-activity').value;
  if (!until && on_activity === 'none') return toast('Choose a date or an activity trigger', null);
  const reason = normalizeNote($('#defer-reason').value);
  const watch = {until, on_activity, reason, baseline_pushed_at: row?.signal_pushed_at || row?.pushed || null,
    baseline_activity_changed_at: row?.activity_changed_at || null};
  closeModal();
  changeMarks([name], 'deferral', watch, 'Deferred ' + name);
};

const ROUTE_LABELS = {adoption_spike: 'Adoption spike', compare_against_existing: 'Compare against existing',
  send_to_review_queue: 'Queue for deep review'};
ACT['route-repo'] = el => openRouteDialog(el.dataset.name);
function openRouteDialog(targetId, initialPeers = []) {
  const r = compareRecord(targetId) || stubCompareRecord(targetId);
  const choices = new Map();
  for (const id of [...initialPeers, ...livePages().map(p => p.repo || p.slug), ...REPOS.keys()]) {
    const key = canonicalCompareKey(id);
    if (!choices.has(key)) choices.set(key, id);
  }
  choices.delete(canonicalCompareKey(targetId));
  const selected = new Set(initialPeers.map(canonicalCompareKey));
  const intent = selected.size ? 'compare_against_existing' : 'adoption_spike';
  openModal(`<div class="dialog-head"><h2>Route action</h2></div>
    <form class="dialog-body" data-submit="route-save" id="route-form" data-name="${attr(targetId)}">
      <strong>${esc(r.full_name)}</strong>
      <label class="field">Action<select class="input" id="route-intent" data-change="route-intent">
        ${Object.entries(ROUTE_LABELS).map(([id, label]) => `<option value="${id}" ${id === intent ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
      <div id="route-spike" ${selected.size ? 'hidden' : ''}><label class="field">Add to idea (optional)<select class="input" id="route-idea">
        <option value="">No idea</option>${ideasOrdered().map(i => `<option value="${attr(i.id)}">${esc(i.title)}</option>`).join('')}</select></label></div>
      <div id="route-compare" ${selected.size ? '' : 'hidden'}><label class="field">Compare with up to three items
        <select class="input" id="route-peers" multiple size="6">${[...choices].map(([key, id]) =>
          `<option value="${attr(id)}" ${selected.has(key) ? 'selected' : ''}>${esc(compareRecord(id)?.full_name || id)}</option>`).join('')}</select></label></div>
      <label class="field">Note or next step (optional)<textarea class="input" id="route-note" maxlength="1000"></textarea></label>
      <label class="actions"><input id="route-agent" type="checkbox" ${D.agent?.ready ? '' : 'disabled'}> File task with agent</label>
      <p class="muted small">Your note stays in Studio.</p></form>
    <div class="dialog-foot"><button class="btn" data-act="close">Cancel</button>
      <button class="btn primary" type="submit" form="route-form">Save action</button></div>`, {label: 'Route action', center: true});
}
CHG['route-intent'] = el => {
  $('#route-spike').hidden = el.value !== 'adoption_spike';
  $('#route-compare').hidden = el.value !== 'compare_against_existing';
};
function addSpike(r, action) {
  if (!r.noRepo) setMark(r.full_name, 'want', {on: true});
  const i = idea(action.idea_id);
  if (!i) return;
  const st = ideaState(i.id);
  st.added ||= [];
  const key = recordEvidenceKey(r);
  if (!st.added.some(a => evidenceKey(a) === key)) {
    st.added.push({id: 'add-' + uid(), rel: 'build', name: r.full_name, kind: 'repo', stars: r.stars,
      ...(r.noRepo ? {page: r.libSlugs[0]} : {}),
      why: r.description || '', source: 'Added by you from an adoption spike', link: action.url});
  }
  const text = action.note || 'Try ' + r.full_name;
  if (!ideaTasks(i).some(task => task.text === text)) st.tasks.push({id: uid(), text, done: false});
  save();
}
SUB['route-save'] = async form => {
  const target = form.dataset.name, intent = $('#route-intent').value;
  const r = compareRecord(target) || stubCompareRecord(target);
  const peers = intent === 'compare_against_existing' ? [...$('#route-peers').selectedOptions].map(o => o.value) : [];
  if (intent === 'compare_against_existing' && (!peers.length || peers.length > 3)) return toast('Choose one to three peers', null);
  const url = r.url || (r.noRepo ? null : 'https://github.com/' + r.full_name);
  const body = {intent, target, peers, url: /^https?:\/\//.test(url) ? url : null,
    idea_id: intent === 'adoption_spike' ? $('#route-idea').value || null : null,
    note: $('#route-note').value, file_with_agent: $('#route-agent').checked, pinned_sha: r.head_sha || null};
  const submit = $('[form="route-form"]');
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    const result = await api('POST', '/api/actions', body);
    D.actions = result.actions;
    if (form.isConnected) closeModal();
    if (intent === 'adoption_spike') addSpike(r, result.action);
    render();
    if (peers.length) openCompare([target, ...peers], null, {allowStubs: true});
    toast('Action saved in Activity', null);
  } catch (e) { submit.disabled = false; toast(e.message, null); }
};

const PROVENANCE_META = {
  upstream_fact: ['upstream', 'Upstream fact'], llm_derived: ['llm', 'LLM derived'], human_curated: ['human', 'Human curated']
};
function provBadge(kind) {
  const [style, label] = PROVENANCE_META[kind];
  return `<span class="prov-chip prov-${style}" data-provenance="${kind}">${label}</span>`;
}
function comparisonRows(rs) {
  const fact = 'upstream_fact', model = 'llm_derived', human = 'human_curated';
  const prose = r => !r.summary_source ? human : r.summary_source === 'metadata' ? fact : model;
  const description = r => {
    if (!r.description || r.unresolved) return null;
    return r.descriptionFromPage || r.noRepo ? prose(r) : fact;
  };
  const why = r => {
    if (r.unresolved) return null;
    if (r.libraryWhy) return prose(r);
    if (r.why) return r.why_enriched || r.judge_model ? model : fact;
    return interestHits(repoText(r)).length ? fact : null;
  };
  const summary = r => [r.has_research ? 'Pinned Research appendix' : '', r.hook, r.doubt, r.saturated ? 'Saturated' : '', r.execution_doubt ? 'Execution doubt' : '']
    .filter(Boolean).join(' · ');
  const credibility = r => [
    r.caution_flags == null ? 'Cautions unknown' : r.caution_flags.join(', ') || 'No cautions',
    r.is_archived ? 'Archived' : '', r.star_farm_penalty ? 'Star farm penalty ' + r.star_farm_penalty : '',
    r.test_count != null ? plural(r.test_count, 'test') : '', r.commit_count != null ? plural(r.commit_count, 'commit') : ''
  ].filter(Boolean).join(' · ');
  const rows = [
    ['What it is', r => r.description || 'No description', description],
    ['Vitality', r => vitality(r) + (r.vitality_stale ? ' (stale)' : '')],
    ['Readiness & relevance', r => `Readiness ${r.readiness_score ?? 'unknown'} · Relevance ${r.relevance_score ?? 'unknown'}`],
    ['Platform fit', r => r.platform_fit], ['Buy-in', r => r.buy_in],
    ['Credibility & cautions', credibility],
    ['Lineage', r => [r.lineage_kind, r.canonical_display_name || r.canonical_repo || r.parent_repo].filter(Boolean).join(' · ')],
    ['Stars', r => n(r.stars)], ['Forks', r => n(r.forks ?? r.fork_count)],
    ['Language', r => r.language], ['Created', r => fdate(r.created)],
    ['Last push', r => fdate(r.signal_pushed_at || r.pushed)], ['Open issues', r => n(r.issues)],
    ['Licence', r => r.license_spdx || r.license || (r.has_license === 0 ? 'None detected' : 'unknown')],
    ['Kind', r => classWord(r.classification)], ['Why it matters', r => r.libraryWhy || pickedBecause(r), why],
    ['LLM trade-off notes', summary, model],
    ['Local install', r => [r.install_status, r.install_source].filter(Boolean).join(' · ')],
    ['Your marks', r => {
      if (r.noRepo) return EMPTY;
      const watch = deferralOf(r.full_name);
      return markWords(r.full_name) + (watch ? ' · ' + deferralLabel(watch) : '');
    }, human],
    ['Library status & tags', r => {
      if (r.unresolved) return 'unknown';
      const p = PAGES.get(mainSlug(r));
      return p ? [LIB_STATUS_WORD[pageStatus(p)], ...pageTags(p)].join(' · ') : 'Outside library';
    }, human],
    ['Your note', r => r.noRepo ? EMPTY : marksOf(r.full_name).note || EMPTY, human]
  ];
  return rows.map(([label, read, source = fact]) => {
    const kinds = rs.map(r => {
      const rawKind = typeof source === 'function' ? source(r) : source;
      const personal = rawKind === human && !r.noRepo && label.startsWith('Your ');
      return r.unresolved && !personal ? null : rawKind;
    });
    const values = rs.map(r => read(r) || 'unknown');
    const same = values.every((v, i) => v === values[0] && kinds[i] === kinds[0]);
    return `<tr class="${same ? 'same' : ''}"><th>${esc(label)}<div>${[...new Set(kinds.filter(Boolean))].map(provBadge).join('')}</div>
      ${same ? '<div class="small muted">Same for all</div>' : ''}</th>
      ${values.map((v, i) => `<td>${esc(v)}${kinds[i] ? `<div>${provBadge(kinds[i])}</div>` : ''}</td>`).join('')}</tr>`;
  }).join('');
}
function savedTradeoffs(id, names = null) {
  const keys = new Set(names?.map(canonicalCompareKey));
  const saved = names ? D.comparisons.filter(c => new Set(c.repos.map(canonicalCompareKey).filter(k => keys.has(k))).size >= 2)
    : comparisonsFor(id);
  if (!saved.length) return '';
  return `<section class="cmp-section"><h3>Saved trade-offs</h3>${saved.map(c => {
    const title = c.relation === 'supersedes' ? c.subject + ' supersedes ' + c.target
      : c.repos.join(' · ') + ' (' + c.relation.replaceAll('_', ' ') + ')' + (c.winner ? ' · Preferred pick: ' + c.winner : '');
    return `<div class="cmp-saved"><strong>${esc(title)}</strong> ${provBadge('human_curated')}
      <p class="note-text">${esc(c.rationale)}</p>${names ?
        `<button class="btn sm" data-act="cmp-edit" data-id="${attr(c.id)}">Edit</button>
         <button class="btn sm" data-act="cmp-delete" data-id="${attr(c.id)}">Delete</button>` :
        `<button class="btn sm" data-act="cmp-reopen" data-id="${attr(c.id)}">Reopen comparison</button>`}</div>`;
  }).join('')}</section>`;
}
const comparisonDrafts = new Map();
function comparisonDraftKey(names) { return JSON.stringify(names.map(canonicalCompareKey).sort()); }
function comparisonInput(form) {
  const relation = $('#cmp-relation', form).value;
  const fields = {id: form.dataset.id || undefined, relation, rationale: $('#cmp-rationale', form).value};
  if (relation === 'supersedes') Object.assign(fields, {subject: $('#cmp-subject', form).value, target: $('#cmp-target', form).value});
  if (relation === 'competes_with') fields.winner = $('#cmp-winner', form).value || null;
  return fields;
}
function comparisonForm(names, edit = {}) {
  const relation = edit.relation || 'competes_with';
  const options = chosen => names.map(id => `<option value="${attr(id)}" ${chosen && canonicalCompareKey(chosen) === canonicalCompareKey(id) ? 'selected' : ''}>${esc(compareRecord(id)?.full_name || id)}</option>`).join('');
  return `<form class="cmp-section" data-submit="cmp-save" data-id="${attr(edit.id)}">
    <div class="actions"><label class="field">Relation<select class="input" id="cmp-relation" data-change="cmp-relation">
      ${['competes_with', 'supersedes', 'complements'].map(key => `<option value="${key}" ${key === relation ? 'selected' : ''}>${key.replaceAll('_', ' ')}</option>`).join('')}</select></label>
    <div id="cmp-direction" ${relation === 'supersedes' ? '' : 'hidden'}><div class="actions">
      <label class="field">Subject<select class="input" id="cmp-subject">${options(edit.subject)}</select></label>
      <label class="field">Target<select class="input" id="cmp-target">${options(edit.target || names[1])}</select></label></div></div>
    <div id="cmp-preference" ${relation === 'competes_with' ? '' : 'hidden'}><label class="field">Preferred pick<select class="input" id="cmp-winner">
      <option value="">No preference</option>${options(edit.winner)}</select></label></div></div>
    <label class="field">Rationale<textarea id="cmp-rationale" required maxlength="2000" class="input">${esc(edit.rationale)}</textarea></label>
    <div id="cmp-conflict" role="alert" hidden><p class="note warn">Another saved rationale already covers this relation. Click Replace existing rationale to overwrite it.</p></div>
    <button type="submit" class="btn primary">Save rationale</button></form>`;
}
function comparisonOverwrite(form, armed) {
  if (armed) form.dataset.overwrite = '1';
  else delete form.dataset.overwrite;
  $('#cmp-conflict', form).hidden = !armed;
  $('button[type="submit"]', form).textContent = armed ? 'Replace existing rationale' : 'Save rationale';
}
CHG['cmp-relation'] = el => {
  $('#cmp-direction').hidden = el.value !== 'supersedes';
  $('#cmp-preference').hidden = el.value !== 'competes_with';
};
ACT['cmp-reopen'] = el => {
  const saved = D.comparisons.find(c => c.id === el.dataset.id);
  if (saved) openCompare(saved.repos, null, {allowStubs: true});
};
function stubCompareRecord(id) {
  const raw = String(id);
  return {full_name: raw.replace(/^page:/i, ''), description: 'Not in current scan window or loaded library.',
    libSlugs: raw.startsWith('page:') ? [raw.slice(5)] : [], findDays: [],
    noRepo: !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(raw), unresolved: true, rawId: id};
}
function openCompare(names, edit = null, opts = {}) {
  const saved = edit || opts.allowStubs;
  const ids = saved ? names : [...new Map(names.map(id => [canonicalCompareKey(id), id])).values()];
  const rs = ids.map(id => compareRecord(id) || (saved && stubCompareRecord(id))).filter(Boolean).slice(0, 4);
  if (rs.length < 2) { toast('Pick two to four repos to compare', null); return; }
  // Keep the persisted spelling of every member, including page prefixes and former names.
  names = saved ? ids.slice(0, 4) : rs.map(recordId);
  const draftKey = comparisonDraftKey(names);
  const initial = edit || comparisonDrafts.get(draftKey) || {};
  function rememberDraft() {
    const form = $('[data-submit="cmp-save"]', el);
    if (!form) return;
    const draft = comparisonInput(form);
    if (draft.rationale.trim() && (!edit || draft.rationale !== edit.rationale)) comparisonDrafts.set(draftKey, draft);
    else if (!edit) comparisonDrafts.delete(draftKey);
  }
  const known = rs.filter(r => r.stars != null).sort((a, b) => b.stars - a.stars);
  const newest = rs.filter(r => r.created).sort((a, b) => b.created.localeCompare(a.created));
  const summary = [known.length ? `${known[0].full_name} has the most stars (${n(known[0].stars)}).` : '', newest.length > 1 ? `${newest[0].full_name} is the newest (created ${fdate(newest[0].created)}).` : '',
    rs.some(r => r.stars == null) ? 'Some items have no recorded star count.' : ''].filter(Boolean).join(' ');
  const html = `<div class="dialog-head"><h2>Compare ${rs.length} repos ${tip('provenance')}</h2>
      <label class="actions small"><input type="checkbox" id="cmp-diff"> Show differences only</label>
      <button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="dialog-body"><p class="ink2" style="margin-top:0">${esc(summary)}</p>
      <table class="compare"><thead><tr><th></th>${rs.map(r => r.unresolved
        ? `<td>${esc(r.full_name)}<div class="small muted">Saved item, currently unavailable</div></td>`
        : `<td><a href="${repoHref(recordId(r))}" data-act="cmp-open" data-to="${repoHref(recordId(r))}">${esc(r.full_name)}</a></td>`).join('')}</tr></thead><tbody>
      ${comparisonRows(rs)}</tbody></table>
      <div id="cmp-saved">${savedTradeoffs(null, names)}</div>${comparisonForm(names, initial)}</div>
    <div class="dialog-foot"><button class="btn" data-act="cmp-route">Route action...</button><button class="btn" data-act="cmp-ask">${icon('agent')}Ask agent about these</button><button class="btn" data-act="cmp-collect">${icon('folderplus')}Add all to a collection</button><button class="btn primary" data-act="close">Done</button></div>`;
  const el = openModal(html, {cls: 'dialog wide', label: 'Compare repos', name: 'compare', onClose: rememberDraft});
  el.addEventListener('change', e => {
    if (e.target.id === 'cmp-diff') $$('.compare tr.same', el).forEach(row => { row.hidden = e.target.checked; });
    if (['cmp-relation', 'cmp-subject', 'cmp-target', 'cmp-winner'].includes(e.target.id)) {
      comparisonOverwrite(e.target.form, false);
    }
  });
  function refreshSaved(res) {
    D.comparisons = res.comparisons;
    if (el.isConnected) $('#cmp-saved', el).innerHTML = savedTradeoffs(null, names);
    render();
  }
  ACT['cmp-route'] = () => {
    rememberDraft();
    openRouteDialog(names[0], names.slice(1));
  };
  ACT['cmp-edit'] = button => {
    const saved = D.comparisons.find(c => c.id === button.dataset.id);
    rememberDraft();
    openCompare(saved.repos, saved);
    $('#cmp-rationale').focus();
  };
  ACT['cmp-delete'] = async button => {
    const id = button.dataset.id;
    const saved = D.comparisons.find(c => c.id === id);
    try {
      refreshSaved(await api('POST', '/api/comparisons/delete', {id}));
      if ($('[data-submit="cmp-save"]')?.dataset.id === id) $('[data-submit="cmp-save"]').outerHTML = comparisonForm(names);
      toast('Rationale deleted', () => api('POST', '/api/comparisons', {...saved, restore: true, created_at: saved.created_at})
        .then(refreshSaved).catch(e => toast(restoreError(e), null)));
    } catch (e) { toast(e.message, null); }
  };
  SUB['cmp-save'] = async form => {
    const body = {repos: names, ...comparisonInput(form)};
    if (form.dataset.overwrite === '1') body.overwrite = true;
    const controls = $$('select, button', form);
    controls.forEach(control => { control.disabled = true; });
    try {
      refreshSaved(await api('POST', '/api/comparisons', body));
      if (!edit || comparisonDrafts.get(draftKey)?.id === body.id) comparisonDrafts.delete(draftKey);
      form.outerHTML = comparisonForm(names, comparisonDrafts.get(draftKey));
      $('#cmp-saved', el)?.scrollIntoView({block: 'nearest'});
    } catch (e) {
      if (body.id && e.status === 409) comparisonOverwrite(form, true);
      else toast(e.message, null);
    } finally {
      controls.forEach(control => { control.disabled = false; });
    }
  };
  ACT['cmp-open'] = a => { closeModal(true); go(a.dataset.to); };
  ACT['cmp-ask'] = () => { closeModal(true); AGENT.scope = {kind: 'repos', ids: names}; toggleAgent(true); };
  ACT['cmp-collect'] = () => { closeModal(true); openCollectPicker(names.map(x => ({kind: 'repo', id: x}))); };
}

/* ---- add to collection ---- */
function openCollectPicker(items) {
  const matches = item => x => sameCollectionItem(x.kind, x.id, item.kind, item.id);
  const label = items.length === 1 ? (items[0].kind === 'idea' ? idea(items[0].id).title : items[0].id) : `${items.length} items`;
  const draw = () => `<div class="dialog-head"><h2>Add ${esc(label)} to a collection</h2><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="dialog-body"><div class="picker-list">${S.collections.length ? S.collections.map(c => `<label><input type="checkbox" name="col" value="${c.id}" ${items.every(it => c.items.some(matches(it))) ? 'checked' : ''}> ${esc(c.name)} <span class="muted small">${plural(c.items.length, 'item')}</span></label>`).join('') : `<p class="muted">${EMPTY} Name your first collection below.</p>`}</div>
      <form class="actions" style="margin-top:12px" data-submit="col-new"><input class="input" id="col-name" placeholder="New collection name" aria-label="New collection name" style="flex:1"><button class="btn" type="submit">${icon('plus')}Create</button></form></div>
    <div class="dialog-foot"><button class="btn" data-act="close">Cancel</button><button class="btn primary" data-act="col-save">Save</button></div>`;
  const el = openModal(draw(), {label: 'Add to collection', center: true, name: 'collect'});
  SUB['col-new'] = f => {
    const name = $('#col-name').value.trim(); if (!name) return;
    const c = {id: uid(), name, items: [], created: new Date().toISOString()}; S.collections.push(c); save();
    el.innerHTML = draw(); const box = el.querySelector(`input[value="${c.id}"]`); if (box) box.checked = true;
  };
  ACT['col-save'] = () => {
    const before = JSON.stringify(S.collections);
    const chosen = $$('input[name=col]', el).map(i => [i.value, i.checked]);
    for (const [id, on] of chosen) {
      const c = collection(id);
      for (const item of items) {
        const match = matches(item);
        if (on && !c.items.some(match)) c.items.push(item);
        if (!on) c.items = c.items.filter(x => !match(x));
      }
    }
    closeModal();
    const names = chosen.filter(c => c[1]).map(c => collection(c[0]).name);
    doAction(names.length ? `Saved to ${names.join(', ')}` : 'Removed from collections', () => {}, () => { S.collections = JSON.parse(before); });
  };
}

/* ---- add to idea ---- */
function openIdeaPicker(names) {
  const ideas = ideasOrdered();
  openModal(`<div class="dialog-head"><h2>Add ${names.length === 1 ? esc(names[0]) : names.length + ' repos'} to an idea</h2><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="dialog-body"><div class="picker-list">${ideas.map((i, k) => `<label><input type="radio" name="idea" value="${i.id}" ${k === 0 ? 'checked' : ''}> ${esc(i.title)} <span class="muted small">Rank ${k + 1}</span></label>`).join('')}</div>
      <label class="field" style="margin-top:12px">How does it relate?<select class="input" id="rel-pick">${RELS.map(r => `<option value="${r.id}" ${r.id === 'build' ? 'selected' : ''}>${esc(r.label)}: ${esc(r.q)}</option>`).join('')}</select></label></div>
    <div class="dialog-foot"><button class="btn" data-act="close">Cancel</button><button class="btn primary" data-act="idea-add">Add to idea</button></div>`, {label: 'Add to idea', center: true, name: 'ideapick'});
  ACT['idea-add'] = () => {
    const id = $('input[name=idea]:checked').value, rel = $('#rel-pick').value; const i = idea(id);
    closeModal();
    const st = ideaState(id);
    const before = (st.added || []).slice();
    const seen = new Set(before.map(evidenceKey));
    const resolved = names.map(compareRecord).filter(Boolean);
    const toAdd = [];
    for (const r of resolved) {
      const key = recordEvidenceKey(r);
      if (seen.has(key)) continue;
      seen.add(key);
      toAdd.push(r);
    }
    if (!toAdd.length) return toast(resolved.length ? 'Already in ' + i.title : 'Could not find that repo', null);

    doAction(`Added to ${i.title} as ${REL[rel].label.toLowerCase()}`, () => {
      st.added = before.slice();
      for (const r of toAdd) {
        const origin = r.findDays.length ? "Today's finds" : r.libSlugs?.length ? 'the library' : 'your saved marks';
        st.added.push({id: 'add-' + uid(), rel, name: r.full_name, kind: 'repo', stars: r.stars,
          ...(r.noRepo ? {page: r.libSlugs[0]} : {}),
          why: r.description || '', source: 'Added by you from ' + origin + ', ' + fdate(D.today),
          link: r.url || (r.noRepo ? '' : 'https://github.com/' + r.full_name)});
        logEvent(`Added ${r.full_name} (${REL[rel].label.toLowerCase()})`, id);
      }
    }, () => { st.added = before; });
  };
}

/* ---- new idea ---- */
function openNewIdea(prefill = '', onCreate = null) {
  openModal(`<div class="dialog-head"><h2>New idea</h2><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <form class="dialog-body" data-submit="idea-new" id="idea-form" style="display:flex;flex-direction:column;gap:12px">
      <label class="field">Name<input class="input" id="ni-title" required autofocus placeholder="For example: Hermes Notebook"></label>
      <label class="field">The idea in one sentence<textarea class="input" id="ni-pitch" rows="2" placeholder="What it does and for whom">${esc(prefill)}</textarea></label>
      <label class="field">The problem it solves <span class="help">Optional</span><textarea class="input" id="ni-problem" rows="2"></textarea></label>
    </form>
    <div class="dialog-foot"><span class="muted small grow">New ideas go to the bottom of your ranking.</span><button class="btn" data-act="close">Cancel</button><button class="btn primary" data-act="idea-create">Create idea</button></div>`, {label: 'New idea', center: true, name: 'newidea'});
  LAYER.modal.onCreate = onCreate;
}
SUB['idea-new'] = () => ACT['idea-create']();
ACT['idea-create'] = () => {
  const title = $('#ni-title').value.trim(); if (!title) { $('#ni-title').focus(); toast('Give the idea a name first', null); return; }
  const pitch = $('#ni-pitch').value.trim(), problem = $('#ni-problem').value.trim();
  if (LAYER.modal?.onCreate) return LAYER.modal.onCreate({title, pitch, problem});
  closeModal(true);
  /* A new idea is a new brief file in your ideas folder; undo moves it aside, never deletes it. */
  api('POST', '/api/idea', {title, pitch, problem}).then(rec => {
    D.ideas.push(rec); S.ideaOrder.push(rec.id); logEvent('Created the idea', rec.id); save();
    UNDO.push({label: `Created idea ${title}`, revert: () => api('POST', '/api/idea/remove', {id: rec.id}).then(() => {
      D.ideas = D.ideas.filter(x => x.id !== rec.id); S.ideaOrder = S.ideaOrder.filter(x => x !== rec.id); save(); render();
      if (ROUTE.place === 'ideas' && ROUTE.parts[0] === rec.id) go('#/ideas');
    }).catch(e => toast('Could not take it back: ' + e.message, null))});
    toast(`Created idea ${title}. Its brief is ${rec.file}.`, () => undoLast());
    go('#/ideas/' + rec.id + '/brief');
  }).catch(e => toast('The idea was not created: ' + e.message, null));
};
ACT['new-idea'] = () => openNewIdea();

/* ---- which matters more? (pairwise, adjacent pairs from the top) ---- */
function openPairwise(start = 0, done = 0) {
  const list = ideasOrdered().filter(i => ideaStatus(i) !== 'dropped');
  if (list.length < 2) { toast('You need two ideas to compare', null); return; }
  const total = list.length - 1;
  if (start >= total) { closeModal(); toast('Ranking reviewed: ' + plural(done, 'comparison'), null); return; }
  const a = list[start], b = list[start + 1];
  const card = (i, side) => `<div style="flex:1;min-width:0;border:1px solid var(--line-2);border-radius:var(--r2);padding:16px;display:flex;flex-direction:column;gap:8px">
      <div class="muted small">Rank ${ideaRank(i.id)}</div><h2>${esc(i.title)}</h2><p class="ink2" style="margin:0">${inlineMd(i.pitch || '')}</p>
      ${i.effortText ? `<div class="small"><span class="muted">Effort:</span> ${esc(i.effortText)}</div>` : ''}
      ${i.gonogo ? `<div class="small"><span class="muted">Go or no-go test:</span> ${inlineMd(i.gonogo)}</div>` : ''}
      <span style="flex:1"></span><button class="btn ${side === 'a' ? '' : ''}" data-act="pair-pick" data-side="${side}">${icon(side === 'a' ? 'back' : 'forward')}${esc(i.short || i.title)} matters more</button></div>`;
  openModal(`<div class="dialog-head"><h2>Which matters more?</h2><span class="muted small">Comparison ${start + 1} of ${total}</span><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="dialog-body"><p class="ink2" style="margin-top:0">Pick the idea that matters more to you right now. The lower one moves up if you pick it. Use the Left and Right arrow keys, or Down for about the same.</p>
      <div style="display:flex;gap:16px">${card(a, 'a')}${card(b, 'b')}</div></div>
    <div class="dialog-foot"><button class="btn ghost" data-act="close">Stop</button><span class="grow"></span><button class="btn" data-act="pair-pick" data-side="same">About the same</button></div>`,
  {cls: 'dialog mid', label: 'Which matters more', center: true, name: 'pairwise', onKey: e => {
    if (e.key === 'ArrowLeft') ACT['pair-pick']({dataset: {side: 'a'}}); if (e.key === 'ArrowRight') ACT['pair-pick']({dataset: {side: 'b'}}); if (e.key === 'ArrowDown') ACT['pair-pick']({dataset: {side: 'same'}});
  }});
  ACT['pair-pick'] = el => {
    const side = el.dataset.side;
    if (side === 'b') {
      const before = S.ideaOrder.slice();
      const ia = S.ideaOrder.indexOf(a.id), ib = S.ideaOrder.indexOf(b.id); S.ideaOrder[ia] = b.id; S.ideaOrder[ib] = a.id;
      logEvent(`Moved above ${a.title} (which matters more)`, b.id); logEvent(`Moved below ${b.title} (which matters more)`, a.id);
      save(); UNDO.push({label: `Moved ${b.title} above ${a.title}`, revert: () => { S.ideaOrder = before; }}); render();
    }
    openPairwise(start + 1, done + 1);
  };
}
ACT.pairwise = () => openPairwise();
