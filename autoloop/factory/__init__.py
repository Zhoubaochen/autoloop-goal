"""软件工厂：把“工单 → 改动 → PR → 复核 → 合并”当作一条独立流水线。

和 goal_v3 的区别：目标是“达成一个数”，工厂是“一条工单走完一条链”。
两边共享的东西只有底层能力（Agent 调用、验收脚本、mutations 账本），对象和状态机各自独立。
"""

from .service import FactoryService  # noqa: F401
