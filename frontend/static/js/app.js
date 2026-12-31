// ============ STATE ============
const State = {
  token:    localStorage.getItem('tt_token') || null,
  user:     null,
  settings: { name: 'Tether', currency: 'USD', logo_url: '', accent_color: '#d4f034', mode: 'tenant' },
  branding: null,   // public branding from /api/public/branding
  needsSetup: false, // true while there is no account yet, from /api/setup/status
  demo:     null,   // demo credentials from /api/public/demo (null when not in demo mode)
  route:    'dashboard',
  param:    null,
};

function isMSP()   { return !!State.user?.is_msp_staff; }
function can(perm) { return isMSP() || (State.user?.permissions || []).includes(perm); }

// ============ API ============
// Errors are a text, or a list when a field was filled in wrongly.
function errorText(detail) {
  if (Array.isArray(detail)) {
    return detail.map(d => [d.loc?.[d.loc.length - 1], d.msg].filter(Boolean).join(': ')).join('; ');
  }
  return detail || '';
}

async function api(path, opts = {}) {
  const headers = opts.headers || {};
  if (State.token) headers['Authorization'] = `Bearer ${State.token}`;
  if (opts.json) { headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(opts.json); }

  // Keep tenant context in local MSP flows where UI uses ?tenant=<slug>.
  const tenantParam = new URLSearchParams(window.location.search).get('tenant');
  let apiPath = path;
  if (tenantParam) {
    const joiner = apiPath.includes('?') ? '&' : '?';
    apiPath = `${apiPath}${joiner}tenant=${encodeURIComponent(tenantParam)}`;
  }

  const res = await fetch('/api' + apiPath, { ...opts, headers });
  if (res.status === 401) { logout(); throw new Error('Session expired'); }
  if (!res.ok) {
    let msg = 'Request failed';
    try { msg = errorText((await res.json()).detail) || msg; } catch (_) {}
    throw new Error(msg);
  }
  const ct = res.headers.get('content-type') || '';
  return ct.includes('application/json') ? res.json() : res;
}

// Lists arrive in pages of at most 200. This fetches all of them.
async function apiAll(path) {
  const out = [];
  for (let page = 1; ; page++) {
    const r = await api(`${path}${path.includes('?') ? '&' : '?'}limit=200&page=${page}&offset=${out.length}`);
    if (Array.isArray(r)) return r;
    out.push(...r.items);
    if (!r.items.length || out.length >= r.total) return out;
  }
}

// Save a file from the API. Goes through api(), so it uses the sign-in and the client on screen.
function saveBlob(blob, name) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
async function downloadFile(path, name) {
  try {
    const res = await api(path);
    const sent = /filename=([^;]+)/.exec(res.headers.get('content-disposition') || '');
    saveBlob(await res.blob(), sent ? sent[1].replace(/"/g, '').trim() : name);
    return true;
  } catch (e) { toast(e.message, 'err'); return false; }
}

// ============ AUTH ============
async function login(email, password) {
  const res = await fetch('/api/auth/login', {
    method: 'POST', body: new URLSearchParams({ username: email, password }),
  });
  if (!res.ok) {
    let msg = 'Incorrect email or password';
    try { msg = errorText((await res.json()).detail) || msg; } catch (_) {}
    throw new Error(msg);
  }
  const data = await res.json();
  if (data.totp_required) {
    renderTotpChallenge(data.totp_token);
    return;
  }
  State.token = data.access_token;
  localStorage.setItem('tt_token', State.token);
  await boot();
}

function logout() {
  State.token = null; State.user = null;
  localStorage.removeItem('tt_token');
  closeModal();
  clearLookups();
  renderLogin();
}

// ============ TOAST ============
function toast(msg, type = 'ok') {
  const root = document.getElementById('toast-root');
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.innerHTML = `${icon(type === 'ok' ? 'check' : 'alert', 16)}<span>${esc(msg)}</span>`;
  root.appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; setTimeout(() => el.remove(), 300); }, 3200);
}

