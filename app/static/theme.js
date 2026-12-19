// Light, dark or auto theme. Loaded in <head> without defer so the saved choice is on
// <html> before the page paints (no flash of the wrong theme). Auto follows the OS
// setting through the prefers-color-scheme rules in style.css.
(function () {
  var KEY = 'lantern-theme', root = document.documentElement;
  function saved() {
    try { var v = localStorage.getItem(KEY); return v === 'light' || v === 'dark' ? v : 'auto'; } catch (e) { return 'auto'; }
  }
  function apply(choice) {
    if (choice === 'auto') root.removeAttribute('data-theme'); else root.setAttribute('data-theme', choice);
    document.querySelectorAll('[data-theme-choice]').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b.getAttribute('data-theme-choice') === choice));
    });
  }
  apply(saved());
  document.addEventListener('DOMContentLoaded', function () {
    apply(saved());
    document.querySelectorAll('.theme-switch').forEach(function (g) { g.hidden = false; });
    document.querySelectorAll('[data-theme-choice]').forEach(function (b) {
      b.addEventListener('click', function () {
        var choice = b.getAttribute('data-theme-choice');
        try { if (choice === 'auto') localStorage.removeItem(KEY); else localStorage.setItem(KEY, choice); } catch (e) {}
        apply(choice);
      });
    });
  });
  // Another open tab changed the theme: follow it.
  window.addEventListener('storage', function (e) { if (e.key === KEY) apply(saved()); });
})();
