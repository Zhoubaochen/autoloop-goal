"""Web 端冒烟：Flask 管理页面 + 规则 CRUD + 执行记录（无需 iCode）。

用 flask test_client 在进程内跑，不起真端口。
覆盖：页面渲染 / 规则增删改查（含校验）/ 试跑 / 事件→任务→执行记录→事实链 /
     卡片回答 / 旧 /v1/* 兼容端点。
运行：  python tests/smoke_web.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ASK_SCRIPT = (
    "print('活干完了，请拍板'); "
    "print('```agent-autoloop'); "
    "print('{\"ask\":[{\"title\":\"继续吗\",\"text\":\"下一步\","
    "\"options\":[\"继续\",\"停止\"]}]}'); "
    "print('```')"
)


def main() -> int:
    try:
        import flask  # noqa: F401
    except ImportError:
        print("SKIP: 未安装 flask（pip install flask）")
        return 0

    from autoloop.config import Config
    from autoloop.kernel import Kernel
    from autoloop.protocol import Event
    from autoloop.sources.http import HttpSource
    from autoloop.store import Store
    from autoloop.webapp import create_app

    home = Path(tempfile.mkdtemp()) / "web-home"
    home.mkdir()
    (home / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
    (home / "config.json").write_text(json.dumps({
        "agents": {"fake": {"use": "command",
                            "command": [sys.executable, "-c", ASK_SCRIPT]}},
        "channels": {}, "notify": [],
        "hub": {"host": "127.0.0.1", "port": 4180},
    }), encoding="utf-8")
    os.environ["AGENT_AUTOLOOP_HOME"] = str(home)

    config = Config.load(home / "config.json")
    store = Store(home / "autoloop.db")
    kernel = Kernel(config, store)
    kernel.reload_rules()

    from autoloop.worker import Worker
    worker = Worker(kernel, config)

    source = HttpSource(kernel, config, {})
    app = create_app(source)
    c = app.test_client()

    def assert_ok(cond, msg):
        if not cond:
            raise AssertionError(msg)

    # 1) 页面（含侧边菜单导航与概览）
    r = c.get("/")
    html = r.get_data(as_text=True)
    assert_ok(r.status_code == 200 and "autoloop" in html,
              f"GET / 失败: {r.status_code}")
    for marker in ('data-panel="overview"', 'data-panel="rules"',
                   'data-panel="jobs"', 'data-panel="cards"',
                   'id="panel-overview"', 'id="panel-rules"', "概览"):
        assert_ok(marker in html, f"页面缺少导航元素: {marker}")
    static_css = ("base.css", "ledger.css", "mock.css")
    static_js = ("core.js", "dashboard.js", "tasks.js", "mock.js")
    css_blob = ""
    for name in static_css:
        r = c.get(f"/static/css/{name}")
        assert_ok(r.status_code == 200, f"静态样式缺失: {name}")
        css_blob += r.get_data(as_text=True)
    js_blob = ""
    for name in static_js:
        r = c.get(f"/static/js/{name}")
        assert_ok(r.status_code == 200, f"静态脚本缺失: {name}")
        js_blob += r.get_data(as_text=True)
    assert_ok("Agent 响应" in js_blob,
              "页面执行记录缺少「Agent 响应」列，用户看不到 Agent 说了什么")
    assert_ok("respfull" in css_blob, "页面缺少响应全文展示样式")
    assert_ok("跟进任务" in js_blob, "页面回答后没提示「跟进任务 id 已排队」")
    assert_ok("标完成" in js_blob and "jobOps" in js_blob,
              "执行记录页缺少手动干预按钮")
    print("GET / 页面 OK（菜单导航 + 概览 + 静态资源 + 任务干预按钮）")

    # 登录页不能带 Referrer-Policy: no-referrer：非回环 HTTP 下 Chromium 表单 POST
    # 会因此发 Origin: null，被同源守卫当成跨站请求 403。
    r = c.get("/login")
    assert_ok(r.status_code == 200 and
              (r.headers.get("Referrer-Policy") or "") == "same-origin",
              f"登录页 Referrer-Policy 不对: {r.headers.get('Referrer-Policy')}")
    print("登录页 Referrer-Policy OK（same-origin）")

    # 1.5) 技能文件存在且与 API 对齐（防止文档漂移）
    skill = ROOT / "skills" / "autoloop" / "SKILL.md"
    assert_ok(skill.exists(), "缺少 skills/autoloop/SKILL.md")
    skill_text = skill.read_text(encoding="utf-8")
    for marker in ("POST /api/rules", "PUT /api/rules", "DELETE /api/rules",
                   "0 9 * * 1-5", "30 18 * * 1,3,5", "*/30 * * * *",
                   "HUB_NOT_RUNNING", "409"):
        assert_ok(marker in skill_text, f"技能文档缺少关键内容: {marker}")
    print("skills/autoloop/SKILL.md 校验 OK")

    # 2) 规则列表（空）
    r = c.get("/api/rules")
    assert_ok(r.status_code == 200 and r.get_json()["rules"] == [], "初始规则列表应为空")
    print("GET /api/rules OK")

    # 3) 新增规则
    body = {"name": "daily-log", "when": {"cron": "30 18 * * 1-5", "manual": True},
            "to": "值班", "prompt": "检查日志和告警，有问题发卡片",
            "agent": "fake", "cwd": "/tmp", "parallel": 1}
    r = c.post("/api/rules", json=body)
    assert_ok(r.status_code == 200 and r.get_json()["ok"], f"新增失败: {r.get_json()}")
    print("POST /api/rules OK")

    # 4) 同名重复 → 409
    r = c.post("/api/rules", json=body)
    assert_ok(r.status_code == 409, f"同名应 409，实际 {r.status_code}")
    print("同名冲突 409 OK")

    # 5) 非法 cron → 400
    r = c.post("/api/rules", json={"name": "bad", "when": {"cron": "not-cron"}, "prompt": "x"})
    assert_ok(r.status_code == 400, f"非法 cron 应 400，实际 {r.status_code}")
    print("非法 cron 400 OK")

    # 6) 更新规则
    body2 = dict(body, when={"cron": "0 9 * * *", "manual": True})
    r = c.put("/api/rules/daily-log", json=body2)
    assert_ok(r.status_code == 200 and r.get_json()["ok"], f"更新失败: {r.get_json()}")
    saved = json.loads((home / "rules.json").read_text(encoding="utf-8"))
    assert_ok(saved["rules"][0]["when"]["cron"] == "0 9 * * *", "rules.json 未更新")
    print("PUT /api/rules OK（已落盘 + 热重载）")

    # 7) 试跑 manual 规则 → 任务入队
    r = c.post("/api/rules/daily-log/try")
    assert_ok(r.status_code == 200 and r.get_json()["jobs"] == 1,
              f"试跑失败: {r.get_json()}")
    # 立刻再点一次：上一个任务还没跑完 → 400，但原因必须说人话（不是"规则不可触发"）
    r = c.post("/api/rules/daily-log/try")
    msg = r.get_json().get("error", "")
    assert_ok(r.status_code == 400 and "还没跑完" in msg,
              f"重复试跑的 400 原因不对: {r.get_json()}")
    # 不存在的规则 → 明确说不存在
    r = c.post("/api/rules/nope/try")
    assert_ok(r.status_code == 400 and "不存在" in r.get_json().get("error", ""),
              f"不存在规则的提示不对: {r.get_json()}")
    print("POST /api/rules/<name>/try OK（400 原因可区分：还没跑完 / 不存在）")

    # 8) 跑 worker → 产生卡片
    worker.run_once()
    r = c.get("/api/state")
    cards = r.get_json()["open_cards"]
    assert_ok(len(cards) == 1, f"应有 1 张卡片，实际 {len(cards)}")
    print("待拍板卡片 OK")

    # 9) 执行记录
    r = c.get("/api/jobs")
    data = r.get_json()
    assert_ok(data["total"] >= 1 and len(data["jobs"]) >= 1, f"执行记录为空: {data}")
    job_id = data["jobs"][0]["id"]
    assert_ok(data["jobs"][0]["status"] == "waiting", "任务应为等拍板状态")
    assert_ok("output_preview" in data["jobs"][0] and "output_chars" in data["jobs"][0],
              f"/api/jobs 没返回 Agent 响应摘要: {data['jobs'][0]}")
    assert_ok(data["jobs"][0]["output_chars"] > 0,
              "Agent 有输出，但执行记录里 output_chars 为 0（响应没落库）")
    print("GET /api/jobs OK, total =", data["total"])

    # 页面里 Agent 回复的链接要能点（linkify 而不是直接塞原文）
    assert_ok("function linkify" in js_blob, "页面缺少 linkify（回复里的链接点了没反应）")
    # 详情页：Markdown 渲染 + 长内容先折叠（renderMd 内部已走 linkify）
    assert_ok("function renderMd" in js_blob, "页面缺少 Markdown 渲染，MD 响应只能当纯文本看")
    assert_ok("function foldMd" in js_blob, "页面缺少长内容折叠，长响应会整段铺开")
    assert_ok("foldMd(rep," in js_blob and "foldMd(outShow," in js_blob,
              "详情页的结论 / Agent 响应没走折叠渲染")
    assert_ok("stripReceipt" in js_blob, "详情页没有隐藏回执块，响应里会露出协议 JSON")

    # 9a) 定时任务导出 / 导入（备份与恢复）
    r = c.get("/api/rules/export")
    assert_ok(r.status_code == 200, f"导出失败: {r.status_code}")
    assert_ok("attachment" in (r.headers.get("Content-Disposition") or ""),
              f"导出没带下载头: {r.headers}")
    exported = json.loads(r.get_data(as_text=True))
    assert_ok(exported.get("rules"), f"导出内容没有规则: {exported}")
    assert_ok("version" in exported and "exportedAt" in exported, "导出缺版本/时间")

    # merge：只补新增，同名跳过
    r = c.post("/api/rules/import", json={"rules": [
        {"name": "imported-a", "when": {"manual": True}, "prompt": "a"},
        {"name": "imported-a", "when": {"manual": True}, "prompt": "a"},   # 同名
    ], "mode": "merge"})
    d = r.get_json()
    assert_ok(r.status_code == 200 and d["imported"] == 1 and d["skipped"] == 1,
              f"merge 结果不对: {d}")
    # replace：同名覆盖
    r = c.post("/api/rules/import", json={"rules": [
        {"name": "imported-a", "when": {"manual": True}, "prompt": "改过的"},
    ], "mode": "replace"})
    assert_ok(r.get_json()["replaced"] == 1, f"replace 没覆盖: {r.get_json()}")
    r = c.get("/api/rules")
    names = [x["name"] for x in r.get_json()["rules"]]
    assert_ok(names.count("imported-a") == 1, "覆盖后出现重复规则")
    rule = [x for x in r.get_json()["rules"] if x["name"] == "imported-a"][0]
    assert_ok(rule["prompt"] == "改过的", f"覆盖没生效: {rule}")

    # merge 全部同名：导入动作成功，但本机规则一条不动
    r = c.post("/api/rules/import", json={"rules": [
        {"name": "imported-a", "when": {"manual": True}, "prompt": "别覆盖我"},
    ], "mode": "merge"})
    d = r.get_json()
    assert_ok(r.status_code == 200 and d["imported"] == 0 and d["skipped"] == 1,
              f"全部同名跳过结果不对: {d}")
    rule = [x for x in c.get("/api/rules").get_json()["rules"] if x["name"] == "imported-a"][0]
    assert_ok(rule["prompt"] == "改过的", f"同名跳过时被覆盖了: {rule}")
    # 坏规则不能写进去
    r = c.post("/api/rules/import", json={"rules": [{"name": "bad", "prompt": "x"}]})
    assert_ok(r.status_code == 400, f"没有 when 的规则应被拒: {r.get_json()}")
    r = c.post("/api/rules/import", json={"rules": []})
    assert_ok(r.status_code == 400, "空 rules 应 400")
    print("定时任务导出 / 导入 OK（merge / replace / 坏规则拒绝）")

    # 9b) 分页：多造 5 个任务，按 size=2 翻页
    from autoloop.kernel import Job as _Job
    for i in range(5):
        j = _Job(id=f"job_page_{i}", rule="demo", agent="fake", cwd="",
                 prompt="p", event_id=f"ev_page_{i}", etype="cron.demo",
                 object="demo", hop=1, status="done")
        kernel.jobs[j.id] = j
    r = c.get("/api/jobs?size=2&page=1")
    d1 = r.get_json()
    r = c.get("/api/jobs?size=2&page=2")
    d2 = r.get_json()
    r = c.get("/api/jobs?size=2&page=99")
    d3 = r.get_json()
    assert_ok(d1["page"] == 1 and d1["size"] == 2 and len(d1["jobs"]) == 2,
              f"第 1 页应返回 2 条: {d1}")
    assert_ok(d1["pages"] >= 3, f"总页数算错: {d1}")
    assert_ok({j["id"] for j in d1["jobs"]}.isdisjoint({j["id"] for j in d2["jobs"]}),
              "第 1 页和第 2 页返回了相同任务")
    assert_ok(d3["page"] == d3["pages"], f"页码越界应回落到最后一页: {d3}")
    assert_ok(d1["matched"] == d1["total"], f"未筛选时 matched 应等于 total: {d1}")
    print("执行记录分页 OK（pages =", d1["pages"], "）")

    # 9c) 链折叠：回答一次卡片 → 续跑任务挂在同一 root 下，列表只显示 1 条
    from autoloop.kernel import Card
    # 用一张自己造的卡片测，别消耗后面用例要答的那张
    from autoloop.kernel import Card, Job as _JChain
    base = _JChain(id="job_chain_root", rule="demo", agent="fake", cwd="",
                   prompt="p", event_id="ev_chain", etype="cron.demo",
                   object="demo", hop=1, status="waiting")
    kernel.jobs[base.id] = base
    card = Card(id="card_chain", job_id=base.id, title="要继续吗",
                text="下一步改配置", options=["继续", "暂停"], key="answer")
    kernel.cards[card.id] = card
    card_id = card.id
    if card_id:
        kernel.answer_card(card_id, 0)          # 第 1 轮 → 生成第 2 轮
        r = c.get("/api/jobs?size=500")
        folded = r.get_json()
        roots = [j for j in folded["jobs"] if j["chain_count"] >= 2]
        assert_ok(roots, f"有续跑任务却没折叠成链: {folded['jobs']}")
        assert_ok(len(roots) == 1, f"同一条链应只出现 1 行，实际 {len(roots)} 行")
        assert_ok(folded["matched"] < folded["matched_jobs"], "折叠后条目数应少于任务数")

        # 详情里能看到整串任务 + 当时的回答
        r = c.get(f"/api/jobs/{roots[0]['id']}")
        detail = r.get_json()
        assert_ok(len(detail["chain_jobs"]) >= 2,
                  f"详情链应包含多轮，实际 {len(detail['chain_jobs'])}")
        qs = [q for x in detail["chain_jobs"] for q in x.get("questions", [])]
        assert_ok(qs and qs[0]["answer"], f"详情里没记录当时选了什么: {detail}")
        print("链折叠 + 回答留痕 OK（链", roots[0]["chain_count"], "轮）")

        # chain=flat 能平铺全部轮次
        r = c.get("/api/jobs?chain=flat&size=500")
        flat = r.get_json()
        assert_ok(flat["matched"] == flat["matched_jobs"],
                  f"flat 模式应平铺全部任务: {flat['matched']} != {flat['matched_jobs']}")
        print("chain=flat 平铺 OK")

    # 10) 任务详情 + 事实链
    r = c.get(f"/api/jobs/{job_id}")
    d = r.get_json()
    assert_ok(d["ok"] and d["chain"], f"详情/事实链为空: {d}")
    assert_ok(d["job"].get("output"), "详情里没有 Agent 响应全文")
    assert_ok("ask" in d["job"]["output"] or "agent-autoloop" in d["job"]["output"],
              f"响应全文看起来不对: {d['job']['output'][:80]!r}")
    kinds = {f["kind"] for f in d["chain"]}
    assert_ok("event" in kinds and "job" in kinds, f"事实链应含 event+job: {kinds}")
    print("GET /api/jobs/<id> OK（事实链含", kinds, "）")

    # 11) 回答卡片
    r = c.post("/api/answer", json={"card_id": cards[0]["id"], "answer": "0"})
    assert_ok(r.status_code == 200 and r.get_json()["ok"], f"回答失败: {r.get_json()}")
    assert_ok(r.get_json().get("job_id"), "回答接口没返回跟进任务 id（页面无法提示用户后续）")
    assert_ok("跟进" in (r.get_json().get("message") or ""),
              f"回答接口没给出「已排队」提示: {r.get_json()}")
    print("POST /api/answer OK")

    # 11.5) 回答后原任务必须收尾：否则页面显示「等拍板」而拍板页是空的
    r = c.get("/api/state")
    assert_ok(r.get_json()["open_cards"] == [], "回答后不应还有待拍板卡片")
    r = c.get(f"/api/jobs/{job_id}")
    assert_ok(r.get_json()["job"]["status"] == "done",
              f"回答后原任务应完成，实际 {r.get_json()['job']['status']}")
    print("回答后任务收尾 OK（不再有僵尸等拍板）")

    # 11.6) 手动干预执行记录：重跑 / 标完成 / 标失败
    r = c.post(f"/api/jobs/{job_id}/action", json={"action": "requeue"})
    assert_ok(r.status_code == 200 and r.get_json()["job"]["status"] == "queued",
              f"重跑失败: {r.get_json()}")
    r = c.post(f"/api/jobs/{job_id}/action", json={"action": "done"})
    assert_ok(r.get_json()["job"]["status"] == "done", f"标完成失败: {r.get_json()}")
    r = c.post(f"/api/jobs/{job_id}/action",
               json={"action": "failed", "note": "人工判定失败"})
    assert_ok(r.get_json()["job"]["status"] == "failed", f"标失败失败: {r.get_json()}")
    assert_ok("人工判定" in (r.get_json()["job"]["error"] or ""), "失败原因没落库")
    # 运行中的任务必须允许强制标完成/失败（Agent 卡死时用户在页面上收尾）
    from autoloop.kernel import Job
    kernel._save_job(Job(id="job_running", rule="daily-log", agent="fake", cwd="",
                         prompt="p", event_id="e", etype="demo", object="o", hop=1,
                         status="running"))
    r = c.post("/api/jobs/job_running/action", json={"action": "done", "note": "卡住了"})
    assert_ok(r.status_code == 200 and r.get_json()["job"]["status"] == "done",
              f"运行中任务不能强制标完成: {r.get_json()}")
    kernel._save_job(Job(id="job_running2", rule="daily-log", agent="fake", cwd="",
                         prompt="p", event_id="e2", etype="demo", object="o", hop=1,
                         status="running"))
    r = c.post("/api/jobs/job_running2/action",
               json={"action": "failed", "note": "Agent 卡死"})
    assert_ok(r.status_code == 200 and r.get_json()["job"]["status"] == "failed",
              f"运行中任务不能强制标失败: {r.get_json()}")
    print("运行中任务可强制标完成/失败 OK")

    r = c.post("/api/jobs/job_not_exist/action", json={"action": "done"})
    assert_ok(r.status_code == 404, f"不存在的任务应 404，实际 {r.status_code}")
    r = c.post(f"/api/jobs/{job_id}/action", json={"action": "nonsense"})
    assert_ok(r.status_code == 400, f"非法操作应 400，实际 {r.status_code}")
    print("POST /api/jobs/<id>/action OK（重跑 / 完成 / 失败 / 404 / 400）")

    # 12) 旧 /v1/* 兼容端点
    r = c.post("/v1/events", json={"type": "x.y", "object": "o"})
    assert_ok(r.status_code == 200, "POST /v1/events 应可用")
    r = c.get("/v1/state")
    assert_ok(r.status_code == 200, "GET /v1/state 应可用")
    r = c.post("/v1/reload")
    assert_ok(r.status_code == 200 and "daily-log" in r.get_json()["rules"],
              "POST /v1/reload 应可用")
    print("旧 /v1/* 端点兼容 OK")

    # 13) 删除规则
    r = c.delete("/api/rules/daily-log")
    assert_ok(r.status_code == 200, f"删除失败: {r.get_json()}")
    r = c.delete("/api/rules/daily-log")
    assert_ok(r.status_code == 404, "重复删除应 404")
    print("DELETE /api/rules OK")

    store.close()
    print("\nWEB SMOKE PASS: Flask 页面 + 规则 CRUD + 执行记录 + 兼容端点全链路跑通")
    return 0


if __name__ == "__main__":
    sys.exit(main())

