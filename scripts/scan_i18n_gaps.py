"""静态巡检：模板里还有哪些中文没进英文表。

- 服务端渲染的文本节点/展示属性 → 查 autoloop/ui_text_en.py 的 EN
- <script> 里拼出来的文案        → 查 autoloop/static/js/ui-i18n.js 的 EN

用法：python scripts/scan_i18n_gaps.py [页面名...]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CJK = re.compile(r"[\u4e00-\u9fff]")
ATTR_RE = re.compile(r'(title|placeholder|aria-label|alt)="([^"]*)"')
SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.S | re.I)
TAG_RE = re.compile(r"<[^<>]*>")
STR_RE = re.compile(r"""(['"])((?:(?!\1)[^\\]|\\.){1,400})\1""")


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def load_server_table() -> set[str]:
    sys.path.insert(0, str(ROOT))
    from autoloop.ui_text_en import EN  # noqa: PLC0415
    return {_norm(k) for k in EN}


def load_js_table(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    keys: set[str] = set()
    for m in re.finditer(r"""(?:'([^'\\]*(?:\\.[^'\\]*)*)'|"([^"\\]*(?:\\.[^"\\]*)*)")\s*:\s*['"]""", text):
        key = m.group(1) if m.group(1) is not None else m.group(2)
        if key and CJK.search(key):
            keys.add(_norm(key))
    return keys


def scan_template(path: Path, server: set[str], js: set[str]) -> tuple[list[str], list[str]]:
    html = path.read_text(encoding="utf-8")
    server_miss: list[str] = []
    js_miss: list[str] = []

    scripts = SCRIPT_RE.findall(html)
    body = SCRIPT_RE.sub("<script></script>", html)
    for attr, value in ATTR_RE.findall(body):
        if CJK.search(value) and _norm(value) not in server:
            server_miss.append(f"[{attr}] {value.strip()[:60]}")
    for chunk in TAG_RE.split(body):
        text = chunk.strip()
        if text and CJK.search(text) and _norm(text) not in server:
            server_miss.append(f"[text] {text[:60]}")

    for code in scripts:
        for m in STR_RE.finditer(code):
            value = m.group(2)
            if CJK.search(value) and _norm(value) not in js and _norm(value) not in server:
                js_miss.append(value[:80])
    return sorted(set(server_miss)), sorted(set(js_miss))


def main(argv: list[str]) -> int:
    server = load_server_table()
    js = load_js_table(ROOT / "autoloop" / "static" / "js" / "ui-i18n.js")
    tpl_dir = ROOT / "autoloop" / "templates"
    names = argv or [p.name for p in sorted(tpl_dir.glob("*.html"))]
    total = 0
    for name in names:
        path = tpl_dir / name
        if not path.exists():
            print(f"skip {name}: not found")
            continue
        s_miss, j_miss = scan_template(path, server, js)
        total += len(s_miss) + len(j_miss)
        print(f"\n=== {name} · 服务端 {len(s_miss)} · 脚本 {len(j_miss)}")
        for item in s_miss:
            print("  S", item)
        for item in j_miss:
            print("  J", item)
    print(f"\n合计缺口 {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
