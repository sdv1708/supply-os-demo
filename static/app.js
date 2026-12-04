const $ = (selector) => document.querySelector(selector);
const dateFormat = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 });
const integer = new Intl.NumberFormat('en-US');
const unknown = '—';
const statuses = {
  transfer_ready: ['Transfer recommended', 'ready'], applied: ['Transfer approved', 'good'],
  already_covered: ['Already covered', 'good'], no_impact: ['No additional shortage', 'good'],
  needs_review: ['Needs review', 'review'], unrelated: ['Unrelated email', ''],
  no_feasible_transfer: ['No feasible transfer', 'review'], outside_horizon: ['Outside planning horizon', 'review'],
  analysis_failed: ['Analysis failed', 'review'], processing: ['Analyzing', ''], stale: ['Plan changed', 'review'],
};
const optionNames = { ship_now: 'Ship now', ship_at_first_shortage: 'Wait until first shortage' };
const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (character) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[character]);
const icon = (id) => `<svg aria-hidden="true"><use href="#${id}"/></svg>`;
const formatDate = (value) => value ? dateFormat.format(new Date(`${value}T12:00:00Z`)) : unknown;
const formatUnits = (value) => integer.format(value);

async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'The request could not be processed.');
  return result;
}

function showError(message = '') {
  $('#error').textContent = message;
  $('#error').hidden = !message;
}

function setBusy(button, busy, label) {
  button.disabled = busy;
  button.setAttribute('aria-busy', String(busy));
  button.querySelector('span').textContent = label;
}

function renderStart() {
  $('#results').innerHTML = `<div class="empty-impact">${icon('compare')}<h3>Compare the original and revised plans</h3><p class="empty-copy">Analyze a supplier email to see the effect on projected stock.</p></div>`;
}

function renderTrace(trace) {
  $('#trace-count').textContent = trace.length === 1 ? '1 step' : trace.length ? `${trace.length} steps` : '';
  $('#trace').innerHTML = trace.length ? trace.map((entry) => {
    const label = entry.step.replaceAll('_', ' ');
    const outcome = (statuses[entry.outcome]?.[0] ?? entry.outcome.replaceAll('_', ' ')).toLowerCase();
    const actor = entry.actor === 'model' ? 'AI tool call' : entry.mode;
    const details = [actor, outcome, `${entry.ms} ms`].filter(Boolean).join(' · ');
    return `<div class="trace-step">${icon('history')}<span>${escape(label)}</span><span class="trace-outcome">${escape(details)}</span></div>`;
  }).join('') : '<p class="trace-empty">Analysis steps appear here after you submit a message.</p>';
}

function chart(result, location) {
  const series = [
    { name: 'Original ETA', rows: result.original[location], color: '#b6d3f4', dash: '5 4' },
    { name: 'Revised ETA', rows: result.delayed[location], color: '#f3cc91', dash: '' },
    ...(result.mitigated ? [{ name: 'With transfer', rows: result.mitigated[location], color: '#76d77c', dash: '' }] : []),
  ];
  const days = series[0].rows;
  const peak = Math.max(120, ...series.flatMap((item) => item.rows.map((row) => row.stock)));
  const scale = Math.ceil(peak / 120) * 120;
  const bounds = { left: 38, right: 610, top: 12, bottom: 155 };
  const x = (index) => bounds.left + index / Math.max(days.length - 1, 1) * (bounds.right - bounds.left);
  const y = (quantity) => bounds.bottom - quantity / scale * (bounds.bottom - bounds.top);
  const grid = Array.from({ length: 5 }, (_, i) => scale * i / 4).map((quantity) =>
    `<path class="chart-grid" d="M${bounds.left} ${y(quantity)}H${bounds.right}"/><text class="chart-label" x="29" y="${y(quantity) + 3}" text-anchor="end">${quantity}</text>`).join('');
  const ticks = [...new Set([0, Math.round((days.length - 1) / 4), Math.round((days.length - 1) / 2), Math.round((days.length - 1) * .75), days.length - 1])];
  const dates = ticks.map((index) => `<text class="chart-label" x="${x(index)}" y="175" text-anchor="${index === 0 ? 'start' : index === days.length - 1 ? 'end' : 'middle'}">${formatDate(days[index].date)}</text>`).join('');
  const lines = series.map((item) => `<polyline class="chart-line" stroke="${item.color}" stroke-dasharray="${item.dash}" points="${item.rows.map((row, index) => `${x(index)},${y(row.stock)}`).join(' ')}"/>`).join('');
  return `<figure class="chart"><svg viewBox="0 0 620 183" role="img" aria-label="Projected end-of-day inventory across the planning window">${grid}${dates}${lines}</svg><figcaption class="legend">${series.map((item) => `<span><i style="--series:${item.color}"></i>${item.name}</span>`).join('')}</figcaption></figure>`;
}

