"""Goal 的关键结果（KR）：定义、校验、进度和重复判断。

一个目标固定 1-10 个 KR；每个 KR 至少配置一种检查方式：
- script_check：跑本地命令，退出码 0 才算脚本通过；
- agent_review：由 Agent 按 KR 标准复核。
两种可以同时配置；同时配置时脚本结果为主判定，Agent 只辅助解释和补充，
不能推翻脚本结果。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from .contract import normalize_path
from .protocol import new_id, now_iso

MAX_KRS = 10
KR_STATUSES = ("pending", "checking", "passed", "failed", "skipped")
KR_CHECK_STATUSES = ("not_run", "passed", "failed")
KR_EVIDENCE_TYPES = ("file", "command", "metric", "artifact", "text", "url")
MAX_KR_TITLE = 240
MAX_KR_TARGET = 300
MAX_KR_COMMAND = 1000
MAX_KR_DETAIL = 2000
MAX_KR_EVIDENCE = 6
MAX_EVIDENCE_TEXT = 1200


def _clean(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def normalize_evidence(raw) -> list[dict]:
    """把复核证据收成可审计的短结构，不接受自由文本堆叠。

    evidence 是“要求 -> 证据”的映射，不是复核意见本身。每条至少要有
    type + ref/result 之一；空证据直接丢弃，不能靠一句“我检查过了”通过。
    """
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:MAX_KR_EVIDENCE]:
        if isinstance(item, str):
            item = {"type": "text", "result": item}
        if not isinstance(item, dict):
            continue
        etype = _clean(item.get("type"), 30).lower()
        if etype not in KR_EVIDENCE_TYPES:
            etype = "text"
        ref = _clean(item.get("ref") or item.get("path") or item.get("command"),
                     MAX_EVIDENCE_TEXT)
        result = _clean(item.get("result") or item.get("output") or item.get("value"),
                        MAX_EVIDENCE_TEXT)
        covers = _clean(item.get("covers") or item.get("requirement"), 300)
        claim = _clean(item.get("claim") or item.get("conclusion"), 500)
        if not (ref or result or covers or claim):
            continue
        out.append({"claim": claim, "type": etype, "ref": ref,
                    "result": result, "covers": covers})
    return out


def _as_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "pass", "passed", "通过", "是"):
        return True
    if text in ("0", "false", "no", "off", "fail", "failed", "不通过", "否"):
        return False
    return default


def normalize_title(value) -> str:
    """KR 去重用的归一化文本：去标点、空白和大小写差异。"""
    return re.sub(r"[\s，。,.、；;：:（）()【】\[\]<>《》\-—_/]+", "",
                  str(value or "").lower())


def normalize_path_list(value, limit: int = 20) -> list[str]:
    """KR 的 covers/guards：精确相对路径，去重保序；不做模糊匹配。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    out, seen = [], set()
    for item in value[:limit]:
        path = normalize_path(item)
        if not path or path in seen:
            continue
        seen.add(path)
        out.append(path)
    return out


