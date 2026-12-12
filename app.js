'use strict';

/* ============================================================
   Kanban — vanilla JS. No frameworks, no build step.
   Sidebar layout: boards left, columns right.
   ============================================================ */

const LS_KEY = 'flowboard:v1';
const AUTH_KEY = 'flowboard:auth';

let state = load() || seed();
let search = '';
let drag = null;
let menuEl = null;
// Card modal tab; kept while the same card re-renders (after a comment), reset for another card.
let cardTab = 'details';
let cardTabFor = null;

const SERVER_MODE = location.protocol.startsWith('http');
// Native HTML5 drag only where the main pointer is a mouse; touch screens use the
// long-press drag below (native drag cannot scroll the board while dragging).
const MOUSE_DRAG = !matchMedia('(pointer: coarse)').matches;

/* ---------- persistence ---------- */
async function fetchState() {
  try {
    const data = await api('/api/state');
    if (!data.boards) return null;
    return data;
  } catch (e) {
    if (e.status === 401 && /^Token (missing|invalid)/.test(e.message)) { clearAuth(); showLanding(); }
    return null;
  }
}

async function refreshState() {
  const remote = await fetchState();
  if (remote) {
    state = remote;
    render();
  }
}

// Live updates: the server streams the active board's events (Server-Sent
// Events over fetch, so the token stays in a header). Reconnects on its own;
// after repeated failures it polls until the stream works again.
const live = { board: null, ctrl: null, fails: 0, poll: null, refreshTimer: null };

function ensureLive() {
  if (!SERVER_MODE || !getToken()) return;
  const b = board();
  if (!b || (String(live.board) === String(b.id) && live.ctrl)) return;
  connectLive(b.id);
}

function stopLive() {
  if (live.ctrl) live.ctrl.abort();
  live.ctrl = null; live.board = null;
  clearInterval(live.poll); live.poll = null;
}

// Many events in a burst (an AI run) refetch the board once.
function refreshSoon() {
  clearTimeout(live.refreshTimer);
  live.refreshTimer = setTimeout(refreshState, 250);
}

function onLiveEvent(evt, data) {
  if (evt === 'AGENT_LOG') { appendAgentLog(data); return; }
  if (evt === 'COMMENT_ADDED') { refreshComments(data); return; }
  if (['TASK_MOVED', 'TASK_CREATED', 'TASK_UPDATED', 'TASK_DELETED', 'AI_STATUS'].includes(evt)) {
    refreshSoon();
    if (evt === 'AI_STATUS') refreshAiPanel(data);
  }
}

async function connectLive(boardId) {
  if (live.ctrl) live.ctrl.abort();
  const ctrl = new AbortController();
  live.ctrl = ctrl; live.board = boardId;
  let opened = false;
  try {
    const res = await fetch(`/api/events?board=${encodeURIComponent(boardId)}`, {
      headers: { Authorization: 'Bearer ' + getToken() }, signal: ctrl.signal, cache: 'no-store',
    });
    if (res.status === 401) {
      const err = await res.json().catch(() => ({}));
      if (/^Token (missing|invalid)/.test(err.error || '')) { clearAuth(); showLanding(); return; }
    }
    if (!res.ok || !res.body) throw new Error('HTTP ' + res.status);
    opened = true;
    if (live.fails) refreshState(); // catch up on what happened while disconnected
    live.fails = 0;
    clearInterval(live.poll); live.poll = null;
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buf = '';
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += value;
      let i;
      while ((i = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, i); buf = buf.slice(i + 2);
        const data = frame.split('\n').filter(l => l.startsWith('data:')).map(l => l.slice(5).trim()).join('\n');
        if (!data) continue; // ping or comment
        try { const m = JSON.parse(data); onLiveEvent(m.event, m.data || {}); } catch {}
      }
    }
  } catch (e) {
    if (ctrl.signal.aborted) return;
  }
  if (ctrl.signal.aborted || live.ctrl !== ctrl) return;
  live.ctrl = null;
  live.fails = opened ? 1 : live.fails + 1;
  if (live.fails >= 3 && !live.poll) live.poll = setInterval(refreshState, 20000);
  setTimeout(() => { if (String(live.board) === String(boardId) && !live.ctrl) connectLive(boardId); },
    Math.min(30000, 1000 * 2 ** live.fails));
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && SERVER_MODE && getToken() && !live.ctrl) ensureLive();
});

async function init() {
  renderThemeToggles();
  if (SERVER_MODE) {
    if (!getToken()) { showLanding(); return; }
    const remote = await fetchState();
    if (remote) {
      state = remote;
      if (remote.user) setAuth(getToken(), remote.user);
    } else if (!getToken()) {
      return;
    } else {
      state = seed(); save();
    }
  }
  render();
  handleGithubOauthReturn();
  resumeFleetAuthorize();
}

/* ---------- "Sign in with Kanban" for the Fleet hub ---------- */
// Fleet sends the browser to /?fleet_authorize=1&state=..&redirect_uri=..; the
// request waits in sessionStorage while the user signs in, then asks for consent.
const FLEET_AUTH_KEY = 'kanban:fleetAuthorize';
function captureFleetAuthorize() {
  const params = new URLSearchParams(location.search);
  if (!params.get('fleet_authorize')) return;
  const req = { state: params.get('state') || '', redirect_uri: params.get('redirect_uri') || '' };
  ['fleet_authorize', 'state', 'redirect_uri'].forEach(k => params.delete(k));
  history.replaceState(null, '', location.pathname + (params.toString() ? '?' + params : '') + location.hash);
  try { sessionStorage.setItem(FLEET_AUTH_KEY, JSON.stringify(req)); } catch (e) {}
}
captureFleetAuthorize();

function resumeFleetAuthorize() {
  if (!(SERVER_MODE && getToken())) return;
  let req = null;
  try { req = JSON.parse(sessionStorage.getItem(FLEET_AUTH_KEY) || 'null'); sessionStorage.removeItem(FLEET_AUTH_KEY); } catch (e) {}
  if (!req || !req.redirect_uri) return;
  let host = req.redirect_uri;
  try { host = new URL(req.redirect_uri).host; } catch (e) {}
  const u = getUser() || {};
  const p = openOverlay(`
    <h3>Sign in to Fleet?</h3>
    <p class="overlay-msg">Fleet at <strong>${esc(host)}</strong> wants to sign you in as <strong>${esc(u.name || u.email || 'you')}</strong> and work on the cards of your own board, on your own servers.</p>
    <p class="overlay-msg">It cannot see other accounts' boards, and other accounts cannot see yours.</p>
    <div class="overlay-actions">
      <button class="ghost" data-x="no">Cancel</button>
      <button class="primary" data-x="yes">Allow</button>
    </div>`);
  p.querySelector('[data-x="no"]').onclick = closeOverlay;
  p.querySelector('[data-x="yes"]').onclick = async () => {
    try {
      const { redirect } = await api('/api/fleet/codes', { method: 'POST', body: JSON.stringify(req) });
      location.href = redirect;
    } catch (e) { closeOverlay(); showToast(e.message); }
  };
}

// After "Login with GitHub", the server redirects to /?github=<result>
function handleGithubOauthReturn() {
  const params = new URLSearchParams(location.search);
  const result = params.get('github');
  if (!result) return;
  const login = params.get('login');
  params.delete('github');
  params.delete('login');
  history.replaceState(null, '', location.pathname + (params.toString() ? '?' + params : '') + location.hash);
  const messages = {
    connected: login ? `Connected @${login}` : 'GitHub account connected',
    refreshed: login ? `@${login} was already connected, token refreshed` : 'GitHub token refreshed',
    access_denied: 'GitHub sign-in cancelled',
    invalid_state: 'GitHub sign-in expired, try again',
  };
  showToast(messages[result] || 'GitHub sign-in failed: ' + result);
  if (SERVER_MODE && getToken()) openAiSettings();
}

function seed() {
  const now = new Date().toISOString();
  return {
    activeId: 'b1',
    boards: [{
      id: 'b1', name: 'My Board',
      columns: [
        { id: 'c1', name: 'To do', cards: [{ id: 't1', title: 'Welcome to Kanban', desc: 'Click a card to edit it, drag it between columns, or press N to add a task.', createdAt: now, updatedAt: now }] },
        { id: 'c2', name: 'Doing', cards: [] },
        { id: 'c3', name: 'Done', cards: [] },
      ],
    }],
  };
}

function load() { try { const raw = localStorage.getItem(LS_KEY); return raw ? JSON.parse(raw) : null; } catch { return null; } }
let saveDebounceTimer = null;
function save() {
  try { localStorage.setItem(LS_KEY, JSON.stringify(state)); } catch {}
  if (SERVER_MODE && getToken()) {
    clearTimeout(saveDebounceTimer);
    saveDebounceTimer = setTimeout(() => {
      fetch('/api/state', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + getToken() },
        body: JSON.stringify(state),
      }).then(r => { if (r.status === 401) { clearAuth(); location.reload(); } }).catch(() => {});
    }, 400);
  }
}

/* ============================================================
   Auth — token, API helper, auth UI
   ============================================================ */
function getToken() { try { return JSON.parse(localStorage.getItem(AUTH_KEY) || 'null')?.token || null; } catch { return null; } }
function getUser() { try { return JSON.parse(localStorage.getItem(AUTH_KEY) || 'null')?.user || null; } catch { return null; } }
function setAuth(token, user) { localStorage.setItem(AUTH_KEY, JSON.stringify({ token, user })); }
function clearAuth() { localStorage.removeItem(AUTH_KEY); if (typeof stopLive === "function") stopLive(); }

async function api(path, opts = {}) {
  const token = getToken();
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  if (token) headers.Authorization = 'Bearer ' + token;
  const res = await fetch(path, { ...opts, headers });
  let data = {};
  try { data = await res.json(); } catch {}
  if (!res.ok) { const err = new Error(data.error || ('HTTP ' + res.status)); err.status = res.status; throw err; }
  return data;
}

/* ---------- theme ---------- */
const THEME_KEY = 'kanban:theme';
function currentTheme() { return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'; }
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  localStorage.setItem(THEME_KEY, t);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
  renderThemeToggles();
}
function renderThemeToggles() {
  const dark = currentTheme() === 'dark';
  document.querySelectorAll('.theme-toggle').forEach(b => {
    b.innerHTML = ico(dark ? 'sun' : 'moon', 15);
    b.title = dark ? 'Switch to light theme' : 'Switch to dark theme';
    b.setAttribute('aria-label', b.title);
  });
}

/* ---------- landing + auth UI ---------- */
function setAppVisible(visible) {
  const sidebar = document.getElementById('sidebar');
  if (sidebar) sidebar.style.display = visible ? '' : 'none';
  const main = document.getElementById('main');
  if (main) main.style.display = visible ? '' : 'none';
}

function showLanding() {
  const landing = document.getElementById('landing');
  if (!landing) { showAuth(); return; }
  setAppVisible(false);
  document.getElementById('auth').hidden = true;
  landing.hidden = false;
  landing.querySelectorAll('[data-auth]').forEach(b => b.onclick = () => showAuth(b.dataset.auth));
}

function showAuth(mode = 'login') {
  const el = document.getElementById('auth');
  if (!el) return;
  const landing = document.getElementById('landing');
  if (landing) landing.hidden = true;
  el.hidden = false;
  setAppVisible(false);
  renderAuth(mode);
}

function hideAuth() {
  const el = document.getElementById('auth');
  if (!el) return;
  el.hidden = true;
  const landing = document.getElementById('landing');
  if (landing) landing.hidden = true;
  setAppVisible(true);
}

function renderAuth(mode, ctx = {}) {
  const el = document.getElementById('auth');
  if (!el) return;
  if (mode === 'register-sent') {
    el.innerHTML = `
      <div class="auth-card">
        <h2>Check your email</h2>
        <p class="auth-sub">We sent a 6-digit code to <b>${esc(ctx.email)}</b>.<br>It expires in ${ctx.minutes || 15} minutes.</p>
        <input id="otp-input" class="auth-input" inputmode="numeric" maxlength="6" placeholder="Code" autocomplete="one-time-code" />
        <button id="otp-verify" class="primary auth-btn">Verify</button>
        <button id="otp-resend" class="ghost auth-btn">Resend code</button>
        <p class="auth-err" id="auth-err"></p>
        <a href="#" class="auth-link" data-mode="login">← Back to sign in</a>
      </div>`;
    el.querySelector('#otp-verify').onclick = () => doVerify(ctx.email);
    el.querySelector('#otp-resend').onclick = () => doResend(ctx.email);
    el.querySelector('#otp-input').focus();
  } else if (mode === 'forgot') {
    el.innerHTML = `
      <div class="auth-card">
        <h2>Reset your password</h2>
        <p class="auth-sub">Enter the email of your account. We'll send a code to set a new password.</p>
        <input id="forgot-email" class="auth-input" type="email" placeholder="Email" autocomplete="email" value="${esc(ctx.email || '')}" />
        <button id="forgot-submit" class="primary auth-btn">Send code</button>
        <p class="auth-err" id="auth-err"></p>
        <a href="#" class="auth-link" data-mode="login">← Back to sign in</a>
      </div>`;
    el.querySelector('#forgot-submit').onclick = doForgot;
    el.querySelector('#forgot-email').addEventListener('keydown', e => { if (e.key === 'Enter') doForgot(); });
    el.querySelector('#forgot-email').focus();
  } else if (mode === 'reset') {
    el.innerHTML = `
      <div class="auth-card">
        <h2>Set a new password</h2>
        <p class="auth-sub">If <b>${esc(ctx.email)}</b> has an account, a 6-digit code is on its way.<br>It expires in ${ctx.minutes || 15} minutes.</p>
        <input id="reset-otp" class="auth-input" inputmode="numeric" maxlength="6" placeholder="Code" autocomplete="one-time-code" />
        <input id="reset-pass" class="auth-input" type="password" placeholder="New password (at least 8 characters)" autocomplete="new-password" />
        <input id="reset-pass2" class="auth-input" type="password" placeholder="Repeat the new password" autocomplete="new-password" />
        <button id="reset-submit" class="primary auth-btn">Save password and sign in</button>
        <button id="reset-resend" class="ghost auth-btn">Resend code</button>
        <p class="auth-err" id="auth-err"></p>
        <a href="#" class="auth-link" data-mode="login">← Back to sign in</a>
      </div>`;
    el.querySelector('#reset-submit').onclick = () => doReset(ctx.email);
    el.querySelector('#reset-resend').onclick = () => doForgot(ctx.email);
    el.querySelectorAll('.auth-input').forEach(i => i.addEventListener('keydown', e => { if (e.key === 'Enter') doReset(ctx.email); }));
    el.querySelector('#reset-otp').focus();
  } else if (mode === 'register') {
    el.innerHTML = `
      <div class="auth-card">
        <h2>Create an account</h2>
        <p class="auth-sub">Sign up with your email. We'll send a code to verify it.</p>
        <input id="reg-name" class="auth-input" placeholder="Name (2–60 characters)" autocomplete="name" />
        <input id="reg-email" class="auth-input" type="email" placeholder="Email" autocomplete="email" />
        <input id="reg-pass" class="auth-input" type="password" placeholder="Password (at least 8 characters)" autocomplete="new-password" />
        <input id="reg-image" class="auth-input" placeholder="Avatar URL (optional)" />
        <button id="reg-submit" class="primary auth-btn">Sign up</button>
        <p class="auth-err" id="auth-err"></p>
        <a href="#" class="auth-link" data-mode="login">Already have an account? Sign in</a>
      </div>`;
    el.querySelector('#reg-submit').onclick = doRegister;
    el.querySelectorAll('.auth-input').forEach(i => i.addEventListener('keydown', e => { if (e.key === 'Enter') doRegister(); }));
  } else {
    el.innerHTML = `
      <div class="auth-card">
        <h2>Sign in</h2>
        <p class="auth-sub">Use your name or email.</p>
        <input id="login-ident" class="auth-input" placeholder="Name or email" autocomplete="username" />
        <input id="login-pass" class="auth-input" type="password" placeholder="Password" autocomplete="current-password" />
        <button id="login-submit" class="primary auth-btn">Sign in</button>
        <p class="auth-err" id="auth-err"></p>
        <a href="#" class="auth-link" data-mode="register">No account yet? Sign up</a>
        <a href="#" class="auth-link" data-mode="forgot">Forgot password?</a>
      </div>`;
    el.querySelector('#login-submit').onclick = doLogin;
    el.querySelectorAll('.auth-input').forEach(i => i.addEventListener('keydown', e => { if (e.key === 'Enter') doLogin(); }));
    el.querySelector('#login-ident').focus();
  }
  el.querySelectorAll('.auth-link').forEach(a => a.onclick = e => {
    e.preventDefault();
    const typed = document.getElementById('login-ident')?.value.trim() || '';
    renderAuth(a.dataset.mode, typed.includes('@') ? { email: typed } : {});
  });
  if (document.getElementById('landing')) {
    el.insertAdjacentHTML('afterbegin', `
      <div class="auth-top">
        <a href="#" class="auth-back">← Back to home</a>
        <button class="icon-btn theme-toggle" data-action="toggle-theme"></button>
      </div>`);
    el.querySelector('.auth-back').onclick = e => { e.preventDefault(); showLanding(); };
    renderThemeToggles();
  }
}