function renderImpact(current) {
  const result = current.result;
  if (!result) {
    $('#results').innerHTML = `<div class="empty-impact">${icon(current.status === 'unrelated' ? 'inbox' : 'alert')}<h3>${escape(statuses[current.status]?.[0] ?? current.status)}</h3><p class="empty-copy">${escape(current.note)}</p></div>`;
    return;
  }
  const { purchase_order: order, item_name: item, warehouses } = current.snapshot;
  const destination = warehouses.find((warehouse) => warehouse.id === order.warehouse);
  const metrics = [
    ['Original ETA', formatDate(order.eta), ''], ['Revised ETA', formatDate(current.claim.new_eta), 'warn'],
    ['Unmet units on revised ETA', formatUnits(result.delayed_shortage), result.delayed_shortage ? 'warn' : 'success'],
  ];
  const risk = result.risk_dates.length ? ` Risk window ${formatDate(result.risk_dates[0])}–${formatDate(result.risk_dates.at(-1))}.` : '';
  $('#results').innerHTML = `
    <h3 class="impact-heading">${escape(item)}</h3>
    <p class="context">${escape(destination.name)} · ${escape(order.sku)} · PO ${escape(order.number)}, line ${escape(order.line)}</p>
    <div class="metrics">${metrics.map(([label, value, tone]) => `<div class="metric ${tone}"><label>${label}</label><strong>${value}</strong></div>`).join('')}</div>
    ${chart(result, order.warehouse)}
    <p class="impact-note">${escape(current.note)}${risk}</p>`;
}

function renderOptions(result) {
  if (!result?.options?.length) return '';
  const options = [{ id: 'keep', remaining_shortage: result.delayed_shortage, draft: { quantity: 0, cost_cents: 0 } }, ...result.options];
  return `<table class="options"><caption>Options compared</caption>
    <thead><tr><th scope="col">Action</th><th scope="col">Transfer units</th><th scope="col">Unmet units</th><th scope="col">Freight</th></tr></thead>
    <tbody>${options.map((option) => `<tr class="${option.id === result.selected_option ? 'selected' : ''}">
      <th scope="row">${escape(optionNames[option.id] ?? 'Keep current plan')}${option.id === result.selected_option ? ' <span>Selected</span>' : ''}</th>
      <td>${formatUnits(option.draft.quantity)}</td><td>${formatUnits(option.remaining_shortage)}</td><td>${currency.format(option.draft.cost_cents / 100)}</td>
    </tr>`).join('')}</tbody></table>`;
}

