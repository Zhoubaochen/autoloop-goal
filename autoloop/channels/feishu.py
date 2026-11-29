"""飞书通道：自定义机器人 Webhook 发送 + 回答链接。

说明：飞书完整交互卡片需要开放平台回调服务器；本实现走 Webhook 发消息，
消息里带回答链接（需 hub.publicUrl 可达）或 CLI 回答命令，零依赖可用。

config.json:
  "channels": {"feishu": {"use": "feishu", "webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"}}
  "hub": {"publicUrl": "http://你的内网IP:端口"}   # 供回答链接使用
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request


class Channel:
    def __init__(self, spec: dict, config=None):
        self.spec = spec or {}
        self.webhook = self.spec.get("webhook", "")
        self.config = config

    def _public_url(self) -> str:
        if self.config and self.config.hub:
            return str(self.config.hub.get("publicUrl", "")).rstrip("/")
        return ""

    def send(self, notice: dict):
        if not self.webhook:
            return
        card = notice.get("card")
        if card:
            base = self._public_url()
            if base:
                link = base + "/v1/answer?card=" + urllib.parse.quote(card.get("id", ""))
                tail = f"\n点此回答: {link}"
            else:
                tail = "\n回答: agent-autoloop answer <card_id> <选项>"
            text = (f"[Agent 问你一个问题]\n{card.get('title', '')}\n"
                    f"{card.get('text', '')}\n选项: "
                    + " / ".join(str(o) for o in card.get("options", [])) + tail)
        else:
            text = f"[Agent 通知]\n{notice.get('text', '')}"
        body = {"msg_type": "text", "content": {"text": text}}
        req = urllib.request.Request(
            self.webhook, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
