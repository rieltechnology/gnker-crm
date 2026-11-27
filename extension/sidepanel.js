/* GNKER 采集助手 — side panel.
 *
 * Shows the CRM sourcing list in an iframe next to the page being browsed
 * (1688 included), so supplier links and cost prices can be pasted without
 * switching tabs. The CRM session cookie must already exist in this
 * browser (log into the CRM once); otherwise the iframe shows the login
 * page, which is also usable from here.
 */

(function () {
  "use strict";

  var frame = document.getElementById("frame");
  var empty = document.getElementById("empty");
  var openLink = document.getElementById("open-crm");

  chrome.storage.sync.get({ crmUrl: "" }, function (items) {
    var crmUrl = (items.crmUrl || "").replace(/\/+$/, "");
    if (!crmUrl) {
      frame.hidden = true;
      empty.hidden = false;
      return;
    }
    frame.src = crmUrl + "/sourcing";
    openLink.href = crmUrl + "/sourcing";
  });
})();
