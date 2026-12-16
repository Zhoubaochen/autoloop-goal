
const ACTOR_KEY='fx_actor';
const S={view:'projects',projects:[],pid:'',project:null,tickets:[],tid:'',detail:null,
  prechecks:[],actor:localStorage.getItem(ACTOR_KEY)||'local',users:[],q:'',filter:'all',
  timer:null,sheet:false,errcode:'',errhint:'',projEditing:false,
  issues:null,issuePick:[],issueState:'open',issueRepo:'',issueErr:null,
  chat:[],chatChips:[],chatBusy:false,chatPid:''};
const LABEL={queued:'未开工',implementing:'进行中',ci_running:'测试中',reviewing:'代码复核中',cancelled:'已终止',
  awaiting_gate:'待人工复核',
  failed:'中断',
  changes_requested:'待改',ready_to_merge:'可合并',merged:'已合并',blocked:'阻塞',held:'已暂停'};
const TONE={queued:'',implementing:'blue',ci_running:'amber',reviewing:'amber',awaiting_gate:'amber',cancelled:'red',
  failed:'red',
  changes_requested:'red',ready_to_merge:'green',merged:'green',blocked:'red',held:'amber'};
const LABEL_EN={queued:'Not started',implementing:'Running',ci_running:'Testing',reviewing:'Code review',cancelled:'Stopped',
  awaiting_gate:'Awaiting review',
  failed:'Interrupted',
  changes_requested:'Changes requested',ready_to_merge:'Ready to merge',merged:'Merged',blocked:'Blocked',
  held:'Paused'};
/* 流水线五段：前两段只出文档，必须人工复核才往下走 */
const STAGES=[{k:'analysis',zh:'需求分析',en:'Analysis'},{k:'design',zh:'方案设计',en:'Design'},
  {k:'dev',zh:'开发',en:'Build'},{k:'test',zh:'测试',en:'Test'},{k:'merge',zh:'合并',en:'Merge'}];
const STAGE_ZH={analysis:'需求分析',design:'方案设计',dev:'开发',test:'测试',merge:'合并'};
/* 这几种状态可以直接再开一轮；跑动中、待复核、已合并的只给「查看」 */
const CANRUN=['queued','blocked','changes_requested'];

function $(id){return document.getElementById(id);}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));}
function en(){return !!(window.AutoLoopI18n&&window.AutoLoopI18n.lang==='en');}
function T(zh,x){return window.t?window.t(zh,x):zh;}
function L(s){return en()?(LABEL_EN[s]||LABEL[s]||s):(LABEL[s]||s);}
function who(id){const u=(S.users||[]).find(x=>x.id===id);return u?u.name:(id||'本地');}
function api(path,opt){
  const o=Object.assign({headers:{'Content-Type':'application/json','X-Factory-Actor':S.actor}},opt||{});
  return fetch(path,o).then(async r=>{
    const d=await r.json().catch(()=>({ok:false,error:'HTTP '+r.status,code:'http_'+r.status,hint:''}));
    if(!d.ok){const e=new Error(d.error||'请求失败');e.code=d.code||'';e.hint=d.hint||'';throw e;}
    return d;});
}
function fmt(t){return String(t||'').replace('T',' ').slice(0,16);}
function hm(t){const s=fmt(t);return s.slice(11,16)||s;}
function netLine(t){
  const pr=t.pr||{};
  if(!pr.head_sha)return '还没有可合并的提交';
  const at=(t.attemptsDetail||[]).slice(-1)[0]||{};
  const files=(at.changes||[]);
  if(!files.length){
    // 本轮 head 已等于对比点、diff 变空时，退回 PR 元数据的文件数，别让「净改动 0 文件」和「3 文件」互相打架
    const n=Number(pr.files||0);
    return n?`本单累计改动 ${n} 文件`:'净改动 0 文件';
  }
  const head=`净改动 ${files.length} 文件`;
  return head+' · '+files.slice(0,2).map(f=>esc(f)).join('、')+(files.length>2?' …':'');
}

/* ---------- 视图切换 ---------- */
function go(view){S.view=view;S.errcode='';render();}
function render(){
  if(S.view==='projects'){renderProjects();}
  else if(S.view==='dash'){renderDash();}
  else {renderTicket();}
  $('sheet').innerHTML=S.sheet?(S.sheet==='issue'?renderIssueSheet():S.sheet==='ticketEdit'?renderEditSheet():renderSheet()):'';
  renderCrumb();
  const sel=$('actorSelect');
  if(sel.options.length!==S.users.length){
    sel.innerHTML=S.users.map(u=>`<option value="${esc(u.id)}">${esc(u.name)}</option>`).join('');
  }
  sel.value=S.actor;
  $('actorAvatar').textContent=who(S.actor).slice(0,1);
}
function renderCrumb(){
  const p=S.project;
  if(S.view==='projects'||!p){$('crumb').innerHTML='autoloop / <b>软件工厂</b>';return;}
  if(S.view==='dash'){$('crumb').innerHTML='<a href="#" onclick="go(\'projects\');return false;" style="color:inherit;text-decoration:none">软件工厂</a> / <b>'+esc(p.name||p.id)+'</b>';return;}
  $('crumb').innerHTML='<a href="#" onclick="go(\'projects\');return false;" style="color:inherit;text-decoration:none">软件工厂</a> / <a href="#" onclick="backToProject();return false;" style="color:inherit;text-decoration:none">'+esc(p.name||p.id)+'</a> / <b>'+esc(S.tid)+'</b>';
}

/* ---------- 一级：项目卡片 ---------- */
function repoShort(r){const s=String(r||'');return s.split(/[\\/]/).filter(Boolean).pop()||s;}
function renderProjects(){
  const cards=S.projects.map(p=>`<div class="fx-pcard" onclick="openProject('${esc(p.id)}')">
    <button class="fx-del" type="button" title="${T('删除项目','Delete project')}" onclick="event.stopPropagation();delProject('${esc(p.id)}','${esc(p.name||p.id)}')">×</button>
    <h3>${esc(p.name||p.id)}</h3>
    <div class="rp" title="${esc(p.repo||'')}">${esc(repoShort(p.repo))} · ${esc(p.baseBranch||'main')}</div>
    <div class="k"><div>${T('工单','Tickets')}<b>${(p.tickets||[]).length}</b></div>
    <div>${T('可合并','Ready')}<b>${(p.tickets||[]).filter(t=>t.status==='ready_to_merge').length}</b></div>
    <div>${T('已合并','Merged')}<b>${(p.tickets||[]).filter(t=>t.status==='merged').length}</b></div></div></div>`).join('');
  $('view').innerHTML=`<div class="fx-title"><div><h1>${T('软件工厂','Software factory')}</h1></div></div>
    ${chatCard()}
    <div class="fx-cards">${cards}<div class="fx-pcard new" onclick="openProjForm()">+ ${T('新建项目','New project')}</div></div>`;
}

