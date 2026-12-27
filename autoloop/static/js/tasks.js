// 配置保存、提示词建议、Markdown 与卡片：从原 index.html 拆分，保持原始执行顺序
// ---- 任务配置：建议补充的提示词 ----
async function loadSugEntry(name){
  const box = document.getElementById('f_sugEntry');
  if(!box) return;
  box.style.display = 'none';
  if(!name || ROLE !== 'admin') return;
  try{
    const d = await api('/api/rules/'+encodeURIComponent(name)+'/prompt-suggestions');
    if(editingName !== name) return;  // 弹层已经换了一条规则，别用旧响应覆盖
    const n = parseInt(d.count || 0, 10) || 0;
    if(!n) return;                    // 处理完了就整块隐藏，不留「已全部处理」
    document.getElementById('f_sugCount').textContent = n + ' 条待整合';
    box.style.display = '';
  }catch(e){ box.style.display = 'none'; }
}

async function openSugPanel(){
  if(!editingName){ toast('先打开一条任务的配置'); return; }
  try{
    const d = await api('/api/rules/'+encodeURIComponent(editingName)+'/prompt-suggestions');
    SUG_RULE = editingName;
    SUG_ITEMS = d.suggestions || [];
    SUG_SELECTED = {};
    SUG_ITEMS.forEach(function(s){ SUG_SELECTED[s.id] = true; });
    if(!SUG_ITEMS.length){
      document.getElementById('f_sugEntry').style.display = 'none';
      toast('这条任务已经没有待整合建议');
      return;
    }
    document.getElementById('sugTitle').textContent = '建议补充的提示词 · ' + SUG_RULE;
    renderSugPanel();
    document.getElementById('sugMask').classList.add('on');
  }catch(e){ toast('加载建议失败：'+e.message); }
}

function renderSugPanel(){
  const box = document.getElementById('sugList');
  if(!SUG_ITEMS.length){
    box.innerHTML = '<div class="sugempty">这条任务没有待整合建议。</div>';
    document.getElementById('sugSelNote').textContent = '';
    document.getElementById('sugMergeBtn').disabled = true;
    return;
  }
  const rows = SUG_ITEMS.map(function(s){
    const checked = !!SUG_SELECTED[s.id];
    const tags = (s.optimizer ? '<span class="sugtag opt">来自智能优化</span>' : '')
      + '<span class="sugtag state">待整合</span>';
    return '<label class="sugrow">'
      + '<input type="checkbox" class="sugcheck" value="'+esc(s.id)+'" '
      + (checked?'checked':'')+' onchange="toggleSug(this.value,this.checked)">'
      + '<div class="sugmain"><div class="sugmeta"><span class="who">'+esc(s.source||'拍板反馈')+'</span>'
      + (s.at?'<span title="'+esc(s.at)+'">'+esc(fmtNext(s.at))+'</span>':'')
      + (s.job_id?'<span class="mono">'+esc(s.job_id)+'</span>':'')
      + tags+'</div>'
      + (s.issue?'<div class="sugissue">问题：'+esc(s.issue)+'</div>':'')
      + '<div class="sugtext">'+esc(s.text||s.suggestion||'')+'</div></div>'
      + '<button type="button" class="sugdel" onclick="event.preventDefault();event.stopPropagation();deleteSug(\''
      + esc(s.id)+'\')">删除</button></label>';
  }).join('');
  box.innerHTML = rows;
  updateSugSelNote();
}

function updateSugSelNote(){
  const ids = Object.keys(SUG_SELECTED).filter(function(k){ return SUG_SELECTED[k]; });
  document.getElementById('sugSelNote').textContent = '已选 '+ids.length+' / '+SUG_ITEMS.length+' 条';
  const btn = document.getElementById('sugMergeBtn');
  btn.disabled = !ids.length;
  const del = document.getElementById('sugDelBtn');
  if(del) del.disabled = !ids.length;
}

function toggleSug(id, on){
  SUG_SELECTED[id] = !!on;
  updateSugSelNote();
}

function toggleAllSugs(on){
  SUG_ITEMS.forEach(function(s){ SUG_SELECTED[s.id] = !!on; });
  document.querySelectorAll('#sugList .sugcheck').forEach(function(el){ el.checked = !!on; });
  updateSugSelNote();
}

async function deleteSug(id){
  if(!SUG_RULE) return;
  if(!confirm('删除这条建议？评分记录会保留，但建议内容不再出现在待整合列表里。')) return;
  await deleteSugs([id]);
}

async function deleteSelectedSugs(){
  const ids = Object.keys(SUG_SELECTED).filter(function(k){ return SUG_SELECTED[k]; });
  if(!ids.length){ toast('先选中要删除的建议'); return; }
  if(!confirm('删除选中的 '+ids.length+' 条建议？评分记录会保留，但建议不再出现在待整合列表里。')) return;
  await deleteSugs(ids);
}

async function deleteSugs(ids){
  if(!SUG_RULE || !ids.length) return;
  const btn = document.getElementById('sugDelBtn');
  if(btn){ btn.disabled = true; btn.textContent = '删除中…'; }
  try{
    const d = await api('/api/rules/'+encodeURIComponent(SUG_RULE)+'/prompt-suggestions/delete', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({suggestion_ids:ids})});
    const gone = {};
    ids.forEach(function(id){ gone[id] = true; });
    SUG_ITEMS = SUG_ITEMS.filter(function(s){ return !gone[s.id]; });
    ids.forEach(function(id){ delete SUG_SELECTED[id]; });
    const left = SUG_ITEMS.length;
    const entry = document.getElementById('f_sugEntry');
    if(left){
      renderSugPanel();
      if(editingName === SUG_RULE){
        document.getElementById('f_sugCount').textContent = left + ' 条待整合';
        entry.style.display = '';
      }
    }else{
      if(entry) entry.style.display = 'none';
      closeSugPanel();
    }
    toast('已删除 '+String(d.deleted||0)+' 条建议'+(left ? '，还剩 '+left+' 条' : ''));
    loadRules();
  }catch(e){
    toast('删除失败：'+e.message);
  }finally{
    if(btn){ btn.disabled = false; btn.textContent = '删除选中'; }
    updateSugSelNote();
  }
}

function closeSugPanel(){
  document.getElementById('sugMask').classList.remove('on');
  SUG_ITEMS = [];
  SUG_SELECTED = {};
}

async function startMerge(){
  const ids = Object.keys(SUG_SELECTED).filter(function(k){ return SUG_SELECTED[k]; });
  if(!ids.length){ toast('先勾选至少一条建议'); return; }
  if(!SUG_RULE){ toast('没拿到任务名'); return; }
  MERGE_FROM_SUG = true;
  MERGE_RESULT = null;
  document.getElementById('sugMask').classList.remove('on');
  document.getElementById('mergeMask').classList.add('on');
  document.getElementById('mergeTitle').textContent = '整合提示词 · ' + SUG_RULE;
  document.getElementById('mergeBody').innerHTML =
    '<div class="optloading"><span class="optspinner"></span>Agent 正在把 '
    + ids.length + ' 条建议与当前提示词整合…</div>';
  document.getElementById('mergeFoot').innerHTML =
    '<span class="muted" style="margin-right:auto;font-size:12px">只生成候选稿，不会自动改规则</span>'
    + '<button class="btn" onclick="closeMerge()">放弃</button>';
  try{
    const d = await apiAgentAsync('/api/rules/'+encodeURIComponent(SUG_RULE)+'/prompt-merge', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({suggestion_ids: ids})});
    MERGE_RESULT = d;
    renderMerge();
  }catch(e){
    document.getElementById('mergeBody').innerHTML =
      '<div class="sugempty">整合失败：'+esc(e.message)+'</div>';
    document.getElementById('mergeFoot').innerHTML =
      '<button class="btn" onclick="closeMerge()">返回建议列表</button>';
  }
}

function renderMerge(){
  const d = MERGE_RESULT || {};
  const selected = (d.selected || []).length;
  const ignored = (d.ignored || []).length;
  const stats = '<div class="diffstat"><span>吸收 <b>'+selected+'</b> 条建议</span>'
    + (ignored ? '<span>跳过 <b>'+ignored+'</b> 条已处理</span>' : '')
    + '<span>Agent：<b>'+esc(d.agent||'默认')+'</b></span></div>';
  document.getElementById('mergeBody').innerHTML =
    '<div class="optnote">采纳会替换「'+esc(SUG_RULE)+'」的规则提示词，下一次执行生效；'
    + '放弃不会改任何内容。</div>'
    + stats + diffHtml(d.current || '', d.merged || '');
  document.getElementById('mergeFoot').innerHTML =
    '<button class="btn" onclick="closeMerge()">放弃</button>'
    + '<button class="btn primary" id="mergeAdoptBtn" onclick="adoptMerge()">采纳并替换</button>';
}

