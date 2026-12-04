const $ = (selector) => document.querySelector(selector);
const id = () => crypto.randomUUID().replaceAll('-', '');
const number = new Intl.NumberFormat('en-US');
const date = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 });
const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (character) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[character]);
const icon = (name) => `<svg aria-hidden="true"><use href="#${name}"/></svg>`;
const shortDate = (day) => date.format(new Date(day.length === 10 ? `${day}T12:00:00Z` : `${day.replace(' ', 'T').replace(/Z$/, '')}Z`));
const suggestions = [
  ['Test a promotion', 'If our East Coast creatine promo sells 50 extra units per day from Dec 12 through Dec 14, can we cover it? Show what we could transfer from West Coast.'],
  ['Check a supplier delay', 'Find the latest supplier update for PO 2724 and tell me what is at risk. Prepare a dispatch for approval if a new transfer can help or if a transfer covering this shortage is already scheduled.'],
  ['Check current stock', 'How many units are on hand, available, and in transit by warehouse right now?'],
  ['Check open orders', 'What are the latest open purchase orders and transfer orders for the selected product?'],
  ['Draft a supplier reply', 'Find the latest update for PO 2724 and draft a reply confirming we received the new date.'],
];

let thread = localStorage.getItem('transfer-desk-thread') || id();
localStorage.setItem('transfer-desk-thread', thread);
let sending = false;
let inventory;
let selectedSku = '';
let inventoryRequest = 0;
let conversation = { turns: [], actions: [] };
let mail = { inbox: [], outbox: [] };
let folder = 'inbox';
let selectedMail;

async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(typeof data.detail === 'string' ? data.detail : (data.detail?.[0]?.msg ?? 'The request failed.'));
    error.status = response.status;
    throw error;
  }
  return data;
}

function showError(selector, message = '') {
  const element = $(selector);
  element.textContent = message;
  element.hidden = !message;
}

function warehouseName(code) {
  return inventory?.warehouses.find((item) => item.id === code)?.name || code;
}

function warehouseBars(warehouses) {
  const scale = Math.max(1, ...warehouses.map((row) => row.on_hand + row.in_transit));
  return warehouses.map((row) => {
    const parts = [['Available', row.available, '#b6d3f4'], ['Reserved', row.reserved, '#809dc7'], ['In transit', row.in_transit, '#f3cc91']];
    const legend = parts.map(([label, value, color]) => `<span><i style="--series:${color}"></i>${number.format(value)} ${label.toLowerCase()}</span>`).join('');
    const bars = parts.filter(([, value]) => value > 0).map(([, value, color]) => `<span class="stock-segment" style="width:${value / scale * 100}%;--series:${color}"></span>`).join('');
    return `<div class="stock-bar"><header><strong>${escape(row.name)}</strong><span class="muted">${number.format(row.on_hand)} on hand · ${number.format(row.floor)} safety stock</span></header><div class="stock-rail" aria-hidden="true">${bars}</div><p class="stock-detail">${legend}</p></div>`;
  }).join('');
}

