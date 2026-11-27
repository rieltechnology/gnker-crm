/* Kanban board: drag a card into another column to move its stage.
   Posts to /opportunities/{id}/stage with format=json; on failure the
   card snaps back (the page is reloaded to show the true state). */

(function () {
  var dragged = null;

  function onDragStart(e) {
    dragged = e.currentTarget;
    dragged.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    try {
      e.dataTransfer.setData("text/plain", dragged.dataset.id);
    } catch (err) { /* older browsers */ }
  }

  function onDragEnd() {
    if (dragged) dragged.classList.remove("dragging");
    dragged = null;
    document.querySelectorAll(".board-col.drag-over").forEach(function (col) {
      col.classList.remove("drag-over");
    });
  }

  document.querySelectorAll(".kanban-card").forEach(function (card) {
    card.addEventListener("dragstart", onDragStart);
    card.addEventListener("dragend", onDragEnd);
  });

  document.querySelectorAll(".board-col").forEach(function (col) {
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
      var id = dragged ? dragged.dataset.id : e.dataTransfer.getData("text/plain");
      var stage = col.dataset.stage;
      if (!id || !stage) return;
      var body = new URLSearchParams();
      body.append("stage", stage);
      body.append("format", "json");
      fetch("/opportunities/" + id + "/stage", { method: "POST", body: body })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data && data.ok) {
            window.location.reload();
          } else {
            alert("移动失败：" + ((data && data.error) || "未知错误"));
          }
        })
        .catch(function () { alert("移动失败：网络错误"); });
    });
  });
})();
