"""外部文本净化：凡是来自事件 / 用户输入、可能进入提示词或日志的字符串，都先过这里。

防线是「让外部值失去指令能力」，不是靠关键词黑名单：
- 去 C0/C1 控制符、零宽字符、双向覆盖符（防止肉眼看不见的伪指令/伪装）；
- 换行、制表折成单空格（防止在提示词里另起一行写新指令）；
- 拆掉 ```agent-autoloop 协议围栏（防止伪造回执块）；
- 限长（防止把提示词撑爆）。
"""

from __future__ import annotations

import re

FENCE = "```agent-autoloop"

# C0（保留 \t\n\r 交给 flatten 处理）+ DEL + C1
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# 零宽 / 双向控制：攻击者常用它们隐藏字符或颠倒显示顺序
_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff]")


def has_invisible(text: str) -> bool:
    return bool(_INVISIBLE.search(text or ""))


def clean_external(value, limit: int, flatten: bool = True) -> str:
    """净化一个外部字符串；flatten=True 时折成单行。"""
    text = str(value if value is not None else "")
    text = _CTRL.sub("", text)
    text = _INVISIBLE.sub("", text)
    if flatten:
        text = " ".join(text.split())
    else:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(FENCE, "` ` `agent-autoloop")
    if limit > 0 and len(text) > limit:
        text = text[:limit] + "…"
    return text
