"""目标 v3：规则、执行、取证、判定分离。

v3 不读 v1/v2 的目标表，也不复用它们的 verdict 语义。一个目标一个目录：
goal.json / goal.snapshot.json / runs/<n>/{goal.snapshot.json,verify.py,run.json,evidence.json}
"""

from .service import GoalV3Service

__all__ = ["GoalV3Service"]
