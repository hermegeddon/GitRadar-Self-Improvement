/* The one store. Live data from GR_DATA; the owner's actions live in S and are saved by the server. */
/* A repo has one Verdict at most, and beside it three independent switches. Each mark sets one axis of
   the repo's record {name, verdict, want, tried, known, note, at}, the shape GitRadar keeps them in. */
const MARKS = [
  {id: 'useful', label: 'Useful', key: '1', icon: 'useful', axis: 'verdict', value: 'useful'},
  {id: 'notforme', label: 'Not for me', key: '2', icon: 'notforme', axis: 'verdict', value: 'irrelevant'},
  {id: 'want', label: 'Want to try', key: '3', icon: 'star', axis: 'want', value: true},
  {id: 'tried', label: 'Tried', key: '4', icon: 'tried', axis: 'tried', value: true},
  {id: 'known', label: 'Already known', key: '5', icon: 'known', axis: 'known', value: true},
];
const MARK = Object.fromEntries(MARKS.map(m => [m.id, m]));
const BLANK_MARKS = {verdict: null, want: false, tried: false, known: false, note: '', deferral: null};
D.actions = Array.isArray(D.actions) ? D.actions : [];
D.comparisons = Array.isArray(D.comparisons) ? D.comparisons : [];
const AXES = Object.keys(BLANK_MARKS);
const EFFECTS_MODES = ['auto', 'lite', 'full'];
const STATUSES = [
  {id: 'exploring', label: 'Exploring'}, {id: 'building', label: 'Building'},
  {id: 'parked', label: 'Parked'}, {id: 'dropped', label: 'Dropped'}];
const LIB_STATUSES = ['evaluated', 'monitoring', 'installed', 'extracted', 'forked', 'archived'];
const LIB_STATUS_WORD = {evaluated: 'Evaluated', monitoring: 'Watching', installed: 'Installed', extracted: 'Ideas taken', forked: 'Forked', archived: 'Archived'};
const RELS = [
  {id: 'exists', label: 'Already exists', q: 'Is someone already doing this?'},
  {id: 'build', label: 'Could build on', q: 'What could it be built from?'},
  {id: 'asking', label: 'People asking', q: 'Is anyone asking for it?'},
  {id: 'notes', label: 'Notes', q: 'Everything else worth knowing'},
];
const REL = Object.fromEntries(RELS.map(r => [r.id, r]));

function freshState() {
  return {
    marks: {}, ideaOrder: D.ideas.map(i => i.id), ideas: {}, lib: {}, collections: [], saved: [],
    interests: D.interests.map(i => ({word: i.word, level: i.level})),
    settings: {sources: Object.fromEntries(D.settings.sources.map(s => [s.id, s.on])),
      demand: Object.fromEntries(D.settings.demandSources.map(s => [s.id, s.on])), judge: true, runAt: '04:31',
      impressions: !!D.settings.learning.record_impressions, theme: 'dark', effects: 'auto', agentScopeOnly: true},
    notifRead: {}, tourDone: false, agent: [], checks: [], log: []
  };
}
/* The page is served by gitradar-studio.py. The owner's arrangement lives in the studio file on
   the server, marks live in GitRadar's marks file, interests and sources in GitRadar's settings:
   nothing is kept only in this browser. */
