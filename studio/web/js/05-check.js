/* Run an idea check: a modal from anywhere. It runs the real idea check on the server and shows
   honest progress (elapsed time; the parts are reported when the check answers), then what it
   found and what it could not check. */
const CHECK_SPEED = 6;
const LANE_RUNNING = {index: 'Looking through your library index', meaning: 'Searching by meaning', ranking: 'Ordering results by closeness', phrases: 'Searching for other ways people describe this', github: 'Searching GitHub', web: 'Searching the web'};
function laneIcon(state) { return ['ok','empty'].includes(state) ? `<span class="st-ok">${icon('ok')}</span>` : state === 'off' ? `<span class="muted">${icon('off')}</span>` : state === 'running' ? `<span class="muted">${icon('refresh', 'spin')}</span>` : state === 'waiting' ? `<span class="muted">${icon('clock')}</span>` : `<span class="st-warn">${icon('warn')}</span>`; }
function laneRan(l) { return ['ok','empty','reduced','partial'].includes(l.state); }
function laneComplete(l) { return ['ok','empty','off'].includes(l.state); }
function laneWord(l) {
  return ({ok:'Ran', empty:'Ran, no matches', off:'Off in settings', reduced:'Ran with limits',
    partial:'Partially completed', unavailable:'Unavailable', refused:'Request refused',
    failed:'Failed', stale:'Needs a refresh'})[l.state] || 'Did not run';
}
function openCheck(ideaId) {
  const ideas = ideasOrdered();
  const pre = typeof ideaId === 'string' && idea(ideaId) ? ideaId : '';
  openModal(`<div class="dialog-head"><h2>Run an idea check</h2><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <form class="dialog-body" data-submit="check-run" style="display:flex;flex-direction:column;gap:12px">
      <p class="ink2" style="margin:0">An idea check searches your library and GitHub for repos that already do your idea, parts it could be built from, and people asking for it. It can miss things, and it says what it could not check.</p>
      <div class="seg" role="tablist" aria-label="What to check"><button type="button" role="tab" aria-selected="${!pre}" data-act="check-mode" data-mode="new">Describe a new idea</button><button type="button" role="tab" aria-selected="${!!pre}" data-act="check-mode" data-mode="mine">Check one of my ideas</button></div>
      <label class="field" id="ck-new" ${pre ? 'hidden' : ''}>Describe the idea in a sentence<textarea class="input" id="ck-text" rows="3" placeholder="For example: a self-hosted bookmark manager that saves a full copy of each page so links never die" autofocus></textarea></label>
      <label class="field" id="ck-mine" ${pre ? '' : 'hidden'}>Your idea<select class="input" id="ck-idea">${ideas.map(i => `<option value="${i.id}" ${i.id === pre ? 'selected' : ''}>${esc(i.title)}</option>`).join('')}</select></label>
      <label class="check"><input type="checkbox" id="ck-decompose"> Break into building blocks and coverage gaps</label>
    </form>
    <div class="dialog-foot"><span class="muted small grow">Takes about half a minute.</span><button class="btn" data-act="close">Cancel</button><button class="btn primary" data-act="check-run">${icon('run')}Run check</button></div>`, {cls: 'dialog mid', label: 'Run an idea check', center: true, name: 'check'});
}
ACT.check = el => openCheck(el && el.dataset && el.dataset.idea);
ACT['check-mode'] = el => {
  const mine = el.dataset.mode === 'mine';
  $$('[data-act=check-mode]').forEach(b => b.setAttribute('aria-selected', b === el));
  $('#ck-new').hidden = mine; $('#ck-mine').hidden = !mine;
  (mine ? $('#ck-idea') : $('#ck-text')).focus();
};
SUB['check-run'] = () => ACT['check-run']();
ACT['check-run'] = () => {
  const mine = !$('#ck-mine').hidden;
  const text = mine ? idea($('#ck-idea').value).title : $('#ck-text').value.trim();
  if (!text) { $('#ck-text').focus(); toast('Describe the idea first', null); return; }
  runCheck({text, decompose: $('#ck-decompose').checked, ideaId: mine ? $('#ck-idea').value : null});
};
function runCheck(job) {
  let stopped = false; const t0 = performance.now();
  const draw = (msg) => `<div class="dialog-head"><h2>Checking: ${esc(job.text.length > 70 ? job.text.slice(0, 70) + '...' : job.text)}</h2></div>
    <div class="dialog-body"><div class="lane" role="status">${laneIcon('running')}<div class="main"><div><strong>Searching your library, GitHub and the places people ask</strong></div>
      <div class="ink2 small">${esc(msg || 'Each part reports when the check answers.')}</div></div><span class="secs">${((performance.now() - t0) / 1000).toFixed(0)} s</span></div>
      <p class="muted small">A check usually takes under a minute. You can close this; the result is saved and shows on Home and on the idea.</p></div>
    <div class="dialog-foot"><span class="grow"></span><button class="btn" data-act="check-stop">Close</button></div>`;
  openModal(draw(), {cls: 'dialog mid', label: 'Idea check in progress', center: true, name: 'checkrun', onClose: () => { stopped = true; }});
  ACT['check-stop'] = () => { stopped = true; closeModal(); toast('The check carries on in the background; the result is saved when it finishes.', null); };
  if (job.ideaId) logEvent('Started an idea check', job.ideaId);
  api('POST', '/api/check', {text: job.text, ideaId: job.ideaId || null, decompose: !!job.decompose}).then(started => {
    const poll = () => api('GET', '/api/check/' + started.id).then(st => {
      if (st.state === 'running') {
        if (!stopped && LAYER.modal && LAYER.modal.name === 'checkrun') LAYER.modal.el.innerHTML = draw();
        setTimeout(poll, 1000); return;
      }
      if (st.state === 'failed') {
        if (!stopped && LAYER.modal && LAYER.modal.name === 'checkrun') closeModal(true);
        toast('The idea check did not finish: ' + st.error, null); return;
      }
      applyCheck(st.check);
      if (!stopped && LAYER.modal && LAYER.modal.name === 'checkrun') finishCheck(job, st.check);
      else { toast('Idea check finished: ' + st.check.found.exists + ' repos already do it', null); render(); }
    }).catch(e => { toast('Lost track of the check: ' + e.message, null); });
    poll();
  }).catch(e => { closeModal(true); toast('Could not start the check: ' + e.message, null); });
}
/* A finished check becomes the latest check, and its rows become the idea's evidence. */
function applyCheck(c) {
  D.check = c;
  if (c.ideaId) {
    const i = D.ideas.find(x => x.id === c.ideaId);
    if (i) { i.evidence = i.evidence.filter(e => e.origin !== 'check').concat(c.evidence); i.checked = true; }
    logEvent('Idea check finished: ' + c.found.exists + ' repos already do it', c.ideaId); save();
  }
}
function sanityReportHtml(report) {
  const groups = [['Exact', [report.exact_match].filter(Boolean)], ['Repository or child', report.repo_or_child_matches],
    ['Related', report.related_matches], ['Adopted alternative', report.adopted_alternatives]];
  const detail = row => [row.finding, row.verdict, row.reason_code, row.note, row.description,
    row.age_days != null ? row.age_days + ' days ago' : '', row.head_sha, row.lineage_kind,
    row.relation_type, row.install_status, ...(row.caution_flags || []), row.stale_reason,
    row.is_archived ? 'Archived' : '', row.stale_recheck_suggested ? 'Recheck suggested' : '', row.source, row.via]
    .filter(Boolean).map(esc).join(' · ');
  return `<p><strong>${esc(report.normalized_key || report.target)}</strong> — ${esc(report.state)}</p>
    ${groups.map(([label, rows]) => (rows || []).map(row =>
      `<div class="small"><strong>${label}</strong> · ${detail(row)}</div>`).join('')).join('')}`;
}
function decompositionHtml(result, action) {
  return `<section class="section"><h2>Building blocks &amp; coverage gaps</h2>
    ${(result.sub_capabilities || []).map(cap => `<p><strong>${esc(cap.title)}</strong> · ${esc(cap.status)}
      ${cap.gap_reason ? ' — ' + esc(cap.gap_reason) : ''}</p>
      ${(cap.matches || []).map(match => `<div class="actions"><span>${esc(match.full_name)}
        ${esc((match.conditions || []).join(', '))}</span>${action ? action(match, cap) : ''}</div>`).join('')}`).join('')}
    </section>`;
}
function checkSummaryHtml(c, action) {
  c = c || D.check;
  const ran = c.lanes.filter(laneRan).length;
  const missed = c.lanes.filter(l => !['ok', 'empty'].includes(l.state));
  const ev = c.evidence || [];
  const cnt = r => ev.filter(e => e.rel === r).length;
  const said = {exists: `Repos that already do something close; ${ev.filter(e => e.rel === 'exists' && e.inLibrary).length} of them are in your library`,
    build: 'Repos already in your library that touch this', asking: `${c.asking.people} people asking, over the last year`, notes: 'Repos that went quiet or disappeared'};
  return `<p style="margin-top:0"><strong>${c.elapsed != null ? c.elapsed.toFixed(1) + ' seconds. ' : ''}${ran} of ${c.lanes.length} parts ran.</strong> ${c.lanes.some(l => l.lane === 'index' && !laneRan(l)) ? 'Index unavailable.' : `Index: ${n(c.searched.index || 0)} matching repos.`} GitHub searches: ${n(c.searched.live_searches || 0)}. Asked in ${Object.keys(c.asking.sources || {}).length} places whether anyone wants it.</p>
    ${missed.length ? `<div class="note warn" style="margin:12px 0">${icon('warn')}<div class="grow"><strong>Limits and disabled checks</strong>
      <ul style="margin:6px 0 0;padding-left:18px">${missed.map(l => `<li><strong>${esc(l.name)}</strong>: ${esc(laneWord(l))}${l.detail && l.state !== 'off' ? ` (${esc(l.detail)})` : ''}. ${laneRan(l) ? '' : esc(l.consequence || '')}</li>`).join('')}</ul></div></div>` : ''}
    <table class="table"><tbody>${RELS.map(r => `<tr><td><strong>${esc(r.label)}</strong><div class="muted small">${esc(r.q)}</div></td><td class="num">${cnt(r.id)}</td><td class="small ink2">${esc(said[r.id])}</td></tr>`).join('')}</tbody></table>
    ${c.sanity ? `<section class="section"><h2>Prior rejections &amp; sanity warnings</h2>
      ${(c.sanity.warnings || []).map(sanityReportHtml).join('')}</section>` : ''}
    ${c.decomposition ? decompositionHtml(c.decomposition, action) : ''}`;
}
function finishCheck(job, c) {
  LAYER.modal.el.innerHTML = `<div class="dialog-head"><h2>Idea check results</h2><button class="btn ghost icon" data-act="close" aria-label="Close">${icon('x')}</button></div>
    <div class="dialog-body">${checkSummaryHtml(c)}</div>
    <div class="dialog-foot">${!job.ideaId ? '<button class="btn" data-act="check-save">' + icon('plus') + 'Save my idea</button>' : ''}<button class="btn" data-act="check-ask">${icon('agent')}Ask agent</button><span class="grow"></span><button class="btn" data-act="check-retry">${icon('refresh')}Run it again</button>${job.ideaId ? '<button class="btn primary" data-act="check-open">Open the evidence</button>' : ''}</div>`;
  LAYER.modal.name = 'checkdone';
  ACT['check-open'] = () => { closeModal(true); go('#/ideas/' + job.ideaId + '/evidence'); };
  ACT['check-ask'] = () => { closeModal(true); AGENT.scope = job.ideaId ? {kind: 'idea', id: job.ideaId} : {kind: 'all'}; toggleAgent(true); };
  ACT['check-save'] = () => { closeModal(true); openNewIdea(job.text); };
  ACT['check-retry'] = () => { closeModal(true); runCheck(job); };
  render();
}
