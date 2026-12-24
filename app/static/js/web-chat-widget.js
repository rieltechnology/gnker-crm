/* GNKER website live-chat widget (self-built, replaces tawk.to).
 *
 * Embed on gnker.com with one line:
 *   <script src="https://crm.gnker.com/static/js/web-chat-widget.js" defer></script>
 *
 * The API base is derived from this script's own origin, so the same
 * file works on staging. No third-party libraries. Visitor token is
 * kept in localStorage so the thread resumes across pages/visits.
 * Polling (not WebSocket): every 4s while the panel is open, every
 * 20s while closed (for the unread dot). Presets (FAQ chips, welcome
 * text, proactive popup) come from GET /api/web-chat/presets, edited
 * in the workbench at /web-chat/presets; FAQ answers are served one
 * tap at a time by the API, shortcuts never reach the visitor.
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
  var presets = null;
  var PROACTIVE_KEY = 'gnker-webchat-proactive-shown';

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
    '.gc-human-row{padding:8px 14px 0;background:#fff;text-align:center}',
    '.gc-human{border:none;background:none;color:#5b6b7d;',
    'font-size:12px;text-decoration:underline;cursor:pointer;padding:6px 8px}',
    '.gc-human:hover{color:' + NAVY + '}',
    '.gc-human:disabled{opacity:.55;cursor:default}',
    '.gc-foot{display:flex;gap:8px;padding:12px;border-top:1px solid #e1e9f1;',
    'background:#fff}',
    '.gc-foot textarea{flex:1;border:1px solid #d7e0e9;border-radius:12px;',
    'padding:10px 12px;font:14px/1.4 system-ui,sans-serif;resize:none;',
    'min-width:0;max-height:90px}',
    '.gc-foot button{background:' + RED + ';color:#fff;border:none;',
    'border-radius:12px;padding:0 18px;cursor:pointer;font-size:14px;',
    'font-weight:700}',
    '.gc-foot button:disabled{opacity:.55;cursor:default}',
    '.gc-faqs{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}',
    '.gc-faq{border:1px solid #c9d6e4;background:#fff;color:' + NAVY + ';',
    'border-radius:999px;padding:6px 11px;font-size:12px;cursor:pointer;',
    'text-align:left}',
    '.gc-faq:hover{border-color:' + NAVY + '}',
    '.gc-faq:disabled{opacity:.55;cursor:default}',
    '#gnker-chat-proactive{position:fixed;right:88px;bottom:28px;',
    'z-index:99990;max-width:280px;background:#fff;color:#10233a;',
    'border:1px solid #d7e0e9;border-radius:14px;border-bottom-right-radius:4px;',
    'box-shadow:0 12px 34px rgba(10,33,56,.28);padding:12px 30px 12px 14px;',
    'font:13px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;',
    'cursor:pointer;display:none}',
    '#gnker-chat-proactive.show{display:block}',
    '#gnker-chat-proactive button{position:absolute;top:4px;right:6px;',
    'border:none;background:none;color:#5b6b7d;font-size:15px;',
    'cursor:pointer;padding:2px 4px}',
    '@media (max-width:700px){',
    '#gnker-chat-btn{right:14px;bottom:86px}',
    '#gnker-chat-panel{right:12px;bottom:154px;',
    'max-height:calc(100vh - 190px)}',
    '#gnker-chat-proactive{right:82px;bottom:94px;max-width:240px}',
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
    '<span id="gc-presence">Presentation remotes &amp; all-in-one PCs · OEM/ODM</span></div>' +
    '<div class="gc-msgs" id="gc-msgs"></div>' +
    '<div class="gc-email" id="gc-email">' +
    '<p>Leave your email and we will follow up within 1 business day.</p>' +
    '<div class="gc-email-row">' +
    '<input type="email" id="gc-email-input" placeholder="you@company.com" autocomplete="email">' +
    '<button type="button" id="gc-email-btn">Send</button></div></div>' +
    '<div class="gc-human-row">' +
    '<button type="button" class="gc-human" id="gc-human">' +
    'Talk to a human</button></div>' +
    '<div class="gc-foot">' +
    '<textarea id="gc-input" rows="1" maxlength="2000" ' +
    'placeholder="Type your message…"></textarea>' +
    '<button type="button" id="gc-send">Send</button></div>';

  var proactiveEl = document.createElement('div');
  proactiveEl.id = 'gnker-chat-proactive';
  proactiveEl.setAttribute('role', 'button');
  proactiveEl.innerHTML =
    '<span id="gc-proactive-text"></span>' +
    '<button type="button" aria-label="Dismiss">×</button>';

  document.body.appendChild(btn);
  document.body.appendChild(panel);
  document.body.appendChild(proactiveEl);

  var msgsEl = panel.querySelector('#gc-msgs');
  var inputEl = panel.querySelector('#gc-input');
  var sendEl = panel.querySelector('#gc-send');
  var dotEl = btn.querySelector('#gnker-chat-dot');
  var emailBox = panel.querySelector('#gc-email');
  var emailInput = panel.querySelector('#gc-email-input');
  var emailBtn = panel.querySelector('#gc-email-btn');
  var faqsEl = document.createElement('div');
  faqsEl.className = 'gc-faqs';
  var proactiveText = proactiveEl.querySelector('#gc-proactive-text');
  var proactiveClose = proactiveEl.querySelector('button');
  var humanBtn = panel.querySelector('#gc-human');

  function scrollDown() {
    window.requestAnimationFrame(function () {
      msgsEl.scrollTop = msgsEl.scrollHeight;
    });
  }

  /* FAQ chips live inside the message scroll area, after the
     welcome bubble, so they never block the conversation. */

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
    var offline = presets && presets.presence && !presets.presence.online;
    div.textContent = offline
      ? (presets.presence.offline_message ||
         'We are offline right now. Leave your message and email.')
      : ((presets && presets.welcome) ||
         'Hi, welcome to GNKER. How can we help you today?');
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

  function renderFaqs() {
    if (!presets || !presets.faqs || !presets.faqs.length) return;
    if (!token) showWelcome();
    faqsEl.innerHTML = '';
    presets.faqs.forEach(function (faq) {
      var chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'gc-faq';
      chip.textContent = faq.question;
      chip.addEventListener('click', function () { sendFaq(faq, chip); });
      faqsEl.appendChild(chip);
    });
    msgsEl.appendChild(faqsEl);
  }

  function sendFaq(faq, chip) {
    if (chip.disabled) return;
    chip.disabled = true;
    ensureConversation().then(function () {
      return api('/api/web-chat/conversations/' +
                 encodeURIComponent(token) + '/faq', {
        method: 'POST',
        body: JSON.stringify({ faq_id: faq.id })
      });
    }).then(function (data) {
      (data.messages || []).forEach(renderMessage);
      scrollDown();
    }).catch(function () {
      var div = document.createElement('div');
      div.className = 'gc-msg gc-ai';
      div.textContent =
        'Sorry, that could not be sent. Please type your question ' +
        'or email sales@gnker.com.';
      msgsEl.appendChild(div);
      scrollDown();
    }).then(function () { chip.disabled = false; });
  }

  function proactiveSeen() {
    try { return !!window.sessionStorage.getItem(PROACTIVE_KEY); }
    catch (e) { return false; }
  }

  function markProactiveSeen() {
    try { window.sessionStorage.setItem(PROACTIVE_KEY, '1'); } catch (e) {}
  }

  function scheduleProactive() {
    if (!presets || !presets.proactive || !presets.proactive.enabled) return;
    if (presets.presence && !presets.presence.online) return;
    if (open || proactiveSeen()) return;
    var delay = Math.max(5, presets.proactive.delay_seconds || 30) * 1000;
    window.setTimeout(function () {
      if (open || proactiveSeen()) return;
      proactiveText.textContent = presets.proactive.message || '';
      if (!proactiveText.textContent) return;
      proactiveEl.classList.add('show');
      markProactiveSeen();
    }, delay);
  }

  function loadPresets() {
    return api('/api/web-chat/presets')
      .then(function (data) {
        presets = data;
        var head = panel.querySelector('#gc-presence');
        if (head && presets.presence) {
          head.textContent = presets.presence.online
            ? '● Online · Presentation remotes & all-in-one PCs'
            : '○ Offline · Leave a message, we reply within 1 business day';
        }
        renderFaqs();
        scheduleProactive();
      })
      .catch(function () { /* defaults: no chips, no popup */ });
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
      proactiveEl.classList.remove('show');
      markProactiveSeen();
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

  humanBtn.addEventListener('click', function () {
    if (humanBtn.disabled) return;
    humanBtn.disabled = true;
    ensureConversation().then(function () {
      return api('/api/web-chat/conversations/' +
                 encodeURIComponent(token) + '/human', {
        method: 'POST',
        body: JSON.stringify({})
      });
    }).then(function (data) {
      (data.messages || []).forEach(renderMessage);
      if (data.already_human) {
        var div = document.createElement('div');
        div.className = 'gc-msg gc-agent';
        div.textContent = (presets && presets.human &&
          presets.human.message) ||
          'Our team will reply within 1 business day. Please ' +
          'leave your email below, or WhatsApp +86 188 2376 3418 ' +
          '/ sales@gnker.com.';
        msgsEl.appendChild(div);
      }
      /* Guide to the email box for follow-up. */
      emailBox.style.display = 'block';
      scrollDown();
      humanBtn.textContent = 'Connected to our team';
    }).catch(function () {
      humanBtn.disabled = false;
      var div = document.createElement('div');
      div.className = 'gc-msg gc-agent';
      div.textContent =
        'Please email sales@gnker.com or WhatsApp ' +
        '+86 188 2376 3418 and we will reply within 1 business day.';
      msgsEl.appendChild(div);
      scrollDown();
    });
  });

  proactiveEl.addEventListener('click', function () {
    proactiveEl.classList.remove('show');
    if (!open) btn.click();
  });
  proactiveClose.addEventListener('click', function (e) {
    e.stopPropagation();
    proactiveEl.classList.remove('show');
    markProactiveSeen();
  });

  loadPresets();

  /* Resume silently so agent replies raise the unread dot even
     before the visitor opens the panel on a later page. */
  if (token) ensureConversation();
})();
