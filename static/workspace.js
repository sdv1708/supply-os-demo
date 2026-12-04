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
let lastInventoryKey = '';
let selectedSku = new URLSearchParams(location.search).get('sku')?.toUpperCase() || '';
let lastApprovedTransferId = '';
let activeView = 'supply';
let bucketOffset = 0;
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
    const parts = [['Available', row.available, '#b6d3f4'], ['Reserved', row.reserved, '#8e72d1'], ['In transit', row.in_transit, '#e5a987']];
    const legend = parts.map(([label, value, color]) => `<span><i style="--series:${color}"></i>${number.format(value)} ${label.toLowerCase()}</span>`).join('');
    const bars = parts.filter(([, value]) => value > 0).map(([, value, color]) => `<span class="stock-segment" style="width:${value / scale * 100}%;--series:${color}"></span>`).join('');
    return `<div class="stock-bar"><header><strong>${escape(row.name)}</strong><span class="muted">${number.format(row.on_hand)} on hand · ${number.format(row.floor)} safety stock</span></header><div class="stock-rail" aria-hidden="true">${bars}</div><p class="stock-detail">${legend}</p></div>`;
  }).join('');
}

function projectionChart(data) {
  if (!data.projection) return '<p class="empty-copy">A purchase plan is needed for an inventory projection.</p>';
  const rows = data.warehouses.map((warehouse, index) => ({
    id: warehouse.id,
    label: warehouse.name,
    floor: warehouse.floor,
    days: data.projection.warehouses[warehouse.id] ?? [],
    color: ['#c5dbf5', '#76d77c'][index % 2],
    gradId: `area-grad-${index}`,
  })).filter((warehouse) => warehouse.days.length);
  if (!rows.length) return '<p class="empty-copy">No projected balances for this item.</p>';

  const preview = data.projection.preview;
  const previewRows = preview ? data.warehouses.map((warehouse) => ({
    id: warehouse.id,
    label: warehouse.name,
    days: preview.warehouses[warehouse.id] ?? [],
  })).filter((w) => w.days.length) : [];
  const primaryPreview = previewRows.find((w) => w.days.some((d) => d.unmet > 0)) || previewRows[0];

  const days = rows[0].days;
  const maxFloor = Math.max(0, ...rows.map((r) => r.floor));
  const peak = Math.max(
    100,
    maxFloor,
    ...rows.flatMap((row) => row.days.map((day) => day.stock)),
    ...(primaryPreview ? primaryPreview.days.map((day) => day.stock) : []),
  );
  const max = Math.ceil(peak / 100) * 100;
  const bounds = { left: 42, right: 740, top: 14, bottom: 204 };
  const x = (index) => bounds.left + index / Math.max(days.length - 1, 1) * (bounds.right - bounds.left);
  const y = (value) => bounds.bottom - value / max * (bounds.bottom - bounds.top);

  const defs = `<defs>
    <linearGradient id="area-grad-0" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#b6d3f4" stop-opacity="0.30"/>
      <stop offset="100%" stop-color="#0e1216" stop-opacity="0.0"/>
    </linearGradient>
    <linearGradient id="area-grad-1" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#76d77c" stop-opacity="0.14"/>
      <stop offset="100%" stop-color="#0e1216" stop-opacity="0.0"/>
    </linearGradient>
  </defs>`;

  const grid = Array.from({ length: 5 }, (_, index) => max * index / 4).map((value) =>
    `<path class="chart-grid" d="M${bounds.left} ${y(value)}H${bounds.right}"/><text class="chart-label" x="34" y="${y(value) + 3.5}" text-anchor="end">${number.format(value)}</text>`).join('');

  const tickIndexes = [...new Set(Array.from({ length: 5 }, (_, index) => Math.round((days.length - 1) * index / 4)))];
  const ticks = tickIndexes.map((index) => `<text class="chart-label" x="${x(index)}" y="226" text-anchor="${index === 0 ? 'start' : index === days.length - 1 ? 'end' : 'middle'}">${escape(shortDate(days[index].date))}</text>`).join('');

  const safetyLine = maxFloor > 0
    ? `<path class="chart-threshold" stroke="#e5a987" stroke-opacity="0.48" d="M${bounds.left} ${y(maxFloor)}H${bounds.right}"/>`
    : '';

  const areas = rows.map((row) => {
    const pts = row.days.map((day, index) => `${x(index)},${y(day.stock)}`).join(' ');
    const polygon = `${x(0)},${bounds.bottom} ${pts} ${x(days.length - 1)},${bounds.bottom}`;
    return `<polygon fill="url(#${row.gradId})" points="${polygon}"/><polyline class="chart-line" stroke="${row.color}" points="${pts}"/>`;
  }).join('');

  const previewLine = primaryPreview
    ? `<polyline class="chart-line" stroke="#e5a987" stroke-dasharray="5 4" stroke-opacity="0.9" points="${primaryPreview.days.map((day, index) => `${x(index)},${y(day.stock)}`).join(' ')}"/>`
    : '';

  let firstRisk = null;
  const gaps = rows.flatMap((row) => row.days.flatMap((day, index) => {
    if (!day.unmet) return [];
    if (!firstRisk || index < firstRisk.index) firstRisk = { index, day, label: row.label };
    return [`<circle cx="${x(index)}" cy="${y(day.stock)}" r="3.4" fill="#e5a987"><title>${escape(row.label)} · ${escape(shortDate(day.date))} · ${number.format(day.unmet)} units short</title></circle>`];
  })).join('');

  const riskCallout = firstRisk ? (() => {
    const rx = x(firstRisk.index);
    const pillX = Math.min(Math.max(rx - 44, bounds.left + 4), bounds.right - 96);
    return `<line x1="${rx}" y1="${bounds.top + 8}" x2="${rx}" y2="${bounds.bottom}" stroke="#7d8691" stroke-opacity="0.45" stroke-dasharray="3 4"/>
      <rect x="${pillX}" y="${bounds.bottom - 24}" width="88" height="20" rx="4" fill="#1d242c" stroke="#2f3842" stroke-width="1"/>
      <text x="${pillX + 44}" y="${bounds.bottom - 10.5}" text-anchor="middle" fill="#e6eaf0" font-size="10.5" font-weight="500">Shortage risk</text>`;
  })() : '';

  const legend = rows.map((row) => `<span><i style="--series:${row.color}"></i>${escape(row.label)}</span>`).join('')
    + (primaryPreview ? `<span><i style="--series:#e5a987"></i>Preview: ETA ${escape(shortDate(preview.eta))} (unapproved)</span>` : '')
    + (maxFloor > 0 ? '<span><i style="--series:#e5a987"></i>Safety stock</span>' : '')
    + (gaps ? '<span><i style="--series:#f3cc91"></i>Unmet demand</span>' : '');
  const eta = primaryPreview
    ? `ERP ETA ${shortDate(data.projection.eta)} · Preview: Supplier ETA ${shortDate(preview.eta)} (unapproved)`
    : `${data.projection.revised ? 'Supplier ETA' : 'PO arrival'} · ${shortDate(data.projection.eta)}`;
  return `<figure class="forecast-figure"><svg viewBox="0 0 760 236" role="img" aria-label="Projected end-of-day stock in units for each warehouse">${defs}${grid}${safetyLine}${ticks}${areas}${previewLine}${riskCallout}${gaps}</svg><figcaption><div class="legend">${legend}</div><span class="metric-note">${escape(eta)}</span></figcaption></figure>`;
}

