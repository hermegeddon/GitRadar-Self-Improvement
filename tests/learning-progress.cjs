const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const D = {ideas: [], interests: [], library: [], finds: {}, settings: {sources: [], demandSources: [],
  learning: {min_marks: 100}}, realMarks: {count: 42, learning: {usable: 37, useful: 27,
  not_useful: 10, min_each_class: 25, ready: false, reasons: ['marks', 'classes']}}};
const ctx = {D, window: {}, esc: String, ACT: {}, SUB: {}, repoKey: s => s.toLowerCase()};
const read = name => fs.readFileSync('studio/web/js/' + name + '.js', 'utf8');
vm.runInNewContext(read('01-store'), ctx);
assert.equal(ctx.marksTotal(), 37);
assert.match(ctx.marksMeter(), /37 of 100/);
assert.match(ctx.marksMeter(), /Not ready/);
D.realMarks.learning = null;
assert.match(ctx.marksMeter(), /unavailable/);

// Loading more daily rows must not expand the data sent to the agent.
D.today = '2026-01-01';
D.finds[D.today] = Array.from({length: 301}, (_, i) => ({full_name: 'org/r' + i}));
vm.runInNewContext(read('04-agent'), ctx);
vm.runInNewContext('S.settings.agentScopeOnly = false', ctx);
assert.equal(ctx.agentContext({kind: 'all'}).finds.length, 40);

// The agent sees the marks on a repo but never the private note.
vm.runInNewContext("S.marks['org/r1'] = {...BLANK_MARKS, name: 'org/r1', verdict: 'useful', note: 'private words'}; SYNCED_MARKS = {...S.marks}", ctx);
const shown = ctx.agentContext({kind: 'all'});
assert.deepEqual({...shown.finds[1].marks}, {verdict: 'useful', want: false, tried: false, known: false});
assert.ok(!JSON.stringify(shown).includes('private words'));

const pending = [], toasts = [];
ctx.api = (_, path, payload) => new Promise((resolve, reject) => pending.push({payload: {...payload}, resolve, reject}));
ctx.render = () => {};
ctx.toast = text => toasts.push(text);
const settle = () => new Promise(resolve => setImmediate(resolve));
const key = 'org/tool';
function change(axis, value) {
  Object.assign(ctx, {axis, value});
  vm.runInNewContext("setAxis(S.marks, 'org/tool', axis, value, {name: 'org/tool'}); syncMarks()", ctx);
}
const held = axis => { ctx.axis = axis; return vm.runInNewContext("axisOf(S.marks, 'org/tool', axis)", ctx); };
const answer = marks => ({summary: {count: 1}, record: {name: key, verdict: null, want: false, tried: false, known: false, note: '', at: 't', ...marks}});

(async () => {
  // A quick change on a pending mark must not arrive before the original.
  change('verdict', 'useful'); change('verdict', 'irrelevant');
  assert.equal(pending.length, 1);
  assert.deepEqual(pending[0].payload, {name: key, verdict: 'useful'});
  pending[0].resolve(answer({verdict: 'useful'}));
  await settle();
  assert.equal(pending.length, 2);
  assert.deepEqual(pending[1].payload, {name: key, verdict: 'notforme'});
  assert.equal(held('verdict'), 'irrelevant');

  // An answer settles its own axis and brings changes made elsewhere, but keeps newer changes made here.
  change('want', true);
  pending[1].resolve(answer({verdict: 'irrelevant', tried: true}));
  await settle();
  assert.deepEqual(['verdict', 'want', 'tried'].map(held), ['irrelevant', true, true]);
  assert.deepEqual(pending[2].payload, {name: key, toggle: 'want', value: true});

  // A failed save goes back on its own axis only; the change waiting behind it is still sent.
  change('note', 'try it');
  pending[2].reject(new Error('offline'));
  await settle();
  assert.deepEqual(['verdict', 'want', 'tried', 'note'].map(held), ['irrelevant', false, true, 'try it']);
  assert.match(toasts[0], /Could not save the mark on org\/tool: offline/);
  assert.deepEqual(pending[3].payload, {name: key, note: 'try it'});
  pending[3].resolve(answer({verdict: 'irrelevant', tried: true, note: 'try it'}));
  await settle();
  assert.equal(pending.length, 4);

  // An undo made while its mark is still being sent goes out after it.
  change('known', true); change('known', false);
  pending[4].resolve(answer({verdict: 'irrelevant', tried: true, known: true, note: 'try it'}));
  await settle();
  assert.deepEqual(pending[5].payload, {name: key, toggle: 'known', value: false});
  pending[5].resolve(answer({verdict: 'irrelevant', tried: true, note: 'try it'}));
  await settle();
  assert.equal(pending.length, 6);
})().catch(error => { console.error(error); process.exitCode = 1; });
