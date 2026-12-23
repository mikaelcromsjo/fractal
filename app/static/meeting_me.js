/* /m/<slug>/me/<token>: the personal page. The server decides which screen to show
   (ui_state in meeting_service.member_view). This file only keeps it fresh:
   it polls the JSON API and, when the screen would change, re-fetches the page and
   swaps #live. Forms work without JS (plain POST + redirect); here they use the API. */
(function () {
  "use strict";
  var FM = window.FM, $ = FM.$;
  var apiPath = location.pathname.replace(/^\/m/, "");   // /<slug>/me/<token>
  var fastUntil = 0;

  function live() { return document.getElementById("live"); }

  function poll() {
    return FM.api("GET", apiPath).then(function (res) {
      if (!res.ok) return;
      if (res.data.server_time) FM.setServerTime(res.data.server_time);
      var el = live();
      if (el && res.data.ui_sig && res.data.ui_sig !== el.getAttribute("data-sig")) {
        // A call is open: never swap the page under it. Tell the person; the page updates when they leave.
        if (call.open) { call.changed = true; show("#call-changed", true); return; }
        return FM.refreshLive();
      }
    });
  }
  // Every 7 seconds normally; every 3 seconds for two minutes after a countdown reaches zero
  // (the server moves to the next step within a minute).
  var slow = 0;
  setInterval(function () {
    if (document.hidden) return;
    slow += 1000;
    if (Date.now() < fastUntil ? slow >= 3000 : slow >= 7000) { slow = 0; poll(); }
  }, 1000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) poll(); });
  document.addEventListener("fm:countdown-done", function () { fastUntil = Date.now() + 120000; poll(); });

  function showMsg(form, text) {
    var p = form.parentNode.querySelector(".action-error");
    if (!p) { p = document.createElement("p"); p.className = "error action-error"; p.setAttribute("role", "alert"); form.parentNode.insertBefore(p, form); }
    p.textContent = text; p.hidden = !text;
  }

  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    var action = form.getAttribute && form.getAttribute("data-action");
    if (!action) return;
    ev.preventDefault();
    var btn = form.querySelector("button");
    if (action === "confirm" || action === "decline") {
      showMsg(form, "");
      FM.busy(btn, true, action === "confirm" ? "One moment..." : "Saving...");
      FM.api("POST", apiPath + "/" + action).then(function (res) {
        FM.busy(btn, false);
        if (!res.ok) showMsg(form, FM.errorText(res));
        return FM.refreshLive();
      });
    } else if (action === "stuck") {
      var sErr = $("#stuck-error"), sOk = $("#stuck-ok");
      FM.showError(sErr, ""); sOk.hidden = true;
      FM.busy(btn, true, "Sending...");
      FM.api("POST", apiPath + "/stuck").then(function (res) {
        FM.busy(btn, false);
        if (!res.ok) {
          var d = (res.data && res.data.detail) || {};
          FM.showError(sErr, res.status === 429
            ? "You already asked a moment ago. The host has your message. Please wait a few minutes before asking again."
            : (d.message || FM.errorText(res)));
          return;
        }
        sOk.hidden = false;
      });
    } else if (action === "add-email") {
      var err = $("#email-error"), ok = $("#email-ok");
      FM.showError(err, ""); ok.hidden = true;
      FM.busy(btn, true, "Sending...");
      FM.api("POST", apiPath + "/email", { email: $("#e-email").value.trim() }).then(function (res) {
        FM.busy(btn, false);
        if (!res.ok) { FM.showError(err, FM.errorText(res)); return; }
        ok.hidden = false;
        $("#e-email").value = "";
      });
    }
  });

  // ------------------------------------------------------------------ the call (Jitsi)
  // The page only ever holds the token in memory (and in the "new tab" link). It is fetched when the person
  // presses the button, from the personal link's own API, so it is never part of the page's HTML.
  var call = { open: false, changed: false, api: null, timer: null, since: 0, busy: false };
  var WAIT_MS = 90000, RETRY_MS = 3000;
  FM.liveLocked = function () { return call.open; };

  function show(sel, on) { var n = $(sel); if (n) n.hidden = !on; }
  function say(sel, text) { var n = $(sel); if (n) { n.textContent = text || ""; n.hidden = !text; } }
  function plainError(res) {
    var d = (res.data && res.data.detail) || {};
    if (res.status === 429) return "That was too many tries. Please wait a minute and press the button again.";
    if (d.code === "round_over") return "This round is over, so its call is closed.";
    if (d.code === "not_in_circle") return "You are not in a Circle of this meeting, so there is no call for you.";
    if (d.code === "video_unavailable") return "There is no video call in this round.";
    return d.message || "We could not open the call. Please try again.";
  }

  function stopWaiting() { clearTimeout(call.timer); call.timer = null; call.since = 0; show("#call-wait", false); }

  function setIdle() {
    call.busy = false;
    var b = $("#join-call");
    if (b) { b.disabled = false; b.hidden = false; b.textContent = "Join your Circle's call"; }
  }

  function requestCall() {
    var card = $("#call-card");
    if (!card || call.open) return;
    if (!call.since) { call.since = Date.now(); say("#call-error", ""); show("#call-fallback", false); }
    var b = $("#join-call");
    if (b) { b.disabled = true; b.textContent = "One moment..."; }
    call.busy = true;
    FM.api("POST", apiPath + "/video").then(function (res) {
      if (!document.body.contains(card)) { stopWaiting(); return; }   // the page moved on
      if (!res.ok) { stopWaiting(); setIdle(); say("#call-error", plainError(res)); return; }
      var d = res.data || {};
      if (d.provider === "link" && d.join_url) { stopWaiting(); setIdle(); window.open(d.join_url, "_blank", "noopener,noreferrer"); return; }
      if (!d.ready || !d.jwt) {
        // Jitsi is waking up (about 15 seconds when it was stopped). Ask again every 3 seconds, give up after 90.
        show("#call-wait", true);
        if (Date.now() - call.since >= WAIT_MS) { stopWaiting(); setIdle(); show("#call-fallback", true); return; }
        call.timer = setTimeout(requestCall, RETRY_MS);
        return;
      }
      stopWaiting();
      startCall(card, d);
    });
  }

  function loadApi(domain) {
    return new Promise(function (resolve, reject) {
      if (window.JitsiMeetExternalAPI) return resolve();
      var sc = document.createElement("script");
      sc.src = "https://" + domain + "/external_api.js";
      sc.async = true;
      sc.onload = function () { window.JitsiMeetExternalAPI ? resolve() : reject(); };
      sc.onerror = reject;
      document.head.appendChild(sc);
    });
  }

  function startCall(card, d) {
    var domain = card.getAttribute("data-domain");
    if (!domain || d.domain !== domain || !/^[a-z0-9-]+$/.test(d.room || "")) { setIdle(); say("#call-error", "We could not open the call. Please try again."); return; }
    var tab = $("#call-newtab");
    if (tab) { tab.href = d.join_url; show("#call-newtab-box", true); }      // the same room, opened by Jitsi's own page
    loadApi(domain).then(function () {
      var frame = $("#call-frame");
      frame.hidden = false;
      call.open = true;
      show("#join-call", false); show("#call-controls", true);
      call.api = new window.JitsiMeetExternalAPI(domain, {
        roomName: d.room, jwt: d.jwt, parentNode: frame, width: "100%", height: "100%",
        configOverwrite: { prejoinConfig: { enabled: false }, disableDeepLinking: true },
        interfaceConfigOverwrite: { MOBILE_APP_PROMO: false }
      });
      try {   // the permissions the call needs, on this one frame (it is Jitsi's own address)
        var f = call.api.getIFrame();
        if (f) f.setAttribute("allow", "camera; microphone; display-capture; autoplay; fullscreen");
      } catch (e) { /* the API already sets camera and microphone */ }
      ["readyToClose", "videoConferenceLeft"].forEach(function (ev) { call.api.addEventListener(ev, endCall); });
    }, function () {
      setIdle();
      say("#call-error", "The call could not load. Check your connection, or open it in a new tab with the link below, then try again.");
    });
  }

  function endCall() {
    if (!call.open) return;
    try { call.api.executeCommand("hangup"); } catch (e) { /* already gone */ }
    try { call.api.dispose(); } catch (e) { /* already gone */ }
    call.api = null; call.open = false;
    var frame = $("#call-frame"); if (frame) { frame.textContent = ""; frame.hidden = true; }
    show("#call-controls", false); show("#call-newtab-box", false);
    var tab = $("#call-newtab"); if (tab) tab.href = "#";      // do not keep the token around
    setIdle();
    if (call.changed) { call.changed = false; FM.refreshLive(); }
  }

  document.addEventListener("click", function (ev) {
    var t = ev.target.closest && ev.target.closest("[data-action=join-call], [data-action=leave-call]");
    if (!t) return;
    ev.preventDefault();
    if (t.getAttribute("data-action") === "leave-call") return endCall();
    if (!call.busy) { call.since = 0; requestCall(); }
  });
  window.addEventListener("pagehide", function () { if (call.api) { try { call.api.dispose(); } catch (e) { /* leaving anyway */ } } });

  // "Open my Circle": the dashboard knows people by localStorage.fractal_web_id, so set it first.
  document.addEventListener("click", function (ev) {
    var a = ev.target.closest && ev.target.closest("[data-action=open-circle]");
    if (!a) return;
    var webId = a.getAttribute("data-web-id");
    if (webId) {
      try {
        localStorage.setItem("fractal_web_id", webId);
        // lets the dashboard's banner link back to this page for the call (same browser only; the server never hands out a personal link)
        localStorage.setItem("fractal_me_path", location.pathname);
      } catch (e) { /* private mode: the link still opens the app */ }
    }
  });
})();
