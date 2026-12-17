"""英文界面的兜底翻译：按「整段文案」把渲染后的页面换成英文。

背景：模板里的中文是直接写死的（几千处），逐个改成 tr('中文','英文') 既不现实也
容易漏。这里改成在渲染结果上做一次精确替换——只替换**文本节点和常见展示属性**
里的整段文案，不碰 <script>，所以不会改坏前端的比较逻辑、状态值和接口字段。

约定：
- key 是模板里原样的中文段（含前后空格、换行需压成空格后再匹配）；
- 命不中的中文原样保留（宁可露出中文，也不乱翻），并提供 `missing()` 方便巡检；
- 只在 i18n 语言为 en 时生效。
"""

from __future__ import annotations

import re

from . import i18n

# 中文 -> 英文。文案表在 ui_text_en.py（按页面分组），这里只做机制。
from .ui_text_en import EN as UI_EN


def _norm(text: str) -> str:
    """去掉全部空白再查表：模板里换行/缩进不该影响命中。"""
    return re.sub(r"\s+", "", text or "")


_NORM_EN: dict[str, str] = {}


def _table() -> dict[str, str]:
    if not _NORM_EN and UI_EN:
        for zh, en in UI_EN.items():
            _NORM_EN[_norm(zh)] = en
    return _NORM_EN


# 只翻译这些属性里的文案；其余属性（id/class/value/name 等）一律不动，免得改坏逻辑
_ATTRS = ("title", "placeholder", "aria-label", "alt")

_TAG_RE = re.compile(r"(<[^<>]*>)")
_ATTR_RE = re.compile(r'(%s)="([^"]*)"' % "|".join(_ATTRS))
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _tr_text(text: str) -> str:
    """文本节点：按整段（空白压缩后）查表，保留原有首尾空白。"""
    if not _CJK.search(text):
        return text
    stripped = text.strip()
    hit = _table().get(_norm(stripped))
    if hit is None:
        return text
    lead = text[: len(text) - len(text.lstrip())]
    tail = text[len(text.rstrip()):]
    return f"{lead}{hit}{tail}"


def _tr_attr(match: re.Match) -> str:
    name, value = match.group(1), match.group(2)
    hit = _table().get(_norm(value))
    if hit is None:
        return match.group(0)
    return f'{name}="{hit}"'


_OPAQUE_RE = re.compile(r"<(?:script|style|textarea|pre)\b[^>]*>.*?</(?:script|style|textarea|pre)>", re.S | re.I)
def _apply_plain(html: str) -> str:
    parts = _TAG_RE.split(html)
    out = []
    for part in parts:
        if part.startswith("<"):
            out.append(_ATTR_RE.sub(_tr_attr, part))
        else:
            out.append(_tr_text(part))
    return "".join(out)


def apply(html: str) -> str:
    """把渲染后的 HTML 换成英文；非 en 语言原样返回。"""
    if not html or not i18n.is_en():
        return html
    try:
        # script/style/textarea/pre 里的内容是代码或用户数据，整块跳过，避免改坏逻辑
        out = []
        pos = 0
        for m in _OPAQUE_RE.finditer(html):
            out.append(_apply_plain(html[pos:m.start()]))
            out.append(m.group(0))
            pos = m.end()
        out.append(_apply_plain(html[pos:]))
        return "".join(out)
    except Exception:  # pragma: no cover —— 兜底：任何异常都不许把页面打崩
        return html


def missing(html: str) -> list[str]:
    """巡检：列出页面上还没英文的文本段（供测试/自检用）。"""
    parts = _TAG_RE.split(html)
    hits = []
    for index, part in enumerate(parts):
        if part.startswith("<"):
            for m in _ATTR_RE.finditer(part):
                if _CJK.search(m.group(2)) and _table().get(_norm(m.group(2))) is None:
                    hits.append(m.group(2).strip())
            continue
        if _CJK.search(part) and _tr_text(part) == part:
            text = part.strip()
            if text:
                hits.append(text)
    return hits
