/* Workbench dashboard: load /api/dashboard/summary and render KPI cards,
   a real monthly trend line chart, stage + link-status donuts, the
   expiring-quotes table, recent opportunities and upcoming tasks.
   When the database is empty the charts render an honest empty state
   instead of fake numbers. */

(function () {
  var STAGE_COLORS = ["#4f46e5", "#0f766e", "#0ea5e9", "#f59e0b", "#8b5cf6", "#22c55e", "#ef4444"];
  var LINK_COLORS = ["#22c55e", "#f59e0b", "#0ea5e9", "#8b5cf6", "#9ca3af"];

  function setText(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function renderTrend(monthly) {
    var ctx = document.getElementById("trendChart");
    if (!ctx || typeof Chart === "undefined") return;
    var labels = (monthly && monthly.labels) || [];
    var values = (monthly && monthly.values) || [];
    if (labels.length === 0) {
      labels = ["暂无数据"];
      values = [0];
    }
    new Chart(ctx, {
      type: "line",
      data: {
        labels: labels,
        datasets: [{
          label: "新增商机",
          data: values,
          borderColor: "#4f46e5",
          backgroundColor: "rgba(79, 70, 229, 0.08)",
          fill: true,
          tension: 0.4,
          pointRadius: 3
        }]
      },
      options: {
        responsive: true,
        plugins: { legend: { display: false } },
        scales: { y: { beginAtZero: true, ticks: { precision: 0 } } }
      }
    });
  }

  function renderDonut(id, data, colors) {
    var ctx = document.getElementById(id);
    if (!ctx || typeof Chart === "undefined") return;
    var labels = Object.keys(data);
    var values = Object.values(data);
    if (labels.length === 0) {
      labels = ["暂无数据"];
      values = [1];
      colors = ["#e5e7eb"];
    }
    new Chart(ctx, {
      type: "doughnut",
      data: {
        labels: labels,
        datasets: [{ data: values, backgroundColor: colors, borderWidth: 0 }]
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

  function renderTasks(list) {
    var body = document.getElementById("tasks-body");
    var count = document.getElementById("tasks-count");
    if (!body) return;
    if (count) count.textContent = list.length ? list.length + " 条" : "";
    if (list.length === 0) {
      body.innerHTML = '<tr><td colspan="2" class="empty">暂无数据</td></tr>';
      return;
    }
    body.innerHTML = list.map(function (t) {
      var due = t.due_date || "—";
      if (t.overdue) due = '<span class="text-danger">已逾期（' + due + "）</span>";
      return "<tr><td>" + t.title + "</td><td>" + due + "</td></tr>";
    }).join("");
  }

  function renderExpiring(list) {
    var body = document.getElementById("expiring-body");
    if (!body) return;
    if (list.length === 0) {
      body.innerHTML = '<tr><td colspan="3" class="empty">暂无数据</td></tr>';
      return;
    }
    body.innerHTML = list.map(function (q) {
      var left = q.days_left < 0
        ? '<span class="text-danger">已过期 ' + (-q.days_left) + " 天</span>"
        : "剩 " + q.days_left + " 天";
      return "<tr><td>" + q.quote_number + "</td><td>" + q.valid_until + "</td><td>" + left + "</td></tr>";
    }).join("");
  }

  function renderFunnel(funnel) {
    var ctx = document.getElementById("funnelChart");
    if (!ctx || typeof Chart === "undefined") return;
    var stages = funnel || [];
    if (stages.length === 0) {
      stages = [{ stage: "暂无数据", count: 0, amounts: {} }];
    }
    new Chart(ctx, {
      type: "bar",
      data: {
        labels: stages.map(function (s) { return s.stage; }),
        datasets: [{
          data: stages.map(function (s) { return s.count; }),
          backgroundColor: STAGE_COLORS,
          borderRadius: 6
        }]
      },
      options: {
        indexAxis: "y",
        responsive: true,
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: function (item) {
                var s = stages[item.dataIndex];
                var amounts = Object.keys(s.amounts || {}).map(function (cur) {
                  return cur + " " + Number(s.amounts[cur]).toLocaleString();
                }).join(" / ");
                return s.count + " 个商机" + (amounts ? " · " + amounts : "");
              }
            }
          }
        },
        scales: { x: { beginAtZero: true, ticks: { precision: 0 } } }
      }
    });
  }

  fetch("/api/dashboard/summary")
    .then(function (r) { return r.json(); })
    .then(function (data) {
      var kpis = data.kpis || {};
      setText("kpi-companies", kpis.companies ?? 0);
      setText("kpi-opportunities", kpis.opportunities ?? 0);
      setText("kpi-quotes", kpis.quotes ?? 0);
      setText("kpi-samples", kpis.samples ?? 0);
      setText("kpi-tasks", kpis.tasks_open ?? 0);
      renderFunnel(data.funnel || []);
      renderTrend(data.monthly_new_opportunities);
      renderDonut("stageChart", data.pipeline_by_stage || {}, STAGE_COLORS);
      renderDonut("linksChart", data.links_by_status || {}, LINK_COLORS);
      renderRecent(data.recent_opportunities || []);
      renderTasks(data.upcoming_tasks || []);
      renderExpiring(data.expiring_quotes || []);
    })
    .catch(function () {
      renderFunnel([]);
      renderTrend(null);
      renderDonut("stageChart", {}, STAGE_COLORS);
      renderDonut("linksChart", {}, LINK_COLORS);
      renderRecent([]);
      renderTasks([]);
      renderExpiring([]);
    });
})();
