"""造评测数据：一张排期 Excel、一套 mock wiki、一个 Gitee 替身仓库、30 条 gold set。

数据都按 AutoLoop 真实功能写，方便验证"问一句能不能找到并带引用"。
跑法：& <venv python> scripts\make_fixtures.py
"""
from __future__ import annotations

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
FX = os.path.join(os.path.dirname(HERE), "knowledge", "fixtures")


# ---------------------------------------------------------------- Excel
SCHEDULE = [
    ("知识检索", "王博", "进行中", "2026-12-01", "2026-12-28", "中"),
    ("日历月份快跳", "王博", "已上线", "2026-12-20", "2026-12-24", "低"),
    ("待办起止时间", "李倩", "已上线", "2026-12-22", "2026-12-24", "低"),
    ("记忆抽屉挂 md", "李倩", "已上线", "2026-12-23", "2026-12-24", "低"),
    ("交付物分享链接", "陈默", "已上线", "2026-12-10", "2026-12-18", "中"),
    ("分享撤销 epoch", "陈默", "已上线", "2026-12-16", "2026-12-19", "中"),
    ("工单状态机收敛", "赵磊", "进行中", "2026-11-25", "2026-12-30", "高"),
    ("自动化错过补偿", "赵磊", "待开始", "2027-01-05", "2027-01-15", "中"),
    ("连接器统一摄取", "王博", "待开始", "2027-01-06", "2027-01-20", "高"),
    ("夜间沉淀任务", "李倩", "待开始", "2027-01-08", "2027-01-16", "中"),
    ("向量召回试点", "陈默", "待评估", "2027-02-01", "2027-02-20", "低"),
    ("审计检索", "赵磊", "待评估", "2027-02-01", "2027-02-10", "低"),
    ("会话未读标记", "李倩", "待开始", "2027-01-12", "2027-01-19", "低"),
    ("今日开场简报", "王博", "待开始", "2027-01-15", "2027-01-25", "中"),
    ("事件触发审批", "赵磊", "待评估", "2027-02-10", "2027-02-28", "高"),
    ("团队技能库", "陈默", "待评估", "2027-02-15", "2027-03-10", "中"),
    ("日历跨年视图", "李倩", "待评估", "2027-03-01", "2027-03-20", "低"),
    ("导出 PDF 报告", "王博", "已完成", "2026-11-10", "2026-11-28", "低"),
]

RESOURCE = [
    ("王博", "检索/连接器", "1.0", "兼产品设计"),
    ("李倩", "前端/交互", "1.0", "兼验收"),
    ("陈默", "后端/分享", "0.8", "12 月起半投入"),
    ("赵磊", "工单/调度", "1.0", "兼值班"),
]


