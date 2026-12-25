// 概览、规则、执行记录与任务配置：从原 index.html 拆分，保持原始执行顺序
// ---------------- 概览仪表盘 ----------------
function dashTrendSvg(daily){
  // 全是 0 的时候不画 180px 的空坐标轴，压成一行提示 + 下一步
  if(!daily.some(function(d){ return Number(d.total) > 0; }))
    return '<div class="dash-empty-inline">这段时间还没有执行。<a href="javascript:openForm()">新建自动化任务</a></div>';
  const W = 720, H = 180, PL = 30, PB = 26, PT = 16;
  const n = daily.length || 1;
  const GAP = n > 14 ? 2 : 12;
  const slot = (W - PL - 8 - GAP * (n - 1)) / n;
  const bw = Math.max(6, Math.min(46, slot * 0.58));   // 柱子别太肥，按槽位居中
  const max = Math.max(1, Math.max.apply(null, daily.map(d=>d.total||0)));
  const unit = (H - PB - PT) / max;
  let bars = '', labels = '';
  daily.forEach(function(d, i){
    const x = PL + i * (slot + GAP) + (slot - bw) / 2;
    let y = H - PB;
    let seg = '';
    // 和状态分布用同一套语义色，别再混进旧调色板
    [[d.done, '#2EA121'], [d.failed, '#F54A45'],
     [d.cancelled, '#C9CDD4'], [d.waiting, '#D97706'], [d.other, '#3370FF']].forEach(function(pair){
      const v = pair[0] || 0;
      if(!v) return;
      const hh = v * unit;
      y -= hh;
      seg += '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + bw.toFixed(1)
        + '" height="' + hh.toFixed(1) + '" fill="' + pair[1] + '" rx="2"/>';
    });
    if(!d.total)
      seg = '<rect x="' + x.toFixed(1) + '" y="' + (H - PB - 2) + '" width="' + bw.toFixed(1)
        + '" height="2" fill="#EFF0F1"/>';
    else
      seg += '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (y - 6).toFixed(1)
        + '" text-anchor="middle" font-size="11" fill="#64748b">' + d.total + '</text>';
    bars += '<g><title>' + d.date + ' 共 ' + d.total + ' 次（完成 ' + d.done
      + ' / 失败 ' + (d.failed||0) + ' / 停止 ' + (d.cancelled||0)
      + ' / 等拍板 ' + (d.waiting||0) + '）</title>' + seg + '</g>';
    const showLabel = n <= 14 || i === 0 || i === n - 1 || (n - i - 1) % 5 === 0;
    if(showLabel){
      labels += '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (H - PB + 16)
        + '" text-anchor="middle" font-size="10" fill="#94a3b8">' + d.label + '</text>';
    }
  });
  return '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto" role="img">'
    + '<line x1="' + PL + '" y1="' + (H - PB) + '" x2="' + (W - 8) + '" y2="' + (H - PB)
    + '" stroke="#e2e8f0"/>' + bars + labels + '</svg>';
}

function dashStatusBars(c){
  const rows = [['done','完成','#2EA121'],['failed','失败','#F54A45'],
                ['cancelled','已停止','#C9CDD4'],['running','运行中','#3370FF'],
                ['queued','排队','#8F959E'],['waiting','等拍板','#D97706']];
  const total = rows.reduce(function(a, r){ return a + (c[r[0]] || 0); }, 0);
  if(!total) return '<div class="dash-empty-inline">本周期没有任务记录。</div>';
  return rows.map(function(r){
    const v = c[r[0]] || 0;
    return '<div class="barrow"><span class="nm">' + r[1] + '</span>'
      + '<span class="tr"><i style="width:' + (v / total * 100).toFixed(1)
      + '%;background:' + r[2] + '"></i></span>'
      + '<span class="vl">' + v + '</span></div>';
  }).join('');
}

function dashRulesTable(rules){
  if(!Array.isArray(rules) || !rules.length)
    return '<div class="muted" style="font-size:12px">还没有执行记录</div>';
  const rows = rules.slice(0, 8).map(function(r){
    const fin = (r.done || 0) + (r.failed || 0) + (r.cancelled || 0);
    const pct = Math.round((r.successRate || 0) * 100);
    const shown = fin ? pct + '%' : '—';
    return '<tr><td>' + esc(r.rule) + '</td>'
      + '<td class="mono">' + r.total + '</td>'
      + '<td><span style="font-size:12px">' + shown + '</span>'
      + '<div class="ratebar"><i style="width:' + (fin ? pct : 0) + '%"></i></div></td>'
      + '<td class="mono muted">' + esc(r.last ? r.last.slice(0, 16).replace('T', ' ') : '—')
      + '</td></tr>';
  }).join('');
  return '<table><thead><tr><th>规则</th><th>执行</th><th>成功率</th><th>最近一次</th>'
    + '</tr></thead><tbody>' + rows + '</tbody></table>';
}

function holderColor(name){
  if(!name || name === '未记录') return '#94a3b8';
  if(ANSWERER_COLOR_MAP[name]) return ANSWERER_COLOR_MAP[name];
  let h = 0;
  for(let i = 0; i < String(name).length; i++) h = (h * 31 + String(name).charCodeAt(i)) >>> 0;
  return ANSWERER_PALETTE[h % ANSWERER_PALETTE.length];
}

function dashAnswerers(d){
  const rows = d.byAnswerer || [];
  const total = rows.reduce(function(a, r){ return a + (r.count || 0); }, 0);
  if(!rows.length)
    return '<div class="dash-empty-inline">本周期还没有拍板记录，有待拍板的会出现在<a href="/?panel=cards">待拍板</a>。</div>';
  // 排行顺序直接决定颜色，4 个人不会撞成同色；拍板记录表沿用这张映射
  ANSWERER_COLOR_MAP = {};
  rows.forEach(function(r, i){
    if(r.name && r.name !== '未记录')
      ANSWERER_COLOR_MAP[r.name] = ANSWERER_PALETTE[i % ANSWERER_PALETTE.length];
  });
  let acc = 0;
  const C = 2 * Math.PI * 57;
  const segs = rows.map(function(r){
    const frac = (r.count || 0) / total;
    const len = frac * C;
    const dash = len.toFixed(2) + ' ' + (C - len).toFixed(2);
    const off = (-acc * C).toFixed(2);
    acc += frac;
    return '<circle cx="84" cy="84" r="57" fill="none" stroke="' + holderColor(r.name)
      + '" stroke-width="19" stroke-dasharray="' + dash + '" stroke-dashoffset="' + off
      + '" transform="rotate(-90 84 84)" style="cursor:pointer" data-name="' + esc(r.name)
      + '" onclick="openAnswererRecords(this.dataset.name)"><title>'
      + esc(r.name) + ' · ' + (r.count || 0) + ' 次</title></circle>';
  }).join('');
  const legend = rows.map(function(r){
    const pct = total ? Math.round((r.count || 0) / total * 100) : 0;
    return '<div class="ansrow" data-name="' + esc(r.name)
      + '" onclick="openAnswererRecords(this.dataset.name)">'
      + '<span class="ansdot" style="background:' + holderColor(r.name) + '"></span>'
      + '<span class="ansname">' + esc(r.name) + '</span>'
      + '<span class="anscount">' + (r.count || 0) + '</span>'
      + '<span class="anspct">' + pct + '%</span></div>';
  }).join('');
  return '<div class="ansdonut"><svg viewBox="0 0 168 168" role="img">'
    + '<circle cx="84" cy="84" r="57" fill="none" stroke="#f1f5f9" stroke-width="19"/>'
    + segs
    + '<text x="84" y="76" text-anchor="middle" font-size="22" font-weight="700" fill="#0f172a">'
    + total + '</text>'
    + '<text x="84" y="96" text-anchor="middle" font-size="11" fill="#94a3b8">次拍板</text></svg>'
    + '<div class="anslist">' + legend + '</div></div>';
}

