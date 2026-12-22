/* 「更多」弹出菜单：贴底自动翻转 + 不继承行的透明度
 *
 * 两个坑一起修：
 * 1) 菜单是 .opsmenu-pop 这个 absolute 子元素，外层 .ruletable-scroll 是
 *    overflow-x:auto + overflow-y:hidden，纵向直接被裁；靠近视口底部还会被窗口挡住。
 *    → 打开时改成 fixed 定位，按 summary 的位置算坐标，下方不够就向上翻。
 * 2) 停用的规则行带着 style="opacity:.62"，子元素再怎么设 opacity:1 也救不回来，
 *    菜单会半透明、透出底下的字。
 *    → 打开时把菜单临时搬到 <body> 下（脱离那一行），关掉再放回去。
 */
(function(){
  if (window.__popMenuReady) return;
  window.__popMenuReady = true;

  var POP = '.opsmenu-pop';
  var MARGIN = 8;      // 菜单与视口边缘的最小留白
  var GAP = 4;         // 菜单与按钮之间的缝

  function eachOpen(fn){ document.querySelectorAll('.opsmenu[open]').forEach(fn); }

  function closeAll(except){
    eachOpen(function(d){ if (d !== except) d.open = false; });
  }

  // 表格重绘后原来的 details 已不在文档里，浮在 body 上的菜单也别留着
  function sweep(){
    document.querySelectorAll(POP + '.floating').forEach(function(p){
      if (!p.__home || !p.__home.isConnected) {
        p.__home = null;
        if (p.parentNode) p.parentNode.removeChild(p);
      }
    });
  }

  function clearFloat(pop){
    pop.classList.remove('floating');
    pop.style.left = '';
    pop.style.top = '';
    pop.style.minWidth = '';
    pop.style.maxHeight = '';
    pop.style.overflowY = '';
  }

  // 关掉时把菜单放回它原来的 details
  function reset(pop){
    clearFloat(pop);
    if (pop.__home) {
      if (pop.__home.isConnected) pop.__home.appendChild(pop);
      else if (pop.parentNode) pop.parentNode.removeChild(pop);
      pop.__home = null;
    }
  }

  function place(d){
    var sum = d.querySelector('summary');
    var pop = d.querySelector(POP);
    if (!sum || !pop) return;

    // 先归位、清掉浮动样式，在原来的布局里量自然尺寸
    var home = pop.__home || pop.parentNode;
    if (!home) return;
    if (pop.parentNode !== home) home.appendChild(pop);
    pop.__home = null;
    clearFloat(pop);

    var h = pop.offsetHeight;
    var w = pop.offsetWidth;
    var r = sum.getBoundingClientRect();
    var below = window.innerHeight - r.bottom - MARGIN - GAP;
    var above = r.top - MARGIN - GAP;

    // 上下都挤的时候选宽敞的一侧，再限高
    var down = below >= h ? true : (below >= above);
    var room = Math.max(80, down ? below : above);
    var shown = Math.min(h, room);
    var top = down ? r.bottom + GAP : r.top - shown - GAP;
    top = Math.max(MARGIN, Math.min(top, window.innerHeight - MARGIN - shown));

    var width = Math.max(w, 104);
    var left = r.right - width;
    left = Math.max(MARGIN, Math.min(left, window.innerWidth - MARGIN - width));

    // 搬到 body 下：跳出那一行的 opacity，也不再被表格的 overflow 裁
    pop.__home = home;
    document.body.appendChild(pop);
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
    sweep();
    if (d.open) {
      closeAll(d);
      place(d);
    } else {
      var pop = d.querySelector(POP);
      if (pop) reset(pop);
    }
  }, true);

  // 点菜单项后收起。菜单已经搬出 details，靠 __home 找回它属于哪个菜单。
  // 放在冒泡末尾并延后一拍：行内 onclick 先跑完，再收菜单。
  document.addEventListener('click', function(e){
    var t = e.target;
    if (!t || !t.closest) return;
    var btn = t.closest('.opsmenu-pop button');
    if (!btn) return;
    var pop = btn.closest('.opsmenu-pop');
    var d = pop && pop.__home ? pop.__home.closest('.opsmenu') : null;
    if (d) setTimeout(function(){ d.open = false; }, 0);
  });

  // 位置是按打开那一瞬间算的，页面一动就不再对；直接收起，别留个飘着的菜单
  function onMove(e){
    if (e && e.target && e.target.closest && e.target.closest(POP)) return;
    closeAll(null);
  }
  window.addEventListener('resize', onMove);
  window.addEventListener('scroll', onMove, true);
})();
