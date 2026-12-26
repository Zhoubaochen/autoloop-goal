"""通知通道：把内核产生的 notice 分发到各通道。

notice 统一结构：
  {"kind": "ask"|"notice"|"event", "card": {...} | None, "text": "..."}
"""

from __future__ import annotations

from . import desktop, webhook, feishu, dingtalk_stream
from .. import watch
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

    def reload(self):
        """配置在页面里改过后丢掉旧实例，下一次发送按新配置重建。"""
        self._channels.clear()
        self.start()

    def deliver(self, notice: dict, names: list | None = None) -> list[dict]:
        """发一遍并逐通道返回结果，给「测试发送」用；正常发送仍走 send。

        `names` 给了就只发这几条通道：批准卡点「发到某群」时不能顺手把
        全局 notify 列表里的所有通道都惊一遍。
        """
        names = names or self.config.notify or ["desktop"]
        results = []
        for name in names:
            try:
                ch = self._get(name)
                ch.send(notice)
                results.append({"channel": name, "ok": True, "error": ""})
            except Exception as e:
                exc("channel", "通知发送失败（这条通知没发出去）", channel=name,
                    kind=(notice or {}).get("kind", "?"))
                results.append({"channel": name, "ok": False,
                                "error": str(e) or e.__class__.__name__})
        return results

    def send(self, notice: dict):
        self.deliver(notice)
        # 顺手推给「拍板事件流」：本地监听器按任务订阅，只挑 ask/answer 那两类。
        # 这里出错不能影响通知本身，所以单独兜住。
        try:
            watch.publish_notice(notice)
        except Exception:
            exc("channel", "拍板事件流推送失败", kind=(notice or {}).get("kind", "?"))
        # 规则上配了「通知到会话」的，把这条也写进那条会话：
        # 任务是后台跑的，错过一条桌面通知就等于没人知道；会话里的人和 Agent 都要看得见。
        try:
            from ..factory import automation_chat
            automation_chat.on_notice(notice)
        except Exception:
            exc("channel", "写进会话失败（通知没进会话）",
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
