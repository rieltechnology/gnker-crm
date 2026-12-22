# Website "Get a Quote" form — embed snippet (审核报价）

For gnker.com product pages. NOT yet installed on gnker.com — owner
reviews the form first, then it goes in as a separate WordPress step.

The form posts to the workbench review queue. Page copy must state
quotes are issued **after review**: approved requests receive a
quotation automatically (only when a price tier is on file; otherwise
the customer gets an "approved, being prepared" email and the owner
prices manually — no price is ever invented).

## Copy (7 languages)

| Lang | Heading | Review note | Button |
|---|---|---|---|
| EN | Get a Quote | Submit for review — approved requests receive a quotation automatically. | Submit for review |
| DE | Angebot anfordern | Zur Prüfung einreichen — genehmigte Anfragen erhalten automatisch ein Angebot. | Zur Prüfung senden |
| FR | Demander un devis | Soumettez pour examen — les demandes approuvées reçoivent automatiquement un devis. | Soumettre pour examen |
| ES | Solicitar cotización | Enviar para revisión: las solicitudes aprobadas reciben una cotización automáticamente. | Enviar para revisión |
| IT | Richiedi un preventivo | Invia per revisione: le richieste approvate ricevono automaticamente un preventivo. | Invia per revisione |
| PT | Pedir orçamento | Envie para análise — pedidos aprovados recebem um orçamento automaticamente. | Enviar para análise |
| AR | طلب عرض سعر | أرسل للمراجعة — الطلبات المعتمدة تتلقى عرض سعر تلقائيًا. | إرسال للمراجعة |

Field labels (EN; translate per language page): Company, Country,
Your name, Business email, WhatsApp (optional), Model, Quantity,
Customization / OEM notes (optional).

## Exact model selector (required — do not use the page/series slug)

AIO series share one page slug (Prime Slim 24 and 27 both live on
`prime-slim`). The form MUST let the customer pick the exact model and
send its exact slug (`prime-slim-27`); a series slug (`prime-slim`)
never matches a price tier and goes to manual pricing. Selector label
per language: EN "Select model", DE "Modell wählen", FR "Choisir le
modèle", ES "Seleccionar modelo", IT "Seleziona modello",
PT "Selecionar modelo", AR "اختر الطراز". Grouped options (values are
exact slugs; keep in sync with 工作台 → 设置 → 价格表 → Exact 型号注册表）:

```html
<select name="product_slug" required>
  <option value="">Select model</option>
  <optgroup label="Presentation Remotes">
    <option value="k400">K400</option>
    <option value="k500">K500</option>
    <option value="k801">K801</option>
    <option value="rf039">RF039</option>
  </optgroup>
  <optgroup label="Prime Slim">
    <option value="prime-slim-24">Prime Slim 24</option>
    <option value="prime-slim-27">Prime Slim 27</option>
  </optgroup>
  <optgroup label="Prime Studio">
    <option value="prime-studio-24">Prime Studio 24</option>
    <option value="prime-studio-27">Prime Studio 27</option>
  </optgroup>
  <optgroup label="Prime Pro">
    <option value="prime-pro-24">Prime Pro 24</option>
    <option value="prime-pro-27">Prime Pro 27</option>
  </optgroup>
  <optgroup label="Core">
    <option value="core-24">Core 24</option>
    <option value="core-27">Core 27</option>
    <option value="core-30">Core 30</option>
  </optgroup>
  <optgroup label="Core Home">
    <option value="core-home-22">Core Home 22</option>
    <option value="core-home-24">Core Home 24</option>
  </optgroup>
  <optgroup label="Core Business">
    <option value="core-business-22">Core Business 22</option>
    <option value="core-business-24">Core Business 24</option>
  </optgroup>
  <optgroup label="Go">
    <option value="go-22">Go 22</option>
    <option value="go-24">Go 24</option>
  </optgroup>
</select>
```

On a series page, preselect nothing (customer must choose the size);
on a remote page the single exact model may be preselected.

The dropdown populates itself from the registry — new products appear
automatically after the workbench hourly product sync, no form edit
needed (static options above are the no-JS fallback):

```js
fetch("https://crm.gnker.com/api/quote-models")
  .then(function (r) { return r.json(); })
  .then(function (data) {
    var sel = document.querySelector('#gnker-quote-form select[name="product_slug"]');
    if (!sel || !data.groups) return;
    var first = sel.options[0];
    sel.innerHTML = ""; sel.appendChild(first);
    data.groups.forEach(function (g) {
      var og = document.createElement("optgroup"); og.label = g.series;
      g.models.forEach(function (m) {
        var o = document.createElement("option");
        o.value = m.slug; o.textContent = m.name; og.appendChild(o);
      });
      sel.appendChild(og);
    });
  }).catch(function () { /* keep static fallback options */ });
```

Success message (EN): "Thank you. Your request has been received and
will be reviewed; approved requests receive a quotation automatically."

## Embed HTML/JS

Replace `REPLACE_WITH_WEBSITE_TOKEN` with the website API token (same
token family as the inquiry form; create a dedicated one in
工作台 → API 令牌 named `website-quote-request` if preferred). The
exact-model `<select>` above goes inside the form; never hardcode a
series slug as `product_slug`.

```html
<form id="gnker-quote-form">
  <h3>Get a Quote</h3>
  <p>Submit for review — approved requests receive a quotation automatically.</p>
  <input name="company" placeholder="Company" required>
  <input name="country" placeholder="Country" required>
  <input name="name" placeholder="Your name" required>
  <input name="email" type="email" placeholder="Business email" required>
  <input name="whatsapp" placeholder="WhatsApp (optional)">
  <!-- exact-model <select name="product_slug"> from the section above -->
  <input name="quantity" type="number" min="1" placeholder="Quantity" required>
  <textarea name="customization" placeholder="Customization / OEM notes (optional)"></textarea>
  <!-- honeypot: keep hidden, bots fill it -->
  <input name="_honey" style="display:none" tabindex="-1" autocomplete="off">
  <button type="submit">Submit for review</button>
  <p class="gnker-quote-msg" role="status"></p>
</form>
<script>
(function () {
  var form = document.getElementById("gnker-quote-form");
  if (!form) return;
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var msg = form.querySelector(".gnker-quote-msg");
    var data = Object.fromEntries(new FormData(form).entries());
    data.source_page = window.location.href;
    msg.textContent = "Sending…";
    fetch("https://crm.gnker.com/api/quote-requests", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Api-Token": "REPLACE_WITH_WEBSITE_TOKEN"
      },
      body: JSON.stringify(data)
    }).then(function (r) { return r.json().then(function (j) { return [r.ok, j]; }); })
      .then(function (pair) {
        msg.textContent = pair[0]
          ? "Thank you. Your request has been received and will be reviewed; approved requests receive a quotation automatically."
          : "Sorry, something went wrong. Please email sales@gnker.com.";
        if (pair[0]) form.reset();
      })
      .catch(function () {
        msg.textContent = "Sorry, something went wrong. Please email sales@gnker.com.";
      });
  });
})();
</script>
```

API: `POST https://crm.gnker.com/api/quote-requests`, header
`X-Api-Token`, JSON or form body. Fields: company, country, name,
email, whatsapp, product_slug (EXACT model slug, e.g. prime-slim-27; series slugs never auto-price), quantity,
customization, source_page, _honey. Response 201
`{quoteRequestId, status, duplicate, message}`; duplicate = same
email + product within 7 days (no second request created).
