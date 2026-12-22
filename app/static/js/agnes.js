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

  // Batch B guarded draft: fills the field, shows KB sources /
  // confidence / blocklist warning, and reports the staff outcome
  // (sent / edited / discarded) to the decision log.
  function draftGuarded(endpoint, payload, field) {
    return post(endpoint, payload).then(function (data) {
      var parent = field.parentNode;
      var old = parent.querySelector(":scope > .agnes-meta");
      if (old) old.remove();
      var note = document.createElement("span");
      note.className = "agnes-meta text-muted";
      note.style.display = "block";
      note.style.marginTop = "4px";
      note.style.fontSize = "13px";
      if (data.insufficient) {
        note.textContent = "⚠ " + (data.message || "资料不足，建议人工回复");
        parent.appendChild(note);
        return data;
      }
      field.value = data.draft || "";
      var parts = ["✨ AI 草稿，可编辑——人工发送"];
      if (typeof data.confidence === "number") {
        parts.push("置信 " + Math.round(data.confidence * 100) + "%");
      }
      if (data.sources && data.sources.length) {
        parts.push("来源：" + data.sources.map(function (s) {
          return s.title + "（" + Math.round((s.similarity || 0) * 100) + "%）";
        }).join("、"));
      }
      if (data.blocked) {
        parts.push("⛔ 命中拦截清单：" + (data.block_reasons || []).join("、")
          + "——请修改后再发送，系统不会自动发送");
        note.style.color = "#b91c1c";
      } else if (data.block_reasons && data.block_reasons.length) {
        parts.push("⚠ 客户提到敏感话题：" + data.block_reasons.join("、"));
      }
      note.textContent = parts.join(" · ");
      parent.appendChild(note);
      if (data.log_id) {
        var original = field.value;
        var discard = document.createElement("button");
        discard.type = "button";
        discard.className = "btn btn-sm";
        discard.textContent = "不用这条草稿";
        discard.style.marginLeft = "8px";
        discard.addEventListener("click", function () {
          field.value = "";
          post("/api/ai/draft-log/" + data.log_id + "/outcome",
               { outcome: "discarded" }).catch(function () {});
          note.remove();
        });
        note.appendChild(discard);
        var form = field.closest("form");
        if (form && !form.dataset.agnesOutcomeBound) {
          form.dataset.agnesOutcomeBound = "1";
          form.addEventListener("submit", function () {
            var outcome = field.value === original ? "sent" : "edited";
            if (navigator.sendBeacon) {
              navigator.sendBeacon(
                "/api/ai/draft-log/" + data.log_id + "/outcome",
                new Blob([JSON.stringify({ outcome: outcome })],
                         { type: "application/json" }));
            }
          });
        }
      }
      field.focus();
      return data;
    });
  }

  window.Agnes = { draft: draft, post: post, markAi: markAi, setBusy: setBusy,
                   draftGuarded: draftGuarded };
})();