/* ---------- 首页对话框：一句话操作 ---------- */
function chatCard(){
  const msgs=(S.chat||[]).map(m=>`<div class="fx-msg ${m.role==='me'?'me':(m.bad?'bot bad':'bot')}"><div class="b">${esc(m.text)}</div></div>`).join('');
  const chips=(S.chatChips||[]).map(c=>`<button class="fx-chip" type="button" data-t="${esc(c.text)}" onclick="chatChip(this.dataset.t)">${esc(c.label)}</button>`).join('');
  const cur=S.chatPid||'';
  const opts=`<option value=""${cur?'':' selected'}>${T('全部项目（按说法判断）','All projects')}</option>`+
    (S.projects||[]).map(p=>`<option value="${esc(p.id)}"${cur===p.id?' selected':''}>${esc(p.name||p.id)}</option>`).join('');
  const intro=(S.chat||[]).length?'':`<div class="fx-msg bot"><div class="b">${T('先在上面选项目，再说一句要干什么：建单、开工、停掉、通过或退回、合并、同步 issue。','Pick a project above, then say what to do: create, run, stop, approve or reject, merge, sync issues.')}</div></div>`;
  return `<div class="fx-card" style="margin-bottom:16px">
    <div class="fx-ch"><h2>${T('对话操作','Ask to act')}</h2>
      <span style="font-size:12px;color:var(--muted)">${T('一句话一次操作，回复里会说清动了哪条工单','One sentence, one action - the reply names the ticket')}</span></div>
    <div class="fx-cb">
      <div class="fx-msgs" id="chatMsgs">${intro}${msgs}</div>
      <div class="fx-chips">${chips}</div>
      <div class="fx-chat-row">
        <select id="chatProj" title="${T('这次操作作用到哪个项目','Which project this applies to')}" onchange="chatPickProj(this.value)">${opts}</select>
        <input id="chatInput" placeholder="${T('比如：给导出功能建个工单，要求能选时间范围','e.g. create a ticket for exporting with a date range')}"
          onkeydown="if(event.key==='Enter'){event.preventDefault();chatSend();}">
        <button class="btn primary" type="button" onclick="chatSend()" ${S.chatBusy?'disabled':''}>${S.chatBusy?T('Agent 在理解…','Agent thinking…'):T('发送','Send')}</button>
      </div>
    </div></div>`;
}
function chatPickProj(pid){S.chatPid=pid||'';}
function chatChip(text){
  const el=$('chatInput');if(el)el.value=text;
  chatSend();
}
function chatSend(){
  const el=$('chatInput');
  const text=el?(el.value||'').trim():'';
  if(!text||S.chatBusy)return;
  if(el)el.value='';
  S.chat.push({role:'me',text});
  S.chatBusy=true;render();
  S.chat.push({role:'bot',text:T('交给 Agent 理解，稍等…','Handing to the agent…')});render();
  api('/factory/api/assistant',{method:'POST',body:JSON.stringify({text,project:S.chatPid||'',ticket:S.tid||'',actor:S.actor})})
    .then(d=>{
      S.chat.pop();
      S.chat.push({role:'bot',text:d.reply||'已处理'});
      S.chatBusy=false;render();
      if(d.refresh){return reloadProjects();}
    })
    .catch(e=>{
      S.chat.pop();
      S.chat.push({role:'bot',bad:true,text:e.message+(e.hint?'\n'+e.hint:'')});
      S.chatBusy=false;render();
    })
    .then(()=>{const box=$('chatMsgs');if(box)box.scrollTop=box.scrollHeight;});
}

/* ---------- 二级：项目仪表盘 ---------- */
function renderDash(){
  const p=S.project||{}, ts=S.tickets||[];
  const ready=ts.filter(t=>t.status==='ready_to_merge').length;
  const inReview=ts.filter(t=>t.status==='ready_to_merge'&&p.requireHumanReview&&!(t.human_review&&t.human_review.decision==='approve'&&t.human_review.head_sha===((t.pr||{}).head_sha)&&t.human_review.reviewer!==t.author)).length;
  const merged=ts.filter(t=>t.status==='merged').length;
  const rows=filtered();
  $('view').innerHTML=`<div class="fx-title">
    <div><h1>${esc(p.name||p.id||'')}</h1>
      <div class="fx-meta"><span title="${esc(p.repo||'')}">${T('仓库','Repo')} <b>${esc(p.repo||'')}</b></span>
      <span>${T('基线','Base')} <b>${esc(p.baseBranch||'main')}</b></span>
      <span>Agent <b>${esc(p.agent||'默认')}</b></span></div>
    </div>
    <div class="fx-tools">
      <span class="fx-sw" onclick="toggleHumanReview()"><span class="track ${p.requireHumanReview?'on':''}"></span>${T('要求他人复核','Others must approve')}</span>
      <button class="btn" type="button" onclick="openIssueSheet()">${T('拉取','Pull')}</button>
      <button class="btn" type="button" onclick="syncAllIssues()">${T('同步','Sync')}</button>
      <button class="btn" type="button" onclick="openProjForm()">${T('编辑','Edit')}</button>
      <button class="btn danger" type="button" onclick="delProject('${esc(p.id)}','${esc(p.name||p.id)}')">${T('删除项目','Delete')}</button>
      <button class="btn primary" type="button" onclick="openTicketForm()">${T('新建工单','New ticket')}</button>
    </div></div>
  <div class="fx-kpis">
    <div class="fx-kpi"><label>${T('工单','Tickets')}</label><div class="v">${ts.length}</div></div>
    <div class="fx-kpi"><label>${T('可合并','Ready')}</label><div class="v">${ready}</div></div>
    <div class="fx-kpi"><label>${T('待复核','In review')}</label><div class="v">${inReview}</div></div>
    <div class="fx-kpi"><label>${T('已合并','Merged')}</label><div class="v">${merged}</div></div>
  </div>
  <div class="fx-pills">
    <span class="fx-pill ${S.filter==='all'?'on':''}" onclick="setFilter('all')">${T('全部','All')}</span>
    <span class="fx-pill ${S.filter==='mine'?'on':''}" onclick="setFilter('mine')">${T('我提的','Mine')}</span>
    <span class="fx-pill ${S.filter==='review'?'on':''}" onclick="setFilter('review')">${T('待我复核','To review')}</span>
  </div>
  <div class="fx-card">${rows.length?`<table class="fx-table">
    <tr><th style="width:34%">${T('工单','Ticket')}</th><th>${T('作者','Author')}</th><th>${T('状态','Status')}</th>
      <th>${T('改动','Changes')}</th><th>${T('尝试','Attempts')}</th><th style="width:88px">${T('操作','Action')}</th></tr>
    ${rows.map(t=>`<tr class="click" onclick="openTicket('${esc(t.id)}')">
      <td><span class="fx-tmain">${esc(t.title)}</span><span class="fx-tid">${esc(t.id)}<span style="margin:0 6px">·</span>${srcTag(t)}</span></td>
      <td>${esc(who(t.author))}</td>
      <td><span class="fx-tag ${statusOf(t,p).c}">${statusOf(t,p).t}</span></td>
      <td style="font-family:'Fragment Mono',monospace;color:var(--muted)">${t.pr&&t.pr.files?t.pr.files+' '+T('文件','files'):'—'}</td>
      <td>${t.attempts?t.attempts+' '+T('次','x'):'—'}</td>
      <td>${CANRUN.includes(t.status)?`<button class="fx-run" type="button" onclick="event.stopPropagation();runAttempt('${esc(t.id)}')">${T('跑一轮','Run')}</button>`
        :(t.status==='awaiting_gate'?`<button class="fx-run" type="button" onclick="event.stopPropagation();openTicket('${esc(t.id)}')">${T('去复核','Review')}</button>`
        :`<button class="fx-run" type="button" onclick="event.stopPropagation();openTicket('${esc(t.id)}')">${T('查看','Open')}</button>`)}</td></tr>`).join('')}
  </table>`:`<div class="fx-empty">${S.filter==='review'?T('没有待你复核的工单','Nothing to review'):T('没有匹配的工单','No tickets')}</div>`}</div>`;
}
function filtered(){
  const ts=S.tickets||[];
  if(S.filter==='mine')return ts.filter(t=>t.author===S.actor);
  if(S.filter==='review')return ts.filter(t=>t.author!==S.actor&&t.status==='ready_to_merge');
  const q=S.q;
  return ts.filter(t=>!q||((t.title||'')+' '+t.id).toLowerCase().includes(q));
}
function setFilter(f){S.filter=f;render();}
function filterTickets(v){S.q=(v||'').trim().toLowerCase();if(S.view==='dash')render();}