function closeMerge(){
  document.getElementById('mergeMask').classList.remove('on');
  MERGE_RESULT = null;
  if(MERGE_FROM_SUG && SUG_ITEMS.length){
    renderSugPanel();
    document.getElementById('sugMask').classList.add('on');
  }
  MERGE_FROM_SUG = false;
}

async function adoptMerge(){
  const d = MERGE_RESULT;
  if(!d) return;
  const btn = document.getElementById('mergeAdoptBtn');
  if(btn){ btn.disabled = true; btn.textContent = '采纳中…'; }
  try{
    const r = await api('/api/rules/'+encodeURIComponent(SUG_RULE)+'/prompt-adopt', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({prompt:d.merged, expected_prompt:d.current,
        suggestion_ids:(d.selected||[]).map(function(s){ return s.id; })})});
    const used = {};
    (d.selected || []).forEach(function(s){ used[s.id] = true; });
    SUG_ITEMS = SUG_ITEMS.filter(function(s){ return !used[s.id]; });
    if(editingName === SUG_RULE) document.getElementById('f_prompt').value = d.merged;
    const left = SUG_ITEMS.length;
    const entry = document.getElementById('f_sugEntry');
    if(left){
      document.getElementById('f_sugCount').textContent = left + ' 条待整合';
      entry.style.display = '';
    }else{
      entry.style.display = 'none';   // 处理完就收起来，不显示「已全部处理」
    }
    toast(left ? ('已采纳 '+(r.adopted||0)+' 条，还剩 '+left+' 条待整合')
               : ('已采纳 '+String((r.adopted||0))+' 条，提示词已更新'));
    loadRules();
    closeMerge();
  }catch(e){
    toast('采纳失败：'+e.message);
  }finally{
    if(btn){ btn.disabled = false; btn.textContent = '采纳并替换'; }
  }
}
function setCron(el){
  document.getElementById('f_cron').value = el.textContent;
  previewCron();
  scheduleCronDensity();
}

function editRule(name){
  const r = ruleCache[name];
  if(!r){ toast('规则不存在'); return; }
  openForm(r);
}

function clearRuleFieldError(id){
  const input = document.getElementById(id);
  if(input) input.classList.remove('rule-field-bad');
  const tip = document.getElementById(id + 'Err');
  if(tip) tip.textContent = '';
}

function ruleFieldError(id, msg){
  const input = document.getElementById(id);
  if(!input) return;
  // 字段可能在别的步骤里：先把那一步切出来，再定位
  if(typeof ruleStepOf === 'function' && typeof goRuleStep === 'function'){
    const step = ruleStepOf(input);
    if(step && step !== RULE_STEP) goRuleStep(step);
  }
  let tip = document.getElementById(id + 'Err');
  if(!tip){
    tip = document.createElement('div');
    tip.id = id + 'Err';
    tip.className = 'field-err';
    input.insertAdjacentElement('afterend', tip);
  }
  tip.textContent = msg;
  input.classList.add('rule-field-bad');
  input.focus({preventScroll:true});
  input.scrollIntoView({block:'center', behavior:'smooth'});
}

// ---- 附件：上传到工作目录，执行时 Agent 直接读 ----
function attachRuleName(){
  const nameEl = document.getElementById('f_name');
  const typed = nameEl ? nameEl.value.trim() : '';
  return editingName || typed;
}

function attachCwd(){
  const el = document.getElementById('f_cwd');
  return el ? el.value.trim() : '';
}

function fmtSize(n){
  const b = Number(n || 0);
  if(b < 1024) return b + ' B';
  if(b < 1024*1024) return (b/1024).toFixed(1) + ' KB';
  return (b/1024/1024).toFixed(1) + ' MB';
}

function imgsExt(name){
  return /\.(png|jpg|jpeg|gif|webp|svg)$/i.test(String(name||''));
}

function _at(zh, en){
  return (typeof t === 'function') ? t(zh, en) : zh;
}

function renderAttachments(d){
  const list = document.getElementById('f_attachList');
  const hint = document.getElementById('f_attachHint');
  if(!list || !hint) return;
  const rows = (d && d.attachments) || [];
  const dir = (d && d.dir) || '';
  if(!rows.length){
    list.innerHTML = '<div class="aitem-empty">'
      + esc(_at('还没传附件。要 Agent 读的表格、日志、截图都放这里。',
                'No attachments yet. Put the sheets, logs and screenshots the agent should read here.'))
      + '</div>';
    hint.textContent = dir ? _at('没有附件 · ', 'No attachments · ') + dir : _at('没有附件', 'No attachments');
    return;
  }
  if(dir){
    hint.textContent = _at('共 ', 'Total ') + rows.length + _at(' 个 · ', ' files · ') + dir;
  }
  const name = attachRuleName();
  list.innerHTML = rows.map(function(r){
    const q = '?cwd=' + encodeURIComponent(attachCwd());
    return '<div class="attachrow"><a class="aname" title="' + esc(r.name) + '" target="_blank"'
      + ' href="/api/rules/' + encodeURIComponent(name) + '/attachments/'
      + encodeURIComponent(r.name) + q + '">' + esc(r.name) + '</a>'
      + '<span class="asize">' + fmtSize(r.size) + '</span>'
      + '<button type="button" class="btn sm danger" onclick="removeAttachment(\''
      + String(r.name).replace(/'/g, "\\'") + '\')">' + _at('删除', 'Delete') + '</button></div>';
  }).join('');
}

async function loadAttachments(){
  const name = attachRuleName();
  const list = document.getElementById('f_attachList');
  const hint = document.getElementById('f_attachHint');
  if(!name){ renderAttachments({attachments: [], dir: ''}); return; }
  if(list) list.innerHTML = '<div class="aitem-empty">' + esc(_at('读取中…', 'Loading…')) + '</div>';
  try{
    const q = '?cwd=' + encodeURIComponent(attachCwd());
    const r = await fetch('/api/rules/' + encodeURIComponent(name) + '/attachments' + q);
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    renderAttachments(d);
  }catch(e){
    if(list) list.innerHTML = '<div class="aitem-empty">'
      + esc(_at('读不到附件列表：', 'Cannot read the attachment list: ') + e.message) + '</div>';
    if(hint) hint.textContent = '';
  }
}

function pickAttachments(){
  const name = attachRuleName();
  if(!name){
    ruleFieldError('f_name', _at('先填任务名，附件才有地方落。',
                                 'Fill in the task name first — attachments need a folder.'));
    return;
  }
  const input = document.getElementById('f_attachInput');
  if(input) input.click();
}

async function uploadAttachments(el){
  const files = Array.prototype.slice.call(el.files || []);
  el.value = '';
  if(!files.length) return;
  const name = attachRuleName();
  if(!name){
    ruleFieldError('f_name', _at('先填任务名，附件才有地方落。',
                                 'Fill in the task name first — attachments need a folder.'));
    return;
  }
  const list = document.getElementById('f_attachList');
  if(list) list.innerHTML = '<div class="aitem-empty">'
    + esc(_at('上传中（', 'Uploading (') + files.length + _at(' 个）…', ')…')) + '</div>';
  const fd = new FormData();
  files.forEach(function(f){ fd.append('files', f, f.name); });
  fd.append('cwd', attachCwd());
  try{
    const r = await fetch('/api/rules/' + encodeURIComponent(name) + '/attachments',
      {method:'POST', body: fd});
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    renderAttachments(d);
    const bad = d.failed || [];
    if((d.saved || []).length){
      toast(_at('已上传 ', 'Uploaded ') + d.saved.length
        + _at(' 个附件到工作目录', ' file(s) into the working directory'));
    }
    if(bad.length){
      toast(_at('有 ', 'Failed: ') + bad.length + _at(' 个没传上去：', ' file(s) — ')
        + bad.map(function(x){ return x.name + '（' + x.why + '）'; }).join('；'));
    }
  }catch(e){
    toast(_at('上传失败：', 'Upload failed: ') + e.message);
    if(/工作目录|working directory|not exist/i.test(e.message)) ruleFieldError('f_cwd', e.message);
    loadAttachments();
  }
}

async function removeAttachment(name){
  const rule = attachRuleName();
  if(!rule) return;
  if(!confirm(_at('删掉附件「' + name + '」？文件会从工作目录里删掉。',
                  'Delete attachment "' + name + '"? The file is removed from the working directory.'))) return;
  try{
    const d = await api('/api/rules/' + encodeURIComponent(rule) + '/attachments/delete', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name: name, cwd: attachCwd()})});
    renderAttachments(d);
    toast(_at('已删掉附件 ' + name, 'Deleted attachment ' + name));
  }catch(e){
    toast(_at('删除失败：', 'Delete failed: ') + e.message);
    loadAttachments();
  }
}