// ============ MODAL ============
function openModal(html, wide = false) {
  document.getElementById('modal-root').innerHTML =
    `<div class="modal-overlay">
       <div class="modal${wide ? ' wide' : ''}">${html}</div>
     </div>`;
}
function closeModal() { document.getElementById('modal-root').innerHTML = ''; }

// ============ INLINE ACTION DISPATCHER ============
// The views write onclick/onchange/oninput attributes. The content security policy
// stops the browser from running those, so this script reads and runs them instead.
// Understood: one or more plain calls of global functions, separated by ";".
//   onclick="openAssetForm(3)"   onclick="closeModal();pageClients()"
//   onchange="_assetCbChange(this)"   oninput="portalFilterAssets(this.value)"
// Arguments: numbers, strings, true/false/null, JSON, event, this, this.value and
// the name of a global function. Put any text from the server in with js(...).

// A value as an argument inside an on... attribute: onclick="openUsers(${js(name)})"
function js(value) { return esc(JSON.stringify(value ?? null)); }

function _splitTop(raw, separator) {
  const out = [];
  let cur = '', quote = null, depth = 0;
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (quote) {
      cur += ch;
      if (ch === '\\') cur += raw[++i] ?? '';
      else if (ch === quote) quote = null;
      continue;
    }
    if (ch === separator && depth === 0) { out.push(cur.trim()); cur = ''; continue; }
    if (ch === '"' || ch === "'") quote = ch;
    else if ('([{'.includes(ch)) depth++;
    else if (')]}'.includes(ch)) depth--;
    cur += ch;
  }
  out.push(cur.trim());
  return out.filter(Boolean);
}

function _parseActionArg(token, event, el) {
  if (token === 'event') return event;
  if (token === 'this') return el;
  if (token === 'this.value') return el.value;
  if (token === 'undefined') return undefined;
  if (token.startsWith("'") && token.endsWith("'")) return token.slice(1, -1).replace(/\\(.)/g, '$1');
  if (/^[A-Za-z_$][\w$]*$/.test(token) && typeof window[token] === 'function') return window[token];
  return JSON.parse(token);
}

function _runInlineAction(code, event, el) {
  for (const step of _splitTop(code, ';')) {
    if (step === 'event.stopPropagation()') continue;   // only the nearest element runs anyway
    const m = step.match(/^([A-Za-z_$][\w$]*)\(([\s\S]*)\)$/);
    if (!m) throw new Error(`Unsupported action expression: ${step}`);
    const fn = window[m[1]];
    if (typeof fn !== 'function') throw new Error(`Action function not found: ${m[1]}`);
    fn(..._splitTop(m[2], ',').map(arg => _parseActionArg(arg, event, el)));
  }
}

function _dispatchInline(event) {
  const attr = 'on' + event.type;
  const el = event.target.closest?.(`[${attr}]`);
  if (!el || el.disabled) return;
  // Links and buttons with an action must not also follow the link or send a form.
  // Everything else (checkboxes, file choosers, submit buttons) keeps working normally.
  if (event.type === 'click' && event.target.closest('a, button') === el) event.preventDefault();
  try {
    _runInlineAction(el.getAttribute(attr) || '', event, el);
  } catch (err) {
    console.error('Action dispatch error:', err, el.getAttribute(attr));
  }
}
['click', 'change', 'input'].forEach(type => document.addEventListener(type, _dispatchInline, true));

// A click on the dark area beside a pop-up closes it. Not when the mouse button went down
// inside the pop-up (selecting text and letting go outside).
let _pressedOn = null;
document.addEventListener('mousedown', e => { _pressedOn = e.target; }, true);
document.addEventListener('click', e => {
  if (e.target === _pressedOn && e.target.classList?.contains('modal-overlay')) closeModal();
});

