/* GNKER 采集助手 — content script.
 *
 * Runs on marketplace product pages. Extracts title / price / currency /
 * images / URL (Open Graph first, then JSON-LD, then generic selectors)
 * and injects a floating "采到 CRM" button. The actual POST to the CRM
 * goes through the background worker (it holds the CRM URL + API token
 * and can request host permission for the CRM origin).
 */

(function () {
  "use strict";

  function metaContent(property) {
    var el = document.querySelector('meta[property="' + property + '"]') ||
      document.querySelector('meta[name="' + property + '"]');
    return el ? (el.getAttribute("content") || "").trim() : "";
  }

  function allMeta(property) {
    var out = [];
    document.querySelectorAll('meta[property="' + property + '"]').forEach(function (el) {
      var v = (el.getAttribute("content") || "").trim();
      if (v) out.push(v);
    });
    return out;
  }

  function jsonLdProduct() {
    var found = null;
    document.querySelectorAll('script[type="application/ld+json"]').forEach(function (el) {
      if (found) return;
      try {
        var data = JSON.parse(el.textContent || "");
        var items = Array.isArray(data) ? data : [data];
        items.forEach(function (item) {
          if (found || !item || typeof item !== "object") return;
          if (item["@type"] === "Product" || (Array.isArray(item["@graph"]) && item["@graph"].some(function (g) { return g["@type"] === "Product"; }))) {
            found = item["@type"] === "Product" ? item : item["@graph"].find(function (g) { return g["@type"] === "Product"; });
          }
        });
      } catch (e) { /* ignore malformed JSON-LD */ }
    });
    return found;
  }

  function parsePrice(text) {
    if (!text) return null;
    var m = String(text).replace(/,/g, "").match(/(\d+(?:\.\d{1,2})?)/);
    return m ? m[1] : null;
  }

  function extract() {
    var ld = jsonLdProduct();
    var title = metaContent("og:title") || (ld && ld.name) || (document.querySelector("h1") || {}).textContent || document.title;
    title = String(title || "").trim().replace(/\s+/g, " ");

    var price = metaContent("product:price:amount") || "";
    var currency = metaContent("product:price:currency") || "";
    if (ld && ld.offers) {
      var offer = Array.isArray(ld.offers) ? ld.offers[0] : ld.offers;
      if (offer) {
        if (!price && offer.price) price = String(offer.price);
        if (!currency && offer.priceCurrency) currency = String(offer.priceCurrency);
      }
    }
    if (!price) {
      var priceEl = document.querySelector('[itemprop="price"]') ||
        document.querySelector(".a-price .a-offscreen") ||
        document.querySelector('[data-testid="price"]');
      if (priceEl) price = parsePrice(priceEl.getAttribute("content") || priceEl.textContent) || "";
    }
    if (!currency) {
      var curEl = document.querySelector('[itemprop="priceCurrency"]');
      if (curEl) currency = (curEl.getAttribute("content") || curEl.textContent || "").trim();
    }

    var images = allMeta("og:image");
    if (!images.length && ld) {
      var li = ld.image;
      if (typeof li === "string") images = [li];
      else if (Array.isArray(li)) images = li.filter(function (x) { return typeof x === "string"; });
    }
    images = images.filter(function (u) { return u.indexOf("http") === 0; }).slice(0, 10);

    // Best-effort page SKU: Amazon ASIN, Walmart item id, eBay item id,
    // AliExpress product id, Etsy listing id, Mercado Libre item code,
    // Coupang product id, Fruugo product id, Allegro offer id, eMAG
    // product code. Empty is fine — the CRM generates one.
    var sku = "";
    var url = location.href;
    var m = url.match(/\/dp\/([A-Z0-9]{10})/) || url.match(/\/itm\/(\d+)/) ||
      url.match(/\/ip\/(\d+)/) || url.match(/item\/(\d+)\.html/) ||
      url.match(/\/listing\/(\d+)/) ||
      url.match(/\b(ML[A-Z]-?\d{6,})\b/) ||
      url.match(/\/vp\/products\/(\d+)/) ||
      url.match(/\/p-(\d+)\//) ||
      url.match(/\/oferta\/.*-(\d{8,})\b/) ||
      url.match(/\/pd\/([A-Z0-9]+)\//);
    if (m) sku = m[1];

    return {
      title: title,
      price: price || null,
      currency: (currency || "USD").toUpperCase().slice(0, 3),
      image_urls: images,
      url: url,
      sku: sku || undefined,
    };
  }

  function toast(message, ok) {
    var old = document.getElementById("gnker-collect-toast");
    if (old) old.remove();
    var el = document.createElement("div");
    el.id = "gnker-collect-toast";
    el.textContent = message;
    el.style.cssText = "position:fixed;right:16px;bottom:76px;z-index:2147483647;" +
      "background:" + (ok === false ? "#b91c1c" : "#0f766e") + ";color:#fff;" +
      "padding:10px 14px;border-radius:10px;font-size:14px;max-width:340px;" +
      "box-shadow:0 4px 16px rgba(0,0,0,.25);font-family:system-ui,sans-serif;";
    document.body.appendChild(el);
    setTimeout(function () { el.remove(); }, 5000);
  }

  function collect() {
    var data = extract();
    if (!data.title) {
      toast("这个页面没找到商品信息。", false);
      return;
    }
    chrome.runtime.sendMessage({ type: "collect", data: data }, function (resp) {
      if (chrome.runtime.lastError) {
        toast("采集失败：" + chrome.runtime.lastError.message, false);
        return;
      }
      if (!resp || !resp.ok) {
        toast("采集失败：" + ((resp && resp.error) || "未知错误"), false);
        return;
      }
      if (resp.existing) {
        toast("这件商品已经采过（SKU " + resp.sku + "）。");
      } else {
        toast("已采到 CRM：SKU " + resp.sku + "。");
      }
    });
  }

  function injectButton() {
    if (document.getElementById("gnker-collect-btn")) return;
    var btn = document.createElement("button");
    btn.id = "gnker-collect-btn";
    btn.type = "button";
    btn.textContent = "采到 CRM";
    btn.title = "把这件商品采到 gnker-crm 货源采集";
    btn.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;" +
      "background:#4f46e5;color:#fff;border:0;border-radius:999px;" +
      "padding:12px 20px;font-size:15px;font-weight:600;cursor:pointer;" +
      "box-shadow:0 4px 16px rgba(79,70,229,.45);font-family:system-ui,sans-serif;";
    btn.addEventListener("click", collect);
    document.body.appendChild(btn);
  }

  chrome.runtime.onMessage.addListener(function (msg) {
    if (msg && msg.type === "collect-now") collect();
  });

  if (document.body) injectButton();
  else document.addEventListener("DOMContentLoaded", injectButton);
})();
