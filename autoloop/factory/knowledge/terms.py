"""知识检索的别名词表：用户怎么说 ≠ 文档怎么写。

为什么要有这一层
----------------
索引是按字面建的（中文切单字 + FTS5 短语匹配），"链接作废" 搜不到写 "链接失效"
的页。词表就是把这层差距补上的一小块：只覆盖高频的黑话/别名，不追求写全——
写全是做不到的，中文同义说法是开放集合。

文件放数据目录（`home/kb_terms.json`），不放仓库：这是每个团队的私有词，
跟着数据走、备份带上、重建索引不会丢。

格式：{"作废": ["失效", "过期"], "挂 md": ["接入", "文档"]}
键和值都是「说法」，检索时把键命中当成值的同义说法，命中后打 0.85 折排后面。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, Iterable, List

DEFAULT_DISCOUNT = 0.85
TERMS_FILE = "kb_terms.json"
MAX_ALIASES = 6


def terms_path(home) -> Path:
    return Path(home) / TERMS_FILE


def load(home) -> Dict[str, List[str]]:
    """读词表；文件不在、读坏了都返回空表——检索不能因为词表挂了就不工作。"""
    p = terms_path(home)
    try:
        raw = json.loads(p.read_text(encoding="utf-8") or "{}")
    except Exception:      # noqa: BLE001
        return {}
    out: Dict[str, List[str]] = {}
    if not isinstance(raw, dict):
        return {}
    for k, v in raw.items():
        key = str(k or "").strip()
        if not key or key.startswith("_"):      # `_comment` 这类说明行跳过
            continue
        vals: Iterable = v if isinstance(v, (list, tuple)) else [v]
        clean = [str(x).strip() for x in vals if str(x or "").strip()]
        if clean:
            out[key] = clean[:MAX_ALIASES]
    return out


def save(home, table: Dict[str, List[str]]) -> Path:
    p = terms_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    body = {"_comment": "用户怎么说 → 文档怎么写。只覆盖高频黑话，别追求写全。",
            **{k: list(v) for k, v in (table or {}).items()}}
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p


def add(home, word: str, aliases: List[str]) -> Dict[str, List[str]]:
    """追加一条映射（同键合并去重），返回新表。批准一条「缺词」动作时用它。"""
    table = load(home)
    key = str(word or "").strip()
    if not key:
        return table
    cur = list(table.get(key) or [])
    for a in aliases or []:
        a = str(a or "").strip()
        if a and a != key and a not in cur:
            cur.append(a)
    table[key] = cur[:MAX_ALIASES]
    save(home, table)
    return table


def lookup(table: Dict[str, List[str]], q: str) -> List[str]:
    """这句话能触发哪些别名。键出现在问句里，就把它的值都带出来。"""
    text = str(q or "")
    if not text:
        return []
    out: List[str] = []
    for key, vals in (table or {}).items():
        if key and key in text:
            for v in vals:
                if v not in out:
                    out.append(v)
    return out
