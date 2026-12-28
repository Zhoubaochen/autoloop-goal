---
name: wps
description: 用 WPS 云文档连接器读多维表格（AirScript Webhook）；写入必须在 AirScript 脚本里先实现对应 action，连接器不代写。
---

# WPS 云文档（多维表格）

对象是「数据表」，不是整份文件。读表走 AirScript 的 `sync_task` Webhook：一个
文件里的一段脚本，脚本 `return` 什么，连接器就拿到什么。

## 引用怎么写

| 写法 | 含义 |
| --- | --- |
| `@<id>:t:订单表` | 这张数据表（名字从脚本的 `sheets` 里来） |

连接器配置里的「文件ID/脚本ID」写成 `file_id/script_id`，两个都能从 Webhook 地址里抄：

```
{服务地址}/api/v3/ide/file/{file_id}/script/{script_id}/sync_task
```

## 读

```bash
agent-autoloop connector get "@wps:t:订单表"            # 字段清单 + 前几行样例
agent-autoloop connector get "@wps:t:订单表" --outline   # 只看字段，先判断要不要细读
```

要整张贴成待办/清单，用连接器的读表能力（日历「待办源」走的就是这条，一次最多 500 行），
不要自己拼 URL 擤 JSON：

```bash
agent-autoloop connector list        # 先确认连接器 id 和默认 file_id/script_id
agent-autoloop connector skill wps   # 这份说明
```

## 直接打 Webhook（要拿完整数据时）

凭据：`AUTOLOOP_CONN_<ID>_BASE`（服务地址，公网 `https://www.kdocs.cn`、内网换成自己的域名）
和 `AUTOLOOP_CONN_<ID>_TOKEN`（脚本页「生成 API 令牌」）。令牌不许出现在回显里。

```bash
curl -sS -X POST "$AUTOLOOP_CONN_WPS_BASE/api/v3/ide/file/$FILE_ID/script/$SCRIPT_ID/sync_task" \
  -H "AirScript-Token: $AUTOLOOP_CONN_WPS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"Context":{"argv":{"action":"list","sheetName":"订单表","pageSize":200}}}'
```

返回形状固定两层：

```json
{"code": 0, "data": {"result": "{\"code\":0,\"data\":{\"records\":[...]}}"}}
```

`data.result` 是**字符串**，里面才是脚本自己包的 `{code,msg,data}`。两层都可能报错，
两层都要看。

## 写：先在脚本里加 action

连接器不代写。要写数据，得让脚本支持，再按脚本的约定调：

1. 打开这个文件的 AirScript 脚本，在 `action` 分支里加一条（示例形状，字段按你那张表来）：

```js
if (argv.action === "append") {
  const sheet = await Application.Drive.Files.Sheets.getSheet(argv.sheetName);
  const rec = await sheet.Records.create([{ fields: argv.fields }]);
  return JSON.stringify({ code: 0, data: { id: rec.id } });
}
```

2. 脚本页点一次「运行」确认没错，再「生成 API 令牌」拿到令牌（改脚本后旧令牌仍可用，
   但建议重发一次）。
3. 用 `action: "append"` 调，等同读那条 curl。

写之前必须：把「要写哪张表、写什么内容」说给人听，拿到明确同意再发；一次只写一条，
不要把整批变更一次性灌进去。

## 出错怎么办

| 现象 / 机器码 | 多半是 | 怎么办 |
| --- | --- | --- |
| `connector_need_repo` | 文件ID/脚本ID 没填全 | 按 `file_id/script_id` 补，两个 ID 都能从 Webhook 地址抄 |
| `connector_wps_error` 脚本返回非 0 | 脚本里没有这个 action，或参数名不对 | 打开脚本看 `argv.action` 分支，别猜 |
| `connector_http`「返回的不是 JSON 对象」 | 地址不是 `…/sync_task` | 用 Webhook 地址，不是文档浏览地址 |
| 401 / 403 | 令牌失效或没有这个文件的权限 | 报告给人重发令牌；别循环重试 |
| `data.result` 里 `code != 0` | 脚本内部逻辑报错 | 把内层 `msg` 原样报出来 |

`connector_not_found` 表示脚本里没有这张表——表名要跟 `action:"sheets"` 返回的名字一字不差。