function authError(msg) { const el = document.getElementById('auth-err'); if (el) el.textContent = msg; }
function authBusy(btn, busy, labelBusy) {
  if (!btn) return;
  if (busy) { btn.dataset.label = btn.textContent; btn.textContent = labelBusy || '...'; btn.disabled = true; }
  else { btn.textContent = btn.dataset.label || btn.textContent; btn.disabled = false; }
}

async function doLogin() {
  const ident = document.getElementById('login-ident').value.trim();
  const pass = document.getElementById('login-pass').value;
  if (!ident || !pass) return authError('Enter your name or email and password');
  authBusy(document.getElementById('login-submit'), true, 'Signing in…');
  try {
    const data = await api('/api/auth/login', { method: 'POST', body: JSON.stringify({ login: ident, password: pass }) });
    setAuth(data.token, data.user);
    hideAuth();
    const remote = await fetchState();
    state = remote || seed();
    render();
    resumeFleetAuthorize();
  } catch (e) { authError(e.message); }
  authBusy(document.getElementById('login-submit'), false);
}

async function doRegister() {
  const name = document.getElementById('reg-name').value.trim();
  const email = document.getElementById('reg-email').value.trim();
  const password = document.getElementById('reg-pass').value;
  const image = document.getElementById('reg-image').value.trim();
  if (!name || !email || !password) return authError('Fill in name, email and password');
  if (password.length < 8) return authError('Password must be at least 8 characters');
  authBusy(document.getElementById('reg-submit'), true, 'Sending code…');
  try {
    const data = await api('/api/auth/register', { method: 'POST', body: JSON.stringify({ name, email, password, image: image || undefined }) });
    renderAuth('register-sent', { email, minutes: data.expires_in_minutes });
  } catch (e) { authError(e.message); }
  authBusy(document.getElementById('reg-submit'), false);
}

async function doVerify(email) {
  const otp = document.getElementById('otp-input').value.trim();
  if (!/^\d{6}$/.test(otp)) return authError('The code is 6 digits');
  authBusy(document.getElementById('otp-verify'), true, 'Verifying…');
  try {
    const data = await api('/api/auth/verify', { method: 'POST', body: JSON.stringify({ email, otp }) });
    setAuth(data.token, data.user);
    hideAuth();
    const remote = await fetchState();
    state = remote || seed();
    render();
    resumeFleetAuthorize();
  } catch (e) { authError(e.message); }
  authBusy(document.getElementById('otp-verify'), false);
}

async function doResend(email) {
  authBusy(document.getElementById('otp-resend'), true, 'Sending…');
  try {
    await api('/api/auth/resend-otp', { method: 'POST', body: JSON.stringify({ email }) });
    authError('New code sent. Check your inbox and spam folder.');
  } catch (e) { authError(e.message); }
  authBusy(document.getElementById('otp-resend'), false);
}

async function doForgot(resendTo) {
  const resend = typeof resendTo === 'string';
  const email = resend ? resendTo : document.getElementById('forgot-email').value.trim();
  if (!email) return authError('Enter your email');
  const btn = document.getElementById(resend ? 'reset-resend' : 'forgot-submit');
  authBusy(btn, true, 'Sending…');
  try {
    const data = await api('/api/auth/forgot', { method: 'POST', body: JSON.stringify({ email }) });
    if (resend) authError('New code sent. Check your inbox and spam folder.');
    else return renderAuth('reset', { email, minutes: data.expires_in_minutes });
  } catch (e) { authError(e.message); }
  authBusy(btn, false);
}

async function doReset(email) {
  const otp = document.getElementById('reset-otp').value.trim();
  const password = document.getElementById('reset-pass').value;
  if (!/^\d{6}$/.test(otp)) return authError('The code is 6 digits');
  if (password.length < 8) return authError('Password must be at least 8 characters');
  if (password !== document.getElementById('reset-pass2').value) return authError('The two passwords differ');
  authBusy(document.getElementById('reset-submit'), true, 'Saving…');
  try {
    const data = await api('/api/auth/reset', { method: 'POST', body: JSON.stringify({ email, otp, password }) });
    setAuth(data.token, data.user);
    hideAuth();
    const remote = await fetchState();
    state = remote || seed();
    render();
    resumeFleetAuthorize();
    return;
  } catch (e) { authError(e.message); }
  authBusy(document.getElementById('reset-submit'), false);
}

/* ---------- state mutation helpers ---------- */
function board() { return state.boards.find(b => String(b.id) === String(state.activeId)) || state.boards[0]; }
function uid() { return Math.random().toString(36).slice(2, 10); }
function touch(card) { card.updatedAt = new Date().toISOString(); }

async function addCard(colId, title) {
  if (SERVER_MODE && getToken()) {
    try {
      await api('/api/tasks', {
        method: 'POST',
        body: JSON.stringify({ column_id: colId, title }),
      });
      await refreshState();
    } catch (e) {
      alert(e.message);
    }
    return;
  }
  const col = board().columns.find(c => String(c.id) === String(colId));
  if (!col) return;
  const now = new Date().toISOString();
  col.cards.push({ id: uid(), title, desc: '', createdAt: now, updatedAt: now });
  save(); renderColumns(board());
}

function moveCard(cardId, toColId, index) {
  let card;
  for (const b of state.boards) for (const c of b.columns) {
    const i = c.cards.findIndex(x => String(x.id) === String(cardId));
    if (i >= 0) { card = c.cards.splice(i, 1)[0]; break; }
  }
  if (!card) return;
  const toCol = board().columns.find(c => String(c.id) === String(toColId));
  toCol.cards.splice(Math.min(index, toCol.cards.length), 0, card);
  touch(card);
  render();

  if (SERVER_MODE && getToken()) {
    api('/api/tasks/move', {
      method: 'POST',
      body: JSON.stringify({ task_id: cardId, column_id: toColId, position: index }),
    }).then(res => {
      if (res && res.ai_run) { showToast('AI started on ' + (card.task_key || 'task')); refreshState(); }
    }).catch(err => {
      console.warn('Move sync failed:', err);
      refreshState();
    });
  } else {
    save();
  }
}

function moveColumn(colId, index) {
  const b = board();
  const from = b.columns.findIndex(c => String(c.id) === String(colId));
  if (from < 0) return;
  const [col] = b.columns.splice(from, 1);
  b.columns.splice(Math.max(0, Math.min(index, b.columns.length)), 0, col);
  save(); render();
}

function addColumn() {
  const b = board();
  b.columns.push({ id: uid(), name: 'New column', cards: [] });
  save(); render();
}

function renameColumn(colId, name) {
  const col = board().columns.find(c => String(c.id) === String(colId));
  if (!col) return;
  col.name = name;
  save(); render();
}

function deleteColumn(colId) {
  const b = board();
  b.columns = b.columns.filter(c => String(c.id) !== String(colId));
  save(); render();
}

function addBoard(name) {
  const b = { id: uid(), name: name || 'New board', columns: [
    { id: uid(), name: 'To do', cards: [] },
    { id: uid(), name: 'Doing', cards: [] },
    { id: uid(), name: 'Done', cards: [] },
  ]};
  state.boards.push(b);
  state.activeId = b.id;
  save(); render();
}

function deleteBoard() {
  state.boards = state.boards.filter(b => String(b.id) !== String(state.activeId));
  if (!state.boards.length) { state = seed(); }
  state.activeId = state.boards[0].id;
  search = ''; $('#search').value = '';
  save(); render();
}

/* ---------- rendering ---------- */
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function render() {
  renderSidebar();
  renderBoardTitle();
  renderColumns(board());
  renderProfile();
  renderApiKey();
  ensureLive();
}

function renderSidebar() {
  const list = document.getElementById('board-list');
  if (!list) return;
  list.innerHTML = state.boards.map(b => `
    <div class="board-item ${String(b.id) === String(state.activeId) ? 'active' : ''}" data-board="${esc(b.id)}">
      <span class="board-dot"></span>
      <span class="board-name">${esc(b.name)}</span>
    </div>`).join('');

  const empty = document.getElementById('empty');
  const main = document.getElementById('main');
  const hasBoards = state.boards.length > 0;
  empty.hidden = hasBoards;
  main.hidden = !hasBoards;
  main.style.display = hasBoards ? '' : 'none';
}

function renderBoardTitle() {
  const b = board();
  const el = document.getElementById('board-head');
  if (!el || !b) return;
  const total = b.columns.reduce((n, c) => n + c.cards.length, 0);
  el.innerHTML = `<h1>${esc(b.name)}</h1><span class="sub">${total} ${total === 1 ? 'task' : 'tasks'} · ${b.columns.length} ${b.columns.length === 1 ? 'column' : 'columns'}</span>`;
}

function renderColumns(b) {
  if (!b) return;
  const q = (search || '').toLowerCase();
  const wrap = document.getElementById('columns');
  wrap.innerHTML = b.columns.map(col => {
    const cards = col.cards.filter(c => !q || ((c.title || '') + ' ' + (c.desc || '')).toLowerCase().includes(q));
    return `
    <section class="column" data-col="${esc(col.id)}">
      <header class="column-head">
        <h3 data-action="rename-col">${esc(col.name)}</h3>
        ${col.ai_trigger ? `<span class="col-ai-flag" title="Moving a card here starts the AI">${ico('bolt', 11)} AI</span>` : ''}
        <button class="icon-btn" data-action="col-menu" data-col="${esc(col.id)}" title="Column menu">⋯</button>
      </header>
      <div class="card-list" data-col="${esc(col.id)}">
        ${cards.length ? cards.map(cardHTML).join('') : (q ? '<p class="no-results">No matches</p>' : '')}
      </div>
      <button class="ghost add-card" data-action="quick-add" data-col="${esc(col.id)}">+ Add task</button>
    </section>`;
  }).join('') + `
    <button class="ghost add-column" data-action="add-column">+ Add column</button>`;
}

/* Small stroke icons (see .claude/skills/ui-craft) */
const ICONS = {
  check: '<path d="M4 12.5 9 17l11-11"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.6 4.6l1.4 1.4M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4 6 18M18 6l1.4-1.4"/>',
  moon: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
  clip: '<path d="m20 11-8.5 8.5a5 5 0 0 1-7-7L13 4a3.3 3.3 0 0 1 4.7 4.7l-8.4 8.4a1.7 1.7 0 0 1-2.4-2.4L14.5 7"/>',
  cal: '<rect x="3.5" y="5" width="17" height="15" rx="2"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  branch: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="8" r="2"/><path d="M6 7v10M18 10c0 4-5 4-11 7"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 21c1.5-4 4.5-6 8-6s6.5 2 8 6"/>',
  pr: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="19" r="2"/><path d="M6 7v10M18 17V9a3 3 0 0 0-3-3h-4m2-2-2 2 2 2"/>',
  bolt: '<path d="M13 3 5 14h6l-1 7 8-11h-6z"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  image: '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m20.5 16-5-5-9 8.5"/>',
  send: '<path d="M21 3 10.5 13.5M21 3l-6.5 18-4-7.5L3 9.5z"/>',
  bold: '<path d="M7 5h6a3.5 3.5 0 0 1 0 7H7zM7 12h7a3.5 3.5 0 0 1 0 7H7z"/>',
  italic: '<path d="M14 5h-4M14 19h-4M14.5 5 9.5 19"/>',
  code: '<path d="m8 8-4 4 4 4M16 8l4 4-4 4M13.5 5l-3 14"/>',
  list: '<path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r=".6"/><circle cx="4.5" cy="12" r=".6"/><circle cx="4.5" cy="18" r=".6"/>',
  quote: '<path d="M5 18v-5a6 6 0 0 1 4-5.5M5 13h4v5H5zM14 18v-5a6 6 0 0 1 4-5.5M14 13h4v5h-4z"/>',
  eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="2.8"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5.5M12 7.8v.4"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.6 1.6 0 0 0-1.5 1z"/>',
  move: '<path d="M5 12h14M13 6l6 6-6 6"/>',
  folder: '<path d="M3.5 7a2 2 0 0 1 2-2h4l2 2.5h7a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  chev: '<path d="m9 6 6 6-6 6"/>',
  gh: '<path d="M9 19c-4 1.3-4-2-6-2.5m12 4.5v-3.5c0-1 .1-1.4-.5-2 2.8-.3 5.5-1.4 5.5-6a4.6 4.6 0 0 0-1.3-3.2 4.2 4.2 0 0 0-.1-3.2s-1.1-.3-3.5 1.3a12 12 0 0 0-6.2 0C6.5 2.8 5.4 3.1 5.4 3.1a4.2 4.2 0 0 0-.1 3.2A4.6 4.6 0 0 0 4 9.5c0 4.6 2.7 5.7 5.5 6-.6.6-.6 1.2-.5 2V21"/>',
};
// A help text behind a small info icon: shows on hover, keyboard focus or tap.
function tip(text) {
  return `<button type="button" class="tip" data-tip="${esc(text)}" aria-label="${esc(text)}">${ico('info', 13)}</button>`;
}

// One floating bubble for every tip(), positioned on screen so a scrolling
// modal never clips it.
(() => {
  let pop = null, owner = null;
  const hide = () => { if (pop) pop.hidden = true; owner = null; };
  const show = el => {
    if (!pop) { pop = document.createElement('div'); pop.className = 'tip-pop'; pop.setAttribute('role', 'tooltip'); document.body.appendChild(pop); }
    owner = el;
    pop.textContent = el.dataset.tip;
    pop.hidden = false;
    const r = el.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
    const left = Math.max(8, Math.min(window.innerWidth - w - 8, r.left + r.width / 2 - w / 2));
    const below = r.bottom + 6 + h < window.innerHeight - 8;
    pop.style.left = left + 'px';
    pop.style.top = (below ? r.bottom + 6 : r.top - 6 - h) + 'px';
  };
  document.addEventListener('mouseover', e => { const t = e.target.closest?.('.tip'); if (t) show(t); else if (owner && !owner.matches(':focus')) hide(); });
  document.addEventListener('focusin', e => { const t = e.target.closest?.('.tip'); if (t) show(t); });
  document.addEventListener('focusout', e => { if (e.target === owner) hide(); });
  document.addEventListener('click', e => { const t = e.target.closest?.('.tip'); if (t) { e.preventDefault(); if (owner === t && !pop.hidden) hide(); else show(t); } });
  document.addEventListener('scroll', hide, true);
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && owner) hide(); });
})();

function ico(name, size = 14) {
  return `<svg class="ico" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ''}</svg>`;
}
const AI_LABEL = { QUEUED: 'Queued', RUNNING: 'AI working', FAILED: 'AI failed', NO_CHANGES: 'No changes', DONE: 'PR opened', SUCCEEDED: 'PR opened', PR_CREATED: 'PR opened', COMMITTED: 'Committed', WAITING_USER: 'Waiting for answer', WAITING_QUOTA: 'Waiting for quota', ANSWERED: 'Answered', SUPERSEDED: 'Superseded', IDLE: 'Not started', PLANNED: 'Planned', BLOCKED: 'Waiting on other cards', MERGED: 'Merged', DEPLOYED: 'Deployed', DEPLOY_FAILED: 'Deploy failed' };
const aiLabel = st => AI_LABEL[st] || st;
const PREVIEW_LABEL = { QUEUED: 'Queued', STARTING: 'Starting', LIVE: 'Live', STOPPING: 'Stopping', FAILED: 'Failed' };

