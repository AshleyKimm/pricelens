// Copy buttons (Layer 6): <button data-copy="text" hidden>. The only script on the site: same origin, no inline
// code, no third parties (CSP script-src 'self'). Buttons start hidden, so without JavaScript there's no dead
// button, just the text to select.
(function () {
  "use strict";

  function fallbackCopy(text) {
    // navigator.clipboard needs https or localhost; on plain http over home Wi-Fi this older way still works.
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    document.body.removeChild(area);
    return ok ? Promise.resolve() : Promise.reject(new Error("copy failed"));
  }

  function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () { return fallbackCopy(text); });
    }
    return fallbackCopy(text);
  }

  function flash(button, label, cls) {
    var original = button.getAttribute("data-label") || button.textContent;
    button.setAttribute("data-label", original);
    button.textContent = label;
    button.classList.add(cls);
    window.setTimeout(function () {
      button.textContent = original;
      button.classList.remove(cls);
    }, 1600);
  }

  document.addEventListener("DOMContentLoaded", function () {
    var buttons = document.querySelectorAll("button[data-copy]");
    for (var i = 0; i < buttons.length; i++) { buttons[i].hidden = false; }
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest ? event.target.closest("button[data-copy]") : null;
    if (!button) { return; }
    event.preventDefault();
    copy(button.getAttribute("data-copy")).then(
      function () { flash(button, "Copied ✓", "copied"); },
      function () { flash(button, "Press Ctrl+C", "failed"); }
    );
  });
})();
