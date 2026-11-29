"""本地演示外部系统：4399 PV Mock + 合作渠道发布 Mock。

这是 autoloop 联调用的真实 HTTP 小服务：
- 只绑定 127.0.0.1，不对外网开放；
- 使用固定本地 demo key，避免被误当成生产接口；
- 工作台的“检查配置 / 批准并执行”会真的发 HTTP 请求到这里。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("AUTOLOOP_DEMO_PORT", "4181"))
KEY = "autoloop-demo-local"
BASE = f"http://127.0.0.1:{PORT}"

BASELINE = [
    {"date": "2026-11-18", "pv": 280},
    {"date": "2026-11-19", "pv": 305},
    {"date": "2026-11-20", "pv": 318},
    {"date": "2026-11-21", "pv": 296},
    {"date": "2026-11-22", "pv": 325},
    {"date": "2026-11-23", "pv": 330},
    {"date": "2026-11-24", "pv": 330},
]
BOOSTED = [
    {"date": "2026-11-18", "pv": 1010},
    {"date": "2026-11-19", "pv": 1008},
    {"date": "2026-11-20", "pv": 1015},
    {"date": "2026-11-21", "pv": 1009},
    {"date": "2026-11-22", "pv": 1012},
    {"date": "2026-11-23", "pv": 1018},
    {"date": "2026-11-24", "pv": 1012},
]


def _avg(records):
    return round(sum(x["pv"] for x in records) / len(records), 2)


def _fresh_state():
    return {
        "published": False,
        "records": [dict(x) for x in BASELINE],
        "queue": [
            {"id": "L1", "name": "合作站点 A", "url": "https://partner-a.example", "status": "online"},
            {"id": "L2", "name": "合作站点 B", "url": "https://partner-b.example", "status": "pending"},
            {"id": "L3", "name": "合作站点 C", "url": "https://partner-c.example", "status": "pending"},
        ],
    }


STATE = _fresh_state()
_SERVER = None
_LOCK = threading.Lock()


def snapshot():
    with _LOCK:
        return {
            "system": "mock_4399",
            "published": STATE["published"],
            "records": [dict(x) for x in STATE["records"]],
            "daily_avg": _avg(STATE["records"]),
            "window": {"days": 7, "end_date": STATE["records"][-1]["date"]},
        }


def queue():
    with _LOCK:
        return {"system": "mock_publish", "published": STATE["published"],
                "items": [dict(x) for x in STATE["queue"]]}


def publish(ids=None):
    with _LOCK:
        ids = ids or [x["id"] for x in STATE["queue"]]
        for item in STATE["queue"]:
            if item["id"] in ids:
                item["status"] = "online"
        STATE["published"] = all(x["status"] == "online" for x in STATE["queue"])
        if STATE["published"]:
            STATE["records"] = [dict(x) for x in BOOSTED]
        return {"system": "mock_publish", "published": STATE["published"],
                "items": [dict(x) for x in STATE["queue"]]}


def reset():
    global STATE
    with _LOCK:
        STATE = _fresh_state()
    return snapshot()


def call(path: str, method: str = "GET", body=None):
    data = None
    headers = {"X-Demo-Key": KEY}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _authed(self):
        if self.headers.get("X-Demo-Key") != KEY:
            self._json({"ok": False, "error": "demo key 不对"}, 401)
            return False
        return True

    def do_GET(self):
        if self.path == "/health":
            return self._json({"ok": True, "demo": True, "port": PORT})
        if self.path == "/api/4399/pv":
            if not self._authed():
                return
            return self._json(snapshot())
        if self.path == "/api/publish/queue":
            if not self._authed():
                return
            return self._json(queue())
        return self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception:
            body = {}
        if self.path == "/api/publish":
            if not self._authed():
                return
            return self._json(publish(body.get("ids")))
        if self.path == "/reset":
            if not self._authed():
                return
            reset()
            return self._json({"ok": True, "snapshot": snapshot()})
        return self._json({"ok": False, "error": "not found"}, 404)


def start():
    global _SERVER
    if _SERVER is not None:
        return BASE
    try:
        _SERVER = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        t = threading.Thread(target=_SERVER.serve_forever, daemon=True,
                             name="autoloop-demo-systems")
        t.start()
        return BASE
    except OSError:
        _SERVER = None
        return BASE
