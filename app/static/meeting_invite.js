/* /m/<slug>: sign up with an email. The form also works without this file (plain POST). */
(function () {
  "use strict";
  var FM = window.FM, $ = FM.$;
  var slug = (location.pathname.match(/^\/m\/([^\/]+)/) || [])[1];
  var form = $("#signup-form"), resend = $("#resend-form");
  if (!slug) return;

  function send(email, name) {
    return FM.api("POST", "/" + encodeURIComponent(slug) + "/signup", { email: email, name: name || null, channel: "email" });
  }

  if (form) form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var email = $("#s-email").value.trim(), name = $("#s-name").value.trim();
    var err = $("#signup-error"), btn = $("#signup-btn");
    FM.showError(err, "");
    if (!email) { FM.showError(err, "Please type your email address."); return; }
    FM.busy(btn, true, "Signing you up...");
    send(email, name).then(function (res) {
      FM.busy(btn, false);
      if (!res.ok) { FM.showError(err, FM.errorText(res)); return; }
      $("#sent-to").textContent = email;
      resend.elements.email.value = email;
      resend.elements.name.value = name;
      $("#signup-box").hidden = true;
      $("#sent-box").hidden = false;
      window.scrollTo(0, 0);
    });
  });

  if (resend) resend.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var msg = $("#resend-msg"), err = $("#resend-error"), btn = resend.querySelector("button");
    FM.showError(err, ""); msg.hidden = true;
    FM.busy(btn, true, "Sending...");
    send(resend.elements.email.value, resend.elements.name.value).then(function (res) {
      FM.busy(btn, false);
      if (!res.ok) { FM.showError(err, FM.errorText(res)); return; }
      msg.textContent = "Done. If nothing arrives in a few minutes, look in your spam folder. We send at most one confirmation email an hour to each address.";
      msg.hidden = false;
    });
  });
})();