async function saveRule(){
  const name = document.getElementById('f_name').value.trim();
  if(!name){ ruleFieldError('f_name', '任务名必填：写一个英文短横线名字，例如 daily-log-check。'); return; }
  const mode = currentMode();
  const sources = (mode === 'file')
    ? ['filewatch']
    : ((mode === 'http') ? ['http']
       : document.getElementById('f_sources').value.split(',').map(s=>s.trim()).filter(Boolean));
  const httpTypes = (mode === 'http')
    ? document.getElementById('f_httpTypes').value.split(',').map(x=>x.trim()).filter(Boolean)
    : [];
  const httpObjects = (mode === 'http')
    ? document.getElementById('f_httpObjects').value.split(',').map(x=>x.trim()).filter(Boolean)
    : [];
  const cron = (mode === 'cron') ? (document.getElementById('f_cron').value.trim() || null) : null;
  if(mode === 'cron' && !cron){ ruleFieldError('f_cron', '选了「定时」就要填 cron；点「避开任务高峰」可以自动给一个。'); return; }
  const promptText = document.getElementById('f_prompt').value.trim();
  if(!promptText){ ruleFieldError('f_prompt', '提示词必填：写清这条规则每次要让 Agent 做什么。'); return; }
  let ruleDirs = [];
  if(mode === 'file'){
    ruleDirs = document.getElementById('f_ruleDirs').value
      .split('\n').map(x=>x.trim()).filter(Boolean);
    if(!ruleDirs.length){ ruleFieldError('f_ruleDirs', '「文件变化」要给至少一个目录；留空不会触发。'); return; }
  }
  const body = {
    name: name,
    when: {
      cron: cron,
      sources: sources,
      dirs: ruleDirs,
      // 非 HTTP 模式的类型过滤表单里没暴露，别在保存时把老配置抹掉
      types: (mode === 'http') ? httpTypes : ((ruleCache[editingName] || {}).when || {}).types || [],
      objects: (mode === 'http') ? httpObjects : ((ruleCache[editingName] || {}).when || {}).objects || [],
      manual: document.getElementById('f_manual').checked || mode !== 'cron'
    },
    prompt: promptText,
    visibility: document.getElementById('f_visibility').value,
    agent: document.getElementById('f_agent').value.trim(),
    cwd: document.getElementById('f_cwd').value.trim(),
    agentType: document.getElementById('f_agentType').value,
    skill: document.getElementById('f_skill').value.trim(),
    parallel: parseInt(document.getElementById('f_parallel').value||'1',10),
    retry: parseInt(document.getElementById('f_retry').value||'0',10),
    retryDelay: parseInt(document.getElementById('f_retryDelay').value||'60',10),
    failLimit: parseInt(document.getElementById('f_failLimit').value||'0',10),
    requireEvidence: document.getElementById('f_requireEvidence').checked,
    notifyChat: (document.getElementById('f_notifyChat') || {}).value || ''
  };
  try{
    if(editingName){
      await api('/api/rules/'+encodeURIComponent(editingName),
        {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      toast('已保存，立即生效');
    } else {
      await api('/api/rules',
        {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      toast('已添加，立即生效');
    }
    rememberCwd(document.getElementById('f_cwd').value.trim());
    closeForm(); refreshAll();
  }catch(e){
    toast('保存失败：'+e.message);
    if(/监控目录|目录/.test(e.message)) ruleFieldError('f_ruleDirs', e.message);
    else if(/cron|定时/.test(e.message)) ruleFieldError('f_cron', e.message);
    else if(/提示词/.test(e.message)) ruleFieldError('f_prompt', e.message);
  }
}

function exportRules(){
  // 交给浏览器下载：服务端带 Content-Disposition，文件名是 agent-autoloop-rules-日期.json
  window.location.href = '/api/rules/export';
}

function exportConversations(){
  // 带筛选条件导出对话记录：先取命中条数，再让浏览器下载返回的 Markdown
  const start = (document.getElementById('expStart') || {}).value || '';
  const end = (document.getElementById('expEnd') || {}).value || '';
  const title = (document.getElementById('expTitle') || {}).value || '';
  const hint = document.getElementById('expHint');
  const qs = new URLSearchParams();
  if (start) qs.set('start', start);
  if (end) qs.set('end', end);
  if (title) qs.set('title', title);
  const url = '/api/export/conversations' + (qs.toString() ? '?' + qs.toString() : '');
  if (hint) hint.textContent = '导出中…';
  fetch(url).then(res => {
    const n = res.headers.get('X-Export-Count');
    if (!res.ok) return res.json().then(j => { throw new Error(j.error || '导出失败'); });
    return res.blob().then(blob => {
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'conversations-' + (start || 'all') + '-' + (end || 'all') + '.md';
      a.click();
      URL.revokeObjectURL(a.href);
      if (hint) hint.textContent = n === '0' ? '没有符合条件的记录' : '已导出 ' + n + ' 条 · 已下载';
    });
  }).catch(err => { if (hint) hint.textContent = err.message; });
}

function pickImport(){ document.getElementById('importFile').click(); }

function doImport(el){
  const file = el.files && el.files[0];
  el.value = '';                       // 允许连续导入同一个文件
  if(!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    let payload;
    try{ payload = JSON.parse(reader.result); }
    catch(e){ toast('这个文件不是合法的 JSON'); return; }
    const rules = Array.isArray(payload) ? payload : (payload.rules || []);
    if(!rules.length){ toast('文件里没有找到自动化任务（rules 是空的）'); return; }
    try{
      const d = await api('/api/rules/import', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        // 导入只补新增，同名规则自动跳过，绝不覆盖本机已有规则
        body: JSON.stringify({rules: rules, mode: 'merge'})
      });
      let msg = d.imported ? '导入完成：新增 ' + d.imported + ' 条' : '没有新增，同名规则已跳过';
      if(d.replaced) msg += '，覆盖 ' + d.replaced + ' 条';
      if(d.skipped) msg += '，跳过同名 ' + d.skipped + ' 条';
      if(d.errors && d.errors.length) msg += '；' + d.errors.length + ' 条有问题未导入';
      toast(msg);
      refreshAll();
    }catch(e){ toast('导入失败：' + e.message); }
  };
  reader.onerror = () => toast('读文件失败，换个文件或重新导出试试');
  reader.readAsText(file);
}

async function delRule(name){
  if(!confirm('确定删除规则「'+name+'」？')) return;
  try{ await api('/api/rules/'+encodeURIComponent(name),{method:'DELETE'});
    toast('已删除，立即生效'); refreshAll();
  }catch(e){ toast('删除失败：'+e.message); }
}

async function tryRule(name){
  try{
    const d = await api('/api/rules/'+encodeURIComponent(name)+'/try',{method:'POST'});
    toast(d.jobs>0?'已触发，任务进入执行队列':'未触发');
    loadState(); loadJobsTab(); loadRecent();
  }catch(e){ toast('试跑没成功：'+e.message); }
}

async function makeupRule(name){
  const r = ruleCache[name] || {};
  const times = (r.missedTimes || []).map(fmtNext).join('、');
  if(!confirm('今天这条任务有 '+(r.missedToday||1)+' 次到点没执行'
      + (times ? '（'+times+'）' : '') + '。现在补跑一次？')) return;
  try{
    const d = await api('/api/rules/'+encodeURIComponent(name)+'/makeup',{method:'POST'});
    toast(d.jobs>0?'已补跑一次，任务进入执行队列':'补跑没有触发：稍后再试');
    loadRules(); loadState(); loadJobsTab(); loadRecent();
  }catch(e){ toast('补跑没成功：'+e.message); }
}

// ---- 轻量 markdown（内网无 CDN，自己渲染常用语法；只认安全的行内/块级） ----
function mdTable(headLine, rows){
  const cells = r => r.replace(/^\||\|$/g, '').split('|').map(c=>c.trim());
  const th = cells(headLine).map(c=>'<th>'+c+'</th>').join('');
  const trs = rows.map(r=>'<tr>'+cells(r).map(c=>'<td>'+c+'</td>').join('')+'</tr>').join('');
  return '<table class="mdtable"><tr>'+th+'</tr>'+trs+'</table>';
}

function renderMd(src){
  let s = linkify(src);                       // 先转义 + 裸链接可点
  s = s.replace(/```[a-zA-Z0-9_+.\-]*[ \t]*\n([\s\S]*?)```/g, function(m, code){
    return '<pre class="mdpre">'+code.replace(/\n$/, '')+'</pre>';
  });
  s = s.replace(/`([^`\n]+)`/g, '<code class="mdc">$1</code>');
  // 表格（表头 + 分隔行 + 若干数据行）
  s = s.replace(/^\|(.+)\|\n\|[\s:|\-]+\|\n((?:\|.*\|(?:\n|$))+)/gm, function(m, h, b){
    return mdTable(h, b.replace(/\n$/, '').split('\n'));
  });
  s = s.replace(/^#{1,4} (.+)$/gm, function(m, t){ return '<div class="mdh">'+t+'</div>'; });
  s = s.replace(/^&gt; (.+)$/gm, '<div class="mdq">$1</div>');
  s = s.replace(/^---+$/gm, '<hr class="mdhr">');
  s = s.replace(/^(?:- |\* )(.+)$/gm, '<li>$1</li>');
  s = s.replace(/(?:<li>[^\n]*<\/li>\n?)+/g, function(m){ return '<ul class="mdul">'+m+'</ul>'; });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
  s = s.replace(/~~([^~\n]+)~~/g, '<s>$1</s>');
  // 块级标签两侧的换行交给 HTML 自己排版，不能让 pre-wrap 再显示一遍（否则列表、标题之间空一大截）
  s = s.replace(/\n+(<\/?(?:div|ul|ol|li|table|tr|td|th|pre|hr)[^>]*>)/g, '$1');
  s = s.replace(/(<\/?(?:div|ul|ol|li|table|tr|td|th|pre|hr)[^>]*>)\n+/g, '$1');
  return s;
}

// 响应末尾的回执块是给内核看的协议：正文按正文渲染，原始响应（含回执）折叠保留在下方
function stripReceipt(text){
  return String(text == null ? '' : text)
    .replace(/```agent-autoloop[\s\S]*?```/g, '')
    .replace(/\n{3,}/g, '\n\n').trim();
}

// 长内容先给一段预览，要全文再点开；直接用 <details>，不额外写展开逻辑
// 短内容（不超过 600 字符且不超过 10 行）直接铺开，避免每轮都挂一个折叠条
function foldMd(text, limit){
  text = String(text == null ? '' : text);
  if(!text.trim()) return '';
  limit = limit || 600;
  const lines = text.split('\n');
  if(text.length <= limit && lines.length <= 10)
    return '<div class="mdbody">'+renderMd(text)+'</div>';

  let cut = lines.slice(0, 10).join('\n');
  if(cut.length > limit){
    cut = cut.slice(0, limit);
    const nl = cut.lastIndexOf('\n');
    if(nl > limit * 0.6) cut = cut.slice(0, nl);
  }
  if(((cut.match(/```/g) || []).length % 2) === 1) cut += '\n```';   // 补齐没闭合的代码块
  return '<div class="mdbody">'+renderMd(cut)+'<div class="mdmore">…</div></div>'
    + '<details class="mdfold"><summary>展开全文（共 '+text.length+' 字符 / '
    + lines.length + ' 行）</summary><div class="mdbody mdall">'+renderMd(text)+'</div></details>';
}

