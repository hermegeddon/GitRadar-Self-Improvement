/* Both lists use the same readings. Stale vitality is unknown for filtering and ranking. */
function vitality(row) {
  return row.vitality_stale ? 'unknown' : row.vitality_tier || 'unknown';
}
function mostAlive(a, b) {
  const alive = row => ['active', 'new', 'maintained'].includes(vitality(row));
  const name = row => repoKey(row.full_name || row.repo || row.title);
  return alive(b) - alive(a)
    || (b.readiness_score ?? -1) - (a.readiness_score ?? -1)
    || (b.commit_days_14d ?? -1) - (a.commit_days_14d ?? -1)
    || (b.last_commit_date || '').localeCompare(a.last_commit_date || '')
    || (b.score ?? -1) - (a.score ?? -1)
    || name(a).localeCompare(name(b)) || (a.slug || '').localeCompare(b.slug || '');
}
function matchesSignals(row, filters, view = 'today') {
  if (view !== 'library' && !showingQuarantined(filters) && isQuarantined(row)) return false;
  if (filters.lineage === 'replaced') {
    if (!row.replaced_repos?.length) return false;
  } else if (filters.lineage && row.lineage_kind !== filters.lineage) return false;
  if (filters.hide && row.install_status === 'installed') return false;
  if (filters.vitality && vitality(row) !== filters.vitality) return false;
  if (filters.platform && (row.platform_fit || 'unknown') !== filters.platform) return false;
  if (filters.buy && (row.buy_in || 'unknown') !== filters.buy) return false;
  if (filters.week && !row.weekly_activity) return false;
  if (filters.week && filters.week !== 'any' && row.weekly_activity.activity_kind !== filters.week) return false;
  const flags = row.caution_flags;
  if (filters.flags === 'none') return flags?.length === 0;
  if (filters.flags === 'any') return flags?.length > 0;
  return !filters.flags || flags?.includes(filters.flags);
}
function signalBadges(row) {
  const labels = ['Vitality ' + vitality(row) + (row.vitality_stale ? ' (stale)' : '')];
  const parent = row.parent_display_name || row.parent_repo;
  if (row.lineage_kind === 'meaningful_fork' && parent) labels.push('Fork of ' + parent);
  if (row.replaced_repos?.length) labels.push(`Canonical (${row.replaced_repos.length} replaced)`);
  if (row.lineage_kind === 'renamed_or_transferred' && row.canonical_display_name) labels.push('Moved to ' + row.canonical_display_name);
  if (isQuarantined(row)) labels.push('⚠ Quarantined impersonator' + (parent ? ' of ' + parent : ''));
  if (row.relevance_score != null) labels.push('Relevance ' + row.relevance_score);
  if (row.readiness_score != null) labels.push('Readiness ' + row.readiness_score);
  if (row.star_farm_penalty > 0) labels.push('⚠ Star farm penalty ' + row.star_farm_penalty);
  for (const value of [row.platform_fit, row.buy_in, row.install_status]) {
    if (value && value !== 'unknown') labels.push(value);
  }
  if (row.caution_flags == null) labels.push('Cautions unknown');
  else if (!row.caution_flags.length) labels.push('No cautions');
  else labels.push(...row.caution_flags.map(flag => '⚠ ' + flag));
  if (row.activity_kind) labels.push('Pitch ' + row.activity_kind);
  if (row.weekly_activity) labels.push('Weekly ' + (row.weekly_activity.activity_kind || 'unknown'));
  const rubric = row.rubric_total == null ? '' :
    `<span class="prov-chip prov-llm" data-provenance="llm_derived">Rubric ${esc(row.rubric_total)}/12 (AI)</span>`;
  return `<div class="signals">${rubric}${labels.map(label => `<span class="chip ${label.startsWith('⚠') ? 'st-warn' : ''}">${esc(label)}</span>`).join('')}</div>`;
}

function relationPills(relations) {
  return (relations || []).map(edge => {
    const verified = edge.provenance === 'human_curated' && edge.verified;
    const label = verified ? 'verified' : '(unverified hint)';
    return `<span class="chip">${esc(edge.source_key)} ${esc(edge.relation_type)} ${esc(edge.target_key)} ${label}</span>`;
  }).join('');
}
function subjectSection(row) {
  const links = relationPills(row.repo_relations);
  if (!(row.subjects?.length >= 2)) return links;
  return `${links}<section class="section subject-list"><h2>Skills &amp; plugins (${row.subjects.length})</h2>
    ${row.subjects.map(s => `<div class="section"><strong>${esc(s.name || s.subdir)}</strong>
      <div class="muted small">${esc(s.kind)} · ${esc(s.subdir)}</div>
      <p>${esc(s.description)}</p>${relationPills(s.relations)}
      <div class="markbar" role="group" aria-label="${attr(s.subject_key)}">${MARKS.filter(m => m.axis === 'verdict').map(m =>
        `<button class="markbtn" data-act="mark" data-m="${m.id}" data-name="${attr(s.subject_key)}"
          aria-pressed="${isMarked(s.subject_key, m)}">${esc(m.label)}</button>`).join('')}</div></div>`).join('')}
  </section>`;
}