function projectionChart(data) {
  if (!data.projection) return '<p class="empty-copy">A purchase plan is needed for an inventory projection.</p>';
  const rows = data.warehouses.map((warehouse, index) => ({
    label: warehouse.name, days: data.projection.warehouses[warehouse.id] ?? [], color: ['#b6d3f4', '#76d77c'][index % 2],
  })).filter((warehouse) => warehouse.days.length);
  if (!rows.length) return '<p class="empty-copy">No projected balances for this item.</p>';
  const days = rows[0].days;
  const peak = Math.max(1, ...rows.flatMap((row) => row.days.map((day) => day.stock)));
  const max = Math.ceil(peak / 100) * 100;
  const x = (index) => 40 + index / Math.max(days.length - 1, 1) * 572;
  const y = (value) => 164 - value / max * 151;
  const grid = Array.from({ length: 5 }, (_, index) => max * index / 4).map((value) =>
    `<path class="chart-grid" d="M40 ${y(value)}H612"/><text class="chart-label" x="33" y="${y(value) + 3}" text-anchor="end">${number.format(value)}</text>`).join('');
  const tickIndexes = [...new Set(Array.from({ length: 5 }, (_, index) => Math.round((days.length - 1) * index / 4)))];
  const ticks = tickIndexes.map((index) => `<text class="chart-label" x="${x(index)}" y="182" text-anchor="${index === 0 ? 'start' : index === days.length - 1 ? 'end' : 'middle'}">${escape(shortDate(days[index].date))}</text>`).join('');
  const lines = rows.map((row) => `<polyline class="chart-line" stroke="${row.color}" points="${row.days.map((day, index) => `${x(index)},${y(day.stock)}`).join(' ')}"/>`).join('');
  const gaps = rows.flatMap((row) => row.days.flatMap((day, index) => day.unmet ? [`<circle cx="${x(index)}" cy="${y(day.stock)}" r="3.6" fill="#f3cc91"><title>${escape(row.label)} · ${escape(shortDate(day.date))} · ${number.format(day.unmet)} units short</title></circle>`] : [])).join('');
  const legend = rows.map((row) => `<span><i style="--series:${row.color}"></i>${escape(row.label)}</span>`).join('') + (gaps ? '<span><i style="--series:#f3cc91"></i>Shortage</span>' : '');
  const eta = `${data.projection.revised ? 'Supplier ETA' : 'PO arrival'} · ${shortDate(data.projection.eta)}`;
  return `<figure class="forecast-figure"><svg viewBox="0 0 630 190" role="img" aria-label="Projected end-of-day stock in units for each warehouse">${grid}${ticks}${lines}${gaps}</svg><figcaption><div class="legend">${legend}</div><span class="metric-note">${escape(eta)}</span></figcaption></figure>`;
}

function updateInventory(data) {
  inventory = data;
  const { warehouses, plan, transfers, catalog, purchase_orders: purchaseOrders } = data;
  const selector = $('#product');
  if (selector.options.length !== catalog.length) {
    selector.innerHTML = catalog.map((item) => `<option value="${escape(item.sku)}">${escape(item.name)}</option>`).join('');
  }
  selector.value = plan.sku;
  selector.disabled = false;
  const fields = [['On hand', 'on_hand'], ['Available', 'available'], ['Reserved', 'reserved'], ['In transit', 'in_transit']];
  const totals = fields.map(([label, field]) => `<div><dt>${label}</dt><dd>${number.format(warehouses.reduce((sum, row) => sum + row[field], 0))}</dd></div>`);
  $('#inventory-status').textContent = 'Live';
  $('#inventory-status').classList.remove('reconnect');
  $('#inventory').innerHTML = `<dl class="stock-metrics">${totals.join('')}</dl><p class="metric-note">Available = on hand minus reserved. In-transit stock is counted separately.</p>`;
  $('#warehouse-stock').innerHTML = warehouseBars(warehouses);
  $('#forecast-window').textContent = `${shortDate(plan.as_of)}–${shortDate(plan.through)}`;
  $('#forecast').innerHTML = projectionChart(data);
  const purchases = purchaseOrders.map((order) => `<div class="transfer-item"><div><p><strong>PO ${escape(order.number)}</strong> · ${number.format(order.quantity)} units</p><p class="context">${escape(order.supplier)} to ${escape(warehouseName(order.warehouse))} · ${order.eta_source === 'supplier_update' ? 'Supplier ETA' : 'ETA'} ${escape(shortDate(order.expected_eta))}</p></div><span class="status">Open</span></div>`).join('');
  const moves = transfers.map((transfer) => `<div class="transfer-item"><div><p><strong>${escape(transfer.id)}</strong> · ${number.format(transfer.quantity)} units</p><p class="context">${escape(warehouseName(transfer.source))} to ${escape(warehouseName(transfer.destination))} · ETA ${escape(shortDate(transfer.arrival_date))}</p></div><span class="status ${transfer.dispatched_at ? 'good' : ''}">${transfer.dispatched_at ? 'In transit' : 'Scheduled'}</span></div>`).join('');
  $('#supply-orders').innerHTML = `<div><h3>Purchase orders</h3>${purchases || '<p class="empty-copy">0 open purchase orders</p>'}</div><div><h3>Transfer orders</h3>${moves || '<p class="empty-copy">0 scheduled or in transit</p>'}</div>`;
}