async function openAnswererRecords(name){
  const mask = document.getElementById('answererMask');
  const box = document.getElementById('answererBox');
  document.getElementById('answererTitle').textContent = (name || '未记录') + ' · 拍板记录';
  document.getElementById('answererSub').textContent = '近 7 天 · 加载中…';
  box.innerHTML = '<div class="muted" style="font-size:12px;padding:12px 0">加载中…</div>';
  mask.classList.add('on');
  try{
    const d = await api('/api/answers?days=7&holder=' + encodeURIComponent(name || '未记录')
      + '&size=200');
    document.getElementById('answererSub').textContent =
      '近 7 天 · 共 ' + (d.total || 0) + ' 次拍板';
    if(!d.answers.length){
      box.innerHTML = '<div class="empty">这个人近 7 天没有拍板记录。</div>';
      return;
    }
    const rows = d.answers.map(function(r){
      return '<tr>'
        + '<td class="mono muted" style="white-space:nowrap">' + esc(r.answered_at_text || r.answered_at || '—') + '</td>'
        + '<td>' + esc(r.rule || '—') + '</td>'
        + '<td class="mono"><a href="javascript:viewJob(\'' + esc(r.job_id) + '\')" style="color:#2563eb">'
        + esc(r.job_id) + '</a></td>'
        + '<td class="ans-msg"><div>' + esc(r.title || '') + '</div>'
        + '<div class="muted">选了「<b>' + esc(r.answer || '') + '</b>」</div></td>'
        + '<td class="mono muted">' + esc(r.answered_ip || '—') + '</td></tr>';
    }).join('');
    box.innerHTML = '<div class="ans-table" style="overflow-x:auto"><table><thead><tr>'
      + '<th>时间</th><th>规则</th><th>执行编号</th><th>拍板内容</th><th>IP</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  }catch(e){
    box.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}

function closeAnswererRecords(){
  document.getElementById('answererMask').classList.remove('on');
}

let DASH_DAYS = 7;
const GOAL_STATUS_TEXT = {
  draft: '草稿', ready: '待执行', running: '执行中', executed: '待验收',
  verifying: '验收中', awaiting_user: '待你确认', reviewing: 'Agent 复核中',
  archived: '已归档', rejected: '已打回', met: '待你确认',
  not_met: '未通过', failed: '执行失败'
};

function setDashDays(days){
  DASH_DAYS = (days === 30) ? 30 : 7;
  document.querySelectorAll('#dashRange button').forEach(function(b){
    b.classList.toggle('on', Number(b.dataset.days) === DASH_DAYS);
  });
  loadDashboard();
}

function dashGoalProgress(rows){
  if(!rows || !rows.length)
    return '<div class="dash-empty-inline">还没有目标。<a href="/v3/">去建一个</a></div>';
  return rows.slice(0, 4).map(function(g){
    const pct = Math.max(0, Math.min(100, Number(g.progress) || 0));
    const state = GOAL_STATUS_TEXT[g.status] || g.status || '—';
    const checks = g.checkTotal
      ? ('验收项 ' + (g.passed || 0) + '/' + g.checkTotal)
      : '还没有验收数据';
    return '<div class="goalprog-row">'
      + '<div class="goalprog-head"><b>' + esc(g.title || g.id) + '</b><em>' + pct + '%</em></div>'
      + '<div class="goalprog-bar"><i style="width:' + pct + '%"></i></div>'
      + '<div class="goalprog-meta"><span>' + esc(state) + '</span><span>' + esc(checks)
      + (g.rejectCount ? ' · 退回 ' + g.rejectCount + ' 次' : '') + '</span></div>'
      + '</div>';
  }).join('');
}

function dashRejects(rows){
  if(!rows || !rows.length)
    return '<div class="empty" style="padding:18px 0">最近没有目标被退回。</div>';
  return rows.map(function(r){
    const at = r.at ? String(r.at).slice(0, 16).replace('T', ' ') : '—';
    return '<div class="reject-row">'
      + '<div class="reject-title">' + esc(r.title || r.goalId || '目标') + '</div>'
      + '<div class="reject-note">' + esc(r.note || '未填写退回原因') + '</div>'
      + '<div class="reject-meta"><span>第 ' + esc(r.run || '—') + ' 轮</span><span>' + esc(at) + '</span>'
      + '<span class="tagline">已退回</span></div>'
      + '</div>';
  }).join('');
}

async function loadDashboard(){
  try{
    const d = await api('/api/dashboard?days=' + DASH_DAYS);
    const sm = d.summary || {};
    const t = sm.today || {};
    const ans = d.answerStats || {};
    const gs = d.goalStats || {};
    const kpi = document.getElementById('dashKpi');
    // KPI 只放数值：拆开写的成功/失败、本周/累计都已在下方图表里，重复一遍就是碎字
    if(kpi) kpi.innerHTML =
      '<div class="kpi"><span>今日执行任务</span><b>' + (t.total || 0) + '</b></div>'
    + '<div class="kpi"><span>今日拍板</span><b>' + (ans.today || 0) + '</b></div>'
    + '<div class="kpi"><span>目标平均达成</span><b>' + (gs.avgProgress || 0) + '%</b></div>'
    + '<div class="kpi' + ((gs.rejectToday || 0) ? ' warn' : '') + '"><span>今日退回</span><b>'
        + (gs.rejectToday || 0) + '</b></div>';
    const trend = document.getElementById('dashTrend');
    if(trend) trend.innerHTML = dashTrendSvg(d.daily || []);
    const legend = document.getElementById('dashTrendLegend');
    if(legend) legend.style.display = (d.daily || []).some(function(x){ return Number(x.total) > 0; }) ? '' : 'none';
    const st = document.getElementById('dashStatus');
    if(st) st.innerHTML = dashStatusBars(d.statusCounts || {});
    const rt = document.getElementById('dashRules');
    if(rt) rt.innerHTML = dashRulesTable(d.byRule || []);
    const an = document.getElementById('dashAnswerers');
    if(an) an.innerHTML = dashAnswerers(d);
    const ansSub = document.getElementById('dashAnswererSub');
    if(ansSub) ansSub.textContent = '近 ' + DASH_DAYS + ' 天';
    const gp = document.getElementById('dashGoalProgress');
    if(gp) gp.innerHTML = dashGoalProgress(d.goals || []);
    const rj = document.getElementById('dashRejects');
    if(rj) rj.innerHTML = dashRejects(d.rejects || []);
  }catch(e){}
}

// /api/state 一次性带回「身份 + 计数 + 待拍板卡片」，所以这里只管把数据贴到界面；
// 拉取由调用方决定（loadState / loadCards 各拉一次，别再让两边各发一个请求）
function applyState(d){
  // 每次都按服务端角色对齐：只在「变了」时才设会把页面停在旧身份上
  // （先用访客链接打开、再在主口令下登录，body.guest 就永远摘不掉，
  //  规则表的操作列被 CSS 隐藏，看起来像按钮被删了）
  if(d.role){ setRole(d.role); }
  if((d.role || '') !== HOLDER_ROLE || (d.holder || '') !== HOLDER){
    HOLDER_ROLE = d.role || '';
    HOLDER = d.holder || '';
    setWho(d.role, d.holder);
  }
  const st = d.status || {}, js = (st && st.job_status) || {};
  const cards = d.open_cards || [];
  const navCardsEl = document.getElementById('navCards');
  if(navCardsEl){
    navCardsEl.textContent = cards.length;
    navCardsEl.style.display = cards.length ? '' : 'none';
  }
  const tabCardsEl = document.getElementById('tabCardsN');
  if(tabCardsEl){
    tabCardsEl.textContent = cards.length;
    tabCardsEl.style.display = cards.length ? '' : 'none';
  }
  const autoCardsEl = document.getElementById('autoCardsCount');
  if(autoCardsEl) autoCardsEl.textContent = cards.length;
  const kpi = document.getElementById('dashKpi');
  // 仪表盘还没加载完时先给个占位，避免首屏空一块
  if(kpi && !kpi.innerHTML)
    kpi.innerHTML = '<div class="kpi"><span>执行总数</span><b>'+st.jobs+'</b></div>';
}

async function loadState(){
  try{ applyState(await api('/api/state')); }catch(e){}
}

function shortDir(d){
  const s = String(d || '').trim();
  const parts = s.split(/[\\/]+/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : s;
}

function trigText(r){
  const w = r.when || {};
  const parts = [];
  if(w.cron) parts.push('<span class="tag">定时</span> <span class="mono">'+esc(w.cron)+'</span>');
  (w.sources || []).forEach(src=>{
    const label = (src === 'filewatch') ? '文件变化' : (src === 'http' ? '外部事件' : src);
    parts.push('<span class="tag gray">'+esc(label)+'</span>');
    if(src === 'filewatch'){
      const dirs = w.dirs || [];
      if(dirs.length){
        const shown = shortDir(dirs[0]) + (dirs.length > 1 ? ' 等 ' + dirs.length + ' 个' : '');
        parts.push('<span class="tag gray" title="' + esc(dirs.join('\n')) + '">目录 '
          + esc(shown) + '</span>');
      }else if(w.dirsConfigured){
        parts.push('<span class="tag gray" title="本机目录不对临时口令展示">目录 已配置</span>');
      }else{
        parts.push('<span class="tag orange" title="未设目录：这条文件规则不会触发任何文件事件，点编辑补上目录">'
          + '未设目录</span>');
      }
    }
    if(src === 'http'){
      const types = w.types || [], objs = w.objects || [];
      if(types.length)
        parts.push('<span class="tag gray" title="' + esc(types.join(', ')) + '">类型 '
          + esc(types[0]) + (types.length > 1 ? '…' : '') + '</span>');
      if(objs.length)
        parts.push('<span class="tag gray" title="' + esc(objs.join(', ')) + '">对象 '
          + esc(objs[0]) + (objs.length > 1 ? '…' : '') + '</span>');
      if(!types.length && !objs.length)
        parts.push('<span class="tag orange" title="类型和对象都没填：这条规则会接收所有外部事件，容易和别的规则重复">'
          + '接全部事件</span>');
    }
  });
  if(w.manual && !(w.cron || (w.sources || []).length))
    parts.push('<span class="tag gray">手动</span>');
  if((r.retry||0) > 0) parts.push('<span class="tag orange">重试 '
    + r.retry + '×' + (r.retryDelay||60) + 's</span>');
  if((r.failStreak||0) > 0 && r.enabled !== false)
    parts.push('<span class="tag red">连败 ' + r.failStreak + '</span>');
  return parts.join(' ') || '<span class="muted">-</span>';
}

let cronPrevTimer = null;
let cronDensityTimer = null;
let cronDensitySeq = 0;
function previewCron(){
  // cron 预览：输入停下 500ms 才请求，别每敲一个字符打一次接口
  const el = document.getElementById('f_cronPrev');
  if(!el) return;
  if(cronPrevTimer) clearTimeout(cronPrevTimer);
  const mode = currentMode();
  const expr = document.getElementById('f_cron').value.trim();
  if(mode !== 'cron'){ renderRuleSchedule(mode, null, null); el.textContent = ''; return; }
  if(!expr){ renderRuleSchedule('cron', null, null); el.textContent = ''; return; }
  renderRuleSchedule('cron', null, 'loading');
  el.textContent = '正在算下次执行时间…';
  el.style.color = '#94a3b8';
  cronPrevTimer = setTimeout(async ()=>{
    try{
      const d = await api('/api/cron/preview?count=5&expr='+encodeURIComponent(expr));
      if(d.empty){ el.textContent = '这个表达式永远不会命中（检查日/月/周组合）'; el.style.color = '#b42318'; renderRuleSchedule('cron', null, 'empty'); return; }
      el.textContent = '接下来 5 次：' + (d.times||[]).map(fmtNext).join(' · ');
      el.style.color = '';
      renderRuleSchedule('cron', d.times || [], null);
    }catch(e){ el.textContent = 'cron 写错了：'+e.message; el.style.color = '#b42318'; renderRuleSchedule('cron', null, e.message); }
  }, 500);
}

function fmtScheduleRow(iso){
  const m=String(iso||'').match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/);
  if(!m) return null;
  const dt=new Date(Date.UTC(+m[1],+m[2]-1,+m[3]));
  const wk=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'][dt.getUTCDay()];
  return {date:m[2]+'.'+m[3], week:wk, time:m[4]};
}

function renderRuleSchedule(mode, times, err){
  const box=document.getElementById('rsTitle'); if(!box) return;
  const modeEl=document.getElementById('rsMode'), exprEl=document.getElementById('rsExpr'), listEl=document.getElementById('rsList'), untilEl=document.getElementById('rsUntil');
  const labels={manual:'手动',file:'文件',http:'事件',cron:'定时'};
  if(modeEl) modeEl.textContent=labels[mode]||'MANUAL';
  if(mode==='manual'){
    box.textContent='只手动触发';
    if(exprEl) exprEl.textContent='不会自动跑；点「试跑」才执行一次';
    if(listEl) listEl.innerHTML='<div class="rs-empty">没有自动触发计划</div>';
    if(untilEl) untilEl.textContent='—';
    return;
  }
  if(mode==='file'){
    box.textContent='文件变化触发';
    if(exprEl) exprEl.textContent='目录内新增、修改、删除文件时执行';
    if(listEl) listEl.innerHTML='<div class="rs-empty">等待文件事件</div>';
    if(untilEl) untilEl.textContent='—';
    return;
  }
  if(mode==='http'){
    box.textContent='外部事件触发';
    if(exprEl) exprEl.textContent='POST 到事件入口时执行';
    if(listEl) listEl.innerHTML='<div class="rs-empty">等待外部事件</div>';
    if(untilEl) untilEl.textContent='—';
    return;
  }
  const cronRaw=document.getElementById('f_cron')?.value.trim()||'';
  if(err==='loading'){
    box.textContent='正在计算…'; if(exprEl) exprEl.textContent=cronRaw; if(listEl) listEl.innerHTML=''; if(untilEl) untilEl.textContent='—'; return;
  }
  if(err){
    box.textContent=err==='empty'?'不会命中':'表达式有误';
    if(exprEl) exprEl.textContent=cronRaw;
    if(listEl) listEl.innerHTML='<div class="rs-empty">改好 cron 后这里会列出接下来 5 次</div>';
    if(untilEl) untilEl.textContent='—'; return;
  }
  const rows=(times||[]).map(fmtScheduleRow).filter(Boolean);
  if(!rows.length){
    box.textContent='等待 cron'; if(exprEl) exprEl.textContent=cronRaw||'还没填 cron';
    if(listEl) listEl.innerHTML='<div class="rs-empty">填好 cron 后列出接下来 5 次</div>'; if(untilEl) untilEl.textContent='—'; return;
  }
  box.textContent='下一次 '+rows[0].date+' '+rows[0].time;
  if(exprEl) exprEl.textContent=cronRaw;
  if(listEl) listEl.innerHTML=rows.map(function(r,i){return '<div class="rs-row'+(i===0?' next':'')+'"><span>'+r.date+' '+r.week+'</span><b>'+r.time+'</b><i>'+(i===0?'NEXT':'')+'</i></div>';}).join('');
  const t0=times&&times[0]?new Date(times[0]).getTime():0;
  const mins=t0?Math.max(0,Math.round((t0-Date.now())/60000)):0;
  if(untilEl) untilEl.textContent = !t0 ? '—' : (mins<1?'now':(mins<60?mins+'m':Math.floor(mins/60)+'h '+String(mins%60).padStart(2,'0')+'m'));
}

function fmtNext(iso){
  if(!iso) return '';
  // 后端给的是「2026-11-09T09:00+08:00」，表格里只留「11-09 09:00」，整串放 title
  const m = String(iso).match(/^\d{4}-(\d{2}-\d{2})T(\d{2}:\d{2})/);
  return m ? (m[1]+' '+m[2]) : iso;
}

function ruleStateCell(r){
  if(!r.enabled) return '<span class="tag gray">已停用</span>';
  if(r.nextRun) return '<span class="mono" title="'+esc(r.nextRun)+'">'+esc(fmtNext(r.nextRun))+'</span>';
  if(r.when && r.when.cron) return '<span class="muted" title="cron 表达式可能写坏了">—</span>';
  return '<span class="muted">靠事件触发</span>';
}

let copySource = '';
function suggestCopyName(name){
  const names = new Set(Object.keys(ruleCache || {}));
  const base = name + '-副本';
  let out = base, i = 2;
  while(names.has(out)){ out = base + i; i++; }
  return out;
}
function copyRule(name){
  copySource = name;
  document.getElementById('copyTitle').textContent = '复制规则：' + name;
  const input = document.getElementById('c_name');
  input.value = suggestCopyName(name);
  document.getElementById('copyMask').classList.add('on');
  setTimeout(()=>{ input.focus(); input.select(); }, 0);
}
function closeCopy(){
  document.getElementById('copyMask').classList.remove('on');
  copySource = '';
}
async function confirmCopy(){
  const newName = document.getElementById('c_name').value.trim();
  if(!newName){ toast('请填写新任务名'); return; }
  const btn = document.getElementById('c_copyBtn');
  if(btn) btn.disabled = true;
  try{
    const d = await api('/api/rules/'+encodeURIComponent(copySource)+'/copy',
      {method:'POST', headers:{'Content-Type':'application/json'},
       body: JSON.stringify({name:newName})});
    closeCopy();
    toast(d.message || ('已复制为「'+(((d.rule||{}).name)||newName)+'」'));
    refreshAll();
  }catch(e){
    toast('复制失败：'+e.message);
  }finally{
    if(btn) btn.disabled = false;
  }
}

async function draftPrompt(){
  const ask = document.getElementById('f_assist').value.trim();
  if(!ask){ toast('先写一句「想让它做什么」，例如「每天扫日志里的 ERROR，有就汇总发我」'); return; }
  const btn = document.getElementById('f_assistBtn');
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '正在写…';
  try{
    const d = await api('/api/rules/draft',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        ask: ask,
        agent: document.getElementById('f_agent').value.trim(),
        agentType: document.getElementById('f_agentType').value,
        cwd: document.getElementById('f_cwd').value.trim(),
        name: document.getElementById('f_name').value.trim(),
        cron: document.getElementById('f_cron').value.trim()
      })});
    document.getElementById('f_prompt').value = d.prompt;
    toast('已生成提示词（'+(d.agent||'agent')+'），可以再改');
  }catch(e){ toast('生成失败：'+e.message); }
  finally{ btn.disabled = false; btn.textContent = old; }
}

async function toggleRule(name, enabled){
  try{
    const d = await api('/api/rules/'+encodeURIComponent(name)+'/enabled',
      {method:'POST', headers:{'Content-Type':'application/json'},
       body: JSON.stringify({enabled: enabled})});
    toast(d.message || '已保存');
    loadRules();
  }catch(e){ toast('改启用状态失败：'+e.message); }
}

function toggleAdv(force){
  // 单页版把「更多设置」收进 <details>，只认 open
  const box = document.getElementById('advBox');
  if(!box || !box.tagName) return;
  if(box.tagName === 'DETAILS'){
    if(typeof force === 'boolean') box.open = force;
    return;
  }
  const open = (typeof force === 'boolean') ? force : (box.style.display === 'none');
  box.style.display = open ? '' : 'none';
}

function currentMode(){
  const r = document.querySelector('input[name=f_mode]:checked');
  return r ? r.value : 'cron';
}

