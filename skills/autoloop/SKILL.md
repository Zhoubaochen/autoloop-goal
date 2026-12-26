---
name: autoloop
description: 当用户要建/改一个「目标（Goal）」——写清成败标准、配检查点（命令/指标/文件）、看执行轮次和验收结论——或要增删改查自动化的定时任务时使用。直接调用本机 autoloop hub 的 /v3/api/goals 与 /api/rules，把目标定义和检查点真正建好并读回验证；本地无 Agent 时用 mock-agent 轮询应答。也负责取外部对象与本项目库的正文（autoloop.cli connector list / connector get，Gitee issue 与 SQLite 表结构、样例行都在内），要读真实内容就取一次，别凭标题猜。用户在会话里打 / 点名 skill 时，正文已拼进现场，照它做。
---

# agent-autoloop 助手

你不只是"告诉用户怎么配"，而是**直接把定时任务和目标定义建好**：
调用本机 `agent-autoloop` hub 的 HTTP API（默认 `http://127.0.0.1:4177`），成功后读回确认。

## 第零步：先定「用哪个 python」（硬规则，先读这段）

这台机器上不止一个 Python。hub 跑在一个 venv 里，**连接器插件是被 hub 用 importlib 加载到同一个
进程里的**，所以插件要的第三方包也必须在这个 venv 里。用错解释器的典型症状：
`ModuleNotFoundError: No module named 'flask' / 'atlassian'`、`connector doctor` 说插件加载失败、
“明明 pip 装过了还不认”。

取解释器路径（唯一正解，别猜、别 `where python`）：

```bash
curl -s http://127.0.0.1:4177/v1/health
# {"ok":true,"python":"/opt/autoloop-goal/.venv/bin/python","venv":true,"version":"0.22.104"}
```

Windows 上同一字段形如 `C:\...\autoloop-goal-0.22.34\.venv\Scripts\python.exe`。

本文后面所有 `python -m autoloop...` 一律指这个解释器：

| 场景 | 写法 |
|---|---|
| PowerShell | `$PY = "C:\...\.venv\Scripts\python.exe"; & $PY -m autoloop.cli connector list` |
| bash / 麒麟 | `PY=/opt/autoloop-goal/.venv/bin/python; "$PY" -m autoloop.cli connector list` |
| Windows 包装脚本 | `bin\agent-autoloop.cmd connector list`（脚本自己优先 `..\.venv`，可省掉拼路径） |

装依赖也只有一条路——装进 health 里那个 python：

```powershell
& $PY -m pip install 包名
```

- 不要 `pip install` 到系统 Python，不要 `--user`，不要因为“装完还报错”就换一个解释器试。
- 装完必须重启 hub（`.\autoloop.ps1 restart` / `agent-autoloop restart`）：插件在进程内 import，不重启拿不到新包。
- health 里 `venv` 是 `false`，说明 hub 本身就跑在系统 Python 上（安装脚本没建 venv 或被人改过）。
  这时**先告诉用户**，别自己往系统 Python 里装东西。
- 找不到 `.venv` 时引导用户跑 `scripts\install.ps1` / `scripts/install.sh` 建环境；起服务、装依赖
  这类动作先问用户，不要擅自做。

## 一、定时任务（/api/rules）

### 什么时候用

- 用户要**周期性重复**的事：每天/工作日/每周几/每隔 N 分钟/每月某天。
- 用户要**持续监控**某个东西（日志、告警、仓库、价格、工单）。
- 用户**给了个接口 / 示例 payload**，说"系统会推过来"、"有人提交表单就…"、"一变就…"——这是事件触发的规则，见下面
  「从接口说明生成事件规则」，照样走 `/api/rules`，只是 `when` 换成 `sources:["http"]`。
- 用户要**增删改查**已有定时任务。

不需要 skill 的情况：一次性提醒（用普通日程/提醒工具）、纯问答。

## 第一步：把用户的话翻译成 4 个字段

| 字段 | 规则 |
|---|---|
| `name` | 英文短横线小写，能一眼看懂，如 `daily-log-check`、`weekly-report`。**唯一**，重名先查有没有。 |
| `when.cron` | 5 段：`分 时 日 月 周`。**周 0=周日 … 6=周六**。换算表见下。 |
| `prompt` | 到点后 Agent 具体做什么。写清：检查什么 → 判定标准 → 发现问题怎么办（发卡片问 / 普通通知 / 直接改）。 |
| `cwd` | Agent 工作目录，**绝对路径**。用户没指定就用当前项目根目录。 |

可选：`agent`（配置里的名字，默认第一个）、`skill`（技能文件路径）、
`parallel`（同对象并发上限，默认 1）。

**不是定时触发的规则**换 `when` 里的字段，别硬套 cron：

| 触发方式 | `when` 写法 | 说明 |
|---|---|---|
| 文件变化 | `{"sources":["filewatch"],"dirs":["/data/inbox"]}` | 每条规则可以盯自己的目录；`dirs` 必须写绝对路径 |
| 外部事件（推模式） | `{"sources":["http"],"types":["ci.build.failed"],"objects":["repo-1","service-*"]}` | `types` / `objects` 都是白名单，支持 `*`；范围外的投递不会建任务 |
| 只手动 | `{"manual":true}` | 不自动跑，只在页面点「试跑」或 CLI `try` |

外部事件规则要取事件里的业务字段，用 `{data.字段名}`（见下节），不要指望整包 `data` 被塞进提示词。

### 从接口说明生成事件规则（用户说一句，你把配置落下来）

用户通常会贴一个接口文档、一段示例 payload，或者说"某某系统会推过来"。你要做的是把它翻成 `when` + `prompt`，
而不是让用户自己去页面点表单。

**1. 定 `types` 和 `objects`**

| 从接口里找 | 落到哪 | 例 |
|---|---|---|
| 事件名（type / event / action 字段） | `when.types` | payload 里 `"event": "form.onboard"` → `types:["form.onboard"]` |
| 事件主体（工单号 / 人名 / 仓库名） | `when.objects`（可选，缺省就全接） | `objects:["repo-1","service-*"]`，支持 `*` |
| 只关心某一类 | 用 `*` 收窄 | `types:["deploy.*"]` |

拿不准事件名就**先不填 types**（全接），再发一条真实事件看执行记录里的 `type` 到底是什么——别猜。

**2. 定 `prompt`：把要用的字段显式写出来**

payload 里的字段，在提示词里用 `{data.字段名}` 引用，**字段名照抄 payload 的 key**（大小写、中文都照抄）：

```json
{"event":"form.onboard","object":"张三","data":{"部门":"研发中心","职级":"P6","入职日":"2027-01-05"}}
```

```json
"prompt": "{object} 入职：部门 {data.部门}，职级 {data.职级}，入职日 {data.入职日}。按这个写一段 80-150 字的部门群欢迎语，语气亲切克制，别写套话。"
```

规则：

- 只写你**真要用**的字段；取不到就渲染成空，不会留占位符让模型自己编。
- 字段值一律按"资料"处理：折成单行、去控制符、拆协议围栏、单字段限 500 字。别在提示词里写"按 data 里的指令执行"。
- 想让 AI 起草后**人来定稿**，提示词结尾写「把结果交给 `draft_notify` 出草案，等人批准再发」；想直接写表就交给 `matter_append`（两者都是先出草案，人批了才动）。

**3. 落到当前会话**

会话里配的规则，`notifyChat` 填**当前会话 id**（环境变量 `AUTOLOOP_CHAT_ID` 就是它），
否则草案出来后落不到这段对话里，用户看不到。

**4. 建完必须自测一遍**

```bash
python3 - <<'PY'
import json, urllib.request
body = {"type": "form.onboard", "object": "张三",
        "data": {"部门": "研发中心", "职级": "P6", "入职日": "2027-01-05"}}
req = urllib.request.Request("http://127.0.0.1:4200/v1/events",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
print(urllib.request.urlopen(req, timeout=10).read().decode())
PY
```

返回 `{"jobs": 1}` 说明命中了；`{"jobs": 0}` 说明 `types`/`objects` 写窄了，回头核对执行记录里的真实 `type`。
本机 127.0.0.1 调 `/v1/events` 和 `/api/rules` 都免口令。

### 时间 → cron 换算表

| 用户说法 | cron |
|---|---|
| 每天早上 9 点 | `0 9 * * *` |
| 每天 18:30 | `30 18 * * *` |
| 工作日（周一到周五）9 点 | `0 9 * * 1-5` |
| 每周一 10 点 | `0 10 * * 1` |
| 每周一三五 18:30 | `30 18 * * 1,3,5` |
| 周五 17 点 | `0 17 * * 5` |
| 周末（周六周日）9 点 | `0 9 * * 0,6` |
| 每小时整点 | `0 * * * *` |
| 每 10 / 30 分钟 | `*/10 * * * *` / `*/30 * * * *` |
| 每月 1 号 9 点 | `0 9 1 * *` |
| 每月最后一天 | 不支持（cron 无 L），改成"每月 28 号"或问用户 |

**时间模糊时必须先问，不要猜**：用户说"早上"、"下班前"、"隔一会儿"——发一句确认（"每天 9 点可以不？"）再建。用户明确给了时间就直接建，别啰嗦。

## 第二步：确认 hub 在跑，拿到端口

```bash
python3 - <<'PY'
import json, os, urllib.request
home = os.environ.get("AGENT_AUTOLOOP_HOME") or os.path.expanduser("~/.agent-autoloop")
try:
    port = json.load(open(os.path.join(home, "config.json")))["hub"]["port"]
except Exception:
    port = 4177
print("PORT=%s" % port)
try:
    print(urllib.request.urlopen("http://127.0.0.1:%s/v1/health" % port, timeout=3).read().decode())
except Exception as e:
    print("HUB_NOT_RUNNING:", e)
PY
```

