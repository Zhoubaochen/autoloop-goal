"""worker：接单程序。领活 -> 跑 Agent -> 交回执 -> 继续。

挂起零消耗的落点：等用户拍板的卡片写进事实日志后，worker 这一轮就结束，
没有任何线程/进程在等；用户回答后 CLI 再创建新任务，由下一次 worker 领走。

日志：每个任务都有 job= 上下文；失败时同时写 job.error（status/why/Web 可见）
和 ERROR 日志（含原因摘要）。
"""

from __future__ import annotations

import os
import threading
import time

from .agent import AgentCancelled, CommandAgentError, resolve_argv, run_agent
from .config import Config, DEFAULT_AGENT_TIMEOUT
from .deliverables import session_turn_count, session_turn_info
from .kernel import Kernel
from .log import debug, error, exc, info, warn
from .protocol import Receipt, now_iso


def should_capture_session(agent_cfg: dict) -> bool:
    """iCode 任务一律带 --json：自动任务也要能回读 session，交付物才有账本可查。"""
    return str((agent_cfg or {}).get("use") or "").lower() == "icode"


class Worker:
    def __init__(self, kernel: Kernel, config: Config, poll: float = 2.0,
                 notifier=None):
        self.kernel = kernel
        self.config = config
        self.poll = poll
        self.notifier = notifier
        self._stop = False
        # 正在跑的 agent 子进程数；并发上限来自 config.max_concurrent（页面可改，
        # 改完下一轮循环就生效，不用重启）
        self._inflight = 0
        self._inflight_lock = threading.Lock()

    def stop(self):
        self._stop = True

    def protocol_mode(self) -> str:
        """回执策略：auto（默认，缺格式自动修复一轮）/ strict（缺格式算失败）/ off（不修复）。"""
        mode = (os.environ.get("AGENT_AUTOLOOP_PROTOCOL")
                or (self.config.protocol or {}).get("mode") or "auto")
        mode = str(mode).lower()
        return mode if mode in ("auto", "strict", "off") else "auto"

    def max_concurrent(self) -> int:
        """当前允许同时跑几个任务。配置读失败就退回 1，绝不让它把循环卡死。"""
        try:
            n = int(getattr(self.config, "max_concurrent", 1) or 1)
        except (TypeError, ValueError):
            n = 1
        return max(1, min(n, 8))

    def inflight(self) -> int:
        with self._inflight_lock:
            return self._inflight

    def run_once(self) -> bool:
        """同步跑一个任务（CLI 单跑 / 冒烟用）。没有任务时返回 False。"""
        job = self.kernel.claim_job()
        if job is None:
            return False
        self._execute(job)
        self.kernel.drop_cancel_event(job.id)
        return True

    def start_job(self) -> bool:
        """领一个任务丢到后台线程跑，立刻返回。没有可领的任务返回 False。"""
        job = self.kernel.claim_job()
        if job is None:
            return False
        with self._inflight_lock:
            self._inflight += 1
        threading.Thread(target=self._run_job, args=(job,), daemon=True,
                         name=f"job-{job.id}").start()
        return True

    def _run_job(self, job):
        """并发跑一条：异常也要把任务判成失败，不能让它永远挂 running。"""
        try:
            self._execute(job)
        except Exception as e:
            exc("worker", "任务线程异常（已判失败）", job=job.id, rule=job.rule)
            try:
                self.kernel._fail_job(job, f"任务线程异常：{type(e).__name__}: {e}")
            except Exception:
                exc("worker", "标记失败也失败（放弃这条）", job=job.id)
        finally:
            self.kernel.drop_cancel_event(job.id)
            with self._inflight_lock:
                self._inflight -= 1

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """等到手上没有在跑的任务（冒烟/优雅停止用）。"""
        t0 = time.time()
        while self.inflight() > 0:
            if time.time() - t0 > timeout:
                return False
            time.sleep(0.05)
        return True

    def _execute(self, job):
        agent_cfg = self.config.agents.get(job.agent) or {}
        mode = self.protocol_mode()
        # iCode 任务一律捕获 session：私聊用于连续对话；自动任务用于把本轮
        # 写入绑定到任务，交付物只从这个会话的 mutation 账本里取。没有 session
        # 时用 --json 让 iCode 建会话并回读 id。
        chat_sender = str((job.data or {}).get("chat_sender") or "").strip()
        chat_session = str((job.data or {}).get("chat_session") or "").strip()
        is_icode = should_capture_session(agent_cfg)
        capture_session = is_icode
        turns_before = session_turn_count(chat_session) if (is_icode and chat_session) else 0
        info("worker", "领到任务", job=job.id, rule=job.rule,
             agent=job.agent or "默认", agent_type=job.agent_type or "-",
             hop=job.hop, cwd=job.cwd or ".",
             protocol=mode, chat_session=chat_session or "-")
        # 把真正要执行的完整命令记在任务上：执行记录里点开就能看到有没有带 -a / -C，
        # 不用去翻服务日志，也不用猜「它到底在哪干的活」。
        try:
            argv = resolve_argv(agent_cfg, job.prompt, job.agent_type, job.cwd,
                                session_id=chat_session, json_output=capture_session)
            job.command = " ".join(["{prompt}" if a == job.prompt else str(a)
                                    for a in argv])
            self.kernel._save_job(job)
        except Exception as e:      # 拼不出来也不能挡住报错路径，交给 run_agent
            job.command = f"(命令拼装失败: {e})"
            self.kernel._save_job(job)

        started = time.time()
        # 页面点「停止」会置位这个开关，run_agent 轮询到就终止子进程（先 SIGTERM 再 SIGKILL）
        cancel = self.kernel.cancel_event(job.id)

        def record_process(pid, pgid):
            job.pid = int(pid or 0)
            job.pgid = int(pgid or 0)
            self.kernel._save_job(job, "process")

        try:
            # 提示词里 @ 到的连接器要把地址和凭据交给子进程，skill 才动得了手；
            # 凭据只走环境变量，不进提示词、不进历史、不进日志。
            from . import prompt_refs as _refs
            extra_env = {**(self.config.env or {}), **_refs.env_of(job.prompt)}
            # 规则的「通知到会话」也是这条任务写草案时该落的地方：
            # 草案卡按会话过滤，Agent 不知道自己在替哪个会话干活就只能写一份谁都看得见的草案。
            rule_obj = getattr(self.kernel, "rules", {}).get(getattr(job, "rule", "") or "")
            notify_chat = str(getattr(rule_obj, "notify_chat", "") or "").strip()
            if notify_chat and not extra_env.get("AUTOLOOP_CHAT_ID"):
                extra_env["AUTOLOOP_CHAT_ID"] = notify_chat
            # 这一轮的任务号也交给子进程（连带它拉起的 MCP）：agent 写草案时带上它，
            # 任务结束时才能回答「这轮到底产出没产出东西」，而不是只看它嘴上说的。
            if job.id:
                extra_env.setdefault("AUTOLOOP_JOB_ID", job.id)
            receipt = run_agent(
                agent_cfg, job.prompt, cwd=job.cwd,
                extra_env=extra_env, timeout=int(agent_cfg.get("timeout", DEFAULT_AGENT_TIMEOUT)),
                job_id=job.id, allow_repair=(mode != "off"),
                agent_type=job.agent_type, cancel=cancel,
                session_id=chat_session, capture_session=capture_session,
                on_process=record_process,
            )
        except AgentCancelled as e:
            # 停止不是失败：不写回执、不发失败通知，状态单独记成 cancelled。
            # 但如果终止信号发出后没确认进程组退出，原因里必须保留证据，
            # 不能对外报“已停止”。
            reason = str(e) or "用户手动停止"
            self.kernel.mark_cancelled(
                job, reason,
                stop_confirmed=getattr(e, "confirmed", None),
                stop_detail=getattr(e, "detail", ""),
                pid=getattr(e, "pid", 0),
                pgid=getattr(e, "pgid", 0))
            return
        except CommandAgentError as e:
            error("worker", "Agent 启动失败", job=job.id, rule=job.rule, error=str(e))
            receipt = Receipt(job_id=job.id, ok=False, error=str(e))
        except Exception as e:
            exc("worker", "Agent 执行异常", job=job.id, rule=job.rule)
            receipt = Receipt(job_id=job.id, ok=False,
                              error=f"Agent 执行异常：{type(e).__name__}: {e}")
        receipt.job_id = job.id

        if receipt.ok and receipt.source == "none" and mode == "strict":
            receipt.ok = False
            receipt.error = (
                "Agent 没有按输出协议返回（strict 模式）：既没写回执文件，也没有 "
                "agent-autoloop 代码块，格式修复也没成功。可用 why 看原始回复，"
                "或把 AGENT_AUTOLOOP_PROTOCOL 设为 auto 允许降级。")

        # 把 iCode 的 session 和本轮起止周期写回任务：私聊继续复用，自动任务
        # 则让执行详情能按 [before:after] 只取本轮 mutation，不翻旧账。
        if is_icode and getattr(receipt, "session_id", ""):
            sid = str(receipt.session_id)
            after_info = session_turn_info(sid)
            before = turns_before if sid == chat_session else 0
            job.data = dict(job.data or {})
            job.data["icode_session"] = sid
            job.data["icode_session_turns"] = [int(before), int(after_info.get("count") or 0)]
            job.data["icode_session_kind"] = str(after_info.get("kind") or "")
            if chat_sender:
                job.data["chat_session"] = sid
            self.kernel._save_job(job)
            info("worker", "iCode 会话已记录", job=job.id, session=sid,
                 turns=f"{before}->{after_info.get('count') or 0}", kind=after_info.get("kind") or "-")

        try:
            summary = self.kernel.submit_receipt(receipt)
        except Exception as e:
            exc("worker", "回执处理异常", job=job.id, rule=job.rule)
            self.kernel._fail_job(job, f"回执处理异常：{type(e).__name__}: {e}")
            summary = {"notices": []}

        took = time.time() - started
        if job.status == "failed":
            error("worker", "任务失败", job=job.id, rule=job.rule, protocol=receipt.source,
                  took=f"{took:.1f}s", error=job.error)
        elif job.status == "waiting":
            info("worker", "任务等拍板", job=job.id, rule=job.rule, protocol=receipt.source,
                 cards=len(summary.get("card_ids", [])), took=f"{took:.1f}s")
        else:
            info("worker", "任务完成", job=job.id, rule=job.rule, protocol=receipt.source,
                 cards=len(summary.get("card_ids", [])),
                 new_jobs=summary.get("new_jobs", 0), took=f"{took:.1f}s")

        if self.notifier:
            # 失败也是一件「别人要知道」的事：以前只写日志，配了通知会话的人看不到。
            # 只写进会话，不额外弹桌面通知——失败已经很吵，桌面留给「等你拍板」。
            if job.status == "failed":
                try:
                    from .factory import automation_chat
                    automation_chat.on_notice({"kind": "fail", "rule": job.rule,
                                               "job": job.id,
                                               "text": str(job.error or "任务失败")[:600]})
                except Exception as e:
                    warn("worker", "失败通知写入会话失败", kind="fail", error=str(e))
            for n in summary.get("notices", []):
                try:
                    self.notifier.send(n)
                except Exception as e:
                    warn("worker", "通知发送失败", kind=n.get("kind"), error=str(e))
        return

    def loop(self):
        last_heal = 0.0
        while not self._stop:
            try:
                # 每 60 秒回收一次「领活进程已退出」的 running，避免僵尸长期占着
                if time.time() - last_heal > 60:
                    self.kernel.heal_stale_running()
                    last_heal = time.time()
                # 只在还有并发额度时才领活：领了就起线程跑，主循环立刻回来领下一条。
                # 这样多个任务才能真正同时在跑，而不是排队等前一个结束。
                started = False
                while self.inflight() < self.max_concurrent():
                    if not self.start_job():
                        break
                    started = True
                for later in self.kernel.due_laters():
                    self.kernel.fire_later(later)
                if not started:
                    # 有任务在跑时短暂等待（空出额度能马上补上），全空闲才睡满 poll
                    time.sleep(self.poll if self.inflight() == 0 else 0.2)
            except Exception as e:  # worker 永不死，出错记日志继续
                exc("worker", "主循环异常（已跳过，继续运行）")
                self.kernel.store.append("notice", {"text": f"worker 异常: {e}",
                                                     "ts": now_iso()})
                time.sleep(self.poll)