function techField(label, val, mono){
  if(!val) return '';
  return '<div class="field"><label>'+label+'</label><div class="'+(mono?'mono':'')
    + '" style="white-space:pre-wrap;word-break:break-all;font-size:12px">'+esc(val)+'</div></div>';
}

// 一轮执行轨迹：详情弹窗和待拍板页的「执行链」共用
function roundBlock(x, showRequest){
      const qs = (x.questions||[]).map(q=>{
        const by = String(q.answered_by||'').trim();
        const me = !!(by && HOLDER && by === HOLDER);
        const lead = me ? '你选：' : (by ? by + '：' : '拍板：');
        const qText = String(q.text||'').replace(/（这个问题你此前已答过：[^）]*）/g, '').trim();
        return '<div class="qa"><div class="qa-q">问：'+esc(q.title)
        + (qText ? '<span class="muted"> · '+esc(qText)+'</span>' : '')+'</div>'
        + '<div class="qa-a"><span class="qa-lead'+(me?'':' other')+'">'+esc(lead)+'</span><b>'+esc(q.answer)+'</b>'
        + (q.options && q.options.length ? ' <span class="muted">（选项：'+esc(q.options.join(' / '))+'）</span>' : '')
        + (q.answered_at ? ' <span class="muted">'+esc(q.answered_at)+'</span>' : '')
        + '</div></div>';
      }).join('');
      const ratingList = x.ratings || [];
      const ratings = ratingList.map(function(r){
        const n = parseInt(r.score, 10) || 0;
        const low = n > 0 && n <= 2;
        return '<div class="ratingrecord '+(low?'low':'good')+'"><div class="rrline">'
          + '<span class="ratingscore '+(low?'':'good')+'">'+n+' / 5</span><b>拍板准确性评分</b>'
          + '<span class="muted">'+esc(r.by || '页面操作')+' · '+esc(String(r.at || '').slice(11,16))+'</span>'
          + '<span class="muted">'+(low?'依据不足':'准确')+'</span></div>'
          + (r.suggestion ? '<div class="rrsug"><b>建议补充：</b>'+esc(r.suggestion)+'</div>' : '')
          + '</div>';
      }).join('');
      // 同一轮所有评分的提示词相同，只展示一次；有低分时默认展开，避免整页重复长 prompt
      const ratingPrompt = ratingList.map(function(r){ return r.prompt || ''; }).find(Boolean) || '';
      const needPrompt = ratingList.some(function(r){
        const n = parseInt(r.score, 10) || 0;
        return n <= 2 || !!(r.suggestion || '');
      });
      const ratingPromptBlk = (ratingPrompt && needPrompt)
        ? '<details class="rrpromptfold" open><summary>本轮当前提示词（评分时已记录）</summary>'
          + '<div class="rrprompt">'+esc(ratingPrompt)+'</div></details>'
        : '';

      // 有些 Agent 会把整段响应当成结论返回，这时两处内容一样，只留「Agent 响应」一处
      const rep = String(x.reply || '').trim();
      const outRaw = String(x.output || '').trim();
      const dup = rep && outRaw && (outRaw.indexOf(rep.slice(0, 40)) === 0 || rep.indexOf(outRaw.slice(0, 40)) === 0);
      const replyBlk = (rep && !dup)
        ? '<div class="blk"><div class="blk-h">结论 <span class="muted">通知里显示的就是这段</span></div>'
          + foldMd(rep, 600) + '</div>' : '';
      const evList = x.evidence || [];
      const evRows = evList.map(function(e){
        return '<div class="evrow" style="padding:6px 0;border-top:1px dashed #e2e8f0">'
          + '<div style="font-size:12px;color:#334155">'+esc(e.claim || '（未写结论）')+'</div>'
          + '<div class="mono" style="font-size:11px;color:#64748b;word-break:break-all;margin-top:2px">'
          + esc(e.type || '')+' · '+esc(e.ref || '')+'</div>'
          + (e.result ? '<div style="font-size:11px;color:#64748b;margin-top:2px">'+esc(e.result)+'</div>' : '')
          + '</div>';
      }).join('');
      const evidenceBlk = (evList.length || x.evidence_required)
        ? '<div class="blk"><div class="blk-h'+(x.evidence_required && !evList.length ? ' red' : '')+'">'
          + '执行证据 <span class="muted">'+(evList.length ? evList.length+' 条' : '未提供')+'</span>'
          + (x.evidence_required ? '<span class="muted"> · 本规则要求证据</span>' : '')
          + '</div>'
          + (evRows || '<div class="muted" style="font-size:12px;padding:4px 0">'
              + esc(x.evidence_detail || '这一轮没有提交可核对的执行证据')+'</div>')
          + '</div>' : '';
      const errBlk = x.error
        ? '<div class="blk"><div class="blk-h red">错误</div><div class="mdbody err">'+esc(x.error)+'</div></div>' : '';
      const rawFull = String(x.output||'').trim();
      const outShow = stripReceipt(rawFull);
      const hasReceipt = !!(rawFull && outShow !== rawFull);
      const rawFold = hasReceipt
        ? '<details class="rawfold"><summary>查看原始响应 <span class="rawcount">共 '
          + rawFull.length + ' 字符</span></summary><pre>' + esc(rawFull) + '</pre></details>'
        : '';
      const respCard = '<div class="respcard"><div class="resphead">'
        + '<span class="respicon">A</span><span class="resptitle">Agent 响应</span>'
        + (hasReceipt ? '<span class="respchip">含回执</span>' : '')
        + '</div><div class="respbody">'
        + (outShow
            ? foldMd(outShow, 900)
            : (hasReceipt
                ? '<span class="muted" style="font-size:12px">只有回执块，展开下方可看原文</span>'
                : '<span class="muted" style="font-size:12px">这一轮没有捕获到响应</span>'))
        + '</div>'
        + (rawFold ? '<div class="respfoot">' + rawFold + '</div>' : '')
        + '</div>';

      const dot = x.status === 'failed' ? 'red' : (x.status === 'running' || x.status === 'waiting' ? 'orange' : (x.status === 'queued' ? 'gray' : 'green'));
      const stamp = (x.status === 'running' || x.status === 'queued') ? x.created : (x.updated || x.created);
      const stampText = String(stamp||'').slice(11,16);
      const reqFold = (showRequest && x.round === 1 && x.prompt)
        ? '<details class="reqfold"><summary>发给 Agent 的请求<span class="reqmeta">'
          + String(x.prompt).length + ' 字符</span></summary><pre>' + esc(x.prompt) + '</pre></details>'
        : '';
      return '<div class="tl-item"><div class="tl-dot '+dot+'"></div><div class="tl-body">'
        + '<div class="tl-top"><b>第 '+x.round+' 轮</b>'+statusTag(x.status, x.stop_confirmed)+triggerTag(x)
        + (x.dur_text ? '<span class="muted" title="请求 Agent 到拿到响应的时间，不含等拍板">耗时 '
            + esc(x.dur_text)
            + (x.status === 'running' ? '（进行中）' : '')+'</span>' : '')
        + '<span class="muted" title="'+esc(stamp)+'">'+esc(stampText)+'</span></div>'
        + reqFold + qs + ratings + ratingPromptBlk + replyBlk + evidenceBlk + errBlk + respCard
        + '</div></div>';
    }


