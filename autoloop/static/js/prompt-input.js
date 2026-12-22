/* 提示词输入框的 @ 引用与 /skill 补全。
 *
 * 会话页有自己的一套（依赖页内状态），这里给其它页面一个独立的、不依赖页面变量的版本：
 * 只要调一次 PromptInput.watch('#tBrief, #tAc')，这些框里打 @ 或行首打 / 就能弹出菜单。
 *
 *   @             → 目标 / 任务 / 项目 / 待办 / 各连接器
 *   @goal:       → 目标列表，继续打字即筛选
 *   @gitee:      → 这个连接器能引用的对象种类
 *   @gitee:i:    → 具体对象（后端按关键字搜，标题和 id 都能打）
 *   /            → Skill 目录里的技能
 *
 * 菜单走事件委托，所以后渲染出来的输入框（比如弹层里的）也能自动生效。
 */
(function () {
  'use strict';
  if (window.PromptInput) return;

  var MENU_CLASS = 'pi-menu';
  var state = {
    selector: '',
    el: null,
    menu: null,
    rows: [],
    idx: 0,
    start: 0,
    mode: '',
    kind: '',
    conn: '',
    hint: '',
    raw: false,
    cache: {},
    skills: null,
    mentions: null,
    mentionsAt: 0
  };

  function EN() {
    var lang = document.documentElement.getAttribute('lang') || '';
    if (/^en/i.test(lang)) return true;
    if (window.__UI_LANG) return /^en/i.test(window.__UI_LANG);
    return false;
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function style() {
    if (document.getElementById('pi-style')) return;
    var css = ''
      + '.' + MENU_CLASS + '{position:fixed;z-index:2147483000;display:none;min-width:240px;max-width:420px;'
      + 'max-height:280px;overflow:auto;background:#fff;border:1px solid #d9dde3;border-radius:8px;'
      + 'box-shadow:0 8px 24px rgba(16,24,40,.12);padding:4px;font:13px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1f2329}'
      + '.' + MENU_CLASS + '.on{display:block}'
      + '.' + MENU_CLASS + ' .pi-hd{padding:6px 8px 4px;color:#8a9099;font-size:12px}'
      + '.' + MENU_CLASS + ' .pi-it{display:flex;gap:8px;align-items:baseline;padding:6px 8px;border-radius:6px;cursor:pointer}'
      + '.' + MENU_CLASS + ' .pi-it.on{background:#f2f6ff}'
      + '.' + MENU_CLASS + ' .pi-k{flex:0 0 auto;color:#8a9099;font-size:12px;font-family:ui-monospace,Consolas,monospace}'
      + '.' + MENU_CLASS + ' .pi-t{flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}'
      + '.' + MENU_CLASS + ' .pi-d{flex:0 0 auto;color:#8a9099;font-size:12px;max-width:45%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}'
      + '.' + MENU_CLASS + ' .pi-emp{padding:8px;color:#8a9099}';
    var st = document.createElement('style');
    st.id = 'pi-style';
    st.textContent = css;
    document.head.appendChild(st);
  }

  function menuEl() {
    if (state.menu) return state.menu;
    var el = document.createElement('div');
    el.className = MENU_CLASS;
    el.addEventListener('mousedown', function (e) {
      // 用 mousedown：blur 会先于 click 发生，click 就丢了
      var it = e.target.closest ? e.target.closest('.pi-it') : null;
      if (!it) return;
      e.preventDefault();
      pick(Number(it.getAttribute('data-i')));
    });
    document.body.appendChild(el);
    state.menu = el;
    return el;
  }

  function place(el) {
    var box = menuEl();
    var r = el.getBoundingClientRect();
    var h = Math.min(280, box.scrollHeight || 280);
    var top = r.bottom + 4;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 4);
    box.style.left = Math.max(8, Math.min(r.left, window.innerWidth - 440)) + 'px';
    box.style.top = top + 'px';
    box.style.width = Math.max(240, Math.min(r.width, 420)) + 'px';
  }

  function paint() {
    var box = menuEl();
    if (!state.rows.length) {
      box.innerHTML = '<div class="pi-emp">' + esc(state.hint || (EN() ? 'Nothing matched' : '没有匹配的')) + '</div>';
    } else {
      var html = state.hint ? '<div class="pi-hd">' + esc(state.hint) + '</div>' : '';
      state.rows.forEach(function (r, i) {
        html += '<div class="pi-it' + (i === state.idx ? ' on' : '') + '" data-i="' + i + '">' +
                (r.k ? '<span class="pi-k">' + esc(r.k) + '</span>' : '') +
                '<span class="pi-t">' + esc(r.label) + '</span>' +
                (r.desc ? '<span class="pi-d">' + esc(r.desc) + '</span>' : '') + '</div>';
      });
      box.innerHTML = html;
    }
    box.classList.add('on');
    var cur = box.querySelector('.pi-it.on');
    if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: 'nearest' });
  }

  function close() {
    state.rows = [];
    state.hint = '';
    state.raw = false;
    state.mode = '';
    if (state.menu) {
      state.menu.classList.remove('on');
      state.menu.innerHTML = '';
    }
  }

  function getJSON(url) {
    return fetch(url, { credentials: 'same-origin' }).then(function (r) { return r.json(); });
  }

  function mentions() {
    if (state.mentions && Date.now() - state.mentionsAt < 60000) return Promise.resolve(state.mentions);
    return getJSON('/factory/api/chat-mentions').then(function (d) {
      state.mentions = d || {};
      state.mentionsAt = Date.now();
      return state.mentions;
    }).catch(function () { return { connectors: [] }; });
  }

  function skills() {
    if (state.skills) return Promise.resolve(state.skills);
    return getJSON('/factory/api/skills').then(function (d) {
      state.skills = d || {};
      return state.skills;
    }).catch(function () { return { ok: false }; });
  }

  function objects(cid, kind, q) {
    var key = cid + ':' + kind + ':' + (q || '');
    if (state.cache[key]) return Promise.resolve(state.cache[key]);
    var url = '/factory/api/chat-mentions?connector=' + encodeURIComponent(cid) +
              '&kind=' + encodeURIComponent(kind) + '&q=' + encodeURIComponent(q || '');
    return getJSON(url).then(function (d) {
      var rows = (d && d.objects) || [];
      state.cache[key] = rows;
      state.cache[key + ':hint'] = (d && d.hint) || '';
      return rows;
    }).catch(function () { return []; });
  }

  function connOf(list, id) {
    for (var i = 0; i < (list || []).length; i++) if (list[i].id === id) return list[i];
    return null;
  }

  // 光标前那个 token 是什么
  function tokenAt(el) {
    var pos = el.selectionStart;
    if (pos == null || pos !== el.selectionEnd) return null;
    var before = el.value.slice(0, pos), m;
    m = before.match(/(^|\s)\/([^\s\/]*)$/);
    if (m) return { mode: 'skill', q: m[2], start: pos - m[2].length - 1 };
    // @goal:xx 这类内置分类要排在连接器前面判断：@goal: 本身也符合「名字:种类」的形状
    m = before.match(/@(goal|task|project|todo):([^\s]*)$/);
    if (m) return { mode: 'item', kind: m[1], q: m[2], start: pos - m[0].length };
    m = before.match(/@([A-Za-z0-9_-]+):([a-z]{1,4}):([^\s@]*)$/);
    if (m) return { mode: 'citem', conn: m[1], kind: m[2], q: m[3], start: pos - m[0].length };
    m = before.match(/@([A-Za-z0-9_-]+):([A-Za-z0-9_-]*)$/);
    if (m) return { mode: 'ckind', conn: m[1], q: m[2], start: pos - m[0].length };
    m = before.match(/@([^\s@:]*)$/);
    if (m) return { mode: 'cat', q: m[1], start: pos - m[0].length };
    return null;
  }

  var KINDS = { goal: 'goals', task: 'tasks', project: 'projects', todo: 'todos' };

  function cats(met, q) {
    var out = [
      { k: '@goal', label: EN() ? 'Goals' : '目标', kind: 'goal', text: '@goal:',
        match: 'goal goals 目标' },
      { k: '@task', label: EN() ? 'Tasks' : '任务', kind: 'task', text: '@task:',
        match: 'task tasks 任务 自动化' },
      { k: '@project', label: EN() ? 'Projects' : '项目', kind: 'project', text: '@project:',
        match: 'project projects 项目 工单' },
      { k: '@todo', label: EN() ? 'To-dos' : '待办', kind: 'todo', text: '@todo:',
        match: 'todo todos 待办 日历' }
    ];
    (met.connectors || []).forEach(function (c) {
      out.push({ k: '@' + c.id, label: c.name || c.id,
                 desc: (c.kinds || []).map(function (x) { return x.label; }).join(' / '),
                 text: '@' + c.id + ':', conn: c.id,
                 match: c.id + ' ' + (c.name || '') + ' 连接器 connector' });
    });
    return out;
  }

  function filterRows(rows, q) {
    var ql = String(q || '').toLowerCase();
    if (!ql) return rows;
    return rows.filter(function (r) {
      var hay = r.match !== undefined ? r.match : (r.label + ' ' + (r.desc || ''));
      return String(hay).toLowerCase().indexOf(ql) >= 0;
    });
  }

  function update(el) {
    var t = tokenAt(el);
    if (!t) { close(); state.muted = null; return; }
    if (state.muted) {
      if (state.muted.el === el && state.muted.start === t.start) { close(); return; }
      state.muted = null;
    }
    state.el = el;
    state.start = t.start;
    state.mode = t.mode;
    state.kind = t.kind || '';
    state.conn = t.conn || '';
    state.raw = false;
    state.hint = '';

    if (t.mode === 'skill') {
      skills().then(function (d) {
        if (!d.configured || !d.exists) {
          state.rows = [];
          state.hint = d.configured
            ? (EN() ? 'Skill directory not found: ' + (d.dir || '') : 'Skill 目录不存在：' + (d.dir || ''))
            : (EN() ? 'No skill directory — set it in System settings'
                    : '还没设 Skill 目录，去 系统参数 → Skill 目录 填一个');
          state.idx = 0;
          place(el); paint();
          return;
        }
        var rows = (d.items || []).map(function (it) {
          return { k: '/', label: it.name, desc: it.desc || (it.hasSkill ? '' : (EN() ? 'no SKILL.md' : '缺 SKILL.md')),
                   text: '/' + it.name + ' ', match: it.name + ' ' + (it.desc || '') };
        });
        state.rows = filterRows(rows, t.q);
        state.idx = 0;
        place(el); paint();
      });
      return;
    }

    mentions().then(function (met) {
      if (t.mode === 'cat') {
        state.rows = filterRows(cats(met, t.q), t.q);
        state.idx = 0;
        place(el); paint();
        return;
      }
      if (t.mode === 'ckind') {
        var c = connOf(met.connectors, t.conn);
        if (!c) { close(); return; }
        state.rows = ((c && c.kinds) || []).map(function (k) {
          return { k: '@' + t.conn, label: k.label, desc: k.id,
                   text: '@' + t.conn + ':' + k.id + ':', match: k.id + ' ' + k.label };
        });
        state.rows = filterRows(state.rows, t.q);
        state.idx = 0;
        place(el); paint();
        return;
      }
      if (t.mode === 'citem') {
        if (!connOf(met.connectors, t.conn)) { close(); return; }
        objects(t.conn, t.kind, t.q).then(function (all) {
          state.rows = (all || []).map(function (o) {
            return { k: String(o.key || ''), label: o.label || o.key, desc: o.desc || '',
                     text: '@' + (o.ref || (t.conn + ':' + t.kind + ':' + o.key)),
                     match: String(o.key || '') + ' ' + String(o.label || '') };
          });
          state.raw = true;
          state.hint = state.cache[t.conn + ':' + t.kind + ':' + (t.q || '') + ':hint'] || '';
          state.idx = 0;
          place(el); paint();
        });
        return;
      }
      // 选完一级分类之后：列这个分类下的条目
      var kind = t.mode === 'item' ? t.kind : '';
      var rows = ((met[KINDS[kind]] || []) || []).map(function (o) {
        var id = String(o.id || o.key || '');
        return { k: id, label: o.label || o.title || id, desc: o.desc || '',
                 text: '@' + kind + ':' + id,
                 match: (o.label || o.title || '') + ' ' + id };
      });
      state.rows = filterRows(rows, t.q);
      state.idx = 0;
      place(el); paint();
    });
  }

  function fire(el) {
    var ev;
    try { ev = new Event('input', { bubbles: true }); }
    catch (e) { ev = document.createEvent('Event'); ev.initEvent('input', true, true); }
    el.dispatchEvent(ev);
  }

  // 把 [state.start, 光标) 换成 text，光标停在插入内容之后
  function replace(el, text) {
    var head = el.value.slice(0, state.start);
    var tail = el.value.slice(el.selectionStart);
    el.value = head + text + tail;
    var caret = head.length + text.length;
    el.focus();
    el.setSelectionRange(caret, caret);
    fire(el);
    return caret;
  }

  function insert(el, text) {
    close();
    replace(el, /\s$/.test(text) ? text : text + ' ');
    update(el);
  }

  function pick(i) {
    var el = state.el, row = state.rows[i];
    if (!el || !row) return;
    if (state.mode === 'cat' && row.kind) {
      // 一级分类：补成 @goal: 不收空格，接着列这个分类下的条目
      replace(el, row.text);
      state.mode = 'item';
      state.kind = row.kind;
      update(el);
      return;
    }
    insert(el, row.text);
  }

  function move(d) {
    if (!state.rows.length) return;
    state.idx = (state.idx + d + state.rows.length) % state.rows.length;
    paint();
  }

  function watched(el) {
    if (!state.selector || !el || !el.matches) return false;
    try { return el.matches(state.selector); } catch (e) { return false; }
  }

  function onKey(e) {
    if (!watched(e.target)) return;
    if (!state.menu || !state.menu.classList.contains('on')) return;
    if (state.el !== e.target) return;
    if (e.key === 'ArrowDown') { e.preventDefault(); move(1); return; }
    if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); return; }
    if (e.key === 'Enter' || e.key === 'Tab') {
      if (!state.rows.length) return;
      e.preventDefault();
      pick(state.idx);
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      // 同一个 token 上按过 Esc 就别再弹，直到他换个位置重新打 @
      state.muted = { el: e.target, start: state.start };
      close();
    }
  }

  function onInput(e) {
    if (!watched(e.target)) return;
    update(e.target);
  }

  function onBlur(e) {
    if (!watched(e.target)) return;
    // 点菜单是 mousedown，已 preventDefault；这里只是兜底收起
    setTimeout(function () {
      if (!state.menu || !state.menu.matches(':hover')) close();
    }, 120);
  }

  function watch(selector) {
    if (!selector) return;
    style();
    var list = state.selector ? state.selector.split(',').map(function (s) { return s.trim(); }) : [];
    selector.split(',').forEach(function (s) {
      s = s.trim();
      if (s && list.indexOf(s) < 0) list.push(s);
    });
    state.selector = list.join(',');
    if (watch.bound) return;
    watch.bound = true;
    document.addEventListener('keydown', onKey, true);
    document.addEventListener('input', onInput, true);
    document.addEventListener('keyup', function (e) {
      if (!watched(e.target)) return;
      if (['ArrowDown', 'ArrowUp', 'Enter', 'Tab', 'Escape'].indexOf(e.key) >= 0) return;
      update(e.target);
    }, true);
    document.addEventListener('click', function (e) {
      if (!watched(e.target)) return;
      update(e.target);
    }, true);
    document.addEventListener('focusout', onBlur, true);
    window.addEventListener('scroll', function () {
      if (state.el && state.menu && state.menu.classList.contains('on')) place(state.el);
    }, true);
  }

  window.PromptInput = { watch: watch, close: close };
})();
