# 文档保鲜（docs 段）

代码改完、门禁过了，文档经常还停在上一版。工厂在 `test` 与 `merge` 之间加了一段
`docs`：拿本轮真实 diff 让 Agent 把受影响的文档和注释补齐，补完才允许合并。

```text
analysis → design → dev → test → docs → merge
```

## 这一段做什么

- 输入：本轮分支相对基线的 diff、工单与设计文档、项目配置的 `docPaths`。
- 动作：判断哪些文档真的被这次改动影响，改这些文件；顺带把改动函数的注释/docstring 补上。
- 产出：`attempts/<n>/docs.md`（改了哪些文档、依据是哪段 diff、判断为不需要改的地方），
  以及一次追加提交 `factory: docs refresh (#<tid> r<n>)`，`docs.patch` 落盘。
- 没文档需要改：这一轮通过，但 `docs.md` 里必须写清判断依据，不许空着。

## 配置：哪些目录算「要保鲜」

项目字段 `docPaths`，界面上在项目设置的「文档保鲜目录」，填仓库内相对路径，逗号分隔。

- 留空默认 `docs`、`README.md`。
- 可以填目录（`docs`、`handbook/api`）或具体文件（`README.md`、`CHANGELOG.md`）。
- 绝对路径和 `..` 会被清洗掉，最多 20 条。

```bash
curl -X PATCH http://127.0.0.1:4200/factory/api/projects/<pid> \
  -H 'Content-Type: application/json' \
  -d '{"docPaths":["docs","README.md","CHANGELOG.md"]}'
```

## 什么算越界

判定只有一条：**除文档之外的任何文件，这一轮只能多删/多改注释行**。

- 文档：命中 `docPaths`，或后缀是 `.md/.rst/.txt/.adoc`。
- 注释：diff 里新增/删除行 `strip()` 后为空，或以 `#`、`//`、`/*`、`*`、`<!--`、`-->`、
  `"""`、`'''` 开头。
- 拿不到某个文件的 diff 时不放行，宁可退回让人看。

越界时这一轮返回 `changes_requested`，`blocked_reason = 文档保鲜越界：…`，
列出第一处非注释改动，工单回到 `dev` 段重做；越界补丁留在 `attempts/<n>/docs_scope.patch`。

## 触发与跳过

- 自动：`test` 通过后由流水线自己开下一轮（`note` 写「测试通过，自动进入文档保鲜」）。
- 跳过：`docs` 不设人工闸门，也不进 `GATE_STAGES`；想临时不做就关掉项目、或在这一段开始前
  「暂停自动推进」，让它停在门口。
- 打回：`docs` 越界退回 `dev` 后，下一轮 dev 会在原分支上接着改，不会丢掉已经做好的提交。