function renderOrder(current) {
  const panel = $('#decision');
  const label = $('#decision-state');
  const draft = current.draft;
  if (!draft) {
    const existing = current.result?.existing_transfers ?? [];
    label.textContent = current.status === 'already_covered' ? 'Keep current plan' : 'No transfer drafted';
    panel.innerHTML = existing.length && current.status === 'already_covered'
      ? `<h3 class="decision-title">The delayed shipment is already covered</h3><p class="empty-copy">Scheduled transfers ${escape(existing.map((order) => order.id).join(', '))} cover demand through the revised arrival. Projected unmet demand is zero.</p>`
      : `<p class="empty-copy">${escape(current.note ?? 'There is no transfer to review yet.')}</p>${renderOptions(current.result)}`;
    return;
  }
  const approved = current.status === 'applied';
  const canApprove = current.status === 'transfer_ready';
  const names = Object.fromEntries(current.snapshot.warehouses.map((warehouse) => [warehouse.id, warehouse.name]));
  const facts = [
    ['Departure', formatDate(draft.ship_date)], ['Arrival', formatDate(draft.arrival_date)],
    ['Estimated freight', currency.format(draft.cost_cents / 100)], ['Donor above floor', `${formatUnits(draft.donor_headroom)} units`],
  ];
  label.textContent = approved ? 'Scheduled' : canApprove ? 'Awaiting your approval' : 'Needs recalculation';
  panel.innerHTML = `
    <div class="draft-head"><div><h3>${approved ? 'Scheduled' : 'Move'} ${formatUnits(draft.quantity)} units from ${escape(names[draft.source])} to ${escape(names[draft.destination])}</h3>
    <p class="context">The transfer reduces projected unmet demand from ${formatUnits(current.result.delayed_shortage)} to ${formatUnits(current.result.remaining_shortage)} units.</p></div>
    ${approved ? `<strong class="draft-id">${escape(current.transfer_id)}</strong>` : ''}</div>
    ${renderOptions(current.result)}
    <dl class="draft-facts">${facts.map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join('')}</dl>
    ${canApprove ? `<button class="button primary" id="approve" type="button">${icon('shield')}<span>Approve transfer</span></button><p id="approval-error" class="error" role="alert" hidden></p>` : ''}`;
  if (canApprove) $('#approve').addEventListener('click', () => approve(current));
}

function renderCase(current) {
  const [label, tone] = statuses[current.status] ?? [current.status, ''];
  $('#status').className = `status ${tone}`;
  $('#status').textContent = label;
  $('#evidence-panel').hidden = !current.claim?.evidence;
  $('#evidence').textContent = current.claim?.evidence ?? '';
  $('#evidence-meta').textContent = current.claim?.po_number ? `PO ${current.claim.po_number} · quoted from original message` : 'Quoted from original message';
  $('#analyze').classList.toggle('primary', current.status !== 'transfer_ready');
  renderTrace(current.trace ?? []);
  renderImpact(current);
  renderOrder(current);
}

async function approve(current) {
  const button = $('#approve');
  setBusy(button, true, 'Approving…');
  try {
    await api(`/proposals/${current.proposal_id}/approve`, { revision: current.revision });
    renderCase(await api(`/cases/${current.id}`));
  } catch (error) {
    setBusy(button, false, 'Approve transfer');
    const message = $('#approval-error');
    message.textContent = error.message;
    message.hidden = false;
  }
}

$('#load-sample').addEventListener('click', () => {
  $('#message').value = 'Hi team,\n\nQuick update from Summit Nutrition. PO 2724 will now arrive on December 13, 2026. The original December 6 appointment has been released.\n\nThanks,\nMaya';
  $('#message').focus();
});

$('#case-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  showError();
  const button = $('#analyze');
  const approveButton = $('#approve');
  if (approveButton) approveButton.disabled = true;
  setBusy(button, true, 'Analyzing…');
  try {
    const current = await api('/cases', { body: $('#message').value });
    history.replaceState(null, '', `/?case=${encodeURIComponent(current.id)}`);
    renderCase(current);
  } catch (error) {
    if (approveButton) approveButton.disabled = false;
    showError(error.message);
  } finally {
    setBusy(button, false, 'Analyze email');
  }
});

renderStart();
api('/desk').then(async ({ plan, orders, mode }) => {
  $('#mode').textContent = mode === 'local rules' ? 'Local parser' : mode;
  $('#horizon').textContent = `Plan window · ${formatDate(plan.as_of)}–${formatDate(plan.through)}`;
  $('#order-hint').textContent = `Demo order · PO ${orders[0].number}`;
  const caseId = new URLSearchParams(location.search).get('case');
  if (caseId && /^[a-f0-9]{32}$/.test(caseId)) {
    const current = await api(`/cases/${caseId}`);
    $('#message').value = current.body;
    renderCase(current);
  }
}).catch((error) => showError(error.message));