function renderBucketTable(data) {
  const container = $('#bucket-table');
  if (!data?.projection) {
    container.innerHTML = '';
    return;
  }
  const whIds = data.warehouses.map((w) => w.id);
  const sample = data.projection.warehouses[whIds[0]] ?? [];
  if (!sample.length) {
    container.innerHTML = '';
    return;
  }
  const pageSize = 7;
  const maxOffset = Math.max(0, sample.length - pageSize);
  bucketOffset = Math.min(bucketOffset, maxOffset);
  const visible = sample.slice(bucketOffset, bucketOffset + pageSize).map((dayRow, relIdx) => {
    const idx = bucketOffset + relIdx;
    const perWh = whIds.map((wid) => data.projection.warehouses[wid]?.[idx]).filter(Boolean);
    return {
      date: dayRow.date,
      available: perWh.reduce((s, r) => s + r.stock, 0),
      demand: perWh.reduce((s, r) => s + (r.demand ?? 0), 0),
      supply: perWh.reduce((s, r) => s + (r.supply ?? 0), 0),
      poSupply: perWh.reduce((s, r) => s + (r.po_supply ?? 0), 0),
      toSupply: perWh.reduce((s, r) => s + (r.to_supply ?? 0), 0),
      unmet: perWh.reduce((s, r) => s + r.unmet, 0),
    };
  });

  const nav = `<span class="bucket-nav"><button type="button" data-bucket="-1" aria-label="Previous days" ${bucketOffset === 0 ? 'disabled' : ''}>&lsaquo;</button><button type="button" data-bucket="1" aria-label="Next days" ${bucketOffset >= maxOffset ? 'disabled' : ''}>&rsaquo;</button></span>`;
  const headers = visible.map((col) => `<th scope="col">${escape(shortDate(col.date))}</th>`).join('');
  const availCells = visible.map((col) => `<td>${number.format(col.available)}</td>`).join('');
  const demandCells = visible.map((col) => `<td class="${col.demand ? '' : 'zero'}">${number.format(col.demand)}</td>`).join('');
  const supplyCells = visible.map((col) => {
    if (!col.supply) return '<td class="zero">0</td>';
    const dotClass = col.poSupply > 0 ? 'green' : 'blue';
    const parts = [];
    if (col.poSupply) parts.push(`${number.format(col.poSupply)}u PO receipt`);
    if (col.toSupply) parts.push(`${number.format(col.toSupply)}u transfer arrival`);
    return `<td title="${escape(parts.join(' + '))}"><span class="bucket-cell"><i class="dot ${dotClass}"></i>${number.format(col.supply)}</span></td>`;
  }).join('');
  const unmetCells = visible.map((col) => {
    if (!col.unmet) return '<td class="zero">0</td>';
    return `<td title="${number.format(col.unmet)} units unmet demand"><span class="bucket-cell"><i class="dot amber"></i>${number.format(col.unmet)}</span></td>`;
  }).join('');

  container.innerHTML = `<table class="bucket-table">
    <thead><tr><th scope="col">Daily metric ${nav}</th>${headers}</tr></thead>
    <tbody>
      <tr><th scope="row">Available <span class="muted">· EOD</span></th>${availCells}</tr>
      <tr><th scope="row">Demand <span class="muted">· units</span></th>${demandCells}</tr>
      <tr><th scope="row">Supply <span class="muted">· inbound</span></th>${supplyCells}</tr>
      <tr><th scope="row">Shortage <span class="muted">· unmet</span></th>${unmetCells}</tr>
    </tbody>
  </table>`;
}

