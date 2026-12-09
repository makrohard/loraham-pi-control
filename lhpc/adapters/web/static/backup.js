// The Backup panel's progress banners (#backup-progress, below the panel). A download keeps the page, so each click
// sends its own random marker (the form's `progress` field) and the server answers the written file with a short
// cookie named after it (lhpc_backup_<marker>=done; a refusal reloads the page). On submit this shows "Creating
// backup...", then "Backup successful" when the cookie of THIS click appears, so another tab's backup never counts.
// Texts and looks are server-side; this only toggles `hidden` on the two wrappers. Without JavaScript the form works
// as before, without the banners.
(function () {
  "use strict";
  var timer = null, want = "";
  function clear(marker) { document.cookie = "lhpc_backup_" + marker + "=; Path=/; Max-Age=0; SameSite=Strict"; }
  function show(n) {                                  // 0 = "Creating backup...", 1 = "Backup successful"
    var box = document.getElementById("backup-progress");
    if (!box) return;
    box.children[0].hidden = n !== 0;
    box.children[1].hidden = n !== 1;
  }
  function marker() {
    var b = new Uint8Array(8);
    window.crypto.getRandomValues(b);
    return Array.prototype.map.call(b, function (x) { return ("0" + x.toString(16)).slice(-2); }).join("");
  }
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (ev.defaultPrevented || !form.matches || !form.matches('form[action$="/backup/download"]')) return;
    if (!form.elements.progress) return;
    want = marker();
    form.elements.progress.value = want;
    show(0);
    if (timer !== null) return;                       // one interval per page; it waits for the newest click
    timer = setInterval(function () {
      if (document.cookie.split("; ").indexOf("lhpc_backup_" + want + "=done") < 0) return;
      clearInterval(timer);
      timer = null;
      clear(want);
      show(1);
    }, 500);
  });
})();
