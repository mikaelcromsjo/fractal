/* Shared helpers for the meeting pages (/m/...). No libraries, no build step.
   The pages are fully readable without this file: the server already writes the facts
   (name, description, UTC time). This adds local times, countdowns, polling, copy/share
   buttons and form submits through the JSON API (/api/v1/meetings). */
(function () {
  "use strict";
  var FM = (window.FM = window.FM || {});
  var API = "/api/v1/meetings";
  FM.API = API;

  // ---- server clock: countdowns follow the server's time, not a wrong phone clock
  FM.skew = 0;
  FM.setServerTime = function (iso) {
    var t = Date.parse(iso);
    if (!isNaN(t)) FM.skew = t - Date.now();
  };
  FM.now = function () { return Date.now() + FM.skew; };
  FM.setServerTime(document.body.getAttribute("data-now") || "");

  // ---- small utils
  FM.$ = function (sel, root) { return (root || document).querySelector(sel); };
  FM.$$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
  FM.pad = function (n) { return (n < 10 ? "0" : "") + n; };
  FM.pageData = function () {
    var el = document.getElementById("page-data");
    try { return el ? JSON.parse(el.textContent) : {}; } catch (e) { return {}; }
  };

  // ---- JSON API calls. Always resolves to {ok, status, data}; never throws.
  FM.api = function (method, path, body) {
    var opts = { method: method, headers: { "Accept": "application/json" }, cache: "no-store" };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(API + path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        return { ok: r.ok, status: r.status, data: data };
      });
    }).catch(function () {
      return { ok: false, status: 0, data: { detail: { code: "network", message: "" } } };
    });
  };

  // Plain-words error text for an API answer.
  var FIELD_TEXT = {
    start_at: "Please pick a start time that is at least 5 minutes from now and less than a year away.",
    name: "Please give your meeting a name (up to 120 letters).",
    description: "The description is too long (up to 2000 letters).",
    email: "That email address does not look right. Please check it.",
    host_email: "Your email address does not look right. Please check it or leave it empty.",
    round_time: "Please pick how long each round lasts (1 minute to 30 days).",
    group_size: "The Circle size must be between 2 and 50.",
    min_participants: "Please enter how many people must check in (at least 1).",
    video: "The video settings are not valid."
    // opening / opening_minutes: the server's own message is plain words, so it is shown as is
  };
  FM.errorText = function (res) {
    var d = (res && res.data && res.data.detail) || {};
    if (res && res.status === 0) return "We could not reach the server. Check your internet and try again.";
    if (res && res.status === 429) return "Too many tries. Please wait a few minutes and try again.";
    if (res && res.status >= 500) return "Something went wrong on our side. Please try again in a minute.";
    if (typeof d === "string") return d;
    if (d.field && FIELD_TEXT[d.field]) return FIELD_TEXT[d.field];
    return d.message || "Something went wrong. Please try again.";
  };

  FM.showError = function (el, text) {
    if (!el) return;
    el.textContent = text || "";
    el.hidden = !text;
  };

  // Disable a button while a request runs.
  FM.busy = function (btn, on, text) {
    if (!btn) return;
    if (on) { btn.setAttribute("data-label", btn.textContent); btn.disabled = true; if (text) btn.textContent = text; }
    else { btn.disabled = false; var l = btn.getAttribute("data-label"); if (l) btn.textContent = l; }
  };

  // ---- times: <time class="local-time" datetime="ISO"> shows the viewer's own timezone;
  // the UTC time stays as small print (<span class="utc-small" hidden>).
  var FULL = { weekday: "long", day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "short" };
  var SHORT = { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZoneName: "short" };
  FM.formatLocal = function (date, kind) {
    try { return new Intl.DateTimeFormat(undefined, kind === "short" ? SHORT : FULL).format(date); }
    catch (e) { return date.toString(); }
  };
  FM.localizeTimes = function (root) {
    FM.$$("time.local-time", root).forEach(function (el) {
      var d = new Date(el.getAttribute("datetime"));
      if (isNaN(d.getTime())) return;
      el.textContent = FM.formatLocal(d, el.getAttribute("data-fmt"));
      var small = el.nextElementSibling;
      if (small && small.classList.contains("utc-small")) small.hidden = false;
    });
    FM.$$("[data-tz-name]", root).forEach(function (el) {
      try { el.textContent = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) { /* keep default */ }
    });
  };

  // ---- countdown: <span class="countdown" data-to="ISO" data-done="text when reached">
  FM.humanTime = function (ms) {
    var s = Math.max(0, Math.floor(ms / 1000));
    var d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (d >= 1) return d + (d === 1 ? " day " : " days ") + h + (h === 1 ? " hour" : " hours");
    if (h >= 1) return h + (h === 1 ? " hour " : " hours ") + m + " min";
    return m + ":" + FM.pad(sec);
  };
  var timer = null;
  FM.tickCountdowns = function () {
    FM.$$(".countdown[data-to]").forEach(function (el) {
      var left = Date.parse(el.getAttribute("data-to")) - FM.now();
      if (left <= 0) {
        var done = el.getAttribute("data-done");
        if (done !== null) el.textContent = done;
        if (!el.getAttribute("data-fired")) {
          el.setAttribute("data-fired", "1");
          document.dispatchEvent(new CustomEvent("fm:countdown-done", { detail: { el: el } }));
        }
      } else {
        el.removeAttribute("data-fired");
        el.textContent = FM.humanTime(left);
      }
    });
  };
  FM.startCountdowns = function () {
    FM.tickCountdowns();
    if (!timer) timer = setInterval(FM.tickCountdowns, 1000);
  };

  // ---- copy / share
  FM.copy = function (text, btn) {
    var done = function () {
      if (!btn) return;
      var old = btn.getAttribute("data-label") || btn.textContent;
      btn.setAttribute("data-label", old);
      btn.textContent = "Copied";
      setTimeout(function () { btn.textContent = old; }, 1800);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () { fallbackCopy(text); done(); });
    } else { fallbackCopy(text); done(); }
  };
  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); } catch (e) { /* the box stays selectable by hand */ }
    document.body.removeChild(ta);
  }
  FM.shareUrls = function (url, text) {
    var both = text + "\n" + url;
    return {
      telegram: "https://t.me/share/url?url=" + encodeURIComponent(url) + "&text=" + encodeURIComponent(text),
      whatsapp: "https://wa.me/?text=" + encodeURIComponent(both),
      email: "mailto:?subject=" + encodeURIComponent(text) + "&body=" + encodeURIComponent(both)
    };
  };
  // Wire <a data-share="telegram|whatsapp|email"> and <button data-share="native"> inside root.
  FM.wireShare = function (root, url, text) {
    var urls = FM.shareUrls(url, text);
    FM.$$("[data-share]", root).forEach(function (el) {
      var kind = el.getAttribute("data-share");
      if (kind === "native") {
        if (navigator.share) {
          el.hidden = false;
          el.onclick = function () { navigator.share({ title: text, text: text, url: url }).catch(function () {}); };
        }
      } else if (urls[kind]) {
        el.setAttribute("href", urls[kind]);
        if (kind !== "email") { el.setAttribute("target", "_blank"); el.setAttribute("rel", "noopener noreferrer"); }
      }
    });
    FM.$$("[data-copy]", root).forEach(function (btn) {
      btn.onclick = function () {
        var src = document.getElementById(btn.getAttribute("data-copy"));
        FM.copy(src ? src.value : "", btn);
      };
    });
  };

  // ---- ISO-8601 with the browser's own UTC offset, from a datetime-local value
  FM.toOffsetISO = function (localValue) {
    var d = new Date(localValue);
    if (isNaN(d.getTime())) return null;
    var off = -d.getTimezoneOffset(), sign = off >= 0 ? "+" : "-", a = Math.abs(off);
    return localValue.length === 16 ? localValue + ":00" + sign + FM.pad(Math.floor(a / 60)) + ":" + FM.pad(a % 60)
      : localValue + sign + FM.pad(Math.floor(a / 60)) + ":" + FM.pad(a % 60);
  };
  FM.toLocalInputValue = function (date) {
    return date.getFullYear() + "-" + FM.pad(date.getMonth() + 1) + "-" + FM.pad(date.getDate()) +
      "T" + FM.pad(date.getHours()) + ":" + FM.pad(date.getMinutes());
  };

  // ---- live area: re-fetch this page and swap #live (one renderer: the server)
  // A page can keep the live area still (an open video call must not be swapped out): FM.liveLocked = function () { return true; }
  FM.liveLocked = function () { return false; };
  FM.refreshLive = function () {
    if (FM.liveLocked()) return Promise.resolve(false);
    return fetch(location.pathname, { cache: "no-store", headers: { "Accept": "text/html" } })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(r.status); })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var fresh = doc.getElementById("live"), live = document.getElementById("live");
        if (!fresh || !live) return false;
        // keep what the person is typing, and which <details> are open, across the swap
        var keep = {}, opened = {}, focused = document.activeElement && document.activeElement.id;
        FM.$$("input[id], textarea[id], select[id]", live).forEach(function (el) { keep[el.id] = el.type === "checkbox" ? el.checked : el.value; });
        FM.$$("details[id]", live).forEach(function (el) { opened[el.id] = el.open; });
        live.innerHTML = fresh.innerHTML;
        Object.keys(keep).forEach(function (id) {
          var el = document.getElementById(id);
          if (!el || el.readOnly) return;
          if (el.type === "checkbox") el.checked = keep[id]; else if (keep[id]) el.value = keep[id];
        });
        Object.keys(opened).forEach(function (id) { var el = document.getElementById(id); if (el) el.open = opened[id]; });
        if (focused && document.getElementById(focused)) document.getElementById(focused).focus();
        Array.prototype.slice.call(fresh.attributes).forEach(function (a) { live.setAttribute(a.name, a.value); });
        var data = doc.getElementById("page-data"), mine = document.getElementById("page-data");
        if (data && mine) mine.textContent = data.textContent;
        FM.localizeTimes(live);
        FM.tickCountdowns();
        document.dispatchEvent(new CustomEvent("fm:live-updated"));
        return true;
      }).catch(function () { return false; });
  };

  // Call fn every `ms` while the tab is visible (and once when it becomes visible again).
  FM.every = function (ms, fn) {
    var busy = false;
    function run() {
      if (document.hidden || busy) return;
      busy = true;
      Promise.resolve().then(fn).catch(function () {}).then(function () { busy = false; });
    }
    setInterval(run, ms);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) run(); });
  };

  document.addEventListener("DOMContentLoaded", function () {
    FM.localizeTimes();
    FM.startCountdowns();
  });
})();
