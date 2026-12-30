// Run with node tests/discovery.cjs. No DOM, server, or provider access.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const latest = '2026-04-03', middle = '2026-04-02', first = '2026-03-10';
const row = (full_name, score = 1, language) => ({full_name, score, language});
const history = {
  [middle]: [row('b/middle')],
  [first]: [row('a/old'), row('c/gone')],
  [latest]: [row('A/OLD', 100), row('d/new'), row('D/New')],
};
const record = (name, marks) => ({name, verdict: null, want: false, tried: false, known: false, note: '', deferral: null, at: '', ...marks});
// With an api, changes are really sent to it; without one, saving does nothing.
function app(finds = history, {api, marks = {}, verdictMeta = {}, library = [], renamedAliases = {}, deferredSignals = {}} = {}) {
  const window = {GR_ICONS: {}, addEventListener() {}, GR_DATA: {finds, today: latest, runs: [{}],
    refreshes: [], duplicates: [], score: {}, interests: [], ideas: [], library: [], libraryTotal: 0,
    settings: {sources: [], demandSources: [], learning: {}}}};
  window.GR_DATA.library = library;
  window.GR_DATA.verdictMeta = verdictMeta;
  window.GR_DATA.deferredSignals = deferredSignals;
  window.GR_DATA.renamedAliases = renamedAliases;
  window.GR_DATA.marks = Object.fromEntries(Object.entries(marks).map(([name, m]) => [name, record(name, m)]));
  const toasts = [];
  const ctx = vm.createContext({window, URLSearchParams, stubApi: api, toasts, document: {addEventListener() {}, querySelector() {return null;}}});
  for (const file of ['00-util', '01-store', '02-shell', '03-layers', '04-agent', '05-check', '09-signals', '10-home', '11-today', '12-ideas', '13-library', '14-search-collections', '15-interests-activity-settings', '16-map']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../studio/web/js', file + '.js'), 'utf8'), ctx);
  }
  return vm.runInContext(`
    toast = (text, undo) => toasts.push({text, undo});
    save = stubApi ? syncMarks : () => {};
    if (stubApi) api = stubApi;
    let html, href, modal, modalChange, boxes = [];
    openModal = content => {
      modal = content;
      return {addEventListener(type, fn) { if (type === 'change') modalChange = fn; },
        querySelector() {return null;}, querySelectorAll() {return boxes;}};
    };
    go = hash => href = hash;
    showPeek = (el, id) => id;
    render = () => html = VIEWS.today.render(ROUTE);
    ({open(query='') { ROUTE = {place:'today', q:new URLSearchParams(query)}; render(); },
      act(id, dataset={}) { ACT['today-' + id]({dataset}); },
      key(key) { PLACE_KEYDOWN.today({key, preventDefault() {}}); },
      input(id, dataset, value) { INP[id]({dataset, value}); },
      submit(id, dataset, value) { SUB[id]({dataset, querySelector: () => ({value})}); },
      go(place, ...parts) { ROUTE = {place, parts, q: new URLSearchParams()}; html = VIEWS[place].render(ROUTE); },
      marks(name) { return marksOf(name); }, toasts, undoLast, agentContext,
      D, LANDSCAPE, PLACE_KEYS, indexLandscape, closestMeaningSection, besideUseful, nearTwins,
      visibleDreams, routeScope, SYNCED_MARKS, NOTE_DRAFTS, evaluateDeferral, sameAxisValue, changeMarks, comparisonsFor, notifications,
      get href() { return href; }, get html() { return html; }, get sel() { return TODAY_UI.sel; },
      get modal() { return modal; },
      changeChoice(form, id) { modalChange({target: {form, id}}); },
      saveComparison(form) { return SUB['cmp-save'](form); },
      chooseCollection(value, checked) { boxes = [{value, checked}]; ACT['col-save'](); },
      chooseIdea(names, id) {
        openIdeaPicker(names);
        const query = document.querySelector;
        document.querySelector = s => s === 'input[name=idea]:checked' ? {value:id} : s === '#rel-pick' ? {value:'build'} : null;
        try { ACT['idea-add'](); } finally { document.querySelector = query; }
      },
      UNDO, evName, ideaMap, mapOpen, addSpike, compareRecord, markedOrWatchedRepo, deferredRows, deferralOf,
      repo, repoHref, repoItemKey, findPage, addLibraryPage, inCollections, collectionPage, searchAll, SEARCH_UI, LIB_UI,
      openCompare, openCollectPicker, agentActs, peekHtml, ACT, CHG, INP, S, placeCount, VIEWS,
      window, effectiveEffects, setEffects, arrangement, queueCount, sanityReportHtml})`, ctx);
}
const names = a => Array.from(a.html.matchAll(/data-act="today-sel" data-name="([^"]+)/g), m => m[1]);
{
  const first = {slug: 'notes-a', title: 'Notes'};
  const second = {slug: 'notes-b', title: 'Notes'};
  const exact = {slug: 'notes', title: 'Tool', repo: 'Owner/Tool'};
  const a = app(history, {library: [first, second, exact]});
  assert.equal(a.findPage('notes'), exact);
  assert.equal(a.findPage('NOTES'), first);
  assert.equal(a.findPage('NOTES-B'), second);
  assert.equal(a.findPage('owner/TOOL'), exact);
  assert.equal(a.findPage(''), null);
  a.S.lib.notes = {merged: first.slug};
  assert.equal(a.findPage('notes'), first);
  a.S.lib[first.slug] = {merged: second.slug};
  assert.equal(a.findPage('notes'), second);
  assert.equal(a.findPage(first.slug), first);
  delete a.S.lib[first.slug].merged;
  assert.equal(a.findPage('notes'), first);
  delete a.S.lib.notes.merged;
  assert.equal(a.findPage('notes'), exact);

  const added = {slug: 'extra', title: 'Before', repo: 'other/before'};
  a.addLibraryPage(added);
  assert.equal(a.findPage('BEFORE'), added);
  a.addLibraryPage({slug: 'extra', title: 'After', repo: 'other/after'});
  assert.equal(a.findPage('after'), added);
  assert.equal(a.findPage('OTHER/AFTER'), added);
  assert.equal(a.findPage('Before'), null);
  assert.equal(a.findPage('other/before'), null);
  a.addLibraryPage({slug: first.slug, title: 'After'});
  assert.equal(a.findPage('after'), first);
}
{
  // Count page reads instead of timing a busy machine. Unloaded evidence must not scan the library.
  let reads = 0;
  const library = Array.from({length: 601}, (_, i) => ({
    slug: 'page-' + i, get title() { reads++; return 'Tool ' + i; }, repo: 'owner/tool' + i, tags: [],
  }));
  const a = app({[latest]: [row('owner/tool0')]}, {library, renamedAliases: {'owner/tool0': ['missing/29-39']}});
  for (let i = 0; i < 30; i++) {
    const evidence = Array.from({length: 40}, (_, j) => ({kind: 'repo', name: `missing/${i}-${j}`}));
    a.window.GR_DATA.ideas.push({id: 'idea-' + i, title: 'Idea ' + i, evidence});
  }
  reads = 0;
  a.open();
  assert.match(a.html, /Already added to: <a href="#\/ideas\/idea-29\/evidence">Idea 29<\/a>\./);
  a.go('library', 'page', 'page-0');
  assert.match(a.html, /In your ideas: <a href="#\/ideas\/idea-29\/evidence">Idea 29<\/a>\./);
  assert.ok(reads < library.length, `Rendering read ${reads} library titles`);
}
{
  const marks = {'un/listed': {deferral: {on_activity: 'any_push', updated_at: first}}};
  const library = [{slug: 'outside', title: 'Outside Tool', tags: []}];
  const a = app(history, {marks, library, renamedAliases: {'un/listed': ['old/watch']}});
  a.window.GR_DATA.ideas.push({id: 'demo', title: 'Demo'});
  a.open();
  a.chooseIdea(['un/listed', 'old/watch', 'UN/LISTED', 'page:outside', 'outside'], 'demo');
  const st = a.S.ideas.demo;
  assert.equal(st.added.length, 2);
  const [watch, page] = st.added;
  assert.match(watch.source, /from your saved marks/);
  assert.equal(watch.link, 'https://github.com/un/listed');
  assert.match(page.source, /from the library/);
  assert.equal(page.link, '');
  for (const [item, id, path] of [[watch, 'un/listed', 'repo/un/listed'], [page, 'outside', 'page/outside']]) {
    assert.ok(a.evName(item).includes(`href="#/library/${path}" data-peek="${id}"`));
    assert.equal(a.mapOpen({dataset: {name: item.name}}), id);
  }
  a.chooseIdea(['old/watch', 'outside'], 'demo');
  assert.deepEqual({...a.toasts.at(-1)}, {text: 'Already in Demo', undo: null});
  a.chooseIdea(['never/seen'], 'demo');
  assert.deepEqual({...a.toasts.at(-1)}, {text: 'Could not find that repo', undo: null});
  assert.equal(st.added.length, 2);
  assert.equal(a.UNDO.length, 1);
  a.undoLast();
  assert.equal(st.added.length, 0);
}
{
  const library = ['notes-a', 'notes-b'].map(slug => ({slug, title: 'Notes', tags: []}));
  const a = app(history, {library});
  const idea = {id: 'demo', title: 'Demo'};
  a.window.GR_DATA.ideas.push(idea);
  a.open();
  a.chooseIdea(['notes-a'], idea.id);
  a.chooseIdea(['notes-b'], idea.id);
  a.chooseIdea(['page:notes-a'], idea.id);
  assert.equal(a.toasts.at(-1).text, 'Already in Demo');
  const items = a.S.ideas.demo.added;
  assert.deepEqual(Array.from(items, e => e.page), ['notes-a', 'notes-b']);
  const map = a.ideaMap(idea);
  for (const item of items) {
    assert.ok(a.evName(item).includes(`href="#/library/page/${item.page}" data-peek="${item.page}"`));
    const target = 'page:' + item.page;
    assert.equal(map.split(`data-name="${target}"`).length - 1, 2); // Both the dot and the list item.
    assert.equal(a.mapOpen({dataset: {name: target}}), item.page);
  }
}
{
  const library = ['notes-a', 'notes-b'].map(slug => ({slug, title: 'Notes', tags: []}));
  const a = app(history, {library});
  a.window.GR_DATA.ideas.push({id: 'demo', title: 'Demo'});
  const spike = slug => a.addSpike(a.compareRecord(slug), {idea_id: 'demo'});
  spike('notes-a');
  a.go('library', 'page', 'notes-a');
  assert.match(a.html, /In your ideas:/);
  a.go('library', 'page', 'notes-b');
  assert.doesNotMatch(a.html, /In your ideas:/);
  spike('notes-b');
  spike('notes-a');
  assert.deepEqual(Array.from(a.S.ideas.demo.added, e => e.page), ['notes-a', 'notes-b']);
  const facts = a.agentContext({kind: 'idea', id: 'demo'}).idea;
  assert.deepEqual(Array.from(facts.evidence, e => e.page), ['notes-a', 'notes-b']);
}
{
  const a = app({[latest]: [row('new/tool')]}, {renamedAliases: {'new/tool': ['old/tool']}});
  a.window.GR_DATA.ideas.push({id: 'demo', title: 'Demo'},
    {id: 'memo', title: 'Memo', evidence: [{kind: 'note', name: 'new/tool'}]});
  a.go('library', 'repo', 'new', 'tool');
  assert.doesNotMatch(a.html, /In your ideas:/);
  a.open();
  assert.doesNotMatch(a.html, /Already added to:/);
  for (const name of ['old/tool', 'new/tool', 'OLD/TOOL']) a.addSpike(row(name), {idea_id: 'demo'});
  const facts = a.agentContext({kind: 'idea', id: 'demo'}).idea;
  assert.deepEqual(Array.from(facts.evidence, e => e.name), ['old/tool']);
  assert.ok(!('page' in facts.evidence[0]));
  a.go('library', 'repo', 'new', 'tool');
  assert.match(a.html, /In your ideas: <a href="#\/ideas\/demo\/evidence">Demo<\/a>\./);
  a.open();
  assert.match(a.html, /Already added to: <a href="#\/ideas\/demo\/evidence">Demo<\/a>\./);
}
for (const target of ['old/tool', 'new/tool']) {
  const marks = {[target]: {deferral: {on_activity: 'any_push', updated_at: first}}};
  const old = {lineage_kind: 'renamed_or_transferred', canonical_repo: 'new/tool', canonical_display_name: 'New/Tool',
    signal_pushed_at: latest, readiness_score: 77};
  const deferredSignals = {'old/tool': old, 'new/tool': {lineage_kind: null, signal_pushed_at: null, readiness_score: null}};
  const a = app(history, {marks, deferredSignals, renamedAliases: {'new/tool': ['old/tool']}});
  const current = a.markedOrWatchedRepo('new/tool');
  assert.equal(current.full_name, 'New/Tool');
  assert.equal(current.lineage_kind, 'canonical');
  assert.equal(current.canonical_repo, null);
  assert.equal(current.readiness_score, 77);
  assert.equal(a.deferralOf('new/tool').state, 'due');
  const [deferred] = a.deferredRows(false);
  assert.equal(deferred.watch.state, 'due');
  assert.equal(deferred.readiness_score, 77);
  const context = a.agentContext({kind: 'repo', id: 'new/tool'}).repo;
  assert.equal(context.pushed, latest);
  assert.equal(context.readiness_score, 77);
  assert.equal(context.deferral.state, 'due');
  assert.equal(context.canonical_repo, undefined);
  a.go('library', 'repo', 'new', 'tool');
  assert.doesNotMatch(a.html, /Moved to/);
  assert.match(a.html, /Readiness 77/);
  assert.equal(a.repo('new/tool'), undefined);
  assert.equal(a.repo('old/tool'), undefined);
  assert.equal(old.lineage_kind, 'renamed_or_transferred');
  deferredSignals['new/tool'] = {readiness_score: 0, vitality_stale: false};
  assert.equal(a.markedOrWatchedRepo('new/tool').readiness_score, 0);
  assert.equal(a.deferralOf('new/tool').state, 'active');
}
{
  const marks = {'inst/old': {deferral: {on_activity: 'any_push', updated_at: first}}};
  const deferredSignals = {
    'inst/old': {lineage_kind: 'renamed_or_transferred', canonical_repo: 'inst/new', canonical_display_name: 'Inst/New',
      signal_pushed_at: latest, readiness_score: 77},
    'inst/new': {install_status: 'cloned', install_source: 'local'},
  };
  const a = app(history, {marks, deferredSignals, renamedAliases: {'inst/new': ['inst/old']}});
  for (const name of ['inst/new', 'inst/old']) {
    assert.equal(a.markedOrWatchedRepo(name).readiness_score, 77);
    assert.equal(a.deferralOf(name).state, 'due');
  }
  const current = a.markedOrWatchedRepo('inst/new');
  assert.equal(current.install_status, 'cloned');
  assert.equal(current.install_source, 'local');
  a.go('library', 'repo', 'inst', 'old');
  assert.match(a.html, /Moved to Inst\/New/);
}
{
  const marks = {'multi/new': {deferral: {on_activity: 'any_push', updated_at: '2026-12-01'}}};
  const deferredSignals = {
    'multi/aaa': {signal_pushed_at: '2026-10-01T00:00:00Z', readiness_score: 11},
    'multi/zzz': {signal_pushed_at: '2026-12-20T00:00:00Z', readiness_score: 99},
  };
  const a = app(history, {marks, deferredSignals, renamedAliases: {'multi/new': ['multi/aaa', 'multi/zzz']}});
  assert.equal(a.markedOrWatchedRepo('multi/new').readiness_score, 99);
  assert.equal(a.deferralOf('multi/new').state, 'due');
  deferredSignals['multi/aaa'].signal_pushed_at = '2026-12-20';
  assert.equal(a.markedOrWatchedRepo('multi/new').readiness_score, 11);
  assert.equal(a.markedOrWatchedRepo('multi/zzz').readiness_score, 99);
}
{
  const marks = {'both/old': {deferral: {on_activity: 'any_push', updated_at: middle}}};
  const deferredSignals = {
    'both/old': {lineage_kind: 'renamed_or_transferred', canonical_repo: 'both/new', canonical_display_name: 'Both/New',
      signal_pushed_at: first, readiness_score: 11, install_status: 'installed'},
    'both/new': {full_name: 'Both/New', signal_pushed_at: latest, readiness_score: 99, install_status: 'cloned'},
  };
  const a = app(history, {marks, deferredSignals, renamedAliases: {'both/new': ['both/old']}});
  const old = a.markedOrWatchedRepo('both/old');
  assert.equal(old.full_name, 'both/old');
  assert.equal(old.install_status, 'installed');
  assert.equal(old.readiness_score, 99);
  assert.equal(old.canonical_repo, 'both/new');
  a.go('library', 'repo', 'both', 'old');
  assert.match(a.html, /Moved to Both\/New/);
  assert.match(a.html, /Due for review/);
}
{
  const replaced = (name, kind) => ({full_name: name, lineage_kind: kind});
  const fork = replaced('copy/tool', 'trivial_fork');
  const move = replaced('old/tool', 'renamed_or_transferred');
  const canonical = {...row('source/tool'), lineage_kind: 'canonical', replaced_repos: [fork]};
  const suspect = {...row('fake/tool', 99), lineage_kind: 'suspected_impersonator',
    parent_repo: 'source/tool', caution_flags: ['suspected_impersonator']};
  const finds = {[first]: [{...canonical, replaced_repos: [move, fork]}], [latest]: [canonical, suspect]};
  const marks = {'copy/tool': {known: true}, 'old/tool': {note: 'old'}, 'fake/tool': {want: true}};
  const renamedAliases = {'source/tool': ['old/tool']};
  const library = [{slug: 'source-tool', title: 'source/tool', repo: 'source/tool', lineage_kind: null, tags: []}];
  const a = app(finds, {marks, library, renamedAliases});
  a.S.settings.agentScopeOnly = false;
  assert.deepEqual(Array.from(a.agentContext({kind: 'all'}).finds, f => f.name), ['source/tool']);
  assert.equal(a.agentContext({kind: 'repo', id: 'fake/tool'}).repo.name, 'fake/tool');
  a.open('view=queue');
  assert.deepEqual(names(a), ['source/tool']);
  assert.equal(a.marks('source/tool').note, 'old');
  assert.equal(a.marks('source/tool').known, false);
  assert.equal(a.repo('source/tool').replaced_repos.length, 2);
  assert.match(a.html, /Canonical \(2 replaced\)/);
  assert.match(a.html, /Replaced copy\/tool \(trivial fork\), old\/tool \(renamed or transferred\) with canonical upstream/);
  assert.match(a.html, /Show quarantined \(1\)/);
  a.CHG.signals({dataset: {view: 'today', k: 'quarantined'}, type: 'checkbox', checked: true});
  assert.deepEqual(names(a), ['fake/tool', 'source/tool']);
  assert.match(a.html, /Impersonates source\/tool/);
  a.open('view=all');
  assert.deepEqual(names(a), ['source/tool']);
  a.CHG.signals({dataset: {view: 'today', k: 'lineage'}, value: 'suspected_impersonator'});
  assert.deepEqual(names(a), ['fake/tool']);
  a.open('view=want');
  assert.deepEqual(names(a), ['fake/tool']);
  a.open('view=queue');
  a.key('1');
  assert.equal(a.marks('source/tool').verdict, 'useful');
  assert.equal(a.marks('old/tool').verdict, null);
}
{
  const renamedAliases = {'new/tool': ['old/tool', 'older/tool'], 'new/away': ['old/away']};
  const marks = {'old/tool': {known: true, want: true, note: 'keep me'}, 'older/tool': {known: true},
    'old/away': {want: true}, 'new/away': {want: true}};
  const a = app({[latest]: [row('new/tool')]}, {renamedAliases, marks});
  a.open('view=want');
  assert.deepEqual(names(a), ['new/tool', 'new/away']);
  a.key('4');
  assert.deepEqual(names(a), ['new/away']);
  a.CHG['today-tried']({checked: true});
  assert.deepEqual(names(a), ['new/tool', 'new/away']);
  const current = a.marks('new/tool');
  assert.deepEqual([current.want, current.known, current.tried, current.note], [true, true, true, 'keep me']);
  a.open('view=queue');
  assert.deepEqual(names(a), []);
  a.open('view=all');
  a.key('5');
  assert.equal(a.marks('old/tool').known, false);
  assert.equal(a.marks('older/tool').known, false);
  a.open('view=queue');
  assert.deepEqual(names(a), ['new/tool']);
  a.undoLast();
  assert.deepEqual(names(a), []);
  assert.equal(a.S.marks['new/tool'].known, false);
  assert.equal(a.marks('old/tool').known, true);
  assert.equal(a.marks('older/tool').known, true);
  a.open('view=all');
  a.submit('repo-note', {name: 'new/tool'}, '');
  assert.equal(a.marks('new/tool').note, '');
  assert.equal(a.marks('old/tool').note, '');
  a.undoLast();
  assert.equal(a.marks('old/tool').note, 'keep me');
}
{
  const a = app({[latest]: [row('new/tool')]}, {renamedAliases: {'new/tool': ['old/tool']},
    marks: {'old/tool': {verdict: 'irrelevant', want: true}}});
  a.open('view=all');
  a.key('1');
  assert.equal(a.marks('new/tool').verdict, 'useful');
  assert.equal(a.marks('old/tool').verdict, null);
  a.undoLast();
  assert.equal(a.marks('old/tool').verdict, 'irrelevant');
  assert.equal(a.marks('new/tool').want, true);
  assert.equal(a.S.marks['new/tool'], undefined);
}
{
  const library = [
    {slug: 'outside-tool', title: 'Outside Tool', repo: null, desc: 'Offline editor', tags: ['text'], language: 'Rust'},
    {slug: 'owner-repo', title: 'Owner/Repo', repo: 'owner/repo', desc: 'Sample', tags: []},
    {slug: 'friendly', title: 'Friendly', repo: 'org/other', desc: 'A different title', tags: []},
  ];
  const a = app(history, {library});
  a.open();
  const item = id => ({kind: 'repo', id});
  assert.equal(a.repo('outside-tool'), undefined);
  assert.equal(a.repo('owner/repo').full_name, 'Owner/Repo');
  assert.equal(a.repoItemKey('OUTSIDE TOOL'), 'page:outside-tool');
  assert.equal(a.repoHref('Outside Tool'), '#/library/page/outside-tool');
  assert.equal(a.repoItemKey('Friendly'), 'org/other');
  assert.match(a.peekHtml('outside-tool'), /Offline editor/);
  assert.equal(a.agentContext(item('outside-tool')).repo.name, 'Outside Tool');
  assert.ok(!a.agentActs(item('Outside Tool')).some(act => act.do === 'mark'));
  for (const where of ['', 'library', 'finds', 'marked']) {
    a.SEARCH_UI.where = where;
    const results = a.searchAll('outside-tool text').repos;
    if (where === 'finds' || where === 'marked') assert.equal(results.length, 0);
    else assert.equal(results[0].noRepo, true);
  }
  const c = {id: 'saved', name: 'Saved', items: [item('Outside Tool'), item('owner/repo')]};
  a.S.collections.push(c);
  assert.equal(a.inCollections('repo', 'outside-tool')[0], c);
  assert.equal(a.inCollections('repo', 'OWNER/REPO')[0], c);
  assert.match(a.collectionPage(c), /data-item="outside-tool"/);
  assert.match(a.collectionPage(c), /Owner\/Repo/);
  a.openCollectPicker([item('Owner/Repo')]);
  assert.match(a.modal, /value="saved" checked/);
  a.chooseCollection('saved', true);
  assert.equal(c.items.length, 2);
  a.chooseCollection('saved', false);
  assert.equal(c.items.length, 1);
  a.chooseCollection('saved', true);
  const remove = id => a.ACT['col-remove']({dataset: {id: c.id, kind: 'repo', item: id}});
  remove('owner/REPO');
  remove('outside-tool');
  assert.equal(c.items.length, 0);
  c.items.push(item('outside-tool'));
  remove('Outside Tool');
  assert.equal(c.items.length, 0);
  a.openCompare(['unknown', 'Outside Tool', 'outside-tool', 'OWNER/REPO', 'Owner/Repo']);
  assert.match(a.modal, /Compare 2 repos/);
  assert.match(a.modal, /#\/library\/page\/outside-tool/);
  a.LIB_UI.checked = new Set(['friendly', 'outside-tool']);
  a.ACT['lib-compare']();
  assert.match(a.modal, /org\/other/);
  assert.match(a.modal, /Outside Tool/);
  a.ACT['lib-collect']();
  a.chooseCollection('saved', true);
  assert.deepEqual(c.items.map(x => x.id), ['org/other', 'outside-tool']);
}
{
  const publicSignals = {vitality_tier: 'maintained', vitality_stale: false, days_since_last_commit: 0,
    commit_days_14d: 6, readiness_score: 73, relevance_score: 81, platform_fit: 'linux-or-wsl', buy_in: 'hardware',
    caution_flags: ['sparse-tree'], lineage_kind: 'canonical', canonical_repo: 'un/listed', is_archived: false,
    test_count: 0, commit_count: 120, install_status: 'cloned', hook: 'Fast', doubt: 'New',
    saturated: false, execution_doubt: true};
  const deferredSignals = {'un/listed': {...publicSignals, license_spdx: 'MIT', signal_pushed_at: latest,
    install_source: 'private source'}};
  const watch = {until: '2026-04-10', on_activity: 'any_push', reason: 'private watch', updated_at: first};
  const marks = {'un/listed': {want: true, deferral: watch, note: 'private memo'}, 'old/tool': {tried: true}};
  const finds = {[latest]: [{...row('new/tool'), license: 'ISC', pushed: first, platform_fit: null}]};
  const a = app(finds, {marks, deferredSignals, renamedAliases: {'new/tool': ['old/tool']}});
  a.open();
  const ids = ['un/listed', 'old/tool'];
  const c = {id: 'tools', name: 'Tools', items: ids.map(id => ({kind: 'repo', id}))};
  a.S.collections.push(c);
  const contexts = [c.items.map(item => a.agentContext(item).repo),
    a.agentContext({kind: 'repos', ids}).repos, a.agentContext({kind: 'collection', id: c.id}).collection.items];
  for (const [watched, renamed] of JSON.parse(JSON.stringify(contexts))) {
    assert.equal(watched.name, 'un/listed');
    assert.equal(watched.marks.want, true);
    for (const [key, value] of Object.entries(publicSignals)) assert.deepEqual(watched[key], value, key);
    assert.equal(watched.license, 'MIT');
    assert.equal(watched.pushed, latest);
    assert.deepEqual(watched.deferral, {state: 'due', until: watch.until, on_activity: 'any_push', reasons: ['new_activity']});
    assert.equal(renamed.name, 'new/tool');
    assert.equal(renamed.marks.tried, true);
    assert.equal(renamed.license, 'ISC');
    assert.equal(renamed.pushed, first);
    assert.ok(!('platform_fit' in renamed) && !('deferral' in renamed));
  }
  assert.doesNotMatch(JSON.stringify(contexts), /private |"note"|"reason"|"install_source"/);
  assert.equal(a.agentActs(c.items[1]).find(act => act.do === 'mark').arg, 'new/tool');
  assert.match(a.peekHtml('un/listed'), /Due for review/);
  assert.match(a.peekHtml('old/tool'), /new\/tool/);
  const html = a.collectionPage(c);
  assert.match(html, /data-href="#\/library\/repo\/un\/listed"/);
  assert.match(html, /data-peek="new\/tool"/);
  assert.match(html, /data-item="old\/tool"/);
  a.ACT['col-remove']({dataset: {id: c.id, kind: 'repo', item: 'old/tool'}});
  assert.deepEqual(c.items.map(x => x.id), ['un/listed']);
  assert.equal(a.repo('un/listed'), undefined);
}
{
  const fresh = (name, overrides = {}) => ({...row('org/' + name), vitality_tier: 'new',
    readiness_score: 50, commit_days_14d: 5, last_commit_date: '2026-04-02', ...overrides});
  const a = app({[latest]: [
    fresh('quiet', {vitality_tier: 'gone-quiet', readiness_score: 99}),
    fresh('z'), fresh('a'), fresh('score', {score: 10}),
    fresh('date', {last_commit_date: '2026-04-03'}), fresh('days', {commit_days_14d: 8}),
    fresh('ready', {readiness_score: 60, vitality_tier: 'maintained'}),
    fresh('stale', {vitality_stale: true, readiness_score: 95}),
  ]});
  a.open();
  a.CHG.signals({dataset: {view: 'today', k: 'order'}, value: 'alive'});
  assert.deepEqual(names(a), ['ready', 'days', 'date', 'score', 'a', 'z', 'quiet', 'stale'].map(x => 'org/' + x));
}
{
  const a = app();
  a.open();
  assert.deepEqual(names(a), ['d/new']);
  a.open('day=' + first);
  assert.deepEqual(names(a), ['a/old', 'c/gone']);
}{
  const a = app();
  a.S.marks['b/middle'] = record('b/middle', {known: true});
  a.open('view=queue');
  assert.deepEqual(names(a), ['d/new', 'A/OLD', 'c/gone']);
  for (const title of ['New discoveries', 'Review queue', 'Want to try', 'All discoveries']) assert.ok(a.html.includes(title));
  a.open('view=all');
  assert.deepEqual(names(a), ['d/new', 'b/middle', 'A/OLD', 'c/gone']);
  a.open('view=all&day=' + latest);
  assert.deepEqual(names(a), ['d/new', 'A/OLD']);
  a.open('sel=C%2FGONE');
  assert.equal(a.sel, 'c/gone');
  assert.ok(a.html.includes('First seen 10 Mar 2026'));
}{
  const rows = [row('a/1', 2, 'Go'), row('a/2', 2, 'Go'), row('b/3', 2, 'Go'), row('c/4', 2, 'JS'), row('d/5', 1, 'Rust')];
  const a = app({[latest]: rows});
  a.open();
  assert.deepEqual(names(a), ['a/1', 'c/4', 'b/3', 'a/2', 'd/5']);
  a.open('view=queue');
  assert.deepEqual(names(a), ['a/1', 'c/4', 'b/3', 'a/2', 'd/5']);
}const many = count => ({[latest]: Array.from({length:count}, (_, i) => row('org/r' + i, count - i))});
{
  const a = app(many(5000));
  a.open('view=all');
  assert.equal(names(a).length, 150);
  assert.ok(a.html.includes('1–150 of 5,000'));
  a.act('select-unmarked');
  assert.ok(a.html.includes('150 ticked'));
  a.act('next');
  assert.equal(a.sel, 'org/r150');
  assert.ok(!a.html.includes('ticked'));
  a.act('prev');
  assert.equal(a.sel, 'org/r0');
  a.open('sel=ORG%2Fr4999');
  assert.equal(a.sel, 'org/r4999');
  assert.equal(names(a).length, 50);
  assert.ok(a.html.includes('4,951–5,000 of 5,000'));
  a.act('select-unmarked');
  a.act('bulk', {m:'known'});
  assert.equal(Object.keys(a.S.marks).length, 50);
}{
  const data = many(502);
  Object.assign(data[latest][501], {topics:['Needle'], language:'Rust', description:'my demo', classification:'ADOPT'});
  const a = app(data);
  a.open('view=all&q=needle');
  assert.deepEqual(names(a), ['org/r501']);
  a.INP['today-search']({value:'DEMO org/R501'});
  assert.deepEqual(names(a), ['org/r501']);
  a.act('reset');
  a.CHG['today-lang']({value:'Rust'});
  assert.deepEqual(names(a), ['org/r501']);
  a.act('reset');
  a.CHG['today-kind']({value:'ADOPT'});
  assert.deepEqual(names(a), ['org/r501']);
  a.INP['today-search']({value:'not found'});
  assert.equal(a.sel, undefined);
  assert.ok(a.html.includes('0 results'));
}{
  const a = app({[latest]: [{...row('a/one', 2, 'Rust'), classification:'ADOPT'}, row('b/two', 1, 'Go')]});
  a.open('view=queue');
  a.CHG['today-lang']({value:'Rust'});
  a.CHG['today-kind']({value:'ADOPT'});
  assert.deepEqual(names(a), ['a/one']);
  a.key('1');
  assert.deepEqual(names(a), []);
  assert.ok(a.html.includes('<option selected>Rust</option>'));
  assert.ok(a.html.includes('<option value="ADOPT" selected>'));
  assert.ok(a.html.includes('data-act="today-reset">Clear filters'));
  a.act('reset');
  assert.deepEqual(names(a), ['b/two']);
}{
  const a = app({[latest]: [row('a/last', 1, 'Rust')]});
  a.open('view=queue');
  a.CHG['today-lang']({value:'Rust'});
  a.key('1');
  assert.ok(a.html.includes('Review queue is empty'));
  assert.ok(a.html.includes('<option selected>Rust</option>'));
  assert.ok(a.html.includes('data-act="today-reset">Clear filters'));
  a.act('reset');
  assert.ok(!a.html.includes('data-act="today-reset"'));
}{
  const a = app(many(154));
  a.open('view=queue&sel=org%2Fr149');
  a.key('j');
  assert.equal(a.sel, 'org/r150');
  a.key('k');
  a.key('1');
  assert.equal(a.sel, 'org/r150');
  assert.equal(names(a).at(-1), a.sel);
  a.ACT.mark({dataset:{name:a.sel, m:'known'}});
  assert.equal(a.sel, 'org/r151');
  a.key('j');
  assert.deepEqual(names(a), ['org/r152', 'org/r153']);
  a.key('2');
  assert.equal(a.sel, 'org/r153');
  a.key('5');
  assert.equal(a.sel, 'org/r0');
  assert.equal(names(a).length, 150);
  assert.equal(names(a).at(-1), 'org/r151');
  a.act('select-unmarked');
  a.act('bulk', {m:'known'});
  assert.equal(a.sel, undefined);
  assert.deepEqual(names(a), []);
  assert.ok(a.html.includes('Review queue is empty'));
}{
  const a = app();
  a.S.marks['d/new'] = record('d/new', {known: true});
  a.S.marks['a/old'] = record('a/old', {verdict: 'irrelevant', tried: true});
  assert.equal(a.placeCount('today'), 2);
  const home = a.VIEWS.home.render();
  assert.ok(home.includes('Review queue'));
  assert.ok(home.includes('#/today?view=queue&sel=b%2Fmiddle'));
  assert.ok(home.includes('c/gone'));
  assert.ok(home.includes('1 new'));
}{
  const a = app();
  a.open('view=all');
  a.INP['today-search']({value:'a/OLD'});
  a.CHG['today-day']({value:first});
  assert.equal(a.href, '#/today?view=all&day=' + first + '&q=a%2FOLD');
  a.open(a.href.split('?')[1]);
  assert.deepEqual(names(a), ['a/old']);
  a.open('view=all&day=constructor');
  assert.equal(names(a).length, 4);
}
{
  const a = app({[latest]: [{...row('a/scaled', 95.12), original_score: 100}, row('a/lower', 94.09)]});
  a.open();
  assert.match(a.html, /Score 95\.12/);
  assert.match(a.html, /Rescored.*100\.00/);
  assert.match(a.html, /Score 94\.09/);
}

// The review queue holds what has no Verdict and is not already known; wanting or trying a repo settles nothing.
const five = {[latest]: ['a/1', 'b/2', 'c/3', 'd/4', 'e/5'].map((name, i) => row(name, 9 - i))};
{
  const a = app(five);
  a.open('view=queue');
  a.key('3');
  a.key('4');
  assert.equal(a.sel, 'a/1');
  assert.deepEqual(names(a).length, 5);
  assert.deepEqual({...a.marks('a/1'), at: ''}, record('a/1', {want: true, tried: true}));
  a.key('5');
  assert.equal(a.sel, 'b/2');
  a.key('1');
  assert.equal(a.sel, 'c/3');
  a.key('2');
  assert.equal(a.sel, 'd/4');
  assert.deepEqual(names(a), ['d/4', 'e/5']);
  assert.deepEqual(['a/1', 'b/2', 'c/3'].map(name => a.marks(name).verdict), [null, 'useful', 'irrelevant']);
  assert.equal(a.marks('a/1').known, true);
}{
  // Outside the queue the row stays, the Verdict is exclusive, and a repeated Verdict key does not clear it.
  const a = app(five);
  a.open('view=all');
  a.key('3');
  a.key('1');
  a.key('1');
  assert.equal(a.sel, 'a/1');
  assert.equal(a.marks('a/1').verdict, 'useful');
  a.key('2');
  assert.equal(a.marks('a/1').verdict, 'irrelevant');
  assert.equal(a.marks('a/1').want, true);
  a.key('3');
  assert.equal(a.marks('a/1').want, false);
  a.ACT.mark({dataset: {name: 'a/1', m: 'notforme'}});
  assert.equal(a.marks('a/1').verdict, null);
}{
  // Want to try: trying or no longer wanting a repo removes it, and the next row down takes over.
  const wanted = Object.fromEntries(['a/1', 'b/2', 'c/3', 'd/4'].map(name => [name, {want: true}]));
  const library = [{slug: 'lib-only', repo: 'lib/only', title: 'lib/only', desc: 'kept', tags: []}];
  const a = app(five, {library, marks: {...wanted, 'e/5': {want: true, tried: true}, 'lib/only': {want: true}}});
  a.open('view=want');
  assert.deepEqual(names(a), ['a/1', 'b/2', 'c/3', 'd/4', 'lib/only']);
  a.act('sel', {name: 'b/2'});
  a.key('1');
  a.key('5');
  assert.equal(a.sel, 'b/2');
  a.key('4');
  assert.equal(a.sel, 'c/3');
  a.key('3');
  assert.equal(a.sel, 'd/4');
  a.CHG['today-tried']({checked: true});
  assert.deepEqual(names(a), ['a/1', 'b/2', 'd/4', 'e/5', 'lib/only']);
  a.key('4');
  assert.equal(a.sel, 'd/4');
  a.act('sel', {name: 'lib/only'});
  a.key('3');
  assert.equal(a.sel, 'a/1');
}{
  // Undo takes back one axis, and leaves an axis that has changed since alone.
  const a = app(five, {marks: {'a/1': {verdict: 'useful', note: 'keep'}}});
  a.open('view=all');
  a.key('4');
  a.key('2');
  const undoTried = a.toasts.find(t => t.text.includes('tried')).undo;
  undoTried();
  assert.deepEqual({...a.marks('a/1'), at: ''}, record('a/1', {verdict: 'irrelevant', note: 'keep'}));
  const undoNotForMe = a.toasts.find(t => t.text === 'Marked a/1 not for me').undo;
  a.key('1');
  undoNotForMe();
  assert.equal(a.marks('a/1').verdict, 'useful');
  assert.match(a.toasts.at(-1).text, /^Not undone, it has changed since/);
}{
  // Ten Verdicts at once would trip the learner's bulk check; nine, or any number of switches, will not.
  const a = app(many(12));
  a.open('view=queue');
  a.act('select-unmarked');
  assert.match(a.html, /data-m="useful" disabled/);
  assert.doesNotMatch(a.html, /data-m="want" disabled/);
  a.act('bulk', {m: 'useful'});
  assert.equal(Object.keys(a.S.marks).length, 0);
  a.act('bulk', {m: 'want'});
  assert.equal(Object.keys(a.S.marks).length, 12);
  for (let i = 0; i < 9; i++) a.CHG['today-check']({checked: true, dataset: {name: 'org/r' + i}});
  a.act('bulk', {m: 'notforme'});
  assert.equal(Object.values(a.S.marks).filter(m => m.verdict === 'irrelevant').length, 9);
  a.undoLast();
  assert.equal(Object.values(a.S.marks).filter(m => m.verdict).length, 0);
  assert.equal(Object.values(a.S.marks).filter(m => m.want).length, 12);
}{
  // Notes are escaped wherever they are drawn, kept as drafts until saved, and never shown to the agent.
  const hostile = '</textarea><img src=x onerror=alert(1)>';
  const a = app(five, {marks: {'a/1': {verdict: 'useful', want: true, note: hostile}}});
  a.open('view=all');
  assert.ok(a.html.includes('&lt;/textarea&gt;&lt;img src=x'));
  a.go('activity', 'marks');
  assert.ok(a.html.includes('&lt;img src=x'));
  assert.ok(!a.html.includes('<img'));
  assert.ok(!JSON.stringify(a.agentContext({kind: 'repo', id: 'a/1'})).includes('onerror'));
  a.S.settings.agentScopeOnly = false;
  assert.ok(!JSON.stringify(a.agentContext({kind: 'all'})).includes('onerror'));
  a.open('view=all');
  a.input('repo-note', {name: 'a/1'}, 'half typed');
  a.key('4');
  assert.ok(a.html.includes('>half typed</textarea>'));
  a.submit('repo-note', {name: 'a/1'}, '  typed\r\nin full ');
  assert.equal(a.marks('a/1').note, 'typed\nin full');
  assert.equal(a.marks('a/1').verdict, 'useful');
}{
  // Activity clears the one mark that was clicked.
  const a = app(five, {marks: {'a/1': {verdict: 'useful', want: true, tried: true, note: 'n'}, 'x/note': {note: 'only'}}});
  a.go('activity', 'marks');
  for (const label of ['Useful', 'Want to try', 'Tried', 'Note']) assert.ok(a.html.includes(`<span class="chip">${label}<button`));
  a.ACT['mark-clear']({dataset: {name: 'a/1', m: 'want'}});
  assert.deepEqual({...a.marks('a/1'), at: ''}, record('a/1', {verdict: 'useful', tried: true, note: 'n'}));
  a.ACT['mark-clear']({dataset: {name: 'a/1', m: 'want'}});
  assert.equal(a.marks('a/1').want, false);
}

// The first and third Want edits have the same value but different Undo actions.
{
  const a = app(five);
  a.open('view=all');
  a.key('3');
  const undoFirst = a.toasts.at(-1).undo;
  a.key('3');
  a.key('3');
  const undoThird = a.toasts.at(-1).undo;
  undoFirst();
  assert.equal(a.marks('a/1').want, true);
  undoThird();
  assert.equal(a.marks('a/1').want, false);
  const count = a.toasts.length;
  undoThird();
  assert.equal(a.toasts.length, count);
}

{
  const parent = 'org/pack', child = parent + '::skills/a';
  const finds = {[latest]: [{...row(parent), description: 'Parent description',
    subjects: [{subject_key: child, description: 'Specific child'}]}]};
  const marks = {[parent]: {verdict: 'irrelevant'}, [child]: {deferral: {until: first}}};
  const page = app(finds, {marks});
  page.open('view=deferred');
  assert.deepEqual(names(page), [child]);
  assert.match(page.html, /data-act="mark" data-m="useful" data-name="org\/pack::skills\/a"/);
  for (const act of ['route-repo', 'add-idea', 'collect-repo']) {
    assert.ok(page.html.includes('data-act="' + act + '" data-name="org/pack"'));
  }
  for (const act of ['defer-repo', 'ask-repo']) {
    assert.ok(page.html.includes('data-act="' + act + '" data-name="' + child + '"'));
  }
  assert.equal(page.repoHref(child), '#/library/repo/org/pack');
  assert.match(page.peekHtml(child), /Specific child/);
  const scope = {kind: 'repo', id: child};
  const context = page.agentContext(scope).repo;
  assert.equal(context.name, child);
  assert.equal(context.description, 'Specific child');
  assert.equal(context.deferral.state, 'due');
  assert.deepEqual(Array.from(page.agentActs(scope), action => action.arg), [child, parent, parent]);
  assert.equal(page.queueCount(), 1);
  page.open('view=queue');
  assert.deepEqual(names(page), [child]);
  page.key('1');
  assert.equal(page.marks(child).verdict, 'useful');
  assert.equal(page.marks(parent).verdict, 'irrelevant');
  assert.equal(page.repo(parent).description, 'Parent description');
  assert.equal(page.queueCount(), 0);

  const wanted = app(finds, {marks: {[parent]: {want: true}, [child]: {verdict: 'irrelevant'},
    'org/pack::skills/b': {verdict: 'useful'}}});
  wanted.open('view=want');
  assert.deepEqual(names(wanted), [parent]);
  const childOnly = app(finds, {marks: {[child]: {want: true}}});
  childOnly.open('view=want');
  assert.deepEqual(names(childOnly), [child]);

  const unlisted = app({}, {marks: {[child]: {deferral: {on_activity: 'any_push', updated_at: first}}},
    deferredSignals: {[parent]: {signal_pushed_at: latest}}});
  assert.equal(unlisted.deferralOf(child).state, 'due');
  unlisted.open('view=queue');
  assert.deepEqual(names(unlisted), [child]);

  const html = page.sanityReportHtml({exact_match: {relation_type: '<relation>', install_status: '<install>',
    caution_flags: ['<flag>'], stale_reason: '<reason>', stale_recheck_suggested: true}});
  for (const field of ['relation', 'install', 'flag', 'reason']) {
    assert.ok(html.includes('&lt;' + field + '&gt;'));
    assert.ok(!html.includes('<' + field + '>'));
  }
}

// A save that fails puts back the mark and the row it was made on, and nothing else.
(async () => {
  const settle = () => new Promise(resolve => setImmediate(resolve));
  {
    const marks = {'un/listed': {deferral: {on_activity: 'any_push', updated_at: first, reason: 'Check later'}},
      'note/only': {note: 'Worth keeping'}};
    const a = app({[latest]: [row('owner/repo1')]}, {marks,
      deferredSignals: {'un/listed': {signal_pushed_at: latest, readiness_score: 73}}});
    a.go('library', 'repo', 'Un', 'Listed');
    assert.match(a.html, /your saved marks/);
    assert.match(a.html, /Your marks/);
    assert.match(a.html, /Due for review/);
    assert.match(a.html, /Check later/);
    assert.match(a.html, /Readiness 73/);
    assert.match(a.html, /data-act="defer-repo"/);
    assert.match(a.html, /data-act="route-repo"/);
    assert.equal(a.repoHref('un/listed'), '#/library/repo/un/listed');
    a.ACT['compare-with']({dataset: {name: 'un/listed'}});
    assert.match(a.modal, /Compare un\/listed with/);
    assert.match(a.modal, /value="owner\/repo1"/);
    a.openCompare(['un/listed', 'owner/repo1']);
    assert.match(a.modal, /Compare 2 repos/);
    assert.match(a.modal, /href="#\/library\/repo\/un\/listed"/);
    assert.match(a.modal, /Readiness 73/);
    assert.equal(a.repo('un/listed'), undefined);
    a.go('library', 'repo', 'note', 'only');
    assert.match(a.html, /Worth keeping/);
    a.go('library', 'repo', 'never', 'seen');
    assert.match(a.html, /GitRadar has no record/);
  }
  {
    const a = app({[latest]: [row('a/empty'), {...row('b/full'), description: 'Database tools'}]});
    a.S.interests = [{word: 'database'}];
    a.openCompare(['a/empty', 'b/full', 'page:absent'], null, {allowStubs: true});
    assert.match(a.modal, /<td>No description<\/td>/);
    assert.match(a.modal, /<td>No reason is recorded for it\.<\/td>/);
    assert.match(a.modal, /<td>Not in current scan window or loaded library\.<\/td>/);
    assert.match(a.modal, /Database tools<div><span [^>]+data-provenance="upstream_fact"/);
    assert.match(a.modal, /It matches your interest database\.<div><span [^>]+data-provenance="upstream_fact"/);
    const stubs = a.modal.split('<tbody>')[1].split('</tbody>')[0].split('</tr>').filter(s => s.trim())
      .map(tr => tr.split('<td>').at(-1));
    assert.ok(stubs.includes('unknown</td>'));
    for (const cell of stubs) assert.doesNotMatch(cell, /data-provenance/);
  }
  {
    const a = app();
    for (const on_activity of ['any_push', 'substantive_update']) {
      for (const [baseline_pushed_at, pushed_at, expected] of [
        [null, '2026-12-20', 'active'], ['2026-12-01', '2026-12-20', 'active'],
        ['2026-12-20', '2026-12-20', 'due'], [null, '2026-12-25', 'due'], [null, null, 'due']
      ]) {
        const watch = {on_activity, baseline_pushed_at, updated_at: '2026-12-24'};
        const signals = {pushed_at, activity_changed_at: '2026-12-27', activity_kind: 'substantive_update'};
        assert.equal(a.evaluateDeferral(watch, signals).state, expected);
      }
    }
  }
  {
    const requests = [];
    const api = async (method, path, body) => {
      requests.push(body);
      if (!body.overwrite) throw Object.assign(new Error('Conflict'), {status: 409});
      return {comparisons: [body]};
    };
    const a = app(history, {api});
    a.open();
    const repos = ['a/old', 'd/new'];
    const original = {id: 'a', repos, relation: 'complements', rationale: 'First'};
    const edit = {id: 'b', repos, relation: 'competes_with', rationale: 'Second'};
    a.window.GR_DATA.comparisons = [original, edit];
    a.openCompare(repos, edit);
    assert.match(a.modal, /Another saved rationale already covers this relation/);
    const warning = {hidden: true}, button = {};
    const fields = {'#cmp-relation': {value: 'complements'}, '#cmp-rationale': {value: 'Revised'},
      '#cmp-conflict': warning, 'button[type="submit"]': button};
    const form = {dataset: {id: 'b'}, querySelector: key => fields[key], querySelectorAll: () => [button]};
    for (const id of ['cmp-relation', 'cmp-subject', 'cmp-target', 'cmp-winner']) {
      await a.saveComparison(form);
      assert.equal(requests.at(-1).overwrite, undefined);
      assert.equal(warning.hidden, false);
      assert.equal(button.textContent, 'Replace existing rationale');
      a.changeChoice(form, id);
      assert.equal(warning.hidden, true);
      assert.equal(button.textContent, 'Save rationale');
    }
    assert.deepEqual(a.window.GR_DATA.comparisons, [original, edit]);
    await a.saveComparison(form);
    await a.saveComparison(form);
    assert.equal(requests.at(-1).overwrite, true);
    assert.deepEqual(a.window.GR_DATA.comparisons.map(c => c.id), ['b']);
  }
  {
    const marks = Object.fromEntries(Array.from({length: 30}, (_, k) => ['other/' + k, {known: true}]));
    marks['old/tool'] = {deferral: {on_activity: 'any_push', updated_at: first}};
    const a = app({}, {marks, renamedAliases: {'new/tool': ['old/tool']},
      deferredSignals: {'old/tool': {}, 'new/tool': {signal_pushed_at: latest}}});
    a.open('view=deferred');
    assert.deepEqual(names(a), ['new/tool']);
    assert.match(a.html, /Due for review/);
    assert.equal(a.repo('old/tool'), undefined);
    assert.equal(a.repo('new/tool'), undefined);
    a.ACT['compare-with']({dataset: {name: 'old/tool'}});
    assert.match(a.modal, /Compare new\/tool with/);
    a.go('activity', 'marks');
    assert.equal((a.html.match(/class="row dense"/g) || []).length, 30);
    assert.match(a.html, /Show all 31/);
    a.open();
    a.ACT['marks-all']();
    a.go('activity', 'marks');
    assert.equal((a.html.match(/class="row dense"/g) || []).length, 31);
    assert.match(a.html, /Show first 30/);
  }
  {
    const a = app({}, {library: [
      {slug: 'mine', title: 'Mine', desc: 'Written by hand', why: 'My reason', tags: []},
      {slug: 'auto', title: 'Auto', desc: 'From metadata', summary_source: 'metadata', tags: []},
      {slug: 'model', title: 'Model', desc: 'Model text', summary_source: 'local', has_research: true, tags: []}
    ]});
    a.openCompare(['mine', 'auto', 'model']);
    assert.match(a.modal, /Written by hand<div><span [^>]+data-provenance="human_curated"/);
    assert.match(a.modal, /My reason<div><span [^>]+data-provenance="human_curated"/);
    assert.match(a.modal, /From metadata<div><span [^>]+data-provenance="upstream_fact"/);
    assert.match(a.modal, /Model text<div><span [^>]+data-provenance="llm_derived"/);
    assert.match(a.modal, /Pinned Research appendix<div><span [^>]+data-provenance="llm_derived"/);
  }
  {
    const writes = [];
    const watch = {until: '2026-04-10', on_activity: 'any_push', reason: 'wait', baseline_pushed_at: first,
      baseline_activity_changed_at: null};
    const api = async (method, path, body) => {
      writes.push(body);
      if (writes.length > 6) throw new Error('repeated POST');
      const deferral = body.deferral && {...body.deferral, updated_at: latest, created_at: latest};
      return {record: record(body.name.toLowerCase(), {deferral}), summary: {}};
    };
    const page = app({[latest]: [row('a/tool'), row('b/other')]}, {api});
    page.open('view=queue');
    page.key('D');
    assert.match(page.modal, /Save deferral/);
    page.changeMarks(['a/tool'], 'deferral', watch, 'defer');
    await settle();
    assert.equal(writes.length, 1);
    assert.equal(page.sameAxisValue('deferral', watch, page.marks('a/tool').deferral), true);
    assert.notEqual(page.SYNCED_MARKS['a/tool'].deferral, page.marks('a/tool').deferral);
    assert.deepEqual(names(page), ['b/other']);
    page.open('view=deferred');
    assert.deepEqual(names(page), ['a/tool']);
    page.window.GR_DATA.now = watch.until;
    page.open('view=queue');
    assert.deepEqual(names(page), ['a/tool', 'b/other']);
    page.window.GR_DATA.now = latest;
    page.repo('a/tool').signal_pushed_at = middle;
    page.open('view=queue');
    assert.deepEqual(names(page), ['b/other']);
    page.repo('a/tool').signal_pushed_at = '2026-04-04';
    page.open('view=queue');
    assert.match(page.html, /Due for review/);
    assert.ok(page.notifications().some(n => n.href === '#/today?view=deferred'));
    page.undoLast();
    await settle();
    assert.equal(writes.length, 2);
    assert.equal(writes[1].deferral, null);
    const fallback = {on_activity: 'any_push', updated_at: latest};
    assert.equal(page.evaluateDeferral(fallback, {pushed: middle}).state, 'active');
    assert.equal(page.evaluateDeferral(fallback, {signal_pushed_at: latest + 'T19:00:00Z'}).state, 'active');
    assert.equal(page.evaluateDeferral({...fallback, on_activity: 'substantive_update'},
      {weekly_activity: {activity_kind: 'substantive_update', recorded_at: '2026-04-04'}}).state, 'active');
    const weekly = {activity_kind: 'substantive_update', pushed_at: '2026-12-22', recorded_at: '2026-12-27'};
    const daily = {activity_kind: 'substantive_update', activity_changed_at: '2026-12-23', weekly_activity: weekly};
    for (const start of ['2026-12-24', '2026-12-28']) {
      const saved = {on_activity: 'substantive_update', baseline_pushed_at: weekly.pushed_at,
        baseline_activity_changed_at: daily.activity_changed_at, updated_at: start};
      assert.equal(page.evaluateDeferral(saved, daily).state, 'active');
      const fresh = {...weekly, pushed_at: '2026-12-29'};
      assert.equal(page.evaluateDeferral(saved, {...daily, weekly_activity: fresh}).state, 'active');
      assert.equal(page.evaluateDeferral(saved, {weekly_activity: fresh}).state, 'due');
      assert.equal(page.evaluateDeferral({...saved, on_activity: 'any_push'}, {pushed: '2026-12-24'}).state, 'active');
    }

    writes.length = 0;
    const renamedAliases = {'a/tool': ['old/tool']};
    const marks = {'old/tool': {deferral: {...watch, created_at: first}}};
    const moved = app({[latest]: [row('a/tool'), row('b/other')]}, {api, marks, renamedAliases});
    moved.open('view=deferred');
    assert.deepEqual(names(moved), ['a/tool']);
    moved.changeMarks(['a/tool'], 'deferral', {...watch, reason: 'later'}, 'edit');
    await settle();
    moved.undoLast();
    await settle();
    assert.deepEqual(writes.map(w => w.name), ['a/tool', 'old/tool', 'old/tool', 'a/tool']);
    assert.equal(writes[2].deferral.created_at, first);
    assert.equal(moved.marks('old/tool').deferral.reason, 'wait');
    assert.equal(moved.S.marks['a/tool'], undefined);
    moved.window.GR_DATA.comparisons = [
      {id: 'one', repos: ['old/tool', 'B/Other'], relation: 'supersedes', subject: 'old/tool', target: 'B/Other', rationale: 'First'},
      {id: 'two', repos: ['b/other', 'OLD/Tool'], relation: 'competes_with', winner: 'old/tool', rationale: 'Second'}
    ];
    assert.equal(moved.comparisonsFor('a/TOOL').length, 2);
    moved.openCompare(['a/tool', 'b/other']);
    for (const tier of ['upstream_fact', 'llm_derived', 'human_curated']) assert.ok(moved.modal.includes('data-provenance="' + tier + '"'));
    assert.match(moved.modal, /First/);
    assert.match(moved.modal, /Second/);
    assert.match(moved.modal, /Cautions unknown/);
    moved.repo('a/tool').why = 'Measured';
    moved.repo('b/other').why = 'Inferred';
    moved.repo('b/other').why_enriched = true;
    moved.openCompare(['a/tool', 'b/other']);
    const whyRow = moved.modal.split('<th>Why it matters')[1].split('</tr>')[0];
    assert.match(whyRow, /Measured<div><span [^>]+data-provenance="upstream_fact"/);
    assert.match(whyRow, /Inferred<div><span [^>]+data-provenance="llm_derived"/);
    moved.ACT['cmp-reopen']({dataset: {id: 'one'}});
    assert.match(moved.modal, /Compare 2 repos/);
  }
  const sent = [];
  const api = (method, path, body) => new Promise((resolve, reject) => sent.push({body, resolve, reject}));
  const a = app(five, {api, marks: {'a/1': {want: true}}});
  a.open('view=queue');
  a.key('1');
  assert.equal(a.sel, 'b/2');
  assert.deepEqual({...sent[0].body}, {name: 'a/1', verdict: 'useful'});
  sent[0].reject(new Error('offline'));
  await settle();
  assert.equal(a.sel, 'a/1');
  assert.deepEqual({...a.marks('a/1'), at: ''}, record('a/1', {want: true}));
  assert.ok(names(a).includes('a/1'));
  assert.match(a.toasts.at(-1).text, /Could not save the mark on a\/1: offline/);

  // Someone who has moved on is not pulled back.
  a.key('2');
  a.key('j');
  sent[1].reject(new Error('offline'));
  await settle();
  assert.equal(a.sel, 'c/3');

  // A note that could not be saved is still there to save again.
  a.submit('repo-note', {name: 'c/3'}, 'worth a look');
  sent[2].reject(new Error('offline'));
  await settle();
  assert.equal(a.marks('c/3').note, '');
  assert.ok(a.html.includes('>worth a look</textarea>'));

  // The first POST fails after Want went on, off, then on again. Send the third edit.
  const b = app(five, {api});
  b.open('view=all');
  b.key('3');
  b.key('3');
  b.key('3');
  assert.equal(sent.length, 4);
  sent[3].reject(new Error('offline'));
  await settle();
  assert.equal(b.marks('a/1').want, true);
  assert.equal(sent.length, 5);
  assert.deepEqual({...sent[4].body}, {name: 'a/1', toggle: 'want', value: true});
  sent[4].resolve({record: record('a/1', {want: true}), summary: {}});
  await settle();
  assert.equal(b.marks('a/1').want, true);
  // The server will accept alias clears, but the canonical write is refused.
  const attempts = [];
  const old = {verdict: 'irrelevant', note: 'private original'};
  const renamed = app({[latest]: [row('new/tool')]}, {
    marks: {'old/tool': old}, renamedAliases: {'new/tool': ['old/tool']},
    async api(method, path, body) {
      assert.equal(path, '/api/mark');
      attempts.push({...body});
      if (body.name === 'new/tool') throw new Error('refused');
      return {record: record(body.name, {}), summary: {}};
    },
  });
  renamed.open('view=all');
  renamed.key('1');
  await settle();
  renamed.submit('repo-note', {name: 'new/tool'}, 'private replacement');
  await settle();
  assert.deepEqual(attempts, [{name: 'new/tool', verdict: 'useful'}, {name: 'new/tool', note: 'private replacement'}]);
  for (const store of [renamed.S.marks, renamed.SYNCED_MARKS]) {
    assert.equal(store['old/tool'].verdict, old.verdict);
    assert.equal(store['old/tool'].note, old.note);
    assert.equal(store['new/tool'], undefined);
  }
  assert.equal(renamed.NOTE_DRAFTS.get('new/tool'), 'private replacement');

  // A second edit can replace the first edit's failure handler while its request is pending.
  renamed.submit('repo-note', {name: 'new/tool'}, 'first draft');
  renamed.submit('repo-note', {name: 'new/tool'}, 'latest draft');
  await settle();
  assert.deepEqual(attempts.slice(2), [{name: 'new/tool', note: 'first draft'}, {name: 'new/tool', note: 'latest draft'}]);
  assert.equal(renamed.S.marks['old/tool'].note, old.note);
  assert.equal(renamed.SYNCED_MARKS['old/tool'].note, old.note);
  assert.equal(renamed.NOTE_DRAFTS.get('new/tool'), 'latest draft');

  const saved = app({[latest]: [row('new/tool')]}, {
    api, marks: {'old/tool': old}, renamedAliases: {'new/tool': ['old/tool']},
  });
  saved.open('view=all');
  saved.key('1');
  const write = sent.at(-1);
  assert.deepEqual({...write.body}, {name: 'new/tool', verdict: 'useful'});
  write.resolve({record: record('new/tool', {verdict: 'useful'}), summary: {}});
  await settle();
  assert.deepEqual({...sent.at(-1).body}, {name: 'old/tool', verdict: null});
  sent.at(-1).resolve({record: record('old/tool', {note: old.note}), summary: {}});
  await settle();
  assert.equal(saved.marks('new/tool').note, old.note);

  // Hold the first save or restore open across another edit and Undo. The server accepts every clear.
  function pendingNote(refusedName) {
    const server = {'old/tool': 'x', 'new/tool': ''};
    const writes = [];
    const refusals = [];
    const page = app({[latest]: [row('new/tool')]}, {
      marks: {'old/tool': {note: 'x'}}, renamedAliases: {'new/tool': ['old/tool']},
      async api(method, path, {name, note}) {
        writes.push([name, note]);
        if (name === refusedName && note) return new Promise((resolve, reject) => refusals.push(reject));
        server[name] = note;
        return {record: record(name, {note}), summary: {}};
      },
    });
    page.open('view=all');
    return {
      page,
      edit(note) { page.submit('repo-note', {name: 'new/tool'}, note); },
      async refuseTwice(expectedWrites, expectedServer) {
        for (let i = 0; i < 2; i++) {
          assert.equal(refusals.length, 1);
          refusals.shift()(new Error('refused'));
          await settle();
        }
        assert.deepEqual(writes, expectedWrites);
        assert.deepEqual(server, expectedServer);
        for (const store of [page.S.marks, page.SYNCED_MARKS]) {
          for (const name of Object.keys(server)) assert.equal(store[name]?.note ?? '', server[name]);
        }
        assert.equal(page.marks('new/tool').note, server['new/tool'] || server['old/tool']);
      },
    };
  }

  const saving = pendingNote('new/tool');
  saving.edit('n1');
  saving.edit('n2');
  saving.page.undoLast();
  await saving.refuseTwice([['new/tool', 'n1'], ['new/tool', 'n1']], {'old/tool': 'x', 'new/tool': ''});

  for (const note of ['n2', '']) {
    const restoring = pendingNote('old/tool');
    restoring.edit('n1');
    await settle();
    restoring.page.undoLast();
    restoring.edit(note);
    restoring.page.undoLast();
    await restoring.refuseTwice([
      ['new/tool', 'n1'], ['old/tool', ''], ['old/tool', 'x'], ['old/tool', 'x'],
    ], {'old/tool': '', 'new/tool': 'n1'});
  }

  for (const renamed of [false, true]) {
    const key = 'new/pack::skills/a', owner = renamed ? 'old/pack::skills/a' : key;
    const meta = {verdict: 'irrelevant', reason_code: 'security_concern', head_sha: 'abcdef1',
      pushed_at: '2026-01-01T00:00:00Z', recorded_at: '2026-02-01T00:00:00Z'};
    const writes = [];
    const page = app({[latest]: [row('new/pack')]}, {
      marks: {[owner]: {verdict: 'irrelevant'}}, verdictMeta: {[owner]: meta},
      renamedAliases: {'new/pack': ['old/pack']},
      async api(method, path, body) {
        writes.push({...body});
        const verdict = body.verdict === 'notforme' ? 'irrelevant' : body.verdict;
        return {record: record(body.name, {verdict}), verdict_meta: body.verdict_meta || null, summary: {}};
      },
    });
    page.open('view=all');
    assert.equal(page.marks(key).verdict, 'irrelevant');
    assert.equal(page.marks('new/pack').verdict, null);
    page.changeMarks([key], 'verdict', renamed ? 'useful' : null, 'Change child verdict');
    await settle();
    page.undoLast();
    await settle();
    const expected = [{name: owner, verdict: null}, {name: owner, verdict: 'notforme', verdict_meta: meta}];
    if (renamed) {
      expected.unshift({name: key, verdict: 'useful'});
      expected.push({name: key, verdict: null});
    }
    assert.deepEqual(writes, expected);
    assert.equal(page.marks(key).verdict, 'irrelevant');
  }

  // Undo must restore the original before clearing the only saved replacement.
  for (const [axis, original, replacement, blank] of [
    ['note', 'original note', 'new note', ''],
    ['verdict', 'irrelevant', 'useful', null],
  ]) {
    for (const refuseRestore of [true, false]) {
      const server = {'old/tool': original, 'new/tool': blank};
      const at = '2026-01-02T03:04:05Z';
      const writes = [];
      const page = app({[latest]: [row('new/tool')]}, {
        marks: {'old/tool': {[axis]: original}}, renamedAliases: {'new/tool': ['old/tool']},
        async api(method, path, body) {
          const value = body.verdict === 'notforme' ? 'irrelevant' : body[axis];
          writes.push([body.name, value]);
          if (refuseRestore && body.name === 'old/tool' && value !== blank) throw new Error('refused');
          server[body.name] = value;
          return {record: record(body.name, {[axis]: value, at}), summary: {}};
        },
      });
      page.open('view=all');
      if (axis === 'note') page.submit('repo-note', {name: 'new/tool'}, replacement);
      else page.key('1');
      await settle();
      assert.deepEqual(writes, [['new/tool', replacement], ['old/tool', blank]]);
      writes.length = 0;
      page.undoLast();
      await settle();
      if (refuseRestore) {
        assert.deepEqual(writes, [['old/tool', original]]);
        if (axis === 'verdict') assert.equal(page.S.marks['new/tool'].at, at);
        assert.match(page.toasts.at(-1).text, /Could not save the (note|mark) on old\/tool: refused/);
      } else {
        assert.deepEqual(writes, [['old/tool', original], ['new/tool', blank]]);
      }
      assert.equal(server['new/tool'], refuseRestore ? replacement : blank);
      assert.equal(server['old/tool'], refuseRestore ? blank : original);
      for (const store of [page.S.marks, page.SYNCED_MARKS]) {
        for (const name of Object.keys(server)) assert.equal(store[name]?.[axis] ?? blank, server[name]);
      }
      assert.equal(page.marks('new/tool')[axis], refuseRestore ? replacement : original);
      page.undoLast();
      assert.equal(page.toasts.at(-1).text, 'Nothing to undo');
    }
  }
  {
    const a = app();
    assert.equal(a.S.settings.effects, 'auto');
    assert.equal(a.effectiveEffects(), 'full');
    assert.match(a.VIEWS.settings.render({place: 'settings', parts: ['appearance'], q: new URLSearchParams()}), /Visual effects/);
    assert.match(a.VIEWS.settings.render({place: 'settings', parts: ['appearance'], q: new URLSearchParams()}), /Auto \(Full here\)/);
    a.window.parent = {};
    assert.equal(a.effectiveEffects(), 'lite');
    assert.match(a.VIEWS.settings.render({place: 'settings', parts: ['appearance'], q: new URLSearchParams()}), /Auto \(Lite here\)/);
    a.setEffects('full');
    assert.equal(a.S.settings.effects, 'full');
    assert.equal(a.effectiveEffects(), 'full');
    assert.equal(a.arrangement().settings.effects, 'full');
    a.setEffects('bogus');
    assert.equal(a.S.settings.effects, 'full');
    a.setEffects('lite');
    assert.equal(a.S.settings.effects, 'lite');
    assert.equal(a.arrangement().settings.effects, 'lite');
    a.setEffects('auto');
    assert.equal(a.effectiveEffects(), 'lite');
    delete a.window.parent;
    assert.equal(a.effectiveEffects(), 'full');
    assert.equal(a.placeCount('today'), a.queueCount());
  }
  console.log('Discovery views passed');
})().catch(error => { console.error(error); process.exitCode = 1; });

{
  const key = 'org/pack::skills/a';
  const repo = {...row('org/pack'), rubric_total:0, subjects:[
    {subject_key:key, name:'<script>', subdir:'skills/a', kind:'skill', description:'<img>',
     relations:[{source_key:key, target_key:'<svg>', provenance:'detected_pointer'}]},
    {subject_key:'org/pack::<script>', name:'b', subdir:'<script>', kind:'plugin'},
  ]};
  const page = app({[latest]:[repo]});
  page.open();
  assert.match(page.html, /Skills &amp; plugins \(2\)/);
  assert.match(page.html, /unverified hint/);
  assert.match(page.html, /data-provenance="llm_derived">Rubric 0\/12 \(AI\)/);
  assert.doesNotMatch(page.html, /<(script|img|svg)>/);
  page.ACT.mark({dataset:{name:key,m:'useful'}});
  assert.equal(page.marks(key).verdict, 'useful');
  assert.equal(page.marks('org/pack').verdict, null);
  assert.equal(page.repo(key).full_name, 'org/pack');
}

{
  const a = app(history, {marks: {'a/old': {verdict: 'useful', note: 'private note', deferral: {reason:'secret'}}}});
  assert.equal(a.PLACE_KEYS.m, 'map');
  assert.equal(a.placeCount('map'), null);
  a.go('map');
  assert.match(a.html, /gitradar-map.py build/);
  a.D.mapSummary = {available: true, repoCount: 6, neighbors: {'a/old': [{name:'b/x', sim:.91}]}};
  assert.equal(a.placeCount('map'), 6);
  assert.match(a.closestMeaningSection('A/OLD'), /b\/x/);
  const points = ['a/old', 'b/x', 'c/y', 'd/z', 'e/r', 'f/q'].map((n, i) => ({
    n, x: i / 6, y: .5, g: [0], nb: [], quarantined: i === 5,
  }));
  points[0].nb = [[5, .99], [1,.96], [2,.91], [3,.9], [4,.82]];
  points[4].nb = [[0, .97]];
  const proposal = {title: 'Test', pitch: 'Pitch', gap: 'Gap', provenance: 'deterministic',
    region_labels: ['A', 'B'], building_blocks: [{repo:'a/old'}]};
  const dreams = {proposals: ['one', 'two'].map(id => ({...proposal, id}))};
  a.indexLandscape({points, levels: [{count: 2, groups: [{id:0, words:['tools'], size:6}]}],
    twins: [[0,3,.98]], dreams});
  for (const proposals of [5, [{}], [null], [{...proposal, id:'x', pitch:5}], [{...proposal, id:'x', building_blocks:[]}],
    [{...proposal, id:'x', building_blocks:[null]}], [{...proposal, id:'x', region_labels:[null]}]]) {
    a.LANDSCAPE.dreams = {proposals};
    assert.equal(a.visibleDreams().length, 0);
  }
  a.LANDSCAPE.dreams = dreams;
  assert.deepEqual(Array.from(a.besideUseful(), r => r.repo), ['d/z','e/r']);
  for (const value of [{verdict:'irrelevant'}, {want:true}, {known:true}, {tried:true}, {deferral:{}}]) {
    a.S.marks['d/z'] = value;
    assert.deepEqual(Array.from(a.besideUseful(), r => r.repo), ['e/r','b/x']);
  }
  assert.equal(a.nearTwins().length, 4);
  a.LANDSCAPE.threshold = .95;
  assert.equal(a.nearTwins().length, 3);
  a.D.comparisons.push({repos:['d/z','A/Old']});
  assert.equal(a.nearTwins().length, 2);
  a.LANDSCAPE.hideCompared = false;
  assert.equal(a.nearTwins().length, 3);
  a.LANDSCAPE.dismissedDreamIds = ['one'];
  assert.deepEqual(Array.from(a.visibleDreams(), d => d.id), ['two']);
  a.LANDSCAPE.dreams.proposals[1].building_blocks = [{repo:'a/old'}, {repo:'b/x'}];
  assert.equal(a.visibleDreams().length, 0);
  points[1].inst = 'cloned';
  assert.equal(a.visibleDreams().length, 1);
  a.S.marks['b/x'] = {verdict:'irrelevant'};
  assert.equal(a.visibleDreams().length, 0);
  const html = a.closestMeaningSection('a/old');
  assert.equal(html.match(/Show on map/g).length, 3);
  assert.doesNotMatch(html, /f\/q/);
  a.LANDSCAPE.selectedRepo = 'a/old';
  assert.equal(a.routeScope().id, 'a/old');
  const context = a.agentContext(a.routeScope());
  assert.equal(context.repo.similar.length, 3);
  assert.equal(context.repo.region, 'tools');
  assert.doesNotMatch(JSON.stringify(context), /private note|secret|f\/q/);
}
