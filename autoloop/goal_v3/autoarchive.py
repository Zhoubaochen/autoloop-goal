"""自动归档的准入判断：脚本验收 met 之后，能不能不经人拍板直接归档。

为什么要把判断集中在一个纯函数里：自动归档是「把人工从流程里摘掉」，一旦判断
写散在 service 里，谁都说不清某个目标为什么被自动归档、为什么又被拦下。这里
只回答一个问题，并给出拦下的原因，页面直接展示这段原因。

三道闸，必须同时满足（任一条不满足就退回 awaiting_user，绝不静默）：

1. **全局总开关**：config.json 的 ``autoArchive`` 为 true，且 ``autoArchiveDirs``
   白名单非空。默认关闭——没配白名单等于没授权。
2. **目录白名单**：目标的工作目录必须落在白名单目录内（前缀按路径段判断，
   ``/data/app`` 不会命中 ``/data/app-old``）。计费、认证、凭据这类目录只要不进
   白名单，就永远走人工。
3. **检查类型**：只允许 ``command`` 与 ``file``。``metric`` 一律不自动归档——
   阈值型指标最容易出现「刚好压线算通过」的模糊判定，那种绿灯不该配自动权限。

复核报告只作参考，不参与准入：`review` 可能失败、可能没跑，把它当成必要条件
会让自动归档变成"复核超时就永远卡住"。人要看的是这三道闸为什么放行。
"""

from __future__ import annotations

from pathlib import PurePath

from ..config import path_under

ALLOWED_TYPES = ("command", "file")


def _dir_reason(cwd: str, dirs: list[str]) -> str:
    if not dirs:
        return "未配置 autoArchiveDirs 白名单，自动归档整体不可用"
    for d in dirs:
        if path_under(cwd, d):
            return ""
    return f"工作目录不在白名单内：{cwd}"


def can_auto_archive(goal: dict, enabled: bool, dirs: list[str]) -> tuple[bool, str]:
    """返回 (是否允许自动归档, 不允许的原因)；允许时原因为空串。"""
    if not enabled:
        return False, "全局 autoArchive 未开启"
    if not goal.get("autoArchive"):
        return False, "目标未勾选自动归档"
    cwd = str(goal.get("cwd") or "").strip()
    if not cwd:
        return False, "目标没有工作目录"
    reason = _dir_reason(cwd, [str(d) for d in (dirs or [])])
    if reason:
        return False, reason
    checks = goal.get("checks") or []
    if not checks:
        return False, "目标没有检查项"
    for c in checks:
        kind = str((c or {}).get("type") or "").strip().lower()
        cid = str((c or {}).get("id") or "?")
        if kind not in ALLOWED_TYPES:
            return False, (f"检查 {cid} 类型为 {kind or '未知'}；"
                           "只有 command / file 才允许自动归档")
        if not str((c or {}).get("target") or "").strip():
            return False, f"检查 {cid} 没有通过条件"
    return True, ""


def normalise_dirs(value) -> list[str]:
    """把配置里的白名单规整成去重、去空、绝对化前缀的列表。"""
    out: list[str] = []
    for raw in value or []:
        text = str(raw or "").strip()
        if not text:
            continue
        if not PurePath(text).is_absolute():
            continue
        text = text.rstrip("/\\") or text
        if text not in out:
            out.append(text)
    return out
