// Mail local attachments + draft preservation.
// Chips list picked files (removable via DataTransfer), client-side
// size check mirrors server limits, draft text saved to
// sessionStorage so a failed send never loses typed content.
(function () {
  var MAX_FILES = 10, MAX_EACH = 10 * 1024 * 1024, MAX_TOTAL = 20 * 1024 * 1024;
  function fmt(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(1) + " MB";
  }
  document.querySelectorAll("form[data-mail-draft]").forEach(function (form) {
    var key = "mail-draft:" + form.getAttribute("data-mail-draft");
    var fields = form.querySelectorAll("input[name=to], input[name=cc], input[name=subject], textarea[name=body]");
    try {
      var saved = JSON.parse(sessionStorage.getItem(key) || "null");
      if (saved) fields.forEach(function (f) {
        if (saved[f.name] && !f.value) f.value = saved[f.name];
        else if (saved[f.name] && f.name === "body") f.value = saved[f.name];
      });
    } catch (e) {}
    function save() {
      var data = {};
      fields.forEach(function (f) { data[f.name] = f.value; });
      try { sessionStorage.setItem(key, JSON.stringify(data)); } catch (e) {}
    }
    fields.forEach(function (f) { f.addEventListener("input", save); });

    var input = form.querySelector("input[type=file][name=files]");
    var list = form.querySelector(".mail-attach-list");
    function render() {
      if (!input || !list) return;
      list.innerHTML = "";
      Array.prototype.forEach.call(input.files, function (file, i) {
        var chip = document.createElement("span");
        chip.className = "mail-attach-chip";
        chip.textContent = file.name + " · " + fmt(file.size);
        var btn = document.createElement("button");
        btn.type = "button"; btn.textContent = "×"; btn.title = "移除附件";
        btn.addEventListener("click", function () {
          var dt = new DataTransfer();
          Array.prototype.forEach.call(input.files, function (f, j) {
            if (j !== i) dt.items.add(f);
          });
          input.files = dt.files; render();
        });
        chip.appendChild(btn); list.appendChild(chip);
      });
    }
    if (input) input.addEventListener("change", render);
    form.addEventListener("submit", function (e) {
      save();
      if (!input || !input.files.length) return;
      var total = 0, bad = "";
      if (input.files.length > MAX_FILES) bad = "最多 10 个附件";
      Array.prototype.forEach.call(input.files, function (f) {
        total += f.size;
        if (f.size > MAX_EACH) bad = "单个附件不超过 10MB：" + f.name;
      });
      if (total > MAX_TOTAL) bad = "附件合计不超过 20MB";
      if (bad) {
        e.preventDefault();
        if (window.showToast) showToast(bad + "。草稿已保留。", true);
        else alert(bad);
      }
    });
  });
})();
