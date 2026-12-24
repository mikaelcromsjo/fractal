/* Guided banner for the dashboard (Telegram Mini App and web).
   Information only: one sentence and the progress. No action buttons (the page's own buttons do the work).
   "Got it" folds the banner to a thin strip; the choice is remembered for this guidance (sessionStorage), so it
   survives "Update View" reloading the page. It opens again by itself when the guidance changes.
   The time left in the round is written into #round-time in the page's status panel (if the page has one).
   The server decides what to say (services/guidance.py via GET /api/v1/guidance); this file only draws it.
   It reads the dashboard's globals currentUserId / currentFractalId once they are set. */
(function () {
  "use strict";
  var box = document.getElementById("guide-banner");
  if (!box) return;
  var skew = 0, endsAt = null, lastKey = "", busy = false, refreshTimer = null, current = null;
  var STORE = "fractal_guide_folded";

  function ctx() {
    try {
      var u = typeof currentUserId !== "undefined" ? currentUserId : null;
      var f = typeof currentFractalId !== "undefined" ? currentFractalId : null;
      return u && f ? { user: u, fractal: f } : null;
    } catch (e) { return null; }
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }

  function human(ms) {
    var s = Math.max(0, Math.floor(ms / 1000));
    var d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (d >= 1) return d + (d === 1 ? " day " : " days ") + h + (h === 1 ? " hour" : " hours");
    if (h >= 1) return h + (h === 1 ? " hour " : " hours ") + m + " min";
    return m + ":" + (sec < 10 ? "0" : "") + sec;
  }

  // the clock lives in the app's status panel, not in the banner
  function tick() {
    var t = document.getElementById("round-time");
    if (!t) return;
    if (!endsAt) { t.textContent = ""; return; }
    var left = endsAt - (Date.now() + skew);
    t.textContent = left > 0 ? "Time left: " + human(left) : "Round ending";
  }
  setInterval(tick, 1000);

  // ---- "Got it": folded or open, per guidance
  function folded(gkey) { try { return sessionStorage.getItem(STORE) === gkey; } catch (e) { return false; } }
  function fold(gkey, on) {
    try { if (on) sessionStorage.setItem(STORE, gkey); else sessionStorage.removeItem(STORE); } catch (e) { /* no storage: not remembered */ }
  }

  // ---- drawing
  function draw(a) {
    box.textContent = "";
    endsAt = a.round_ends_at ? Date.parse(a.round_ends_at) : null;
    tick();
    if (!a.text) { box.hidden = true; return; }
    var gkey = [a.step, a.text].join("|");
    if (folded(gkey)) {
      var thin = el("button", "gb-thin");
      thin.type = "button";
      thin.setAttribute("aria-expanded", "false");
      thin.appendChild(el("span", "gb-thin-text", a.text));
      thin.appendChild(el("span", "gb-thin-open", "Show"));
      thin.addEventListener("click", function () { fold(gkey, false); draw(current || a); });
      box.appendChild(thin);
      box.hidden = false;
      return;
    }
    var wrap = el("div", "gb-box");
    wrap.setAttribute("role", "status");
    wrap.setAttribute("aria-live", "polite");
    wrap.appendChild(el("p", "gb-text", a.text));
    if (a.progress && a.progress.total > 0) {
      wrap.appendChild(el("p", "gb-progress", a.progress.label));
      var bar = el("div", "gb-bar"), fill = el("span");
      fill.style.width = Math.round(100 * a.progress.done / a.progress.total) + "%";
      bar.appendChild(fill);
      wrap.appendChild(bar);
    }
    var row = el("div", "gb-row");
    if (a.video) {
      // The call lives on the personal page (its link carries the person's own key). The server never gives that link to
      // the banner; the browser remembers it from "Open my Circle" on that page (localStorage.fractal_me_path).
      var me = ""; try { me = localStorage.getItem("fractal_me_path") || ""; } catch (e) { me = ""; }
      if (/^\/m\/[A-Za-z0-9_-]{1,40}\/me\/[A-Za-z0-9_-]{16,64}$/.test(me)) {
        var call = el("a", "gb-link", "Join your Circle's call");
        call.href = me;
        row.appendChild(call);
      } else {
        wrap.appendChild(el("p", "gb-note", "Your Circle also has a video call. Open the link from your email or Telegram message to join it."));
      }
    }
    var got = el("button", "gb-link gb-got", "Got it");
    got.type = "button";
    got.setAttribute("aria-expanded", "true");
    got.addEventListener("click", function () { fold(gkey, true); draw(current || a); });
    row.appendChild(got);
    wrap.insertBefore(row, wrap.children[1] || null);    // beside the sentence, not on a line of its own
    box.appendChild(wrap);
    box.hidden = false;
  }

  // ---- polling
  function refresh() {
    var c = ctx();
    if (!c || busy || document.hidden) return;
    busy = true;
    fetch("/api/v1/guidance?user_id=" + encodeURIComponent(c.user) + "&fractal_id=" + encodeURIComponent(c.fractal), { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (a) {
        busy = false;
        if (!a || !a.ok) return;
        if (a.server_time) skew = Date.parse(a.server_time) - Date.now();
        current = a;
        var key = [a.step, a.text, a.progress && a.progress.label, a.round_ends_at, a.video].join("|");
        if (key !== lastKey) { lastKey = key; draw(a); }
      })
      .catch(function () { busy = false; });
  }
  function soon() { clearTimeout(refreshTimer); refreshTimer = setTimeout(refresh, 1500); }

  setInterval(refresh, 15000);
  setInterval(function () { if (!lastKey) refresh(); }, 1500);   // until the dashboard has finished signing in
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
  document.addEventListener("click", soon);     // a rating, a comment, a pick: look again shortly
  document.addEventListener("change", soon);
})();
