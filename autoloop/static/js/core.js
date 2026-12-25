// 全局工具、API、登录与访问管理：从原 index.html 拆分，保持原始执行顺序
const DEFAULT_CWD = (window.__DEFAULT_CWD || '');
const PAGE_INFO = {
  overview: ['概览', ''],
  goals:    ['目标定义', ''],
  workbench:['目标', ''],
  rules:    ['自动化', ''],
  jobs:     ['执行记录', ''],
  cards:    ['待拍板', ''],
  mock:     ['Mock 请求', ''],
  settings: ['系统管理', ''],
  tokens:   ['系统管理', ''],
  visits:   ['访客记录', '']
};
let editingName = null;
let ruleCache = {};
let cfgCache = null;
// 主口令 = admin（能改参数、发令牌、建/停任务）；临时令牌 = guest（只看和回答拍板）
let ROLE = 'admin';
let HOLDER = '';
let HOLDER_ROLE = '';
const ROLE_LABEL = {admin:'管理员', operator:'执行者', reviewer:'验收人', viewer:'只读', guest:'访客'};

// 右上角身份徽标：图标 + 角色，访客再带上持有人名
const ICON_ADMIN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">'
  + '<path d="M12 3l7 3v6c0 4.2-2.9 7.6-7 9-4.1-1.4-7-4.8-7-9V6z"/></svg>';
const ICON_GUEST = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">'
  + '<circle cx="12" cy="8" r="3.6"/><path d="M4.5 20c1.4-3.6 4.2-5.4 7.5-5.4s6.1 1.8 7.5 5.4"/></svg>';
const ICON_NONE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">'
  + '<path d="M12 3l7 3v6c0 4.2-2.9 7.6-7 9-4.1-1.4-7-4.8-7-9V6z"/><path d="M9 12l6 0"/></svg>';

function setWho(role, holder){
  const box = document.getElementById('whoBadge');
  if(!box) return;
  const ic = document.getElementById('whoIc');
  const tx = document.getElementById('whoTx');
  const r = role || 'admin';
  box.classList.remove('guest', 'none');
  if(r === 'admin'){
    ic.innerHTML = ICON_ADMIN;
    tx.textContent = '管理员 · ' + (holder || '主口令');
    box.title = '当前身份：管理员（主口令 / 本机会话）';
  } else if(r === 'guest'){
    box.classList.add('guest');
    ic.innerHTML = ICON_GUEST;
    tx.textContent = '访客' + (holder ? ' · ' + holder : '');
    box.title = '当前身份：临时访客' + (holder ? '（持有人 ' + holder + '）' : '')
      + '，只能查看和回答拍板';
  } else if(ROLE_LABEL[r]){
    box.classList.add('guest');
    ic.innerHTML = ICON_GUEST;
    tx.textContent = ROLE_LABEL[r] + (holder ? ' · ' + holder : '');
    box.title = '当前身份：' + ROLE_LABEL[r] + (holder ? '（' + holder + '）' : '');
  } else {
    box.classList.add('none');
    ic.innerHTML = ICON_NONE;
    tx.textContent = '未登录';
    box.title = '当前身份：未认证';
  }
}

async function doLogout(){
  try{ await fetch('/logout', {method:'POST', credentials:'same-origin'}); }
  catch(e){}
  location.href = '/login';
}

function setRole(role){
  ROLE = role || 'admin';
  document.body.classList.toggle('guest', ROLE !== 'admin');
  const cur = document.querySelector('.nav.on');
  if(ROLE !== 'admin'){
    // 停在管理员页面时（比如刷新前就在那页）退回概览
    if(cur && (cur.dataset.panel === 'settings' || cur.dataset.panel === 'tokens'))
      switchPanel('overview');
  }
}

// 成功/中性提示：右下角短暂显示；错误提示：顶部常驻，必须手动关闭。
// 调用点大多还是 toast('xxx失败：...')，这里按文案兜底识别，避免漏改几百处。
function rememberedCwd(){
  try{ return localStorage.getItem('autoloop:last_cwd') || ''; }catch(e){ return ''; }
}
function rememberCwd(path){
  const v = String(path || '').trim();
  if(!v) return;
  try{ localStorage.setItem('autoloop:last_cwd', v); }catch(e){ /* 隐私模式忽略 */ }
}

