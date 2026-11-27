/* Pricing calculator wiring for the sourcing edit page.

Buttons per platform row:
- "算建议价": forward calc (cost + target margin -> price), fills the price
  input and shows the breakdown.
- "按现价算利润": backward calc (price -> breakdown).
Both call GET /api/pricing/calc (session cookie auth, same as the page).
*/

(function () {
  function val(id) {
    var el = document.getElementById(id);
    return el ? el.value : "";
  }

  function showResult(platform, data) {
    var key = platform.toLowerCase();
    var box = document.getElementById("calc-" + key);
    if (!box) return;
    if (data.error) {
      box.innerHTML = '<span style="color:#b91c1c">' + data.error + "</span>";
      return;
    }
    var html =
      "售价 " + data.currency + " " + data.price.toFixed(2) +
      " · 成本 " + data.cost.toFixed(2) +
      " · 佣金 " + data.commission.toFixed(2) + "（" + data.commission_pct + "%）" +
      " · 交易费 " + data.transaction_fee.toFixed(2) +
      " · 履约 " + data.fulfillment_fee.toFixed(2) +
      " · 运费 " + data.shipping.toFixed(2) +
      " · 净利润 " + data.net_profit.toFixed(2);
    if (data.margin_pct !== null && data.margin_pct !== undefined) {
      html += "（" + data.margin_pct + "%）";
    }
    (data.warnings || []).forEach(function (w) {
      html += '<br><span class="text-muted">· ' + w + "</span>";
    });
    box.innerHTML = html;
  }

  function callCalc(platform, mode) {
    var key = platform.toLowerCase();
    var cost = val("cost-price");
    if (!cost) {
      showResult(platform, { error: "请先填采购成本价。" });
      return;
    }
    var params = new URLSearchParams({
      cost: cost,
      cost_currency: val("cost-currency") || "USD",
      platform: platform,
      category: (document.querySelector('input[name="category"]') || {}).value || "",
      fulfillment: val("pf-" + key + "-fulfillment"),
      shipping: val("pf-" + key + "-shipping") || "0",
      target_currency: val("pf-" + key + "-currency") || "USD",
    });
    var fx = val("pf-" + key + "-fx");
    if (fx) params.set("fx_rate", fx);
    if (mode === "forward") {
      params.set("target_margin", val("pf-" + key + "-margin") || "30");
    } else {
      var price = val("pf-" + key + "-price");
      if (!price) {
        showResult(platform, { error: "请先填售价。" });
        return;
      }
      params.set("price", price);
    }
    fetch("/api/pricing/calc?" + params.toString())
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (mode === "forward" && !data.error) {
          var priceInput = document.getElementById("pf-" + key + "-price");
          if (priceInput) priceInput.value = data.price.toFixed(2);
        }
        showResult(platform, data);
      })
      .catch(function () {
        showResult(platform, { error: "计算请求失败，请重试。" });
      });
  }

  document.querySelectorAll(".suggest-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      callCalc(btn.getAttribute("data-platform"), "forward");
    });
  });
  document.querySelectorAll(".profit-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      callCalc(btn.getAttribute("data-platform"), "backward");
    });
  });
})();
