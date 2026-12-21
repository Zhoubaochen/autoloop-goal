"""CLI：用户与 agent-autoloop 交互的入口。

用法：
  agent-autoloop up                启动常驻服务（内网机 nohup/systemd 托管）
  agent-autoloop status            状态与待拍板卡片
  agent-autoloop add <名> --cron "分 时 日 月 周" --prompt "..."   添加定时任务
  agent-autoloop rm <名>           删除规则
  agent-autoloop try [rule]        手动触发规则并跟跑一轮
  agent-autoloop answer <card> <选项序号|文本>   回答卡片并跟进
  agent-autoloop resolve <card> [结果]           直接关闭卡片
  agent-autoloop why <job>         重放一个任务的事实链
  agent-autoloop check             校验配置
  agent-autoloop verify-file       校验一条文件证据（路径/普通文件/非空/时间）
  agent-autoloop key new           生成/重置 HTTP 访问密钥
  agent-autoloop stop              停止常驻服务（pid 文件或端口监听）
  agent-autoloop uninstall --force 删除全部数据与配置
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__
from . import authkey
from . import adapters as adapter_registry
from . import backup as backup_store
from . import goal_templates
from .channels import Notifier
from .config import Config, home_dir, load_rules
from .kernel import Kernel, ORIGIN_LABEL, TRIGGER_LABEL
from .log import debug, exc
from .protocol import Event
from .store import Store
from .worker import Worker


def local_key(home: Path) -> str:
    """hub 写在 state/cli.key 的本机凭据（0600，服务停止时删除）。

    config.json 里只有主口令哈希，本机 CLI 靠这个文件调 hub 的写接口。
    """
    try:
        return (home / "state" / "cli.key").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def stop_hub(home: Path) -> int:
    """按 pid 文件与端口监听停掉 hub；恢复备份前必须先调它。"""
    pid_file = home / "state" / "pid"
    legacy = home / "state" / "hub.pid"
    pids: list[int] = []
    for f in (pid_file, legacy):
        if not f.exists():
            continue
        try:
            pids.append(int(f.read_text(encoding="utf-8").strip()))
        except (OSError, ValueError):
            pass
    port = 4177
    try:
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
        port = int((cfg.get("hub") or {}).get("port") or port)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    from . import platform as plat
    pids += [p for p in plat.listen_pids(port) if p not in pids]
    if not pids:
        print(f"没有运行中的服务（pid 文件不存在，端口 {port} 也没有监听）")
        return 1
    stopped = False
    for pid in pids:
        ok, msg = plat.stop_pid(pid)
        print(msg)
        stopped = stopped or ok
    for f in (pid_file, legacy):
        try:
            f.unlink()
        except OSError:
            pass
    return 0 if stopped else 1


def reload_hub(config: Config) -> bool:
    """通知运行中的 hub 热重载规则。返回是否成功。"""
    hub_cfg = config.hub or {}
    host = str(hub_cfg.get("host") or "127.0.0.1")
    port = int(hub_cfg.get("port") or 4177)
    url = f"http://{host}:{port}/v1/reload"
    headers = {"Content-Type": "application/json"}
    auth_key = local_key(home_dir()) or str(hub_cfg.get("ownerKey") or "")
    if auth_key:
        headers["Authorization"] = f"Bearer {auth_key}"
    try:
        req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("ok"))
    except Exception as e:
        # 最常见就是 hub 没在跑；属于预期路径，记 debug 便于排查
        debug("cli", "热重载请求失败（hub 可能未运行）", url=url, error=str(e))
        return False


class App:
    def __init__(self):
        self.home = home_dir()
        self.config_path = self.home / "config.json"
        self.rules_path = self.home / "rules.json"
        self.config = Config.load(self.config_path)
        self.store = Store(self.home / "autoloop.db")
        self.kernel = Kernel(self.config, self.store)
        self.kernel.reload_rules()
        self.notifier = Notifier(self.config, kernel=self.kernel)
        self.kernel.notice_hook = self.notifier.send
        self.worker = Worker(self.kernel, self.config, notifier=self.notifier)

    # ---------- 工具 ----------
    def hub_post(self, path: str, payload: dict) -> tuple[bool, dict]:
        """把一次写操作交给运行中的 hub（它持有内存态，自己跑才看得见新任务）。"""
        hub_cfg = self.config.hub or {}
        host = str(hub_cfg.get("host") or "127.0.0.1")
        port = int(hub_cfg.get("port") or 4177)
        headers = {"Content-Type": "application/json"}
        auth_key = local_key(self.home) or str(hub_cfg.get("ownerKey") or "")
        if auth_key:
            headers["Authorization"] = f"Bearer {auth_key}"
        try:
            req = urllib.request.Request(
                f"http://{host}:{port}{path}", data=json.dumps(payload).encode(),
                headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                return True, (json.loads(r.read().decode()) or {})
        except urllib.request.HTTPError as e:
            try:
                body = json.loads(e.read().decode() or "{}")
            except Exception:
                body = {}
            return False, body or {"error": f"HTTP {e.code}"}
        except Exception as e:
            debug("cli", "调用 hub 接口失败", path=path, err=repr(e))
            return False, {"error": repr(e)}

    def hub_alive(self) -> bool:
        """常驻服务在不在跑（决定 CLI 要不要自己跑 worker）。"""
        hub_cfg = self.config.hub or {}
        host = str(hub_cfg.get("host") or hub_cfg.get("listen") or "127.0.0.1")
        port = int(hub_cfg.get("port") or 4177)
        # 设了口令的 hub，/v1/health 也要口令；本机凭据在 state/cli.key。
        # 没有凭据时 401 也算「活着」——能 401 说明服务在跑，比误判成没跑更危险。
        token = local_key(self.home) or str(hub_cfg.get("ownerKey") or "")
        req = urllib.request.Request(f"http://{host}:{port}/v1/health")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=2) as r:
                return json.loads(r.read().decode()).get("ok") is True
        except urllib.request.HTTPError as e:
            return e.code in (401, 403)
        except Exception:
            return False
    def _run_all_pending(self, max_rounds: int = 50) -> int:
        """同步跑完所有 queued 任务；出现新卡片即停（挂起零消耗）。"""
        rounds = 0
        while rounds < max_rounds:
            if self.kernel.open_cards():
                break
            if not self.worker.run_once():
                break
            rounds += 1
        return rounds

    def _print_cards(self):
        cards = self.kernel.open_cards()
        if not cards:
            print("（当前没有待拍板的卡片）")
            return
        for c in cards:
            print(f"\n卡片 {c['id']}")
            print(f"  标题: {c['title']}")
            if c["text"]:
                print(f"  详情: {c['text']}")
            if c["options"]:
                for i, o in enumerate(c["options"]):
                    print(f"    [{i}] {o}")
            print(f"  回答: agent-autoloop answer {c['id']} <选项>")

    # ---------- 规则管理 ----------
    def _read_rules_file(self) -> dict:
        if self.rules_path.exists():
            try:
                return json.loads(self.rules_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                raise ValueError(f"rules.json 已损坏: {e}")
        return {"rules": []}

    def _write_rules_file(self, data: dict):
        self.rules_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def cmd_add(self, name: str, cron: str, prompt: str, to: str,
                agent: str, cwd: str, skill: str, parallel: int,
                replace: bool, agent_type: str = ""):
        from .config import cron_matches
        from . import clock
        cron_matches(cron, clock.now())  # 预校验语法
        data = self._read_rules_file()
        rules = data.setdefault("rules", [])
        if any(r.get("name") == name for r in rules if isinstance(r, dict)):
            if not replace:
                print(f"规则 {name!r} 已存在；如需覆盖加 --replace")
                return 1
            rules[:] = [r for r in rules if not (isinstance(r, dict) and r.get("name") == name)]
        from .config import ICODE_AGENTS, normalize_icode_agent
        rule = {"name": name, "when": {"cron": cron}, "to": to or "agent",
                "prompt": prompt}
        if agent_type:
            at = normalize_icode_agent(agent_type)
            if not at:
                print(f"--agent-type 只能是 {' / '.join(ICODE_AGENTS)} 之一，当前是 {agent_type!r}")
                return 1
            rule["agentType"] = at
        if agent:
            rule["agent"] = agent
        if cwd:
            rule["cwd"] = cwd
        if skill:
            rule["skill"] = skill
        if parallel and parallel != 1:
            rule["parallel"] = parallel
        rules.append(rule)
        self._write_rules_file(data)
        extra = f"，agent 角色 {rule.get('agentType')}" if rule.get("agentType") else ""
        print(f"已添加定时任务 {name!r}: {cron}{extra}")
        if reload_hub(self.config):
            print("已热重载到运行中的 hub，立即生效")
        else:
            print("提示: hub 未运行或未开 HTTP 入口，重启 hub 后生效"
                  "（agent-autoloop stop && agent-autoloop up）")
        return 0

    def cmd_rm(self, name: str):
        data = self._read_rules_file()
        rules = data.get("rules", [])
        kept = [r for r in rules if not (isinstance(r, dict) and r.get("name") == name)]
        if len(kept) == len(rules):
            print(f"规则 {name!r} 不存在")
            return 1
        data["rules"] = kept
        self._write_rules_file(data)
        print(f"已删除规则 {name!r}")
        if reload_hub(self.config):
            print("已热重载到运行中的 hub")
        else:
            print("提示: hub 未运行，重启后生效")
        return 0

    # ---------- 状态与操作 ----------
    def cmd_status(self):
        st = self.kernel.status()
        print(f"规则 {st['rules']}")
        print(f"事件 {st['events']} 个 · 任务 {st['jobs']} 个"
              f"（排队 {st['job_status']['queued']} / 运行 {st['job_status']['running']}"
              f" / 等拍板 {st['job_status']['waiting']} / 完成 {st['job_status']['done']}"
              f" / 失败 {st['job_status']['failed']}）")
        print(f"待复查 {st['laters']} 项")
        recent = sorted(self.kernel.jobs.values(),
                        key=lambda j: j.created, reverse=True)[:5]
        if recent:
            print("\n最近任务（agent-autoloop why <id> 查看事实链）:")
            for j in recent:
                print(f"  {j.id}  {j.rule}  {j.status}  hop={j.hop}")
                if j.status == "failed" and j.error:
                    lines = j.error.strip().splitlines()[:4]
                    print(f"      原因: {lines[0][:160]}")
                    for extra in lines[1:]:
                        print(f"            {extra[:160]}")
        print("\n== 待拍板 ==")
        self._print_cards()

    def cmd_try(self, rule_name: str = ""):
        if not rule_name:
            manual = [r.name for r in self.kernel.rules.values() if r.when.manual]
            if not manual:
                print("没有可手动触发的规则（需 when.manual=true，或用 try <规则名>）")
                return 1
            rule_name = manual[0]
        if self.hub_alive():
            # hub 在跑时**必须**让它自己建任务：它只在自己的内存里派发，
            # CLI 直接写库它看不见 → 任务建了却永远不会跑（看起来就是"触发了没下文"）。
            ok, data = self.hub_post(
                f"/api/rules/{urllib.parse.quote(rule_name)}/try", {})
            if ok and data.get("ok"):
                print(f"已触发规则 {rule_name!r}，由运行中的 hub 执行"
                      f"（用 status 或页面看结果）")
                return 0
            print(f"hub 没有接受这次触发：{data.get('error', '')}")
            return 1

        made = self.kernel.trigger_manual(rule_name)
        if made <= 0:
            print(f"规则 {rule_name!r} 不存在或不可手动触发（需 when.manual=true）")
            return 1
        rounds = self._run_all_pending()
        print(f"本轮处理 {rounds} 个任务")
        self._print_cards()
        return 0

    def cmd_answer(self, card_id: str, choice: str):
        if self.hub_alive():
            ok, data = self.hub_post("/api/answer",
                                    {"card_id": card_id, "answer": str(choice)})
            if ok and data.get("ok"):
                if data.get("closed"):
                    print(data.get("message") or "已结束，不会再起一轮")
                    return 0
                print(f"已记录回答（由 hub 处理，续跑任务 {data.get('job_id')}）；"
                      f"结果出来会再通知你")
                return 0
            print(f"hub 没有接受这次回答：{data.get('error', '')}")
            return 1
        if choice.isdigit() and self.kernel.cards.get(card_id):
            job = self.kernel.answer_card(card_id, int(choice))
        else:
            job = self.kernel.answer_card(card_id, choice)
        if job is None and self.kernel.last_answer_closed:
            card = self.kernel.cards.get(card_id)
            picked = card.answer if card is not None else str(choice)
            print(f"你选了「{picked}」，任务已结束，不会再起一轮。")
            self._print_cards()
            return 0
        if job is None:
            print(f"卡片 {card_id} 不存在或已关闭")
            return 1
        print(f"已记录回答，续跑任务 {job.id}（带着上一轮结论一起交给 Agent）…")
        card = self.kernel.cards.get(card_id)
        picked = card.answer if card is not None else str(choice)
        if self.config.notify_answer:
            try:
                self.notifier.send({"kind": "answer", "rule": job.rule, "job": job.id,
                                    "text": f"收到你的选择：{picked}。已继续处理，"
                                            f"结果出来会再通知你。"})
            except Exception:
                exc("cli", "回答确认通知发送失败（不影响续跑）", job=job.id)
        rounds = self._run_all_pending()
        print(f"跟进处理 {rounds} 个任务（跑完会发结果通知，用 status 可查状态）")
        self._print_cards()
        return 0

    def cmd_resolve(self, card_id: str, result: str):
        ok = self.kernel.resolve_card(card_id, result)
        print("已关闭" if ok else f"卡片 {card_id} 不存在或已关闭")
        return 0 if ok else 1

    def cmd_why(self, job_id: str):
        chain = self.kernel.why(job_id)
        if not chain:
            print(f"任务 {job_id} 未找到")
            return 1
        for f in chain:
            kind = f["kind"]
            p = f["payload"]
            print(f"#{f['id']} [{kind}] {f['ts']}")
            if kind == "event":
                print(f"    事件 {p.get('type')} 来源={p.get('source')} hop={p.get('hop')}")
            elif kind == "job":
                print(f"    任务 {p.get('id')} 规则={p.get('rule')} 状态={p.get('status')}"
                      f" agent={p.get('agent')}"
                      f" 触发={TRIGGER_LABEL.get(p.get('trigger') or 'auto', '?')}"
                      f"({ORIGIN_LABEL.get(p.get('origin') or '', p.get('origin') or '-')})")
                if p.get("prompt"):
                    print(f"    prompt: {p['prompt'][:200]}")
                    if "[输出约定" in p["prompt"]:
                        print("    （已注入输出契约）")
                if p.get("error"):
                    print(f"    原因: {p['error']}")
                if p.get("reply"):
                    reply = p["reply"].strip().replace("\n", "\n      ")
                    print(f"    Agent 回复: {reply[:800]}")
                if p.get("output"):
                    print(f"    Agent 响应: {len(p['output'])} 字符"
                          f"（全文 state/responses/{p.get('id','')}.txt）")
            elif kind == "card":
                print(f"    卡片 {p.get('id')} 标题={p.get('title')} 状态={p.get('status')}")
            elif kind == "answer":
                print(f"    回答: {p.get('answer')}")
        return 0

    def cmd_check(self):
        ok = True
        try:
            load_rules(self.rules_path)
            print("rules.json OK")
        except ValueError as e:
            ok = False
            print(f"rules.json 错误: {e}")
        if not self.config.agents:
            print("config.json 警告: 未配置 agents（Agent 无法跑）")
        return 0 if ok else 1

    def cmd_key(self, action: str):
        if action not in ("new", "token"):
            print("用法: agent-autoloop key new|token")
            return 1
        data = json.loads(self.config_path.read_text(encoding="utf-8")) \
            if self.config_path.exists() else {}
        hub = dict(data.get("hub", {}))
        if action == "new":
            hub["sourceKey"] = secrets.token_urlsafe(24)
            hub["ownerKey"] = secrets.token_urlsafe(24)
        # 主口令只存哈希：生成明文 -> 打印一次 -> config 里只留 hub.accessTokenHash
        raw = secrets.token_urlsafe(24)
        hub = authkey.save_hash(self.home, hub, raw)
        if action == "new":
            print(f"sourceKey:   {hub['sourceKey']}")
            print(f"ownerKey:    {hub['ownerKey']}")
        print(f"accessToken: {raw}")
        print("  ↑ 明文只打印这一次，config.json 里只存哈希（hub.accessTokenHash），"
              "忘了就重跑 key token 重设")
        print(f"已写入 {self.config_path}（重启 hub 后生效）")
        return 0

    def cmd_stop(self):
        return stop_hub(self.home)

    def cmd_uninstall(self, force: bool):
        if not force:
            print("这会删除全部数据与配置（含 autoloop.db），需 --force 确认")
            return 1
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)
        print(f"已删除 {self.home}")
        return 0


def cmd_backup(home: Path, action: str, file_path: str = "", force: bool = False) -> int:
    if action == "create":
        p = backup_store.create(home)
        print(f"已生成备份：{p}")
        return 0
    if action == "list":
        items = backup_store.list_backups(home)
        if not items:
            print("（还没有备份）")
            return 0
        for it in items:
            print(f"{it['name']}  {it['size'] / 1024:.0f} KB  {it['created_at']}")
        return 0
    if action == "logs":
        p = backup_store.export_logs(home)
        print(f"已导出日志：{p}")
        return 0
    if action == "inspect":
        if not file_path:
            print("用法: agent-autoloop backup inspect <zip>")
            return 1
        try:
            info = backup_store.inspect(file_path)
        except (ValueError, OSError) as e:
            print(f"读不了这个包：{e}")
            return 1
        print(f"包：{info['name']}")
        print(f"版本：{info['version'] or '未知'}   时间：{info['created_at'] or '未知'}")
        print(f"文件：{info['files']} 个  大小：{info['size'] / 1024:.0f} KB")
        print(f"含数据库：{'是' if info['has_db'] else '否'}   含工厂数据：{'是' if info['has_factory'] else '否'}")
        return 0
    if action == "restore":
        if not file_path:
            print("用法: agent-autoloop backup restore <zip> [--force]")
            return 1
        print("先停服务，避免恢复时 SQLite 正在写入…")
        stop_hub(home)
        try:
            res = backup_store.restore(home, file_path, force=bool(force))
        except ValueError as e:
            print(f"恢复失败：{e}")
            return 1
        print(f"已恢复 {res['restored']} 个文件（版本 {res['version']}）")
        if res.get("pre_restore_backup"):
            print(f"恢复前的状态已自动备份：{res['pre_restore_backup']}")
        if res.get("version_warning"):
            print(f"注意：{res['version_warning']}，启动后先看一眼日志里有没有数据结构告警。")
        left = res.get("leftovers") or []
        if left:
            print(f"注意：备份之后新增的 {len(left)} 个文件还在（恢复只覆盖不删），例如：")
            for x in left[:5]:
                print(f"  - {x}")
        print("请重新启动：agent-autoloop up")
        return 0
    print("用法: agent-autoloop backup create|list|inspect|logs|restore")
    return 1


def cmd_agents(home: Path, action: str, name: str = "") -> int:
    if action == "list":
        for a in adapter_registry.listing():
            print(f"{a['key']:<12} {a['label']:<12} {' '.join(a['command'])}")
        return 0
    if action == "doctor":
        try:
            cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
            agents = dict(cfg.get("agents") or {})
        except (OSError, ValueError, TypeError):
            agents = {}
        if name:
            agents = {k: v for k, v in agents.items() if k == name}
        if not agents:
            print("没有匹配的 agents 配置")
            return 1
        bad = 0
        for name, conf in agents.items():
            res = adapter_registry.doctor(conf or {})
            state = "OK" if res["ok"] else "不可用"
            print(f"{name}: {state}  adapter={res['adapter'] or '-'}"
                  f"  exe={res['executable'] or '-'}  path={res['path'] or '-'}")
            if not res["ok"]:
                bad += 1
                print(f"  {res['error']}")
        return 0 if bad == 0 else 1
    print("用法: agent-autoloop agent list|doctor [名称]")
    return 1


def cmd_templates() -> int:
    for t in goal_templates.listing():
        print(f"{t['id']:<20} {t['name']:<12} {len(t['checks'])} 条检查  {t['outcome']}")
    return 0


def cmd_prompt_audit(home: Path, as_json: bool = False, sample: str = "") -> int:
    """审计当前的提示词拼装层（系统提示词 + 约定 + 纪律），只报不改。"""
    from . import prompt_audit
    from .automation import BROWSER_DISCIPLINE
    from .prompts import DEFAULT_PROMPT_TEMPLATES
    cfg_path = home / "config.json"
    cfg = Config.load(cfg_path) if cfg_path.exists() else Config()
    system_prompt = cfg.system_prompt or ""
    contract = (cfg.prompt_templates or {}).get("contract") or DEFAULT_PROMPT_TEMPLATES["contract"]
    discipline = ((cfg.prompt_templates or {}).get("automationDiscipline")
                  or DEFAULT_PROMPT_TEMPLATES["automationDiscipline"])
    findings = prompt_audit.audit_stack(
        system_prompt, contract, discipline, BROWSER_DISCIPLINE, sample or "")
    if as_json:
        print(prompt_audit.to_json(findings))
        return 1 if any(f.level == "P0" for f in findings) else 0
    if not findings:
        print("提示词没有明显结构过载。")
        return 0
    for f in findings:
        print(f"[{f.level}] {f.kind} · {f.where}：{f.excerpt}\n       {f.why}")
    print(f"\n共 {len(findings)} 条；P0 是包裹比正文还重，先删这种。")
    return 1 if any(f.level == "P0" for f in findings) else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-autoloop",
        description="Python 版 agent-autoloop：让你的命令行 Agent（华为 iCode 等）自动跟进工作",
    )
    p.add_argument("--version", action="version", version=f"autoloop-goal {__version__}")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("status", help="状态与待拍板卡片")

    add = sub.add_parser("add", help="添加定时任务/规则")
    add.add_argument("name", help="规则名")
    add.add_argument("--cron", required=True, help="5 段 cron：分 时 日 月 周，如 \"0 9 * * 1-5\"")
    add.add_argument("--prompt", required=True, help="给 Agent 的提示词")
    add.add_argument("--to", default="", help="通知对象描述（可选）")
    add.add_argument("--agent", default="", help="agents 配置名，默认取 config 第一个")
    add.add_argument("--cwd", default="", help="Agent 工作目录（iCode 会用它做 -C，可选）")
    add.add_argument("--agent-type", default="", dest="agent_type",
                     help="iCode 角色：Code / Explore / General / QA（可选）")
    add.add_argument("--skill", default="", help="技能文件路径（相对 ~/.agent-autoloop，可选）")
    add.add_argument("--parallel", type=int, default=1, help="同一对象并发上限")
    add.add_argument("--replace", action="store_true", help="同名规则已存在时覆盖")

    rm = sub.add_parser("rm", help="删除规则")
    rm.add_argument("name")

    t = sub.add_parser("try", help="手动触发规则")
    t.add_argument("rule", nargs="?", default="")
    a = sub.add_parser("answer", help="回答卡片并跟进")
    a.add_argument("card_id")
    a.add_argument("choice")
    r = sub.add_parser("resolve", help="直接关闭卡片")
    r.add_argument("card_id")
    r.add_argument("result", nargs="?", default="")
    w = sub.add_parser("why", help="重放任务事实链")
    w.add_argument("job_id")
    sub.add_parser("check", help="校验配置")
    vf = sub.add_parser("verify-file", help="校验一条文件证据")
    vf.add_argument("--workspace", required=True, help="执行目录（绝对路径）")
    vf.add_argument("--ref", required=True, help="文件路径；相对路径按执行目录解析")
    vf.add_argument("--newer-than", default="", help="可选：文件 mtime 必须不早于该时间（ISO8601 或 epoch）")
    vf.add_argument("--json", action="store_true", help="输出 JSON")
    k = sub.add_parser("key", help="管理 HTTP 密钥与访问口令")
    k.add_argument("action", choices=["new", "token"])
    bk = sub.add_parser("backup", help="备份、恢复、导出日志")
    bk.add_argument("action", choices=["create", "list", "inspect", "logs", "restore"])
    bk.add_argument("file", nargs="?", default="")
    bk.add_argument("--force", action="store_true")
    ag = sub.add_parser("agent", help="标准 Agent 适配器")
    ag.add_argument("action", choices=["list", "doctor"])
    ag.add_argument("name", nargs="?", default="")
    sub.add_parser("templates", help="列出目标验收模板")
    cn = sub.add_parser("connector", help="连接器：看对象正文、自检插件")
    cn.add_argument("action", choices=["list", "get", "doctor", "plugins", "skill"])
    cn.add_argument("ref", nargs="?", default="", help="引用，例如 @gitee:i:IL4HO7")
    cn.add_argument("--comments", action="store_true", help="连评论一起取")
    cn.add_argument("--outline", action="store_true", help="只看结构（标题层级/字段清单）")
    cn.add_argument("--offset", type=int, default=0, help="从正文第几个字开始读")
    cn.add_argument("--limit", type=int, default=0, help="这次读多少字（默认整篇）")
    cn.add_argument("--json", action="store_true", help="输出 JSON")
    pa = sub.add_parser("prompt-audit", help="审计提示词结构过载（只报不改）")
    pa.add_argument("--json", action="store_true", help="输出 JSON")
    pa.add_argument("--sample", default="", help="用一条真实规则正文配平包裹占比")
    sub.add_parser("up", help="启动常驻服务")
    sub.add_parser("stop", help="停止常驻服务")
    un = sub.add_parser("uninstall", help="删除全部数据与配置")
    un.add_argument("--force", action="store_true")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help()
        return 0
    if args.cmd == "up":
        from .hub import main_serve
        main_serve()
        return 0
    if args.cmd == "verify-file":
        from .verify_file import run_cli
        return run_cli(args)
    home = home_dir()
    if args.cmd == "backup":
        return cmd_backup(home, args.action, args.file, args.force)
    if args.cmd == "agent":
        return cmd_agents(home, args.action, args.name)
    if args.cmd == "templates":
        return cmd_templates()
    if args.cmd == "connector":
        from . import connectors as _conn
        try:
            if args.action == "doctor":
                d = _conn.doctor()
                if args.json:
                    print(json.dumps(d, ensure_ascii=False, indent=2))
                    return 0
                print(f"主程序 {d['core']}")
                for row in d["dirs"]:
                    print(f"  目录 {row['dir']}  ({row['source']}{'' if row['exists'] else '，不存在'})")
                print(f"插件 {len(d['plugins'])} 个：")
                for p in d["plugins"]:
                    flag = "ok" if p["ok"] and not p["issues"] else ("坏" if not p["ok"] else "提示")
                    ver = ("v" + p["version"]) if p["version"] else (
                        "随程序" if p["source"] == "builtin" else "无版本")
                    print(f"  [{flag}] {p['type']:<10} {p['label']}  {ver}  ({p['source']})")
                    for issue in p["issues"]:
                        print(f"        - {issue}")
                for row in d["disabled"]:
                    print(f"  [停用] {row['type']:<10} {row['dir']}")
                print(f"连接器实例 {len(d['connectors'])} 个：")
                for c in d["connectors"]:
                    if c["issues"]:
                        print(f"  [要修] {c['id']} ({c['type']})")
                        for issue in c["issues"]:
                            print(f"        - {issue}")
                    else:
                        print(f"  [ok]   {c['id']} ({c['type']})")
                return 0 if d["ok"] else 1
            if args.action == "plugins":
                rep = _conn.plugin_report()
                if args.json:
                    print(json.dumps(rep, ensure_ascii=False, indent=2))
                    return 0
                for p in rep["plugins"]:
                    state = "坏" if p["error"] else ("提示" if p.get("warn") else "ok")
                    print(f"[{state}] {p['type']:<10} {p['label']}  "
                          f"{p['source']}  {p['dir']}")
                    if p["error"]:
                        print(f"        {p['error']}")
                    if p.get("warn"):
                        print(f"        {p['warn']}")
                for row in rep.get("disabled") or []:
                    print(f"[停用] {row['type']:<10} {row['dir']}")
                return 0
            if args.action == "list":
                rows = _conn.list_connectors()
                if args.json:
                    print(json.dumps(rows, ensure_ascii=False, indent=2))
                else:
                    for r in rows:
                        print(f"{r['id']}  {r['name']}  ({r['type']})  "
                              f"仓库={r.get('defaultRepo') or '-'}")
                return 0
            if args.action == "skill":
                # 连接器只读；改状态、发评论这类操作靠这份手册 + 环境变量里的凭据
                cid = str(args.ref or "").lstrip("@").strip()
                if not cid:
                    print("要给一个连接器 id，例如：connector skill gitee", file=sys.stderr)
                    return 2
                pub = _conn.get_connector(cid)
                name = _conn.skill_name(pub)
                path = _conn.skill_file(name, str(pub.get("type") or "")) if name else None
                pre = _conn.env_prefix(cid)
                envs = [pre + "_BASE"]
                if pub.get("hasSecret"):
                    envs.append(pre + "_TOKEN")
                if str(pub.get("user") or "").strip():
                    envs.append(pre + "_USER")
                if not name:
                    print(f"{cid} 没关联 skill。凭据：{' / '.join(envs)}", file=sys.stderr)
                    return 1
                if not path:
                    print(f"{cid} 关联的 skill「{name}」没找到（连接器目录下缺 {name}/SKILL.md）",
                          file=sys.stderr)
                    return 1
                print(f"# {cid} · skill「{name}」· {path}")
                print(f"# 凭据（别打印出来）：{' / '.join(envs)}\n")
                print(path.read_text(encoding="utf-8").strip())
                return 0
            if not args.ref:
                print("要给一个引用，例如：connector get @gitee:i:IL4HO7", file=sys.stderr)
                return 2
            if args.outline:
                out = _conn.outline_ref(args.ref)
                if args.json:
                    print(json.dumps(out, ensure_ascii=False, indent=2))
                    return 0
                print(f"大纲（全文 {out.get('chars') or 0} 字）：")
                for line in out.get("lines") or []:
                    print("  " + str(line))
                return 0
            det = _conn.detail_ref(args.ref, with_comments=args.comments)
            if args.json:
                print(json.dumps(det, ensure_ascii=False, indent=2))
                return 0
            print(f"{det['label']}\n{det.get('url') or ''}\n")
            body = det.get("body") or "（没有正文）"
            if args.offset or args.limit:
                start = max(0, int(args.offset or 0))
                size = max(200, int(args.limit or 4000))
                body = body[start:start + size]
                left = max(0, len(det.get("body") or "") - start - size)
                print(body)
                if left:
                    print(f"\n--- 还有 {left} 字，接着读：--offset {start + size}")
            else:
                print(body)
            for c in det.get("comments") or []:
                print(f"\n--- {c['user']} {c['at']}\n{c['body']}")
            return 0
        except _conn.ConnectorError as exc:
            print(f"取不到：{exc.message}（{exc.code}）{('；' + exc.hint) if exc.hint else ''}",
                  file=sys.stderr)
            return 1
    if args.cmd == "prompt-audit":
        return cmd_prompt_audit(home, args.json, args.sample)
    app = App()
    handlers = {
        "status": lambda: app.cmd_status(),
        "add": lambda: app.cmd_add(args.name, args.cron, args.prompt, args.to,
                                    args.agent, args.cwd, args.skill,
                                    args.parallel, args.replace, args.agent_type),
        "rm": lambda: app.cmd_rm(args.name),
        "try": lambda: app.cmd_try(args.rule),
        "answer": lambda: app.cmd_answer(args.card_id, args.choice),
        "resolve": lambda: app.cmd_resolve(args.card_id, args.result),
        "why": lambda: app.cmd_why(args.job_id),
        "check": lambda: app.cmd_check(),
        "key": lambda: app.cmd_key(args.action),
        "stop": lambda: app.cmd_stop(),
        "uninstall": lambda: app.cmd_uninstall(args.force),
    }
    try:
        return handlers[args.cmd]()
    except KeyboardInterrupt:
        return 0
    except Exception as e:
        # 兜底：不要让用户只看到一句英文 traceback 却不知道卡在哪
        exc("cli", "命令执行失败", cmd=args.cmd)
        print(f"\n错误: {type(e).__name__}: {e}", file=sys.stderr)
        print("如需更详细日志：AGENT_AUTOLOOP_LOG=debug agent-autoloop "
              f"{args.cmd}", file=sys.stderr)
        return 2
    finally:
        app.store.close()


if __name__ == "__main__":
    sys.exit(main())