function setMode(mode){
  const box = document.querySelector('input[name=f_mode][value="'+mode+'"]');
  if(box) box.checked = true;
  applyMode();
}

function applyMode(){
  const mode = currentMode();
  const wrapCron = document.getElementById('wrapCron');
  const wrapFile = document.getElementById('wrapFile');
  const wrapHttp = document.getElementById('wrapHttp');
  const hint = document.getElementById('f_modeHint');
  const prompt = document.getElementById('f_prompt');
  if(wrapCron) wrapCron.style.display = (mode === 'cron' ? '' : 'none');
  if(wrapFile) wrapFile.style.display = (mode === 'file' ? '' : 'none');
  if(wrapHttp) wrapHttp.style.display = (mode === 'http' ? '' : 'none');
  document.getElementById('f_sources').value =
    (mode === 'file' ? 'filewatch' : (mode === 'http' ? 'http' : ''));
  const wrapManual = document.getElementById('wrapManual');
  if(wrapManual) wrapManual.style.display = (mode === 'cron' ? '' : 'none');
  if(mode === 'file'){
    hint.textContent = '目录里新增 / 修改 / 删除就跑';
    if(prompt) prompt.placeholder = '有新文件 {object}（{changed}），看看内容，有问题发卡片问我';
    ruleFilewatchStatus(ruleDirsFromForm());
  }else if(mode === 'http'){
    hint.textContent = '外部系统 POST 到这个地址就跑';
    if(prompt) prompt.placeholder = '收到事件 {object}（{type}），处理完把结论发我';
    const u = document.getElementById('f_httpUrl');
    if(u && !u.value) u.value = location.origin + '/v1/events';
    document.getElementById('f_httpStatus').textContent = '';
  }else if(mode === 'manual'){
    hint.textContent = '只在点「试跑」时执行';
    if(prompt) prompt.placeholder = '按需执行的事情写清楚要做什么';
  }else{
    hint.textContent = '按 cron 到点自动跑';
    if(prompt) prompt.placeholder = '检查今天的日志和告警，有问题发卡片问我';
  }
  previewCron();
}

function fwDirs(d){
  // 实际在扫的目录来自各条规则（scanDirs），老配置的全局目录只作兜底
  return (d && (d.scanDirs && d.scanDirs.length ? d.scanDirs : (d.dirs || []))) || [];
}

async function ruleFilewatchStatus(dirs){
  const box = document.getElementById('f_fwStatus');
  if(!box) return;
  if(!dirs || !dirs.length){ box.textContent = ''; return; }
  try{
    const d = await api('/api/filewatch');
    const running = !!d.running;
    box.innerHTML = (running
        ? '<span style="color:#0f766e">文件扫描运行中</span>'
        : '<span style="color:#b45309">文件扫描没在运行</span>')
      + ' · 本机共扫 ' + fwDirs(d).length + ' 个目录 · 每 ' + (d.effective||d.interval||5) + 's'
      + (d.error ? ' · ' + esc(d.error) : '');
  }catch(e){ box.textContent = ''; }
}

function ruleDirsFromForm(){
  const el = document.getElementById('f_ruleDirs');
  return el ? el.value.split('\n').map(x=>x.trim()).filter(Boolean) : [];
}

function testThisRule(){ testRuleFilewatch(ruleDirsFromForm()); }

function copyText(id){
  const el = document.getElementById(id);
  if(!el) return;
  const v = el.value || el.textContent || '';
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(v).then(()=>toast('已复制'),()=>toast('复制失败，手动选中复制'));
  }else{ el.removeAttribute('readonly'); el.select(); document.execCommand('copy');
    el.setAttribute('readonly','readonly'); toast('已复制'); }
}

async function loadFilewatchInterval(){
  try{
    const d = await api('/api/filewatch');
    const inp = document.getElementById('fwInterval');
    if(inp) inp.value = (d.interval || 5);
    const msg = document.getElementById('fwIntervalMsg');
    if(msg){
      msg.textContent = '当前实际每 ' + (d.effective || d.interval || 5) + ' 秒扫一次'
        + '（' + (d.running ? '运行中' : '未运行') + '，共 ' + fwDirs(d).length + ' 个目录）';
      msg.style.color = d.running ? '#0f766e' : '#b45309';
    }
  }catch(e){ /* 拿不到不影响其它参数 */ }
}
async function saveFilewatchInterval(){
  const el = document.getElementById('fwInterval');
  const msg = document.getElementById('fwIntervalMsg');
  const n = parseInt(el.value, 10);
  if(!n || n < 1 || n > 3600){ toast('扫描间隔要填 1 到 3600 之间的整数秒'); return; }
  try{
    const d = await api('/api/filewatch/interval', {method:'POST',
      headers:{'Content-Type':'application/json'}, body: JSON.stringify({interval:n})});
    if(msg){ msg.textContent = d.message + '（当前实际每 ' + (d.effective||n) + ' 秒）'; msg.style.color = '#0f766e'; }
    toast(d.message || '扫描间隔已保存');
  }catch(e){ toast('保存失败：'+e.message); }
}

async function loadIngress(){
  try{
    const d = await api('/api/ingress');
    const ips = document.getElementById('f_allowIps');
    if(ips) ips.value = (d.allowIps || []).join('\n');
    const rt = document.getElementById('f_ratePerMin');
    if(rt) rt.value = d.ratePerMin;
    updateCurlSample();
  }catch(e){}
}

async function saveIngress(){
  const msg = document.getElementById('f_ingressMsg');
  try{
    const d = await api('/api/ingress', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        allowIps: document.getElementById('f_allowIps').value,
        ratePerMin: document.getElementById('f_ratePerMin').value || 0})});
    msg.style.color = '#0f766e';
    msg.textContent = '已保存并生效（白名单 ' + (d.allowIps.length || '不限')
      + ' · 每分钟 ' + (d.ratePerMin || '不限') + '）';
    loadIngress();
    updateCurlSample();
  }catch(e){
    msg.style.color = '#b91c1c'; msg.textContent = '保存失败：' + e.message;
  }
}

function gotoTokens(){
  const mask = document.getElementById('formMask');
  if(mask) mask.style.display = 'none';
  switchPanel('tokens');
}

function gotoSettings(){
  const mask = document.getElementById('formMask');
  if(mask) mask.style.display = 'none';
  switchPanel('settings');
}

function gotoTokensFromSettings(){ switchPanel('tokens'); }

async function rotateSourceKey(){
  if(!confirm('重置后旧 sourceKey 立刻失效，已经接好的外部系统要换新 key。继续？')) return;
  try{
    const d = await api('/api/sourceKey', {method:'POST'});
    const box = document.getElementById('f_keyNew');
    box.style.display = ''; box.textContent = '新 sourceKey（只显示一次，先复制走）：' + d.sourceKey;
    loadIngress();
  }catch(e){ toast('重置失败：' + e.message); }
}

async function testHttpEvent(){
  const types = document.getElementById('f_httpTypes').value
    .split(',').map(x=>x.trim()).filter(Boolean);
  const type = types.length ? types[0].replace(/\*/g,'test') : 'ui.test';
  const box = document.getElementById('f_httpStatus');
  box.textContent = '正在发送…'; box.style.color = '#94a3b8';
  try{
    const r = await api('/v1/events', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({type: type, object: 'ui-test'})});
    box.style.color = r.jobs ? '#0f766e' : '#b45309';
    box.textContent = r.jobs
      ? '已触发 ' + r.jobs + ' 个任务（等几秒去执行记录看）'
      : '事件已收到，但没有规则接（检查上面的类型过滤）';
  }catch(e){
    box.style.color = '#b91c1c';
    box.textContent = '发送失败：' + e.message;
  }
}

async function testRuleFilewatch(dirs){
  if(!dirs || !dirs.length){ toast('先在上面填这条规则要盯的目录'); return; }
  try{
    const d = await api('/api/filewatch/test',{method:'POST',
      headers:{'Content-Type':'application/json'}, body: JSON.stringify({dirs: dirs})});
    toast('已往 ' + d.dir + ' 写入 ' + d.name + '，等几秒去「执行记录」看这条规则有没有跑');
  }catch(e){ toast('测试失败：'+e.message); }
}

let RULE_FILTER_TIMER = 0;
let RULE_ORDER = [];          // 整表顺序（服务端顺序：置顶在前），拖拽时按它合并
let RULES_DRAG_NAME = '';     // 正在拖的规则名，空 = 没在拖
function ruleFilterChanged(){
  clearTimeout(RULE_FILTER_TIMER);
  RULE_FILTER_TIMER = setTimeout(loadRules, 180);
}
function ruleMatchesFilter(r){
  if(!r || typeof r !== 'object') return false;
  const trig = (document.getElementById('ruleTrigFilter') || {}).value || '';
  const q = ((document.getElementById('ruleNameFilter') || {}).value || '').trim().toLowerCase();
  if(q && String(r.name || '').toLowerCase().indexOf(q) < 0) return false;
  if(!trig) return true;
  const w = (r.when && typeof r.when === 'object') ? r.when : {};
  if(trig === 'cron') return !!w.cron;
  if(trig === 'manual') return !!w.manual;
  return (Array.isArray(w.sources) ? w.sources : []).indexOf(trig) >= 0;
}
async function loadRules(){
  try{
    // 接口返回 null / {} / {rules:null} / 非数组时，规则列表按空表处理，不能整页崩掉
    const d = await api('/api/rules');
    const rules = Array.isArray(d && d.rules)
      ? d.rules.filter(r=>r && typeof r === 'object') : [];
    ruleCache = {};
    rules.forEach(r=>{ ruleCache[r.name] = r; });
    RULE_ORDER = rules.map(r=>r.name);
    const countEl = document.getElementById('ruleFilterCount');
    if(!rules.length){
      if(countEl) countEl.textContent = '';
      document.getElementById('rulesBox').innerHTML =
        '<div class="empty">还没有自动化任务，点右上角「+ 新建自动化任务」添加。</div>'; return;
    }
    const filtered = rules.filter(ruleMatchesFilter);
    if(countEl) countEl.textContent = filtered.length === rules.length
      ? '共 ' + rules.length + ' 条' : '显示 ' + filtered.length + ' / ' + rules.length + ' 条';
    if(!filtered.length){
      document.getElementById('rulesBox').innerHTML =
        '<div class="empty">没有匹配的规则，清空筛选看看。</div>'; return;
    }
    const rows = filtered.map(r=>{
      const manual = !!(r.when && r.when.manual);
      const prompt = r.prompt || '';
      const agentTxt = esc(r.agent||'默认')
        + (r.agentType ? ' <span class="chainnote">-a '+esc(r.agentType)+'</span>' : '');
      const trigPlain = trigText(r).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
      const off = !r.enabled;
      const avg = (r.ratingAvg === null || r.ratingAvg === undefined) ? null : Number(r.ratingAvg);
      const cnt = parseInt(r.ratingCount || 0, 10) || 0;
      const scoreTag = avg == null ? ''
        : ' <span class="tag gray" title="平均评分 '+avg.toFixed(1)+' / 5，共 '+cnt+' 次">'+avg.toFixed(1)+'</span>';
      const scope = r.visibility === 'public'
        ? '<span class="tag blue">公开</span>'
        : '<span class="tag gray">私有</span>';
      const sugN = parseInt(r.promptSuggestionCount || 0, 10) || 0;
      const missedN = parseInt(r.missedToday || 0, 10) || 0;
      const missedTip = missedN
        ? '今天已到点但没有执行：' + (r.missedTimes || []).map(fmtNext).join('、')
        : '';
      const adminOps = '<span class="admin-only opsrow">'
      + '<button class="btn sm" onclick="pinRule(\''+esc(r.name)+'\', '+(r.pinned?'false':'true')+')"'
          + ' title="'+(r.pinned?'取消置顶，回到普通分组':'置顶，排在最前面')+'">'+(r.pinned?'取消置顶':'置顶')+'</button>'
      + ' <button class="btn sm" onclick="editRule(\''+esc(r.name)+'\')">编辑</button>'
      + ' <details class="opsmenu"><summary class="btn sm">更多</summary><div class="opsmenu-pop">'
      + '<button type="button" onclick="tryRule(\''+esc(r.name)+'\')"'+(manual?'':' title="这条规则没开「允许手动触发」，点试跑会提示去勾上"')+'>试跑</button>'
      + '<button type="button" onclick="copyRule(\''+esc(r.name)+'\')">复制</button>'
      + '<button type="button" onclick="toggleRule(\''+esc(r.name)+'\', '
          + (off?'true':'false')+')">'+(off?'启用':'停用')+'</button>'
      + '<button type="button" class="danger" onclick="delRule(\''+esc(r.name)+'\')">删除</button>'
      + '</div></details>'
      + '</span>';
      const dragHandle = '<span class="dragh admin-only" title="按住拖动排序"'
          + ' onmousedown="rulesDragArm(event)" onmouseup="rulesDragDisarm(event)">⋮⋮</span>';
      const pinTag = r.pinned ? ' <span class="tag blue pin-tag" title="已置顶，排在列表最前面">置顶</span>' : '';
      return '<tr class="ruletr'+(r.pinned?' pinned':'')+'" data-rule="'+esc(r.name)+'" draggable="false"'
          + ' ondragstart="rulesDragStart(event)" ondragend="rulesDragEnd(event)"'
          + ' ondragover="rulesDragOver(event)" ondrop="rulesDrop(event)"'
          + (off?' style="opacity:.62"':'')+'>'
          + '<td class="rule-name" title="'+esc(r.name)+'">'+dragHandle
              + '<b class="link" onclick="viewRule(\''+esc(r.name)+'\')">'+esc(r.name)+'</b>'
              + pinTag
              + (off?' <span class="tag gray">已停用</span>':'')
              + (sugN ? ' <span class="tag warn">'+sugN+' 条建议</span>' : '')
              + (missedN ? ' <span class="tag red link" title="'+esc(missedTip)+'" onclick="makeupRule(\''
                  + esc(r.name)+'\')">今日错过 '+missedN+' 次 · 补跑</span>' : '')
              + scoreTag
              + '</td>'
          + '<td title="'+esc(trigPlain)+'">'+trigText(r)+'</td>'
          + '<td title="'+esc(r.nextRun||'')+'">'+ruleStateCell(r)+'</td>'
          + '<td title="'+esc(scope.replace(/<[^>]*>/g,''))+'">'+scope+'</td>'
          + '<td class="mono" title="'+esc((r.agent||'默认')+(r.agentType?' -a '+r.agentType:''))+'">'+agentTxt+'</td>'
          + '<td class="ops">'+adminOps+'</td></tr>';
    }).join('');
    // 表格要整块重绘了，之前挂在 body 上的「更多」菜单跟着失效，先收掉
    if(window.__closePopMenus) window.__closePopMenus();
    document.getElementById('rulesBox').innerHTML =
      '<div class="ruletable-scroll"><table class="ruletable">'
      + '<colgroup><col style="width:34%"><col style="width:20%"><col style="width:16%">'
      + '<col style="width:7%"><col style="width:9%">'
      + '<col class="admin-only" style="width:196px"></colgroup>'
      + '<thead><tr><th>名称</th><th>触发</th><th>下次执行</th><th>范围</th><th>Agent</th>'
      + '<th class="admin-only">操作</th></tr></thead><tbody>'+rows+'</tbody></table></div>';
  }catch(e){ document.getElementById('rulesBox').innerHTML =
    '<div class="empty">加载失败：'+esc(e.message)+'</div>'; }
}

