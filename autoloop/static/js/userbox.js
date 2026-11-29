(function () {
  if (!window.doLogout) {
    window.doLogout = function () {
      fetch('/logout', { method: 'POST', credentials: 'same-origin' }).catch(function () {}).finally(function () {
        location.href = '/login';
      });
    };
  }
  window.toggleUserMenu = function (ev) {
    if (ev) { ev.preventDefault(); ev.stopPropagation(); }
    var menu = document.getElementById('userMenu');
    if (!menu) return;
    var open = menu.classList.contains('on');
    document.querySelectorAll('.usermenu.on').forEach(function (x) { x.classList.remove('on'); });
    if (!open) menu.classList.add('on');
  };
  document.addEventListener('click', function (ev) {
    if (!ev.target.closest('.userbox')) {
      document.querySelectorAll('.usermenu.on').forEach(function (x) { x.classList.remove('on'); });
    }
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') {
      document.querySelectorAll('.usermenu.on').forEach(function (x) { x.classList.remove('on'); });
    }
  });
})();
