# 侧栏与顶栏结构

## 一级菜单
`autoloop/templates/_sidebar.html` 的 `<nav class="menu">` 只放四件事：会话 / 目标 / 自动化 / 软件工厂。
新增一级入口前先想清楚：它是「核心任务」还是「配置」。配置类一律走底部齿轮入口，不要再往菜单里加。

页面二级切换放在内容区顶部，不进侧栏。现有的唯一一处是会话页的
`button[data-view]`：`chat`（会话）/ `cal`（日历），深链接是 `#tab=cal`、`#tab=cal&date=YYYY-MM-DD`，
会话里 `@待办` 会带上 `&todo=td_xxx` 直接定位到那一条。

## 设置入口
`/admin` 的入口是侧栏底部的 `.rail-settings`（齿轮 + 「系统参数」/`Settings`），
只在 `current_role == 'admin'` 时渲染，高亮沿用 `nav_active in ['admin','settings','tokens']`。
样式在 `autoloop/static/css/ledger.css` 的 `.rail-settings` 段；它靠 `margin-top:auto` 贴底，
所以原来 `.rail-runtime` 上的 `margin-top:auto` 已经去掉，不要再加回来。

窄屏（`max-width:760px`）下侧栏变成顶部横条，`.rail-settings` 只显示齿轮。

## 右上角操作区
各页面顶栏右上角统一用 `<div class="ops-top">` 包裹，`ledger.css` 里对应一段
`.topbar .ops-top ...` 规则负责统一外壳：高度 32px、圆角 8px、字号 11–12px。

新页面要放操作按钮时，放进 `.ops-top` 里，不要另写一套尺寸；页面私有的控件（例如工厂页的
`.fx-actor` 执行人选择器）也在 `.topbar .ops-top` 下补一条覆盖规则，避免自带圆角破坏一致性。