async function loadRulesCache(){
  try{ const d = await api('/api/rules'); ruleCache = {};
    const rules = Array.isArray(d && d.rules)
      ? d.rules.filter(r=>r && typeof r === 'object') : [];
    rules.forEach(r=>{ ruleCache[r.name] = r; }); }catch(e){}
}

/* ---------- 规则列表：拖拽排序 + 置顶 ----------
 * 行默认 draggable=false（不然整行的文字都选不中），只在按住左侧「⋮⋮」
 * 时才把这一行变成可拖。落点决定置顶状态：拖进置顶组就置顶，拖回普通组就取消。
 * 顺序提交只包含「看得见」的规则，服务端按名字重排，看不见的原样留在末尾。
 */
function rulesDragArm(ev){
  const tr = ev.target.closest('tr');
  if(tr) tr.draggable = true;
}
function rulesDragDisarm(ev){
  const tr = ev.target.closest('tr');
  if(tr && !RULES_DRAG_NAME) tr.draggable = false;
}
function rulesDragStart(ev){
  const tr = ev.target.closest('tr');
  if(!tr){ ev.preventDefault(); return; }
  RULES_DRAG_NAME = tr.getAttribute('data-rule') || '';
  if(!RULES_DRAG_NAME){ ev.preventDefault(); return; }
  try{
    ev.dataTransfer.effectAllowed = 'move';
    ev.dataTransfer.setData('text/plain', RULES_DRAG_NAME);
  }catch(e){}
  tr.classList.add('dragging');
}
function rulesDragEnd(ev){
  const tr = ev.target.closest('tr');
  if(tr){ tr.draggable = false; tr.classList.remove('dragging'); }
  rulesClearDropMarks();
  RULES_DRAG_NAME = '';
}
function rulesClearDropMarks(){
  document.querySelectorAll('#rulesBox tr.drop-above, #rulesBox tr.drop-below')
    .forEach(x=>x.classList.remove('drop-above','drop-below'));
}
function rulesDragOver(ev){
  if(!RULES_DRAG_NAME) return;
  const tr = ev.target.closest('tr[data-rule]');
  if(!tr || tr.getAttribute('data-rule') === RULES_DRAG_NAME) return;
  ev.preventDefault();
  try{ ev.dataTransfer.dropEffect = 'move'; }catch(e){}
  const box = tr.getBoundingClientRect();
  const after = (ev.clientY - box.top) > box.height / 2;
  rulesClearDropMarks();
  tr.classList.add(after ? 'drop-below' : 'drop-above');
}
function mergeRuleOrder(full, visibleNew){
  // 把新顺序按「可见规则的槽位」写回整表顺序，被筛掉的规则位置不变
  let i = 0;
  return full.map(n => (visibleNew.indexOf(n) >= 0) ? visibleNew[i++] : n);
}
async function rulesDrop(ev){
  if(!RULES_DRAG_NAME) return;
  ev.preventDefault();
  const target = ev.target.closest('tr[data-rule]');
  if(!target) return;
  const dragged = Array.from(target.parentNode.querySelectorAll('tr[data-rule]'))
    .find(x => x.getAttribute('data-rule') === RULES_DRAG_NAME);
  if(!dragged || dragged === target) return;
  const after = target.classList.contains('drop-below');
  rulesClearDropMarks();
  const tbody = target.parentNode;
  if(after) tbody.insertBefore(dragged, target.nextSibling);
  else tbody.insertBefore(dragged, target);
  dragged.classList.remove('dragging');
  dragged.draggable = false;

  const visibleNow = Array.from(tbody.querySelectorAll('tr[data-rule]'))
    .map(x=>x.getAttribute('data-rule'));
  const newOrder = mergeRuleOrder(RULE_ORDER, visibleNow);

  // 落点决定置顶：插在谁后面就跟着谁那一组（插到最顶上时看下面那条）。
  // 置顶块本来就在最前面，所以拖进这块就自动置顶，拖出去自然取消。
  const name = RULES_DRAG_NAME;
  const idx = visibleNow.indexOf(name);
  const prev = idx > 0 ? ruleCache[visibleNow[idx-1]] : null;
  const next = idx >= 0 && idx < visibleNow.length - 1 ? ruleCache[visibleNow[idx+1]] : null;
  let pinned = !!(ruleCache[name] && ruleCache[name].pinned);
  if(prev) pinned = !!prev.pinned;
  else if(next) pinned = !!next.pinned;

  RULES_DRAG_NAME = '';
  try{
    await api('/api/rules/order',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({order: newOrder, pinned: {[name]: pinned}})});
    if(ruleCache[name]) ruleCache[name].pinned = pinned;
    toast(pinned ? '已置顶，并保存了新的顺序' : '顺序已保存');
  }catch(e){
    toast('排序没保存：' + e.message);
  }
  loadRules();
}

async function pinRule(name, pinned){
  try{
    await api('/api/rules/' + encodeURIComponent(name) + '/pin',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({pinned: pinned})});
    toast(pinned ? '已置顶' : '已取消置顶');
  }catch(e){ toast('置顶失败：' + e.message); }
  loadRules();
}

let RULE_DETAIL_NAME = '';
function closeRuleDetail(){
  document.getElementById('ruleDetailMask').classList.remove('on');
}
async function viewRule(name){
  try{
    const d = await api('/api/rules/' + encodeURIComponent(name));
    const r = d.rule || {};
    RULE_DETAIL_NAME = r.name || name;
    document.getElementById('ruleDetailTitle').textContent = '规则详情 · ' + RULE_DETAIL_NAME;
    document.getElementById('ruleDetailScope').innerHTML =
      r.visibility === 'public'
        ? '<span class="tag blue">公开 · 临时口令可见</span>'
        : '<span class="tag gray">私有 · 仅管理员可见</span>';
    const rows = [];
    rows.push(['可见范围', r.visibility === 'public'
      ? '公开（临时口令可查看规则和该规则的执行记录）' : '私有（仅主口令 / 管理员）']);
    rows.push(['状态', r.enabled ? '已启用' : '已停用']);
    rows.push(['触发方式', trigText(r)]);
    rows.push(['下次执行', r.nextRun ? esc(fmtNext(r.nextRun)) : (r.enabled ? '靠事件触发' : '已停用')]);
    rows.push(['Agent', esc((r.agent || '默认') + (r.agentType ? ' -a ' + r.agentType : ''))]);
    if(r.cwd) rows.push(['工作目录', '<code>' + esc(r.cwd) + '</code>']);
    if(r.when && r.when.dirsConfigured)
      rows.push(['监控目录', '已配置（本机路径不对临时口令展示）']);
    if(r.retry) rows.push(['失败重试', esc(r.retry + ' 次，间隔 ' + (r.retryDelay || 60) + ' 秒')]);
    if(r.ratingAvg !== null && r.ratingAvg !== undefined)
      rows.push(['平均评分', esc(Number(r.ratingAvg).toFixed(1) + ' / 5（' + (r.ratingCount || 0) + ' 次）')]);
    const body = rows.map(function(x){
      return '<div class="jd-src"><span class="muted">' + x[0] + '：</span> ' + x[1] + '</div>';
    }).join('')
      + '<div style="margin-top:12px"><div class="muted" style="margin-bottom:5px">提示词</div>'
      + '<pre class="respfull" style="max-height:320px">' + esc(r.prompt || '') + '</pre></div>';
    document.getElementById('ruleDetailBody').innerHTML = body;
    document.getElementById('ruleDetailMask').classList.add('on');
  }catch(e){
    toast('加载规则详情失败：' + e.message);
  }
}
function viewRuleJobs(){
  if(!RULE_DETAIL_NAME) return;
  const name = RULE_DETAIL_NAME;
  closeRuleDetail();
  switchPanel('jobs');
  const el = document.getElementById('jobRuleFilter');
  if(el){ el.value = name; }
  jobPage = 1;
  loadJobs();
}

function pagerBar(d){
  const prev = d.page > 1, next = d.page < d.pages;
  const btn = (text, target, on) =>
    '<button class="btn sm" ' + (on ? 'onclick="loadJobs(' + target + ')"' : 'disabled') + '>' + text + '</button>';
  return '<div class="pager">'
    + '<span class="muted">第 <b>' + d.page + '</b> / ' + d.pages + ' 页 · ' + d.matched + ' 条'
    + (d.flat ? '（每条一个任务）'
              : (d.matched_jobs !== d.matched
                 ? '（折叠了 ' + (d.matched_jobs - d.matched) + ' 轮续跑，共 ' + d.matched_jobs + ' 个任务）'
                 : ''))
    + (d.total !== d.matched_jobs ? '，全部 ' + d.total + ' 个任务' : '') + '</span>'
    + btn('首页', 1, prev) + btn('上一页', d.page - 1, prev)
    + btn('下一页', d.page + 1, next) + btn('末页', d.pages, next)
    + '<span class="muted">每页</span>'
    + '<select onchange="setJobSize(this.value)" style="padding:4px 8px;border:1px solid #cbd5e1;border-radius:6px">'
    + [20, 50, 100].map(n => '<option value="' + n + '"' + (n === jobSize ? ' selected' : '') + '>' + n + '</option>').join('')
    + '</select></div>';
}

let jobPage = 1, jobSize = 20;
let JOB_TAB = 'jobs';
let CARDS_TAB = 'pending';
let ANSWER_PAGE = 1, ANSWER_SIZE = 20, ANSWER_TOTAL = 0, JOB_TOTAL = 0;
let ANSWER_Q_TIMER = null;

function setJobSize(v){ jobSize = Number(v)||20; jobPage = 1; loadJobs(); }
function jobFilterChanged(){ jobPage = 1; loadJobs(); }
// 输入框每敲一个字符就查一次接口太吵，停手 220ms 或按回车才发请求
let JOB_Q_TIMER = null;
function jobFilterChangedDebounced(){
  jobPage = 1;
  if(JOB_Q_TIMER) clearTimeout(JOB_Q_TIMER);
  JOB_Q_TIMER = setTimeout(function(){ JOB_Q_TIMER = null; loadJobs(); }, 220);
}
// 执行记录搜不到时给的「这条规则还没跑过」出口：切到规则页并把词填进去
function openRuleFromSearch(name){
  switchPanel('rules');
  setTimeout(function(){
    const f = document.getElementById('ruleNameFilter');
    if(f){ f.value = name; ruleFilterChanged(); }
  }, 0);
}
function setAnswerSize(v){ ANSWER_SIZE = Number(v)||20; ANSWER_PAGE = 1; loadAnswers(); }

function updateJobTabMeta(){
  const ac = document.getElementById('ctabAnswersCount');
  if(ac) ac.textContent = ANSWER_TOTAL;
  const sm = document.getElementById('cardsTabSummary');
  if(sm){
    sm.textContent = (CARDS_TAB === 'answers')
      ? '共 ' + ANSWER_TOTAL + ' 次拍板'
      : '';
  }
}

function switchCardsTab(tab){
  if(tab === 'answers' && ROLE !== 'admin'){ toast('拍板记录只对主口令开放'); return; }
  CARDS_TAB = (tab === 'answers') ? 'answers' : 'pending';
  const pt = document.getElementById('ctabPending');
  const at = document.getElementById('ctabAnswers');
  if(pt) pt.classList.toggle('on', CARDS_TAB === 'pending');
  if(at) at.classList.toggle('on', CARDS_TAB === 'answers');
  const box = document.getElementById('cardsBox');
  const area = document.getElementById('cardsAnswerArea');
  const strip = document.getElementById('decisionStrip');
  if(box) box.style.display = (CARDS_TAB === 'pending') ? '' : 'none';
  if(strip) strip.style.display = (CARDS_TAB === 'pending') ? '' : 'none';
  if(area) area.style.display = (CARDS_TAB === 'answers') ? '' : 'none';
  updateJobTabMeta();
  if(CARDS_TAB === 'answers') loadAnswers(); else loadCards();
}

