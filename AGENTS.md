# AGENTS.md — 项目维护指南

写给接手本项目的 AI Agent。只保留长期约束和当前事实；**一次修复、版本细节、历史补丁不要往这里追加**，统一写进 `CHANGELOG.md`。

## 这是什么

`autoloop-goal` 是 Node 版 `agent-autoloop` 的 Python 复刻：让 CLI Agent 按定时、文件变化或外部事件自己接活、跟进，拿不准时发卡片找人拍板，回答后继续跑。目标环境是麒麟内网离线机器，Python ≥ 3.8。

## 当前结构（别把原型当已实现）

- **任务 / 规则**：定时、文件变化或外部事件触发，走 `kernel.py`、`worker.py`。
- **目标 v3**：`goal_v3/` 独立子包 + `/v3` 蓝本，规则、执行、取证、判定分离；闭环是「保存定义 → 一次 iCode → 读 session 变更 → 独立 verify → verdict → 用户拍板」。
- **v1/v2 目标已删除**（0.19.68）。旧首页、旧 `/api/goals*`、旧草稿/计划/检查点引擎和旧前端资源都不再保留；历史旧目标数据本来就未跑通，不做迁移。

## 铁律

1. **业务内核只依赖标准库**。Flask 只允许出现在 HTTP 层（`webapp.py`、`goal_v3/web.py`、`sources/http.py` 的可选后端）；`dbus-next` 只允许出现在 `notify_ask.py` 子进程。
2. **主事实日志只追加**。`autoloop.db` 里的 facts 只能 `store.append()`，状态从 `Kernel.replay()` 重算；不要 UPDATE/DELETE 事实，也不要把派生状态另存一份。
3. **指令与数据分离**。`Event.from_dict()` 遇到 `cwd/agent/access/skill` 直接报错；外部文本进提示词前必须过 `textsafety.clean_external`，不能当指令执行。
4. **熔断和并发不能被绕过**。`MAX_HOPS=8`、`rule.parallel`、全局 `maxConcurrent` 各有边界，不要为了“能跑完”放宽。
5. **写操作先落事实，再改内存**；否则进程被 kill 后状态不一致。
6. **所有时间走 `autoloop/clock.py`**。禁止 `datetime.now()` / `utcnow()` / `time.localtime()`；麒麟机系统时区常是 UTC，直接用会整体偏 8 小时。
7. **权限在后端拦**。访客能看什么、能调什么由 `security.py` 的权限表决定；前端隐藏按钮不算权限。
8. **UI 交付前必须过删减验收**。同一信息只留一个权威位置；禁止重复入口、用终端复述表格、为显得丰富而堆统计块/说明块。规则见 `docs/ui-copy.md`。
9. **异常不能静默吞掉**。禁止裸 `except: pass`；失败原因写进 `job.error`，日志走 `autoloop/log.py`，不要 `print` 当正式日志。
10. **长 Agent 调用必须异步受理**，遵守 `AGENT_CALL_RULES`：先受理再轮询，关页/刷新/断网都要能接上；v3 的复核/归档入口保留。Agent 超时只看系统级配置，不要写死 60 秒。
11. **不要未经确认修改用户机器或 `~/.agent-autoloop` 的真实数据**。测试一律用临时 `AGENT_AUTOLOOP_HOME`。
12. **公开内容不含敏感信息**。仓库、README、官网、Release、提交信息和示例配置里，禁止写个人邮箱、手机号、微信号、证件号、住址、账号密码、token、私钥、内部 IP/域名。团队版申请统一走飞书表单；需要联系方式时用项目公共入口。已进入历史的敏感信息必须重写历史并清理 reflog，不能只在新提交里删掉。
13. **改功能就同一提交里同步文档**。用户能感知到的行为变了，`CHANGELOG.md` 加一条、`README.md` 与 `README.en.md` 的对应描述跟上、`skills/autoloop/SKILL.md` 里 Agent 该知道的口径（怎么调、什么做不到）一起改。只改代码不改文档，等于没交付。

