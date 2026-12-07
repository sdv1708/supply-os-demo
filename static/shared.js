export const $ = (selector) => document.querySelector(selector);

export const number = new Intl.NumberFormat('en-US');
export const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 });
const shortDateFormat = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });

const ESCAPE_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
export const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ESCAPE_MAP[ch]);

export const icon = (name) => `<svg aria-hidden="true"><use href="#${escapeHtml(name)}"/></svg>`;

export const shortDate = (day, fallback = '—') => {
  if (!day) return fallback;
  const iso = day.length === 10 ? `${day}T12:00:00Z` : `${day.replace(' ', 'T').replace(/Z$/, '')}Z`;
  return shortDateFormat.format(new Date(iso));
};

export const dayDiff = (fromIso, toIso) =>
  Math.round((new Date(`${toIso}T12:00:00Z`) - new Date(`${fromIso}T12:00:00Z`)) / 86400000);

export async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const text = await response.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  if (!response.ok) {
    const message = typeof data.detail === 'string'
      ? data.detail
      : (data.detail?.[0]?.msg ?? `The request failed (${response.status}).`);
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return data;
}

export function showError(selector, message = '') {
  const element = $(selector);
  if (!element) return;
  element.textContent = message;
  element.hidden = !message;
}

export function storageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Ignore storage errors in restricted browsing contexts.
  }
}
