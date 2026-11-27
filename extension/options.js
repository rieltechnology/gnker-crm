/* GNKER 采集助手 — options page.
 *
 * Saves the CRM URL + API token to chrome.storage.sync. On save it asks
 * Chrome for host permission for the CRM origin (needed for the
 * background worker's fetch), then tests the connection via
 * GET /api/collect/ping.
 */

(function () {
  "use strict";

  var crmInput = document.getElementById("crm-url");
  var tokenInput = document.getElementById("token");
  var statusEl = document.getElementById("status");

  function setStatus(text, ok) {
    statusEl.textContent = text;
    statusEl.style.color = ok === false ? "#b91c1c" : "#0f766e";
  }

  chrome.storage.sync.get({ crmUrl: "", token: "" }, function (items) {
    crmInput.value = items.crmUrl || "";
    tokenInput.value = items.token || "";
  });

  function originOf(url) {
    try {
      return new URL(url).origin;
    } catch (e) {
      return "";
    }
  }

  function testConnection() {
    setStatus("正在测试连接…");
    chrome.runtime.sendMessage({ type: "test-connection" }, function (resp) {
      if (chrome.runtime.lastError) {
        setStatus("测试失败：" + chrome.runtime.lastError.message, false);
        return;
      }
      if (resp && resp.ok) {
        setStatus("连接成功" + (resp.user ? "（账号 " + resp.user + "）" : "") + "。");
      } else {
        setStatus("连接失败：" + ((resp && resp.error) || "未知错误"), false);
      }
    });
  }

  document.getElementById("save").addEventListener("click", function () {
    var crmUrl = crmInput.value.trim().replace(/\/+$/, "");
    var token = tokenInput.value.trim();
    if (!crmUrl || !token) {
      setStatus("请先填 CRM 地址和 API 令牌。", false);
      return;
    }
    var origin = originOf(crmUrl);
    if (!origin) {
      setStatus("CRM 地址格式不对。", false);
      return;
    }
    chrome.storage.sync.set({ crmUrl: crmUrl, token: token }, function () {
      // Ask for host permission for the CRM origin so the background
      // worker may fetch it. If the user declines, the side panel still
      // works (iframe), but one-click collect will fail.
      chrome.permissions.request({ origins: [origin + "/*"] }, function (granted) {
        if (!granted) {
          setStatus("已保存，但未授予 CRM 地址的访问权限，一键采集会失败。", false);
          return;
        }
        setStatus("已保存。");
        testConnection();
      });
    });
  });

  document.getElementById("test").addEventListener("click", testConnection);
})();
