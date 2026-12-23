/* The simulated call of the demo (templates/demo_call.html). Plain JavaScript, no libraries.
   What it does:
     * loads the puppet (static/puppet/, the real-time pack of the speak project) ONCE and gives each tile its own copy of the
       moving parts, so the pictures are in memory once;
     * reads static/demo/choreography.json (who talks and who reacts, when) and plays it in ONE shared loop on one clock:
       t = (now - t0) mod loop. Every seat is at rest at t = 0 and at the end, so the seam does not show;
     * the mouth of a speaker follows a made-up loudness (bursts like sentences, short pauses). There is NO sound: no
       audio element, no audio context, no microphone, no camera;
     * draws at 25 frames a second at most, and not at all while the tab is hidden; with "reduce motion" it draws one calm
       picture per tile and nothing moves;
     * the toolbar: the hand button raises the visitor's hand for a few seconds; mic, camera and share only say they are
       off in the demo; "Leave" is a plain link back to the personal page.
   Names and every other text are set with textContent (the names come escaped from the template anyway). */
(function () {
  "use strict";
  var root = document.getElementById("demo-call");
  if (!root) return;
  var FRAME_MS = 40;                 // 25 frames a second
  var HAND_SECONDS = 5;
  var reduce = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

  // ---------------------------------------------------------------- the toolbar
  var toast = document.getElementById("demo-call-toast"), toastTimer = 0;
  function say(text) {
    toast.textContent = text;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.hidden = true; }, 3200);
  }
  Array.prototype.forEach.call(root.querySelectorAll("[data-say]"), function (b) {
    b.addEventListener("click", function () { say(b.getAttribute("data-say")); });
  });
  var raise = document.getElementById("demo-call-raise"), hand = document.getElementById("demo-call-hand"),
      you = document.getElementById("demo-call-you"), handTimer = 0;
  function lower() {
    clearTimeout(handTimer);
    hand.hidden = true;
    you.classList.remove("dc-handup");
    raise.setAttribute("aria-pressed", "false");
  }
  raise.addEventListener("click", function () {
    if (!hand.hidden) { lower(); return; }
    hand.hidden = false;
    you.classList.add("dc-handup");
    raise.setAttribute("aria-pressed", "true");
    handTimer = setTimeout(lower, HAND_SECONDS * 1000);
  });

  // ---------------------------------------------------------------- the choreography (plain data)
  function readChoreography(data) {
    if (!data || !(data.loop >= 5 && data.loop <= 120) || !Array.isArray(data.seats) || !data.seats.length) throw new Error("choreography");
    return { loop: data.loop, seats: data.seats.map(function (events) {
      return (events || []).filter(function (e) { return e && e.length >= 4 && e[0] < e[1]; });
    }) };
  }
  function eventAt(events, t) {
    for (var i = 0; i < events.length; i++) { if (t >= events[i][0] && t < events[i][1]) return events[i]; }
    return null;
  }
  // how loud a made-up speaker is, t seconds into his turn: bursts of about a second with a short pause now and then
  function pretendLevel(seed, t, left) {
    var seg = Math.floor(t / 1.1), inSeg = t - seg * 1.1;
    var pause = Math.abs(Math.sin((seg + 1) * 12.9898 + seed * 78.233)) % 1 < 0.28 && inSeg > 0.8;
    if (pause) return 0;
    var a = 0.5 + 0.5 * Math.sin(t * (7 + seed % 3) + seed), b = 0.5 + 0.5 * Math.sin(t * 2.1 + seed * 1.7);
    return Math.min(1, (0.12 + 0.55 * a * (0.4 + 0.6 * b)) * Math.min(1, left / 0.25));     // the mouth closes at the end of a turn
  }

  // ---------------------------------------------------------------- the puppets
  function loadScript(url) {
    if (window.SpeakAvatar) return Promise.resolve();
    return new Promise(function (ok, no) {
      var s = document.createElement("script");
      s.src = url; s.onload = ok; s.onerror = function () { no(new Error("player")); };
      document.head.appendChild(s);
    });
  }
  function ownStatic(url) { return typeof url === "string" && url.indexOf("/static/") === 0 && url.indexOf("//") !== 0; }
  function copyOf(o) { return Object.assign(Object.create(Object.getPrototypeOf(o)), o); }

  // A second puppet that shares the first one's pictures (about 30 MB decoded) but has its own blinking, swaying and hands.
  // This reaches into the player's fields (static/puppet/avatar.js): if a regenerated player changes them, the check below
  // fails and every tile loads its own copy instead (more memory, same picture).
  function another(base) {
    var b = copyOf(base), rnd = function () { return Math.random() * 2 - 1; };
    b.hands = {}; b.within = {}; b.raisedBy = {};
    b.tiltW = Object.assign(copyOf(base.tiltW), { from: rnd(), to: rnd(), t: Math.random() * base.tiltW.every });
    b.swayW = Object.assign(copyOf(base.swayW), { from: rnd(), to: rnd(), t: Math.random() * base.swayW.every });
    b.clock = Math.random() * 10; b.last = 0;
    b.blinkAt = b.clock + 1 + Math.random() * 3; b.blinkUntil = 0; b.blink = 0;
    b.lookAt = b.clock + 2 + Math.random() * 3; b.lookUntil = 0;
    return b;
  }

  var tiles = Array.prototype.map.call(root.querySelectorAll(".dc-puppet"), function (node) {
    return { node: node, seat: parseInt(node.getAttribute("data-seat"), 10) || 0, cx: node.querySelector("canvas").getContext("2d"),
             avatar: null, speaking: false };
  });
  var plan = null, t0 = performance.now(), raf = 0, lastDraw = 0;

  function frame(ms) {
    raf = 0;
    if (document.hidden) return;                      // nothing is drawn while the tab is hidden (visibilitychange restarts us)
    raf = requestAnimationFrame(frame);
    if (ms - lastDraw < FRAME_MS) return;
    lastDraw = ms;
    var t = ((performance.now() - t0) / 1000) % plan.loop;
    tiles.forEach(function (tile) {
      if (!tile.avatar) return;
      var events = plan.seats[tile.seat % plan.seats.length], e = eventAt(events, t), talk = !!(e && e[2] === "talk");
      var level = talk ? pretendLevel(tile.seat + 1, t - e[0], e[1] - t) : 0;
      if (talk !== tile.speaking) { tile.speaking = talk; tile.node.classList.toggle("dc-speaking", talk); }
      tile.avatar.draw(tile.cx, level, ms, e ? e[3] : "", 0);
    });
  }
  function run() { if (!raf && plan && !reduce && !document.hidden) raf = requestAnimationFrame(frame); }
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { cancelAnimationFrame(raf); raf = 0; } else run();
  });

  function calm() {                                   // reduce motion: one still picture per tile, a closed smile
    tiles.forEach(function (tile) {
      for (var i = 0; i < 8; i++) tile.avatar.draw(tile.cx, 0, 1000 + i * 100, "smile", 0);
    });
  }

  function start(avatar, data) {
    plan = readChoreography(data);
    var ok = true;
    tiles.forEach(function (tile, i) {
      try {
        tile.avatar = i === 0 ? avatar : another(avatar);
        if (i) tile.avatar.draw(document.createElement("canvas").getContext("2d"), 0, 0, "", 0);   // a test draw: throws when the copy is broken
      } catch (e) { ok = false; }
    });
    if (!ok) throw new Error("copy");
    if (reduce) calm(); else { t0 = performance.now(); run(); }
  }

  if (!tiles.length || !ownStatic(root.getAttribute("data-player")) || !ownStatic(root.getAttribute("data-pack")) || !ownStatic(root.getAttribute("data-choreography"))) return;
  Promise.all([
    fetch(root.getAttribute("data-choreography")).then(function (r) { if (!r.ok) throw new Error("choreography"); return r.json(); }),
    loadScript(root.getAttribute("data-player")).then(function () { return window.SpeakAvatar.load(root.getAttribute("data-pack")); }),
  ]).then(function (both) {
    try { start(both[1], both[0]); }
    catch (e) {
      // the shared copy did not work: every tile gets its own puppet
      return Promise.all(tiles.slice(1).map(function () { return window.SpeakAvatar.load(root.getAttribute("data-pack")); })).then(function (more) {
        tiles.forEach(function (tile, i) { tile.avatar = i === 0 ? both[1] : more[i - 1]; });
        plan = readChoreography(both[0]);
        if (reduce) calm(); else { t0 = performance.now(); run(); }
      });
    }
  }).catch(function () {
    // no pictures or no plan: the dark tiles with the names stay; the toolbar still works
    say("The pictures could not load. The call is only a demo anyway.");
  });
})();