/* ---------- 三级：工单详情 ---------- */
function stageName(k,en_){
  const s=STAGES.find(x=>x.k===k);
  if(!s)return k||'';
  return en_?s.en:s.zh;
}
/* 项目要求他人复核时，测试通过也只是「等你复核批准」，不是「等你合并」 */
function needHumanReview(t,p){
  if(!p||!p.requireHumanReview||t.status!=='ready_to_merge')return false;
  const hr=t.human_review||{};
  const ok=hr.decision==='approve'&&hr.reviewer!==t.author&&hr.head_sha===((t.pr||{}).head_sha);
  return !ok;
}
function statusOf(t,p){
  const stg=stageName(t.stage,en());
  if(t.status==='merged')return{t:T('已合并','Merged'),c:'green'};
  if(t.status==='awaiting_gate')return{t:T('待复核 · '+(stg||''),'Review · '+(stg||'')),c:'amber'};
  if(needHumanReview(t,p))return{t:T('待复核 · 等你批准','Awaiting approval'),c:'amber'};
  if(t.status==='ready_to_merge')return{t:T('可合并','Ready to merge'),c:'green'};
  /* 只有真在跑的状态才带阶段名；没开工就只说没开工，不拿阶段名冒充进度 */
  if(['implementing','ci_running','reviewing'].includes(t.status)&&stg)
    return{t:stg+' · '+L(t.status),c:TONE[t.status]||''};
  return{t:L(t.status),c:TONE[t.status]||''};
}
/* 一句话说清「现在谁在动、动多久、下一步等谁」 */
function elapsedText(start){
  if(!start)return '';
  const sec=Math.max(0,Math.round((Date.now()-new Date(String(start).replace(' ','T')).getTime())/1000));
  if(!isFinite(sec))return '';
  const m=Math.floor(sec/60),s=sec%60;
  return (m>=60?(Math.floor(m/60)+'h'+(m%60)+'m'):(m+'m'+String(s).padStart(2,'0')+'s'));
}
function nowLine(t,p){
  const ats=S.ats||[],last=ats.slice(-1)[0]||{},stg=stageName(t.stage,en())||'';
  const n=last.attempt||0;
  const run=['implementing','ci_running','reviewing'].includes(t.status);
  const el=run?elapsedText(last.started_at):'';
  const idx=STAGES.findIndex(x=>x.k===t.stage);
  const nx=idx>=0&&idx<STAGES.length-1?STAGES[idx+1]:null;
  if(t.status==='merged')return{dot:'ok',txt:T('已合并进基线', 'Merged into base'),k:n?T('第 '+n+' 轮','round '+n):''};
  if(t.status==='ready_to_merge'&&needHumanReview(t,p))
    return{dot:'warn',txt:T('测试通过，等你复核批准', 'Tests passed, waiting for your approval'),
           k:T('你批了才能合并，批完再点「合并」','Approve first, then merge')};
  if(t.status==='ready_to_merge')return{dot:'ok',txt:T('测试通过，等你合并', 'Tests passed, waiting for your merge'),k:''};
  if(t.status==='awaiting_gate')return{dot:'warn',txt:T('第 '+n+' 轮已产出「'+stg+'」，等你复核', 'Round '+n+' produced "'+stg+'", waiting for you'),k:nx?T('通过后自动进入'+nx.zh,'Approve → '+nx.en):''};
  if(t.status==='held')return{dot:'warn',txt:T('已暂停：本轮跑完不再往下走', 'Paused: no further stage after this round'),k:T('点「继续」恢复','Click Resume')};
  if(t.status==='blocked')return{dot:'bad',txt:T('阻塞：'+(t.blocked||'本轮失败'), 'Blocked: '+(t.blocked||'failed')),k:''};
  if(t.status==='changes_requested')return{dot:'bad',txt:T('上一轮没通过'+(t.blocked?'：'+t.blocked:''), 'Last round failed'+(t.blocked?': '+t.blocked:'')),k:T('点「跑一轮」重做'+stg,'Run again → '+stg)};
  if(run)return{dot:'run',txt:T('第 '+n+' 轮 · '+(t.status==='ci_running'?'门禁检查':t.status==='reviewing'?'Agent 复核':'Agent 在改「'+stg+'」'), 'Round '+n+' · '+(t.status==='ci_running'?'gate checks':t.status==='reviewing'?'agent review':'agent on "'+stg+'"')),k:el?T('已跑 '+el,'running '+el):''};
  if(t.status==='queued')return{dot:'wait',txt:T('还没开工，这一单没人在跑', 'Not started, nothing is running'),k:T('点右上「跑一轮」从'+stg+'开始','Click Run to start '+stg)};
  return{dot:'wait',txt:L(t.status),k:''};
}
function backToProject(){ if(S.pid)openProject(S.pid); }
function renderTicket(){
  const t=S.detail||{},p=S.project||{},ats=S.ats||[];
  // 有轮次还在跑就以它为准：工单状态可能是上一轮刚回写的旧值，页面不能同时显示「未开工」和「第 N 次进行中」
  const live=ats.slice().reverse().find(a=>String(a.status||'')==='running');
  const te=live?{...t,status:'implementing',stage:(live.stage||t.stage)}:t;
  const st=statusOf(te,p),pr=t.pr||{};
  const running=['implementing','ci_running','reviewing'].includes(te.status);
  const last=ats.slice(-1)[0]||{};
  $('view').innerHTML=`<div class="fx-title">
    <div><div style="margin-bottom:6px"><a href="#" onclick="backToProject();return false;" style="font-size:13px;color:var(--muted);text-decoration:none">← ${T('返回工单列表','Back to tickets')}</a></div>
      <h1>${esc(t.title||'')}</h1>
      <div class="fx-net"><span>${esc(netLine({...t,attemptsDetail:ats}))}</span>
      ${issueLine(t)}
      ${last.commit?`<span>· ${T('第','round ')}${last.attempt}${T(' 次','')}</span>`:''}
      ${t.human_review&&t.human_review.reviewer?`<span>· ${esc(who(t.human_review.reviewer))} ${t.human_review.decision==='approve'?T('已批准','approved'):T('已打回','changes requested')}</span>`:''}
      <a href="#diff" onclick="jumpDiff();return false;">${T('看 diff →','See diff →')}</a></div>
    </div>
    <div class="fx-tools"><span class="fx-tag ${st.c}">${st.t}</span>
      <span style="font-size:13px;color:var(--muted);white-space:nowrap">${esc(who(t.author))} · ${ats.length} ${T('次','attempts')}</span>
      <button class="btn" type="button" onclick="openTicketEdit()" ${running?'disabled':''}>${T('编辑工单','Edit ticket')}</button>
      <button class="btn danger" type="button" onclick="delTicket('${esc(t.id)}','${esc(t.title)}')" ${running?'disabled':''}>${T('删除工单','Delete')}</button>
      ${srcOf(t)&&te.status!=='merged'?`<button class="btn" type="button" onclick="syncTicket()" ${running?'disabled':''}>${T('同步','Sync')}</button>`:''}
      <button class="btn" type="button" onclick="runAttempt('${esc(t.id)}')" ${(te.status==='merged'||te.status==='awaiting_gate'||running)?'disabled':''}>${T('再跑一轮','Run again')}</button>
      ${running?`<button class="btn danger" type="button" onclick="cancelRun()">${T('强制终止','Stop now')}</button>`:''}
      <button class="btn primary" type="button" onclick="openSheet()" ${(te.status==='merged'||te.status==='awaiting_gate'||running||te.status!=='ready_to_merge')?'disabled':''}>${T('合并到','Merge to')} ${esc(pr.base||p.baseBranch||'main')}</button>
    </div></div>
  ${renderFlow(te,p)}
  <div class="fx-cols">
    <div class="fx-card" id="rounds"><div class="fx-ch"><h2>${T('轮次','Attempts')}</h2><span style="font-size:12px;color:var(--muted)">${ats.length} ${T('次','')}</span></div>
      ${ats.length?ats.slice().reverse().map(a=>renderAttempt(a,t,p,ats)).join(''):`<div class="fx-empty">${T('还没跑过。','Not run yet.')}
        ${CANRUN.includes(t.status)?`<button class="fx-run" type="button" onclick="runAttempt('${esc(t.id)}')">${T('从'+stageName(t.stage||'analysis',false)+'开始跑','Start '+stageName(t.stage||'analysis',true))}</button>`:''}</div>`}
    </div>
    <div class="fx-card"><div class="fx-ch"><h2>${T('说明','Brief')}</h2><span style="font-size:12px;color:var(--muted)">${(t.acceptance||[]).length} ${T('条验收','checks')}</span></div>
      <div class="fx-cb fx-side">${t.brief?`<p style="margin:0">${esc(t.brief)}</p>${(t.acceptance||[]).length?'<div class="sep"></div>':''}`:''}
        ${(t.acceptance||[]).length?'<ol class="fx-acc">'+t.acceptance.map((x,i)=>`<li><b>${i+1}</b>${esc(x)}</li>`).join('')+'</ol>':`<p style="margin:0">${T('这条工单还没写验收条件','No acceptance yet')}</p>`}
        ${(t.addendum||[]).length?`<div class="sep"></div>
          <div style="font-size:12px;color:var(--muted)">${T('人工补充的需求点','Added requirements')} · ${(t.addendum||[]).length}</div>
          ${(t.addendum||[]).map(r=>`<p style="margin:6px 0 0">· ${esc(r.text)} <span style="font-size:11.5px;color:var(--muted)">${esc(fmt(r.at))}${r.by?' · '+esc(who(r.by)):''}</span></p>`).join('')}`:''}
      </div></div>
  </div>`;
}
function renderFlow(t,p){
  const ats=S.ats||[],cur=t.stage||'analysis',merged=t.status==='merged';
  const iCur=Math.max(0,STAGES.findIndex(x=>x.k===cur));
  const idxOf=k=>STAGES.findIndex(x=>x.k===k);
  const lastAt=k=>ats.filter(a=>a.stage===k).slice(-1)[0]||{};
  const stateOf=k=>{
    const i=idxOf(k);
    if(merged)return 'done';
    if(i<iCur)return 'done';
    if(i>iCur)return 'pending';
    if(t.status==='queued')return 'wait';
    if(t.status==='awaiting_gate')return 'gate';
    if(t.status==='held')return i===iCur?'gate':'pending';
    if(t.status==='blocked'||t.status==='changes_requested')return 'bad';
    if(t.status==='ready_to_merge')return k==='merge'?'gate':'done';
    return 'act';
  };
  const subOf=k=>{
    const a=lastAt(k),st=stateOf(k),tm=a.ended_at?hm(a.ended_at):'—';
    if(k==='merge'){
      if(merged)return [T('已进基线','In base branch'),(t.merge&&t.merge.at)?hm(t.merge.at):'—'];
      if(t.status==='ready_to_merge'&&needHumanReview(t,p))return [T('等你复核批准','Waiting for your approval'),'—'];
      if(t.status==='ready_to_merge')return [T('等你合并','Waiting for you'),'—'];
      return [T('待开始','Not started'),'—'];
    }
    if(st==='pending')return [T('待开始','Not started'),'—'];
    if(st==='wait')return [T('未开工','Not started'),'—'];
    if(st==='done')return [(a.attempt?T('第','round ')+a.attempt+T(' 轮通过',' ok'):T('已通过','Passed')),tm];
    if(st==='gate')return [t.status==='held'?T('等你继续','Waiting for you'):T('待你复核','Awaiting your review'),tm];
    if(st==='bad')return [a.status==='cancelled'?T('已终止','Stopped'):T('需重做','Needs redo'),tm];
    if(st==='act')return [T('第','round ')+(a.attempt||0)+T(' 轮在跑',' running'),a.started_at?T('已跑 ','')+elapsedText(a.started_at):'—'];
    return [T('待开始','Not started'),'—'];
  };
  const cells=STAGES.map(x=>{
    const st=stateOf(x.k),s=subOf(x.k);
    return `<div class="fx-st ${st}"><div class="h"><i></i>${T(x.zh,x.en)}</div>
      <div class="s">${esc(s[0])}</div><div class="t">${esc(s[1])}</div></div>`;
  }).join('');

  const nw=nowLine(t,p);
  const nowBar=`<div class="fx-now"><span class="dot ${nw.dot}"></span><span>${esc(nw.txt)}</span>
    ${nw.k?`<span class="k">· ${esc(nw.k)}</span>`:''}
    ${CANRUN.includes(t.status)?`<button class="fx-run run-btn" type="button" onclick="runAttempt('${esc(t.id)}')">${T('跑一轮','Run')}</button>`:''}</div>`;

  let gateBar='';
  if(t.status==='awaiting_gate'){
    const gk=(t.gate||{}).stage||cur;
    const nx=STAGES[Math.min(idxOf(gk)+1,STAGES.length-1)];
    gateBar=`<div class="fx-gate">
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;width:100%">
        <span class="lbl">${T((stageName(gk,false))+'的产物等你复核',(stageName(gk,true))+' output needs your review')}</span>
        <span class="dep" style="margin-left:auto">${T('有缺的就在下面补，会并入下一轮','Add missing points below; they join the next round')}</span>
        <button class="btn primary" type="button" onclick="gateAct('approve')">${T('通过，进入'+nx.zh,'Approve → '+nx.en)}</button>
        <button class="btn" type="button" onclick="gateAct('reject')">${T('退回重做','Reject &amp; redo')}</button>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;width:100%;flex:1 1 100%">
        <input id="gateNote" type="text" style="flex:1 1 300px;height:32px" placeholder="${T('退回时写清哪里不行（必填）','Reason (required when rejecting)')}">
        <input id="addNote" type="text" style="flex:1 1 300px;height:32px" placeholder="${T('还有需求没写到？补一条（回车即补并重跑）','Missing requirement? Add one (Enter adds &amp; reruns)')}"
          onkeydown="if(event.key==='Enter'){event.preventDefault();addNote(true);}">
        <button class="btn" type="button" onclick="addNote(true)">${T('补上并重跑','Add &amp; rerun')}</button>
        <button class="btn" type="button" onclick="addNote(false)">${T('只补不跑','Add only')}</button>
      </div></div>`;
  }

  const curAt=lastAt(cur);
  /* 开发/测试段的人工干预：暂停自动推进、打回前两段重做 */
  let opsBar='';
  if(!merged&&t.status!=='awaiting_gate'&&(cur==='dev'||cur==='test')){
    const hold=!!t.hold;
    const running=['implementing','ci_running','reviewing'].includes(t.status);
    const pauseBtn=hold
      ? `<button class="btn primary" type="button" onclick="resumeRun()">${T('继续','Resume')}</button>`
      : `<button class="btn" type="button" onclick="setHold(true)" ${running?'':'disabled'}>${T('暂停自动推进','Pause')}</button>`;
    opsBar=running
      ? `<div class="fx-gate"><span class="lbl">${T('本轮跑完才能打回','Wait for this round')}</span>
          <span class="dep">${T('只暂停下一步，不中断正在跑的 Agent','Pauses the next stage only')}</span>${pauseBtn}</div>`
      : `<div class="fx-gate"><span class="lbl">${hold?T('已暂停自动推进','Auto-advance paused'):T('人工干预','Manual control')}</span>
          <input id="rwNote" type="text" placeholder="${T('打回要改什么（必填）','Why send it back (required)')}">
          <button class="btn" type="button" onclick="rewindTo('design')">${T('打回方案设计','→ design')}</button>
          <button class="btn" type="button" onclick="rewindTo('analysis')">${T('打回需求分析','→ analysis')}</button>
          ${pauseBtn}</div>`;
  }

  const docBlock=(curAt&&curAt.artifact)?`<div class="fx-doc-h">${T('本阶段产物','Stage output')} · ${esc(stageName(cur))}
    <span>${T('第','round ')}${curAt.attempt}${T(' 轮','')}${curAt.ended_at?' · '+esc(fmt(curAt.ended_at)):''}</span></div>
    <div class="fx-doc">${esc(curAt.artifact)}</div>`:'';

  return `<div class="fx-card"><div class="fx-ch"><h2>${T('流水线','Pipeline')}</h2>
    <span style="font-size:12px;color:var(--muted)">${statusOf(t,p).t}</span></div>
    <div class="fx-stg">${cells}</div>${nowBar}${gateBar}${opsBar}${docBlock}</div>`;
}
function renderAttempt(a,t,p,ats){
  const last=ats[ats.length-1]||{};
  const isLast=a.attempt===last.attempt;
  const st=a.stage||'dev';
  const isDoc=(st==='analysis'||st==='design');
  const gateOk=((a.ci||{}).status)==='pass';
  let tag='',tone='',obs='';
  const stillRunning=(String(a.status||'')==='running')&&isLast;
  if(a.error){
    tag=L(a.status||'blocked');tone='red';obs=T('未通过','failed');
  }else if(stillRunning){
    tag=isDoc?T('写文档中','writing doc'):T('进行中','running');tone='amber';
    obs=a.started_at?T('已跑 ','' )+elapsedText(a.started_at):T('刚起步','just started');
  }else if(isDoc){
    const pending=isLast&&t.status==='awaiting_gate';
    tag=T(stageName(st,false),stageName(st,true))+' · '+(pending?T('待你复核','in review'):T('已复核','reviewed'));
    tone=pending?'amber':'green';
    obs=T('只产出文档','doc only');
  }else if(st==='test'){
    tag=gateOk?T('测试通过','tests passed'):T('测试未通过','tests failed');
    tone=gateOk?'green':'red';
    obs=gateOk?'退出码 0':((a.error_code==='agent_noop')?'没有文件变动':T('未通过','failed'));
  }else{
    const rv=a.review||{};
    if(a.commit&&rv.verdict==='approve'){ tag=T('已提交 · 复核通过','committed · approved'); tone='green'; obs='commit '+String(a.commit).slice(0,7); }
    else if(a.commit){ tag=T('已提交 · 复核打回','committed · changes requested'); tone='red'; obs='commit '+String(a.commit).slice(0,7); }
    else { tag=(isLast&&t.status==='implementing')?T('开发中','coding'):T('没有提交','no commit'); tone='amber'; obs=T('没有文件变动','no change'); }
  }
  const files=(a.changes||[]);
  let html=`<div class="fx-att" ${isLast?'id="diff"':''}>
    <div class="fx-att-h"><div class="l">${T('第','Attempt ')}${a.attempt}${T(' 次','')} <span class="fx-tag ${tone}">${esc(tag)}</span></div>
      <div class="r">${a.duration_sec||0}s · ${files.length} ${T('文件','files')} · ${esc((a.commit||'').slice(0,7))}</div></div>`;
  if(a.error) html+=errorBlock(a.error_code||'blocked',a.error,a.error_hint||'');
  if((a.ci||{}).status&&a.ci.status!=='idle'){
    html+=`<table class="fx-gt"><tr><th style="width:60px">${T('门禁','Gate')}</th><th style="width:70px">${T('结果','Result')}</th><th>${T('观测','Observed')}</th></tr>
      ${((a.ci.checks||[]).length?a.ci.checks:[{id:'—',status:gateOk?'pass':'fail',observed:obs}]).map(c=>`<tr><td style="font-family:'Fragment Mono',monospace">${esc(c.id)}</td><td>${esc(c.status)}</td><td style="color:var(--muted);font-family:'Fragment Mono',monospace">${esc(c.observed)}</td></tr>`).join('')}
    </table>`;
  }
  const rv=a.review||{};
  if(rv.status&&rv.status!=='not_run'&&rv.status!=='idle'){
    html+=`<div class="fx-rv ${rv.verdict==='approve'?'':'rej'}"><b>${T('Agent 复核','Agent review')} · ${esc(rv.verdict||rv.status)}</b>
      ${(rv.comments||[]).slice(0,2).map(c=>`<span class="m">${esc(c)}</span>`).join('')}</div>`;
  }
  if(isLast&&p.requireHumanReview){
    const hr=t.human_review||{};
    const sameRound=hr.head_sha&&hr.head_sha===((t.pr||{}).head_sha);
    if(hr.reviewer&&sameRound){
      const ok=hr.decision==='approve'&&hr.reviewer!==t.author;
      html+=`<div class="fx-rv ${ok?'':'warn'}"><b>${esc(who(hr.reviewer))} · ${hr.decision==='approve'?(ok?T('批准','approved'):T('批准（作者本人，无效）','approve by author (invalid)')):T('打回','changes requested')}</b>
        <span class="m">head_sha ${esc((hr.head_sha||'').slice(0,7))} · ${esc(fmt(hr.at))}</span>${hr.note?`<span class="m">${esc(hr.note)}</span>`:''}</div>`;
    }
    if(hr.reviewer&&!sameRound){
      html+=`<div class="fx-rv warn"><b>${T('旧批准已失效','Approval expired')}</b>
        <span class="m">${T('绑在','bound to')} ${esc((hr.head_sha||'').slice(0,7))} · ${T('本轮是','this round is')} ${esc(((t.pr||{}).head_sha||'').slice(0,7))}</span></div>`;
    }
    if(t.status!=='merged'){
      html+=`<div style="display:flex;gap:8px;margin:4px 0 10px">
        <button class="btn" type="button" onclick="humanReview('approve')">${T('以','as ')}${esc(who(S.actor))}${T('身份批准',' approve')}</button>
        <button class="btn" type="button" onclick="humanReview('request_changes')">${T('打回','Request changes')}</button></div>`;
    }
  }
  if(files.length){
    html+=`<div class="fx-chg"><div class="fx-chg-h"><span>${T('变动内容','Changes')}</span><span style="font-family:'Fragment Mono',monospace;color:var(--muted)">${esc(files.join(' · '))}</span></div>
      <div class="fx-diff" id="d${a.attempt}">${diffBody(a)}</div></div>`;
  }
  return html+'</div>';
}
function diffBody(a){
  const raw=String(a.patch||'');
  if(!raw.trim()){
    const first=String(a.diffstat||'').trim().split('\n')[0];
    return `<div class="hunk">${esc(first||T('这一轮没有留存补丁','no patch kept'))}</div>`;
  }
  const skip=/^(diff --git|index |new file mode|deleted file mode|similarity index|rename |--- |\+\+\+ )/;
  const rows=raw.split('\n').filter(l=>l!==''&&!skip.test(l)).slice(0,160).map(l=>{
    const cls=l.startsWith('@@')?'hunk':(l.startsWith('+')?'add':(l.startsWith('-')?'del':'ctx'));
    return `<div class="${cls}">${esc(l)}</div>`;
  }).join('');
  const more=a.patch_truncated?`<div class="hunk">${T('补丁还有更多行，这里只展开前 160 行','more lines')}</div>`:'';
  return rows+more;
}
function errorBlock(code,msg,hint){
  const title=String(msg||'').split(/[：:]/)[0].slice(0,60)||String(code);
  /* 短消息本身就是标题，再铺一行一样的正文就是纯噪音 */
  const body=String(msg||'').startsWith(title)?'':`<p>${esc(msg)}</p>`;
  return `<div class="fx-err" style="margin:0 0 10px"><h3>${esc(title)}<span>${esc(code)}</span></h3>
    ${body}${hint?`<p class="nx">${T('下一步：','Next: ')}${esc(hint)}</p>`:''}</div>`;
}
function jumpDiff(){const el=$('diff');if(el)el.scrollIntoView({block:'center',behavior:'smooth'});}

