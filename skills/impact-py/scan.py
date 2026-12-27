#!/usr/bin/env python
"""命令行壳：把 `autoloop.factory.impact.scan` 的结果打出来。

只在仓根跑；真正的逻辑在 autoloop/factory/impact.py，这里不重复实现，
免得两处口径不一致（这就是为什么没把公共 code-impact-analysis 那套 copy 过来）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main() -> int:
    ap = argparse.ArgumentParser(description="改了这些文件，仓内还有谁 import 它们")
    ap.add_argument("files", nargs="+", help="仓库内的相对路径")
    ap.add_argument("--repo", default=ROOT, help="仓库根，默认是本脚本所在仓")
    ap.add_argument("--json", action="store_true", help="输出 JSON，不输出那一行字")
    args = ap.parse_args()

    from autoloop.factory import impact  # noqa: PLC0415 —— 放到路径修好之后再导入

    res = impact.scan(args.repo, args.files)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res.get("summary") or "")
        for hit in res.get("hits") or []:
            print("  - %s:%s  ← import %s" % (hit["file"], hit["line"], hit["module"]))
        for tpl in res.get("templates") or []:
            print("  - %s:%s  ← %s" % (tpl["file"], tpl["line"], tpl["what"]))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
