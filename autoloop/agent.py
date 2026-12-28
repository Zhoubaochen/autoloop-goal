"""Agent 接口：通用命令模式。

对接方式（与 Node 版 use:"command" 一致）：
  config.json 里 agents.<名字> = {
    "use": "command",
    "command": ["icode", "run", "{prompt}", "-a", "Code", "-q"],   // 华为 iCode 实测命令
    "timeout": 3600
  }

约定：
- 命令数组里的 "{prompt}" 会被替换成提示词全文
- 没有 {prompt} 占位时，把提示词作为最后一个参数追加
- Agent 必须在输出末尾交代结果；需要请示时附 ```agent-autoloop``` JSON 块
- 纯列表执行，不经 shell，避免注入

失败可诊断：错误信息里带上退出码、stderr 尾部、超时时长，写入 job.error，
`agent-autoloop status` / Web 任务详情 / why 都能直接看到原因。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .config import DEFAULT_AGENT_TIMEOUT, ICODE_AGENTS, home_dir, normalize_icode_agent
from . import adapters as adapter_registry
from .log import debug, error, get_level, info, tail, warn
from .platform import pid_start
from .protocol import (REPAIR_PROMPT, Receipt, build_receipt,
                       receipt_from_dict, split_protocol_block)
from . import venv as _venv

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# 请求/响应正文打印策略：full（正文也打全）/ summary（默认，只打摘要行 + 文件路径 + 预览）/ off
# 不管哪种，原始全文都落盘到 state/responses/<job_id>.txt —— 日志刷屏和查全文分开放。
LOG_BODY = (os.environ.get("AGENT_AUTOLOOP_LOG_BODY") or "summary").lower()
try:
    LOG_TEXT_LIMIT = int(os.environ.get("AGENT_AUTOLOOP_LOG_TEXT_LIMIT") or 20000)
except ValueError:
    LOG_TEXT_LIMIT = 20000       # LOG_BODY=full 时单条正文上限；0 = 不截断


def normalize_agent_type(value: str) -> str:
    return normalize_icode_agent(value)


def clean(text: str) -> str:
    """去掉终端颜色/控制字符：iCode 的彩色输出会污染协议块和错误信息。"""
    return _ANSI_RE.sub("", text or "")


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def _preview(text: str, n: int = 180) -> str:
    one = _one_line(text)
    return one[:n] + ("…" if len(one) > n else "")


def _block(text: str, prefix: str = "    | ", max_lines: int | None = None) -> str:
    """整段正文按行缩进；过长时保留头尾各一半，避免 skill 内容刷爆日志。"""
    lines = (text or "").splitlines() or [""]
    if max_lines and len(lines) > max_lines:
        half = max_lines // 2
        dropped = len(lines) - max_lines
        lines = lines[:half] + [f"…（省略 {dropped} 行）…"] + lines[-half:]
    return "\n".join(prefix + ln for ln in lines)


def log_request(prompt: str, argv: list, cwd: str = "", agent_type: str = "") -> None:
    """把真正执行的完整命令打进日志。

    提示词用 {prompt} 占位（长度另记 chars），其余参数一律原样、不截断 ——
    「到底有没有带 -C / -a」必须能在日志里一眼看到，而不是靠猜。
    """
    cmd_tokens = ["{prompt}" if a == prompt else str(a) for a in argv]
    cmd_line = " ".join(cmd_tokens)
    if LOG_BODY != "off":
        info("agent", "命令", cmd=cmd_line, cwd=cwd or "(未指定)",
             agent_type=agent_type or "-", chars=len(prompt or ""))
    if not cwd:
        warn("agent", "这条任务没指定工作目录，iCode 会在服务进程当前目录执行",
             hint="在规则里填 cwd，程序会同时作为 -C 传给 iCode", cmd=cmd_line)
    if LOG_BODY == "full" or get_level() == "debug":
        debug("agent", "请求正文\n" + _block(prompt))


def response_path(job_id: str) -> Path:
    """完整响应落盘处：日志被截断/刷屏时，这里是全文。"""
    return home_dir() / "state" / "responses" / f"{job_id or 'adhoc'}.txt"


def console_path(job_id: str) -> Path:
    """进程终端日志：执行详情页实时读这里，看到当前 iCode 进程的输出。"""
    return home_dir() / "state" / "console" / f"{job_id or 'adhoc'}.log"


def save_response(job_id: str, output: str, stderr: str = "") -> str:
    """把原始响应写文件，返回路径（失败返回空串，不影响任务）。"""
    if not job_id:
        return ""
    try:
        path = response_path(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = output or ""
        if stderr and stderr.strip() != (output or "").strip():
            body += "\n\n--- stderr ---\n" + stderr
        path.write_text(body, encoding="utf-8")
        return str(path)
    except OSError as e:
        warn("agent", "响应落盘失败", job=job_id, err=str(e))
        return ""


def log_response(output: str, stderr: str = "", job_id: str = "") -> None:
    """把 Agent 这一轮的完整响应打到日志（关键：用户/排障者要看到 Agent 到底说了什么）。"""
    path = save_response(job_id, output, stderr)
    if LOG_BODY == "off":
        return
    chars = len(output or "")
    info("agent", "响应", chars=chars, stderr_chars=len(stderr or ""),
         file=path or "-", preview=_preview(output, 120))
    if LOG_BODY == "full" or get_level() == "debug":
        body = output or ""
        clipped = ""
        if LOG_TEXT_LIMIT > 0 and len(body) > LOG_TEXT_LIMIT:
            clipped = (f"\n    …（正文 {len(body)} 字符，日志只显示前 {LOG_TEXT_LIMIT}；"
                       f"全文见 {path or 'state/responses/'}）")
            body = body[:LOG_TEXT_LIMIT]
        info("agent", "响应正文↓\n" + _block(body) + clipped)
        if stderr and stderr.strip() != (output or "").strip():
            info("agent", "stderr↓\n" + _block(stderr))


def receipt_path(job_id: str) -> Path:
    """每轮任务一个独立回执文件：Agent 写文件比在长文本里拼块更不容易丢。"""
    return home_dir() / "state" / "receipts" / f"{job_id}.json"


def _loads_loose(text: str) -> dict | None:
    """宽容解析：允许 Agent 把 JSON 用 ```json 包起来（但只接受对象）。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            raw = "\n".join(lines[1:-1]).strip()
            if raw.lower().startswith("json"):
                raw = raw[4:].lstrip()
    data = json.loads(raw)
    return data if isinstance(data, dict) else None


def read_receipt_file(path: Path | None) -> dict | None:
    """读回执文件。不存在 = None（走代码块兜底）；存在但坏了 = 告警 + None。"""
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        warn("agent", "回执文件读不出来（忽略，改用代码块）", path=str(path))
        return None
    try:
        data = _loads_loose(text)
    except (json.JSONDecodeError, ValueError) as e:
        warn("agent", "回执文件不是合法 JSON（忽略，改用代码块）",
             path=str(path), error=str(e))
        return None
    if data is None:
        warn("agent", "回执文件不是 JSON 对象（忽略，改用代码块）", path=str(path))
    return data


def repair_receipt(agent_cfg: dict, output: str, cwd: str, env: dict,
                   agent_type: str, timeout: int) -> dict | None:
    """格式修复轮：只把已有结论转成协议块，不重新执行任务。失败返回 None。"""
    body = (output or "")[-4000:]
    argv = resolve_argv(agent_cfg, REPAIR_PROMPT.replace("{body}", body),
                        agent_type=agent_type, cwd=cwd)
    try:
        proc = subprocess.run(argv, cwd=cwd or None, env=env,
                              capture_output=True,
                              encoding="utf-8", errors="replace",
                              # 格式修复也是真跑一次 Agent：慢 CLI 给 180 秒不够，按任务超时但至少 600
                              timeout=min(max(600, timeout), 3600))
    except Exception as e:
        warn("agent", "格式修复轮没能启动", error=str(e))
        return None
    text = clean(proc.stdout) if (proc.stdout or "").strip() else clean(proc.stderr)
    _, block = split_protocol_block(text)
    return block


class CommandAgentError(Exception):
    pass


class AgentCancelled(Exception):
    """用户在执行记录里点了「停止」。

    ``confirmed=False`` 表示停止信号已经发出，但没能确认整个进程组退出；
    调用方不能把它当成“已停止”来报，必须把 detail 一起留下。
    """

    def __init__(self, message: str = "用户手动停止", confirmed: bool = True,
                 detail: str = "", pid: int = 0, pgid: int = 0):
        super().__init__(message)
        self.confirmed = bool(confirmed)
        self.detail = str(detail or "")
        self.pid = int(pid or 0)
        self.pgid = int(pgid or 0)


def _group_alive(pgid: int) -> bool:
    """进程组里是否还有活进程（共享 platform 的 /proc 扫描，忽略僵尸）。"""
    if os.name != "posix" or not pgid:
        return False
    from .platform import group_alive
    return group_alive(int(pgid))


def _pid_matches(pid: int, started: int) -> bool:
    """PID 还是启动时那个进程吗。启动时刻对不上说明 PID 已被复用，绝不能发信号。"""
    if not pid or not started:
        return True
    actual = pid_start(pid)
    if actual is None:
        return True          # 组长已经不在，但组里可能还有原来的子进程
    return abs(int(actual) - int(started)) <= 1


def _terminate(proc, grace: float = 2.0, pid_started: int = 0) -> tuple[bool, str]:
    """先礼后兵，并**确认整个进程组真的退出**。

    POSIX 下 agent 跑在独立进程组里，只杀领先进程会让 iCode 自己拉起的
    子进程变成孤儿继续跑。这里按进程组发信号，发完再查一遍：
    组里还有进程就返回 ``(False, 原因)``，调用方不得写“已停止”。

    ``pid_started`` 是启动时记录的组长启动时刻。发信号前（以及强杀前）都会
    核对 PID 还是不是同一个进程，防止组长退出后 PID/进程组 ID 被系统复用，
    把信号打到别人新开的进程组上。
    """
    pid = int(getattr(proc, "pid", 0) or 0)
    pgid = pid
    if os.name == "posix" and pid:
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = pid
    if not _pid_matches(pid, pid_started):
        return False, f"PID {pid} 已被复用，未发送任何信号"
    if proc.poll() is not None and not _group_alive(pgid):
        return True, "进程已提前退出"

    # 1) 温和终止：POSIX 按进程组，Windows 连子进程一起 taskkill
    sent_term = False
    if os.name == "posix":
        if pid:
            try:
                os.killpg(pgid, signal.SIGTERM)
                sent_term = True
            except ProcessLookupError:
                pass
            except (PermissionError, OSError):
                try:
                    proc.terminate()
                    sent_term = True
                except OSError:
                    pass
    else:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T"],
                           capture_output=True, timeout=5)
            sent_term = True
        except Exception:
            try:
                proc.terminate()
                sent_term = True
            except OSError:
                pass

    # 2) 等一段宽限期；组长退出不等于组里没别人，所以还要查组
    end = time.time() + max(0.2, float(grace))
    while time.time() < end:
        if proc.poll() is not None and not _group_alive(pgid):
            return True, "SIGTERM 后已退出"
        time.sleep(0.1)

    # 3) 还不退就强杀整个组；强杀前再核对一次，防止宽限期里 PID 被复用
    if not _pid_matches(pid, pid_started):
        return False, f"PID {pid} 已被复用，未发送 SIGKILL"
    sent_kill = False
    if os.name == "posix":
        if pid:
            try:
                os.killpg(pgid, signal.SIGKILL)
                sent_kill = True
            except ProcessLookupError:
                pass
            except (PermissionError, OSError):
                try:
                    proc.kill()
                    sent_kill = True
                except OSError:
                    pass
    else:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=5)
            sent_kill = True
        except Exception:
            try:
                proc.kill()
                sent_kill = True
            except OSError:
                pass
    try:
        proc.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        pass

    # 4) 强杀后再确认一次，给内核一点回收时间
    end = time.time() + 1.5
    while time.time() < end:
        if proc.poll() is not None and not _group_alive(pgid):
            return True, "SIGKILL 后已退出"
        time.sleep(0.1)
    still_pid = pid if proc.poll() is None else 0
    still_group = _group_alive(pgid)
    if still_pid or still_group:
        bits = []
        if still_pid:
            bits.append(f"pid {pid} 仍存活")
        if still_group:
            bits.append(f"进程组 {pgid} 仍有进程")
        if not sent_term and not sent_kill:
            bits.append("终止信号未能发出")
        return False, "；".join(bits) or "无法确认进程状态"
    return True, "已确认退出"


def _drain(proc) -> tuple[str, str]:
    """进程已被终止后，把管道里剩下的输出收干净（收不到就当空）。"""
    try:
        out, err = proc.communicate(timeout=5)
    except (subprocess.TimeoutExpired, ValueError):
        return "", ""
    return out or "", err or ""


_WIN_JOB: object | None = None
_WIN_JOB_LOCK = threading.Lock()


def _win_job() -> object | None:
    """Windows：拿一个「父进程句柄一关，子进程全杀」的 Job 对象。

    以前只在取消时用 taskkill /T 收子进程；但服务被强杀（Stop-Process -Force、
    进程崩溃）时没有任何人跑 taskkill，Agent 子进程会变成孤儿继续往共享工作
    副本里写文件。这里给 Job 设 KILL_ON_JOB_CLOSE：父进程一消失，内核直接
    把这批子进程一起收掉。
    """
    global _WIN_JOB
    if os.name != "nt":
        return None
    if _WIN_JOB is not None:
        return _WIN_JOB or None
    with _WIN_JOB_LOCK:
        if _WIN_JOB is not None:
            return _WIN_JOB or None
        try:
            import ctypes

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                            ("WriteOperationCount", ctypes.c_ulonglong),
                            ("OtherOperationCount", ctypes.c_ulonglong),
                            ("ReadTransferCount", ctypes.c_ulonglong),
                            ("WriteTransferCount", ctypes.c_ulonglong),
                            ("OtherTransferCount", ctypes.c_ulonglong)]

            class _BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                            ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", ctypes.c_ulong),
                            ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t),
                            ("ActiveProcessLimit", ctypes.c_ulong),
                            ("Affinity", ctypes.c_size_t),
                            ("PriorityClass", ctypes.c_ulong),
                            ("SchedulingClass", ctypes.c_ulong)]

            class _EXT(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", _BASIC),
                            ("IoInfo", _IO_COUNTERS),
                            ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            job = k32.CreateJobObjectW(None, None)
            if not job:
                raise OSError("CreateJobObject 失败")
            info_ext = _EXT()
            info_ext.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info_ext),
                                               ctypes.sizeof(info_ext)):
                raise OSError("SetInformationJobObject 失败")
            _WIN_JOB = job
        except Exception as exc:  # noqa: BLE001 - 拿不到 Job 不算致命，退回普通跑法
            debug("agent", "Job 对象不可用，子进程不做托管", error=str(exc)[:200])
            _WIN_JOB = 0
    return _WIN_JOB or None


def _win_job_assign(pid: int) -> bool:
    """把刚起的子进程挂进 Job；失败就返回 False（不影响这一轮怎么跑）。"""
    if os.name != "nt" or not pid:
        return False
    job = _win_job()
    if not job:
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # PROCESS_SET_QUOTA(0x0100) | PROCESS_TERMINATE(0x0001)
        handle = k32.OpenProcess(0x0100 | 0x0001, False, int(pid))
        if not handle:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(job, handle))
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


def _popen_run(argv, cwd, env, limit: int, cancel: threading.Event | None = None,
               job_id: str = "", console: Path | None = None,
               display_command: str = "", on_process=None,
               on_line=None) -> subprocess.CompletedProcess:
    """像 subprocess.run 一样跑完并返回输出，但中途能被 cancel 打断。

    stdout/stderr 由两个读线程逐行收走：一边累积最终响应，一边实时写入
    state/console/<job>.log 给执行详情页看。这样「停止」既能终止整个进程组，
    页面也能看到 iCode 当前打到哪一行，而不是等跑完才一次性出现。
    """
    popen_kwargs = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        **popen_kwargs)
    t0 = time.time()
    deadline = t0 + limit
    pid = int(proc.pid or 0)
    if os.name == "nt" and pid:
        # 挂进「父死子亡」的 Job：服务被强杀时这条 Agent 不会留下来继续改仓库
        _win_job_assign(pid)
    pgid = pid
    pid_started = int(pid_start(pid) or 0)
    if os.name == "posix":
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = pid
    if on_process is not None:
        try:
            on_process(pid, pgid)
        except Exception:
            pass
    out_buf: list[str] = []
    err_buf: list[str] = []
    logfh = None
    write_lock = threading.Lock()
    if console is not None:
        try:
            console.parent.mkdir(parents=True, exist_ok=True)
            logfh = console.open("w", encoding="utf-8", buffering=1)
            cmd = display_command or " ".join(
                "{prompt}" if len(str(a)) > 200 else str(a) for a in argv)
            logfh.write(f"$ {cmd}\n")
            logfh.write(f"# cwd: {cwd or '(服务进程当前目录)'}\n")
            logfh.write(f"# 启动: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        except OSError:
            logfh = None

    def pump(stream, buf: list[str], label: str = ""):
        try:
            for line in iter(stream.readline, ""):
                buf.append(line)
                # 对话页要「边跑边看」：每来一行就回调一次，调用方自己决定怎么推给前端
                if on_line is not None and not label:
                    try:
                        text = str(line).rstrip("\n")
                        if text.strip():
                            on_line(text)
                    except Exception:
                        pass
                if logfh is not None:
                    try:
                        with write_lock:
                            logfh.write((label + clean(line)) if label else clean(line))
                            logfh.flush()
                    except OSError:
                        pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    readers = [
        threading.Thread(target=pump, args=(proc.stdout, out_buf), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, err_buf, "[stderr] "), daemon=True),
    ]
    for t in readers:
        t.start()

    cancelled = False
    timed_out = False
    stop_confirmed = True
    stop_detail = ""
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            cancelled = True
            stop_confirmed, stop_detail = _terminate(
                proc, pid_started=pid_started)
            break
        if time.time() >= deadline:
            timed_out = True
            _terminate(proc, pid_started=pid_started)
            break
        time.sleep(0.2)
    for t in readers:
        t.join(timeout=3)
    out = "".join(out_buf)
    err = "".join(err_buf)
    code = proc.returncode
    took = time.time() - t0
    if logfh is not None:
        try:
            if cancelled:
                state = "已停止" if stop_confirmed else "停止未确认"
                why = stop_detail or "用户手动停止"
                end_line = f"\n[{state} · {why} · {took:.1f}s]\n"
            elif timed_out:
                end_line = f"\n[超时 · >{limit}s · {took:.1f}s]\n"
            else:
                end_line = f"\n[退出码 {code} · {took:.1f}s]\n"
            with write_lock:
                logfh.write(end_line)
                logfh.flush()
            logfh.close()
        except OSError:
            pass
    if cancelled:
        if stop_confirmed:
            info("agent", "Agent 已停止并确认退出", job=job_id or "-",
                 exe=argv[0], ran=f"{took:.1f}s", detail=stop_detail)
            raise AgentCancelled(f"用户手动停止（已跑 {took:.1f}s，已确认进程退出）",
                                 confirmed=True, detail=stop_detail,
                                 pid=pid, pgid=pgid) from None
        error("agent", "Agent 停止未确认", job=job_id or "-",
              exe=argv[0], ran=f"{took:.1f}s", detail=stop_detail)
        raise AgentCancelled(
            f"用户手动停止（已跑 {took:.1f}s，但未确认进程退出：{stop_detail}）",
            confirmed=False, detail=stop_detail, pid=pid, pgid=pgid) from None
    if timed_out:
        raise subprocess.TimeoutExpired(argv, limit, output=out, stderr=err)
    return subprocess.CompletedProcess(argv, code, out, err)


def build_argv(command: list, prompt: str, agent_type: str = "", cwd: str = "") -> list:
    """把模板命令展开成真实 argv。

    占位符：
      {prompt} 提示词全文
      {agent}  iCode 角色（Code/Explore/General/QA）
      {cwd}    工作目录（iCode 是 -C，OpenCode 是 --dir）
    cwd 为空时，把 `-C {cwd}` / `--dir {cwd}` 这一对整体去掉，而不是留个空参数。
    """
    cmd = [str(a) for a in command]
    if not cwd:
        cleaned, i = [], 0
        while i < len(cmd):
            if cmd[i] in ("-C", "--cwd", "--dir") and i + 1 < len(cmd) and cmd[i + 1] == "{cwd}":
                i += 2
                continue
            if cmd[i] == "{cwd}":
                i += 1
                continue
            cleaned.append(cmd[i])
            i += 1
        cmd = cleaned
    has_prompt = "{prompt}" in cmd
    argv = [a.replace("{prompt}", prompt)
             .replace("{agent}", agent_type or "Code")
             .replace("{cwd}", cwd) for a in cmd]
    if not has_prompt:
        argv = argv + [prompt]
    return argv


def _write_icode_prompt(prompt: str, cwd: str) -> str:
    """把长提示词落成文件，供 iCode 用 -t 读取。

    实测：同样的 5k 字提示词，内联作为 argv 传给 iCode 时模型只输出
    “请执行这条命令”式的文本、不真正调用工具；用 -t 读文件则能正常执行。
    """
    digest = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]
    bases = [Path(cwd)] if cwd else []
    bases.append(Path(tempfile.gettempdir()))
    last_error = None
    for base in bases:
        try:
            d = base / ".autoloop" / "icode-prompts"
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"{digest}.txt"
            p.write_text(prompt, encoding="utf-8")
            return str(p)
        except OSError as exc:
            last_error = exc
    raise last_error


def _looks_like_python_script(path: str) -> bool:
    """Windows 上识别不能直接 CreateProcess 的 Python 脚本。"""
    p = Path(path)
    if p.suffix.lower() in (".exe", ".com", ".bat", ".cmd"):
        return False
    if p.suffix.lower() == ".py":
        return True
    try:
        with p.open("rb") as f:
            head = f.read(80)
    except OSError:
        return False
    return head.startswith(b"#!") and b"python" in head.lower()


def resolve_argv(agent_cfg: dict, prompt: str, agent_type: str = "", cwd: str = "",
                 session_id: str = "", json_output: bool = False) -> list:
    """按配置决定怎么调 Agent：内置 iCode 模板，或用户自定义的 command 数组。"""
    cfg = agent_cfg or {}
    use = str(cfg.get("use") or "command").lower()
    adapter = adapter_registry.normalise(cfg.get("adapter") or use)
    if use == "icode" or adapter == "icode":
        at = (normalize_icode_agent(agent_type)
              or normalize_icode_agent(cfg.get("agent"))
              or "Code")
        binary = cfg.get("binary") or "icode"
        if isinstance(binary, list) and binary:
            # 允许 binary 写数组：Windows 测试/包装脚本可以用 [python, script.py]，
            # 不必为一个假 icode 生成 .exe
            argv = [str(x) for x in binary] + ["run"]
        elif os.name == "nt" and isinstance(binary, str) and _looks_like_python_script(binary):
            # Windows 不能直接 CreateProcess 一个 .py / 带 python shebang 的脚本；
            # 用当前解释器跑，让测试和本地脚本不必编译成 exe
            argv = [sys.executable, binary, "run"]
        else:
            argv = [str(binary), "run"]
        if cfg.get("prompt_via_file"):
            argv += ["-t", _write_icode_prompt(prompt, cwd)]
        else:
            argv += [prompt]
        argv += ["-a", at]
        if session_id:
            argv += ["-s", session_id]   # 恢复已有 iCode 会话，保持多轮上下文
        if cwd:
            argv += ["-C", cwd]          # iCode 的工作目录
        if json_output:
            argv.append("--json")        # 需要回读 session_id 时用 JSON 输出
        if cfg.get("quiet", True):
            argv.append("-q")            # 不打印进度条，否则输出里全是刷屏
        argv += [str(x) for x in (cfg.get("extra") or [])]
        return argv
    command = command_of(cfg)
    at = normalize_icode_agent(agent_type) or normalize_icode_agent(cfg.get("agent"))
    argv = build_argv(command, prompt, agent_type=at, cwd=cwd)
    if (session_id or json_output) and adapter in _SESSION_FLAGS:
        argv = _inject_session_flags(argv, adapter, session_id, json_output)
    return argv


# 各家 CLI 的会话参数不一样，这里按适配器登记：子命令后面插哪几个 flag。
# OpenCode：--session <id>（有就续、没有就建），--format json 打印 JSONL（每行带 sessionID）。
_SESSION_FLAGS = {
    "opencode": {"session": ["--session", None], "json": ["--format", "json"]},
}


def _inject_session_flags(argv: list, adapter: str, session_id: str,
                          json_output: bool) -> list:
    """把会话/结构化输出参数插到子命令（run）后面，位置不对 CLI 会当成提示词。"""
    spec = _SESSION_FLAGS.get(adapter) or {}
    extra: list = []
    if session_id and spec.get("session"):
        flag, _ = spec["session"]
        extra += [flag, session_id]
    if json_output and spec.get("json"):
        extra += list(spec["json"])
    if not extra:
        return argv
    argv = list(argv)
    # 子命令一般是 argv[1]（opencode run …）；带包装脚本时往后找第一个裸词
    at = 1
    for i, a in enumerate(argv[:3]):
        if str(a) in ("run", "exec", "chat"):
            at = i + 1
            break
    return argv[:at] + extra + argv[at:]


def _split_session_output(output: str, adapter: str = "") -> tuple[str, str]:
    """把 --json / --format json 的输出拆成「正文」和「会话 id」。

    iCode：一个 JSON 对象 `{"session_id": "...", "result": "..."}`。
    OpenCode：JSONL，每行一个事件，`sessionID` 在行上、正文在 `part.type=="text"`。
    认不出来就原样返回，绝不让解析把 Agent 的回答吞掉。
    """
    text = str(output or "")
    if not text.strip():
        return text, ""
    # OpenCode：一行一个 JSON 事件
    if adapter == "opencode" or text.lstrip().startswith('{"type"'):
        sid = ""
        chunks: list[str] = []
        lines = [ln for ln in text.splitlines() if ln.strip()]
        parsed = 0
        for ln in lines:
            s = ln.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except (ValueError, TypeError):
                continue
            if not isinstance(ev, dict):
                continue
            parsed += 1
            sid = str(ev.get("sessionID") or ev.get("session_id") or sid or "")
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            if str(ev.get("type") or part.get("type") or "") == "text":
                piece = str(part.get("text") or ev.get("text") or "")
                if piece:
                    chunks.append(piece)
        if parsed and chunks:
            return "\n".join(chunks).strip(), sid
        if parsed:
            # 只拿到了事件、没拿到正文（例如这一轮全是工具调用）：别把 JSONL 当回答
            return "", sid
        return text, ""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return text, ""
    if isinstance(payload, dict) and ("result" in payload or "session_id" in payload):
        sid = str(payload.get("session_id") or "").strip()
        result_text = payload.get("result")
        return str(result_text if result_text is not None
                   else (payload.get("error") or "")), sid
    return text, ""


def _with_global_memory(prompt: str) -> str:
    """把系统参数里挂的全局记忆 md 拼到提示词尾部。

    会话、自动化任务、工单、目标全都从 run_agent 出去，挂在这一处就都带上了，
    不用每处调用方各拼一遍。读不到 / 没挂就原样返回，绝不因为记忆拖挂任务。
    会话那边自己拼过（要算上本会话独有的 md），传 with_memory=False 免得重复。
    """
    try:
        from .factory import memory as _memory
        lines = _memory.files_lines("")
    except Exception:
        return prompt
    if not lines:
        return prompt
    block = "\n".join(lines)
    return f"{prompt}\n\n{block}" if prompt else block


def run_agent(agent_cfg: dict, prompt: str, cwd: str = "",
              extra_env: dict | None = None, timeout: int = DEFAULT_AGENT_TIMEOUT,
              job_id: str = "", allow_repair: bool = True,
              agent_type: str = "",
              cancel: threading.Event | None = None,
              session_id: str = "", capture_session: bool = False,
              on_process=None, on_line=None,
              with_memory: bool = True) -> Receipt:
    """调一次 Agent，并把「请求 / 响应」记进审计。

    真正的实现在 `_run_agent`：这一层只做两件事——计时、落一条审计。放在这里
    而不是各个调用方，是因为调 Agent 的入口有五六个（会话、工单、自动化任务、
    规则助手……），每个都记一遍必然漏，而且只有这一层能同时看到提示词和回执。
    """
    t0 = time.time()
    # 审计里要写清「谁在干」：opencode/icode 这类配置只有 adapter/use，没有 name 字段，
    # 只看 name 会全落成笼统的 "agent"，翻审计时分不出是哪家。
    _cfg = agent_cfg or {}
    agent = str(_cfg.get("adapter") or _cfg.get("name") or _cfg.get("use") or "agent")
    try:
        r = _run_agent(agent_cfg, prompt, cwd=cwd, extra_env=extra_env, timeout=timeout,
                       job_id=job_id, allow_repair=allow_repair, agent_type=agent_type,
                       cancel=cancel, session_id=session_id,
                       capture_session=capture_session, on_process=on_process,
                       on_line=on_line, with_memory=with_memory)
    except BaseException as exc:  # noqa: BLE001 - 先记账，再照原样抛出去
        from . import audit
        audit.record_agent(agent=agent, job=job_id, ok=False,
                           ms=int((time.time() - t0) * 1000),
                           prompt=prompt, reply="", cwd=cwd,
                           error=f"{type(exc).__name__}: {exc}")
        raise
    try:
        from . import audit
        audit.record_agent(agent=agent, job=job_id,
                           ok=bool(getattr(r, "ok", False)),
                           ms=int((time.time() - t0) * 1000),
                           prompt=prompt,
                           reply=str(getattr(r, "output", "") or
                                     getattr(r, "reply", "") or ""),
                           error=str(getattr(r, "error", "") or ""),
                           session=str(getattr(r, "session_id", "") or ""), cwd=cwd)
    except Exception:  # noqa: BLE001 - 审计不该影响一轮回答
        pass
    return r


def _run_agent(agent_cfg: dict, prompt: str, cwd: str = "",
              extra_env: dict | None = None, timeout: int = DEFAULT_AGENT_TIMEOUT,
              job_id: str = "", allow_repair: bool = True,
              agent_type: str = "",
              cancel: threading.Event | None = None,
              session_id: str = "", capture_session: bool = False,
              on_process=None, on_line=None,
              with_memory: bool = True) -> Receipt:
    """运行一次命令行 Agent，返回回执。

    结构化结果有三条路：回执文件（最稳）→ 协议块 → 格式修复轮。
    session_id/capture_session 只对 iCode 生效：前者恢复已有会话，后者用 --json
    回读本轮实际 session_id（第一次对话没有 session_id 时由 Agent 自己创建）。
    with_memory=False 用于提示词里已经自己拼过记忆的调用方（会话）。
    """
    use = str((agent_cfg or {}).get("use") or "command").lower()
    adapter = adapter_registry.normalise((agent_cfg or {}).get("adapter") or use)
    if use != "icode" and adapter != "icode" and not command_of(agent_cfg):
        raise CommandAgentError(
            'agent 配置缺少 command（检查 config.json 的 agents.<名>.command 是否为数组；'
            '用华为 iCode 可以直接写 "use": "icode"；标准适配器写 "adapter": "claude-code"）')
    # 环境说明放最前面：模型每轮都会先读开头，才不会自己另建 venv 或写死系统 python 路径
    # plainPrompt 的 Agent（比如只管理解一句话的对话 Agent）不需要这段，否则它会把这句当任务
    note = "" if agent_cfg.get("plainPrompt") else _venv.prompt_note()
    if note and note not in (prompt or ""):
        prompt = (note + "\n\n" + prompt) if prompt else note
    if with_memory:
        prompt = _with_global_memory(prompt)
    # 最后一道闸：不管哪个调用方拼的提示词，超过「上下文大小 × 压缩阈值」就先收一收，
    # 否则多轮交互（尤其带一堆历史/产物）会把窗口顶爆，Agent 直接报超长或答非所问。
    from . import context_budget
    prompt = context_budget.compress(prompt)
    argv = resolve_argv(agent_cfg, prompt, agent_type=agent_type, cwd=cwd,
                        session_id=session_id, json_output=capture_session)
    # 配置里的 timeout 是上限，但调用方明确要更短就该更短：对话这种一问一答
    # 以前会被 agents.*.timeout=3600 顶成等一小时，人早走了进程还挂着。
    limit = int(agent_cfg.get("timeout", timeout) or timeout)
    limit = max(10, min(limit, int(timeout or limit)))
    env = dict(os.environ)
    env.setdefault("AGENT_AUTOLOOP", "1")
    # 配置了 pythonVenv 时，Agent 进程里的 python / python3 都指向它；
    # 路径坏了只告警（不因为一个配置失误卡死所有任务），检查点那边会直接报错。
    env, venv_error = _venv.env(env)
    if venv_error:
        warn("agent", "虚拟环境不可用，本轮改用系统 python", venv=_venv.configured(), error=venv_error)
    for k, v in (extra_env or {}).items():
        env[k] = str(v)

    rfile: Path | None = None
    if job_id:
        rfile = receipt_path(job_id)
        try:
            rfile.parent.mkdir(parents=True, exist_ok=True)
            rfile.unlink()
        except OSError:
            pass
        env["AGENT_AUTOLOOP_RECEIPT"] = str(rfile)

    debug("agent", "启动", exe=argv[0], args=len(argv), cwd=cwd or ".", timeout=limit)
    log_request(prompt, argv, cwd=cwd, agent_type=agent_type)

    try:
        # 显式 UTF-8：Windows 默认按 cp936 解，iCode/CLI 吐 UTF-8 会直接抛
        # UnicodeDecodeError 或整段乱码。真乱码了还有 decode() 里的 GBK 回退。
        proc = _popen_run(
            argv, cwd or None, env, limit, cancel=cancel, job_id=job_id,
            console=console_path(job_id) if job_id else None,
            display_command=" ".join(
                "{prompt}" if a == prompt else str(a) for a in argv),
            on_process=on_process, on_line=on_line)
    except FileNotFoundError as e:
        error("agent", "可执行文件不存在", exe=argv[0], cwd=cwd or ".")
        raise CommandAgentError(
            f"找不到可执行文件 {argv[0]}（PATH={env.get('PATH', '')[:120]}…）"
            "，请确认 iCode/agent 命令在 PATH 中，或在 config.json 里写绝对路径") from e
    except NotImplementedError as e:  # cwd 不是目录时会走到这里
        error("agent", "工作目录无效", cwd=cwd)
        raise CommandAgentError(
            f"工作目录无效或不可进入: {cwd!r}（规则里的 cwd 必须是存在的绝对路径）") from e
    except OSError as e:
        error("agent", "Agent 启动失败", exe=argv[0], err=str(e))
        raise CommandAgentError(
            f"Agent 启动失败（{argv[0]}）：{e}。常见原因：无执行权限、cwd 不存在、"
            "命令不是可执行文件") from e
    except subprocess.TimeoutExpired as e:
        out = clean(e.stdout if isinstance(e.stdout, str) else "")
        err = clean(e.stderr if isinstance(e.stderr, str) else "")
        err_tail = tail(err)
        error("agent", "执行超时", timeout=limit, output_tail=tail(out, lines=6),
              stderr=err_tail)
        log_response(out or "", err, job_id=job_id)
        r = build_receipt("", out or "", exit_ok=False)
        r.output = (out or "")[:LOG_TEXT_LIMIT]
        r.error = (f"Agent 超时（>{limit}s）。原因通常是任务太重或 iCode 卡住；"
                   f"可调大 agents.icode.timeout，或把提示词拆小。"
                   + (f" 超时前 stderr: {err_tail}" if err_tail else ""))
        return r

    output = clean(proc.stdout).strip()
    captured_session = ""
    if capture_session and output:
        # 两家 CLI 的 JSON 形状不同（iCode 一个对象、OpenCode 一行一条），
        # 在这一个函数里把「会话 id」和「真正要说的话」拆出来，后面逻辑全不用改。
        output, captured_session = _split_session_output(output, adapter)
        if captured_session:
            debug("agent", "会话已回读", session=captured_session, adapter=adapter or "icode")
    err_text = clean(proc.stderr).strip()
    if not output and err_text:
        output = err_text
    log_response(output, err_text, job_id=job_id)

    ok = proc.returncode == 0
    # 结构化回执：文件优先（Agent 写文件最不可能被截断）→ 代码块 → 修复轮
    file_data = read_receipt_file(rfile) if rfile else None
    if file_data is not None:
        reply = split_protocol_block(output)[0].strip() or output
        r = receipt_from_dict(file_data, reply, ok=ok)
        r.source = "file"
        debug("agent", "回执来自文件", path=str(rfile))
    else:
        r = build_receipt("", output, exit_ok=ok)

    if not ok:
        err_tail = tail(err_text)
        error("agent", "退出码非零", code=proc.returncode, exe=argv[0], stderr=err_tail)
        r.error = (f"Agent 退出码 {proc.returncode}"
                   + (f"；stderr: {err_tail}" if err_tail else "；stderr 为空（Agent 可能没跑起来就退出）"))
    elif not output:
        warn("agent", "Agent 没有输出", exe=argv[0])
    else:
        debug("agent", "完成", code=proc.returncode, bytes=len(output))

    r.output = output[:LOG_TEXT_LIMIT]
    r.session_id = captured_session

    if r.ok and r.source == "none" and allow_repair and output:
        block = repair_receipt(agent_cfg, output, cwd, env, agent_type, limit)
        if block is not None:
            merged = receipt_from_dict(block, r.reply, ok=True)
            merged.job_id = r.job_id
            merged.source = "repair"
            merged.session_id = captured_session
            info("agent", "格式修复轮成功（原回复没有协议块）", job=job_id)
            merged.output = output[:LOG_TEXT_LIMIT]
            r = merged
        else:
            warn("agent", "格式修复轮仍失败，本轮没有结构化回执", job=job_id)
    return r


# ---------------- 让 Agent 帮着写「定时任务的提示词」 ----------------
# 只做一次纯文本调用：不建任务、不写执行记录、不跑回执校验（回执是任务产物的约定，
# 这里要的就是一段能贴进规则里的中文）。写进日志的也只有命令和输出的摘要。

DRAFT_PROMPT = """你是 agent-autoloop 的规则助手。用户要在管理台里新建一条定时任务，\
请你替他写这条任务里「提示词」这一栏（它到点会作为一次性任务交给命令行 Agent 执行）。

用户的原话需求：
{ask}
{context}
写提示词的要求：
- 中文，直接是给执行 Agent 的祈使句，不要出现「你是助手」这类角色介绍；
- 说清要做什么、看哪里（目录/文件/命令）、产出什么（结论、清单、报告、要不要发卡片问人）；
- 有判断标准就写出来（例如「发现 ERROR 才发卡片，正常就回一句已检查」）；
- 控制在 200 字以内，只用一段话或几条短句；
- 只输出提示词正文：不要解释、不要复述需求、不要加引号、不要代码块、不要「提示词：」这样的前缀。"""


MERGE_PROMPT = """你是 agent-autoloop 的规则助手。管理员要把一条自动化任务\
「现有提示词」与拍板反馈/临时口令用户补充的建议合并成一份新的提示词。\
新提示词会替换规则里原来的提示词，下一次执行生效。

规则名：{name}

现有提示词：
<<<
{current}
>>>

需要吸收的反馈：
{feedback}

合并要求：
- 保留现有提示词里仍然有效的要求、占位符（如 {object} / {type} / {changed} / {data.字段名}）和输出方式；
- 把每条反馈中的新规则、计算口径、例外条件合并进去；反馈之间冲突时，以更具体、更可核对的写法为准；
- 不要编造原提示词和反馈里都没有的事实、目录、字段或系统；
- 中文，直接是给执行 Agent 的祈使句，不要角色介绍，不要解释合并过程；
- 只输出合并后的提示词正文：不要加引号、不要代码块、不要「提示词：」这样的前缀。"""


def build_draft_prompt(ask: str, context: dict | None = None) -> str:
    """把用户的一句人话包成「帮我写提示词」的请求。"""
    ctx = context or {}
    lines = []
    if ctx.get("name"):
        lines.append(f"- 规则名：{ctx['name']}")
    if ctx.get("cron"):
        lines.append(f"- 触发：「{ctx['cron']}」（cron 5 段）")
    if ctx.get("sources"):
        lines.append(f"- 触发：事件来源 {ctx['sources']}")
    if ctx.get("agentType"):
        lines.append(f"- 执行角色：{ctx['agentType']}")
    if ctx.get("cwd"):
        lines.append(f"- 工作目录：{ctx['cwd']}")
    block = ("\n这条规则的上下文：\n" + "\n".join(lines) + "\n") if lines else ""
    return DRAFT_PROMPT.replace("{ask}", str(ask or "").strip()).replace(
        "{context}", block)


def build_merge_prompt(name: str, current: str, suggestions: list[dict]) -> str:
    """把现有提示词与若干条建议包成一次「整合提示词」的 Agent 请求。"""
    blocks = []
    for i, s in enumerate(suggestions or [], 1):
        issue = str(s.get("issue") or "").strip()
        text = str(s.get("optimized") or s.get("suggestion") or s.get("text") or "").strip()
        if not text:
            continue
        who = str(s.get("source") or s.get("by") or "拍板反馈").strip()
        line = f"{i}. 来源：{who}"
        if issue:
            line += f"；问题：{issue}"
        line += f"\n   建议：{text}"
        blocks.append(line)
    body = "\n".join(blocks) if blocks else "（没有可整合的建议，只按当前提示词整理）"
    return (MERGE_PROMPT.replace("{name}", str(name or "").strip())
            .replace("{current}", str(current or "").strip())
            .replace("{feedback}", body))


def _unwrap_draft(text: str) -> str:
    """去掉 Agent 爱加的引号/代码块/前缀，只留正文。"""
    out = clean(text or "").strip()
    for fence in ("```md", "```markdown", "```text", "```"):
        if out.startswith(fence):
            out = out[len(fence):]
        if out.endswith("```"):
            out = out[:-3]
    out = out.strip()
    for prefix in ("提示词：", "提示词:", "Prompt:", "prompt:"):
        if out.startswith(prefix):
            out = out[len(prefix):].strip()
    for lq, rq in (("「", "」"), ("“", "”"), ('"', '"'), ("'", "'")):
        if len(out) > 2 and out.startswith(lq) and out.endswith(rq):
            out = out[1:-1].strip()
    return out.strip()