/* ---------- Gitee issue 来源 ---------- */
/* 列表拿到的是摘要（number 在顶层），详情拿到的是落盘结构（number 在 issue 里） */
function srcOf(t){
  const s=(t&&t.source)||{};
  const inner=s.issue||{};
  const number=s.number||inner.number||'';
  if(s.kind!=='issue'||!number)return null;
  return {...inner,...s,number,url:s.url||inner.url||'',state:s.state||inner.state||''};
}
function srcTag(t){
  const s=srcOf(t);
  if(!s)return `<span class="fx-src">${T('人工','Manual')}</span>`;
  return `<span class="fx-src issue">Gitee #${s.number}${s.state&&s.state!=='open'?T(' · 已关闭',' · closed'):''}</span>`;
}
function issueLine(t){
  const s=srcOf(t);
  if(!s)return `<span>· ${T('人工添加','Manual')}</span>`;
  const link=s.url?`<a href="${esc(s.url)}" target="_blank" rel="noopener">#${s.number}</a>`:`#${s.number}`;
  const st=s.state==='open'?T('开放','open'):(s.state?T('已关闭','closed'):'');
  const at=s.synced_at?` · ${T('同步于','synced')} ${fmt(s.synced_at).slice(5)}`:'';
  return `<span>· Gitee ${link}${st?' · '+st:''}${at}</span>`;
}
function openIssueSheet(){
  S.sheet='issue';S.issues=null;S.issuePick=[];S.issueErr=null;render();loadIssues();
}
function loadIssues(){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/issues?state=${S.issueState}`)
    .then(d=>{S.issues=d.issues||[];S.issueRepo=d.repo||'';S.issueErr=null;render();})
    .catch(e=>{S.issues=[];S.issueErr={code:e.code||'issue_failed',message:e.message,hint:e.hint||''};render();});
}
function setIssueState(v){S.issueState=v;S.issuePick=[];S.issues=null;render();loadIssues();}
function toggleIssue(n){const i=S.issuePick.indexOf(n);if(i>=0)S.issuePick.splice(i,1);else S.issuePick.push(n);render();}
function renderIssueSheet(){
  const rows=S.issues;
  const list=rows===null?`<div class="fx-empty">${T('读取中','Loading')}</div>`
    :rows.length?`<div class="fx-iss" style="max-height:54vh;overflow:auto">`+rows.map(x=>{
      const done=!!x.ticket,on=S.issuePick.includes(x.number);
      const first=String(x.body||'').split('\n').find(l=>l.trim())||'—';
      return `<div class="row ${done?'done':''} ${on?'on':''}" ${done?'':`onclick="toggleIssue(${x.number})"`}>
        <div class="n">#${x.number}</div>
        <div class="t"><b>${esc(x.title)}</b><span class="m">${esc(first.slice(0,96))}</span></div>
        <div class="r ${done||on?'on':''}">${done?T('已导入','imported'):(on?T('已选','picked'):T('选','pick'))}</div></div>`;
    }).join('')+`</div>`
    :`<div class="fx-empty">${T('这里没有 issue','No issues here')}</div>`;
  return `<div class="fx-sheet-wrap" onclick="if(event.target===this)closeSheet()"><div class="fx-sheet" style="width:680px">
    <div class="sh"><h2>${T('从 Gitee 拉取','Pull from Gitee')}</h2><div class="sub">${esc(S.issueRepo||'')}</div>
      <div class="fx-pills" style="margin-top:10px">
        <span class="fx-pill ${S.issueState==='open'?'on':''}" onclick="setIssueState('open')">${T('开放','Open')}</span>
        <span class="fx-pill ${S.issueState==='all'?'on':''}" onclick="setIssueState('all')">${T('全部','All')}</span>
      </div></div>
    ${S.issueErr?errorBlock(S.issueErr.code,S.issueErr.message,S.issueErr.hint):''}
    ${list}
    <div class="sf"><span class="sf-note">${S.issuePick.length?S.issuePick.length+' '+T('条已选','picked'):''}</span>
      <button class="btn" type="button" onclick="closeSheet()">${T('取消','Cancel')}</button>
      <button class="btn primary" type="button" onclick="importIssues()" ${S.issuePick.length?'':'disabled'}>${T('导入','Import')}</button></div>
  </div></div>`;
}
function importIssues(){
  if(!S.issuePick.length)return;
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/issues/import`,
      {method:'POST',body:JSON.stringify({numbers:S.issuePick,actor:S.actor})})
    .then(d=>{S.sheet=false;const made=d.created||[];S.issuePick=[];render();
      toast(T('导入 ','Imported ')+made.length+T(' 条',''));
      return loadProject().then(()=>{if(made.length)openTicket(made[0]);});})
    .catch(e=>sayErr(e));
}
function syncAllIssues(){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/issues/sync`,
      {method:'POST',body:JSON.stringify({actor:S.actor})})
    .then(d=>{const u=d.updated||0,c=d.conflicts||0,f=d.failed||0;
      toast(`${u} ${T('条已更新','updated')}${c?` · ${c} ${T('条有本地改动','local edits')}`:''}${f?` · ${f} ${T('条失败','failed')}`:''}`);
      loadProject();})
    .catch(e=>sayErr(e));
}
function syncTicket(force){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/issue-sync`,
      {method:'POST',body:JSON.stringify({actor:S.actor,force:!!force})})
    .then(d=>{
      if(d.conflict){
        if(confirm(T('工单标题或说明被本地改过，仍用 Gitee 上的覆盖？','Local edits found. Overwrite from Gitee?')))return syncTicket(true);
        return;
      }
      toast(d.fields&&d.fields.length?T('已同步','Synced'):T('没有变化','No change'));
      loadTicket();
    })
    .catch(e=>sayErr(e));
}

