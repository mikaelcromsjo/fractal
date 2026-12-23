/* /m/<slug>/host/<token>: the host page. Refreshes itself every 15 seconds. */
(function () {
  "use strict";
  var FM = window.FM, $ = FM.$;
  var apiPath = location.pathname.replace(/^\/m/, "");   // /<slug>/host/<token>
  var inviteText = "Join: " + (document.querySelector("h1") ? document.querySelector("h1").textContent : "our meeting");

  function wire() {
    var link = $("#invite-link");
    if (link) FM.wireShare(document, link.value, inviteText);
    var nw = $("#new-start");
    if (nw && !nw.min) nw.min = FM.toLocalInputValue(new Date(Date.now() + 10 * 60000));
  }
  wire();
  document.addEventListener("fm:live-updated", wire);
  FM.every(15000, FM.refreshLive);

  function fail(id, res) {
    var el = document.getElementById(id) || $("#host-error");
    FM.showError(el, FM.errorText(res));
  }

  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest && ev.target.closest("[data-host]");
    if (!btn) return;
    var what = btn.getAttribute("data-host");
    var ask = btn.getAttribute("data-confirm");
    if (ask && !window.confirm(ask)) return;
    FM.showError($("#host-error"), "");
    var call;
    if (what === "postpone") {
      var v = $("#new-start").value;
      FM.showError($("#postpone-error"), "");
      if (!v) { FM.showError($("#postpone-error"), "Please pick the new start time."); return; }
      call = FM.api("POST", apiPath + "/postpone", { start_at: FM.toOffsetISO(v) });
    } else if (what === "message") {
      var t = $("#msg-text").value.trim();
      FM.showError($("#message-error"), ""); $("#message-ok").hidden = true;
      if (!t) { FM.showError($("#message-error"), "Please write a message first."); return; }
      call = FM.api("POST", apiPath + "/message", { text: t });
    } else {
      call = FM.api("POST", apiPath + "/" + what);
    }
    FM.busy(btn, true, "One moment...");
    call.then(function (res) {
      FM.busy(btn, false);
      if (!res.ok) { fail(what === "postpone" ? "postpone-error" : what === "message" ? "message-error" : "host-error", res); return; }
      if (what === "message") {
        $("#msg-text").value = "";
        var ok = $("#message-ok");
        ok.textContent = "Sent to " + res.data.recipients + (res.data.recipients === 1 ? " person." : " people.");
        ok.hidden = false;
        return;
      }
      return FM.refreshLive();
    });
  });
})();
