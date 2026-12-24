"""检索评测：gold set（同源）+ holdout（非同源），出 Recall@1 / Recall@5 / MRR / 延迟。

为什么要两套：
- goldset.json 的题是从语料里反写的，词都撞得上，分数天然漂亮，只能防退化；
- holdout.json 的题换了说法、不复用页面措辞，才能看出「换个问法还能不能找到」。
两个数字一起看：差距大说明系统过度依赖原词，泛化不行。

跑法：
  $env:AGENT_AUTOLOOP_HOME="<干净的临时目录>"; & <venv python> scripts\eval_knowledge.py --rebuild --set all
可选 --set gold|holdout，--show 打印逐题名次。
注意：评测必须用干净 home，真实 home 里几百条会话会抢位，数字不准。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from autoloop.factory.knowledge.index import LocalIndex, build  # noqa: E402
from autoloop.factory.knowledge.retrieve import Retriever  # noqa: E402

FX = os.path.join(ROOT, "knowledge", "fixtures")
SETS = {"gold": "goldset.json", "holdout": "holdout.json"}


def run_set(name, items, r, limit, show):
    scored = [g for g in items if g.get("expect")]
    r1 = r5 = 0
    rr = []
    lat = []
    by_route = {}
    fails = []
    for g in items:
        res = r.search(g["q"], limit=limit)
        ids = [h.id for h in res["hits"]]
        lat.append(res["timings"]["total"])
        by_route.setdefault(res["route"], []).append(res["timings"]["total"])
        if not g.get("expect"):
            if show:
                print("[本地] %-30s -> %s" % (g["q"], ids[:3]))
            continue
        rank = next((i + 1 for i, x in enumerate(ids) if x in g["expect"]), 0)
        if rank == 1:
            r1 += 1
        if 1 <= rank <= limit:
            r5 += 1
            rr.append(1.0 / rank)
        else:
            rr.append(0.0)
            fails.append((g["q"], g["expect"], ids[:limit], res["route"]))
        if show:
            print("[%s] %-30s rank=%s top=%s" % (res["route"], g["q"], rank, ids[:3]))

    n = max(1, len(scored))
    out = {
        "total": len(items), "scored": len(scored),
        "r1": r1, "r5": r5, "mrr": sum(rr) / n,
        "p50": statistics.median(lat) if lat else 0,
        "p95": sorted(lat)[max(0, int(len(lat) * 0.95) - 1)] if lat else 0,
        "max": max(lat) if lat else 0,
        "routes": {k: statistics.median(v) for k, v in by_route.items()},
        "fails": fails,
    }
    print("\n== %s %d 题（可评测 %d 题） ==" % (name, out["total"], out["scored"]))
    print("Recall@1 : %.1f%%  (%d/%d)" % (100.0 * r1 / n, r1, n))
    print("Recall@%d : %.1f%%  (%d/%d)" % (limit, 100.0 * r5 / n, r5, n))
    print("MRR      : %.3f" % out["mrr"])
    print("延迟 p50/p95/max: %.0f / %.0f / %.0f ms" % (out["p50"], out["p95"], out["max"]))
    print("按路由:", {k: "%.0fms" % v for k, v in out["routes"].items()})
    if fails:
        print("未命中：")
        for q, exp, got, rt in fails:
            print("  - %-30s 期望 %s | 实得 %s | %s" % (q, exp, got, rt))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--set", default="all", choices=["all", "gold", "holdout"])
    args = ap.parse_args()

    home = os.environ.get("AGENT_AUTOLOOP_HOME") or r"C:\Users\tnt53\Doubao\chats\2026-11-04\new-chat\autoloop-0.22.7-al-home"
    idx_path = os.path.join(home, "knowledge.sqlite3")

    if args.rebuild or not os.path.exists(idx_path):
        idx = LocalIndex(idx_path)
        counts = build(idx, home)
        print("索引重建：", counts)

    r = Retriever(home, fixtures=FX)
    print("外部源：", r.health())

    names = ["gold", "holdout"] if args.set == "all" else [args.set]
    out = {}
    for name in names:
        p = os.path.join(FX, SETS[name])
        if not os.path.exists(p):
            print("\n跳过 %s：没有 %s" % (name, p))
            continue
        items = json.load(open(p, encoding="utf-8"))["items"]
        out[name] = run_set(name, items, r, args.limit, args.show)

    if len(out) == 2:
        g, h = out["gold"], out["holdout"]
        print("\n== 同源 vs 非同源 ==")
        print("Recall@1  %5.1f%%  ->  %5.1f%%   (差 %+.1f)"
              % (100.0 * g["r1"] / max(1, g["scored"]),
                 100.0 * h["r1"] / max(1, h["scored"]),
                 100.0 * (h["r1"] / max(1, h["scored"]) - g["r1"] / max(1, g["scored"]))))
        print("Recall@%d  %5.1f%%  ->  %5.1f%%"
              % (args.limit,
                 100.0 * g["r5"] / max(1, g["scored"]),
                 100.0 * h["r5"] / max(1, h["scored"])))
        print("差距大（>15 个点）说明模型在抄原词，不是在理解问句。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
