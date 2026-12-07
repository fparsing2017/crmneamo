(function () {
  document.querySelectorAll(".combo").forEach((combo) => {
    const hidden = combo.querySelector('input[type="hidden"]');
    const input = combo.querySelector(".combo-input");
    const list = combo.querySelector(".combo-list");
    const options = [...list.querySelectorAll("button")];
    let active = -1;

    function visible() {
      return options.filter((option) => !option.hidden);
    }

    function paint(query) {
      const needle = query.trim().toLowerCase();
      options.forEach((option) => {
        option.hidden = needle !== "" && !option.textContent.toLowerCase().includes(needle);
        option.classList.remove("active");
      });
      active = -1;
    }

    function open() {
      paint("");
      list.hidden = false;
      input.select();
    }

    function close() {
      list.hidden = true;
    }

    function choose(option) {
      hidden.value = option.dataset.value;
      input.value = option.textContent;
      close();
      if (combo.dataset.submit) combo.submit();
    }

    input.addEventListener("focus", open);
    input.addEventListener("input", () => {
      list.hidden = false;
      paint(input.value);
    });
    input.addEventListener("keydown", (event) => {
      const items = visible();
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        list.hidden = false;
        if (!items.length) return;
        active = event.key === "ArrowDown" ? Math.min(active + 1, items.length - 1) : Math.max(active - 1, 0);
        items.forEach((option, index) => option.classList.toggle("active", index === active));
        items[active].scrollIntoView({ block: "nearest" });
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (items.length) choose(items[active >= 0 ? active : 0]);
      } else if (event.key === "Escape") {
        close();
      }
    });
    options.forEach((option) => {
      option.addEventListener("mousedown", (event) => {
        event.preventDefault();
        choose(option);
      });
    });
    input.addEventListener("blur", () => setTimeout(close, 120));
  });

  const token = document.querySelector('meta[name="csrf"]').content;
  let dragged = null;
  let origin = null;
  let moved = false;

  function pointsOf(cards) {
    return cards.reduce((total, card) => total + Number(card.dataset.points || 0), 0);
  }

  function refresh(list) {
    const cards = [...list.querySelectorAll(".card")];
    const column = list.closest(".column");
    column.querySelector(".count").textContent = String(cards.length);
    const sum = column.querySelector(".sum");
    if (sum) {
      const value = pointsOf(cards);
      sum.textContent = value ? value + " SP" : "";
    }
    const summary = document.querySelector(".toolbar .muted");
    if (summary) {
      const all = [...document.querySelectorAll(".board .card")];
      const total = pointsOf(all);
      summary.textContent = all.length + " на доске" + (total ? " · " + total + " SP" : "");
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
    const response = await fetch("/tasks/reorder", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": token,
      },
      body: JSON.stringify({
        column_id: Number(list.dataset.columnId),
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

  document.querySelectorAll(".board .card").forEach((card) => {
    card.draggable = true;
    card.addEventListener("dragstart", (event) => {
      if (event.target.closest(".menu")) {
        event.preventDefault();
        return;
      }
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
        card.classList.toggle("overdue", current.dataset.done !== "1" && card.classList.contains("overdue"));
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

  document.querySelectorAll(".board .column").forEach((column) => {
    column.addEventListener("dragover", (event) => {
      if (!dragged) return;
      event.preventDefault();
      moveCard(column.querySelector(".cards"), event.clientY);
    });
  });
})();

(function () {
  const toggle = document.querySelector(".archive-toggle");
  const body = document.querySelector(".archive-body");
  const archive = document.querySelector(".archive");
  if (!toggle || !body || !archive) return;
  let loaded = false;

  function moreUrl(offset) {
    const url = new URL(archive.dataset.url, window.location.origin);
    url.searchParams.set("offset", offset);
    return url;
  }

  async function fill(target, offset, replaceButton) {
    const response = await fetch(moreUrl(offset), { headers: { Accept: "text/html" } });
    if (!response.ok) return;
    const html = await response.text();
    if (replaceButton) {
      replaceButton.insertAdjacentHTML("beforebegin", html);
      replaceButton.remove();
    } else {
      target.innerHTML = html;
    }
  }

  toggle.addEventListener("click", async () => {
    const open = body.hidden;
    body.hidden = !open;
    toggle.classList.toggle("on", open);
    if (open && !loaded) {
      loaded = true;
      await fill(body, 0, null);
    }
  });

  body.addEventListener("click", async (event) => {
    const more = event.target.closest("[data-archive-more]");
    if (!more) return;
    more.disabled = true;
    await fill(body, more.dataset.offset, more);
  });
})();
