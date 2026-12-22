/* 「更多」弹出菜单定位：贴底 / 贴边时自动翻转，不被滚动容器裁掉
 *
 * 背景：规则表最后一行点「更多」，弹出层是 .opsmenu-pop 这个 absolute 子元素，
 * 外层 .ruletable-scroll 是 overflow-x:auto + overflow-y:hidden，纵向直接被裁；
 * 就算没被裁，靠近视口底部时也会被窗口底边挡住，根本点不到。
 *
 * 做法：菜单打开的那一瞬间改成 fixed 定位，按 summary 的位置算坐标——
 * 下方空间够就往下开，不够就往上开；左右也收进视口；
 * 空间实在太窄就限高并在菜单内部滚动。关掉时清掉内联样式。
 */
(function(){
  if (window.__popMenuReady) return;
  window.__popMenuReady = true;

  var POP = '.opsmenu-pop';
  var MARGIN = 8;      // 菜单与视口边缘的最小留白
  var GAP = 4;         // 菜单与按钮之间的缝

  function eachOpen(fn){
    document.querySelectorAll('.opsmenu[open]').forEach(function(d){ fn(d); });
  }

  function closeAll(except){
    eachOpen(function(d){ if (d !== except) d.open = false; });
  }

  function reset(pop){
    pop.classList.remove('floating');
    pop.style.left = '';
    pop.style.top = '';
    pop.style.minWidth = '';
    pop.style.maxHeight = '';
    pop.style.overflowY = '';
  }

  function place(d){
    var sum = d.querySelector('summary');
    var pop = d.querySelector(POP);
    if (!sum || !pop) return;
    reset(pop);

    // 先在原布局里量自然尺寸（菜单此刻已可见）
    var h = pop.offsetHeight;
    var w = pop.offsetWidth;
    var r = sum.getBoundingClientRect();
    var below = window.innerHeight - r.bottom - MARGIN - GAP;
    var above = r.top - MARGIN - GAP;

    // 上下都有点挤的时候，选宽敞的那一侧，再限高
    var down = below >= h ? true : (below >= above);
    var room = Math.max(80, down ? below : above);
    var top = down ? r.bottom + GAP : r.top - Math.min(h, room) - GAP;
    top = Math.max(MARGIN, Math.min(top, window.innerHeight - MARGIN - Math.min(h, room)));

    var width = Math.max(w, 104);
    var left = r.right - width;
    left = Math.max(MARGIN, Math.min(left, window.innerWidth - MARGIN - width));

    pop.classList.add('floating');
    pop.style.left = left + 'px';
    pop.style.top = top + 'px';
    pop.style.minWidth = Math.max(r.width, 104) + 'px';
    if (h > room) {
      pop.style.maxHeight = room + 'px';
      pop.style.overflowY = 'auto';
    }
  }

  // toggle 不冒泡，用捕获阶段才能统一接住
  document.addEventListener('toggle', function(e){
    var d = e.target;
    if (!d || !d.classList || !d.classList.contains('opsmenu')) return;
    if (d.open) {
      closeAll(d);
      place(d);
    } else {
      var pop = d.querySelector(POP);
      if (pop) reset(pop);
    }
  }, true);

  // 位置是按打开那一瞬间算的，页面一动就不再对；直接收起，别留个飘着的菜单
  function onMove(e){
    if (e && e.target && e.target.closest && e.target.closest(POP)) return;
    closeAll(null);
  }
  window.addEventListener('resize', onMove);
  window.addEventListener('scroll', onMove, true);
})();