async function refreshInventory() {
  const request = ++inventoryRequest;
  try {
    const data = await api(selectedSku ? `/inventory?sku=${encodeURIComponent(selectedSku)}` : '/inventory');
    if (request === inventoryRequest && (!inventory || data.plan.version >= inventory.plan.version)) updateInventory(data);
  } catch {
    if (request === inventoryRequest) {
      $('#inventory-status').textContent = 'Connection lost';
      $('#inventory-status').classList.add('reconnect');
    }
  }
}

function paintAction(action) {
  const { id: actionId, kind, payload } = action;
  const scheduling = kind === 'promotion_transfer';
  const transfer = scheduling || kind === 'dispatch';
  const title = transfer ? `${scheduling ? 'Schedule' : 'Dispatch'} ${number.format(payload.quantity)} units` : 'Send supplier reply';
  const details = transfer
    ? `<p>${scheduling ? `${escape(payload.product)}<br>` : ''}${escape(warehouseName(payload.source))} to ${escape(warehouseName(payload.destination))} · ships ${escape(shortDate(payload.ship_date))} · arrives ${escape(shortDate(payload.arrival_date))}${payload.cost_cents === undefined ? '' : ` · ${money.format(payload.cost_cents / 100)} freight`}</p>`
    : `<p>To ${escape(payload.recipient)}<br>${escape(payload.subject)}</p><pre>${escape(payload.body)}</pre>`;
  const button = scheduling ? 'Approve transfer' : transfer ? 'Approve dispatch' : 'Approve send';
  return `<article class="action"><h3>${escape(title)}</h3>${details}<button class="button primary small" type="button" data-approve="${escape(actionId)}">${icon('shield')}${button}</button></article>`;
}

function paintPromotion(scenario, actions) {
  const { baseline, no_action: noAction, with_transfer: withTransfer, transfer } = scenario;
  const rows = [['Baseline', baseline], ['Promotion alone', noAction], ['With transfer', withTransfer]];
  const results = rows.filter(([, result]) => result).map(([label, result]) => `<tr><th scope="row">${label}</th><td>${number.format(result.promotion_missed_units)}</td><td>${number.format(result.missed_units)}</td></tr>`).join('');
  const action = actions.find(({ payload }) => payload.scenario_id === scenario.id);
  const callToAction = action?.status === 'applied' ? `<p class="scenario-state">${escape(action.receipt.id)} scheduled</p>`
    : action?.status === 'stale' ? '<p class="scenario-state">Plan changed. Rerun this scenario.</p>'
    : action?.status === 'pending' ? '<p class="scenario-state">Waiting for approval</p>'
    : `<button class="button small" type="button" data-scenario="${escape(scenario.id)}">Prepare transfer</button>`;
  const recommendation = transfer ? `<div class="scenario-recommendation"><p><strong>${number.format(transfer.quantity)} units</strong> from ${escape(warehouseName(transfer.source))} · arrives ${escape(shortDate(transfer.arrival_date))} · ${money.format(transfer.cost_cents / 100)} freight</p><p>${number.format(transfer.donor_headroom)} units above donor safety stock at the lowest point after dispatch.</p>${callToAction}</div>` : '';
  return `<section class="scenario" aria-label="Promotion comparison"><h3>${escape(scenario.product)} · ${escape(scenario.destination_name)}</h3><p>+${number.format(scenario.extra_units_per_day)} units/day · ${escape(shortDate(scenario.start_date))}–${escape(shortDate(scenario.end_date))}</p><table><caption>Projected units short</caption><thead><tr><th scope="col">Scenario</th><th scope="col">During promo</th><th scope="col">Through ${escape(shortDate(scenario.through))}</th></tr></thead><tbody>${results}</tbody></table>${recommendation}</section>`;
}