function delivChip(n, label, warn){
  const zero = n ? '' : ' zero';
  return '<span class="deliv-count'+(warn?' warn':'')+zero+'">'+esc(label||'')+' '+Number(n||0)+'</span>';
}

function copyDeliv(btn){
  const p = btn.getAttribute('data-path') || '';
  if(p) copyToken(p, true);
}

function delivItem(x, pending, multi){
  const d = x || {};
  const diff = d.diff || [];
  const diffHtml = diff.map(function(line, i){
    const k = line.k === 'add' ? 'add' : (line.k === 'del' ? 'del' : 'ctx');
    return '<div class="deliv-line '+k+'"><span class="ln">'+(i+1)
      +'</span><span class="tx">'+esc(line.t || '')+'</span></div>';
  }).join('');
  const counts = [];
  if(d.added) counts.push('<span class="deliv-add">+'+Number(d.added)+'</span>');
  if(d.removed) counts.push('<span class="deliv-del">−'+Number(d.removed)+'</span>');
  if(d.size_text) counts.push('<span>'+esc(d.size_text)+'</span>');
  const meta = ['<span class="deliv-pill '+(pending?'warn':'ok')+'">'
      +(pending?'待确认':'确认')+'</span>',
      '<span class="deliv-pill src">'+esc(d.operation_label || d.operation || '修改')+'</span>',
      '<span class="deliv-pill src">'+esc(d.provenance || '')+' · '+esc(d.source_label || d.source || '')+'</span>']
    .concat(multi ? ['<span>第 '+Number(d.round || 1)+' 轮</span>'] : []);
  const diffNote = d.diff_note ? '<div class="deliv-diff-note">'+esc(d.diff_note)+'</div>' : '';
  const diffBlock = (diff.length || d.diff_note)
    ? '<details class="deliv-diff"><summary>'+esc(d.diff_note ? '改动概览' : '查看改动')
      +' · '+counts.join(' ')+'</summary>'
      +(diff.length ? '<pre class="deliv-pre">'+diffHtml+'</pre>' : '')
      +diffNote
      +(d.diff_truncated ? '<div class="deliv-diff-note">diff 已截断，完整内容下载改动清单或打开文件查看</div>' : '')
      +'</details>'
    : '';
  return '<div class="deliv-item '+(pending?'pending':'confirm')+'">'
    + '<div class="deliv-file"><span class="deliv-ext">'+esc(d.ext || 'TXT')+'</span>'
    + '<div class="deliv-main"><code class="deliv-path">'+esc(d.display_path || d.path || '')+'</code>'
    + '<div class="deliv-meta">'+meta.join('')+'</div></div>'
    + '<div class="deliv-ops"><button class="deliv-copy" data-path="'+esc(d.path || '')+'" '
      +'onclick="copyDeliv(this)">复制路径</button></div></div>'
    + (pending
        ? '<div class="deliv-reason">'+esc(d.verify_note || '无法确认这笔变动属于本轮')+'</div>'
        : '<div class="deliv-verify">'+esc(d.verify_note || '最终内容已核对')+'</div>')
    + diffBlock
    + '</div>';
}

function delivBlock(d, jobId){
  if(ROLE !== 'admin') return '';
  const v = d || {};
  const c = (v.counts || {}).confirmed || 0;
  const p = (v.counts || {}).pending || 0;
  const multi = (v.sessions || []).length > 1
    || (v.confirmed || []).some(function(x){ return Number(x.round || 1) > 1; })
    || (v.pending || []).some(function(x){ return Number(x.round || 1) > 1; });
  // 这里叫「本轮改动」而不是「交付物」：交付物是项目那一摞给人看的成品文档
  // （报告/表格/看板页），这里是这一轮 Agent 到底动了哪些代码文件，两回事。
  const summary = '<span class="deliv-ic">D</span><span class="deliv-tt">本轮改动</span>'
    + delivChip(c, '确认')
    + (p ? delivChip(p, '待确认', true) : '')
    + '<span class="deliv-sum-note">只有确认的才算进本轮改动</span>'
    + '<span class="deliv-arrow">▾</span>';
  let body = '';
  if(!v.available){
    body = '<div class="deliv-empty">'+esc(v.reason || '没有可读取的 iCode 会话账本')+'</div>'
      + '<div class="deliv-foot"><b>口径</b>：0.15.3 起 iCode 任务会绑定会话并按本轮 mutation 取改动；'
      + '没有会话或没有账本的任务不能补算。</div>';
  }else{
    const sess = (v.sessions || []).map(function(x){
      return '<code>'+esc(x.short || x.session_id || '')+'</code>'
        + (x.kind ? ' · '+esc(x.kind === 'workflow' ? 'Workflow' : 'Chat') : '')
        + (x.scope_known ? ' · 本轮 '+esc((x.scope||[]).join('→')) : ' · 未记录本轮范围');
    }).join(' · ');
    const warns = [];
    if(!v.scope_known) warns.push('<div class="deliv-warn"><span class="mark">!</span><span>历史任务没有记录本轮起止周期，下面列出的变动只能作为线索，不能当作本轮确认改动。</span></div>');
    if(v.truncated) warns.push('<div class="deliv-warn"><span class="mark">!</span><span>这一轮的变更检测被截断，账本可能不完整；缺失部分不会冒充成改动。</span></div>');
    const confirmedHtml = (v.confirmed || []).map(function(x){ return delivItem(x, false, multi); }).join('');
    const pendingHtml = (v.pending || []).map(function(x){ return delivItem(x, true, multi); }).join('');
    const actions = [];
    actions.push('<a class="btn sm" style="text-decoration:none" href="/api/jobs/'
      + encodeURIComponent(jobId || '') + '/deliverables.json" download>下载改动清单</a>');
    if(c) actions.push('<a class="btn sm" style="text-decoration:none" href="/api/jobs/'
      + encodeURIComponent(jobId || '') + '/deliverables.zip" download>打包改动文件</a>');
    body = '<div class="deliv-toolbar"><div class="deliv-session">账本 '+sess+'</div>'
      + '<div class="dv-actions">'+actions.join('')+'</div></div>'
      + warns.join('')
      + (c
          ? '<div class="deliv-sec">本轮确认改动 <span class="n">· '+c+' 个</span></div>'
            + '<div class="deliv-list">'+confirmedHtml+'</div>'
          : '<div class="deliv-sec">本轮确认改动 <span class="n">· 0 个</span></div>'
            + '<div class="deliv-empty">没有通过「PROVEN + 本轮工具写入 + 最终 hash 核对」的文件。</div>')
      + (p
          ? '<div class="deliv-sec">未归因变动 <span class="n">· '+p+' 个 · 不计入改动，仅作线索</span></div>'
            + '<div class="deliv-list">'+pendingHtml+'</div>'
          : '')
      + '<div class="deliv-foot"><b>确认口径</b>：只认 iCode 会话的变更账本。'
      + '同一路径由本轮 write_file / edit_file 直接写入（PROVEN），且当前文件 hash 与执行结束时一致，才算「本轮确认改动」；'
      + '窗口推断（ASSUMED）、历史任务无范围、执行后又被改动的，进「未归因变动」；'
      + '其他 iCode 会话写入不计入。'
      + (v.excluded ? ' 另有 '+Number(v.excluded)+' 个其他会话写入已排除。' : '')
      + '<br>不使用 git status 或工作区快照把所有变化都算成本次执行动到的文件。</div>';
  }
  return '<details class="deliv-fold" id="jobDelivFold"><summary>'+summary+'</summary>'
    + '<div class="deliv-body">'+body+'</div></details>';
}

