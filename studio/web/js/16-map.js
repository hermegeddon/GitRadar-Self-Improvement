/* Landscape coordinates live in map space. Only the projection changes during a gesture. */
const LANDSCAPE = {
  points: null, levels: [], twins: [], indexByKey: new Map(), neighborCache: new Map(), bySlug: new Map(),
  level: 0, links: 0, scope: 'all', color: 'region', quarantine: false, isolated: null,
  zoom: 1, x: .5, y: .5, selectedRepo: '', highlight: null, threshold: D.mapSummary?.twinThreshold ?? .90, hideCompared: true,
  dismissedDreamIds: D.mapSummary?.dismissedDreamIds || [], dreams: D.mapSummary?.dreams,
};
const LAND_LINKS = [0, .97, .95, .93, .90, .87, .85];
const LAND_COLORS = ['#4495e8', '#f08955', '#3ab896', '#ca80da', '#d7ae39', '#7d86e9',
  '#e36681', '#54b7cc', '#93b844', '#b48c68', '#9c76ec', '#cf729f', '#85939e'];
const LAND_SHELVES = {beside: 'Unmarked finds beside Useful', twins: 'Near-twins', dreams: 'Cross-region dreaming'};

function indexLandscape(doc) {
  const l = LANDSCAPE;
  if (!doc.points?.length || !doc.levels?.length) throw new Error('Map data is incomplete.');
  const indexByKey = new Map(), bySlug = new Map(), edges = new Map();
  function edge(i, j, sim) {
    if (sim < .75 || i === j || !doc.points[i] || !doc.points[j]) return;
    const a = Math.min(i, j), b = Math.max(i, j), key = a * doc.points.length + b;
    if (!edges.has(key) || edges.get(key)[2] < sim) edges.set(key, [a, b, sim]);
  }
  doc.points.forEach((p, i) => {
    p.canonical = repoKey(p.canonical || p.n);
    indexByKey.set(repoKey(p.n), i);
    indexByKey.set(p.canonical, i);
    if (p.libSlug) bySlug.set(repoKey(p.libSlug), p);
    for (const [j, sim] of p.nb || []) edge(i, j, sim);
  });
  for (const pair of doc.twins || []) edge(...pair);
  Object.assign(l, doc, {indexByKey, bySlug, edges: [...edges.values()].sort((a, b) => b[2] - a[2]),
    coords: new Float32Array(doc.points.length * 2), error: null});
}
function ensureLandscape() {
  const l = LANDSCAPE;
  if (l.points) return Promise.resolve();
  if (!l.loading) {
    l.error = null;
    l.loading = api('GET', '/api/map').then(indexLandscape).catch(e => {
      l.error = e.message;
    }).finally(() => {
      l.loading = null;
      if (['map', 'library', 'today'].includes(ROUTE.place)) render();
    });
  }
  return l.loading;
}
function landscapePoint(name) {
  const key = canonicalMarkKey(repoBaseKey(name));
  return LANDSCAPE.points?.[LANDSCAPE.indexByKey.get(key)];
}
function landscapeRecord(name) {
  const p = landscapePoint(name);
  if (!p) return null;
  return {full_name: p.canonical, description: p.s, language: p.lang, stars: p.stars, score: p.score,
    classification: p.cls, vitality_tier: p.vit, install_status: p.inst, is_archived: p.archived,
    lineage_kind: p.quarantined ? 'suspected_impersonator' : null, findDays: [], libSlugs: [], topics: [],
    url: 'https://github.com/' + p.canonical};
}
function landscapeGroup(p) {
  const l = LANDSCAPE;
  return l.levels[l.level]?.groups.find(g => g.id === p?.g[l.level]);
}
function landscapeLabel(group) {
  return group?.custom_name || group?.words.slice(0, 3).join(', ') || (group ? 'Region ' + (group.id + 1) : '');
}
function meaningNeighbors(name, limit = 3) {
  const key = canonicalMarkKey(repoBaseKey(name)), p = landscapePoint(key);
  if (p?.quarantined || isQuarantined(repo(key) || {})) return [];
  const rows = p ? (p.nb || []).map(([i, sim]) => ({name: LANDSCAPE.points[i]?.canonical, sim}))
    : D.mapSummary?.neighbors?.[key] || LANDSCAPE.neighborCache.get(key) || [];
  const seen = new Set([key, p?.canonical]);
  return rows.filter(row => {
    if (!row.name || seen.has(row.name) || landscapePoint(row.name)?.quarantined || isQuarantined(repo(row.name) || {})) return false;
    seen.add(row.name);
    return true;
  }).slice(0, limit).map(({name, sim}) => ({name, sim}));
}
function landscapeHref(name) { return '#/map?sel=' + encodeURIComponent(name); }