## 模块地图

| 想改什么 | 去哪里 |
|---|---|
| 规则匹配、任务派发、卡片、回答续跑、自愈 | `kernel.py`、`worker.py` |
| 事件 / 回执数据结构、Agent 协议块 | `protocol.py` |
| 配置、cron、规则校验 | `config.py` |
| SQLite facts、重放 | `store.py` |
| Agent 子进程、命令拼装、回执兜底 | `agent.py`、`contract.py` |
| CLI / 常驻服务 | `cli.py`、`hub.py` |
| Flask API 与页面装配 | `webapp.py` |
| 登录、访客权限、令牌、限速 | `security.py`、`sessions.py`、`tokens.py`、`ratelimit.py`、`visits.py` |
| 外部事件准入、文本净化 | `ingress.py`、`textsafety.py` |
| 目标 v3 | `goal_v3/` 整个子包，入口 `goal_v3/web.py`，页面模板 `autoloop/templates/goal_v3.html` |
| 交付物与证据 | `deliverables.py`、`verify_file.py` |
| 软件工厂（项目 / 工单 / 会话 / 日历） | `factory/` 子包（`service.py`、`assistant.py`、`todos.py`、`when.py`、`calendar_view.py`），页面模板 `autoloop/templates/factory.html`、`autoloop/templates/chat.html` |
| 事件源 / 通知通道 | `sources/`、`channels/` |
| 本地仿真 iCode（同步等待/人工回话） | `scripts/mock_agent.py`、`scripts/mock_icode.py`、`docs/mock-agent.md` |
| 前端结构 / 样式 / 脚本 | `autoloop/templates/index.html`、`autoloop/static/css/{base,ledger,mock,theme-v1}.css`、`autoloop/static/js/{core,dashboard,tasks,mock,ui-i18n,userbox}.js`、`autoloop/templates/goal_v3.html` |

模板和静态资源都在 `autoloop/` 包里面（`autoloop/templates/`、`autoloop/static/`），不在仓库根。
| 导出、提示词 | `exportmd.py`、`prompts.py` |

`index.html` 只保留结构和资源入口；新样式按归属写进对应 CSS，新脚本按加载顺序接在 `</body>` 前。

## 改完必须验

交付前跑全量：

```bash
bash tests/run_all.sh
```

它是唯一发布门槛：单元（pytest）+ 脚本、CLI、hub、Web、skill、通知三项、日志、cron、重启、
filewatch、iCode 共 14 项。不要再按旧的「五项冒烟」口径验收。

迭代中至少跑：

```bash
python3 -m pytest tests -q
python3 tests/smoke_web.py          # 改了页面或 Web API
```

**单元测试必须用 pytest 跑**：`tests/` 里大部分文件是裸 `def test_*()`（工厂、会话、待办、
连接器几乎全是），`python3 -m unittest discover` 一个都收不到，只跑得出几十条老用例。
看到「跑绿了」先确认总数在千条量级。

按改动面补定向测试：

- UI 文案 / 副标题：`python3 -m unittest tests.test_ui_copy_rules -q`
- 目标 v3：`tests/test_goal_v3.py`
- 安全 / 访客 / 外部事件：`tests/test_access_visits.py`、`tests/test_http_event_auth.py`
- 状态流转、自愈、去重：`tests/test_robust.py`、`tests/smoke_restart.py`

新增能力必须同时加断言，不能只手动跑一遍。改 README / CHANGELOG 版本信息时，`tests/test_docs.py` 会拦。

## UI 规则