@dataclass
class KeyResult:
    id: str
    title: str
    target: str = ""
    required: bool = True
    script_check: bool = False
    agent_review: bool = True
    verify_command: str = ""
    covers: list = field(default_factory=list)
    process: bool = False
    guards: list = field(default_factory=list)
    contract_declared: bool = False
    status: str = "pending"
    script_status: str = "not_run"
    script_detail: str = ""
    agent_status: str = "not_run"
    agent_detail: str = ""
    evidence: list = field(default_factory=list)
    failure_code: str = ""
    gate: bool = False                # 硬门禁：任务间也检查，失败可提前停
    suggested: bool = False
    updated: str = field(default_factory=now_iso)

    @classmethod
    def from_raw(cls, raw: dict, index: int = 0, keep_suggested: bool = False) -> "KeyResult":
        if not isinstance(raw, dict):
            raise ValueError(f"第 {index or '?'} 个 KR 不是对象")
        title = _clean(raw.get("title"), MAX_KR_TITLE)
        if not title:
            raise ValueError(f"第 {index or '?'} 个 KR 缺标题")
        target = _clean(raw.get("target"), MAX_KR_TARGET)
        script_check = _as_bool(raw.get("script_check"), False)
        agent_review = _as_bool(raw.get("agent_review"), not script_check)
        command = _clean(raw.get("verify_command") or raw.get("command"), MAX_KR_COMMAND)
        if script_check and not command:
            raise ValueError(f"KR「{title}」勾了脚本检查，但没有填脚本命令")
        if not script_check and not agent_review:
            # 两种检查都没勾时默认走 Agent 复核，别把「没选」变成保存失败。
            agent_review = True
        required = _as_bool(raw.get("required"), True)
        declared = any(k in raw for k in ("covers", "process", "guards"))
        covers = normalize_path_list(raw.get("covers"))
        guards = normalize_path_list(raw.get("guards"))
        process = _as_bool(raw.get("process"), False)
        if process and covers:
            raise ValueError(f"KR「{title}」是过程指标，不能绑定交付文件（covers）")
        if not process and guards:
            raise ValueError(f"KR「{title}」是产出文件型，不能配置约束文件（guards）")
        gate = _as_bool(raw.get("gate"), False) and script_check
        kr = cls(
            id=_clean(raw.get("id"), 80) or new_id("kr"),
            title=title, target=target, required=required,
            script_check=script_check, agent_review=agent_review,
            verify_command=command,
            covers=covers, process=process, guards=guards,
            contract_declared=declared,
            status=_clean(raw.get("status"), 40) if raw.get("status") in KR_STATUSES else "pending",
            script_status=(_clean(raw.get("script_status"), 40)
                           if raw.get("script_status") in KR_CHECK_STATUSES else "not_run"),
            script_detail=_clean(raw.get("script_detail"), MAX_KR_DETAIL),
            agent_status=(_clean(raw.get("agent_status"), 40)
                          if raw.get("agent_status") in KR_CHECK_STATUSES else "not_run"),
            agent_detail=_clean(raw.get("agent_detail"), MAX_KR_DETAIL),
            evidence=normalize_evidence(raw.get("evidence")),
            failure_code=_clean(raw.get("failure_code"), 80),
            gate=gate,
            suggested=bool(raw.get("suggested")) if keep_suggested else False,
            updated=_clean(raw.get("updated"), 40) or now_iso(),
        )
        return kr

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "target": self.target,
            "required": self.required, "script_check": self.script_check,
            "agent_review": self.agent_review,
            "verify_command": self.verify_command,
            "covers": list(self.covers or []),
            "process": self.process,
            "guards": list(self.guards or []),
            "contract_declared": self.contract_declared,
            "status": self.status,
            "script_status": self.script_status,
            "script_detail": self.script_detail,
            "agent_status": self.agent_status,
            "agent_detail": self.agent_detail,
            "evidence": list(self.evidence or []),
            "failure_code": self.failure_code,
            "gate": self.gate,
            "suggested": self.suggested,
            "updated": self.updated,
        }

    def view(self, public: bool = False) -> dict:
        data = {
            "id": self.id, "title": self.title, "target": self.target,
            "required": self.required, "script_check": self.script_check,
            "agent_review": self.agent_review,
            "covers": list(self.covers or []),
            "process": self.process,
            "guards": list(self.guards or []),
            "status": self.status,
            "script_status": self.script_status,
            "agent_status": self.agent_status,
            "evidence_count": len(self.evidence or []),
            "failure_code": self.failure_code,
            "gate": self.gate,
        }
        if not public:
            data["verify_command"] = self.verify_command
            data["script_detail"] = self.script_detail
            data["agent_detail"] = self.agent_detail
            data["evidence"] = list(self.evidence or [])
        return data


def normalize_krs(raw_list, limit: int = MAX_KRS) -> list[KeyResult]:
    if not isinstance(raw_list, list):
        raise ValueError("KR 必须是列表")
    if not raw_list:
        raise ValueError("至少配置 1 个关键结果")
    if len(raw_list) > limit:
        raise ValueError(f"关键结果最多 {limit} 个")
    out = []
    ids = set()
    for i, raw in enumerate(raw_list, start=1):
        kr = KeyResult.from_raw(raw, i, keep_suggested=False)
        if kr.id in ids:
            kr.id = new_id("kr")
        ids.add(kr.id)
        out.append(kr)
    if not any(kr.required for kr in out):
        raise ValueError("至少保留 1 个必选 KR")
    return out


