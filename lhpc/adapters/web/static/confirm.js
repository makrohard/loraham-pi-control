/* W203: the busy state of a busy form (a confirmed stop, clean, uninstall, …, or a Doctor fix). The action runs
 * inside the POST, so without this the page sits unchanged until the action ends and looks frozen. On submit the
 * button is disabled (no second click) and shows its data-busy-label; the response replaces the page.
 * The button has no name, so disabling it drops nothing from the POST. One delegated listener: it also serves
 * forms inserted after load (the Doctor result); bubbling runs it after any form's own handler. */
(function () {
  "use strict";
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (ev.defaultPrevented || !form.matches || !form.matches("form[data-busy-form]")) return;
    var btn = form.querySelector("button[type=submit][data-busy-label]");
    if (!btn) return;
    btn.textContent = btn.getAttribute("data-busy-label");
    btn.disabled = true;
    form.setAttribute("aria-busy", "true");
  });
})();