// 兼容旧调用：拍板记录已经是「待拍板」页内的二级页签
function switchJobsTab(tab){
  if(tab === 'answers'){
    if(ROLE !== 'admin'){ toast('拍板记录只对主口令开放'); return; }
    switchPanel('cards');
    switchCardsTab('answers');
    return;
  }
  switchPanel('jobs');
}

function loadJobsTab(){
  loadJobs();
}

function answerFilterChanged(immediate){
  ANSWER_PAGE = 1;
  if(ANSWER_Q_TIMER) clearTimeout(ANSWER_Q_TIMER);
  if(immediate) loadAnswers();
  else ANSWER_Q_TIMER = setTimeout(loadAnswers, 280);
}

async function loadAnswers(page){
  if(page) ANSWER_PAGE = page; else page = ANSWER_PAGE;
  const ansBox = document.getElementById('cardsAnswerBox') || document.getElementById('jobsBox');
  const holderEl = document.getElementById('answerHolderFilter');
  const qEl = document.getElementById('answerQ');
  const holder = holderEl ? holderEl.value : '';
  const q = qEl ? qEl.value.trim() : '';
  const qs = new URLSearchParams();
  if(holder) qs.set('holder', holder);
  if(q) qs.set('q', q);
  qs.set('page', String(ANSWER_PAGE));
  qs.set('size', String(ANSWER_SIZE));
  try{
    const d = await api('/api/answers?' + qs.toString());
    ANSWER_TOTAL = d.total || 0;
    if(holderEl){
      const cur = holderEl.value;
      holderEl.innerHTML = '<option value="">全部拍板人</option>'
        + (d.holders || []).map(function(h){
            return '<option value="' + esc(h.name) + '">' + esc(h.name)
              + '（' + h.count + '）</option>';
          }).join('');
      holderEl.value = cur;
    }
    updateJobTabMeta();
    const sm = document.getElementById('cardsTabSummary');
    if(sm) sm.textContent = '共 ' + ANSWER_TOTAL + ' 次拍板 · ' + (d.people || 0) + ' 位拍板人';
    if(!d.answers.length){
      ansBox.innerHTML =
        '<div class="empty">还没有拍板记录。</div>';
      return;
    }
    const rows = d.answers.map(function(r){
      const at = r.answered_at_text || r.answered_at || '—';
      const pick = '选了「<b>' + esc(r.answer || '') + '</b>」';
      return '<tr>'
        + '<td class="mono muted" style="white-space:nowrap">' + esc(at) + '</td>'
        + '<td><span class="ans-who"><span class="ansdot" style="background:'
        + holderColor(r.answered_by) + '"></span>' + esc(r.answered_by || '未记录') + '</span></td>'
        + '<td>' + esc(r.rule || '—') + '</td>'
        + '<td class="mono"><a href="javascript:viewJob(\'' + esc(r.job_id)
        + '\')" style="color:#2563eb">' + esc(r.job_id) + '</a></td>'
        + '<td class="ans-msg"><div>' + esc(r.title || '') + '</div>'
        + '<div class="muted">' + pick + '</div></td>'
        + '<td class="mono muted">' + esc(r.answered_ip || '—') + '</td>'
        + '<td><button class="btn sm" onclick="viewJob(\'' + esc(r.job_id) + '\')">查看</button></td>'
        + '</tr>';
    }).join('');
    ansBox.innerHTML =
      '<div style="overflow-x:auto"><table class="ans-table"><thead><tr>'
      + '<th>时间</th><th>拍板人</th><th>规则</th><th>执行编号</th><th>拍板内容</th><th>IP</th><th>操作</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table></div>'
      + '<div class="muted" style="font-size:12px;margin:10px 0 4px">'
      + '共 ' + ANSWER_TOTAL + ' 条拍板记录 · 点任务或「查看」打开执行记录详情</div>'
      + answerPagerBar(d);
  }catch(e){
    ansBox.innerHTML =
      '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}

function answerPagerBar(d){
  const prev = d.page > 1, next = d.page < d.pages;
  const btn = (label, target, enabled) => '<button class="btn sm" '
    + (enabled ? 'onclick="loadAnswers(' + target + ')"' : 'disabled') + '>' + label + '</button>';
  return '<div class="pager" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:8px">'
    + '<span class="muted">第 ' + d.page + ' / ' + d.pages + ' 页，共 ' + (d.total || 0) + ' 条记录</span>'
    + btn('首页', 1, prev) + btn('上一页', d.page - 1, prev)
    + btn('下一页', d.page + 1, next) + btn('末页', d.pages, next)
    + '<span class="muted">每页</span>'
    + '<select onchange="setAnswerSize(this.value)" style="padding:4px 8px;border:1px solid #cbd5e1;border-radius:6px">'
    + [20, 50, 100].map(n => '<option value="' + n + '"' + (n === ANSWER_SIZE ? ' selected' : '') + '>' + n + '</option>').join('')
    + '</select></div>';
}

async function loadJobs(page){
  if(page) jobPage = page; else page = jobPage;
  const st = document.getElementById('jobFilter').value;
  const rule = document.getElementById('jobRuleFilter').value.trim();
  const tg = document.getElementById('jobTriggerFilter').value;
  const q = new URLSearchParams();
  if(st) q.set('status', st);
  if(rule) q.set('q', rule);
  if(tg) q.set('trigger', tg);
  const flat = document.getElementById('jobFlat');
  if(flat && flat.checked) q.set('chain', 'flat');
  q.set('page', String(jobPage));
  q.set('size', String(jobSize));
  try{
    const d = await api('/api/jobs?'+q.toString());
    JOB_TOTAL = d.total || 0;
    if(d.answers_total !== undefined) ANSWER_TOTAL = d.answers_total || 0;
    updateJobTabMeta();
    if(!d.jobs.length){
      // 搜空了别只说「没有匹配」：说清这个框到底搜什么；规则名能对上就递个入口过去
      const kw = rule;
      const hints = d.hint_rules || [];
      let inner;
      if(kw){
        inner = '<div>没有匹配「' + esc(kw) + '」的执行记录。</div>'
          + '<div class="muted" style="margin-top:6px;font-size:12px">'
          + '这个框搜的是执行记录：编号、任务名、输出正文、报错、Agent 名。</div>';
        if(hints.length){
          inner += '<div style="margin-top:10px">规则里有对得上的，但还没跑过：'
            + hints.map(function(n){
                const arg = "'" + String(n).replace(/\\/g, '\\\\').replace(/'/g, "\\'") + "'";
                return '<button class="btn sm" style="margin-left:6px" '
                  + 'onclick="openRuleFromSearch(' + arg + ')">' + esc(n) + '</button>';
              }).join('')
            + '</div>';
        }
      } else {
        inner = '<div>还没有执行记录。</div>';
      }
      document.getElementById('jobsBox').innerHTML = '<div class="empty">' + inner + '</div>';
      return;
    }
    const rows = d.jobs.map(j=>'<tr>'
      + '<td class="mono"><a href="javascript:viewJob(\''+esc(j.id)+'\')" style="color:#2563eb">'+esc(j.id)+'</a></td>'
      + '<td>'+esc(j.rule)
        + (j.chat_session
            ? '<div class="chainnote">私聊会话 '+esc(String(j.chat_session).slice(0, 8))+'…</div>'
            : (j.chat_closed ? '<div class="chainnote">私聊会话已封存</div>' : ''))
        + '</td>'
      + '<td>'+triggerTag(j)+'</td>'
      + '<td>'+statusTag(j.chain_count > 1 ? j.latest_status : j.status, j.stop_confirmed)
        + (j.chain_count > 1
            ? '<div class="chainnote">链 '+j.chain_count+' 轮'+(j.latest_id !== j.id ? ' · 最新 '+esc(j.latest_time) : '')+'</div>'
            : '')
        + (j.evidence_required && j.evidence_status === 'missing'
            ? '<div class="chainnote" style="color:#dc2626">缺执行证据</div>'
            : (j.evidence_count ? '<div class="chainnote">证据 '+j.evidence_count+' 条</div>' : ''))
        + '</td>'
      + '<td class="respcell">'+(j.output_chars
          ? '<div class="respprev">'+linkify(j.output_preview||'')+'</div>'
            + '<a href="javascript:viewJob(\''+esc(j.id)+'\')" style="font-size:12px;color:#2563eb">全文 '+
            j.output_chars+' 字</a>'
          : '<span class="muted">—</span>')+'</td>'
      + '<td class="mono">'+j.hop+'</td>'
      + '<td class="mono muted">'+esc(j.type)+'</td>'
      + '<td class="mono muted" style="white-space:nowrap">'+esc(j.created)+'</td>'
      + jobOps(j)
      + '</tr>').join('');
    document.getElementById('jobsBox').innerHTML =
      '<table><thead><tr><th>执行编号</th><th>规则</th><th>来源</th><th>状态</th><th>Agent 响应</th><th>跳数</th>'
      + '<th>事件</th><th>创建时间</th><th class="admin-only">操作</th></tr></thead><tbody>'+rows+'</tbody></table>'
      + pagerBar(d);
  }catch(e){ document.getElementById('jobsBox').innerHTML =
    '<div class="empty">加载失败：'+esc(e.message)+'</div>'; }
}

async function loadRecent(){
  try{
    const d = await api('/api/jobs?limit=6');
    if(!d.jobs.length){ document.getElementById('recentBox').innerHTML =
      '<div class="empty">还没有执行记录。新建自动化任务后点「试跑」（需勾手动触发）或等定时到点。</div>'; return; }
    const rows = d.jobs.map(j=>'<tr>'
      + '<td class="mono"><a href="javascript:viewJob(\''+esc(j.id)+'\')" style="color:#2563eb">'+esc(j.id)+'</a></td>'
      + '<td>'+esc(j.rule)+'</td>'
      + '<td>'+triggerTag(j)+'</td>'
      + '<td>'+statusTag(j.status, j.stop_confirmed)+'</td>'
      + '<td class="mono muted" style="white-space:nowrap">'+esc(j.created)+'</td>'
      + jobOps(j)
      + '</tr>').join('');
    document.getElementById('recentBox').innerHTML =
      '<table><thead><tr><th>执行编号</th><th>规则</th><th>来源</th><th>状态</th><th>创建时间</th><th class="admin-only">操作</th></tr></thead>'
      + '<tbody>'+rows+'</tbody></table>';
  }catch(e){}
}

// 概览页工厂度量：来源分布、每次改多少行、阶段耗时、返工
function fxBars(rows, color){
  const total = rows.reduce(function(a, r){ return a + (r.n || 0); }, 0);
  const max = Math.max.apply(null, rows.map(function(r){ return r.n || 0; }).concat([1]));
  return rows.map(function(r){
    return '<div class="barrow"><span class="nm">' + esc(r.label) + '</span>'
      + '<span class="tr"><i style="width:' + ((r.n || 0) / max * 100).toFixed(1)
      + '%;background:' + color + '"></i></span>'
      + '<span class="vl">' + (r.n || 0) + '</span></div>';
  }).join('') || '<div class="dash-empty-inline">还没有工单。</div>';
}

function renderFactoryInsights(d){
  const box = document.getElementById('dashFactory');
  const box2 = document.getElementById('dashFactory2');
  if(!box || !box2) return;
  const has = (d.tickets || 0) > 0;
  box.style.display = has ? '' : 'none';
  box2.style.display = has ? '' : 'none';
  if(!has) return;

  const src = document.getElementById('dashFxSrc');
  if(src) src.innerHTML = fxBars(d.sources || [], 'var(--blue, #3370FF)');
  const sub = document.getElementById('dashFxSrcSub');
  if(sub) sub.textContent = (d.tickets || 0) + ' 条';

  const st = document.getElementById('dashFxStatus');
  if(st){
    const rows = d.statuses || [];
    // 只有一种状态时不重复说一遍，省得和上面的总数打架
    st.innerHTML = rows.length > 1 ? '<div class="fx-note">' + rows.map(function(r){
      return esc(r.label) + ' ' + r.n;
    }).join(' · ') + '</div>' : '';
  }

  const df = d.diff || {};
  const db = document.getElementById('dashFxDiff');
  const sub2 = document.getElementById('dashFxDiffSub');
  if(sub2) sub2.textContent = df.rounds ? df.rounds + ' 轮开发' : '';
  if(db){
    if(!df.rounds){
      db.innerHTML = '<div class="dash-empty-inline">还没有开发轮次的改动记录。</div>';
    }else{
      const recent = df.recent || [];
      const maxBar = Math.max.apply(null, recent.map(function(r){
        return (r.add || 0) + (r.del || 0);
      }).concat([1]));
      db.innerHTML =
        '<div class="fx-sum"><b>+' + df.avgAdd + '</b><b class="del">−' + df.avgDel + '</b>'
        + '<span class="muted">行 / 轮 · 每次动 ' + df.avgFiles + ' 个文件</span></div>'
        + '<div class="fx-bars">' + recent.map(function(r){
            const tot = (r.add || 0) + (r.del || 0);
            const h = Math.max(2, Math.round(tot / maxBar * 42));
            const dh = tot ? Math.max(1, Math.round((r.del || 0) / tot * h)) : 0;
            return '<i style="height:' + h + 'px"><u style="height:' + dh + 'px"></u></i>';
          }).join('') + '</div>'
        + '<div class="fx-note">最近 ' + recent.length + ' 轮共 +' + df.totalAdd
        + ' / −' + df.totalDel + ' 行</div>';
    }
  }

  const stages = d.stages || [];
  const sm = document.getElementById('dashFxStages');
  if(sm){
    const maxMin = Math.max.apply(null, stages.map(function(r){ return r.min || 0; }).concat([1]));
    sm.innerHTML = stages.map(function(r){
      return '<div class="barrow"><span class="nm">' + esc(r.label) + '</span>'
        + '<span class="tr"><i style="width:' + ((r.min || 0) / maxMin * 100).toFixed(1)
        + '%;background:var(--gray-6, #8F959E)"></i></span>'
        + '<span class="vl">' + r.min + ' 分</span></div>';
    }).join('') || '<div class="dash-empty-inline">还没有跑完的轮次。</div>';
  }

  const rw = d.rework || {};
  const rwk = document.getElementById('dashFxRework');
  if(rwk){
    rwk.innerHTML = '<div class="fx-kv">'
      + kv('平均轮次', (rw.perTicket || 0) + ' 轮') + kv('重跑率', (rw.redo || 0) + '%')
      + kv('CI 没过', rw.ciFails || 0) + kv('复核打回', rw.reviewRejects || 0)
      + kv('用例退回', rw.caseRejects || 0) + kv('总轮次', rw.rounds || 0)
      + '</div>';
  }
}
function kv(k, v){ return '<div><span>' + esc(k) + '</span><b>' + esc(String(v)) + '</b></div>'; }

async function loadFactoryInsights(){
  try{
    const r = await fetch('/factory/api/insights', {cache:'no-store'});
    const d = await r.json();
    renderFactoryInsights(d.insights || {});
  }catch(e){}
}

async function loadOverview(){ loadDashboard(); loadState(); loadRecent(); loadFactoryInsights(); }

// 正在输入、还没点「回复」的草稿：轮询重画时按卡片 id 填回去，不能丢
const CARD_DRAFTS = {};
let CARD_RENDER_KEY = '';
let OPEN_JOB_ID = '';       // 详情弹窗当前打开的 job，详情页答完原地刷新用
let JOB_TERM_ID = '';    // 上次渲染的卡片内容指纹：没变化就一次都不碰 DOM
let OPEN_CARDS = [];        // 当前详情里还开着的拍板卡，复制链接时带第一张定位
let PICK_LINK_DEFAULT = ''; // 「发给谁」自动填的默认名，不进最近候选
let PICK_LINK_CARD_ID = ''; // 待拍板页复制链接时，定位到当前卡片；详情页沿用 OPEN_CARDS[0]
let RATING_TARGET = null;   // 当前正在补提示词的卡片/评分
const CARD_RATING_META = {}; // 卡片 id -> 当前提示词/已填建议，供评分弹层用
let RATING_OPT_RESULT = null; // 拍板弹层里「智能优化」的候选稿
let SUG_RULE = '';            // 建议列表当前挂在哪个规则
let SUG_ITEMS = [];           // 当前待整合建议
let SUG_SELECTED = {};        // 建议 id -> 是否勾选
let MERGE_RESULT = null;      // Agent 整合结果（未采纳）
let MERGE_FROM_SUG = false;   // 整合弹层是从建议列表进来的，关掉要回去
let ANSWERER_COLOR_MAP = {}; // 首页排行分配过的颜色，拍板记录表沿用同一套
const ANSWERER_PALETTE = ['#2563eb', '#0d9488', '#f59e0b', '#e11d48', '#7c3aed', '#0891b2'];

function cardDraft(el, cardId){ CARD_DRAFTS[cardId] = el.value; }

// 拍板准确性评分：卡片页和详情页共用；低分才记录提词反馈
function cardRatingBlock(c, prefix){
  const rating = c.rating || null;
  const score = rating ? Math.max(0, Math.min(5, parseInt(rating.score, 10) || 0)) : 0;
  const low = score > 0 && score <= 2;
  CARD_RATING_META[c.id] = {
    prompt: c.prompt || '',
    rule: c.rule || (rating && rating.rule) || '',
    suggestion: (rating && rating.suggestion) || '',
    score: score, prefix: prefix
  };
  const stars = [1,2,3,4,5].map(function(n){
    return '<button type="button" class="ratestar '+(n<=score?'on':'')+(low?' low':'')+'" '
      + 'title="'+n+' 分" onclick="rateCard(\''+esc(c.id)+'\','+n+',\''+prefix+'\')">★</button>';
  }).join('');
  const state = score
    ? '<span class="ratestate '+(low?'low':'high')+'">'+score+' / 5 · '+(low?'依据不足':'准确')+'</span>'
    : '<span class="ratestate">未评分</span>';
  const link = low
    ? '<button type="button" class="ratinglink" onclick="openRatingModal(\''+esc(c.id)+'\','+score+',\''+prefix+'\')">补充提示词</button>'
    : '';
  return '<div class="cardrate"><span class="ratelabel">本次拍板准确性</span>'
    + '<span class="ratestars">'+stars+'</span>'+state+link
    + '<span class="ratinghint">1–2 分偏低，会记录提示词反馈</span></div>';
}

function rateCard(cardId, score, prefix){
  if(score <= 2){ openRatingModal(cardId, score, prefix); return; }
  saveRating(cardId, score, '', prefix);
}

function openRatingModal(cardId, score, prefix){
  const meta = CARD_RATING_META[cardId] || {};
  RATING_TARGET = {cardId:cardId, score:score, prefix:prefix || 'ans_',
                   rule: meta.rule || ''};
  RATING_OPT_RESULT = null;
  const low = score <= 2;
  document.getElementById('ratingTitle').textContent = low ? '补充提示词' : '拍板准确性评分';
  document.getElementById('ratingHint').textContent = low
    ? '这次评分会记入执行记录；如果你觉得提示词不够，请把希望 Agent 提前拿到的信息写下来。'
    : '这次评分会记入执行记录，管理员可以据此优化提示词。';
  document.getElementById('ratingPrompt').textContent = meta.prompt || '（这条记录没有拿到当前提示词）';
  const ta = document.getElementById('ratingSuggestion');
  ta.value = (meta.suggestion || '');
  document.getElementById('ratingIssue').value = '';
  document.getElementById('ratingSaveNote').textContent = low
    ? '低分建议会单独记录，不影响继续拍板' : '保存后仍可继续拍板';
  document.getElementById('ratingForm').style.display = '';
  document.getElementById('ratingLoading').style.display = 'none';
  document.getElementById('ratingResult').style.display = 'none';
  document.getElementById('ratingResult').innerHTML = '';
  document.getElementById('ratingBackBtn').style.display = 'none';
  document.getElementById('ratingOptBtn').style.display = '';
  document.getElementById('ratingSaveBtn').style.display = '';
  document.getElementById('ratingSaveBtn').disabled = false;
  document.getElementById('ratingSaveBtn').textContent = '保存评分与建议';
  document.getElementById('ratingMask').classList.add('on');
  setTimeout(function(){ ta.focus(); }, 30);
}

function closeRating(){
  RATING_TARGET = null;
  document.getElementById('ratingMask').classList.remove('on');
}

async function saveRating(cardId, score, suggestion, prefix, extra){
  try{
    const body = {card_id:cardId, score:score, suggestion:suggestion || ''};
    if(extra && typeof extra === 'object') Object.assign(body, extra);
    await api('/api/rating', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify(body)});
    toast('已记录评分 '+score+'/5');
    if(prefix === 'jdans_' && OPEN_JOB_ID) viewJob(OPEN_JOB_ID); else loadCards();
  }catch(e){ toast('评分失败：'+e.message); }
}

async function saveRatingSuggestion(){
  const t = RATING_TARGET;
  if(!t) return;
  const btn = document.getElementById('ratingSaveBtn');
  btn.disabled = true; btn.textContent = '保存中…';
  try{
    await saveRating(t.cardId, t.score,
      document.getElementById('ratingSuggestion').value || '', t.prefix,
      {issue: document.getElementById('ratingIssue').value || ''});
    closeRating();
  }finally{
    btn.disabled = false; btn.textContent = '保存评分与建议';
  }
}

// 逐行 diff：提示词都不长，直接做 LCS，别拿「整段替换」糊弄
function lineDiff(before, after){
  const A = String(before || '').split('\n');
  const B = String(after || '').split('\n');
  const n = A.length, m = B.length;
  const dp = Array.from({length:n+1}, function(){ return new Array(m+1).fill(0); });
  for(let i=n-1;i>=0;i--){
    for(let j=m-1;j>=0;j--){
      dp[i][j] = A[i] === B[j] ? dp[i+1][j+1] + 1 : Math.max(dp[i+1][j], dp[i][j+1]);
    }
  }
  const ops = [];
  let i=0, j=0;
  while(i<n && j<m){
    if(A[i] === B[j]){ ops.push({t:'ctx', a:i+1, b:j+1, text:A[i]}); i++; j++; }
    else if(dp[i+1][j] >= dp[i][j+1]){ ops.push({t:'del', a:i+1, text:A[i]}); i++; }
    else { ops.push({t:'add', b:j+1, text:B[j]}); j++; }
  }
  while(i<n){ ops.push({t:'del', a:i+1, text:A[i]}); i++; }
  while(j<m){ ops.push({t:'add', b:j+1, text:B[j]}); j++; }
  return ops;
}

function diffHtml(before, after){
  const ops = lineDiff(before, after);
  let add=0, del=0;
  const rows = ops.map(function(o){
    if(o.t === 'add') add++;
    if(o.t === 'del') del++;
    const ln = o.t === 'add' ? String(o.b) : String(o.a);
    const mk = o.t === 'add' ? '+' : (o.t === 'del' ? '−' : '');
    return '<div class="diffline '+(o.t==='add'?'add':(o.t==='del'?'del':'ctx'))+'">'
      + '<span class="ln">'+ln+'</span><span class="mk">'+mk+'</span>'
      + '<span class="tx">'+(o.text ? esc(o.text) : '&nbsp;')+'</span></div>';
  }).join('');
  return '<div class="diffstat"><span>新增 <b>'+add+'</b> 行</span>'
    + '<span>删除 <b>'+del+'</b> 行</span><span>共 <b>'+String(after||'').split('\n').length+'</b> 行</span></div>'
    + '<div class="diffwrap">'+rows+'</div>';
}

async function startRatingOptimize(){
  const t = RATING_TARGET;
  if(!t) return;
  const issue = (document.getElementById('ratingIssue').value || '').trim();
  if(!issue){ toast('先说清本次拍板哪里不准确'); document.getElementById('ratingIssue').focus(); return; }
  if(!t.rule){ toast('没拿到这条拍板对应的规则，没法优化'); return; }
  document.getElementById('ratingForm').style.display = 'none';
  document.getElementById('ratingSaveBtn').style.display = 'none';
  document.getElementById('ratingOptBtn').style.display = 'none';
  document.getElementById('ratingLoading').style.display = '';
  document.getElementById('ratingLoadingText').textContent = 'Agent 正在分析这次拍板…';
  document.getElementById('ratingSaveNote').textContent = '分析不会修改规则；结果还要你确认';
  try{
    const d = await apiAgentAsync('/api/prompt/optimize', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({rule:t.rule, issue:issue,
        suggestion:document.getElementById('ratingSuggestion').value || ''})});
    RATING_OPT_RESULT = d;
    renderRatingOptimize();
  }catch(e){
    toast('优化失败：'+e.message);
    document.getElementById('ratingLoading').style.display = 'none';
    document.getElementById('ratingForm').style.display = '';
    document.getElementById('ratingSaveBtn').style.display = '';
    document.getElementById('ratingOptBtn').style.display = '';
    document.getElementById('ratingSaveNote').textContent = '低分建议会单独记录，不影响继续拍板';
  }
}

function renderRatingOptimize(){
  const d = RATING_OPT_RESULT || {};
  const admin = ROLE === 'admin';
  const actions = admin
    ? '<button class="btn" onclick="saveOptimizedSuggestion(false)">只保存建议</button>'
      + '<button class="btn primary" onclick="saveOptimizedSuggestion(true)">采纳并替换</button>'
    : '<button class="btn primary" onclick="saveOptimizedSuggestion(false)">存入建议栏</button>';
  const note = admin
    ? '<b>采纳并替换</b>会更新规则提示词，下一次执行生效；只保存建议则留在建议栏，稍后整合。'
    : '<b>临时口令用户</b>只能存入建议栏；管理员会在任务配置页看到并决定是否采纳。';
  document.getElementById('ratingLoading').style.display = 'none';
  document.getElementById('ratingResult').style.display = '';
  document.getElementById('ratingResult').innerHTML =
    '<div class="optnote">'+note+'</div>'
    + diffHtml(d.current || '', d.merged || '')
    + '<div class="optbtnrow"><span class="muted" style="font-size:11.5px">Agent：'+esc(d.agent||'默认')+'</span>'
    + '<span class="grow"></span>'+actions+'</div>';
  document.getElementById('ratingBackBtn').style.display = '';
  document.getElementById('ratingSaveNote').textContent = '结果尚未保存';
}

function ratingResultBack(){
  RATING_OPT_RESULT = null;
  document.getElementById('ratingResult').style.display = 'none';
  document.getElementById('ratingResult').innerHTML = '';
  document.getElementById('ratingForm').style.display = '';
  document.getElementById('ratingBackBtn').style.display = 'none';
  document.getElementById('ratingSaveBtn').style.display = '';
  document.getElementById('ratingOptBtn').style.display = '';
  document.getElementById('ratingSaveNote').textContent = '低分建议会单独记录，不影响继续拍板';
}

async function saveOptimizedSuggestion(adopt){
  const t = RATING_TARGET, d = RATING_OPT_RESULT;
  if(!t || !d) return;
  const issue = (document.getElementById('ratingIssue').value || '').trim();
  const suggestion = document.getElementById('ratingSuggestion').value || '';
  try{
    document.getElementById('ratingBackBtn').disabled = true;
    const r = await api('/api/rating', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({card_id:t.cardId, score:t.score, suggestion:suggestion,
        issue:issue, optimized:d.merged || '', source:'optimizer'})});
    const rating = (r && r.rating) || {};
    if(adopt){
      if(!rating.id) throw new Error('评分记录没有返回 id，没法标记已采纳');
      await api('/api/rules/'+encodeURIComponent(t.rule)+'/prompt-adopt', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({prompt:d.merged, expected_prompt:d.current,
          suggestion_ids:[rating.id]})});
      toast('提示词已更新，下一次执行生效');
      if(editingName === t.rule) document.getElementById('f_prompt').value = d.merged;
      loadRules();
    }else{
      document.getElementById('ratingSuggestion').value = d.merged || '';
      toast('已存入建议栏，等管理员决定是否采纳');
      loadRules();
    }
    closeRating();
  }catch(e){
    toast((adopt ? '采纳失败：' : '保存失败：')+e.message);
  }finally{
    const back = document.getElementById('ratingBackBtn');
    if(back) back.disabled = false;
  }
}

