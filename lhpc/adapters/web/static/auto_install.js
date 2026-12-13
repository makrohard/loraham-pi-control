/* auto-install run view: 2 s poll of /api/auto-install.
 * - task rows + run badge updated via textContent ONLY (never innerHTML)
 * - append-only log via cursor/offset chunks (byte-capped server-side)
 * - the cursor RESETS when run_id changes (a new run never appends onto the old one)
 * - terminal states slow polling down
 * - inside the Install Stacks level on Apps (a .lazylevel), a tick asks nothing while the level is closed
 * Both parts take a root: the document on the /auto-install page, the level once its body landed (lhpc:bodyloaded). */
(function () {
  "use strict";

  function initRun(root) {
    var runCard = root.querySelector("#ai-run");
    if (!runCard) return;
    var level = runCard.closest(".lazylevel");
    var logbox = root.querySelector("#ai-logbox");
    var complog = root.querySelector("#ai-complog");
    var badge = root.querySelector("#ai-status");
    var abortForm = root.querySelector("#ai-abort");
    var ci = 0, co = 0;                              // component-log stream cursor
    var COMPLOG_MAX = 1500000;                       // big scrollback, front-trimmed
    var runId = runCard.getAttribute("data-run") || "";
    // Starting card: reload ONLY when the EXPECTED new run's marker appears — the old
    // terminal marker may still answer the API meanwhile and must not trigger reloads.
    var expect = runCard.getAttribute("data-run-expect") || "";
    // A navigation once sent is never sent again by a later tick: on a page that renders slower than the poll, each
    // repeat aborted the last and the page never arrived.
    var leaving = false;
    var offset = 0;
    var timer = null;
    var interval = 2000;

    function atBottom() {
      return logbox.scrollHeight - logbox.scrollTop - logbox.clientHeight < 40;
    }

    function setBadge(text, cls) {
      if (!badge) return;
      badge.textContent = text;
      badge.className = "badge " + cls;
    }

    function statusBadge(cell, status) {
      var span = cell.firstElementChild;
      if (!span) return;
      var active = status === "downloading" || status === "building" || status === "testing";
      span.textContent = active ? status + "…" : status;
      span.className = "badge badge-" + (active ? "running" :
        (status === "success" ? "ok" : (status === "fail" ? "failed" : "stopped")));
    }

    function render(d) {
      if (leaving) return;
      var st = d.state || {};
      if (expect) {
        if (d.run_id === expect) { leaving = true; window.location.reload(); return; }  // marker landed
        if (!d.spawn_live) {
          // The spawn ended WITHOUT our marker: a pre-claim refusal — show its output.
          leaving = true;
          window.location.href = "/auto-install?spawn=" + encodeURIComponent(expect);
        }
        return;
      }
      if (st.absent || st.unsafe) return;
      if (d.run_id && d.run_id !== runId) {          // a NEW run took over
        runId = d.run_id;
        offset = 0;
        logbox.textContent = "";
        window.location.reload();                     // row set / headers changed
        return;
      }
      (st.stacks || []).forEach(function (r) {
        var row = runCard.querySelector('tr[data-stack="' + r.id + '"]');
        if (!row || row.children.length < 4) return;
        statusBadge(row.children[1], r.status);
        var t = "";
        if (r.tests && r.tests.ran) t = r.tests.ok ? "passed" : "FAILED";
        else if (r.tests) t = r.tests.detail || "—";
        if (r.tx && r.tx.ran) t += " / TX " + (r.tx.ok ? "passed" : "FAILED");
        row.children[2].textContent = row.closest("[data-tests-off]") ? "" : t;   // tests off: one run line, empty cells
        row.children[3].textContent = r.detail || "";
      });
      var txRow = runCard.querySelector('tr[data-stack="__tx__"]');
      if (txRow && st.tx_phase) {
        txRow.children[1].firstElementChild.textContent = st.tx_phase.status;
        txRow.children[3].textContent = st.tx_phase.detail || "";
      }
      if (d.running) setBadge("run in progress", "badge-running");
      else if (st.state === "completed") setBadge("run completed", "badge-ok");
      else if (st.state === "completed-with-failures")
        setBadge("completed with failures", "badge-failed");
      else if (st.state === "aborted") setBadge("aborted by operator", "badge-stopped");
      else setBadge("ended unexpectedly — incomplete", "badge-failed");
      if (!d.running && abortForm) abortForm.hidden = true;   // the run ended: nothing to abort
      var log = d.log || {};
      if (typeof log.offset === "number") {
        if (log.offset < offset) { offset = 0; logbox.textContent = ""; }
        if (log.data) {
          var stick = atBottom();
          if (log.offset - (log.data ? log.data.length : 0) === 0 && offset !== 0) {
            logbox.textContent = "";                 // server restarted the cursor
          }
          logbox.textContent += log.data;
          offset = log.offset;
          if (stick) logbox.scrollTop = logbox.scrollHeight;
        } else {
          offset = log.offset;
        }
      }
      var cl = d.complog || null;
      if (complog && cl && (cl.data || typeof cl.index === "number")) {
        if (cl.index < ci || (cl.index === ci && cl.offset < co)) {
          complog.textContent = "";                  // server restarted the stream
        }
        if (cl.data) {
          var stick2 = complog.scrollHeight - complog.scrollTop
                       - complog.clientHeight < 40;
          complog.textContent += cl.data;
          if (complog.textContent.length > COMPLOG_MAX) {
            var cut = complog.textContent.length - (COMPLOG_MAX - 200000);
            var nl = complog.textContent.indexOf("\n", cut);
            complog.textContent = "[… older output trimmed …]\n"
              + complog.textContent.slice(nl >= 0 ? nl + 1 : cut);
          }
          if (stick2) complog.scrollTop = complog.scrollHeight;
        }
        ci = cl.index; co = cl.offset;
      }
      if (!d.running && interval < 10000) {
        interval = 10000;                            // terminal: slow down
        clearInterval(timer);
        timer = setInterval(tick, interval);
      }
    }

    var inFlight = false;                              // one request in flight: a tick while it is out asks nothing
    function tick() {
      if (inFlight || document.hidden || (level && !window.lhpcShown(level))) return;   // out, hidden, level or a block around it closed
      inFlight = true;
      fetch("/api/auto-install?offset=" + offset + "&ci=" + ci + "&co=" + co,
            {cache: "no-store"})
        .then(function (r) { return r.json(); })
        .then(render)
        .catch(function () { /* transient */ })
        .then(function () { inFlight = false; });
    }

    function run() {                                  // shown (or loaded): one now, then a fresh interval from it
      clearInterval(timer);
      timer = null;
      if (!document.hidden) { tick(); timer = setInterval(tick, interval); }
    }
    document.addEventListener("visibilitychange", run);
    run();
  }

  /* Selection-table assistance (convenience only — the server does the authoritative refuse+warn):
   * the "All" master row sets every applicable (enabled) row of its column. W206: no box checks another
   * (no dependency auto-enabling) — on an update a dependency must not be pulled in; a skipped dependency
   * that is not ready is refused by the server, naming it. */
  function initForm(root) {
    var form = root.querySelector("#ai-form");
    var table = root.querySelector("#ai-select");
    if (!form || !table) return;
    function rows() { return table.querySelectorAll('tr[data-stack]'); }
    function cell(row, cls) { return row.querySelector("." + cls); }
    function bindAll(masterId, rowCls, isSelect) {
      var m = root.querySelector("#" + masterId);
      if (!m) return;
      m.addEventListener("change", function () {
        if (isSelect && m.value === "") return;  // the "Set all versions…" placeholder: no action
        rows().forEach(function (r) {
          var el = cell(r, rowCls);
          if (!el || el.disabled) return;
          if (isSelect && m.value === "default") {
            // "Each stack's default": back to the option the row was rendered with.
            var d = Array.prototype.filter.call(el.options, function (o) { return o.defaultSelected; })[0];
            if (d) el.value = d.value;
          } else if (isSelect) {
            // A row only offers the channels ITS stack allows: "Binary" is absent where no
            // artifact is published. Assigning a value a <select> does not have would silently
            // blank it, so leave such rows on their own choice instead.
            var has = Array.prototype.some.call(el.options, function (o) { return o.value === m.value; });
            if (has) el.value = m.value;
          } else {
            el.checked = m.checked;
          }
        });
        if (isSelect) {
          syncAllChannels();                   // a master channel change may disable rows' tests
          m.value = "";                        // an action, not a state: never claim a channel the rows may not have
        }
      });
    }
    // Host tests need a SOURCE checkout: a binary install has none, and the server refuses the
    // combination outright. Reflect that in the row instead of letting the operator tick a box
    // whose run would be rejected — and restore it when the channel goes back to source.
    var BINARY_TESTS_HINT =
      "Host tests need a source channel — a binary install has no test tree";
    function syncRowChannel(r) {
      var sel = cell(r, "ai-version"), tests = cell(r, "ai-tests"), tx = cell(r, "ai-tx");
      var binary = !!sel && sel.value === "binary";
      var testable = r.getAttribute("data-testable") === "1";
      var txCapable = r.getAttribute("data-txcapable") === "1";
      if (tests) {
        tests.disabled = binary || !testable;
        if (tests.disabled) tests.checked = false;
        tests.title = binary ? BINARY_TESTS_HINT : "";
      }
      if (tx) {
        // The TX test runs ON TOP of the host tests (the server requires install+tests), so it
        // follows them down.
        tx.disabled = binary || !txCapable;
        if (tx.disabled) tx.checked = false;
        tx.title = binary ? BINARY_TESTS_HINT : "";
      }
    }
    function syncAllChannels() { rows().forEach(syncRowChannel); }
    rows().forEach(function (r) {
      var sel = cell(r, "ai-version");
      if (sel) sel.addEventListener("change", function () { syncRowChannel(r); });
    });

    bindAll("ai-all-install", "ai-install", false);
    bindAll("ai-all-tests", "ai-tests", false);
    bindAll("ai-all-tx", "ai-tx", false);
    bindAll("ai-all-version", "ai-version", true);
    syncAllChannels();                          // initial state (binary is the default for some)
  }

  function init(root) { initRun(root); initForm(root); }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { init(document); });
  } else {
    init(document);
  }
  document.addEventListener("lhpc:bodyloaded", function (e) {
    var root = (e.detail || {}).root;
    if (root && root.querySelector("#ai-run, #ai-form")) init(root);
  });
})();
