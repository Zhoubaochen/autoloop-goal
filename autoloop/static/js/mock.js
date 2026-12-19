/* Mock 请求页：轮询 mock-agent 请求，展示请求/响应，填写响应并提交。 */
const MOCK_EN = (() => {
  const l = (window.__UI_LANG || (window.AutoLoopI18n && AutoLoopI18n.lang) || '');
  return String(l).toLowerCase().startsWith('en');
})();
const T = (zh, en) => (MOCK_EN ? en : zh);

const mockCards = new Map();
let mockLoading = false;
let mockTimer = null;
let mockViewerBound = false;

function mockPollStart() {
  if (mockTimer) return;
  mockTimer = setInterval(() => {
    const panel = document.getElementById('panel-mock');
    if (panel && panel.classList.contains('on')) loadMockRequests();
  }, 3000);
}

function mockText(node, value) { node.textContent = value == null ? '' : String(value); }
function mockEl(tag, cls, value) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (value != null) node.textContent = value;
  return node;
}

function mockEsc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function mockInline(value) {
  return mockEsc(value)
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
}

/* 轻量 Markdown：标题、列表、代码块、行内代码和加粗。先转义再渲染，不执行原始 HTML。 */
function mockMarkdown(value) {
  const lines = String(value == null ? '' : value).replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let code = null;
  let list = null;
  const closeList = () => {
    if (list) { out.push(`</${list}>`); list = null; }
  };
  for (const raw of lines) {
    if (/^```/.test(raw.trim())) {
      if (code === null) {
        closeList();
        code = [];
      } else {
        out.push(`<pre><code>${mockEsc(code.join('\n'))}</code></pre>`);
        code = null;
      }
      continue;
    }
    if (code !== null) { code.push(raw); continue; }
    const line = raw.replace(/\s+$/g, '');
    if (!line.trim()) { closeList(); continue; }
    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      closeList();
      const n = heading[1].length;
      out.push(`<h${n}>${mockInline(heading[2])}</h${n}>`);
      continue;
    }
    const bullet = line.match(/^\s*[-*]\s+(.*)$/);
    if (bullet) {
      if (list !== 'ul') { closeList(); out.push('<ul>'); list = 'ul'; }
      out.push(`<li>${mockInline(bullet[1])}</li>`);
      continue;
    }
    const ordered = line.match(/^\s*\d+\.\s+(.*)$/);
    if (ordered) {
      if (list !== 'ol') { closeList(); out.push('<ol>'); list = 'ol'; }
      out.push(`<li>${mockInline(ordered[1])}</li>`);
      continue;
    }
    closeList();
    out.push(`<p>${mockInline(line)}</p>`);
  }
  if (code !== null) out.push(`<pre><code>${mockEsc(code.join('\n'))}</code></pre>`);
  closeList();
  return out.join('');
}

function mockMore(label, item) {
  const btn = mockEl('button', 'v3-link mock-more', label);
  btn.type = 'button';
  btn.addEventListener('click', () => mockOpenViewer(item));
  return btn;
}

function mockBlockHead(label, item, moreLabel) {
  const head = mockEl('div', 'mock-block-h');
  head.append(mockEl('div', 'mock-label', label));
  if (item) head.append(mockMore(moreLabel || T('查看完整内容', 'View full content'), item));
  return head;
}

function mockViewer() {
  let modal = document.getElementById('mockViewer');
  if (modal) return modal;
  modal = mockEl('div', 'mock-modal');
  modal.id = 'mockViewer';
  modal.hidden = true;
  modal.innerHTML = `<div class="mock-viewer" role="dialog" aria-modal="true" aria-labelledby="mockViewerTitle">
    <div class="mock-viewer-h"><b id="mockViewerTitle"></b><button class="btn" type="button" id="mockViewerClose">${T('关闭', 'Close')}</button></div>
    <div class="mock-viewer-body" id="mockViewerBody"></div>
  </div>`;
  document.body.appendChild(modal);
  modal.addEventListener('click', event => { if (event.target === modal) mockCloseViewer(); });
  modal.querySelector('#mockViewerClose').addEventListener('click', mockCloseViewer);
  if (!mockViewerBound) {
    document.addEventListener('keydown', event => { if (event.key === 'Escape') mockCloseViewer(); });
    mockViewerBound = true;
  }
  return modal;
}

function mockViewerSection(label, text, emptyText) {
  const section = mockEl('div', 'mock-viewer-section');
  section.append(mockEl('h4', null, label));
  const body = mockEl('div', 'mock-md mock-md-full');
  body.innerHTML = mockMarkdown(String(text || '').trim() ? text : (emptyText || T('（无内容）', '(no content)')));
  section.append(body);
  return section;
}

function mockOpenViewer(item) {
  if (!item) return;
  const modal = mockViewer();
  const title = document.getElementById('mockViewerTitle');
  const body = document.getElementById('mockViewerBody');
  title.textContent = `${item.id || T('请求', 'Request')} · ${item.agent || 'Code'}`;
  body.replaceChildren();
  body.append(mockEl('div', 'mock-viewer-meta',
    `${item.status || '—'} · session ${item.session_id || '—'} · ${item.created_at || ''}`));
  body.append(mockViewerSection(T('请求内容', 'Request'), item.prompt, T('（无请求内容）', '(no request body)')));
  if (item.status && item.status !== 'waiting') {
    body.append(mockViewerSection(T('响应内容', 'Response'), item.response, T('（空响应）', '(empty response)')));
  }
  modal.hidden = false;
}

function mockCloseViewer() {
  const modal = document.getElementById('mockViewer');
  if (modal) modal.hidden = true;
}

function mockCard(item) {
  const card = document.createElement('article');
  card.className = 'mock-card';
  card.dataset.id = item.id;
  const head = mockEl('div', 'mock-card-h');
  const rid = mockEl('span', 'mock-rid', item.id);
  const tag = mockEl('span', 'mock-wait', T('等待中', 'Waiting'));
  const meta = mockEl('span', 'mock-meta');
  head.append(rid, tag, meta);

  const promptHead = mockBlockHead(T('请求内容', 'Request'), item, T('查看完整请求', 'View full request'));
  const prompt = mockEl('div', 'mock-md mock-md-prompt');
  const respLabel = mockEl('label', 'mock-label', T('响应文本（调用方会按块流式收到）', 'Response text (streamed to the caller in chunks)'));
  const resp = mockEl('textarea', 'resp');
  resp.placeholder = T('例如：已完成：报告写到 out.txt，p95 为 112ms。', 'e.g. Done: report written to out.txt, p95 is 112ms.');
  const mutLabel = mockEl('label', 'mock-label', T('mutations（可选，JSON 数组）', 'mutations (optional, JSON array)'));
  const mut = mockEl('textarea', 'mut');
  mut.placeholder = '[{"path":"out.txt","operation":"create","source":"write_file"}]';
  const actions = mockEl('div', 'mock-actions');
  const send = mockEl('button', 'btn primary', T('发送响应', 'Send response'));
  const msg = mockEl('span', 'mock-msg');
  actions.append(send, msg);
  card.append(head, promptHead, prompt, respLabel, resp, mutLabel, mut, actions);
  card._refs = { meta, prompt, resp, mut, send, msg };
  card._item = item;
  card._promptText = null;
  send.addEventListener('click', () => mockRespond(item.id, card));
  return card;
}

function mockUpdateCard(card, item) {
  card._item = item;
  mockText(card._refs.meta, `${item.agent || 'Code'} · session ${item.session_id || '—'} · ${T('已等待', 'waiting')} ${item.age_s}s`);
  const promptText = String(item.prompt || '');
  if (card._promptText !== promptText) {
    card._promptText = promptText;
    card._refs.prompt.innerHTML = mockMarkdown(promptText || T('（无请求内容）', '(no request body)'));
  }
}

async function mockRespond(id, card) {
  const r = card._refs;
  if (!r.resp.value.trim()) {
    r.msg.className = 'mock-msg err'; r.msg.textContent = T('响应文本不能为空', 'Response text cannot be empty'); r.resp.focus(); return;
  }
  let mutations = [];
  const raw = r.mut.value.trim();
  if (raw) {
    try {
      mutations = JSON.parse(raw);
      if (!Array.isArray(mutations)) throw new Error(T('mutations 必须是数组', 'mutations must be an array'));
    } catch (err) {
      r.msg.className = 'mock-msg err'; r.msg.textContent = T('mutations JSON 无效：', 'Invalid mutations JSON: ') + err.message; return;
    }
  }
  r.send.disabled = true;
  r.msg.className = 'mock-msg'; r.msg.textContent = T('发送中…', 'Sending…');
  try {
    await api(`/api/mock/requests/${encodeURIComponent(id)}/respond`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: r.resp.value, mutations })
    });
    r.msg.className = 'mock-msg ok'; r.msg.textContent = T('已发送，调用方正在接收流式内容', 'Sent; the caller is receiving the stream');
    loadMockRequests();
  } catch (err) {
    r.msg.className = 'mock-msg err'; r.msg.textContent = err.message;
  } finally {
    r.send.disabled = false;
  }
}

function mockHistoryCol(label, text, item, emptyText, moreLabel) {
  const col = mockEl('div', 'mock-history-col');
  col.append(mockBlockHead(label, item, moreLabel));
  const body = mockEl('div', 'mock-md mock-md-preview');
  body.innerHTML = mockMarkdown(String(text || '').trim() ? text : (emptyText || T('（无内容）', '(no content)')));
  col.append(body);
  return col;
}

function mockHistoryRow(item) {
  const row = document.createElement('div');
  row.className = 'mock-history-row';
  const head = mockEl('div', 'mock-card-h');
  head.append(
    mockEl('span', 'mock-rid', item.id),
    mockEl('span', 'mock-wait', item.status === 'done' ? T('已完成', 'Done') : T('流式中', 'Streaming')),
    mockEl('span', 'mock-meta', `${item.agent || 'Code'} · session ${item.session_id || '—'}`)
  );
  const cols = mockEl('div', 'mock-history-cols');
  cols.append(
    mockHistoryCol(T('请求内容', 'Request'), item.prompt, item, T('（无请求内容）', '(no request body)'), T('查看完整请求', 'View full request')),
    mockHistoryCol(T('响应内容', 'Response'), item.response, item, T('（空响应）', '(empty response)'), T('查看完整内容', 'View full content'))
  );
  row.append(head, cols);
  return row;
}

async function loadMockRequests() {
  mockPollStart();
  if (mockLoading) return;
  mockLoading = true;
  const hint = document.getElementById('mockHint');
  const waitingBox = document.getElementById('mockWaiting');
  const empty = document.getElementById('mockEmpty');
  try {
    const d = await api('/api/mock/requests');
    const items = d.requests || [];
    const waiting = items.filter(x => x.status === 'waiting');
    const done = items.filter(x => x.status !== 'waiting').slice(0, 5);
    const ids = new Set(waiting.map(x => x.id));
    for (const [id, card] of mockCards) {
      if (!ids.has(id)) { card.remove(); mockCards.delete(id); }
    }
    for (const item of waiting) {
      let card = mockCards.get(item.id);
      if (!card) { card = mockCard(item); mockCards.set(item.id, card); waitingBox.appendChild(card); }
      mockUpdateCard(card, item);
    }
    empty.hidden = waiting.length > 0;
    const nav = document.getElementById('navMock');
    if (nav) {
      nav.textContent = waiting.length;
      nav.hidden = waiting.length === 0;
    }
    if (hint) hint.textContent = T(`mock-agent 已连接${waiting.length ? ` · ${waiting.length} 个待处理` : ' · 当前没有待处理请求'}`, `mock-agent connected${waiting.length ? ` · ${waiting.length} pending` : ' · nothing pending'}`);

    const historyH = document.getElementById('mockHistoryH');
    const history = document.getElementById('mockHistory');
    history.replaceChildren(...done.map(mockHistoryRow));
    historyH.hidden = done.length === 0;
  } catch (err) {
    if (hint) hint.textContent = T('mock-agent 未连接：', 'mock-agent not connected: ') + err.message;
    const nav = document.getElementById('navMock');
    if (nav) nav.hidden = true;
  } finally {
    mockLoading = false;
  }
}
