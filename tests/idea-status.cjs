const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const ctx = {ACT:{},SUB:{},esc:String, icon:()=>'', n:String, RELS:[]};
vm.runInNewContext(fs.readFileSync('studio/web/js/05-check.js','utf8'),ctx);
const lanes = ['empty','reduced','unavailable','off'].map((state,i)=>({state,name:['Index','GitHub','Web','Model'][i],detail:'test',consequence:'not searched'}));
const html = ctx.checkSummaryHtml({lanes,asking:{people:0},searched:{index:0,live_searches:1}});
assert.match(html,/2 of 4 parts ran/);
assert.match(html,/0 matching repos/);
assert.match(html,/Ran with limits/);
assert.match(html,/Unavailable/);
assert.doesNotMatch(html,/Index<\/strong>:|GitHub<\/strong>:[^<]*not searched/);

ctx.esc = value => String(value).replaceAll('<', '&lt;').replaceAll('>', '&gt;');
const result = ctx.checkSummaryHtml({lanes, asking:{people:0}, searched:{},
  sanity:{warnings:[{target:'<script>',state:'rejected',exact_match:{finding:'a/b',note:'<img>'}}]},
  decomposition:{sub_capabilities:[{title:'<svg>',status:'partial',matches:[{full_name:'<iframe>'}]}]}});
assert.match(result, /Prior rejections &amp; sanity warnings/);
assert.match(result, /Building blocks &amp; coverage gaps/);
assert.match(result, /&lt;img&gt;/);
assert.doesNotMatch(result, /<(script|img|svg|iframe)>/);
