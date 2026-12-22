# 连接器设计方案（IL4HO7）

> 本文是连接器的**一期设计稿**，讲「对象怎么接进来、怎么被引用」。通用性与插件层（三层配置 + 薄 adapter、
> 目录扫描顺序、热插拔）见 [connector-pluginability.md](connector-pluginability.md)；实际行为以代码和 README 为准。

会话里能接外部系统：系统参数里加「连接器」tab 配好一个系统，之后对话里 `@gitee:i:IL4AMF` 就能把这个对象带给 agent，agent 拿对应 skill 去操作它。

**引用只读**：能接、能查、能 @、能把对象信息交给 agent。**写操作不走 adapter**，而是由插件目录里的
`SKILL.md`（写操作手册）+ `connector skill <id>` 交给 Agent 执行，令牌只进进程环境，见 README「连接器」一节。

## 一、概念

| 概念 | 是什么 | 关键字段 |
| --- | --- | --- |
| Connector 连接器 | 一个接进来的外部系统实例 | `id`（`gitee`）、`name`、`type`、`base_url`、`enabled`、`status` |
| Kind 对象类型 | 这个连接器支持哪几类对象，各有一个单字母代号 | `code`（`p`/`i`/`mr`）、`name`（项目/issue/合并请求）、`skill_op` |
| Credential 凭据 | 访问这个系统怎么证明身份 | `mode`（token/basic/cookie/none）、`in`（header/query）、`key` |
| Reference 引用 | 对话里那一段 `@gitee:i:IL4AMF` | `connector`、`kind`、`key`、`label`、`url` |

引用的语法固定三段：`@<连接器>:<类型代号>:<对象 key>`，可以只打前两段（`@gitee:i:`）让菜单列对象。三个层次，每层都能模糊匹配。

## 二、数据模型

配置放 home 下，一个连接器一个目录，跟 `factory/<pid>/project.json` 一个路子：

```
$AGENT_AUTOLOOP_HOME/connectors/
  gitee/
    connector.json     # id name type base_url enabled kinds proxy timeout 等非敏感字段
    secret.json        # 凭据明文，仅本机，读写 600（Windows 走 ACL）
```

`connector.json`：

```json
{
  "id": "gitee", "name": "Gitee", "type": "gitee",
  "base_url": "https://gitee.com/api/v5",
  "enabled": true, "proxy": "", "timeout": 15,
  "auth": {"mode": "token", "in": "query", "key": "access_token", "has_secret": true},
  "kinds": [
    {"code": "p",  "name": "项目",     "name_en": "Project", "search": "repos"},
    {"code": "i",  "name": "issue",   "name_en": "Issue",   "search": "issues"},
    {"code": "mr", "name": "合并请求", "name_en": "Merge request", "search": "pulls"}
  ],
  "status": {"ok": true, "checked_at": "2026-12-20T21:00:00+08:00", "detail": "48 个项目可读"},
  "created_at": "...", "updated_at": "..."
}
```

`secret.json`：`{"token": "..."} `或 `{"username":"","password":""}` 或 `{"cookie":"..."}`。列表接口永远不回明文，只回 `has_secret` 和末四位。

## 三、接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/connectors` | 列表，脱敏，带连通状态 |
| POST | `/api/connectors` | 新增（含一次探测，探测失败也能先存，标 `status.ok=false`） |
| PATCH | `/api/connectors/<id>` | 改配置 / 换凭据 / 启停 |
| DELETE | `/api/connectors/<id>` | 删除（连目录一起进回收站） |
| POST | `/api/connectors/<id>/test` | 重新探测，写回 `status` |
| GET | `/api/connectors/<id>/search?kind=&q=&limit=` | 给 @ 联想用，返回 `[{key,label,desc,url}]` |
| GET | `/api/chat-mentions` | 扩展：顶层多一段 `connectors: [{id,name,kinds:[...],status}]` |
| GET | `/api/chat-mentions?connector=gitee&kind=i` | 列该连接器该类型的对象（供第二、三层） |
| POST | `/api/chat-mentions/resolve` | 发消息前把 `refs` 解析成 label/url/skill 参数块 |

