// Copy-to-clipboard for command boxes (.copybtn with data-copy=<pre id>).
// Same-origin, no inline handlers — CSP-compliant. Loaded on every page.
// init(root) re-runs on lhpc:bodyloaded so lazily-loaded stack bodies get wired too.
(function () {
  "use strict";

  function wire(btn) {
    btn.addEventListener("click", function () {
      var pre = document.getElementById(btn.getAttribute("data-copy"));
      if (!pre) return;
      var done = function () {
        btn.textContent = "✓ copied";
        setTimeout(function () { btn.textContent = "⧉ copy"; }, 1500);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(pre.textContent).then(done, function () {});
      } else {
        // A plain-http page has no clipboard API: this copies what is rendered, so a password's mask is off meanwhile.
        var masked = pre.classList.contains("masked"), sel = window.getSelection();
        try {
          pre.classList.remove("masked");
          var r = document.createRange(); r.selectNodeContents(pre);
          sel.removeAllRanges(); sel.addRange(r);
          if (document.execCommand("copy")) done();
        } catch (e) {
          // not copied: the button stays silent
        } finally {
          if (masked) pre.classList.add("masked");
        }
        sel.removeAllRanges();
      }
    });
  }

  // The eye: shows or hides a password. In a field that is typed in it changes the field's type, and the form's submit
  // hides it again. A stored one loses the class CSS masks with, so the value becomes ordinary selectable text (a hand
  // selection copies what is rendered, so it needs the mask gone).
  function wireReveal(btn) {
    var el = document.getElementById(btn.getAttribute("data-reveal"));
    if (!el) return;
    var field = el.tagName === "INPUT";
    function show(on) {
      if (field) {
        el.autocomplete = "off";      // else Chrome stores a shown backup password in its session file
        el.type = on ? "text" : "password";
      } else el.classList.toggle("masked", !on);
      btn.classList.toggle("on", on);
      btn.title = on ? "Hide the password" : "Show the password";
      btn.setAttribute("aria-label", btn.title);
    }
    btn.addEventListener("click", function () { show(!btn.classList.contains("on")); });
    if (field) {
      btn.hidden = false;
      el.form.addEventListener("submit", function () { show(false); });
    }
  }

  function init(root) {
    (root || document).querySelectorAll(".copybtn").forEach(wire);
    (root || document).querySelectorAll(".revealbtn").forEach(wireReveal);
  }

  init();
  document.addEventListener("lhpc:bodyloaded", function (e) { init((e.detail || {}).root); });
})();
