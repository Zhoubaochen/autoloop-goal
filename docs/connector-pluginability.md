# 连接器通用性与插件化（IL4HO7 补充）

> **这是一份设计方案，没有全部实施。** 现在仓库里的连接器是「一个类型一个目录的 Python 插件」：
> `connectors/<类型>/connector.py`（函数接口）+ 可选 `SKILL.md`（写操作手册），目录扫描顺序、
> 热插拔、停用、自检这些都已落地，见 [connector-design.md](connector-design.md) 和 `connectors/README.md`。
> 下文的分层配置（YAML 的 transport / auth / kinds）没有实现，也没有对应的加载器——现在写 YAML 不会生效。
> 只有在真的要去接一批同构系统、靠代码写 adapter 明显重复时，才按这份稿子做。

上版方案里"一个连接器 = 三个 Python 函数"的写法，接到第二个、第三个系统就会露馅：Jira 和 Confluence 是同一套 REST + 同一套认证，数据库根本不是 HTTP，WPS 是表格对象，问题库多半是自研接口。如果每个系统都手写一个 adapter，工作量线性增长，且每个都会自己发明一套分页、认证、错误处理。

结论先说：**把"接一个系统"拆成三层配置 + 一个薄 adapter，多数系统不写代码就能接；只有声明表达不了的才落到代码**。

## 一、分成四层，各自可插

```
1 接口族 transport   http-rest / graphql / sql / file(excel,csv) / mcp / cli / browser
2 认证 auth          token / api-key / basic / cookie / oauth2 / ak-sk 签名 / 数据库连接串
3 对象声明 kinds     一个 kind = 一次"列表查询 + 字段映射"，YAML 描述
4 adapter（可选）    只写声明写不出来的：游标分页、复杂签名、富文本清洗、写操作
```

前三层是配置，第四层才写代码。判断标准很直接：**这个系统的对象列表能不能用"一个 URL 模板 + 几个查询参数 + 字段路径映射"表达出来**。能，就只写声明。

## 二、对象声明的形态

一个连接器一份 `connector.yaml`，里面若干 kind。Jira 和 Confluence 只需要声明：

```yaml
id: jira
name: Jira
transport: http-rest
auth: {mode: token, in: header, key: Authorization, prefix: "Bearer "}
base_url: https://jira.intra/api/2
defaults: {project: OPS}
kinds:
  - code: i
    name: issue
    list:
      url: /search
      query: {jql: "project = {project} AND text ~ \"{q}\" ORDER BY updated DESC", maxResults: 30}
      rows: issues            # 取哪个字段当数组
      skeleton: [key, fields.summary, fields.status.name, fields.assignee.displayName]
    key: [key]                # 对象 key 从哪个字段来
    label: [fields.summary]
    desc: [fields.status.name]
    url_tpl: "{base_url_web}/browse/{key}"
    params: {issue: "{key}", project: "{defaults.project}"}
  - code: p
    name: 项目
    list: {url: /project, rows: null}
    key: [key]
    label: [name]
```

Confluence 换个 `url: /wiki/rest/api/content`、`query: {cql: "type=page and text ~ \"{q}\""}`、kind 叫 `pg`（页面），`params` 给 `pageId`。也就是说 Jira/Confluence 这层几乎零代码。

数据库不能套 REST，换 `transport: sql`：

```yaml
id: ops-db
name: 运维库
transport: sql
auth: {mode: dsn, driver: mysql, host: ..., database: ..., user: reader}   # 强制只读账号
kinds:
  - code: t
    name: 订单表
    list:
      table: orders
      columns: [id, order_no, status, updated_at]
      search: [order_no, customer_name]
      limit: 50
    key: [order_no]
    label: ["{order_no} · {status}"]
```

WPS 表格 / 问题库这种"表格式"的，kind 就是一张表或一个视图；CNB 是仓库 + 合并请求；本质都还是"列表 + 字段映射"，只是 transport 不同。

## 三、通用对象模型，所有系统收敛到一种 Ref

```
Ref = {connector, kind, key, label, desc, url, params, capabilities}
```

对话里 `@jira:i:OPS-142`、`@opsdb:t:A2024001`、`@wiki:pg:98304`、`@wps:s:预算表`、`@cnb:mr:42` 都解析成同一个结构。上层（@ 菜单、消息引用块、skill 参数）完全不需要知道背后是 HTTP 还是 SQL。

`capabilities` 决定能干什么：`search / get / create / update / comment / attach / query`。UI 上"这条对象能做什么"、skill 里给 agent 的命令清单，都由 capabilities 生成，不手写。

## 四、检索策略：不能都指望服务端搜索

数据库、内网老系统、部分 SaaS 没有像样的全文检索，逐次打远端会慢且不稳。分三种：

