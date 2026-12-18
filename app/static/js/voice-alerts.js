/* Workbench voice alerts: poll unread counts, beep + speak zh-CN.
 *
 * Browser autoplay rules: sound only works after the user has
 * interacted with the page once. The toggle note says so
 * (「点击页面后生效」); we never pretend it sounds unconditionally.
 * Toggle state persists in localStorage (default on). The first
 * poll only sets the baseline — existing unread never announces.
 * One announcement per increase batch, throttled to 60s.
 */
(function () {
  "use strict";
  var KEY = "gnker-voice-alerts";
  var POLL_MS = 25000;
  var THROTTLE_MS = 60000;
  var enabled = true;
  try {
    enabled = localStorage.getItem(KEY) !== "off";
  } catch (e) { /* storage unavailable: default on */ }
  var unlocked = false;
  var baseline = null;
  var lastSpokenAt = 0;

  function markUnlocked() { unlocked = true; }
  document.addEventListener("pointerdown", markUnlocked, { once: true });
  document.addEventListener("keydown", markUnlocked, { once: true });

  function renderToggle() {
    var btn = document.getElementById("voice-alerts-toggle");
    if (!btn) return;
    btn.textContent = enabled ? "语音提醒：开" : "语音提醒：关";
    btn.setAttribute("aria-pressed", enabled ? "true" : "false");
  }

  function beep() {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      var ctx = new Ctx();
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.frequency.value = 880;
      gain.gain.value = 0.08;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.25);
    } catch (e) { /* sound is best-effort */ }
  }

  function speak(text) {
    if (!enabled || !unlocked || !text) return;
    var now = Date.now();
    if (now - lastSpokenAt < THROTTLE_MS) return;
    lastSpokenAt = now;
    beep();
    try {
      var utter = new SpeechSynthesisUtterance(text);
      utter.lang = "zh-CN";
      utter.rate = 1;
      window.speechSynthesis.speak(utter);
    } catch (e) { /* speech is best-effort */ }
  }

  function announce(prev, next) {
    var parts = [];
    if (next.web_chat_unread > prev.web_chat_unread) {
      parts.push(
        "有新的网站聊天" +
        (next.latest_chat_lang && next.latest_chat_lang !== "未知语言"
          ? "，" + next.latest_chat_lang + "客户" : "")
      );
    }
    if (next.mail_unread > prev.mail_unread) {
      parts.push(
        "有新邮件" +
        (next.latest_mail_lang && next.latest_mail_lang !== "未知语言"
          ? "，" + next.latest_mail_lang : "")
      );
    }
    if (parts.length) speak(parts.join("；"));
  }

  function poll() {
    fetch("/api/workbench/unread-counts", {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        if (baseline === null) {
          baseline = data;
          return;
        }
        announce(baseline, data);
        baseline = data;
      })
      .catch(function () { /* next poll retries */ });
  }

  var btn = document.getElementById("voice-alerts-toggle");
  if (btn) {
    btn.addEventListener("click", function () {
      enabled = !enabled;
      unlocked = true;
      try { localStorage.setItem(KEY, enabled ? "on" : "off"); } catch (e) {}
      renderToggle();
      if (enabled) speak("语音提醒已开启");
    });
  }
  renderToggle();
  poll();
  setInterval(poll, POLL_MS);
})();
