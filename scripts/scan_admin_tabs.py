import re
from playwright.sync_api import sync_playwright
CJK=re.compile(r"[\u4e00-\u9fff]")
with sync_playwright() as p:
    b=p.chromium.launch(headless=True, channel="msedge")
    pg=b.new_page(viewport={"width":1600,"height":1400})
    pg.goto("http://127.0.0.1:4200/admin", wait_until="networkidle"); pg.wait_for_timeout(1500)
    tabs=pg.evaluate("(() => Array.from(document.querySelectorAll('button,a')).map(e=>(e.textContent||'').trim()).filter(t=>['Overview','Settings','Runtime','Agents','Channels','Tokens','Backup & logs'].includes(t)))()")
    print("tabs:", tabs)
    for name in ["Overview","Settings","Runtime","Agents","Channels","Tokens","Backup & logs"]:
        try:
            pg.get_by_text(name, exact=True).first.click()
            pg.wait_for_timeout(1200)
        except Exception as e:
            print(name, "click fail", str(e)[:60]); continue
        text=pg.inner_text("body")
        hits=[l.strip() for l in text.splitlines() if l.strip() and CJK.search(l)]
        print(f"\n=== admin/{name} · {len(hits)}")
        for h in hits[:15]: print("  -", h[:110])
    b.close()