`resolve` 是给 agent 用的那一层：入参 `[{ref:"gitee:i:IL4AMF"}]`，出参

```json
{"ok": true, "refs": [{
  "ref": "gitee:i:IL4AMF", "connector": "gitee", "kind": "i",
  "skill": "connectors/gitee", "label": "IL4AMF 工单阶段加文档保鲜",
  "url": "https://gitee.com/autoloop_goal/autoloop/issues/IL4AMF",
  "params": {"repo": "autoloop_goal/autoloop", "number": "IL4AMF"}
}]}
```

`params` 是给 skill 直接用的入参，agent 不用自己拼 URL。

## 四、认证

一期四种模式都留字段，实现按顺序推进：

| 模式 | 字段 | 注入 | 典型系统 |
| --- | --- | --- | --- |
| token / api key | `token`、`in`（header/query）、`key` | `Authorization: token xxx` 或 `?access_token=` | Gitee、GitHub、Jira、Confluence |
| basic | `username`、`password` | Basic auth header | 内网老系统、Nexus、Jenkins |
| cookie | `cookie` | `Cookie:` 原样带 | 只能浏览器登录的系统 |
| none | — | — | 内网开放接口 |

配套三条约束：

- 凭据只在探测和请求时读，不写日志、不进 prompt、不落到工单/会话记录里
- `http_proxy` / `no_proxy` 支持按连接器配置（内网常见）
- 探测用最小成本接口（Gitee 用 `GET /user`），超时 15s，失败给出可读原因（401 → token 失效；DNS → 地址不对）

## 五、@ 引用交互

按你定的第四条来：**打 `@` 先展开连接器前缀，再逐层模糊匹配**。跟现有 `chat.html` 里那套 MENT 状态机是同一个东西，只加一层「连接器」。

1. 打 `@` → 菜单第一屏并列：目标 / 任务 / 项目 / 工单，下面是已启用的连接器（`Gitee`、`Jira`…，各带对象数或「未连通」）。
   目标任务项目保持现在的中文词，连接器用它自己的名字，两类混在一个列表里，靠图标或颜色区分。
2. 输 `gi` → 只剩 `Gitee`（匹配 id、name、别名都能中）。
3. 回车或输 `:` → 展开这个连接器的类型：`p 项目`、`i issue`、`mr 合并请求`。
4. 输 `i` + `:` → 列对象，边打边模糊匹配（`IL4` 命中 `IL4AMF`、`IL4HO7`），每行右边给状态或仓库名。
5. 选中落字 `@gitee:i:IL4AMF`，光标停在后面，菜单收起。
6. 发送时前端把这几个 ref 抽出来调 `resolve`，服务端把「引用块」拼在消息前面：对象名、URL、该用的 skill、`params`。agent 拿到就是现成的提示词，不需要自己去翻。

键位沿用现有：`↑↓` 选、`Enter`/`Tab` 落字、`Esc` 收、菜单开着但没匹配时 `Enter` 只收菜单不发消息。

## 六、插件化：怎么新增一个连接器

> 接入数据库、Confluence、Jira、WPS、CNB 这类多系统时，"每系统写一个 adapter"会线性膨胀。改为 transport / auth / kind 声明三层配置，多数系统零代码接入，详见 `docs/connector-pluginability.md`；本节的三函数写法退为 `hooks.py` 兜底。

一个连接器 = 一份配置 + 一个 adapter + 一个 skill，目录按类型分：

```
autoloop/connectors/
  base.py               # Adapter 抽象：probe() / search(kind,q) / resolve(kind,key)
  gitee.py              # 样板实现
  registry.py           # 扫目录注册、按 id 取实例、健康检查缓存
skills/connectors/gitee/SKILL.md   # 由脚手架生成，写清怎么读、怎么写、参数从哪来
```

