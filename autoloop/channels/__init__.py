"""通知通道：把内核产生的 notice 分发到各通道。

notice 统一结构：
  {"kind": "ask"|"notice"|"event", "card": {...} | None, "text": "..."}
"""

from __future__ import annotations

from . import desktop, webhook, feishu, dingtalk_stream
from ..log import exc

BUILTIN = {
    "desktop": desktop,
    "webhook": webhook,
    "feishu": feishu,
    "dingtalk_stream": dingtalk_stream,
}


class Notifier:
    def __init__(self, config, kernel=None):
        self.config = config
        self.kernel = kernel
        self._channels: dict[str, object] = {}

    def start(self):
        """启动常驻型通道（目前是钉钉 Stream）；失败只记日志，不挡住 hub。"""
        for name, spec in (self.config.channels or {}).items():
            if str((spec or {}).get("use", name)) != "dingtalk_stream":
                continue
            try:
                ch = self._get(name)
                if hasattr(ch, "start"):
                    ch.start()
            except Exception:
                exc("channel", "通道启动失败（跳过该通道）", channel=name)

    def send(self, notice: dict):
        names = self.config.notify or ["desktop"]
        for name in names:
            try:
                ch = self._get(name)
                ch.send(notice)
            except Exception:
                exc("channel", "通知发送失败（这条通知没发出去）", channel=name,
                    kind=(notice or {}).get("kind", "?"))

    def _get(self, name: str):
        if name not in self._channels:
            spec = (self.config.channels or {}).get(name, {})
            mod = BUILTIN.get(spec.get("use", name))
            if mod is None:
                raise ValueError(f"未知通道 {name!r}")
            if getattr(mod, "__name__", "").endswith("dingtalk_stream"):
                self._channels[name] = mod.Channel(spec, self.config, self.kernel)
            else:
                self._channels[name] = mod.Channel(spec, self.config)
        return self._channels[name]
