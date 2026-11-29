#!/usr/bin/env python3
"""Mock Agent：高仿 iCode `run` 的同步等待 + 流式响应。

它只做三件事：
1. `POST /api/run` 收下提示词，挂起不返回，直到有人给这个请求写响应；
2. 收到响应后，把文本拆成小块，按 NDJSON 流式写给挂起的调用方；
3. 提供请求列表和响应 API，并在 `/` 提供一个简易请求台：列出待处理请求、填写响应和 mutations。

只依赖标准库，默认只监听 127.0.0.1，别把它当公网服务。

curl 用法：
  curl -s http://127.0.0.1:4198/api/requests
  curl -s -X POST http://127.0.0.1:4198/api/requests/<id>/respond \
       -H 'Content-Type: application/json' \
       -d '{"text":"已完成：改成 112ms。","mutations":[{"path":"out.txt","operation":"create","source":"write_file"}]}'
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mock Agent 请求台</title>
<style>
  :root { --bg:#f6f7f9; --card:#fff; --line:#e5e7eb; --txt:#1f2937; --muted:#6b7280; --blue:#2563eb; --green:#15803d; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--txt); font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }
  header { position:sticky; top:0; z-index:2; display:flex; justify-content:space-between; gap:16px; align-items:flex-end; padding:22px 28px 18px; background:rgba(246,247,249,.94); backdrop-filter:blur(10px); border-bottom:1px solid var(--line); }
  h1 { margin:0; font-size:20px; letter-spacing:-.02em; }
  header p { margin:3px 0 0; color:var(--muted); font-size:12px; }
  .stat { display:flex; align-items:center; gap:10px; color:var(--muted); font-size:12px; white-space:nowrap; }
  .stat b { color:var(--blue); font-size:20px; }
  button { border:1px solid #d1d5db; background:#fff; color:#374151; border-radius:8px; padding:8px 14px; font:inherit; font-size:12px; cursor:pointer; }
  button:hover { border-color:#9ca3af; }
  button.primary { background:var(--blue); border-color:var(--blue); color:#fff; }
  button.primary:hover { background:#1d4ed8; }
  button:disabled { opacity:.55; cursor:default; }
  main { max-width:1040px; margin:0 auto; padding:0 28px 72px; }
  section { margin-top:24px; }
  .section-h { display:flex; justify-content:space-between; align-items:baseline; margin-bottom:10px; }
  .section-h h2 { margin:0; font-size:15px; }
  .section-h span { color:var(--muted); font-size:11px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; margin:10px 0; box-shadow:0 1px 2px rgba(15,23,42,.03); }
  .card-h { display:flex; align-items:center; gap:8px; flex-wrap:wrap; color:var(--muted); font-size:11px; }
  .rid { font:11px ui-monospace,SFMono-Regular,Menlo,monospace; color:#334155; }
  .tag { padding:1px 7px; border-radius:999px; background:#fffbeb; color:#b45309; }
  .meta { margin-left:auto; overflow-wrap:anywhere; }
  .prompt { margin:10px 0 12px; padding:10px 12px; background:#f8fafc; border-radius:8px; white-space:pre-wrap; word-break:break-word; font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace; color:#475569; max-height:190px; overflow:auto; }
  .label { display:block; margin:10px 0 5px; color:#374151; font-size:12px; font-weight:600; }
  textarea { width:100%; resize:vertical; border:1px solid #d1d5db; border-radius:8px; padding:9px 11px; font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace; color:#1f2937; background:#fff; outline:none; }
  textarea:focus { border-color:#93c5fd; box-shadow:0 0 0 3px rgba(37,99,235,.10); }
  textarea.resp { min-height:86px; }
  textarea.mut { min-height:56px; }
  .foot { display:flex; align-items:center; gap:10px; margin-top:10px; }
  .msg { color:var(--muted); font-size:11px; }
  .msg.err { color:#b91c1c; }
  .msg.ok { color:var(--green); }
  .empty, .history-empty { padding:22px 18px; border:1px dashed #d1d5db; border-radius:10px; color:var(--muted); font-size:12px; background:#fff; }
  .history { padding:12px 14px; }
  .history h3 { margin:0 0 4px; font-size:12px; color:#475569; font-weight:600; }
  .history .resp-text { margin:0; color:#64748b; font-size:12px; white-space:pre-wrap; word-break:break-word; max-height:100px; overflow:auto; }
  .history .card-h { margin-bottom:6px; }
  footer { color:#9ca3af; font-size:11px; text-align:center; padding:18px 0 26px; }
  @media (max-width:640px) { header { padding:16px; align-items:flex-start; flex-direction:column; } main { padding:0 14px 56px; } .meta { margin-left:0; width:100%; } }
</style>
</head>
<body>
<header>
  <div><h1>Mock Agent 请求台</h1><p>等待人工响应的 iCode 调用 · 本页每 2 秒自动刷新</p></div>
  <div class="stat"><b id="count">0</b> 个待处理 <button id="refresh">刷新</button></div>
</header>
<main>
  <section>
    <div class="section-h"><h2>待处理</h2><span>选择一条请求，填写响应文本；有文件变更时再填 mutations</span></div>
    <div id="waiting"></div>
    <div class="empty" id="waitingEmpty">暂无待处理请求。autoloop 触发 iCode 后会出现在这里。</div>
  </section>
  <section>
    <div class="section-h"><h2>最近完成</h2><span>保留最近 10 条，仅作回看</span></div>
    <div id="history"></div>
    <div class="history-empty" id="historyEmpty">还没有完成的请求。</div>
  </section>
</main>
<footer>mock-agent · 只监听本机，响应不会真正执行文件写入</footer>
<script>
(() => {
  const cards = new Map();
  let loading = false;

  function text(el, value) { el.textContent = value == null ? '' : String(value); }
  function el(tag, cls, value) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (value != null) node.textContent = value;
    return node;
  }

  function makeCard(item) {
    const card = document.createElement('article');
    card.className = 'card';
    card.dataset.id = item.id;
    const head = el('div', 'card-h');
    const rid = el('span', 'rid', item.id);
    const tag = el('span', 'tag', '等待中');
    const meta = el('span', 'meta');
    head.append(rid, tag, meta);

    const prompt = el('pre', 'prompt');
    const promptLabel = el('div', 'label', '请求提示词');
    const respLabel = el('label', 'label', '响应文本（调用方会按块流式收到）');
    const resp = el('textarea', 'resp');
    resp.placeholder = '例如：已完成：报告写到 out.txt，p95 为 112ms。';
    const mutLabel = el('label', 'label', 'mutations（可选，JSON 数组）');
    const mut = el('textarea', 'mut');
    mut.placeholder = '[{"path":"out.txt","operation":"create","source":"write_file"}]';
    const foot = el('div', 'foot');
    const send = el('button', 'primary', '发送响应');
    const msg = el('span', 'msg');
    foot.append(send, msg);
    card.append(head, promptLabel, prompt, respLabel, resp, mutLabel, mut, foot);

    card._refs = { meta, prompt, resp, mut, send, msg };
    send.addEventListener('click', () => submit(item.id, card));
    return card;
  }

  function updateCard(card, item) {
    const r = card._refs;
    text(r.meta, `${item.agent || 'Code'} · session ${item.session_id || '—'} · 已等待 ${item.age_s}s`);
    text(r.prompt, item.prompt || '');
  }

  function submit(id, card) {
    const r = card._refs;
    const body = r.resp.value;
    if (!body.trim()) {
      r.msg.className = 'msg err'; r.msg.textContent = '响应文本不能为空'; r.resp.focus(); return;
    }
    let mutations = [];
    const raw = r.mut.value.trim();
    if (raw) {
      try {
        mutations = JSON.parse(raw);
        if (!Array.isArray(mutations)) throw new Error('mutations 必须是数组');
      } catch (err) {
        r.msg.className = 'msg err'; r.msg.textContent = 'mutations JSON 无效：' + err.message; return;
      }
    }
    r.send.disabled = true;
    r.msg.className = 'msg'; r.msg.textContent = '发送中…';
    fetch(`/api/requests/${encodeURIComponent(id)}/respond`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: body, mutations })
    }).then(async res => {
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      r.msg.className = 'msg ok'; r.msg.textContent = '已发送，调用方正在接收流式内容';
      load();
    }).catch(err => {
      r.msg.className = 'msg err'; r.msg.textContent = err.message;
    }).finally(() => { r.send.disabled = false; });
  }

  function makeHistory(item) {
    const card = el('article', 'card history');
    const head = el('div', 'card-h');
    head.append(el('span', 'rid', item.id), el('span', 'tag', item.status === 'done' ? '已完成' : '流式中'), el('span', 'meta', `${item.agent || 'Code'} · session ${item.session_id || '—'}`));
    const label = el('h3', '', '响应');
    const body = el('p', 'resp-text', item.response || '（空响应）');
    card.append(head, label, body);
    return card;
  }

  async function load() {
    if (loading) return;
    loading = true;
    try {
      const res = await fetch('/api/requests', { cache: 'no-store' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const items = data.requests || [];
      const waiting = items.filter(x => x.status === 'waiting');
      const done = items.filter(x => x.status !== 'waiting').slice(0, 10);
      const list = document.getElementById('waiting');
      const ids = new Set(waiting.map(x => x.id));
      for (const [id, card] of cards) {
        if (!ids.has(id)) { card.remove(); cards.delete(id); }
      }
      for (const item of waiting) {
        let card = cards.get(item.id);
        if (!card) { card = makeCard(item); cards.set(item.id, card); list.appendChild(card); }
        updateCard(card, item);
      }
      document.getElementById('count').textContent = waiting.length;
      document.getElementById('waitingEmpty').hidden = waiting.length > 0;
      const history = document.getElementById('history');
      history.replaceChildren(...done.map(makeHistory));
      document.getElementById('historyEmpty').hidden = done.length > 0;
    } catch (err) {
      document.getElementById('count').textContent = '—';
    } finally {
      loading = false;
    }
  }

  document.getElementById('refresh').addEventListener('click', load);
  load();
  setInterval(load, 2000);
})();
</script>
</body>
</html>
"""


