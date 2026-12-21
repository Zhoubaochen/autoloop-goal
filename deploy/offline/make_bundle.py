"""打「离线一键安装」包：源码 + 依赖 wheel，解压即装，不需要联网、不需要 pip。

产物：autoloop-offline-v<版本>-linux.zip

依赖怎么挑：
- 纯 Python 包给的是 `py3-none-any` 通用轮子，两种架构通用；
- `markupsafe` / `charset_normalizer` / `wrapt` 这几个带 C 加速的包没有通用轮子，
  所以按 x86_64 和 aarch64 各下一份，安装时由 install.sh 挑跟本机对得上的那一个。

    python deploy/offline/make_bundle.py                   # 目标机 Python 3.12
    python deploy/offline/make_bundle.py --py-version 3.9
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # work/
# work → autoloop-ui → factory → autoloop-0.22.7-al-home → new-chat（其它 zip 都放这层）
OUT_DIR = ROOT.parents[3]
APP_DIRS = ["autoloop", "connectors", "skills", "docs", "examples", "scripts"]
APP_FILES = ["VERSION", "README.md", "README.en.md", "CHANGELOG.md", "LICENSE",
             "requirements.txt"]
# 带 C 加速的那几个包没有通用轮子，得按架构各下一份；默认只打 aarch64（鲲鹏/飞腾）
PLATFORMS = {
    "aarch64": ["manylinux2014_aarch64"],
    "x86_64": ["manylinux2014_x86_64"],
    "both": ["manylinux2014_x86_64", "manylinux2014_aarch64"],
}
SKIP = {"__pycache__", ".pytest_cache", ".git", "node_modules", "dist", "build"}


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd))
    subprocess.run(cmd, check=True)


def copy_tree(src: Path, dst: Path) -> int:
    n = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP)
        rel = Path(dirpath).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for f in sorted(filenames):
            if f.endswith((".pyc", ".pyo")) or f in (".DS_Store",):
                continue
            shutil.copy2(Path(dirpath) / f, dst / rel / f)
            n += 1
    return n


def wheel_project(name: str) -> str:
    return re.split(r"-\d", name, maxsplit=1)[0].replace("_", "-").lower()


def download_wheels(dest: Path, py_version: str, requirement: Path, platforms: list[str]) -> None:
    for plat in platforms:
        run([sys.executable, "-m", "pip", "download",
             "-r", str(requirement),
             "-d", str(dest),
             "--only-binary=:all:",
             "--python-version", py_version,
             "--implementation", "cp", "--abi", f"cp{py_version.replace('.', '')}",
             "--platform", plat,
             "--no-cache-dir", "--disable-pip-version-check", "-q"])


def prune_duplicate_versions(wheels: Path) -> None:
    """同一个包如果两个架构解析出了不同版本，只留版本号最大的那一批，免得装出混版。"""
    groups: dict[str, list[Path]] = defaultdict(list)
    for f in wheels.glob("*.whl"):
        groups[wheel_project(f.name)].append(f)
    for proj, files in groups.items():
        versions = {f.name.split("-")[1] for f in files}
        if len(versions) <= 1:
            continue
        keep = max(versions, key=lambda v: tuple(int(x) for x in re.findall(r"\d+", v)))
        for f in files:
            if f.name.split("-")[1] != keep:
                print(f"  ! {proj} 两架构版本不一致（{'/'.join(sorted(versions))}），"
                      f"只留 {keep}，删掉 {f.name}")
                f.unlink()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--py-version", default="3.12", help="目标机 Python 大版本，默认 3.12")
    ap.add_argument("--arch", default="aarch64", choices=sorted(PLATFORMS),
                    help="目标机架构，默认 aarch64")
    ap.add_argument("--out", default=str(OUT_DIR), help="zip 放哪（默认工程同级目录）")
    args = ap.parse_args()

    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    name = f"autoloop-offline-v{version}-linux-{args.arch}"
    stage = ROOT / "build" / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    # 1) 源码
    for d in APP_DIRS:
        src = ROOT / d
        if src.exists():
            print(f"· {d}/ {copy_tree(src, stage / 'app' / d)} 个文件")
    for f in APP_FILES:
        src = ROOT / f
        if src.exists():
            shutil.copy2(src, stage / "app" / f)

    # 2) 依赖：按架构下编译轮子（纯 Python 的一直通用）
    wheels = stage / "wheels"
    wheels.mkdir()
    download_wheels(wheels, args.py_version, ROOT / "requirements.txt",
                    PLATFORMS[args.arch])
    prune_duplicate_versions(wheels)

    # 3) 安装脚本 + 说明（README 用纯 ASCII 名字，免得上游 unzip 版本解出乱码文件名）
    shutil.copy2(ROOT / "deploy" / "offline" / "install.sh", stage / "install.sh")
    (stage / "install.sh").chmod(0o755)
    shutil.copy2(ROOT / "deploy" / "offline" / "README-offline.md", stage / "README-offline.md")

    # 4) 打包：install.sh 要带可执行位（Windows 上的文件模式带不过去，手动写进 zip）
    out = Path(args.out) / f"{name}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(stage.rglob("*")):
            if not p.is_file():
                continue
            rel = (Path(name) / p.relative_to(stage)).as_posix()
            info = zipfile.ZipInfo.from_file(p, rel)
            if p.name.endswith(".sh"):
                info.external_attr = (0o100755 << 16)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, p.read_bytes())
    size_mb = out.stat().st_size / 1024 / 1024
    print(f"\n✓ {out}  ({size_mb:.1f} MB, {len(list(wheels.glob('*.whl')))} 个 wheel)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
