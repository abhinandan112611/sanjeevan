/* Doctor <-> patient message thread, shared by the patient's case page and the doctor's screen.

   SECURITY: message text comes from patients and doctors. It is only ever put on the page with
   textContent (createElement + textContent), never parsed as HTML, so "<script>" stays text.
   tests/test_approval_and_messages.py checks this file never uses HTML-parsing APIs. */
(function () {
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  const when = (ts) => {
    const d = new Date(ts);
    return isNaN(d) ? "" : d.toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  };

  function label(m, viewer) {
    if (m.from_role === "patient") return viewer === "patient" ? "You" : `${m.from} (patient)`;
    if (m.from_role === "doctor") return m.from || "Doctor";
    return viewer === "patient" ? "Care team" : "Care team (automatic message)";
  }

  /* viewer: "patient" or "doctor". Messages from the viewer's side sit on the right. */
  function render(box, items, viewer) {
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.replaceChildren();
    if (!items.length) { box.append(el("p", "thread-empty", "No messages yet.")); return; }
    for (const m of items) {
      const mine = viewer === "patient" ? m.from_role === "patient" : m.from_role === "doctor";
      const row = el("div", `tmsg ${m.from_role}${mine ? " mine" : ""}`);
      let head = label(m, viewer);
      if (m.kind === "check_in_reply") head += " · reply to a check-in";
      const meta = el("span", "tmeta");
      meta.append(el("b", null, head), document.createTextNode(" · " + when(m.ts)));
      row.append(meta, el("div", "tbody", m.body));
      box.append(row);
    }
    if (nearBottom || !box.dataset.scrolled) { box.scrollTop = box.scrollHeight; box.dataset.scrolled = "1"; }
  }

  /* Wires a textarea + Send button + character counter. send(text) must return a promise. */
  function composer({ input, button, counter, error, max, send }) {
    const update = () => {
      const n = input.value.length;
      counter.textContent = `${n} / ${max}`;
      counter.classList.toggle("over", n > max);
      button.disabled = !input.value.trim() || n > max || input.dataset.sending === "1" || input.disabled;
    };
    input.maxLength = max;
    input.addEventListener("input", update);
    button.addEventListener("click", async () => {
      const text = input.value.trim();
      if (!text || text.length > max) return;
      input.dataset.sending = "1"; error.textContent = ""; update();
      try { await send(text); input.value = ""; }
      catch (e) { error.textContent = e.message || "Could not send. Please try again."; }
      finally { input.dataset.sending = ""; update(); }
    });
    update();
    return update;
  }

  window.CareThread = { render, composer };
})();