/* ---------- 合并确认 ---------- */
function renderSheet(){
  const t=S.detail||{},last=(S.ats||[]).slice(-1)[0]||{},pr=t.pr||{};
  const sub=`${esc(pr.branch||'')} → ${esc(pr.base||'')} · head ${esc((pr.head_sha||'').slice(0,7))} · base ${esc((last.base_sha||'').slice(0,7))}`;
  const rows=S.prechecks||[];
  return `<div class="fx-sheet-wrap" onclick="if(event.target===this)closeSheet()"><div class="fx-sheet">
    <div class="sh"><h2>${T('合并','Merge')} ${esc(t.id||'')} → ${esc(pr.base||'main')}</h2><div class="sub">${sub}</div>
      <div class="fx-net" style="margin-top:10px"><span>${esc(netLine({...t,attemptsDetail:S.ats}))}</span></div></div>
    <div class="fx-pre">${rows.length?rows.map(r=>`<div class="row ${r.ok?'':(r.skip?'skip':'bad')}"><div class="k">${esc(r.label)}</div><div class="v">${esc(r.value)}</div></div>`).join(''):`<div class="row"><div class="k">预检</div><div class="v">读取中</div></div>`}</div>
    ${S.errcode?errorBlock(S.errcode,S.errmsg||S.errcode,S.errhint||''):''}
    <div class="sf"><button class="btn" type="button" onclick="closeSheet()">${T('取消','Cancel')}</button>
      <button class="btn primary" type="button" onclick="doMerge()">${T('以','as ')}${esc(who(S.actor))}${T('身份合并',' merge')}</button></div>
  </div></div>`;
}
function openSheet(){
  S.sheet=true;S.errcode='';S.prechecks=[];render();
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/precheck`)
    .then(d=>{S.prechecks=d.prechecks||[];render();}).catch(e=>sayErr(e));
}
function closeSheet(){S.sheet=false;S.errcode='';render();}
function doMerge(){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/merge`,{method:'POST',body:JSON.stringify({actor:S.actor})})
    .then(d=>{S.sheet=false;S.errcode='';toast(T('已合并 ','Merged ')+String(d.sha||'').slice(0,7));loadTicket();loadProject();})
    .catch(e=>{
      S.errcode=e.code||'merge_failed';S.errmsg=e.message;S.errhint=e.hint;
      if(S.sheet){render();}else{sayErr(e);}
    });
}
function sayErr(e){
  S.errcode=e.code||'';S.errmsg=e.message;S.errhint=e.hint||'';
  const box=$('view');const d=document.createElement('div');d.innerHTML=errorBlock(S.errcode||'error',e.message,e.hint||'');
  box.insertBefore(d.firstChild,box.firstChild);
}
/* ---------- 删除 ---------- */
function delProject(pid,name){
  if(!confirm(T('删掉项目「'+name+'」？\n它会连这个项目的所有工单和轮次记录一起删掉，删了找不回来。\n仓库和已经建好的分支不会动。','Delete project "'+name+'"?\nAll its tickets and attempts go away too.\nThe repo and its branches stay untouched.')))return;
  api('/factory/api/projects/'+encodeURIComponent(pid),{method:'DELETE'}).then(()=>{
    if(S.chatPid===pid)S.chatPid='';
    if(S.pid===pid){S.pid='';S.tid='';S.project=null;S.tickets=[];S.view='projects';}
    reloadProjects();
  }).catch(e=>sayErr(e));
}
function delTicket(tid,title){
  if(!confirm(T('删掉工单「'+title+'」？\n它的轮次记录也一起删，删了找不回来；分支和提交不动。','Delete ticket "'+title+'"?\nIts attempts go too; branches and commits stay.')))return;
  api('/factory/api/projects/'+encodeURIComponent(S.pid)+'/tickets/'+encodeURIComponent(tid),{method:'DELETE'}).then(()=>{
    S.tid='';S.detail=null;S.view='dash';loadProject();
  }).catch(e=>sayErr(e));
}

