"""通用 Webhook 通道：钉钉 / 企业微信 / Slack / Discord 机器人。

config.json:
  "channels": {
    "dingtalk": {"use": "webhook", "kind": "dingtalk", "url": "https://oapi.dingtalk.com/robot/send?access_token=..."},
    "wecom":   {"use": "webhook", "kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."},
    "slack":   {"use": "webhook", "kind": "slack", "url": "https://hooks.slack.com/services/..."}
  }
"""

from __future__ import annotations

import json
import urllib.request


class Channel:
    def __init__(self, spec: dict, config=None):
        self.spec = spec or {}
        self.url = self.spec.get("url", "")
        self.kind = self.spec.get("kind", "dingtalk")

    def send(self, notice: dict):
        if not self.url:
            return
        card = notice.get("card")
        if card:
            text = f"🤖 {card.get('title', '')}\n{card.get('text', '')}\n选项: " \
                   + " / ".join(str(o) for o in card.get("options", [])) \
                   + "\n回答: agent-autoloop answer <card_id> <选项>"
        else:
            text = f"🤖 {notice.get('text', '')}"
        payload = self._payload(text)
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()

    def _payload(self, text: str) -> dict:
        if self.kind == "dingtalk":
            return {"msgtype": "text", "text": {"content": text}}
        if self.kind == "wecom":
            return {"msgtype": "text", "text": {"content": text}}
        if self.kind == "slack":
            return {"text": text}
        if self.kind == "discord":
            return {"content": text}
        return {"text": text}
