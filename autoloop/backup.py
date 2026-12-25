"""社区版的整机备份、恢复与日志导出。

备份是 zip，里面带 `manifest.json`（版本、时间、每个文件的 sha256），恢复前先校验，
避免把半个包恢复进去。范围刻意排除短生命周期凭据（`state/cli.key`、`state/pid`），
默认不打包历史自动备份（`state/backups`）、工厂工作副本（可从仓库重建）和交付物大文件，
避免包越滚越大；需要时可 `include_artifacts=True`。

范围里包含「用户丢了会心疼」的全部东西：目标/工单/聊天记录（`autoloop.db` 和
`chat.sqlite3` 两个库都走快照）、规则、技能、模板、工厂数据，以及近期新增的
`connectors/`（连接器实例配置与口令）和 `connector-plugins/`（自己写的连接器代码）。
事项台账也算这一类：`matters.json`（登记表）和 `事项表格/`（一个分册一个工作簿，
多 sheet 各记一类事，含删列前自动留的 `.backup/` 副本）都进包——台账是用户一条条
口述攒下来的事实，丢了没法重算。
注意 `config.json` 里 `connectorDirs` 指到 home 之外的目录时，那些代码不在包里，
需要自己另外备份。

两个容易踩的坑，这里都按硬约束处理：
1. SQLite 跑在 WAL 模式，直接拷 `autoloop.db` 会漏掉还在 `-wal` 里的事务，拷出来甚至是空库。
   所以一律走 SQLite 在线备份接口拿一致快照，并在恢复时清掉旧的 `-wal/-shm`，
   否则旧 WAL 会被套用到新库上，直接把库搞坏。
2. 恢复只覆盖包里有的文件。备份之后新增的东西（新项目、新工单）不会被删，
   `restore()` 会把它们作为 `leftovers` 返回，让人知道「恢复完还多出来这些」。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import home_dir

BACKUP_DIR = "backups"
SCHEMA = 3
EXCLUDE_NAMES = {
    "cli.key", "pid", "hub.pid", "access.key", "sessions.json",
    "__pycache__", ".git", ".venv", "node_modules",
}
EXCLUDE_DIRS = {"backups", "__pycache__", ".git", ".venv", "node_modules", "_tmp"}
# 范围口径：home 下「用户会可惜丢掉的东西」全在里面。近期新增的两块——
# connectors（连接器实例配置 + 口令）和 connector-plugins（自己写的连接器代码）
# ——以前漏了，恢复完连接器全空、插件还退回内置那套。
DEFAULT_DIRS = ("goal_v3", "state", "logs", "plugins", "skills", "templates",
                "factory", "connectors", "connector-plugins", "rule-files",
                "事项表格")                       # 事项台账的表：一段话记成的一条事实全在这
DEFAULT_FILES = ("config.json", "rules.json", "autoloop.db", "chat.sqlite3",
                 "tokens.json", "hub.log", "hub.err.log", "matters.json")
# 这些都是 SQLite 的运行态副产物，进包会让恢复端把旧日志套到新库上
DB_SUFFIX = (".db", ".sqlite3")
DB_SIDE_SUFFIX = ("-wal", "-shm", "-journal")
DB_SIDE = tuple(f"autoloop.db{s}" for s in DB_SIDE_SUFFIX) + tuple(
    f"chat.sqlite3{s}" for s in DB_SIDE_SUFFIX)


def _is_db_sidecar(name: str) -> bool:
    return any(name.endswith(s) for s in DB_SIDE_SUFFIX)


def _is_db(name: str) -> bool:
    return name.endswith(DB_SUFFIX) and not _is_db_sidecar(name)


def backups_dir(home) -> Path:
    return Path(home) / BACKUP_DIR


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_work_copy(parts: tuple) -> bool:
    """工厂的工作副本（factory/<pid>/work）是 git clone，能从仓库重建，不进包。"""
    return len(parts) >= 3 and parts[0] == "factory" and parts[2] == "work"


def _iter_files(home: Path, include_artifacts: bool = False):
    roots = []
    for name in DEFAULT_FILES:
        p = home / name
        if p.is_file():
            roots.append(p)
    for name in DEFAULT_DIRS:
        p = home / name
        if p.is_dir():
            roots.append(p)
    for p in roots:
        if p.is_file():
            yield p
            continue
        for child in p.rglob("*"):
            if not child.is_file():
                continue
            rel = child.relative_to(home)
            parts = rel.parts
            if any(part in EXCLUDE_DIRS for part in parts):
                continue
            if _is_work_copy(parts):
                continue
            if child.name in EXCLUDE_NAMES:
                continue
            if not include_artifacts and child.suffix.lower() in {
                    ".mp4", ".mov", ".avi", ".mkv", ".zip", ".7z", ".rar"}:
                continue
            yield child


def _db_snapshot(home: Path, workdir: Path, name: str = "autoloop.db") -> Path | None:
    """用 SQLite 在线备份接口拿一份包含 WAL 的一致快照。失败就退化成拷贝。"""
    db = home / name
    if not db.is_file():
        return None
    dst = workdir / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        src = sqlite3.connect(str(db), timeout=10)
    except sqlite3.Error:
        return None
    try:
        src.execute("PRAGMA busy_timeout=5000")
        out = sqlite3.connect(str(dst))
        try:
            src.backup(out)
        finally:
            out.close()
    except sqlite3.Error:
        try:
            shutil.copy2(db, dst)
        except OSError:
            return None
    finally:
        try:
            src.close()
        except sqlite3.Error:
            pass
    return dst if dst.is_file() and dst.stat().st_size > 0 else None


def _db_names(home: Path) -> list[str]:
    """home 根下的所有 SQLite 库（autoloop.db、chat.sqlite3、以后新加的）。"""
    out = []
    try:
        for child in sorted(home.iterdir()):
            if child.is_file() and _is_db(child.name):
                out.append(child.name)
    except OSError:
        return []
    return out


def create(home=None, dest=None, include_artifacts: bool = False) -> Path:
    home = Path(home or home_dir())
    home.mkdir(parents=True, exist_ok=True)
    bdir = backups_dir(home)
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = Path(dest) if dest else bdir / f"autoloop-backup-{stamp}.zip"
    # 同一秒里连点两次（或恢复前自动备份撞上手动备份）不能互相覆盖：
    # Windows 上覆盖一个正被读的 zip 会直接 PermissionError
    n = 2
    base = dest
    while dest.exists():
        dest = base.with_name(f"{base.stem}-{n}{base.suffix}")
        n += 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="autoloop-bk-"))
    try:
        # 每个库都走在线快照：直接拷文件会漏掉还在 -wal 里的事务，拷出来甚至是空库
        snaps: dict[str, Path] = {}
        for name in _db_names(home):
            snap = _db_snapshot(home, work, name)
            if snap is not None:
                snaps[name] = snap
        entries: list[tuple[Path, str]] = []
        for p in _iter_files(home, include_artifacts=include_artifacts):
            rel = str(p.relative_to(home)).replace(os.sep, "/")
            if _is_db_sidecar(p.name):
                continue
            if rel in snaps:
                continue          # 库里那份由快照替代，别把原文件也打进去
            entries.append((p, rel))
        for name, snap in sorted(snaps.items()):
            entries.append((snap, name))
        entries.sort(key=lambda x: x[1])
        manifest = {
            "schema": SCHEMA,
            "version": __version__,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "home": str(home),
            "include_artifacts": bool(include_artifacts),
            "db_snapshot": bool(snaps),
            "dbs": sorted(snaps),
            "files": [{"path": rel, "size": p.stat().st_size, "sha256": _sha256(p)}
                      for p, rel in entries],
        }
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for p, rel in entries:
                zf.write(p, rel)
        os.replace(tmp, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return dest


def list_backups(home=None) -> list[dict]:
    home = Path(home or home_dir())
    bdir = backups_dir(home)
    if not bdir.is_dir():
        return []
    out = []
    for p in sorted(bdir.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            info = {"name": p.name, "size": p.stat().st_size,
                    "created_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
            out.append(info)
        except OSError:
            continue
    return out


def _read_manifest(zf: zipfile.ZipFile) -> dict:
    try:
        raw = zf.read("manifest.json")
        data = json.loads(raw.decode("utf-8"))
    except (KeyError, ValueError, UnicodeDecodeError) as e:
        raise ValueError("备份包缺少可读的 manifest.json") from e
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ValueError("备份包 manifest.json 格式不对")
    return data


def inspect(backup_path) -> dict:
    """只看不改：返回包的元信息和文件数，用于界面上「恢复前先看一眼」。"""
    src = Path(backup_path or "")
    if not src.is_file():
        raise ValueError(f"备份包不存在：{src}")
    with zipfile.ZipFile(src) as zf:
        manifest = _read_manifest(zf)
    files = [str(x.get("path") or "") for x in manifest["files"]]
    return {"name": src.name, "version": manifest.get("version", ""),
            "created_at": manifest.get("created_at", ""),
            "schema": manifest.get("schema", 1),
            "files": len(files),
            "has_db": "autoloop.db" in files,
            "has_chat": "chat.sqlite3" in files,
            "has_connectors": any(f.startswith("connectors/") for f in files),
            "has_plugins": any(f.startswith("connector-plugins/") for f in files),
            "has_factory": any(f.startswith("factory/") for f in files),
            "dbs": list(manifest.get("dbs") or []),
            "size": src.stat().st_size}


def _version_drift(version: str) -> str:
    """主次版本不同就提示一句：数据结构可能有变，恢复后先看日志。"""
    def major_minor(v: str) -> str:
        parts = str(v or "").split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else str(v or "")
    old, now = major_minor(version), major_minor(__version__)
    if old and now and old != now:
        return f"备份来自 {version}，当前是 {__version__}"
    return ""


def _leftovers(home: Path, kept: set[str]) -> list[str]:
    """备份之后新产生的文件：恢复不会删它们，列出来别让人以为恢复失败。"""
    out = []
    for p in _iter_files(home):
        rel = str(p.relative_to(home)).replace(os.sep, "/")
        if rel in kept or _is_db_sidecar(p.name):
            continue
        out.append(rel)
        if len(out) >= 200:
            break
    return out


def restore(home=None, backup_path=None, *, force: bool = False,
            expect_sha256: str = "") -> dict:
    """校验 manifest 后恢复。调用方应先停掉 hub，避免 SQLite 正在写。

    `force=True` 时不做「恢复前的自动备份」，用于刚从备份包重建机器的场景。
    """
    home = Path(home or home_dir())
    src = Path(backup_path or "")
    if not src.is_file():
        raise ValueError(f"备份包不存在：{src}")
    if expect_sha256 and _sha256(src) != expect_sha256:
        raise ValueError("备份包内容和登记时不一致（文件被改过）")
    with zipfile.ZipFile(src) as zf:
        manifest = _read_manifest(zf)
        bad = []
        for item in manifest["files"]:
            rel = str(item.get("path") or "")
            try:
                data = zf.read(rel)
            except KeyError:
                bad.append(f"{rel}: 包里没有")
                continue
            if len(data) != int(item.get("size") or 0):
                bad.append(f"{rel}: 大小不符")
                continue
            if hashlib.sha256(data).hexdigest() != item.get("sha256"):
                bad.append(f"{rel}: 校验和不符")
        if bad:
            raise ValueError("备份包校验失败：" + "；".join(bad[:5]))
        kept = {str(x.get("path") or "") for x in manifest["files"]}
        leftover = _leftovers(home, kept)
        if not force:
            pre = create(home, include_artifacts=False)
            manifest["pre_restore_backup"] = str(pre)
        tmp = Path(tempfile.mkdtemp(prefix="autoloop-restore-"))
        try:
            # 先整包解到临时目录，全部落好再动正式目录，避免解到一半留下半套数据
            for item in manifest["files"]:
                rel = str(item.get("path") or "")
                if not rel or rel.startswith(("/", "\\")) or ".." in Path(rel).parts:
                    raise ValueError(f"备份包含非法路径：{rel}")
                dest = tmp / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(rel) as fsrc, dest.open("wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)
            # 旧的 WAL/SHM 先删：否则新库会套用旧日志，直接读不出来
            for rel in kept:
                if not _is_db(rel.rsplit("/", 1)[-1]):
                    continue
                for suffix in DB_SIDE_SUFFIX:
                    try:
                        (home / (rel + suffix)).unlink()
                    except OSError:
                        pass
            for item in manifest["files"]:
                rel = str(item.get("path") or "")
                target = home / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tmp / rel, target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return {"restored": len(manifest["files"]),
            "backup": str(src),
            "version": manifest.get("version", ""),
            "db_snapshot": bool(manifest.get("db_snapshot", False)),
            "dbs": list(manifest.get("dbs") or []),
            "leftovers": leftover,
            "version_warning": _version_drift(manifest.get("version", "")),
            "pre_restore_backup": manifest.get("pre_restore_backup", "")}


# ---------------- 待恢复登记：Web 上点了恢复，重启时自动应用 ----------------

def pending_path(home) -> Path:
    return Path(home) / "state" / "restore.pending.json"


def stage(home, src, actor: str = "local") -> dict:
    """校验并登记一个待恢复包；真正的落地在下次启动时做，避免边跑边换库。"""
    home = Path(home or home_dir())
    info = inspect(src)
    token = _sha256(Path(src))
    path = pending_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"path": str(Path(src).resolve()), "sha256": token,
               "actor": actor, "at": datetime.now().isoformat(timespec="seconds"),
               "info": info}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return payload


def read_pending(home) -> dict | None:
    try:
        data = json.loads(pending_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("path") else None


def drop_pending(home) -> None:
    try:
        pending_path(home).unlink()
    except OSError:
        pass


def apply_pending(home=None) -> dict | None:
    """服务启动时调用：有登记的恢复就先落地，再继续启动。"""
    home = Path(home or home_dir())
    pending = read_pending(home)
    if not pending:
        return None
    src = Path(str(pending.get("path") or ""))
    if not src.is_file():
        drop_pending(home)
        raise ValueError(f"待恢复的包不见了：{src}")
    res = restore(home, src, expect_sha256=str(pending.get("sha256") or ""))
    drop_pending(home)
    res["actor"] = pending.get("actor", "")
    return res


def export_logs(home=None, dest=None) -> Path:
    """只打包日志与执行响应，不带配置里的口令哈希/访问令牌。"""
    home = Path(home or home_dir())
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = Path(dest) if dest else backups_dir(home) / f"autoloop-logs-{stamp}.zip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    candidates = [home / "hub.log", home / "hub.err.log"]
    for name in ("logs", "state/responses", "state/deliverables"):
        p = home / name
        if p.is_dir():
            candidates.extend(p.rglob("*"))
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in candidates:
            if not p.is_file():
                continue
            if p.name in EXCLUDE_NAMES:
                continue
            try:
                zf.write(p, str(p.relative_to(home)).replace(os.sep, "/"))
            except OSError:
                continue
    os.replace(tmp, dest)
    return dest
