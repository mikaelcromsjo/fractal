/* The demo director: the floating bar that walks a visitor through the demo script ("Step 3 of 10" and ONE big button).
   (Now a thin footer: step lines, "Step n of N" and one button. The words are in a top panel, #demo-top.)
   Loaded only on demo pages: the invite page and the personal page of a demo meeting (templates/meeting_base.html,
   `demo` set by routers/meeting_pages.py) and the Circle page when it is opened as /app?fractal_id=<id>&demo=1.
   It never decides anything: the server (services/demo_service.py) says where the visitor is and what the button does;
   this file draws that and presses the button. Plain JavaScript, no libraries.

   Public bits:
     window.FMDemo.renderOpening(box, opening, done)   draws the opening (the speaking puppet, timed captions, Skip) into `box`;
                                                       opening = state.opening {title, text, captions[], version, audio, seconds,
                                                       cues{captions[], moods[]}, player, pack}; calls done() when it has played
                                                       or was skipped (the "Go to my Circle" button is off until then).
     window.FMDemo.prime()                             wakes the sound; called inside the click that starts the opening.
     window.FMDemo.state                               the last state from the server. */
(function () {
  "use strict";
  var FMDemo = (window.FMDemo = window.FMDemo || {});
  FMDemo.state = null;

  // ---------------------------------------------------------------- where are we, who are we
  function locate() {
    var m = location.pathname.match(/^\/m\/([A-Za-z0-9_-]{1,40})\/me\/([A-Za-z0-9._~-]{12,64})\/?$/);
    if (m) return { page: "me", slug: m[1], token: m[2] };
    m = location.pathname.match(/^\/demo\/([A-Za-z0-9_-]{1,40})\/call\/([A-Za-z0-9._~-]{12,64})\/?$/);
    if (m) return { page: "call", slug: m[1], token: m[2] };      // the simulated call: a step of the video version
    m = location.pathname.match(/^\/m\/([A-Za-z0-9_-]{1,40})\/?$/);
    if (m) return { page: "invite", slug: m[1], token: null };
    if (/^\/app\/?$/.test(location.pathname)) {
      try {
        var saved = JSON.parse(localStorage.getItem("fractal_demo") || "null");
        var want = new URLSearchParams(location.search).get("fractal_id");
        var p = saved && saved.me_path && saved.me_path.match(/^\/m\/([A-Za-z0-9_-]{1,40})\/me\/([A-Za-z0-9._~-]{12,64})$/);
        // only for the demo this browser is playing: a stale key never shows a bar on another meeting
        if (p && String(saved.fid) === String(want)) return { page: "circle", slug: p[1], token: p[2] };
      } catch (e) { /* no storage: no bar on the Circle page */ }
    }
    return null;
  }
  var where = locate();
  if (!where) return;
  var API = "/api/v1/demo/" + where.slug + (where.token ? "/" + where.token : "");

  function call(method, url, body) {
    var opts = { method: method, headers: { "Accept": "application/json" }, cache: "no-store" };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) { return { ok: r.ok, status: r.status, data: data }; });
    }).catch(function () { return { ok: false, status: 0, data: {} }; });
  }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }
  function plain(res) {
    var d = (res && res.data && res.data.detail) || {};
    if (res.status === 0) return "We could not reach the server. Check your internet and try again.";
    if (res.status === 429) return "That was a lot of tries. Please wait a minute.";
    return (typeof d === "string" ? d : d.message) || "Something went wrong. Please try again.";
  }

  // ---------------------------------------------------------------- the bar
  var bar = el("div", "dm-bar"), busy = false, autoKey = "", lastSig = null, lastStage = null;
  bar.id = "demo-bar";
  bar.setAttribute("role", "region");
  bar.setAttribute("aria-label", "Demo guide");
  document.addEventListener("DOMContentLoaded", function () {
    document.body.appendChild(bar);
    document.body.classList.add("demo-on");
    start();
  });
  if (document.readyState !== "loading") { document.body.appendChild(bar); document.body.classList.add("demo-on"); start(); }

  function typing() {
    var a = document.activeElement;
    return !!(a && (a.tagName === "TEXTAREA" || a.tagName === "INPUT" || a.isContentEditable));
  }

  function openCircle(ev) {
    var s = FMDemo.state;
    try {
      if (s && s.web_id) localStorage.setItem("fractal_web_id", s.web_id);
      if (where.token) localStorage.setItem("fractal_me_path", "/m/" + where.slug + "/me/" + where.token);
    } catch (e) { /* the link still opens the app */ }
  }

  // The bottom bar is a thin footer on every page and every step: the coloured step lines, "Step n of N", ONE button.
  // Everything that needs words (title, text, reminders, summary, extra links) goes in the top panel (#demo-top). On the
  // Circle page the top is the guide banner (static/guide_banner.js), so no demo panel is drawn there.
  var top = el("div", "dm-top"), foldedFor = "";
  top.id = "demo-top";
  top.setAttribute("role", "region");
  top.setAttribute("aria-label", "Demo guide");
  var FOLD = "fractal_demo_folded";
  function isFolded(k) { try { return sessionStorage.getItem(FOLD) === k; } catch (e) { return foldedFor === k; } }
  function setFolded(k, on) {
    foldedFor = on ? k : "";
    try { if (on) sessionStorage.setItem(FOLD, k); else sessionStorage.removeItem(FOLD); } catch (e) { /* not remembered */ }
  }

  // is this exact heading already written on the page itself (not in our own panels)?
  function onPage(text) {
    var main = document.querySelector("main") || document.body, t = String(text || "").trim().toLowerCase();
    if (!t) return false;
    var nodes = main.querySelectorAll("h1, h2, .status, .lead");
    for (var i = 0; i < nodes.length; i++) {
      var n = (nodes[i].textContent || "").trim().toLowerCase();
      if (n === t || n.indexOf(t) === 0) return true;
    }
    return false;
  }

  function drawTop(s, links) {
    top.textContent = "";
    var key = s.step + "|" + s.title;
    if (isFolded(key)) {
      var thin = el("button", "dm-top-thin");
      thin.type = "button";
      thin.setAttribute("aria-expanded", "false");
      thin.appendChild(el("span", "dm-top-thin-text", s.title));
      thin.appendChild(el("span", "dm-top-open", "Show"));
      thin.addEventListener("click", function () { setFolded(key, false); drawTop(FMDemo.state, links); });
      top.appendChild(thin);
      return;
    }
    if (!onPage(s.title)) top.appendChild(el("p", "dm-title", s.title));     // the page may already say it ("You are checked in")
    top.appendChild(el("p", "dm-text", where.page === "call" && s.call_text ? s.call_text : s.text));
    if (s.reminders && s.reminders.length) {
      top.appendChild(el("p", "dm-small", "A real meeting would have sent you these. Nothing was sent:"));
      var ul = el("ul", "dm-summary");
      s.reminders.forEach(function (t) { ul.appendChild(el("li", null, t)); });
      top.appendChild(ul);
    }
    if (s.summary && s.summary.length) {
      var sum = el("ul", "dm-summary");
      s.summary.forEach(function (t) { sum.appendChild(el("li", null, t)); });
      top.appendChild(sum);
    }
    var row = el("div", "dm-top-row");
    links.forEach(function (l) { row.appendChild(l); });
    var got = el("button", "dm-top-got", "Got it");
    got.type = "button";
    got.setAttribute("aria-expanded", "true");
    got.addEventListener("click", function () { setFolded(key, true); drawTop(FMDemo.state, links); });
    row.appendChild(got);
    top.appendChild(row);
  }

  // the call page is full screen: tell its CSS how tall the two bars are, so the call sits between them
  function fit() {
    var root = document.documentElement.style;
    root.setProperty("--dm-top-h", (top.parentNode ? top.offsetHeight : 0) + "px");
    root.setProperty("--dm-bar-h", bar.offsetHeight + "px");
  }
  window.addEventListener("resize", fit);

  function link(label, href, cls, extra) {
    var x = el("a", cls, label);
    x.href = href;
    if (extra) extra(x);
    return x;
  }

  function draw(s) {
    FMDemo.state = s;
    bar.textContent = "";
    var onCircle = where.page === "circle";
    // "Open my Circle", "Join your Circle's call" and the video note are already on the personal page (and the Circle page
    // has its own buttons), so the top panel repeats none of them. Only the links the page lacks stay (Play again ...).
    var links = [];
    (s.links || []).forEach(function (l) { links.push(link(l.label, l.href, "dm-link")); });

    // the footer: step lines, "Step n of N", the step button (none while the opening plays). Links stay in the top panel.
    var line = el("div", "dm-line");
    var dots = el("div", "dm-dots");
    for (var i = 1; i <= s.total; i++) dots.appendChild(el("i", i < s.step ? "dm-done" : (i === s.step ? "dm-now" : "")));
    bar.appendChild(dots);
    line.appendChild(el("span", "dm-step", "Step " + s.step + " of " + s.total));
    if (s.pending) line.appendChild(el("span", "dm-wait", "Waiting for the others…"));
    var row = el("div", "dm-row");
    if (s.stage === "call" && where.page === "me" && s.call_path) {      // the step is "start with the call": the button goes there
      var join = el("a", "dm-btn dm-primary", "Join the call");
      join.id = "demo-join-call";
      join.href = s.call_path;
      row.appendChild(join);
    } else if (s.button && s.stage !== "opening") {          // the opening has its own "Go to my Circle" under the video
      var b = el("button", "dm-btn dm-primary", s.button.label);
      b.type = "button";
      b.id = "demo-step-btn";
      b.disabled = busy;
      b.addEventListener("click", function () { press(s); });
      row.appendChild(b);
    } else if (onCircle && s.stage === "done" && s.me_path) {
      // the Circle page has no top panel of ours: "Completed" goes to the personal page, which has the summary and
      // "Make your own meeting" / "Play again"
      var fin = el("a", "dm-btn dm-primary", "Completed");
      fin.href = s.me_path;
      row.appendChild(fin);
    }
    line.appendChild(row);
    bar.appendChild(line);

    if (onCircle) { if (top.parentNode) top.parentNode.removeChild(top); }
    else {
      if (!top.parentNode) document.body.insertBefore(top, document.body.firstChild);
      drawTop(s, links);
    }
    fit();
    if (s.stage === "opening" && s.opening) drawOpening(s.opening);
    else removeOpening();
  }

  // ---------------------------------------------------------------- the opening: the puppet speaks, captions underneath
  // The picture is the real-time puppet of /srv/apps/speak (static/puppet/, see DEPLOY-meetings.md "Demo: the puppet"). The
  // narration is ONE voice file (static/demo/opening.mp3, made once by scripts/make_demo_narration.py); its loudness,
  // read through an AnalyserNode, moves the mouth. static/demo/opening.json (sent to us as opening.cues) has the timed
  // captions and the moods (wave, point, open, ...). Nothing here can leave the visitor stuck: with no sound (blocked, a
  // phone on mute, a failed download, reduced motion) the captions run on a timer and the puppet "talks" without a voice.
  var openingKey = "";
  var FACE_WIDE = 1.4;              // the hands reach outside the face's square: the canvas is wider than tall
  var CAPTION_FALLBACK = 3.4;       // seconds per plain caption when there are no timed cues
  var stopOpening = null;

  function removeOpening() {
    var old = document.getElementById("demo-opening");
    if (stopOpening) { try { stopOpening(); } catch (e) { /* already gone */ } stopOpening = null; }
    if (old) old.parentNode.removeChild(old);
    openingKey = "";
  }
  FMDemo.openingDone = false;

  // One audio context for the page, made (and woken) inside a click: phones allow sound only after a tap.
  var audio = { ctx: null, analyser: null, buffers: {} };
  FMDemo.prime = function () {
    try {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      if (!audio.ctx) {
        try { if (navigator.audioSession) navigator.audioSession.type = "playback"; } catch (e) { /* older phone */ }
        audio.ctx = new AC();
        audio.analyser = audio.ctx.createAnalyser();
        audio.analyser.fftSize = 256;
        audio.analyser.smoothingTimeConstant = 0.5;
        audio.analyser.connect(audio.ctx.destination);
      }
      if (audio.ctx.state !== "running") audio.ctx.resume();
      var blip = audio.ctx.createBufferSource();      // a silent moment: wakes the sound on iPhones
      blip.buffer = audio.ctx.createBuffer(1, 1, 22050);
      blip.connect(audio.ctx.destination);
      blip.start(0);
    } catch (e) { /* no sound: the opening runs on captions */ }
  };

  function ownStatic(url) { return typeof url === "string" && url.indexOf("/static/") === 0 && url.indexOf("//") !== 0; }

  function loadScriptOnce(url) {
    if (window.SpeakAvatar) return Promise.resolve();
    if (FMDemo.playerLoading) return FMDemo.playerLoading;
    FMDemo.playerLoading = new Promise(function (ok, no) {
      var s = document.createElement("script");
      s.src = url;
      s.onload = ok;
      s.onerror = function () { FMDemo.playerLoading = null; no(new Error("player")); };
      document.head.appendChild(s);
    });
    return FMDemo.playerLoading;
  }

  function fetchVoice(url) {
    if (audio.buffers[url]) return Promise.resolve(audio.buffers[url]);
    return fetch(url).then(function (r) {
      if (!r.ok) throw new Error("voice");
      return r.arrayBuffer();
    }).then(function (data) {
      return new Promise(function (ok, no) { audio.ctx.decodeAudioData(data, ok, no); });
    }).then(function (buffer) { audio.buffers[url] = buffer; return buffer; });
  }

  // timed captions and moods; plain strings (no timing) become the same shape
  function cuesOf(opening) {
    var c = opening.cues;
    if (c && c.captions && c.captions.length && opening.seconds) {
      return { captions: c.captions, moods: c.moods || [], seconds: opening.seconds };
    }
    var caps = [], moods = [{ t: 0, mood: "smile" }], t = 0.5;
    (opening.captions || []).forEach(function (text, i, all) {
      caps.push({ t: t, end: t + CAPTION_FALLBACK, text: text });
      moods.push({ t: t, mood: i === 0 ? "wave" : (i === all.length - 1 ? "open" : (i % 2 ? "point" : "open")) });
      t += CAPTION_FALLBACK + 0.3;
    });
    moods.push({ t: t, mood: "smile" });
    return { captions: caps, moods: moods, seconds: t + 1 };
  }
  function moodAt(cues, t) {
    var m = "";
    for (var i = 0; i < cues.moods.length; i++) { if (cues.moods[i].t <= t) m = cues.moods[i].mood; else break; }
    return m;
  }
  function captionAt(cues, t) {
    for (var i = 0; i < cues.captions.length; i++) {
      var c = cues.captions[i];
      if (t >= c.t && t < c.end + 0.25) return c.text;
    }
    return "";
  }
  // a mouth that moves without a voice: bursts of talk inside each caption, short pauses between
  function pretendLevel(cues, t) {
    for (var i = 0; i < cues.captions.length; i++) {
      var c = cues.captions[i];
      if (t >= c.t && t < c.end) {
        var burst = 0.5 + 0.5 * Math.sin(t * 2.7 + i);
        var wob = 0.5 + 0.5 * Math.sin(t * 13 + i * 2);
        return burst < 0.12 ? 0 : 0.18 + 0.4 * wob * burst;
      }
    }
    return 0;
  }

  FMDemo.renderOpening = function (box, opening, done, go) {
    var cues = cuesOf(opening);
    var still = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    var alive = true, finished = false, avatar = null, source = null, raf = 0, voiceAsked = false;
    var run = { mode: "timer", t0: performance.now() };
    var levelBuf = new Uint8Array(128);

    box.appendChild(el("h2", null, opening.title));
    var stage = el("div", "dm-stage");
    var canvas = document.createElement("canvas");
    canvas.className = "dm-puppet";
    canvas.width = 720; canvas.height = 514;                    // the pack is 512 px: no need for more
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", "A friendly puppet who guides you through the meeting");
    stage.appendChild(canvas);
    box.appendChild(stage);
    var cap = el("p", "dm-caption");
    cap.setAttribute("aria-live", "polite");
    box.appendChild(cap);
    var row = el("div", "dm-opening-row");
    var play = el("button", "dm-btn dm-primary", "Tap to hear the welcome");
    play.type = "button"; play.id = "demo-opening-play"; play.hidden = true;
    // with `go` (the real demo) the one button under the video is "Go to my Circle": it stops the welcome if it still plays,
    // then goes on. Without it (older callers) it is a plain "Skip".
    var skip = el("button", go ? "dm-btn dm-primary" : "dm-btn", go ? "Go to my Circle" : "Skip");
    skip.type = "button"; skip.id = "demo-opening-skip";
    row.appendChild(play); row.appendChild(skip);
    box.appendChild(row);

    function now() { return run.mode === "audio" ? audio.ctx.currentTime - run.t0 : (performance.now() - run.t0) / 1000; }
    function level() {
      if (run.mode === "audio" && source) {
        audio.analyser.getByteTimeDomainData(levelBuf);
        var sum = 0;
        for (var i = 0; i < levelBuf.length; i++) { var v = (levelBuf[i] - 128) / 128; sum += v * v; }
        return Math.min(1, Math.sqrt(sum / levelBuf.length) * 4);
      }
      return pretendLevel(cues, now());
    }

    function finish() {
      if (finished) return;
      finished = true;
      if (source) { try { source.onended = null; source.stop(); } catch (e) { /* already stopped */ } source = null; }
      play.hidden = true; if (!go) skip.hidden = true;
      cap.hidden = true;
      done();
    }
    var woke = function () { if (!source && !finished && alive && audio.ctx.state === "running") tryVoice(false); };
    if (audio.ctx) audio.ctx.addEventListener("statechange", woke);    // the sound woke up a moment after the tap
    stopOpening = function () {
      alive = false;
      cancelAnimationFrame(raf);
      if (audio.ctx) audio.ctx.removeEventListener("statechange", woke);
      if (source) { try { source.onended = null; source.stop(); } catch (e) { /* already stopped */ } source = null; }
    };
    skip.addEventListener("click", function () { finish(); if (go) go(); });

    function startTimer() { run.mode = "timer"; run.t0 = performance.now(); }
    function startVoice(buffer) {
      if (finished || !alive) return;
      var s = audio.ctx.createBufferSource();
      s.buffer = buffer;
      s.connect(audio.analyser);
      s.onended = function () { if (source === s) finish(); };
      source = s;
      run.mode = "audio";
      run.t0 = audio.ctx.currentTime + 0.05;
      s.start(run.t0);
      play.hidden = true;
    }
    function tryVoice(fromTap) {
      if (still || !ownStatic(opening.audio) || !(window.AudioContext || window.webkitAudioContext)) return;   // no voice here
      if (!audio.ctx || audio.ctx.state !== "running") { play.hidden = false; return; }   // blocked: captions run, one tap turns the voice on
      if (voiceAsked && !fromTap) return;
      voiceAsked = true;
      fetchVoice(opening.audio).then(function (buffer) {
        if (fromTap && source) { source.onended = null; try { source.stop(); } catch (e) { /* done */ } source = null; }
        startVoice(buffer);
      }).catch(function () { play.hidden = true; });       // no voice file: captions only
    }
    play.addEventListener("click", function () {
      FMDemo.prime();
      if (!audio.ctx) { play.hidden = true; return; }
      audio.ctx.resume().then(function () { tryVoice(true); });
    });

    function frame(ms) {
      if (!alive || !document.body.contains(box)) return;
      var t = now();
      if (!finished) {
        var text = captionAt(cues, t);
        if (text !== cap.textContent) cap.textContent = text;
        if (run.mode === "timer" && t >= cues.seconds) finish();
      }
      if (avatar && !document.hidden) avatar.draw(canvas.getContext("2d"), finished ? 0 : (still ? 0 : level()), ms, finished ? "smile" : (still ? "smile" : moodAt(cues, Math.max(t, 0))), 0);
      if (!still || !avatar) raf = requestAnimationFrame(frame);
    }

    // the puppet: its pictures load while the captions already run
    if (ownStatic(opening.player) && ownStatic(opening.pack)) {
      loadScriptOnce(opening.player).then(function () { return window.SpeakAvatar.load(opening.pack); }).then(function (a) {
        avatar = a;
        if (still) {                                  // reduced motion: one calm picture, no loop
          for (var i = 0; i < 8; i++) a.draw(canvas.getContext("2d"), 0, 1000 + i * 100, "smile", 0);   // a few frames: the smile settles
        }
      }).catch(function () { canvas.hidden = true; });  // no pictures: captions and voice still work
    } else canvas.hidden = true;

    if (still) {                                       // captions only, on a timer, no voice, no moving picture
      cap.textContent = captionAt(cues, 0);
      var tick = setInterval(function () {
        if (!alive || finished) { clearInterval(tick); return; }
        var t = now();
        cap.textContent = captionAt(cues, t);
        if (t >= cues.seconds) { clearInterval(tick); finish(); }
      }, 400);
    } else raf = requestAnimationFrame(frame);
    startTimer();
    tryVoice(false);      // starts the voice only if a tap has already woken the sound; otherwise the "Tap" button shows
  };

  function drawOpening(opening) {
    var key = opening.title + "|" + opening.version;
    if (openingKey === key && document.getElementById("demo-opening")) return;
    removeOpening();
    openingKey = key;
    var wrap = el("div", "dm-opening");
    wrap.id = "demo-opening";
    wrap.setAttribute("data-version", opening.version || "standard");
    var box = el("div", "dm-opening-box");
    wrap.appendChild(box);
    document.body.appendChild(wrap);
    FMDemo.openingDone = false;
    FMDemo.renderOpening(box, opening, function () { FMDemo.openingDone = true; }, function () { press(FMDemo.state); });
  }

  // ---------------------------------------------------------------- time flies
  function flyOverlay(moments) {
    return new Promise(function (resolve) {
      if (!moments || !moments.length) return resolve();
      var o = el("div", "dm-fly");
      o.setAttribute("role", "status");
      var t = el("p", "dm-fly-text");
      o.appendChild(t);
      document.body.appendChild(o);
      var i = 0;
      (function next() {
        if (i >= moments.length) { document.body.removeChild(o); return resolve(); }
        t.textContent = moments[i++];
        t.classList.remove("dm-pop"); void t.offsetWidth; t.classList.add("dm-pop");
        setTimeout(next, 1100);
      })();
    });
  }

  // ---------------------------------------------------------------- pressing the button
  function press(s) {
    if (busy) return;
    busy = true;
    if (s.button && (s.button.action === "open_opening" || s.button.action === "start")) FMDemo.prime();   // a tap wakes the sound
    var btn = document.getElementById("demo-step-btn") || document.getElementById("demo-opening-skip");
    var label = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "One moment…"; }
    call("POST", API + "/step", { from: s.step, action: s.button ? s.button.action : s.auto }).then(function (res) {
      busy = false;
      if (!res.ok) { draw(s); if (btn) { btn.disabled = false; btn.textContent = label; } showError(plain(res)); return; }
      var moments = res.data.moments;
      return flyOverlay(moments).then(function () { after(res.data); });
    });
  }
  function showError(text) { var p = el("p", "dm-error", text); p.setAttribute("role", "alert"); bar.appendChild(p); }

  function after(state) {
    if (where.page === "call" && state.stage !== "call" && state.me_path) { location.href = state.me_path; return; }
    draw(state);
    seen(state, true);
  }

  // ---------------------------------------------------------------- following the server
  function seen(s, forced) {
    var sig = s.stage + "|" + s.cards;
    var changed = lastSig !== null && sig !== lastSig;
    var stageChanged = lastStage !== null && s.stage !== lastStage;
    lastSig = sig; lastStage = s.stage;
    if (where.page === "me" && window.FM && FM.refreshLive && (stageChanged || forced)) FM.refreshLive();
    // The meeting is over: reload the Circle page once so the voting controls are gone (it opens in its "closed" view).
    if (where.page === "circle" && stageChanged && s.stage === "done") { location.reload(); return; }
    // New ideas or comments on the Circle page: never reload by itself; the page's "Update View" button flashes and the
    // visitor presses it when ready (the guide banner remembers whether it was folded).
    if (where.page === "circle" && changed && typeof window.onNewCardsWebhook === "function") window.onNewCardsWebhook();
    if (s.auto && !busy) {
      var key = s.step + ":" + s.auto;
      if (key !== autoKey) {
        autoKey = key;
        call("POST", API + "/step", { from: s.step, action: s.auto }).then(function (res) { if (res.ok) { draw(res.data); seen(res.data, false); } });
      }
    }
  }

  function poll() {
    if (document.hidden || busy) return;
    if (!where.token) {
      call("GET", API).then(function (res) { if (res.ok) drawInvite(res.data); });
      return;
    }
    call("GET", API).then(function (res) {
      if (res.status === 404 || res.status === 403) { gone(); return; }
      if (!res.ok) return;
      try {
        localStorage.setItem("fractal_demo", JSON.stringify({ me_path: "/m/" + where.slug + "/me/" + where.token, fid: res.data.fractal_id }));
      } catch (e) { /* the Circle page just shows no bar */ }
      if (FMDemo.state && FMDemo.state.step === res.data.step && FMDemo.state.text === res.data.text &&
          FMDemo.state.cards === res.data.cards && !!FMDemo.state.pending === !!res.data.pending &&
          (FMDemo.state.reminders || []).length === (res.data.reminders || []).length) { seen(res.data, false); return; }
      draw(res.data);
      seen(res.data, false);
    });
  }
  function gone() {
    if (top.parentNode) top.parentNode.removeChild(top);
    bar.textContent = "";
    var line = el("div", "dm-line");
    line.appendChild(el("span", "dm-step", "This demo has ended (demos are removed after a day)"));
    var row = el("div", "dm-row");
    var a = el("a", "dm-btn dm-primary", "Play again");
    a.href = "/demo";
    row.appendChild(a);
    line.appendChild(row);
    bar.appendChild(line);
    try { localStorage.removeItem("fractal_demo"); } catch (e) { /* nothing to remove */ }
  }

  var drawnInvite = false;
  function drawInvite(s) {
    if (drawnInvite) return;
    drawnInvite = true;
    draw(s);
  }

  // ---------------------------------------------------------------- the invite page: sign up with a name only
  function wireSignup() {
    var form = document.getElementById("demo-signup-form");
    if (!form) return;
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var name = (document.getElementById("demo-name").value || "").trim();
      var err = document.getElementById("demo-signup-error"), btn = document.getElementById("demo-signup-btn");
      err.hidden = true;
      btn.disabled = true; btn.textContent = "One moment…";
      call("POST", "/api/v1/demo/" + where.slug + "/signup", { name: name }).then(function (res) {
        if (res.ok && res.data.me_path) { location.href = res.data.me_path; return; }
        btn.disabled = false; btn.textContent = "Sign me up";
        err.textContent = plain(res); err.hidden = false;
      });
    });
  }

  var started = false;
  function start() {
    if (started) return;
    started = true;
    if (where.page === "call") {
      // the call's own red Leave button does what the footer's "Leave the call" does
      document.addEventListener("click", function (ev) {
        var leave = ev.target.closest && ev.target.closest("#demo-call-back");
        if (!leave || !FMDemo.state || FMDemo.state.stage !== "call" || !FMDemo.state.button) return;
        ev.preventDefault();
        press(FMDemo.state);
      });
    }
    wireSignup();
    poll();
    setInterval(poll, 3000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) poll(); });
  }
})();