async function viewJob(id){
  try{
    JOB_TERM_ID = '';
    OPEN_JOB_ID = id;
    const d = await api('/api/jobs/'+encodeURIComponent(id));
    const j = d.job;
    const rounds = d.chain_jobs || [];

    const roundsHtml = rounds.map(function(x){ return roundBlock(x, true); }).join('');
    const delivBlk = delivBlock(d.deliverables, j.id);

    const facts = (d.chain||[]).map(function(f){
      const p = f.payload || {};
      let line = '#'+f.id+' ['+f.kind+'] '+(f.ts||'');
      if(f.kind==='event') line += '  '+(p.type||'')+' 来源='+(p.source||'');
      if(f.kind==='job') line += '  任务 '+(p.id||'')+' 规则='+(p.rule||'')+' 状态='+(p.status||'');
      if(f.kind==='card') line += '  卡片 '+(p.id||'')+' '+(p.title||'');
      if(f.kind==='answer') line += '  回答: '+(p.answer||'');
      return esc(line);
    }).join('\n');

    const CHANGED = {created:'新建', modified:'修改', deleted:'删除', moved:'移动'};
    const srcBits = [];
    srcBits.push('<b>' + esc(j.origin_label || j.trigger_label || '事件触发') + '</b>');
    if(j.origin === 'filewatch'){
      // 文件扫描：谁变了（新建/修改/删除）、哪个文件、这条规则盯的是哪个目录
      if(j.changed) srcBits.push('变更 <b>' + esc(CHANGED[j.changed] || j.changed) + '</b>');
      if(j.object) srcBits.push('文件 <code>' + esc(j.object) + '</code>');
      srcBits.push('监控目录 <code>' + esc(j.watch || '全局监控目录') + '</code>');
    } else if(j.origin === 'http' || j.origin === 'webhook'){
      if(j.etype) srcBits.push('事件类型 <code>' + esc(j.etype) + '</code>');
      if(j.object) srcBits.push('对象 <code>' + esc(j.object) + '</code>');
      if(j.via_by) srcBits.push('凭据持有人 <span class="mono">' + esc(j.via_by) + '</span>');
    } else {
      if(j.etype) srcBits.push('事件 <code>' + esc(j.etype) + '</code>');
      if(j.object) srcBits.push('对象 <code>' + esc(j.object) + '</code>');
      if(j.goal_id && j.task_id)
        srcBits.push('<button class="jd-src-link" onclick="openJobGoalProcess(\''
          + esc(j.goal_id) + '\',\'' + esc(j.task_id) + '\')" title="打开触发本次执行的目标步骤处理过程">查看步骤详情 ›</button>');
    }
    if(j.chat_session)
      srcBits.push('私聊会话 <code>' + esc(j.chat_session) + '</code>');
    if(j.chat_closed)
      srcBits.push('<span class="muted">私聊会话已封存</span>');
    if(j.via_ip) srcBits.push('触发 IP <code>' + esc(j.via_ip) + '</code>'
      + (j.via_by ? ' <span class="muted">（' + esc(j.via_by) + '）</span>' : ''));
    else if(['cron','filewatch'].indexOf(j.origin) >= 0)
      srcBits.push('触发 IP 本机 <span class="muted">（127.0.0.1）</span>');
    else srcBits.push('<span class="muted">触发 IP 未记录</span>');
    if(j.event_id) srcBits.push('<span class="muted">事件 id <code>' + esc(j.event_id) + '</code></span>');
    const srcBar = '<div class="jd-src"><span class="muted">触发来源：</span> ' + srcBits.join(' · ') + '</div>';

    // 外部推送自带的 data：投了什么内容要能直接看到（不是只给个类型）
    let dataBlk = '';
    if(j.origin === 'http' || j.origin === 'webhook'){
      const has = j.data && Object.keys(j.data).length;
      dataBlk = '<div class="jd-data"><div class="muted" style="margin-bottom:4px">投递内容 data</div>'
        + (has
            ? '<pre>' + esc(JSON.stringify(j.data, null, 2)) + '</pre>'
            : '<div class="muted" style="font-size:12px">这次没有携带 data</div>')
        + '</div>';
    }

    // 详情可能从链上任意一轮打开，头部状态跟「链上最新」走：
    // 否则根任务已完成、下一轮在等拍板时，会出现「完成 + 需要你拍板」的矛盾。
    const latestRound = rounds.length ? rounds[rounds.length - 1] : null;
    const shownStatus = (latestRound && latestRound.id) ? latestRound.status : j.status;
    const stopId = (latestRound && latestRound.id) ? latestRound.id : j.id;
    const stopLabel = (rounds.length > 1 && stopId !== j.id) ? '（最新一轮）' : '';

    const consoleId = (latestRound && latestRound.id) ? latestRound.id : j.id;
    const hasLog = !!(latestRound && latestRound.console_file);
    const logHint = shownStatus === 'running' ? '运行中 · 展开查看当前输出'
      : (shownStatus === 'queued' ? '等待进程启动'
        : '展开回看这一轮 iCode 输出');
    const termBlock = ROLE === 'admin'
      ? '<div class="term-wrap">'
        + '<div class="term-bar"><span class="term-dots"><i></i><i></i><i></i></span>'
        + '<span class="term-title">执行输出</span>'
        + '<span class="term-state" id="jobTermState">连接中…</span>'
        + (hasLog ? '<a class="term-refresh" style="text-decoration:none" href="/api/jobs/'
            + encodeURIComponent(consoleId) + '/console.txt" download>下载完整日志</a>' : '')
        + '<button class="term-refresh" onclick="refreshJobConsole()">刷新</button></div>'
        + '<pre class="term-body" id="jobTerm">正在读取终端…</pre></div>'
      : '';
    // 执行日志单独成区：默认折叠、展开只查一次，不轮询；历史轮次看各自的控制台文件。
    const termFold = ROLE === 'admin'
      ? '<details class="term-fold" id="jobTermFold" ontoggle="toggleJobConsole(this, \''+consoleId+'\')">'
        + '<summary><span>iCode 运行输出</span>'
        + '<span class="term-fold-hint">'+logHint+' · 手动刷新</span></summary>'
        + termBlock + '</details>'
      : '';

    // 私聊会话：同一 job 里的多轮消息，按事实链回放
    let chatBlk = '';
    const chatHistory = d.chat_history || [];
    if(chatHistory.length){
      chatBlk = '<div class="sect-h">私聊会话记录 '
        + '<span class="muted">· '+chatHistory.length+' 轮'
        + (j.chat_closed ? ' · 已封存' : '')+'</span></div>'
        + '<div class="chatlog">'+chatHistory.map(function(r, i){
            return '<div class="chatround">'
              + '<div class="ch-meta">第 '+(i+1)+' 轮 · '+esc(r.ts || '')+' · '
              + statusTag(r.status || '', r.stop_confirmed)+'</div>'
              + '<div class="ch-q"><b>你：</b>'+esc(r.prompt || '')+'</div>'
              + '<div class="ch-a"><b>autoloop：</b>'
              + esc(r.reply || '（这一轮还没有回复）')+'</div></div>';
          }).join('')+'</div>';
    }

    const openCards = d.open_cards || [];
    OPEN_CARDS = openCards;
    const pickBtn = (openCards.length && ROLE === 'admin')
      ? '<button class="btn sm" style="margin-left:auto" onclick="openPickLink()">复制拍板链接</button>'
      : '';
    const answerBlk = openCards.length
      ? '<div class="sect-h" style="display:flex;align-items:center;gap:8px">待你拍板 '
        + '<span class="muted" style="font-weight:400">· '+openCards.length+' 张</span>'
        + pickBtn + '</div>'
        + openCards.map(function(c){
            return '<div class="card"><div style="font-weight:700">'+esc(c.title)+'</div>'
              + (c.text?'<div style="margin-top:6px;color:#475569;white-space:pre-wrap">'+esc(c.text)+'</div>':'')
              + cardAnswerBlock(c, 'jdans_', 'detail')+'</div>';
          }).join('')
      : '';

    const stoppable = ['queued','running','waiting'].indexOf(shownStatus) >= 0;
    const durSec = Number(j.run_sec || 0);
    const durText = durSec ? (durSec < 60 ? durSec.toFixed(1)+'s' : Math.floor(durSec/60)+'m '+String(Math.round(durSec%60)).padStart(2,'0')+'s') : '—';
    const artifactN = (d.deliverables && d.deliverables.counts && d.deliverables.counts.confirmed) || 0;
    const jdSummary = '<div class="jd-summary">'
      + '<div class="jd-kpi"><span>状态</span><b class="'+(shownStatus==='failed'?'bad':(shownStatus==='done'?'ok':''))+'">'+esc(({queued:'排队中',running:'运行中',waiting:'等拍板',done:'完成',failed:'失败',stopped:'已停止'})[shownStatus]||shownStatus||'')+'</b><em>'+esc(triggerTag(j).replace(/<[^>]+>/g,''))+'</em></div>'
      + '<div class="jd-kpi"><span>耗时</span><b>'+esc(durText)+'</b><em>'+esc(j.start_label||j.started||'')+'</em></div>'
      + '<div class="jd-kpi"><span>轮次</span><b>'+rounds.length+'</b><em>第 '+esc(String(j.hop||1))+' 跳</em></div>'
      + '<div class="jd-kpi"><span>本轮改动</span><b>'+artifactN+'</b><em>已确认文件</em></div>'
      + '</div>';
    const footMeta = document.getElementById('jdFootMeta');
    if(footMeta) footMeta.textContent = 'RUN '+j.id+' · ' + (document.documentElement.lang==='en' ? 'every run is archived; closing keeps the evidence' : '每一轮执行都留档，关闭不丢证据');
    document.getElementById('jobDetail').innerHTML = jdSummary +
      '<div class="jd-head"><span class="mono jd-id">'+esc(j.id)+'</span>'+statusTag(shownStatus, j.stop_confirmed)
        + '<span class="muted">'+esc(j.rule)+' · '+esc(j.trigger_label||'')
        + ' · 创建 '+esc(j.created)+'</span>'
        + '<a class="btn sm" style="text-decoration:none;'+(stoppable?'':'margin-left:auto')+'" '
        + 'href="/api/jobs/'+encodeURIComponent(j.id)+'/export.md" download>导出 MD'
        + (rounds.length > 1 ? '（共 '+rounds.length+' 轮）' : '') + '</a>'
        + (stoppable
            ? '<button class="btn sm danger" style="margin-left:auto" onclick="stopJobFromDetail(\''
              + esc(stopId) + '\')">停止'+stopLabel+'</button>' : '')
        + '</div>'
    + srcBar
    + dataBlk
    + chatBlk
    + answerBlk
    + delivBlk
    + '<div class="sect-h">执行轨迹 <span class="muted">· '+rounds.length+' 轮'
      + (rounds.length > 1 && d.chain_total_text ? ' · 合计 '+esc(d.chain_total_text)
         + (d.chain_open ? '（含进行中的一轮）' : '') : '')+'</span></div>'
    + (roundsHtml ? '<div class="tl">'+roundsHtml+'</div>'
        : '<div class="empty">这轮还没产生轨迹</div>')
    + (termFold
        ? '<div class="sect-h">执行日志 <span class="muted">· iCode 的 stdout / stderr'
          + (hasLog ? ' · 可下载完整日志' : ' · 这一轮暂无日志文件') + '</span></div>'
          + termFold
        : '')
    + '<details class="tech" ontoggle="toggleTech(this, \''+consoleId+'\')">'
      + '<summary>技术细节（命令 / 提示词 / 事实链）</summary>'
      + techField('执行命令（提示词用 {prompt} 占位）', j.command, true)
      + techField('Agent / 角色 / 工作目录', (j.agent||'-')
          + (j.agent_type ? ' · -a '+j.agent_type : '') + ' · ' + (j.cwd||'-'), true)
      + techField('所属目标 / 执行步骤', j.goal_id
          ? (j.goal_id + (j.task_id ? ' / ' + j.task_id : '')) : '（独立执行，不属于目标）', true)
      + techField('提示词', j.prompt)
      + (j.error ? techField('本轮错误', j.error) : '')
      + '<div class="field"><label>完整响应文件</label><div class="mono" style="font-size:12px;word-break:break-all">'
        + (j.response_file
            ? esc(j.response_file) + ' · <a href="/api/jobs/' + encodeURIComponent(j.id)
              + '/response.txt" download>下载全文</a>'
            : '<span class="muted">这一轮没有响应文件（旧记录或落盘失败）</span>')+'</div></div>'
      + techField('本轮原始响应（含回执块）', j.output, true)
      + '<div class="field"><label>事实链（why）</label><div class="chain">'
      + (facts || '（无记录）')+'</div></div>'
    + '</details>';

    document.getElementById('jobMask').classList.add('on');
  }catch(e){ toast('加载详情失败：'+e.message); }
}
async function loadJobConsole(id){
  const el = document.getElementById('jobTerm');
  if(!el || JOB_TERM_ID !== id) return;
  const st = document.getElementById('jobTermState');
  const fold = document.getElementById('jobTermFold');
  if(!fold || !fold.open){ JOB_TERM_ID = ''; return; }
  try{
    const d = await api('/api/jobs/' + encodeURIComponent(id) + '/console');
    if(!document.getElementById('jobTerm') || JOB_TERM_ID !== id) return;
    const foldNow = document.getElementById('jobTermFold');
    if(!foldNow || !foldNow.open){ JOB_TERM_ID = ''; return; }
    const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 40;
    const labels = {queued:'等待进程启动', running:'运行中', waiting:'等拍板',
                    done:'已完成', failed:'失败', cancelled:'已停止'};
    if(st){
      const label = d.stopping ? '停止中…' : (labels[d.status] || d.status);
      st.textContent = label;
      st.className = 'term-state' + (d.stopping ? ' stop' : (d.running ? ' on' : ''));
    }
    el.textContent = d.content || (d.running ? '等待进程输出…' : '这条记录没有终端输出。');
    if(nearBottom) el.scrollTop = el.scrollHeight;
  }catch(e){
    if(st) st.textContent = '读取失败';
  }
}
function startJobConsole(id){
  JOB_TERM_ID = id;
  loadJobConsole(id);
}
function refreshJobConsole(){
  if(JOB_TERM_ID) loadJobConsole(JOB_TERM_ID);
}
function stopJobConsole(){
  JOB_TERM_ID = '';
}
function toggleJobConsole(el, id){
  if(el.open) startJobConsole(id);
  else stopJobConsole();
}
function toggleTech(el, id){
  if(!el.open){ stopJobConsole(); return; }
  const fold = el.querySelector('.term-fold');
  if(fold && fold.open) startJobConsole(id);
}
function closeJob(){
  stopJobConsole();
  document.getElementById('jobMask').classList.remove('on');
}
function stopJobFromDetail(id){ stopJob(id, function(){ closeJob(); }); }

