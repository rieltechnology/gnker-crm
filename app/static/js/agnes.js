/* Shared Agnes AI draft helper (used by mail / products / quotes / WhatsApp).
 *
 * window.Agnes.draft(endpoint, payload) POSTs JSON to an /api/ai/*
 * endpoint and resolves with the draft text. On any failure it rejects
 * with a user-facing message (Chinese). The draft is always inserted
 * into an editable field for the user to review — nothing is ever
 * auto-sent. window.Agnes.markAi(field) adds a small "AI 起草，可编辑"
 * note after the field (once only).
 */
(function () {
  function post(endpoint, payload) {
    return fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(payload || {}),
    })
      .then(function (resp) {
        // Parse as text first: when the origin answers 5xx, Cloudflare
        // replaces the JSON body with its own HTML error page, and a
        // bare resp.json() would throw a raw SyntaxError ("Unexpected
        // token '<' ... is not valid JSON") instead of the real reason.
        return resp.text().then(function (text) {
          var data = null;
          try {
            data = JSON.parse(text);
          } catch (e) {
            data = null;
          }
          if (!resp.ok || !data || !data.ok) {
            var msg =
              (data && data.error) ||
              "请求失败（HTTP " + resp.status + "），请稍后重试。";
            throw new Error(msg);
          }
          return data;
        });
      })
      .catch(function (err) {
        if (err instanceof Error) throw err;
        throw new Error("Agnes 请求失败，请稍后重试。");
      });
  }

  function draft(endpoint, payload) {
    return post(endpoint, payload).then(function (data) {
      return data.draft || "";
    });
  }

  function markAi(field) {
    if (!field || !field.parentNode) return;
    var parent = field.parentNode;
    if (parent.querySelector(":scope > .agnes-note")) return;
    var note = document.createElement("span");
    note.className = "agnes-note text-muted";
    note.textContent = "✨ AI 起草，可编辑——发送前请检查。";
    note.style.display = "block";
    note.style.marginTop = "4px";
    note.style.fontSize = "13px";
    parent.appendChild(note);
  }

  function setBusy(btn, busy, label) {
    if (!btn) return;
    btn.disabled = !!busy;
    if (busy) {
      btn.dataset.agnesLabel = btn.textContent;
      btn.textContent = "起草中…";
    } else {
      btn.textContent = btn.dataset.agnesLabel || label || btn.textContent;
      delete btn.dataset.agnesLabel;
    }
  }

  window.Agnes = { draft: draft, post: post, markAi: markAi, setBusy: setBusy };
})();
