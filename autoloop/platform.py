"""跨平台差异集中在这里（Windows / Linux 都要能跑）。

为什么单独抽一层：
- **Windows 上 `os.kill(pid, 0)` 会真的 TerminateProcess 把进程杀掉**，
  用它做「进程还在不在」的判断会把 hub 自己干掉。必须改用 OpenProcess。
- Windows 没有 /proc，进程启动时刻要用 Win32 `GetProcessTimes` 拿。
- 打开链接：Linux 用 xdg-open，Windows 用 `os.startfile`。
- 桌面通知：Linux 走 notify-send / D-Bus；Windows 用 PowerShell 气泡提示，
  气泡点了能直接打开链接（等价于 Linux 那个「打开页面」按钮）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

IS_WINDOWS = os.name == "nt"

# 服务可能被快捷方式 / 受限 shell 拉起，那种环境的 PATH 里常常没有 System32，
# 于是 tasklist / taskkill / netstat / powershell 全部「找不到文件」，
# 停止按钮就退化成「命令行取不到 → 不是我们的进程 → 拒绝停止」。
# 所以外部命令一律先按名字解析，取不到再按 System32 的固定路径兜底。
_SYSTEM_ROOT = Path(os.environ.get("SystemRoot") or os.environ.get("windir")
                    or r"C:\Windows")
_WIN_EXE_FALLBACK = {
    "powershell": ["System32/WindowsPowerShell/v1.0/powershell.exe"],
    "powershell.exe": ["System32/WindowsPowerShell/v1.0/powershell.exe"],
    "pwsh": ["System32/WindowsPowerShell/v1.0/pwsh.exe"],
    "pwsh.exe": ["System32/WindowsPowerShell/v1.0/pwsh.exe"],
    "cmd": ["System32/cmd.exe"],
    "cmd.exe": ["System32/cmd.exe"],
    "tasklist": ["System32/tasklist.exe"],
    "tasklist.exe": ["System32/tasklist.exe"],
    "taskkill": ["System32/taskkill.exe"],
    "taskkill.exe": ["System32/taskkill.exe"],
    "netstat": ["System32/netstat.exe"],
    "netstat.exe": ["System32/netstat.exe"],
    "wmic": ["System32/wbem/wmic.exe"],
    "wmic.exe": ["System32/wbem/wmic.exe"],
}


def _win_exe(name: str) -> str:
    """把 Windows 外部命令解析成可执行的真实路径（PATH 上没有就查 System32）。"""
    found = shutil.which(name)
    if found:
        return found
    for rel in _WIN_EXE_FALLBACK.get(str(name).lower(), []):
        p = _SYSTEM_ROOT / rel
        if p.is_file():
            return str(p)
    return name


def _win_argv(argv: list[str]) -> list[str]:
    """给 subprocess 用的 argv：只把第 0 位（可执行文件）换成解析后的路径。"""
    if not argv:
        return argv
    return [_win_exe(argv[0])] + [str(a) for a in argv[1:]]


# ---------------- 进程存活 ----------------
def pid_alive(pid: int) -> bool:
    """进程是否还活着。

    Windows 必须走 OpenProcess：`os.kill(pid, 0)` 在 Windows 不是探测、
    是**终止**（TerminateProcess），会把自己或别人的进程杀掉。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if IS_WINDOWS:
        return _win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 存在但没权限
    except OSError:
        return False
    # 僵尸进程已经不再运行，只是等父进程回收；不能算“还活着”，
    # 否则停止后确认永远失败。
    state = _linux_stat(pid)[0]
    return state != "Z"


def _linux_stat(pid: int) -> tuple[str, int]:
    """读 /proc/<pid>/stat 的 (状态, 进程组)。读不到返回 ("", 0)。"""
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8") as f:
            raw = f.read()
        rp = raw.rfind(")")
        if rp < 0:
            return "", 0
        fields = raw[rp + 2:].split()
        return fields[0], int(fields[2])
    except (OSError, IndexError, ValueError):
        return "", 0


