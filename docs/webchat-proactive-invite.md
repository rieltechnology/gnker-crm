# Website chat proactive invite — widget snippet (not installed)

Delivered 2026-12-22 with the web-chat console batch. **Do not paste
into gnker.com until William approves** — this file is code + copy
only. It layers on the existing chat widget: after a visitor dwells
45s on a product page, show a product-specific prompt bubble;
dismissing hides it for 7 days (localStorage). Clicking opens the
existing widget (which already asks for email / hands off to human
under the existing guardrails — no prices, no cert claims).

## Copy (product name filled from the page H1 / data attribute)

- EN: "Questions about the {product}? MOQ starts from 10 units — ask
  us about OEM/ODM options."
- DE: "Fragen zum {product}? MOQ ab 10 Stück — fragen Sie uns zu
  OEM/ODM."
- FR: "Des questions sur le {product} ? MOQ dès 10 pièces —
  demandez nos options OEM/ODM."
- ES: "¿Preguntas sobre {product}? MOQ desde 10 unidades —
  consúltenos sobre OEM/ODM."
- IT: "Domande su {product}? MOQ da 10 pezzi — chiedeteci le
  opzioni OEM/ODM."
- PT: "Perguntas sobre {product}? MOQ a partir de 10 unidades —
  fale connosco sobre OEM/ODM."
- AR: "أسئلة حول {product}؟ الحد الأدنى للطلب 10 قطع — اسألنا عن
  خيارات OEM/ODM."

## Snippet (paste after the existing widget loader)

```html
<script>
(function () {
  var KEY = "gnker_chat_invite_dismissed_until";
  try {
    if (Date.now() < (+localStorage.getItem(KEY) || 0)) return;
  } catch (e) {}
  // Product pages only: adjust the selector to the live theme.
  var h1 = document.querySelector("h1");
  var isProduct = /\/product|\/remote|\/all-in-one|k400|k500|k801/i
    .test(location.pathname);
  if (!h1 || !isProduct) return;
  var product = (h1.textContent || "").trim().slice(0, 60);
  var lang = (document.documentElement.lang || "en").slice(0, 2);
  var copy = {
    en: "Questions about the {p}? MOQ starts from 10 units — ask us about OEM/ODM options.",
    de: "Fragen zum {p}? MOQ ab 10 Stück — fragen Sie uns zu OEM/ODM.",
    fr: "Des questions sur le {p} ? MOQ dès 10 pièces — demandez nos options OEM/ODM.",
    es: "¿Preguntas sobre {p}? MOQ desde 10 unidades — consúltenos sobre OEM/ODM.",
    it: "Domande su {p}? MOQ da 10 pezzi — chiedeteci le opzioni OEM/ODM.",
    pt: "Perguntas sobre {p}? MOQ a partir de 10 unidades — fale connosco sobre OEM/ODM.",
    ar: "أسئلة حول {p}؟ الحد الأدنى للطلب 10 قطع — اسألنا عن خيارات OEM/ODM."
  };
  setTimeout(function () {
    if (document.querySelector(".gnker-chat-open")) return;
    var bubble = document.createElement("div");
    bubble.setAttribute("role", "button");
    bubble.style.cssText =
      "position:fixed;right:20px;bottom:96px;max-width:280px;" +
      "background:#fff;color:#111;border:1px solid #ddd;" +
      "border-radius:14px;padding:12px 36px 12px 14px;" +
      "box-shadow:0 8px 28px rgba(0,0,0,.16);cursor:pointer;" +
      "font:14px/1.45 system-ui,sans-serif;z-index:9998";
    bubble.textContent = (copy[lang] || copy.en).replace("{p}", product);
    var close = document.createElement("span");
    close.textContent = "×";
    close.style.cssText =
      "position:absolute;top:4px;right:10px;font-size:18px;color:#888";
    close.addEventListener("click", function (ev) {
      ev.stopPropagation();
      try {
        localStorage.setItem(KEY, String(Date.now() + 7 * 864e5));
      } catch (e) {}
      bubble.remove();
    });
    bubble.appendChild(close);
    bubble.addEventListener("click", function () {
      bubble.remove();
      // Open the existing widget: adjust to its real trigger.
      var btn = document.querySelector(
        "[data-gnker-chat-toggle], .gnker-chat-launcher");
      if (btn) btn.click();
    });
    document.body.appendChild(bubble);
  }, 45000); // dwell 45s
})();
</script>
```

Notes: 45s dwell, 7-day dismiss memory, product pages only, seven
languages. Before installing, confirm the widget's real open-trigger
selector and `.gnker-chat-open` class on gnker.com, and clear WP
Super Cache + Autoptimize after the edit, verifying the plain page.
