/* Workbench dashboard: load /api/dashboard/summary and render the greeting,
   KPI cards with real month-over-month pills, a gradient area chart,
   rounded bars, donuts with a big center number, and the recent tables.
   When the database is empty the charts render an honest empty state
   instead of fake numbers. */

(function () {
  var STAGE_COLORS = ["#4f46e5", "#0f766e", "#0ea5e9", "#f59e0b", "#8b5cf6", "#22c55e", "#ef4444"];
  var LINK_COLORS = ["#22c55e", "#f59e0b", "#0ea5e9", "#8b5cf6", "#9ca3af"];

  /* Dark pill tooltip, like the reference dashboards. */
  var TOOLTIP = {
    backgroundColor: "#1e1b4b",
    titleColor: "#ffffff",
    bodyColor: "#e5e7eb",
    padding: 10,
    cornerRadius: 8,
    displayColors: false,
    titleFont: { weight: "700", size: 12 },
    bodyFont: { size: 12 }
  };

  /* Donut center number: draws the total in the middle of the ring. */
  var centerTextPlugin = {
    id: "centerText",
    afterDraw: function (chart) {
      var text = chart.config.options.centerText;
      if (!text) return;
      var ctx = chart.ctx;
      var meta = chart.getDatasetMeta(0);
      if (!meta.data || !meta.data[0]) return;
      var x = meta.data[0].x;
      var y = meta.data[0].y;
      ctx.save();
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = "#1f2937";
      ctx.font = "800 26px -apple-system, 'Segoe UI', 'PingFang SC', sans-serif";
      ctx.fillText(text, x, y - 6);
      ctx.fillStyle = "#6b7280";
      ctx.font = "12px -apple-system, 'Segoe UI', 'PingFang SC', sans-serif";
      ctx.fillText("总数", x, y + 18);
      ctx.restore();
    }
  };

  function setText(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  /* Greeting word by the visitor's local hour. */
  function renderGreeting() {
    var el = document.getElementById("greeting-word");
    if (!el) return;
    var h = new Date().getHours();
    if (h >= 5 && h < 12) el.textContent = "早上好";
    else if (h >= 12 && h < 14) el.textContent = "中午好";
    else if (h >= 14 && h < 18) el.textContent = "下午好";
    else el.textContent = "晚上好";
  }

  /* MoM pill: null (no baseline) stays "—"; otherwise ▲/▼ with whole %. */
  function renderMom(id, value) {
    var el = document.getElementById(id);
    if (!el) return;
    if (value === null || value === undefined) {
      el.textContent = "—";
      el.className = "pill pill-flat";
      return;
    }
    if (value > 0) {
      el.textContent = "▲ " + value + "%";
      el.className = "pill pill-up";
    } else if (value < 0) {
      el.textContent = "▼ " + (-value) + "%";
      el.className = "pill pill-down";
    } else {
      el.textContent = "0%";
      el.className = "pill pill-flat";
    }
  }

  function renderOpenAmount(openAmount) {
    if (!openAmount) {
      setText("kpi-open-amount", "—");
      setText("kpi-open-amount-other", "还没有进行中的商机金额");
      return;
    }
    setText(
      "kpi-open-amount",
      openAmount.currency + " " + Number(openAmount.value).toLocaleString()
    );
    var other = openAmount.other || {};
    var keys = Object.keys(other);
    setText(
      "kpi-open-amount-other",
      keys.length
        ? "另有 " + keys.map(function (c) {
            return c + " " + Number(other[c]).toLocaleString();
          }).join(" · ")
        : "进行中商机的金额合计"
    );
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
    var gradient = ctx.getContext("2d").createLinearGradient(0, 0, 0, 220);
    gradient.addColorStop(0, "rgba(79, 70, 229, 0.22)");
    gradient.addColorStop(1, "rgba(79, 70, 229, 0.01)");
    new Chart(ctx, {
      type: "line",
      data: {
        labels: labels,
        datasets: [{
          label: "新增商机",
          data: values,
          borderColor: "#4f46e5",
          backgroundColor: gradient,
          fill: true,
          tension: 0.4,
          pointRadius: 3,
          pointBackgroundColor: "#4f46e5"
        }]
      },
      options: {
        responsive: true,
        plugins: { legend: { display: false }, tooltip: TOOLTIP },
        scales: {
          x: { grid: { display: false }, ticks: { color: "#6b7280" } },
          y: {
            beginAtZero: true,
            ticks: { precision: 0, color: "#6b7280" },
            grid: { color: "#f1f5f9" }
          }
        }
      }
    });
  }

  function renderDonut(id, data, colors) {
    var ctx = document.getElementById(id);
    if (!ctx || typeof Chart === "undefined") return;
    var labels = Object.keys(data);
    var values = Object.values(data);
    var total = values.reduce(function (a, b) { return a + b; }, 0);
    if (labels.length === 0) {
      labels = ["暂无数据"];
      values = [1];
      colors = ["#e5e7eb"];
      total = 0;
    }
    new Chart(ctx, {
      type: "doughnut",
      data: {
        labels: labels,
        datasets: [{ data: values, backgroundColor: colors, borderWidth: 2, borderColor: "#ffffff" }]
      },
      options: {
        responsive: true,
        cutout: "68%",
        centerText: total ? String(total) : "",
        plugins: {
          legend: { position: "bottom", labels: { usePointStyle: true, pointStyle: "circle", boxWidth: 8 } },
          tooltip: TOOLTIP
        }
      },
      plugins: [centerTextPlugin]
    });
  }

  function stagePillClass(stage) {
    if (stage === "成交") return "status-ok";
    if (stage === "丢单") return "status-danger";
    return "status-info";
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
        + '<td><span class="status-pill ' + stagePillClass(o.stage) + '">' + o.stage + "</span></td>"
        + "<td>" + amount + "</td></tr>";
    }).join("");
  }

  function renderTasks(list, total) {
    var body = document.getElementById("tasks-body");
    var count = document.getElementById("tasks-count");
    if (!body) return;
    // The card shows the 8 most urgent tasks; the count is the real
    // open total from the KPI payload, not the slice length.
    var totalCount = (total === null || total === undefined) ? list.length : total;
    if (count) count.textContent = totalCount ? "共 " + totalCount + " 条" : "";
    if (list.length === 0) {
      body.innerHTML = '<tr><td colspan="2" class="empty">暂无数据</td></tr>';
      return;
    }
    body.innerHTML = list.map(function (t) {
      var due = t.due_date || "—";
      if (t.overdue) due = '<span class="status-pill status-danger">已逾期 ' + due + "</span>";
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
        ? '<span class="status-pill status-danger">已过期 ' + (-q.days_left) + " 天</span>"
        : '<span class="status-pill status-warn">剩 ' + q.days_left + " 天</span>";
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
          borderRadius: 6,
          barThickness: 18
        }]
      },
      options: {
        indexAxis: "y",
        responsive: true,
        plugins: {
          legend: { display: false },
          tooltip: Object.assign({}, TOOLTIP, {
            callbacks: {
              label: function (item) {
                var s = stages[item.dataIndex];
                var amounts = Object.keys(s.amounts || {}).map(function (cur) {
                  return cur + " " + Number(s.amounts[cur]).toLocaleString();
                }).join(" / ");
                return s.count + " 个商机" + (amounts ? " · " + amounts : "");
              }
            }
          })
        },
        scales: {
          x: { beginAtZero: true, ticks: { precision: 0, color: "#6b7280" }, grid: { color: "#f1f5f9" } },
          y: { grid: { display: false }, ticks: { color: "#1f2937" } }
        }
      }
    });
  }

  renderGreeting();

  fetch("/api/dashboard/summary")
    .then(function (r) { return r.json(); })
    .then(function (data) {
      var kpis = data.kpis || {};
      var mom = kpis.mom || {};
      setText("kpi-opportunities", kpis.opportunities ?? 0);
      setText("kpi-quotes", kpis.quotes ?? 0);
      setText("kpi-samples", kpis.samples ?? 0);
      setText("kpi-tasks", kpis.tasks_open ?? 0);
      setText("kpi-stale", kpis.stale_opportunities ?? 0);
      renderOpenAmount(kpis.open_amount || null);
      renderMom("kpi-open-amount-mom", mom.open_amount);
      renderMom("kpi-opportunities-mom", mom.opportunities);
      renderMom("kpi-quotes-mom", mom.quotes);
      renderMom("kpi-samples-mom", mom.samples);
      renderMom("kpi-tasks-mom", mom.tasks);
      renderFunnel(data.funnel || []);
      renderTrend(data.monthly_new_opportunities);
      renderDonut("stageChart", data.pipeline_by_stage || {}, STAGE_COLORS);
      renderDonut("linksChart", data.links_by_status || {}, LINK_COLORS);
      renderRecent(data.recent_opportunities || []);
      renderTasks(data.upcoming_tasks || [], kpis.tasks_open);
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
