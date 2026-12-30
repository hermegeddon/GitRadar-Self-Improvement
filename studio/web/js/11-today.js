/* Discoveries: list + reading pane; one click or one key per mark; a note per repo; bulk mark; filters; add to idea. */
const TODAY_UI = {signals: {}, sel: null, checked: new Set(), filter: 'all', withTried: false, withSettled: false, kind: '', lang: '', day: null, page: [], total: 0, query: '', route: null};
/* Undo and a failed save can only take back the latest edit of each repo's axis. */
function changeMarks(names, axis, value, label) {
  const changes = names.map(name => ({name, key: repoKey(name), before: marksOf(name)[axis]}))
    .filter(c => !sameAxisValue(axis, c.before, value));
  if (!changes.length) { toast('No change: that is already set', null); render(); return; }

  const listBefore = ROUTE.place === 'today' ? todayList() : [];
  const selected = TODAY_UI.sel;
  let successor;
  const backToRow = c => { if (c.name === selected && TODAY_UI.sel === successor) TODAY_UI.sel = selected; };
  const priorMeta = key => RESTORE_VERDICT_META.get(key) || SYNCED_VERDICT_META[key];
  function restoreAliases(aliases, onFail) {
    for (const {alias, name, before, revision, metaBefore} of aliases) {
      if (AXIS_REV.get(alias + '|' + axis) === revision && sameAxisValue(axis, axisOf(S.marks, alias, axis), BLANK_MARKS[axis])) {
        setLocalAxis(alias, axis, before, {name}, onFail, metaBefore);
      }
    }
  }
  doAction(label, () => {
    const stamp = (axis === 'note' || axis === 'deferral') ? {} : {at: new Date().toISOString()};
    changes.forEach(c => {
      // Undo restores each value under the name that owned it before the edit.
      c.ownBefore = axisOf(S.marks, c.key, axis);
      c.metaBefore = priorMeta(c.key);
      c.aliases = [];
      const saved = axisOf(SYNCED_MARKS, c.key, axis);
      const deferredAliases = [];
      c.saved = saved;
      c.deferredAliases = deferredAliases;
      if (sameAxisValue(axis, value, BLANK_MARKS[axis]) || ['verdict', 'note', 'deferral'].includes(axis)) {
        for (const alias of keyAliases(c.key)) {
          const before = axisOf(S.marks, alias, axis);
          if (sameAxisValue(axis, before, BLANK_MARKS[axis])) {
            // A pending edit may already have cleared this alias locally. Only a failed save
            // needs to recover that value. Undo belongs to the edit that cleared it.
            const original = axisOf(SYNCED_MARKS, alias, axis);
            if (!sameAxisValue(axis, c.ownBefore, saved) && !sameAxisValue(axis, original, BLANK_MARKS[axis])) {
              deferredAliases.push({alias, metaBefore: SYNCED_VERDICT_META[alias], name: SYNCED_MARKS[alias].name || alias, before: original,
                revision: AXIS_REV.get(alias + '|' + axis)});
            }
            continue;
          }
          const name = S.marks[alias]?.name || alias;
          const metaBefore = priorMeta(alias);
          const revision = setLocalAxis(alias, axis, BLANK_MARKS[axis], {name});
          c.aliases.push({alias, name, before, revision, metaBefore});
        }
      }
      c.revision = setLocalAxis(c.key, axis, value, {name: c.name, ...stamp}, unsaved => {
        restoreAliases(c.aliases);
        if (sameAxisValue(axis, axisOf(SYNCED_MARKS, c.key, axis), saved)) restoreAliases(deferredAliases);
        if (axis === 'note' && !NOTE_DRAFTS.has(c.key)) NOTE_DRAFTS.set(c.key, unsaved);
        backToRow(c);
      });
    });
    keepPlace(listBefore);
    successor = TODAY_UI.sel;
  }, () => {
    const current = changes.filter(c => AXIS_REV.get(c.key + '|' + axis) === c.revision
      && sameAxisValue(axis, axisOf(S.marks, c.key, axis), value));
    current.forEach(c => {
      c.revision = setLocalAxis(c.key, axis, c.ownBefore, {name: c.name}, () => {
        // Undo can reinstate an earlier edit that was still waiting for its first save.
        if (sameAxisValue(axis, axisOf(SYNCED_MARKS, c.key, axis), c.saved)) restoreAliases(c.deferredAliases);
      }, c.metaBefore);
      restoreAliases(c.aliases, () => {
        // A refused restore must cancel the pending clear without undoing a newer edit.
        const savedNow = axisOf(SYNCED_MARKS, c.key, axis);
        if (AXIS_REV.get(c.key + '|' + axis) === c.revision && sameAxisValue(axis, c.ownBefore, BLANK_MARKS[axis])
            && sameAxisValue(axis, axisOf(S.marks, c.key, axis), BLANK_MARKS[axis]) && !sameAxisValue(axis, savedNow, BLANK_MARKS[axis])) {
          setLocalAxis(c.key, axis, savedNow, {name: c.name, at: SYNCED_MARKS[c.key]?.at || ''});
        }
      });
      backToRow(c);
    });
    return current.length > 0;
  });
}
/* A click on a mark that is set clears it; {on: true} only ever sets it. */
function setMark(name, id, opts = {}) {
  const mark = MARK[id]; const on = opts.on || !isMarked(name, mark);
  changeMarks([name], mark.axis, on ? mark.value : BLANK_MARKS[mark.axis],
    on ? `Marked ${name} ${mark.label.toLowerCase()}` : `Cleared ${mark.label.toLowerCase()} on ${name}`);
}
/* Ten Verdicts within ten seconds read as a bulk write, and learning then refuses every mark. */
const BULK_VERDICT_MAX = 9;
const BULK_VERDICT_WHY = `Useful and Not for me can be set on ${BULK_VERDICT_MAX} repos at once at most: more would look like a bulk write, and learning would stop using your marks.`;
function bulkMark(names, id) {
  const mark = MARK[id];
  if (mark.axis === 'verdict' && names.length > BULK_VERDICT_MAX) { toast(BULK_VERDICT_WHY, null); return; }
  TODAY_UI.checked.clear();
  changeMarks(names, mark.axis, mark.value, `Marked ${plural(names.length, 'find')} ${mark.label.toLowerCase()}`);
}
/* The marks and the note of one repo, on Discoveries and on its library page. */
function markBar(name, showKeys) {
  const button = x => { const on = isMarked(name, x); return `<button class="markbtn" data-act="mark" data-m="${x.id}" data-name="${attr(name)}" aria-pressed="${on}" ${showKeys ? `aria-keyshortcuts="${x.key}" title="Key ${x.key}"` : ''}>${showKeys ? `<kbd class="key" aria-hidden="true">${x.key}</kbd>` : ''}${icon(x.icon)}<span>${x.label}</span>${on ? `<span class="chosen">${icon('check')}<span class="sr-only">chosen</span></span>` : ''}</button>`; };
  const group = (label, marks) => `<div class="markbar" role="group" aria-label="${label}">${marks.map(button).join('')}</div>`;
  return `<div class="markhead"><h2>Your marks</h2>${tip('marks')}<span class="muted small">One Verdict per repo, and any of the switches below it. Click a mark again to clear it.</span></div>
    ${group('Verdict', MARKS.filter(x => x.axis === 'verdict'))}${group('Switches', MARKS.filter(x => x.axis !== 'verdict'))}`;
}
const NOTE_MAX = 2000;
function noteEditor(name) {
  const text = NOTE_DRAFTS.get(repoKey(name)) ?? marksOf(name).note;
  return `<form class="repo-note" data-submit="repo-note" data-name="${attr(name)}"><label class="field" for="repo-note">Your note</label>
    <textarea class="input" id="repo-note" rows="2" maxlength="${NOTE_MAX}" data-input="repo-note" data-name="${attr(name)}" placeholder="Anything to remember about this repo">${esc(text)}</textarea>
    <div class="actions"><button class="btn sm" type="submit">${icon('save')}Save note</button><span class="muted small">Private: never sent to the agent.</span></div></form>`;
}
/* The same tidying as the server's, so what was sent compares equal to what comes back. */
function normalizeNote(text) {
  return text.replace(/\r\n?/g, '\n').replace(/[^\P{Cc}\n\t]|\p{Cs}/gu, '').trim().slice(0, NOTE_MAX).trimEnd();
}
INP['repo-note'] = el => {
  const key = repoKey(el.dataset.name);
  if (el.value === marksOf(key).note) NOTE_DRAFTS.delete(key); else NOTE_DRAFTS.set(key, el.value);
};
SUB['repo-note'] = form => {
  const name = form.dataset.name; const text = normalizeNote(form.querySelector('textarea').value);
  NOTE_DRAFTS.delete(repoKey(name));
  changeMarks([name], 'note', text, `${text ? 'Saved' : 'Cleared'} the note on ${name}`);
};
const scanDays = Object.keys(D.finds).sort();
const firstSeen = new Map();
for (const day of scanDays) for (const f of D.finds[day]) {
  const key = repoKey(f.full_name);
  if (!firstSeen.has(key)) firstSeen.set(key, day);
}
const latestScan = scanDays[scanDays.length - 1] || D.today;
const discoveryViews = {new: 'New discoveries', queue: 'Review queue', deferred: 'Deferred', want: 'Want to try', all: 'All discoveries'};
// Stable passes round-robin owners, then languages, without crossing a date or score boundary.
function spreadTies(rows, group) {
  const counts = new Map();
  for (const f of rows) {
    const key = JSON.stringify([f.first, f.score || 0, group(f)]);
    f.round = counts.get(key) || 0;
    counts.set(key, f.round + 1);
  }
  rows.sort((a, b) => b.first.localeCompare(a.first) || (b.score || 0) - (a.score || 0) || a.round - b.round);
}
function discoveryRows(days) {
  const rows = new Map();
  for (const day of days) for (const f of D.finds[day] || []) {
    const key = repoKey(f.full_name);
    if (!rows.has(key)) rows.set(key, {...f, first: firstSeen.get(key)});
    else mergeReplacements(rows.get(key), f);
  }
  const list = [...rows.values()];
  spreadTies(list, f => repoKey(f.full_name).split('/')[0]);
  spreadTies(list, f => f.language || 'unknown');
  return list;
}
const discoveryHistory = discoveryRows([...scanDays].reverse());
const nonQuarantinedHistory = discoveryHistory.filter(f => !isQuarantined(f));
function queueCount() {
  let count = 0;
  for (const f of nonQuarantinedHistory) if (needsReview(f.full_name)) count++;
  return count + dueOutsideHistory().filter(r => !isQuarantined(r)).length;
}
const discoveryKeys = new Set(discoveryHistory.map(f => repoKey(f.full_name)));
/* Everything wanted, including repos marked from the library or the command line that no scan listed. */
function wantedRows(withTried) {
  const elsewhere = new Map();
  for (const key of Object.keys(S.marks)) {
    const name = canonicalMarkKey(key);
    if (discoveryKeys.has(name) || elsewhere.has(name)) continue;
    elsewhere.set(name, name.includes('::') ? subjectRecord(name) :
      compareRecord(name) || {full_name: S.marks[name]?.name || name});
  }
  return discoveryHistory.concat([...elsewhere.values()]).filter(f => {
    const m = marksOf(f.full_name);
    return m.want && (withTried || !m.tried);
  });
}
function deferredRows(withSettled) {
  const rows = new Map();
  for (const [key, mark] of Object.entries(S.marks)) {
    if (!mark.deferral) continue;
    const name = canonicalMarkKey(key);
    if (rows.has(name)) continue;
    const current = marksOf(name);
    if (!withSettled && (current.verdict || current.known)) continue;
    const row = name.includes('::') ? subjectRecord(name) :
      compareRecord(name) || {full_name: name, ...deferredSignalRow(name, name)};
    rows.set(name, {...row, first: firstSeen.get(repoBaseKey(name)), watch: deferralOf(name)});
  }
  return [...rows.values()].sort((a, b) => (b.watch.state === 'due') - (a.watch.state === 'due')
    || (a.watch.until || '9999-12-31').localeCompare(b.watch.until || '9999-12-31'));
}
function dueOutsideHistory() {
  return deferredRows(false).filter(r => !discoveryKeys.has(repoKey(r.full_name)) && r.watch.state === 'due');
}
function showingQuarantined(filters = TODAY_UI.signals) {
  return !!(filters.quarantined || filters.flags === 'suspected_impersonator' || filters.lineage === 'suspected_impersonator');
}
function discoveryScope(view, day) {
  if (view === 'deferred') return deferredRows(TODAY_UI.withSettled);
  if (view === 'queue') return discoveryHistory.filter(f => needsReview(f.full_name)).concat(dueOutsideHistory());
  if (view === 'want') return wantedRows(TODAY_UI.withTried);
  if (!day) return discoveryHistory;
  if (view === 'new' && day === latestScan) return discoveryHistory.filter(f => f.first === day);
  const rows = discoveryRows([day]);
  return view === 'new' ? rows.filter(f => f.first === day) : rows;
}
function discoveries(view, day, rows = discoveryScope(view, day)) {
  return view === 'want' || view === 'deferred' || showingQuarantined() ? rows : rows.filter(f => !isQuarantined(f));
}
function todayList(all = discoveries(TODAY_UI.view, TODAY_UI.day)) {
  const filters = ['want', 'deferred'].includes(TODAY_UI.view) ? {...TODAY_UI.signals, quarantined: true} : TODAY_UI.signals;
  const terms = TODAY_UI.query.toLowerCase().split(/\s+/).filter(Boolean);
  const list = all.filter(f => {
    if (!matchesSignals(f, filters)) return false;
    const m = markOf(f.full_name);
    if (TODAY_UI.filter === 'unmarked' && m) return false;
    if (TODAY_UI.filter === 'marked' && !m) return false;
    if (TODAY_UI.kind && f.classification !== TODAY_UI.kind) return false;
    if (TODAY_UI.lang && (f.language || 'unknown') !== TODAY_UI.lang) return false;
    if (!terms.length) return true;
    const text = (repoText(f) + ' ' + (f.language || '') + ' ' + (f.why || '')).toLowerCase();
    return terms.every(term => text.includes(term));
  });
  return TODAY_UI.signals.order === 'alive' ? list.sort(mostAlive) : list;
}
/* The selected row stays selected unless the change took it out of the list. Then the next row below it
   that is still listed takes over, or the first row when none is left below. */
