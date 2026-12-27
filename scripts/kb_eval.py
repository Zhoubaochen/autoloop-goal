"""拿评测集给检索打分：recall@1 / recall@5 / MRR。

用法（在仓库根目录）：

    python3 scripts/kb_eval.py                 # 打分
    python3 scripts/kb_eval.py --list          # 看集子里有什么、哪条还没标
    python3 scripts/kb_eval.py --baseline out.json   # 存一份基线，以后对比

评测集在数据目录 `state/kb_eval/questions.jsonl`，一条一行：

    {"q": "分享链接怎么作废", "expect": ["wiki:p001"], "fp": "807cc6f468dd"}

`expect` 是「应该被搜到的那条（或几条）的 id」——卡片左下角那串就是。
没填 expect 的条目不计分（还没打标），只在报告里数出来。

这个脚本只跑检索、不跑 Agent：比的是「能不能把对的资料捞上来」，
和回答写得好不好是两件事。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def home_dir() -> Path:
    got = os.environ.get("AGENT_AUTOLOOP_HOME") or os.environ.get("AUTOLOOP_HOME") or ""
    if got:
        return Path(got).expanduser()
    try:
        from autoloop.config import home_dir as _hd
        return Path(_hd())
    except Exception:      # noqa: BLE001
        return Path.home() / ".autoloop"


def questions_path(home: Path) -> Path:
    return home / "state" / "kb_eval" / "questions.jsonl"


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:      # noqa: BLE001
            continue
        if isinstance(row, dict) and str(row.get("q") or "").strip():
            out.append(row)
    return out


def score(rows: list[dict], retriever) -> dict:
    graded = [r for r in rows if [str(x) for x in (r.get("expect") or []) if str(x).strip()]]
    hit1 = hit5 = 0
    rr = 0.0
    detail = []
    for row in graded:
        want = {str(x).strip() for x in row["expect"] if str(x).strip()}
        got = []
        try:
            res = retriever.search(str(row["q"]), limit=10)
            got = [h.id for h in (res.get("hits") or [])]
        except Exception as exc:      # noqa: BLE001
            detail.append({"q": row["q"], "error": str(exc)[:120]})
            continue
        rank = 0
        for i, hid in enumerate(got, 1):
            if hid in want:
                rank = i
                break
        if rank == 1:
            hit1 += 1
        if rank and rank <= 5:
            hit5 += 1
        rr += (1.0 / rank) if rank else 0.0
        detail.append({"q": row["q"], "rank": rank, "want": sorted(want), "got": got[:5]})
    n = len(graded) or 1
    return {"n": len(graded), "unlabeled": len(rows) - len(graded),
            "recall@1": round(hit1 / n, 3), "recall@5": round(hit5 / n, 3),
            "mrr": round(rr / n, 3), "detail": detail}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="只列出集子内容")
    ap.add_argument("--baseline", default="", help="把这次结果写成基线文件")
    ap.add_argument("--home", default="", help="数据目录（默认按 AGENT_AUTOLOOP_HOME）")
    args = ap.parse_args()

    home = Path(args.home) if args.home else home_dir()
    path = questions_path(home)
    rows = load(path)
    print("评测集：%s（%d 条）" % (path, len(rows)))
    if not rows:
        print("还没有题目。让检索跑一段时间，巡检会把失败的问题收进来；"
              "也可以手动往里加 {\"q\": \"…\", \"expect\": [\"wiki:xxx\"]}。")
        return 0

    if args.list:
        for i, r in enumerate(rows, 1):
            exp = r.get("expect") or []
            print("%2d. %-40s %s" % (i, (r.get("q") or "")[:40],
                                    ("expect=" + ",".join(map(str, exp))) if exp else "（未打标）"))
        return 0

    from autoloop.factory.kb import Knowledge
    kb = Knowledge(str(home))
    rt = kb._ensure()
    if rt is None:
        print("索引没起来：", kb.error or "看服务日志")
        return 2
    got = score(rows, rt)
    print("已标 %d 条（未标 %d 条跳过）" % (got["n"], got["unlabeled"]))
    print("recall@1 = %.3f   recall@5 = %.3f   MRR = %.3f"
          % (got["recall@1"], got["recall@5"], got["mrr"]))
    for d in got["detail"]:
        if d.get("error"):
            print("  ! %s → %s" % (d["q"], d["error"]))
        elif not d.get("rank"):
            print("  ✗ %s → 期望 %s，实际前五 %s" % (d["q"], d["want"], d["got"]))
        elif d["rank"] > 1:
            print("  ~ %s → 第 %d 位" % (d["q"], d["rank"]))
    if args.baseline:
        payload = {k: got[k] for k in ("n", "unlabeled", "recall@1", "recall@5", "mrr")}
        Path(args.baseline).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        print("基线已写：", args.baseline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
