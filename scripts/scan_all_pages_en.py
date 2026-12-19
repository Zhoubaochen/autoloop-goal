"""英文模式：逐页 + 逐个页签扫中文残留。用法：python scripts/scan_all_pages_en.py [port]"""
from __future__ import annotations

import re
import sys

from playwright.sync_api import sync_playwright

CJK = re.compile(r"[\u4e00-\u9fff]")
PORT = sys.argv[1] if len(sys.argv) > 1 else "4200"

PAGES = [
    "/",
    "/admin",
    "/v3/",
    "/factory/",
    "/factory/chat",
    "/factory/#/p/autoloop-ui",
    "/factory/#/p/autoloop-ui/t/issue_IL4AMF",
]

DATA_HINTS = ("张三", "autoloop 界面（软件工厂）", "demo-release 仓库", "issue_IL4AMF",
              "autoloop-ui", "主仓库", "产品台账")


def scan(page, label):
    text = page.inner_text("body")
    hits = []
    for line in text.splitlines():
        line = line.strip()
        if not line or not CJK.search(line):
            continue
        if any(h in line for h in DATA_HINTS):
            continue
        hits.append(line[:110])
    attrs = page.evaluate(
        "(() => Array.from(document.querySelectorAll('[placeholder],[title]'))"
        ".map(e => e.getAttribute('placeholder') || e.getAttribute('title')))()"
    )
    attr_hits = [a for a in attrs if a and CJK.search(a)]
    print(f"\n=== {label} · 文本 {len(hits)} · 属性 {len(attr_hits)}")
    for h in hits[:25]:
        print("  T -", h)
    for a in attr_hits[:10]:
        print("  A -", a[:80])


with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, channel="msedge")
    page = browser.new_page(viewport={"width": 1600, "height": 1400})
    for path in PAGES:
        page.goto(f"http://127.0.0.1:{PORT}{path}", wait_until="networkidle")
        page.wait_for_timeout(1600)
        scan(page, path)
        # 页内的页签/分段控件：点一遍再扫
        tabs = page.evaluate(
            "(() => Array.from(document.querySelectorAll('.tab,.seg button,[role=tab],.nav-item'))"
            ".map((e, i) => i))()"
        )
        for i in tabs:
            try:
                page.evaluate(
                    "((i) => { const els = document.querySelectorAll('.tab,.seg button,[role=tab],.nav-item');"
                    " if (els[i]) els[i].click(); })(%d)" % i
                )
                page.wait_for_timeout(900)
                scan(page, f"{path} · tab#{i}")
            except Exception as exc:  # noqa: BLE001
                print(f"  (tab#{i} 跳过: {exc})"[:120])
            page.goto(f"http://127.0.0.1:{PORT}{path}", wait_until="networkidle")
            page.wait_for_timeout(800)
    browser.close()
