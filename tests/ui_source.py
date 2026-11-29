"""读取当前前端结构：单文件模板 + 拆分后的静态 JS。

0.19 之后前端脚本从 index.html 拆到 autoloop/static/js/*.js，
旧测试如果只看模板会误报「函数/文案不存在」。统一从这里取。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "autoloop" / "templates" / "index.html"
JS_DIR = ROOT / "autoloop" / "static" / "js"


def html() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def js() -> str:
    return "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted(JS_DIR.glob("*.js"))
    )


def ui() -> str:
    return html() + "\n" + js()