class PendingRequest:
    """一个挂起的 Agent 请求；响应通过队列送到还在等的那条 HTTP 连接。"""

    def __init__(self, prompt: str, agent: str, cwd: str, session_id: str = ""):
        self.id = "req_" + uuid.uuid4().hex[:10]
        self.session_id = session_id.strip() or uuid.uuid4().hex[:12]
        self.prompt = prompt
        self.agent = agent
        self.cwd = cwd
        self.created_at = _now_iso()
        self.created_ts = time.time()
        self.status = "waiting"
        self.response = ""
        self.mutations: list[dict[str, Any]] = []
        self.chunks_count = 0
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            age = max(0.0, time.time() - self.created_ts)
            return {
                "id": self.id,
                "session_id": self.session_id,
                "status": self.status,
                "agent": self.agent,
                "cwd": self.cwd,
                "created_at": self.created_at,
                "age_s": round(age, 1),
                "prompt": self.prompt,
                "response": self.response,
                "mutations": list(self.mutations),
                "chunks": self.chunks_count,
            }

    def respond(self, text: str, chunks: list[str] | None = None,
                mutations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with self._lock:
            if self.status != "waiting":
                raise ValueError("这个请求已经有人响应，不能重复提交")
            self.response = text
            self.mutations = [m for m in (mutations or []) if isinstance(m, dict)]
            if chunks is not None:
                payload = [str(c) for c in chunks if str(c)]
            else:
                payload = _split_text(text)
            self.chunks_count = len(payload)
            self.status = "streaming"
            for chunk in payload:
                self._queue.put(chunk)
            self._queue.put(None)
        return self.snapshot()

    def chunks(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            yield item


def _split_text(text: str, size: int = 10) -> list[str]:
    """按字符切块；保留全部字符，别把换行/协议块吞掉。"""
    if not text:
        return []
    return [text[i:i + size] for i in range(0, len(text), size)]


class MockAgentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, chunk_size: int = 10, delay_ms: int = 80):
        super().__init__(address, handler)
        self.chunk_size = max(1, int(chunk_size))
        self.delay_ms = max(0, int(delay_ms))
        self.requests: dict[str, PendingRequest] = {}
        self.requests_lock = threading.Lock()

    def pending(self) -> list[PendingRequest]:
        with self.requests_lock:
            return list(self.requests.values())

    def add(self, pending: PendingRequest) -> None:
        with self.requests_lock:
            self.requests[pending.id] = pending

    def get(self, request_id: str) -> PendingRequest | None:
        with self.requests_lock:
            return self.requests.get(request_id)


class MockAgentHandler(BaseHTTPRequestHandler):
    server: MockAgentServer

    def log_message(self, fmt: str, *args) -> None:
        # 默认 access log 会刷屏；只在开始/结束时打一行。
        if fmt.startswith('"POST /api/run') or fmt.startswith('"GET /api/requests'):
            return
        super().log_message(fmt, *args)

    # ---------- 基础 ----------
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_json(self, status: int, value: Any) -> None:
        body = _json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"请求体不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体应为 JSON 对象")
        return data

    def _path_parts(self) -> list[str]:
        path = urlparse(self.path).path
        return [p for p in path.split("/") if p]

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        parts = self._path_parts()
        if not parts or parts == ["ui"]:
            self._send_html(200, INDEX_HTML)
            return
        if parts == ["api"]:
            self._send_json(200, {
                "name": "mock-agent",
                "endpoints": [
                    "POST /api/run",
                    "GET /api/requests",
                    "GET /api/requests/<id>",
                    "POST /api/requests/<id>/respond",
                    "GET /api/health",
                ],
            })
            return
        if parts == ["api", "health"]:
            waiting = sum(1 for p in self.server.pending() if p.status == "waiting")
            self._send_json(200, {"ok": True, "waiting": waiting})
            return
        if parts == ["api", "requests"]:
            query = parse_qs(urlparse(self.path).query)
            status = (query.get("status") or [""])[0]
            items = [p.snapshot() for p in self.server.pending()]
            if status:
                items = [x for x in items if x["status"] == status]
            items.sort(key=lambda x: x["created_at"], reverse=True)
            self._send_json(200, {"requests": items, "total": len(items)})
            return
        if len(parts) == 3 and parts[:2] == ["api", "requests"]:
            pending = self.server.get(parts[2])
            if pending is None:
                self._send_json(404, {"ok": False, "error": "没有这个请求"})
            else:
                self._send_json(200, {"ok": True, "request": pending.snapshot()})
            return
        self._send_json(404, {"ok": False, "error": "没有这个接口"})

    def do_POST(self) -> None:
        parts = self._path_parts()
        try:
            body = self._read_json()
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if parts == ["api", "run"]:
            self._handle_run(body)
            return
        if len(parts) == 4 and parts[:2] == ["api", "requests"] and parts[3] == "respond":
            self._handle_respond(parts[2], body)
            return
        self._send_json(404, {"ok": False, "error": "没有这个接口"})

    # ---------- 同步 run：挂起并流式回写 ----------
    def _handle_run(self, body: dict[str, Any]) -> None:
        prompt = str(body.get("prompt") or "")
        if not prompt.strip():
            self._send_json(400, {"ok": False, "error": "prompt 不能为空"})
            return
        pending = PendingRequest(
            prompt=prompt,
            agent=str(body.get("agent") or "Code"),
            cwd=str(body.get("cwd") or ""),
            session_id=str(body.get("session_id") or ""),
        )
        self.server.add(pending)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self._cors()
        self.end_headers()
        self._write_line({
            "type": "start",
            "request_id": pending.id,
            "session_id": pending.session_id,
        })
        try:
            for chunk in pending.chunks():
                self._write_line({"type": "delta", "text": chunk})
                if self.server.delay_ms:
                    time.sleep(self.server.delay_ms / 1000.0)
            with pending._lock:
                pending.status = "done"
            final = pending.snapshot()
            self._write_line({
                "type": "done",
                "text": final["response"],
                "session_id": final["session_id"],
                "mutations": final["mutations"],
            })
        except (BrokenPipeError, ConnectionResetError):
            with pending._lock:
                if pending.status == "waiting":
                    pending.status = "client_gone"

    def _write_line(self, value: Any) -> None:
        self.wfile.write(_json_bytes(value) + b"\n")
        self.wfile.flush()

    # ---------- 响应 ----------
    def _handle_respond(self, request_id: str, body: dict[str, Any]) -> None:
        pending = self.server.get(request_id)
        if pending is None:
            self._send_json(404, {"ok": False, "error": "没有这个请求"})
            return
        text = body.get("text")
        if text is None:
            text = body.get("content")  # 兼容更直觉的字段名
        if not isinstance(text, str):
            self._send_json(400, {"ok": False, "error": "text 必须是字符串"})
            return
        chunks = body.get("chunks")
        if chunks is not None and not isinstance(chunks, list):
            self._send_json(400, {"ok": False, "error": "chunks 必须是字符串数组"})
            return
        mutations = body.get("mutations")
        if mutations is not None and not isinstance(mutations, list):
            self._send_json(400, {"ok": False, "error": "mutations 必须是对象数组"})
            return
        try:
            snap = pending.respond(text, chunks=chunks, mutations=mutations)
        except ValueError as exc:
            self._send_json(409, {"ok": False, "error": str(exc)})
            return
        self._send_json(200, {"ok": True, "request": snap})


def build_server(host: str = "127.0.0.1", port: int = 4198,
                 chunk_size: int = 10, delay_ms: int = 80) -> MockAgentServer:
    return MockAgentServer((host, port), MockAgentHandler,
                           chunk_size=chunk_size, delay_ms=delay_ms)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Mock Agent：同步等待 + 流式回话")
    p.add_argument("--host", default=os.environ.get("MOCK_AGENT_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("MOCK_AGENT_PORT", "4198")))
    p.add_argument("--chunk-size", type=int,
                   default=int(os.environ.get("MOCK_AGENT_CHUNK_SIZE", "10")))
    p.add_argument("--delay-ms", type=int,
                   default=int(os.environ.get("MOCK_AGENT_CHUNK_DELAY_MS", "80")))
    args = p.parse_args(argv)
    server = build_server(args.host, args.port, args.chunk_size, args.delay_ms)
    print(f"mock-agent listening on http://{args.host}:{server.server_port}", flush=True)
    print(f"  请求台：http://{args.host}:{server.server_port}/", flush=True)
    print("  查看请求：GET /api/requests", flush=True)
    print("  响应请求：POST /api/requests/<id>/respond", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
