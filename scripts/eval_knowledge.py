"""检索评测：跑 gold set，出 Recall@1 / Recall@5 / MRR / 延迟。

跑法：
  $env:AGENT_AUTOLOOP_HOME="..."; & <venv python> scripts\eval_knowledge.py
可选 --rebuild 重建索引，--show 打印每题结果。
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--limit", type=int, default=5)
    args = ap.parse_args()

    home = os.environ.get("AGENT_AUTOLOOP_HOME") or r"C:\Users\tnt53\Doubao\chats\2026-11-04\new-chat\autoloop-0.22.7-al-home"
    idx_path = os.path.join(home, "knowledge.sqlite3")

    if args.rebuild or not os.path.exists(idx_path):
        idx = LocalIndex(idx_path)
        counts = build(idx, home)
        print("索引重建：", counts)

    r = Retriever(home, fixtures=FX)
    print("外部源：", r.health())

    gold = json.load(open(os.path.join(FX, "goldset.json"), encoding="utf-8"))["items"]
    scored = [g for g in gold if g["expect"]]
    r1 = r5 = 0
    rr = []
    lat = []
    by_route = {}
    fails = []
    for g in gold:
        res = r.search(g["q"], limit=args.limit)
        ids = [h.id for h in res["hits"]]
        lat.append(res["timings"]["total"])
        by_route.setdefault(res["route"], []).append(res["timings"]["total"])
        if not g["expect"]:
            if args.show:
                print("[本地] %-28s -> %s" % (g["q"], ids[:3]))
            continue
        rank = next((i + 1 for i, x in enumerate(ids) if x in g["expect"]), 0)
        if rank == 1:
            r1 += 1
        if 1 <= rank <= args.limit:
            r5 += 1
            rr.append(1.0 / rank)
        else:
            rr.append(0.0)
            fails.append((g["q"], g["expect"], ids[:args.limit], res["route"]))
        if args.show:
            print("[%s] %-28s rank=%s top=%s" % (res["route"], g["q"], rank, ids[:3]))

    n = len(scored)
    print("\n== gold set %d 题（可外部评测 %d 题） ==" % (len(gold), n))
    print("Recall@1 : %.1f%%  (%d/%d)" % (100.0 * r1 / n, r1, n))
    print("Recall@%d : %.1f%%  (%d/%d)" % (args.limit, 100.0 * r5 / n, r5, n))
    print("MRR      : %.3f" % (sum(rr) / n))
    print("延迟 p50/p95/max: %.0f / %.0f / %.0f ms" % (
        statistics.median(lat),
        sorted(lat)[max(0, int(len(lat) * 0.95) - 1)],
        max(lat)))
    print("按路由:", {k: "%.0fms" % statistics.median(v) for k, v in by_route.items()})
    if fails:
        print("\n未命中：")
        for q, exp, got, rt in fails:
            print("  - %-28s 期望 %s | 实得 %s | %s" % (q, exp, got, rt))


if __name__ == "__main__":
    main()
