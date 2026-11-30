(function () {
  const token = document.querySelector('meta[name="csrf"]').content;
  let dragged = null;
  let origin = null;
  let moved = false;

  function money(value) {
    return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, " ") + " ₽";
  }

  function refresh(list) {
    const cards = [...list.querySelectorAll(".card")];
    const column = list.closest(".column");
    column.querySelector(".count").textContent = String(cards.length);
    const sum = cards.reduce((total, card) => total + Number(card.dataset.amount || 0), 0);
    column.querySelector(".sum").textContent = money(sum);
    const cardsAll = [...document.querySelectorAll(".board .card")];
    const summary = document.querySelector(".toolbar .muted");
    if (summary) {
      const all = cardsAll.reduce((total, card) => total + Number(card.dataset.amount || 0), 0);
      summary.textContent = cardsAll.length + " в работе · " + money(all);
    }
  }

  function place(list, clientY) {
    const cards = [...list.querySelectorAll(".card:not(.dragging)")];
    for (const card of cards) {
      const box = card.getBoundingClientRect();
      if (clientY < box.top + box.height / 2) return card;
    }
    return null;
  }

  async function persist(list) {
    const order = [...list.querySelectorAll(".card")].map((card) => Number(card.dataset.id));
    const response = await fetch("/deals/reorder", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": token,
      },
      body: JSON.stringify({
        stage_id: Number(list.dataset.stageId),
        order: order,
      }),
    });
    if (!response.ok) throw new Error("save failed");
  }

  function moveCard(list, clientY) {
    const before = place(list, clientY);
    if (before) list.insertBefore(dragged, before);
    else list.appendChild(dragged);
    moved = true;
  }

  document.querySelectorAll(".card").forEach((card) => {
    card.draggable = true;
    card.addEventListener("dragstart", (event) => {
      dragged = card;
      origin = card.parentElement;
      moved = false;
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", card.dataset.id);
      card.classList.add("dragging");
    });
    card.addEventListener("dragend", async () => {
      card.classList.remove("dragging");
      const current = card.parentElement;
      if (moved && origin) {
        refresh(origin);
        if (current !== origin) refresh(current);
        try {
          await persist(current);
          if (current !== origin) await persist(origin);
        } catch (err) {
          window.location.reload();
        }
      }
      dragged = null;
      origin = null;
    });
    card.addEventListener("click", (event) => {
      if (moved) {
        event.preventDefault();
        moved = false;
      }
    });
  });

  document.querySelectorAll(".column").forEach((column) => {
    column.addEventListener("dragover", (event) => {
      if (!dragged) return;
      event.preventDefault();
      moveCard(column.querySelector(".cards"), event.clientY);
    });
  });
})();
