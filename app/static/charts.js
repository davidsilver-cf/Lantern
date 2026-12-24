// Hover and focus readouts for the SVG charts in app/charts.py. Labels go in with textContent.
(function () {
  function show(fig, el, evt) {
    var tip = fig.querySelector('.tip');
    var data = JSON.parse(el.getAttribute('data-tip'));
    tip.replaceChildren();
    var title = document.createElement('div'); title.className = 'tt'; title.textContent = data.t; tip.appendChild(title);
    data.r.forEach(function (r) {
      var row = document.createElement('div'); row.className = 'tr';
      var key = document.createElement('span'); key.className = 'key line'; if (r[2]) key.style.background = r[2]; else key.style.visibility = 'hidden';
      var val = document.createElement('strong'); val.textContent = r[1];
      var name = document.createElement('span'); name.className = 'tn'; name.textContent = r[0];
      row.append(key, val, name); tip.appendChild(row);
    });
    tip.hidden = false;
    var box = fig.getBoundingClientRect(), mark = el.getBoundingClientRect();
    var x = evt && evt.clientX ? evt.clientX - box.left : mark.left - box.left + mark.width / 2;
    var left = x + 14; if (left + tip.offsetWidth > box.width) left = x - tip.offsetWidth - 14;
    tip.style.left = Math.max(0, left) + 'px';
    tip.style.top = Math.max(0, (evt && evt.clientY ? evt.clientY - box.top : mark.top - box.top) - tip.offsetHeight - 10) + 'px';
    var xh = fig.querySelector('.xhair');
    if (xh && el.hasAttribute('data-x')) { xh.setAttribute('x1', el.dataset.x); xh.setAttribute('x2', el.dataset.x); xh.setAttribute('visibility', 'visible'); }
    fig.querySelectorAll('.on').forEach(function (o) { o.classList.remove('on'); });
    el.classList.add('on');
  }
  function hide(fig) {
    fig.querySelector('.tip').hidden = true;
    var xh = fig.querySelector('.xhair'); if (xh) xh.setAttribute('visibility', 'hidden');
    fig.querySelectorAll('.on').forEach(function (o) { o.classList.remove('on'); });
  }
  function bind(fig) {
    fig.querySelectorAll('[data-tip]').forEach(function (el) {
      el.addEventListener('pointermove', function (e) { show(fig, el, e); });
      el.addEventListener('focus', function () { show(fig, el, null); });
      el.addEventListener('blur', function () { hide(fig); });
    });
  }
  // Color filter: click a legend name or its color in a column. First click shows only that
  // color, the second hides it, the third shows everything. Another color starts over.
  function filter(fig) {
    var svg = fig.querySelector(':scope > svg'), all = svg.innerHTML;
    var items = fig.querySelectorAll('.legend.filter .item');
    var note = fig.querySelector('.filter-note [role=status]'), reset = fig.querySelector('.filter-note .reset');
    var hint = note.textContent, mode = 'all', active = null;
    function set(m, k) {
      mode = m; active = m === 'all' ? null : k;
      hide(fig);
      svg.innerHTML = m === 'all' ? all : fig.querySelector('template[data-view="' + m + '-' + k + '"]').content.firstChild.innerHTML;
      bind(fig);
      items.forEach(function (b) {
        var off = m === 'only' ? b.dataset.series !== k : m === 'hide' && b.dataset.series === k;
        b.classList.toggle('off', off);
        b.setAttribute('aria-pressed', String(!off));
      });
      var name = m === 'all' ? '' : items[k].dataset.name;
      note.textContent = m === 'all' ? hint : m === 'only' ? 'Showing only ' + name + '. Click it again to hide it instead.'
        : 'Showing everything except ' + name + '.';
      reset.hidden = m === 'all';
    }
    function click(k) { set(active !== k ? 'only' : mode === 'only' ? 'hide' : 'all', k); }
    items.forEach(function (b) {
      b.setAttribute('aria-pressed', 'true');
      b.addEventListener('click', function () { click(b.dataset.series); });
    });
    reset.addEventListener('click', function () { set('all'); items[0].focus(); });
    // The hover columns lie over the bars, so look through them for the color under the pointer.
    function under(e) {
      var hit = document.elementsFromPoint(e.clientX, e.clientY).map(function (el) { return el.closest('g[data-series]'); })
        .find(function (g) { return g && svg.contains(g); });
      return hit ? hit.dataset.series : null;
    }
    svg.addEventListener('click', function (e) { var k = under(e); if (k !== null) click(k); });
    svg.addEventListener('pointermove', function (e) { svg.classList.toggle('over', under(e) !== null); });
  }
  document.querySelectorAll('figure.chart').forEach(function (fig) {
    bind(fig);
    fig.addEventListener('pointerleave', function () { hide(fig); });
    if (fig.querySelector('.legend.filter')) filter(fig);
  });
})();
