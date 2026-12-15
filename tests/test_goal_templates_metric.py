"""模板里的指标类检查必须真能跑：造一份最小样本目录，生成 verify.py 跑一遍看观测值。"""
from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from autoloop import goal_templates  # noqa: E402
from autoloop.goal_v3.verifier import generate_verify_script  # noqa: E402


def _fixture(root: Path) -> None:
    lines = []
    for day in ("2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"):
        lines += [f"{day} 12:00:00 ERROR db timeout"] * 8
    (root / "app.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    with (root / "defects.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "severity", "status"])
        for row in (("D1", "P1", "open"), ("D2", "P2", "closed"),
                    ("D3", "P0", "closed"), ("D4", "P2", "open")):
            w.writerow(row)

    with (root / "requests.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ms", "status"])
        for i in range(100):
            w.writerow(["120" if i < 95 else "480", "200" if i < 99 else "500"])

    with (root / "smoke.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["case", "result"])
        for i in range(20):
            w.writerow([f"c{i}", "pass" if i < 19 else "fail"])

    with (root / "billing.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["month", "cost"])
        w.writerow(["2026-10", "4000"])
        w.writerow(["2026-11", "4100"])

    with (root / "resources.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "cpu_p95"])
        for row in (("r1", "3"), ("r2", "45"), ("r3", "0")):
            w.writerow(row)

    (root / "coverage.json").write_text(
        json.dumps({"totals": {"percent_covered": 71.4}}), encoding="utf-8")
    (root / "dist").mkdir(exist_ok=True)
    (root / "dist" / "app.js").write_text("x" * 204800, encoding="utf-8")
    for name in ("runbook.md", "RELEASE.md", "perf-report.md", "cost-report.md"):
        (root / name).write_text("ok\n", encoding="utf-8")


class MetricTemplateTest(unittest.TestCase):
    def test_metric_templates_run_and_parse(self):
        metric_checks = 0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _fixture(root)
            for tpl in goal_templates.listing():
                metrics = [c for c in tpl["checks"] if c["type"] == "metric"]
                if not metrics:
                    continue
                metric_checks += len(metrics)
                for c in metrics:
                    self.assertTrue(c.get("unit"), f"{tpl['id']}/{c['id']} 缺单位")
                    self.assertTrue(c.get("guardrail"), f"{tpl['id']}/{c['id']} 缺护栏")
                    self.assertRegex(c["target"], r"^(<=|>=|<|>|==|=)\s*-?\d",
                                     f"{tpl['id']}/{c['id']} 条件不是比较式")
                script = generate_verify_script(tpl["checks"], str(root))
                path = root / "verify_tpl.py"
                path.write_text(script, encoding="utf-8")
                proc = subprocess.run([sys.executable, str(path)], cwd=root,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr[-300:])
                data = json.loads(proc.stdout.strip().splitlines()[-1])
                by_id = {r["id"]: r for r in data["checks"]}
                for c in metrics:
                    obs = by_id[c["id"]]["observed"]
                    self.assertNotIn("没有输出可解析的指标", obs,
                                     f"{tpl['id']}/{c['id']} 取不到数: {obs}")
                    self.assertRegex(obs, r"-?\d", f"{tpl['id']}/{c['id']} 观测值没数: {obs}")
        self.assertGreaterEqual(metric_checks, 9)

    def test_templates_have_unique_ids(self):
        ids = [t["id"] for t in goal_templates.listing()]
        self.assertEqual(len(ids), len(set(ids)))


if __name__ == "__main__":
    unittest.main()