// 拍板控件：待拍板页和执行记录详情页共用，prefix 区分输入框 id，from 决定答完刷新哪里
function cardAnswerBlock(c, prefix, from){
  prefix = prefix || 'ans_';
  from = from || '';
  const hasOpts = !!(c.options && c.options.length);
  const opts = (c.options||[]).map(function(o,i){
    return '<button class="btn primary sm" onclick="answerCard(\''+esc(c.id)+'\','+i+',\''+from+'\')">'+esc(o)+'</button>';
  }).join(' ');
  const val = prefix === 'ans_' ? esc(CARD_DRAFTS[c.id] || '') : '';
  return cardRatingBlock(c, prefix)
    + '<div style="margin-top:10px">'+opts+'</div>'
    + '<div style="margin-top:8px;display:flex;gap:6px;align-items:center;flex-wrap:wrap">'
    + (hasOpts?'<span class="muted" style="font-size:12px">或</span>':'')
    + '<input id="'+esc(prefix+c.id)+'" value="'+val+'" '
    + 'oninput="'+(prefix === 'ans_' ? 'cardDraft(this,\''+esc(c.id)+'\')' : '')+'" '
    + 'placeholder="'+(document.documentElement.lang==='en'?(hasOpts?'Type another reply…':'Type a reply…'):(hasOpts?'输入其它描述作为回复…':'输入回复内容…'))+'" '
    + 'onkeydown="answerKey(event,\''+esc(c.id)+'\',\''+prefix+'\',\''+from+'\')" '
    + 'style="padding:7px 10px;border:1px solid #cbd5e1;border-radius:8px;width:'+(hasOpts?300:240)+'px">'
    + '<button class="btn sm primary" onclick="answerText(\''+esc(c.id)+'\',\''+prefix+'\',\''+from+'\')">回复</button>'
    + (hasOpts?'<span class="muted" style="font-size:12px">不在选项里就直接写，回车发送</span>':'')
    + '</div>';
}

