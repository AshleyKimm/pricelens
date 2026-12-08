// Food type quiz in the read-only demo (and its static copy, which has no server to post to): score the answers
// here and open the matching type page. The same rule as foodtype.score: each axis has three questions, and the
// letter picked at least twice wins. In local mode the form posts to the server instead and this does nothing.
(function () {
  var form = document.getElementById("quiz");
  if (!form || !form.hasAttribute("data-client")) return;
  var button = form.querySelector("button[type=submit]");
  if (button) button.hidden = false;
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var counts = {};
    form.querySelectorAll("input[type=radio]:checked").forEach(function (r) {
      var letter = r.getAttribute("data-letter");
      counts[letter] = (counts[letter] || 0) + 1;
    });
    var code = "";
    form.querySelectorAll("[data-axis]").forEach(function (axis) {
      var a = axis.getAttribute("data-a"), b = axis.getAttribute("data-b");
      code += (counts[a] || 0) >= 2 ? a : b;
    });
    var link = document.querySelector('a[data-type="' + code + '"]');
    if (link) window.location.href = link.href;
  });
})();
