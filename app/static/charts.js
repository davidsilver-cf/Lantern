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
  document.querySelectorAll('figure.chart').forEach(function (fig) {
    fig.querySelectorAll('[data-tip]').forEach(function (el) {
      el.addEventListener('pointermove', function (e) { show(fig, el, e); });
      el.addEventListener('focus', function () { show(fig, el, null); });
      el.addEventListener('blur', function () { hide(fig); });
    });
    fig.addEventListener('pointerleave', function () { hide(fig); });
  });
})();