/* ---------- 编辑工单面板 ---------- */
function renderEditSheet(){
  const t=S.detail||{};
  return `<div class="fx-sheet-wrap" onclick="if(event.target===this)closeEditSheet()"><div class="fx-sheet" onkeydown="if(event.key==='Escape')closeEditSheet()">
    <div class="sh"><h2>${T('编辑工单','Edit ticket')} ${esc(t.id||'')}</h2>
      <div class="sub">${esc(t.status?L(t.status):'')}</div></div>
    <div class="fx-form" style="padding:4px 20px 0">
      <label>${T('标题','Title')}</label>
      <input id="eTitle" value="${esc(t.title||'')}">
      <label>${T('说明','Brief')}</label>
      <textarea id="eBrief" style="min-height:88px">${esc(t.brief||'')}</textarea>
      <label>${T('验收条件','Acceptance')}</label>
      <textarea id="eAc" style="min-height:66px">${esc((t.acceptance||[]).join('\n'))}</textarea>
    </div>
    ${S.errcode?errorBlock(S.errcode,S.errmsg||S.errcode,S.errhint||''):''}
    <div class="sf"><button class="btn" type="button" onclick="closeEditSheet()">${T('取消','Cancel')}</button>
      <button class="btn primary" id="eSave" type="button" onclick="saveTicketEdit()">${T('保存','Save')}</button></div>
  </div></div>`;
}
function openTicketEdit(){
  const st=(S.detail||{}).status||'';
  if(['implementing','ci_running','reviewing','merged'].includes(st)){
    toast(T('跑动中或已合并的工单不能改','Cannot edit now'));return;
  }
  S.sheet='ticketEdit';S.errcode='';render();
  const el=$('eTitle');if(el){el.focus();el.setSelectionRange(el.value.length,el.value.length);}
}
function closeEditSheet(){S.sheet=false;S.errcode='';render();}
function saveTicketEdit(){
  const el=$('eTitle');
  if(!el.value.trim()){
    toast(T('标题不能为空','Title is required'));
    el.style.borderColor='#c0392b';el.focus();return;
  }
  el.style.borderColor='';
  const ac=$('eAc').value.split('\n').map(s=>s.trim()).filter(Boolean);
  const btn=$('eSave');if(btn)btn.disabled=true;
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}`,
      {method:'PATCH',body:JSON.stringify({
        title:$('eTitle').value.trim(),brief:$('eBrief').value.trim(),acceptance:ac,actor:S.actor})})
    .then(()=>{S.sheet=false;S.errcode='';toast(T('工单已保存','Saved'));
      return Promise.all([loadTicket(),loadProject()]);})
    .catch(e=>{S.errcode=e.code||'ticket_save_failed';S.errmsg=e.message;S.errhint=e.hint||'';
      if($('eSave'))$('eSave').disabled=false;render();});
}

/* ---------- 动作 ---------- */
function openProject(pid){S.pid=pid;S.chatPid=pid;S.tid='';S.detail=null;S.filter='all';S.view='dash';
  api('/factory/api/projects/'+encodeURIComponent(pid)).then(d=>{S.project=d.project;S.tickets=d.project.tickets||[];render();})
    .catch(e=>sayErr(e));}
function loadProject(){
  if(!S.pid)return Promise.resolve();
  return api('/factory/api/projects/'+encodeURIComponent(S.pid)).then(d=>{
    S.project=d.project;S.tickets=d.project.tickets||[];
    if(S.view!=='ticket')go(S.view);else render();
  }).catch(e=>sayErr(e));
}
function openTicket(tid){
  S.tid=tid;S.view='ticket';
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(tid)}`)
    .then(d=>{S.detail=d.ticket;S.ats=d.attempts||[];render();
      if(['implementing','ci_running','reviewing'].includes(d.ticket.status))startPoll();else stopPoll();})
    .catch(e=>sayErr(e));
}
function loadTicket(){
  if(!S.tid)return Promise.resolve();
  return api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}`)
    .then(d=>{S.detail=d.ticket;S.ats=d.attempts||[];
      if(S.view==='ticket')render();
      if(['implementing','ci_running','reviewing'].includes(d.ticket.status))startPoll();else stopPoll();})
    .catch(e=>sayErr(e));
}
function cancelRun(){
  if(!confirm(T('强制终止这一轮？Agent 进程会被杀掉，这轮产出不算数；之后可以点「再跑一轮」接着来',
               'Stop this round? The agent is killed and this round does not count. You can rerun afterwards.')))return;
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/cancel`,{method:'POST',body:JSON.stringify({actor:S.actor})})
    .then(d=>{S.detail=d.ticket;S.ats=(S.ats||[]);
      toast(T('已终止，可以点「再跑一轮」接着来','Stopped. Hit “Run again” to continue.'));
      loadTicket();})
    .catch(e=>sayErr(e));
}
function runAttempt(tid){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(tid)}/attempts`,{method:'POST',body:JSON.stringify({actor:S.actor})})
    .then(()=>{toast(T('已开工，页面会自动刷新','Started'));loadTicket();startPoll();})
    .catch(e=>sayErr(e));
}
function addNote(rerun){
  const el=$('addNote');
  const text=el?(el.value||'').trim():'';
  if(!text){toast(T('先把要补的需求点写进去','Type the missing requirement first'));if(el)el.focus();return;}
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/notes`,
      {method:'POST',body:JSON.stringify({text,rerun:!!rerun,actor:S.actor})})
    .then(d=>{S.detail=d.ticket;render();
      toast(rerun?T('已补上，按新口径重跑','Added, rerunning'):T('已补上，下一轮会带上','Added to next round'));
      loadTicket();if(rerun)startPoll();})
    .catch(e=>sayErr(e));
}
function gateAct(act){
  const el=$('gateNote');
  const note=el?(el.value||'').trim():'';
  if(act==='reject'&&!note){toast(T('退回要写清哪里不行','Reason required when rejecting'));if(el)el.focus();return;}
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/stage`,
      {method:'POST',body:JSON.stringify({action:act,note,actor:S.actor})})
    .then(d=>{S.detail=d.ticket;S.ats=d.attempts||[];render();
      toast(act==='approve'?T('已通过，下一段开始跑','Approved, next stage started'):T('已退回，重做这一阶段','Rejected, stage will be redone'));
      loadTicket();startPoll();})
    .catch(e=>sayErr(e));
}
function setHold(on){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/hold`,
      {method:'POST',body:JSON.stringify({hold:on,actor:S.actor})})
    .then(d=>{S.detail=d.ticket;render();
      toast(on?T('已暂停，本轮结束后不再往下跑','Paused after this round'):T('已恢复自动推进','Auto-advance resumed'));
      loadTicket();})
    .catch(e=>sayErr(e));
}
function resumeRun(){
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/attempts`,
      {method:'POST',body:JSON.stringify({resume:true,note:T('人工继续','resumed by human'),actor:S.actor})})
    .then(d=>{S.detail=d.ticket;render();toast(T('继续，跑下一段','Resuming next stage'));loadTicket();startPoll();})
    .catch(e=>sayErr(e));
}
function rewindTo(stage){
  const el=$('rwNote'),note=el?(el.value||'').trim():'';
  if(!note){toast(T('先写清为什么要打回','Reason required'));if(el)el.focus();return;}
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/rewind`,
      {method:'POST',body:JSON.stringify({stage,note,actor:S.actor})})
    .then(d=>{S.detail=d.ticket;render();
      toast(T('已打回，重跑'+(stage==='analysis'?'需求分析':'方案设计'),'Sent back, restarting'));
      loadTicket();startPoll();})
    .catch(e=>sayErr(e));
}
function humanReview(decision){  const note=decision==='request_changes'?(prompt(T('打回原因（一句话）','Why?'))||''):'';
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(S.tid)}/review`,
      {method:'POST',body:JSON.stringify({decision,note,actor:S.actor})})
    .then(()=>{toast(decision==='approve'?T('已批准','Approved'):T('已打回','Changes requested'));loadTicket();})
    .catch(e=>sayErr(e));
}
function toggleHumanReview(){
  const p=S.project||{},next=!p.requireHumanReview;
  api('/factory/api/projects/'+encodeURIComponent(S.pid),{method:'PATCH',body:JSON.stringify({requireHumanReview:next})})
    .then(()=>{toast(next?T('已要求他人复核','Requires others') : T('已关闭他人复核','Not required'));loadProject();})
    .catch(e=>sayErr(e));
}
function setActor(id){S.actor=id;localStorage.setItem(ACTOR_KEY,id);render();}

/* ---------- 轮询 ---------- */
function startPoll(){if(S.timer)return;S.timer=setInterval(()=>loadTicket(),2000);}
function stopPoll(){if(S.timer){clearInterval(S.timer);S.timer=null;}}
let toastTimer;function toast(m){clearTimeout(toastTimer);const el=document.createElement('div');
  el.style.cssText='position:fixed;left:50%;transform:translateX(-50%);bottom:28px;background:#1F2329;color:#fff;font-size:13px;padding:9px 14px;border-radius:2px;z-index:50';
  el.textContent=m;document.body.appendChild(el);toastTimer=setTimeout(()=>el.remove(),1800);}

/* ---------- 表单 ---------- */
function openProjForm(){
  const p=S.project;
  $('projForm').hidden=false;
  $('projFormTitle').textContent=p?T('编辑项目','Edit project'):T('新建项目','New project');
  if(p){$('pId').value=p.id;$('pId').disabled=true;$('pName').value=p.name||'';$('pRepo').value=p.repo||'';
    $('pBase').value=p.baseBranch||'';$('pAgent').value=p.agent||'';
    $('pReview').value=p.requireReview===false?'0':'1';$('pHumanReview').value=p.requireHumanReview?'1':'0';
    $('pChecks').value=(p.checks||[]).map(c=>`${c.cmd||''}|${c.target||'退出码 0'}`).join('\n');}
  else {$('pId').value='';$('pId').disabled=false;$('pName').value='';$('pRepo').value='';$('pBase').value='';
    $('pAgent').value='';$('pReview').value='1';$('pHumanReview').value='0';$('pChecks').value='';}
}
function closeProjForm(){$('projForm').hidden=true;}
function saveProject(){
  const checks=$('pChecks').value.split('\n').map(s=>s.trim()).filter(Boolean).map((line,i)=>{
    const [cmd,target]=line.split('|');
    return{id:'C'+(i+1),type:'command',cmd:(cmd||'').trim(),target:(target||'退出码 0').trim()};});
  const body={name:$('pName').value.trim(),repo:$('pRepo').value.trim(),baseBranch:$('pBase').value.trim(),
    agent:$('pAgent').value.trim(),
    requireReview:$('pReview').value==='1',requireHumanReview:$('pHumanReview').value==='1',checks,
    actor:S.actor};
  const editing=!!S.project;
  if(!editing)body.id=$('pId').value.trim();
  const req=editing
    ?api('/factory/api/projects/'+encodeURIComponent(S.pid),{method:'PATCH',body:JSON.stringify(body)})
    :api('/factory/api/projects',{method:'POST',body:JSON.stringify(body)});
  req.then(d=>{closeProjForm();toast(T('已保存','Saved'));
    if(editing){loadProject();}else{S.projects=null;S.pid=d.project.id;return reloadProjects();}})
    .catch(e=>sayErr(e));
}
function openTicketForm(){$('ticketForm').hidden=false;}
function closeTicketForm(){$('ticketForm').hidden=true;}
function createTicket(){
  const ac=$('tAc').value.split('\n').map(s=>s.trim()).filter(Boolean);
  api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets`,{method:'POST',body:JSON.stringify({
    title:$('tTitle').value.trim(),brief:$('tBrief').value.trim(),acceptance:ac,actor:S.actor})})
    .then(d=>{closeTicketForm();S.tid=d.ticket.id;
      /* 建单即开工：不让工单停在「没人跑」的状态里让人猜 */
      return api(`/factory/api/projects/${encodeURIComponent(S.pid)}/tickets/${encodeURIComponent(d.ticket.id)}/attempts`,
          {method:'POST',body:JSON.stringify({actor:S.actor})})
        .then(()=>{toast(T('已开工：需求分析','Started: analysis'));return loadProject();})
        .catch(e=>{toast(T('工单已登记，点「跑一轮」开工','Ticket created, click Run'));sayErr(e);return loadProject();})
        .then(()=>openTicket(d.ticket.id));})
    .catch(e=>sayErr(e));
}

