"""可观测性演练：注入一次任务失败，确认告警真的触发。

用法：python3 scripts/observability_drill.py [--out result.json]
"""

from __future__ import annotations

import argparse
import json
import tempfile
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autoloop.goal_v2.models import LOCAL_TZ
from autoloop.goal_v2.service import GoalV2Service


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    clock = lambda: datetime(2026, 11, 27, 9, 0, tzinfo=LOCAL_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        svc = GoalV2Service(Path(tmp) / "home", clock=clock)
        rt = svc.create({
            "variant": "missing_artifact",
            "start_at": "2026-11-27T00:00:00+08:00",
            "goal_id": "goal_observability_drill",
        })
        svc.run(rt.spec.goal_id)
        snap = svc.observability_snapshot()
        result = {
            "ok": any(a["id"] == "task_failure" for a in snap["alerts"]),
            "injected_failure": "missing_artifact",
            "goal_status": svc.get(rt.spec.goal_id).status,
            "task_failure_event": svc.events.counters().get("task_failed", 0),
            "alerts": snap["alerts"],
            "metrics": snap["metrics"],
            "event_log_lines": len(svc.events.read()),
        }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
