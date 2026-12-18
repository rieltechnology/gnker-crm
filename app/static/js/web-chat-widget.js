/* GNKER website live-chat widget (self-built, replaces tawk.to).
 *
 * Embed on gnker.com with one line:
 *   <script src="https://crm.gnker.com/static/js/web-chat-widget.js" defer></script>
 *
 * The API base is derived from this script's own origin, so the same
 * file works on staging. No third-party libraries. Visitor token is
 * kept in localStorage so the thread resumes across pages/visits.
 * Polling (not WebSocket): every 4s while the panel is open, every
 * 20s while closed (for the unread dot).
 */
(function () {
  'use strict';
  if (window.__gnkerWebChat) return;
  window.__gnkerWebChat = true;

  var script = document.currentScript;
  var API = '';
  try {
    API = new URL(script.src).origin;
  } catch (e) {
    API = 'https://crm.gnker.com';
  }
  var TOKEN_KEY = 'gnker-webchat-token';
  var NAVY = '#0a2138';
  var RED = '#f0442e';

  var token = '';
  try { token = window.localStorage.getItem(TOKEN_KEY) || ''; } catch (e) {}
  var lastId = 0;
  var seenIds = {};
  var open = false;
  var unread = 0;
  var pollTimer = null;
  var started = false;

  /* ---------- styles ---------- */
  var css = [
    '#gnker-chat-btn{position:fixed;right:20px;bottom:20px;z-index:99990;',
    'width:56px;height:56px;border-radius:50%;border:none;cursor:pointer;',
    'background:' + NAVY + ';box-shadow:0 8px 24px rgba(10,33,56,.35);',
    'display:flex;align-items:center;justify-content:center;padding:0}',
    '#gnker-chat-btn svg{width:26px;height:26px;fill:#fff}',
    '#gnker-chat-dot{position:absolute;top:2px;right:2px;min-width:18px;',
    'height:18px;border-radius:9px;background:' + RED + ';color:#fff;',
    'font:700 11px/18px system-ui,sans-serif;text-align:center;',
    'padding:0 5px;display:none}',
    '#gnker-chat-panel{position:fixed;right:20px;bottom:88px;z-index:99991;',
    'width:360px;max-width:calc(100vw - 24px);height:520px;',
    'max-height:calc(100vh - 120px);background:#fff;border-radius:16px;',
    'box-shadow:0 18px 50px rgba(10,33,56,.35);display:none;',
    'flex-direction:column;overflow:hidden;',
    'font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:#10233a}',
    '#gnker-chat-panel.open{display:flex}',
    '.gc-head{background:' + NAVY + ';color:#fff;padding:14px 16px}',
    '.gc-head b{font-size:16px;display:block}',
    '.gc-head span{font-size:12px;color:#dbe8f4}',
    '.gc-msgs{flex:1;overflow-y:auto;padding:14px;background:#f4f7fa}',
    '.gc-msg{max-width:82%;padding:9px 12px;border-radius:14px;',
    'margin:0 0 10px;white-space:pre-wrap;word-break:break-word}',
    '.gc-visitor{background:' + NAVY + ';color:#fff;margin-left:auto;',
    'border-bottom-right-radius:4px}',
    '.gc-ai,.gc-agent{background:#fff;border:1px solid #d7e0e9;',
    'border-bottom-left-radius:4px}',
    '.gc-typing{color:#5b6b7d;font-size:12px;margin:0 0 10px}',
    '.gc-email{padding:10px 14px;border-top:1px solid #e1e9f1;',
    'background:#fff;display:none}',
    '.gc-email p{margin:0 0 8px;font-size:12px;color:#5b6b7d}',
    '.gc-email-row{display:flex;gap:8px}',
    '.gc-email input{flex:1;border:1px solid #d7e0e9;border-radius:10px;',
    'padding:9px 11px;font-size:13px;min-width:0}',
    '.gc-email button{background:' + NAVY + ';color:#fff;border:none;',
    'border-radius:10px;padding:9px 14px;cursor:pointer;font-size:13px}',
    '.gc-foot{display:flex;gap:8px;padding:12px;border-top:1px solid #e1e9f1;',
    'background:#fff}',
    '.gc-foot textarea{flex:1;border:1px solid #d7e0e9;border-radius:12px;',
    'padding:10px 12px;font:14px/1.4 system-ui,sans-serif;resize:none;',
    'min-width:0;max-height:90px}',
    '.gc-foot button{background:' + RED + ';color:#fff;border:none;',
    'border-radius:12px;padding:0 18px;cursor:pointer;font-size:14px;',
    'font-weight:700}',
    '.gc-foot button:disabled{opacity:.55;cursor:default}',
    '@media (max-width:700px){',
    '#gnker-chat-btn{right:14px;bottom:86px}',
    '#gnker-chat-panel{right:12px;bottom:154px;',
    'max-height:calc(100vh - 190px)}',
    '}'
  ].join('');
  var style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);

  /* ---------- DOM ---------- */
  var btn = document.createElement('button');
  btn.id = 'gnker-chat-btn';
  btn.type = 'button';
  btn.setAttribute('aria-label', 'Chat with GNKER');
  btn.innerHTML =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3C6.5 3 2 6.9 2 11.7c0 2.7 ' +
    '1.4 5.1 3.7 6.6-.1 1-.5 2.4-1.2 3.4 0 0 2.5-.3 4.3-1.4.9.3 2 .4 3.2.4 5.5 0 10-3.9 ' +
    '10-8.7S17.5 3 12 3z"/></svg><span id="gnker-chat-dot"></span>';

  var panel = document.createElement('div');
  panel.id = 'gnker-chat-panel';
  panel.innerHTML =
    '<div class="gc-head"><b>GNKER</b>' +
    '<span>Presentation remotes &amp; all-in-one PCs · OEM/ODM</span></div>' +
    '<div class="gc-msgs" id="gc-msgs"></div>' +
    '<div class="gc-email" id="gc-email">' +
    '<p>Leave your email and we will follow up within 1 business day.</p>' +
    '<div class="gc-email-row">' +
    '<input type="email" id="gc-email-input" placeholder="you@company.com" autocomplete="email">' +
    '<button type="button" id="gc-email-btn">Send</button></div></div>' +
    '<div class="gc-foot">' +
    '<textarea id="gc-input" rows="1" maxlength="2000" ' +
    'placeholder="Type your message…"></textarea>' +
    '<button type="button" id="gc-send">Send</button></div>';

  document.body.appendChild(btn);
  document.body.appendChild(panel);

  var msgsEl = panel.querySelector('#gc-msgs');
  var inputEl = panel.querySelector('#gc-input');
  var sendEl = panel.querySelector('#gc-send');
  var dotEl = btn.querySelector('#gnker-chat-dot');
  var emailBox = panel.querySelector('#gc-email');
  var emailInput = panel.querySelector('#gc-email-input');
  var emailBtn = panel.querySelector('#gc-email-btn');

  function scrollDown() { msgsEl.scrollTop = msgsEl.scrollHeight; }

  function renderMessage(m) {
    if (seenIds[m.id]) return;
    seenIds[m.id] = true;
    if (m.id > lastId) lastId = m.id;
    if (m.sender === 'system') return;
    var div = document.createElement('div');
    div.className = 'gc-msg gc-' + m.sender;
    div.textContent = m.body;
    msgsEl.appendChild(div);
    scrollDown();
    if (!open && m.sender !== 'visitor') {
      unread += 1;
      dotEl.textContent = unread;
      dotEl.style.display = 'block';
    }
  }

  function showWelcome() {
    if (msgsEl.children.length) return;
    var div = document.createElement('div');
    div.className = 'gc-msg gc-ai';
    div.textContent = 'Hi, welcome to GNKER. How can we help you today?';
    msgsEl.appendChild(div);
  }

  function api(path, options) {
    options = options || {};
    options.headers = { 'Content-Type': 'application/json' };
    return fetch(API + path, options).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    });
  }

  function ensureConversation() {
    if (started) return Promise.resolve();
    started = true;
    return api('/api/web-chat/conversations', {
      method: 'POST',
      body: JSON.stringify({
        token: token,
        page: window.location.href,
        language: navigator.language || ''
      })
    }).then(function (data) {
      token = data.conversation.token;
      try { window.localStorage.setItem(TOKEN_KEY, token); } catch (e) {}
      (data.messages || []).forEach(renderMessage);
      if (!data.conversation.has_email) emailBox.style.display = 'block';
      showWelcome();
      schedulePoll();
    }).catch(function () {
      started = false;
      showWelcome();
    });
  }

  function poll() {
    if (!token) return;
    api('/api/web-chat/conversations/' + encodeURIComponent(token) +
        '/messages?after_id=' + lastId)
      .then(function (data) {
        (data.messages || []).forEach(renderMessage);
      })
      .catch(function () {});
  }

  function schedulePoll() {
    if (pollTimer) window.clearInterval(pollTimer);
    pollTimer = window.setInterval(poll, open ? 4000 : 20000);
  }

  function send() {
    var body = inputEl.value.trim();
    if (!body || sendEl.disabled) return;
    sendEl.disabled = true;
    inputEl.value = '';
    var typing = document.createElement('div');
    typing.className = 'gc-typing';
    typing.textContent = 'GNKER is typing…';
    ensureConversation().then(function () {
      msgsEl.appendChild(typing);
      scrollDown();
      return api('/api/web-chat/conversations/' + encodeURIComponent(token) +
                 '/messages', {
        method: 'POST',
        body: JSON.stringify({ body: body })
      });
    }).then(function (data) {
      typing.remove();
      (data.messages || []).forEach(renderMessage);
    }).catch(function () {
      typing.remove();
      var div = document.createElement('div');
      div.className = 'gc-msg gc-ai';
      div.textContent =
        'Sorry, your message could not be sent. Please email ' +
        'sales@gnker.com or WhatsApp +86 188 2376 3418.';
      msgsEl.appendChild(div);
      scrollDown();
    }).then(function () {
      sendEl.disabled = false;
      inputEl.focus();
    });
  }

  btn.addEventListener('click', function () {
    open = !open;
    panel.classList.toggle('open', open);
    if (open) {
      unread = 0;
      dotEl.style.display = 'none';
      ensureConversation().then(function () { poll(); scrollDown(); });
      inputEl.focus();
    }
    schedulePoll();
  });

  sendEl.addEventListener('click', send);
  inputEl.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  });

  emailBtn.addEventListener('click', function () {
    var email = emailInput.value.trim();
    if (!email) return;
    ensureConversation().then(function () {
      return api('/api/web-chat/conversations/' + encodeURIComponent(token) +
                 '/email', {
        method: 'POST',
        body: JSON.stringify({ email: email })
      });
    }).then(function () {
      emailBox.innerHTML =
        '<p>Thank you — we will follow up within 1 business day.</p>';
    }).catch(function () {
      emailInput.style.borderColor = RED;
    });
  });

  /* Resume silently so agent replies raise the unread dot even
     before the visitor opens the panel on a later page. */
  if (token) ensureConversation();
})();