function keepPlace(listBefore) {
  const listed = todayList(); const names = new Set(listed.map(f => f.full_name));
  const at = listBefore.findIndex(f => f.full_name === TODAY_UI.sel);
  if (at < 0 || names.has(TODAY_UI.sel)) return;
  const next = listBefore.slice(at + 1).find(f => names.has(f.full_name)) || listed[0];
  TODAY_UI.sel = next?.full_name;
}
function revealSelection() {
  $('.today .row[aria-selected=true]')?.scrollIntoView({block: 'nearest'});
}
const TODAY_PAGE = 150;
const viewHelp = {
  new: 'First seen in this scan, compared with earlier saved scans.',
  deferred: 'Repos you put aside. Those due for review appear first and return to the review queue.',
  queue: 'Repos from all scans with no Verdict that you did not already know. Give a Verdict to move on.',
  want: 'What you set aside to try, from every scan and your library. Tried repos leave the list.',
  all: 'One entry per repo, newest discoveries first.',
};
const emptyView = {deferred: 'No deferred repos.', queue: 'Review queue is empty.', want: 'Nothing to try yet. Press 3 on a repo to add it here.'};
VIEWS.today = {
  crumbs(r) { const day = r.q.get('day'); return scanDays.includes(day) && day !== latestScan ? [{label: fdate(day), href: '#/today?day=' + day}] : []; },
  render(r) {
    const qsel = r.q.get('sel');
    const view = Object.hasOwn(discoveryViews, r.q.get('view')) ? r.q.get('view') : qsel ? 'all' : 'new';
    const byDay = view === 'new' || view === 'all'; // the other two views cover every scan
    const day = byDay && scanDays.includes(r.q.get('day')) ? r.q.get('day') : view === 'new' ? latestScan : null;
    const route = r.q.toString();
    if (route !== TODAY_UI.route) {
      Object.assign(TODAY_UI, {day, view, route, signals: {}, query: r.q.get('q') || '', sel: qsel, filter: 'all', withTried: false, withSettled: false, lang: '', kind: ''});
      TODAY_UI.checked.clear();
    }
    const scope = discoveryScope(view, day);
    const all = discoveries(view, day, scope); const list = todayList(all);
    const key = repoKey(TODAY_UI.sel);
    const index = Math.max(0, list.findIndex(f => repoKey(f.full_name) === key));
    const start = Math.floor(index / TODAY_PAGE) * TODAY_PAGE;
    const shown = list.slice(start, start + TODAY_PAGE).map((f, i) => ({...f, pos: start + i + 1}));
    const selected = shown[index - start];
    TODAY_UI.sel = selected?.full_name;
    TODAY_UI.page = shown;
    TODAY_UI.total = list.length;
    TODAY_UI.checked = new Set(shown.filter(f => TODAY_UI.checked.has(f.full_name)).map(f => f.full_name));
    const marked = !byDay ? 0 : all.filter(f => markOf(f.full_name)).length;
    const kinds = [...new Set(all.map(f => f.classification).concat(TODAY_UI.kind).filter(Boolean))];
    const langs = [...new Set(all.map(f => f.language || 'unknown').concat(TODAY_UI.lang).filter(Boolean))].sort();
    const checked = [...TODAY_UI.checked];
    return `<div class="split today">
      <div class="list-col">
        <div class="list-head">
          <div class="actions" style="margin-bottom:8px">
            ${Object.entries(discoveryViews).map(([id, label]) => `<a class="btn sm ${view === id ? 'primary' : 'ghost'}" href="#/today?view=${id}" ${view === id ? 'aria-current="page"' : ''}>${label}</a>`).join('')}
          </div>
          <div class="actions"><h1 style="flex:1">${discoveryViews[view]}</h1>
            ${!byDay ? '' : `<select class="input" data-change="today-day" aria-label="Which day">${view === 'all' ? '<option value="">All scans</option>' : ''}${[...scanDays].reverse().map(d => `<option value="${d}" ${d === day ? 'selected' : ''}>${d === latestScan ? 'Latest, ' : ''}${fdate(d)}</option>`).join('')}</select>`}</div>
          <p class="help-line">${viewHelp[view]}</p>
          <div class="actions">
            <input type="search" id="today-search" class="input" style="flex:1;min-width:160px" data-input="today-search" value="${attr(TODAY_UI.query)}" aria-label="Search discoveries" placeholder="Search repos, descriptions, topics">
            ${view === 'deferred' ? `<label class="actions small"><input type="checkbox" data-change="today-settled" ${TODAY_UI.withSettled ? 'checked' : ''}> Include settled</label>` : ''}
            ${view === 'want' ? `<label class="actions small"><input type="checkbox" data-change="today-tried" ${TODAY_UI.withTried ? 'checked' : ''}> Include tried</label>` : ''}
            ${!byDay ? '' : `<div class="seg" style="flex-wrap:wrap" role="tablist" aria-label="Show">${[['all', 'All', all.length], ['unmarked', 'Not marked', all.length - marked], ['marked', 'Marked', marked]].map(([id, l, c]) => `<button role="tab" aria-selected="${TODAY_UI.filter === id}" data-act="today-filter" data-f="${id}">${labelCount(l, c)}</button>`).join('')}</div>`}
            </div><div class="actions" style="margin-top:8px"><select class="input" data-change="today-kind" aria-label="Filter by kind" style="flex:1"><option value="">Any kind</option>${kinds.map(k => `<option value="${attr(k)}" ${TODAY_UI.kind === k ? 'selected' : ''}>${esc(classWord(k))}</option>`).join('')}</select>
            <select class="input" data-change="today-lang" aria-label="Filter by language" style="flex:1"><option value="">Any language</option>${langs.map(k => `<option ${TODAY_UI.lang === k ? 'selected' : ''}>${esc(k)}</option>`).join('')}</select>
          </div>
          ${signalControls('today', scope, TODAY_UI.signals)}
        </div>
        <div class="list-more">
          <button class="btn sm" data-act="today-prev" ${start ? '' : 'disabled'}>Previous</button>
          <span class="muted small" role="status">${list.length ? `${n(start + 1)}–${n(start + shown.length)} of ` : ''}${n(list.length)} results</span>
          <button class="btn sm" data-act="today-next" ${start + shown.length < list.length ? '' : 'disabled'}>Next</button>
        </div>
        ${checked.length ? `<div class="bulkbar" role="toolbar" aria-label="Selected finds"><span class="n">${checked.length} ticked</span>
          ${MARKS.map(m => `<button class="btn sm" data-act="today-bulk" data-m="${m.id}" ${m.axis === 'verdict' && checked.length > BULK_VERDICT_MAX ? `disabled title="${attr(BULK_VERDICT_WHY)}"` : ''}>${icon(m.icon)}${m.label}</button>`).join('')}
          <button class="btn sm" data-act="today-compare" ${checked.length < 2 || checked.length > 4 ? 'disabled title="Tick 2 to 4 finds to compare"' : ''}>${icon('compare')}Compare</button>
          <button class="btn sm" data-act="today-collect-sel">${icon('folderplus')}Add to collection</button>
          <button class="btn ghost sm" data-act="today-clear">Clear</button></div>`
          : `<div class="bulkbar"><span class="muted small" style="flex:1">Tick to mark, compare or collect.</span><button class="btn ghost sm" data-act="today-select-unmarked">Tick unreviewed on page</button></div>`}
        <div class="list-body" data-scroll="todaylist-${start}" role="listbox" aria-label="Finds">
          ${shown.length ? shown.map(f => `<div class="row tall" role="option" aria-selected="${f.full_name === TODAY_UI.sel}" data-act="today-sel" data-name="${attr(f.full_name)}" id="find-${f.pos}">
            <label class="check" title="Tick"><input type="checkbox" data-change="today-check" data-name="${attr(f.full_name)}" ${TODAY_UI.checked.has(f.full_name) ? 'checked' : ''} aria-label="Select ${attr(f.full_name)}"></label>
            <span class="rk">${f.pos}</span>
            <div class="main"><div class="t" data-peek="${attr(f.full_name)}">${esc(f.full_name)}</div><div class="d" data-clamp>${esc(f.description || '')}</div>${signalBadges(f)}</div>
            <div style="display:flex;flex-direction:column;align-items:flex-end;gap:2px"><span class="meta">${stackPoints(f)}</span><span class="meta">${f.stars != null ? n(f.stars) + ' stars' : ''}</span>${markBadges(f.full_name)}</div></div>`).join('')
            : `<p class="muted" style="padding:12px">${!all.length ? emptyView[view] || 'No discoveries in this view.' : 'No discoveries match these filters.'}
              ${all.length || (!byDay && (TODAY_UI.lang || TODAY_UI.kind)) ? '<button class="btn sm" data-act="today-reset">Clear filters</button>' : ''}</p>`}
        </div>
      </div>
      <div class="pane" data-scroll="todaypane-${attr(TODAY_UI.sel)}">${findPane(selected, list.length)}</div></div>`;
  },
};
function stackPoints(f) {
  return Number.isFinite(f.score) ? 'Score ' + f.score.toFixed(2) : '';
}
function findPane(row, total) {
  if (!row) return '<p class="muted">Pick a find on the left.</p>';
  const name = row.full_name, base = name.split('::')[0];
  const f = {...repo(base), ...row};
  const text = repoText(f);
  const hits = interestHits(text); const ideas = ideaMatches(text); const slug = mainSlug(f);
  const key = canonicalCompareKey(name);
  const inIdeas = allIdeas().filter(i => ideaEvidence(i).some(e => e.kind === 'repo' && evidenceKey(e) === key));
  return `<div class="pane-head"><div class="muted small">Find ${row.pos} of ${total} · First seen ${fdate(row.first)}${stackPoints(row) ? ' · ' + stackPoints(row) : ''}</div>
    ${Number.isFinite(row.original_score) ? `<div class="small ink2">Rescored with the current stack at scan time · saved score ${row.original_score.toFixed(2)}</div>` : ''}
    <h1 style="margin:2px 0 6px">${esc(f.full_name)}</h1>
    <p class="prose" style="margin:0">${esc(f.description || 'No description.')}</p>${signalBadges(f)}${lineageNotes(f)}${subjectSection(f)}</div>
  <div style="max-width:780px">
    ${markBar(name, true)}
    <p class="muted small" style="margin:0 0 16px">Keys 1 to 5 mark the selected find. ${esc(markWords(name))}.</p>
    ${noteEditor(name)}
    ${typeof closestMeaningSection === 'function' ? closestMeaningSection(base) : ''}
    ${deferralDetails(name)}${savedTradeoffs(name)}
    <div class="actions" style="margin-bottom:20px">
      ${routeButtons(name, true)}
      <button class="btn" data-act="add-idea" data-name="${attr(base)}">${icon('ideas')}Add to idea</button>
      <button class="btn" data-act="collect-repo" data-name="${attr(base)}">${icon('folderplus')}Add to collection</button>
      <button class="btn" data-act="ask-repo" data-name="${attr(name)}">${icon('agent')}Ask agent</button>
      ${slug ? `<a class="btn ghost" href="#/library/page/${encodeURIComponent(slug)}">${icon('library')}Open library page</a>` : ''}
      <a class="btn ghost" href="${attr(f.url || 'https://github.com/' + base)}" target="_blank" rel="noopener">${icon('external')}Open on GitHub</a></div>
    <section class="section"><h2 style="margin-bottom:6px">Why GitRadar picked it</h2>
      ${f.why ? `<p class="prose" style="margin:0 0 6px">${esc(f.why)}</p>` : ''}
      <p class="ink2" style="margin:0">${hits.length ? `It matches ${hits.length === 1 ? 'your interest' : hits.length + ' of your interests'}: ${hits.map(i => `<a href="#/interests/${encodeURIComponent(i.word)}">${esc(i.word)}</a>`).join(', ')}.` : 'It matches none of your interest words directly.'}</p>
      <p class="ink2" style="margin:6px 0 0">Kind ${tip('kind')}: ${esc(classWord(f.classification))}.</p>
      ${ideas.length ? `<p class="ink2" style="margin:6px 0 0">Shares words with your idea <a href="#/ideas/${ideas[0].i.id}">${esc(ideas[0].i.title)}</a>: "${esc(ideas[0].both.slice(0, 4).join('", "'))}".</p>` : ''}
      ${inIdeas.length ? `<p class="ink2" style="margin:6px 0 0">Already added to: ${inIdeas.map(i => `<a href="#/ideas/${i.id}/evidence">${esc(i.title)}</a>`).join(', ')}.</p>` : ''}</section>
    <section class="section"><h2 style="margin-bottom:8px">Facts</h2><dl class="facts">
      <dt>Stars</dt><dd>${n(f.stars)}</dd><dt>Forks</dt><dd>${n(f.forks)}</dd><dt>Language</dt><dd>${esc(f.language || 'unknown')}</dd>
      <dt>Created</dt><dd>${fdate(f.created)}</dd><dt>Last push</dt><dd>${fdate(f.pushed)}</dd><dt>Open issues</dt><dd>${n(f.issues)}</dd><dt>Licence</dt><dd>${esc(f.license || 'unknown')}</dd></dl>
      ${f.forks == null ? '<p class="muted small" style="margin:8px 0 0">Some details were not saved for this repo.</p>' : ''}</section>
    ${(f.topics || []).length ? `<section class="section"><h2 style="margin-bottom:8px">Topics</h2><div class="actions">${f.topics.map(t => `<span class="chip">${esc(t)}</span>`).join('')}</div></section>` : ''}
  </div>`;
}
function selectTodayFind(name, resetScope = false) {
  if (resetScope) AGENT.scope = null;
  const row = TODAY_UI.page.find(f => f.full_name === name);
  const body = $('.today .list-body');
  const pane = $('.today .pane');
  if (!row || !body || !pane) { TODAY_UI.sel = name; render(); return; }
  const prev = body.querySelector('.row[aria-selected=true]');
  if (prev) prev.setAttribute('aria-selected', 'false');
  TODAY_UI.sel = name;
  const next = document.getElementById('find-' + row.pos);
  if (next) next.setAttribute('aria-selected', 'true');
  hidePeek(); hideTip();
  pane.dataset.scroll = 'todaypane-' + name;
  pane.scrollTop = 0;
  pane.innerHTML = findPane(row, TODAY_UI.total);
  if (typeof FX !== 'undefined' && FX.scan) FX.scan(pane);
  renderAgent();
}
ACT['today-sel'] = el => selectTodayFind(el.dataset.name, true);
ACT.mark = el => { setMark(el.dataset.name, el.dataset.m); revealSelection(); };
ACT['today-filter'] = el => { TODAY_UI.filter = el.dataset.f; TODAY_UI.sel = null; render(); };
function changePage(direction) {
  const next = todayList()[TODAY_UI.page[0].pos - 1 + direction * TODAY_PAGE];
  if (next) { TODAY_UI.sel = next.full_name; render(); }
}
ACT['today-next'] = () => changePage(1);
ACT['today-prev'] = () => changePage(-1);
INP['today-search'] = (el, e) => {
  TODAY_UI.query = el.value;
  if (e) scheduleRender(); else render();
};
ACT['today-reset'] = () => { Object.assign(TODAY_UI, {signals: {}, sel: null, filter: 'all', kind: '', lang: '', query: ''}); render(); };
CHG['today-kind'] = el => { TODAY_UI.kind = el.value; render(); };
CHG['today-settled'] = el => { TODAY_UI.withSettled = el.checked; render(); };
CHG['today-tried'] = el => { TODAY_UI.withTried = el.checked; render(); };
CHG['today-lang'] = el => { TODAY_UI.lang = el.value; render(); };
CHG['today-day'] = el => {
  const q = new URLSearchParams({view: TODAY_UI.view});
  if (el.value) q.set('day', el.value);
  if (TODAY_UI.query) q.set('q', TODAY_UI.query);
  go('#/today?' + q);
};
CHG['today-check'] = el => { const nm = el.dataset.name; if (el.checked) TODAY_UI.checked.add(nm); else TODAY_UI.checked.delete(nm); render(); };
ACT['today-bulk'] = el => bulkMark([...TODAY_UI.checked], el.dataset.m);
ACT['today-compare'] = () => openCompare([...TODAY_UI.checked]);
ACT['today-collect-sel'] = () => openCollectPicker([...TODAY_UI.checked].map(x => ({kind: 'repo', id: x})));
ACT['today-clear'] = () => { TODAY_UI.checked.clear(); render(); };
ACT['today-select-unmarked'] = () => { TODAY_UI.page.filter(f => needsReview(f.full_name)).forEach(f => TODAY_UI.checked.add(f.full_name)); render(); };
ACT['add-idea'] = el => openIdeaPicker([el.dataset.name]);
ACT['collect-repo'] = el => openCollectPicker([{kind: 'repo', id: el.dataset.name}]);
ACT['ask-repo'] = el => { AGENT.scope = {kind: 'repo', id: el.dataset.name}; toggleAgent(true); };
PLACE_KEYDOWN.today = e => {
  const k = e.key.toLowerCase();
  if (['j', 'arrowdown', 'k', 'arrowup'].includes(k)) {
    const list = todayList(); const i = list.findIndex(f => f.full_name === TODAY_UI.sel);
    e.preventDefault(); const nx = list[i + (k === 'j' || k === 'arrowdown' ? 1 : -1)];
    if (nx) { selectTodayFind(nx.full_name); revealSelection(); }
  } else if (MARKS.some(m => m.key === k) && TODAY_UI.sel) {
    const mark = MARKS.find(m => m.key === k);
    // A Verdict key pressed twice still means that Verdict; the switches turn on and off.
    e.preventDefault(); setMark(TODAY_UI.sel, mark.id, {on: mark.axis === 'verdict'}); revealSelection();
  }
  else if (k === 'x' && TODAY_UI.sel) { if (TODAY_UI.checked.has(TODAY_UI.sel)) TODAY_UI.checked.delete(TODAY_UI.sel); else TODAY_UI.checked.add(TODAY_UI.sel); render(); }
  else if (k === 'd' && TODAY_UI.sel) { e.preventDefault(); openDeferDialog(TODAY_UI.sel); }
  else if (k === 'c') { openCompare([...TODAY_UI.checked]); }
  else if (k === 'a' && TODAY_UI.sel) { openIdeaPicker([TODAY_UI.sel]); }
  else if (k === ' ' && TODAY_UI.sel) { e.preventDefault(); const r = $('.today [aria-selected=true] .t'); if (r) { if (!$('#peek').hidden) hidePeek(); else showPeek(r, TODAY_UI.sel); } }
};