def load_krs(raw_list) -> list[KeyResult]:
    if not isinstance(raw_list, list):
        return []
    out = []
    for raw in raw_list:
        try:
            out.append(KeyResult.from_raw(raw, keep_suggested=True))
        except ValueError:
            continue
    return out[:MAX_KRS]


def definition_text(scope: str = "", timeline: str = "", cost: str = "",
                    quality: str = "", boundary: str = "") -> str:
    parts = []
    for label, value in (("范围", scope), ("时间", timeline), ("成本", cost),
                         ("质量", quality), ("执行边界", boundary)):
        value = _clean(value, 6000)
        if value:
            parts.append(f"{label}：{value}")
    return "\n".join(parts)[:6000]


def acceptance_text(krs: Iterable[KeyResult]) -> str:
    items = list(krs)
    lines = []
    for i, kr in enumerate(items, start=1):
        mark = "必选" if kr.required else "可选"
        lines.append(f"KR{i}（{mark}）：{kr.title}"
                     + (f"（目标值：{kr.target}）" if kr.target else ""))
    if not lines:
        return ""
    return "目标完成需满足：" + "；".join(lines)


def progress(krs: Iterable[KeyResult], public: bool = False) -> dict:
    items = list(krs)
    total = len(items)
    passed = sum(1 for kr in items if kr.status == "passed")
    required = [kr for kr in items if kr.required]
    required_total = len(required)
    required_passed = sum(1 for kr in required if kr.status == "passed")
    pct = int(round(required_passed * 100.0 / required_total)) if required_total else 0
    return {
        "total": total,
        "passed": passed,
        "required_total": required_total,
        "required_passed": required_passed,
        "percent": pct,
        "failed": sum(1 for kr in items if kr.status == "failed"),
        "pending": sum(1 for kr in items if kr.status in ("pending", "checking")),
    }


def _has_key_overlap(title_norm: str, keys: Iterable[str]) -> int:
    return sum(1 for key in keys if normalize_title(key) in title_norm)


def _is_subsequence(short: str, long: str) -> bool:
    """短标题的字符是否按顺序都能在长标题里找到。"""
    pos = 0
    for ch in long:
        if pos < len(short) and ch == short[pos]:
            pos += 1
    return pos == len(short)


def is_duplicate(candidate: KeyResult | dict, existing: Iterable[KeyResult | dict]) -> bool:
    """判断候选 KR 是否和已有 KR 语义重复。

    规则：标题完全相同、包含关系（>=8 字）或 2 个以上关键短语命中。
    这里不追求语义模型，先把明显的同义、换措辞重复挡住。
    """
    c_title = normalize_title(candidate.title if isinstance(candidate, KeyResult)
                              else candidate.get("title"))
    c_keys = candidate.get("keys") if isinstance(candidate, dict) else None
    if not c_title:
        return True
    for item in existing:
        if isinstance(item, KeyResult):
            e_title = normalize_title(item.title)
        else:
            e_title = normalize_title(item.get("title"))
        if not e_title:
            continue
        if c_title == e_title:
            return True
        if len(e_title) >= 8 and (e_title in c_title or c_title in e_title):
            return True
        short, long = sorted((c_title, e_title), key=len)
        if (len(short) >= 5 and len(short) / max(1, len(long)) >= 0.45
                and _is_subsequence(short, long)):
            return True
        if c_keys and _has_key_overlap(c_title, c_keys) >= 2:
            return True
    return False


def filter_suggestions(existing: Iterable[KeyResult | dict], candidates: Iterable[dict],
                       limit: int) -> list[KeyResult]:
    """过滤 Agent 建议：避开已有 KR，也避开本次已选中的建议。"""
    existing_items = list(existing)
    out: list[KeyResult] = []
    for raw in candidates:
        if len(out) >= limit:
            break
        try:
            kr = KeyResult.from_raw(raw, keep_suggested=True)
        except ValueError:
            continue
        if kr.script_check and not kr.verify_command:
            continue
        if is_duplicate(kr, existing_items + out):
            continue
        kr.suggested = True
        out.append(kr)
    return out