// 待拍板页：每张卡片的执行链默认展开；数据只在展开时加载一次
async function loadCardChain(el){
  if(!el.open || el.dataset.loaded) return;
  el.dataset.loaded = '1';
  const box = el.querySelector('.chainbox');
  const jobId = el.dataset.job || '';
  try{
    const d = await api('/api/jobs/'+encodeURIComponent(jobId));
    const j = d.job || {}, rounds = d.chain_jobs || [];
    box.innerHTML = '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0 10px">'
      + statusTag(j.status, j.stop_confirmed) + '<b>'+esc(j.rule||'')+'</b>'
      + '<span class="muted">'+esc(j.origin_label||j.trigger_label||'事件触发')
      + ' · 共 '+rounds.length+' 轮'
      + (d.chain_total_text ? ' · 总耗时 '+esc(d.chain_total_text) : '')+'</span>'
      + '<a class="btn sm" style="text-decoration:none;margin-left:auto" href="?job='
      + encodeURIComponent(jobId)+'">打开完整记录</a></div>'
      + (rounds.length ? '<div class="tl">'+rounds.map(function(x){ return roundBlock(x, false); }).join('')+'</div>'
         : '<div class="empty">这条任务还没有执行轨迹</div>');
  }catch(e){
    el.dataset.loaded = '';
    box.innerHTML = '<div class="muted" style="color:#b91c1c">加载失败：'+esc(e.message)+'</div>';
  }
}

async function loadCards(){
  try{
    const d = await api('/api/state');
    applyState(d);
    const cards = d.open_cards || [];
    const pendingCountEl = document.getElementById('ctabPendingCount');
    if(pendingCountEl) pendingCountEl.textContent = cards.length;
    const decOpen=document.getElementById('decOpen'), decWait=document.getElementById('decWait'), decRules=document.getElementById('decRules');
    if(decOpen) decOpen.textContent = cards.length;
    if(decRules) decRules.textContent = new Set(cards.map(function(c){return c.rule;}).filter(Boolean)).size;
    if(decWait){
      let oldest=null;
      cards.forEach(function(c){ const t=Date.parse(c.created||''); if(!isNaN(t) && (!oldest || t<oldest)) oldest=t; });
      if(!oldest){ decWait.textContent='—'; }
      else{
        const mins=Math.max(0,Math.round((Date.now()-oldest)/60000));
        decWait.textContent = mins<60 ? mins+'m' : (Math.floor(mins/60)+'h '+String(mins%60).padStart(2,'0')+'m');
      }
    }

    // 先把页面上已经输入的内容收进草稿（焦点可能不在输入框上，比如刚点了别处）
    Array.from(document.querySelectorAll('#cardsBox input')).forEach(function(el){
      if(el.id && el.id.indexOf('ans_') === 0) CARD_DRAFTS[el.id.slice(4)] = el.value;
    });
    const live = {};
    cards.forEach(function(c){ live[c.id] = true; });
    Object.keys(CARD_DRAFTS).forEach(function(k){ if(!live[k]) delete CARD_DRAFTS[k]; });

    // 卡片没变化就完全不重画：这是「输入到一半被自动刷新清空」的根因（重画会换掉 input 节点）
    const key = JSON.stringify(cards);
    if(key === CARD_RENDER_KEY) return;
    CARD_RENDER_KEY = key;

    const focused = document.activeElement;
    const keepId = (focused && focused.id && focused.id.indexOf('ans_') === 0)
      ? focused.id.slice(4) : '';
    const caret = keepId ? (focused.selectionStart || 0) : 0;

    if(!cards.length){
      document.getElementById('cardsBox').innerHTML =
        '<div class="empty">没有待拍板的卡片，一切正常。</div>';
      return;
    }
    document.getElementById('cardsBox').innerHTML = cards.map(function(c){
      const chain = c.job_id
        ? '<details class="cardchain" data-job="'+esc(c.job_id)+'" open ontoggle="loadCardChain(this)">'
          + '<summary>查看执行链详情</summary>'
          + '<div class="chainbox"><div class="muted" style="font-size:12px">展开后加载…</div></div>'
          + '</details>'
        : '';
      const pick = (ROLE === 'admin' && c.job_id)
        ? '<button class="btn sm cardpick" onclick="openPickLink(\''+esc(c.job_id)+'\',\''+esc(c.id)+'\')">复制拍板链接</button>'
        : '';
      return '<div class="card"><div class="cardhead"><div class="cardtitle">'+esc(c.title)+'</div>'+pick+'</div>'
        + (c.text?'<div style="margin-top:6px;color:#475569;white-space:pre-wrap">'+esc(c.text)+'</div>':'')
        + cardAnswerBlock(c, 'ans_', '')
        + chain + '</div>';
    }).join('');

    // 执行链默认展开；open 属性插入 DOM 时不一定触发 toggle，显式加载一次
    document.querySelectorAll('#cardsBox details.cardchain[open]').forEach(function(el){
      loadCardChain(el);
    });

    // 把焦点和光标放回原来那个框，用户接着写就行
    if(keepId){
      const back = document.getElementById('ans_'+keepId);
      if(back){
        back.focus();
        try{ back.setSelectionRange(caret, caret); }catch(e){}
      }
    }
  }catch(e){ document.getElementById('cardsBox').innerHTML =
    '<div class="empty">加载失败：'+esc(e.message)+'</div>'; }
}

const PICK_HOLDERS_KEY = 'agent_autoloop_pick_holders';

function pickLinkHistory(){
  try{
    const raw = JSON.parse(localStorage.getItem(PICK_HOLDERS_KEY) || '[]');
    return Array.isArray(raw) ? raw.filter(x => x && x.name) : [];
  }catch(e){ return []; }
}

function pickLinkSaveHistory(list){
  try{ localStorage.setItem(PICK_HOLDERS_KEY, JSON.stringify(list.slice(0, 8))); }
  catch(e){}
}

function pickLinkRemember(name){
  name = String(name || '').trim();
  if(!name || name === PICK_LINK_DEFAULT) return;
  const list = pickLinkHistory().filter(x => x.name !== name);
  list.unshift({name: name, ts: Date.now()});
  pickLinkSaveHistory(list);
}

function pickLinkTime(ts){
  try{
    const d = new Date(ts);
    const p = n => String(n).padStart(2, '0');
    return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }catch(e){ return ''; }
}

function pickLinkRender(){
  const menu = document.getElementById('pickLinkMenu');
  const el = document.getElementById('pickLinkHolder');
  if(!menu || !el) return;
  const q = (el.value || '').trim().toLowerCase();
  // 输入框里还是自动填的默认名时，下拉直接展示全部历史，不拿默认名去过滤
  const qq = (q === String(PICK_LINK_DEFAULT || '').toLowerCase()) ? '' : q;
  const list = pickLinkHistory().filter(x => !qq || x.name.toLowerCase().indexOf(qq) >= 0);
  if(!list.length){ menu.style.display = 'none'; return; }
  menu.innerHTML = list.map(function(x){
    return '<div class="pm" data-name="' + esc(x.name)
      + '" onmousedown="pickLinkPick(this.dataset.name)">'
      + '<span>' + esc(x.name) + '</span><span class="pt">' + esc(pickLinkTime(x.ts)) + '</span></div>';
  }).join('');
  menu.style.display = 'block';
}

function pickLinkShow(){ pickLinkRender(); }
function pickLinkHide(){ const m = document.getElementById('pickLinkMenu'); if(m) m.style.display = 'none'; }
function pickLinkToggle(){
  const m = document.getElementById('pickLinkMenu');
  if(!m) return;
  if(m.style.display === 'block') pickLinkHide(); else pickLinkRender();
}
function pickLinkFilter(){ pickLinkRender(); }
function pickLinkPick(name){
  const el = document.getElementById('pickLinkHolder');
  if(el) el.value = name;
  // 选过的老名字不重复追加，只把它移到「最近用过」最上面
  if(name && name !== PICK_LINK_DEFAULT){
    const rest = pickLinkHistory().filter(x => x.name !== name);
    pickLinkSaveHistory([{name: name, ts: Date.now()}].concat(rest));
  }
  pickLinkHide();
}

function openPickLink(jobId, cardId){
  if(ROLE !== 'admin'){ toast('复制拍板链接要主口令'); return; }
  // 待拍板页每张卡传自己的 job/card；详情页不传，沿用当前详情的第一张卡
  const targetJob = jobId || OPEN_JOB_ID;
  const targetCard = cardId || ((OPEN_CARDS[0] && OPEN_CARDS[0].id) || '');
  PICK_LINK_CARD_ID = targetCard;
  PICK_LINK_DEFAULT = (targetJob || '任务') + '拍板1';
  document.getElementById('pickLinkHolder').value = PICK_LINK_DEFAULT;
  document.getElementById('pickLinkTtl').value = '60';
  document.getElementById('pickLinkUses').value = '1';
  document.getElementById('pickLinkBtn').disabled = false;
  document.getElementById('pickLinkBtn').textContent = '生成并复制';
  document.getElementById('pickLinkMask').classList.add('on');
  pickLinkHide();
  setTimeout(function(){ document.getElementById('pickLinkHolder').focus(); }, 30);
}

function closePickLink(){
  document.getElementById('pickLinkMask').classList.remove('on');
  pickLinkHide();
}

async function genPickLink(){
  const holder = (document.getElementById('pickLinkHolder').value || '').trim();
  if(!holder){ toast('先填「发给谁拍板」'); return; }
  if(holder.length > 40){ toast('名字别超过 40 个字'); return; }
  const ttl = parseInt(document.getElementById('pickLinkTtl').value, 10) || 60;
  const uses = parseInt(document.getElementById('pickLinkUses').value, 10);
  const btn = document.getElementById('pickLinkBtn');
  btn.disabled = true; btn.textContent = '生成中…';
  try{
    const tok = await api('/api/tokens', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({holder:holder, days:7})});
    const id = tok.item && tok.item.id;
    if(!id) throw new Error('没有拿到令牌 id');
    const d = await api('/api/tokens/' + encodeURIComponent(id) + '/link',
      {method:'POST', headers:{'Content-Type':'application/json'},
       body:JSON.stringify({uses:uses, minutes:ttl})});
    let url = d.url || '';
    // 带上卡片定位：对方打开直接落到待拍板页，不用再自己找是哪一条
    const targetCard = PICK_LINK_CARD_ID || ((OPEN_CARDS[0] && OPEN_CARDS[0].id) || '');
    if(targetCard){
      url += (url.indexOf('?') >= 0 ? '&' : '?') + 'card=' + encodeURIComponent(targetCard);
    }
    const copied = await copyToken(url, true);
    pickLinkRemember(holder);
    closePickLink();
    toast('已生成 ' + holder + ' 的拍板链接'
      + (d.expiresIn ? '（' + d.expiresIn + ' 分钟有效' : '')
      + (uses === 0 ? '、不限次数' : (uses === 1 ? '、只能用一次' : '、最多 ' + uses + ' 次'))
      + '）' + (copied ? '，已复制' : '，请手动复制'));
  }catch(e){
    toast('生成失败：' + e.message);
  }finally{
    btn.disabled = false; btn.textContent = '生成并复制';
  }
}