function toast(msg, kind){
  const text=String(msg==null?'':msg);
  const isError = kind === 'error' || (kind !== 'success' && (
    /失败|错误|未通过|不能|无法|缺少|请先|先填|先写|要填|必须|没有|不存在|未配置|未绑定|冲突|非法|拒绝|无权限|要主口令/.test(text)
  ));
  if(isError){ showErrorToast(text); return; }
  const t=document.getElementById('toast');t.textContent=text;t.classList.add('on');
  clearTimeout(toast._timer);
  toast._timer=setTimeout(()=>t.classList.remove('on'),2200);
}
function showErrorToast(msg){
  const box=document.getElementById('errToast');
  const body=document.getElementById('errToastBody');
  if(!box || !body) return;
  body.textContent=String(msg==null?'':msg);
  box.classList.add('on');
}
function closeErrorToast(){
  const box=document.getElementById('errToast');
  if(box) box.classList.remove('on');
}
function copyErrorToast(){
  const body=document.getElementById('errToastBody');
  const text=body ? body.textContent : '';
  if(!text) return;
  const done=()=>toast('错误信息已复制', 'success');
  const fail=()=>toast('复制失败，请手动选中文本', 'error');
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(text).then(done, fail);
  } else {
    try{
      const ta=document.createElement('textarea'); ta.value=text; document.body.appendChild(ta);
      ta.select(); document.execCommand('copy'); document.body.removeChild(ta); done();
    }catch(e){ fail(); }
  }
}

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

