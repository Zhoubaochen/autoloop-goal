"""全局虚拟环境：凡是执行 python 脚本，优先用配置里的虚拟环境。

配置项是 config.json 的 ``pythonVenv``（系统参数页「Python 虚拟环境」）。
``venv.configure(path)`` 在每次加载配置后调用一次，之后：

- ``venv.python()``：拿到该环境的解释器路径（没配/env 坏了时回退 ``sys.executable``）
- ``venv.env(base)``：把该环境的 ``bin`` 前置进 PATH 并设 ``VIRTUAL_ENV``，
  命令里写 ``python`` / ``python3`` 都会落到它上面

坏路径不静默：``resolve()`` 会带回 error，检查点直接报错，Agent 执行只告警
（不因为一个配置失误把所有任务卡死）。
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

_VENV = ""


def configure(path: str) -> None:
    global _VENV
    _VENV = str(path or "").strip()


def configured() -> str:
    return _VENV


def interpreter(path: str = "") -> Path | None:
    """找虚拟环境里的解释器；目录不对返回 None。"""
    text = str(path or _VENV or "").strip()
    if not text:
        return None
    base = Path(text).expanduser()
    for rel in (("bin", "python3"), ("bin", "python"), ("Scripts", "python.exe")):
        candidate = base.joinpath(*rel)
        if candidate.is_file():
            return candidate
    return None


def _shim_dir(base: Path, interp: Path) -> Path | None:
    """有些虚拟环境只有 bin/python3、没有 bin/python。补一个名为 python 的包装脚本，
    免得命令里写 python 时一路搜到 /usr/bin/python（就是「no module named」的来源）。

    只能做包装脚本、不能做符号链接：CPython 会顺着符号链接找到基础解释器，
    那样 sys.prefix 又跑回系统 Python，venv 等于没生效。
    """
    if os.name == "nt":
        return None
    if (base / "bin" / "python").exists():
        return None
    shim = Path(tempfile.gettempdir()) / ("autoloop-venv-" + hashlib.sha256(str(base).encode()).hexdigest()[:10])
    body = f'#!/bin/sh\nexec "{interp}" "$@"\n'
    target = shim / "python"
    try:
        if target.exists() and target.read_text(encoding="utf-8") == body:
            return shim
        shim.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        target.chmod(0o755)
        return shim
    except OSError:
        return None


def resolve(path: str = "") -> dict:
    """返回 {python, env, venv, error}；error 非空表示配置坏了，调用方决定是报错还是告警。"""
    text = str(path or _VENV or "").strip()
    if not text:
        return {"python": sys.executable, "env": None, "venv": "", "error": ""}
    base = Path(text).expanduser()
    interp = interpreter(text)
    if interp is None:
        return {"python": sys.executable, "env": None, "venv": str(base),
                "error": f"虚拟环境不可用：{base} 下找不到解释器（应为 bin/python3 或 Scripts/python.exe）"}
    env = dict(os.environ)
    env["VIRTUAL_ENV"] = str(base)
    prefix = str(interp.parent)
    shim = _shim_dir(base, interp)
    if shim is not None:
        prefix = str(shim) + os.pathsep + prefix
    env["PATH"] = prefix + os.pathsep + env.get("PATH", "")
    env.pop("PYTHONHOME", None)
    return {"python": str(interp), "env": env, "venv": str(base), "error": ""}


def env(base: dict | None = None) -> tuple[dict, str]:
    """在给定环境（默认 os.environ）上叠加虚拟环境；返回 (env, error)。"""
    target = dict(base if base is not None else os.environ)
    info = resolve()
    if info["error"]:
        return target, info["error"]
    if not info["env"]:
        return target, ""
    target["VIRTUAL_ENV"] = info["env"]["VIRTUAL_ENV"]
    target["PATH"] = info["env"]["PATH"]
    target.pop("PYTHONHOME", None)
    return target, ""


def prompt_note() -> str:
    """给 Agent 的一小段环境说明；没配虚拟环境时返回空串，不占提示词。"""
    text = configured()
    if not text:
        return ""
    base = Path(text).expanduser()
    if interpreter(text) is None:
        return ("[Python 环境] 配置的虚拟环境当前不可用，本轮退回系统 python；"
                "如果命令报缺包，先说要装什么，不要自己新建虚拟环境。")
    return (
        f"[Python 环境] 本机所有 python 脚本都用虚拟环境 `{base}` 里的解释器："
        "PATH 上的 `python`、`python3`、`pip` 已指向它，命令里直接写 python3 即可，不要写系统 python 的绝对路径。"
        "不要自己新建、不要 activate 别的虚拟环境、不要 `pip install --user` 装到系统；"
        "缺依赖就直接 `pip install <包>`，会装进这个环境。验收检查点也在同一个环境里跑，"
        "所以你自己装的包，验收脚本一定能 import 到。"
    )