function api(method, path, body) {
  return fetch(path, {method, headers: {'Content-Type': 'application/json', 'X-GitRadar-Studio': window.GR_API.token},
    body: body === undefined ? undefined : JSON.stringify(body)})
    .then(r => r.json().catch(() => ({})).then(j => { if (!r.ok) throw Object.assign(new Error(j.error || ('HTTP ' + r.status)), {status: r.status}); return j; }));
}
function restoreError(error) {
  return error.status === 409 ? 'Cannot undo. A newer item already exists and has been kept.' : error.message;
}
let S = Object.assign(freshState(), (window.GR_STATE && window.GR_STATE.studio) || {});
/* What GitRadar itself holds always wins over anything remembered in the studio file. */
S.marks = Object.assign({}, D.marks || {});
S.interests = D.interests.map(i => ({word: i.word, level: i.level}));
S.settings.sources = Object.fromEntries(D.settings.sources.map(s => [s.id, s.on]));
S.settings.demand = Object.fromEntries(D.settings.demandSources.map(s => [s.id, s.on]));
S.settings.impressions = !!D.settings.learning.record_impressions;
if (!EFFECTS_MODES.includes(S.settings.effects)) S.settings.effects = 'auto';
delete S.newIdeas; delete S.libQueue;
S.agent = (S.agent || []).filter(m => !m.pending);
let saveTimer = null;
let SYNCED_MARKS = JSON.parse(JSON.stringify(S.marks));
const SYNCED_VERDICT_META = {...D.verdictMeta};
const RESTORE_VERDICT_META = new Map();
let SAVE_FAILED = false;
// Changes go out one at a time, one axis of one repo each, so an undo cannot overtake its mark and an
// answer can only settle the axis it was sent for. After each answer the wanted state is compared again.
let marking = false;
const NOTE_DRAFTS = new Map(); // notes typed but not saved, by repo
const AXIS_REV = new Map(); // a later edit can choose the same value as an earlier one
const MARK_FAILED = new Map(); // what the page does if a change cannot be saved, by repo and axis
window.addEventListener?.('beforeunload', e => {
  if (marking || NOTE_DRAFTS.size) { e.preventDefault(); e.returnValue = true; }
});
const DEFERRAL_FIELDS = ['until', 'on_activity', 'reason', 'baseline_pushed_at', 'baseline_activity_changed_at'];
function cloneDeferral(d) { return d ? {...d} : null; }
// Server timestamps are metadata. Only editable fields determine whether a save or undo is needed.
function sameAxisValue(axis, a, b) {
  if (axis !== 'deferral') return a === b;
  if (!a || !b) return !a && !b;
  return DEFERRAL_FIELDS.every(k => (a[k] ?? null) === (b[k] ?? null));
}
function axisOf(store, key, axis) { return store[key]?.[axis] ?? BLANK_MARKS[axis]; }
function setAxis(store, key, axis, value, extra = {}) {
  if (axis === 'deferral') value = cloneDeferral(value);
  const record = {...BLANK_MARKS, name: key, at: '', ...store[key], [axis]: value, ...extra};
  if (AXES.some(a => !sameAxisValue(a, record[a], BLANK_MARKS[a]))) store[key] = record; else delete store[key];
}
function setLocalAxis(key, axis, value, extra, onFail, restoreMeta) {
  if (axis === 'verdict') {
    if (value && restoreMeta?.verdict === value) RESTORE_VERDICT_META.set(key, restoreMeta);
    else RESTORE_VERDICT_META.delete(key);
  }
  const id = key + '|' + axis;
  const revision = (AXIS_REV.get(id) || 0) + 1;
  AXIS_REV.set(id, revision);
  if (onFail) MARK_FAILED.set(id, {revision, onFail}); else MARK_FAILED.delete(id);
  setAxis(S.marks, key, axis, value, extra);
  return revision;
}
function markRequest(name, axis, value) {
  if (axis === 'verdict') {
    const request = {name, verdict: value === 'irrelevant' ? 'notforme' : value};
    const meta = RESTORE_VERDICT_META.get(repoKey(name));
    if (meta && meta.verdict === value) request.verdict_meta = meta;
    return request;
  }
  if (axis === 'deferral') {
    const fields = [...DEFERRAL_FIELDS, 'created_at', 'updated_at'];
    return {name, deferral: value && Object.fromEntries(fields.filter(k => k in value).map(k => [k, value[k]]))};
  }
  if (axis === 'note') return {name, note: value};
  return {name, toggle: axis, value};
}
/* The server's record wins on every axis except those changed here since the request went out. */
function reconcile(key, sentAxis, sent, record) {
  for (const axis of AXES) {
    const unchangedHere = sameAxisValue(axis, axisOf(S.marks, key, axis), axis === sentAxis ? sent : axisOf(SYNCED_MARKS, key, axis));
    setAxis(SYNCED_MARKS, key, axis, record[axis], {name: record.name, at: record.at});
    if (unchangedHere) setAxis(S.marks, key, axis, record[axis], {at: record.at});
  }
}
function nextUnsaved() {
  // Save the replacement before clearing the original, in either direction.
  const deferred = new Set();
  const keys = new Set([...Object.keys(S.marks), ...Object.keys(SYNCED_MARKS)]);
  for (const canonical of new Set([...keys].map(canonicalMarkKey))) {
    const aliases = keyAliases(canonical);
    if (!aliases.length) continue;
    for (const axis of AXES) {
      const wanted = axisOf(S.marks, canonical, axis);
      if (sameAxisValue(axis, wanted, axisOf(SYNCED_MARKS, canonical, axis))) continue;
      const restoringAlias = sameAxisValue(axis, wanted, BLANK_MARKS[axis]) && aliases.some(alias => {
        const restored = axisOf(S.marks, alias, axis);
        return !sameAxisValue(axis, restored, BLANK_MARKS[axis]) && !sameAxisValue(axis, restored, axisOf(SYNCED_MARKS, alias, axis));
      });
      if (restoringAlias) {
        deferred.add(canonical + '|' + axis);
      } else {
        for (const alias of aliases) deferred.add(alias + '|' + axis);
      }
    }
  }
  for (const key of keys) {
    const axis = AXES.find(a => !deferred.has(key + '|' + a) && !sameAxisValue(a, axisOf(S.marks, key, a), axisOf(SYNCED_MARKS, key, a)));
    if (axis) return {key, axis};
  }
  return null;
}
async function syncMarks() {
  const change = marking ? null : nextUnsaved();
  if (!change) return;
  const {key, axis} = change;
  const name = (S.marks[key] || SYNCED_MARKS[key]).name || key;
  const sent = axisOf(S.marks, key, axis);
  const id = key + '|' + axis;
  const revision = AXIS_REV.get(id);
  const failure = MARK_FAILED.get(id);
  MARK_FAILED.delete(id);
  marking = true;
  try {
    const res = await api('POST', '/api/mark', markRequest(name, axis, sent));
    reconcile(key, axis, sent, res.record);
    if (res.verdict_meta) SYNCED_VERDICT_META[key] = res.verdict_meta;
    else delete SYNCED_VERDICT_META[key];
    if (axis === 'verdict' && AXIS_REV.get(id) === revision) RESTORE_VERDICT_META.delete(key);
    D.realMarks = res.summary;
  } catch (e) {
    // A newer change on this axis stays wanted and is sent next; otherwise go back to what is saved.
    if (AXIS_REV.get(id) === revision) {
      setLocalAxis(key, axis, axisOf(SYNCED_MARKS, key, axis), {at: SYNCED_MARKS[key]?.at || ''});
      if (failure && failure.revision === revision) failure.onFail(sent);
      render();
    }
    toast(`Could not save the ${axis === 'note' ? 'note' : 'mark'} on ${name}: ${e.message}`, null);
  } finally {
    marking = false;
    syncMarks();
    if (!marking) render();
  }
}
function arrangement() {
  const keep = Object.assign({}, S);
  ['marks', 'interests'].forEach(k => delete keep[k]);
  keep.settings = {theme: S.settings.theme, effects: S.settings.effects, agentScopeOnly: S.settings.agentScopeOnly};
  return keep;
}
function saveNow() {
  return api('PUT', '/api/state', arrangement()).then(() => { if (SAVE_FAILED) { SAVE_FAILED = false; toast('Saved again', null); } })
    .catch(e => { SAVE_FAILED = true; toast('Could not save your changes: ' + e.message, null); });
}
function save() { clearTimeout(saveTimer); syncMarks(); saveTimer = setTimeout(saveNow, 300); }
/* A change to GitRadar's own settings: written (with a backup) before the page shows it as done. */
function putSettings(changes, done, undo) {
  return api('PUT', '/api/settings', {changes}).then(() => { if (done) done(); render(); })
    .catch(e => { if (undo) undo(); toast('Not saved: ' + e.message, null); render(); });
}
function resetAll() { const keep = {marks: S.marks, interests: S.interests, settings: S.settings}; S = Object.assign(freshState(), keep); S.tourDone = true; save(); }