/* ---------- 启动 ---------- */
function reloadProjects(){
  return api('/factory/api/projects').then(d=>{S.projects=d.projects||[];
    if(!S.projects.some(p=>p.id===S.pid))S.pid=S.projects.length?S.projects[0].id:'';
    render();}).catch(e=>sayErr(e));
}
function boot(){
  api('/factory/api/users').then(d=>{
    S.users=d.users||[];S.actor=d.users.some(u=>u.id===S.actor)?S.actor:(d.users[0]||{}).id||'local';
  }).catch(()=>{S.users=[{id:'local',name:'本地',role:'owner'}];}).then(()=>{
    /* 快捷提示词：后端给，保证每条都对应一个真能跑的动作 */
    api('/factory/api/assistant/prompts').then(d=>{S.chatChips=d.prompts||[];if(S.view==='projects')render();})
      .catch(()=>{S.chatChips=[];});
    return api('/factory/api/projects').then(d=>{S.projects=d.projects||[];
      const q=new URLSearchParams(location.search),pid=q.get('project'),tid=q.get('ticket');
      if(pid&&S.projects.some(p=>p.id===pid))S.pid=pid;
      render();
      if(tid&&pid){
        api('/factory/api/projects/'+encodeURIComponent(pid)).then(d=>{
          S.project=d.project;S.tickets=d.project.tickets||[];openTicket(tid);
        }).catch(e=>sayErr(e));
        return;
      }
      if(pid){openProject(pid);return;}
    });
  }).catch(e=>sayErr(e));
}
boot();
