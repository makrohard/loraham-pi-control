/* The busy state of a busy form (a confirmed stop, clean, uninstall, …, an Apply, or a Doctor fix). The action runs
 * inside the POST, so without this the page sits unchanged until the action ends and looks frozen. On submit the
 * clicked button shows its data-busy-label and is disabled (no second click); the response replaces the page. A clicked
 * button without that label (a Save beside an Apply) stays as it is.
 * A disabled button is left out of the POST, so one with a name is disabled right after the browser has read the form. One delegated listener: it also serves
 * forms inserted after load (the Doctor result); bubbling runs it after any form's own handler.
 * Back after a POST that got no answer shows the page as it was left, its button still busy: such a page is loaded again. */
(function () {
  "use strict";
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (ev.defaultPrevented || !form.matches || !form.matches("form[data-busy-form]")) return;
    var btn = ev.submitter || form.querySelector("button[type=submit][data-busy-label]");
    if (!btn || !btn.hasAttribute("data-busy-label")) return;
    btn.textContent = btn.getAttribute("data-busy-label");
    if (btn.name) setTimeout(function () { btn.disabled = true; }, 0);
    else btn.disabled = true;
    form.setAttribute("aria-busy", "true");
  });
  window.addEventListener("pageshow", function (ev) {
    if (ev.persisted && document.querySelector("form[aria-busy]")) location.reload();
  });
})();