// 通知里点开的链接会带 ?job=<id> / ?card=<id>：直接跳到那条任务/待拍板，省得自己翻
function openFromQuery(){
  const q = new URLSearchParams(location.search);
  const job = q.get('job');
  const card = q.get('card');
  const goal = q.get('goal');
  if(job){ switchPanel('jobs'); viewJob(job); return; }
  if(card){ switchPanel('cards'); }
  if(goal){ location.href = '/v3/'; return; }
  if(q.get('panel') === 'workbench'){ location.href = '/v3/'; return; }
}

function updateSystemPromptCount(){
  const el = document.getElementById('systemPrompt');
  const out = document.getElementById('systemPromptCount');
  if(!el || !out) return;
  out.textContent = (el.value || '').length + ' / ' + (el.maxLength > 0 ? el.maxLength : 4000);
}

async function saveSystemPrompt(){
  const el = document.getElementById('systemPrompt');
  if(!el || !cfgCache) return;
  const text = (el.value || '').trim();
  const limit = parseInt(el.maxLength || 4000, 10);
  if(text.length > limit){ toast('系统提示词最多 ' + limit + ' 个字符'); return; }
  if(text === (cfgCache.systemPrompt || '')){ toast('系统提示词没有改动'); return; }
  try{
    const d = await api('/api/config', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({systemPrompt:text})});
    toast(d.message || '系统提示词已保存');
  }catch(e){ toast('保存失败：' + e.message); }
  loadConfig();
}

function resetSystemPrompt(){
  const el = document.getElementById('systemPrompt');
  if(!el || !cfgCache) return;
  el.value = cfgCache.systemPromptDefault || '';
  updateSystemPromptCount();
  toast('已填回默认系统提示词，点「保存系统提示词」后生效');
}

const TPL_OPEN = '{' + '{';
const TPL_CLOSE = '}' + '}';
function tplToken(name){ return TPL_OPEN + name + TPL_CLOSE; }

const PROMPT_TEMPLATE_FIELDS = [
  {key:'contract', id:'tplContract'},
  {key:'automationDiscipline', id:'tplAutomationDiscipline'},
];

function updateTemplateCount(key){
  const meta = PROMPT_TEMPLATE_FIELDS.find(x => x.key === key);
  if(!meta) return;
  const el = document.getElementById(meta.id);
  const out = document.getElementById('tplCount-' + key);
  if(!el || !out) return;
  out.textContent = (el.value || '').length + ' / ' + (el.maxLength > 0 ? el.maxLength : 8000);
}

function resetPromptTemplate(key){
  const meta = PROMPT_TEMPLATE_FIELDS.find(x => x.key === key);
  if(!meta || !cfgCache) return;
  const el = document.getElementById(meta.id);
  if(!el) return;
  el.value = ((cfgCache.promptTemplatesDefault || {})[key] || '');
  updateTemplateCount(key);
  toast('已填回默认模板，点「保存提示词模板」后生效');
}