// Turns http(s) links in already-escaped text into links (the PR link the AI posts).
function linkify(html) {
  return html.replace(/(^|[\s(>])(https?:\/\/[^\s<]+[^\s<.,;:!?)\]'"])/g, (m, pre, u) => `${pre}<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`);
}

// A small, safe Markdown subset for comments: everything is escaped first,
// then **bold**, *italic*, `code`, ```blocks```, [links](https://…), - lists,
// 1. lists, > quotes, and images: ![name](att:ID) resolves through files
// (the card's comment images: id -> {url}), ![…](upload:N) is an upload in progress.
function md(src, files = {}) {
  const codeBlocks = [];
  let text = String(src || '').replace(/\r\n?/g, '\n')
    .replace(/```[^\n`]*\n([\s\S]*?)(?:```|$)/g, (_, code) => { codeBlocks.push(code.replace(/\n$/, '')); return `\u0000B${codeBlocks.length - 1}\u0000`; });
  const inline = line => {
    const codes = [];
    let h = esc(line).replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000C${codes.length - 1}\u0000`; });
    h = h.replace(/!\[([^\]]*)\]\((att:\d+|upload:\d+|https:\/\/[^\s)]+)\)/g, (m, alt, ref) => {
      if (ref.startsWith('upload:')) return `<span class="md-uploading">${ico('image')} Uploading ${alt.replace(/^uploading\s*/, '')}…</span>`;
      const url = ref.startsWith('att:') ? esc((files[ref.slice(4)] || {}).url || '') : ref;
      if (!url) return `<span class="md-uploading">${ico('image')} ${alt || 'image'}</span>`;
      return `<a class="md-img" href="${url}" target="_blank" rel="noopener noreferrer"><img src="${url}" alt="${alt}" loading="lazy"></a>`;
    });
    h = h.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    h = linkify(h);
    h = h.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>').replace(/(^|[^*\w])\*([^*\s][^*]*?)\*(?!\*)/g, '$1<em>$2</em>');
    return h.replace(/\u0000C(\d+)\u0000/g, (_, i) => `<code>${codes[i]}</code>`);
  };
  const out = [];
  const lines = text.split('\n');
  for (let i = 0; i < lines.length;) {
    const l = lines[i];
    const block = l.match(/^\u0000B(\d+)\u0000$/);
    if (block) { out.push(`<pre><code>${esc(codeBlocks[block[1]])}</code></pre>`); i++; continue; }
    const kinds = [[/^\s*[-*]\s+/, 'ul'], [/^\s*\d+[.)]\s+/, 'ol'], [/^\s*>\s?/, 'blockquote']];
    const kind = kinds.find(([re]) => re.test(l));
    if (kind) {
      const [re, tag] = kind, items = [];
      while (i < lines.length && re.test(lines[i])) items.push(inline(lines[i++].replace(re, '')));
      out.push(tag === 'blockquote' ? `<blockquote>${items.join('<br>')}</blockquote>` : `<${tag}>${items.map(x => `<li>${x}</li>`).join('')}</${tag}>`);
      continue;
    }
    const para = [];
    while (i < lines.length && !/^\u0000B\d+\u0000$/.test(lines[i]) && !kinds.some(([re]) => re.test(lines[i]))) para.push(lines[i++]);
    const body = para.join('\n').replace(/^\n+|\n+$/g, '');
    if (body) out.push(`<p>${body.split('\n').map(inline).join('<br>')}</p>`);
  }
  return out.join('').replace(/\u0000B(\d+)\u0000/g, (_, n) => `<pre><code>${esc(codeBlocks[n])}</code></pre>`);
}

// Comments as a chat: yours on the right, the AI and other people on the left.
// A name shows when the author changes; a day line when the day changes. The
// card's moves between columns show in between as a thin divider.
function commentsHtml(comments, activity = [], files = {}) {
  if (!comments.length && !activity.length) return '<div class="chat-empty">No comments yet. Start one with <code>@ai</code> to instruct the AI.</div>';
  const meId = String((getUser() || {}).id ?? '');
  const items = [...comments.map(c => ({ c, at: new Date(c.created_at) })), ...activity.map(a => ({ a, at: new Date(a.created_at) }))]
    .sort((x, y) => x.at - y.at);
  let prevAuthor = '', prevDay = '';
  return items.map(({ c: cm, a, at }) => {
    const day = at.toDateString();
    const time = at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    let out = '';
    if (day !== prevDay) {
      const label = day === new Date().toDateString() ? 'Today' : at.toLocaleDateString([], { day: 'numeric', month: 'short', year: 'numeric' });
      out += `<div class="chat-day"><span>${esc(label)}</span></div>`;
      prevAuthor = '';
      prevDay = day;
    }
    if (a) {
      prevAuthor = '';
      const what = a.from_column
        ? `Moved from <b>${esc(a.from_column)}</b> to <b>${esc(a.to_column)}</b>`
        : `Moved to <b>${esc(a.to_column)}</b>`;
      return out + `<div class="chat-event" title="${esc((a.user_name || 'Someone') + ' · ' + at.toLocaleString())}"><span>${ico('move', 12)} ${what} · ${time}</span></div>`;
    }
    const isAi = cm.author_type === 'AI';
    const mine = !isAi && meId !== '' && String(cm.user_id ?? '') === meId;
    const author = isAi ? 'ai' : `u${cm.user_id ?? cm.user_name ?? ''}`;
    const cont = author === prevAuthor; // same author again: tighter, no name
    const showName = !mine && !cont;
    prevAuthor = author;
    const name = isAi ? 'AI Agent' : (cm.user_name || 'User');
    return out + `
    <div class="chat-msg ${mine ? 'mine' : 'theirs'}${isAi ? ' ai' : ''}${cont ? ' cont' : ''}">
      ${showName ? `<div class="chat-name">${esc(name)}</div>` : ''}
      <div class="chat-bubble">
        <div class="chat-text md">${md(cm.content, files)}</div>
        <div class="chat-time">${time}</div>
      </div>
    </div>`;
  }).join('');
}

let commentFiles = {}; // the open card's comment images: id -> {url, name}

// The comment editor: Markdown with a toolbar, images by button, paste or drop
// (uploaded right away), Enter for a new line, the send button (or Ctrl+Enter) sends.
function setupComposer(p, cardId) {
  const ta = p.querySelector('#new-comment-input');
  const send = p.querySelector('#new-comment-btn');
  const status = p.querySelector('#cm-status');
  const preview = p.querySelector('#cm-preview');
  const previewBtn = p.querySelector('#cm-preview-btn');
  const fileIn = p.querySelector('#cm-image-input');
  const local = {}; // upload:N -> object URL, shown in the preview while uploading
  let uploading = 0, seq = 0;
  const defaultStatus = status.textContent;
  const sync = () => {
    send.disabled = uploading > 0 || !ta.value.trim();
    status.textContent = uploading ? `Uploading ${uploading} image${uploading > 1 ? 's' : ''}…` : defaultStatus;
    if (!preview.hidden) preview.innerHTML = md(ta.value, { ...commentFiles }) || '<p class="dim">Nothing to preview</p>';
  };
  const fit = () => { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 200) + 'px'; };
  // Insert through the editing commands so Ctrl+Z still works.
  const insert = (text, selFrom, selTo) => {
    ta.focus();
    const start = ta.selectionStart;
    if (!document.execCommand('insertText', false, text)) ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, 'end');
    if (selFrom != null) ta.setSelectionRange(start + selFrom, start + selTo);
    fit(); sync();
  };
  const wrap = (before, after, placeholder) => {
    const sel = ta.value.slice(ta.selectionStart, ta.selectionEnd) || placeholder;
    insert(before + sel + after, before.length, before.length + sel.length);
  };
  const prefixLines = prefix => {
    const v = ta.value;
    const from = v.lastIndexOf('\n', ta.selectionStart - 1) + 1;
    let to = v.indexOf('\n', ta.selectionEnd); if (to < 0) to = v.length;
    ta.setSelectionRange(from, to);
    const block = v.slice(from, to) || '';
    insert(block.split('\n').map(l => prefix + l).join('\n'));
  };
  const ops = {
    bold: () => wrap('**', '**', 'bold text'),
    italic: () => wrap('*', '*', 'italic text'),
    code: () => {
      const sel = ta.value.slice(ta.selectionStart, ta.selectionEnd);
      if (sel.includes('\n')) insert('```\n' + sel + '\n```');
      else wrap('`', '`', 'code');
    },
    link: () => {
      const sel = ta.value.slice(ta.selectionStart, ta.selectionEnd) || 'text';
      insert(`[${sel}](https://)`, sel.length + 3, sel.length + 11);
    },
    list: () => prefixLines('- '),
    quote: () => prefixLines('> '),
  };
  p.querySelectorAll('[data-md]').forEach(b => { b.onclick = () => ops[b.dataset.md](); });

  const upload = async file => {
    if (!file || !file.type.startsWith('image/')) { showToast('Only images can be added to a comment'); return; }
    if (file.size > 10 * 1024 * 1024) { showToast('Images can be 10 MB at most'); return; }
    const n = ++seq;
    const name = (file.name || 'image').replace(/[\[\]()]/g, '').slice(0, 60) || 'image';
    const token = `![uploading ${name}](upload:${n})`;
    local[n] = URL.createObjectURL(file);
    insert((ta.value && !ta.value.endsWith('\n') ? '\n' : '') + token + '\n');
    uploading++; sync();
    try {
      const fd = new FormData();
      fd.append('file', file, file.name || 'image.png');
      const res = await fetch(`/api/tasks/${cardId}/attachments?kind=comment`, {
        method: 'POST', headers: { Authorization: 'Bearer ' + getToken() }, body: fd,
      });
      const j = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(j.error || 'Upload failed');
      const att = j.attachment;
      commentFiles[String(att.id)] = { url: att.file_url || att.url_or_key, name };
      ta.value = ta.value.replace(token, `![${name}](att:${att.id})`);
    } catch (e) {
      ta.value = ta.value.replace(token + '\n', '').replace(token, '');
      showToast(e.message);
    } finally {
      URL.revokeObjectURL(local[n]); delete local[n];
      uploading--; fit(); sync();
    }
  };
  p.querySelector('#cm-image-btn').onclick = () => fileIn.click();
  fileIn.onchange = () => { [...fileIn.files].forEach(upload); fileIn.value = ''; };
  ta.addEventListener('paste', e => {
    const imgs = [...(e.clipboardData?.files || [])].filter(f => f.type.startsWith('image/'));
    if (imgs.length) { e.preventDefault(); imgs.forEach(upload); }
  });
  const composer = p.querySelector('#cm-composer');
  composer.addEventListener('dragover', e => { if ([...e.dataTransfer.items].some(i => i.kind === 'file')) { e.preventDefault(); composer.classList.add('drop'); } });
  composer.addEventListener('dragleave', e => { if (!composer.contains(e.relatedTarget)) composer.classList.remove('drop'); });
  composer.addEventListener('drop', e => {
    composer.classList.remove('drop');
    const imgs = [...e.dataTransfer.files].filter(f => f.type.startsWith('image/'));
    if (imgs.length) { e.preventDefault(); imgs.forEach(upload); }
  });

  previewBtn.onclick = () => {
    preview.hidden = !preview.hidden;
    ta.hidden = !preview.hidden;
    previewBtn.setAttribute('aria-pressed', String(!preview.hidden));
    previewBtn.classList.toggle('on', !preview.hidden);
    sync();
    if (preview.hidden) ta.focus();
  };

  ta.addEventListener('input', () => { fit(); sync(); });
  ta.addEventListener('keydown', e => {
    const mod = e.ctrlKey || e.metaKey;
    if (mod && e.key === 'Enter') { e.preventDefault(); send.click(); return; }
    if (mod && (e.key === 'b' || e.key === 'B')) { e.preventDefault(); ops.bold(); }
    if (mod && (e.key === 'i' || e.key === 'I')) { e.preventDefault(); ops.italic(); }
  });
  send.onclick = async () => {
    const val = ta.value.trim();
    if (!val || send.disabled || !(SERVER_MODE && getToken())) return;
    send.disabled = true;
    try {
      await api(`/api/tasks/${cardId}/comments`, { method: 'POST', body: JSON.stringify({ content: val }) });
      ta.value = '';
      if (!preview.hidden) previewBtn.click();
      fit();
      await refreshComments({ task_id: cardId });
      const list = p.querySelector('#cm-comments');
      list.scrollTop = list.scrollHeight;
    } catch (e) { showToast(e.message); }
    sync();
  };
  sync();
}

// Live comments (AI questions, your answers) without reopening the card
async function refreshComments(payload) {
  const list = document.getElementById('cm-comments');
  if (!payload || !list || String(list.dataset.taskId) !== String(payload.task_id)) return;
  try {
    const { comments, activity, files } = await api(`/api/tasks/${payload.task_id}/comments`);
    const atBottom = list.scrollTop + list.clientHeight >= list.scrollHeight - 20;
    commentFiles = files || {};
    list.innerHTML = commentsHtml(comments || [], activity || [], commentFiles);
    if (atBottom) list.scrollTop = list.scrollHeight;
    const count = document.getElementById('cm-count');
    if (count) count.textContent = (comments || []).length || '';
  } catch {}
}

function cardHTML(c) {
  const attachments = c.attachments || [];
  const imageAtt = attachments.find(a => (a.mime_type && a.mime_type.startsWith('image/')) || (a.storage_type === 'EXTERNAL_URL' && /\.(png|jpe?g|webp|gif)/i.test(a.url_or_key)));
  let thumbSrc = '';
  if (imageAtt) {
    thumbSrc = imageAtt.storage_type === 'EXTERNAL_URL' ? imageAtt.url_or_key : imageAtt.file_url;
  }
  const priority = c.priority || 'MEDIUM';
  const aiStatus = (c.ai_status && c.ai_status !== 'IDLE') ? c.ai_status : null;

  return `
  <article class="card" data-card="${esc(c.id)}" ${MOUSE_DRAG ? 'draggable="true"' : ''}>
    <div class="card-top-bar">
      ${c.task_key ? `<span class="task-key">${esc(c.task_key)}</span>` : ''}
      <span class="priority-badge priority-${esc(priority)}">${esc(priority)}</span>
      ${aiStatus ? `<span class="ai-status-badge ai-${esc(aiStatus)}">${esc(aiLabel(aiStatus))}</span>` : ''}
    </div>
    <p class="card-title">${esc(c.title)}</p>
    ${(c.desc || c.description) ? `<p class="card-desc">${esc(c.desc || c.description)}</p>` : ''}
    ${thumbSrc ? `<img class="card-thumb-preview" src="${esc(thumbSrc)}" alt="" loading="lazy">` : ''}
    ${c.labels && c.labels.length ? `
      <div class="card-labels">
        ${c.labels.map(l => `<span class="label-pill" style="--label:${esc(l.color || '#6d7888')}">${esc(l.name)}</span>`).join('')}
      </div>` : ''}
    <div class="card-bottom-bar">
      <div class="card-metrics">
        ${attachments.length ? `<span class="metric-item" title="Attachments">${ico('clip')} ${attachments.length}</span>` : ''}
        ${c.due ? `<span class="metric-item" title="Due date">${ico('cal')} ${esc(c.due)}</span>` : ''}
        ${c.github_branch && !c.local_path ? `<span class="metric-item" title="Branch">${ico('branch')} <span class="metric-trunc">${esc(c.github_branch)}</span></span>` : ''}
      </div>
    </div>
  </article>`;
}

/* ---------- profile & API key (sidebar footer) ---------- */
function renderProfile() {
  const u = getUser();
  const nameEl = document.getElementById('profile-name');
  const avatarEl = document.getElementById('profile-avatar');
  if (!u) {
    if (nameEl) nameEl.textContent = '—';
    if (avatarEl) avatarEl.textContent = '';
    return;
  }
  if (nameEl) nameEl.textContent = u.name;
  if (avatarEl) {
    const initials = String(u.name || '?').trim().split(/\s+/).slice(0, 2).map(w => w[0]).join('').toUpperCase();
    avatarEl.innerHTML = u.image ? `<img src="${esc(u.image)}" alt="">` : esc(initials);
  }
}

function renderApiKey() {
  const u = getUser();
  const el = document.getElementById('api-key-value');
  if (!el) return;
  if (!u) { el.textContent = '—'; return; }
  el.textContent = u.api_key || '—';
}

async function generateApiKey() {
  try {
    const data = await api('/api/auth/api-key', { method: 'POST', body: JSON.stringify({}) });
    const u = getUser();
    if (u) { u.api_key = data.api_key; setAuth(getToken(), u); }
    renderApiKey();
  } catch (e) { showToast(e.message); }
}

async function revokeApiKey() {
  try {
    await api('/api/auth/api-key', { method: 'POST', body: JSON.stringify({ action: 'revoke' }) });
    const u = getUser();
    if (u) { u.api_key = null; setAuth(getToken(), u); }
    renderApiKey();
  } catch (e) { showToast(e.message); }
}

async function copyApiKey() {
  const u = getUser();
  if (!u || !u.api_key) return;
  try {
    await navigator.clipboard.writeText(u.api_key);
    showToast('API key copied');
  } catch { showToast('Could not copy'); }
}

function showToast(msg) {
  document.querySelectorAll('.toast').forEach(old => old.remove()); // one at a time, never stacked
  const t = document.createElement('div');
  t.className = 'toast';
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 2600);
}

/* ---------- overlays / modal / prompt ---------- */
function openOverlay(contentHTML, extraClass = '') {
  overlay.innerHTML = `<div class="overlay-panel ${extraClass}">${contentHTML}</div>`;
  overlay.hidden = false;
  return overlay.firstElementChild;
}
function closeOverlay() { overlay.hidden = true; overlay.innerHTML = ''; }

