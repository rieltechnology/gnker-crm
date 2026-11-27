/* GNKER 采集助手 — background service worker.
 *
 * Holds the CRM URL + API token (chrome.storage.sync) and does the POST
 * to the CRM, because the content script cannot know the user's CRM
 * origin in advance. The CRM origin's host permission is requested when
 * the user saves settings (see options.js).
 */

chrome.runtime.onInstalled.addListener(function () {
  chrome.contextMenus.create({
    id: "gnker-collect",
    title: "采集此商品到 CRM",
    contexts: ["page"],
  });
});

chrome.contextMenus.onClicked.addListener(function (info, tab) {
  if (info.menuItemId === "gnker-collect" && tab && tab.id) {
    chrome.tabs.sendMessage(tab.id, { type: "collect-now" });
  }
});

function getSettings() {
  return chrome.storage.sync.get({ crmUrl: "", token: "" });
}

function crmOrigin(crmUrl) {
  try {
    return new URL(crmUrl).origin;
  } catch (e) {
    return "";
  }
}

chrome.runtime.onMessage.addListener(function (msg, sender, sendResponse) {
  if (msg && msg.type === "collect") {
    (async function () {
      var settings = await getSettings();
      var crmUrl = (settings.crmUrl || "").replace(/\/+$/, "");
      var token = settings.token || "";
      if (!crmUrl || !token) {
        sendResponse({ ok: false, error: "请先在插件设置里填 CRM 地址和 API 令牌。" });
        return;
      }
      try {
        var resp = await fetch(crmUrl + "/api/sourcing/collect", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Api-Token": token,
          },
          body: JSON.stringify(msg.data || {}),
        });
        var body = await resp.json().catch(function () { return {}; });
        if (!resp.ok) {
          sendResponse({ ok: false, error: body.error || ("HTTP " + resp.status) });
          return;
        }
        sendResponse({ ok: true, sku: body.sku, existing: !!body.existing });
      } catch (e) {
        sendResponse({ ok: false, error: String(e && e.message || e) });
      }
    })();
    return true; // async response
  }
  if (msg && msg.type === "open-side-panel") {
    (async function () {
      try {
        var win = await chrome.windows.getCurrent();
        await chrome.sidePanel.open({ windowId: win.id });
        sendResponse({ ok: true });
      } catch (e) {
        sendResponse({ ok: false, error: String(e && e.message || e) });
      }
    })();
    return true;
  }
  if (msg && msg.type === "test-connection") {
    (async function () {
      var settings = await getSettings();
      var crmUrl = (settings.crmUrl || "").replace(/\/+$/, "");
      var token = settings.token || "";
      if (!crmUrl || !token) {
        sendResponse({ ok: false, error: "请先填 CRM 地址和 API 令牌。" });
        return;
      }
      try {
        var resp = await fetch(crmUrl + "/api/collect/ping", {
          headers: { "X-Api-Token": token },
        });
        var body = await resp.json().catch(function () { return {}; });
        if (!resp.ok) {
          sendResponse({ ok: false, error: body.error || ("HTTP " + resp.status) });
          return;
        }
        sendResponse({ ok: true, user: body.user || "" });
      } catch (e) {
        sendResponse({ ok: false, error: String(e && e.message || e) });
      }
    })();
    return true;
  }
});