function resetAllPromptTemplates(){
  if(!cfgCache) return;
  PROMPT_TEMPLATE_FIELDS.forEach(meta => {
    const el = document.getElementById(meta.id);
    if(el) el.value = ((cfgCache.promptTemplatesDefault || {})[meta.key] || '');
    updateTemplateCount(meta.key);
  });
  toast('已全部填回默认模板，点「保存提示词模板」后生效');
}

function loadPromptTemplates(d){
  PROMPT_TEMPLATE_FIELDS.forEach(meta => {
    const el = document.getElementById(meta.id);
    if(!el) return;
    el.value = ((d.promptTemplates || {})[meta.key] || '');
    el.maxLength = d.promptTemplateLimit || 8000;
    updateTemplateCount(meta.key);
    const needEl = document.getElementById('tplRequired-' + meta.key);
    if(needEl){
      const need = ((d.promptTemplateRequired || {})[meta.key] || []);
      needEl.textContent = need.length
        ? '必须保留：' + need.map(tplToken).join('、')
        : '';
    }
  });
}

async function savePromptTemplates(){
  if(!cfgCache) return;
  const body = {};
  const limit = cfgCache.promptTemplateLimit || 8000;
  for(const meta of PROMPT_TEMPLATE_FIELDS){
    const el = document.getElementById(meta.id);
    if(!el) continue;
    const text = (el.value || '').trim();
    if(!text){ toast('提示词模板不能为空；要恢复默认请点「恢复默认」'); return; }
    if(text.length > limit){ toast('单个提示词模板最多 ' + limit + ' 个字符'); return; }
    if(meta.key === 'contract' && !/agent[-_]autoloop/.test(text)){
      toast('输出约定必须保留 agent-autoloop 标记'); return;
    }
    const need = ((cfgCache.promptTemplateRequired || {})[meta.key] || []);
    const missing = need.filter(x => text.indexOf(tplToken(x)) < 0);
    if(missing.length){
      toast('必须保留变量：' + missing.map(tplToken).join('、')); return;
    }
    const old = ((cfgCache.promptTemplates || {})[meta.key] || '');
    if(text !== old) body[meta.key] = text;
  }
  if(!Object.keys(body).length){ toast('提示词模板没有改动'); return; }
  const msg = document.getElementById('tplMsg');
  if(msg) msg.textContent = '保存中…';
  try{
    const d = await api('/api/config', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({promptTemplates:body})});
    if(msg) msg.textContent = '';
    toast(d.message || '提示词模板已保存');
  }catch(e){
    if(msg) msg.textContent = '';
    toast('保存失败：' + e.message);
  }
  loadConfig();
}

async function loadConfig(){
  if(ROLE !== 'admin') return;   // 临时令牌不碰参数接口，后端也会 403
  try{
    const d = await api('/api/config');
    cfgCache = d;
    const set = (id, text) => { const e = document.getElementById(id); if(e) e.textContent = text; };
    const i = document.getElementById('maxConc');
    if(i){ i.value = d.maxConcurrent; i.max = d.maxConcurrentLimit || 8; }
    const r = document.getElementById('retentionDays');
    if(r){ r.value = (d.retentionDays == null ? 30 : d.retentionDays); }
    const at = document.getElementById('agentTimeout');
    if(at){ at.value = (d.agentTimeout || 600); if(d.agentTimeoutMax) at.max = d.agentTimeoutMax; }
    const bk = document.getElementById('backupKeep');
    if(bk){ bk.value = (d.backupKeep || 30); if(d.backupKeepLimit) bk.max = d.backupKeepLimit; }
    const ll = document.getElementById('logLevel');
    if(ll){ ll.value = (d.logLevel || 'info'); }
    const pv = document.getElementById('pythonVenv');
    if(pv){ pv.value = (d.pythonVenv || ''); }
    const ct = document.getElementById('checkTimeout');
    if(ct){ ct.value = (d.checkTimeout || 300); }
    const au = document.getElementById('cfgAuth');
    if(au){ au.value = d.requireAuth ? 'on' : 'off'; }
    const no = document.getElementById('negativeOptions');
    if(no){ no.value = (d.negativeOptions || []).join(', '); }
    const sp = document.getElementById('systemPrompt');
    if(sp){
      sp.value = d.systemPrompt || '';
      sp.maxLength = d.systemPromptLimit || 4000;
      updateSystemPromptCount();
    }
    loadPromptTemplates(d);
    const nbi = document.getElementById('negativeBuiltin');
    if(nbi){ nbi.textContent = (d.negativeBuiltin || []).join('、'); }
  }catch(e){ /* 配置接口拿不到不影响其它功能 */ }
  loadIngress();   // 外部事件入口的准入也在这页
  loadFilewatchInterval();   // 文件扫描间隔也在这页
}

// 页脚的版本、数据目录、可用 Agent 是只读信息，临时令牌也看得到
async function loadAbout(){
  try{
    const d = await api('/api/about');
    const set = (id, text) => { const e = document.getElementById(id); if(e) e.textContent = text; };
    set('footVer', 'v' + (d.version || '-'));
    set('footHome', d.home || '-');
    // 页脚也会出现在英文界面，这里走 window.t，别把中文写死
    set('footAgents', (d.agents && d.agents.length) ? d.agents.join(' / ')
      : (window.t ? window.t('（未配置）', '(not set)') : '（未配置）'));
  }catch(e){}
}

// 一个保存按钮，把页面上所有参数一起提交；没有改动就不白写盘
async function saveSettings(){
  const ci = document.getElementById('maxConc');
  const ri = document.getElementById('retentionDays');
  const at = document.getElementById('agentTimeout');
  const bk = document.getElementById('backupKeep');
  const ll = document.getElementById('logLevel');
  const no = document.getElementById('negativeOptions');
  const pvi = document.getElementById('pythonVenv');
  const cti = document.getElementById('checkTimeout');
  const max = parseInt(ci.max || 8, 10);
  const n = parseInt(ci.value, 10);
  const days = parseInt(ri.value, 10);
  const to = parseInt(at.value, 10);
  const maxTo = parseInt(at.max || 86400, 10);
  const keep = parseInt(bk.value, 10);
  const maxKeep = parseInt(bk.max || 365, 10);
  if(!(n >= 1) || n > max){ toast('并发数要在 1 到 ' + max + ' 之间'); return; }
  if(isNaN(days) || days < 0 || days > 3650){
    toast('保留天数要在 0 到 3650 之间（0 = 永不清理）'); return; }
  if(isNaN(to) || to < 10 || to > maxTo){
    toast('单任务超时要在 10 到 ' + maxTo + ' 秒之间'); return; }
  if(isNaN(keep) || keep < 1 || keep > maxKeep){
    toast('备份保留份数要在 1 到 ' + maxKeep + ' 之间'); return; }
  const neg = (no.value || '').trim()
    ? no.value.split(/[,，、]/).map(s => s.trim()).filter(Boolean) : [];
  if(neg.some(x => x.length > 20)){ toast('单个否定词别超过 20 个字'); return; }
  const lv = ll.value || 'info';
  const pv = (pvi && pvi.value || '').trim();
  if(pv && !/^\//.test(pv)){ toast('虚拟环境路径要填绝对路径（以 / 开头），留空表示用系统 python'); return; }
  const cto = parseInt(cti && cti.value || '300', 10);
  if(isNaN(cto) || cto < 5 || cto > 86400){
    toast('检查点超时要在 5 到 86400 秒之间'); return; }

  const body = {};
  if(!cfgCache || n !== cfgCache.maxConcurrent) body.maxConcurrent = n;
  if(!cfgCache || days !== cfgCache.retentionDays) body.retentionDays = days;
  if(!cfgCache || to !== cfgCache.agentTimeout) body.agentTimeout = to;
  if(!cfgCache || keep !== cfgCache.backupKeep) body.backupKeep = keep;
  if(!cfgCache || lv !== (cfgCache.logLevel || 'info')) body.logLevel = lv;
  if(!cfgCache || pv !== (cfgCache.pythonVenv || '')) body.pythonVenv = pv;
  if(!cfgCache || cto !== (cfgCache.checkTimeout || 300)) body.checkTimeout = cto;
  const au = document.getElementById('cfgAuth');
  const authOn = !au || au.value !== 'off';
  if(!cfgCache || authOn !== !!cfgCache.requireAuth) body.requireAuth = authOn;
  if(!cfgCache || JSON.stringify(neg) !== JSON.stringify(cfgCache.negativeOptions || []))
    body.negativeOptions = neg;
  if(!Object.keys(body).length){ toast('没有改动'); return; }
  try{
    const d = await api('/api/config', {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const note = document.getElementById('cfgAuthNote');
    if(d.generatedToken && note){
      note.style.display = '';
      note.textContent = '已生成主口令：' + d.generatedToken
        + '（明文只显示这一次，config.json 里只存哈希；当前浏览器已自动登录，换设备时用它登录）';
    }
    toast(d.message || '已保存');
  }catch(e){ toast('保存失败：' + e.message); }
  loadConfig();
}


