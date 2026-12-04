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
  ['Check a supplier delay', 'Find the latest supplier update for PO 2724 and tell me what is at risk. Prepare a dispatch for approval if a new transfer can help or if a transfer covering this shortage is already scheduled.'],
  ['Check current stock', 'How many units are on hand, available, and in transit by warehouse right now?'],
  ['Draft a supplier reply', 'Find the latest update for PO 2724 and draft a reply confirming we received the new date.'],
];

let thread = localStorage.getItem('transfer-desk-thread') || id();
localStorage.setItem('transfer-desk-thread', thread);
let sending = false;
let inventory;
let conversation = { turns: [], actions: [] };
let mail = { inbox: [], outbox: [] };
let folder = 'inbox';
let selectedMail;

async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : (data.detail?.[0]?.msg ?? 'The request failed.'));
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

function updateInventory(data) {
  inventory = data;
  const { warehouses, plan, transfers } = data;
  const fields = [['On hand', 'on_hand'], ['Available', 'available'], ['In transit', 'in_transit']];
  const totals = fields.map(([label, field]) => `<div><dt>${label}</dt><dd>${number.format(warehouses.reduce((sum, row) => sum + row[field], 0))}</dd></div>`);
  $('#inventory-status').textContent = 'Live';
  $('#inventory-status').classList.remove('reconnect');
  $('#inventory').innerHTML = `
    <div class="inventory-item"><h3>${escape(plan.item_name)}</h3><span class="muted">${escape(plan.sku)}</span></div>
    <dl class="stock-metrics">${totals.join('')}</dl>
    <table class="stock-table"><thead><tr><th scope="col">Warehouse</th><th scope="col">On hand</th><th scope="col">Reserved</th><th scope="col">In transit</th></tr></thead>
    <tbody>${warehouses.map((row) => `<tr><th scope="row">${escape(row.name)}<span class="location-code">${escape(row.id)}</span></th><td>${number.format(row.on_hand)}</td><td>${number.format(row.reserved)}</td><td>${number.format(row.in_transit)}</td></tr>`).join('')}</tbody></table>`;
  $('#transfers').innerHTML = transfers.length ? transfers.map((transfer) => `<div class="transfer-item"><div><p><strong>${escape(transfer.id)}</strong> · ${number.format(transfer.quantity)} units</p><p class="context">${escape(warehouseName(transfer.source))} to ${escape(warehouseName(transfer.destination))} · arrives ${escape(shortDate(transfer.arrival_date))}</p></div><span class="status ${transfer.dispatched_at ? 'good' : ''}">${transfer.dispatched_at ? 'In transit' : 'Scheduled'}</span></div>`).join('')
    : '<p class="empty-copy">No stock transfers are scheduled.</p>';
}

async function refreshInventory() {
  try {
    updateInventory(await api('/inventory'));
  } catch {
    $('#inventory-status').textContent = 'Connection lost';
    $('#inventory-status').classList.add('reconnect');
  }
}

function paintAction(action) {
  const { id: actionId, kind, status, payload, receipt } = action;
  const complete = status === 'applied';
  const title = kind === 'dispatch' ? (complete ? `${receipt.id} dispatched` : `Dispatch ${number.format(payload.quantity)} units`) : (complete ? 'Reply in demo outbox' : 'Send supplier reply');
  const details = kind === 'dispatch'
    ? `<p>${escape(warehouseName(payload.source))} to ${escape(warehouseName(payload.destination))} · arrives ${escape(shortDate(payload.arrival_date))}${payload.cost_cents === undefined ? '' : ` · ${money.format(payload.cost_cents / 100)} freight`}</p>`
    : `<p>To ${escape(payload.recipient)}<br>${escape(payload.subject)}</p>${complete ? '' : `<pre>${escape(payload.body)}</pre>`}`;
  return `<article class="action ${complete ? 'completed' : ''}"><h3>${escape(title)}</h3>${details}${complete ? '' : `<button class="button primary small" type="button" data-approve="${escape(actionId)}">${icon('shield')}${kind === 'dispatch' ? 'Approve dispatch' : 'Approve send'}</button>`}</article>`;
}

function renderConversation() {
  const { turns, actions } = conversation;
  const element = $('#conversation');
  if (!turns.length) {
    element.innerHTML = `<div class="chat-empty"><h3>What needs your attention?</h3><p>Ask about current stock or look up a supplier update.</p><div class="prompts">${suggestions.map(([label], index) => `<button type="button" class="button small" data-suggestion="${index}">${label}</button>`).join('')}</div></div>`;
  } else {
    element.innerHTML = turns.map((turn) => `<article class="message user" aria-label="You"><p>${escape(turn.message)}</p></article>
      <article class="message agent ${turn.status === 'error' ? 'error' : ''}" aria-label="Supply agent"><p>${escape(turn.reply ?? 'Checking the workspace…')}</p>${turn.sources?.length ? `<div class="sources">${turn.sources.map((source) => `<button class="button small source-link" type="button" data-source="${escape(source.id)}">${icon('file')}${escape(source.subject)}</button>`).join('')}</div>` : ''}</article>`).join('');
  }
  const approvals = $('#approvals');
  const shown = [...actions.filter((action) => action.status !== 'applied'), ...actions.filter((action) => action.status === 'applied').slice(0, 2)];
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
    conversation = await api(`/chat/${current}/turns`, { turn_id: turnId, message });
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
    await api(`/chat/${current}/actions/${button.dataset.approve}/approve`, {});
    await refreshInventory();
    if (current === thread) await readChat();
  } catch (error) {
    button.disabled = false;
    showError('#chat-error', error.message);
  }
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
  if (source) openInbox(source.dataset.source);
  if (suggestion) send(suggestions[Number(suggestion.dataset.suggestion)][1]);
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
$('#open-activity').addEventListener('click', async () => {
  const dialog = $('#activity-dialog');
  $('#activity').textContent = 'Loading…';
  dialog.showModal();
  try {
    const { turns } = await api(`/chat/${thread}/activity`);
    const events = turns.flatMap((turn) => turn.activity);
    $('#activity').innerHTML = events.length ? events.map((event) => `<div class="trace-step"><span>${escape(event.tool.replaceAll('_', ' '))}</span><span class="trace-outcome">${escape(event.outcome)} · ${number.format(event.ms)} ms</span></div>`).join('') : '<p class="empty-copy">No tool activity yet.</p>';
  } catch (error) {
    $('#activity').textContent = error.message;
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