function showConfirm(title, msg, onYes) {
  const p = openOverlay(`
    <h3>${esc(title)}</h3>
    <p class="overlay-msg">${esc(msg)}</p>
    <div class="overlay-actions">
      <button class="ghost" data-x="no">Cancel</button>
      <button class="danger" data-x="yes">Delete</button>
    </div>`);
  p.querySelector('[data-x="no"]').onclick = closeOverlay;
  p.querySelector('[data-x="yes"]').onclick = () => { closeOverlay(); onYes(); };
}

// Deleting a card asks for its key (KAN-4), so a slip of the mouse deletes nothing.
function confirmDeleteTask(card, onCancel, onYes) {
  const key = String(card.task_key || '').trim();
  const p = openOverlay(`
    <h3>Delete ${esc(key || 'this task')}?</h3>
    <p class="overlay-msg"><b>${esc(card.title || 'Untitled')}</b> is deleted with its comments, images and AI runs. This cannot be undone.</p>
    ${key ? `<label class="field-label" for="del-key">Type <code>${esc(key)}</code> to confirm</label>
    <input class="auth-input" id="del-key" placeholder="${esc(key)}" autocomplete="off" spellcheck="false">` : ''}
    <div class="overlay-actions">
      <button class="ghost" data-x="no">Cancel</button>
      <button class="danger" data-x="yes" ${key ? 'disabled' : ''}>Delete task</button>
    </div>`);
  const input = p.querySelector('#del-key');
  const yes = p.querySelector('[data-x="yes"]');
  const matches = () => !key || input.value.trim().toUpperCase() === key.toUpperCase();
  if (input) {
    input.oninput = () => { yes.disabled = !matches(); };
    input.onkeydown = e => {
      if (e.key === 'Enter' && matches()) yes.click();
      if (e.key === 'Escape') { e.stopPropagation(); onCancel(); }
    };
    setTimeout(() => input.focus(), 0);
  }
  p.querySelector('[data-x="no"]').onclick = onCancel;
  yes.onclick = () => { if (matches()) onYes(); };
}

function showPrompt(title, placeholder, value, onOk) {
  const p = openOverlay(`
    <h3>${esc(title)}</h3>
    <input class="auth-input" id="prompt-input" placeholder="${esc(placeholder)}" value="${esc(value || '')}">
    <div class="overlay-actions">
      <button class="ghost" data-x="no">Cancel</button>
      <button data-x="ok">Create</button>
    </div>`);
  const input = p.querySelector('#prompt-input');
  input.focus(); input.select();
  input.onkeydown = e => { if (e.key === 'Enter') p.querySelector('[data-x="ok"]').click(); if (e.key === 'Escape') closeOverlay(); };
  p.querySelector('[data-x="no"]').onclick = closeOverlay;
  p.querySelector('[data-x="ok"]').onclick = () => {
    const v = input.value.trim();
    closeOverlay();
    if (v) onOk(v);
  };
}

async function openCardModal(cardId) {
  let card;
  for (const b of state.boards) for (const c of b.columns) {
    const f = c.cards.find(x => String(x.id) === String(cardId));
    if (f) { card = f; break; }
  }
  if (!card) return;

  // Refresh fresh task details from backend if server mode
  if (SERVER_MODE && getToken()) {
    try {
      const res = await api(`/api/tasks/${cardId}`);
      if (res && res.task) {
        Object.assign(card, res.task);
      }
    } catch {}
  }

  const allAttachments = card.attachments || [];
  const fileAttachments = allAttachments.filter(a => a.storage_type !== 'EXTERNAL_URL');
  const linkAttachments = allAttachments.filter(a => a.storage_type === 'EXTERNAL_URL');
  const comments = card.comments || [];
  const priority = card.priority || 'MEDIUM';
  // Moving from the modal: drag-and-drop does not work on touch screens.
  const cardBoard = board();
  const curCol = cardBoard ? cardBoard.columns.find(c => c.cards.some(x => String(x.id) === String(cardId))) : null;
  if (String(cardTabFor) !== String(cardId)) {
    cardTabFor = cardId;
    cardTab = card.ai_status === 'WAITING_USER' ? 'comments' : 'details'; // the AI asked: open the chat
  }

  const modalHtml = `
    <div class="jira-modal-header">
      <span class="key-breadcrumb">${esc(card.task_key || ('TASK-' + card.id))}</span>
      <button class="icon-btn" data-x="close" title="Close">✕</button>
    </div>
    <div class="jira-modal-body">
      <div class="jira-modal-main">
        <div class="card-tabs" role="tablist">
          <button class="card-tab ${cardTab === 'details' ? 'active' : ''}" data-tab="details" role="tab">Details</button>
          <button class="card-tab ${cardTab === 'comments' ? 'active' : ''}" data-tab="comments" role="tab">Comments<span class="tab-count" id="cm-count">${comments.length || ''}</span></button>
          <button class="card-tab ${cardTab === 'ai' ? 'active' : ''}" data-tab="ai" role="tab">${ico('bolt')} AI<span class="ai-status-badge ai-${esc(card.ai_status || 'IDLE')} tab-badge" id="cm-ai-status">${esc(aiLabel(card.ai_status || 'IDLE'))}</span></button>
        </div>
        <div class="card-pane" data-pane="details" ${cardTab === 'details' ? '' : 'hidden'}>
        <div>
          <label class="jira-section-title">Title</label>
          <input class="auth-input title-input" id="cm-title" value="${esc(card.title)}" placeholder="Task title">
        </div>

        <div class="field-row three">
          ${curCol ? `<div>
            <label class="jira-section-title">Column</label>
            <select class="auth-input" id="cm-column">
              ${cardBoard.columns.map(c => `<option value="${esc(c.id)}" ${c === curCol ? 'selected' : ''}>${esc(c.name)}</option>`).join('')}
            </select>
          </div>` : ''}
          <div>
            <label class="jira-section-title">Priority</label>
            <select class="auth-input" id="cm-priority">
              <option value="LOW" ${priority === 'LOW' ? 'selected' : ''}>Low</option>
              <option value="MEDIUM" ${priority === 'MEDIUM' ? 'selected' : ''}>Medium</option>
              <option value="HIGH" ${priority === 'HIGH' ? 'selected' : ''}>High</option>
              <option value="URGENT" ${priority === 'URGENT' ? 'selected' : ''}>Urgent</option>
            </select>
          </div>
          <div>
            <label class="jira-section-title">Due date</label>
            <input class="auth-input" id="cm-due" type="date" value="${esc(card.due || '')}">
          </div>
        </div>

        <!-- 1. Media & Attachments Section (Upload Teratas & Carousel) -->
        <div class="media-section-card">
          <div class="media-section-header">
            <label class="jira-section-title flush">Attachments</label>
            ${allAttachments.length ? `<span class="ai-sub">${fileAttachments.length} file · ${linkAttachments.length} link</span>` : ''}
          </div>

          <!-- Input Upload Media Teratas -->
          <div class="media-dropzone" id="media-dropzone">
            <div class="media-dropzone-icon">${ico('image', 18)}</div>
            <div class="media-dropzone-text">Drop images here or <span class="text-link">choose a file</span></div>
            <div class="media-dropzone-hint">PNG, JPG, GIF, WebP, SVG</div>
            <input type="file" id="file-upload-input" accept="image/*" multiple style="display:none;">
          </div>

          <!-- Status Uploading Bar -->
          <div class="media-uploading-bar" id="media-uploading-bar">
            <div class="media-spinner"></div>
            <span id="media-uploading-text">Uploading media to Beacon Storage…</span>
          </div>

          <!-- Add media by link -->
          <div class="media-link-bar">
            <input class="auth-input" id="new-att-url" placeholder="Or paste an image URL (https://…)">
            <button class="ghost small nowrap" id="new-att-url-btn">Add link</button>
          </div>

          <!-- Media carousel (uploaded files) -->
          ${fileAttachments.length > 0 ? `
            <div class="media-carousel" id="media-carousel">
              <div class="carousel-stage">
                ${fileAttachments.length > 1 ? '<button class="carousel-nav prev" id="carousel-prev" title="Previous (←)">‹</button>' : ''}
                <div class="carousel-slide-view">
                  <img class="carousel-main-img" id="carousel-main-img" src="${esc(fileAttachments[0].file_url)}" alt="${esc(fileAttachments[0].name)}" title="Click to view full image">
                  <div class="carousel-overlay-actions">
                    <div class="carousel-meta-badge">
                      <strong id="carousel-counter">1 / ${fileAttachments.length}</strong>
                      <span id="carousel-filename" class="carousel-filename">${esc(fileAttachments[0].name)}</span>
                    </div>
                    <div class="carousel-btn-group">
                      <button class="carousel-action-btn" id="carousel-zoom-btn" title="Open in a new tab">Open</button>
                      <button class="carousel-action-btn danger" id="carousel-del-btn" data-att-id="${fileAttachments[0].id}" title="Delete image">Delete</button>
                    </div>
                  </div>
                </div>
                ${fileAttachments.length > 1 ? '<button class="carousel-nav next" id="carousel-next" title="Next (→)">›</button>' : ''}
              </div>
              ${fileAttachments.length > 1 ? `
                <div class="carousel-thumbs" id="carousel-thumbs">
                  ${fileAttachments.map((a, idx) => `
                    <img class="carousel-thumb ${idx === 0 ? 'active' : ''}" data-slide-idx="${idx}" src="${esc(a.file_url)}" title="${esc(a.name)}">
                  `).join('')}
                </div>
              ` : ''}
            </div>
          ` : ''}

          <!-- Linked media (below the carousel) -->
          ${linkAttachments.length > 0 ? `
            <div class="media-links-section">
              <div class="media-links-title">
                <span>Link (${linkAttachments.length})</span>
              </div>
              <div class="media-links-list">
                ${linkAttachments.map(la => {
                  const isImg = /\.(png|jpe?g|webp|gif|svg)(\?.*)?$/i.test(la.url_or_key);
                  return `
                    <div class="media-link-item">
                      ${isImg ? `<img class="media-link-preview" src="${esc(la.url_or_key)}" title="${esc(la.name)}" onclick="window.open('${esc(la.url_or_key)}', '_blank')">`
                              : `<div class="media-link-icon-placeholder">${ico('link')}</div>`}
                      <div class="media-link-info">
                        <div class="media-link-name">${esc(la.name || 'Media Link')}</div>
                        <a class="media-link-url" href="${esc(la.url_or_key)}" target="_blank" rel="noopener noreferrer">${esc(la.url_or_key)}</a>
                      </div>
                      <button class="icon-btn danger-text" data-att-del="${la.id}" title="Delete Link">✕</button>
                    </div>`;
                }).join('')}
              </div>
            </div>
          ` : ''}
        </div>

        <div>
          <label class="jira-section-title">Description</label>
          <textarea class="auth-input" id="cm-desc" rows="3" placeholder="Add a description…">${esc(card.desc || card.description || '')}</textarea>
        </div>

        </div>
        <div class="card-pane chat-pane" data-pane="comments" ${cardTab === 'comments' ? '' : 'hidden'}>
          <div class="chat-list" id="cm-comments" data-task-id="${esc(card.id)}">${commentsHtml(comments, card.activity || [], card.files || {})}</div>
          <div class="composer" id="cm-composer">
            <div class="composer-tools" role="toolbar" aria-label="Formatting">
              <button type="button" class="tool" data-md="bold" title="Bold (Ctrl+B)" aria-label="Bold">${ico('bold', 15)}</button>
              <button type="button" class="tool" data-md="italic" title="Italic (Ctrl+I)" aria-label="Italic">${ico('italic', 15)}</button>
              <button type="button" class="tool" data-md="code" title="Code" aria-label="Code">${ico('code', 15)}</button>
              <button type="button" class="tool" data-md="link" title="Link" aria-label="Link">${ico('link', 15)}</button>
              <button type="button" class="tool" data-md="list" title="List" aria-label="List">${ico('list', 15)}</button>
              <button type="button" class="tool" data-md="quote" title="Quote" aria-label="Quote">${ico('quote', 15)}</button>
              <button type="button" class="tool" id="cm-image-btn" title="Add an image (or paste / drop one)" aria-label="Add an image">${ico('image', 15)}</button>
              <span class="tools-gap"></span>
              <button type="button" class="tool" id="cm-preview-btn" title="Preview" aria-label="Preview" aria-pressed="false">${ico('eye', 15)}</button>
            </div>
            <textarea id="new-comment-input" rows="2" placeholder="${card.ai_status === 'WAITING_USER' ? 'Answer the AI… (it continues on its own)' : 'Write a comment… start with @ai to instruct the AI'}"></textarea>
            <div class="composer-preview chat-text md" id="cm-preview" hidden></div>
            <div class="composer-foot">
              <span class="composer-status" id="cm-status">${MOUSE_DRAG ? 'Markdown · Ctrl+Enter sends' : 'Markdown'}</span>
              <button type="button" class="send-btn" id="new-comment-btn" title="Send" aria-label="Send" disabled>${ico('send', 16)}</button>
            </div>
            <input type="file" id="cm-image-input" accept="image/*" multiple hidden>
          </div>
        </div>
        <div class="card-pane" data-pane="ai" ${cardTab === 'ai' ? '' : 'hidden'}>
          <div class="ai-box">
            <div>
              <label class="jira-section-title">Worker</label>
              <div class="worker-picker" id="cm-workers"><div class="field-hint">Loading workers…</div></div>
            </div>
            <div>
              <label class="jira-section-title" for="cm-model">Model</label>
              <select class="auth-input" id="cm-model">
                <option value="${esc(card.ai_model || '')}">${esc(card.ai_model || 'Default (your AI keys, in order)')}</option>
              </select>
            </div>
            <div>
              <div class="source-head">
                <label class="jira-section-title flush">Code ${tip('The repositories and folders this card changes. The AI works on all of them as one change: each repository gets its own branch and PR, each folder its own commit.')}</label>
                <div class="src-add">
                  <button type="button" class="ghost small" id="src-add-github">${ico('plus', 13)} Repository</button>
                  <button type="button" class="ghost small" id="src-add-folder">${ico('plus', 13)} Folder</button>
                </div>
              </div>
              <div class="src-tree" id="cm-sources"></div>
            </div>
            <div class="ai-actions">
              <button class="ghost small accent-btn" id="run-ai-btn">${ico('bolt')} Build with AI</button>
              <button class="ghost small" id="plan-ai-btn">Plan with AI</button>
              ${tip('Build: the AI changes the code (a PR on GitHub, or a commit in the folder). Plan: the AI splits this card into ordered cards. Add instructions in a comment starting with @ai.')}
            </div>
          </div>

          <div class="preview-box">
            <div class="preview-head">
              <label class="jira-section-title flush">Preview ${tip("Runs this card's work on its server so you can try it first. With Tailscale on that server the link is its Tailscale address (open it from your devices on the same tailnet); otherwise it opens through Fleet.")}</label>
              ${card.preview_status ? `<span class="ai-status-badge preview-${esc(card.preview_status)}">${esc(PREVIEW_LABEL[card.preview_status] || card.preview_status)}</span>` : ''}
            </div>
            ${(card.sources || []).length > 1 ? sourcePreviewsHtml(card.sources)
              : card.preview_url && card.preview_status === 'LIVE' ? `<div class="side-row start">${ico('link')} <a class="text-link" href="${esc(card.preview_url)}" target="_blank" rel="noopener">${esc(card.preview_url)}</a></div>` : ''}
            <div class="ai-actions">
              <button class="ghost small" id="preview-btn" ${['QUEUED', 'STARTING', 'STOPPING'].includes(card.preview_status) ? 'disabled' : ''}>${card.preview_status === 'LIVE' ? 'Redeploy preview' : 'Deploy preview'}</button>
              ${['LIVE', 'FAILED'].includes(card.preview_status) ? '<button class="ghost small danger-text" id="preview-stop-btn">Stop</button>' : ''}
            </div>
          </div>

          ${(card.sources || []).length > 1 ? sourceResultsHtml(card.sources) : (!card.local_path && (card.github_branch || card.github_pr_url)) || card.deploy_url ? `
          <div class="side-box">
            ${card.deploy_url ? `<div class="side-row start">${ico('link')} <a class="text-link" href="${esc(card.deploy_url)}" target="_blank" rel="noopener">${esc(card.deploy_url)}</a></div>` : ''}
            ${card.github_branch && !card.local_path ? `<div class="side-row start">${ico('branch')} <code>${esc(card.github_branch)}</code></div>` : ''}
            ${card.github_pr_url && !card.local_path ? `<div class="side-row start">${ico('pr')} <a class="text-link" href="${esc(card.github_pr_url)}" target="_blank" rel="noopener">Pull Request #${esc(card.github_pr_number || '')}</a></div>` : ''}
          </div>` : ''}

          ${planLinksHtml(card)}

          <div class="ai-run-panel" id="cm-ai-runs"></div>
        </div>
      </div>
    </div>
    <div class="jira-modal-footer">
      <button class="ghost danger-text small" data-x="del">Delete task</button>
      <button data-x="ok" class="primary">Save</button>
    </div>`;

  const p = openOverlay(modalHtml, 'jira-modal');
  const title = p.querySelector('#cm-title');
  const desc = p.querySelector('#cm-desc');
  const prioritySel = p.querySelector('#cm-priority');
  const due = p.querySelector('#cm-due');

  p.querySelector('[data-x="close"]').onclick = closeOverlay;

  const colSel = p.querySelector('#cm-column');
  if (colSel) colSel.onchange = () => {
    const to = cardBoard.columns.find(c => String(c.id) === colSel.value);
    if (!to) return;
    moveCard(cardId, to.id, to.cards.length);
    showToast('Moved to ' + to.name);
  };

  // --- Media & Attachment Handlers ---
  const mediaDropzone = p.querySelector('#media-dropzone');
  const fileUploadInput = p.querySelector('#file-upload-input');
  const uploadBar = p.querySelector('#media-uploading-bar');
  const uploadText = p.querySelector('#media-uploading-text');

  async function uploadFiles(files) {
    if (!files || !files.length) return;
    if (uploadBar) uploadBar.style.display = 'flex';
    try {
      const token = getToken();
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        if (uploadText) uploadText.textContent = `Uploading ${i + 1} of ${files.length}: ${file.name}…`;
        const formData = new FormData();
        formData.append('file', file);
        const res = await fetch(`/api/tasks/${cardId}/attachments`, {
          method: 'POST',
          headers: { Authorization: 'Bearer ' + token },
          body: formData,
        });
        if (!res.ok) throw new Error(`Upload failed for ${file.name}`);
      }
      openCardModal(cardId);
    } catch (e) {
      alert('Upload error: ' + e.message);
      if (uploadBar) uploadBar.style.display = 'none';
    }
  }

  if (mediaDropzone && fileUploadInput) {
    mediaDropzone.onclick = () => fileUploadInput.click();
    fileUploadInput.onchange = () => {
      uploadFiles(Array.from(fileUploadInput.files));
    };

    ['dragenter', 'dragover'].forEach(evt => {
      mediaDropzone.addEventListener(evt, e => {
        e.preventDefault();
        e.stopPropagation();
        mediaDropzone.classList.add('dragover');
      });
    });
    ['dragleave', 'drop'].forEach(evt => {
      mediaDropzone.addEventListener(evt, e => {
        e.preventDefault();
        e.stopPropagation();
        mediaDropzone.classList.remove('dragover');
      });
    });
    mediaDropzone.addEventListener('drop', e => {
      const dtFiles = Array.from(e.dataTransfer.files).filter(f => f.type.startsWith('image/'));
      if (dtFiles.length) uploadFiles(dtFiles);
    });
  }

  // Add Attachment URL
  const newAttUrl = p.querySelector('#new-att-url');
  const newAttBtn = p.querySelector('#new-att-url-btn');
  if (newAttBtn && newAttUrl) {
    const submitUrl = async () => {
      const url = newAttUrl.value.trim();
      if (!url) return;
      if (SERVER_MODE && getToken()) {
        try {
          const defaultName = url.split('/').pop().split('?')[0] || 'Media Link';
          await api(`/api/tasks/${cardId}/attachments`, {
            method: 'POST',
            body: JSON.stringify({ name: defaultName, url }),
          });
          openCardModal(cardId);
        } catch (e) { alert(e.message); }
      }
    };
    newAttBtn.onclick = submitUrl;
    newAttUrl.onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); submitUrl(); } };
  }

  // Media Carousel Logic (Files uploaded directly)
  if (fileAttachments.length > 0) {
    let activeSlide = 0;
    const mainImg = p.querySelector('#carousel-main-img');
    const counter = p.querySelector('#carousel-counter');
    const filenameEl = p.querySelector('#carousel-filename');
    const delBtn = p.querySelector('#carousel-del-btn');
    const zoomBtn = p.querySelector('#carousel-zoom-btn');
    const prevBtn = p.querySelector('#carousel-prev');
    const nextBtn = p.querySelector('#carousel-next');
    const thumbs = p.querySelectorAll('.carousel-thumb');

    function renderSlide(idx) {
      if (idx < 0) idx = fileAttachments.length - 1;
      if (idx >= fileAttachments.length) idx = 0;
      activeSlide = idx;
      const att = fileAttachments[activeSlide];
      const src = att.file_url;
      if (mainImg) {
        mainImg.style.opacity = '0.3';
        mainImg.src = src;
        mainImg.onload = () => { mainImg.style.opacity = '1'; };
        mainImg.alt = att.name;
        mainImg.onclick = () => window.open(src, '_blank');
      }
      if (counter) counter.textContent = `${activeSlide + 1} / ${fileAttachments.length}`;
      if (filenameEl) filenameEl.textContent = att.name;
      if (delBtn) delBtn.dataset.attId = att.id;
      if (zoomBtn) zoomBtn.onclick = () => window.open(src, '_blank');
      thumbs.forEach((th, i) => {
        if (i === activeSlide) th.classList.add('active');
        else th.classList.remove('active');
      });
    }

    if (prevBtn) prevBtn.onclick = e => { e.stopPropagation(); renderSlide(activeSlide - 1); };
    if (nextBtn) nextBtn.onclick = e => { e.stopPropagation(); renderSlide(activeSlide + 1); };
    if (delBtn) {
      delBtn.onclick = async e => {
        e.stopPropagation();
        const attId = delBtn.dataset.attId;
        if (!attId) return;
        if (confirm('Delete this file?')) {
          await api(`/api/attachments/${attId}`, { method: 'DELETE' });
          openCardModal(cardId);
        }
      };
    }
    if (zoomBtn) {
      zoomBtn.onclick = e => {
        e.stopPropagation();
        const att = fileAttachments[activeSlide];
        if (att) window.open(att.file_url, '_blank');
      };
    }
    thumbs.forEach(th => {
      th.onclick = e => {
        e.stopPropagation();
        renderSlide(parseInt(th.dataset.slideIdx, 10));
      };
    });
  }

  // Delete Link Attachment
  p.querySelectorAll('[data-att-del]').forEach(btn => {
    btn.onclick = async e => {
      e.stopPropagation();
      const attId = btn.dataset.attDel;
      if (confirm('Delete this link?')) {
        await api(`/api/attachments/${attId}`, { method: 'DELETE' });
        openCardModal(cardId);
      }
    };
  });

  // Tabs: Details | Comments
  const chatList = p.querySelector('#cm-comments');
  const toBottom = () => { chatList.scrollTop = chatList.scrollHeight; };
  const showTab = tab => {
    cardTab = tab;
    p.querySelectorAll('.card-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
    p.querySelectorAll('.card-pane').forEach(el => { el.hidden = el.dataset.pane !== tab; });
    if (tab === 'comments') {
      toBottom();
      // On a phone, focusing would pop up the keyboard: let people read first, tap to write.
      if (MOUSE_DRAG) p.querySelector('#new-comment-input').focus();
    }
  };
  p.querySelectorAll('.card-tab').forEach(b => { b.onclick = () => showTab(b.dataset.tab); });
  if (cardTab === 'comments') requestAnimationFrame(toBottom);

  commentFiles = card.files || {};
  setupComposer(p, cardId);

  // AI Trigger
  setupAiPanel(p, card);
  const saveAiFields = async ({ needCode }) => {
    const f = aiFieldsOf(p, card);
    const srcs = f.sources || [];
    if (needCode && !srcs.length) throw new Error('Add a repository or a folder first');
    if (srcs.some(s => s.kind === 'GITHUB' && !s.github_repo)) throw new Error('Pick a repository for every GitHub source, or remove it');
    if (srcs.some(s => s.kind === 'FOLDER' && !s.local_path)) throw new Error('Type a folder for every folder source, or remove it');
    if (srcs.some(s => s.kind === 'FOLDER') && !f.ai_node) throw new Error('Pick the worker that has the folders');
    if (srcs.some(s => s.kind === 'FOLDER' && s.local_path.split('/').includes('..'))) throw new Error('Use a folder name like profile or profile/web, without ..');
    await api(`/api/tasks/${cardId}`, { method: 'PATCH', body: JSON.stringify(f) });
  };
  p.querySelector('#run-ai-btn').onclick = async () => {
    if (!(SERVER_MODE && getToken())) return;
    try {
      await saveAiFields({ needCode: true });
      await api(`/api/tasks/${cardId}/ai-runs`, { method: 'POST', body: '{}' });
      showToast('AI run queued for ' + (card.task_key || 'task'));
      openCardModal(cardId);
    } catch (e) { showToast(e.message); }
  };

  const previewCall = async method => {
    if (!(SERVER_MODE && getToken())) return;
    try {
      if (method === 'POST') await saveAiFields({ needCode: true });
      await api(`/api/tasks/${cardId}/ai-preview`, { method, body: '{}' });
      showToast(method === 'POST' ? 'Preview queued' : 'Stopping the preview');
      openCardModal(cardId);
    } catch (e) { showToast(e.message); }
  };
  p.querySelector('#preview-btn').onclick = () => previewCall('POST');
  const stopBtn = p.querySelector('#preview-stop-btn');
  if (stopBtn) stopBtn.onclick = () => previewCall('DELETE');

  p.querySelector('#plan-ai-btn').onclick = async () => {
    if (!(SERVER_MODE && getToken())) return;
    try {
      await saveAiFields({ needCode: false });
      await api(`/api/tasks/${cardId}/ai-plan`, { method: 'POST', body: '{}' });
      showToast('AI is planning ' + (card.task_key || 'task'));
      openCardModal(cardId);
    } catch (e) { showToast(e.message); }
  };
  p.querySelectorAll('[data-open-task]').forEach(a => {
    a.onclick = e => { e.preventDefault(); openCardModal(Number(a.dataset.openTask)); };
  });

  // Delete Task
  p.querySelector('[data-x="del"]').onclick = () => confirmDeleteTask(card, () => openCardModal(cardId), async () => {
    if (SERVER_MODE && getToken()) {
      try {
        await api(`/api/tasks/${cardId}`, { method: 'DELETE' });
        closeOverlay();
        refreshState();
      } catch (e) { alert(e.message); }
      return;
    }
    for (const b of state.boards) for (const c of b.columns) {
      const i = c.cards.findIndex(x => String(x.id) === String(cardId));
      if (i >= 0) { c.cards.splice(i, 1); break; }
    }
    closeOverlay(); save(); render();
  });

  // Save Task Changes
  p.querySelector('[data-x="ok"]').onclick = async () => {
    const newTitle = title.value.trim() || card.title;
    const newDesc = desc.value.trim();
    const newPriority = prioritySel.value;
    const newDue = due.value || undefined;

    card.title = newTitle;
    card.desc = newDesc;
    card.priority = newPriority;
    card.due = newDue;
    touch(card);

    if (SERVER_MODE && getToken()) {
      try {
        await api(`/api/tasks/${cardId}`, {
          method: 'PATCH',
          body: JSON.stringify({
            title: newTitle,
            description: newDesc,
            priority: newPriority,
            due_date: newDue,
            ...aiFieldsOf(p, card),
          }),
        });
        closeOverlay();
        refreshState();
        return;
      } catch (e) {
        alert(e.message);
      }
    }
    closeOverlay(); save(); render();
  };
}

