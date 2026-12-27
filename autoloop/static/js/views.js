/* 看板：一张视图定义 + 每次打开现取数。
 *
 * 为什么不用图表库：这里只需要 柱 / 折线 / 环形 / 单值 四种，一个库几百 KB 还得走网络。
 * 自己用 SVG 画，样式和尺寸完全可控，同一张看板任何时候长得一样。
 *
 * 服务端只给数据（points / total / note），这里只管画。
 */
(function (window, document) {
  'use strict';

  var NS = 'http://www.w3.org/2000/svg';
  var PALETTE = ['#3b6ea5', '#c2703c', '#4f8f6f', '#8a5fa8', '#b04b57',
                 '#5a8fa8', '#8f7a4f', '#6b6b6b'];

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function svgEl(tag, attrs) {
    var n = document.createElementNS(NS, tag);
    for (var k in attrs) {
      if (Object.prototype.hasOwnProperty.call(attrs, k)) n.setAttribute(k, attrs[k]);
    }
    return n;
  }

  function api(url, opt) {
    return fetch(url, opt || {}).then(function (r) {
      return r.json().then(function (body) {
        if (!r.ok) {
          var err = new Error((body && body.message) || ('HTTP ' + r.status));
          err.hint = (body && body.hint) || '';
          throw err;
        }
        return body;
      });
    });
  }

  /* ---------- 四种图 ---------- */

  function drawBars(points, unit) {
    var W = 520, H = 180, padL = 34, padB = 26, padT = 12, padR = 8;
    var svg = svgEl('svg', {viewBox: '0 0 ' + W + ' ' + H, width: '100%', height: '100%'});
    var vals = points.map(function (p) { return typeof p.value === 'number' ? p.value : 0; });
    var max = Math.max.apply(null, vals.concat([1]));
    var plotW = W - padL - padR, plotH = H - padT - padB;
    var step = points.length ? plotW / points.length : plotW;
    var bw = Math.max(4, Math.min(38, step * 0.62));

    // 基线 + 顶部刻度
    svg.appendChild(svgEl('line', {x1: padL, y1: padT + plotH, x2: W - padR, y2: padT + plotH,
                                   stroke: '#dcdfe4', 'stroke-width': 1}));
    var top = svgEl('text', {x: 2, y: padT + 8, fill: '#9aa0a6', 'font-size': 10});
    top.textContent = String(max);
    svg.appendChild(top);

    points.forEach(function (p, i) {
      var v = typeof p.value === 'number' ? p.value : 0;
      var h = max ? (v / max) * plotH : 0;
      var x = padL + step * i + (step - bw) / 2;
      var y = padT + plotH - h;
      var bar = svgEl('rect', {x: x, y: y, width: bw, height: Math.max(h, v ? 2 : 0),
                               rx: 2, fill: PALETTE[i % PALETTE.length]});
      var t = svgEl('title', {});
      t.textContent = p.key + '：' + v + (unit || '') + '（' + p.rows + ' 条）';
      bar.appendChild(t);
      svg.appendChild(bar);
      if (points.length <= 14) {
        var lbl = svgEl('text', {x: x + bw / 2, y: H - 8, fill: '#8b8f95', 'font-size': 10,
                                 'text-anchor': 'middle'});
        lbl.textContent = p.key;
        svg.appendChild(lbl);
      }
      if (v) {
        var num = svgEl('text', {x: x + bw / 2, y: y - 4, fill: '#5f6368', 'font-size': 10,
                                 'text-anchor': 'middle'});
        num.textContent = String(v);
        svg.appendChild(num);
      }
    });
    return svg;
  }

  function drawLine(points, unit) {
    var W = 520, H = 180, padL = 34, padB = 26, padT = 12, padR = 8;
    var svg = svgEl('svg', {viewBox: '0 0 ' + W + ' ' + H, width: '100%', height: '100%'});
    var vals = points.map(function (p) { return typeof p.value === 'number' ? p.value : 0; });
    var max = Math.max.apply(null, vals.concat([1]));
    var plotW = W - padL - padR, plotH = H - padT - padB;
    var step = points.length > 1 ? plotW / (points.length - 1) : 0;

    svg.appendChild(svgEl('line', {x1: padL, y1: padT + plotH, x2: W - padR, y2: padT + plotH,
                                   stroke: '#dcdfe4', 'stroke-width': 1}));
    var top = svgEl('text', {x: 2, y: padT + 8, fill: '#9aa0a6', 'font-size': 10});
    top.textContent = String(max);
    svg.appendChild(top);

    var d = points.map(function (p, i) {
      var v = typeof p.value === 'number' ? p.value : 0;
      var x = padL + step * i;
      var y = padT + plotH - (max ? (v / max) * plotH : 0);
      return (i ? 'L' : 'M') + x.toFixed(1) + ' ' + y.toFixed(1);
    }).join(' ');
    if (d) {
      svg.appendChild(svgEl('path', {d: d, fill: 'none', stroke: PALETTE[0], 'stroke-width': 2,
                                     'stroke-linejoin': 'round'}));
    }
    points.forEach(function (p, i) {
      var v = typeof p.value === 'number' ? p.value : 0;
      var x = padL + step * i;
      var y = padT + plotH - (max ? (v / max) * plotH : 0);
      var dot = svgEl('circle', {cx: x, cy: y, r: 3, fill: '#fff', stroke: PALETTE[0],
                                 'stroke-width': 2});
      var t = svgEl('title', {});
      t.textContent = p.key + '：' + v + (unit || '') + '（' + p.rows + ' 条）';
      dot.appendChild(t);
      svg.appendChild(dot);
      if (points.length <= 10) {
        var lbl = svgEl('text', {x: x, y: H - 8, fill: '#8b8f95', 'font-size': 10,
                                 'text-anchor': 'middle'});
        lbl.textContent = p.key;
        svg.appendChild(lbl);
      }
    });
    return svg;
  }

  function drawPie(points, unit) {
    var box = el('div', 'ayv-pie-wrap');
    var W = 180, H = 180, cx = W / 2, cy = H / 2, R = 74, r = 44;
    var svg = svgEl('svg', {viewBox: '0 0 ' + W + ' ' + H, width: '180', height: '180'});
    var total = points.reduce(function (s, p) {
      return s + (typeof p.value === 'number' ? p.value : 0);
    }, 0);
    var acc = -Math.PI / 2;
    if (!total) {
      svg.appendChild(svgEl('circle', {cx: cx, cy: cy, r: R, fill: 'none',
                                       stroke: '#e3e6ea', 'stroke-width': R - r}));
    }
    points.forEach(function (p, i) {
      var v = typeof p.value === 'number' ? p.value : 0;
      if (!v || !total) return;
      var ang = (v / total) * Math.PI * 2;
      var a0 = acc, a1 = acc + ang;
      acc = a1;
      var large = ang > Math.PI ? 1 : 0;
      var x0 = cx + R * Math.cos(a0), y0 = cy + R * Math.sin(a0);
      var x1 = cx + R * Math.cos(a1), y1 = cy + R * Math.sin(a1);
      var xi1 = cx + r * Math.cos(a1), yi1 = cy + r * Math.sin(a1);
      var xi0 = cx + r * Math.cos(a0), yi0 = cy + r * Math.sin(a0);
      var d = 'M' + x0.toFixed(1) + ' ' + y0.toFixed(1) +
              ' A' + R + ' ' + R + ' 0 ' + large + ' 1 ' + x1.toFixed(1) + ' ' + y1.toFixed(1) +
              ' L' + xi1.toFixed(1) + ' ' + yi1.toFixed(1) +
              ' A' + r + ' ' + r + ' 0 ' + large + ' 0 ' + xi0.toFixed(1) + ' ' + yi0.toFixed(1) +
              ' Z';
      var path = svgEl('path', {d: d, fill: PALETTE[i % PALETTE.length]});
      var t = svgEl('title', {});
      t.textContent = p.key + '：' + v + (unit || '') +
                      '（' + Math.round(v / total * 100) + '%）';
      path.appendChild(t);
      svg.appendChild(path);
    });
    box.appendChild(svg);

    var legend = el('div', 'ayv-legend');
    points.forEach(function (p, i) {
      var row = el('div', 'ayv-lg');
      var dot = el('i', 'ayv-dot');
      dot.style.background = PALETTE[i % PALETTE.length];
      row.appendChild(dot);
      row.appendChild(el('span', 'ayv-lg-k', p.key));
      row.appendChild(el('span', 'ayv-lg-v',
        String(p.value == null ? '—' : p.value) + (unit || '')));
      legend.appendChild(row);
    });
    box.appendChild(legend);
    return box;
  }

  function drawKpi(payload) {
    var box = el('div', 'ayv-kpi');
    var v = payload.total;
    var big = el('div', 'ayv-kpi-v',
      v == null ? '—' : (String(v) + (payload.unit || '')));
    box.appendChild(big);
    var view = payload.view || {};
    var sub = el('div', 'ayv-kpi-s');
    var bits = [];
    if (view.agg === 'ratio') bits.push('命中：' + (view.field || '') + ' = ' + (view.truthy || ''));
    else if (view.agg === 'sum' || view.agg === 'avg') bits.push((view.agg === 'sum' ? '合计 ' : '均值 ') + (view.field || ''));
    else bits.push('共 ' + payload.points.reduce(function (s, p) { return s + (p.rows || 0); }, 0) + ' 条');
    sub.textContent = bits.join(' · ');
    box.appendChild(sub);
    return box;
  }

  /* ---------- 卡片 ---------- */

  function renderCard(view, grid) {
    var card = el('div', 'ayv-card');
    var head = el('div', 'ayv-hd');
    head.appendChild(el('div', 'ayv-t', view.name));
    var acts = el('div', 'ayv-acts');
    var refresh = el('button', 'ayv-btn', '刷新');
    refresh.type = 'button';
    var del = el('button', 'ayv-btn ayv-btn-x', '×');
    del.type = 'button';
    del.title = '删掉这张看板';
    acts.appendChild(refresh);
    acts.appendChild(del);
    head.appendChild(acts);
    card.appendChild(head);

    var body = el('div', 'ayv-body');
    card.appendChild(body);
    var foot = el('div', 'ayv-ft');
    card.appendChild(foot);

    function paint(opts) {
      var quiet = !!(opts && opts.quiet);
      if (!quiet) {
        body.innerHTML = '';
        body.appendChild(el('div', 'ayv-loading', '取数中…'));
      }
      api('/factory/api/views/' + encodeURIComponent(view.id) + '/data').then(function (payload) {
        body.innerHTML = '';
        var chart = payload.chart || view.chart;
        if (chart === 'kpi') body.appendChild(drawKpi(payload));
        else if (chart === 'pie') body.appendChild(drawPie(payload.points, payload.unit));
        else if (chart === 'line') body.appendChild(drawLine(payload.points, payload.unit));
        else body.appendChild(drawBars(payload.points, payload.unit));
        var bits = ['数据源：' + (payload.source_label || view.matter || '')];
        if (view.agg) bits.push(view.agg + (view.field ? '(' + view.field + ')' : ''));
        // 分组时 note 已经说过「按「类型」分组」，这里再说一遍就成了「按 类型 · 按「类型」分组」
        if (!view.group_by && view.period) bits.push(view.period === 'day' ? '按天' : view.period === 'week' ? '按周' : '按月');
        if (payload.note && payload.note.length) bits = bits.concat(payload.note);
        bits.push((payload.as_of || '').replace('T', ' ') + ' 现取');
        foot.textContent = bits.join(' · ');
      }).catch(function (err) {
        // 自动刷新失败：留上一张图，只在脚注说明，别把用户正在看的东西换成错误页。
        if (quiet && body.querySelector('svg')) {
          foot.textContent = '刷新失败：' + (err.message || '') + ' · 上面是上一次的数据';
          return;
        }
        body.innerHTML = '';
        var bad = el('div', 'ayv-err');
        bad.appendChild(el('div', 'ayv-err-m', err.message || '取数失败'));
        if (err.hint) bad.appendChild(el('div', 'ayv-err-h', err.hint));
        body.appendChild(bad);
        foot.textContent = '';
      });
    }

    refresh.addEventListener('click', function (e) {
      e.stopPropagation();
      paint();
    });
    del.addEventListener('click', function (e) {
      e.stopPropagation();
      if (!window.confirm('删掉看板「' + view.name + '」？只删这张图，台账数据不动。')) return;
      api('/factory/api/views/' + encodeURIComponent(view.id), {method: 'DELETE'})
        .then(function () { card.parentNode && card.parentNode.removeChild(card); })
        .catch(function (err) { window.alert(err.message || '删除失败'); });
    });

    grid.appendChild(card);
    paint();
    return function () { paint({quiet: true}); };
  }

  /* ---------- 新建 ---------- */

  function openNew(project, onSaved) {
    api('/factory/api/views/sources').then(function (body) {
      var names = (body && body.matters) || [];
      var groups = (body && body.connectors) || [];

      var back = el('div', 'ayv-modal-back');
      var box = el('div', 'ayv-modal');
      box.appendChild(el('div', 'ayv-modal-h', '钉一张看板'));

      var f = el('div', 'ayv-form');
      function row(label, node) {
        var r = el('label', 'ayv-row');
        r.appendChild(el('span', 'ayv-lb', label));
        r.appendChild(node);
        f.appendChild(r);
        return node;
      }

      var nameIn = row('名字', el('input', 'ayv-in'));
      nameIn.placeholder = '比如「提交节奏」';

      /* 数据源：台账里的某张表，或者连接器里的某张表。
         两边的「表」不是一个东西，所以选完源才决定下面填什么。 */
      var srcSel = row('数据源', el('select', 'ayv-in'));
      [['matter', '事项台账'], ['connector', '连接器里的表']].forEach(function (p) {
        var o = el('option', null, p[1]);
        o.value = p[0];
        srcSel.appendChild(o);
      });

      var matSel = row('读哪张表', el('select', 'ayv-in'));
      names.forEach(function (n) {
        var o = el('option', null, n);
        o.value = n;
        matSel.appendChild(o);
      });
      var matRow = matSel.parentNode;

      var connSel = el('select', 'ayv-in');
      groups.forEach(function (g) {
        var o = el('option', null, g.name + '（' + g.id + '）');
        o.value = g.id;
        connSel.appendChild(o);
      });
      var connRow = row('哪个连接器', connSel);

      var tblSel = row('哪张表', el('select', 'ayv-in'));
      var tblRow = tblSel.parentNode;
      var tblKind = {value: ''};

      function loadTables() {
        var g = groups.filter(function (x) { return x.id === connSel.value; })[0];
        var kind = (g && g.kinds && g.kinds[0] && g.kinds[0].id) || '';
        tblKind.value = kind;
        tblSel.innerHTML = '';
        api('/factory/api/views/tables?connector=' + encodeURIComponent(connSel.value)
            + '&kind=' + encodeURIComponent(kind)).then(function (r) {
          var list = (r && r.tables) || [];
          if (!list.length) {
            var o = el('option', null, '（这个连接器下没读到表）');
            o.value = '';
            tblSel.appendChild(o);
            return;
          }
          list.forEach(function (t) {
            var o = el('option', null, t.label || t.value);
            o.value = t.value;
            tblSel.appendChild(o);
          });
        }).catch(function (e) {
          errLine.textContent = '读表失败：' + (e.message || '');
        });
      }

      function syncSource() {
        var isConn = srcSel.value === 'connector';
        matRow.style.display = isConn ? 'none' : '';
        connRow.style.display = isConn ? '' : 'none';
        tblRow.style.display = isConn ? '' : 'none';
        if (isConn) loadTables();
      }
      srcSel.addEventListener('change', syncSource);
      connSel.addEventListener('change', loadTables);

      var chartSel = row('画成', el('select', 'ayv-in'));
      [['bar', '柱状（对比）'], ['line', '折线（趋势）'],
       ['pie', '环形（构成）'], ['kpi', '单值（一个数）']].forEach(function (p) {
        var o = el('option', null, p[1]);
        o.value = p[0];
        chartSel.appendChild(o);
      });

      var aggSel = row('算什么', el('select', 'ayv-in'));
      [['count', '条数'], ['sum', '求和'], ['avg', '平均'], ['ratio', '占比']].forEach(function (p) {
        var o = el('option', null, p[1]);
        o.value = p[0];
        aggSel.appendChild(o);
      });

      var periodSel = row('按什么排', el('select', 'ayv-in'));
      [['month', '按月'], ['week', '按周'], ['day', '按天']].forEach(function (p) {
        var o = el('option', null, p[1]);
        o.value = p[0];
        periodSel.appendChild(o);
      });

      var fieldIn = row('哪一列（求和/占比用）', el('input', 'ayv-in'));
      var truthyIn = row('什么算命中（占比用）', el('input', 'ayv-in'));
      var groupIn = row('按哪列分组（构成用，可空）', el('input', 'ayv-in'));

      var errLine = el('div', 'ayv-err-m');
      f.appendChild(errLine);
      syncSource();

      var acts = el('div', 'ayv-acts2');
      var cancel = el('button', 'ayv-btn', '取消');
      cancel.type = 'button';
      var ok = el('button', 'ayv-btn ayv-btn-p', '钉上');
      ok.type = 'button';
      acts.appendChild(cancel);
      acts.appendChild(ok);
      f.appendChild(acts);
      box.appendChild(f);

      function close() { back.parentNode && back.parentNode.removeChild(back); }
      cancel.addEventListener('click', close);
      back.addEventListener('click', function (e) { if (e.target === back) close(); });
      ok.addEventListener('click', function () {
        var payload = {
          name: nameIn.value.trim(),
          chart: chartSel.value,
          agg: aggSel.value,
          period: periodSel.value,
          field: fieldIn.value.trim(),
          truthy: truthyIn.value.trim(),
          group_by: groupIn.value.trim(),
          project: project || ''
        };
        if (srcSel.value === 'connector') {
          payload.source = 'connector';
          payload.connector = connSel.value;
          payload.kind = tblKind.value || '';
          payload.table = tblSel.value || '';
        } else {
          payload.source = 'matter';
          payload.matter = matSel.value;
        }
        api('/factory/api/views', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        }).then(function (body) {
          close();
          onSaved && onSaved(body.view);
        }).catch(function (err) {
          errLine.textContent = err.message + (err.hint ? ' —— ' + err.hint : '');
        });
      });

      back.appendChild(box);
      document.body.appendChild(back);
      nameIn.focus();
    }).catch(function (err) {
      window.alert('读数据源失败：' + (err.message || ''));
    });
  }

  /* ---------- 挂载 ---------- */

  function injectStyle() {
    if (document.getElementById('ayv-style')) return;
    var css = [
      '.ayv-wrap{display:block}',
      '.ayv-bar{display:flex;align-items:center;gap:8px;margin:2px 0 10px}',
      '.ayv-bar .ayv-h{font-size:13px;font-weight:600;color:#3c4043}',
      '.ayv-bar .ayv-sub{font-size:11.5px;color:#9aa0a6}',
      '.ayv-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}',
      '.ayv-card{border:1px solid #e3e6ea;background:#fff;display:flex;flex-direction:column;min-height:150px}',
      '.ayv-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;'
        + 'padding:8px 10px;border-bottom:1px solid #eef0f3}',
      '.ayv-t{font-size:12.5px;font-weight:600;color:#3c4043;overflow:hidden;'
        + 'text-overflow:ellipsis;white-space:nowrap}',
      '.ayv-acts{display:flex;gap:4px;flex:none}',
      '.ayv-btn{border:1px solid #e3e6ea;background:#fff;color:#5f6368;font:inherit;'
        + 'font-size:11.5px;padding:2px 8px;cursor:pointer;line-height:1.6}',
      '.ayv-btn:hover{background:#f5f6f7;color:#202124}',
      '.ayv-btn-x{padding:2px 6px;color:#b0b4ba}',
      '.ayv-btn-x:hover{color:#b04b57;border-color:#e8c4c8}',
      '.ayv-btn-p{background:#3b6ea5;border-color:#3b6ea5;color:#fff}',
      '.ayv-btn-p:hover{background:#325f8e;color:#fff}',
      '.ayv-body{padding:8px 10px;flex:1;min-height:120px;display:flex;align-items:center;'
        + 'justify-content:center}',
      '.ayv-body svg{display:block}',
      '.ayv-ft{padding:0 10px 8px;font-size:11px;color:#9aa0a6;line-height:1.5}',
      '.ayv-loading,.ayv-empty{font-size:12px;color:#9aa0a6}',
      '.ayv-err{padding:8px 0}',
      '.ayv-err-m{font-size:12px;color:#b04b57;line-height:1.6}',
      '.ayv-err-h{font-size:11.5px;color:#9aa0a6;margin-top:4px;line-height:1.6}',
      '.ayv-pie-wrap{display:flex;align-items:center;gap:12px}',
      '.ayv-legend{display:flex;flex-direction:column;gap:4px;min-width:90px}',
      '.ayv-lg{display:flex;align-items:center;gap:6px;font-size:11.5px;color:#5f6368}',
      '.ayv-dot{width:8px;height:8px;display:inline-block;flex:none}',
      '.ayv-lg-k{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}',
      '.ayv-lg-v{color:#3c4043;font-variant-numeric:tabular-nums}',
      '.ayv-kpi{text-align:center;padding:6px 0}',
      '.ayv-kpi-v{font-size:34px;font-weight:600;color:#3c4043;line-height:1.2}',
      '.ayv-kpi-s{font-size:11.5px;color:#9aa0a6;margin-top:4px}',
      '.ayv-modal-back{position:fixed;inset:0;background:rgba(32,33,36,.35);z-index:900;'
        + 'display:flex;align-items:center;justify-content:center}',
      '.ayv-modal{background:#fff;width:min(420px,92vw);max-height:86vh;overflow:auto;'
        + 'border:1px solid #e3e6ea}',
      '.ayv-modal-h{padding:12px 14px;border-bottom:1px solid #eef0f3;font-size:13px;'
        + 'font-weight:600;color:#3c4043}',
      '.ayv-form{padding:12px 14px 14px;display:flex;flex-direction:column;gap:9px}',
      '.ayv-row{display:flex;align-items:center;gap:8px;font-size:12px;color:#5f6368}',
      '.ayv-lb{flex:none;width:126px;color:#80868b}',
      '.ayv-in{flex:1;border:1px solid #e3e6ea;background:#fff;color:#202124;font:inherit;'
        + 'font-size:12px;padding:5px 7px;min-width:0}',
      '.ayv-in:focus{outline:none;border-color:#3b6ea5}',
      '.ayv-acts2{display:flex;justify-content:flex-end;gap:8px;margin-top:4px}'
    ].join('');
    var st = document.createElement('style');
    st.id = 'ayv-style';
    st.textContent = css;
    document.head.appendChild(st);
  }

  /**
   * 把看板挂到一个容器里。project 给了就只要钉在这个项目上的。
   * opt.editable === false 时不给建/删入口（分享页用）。
   */
  function mount(node, opt) {
    if (!node) return;
    opt = opt || {};
    injectStyle();
    var project = opt.project || '';
    var editable = opt.editable !== false;

    var wrap = el('div', 'ayv-wrap');
    var bar = el('div', 'ayv-bar');
    bar.appendChild(el('span', 'ayv-h', '看板'));
    var sub = el('span', 'ayv-sub', '每次打开现取数');
    bar.appendChild(sub);
    if (editable) {
      var add = el('button', 'ayv-btn', '+ 钉一张');
      add.type = 'button';
      add.style.marginLeft = 'auto';
      add.addEventListener('click', function () {
        openNew(project, function () { render(); });
      });
      bar.appendChild(add);
    }
    wrap.appendChild(bar);
    var grid = el('div', 'ayv-grid');
    wrap.appendChild(grid);
    node.innerHTML = '';
    node.appendChild(wrap);

    var paints = [];

    function render() {
      grid.innerHTML = '';
      paints = [];
      api('/factory/api/views' + (project ? '?project=' + encodeURIComponent(project) : ''))
        .then(function (body) {
          var items = (body && body.views) || [];
          sub.textContent = items.length ? (items.length + ' 张 · 每次打开现取数') : '还没有看板';
          if (!items.length) {
            var empty = el('div', 'ayv-empty',
              editable ? '还没有看板。点「+ 钉一张」，选一张台账和一种图，钉上就是活的。'
                       : '这个项目还没有看板。');
            grid.appendChild(empty);
            return;
          }
          items.forEach(function (v) { paints.push(renderCard(v, grid)); });
        })
        .catch(function (err) {
          grid.innerHTML = '';
          var bad = el('div', 'ayv-err');
          bad.appendChild(el('div', 'ayv-err-m', '读看板失败：' + (err.message || '')));
          if (err.hint) bad.appendChild(el('div', 'ayv-err-h', err.hint));
          grid.appendChild(bad);
        });
    }

    render();

    // 自动刷新：一分钟静默重取一次。页面在后台、正在填新建表单时都不刷，免得抢焦点。
    if (node.__ayvTimer) clearInterval(node.__ayvTimer);
    node.__ayvTimer = setInterval(function () {
      // 页面切走之后容器已经从文档里摘掉了：停掉自己，别再对着空气取数。
      if (!document.body.contains(node)) { clearInterval(node.__ayvTimer); return; }
      if (document.hidden) return;
      if (document.querySelector('.ayv-modal-back')) return;
      paints.forEach(function (refresh) {
        try { refresh(); } catch (e) { /* 一张图画挂了不影响别的 */ }
      });
    }, 60000);

    return {reload: render};
  }

  window.AyViews = {mount: mount};
})(window, document);