async function answerCard(cardId, choice, from){
  try{ const d = await api('/api/answer',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({card_id:cardId,answer:String(choice)})});
    // 选否定时接口会回 closed=true：任务已经收尾，没有跟进任务，别骗用户说"已排队"
    toast(d.closed ? (d.message || '已结束，不会再起一轮')
                   : '已回复，跟进任务 '+(d.job_id||'')+' 已排队（跑完会发结果通知）');
    delete CARD_DRAFTS[cardId];
    loadCards(); loadJobsTab();
    // 详情页里答完原地刷新，不关弹窗，能直接看到这一轮变成已回答、下一轮状态
    if(from === 'detail' && OPEN_JOB_ID) viewJob(OPEN_JOB_ID);
  }catch(e){ toast('回复失败：'+e.message); }
}

function answerKey(ev, cardId, prefix, from){
  // 输入框里按回车 = 点「回复」，不用再挪鼠标
  if(ev.key === 'Enter' && !ev.shiftKey){
    ev.preventDefault();
    answerText(cardId, prefix, from);
  }
}

function answerText(cardId, prefix, from){
  prefix = prefix || 'ans_';
  const el = document.getElementById(prefix+cardId);
  const v = el ? el.value.trim() : '';
  if(!v){ toast('请输入回复内容'); return; }
  answerCard(cardId, v, from || '');
}

function defaultRuleName(){
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return 'task-' + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate())
    + '-' + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds());
}

// ---- 跑完通知到会话：规则上存一个会话 id，内核发通知时顺手写进那条会话 ----
var NOTIFY_CHATS = null;
async function loadNotifyChats(wanted){
  const sel = document.getElementById('f_notifyChat');
  if(!sel) return;
  if(!NOTIFY_CHATS){
    try{
      const d = await api('/factory/api/chats');
      NOTIFY_CHATS = (d && d.chats) || [];
    }catch(e){ NOTIFY_CHATS = []; }
  }
  const rows = NOTIFY_CHATS.slice();
  // 配过的会话可能已经删了：把它单独列出来，别让保存悄悄把配置抹成「不通知」
  if(wanted && !rows.some(function(c){ return c.id === wanted; })){
    rows.unshift({id: wanted, title: '（已失效的会话 ' + wanted + '）'});
  }
  sel.innerHTML = '<option value="">不通知，只在这里看</option>' + rows.map(function(c){
    return '<option value="' + esc(c.id) + '">' + esc(c.title || c.id) + '</option>';
  }).join('');
  sel.value = wanted || '';
}

function openForm(rule){
  editingName = rule ? rule.name : null;
  document.getElementById('formTitle').textContent = rule ? '编辑自动化任务：'+rule.name : '新建自动化任务';
  document.getElementById('f_sugEntry').style.display = 'none';
  const w = (rule && rule.when) || {};
  document.getElementById('f_name').value = rule ? rule.name : defaultRuleName();
  document.getElementById('f_name').disabled = !!rule;
  document.getElementById('f_visibility').value = (rule && rule.visibility) || 'private';
  document.getElementById('f_cron').value = w.cron || '';
  document.getElementById('f_prompt').value = (rule && rule.prompt) || '';
  setAgentChoice((rule && rule.agent) || '');
  document.getElementById('f_cwd').value = (rule && rule.cwd) || (!rule ? rememberedCwd() : '');
  document.getElementById('f_agentType').value =
    (rule && (rule.agentType || rule.agent_type)) || '';
  syncAgentFields();
  document.getElementById('f_skill').value = (rule && rule.skill) || '';
  document.getElementById('f_parallel').value = (rule && rule.parallel) || 1;
  document.getElementById('f_retry').value = (rule && rule.retry) || 0;
  document.getElementById('f_requireEvidence').checked = !!(rule && rule.requireEvidence);
  // 这条规则改过重试/并发/证据要求就不是默认值了，默认把第 5 组展开，别让人以为没配
  document.getElementById('f_retryDelay').value = (rule && rule.retryDelay) || 60;
  document.getElementById('f_failLimit').value = (rule && rule.failLimit) || 0;
  document.getElementById('f_sources').value = (w.sources||[]).join(', ');
  // 老规则没有「模式」字段，按内容推断：有 cron=定时；订阅了 filewatch=文件变化；否则只手动
  const srcs = w.sources || [];
  // 新规则默认「只手动」：没有 cron 也不会因为空值卡在保存这一步；要定时再切过去。
  const mode = !rule ? 'manual'
    : (w.cron ? 'cron'
       : (srcs.indexOf('filewatch') >= 0 ? 'file'
          : (srcs.indexOf('http') >= 0 ? 'http' : (srcs.length ? 'cron' : 'manual'))));
  document.getElementById('f_httpTypes').value = (w.types || []).join(', ');
  document.getElementById('f_httpObjects').value = (w.objects || []).join(', ');
  updateCurlSample();
  setMode(mode);
  const ownDirs = (w.dirs || []);
  document.getElementById('f_ruleDirs').value = ownDirs.join('\n');

  document.getElementById('f_manual').checked = !!w.manual || mode !== 'cron';
  document.getElementById('formMask').classList.add('on');
  applyMode();
  previewCron();          // 打开就显示「接下来 5 次」，空 cron 显示提示
  scheduleCronDensity();  // 已有 cron 时，直接看这个时段挤不挤
  if(rule && ROLE === 'admin') loadSugEntry(rule.name);
  loadAttachments();      // 附件按磁盘实况列，编辑表单直接看到工作目录里有什么
  loadNotifyChats((rule && (rule.notifyChat || rule.notify_chat)) || '');
}

function clearCronSuggest(){
  if(cronDensityTimer){ clearTimeout(cronDensityTimer); cronDensityTimer = null; }
  const hint = document.getElementById('f_cronSuggest');
  if(hint){ hint.textContent = ''; }
}

function scheduleCronDensity(){
  if(cronDensityTimer) clearTimeout(cronDensityTimer);
  cronDensityTimer = setTimeout(function(){ inspectCronDensity(); }, 600);
}

function showCronDensity(d){
  const hint = document.getElementById('f_cronSuggest');
  if(!hint) return;
  if(!d || !d.ok){
    hint.textContent = (d && d.error) || '没拿到这个时段的统计。下一步：检查 cron 表达式后再看一次。';
    hint.style.color = '#b42318';
    return;
  }
  const nearRuns = Number(d.near_runs || 0);
  const exactRuns = Number(d.exact_runs || 0);
  const existing = Number(d.existing || 0);
  const busiest = d.busiest;
  const lines = (d.occurrences || []).slice(0, 3).map(function(x){
    const at = String(x.at || '').slice(0, 16).replace('T', ' ').slice(5);
    return at + ' ' + (x.near_count ? x.near_count + ' 个' : '空');
  });
  let html = '<div class="cron-density"><div>未来 5 次：<b>' + nearRuns + '</b> 次前后 30 分钟已有任务'
    + (exactRuns ? '，同一分钟 <b>' + exactRuns + '</b> 次' : '') + '</div>'
    + '<div>已有定时任务 <b>' + existing + '</b> 个';
  if(busiest){
    const at = String(busiest.at || '').slice(0, 16).replace('T', ' ').slice(5);
    const names = (busiest.near || []).slice(0, 4).map(esc).join('、');
    html += ' · 最挤 ' + esc(at) + '（' + Number(busiest.near_count || 0) + ' 个'
      + (names ? '：' + names : '') + '）';
  }
  html += '</div>';
  if(lines.length) html += '<div>接下来：' + esc(lines.join(' · ')) + '</div>';
  html += '<div class="muted">只按开始时间统计，不含每个任务实际跑多久。</div></div>';
  hint.innerHTML = html;
  hint.style.color = '';
}

async function inspectCronDensity(){
  const hint = document.getElementById('f_cronSuggest');
  const btn = document.getElementById('f_cronSuggestBtn');
  const input = document.getElementById('f_cron');
  const expr = input ? input.value.trim() : '';
  if(!expr){
    // 留空时不写提示：上面那行「还没填 cron」已经在说了，不重复第二句
    if(hint){ hint.textContent = ''; }
    return;
  }
  const seq = ++cronDensitySeq;
  if(btn){ btn.disabled = true; btn.textContent = '正在数…'; }
  if(hint){ hint.textContent = '正在看现有定时任务…'; hint.style.color = '#94a3b8'; }
  try{
    const d = await api('/api/cron/density?cron=' + encodeURIComponent(expr)
      + (editingName ? '&exclude=' + encodeURIComponent(editingName) : ''));
    if(seq !== cronDensitySeq) return;
    showCronDensity(d);
  }catch(e){
    if(seq !== cronDensitySeq) return;
    if(hint){ hint.textContent = '没拿到这个时段的统计：' + e.message; hint.style.color = '#b42318'; }
  }finally{
    if(seq === cronDensitySeq && btn){ btn.disabled = false; btn.textContent = '查看时段任务数'; }
  }
}

// 兼容旧调用点：不再自动改用户的 cron，只查看当前这个时段挤不挤。
function suggestCron(){ return inspectCronDensity(); }

function curlSample(){
  const url = (document.getElementById('f_httpUrl').value || '').trim()
    || (location.origin + '/v1/events');
  const types = document.getElementById('f_httpTypes').value.split(',').map(x=>x.trim()).filter(Boolean);
  const objs  = document.getElementById('f_httpObjects').value.split(',').map(x=>x.trim()).filter(Boolean);
  const type = types[0] || 'ci.build.failed';
  // 通配的对象值只是范围，示例里换成具体名字更直观
  const obj = (objs[0] || 'repo-1').replace(/\*+$/,'') || 'repo-1';
  return 'curl -X POST ' + url + ' \\\n'
    + '  -H "Authorization: Bearer <临时令牌>" \\\n'
    + '  -H "Content-Type: application/json" \\\n'
    + '  -d \'{"type":"' + type + '","object":"' + obj + '",'
    + '"data":{"commit":"abc123","url":"https://ci.example.com/build/1"}}\'';
}

function updateCurlSample(){
  const el = document.getElementById('f_curl');
  if(el) el.textContent = curlSample();
}

function copyCurl(){
  const text = document.getElementById('f_curl').textContent;
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(()=>toast('curl 样例已复制'),
      ()=>toast('复制失败，手动选中复制'));
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text; document.body.appendChild(ta); ta.select();
  try{ document.execCommand('copy'); toast('curl 样例已复制'); }
  catch(e){ toast('复制失败，手动选中复制'); }
  document.body.removeChild(ta);
}

function closeForm(){
  document.getElementById('formMask').classList.remove('on');
  const list = document.getElementById('f_attachList');  if(list) list.innerHTML = '';      // 下次打开重新按磁盘列，不留上一条规则的附件
  const hint = document.getElementById('f_attachHint');
  if(hint) hint.textContent = '没有附件';
}

/* ---------- 规则表单：Agent 下拉 + 按 Agent 类型显示字段 ---------- */
let agentAdapters = {};
const tA = function(zh, en){ return window.t ? window.t(zh, en) : zh; };

async function loadAgentChoices(){
  const sel = document.getElementById('f_agent');
  if(!sel) return;
  try{
    const d = await api('/api/about');
    agentAdapters = d.agentAdapters || {};
    const keep = sel.value;
    sel.innerHTML = '<option value="">' + tA('默认（第一个可用 Agent）', 'Default (first available agent)') + '</option>'
      + (d.agents || []).map(function(n){
          const a = agentAdapters[n];
          const suffix = (a && a !== n) ? ' · ' + a : '';
          return '<option value="' + esc(n) + '">' + esc(n) + esc(suffix) + '</option>';
        }).join('');
    if(keep) setAgentChoice(keep);
  }catch(e){ /* 拿不到就只留「默认」，不挡着建规则 */ }
}

// 选中的 Agent 可能已经不在配置里（老规则），先补一个同名选项再选中，别把值丢掉
function setAgentChoice(name){
  const sel = document.getElementById('f_agent');
  if(!sel) return;
  if(name && !Array.prototype.some.call(sel.options, function(o){ return o.value === name; })){
    const opt = document.createElement('option');
    opt.value = name; opt.textContent = name + tA('（已不在配置里）', ' (not configured)');
    sel.appendChild(opt);
  }
  sel.value = name || '';
  syncAgentFields();
}

// iCode 角色只有选 icode 类型的 Agent 才有意义，其它 Agent 不显示这个字段
function syncAgentFields(){
  const sel = document.getElementById('f_agent');
  const field = document.getElementById('f_agentTypeField');
  if(!sel || !field) return;
  const isIcode = (agentAdapters[sel.value] === 'icode');
  field.style.display = isIcode ? '' : 'none';
  if(!isIcode){
    const t = document.getElementById('f_agentType');
    if(t) t.value = '';
  }
}

document.addEventListener('DOMContentLoaded', function(){ loadAgentChoices(); });


/* 「更多」菜单：点菜单项后收起；点页面其他地方也收起 */
document.addEventListener('click', function(e){
  const menu = e.target.closest && e.target.closest('.opsmenu');
  document.querySelectorAll('.opsmenu[open]').forEach(function(d){ if(d !== menu) d.open = false; });
  if(menu && e.target.closest('.opsmenu-pop button')) menu.open = false;
});