function inlineRename(el, value, onOk) {
  const input = document.createElement('input');
  input.className = 'inline-input';
  input.value = value;
  el.replaceWith(input);
  input.focus(); input.select();
  let done = false;
  const commit = ok => {
    if (done) return; done = true;
    const v = input.value.trim();
    render();
    if (ok && v && v !== value) onOk(v);
  };
  input.onkeydown = e => {
    if (e.key === 'Enter') commit(true);
    if (e.key === 'Escape') commit(false);
  };
  input.onblur = () => commit(true);
}

/* ---------- context menu ---------- */
function closeMenu() { menuEl?.remove(); menuEl = null; }
function openMenu(x, y, items) {
  closeMenu();
  menuEl = document.createElement('div');
  menuEl.className = 'menu';
  for (const it of items) {
    const btn = document.createElement('button');
    btn.textContent = it.label;
    if (it.warn) btn.className = 'warn';
    btn.onclick = () => { closeMenu(); it.fn(); };
    menuEl.appendChild(btn);
  }
  document.body.appendChild(menuEl);
  const r = menuEl.getBoundingClientRect();
  menuEl.style.left = Math.min(x, innerWidth - r.width - 8) + 'px';
  menuEl.style.top = Math.min(y, innerHeight - r.height - 8) + 'px';
}

/* ---------- quick add ---------- */
function quickAdd(colId) {
  const list = document.querySelector(`.card-list[data-col="${colId}"]`);
  if (!list) return;
  const input = document.createElement('input');
  input.className = 'inline-input';
  input.placeholder = 'Task title… (Enter to add)';
  list.appendChild(input);
  input.focus();
  const close = () => { if (input.isConnected) render(); };
  input.onkeydown = e => {
    if (e.key === 'Enter') {
      const v = input.value.trim();
      if (v) { addCard(colId, v); quickAdd(colId); }
    } else if (e.key === 'Escape') close();
  };
  input.onblur = close;
}

/* ============================================================
   Drag & drop (native HTML5)
   ============================================================ */
document.addEventListener('dragstart', e => {
  const cardEl = e.target.closest?.('.card');
  if (cardEl) {
    drag = { type: 'card', cardId: cardEl.dataset.card };
    cardEl.classList.add('dragging');
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', cardEl.dataset.card);
    return;
  }
  const head = e.target.closest?.('.column-head');
  if (head) {
    const colEl = head.closest('.column');
    drag = { type: 'column', colId: colEl.dataset.col };
    colEl.classList.add('dragging');
    e.dataTransfer.effectAllowed = 'move';
    e.dataTransfer.setData('text/plain', colEl.dataset.col);
  }
});

document.addEventListener('dragend', () => {
  drag = null;
  document.querySelectorAll('.dragging,.drop-before,.drop-after,.drop-side,.drop-side-left').forEach(el => el.classList.remove('dragging', 'drop-before', 'drop-after', 'drop-side', 'drop-side-left'));
});

document.addEventListener('dragover', e => {
  if (!drag) return;
  const colEl = e.target.closest?.('.column');
  if (!colEl) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';

  if (drag.type === 'card') {
    document.querySelectorAll('.drop-before,.drop-after').forEach(el => el.classList.remove('drop-before', 'drop-after'));
    const cardEl = e.target.closest('.card');
    if (cardEl && String(cardEl.dataset.card) !== String(drag.cardId)) {
      const r = cardEl.getBoundingClientRect();
      cardEl.classList.add(e.clientY < r.top + r.height / 2 ? 'drop-before' : 'drop-after');
    }
  } else {
    document.querySelectorAll('.drop-side,.drop-side-left').forEach(el => el.classList.remove('drop-side', 'drop-side-left'));
    if (String(colEl.dataset.col) !== String(drag.colId)) {
      const r = colEl.getBoundingClientRect();
      colEl.classList.add(e.clientX < r.left + r.width / 2 ? 'drop-side-left' : 'drop-side');
    }
  }
});

document.addEventListener('drop', e => {
  if (!drag) return;
  const colEl = e.target.closest?.('.column');
  if (!colEl) return;
  e.preventDefault();
  const targetColId = colEl.dataset.col;
  const b = board();

  if (drag.type === 'card') {
    const toCol = b.columns.find(c => String(c.id) === String(targetColId));
    const hovered = document.querySelector('.drop-before,.drop-after');
    let index = toCol.cards.length;
    if (hovered) {
      const r = hovered.getBoundingClientRect();
      const before = e.clientY < r.top + r.height / 2;
      const i = toCol.cards.findIndex(c => String(c.id) === String(hovered.dataset.card));
      index = before ? i : i + 1;
    }
    moveCard(drag.cardId, targetColId, index);
  } else {
    const from = b.columns.findIndex(c => String(c.id) === String(drag.colId));
    const to = b.columns.findIndex(c => String(c.id) === String(targetColId));
    const r = colEl.getBoundingClientRect();
    let index = e.clientX < r.left + r.width / 2 ? to : to + 1;
    if (from < to) index -= 1;
    moveColumn(drag.colId, index);
  }
  drag = null;
});

/* ============================================================
   Touch drag: hold a card, then move it. Near the screen edges the
   board scrolls sideways (and a long column scrolls up or down).
   ============================================================ */
const touchDrag = { timer: null, active: false, cardId: null, el: null, ghost: null, x: 0, y: 0, dx: 0, dy: 0, startX: 0, startY: 0, raf: 0 };
const HOLD_MS = 350, EDGE = 56;

