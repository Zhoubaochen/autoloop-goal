"""英文界面：把工厂在盘上生成的「状态话」换成英文。

工厂的 blocked / error / hint / 阶段备注 / 预检行都是服务端拼好的中文句子，落在
ticket.json 与 attempt.json 里，模板替换管不到它们（那是数据，不是模板文案）。
这里只翻译**系统生成的**那批句子：用户在工单里自己写的标题、说明、需求点、
复核意见一律不碰——翻错了等于改用户数据。

匹配顺序：整句表 → 带参数的句式 → 只把阶段名换掉；还不认识的原样返回。
"""

from __future__ import annotations

import re

# 只翻带中文的句子；纯英文/数字原样返回
CJK = re.compile(r"[\u4e00-\u9fff]")

STAGE_EN = {
    "analysis": "Analysis",
    "design": "Design",
    "dev": "Build",
    "test": "Test",
    "docs": "Docs",
    "merge": "Merge",
}

# 整句：系统固定文案
EXACT = {
    # attempt / ticket 状态话
    "服务重启时这轮还在跑，结果已丢失":
        "The service restarted while this run was in flight; the result is lost",
    "服务重启时这轮还在跑；点「再跑一轮」重来":
        "The service restarted mid-run; run it again to retry",
    "被人工强制终止，这一轮作废": "Stopped by a person; this run is void",
    "被人工强制终止，这轮结果作废": "Stopped by a person; this run's result is void",
    "要接着做就点「再跑一轮」；这轮已产出的东西不算数":
        "Run it again to continue; this run's output does not count",
    "人工强制终止": "Stopped by a person",
    "开工": "started",
    "打回重做": "sent back for rework",
    "人工暂停自动推进": "auto-advance paused by a person",
    "排队轮到，自动开工": "queue turn reached; started automatically",
    "重启后继续排队": "back in the queue after restart",
    "重启后队列没放出来": "queue was not released after restart",
    "重启巡检：标记中断": "restart sweep: marked as interrupted",
    "复原排队位置": "queue position restored",
    "补了需求点": "requirement note added",
    "补了需求点，按新口径重跑": "requirement note added; rerunning with the new scope",
    "已撤出排队": "withdrawn from the queue",
    # 错误 / 提示
    "仓库路径不能为空": "Repository path is required",
    "仓库不可读": "Repository is unreadable",
    "仓库有未提交改动": "Repository has uncommitted changes",
    "仓库有未提交改动，工厂不会覆盖你的工作区":
        "The repository has uncommitted changes; the factory will not overwrite your worktree",
    "仓库目录不在了：": "Repository directory is gone: ",
    "先 git init 并提交一次": "run git init there and make at least one commit, then come back",
    "先在那个目录 git init 并至少提交一次，再回来登记":
        "Run git init in that directory and make at least one commit, then register it again",
    "先在本机手动跑一次这个 Agent，确认它能读到仓库；再检查项目的执行 Agent 配置":
        "Run this agent once by hand to confirm it can read the repository, then check the project's agent setting",
    "先确认执行 Agent 能读到仓库；或在工单说明里把要分析的点写具体":
        "First make sure the agent can read the repository, or write the analysis points more concretely in the brief",
    "先在仓库里 git commit 或 git stash，再点「再跑一轮」":
        "Commit or stash in the repository, then run it again",
    "先在仓库里 git commit 或 git stash，再重跑测试段":
        "Commit or stash in the repository, then rerun the test stage",
    "在仓库里 git commit 或 git stash 后再合并":
        "Commit or stash in the repository before merging",
    "在工单说明里写清要改哪个文件、改成什么样；或把执行 Agent 换成另一个再试":
        "Spell out which file to change and what it should look like in the brief, or try another agent",
    "先看这一轮的门禁输出改代码，再跑一轮":
        "Fix the code against this run's gate output, then run again",
    "先跑一轮再复核": "Run a round first, then review",
    "先让这一阶段跑一轮，产物出来才会出现复核按钮":
        "Run this stage once; the review buttons appear after the artifact exists",
    "先在「开发」段跑一轮，产出提交再测": "Run the Build stage first; the test stage needs a commit",
    "要先在「开发」段跑一轮": "Run the Build stage first",
    "把这条 error 原文贴给维护者；先在仓库里手动跑一遍 git 命令，确认工作区可用":
        "Paste this error to the maintainer; first run the git command by hand in the repository to confirm the worktree works",
    "把要改的点写进退回理由，下一轮 Agent 会照着改":
        "Write the required changes into the reject reason; the next run will follow it",
    "把要调整的点写进理由，下一轮会照着改":
        "Write the adjustments into the reason; the next run will follow it",
    "退回必须写清哪里不行": "A reject has to say what is wrong",
    "打回必须写清为什么要重来": "A rewind has to say why it should be redone",
    "点「通过继续」或「退回重做」": "click Approve to continue or Reject to redo",
    "在详情页上点「通过继续」或「退回重做」，复核完工厂才会往下跑":
        "Approve or reject on the ticket page; the factory continues only after that",
    "点「打回需求分析」或「打回方案设计」": "use Send back to Analysis or Send back to Design",
    "先让这一阶段跑一轮": "run this stage once first",
    "刷新列表后再试": "Refresh the list and try again",
    "刷新列表后再选": "Refresh the list and pick again",
    "刷新列表后重试": "Refresh the list and retry",
    "看工单详情里的门禁输出": "see the gate output in the ticket",
    "把这一轮的门禁输出贴给维护者": "paste this run's gate output to the maintainer",
    "等本轮出结果，页面每 2 秒会自动刷新状态":
        "Wait for this run to finish; the page refreshes every 2 seconds",
    "它可能是上次服务被杀留下的，点「再跑一轮」会重新开工":
        "It may be left over from a killed process; Run again will start it fresh",
    "本轮结束后状态会变，再点打回": "The status changes when this run ends; rewind after that",
    "先在这些工单上点「强制终止」": "stop these tickets first",
    "先在页面上点「强制终止」，等它停下来再删":
        "Press Force stop on the page, wait for it to stop, then delete",
    "先在这些工单上点「强制终止」：": "Force-stop these tickets first: ",
    "先在页面上「强制终止」，或等这一轮结束再合并":
        "Force stop on the page, or merge after this run ends",
    "在详情页上点「强制终止」，等它停下来再删":
        "Press Force stop on the ticket page, wait until it stops, then delete",
    "在列表里勾一条": "Pick one in the list",
    "这一轮还在跑，不能合并": "This run is still going; it cannot be merged yet",
    "合并前的七条预检": "seven merge prechecks",
    "有工单正在跑，不能换仓库": "A ticket is running; the repository cannot be changed",
    "有工单正在跑，不能换基线分支": "A ticket is running; the base branch cannot be changed",
    "有工单正在跑，不能切工作副本": "A ticket is running; the work-copy switch cannot be changed",
    "还有工单在跑，不能删项目": "Tickets are still running; the project cannot be deleted",
    "这单还在跑，不能删": "This ticket is still running; it cannot be deleted",
    "这条工单正在跑，不能改内容": "This ticket is running; its content cannot be changed",
    "这条工单正在跑，不能重复启动": "This ticket is running; it cannot be started twice",
    "这条工单正在跑，等本轮结束再补需求":
        "This ticket is running; add requirements after this round ends",
    "这条工单正在跑，等这一轮出结果再打回":
        "This ticket is running; rewind after this run ends",
    "这条工单正在跑，先等本轮结束再改":
        "This ticket is running; edit it after this round ends",
    "跑动中改说明会让 Agent 的目标和门禁口径对不上":
        "Editing the brief mid-run makes the agent's goal and the gates disagree",
    "跑动中改口径会让 Agent 的目标和验收条件对不上":
        "Editing scope mid-run makes the agent's goal and the acceptance checks disagree",
    "这条工单现在没在跑，不需要终止": "This ticket is not running; nothing to stop",
    "这条工单没有在本服务进程里跑": "This ticket is not running in this service process",
    "这条工单已经合并过了": "This ticket is already merged",
    "这条工单已经合并了": "This ticket is already merged",
    "已合并的工单不能再跑": "A merged ticket cannot be run again",
    "已合并的工单不能打回": "A merged ticket cannot be rewound",
    "已合并的工单不能再复核": "A merged ticket cannot be reviewed again",
    "已合并的工单只留档，不能再改": "Merged tickets are records only; they cannot be edited",
    "已合并的工单只留档，不再同步": "Merged tickets are records only; they are no longer synced",
    "已合并的工单只留档，不能再补需求": "Merged tickets are records only; requirements can no longer be added",
    "要改就新建一条工单": "Create a new ticket instead",
    "要再改就新建一条工单": "Create a new ticket to change it",
    "要加需求就新建一条工单": "Create a new ticket to add requirements",
    "要调整就新建一条工单，历史记录才能对得上":
        "Create a new ticket so the history stays consistent",
    "合并后的工单不用再暂停": "A merged ticket needs no pause",
    "作者不能给自己批准": "The author cannot approve their own work",
    "让另一位成员在这一轮上点批准；或把项目的「要求他人复核」关掉":
        "Have another member approve this run, or turn off the project's second-reviewer rule",
    "让另一位成员在这一轮上点批准": "Have another member approve this run",
    "让另一位成员批准": "Have another member approve it",
    "让复核人在最新一轮上重新批准": "Have the reviewer approve the latest run again",
    "让作者或 owner 合并；需要你也能合就把角色提到 owner":
        "Let the author or an owner merge; raise your role to owner if you need to merge too",
    "本项目不要求复核": "This project does not require human review",
    "缺他人批准": "Missing another person's approval",
    "审批过期 · 批准绑在": "Approval expired · approval was bound to ",
    "具体问题或证据": "Concrete problem or evidence",
    "门禁没有落下证据（脚本未产出 evidence.json）":
        "The gate left no evidence (the script produced no evidence.json)",
    "证据为空": "Evidence is empty",
    "还没有跑过任何一轮": "No attempt has run yet",
    "还没有可测的提交": "No commit to test yet",
    "还没有复核结论": "No agent review verdict yet",
    "本轮门禁没过，没有可合并的提交": "This run's gate did not pass; there is no commit to merge",
    "可合并的提交已被更新的一轮覆盖": "The mergeable commit was superseded by a newer run",
    "这一轮没有记录基线": "This run recorded no base",
    "本项目不做 Agent 复核": "This project skips agent review",
    "干净": "Clean",
    "通过": "passed",
    "未通过": "failed",
    "没有在跑的轮次": "No run in progress",
    "与更早的未合并工单没有同文件": "No file overlap with earlier unmerged tickets",
    "缺少可用的提交": "No usable commit",
    "没有这个 Agent：": "No such agent: ",
    "可用的是：": "Available: ",
    "工单「": "Ticket ",
    "项目「": "Project ",
    "项目 id": "Project id",
    "工单 id": "Ticket id",
    "成员 id": "Member id",
    "排队轮到但没开起来：": "Queue turn reached but it could not start: ",
    "这一步没跑起来：": "This step could not start: ",
    "合并完成，但基线没推回主仓库：": "Merged, but the base was not pushed back to the main repository: ",
    "推回主仓库失败": "pushing back to the main repository failed",
    "仓库有未提交改动，合并会带上你的改动": "The repository has uncommitted changes; merging would carry them in",
    "这条工单不是 issue 来源": "This ticket is not issue-sourced",
    "人工工单没有可同步的内容": "A manual ticket has nothing to sync",
    "工单标题或说明被本地改过，没有覆盖": "The title or brief was edited locally; it was not overwritten",
    "工单文件没删掉": "The ticket file could not be deleted",
    "项目目录没删掉": "The project directory could not be deleted",
    "可能是文件被占用，重试一次": "The file may be in use; try once more",
    "没有选要导入的 issue": "No issue was selected to import",
    "在列表里选要导入的 issue": "pick issues to import in the list",
    "填 # 后面的编号，例如 IL32YO": "fill in the number after #, for example IL32YO",
    "填 # 后面的编号": "fill in the number after #",
    "填一个绝对路径，例如 C:\\work\\my-repo 或 /srv/my-repo":
        "Use an absolute path, e.g. C:\\work\\my-repo or /srv/my-repo",
    "填一个绝对路径": "Use an absolute path",
    "一行一条，由门禁脚本判定": "One per line, judged by the gate script",
    "一行一条": "One per line",
    "一句话写清这次要改什么": "Say in one sentence what this change is",
    "一句话写清还缺什么，比如「还要支持批量导入」":
        "Say in one sentence what is missing, e.g. \"bulk import is needed too\"",
    "用字母数字，允许 _ . -，长度 1–64": "Letters and digits, plus _ . -, 1–64 characters",
    "同一个人只留一行": "One row per person",
    "至少要留一个成员": "Keep at least one member",
    "留一个 owner，否则没人能合并": "Keep an owner, otherwise nobody can merge",
    "复核动作只能是 approve 或 reject": "The gate action can only be approve or reject",
    "复核结论只能是 approve 或 request_changes":
        "The review verdict can only be approve or request_changes",
    "换一个结论，或先看这一轮的 diff": "Pick another verdict, or look at this run's diff first",
    "换一个 id，或直接编辑已有项目": "Use another id, or edit the existing project",
    "换一个 id，或直接编辑已有工单": "Use another id, or edit the existing ticket",
    "这条工单正在跑，不能改内容、不能重复启动": "This ticket is running; it cannot be edited or restarted",
    "在这个仓库配一个 gitee remote（带令牌的 https 地址），或在项目里填 issueRepo":
        "Add a gitee remote with a tokenized https URL to the repository, or fill issueRepo on the project",
    "issue 工单必须带编号": "An issue ticket needs a number",
    "这条工单还没有可复核的提交": "This ticket has no commit to review yet",
    "还没有评审": "No review yet",
    "当前阶段": "current stage",
    "当前轮": "this run",
    "需求分析": "Analysis",
    "方案设计": "Design",
    "开发": "Build",
    "测试": "Test",
    "文档保鲜": "Docs",
    "门禁": "Gate",
    "复核": "Review",
    "合并": "Merge",
    "基线": "Base",
    "权限": "Permission",
    "文件重叠": "File overlap",
    "本地": "Local",
    "纳入基线": "In base branch",
    "等待中": "waiting",
    "未开工": "Not started",
    # 首页对话框的快捷提示词（点一下就是发出去的话）：目标 / 自动化 / 工厂 各两条
    "目标 · 跑到哪了": "Goal · Where is it?",
    "现在目标都有哪些，各自跑到哪了": "What goals do I have, and where is each one?",
    "目标 · 开工一个": "Goal · Start one",
    "把「AutoLoop 官网 UV 做到 200」这个目标开工":
        "Start the goal \"Get AutoLoop site to 200 UV\"",
    "自动化 · 建一条": "Automation · New rule",
    "新建一条自动化规则：每天早上九点检查昨天的构建失败并汇总":
        "Create an automation rule: every day at 9am check yesterday's failed builds and summarise them",
    "自动化 · 看规则清单": "Automation · List rules",
    "看看现在的自动化规则，标出哪些是开着的":
        "List the current automation rules and mark which ones are enabled",    "工厂 · 建工单并开工": "Factory · New ticket and start",
    "工厂 · 看卡在哪": "Factory · What is stuck",
    "建工单并开工": "New ticket + run",
    "给导出功能建个工单，要求能选时间范围":
        "Create a ticket for the export feature; it must let me pick a date range",
    "看看现在卡在哪": "Where is it stuck?",
    "现在有哪些在跑、哪些卡住了": "What is running and what is blocked right now",
    "重跑卡住的单": "Rerun the stuck one",
    "把卡住的那单再跑一轮": "Run the stuck ticket one more round",
    "停掉正在跑的": "Stop the running one",
    "停掉正在跑的那单": "Stop the ticket that is running",
    "通过需求分析": "Approve analysis",
    "通过这单的需求分析，进方案设计": "Approve this ticket's analysis and move on to design",
    "打回需求分析": "Send back to analysis",
    "把这单打回需求分析，理由：边界没写清":
        "Send this ticket back to analysis; reason: the boundaries are unclear",
    "同步 issue": "Sync issues",
    "同步一下 gitee 上的 issue": "Sync the issues on gitee",
}