def _run_prompt_once(agent_cfg: dict, prompt: str, cwd: str = "",
                     agent_type: str = "", timeout: int = 180,
                     label: str = "写提示词") -> str:
    """跑一次纯文本 Agent 调用：不建任务、不写执行记录、不做回执校验。"""
    cfg = agent_cfg or {}
    use = str(cfg.get("use") or "command").lower()
    adapter = adapter_registry.normalise(cfg.get("adapter") or use)
    if use != "icode" and adapter != "icode" and not command_of(cfg):
        raise CommandAgentError(
            'config.json 里还没有可用的 agent：给 agents 配 "use": "icode"、'
            '"adapter": "claude-code" / "codex" / "opencode"，或配一个 command 数组')
    try:
        limit = max(10, min(int(cfg.get("timeout", timeout) or timeout), timeout))
    except (TypeError, ValueError):
        limit = timeout
    argv = resolve_argv(cfg, prompt, agent_type=agent_type, cwd=cwd)
    env = dict(os.environ)
    env.setdefault("AGENT_AUTOLOOP", "1")
    env, venv_error = _venv.env(env)
    if venv_error:
        warn("agent", "虚拟环境不可用，本轮改用系统 python", error=venv_error)
    debug("agent", label, exe=argv[0], cwd=cwd or ".", timeout=limit)
    try:
        proc = _popen_run(argv, cwd or None, env, limit, job_id="")
    except FileNotFoundError as e:
        raise CommandAgentError(
            f"找不到可执行文件 {argv[0]}：iCode 不在 PATH 里？可在 config.json 里写绝对路径") from e
    except NotImplementedError as e:
        raise CommandAgentError(f"工作目录无效: {cwd!r}") from e
    except OSError as e:
        raise CommandAgentError(f"Agent 启动失败（{argv[0]}）：{e}") from e
    out = clean(proc.stdout).strip()
    err = clean(proc.stderr).strip()
    if not out and err:
        out = err
    info("agent", label + "完成", chars=len(out), rc=proc.returncode)
    if proc.returncode != 0 and not _unwrap_draft(out):
        raise CommandAgentError(
            f"Agent 退出码 {proc.returncode}" + (f"：{tail(err)}" if err.strip() else ""))
    result = _unwrap_draft(out)
    if not result:
        raise CommandAgentError("Agent 没输出内容，换个说法再试")
    return result[:4000]