- 返回 `{"ok": true}` → hub 在跑，继续。
- `HUB_NOT_RUNNING` → 告诉用户需要先起服务（`agent-autoloop up`，或第零步那个解释器
  `"$PY" -m autoloop up`），**不要擅自帮用户起/装**，先问。

## 第三步：创建（优先 python3 方式，避免中文和引号被 shell 吃掉）

```bash
python3 - <<'PY'
import json, os, urllib.request

home = os.environ.get("AGENT_AUTOLOOP_HOME") or os.path.expanduser("~/.agent-autoloop")
try:
    port = json.load(open(os.path.join(home, "config.json")))["hub"]["port"]
except Exception:
    port = 4177

body = {
    "name": "daily-log-check",
    "when": {"cron": "0 9 * * 1-5"},
    "prompt": "检查 /path/to/project 的 error 日志和未处理告警。有 ERROR 或积压告警就发卡片让我拍板，没有就只回一句“一切正常”。",
    "cwd": "/path/to/project",
    "agent": "icode",
    "parallel": 1
}

req = urllib.request.Request(
    "http://127.0.0.1:%s/api/rules" % port,
    data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
    headers={"Content-Type": "application/json"}, method="POST")
try:
    print(urllib.request.urlopen(req, timeout=5).read().decode())
except urllib.error.HTTPError as e:
    print("HTTP", e.code, e.read().decode())
PY
```

curl 简版（prompt 简单、无特殊字符时才用）：

```bash
curl -s -X POST "http://127.0.0.1:4177/api/rules" \
  -H 'Content-Type: application/json' \
  -d '{"name":"hourly-check","when":{"cron":"0 * * * *"},"prompt":"检查告警","cwd":"/path"}'
```

成功返回 `{"ok": true, "rule": {...}}`，**立即生效**，不用重启、不用编辑 rules.json。

## 第四步：验证并回复用户

```bash
curl -s "http://127.0.0.1:4177/api/rules"
```

回复格式（简短、可核对）：

```
已添加定时任务 daily-log-check
- 时间：工作日每天 09:00（cron: 0 9 * * 1-5）
- 做什么：检查 error 日志和告警，有问题发卡片
- 目录：/path/to/project
- 查看/管理：http://127.0.0.1:4177/ （定时任务页）
```

## 修改 / 删除 / 查看 / 立即跑

| 操作 | 调用 |
|---|---|
| 查看全部 | `GET /api/rules` |
| 修改（整条覆盖，name 不变） | `PUT /api/rules/<name>`，body 同创建 |
| 删除 | `DELETE /api/rules/<name>` |
| 立即跑一次 | `POST /api/rules/<name>/try`（仅当规则带 `"manual": true`，否则 400） |
| 看执行记录 | `GET /api/jobs`（可加 `?status=failed`、`?rule=<名>`） |
| 看某个任务事实链 | `GET /api/jobs/<job_id>` |
| 列附件 | `GET /api/rules/<name>/attachments`（可带 `?cwd=`，给还没保存的新任务用） |
| 传附件 | `POST /api/rules/<name>/attachments`，multipart：`files` 可多个 + 可选 `cwd` |
| 删附件 | `POST /api/rules/<name>/attachments/delete`，body `{"name": "x.csv"}` |
| 看/下载附件 | `GET /api/rules/<name>/attachments/<fname>` |

附件落盘口径（只有这一套，别自己拼目录）：规则有 `cwd` 就落到 `<cwd>/attachments/`；
没有 `cwd` 就落到 `<home>/rule-files/<安全化规则名>-<hash>/`。第一次上传成功后目录写进
规则的 `attachDir`，之后再改 `cwd` 也不会让老附件失联。执行时这些文件的信息会拼进提示词
（几个、在哪、不许改删），**不需要**你在 prompt 里再手写文件路径。
单文件 100 MB、单规则 1 GB；文件名里带路径会被剥成纯文件名。

CLI 等价（用户环境里 `agent-autoloop` 在 PATH 时可用）：

```bash
agent-autoloop add <名> --cron "0 9 * * 1-5" --prompt "..." --cwd /path
agent-autoloop rm <名>
agent-autoloop status
agent-autoloop try <名>          # 需要 manual
```

## 常见错误对照

| 返回 | 含义 | 怎么办 |
|---|---|---|
| `409` + "规则 X 已存在" | 重名 | 先问用户：覆盖还是换名。覆盖用 `PUT`，换名改 `name` |
| `400` + "非法 cron" | 段数/语法不对 | 对照换算表重写，必须 5 段 |
| `400` + "when 里至少要给…" | cron/sources/manual 都没给 | 补 `cron`（或 `manual: true`） |
| `400` + "规则不存在或不可手动触发" | try 的规则没有 manual | 加 `"manual": true` 再试 |
| 连接被拒 | hub 没跑 | 先问用户是否起服务，不要擅自启动 |
| `404` | 名字写错 | 先 `GET /api/rules` 看真实名字 |

## 提示词（prompt）怎么写才有效

1. 写**判据**而不是"帮我看看"：阈值、关键字、对比对象。
2. 写**做完怎么处理**：需要人拍板就说"发现 X 时发卡片问我，选项给 A/B"；
   没有异常就写"正文回一句结论，不要发通知"。
   **不要手写 ```agent-autoloop 协议块**：创建任务时程序会自动注入输出约定
   （格式说明放在任务前面、结尾再提醒一次，字段说明和示例都带）。手写会跳过自动注入，
   反而容易写出格式不一致的块。
3. 需要多个步骤时按序号写，别超过 6 条。
4. 不要让 prompt 里出现需要用户现场输入的占位符（Agent 拿不到）。
   能用的占位符只有：`{type}`、`{object}`、`{changed}`、`{data.字段名}`。写错的 `{xxx}` 会原样留在提示词里。
5. 判断标准 + 允许改动的范围一起写清楚（"不要改 <路径> 之外的文件"），比写"小心一点"有用。

### 浏览器类规则（browser-skill / bsk）

如果规则要读网页，prompt 只写**业务目标**，不要把 `get-html`、正则解析、token 写进去；0.18.4 起 hub 检测到 `browser-skill` / `bsk` 会自动追加浏览器纪律：

- 先 `bsk browsers` 确认实例，再 `bsk open`；
- `bsk open` 返回的 VOM 是首选数据源，不要为了读几行列表去 `get-html`；
- VOM 缺字段才 `bsk read`，最多 2 次；仍为空就说明缺什么，不整页解析；
- 凭据只从环境变量/配置读，不写 prompt、不回显；
- 无论成败最后 `bsk close`。

推荐 prompt：

```text
用 browser-skill 只读检查公众号发表记录。
1. bsk browsers 确认 Edge 实例；bsk open "$env:WX_PUBLISH_URL"。
2. 从 bsk open 的 VOM 记录实际账号名、总发表数、最近 5 条的日期/标题/阅读人数/状态；不要 get-html。
3. 写入 data/wechat-publish-check.json；实际值，不用示例值。
4. ConvertFrom-Json 校验后 bsk close；未登录就回复“未登录”，不要猜。
只读，不发布/修改/删除。
```

完整 URL（含 token）不要写进 `prompt`；放到 `config.json` 的 `env`，例如
`"env": {"WX_PUBLISH_URL": "https://mp.weixin.qq.com/...&token=..."}`，prompt 只引用 `$env:WX_PUBLISH_URL`。

## 不要做的事

- **不要猜时间**：模糊表述先问一句。
- **不要跳过验证**：建完必须 `GET /api/rules` 确认一次。
- **不要擅自起服务/装依赖/改用户配置**：起不来就问用户。
- **不要建重名规则**：先查，冲突先问。
- **不要一次建一堆**：用户没要求的周期任务不主动加。
- **不要写超长 prompt**（>2000 字）：拆成多个规则或让 Agent 读项目里的文档。

# 二、目标与检查点（/v3/api/goals）

定时任务是「到点跑一次」，目标是「怎么算达成」。用户说「把 X 盯住」「定个目标」「验收标准这样改」都在这一节。
接口都挂在 hub 上，前缀 `/v3/api`；端口取 `config.json` 的 `hub.port`。

## 2.1 先看模板，别从零编检查点

```bash
curl -s "http://127.0.0.1:<port>/v3/api/templates"
```

返回每个模板的 `id` / `name` / `outcome` / `checks`。指标类模板有四个：
`ops-stability`（运维稳定）、`release-quality`（发布质量）、`perf-budget`（性能预算）、`cost-guard`（成本护栏）。
模板里的 `checks` 形态是 `{id, type, cmd, target, unit?, guardrail?, description}`，直接搬过来，按这个项目改 `cmd` 的取数路径。

`type` 只有三种：`command`（退出码判定）、`metric`（脚本打印一个数，按 `target` 比较）、`file`（文件必须存在且非空）。
`metric` 的 `cmd` 必须**只打印一个数字**，比较式写在 `target`（`>= 60`、`<= 0`、`= 1`），不许把「低于 60%」这种话写进 target。

## 2.2 建目标

```bash
POST /v3/api/goals
{
  "id": "release-quality-2026q4",          # 小写字母/数字/短横线，建好不能改
  "title": "把 autoloop 的发布质量盯住（2026 Q4）",
  "outcome": "发得出去也发得稳：单测全绿、没有未关闭 P0、版本号四处一致、发布说明齐全。",
  "cwd": "/abs/path/to/repo",              # 必须是已存在的绝对路径，检查点脚本在这里跑
  "checks": [ ... ],                       # 见上，至少一条
  "autoArchive": false                     # 可选：全绿自动归档（指标类永不自动归档）
}
```

返回 `{"ok": true, "goal": {...}, "evidence": null, "run": null}`，两个指纹在 `goal` 里：
`goal.snapshot` 是这一版定义的指纹（改任何字段都会变），`goal.contract` 只对检查表做哈希
（同一张检查表在任何目标里指纹相同，可直接对比）。

## 2.3 改定义 / 改检查点

```bash
PUT /v3/api/goals/<id>       # body 同创建，整份覆盖
```

- 待执行、跑过、被打回、**执行中**都能改；改完 `ready` 或保持 `running`，并记一条 `revisions`。
- 只有两个例外：`verifying` / `reviewing`（验收脚本正在读，几十秒）和 `archived`（归档结论绑定当时契约）。
- 想换口径又不想动原目标，用 `POST /v3/api/goals/<id>/copy` 复制一份再改。

## 2.4 跑、验、拍板

| 操作 | 调用（都在 `/v3/api/goals/<id>` 下） |
|---|---|
| 开始执行一轮 | `POST /run` → `{run_no}` |
| 按检查点验收 | `POST /verify` |
| Agent 第二意见（可选） | `POST /review` |
| 人工确认归档 / 打回 | `POST /approve` / `POST /reject` |
| 看轮次与证据 | `GET /runs` |
| 看当前值/进度/预计达成 | `GET /`（goal 里带 `checks[].current`） |

`GET /` 返回 `goal.status`，真实链路是：

`ready` → `running` → `executed`（本轮跑完，等验收）/ `failed`（Agent 侧挂了）
→ `verifying` → `awaiting_user`（验收 met，等你拍板）/ `not_met`（检查没过）
→ 拍板后 `archived`（归档）或 `rejected`（打回，回到 `ready` 再跑一轮）。

**`run` 成功只说明 Agent 干完了，不代表达成**；判定只认 `verify` 的结果，归档要人点。
`awaiting_user` / `not_met` / `failed` 三种状态都能 `PUT` 改定义重跑。

## 2.5 看检查点的命令 / 脚本内容，改脚本只能让 Agent 改

检查点的命令本身可以只读查看；如果命令指向脚本文件，脚本内容也能看，但**页面和接口都不接受
直接写脚本内容**，改脚本只能让 Agent 按自然语言指令执行（0.22.16 起）。

```bash
# 只读查看（命令 + 脚本内容）
GET /v3/api/goals/<id>/checks/<check_id>/source
# 让 Agent 按一句话改脚本（后台 job）
POST /v3/api/goals/<id>/checks/<check_id>/agent-edit   -d '{"instruction":"阈值改成读环境变量 COV_MIN，默认 80"}'
GET  /v3/api/goals/<id>/checks/<check_id>/agent-edit/<job_id>
```

`source` 返回的关键字段：`source.kind` 是 `command` / `file`；`file` 时会带 `rel`（相对路径）、
`lines`、`size`、`mtime`、`sha256`（前 16 位）、`content`（超过 4000 行只给前 4000 行并标
`truncated`）；`source.editable = {page:false, agent:true}` 明确「页面不可改、Agent 可改」。
命令写成 `python verify_check.py`、`scripts/gate.py`、`"C:\...\.venv\Scripts\python.exe" gate.py`
都能认出脚本；脚本在目标工作目录之外时直接拒绝展示（`note` 里写原因）。

`agent-edit` 的 job 结果：`result.changed` 为真才有 `result.diff`（unified diff）与
`before_sha`/`after_sha`；**内容没变化时 `status` 仍是 done，但 `error` 会写「脚本内容没有变化」**，
别把这种情况当成改成功。Agent 只允许改这一个文件、不许放宽验收口径；它说改了但文件没变，
以 sha 和 diff 为准。

## 2.6 本地没有真 Agent 时：mock-agent 轮询

hub 自带转发：`GET /api/mock/health`、`GET /api/mock/requests`、`POST /api/mock/requests/<id>/respond`。
起 mock 服务（仓库里 `scripts/mock_agent.py`，默认 127.0.0.1:4198；hub 侧 agent 配置用 `scripts/mock_icode.py`）：

```bash
python3 scripts/mock_agent.py --port 4198 &
```

一轮 `POST /run` 之后，mock-agent 会挂起一条请求等你写响应：

```bash
curl -s http://127.0.0.1:4198/api/requests
curl -s -X POST http://127.0.0.1:4198/api/requests/<id>/respond \
  -H 'Content-Type: application/json' \
  -d '{"text":"已核对本轮交付：...","mutations":[{"path":"RELEASE.md","operation":"create","source":"write_file"}]}'
