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
Your name, Business email, WhatsApp (optional), Product, Quantity,
Customization / OEM notes (optional).

Success message (EN): "Thank you. Your request has been received and
will be reviewed; approved requests receive a quotation automatically."

## Embed HTML/JS

Replace `REPLACE_WITH_WEBSITE_TOKEN` with the website API token (same
token family as the inquiry form; create a dedicated one in
工作台 → API 令牌 named `website-quote-request` if preferred) and set
`product_slug` per product page (e.g. `k400`).

```html
<form id="gnker-quote-form">
  <h3>Get a Quote</h3>
  <p>Submit for review — approved requests receive a quotation automatically.</p>
  <input name="company" placeholder="Company" required>
  <input name="country" placeholder="Country" required>
  <input name="name" placeholder="Your name" required>
  <input name="email" type="email" placeholder="Business email" required>
  <input name="whatsapp" placeholder="WhatsApp (optional)">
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
    data.product_slug = "k400"; // <-- per product page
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
email, whatsapp, product_slug (or product_name), quantity,
customization, source_page, _honey. Response 201
`{quoteRequestId, status, duplicate, message}`; duplicate = same
email + product within 7 days (no second request created).
