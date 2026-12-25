# AutoLoop 社区版

[English](README.en.md) · 简体中文

> 当前版本 **0.22.117** · MIT · 永久免费 · 可离线部署

[官网](https://zhoubaochen.github.io/agent-autoloop-site/) · [公众号原文](https://mp.weixin.qq.com/s/lXNxsyPbNTLZv-FyfaPnDQ) · [团队版申请](https://my.feishu.cn/share/base/form/shrcnLJ3AjdHBdCBvJBvnkfHHZb)

![Version](https://img.shields.io/badge/version-0.22.117-4F6BFF?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-11190F?style=flat-square)
![Python](https://img.shields.io/badge/python-3.8%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20Kylin-555555?style=flat-square)

让 CLI Agent 按定时、文件变化或外部事件自己接活；拿不准时发卡片找人拍板，回答后继续执行。

适合内网、单机自托管。默认只监听 `127.0.0.1`，不依赖云服务。

## 两个版本

| | 社区版（本仓库） | 团队版（私有包） |
| --- | --- | --- |
| 获取方式 | GitHub 直接 clone / 下载 | 填飞书表单申请邀请，不公开分发 |
| 许可 | MIT，永久免费 | 按席位授权 |
| 协作 | 单用户本地 Web | 成员长期身份、角色、停用与轮换 |
| 管理 | 不含成员、席位、团队后台 | RBAC、席位授权、成员后台 |

团队版申请请填写[飞书表单](https://my.feishu.cn/share/base/form/shrcnLJ3AjdHBdCBvJBvnkfHHZb)，注明团队名称、规模、使用场景和希望接入的 Agent 工具。

## 能做什么

- **定时任务**：用 5 段 cron 描述时间，到点自动调用 Agent。
- **文件变化**：盯指定目录，文件新增或修改时触发。
- **外部事件**：通过 HTTP 接收 CI、告警、工单等系统推送。
- **人工拍板**：Agent 需要确认时发卡片，人选完或回复后自动续跑。
- **长期目标**：定义目标说明和验收脚本，按轮执行、脚本硬验收、可选 Agent 复核，最后由你确认归档或打回。
- **待办与日历**：会话页中间的「日历」tab 是一张月网格，把四类东西聚合到同一天上看——
  目标截止日、工单计划日、自动化规则下次运行、你自己的个人待办；右侧是当天的清单。
  待办可以点「+」手填，也可以在会话里直接说「明天下午三点提醒我交周报」，时间、重复
  （每天 / 每周三 / 每月 5 号，可带结束日期）和标题都由本地规则解析，不花 Agent 的时间和
  token。待办卡拖到别的日子就是改期，工单拖过去就是排计划日（按住 Alt / Ctrl 落下是清空）。
  重复待办勾掉只影响「这一次」，当天仍留一条划线灰字可以回看，点一下能取消勾选让它回来；
  删除后 8 秒内有一条撤销条，点错能救回来。
- **执行留痕**：命令、响应、证据、耗时、触发来源都可查，支持导出 Markdown。
- **零 Token Agent**：`use: command` 把本地命令或脚本直接挂成 Agent；mock-agent 可在没有模型时模拟回复，适合演示、联调和冒烟测试。两者都不消耗模型 token。
- **通知通道**：桌面通知、钉钉、企业微信、飞书、Slack、Discord。
- **软件工厂**：项目把外部 issue 拉成工单，交 Agent 按阶段开发。工单源可以直接选
  「连接器」——地址和令牌复用「系统参数 → 连接器」里那一份，项目里只写实例 id
  （`gitee`，换仓库写 `gitee#owner/repo`），不用再为每个项目填一遍令牌；插件实现
  `issues()` 就能当工单源，没实现会明确说「这个类型还不支持」。
- **连接器**：把外部对象接进来，会话里 `@` 就能引用，卡片上直接看状态和行数。现在支持
  Gitee（仓库 / Issue / 合并请求）、SQLite（表 / 视图，只读打开、只跑 SELECT）、
  CNB（仓库 / Issue / 合并请求）、WPS 云文档（多维表格的数据表，走 AirScript Webhook）、
  本地 Excel（地址填目录或单个文件都行，引用到具体工作表，纯标准库解析、只读）
  和内网 Confluence（页面 / 空间，账号密码认证，走 `atlassian-python-api`）。
  CNB、WPS、Confluence 的地址都是配置项，内网私有部署直接填自家域名（CNB 一般是
  `https://<域名>/api`，WPS 一般是 `https://kdocs.<域名>`，Confluence 是 `https://wiki.<域名>`），
  代码里没有写死域名。Confluence 用账号密码认证，填好默认空间后 `@wiki:p:页面id` 直接就能用，
  `@wiki:s:空间:p:页面id` 可以指定别的空间；会话里的页面卡显示标题、作者、修改时间，
  点标题或「跳转到页面」就去 Confluence 那一页。
  **连接器是热插拔插件**：一个类型就是 `<连接器目录>/<类型>/connector.py` 一个目录，
  主程序只留内核。目录按顺序扫、后面的覆盖同名类型：程序自带 `connectors/` →
  `config.json` 的 `connectorDirs` → 环境变量 `AUTOLOOP_CONNECTOR_DIRS` →
  默认 `<数据目录>/connector-plugins`。自己的连接器放用户目录，升级覆盖不到；改内置的
  也只要放个同名目录。改完点「重新加载连接器」即生效，写法见 `connectors/README.md`。
  不想碰文件也行：连接器页「添加连接器代码」可以直接传 zip 或指一个本机目录，装进用户插件目录
  后立刻加载；同一处还给了段可复制的提示词，丢给 Agent 就能帮你写新连接器或改现有的。
  每个插件在页面上都能停用（代码挪进 `_disabled/`，随时启用回来）或删除，内置的只能覆盖不能删；
  `TYPE` 里写了 `version` / `needs` 会和主程序版本比对，对不上只黄字提示不拦用。
  装完想确认没装残，点「自检」或跑 `python -m autoloop.cli connector doctor`：插件缺哪个函数、
  实例指向没加载的类型、没配口令，一次列全。请求遇到 429/5xx 会自己退避重试两次。
  想写新插件，直接复制 `connectors/_template/`（骨架 + 离线自测脚手架）。
  **连接器只管认对象，改东西交给 skill**：插件目录里放一份 `SKILL.md`（写操作手册），
  `TYPE` 里写 `"skill": "<名字>"` 挂上。会话里 @ 到这台连接器的对象时，Agent 拿到的是
  一行指路（用哪份手册、`connector skill <实例id>` 怎么取）加上三个环境变量
  `AUTOLOOP_CONN_<实例ID大写>_BASE / _TOKEN / _USER`——令牌只进进程环境，不进 prompt、
  不进历史、不进日志。管理端连接器列表会标出 `skill gitee ✓`／`✗ 文件缺失`／`未关联 skill`；
  新增/编辑表单里的「写操作 skill」输入框带候选和即时校验，名字打错当场红字，不用等保存后才发现。
  手册可以放在插件目录里随插件分发，也可以放进 Skill 目录自己维护。
- **Skill 目录**：在系统参数里填一个目录，每个子目录算一个 skill（里面放 `SKILL.md`）；
  会话里打 `/` 就能选，发送时把这个 skill 的正文写进 Agent 现场。连接器目录里自带的
  `SKILL.md` 也能这样用（`/gitee`），不用再往 skill 目录复制一份。
- **回答富文本**：会话里的回答按 Markdown 渲染（标题、列表、代码块、表格、链接），也认
  安全的 HTML 片段；每条回答右下角能一键切到「源码」，看到 Agent 吐的原文。给 Agent 的
  提示词也按这个口径写：一句话能说完就一句话，要分点、分步骤、贴命令、做对比时用 Markdown。
- **贴图提问**：会话输入框里直接 `Ctrl+V` 贴截图（拖进去也行），图跟这句话一起发出去，
  存在 `chat-files/<会话>/`，刷新后消息里还看得见。命令行 Agent 大多读不了图，所以还多做
  一步：用系统自带 OCR 把图里的字抽出来一起写进现场，报错、界面文案这类问题照样能答；
  认不出字（纯图形、照片）就直说看不到，不许编。一次最多 6 张，认前 2 张。
- **一句话做完整件事**：说过「建个工单并开工」不用再来一句「开工」。计划支持 `then` 链，
  后端把后面最多 4 步按顺序接着做完（下一步要的 id 自动接上一步新建的）；不可逆动作
  （删、合并）不许进链，必须单独一句确认，链条中途失败会停下来如实说哪步没成。
- **会话能直接干活**：说「把这个 bug 修了」不用再绕成工单。这类「要一件具体的事被做成」的
  话走 `task` 通道：Agent 在项目仓库里自己读代码、改、验证，回来给一段总结（动了哪些文件、
  怎么验的、还差什么），不解析 JSON、也不限一轮一个动作。项目没配仓库时落在 `<home>/workspace`。
- **上下文预算**：系统参数里填「Agent 上下文大小」和「压缩阈值」，所有调 Agent 的地方
  （工厂轮次、规则任务、会话问答）都按这两个值判断；超了就压缩历史和中段内容，留头和尾，
  多轮交互不会把窗口顶爆。连接器引用另有硬上限：默认 6 个引用、整段 900 字，**上下文里
  只有 `@连接器:种类:id「标题」跳转链接` 这一行指针**——正文、大纲、评论一律不进上下文，
  会话页也只渲染成一行可点链接。要不要读对象、读多少，交给关联的 skill（或 Agent 自己用
  `connector get <ref>`：`--outline` 只看大纲、`--offset/--limit` 分段读、`--comments` 带评论）。
  `config.json` 的 `connectorCtx` 只剩 `refs`/`chars` 两个数（老的 `mode`/`bodyChars` 已废弃）。
- **@ 内部对象也给一行「跳过去」**：`@项目`、`@工单`、`@任务`、`@目标` 引用了本应用里的东西，
  消息底部同样是一行小字，但链接指向应用内对应页面（项目页 / 工单页 / 自动化规则页 /
  `/v3/?goal=<id>` 的目标详情），点一下直接到位，不用从左边导航一层层点下去。内部这四种
  由后端就地解析成标题 + 相对链接，不走连接器；外部对象仍然指回源站。两段式写法的引用
  （`@工单:issue_XXX`）以前因为只认三段式而被整条漏掉，这次一并修了。
- **备份与恢复**：管理端一键打包成 zip，带 `manifest.json` 和逐文件 sha256，恢复前先校验。
  范围是「丢了会心疼的全部」：`config.json`/`rules.json`、`autoloop.db`（目标与工单）、
  `chat.sqlite3`（会话记录）、`tokens.json`、目标/工单附件、技能、模板、工厂数据，以及
  `connectors/`（连接器实例与口令）和 `connector-plugins/`（自己写的连接器代码，含停用的）。
  两个库都走 SQLite 在线备份接口，WAL 里没落盘的事务一起进包；恢复时先清掉旧的
  `-wal/-shm` 再落地，重启服务后生效。不含 `.venv`、工厂工作副本和大附件。
  注意 `connectorDirs` 指到数据目录之外的插件代码不在包里，那些目录要自己另外备份。

核心只依赖 Python 标准库；Web 管理页需要可选的 Flask。

## 环境要求

- Python 3.8+
- Windows、Linux 或麒麟
- 一个能非交互运行的 CLI Agent，例如 iCode、Claude Code、Codex

## 快速开始

### Windows

联网安装：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

离线安装，先在有网机器构建离线包：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_offline_bundle.ps1
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Offline -Wheels .\wheels
```

安装后打开：

```text
http://127.0.0.1:4177/admin
```

首次初始化会生成一次主口令并打印在安装输出里，请当场保存。忘了可以重设：

```powershell
python -m autoloop key token
```

### Linux / 麒麟

```bash
git clone https://github.com/Zhoubaochen/autoloop-goal.git
cd autoloop-goal
./scripts/install.sh
```

离线安装：

```bash
./scripts/install.sh --offline --wheels ./wheels
```

也可以手动用 venv 跑（这个 venv 就是 hub 和连接器共用的那个，依赖都装它里面）：

```bash
python3 -m venv /opt/aa-venv
/opt/aa-venv/bin/pip install -r requirements.txt
cd /opt/autoloop-goal
/opt/aa-venv/bin/python -m autoloop up
```

数据目录默认是 `~/.agent-autoloop`，Windows 是 `%USERPROFILE%\.agent-autoloop`。要换目录：

```bash
export AGENT_AUTOLOOP_HOME=/data/agent-autoloop
```

### 启停

Linux：

```bash
./autoloop.sh start
./autoloop.sh status
./autoloop.sh logs
./autoloop.sh stop
./autoloop.sh restart
```

Windows：

```powershell
autoloop.bat start
autoloop.bat status
autoloop.bat logs
autoloop.bat stop
```

### 用哪个 Python（别装错地方）

hub 和连接器插件跑在**同一个**解释器里（插件是进程内 import 的，不是子进程）。默认就是安装脚本
建的那个 venv，发布包里是 `.venv`。要确认是哪一个，直接问 hub：

```bash
curl -s http://127.0.0.1:4177/v1/health
# {"ok":true,"python":"/opt/autoloop-goal/.venv/bin/python","venv":true,"version":"0.22.117"}
```

跑 CLI、装依赖都用这个路径：

```powershell
& .\.venv\Scripts\python.exe -m autoloop.cli connector doctor
& .\.venv\Scripts\python.exe -m pip install 包名
```

Windows 也可以直接用包装脚本（自己优先 `..\.venv`，找不到才退回 PATH 上的 `python`）：

```powershell
bin\agent-autoloop.cmd connector doctor
```

装进系统 Python 或 `--user` 里 hub 是看不见的；装完要 `autoloop.bat restart` 才生效。
`venv` 字段是 `false` 说明 hub 本身就跑在系统 Python 上，装依赖前先跟用户确认。

## 配置 Agent

配置文件是数据目录下的 `config.json`，可以从 `examples/config.example.json` 复制。

### 界面与日志语言

`config.json` 顶层加 `language`，启动时统一决定管理端默认语言和运行日志语言：

```json
{
  "language": "en"
}
```

支持 `zh`（默认）和 `en`。管理端右上角仍可临时切换中英文，切换结果按浏览器保存；新浏览器首次打开时使用这里的默认值。`AGENT_AUTOLOOP_LANG=en` 可在不修改配置文件时临时覆盖，适合容器或 systemd 环境。语言在进程启动时读取，修改后重启生效。

### iCode

```json
{
  "agents": {
    "icode": {
      "use": "icode",
      "binary": "icode",
      "agent": "Code",
      "quiet": true,
      "timeout": 3600
    }
  }
}
```

程序会拼出：

```bash
icode run "<提示词>" -a Code -C "<工作目录>" -q
```

可选角色：

| 角色 | 用途 |
| --- | --- |
| `Code` | 改代码、写文件 |
| `Explore` | 只读检查、查日志、看项目结构 |
| `General` | 通用问答、汇总 |
| `QA` | 跑测试、查质量 |

只想让 Agent 看结论、不想让它动文件时，用 `Explore`。

### 通用命令

不想用 `use: icode`，可以自己写命令数组：

```json
{
  "agents": {
    "my-agent": {
      "use": "command",
      "command": ["icode", "run", "{prompt}", "-a", "{agent}", "-C", "{cwd}", "-q"],
      "timeout": 3600
    }
  }
}
```

支持的占位符：

- `{prompt}`：提示词
- `{agent}`：任务选择的角色
- `{cwd}`：任务的工作目录
- 规则没填 `cwd` 时，`-C {cwd}` 这一对会整体去掉

命令是数组直传，不经过 shell。

### 本地仿真

没有 iCode 时，可以起 mock-agent：

```bash
python3 scripts/mock_agent.py --port 4198
```

然后把 `binary` 指到 `scripts/mock_icode.py` 的绝对路径。完整说明见 `docs/mock-agent.md`。

## 添加任务

命令行添加一条工作日检查日志的任务：

```bash
agent-autoloop add daily-log-check \
  --cron "30 18 * * 1-5" \
  --prompt "检查今天的日志和告警，有问题发卡片问我" \
  --agent icode \
  --agent-type Explore \
  --cwd /path/to/project
```

查看和删除：

```bash
agent-autoloop status
agent-autoloop rm daily-log-check
```

常用命令：

```bash
agent-autoloop up                 # 启动常驻服务
agent-autoloop status             # 状态、待拍板、最近任务
agent-autoloop try <规则名>        # 手动试跑
agent-autoloop answer <卡片id> <选项|文本>
agent-autoloop resolve <卡片id>
agent-autoloop why <任务id>        # 重放事实链
agent-autoloop check              # 校验配置
```

cron 是 5 段：`分 时 日 月 周`，周 `0` 是周日，`6` 是周六。

```text
0 9 * * *       每天 09:00
30 18 * * 1-5   工作日 18:30
*/30 * * * *    每 30 分钟
```

所有时间按北京时间解释，不受机器时区影响。

## Web 管理页

启动 hub 后打开：

```text
http://127.0.0.1:4177/
```

主要页面：

- **概览**：执行量、成功率、平均耗时、待拍板。
- **自动化任务**：新建、编辑、停用、复制、试跑。
- **执行记录**：状态、响应、耗时、触发来源、错误原因。
- **待拍板**：选项回复、自由输入、拍板链接。
- **系统参数**：鉴权、并发、保留期、外部事件入口。
- **访问令牌**：发临时令牌、邀请链接，仅管理员可见。

没装 Flask 时自动退回标准库 API，`/v1/*` 和回复页仍可用。

## 外部事件

规则侧配置：

```json
{
  "when": {
    "sources": ["http"],
    "types": ["ci.build.failed"],
    "objects": ["repo-1", "service-*"]
  }
}
```

投递事件：

```bash
curl -X POST http://127.0.0.1:4177/v1/events \
  -H "Authorization: Bearer <临时令牌>" \
  -H "Content-Type: application/json" \
  -d '{"type":"ci.build.failed","object":"repo-1","data":{"commit":"abc123"}}'
```

返回规则：

| 情况 | 返回 |
| --- | --- |
| 令牌不对或已失效 | `401` |
| 字段非法、超长、带控制符 | `400` |
| 合法但没有规则接收 | `200`，`matched:false`，`jobs:0` |
| 命中规则 | `200`，`jobs:N` |

`data` 只进执行记录，不进提示词。提示词里只有 `{type}`、`{object}`、`{changed}` 三个占位符。

在「系统参数 → 外部事件入口」配置整机准入：

- `hub.allowIps`：来源 IP 白名单，支持 CIDR
- `hub.ratePerMin`：每分钟上限，`0` 表示不限

外部接入建议用「访问令牌」页生成的临时令牌，不要直接发主口令。

## 拍板通知：只订阅你关心那几个任务

自动化任务要你拍板时，除了站内红点，还能在你自己的电脑上弹系统通知。**不用装客户端、不用 HTTPS**：服务端出一条只读事件流，本机跑个小监听器接它。

先看有哪些任务可订：

```bash
python -m autoloop.watch_cli --url http://192.168.1.3:4200 --token <口令> --list
```

第一次直接跑（不带 `--rules`）会列出任务让你勾编号，选完存在 `~/.autoloop-watch.json`，以后同一条命令沿用：

```bash
python -m autoloop.watch_cli --url http://192.168.1.3:4200 --token <口令> --rules 周报提醒,发票自动归档
```

要点：

- **按任务订阅**：没选中的任务拍板不会打扰你；订阅为空（`--all`）= 全都收。
- 只推 `ask`（等你拍板）和 `answer`（有人拍过板），普通结果通知不走这条流。加 `--notify-answer` 才会连“已有人拍板”一起提醒。
- 通知里带「去回：<地址>/reply」，点开就能拍板。`--dry-run` 只打印不弹窗，验收事件流用。
- 断线自己重连（退避到 30 秒），20 秒一次心跳，45 秒没动静按假死重连。
- 只有 Python 3.8+，不装依赖：Windows 走 WinRT Toast，macOS 走 `osascript`，Linux 走 `notify-send`；弹不出来就退回终端打印，不会假装成功。

跨机用要先把内网访问打开（`hub.host` 不是 `127.0.0.1`），并给防火墙放行 4200。

接口（都要口令）：

| 接口 | 用途 |
| --- | --- |
| `GET /api/watch/rules` | 可订阅的任务清单 + 当前在线监听器数 |
| `GET /api/watch/events?rules=a,b` | SSE 事件流，空 = 全部 |
| `POST /api/watch/test` | 推一条假拍板，自检通道通不通 |

## 多人共用一套：谁来过、谁说的、走了还在不在

内网分享给几个人一起用之后，会立刻冒出三个问题：出了事查不出是谁动的、同一段会话里分不清谁在说话、切个页面回来回答就没了。这一版都补上了。

**审计日志**（系统管理 →「审计日志」tab，老链接 `/audit` 会自动跳过去）：**只记增删改**——每次改配置、建工单、改规则、发问都留一条，带 IP、操作人、动作、对象、状态码和耗时。翻页面不记，否则一天几百条访问会把要看的那几条淹掉。被 Guard 挡下来的 401/403 单独标成「被拒绝」——真有人搞破坏，最先在这一列露头。

- 只记「谁在什么时间动了哪个接口」，**不记请求体**，口令和令牌不会进审计表。
- 只读请求一律不记：翻页面、静态资源、图标、拍板心跳、@ 引用解析都不占表。
- 只留最近 5 万条，超了从最老的丢；页面只读，没有「一键清空」。

**会话里的昵称**：默认拿访问 IP 当显示名（本机显示「本机」），点会话右上角可以改成自己的名字、加一条只有自己看的备注。名字只影响显示，**不参与权限判断**——权限还是看角色。

**多人同会话**：页面每 3 秒增量同步一次（切到后台会暂停，切回来立刻补一次），别人说的话会出现在同一段对话里，每条带说话人名字。

**切页面不丢回复**：Agent 跑到一半切走、刷新、换浏览器，回来能接着看到——服务端在内存里记着这一轮跑到哪一步、已经生成了多少字，页面回来先把这段画出来，再轮询到落库为止。只有服务重启会丢（那里本来就没人跑了）。

## 长期目标

目标模式把“定义、执行、取证、判定”分开。目标 v3 使用“目标说明 + 检查规则”：

1. 新建目标：填写目标名称、可核对的目标说明和工作目录。
2. 写验收规则：手工填检查命令和通过条件，或让 Agent 生成独立验收脚本。
3. 执行：Agent 只在目标工作目录里跑，不改验收规则。
4. 脚本验收：按硬断言逐条判定；不通过会保留证据，可再跑一轮。
5. Agent 复核是可选的第二意见，不替代脚本验收。
6. 脚本通过后由你拍板：确认归档，或填写原因打回；打回原因会带入下一轮。

每轮的命令、脚本输出、变更和复核报告都保留在该目标的 run 目录里。目标默认私有；设为公开后，访客只能看目标和状态，看不到工作目录、验收命令和内部数据。

## 知识检索

会话里问「分享链接怎么作废的」「哪些模块风险是高」，可以不用先教它去哪个文件里找：

- 会先在**本机自己的数据**里找一遍——会话记录、事实流、待办、自动化规则、长期记忆、交付物，
  索引落在数据目录的 `knowledge.sqlite3`（SQLite FTS5，建了就不动业务库）。
- 再去**外部源**找：先接的是三个替身（本地 Excel 当 WPS 表格、Gitee 镜像当 CNB 代码仓、
  mock markdown 当 Confluence），换真源只要实现同一个 `search()/fetch()` 接口。
- 找出来的资料会被垫在问题前面交给 Agent，答案里的 `[1][2]` 能点回原文；来源卡片默认折成一行
  「参考来源 N」，点开才铺开。只想快速定位、不想让 Agent 归纳时，卡片本身就已经是答案。

**外部源也进索引**：wiki 上千页时每次提问都现查太慢，源一挂就什么都查不到。所以 Confluence
页面会灌进本地索引——首轮全量（1200 页约 9 秒），之后每 10 分钟增量拉一次改过的页；
已同步的源查询只读本地表，命中太少才回退问源。手动入口 `POST /factory/api/kb/sync`、
`POST /factory/api/kb/reindex`（全量重拉，删页靠它回收）。

**索引会自己跟着变**：后台线程每 5 秒比一次数据文件的指纹（几毫秒，不查库、不调模型、不花 token），
发现变了就等安静 15 秒重建一次；重建 200 多条约 0.7 秒。内容改了会替换、源里删了会跟着消失，
不用重启，也不用点任何按钮。健康状态看 `GET /factory/api/kb/health`。

**评测有两套题**：`goldset.json` 是从语料反写的（同源，R@5 100%），`holdout.json` 是换说法重写的
（非同源，R@5 63%）。`python scripts/eval_knowledge.py --set all --rebuild` 两套一起跑并打印差距——
只看同源那套会把「抄原词」误判成「检索准」。回归用例
`python -m pytest tests/test_knowledge_retrieval.py tests/test_knowledge_index_lifecycle.py
tests/test_knowledge_external_index.py tests/test_confluence_source.py tests/test_web_kb_api.py -q`。
接口细节见 `skills/autoloop/SKILL.md` 的 3.12 节。

## 安全默认

- 默认只监听 `127.0.0.1`。
- 监听 `0.0.0.0` 或局域网 IP 时，必须设置访问口令。
- 主口令只存 PBKDF2 哈希，不存明文。
- 写操作校验同源，防 CSRF。
- `type`、`object` 和自由回答都会限长、折行、去掉控制字符和协议围栏。
- 外部内容只作为资料，不能获得指令能力。
- 请求体上限 1 MB。

生成或重设主口令：

```bash
python -m autoloop key token
```

公网反代时把域名写进 `hub.publicUrl`；需要强制 HTTPS 时设置 `hub.httpsOnly`。

## 目录结构

```text
autoloop-goal/
├── autoloop/              # 内核、CLI、Web、通道、事件源、模板与静态资源
├── bin/                   # 可执行入口
├── connectors/            # 内置连接器插件（每个类型一个目录）
├── deploy/                # 离线安装脚本
├── docs/                  # 使用说明
├── examples/              # 配置和规则示例
├── scripts/               # 安装、升级、打包、仿真
├── skills/autoloop/       # 给对话 Agent 的建任务技能
├── tests/                 # 单元测试和冒烟测试
├── AGENTS.md              # 代码维护指南
└── CHANGELOG.md           # 版本变更记录
```

## 测试

```bash
python -m pytest tests -q
```

大部分用例是函数式的，`unittest discover` 收集不到，别用它。

Linux 上还可以跑完整冒烟：

```bash
bash tests/run_all.sh
```

`tests/run_all.sh` 和部分 `smoke_*.py` 依赖 bash、桌面通知栈，Windows 上不适用。

## 已知限制

- 飞书走自定义机器人 Webhook，不是开放平台交互卡片。
- 钉钉支持 Stream 长连接和互动卡片，需要自建应用和卡片模板。
- 目标执行目前是单 executor 顺序执行。
- 目标执行目录的改动不会自动合回原仓库，完成后需要人工审查。
- 未实现 Node 版的 MCP 服务端。

版本细节和内部变更记录在 [CHANGELOG.md](CHANGELOG.md)，不在本文件展开。

## License

MIT