**UI 文案只写判断依据，不写功能说明。** 先读 `docs/ui-copy.md`，再动文案。标题能说清就不加副标题；副标题只允许动态状态/数量、行动后果、误操作约束。
- 每屏只回答一个问题；每个元素必须能改变判断或下一步动作；删掉后不影响理解就删，空白是合法结果。
- 同一入口不要出现两次；表格里已有的状态不要再用终端/日志复述；不要为了填满右栏补统计块或说明列表。
- 界面标签用中文；代码、命令、路径、JSON 字段可以保留原文。
- 新增页面副标题必须登记 `tests/test_ui_copy_rules.py` 的允许列表。

## 已知坑（高频，先看这里）

1. **时区**：时间统一 `clock.now_iso()` / `clock.fmt()`；旧 UTC 串也要换算成北京时间展示。
2. **事件去重**：`ingest_event` 必须按 `Event.id` 去重，HTTP 超时重发和脚本重放都会带同一个 id。
3. **running 的 owner**：`running` 必须有 `owner`；owner 进程死了立刻回 `queued`，owner 活着不要抢。非 running 的 owner 必须清空。
4. **CLI 写操作**：hub 在跑时，CLI 必须走 `/api/*` 或 `/v1/*`，不要直接写 SQLite 或改内存。
5. **SQLite 锁**：`Store` 必须带 `timeout=30` 和 `PRAGMA busy_timeout=30000`；hub 与 CLI 会同时写。
6. **iCode 命令**：`icode run "{prompt}" -a Code -q`；`-q` 必须留。输出里的 ANSI 颜色码统一由 `agent.clean()` 剥离。
7. **回执兜底**：回执文件 → 协议块 → `repair_receipt()`；`strict` 仍失败才判 failed。日志保留 `protocol=file|block|repair|none`。
8. **Windows**：存活判断只能用 `platform.pid_alive`（`os.kill(pid, 0)` 在 Windows 会真杀进程）；子进程显式 `encoding="utf-8"`。
9. **filewatch**：按 `use == "filewatch"` 识别，不按键名；空目录不能退化成 `Path("")`；目录解析统一 `parse_dirs()`。
10. **长 Agent 调用**：页面动作必须先受理再轮询（草稿/回合/拆解 Job），HTTP 不能一直占着等 Agent；草稿修改要能刷新/断网恢复。
11. **UI 重复**：验收页只留一个证据入口；不要在终端、状态标签、说明列表里重复表格已有的信息。删减验收不过，不算交付。
12. **mock-agent 只用于本地仿真**：默认只绑 `127.0.0.1`，不要暴露公网；它不执行工具，`mutations` 必须由响应显式给出，否则 `/v3` 看不到本轮文件变更。

## 发布

- 版本号必须一致：`VERSION`、`autoloop/__init__.py` 的 `__version__`、`README.md` 的「当前版本」行，
  以及两个 README 的 shields 徽章和 `README.en.md` 的 `Current version`。运行看 `__version__`，打包看 `VERSION`。
- 打包一律 `python3 scripts/pack_release.py`，不要手写 `zip -r`。
- **发布包里只放装起来要用的东西**：源码、模板与静态资源、`connectors/`、`skills/`、`deploy/`、
  `scripts/`、两个 README、`VERSION`、`LICENSE`、`requirements.txt` 和 `docs/` 里的 md。
  不带 `tests/`、`CHANGELOG.md`、截图和设计稿——要跑测试和看历史去源码仓。
- 升版本、推远端、打 zip 是三个动作，各自等用户单独说。默认只改代码并提交。
- 文档语言中文；操作说明要能直接复制执行。

## 不要做

- 不要引入新的第三方依赖（Flask、dbus-next 的现有边界除外）。
- 不要把 Node 版仓库内容复制进来，只作功能蓝本。
- 不要放宽 `Event.from_dict` 的安全校验、权限表或熔断逻辑来让测试过。
- 不要改用户真实配置/数据库；测试用临时 `AGENT_AUTOLOOP_HOME`。
- 不要把版本流水、一次性 bug 修复、临时方案追加进本文件；那些属于 `CHANGELOG.md`。
