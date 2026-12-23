/* Kanban board: drag / keyboard stage move with optimistic UI.
   Posts to /opportunities/{id}/stage (format=json); card moves at
   once, rolls back on failure. 丢单 opens the lost-reason dialog. */
(function () {
  var board = document.getElementById("board");
  if (!board) return;
  var dragged = null;
  var dialog = document.getElementById("lost-dialog");
  var pendingLost = null;

  var densityBtns = document.querySelectorAll(".density-toggle button");
  function setDensity(d) {
    board.classList.toggle("board-compact", d === "compact");
    densityBtns.forEach(function (b) {
      b.classList.toggle("active", b.dataset.density === d);
    });
    try { localStorage.setItem("crm-board-density", d); } catch (e) {}
  }
  densityBtns.forEach(function (b) {
    b.addEventListener("click", function () { setDensity(b.dataset.density); });
  });
  try {
    if (localStorage.getItem("crm-board-density") === "compact") setDensity("compact");
  } catch (e) {}

  function toast(msg, err) { if (window.showToast) showToast(msg, err); }

  function refreshCounts() {
    board.querySelectorAll(".board-col").forEach(function (col) {
      var n = col.querySelectorAll(".kanban-card").length;
      var badge = col.querySelector(".board-count");
      if (badge) badge.textContent = n;
      var empty = col.querySelector(".board-empty");
      if (empty) empty.hidden = n > 0;
    });
  }

  function moveCard(card, col, lostReason) {
    var fromCol = card.closest(".board-col");
    var fromStage = card.dataset.stage;
    var toStage = col.dataset.stage;
    if (!card || !col || fromStage === toStage) return;
    var nextSibling = card.nextElementSibling;
    var cardsBox = col.querySelector(".board-cards");
    cardsBox.insertBefore(card, cardsBox.querySelector(".board-empty") || null);
    card.dataset.stage = toStage;
    card.classList.add("kc-moved");
    refreshCounts();
    function rollback() {
      fromCol.querySelector(".board-cards").insertBefore(card, nextSibling);
      card.dataset.stage = fromStage;
      refreshCounts();
    }
    var body = new URLSearchParams();
    body.append("stage", toStage);
    body.append("format", "json");
    if (lostReason) body.append("lost_reason", lostReason);
    fetch("/opportunities/" + card.dataset.id + "/stage",
          { method: "POST", body: body })
      .then(function (r) {
        return r.json().then(function (d) { return { ok: r.ok, data: d }; });
      })
      .then(function (res) {
        card.classList.remove("kc-moved");
        if (res.ok && res.data && res.data.ok) {
          toast("已移到「" + toStage + "」");
        } else {
          rollback();
          toast("移动失败：" + ((res.data && res.data.error) || "未知错误"), true);
        }
      })
      .catch(function () {
        card.classList.remove("kc-moved");
        rollback();
        toast("移动失败：网络错误", true);
      });
  }

  function requestMove(card, col) {
    if (!card || !col || card.dataset.stage === col.dataset.stage) return;
    if (col.dataset.stage === "丢单" && dialog && dialog.showModal) {
      pendingLost = { card: card, col: col };
      var form = document.getElementById("lost-form");
      if (form) form.reset();
      dialog.showModal();
      return;
    }
    moveCard(card, col, "");
  }

  if (dialog) {
    dialog.addEventListener("close", function () {
      if (dialog.returnValue === "confirm" && pendingLost) {
        var checked = dialog.querySelector("input[name=lost_reason]:checked");
        if (checked) moveCard(pendingLost.card, pendingLost.col, checked.value);
      }
      pendingLost = null;
    });
  }

  board.querySelectorAll(".kanban-card").forEach(function (card) {
    card.addEventListener("dragstart", function (e) {
      dragged = card;
      card.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", card.dataset.id); }
      catch (err) {}
    });
    card.addEventListener("dragend", function () {
      card.classList.remove("dragging");
      dragged = null;
      board.querySelectorAll(".board-col.drag-over").forEach(function (c) {
        c.classList.remove("drag-over");
      });
    });
    card.addEventListener("keydown", function (e) {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      var cols = Array.prototype.slice.call(board.querySelectorAll(".board-col"));
      var idx = cols.indexOf(card.closest(".board-col"));
      var target = cols[idx + (e.key === "ArrowRight" ? 1 : -1)];
      if (target) {
        requestMove(card, target);
        card.focus();
        target.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
    });
  });

  board.querySelectorAll(".board-col").forEach(function (col) {
    col.addEventListener("dragover", function (e) {
      e.preventDefault();
      col.classList.add("drag-over");
    });
    col.addEventListener("dragleave", function () {
      col.classList.remove("drag-over");
    });
    col.addEventListener("drop", function (e) {
      e.preventDefault();
      col.classList.remove("drag-over");
      var card = dragged;
      if (!card) {
        var id = e.dataTransfer.getData("text/plain");
        card = board.querySelector('.kanban-card[data-id="' + id + '"]');
      }
      requestMove(card, col);
    });
  });

  refreshCounts();
})();