// Agent 回复里写的链接让它在页面上也能点（先转义再包 <a>，只认 http(s)）
// 中文、全角标点都算边界：以前 [^\s<>）)】\]，。；] 会把后面那串中文吞进 href，点开打不开
function linkify(s){
  return esc(s).replace(/(https?:\/\/[^\s<>()（）"'，。、；：！？《》「」【】\u4e00-\u9fff\u3000-\u303f\uff00-\uffef\u2026]+)/g, function(m){
    const url = m.replace(/[.,;:!?'"”’]+$/, '');
    if(!url || url === 'http://' || url === 'https://') return m;
    const tail = m.slice(url.length);
    return '<a href="'+url+'" target="_blank" rel="noopener noreferrer">'+url+'</a>'+tail;
  });
}

function switchPanel(name){
  if(false){ location.href = '/v3/'; return; }
  // 「更多」菜单打开时是挂在 body 上的，切页签不点它就不关，会孤零零留在屏幕上
  if(window.__closePopMenus) window.__closePopMenus();
  // 管理员页面：临时令牌连切都切不过来（后端也会 403）
  if(ROLE !== 'admin' && (name === 'settings' || name === 'tokens')){
    toast('这一页要主口令：临时令牌只能查看任务和回答拍板');
    return;
  }
  // 页内按钮切换（如「处理待拍板」）也要同步地址栏，刷新或复制链接才不会回到旧页
  try{
    const url = new URL(location.href);
    if(name === 'overview') url.searchParams.delete('panel');
    else url.searchParams.set('panel', name);
    history.replaceState(null, '', url.pathname + url.search + url.hash);
  }catch(e){}
  const inAuto = (name === 'rules' || name === 'jobs' || name === 'cards');
  const navKey = (name === 'cards') ? 'rules' : name;
  document.querySelectorAll('.nav').forEach(n=>n.classList.toggle('on', n.dataset.panel===navKey));
  const autoBar = document.getElementById('autoTabs');
  if(autoBar){
    autoBar.style.display = inAuto ? '' : 'none';
    autoBar.querySelectorAll('.autotab').forEach(b=>b.classList.toggle('on', b.dataset.panel===name));
  }
  const crumb = document.getElementById('crumbNow');
  if(crumb){
    const CRUMB = {overview:'工作台', rules:'自动化 / 任务规则', jobs:'自动化 / 执行记录', cards:'自动化 / 待拍板', settings:'系统 / 系统参数', tokens:'系统 / 访问令牌', mock:'Mock 请求'};
    crumb.textContent = CRUMB[name] || (PAGE_INFO[name] && PAGE_INFO[name][0]) || '工作台';
  }
  document.querySelectorAll('.panel').forEach(p=>p.classList.remove('on'));
  const p = document.getElementById('panel-'+name);
  if(p) p.classList.add('on');
  const info = PAGE_INFO[name] || ['', ''];
  document.getElementById('pageTitle').textContent = info[0];
  const sub = document.getElementById('pageSub');
  sub.textContent = info[1];
  sub.style.display = info[1] ? '' : 'none';
  const foot = document.getElementById('pageFoot');
  if(foot) foot.style.display = (false) ? 'none' : '';
  if(name==='rules'){ loadRules(); }
  if(name==='jobs') loadJobsTab();
  if(name==='cards'){ if(typeof switchCardsTab === 'function') switchCardsTab('pending'); else loadCards(); }
  // 直接打开「自动化任务」下的页签时，概览的 loadOverview 不会跑，
  // 侧边栏的规则数就永远停在模板里的 0；这里补一次状态刷新。
  if(name !== 'overview' && typeof loadState === 'function') loadState();
  if(name==='mock') loadMockRequests();
  if(name==='overview') loadOverview();
  if(name==='settings') loadConfig();
  if(name==='tokens') loadTokens();
}
function switchTab(el){
  switchPanel(el.dataset.panel);
}
// 顶栏全局搜索：先看有没有匹配的规则名，再看有没有匹配的执行编号/规则名，
// 两边都按「包含」算，别再拿整串去精确比对（那样基本永远是 0 条）。
async function globalSearch(q){
  q = String(q || '').trim();
  if(!q) return;
  const low = q.toLowerCase();
  let rules = [];
  try{
    const d = await api('/api/rules');
    rules = (d.rules || []).filter(function(r){
      return String(r.name || '').toLowerCase().indexOf(low) >= 0;
    });
  }catch(e){}
  let jobHits = 0;
  try{
    const d = await api('/api/jobs?q=' + encodeURIComponent(q) + '&size=1');
    // 注意用 matched：total 是「当前身份可见的全部任务数」，不看 q，
    // 拿它判断会把每次搜索都当成「执行记录里有」，于是永远落不到规则页。
    jobHits = Number(d.matched || 0);
  }catch(e){}
  // 执行记录里有就直接给记录；只有规则命中就落规则页；都没有也给个明说没搜到的空态
  if(jobHits > 0 || !rules.length){
    switchPanel('jobs');
    setTimeout(function(){
      const f = document.getElementById('jobRuleFilter');
      if(f){ f.value = q; jobFilterChanged(); }
    }, 0);
    return;
  }
  switchPanel('rules');
  setTimeout(function(){
    const f = document.getElementById('ruleNameFilter');
    if(f){ f.value = q; ruleFilterChanged(); }
  }, 0);
}
// 刷新当前面板；保存、删除后和页面“刷新”按钮共用。
function refreshAll(btn){
  if(btn) btn.disabled = true;
  try{
    const cur = document.querySelector('.menu .nav.on');
    switchPanel(cur && cur.dataset.panel ? cur.dataset.panel : 'overview');
  }finally{
    if(btn) setTimeout(()=>{ btn.disabled = false; }, 350);
  }
}

// ---------- 访问令牌 ----------
function tokState(it){
  if(it.status === 'revoked') return '<span class="tag dead">已失效</span>';
  if(it.status === 'expired') return '<span class="tag dead">已过期</span>';
  if(it.leftDays === null || it.leftDays === undefined)
    return '<span class="tag ok">永久</span>';
  return '<span class="tag '+(it.leftDays <= 3 ? 'warn' : 'ok')+'">剩 '+it.leftDays+' 天</span>';
}

async function loadTokens(){
  if(ROLE !== 'admin') return;
  const box = document.getElementById('tokBox');
  if(!box) return;
  try{
    const d = await api('/api/tokens');
    const items = d.items || [];
    if(!items.length){
      box.innerHTML = '<div class="empty">还没有发出过令牌。上面填个持有人、选有效期，点「生成」。</div>';
      return;
    }
    box.innerHTML = '<table class="toktable"><thead><tr>'
      + '<th>持有人</th><th>令牌</th><th>有效期至</th><th>状态</th><th>操作</th>'
      + '</tr></thead><tbody>'
      + items.map(it => '<tr>'
          + '<td>'+esc(it.holder)+'</td>'
          + '<td class="tk"><span class="tkval" title="只存哈希，明文只有生成时的那一次">'
          + esc((it.tokenHint || '') + '…')+'</span>'
          + '<span class="set-hint" style="margin:0">（前 8 位）</span></td>'
          + '<td>'+esc(it.expiresAt ? it.expiresAt.slice(0, 10) : '永久')+'</td>'
          + '<td>'+tokState(it)+'</td>'
          + '<td>'+(it.status === 'revoked'
              ? '<span class="set-hint" style="margin:0">—</span>'
              : '<span class="tkops">'
                + '<button class="btn sm" onclick="renewToken(\''+esc(it.id)+'\', \''+esc(it.expiresAt||'')+'\')">续期</button>'
                + (it.status === 'active'
                    ? '<button class="btn sm" data-h="'+esc(it.holder)+'" onclick="linkToken(\''+esc(it.id)+'\', this.getAttribute(\'data-h\'), 1, 5)">邀请链接</button>'
                      + '<button class="btn sm" data-h="'+esc(it.holder)+'" onclick="linkToken(\''+esc(it.id)+'\', this.getAttribute(\'data-h\'), 0, 30)">多人链接</button>'
                      + '<button class="btn sm danger" onclick="revokeToken(\''+esc(it.id)+'\')">置失效</button>'
                    : '')
                + '</span>')
          + '</td></tr>').join('')
      + '</tbody></table>';
  }catch(e){
    box.innerHTML = '<div class="empty">读取失败：'+esc(e.message)+'</div>';
  }
}

// ---------- 访客记录 ----------
function visTag(rec){
  if(rec.ok) return '<span class="tag ok">进来了</span>';
  return '<span class="tag dead">被拒</span>';
}

async function loadVisits(){
  if(ROLE !== 'admin') return;
  const box = document.getElementById('visBox');
  const kpi = document.getElementById('visKpi');
  if(!box) return;
  const days = (document.getElementById('visDays') || {}).value || '7';
  try{
    const d = await api('/api/visits?days=' + encodeURIComponent(days) + '&size=300');
    const s = d.summary || {};
    if(kpi) kpi.innerHTML =
      '<div class="kpi"><span>访客访问次数</span><b>' + (s.visits || 0) + '</b>'
        + '<em>近 ' + esc(String(days)) + ' 天</em></div>'
    + '<div class="kpi"><span>来过的访客</span><b>' + (s.people || 0) + '</b>'
        + '<em>按持有人去重</em></div>'
    + '<div class="kpi' + (s.failed ? ' warn' : '') + '"><span>被拒次数</span><b>'
        + (s.failed || 0) + '</b><em>口令错 / 链接失效</em></div>';
    // 管理员自己的登录不占篇幅，这里只留访客与被拒的尝试
    const items = (d.items || []).filter(r => r.role !== 'admin');
    if(!items.length){
      box.innerHTML = '<div class="empty">这 ' + esc(String(days))
        + ' 天里还没有访客进来过。</div>';
      return;
    }
    box.innerHTML = '<table class="toktable"><thead><tr>'
      + '<th>时间</th><th>身份</th><th>持有人</th><th>来源</th><th>IP</th><th>结果</th>'
      + '</tr></thead><tbody>'
      + items.map(r => '<tr>'
          + '<td>' + esc(r.ts || '') + '</td>'
          + '<td>' + (r.role === 'guest' ? '访客' : '未认证') + '</td>'
          + '<td>' + esc(r.holder || '—') + '</td>'
          + '<td>' + esc(r.how || '—') + '</td>'
          + '<td class="tk"><span class="tkval">' + esc(r.ip || '—') + '</span></td>'
          + '<td>' + visTag(r) + '</td>'
          + '</tr>').join('')
      + '</tbody></table>';
  }catch(e){
    box.innerHTML = '<div class="empty">读取失败：' + esc(e.message) + '</div>';
  }
}

async function clearVisits(){
  if(!confirm('清空访客记录？历史一起删掉，不可恢复。')) return;
  try{
    await api('/api/visits/clear', {method:'POST'});
    toast('访客记录已清空');
    loadVisits();
  }catch(e){ toast('清空失败：' + e.message); }
}

async function copyToken(text, silent){
  try{ await navigator.clipboard.writeText(text); if(!silent) toast('已复制'); return true; }
  catch(e){
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    let ok = false;
    try{ document.execCommand('copy'); ok = true; }catch(_){ ok = false; }
    document.body.removeChild(ta);
    if(!silent) toast(ok ? '已复制' : '复制失败，手动选中');
    return ok;
  }
}

async function createToken(){
  const holder = (document.getElementById('tokHolder').value || '').trim();
  if(!holder){ toast('先填持有人'); return; }
  const days = parseInt(document.getElementById('tokDays').value, 10) || 0;
  try{
    const d = await api('/api/tokens', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({holder:holder, days:days})});
    document.getElementById('tokNewValue').textContent = d.token;
    document.getElementById('tokNew').hidden = false;
    document.getElementById('tokHolder').value = '';
    toast('已生成');
    loadTokens();
  }catch(e){ toast('生成失败：'+e.message); }
}

async function renewToken(id, expiresAt){
  // 续期天数直接取上面「有效期」下拉的值（0 = 永久），不弹窗：自动化点一下就行
  const days = parseInt(document.getElementById('tokDays').value, 10) || 0;
  const cur = expiresAt ? expiresAt.slice(0, 10) : '永久';
  if(!confirm('把这条令牌从现在起续 ' + (days ? days + ' 天' : '成永久')
              + '？\n当前有效期至：' + cur)) return;
  try{
    const d = await api('/api/tokens/'+encodeURIComponent(id)+'/renew',
                        {method:'POST', headers:{'Content-Type':'application/json'},
                         body:JSON.stringify({days:days})});
    toast(d.message || '已续期');
    loadTokens();
  }catch(e){ toast('续期失败：'+e.message); }
}

async function linkToken(id, holder, uses, minutes){
  // 邀请链接：URL 里是邀请码（不是令牌本体）。
  // uses=1 单人一次；uses=0 有效期内不限次数（发群里用）。令牌一置失效全部踢出。
  const u = (uses === undefined) ? 1 : uses;
  const m = (minutes === undefined) ? 5 : minutes;
  try{
    const d = await api('/api/tokens/'+encodeURIComponent(id)+'/link',
                        {method:'POST', headers:{'Content-Type':'application/json'},
                         body:JSON.stringify({uses:u, minutes:m})});
    const box = document.getElementById('tokNew');
    document.getElementById('tokNewValue').textContent = d.url;
    box.hidden = false;
    const ok = await copyToken(d.url, true);
    toast('已生成 '+holder+' 的' + (d.uses === 0 ? '多人链接' : '邀请链接')
          + '（' + d.expiresIn + ' 分钟、'
          + (d.uses === 0 ? '不限次数' : (d.uses === 1 ? '只能用一次' : '最多 ' + d.uses + ' 人'))
          + '）' + (ok ? '，已复制' : '，请手动复制'));
  }catch(e){ toast('生成链接失败：'+e.message); }
}

async function revokeToken(id){
  if(!confirm('把这条令牌置为失效？对方会立刻被踢出登录，恢复只能重新生成。')) return;
  try{
    await api('/api/tokens/'+encodeURIComponent(id)+'/revoke', {method:'POST'});
    toast('已置失效，立即生效');
    loadTokens();
  }catch(e){ toast('操作失败：'+e.message); }
}

const AGENT_CALL_RULES = [
  [/^\/api\/goals\/drafts$/, 'Agent 正在生成目标草稿'],
  [/^\/api\/goals\/drafts\/[^/]+\/turn$/, 'Agent 正在更新目标草稿'],
  [/^\/api\/goals\/drafts\/[^/]+\/suggest-deliverables$/, 'Agent 正在建议交付物'],
  [/^\/api\/goals\/assist$/, 'Agent 正在补全目标建议'],
  [/^\/api\/goals\/polish$/, 'Agent 正在改写这段文字'],
  [/^\/api\/goals\/[^/]+\/plan$/, 'Agent 正在拆解执行步骤'],
  [/^\/api\/rules\/[^/]+\/prompt-merge$/, 'Agent 正在整合提示词'],
  [/^\/api\/prompt\/optimize$/, 'Agent 正在优化提示词'],
  [/^\/api\/answer$/, 'Agent 正在处理这个回答'],
  [/^\/api\/workbench\/approve$/, 'Agent 正在执行并回读结果'],
  [/^\/api\/goals\/[^/]+\/confirm$/, 'Agent 正在启动执行'],
  [/^\/api\/goals\/[^/]+\/pause$/, 'Agent 正在停止当前任务'],
  [/^\/api\/goals\/[^/]+\/resume$/, 'Agent 正在恢复执行'],
  [/^\/api\/goals\/[^/]+\/recheck$/, 'Agent 正在重新排队'],
  [/^\/api\/rules\/[^/]+\/try$/, 'Agent 任务已提交，正在排队'],
  [/^\/api\/rules\/[^/]+\/makeup$/, 'Agent 补跑任务已提交，正在排队'],
  [/^\/api\/jobs\/[^/]+\/stop$/, 'Agent 正在停止任务'],
];
let agentBusyCount = 0;
let agentBusyStarted = 0;
let agentBusyTimer = null;
let agentBusyHideTimer = null;

function agentCallLabel(url, opt){
  const method = String((opt && opt.method) || 'GET').toUpperCase();
  if(method === 'GET' || method === 'HEAD') return '';
  const path = String(url || '').split('?')[0];
  for(const [re, label] of AGENT_CALL_RULES){
    if(re.test(path)) return label;
  }
  return '';
}

function agentBusyStart(label){
  agentBusyCount += 1;
  if(agentBusyHideTimer){ clearTimeout(agentBusyHideTimer); agentBusyHideTimer = null; }
  if(agentBusyCount > 1) return;
  agentBusyStarted = Date.now();
  const box = document.getElementById('agentBusy');
  const text = document.getElementById('agentBusyText');
  const elapsed = document.getElementById('agentBusyElapsed');
  if(box) box.hidden = false;
  if(text) text.textContent = label || 'Agent 正在处理…';
  if(elapsed) elapsed.textContent = '';
  if(agentBusyTimer) clearInterval(agentBusyTimer);
  agentBusyTimer = setInterval(()=>{
    const sec = Math.max(1, Math.round((Date.now() - agentBusyStarted) / 1000));
    if(elapsed) elapsed.textContent = sec + 's';
  }, 1000);
}

function agentBusyEnd(){
  agentBusyCount = Math.max(0, agentBusyCount - 1);
  if(agentBusyCount > 0) return;
  if(agentBusyTimer){ clearInterval(agentBusyTimer); agentBusyTimer = null; }
  const hide = () => {
    if(agentBusyCount > 0) return;
    const box = document.getElementById('agentBusy');
    if(box) box.hidden = true;
    agentBusyHideTimer = null;
  };
  if(agentBusyHideTimer) clearTimeout(agentBusyHideTimer);
  // 本地接口可能 10ms 就回来；至少让这条提示露一次脸，否则等于没反馈。
  agentBusyHideTimer = setTimeout(hide, Math.max(0, 420 - (Date.now() - agentBusyStarted)));
}

let btnBusySeq = 0;
function btnBusy(btn, text, minMs){
  if(!btn){ return function(){}; }
  const old = btn.innerHTML;
  const token = String(++btnBusySeq);
  const started = Date.now();
  btn.dataset.busyToken = token;
  btn.classList.add('loading');
  btn.disabled = true;
  if(text !== undefined) btn.textContent = text;
  return function(immediate){
    const finish = () => {
      if(btn.dataset.busyToken !== token) return;
      delete btn.dataset.busyToken;
      btn.classList.remove('loading');
      btn.disabled = false;
      btn.innerHTML = old;
    };
    if(immediate){ finish(); return; }
    // 本地请求可能 5ms 就回来；至少让用户看见一次转圈，不然等于没反馈。
    setTimeout(finish, Math.max(0, Number(minMs || 350) - (Date.now() - started)));
  };
}

async function api(url, opt){
  const agentLabel = agentCallLabel(url, opt);
  const path = String(url || '').split('?')[0];
  const control = /^\/api\/jobs\/[^/]+\/stop$/.test(path) || /^\/api\/goals\/[^/]+\/pause$/.test(path);
  if(agentLabel && agentBusyCount > 0 && !control && !(opt && opt.allowWhileAgentBusy)){
    const msg = '上一个 Agent 请求还没回来；等它结束再试，别重复触发';
    if(typeof toast === 'function') toast(msg);
    throw new Error(msg);
  }
  if(agentLabel) agentBusyStart(agentLabel);
  try{
    const r = await fetch(url, opt);
    let data = {};
    try{ data = await r.json(); }catch(e){}
    if(data === null || data === undefined) data = {};
    if(!r.ok){ throw new Error((data && data.error) || ('HTTP '+r.status)); }
    return data;
  }finally{
    if(agentLabel) agentBusyEnd();
  }
}

window.addEventListener('beforeunload', function(e){
  // 目标草稿的回合已经放到后台，关页/刷新安全；其它一次性 Agent 请求还在等结果，先提醒。
  if(agentBusyCount > 0 && typeof gdTurnBusy !== 'undefined' && !gdTurnBusy){
    e.preventDefault();
    e.returnValue = 'Agent 还在处理，现在刷新会丢掉这次结果';
    return e.returnValue;
  }
});

async function apiAgentAsync(url, opt){
  // 先让后端受理成 op，再轮询结果；HTTP 不再被 Agent 一直占着。
  const label = agentCallLabel(url, opt) || 'Agent 正在处理…';
  const o = Object.assign({}, opt || {});
  o.headers = Object.assign({}, (opt && opt.headers) || {}, {'X-Agent-Async': '1'});
  agentBusyStart(label);
  try{
    const d = await api(url, o);
    if(!d || !d.op_id) return d;
    while(true){
      let r;
      try{ r = await api('/api/agent-ops/' + encodeURIComponent(d.op_id)); }
      catch(e){ await new Promise(res => setTimeout(res, 1600)); continue; }
      const op = r.op || {};
      if(op.state === 'done') return op.result || {};
      if(op.state === 'failed') throw new Error(op.error || 'Agent 处理失败');
      await new Promise(res => setTimeout(res, 1200));
    }
  }finally{
    agentBusyEnd();
  }
}

function statusTag(s, stopConfirmed){
  const m = {queued:'gray',running:'orange',waiting:'orange',done:'green',failed:'red',cancelled:'gray'};
  const cn = {queued:'排队',running:'运行中',waiting:'等拍板',done:'完成',failed:'失败',cancelled:'已停止'};
  if(s === 'cancelled' && stopConfirmed === false)
    return '<span class="tag red" title="终止信号已发出，但未能确认进程组退出">已停止（未确认）</span>';
  return '<span class="tag '+(m[s]||'gray')+'">'+(cn[s]||esc(s))+'</span>';
}

// 触发方式：手动（我点的试跑/答题）还是自动（定时到点、文件变化、外部事件、复查）
function triggerTag(j){
  if(j.trigger === 'manual')
    return '<span class="tag orange" title="'+esc(j.origin_label||'手动触发')+'">手动</span>';
  return '<span class="tag blue" title="'+esc(j.origin_label||'自动触发')+'">自动</span>';
}

// 执行记录上的手动干预：重跑 / 标完成 / 标失败
function jobOps(j){
  const busy = (j.status === 'queued' || j.status === 'running');
  // 排队/运行中只禁用「重跑」（没意义），「标完成/标失败」必须能用——
  // Agent 卡死或服务异常时，用户得能在页面上强制收尾，否则只能干等。
  const dis = (act) => (busy && act === 'requeue')
    ? ' disabled style="opacity:.45;cursor:not-allowed"' : '';
  const btn = (act, label, cls) => '<button class="btn sm '+cls+'"'+dis(act)
    + ' data-job="'+esc(j.id)+'" data-act="'+act+'" data-status="'+esc(j.status)+'"'
    + ' onclick="jobAct(this)">'+label+'</button>';
  // 只有还在队列里/在跑/等拍板的任务能停；已经结束的没有停止按钮
  const canStop = (j.status === 'queued' || j.status === 'running' || j.status === 'waiting');
  return '<td style="white-space:nowrap" class="admin-only">'
    + (canStop ? btn('stop', '停止', 'danger') + ' ' : '')
    + btn('requeue', '重跑', '') + ' '
    + btn('done', '标完成', '') + ' '
    + btn('failed', '标失败', 'danger') + ' '
    // 导出是只读操作，任何状态都能导（失败的记录里失败原因也在里面）
    + '<a class="btn sm" style="text-decoration:none;display:inline-block" '
    + 'href="/api/jobs/'+encodeURIComponent(j.id)+'/export.md" download '
    + 'title="导出这一轮的 Agent 响应（Markdown）">导出 MD</a>'
    + '</td>';
}

// 手动停止：排队的立刻收尾，运行中的后端终止子进程（页面不等）
async function stopJob(id, after){
  if(!confirm('停止这个任务？\n正在跑的 Agent 会被终止（先 SIGTERM，2 秒不退再强制杀），'
    + '任务记为「已停止」，不算失败，也不会再起下一轮。')) return false;
  try{
    const d = await api('/api/jobs/'+encodeURIComponent(id)+'/stop', {method:'POST'});
    toast(d.message || '已发出停止指令');
    if(d.stopping){
      // 子进程要一点时间才退干净，稍后再刷一次，让状态落定
      setTimeout(function(){ loadJobsTab(); loadState(); loadRecent(); if(after) after(); }, 1500);
    }else{
      loadJobsTab(); loadState(); loadRecent(); if(after) after();
    }
    return true;
  }catch(e){ toast('停止失败：'+e.message); return false; }
}

async function jobAct(el){
  const id = el.getAttribute('data-job');
  const action = el.getAttribute('data-act');
  let note = '';
  if(action === 'stop'){ await stopJob(id); return; }
  if(action === 'requeue' && !confirm('重跑会重新执行一次 Agent，确定？')) return;
  const st = el.getAttribute('data-status') || '';
  if(action === 'done'){
    const extra = (st === 'running')
      ? '\nAgent 可能还在跑，它晚到的结果会被忽略，任务也不会再被自动改回去。' : '';
    if(!confirm('把这个任务标记为完成？'+extra)) return;
  }
  if(action === 'failed' && st === 'running'){
    if(!confirm('任务还在运行中，强制标记失败？\nAgent 晚到的结果会被忽略。')) return;
  }
  if(action === 'failed'){
    const n = prompt('失败原因（可留空）：');
    if(n === null) return;
    note = n;
  }
  try{
    await api('/api/jobs/'+encodeURIComponent(id)+'/action',
      {method:'POST', headers:{'Content-Type':'application/json'},
       body: JSON.stringify({action: action, note: note})});
    loadJobsTab(); loadRecent(); loadState();
  }catch(e){ alert('操作失败：'+e.message); }
}



// 当前页轮询：只刷新正在看的页签，后台标签页不请求。
function pollTick(){
  if(document.hidden) return;
  const nav = document.querySelector('.menu .nav.on');
  const p = nav ? nav.dataset.panel : 'overview';
  if(p === 'overview'){ loadDashboard(); loadState(); }
  if(p === 'cards'){ loadCards(); }
}
if(!window.__AUTOLOOP_POLL){ window.__AUTOLOOP_POLL = setInterval(pollTick, 10000); }

// ⌘K / Ctrl+K 直接跳到搜索框，Esc 收手：kbd 上写了快捷键就得真能用
document.addEventListener('keydown', function(e){
  const box = document.getElementById('globalSearch');
  if(!box) return;
  if((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')){
    e.preventDefault();
    box.focus();
    box.select();
    return;
  }
  if(e.key === 'Escape' && document.activeElement === box){
    box.value = '';
    box.blur();
  }
});
