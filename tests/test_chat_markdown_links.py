"""会话正文里的裸链接：中文和全角标点必须算边界。

从 chat.html 里把真正在跑的那条正则抠出来跑，避免测试和实现各写一份。
"""
from __future__ import annotations

import re
from pathlib import Path

TPL = Path(__file__).resolve().parents[1] / "autoloop" / "templates" / "chat.html"


def _patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    src = TPL.read_text(encoding="utf-8")
    line = next((l for l in src.splitlines() if r"https?:\/\/" in l and "(^|" in l), None)
    assert line, "chat.html 里的裸链接正则没找到，改名字了？"
    start = line.index("/(^|") + 1
    body = line[start:line.rindex("/g,")]
    pat = body.replace(r"\/", "/")
    strip = r"""[.,;:!?'"”’]+$"""
    return re.compile(pat), re.compile(strip)


def _link(text: str) -> tuple[str, str, str]:
    """返回 (前缀, 链接, 尾巴)；没匹配到就空链接。"""
    pat, strip = _patterns()
    m = pat.search(text)
    if not m:
        return text, "", ""
    url = strip.sub("", m.group(2))
    return m.group(1), url, text[m.end():]


def test_chinese_after_url_is_not_swallowed():
    pre, url, tail = _link("见 https://gitee.com/a/b详情说明")
    assert url == "https://gitee.com/a/b"
    assert tail == "详情说明"


def test_fullwidth_punctuation_stops_link():
    pre, url, tail = _link("（https://gitee.com/a/b）然后")
    assert (pre, url, tail) == ("（", "https://gitee.com/a/b", "）然后")


def test_sentence_punctuation_stops_link():
    pre, url, tail = _link("地址 https://gitee.com/a/b。下一步")
    assert url == "https://gitee.com/a/b"
    assert tail == "。下一步"


def test_ascii_tail_punctuation_is_trimmed():
    _, url, _ = _link("see https://example.com/x.")
    assert url == "https://example.com/x"


def test_ascii_url_with_query_and_dash_kept():
    _, url, tail = _link("a (https://example.com/x?y=1#z) b")
    assert url == "https://example.com/x?y=1#z"
    assert tail == ") b"
