# -*- coding: utf-8 -*-
"""英文模式：扫 /login、/reply、工厂弹层（新建项目/新建工单/编辑工单/导入 issue/回收站）、/v3 新建目标弹层。"""
from __future__ import annotations

import re

from playwright.sync_api import sync_playwright

CJK = re.compile(r"[\u4e00-\u9fff]")
PORT = "4200"
DATA_HINTS = ("张三", "autoloop 界面（软件工厂）", "demo-release 仓库", "issue_", "autoloop-ui",
              "主仓库", "阿斯顿", "发一条-python-语法", "捞菜学英语")


def hits(page):
    lines = [l.strip() for l in page.inner_text("body").splitlines() if l.strip() and CJK.search(l)]
    lines = [l for l in lines if not any(h in l for h in DATA_HINTS)]
    attrs = page.evaluate(
        "(() => Array.from(document.querySelectorAll('[placeholder],[title]'))"
        ".map(e => e.getAttribute('placeholder') || e.getAttribute('title')))()"
    )
    attrs = [a for a in attrs if a and CJK.search(a)]
    return lines, attrs


def report(label, page):
    ls, at = hits(page)
    print(f"\n=== {label} · 文本 {len(ls)} · 属性 {len(at)}")
    for x in ls[:20]:
        print("  T -", x[:110])
    for x in at[:10]:
        print("  A -", x[:90])


with sync_playwright() as p:
    b = p.chromium.launch(headless=True, channel="msedge")
    pg = b.new_page(viewport={"width": 1600, "height": 1400})

    for path in ("/login", "/reply", "/factory/trash"):
        try:
            pg.goto(f"http://127.0.0.1:{PORT}{path}", wait_until="networkidle")
            pg.wait_for_timeout(1200)
            report(path, pg)
        except Exception as exc:  # noqa: BLE001
            print(f"\n=== {path} 打不开: {str(exc)[:80]}")

    pg.goto(f"http://127.0.0.1:{PORT}/factory/", wait_until="networkidle")
    pg.wait_for_timeout(1800)

    for fn, label in (
        ("openProjForm()", "新建项目表单"),
        ("openTicketForm()", "新建工单表单"),
        ("openTicketEdit && openTicketEdit()", "编辑工单"),
        ("openIssueSheet && openIssueSheet()", "导入 issue 弹层"),
    ):
        try:
            pg.evaluate(fn)
            pg.wait_for_timeout(1000)
            report(label, pg)
            pg.evaluate("(() => { const b=document.querySelector('.modal .x,.sheet .x,[data-close]'); if(b) b.click(); else document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'})); })()")
            pg.wait_for_timeout(500)
        except Exception as exc:  # noqa: BLE001
            print(f"\n=== {label} 跳过: {str(exc)[:90]}")

    # 工单详情里的页签（历史/改动/轮次等）
    pg.goto(f"http://127.0.0.1:{PORT}/factory/#/p/autoloop-ui/t/issue_IL4AMF", wait_until="networkidle")
    pg.wait_for_timeout(2000)
    tabs = pg.evaluate("(() => Array.from(document.querySelectorAll('.tab,.seg button,[role=tab]')).length)()")
    for i in range(tabs):
        pg.evaluate("((i)=>{const e=document.querySelectorAll('.tab,.seg button,[role=tab]')[i]; if(e) e.click();})(%d)" % i)
        pg.wait_for_timeout(900)
        report(f"工单详情 tab#{i}", pg)

    # /v3 新建目标弹层
    pg.goto(f"http://127.0.0.1:{PORT}/v3/", wait_until="networkidle")
    pg.wait_for_timeout(1500)
    names = pg.evaluate(
        "(() => Array.from(document.querySelectorAll('button')).map(e=>(e.textContent||'').trim())"
        ".filter(t => /新建|New|添加|Add|模板|Template/.test(t)))()"
    )
    print("\n/v3 按钮:", names[:12])
    for n in names[:4]:
        try:
            pg.get_by_text(n, exact=True).first.click()
            pg.wait_for_timeout(1200)
            report(f"/v3 弹层「{n}」", pg)
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(600)
        except Exception as exc:  # noqa: BLE001
            print(f"  跳过 {n}: {str(exc)[:60]}")

    b.close()
