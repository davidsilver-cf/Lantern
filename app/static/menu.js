// Nested sidebar menus. The server opens the menu that holds the current page; any other
// menu stays how it was last left. Loaded right after the sidebar, without defer, so a
// remembered menu is open before the page paints.
(function () {
  document.querySelectorAll('nav.side details[data-menu]').forEach(function (menu) {
    var key = 'lantern-menu:' + menu.getAttribute('data-menu');
    try { if (localStorage.getItem(key) === '1') menu.open = true; } catch (e) {}
    menu.querySelector('summary').addEventListener('click', function () {
      // The click runs before the browser flips the menu, so the new state is the opposite.
      try { if (menu.open) localStorage.removeItem(key); else localStorage.setItem(key, '1'); } catch (e) {}
    });
  });
})();