function renderConversation() {
  const { turns, actions } = conversation;
  const element = $('#conversation');
  if (!turns.length) {
    element.innerHTML = `<div class="chat-empty"><h3>What needs your attention?</h3><div class="prompts">${suggestions.map(([label], index) => `<button type="button" class="button small" data-suggestion="${index}">${label}</button>`).join('')}</div></div>`;
  } else {
    element.innerHTML = turns.map((turn) => `<article class="message user" aria-label="You"><p>${escape(turn.message)}</p></article>
      <article class="message agent ${turn.status === 'error' ? 'error' : ''}" aria-label="Supply agent"><p>${escape(turn.reply ?? 'Checking the workspace…')}</p>${(turn.scenarios ?? []).map((scenario) => paintPromotion(scenario, actions)).join('')}${turn.sources?.length ? `<div class="sources">${turn.sources.map((source) => `<button class="button small source-link" type="button" data-source="${escape(source.id)}">${icon('file')}${escape(source.subject)}</button>`).join('')}</div>` : ''}</article>`).join('');
  }
  const approvals = $('#approvals');
  const shown = actions.filter((action) => action.status === 'pending');
  $('#pending-count').hidden = !shown.length;
  $('#pending-count').textContent = shown.length;
  approvals.hidden = !shown.length;
  approvals.innerHTML = shown.map(paintAction).join('');
  element.scrollTop = element.scrollHeight;
}

async function readChat() {
  const current = thread;
  const state = await api(`/chat/${current}`);
  if (current === thread) {
    conversation = state;
    renderConversation();
  }
}

async function send(message) {
  if (sending || !message.trim()) return;
  sending = true;
  showError('#chat-error');
  const current = thread;
  const turnId = id();
  conversation = { ...conversation, turns: [...conversation.turns, { id: turnId, message, status: 'running', sources: [] }] };
  $('#prompt').value = '';
  const sendButton = $('#chat-form button[type="submit"]');
  sendButton.disabled = true;
  $('#new-chat').disabled = true;
  renderConversation();
  try {
    conversation = await api(`/chat/${current}/turns`, { turn_id: turnId, message, view_sku: inventory?.plan.sku });
  } catch (error) {
    conversation.turns = conversation.turns.filter((turn) => turn.id !== turnId);
    $('#prompt').value = message;
    showError('#chat-error', error.message);
  } finally {
    sending = false;
    sendButton.disabled = false;
    $('#new-chat').disabled = false;
    renderConversation();
  }
}

async function confirmAction(button) {
  const current = thread;
  button.disabled = true;
  showError('#chat-error');
  try {
    const approved = await api(`/chat/${current}/actions/${button.dataset.approve}/approve`, {});
    if (current === thread) {
      if (approved.kind === 'promotion_transfer') {
        selectedSku = approved.payload.sku;
        $('#chat-status').textContent = `${approved.receipt.id} scheduled.`;
      } else $('#chat-status').textContent = approved.kind === 'dispatch'
        ? `${approved.receipt.id} is in transit.` : 'Reply recorded in the demo outbox.';
    }
    await refreshInventory();
    if (current === thread) await readChat();
  } catch (error) {
    button.disabled = false;
    if (current === thread) {
      if (error.status === 409) await readChat().catch(() => {});
      showError('#chat-error', error.message);
    }
  }
}

async function prepareScenario(button) {
  const current = thread;
  button.disabled = true;
  showError('#chat-error');
  try {
    await api(`/chat/${current}/scenarios/${button.dataset.scenario}/draft`, {});
    if (current === thread) await readChat();
  } catch (error) {
    if (current === thread) showError('#chat-error', error.message);
  } finally {
    button.disabled = false;
  }
}

function toggleAgent(open) {
  const launcher = $('#open-agent');
  $('#agent-popup').hidden = !open;
  launcher.setAttribute('aria-expanded', String(open));
  if (open) {
    const conversation = $('#conversation');
    conversation.scrollTop = conversation.scrollHeight;
    $('#prompt').focus();
  } else launcher.focus();
}

