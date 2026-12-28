/* Typeahead（工作台第5批）：公司/联系人/产品搜索下拉。
   渐进增强：原 <select data-typeahead="company|person|product">
   仍是唯一数据源（预选/预填/无 JS 全部照旧），JS 在其上方加
   搜索框，输入走 /api/typeahead，选中后写回 select 的值
   （选项不在原列表时补一个 option），提交字段名不变。 */
(function () {
  "use strict";
  var PLACEHOLDER = {
    company: "搜索公司名快速定位…",
    person: "搜索联系人姓名 / 邮箱…",
    product: "搜索产品名 / SKU…"
  };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;",
               '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function init(select) {
    if (select.dataset.typeaheadReady) return;
    select.dataset.typeaheadReady = "1";
    var kind = select.dataset.typeahead;
    var wrap = document.createElement("div");
    wrap.className = "typeahead";
    select.parentNode.insertBefore(wrap, select);
    var input = document.createElement("input");
    input.type = "search";
    input.className = "typeahead-input";
    input.placeholder = PLACEHOLDER[kind] || "搜索…";
    input.setAttribute("aria-label", input.placeholder);
    input.autocomplete = "off";
    var list = document.createElement("div");
    list.className = "typeahead-list";
    list.hidden = true;
    list.setAttribute("role", "listbox");
    wrap.appendChild(input);
    wrap.appendChild(list);
    wrap.appendChild(select);

    var items = [], idx = -1, timer = null, seq = 0;

    function close() { list.hidden = true; idx = -1; }
    function mark() {
      Array.prototype.forEach.call(list.children, function (el, i) {
        el.classList.toggle("active", i === idx);
        if (i === idx) el.scrollIntoView({ block: "nearest" });
      });
    }
    function pick(item) {
      if (!item) return;
      var found = null;
      Array.prototype.forEach.call(select.options, function (o) {
        if (o.value === String(item.id)) found = o;
      });
      if (!found) {
        found = document.createElement("option");
        found.value = String(item.id);
        found.textContent = item.label;
        select.appendChild(found);
      }
      select.value = String(item.id);
      select.dispatchEvent(new Event("change", { bubbles: true }));
      input.value = item.label;
      close();
    }
    function render() {
      if (!items.length) {
        list.innerHTML = '<div class="typeahead-empty">没有匹配项，可直接用下方下拉选择</div>';
      } else {
        list.innerHTML = items.map(function (item, i) {
          return '<button type="button" class="typeahead-item" role="option" data-i="' + i + '">' +
            "<span>" + esc(item.label) + "</span>" +
            (item.detail ? '<span class="typeahead-detail">' + esc(item.detail) + "</span>" : "") +
            "</button>";
        }).join("");
      }
      list.hidden = false;
      idx = items.length ? 0 : -1;
      mark();
    }
    input.addEventListener("input", function () {
      var q = input.value.trim();
      clearTimeout(timer);
      if (!q) { close(); return; }
      timer = setTimeout(function () {
        var mine = ++seq;
        fetch("/api/typeahead?kind=" + encodeURIComponent(kind) +
              "&q=" + encodeURIComponent(q))
          .then(function (r) { return r.json(); })
          .then(function (d) {
            if (mine !== seq) return;
            items = d.items || [];
            render();
          })
          .catch(function () { if (mine === seq) close(); });
      }, 180);
    });
    input.addEventListener("keydown", function (e) {
      if (list.hidden) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        idx = Math.max(0, Math.min(items.length - 1,
          idx + (e.key === "ArrowDown" ? 1 : -1)));
        mark();
      } else if (e.key === "Enter" && items[idx]) {
        e.preventDefault();
        pick(items[idx]);
      } else if (e.key === "Escape") {
        close();
      }
    });
    list.addEventListener("click", function (e) {
      var btn = e.target.closest(".typeahead-item");
      if (btn) pick(items[Number(btn.dataset.i)]);
    });
    document.addEventListener("click", function (e) {
      if (!wrap.contains(e.target)) close();
    });
  }

  function scan(root) {
    (root || document).querySelectorAll("select[data-typeahead]")
      .forEach(init);
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { scan(); });
  } else {
    scan();
  }
  /* 报价明细行是动态克隆的：新行出现时自动接入。 */
  if (window.MutationObserver) {
    new MutationObserver(function (muts) {
      muts.forEach(function (m) {
        m.addedNodes.forEach(function (n) {
          if (n.nodeType === 1) scan(n);
        });
      });
    }).observe(document.documentElement, { childList: true, subtree: true });
  }
})();
