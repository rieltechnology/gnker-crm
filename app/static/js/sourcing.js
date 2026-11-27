/* Sourcing pages:
   - Copy buttons: copy a supplier link to the clipboard.
   - "抓取标题/图片": ask /api/sourcing/fetch-og for the pasted source URL
     and prefill the title / image fields. A failure is normal (many
     marketplaces block bots) and just leaves the fields for manual entry. */

(function () {
  function copyText(text, btn) {
    function done() {
      var original = btn.textContent;
      btn.textContent = "已复制";
      setTimeout(function () { btn.textContent = original; }, 1500);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () { fallback(); });
    } else {
      fallback();
    }
    function fallback() {
      var ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); done(); } catch (e) { /* ignore */ }
      document.body.removeChild(ta);
    }
  }

  document.querySelectorAll(".copy-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      copyText(btn.dataset.copy || "", btn);
    });
  });

  var fetchBtn = document.getElementById("fetch-og-btn");
  if (fetchBtn) {
    fetchBtn.addEventListener("click", function () {
      var urlInput = document.getElementById("source-url");
      var hint = document.getElementById("fetch-og-hint");
      var url = urlInput ? urlInput.value.trim() : "";
      if (!url) {
        if (hint) hint.textContent = "请先粘贴来源商品链接。";
        return;
      }
      fetchBtn.disabled = true;
      fetchBtn.textContent = "抓取中…";
      fetch("/api/sourcing/fetch-og?url=" + encodeURIComponent(url))
        .then(function (r) { return r.json(); })
        .then(function (data) {
          var titleInput = document.getElementById("title-input");
          var imgInput = document.getElementById("image-urls-input");
          var filled = [];
          if (data.title && titleInput && !titleInput.value) {
            titleInput.value = data.title;
            filled.push("标题");
          }
          if (data.image && imgInput && !imgInput.value) {
            imgInput.value = data.image;
            filled.push("主图");
          }
          if (hint) {
            hint.textContent = filled.length
              ? "已填入：" + filled.join("、") + "。请核对后再保存。"
              : "没能从该页读到标题或图片（该平台可能屏蔽了抓取），请手动填写标题和图片链接。";
          }
        })
        .catch(function () {
          if (hint) hint.textContent = "抓取失败，请手动填写标题和图片链接。";
        })
        .finally(function () {
          fetchBtn.disabled = false;
          fetchBtn.textContent = "抓取标题/图片";
        });
    });
  }
})();
