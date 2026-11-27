/* GNKER 采集助手 — popup. */

(function () {
  "use strict";

  var statusEl = document.getElementById("status");
  var crmLine = document.getElementById("crm-line");
  var crmUrl = "";

  function setStatus(text, ok) {
    statusEl.textContent = text;
    statusEl.style.color = ok === false ? "#b91c1c" : "#0f766e";
  }

  chrome.storage.sync.get({ crmUrl: "", token: "" }, function (items) {
    crmUrl = (items.crmUrl || "").replace(/\/+$/, "");
    if (crmUrl) {
      crmLine.textContent = "CRM：" + crmUrl;
      if (!items.token) setStatus("未填 API 令牌，请先去设置里填。", false);
    }
  });

  document.getElementById("collect-now").addEventListener("click", function () {
    chrome.tabs.query({ active: true, currentWindow: true }, function (tabs) {
      if (!tabs[0] || !tabs[0].id) {
        setStatus("没有可采集的标签页。", false);
        return;
      }
      chrome.tabs.sendMessage(tabs[0].id, { type: "collect-now" }, function () {
        if (chrome.runtime.lastError) {
          setStatus("这个页面没有采集按钮（仅支持 Walmart / 亚马逊 / Lazada / OZON / eBay / Shopee / 速卖通商品页）。", false);
          return;
        }
        setStatus("已发送采集请求，看页面右下角提示。");
        window.close();
      });
    });
  });

  document.getElementById("open-panel").addEventListener("click", function () {
    chrome.runtime.sendMessage({ type: "open-side-panel" }, function (resp) {
      if (chrome.runtime.lastError || !resp || !resp.ok) {
        setStatus("打不开侧边栏：" + ((resp && resp.error) || "请先在扩展设置里保存 CRM 地址。"), false);
        return;
      }
      window.close();
    });
  });

  document.getElementById("open-crm").addEventListener("click", function () {
    if (!crmUrl) {
      setStatus("请先在设置里填 CRM 地址。", false);
      return;
    }
    chrome.tabs.create({ url: crmUrl + "/sourcing" });
    window.close();
  });

  document.getElementById("open-options").addEventListener("click", function () {
    chrome.runtime.openOptionsPage();
  });
})();