def draft_prompt(agent_cfg: dict, ask: str, cwd: str = "", agent_type: str = "",
                 timeout: int = 180, context: dict | None = None) -> str:
    """调一次 Agent（iCode 就是 `icode run …`），拿回一段提示词正文。

    失败一律抛 ``CommandAgentError``，调用方转成 400 里能看懂的提示。
    """
    ask = str(ask or "").strip()
    if not ask:
        raise CommandAgentError("请先写一句「想让它做什么」")
    if len(ask) > 2000:
        raise CommandAgentError("描述太长了（上限 2000 字），删掉一些再试")
    return _run_prompt_once(agent_cfg, build_draft_prompt(ask, context), cwd=cwd,
                            agent_type=agent_type, timeout=timeout, label="写提示词")


def merge_prompt(agent_cfg: dict, name: str, current: str,
                 suggestions: list[dict], cwd: str = "", agent_type: str = "",
                 timeout: int = 180) -> str:
    """让 Agent 把现有规则提示词与建议合并成新提示词。"""
    current = str(current or "").strip()
    if not current:
        raise CommandAgentError("这条规则还没有提示词，先补一版再整合")
    if not suggestions:
        raise CommandAgentError("还没有可整合的提示词建议")
    prompt = build_merge_prompt(name, current, suggestions)
    if len(prompt) > 12000:
        raise CommandAgentError("建议内容太长（超过 12000 字），先少选几条再整合")
    return _run_prompt_once(agent_cfg, prompt, cwd=cwd, agent_type=agent_type,
                            timeout=timeout, label="整合提示词")


def command_of(agent_cfg: dict) -> list:
    """取 agent 命令数组；支持标准 adapter（claude-code / codex / opencode）。"""
    command = (agent_cfg or {}).get("command") or []
    if isinstance(command, str):
        raise CommandAgentError(
            f"agents.command 必须是数组，当前是字符串 {command!r}。"
            '示例：["icode", "run", "{prompt}", "-a", "Code", "-q"]')
    if command:
        return command
    # adapter 预设；icode 仍由 resolve_argv 的专用分支处理，这里不返回预设
    return adapter_registry.command_for(agent_cfg or {})