/* ---- one word per concept, no private names: tidy the shown text once, at load ---- */
(function tidyData() {
  const src = s => String(s || '').replace(/Today's radar/g, "Today's finds").replace(/earlier radar finds/g, 'earlier finds').replace(/earlier radar lists/g, 'earlier daily lists');
  Object.values(D.finds).forEach(list => list.forEach(f => { f.why = publicText(f.why); f.description = publicText(f.description); }));
  D.library.forEach(p => { p.why = publicText(p.why); p.desc = publicText(p.desc); });
  D.ideas.forEach(i => (i.evidence || []).forEach(e => { e.source = src(e.source); e.why = publicText(e.why); }));
})();
/* Where an idea's evidence came from, in words, so the banner never contradicts the list. */
function evidenceOrigins(i) {
  const ev = ideaEvidence(i); const c = {brief: 0, finds: 0, check: 0, you: 0};
  ev.forEach(e => { const s = e.source || ''; if (e.added) c.you++; else if (/^Idea check/.test(s)) c.check++; else if (/^Today's finds/.test(s)) c.finds++; else c.brief++; });
  return c;
}

/* The learner, not the number of clicks, determines eligibility. */
function marksTotal() { return D.realMarks?.learning?.usable ?? null; }
function marksMeter() {
  const p = D.realMarks?.learning;
  if (!p) return '<div class="small ink2">Learning progress unavailable</div>';
  const need = D.settings.learning.min_marks || 100;
  const reasons = {marks: 'more qualifying marks needed', classes: 'more balance needed',
    slice: 'not enough held-out examples', bulk: 'bulk marks detected'};
  const state = p.ready ? 'Ready to train' : 'Not ready: ' + p.reasons.map(k => reasons[k]).join(', ');
  return `<div class="meter" role="img" aria-label="${p.usable} of ${need} qualifying marks"><i style="width:${Math.min(100, 100 * p.usable / need)}%"></i></div>
    <div class="small ink2">${p.usable} of ${need} qualifying marks · ${state}.</div>
    <div class="small ink2">Useful: ${p.useful} · Not for me: ${p.not_useful} · Minimum ${p.min_each_class} each.</div>`;
}

/* ---- undo ---- */
const UNDO = [];
function doAction(label, apply, revert, opts = {}) {
  apply(); save();
  const entry = {label, revert}; UNDO.push(entry);
  toast(label, opts.noUndo ? null : () => runUndo(entry));
  render();
}
/* A revert returns false when what it would take back has changed since, and then nothing is written. */
function runUndo(entry) {
  const index = UNDO.indexOf(entry);
  if (index < 0) return;
  UNDO.splice(index, 1);
  const undone = entry.revert() !== false;
  if (undone) save();
  render();
  toast((undone ? 'Undone: ' : 'Not undone, it has changed since: ') + entry.label.toLowerCase(), null);
}
function undoLast() { if (UNDO.length) runUndo(UNDO[UNDO.length - 1]); else toast('Nothing to undo', null); }
function logEvent(text, ideaId) { S.log.unshift({at: new Date().toISOString(), text, ideaId}); if (S.log.length > 200) S.log.pop(); }

/* ---- repos: one record per GitHub repo, joined from finds and library pages ---- */
const REPOS = new Map();
const PAGE_BY_KEY = new Map();
const aliasToCanonical = new Map();
for (const [name, aliases] of Object.entries(D.renamedAliases || {})) {
  for (const alias of aliases) aliasToCanonical.set(alias, name);
}
function repoKey(name) { return String(name || '').toLowerCase(); }
function repoBaseKey(name) { return repoKey(name).split('::')[0]; }
function splitSubjectKey(name) {
  const base = repoBaseKey(name);
  return {base, sub: repoKey(name).slice(base.length)};
}
function canonicalMarkKey(name) {
  const {base, sub} = splitSubjectKey(name);
  return (aliasToCanonical.get(base) || base) + sub;
}
function keyAliases(key) {
  const {base, sub} = splitSubjectKey(key);
  return (D.renamedAliases?.[base] || []).map(alias => alias + sub);
}
function isQuarantined(row) { return row.lineage_kind === 'suspected_impersonator'; }
function mergeReplacements(target, row) {
  if (!row.replaced_repos?.length) return;
  const items = new Map((target.replaced_repos || []).map(item => [repoKey(item.full_name), item]));
  for (const item of row.replaced_repos) items.set(repoKey(item.full_name), item);
  target.replaced_repos = [...items.values()];
}
const LINEAGE_FIELDS = ['lineage_kind', 'canonical_repo', 'canonical_display_name', 'parent_repo',
  'parent_display_name', 'parent_stars', 'fork_count', 'post_fork_commit_days'];
const POLLED_FIELDS = ['vitality_tier', 'vitality_stale', 'days_since_last_commit', 'last_commit_date',
  'commit_days_14d', 'relevance_score', 'readiness_score', 'star_farm_penalty', 'platform_fit', 'buy_in',
  'caution_flags', 'activity_kind', 'activity_changed_at', 'pitch_similarity', 'weekly_activity',
  'signal_pushed_at', 'head_sha', 'is_archived', 'has_license', 'license_spdx', 'test_count', 'commit_count',
  'hook', 'doubt', 'saturated', 'execution_doubt'];
const SIGNAL_FIELDS = [...POLLED_FIELDS, 'install_status', 'install_source', 'subjects', 'repo_relations',
  'subjects_count', 'rubric_total', 'rubric_reads', 'rubric_anchor_drift', 'rubric_novelty',
  'rubric_utility', 'rubric_craft', 'rubric_fit'];
function copySignals(target, row) {
  mergeReplacements(target, row);
  for (const key of LINEAGE_FIELDS) {
    if (row[key] != null || target[key] == null) target[key] = row[key];
  }
  for (const key of SIGNAL_FIELDS) target[key] = row[key];
}
function indexLibraryPage(p) {
  for (const value of [p.slug, p.title, p.repo]) {
    const key = repoKey(value);
    if (!key) continue;
    let list = PAGE_BY_KEY.get(key);
    if (!list) { list = []; PAGE_BY_KEY.set(key, list); }
    if (!list.includes(p)) list.push(p);
  }
}
function addLibraryPage(p) {
  /* A library page: registered once, from the loaded set at start or from a full-library search later. */
  if (PAGES) {
    const stored = PAGES.get(p.slug);
    const title = stored?.title, repo = stored?.repo;
    if (stored) Object.assign(stored, p);
    else { PAGES.set(p.slug, p); D.library.push(p); }
    if (stored && (stored.title !== title || stored.repo !== repo)) {
      // Drop obsolete keys and keep duplicate matches in library order.
      PAGE_BY_KEY.clear();
      D.library.forEach(indexLibraryPage);
    } else indexLibraryPage(stored || p);
  }
  if (!p.repo) return;
  const name = repoKey(p.title) === repoKey(p.repo) ? p.title : p.repo;
  const k = repoKey(name);
  const r = REPOS.get(k) || {full_name: name, libSlugs: [], findDays: []};
  copySignals(r, p);
  r.summary_source = p.summary_source; r.has_research = p.has_research;
  if (!r.libSlugs.includes(p.slug)) r.libSlugs.push(p.slug);
  if (!r.description && p.desc) { r.description = p.desc; r.descriptionFromPage = true; }
  if (r.stars == null && p.stars != null) r.stars = p.stars;
  r.language = r.language || p.language; r.classification = r.classification || p.classification;
  if (p.why && !r.libraryWhy) r.libraryWhy = p.why;
  r.why = r.why || p.why; r.url = r.url || p.url;
  REPOS.set(k, r);
}
var PAGES = null;
(function indexRepos() {
  for (const [day, list] of Object.entries(D.finds)) {
    list.forEach((f, i) => {
      const k = repoKey(f.full_name);
      const r = REPOS.get(k) || {full_name: f.full_name, libSlugs: [], findDays: []};
      copySignals(r, f);
      if (!r.findDays.includes(day)) r.findDays.push(day);
      for (const key of ['description', 'stars', 'forks', 'language', 'topics', 'created', 'pushed', 'issues', 'license', 'classification', 'score', 'why', 'why_enriched', 'judge_model']) {
        if (r[key] == null && f[key] != null) r[key] = f[key];
      }
      r.url = r.url || f.html_url;
      REPOS.set(k, r);
    });
  }
  D.library.forEach(addLibraryPage);
})();
PAGES = new Map(D.library.map(p => [p.slug, p]));
D.library.forEach(indexLibraryPage);
function repo(name) { return REPOS.get(repoBaseKey(name)); }
function pageState(slug) { return S.lib[slug] || (S.lib[slug] = {}); }
function pageTags(p) { return (S.lib[p.slug] && S.lib[p.slug].tags) || p.tags; }
function pageStatus(p) { return (S.lib[p.slug] && S.lib[p.slug].status) || p.status || 'evaluated'; }
function pageMerged(p) { return S.lib[p.slug] && S.lib[p.slug].merged; }
function livePages() { return D.library.filter(p => !pageMerged(p)); }
function dupPairs() { return D.duplicates.filter(pair => pair.every(s => PAGES.has(s) && !pageMerged(PAGES.get(s)))); }
function libraryTotal() { return D.libraryTotal - D.library.filter(pageMerged).length; }
function mainSlug(r) { return (r.libSlugs || []).find(s => !pageMerged(PAGES.get(s))) || null; }
function pageToRecord(p) {
  const rec = {full_name: p.title, description: p.desc || '', stars: p.stars, language: p.language,
    classification: p.classification, created: p.created, pushed: null, why: p.why, url: p.url || '',
    summary_source: p.summary_source, has_research: p.has_research, libraryWhy: p.why,
    topics: [], libSlugs: [p.slug], findDays: [], noRepo: !p.repo};
  copySignals(rec, p);
  return rec;
}
function findPage(id) {
  const exact = PAGES.get(id);
  if (exact && !pageMerged(exact)) return exact;
  const key = repoKey(id);
  if (!key) return null;
  const list = PAGE_BY_KEY.get(key);
  return list?.find(p => !pageMerged(p)) || exact || list?.[0] || null;
}
function repoOrPage(id) {
  const r = repo(id);
  if (r) return r;
  const page = findPage(id);
  return page ? (page.repo && repo(page.repo)) || pageToRecord(page) : null;
}
function recordId(r) { return r.unresolved ? r.rawId : r.noRepo ? r.libSlugs[0] : r.full_name; }
function repoItemKey(id) {
  const r = repo(id);
  if (r) return repoKey(r.full_name);
  const p = findPage(id);
  if (!p) return repoKey(id);
  return p.repo ? repoKey(p.repo) : 'page:' + repoKey(p.slug);
}
function canonicalCompareKey(id) {
  const key = repoItemKey(String(id).replace(/^page:/i, ''));
  return aliasToCanonical.get(key) || key;
}
function hasSignalData(row) {
  return row != null && typeof row === 'object'
    && (POLLED_FIELDS.some(key => row[key] != null) || LINEAGE_FIELDS.some(key => row[key] != null));
}
function latestAliasSignals(signals, key, canon) {
  let latest = null;
  for (const alias of new Set([key, ...(D.renamedAliases?.[canon] || [])])) {
    const row = signals[alias];
    if (!hasSignalData(row)) continue;
    const pushed = row.signal_pushed_at;
    if (!latest || (pushed && !latest.signal_pushed_at) || newerStamp(pushed, latest.signal_pushed_at)) latest = row;
  }
  return latest;
}
function deferredSignalRow(name, forTarget = null) {
  const key = repoBaseKey(name), canon = aliasToCanonical.get(key) || key;
  const signals = D.deferredSignals || {}, target = repoBaseKey(forTarget || canon);
  const own = signals[target];
  const raw = hasSignalData(signals[canon]) ? signals[canon] : latestAliasSignals(signals, key, canon);
  if (!raw) return signals[canon] || signals[key] || null;
  if (raw === own) return raw;

  // Inventory and move labels describe the requested name even when its readings came from another name.
  const row = {...raw, install_status: own?.install_status ?? raw.install_status,
    install_source: own?.install_source ?? raw.install_source};
  if (target !== canon) return {...row, full_name: forTarget, lineage_kind: 'renamed_or_transferred',
    canonical_repo: own?.canonical_repo || canon,
    canonical_display_name: own?.canonical_display_name || raw.full_name || canon};
  if (raw.lineage_kind !== 'renamed_or_transferred') return row;

  const display = raw.canonical_display_name;
  return {...row, full_name: repoKey(display) === canon ? display : canon,
    lineage_kind: 'canonical', canonical_repo: null, canonical_display_name: null};
}
function markedOrWatchedRepo(id) {
  if (typeof id !== 'string' || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(id)) return null;
  const signals = deferredSignalRow(id, id);
  const marks = marksOf(id);
  if (!signals && !AXES.some(axis => marks[axis])) return null;
  const rec = {full_name: signals?.full_name || marks.name || id, description: '', libSlugs: [], findDays: []};
  if (signals) copySignals(rec, signals);
  return rec;
}
function compareRecord(id) {
  const key = canonicalCompareKey(id);
  const found = repoOrPage(key.replace(/^page:/, '')) || repoOrPage(id);
  if (found || key.startsWith('page:')) return found;
  const watched = markedOrWatchedRepo(key) || markedOrWatchedRepo(id);
  const mapped = typeof landscapeRecord === 'function' && landscapeRecord(key);
  if (!mapped) return watched;
  if (!watched) return mapped;
  return {...mapped, ...watched, description: watched.description || mapped.description};
}
function subjectRecord(name) {
  const canonical = canonicalMarkKey(name);
  const {base, sub} = splitSubjectKey(canonical);
  const parent = repo(base) || compareRecord(base) ||
    {full_name: base, libSlugs: [], findDays: [], ...deferredSignalRow(base, base)};
  const original = repoKey(name);
  const subject = parent.subjects?.find(row => {
    const key = repoKey(row.subject_key);
    return key === canonical || key === original;
  });
  const parentName = parent.full_name.split('::')[0];
  return {...parent, full_name: parentName + sub, description: subject?.description || parent.description || '',
    url: parent.url || 'https://github.com/' + parentName, first: firstSeen.get(base)};
}
function comparisonsFor(id) {
  const key = canonicalCompareKey(id);
  return D.comparisons.filter(c => c.repos.some(item => canonicalCompareKey(item) === key));
}
function sameCollectionItem(aKind, aId, bKind, bId) {
  return aKind === bKind && (aKind === 'repo' ? repoItemKey(aId) === repoItemKey(bId) : aId === bId);
}
function repoHref(name) {
  const r = repoKey(name).includes('::') ? subjectRecord(name) : repoOrPage(name) || compareRecord(name);
  if (!r) return '#/library';
  const s = mainSlug(r) || (r.noRepo && r.libSlugs[0]);
  return s ? '#/library/page/' + encodeURIComponent(s) : '#/library/repo/' + r.full_name.split('::')[0].split('/').map(encodeURIComponent).join('/');
}
function marksOf(name) {
  const key = repoKey(name);
  const aliases = keyAliases(key);
  if (!aliases.length) return S.marks[key] || BLANK_MARKS;
  const merged = {...BLANK_MARKS, name, ...S.marks[key]};
  for (const alias of aliases) {
    const record = S.marks[alias];
    if (!record) continue;
    for (const axis of AXES) {
      if (sameAxisValue(axis, merged[axis], BLANK_MARKS[axis]) && record[axis] !== undefined) merged[axis] = record[axis];
    }
  }
  return merged;
}
function isMarked(name, mark) { return marksOf(name)[mark.axis] === mark.value; }
function activeMarks(name) { return MARKS.filter(m => isMarked(name, m)); }
/* The repo's record when it has any mark, else null; a note on its own is not a mark. */
function markOf(name) { return activeMarks(name).length ? marksOf(name) : null; }
function markWords(name) { return activeMarks(name).map(m => m.label).join(', ') || 'Not marked'; }
function newerStamp(current, reference) {
  if (!current || !reference || typeof current !== 'string' || typeof reference !== 'string') return false;
  if (current.length === 10 || reference.length === 10) return current.slice(0, 10) > reference.slice(0, 10);
  const utc = stamp => {
    const ms = Date.parse(/(Z|[+-]\d\d:?\d\d)$/i.test(stamp) ? stamp : stamp + 'Z');
    const fraction = (stamp.match(/\.(\d+)/)?.[1] || '').padEnd(6, '0');
    return Number.isNaN(ms) ? -Infinity : ms * 1000 + Number(fraction.slice(3, 6));
  };
  return utc(current) > utc(reference);
}
function laterStamp(first, second) {
  if (!first || !second) return first || second;
  return newerStamp(first, second) ? first : second;
}
function evaluateDeferral(deferral, row = {}, today = D.now || D.today) {
  if (!deferral) return null;
  const start = deferral.updated_at || deferral.created_at;
  const pushed = row?.signal_pushed_at || row?.pushed_at || row?.pushed;
  const basePushed = deferral.baseline_pushed_at;
  const pushRef = laterStamp(basePushed, start);
  const actRef = laterStamp(deferral.baseline_activity_changed_at, start);
  const freshPush = newerStamp(pushed, pushRef);
  const activityIsPostWatch = newerStamp(row?.activity_changed_at, actRef)
    && (freshPush || !pushed || (!!basePushed && !newerStamp(pushed, basePushed)));
  const weekly = row?.weekly_activity || {};
  const reasons = [];
  if (deferral.until && today.slice(0, 10) >= deferral.until) reasons.push('date_reached');
  if (deferral.on_activity === 'any_push') {
    if (freshPush || activityIsPostWatch || newerStamp(weekly.pushed_at, pushRef)) reasons.push('new_activity');
  } else if (deferral.on_activity === 'substantive_update') {
    const dailyDue = row?.activity_kind === 'substantive_update' && activityIsPostWatch;
    const weeklyDue = !row?.activity_changed_at && weekly.activity_kind === 'substantive_update'
      && newerStamp(weekly.pushed_at, pushRef);
    if (dailyDue || weeklyDue) reasons.push('substantive_update');
  }
  return {...deferral, state: reasons.length ? 'due' : 'active', reasons};
}
function deferralOf(name) {
  const key = repoBaseKey(name);
  const row = repo(key) || repo(aliasToCanonical.get(key)) || deferredSignalRow(key);
  return evaluateDeferral(marksOf(name).deferral, row);
}
function deferralLabel(d) {
  if (d.state === 'due') return 'Due for review';
  return d.until ? 'Deferred until ' + d.until : 'Watching for activity';
}
function deferralChip(name) {
  const d = deferralOf(name);
  return d ? `<span class="chip defer-chip ${d.state}" title="${attr(d.reason || '')}">${esc(deferralLabel(d))}</span>` : '';
}
function markBadges(name) {
  return activeMarks(name).map(m => `<span class="mark-word ${m.id}">${icon(m.icon)}${m.label}</span>`).join('') + deferralChip(name);
}
function needsReview(name) {
  const r = marksOf(name);
  return !r.verdict && !r.known && deferralOf(name)?.state !== 'active';
}

/* ---- ideas ---- */
function ideaState(id) { return S.ideas[id] || (S.ideas[id] = {}); }
function allIdeas() { return D.ideas; }
function idea(id) { return allIdeas().find(i => i.id === id); }
function ideasOrdered() {
  const all = allIdeas(); const order = S.ideaOrder.filter(id => all.some(i => i.id === id));
  all.forEach(i => { if (!order.includes(i.id)) order.push(i.id); });
  S.ideaOrder = order; return order.map(id => all.find(i => i.id === id));
}
function ideaRank(id) { return ideasOrdered().findIndex(i => i.id === id) + 1; }
function ideaStatus(i) { return (S.ideas[i.id] && S.ideas[i.id].status) || i.status || 'exploring'; }
function evidenceTarget(e) { return e.page ? 'page:' + e.page : e.name; }
function evidenceKey(e) { return canonicalCompareKey(evidenceTarget(e)); }
function recordEvidenceKey(r) { return canonicalCompareKey(r.noRepo ? 'page:' + r.libSlugs[0] : recordId(r)); }
function ideaEvidence(i) {
  const st = S.ideas[i.id] || {};
  return (i.evidence || []).concat((st.added || []).map(a => ({...a, added: true})));
}
function ideaTasks(i) {
  const st = ideaState(i.id);
  if (!st.tasks) st.tasks = (i.milestones || []).map((m, k) => ({id: i.id + '-m' + k, text: m.what, when: m.when, done: false, fromBrief: true}));
  return st.tasks;
}
function ideaChecked(i) { return i.checked || S.checks.some(c => c.ideaId === i.id); }
function needsAttention(i) {
  const reasons = [];
  if (!ideaChecked(i)) reasons.push('No idea check yet');
  if (ideaStatus(i) === 'exploring' && !ideaTasks(i).some(t => t.done)) reasons.push('No plan steps done');
  return reasons;
}
/* When the idea last changed: your own latest change, else the date its brief was prepared. */
function ideaTouched(i) {
  const mine = S.log.find(x => x.ideaId === i.id);
  if (mine) return fdate(mine.at.slice(0, 10)) + ' at ' + new Date(mine.at).toTimeString().slice(0, 5);
  return i.prepared || (i.created ? fdate(i.created.slice(0, 10)) : 'unknown');
}
function ideaNext(i) {
  const t = ideaTasks(i).find(x => !x.done);
  if (t) return t.text;
  return ideaChecked(i) ? 'Add the first plan step' : 'Run an idea check';
}

/* ---- collections ---- */
function collection(id) { return S.collections.find(c => c.id === id); }
function inCollections(kind, id) { return S.collections.filter(c => c.items.some(it => sameCollectionItem(it.kind, it.id, kind, id))); }

/* ---- notifications: built from real events in the data ---- */
function notifications() {
  const run = D.runs[D.runs.length - 1];
  const ref = D.refreshes[D.refreshes.length - 1];
  const list = [];
  const due = deferredRows(false).filter(r => deferralOf(r.full_name).state === 'due');
  if (due.length) list.push({id: 'due-' + due.map(r => r.full_name).join(','), icon: 'warn', t: 'Due for review',
    d: plural(due.length, 'deferred repo') + ' ready to review.', href: '#/today?view=deferred', when: fdate(D.now || D.today)});
  if (run && run.state !== 'missing') list.push({id: 'run-' + run.date, icon: run.state === 'ok' ? 'ok' : 'warn', t: run.state === 'ok' ? `Today's run finished at ${run.finished || run.time}` : `Today's run ${run.state === 'partial' ? 'finished part-way' : 'left no list'}`, d: `${n(run.listed || 0)} repos listed, ${(D.finds[D.today] || []).length} picked for you.`, href: '#/today', when: fdate(run.date)});
  if (ref) list.push({id: 'ref-' + ref.date, icon: 'library', t: ref.state === 'skipped' ? `Library refresh skipped on ${fdate(ref.date)}` : `Library refreshed: ${ref.added} repos added`, d: ref.state === 'skipped' ? (ref.note || 'GitRadar produced no repo list that day.') : (ref.stamp ? `Index stamped ${ref.stamp}.` : 'From the morning run.'), href: '#/activity/library', when: fdate(ref.date)});
  if (D.check) list.push({id: 'check-' + D.check.date + '-' + D.check.idea.length, icon: D.check.lanes.every(laneComplete) ? 'ok' : 'warn', t: `Idea check finished, ${D.check.lanes.filter(laneRan).length} of ${D.check.lanes.length} parts ran`, d: `${D.check.idea.slice(0, 60)}: ${D.check.found.exists} repos already exist, ${D.check.asking.people} people asking.`, href: D.check.ideaId ? '#/ideas/' + D.check.ideaId + '/evidence' : '#/activity', when: fdate(D.check.date)});
  if (D.score && D.score.latest != null) list.push({id: 'score-' + D.score.latest + '-' + D.score.outOf, icon: 'activity', t: `Weekly score: ${D.score.latest} of ${D.score.outOf}`, d: `In a test of ${D.score.outOf} ideas the search found a known answer for ${D.score.latest}; the target is ${D.score.pass_}.`, href: '#/activity/scores', when: 'This week'});
  if (dupPairs().length) list.push({id: 'dups-' + dupPairs().length, icon: 'merge', t: `${dupPairs().length} repos have two library pages`, d: 'Same repo, names differ only in capitals.', href: '#/library?dups=1', when: fdate(D.today)});
  return list;
}
function unreadCount() { return notifications().filter(x => !S.notifRead[x.id]).length; }