# 带参数的句式：(正则, 英文模板)。group 按顺序填。
PATTERN = [
    (re.compile(r"^服务重启，第 (\d+) 轮「(.+?)」被中断，这轮结果已丢失$"),
     r"The service restarted during run \1 (\2); this run's result is lost"),
    (re.compile(r"^第 (\d+) 轮「(.+?)」被人工强制终止，这轮结果作废$"),
     r"Run \1 (\2) was stopped by a person; this run's result is void"),
    (re.compile(r"^第 (\d+) 轮「(.+?)」(.+)$"), r"Run \1 (\2) \3"),
    (re.compile(r"^排队轮到但没开起来：(.+)$"), r"Queue turn reached but it could not start: \1"),
    (re.compile(r"^在仓库里 git commit 或 git stash 后再合并$"),
     r"Commit or stash in the repository before merging"),
    (re.compile(r"^(.+?)通过，自动进入(.+)$"), r"\1 approved; moving on to \2"),
    (re.compile(r"^(.+?)复核通过，进入(.+)$"), r"\1 review passed; moving on to \2"),
    (re.compile(r"^(.+?)被退回，按复核意见重做$"), r"\1 rejected; redoing it per the review notes"),
    (re.compile(r"^被人工从(.+?)打回，重做(.+?)：([\s\S]*)$"),
     r"Sent back from \1 to \2 by a person: \3"),
    (re.compile(r"^(.+?)没通过：(.+)$"), r"\1 failed: \2"),
    (re.compile(r"^(\d+) 条检查(全部通过|通过).*$"), r"\1 checks passed"),
    (re.compile(r"^第 (\d+) 次 · (.+)$"), r"run \1 · \2"),
    (re.compile(r"^approve（第 (\d+) 轮）$"), r"approve (run \1)"),
    (re.compile(r"^(.+?) 可合并$"), r"\1 may merge"),
    (re.compile(r"^(.+?) 既不是作者也不是 owner$"), r"\1 is neither the author nor an owner"),
    (re.compile(r"^(.+?) 打回$"), r"sent back by \1"),
    (re.compile(r"^(.+?) 自己批准不算$"), r"\1 approving their own work does not count"),
    (re.compile(r"^(.+?) 批准 · (.+)$"), r"approved by \1 · \2"),
    (re.compile(r"^与更早的 (.+?) 都改了 (.+)$"), r"Both earlier ticket \1 and this one touch \2"),
    (re.compile(r"^有未提交改动 (.+)$"), r"Uncommitted changes: \1"),
    (re.compile(r"^(.+?) 未前进$"), r"\1 did not move"),
    (re.compile(r"^(.+?) 前进到 (.+?)，本轮 (.+?) 是它的祖先，合并会带上新基线$"),
     r"\1 advanced to \2; this run's \3 is an ancestor, so merging brings the new base along"),
    (re.compile(r"^(.+?) 已前进 (.+?)，本轮基于 (.+)$"),
     r"\1 advanced to \2; this run is based on \3"),
    (re.compile(r"^Agent 没产出(.+?)文档$"), r"The agent produced no \1 document"),
    (re.compile(r"^Agent 执行失败：([\s\S]*)$"), r"The agent failed: \1"),
    (re.compile(r"^项目里的仓库路径被删/被移走了，在项目设置里改成存在的仓库再跑$"),
     r"The repository path in the project is gone; point it at an existing repository and run again"),
    (re.compile(r"^等这些工单结束再改：(.+)$"), r"Wait for these tickets to finish, then edit: \1"),
    (re.compile(r"^先在这些工单上点「强制终止」：(.+)$"),
     r"Force-stop these tickets first: \1"),
    (re.compile(r"^仓库目录不在了：(.+)$"), r"The repository directory is gone: \1"),
    (re.compile(r"^「(.+?)」不是 git 仓库$"), r"\1 is not a git repository"),
    (re.compile(r"^「(.+?)」不是 issue 编号$"), r"\1 is not an issue number"),
    (re.compile(r"^「(.+?)」的产物还在等人工复核$"), r"The \1 artifact is still awaiting human review"),
    (re.compile(r"^当前没有等人工复核的产物$"), r"Nothing is awaiting human review right now"),
    (re.compile(r"^这条工单正在跑，不能改内容$"), r"This ticket is running; its content cannot be changed"),
]