`Adapter` 只要实现三个方法：

- `probe()` → 连通性与身份（返回可读结论）
- `search(kind, q, limit)` → `[{key,label,desc,url,params}]`
- `resolve(kind, key)` → 单条详情 + `params`

新增流程（这条要写成 skill，让 agent 也能照着接新系统）：

```
autoloop connector new --type gitee --id my-gitee --name "Gitee 内网"
```

脚手架生成 `connector.json`、`<id>.py` 骨架（三个待填函数 + 认证注入示例）、`skills/connectors/<id>/SKILL.md` 骨架，然后跑 `autoloop connector test <id>` 自检。认证注入由基类统一做，adapter 只管业务接口，别每个连接器各写一遍 header 拼装。

## 七、Gitee 样板（一期就做这一个）

- 认证：个人访问令牌，`GET https://gitee.com/api/v5/user?access_token=xxx` 探测
- 项目 `p`：`GET /user/repos?per_page=100&sort=updated`，key 用 `owner/repo`，label 用仓库名
- issue `i`：`GET /repos/{owner}/{repo}/issues?state=all&per_page=100`，key 用 issue 编号（`IL4AMF`），label 用标题，desc 用状态 + 指派人
- 合并请求 `mr`：`GET /repos/{owner}/{repo}/pulls?state=all`
- 对象 key 允许带仓库前缀：`@gitee:i:autoloop_goal/autoloop#IL4AMF`；不带仓库时用连接器配置的默认仓库（`autoloop_goal/autoloop`）
- `params` 直接给 skill 的入参：`{"repo":"autoloop_goal/autoloop","number":"IL4AMF"}`

## 八、界面

系统参数里加 tab「连接器」，列表两列：左边连接器名 + 类型，右边状态点（绿=可用、灰=未探测、红=失败）+ 最近探测时间 + 编辑/停用。

新增是四步引导：选类型 → 填地址与认证（token 输入框只写不回显，显示末四位）→ 探测（失败可跳过）→ 勾选要开放的对象类型。整页不加解释文案，失败原因写在状态点旁边一行。

## 九、安全与权限

- 凭据文件不进 git（`.gitignore` 加 `connectors/*/secret.json`），不进日志，不进 prompt
- 引用解析只读元信息（标题、状态、URL），不把 issue 正文整段塞给 agent，正文由 skill 按需拉
- adapter 只读；写操作由插件目录的 `SKILL.md` + `connector skill <id>` 交给 Agent，凭据只经
  `AUTOLOOP_CONN_<ID>_TOKEN` 进进程环境，不进 prompt、历史、日志
- 多用户场景下连接器归 owner，非 owner 只能看到「有连接器但不可用」

## 十、分期

| 阶段 | 内容 | 可验收的样子 |
| --- | --- | --- |
| M1 | 目录与配置、adapter 基类、Gitee adapter、`/api/connectors*`、@ 三层联想、resolve 拼提示块 | 配好 Gitee，打 `@gi` 能筛到 issue，选中落字，发给 agent 后消息里带对象块 |
| M2 | basic/cookie 认证、代理、更多 adapter（Jira、Confluence、飞书表格）、启停与探测历史 | 内网 Jira 用 cookie 接进来，`@jira:i:` 可用 |
| M3 | 连接器导入导出、团队共享凭据、连接器市场（「写操作白名单」不做——写操作改由插件自带的 `SKILL.md` 交给 Agent） | 能把一个连接器配置导出给别人导入 |

## 十一、待定

- 引用块是拼在消息正文（现在倾向这个，简单可见）还是作为结构化字段单独传（更干净，但要动会话存储）
- 一个连接器多个实例（两个 Gitee 站点）的命名规则：`gitee`、`gitee-intra` 靠 id 区分即可，是否要在菜单里显示别名
- 对象 key 是否需要稳定短 ID（issue 编号会变吗）——目前认为 Gitee issue 编号稳定，够用