def make_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment

    d = os.path.join(FX, "excel")
    os.makedirs(d, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "2026Q4排期"
    head = ["模块", "负责人", "状态", "计划开始", "计划结束", "风险"]
    ws.append(head)
    for row in SCHEDULE:
        ws.append(list(row))
    for c in ws[1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEF", (18, 10, 10, 14, 14, 8)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="center")

    ws2 = wb.create_sheet("资源")
    ws2.append(["成员", "职责", "投入", "备注"])
    for r in RESOURCE:
        ws2.append(list(r))
    wb.save(os.path.join(d, "项目排期-2026Q4.xlsx"))


# ---------------------------------------------------------------- wiki
WIKI = [
    dict(id="p001", space="ENG", title="交付物分享链接的签名与 epoch 作废",
         parent="平台 › 交付物 › 分享", updated="2026-12-19",
         body="""分享链接用 HMAC 对 `pid/name#epoch` 签名，链接里带 t 参数。
epoch 是「第几版」：点「取消分享」时 epoch +1，老链接立刻对不上，等于当场作废；
再点「恢复分享」拿到的是新链接，不是原来那条。
状态存在 `<数据目录>/artifacts/.shares.json`，原子替换写入，不建表。
没动过的文件默认仍可分享，老链接继续有效，不需要迁移。"""),
    dict(id="p002", space="ENG", title="长期记忆的 me / project / team 三档归属",
         parent="平台 › 记忆", updated="2026-12-18",
         body="""`memory.sqlite3` 里 `memory.scope` 只有三个值：me / project / team。
me 档按访问 IP 认人（不写 IP，避免一屋子人互相干扰）；project 档 owner 是项目 id；team 档 owner 为空。
Agent 按内容自己判断：我叫王博 → me；这个项目用 pytest -q → project；提交前必须跑 ruff → team。
判错了可以在抽屉里点「改」重新落档。"""),
    dict(id="p003", space="ENG", title="长期记忆抽取原则：非必要不新增",
         parent="平台 › 记忆", updated="2026-12-17",
         body="""默认不记。只有同时满足「长期有效」「以后会用」「不是临时上下文」才落记忆。
一段对话太短、没有稳定偏好、只是执行过程，一律不抽。
每轮结束的抽取要能给出「为什么值」，说不出来就不记。
宁可漏记，不要堆垃圾——记忆会进提示词，脏一条污染所有对话。"""),
    dict(id="p004", space="ENG", title="日历待办：起止时间与校验规则",
         parent="产品 › 日历", updated="2026-12-24",
         body="""待办支持 `time` 与 `time_end`，显示成 09:30–11:00 的时段。
服务端校验：只有结束没有开始、结束不晚于开始、格式不对，都抛 `bad_time_end`。
只改开始时间导致结束时间被挤到前面时同样拦下，不留反向区间。
待办源同步时，源里给了非法结束时间，整条不同步并报错。
右侧列表默认两行，超出或带备注出现「展开」，展开后时间与「收起」占第一行。"""),
    dict(id="p005", space="ENG", title="会话里挂记忆 md 文件的实现",
         parent="平台 › 记忆", updated="2026-12-24",
         body="""`GET /factory/api/memory/files/candidates?cid=` 扫数据目录根、memory/、notes/、docs/
及一层子目录的 `*.md`，返回 path/name/size/huge/mounted，标记哪些已经挂上。
`POST /factory/api/chats/<cid>/memory-files` 兼容 `{paths:[...]}`、`{add}`、`{remove}`，
响应带 `notice`（已挂上 xx（1.2 KB）／已记下但读不到）与 `added`。
文件卡片要用 `items`（对象数组），不要用 `paths`（字符串数组）。"""),
    dict(id="p006", space="PROD", title="工单状态机与验收口径",
         parent="产品 › 工单", updated="2026-12-10",
         body="""工单状态：待处理 / 进行中 / 待复核 / 已合并 / 阻塞。
进入「已合并」必须有过一次人工复核或自动化复核通过；命令验收只算预检，不能替代复核。
阻塞要有原因和责任人，缺任一项不允许置为阻塞。
复核副本失败一律按阻塞处理，不允许静默通过。"""),
    dict(id="p007", space="PROD", title="自动化任务调度与错过补偿",
         parent="产品 › 自动化", updated="2026-12-08",
         body="""规则按 cron 调度；进程停机期间错过的时间点，重启后按「标记为今日错过」处理，不补跑。
同一项目不并行跑两轮（项目级串行），第二轮排队。
任务有运行态心跳文件，跨进程终止靠它判断是否真死。"""),
    dict(id="p008", space="ENG", title="运行包发布与 zip 打包规范",
         parent="工程 › 发布", updated="2026-12-24",
         body="""发布包必须用正斜杠作为 zip 条目名，反斜杠在手机解压、部分 7-Zip、macOS/Linux 上会失败。
打包排除 `.venv`、`__pycache__`、`*.log`。打完后用 `tar -tf` 检查条目数与反斜杠数量，再解包核对 VERSION。
版本串要同步：`autoloop/__init__.py`、README、README.en、skills/autoloop/SKILL.md、CHANGELOG、运行包 VERSION。"""),
    dict(id="p009", space="OPS", title="审计记录口径",
         parent="运维 › 审计", updated="2026-12-05",
         body="""`audit.sqlite3` 记录每次请求：ts / ip / actor / role / method / path / action。
IP 用于认人（me 档记忆同源），不写入任何对外输出。
增删改操作必须落审计，查询类只记路径不记正文。"""),
    dict(id="p010", space="ENG", title="知识检索方案：结构化优先 + 结论级索引",
         parent="架构 › 检索", updated="2026-12-24",
         body="""三类问题分流：状态类直接查结构化表，上下文类看会话历史，知识类才走检索。
结构化数据不进全文索引，FTS 只覆盖会话正文与文档，先过滤后排序。
索引单元是「回合里的结论」，不是原始转录。
来源分三级：人拍板 / 运行证据 / agent 推断，排序权重递减。
外部源（Confluence / WPS / CNB）联邦直查，不建全量镜像。"""),
]


def make_wiki():
    d = os.path.join(FX, "wiki")
    os.makedirs(d, exist_ok=True)
    pages = []
    for p in WIKI:
        fn = "%s.md" % p["id"]
        with open(os.path.join(d, fn), "w", encoding="utf-8") as f:
            f.write(p["body"])
        pages.append({k: p[k] for k in ("id", "space", "title", "parent", "updated")}
                     | {"breadcrumb": p["parent"], "file": fn})
    with open(os.path.join(d, "pages.json"), "w", encoding="utf-8") as f:
        json.dump(pages, f, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- gitee
ISSUES = [
    (12, "日历翻月后右侧清单停在上个月", "选中日不跟随月份，翻到 2025-03 右侧还显示 12-24，看着像空了一块。", "closed"),
    (15, "分享链接无法撤回", "发出去的链接永久有效，需要能作废并重新生成。", "closed"),
    (18, "记忆抽屉挂 md 点击无反应", "内嵌浏览器吞掉 window.prompt，改成抽屉内下拉选文件。", "closed"),
    (21, "文件卡片全部显示「读不到」", "前端把 paths（字符串数组）当对象用，f.path 为 undefined。改用 items。", "closed"),
    (24, "待办只有开始时间", "需要支持结束时间与时段显示，时间输入应给控件而不是手输。", "closed"),
    (27, "待办内容长了只显示一行", "右侧列表加两行截断与展开按钮，展开后正文占满整行。", "closed"),
    (31, "发布包解不开", "0.22.99 的 zip 条目用了反斜杠，手机解压失败。改为正斜杠并加解包自检。", "closed"),
    (34, "日历整页空白", "新增文案键叫 more，覆盖了 T.more(n) 函数，画格子时抛异常。改名 moreLabel。", "closed"),
    (38, "检索没有引用回链", "答案里的结论无法点回原文，可信度不足。", "open"),
    (41, "外部源调用串行导致慢", "三个源串行，p95 超过 3s。改为并发 + 单源超时 800ms。", "open"),
    (44, "同一查询重复请求外部源", "缺缓存，5 分钟内重复问会重复打 Confluence。", "open"),
    (47, "代码检索走本地 grep 太慢", "mock 阶段能用，接 CNB 后应改用服务端 code search。", "open"),
]

GITEE_DOCS = {
    "docs/retrieval.md": """# 检索设计

- 分流：状态类 → 结构化表；上下文类 → 会话历史；知识类 → 检索。
- 本地索引用 SQLite FTS5，中文按单字切分 + 短语查询近似子串匹配。
- 外部源联邦直查，用户 token 代理，不建全量镜像。
- 融合用 RRF，来源权重：人拍板 1.0 / 运行证据 0.9 / agent 推断 0.65。
- 够用就停：本地命中两条以上且首条分数过阈，不再扇出外部。
""",
    "docs/release.md": """# 发布检查单

1. 版本串同步六处。
2. 测试全绿，记录通过数。
3. zip 用正斜杠条目名，排除 .venv 与 __pycache__。
4. tar -tf 检查条目数与反斜杠数量，解包核对 VERSION。
""",
}

GITEE_CODE = {
    "code/share.py": '''def sign(pid, name, epoch, salt):
    """分享链接签名：HMAC(pid/name#epoch)，epoch 变化即老链接失效。"""
    raw = "%s/%s#%d" % (pid, name, epoch)
    return hmac.new(salt, raw.encode(), hashlib.sha256).hexdigest()[:16]


def revoke(pid, name):
    epoch = load_epoch(pid, name) + 1
    save_epoch(pid, name, epoch)
    return epoch
''',
    "code/todos.py": '''def _clean_time_end(value, start):
    """结束时间：空返回空；只有结束没开始、格式错、结束不晚于开始都报错。"""
    if not value:
        return ""
    if not start:
        raise TodoError("bad_time_end", "填结束时间之前先填开始时间")
    if value <= start:
        raise TodoError("bad_time_end", "结束时间要晚于开始时间")
    return value
''',
    "code/memory_scope.py": '''SCOPES = ("me", "project", "team")


def scope_of(kind, pid=""):
    """me 按 IP 认人；project 用项目 id；team 不带 owner。"""
    if kind == "personal":
        return "me"
    if kind == "team":
        return "team"
    return "project" if pid else "me"
''',
}


def make_gitee():
    d = os.path.join(FX, "gitee")
    os.makedirs(os.path.join(d, "docs"), exist_ok=True)
    os.makedirs(os.path.join(d, "code"), exist_ok=True)
    issues = [
        {"number": n, "repo": "autoloop", "title": t, "body": b, "state": s,
         "created_at": "2026-12-%02d 10:00:00" % (n % 28 + 1),
         "updated_at": "2026-12-%02d 18:00:00" % (n % 28 + 1)}
        for n, t, b, s in ISSUES
    ]
    with open(os.path.join(d, "issues.json"), "w", encoding="utf-8") as f:
        json.dump(issues, f, ensure_ascii=False, indent=1)
    for path, text in GITEE_DOCS.items():
        with open(os.path.join(d, path), "w", encoding="utf-8") as f:
            f.write(text)
    for path, text in GITEE_CODE.items():
        with open(os.path.join(d, path), "w", encoding="utf-8") as f:
            f.write(text)
    with open(os.path.join(d, "README.md"), "w", encoding="utf-8") as f:
        f.write("# autoloop\n\n软工厂：项目 / 工单 / 会话 / 目标 / 自动化 / 日历。\n")


# ---------------------------------------------------------------- gold set
GOLD = [
    # wiki
    ("分享链接是怎么作废的", ["wiki:p001"]),
    ("epoch 是什么意思", ["wiki:p001"]),
    ("记忆的 me project team 三档怎么分", ["wiki:p002"]),
    ("记忆抽取的原则是什么", ["wiki:p003"]),
    ("什么时候不该记记忆", ["wiki:p003"]),
    ("待办的开始结束时间怎么校验", ["wiki:p004"]),
    ("挂记忆 md 有哪些接口", ["wiki:p005"]),
    ("工单什么条件下算已合并", ["wiki:p006"]),
    ("停机期间错过的自动化会补跑吗", ["wiki:p007"]),
    ("zip 打包为什么要用正斜杠", ["wiki:p008"]),
    ("审计里记录哪些字段", ["wiki:p009"]),
    ("检索方案为什么结构化优先", ["wiki:p010"]),
    # excel
    ("知识检索谁负责", ["excel:2026Q4排期!2"]),
    ("日历月份快跳的负责人是谁", ["excel:2026Q4排期!3"]),
    ("事件触发审批排在哪个月", ["excel:2026Q4排期!16"]),
    ("哪些模块风险是高", ["excel:2026Q4排期!8", "excel:2026Q4排期!16"]),
    ("陈默投入多少", ["excel:资源!4"]),
    ("团队技能库什么时候开始", ["excel:2026Q4排期!17"]),
    ("向量召回试点状态", ["excel:2026Q4排期!12"]),
    ("导出 PDF 报告完成了吗", ["excel:2026Q4排期!19"]),
    # gitee
    ("日历翻月右侧清单不跟着动是哪条 issue", ["gitee:issue#12"]),
    ("文件卡片显示读不到是什么原因", ["gitee:issue#21"]),
    ("日历整页空白那次是什么 bug", ["gitee:issue#34"]),
    ("发布包解不开怎么修的", ["gitee:issue#31"]),
    ("哪些 issue 还没关闭", ["gitee:issue#38", "gitee:issue#41", "gitee:issue#44", "gitee:issue#47"]),
    ("检索的发布检查单", ["gitee:doc:docs/release.md"]),
    ("分享链接签名函数在哪", ["gitee:code:code/share.py#L1", "gitee:code:code/share.py#L2"]),
    # local
    ("我叫什么名字", []),
    ("今天的待办", []),
    ("自动化规则有哪些", []),
]


def make_gold():
    d = FX
    os.makedirs(d, exist_ok=True)
    items = []
    for i, (q, expect) in enumerate(GOLD, start=1):
        items.append({"id": "g%02d" % i, "q": q, "expect": expect})
    with open(os.path.join(d, "goldset.json"), "w", encoding="utf-8") as f:
        json.dump({"note": "expect 为空表示该题由本地库/记忆兜底，不参与外部召回评测",
                   "items": items}, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    make_excel()
    make_wiki()
    make_gitee()
    make_gold()
    print("fixtures ->", FX)
    print("excel 1 / wiki %d / issues %d / gold %d" % (len(WIKI), len(ISSUES), len(GOLD)))