_STAGE_NAME_EN = {"需求分析": "Analysis", "方案设计": "Design", "开发": "Build",
                  "测试": "Test", "合并": "Merge"}


def to_en(text) -> str:
    """认识就翻，不认识原样返回（用户写的内容不能被改）。"""
    if not isinstance(text, str) or not text:
        return text
    if not CJK.search(text):
        return text
    if text in EXACT:
        return EXACT[text]
    for pattern, repl in PATTERN:
        m = pattern.match(text)
        if m:
            return _clean_stage(m.expand(repl))
    return _clean_stage(text)


_STAGE_NAME_EN = {"需求分析": "Analysis", "方案设计": "Design", "开发": "Build",
                  "测试": "Test", "合并": "Merge"}


def _clean_stage(text: str) -> str:
    """把句子里残留的中文阶段名换成英文（只在整句已经英文的情况下动）。"""
    out = text
    for zh, en in _STAGE_NAME_EN.items():
        out = out.replace("「" + zh + "」", "「" + en + "」")
        out = out.replace(zh + "段", en + " stage")
    return out


def ticket_payload(ticket: dict) -> dict:
    """只翻系统生成的字段；标题、说明、需求点、复核意见都是人写的，不动。"""
    if not isinstance(ticket, dict):
        return ticket
    if ticket.get("blocked"):
        ticket["blocked"] = to_en(ticket["blocked"])
    gate = ticket.get("gate")
    if isinstance(gate, dict) and gate.get("note"):
        gate["note"] = to_en(gate["note"])
    stages = ticket.get("stages")
    if isinstance(stages, list):
        for row in stages:
            if isinstance(row, dict) and row.get("note"):
                row["note"] = to_en(row["note"])
    return ticket