// ============ HELPERS ============
function esc(s) {
  return (s ?? '').toString().replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function money(v, currency = State.settings.currency) {
  if (v == null) return '—';
  const sym = { USD: '$', EUR: '€', GBP: '£', CAD: 'C$', AUD: 'A$', JPY: '¥', INR: '₹' }[currency]
    || (currency ? currency + ' ' : '');
  return sym + Number(v).toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 2 });
}
// Amounts in different currencies next to each other: they cannot be added up.
function moneyPerCurrency(byCurrency) {
  const parts = Object.entries(byCurrency || {}).map(([c, v]) => money(v, c));
  return parts.length ? parts.join(' + ') : '—';
}
// The server sends plain dates (2026-12-27) and times in UTC without saying so.
function parseDate(s) {
  if (s instanceof Date) return s;
  const day = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (day) return new Date(+day[1], day[2] - 1, +day[3]);
  let t = String(s).replace(' ', 'T');
  if (!/(Z|[+-]\d{2}:?\d{2})$/i.test(t)) t += 'Z';
  return new Date(t);
}
function daysUntil(s) {
  const today = new Date(); today.setHours(0, 0, 0, 0);
  return Math.round((parseDate(s) - today) / 86400000);
}
function fmtDateTime(s) {
  if (!s) return '—';
  return parseDate(s).toLocaleString(undefined, { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}
function fmtDate(s) {
  if (!s) return '—';
  return parseDate(s).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}
function timeAgo(s) {
  const diff = (new Date() - parseDate(s)) / 1000;
  if (diff < 60) return 'just now';
  if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
  if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
  if (diff < 604800) return Math.floor(diff / 86400) + 'd ago';
  return fmtDate(s);
}
const STATUSES = ['available', 'deployed', 'maintenance', 'retired'];
function statusBadge(s) { return `<span class="badge ${s}">${s}</span>`; }
function applyAccent(color) {
  if (color) document.documentElement.style.setProperty('--accent', color);
}

// ============ ROUTER ============
function navigate(route, param = null) {
  State.route = route; State.param = param;
  window.location.hash = param ? `${route}/${param}` : route;
  renderApp();
}
function parseHash() {
  const h = window.location.hash.replace('#', '');
  if (!h) return { route: 'dashboard', param: null };
  const [route, ...rest] = h.split('/');
  return { route, param: rest.join('/') || null };
}
window.addEventListener('hashchange', () => {
  if (!State.token) return;
  const { route, param } = parseHash();
  // navigate() has already drawn this page
  if (route === State.route && String(param ?? '') === String(State.param ?? '')) return;
  State.route = route; State.param = param;
  closeModal();
  renderApp();
});

// ============ BOOT ============
async function boot() {
  try {
    [State.user, State.settings] = await Promise.all([api('/auth/me'), api('/settings')]);
    applyAccent(State.settings.accent_color);
    const { route, param } = parseHash();
    State.route = route; State.param = param;
    renderApp();
  } catch (e) { logout(); }
}

async function fetchBranding() {
  try {
    let setup;
    [State.branding, State.demo, setup] = await Promise.all([
      fetch('/api/public/branding').then(r => r.json()),
      fetch('/api/public/demo').then(r => r.json()).catch(() => ({ enabled: false })),
      fetch('/api/setup/status').then(r => r.json()),
    ]);
    State.needsSetup = setup.needs_setup === true;
    applyAccent(State.branding.accent_color);
  } catch (_) {
    State.branding = { name: 'Tether', logo_url: '', accent_color: '#d4f034', is_tenant: false };
    State.demo     = { enabled: false };
  }
}

async function loginAsDemo(role) {
  const creds = role === 'msp' ? State.demo?.msp : State.demo?.client;
  if (!creds) return;
  const btn = document.getElementById(`demo-btn-${role}`);
  if (btn) { btn.disabled = true; btn.textContent = 'Signing in…'; }
  try { await login(creds.email, creds.password); }
  catch (err) { toast(err.message, 'err'); if (btn) { btn.disabled = false; btn.textContent = role === 'msp' ? 'MSP Admin' : 'Client User'; } }
}

function applyDarkMode() {
  const dark = localStorage.getItem('tt_dark') === '1';
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
}
function toggleDarkMode() {
  const next = localStorage.getItem('tt_dark') !== '1';
  localStorage.setItem('tt_dark', next ? '1' : '0');
  applyDarkMode();
}

document.addEventListener('DOMContentLoaded', async () => {
  applyDarkMode();
  await fetchBranding();

  // New installation: nothing else works before the first account exists
  if (State.needsSetup) {
    renderSetupPage();
    return;
  }

  // Consume a preview token from the URL (set by previewAsClient()).
  // Stored only in State — not localStorage — so it expires with the tab.
  const urlParams = new URLSearchParams(window.location.search);
  const previewToken = urlParams.get('preview_token');
  if (previewToken) {
    State.token = previewToken;
    urlParams.delete('preview_token');
    const qs = urlParams.toString();
    window.history.replaceState({}, '',
      window.location.pathname + (qs ? '?' + qs : '') + window.location.hash);
  }

  const path = window.location.pathname;

  // Signup page
  if (path === '/signup') {
    renderSignupPage();
    return;
  }

  // Check if this is a password reset URL
  if (path.startsWith('/reset-password/')) {
    renderPasswordResetPage(path.split('/reset-password/')[1]);
    return;
  }
  if (path === '/forgot-password') {
    renderForgotPasswordPage();
    return;
  }

  // Check if this is an invite URL: /invite/<token>
  if (path.startsWith('/invite/')) {
    const token = path.split('/invite/')[1];
    renderInviteAccept(token);
    return;
  }

  // Public asset check-in page: /checkin/<token>
  if (path.startsWith('/checkin/')) {
    const token = path.split('/checkin/')[1];
    renderPublicCheckin(token);
    return;
  }
  if (State.token) boot(); else renderLogin();
});

document.addEventListener('keydown', e => {
  if (!State.token) return;
  const tag = (e.target.tagName || '').toLowerCase();
  const popupOpen = !!document.querySelector('#modal-root .modal-overlay');
  if (e.key === 'Escape') {
    // Escape first closes a drop-down list or date picker that is open in the pop-up
    if (popupOpen && tag !== 'select' && e.target.type !== 'date') closeModal();
    return;
  }
  // Ignore shortcuts while typing, and while a pop-up is open (its contents would be lost)
  if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.target.isContentEditable) return;
  if (popupOpen) return;

  if (e.ctrlKey || e.metaKey || e.altKey) return;

  if (e.key === 'n') {
    if (!can('assets.create') || State.settings?.mode !== 'tenant') return;
    e.preventDefault();
    openAssetForm();
  } else if (e.key === '/') {
    e.preventDefault();
    const si = document.querySelector('#global-search, .search input, input[type="search"]');
    if (si) { si.focus(); si.select(); }
  } else if (e.key === '?') {
    e.preventDefault();
    _showShortcutHelp();
  }
});

function _showShortcutHelp() {
  openModal(`
    <div style="padding:8px 0">
      <h3 style="margin:0 0 20px;font-size:16px">Keyboard shortcuts</h3>
      <table style="border-collapse:collapse;width:100%;font-size:14px">
        ${[
          ['n',   'New asset'],
          ['/',   'Focus search'],
          ['?',   'Show this help'],
          ['Esc', 'Close dialog'],
        ].map(([k, d]) => `
          <tr>
            <td style="padding:7px 16px 7px 0;white-space:nowrap">
              <kbd style="display:inline-block;padding:2px 8px;border:1px solid var(--border);
                          border-radius:4px;background:var(--surface);font-family:monospace;
                          font-size:13px;color:var(--text)">${k}</kbd>
            </td>
            <td style="padding:7px 0;color:var(--text-muted)">${d}</td>
          </tr>`).join('')}
      </table>
      <div style="text-align:right;margin-top:20px">
        <button class="btn" onclick="closeModal()">Close</button>
      </div>
    </div>`);
}
