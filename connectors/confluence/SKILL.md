---
name: confluence
description: 用 Confluence 连接器认出的页面/空间引用去读正文与表格，必要时按 REST v1 直接调接口（加评论、改页面正文）；连接器本身只读。
---

# Confluence（内网数据中心版）

连接器负责「把对象认出来」：`@<id>:p:123456` → 标题、空间、版本、跳转链接。
它不发任何写请求。要改东西，按下面的方式直接打 REST v1。

## 引用怎么写

| 写法 | 含义 |
| --- | --- |
| `@<id>:p:123456` | 默认空间里的这一页（数字是页面 id，从地址栏 `pageId=` 抄） |
| `@<id>:p:发布流程` | 按标题找（只在默认空间里找） |
| `@<id>:s:DEV` | 空间本身 |
| `@<id>:s:DEV:p:123456` | 指定空间里的这一页（跨空间时写全） |

引用只给「身份证」（标题 + 链接），正文要时才取。取正文：

```bash
agent-autoloop connector get "@wiki:p:123456"          # 纯文本正文
agent-autoloop connector get "@wiki:p:123456" --outline # 只看标题层级，先判断要不要读全文
agent-autoloop connector get "@wiki:p:123456" --offset 4000 --limit 4000  # 长页面分段读
```

`--outline` 是省上下文的关键：一篇几千字的规范，先看目录再决定读哪段。

## 凭据从环境变量拿

会话里引用过这个连接器时，进程里已经有：

| 变量 | 含义 |
| --- | --- |
| `AUTOLOOP_CONN_<ID>_BASE` | 站点地址，例如 `https://wiki.corp.example.com`（**不带** `/rest/api`） |
| `AUTOLOOP_CONN_<ID>_USER` | 域账号 |
| `AUTOLOOP_CONN_<ID>_TOKEN` | 密码（数据中心版是账号密码，不是 API Token） |

`<ID>` 是实例 id 的大写（实例 `wiki` → `AUTOLOOP_CONN_WIKI_*`）。**密码不许出现在回显、日志、回答正文里。**

## 读（只读也能做）

```bash
# 页面正文（storage 格式 HTML）
curl -sS -u "$AUTOLOOP_CONN_WIKI_USER:$AUTOLOOP_CONN_WIKI_TOKEN" \
  "$AUTOLOOP_CONN_WIKI_BASE/rest/api/content/123456?expand=body.storage,version"

# 按 CQL 找页面
curl -sS -u "$AUTOLOOP_CONN_WIKI_USER:$AUTOLOOP_CONN_WIKI_TOKEN" \
  --get "$AUTOLOOP_CONN_WIKI_BASE/rest/api/content/search" \
  --data-urlencode 'cql=space="DEV" and type=page and title ~ "接入"'

# 空间下的页面清单
curl -sS -u "$AUTOLOOP_CONN_WIKI_USER:$AUTOLOOP_CONN_WIKI_TOKEN" \
  "$AUTOLOOP_CONN_WIKI_BASE/rest/api/content?spaceKey=DEV&limit=50&type=page"
```

页面里的表格要变成待办/清单，用连接器的读表能力（日历「待办源」就是这么取的），别自己正则 HTML：

```bash
agent-autoloop connector get "@wiki:p:123456" --json | head -c 200
```

## 写（只在人明确要求时做）

账号必须是可写账号，否则 401/403——**不要绕过，报告给人**。

加评论（最安全的一种写，先用它）：

```bash
curl -sS -u "$AUTOLOOP_CONN_WIKI_USER:$AUTOLOOP_CONN_WIKI_TOKEN" \
  -X POST -H 'Content-Type: application/json' \
  "$AUTOLOOP_CONN_WIKI_BASE/rest/api/content/123456/child/comment" \
  -d '{"type":"comment","container":{"id":"123456","type":"page"},
       "body":{"storage":{"value":"<p>已在 0.22.x 处理</p>","representation":"storage"}}}'
```

改页面正文：**必须先 GET 拿当前 `version.number`，再 PUT 且 `number` 要 +1**，否则会撞版本冲突：

```bash
# 1) 取现状（记下 version.number 和 body.storage）
curl -sS -u "$AUTOLOOP_CONN_WIKI_USER:$AUTOLOOP_CONN_WIKI_TOKEN" \
  "$AUTOLOOP_CONN_WIKI_BASE/rest/api/content/123456?expand=body.storage,version"
# 2) 带新版本号整体覆盖（不是增量合并，务必基于上一步的 value 改）
curl -sS -u "$AUTOLOOP_CONN_WIKI_USER:$AUTOLOOP_CONN_WIKI_TOKEN" \
  -X PUT -H 'Content-Type: application/json' \
  "$AUTOLOOP_CONN_WIKI_BASE/rest/api/content/123456" \
  -d '{"id":"123456","type":"page","title":"接入规范",
       "version":{"number":4},"body":{"storage":{"value":"<p>新正文</p>","representation":"storage"}}}'
```

## 动手之前

1. **先 GET 看现状**：内容已经是目标样子就别写，写操作要幂等。
2. **改正文前把「要改成什么」说给人听**，拿到「改吧」再 PUT——页面是全组共用的。
3. 只改这次涉及的段落，别顺手重排整页（diff 会看不清）。
4. 写成功把 `?pageId=` 链接回给人，让人自己点开确认。

## 出错怎么办

| 现象 / 机器码 | 多半是 | 怎么办 |
| --- | --- | --- |
| `connector_auth` 401/403 | 账号密码错，或这个账号没有该空间读权限 | 报告给人换账号；别试第二次 |
| `connector_not_found` 404 | 站点地址带了 `/rest/api`、空间 key 不对、页面 id 不存在 | 核对 `AUTOLOOP_CONN_<ID>_BASE` 只到域名 |
| `connector_unreachable` | 内网没通、证书是自签的、走了错代理 | 报告，别重试 |
| `connector_dependency` | 装了插件没装库 | `pip install atlassian-python-api` |
| 409 Conflict | 版本号没 +1 | 重新 GET 拿最新 `version.number` 再来 |

失败就把 HTTP 状态和接口返回的 `message` 原样报出来，别自己编原因。
