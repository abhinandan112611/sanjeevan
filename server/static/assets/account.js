/* Shared by every logged-in page: who is logged in, the Log out button, and no stale
   protected pages after logging out. Builds DOM nodes with textContent only. */
(function () {
  // A page restored from the browser's back/forward cache after logout would show old data:
  // reload it instead, so the server decides again (it redirects to the login page).
  window.addEventListener("pageshow", (e) => { if (e.persisted) location.reload(); });

  async function logout() {
    try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }); } catch (_) { /* go anyway */ }
    location.replace("/");
  }

  function node(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }

  /* Fills `box` with: [extra nodes] name, role, Log out. */
  function userBox(box, me, extra) {
    box.replaceChildren();
    box.classList.add("userbox");
    for (const x of extra || []) box.append(x);
    const who = node("span", "who");
    who.append(node("span", "uname", me.name), node("span", "urole", me.role_label));
    const btn = node("button", "logout-btn", "Log out");
    btn.type = "button"; btn.id = "btn-logout";
    btn.addEventListener("click", logout);
    box.append(who, btn);
    return btn;
  }

  async function me() {
    const r = await fetch("/api/auth/me", { credentials: "same-origin" }).catch(() => null);
    return r && r.ok ? r.json() : null;
  }

  window.CareAccount = { logout, userBox, me, node };
})();