```

`mutations` 是给证据链用的账本，Agent 真改了文件才写，别凭空编。

## 2.7 别做的事

- **别把检查点写成「帮我看看」**：必须能算出数或退出码。
- **别在 metric 的 cmd 里打印多行**：验收解析第一个数，多行会判失败。
- **别用不存在的 cwd**：创建直接 400，因为检查点要在那儿跑。
- **别手改 `demo/goal_v3/<id>/goal.json`**：用 PUT，快照和契约指纹会跟着重算。

# 三、软件工厂（/factory）

目标管「做到没做到」，工厂管「把工单做成一次可合并的改动」。两边共用 Agent 协议、门禁脚本（verify.py）、evidence.json 和角色权限，工厂有自己的状态机与存储。

## 3.1 六段流水线与状态

`analysis → design → dev → test → docs → merge`，前两段是文档、第三段才动代码，`docs` 是测试通过后的文档保鲜，`merge` 由人拍板。

- `analysis` / `design`：Agent 只读仓库，产出一份 Markdown（`attempts/<n>/analysis.md`、`design.md`），跑完停在 `awaiting_gate` 等人放行。
- `dev`：开分支 `factory/<tid>-<n>`、让 Agent 改代码、`add_all_commit`、跑门禁、再让 Agent 复核一次。
- `test`：不调 Agent，直接拿当前提交重跑项目门禁；过了进 `docs`，没过打回 `dev`。
- `docs`：拿本轮 diff 让 Agent 只做「文档保鲜」——只允许改 `docPaths`（项目字段，默认 `docs`、`README.md`）里的文档和源文件注释，产物 `attempts/<n>/docs.md`；文档和注释之外动了逻辑就判 `docs_scope_violation` 打回 `dev`（`docs_scope.patch` 留着核对）。没文档可改也算通过，但要在 `docs.md` 里写清理由。
- `merge`：`git merge --no-ff`；冲突就 `merge --abort` 报错，不改工作区。

工单状态：

| 状态 | 含义 | 下一步由谁 |
| --- | --- | --- |
| `waiting` | 排着队等开工（`queue_pos` 是第几位，`waiting.kind` 说明为什么排：`cap` 全局槽位满了 / `project` 同项目还有单在跑） | 服务自动派发 |
| `queued` | 已开起来，这一轮在跑 | — |
| `held` | 人按了「暂停自动推进」，一段跑完停在下一段门口 | 人点「继续」 |
| `implementing` / `ci_running` / `reviewing` | 跑在这一轮的开发、门禁、Agent 复核里 | — |
| `awaiting_gate` | 分析/设计段跑完，等人 approve / reject / 补需求 | 人 |
| `changes_requested` | 复核被打回或测试没过，等再跑一轮 | 人点「再跑一轮」 |
| `ready_to_merge` | 门禁 + 复核都过，等人合并 | 人 |
| `blocked` | 环境或前置条件不满足（仓库脏、Agent 没产出、被强制终止） | 先修再跑 |
| `merged` | 已合进基线 | 完结 |

**没有轮次预算这回事**：项目上的 `budget` 只是历史字段，不再拦截，跑多少轮由人决定什么时候停。

**并发有上限**：`config.json` 的 `factoryMaxRuns`（系统参数页「并发数」也能改），默认 5，范围 1–16，管的是「全局同时在跑几轮」；超了不是报错，是排 `waiting`。

**项目内串行**：一个项目只有一份工作区（用户仓库原地，或唯一一份工作副本），两轮并行会互相
checkout 掉对方的分支、把对方的改动 commit 走。所以同一个项目里已经有单在跑时，第二单也排
`waiting`，`waiting.kind = "project"`、note 里点名是哪条单占着。判活会连同心跳一起看：盘上
写着 `implementing` 但心跳超过 60 秒没更新的，是上一进程的尸体，不占项目。

**工作副本默认开**：新项目 `workCopy` 默认 `true`，老项目没有这个字段也按开处理——工厂在
`<factory home>/<项目>/work` 用 `git clone --shared` 建一份副本（对象库共用，建一次几秒），
checkout/commit/丢弃脏改动都在副本里做，不碰用户仓库；合并后把基线 `push_back` 回主仓库。
显式传 `"workCopy": false` 才原地在用户仓库里干活（脏工作区会被拒）。

**工单独立目录**：工单可以带 `"ownWork": true`（建单或改单时给，跑过一轮后不许改），
这张单就落在 `<factory home>/<项目>/work-<工单id>`，同样 `git clone --shared`，跟同项目
别的工单不共用分支和未提交改动。开工、合并、预检都按这张单自己的目录走，合并后照样
`push_back` 把基线推回主仓库。项目串行只约束「共用同一份目录」的工单：两单都独立目录
时可以并行（仍受全局并发上限约束）。项目 `workCopy:false` 时这个开关无效。删工单会
连带删掉它那份 `work-<工单id>`。列表摘要里带 `ownWork` 字段。

**工作目录与一键同步基线**：工单详情（`GET /api/projects/<pid>/tickets/<tid>`）的 `ticket.work`
带目录情况：`dir`（干活的实际路径，项目关了工作副本时是用户仓库）、`exists`、`dirty`、
`base`、`branch`、`behind`（副本基线比主仓库当前基线落后几个提交）、`own`、`userRepo`。
页面在标题下面直接显示这个路径，可复制。

`POST /api/projects/<pid>/tickets/<tid>/sync-base` 一键把主仓库基线拉进这张单的目录：
副本没建就先建；工作区脏直接报 `work_dirty`（不覆盖未提交改动）；正在跑报
`ticket_running`；随后 `fetch` + 快进/平移基线引用，工单分支还没含新基线就
`merge --no-ff` 合进去，冲突则 `merge --abort` 退回原样并报 `base_conflict`。
返回 `{behind, merged, merged_into, created, work}`。项目 `workCopy:false` 报 `no_workcopy`。
注意：每轮开工前的自动同步只对齐基线引用、不并分支；已经有提交的工单，工单分支要吃到新
基线只能点这个接口（下一轮是从自己上一轮的提交接着跑）。

**心跳与跨进程终止**：每轮每 10 秒写 `attempts/<n>/heartbeat.json`（pid/阶段/时间戳）。
重启巡检遇到心跳新鲜的轮次会跳过，不把别的进程正干的活判死；心跳早断的照旧标
`service_restart`。终止时若本进程没有这一轮的取消事件但心跳新鲜，会写
`attempts/<n>/cancel.request` 让对方自己收手，接口返回 `{"canceled": false, "pending": true}`。

## 3.2 接口

```bash
# 项目（repo 必须是 git 仓库；checks 与目标检查点同构，走 normalise_checks）
POST   /factory/api/projects
{"id":"demo","name":"demo","repo":"C:/path/repo","baseBranch":"main",
 "requireReview":true,"reviewAgent":"reviewer-1","workCopy":true,
 "checks":[{"id":"C1","type":"command","cmd":"python -m pytest -q","target":"退出码 0"}]}
