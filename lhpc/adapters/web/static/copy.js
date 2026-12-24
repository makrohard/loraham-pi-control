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

  // Reveal/hide a masked secret: drops the class CSS masks with, so the value becomes ordinary
  // selectable text (a hand selection copies what is rendered, so it needs the mask gone).
  function wireReveal(btn) {
    btn.addEventListener("click", function () {
      var pre = document.getElementById(btn.getAttribute("data-reveal"));
      if (!pre) return;
      var shown = pre.classList.toggle("masked") === false;
      btn.textContent = shown ? "◉ hide" : "◉ show";
      btn.title = shown ? "Hide the password" : "Show the password";
    });
  }

  function init(root) {
    (root || document).querySelectorAll(".copybtn").forEach(wire);
    (root || document).querySelectorAll(".revealbtn").forEach(wireReveal);
  }

  init();
  document.addEventListener("lhpc:bodyloaded", function (e) { init((e.detail || {}).root); });
})();