function touchDragCleanup() {
  clearTimeout(touchDrag.timer); touchDrag.timer = null;
  cancelAnimationFrame(touchDrag.raf);
  touchDrag.ghost?.remove();
  document.querySelectorAll('.dragging,.drop-before,.drop-after,.drag-over').forEach(el => el.classList.remove('dragging', 'drop-before', 'drop-after', 'drag-over'));
  document.getElementById('columns')?.classList.remove('touch-dragging');
  Object.assign(touchDrag, { active: false, cardId: null, el: null, ghost: null });
}

// The column under the finger's x position: empty columns are short, so
// anywhere above or below one counts as over it.
function columnAtX(x) {
  return [...document.querySelectorAll('#columns .column')].find(el => { const r = el.getBoundingClientRect(); return x >= r.left && x <= r.right; }) || null;
}

// What is under the finger: the column, and the card to drop before or after.
function touchDropTarget() {
  const colEl = columnAtX(touchDrag.x);
  if (!colEl) return null;
  const under = document.elementFromPoint(touchDrag.x, touchDrag.y);
  const cardEl = colEl.contains(under) ? under.closest('.card') : null;
  if (cardEl && String(cardEl.dataset.card) === String(touchDrag.cardId)) return { colEl, self: true };
  if (cardEl) {
    const r = cardEl.getBoundingClientRect();
    return { colEl, cardEl, before: touchDrag.y < r.top + r.height / 2 };
  }
  return { colEl };
}

function touchDragHighlight() {
  document.querySelectorAll('.drop-before,.drop-after,.drag-over').forEach(el => el.classList.remove('drop-before', 'drop-after', 'drag-over'));
  const t = touchDropTarget();
  if (!t || t.self) return;
  if (t.cardEl) t.cardEl.classList.add(t.before ? 'drop-before' : 'drop-after');
  else t.colEl.classList.add('drag-over');
}

// Runs every frame while dragging: scroll when the finger is near an edge.
function touchDragTick() {
  if (!touchDrag.active) return;
  const cols = document.getElementById('columns');
  const box = cols.getBoundingClientRect();
  const speed = d => Math.ceil((EDGE - Math.max(0, d)) / EDGE * 9); // faster the closer to the edge
  let moved = false;
  if (touchDrag.x < box.left + EDGE && cols.scrollLeft > 0) { cols.scrollLeft -= speed(touchDrag.x - box.left); moved = true; }
  else if (touchDrag.x > box.right - EDGE && cols.scrollLeft < cols.scrollWidth - cols.clientWidth) { cols.scrollLeft += speed(box.right - touchDrag.x); moved = true; }
  const list = columnAtX(touchDrag.x)?.querySelector('.card-list');
  if (list && touchDrag.y >= list.getBoundingClientRect().top - EDGE && touchDrag.y <= list.getBoundingClientRect().bottom + EDGE) {
    const r = list.getBoundingClientRect();
    if (touchDrag.y < r.top + EDGE && list.scrollTop > 0) { list.scrollTop -= speed(touchDrag.y - r.top); moved = true; }
    else if (touchDrag.y > r.bottom - EDGE && list.scrollTop < list.scrollHeight - list.clientHeight) { list.scrollTop += speed(r.bottom - touchDrag.y); moved = true; }
  }
  if (moved) touchDragHighlight();
  touchDrag.raf = requestAnimationFrame(touchDragTick);
}

function touchDragStart() {
  const el = touchDrag.el;
  if (!el || !el.isConnected) return touchDragCleanup();
  const r = el.getBoundingClientRect();
  touchDrag.dx = touchDrag.x - r.left; touchDrag.dy = touchDrag.y - r.top;
  const ghost = el.cloneNode(true);
  ghost.classList.add('drag-ghost');
  ghost.style.width = r.width + 'px';
  document.body.appendChild(ghost);
  touchDrag.ghost = ghost;
  touchDrag.active = true;
  el.classList.add('dragging');
  document.getElementById('columns').classList.add('touch-dragging');
  navigator.vibrate?.(12);
  touchDragMoveGhost();
  touchDrag.raf = requestAnimationFrame(touchDragTick);
}

function touchDragMoveGhost() {
  touchDrag.ghost.style.transform = `translate(${touchDrag.x - touchDrag.dx}px, ${touchDrag.y - touchDrag.dy}px)`;
}

document.addEventListener('touchstart', e => {
  if (e.touches.length !== 1) { touchDragCleanup(); return; }
  const cardEl = e.target.closest('.card');
  if (!cardEl || !cardEl.closest('#columns')) return;
  const t = e.touches[0];
  Object.assign(touchDrag, { el: cardEl, cardId: cardEl.dataset.card, x: t.clientX, y: t.clientY, startX: t.clientX, startY: t.clientY });
  clearTimeout(touchDrag.timer);
  touchDrag.timer = setTimeout(touchDragStart, HOLD_MS);
}, { passive: true });

document.addEventListener('touchmove', e => {
  if (!touchDrag.el) return;
  const t = e.touches[0];
  touchDrag.x = t.clientX; touchDrag.y = t.clientY;
  if (!touchDrag.active) {
    // Moved before the hold finished: it is a scroll, not a drag.
    if (Math.hypot(t.clientX - touchDrag.startX, t.clientY - touchDrag.startY) > 8) touchDragCleanup();
    return;
  }
  e.preventDefault(); // keep the page still while a card is held
  touchDragMoveGhost();
  touchDragHighlight();
}, { passive: false });

document.addEventListener('touchend', e => {
  if (!touchDrag.el) return;
  if (!touchDrag.active) { touchDragCleanup(); return; } // a plain tap opens the card as before
  e.preventDefault(); // no click (and no card modal) after a drag
  const t = touchDropTarget();
  const cardId = touchDrag.cardId;
  touchDragCleanup();
  if (!t || t.self) return;
  const toCol = board().columns.find(c => String(c.id) === String(t.colEl.dataset.col));
  if (!toCol) return;
  const others = toCol.cards.filter(c => String(c.id) !== String(cardId));
  let index = others.length;
  if (t.cardEl) {
    const i = others.findIndex(c => String(c.id) === String(t.cardEl.dataset.card));
    if (i >= 0) index = t.before ? i : i + 1;
  }
  const fromCol = board().columns.find(c => c.cards.some(x => String(x.id) === String(cardId)));
  if (fromCol === toCol && toCol.cards.findIndex(c => String(c.id) === String(cardId)) === index) return; // same place
  moveCard(cardId, toCol.id, index);
}, { passive: false });

document.addEventListener('touchcancel', touchDragCleanup);
// Long press would otherwise open the browser's own menu on a card.
document.addEventListener('contextmenu', e => { if (touchDrag.el) e.preventDefault(); });

/* ============================================================
   Dropdowns on touch screens. A phone shows a <select> as a full-screen
   picker; here it opens as a list under the field instead. The real
   <select> stays in the page (hidden) and keeps the value, so code that
   reads .value or listens for "change" works as before.
   ============================================================ */
const SELECT_PROTO = HTMLSelectElement.prototype;
const nativeSelectProp = name => Object.getOwnPropertyDescriptor(SELECT_PROTO, name);
let ddOpen = null; // { menu, sel, btn }

function ddClose(focusBtn) {
  if (!ddOpen) return;
  const { menu, btn } = ddOpen;
  menu.remove();
  btn.setAttribute('aria-expanded', 'false');
  ddOpen = null;
  if (focusBtn) btn.focus({ preventScroll: true });
}

function ddPick(sel, value) {
  nativeSelectProp('value').set.call(sel, value);
  sel.dispatchEvent(new Event('input', { bubbles: true }));
  sel.dispatchEvent(new Event('change', { bubbles: true }));
  ddClose(true);
}

function ddOpenFor(sel, btn) {
  if (ddOpen?.sel === sel) { ddClose(); return; }
  ddClose();
  const menu = document.createElement('div');
  menu.className = 'dd-menu';
  menu.setAttribute('role', 'listbox');
  const many = sel.options.length > 10;
  menu.innerHTML = (many ? '<input class="dd-filter" type="search" placeholder="Filter…" autocomplete="off">' : '') + '<div class="dd-list"></div>';
  const list = menu.querySelector('.dd-list');
  const draw = (q = '') => {
    q = q.trim().toLowerCase();
    const row = o => (q && !o.text.toLowerCase().includes(q)) ? '' :
      `<button type="button" class="dd-opt${o.selected ? ' on' : ''}" role="option" aria-selected="${o.selected}" data-v="${esc(o.value)}" ${o.disabled ? 'disabled' : ''}>${esc(o.text)}</button>`;
    const html = [...sel.children].map(c => {
      if (c.tagName === 'OPTGROUP') { const inner = [...c.children].map(row).join(''); return inner ? `<div class="dd-group">${esc(c.label)}</div>${inner}` : ''; }
      return c.tagName === 'OPTION' ? row(c) : '';
    }).join('');
    list.innerHTML = html || '<div class="dd-none">No matches</div>';
  };
  draw();
  menu.addEventListener('click', e => {
    const opt = e.target.closest('.dd-opt');
    if (opt && !opt.disabled) ddPick(sel, opt.dataset.v);
  });
  menu.querySelector('.dd-filter')?.addEventListener('input', e => draw(e.target.value));
  document.body.appendChild(menu);

  // Under the field, or above it when there is no room below.
  const r = btn.getBoundingClientRect();
  const vh = window.visualViewport?.height || innerHeight;
  const below = vh - r.bottom - 8, above = r.top - 8;
  const up = below < Math.min(menu.scrollHeight, 240) && above > below;
  menu.style.left = Math.max(8, Math.min(r.left, innerWidth - Math.max(r.width, 180) - 8)) + 'px';
  menu.style.minWidth = r.width + 'px';
  menu.style.maxHeight = Math.min(320, up ? above : below) + 'px';
  if (up) menu.style.bottom = (innerHeight - r.top + 4) + 'px';
  else menu.style.top = (r.bottom + 4) + 'px';
  list.querySelector('.dd-opt.on')?.scrollIntoView({ block: 'nearest' });
  btn.setAttribute('aria-expanded', 'true');
  ddOpen = { menu, sel, btn };
}

function enhanceSelect(sel) {
  if (sel.dataset.dd || sel.multiple || sel.size > 1) return;
  sel.dataset.dd = '1';
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = sel.className + ' dd-btn';
  btn.setAttribute('aria-haspopup', 'listbox');
  btn.setAttribute('aria-expanded', 'false');
  const label = document.createElement('span');
  label.className = 'dd-label';
  btn.appendChild(label);
  const sync = () => {
    const o = sel.options[nativeSelectProp('selectedIndex').get.call(sel)];
    label.textContent = o ? o.text : '';
    btn.disabled = sel.disabled;
    btn.hidden = sel.hidden;
  };
  // Code that sets .value or .selectedIndex directly fires no event: update the label then too.
  for (const name of ['value', 'selectedIndex']) {
    const d = nativeSelectProp(name);
    Object.defineProperty(sel, name, { configurable: true, get() { return d.get.call(this); }, set(v) { d.set.call(this, v); sync(); } });
  }
  new MutationObserver(sync).observe(sel, { childList: true, subtree: true, attributes: true, characterData: true });
  sel.addEventListener('change', sync);
  sel.focus = () => btn.focus(); // code that focuses the select focuses the button
  btn.onclick = e => { e.stopPropagation(); ddOpenFor(sel, btn); };
  sel.classList.add('dd-native');
  sel.after(btn);
  sync();
}

if (!MOUSE_DRAG) {
  const scan = root => root.querySelectorAll?.('select').forEach(enhanceSelect);
  new MutationObserver(muts => muts.forEach(m => m.addedNodes.forEach(n => {
    if (n.nodeType !== 1) return;
    if (n.tagName === 'SELECT') enhanceSelect(n); else scan(n);
  }))).observe(document.body, { childList: true, subtree: true });
  scan(document);
  document.addEventListener('pointerdown', e => { if (ddOpen && !ddOpen.menu.contains(e.target) && !ddOpen.btn.contains(e.target)) ddClose(); }, true);
  document.addEventListener('scroll', e => { if (ddOpen && !ddOpen.menu.contains(e.target)) ddClose(); }, true);
  window.addEventListener('resize', () => { if (ddOpen && !ddOpen.menu.contains(document.activeElement)) ddClose(); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && ddOpen) { e.stopImmediatePropagation(); ddClose(true); } }, true);
}

/* ============================================================
   Dom refs
   ============================================================ */
const $ = sel => document.querySelector(sel);
const overlay = document.getElementById('overlay');

/* ============================================================
   Global events
   ============================================================ */
// Mobile: the sidebar is a top bar; search, settings and profile sit in a menu panel.
function setMobileMenu(open) {
  const sb = document.getElementById('sidebar');
  if (!sb) return;
  sb.classList.toggle('menu-open', open);
  document.getElementById('mobile-menu-btn')?.setAttribute('aria-expanded', String(open));
}

document.addEventListener('click', e => {
  const actionEl = e.target.closest('[data-action]');

  if (actionEl?.dataset.action === 'toggle-mobile-menu') {
    setMobileMenu(!document.getElementById('sidebar').classList.contains('menu-open'));
    return;
  }
  if (!e.target.closest('.sidebar-search, .theme-toggle')) setMobileMenu(false);

  // card click → modal
  const cardEl = e.target.closest('.card');
  if (cardEl && !actionEl) { openCardModal(cardEl.dataset.card); return; }

  // board item click
  const boardItem = e.target.closest('.board-item');
  if (boardItem) { state.activeId = boardItem.dataset.board; search = ''; $('#search').value = ''; render(); return; }

  if (!actionEl) { closeMenu(); return; }
  const action = actionEl.dataset.action;

  if (action === 'quick-add') quickAdd(actionEl.dataset.col);
  if (action === 'ai-settings') openAiSettings();
  if (action === 'add-column') addColumn();

  if (action === 'col-menu') {
    e.stopPropagation();
    const colId = actionEl.dataset.col;
    const r = actionEl.getBoundingClientRect();
    openMenu(r.left, r.bottom + 4, [
      { label: 'Rename', fn: () => inlineRename(document.querySelector(`.column[data-col="${colId}"] h3`), board().columns.find(c => String(c.id) === String(colId)).name, v => renameColumn(colId, v)) },
      { label: 'Move left', fn: () => moveColumn(colId, board().columns.findIndex(c => String(c.id) === String(colId)) - 1) },
      { label: 'Move right', fn: () => moveColumn(colId, board().columns.findIndex(c => String(c.id) === String(colId)) + 2) },
      { label: 'Delete column', warn: true, fn: () => showConfirm('Delete this column?', 'Its tasks will be removed too.', () => deleteColumn(colId)) },
    ]);
  }

  if (action === 'rename-col') {
    const colEl = e.target.closest('.column');
    const col = board().columns.find(c => String(c.id) === String(colEl.dataset.col));
    inlineRename(actionEl, col.name, v => renameColumn(col.id, v));
  }

  if (action === 'delete-board') showConfirm('Delete this board?', 'This action cannot be undone.', deleteBoard);

  // sidebar actions
  if (action === 'generate-api-key') generateApiKey();
  if (action === 'revoke-api-key') showConfirm('Revoke API key?', 'Applications using this key will stop working.', revokeApiKey);
  if (action === 'copy-api-key') copyApiKey();
  if (action === 'toggle-theme') applyTheme(currentTheme() === 'dark' ? 'light' : 'dark');
  if (action === 'logout') {
    (async () => {
      try { await api('/api/auth/logout', { method: 'POST' }); } catch {}
      clearAuth();
      location.reload();
    })();
  }
});

overlay.addEventListener('mousedown', e => { if (e.target === overlay) closeOverlay(); });
document.addEventListener('mousedown', e => { if (menuEl && !menuEl.contains(e.target)) closeMenu(); });

$('#new-board').addEventListener('click', () => showPrompt('New board', 'Board name…', '', addBoard));
$('#empty-create').addEventListener('click', () => showPrompt('New board', 'Board name…', '', addBoard));

$('#search').addEventListener('input', e => { search = e.target.value; renderColumns(board()); });

document.addEventListener('keydown', e => {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || '');
  if (e.key === 'Escape') { closeOverlay(); closeMenu(); setMobileMenu(false); return; }
  if (typing) return;
  if (e.key === '/') { e.preventDefault(); $('#search').focus(); }
  if (e.key.toLowerCase() === 'n' && board()) {
    e.preventDefault();
    const col = board().columns[0];
    if (col) quickAdd(col.id);
  }
});

/* ---------- boot ---------- */
init();


/* ============================================================
   AI Agent & GitHub integration
   ============================================================ */
let aiPanelTaskId = null;

function fmtTime(t) {
  return t ? new Date(t).toLocaleString([], { hour: '2-digit', minute: '2-digit', day: '2-digit', month: 'short' }) : '';
}

let ghRepoCache = null;   // repos of every connected GitHub account (per page load)
const ghBranchCache = {}; // "owner/name" -> {default_branch, branches}