def _win_pid_alive(pid: int) -> bool:
    """Windows 版存活判断。

    **不能只看 OpenProcess 是否拿到句柄**：进程被 TerminateProcess 之后，
    只要内核对象还有引用（父进程的 Popen 句柄还没释放），用 pid 依然能
    OpenProcess 成功。那样「停止后确认进程已退出」会永远等不到 False，
    停止按钮就会报失败。所以要同时看退出码和等待状态。
    """
    try:
        import ctypes
        import ctypes.wintypes as w
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        STILL_ACTIVE = 259
        WAIT_TIMEOUT = 0x00000102
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
                            False, int(pid))
        if not h:
            return False
        try:
            code = w.DWORD(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            if code.value != STILL_ACTIVE:
                return False
            return k32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False



def group_alive(pgid: int) -> bool:
    """进程组里是否还有**活**进程（POSIX）；Windows 没有进程组，退回 False。

    不能用 ``killpg(pgid, 0)`` 单独判定：只要组里还有僵尸，它也会返回成功。
    先扫 /proc 找同组且不是僵尸的进程；扫不到再退回 killpg 探测权限受限的情况。
    """
    try:
        pgid = int(pgid or 0)
    except (TypeError, ValueError):
        return False
    if IS_WINDOWS or pgid <= 0:
        return False
    listed = False
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            listed = True
            state, pgrp = _linux_stat(int(name))
            if pgrp == pgid and state and state != "Z":
                return True
    except OSError:
        pass
    if listed:
        return False     # /proc 扫得到就信扫描结果；killpg 对僵尸也会成功
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_group(pid: int, pgid: int = 0, grace: float = 2.0,
                    pid_started: int = 0) -> bool:
    """终止一个已经脱离父进程的 Agent 进程组，用于服务重启后的孤儿清理。

    只给恢复逻辑用；取消按钮走 Agent 自己的 cancel 事件。
    **返回是否确认整个进程组已退出**，不是“是否发过信号”：发了 SIGKILL
    仍可能有进程没退，调用方不能拿它当“已清理”。
    调用方必须先用 pid_start 核对 pid 没有被复用。
    """
    import signal
    import subprocess
    import time as _time
    try:
        pid = int(pid or 0)
        pgid = int(pgid or 0) or pid
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    # 启动时刻对不上，说明原进程已退出、PID 被系统分给了别人；
    # 此时发信号就是误杀，直接拒绝。
    if pid_started:
        actual = pid_start(pid)
        if actual is not None and abs(int(actual) - int(pid_started)) > 3:
            return False
    if IS_WINDOWS:
        try:
            subprocess.run(_win_argv(["taskkill", "/PID", str(pid), "/T", "/F"]),
                           capture_output=True, timeout=10)
        except Exception:
            return False
        end = _time.time() + max(0.2, float(grace))
        while _time.time() < end:
            if not pid_alive(pid):
                return True
            _time.sleep(0.1)
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return False
    end = _time.time() + max(0.2, float(grace))
    while _time.time() < end:
        if not pid_alive(pid) and not group_alive(pgid):
            return True
        _time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    end = _time.time() + 2.0
    while _time.time() < end:
        if not pid_alive(pid) and not group_alive(pgid):
            return True
        _time.sleep(0.1)
    return False

def pid_start(pid: int) -> int | None:
    """进程启动时刻（epoch 秒）；拿不到返回 None。用来识别 pid 复用。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if IS_WINDOWS:
        return _pid_start_windows(pid)
    return _pid_start_linux(pid)


def _pid_start_linux(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
            raw = f.read()
        rp = raw.rfind(")")
        if rp < 0:
            return None
        ticks = int(raw[rp + 2:].split()[19])     # 第 22 个字段 = starttime
        btime = 0
        with open("/proc/stat", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
        if not btime:
            return None
        return btime + ticks // 100
    except (OSError, IndexError, ValueError):
        return None


def _pid_start_windows(pid: int) -> int | None:
    try:
        import ctypes
        import ctypes.wintypes as w
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        try:
            created = w.FILETIME()
            exited = w.FILETIME()
            kernel = w.FILETIME()
            user = w.FILETIME()
            ok = k32.GetProcessTimes(h, ctypes.byref(created), ctypes.byref(exited),
                                     ctypes.byref(kernel), ctypes.byref(user))
            if not ok:
                return None
            # FILETIME：自 1601-01-01 起的 100 纳秒数
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return int(ticks / 10_000_000 - 11644473600)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def process_cmdline(pid: int) -> str:
    """进程命令行，用来核对「这个 pid 到底是不是我们的服务」。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    if IS_WINDOWS:
        cmd = _windows_cmdline(pid)
        if cmd:
            return cmd
        # 命令行取不到时退一步：至少把进程映像名拿出来，stop 还能据此判断「是不是 python」
        return _win_process_name(pid)
    try:
        with open(f"/proc/{pid}/cmdline", "r", encoding="utf-8") as f:
            return f.read().replace("\x00", " ")
    except OSError:
        return ""


def _windows_cmdline(pid: int) -> str:
    """Windows 上取命令行：CIM → wmic 两条路，任一条拿到就返回。"""
    script = (f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
              f".CommandLine")
    for exe in ("powershell", "pwsh"):
        try:
            r = subprocess.run(
                _win_argv([exe, "-NoProfile", "-NonInteractive", "-Command", script]),
                capture_output=True, timeout=10,
                encoding="utf-8", errors="replace")
            out = (r.stdout or "").strip()
            if out:
                return out
        except Exception:
            continue
    try:                                  # 老系统（Win10 以前 / 精简版）还有 wmic
        r = subprocess.run(
            _win_argv(["wmic", "process", "where", f"ProcessId={pid}",
                       "get", "CommandLine", "/value"]),
            capture_output=True, timeout=10,
            encoding="utf-8", errors="replace")
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.lower().startswith("commandline="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def _win_process_name(pid: int) -> str:
    """进程映像名（python.exe 之类），命令行取不到时的兜底证据。"""
    try:
        r = subprocess.run(
            _win_argv(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"]),
            capture_output=True, timeout=8,
            encoding="utf-8", errors="replace")
        first = (r.stdout or "").strip().splitlines()
        if not first or "INFO:" in first[0]:
            return ""
        name = first[0].split(",")[0].strip().strip('"')
        return name
    except Exception:
        return ""


def _looks_like_image_name(text: str) -> bool:
    """判断拿到的到底是「完整命令行」还是「只有映像名」。

    ``process_cmdline`` 在 CIM / wmic 都失败时会退回 ``tasklist`` 的映像名，
    形如 ``python.exe``：没有空格、没有参数、以 .exe 结尾。调用方据此决定
    是严格比对命令行，还是降级成「进程名是 python 就放行」。
    """
    raw = str(text or "").strip()
    if not raw or " " in raw or "\t" in raw:
        return False
    return raw.lower().endswith(".exe")


def process_group(pgid: int, pid: int = 0) -> list[dict]:
    """当前 Agent 进程组里的进程，给执行详情页做「ps -ef」式展示。

    只按调用方给出的 pgid/pid 过滤，不返回全机进程；停止按钮也用这两个
    ID 对应的进程组，避免误杀同名的其他 iCode 会话。
    """
    try:
        pgid = int(pgid or 0)
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return []
    if pgid <= 0 and pid <= 0:
        return []
    if IS_WINDOWS:
        if pid <= 0:
            return []
        try:
            r = subprocess.run(
                _win_argv(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"]),
                capture_output=True, timeout=8,
                encoding="utf-8", errors="replace")
            line = (r.stdout or "").strip().splitlines()
            if not line or "INFO:" in line[0]:
                return []
            import csv
            import io
            row = next(csv.reader(io.StringIO(line[0])), [])
            if len(row) < 5:
                return []
            return [{"pid": row[1], "ppid": "-", "pgid": str(pgid or pid),
                     "stat": "-", "etime": "-", "pcpu": "-", "pmem": "-",
                     "command": row[0]}]
        except Exception:
            return []
    try:
        r = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,pgid=,stat=,etime=,pcpu=,pmem=,args="],
            capture_output=True, timeout=8,
            encoding="utf-8", errors="replace")
    except Exception:
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.strip().split(None, 7)
        if len(parts) < 8:
            continue
        try:
            p_pid, p_ppid, p_pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if pgid and p_pgid == pgid:
            pass
        elif pid and p_pid == pid:
            pass
        else:
            continue
        out.append({
            "pid": str(p_pid), "ppid": str(p_ppid), "pgid": str(p_pgid),
            "stat": parts[3], "etime": parts[4], "pcpu": parts[5],
            "pmem": parts[6], "command": parts[7][:600],
            "leader": p_pid == pid,
        })
    out.sort(key=lambda x: (not x.get("leader"), int(x["pid"])))
    return out


def listen_pids(port: int) -> list[int]:
    """端口上正在 LISTEN 的进程 pid（跨平台，拿不到就返回空）。

    源码目录替换后 pid 文件可能丢了，但旧进程还占着端口；stop 不能只信 pid 文件。
    """
    try:
        port = int(port)
    except (TypeError, ValueError):
        return []
    if not (1 <= port <= 65535):
        return []
    pids: set[int] = set()
    if IS_WINDOWS:
        try:
            r = subprocess.run(_win_argv(["netstat", "-ano"]), capture_output=True,
                               timeout=10, encoding="utf-8", errors="replace")
            for line in (r.stdout or "").splitlines():
                if f":{port} " not in line or "LISTENING" not in line.upper():
                    continue
                parts = line.split()
                if parts and parts[-1].isdigit():
                    pids.add(int(parts[-1]))
        except Exception:
            pass
        return sorted(pids)
    for cmd in (["ss", "-ltnp", f"sport = :{port}"],
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"]):
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=8,
                               encoding="utf-8", errors="replace")
            out = r.stdout or ""
        except Exception:
            continue
        pids.update(int(x) for x in re.findall(r"pid=(\d+)", out))
        if cmd[0] == "lsof":
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) > 1 and parts[1].isdigit():
                    pids.add(int(parts[1]))
        if pids:
            break
    return sorted(pids)


def stop_pid(pid: int, must_contain: str = "autoloop") -> tuple[bool, str]:
    """停掉指定进程，先核对命令行含 must_contain，避免 kill 错人。

    Windows 的 os.kill 等同于 TerminateProcess（没有优雅退出），
    所以先比对命令行，再 taskkill。
    """
    cmd = process_cmdline(pid)
    degraded = ""
    if must_contain:
        if cmd and must_contain in cmd:
            pass                                    # 命令行核对通过
        elif _looks_like_image_name(cmd):
            # 命令行取不到，只拿到映像名：python.exe 这类就放行，但把降级写进结果里
            if cmd.lower().startswith("python"):
                degraded = "（命令行取不到，按进程名 %s 放行）" % cmd
            else:
                return False, f"pid {pid} 不是我们的进程（命令行取不到，进程名：{cmd}）"
        else:
            return False, f"pid {pid} 不是我们的进程（命令行：{(cmd or '取不到')[:80]}）"
    if IS_WINDOWS:
        try:
            r = subprocess.run(_win_argv(["taskkill", "/PID", str(int(pid)), "/F"]),
                               capture_output=True, timeout=15,
                               encoding="utf-8", errors="replace")
            if r.returncode == 0:
                return True, f"已结束进程 {pid}{degraded}"
            return False, (r.stderr or r.stdout or "").strip()[:200]
        except Exception as e:
            return False, str(e)
    import signal
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True, f"已向进程 {pid} 发送停止信号"
    except OSError as e:
        return False, str(e)


# ---------------- 打开链接 ----------------
def open_url(url: str) -> bool:
    """用系统默认浏览器打开链接。Windows 用 os.startfile，Linux 走命令。"""
    if not url:
        return False
    if IS_WINDOWS:
        try:
            os.startfile(url)          # 只存在于 Windows 版 Python
            return True
        except Exception:
            return False
    for opener in (["xdg-open", url], ["gio", "open", url],
                   ["sensible-browser", url], ["x-www-browser", url]):
        if not shutil.which(opener[0]):
            continue
        try:
            r = subprocess.run(opener, capture_output=True, timeout=8)
            if r.returncode == 0:
                return True
        except Exception:
            continue
    try:
        import webbrowser
        return bool(webbrowser.open(url))
    except Exception:
        return False


def open_path(path: str) -> bool:
    """用系统默认程序打开本地文件或目录；不要冒充成浏览器下载。"""
    raw = str(path or "").strip()
    if not raw:
        return False
    p = Path(raw)
    if not p.exists():
        return False
    if IS_WINDOWS:
        try:
            os.startfile(str(p))       # 只存在于 Windows 版 Python
            return True
        except Exception:
            return False
    if sys.platform == "darwin":
        try:
            return subprocess.run(["open", str(p)], capture_output=True,
                                  timeout=8).returncode == 0
        except Exception:
            return False
    for opener in (["xdg-open", str(p)], ["gio", "open", str(p)]):
        if not shutil.which(opener[0]):
            continue
        try:
            r = subprocess.run(opener, capture_output=True, timeout=8)
            if r.returncode == 0:
                return True
        except Exception:
            continue
    return False


# ---------------- 桌面通知（Windows） ----------------
_WIN_NOTIFY_PS1 = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = [System.Drawing.SystemIcons]::Information
$notify.BalloonTipTitle = $env:AL_TITLE
$notify.BalloonTipText = $env:AL_BODY
$notify.Visible = $true
if ($env:AL_URL) {
    $notify.add_BalloonTipClicked({
        try { Start-Process $env:AL_URL } catch {}
    })
    $notify.add_DoubleClick({
        try { Start-Process $env:AL_URL } catch {}
    })
}
$notify.ShowBalloonTip([int]$env:AL_WAIT)
Start-Sleep -Seconds ([int]$env:AL_WAIT)
$notify.Dispose()
"""


def win_notify(title: str, body: str, url: str = "", wait: int = 30) -> bool:
    """用 Windows 气泡提示发通知；点了气泡（或双击图标）打开链接。

    PowerShell + WinForms 是 Windows 上最稳、零依赖的方式（不用装
    BurntToast/win10toast，也不用注册 AppUserModelID）。
    气泡本身没有并排按钮，点整个气泡就等于点「打开页面」。
    """
    if not (IS_WINDOWS or os.environ.get("AGENT_AUTOLOOP_FAKE_WINDOWS") == "1"):
        return False
    # 固定文件名（按 pid 区分）：每次发通知都建临时目录会把 %TEMP% 堆满
    tmpdir = Path(tempfile.gettempdir()) / "agent-autoloop"
    tmpdir.mkdir(parents=True, exist_ok=True)
    ps1 = tmpdir / f"notify-{os.getpid()}.ps1"
    try:
        # 打上 BOM 的 UTF-8：PowerShell 5 读无 BOM 的 UTF-8 会把中文变成乱码
        ps1.write_text(_WIN_NOTIFY_PS1, encoding="utf-8-sig")
    except OSError:
        return False
    env = dict(os.environ)
    env.update({"AL_TITLE": title or "Agent 通知",
                "AL_BODY": (body or "")[:1000],
                "AL_URL": url or "",
                "AL_WAIT": str(max(5, int(wait)))})
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        return False
    try:
        subprocess.Popen(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", str(ps1)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except Exception:
        return False


# ---------------- 输出解码 ----------------
def decode(raw) -> str:
    """子进程输出解码：先按 UTF-8，失败退 GBK（Windows 上 cmd 工具常见）。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    data = raw
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def default_shell() -> list[str]:
    """Windows 上跑 shell 命令的默认解释器。"""
    if IS_WINDOWS:
        return [_win_exe("cmd.exe"), "/c"]
    return ["/bin/sh", "-c"]
