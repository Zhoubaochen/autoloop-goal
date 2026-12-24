"""知识检索的公共部分：一条命中长什么样、中文怎么切、多路结果怎么融合。

为什么不直接上向量库：现在的数据量（几千条）用 SQLite FTS5 足够，
加一层向量会多一个常驻进程和一个"索引和真数据不一致"的坑。
等单库超过十万条、或明显感觉"关键词搜不中同义说法"再加向量层。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, List, Optional

# 可信层级：人拍板 > 运行证据 > agent 推断。排序和答案标注都用它，
# 否则检索会把 agent 上次猜错的结论当成依据再答一遍。
TRUST_WEIGHT = {
    "user_pinned": 1.0,
    "worker_evidence": 0.9,
    "agent_claim": 0.65,
}

_CJK = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")


def seg(text: str) -> str:
    """把中文拆成单字（前后加空格），英文/数字按原样保留。

    这样配合 FTS5 的 unicode61 分词器，再用「短语查询」就能得到
    近似「子串精确匹配」的效果 —— 中文不需要额外分词依赖，
    而且两字词（"分享"）也能命中。
    """
    if not text:
        return ""
    t = str(text).lower()
    t = _CJK.sub(r" \1 ", t)
    t = re.sub(r"[^\w\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def phrase(text: str) -> str:
    """把查询词变成一个 FTS5 短语，等价于子串匹配。"""
    s = seg(text)
    if not s:
        return ""
    return '"%s"' % s.replace('"', "")


def or_terms(text: str) -> str:
    """兜底：整串找不到时，按词/单字做 OR，放宽召回。"""
    parts = [p for p in seg(text).split(" ") if p]
    if not parts:
        return ""
    return " OR ".join('"%s"' % p for p in parts)


def recency_boost(ts: str, half_life_days: float = 90.0) -> float:
    """越近越有用；解析不了时间就当中间值，不给惩罚。"""
    t = _parse_ts(ts)
    if not t:
        return 0.5
    days = max(0.0, (datetime.now() - t).total_seconds() / 86400.0)
    return math.exp(-days / half_life_days)


def _parse_ts(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    s = str(ts).strip().replace("Z", "").replace("T", " ")
    if "." in s:
        s = s.split(".")[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[: len(fmt) + 2].strip(), fmt)
        except Exception:
            continue
    return None


@dataclass
class Hit:
    """一条检索结果。所有源都返回这个形状，融合层才不用分情况。"""

    id: str                  # source:ext_id，全局唯一
    source: str              # local / excel / wiki / gitee
    title: str
    snippet: str = ""
    ts: str = ""
    url: str = ""            # 能点回去的链接（深链/文件路径/仓库路径）
    score: float = 0.0
    trusted: str = "agent_claim"
    meta: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "id": self.id, "source": self.source, "title": self.title,
            "snippet": self.snippet, "ts": self.ts, "url": self.url,
            "score": round(self.score, 4), "trusted": self.trusted,
        }


# ---------------------------------------------------------------- 相关度
# 疑问词和虚词不参与覆盖度计算，否则"是/的/怎/么"这些字会让任何文本都"命中"。
STOP_CHARS = set("的了吗呢吧啊呀么是在有和与或及等对把被让给就都也还这那些个条次过要会能可请帮我你他它下里上下怎什哪些多少谁哪为以于之其中")

CJK_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
LATIN_WORD = re.compile(r"[a-z0-9_]{2,}")


def q_tokens(q: str) -> List[str]:
    """把查询切成「内容单元」：中文单字 + 英文/数字词，去重去虚词。"""
    t = (q or "").lower()
    out: List[str] = []
    for tok in CJK_CHAR.findall(t) + LATIN_WORD.findall(t):
        if tok in STOP_CHARS or tok in out:
            continue
        out.append(tok)
    return out


def q_bigrams(q: str) -> List[str]:
    """查询里的中文相邻二字。单字覆盖只能证明"字都在"，
    加上二字覆盖率才能区分"已合并"和"已…合…并"散在文中的假命中。"""
    s = (q or "").lower()
    grams: List[str] = []
    for run in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", s):
        for i in range(len(run) - 1):
            g = run[i:i + 2]
            if g[0] in STOP_CHARS and g[1] in STOP_CHARS:
                continue
            if g not in grams:
                grams.append(g)
    return grams


def run_cover(q: str, text: str) -> float:
    """连续命中率：把查询里"连着的两个字以上"在文本里找到的，占内容字数的比例。

    这是给中文短查询兜底的：用户问"日历空白的问题怎么定位的"，
    文档里写"日历整页空白"，单字覆盖和二字覆盖都被「问题/后来/定位」
    这些没落地的词拉低，但连续命中「日历」「空白」说明就是这一段。
    散落单字不算 —— 那正是需要被排除的假命中。
    """
    s = (q or "").lower()
    t = (text or "").lower()
    if not s or not t:
        return 0.0
    total = matched = i = 0
    while i < len(s):
        ch = s[i]
        if not re.match(r"[\w\u3400-\u4dbf\u4e00-\u9fff]", ch) or ch in STOP_CHARS:
            i += 1
            continue
        best = 0
        for j in range(len(s), i + 1, -1):
            if s[i:j] in t:
                best = j - i
                break
        if best >= 2:
            matched += best
            total += best
            i += best
        else:
            total += 1
            i += 1
    return round(matched / total, 4) if total else 0.0


def cover(q: str, text: str) -> float:
    """查询里的内容有多少真的出现在这段文本里。

    单字覆盖 45% + 连续命中 55%。单字管"字都在"，连续命中管"是同一句话"，
    这是跨源唯一可比的信号：FTS 的 bm25、外部接口的 score 量纲各不相同，
    直接混在一起排就是"谁家分数大谁赢"，跟相关性无关。
    """
    toks = q_tokens(q)
    if not toks or not text:
        return 0.0
    t = text.lower()
    uni = sum(1 for k in toks if k in t) / len(toks)
    run = run_cover(q, text)
    c = 0.45 * uni + 0.55 * run
    if (q or "").strip().lower() in t:      # 整串命中，直接判强相关
        c = min(1.0, c + 0.35)
    return round(c, 4)


def relevance(cover_v: float, trusted: str = "agent_claim", ts: str = "",
              bonus: float = 0.0) -> float:
    """统一打分量纲：内容覆盖 62% + 可信层级 20% + 新鲜度 10% + 场景加分。"""
    return (0.62 * cover_v
            + 0.20 * TRUST_WEIGHT.get(trusted, 0.65)
            + 0.10 * recency_boost(ts)
            + bonus)


# ---------------------------------------------------------------- 融合
def blend(groups: Iterable[List[Hit]], limit: int = 8,
          priors: Optional[dict] = None, per_source: int = 3) -> List[Hit]:
    """合并多路结果：同一 id 取最高分，再按来源配额防止单源刷榜。

    不用 rank-only 的 RRF 做主排序：几个源的内容彼此不重叠时，
    RRF 退化成"谁排第一谁靠前"，等于没融合。RRF 只留着做兜底 tie-break。
    """
    priors = priors or {}
    best: dict = {}
    rank_bonus: dict = {}
    for hits in groups:
        for rank, h in enumerate(hits, start=1):
            s = h.score * priors.get(h.source, 1.0)
            rank_bonus[h.id] = rank_bonus.get(h.id, 0.0) + 1.0 / (60 + rank)
            cur = best.get(h.id)
            if cur is None:
                best[h.id] = h
                h.score = s
            else:
                cur.score = max(cur.score, s)
                cur.meta = {**cur.meta, **{k: v for k, v in h.meta.items() if k not in cur.meta}}

    items = sorted(best.values(), key=lambda x: (x.score, rank_bonus.get(x.id, 0)), reverse=True)
    out: List[Hit] = []
    used: dict = {}
    for h in items:                          # 先按配额取一轮
        if used.get(h.source, 0) >= per_source:
            continue
        out.append(h)
        used[h.source] = used.get(h.source, 0) + 1
        if len(out) >= limit:
            return out
    for h in items:                          # 不够再放开配额补齐
        if h not in out:
            out.append(h)
            if len(out) >= limit:
                break
    return out


def rrf_fuse(groups: Iterable[List[Hit]], k: int = 60, limit: int = 8) -> List[Hit]:
    """纯名次融合，保留给「同一批文档被多个源重复返回」的场景。"""
    agg: dict = {}
    for hits in groups:
        for rank, h in enumerate(hits, start=1):
            item = agg.get(h.id)
            if item is None:
                item = Hit(**{**h.__dict__, "score": 0.0})
                item.meta = dict(h.meta)
                agg[h.id] = item
            item.score += 1.0 / (k + rank)

    out = list(agg.values())
    out.sort(key=lambda x: x.score, reverse=True)
    return out[:limit]


class KnowledgeSource:
    """一个知识源的统一接口。接真源（Confluence/WPS/CNB）时只换实现，不动调用方。

    account 参数先占位：现在连接器是"配谁用谁"（shared），
    将来要按人授权（per_user）时，这里把提问者的凭据传进来即可。
    """

    name = "base"
    weight = 1.0

    def search(self, q: str, limit: int = 5, since: str = "", account: str = "") -> List[Hit]:
        raise NotImplementedError

    def fetch(self, ext_id: str) -> str:
        raise NotImplementedError

    def health(self) -> dict:
        return {"ok": True, "name": self.name}

def trim_chat(hits: List[Hit], keep: int = 2) -> List[Hit]:
    """会话条在结果里最多留 `keep` 条，内容重复的只留一条。

    同一个问题问过几遍，就有一串一字不差的会话消息（cover=1.0）排在文档前面，
    卡片一屏全是"我之前说过的话"。会话是过程记录，结论该由文档/规则来出。
    只在还有别的来源时才裁：纯上下文的追问（"刚才那个呢"）本来就只有会话可给。
    """
    others = [h for h in hits if h.source != "local" or (h.meta or {}).get("kind") != "chat"]
    chats = [h for h in hits if h.source == "local" and (h.meta or {}).get("kind") == "chat"]
    if not others:
        return hits
    out: List[Hit] = []
    seen = set()
    for h in hits:
        if h.source == "local" and (h.meta or {}).get("kind") == "chat":
            key = re.sub(r"\s+", "", (h.title or "") + (h.snippet or ""))[:80]
            if key in seen:
                continue
            if sum(1 for x in out if x.source == "local" and (x.meta or {}).get("kind") == "chat") >= keep:
                continue
            seen.add(key)
        out.append(h)
    return out