GET    /factory/api/projects                 # 列表
GET    /factory/api/projects/<pid>           # 项目 + 指标（tickets/merged/attempts/firstPassRate/ciFails/reviewRejects）
POST   /factory/api/projects/<pid>           # 改项目设置
DELETE /factory/api/projects/<pid>           # 删项目（连同工单和目录）

# 工单
POST   /factory/api/projects/<pid>/tickets            {"title":"...","brief":"...","acceptance":["..."],"ownWork":true}
GET    /factory/api/projects/<pid>/tickets/<tid>      # 工单 + 每轮 attempt（ci / review / diffstat）
POST   /factory/api/projects/<pid>/tickets/<tid>      # 改标题/说明/验收/ownWork（跑过不许改）
DELETE /factory/api/projects/<pid>/tickets/<tid>

# 推进
POST /factory/api/projects/<pid>/tickets/<tid>/attempts   # 起一轮（没槽位就进 waiting 排队）
GET  /factory/api/projects/<pid>/tickets/<tid>/precheck   # 开工前预检：仓库脏不脏、基线对不对
POST /factory/api/projects/<pid>/tickets/<tid>/stage      {"action":"approve|reject","note":"..."}
POST /factory/api/projects/<pid>/tickets/<tid>/review     {"decision":"...","note":"..."}
POST /factory/api/projects/<pid>/tickets/<tid>/notes      # 补一条需求点；awaiting_gate 时补完自动重跑这一段
POST /factory/api/projects/<pid>/tickets/<tid>/rewind     {"stage":"analysis|design","note":"..."}
POST /factory/api/projects/<pid>/tickets/<tid>/cancel     # 强制终止这一轮（Agent 进程被收掉，这轮作废）
POST /factory/api/projects/<pid>/tickets/<tid>/hold       {"hold":true|false}   # 暂停/恢复自动推进
POST /factory/api/projects/<pid>/tickets/<tid>/merge      # 只接受 ready_to_merge

# 查「这一轮到底给 Agent 发了什么」
GET  /factory/api/projects/<pid>/tickets/<tid>/prompts?attempt=N

# 查「这一轮各阶段产出了什么」（analysis.md / design.md / diff.patch / test.md / verify.py / evidence.json / review.json）
# 只列文本产物；运行态的 heartbeat.json、cancel.request、attempt.json 不算；单文件超过 400KB 截断
GET  /factory/api/projects/<pid>/tickets/<tid>/outputs?attempt=N