def attempt_payload(attempt: dict) -> dict:
    if not isinstance(attempt, dict):
        return attempt
    for key in ("error", "error_hint", "note"):
        if attempt.get(key):
            attempt[key] = to_en(attempt[key])
    review = attempt.get("review")
    if isinstance(review, dict) and review.get("status"):
        review["status"] = to_en(review["status"])
    return attempt


def users_payload(users):
    """默认的本地成员名是系统给的（本地），英文界面显示成 Local；真人名不动。"""
    if not isinstance(users, list):
        return users
    for row in users:
        if isinstance(row, dict) and str(row.get("name") or "") == "本地":
            row["name"] = "Local"
    return users


def precheck_rows(rows) -> list:
    if not isinstance(rows, list):
        return rows
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("label", "value"):
            if row.get(key):
                row[key] = to_en(row[key])
    return rows


# 只翻这些字段：系统生成的话都落在它们身上；title / brief / addendum / text /
# comments 是人或 Agent 写的，一律不碰。
SAFE_KEYS = {"blocked", "stage_label", "note", "error", "error_hint", "hint",
             "message", "verdict", "label", "value", "reason", "summary"}


def deep(payload):
    """递归只翻白名单字段，其余原样。"""
    if isinstance(payload, dict):
        for key, val in list(payload.items()):
            if isinstance(val, str):
                if key in SAFE_KEYS:
                    payload[key] = to_en(val)
            else:
                deep(val)
    elif isinstance(payload, list):
        for item in payload:
            deep(item)
    return payload
