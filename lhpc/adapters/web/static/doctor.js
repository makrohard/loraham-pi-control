// The Doctor level (Apps › LoRaHAM Pi Control › Doctor) runs doctor by fetching the server-rendered fragment
// /doctor/result into its .doctor-out: on a user's click that OPENS the level (Enter and Space are clicks), on
// "Run again", and at load only on the level's own page (its frame names the level: data-level). Never on
// `toggle`: hash links and the open-state restore open <details> by script and must not run doctor. A sequence
// number drops a reply to an earlier run. Delegated on the document.
// A fix's result block (.doctor-fix-result, before .doctor-out) moves after each run into the slot of its finding
// (data-fix-slot equal to its data-fix, compared as strings); with no such finding it stays where the server put it.
(function () {
  "use strict";

  function done(out) {
    out.removeAttribute("aria-busy");
    document.dispatchEvent(new CustomEvent("lhpc:bodyloaded", { detail: { root: out } }));   // copy buttons inside
  }

  function failed(out, why) {
    var p = document.createElement("p");
    var again = document.createElement("button");
    p.textContent = "Doctor could not run: " + why;
    again.type = "button";
    again.className = "doctor-rerun";
    again.textContent = "Run again";
    out.textContent = "";
    out.appendChild(p);
    out.appendChild(again);
  }

  function place(out, block) {
    var slots = out.querySelectorAll(".doctor-fix-slot");
    for (var i = 0; i < slots.length; i++) {
      if (slots[i].dataset.fixSlot === block.dataset.fix) { slots[i].appendChild(block); return; }
    }
  }

  function run(out) {
    var block = out.parentNode.querySelector(".doctor-fix-result");
    if (block && out.contains(block)) out.parentNode.insertBefore(block, out);   // a new run keeps the block
    var seq = (out.drSeq || 0) + 1;
    out.drSeq = seq;
    out.setAttribute("aria-busy", "true");
    fetch(out.getAttribute("data-src"), { headers: { Accept: "text/html" }, cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function (html) {
        if (out.drSeq !== seq) return;
        out.innerHTML = html;                       // the server's fragment, escaped by its template
        if (block) place(out, block);
        done(out);
      }, function (err) {
        if (out.drSeq !== seq) return;
        failed(out, err.message);
        done(out);
      });
  }

  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target : null;
    if (!t) return;
    var again = t.closest(".doctor-rerun");
    var out = again ? again.closest(".doctor-out") : null;
    if (out) { run(out); return; }
    var summary = t.closest("details.doctor > summary");
    if (summary && !summary.parentNode.open) run(summary.parentNode.querySelector(".doctor-out"));
  });
  document.addEventListener("DOMContentLoaded", function () {
    var page = document.querySelector('.menupage[data-level="controller-doctor"]');
    if (page) page.querySelectorAll(".doctor-out").forEach(run);
  });
})();
