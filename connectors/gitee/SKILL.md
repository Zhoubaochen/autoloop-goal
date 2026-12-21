---
name: gitee
description: 用 Gitee 连接器给的地址和令牌去改 Issue/PR：改状态、加评论、建 Issue、关联 PR。连接器只读，任何写操作都在这里做。
---

# Gitee 写操作

连接器只负责把对象认出来（`@gitee:i:IL4HO7` → 标题、状态、链接），**它不改任何东西**。
要改，就按下面的方式直接调 Gitee API。

## 凭据从环境变量拿

会话里引用过这个连接器时，Agent 进程里已经有：

| 变量 | 含义 |
| --- | --- |
| `AUTOLOOP_CONN_<ID>_BASE` | 接口根地址，例如 `https://gitee.com/api/v5`（内网是兼容层，同路径） |
| `AUTOLOOP_CONN_<ID>_TOKEN` | 访问令牌，只对本次会话注入 |
| `AUTOLOOP_CONN_<ID>_USER` | 用户名（配了才有） |

`<ID>` 是连接器实例 id 的大写形式（实例 `gitee` → `AUTOLOOP_CONN_GITEE_*`）。

**令牌不许出现在命令回显、日志、回答正文里。** 一律用变量引用，不要 echo 出来。

```bash
# 先确认拿到的是哪个实例（有多个实例时按 @ 里那个 id 取）
printenv | grep '^AUTOLOOP_CONN_.*_BASE$'
```

## 认证方式

Gitee 走 query 参数最简单，也最不容易被代理改坏：

```bash
curl -sS -X GET "$AUTOLOOP_CONN_GITEE_BASE/repos/$OWNER/$REPO/issues/$NUMBER?access_token=$AUTOLOOP_CONN_GITEE_TOKEN"
```

（Bearer 头也行：`-H "Authorization: token $AUTOLOOP_CONN_GITEE_TOKEN"`。）

## 常见写操作

改 Issue 状态（`state`：`open` / `progressing` / `closed`）：

```bash
curl -sS -X PATCH "$AUTOLOOP_CONN_GITEE_BASE/repos/$OWNER/$REPO/issues/$NUMBER" \
  -H 'Content-Type: application/json' \
  -d '{"state":"progressing"}'
# 地址里不带 token 时，加 -H "Authorization: token $AUTOLOOP_CONN_GITEE_TOKEN"
```

加评论：

```bash
curl -sS -X POST "$AUTOLOOP_CONN_GITEE_BASE/repos/$OWNER/$REPO/issues/$NUMBER/comments" \
  -H 'Content-Type: application/json' \
  -H "Authorization: token $AUTOLOOP_CONN_GITEE_TOKEN" \
  -d '{"body":"已在 0.22.59 修复，回归见 tests/test_xxx.py"}'
```

建 Issue（`repo` 不写就用连接器的默认仓库）：

```bash
curl -sS -X POST "$AUTOLOOP_CONN_GITEE_BASE/repos/$OWNER/$REPO/issues" \
  -H 'Content-Type: application/json' \
  -H "Authorization: token $AUTOLOOP_CONN_GITEE_TOKEN" \
  -d '{"title":"...","body":"...","labels":"bug"}'
```

查 PR / 合并：`GET /repos/{owner}/{repo}/pulls/{number}`、`PUT /repos/{owner}/{repo}/pulls/{number}/merge`。

## 动手之前

1. **先 GET 一次看现状**：状态已经是目标值就别再 PATCH，写操作要幂等。
2. **批量改之前先列清单给人看**（哪些单、从什么状态到什么状态），人点头再执行。
3. 只改这一件事涉及的字段，别顺手改标题、标签、指派人。
4. `repo` 从连接器的默认仓库取；跨仓库时在回答里写清仓库名，别让人猜。

## 出错怎么办

| 现象 | 多半是 | 怎么办 |
| --- | --- | --- |
| 401 / 403 | 令牌只读，或没勾 `issues` 写权限 | 告诉人去连接器里换一个有写权限的令牌；不要绕过 |
| 404 | owner/repo 或 issue 号不对 | 用 `GET /repos/{owner}/{repo}` 核对仓库名 |
| 400 `state is invalid` | 状态值不在 `open/progressing/closed` | 按上面三个值改 |
| 429 | 被限流 | 等几秒重试一次，还不行就报告，别循环打 |

失败就把 HTTP 状态和接口回的错误 `message` 原样报出来，别自己编原因。
