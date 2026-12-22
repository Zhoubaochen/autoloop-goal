# autoloop 发布记录（本机）

`scripts/release_gate.py notes` 只要求本文件非空，所以这里同时是闸门的依据和每轮的发布笔记。
**下面是各轮的历史记录，按时间从上往下；当前状态只看这一段。**

## 当前状态（0.22.62）

- 版本：`VERSION` / `autoloop/__init__.py` / `README.md` / `CHANGELOG.md` 一致 = 0.22.62。
- 打包：`python3 scripts/pack_release.py` → 157 个文件 / 996 KB。包里不含 `tests/`、`CHANGELOG.md`
  和任何截图，只有装起来要用的东西。
- 测试：`python3 -m pytest tests -q`（1400 条）。`unittest discover` 收不到函数式用例，别用。
- 闸门：`release_gate.py` 的 `version` / `defects` / `notes` 三个子命令。

## 0.22.12

- 版本：0.22.12（`VERSION` / `__init__.py` / `README.md` / `CHANGELOG.md` 四处一致）
- 范围：改口径不再自动开副本；非执行中改定义会清空旧轮次并把 `run_no` 归零。
- 验证：`scripts/release_gate.py` 三个子命令全部达标；本机 4200 已切到 0.22.12。
- 回滚：切回上一个 tag 重新 `autoloop up`，目标数据目录不受影响。

## 本机第 1 轮闸门复核（2026-12-14）

- release_gate.py version -> 1（四处一致）
- release_gate.py defects -> 0（无未关闭 P0）
- release_gate.py notes -> 1（RELEASE.md 成篇）

## 本机第 2 轮闸门复核（2026-12-15）

- 当前版本 0.22.13（检查点条件下拉 + 依赖多选已合入），四处版本号仍一致。
- release_gate.py version -> 1、defects -> 0、notes -> 1，RELEASE.md 成篇。
- 覆盖率缺口记账：全量 555 条用例，7,750 / 12,577 行（61.62%），离 80% 还差 2,312 行；
  零覆盖大块是 `cli.py`（523 行，0%）、`contract.py`（9.8%）、`platform.py`（26.6%）、
  `sources/http.py`（25.5%）。本轮不改口径，只把缺口写清楚，下一轮按块补测试。
- 已知平台差异：47 条用例在 Windows 上红（`test_check_venv` 用 `venv/bin/python3`、
  `killpg`/计时类断言、`-f` 类 `test -f` 语义），与覆盖率口径无关，不在此轮处理。

## 本机第 3 轮闸门复核（2026-12-15）

- 新增 `tests/test_kr_rules.py`（35 条）：`KeyResult.from_raw` 的五条拒收规则、
  `normalize_krs` 的数量/必选/重复 id、`load_krs` 跳过坏条目、`definition_text`/`acceptance_text`、
  `progress` 只按必选 KR 算百分比、`is_duplicate` 的三条判重、`normalize_evidence` 的类型回退与截断。
  实测把 `autoloop/kr.py` 从 32.3% 拉到 87%（223 行里 194 行覆盖）。
- 覆盖率口径改成「分 6 组跑 + `--cov-append` 合并」：本机负载下全量一次跑不完，
  分组后每组都在 300 秒以内，合并结果与一次跑全量等价（同一批用例、同一份 .coverage）。
- **发现**：`autoloop/contract.py` 只有 `normalize_path` 还被 `kr.py` 引用，
  其余 284 行（v2 计划契约的 validate/conflict_pairs/snapshot/artifact_verdict 等）全仓库无调用方。
  它是 0% 覆盖不是「没测」，是死代码；继续给它写测试等于给不跑的代码刷覆盖率，
  正确做法是删掉死代码（分母减 284 行），保留 `normalize_path`。



## 本机第 4 轮闸门复核（2026-12-15）— 达标