function lineageNotes(row) {
  const parent = row.parent_display_name || row.parent_repo;
  const notes = [];
  if (row.replaced_repos?.length) {
    const names = row.replaced_repos.map(x => `${x.full_name} (${x.lineage_kind.replaceAll('_', ' ')})`);
    notes.push(`<p class="small">Replaced ${esc(names.join(', '))} with canonical upstream.</p>`);
  }
  if (row.lineage_kind === 'meaningful_fork' && parent) {
    notes.push(`<p>Fork of <a href="https://github.com/${attr(parent)}" target="_blank" rel="noopener">${esc(parent)}</a></p>`);
  }
  if (isQuarantined(row)) {
    notes.push(`<div class="note warn">Quarantined because the project text or activity suggests impersonation.
      ${parent ? 'Impersonates ' + esc(parent) + '.' : ''} Verify the source before using it.</div>`);
  }
  return notes.join('');
}

function signalControls(view, rows, filters) {
  const qCount = rows.filter(isQuarantined).length;
  const flags = new Set(rows.flatMap(row => row.caution_flags || []));
  if (filters.flags) flags.add(filters.flags);
  flags.delete('none');
  flags.delete('any');
  const cautionChoices = ['none', 'any'].concat([...flags].sort());
  function select(key, label, values, placeholder = label) {
    return `<select class="input" data-change="signals" data-view="${view}" data-k="${key}" aria-label="${label}">
      <option value="">${placeholder}</option>${values.map(value =>
        `<option value="${attr(value)}" ${filters[key] === value ? 'selected' : ''}>${esc(value === 'alive' ? 'Most alive' : value)}</option>`).join('')}</select>`;
  }
  const cache = D.localInstalls;
  const stats = cache?.stats || {};
  const summary = !cache || cache.missing ? 'No inventory' :
    `${stats.installed || 0} installed · ${stats.cloned || 0} cloned · ${stats.overlaps || 0} overlaps${cache.stale ? ' · stale' : ''}`;
  return `<div class="actions signal-controls">
    ${select('vitality', 'Vitality', ['active', 'new', 'maintained', 'gone-quiet', 'one-burst', 'unknown'])}
    ${select('platform', 'Platform fit', ['windows-ok', 'linux-or-wsl', 'macos-only', 'unknown'])}
    ${select('buy', 'Buy-in', ['self-contained', 'paid-api', 'hardware', 'external-service', 'unknown'])}
    ${select('flags', 'Cautions', cautionChoices)}
    ${select('lineage', 'Lineage', ['canonical', 'meaningful_fork', 'replaced', 'suspected_impersonator'])}
    ${view === 'today' ? `<label class="actions small"><input type="checkbox" data-change="signals" data-view="${view}" data-k="quarantined" ${filters.quarantined ? 'checked' : ''}> Show quarantined${qCount ? ` (${qCount})` : ''}</label>` : ''}
    ${select('week', 'Weekly activity', ['any', 'substantive_update', 'minor_or_code_push', 'new'])}
    ${view === 'today' ? select('order', 'Order', ['alive'], 'Scan order') : ''}
    <label class="actions small"><input type="checkbox" data-change="signals" data-view="${view}" data-k="hide" ${filters.hide ? 'checked' : ''}> Hide installed</label>
    <button class="btn sm" data-act="refresh-installs" ${refreshingInstalls ? 'disabled' : ''}>Refresh local installs</button>
    <span class="small muted" role="status">${esc(summary)}</span></div>`;
}
CHG.signals = el => {
  const ui = el.dataset.view === 'today' ? TODAY_UI : LIB_UI;
  ui.signals[el.dataset.k] = el.type === 'checkbox' ? el.checked : el.value;
  if (ui === TODAY_UI) ui.sel = null;
  else ui.shown = 60;
  render();
};

let refreshingInstalls = false;
ACT['refresh-installs'] = async () => {
  if (refreshingInstalls) return;
  refreshingInstalls = true;
  render();
  try {
    const {localInstalls, repos, overlaps} = await api('POST', '/api/local-installs/refresh', {});
    D.localInstalls = localInstalls;
    // History and the repo index hold copies, including pages loaded by full search.
    for (const rows of [...Object.values(D.finds), discoveryHistory, REPOS.values(), D.library]) {
      for (const row of rows) {
        const key = repoKey(row.full_name || row.repo);
        const name = key.split('/')[1];
        const exact = repos[key];
        const overlap = name && Object.hasOwn(overlaps, name) ? overlaps[name] : null;
        row.install_status = exact?.status || (overlap ? 'possible_overlap' : null);
        row.install_source = (exact || overlap)?.source_kind || null;
      }
    }
  } catch (error) {
    toast(error.message, null);
  } finally {
    refreshingInstalls = false;
    render();
  }
};