function applyViewTabs() {
  document.querySelectorAll('.sc-tab').forEach((btn) => btn.setAttribute('aria-selected', String(btn.dataset.view === activeView)));
  $('#supply-stage').hidden = activeView !== 'supply';
  $('#bucket-section').hidden = activeView !== 'supply';
  $('#warehousing-section').hidden = activeView !== 'warehousing';
  $('#orders-section').hidden = activeView === 'warehousing';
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

  $('#product-heading').textContent = plan.item_name;
  $('#product-sku').textContent = plan.sku;
  $('#inventory-status').textContent = 'Live';
  $('#inventory-status').classList.remove('reconnect');

  const totalOnHand = warehouses.reduce((s, r) => s + r.on_hand, 0);
  const totalAvailable = warehouses.reduce((s, r) => s + r.available, 0);
  const totalReserved = warehouses.reduce((s, r) => s + r.reserved, 0);
  const totalInTransit = warehouses.reduce((s, r) => s + r.in_transit, 0);
  const totalFloor = warehouses.reduce((s, r) => s + r.floor, 0);
  const totalDailyDemand = warehouses.reduce((s, r) => s + (r.daily_demand ?? 0), 0);
  const totalInboundPo = purchaseOrders.reduce((s, o) => s + o.quantity, 0);
  const coverageDays = totalDailyDemand > 0 ? `${(totalAvailable / totalDailyDemand).toFixed(1)} days` : '—';
  const coverageWithInb = totalDailyDemand > 0 ? `${((totalAvailable + totalInboundPo + totalInTransit) / totalDailyDemand).toFixed(1)}d w/ inbound` : 'No daily demand';
  const whShortSplit = warehouses.map((w) => `${w.name.replace(' Coast DC', '')} ${number.format(w.on_hand)}`).join(' · ');
  const demandSplit = warehouses.map((w) => `${w.name.replace(' Coast DC', '')} ${number.format(w.daily_demand ?? 0)}`).join(' · ');
  const floorSplit = warehouses.map((w) => `${w.name.replace(' Coast DC', '')} ${number.format(w.floor)}`).join(' · ');
  const reservedWhs = warehouses.filter((w) => w.reserved > 0).map((w) => `${w.name.replace(' Coast DC', '')} ${number.format(w.reserved)}`).join(', ');

  const hasShortage = Boolean(data.projection && Object.values(data.projection.warehouses).some((rows) => rows.some((r) => r.unmet > 0)));
  $('#status-pills').innerHTML = `<span class="dot-pill"><i class="dot green"></i>Active</span><span class="dot-pill"><i class="dot ${hasShortage ? 'amber' : 'green'}"></i>${hasShortage ? 'Shortage risk' : 'Replenishable'}</span>`;

  $('#inventory').innerHTML = [
    ['Current stock', `${number.format(totalOnHand)} units`, '', whShortSplit],
    ['Available', `${number.format(totalAvailable)} units`, 'accent', totalReserved > 0 ? `${number.format(totalOnHand)} on hand − ${number.format(totalReserved)} reserved` : 'All on-hand units free to allocate'],
    ['Reserved', `${number.format(totalReserved)} units`, totalReserved > 0 ? 'accent' : '', reservedWhs ? `Held at ${reservedWhs} for scheduled TOs` : 'No scheduled outbound reservations'],
    ['Avg. demand', `${number.format(totalDailyDemand)} / day`, '', `${number.format(totalDailyDemand * 7)} / wk · ${demandSplit}`],
    ['Coverage', coverageDays, '', coverageWithInb],
  ].map(([label, value, cls, sub]) => `<dl class="sc-kpi"><dt>${label}</dt><dd class="${cls}">${value}</dd><p class="kpi-sub">${escape(sub)}</p></dl>`).join('');

  const nextTransit = transfers.find((t) => t.dispatched_at);
  $('#threshold-rail').innerHTML = `
    <dl class="rail-item"><dt>Safety stock floor</dt><dd><i class="dot amber"></i>${number.format(totalFloor)} units</dd><p class="rail-sub">${escape(floorSplit)}</p></dl>
    <dl class="rail-item"><dt>In transit</dt><dd><i class="dot blue"></i>${number.format(totalInTransit)} units</dd><p class="rail-sub">${nextTransit ? `${escape(nextTransit.id)} arrives ${escape(shortDate(nextTransit.arrival_date))}` : 'No dispatches in transit'}</p></dl>
    <dl class="rail-item"><dt>Transfer lane</dt><dd><i class="dot muted"></i>2 days · $2/u</dd><p class="rail-sub">West Coast &rarr; East Coast</p></dl>
    <div class="rail-warehouses">${warehouses.map((w) => `<div class="rail-wh"><strong>${escape(w.name)}</strong><span>${number.format(w.available)} avail${w.reserved ? ` · <span class="res-tag">${number.format(w.reserved)} res</span>` : ''} · floor ${number.format(w.floor)}</span></div>`).join('')}</div>
  `;

  $('#forecast-window').textContent = `${shortDate(plan.as_of)} – ${shortDate(plan.through)}`;
  $('#eta-pill').textContent = data.projection
    ? (data.projection.preview ? `ERP ETA · ${shortDate(data.projection.eta)} (preview: ${shortDate(data.projection.preview.eta)})` : `${data.projection.revised ? 'Supplier ETA' : 'PO arrival'} · ${shortDate(data.projection.eta)}`)
    : '';
  $('#forecast').innerHTML = projectionChart(data);
  renderBucketTable(data);
  $('#warehouse-stock').innerHTML = warehouseBars(warehouses);

  const dayDiff = (fromIso, toIso) => Math.round((new Date(`${toIso}T12:00:00Z`) - new Date(`${fromIso}T12:00:00Z`)) / 86400000);
  const hasPreview = Boolean(data.projection?.preview);
  const purchases = purchaseOrders.map((order) => {
    const delayed = order.expected_eta !== order.eta;
    const slip = delayed ? dayDiff(order.eta, order.expected_eta) : 0;
    const daysCover = totalDailyDemand > 0 ? `${(order.quantity / totalDailyDemand).toFixed(1)}d demand` : '';
    const isUnapprovedPreview = delayed && hasPreview && data.projection.preview.po === order.number;
    const etaHtml = isUnapprovedPreview
      ? `ERP ${escape(shortDate(order.eta))} · <span class="order-eta-new">Reported ${escape(shortDate(order.expected_eta))} (pending review)</span>`
      : delayed
        ? `<span class="order-eta-old">ERP ${escape(shortDate(order.eta))}</span><span class="order-eta-new">Supplier ETA ${escape(shortDate(order.expected_eta))}</span>`
        : `ETA ${escape(shortDate(order.expected_eta))}`;
    const tagHtml = isUnapprovedPreview
      ? `<span class="order-tag delay">${slip > 0 ? `+${slip}d reported` : `${slip}d shift`}</span>`
      : delayed
        ? `<span class="order-tag delay">${slip > 0 ? `+${slip}d delay` : `${slip}d shift`}</span>`
        : '';
    return `<div class="transfer-item">
      <div>
        <p class="order-title"><strong>PO ${escape(order.number)}</strong> · ${number.format(order.quantity)} units ${tagHtml}</p>
        <p class="order-meta">${escape(order.supplier)} &rarr; ${escape(warehouseName(order.warehouse))} · ${etaHtml}</p>
        <p class="order-impact">Line ${escape(order.line)} · ${escape(order.sku)}${daysCover ? ` · covers ${daysCover}` : ''}</p>
      </div>
      <span class="status ${delayed && !isUnapprovedPreview ? 'review' : ''}"><i class="dot ${delayed && !isUnapprovedPreview ? 'amber' : 'green'}"></i>${delayed && !isUnapprovedPreview ? 'Delayed' : 'Open'}</span>
    </div>`;
  }).join('');

  const moves = transfers.map((transfer) => {
    const inTransit = Boolean(transfer.dispatched_at);
    const reasonTag = transfer.promotion_id
      ? '<span class="order-tag promo">Promotion</span>'
      : transfer.po_line_id
        ? `<span class="order-tag">PO ${escape(transfer.po_line_id.split('-')[0])} cover</span>`
        : '';
    const effect = inTransit
      ? `Dispatched from ${warehouseName(transfer.source)} · inbound to ${warehouseName(transfer.destination)}`
      : `Reserves ${number.format(transfer.quantity)}u at ${warehouseName(transfer.source)} until dispatch`;
    return `<div class="transfer-item ${transfer.id === lastApprovedTransferId ? 'recent-transfer' : ''}">
      <div>
        <p class="order-title"><strong>${escape(transfer.id)}</strong> · ${number.format(transfer.quantity)} units ${reasonTag}</p>
        <p class="order-meta">${escape(warehouseName(transfer.source))} &rarr; ${escape(warehouseName(transfer.destination))} · Ships ${escape(shortDate(transfer.ship_date))} · Arrives ${escape(shortDate(transfer.arrival_date))}</p>
        <p class="order-impact">${escape(effect)}</p>
      </div>
      <span class="status ${inTransit ? 'good' : 'ready'}"><i class="dot ${inTransit ? 'green' : 'blue'}"></i>${inTransit ? 'In transit' : 'Scheduled'}</span>
    </div>`;
  }).join('');

  const totalToUnits = transfers.reduce((s, t) => s + t.quantity, 0);
  $('#supply-orders').innerHTML = `
    <div class="order-group">
      <div class="order-group-head"><h3>Purchase orders</h3><span>${purchaseOrders.length} open · ${number.format(totalInboundPo)} units inbound</span></div>
      <div class="order-list">${purchases || '<p class="empty-copy" style="padding:10px 0">No open supplier purchase orders for this SKU.</p>'}</div>
    </div>
    <div class="order-group">
      <div class="order-group-head"><h3>Transfer orders</h3><span>${transfers.length} active · ${number.format(totalToUnits)} units moving</span></div>
      <div class="order-list">${moves || '<p class="empty-copy" style="padding:10px 0">No scheduled or in-transit internal transfers for this SKU.</p>'}</div>
    </div>`;
  applyViewTabs();
}