- 版本：升到 0.22.14 后四处（`VERSION` / `autoloop/__init__.py` / `README.md` / `CHANGELOG.md`）仍一致。
- 覆盖率：**84.68%（18,449 / 21,786 行）**，`verify_check.py` 退出码 0，C5 首次真正达标。
  取数方式：68 个测试文件按大小均衡切 6 组，每组 `coverage run --append`，合并后 `coverage json`。
  6 组实测 331 / 200 / 255 / 128 / 233 / 215 秒，合计约 23 分钟。
- 本轮新增测试：`tests/test_platform_runtime.py`（15 条，真起子进程验进程存活、启动时刻、
  命令行、进程组、端口监听、打开文件与通知脚本落盘）、`tests/test_webapp_errors.py`（7 条，
  把 `app.url_map` 里每条路由用空 JSON / 非 JSON / 错类型 / 不存在的 id 打一遍，断言不许 500）、
  `tests/test_goal_service.py`（8 条，服务层 OKR 落盘与复用、台账增删改、summary 驳回计数、
  venv 与检查点超时的夹逼）。
- 本轮修掉的 3 条真 bug（都是测试逼出来的，不是为过验收改口径）：
  1. `webapp.py` `/api/sourceKey` 里 `from .authkey import gen_token` 引用不存在的模块 → 该接口必 500；
  2. `platform.py` `_win_pid_alive` 只看 OpenProcess 句柄 → 进程终止后仍判「活着」，停止确认永远失败；
     改为同时看 `GetExitCodeProcess` 与 `WaitForSingleObject(handle, 0)`；
  3. `webapp.py` `_validate_rule` 遇到 `when` 传字符串 → AttributeError 500，现在返回 400 明确文案。
- 验收结果：C1 / C2 / C3 / C4 / C5 全部 pass，verdict `met`，目标已归档。
- 已知遗留：47 条 Windows 平台差异用例（`test_check_venv` 用 `venv/bin/python3`、`killpg` 与计时断言、
  `test -f` 语义）仍红，与覆盖率口径无关；`sources/http.py` 的 `_Handler` 分支（flask 缺席时的 stdlib 兜底）
  在装着 flask 的机器上走不到，属结构性未覆盖。

## 本机 0.22.16 交付记录（2026-12-15）

- 版本：`VERSION` / `autoloop/__init__.py` / `README.md` / `CHANGELOG.md` 四处一致 = 0.22.16。
- 新增：检查点命令只读详情（`GET /v3/api/goals/<id>/checks/<check>/source`），命令指向脚本时
  连脚本内容一起给（路径 / 行数 / 大小 / mtime / sha 前 16 位 / 内容，超 4000 行标截断）；
  只认目标工作目录内的脚本，目录外直接拒绝并写原因。
- 页面侧不提供任何写入口：`editable.page = false`，检查点路由只有 GET/POST。
- 改脚本走 Agent：`POST .../agent-edit` + `GET .../agent-edit/<job_id>`，Agent 只改那一个文件、
  不许放口径；返回 before/after sha 与 unified diff，没改动时 `error` 明写「脚本内容没有变化」。
- 0.22.15 一并收口：`platform.py` 新增 `_win_exe`/`_win_argv`（PATH 缺 System32 时按固定路径兜底）、
  命令行 powershell→pwsh→wmic 依次尝试、全挂则退回 tasklist 映像名；`stop_pid` 改三段判定
  （命令行命中放行 / 只有 python*.exe 放行并标注 / 其余拒绝并给证据）。
- 测试：`tests/test_check_source.py` 24 条全绿、`tests/test_platform_runtime.py` 21 条全绿、
  `test_docs.py` + `test_goal_service.py` + `test_webapp_errors.py` 合成一批 42 条全绿。
- 本机验证：4200 起 0.22.16，`/v3/api/goals/local-release-quality-2026q4/checks/C5/source`
  返回 `kind=file rel=verify_check.py lines=122 pageEditable=False agentEditable=True`；
  演示目标 `local-checkview-demo` 走通「弹层查看 + 让 Agent 改」的 job 轮询（本机只有 mock agent，
  没真写文件，job 如实报「没有变化」——这正是要的行为）。