function renderMail() {
  document.querySelectorAll('.inbox-tab').forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.folder === folder)));
  const entries = mail[folder];
  const detail = $('#mail-detail');
  const active = entries.find((item) => item.id === selectedMail);
  $('#mail-list').innerHTML = entries.length ? entries.map((entry) => `<button class="mail-row" type="button" data-mail="${escape(entry.id)}" aria-pressed="${entry.id === selectedMail}"><span>${escape(entry.subject)}</span><span class="muted">${escape(shortDate(entry.received_at ?? entry.sent_at))}</span></button>`).join('')
    : '<p class="empty-copy">No replies have been approved yet.</p>';
  detail.hidden = !active;
  if (active) detail.innerHTML = `<h3>${escape(active.subject)}</h3><p>${active.sender ? 'From' : 'To'} ${escape(active.sender ?? active.recipient)}</p><pre>${escape(active.body)}</pre>`;
  $('#mail-import').hidden = folder === 'outbox';
  $('#manual-review').hidden = folder === 'outbox';
}

async function openInbox(source) {
  showError('#mail-error');
  folder = 'inbox';
  selectedMail = source;
  const dialog = $('#inbox-dialog');
  if (!dialog.open) dialog.showModal();
  try {
    mail = await api('/mailbox');
    renderMail();
  } catch (error) {
    showError('#mail-error', error.message);
  }
}

$('#chat-form').addEventListener('submit', (event) => {
  event.preventDefault();
  send($('#prompt').value.trim());
});
$('#product').addEventListener('change', (event) => {
  selectedSku = event.target.value;
  refreshInventory();
});
$('#open-agent').addEventListener('click', () => toggleAgent($('#agent-popup').hidden));
$('#close-agent').addEventListener('click', () => toggleAgent(false));
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !$('#agent-popup').hidden && !$('#inbox-dialog').open) toggleAgent(false);
});
$('#new-chat').addEventListener('click', () => {
  thread = id();
  localStorage.setItem('transfer-desk-thread', thread);
  conversation = { turns: [], actions: [] };
  showError('#chat-error');
  renderConversation();
  $('#prompt').focus();
});
$('#conversation').addEventListener('click', (event) => {
  const source = event.target.closest('[data-source]');
  const suggestion = event.target.closest('[data-suggestion]');
  const scenario = event.target.closest('[data-scenario]');
  if (source) openInbox(source.dataset.source);
  if (suggestion) send(suggestions[Number(suggestion.dataset.suggestion)][1]);
  if (scenario) prepareScenario(scenario);
});
$('#approvals').addEventListener('click', (event) => {
  const button = event.target.closest('[data-approve]');
  if (button) confirmAction(button);
});
$('#open-inbox').addEventListener('click', () => openInbox());
$('#mail-list').addEventListener('click', (event) => {
  const row = event.target.closest('[data-mail]');
  if (row) { selectedMail = row.dataset.mail; renderMail(); }
});
document.querySelectorAll('.inbox-tab').forEach((button) => button.addEventListener('click', () => {
  folder = button.dataset.folder;
  selectedMail = undefined;
  renderMail();
}));
$('#mail-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = form.querySelector('button');
  button.disabled = true;
  showError('#mail-error');
  try {
    const entry = await api('/mailbox', Object.fromEntries(new FormData(form)));
    form.reset();
    $('#mail-import').open = false;
    await openInbox(entry.id);
  } catch (error) {
    showError('#mail-error', error.message);
  } finally {
    button.disabled = false;
  }
});
renderConversation();
refreshInventory();
readChat().catch((error) => showError('#chat-error', error.message));
setInterval(() => { if (!document.hidden) refreshInventory(); }, 12000);
setInterval(() => {
  if (!sending && !document.hidden && conversation.turns.some((turn) => turn.status === 'running')) {
    readChat().catch((error) => showError('#chat-error', error.message));
  }
}, 3500);
window.addEventListener('focus', refreshInventory);