async function loadGithubRepos() {
  if (ghRepoCache) return ghRepoCache;
  const gh = await api('/api/github/account');
  if (!gh.connected) {
    // No account: fall back to repos saved earlier with their own token
    const { repos } = await api('/api/github/repos');
    return { connected: false, accounts: [], repos: repos.map(r => ({ full_name: r.full_name, default_branch: r.default_branch, can_push: true })) };
  }
  // One list per account; a repo reachable from several accounts is listed once,
  // under the first account that can push to it.
  const lists = await Promise.all(gh.accounts.map(async acc => {
    const repos = [];
    for (let page = 1; page <= 10; page++) {
      try {
        const res = await api(`/api/github/available-repos?account=${acc.id}&page=${page}`);
        repos.push(...res.repos);
        if (!res.has_more) break;
      } catch (e) { showToast(`@${acc.login}: ${e.message}`); break; }
    }
    return repos;
  }));
  const byName = new Map();
  for (const r of lists.flat()) {
    const seen = byName.get(r.full_name);
    if (!seen || (!seen.can_push && r.can_push)) byName.set(r.full_name, r);
  }
  ghRepoCache = { connected: true, accounts: gh.accounts, repos: [...byName.values()] };
  return ghRepoCache;
}

function repoAccountOf(full) {
  const r = ghRepoCache && ghRepoCache.repos.find(x => x.full_name === full);
  return r ? r.account_id : null;
}

// Fields to PATCH on a task for the repo picked in the card's select.
function repoFields(repoVal) {
  const f = { github_repo: repoVal || null };
  const acc = repoVal && repoAccountOf(repoVal);
  if (acc) f.github_account_id = acc;
  return f;
}

async function loadBranches(full) {
  if (!ghBranchCache[full]) {
    const acc = repoAccountOf(full);
    ghBranchCache[full] = await api(`/api/github/branches?repo=${encodeURIComponent(full)}${acc ? '&account=' + acc : ''}`);
  }
  return ghBranchCache[full];
}

function repoOptionsHtml(accounts, repos, current) {
  const opt = n => `<option value="${esc(n)}" ${n === current ? 'selected' : ''}>${esc(n)}</option>`;
  const names = repos.map(r => r.full_name);
  const extra = current && !names.includes(current) ? opt(current) : '';
  if (accounts.length < 2) return '<option value="">Pick a repository</option>' + extra + names.map(opt).join('');
  return '<option value="">Pick a repository</option>' + extra + accounts.map(a => {
    const own = repos.filter(r => r.account_id === a.id).map(r => r.full_name);
    return own.length ? `<optgroup label="@${esc(a.login)}">${own.map(opt).join('')}</optgroup>` : '';
  }).join('');
}

async function fillBranchSelect(sel, full, current) {
  if (!full) {
    sel.innerHTML = '<option value="">Pick a repository first</option>';
    sel.disabled = true;
    return;
  }
  sel.disabled = true;
  sel.innerHTML = '<option value="">Loading branches…</option>';
  try {
    const { branches, default_branch } = await loadBranches(full);
    const pick = current && branches.includes(current) ? current : default_branch;
    sel.innerHTML = branches.map(b =>
      `<option value="${esc(b)}" ${b === pick ? 'selected' : ''}>${esc(b)}${b === default_branch ? ' (default)' : ''}</option>`
    ).join('');
    sel.disabled = false;
  } catch (e) {
    sel.innerHTML = `<option value="${esc(current || '')}">${esc(current || 'default branch')}</option>`;
    sel.disabled = false;
  }
}

// Workers (Fleet servers + standalone workers) and models, cached briefly.
let inventoryCache = null;
async function loadInventory(force) {
  if (!force && inventoryCache && Date.now() - inventoryCache.at < 15000) return inventoryCache.data;
  const data = await api('/api/agent/inventory');
  inventoryCache = { at: Date.now(), data };
  return data;
}

function workerRowHtml(n, selected) {
  const state = !n.online ? 'offline' : (n.working ? 'running' : 'idle');
  const detail = [n.os && n.arch ? `${n.os}/${n.arch}` : '', n.cpus ? `${n.cpus} CPU` : ''].filter(Boolean).join(' · ');
  return `<button type="button" class="worker-opt ${selected ? 'active' : ''}" data-node="${esc(n.name)}" aria-pressed="${selected}">
      <span class="worker-dot ${n.online ? 'on' : ''}"></span>
      <span class="worker-name">${esc(n.name)}</span>
      ${detail ? `<span class="worker-meta">${esc(detail)}</span>` : ''}
      <span class="worker-badges">
        <span class="wbadge ${n.online ? 'ok' : ''}">${n.online ? 'Online' : 'Offline'}</span>
        ${n.online ? `<span class="wbadge ${state === 'running' ? 'busy' : ''}">${state === 'running' ? `Running${n.task_key ? ' ' + esc(n.task_key) : ''}` : 'Idle'}</span>` : ''}
      </span>
    </button>`;
}

function modelOptionsHtml(models, current) {
  const opt = m => `<option value="${esc(m.id)}" ${m.id === current ? 'selected' : ''}>${esc(m.label && m.label !== m.id ? m.label : m.id.split('/').slice(1).join('/') || m.id)}</option>`;
  const groups = new Map();
  for (const m of models) {
    const g = m.id.includes('/') ? m.id.split('/')[0] : 'other';
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(m);
  }
  const extra = current && !models.some(m => m.id === current) ? `<option value="${esc(current)}" selected>${esc(current)} (not available now)</option>` : '';
  return `<option value="" ${current ? '' : 'selected'}>Default (your AI keys, in order)</option>${extra}` +
    [...groups].map(([g, list]) => `<optgroup label="${esc(g)}">${list.map(opt).join('')}</optgroup>`).join('');
}

// Fills the card's AI tab. Returns false when the account has no worker yet.
async function setupAiPanel(p, card) {
  aiPanelTaskId = String(card.id);
  if (!(SERVER_MODE && getToken())) return;
  loadAiRuns(card.id);

  // Worker + model
  const picker = p.querySelector('#cm-workers');
  const modelSel = p.querySelector('#cm-model');
  let inv = { nodes: [], models: [] };
  try { inv = await loadInventory(); } catch (e) { picker.innerHTML = `<div class="field-hint">${esc(e.message)}</div>`; }
  inv = { ...inv, nodes: (inv && inv.nodes) || [], models: (inv && inv.models) || [] };
  const aiTab = p.querySelector('.card-tab[data-tab="ai"]');
  if (!inv.nodes.length) {
    aiTab.disabled = true;
    aiTab.title = 'Connect a worker first (GitHub & AI → Fleet)';
    if (cardTab === 'ai') p.querySelector('.card-tab[data-tab="details"]').click();
  }
  let node = card.ai_node || '';
  const drawWorkers = () => {
    picker.innerHTML = `<button type="button" class="worker-opt ${node ? '' : 'active'}" data-node="" aria-pressed="${!node}">
        <span class="worker-dot ${inv.nodes.some(n => n.online) ? 'on' : ''}"></span>
        <span class="worker-name">Any idle worker</span>
        <span class="worker-meta">the first free one takes it</span>
      </button>` +
      inv.nodes.map(n => workerRowHtml(n, n.name === node)).join('') +
      (node && !inv.nodes.some(n => n.name === node) ? workerRowHtml({ name: node, online: false }, true) : '');
    picker.querySelectorAll('.worker-opt').forEach(b => { b.onclick = () => { node = b.dataset.node; drawWorkers(); tree.redrawFolders(); }; });
  };
  const tree = setupSources(p, card, () => node, () => inv.nodes);
  drawWorkers();
  picker.getNode = () => node;
  modelSel.innerHTML = modelOptionsHtml(inv.models, card.ai_model || '');
}

// The card's code sources as a small tree: one node per repository or folder,
// its settings underneath. Rows can be added and removed; nothing is saved
// until Save, Build, Plan or Preview.
function setupSources(p, card, getNode, getNodes) {
  const box = p.querySelector('#cm-sources');
  let list = (card.sources || []).map(x => ({ ...x }));
  if (!list.length) {
    if (card.local_path) list = [{ kind: 'FOLDER', local_path: card.local_path }];
    else if (card.github_repo) list = [{ kind: 'GITHUB', github_repo: card.github_repo, base_branch: card.github_base_branch, target_branch: card.github_target_branch, branch: card.github_branch }];
  }
  let gh = null; // GitHub accounts and repositories, loaded once
  const ghLoad = loadGithubRepos().then(r => (gh = r)).catch(() => (gh = { connected: false, accounts: [], repos: [] }));
  const rows = [];

  const folderRoot = () => {
    const n = getNodes().find(x => x.name === getNode());
    return ((n && n.folders_root) || '/srv/fleet').replace(/\/+$/, '');
  };
  const label = s => s.kind === 'GITHUB'
    ? (s.github_repo || 'New repository')
    : (s.local_path ? (/^[\/~]/.test(s.local_path) ? s.local_path : folderRoot() + '/' + s.local_path) : 'New folder');

  const headHtml = s => {
    const badges = [];
    if (s.pr_url) badges.push(`<a class="src-badge" href="${esc(s.pr_url)}" target="_blank" rel="noopener" title="Pull request">${ico('pr', 12)} #${esc(s.pr_number || '')}</a>`);
    else if (s.kind === 'GITHUB' && s.branch && s.id) badges.push(`<span class="src-badge" title="Work branch">${ico('branch', 12)} ${esc(s.branch)}</span>`);
    if (s.kind === 'FOLDER' && s.committed_at) badges.push(`<span class="src-badge" title="Last AI commit">${ico('check', 12)} Committed</span>`);
    if (s.preview_status === 'LIVE' && s.preview_url) badges.push(`<a class="src-badge live" href="${esc(s.preview_url)}" target="_blank" rel="noopener" title="Preview">${ico('link', 12)} Preview</a>`);
    return `<span class="src-chev">${ico('chev', 12)}</span>
      <span class="src-ico">${ico(s.kind === 'GITHUB' ? 'gh' : 'folder', 14)}</span>
      <span class="src-name">${esc(label(s))}</span>
      <span class="src-kind">${s.kind === 'GITHUB' ? (s.base_branch ? esc(s.base_branch) + (s.target_branch && s.target_branch !== s.base_branch ? ' → ' + esc(s.target_branch) : '') : 'GitHub') : 'Folder'}</span>
      <span class="src-badges">${badges.join('')}</span>`;
  };

  const add = (s, open) => {
    const el = document.createElement('div');
    el.className = 'src-node' + (open ? ' open' : '');
    el.innerHTML = `
      <div class="src-head">
        <button type="button" class="src-toggle" aria-expanded="${open}">${headHtml(s)}</button>
        <button type="button" class="tool src-remove" title="Remove from this card" aria-label="Remove">${ico('x', 14)}</button>
      </div>
      <div class="src-body">${s.kind === 'GITHUB' ? `
        <div class="field-row">
          <div><label class="field-label">Account</label><select class="auth-input" data-f="account"><option value="">Loading…</option></select></div>
          <div><label class="field-label">Repository</label><select class="auth-input" data-f="repo"><option value="${esc(s.github_repo || '')}">${esc(s.github_repo || 'Loading repositories…')}</option></select></div>
        </div>
        <div class="field-row three">
          <div><label class="field-label">Source branch</label><select class="auth-input" data-f="base" disabled><option value="${esc(s.base_branch || '')}">${esc(s.base_branch || 'Pick a repository first')}</option></select></div>
          <div><label class="field-label">Branch name <span class="optional">optional</span></label><input class="auth-input" data-f="branch" value="${esc(s.branch || '')}" placeholder="ai/${esc(card.task_key || 'KAN-1')}-…" spellcheck="false"></div>
          <div><label class="field-label">Target branch</label><select class="auth-input" data-f="target" disabled><option value="${esc(s.target_branch || '')}">${esc(s.target_branch || 'Same as source')}</option></select></div>
        </div>` : `
        <label class="field-label">Folder</label>
        <div class="path-input"><span class="path-prefix" data-f="prefix"></span><input data-f="path" value="${esc(s.local_path || '')}" placeholder="profile" spellcheck="false" autocomplete="off"></div>
        <div class="field-hint" data-f="hint"></div>`}
      </div>`;
    box.appendChild(el);
    const row = { s, el };
    rows.push(row);
    const head = el.querySelector('.src-toggle');
    const redrawHead = () => { head.innerHTML = headHtml(row.s); };
    head.onclick = () => { const o = el.classList.toggle('open'); head.setAttribute('aria-expanded', String(o)); };
    el.querySelector('.src-remove').onclick = () => {
      rows.splice(rows.indexOf(row), 1);
      el.remove();
      drawEmpty();
    };
    if (s.kind === 'FOLDER') {
      const pathIn = el.querySelector('[data-f="path"]');
      row.redrawFolder = () => {
        const root = folderRoot(), node = getNode(), v = pathIn.value.trim();
        const asGiven = v.startsWith('/') || v.startsWith('~');
        const prefix = el.querySelector('[data-f="prefix"]');
        prefix.textContent = root + '/';
        prefix.hidden = asGiven;
        el.querySelector('[data-f="hint"]').textContent = !node ? 'Pick the worker that keeps this folder.'
          : asGiven ? `Used as given on ${node}; the fleet user must be able to write there.`
          : `A name like profile or profile/web goes in ${root} on ${node}. Created if missing; the AI commits its changes there.`;
        row.s.local_path = v;
        redrawHead();
      };
      pathIn.oninput = row.redrawFolder;
      row.redrawFolder();
      row.value = () => ({ id: row.s.id, kind: 'FOLDER', local_path: pathIn.value.trim() });
      return row;
    }
    // GitHub: account -> repository -> branches
    const accSel = el.querySelector('[data-f="account"]'), repoSel = el.querySelector('[data-f="repo"]');
    const baseSel = el.querySelector('[data-f="base"]'), targetSel = el.querySelector('[data-f="target"]');
    const branchIn = el.querySelector('[data-f="branch"]');
    row.value = () => {
      const v = { id: row.s.id, kind: 'GITHUB', github_repo: repoSel.value || null, base_branch: baseSel.value || null, target_branch: targetSel.value || null };
      const acc = repoSel.value && repoAccountOf(repoSel.value);
      if (acc) v.github_account_id = acc;
      const wb = branchIn.value.trim();
      if (wb !== (row.s.id ? (row.s.branch || '') : '')) v.branch = wb || null;
      return v;
    };
    ghLoad.then(() => {
      const { connected, accounts, repos } = gh;
      if (!repos.length) {
        accSel.innerHTML = '<option value="">No GitHub account</option>';
        accSel.disabled = true;
        repoSel.innerHTML = `<option value="${esc(s.github_repo || '')}">${esc(s.github_repo || (connected ? 'No repositories in your GitHub accounts' : 'Connect GitHub first (Settings)'))}</option>`;
        return;
      }
      const accOf = full => (repos.find(r => r.full_name === full) || {}).account_id;
      const accList = connected ? accounts : [{ id: '', login: 'Saved repositories' }];
      accSel.innerHTML = accList.map(a => `<option value="${esc(a.id)}">${connected ? '@' : ''}${esc(a.login)}</option>`).join('');
      if (s.github_repo && accOf(s.github_repo) != null) accSel.value = String(accOf(s.github_repo));
      else if (s.github_account_id) accSel.value = String(s.github_account_id);
      const taken = () => new Set(rows.filter(r => r !== row && r.s.kind === 'GITHUB').map(r => r.s.github_repo).filter(Boolean));
      const fillRepos = () => {
        const mine = connected ? repos.filter(r => String(r.account_id) === accSel.value) : repos;
        const cur = repoSel.value || s.github_repo || '';
        const used = taken();
        repoSel.innerHTML = '<option value="">Pick a repository</option>' +
          mine.map(r => `<option value="${esc(r.full_name)}" ${r.full_name === cur ? 'selected' : ''} ${used.has(r.full_name) ? 'disabled' : ''}>${esc(r.full_name.split('/')[1] || r.full_name)}${used.has(r.full_name) ? ' (added)' : ''}</option>`).join('');
      };
      const fillBranches = async () => {
        await fillBranchSelect(baseSel, repoSel.value, row.s.base_branch);
        targetSel.innerHTML = baseSel.innerHTML.replace(/ selected/g, '');
        targetSel.insertAdjacentHTML('afterbegin', '<option value="">Same as source</option>');
        targetSel.value = row.s.target_branch && [...targetSel.options].some(o => o.value === row.s.target_branch) ? row.s.target_branch : '';
        targetSel.disabled = baseSel.disabled;
        row.s.base_branch = baseSel.value;
        redrawHead();
      };
      accSel.onchange = () => { fillRepos(); fillBranches(); };
      repoSel.onchange = () => { row.s.github_repo = repoSel.value; row.s.base_branch = ''; redrawHead(); fillBranches(); };
      baseSel.onchange = () => { row.s.base_branch = baseSel.value; redrawHead(); };
      targetSel.onchange = () => { row.s.target_branch = targetSel.value; redrawHead(); };
      fillRepos();
      fillBranches();
    });
    return row;
  };

  const drawEmpty = () => {
    let empty = box.querySelector('.src-empty');
    if (rows.length) { if (empty) empty.remove(); return; }
    if (!empty) box.insertAdjacentHTML('beforeend', '<div class="src-empty">No repository or folder yet. Add one for the AI to work in.</div>');
  };
  list.forEach(s => add(s, list.length === 1));
  drawEmpty();
  const addNew = kind => {
    const row = add({ kind }, true);
    drawEmpty();
    row.el.querySelector('select, input').focus();
  };
  p.querySelector('#src-add-github').onclick = () => addNew('GITHUB');
  p.querySelector('#src-add-folder').onclick = () => addNew('FOLDER');

  const api_ = {
    redrawFolders: () => rows.forEach(r => r.redrawFolder && r.redrawFolder()),
    values: () => rows.map(r => r.value()),
  };
  box.sources = api_;
  return api_;
}

