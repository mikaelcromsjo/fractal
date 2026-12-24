/* Guided banner for the dashboard (Telegram Mini App and web).
   One sentence, one button, progress and the time left in the round. The server decides
   what to say (services/guidance.py via GET /api/v1/guidance); this file only draws it.
   It reads the dashboard's globals currentUserId / currentFractalId once they are set and
   touches nothing else on the page except by clicking the dashboard's own buttons. */
(function () {
  "use strict";
  var box = document.getElementById("guide-banner");
  if (!box) return;
  var skew = 0, endsAt = null, timeEl = null, lastKey = "", busy = false, refreshTimer = null;
  var collapsed = false, collapsedFor = "";   // "Got it" folds the panel to a thin strip until the guidance changes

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

  function tick() {
    if (!timeEl || !endsAt) return;
    var left = endsAt - (Date.now() + skew);
    timeEl.textContent = left > 0 ? "Time left in this round: " + human(left) : "This round is ending now.";
  }
  setInterval(tick, 1000);

  // ---- what the button does (clicks the dashboard's own controls; never changes data itself)
  function firstUnrated() {
    var me = ctx() ? String(ctx().user) : "";
    var cards = document.querySelectorAll(".proposal-card[data-proposal-id]");
    for (var i = 0; i < cards.length; i++) {
      var c = cards[i], id = c.dataset.proposalId;
      if (!c.querySelector("#star-rating-" + id + " .star.active") && String(c.dataset.owner) !== me) return c;
      var ratings = c.querySelectorAll(".comment-star-rating");
      for (var j = 0; j < ratings.length; j++) if (!ratings[j].querySelector(".star.active")) return ratings[j];
    }
    return null;
  }
  function scrollTo(node) { if (node && node.scrollIntoView) node.scrollIntoView({ behavior: "smooth", block: "center" }); }

  var ACTIONS = {
    write: function () {
      var b = document.getElementById("add-proposal-btn");
      if (b && b.offsetParent !== null) b.click();
      var f = document.getElementById("proposal-form");
      scrollTo(f && f.offsetParent !== null ? f : b);
      var n = document.getElementById("proposal-desc");
      if (n && n.offsetParent !== null) n.focus();
    },
    rate: function () {
      var target = firstUnrated();
      if (target) return scrollTo(target);
      if (typeof getNextCard === "function") getNextCard();
    },
    reps: function () {
      var card = document.querySelector(".rep-vote-card");
      if (card) return scrollTo(card);
      if (typeof getRepVoteCard === "function" && typeof currentGroupId !== "undefined") getRepVoteCard(currentGroupId);
    },
    result: function () {
      var c = ctx();
      if (c) window.open("/api/v1/fractals/" + encodeURIComponent(c.fractal) + "/tree_view", "_blank");
    },
    reload: function () { location.reload(); }
  };

  // ---- drawing
  function draw(a, note) {
    box.textContent = "";
    timeEl = null;
    endsAt = a.round_ends_at ? Date.parse(a.round_ends_at) : null;
    if (!a.text) { box.hidden = true; return; }
    var gkey = [a.step, a.text].join("|");
    if (gkey !== collapsedFor) { collapsedFor = gkey; collapsed = false; }   // new guidance: show it in full again
    if (collapsed) {
      var thin = el("button", "gb-thin");
      thin.type = "button";
      thin.setAttribute("aria-expanded", "false");
      thin.appendChild(el("span", "gb-thin-text", a.text));
      timeEl = el("span", "gb-time");
      thin.appendChild(timeEl);
      thin.appendChild(el("span", "gb-thin-open", "Show"));
      thin.addEventListener("click", function () { collapsed = false; draw(current || a, note); });
      box.appendChild(thin);
      box.hidden = false;
      tick();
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
    if (a.button && ACTIONS[a.button.action]) {
      var b = el("button", "gb-btn", a.button.label);
      b.type = "button";
      b.addEventListener("click", ACTIONS[a.button.action]);
      row.appendChild(b);
    }
    if (a.video) {
      // The call lives on the personal page (its link carries the person's own key). The server never gives that link to
      // the banner; the browser remembers it from "Open my Circle" on that page (localStorage.fractal_me_path).
      var me = ""; try { me = localStorage.getItem("fractal_me_path") || ""; } catch (e) { me = ""; }
      if (/^\/m\/[A-Za-z0-9_-]{1,40}\/me\/[A-Za-z0-9_-]{16,64}$/.test(me)) {
        var call = el("a", "gb-btn", "Join your Circle's call");
        call.href = me;
        row.appendChild(call);
      } else {
        wrap.appendChild(el("p", "gb-note", "Your Circle also has a video call. Open the link from your email or Telegram message to join it."));
      }
    }
    if (endsAt) { timeEl = el("span", "gb-time"); row.appendChild(timeEl); }
    if (a.can_ask_help) {
      var s = el("button", "gb-link", "I'm stuck");
      s.type = "button";
      s.addEventListener("click", function () { askForHelp(s); });
      row.appendChild(s);
    }
    var got = el("button", "gb-link gb-got", "Got it");
    got.type = "button";
    got.setAttribute("aria-expanded", "true");
    got.addEventListener("click", function () { collapsed = true; draw(current || a); });
    row.appendChild(got);
    wrap.appendChild(row);
    if (note) wrap.appendChild(el("p", "gb-note", note));
    box.appendChild(wrap);
    box.hidden = false;
    tick();
  }

  var current = null;
  function askForHelp(button) {
    var c = ctx();
    if (!c) return;
    button.disabled = true;
    fetch("/api/v1/guidance/stuck", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user_id: c.user, fractal_id: c.fractal })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; });
    }).then(function (res) {
      var msg = res.ok ? "We told the host. Someone will help you soon."
        : res.status === 429 ? "You already asked a moment ago. The host has your message. Please wait a few minutes before asking again."
        : "We could not reach the host just now. Please try again in a minute.";
      if (current) draw(current, msg);
    }).catch(function () { if (current) draw(current, "We could not reach the server. Please try again."); });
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
        var key = [a.step, a.text, a.progress && a.progress.label, a.round_ends_at, a.can_ask_help, a.video].join("|");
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
