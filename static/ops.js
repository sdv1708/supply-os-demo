const $ = (selector) => document.querySelector(selector);
const number = new Intl.NumberFormat('en-US');
const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[ch]);

async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed.');
  return data;
}

function formatCost(cost) {
  if (cost === null || cost === undefined) return 'n/a';
  return `$${Number(cost).toFixed(4)}`;
}

function render(data) {
  const { routing, totals, guardrails, by_model: byModel, recent_calls: calls, feedback_count: fbCount, recent_feedback: feedback } = data;
  $('#ops-mode').textContent = routing.mode;
  $('#ops-provider').textContent = `${routing.provider} · ${routing.base_url_host}`;
  $('#ops-kpis').innerHTML = [
    ['LLM calls', number.format(totals.calls)],
    ['p50 / p95 latency', `${totals.p50_latency_ms} / ${totals.p95_latency_ms} ms`],
    ['Total tokens', number.format(totals.total_tokens)],
    ['Est. cost', formatCost(totals.cost_usd)],
  ].map(([label, value]) => `<div><dt>${label}</dt><dd>${escape(value)}</dd></div>`).join('');

  $('#ops-routing').textContent = `Default: ${routing.default_model} · Extraction: ${routing.extraction_model} · Agent: ${routing.agent_model}`;

  $('#ops-guardrails').innerHTML = [
    ['Approved ERP writes', guardrails.approved_erp_writes],
    ['Sent to human review', guardrails.needs_review],
    ['Stale proposals blocked', guardrails.stale_proposals_blocked],
    ['Rejected tool calls', guardrails.rejected_tool_calls],
  ].map(([label, value]) => `<div><dt>${label}</dt><dd>${number.format(value)}</dd></div>`).join('');

  $('#ops-models').innerHTML = byModel.length ? `<table class="ops-table">
    <thead><tr><th>Model</th><th>Provider</th><th class="num">Calls</th><th class="num">Avg ms</th><th class="num">Tokens</th><th class="num">Cost</th></tr></thead>
    <tbody>${byModel.map((row) => `<tr><td>${escape(row.model)}</td><td>${escape(row.provider)}</td><td class="num">${row.calls}</td><td class="num">${row.avg_latency_ms}</td><td class="num">${number.format(row.total_tokens)}</td><td class="num">${formatCost(row.cost_usd)}</td></tr>`).join('')}</tbody>
  </table>` : '<p class="empty-copy">No model calls recorded yet. Local rules run with zero token cost.</p>';

  $('#ops-calls').innerHTML = calls.length ? `<table class="ops-table">
    <thead><tr><th>Time</th><th>Scope</th><th>Task</th><th>Model</th><th>Outcome</th><th class="num">Latency</th><th class="num">Tokens</th></tr></thead>
    <tbody>${calls.map((row) => `<tr><td>${escape(row.created_at)}</td><td>${escape(row.scope)}</td><td>${escape(row.task)}</td><td>${escape(row.model)}</td><td>${escape(row.outcome)}</td><td class="num">${row.latency_ms} ms</td><td class="num">${row.total_tokens ?? '—'}</td></tr>`).join('')}</tbody>
  </table>` : '<p class="empty-copy">No live LLM calls recorded yet.</p>';

  $('#fb-count').textContent = number.format(fbCount);
  $('#ops-feedback').innerHTML = feedback.length ? `<table class="ops-table">
    <thead><tr><th>Type</th><th>Ref</th><th>Verdict</th><th>Notes</th></tr></thead>
    <tbody>${feedback.map((row) => `<tr><td>${escape(row.ref_type)}</td><td>${escape(row.ref_id.slice(0, 12))}</td><td>${escape(row.verdict)}</td><td>${escape(row.notes || row.reason || '—')}</td></tr>`).join('')}</tbody>
  </table>` : '<p class="empty-copy">No operator feedback logged yet.</p>';
}

async function load() {
  try {
    render(await api('/ops/telemetry'));
  } catch (error) {
    $('#ops-routing').textContent = error.message;
  }
}

$('#refresh-ops').addEventListener('click', load);
$('#feedback-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('#fb-error').hidden = true;
  $('#fb-status').textContent = 'Saving…';
  try {
    const payload = Object.fromEntries(new FormData(event.target));
    if (!payload.notes) delete payload.notes;
    await api('/ops/feedback', payload);
    event.target.reset();
    $('#fb-status').textContent = 'Saved for eval export.';
    await load();
  } catch (error) {
    $('#fb-status').textContent = '';
    $('#fb-error').textContent = error.message;
    $('#fb-error').hidden = false;
  }
});

load();
