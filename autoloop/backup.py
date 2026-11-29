"""社区版的整机备份、恢复与日志导出。

备份是 zip，里面带 `manifest.json`（版本、时间、每个文件的 sha256），恢复前先校验，
避免把半个包恢复进去。范围刻意排除短生命周期凭据（`state/cli.key`、`state/pid`），
默认不打包历史自动备份（`state/backups`）和交付物大文件，避免包越滚越大；
需要时可 `include_artifacts=True`。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import home_dir

BACKUP_DIR = "backups"
EXCLUDE_NAMES = {
    "cli.key", "pid", "hub.pid", "access.key", "sessions.json",
    "__pycache__", ".git", ".venv", "node_modules",
}
EXCLUDE_DIRS = {"backups", "__pycache__", ".git", ".venv", "node_modules"}
DEFAULT_DIRS = ("goal_v3", "state", "logs", "plugins", "skills", "templates")
DEFAULT_FILES = ("config.json", "rules.json", "autoloop.db", "tokens.json",
                 "hub.log", "hub.err.log")


def backups_dir(home) -> Path:
    return Path(home) / BACKUP_DIR


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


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
            if any(part in EXCLUDE_DIRS for part in child.relative_to(home).parts):
                continue
            if child.name in EXCLUDE_NAMES:
                continue
            if not include_artifacts and child.suffix.lower() in {
                    ".mp4", ".mov", ".avi", ".mkv", ".zip", ".7z", ".rar"}:
                continue
            yield child


def create(home=None, dest=None, include_artifacts: bool = False) -> Path:
    home = Path(home or home_dir())
    home.mkdir(parents=True, exist_ok=True)
    bdir = backups_dir(home)
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = Path(dest) if dest else bdir / f"autoloop-backup-{stamp}.zip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    files = list(_iter_files(home, include_artifacts=include_artifacts))
    manifest = {
        "version": __version__,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "home": str(home),
        "include_artifacts": bool(include_artifacts),
        "files": [{"path": str(p.relative_to(home)).replace(os.sep, "/"),
                   "size": p.stat().st_size, "sha256": _sha256(p)} for p in files],
    }
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for p in files:
            zf.write(p, str(p.relative_to(home)).replace(os.sep, "/"))
    os.replace(tmp, dest)
    return dest


def list_backups(home=None) -> list[dict]:
    home = Path(home or home_dir())
    bdir = backups_dir(home)
    if not bdir.is_dir():
        return []
    out = []
    for p in sorted(bdir.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            out.append({"name": p.name, "size": p.stat().st_size,
                        "created_at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")})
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


def restore(home=None, backup_path=None, *, force: bool = False) -> dict:
    """校验 manifest 后恢复。调用方应先停掉 hub，避免 SQLite 正在写。"""
    home = Path(home or home_dir())
    src = Path(backup_path or "")
    if not src.is_file():
        raise ValueError(f"备份包不存在：{src}")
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
        if not force:
            pre = create(home, include_artifacts=False)
            manifest["pre_restore_backup"] = str(pre)
        tmp = Path(tempfile.mkdtemp(prefix="autoloop-restore-"))
        try:
            for item in manifest["files"]:
                rel = str(item.get("path") or "")
                if not rel or rel.startswith(("/", "\\")) or ".." in Path(rel).parts:
                    raise ValueError(f"备份包含非法路径：{rel}")
                dest = tmp / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(rel) as fsrc, dest.open("wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)
            for item in manifest["files"]:
                rel = str(item.get("path") or "")
                target = home / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tmp / rel, target)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return {"restored": len(manifest["files"]),
            "backup": str(src),
            "version": manifest.get("version", "")}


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
