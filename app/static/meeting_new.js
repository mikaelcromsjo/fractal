/* /m/new: the host form. Needs meetings.js. */
(function () {
  "use strict";
  var FM = window.FM, $ = FM.$;
  var form = $("#create-form");
  if (!form) return;

  // ---- defaults: tomorrow, on the next full hour; nothing earlier than 10 minutes from now
  var start = $("#f-start");
  var soon = new Date(Date.now() + 10 * 60000);
  start.min = FM.toLocalInputValue(soon);
  var def = new Date(Date.now() + 24 * 3600000);
  def.setMinutes(0, 0, 0);
  def.setHours(def.getHours() + 1);
  start.value = FM.toLocalInputValue(def);

  // ---- round length
  var chips = FM.$$("input[name=round]");
  function roundMinutes() {
    var picked = chips.filter(function (c) { return c.checked; })[0];
    if (picked && picked.value !== "custom") return parseInt(picked.value, 10);
    var n = parseInt($("#f-round-n").value, 10), unit = parseInt($("#f-round-unit").value, 10);
    return isNaN(n) || n < 1 ? 0 : n * unit;
  }
  chips.forEach(function (c) {
    c.addEventListener("change", function () {
      $("#round-custom").hidden = !chips.some(function (x) { return x.checked && x.value === "custom"; });
      showPlan();
    });
  });
  ["f-round-n", "f-round-unit", "f-circle", "f-start", "f-opening", "f-opening-min"].forEach(function (id) {
    $("#" + id).addEventListener("input", showPlan);
    $("#" + id).addEventListener("change", showPlan);
  });

  // ---- video: show only the fields that matter for the chosen way
  var providers = FM.$$("input[name=video-provider]");
  function showVideoFields() {
    var picked = providers.filter(function (c) { return c.checked; })[0];
    var p = picked ? picked.value : "none";
    $("#video-link-box").hidden = p === "none";
    $("#video-rounds-box").hidden = p === "none";
    $("#video-link-label").textContent = p === "jitsi" ? "A backup link (optional)" : "The link to your call";
    $("#video-link-hint").textContent = p === "jitsi"
      ? "Shown to people if our video room does not start. It starts with https://" : "It starts with https://";
  }
  providers.forEach(function (c) { c.addEventListener("change", showVideoFields); });
  showVideoFields();

  // ---- projection: "40 people -> 3 rounds -> ends about ..."
  var people = $("#f-people"), lastPlan = null, planTimer = null;
  people.addEventListener("input", function () {
    $("#people-out").textContent = people.value;
    clearTimeout(planTimer);
    planTimer = setTimeout(fetchPlan, 250);
  });
  function fetchPlan() {
    FM.api("GET", "/plan?people=" + encodeURIComponent(people.value) + "&group_size=" + encodeURIComponent($("#f-circle").value))
      .then(function (res) { if (res.ok) { lastPlan = res.data; showPlan(); } });
  }
  $("#f-circle").addEventListener("change", fetchPlan);
  function plural(n, one, many) { return n + " " + (n === 1 ? one : many); }
  function showPlan() {
    var text = $("#plan-text"), list = $("#plan-list");
    if (!lastPlan) return;
    var n = lastPlan.total_rounds, mins = roundMinutes();
    list.innerHTML = "";
    lastPlan.rounds.forEach(function (r) {
      var li = document.createElement("li");
      li.textContent = "Round " + r.round + ": " + plural(r.people, "person", "people") + " in " + plural(r.circles, "Circle", "Circles");
      list.appendChild(li);
    });
    var head = n === 1 ? "Everyone fits in one Circle, so it is one round." : people.value + " people means " + n + " rounds.";
    var startDate = new Date(start.value);
    if (!mins || isNaN(startDate.getTime())) { text.textContent = head; return; }
    var extra = ($("#f-opening").value.trim() ? parseInt($("#f-opening-min").value, 10) || 0 : 0);
    var end = new Date(startDate.getTime() + (n * mins + extra) * 60000);
    text.textContent = head + " If you start " + FM.formatLocal(startDate, "short") + ", it ends about " + FM.formatLocal(end, "short") + ".";
  }
  fetchPlan();

  // ---- create
  function body() {
    var name = $("#f-name").value.trim();
    var iso = FM.toOffsetISO(start.value);
    if (!name) return { error: "Please give your meeting a name.", focus: "#f-name" };
    if (!iso || isNaN(new Date(start.value).getTime())) return { error: "Please pick when the meeting starts.", focus: "#f-start" };
    if (new Date(start.value).getTime() < Date.now() + 5 * 60000) return { error: "The start must be at least 5 minutes from now.", focus: "#f-start" };
    var mins = roundMinutes();
    if (!mins || mins > 43200) return { error: "Please pick how long a round is (up to 30 days).", focus: "#f-round-n" };
    var rem = FM.$$("input[name=rem]").filter(function (c) { return c.checked; }).map(function (c) { return parseInt(c.value, 10); });
    rem.push(60);
    var b = {
      name: name, description: $("#f-desc").value.trim(), start_at: iso, round_time: mins,
      group_size: parseInt($("#f-circle").value, 10), reminders: rem,
      min_participants: parseInt($("#f-min").value, 10) || 4
    };
    var email = $("#f-host-email").value.trim();
    if (email) b.host_email = email;
    var prov = FM.$$("input[name=video-provider]").filter(function (c) { return c.checked && !c.disabled; })[0];
    var provider = prov ? prov.value : "none";
    var vr = $("#f-video-rounds").value, vlink = $("#f-video-link").value.trim();
    if (provider === "link" && !vlink) {
      $("#video-opts").open = true;
      return { error: "Please paste the link to your video call.", focus: "#f-video-link", where: "video-error" };
    }
    if (vlink && vlink.toLowerCase().indexOf("https://") !== 0) {
      $("#video-opts").open = true;
      return { error: "The video link must start with https://", focus: "#f-video-link", where: "video-error" };
    }
    b.video = { provider: provider, rounds: vr === "all" ? "all" : parseInt(vr, 10), link: provider === "none" ? null : (vlink || null) };
    var url = $("#f-opening").value.trim();
    var openMin = parseInt($("#f-opening-min").value, 10);
    if (url && (isNaN(openMin) || openMin < 1 || openMin > 120)) {
      $("#opening-opts").open = true;
      return { error: "The opening can run from 1 to 120 minutes.", focus: "#f-opening-min" };
    }
    var kind = FM.$$("input[name=opening-kind]").filter(function (c) { return c.checked; })[0];
    b.opening = { url: url || null, minutes: url ? openMin : 0, kind: kind ? kind.value : "recorded" };
    return { body: b, email: email };
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var err = $("#create-error"), btn = $("#create-btn");
    FM.showError(err, "");
    var b = body();
    FM.showError($("#video-error"), "");
    if (b.error) { FM.showError($(b.where ? "#" + b.where : "#create-error"), b.error); $(b.focus).focus(); return; }
    FM.busy(btn, true, "Creating...");
    FM.api("POST", "/", b.body).then(function (res) {
      FM.busy(btn, false);
      if (!res.ok) {
        var d = (res.data && res.data.detail) || {};
        if (d.field === "opening" || d.field === "opening_minutes") { $("#opening-opts").open = true; $("#f-opening").focus(); }
        if (d.field === "video" || d.field === "video_link" || d.field === "video_rounds") {
          $("#video-opts").open = true;
          FM.showError($("#video-error"), FM.errorText(res));
          $("#video-opts").scrollIntoView();
          return;
        }
        FM.showError(err, FM.errorText(res));
        return;
      }
      showDone(res.data, b.body, b.email);
    });
  });

  function showDone(created, sent, email) {
    $("#create-view").hidden = true;
    $("#done-view").hidden = false;
    $("#done-name").textContent = sent.name;
    var when = $("#done-when");
    when.setAttribute("datetime", created.start_at);
    when.textContent = created.start_at;
    FM.localizeTimes($("#done-view"));
    $("#invite-link").value = created.invite_url;
    $("#host-link").value = created.host_url;
    $("#cal-link").href = "/m/" + created.slug + "/event.ics";
    $("#host-open").href = created.host_url;
    var whenText = FM.formatLocal(new Date(created.start_at), "short");
    FM.wireShare($("#done-view"), created.invite_url, "Join me: " + sent.name + " (" + whenText + ")");
    if (email) { $("#host-emailed").hidden = false; }
    else {
      var m = $("#host-mailto");
      m.hidden = false;
      m.href = "mailto:?subject=" + encodeURIComponent("My host link: " + sent.name) +
        "&body=" + encodeURIComponent("Keep this private. It lets you manage the meeting:\n" + created.host_url);
    }
    window.scrollTo(0, 0);
    $("#invite-link").addEventListener("focus", function () { this.select(); });
    $("#host-link").addEventListener("focus", function () { this.select(); });
  }
})();
