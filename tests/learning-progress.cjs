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

// A quick change on a pending mark must not arrive before the original.
const pending = [];
ctx.api = (_, path, payload) => new Promise(resolve => pending.push({payload, resolve}));
ctx.render = () => {};
function mark(m) {
  ctx.value = m;
  vm.runInNewContext("S.marks['org/tool'] = {name:'org/tool', m:value}; syncMarks()", ctx);
}
mark('useful'); mark('notforme');
assert.equal(pending.length, 1);
pending[0].resolve({marks: {count: 1}});
setImmediate(() => {
  assert.equal(pending.length, 2);
  assert.equal(pending[1].payload.undo, 'useful');
  assert.equal(pending[1].payload.mark, 'notforme');
  pending[1].resolve({marks: {count: 1}});
});