async function refreshInventory() {
  const request = ++inventoryRequest;
  try {
    const data = await api(selectedSku ? `/inventory?sku=${encodeURIComponent(selectedSku)}` : '/inventory');
    if (request === inventoryRequest && (!inventory || data.plan.version >= inventory.plan.version)) {
      const { refreshed_at: _ignore, ...comparable } = data;
      const key = JSON.stringify({ comparable, lastApprovedTransferId });
      if (key !== lastInventoryKey) {
        lastInventoryKey = key;
        updateInventory(data);
      } else {
        $('#inventory-status').textContent = 'Live';
        $('#inventory-status').classList.remove('reconnect');
      }
    }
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
  const rows = [['Baseline', baseline], ['Promo (no transfer)', noAction], ['Promo + transfer', withTransfer]];
  const results = rows.filter(([, result]) => result).map(([label, result]) => `<tr><th scope="row">${label}</th><td>${number.format(result.promotion_missed_units)}</td><td>${number.format(result.missed_units)}</td></tr>`).join('');
  const action = actions.find(({ payload }) => payload.scenario_id === scenario.id);
  const callToAction = action?.status === 'applied' ? `<p class="scenario-state">${escape(action.receipt.id)} scheduled</p>`
    : action?.status === 'stale' ? '<p class="scenario-state">Plan changed. Rerun this scenario.</p>'
    : action?.status === 'pending' ? '<p class="scenario-state">Waiting for approval</p>'
    : `<button class="button small" type="button" data-scenario="${escape(scenario.id)}">Prepare transfer</button>`;
  const residualNote = withTransfer
    ? (withTransfer.promotion_missed_units === 0 && withTransfer.missed_units > 0
      ? `<p class="scenario-residual">Promo covered (0 short) · <strong>${number.format(withTransfer.missed_units)} units</strong> still short through ${escape(shortDate(scenario.through))}.</p>`
      : withTransfer.missed_units === 0
        ? `<p class="scenario-covered">Covers full window through ${escape(shortDate(scenario.through))}.</p>`
        : '')
    : (scenario.status === 'covered'
      ? '<p class="scenario-covered">Covered by current stock — no transfer needed.</p>'
      : scenario.status === 'no_feasible_transfer'
        ? '<p class="scenario-residual">No feasible transfer within donor safety stock and lane lead time.</p>'
        : '');
  const recommendation = transfer ? `<div class="scenario-recommendation"><p><strong>${number.format(transfer.quantity)} units</strong> from ${escape(warehouseName(transfer.source))} · ships ${escape(shortDate(transfer.ship_date))} · arrives ${escape(shortDate(transfer.arrival_date))} · ${money.format(transfer.cost_cents / 100)} freight</p><p>${number.format(transfer.donor_headroom)} units above donor safety stock at the lowest point after dispatch.</p>${residualNote}${callToAction}</div>` : (residualNote ? `<div class="scenario-recommendation">${residualNote}</div>` : '');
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
        lastApprovedTransferId = approved.receipt.id;
        selectedSku = approved.payload.sku;
        bucketOffset = 0;
        $('#chat-status').textContent = `${approved.receipt.id} scheduled.`;
      } else if (approved.kind === 'dispatch') {
        lastApprovedTransferId = approved.receipt.id;
        if (approved.payload?.sku) selectedSku = approved.payload.sku;
        bucketOffset = 0;
        $('#chat-status').textContent = `${approved.receipt.id} is in transit.`;
      } else {
        $('#chat-status').textContent = 'Reply recorded in the demo outbox.';
      }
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
    const conv = $('#conversation');
    conv.scrollTop = conv.scrollHeight;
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
  if (active) {
    const reviewLink = folder === 'inbox' ? `<div style="margin-top:10px"><a class="button small" href="/review?mail=${encodeURIComponent(active.id)}">Open in ETA Update &rarr;</a></div>` : '';
    detail.innerHTML = `<h3>${escape(active.subject)}</h3><p>${active.sender ? 'From' : 'To'} ${escape(active.sender ?? active.recipient)}</p><pre>${escape(active.body)}</pre>${reviewLink}`;
  }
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
$('#prompt').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    send($('#prompt').value.trim());
  }
});
$('#product').addEventListener('change', (event) => {
  selectedSku = event.target.value;
  bucketOffset = 0;
  refreshInventory();
});
document.querySelectorAll('.sc-tab').forEach((btn) => btn.addEventListener('click', () => {
  activeView = btn.dataset.view;
  applyViewTabs();
}));
$('#bucket-table').addEventListener('click', (event) => {
  const nav = event.target.closest('[data-bucket]');
  if (nav && inventory) {
    bucketOffset = Math.max(0, bucketOffset + Number(nav.dataset.bucket) * 7);
    renderBucketTable(inventory);
  }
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
