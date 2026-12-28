/* Functional commercial batch (2026-12-23): Ctrl+K search palette,
   console keyboard shortcuts, mobile swipe, draft autosave, undo
   toast, notification bell, dark mode, column prefs, reply-template
   insertion, onboarding tour. No framework, presentation only. */
(function () {
  "use strict";
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
    return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]; }); }
  function highlight(text, q) {
    var t = esc(text); if (!q) return t;
    var i = t.toLowerCase().indexOf(q.toLowerCase());
    if (i < 0) return t;
    return t.slice(0, i) + "<mark>" + t.slice(i, i + q.length) + "</mark>" + t.slice(i + q.length);
  }

  /* ---------- dark mode + preferences ---------- */
  try {
    if (localStorage.getItem("crm-theme") === "dark") document.documentElement.dataset.theme = "dark";
  } catch (e) {}
  fetch("/api/preferences").then(function (r) { return r.json(); }).then(function (p) {
    if (p.theme === "dark") document.documentElement.dataset.theme = "dark";
    applyColumns(p.columns || {});
    if (!p.onboarded) startTour();
  }).catch(function () {});
  window.toggleTheme = function () {
    var dark = document.documentElement.dataset.theme !== "dark";
    document.documentElement.dataset.theme = dark ? "dark" : "";
    try { localStorage.setItem("crm-theme", dark ? "dark" : "light"); } catch (e) {}
    fetch("/api/preferences", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({theme: dark ? "dark" : "light"})}).catch(function () {});
  };

  /* ---------- column customization (list tables) ---------- */
  function applyColumns(prefs) {
    var table = $("table.table[data-columns]");
    if (!table) return;
    var page = table.dataset.columns;
    var hidden = (prefs[page] || []);
    $$("th, td", table).forEach(function (cell) {
      var idx = cell.cellIndex;
      cell.style.display = hidden.indexOf(idx) >= 0 ? "none" : "";
    });
    var btn = $("#columns-btn");
    if (btn && !btn.dataset.bound) {
      btn.dataset.bound = "1";
      btn.addEventListener("click", function () {
        var heads = $$("thead th", table).map(function (th, i) {
          return {i: i, label: th.textContent.trim() || ("列" + (i + 1))};
        }).filter(function (h) { return h.label; });
        var menu = document.createElement("div");
        menu.className = "columns-menu card";
        menu.innerHTML = heads.map(function (h) {
          return '<label><input type="checkbox" data-col="' + h.i + '"' +
            (hidden.indexOf(h.i) >= 0 ? "" : " checked") + "> " + esc(h.label) + "</label>";
        }).join("");
        document.body.appendChild(menu);
        var r = btn.getBoundingClientRect();
        menu.style.top = (r.bottom + window.scrollY + 6) + "px";
        menu.style.left = Math.max(8, r.left - 80) + "px";
        menu.addEventListener("change", function () {
          hidden = $$("input:not(:checked)", menu).map(function (c) { return +c.dataset.col; });
          prefs[page] = hidden; applyColumns(prefs);
          fetch("/api/preferences", {method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({columns: prefs})}).catch(function () {});
        });
        setTimeout(function () {
          document.addEventListener("click", function close(e) {
            if (!menu.contains(e.target) && e.target !== btn) {
              menu.remove(); if (backdrop) backdrop.remove();
              document.removeEventListener("click", close);
            }
          });
        }, 0);
      });
    }
  }

  /* ---------- Ctrl+K global search palette ---------- */
  var palette = null, paletteItems = [], paletteIdx = 0, paletteTimer = null;
  function openPalette() {
    if (palette) { palette.remove(); palette = null; return; }
    palette = document.createElement("div");
    palette.className = "palette-overlay";
    palette.innerHTML = '<div class="palette card" role="dialog" aria-label="全局搜索">' +
      '<input type="search" id="palette-q" placeholder="搜索客户 / 邮件 / 聊天 / 产品 / 任务…" autocomplete="off">' +
      '<div class="palette-results" id="palette-results"><p class="empty">输入至少 2 个字符，↑↓ 选择，Enter 打开，Esc 关闭</p></div></div>';
    document.body.appendChild(palette);
    var input = $("#palette-q", palette);
    input.focus();
    palette.addEventListener("click", function (e) { if (e.target === palette) openPalette(); });
    input.addEventListener("input", function () {
      clearTimeout(paletteTimer);
      var q = input.value.trim();
      if (q.length < 2) return;
      paletteTimer = setTimeout(function () {
        fetch("/api/search?q=" + encodeURIComponent(q)).then(function (r) { return r.json(); })
        .then(function (data) {
          paletteItems = [];
          var html = "";
          data.groups.forEach(function (g) {
            html += '<div class="palette-group">' + esc(g.label) + "</div>";
            g.items.forEach(function (item) {
              var idx = paletteItems.length; paletteItems.push(item);
              html += '<a class="palette-item" data-idx="' + idx + '" href="' + esc(item.url) + '">' +
                "<strong>" + highlight(item.label, q) + "</strong>" +
                (item.detail ? '<span class="sub">' + esc(item.detail) + "</span>" : "") +
                (item.snippet ? '<span class="sub">' + highlight(item.snippet, q) + "</span>" : "") +
                "</a>";
            });
          });
          $("#palette-results", palette).innerHTML =
            html || '<p class="empty">没有找到「' + esc(q) + '」</p>';
          paletteIdx = 0; markPalette();
        }).catch(function () {});
      }, 220);
    });
    input.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        paletteIdx = Math.min(paletteItems.length - 1,
          Math.max(0, paletteIdx + (e.key === "ArrowDown" ? 1 : -1)));
        markPalette();
      } else if (e.key === "Enter" && paletteItems[paletteIdx]) {
        location.href = paletteItems[paletteIdx].url;
      } else if (e.key === "Escape") { openPalette(); }
    });
  }
  function markPalette() {
    $$(".palette-item", palette).forEach(function (el, i) {
      el.classList.toggle("active", i === paletteIdx);
      if (i === paletteIdx) el.scrollIntoView({block: "nearest"});
    });
  }
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault(); openPalette();
    }
  });
  var searchBtn = $("#palette-open");
  if (searchBtn) searchBtn.addEventListener("click", openPalette);

  /* ---------- console keyboard shortcuts ---------- */
  function typing(e) {
    var t = e.target;
    return t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" ||
                 t.tagName === "SELECT" || t.isContentEditable);
  }
  document.addEventListener("keydown", function (e) {
    if (typing(e) || e.ctrlKey || e.metaKey || e.altKey) return;
    var rows = $$(".console-row");
    if (e.key === "?") { showShortcuts(); return; }
    if (!rows.length) return;
    var current = rows.findIndex(function (r) { return r.classList.contains("kb-focus"); });
    if (e.key === "j" || e.key === "k") {
      var next = current < 0 ? 0 :
        Math.min(rows.length - 1, Math.max(0, current + (e.key === "j" ? 1 : -1)));
      rows.forEach(function (r) { r.classList.remove("kb-focus"); });
      rows[next].classList.add("kb-focus");
      rows[next].scrollIntoView({block: "nearest"});
    } else if (e.key === "Enter" && current >= 0) {
      location.href = rows[current].href;
    } else if (e.key === "e") {
      var row = current >= 0 ? rows[current] : $(".console-row.active");
      if (row) swipeAction(row, "read");
    } else if (e.key === "r") {
      var box = $("#msg-body, #mail-reply-body, #internal-body, .console-reply textarea");
      if (box) { e.preventDefault(); box.focus(); }
    }
  });
  function showShortcuts() {
    var old = $(".shortcut-overlay"); if (old) { old.remove(); return; }
    var el = document.createElement("div");
    el.className = "palette-overlay shortcut-overlay";
    el.innerHTML = '<div class="palette card"><h2>键盘快捷键</h2><table class="table"><tbody>' +
      "<tr><td><kbd>Ctrl+K</kbd></td><td>全局搜索</td></tr>" +
      "<tr><td><kbd>j</kbd> / <kbd>k</kbd></td><td>会话列表下 / 上</td></tr>" +
      "<tr><td><kbd>Enter</kbd></td><td>打开选中会话</td></tr>" +
      "<tr><td><kbd>e</kbd></td><td>标已读 / 完结</td></tr>" +
      "<tr><td><kbd>r</kbd></td><td>聚焦回复框</td></tr>" +
      "<tr><td><kbd>?</kbd></td><td>本帮助</td></tr></tbody></table></div>";
    el.addEventListener("click", function () { el.remove(); });
    document.body.appendChild(el);
  }

  /* ---------- swipe + read/done/assign actions ---------- */
  function swipeAction(row, action) {
    var url = row.dataset[action + "Url"];
    if (!url) { if (window.showToast) showToast("该渠道不支持此操作"); return; }
    fetch(url, {method: "POST"}).then(function (r) {
      if (r.ok) {
        row.classList.remove("unread");
        if (window.showToast) showToast(action === "read" ? "已标已读/完结" : "已分配给我");
      }
    }).catch(function () {});
  }
  $$(".console-row").forEach(function (row) {
    var startX = null, startY = null;
    row.addEventListener("touchstart", function (e) {
      startX = e.touches[0].clientX; startY = e.touches[0].clientY;
    }, {passive: true});
    row.addEventListener("touchmove", function (e) {
      if (startX === null) return;
      var dx = e.touches[0].clientX - startX;
      var dy = e.touches[0].clientY - startY;
      if (Math.abs(dx) > Math.abs(dy) && Math.abs(dx) > 12) {
        row.style.transform = "translateX(" + Math.max(-90, Math.min(90, dx)) + "px)";
        row.classList.toggle("swipe-left", dx < -40);
        row.classList.toggle("swipe-right", dx > 40);
      }
    }, {passive: true});
    row.addEventListener("touchend", function (e) {
      if (startX === null) return;
      var dx = e.changedTouches[0].clientX - startX;
      row.style.transform = "";
      row.classList.remove("swipe-left", "swipe-right");
      if (dx < -70) swipeAction(row, "read");
      else if (dx > 70) swipeAction(row, "assign");
      startX = null;
    }, {passive: true});
  });

  /* ---------- draft autosave (all reply boxes) ---------- */
  $$("textarea").forEach(function (box) {
    var form = box.closest("form");
    var action = form ? form.getAttribute("action") || location.pathname : location.pathname;
    var key = "crm-draft:" + (box.dataset.draft || (location.pathname + ":" + (box.id || box.name || "") + ":" + action));
    try {
      var saved = localStorage.getItem(key);
      if (saved && !box.value) box.value = saved;
    } catch (e) {}
    box.addEventListener("input", function () {
      try {
        if (box.value) localStorage.setItem(key, box.value);
        else localStorage.removeItem(key);
      } catch (e) {}
    });
    if (form) form.addEventListener("submit", function () {
      try { localStorage.removeItem(key); } catch (e) {}
    });
  });

  /* ---------- follow-up draft (zapflow borrow) ----------
     One click fills the composer with a follow-up template;
     a human reviews/edits and presses send — never auto-sent. */
  $$("[data-followup-draft]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var form = btn.closest("form");
      var box = form ? form.querySelector("textarea") : null;
      if (!box) return;
      if (box.value.trim() && !window.confirm("输入框已有内容，用跟进草稿覆盖？")) return;
      btn.disabled = true;
      fetch("/api/reply-templates?channel=" + btn.dataset.followupDraft)
        .then(function (r) { return r.json(); })
        .then(function (d) {
          var items = d.items || [];
          var pick = items.filter(function (t) {
            return /跟进|唤醒|follow/i.test((t.category || "") + t.name);
          })[0] || items[0];
          if (!pick) {
            if (window.showToast) showToast("还没有跟进模板，去「快捷回复模板库」新建");
            return;
          }
          var title = (($(".console-chat-title strong") || {}).textContent || "").trim();
          box.value = pick.body.replace(/\{name\}/g, title).replace(/\{company\}/g, title);
          box.dispatchEvent(new Event("input", {bubbles: true}));
          box.focus();
          var m = /\{[^{}]+\}/.exec(box.value);
          if (m) box.setSelectionRange(m.index, m.index + m[0].length);
          if (window.showToast) showToast("跟进草稿已填入，确认后再发送");
        })
        .catch(function () {
          if (window.showToast) showToast("模板加载失败，请重试");
        })
        .then(function () { btn.disabled = false; });
    });
  });

  /* ---------- reply templates: / search + drawer (4 channels) ----------
     Type / in any reply box -> grouped template search popup
     (filter, arrow keys, Enter inserts). Template button / + menu
     opens a drawer: category tabs + search + frequent-first.
     Mobile = bottom sheet, desktop = right side drawer.
     {name}/{company} auto-replaced; cursor lands on the first
     remaining {placeholder} selected for typing over. */
  (function () {
    var cache = {};
    function channelOf() {
      return location.pathname.indexOf("whatsapp") >= 0 ? "whatsapp" :
        location.pathname.indexOf("messenger") >= 0 ? "messenger" :
        location.pathname.indexOf("web-chat") >= 0 ? "web_chat" : "mail";
    }
    function load(channel) {
      if (!cache[channel]) {
        cache[channel] = fetch("/api/reply-templates?channel=" + channel)
          .then(function (r) { return r.json(); })
          .then(function (d) { return d.items || []; })
          .catch(function () { return []; });
      }
      return cache[channel];
    }
    function freq() {
      try { return JSON.parse(localStorage.getItem("crm-tpl-freq") || "{}"); }
      catch (e) { return {}; }
    }
    function bump(id) {
      var f = freq(); f[id] = (f[id] || 0) + 1;
      try { localStorage.setItem("crm-tpl-freq", JSON.stringify(f)); } catch (e) {}
    }
    function insert(box, t, slashLen) {
      bump(t.id);
      var title = (box.dataset.tplName ||
        (($(".console-chat-title strong") || {}).textContent || "")).trim();
      var body = t.body.replace(/\{name\}/g, title).replace(/\{company\}/g, title);
      var pos = box.selectionStart == null ? box.value.length : box.selectionStart;
      var before = box.value.slice(0, pos - (slashLen || 0));
      var after = box.value.slice(pos);
      var sep = before && !/\s$/.test(before) ? "\n" : "";
      box.value = before + sep + body + after;
      box.dispatchEvent(new Event("input", {bubbles: true}));
      box.focus();
      var start = before.length + sep.length;
      var m = /\{[^{}]+\}/.exec(body);
      if (m) box.setSelectionRange(start + m.index, start + m.index + m[0].length);
      else box.setSelectionRange(start + body.length, start + body.length);
      if (box.dispatchEvent) box.dispatchEvent(new Event("input", {bubbles: true}));
    }
    function grouped(items, q) {
      q = (q || "").trim().toLowerCase();
      var f = freq();
      var list = items.filter(function (t) {
        return !q || (t.name + " " + (t.category || "") + " " + t.body)
          .toLowerCase().indexOf(q) >= 0;
      }).sort(function (a, b) { return (f[b.id] || 0) - (f[a.id] || 0); });
      var groups = [], seen = {};
      list.forEach(function (t) {
        var cat = t.category || "其他";
        if (!seen[cat]) { seen[cat] = {cat: cat, items: []}; groups.push(seen[cat]); }
        seen[cat].items.push(t);
      });
      return groups;
    }
    function itemHtml(t, i) {
      return '<button type="button" class="tpl-item" data-i="' + i + '">' +
        '<span class="tpl-name">' + esc(t.name) + "</span>" +
        '<span class="tpl-preview">' + esc(t.body.slice(0, 140)) + "</span></button>";
    }

    /* Drawer: category tabs + search + frequent pinned. */
    function openDrawer(box) {
      load(channelOf()).then(function (items) {
        if (!items.length) {
          if (window.showToast) showToast("还没有模板，去「快捷回复模板库」新建");
          return;
        }
        var mobile = window.matchMedia("(max-width: 900px)").matches;
        var backdrop = document.createElement("div");
        backdrop.className = "sheet-backdrop";
        var drawer = document.createElement("div");
        drawer.className = "tpl-drawer" + (mobile ? " tpl-drawer-sheet" : " tpl-drawer-side");
        var cats = ["全部", "常用"];
        items.forEach(function (t) {
          var c = t.category || "其他";
          if (cats.indexOf(c) < 0) cats.push(c);
        });
        drawer.innerHTML =
          (mobile ? '<div class="sheet-grab" aria-hidden="true"></div>' : "") +
          '<div class="tpl-drawer-head"><span class="sheet-title">快捷回复模板</span>' +
          '<button type="button" class="tpl-drawer-close" aria-label="关闭">✕</button></div>' +
          '<input type="search" class="tpl-search" placeholder="搜索模板…（或在输入框打 /）">' +
          '<div class="tpl-tabs">' + cats.map(function (c, i) {
            return '<button type="button" class="tpl-tab' + (i === 0 ? " active" : "") +
              '" data-cat="' + esc(c) + '">' + esc(c) + "</button>";
          }).join("") + "</div>" +
          '<div class="tpl-list"></div>';
        document.body.appendChild(backdrop);
        document.body.appendChild(drawer);
        var listEl = $(".tpl-list", drawer), searchEl = $(".tpl-search", drawer);
        var activeCat = "全部", flat = [];
        function render() {
          var pool = items;
          if (activeCat === "常用") {
            var f = freq();
            pool = items.filter(function (t) { return f[t.id]; })
              .sort(function (a, b) { return f[b.id] - f[a.id]; });
          } else if (activeCat !== "全部") {
            pool = items.filter(function (t) { return (t.category || "其他") === activeCat; });
          }
          var groups = grouped(pool, searchEl.value);
          flat = [];
          listEl.innerHTML = groups.length ? groups.map(function (g) {
            return '<div class="tpl-group">' + esc(g.cat) + "</div>" +
              g.items.map(function (t) { flat.push(t); return itemHtml(t, flat.length - 1); }).join("");
          }).join("") : '<p class="empty">没有匹配的模板</p>';
        }
        render();
        searchEl.addEventListener("input", render);
        $$(".tpl-tab", drawer).forEach(function (tab) {
          tab.addEventListener("click", function () {
            $$(".tpl-tab", drawer).forEach(function (x) { x.classList.remove("active"); });
            tab.classList.add("active"); activeCat = tab.dataset.cat; render();
          });
        });
        function close() { drawer.remove(); backdrop.remove(); }
        backdrop.addEventListener("click", close);
        $(".tpl-drawer-close", drawer).addEventListener("click", close);
        listEl.addEventListener("click", function (e) {
          var item = e.target.closest(".tpl-item"); if (!item) return;
          var t = flat[+item.dataset.i]; close(); insert(box, t, 0);
        });
        if (!mobile) searchEl.focus();
      });
    }

    /* Slash popup above the composer. */
    function slashPopup(box) {
      var pop = null, flat = [], sel = 0, slashLen = 0;
      function close() { if (pop) { pop.remove(); pop = null; } }
      function render(q) {
        load(channelOf()).then(function (items) {
          var groups = grouped(items, q);
          flat = [];
          if (!groups.length) { close(); return; }
          if (!pop) {
            pop = document.createElement("div");
            pop.className = "tpl-slash-pop";
            document.body.appendChild(pop);
            pop.addEventListener("mousedown", function (e) {
              var item = e.target.closest(".tpl-item"); if (!item) return;
              e.preventDefault();
              var t = flat[+item.dataset.i]; close(); insert(box, t, slashLen);
            });
          }
          pop.innerHTML = groups.map(function (g) {
            return '<div class="tpl-group">' + esc(g.cat) + "</div>" +
              g.items.map(function (t) { flat.push(t); return itemHtml(t, flat.length - 1); }).join("");
          }).join("");
          sel = Math.min(sel, flat.length - 1);
          $$(".tpl-item", pop).forEach(function (el, i) {
            el.classList.toggle("active", i === sel);
          });
          var r = box.getBoundingClientRect();
          pop.style.left = Math.max(8, r.left) + "px";
          pop.style.width = Math.min(r.width, window.innerWidth - 16) + "px";
          pop.style.bottom = (window.innerHeight - r.top + 6) + "px";
        });
      }
      box.addEventListener("input", function () {
        var pos = box.selectionStart == null ? box.value.length : box.selectionStart;
        var m = /(?:^|\s)\/([^\s\/]*)$/.exec(box.value.slice(0, pos));
        if (!m) { close(); return; }
        slashLen = m[1].length + 1; sel = 0; render(m[1]);
      });
      box.addEventListener("keydown", function (e) {
        if (!pop) return;
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          e.preventDefault();
          sel = (sel + (e.key === "ArrowDown" ? 1 : -1) + flat.length) % flat.length;
          $$(".tpl-item", pop).forEach(function (el, i) {
            el.classList.toggle("active", i === sel);
            if (i === sel) el.scrollIntoView({block: "nearest"});
          });
        } else if (e.key === "Enter" && flat[sel]) {
          e.preventDefault();
          var t = flat[sel]; close(); insert(box, t, slashLen);
        } else if (e.key === "Escape") { close(); }
      });
      box.addEventListener("blur", function () { setTimeout(close, 150); });
    }

    $$(".console-reply textarea, #mail-reply-body, #msg-body").forEach(function (box) {
      if (box.dataset.tplBound) return; box.dataset.tplBound = "1";
      var btn = document.createElement("button");
      btn.type = "button"; btn.className = "btn btn-sm tpl-btn"; btn.textContent = "模板";
      btn.title = "插入快捷回复模板（或在输入框打 /）";
      var slot = box.form && box.form.querySelector("[data-tpl-slot]");
      if (slot) slot.appendChild(btn);
      else box.parentNode.insertBefore(btn, box.nextSibling);
      btn.addEventListener("click", function () { openDrawer(box); });
      slashPopup(box);
    });
  })();

  /* ---------- mobile native chat: + menu drawer ----------
     WhatsApp/Messenger/web-chat detail on phones: AI draft, reply
     templates, template message, shortcuts etc. live in a bottom
     sheet behind a round + button, like native chat apps. The
     original buttons stay in the DOM (desktop unchanged); drawer
     items just click them. */
  (function () {
    var root = $("#wa-console.console--selected, #msgr-console.console--selected, #wc-console.console--selected");
    if (!root) return;
    var composer = $(".console-composer", root);
    var form = composer && composer.querySelector("form");
    if (!form) return;
    var plus = document.createElement("button");
    plus.type = "button"; plus.className = "chat-plus-btn";
    plus.textContent = "+"; plus.setAttribute("aria-label", "更多功能");
    form.insertBefore(plus, form.firstChild);
    function closeSheet(sheet, backdrop) { sheet.remove(); backdrop.remove(); }
    plus.addEventListener("click", function () {
      var items = [];
      var ai = $("#ai-reply-btn", root);
      if (ai && !ai.disabled) items.push(["AI 起草回复", function () { ai.click(); }]);
      var tpl = $(".tpl-btn", root);
      if (tpl) items.push(["快捷回复模板", function () { tpl.click(); }]);
      var tplBox = $(".console-template-box", root);
      if (tplBox) items.push(["模板消息（窗口外可用）", function () {
        tplBox.open = true;
        var sel = $("#template-select", tplBox); if (sel) sel.focus();
      }]);
      $$(".webchat-shortcut", root).forEach(function (sc) {
        items.push(["快捷回复：" + sc.textContent.trim(), function () { sc.click(); }]);
      });
      var summary = $$(".console-composer details", root).filter(function (d) {
        return d !== tplBox;
      })[0];
      if (summary) items.push(["会话摘要邮件", function () { summary.open = true; summary.scrollIntoView(); }]);
      var closeBtn = $('button[form="webchat-close-form"]', root);
      if (closeBtn) items.push(["关闭会话", function () { closeBtn.click(); }]);
      if (!items.length) return;
      var backdrop = document.createElement("div");
      backdrop.className = "sheet-backdrop";
      var sheet = document.createElement("div");
      sheet.className = "chat-plus-sheet";
      sheet.innerHTML = '<div class="sheet-grab" aria-hidden="true"></div>';
      items.forEach(function (it) {
        var b = document.createElement("button");
        b.type = "button"; b.className = "chat-plus-item"; b.textContent = it[0];
        b.addEventListener("click", function () { closeSheet(sheet, backdrop); it[1](); });
        sheet.appendChild(b);
      });
      var cancel = document.createElement("button");
      cancel.type = "button"; cancel.className = "chat-plus-item chat-plus-cancel";
      cancel.textContent = "取消";
      cancel.addEventListener("click", function () { closeSheet(sheet, backdrop); });
      sheet.appendChild(cancel);
      backdrop.addEventListener("click", function () { closeSheet(sheet, backdrop); });
      document.body.appendChild(backdrop);
      document.body.appendChild(sheet);
    });
    /* Auto-grow the reply box like native chat (mobile + desktop). */
    var box = $("#msg-body", root);
    if (box) {
      box.rows = 1;
      var grow = function () {
        box.style.height = "auto";
        box.style.height = Math.min(box.scrollHeight, 120) + "px";
      };
      box.addEventListener("input", grow); grow();
    }
  })();

  /* ---------- undo toast (?undo=token) ---------- */
  var params = new URLSearchParams(location.search);
  if (params.get("undo")) {
    var token = params.get("undo");
    var wrap = $("#toast-wrap");
    if (wrap) {
      var t = document.createElement("div");
      t.className = "toast undo-toast";
      t.innerHTML = esc(params.get("msg") || "操作完成") +
        ' <button type="button" class="btn btn-sm">撤销</button>';
      wrap.appendChild(t);
      var timer = setTimeout(function () { t.remove(); }, 8000);
      t.querySelector("button").addEventListener("click", function () {
        clearTimeout(timer);
        fetch("/undo/" + encodeURIComponent(token), {method: "POST"})
          .then(function (r) { return r.json(); })
          .then(function (d) {
            t.textContent = d.ok ? "已撤销" : "撤销已过期";
            setTimeout(function () { location.reload(); }, 600);
          }).catch(function () { t.textContent = "撤销失败"; });
      });
    }
  }

  /* ---------- notification bell + internal chat badge ---------- */
  function refreshBadges() {
    fetch("/api/notifications").then(function (r) { return r.json(); }).then(function (d) {
      var badge = $("#notif-badge");
      if (badge) { badge.textContent = d.unread; badge.hidden = !d.unread; }
      var list = $("#notif-list");
      if (list) list.innerHTML = d.items.length ? d.items.map(function (n) {
        return '<a class="notif-item' + (n.is_read ? "" : " unread") + '" href="' +
          esc(n.url || "/notifications") + '" data-id="' + n.id + '"><strong>' +
          esc(n.title) + "</strong>" + (n.body ? '<span class="sub">' + esc(n.body) + "</span>" : "") +
          '<span class="sub">' + esc(n.created_at) + "</span></a>";
      }).join("") + (d.total > d.shown
        ? '<p class="queue-summary">共 ' + d.total + ' 条 · 仅显示最近 '
          + d.shown + ' 条，全部见通知中心</p>' : "")
        : '<p class="empty">暂无通知</p>';
    }).catch(function () {});
    fetch("/api/internal-chat/unread").then(function (r) { return r.json(); }).then(function (d) {
      $$(".internal-unread-badge").forEach(function (b) {
        b.textContent = d.unread; b.hidden = !d.unread;
      });
    }).catch(function () {});
  }
  var bell = $("#notif-bell");
  if (bell) {
    refreshBadges();
    setInterval(refreshBadges, 60000);
    bell.addEventListener("click", function () {
      var panel = $("#notif-panel");
      if (panel) { panel.hidden = !panel.hidden; if (!panel.hidden) refreshBadges(); }
    });
    document.addEventListener("click", function (e) {
      var item = e.target.closest && e.target.closest(".notif-item");
      if (item) {
        var fd = new FormData(); fd.append("id", item.dataset.id);
        fetch("/api/notifications/read", {method: "POST", body: fd}).catch(function () {});
      }
    });
  }

  /* ---------- onboarding tour ---------- */
  function startTour() {
    if (location.pathname !== "/today" && location.pathname !== "/") return;
    var steps = [
      "欢迎使用 GNKER 工作台。左侧「触达」组是邮件/WhatsApp/Messenger/网站聊天，未读有红点。",
      "按 Ctrl+K 全局搜索客户、邮件和聊天记录。",
      "右上角铃铛是通知中心；内部聊天和同事沟通、转发客户卡片。",
      "回复框草稿自动保存；误删可以点撤销。祝开单！"
    ];
    var i = 0;
    var el = document.createElement("div");
    el.className = "palette-overlay";
    function render() {
      el.innerHTML = '<div class="palette card"><h2>新手引导 ' + (i + 1) + "/" + steps.length +
        "</h2><p>" + esc(steps[i]) + '</p><div class="toolbar">' +
        '<button class="btn" id="tour-skip" type="button">跳过</button><span class="spacer"></span>' +
        '<button class="btn btn-primary" id="tour-next" type="button">' +
        (i === steps.length - 1 ? "开始使用" : "下一步") + "</button></div></div>";
      $("#tour-skip", el).addEventListener("click", finish);
      $("#tour-next", el).addEventListener("click", function () {
        i += 1; if (i >= steps.length) finish(); else render();
      });
    }
    function finish() {
      el.remove();
      fetch("/api/preferences", {method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({onboarded: true})}).catch(function () {});
    }
    render();
    document.body.appendChild(el);
  }
})();

