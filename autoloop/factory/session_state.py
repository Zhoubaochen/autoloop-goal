"""这一轮对话续的是哪个 Agent 原生会话（iCode `-s` / OpenCode `--session`）。

为什么用线程局部而不是层层传参：一句话要经过 handle → _ask_guarded → ask_agent
好几层，中途还有「动作名不对重问一次」「项目 id 写错重说一遍」这类补问，每一处
都得知道同一个会话 id。放在线程里，入口设一次、出口取一次，中间所有调用自然共享。

一条铁律：会话 id 只在**同一个人、同一段会话、同一台 Agent** 之间复用。
- 换 Agent（甚至只是换了模型）就丢：另一个会话里的上下文是别的模型说的；
- 页面把消息截断了也丢（在 chats 那边清），否则模型会接着一段页面上已经不存在的对话说话。
"""

from __future__ import annotations

import threading

_L = threading.local()


def reset(session_id: str = "") -> None:
    """每轮开始时调一次：带上这段会话上次续到的 id，清掉上一轮抓到的。"""
    _L.base = str(session_id or "")
    _L.captured = ""
    _L.reopened = False


def note_reopened() -> None:
    """这一轮的会话 id 在 Agent 那边已经没了，丢掉重开过一次。

    只用来给答复补一句「前文是从会话记录里重新载入的」：不这么写，人看到上下文
    突然接不上，会以为是系统丢了消息。
    """
    _L.reopened = True


def reopened() -> bool:
    return bool(getattr(_L, "reopened", False))


def note(session_id: str) -> None:
    """Agent 回来之后记下它这轮实际用的会话 id（首次对话就是它新建的那个）。"""
    sid = str(session_id or "").strip()
    if sid:
        _L.captured = sid


def current() -> str:
    """这一轮该续哪个会话：本轮刚拿到的最新，其次才是入口带来的那个。"""
    return str(getattr(_L, "captured", "") or getattr(_L, "base", "") or "")


def captured() -> str:
    """本轮 Agent 回报的会话 id（没有就是空着，调用方就不该覆盖库里已有的）。"""
    return str(getattr(_L, "captured", "") or "")
