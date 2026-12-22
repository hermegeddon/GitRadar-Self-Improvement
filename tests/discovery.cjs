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
function app(finds = history) {
  const window = {GR_ICONS: {}, addEventListener() {}, GR_DATA: {finds, today: latest, runs: [{}],
    refreshes: [], score: {}, interests: [], ideas: [], library: [], libraryTotal: 0,
    settings: {sources: [], demandSources: [], learning: {}}}};
  const ctx = vm.createContext({window, URLSearchParams, document: {addEventListener() {}, querySelector() {return null;}}});
  for (const file of ['00-util', '01-store', '02-shell', '04-agent', '10-home', '11-today']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../studio/web/js', file + '.js'), 'utf8'), ctx);
  }
  return vm.runInContext(`
    save = toast = () => {};
    let html, href;
    go = hash => href = hash;
    render = () => html = VIEWS.today.render(ROUTE);
    ({open(query='') { ROUTE = {place:'today', q:new URLSearchParams(query)}; render(); },
      act(id, dataset={}) { ACT['today-' + id]({dataset}); },
      key(key) { PLACE_KEYDOWN.today({key, preventDefault() {}}); },
      get href() { return href; }, get html() { return html; }, get sel() { return TODAY_UI.sel; },
      ACT, CHG, INP, S, placeCount, VIEWS})`, ctx);
}
const names = a => Array.from(a.html.matchAll(/data-act="today-sel" data-name="([^"]+)/g), m => m[1]);
{
  const a = app();
  a.open();
  assert.deepEqual(names(a), ['d/new']);
  a.open('day=' + first);
  assert.deepEqual(names(a), ['a/old', 'c/gone']);
}{
  const a = app();
  a.S.marks['b/middle'] = {m:'known'};
  a.open('view=queue');
  assert.deepEqual(names(a), ['d/new', 'A/OLD', 'c/gone']);
  for (const title of ['New discoveries', 'Review queue', 'All discoveries']) assert.ok(a.html.includes(title));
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
  a.ACT.mark({dataset:{name:a.sel, m:'tried'}});
  assert.equal(a.sel, 'org/r151');
  a.key('j');
  assert.deepEqual(names(a), ['org/r152', 'org/r153']);
  a.key('2');
  assert.equal(a.sel, 'org/r153');
  a.key('3');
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
  a.S.marks['d/new'] = {m:'known'};
  a.S.marks['a/old'] = {m:'tried'};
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
console.log('Discovery views passed');
