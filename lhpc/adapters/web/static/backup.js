// The Backup panel's progress banners (#backup-progress, below the panel). A download keeps the page, so the server
// marks the written file with a short cookie (lhpc_backup=done, only on the download itself; a refusal reloads the
// page). On submit this shows "Creating backup...", then "Backup successful" when the cookie appears. Texts and looks
// are server-side; this only toggles `hidden` on the two wrappers. Without JavaScript the form works as before.
(function () {
  "use strict";
  var timer = null;
  function clear() { document.cookie = "lhpc_backup=; Path=/; Max-Age=0; SameSite=Strict"; }
  function show(n) {                                  // 0 = "Creating backup...", 1 = "Backup successful"
    var box = document.getElementById("backup-progress");
    if (!box) return;
    box.children[0].hidden = n !== 0;
    box.children[1].hidden = n !== 1;
  }
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (ev.defaultPrevented || !form.matches || !form.matches('form[action$="/backup/download"]')) return;
    clear();
    show(0);
    if (timer !== null) return;                       // one interval per page: a second submit uses the running one
    timer = setInterval(function () {
      if (document.cookie.split("; ").indexOf("lhpc_backup=done") < 0) return;
      clearInterval(timer);
      timer = null;
      clear();
      show(1);
    }, 500);
  });
})();
