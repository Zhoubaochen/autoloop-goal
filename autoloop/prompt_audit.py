"""提示词审计：找出“结构过载”，也就是删了不损失信息的那部分。

依据 Anthropic《Unhobbling agent harnesses》的八类反模式，这里只做能静态判定的四条，
外加一个包裹占比——因为能一眼看出来的问题，比需要跑基准的问题更值得先修：

1. 重复句：同一句话在一个提示词里出现两遍以上（重复提醒也是成本）；
2. 强化词：必须 / 务必 / 严格 / IMPORTANT / MUST / CRITICAL，属于未校准的投入信号；
3. 固定步骤：第一步 / 按顺序 / 先…再…，把解法写死，模型自己能找更好的路径；
4. 超长段落：单段超过 300 字，通常是“工具说明书”，该挪进 skill 或在调用点说；
5. 包裹占比：给一条真实规则的正文配平，看纪律 / 约定 / 事实是否比任务本身还长。

审计只报问题，不改文本——删减要人看过再动手，否则容易顺手把安全边界删掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict

# 句子切分：中文句号、分号、换行都当边界；代码块和 JSON 示例不参与
_SENT_SPLIT = re.compile(r"[。；\n]")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

BOOSTER_RE = re.compile(r"(IMPORTANT|MUST|CRITICAL|必须|务必|一定要|严格|严禁|立刻|马上)")
FIXED_STEP_RE = re.compile(r"(第一步|第二步|第三步|按顺序|依次|逐条执行|先.{1,14}再)")

# 单段超过这么多字就提示拆分
LONG_PARA = 300
# 包裹（系统提示词 + 纪律 + 约定 + 事实）占整体提示词的比例警戒线
OVERHEAD_WARN = 0.75
# 短于此长度的句子不做重复判定，避免 “没有事项写 {}。” 这类必要重复被误报
MIN_DUP_LEN = 8


@dataclass
class Finding:
    level: str      # P0 必修 / P1 建议 / P2 参考
    kind: str       # 重复句 / 强化词 / 固定步骤 / 超长段落 / 包裹占比
    where: str
    excerpt: str
    why: str


def _strip_fences(text: str) -> str:
    """去掉代码块，示例 JSON 里的内容不参与审计。"""
    return _FENCE_RE.sub("\n", text or "")


def _sentences(text: str) -> list[str]:
    out = []
    for raw in _SENT_SPLIT.split(_strip_fences(text)):
        s = raw.strip().lstrip("-*·• ").strip()
        if s:
            out.append(s)
    return out


def _norm(s: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", s)


def audit_text(text: str, where: str) -> list[Finding]:
    """审计一段提示词文本，返回发现的问题（可能为空）。"""
    findings: list[Finding] = []
    body = text or ""
    if not body.strip():
        return findings

    # 1) 重复句
    seen: dict[str, int] = {}
    for s in _sentences(body):
        key = _norm(s)
        if len(key) < MIN_DUP_LEN:
            continue
        seen[key] = seen.get(key, 0) + 1
    for key, n in seen.items():
        if n >= 2:
            findings.append(Finding(
                "P1", "重复句", where, key[:40] + ("…" if len(key) > 40 else ""),
                f"同一句出现 {n} 次；重复提醒本身也占注意力，留一次最强的位置即可"))

    # 2) 强化词
    boosters = BOOSTER_RE.findall(body)
    if len(boosters) >= 3:
        findings.append(Finding(
            "P1", "强化词", where, "、".join(sorted(set(boosters)))[:60],
            f"共 {len(boosters)} 处；投入程度该用 effort 参数控制，"
            "而不是靠形容词，形容词是不校准的"))

    # 3) 固定步骤
    for m in FIXED_STEP_RE.finditer(body):
        findings.append(Finding(
            "P2", "固定步骤", where, m.group(0),
            "除非顺序或完整性真的重要，写成完成标准让模型自己找路径"))

    # 4) 超长段落（按空行分段）
    for para in re.split(r"\n\s*\n", body):
        p = para.strip()
        if len(p) > LONG_PARA:
            findings.append(Finding(
                "P1", "超长段落", where, p[:30] + "…",
                f"单段 {len(p)} 字；长段多是工具说明书，挪到 skill 里按需加载更省"))

    return findings


def audit_stack(system_prompt: str, contract: str, discipline: str,
                browser_discipline: str = "", sample_rule: str = "") -> list[Finding]:
    """审计整套拼装层，并给出包裹占比。"""
    all_findings: list[Finding] = []
    for where, text in (("系统提示词", system_prompt),
                        ("输出约定", contract),
                        ("执行纪律", discipline),
                        ("浏览器纪律", browser_discipline)):
        all_findings.extend(audit_text(text, where))

    if sample_rule.strip():
        from .automation import build_automation_prompt
        from .protocol import with_contract
        wrapper = len(build_automation_prompt("", "", False,
                                              discipline=discipline,
                                              browser_discipline=browser_discipline))
        total = len(with_contract(
            build_automation_prompt(sample_rule, "", False,
                                    discipline=discipline,
                                    browser_discipline=browser_discipline),
            system_prompt=system_prompt, contract=contract))
        ratio = (total - len(sample_rule)) / total if total else 0
        # 几十个字的规则天然不可能摊薄包裹，别拿它吓人；样板太短只报绝对量
        level = "P0" if (len(sample_rule) >= 80 and ratio >= OVERHEAD_WARN) else "P1"
        all_findings.append(Finding(
            level, "包裹占比", "整条提示词",
            f"{total} 字，其中包裹 {total - len(sample_rule)} 字（{ratio:.0%}）",
            f"固定包裹 {wrapper} 字随每条规则重复出现；样板正文越短，占比越失真，"
            "所以只对 80 字以上的规则判 P0"))
    return all_findings


def to_json(findings: list[Finding]) -> str:
    import json
    return json.dumps([asdict(f) for f in findings], ensure_ascii=False, indent=2)