/* Draggable console splitters (owner 2026-12-25): list/profile pane
   widths drag, remember per channel in localStorage, double-click
   resets, drag past the floor collapses the pane (drag back or
   double-click to restore). Desktop only. */
(function () {
  var consoleEl = document.querySelector(".console");
  if (!consoleEl || !window.matchMedia("(min-width: 901px)").matches) return;
  var key = "console-widths:" + (consoleEl.id || "console");
  var DEFAULTS = { list: 300, profile: 290 };
  var MIN = 220, COLLAPSE_BELOW = 150, MAX = 720;
  var widths = {};
  try { widths = JSON.parse(localStorage.getItem(key) || "{}"); } catch (e) { widths = {}; }

  function save() {
    try { localStorage.setItem(key, JSON.stringify(widths)); } catch (e) {}
  }
  function apply() {
    var listW = widths.list === 0 ? 0 : (widths.list || DEFAULTS.list);
    var profW = widths.profile === 0 ? 0 : (widths.profile || DEFAULTS.profile);
    consoleEl.style.setProperty("--clw", listW + "px");
    consoleEl.style.setProperty("--cpw", profW + "px");
    consoleEl.classList.toggle("console--list-collapsed", widths.list === 0);
    consoleEl.classList.toggle("console--profile-collapsed", widths.profile === 0);
    position();
  }
  var handles = {};
  function position() {
    var gap = 16, rect = consoleEl.getBoundingClientRect();
    if (handles.list) {
      var lw = widths.list === 0 ? 0 : (widths.list || DEFAULTS.list);
      handles.list.style.left = (lw + gap / 2) + "px";
    }
    if (handles.profile) {
      var pw = widths.profile === 0 ? 0 : (widths.profile || DEFAULTS.profile);
      handles.profile.style.left = (rect.width - pw - gap / 2) + "px";
    }
  }
  function makeHandle(which, title) {
    var h = document.createElement("div");
    h.className = "console-splitter console-splitter--" + which;
    h.title = title + "（拖动调整宽度，双击复位，拖到最小收起）";
    h.setAttribute("role", "separator");
    h.setAttribute("aria-orientation", "vertical");
    consoleEl.appendChild(h);
    handles[which] = h;
    h.addEventListener("pointerdown", function (ev) {
      ev.preventDefault();
      h.setPointerCapture(ev.pointerId);
      h.classList.add("dragging");
      document.body.classList.add("console-dragging");
      var rect = consoleEl.getBoundingClientRect();
      function move(e) {
        var w = which === "list"
          ? e.clientX - rect.left - 8
          : rect.right - e.clientX - 8;
        if (w < COLLAPSE_BELOW) widths[which] = 0;
        else widths[which] = Math.max(MIN, Math.min(MAX, Math.round(w)));
        apply();
      }
      function up() {
        h.classList.remove("dragging");
        document.body.classList.remove("console-dragging");
        h.removeEventListener("pointermove", move);
        h.removeEventListener("pointerup", up);
        save();
      }
      h.addEventListener("pointermove", move);
      h.addEventListener("pointerup", up);
    });
    h.addEventListener("dblclick", function () {
      delete widths[which];
      save(); apply();
    });
  }
  makeHandle("list", "列表区宽度");
  if (consoleEl.querySelector(".console-profile")) makeHandle("profile", "档案栏宽度");
  window.addEventListener("resize", position);
  apply();
})();
