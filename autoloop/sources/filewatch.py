"""文件轮询事件源：监控目录里文件的变更，发事件给内核。

config.json（多个目录用 dirs 数组，单目录的 dir 老写法仍然认）：
  "sources": {"filewatch": {"use": "filewatch",
                            "dirs": ["/data/inbox", "/data/logs/errors"],
                            "types": "file.changed", "interval": 5,
                            "enabled": true}}
规则侧：
  "when": {"sources": ["filewatch"], "types": ["file.changed"]}

页面「定时任务」面板顶部可以配这一块（保存即生效，不用重启 hub）。
"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

from ..log import debug, exc, warn
from ..protocol import Event


def parse_dirs(spec) -> list[str]:
    """从 spec 里取出目录列表：`dirs` 数组，或老写法的单个 `dir`。

    去空、去重（同一目录填两遍只盯一次），顺序保持用户填的顺序。
    """
    if not isinstance(spec, dict):
        return []
    raw = spec.get("dirs")
    items: list[str] = []
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    elif isinstance(raw, str) and raw.strip():
        items = raw.replace("\r", "\n").split("\n")
    elif str(spec.get("dir") or "").strip():
        items = [str(spec.get("dir"))]
    out: list[str] = []
    for it in items:
        v = str(it).strip()
        if v and v not in out:
            out.append(v)
    return out


def make_source(kernel, config, spec) -> "FilewatchSource | None":
    """按配置造一个文件源：没目录 / 明确关掉就返回 None（不要静默盯着 cwd）。"""
    if not isinstance(spec, dict):
        return None
    if spec.get("enabled", True) is False:
        return None
    if not parse_dirs(spec):
        return None
    return FilewatchSource(kernel, config, spec)


class FilewatchSource:
    def __init__(self, kernel, config, spec=None):
        self.kernel = kernel
        self.spec = spec or {}
        # 空目录不要变成 Path("")（那就是当前工作目录，会「盯错地方」）
        self.dirs = [Path(d).expanduser() for d in parse_dirs(self.spec)]
        self.dir = self.dirs[0] if self.dirs else Path("")
        self.etype = str(self.spec.get("types") or "file.changed")
        self.interval = float(self.spec.get("interval") or 5)
        self.enabled = bool(self.spec.get("enabled", True))
        self.error = ""
        self._stop = False
        self._thread = None
        self._snap: dict[str, str] = {}

    def start(self):
        if not self.enabled:
            self.error = "未启用"
            return
        missing = [str(d) for d in self.dirs if not d.is_dir()]
        if not self.dirs or missing:
            self.error = ("监控目录不存在：" + "、".join(missing)) if missing else "没填监控目录"
            warn("filewatch", "监控目录不存在，该目录不会产生事件（其它目录照常）",
                 missing="、".join(missing) or "(空)", dirs=len(self.dirs))
            if not self.dirs or len(missing) == len(self.dirs):
                return
        else:
            self.error = ""
        self._snap = self._fingerprint()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="filewatch-source")
        self._thread.start()

    def stop(self):
        self._stop = True

    def status(self) -> dict:
        """给页面看的运行状态：起没起、盯几个文件、有没有错。"""
        live = [str(d) for d in self.dirs if d.is_dir()]
        return {
            "dirs": [str(d) for d in self.dirs],
            "dir": str(self.dir) if self.dirs else "",
            "liveDirs": live,
            "interval": self.interval,
            "types": self.etype,
            "enabled": self.enabled,
            "running": bool(self._thread and self._thread.is_alive()),
            "files": len(self._snap),
            "error": self.error,
        }

    def _fingerprint(self) -> dict[str, str]:
        snap = {}
        for root in self.dirs:
            if not root.is_dir():
                continue
            self._scan(root, snap)
        return snap

    @staticmethod
    def _scan(root: Path, snap: dict[str, str]):
        for p in sorted(root.rglob("*")):
            if p.is_file():
                try:
                    h = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
                except OSError:
                    continue
                snap[str(p)] = h

    def _loop(self):
        while not self._stop:
            try:
                cur = self._fingerprint()
                for path, h in cur.items():
                    if path not in self._snap:
                        ev = Event(type=self.etype, object=path,
                                   source="filewatch", data={"path": path, "changed": "created"})
                        self.kernel.ingest_event(ev, source="filewatch")
                    elif self._snap[path] != h:
                        ev = Event(type=self.etype, object=path,
                                   source="filewatch", data={"path": path, "changed": "modified"})
                        self.kernel.ingest_event(ev, source="filewatch")
                for path in self._snap:
                    if path not in cur:
                        ev = Event(type=self.etype, object=path,
                                   source="filewatch", data={"path": path, "changed": "deleted"})
                        self.kernel.ingest_event(ev, source="filewatch")
                self._snap = cur
            except Exception:
                exc("filewatch", "轮询目录异常（已跳过本轮，继续运行）", dir=str(self.dir))
            time.sleep(self.interval)
