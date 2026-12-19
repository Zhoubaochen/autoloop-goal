# -*- coding: utf-8 -*-
"""语言切换实测：EN -> ZH 两个方向都必须整页对齐并落盘。

判定口径：点完后等导航完成 + 等 nav 文本变化，再读菜单 / h1 / localStorage / config.json。
"""
import json
import re
import sys

from playwright.sync_api import sync_playwright

URL = "http://127.0.0.1:4200/factory/"
HOME = r"C:\Users\tnt53\Doubao\chats\2026-11-04\new-chat\autoloop-0.22.7-al-home"


def nav(pg):
    return pg.evaluate(
        "(() => Array.from(document.querySelectorAll('.nav a, .nav-item, .menu a'))"
        ".map(e => e.textContent.trim()).filter(Boolean))()"
    )


def h1(pg):
    return (pg.evaluate("(() => (document.querySelector('h1')||{}).textContent || '')()") or "").strip()


def cfg_lang():
    return json.load(open(HOME + r"\config.json", encoding="utf-8")).get("language")


def click_lang(pg, want):
    btn = pg.locator('.lang-seg button[data-lang="%s"]' % want)
    btn.wait_for(state="visible", timeout=15000)
    with pg.expect_navigation(timeout=30000):
        btn.click()
    pg.wait_for_load_state("domcontentloaded")
    pg.wait_for_timeout(1500)


def report(tag, pg):
    print("[%s] 菜单=%s" % (tag, nav(pg)))
    print("      h1=%r  localStorage=%r  config=%r" % (h1(pg), pg.evaluate("localStorage.getItem('autoloop.lang')"), cfg_lang()))


def main():
    with sync_playwright() as p:
        b = p.chromium.launch(channel="msedge", headless=True)
        ctx = b.new_context()
        pg = ctx.new_page()
        pg.goto(URL, wait_until="domcontentloaded")
        pg.evaluate("localStorage.setItem('autoloop.lang','en')")
        pg.reload(wait_until="domcontentloaded")
        pg.wait_for_timeout(1500)
        report("坏状态(本地=en/服务端=zh)", pg)

        click_lang(pg, "en")
        report("点 EN", pg)

        click_lang(pg, "zh")
        report("点 ZH", pg)

        # 再刷一次，确认不是靠内存态撑着
        pg.reload(wait_until="domcontentloaded")
        pg.wait_for_timeout(1200)
        report("ZH 后重开页面", pg)
        b.close()


if __name__ == "__main__":
    sys.exit(main())
