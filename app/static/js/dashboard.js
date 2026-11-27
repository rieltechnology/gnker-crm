/* Workbench dashboard: load /api/dashboard/summary and render KPI cards,
   a trend line chart, a stage donut and the recent-opportunities table.
   When the database is empty the charts render an honest empty state
   (placeholder trend, empty donut) instead of fake numbers. */

(function () {
  var TREND_LABELS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var STAGE_COLORS = ["#4f46e5", "#0f766e", "#0ea5e9", "#f59e0b", "#8b5cf6", "#22c55e", "#ef4444"];

  function setText(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function renderTrend() {
    var ctx = document.getElementById("trendChart");
    if (!ctx || typeof Chart === "undefined") return;
    new Chart(ctx, {
      type: "line",
      data: {
        labels: TREND_LABELS,
        datasets: [{
          label: "新增商机",
          data: new Array(12).fill(0),
          borderColor: "#4f46e5",
          backgroundColor: "rgba(79, 70, 229, 0.08)",
          fill: true,
          tension: 0.4,
          pointRadius: 0
        }]
      },
      options: {
        responsive: true,
        plugins: { legend: { display: false } },
        scales: { y: { beginAtZero: true, ticks: { precision: 0 } } }
      }
    });
  }

  function renderStages(byStage) {
    var ctx = document.getElementById("stageChart");
    if (!ctx || typeof Chart === "undefined") return;
    var labels = Object.keys(byStage);
    var values = Object.values(byStage);
    if (labels.length === 0) {
      labels = ["暂无数据"];
      values = [1];
    }
    new Chart(ctx, {
      type: "doughnut",
      data: {
        labels: labels,
        datasets: [{
          data: values,
          backgroundColor: labels[0] === "暂无数据" ? ["#e5e7eb"] : STAGE_COLORS,
          borderWidth: 0
        }]
      },
      options: {
        responsive: true,
        cutout: "68%",
        plugins: { legend: { position: "bottom" } }
      }
    });
  }

  function renderRecent(list) {
    var body = document.getElementById("recent-body");
    var count = document.getElementById("recent-count");
    if (!body) return;
    if (count) count.textContent = list.length ? list.length + " 条" : "";
    if (list.length === 0) {
      body.innerHTML = '<tr><td colspan="3" class="empty">暂无数据</td></tr>';
      return;
    }
    body.innerHTML = list.map(function (o) {
      var amount = o.amount !== null && o.amount !== undefined
        ? o.currency + " " + Number(o.amount).toLocaleString() : "—";
      return "<tr><td>" + o.title + "</td>"
        + '<td><span class="stage-pill">' + o.stage + "</span></td>"
        + "<td>" + amount + "</td></tr>";
    }).join("");
  }

  fetch("/api/dashboard/summary")
    .then(function (r) { return r.json(); })
    .then(function (data) {
      var kpis = data.kpis || {};
      setText("kpi-companies", kpis.companies ?? 0);
      setText("kpi-opportunities", kpis.opportunities ?? 0);
      setText("kpi-quotes", kpis.quotes ?? 0);
      setText("kpi-samples", kpis.samples ?? 0);
      setText("kpi-documents", kpis.documents ?? 0);
      renderTrend();
      renderStages(data.pipeline_by_stage || {});
      renderRecent(data.recent_opportunities || []);
    })
    .catch(function () {
      renderTrend();
      renderStages({});
      renderRecent([]);
    });
})();
