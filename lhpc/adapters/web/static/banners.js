// Every banner that is the result of a user action has a ✕ (top right, the persistent notices' look).
// It is rendered hidden (no dead control without JavaScript); here it is shown, and a click removes its banner from the
// page. Nothing is stored: a result lives one page load.
// A refused port's "Use <port>" button without a form of its own (_port_in_use.html) is shown the same way: it puts the
// port into the form of this page and goes to its Confirm field. The operator types the confirmation and presses Apply.
(function () {
  "use strict";
  function arm(root) {
    Array.prototype.forEach.call((root || document).querySelectorAll("button.bnrclose[hidden], button[data-use-port][hidden]"), function (b) {
      b.hidden = false;
    });
  }
  document.addEventListener("click", function (ev) {
    var b = ev.target && ev.target.closest && ev.target.closest("button.bnrclose");
    if (!b) return;
    var box = b.closest(".depnote");
    if (box) box.remove();
  });
  document.addEventListener("click", function (ev) {
    var b = ev.target && ev.target.closest && ev.target.closest("button[data-use-port]");
    if (!b) return;
    var form = Array.prototype.find.call(document.forms, function (f) {
      var el = f.elements;
      return f.getAttribute("action") === b.dataset.form && el.port && el.confirm_phrase &&
        (el.page ? el.page.value : "") === b.dataset.page;
    });
    if (!form) return;
    form.elements.port.value = b.dataset.usePort;
    for (var d = form.closest("details"); d; d = d.parentElement.closest("details")) d.open = true;
    form.elements.confirm_phrase.focus();
  });
  arm(document);
  document.addEventListener("lhpc:bodyloaded", function (ev) { arm(ev.detail && ev.detail.root); });   // lazy row bodies
})();
