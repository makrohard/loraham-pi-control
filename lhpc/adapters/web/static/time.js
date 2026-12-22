// The Time panel, while it is shown (shown.js): its clock and every time with an epoch tick once a second, the
// browser's own time is filled in, and the GNSS row comes from /api/gps every 10 s, one request at a time. An answer
// without a 2D or 3D fix or without a full date, or a failed request, clears that row's time and hides its "Use this".
// While no source holds the clock (data-waits) it also asks /api/system, every 3 s in chrony's first minute, else every
// 10 s, and loads the page again when the answer differs from what the page shows. A date or time being entered, or a
// form on its way, stops that reload.
// A form with data-now (here and on the confirm page) takes this browser's time along when it is sent.
(function () {
  "use strict";
  document.querySelectorAll("form[data-now]").forEach(function (form) {
    form.addEventListener("submit", function () { form.elements.shown_value.value = Date.now() / 1000; });
  });
  var row = document.getElementById("time-row");
  if (!row) return;
  var GPS_EVERY_S = 10;
  var ahead = {browser: 0};              // row -> how far its time is ahead of this browser's clock, in ms
  var wait = 0, inFlight = false;
  var waits = row.dataset.waits, shown = row.querySelector("summary .pill").textContent;
  var nextAsk = 0, asking = false, leaving = false;

  // The server read its times when it wrote the page, so they count from the page's first byte.
  var nav = performance.getEntriesByType("navigation")[0];
  var written = Date.now() - (nav ? performance.now() - nav.responseStart : 0);
  row.querySelectorAll("[data-epoch]").forEach(function (el) {
    ahead[el.dataset.clk] = Number(el.dataset.epoch) * 1000 - written;
  });

  // The box's zone, whatever zone the browser is in; a zone name the browser does not know = the page's offset.
  var shape = {weekday: "short", day: "2-digit", month: "short", year: "numeric",
               hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"};
  var zone, shift = 0;
  try { zone = new Intl.DateTimeFormat("en-US", Object.assign({timeZone: row.dataset.tz}, shape)); }
  catch (e) {
    zone = new Intl.DateTimeFormat("en-US", Object.assign({timeZone: "UTC"}, shape));
    shift = Number(row.dataset.offset) * 1000;
  }
  function stamp(ms) {
    var p = {};
    zone.formatToParts(new Date(ms + shift)).forEach(function (x) { p[x.type] = x.value; });
    return p.weekday + " " + p.day + " " + p.month + " " + p.year + ", " + p.hour + ":" + p.minute + ":" + p.second;
  }

  function cell(id) { return row.querySelector('[data-clk="' + id + '"]'); }

  function draw() {
    Object.keys(ahead).forEach(function (id) { cell(id).textContent = stamp(Date.now() + ahead[id]); });
    row.querySelectorAll("[data-use]").forEach(function (form) { form.hidden = !(form.dataset.use in ahead); });
    cell("utc").textContent = new Date(Date.now() + ahead.now).toISOString().slice(11, 19);
  }

  function gnss(d) {
    var fix = d && (d.state === "2d" || d.state === "3d");
    var ms = fix && d.time_has_date ? Date.parse(String(d.time).replace(" ", "T").replace(/Z?$/, "Z")) : NaN;
    var pill = row.querySelector('[data-src="gnss"] [data-state]');       // none while GNSS is in use
    if (isFinite(ms)) ahead.gnss = ms + 1000 * (typeof d.time_age === "number" ? d.time_age : 0) - Date.now();
    else { delete ahead.gnss; cell("gnss").textContent = ""; }
    draw();
    if (pill) pill.textContent = isFinite(ms) ? "available" : fix ? "no date" : (d && d.label) || "not known";
  }

  function ask() {
    inFlight = true;
    fetch("/api/gps", {cache: "no-store"})
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; })
      .then(function (d) { inFlight = false; wait = GPS_EVERY_S; gnss(d); });
  }

  function entering(el) { return el === document.activeElement || el.value !== el.defaultValue; }

  function follow(time) {
    if (!time || (time.label === shown && Boolean(time.syncing) === (waits === "syncing"))) return;
    if (leaving || !window.lhpcShown(row)) return;
    if (Array.from(row.querySelectorAll('input[type="date"], input[type="time"]')).some(entering)) return;
    leaving = true;
    history.replaceState(history.state, "", "#time-row");       // opens the panel again, also one opened by hand
    location.reload();
  }

  function askSource() {
    if (asking || --nextAsk > 0) return;
    asking = true;
    nextAsk = waits === "syncing" ? 3 : 10;
    fetch("/api/system", {cache: "no-store"})
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; })
      .then(function (d) { asking = false; follow(d && d.time); });
  }
  row.addEventListener("submit", function () { leaving = true; });        // a reload would lose the button's answer

  function tick() {
    if (!window.lhpcShown(row)) { wait = nextAsk = 0; return; }           // opened again: it asks at once
    draw();
    if (waits) askSource();
    if (inFlight || --wait > 0) return;
    ask();
  }
  tick();
  setInterval(tick, 1000);
})();
