"""日志冒烟：失败必须能看出原因（不是一句"失败"）。

覆盖：
1. Agent 退出码非零：job.error 带退出码 + stderr 尾部；ERROR 日志带 job/rule 上下文
2. 可执行文件不存在：job.error 明确"找不到可执行文件"并提示 PATH/绝对路径
3. Agent 协议块 JSON 写坏：WARN 指出"协议块非法"，不静默
4. 日志级别 off 时完全静默；LOG_FILE 能落盘

跑法：python3 tests/smoke_log.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

home = Path(tempfile.mkdtemp(prefix="autoloop-log-"))
os.environ["AGENT_AUTOLOOP_HOME"] = str(home)
os.environ["AGENT_AUTOLOOP_LOG"] = "info"
os.environ.pop("AGENT_AUTOLOOP_LOG_FILE", None)
(home / "state").mkdir(parents=True, exist_ok=True)

from autoloop import log as L  # noqa: E402
from autoloop.config import Config  # noqa: E402
from autoloop.kernel import Kernel  # noqa: E402
from autoloop.store import Store  # noqa: E402
from autoloop.worker import Worker  # noqa: E402

_case_no = 0


def run_case(agents: dict, rule: dict, rule_name: str = "diag"):
    """跑一次 manual 触发 + 一轮 worker，返回 (job, stderr 文本)。"""
    global _case_no
    _case_no += 1
    (home / "rules.json").write_text(
        json.dumps({"rules": [rule]}, ensure_ascii=False), encoding="utf-8")
    config = Config(agents=agents, notify=[], env={})
    store = Store(home / f"case-{_case_no}.db")
    kernel = Kernel(config, store)
    kernel.reload_rules()
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        kernel.trigger_manual(rule_name)
        Worker(kernel, config, notifier=None).run_once()
    job = [j for j in kernel.jobs.values() if j.rule == rule_name][-1]
    store.close()
    return job, buf.getvalue()


def check(cond: bool, msg: str):
    if not cond:
        raise AssertionError(msg)


# ---- 1. 退出码 + stderr 尾部 ----
agents = {"broken": {"use": "command",
                     "command": ["sh", "-c",
                                 "echo '错误: 配置文件缺失 /etc/icode.conf' >&2; exit 3"]}}
job, err = run_case(agents, {"name": "diag", "when": {"manual": True},
                             "agent": "broken", "prompt": "x"})
check(job.status == "failed", f"任务应为 failed，实际 {job.status}")
check("退出码 3" in job.error, f"job.error 缺退出码: {job.error!r}")
check("配置文件缺失" in job.error, f"job.error 没带 stderr 原因: {job.error!r}")
check("[ERROR] agent" in err and "退出码非零" in err, "缺少 agent 的 ERROR 日志")
check("stderr=" in err and "配置文件缺失" in err, "ERROR 日志没带 stderr 尾部")
check("[ERROR] worker 任务失败" in err and "job=job_" in err, "缺少 worker 失败日志上下文")
check("took=" in err, "缺少耗时字段")
print("1) 退出码 + stderr 原因:", job.error[:120])

# ---- 2. 可执行文件不存在 ----
job, err = run_case({"nope": {"use": "command", "command": ["/nope/icode-not-here"]}},
                    {"name": "diag", "when": {"manual": True},
                     "agent": "nope", "prompt": "x"})
check(job.status == "failed", "任务应为 failed")
check("找不到可执行文件" in job.error, f"job.error 没说明原因: {job.error!r}")
check("PATH" in job.error and "绝对路径" in job.error, "没提示 PATH / 绝对路径")
check("[ERROR] agent 可执行文件不存在" in err, "缺少可执行文件缺失的 ERROR 日志")
print("2) 命令缺失:", job.error[:110])

# ---- 3. 协议块写坏不静默 ----
job, err = run_case(
    {"badjson": {"use": "command",
                 "command": ["python3", "-c",
                             "print('结论：做完了');print('```agent-autoloop');"
                             "print('{\"ask\": [}');print('```')"]}},
    {"name": "diag", "when": {"manual": True}, "agent": "badjson", "prompt": "x"})
check(job.status == "done", f"任务应 done（文本回复成功），实际 {job.status}")
check("协议块 JSON 非法" in err, "协议块写坏却没有 WARN 日志")

# 花括号都没闭合：正则抓不到，也不能静默
job, err = run_case(
    {"badjson": {"use": "command",
                 "command": ["python3", "-c",
                             "print('结论');print('```agent-autoloop');"
                             "print('{bad json');print('```')"]}},
    {"name": "diag", "when": {"manual": True}, "agent": "badjson", "prompt": "x"})
check("没有可解析的 JSON" in err, "残缺协议块却没提示")
print("3) 协议块非法/残缺都被日志记录")

# ---- 4. 级别 off 静默 & 文件落盘 ----
L.set_level("off")
buf = io.StringIO()
with contextlib.redirect_stderr(buf):
    L.info("test", "这条不该出现")
check(buf.getvalue() == "", "off 级别仍有输出")
L.set_level("info")

logf = home / "loop.log"
env = {**os.environ, "AGENT_AUTOLOOP_LOG_FILE": str(logf),
       "AGENT_AUTOLOOP_LOG": "info"}
subprocess.run([sys.executable, "-c",
                "from autoloop import log; log.info('test', '写文件验证', k='v1')"],
               cwd=str(ROOT), env=env, check=True,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check(logf.exists() and "写文件验证" in logf.read_text(encoding="utf-8"),
      "LOG_FILE 没写进去")
check("k=v1" in logf.read_text(encoding="utf-8"), "文件日志缺 kv 上下文")
print("4) off 静默 + 文件日志 OK")

# ---- 5. 终端颜色码不影响协议块与错误信息 ----
job, err = run_case(
    {"ansi": {"use": "command",
              "command": ["python3", "-c",
                          "print('\\x1b[32m结论：完成\\x1b[0m');print('```agent-autoloop');"
                          "print('{\"notice\": [\"带颜色也能解析\"]}');print('```')"]}},
    {"name": "diag", "when": {"manual": True}, "agent": "ansi", "prompt": "x"})
check(job.status == "done", f"任务应 done，实际 {job.status}")
check("\x1b[" not in err, "日志里残留 ANSI 控制字符")
print("5) ANSI 颜色码已清洗，协议块照常解析")

# ---- 6. 请求/响应内容进日志（info 摘要 + debug 全文） ----
prompt_mark = "检查配置文件 PROMPT-MARK-123"
L.set_level("debug")
job, err = run_case(
    {"echoer": {"use": "command",
                "command": ["python3", "-c",
                            "import sys; print('收到: ' + sys.argv[-1])"]}},
    {"name": "diag", "when": {"manual": True}, "agent": "echoer",
     "prompt": prompt_mark})
check("agent 请求" in err and "chars=" in err, "缺请求摘要日志")
check("请求正文" in err and prompt_mark in err, "debug 没打出请求全文")
check("agent 响应" in err and "响应正文" in err, "缺响应日志")
check(prompt_mark in err, "日志没打出响应全文")
L.set_level("info")
# 默认 info 级别（不是 debug）也要能看到完整响应 + 落盘文件
job, err = run_case(
    {"echoer": {"use": "command",
                "command": ["python3", "-c",
                            "print('RESP-BODY-MARK-456')"]}},
    {"name": "diag2", "when": {"manual": True}, "agent": "echoer",
     "prompt": "随便"}, rule_name="diag2")
check("agent 响应" in err and "RESP-BODY-MARK-456" in err, "info 级别连响应摘要/预览都没有")
check("file=" in err and "state/responses" in err, "响应摘要里没给全文文件路径")
resp_file = Path(os.environ["AGENT_AUTOLOOP_HOME"]) / "state" / "responses" / f"{job.id}.txt"
check(resp_file.exists() and "RESP-BODY-MARK-456" in resp_file.read_text(encoding="utf-8"),
      f"完整响应没落盘: {resp_file}")
check(bool(job.output) and "RESP-BODY-MARK-456" in job.output,
      "完整响应没记到任务上（页面看不到）")
print("6) 请求/响应：日志摘要 + 全文落盘 + 记到任务")

# ---- 7. 输出契约自动注入 + 协议块容错 ----
from autoloop.protocol import parse_protocol_block, with_contract  # noqa: E402

check("输出约定" in with_contract("检查构建日志"), "契约没注入")
check("agent-autoloop" in with_contract("检查构建日志"), "契约里没有块标记说明")
check(with_contract(with_contract("检查构建日志")) == with_contract("检查构建日志"),
      "契约被重复追加")
custom = "请按 ```agent-autoloop 块返回"
check(custom in with_contract(custom) and "[输出约定 · 必须遵守]" not in with_contract(custom),
      "用户自己写过约定时不该重复注入约定正文")

job, err = run_case({"echoer": {"use": "command", "command": ["python3", "-c", "print('ok')"]}},
                    {"name": "diag", "when": {"manual": True}, "agent": "echoer",
                     "prompt": "检查构建日志"})
check("输出约定" in job.prompt, "任务提示词里没有契约")
check("agent-autoloop" in job.prompt, "契约里没有块格式示例")

check(parse_protocol_block('```agent-autoloop json\n{"notice": ["ok"]}\n```') ==
      {"notice": ["ok"]}, "带 json 后缀的块没解析")
check(parse_protocol_block('```AGENT-AUTOLOOP\n{}\n```') == {}, "大写标记没解析")
check(parse_protocol_block('```agent_autoloop\n{"later": [60]}\n```') ==
      {"later": [60]}, "下划线标记没解析")
print("7) 输出契约自动注入 + 协议块容错 OK")

# ---- 8. 健壮兜底：回执文件 > 代码块 > 修复轮 > strict ----
# 8a. 回执文件通道：Agent 把 JSON 写进 AGENT_AUTOLOOP_RECEIPT 指定的文件
filer = ("import json, os\n"
         "open(os.environ['AGENT_AUTOLOOP_RECEIPT'], 'w', encoding='utf-8').write("
         "json.dumps({'ask': [{'title': '文件卡片', 'options': ['好']}]}, ensure_ascii=False))\n"
         "print('正文：需要你拍板')\n")
job, err = run_case({"filer": {"use": "command", "command": ["python3", "-c", filer]}},
                    {"name": "diag", "when": {"manual": True}, "agent": "filer",
                     "prompt": "检查"})
check(job.status == "waiting", f"回执文件里的 ask 应生成卡片（status={job.status}）")
check("protocol=file" in err, "日志没标出回执来源 file")
print("8a) 回执文件通道 OK（文件优先，不必等模型写代码块）")

# 8b. 修复轮：首轮纯文本没块，再跑一次只做格式转换
repairer = ("import sys\n"
            "p = sys.argv[-1]\n"
            "if '只做格式转换' in p:\n"
            "    print('```agent-autoloop')\n"
            "    print('{\"notice\": [\"修复轮通知\"]}')\n"
            "    print('```')\n"
            "else:\n"
            "    print('结论：一切正常，但格式忘了')\n")
job, err = run_case({"repairer": {"use": "command", "command": ["python3", "-c", repairer]}},
                    {"name": "diag", "when": {"manual": True}, "agent": "repairer",
                     "prompt": "检查"})
check(job.status == "done", f"修复轮后应正常完成（status={job.status}）")
check("格式修复轮成功" in err, "缺修复轮成功的日志")
check("protocol=repair" in err, "日志没标出回执来源 repair")
check("一切正常" in err, "修复轮丢了原回复正文")
print("8b) 格式修复轮 OK（缺块自动补一次，正文保留）")

# 8c. strict：连修复都拿不到结构化结果 -> 直接判失败，不静默当成功
strict_agent = ("import sys\n"
                "print('结论：正常，但就是不给块')\n")
os.environ["AGENT_AUTOLOOP_PROTOCOL"] = "strict"
job, err = run_case({"stubborn": {"use": "command", "command": ["python3", "-c", strict_agent]}},
                    {"name": "diag", "when": {"manual": True}, "agent": "stubborn",
                     "prompt": "检查"})
check(job.status == "failed", f"strict 模式应判失败（status={job.status}）")
check("strict" in (job.error or ""), f"job.error 没说明 strict: {job.error!r}")
check("protocol=none" in err, "日志没标出回执来源 none")
print("8c) strict 模式 OK（缺结构化即失败并写明原因）")

# 8d. off：不修复，纯文本直接完成（旧行为）
os.environ["AGENT_AUTOLOOP_PROTOCOL"] = "off"
job, err = run_case({"stubborn": {"use": "command", "command": ["python3", "-c", strict_agent]}},
                    {"name": "diag", "when": {"manual": True}, "agent": "stubborn",
                     "prompt": "检查"})
check(job.status == "done", f"off 模式应降级完成（status={job.status}）")
check("格式修复轮" not in err, "off 模式不该跑修复轮")
del os.environ["AGENT_AUTOLOOP_PROTOCOL"]
print("8d) off 模式 OK（不修复、降级完成）")

# ---- 9. hub 启动后才新增 cron 规则，定时源必须也能触发 ----
from autoloop.hub import Hub  # noqa: E402
from autoloop.sources import cron as cron_mod  # noqa: E402

agents9 = {"echoer": {"use": "command", "command": ["python3", "-c", "print('hi')"]}}
(home / "rules.json").write_text(
    json.dumps({"rules": [{"name": "only-manual", "when": {"manual": True},
                           "agent": "echoer", "prompt": "x"}]}, ensure_ascii=False),
    encoding="utf-8")
config9 = Config(agents=agents9, notify=[], env={})
hub = Hub(config9, home)
hub._start_sources()
check(any(isinstance(s, cron_mod.CronSource) for s in hub.sources),
      "启动时没有 cron 规则，定时源就没起（之后热加载的规则永远不会触发）")
(home / "rules.json").write_text(
    json.dumps({"rules": [{"name": "hello", "when": {"cron": "* * * * *", "manual": True},
                           "agent": "echoer", "prompt": "发个问候"}]}, ensure_ascii=False),
    encoding="utf-8")
hub.kernel.reload_rules()
cron_src = [s for s in hub.sources if isinstance(s, cron_mod.CronSource)][0]
cron_src._last_minute = ""      # 后台线程可能刚 tick 过同一分钟，重置后再手动 tick
cron_src._tick()
check(any(j.rule == "hello" for j in hub.kernel.jobs.values()),
      "热加载后的 cron 规则没有被定时源命中（勾了手动触发的定时规则也不该失效）")
# 纯 cron（不勾手动）同样要被定时源命中
(home / "rules.json").write_text(
    json.dumps({"rules": [{"name": "plain", "when": {"cron": "* * * * *"},
                           "agent": "echoer", "prompt": "只定时"}]}, ensure_ascii=False),
    encoding="utf-8")
hub.kernel.reload_rules()
cron_src._last_minute = ""
cron_src._tick()
check(any(j.rule == "plain" for j in hub.kernel.jobs.values()),
      "纯 cron 规则没有被定时源命中")
hub.stop()
print("9) 运行期新增 cron 规则也能被定时源触发 OK")

print("\nSMOKE PASS: 日志与失败诊断（原因进 job.error + ERROR 日志 + 文件落盘）")