function sourcePreviewsHtml(sources) {
  const live = sources.filter(s => s.preview_status);
  if (!live.length) return '';
  return `<div class="side-box">${live.map(s => `<div class="side-row start">
      ${ico(s.kind === 'GITHUB' ? 'gh' : 'folder')} <span class="src-res-name">${esc(s.github_repo || s.local_path)}</span>
      ${s.preview_status === 'LIVE' && s.preview_url
        ? `<a class="text-link" href="${esc(s.preview_url)}" target="_blank" rel="noopener">${esc(s.preview_url)}</a>`
        : `<span class="ai-status-badge preview-${esc(s.preview_status)}">${esc(PREVIEW_LABEL[s.preview_status] || s.preview_status)}</span>`}
    </div>`).join('')}</div>`;
}

function sourceResultsHtml(sources) {
  const done = sources.filter(s => s.pr_url || s.committed_at || (s.kind === 'GITHUB' && s.branch));
  if (!done.length) return '';
  return `<div class="side-box">${done.map(s => `<div class="side-row start">
      ${ico(s.kind === 'GITHUB' ? 'gh' : 'folder')} <span class="src-res-name">${esc(s.github_repo || s.local_path)}</span>
      ${s.pr_url ? `<a class="text-link" href="${esc(s.pr_url)}" target="_blank" rel="noopener">Pull Request #${esc(s.pr_number || '')}</a>`
        : s.committed_at ? `<span>Committed in the folder</span>` : `<code>${esc(s.branch)}</code>`}
    </div>`).join('')}</div>`;
}

// The AI tab's choices as task fields to PATCH (worker, model, code sources).
function aiFieldsOf(p, card) {
  const picker = p.querySelector('#cm-workers');
  const box = p.querySelector('#cm-sources');
  const f = {
    ai_node: picker.getNode ? picker.getNode() : (card.ai_node || ''),
    ai_model: p.querySelector('#cm-model').value,
  };
  if (box && box.sources) f.sources = box.sources.values();
  return f;
}

function planLinksHtml(card) {
  const row = t => `<div class="plan-link ${t.done ? 'is-done' : ''}">
      <a class="text-link" href="#" data-open-task="${t.id}">${esc(t.task_key)}</a>
      <span class="plan-link-title">${esc(t.title)}</span>
      <span class="ai-status-badge ai-${esc(t.done ? 'DONE_OK' : (t.ai_status || 'IDLE'))}">${esc(t.done ? 'Done' : aiLabel(t.ai_status || 'IDLE'))}</span>
    </div>`;
  const deps = card.depends_on || [];
  const kids = card.plan_children || [];
  if (!deps.length && !kids.length) return '';
  return `<div>
      ${deps.length ? `<label class="jira-section-title">Starts after</label><div class="side-box">${deps.map(row).join('')}</div>` : ''}
      ${kids.length ? `<label class="jira-section-title">Plan (${kids.filter(k => k.done).length}/${kids.length} done)</label><div class="side-box">${kids.map(row).join('')}</div>` : ''}
    </div>`;
}

async function loadAiRuns(taskId) {
  const el = document.getElementById('cm-ai-runs');
  if (!el) return;
  try {
    const { runs } = await api(`/api/tasks/${taskId}/ai-runs`);
    if (!runs.length) { el.innerHTML = ''; return; }
    const r = runs[0];
    el.innerHTML = `
      <label class="jira-section-title">AI Run #${r.id}</label>
      <div class="ai-run-meta">
        <span class="ai-status-badge ai-${esc(r.status)}">${esc(aiLabel(r.status))}</span>
        ${r.worker_id ? `<span>worker ${esc(r.worker_id)}</span>` : ''}
        ${r.model && r.model !== 'pending' ? `<span>${esc(r.model)}</span>` : ''}
        ${r.attempt > 1 ? `<span>attempt ${r.attempt}</span>` : ''}
      </div>
      ${r.pr_url ? `<a class="text-link small-text" href="${esc(r.pr_url)}" target="_blank" rel="noopener">PR #${esc(r.pr_number || '')}</a>` : ''}
      ${r.deploy_url ? `<a class="text-link small-text" href="${esc(r.deploy_url)}" target="_blank" rel="noopener">${esc(r.deploy_url)}</a>` : ''}
      ${r.kind === 'plan' && r.status === 'PLANNED' ? `<div class="field-hint">The planned cards are listed under Plan.</div>` : ''}
      ${r.status === 'WAITING_USER' && r.question ? `
        <div class="ai-question">
          <div class="ai-question-label">The AI asks</div>
          <div class="ai-question-body">${esc(r.question)}</div>
          <div class="field-hint">Reply in a comment. The AI continues from the same branch.</div>
        </div>` : ''}
      ${r.status === 'QUEUED' && r.not_before && new Date(r.not_before) > new Date() ? `
        <div class="field-hint">All models are rate-limited. Retrying around ${esc(new Date(r.not_before).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'}))}.</div>` : ''}
      ${r.error_message ? `<div class="ai-run-error">${esc(r.error_message)}</div>` : ''}
      <pre class="ai-log" id="cm-ai-log">${(r.logs || []).map(l => esc(l.message)).join('\n')}</pre>
      ${runs.length > 1 ? `<div class="field-hint">History: ${runs.slice(1).map(x => `#${x.id} ${esc(x.status)}`).join(' · ')}</div>` : ''}`;
    const log = document.getElementById('cm-ai-log');
    if (log) { log.dataset.runId = r.id; log.scrollTop = log.scrollHeight; }
  } catch {}
}

function appendAgentLog(payload) {
  if (!payload || String(payload.task_id) !== aiPanelTaskId) return;
  const log = document.getElementById('cm-ai-log');
  if (!log || String(log.dataset.runId) !== String(payload.run_id)) { loadAiRuns(payload.task_id); return; }
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent += (log.textContent ? '\n' : '') + (payload.lines || []).join('\n');
  if (atBottom) log.scrollTop = log.scrollHeight;
}

function refreshAiPanel(payload) {
  if (!payload || String(payload.task_id) !== aiPanelTaskId) return;
  const badge = document.getElementById('cm-ai-status');
  if (badge) { badge.className = `ai-status-badge ai-${payload.ai_status} tab-badge`; badge.textContent = aiLabel(payload.ai_status); }
  loadAiRuns(payload.task_id);
}

async function loadWorkerTokens(p) {
  const list = p.querySelector('#wt-list');
  try {
    const { tokens } = await api('/api/agent/worker-tokens');
    list.innerHTML = tokens.map(t => `
      <div class="ai-list-row">
        <div><strong>${esc(t.name)}</strong> <code class="ai-sub">${esc(t.token_prefix)}…</code>
          <div class="ai-sub">${t.last_used_at ? 'used ' + esc(fmtTime(t.last_used_at)) : 'never used'}</div>
        </div>
        <button class="ghost small" data-wt-revoke="${t.id}">Revoke</button>
      </div>`).join('');
  } catch (e) { list.innerHTML = `<p class="settings-p">${esc(e.message)}</p>`; return; }
  list.querySelectorAll('[data-wt-revoke]').forEach(btn => btn.onclick = async () => {
    if (!confirm('Revoke this token? Workers using it stop right away.')) return;
    try { await api(`/api/agent/worker-tokens/${btn.dataset.wtRevoke}`, { method: 'DELETE' }); loadWorkerTokens(p); }
    catch (e) { showToast(e.message); }
  });
  p.querySelector('#wt-create').onclick = async () => {
    const name = p.querySelector('#wt-name').value.trim() || 'worker';
    try {
      const t = await api('/api/agent/worker-tokens', { method: 'POST', body: JSON.stringify({ name }) });
      const box = p.querySelector('#wt-new');
      box.hidden = false;
      box.innerHTML = `<p class="settings-p">Copy it now. It won't be shown again:</p><code class="token-reveal">${esc(t.token)}</code>`;
      p.querySelector('#wt-name').value = '';
      loadWorkerTokens(p);
    } catch (e) { showToast(e.message); }
  };
}

async function openAiSettings() {
  if (!(SERVER_MODE && getToken())) { showToast('Only available in server mode'); return; }
  aiPanelTaskId = null;
  const b = board();
  let workers = [], gh = { configured: false, connected: false }, fleet = { configured: false };
  try {
    let inv;
    [inv, gh, fleet] = await Promise.all([loadInventory(true), api('/api/github/account'), api('/api/fleet')]);
    workers = inv.nodes;
  } catch (e) { showToast(e.message); return; }
  const online = workers.filter(w => w.online).length;

  const p = openOverlay(`
    <div class="jira-modal-header">
      <span class="modal-title">Settings</span>
      <button class="icon-btn" data-x="close" title="Close">✕</button>
    </div>
    <div class="ai-settings">
      <section>
        <h4 class="settings-h">GitHub accounts ${tip('Repositories from every account can be picked on a card. The AI uses the account that owns the repository.')}${gh.connected ? ` <span class="settings-h-sub">${gh.accounts.length} connected</span>` : ''}</h4>
        ${gh.connected ? `
          <div class="ai-list">${gh.accounts.map(a => `
            <div class="gh-account">
              ${a.avatar_url ? `<img class="gh-avatar" src="${esc(a.avatar_url)}" alt="">` : ''}
              <div class="gh-account-info"><strong>@${esc(a.login)}</strong></div>
              <button class="ghost small" data-gh-disconnect="${a.id}" data-login="${esc(a.login)}">Disconnect</button>
            </div>`).join('')}
          </div>
          ${gh.configured ? `<div class="inline-form"><button class="ghost small" id="gh-connect">${ico('plus')} Add GitHub account</button>
          ${tip("GitHub shows an account picker. If the other account isn't listed, sign in to it on github.com first (profile menu, Add account).")}</div>` : ''}`
        : gh.configured
          ? `<p class="settings-p">Connect an account so your repositories and branches can be picked on cards. You can add more accounts later.</p>
             <button class="gh-login" id="gh-connect">Login with GitHub</button>`
          : `<p class="settings-p">GitHub sign-in is not set up. Set <code>GITHUB_CLIENT_ID</code> and <code>GITHUB_CLIENT_SECRET</code> in <code>.env</code>, then restart the server.</p>`}
      </section>

      ${fleet.configured ? `
      <section>
        <h4 class="settings-h">Fleet ${tip("Fleet runs the AI on your own servers with your own AI keys. Your account has its own space there; nobody else's servers or keys are used.")}${fleet.connected ? ` <span class="settings-h-sub">connected${fleet.last_used_at ? ' · last active ' + esc(fmtTime(fleet.last_used_at)) : ''}</span>` : ''}</h4>
        <div class="inline-form">
          <button class="ghost small" id="fleet-open" data-url="${esc(fleet.url)}/login">${fleet.connected ? 'Open Fleet' : 'Connect to Fleet'}</button>
          ${fleet.connected ? '<button class="ghost small" id="fleet-disconnect">Disconnect</button>' : ''}
        </div>
      </section>` : ''}

      <section>
        <h4 class="settings-h">Columns that start the AI ${tip('Cards moved into a checked column are picked up by the AI. When it is done, the card moves to the column you pick.')}${b ? ` <span class="settings-h-sub">${esc(b.name)}</span>` : ''}</h4>
        <div class="ai-list">
          ${(b ? b.columns : []).map(c => `
            <div class="ai-list-row">
              <label class="check-row">
                <input type="checkbox" data-col-trigger="${c.id}" ${c.ai_trigger ? 'checked' : ''}> ${esc(c.name)}
              </label>
              <select class="auth-input select-sm" data-col-done="${c.id}" ${c.ai_trigger ? '' : 'hidden'}>
                <option value="">When done: stay here</option>
                ${b.columns.filter(o => o.id !== c.id).map(o => `<option value="${o.id}" ${String(o.id) === String(c.ai_done_column_id) ? 'selected' : ''}>Move to ${esc(o.name)}</option>`).join('')}
              </select>
            </div>`).join('')}
        </div>
      </section>

      <section>
        <h4 class="settings-h">Worker <span class="settings-h-sub">${online} online</span></h4>
        ${workers.length ? `<div class="worker-picker static">${workers.map(w => workerRowHtml(w, false)).join('')}</div>`
          : fleet.connected
            ? `<p class="settings-p">Fleet is connected but has not reported a server yet. Add a server and an AI key on <a href="${esc(fleet.url)}/app" target="_blank" rel="noopener">your Fleet page</a>; it shows up here within a minute.</p>`
            : `<p class="settings-p">No workers yet. ${fleet.configured ? 'Connect to Fleet above, or run' : 'Run'} <code>python worker/worker.py --config worker.toml</code> on a server of your own (see worker/README.md).</p>`}
      </section>

      <section>
        <h4 class="settings-h">Worker tokens ${tip('For workers and Fleet. A token can only claim and report AI runs; it cannot change boards.')}</h4>
        <div class="ai-list" id="wt-list"></div>
        <div class="inline-form">
          <input class="auth-input grow" id="wt-name" placeholder="Name, e.g. fleet-control">
          <button class="ghost small" id="wt-create">Create token</button>
        </div>
        <div id="wt-new" hidden></div>
      </section>

      <section>
        <h4 class="settings-h">API key ${tip('For the MCP server and scripts that use your boards. Keep it secret; revoke it if it leaks.')}</h4>
        <div class="api-key-display">
          <code id="api-key-value">—</code>
          <button class="icon-btn" data-action="copy-api-key" title="Copy" aria-label="Copy API key">${ico('copy')}</button>
        </div>
        <div class="inline-form">
          <button class="ghost small" data-action="generate-api-key">Generate</button>
          <button class="ghost small danger-text" data-action="revoke-api-key">Revoke</button>
        </div>
      </section>
    </div>`, 'jira-modal settings-modal');
  renderApiKey();
  loadWorkerTokens(p);

  p.querySelector('[data-x="close"]').onclick = closeOverlay;
  const fleetOpen = p.querySelector('#fleet-open');
  if (fleetOpen) fleetOpen.onclick = () => window.open(fleetOpen.dataset.url, '_blank', 'noopener');
  const fleetOff = p.querySelector('#fleet-disconnect');
  if (fleetOff) fleetOff.onclick = async () => {
    if (!confirm('Disconnect Fleet? It stops working on your cards until you connect again.')) return;
    try { await api('/api/fleet', { method: 'DELETE' }); showToast('Fleet disconnected'); openAiSettings(); }
    catch (e) { showToast(e.message); }
  };
  const ghConnect = p.querySelector('#gh-connect');
  if (ghConnect) ghConnect.onclick = async () => {
    try {
      const { url } = await api('/api/github/oauth-start', { method: 'POST' });
      location.href = url;
    } catch (e) { showToast(e.message); }
  };
  p.querySelectorAll('[data-gh-disconnect]').forEach(btn => btn.onclick = async () => {
    if (!confirm(`Disconnect @${btn.dataset.login}? The AI can't work on its repositories until it's connected again.`)) return;
    try {
      const { message } = await api(`/api/github/accounts/${btn.dataset.ghDisconnect}`, { method: 'DELETE' });
      ghRepoCache = null;
      showToast(message);
      openAiSettings();
    } catch (e) { showToast(e.message); }
  });
  p.querySelectorAll('[data-col-trigger]').forEach(cb => cb.onchange = async () => {
    try {
      await api(`/api/columns/${cb.dataset.colTrigger}`, { method: 'PATCH', body: JSON.stringify({ ai_trigger: cb.checked }) });
      await refreshState(); openAiSettings();
    } catch (e) { showToast(e.message); }
  });
  p.querySelectorAll('[data-col-done]').forEach(sel => sel.onchange = async () => {
    try {
      await api(`/api/columns/${sel.dataset.colDone}`, { method: 'PATCH', body: JSON.stringify({ ai_done_column_id: sel.value ? Number(sel.value) : null }) });
      await refreshState();
    } catch (e) { showToast(e.message); }
  });
}
