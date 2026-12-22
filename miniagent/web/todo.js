/* Temporary to-do widget inside the active chat.

   It talks straight to /api/todo/* for fast CRUD: switch or create lists by
   list_type and scope, check items off, reorder them, and show or link an
   optional reminder_id (only when the user wants a reminder). The widget is
   inserted into the chat log on demand, is not stored in the transcript, and
   disappears when closed or when the chat switches. */
(() => {
  "use strict";

  const LIST_TYPES = ["todo", "shopping", "travel", "project", "other"];

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  async function api(path, options) {
    const res = await fetch(path, options);
    let data = {};
    try {
      data = await res.json();
    } catch (err) {
      data = {};
    }
    if (!res.ok) {
      const message = data.message || data.error || ("HTTP " + res.status);
      throw new Error(message);
    }
    return data;
  }

  function jsonBody(method, body) {
    return {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    };
  }

  function mount(opts) {
    const button = opts && opts.button;
    if (!button) {
      return { open() {}, close() {}, toggle() {}, refresh() {} };
    }
    const target = (opts && opts.container) || document.getElementById("log") ||
      document.body;
    const onOpen = typeof opts.onOpen === "function" ? opts.onOpen : () => {};

    let lists = [];
    let selectedId = "";
    let items = [];
    let loading = false;
    let openWanted = false;

    // -- widget shell ------------------------------------------------------ //

    const panel = el("div", "todo-widget");
    panel.id = "todoWidget";
    panel.setAttribute("role", "region");
    panel.setAttribute("aria-label", "to-do lists");

    const head = el("div", "todo-head");
    head.appendChild(el("strong", "", "to-do"));
    const scopeFilter = el("select");
    scopeFilter.setAttribute("aria-label", "filter by scope");
    for (const value of ["all", "personal", "family"]) {
      const option = el("option", "", value);
      option.value = value;
      scopeFilter.appendChild(option);
    }
    const typeFilter = el("select");
    typeFilter.setAttribute("aria-label", "filter by type");
    const anyType = el("option", "", "all types");
    anyType.value = "";
    typeFilter.appendChild(anyType);
    for (const value of LIST_TYPES) {
      const option = el("option", "", value);
      option.value = value;
      typeFilter.appendChild(option);
    }
    const closeBtn = el("button", "ghost", "✕");
    closeBtn.type = "button";
    closeBtn.title = "close";
    closeBtn.setAttribute("aria-label", "close to-do lists");
    head.append(scopeFilter, typeFilter, closeBtn);

    const listsRow = el("div", "todo-lists");
    const newToggle = el("button", "todo-list-chip", "+ new list");
    newToggle.type = "button";

    const newForm = el("form", "todo-new-list");
    newForm.hidden = true;
    const newTitle = el("input");
    newTitle.placeholder = "list title";
    newTitle.required = true;
    const newType = el("select");
    newType.setAttribute("aria-label", "list type");
    for (const value of LIST_TYPES) {
      const option = el("option", "", value);
      option.value = value;
      newType.appendChild(option);
    }
    const newScope = el("select");
    newScope.setAttribute("aria-label", "list scope");
    for (const value of ["personal", "family"]) {
      const option = el("option", "", value);
      option.value = value;
      newScope.appendChild(option);
    }
    const newAdd = el("button", "", "create");
    newAdd.type = "submit";
    newForm.append(newTitle, newType, newScope, newAdd);

    const listActions = el("div", "todo-lists");
    const renameBtn = el("button", "todo-list-chip", "rename");
    renameBtn.type = "button";
    const archiveBtn = el("button", "todo-list-chip", "archive");
    archiveBtn.type = "button";
    const newItemToggle = el("button", "todo-list-chip", "+ item");
    newItemToggle.type = "button";
    listActions.append(renameBtn, archiveBtn, newItemToggle);

    const itemsBox = el("div", "todo-items");

    const addForm = el("form", "todo-add-item");
    addForm.hidden = true;
    const itemTitle = el("input");
    itemTitle.placeholder = "new item";
    itemTitle.required = true;
    const itemReminder = el("input");
    itemReminder.placeholder = "reminder id (optional)";
    const itemAdd = el("button", "", "add");
    itemAdd.type = "submit";
    addForm.append(itemTitle, itemReminder, itemAdd);

    const note = el("div", "todo-note");
    note.hidden = true;

    panel.append(head, listsRow, newForm, listActions, itemsBox, addForm, note);

    // The chat log is replaced on resync, which removes the widget node. Put
    // it back at the end while it is still wanted, so a reconnect does not
    // make the open widget vanish.
    if (window.MutationObserver) {
      const observer = new MutationObserver(() => {
        if (openWanted && !panel.isConnected) target.appendChild(panel);
      });
      observer.observe(target, { childList: true });
    }

    function setNote(text) {
      note.textContent = text || "";
      note.hidden = !text;
    }

    function showError(err) {
      setNote(err && err.message ? err.message : String(err));
    }

    // -- rendering --------------------------------------------------------- //

    function renderLists() {
      listsRow.textContent = "";
      for (const entry of lists) {
        const chip = el("button", "todo-list-chip");
        chip.type = "button";
        if (entry.id === selectedId) chip.classList.add("active");
        chip.appendChild(el("span", "", entry.title));
        chip.appendChild(el("span", "count",
          entry.open_count + "/" + entry.total_count));
        chip.appendChild(el("span", "scope", entry.scope));
        chip.addEventListener("click", () => selectList(entry.id));
        listsRow.appendChild(chip);
      }
      listsRow.appendChild(newToggle);
    }

    function renderItems() {
      itemsBox.textContent = "";
      const list = lists.find((entry) => entry.id === selectedId);
      if (!list) {
        itemsBox.appendChild(el("div", "todo-note",
          "Pick or create a list."));
        return;
      }
      if (!items.length) {
        itemsBox.appendChild(el("div", "todo-note", "No items yet."));
        return;
      }
      items.forEach((item, index) => {
        const row = el("div", "todo-item" + (item.status === "done" ? " done" : ""));
        const check = el("input");
        check.type = "checkbox";
        check.checked = item.status === "done";
        check.title = "toggle done";
        check.addEventListener("change", async () => {
          try {
            await api("/api/todo/items/" + encodeURIComponent(item.id),
              jsonBody("PATCH", { status: check.checked ? "done" : "open" }));
            await loadItems();
            await loadLists();
          } catch (err) {
            check.checked = !check.checked;
            showError(err);
          }
        });

        const title = el("span", "title");
        title.appendChild(el("span", "", item.title));
        if (item.notes) title.appendChild(el("span", "notes", item.notes));
        if (item.reminder_id) {
          const badge = el("span", "rem");
          badge.textContent = "⏰ " + item.reminder_id;
          badge.title = "linked reminder: " + item.reminder_id;
          title.appendChild(badge);
        }

        const up = el("button", "tiny", "↑");
        up.type = "button";
        up.title = "move up";
        up.disabled = index === 0;
        up.addEventListener("click", () => moveItem(index, -1));

        const down = el("button", "tiny", "↓");
        down.type = "button";
        down.title = "move down";
        down.disabled = index === items.length - 1;
        down.addEventListener("click", () => moveItem(index, 1));

        const rem = el("button", "tiny", "⏰");
        rem.type = "button";
        rem.title = item.reminder_id ? "change/clear reminder" : "link reminder id";
        rem.addEventListener("click", async () => {
          const current = item.reminder_id || "";
          const value = window.prompt(
            "Reminder id (leave empty to clear). Only link a reminder the user asked for:",
            current
          );
          if (value === null) return;
          const trimmed = value.trim();
          try {
            await api("/api/todo/items/" + encodeURIComponent(item.id),
              jsonBody("PATCH", { reminder_id: trimmed ? trimmed : null }));
            await loadItems();
          } catch (err) {
            showError(err);
          }
        });

        const del = el("button", "tiny", "✕");
        del.type = "button";
        del.title = "delete item";
        del.addEventListener("click", async () => {
          try {
            await api("/api/todo/items/" + encodeURIComponent(item.id),
              { method: "DELETE" });
            await loadItems();
            await loadLists();
          } catch (err) {
            showError(err);
          }
        });

        row.append(check, title, up, down, rem, del);
        itemsBox.appendChild(row);
      });
    }

    // -- data -------------------------------------------------------------- //

    async function loadLists() {
      const params = new URLSearchParams();
      params.set("scope", scopeFilter.value || "all");
      if (typeFilter.value) params.set("type", typeFilter.value);
      const data = await api("/api/todo/lists?" + params.toString());
      lists = data.lists || [];
      if (!lists.some((entry) => entry.id === selectedId)) {
        selectedId = lists.length ? lists[0].id : "";
      }
      renderLists();
    }

    async function loadItems() {
      if (!selectedId) {
        items = [];
        renderItems();
        return;
      }
      const data = await api("/api/todo/lists/" +
        encodeURIComponent(selectedId) + "/items");
      items = data.items || [];
      renderItems();
    }

    async function refresh() {
      if (loading) return;
      loading = true;
      try {
        await loadLists();
        await loadItems();
      } catch (err) {
        showError(err);
      } finally {
        loading = false;
      }
    }

    async function selectList(id) {
      selectedId = id;
      renderLists();
      try {
        await loadItems();
      } catch (err) {
        showError(err);
      }
    }

    async function moveItem(index, delta) {
      const target = index + delta;
      if (target < 0 || target >= items.length) return;
      const order = items.slice();
      const moved = order[index];
      order[index] = order[target];
      order[target] = moved;
      try {
        // Send the new position for each item whose index changed.
        for (let i = 0; i < order.length; i += 1) {
          if (order[i].position !== i) {
            await api("/api/todo/items/" + encodeURIComponent(order[i].id),
              jsonBody("PATCH", { position: i }));
          }
        }
        await loadItems();
        await loadLists();
      } catch (err) {
        showError(err);
      }
    }

    // -- events ------------------------------------------------------------ //

    scopeFilter.addEventListener("change", refresh);
    typeFilter.addEventListener("change", refresh);

    newToggle.addEventListener("click", () => {
      newForm.hidden = !newForm.hidden;
      if (!newForm.hidden) newTitle.focus();
    });
    newForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const title = newTitle.value.trim();
      if (!title) return;
      try {
        const data = await api("/api/todo/lists", jsonBody("POST", {
          title,
          list_type: newType.value,
          scope: newScope.value,
        }));
        newTitle.value = "";
        newForm.hidden = true;
        selectedId = data.list ? data.list.id : "";
        await refresh();
      } catch (err) {
        showError(err);
      }
    });

    newItemToggle.addEventListener("click", () => {
      addForm.hidden = !addForm.hidden;
      if (!addForm.hidden) itemTitle.focus();
    });
    addForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!selectedId) return;
      const title = itemTitle.value.trim();
      if (!title) return;
      const body = { title };
      const reminder = itemReminder.value.trim();
      if (reminder) body.reminder_id = reminder;
      try {
        await api("/api/todo/lists/" + encodeURIComponent(selectedId) + "/items",
          jsonBody("POST", body));
        itemTitle.value = "";
        itemReminder.value = "";
        addForm.hidden = true;
        await loadItems();
        await loadLists();
      } catch (err) {
        showError(err);
      }
    });

    renameBtn.addEventListener("click", async () => {
      const list = lists.find((entry) => entry.id === selectedId);
      if (!list) return;
      const value = window.prompt("New list title:", list.title);
      if (value === null || !value.trim()) return;
      try {
        await api("/api/todo/lists/" + encodeURIComponent(list.id),
          jsonBody("PATCH", { title: value.trim() }));
        await refresh();
      } catch (err) {
        showError(err);
      }
    });

    archiveBtn.addEventListener("click", async () => {
      if (!selectedId) return;
      try {
        await api("/api/todo/lists/" + encodeURIComponent(selectedId),
          jsonBody("PATCH", { archived: true }));
        selectedId = "";
        await refresh();
      } catch (err) {
        showError(err);
      }
    });

    closeBtn.addEventListener("click", close);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && openWanted) close();
    });

    // -- open/close -------------------------------------------------------- //

    function scrollIntoView() {
      if (!panel.isConnected) return;
      requestAnimationFrame(() => panel.scrollIntoView({ block: "end" }));
    }

    function open() {
      onOpen();
      if (!openWanted) setNote("");
      openWanted = true;
      if (!panel.isConnected) target.appendChild(panel);
      button.setAttribute("aria-expanded", "true");
      scrollIntoView();
      refresh();
    }

    function close() {
      openWanted = false;
      if (panel.isConnected) panel.remove();
      button.setAttribute("aria-expanded", "false");
    }

    function toggle() {
      if (openWanted) close();
      else open();
    }

    // A click always injects the widget into the active chat. If it is already
    // open, bring it back into view instead of hiding it behind the drawer.
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      if (openWanted) scrollIntoView();
      else open();
    });

    return { open, close, toggle, refresh };
  }

  window.TodoWidget = { mount };
})();
