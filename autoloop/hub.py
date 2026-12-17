"""常驻服务 hub：加载配置 -> 启动事件源与通道 -> worker 后台跑。

启动方式：
  agent-autoloop up          # 前台（内网机用 nohup / systemd 托管）
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from pathlib import Path

from .channels import Notifier
from .channels.desktop import host_is_wildcard
from .config import Config, home_dir
from .kernel import Kernel
from .log import error, exc, info, set_level, warn
from .plugins import load_plugins
from .sources import cron, filewatch, http
from .store import Store
from .worker import Worker
from . import platform as plat
from . import i18n


class Hub:
    def __init__(self, config: Config, home: Path):
        self.config = config
        self.home = home
        # 主口令只存哈希：老的 hub.accessToken（明文）在这里迁移掉，
        # 明文只打印这一次，之后 config.json 里就只剩 hub.accessTokenHash
        from .authkey import migrate_plain
        plain, hub_after = migrate_plain(home, config.hub)
        if hub_after != config.hub:
            config.hub = hub_after
        if plain:
            warn("hub", "主口令已改为哈希存储（config.json 里不再有明文），"
                        "明文只打印这一次：%s" % plain,
                 hint="请自行保存；忘了就用 python -m autoloop key token 重设")
        # 页面上设的日志级别优先；没设就沿用环境变量，不影响原有用法
        if getattr(config, "log_level", ""):
            set_level(config.log_level)
        self.store = Store(home / "autoloop.db")
        # 先把目标与执行状态完整备份一份，再清过期记录和重放；备份失败也不能挡启动。
        from .config import BACKUP_KEEP, backup_state
        dbpath = backup_state(home, self.store, keep=int(
            getattr(config, "backup_keep", BACKUP_KEEP) or BACKUP_KEEP), reason="startup")
        if dbpath:
            info("hub", "已自动备份目标与执行状态", path=str(dbpath))
        # 每次启动先清过期执行记录（默认保留 30 天），必须在 Kernel 重放之前：
        # 清完再重放，内存里就不会有那些旧任务，页面也不会越滚越慢。
        from .config import DEFAULT_RETENTION_DAYS, cleanup_old
        days = int(getattr(config, "retention_days", DEFAULT_RETENTION_DAYS) or 0)
        cleaned = cleanup_old(home, days, store=self.store)
        if cleaned["facts"] or cleaned["files"]:
            info("hub", "已清理过期执行记录", days=days,
                 facts=cleaned["facts"], files=cleaned["files"],
                 cutoff=cleaned["cutoff"])
        self.kernel = Kernel(config, self.store, service_process=True)
        self.kernel.reload_rules()
        # 每次启动（重启）先把定时任务整份备份一份：改坏了、误删了都能从这里找回。
        # 只备份 rules.json，保留份数由 backupKeep 决定，启动失败也不能被它挡住。
        from .config import backup_rules
        bpath = backup_rules(home, keep=int(getattr(config, "backup_keep", BACKUP_KEEP)
                                          or BACKUP_KEEP), reason="startup")
        if bpath:
            info("hub", "已自动备份定时任务", path=str(bpath))
        self.notifier = Notifier(config, kernel=self.kernel)
        # 内核「连续失败自动停用」要能通知人，把发送器挂上去（发不出去不影响停用）
        self.kernel.notice_hook = self.notifier.send
        self.plugins = load_plugins(home / "plugins")
        self.sources: list = []
        self.worker = Worker(self.kernel, config, notifier=self.notifier)
        self.http: http.HttpSource | None = None
        self._filewatch = None      # 当前运行中的文件监控源（页面可以热替换）
        self._stop = False

    def _with_rule_dirs(self, fw_spec):
        """把「规则自己指定的目录」并进要扫的范围。

        规则可以只盯自己的目录，扫描线程只有一个，所以启动时取并集；
        这样即便全局一个目录都没配，规则自己的目录也能正常出事件。
        """
        dirs, interval = [], 0
        for r in (getattr(self.kernel, "rules", None) or {}).values():
            w = getattr(r, "when", None)
            if w is None or not getattr(r, "enabled", True):
                continue
            if "filewatch" not in (w.sources or []):
                continue
            for d in getattr(w, "dirs", []) or []:
                if d not in dirs:
                    dirs.append(d)
            iv = int(getattr(w, "interval", 0) or 0)
            if iv > 0:
                interval = iv if not interval else min(interval, iv)
        if not dirs:
            return fw_spec
        spec = dict(fw_spec or {})
        spec["dirs"] = filewatch.parse_dirs(spec) + [d for d in dirs
                                                     if d not in filewatch.parse_dirs(spec)]
        spec.setdefault("enabled", True)
        if interval:
            spec["interval"] = min(float(spec.get("interval") or 5), float(interval))
        info("hub", "文件监控已并入规则自带的目录", dirs=len(spec["dirs"]))
        return spec

    def _start_sources(self):
        # 定时源必须常驻启动：规则支持运行期热加载，不能因为 hub 启动时
        # 还没有 cron 规则就不起（否则后面在页面上新增的定时任务永远不触发）
        self.sources.append(cron.CronSource(self.kernel, self.config))

        src_cfg = self.config.sources or {}
        if "http" in src_cfg or self.config.hub.get("listen") or self.config.hub.get("port"):
            self.http = http.HttpSource(self.kernel, self.config, src_cfg.get("http", {}))
            # 页面改「文件监控」要能立即生效，把 hub 挂到 http 源上给 webapp 调
            self.http.hub = self
            self.sources.append(self.http)

        # 文件监控源按 `use` 识别，不能只认 "filewatch" 这个键名：
        # 示例配置写的是 "sources": {"files": {"use": "filewatch", ...}}，
        # 只认键名会让用户配了也不生效（静默不工作，很难查）。
        fw_spec = src_cfg.get("filewatch") if isinstance(src_cfg.get("filewatch"), dict) else None
        for name, spec in src_cfg.items():
            if fw_spec is not None:
                break
            use = (spec or {}).get("use", "") if isinstance(spec, dict) else ""
            if use == "filewatch" or (not use and name == "filewatch"):
                fw_spec = spec if isinstance(spec, dict) else {}
                break
        fw_spec = self._with_rule_dirs(fw_spec)
        src = filewatch.make_source(self.kernel, self.config, fw_spec)
        if src is not None:
            self._filewatch = src
            self.sources.append(src)

        for name, spec in src_cfg.items():
            use = (spec or {}).get("use", "") if isinstance(spec, dict) else ""
            if use.startswith("plugin:"):
                cls = self.plugins.sources.get(use[7:])
                if cls:
                    self.sources.append(cls(self.kernel, self.config, spec))

        failed = []
        for s in self.sources:
            try:
                s.start()
                info("hub", "事件源已启动", source=type(s).__name__)
            except Exception as e:
                failed.append(type(s).__name__)
                exc("hub", "事件源启动失败（跳过该源，其余继续）",
                    source=type(s).__name__)
                if isinstance(s, http.HttpSource):
                    warn("hub", "HTTP 入口起不来，常见原因：端口被占用（已有 hub 在跑？）、"
                         "监听地址无权绑定、或 flask/werkzeug 装坏",
                         addr=f"{s.host}:{s.port}", error=str(e))
        if failed:
            warn("hub", "有事件源启动失败", failed=",".join(failed))

    def apply_filewatch(self, spec) -> dict:
        """页面保存文件监控配置后热生效：停掉旧源、按新配置起一个，不用重启 hub。

        返回给页面看的运行状态（dir / interval / running / files / error）。
        """
        old = self._filewatch
        if old is not None:
            try:
                old.stop()
            except Exception:
                exc("hub", "停用旧的文件监控源失败（继续换新）")
            self.sources = [s for s in self.sources if s is not old]
            self._filewatch = None
        src = filewatch.make_source(self.kernel, self.config, spec)
        if src is None:
            return {"dir": str((spec or {}).get("dir") or ""),
                    "interval": float((spec or {}).get("interval") or 5),
                    "types": str((spec or {}).get("types") or "file.changed"),
                    "enabled": False, "running": False, "files": 0,
                    "error": "未启用或没填目录"}
        self._filewatch = src
        self.sources.append(src)
        try:
            src.start()
            info("hub", "文件监控已（重新）启动", dir=str(src.dir), interval=src.interval)
        except Exception:
            exc("hub", "文件监控启动失败", dir=str(src.dir))
        return src.status()

    def filewatch_status(self) -> dict:
        src = self._filewatch
        if src is None:
            return {"running": False, "files": 0, "error": "未启用"}
        return src.status()

    def _start_worker(self):
        t = threading.Thread(target=self.worker.loop, daemon=True, name="worker")
        t.start()
        return t

    def run(self):
        info("hub", "启动中", home=str(self.home), rules=len(self.kernel.rules),
             agents=",".join(self.config.agents.keys()) or "(无)",
             notify=",".join(self.config.notify) or "desktop(默认)")
        self._start_sources()
        try:
            self.notifier.start()
        except Exception:
            exc("hub", "通知通道启动失败（不影响任务执行）")
        self._start_worker()
        info("hub", "hub 已启动", sources=len(self.sources),
             worker="后台线程")
        if self.http:
            backend = ("Flask 管理页 + API" if self.http.backend == "flask"
                       else "标准库 API（未装 flask，无管理页）")
            info("hub", "HTTP 入口", url=self.http.url(), backend=backend,
                 listen="%s:%s" % (self.http.host, self.http.port))
            # 通知里的「打开待拍板」指向真实地址（端口可非默认）。通配绑定时
            # HttpSource.url() 已换成 127.0.0.1，避免通知卡片点开是 0.0.0.0。
            #
            # 这里不能用 setdefault：外部脚本/上一轮实例可能已经把
            # AGENT_AUTOLOOP_HUB_URL 写死成 http://0.0.0.0:端口/reply，
            # setdefault 不改旧值，于是卡片点开还是 0.0.0.0（真实的坑）。
            # 规则：publicUrl 显式配置优先；否则沿用外部给的「能打开的」地址；
            # 空值或通配地址一律换成实际监听算出来的回环地址。
            hub_cfg = self.config.hub or {}
            public = str(hub_cfg.get("publicUrl") or hub_cfg.get("public_url")
                         or "").strip()
            cur = (os.environ.get("AGENT_AUTOLOOP_HUB_URL") or "").strip()
            if public:
                os.environ["AGENT_AUTOLOOP_HUB_URL"] = public.rstrip("/") + "/reply"
            elif not cur or host_is_wildcard(cur):
                os.environ["AGENT_AUTOLOOP_HUB_URL"] = self.http.url() + "/reply"
            info("hub", "页面地址", admin=self.http.url() + "/",
                 reply=self.http.url() + "/reply")
            # 通知卡片实际会用的基地址（排障时一眼看出是不是还留着 0.0.0.0）
            info("hub", "通知链接基地址",
                 url=os.environ.get("AGENT_AUTOLOOP_HUB_URL", ""))
        info("hub", "数据文件", db=str(self.home / "autoloop.db"))
        try:
            while not self._stop:
                for retry in self.kernel.due_retries():
                    self.kernel.fire_retry(retry)
                for later in self.kernel.due_laters():
                    self.kernel.fire_later(later)
                time.sleep(1)
        except KeyboardInterrupt:
            self.stop()

    def stop(self):
        self._stop = True
        self.worker.stop()
        for s in self.sources:
            try:
                s.stop()
            except Exception:
                warn("hub", "事件源停止失败（进程即将退出，可忽略）",
                     source=type(s).__name__)
        self.store.close()
        info("hub", "已停止")


def write_pid(home: Path):
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state" / "pid").write_text(str(os.getpid()), encoding="utf-8")


def remove_pid(home: Path):
    try:
        (home / "state" / "pid").unlink()
    except OSError:
        pass


def _guard_single_instance(config: Config, home: Path):
    """启动前拒绝第二套 hub。

    以前没有这个检查：第二个进程即使 HTTP 端口被占，也只把 HttpSource
    记成 WARN，钉钉 Stream 仍会照常连上去。同一个 appKey 允许多条长连接，
    消息就会被分到不同实例，出现「A 建任务、B 查不到」。
    """
    pid_path = home / "state" / "pid"
    old_pid = 0
    try:
        old_pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        old_pid = 0
    if old_pid and old_pid != os.getpid() and plat.pid_alive(old_pid):
        error("hub", "已有 hub 在运行，拒绝启动第二套（避免同一 appKey 多条 Stream）",
              pid=old_pid, pid_file=str(pid_path), hint="先执行 python -m autoloop stop")
        raise SystemExit(3)

    hub_cfg = dict(getattr(config, "hub", None) or {})
    try:
        port = int(hub_cfg.get("port") or 4177)
    except (TypeError, ValueError):
        port = 4177
    listeners = [p for p in plat.listen_pids(port) if p != os.getpid()]
    if listeners:
        error("hub", "端口已有进程监听，拒绝启动第二套（避免同一个 appKey 多条 Stream）",
              port=port, pids=",".join(str(p) for p in listeners),
              hint="先执行 python -m autoloop stop，或确认 4177 上不是旧 hub")
        raise SystemExit(3)


def _apply_pending_restore(home: Path):
    """Web 上登记的恢复，在起服务前（还没开库、没读配置）落地。

    顺序很关键：一旦 Store 打开了库或 Config 读了 config.json，再换文件就是换了个
    「运行中的人」，页面和实际数据会对不上，所以只在这里做。
    """
    from . import backup as backup_store
    if not backup_store.read_pending(home):
        return
    try:
        res = backup_store.apply_pending(home)
    except Exception as e:  # noqa: BLE001 - 恢复失败必须让服务照常起来
        error("hub", "待恢复的备份没应用成功，已保留登记信息", error=str(e))
        return
    if res:
        info("hub", "已应用待恢复的备份", backup=res.get("backup", ""),
             files=res.get("restored", 0), version=res.get("version", ""),
             leftovers=len(res.get("leftovers") or []))


def main_serve():
    home = home_dir()
    home.mkdir(parents=True, exist_ok=True)
    _apply_pending_restore(home)
    cfg_path = home / "config.json"
    i18n.configure()
    try:
        config = Config.load(cfg_path)
    except (ValueError, OSError) as e:
        error("hub", "配置加载失败，服务无法启动（修好再启动）",
              file=str(cfg_path), error=str(e))
        raise SystemExit(2)
    i18n.configure(config.language)
    _guard_single_instance(config, home)
    try:
        hub = Hub(config, home)
    except ValueError as e:
        error("hub", "规则文件有误，服务无法启动（照着提示改 rules.json）",
              file=str(home / "rules.json"), error=str(e))
        raise SystemExit(2)
    write_pid(home)
    atexit.register(remove_pid, home)
    hub.run()
