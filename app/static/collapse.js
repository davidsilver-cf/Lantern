// Minimize and expand panels on the pool, fund and donor pages, like the Setup panel.
// Each panel whose first element is its <h2> gets a toggle button in the heading.
// The choice is kept in localStorage per page kind and heading, so minimizing
// "Import a statement" on one pool minimizes it on every pool page.
(function () {
  function title(h2) {
    for (var n = h2.firstChild; n; n = n.nextSibling) {
      if (n.nodeType === 3 && n.textContent.trim()) return n.textContent.split(' \u00b7 ')[0].trim();
    }
    return h2.textContent.trim();
  }
  function store(key, val) {
    try { if (val) localStorage.setItem(key, '1'); else localStorage.removeItem(key); } catch (e) {}
  }
  function stored(key) {
    try { return localStorage.getItem(key) === '1'; } catch (e) { return false; }
  }
  document.addEventListener('DOMContentLoaded', function () {
    var main = document.querySelector('main[data-collapsible]');
    if (!main) return;
    var kind = main.getAttribute('data-collapsible');
    var panels = [];
    main.querySelectorAll('.panel').forEach(function (p) {
      var h2 = p.firstElementChild;
      if (!h2 || h2.tagName !== 'H2') return;
      var key = 'lantern-min:' + kind + ':' + title(h2);
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'min-toggle';
      function set(min) {
        p.classList.toggle('minimized', min);
        b.setAttribute('aria-expanded', String(!min));
        b.title = min ? 'Expand' : 'Minimize';
        b.setAttribute('aria-label', (min ? 'Expand ' : 'Minimize ') + title(h2));
        b.textContent = min ? '+' : '\u2212';
      }
      b.addEventListener('click', function () {
        var min = !p.classList.contains('minimized');
        set(min); store(key, min);
      });
      h2.insertBefore(b, h2.firstChild);
      set(stored(key));
      panels.push({ set: set, key: key });
    });
    var head = main.querySelector('.head');
    if (head && panels.length > 1) {
      var bar = document.createElement('div');
      bar.className = 'min-all';
      [['Minimize all', true], ['Expand all', false]].forEach(function (o) {
        var btn = document.createElement('button');
        btn.type = 'button'; btn.className = 'linkish'; btn.textContent = o[0];
        btn.addEventListener('click', function () {
          panels.forEach(function (x) { x.set(o[1]); store(x.key, o[1]); });
        });
        bar.appendChild(btn);
      });
      head.parentNode.insertBefore(bar, head.nextSibling);
    }
  });
})();