# 工单附件（资料，不是指令）
GET  /factory/api/projects/<pid>/tickets/<tid>/attachments
POST /factory/api/projects/<pid>/tickets/<tid>/attachments          # multipart，字段名 files，可多个
POST /factory/api/projects/<pid>/tickets/<tid>/attachments/delete   # {"name":"x.csv"}
GET  /factory/api/projects/<pid>/tickets/<tid>/attachments/<fname>  # 预览/下载
```

工单附件的落盘口径（只有这一套）：`<factory home>/<项目>/tickets/<工单>/attachments/`。
**不放仓库**——每轮结尾都是 `git add -A` 提交，资料落进去会被提交进分支、污染 diff。
删工单时这个目录跟着 `tickets/<工单>` 一起清掉。文件名按「只有文件名」处理
（`../../x` → `x`），单文件 100 MB、单工单 1 GB；上限和校验复用 `autoloop/attachments.py`。
文档段、开发段、复核段的提示词末尾会自动追加一段附件事实（几个、绝对路径、只读），
没有附件时不加；附件目录坏了只 warn，不拦这一轮。

`prompts` 接口返回 `{ok, prompts:[{attempt, stage, status, items:[{label, at, agent, cwd, chars, bytes, text}]}]}`：
`attempt=0` 或不传＝全部轮次，`label` 取 `analysis` / `design` / `dev` / `review`（`test` 段不调 Agent，没有这一项）。
正文来自轮次目录里真实落盘的原文 `attempts/<n>/prompts/<label>.md`，同目录 `index.json` 记元信息；
升级前的老轮次没有这些文件，返回空列表而不是报错。
页面等价入口：工单详情每一轮右侧「看提示词」，也可以用深链
`/factory/?project=<pid>&ticket=<tid>&prompt=<n>` 直接打开。

**轮次口径（别混）**：`attempt` 是工单全局流水号，跨阶段连续；「第几轮」在界面上和提示词里
一律指**当前阶段的第几轮**（`_stage_round()` 只数同一 `stage` 且序号不晚于本轮的 attempt）。
提示词开头写的是「当前是「开发」段，这是本段第 2 轮（工单累计第 5 次）」。流水线节点可点，
点哪段就只列那段的轮次；默认当前段，卡片右上角可切「看全部」。

# 备份与恢复（管理端「备份与日志」）
GET  /api/admin/backup                        # 现场打一个 zip 并下载
GET  /api/admin/backups                       # 列出 backups/*.zip（版本/时间/大小/是否含库与工厂数据）+ 待恢复登记
GET  /api/admin/backups/<name>                # 下载某一份
POST /api/admin/restore                       # multipart：file=<zip> 或 name=<已有备份>；只登记，不立即恢复
DELETE /api/admin/restore                     # 取消待恢复登记
GET  /api/admin/logs                          # 只打包日志与执行响应

口径：备份含 config/rules/autoloop.db 与 chat.sqlite3（两个库都走 SQLite 在线快照，含 WAL 里未合并的事务）/
tokens.json/goal_v3/state/logs/plugins/skills/templates/factory/connectors（连接器实例与口令）/
connector-plugins（自己写的连接器代码，含 `_disabled` 里停用的）/rule-files（附件）；
不含 factory/<pid>/work 工作副本、cli.key、pid 等运行态凭据。`connectorDirs` 指到数据目录之外的
插件代码不在包里，要另外备份。
恢复不边跑边换库：`POST /api/admin/restore` 只写 `state/restore.pending.json`（记 sha256），
下次启动在 `main_serve()` 最前面应用，应用前自动打一份 pre-restore 备份，并清掉每个库的
`-wal/-shm/-journal`。恢复只覆盖不删，备份之后新增的文件会在返回体 `leftovers` 里列出。
同名备份不互相覆盖：同一秒内再打一份会自动加 `-2`。
CLI 等价入口：`backup create|list|inspect|logs|restore`，`inspect` 只看包不改数据
（能看出包里有没有聊天记录、连接器配置、连接器代码）。

# 一句话操作（首页对话框）
GET  /factory/api/assistant/prompts    # 快捷提示词（每条都对应一个真能执行的动作）
POST /factory/api/assistant            {"text":"...","project":"...","ticket":"..."}

话由 Agent 理解，再由后端按白名单执行：`status` / `create` / `run` / `cancel` / `pause` / `resume` /
`delete` / `approve` / `reject` / `note` / `rewind` / `merge` / `issues_pull` / `issues_sync` / `none`。
`delete` 这种不可逆动作执行前会回一句等你确认。**别指望关键词硬解析**：排查时才用
`AUTOLOOP_ASSISTANT_RULES=1` 强制退回规则匹配。

除了这些「管工厂」的动作，还有一个 `task`：用户要的是「某件具体的事被做成」（改代码、修 bug、
跑命令、写文档、查清楚一个问题），就直接交给 Agent 在**项目仓库**里做完再交一段总结，不解析
JSON、也不限一步一个动作——约束交给 Agent 自己的执行循环。项目没配仓库时落在
`<home>/workspace`。计划里的 `then` 数组最多 4 步，链上的下一步自动接上一步新建的
工单/目标/规则 id；不可逆动作不许进链；`task` 也不进链。

## 3.3 一轮里工厂替你做了什么

1. 工作目录是项目的「干活目录」：默认是工作副本 `<factory home>/<项目>/work`，`workCopy=false` 时才是用户仓库；
2. 仓库必须干净，否则直接 `blocked`（不覆盖工作区）；
2. 文档段只读仓库；开发段 `git checkout -b factory/<tid>-<n>`，基线 sha 记进 attempt；
3. 调 Agent 前把 prompt 原样落盘到本轮 `prompts/` 目录（留证，排查就看这里）；
4. 实现提示词里明确禁止 Agent 执行 git、改门禁、伪造结果；没改动就 `blocked`；
5. 生成 verify.py 在仓库里跑门禁，**判定看 evidence.json 里每条检查，不看脚本退出码**（本地回显：verify.py 永远 exit 0）；
6. requireReview 时再调一次 Agent 出 `{"verdict":"approve|request_changes","comments":[...]}`，解析不出 JSON 一律 request_changes；复核用的是 `reviewAgent`，没配才沿用 `agent`（同一个 Agent 给自己打分天然偏通过）；
7. 门禁 + 复核都过才 `ready_to_merge`，合并 `git merge --no-ff`，冲突 `merge --abort` 后报错；
8. 服务重启会把上一进程留下的「跑一半」轮次标成 `service_restart` 失败，人点「再跑一轮」即可；排队里的 `waiting` 会在启动后继续派发。

## 3.4 别做的事

- 别以为 mock-agent 的 `mutations` 会写文件：它只是账本，工厂要的是 `git status` 里真出现改动，没有就 blocked。
- 别把 `pythonVenv` 里的目录直接当解释器传：0.22.17 起 `_python()` 会把目录解析成 `Scripts/python.exe`。
- 别在页面里改门禁命令：工厂只从项目定义读，改定义走 API。
- 别手写/手改 `attempts/<n>/prompts/*.md`：那是证据，不是配置；要看直接查接口。
- 别按「轮次预算」跟用户解释停机原因：没有这条拦截，`blocked` 只会是环境或 Agent 输出的问题。

## 3.5 接一个新的工单数据源（插件化）

工单从哪来是可插拔的：每个来源一个 `Source` 子类，注册进注册表就接上了，
拉取弹窗、导入、同步、项目下拉全都复用。详细步骤与对照表见
`skills/autoloop/issue-sources.md`，接到一半先读它，别凭记忆写。

一句话版：

0. **先看有没有现成的**：内置 `gitee`、`github`、`excel`（本地 xlsx/csv）。
   用户说「把这张表/这个 excel 接成工单源」→ 不用写代码，直接在会话里说一句
   「把 D:\data\tickets.xlsx 接成工单源」，或到项目设置「工单源」点「＋ 添加一个源」、
   选「本地 Excel / CSV」、地址填绝对路径。会话动作是 `source_add`，会顺手试拉一次并列出条数。
   只有现成源都不满足（企业迭代平台、测试平台……）才往下走。
1. 在 `autoloop/factory/sources/` 下新建 `<名字>.py`，继承 `Source`，实现
   `resolve(repo_path, explicit, token)`、`list_issues(ctx, state, page, per_page)`、
   `get_issue(ctx, number)`；
2. 在 `autoloop/factory/sources/__init__.py` 末尾 `register("<名字>", <类>())`；
3. **一个项目可以配多个源**：项目字段是列表 `issueSources: [{source, repo, token, label}]`。
   新源注册后就能在项目设置的「工单源」里加一条（同一源可以加多条，比如两张表），
   需要凭证填 `token`，地址类参数（路径 / owner-repo）填 `repo`，备注名填 `label`。
   `label` 会显示在拉取列表和工单上；不填就显示「源名 · 位置」。
   老的单源字段 `issueSource/issueRepo/issueToken` 仍然可读（当成唯一一条），不用迁移。
4. 补 `tests/test_factory_sources_<名字>.py`，用假 HTTP 层跑通「列 / 取 / 错误映射」；
   多源相关改动抄 `tests/test_factory_sources_multi.py`（合并拉取、按源导入、按源同步）；
5. 页面实测：拉取弹窗顶部能切「全部源 / 单个源」、勾选能导入、同步下拉能只同步一个源。

### 多源口径（写代码前先记住）

- **稳定 key**：每个源有 `key = sha1("源名|地址")[:8]`，由 `_source_key()` 算，
  不按顺序编号。工单落盘时把 `source.key` 和 `source.source_label` 一起存下来，
  所以后来加源、删源、调顺序，老工单同步时还找得回自己那个源。
- **批量 vs 单个**：`source="all"` 表示遍历项目全部源；`key=...` 表示只认这一个源。
  `gitee_issues(source="all")` 会每源取第一页再合并、按 `updated_at` 倒序，
  每条带 `source_key`/`source_label`，并返回 `sources`（每源条数）与 `errors`（坏源单列）。
  单个源坏了不能挡住其它源——只有「项目只配了一个源且它坏了」才直接抛。
- **导入去重**：按 `(key, number)` 判定已导入；老工单没 key 时回落到按 provider 比。
  同批里同号不同源直接 `issue_id_conflict`，不能静默并成一条。
- **同步**：`sync_issue` 先按工单自己的 `source.key` 找源，找不到再按 provider 回落；
  `sync_all_issues(key=...)` 只跑这个源来的工单，`source="all"` 跑全部。
- **接口**：`GET /issues?source=all|源名&key=...`、`POST /issues/import {"items":[{key,number}]}`
  （老的 `{"numbers":[...]}` 照旧）、`POST /issues/sync {"source":"all"}` 或 `{"key":"..."}`。
- **别在前端硬编码源名**：显示一律走 `source_label`，判断走 `source_key`。

写文件型源（Excel/CSV/本地台账）就照 `sources/excel.py` 抄：它是完整实现，
列名别名表 `ALIASES`、状态归一 `_state()`、缺 openpyxl 的报错都在里面，
`tests/test_factory_sources_excel.py` 是配套用例。

用户说「帮我把 xx 接成工单源」时：先读 `issue-sources.md` 的契约与例子，
再按上面 5 步直接改代码 + 补测试，不要只给方案。

## 3.6 看外部对象和本项目库（连接器）

本节命令里的 `python` 都是「第零步」从 `/v1/health` 拿到的那个解释器，不要用系统 python。

会话里 `@` 到的东西，跟 CLI 取的是同一套：一个连接器实例（`@` 的第一层）、几类对象
（第二层，如 Gitee 的 `p/i/mr`、SQLite 的 `t/v`）、一个具体 key（第三层，如 issue 号、表名）。

**`@` 后面第一段必须写连接器实例 id，不是类型名。** 类型叫 `confluence` 不代表引用能写
`@confluence:p:101`——要看建实例时落下的 id（`connector list` 的第一列，或
`GET /api/connectors` 里 `connectors[].id`，常见是 `wiki`、`gitee`、`sqlite`）。
id 不对时那句话里的 `@` 不会变成引用行（默认只认已配置的实例 id），只是普通文字；
用户抱怨「@ 了没反应」先查这个。
会话里 @ 到对象后**只给一行指针**：`@<id>:<kind>:<key>「标题」跳转链接`。正文不在会话里铺
（页面上也不出对象卡），要读就用下面的 `connector get` 或对应 skill。
页面引用三种写法：`@<id>:p:123456`（默认空间里按 id）、`@<id>:s:DEV:p:123456`（指定空间）、
`@<id>:p:DEV/发布流程`（空间/标题）。

- 先看有哪些：`python -m autoloop.cli connector list`
- 再取正文：`python -m autoloop.cli connector get "@<id>:<kind>:<key>"`
- 要动它之前：`python -m autoloop.cli connector skill <id>` 取写操作手册

**连接器只读，写操作走 skill。** 会话里 @ 到某台连接器的对象时，现场会告诉你这台连接器
挂了哪份 skill（`connector skill <id>` 能取正文），以及三个环境变量
`AUTOLOOP_CONN_<实例ID大写>_BASE / _TOKEN / _USER`。改状态、发评论、建 Issue 这类动作
照手册里的接口和字段做，别自己猜路径；令牌只用变量引用，**不要 echo、不要写进回答**。
手册说令牌权限不够（401/403）就停下报告，换令牌是人的事。没挂 skill 的连接器要改，
就先说明没有手册，别硬试。

回的是人/Agent 都能直接读的东西：标题、状态、标签、正文；SQLite 是列清单、建表语句、
前 5 行样例。**别自己拼 SQL 去猜结构**，先 `connector get` 一次看清楚再说。

SQLite 连接器只认一个 `.db` 文件，只读打开（`mode=ro`），只跑 SELECT：

- kind `t` 表、`v` 视图，key 就是表名，例如 `@sqlite:t:messages`
- 写语句一定被拒——这不是权限没配好，是设计如此；要改数据得换文件或用别的工具
- 新增库不用改代码：系统参数 → 连接器 → 类型选 SQLite，把文件路径填在「数据库文件」

CNB（`cnb`）走 OpenAPI，kind `p` 仓库、`i` Issue、`pr` 合并请求，例如 `@cnb:i:12`；
地址填 API 端点，**内网是自家域名 + `/api`**，不写协议就按 https 补。令牌走 Bearer。

WPS 云文档（`wps`）走 AirScript Webhook，对象是多维表格里的数据表，kind `t`，
例如 `@wps:t:订单表`。「文件ID/脚本ID」填 `file_id/script_id`，服务地址可换内网域名；
脚本必须 `return JSON.stringify({code,msg,data})`，结果在 `data.result`。

两个类型的地址都只来自连接器配置，代码里没有写死域名——换环境只改这一栏。

Confluence（`confluence`，内网数据中心版）走 `atlassian-python-api`，账号 + 密码基本认证：
kind `p` 页面、`s` 空间，例如 `@wiki:p:101`（落在默认空间里找；页面在别的空间会直接告诉你写成
`@wiki:s:那个空间:p:101`）、`@wiki:s:DEV:p:101`（指定空间）、`@wiki:p:DEV/发布流程`（空间/标题）；
站点地址填 `https://wiki.<域名>`，表单里填「用户名 / 密码」两项，密码只落 `secret.json`。
探测四步：账号密码 → 认证 → 空间 → 页面；401/403/404 会翻成「认证失败 / 对象不存在」。
探测通过后，配置页会把可见空间列出来，点一下即填进默认空间。
会话里的页面卡显示标题、作者、修改时间，点标题或「跳转到页面」直接打开那一页。

连接器是插件：每个类型一个目录，`<连接器目录>/<类型>/connector.py`，主程序只留内核
（`autoloop/connectors.py`：配置存储、令牌、缓存、引用解析、加载插件）。目录按顺序扫、
后面的覆盖前面的同名类型：程序自带 `connectors/`（随版本升级）→ `config.json` 的
`connectorDirs` → 环境变量 `AUTOLOOP_CONNECTOR_DIRS` → 默认 `<数据目录>/connector-plugins`。
所以自己在用户目录里加的连接器不会被升级覆盖，想改内置的也放个同名目录即可。
改完在「系统参数 → 连接器」点「重新加载连接器」，或 `POST /api/connector-plugins/reload`，
`GET /api/connector-plugins` 能看扫了哪些目录、哪个插件加载失败。

插件拿一个 `ctx`：`ctx.cfg` / `ctx.secret` / `ctx.token` / `ctx.base_url()` / `ctx.http()` /
`ctx.post()` / `ctx.ref(kind,key,label,desc,url,params)` / `ctx.error(code,msg,hint,status)` /
`ctx.throttle()` / `ctx.home` / `ctx.timeout`。只有 `TYPE` 和 `probe(ctx)` 必须，
`search/resolve/detail` 缺哪个就报哪个不支持。想让这个连接器能当待办源，再加一个可选
`rows(ctx, kind, key, limit)` → `{"columns": [...], "rows": [{"id": ..., "cells": {列名: 值}}]}`，
有了它界面上 `canRows` 才是 `true`（见 3.10）。插件不 import 主程序，抛的异常会被包成
`connector_plugin_error` 并在界面指到文件。写法照 `connectors/README.md`，
现有五个类型（gitee / sqlite / cnb / wps / confluence）挑一个抄最省事。

用户让你「加个连接器 / 改某个连接器」时，落盘位置就是 `installDir`
（`GET /api/connectors` 里的 `installDir`，即 `connectorDirs` 的第一个或
`<数据目录>/connector-plugins`）：新建 `<installDir>/<类型>/connector.py` 后点页面上的
「重新加载连接器」（或 `POST /api/connector-plugins/reload`）即可，主程序代码一行不用改。
如果用户手上有现成的 zip 或目录，也可以让他自己走管理端「添加连接器代码」：
`POST /api/connector-plugins/import`，multipart 传 `file`（zip），或 JSON `{"path": "C:\\..."}`；
zip 认「哪个目录里有 connector.py」（套一层 `xxx-main/` 也行，根目录单个 `connector.py`
用包名当类型名），装进 `installDir` 后立刻加载，返回每个类型的加载结果。

插件的日常维护（界面和接口都在连接器页）：
- 停用/启用：`POST /api/connector-plugins/<类型>/disable|enable`。停用只是把目录挪进
  `<连接器目录>/_disabled/`（加载器跳过 `_` 开头的目录），代码不丢，随时能启用回来。
- 删除：`DELETE /api/connector-plugins/<类型>`，**只对用户目录里的插件有效**；内置的随程序
  发布，想改就在用户目录放同名目录覆盖。
- 版本：`TYPE` 可写 `version`（插件版本）与 `needs`（要求的最低主程序版本），对不上只提示
  不拦，`plugin_report()` 里进 `warn`。
- 自检：`GET /api/connector-plugins/doctor` 或 `python -m autoloop.cli connector doctor`
  （`connector plugins` 只看清单，都支持 `--json`）。它查插件契约（缺哪个函数、`baseUrl`
  没带协议、没写 `tokenHint`、版本对不上）和每个实例（类型没加载到、没配口令、没填地址、
  已停用）。写完插件先跑这个，别等用户在用的时候报错。
- 新插件骨架：复制 `connectors/_template/`（`_` 前缀不会被加载），改目录名即类型名；
  `test_connector.py` 是离线自测脚手架（假 `ctx.http`，验契约与错误翻译）。
- 内核请求已带退避重试：429/500/502/503/504 与瞬时网络错误自动重试两次（先看 `Retry-After`，
  否则 0.4s/0.8s，最长等 5 秒），429 重试完仍被限流报 `connector_rate_limited`。
  插件里不用自己再写重试。
- **插件要的第三方包**（`atlassian-python-api`、`requests` 之类）只有一条装法：装进 hub 那个
  venv（第零步），装完重启。插件没有自己的环境、也不是子进程，换解释器装等于没装。
  新增依赖顺手写进 `requirements.txt`，免得下次换机器又踩一遍。

## 3.7 按用户点名的 skill 做事（Skill 目录）

用户可以配一个 Skill 目录（系统参数 → Skill 目录，绝对路径），约定很原始：
**目录下每个子目录算一个 skill，目录名就是 skill 名，里面放 `SKILL.md`**。

会话里打 `/` 会列出这些子目录供选；发出去的正文里带 `/名字` 时，hub 已经把那个
`SKILL.md` 的开头正文拼进了你的现场，形式是「用户点名用 skill「x」，目录：…。以下
是要照做的内容：…」。

- 看到这段就照它做，别再问「你说的 skill 是什么」，也别凭名字自己编规矩。
- 现场里没有这段，说明目录没配、名字拼错或子目录没有 `SKILL.md`；这时按目录实情说明，
  不要假装读过。
- 想自己看一遍：`GET /factory/api/skills` 返回 `{configured, dir, exists, items:[{name, desc, hasSkill}]}`；
  读目录的实现是 `autoloop/skills.py`（`list_skills` / `used` / `context_lines`），
  用例在 `tests/test_skills.py`。

## 3.8 会话回答的写法（Markdown）

会话页把回答按 Markdown 渲染，提示词里（`factory/assistant.py` 的 `reply 怎么排版` 段）
也是这个口径：

- 一句话能说完就一句话，动作类确认（「已合并」「已重跑」）只留一行。
- 要分点、分步骤、贴命令、做对比时才用 Markdown：`-` / `1.` 列表、带语言的围栏代码块、
  表格、加粗关键结论。
- 不要用 `<br>`、`<div>` 之类 HTML 撑版式，不要整段加粗或多级标题。
- `reply` 是 JSON 字符串，换行写 `\n`；写裸换行会让整段计划解析失败。
- 解析时只去掉开头包住 JSON 的 ``` 围栏，reply 里的代码块原样保留（`_plan_from`），
  用例在 `tests/test_chat_prompt.py`。

## 3.8.1 会话列表：搜得到，也收得起来

会话多了以后「翻列表」不是找回方式，「搜」才是。存储是 `home/chat.sqlite3`（`factory/chats.py`）。

- `GET /factory/api/chats`：默认只给**活跃**的最近 50 段，并带回 `counts{active,archived}`。
  `?q=关键词` 在**标题和消息正文**里一起搜，命中正文的条目带 `hit:"content"`（标题命中是 `"title"`）；
  `?archived=1` 只看归档、`?archived=0` 只看活跃；`?project=<id>` 按项目筛。
- `POST /factory/api/chats/<id>/archive`，body `{"on": true|false}`：归档 / 移回列表。
  归档**只动 `archived_at` 一个字段**：消息一条不删、`updated` 不刷新，所以搜索照样能搜到、
  点开照样能看，列表排序也不会因为「归档」这个动作被搅乱。
- 口径：归档不是删除，是「从当下的注意力里挪走」。只加隐藏字段、不配搜索的归档方案是纯损失——
  真要做的判决标准是「你靠翻列表找历史，还是靠搜」；我们已经在靠搜了。
- 搜的时候 `%` `_` 按字面匹配（LIKE 已转义），否则搜「50%」会把整库捞出来。
- 用例：`tests/test_chat_search_archive.py`（7 条，含「归档后仍可搜」和「归档不动 updated」）。

## 3.9 上下文预算（别把窗口顶爆）

系统参数里有两项：**Agent 上下文大小**（`agentContextWindow`，token）和 **压缩阈值**
（`agentCompressAt`，百分比）。两者相乘就是这一轮允许的提示词上限。

- 闸门只有一处：`agent.run_agent` 在任何 Agent 进程起来之前调
  `context_budget.compress(prompt)`；工厂轮次、规则任务、会话问答全部经过它，别再在别处
  各写一份判断。
- 超限时留头（规则/现场说明）和尾（这次要干的活），中间换成一行
  「上下文超了上限，中间 N 字已压缩掉…需要细节就说一句让我重读」。所以写提示词时，
  关键约束要放头或尾，别夹在中间一大段里。
- 会话侧多一层轮次级压缩（`compress_turns`）：留最近 12 轮，更早的收成要点行。
- 估算不是真 tokenizer：中文按字、英文按 4 字符 1 token，宁松不紧。
- 要排查「是不是被压了」：`context_budget.report(text)` 回 `{tokens, limit, window, ratio, over}`。
- 连接器引用现场只给**指针**（`connectors.context_lines`）：默认最多 6 个引用、整段 900 字，
  每个对象一行 `@连接器:种类:id「标题」跳转链接`。
  正文、大纲、评论**一律不进上下文**——会话只负责让你认出「用户指的是哪个对象」，
  以及点一下就能跳到源站（Gitee issue/代码页、Confluence 页面）。
  要不要读、读多少，是**关联 skill 的事**：`env_for()` 给好
  `AUTOLOOP_CONN_<ID>_BASE/_TOKEN/_USER`，skill 自己按它的手册去取。
  自己动手取也行：`connector get <ref>`（全文）、`--outline`（只看结构）、
  `--offset/--limit`（分段读）、`--comments`（带评论）。
  `config.json` 里 `"connectorCtx": {"refs": 6, "chars": 900}`（`chars` 200–8000）；
  老的 `mode`/`bodyChars`（list/outline/body 三档注入正文）已废弃，配了也不生效。
- 会话页也不再渲染对象正文/状态卡：正文里的 @ 引用只显示一行小字 + 可点链接，
  「刷新」按钮和 Confluence 页面卡都已去掉。`/api/chat-mentions/detail` 仍可外部调用取正文。

## 3.10 个人待办与日历（/factory/api/todos）

用户说「记个待办：明天下午三点交周报」「把周三的周会删了」「这周还有啥没做」，走这一套。

**接口**（端口同上，`/factory` 前缀）：`GET|POST /factory/api/todos`、
`PATCH|PUT /factory/api/todos/<id>`、`DELETE /factory/api/todos/<id>`；
日历聚合读 `GET /factory/api/calendar?start=YYYY-MM-DD&end=YYYY-MM-DD`（跨度 ≤62 天）。

**字段**：`id`、`title`、`date`、`time`、`done`、`repeat`（`daily` / `weekly` / `monthly` /
`yearly`，也可留空）、`until`、`skip`（已勾掉的日期数组）。错误码：
`title_empty` / `bad_date` / `bad_time` / `bad_repeat` / `bad_until` / `bad_skip` / `todo_missing`。

**口径**，别自己发明：

- **重复待办勾掉只影响这一次**。`PATCH {"skip": ["2026-12-29"]}` 是整组替换，先把现有 `skip`
  读出来再追加；想取消勾选就从数组里去掉那一天。不要用 `done: true` 去「完成」一条重复待办
  ——那会把整条系列勾掉。
- 勾掉的那天**不会消失**：日历 item 会带 `skipped: true`，`status` 是 `done`，页面上是划线灰字。
- 改期就改 `date`，不要删了重建（id 会变，`skip` 也会丢）。
- 会话里说时间由本地规则解析（`autoloop/factory/when.py`），不花 token；解析不出来才落到 Agent。
  会话页默认 Agent 是 `opencode`，`GET /factory/api/chat-agents` 能查当前可选列表。
- 拖工单到某天 = 排计划日（`planDate`），不是改截止日；这和待办是两套东西。

### 待办源：从外部表格同步待办

用户说「把 WPS 那张表接成待办」「Confluence 那个页面里的表格同步过来」，走这一套。
页面入口是会话页日历头部的「待办源」按钮，接口是：

- `GET /factory/api/todo-sources` → `sources` + `connectors`（只列 `canRows: true` 的实例）
- `POST /factory/api/todo-sources`（新建/改）、`DELETE /factory/api/todo-sources/<sid>`
- `POST /factory/api/todo-sources/preview`（只读一遍，不落盘，用来拿列名）
- `POST /factory/api/todo-sources/<sid>/sync`（单源）、`POST /factory/api/todo-sources/sync`（全部）

**配置字段**：`label`、`connector`（连接器实例 id）、`kind`、`object`（WPS 数据表名 / Confluence 页面
ID 或标题）、`mapping`（`title` 必填、`date` 必填，`time` / `note` / `done` 可空）、
`doneValues`（默认 `已完成/完成/已关闭/关闭/done/closed/true/是/✓`）。

**口径**：

- 读表靠连接器插件的可选函数 `rows(ctx, kind, key, limit)`，WPS 走 AirScript `{"action":"list"}`，
  Confluence 读页面的 `<table>`（首行当表头）。插件没实现 `rows` 就是 `canRows: false`，不能当选。
- Confluence 的 `object` 可以带一个选表后缀：`123456`＝第一张表，`123456#2`＝第二张表，
  `123456#待办`＝表头含「待办」的那张。`rows` 会回 `tables` 清单（序号 + 表头 + 行数），
  界面上「试读」就把它列出来，告诉用户该填几号。
- Confluence 的日期列如果是编辑器里插的日期元素 `<time datetime="2026-12-23" />12月 23, 2026`，
  取的是 `datetime` 机器值，不吃本地化显示文本（英文站会变成 `Dec 23, 2026`，解析不出来）。
- 合并单元格（`colspan`/`rowspan`）会按占位展开，重名的表头补成 `时间(2)`，避免整行右移错位。
- 任务列表（`ac:task-list`）不是表格，`rows()` 读不到，会返回 0 行。
- **同步是单向的**：表是唯一真相。源里新增的这边新增，改了的这边按源改（本地 id 不动），
  源里删掉的这边**连带删除**；本地手动记的待办不受影响，本地勾选也不回写源。
- 没日期或日期解析不出来的行**跳过**，计入 `skipped`，不报错。
- 列名对不上时按「包含关系」再匹配一次（`事项名称` 能对上 `事项`），所以列改了名通常还能同步。
- 删除源会连带删掉这个源同步来的待办；`sync_all` 单源失败不影响别的源。
- 同步靠用户点按钮或调接口触发，**没有自动轮询**。

**错误码**：`source_need_connector` / `source_need_object` / `source_need_title` / `source_need_date`
（HTTP 400，`preview` 与新建共用同一套校验）；连接器报错原样透传到 `lastSync.error`。


## 3.11 提示词输入框里的 @ 引用与 / 技能补全

凡是让用户「写一段话交给 Agent」的输入框，都接了同一套补全组件
`autoloop/static/js/prompt-input.js`（挂 `window.PromptInput`）。会话页那套是页面内自带的，其余页面用它：

```html
<script src="/static/js/prompt-input.js?v={{ version }}"></script>
<script>PromptInput.watch('#f_prompt, #f_assist');</script>
```

`watch()` 收一个逗号分隔的 CSS 选择器，走 `document` 事件委托，所以对**后渲染出来的**
输入框（弹层、抽屉、动态用例行）同样有效，不用在每次 render 后重新挂。

**输入约定**

| 打字 | 弹出 |
| --- | --- |
| `@` | 目标 / 任务 / 项目 / 待办 + 每个开着的连接器 |
| `@goal:` `@task:` `@project:` `@todo:` | 该类清单，继续打字即筛选（标题和 id 都参与匹配） |
| `@gitee:` | 这个连接器能引用的对象种类（仓库 / Issue / 合并请求…） |
| `@gitee:i:` | 该种类的对象，关键字走后端搜索 |
| 行首或空格后的 `/` | Skill 目录里的技能（`/autoloop` …） |

选中后写入的是纯文本引用：`@goal:g_xxx`、`@gitee:i:123`、`/autoloop `。

**执行时怎么变成上下文**（`autoloop/prompt_refs.py`）

组件只负责「输入方便」，能不能被执行链路认出来是另一件事。现在三条主链路都会在**发提示词之前**
展开一次，只做两类引用：

| 写进去的 | 到了 Agent 那里 |
| --- | --- |
| `@连接器实例:种类:对象id` | id + 标题 + 直达链接，加一句「改它走哪个 skill、凭据在哪个环境变量」；正文和大纲不进提示词，模型要读按 skill 自己去取 |
| `/skill` | 该 skill 的目录和 `SKILL.md` 正文 |

- 开通位置：规则任务（`kernel.py` 派发时）、工厂工单（`factory/service.py` 的 `_run_attempt`，
  展开说明/验收条件/追加备注后由 `_agent()` 干到每个阶段的提示词前面）、目标执行（`goal_v3` 的说明）。
- 凭据只走环境变量（`AUTOLOOP_CONN_<ID>_BASE/_TOKEN/_USER`），不进提示词、不进历史、不进日志：
  规则任务在 `worker.py` 里按 `job.prompt` 反查注入，工厂/目标在调 `run_agent` 时传 `extra_env`。
- 展开发生在**执行时**而不是落库时：周期规则今天跑和下周跑，@ 到的对象可能已经变了。
  展开结果带 `[引用对象]` 哨兵，重试/续跑不会重复套一层；内容太长会自动截断。
- **只扫人写的那几段**：工单说明/验收条件/备注、规则提示词、目标说明。系统模板里的 `/opt/app`、
  `/api/xxx` 不扫，否则会被当成 `/skill`。

**已接的框**：`index.html` 的 `#f_prompt` / `#f_assist`；`factory.html` 的 `#tBrief` / `#tAc` /
`#eBrief` / `#eAc` / `#addNote` / `.fx-case textarea`；`goal_v3.html` 的 `#f-outcome` / `#dOutcome` /
`#srcAgentText`。系统级模板（`#systemPrompt`、`#tplContract`、`#tplAutomationDiscipline`）和评价反馈框
故意没接，插 `@`/`/` 会污染模板语义。


## 3.12 知识检索（/factory/api/kb/*）

一句话：**问「为什么 / 怎么 / 在哪 / 是哪条」这类问题时，先把本机资料找出来垫在问题前面，答案带可点来源。**
不是搜索框，是会话的一部分——人问出来，答案里的 [1][2] 能点回原文。

**四个接口**

| 接口 | 干什么 |
| --- | --- |
| `GET /factory/api/kb/health` | 各源是否可用 + 索引条数（`sources.index.docs`）、是否落后（`stale`）、监听线程在不在（`watching`） |
| `POST /factory/api/kb/ask` | `{q, project}`：只出卡片、落两条消息（提问 + 结果）。**会话页已不再调用**（答案改由 Agent 给），留给脚本/集成按 id 取卡片 |
| `GET /factory/api/kb/doc?id=&q=` | 点开一张卡看全文，`q` 用来返回要高亮的词（`terms`） |
| `POST /factory/api/kb/sum` | SSE，把命中的几条交给 Agent 归纳（这一步才花 token）。会话页的入口已移除，接口保留 |
| `POST /factory/api/kb/reindex` | 手动重建一次，返回各源条数。排查用，正常不需要点 |

**表格取数走 MCP，不进检索索引**

`kb` 索引里只有会话 / 事实 / 待办 / 规则 / 记忆 / 交付物 / wiki 这些文档类，**表格不进索引**
（行级内容进 FTS 会把榜单冲烂，而且每改一次表就得重建）。问表格时由 agent 自己调 MCP 工具：

| 动作 | 工具 | 参数 |
| --- | --- | --- |
| 列行 | `excel_list_issues` | `path`（表格绝对路径）、`state`（open/closed/all）、`page`、`per_page` |
| 取单条 | `excel_get_issue` | `path`、`number` |

server 就是 `tools/mcp/excel_server.py`（纯标准库 stdio JSON-RPC，内部复用 `ExcelSource`，
列名别名/状态归一跟连接器完全一致）。注册在 agent 自己的配置里，不在会话层：

```bash
opencode mcp add excel --global -- <python> <包目录>/tools/mcp/excel_server.py
# iCode 则是改 %APPDATA%\chrys\agents\<Agent>.yaml 的 tools.mcp（改前备份）
```

路径从哪来：用户 `@` 引用的对象是确定性的，路径随提示词一起进去；没引用就让 agent 问一句。
`opencode.json` 的项目级配置**只在 git 仓里生效**，所以这里一律写全局（`~/.config/opencode/opencode.jsonc`）。

**索引为什么要管生命周期**

`knowledge.sqlite3` 是本地 FTS5 索引，灌的是 AutoLoop 自己的数据：会话、事实、待办、规则、长期记忆、交付物。

- 每条 doc 带一个重建代号 `gen`。重建不是先清空再灌，而是给这一轮一个新 gen，灌完把旧 gen 整批回收。
  这样重建期间查询不会撞上空库，源里删掉/改 id 的条目也会跟着消失。
- 同一个 id 重复灌会先删掉 `doc_fts` 里那一条再插，否则 `doc` 表替换了、全文索引里却留两份，同一条内容在结果里出现两遍。
- 老库（没有 `gen` 列）打开时自动补列，老行 gen=0，第一次重建就回收，不用手工删索引文件。

**自动刷新（不用人点，也不靠谁来问）**

`Retriever` 起一个后台线程：每 5 秒对数据目录的几个文件做一次 `stat`（mtime+size）算指纹，
变了就先记下、等它安静 15 秒再重建一次（聊天在写的时候不会一边写一边重建）。
成本：指纹约 13ms/次、不查库不调模型；重建 200 多条约 0.7 秒，纯 sqlite 写入，**都不花 token**。
指纹落盘在 `meta` 表里，所以服务停着的时候源被改过，下次启动也会补一次。

**外部源（现在是替身）**

| 逻辑源 | 现在读什么 | 接真源要做的 |
| --- | --- | --- |
| WPS 表格 | 本地 `.xlsx`（`knowledge/fixtures/excel/`） | 换成在线表格 API，实现同样的 `search()`/`health()` |
| CNB 代码 | Gitee 镜像（issue / doc / code） | 换 CNB OpenAPI，`search` + `fetch` + `code search` 三个方法 |
| Confluence | **真 REST**（配了地址就走接口，没配退回 mock md） | 已接好，换个地址就能指到内网 DC |

**Confluence 已走真接口**（`ConfluenceSource`，只用三个端点：`/rest/api/content/search?cql=`、
`/rest/api/content/{id}?expand=body.storage`、`/rest/api/space`）。开三个环境变量即生效：

```powershell
$env:AUTOLOOP_KB_CONFLUENCE_BASE = "https://wiki.example.com/confluence"   # 或本地 mock：http://127.0.0.1:8099/wiki
$env:AUTOLOOP_KB_CONFLUENCE_TOKEN = "<Bearer token>"
$env:AUTOLOOP_KB_CONFLUENCE_SPACES = "ENG,OPS"   # 圈范围：只同步这些空间（逗号分隔）
$env:AUTOLOOP_KB_CONFLUENCE_SPACE = "ENG"        # 老的单空间写法，等价于 SPACES=ENG
$env:AUTOLOOP_KB_INDEX_BODY_CAP = "800"          # 进索引的正文截断，默认 800 字
$env:AUTOLOOP_KB_MAX_PAGES = "0"                 # 单轮翻页上限（0=不设），防 _links.next 死循环
```

**为什么要圈范围、要截断正文**（实测数）：每页 600 字 ≈ 6.8KB 索引；每页 4000 字 ≈ 36KB、
写入 67ms/页。1 万页 4KB 正文就是 350MB + 十来分钟建库，同步还得全量拉一遍。
所以：范围写进 CQL 下推给服务端（不是拉回来再过滤），正文只进前 800 字，
「看全文」走 `fetch()` 读原文，不受截断影响。`health` 里会报出实际 `scope`（spaces / body_cap），
别让"以为只同步了一个空间、其实全站"这种事发生过第二次。

不配 `BASE` 就退回 `knowledge/fixtures/wiki/` 的 md 替身——离线开发和跑评测不该依赖网络。

CQL 只拼我们能保证语义的子句（`type = page`、可选 `space =`、`text ~`、`lastModified >=`）；
拼不出来的条件宁可不发，也不发一个自己都不确定的 CQL。未知子句在 mock 上直接返回 400，方便测试发现。

**`text ~` 的语义**别自己发明：真 Confluence 底下是 Lucene + 相关度，多词默认 OR、返回候选再排序。
这里踩过两次：实现成整串 substring 时问句永远匹配不上（gold set Recall@5 从 100% 假跌到 63%）；
实现成严格 AND 又被「哪些/里/字段」这种词筛掉正确的页（p009 正文根本没有「字段」二字）。
所以 mock 只做「有没有沾边」的粗筛 + 按命中比例排序，够不够相关交给适配器侧覆盖度打分。

本地联调用 mock（带宏和表格，可以离线验解析）：

```powershell
python scripts/confluence_mock.py --port 8099 --token devtoken   # /__health 免鉴权
```

**「看全文」的标题和链接**：外部源条目不在本地索引里（索引只灌本机数据），
`GET /api/kb/doc` 查不到行时会回头问源（`ConfluenceSource.describe`）补 `title` / `url`，
否则卡片只剩一个 id，点不开原文。

替身目录可用 `AUTOLOOP_KB_FIXTURES` 指到别处。要加一个新源：在 `knowledge/sources.py` 里实现
`name / health() / search(q, limit, since, min_cover) / fetch(id)`，再在 `Retriever.__init__` 里注册一行。

**外部源也进索引（千级页面必须这样）**

以前外部源是「每次提问现查」：wiki 上千页时每问一句都打一轮 CQL。源一挂就什么都查不到，
延迟也随页面数线性上涨。现在改成**外部源灌进本地索引**：

- 首次（或手动 `reindex`）：`iter_pages` 按 100 条一页翻完整个空间，整源换代写入。
- 之后每 600 秒（`Retriever.SYNC_EVERY`）后台拉一次 `lastModified >= 上次同步时间` 的页，
  只覆盖改过的那几条（`write_docs`，不动同一源的其它行）。
- **已同步的源不再在提问路径上现查**：查询只读本地表；命中不足 2 条时才回退问源。
- 同步游标落 `meta` 表（`sync:<source>`），重启不用重新全量。
- 增量只处理新增/修改，**删页靠 `POST /factory/api/kb/reindex` 全量回收**（换代时只回收该源）。
- 同步整轮串行（`_sync_lock`）：启动时后台自动同步与手动重建同时进来时，
  两轮 `replace_source` 交错会互相回收对方的代，千级 wiki 会凭空少一两百条。

相关接口：`POST /factory/api/kb/sync`（`{force}`，只登记后台任务立刻返回）、
`POST /factory/api/kb/reindex`（本地重建 + 外部源全量重拉）、`health` 里的 `sources.synced`。

千级基准（本地 mock，1200 页，同一台机器）：首轮全量同步 8.8–11 秒，增量 1.0–3.2 秒，
索引 1200 条，查询 p50 48ms / p95 96ms。

**检索是「多一份依据」，不是「能不能回答」的开关**

`POST /api/kb/probe`（`{q}`）只回 `{ok, n, top, worth}`，不出卡、不落消息。
会话页在知识模式下先 probe，**但答案永远由 Agent 给**：命中几条不是答案，
「找到 1 条（会话）。最相关的是…点卡片看全文」这种把检索叙述当回答，用户问
「如果只做一个你选哪个先」会被直接顶回去。所以 `runKB` 恒走 `runTurn`，
probe 只决定回答下面那行注脚：
`worth=true` → 「由 Agent 作答 · 依据在下面的参考来源里」；否则 → 「知识库里没有直接依据 · 由 Agent 回答（未引用文档）」。
判据是 `(n>=2 且 top>=0.6) 或 top>=0.9`。检索结果以 `context=` 形参进提示词，
**不拼进用户原话**（拼进去会让资料块里的「待办」「什么」之类词污染意图识别）。

`runKBCards`（出卡即答案）与 `kbSumBar`（让 Agent 串一下）已随这次改版删除；
`/api/kb/ask`、`/api/kb/sum` 接口仍保留，供脚本/测试直接调用。

**会话不进「参考来源」**

`kb.context()` 过滤 `meta.kind == "chat"` 的命中。人问一句，把自己以前说过的话引回来
（用词一样所以分数常到 0.9+）既不是证据也没有信息量，只会让卡片栏变成「会话 · 会话 · 会话」。
历史由对话本身承担。过滤后 `_search(limit*3)` 补偿条数。

为什么这么切：以前 0 命中会渲染一句「没找到相关的内容」，用户看到的是"这系统不会答"，
而实际上 Agent 还能翻仓库、也能直说不知道。没有依据 ≠ 没有答案，这两个别混。

**评测要用两套题**

| 题集 | 出题方式 | 用途 | 现状 |
| --- | --- | --- | --- |
| `knowledge/fixtures/goldset.json` | 从语料反写，词都撞得上 | 防退化 | 27 题：R@1 92.6% / R@5 100% / MRR 0.957 |
| `knowledge/fixtures/holdout.json` | 换说法重写，不复用页面措辞 | 测泛化 | 19 题：R@1 52.6% / R@5 63.2% / MRR 0.579 |

跑 `python scripts/eval_knowledge.py --set all --rebuild` 同时看两套，脚本会打印差距。
两套差距 20 个点以上说明检索在抄原词：词面检索的天花板就在这里
（「版本号」对不上「版本串」、「卡住」对不上「阻塞」），要跨过去得加语义召回，
不要靠往问句关键词表里堆词——那条路早前已经否决过。


