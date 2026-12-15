/* The chat list: a drawer over the chat with one row per chat.

   An account keeps several chats, each with its own transcript on the server.
   This module owns the drawer and the list and nothing else — it asks the page
   to switch chats through `onSelect`, and the page owns the transcript, the
   event stream and the URL. Keeping it apart means the drawer can be replaced
   or reviewed on its own.

   The server is the only owner of the list: every change (new, rename,
   delete) is a request, and the answer is used as it comes back. Nothing is
   guessed locally, so two open windows never disagree for long.

   `window.ChatList.mount(opts)` returns the controller the page uses:

       load()        read the list and draw it; resolves with the chats
       create()      a new chat, then open it
       remove(id)    hide a chat (its files stay on disk)
       setActive(id) mark the open chat, and redraw the rows
       has(id)       is this chat in the list?
       open() close()
*/
(() => {
  "use strict";

  function mount(opts) {
    const { button, panel, backdrop, list, newButton, closeButton, note } = opts;
    const onSelect = typeof opts.onSelect === "function" ? opts.onSelect : () => {};
    // The page refreshes anything that lives in the drawer (the notifications
    // bell) every time it opens; the list itself stays the module's own job.
    const onOpen = typeof opts.onOpen === "function" ? opts.onOpen : () => {};

    // An old cached shell may load this file without the drawer's markup. The
    // chat itself still works, so the page gets a controller that does nothing
    // rather than an exception on the first line.
    if (!button || !panel || !backdrop || !list || !newButton || !closeButton ||
        !note) {
      return {
        load: async () => [], create() {}, remove() {}, setActive() {},
        has: () => false, open() {}, close() {},
        get active() { return ""; },
      };
    }

    let chats = [];
    let active = "";

    // -- the drawer ------------------------------------------------------- //

    let closeTimer = null;

    function openDrawer() {
      if (closeTimer) {
        clearTimeout(closeTimer);
        closeTimer = null;
      }
      panel.hidden = false;
      backdrop.hidden = false;
      // Let the closed position paint first, so the slide-in is seen.
      requestAnimationFrame(() => {
        panel.classList.add("open");
        backdrop.classList.add("open");
      });
      button.setAttribute("aria-expanded", "true");
      hideNote();
      onOpen();
      // Ask again each time it opens: a chat's name can change behind this
      // page (the model names it after the first answer) and another window
      // can add or delete one. The rows are redrawn from that answer, so the
      // focus goes on the open chat after the redraw, not before it.
      load().then(focusActive);
    }

    function focusActive() {
      const current = list.querySelector(".chat-row.active .chat-name");
      if (current) current.focus();
    }

    function closeDrawer() {
      if (panel.hidden) return;
      closeMenus();
      panel.classList.remove("open");
      backdrop.classList.remove("open");
      if (closeTimer) clearTimeout(closeTimer);
      // Hide after the quick slide-out, so the close is animated too.
      closeTimer = setTimeout(() => {
        closeTimer = null;
        panel.hidden = true;
        backdrop.hidden = true;
      }, 200);
      button.setAttribute("aria-expanded", "false");
      // The button that opened it takes the focus back, so a keyboard user
      // lands where they started instead of at the top of the page.
      button.focus();
    }

    function toggleDrawer() {
      if (panel.hidden) openDrawer();
      else closeDrawer();
    }

    button.addEventListener("click", toggleDrawer);
    backdrop.addEventListener("click", closeDrawer);
    closeButton.addEventListener("click", closeDrawer);
    const title = panel.querySelector(".chat-panel-title, .chat-panel-head strong");
    if (title) title.addEventListener("click", closeDrawer);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !panel.hidden) closeDrawer();
    });

    // -- the note line ---------------------------------------------------- //

    function showNote(text) {
      note.textContent = text;
      note.hidden = false;
    }

    function hideNote() {
      note.textContent = "";
      note.hidden = true;
    }

    // -- reading and drawing ---------------------------------------------- //

    async function load() {
      try {
        const response = await fetch("/chats", { cache: "no-store" });
        if (response.status === 401) {
          // The page's own load reports a revoked login; nothing to add here.
          return chats;
        }
        if (!response.ok) throw new Error(response.status + " " + response.statusText);
        const data = await response.json();
        chats = Array.isArray(data.chats) ? data.chats : [];
        if (!active) active = data.active || (chats[0] && chats[0].id) || "";
      } catch (err) {
        showNote("could not read the chat list: " + err.message);
      }
      render();
      return chats;
    }

    function render() {
      const fragment = document.createDocumentFragment();
      for (const chat of chats) fragment.append(row(chat));
      list.replaceChildren(fragment);
    }

    function row(chat) {
      const node = document.createElement("div");
      node.className = "chat-row" + (chat.id === active ? " active" : "");
      node.dataset.id = chat.id;

      const name = document.createElement("button");
      name.type = "button";
      name.className = "chat-name";
      setTitle(name, chat.title);
      name.title = chat.title || "untitled chat";
      // One click opens the chat, two clicks edit the name. The first click
      // waits a moment: without that, a double-click would switch chats (and
      // close the drawer) before the second click could land on the name.
      let clickTimer = null;
      // Set when a long press opened the row's menu: the release then fires a
      // click that must not also open the chat.
      let suppressClick = false;
      name.addEventListener("click", () => {
        if (suppressClick) {
          suppressClick = false;
          return;
        }
        if (clickTimer) return;  // the second click of a double click
        clickTimer = setTimeout(() => {
          clickTimer = null;
          select(chat.id);
        }, 220);
      });
      name.addEventListener("dblclick", (event) => {
        event.preventDefault();
        if (clickTimer) {
          clearTimeout(clickTimer);
          clickTimer = null;
        }
        editName(node, chat);
      });
      node.append(name);

      // The three dots: a small popup with the one action a row has, delete.
      // The main chat is persistent, so its row has no menu at all.
      if (!chat.main) {
        const wrap = document.createElement("span");
        wrap.className = "chat-more-wrap";
        const more = document.createElement("button");
        more.type = "button";
        more.className = "chat-more";
        more.textContent = "•••";
        more.title = "chat actions";
        more.setAttribute("aria-haspopup", "true");
        more.setAttribute("aria-expanded", "false");
        function openMenu(open) {
          if (open) closeMenus();
          wrap.classList.toggle("open", open);
          more.setAttribute("aria-expanded", String(open));
        }
        more.addEventListener("click", (event) => {
          event.stopPropagation();
          openMenu(!wrap.classList.contains("open"));
        });

        // Right click on a computer, and a long press on a touch screen, open
        // the same menu as the dots button. Hover alone used to show it, but a
        // hover is easy to lose on the way to the button.
        node.addEventListener("contextmenu", (event) => {
          event.preventDefault();
          openMenu(true);
        });
        let pressTimer = null;
        function cancelPress() {
          if (pressTimer) {
            clearTimeout(pressTimer);
            pressTimer = null;
          }
        }
        node.addEventListener("touchstart", (event) => {
          cancelPress();
          if (event.touches.length !== 1) return;
          pressTimer = setTimeout(() => {
            pressTimer = null;
            suppressClick = true;
            openMenu(true);
            // A short buzz tells the finger the menu is ready.
            if (navigator.vibrate) navigator.vibrate(15);
            // If no click follows the release, do not block a later tap.
            setTimeout(() => { suppressClick = false; }, 600);
          }, 500);
        }, { passive: true });
        node.addEventListener("touchmove", cancelPress, { passive: true });
        node.addEventListener("touchend", cancelPress);
        node.addEventListener("touchcancel", cancelPress);

        const pop = document.createElement("span");
        pop.className = "chat-more-pop";
        const del = document.createElement("button");
        del.type = "button";
        del.className = "chat-del";
        del.textContent = "✕";
        del.title = "delete this chat";
        del.setAttribute("aria-label", "delete " + (chat.title || "this chat"));
        del.addEventListener("click", (event) => {
          event.stopPropagation();
          if (del.disabled) return;
          // Show the press first, then wait half a second before the row goes.
          del.disabled = true;
          del.classList.add("pressed");
          // The row slides out to the left, then the list removes it and
          // the drawer closes.
          setTimeout(() => node.classList.add("leaving"), 120);
          setTimeout(() => {
            closeMenus();
            remove(chat.id);
          }, 500);
        });
        pop.append(del);
        wrap.append(more, pop);
        node.append(wrap);
      }
      return node;
    }

    function closeMenus() {
      for (const wrap of list.querySelectorAll(".chat-more-wrap.open")) {
        wrap.classList.remove("open");
        const more = wrap.querySelector(".chat-more");
        if (more) more.setAttribute("aria-expanded", "false");
      }
    }

    // A click anywhere else closes an open popup; the row's own button stops
    // the event, so opening one does not close it again.
    document.addEventListener("click", closeMenus);

    function setTitle(node, title) {
      node.textContent = title || "untitled chat";
      node.classList.toggle("empty", !title);
    }

    // -- naming ----------------------------------------------------------- //

    // Saved on every keystroke, so the server always has the latest title. A
    // burst of input would otherwise race: one request per key can arrive out
    // of order, and the last small write would not be the last title. Each
    // chat therefore has one writer with one pending value: the newest.
    const writers = new Map();

    function saveTitle(chatId, title) {
      let slot = writers.get(chatId);
      if (!slot) {
        slot = { busy: false, pending: null };
        writers.set(chatId, slot);
      }
      slot.pending = title;
      if (!slot.busy) flushTitle(chatId, slot);
    }

    async function flushTitle(chatId, slot) {
      slot.busy = true;
      while (slot.pending !== null) {
        const title = slot.pending;
        slot.pending = null;
        try {
          const response = await fetch("/chats/title", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ chat: chatId, title }),
          });
          if (response.ok) {
            const data = await response.json();
            const chat = chats.find((item) => item.id === chatId);
            if (chat && data.chat) chat.title = data.chat.title;
          }
        } catch (err) {
          // The next keystroke sends the title again; a lost one is not worth
          // a message over the drawer.
        }
      }
      slot.busy = false;
    }

    function editName(node, chat) {
      const name = node.querySelector(".chat-name");
      if (!name) return;
      const field = document.createElement("input");
      field.type = "text";
      field.className = "chat-title-input";
      field.value = chat.title || "";
      field.maxLength = 120;
      field.setAttribute("aria-label", "chat name");
      field.addEventListener("input", () => saveTitle(chat.id, field.value));
      field.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === "Escape") {
          event.preventDefault();
          // Not the drawer's Escape: this one only ends the edit.
          event.stopPropagation();
          field.blur();
        }
      });
      field.addEventListener("blur", () => {
        chat.title = field.value.trim();
        render();
      });
      node.replaceChild(field, name);
      field.focus();
      field.select();
    }

    // -- actions ---------------------------------------------------------- //

    function select(id) {
      closeDrawer();
      if (id === active) return;
      active = id;
      render();
      onSelect(id);
    }

    function setActive(id) {
      active = id || "";
      render();
    }

    function has(id) {
      return chats.some((chat) => chat.id === id);
    }

    async function create() {
      hideNote();
      try {
        const response = await fetch("/chats", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        if (!response.ok) throw new Error(response.status + " " + response.statusText);
        const data = await response.json();
        active = (data.chat && data.chat.id) || "";
      } catch (err) {
        showNote("could not create a chat: " + err.message);
        return;
      }
      await load();
      closeDrawer();
      onSelect(active);
    }

    async function remove(id) {
      hideNote();
      try {
        const response = await fetch("/chats/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chat: id }),
        });
        if (response.status === 409) {
          const data = await response.json().catch(() => null);
          showNote((data && data.message) || "this chat is busy, please wait");
          return;
        }
        if (response.status === 403) {
          const data = await response.json().catch(() => null);
          showNote((data && data.message) || "this chat cannot be deleted");
          return;
        }
        if (!response.ok) throw new Error(response.status + " " + response.statusText);
      } catch (err) {
        showNote("could not delete the chat: " + err.message);
        return;
      }
      await load();
      if (id !== active) {
        // The drawer closes after a delete, even for a chat that was not open.
        closeDrawer();
        return;
      }
      // The open chat is gone. The server always keeps at least one chat, so
      // `load` has just made one if this was the last.
      const next = (chats[0] && chats[0].id) || "";
      active = next;
      render();
      closeDrawer();
      onSelect(next);
    }

    newButton.addEventListener("click", create);

    return {
      load, create, remove, setActive, has,
      open: openDrawer,
      close: closeDrawer,
      // The chat the drawer marks as open, once the list has been read.
      get active() { return active; },
    };
  }

  window.ChatList = { mount };
})();
