// What a person typed into a settings form stays until it is saved or discarded: after a save or an apply that failed,
// after a reload, and when a row is closed and opened again. One rule set; a form that stores settings carries
// `data-keep`, every other form is left alone.
//  - The stored value of a control is the one the server rendered (the DOM's defaultValue / defaultChecked /
//    defaultSelected). A form's draft = its controls that differ from it, as [stored, typed], in this tab's
//    sessionStorage (gone with the tab; another tab or browser shows the stored values).
//  - Never kept: passwords, keys, passphrases (type=password or a name SECRET matches), consents (AFRESH), and what
//    sits in an element with `data-no-keep`. A new field of that kind needs such a name, or `data-no-keep`.
//  - A control gets its typed value back only while the stored value under it is the one typed over: a newer stored
//    value wins. The draft of the form that was just sent is dropped when the page's action results are all green, and
//    on a page with `data-keep-saved`: its values are saved, and the result may come at another address, whose
//    storage is another one.
//  - A form whose fields are named by position gives its rows as the value of `data-keep`: other rows, no draft.
//  - Changed controls carry the class `unsaved`; one line after the form says so and offers "Discard changes".
//  - A button or form with `data-keep-reset` (its value: the id of the form it resets, empty: its own form) drops that
//    form's draft. A button with `data-keep-draft` sends one value of the form: the other typed ones stay.
// Where sessionStorage is blocked or full nothing is kept, the line says so, and nothing breaks.
(function () {
  "use strict";

  var PREFIX = "lhpc:draft:";
  var SENT = PREFIX + "sent";                  // the form the last submit sent; the next page load takes it
  var SECRET = /pass|psk|secret|key|token/i;   // never kept; the line after the form says so
  var AFRESH = /confirm|accept_/i;             // a consent: never kept, given afresh each time
  var PER_RENDER = /^(_csrf|return|_level|_slot|shown_.*|applied_.*)$/;
  var SKIP = { hidden: 1, file: 1, submit: 1, button: 1, reset: 1, image: 1 };

  function kind(c) {                           // "kept", "secret", or "": not filled in by a person, or given afresh
    if (!c.name || c.disabled || c.tagName === "BUTTON" || c.tagName === "FIELDSET") return "";
    if (c.type === "password") return "secret";
    if (SKIP[c.type] || AFRESH.test(c.name) || c.closest("[data-no-keep]")) return "";
    return SECRET.test(c.name) ? "secret" : "kept";
  }
  function controls(form, k) {
    return Array.prototype.filter.call(form.elements, function (c) { return kind(c) === k; });
  }
  function choice(c, was) {                    // a radio group is one value: that of its chosen button, now or as stored
    var b = Array.prototype.filter.call(c.form.elements, function (x) {
      return x.type === "radio" && x.name === c.name && (was ? x.defaultChecked : x.checked);
    })[0];
    return b ? b.value : "";
  }
  function fid(c) { return c.type === "checkbox" ? c.name + "=" + c.value : c.name; }
  function typed(c) { return c.type === "radio" ? choice(c) : c.type === "checkbox" ? (c.checked ? "1" : "") : c.value; }
  function stored(c) {
    if (c.type === "radio") return choice(c, true);
    if (c.type === "checkbox") return c.defaultChecked ? "1" : "";
    if (c.tagName !== "SELECT") return c.defaultValue;
    var o = Array.prototype.filter.call(c.options, function (x) { return x.defaultSelected; })[0] || c.options[0];
    return o ? o.value : "";
  }
  function changed(form) {                     // of a radio group: its newly chosen button
    return controls(form, "kept").filter(function (c) {
      return typed(c) !== stored(c) && !(c.type === "radio" && !c.checked);
    });
  }

  function key(form) {                         // its identity: action, hidden fields (app.py _renders_form), rows
    var hid = Array.prototype.filter.call(form.elements, function (c) {
      return c.type === "hidden" && c.name && !PER_RENDER.test(c.name);
    }).map(function (c) { return c.name + "=" + c.value; }).sort();
    return [PREFIX + (form.getAttribute("action") || ""), hid.join("&"), form.getAttribute("data-keep")].join("|");
  }
  function load(form) {
    try { return JSON.parse(sessionStorage.getItem(key(form)) || "null"); } catch (e) { return null; }
  }
  function drop(form) {
    try { sessionStorage.removeItem(key(form)); } catch (e) { /* private mode */ }
  }
  function write(form) {                       // the draft as the form stands now, none when nothing differs; false: not kept
    var f = {}, list = changed(form);
    list.forEach(function (c) { f[fid(c)] = [stored(c), typed(c)]; });
    try {
      if (list.length) sessionStorage.setItem(key(form), JSON.stringify(f));
      else sessionStorage.removeItem(key(form));
      return true;
    } catch (e) { drop(form); return false; }  // blocked or full: an older draft must not come back either
  }

  function mark(form, kept) {                  // the changed controls, and the line after the form (kept: what write said)
    var list = changed(form), n = list.length;
    controls(form, "kept").forEach(function (c) { c.classList.toggle("unsaved", list.indexOf(c) >= 0); });
    var note = form.nextElementSibling;
    if (!note || !note.classList.contains("unsaved-note")) note = null;
    if (!n) { if (note) note.remove(); return; }
    if (!note) {
      note = document.createElement("p");
      note.className = "unsaved-note";
      note.appendChild(document.createElement("span"));
      var b = document.createElement("button");
      b.type = "button"; b.className = "unsaved-discard"; b.textContent = "Discard changes";
      note.appendChild(b);
      form.insertAdjacentElement("afterend", note);
    }
    note.firstChild.textContent = "Not saved: " + n + " changed value" + (n === 1 ? "" : "s")
      + (!kept ? ". This browser cannot keep what you typed: it is lost when you leave or reload this page."
        : ", kept in this browser tab only." + (controls(form, "secret").length ? " Passwords are not kept." : ""));
  }
  function settle(form, back) {                // after the page's values were set: draft, other scripts, marks
    var kept = write(form);
    back.forEach(function (c) { c.dispatchEvent(new Event("change", { bubbles: true })); });
    mark(form, kept);
  }

  function restore(form) {
    var d = load(form);
    if (!d) return;
    settle(form, controls(form, "kept").filter(function (c) {
      var e = d[fid(c)];
      if (!e || e[0] !== stored(c)) return false;
      if (c.type === "radio" && c.value !== e[1]) return false;    // another button of the group is the typed one
      if (c.type === "radio") c.checked = true;
      else if (c.type === "checkbox") c.checked = e[1] === "1";
      else c.value = e[1];
      return true;
    }));
  }
  function restoreAll(root) {
    Array.prototype.forEach.call((root || document).querySelectorAll("form[data-keep]"), restore);
  }

  document.addEventListener("submit", function (e) {
    var form = e.target, by = e.submitter;
    if (!form.elements || e.defaultPrevented) return;              // a submit another script stopped sends nothing
    var reset = by && by.hasAttribute("data-keep-reset") ? by : form.hasAttribute("data-keep-reset") ? form : null;
    if (reset) {
      var id = reset.getAttribute("data-keep-reset"), target = id ? document.getElementById(id) : form;
      if (target) drop(target);
      return;
    }
    if (!form.hasAttribute("data-keep")) return;
    write(form);
    if (by && by.hasAttribute("data-keep-draft")) return;
    try { sessionStorage.setItem(SENT, key(form)); } catch (x) { /* private mode */ }
  });
  function edited(e) {
    var form = e.target && e.target.form;
    if (form && form.hasAttribute("data-keep")) mark(form, write(form));
  }
  document.addEventListener("input", edited);
  document.addEventListener("change", edited);
  document.addEventListener("click", function (e) {
    var b = e.target && e.target.closest && e.target.closest("button.unsaved-discard");
    var form = b && b.parentElement.previousElementSibling;
    if (!form || form.tagName !== "FORM") return;
    var was = changed(form);
    form.reset();
    settle(form, was);
  });

  function start() {
    var results = document.querySelectorAll(".depnote.flash, .depnote.panel-result");
    try {
      var sent = sessionStorage.getItem(SENT);
      sessionStorage.removeItem(SENT);
      var green = Array.prototype.every.call(results, function (r) { return r.classList.contains("depnote-ok"); });
      var saved = document.querySelector("[data-keep-saved]") || (results.length && green);
      if (sent && saved) sessionStorage.removeItem(sent);
    } catch (x) { /* private mode */ }
    restoreAll(document);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
  document.addEventListener("lhpc:bodyloaded", function (e) { restoreAll((e.detail || {}).root); });
})();
