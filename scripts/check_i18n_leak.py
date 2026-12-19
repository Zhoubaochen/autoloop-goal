#!/usr/bin/env python3
"""英文界面的中文残留检查（真浏览器，不是正则猜）。

为什么要用浏览器：工厂页大量文案是 JS 渲染的，服务端 after_request 只翻静态 HTML，
`ui-i18n.js` 在浏览器里再翻一遍——漏网的字只有真渲染出来才看得见。

做法：
1. 在临时目录起一个隔离 hub（language=en），造一个 git 仓 + 一个项目 + 一张工单；
2. 用 chromium 打开工厂首页和这张工单页，取 body 可见文本；
3. 出现汉字就算残留，逐行打出来，退出码 1。

用法：
    python3 scripts/check_i18n_leak.py [--limit 40] [--keep] [--lang en|zh]

不带 --lang 时两件事都做：先英文界面扫残留（0 处才过），再中文界面验关键文案还在
（防止为了去中文把中文界面改坏）。两段任一失败退出码 1。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CJK = re.compile("[\u4e00-\u9fff]")
CHROMIUM = "/usr/local/bin/chromium"
# 中文界面必须还在的串：英文模式下被修掉的这几处，中文侧不能跟着丢
ZH_MUST = ["需求分析", "次", "还没有目标", "未配置"]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http(url: str, payload: dict | None = None, timeout: float = 10.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=check",
                    "-c", "user.email=check@local", *args],
                   check=True, capture_output=True)


def _seed_repo(home: Path) -> Path:
    repo = home / "demo-repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True,
                   capture_output=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / "pom.xml").write_text(
        "<project><artifactId>demo</artifactId></project>\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _wait_ready(base: str, limit: float = 40.0) -> None:
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/v1/health", timeout=1.0) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.3)
            continue
        time.sleep(0.3)
    raise SystemExit("hub 没起来，检查 %s 的日志" % base)


def _start_hub(home: Path, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["AGENT_AUTOLOOP_HOME"] = str(home)
    log = open(home / "check-hub.log", "wb")
    proc = subprocess.Popen([sys.executable, "-m", "autoloop", "up"], cwd=str(ROOT),
                            env=env, stdout=log, stderr=subprocess.STDOUT)
    _wait_ready("http://127.0.0.1:%d" % port)
    return proc


def _scan_lines(port: int, pages: list[str], limit: int = 0) -> list[str]:
    """抓这些页面的可见文本，一行一条，带页面前缀。limit<=0 表示不截断。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("没装 playwright，跑不了真浏览器检查：pip install playwright")
    lines: list[str] = []
    with sync_playwright() as p:
        kwargs = {"headless": True}
        if Path(CHROMIUM).exists():
            kwargs["executable_path"] = CHROMIUM
        else:
            # 没装 playwright 自带的 chromium 时借系统 Edge，别让巡检直接跑不了
            kwargs["channel"] = os.environ.get("AL_I18N_CHANNEL", "msedge")
        browser = p.chromium.launch(**kwargs)
        page = browser.new_page(viewport={"width": 1600, "height": 1200})
        try:
            for path in pages:
                page.goto("http://127.0.0.1:%d%s" % (port, path), wait_until="networkidle")
                page.wait_for_timeout(1200)
                text = page.inner_text("body")
                for line in text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    lines.append("%s → %s" % (path, line))
                    if limit and len(lines) >= limit:
                        return lines
        finally:
            browser.close()
    return lines


def _scan(port: int, pages: list[str], limit: int) -> list[str]:
    """兼容老口径：只返回含汉字的行。"""
    found: list[str] = []
    for line in _scan_lines(port, pages, 0):
        if CJK.search(line):
            found.append(line[:200])
            if limit and len(found) >= limit:
                break
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--keep", action="store_true", help="留着临时目录方便排查")
    ap.add_argument("--lang", choices=["en", "zh"], default="",
                    help="只跑一种语言；不给就两种都跑")
    args = ap.parse_args(argv)

    langs = [args.lang] if args.lang else ["en", "zh"]
    failed = 0
    if "en" in langs:
        failed |= _check_en(args)
    if "zh" in langs:
        failed |= _check_zh(args)
    return failed


def _run_hub(language: str, limit: int, keep: bool):
    """起一个隔离 hub，收页面文本。返回 (文案行, 临时目录)。"""

    tmp = Path(tempfile.mkdtemp(prefix="al-i18n-"))
    home = tmp / "home"
    home.mkdir()
    port = _free_port()
    (home / "config.json").write_text(json.dumps({
        "language": language,
        "hub": {"host": "127.0.0.1", "port": port},
        "agents": {}, "channels": {}, "notify": [],
    }, ensure_ascii=False), encoding="utf-8")
    repo = _seed_repo(tmp)

    proc = _start_hub(home, port)
    base = "http://127.0.0.1:%d" % port
    try:
        pid = "demo"
        _http(base + "/factory/api/projects", {
            "id": pid, "name": "Demo", "repo": str(repo), "baseBranch": "main",
            "checks": [{"id": "C1", "type": "command", "cmd": "true", "target": "退出码 0"}],
            "workCopy": True,
        })
        tid = _http(base + "/factory/api/projects/%s/tickets" % pid, {
            "id": "t1", "title": "Demo ticket", "brief": "demo",
            "acceptance": ["pass"],
        })["ticket"]["id"]
        pages = ["/factory/", "/factory/#/p/%s" % pid, "/factory/#/p/%s/t/%s" % (pid, tid), "/"]
        lines = _scan_lines(port, pages, limit)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    if keep:
        print("临时目录：%s" % tmp)
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    return lines, tmp


def _check_en(args) -> int:
    lines, _ = _run_hub("en", args.limit, args.keep)
    leaks = [l for l in lines if CJK.search(l)]
    if leaks:
        print("英文界面还有 %d 处中文：" % len(leaks))
        for line in leaks:
            print("  " + line)
        return 1
    print("英文界面没有中文残留。")
    return 0


def _check_zh(args) -> int:
    lines, _ = _run_hub("zh", 0, args.keep)
    text = "\n".join(lines)
    missing = [k for k in ZH_MUST if k not in text]
    if missing:
        print("中文界面丢了这些文案：%s" % "、".join(missing))
        print("页面文本前 800 字：\n" + text[:800])
        return 1
    print("中文界面关键文案都在：%s" % "、".join(ZH_MUST))
    return 0


if __name__ == "__main__":
    sys.exit(main())
