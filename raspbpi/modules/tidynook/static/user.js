/* raspbpi: "who's using Tidy Nook?" - loaded instead of app.js, then starts app.js.
 *
 * - The choice is remembered on this device (localStorage + a cookie the Pi reads
 *   to pick alice.json / bob.json).
 * - Tidy Nook's own browser copy of the data is kept per person, so on a shared
 *   computer one person never sees (or saves over) the other's links.
 */
(() => {
  "use strict";
  const USERS = /*USERS*/["Alice", "Bob"]/*END*/;
  const LANG = (navigator.language || "en").toLowerCase().startsWith("ro") ? "ro" : "en";
  const T = {
    ro: { who: "Cine folosește Tidy Nook?", hint: "Alegerea se ține minte pe acest dispozitiv.", sw: "schimbă" },
    en: { who: "Who's using Tidy Nook?", hint: "This device will remember your choice.", sw: "switch" },
  }[LANG];
  const slug = (name) => String(name).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const KEY = "nook-user";
  const DATA_KEY = "tidy-nook-data";

  let user = null;
  try { user = localStorage.getItem(KEY); } catch { /* storage blocked */ }
  if (!USERS.some((u) => slug(u) === user)) user = null;
  const nameOf = (s) => USERS.find((u) => slug(u) === s) || s;

  // Keep Tidy Nook's localStorage copy separate per person.
  const proto = Storage.prototype, get = proto.getItem, set = proto.setItem, del = proto.removeItem;
  const scoped = (k) => (k === DATA_KEY && user ? `${DATA_KEY}:${user}` : k);
  proto.getItem = function (k) { return get.call(this, scoped(k)); };
  proto.setItem = function (k, v) { return set.call(this, scoped(k), v); };
  proto.removeItem = function (k) { return del.call(this, scoped(k)); };

  const css = document.createElement("style");
  css.textContent = `
    .nook-who { position: fixed; inset: 0; z-index: 99999; display: flex; align-items: center; justify-content: center;
      background: color-mix(in srgb, var(--paper, #f6efe3) 92%, transparent); backdrop-filter: blur(3px); padding: 20px; }
    .nook-who .box { background: var(--card, #fffaf1); border: 3px solid var(--ink, #4a3f3a); border-radius: var(--wob, 22px);
      padding: 26px 24px; text-align: center; max-width: 420px; width: 100%; box-shadow: 6px 6px 0 var(--shadow, #e2d4bf); }
    .nook-who h2 { font-family: var(--hand, cursive); font-size: 34px; margin: 0 0 6px; color: var(--ink, #4a3f3a); }
    .nook-who p { margin: 0 0 18px; color: var(--ink-soft, #7d6f66); font-family: var(--body, sans-serif); }
    .nook-who .people { display: flex; gap: 14px; justify-content: center; flex-wrap: wrap; }
    .nook-who button { font: 700 22px var(--body, sans-serif); color: var(--ink, #4a3f3a); cursor: pointer; min-width: 140px; padding: 18px 20px;
      border: 3px solid var(--ink, #4a3f3a); border-radius: var(--wob-2, 18px); background: var(--butter, #f5dfa0); box-shadow: 3px 3px 0 var(--ink, #4a3f3a); }
    .nook-who button:nth-child(2n) { background: var(--pink, #f2c4c4); }
    .nook-who button.current { outline: 4px dashed var(--accent, #d9826f); outline-offset: 4px; }
    .nook-who button:active { transform: translate(2px, 2px); box-shadow: 1px 1px 0 var(--ink, #4a3f3a); }
    .nook-chip { position: fixed; left: 12px; bottom: 12px; z-index: 9999; font: 700 14px var(--body, sans-serif); cursor: pointer;
      color: var(--ink, #4a3f3a); background: var(--card, #fffaf1); border: 2px solid var(--ink, #4a3f3a); border-radius: 999px;
      padding: 6px 12px; box-shadow: 2px 2px 0 var(--shadow, #e2d4bf); opacity: .85; }
    .nook-chip:hover { opacity: 1; }`;
  document.head.appendChild(css);

  function remember(s) {
    try { localStorage.setItem(KEY, s); } catch { /* storage blocked: cookie still works */ }
    document.cookie = `nook_user=${encodeURIComponent(s)}; path=/; max-age=31536000; SameSite=Lax`;
  }

  function picker(first) {
    const wrap = document.createElement("div");
    wrap.className = "nook-who";
    wrap.innerHTML = `<div class="box"><h2></h2><p></p><div class="people"></div></div>`;
    wrap.querySelector("h2").textContent = T.who;
    wrap.querySelector("p").textContent = T.hint;
    for (const name of USERS) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = name;
      if (slug(name) === user) b.className = "current";
      b.addEventListener("click", () => {
        const chosen = slug(name);
        if (first) { user = chosen; wrap.remove(); start(); return; }
        if (chosen === user) { wrap.remove(); return; }
        // Switch: only change the remembered choice. Tidy Nook saves one last time
        // while the page unloads - that save must still go to the current person,
        // so the cookie is switched by start() on the next page, not here.
        try { localStorage.setItem(KEY, chosen); } catch { /* storage blocked */ }
        location.reload();
      });
      wrap.querySelector(".people").appendChild(b);
    }
    if (!first) wrap.addEventListener("click", (e) => { if (e.target === wrap) wrap.remove(); });
    document.body.appendChild(wrap);
  }

  function start() {
    remember(user);  // refresh the cookie (and fix it if it was cleared)
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "nook-chip";
    chip.title = T.sw;
    chip.textContent = `👤 ${nameOf(user)}`;
    chip.addEventListener("click", () => picker(false));
    document.body.appendChild(chip);
    const app = document.createElement("script");
    app.src = "app.js";
    document.body.appendChild(app);
  }

  if (user) start(); else picker(true);
})();