| 策略 | 用在 | 做法 |
| --- | --- | --- |
| 远端检索 | Gitee、Jira、Confluence（都有 CQL/JQL） | 直接把 q 塞进查询参数 |
| 远端列 + 本地过滤 | CNB 仓库列表、WPS 表格、问题库 | 拉一页（带 `updated_after`）后本地按 label/key 过滤 |
| 本地索引 | 数据库、大表、老系统 | 后台增量同步对象骨架到 SQLite（只有 key/label/desc/updated_at），@ 联想只查本地索引，点中后回源取详情 |

本地索引表就一张：`connector_objects(connector, kind, key, label, desc, updated_at, fetched_at)`。这批数据同时解决"@ 菜单秒开"和"离线也能引用"。

## 五、认证与凭据：一次做对

统一成 `auth` 块，基类负责注入，adapter 不碰 header：

- `token` / `api-key`：header 或 query，支持自定义前缀（`Bearer`、`token`、`PRIVATE-TOKEN`）
- `basic`：用户名 + 密码或应用密码
- `cookie`：整段 Cookie 粘贴，针对只能浏览器登录的内网系统
- `oauth2`：client_id/secret + refresh_token，本地存 refresh，过期自动换
- `ak-sk`：云厂商签名（CNB、部分对象存储），签名逻辑做成可插的 signer
- `dsn`：数据库连接串，只允许读账号，连接池按连接器隔离

安全约束：凭据只落 `secret.json`；出网请求由基类统一走代理配置；日志里 URL 的 query 参数一律打码（token 常在 query 里，这是最容易漏的地方）。

## 六、skill 由声明自动生成，不手写

每个连接器在接入后自动生成 `skills/connectors/<id>/SKILL.md`：可引用的 kind 列表、`@` 语法示例、每条命令的实际调用方式（`autoloop connector call <id> search --kind i --q "..."`）、以及写操作的能力边界。手写 skill 必然跟配置漂移，生成就不会。

agent 侧只认两个入口：`search(kind, q)` 拿候选，`get(kind, key)` 拿详情；其余动作按 capabilities 拼。这样接十个系统和接一个系统的 agent 体验一致。

## 七、什么时候必须写代码

只在四种情况破例，其他都别写：

1. 分页/游标不是 offset 或 page，而是不透明 token（部分国产 SaaS）
2. 鉴权要签名或多次握手（ak-sk、SSO、NTLM）
3. 返回体是富文本/二进制，要转成纯文本摘要（Confluence 的 storage 格式、Word 附件）
4. 写操作需要业务编排（如"提 MR 前先建分支"）

写的话也只是一个 `hooks.py`，覆盖 `list()` / `detail()` / `write()` 里需要的那一个，声明部分继续复用。

## 八、连这些系统的具体落法

| 系统 | transport | 认证 | 对象 kind | 备注 |
| --- | --- | --- | --- | --- |
| Gitee / GitHub | http-rest | token | p 项目、i issue、mr | 一期样板 |
| Jira | http-rest | token（云）/ basic 或 cookie（内网 DC） | p 项目、i issue | JQL 检索，字段映射多点但全在声明里 |
| Confluence | http-rest | 同 Jira | sp 空间、pg 页面 | CQL 检索；正文按需拉，进来只留标题和摘要 |
| WPS 表格 | http-rest（开放平台 / AirScript webhook） | token | s 表格、r 记录 | 已有 airsheet 那套脚本可复用，record 当对象 |
| CNB | http-rest | token | r 仓库、mr、i issue | 与 Gitee 同构，声明换 base_url 即可 |
| 数据库 | sql | dsn（只读账号） | t 表 / v 视图 | 禁止自由 SQL，只跑声明的模板查询 + LIMIT + 超时 |
| 问题库 / 任务系统 | http-rest（多为自研） | token / cookie | 视业务定 | 大概率落在"远端列 + 本地过滤"或本地索引 |

## 九、怎么验证这套抽象够用

不靠口头判断，拿四个异构系统做收敛测试：Gitee（REST+token+有搜索）、Jira（REST+JQL+字段路径深）、一个 MySQL 库（SQL+只读账号+无搜索）、WPS 表格（表格式+记录对象）。

验收口径：**这四家全部只写 YAML、零 Python**，就说明抽象站得住；哪家被迫写代码，就说明声明层缺了哪种能力，补的是声明语法而不是又加一个 if。

## 十、分期修订

- M1：transport 只做 http-rest，auth 做 token/basic，声明层跑通 Gitee + Jira（两家都是 REST，验证字段映射和 JQL 这类"查询参数带表达式"的形态）
- M2：加 sql transport 与本地索引表，接一个数据库和 WPS 表格；auth 补 cookie、oauth2
- M3：hooks.py 逃生口、signer、写操作能力与白名单、连接器导入导出

原方案里"一个连接器三个函数"的写法，作为 `hooks.py` 的兜底保留，不再是默认路径。
