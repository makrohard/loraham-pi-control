/* Home: move the dashboard's cards into any order and rows. A card is dragged by its header (its top <summary>):
 * mouse / pen after 6 px of movement, touch after a 450 ms hold (a quick swipe scrolls the page); the
 * keyboard uses the card's "Move" button (Enter/Space picks up and drops, arrows move, Escape cancels). The layout
 * (rows of card ids) is kept per browser in localStorage and re-applied on load; "Reset layout" restores the
 * server's order. Only [data-card] elements move: the fresh-install "No radio configured yet" card stays put. */
(function () {
  "use strict";
  var root = document.getElementById("dashcards");
  if (!root) return;
  var KEY = "lhpc:dash-layout", HOLD_MS = 450, SLOP = 6;
  var cards = {};
  Array.prototype.forEach.call(root.querySelectorAll("[data-card]"), function (c) { cards[c.getAttribute("data-card")] = c; });
  var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var drag = null, kb = null;
  var live = document.createElement("div");
  live.className = "visually-hidden"; live.setAttribute("aria-live", "polite");
  var lines = document.createElement("div");
  lines.className = "dnd-lines";
  root.appendChild(lines);
  document.body.appendChild(live);

  function lsGet() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function lsSet(v) { try { localStorage.setItem(KEY, v); } catch (e) { /* private mode: not kept */ } }
  function lsDel() { try { localStorage.removeItem(KEY); } catch (e) { /* ignore */ } }
  function say(t) { live.textContent = t; }

  // ---------- rows ----------
  function rows() { return Array.prototype.filter.call(root.children, function (c) { return c.classList.contains("dash-sec"); }); }
  function isCard(n) { return n.hasAttribute && n.hasAttribute("data-card") && !n.classList.contains("drag-lift"); }
  function cardsOf(r) { return Array.prototype.filter.call(r.children, isCard); }
  function title(card) { var h = card.querySelector(":scope > details > summary h2"); return h ? h.textContent.trim() : "Card"; }
  function newRow(k) { var r = document.createElement("div"); r.className = "dash-sec"; root.insertBefore(r, rows()[k] || lines); return r; }
  function insertAt(r, node, i) { var list = cardsOf(r).filter(function (x) { return x !== node; }); r.insertBefore(node, list[i] || null); }
  function cleanRows() { rows().forEach(function (r) { if (!r.children.length) root.removeChild(r); }); }   // a row with no element goes

  // ---------- layout: read, write, apply ----------
  function serialize() {                                // every row that holds an element; the fixed card's row may hold no card
    return rows().filter(function (r) { return r.children.length; })
      .map(function (r) { return cardsOf(r).map(function (c) { return c.getAttribute("data-card"); }); });
  }
  var DEFAULT = serialize();                            // the server's order
  function save() { lsSet(JSON.stringify(serialize())); }
  function sanitize(o) {                                // unknown and repeated ids dropped, empty rows dropped but the first
    var seen = {}, out = (Array.isArray(o) ? o : []).map(function (r) {
      return (Array.isArray(r) ? r : []).filter(function (id) {
        if (typeof id !== "string" || !cards[id] || seen[id]) return false;
        seen[id] = 1; return true;
      });
    }).filter(function (r, i) { return r.length || i === 0; });   // an empty first row: the fixed card's own row
    var miss = Object.keys(cards).filter(function (id) { return !seen[id]; });   // in the server's order
    var isRadio = function (id) { return cards[id].hasAttribute("data-radio-rid"); };
    var fresh = miss.filter(isRadio), other = miss.filter(function (id) { return !isRadio(id); });
    if (fresh.length) out[0] = fresh.concat(out[0] || []);   // a radio the layout does not know: first in the first row
    if (other.length) out.push(other);                  // any other card it does not know: a row of its own at the end
    return out;
  }
  function saved() { try { var raw = lsGet(); if (raw) return sanitize(JSON.parse(raw)); } catch (e) { /* unreadable */ } return null; }
  function apply(layout) {
    layout.forEach(function (ids, i) { var r = rows()[i] || newRow(i); ids.forEach(function (id) { r.appendChild(cards[id]); }); });
    cleanRows();
  }

  // FLIP: note every card's place, change the DOM, then slide each card from its old place to the new one.
  function flip(mutate) {
    var els = Array.prototype.slice.call(root.querySelectorAll("[data-card]:not(.drag-lift), .card-ph"));
    var first = els.map(function (e) { return e.getBoundingClientRect(); });
    mutate();
    if (reduced) return;
    els.forEach(function (e, i) {
      if (!e.isConnected) return;
      var b = e.getBoundingClientRect(), dx = first[i].left - b.left, dy = first[i].top - b.top;
      if (!dx && !dy) return;
      e.style.transition = "none"; e.style.transform = "translate(" + dx + "px," + dy + "px)";
      void e.offsetWidth;
      e.style.transition = "transform .2s ease"; e.style.transform = "";
    });
  }
  function homeOf(card) { var r = card.parentNode; return { row: r, prev: r.previousElementSibling, index: cardsOf(r).indexOf(card) }; }
  function restoreHome(node, h) {
    if (!h.row.isConnected) root.insertBefore(h.row, h.prev && h.prev.isConnected ? h.prev.nextSibling : rows()[0] || lines);
    insertAt(h.row, node, h.index);
  }
  function where(card) {
    var list = rows(), r = card.parentNode;
    return "row " + (list.indexOf(r) + 1) + ", position " + (cardsOf(r).indexOf(card) + 1);
  }

  // ---------- mouse, pen, touch: the card's top summary is the handle ----------
  function handleOf(t) {
    var s = t.closest && t.closest("summary");
    return s && s.parentNode.tagName === "DETAILS" && s.parentNode.parentNode.hasAttribute("data-card") ? s : null;
  }
  root.addEventListener("pointerdown", function (e) {
    var h = handleOf(e.target);
    if (!h || drag || (e.pointerType === "mouse" && e.button !== 0)) return;
    drag = { card: h.parentNode.parentNode, pid: e.pointerId, sx: e.clientX, sy: e.clientY, x: e.clientX, y: e.clientY,
             touch: e.pointerType === "touch", started: false, hold: 0 };
    if (drag.touch) drag.hold = setTimeout(function () { if (drag && !drag.started) startDrag(); }, HOLD_MS);
  });
  document.addEventListener("pointermove", function (e) {
    if (!drag || e.pointerId !== drag.pid) return;
    drag.x = e.clientX; drag.y = e.clientY;
    if (!drag.started) {
      if (Math.abs(drag.x - drag.sx) + Math.abs(drag.y - drag.sy) < SLOP) return;
      if (drag.touch) { clearTimeout(drag.hold); drag = null; return; }   // moved before the hold: the page scrolls
      startDrag();
    }
    e.preventDefault();
    follow();
  });
  // once a touch drag holds, the finger moves the card, not the page (the header keeps touch-action: pan-y)
  document.addEventListener("touchmove", function (e) { if (drag && drag.started && drag.touch) e.preventDefault(); },
                            { passive: false });
  document.addEventListener("pointerup", function (e) { if (drag && e.pointerId === drag.pid) finishDrag(true); });
  document.addEventListener("pointercancel", function (e) { if (drag && e.pointerId === drag.pid) finishDrag(false); });
  window.addEventListener("blur", function () { if (drag) finishDrag(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && drag) { e.preventDefault(); finishDrag(false); } });

  function startDrag() {
    var card = drag.card, r = card.getBoundingClientRect(), ph = document.createElement("div");
    drag.started = true; drag.home = homeOf(card); drag.offx = drag.sx - r.left; drag.offy = drag.sy - r.top;
    ph.className = "card-ph"; ph.style.width = r.width + "px"; ph.style.height = r.height + "px"; drag.ph = ph;
    flip(function () {
      card.parentNode.insertBefore(ph, card);
      document.body.appendChild(card);                 // out of the flow; the placeholder keeps its place
      card.style.width = r.width + "px"; card.style.left = r.left + "px"; card.style.top = r.top + "px";
      card.classList.add("drag-lift"); document.body.classList.add("dnd-active");
    });
    // the lifted card takes no pointer events: the page holds the pointer, so the ending click never reaches a header
    try { document.documentElement.setPointerCapture(drag.pid); } catch (e) { /* the pointer is gone */ }
    say("Picked up " + title(card));
  }
  function follow() {
    drag.card.style.left = (drag.x - drag.offx) + "px"; drag.card.style.top = (drag.y - drag.offy) + "px";
    retarget();
  }
  // the fresh-install "No radio configured yet" card (#radio-none) opens row 1: nothing goes above it
  function fixedTop() { var f = rows()[0] && rows()[0].firstElementChild; return !!f && f.id === "radio-none"; }
  function lineYs() {                                    // 0 = above the first row ... n = below the last one
    var list = rows(); if (!list.length) return [];
    return [list[0].getBoundingClientRect().top - 6].concat(list.map(function (r) { return r.getBoundingClientRect().bottom - 9; }));
  }
  function drawLines(active) {
    lines.textContent = "";
    if (!drag) return;
    var top = root.getBoundingClientRect().top;
    lineYs().forEach(function (y, k) {
      if (k === 0 && fixedTop()) return;
      var d = document.createElement("div"); d.className = "insline" + (k === active ? " on" : "");
      d.style.top = (y - top) + "px"; lines.appendChild(d);
    });
  }
  function rowAt(y) {
    var best = null, bd = Infinity;
    rows().forEach(function (r) {
      var b = r.getBoundingClientRect(), d = y < b.top ? b.top - y : (y > b.bottom ? y - b.bottom : 0);
      if (d < bd) { bd = d; best = r; }
    });
    return best;
  }
  function slotFor(r, x, y) {
    var list = cardsOf(r);
    for (var i = 0; i < list.length; i++) {
      var b = list[i].getBoundingClientRect();
      if (y < b.top || (y <= b.bottom && x < b.left + b.width / 2)) return i;
    }
    return list.length;
  }
  function retarget() {
    var ph = drag.ph, ys = lineYs(), k = -1, bd = 15;
    ys.forEach(function (ly, j) { if (Math.abs(drag.y - ly) < bd) { bd = Math.abs(drag.y - ly); k = j; } });
    if (k === 0 && fixedTop()) k = -1;                   // no row above the fixed card: the drop goes into row 1
    if (k >= 0) {                                        // on a line: a new row for this card
      var own = rows().indexOf(ph.parentNode), alone = ph.parentNode.children.length === 1;
      if (!(alone && (k === own || k === own + 1))) flip(function () { newRow(k).appendChild(ph); cleanRows(); });
      drawLines(rows().indexOf(ph.parentNode));
      return;
    }
    var r = rowAt(drag.y); if (!r) return;
    var pb = ph.parentNode === r && ph.getBoundingClientRect();
    if (pb && drag.x >= pb.left && drag.x <= pb.right && drag.y >= pb.top && drag.y <= pb.bottom) return;   // over the gap
    var ref = cardsOf(r)[slotFor(r, drag.x, drag.y)] || null;
    if (!(ph.parentNode === r && ph.nextElementSibling === ref)) flip(function () { r.insertBefore(ph, ref); cleanRows(); });
    drawLines(-1);
  }
  function finishDrag(commit) {
    var d = drag; drag = null;
    clearTimeout(d.hold);
    if (!d.started) return;
    try { document.documentElement.releasePointerCapture(d.pid); } catch (e) { /* already released */ }
    var card = d.card, ph = d.ph;
    flip(function () {
      if (!commit) restoreHome(ph, d.home);
      ph.parentNode.insertBefore(card, ph); ph.parentNode.removeChild(ph);
      card.classList.remove("drag-lift"); card.style.width = card.style.left = card.style.top = "";
      document.body.classList.remove("dnd-active"); lines.textContent = ""; cleanRows();
    });
    if (commit) { save(); say(title(card) + " dropped in " + where(card)); } else say("Move cancelled");
  }

  // ---------- keyboard: the card's Move button ----------
  function moveKb(key) {
    var card = kb.card, r = card.parentNode, list = rows(), ri = list.indexOf(r), its = cardsOf(r), i = its.indexOf(card);
    var tgt = null, ti = 0, fresh = -1;
    if (key === "ArrowLeft") { if (i > 0) { tgt = r; ti = i - 1; } else if (ri > 0) { tgt = list[ri - 1]; ti = cardsOf(tgt).length; } }
    else if (key === "ArrowRight") { if (i < its.length - 1) { tgt = r; ti = i + 1; } else if (ri < list.length - 1) { tgt = list[ri + 1]; ti = 0; } }
    else {
      var down = key === "ArrowDown", nb = list[ri + (down ? 1 : -1)];
      if (nb) { tgt = nb; ti = Math.min(i, cardsOf(nb).length); }
      else if (r.children.length > 1 && (down || ri > 0 || !fixedTop())) fresh = down ? ri + 1 : ri;   // beyond the
                                                                        // first / last row: a new row
    }
    if (fresh >= 0) flip(function () { newRow(fresh).appendChild(card); cleanRows(); });
    else if (tgt) flip(function () { insertAt(tgt, card, ti); cleanRows(); });
    else { say("Cannot move further"); return; }
    kb.button.focus({ preventScroll: true });
    say(title(card) + " moved to " + where(card));
  }
  function endKb(commit) {
    var k = kb; kb = null;
    flip(function () { if (!commit) restoreHome(k.card, k.home); k.card.classList.remove("kb-lift"); cleanRows(); });
    k.button.focus({ preventScroll: true });
    if (commit) { save(); say(title(k.card) + " dropped in " + where(k.card)); } else say("Move cancelled");
  }
  Object.keys(cards).forEach(function (id) {
    var card = cards[id], b = card.querySelector(":scope > .row-actions > .dnd-move");
    if (!b) return;
    b.setAttribute("aria-label", "Move " + title(card));
    b.hidden = false;
    b.addEventListener("click", function () {           // Enter / Space on the button
      if (kb && kb.card === card) { endKb(true); return; }
      if (kb) endKb(true);
      kb = { card: card, button: b, home: homeOf(card) };
      card.classList.add("kb-lift");
      say(title(card) + " picked up, " + where(card) + ". Arrow keys move it, Enter or Space drops, Escape cancels.");
    });
    b.addEventListener("keydown", function (e) {
      if (!kb || kb.card !== card) return;
      if (e.key === "Escape") { e.preventDefault(); endKb(false); }
      else if (e.key.indexOf("Arrow") === 0) { e.preventDefault(); moveKb(e.key); }
      else if (e.key === "Tab") endKb(true);           // leaving the button drops the card where it is
    });
  });
  // (moving a card in the DOM takes the focus off its button, so a blur cannot mean "done"; a press elsewhere does)
  document.addEventListener("pointerdown", function (e) { if (kb && e.target !== kb.button) endKb(true); }, true);

  // ---------- reset + start ----------
  var reset = document.getElementById("dash-reset");
  if (reset) {
    reset.hidden = false;
    reset.addEventListener("click", function () {
      if (kb) endKb(false);
      lsDel();
      flip(function () { apply(DEFAULT); });
      say("Layout reset");
    });
  }
  var mine = saved();
  if (mine) apply(mine);
})();