window.addEventListener('hashchange', () => {
  if (parseRoute().place !== 'map') LANDSCAPE.selectedRepo = '';
});
document.addEventListener('click', e => {
  if (e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  const link = e.target.closest('a[href^="#/map?sel="]');
  if (!link) return;
  LANDSCAPE.selectedRepo = '';
  // The browser won't send a hashchange when the same destination is clicked again.
  if (location.hash === link.getAttribute('href')) {
    e.preventDefault();
    render();
    $('#content').scrollTop = 0;
  }
});

function landscapeCompare(a, b) {
  return `<button class="btn sm" data-act="land-compare" data-a="${attr(a)}" data-b="${attr(b)}">Compare</button>`;
}
ACT['land-compare'] = el => {
  const {a, b} = el.dataset;
  openCompare([a, b], null, {allowStubs: !compareRecord(a) || !compareRecord(b)});
};

async function fetchMeaningNeighbors(key) {
  const cache = LANDSCAPE.neighborCache;
  if (cache.has(key)) return;
  cache.set(key, []);
  try {
    const result = await api('GET', '/api/map/neighbors?target=' + encodeURIComponent(key));
    cache.set(key, result.neighbors);
    if (['today', 'library'].includes(ROUTE.place)) render();
  } catch {
    cache.delete(key);
  }
}

function closestMeaningSection(name, limit = 3) {
  const rows = meaningNeighbors(name, limit);
  if (!rows.length) {
    if (D.mapSummary?.neighborsDeferred && !LANDSCAPE.points) fetchMeaningNeighbors(canonicalMarkKey(repoBaseKey(name)));
    return '';
  }
  return `<section class="section closest-meaning"><h2>Closest by meaning</h2>
    ${rows.map(nb => `<div><a href="${landscapeHref(nb.name)}">${esc(nb.name)}</a>
      <span class="muted">${nb.sim.toFixed(3)}</span>${landscapeCompare(name, nb.name)}
      <a class="btn sm ghost" href="${landscapeHref(nb.name)}">Show on map</a></div>`).join('')}</section>`;
}

function landscapeKnown(mark) {
  return mark.verdict || mark.want || mark.tried || mark.known || mark.deferral;
}
function landscapeSafe(p) {
  if (!p || p.quarantined || p.archived || marksOf(p.canonical).verdict === 'irrelevant') return false;
  return !(D.renamedAliases?.[p.canonical] || []).some(key => S.marks[key]?.verdict === 'irrelevant');
}
function besideUseful() {
  const l = LANDSCAPE;
  if (!l.points) return (D.mapSummary?.shelves?.beside_useful || []).filter(row =>
    !landscapeKnown(marksOf(row.repo)) && marksOf(row.anchor).verdict === 'useful');
  const anchors = new Set(), free = new Set();
  for (const p of l.points) {
    if (!landscapeSafe(p)) continue;
    const mark = marksOf(p.canonical);
    if (mark.verdict === 'useful') anchors.add(p.canonical);
    if (!landscapeKnown(mark) && !p.inLib && !p.src?.includes('library')) free.add(p.canonical);
  }
  const rows = [], counts = new Map();
  for (const [i, j, sim] of l.edges) {
    let a = l.points[i].canonical, b = l.points[j].canonical;
    if (anchors.has(a)) [a, b] = [b, a];
    if (!anchors.has(b) || !free.delete(a)) continue;
    const count = counts.get(b) || 0;
    if (count >= 2) continue;
    rows.push({repo: a, anchor: b, sim});
    counts.set(b, count + 1);
    if (rows.length === 24) break;
  }
  return rows;
}
function nearTwins() {
  const l = LANDSCAPE;
  const pairKey = (a, b) => [a, b].sort().join('|');
  const compared = new Set(), seen = new Set(), rows = [];
  for (const comparison of D.comparisons) {
    const keys = comparison.repos.map(id => l.bySlug.get(repoKey(id).replace(/^page:/, ''))?.canonical || canonicalCompareKey(id));
    keys.forEach((a, i) => keys.slice(i + 1).forEach(b => compared.add(pairKey(a, b))));
  }
  if (!l.points) return (D.mapSummary?.shelves?.near_twins || []).filter(row =>
    row.sim >= l.threshold && !(l.hideCompared && compared.has(pairKey(row.a, row.b))));
  for (const [i, j, sim] of l.edges) {
    if (sim < l.threshold || rows.length >= 500) break;
    const left = l.points[i], right = l.points[j], a = left.canonical, b = right.canonical;
    const key = pairKey(a, b);
    if (a === b || left.quarantined || right.quarantined || seen.has(key) || (l.hideCompared && compared.has(key))) continue;
    seen.add(key);
    const known = left.inLib || right.inLib || landscapeKnown(marksOf(a)) || landscapeKnown(marksOf(b));
    const kind = left.inLib && right.inLib ? 'both_in_library' : known ? 'one_known' : 'unmarked_pair';
    rows.push({a, b, sim, kind});
  }
  return rows;
}
function trustedLandscapeBlock(block) {
  const p = landscapePoint(block.repo);
  return landscapeSafe(p) && (p.inLib || p.src?.includes('library') || marksOf(p.canonical).verdict === 'useful'
    || ['installed', 'cloned'].includes(p.inst));
}
function landscapeProposals(doc) {
  if (!Array.isArray(doc?.proposals)) return [];
  const text = value => typeof value === 'string' && !/[\ud800-\udfff]/u.test(value);
  const validBlock = b => text(b?.repo) && ['title', 'desc', 'role'].every(k => b[k] === undefined || text(b[k]));
  return doc.proposals.filter(d => ['id', 'title', 'pitch', 'gap', 'provenance'].every(k => text(d?.[k]))
    && Array.isArray(d.region_labels) && d.region_labels.every(text)
    && Array.isArray(d.building_blocks) && d.building_blocks.length && d.building_blocks.every(validBlock));
}
function visibleDreams() {
  const l = LANDSCAPE;
  return landscapeProposals(l.dreams).filter(d => !l.dismissedDreamIds.includes(d.id)
    && (!l.points || d.building_blocks.every(trustedLandscapeBlock)));
}

const LAND_MODES = {
  verdict: ['Want to try', 'Tried', 'Useful', 'Known', 'Deferred', '', 'Not for me'],
  score: ['Extract', 'Noise', 'Adopt', 'Plugin or skill', 'Product idea', 'Inspiration'],
  vitality: ['Maintained', 'Gone quiet', 'Active', 'New', 'One burst'],
};
function landscapeColor(p, mark) {
  const l = LANDSCAPE;
  if (l.highlight && !l.highlight.groups.has(p.g[l.level])) return 12;
  if (l.color === 'region') return p.g[l.level] % 12;
  if (l.color === 'vitality') return ({active: 2, maintained: 0, 'gone-quiet': 1, new: 3, 'one-burst': 4})[p.vit] ?? 12;
  if (l.color === 'score') {
    if (p.cls) return ({ADOPT: 2, EXTRACT: 0, NOISE: 1, 'PLUGIN/SKILL': 3, 'FORK/PRODUCT': 4, INSPIRATION: 5})[p.cls] ?? 12;
    if (p.score == null) return 12;
    const {high, extract} = D.settings.bands || {};
    return p.score >= high ? 2 : p.score >= extract ? 0 : 1;
  }
  if (mark.verdict) return mark.verdict === 'useful' ? 2 : 6;
  if (mark.want) return 0;
  if (mark.tried) return 1;
  if (mark.known) return 3;
  return mark.deferral ? 4 : 12;
}
function inLandscapeScope(p, mark) {
  const l = LANDSCAPE;
  if (p.quarantined && !l.quarantine) return false;
  if (l.isolated != null && l.isolated !== p.g[l.level]) return false;
  if (l.scope === 'radar') return p.onRadar || p.inLib || p.src?.some(s => ['radar_lists', 'radar_state', 'library'].includes(s));
  if (l.scope === 'useful') return p.inLib || p.src?.includes('library') || mark.verdict === 'useful';
  if (l.scope === 'unmarked') return !landscapeKnown(mark);
  return true;
}

function landscapeBuckets() {
  const l = LANDSCAPE;
  l.buckets = LAND_COLORS.map(() => []);
  l.usefulCounts = new Map();
  l.coords.fill(NaN);
  l.points.forEach((p, i) => {
    if (p.quarantined && !l.quarantine) return;
    const group = p.g[l.level], mark = marksOf(p.canonical);
    if (mark.verdict === 'useful') l.usefulCounts.set(group, (l.usefulCounts.get(group) || 0) + 1);
    if (!inLandscapeScope(p, mark)) return;
    l.buckets[landscapeColor(p, mark)].push(i);
  });
}
function drawLandscape(canvas) {
  const l = LANDSCAPE, xy = l.coords;
  const w = canvas.clientWidth, h = canvas.clientHeight, ratio = Math.min(devicePixelRatio, 2);
  if (!canvas.isConnected || !w || !h) return;
  if (canvas.width !== Math.round(w * ratio)) canvas.width = Math.round(w * ratio);
  if (canvas.height !== Math.round(h * ratio)) canvas.height = Math.round(h * ratio);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const scale = l.scale = Math.min(w, h) * .88 * l.zoom;
  const dx = w / 2 - l.x * scale, dy = h / 2 - l.y * scale;
  for (const bucket of l.buckets) {
    for (const i of bucket) {
      xy[i * 2] = l.points[i].x * scale + dx;
      xy[i * 2 + 1] = l.points[i].y * scale + dy;
    }
  }
  const style = getComputedStyle(canvas);
  const ink = style.getPropertyValue('--ink'), accent = style.getPropertyValue('--accent-ink');
  if (l.links) {
    ctx.beginPath();
    for (const [a, b, sim] of l.edges) {
      if (sim < LAND_LINKS[l.links]) break;
      if (!Number.isFinite(xy[a * 2] + xy[b * 2])) continue;
      ctx.moveTo(xy[a * 2], xy[a * 2 + 1]);
      ctx.lineTo(xy[b * 2], xy[b * 2 + 1]);
    }
    ctx.strokeStyle = ink;
    ctx.globalAlpha = .16;
    ctx.stroke();
  }
  const radius = Math.min(5, (l.points.length > 3000 ? 1.7 : 3) * Math.sqrt(l.zoom));
  l.buckets.forEach((bucket, color) => {
    if (!bucket.length) return;
    ctx.beginPath();
    for (const i of bucket) {
      const x = xy[i * 2], y = xy[i * 2 + 1];
      if (x < -5 || y < -5 || x > w + 5 || y > h + 5) continue;
      ctx.moveTo(x + radius, y);
      ctx.arc(x, y, radius, 0, Math.PI * 2);
    }
    ctx.fillStyle = LAND_COLORS[color];
    ctx.globalAlpha = l.highlight && color === 12 ? .18 : .92;
    ctx.fill();
  });
  ctx.globalAlpha = 1;
  ctx.font = '600 12px system-ui';
  const boxes = [];
  for (const g of l.levels[l.level].groups) {
    if (l.isolated != null && g.id !== l.isolated) continue;
    if (l.highlight && !l.highlight.groups.has(g.id)) continue;
    const i = l.indexByKey.get(repoKey(g.medoid)), x = xy[i * 2], y = xy[i * 2 + 1] - 24;
    if (!Number.isFinite(x) || x < 0 || x > w || y < 0 || y > h) continue;
    const label = landscapeLabel(g), width = Math.min(w - 8, ctx.measureText(label).width + 12);
    const left = Math.max(4, Math.min(w - width - 4, x - width / 2));
    if (boxes.some(b => Math.abs(b.y - y) < 22 && left < b.end && left + width > b.left)) continue;
    boxes.push({left, end: left + width, y});
    ctx.fillStyle = style.getPropertyValue('--raised');
    ctx.fillRect(left, y, width, 18);
    ctx.fillStyle = ink;
    ctx.fillText(label, left + 6, y + 13, width - 12);
  }
  const selected = l.highlight?.indices || [l.indexByKey.get(l.selectedRepo)];
  ctx.lineWidth = 2;
  ctx.strokeStyle = accent;
  ctx.beginPath();
  let prev;
  for (const i of selected) {
    const x = xy[i * 2], y = xy[i * 2 + 1];
    if (!Number.isFinite(x)) continue;
    if (prev) {
      ctx.moveTo(prev.x, prev.y);
      ctx.quadraticCurveTo((prev.x + x) / 2, Math.min(prev.y, y) - 48, x, y);
    }
    ctx.moveTo(x + 8, y);
    ctx.arc(x, y, 8, 0, 2 * Math.PI);
    prev = {x, y};
  }
  ctx.stroke();
  ctx.lineWidth = 1;
}

function bindLandscapeCanvas(canvas) {
  const l = LANDSCAPE;
  let frame = 0, drag;
  function draw() {
    if (!frame) frame = requestAnimationFrame(() => { frame = 0; drawLandscape(canvas); });
  }
  function zoom(factor, x = 0, y = 0) {
    const next = Math.max(.5, Math.min(60, l.zoom * factor));
    const offset = (1 - l.zoom / next) / l.scale;
    l.x += x * offset;
    l.y += y * offset;
    l.zoom = next;
    draw();
  }
  function control(action) {
    if (action === 'reset') Object.assign(l, {zoom: 1, x: .5, y: .5});
    else zoom(action === 'in' ? 1.4 : 1 / 1.4);
    draw();
  }
  ACT['land-zoom'] = el => control(el.dataset.zoom);
  canvas.onwheel = e => {
    e.preventDefault();
    zoom(Math.exp(-e.deltaY * .0015), e.offsetX - canvas.clientWidth / 2, e.offsetY - canvas.clientHeight / 2);
  };
  canvas.onkeydown = e => {
    const action = ({'+': 'in', '=': 'in', '-': 'out', '0': 'reset'})[e.key];
    if (action) control(action);
    else if (e.key.startsWith('Arrow')) {
      l.x += ((e.key === 'ArrowRight') - (e.key === 'ArrowLeft')) * 40 / l.scale;
      l.y += ((e.key === 'ArrowDown') - (e.key === 'ArrowUp')) * 40 / l.scale;
      draw();
    } else return;
    e.preventDefault();
    e.stopPropagation();
  };
  canvas.onpointerdown = e => {
    canvas.setPointerCapture(e.pointerId);
    drag = {x: e.clientX, y: e.clientY, cx: l.x, cy: l.y};
  };
  canvas.onpointermove = e => {
    if (!drag) return;
    l.x = drag.cx - (e.clientX - drag.x) / l.scale;
    l.y = drag.cy - (e.clientY - drag.y) / l.scale;
    draw();
  };
  canvas.onpointercancel = () => { drag = null; };
  canvas.onpointerup = e => {
    const click = drag && Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 5;
    drag = null;
    if (!click) return;
    let best = 144, point;
    for (let i = 0; i < l.points.length; i++) {
      const dist = (l.coords[i * 2] - e.offsetX) ** 2 + (l.coords[i * 2 + 1] - e.offsetY) ** 2;
      if (dist < best) { best = dist; point = l.points[i]; }
    }
    if (point) {
      l.selectedRepo = point.canonical;
      go(landscapeHref(point.canonical));
    }
  };
  l.observer?.disconnect();
  l.observer = new ResizeObserver(draw);
  l.observer.observe(canvas);
  draw();
}

function landscapeControls() {
  const l = LANDSCAPE;
  function segment(field, label, options) {
    return `<div class="land-options" role="group" aria-label="${label}">${Object.entries(options).map(([id, title]) =>
      `<button class="btn sm ghost" data-act="land-option" data-field="${field}" data-id="${id}" aria-pressed="${id === l[field]}">${title}</button>`).join('')}</div>`;
  }
  const legend = LAND_MODES[l.color];
  return `<div class="land-controls">
    <div class="actions">${segment('scope', 'Scope', {all: 'All indexed', radar: 'On radar & library', useful: 'Library & Useful', unmarked: 'Unmarked'})}
      <label><input type="checkbox" id="land-quarantine" data-change="land-quarantine" ${l.quarantine ? 'checked' : ''}> Include quarantined</label></div>
    <div class="actions">${segment('color', 'Color mode', {region: 'Region', verdict: 'Verdict & marks', score: 'Score / kind', vitality: 'Vitality'})}
      <label>Ward regions · ${n(l.levels[l.level].count)}<input type="range" id="land-level" data-change="land-level" min="0" max="${l.levels.length - 1}" value="${l.level}"></label>
      <label>Similarity links · ${l.links ? LAND_LINKS[l.links].toFixed(2) : 'off'}<input type="range" id="land-links" data-change="land-links" min="0" max="6" value="${l.links}"></label></div>
    <div class="actions"><form data-submit="land-search" class="actions"><input class="input" type="search" required aria-label="Jump to repo" placeholder="Repo name or description"><button class="btn sm">Jump</button></form>
      ${['in', 'out', 'reset'].map((v, i) => `<button class="btn sm" data-act="land-zoom" data-zoom="${v}">${['+', '−', 'Reset'][i]}</button>`).join('')}
      <span class="small muted">Drag to pan · Scroll to zoom</span>
      ${l.highlight ? '<button class="btn sm" data-act="land-clear">Clear highlight</button>' : ''}</div>
    ${legend ? `<div class="land-legend">${legend.map((label, i) => label && `<span><i style="background:${LAND_COLORS[i]}"></i>${label}</span>`).join('')}<span><i style="background:${LAND_COLORS[12]}"></i>Other</span></div>` : ''}
  </div>`;
}
function landscapeRegions() {
  const l = LANDSCAPE;
  return `<aside class="land-regions" data-scroll="land-regions"><h2>Regions</h2>
    ${l.levels[l.level].groups.map(g => `<div class="land-region">
      <button class="land-isolate" aria-pressed="${g.id === l.isolated}" data-act="land-isolate" data-id="${attr(g.id)}">
        <i style="background:${LAND_COLORS[g.id % 12]}"></i><strong>${esc(landscapeLabel(g))}</strong>
        ${g.provenance === 'human_curated' ? '<span class="chip">Custom</span>' : ''}
        <span class="small muted">${esc(g.words.join(' · '))}</span>
        <span class="small">${n(g.size)} repos · ${l.usefulCounts.get(g.id) || 0} Useful · ${Number(g.cohesion).toFixed(2)} cohesion</span>
      </button><button class="btn sm ghost" data-act="land-rename" data-id="${attr(g.id)}">Rename</button></div>`).join('')}</aside>`;
}
function landscapeInspector(p) {
  if (!p) return '<p class="muted">Select a dot to see its repo and closest neighbors. Select a region to isolate it.</p>';
  const name = p.canonical, nb = meaningNeighbors(name)[0];
  return `<section class="land-inspector"><div class="actions"><h2>${esc(p.t || name)}</h2><span class="chip">${esc(landscapeLabel(landscapeGroup(p)))}</span>
    ${[p.lang, p.cls, p.vit, p.archived && 'Archived', p.quarantined && 'Quarantined', p.inLib && 'Library', p.inst,
       p.stars != null && n(p.stars) + ' stars'].filter(Boolean).map(t => `<span class="chip">${esc(t)}</span>`).join('')}</div>
    <p class="ink2">${esc(name)} · ${esc(p.s)}</p>${markBar(name, false)}
    <div class="actions">${nb ? landscapeCompare(name, nb.name) : `<button class="btn" data-act="compare-with" data-name="${attr(name)}">Compare</button>`}
      <button class="btn" data-act="defer-repo" data-name="${attr(name)}">Defer / Watch</button>
      <button class="btn" data-act="add-idea" data-name="${attr(name)}">Add to idea</button>
      ${liveLandscapeSlug(p) ? `<button class="btn" data-act="land-library" data-name="${attr(name)}">Open library page</button>` : ''}
      <a class="btn" href="#/library/repo/${attr(name)}">Open repo page</a>
      <a class="btn ghost" target="_blank" rel="noopener" href="https://github.com/${attr(name)}">Open on GitHub</a></div>
    ${closestMeaningSection(name, 8)}</section>`;
}
function liveLandscapeSlug(p) {
  return p?.libSlug && !S.lib[p.libSlug]?.merged ? p.libSlug : null;
}
async function loadLandscapePage(name) {
  const slug = liveLandscapeSlug(landscapePoint(name));
  if (!slug) throw new Error('This page is no longer available.');
  if (!PAGES.has(slug)) {
    const result = await api('GET', '/api/library?q=' + encodeURIComponent(slug));
    const page = result.pages.find(p => p.slug === slug);
    if (!page) throw new Error('This page could not be loaded.');
    addLibraryPage(page);
  }
  return slug;
}
ACT['land-library'] = el => loadLandscapePage(el.dataset.name)
  .then(slug => go('#/library/page/' + encodeURIComponent(slug))).catch(e => toast(e.message, null));
function landscapeRepoLink(name) {
  return liveLandscapeSlug(landscapePoint(name))
    ? `<button class="btn sm ghost" data-act="land-library" data-name="${attr(name)}">Open ${esc(name)}</button>`
    : `<a class="btn sm ghost" href="${repoHref(name)}">Open ${esc(name)}</a>`;
}

function selectLandscape(point) {
  if (point.quarantined && !LANDSCAPE.quarantine) return toast('Include quarantined repos to show this point.', null);
  LANDSCAPE.selectedRepo = '';
  go(landscapeHref(point.canonical));
  $('#content').scrollTop = 0;
}
SUB['land-search'] = form => {
  const q = repoKey(form.querySelector('input').value.trim());
  const point = landscapePoint(q) || LANDSCAPE.points.find(p => repoKey(p.n + ' ' + p.t + ' ' + p.s).includes(q));
  if (point) selectLandscape(point);
  else toast('No matching repo', null);
};
ACT['land-option'] = el => { LANDSCAPE[el.dataset.field] = el.dataset.id; render(); };
ACT['land-isolate'] = el => {
  const l = LANDSCAPE, id = Number(el.dataset.id);
  Object.assign(l, {isolated: l.isolated === id ? null : id, highlight: null, zoom: 1, x: .5, y: .5});
  render();
};
CHG['land-quarantine'] = el => { LANDSCAPE.quarantine = el.checked; render(); };
CHG['land-level'] = el => { Object.assign(LANDSCAPE, {level: Number(el.value), isolated: null, highlight: null}); render(); };
CHG['land-links'] = el => { LANDSCAPE.links = Number(el.value); render(); };

function landscapeUndo(label, revert) {
  const entry = {label, revert: () => revert().catch(e => toast(restoreError(e), null))};
  UNDO.push(entry);
  toast(label, () => runUndo(entry));
}
async function writeLandscapeRegion(body) {
  const result = await api('POST', '/api/map/regions', body);
  const l = LANDSCAPE;
  l.regionNames = result.regionNames;
  if (l.points && result.generatedAt && result.generatedAt !== l.meta?.generated_at) {
    Object.assign(l, {points: null, level: 0, isolated: null, highlight: null});
    l.neighborCache.clear();
    await ensureLandscape();
  } else if (result.levels.length) {
    l.levels = result.levels;
    render();
  }
  return result.region;
}
function openRegionRenameModal(group) {
  const l = LANDSCAPE, before = l.regionNames.find(r => r.id === group.custom_id);
  const fields = {id: group.custom_id, group_id: group.id, level_count: l.levels[l.level].count,
    anchor_repos: group.anchors, auto_words: group.words.slice(0, 8).map(word => word.slice(0, 60)), medoid_repo: group.medoid};
  openModal(`<div class="dialog-head"><h2>Rename region</h2></div>
    <form class="dialog-body" data-submit="land-name" id="land-name"><label class="field">Region name
    <input class="input" required autofocus maxlength="80" value="${attr(landscapeLabel(group))}"></label></form>
    <div class="dialog-foot">${before ? '<button class="btn ghost" data-act="land-reset-name">Reset to automatic label</button>' : ''}
    <button class="btn" data-act="close">Cancel</button><button class="btn primary" form="land-name">Save name</button></div>`,
    {center: true, label: 'Rename region'});
  async function submit(body) {
    try {
      const saved = await writeLandscapeRegion(body);
      closeModal();
      landscapeUndo(saved ? 'Renamed region' : 'Reset region name', () => writeLandscapeRegion(
        before ? {...before, restore: !saved} : {id: saved.id, delete: true}));
    } catch (e) { toast(e.message, null); }
  }
  SUB['land-name'] = form => submit({...fields, name: form.querySelector('input').value});
  ACT['land-reset-name'] = () => submit({id: before.id, delete: true});
}
ACT['land-rename'] = el => openRegionRenameModal(LANDSCAPE.levels[LANDSCAPE.level].groups.find(g => g.id === Number(el.dataset.id)));

function landscapeBesideShelf() {
  return besideUseful().map(({repo, anchor, sim}) => `<article class="land-card">
    <strong>${esc(repo)}</strong><p class="ink2">${sim.toFixed(3)} similarity to ${esc(anchor)}</p>
    <div class="actions">${MARKS.slice(0, 3).map(m => `<button class="btn sm" data-act="mark" data-name="${attr(repo)}" data-m="${m.id}">${m.label}</button>`).join('')}
      ${landscapeCompare(repo, anchor)}<a class="btn sm ghost" href="${landscapeHref(repo)}">Show on map</a></div></article>`).join('')
    || '<p class="muted">No unmarked neighbors yet. Mark a repo Useful to look for more.</p>';
}
function landscapeTwinsShelf() {
  const l = LANDSCAPE;
  const thresholds = [...new Set([.90, .93, .95, D.mapSummary?.twinThreshold ?? .90])].filter(Number.isFinite).sort((a, b) => a - b);
  return `<div class="actions land-wide"><label>Minimum similarity <select class="input" id="land-threshold" data-change="land-threshold">
    ${thresholds.map(v => `<option value="${v}" ${v === l.threshold ? 'selected' : ''}>${Number.isInteger(v * 100) ? v.toFixed(2) : v}</option>`).join('')}</select></label>
    <label><input type="checkbox" id="land-hide" data-change="land-hide" ${l.hideCompared ? 'checked' : ''}> Hide already compared</label></div>
    ${nearTwins().map(({a, b, kind, sim}) => `<article class="land-card"><strong>${esc(a)} · ${esc(b)}</strong>
        <p>${sim.toFixed(3)} <span class="chip">${esc(kind.replaceAll('_', ' '))}</span></p>
        <div class="actions">${landscapeCompare(a, b)}
          ${landscapeRepoLink(a)}${landscapeRepoLink(b)}
          <a class="btn sm ghost" href="${landscapeHref(a)}">Show on map</a></div></article>`).join('') || '<p class="muted">No pairs match these filters.</p>'}`;
}
CHG['land-threshold'] = el => { LANDSCAPE.threshold = Number(el.value); render(); };
CHG['land-hide'] = el => { LANDSCAPE.hideCompared = el.checked; render(); };

function landscapeIdeaBadge(dream) {
  const pair = dream.building_blocks.map(b => canonicalCompareKey(b.repo));
  const match = D.ideas.find(idea => {
    const repos = new Set(ideaEvidence(idea).filter(row => row.kind === 'repo').map(evidenceKey));
    return pair.every(repo => repos.has(repo));
  });
  return match ? `<a class="chip" href="#/ideas/${encodeURIComponent(match.id)}/evidence">In Ideas · ${esc(match.title)}</a>` : '';
}

function landscapeDreamShelf() {
  const l = LANDSCAPE;
  return `<div class="actions land-wide"><button class="btn primary" data-act="land-dream" ${l.running ? 'disabled' : ''}>Dream new combinations</button>
    <span class="muted">${l.running ? 'Looking for connections…' : 'Pairs trusted repos from different regions. Deterministic fallback is always available.'}</span></div>
    ${visibleDreams().map(d => `<article class="land-card land-dream">
      <span class="chip">${d.provenance === 'llm_derived' ? 'Model-derived' : 'Deterministic'}</span>
      ${landscapeIdeaBadge(d)}<h2>${esc(d.title)}</h2><p>${esc(d.pitch)}</p><p class="ink2">${esc(d.gap)}</p>
      <div class="actions">${d.region_labels.map(t => `<span class="chip">${esc(t)}</span>`).join('')}</div>
      ${d.building_blocks.map(b => `<div class="land-block"><a href="${landscapeHref(b.repo)}">${esc(b.repo)}</a> ${esc(b.role || b.desc)}</div>`).join('')}
      <div class="actions"><button class="btn sm" data-act="land-highlight" data-id="${attr(d.id)}">Highlight on map</button>
        <button class="btn sm" data-act="land-promote" data-id="${attr(d.id)}">Promote to New Idea</button>
        <button class="btn sm ghost" data-act="land-dismiss" data-id="${attr(d.id)}">Dismiss</button></div></article>`).join('')
    || '<p class="muted">No proposals yet. Try combining holdings from two or more regions.</p>'}`;
}
ACT['land-dream'] = async () => {
  const l = LANDSCAPE;
  const ids = doc => landscapeProposals(doc).map(p => p.id).sort().join('|');
  const previous = ids(l.dreams);
  l.running = true;
  render();
  try {
    l.dreams = (await api('POST', '/api/map/dream', {})).dreams;
    l.highlight = null;
    toast(previous === ids(l.dreams)
      ? 'All current combinations are already shown. Dismiss one or add more Useful repos.'
      : 'Updated proposals', null);
  } catch (e) { toast(e.message, null); }
  finally { l.running = false; render(); }
};
ACT['land-clear'] = () => { LANDSCAPE.highlight = null; render(); };
ACT['land-highlight'] = el => {
  const l = LANDSCAPE, d = visibleDreams().find(d => d.id === el.dataset.id);
  const level = Math.max(0, l.levels.findLastIndex(v => v.count <= 32));
  const indices = d.building_blocks.map(b => l.indexByKey.get(landscapePoint(b.repo).canonical));
  const groups = new Set(indices.map(i => l.points[i].g[level]));
  Object.assign(l, {highlight: {id: d.id, groups, indices}, level, isolated: null, scope: 'all', color: 'region', zoom: 1, x: .5, y: .5});
  render();
  $('#land-canvas').scrollIntoView({block: 'center'});
};
async function dismissLandscapeDream(id, dismissed) {
  const result = await api('POST', '/api/map/dream/dismiss', {id, dismissed});
  LANDSCAPE.dismissedDreamIds = result.dismissedDreamIds;
  if (LANDSCAPE.highlight?.id === id) LANDSCAPE.highlight = null;
  render();
}
ACT['land-dismiss'] = el => {
  const id = el.dataset.id;
  dismissLandscapeDream(id, true).then(() => landscapeUndo('Dismissed proposal', () => dismissLandscapeDream(id, false)))
    .catch(e => toast(e.message, null));
};
ACT['land-promote'] = el => {
  const proposal = visibleDreams().find(d => d.id === el.dataset.id);
  if (!proposal) return;
  const draft = {title: proposal.title.slice(0, 80), pitch: proposal.pitch.slice(0, 600), problem: proposal.gap.slice(0, 1200)};
  return promoteLandscapeDream(proposal, draft, el);
};

function openPromoteDreamModal(proposal, draft) {
  openNewIdea(draft.pitch, edited => promoteLandscapeDream(proposal, edited, $('[data-act=idea-create]')));
  $('#ni-title').value = draft.title;
  $('#ni-problem').value = draft.problem;
  $('#ni-title').select();
  toast('That idea name is taken. Choose another name to keep these building blocks.', null);
}

async function promoteLandscapeDream(d, draft, el) {
  if (el.disabled) return;
  el.disabled = true;
  try {
    const rec = await api('POST', '/api/idea', draft);
    if (LAYER.modal?.el.contains(el)) closeModal(true);
    D.ideas.push(rec);
    S.ideaOrder.push(rec.id);
    ideaState(rec.id).added = d.building_blocks.filter(trustedLandscapeBlock).map(b => ({
      id: 'add-' + uid(), name: b.repo, kind: 'repo', rel: 'build', source: 'Cross-region dreaming',
      why: b.role || b.desc || '', link: 'https://github.com/' + b.repo, stars: landscapePoint(b.repo).stars,
    }));
    save();
    landscapeUndo('Created idea ' + rec.title, async () => {
      await api('POST', '/api/idea/remove', {id: rec.id});
      D.ideas = D.ideas.filter(i => i.id !== rec.id);
      S.ideaOrder = S.ideaOrder.filter(id => id !== rec.id);
      delete S.ideas[rec.id];
      save();
      if (ROUTE.place === 'ideas' && ROUTE.parts[0] === rec.id) go('#/map?shelf=dreams');
      else render();
    });
    go('#/ideas/' + rec.id + '/evidence');
  } catch (e) {
    el.disabled = false;
    if (e.status === 409 && e.message.includes('already exists')) openPromoteDreamModal(d, draft);
    else toast(e.message, null);
  }
}

function landscapeShelves(shelf) {
  const views = {beside: landscapeBesideShelf, twins: landscapeTwinsShelf, dreams: landscapeDreamShelf};
  return `<section class="land-shelves"><nav class="actions">${Object.entries(LAND_SHELVES).map(([id, label]) =>
    `<a href="#/map?shelf=${id}" class="btn ghost" ${shelf === id ? 'aria-current="page"' : ''}>${label}</a>`).join('')}</nav>
    <div class="land-cards">${views[shelf]()}</div></section>`;
}
ACT['land-retry'] = () => { ensureLandscape(); render(); };
VIEWS.map = {
  render(route) {
    const l = LANDSCAPE;
    if (!D.mapSummary?.available) return `<div class="page"><h1>Landscape map</h1>
      <section class="land-empty">${icon('map')}<h2>Build your first landscape</h2>
      <p>Place indexed repos by meaning to explore regions and compare close neighbors.</p>
      <code>python3 scripts/gitradar-map.py build --settings config/settings.json</code></section></div>`;
    if (l.error) return `<div class="page"><p>${esc(l.error)}</p><button class="btn" data-act="land-retry">Retry</button></div>`;
    const shelf = Object.hasOwn(LAND_SHELVES, route.q.get('shelf')) ? route.q.get('shelf') : 'beside';
    if (!l.points) return '<div class="page"><p>Loading landscape…</p></div>';
    const p = landscapePoint(route.q.get('sel'));
    const selected = p && (!p.quarantined || l.quarantine) ? p : null;
    if (l.highlight && !visibleDreams().some(d => d.id === l.highlight.id)) l.highlight = null;
    l.focusSelection = Boolean(selected && selected.canonical !== l.selectedRepo);
    if (l.focusSelection) {
      Object.assign(l, {x: selected.x, y: selected.y});
      if (!inLandscapeScope(selected, marksOf(selected.canonical))) {
        Object.assign(l, {scope: 'all', isolated: null, highlight: null});
      }
    }
    l.selectedRepo = selected?.canonical || '';
    landscapeBuckets();
    return `<div class="page landscape"><div class="page-head"><div class="titles"><h1>Landscape map</h1>
      <p class="sub">${n(l.buckets.reduce((sum, b) => sum + b.length, 0))} of ${n(l.points.length)} indexed repos · Nearby dots share meaning</p></div></div>
      ${landscapeControls()}<div class="land-plot"><canvas id="land-canvas" tabindex="0" aria-label="Repository landscape. Arrow keys pan, plus and minus zoom, zero resets."></canvas>
      ${landscapeRegions()}</div>${landscapeInspector(selected)}${landscapeShelves(shelf)}</div>`;
  },
  after() {
    if (!LANDSCAPE.points && D.mapSummary?.available && !LANDSCAPE.error) ensureLandscape();
    const canvas = $('#land-canvas');
    if (canvas) bindLandscapeCanvas(canvas);
    if (canvas && LANDSCAPE.focusSelection) canvas.scrollIntoView({block: 'center'});
  },
};
