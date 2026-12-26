/* 管理端中英文切换：无刷新、保留路由/表单，用户录入内容不改写。
 *
 * 默认语言来自服务端 config.json 的 language（模板注入 window.__UI_LANG），
 * 用户点右上角切换后写入 localStorage，跨页面保持；没有本地选择时每次都以
 * 配置默认值为准，方便英文部署。
 */
(function () {
  'use strict';

  var KEY = 'autoloop.lang';
  var DEFAULT_LANG = window.__UI_LANG === 'en' ? 'en' : 'zh';
  var stored = '';
  try { stored = localStorage.getItem(KEY) || ''; } catch (e) {}
  // 服务端渲染的语言是准绳：本地记忆跟服务端不一致就丢掉，否则会出现
  // 「菜单被前端翻成英文、正文还是服务端渲染的中文」这种半中半英。
  if (stored && stored !== DEFAULT_LANG) {
    stored = '';
    try { localStorage.removeItem(KEY); } catch (e0) {}
  }
  // ?lang=en / ?lang=zh 是深链与验收用的显式覆盖，优先级高于本地记忆
  try {
    var qs = new URLSearchParams(location.search).get('lang');
    if (qs === 'en' || qs === 'zh') {
      stored = qs;
      try { localStorage.setItem(KEY, qs); } catch (e2) {}
    }
  } catch (e3) {}
  var lang = stored === 'en' || stored === 'zh' ? stored : DEFAULT_LANG;

  var EN = {
    /* 导航 / 页面 / 通用 */
    '概览': 'Overview',
    '目标': 'Goals',
    '软件工厂': 'Software factory',
    '工厂 / 工单流水线': 'Factory / Ticket pipeline',
    '工厂': 'Factory',
    '工厂 /': 'Factory /',
    '工单流水线': 'Ticket pipeline',
    '仓库': 'Repo',
    '基线': 'Base',
    '个文件': ' files',
    '条检查全部通过': ' checks passed',
    '新建项目': 'New project',
    '新建工单': 'New ticket',
    '工单': 'Tickets',
    '工单详情': 'Ticket detail',
    '工单 → 改动 → PR → 门禁 → 复核 → 合并': 'Ticket → change → PR → gate → review → merge',
    '还没有工单': 'No tickets yet',
    '还没有尝试': 'No attempts yet',
    '没有匹配的工单': 'No matching tickets',
    '选一条工单看它的尝试、门禁和复核': 'Pick a ticket to see its attempts, gates and review',
    '还没有工厂项目，先建一个': 'No factory project yet — create one first',
    '工单不存在': 'Ticket not found',
    '项目不存在': 'Project not found',
    '项目或工单不存在': 'Project or ticket not found',
    '不存在': 'Not found',
    '仓库工作区不干净，请先提交或清理': 'Repo working tree is dirty — commit or clean it first',
    'Agent 没有改动任何文件，本轮不算产生 PR': 'The agent changed no files, so no PR was produced this attempt',
    '一条工单只做一件事': 'One ticket, one change',
    '仓库必须是干净的 git 仓库': 'The repo must be a clean git working tree',
    '门禁按「命令|通过条件」一行一条；不填则不跑门禁。': 'One gate per line as "command|condition"; leave empty to skip gates.',
    '项目 id': 'Project id',
    '名称': 'Name',
    '仓库路径': 'Repo path',
    '基线分支': 'Base branch',
    '每次预算': 'Budget per ticket',
    '执行 Agent': 'Agent',
    'Agent 复核': 'Agent review',
    '门禁检查': 'Gate checks',
    '需要（复核通过才可合并）': 'Required (review must approve)',
    '关闭（门禁通过即可合并）': 'Off (merge once gates pass)',
    '标题': 'Title',
    '说明': 'Brief',
    '验收条件': 'Acceptance',
    '一行一条，由门禁脚本判定': 'One per line, decided by the gate script',
    '这个改动要解决什么，边界在哪': 'What this change solves and where its limits are',
    '创建': 'Create',
    '取消': 'Cancel',
    '登记': 'Register',
    '排队': 'Queued',
    '实现中': 'Implementing',
    '门禁中': 'Gate running',
    '复核中': 'Reviewing',
    '待改': 'Changes requested',
    '可合并': 'Ready to merge',
    '已合并': 'Merged',
    '阻塞': 'Blocked',
    '状态': 'Status',
    '负责人': 'Owner',
    '未指派': 'Unassigned',
    'issue 状态': 'Issue state',
    '测试用例': 'Test cases',
    '待复核': 'To review',
    '已复核': 'Approved',
    '保存修改': 'Save',
    '退回重出': 'Reject',
    '通过，按清单执行': 'Approve & run',
    '加一条': 'Add case',
    '预期': 'Expect',
    '预期结果': 'Expected result',
    '步骤，一行一步': 'Steps, one per line',
    '测什么，一句话': 'What it checks',
    '开放': 'Open',
    '新建': 'New',
    '处理中': 'In progress',
    '已拒绝': 'Rejected',
    '已接受': 'Accepted',
    '已完成': 'Done',
    '草稿': 'Draft',
    '尝试': 'Attempts',
    '更新': 'Updated',
    '耗时': 'Duration',
    '改动': 'Files',
    '分支': 'Branch',
    '提交': 'Commit',
    '门禁': 'Gates',
    '复核': 'Review',
    '检查': 'Check',
    '结果': 'Result',
    '观测': 'Observed',
    '操作': 'Actions',
    '再跑一轮': 'Run another round',
    '开始实现': 'Start implementing',
    '合并到基线': 'Merge into base',
    '已提交本轮，后台在跑；页面会自动刷新': 'Round submitted; running in background. The page refreshes itself.',
    '阻塞原因：': 'Blocked: ',
    '搜索工单或编号': 'Search tickets or IDs',
    '自动化': 'Automation',
    'Agent 运行目录（固定）：': 'Agent working directory (fixed): ',
    '点击目录进入，选择一个已存在的绝对路径': 'Click a folder to browse and pick an existing absolute path',
    '护栏条件': 'Guardrail',
    '人工拍板': 'Manual review',
    '自动验收': 'Auto check',
    '周报 / 资料整理': 'Weekly report / materials',
    '内容发布包': 'Content publishing pack',
    'PPT / 汇报交付': 'Deck / report delivery',
    '未推送变更复核': 'Review unpushed changes',
    'Bug 修复交付': 'Bugfix delivery',
    '运维稳定性（指标类）': 'Ops stability (metrics)',
    '发布质量（指标类）': 'Release quality (metrics)',
    '性能预算（指标类）': 'Performance budget (metrics)',
    '成本护栏（指标类）': 'Cost guard (metrics)',
    '竞品监控': 'Competitor monitor',
    '单位': 'Unit',
    '02 执行范围': '02 Scope',
    '03 验收契约': '03 Acceptance contract',
    '04 交付物': '04 Deliverables',
    '自动归档': 'Auto archive',
    '三道闸同时满足才生效：配置里开着 autoArchive、工作目录在 autoArchiveDirs 白名单内、检查全是命令/文件。指标类检查永不自动归档。': 'All three gates must hold: autoArchive is on in config, the working directory is in the autoArchiveDirs allowlist, and every check is command/file. Metric checks are never auto-archived.',
    '检查点超时': 'Checkpoint timeout',
    '单条检查命令最多跑多久，单位秒，默认 300。手动试跑和正式验收用同一个值；正式验收脚本的总超时按「这个值 × 检查条数 + 60 秒」放大，所以不会被条数拖死。跑一次超过这个秒数就会判超时并从那一刻起跳过后续步骤，需要跑得更久的检查就把它调大。': 'How long a single checkpoint command may run, in seconds, default 300. Manual test runs and formal verification share this value; the verification script\'s total timeout scales as "this value x number of checks + 60s", so more checks will not starve it. A run exceeding this is marked timeout and later steps are skipped; raise it for checks that legitimately run long.',
    'Python 虚拟环境': 'Python virtualenv',
    '凡是执行 python 脚本都用这个虚拟环境：检查点命令、Agent 执行任务、手动试跑都走它，命令里写 python 或 python3 就落到它的解释器，不用改成绝对路径。填虚拟环境目录（例如 /home/me/venv），留空才用系统 python。保存后立即生效。': 'Every python script run uses this virtualenv: checkpoint commands, Agent task runs and manual test runs all go through it, so python or python3 in the command resolves to its interpreter, no absolute paths needed. Fill in the virtualenv folder (e.g. /home/me/venv); leave it empty to use the system python. Takes effect immediately after saving.',
    '执行范围': 'Scope',
    '验收契约': 'Acceptance contract',
    '定义检查': 'Definition checklist',
    '目标说明可判定': 'Goal description is decidable',
    '至少一条检查': 'At least one check',
    '每条检查有通过条件': 'Every check has a pass condition',
    '交付物在执行后确认': 'Deliverables confirmed after each run',
    '通知对象已设置': 'Notify target configured',
    '执行后写入证据包': 'Evidence pack written after each run',
    '保存后手动触发第一轮': 'First round triggers after save',
    '脚本验收通过即归档，不再等我拍板': 'Archive automatically once script checks pass, no manual review',
    'Agent 生成验收脚本': 'Generate acceptance script with Agent',
    '用自然语言描述规则，Agent 给出可编辑的脚本和检查命令': 'Describe the rule in plain language; the Agent returns an editable script and check command.',
    'Agent 始终在目标工作目录里执行，下面只决定脚本存到哪里。': 'The Agent always runs in the goal working directory; below only decides where the script is stored.',
    '默认与目标工作目录相同，也可以换到其他目录；不会改目标工作目录。目录不同时检查命令自动指向脚本绝对路径。': 'Defaults to the goal working directory; another folder is allowed and does not change it. When they differ, the check command points at the script by absolute path.',
    '确认后会把脚本写到「脚本存放目录」，Agent 运行目录始终是目标工作目录；不会改目标工作目录。': 'On confirm the script is written to the script folder; the Agent still runs in the goal working directory, which is never changed.',
    '目标账本': 'Goal ledger',
    '验收台账': 'Verification ledger',
    '目标详情': 'Goal detail',
    'OKR 一页纸': 'OKR one-pager',
    '行动台账': 'Action ledger',
    '本地': 'Local',
    '工作区': 'Workspace',
    '未变': 'flat',
    '目标 /': 'Goal /',
    '系统': 'System',
    '本地服务在线': 'Local service online',
    '自动化任务': 'Automation',
    '系统管理': 'System',
    '任务管理': 'Task console',
    '目标列表': 'Goals',
    '目标定义': 'Goal definition',
    '新建目标': 'New goal',
    '新目标': 'New goal',
    '空白目标': 'Blank goal',
    '从模板开始': 'Start from a template',
    '自动化任务': 'Automation',
    '规则': 'Rules',
    '规则详情': 'Rule details',
    '执行记录': 'Run history',
    '待拍板': 'To approve',
    '拍板记录': 'Decision history',
    '系统参数': 'Settings',
    '运行状态': 'Status',
    'Agent 管理': 'Agents',
    '通知通道': 'Notifications',
    '访问令牌': 'Access tokens',
    '备份与日志': 'Backups & logs',
    '全部恢复默认': 'Restore all defaults',
    '保存': 'Save',
    '保存定义': 'Save definition',
    '保存修改': 'Save changes',
    '取消': 'Cancel',
    '关闭': 'Close',
    '删除': 'Delete',
    '编辑': 'Edit',
    '更多': 'More',
    '打开': 'Open',
    '至': 'to',
    '导出': 'Export',
    '导出对话记录': 'Export transcript',
    '标题关键词，可不填': 'Title keyword, optional',
    '靠事件触发': 'Event-driven',
    '复制': 'Copy',
    '刷新': 'Refresh',
    '展开': 'Expand',
    '收起': 'Collapse',
    '全选': 'Select all',
    '清空': 'Clear',
    '清空 / 新增': 'Clear / add',
    '选择': 'Select',
    '测试': 'Test',
    '测试发送': 'Send test',
    '查看': 'View',
    '查看并整合': 'Review & merge',
    '下一步': 'Next',
    '上一页': 'Previous',
    '下一页': 'Next',
    '末页': 'Last',
    '全选': 'Select all',
    '删除选中': 'Delete selected',
    '跳过': 'Skip',
    '重跑': 'Re-run',
    '重跑验证': 'Re-run verification',
    '直接重跑': 'Re-run now',
    '试跑': 'Test run',
    '手动试跑': 'Manual test run',
    '停止': 'Stop',
    '停用': 'Disable',
    '启用': 'Enable',
    '撤销': 'Revoke',
    '生成': 'Generate',
    '生成令牌': 'Generate token',
    '生成并复制': 'Generate & copy',
    '生成命令': 'Generate command',
    '创建备份并下载': 'Create backup & download',
    '导出备份': 'Export backup',
    '导出日志': 'Export logs',
    '导出 MD': 'Export MD',
    '复制 curl': 'Copy curl',
    '复制地址': 'Copy URL',
    '复制拍板链接': 'Copy decision link',
    '复制规则': 'Copy rule',
    '置顶': 'Pin to top',
    '取消置顶': 'Unpin',
    '已置顶': 'Pinned',
    '按住左侧 ⋮⋮ 拖动排序，点「置顶」固定到最前面': 'Drag by ⋮⋮ to reorder, pin to keep it on top',
    '顺序已保存': 'Order saved',
    '已置顶，并保存了新的顺序': 'Pinned and order saved',
    '已取消置顶': 'Unpinned',
    '排序没保存：': 'Order not saved: ',
    '置顶失败：': 'Pin failed: ',
    '导入任务': 'Import task',
    '新建规则': 'New rule',
    '新建自动化任务': 'New automation rule',
    '+ 新建自动化任务': '+ New automation',
    '+ 新建目标': '+ New goal',
    '+ 添加检查': '+ Add check',
    '添加通道': 'Add channel',
    '新增 Agent': 'Add Agent',
    '新建访问令牌': 'New access token',
    '设为默认': 'Set as default',
    '设为默认 Agent': 'Set as default Agent',
    '保存系统参数': 'Save settings',
    '保存系统提示词': 'Save system prompt',
    '保存提示词模板': 'Save prompt templates',
    '保存通知配置': 'Save notification config',
    '保存扫描间隔': 'Save scan interval',
    '保存入口设置': 'Save ingress settings',
    '保存评分与建议': 'Save rating & suggestion',
    '恢复默认': 'Restore default',
    '智能优化': 'Smart optimize',
    '让 Agent 帮我写': 'Let the Agent write it',
    '确认并创建': 'Confirm & create',
    '选择工作目录': 'Choose working directory',
    '使用此目录': 'Use this directory',
    '查看时段任务数': 'Check scheduled load',
    '查看该规则执行记录': 'View this rule\'s runs',
    '按任务': 'By task',
    '按拍板时间倒序': 'Newest decision first',
    /* 状态 / 结果 */
    '全部状态': 'All statuses',
    '全部来源': 'All sources',
    '全部触发类型': 'All trigger types',
    '全部拍板人': 'All reviewers',
    '排队': 'Queued',
    '排队/运行': 'Queued / running',
    '运行中': 'Running',
    '已完成': 'Completed',
    '完成': 'Completed',
    '失败': 'Failed',
    '已停止': 'Stopped',
    '等拍板': 'Awaiting decision',
    '已验收': 'Accepted',
    '已归档': 'Archived',
    '已复核': 'Reviewed',
    '已打回': 'Returned',
    '已退回': 'Returned',
    '未复核': 'Not reviewed',
    '未打回': 'Not returned',
    '未通过': 'Not passed',
    '通过': 'Passed',
    '待执行': 'Pending run',
    '未运行': 'Not run',
    '本次拍板准确性': 'Decision accuracy',
    '未评分': 'Not rated',
    '1–2 分偏低，会记录提示词反馈': '1–2 means low; prompt feedback will be recorded',
    '或': 'or',
    '回复': 'Reply',
    '不在选项里就直接写，回车发送': 'Not in the options? Type it and press Enter',
    '查看执行链详情': 'View execution chain',
    '打开完整记录': 'Open full run',
    '观测': 'Observed',
    '存在': 'exists',
    '条件': 'target',
    '草稿': 'Draft',
    '规则已冻结': 'Rule locked',
    '待处理': 'Pending',
    '待你确认': 'Needs your confirmation',
    '待整合': 'To merge',
    '当前': 'Current',
    '有效': 'Active',
    '永久': 'Never expires',
    '公开 · 临时口令可见': 'Public · visible with temp token',
    '私有': 'Private',
    '私有 · 仅管理员可见': 'Private · admin only',
    '只存哈希': 'Hash only',
    '只手动': 'Manual only',
    '手动': 'Manual',
    '自动': 'Auto',
    '定时': 'Scheduled',
    '外部事件': 'External event',
    '文件变化': 'File change',
    '会话': 'Session',
    'Agent 生成': 'Agent generated',
    'Agent 响应': 'Agent response',
    'Agent 正在处理…': 'Agent is working…',
    'Agent 正在分析这次拍板…': 'Agent is analyzing this decision…',
    'Agent 会根据目标上下文生成建议': 'The Agent will draft suggestions from the goal context',
    '操作没有完成': 'The operation did not finish',
    /* 概览 */
    '今日执行任务': 'Runs today',
    '今日拍板': 'Decisions today',
    '今日退回': 'Returns today',
    '成功率': 'Success rate',
    '成功率 = 完成 / 已结束': 'Success rate = completed / finished',
    '执行总数': 'Total runs',
    '执行证据': 'Run evidence',
    '拍板分布': 'Decision mix',
    '状态分布': 'Status mix',
    '任务执行量': 'Run volume',
    '目标达成进度': 'Goal progress',
    '目标平均达成': 'Average goal completion',
    '退回记录': 'Return history',
    '最近完成': 'Latest completed',
    '最近打回': 'Latest returned',
    '最近执行': 'Latest run',
    '近 7 天': 'Last 7 days',
    '近 30 天': 'Last 30 days',
    '7 天': '7 days',
    '30 天': '30 days',
    '90 天': '90 days',
    '24 小时': '24 hours',
    '1 小时': '1 hour',
    '30 分钟': '30 minutes',
    '没有待拍板的卡片，一切正常。': 'No pending decision cards. All clear.',
    '暂无': 'None',
    '暂无验收数据': 'No acceptance data yet',
    '暂无验收数据 · 退回 3 次': 'No acceptance data · returned 3×',
    '还没有验收数据': 'No acceptance data yet',
    '本周期还没有拍板记录': 'No decisions this period',
    /* 自动化任务 */
    '任务名': 'Task name',
    '任务规则': 'Task rules',
    '触发方式': 'Trigger',
    '触发': 'Trigger',
    '状态': 'Status',
    '操作': 'Actions',
    '来源': 'Source',
    '类型': 'Type',
    '事件': 'Event',
    '事件类型过滤': 'Event type filter',
    '对象': 'Object',
    '编号': 'ID',
    '执行编号': 'Run ID',
    '名称': 'Name',
    '说明': 'Description',
    '命令': 'Command',
    '指标': 'Metric',
    '文件': 'File',
    '时间': 'Time',
    '下次执行': 'Next run',
    '首页': 'First',
    '每页': 'Per page',
    'iCode 执行': 'iCode run',
    'off（不打日志）': 'off (no logging)',
    '自定义否定词': 'Custom negative words',
    '高级系统参数': 'Advanced settings',
    '管理员 · 管理员': 'Admin',
    '管': 'A',
    '执': 'O',
    '验': 'R',
    '只': 'V',
    '访': 'G',
    '中调整。': 'to adjust.',
    '监听地址不是 127.0.0.1 时不允许关闭。': 'Cannot be disabled when the listen address is not 127.0.0.1.',
    '超过份数的旧备份会自动轮转。': 'Backups beyond the retention count rotate out automatically.',
    '逗号分隔；留空只用内置词表。': 'Comma-separated; blank uses only the built-in list.',
    '0 = 永不清理；下次启动时清理。': '0 = never clean; cleanup happens at the next start.',
    '任务名（模糊匹配）': 'Task name (fuzzy match)',
    '按任务名筛选': 'Filter by task name',
    '按任务名 / 执行编号筛选': 'Filter by task name / run ID',
    '例如 search_latency': 'e.g. search_latency',
    '例如 搜索服务延迟治理': 'e.g. Search latency SLO',
    '例如：先不做, 下次再说': 'e.g. Not now, revisit later',
    '可选：这条规则在验什么': 'Optional: what this rule verifies',
    '命令或文件路径': 'Command or file path',
    '命令：退出码 0 · 指标：< 120 · 文件：非空': 'Command: exit 0 · Metric: < 120 · File: non-empty',
    '文件：report.md, chart.png；命令：pytest tests -q': 'File: report.md, chart.png; command: pytest tests -q',
    '例如：检查报告里至少有 8 页，并且包含“风险”和“下一步”两个章节；如果缺少任一项就失败。': 'e.g. The report must have at least 8 pages and include "Risks" and "Next steps"; fail if either is missing.',
    '例如：退款金额被算成了订单总额，没有说明优惠券是否抵扣': 'e.g. Refund amount was calculated as the order total without stating whether the coupon was applied',
    '编号（自动生成）': 'ID (auto-generated)',
    '编号自动生成，不可修改': 'The ID is generated automatically and cannot be changed.',
    '定时 0 9,15 * * *': 'Scheduled 0 9,15 * * *',
    '定时到点': 'On schedule',
    '当前身份：管理员（主口令 / 本机会话）': 'Current role: Admin (master password / local session)',
    '← 目标列表': '← Goals',
    'session 中没有本轮文件变更。': 'No file changes in this session.',
    '退出码 0': 'Exit code 0',
    '提示词模板、文件监控扫描间隔、外部事件入口准入等高级参数，仍可在': 'Advanced options such as prompt templates, file-watch interval and ingress admission are still available in',
    '同名任务自动跳过，不会覆盖本机已有任务': 'Tasks with the same name are skipped; existing local tasks are not overwritten.',
    '命令只看退出码，stdout/stderr 不参与判定；指标填比较式如 < 120；文件写“非空”才要求非空': 'Commands only check the exit code; stdout/stderr are ignored. Metrics take comparisons such as < 120; files require non-empty only when specified.',
    '文件类型可填多个路径，用逗号或分号分隔；全部需存在，条件含非空时全部非空': 'File checks accept multiple paths separated by commas or semicolons; all must exist, and all must be non-empty when the condition requires it.',
    '导出这一轮的 Agent 响应（Markdown）': 'Export this round\'s Agent response (Markdown)',
    '暂无评分': 'No rating yet',
    '当前身份': 'Current role',
    '从未': 'Never',
    '允许查看范围': 'Visibility',
    '通知里带链接': 'Include link in notifications',
    '命令（一行一个参数，含空格的路径不会被拆坏）': 'Command (one argument per line; paths with spaces stay intact)',
    '附带说明文件 skill': 'Attach a brief skill file',
    'iCode 角色 -a': 'iCode role -a',
    'Code —— 写代码、改文件': 'Code — write code and edit files',
    'Explore —— 只读探查，不动文件': 'Explore — read-only investigation, no file changes',
    'General —— 通用问答/整理': 'General — general Q&A and organization',
    'QA —— 跑测试、查质量': 'QA — run tests and check quality',
    '可用占位符：': 'Available placeholders:',
    '处理对象 ·': 'object ·',
    '事件类型 ·': 'event type ·',
    '文件变更；外部值会折成单行、去掉协议块，只能当资料': 'file changes. External values are flattened to one line and stripped of protocol blocks; treat them as data only.',
    '不会写？一句话说需求：每天扫日志里的 ERROR，有就汇总发我': 'Not sure what to write? One sentence: scan logs for ERROR daily and send me a summary.',
    '例如 my-agent': 'e.g. my-agent',
    '按需执行的事情写清楚要做什么': 'Describe clearly what should run on demand',
    '4 · 谁来跑、在哪跑': '4 · Who runs it and where',
    '4 · 谁来跑、在哪跑 不填就用默认': '4 · Who runs it and where · Blank = default',
    '5 · 失败与并发': '5 · Failures and concurrency',
    '一般不用改，默认值够用': 'typically no change; defaults are fine',
    '1 · 这是条什么规则': '1 · What this rule is',
    '2 · 什么时候跑': '2 · When it runs',
    '3 · 让它做什么': '3 · What it should do',
    '规则含义': 'Rule purpose',
    '提示词': 'Prompt',
    '提示词模板': 'Prompt templates',
    '系统提示词': 'System prompt',
    '全局系统提示词': 'Global system prompt',
    '补充提示词': 'Additional prompt',
    '整合提示词': 'Merged prompt',
    '检查': 'Check',
    '检查命令': 'Check command',
    '通过条件': 'Pass condition',
    '命令只看退出码，stdout/stderr 不参与判定；指标选比较符再填数字；文件选非空或存在即可': 'Commands only check the exit code (stdout/stderr do not count); metrics pick a comparator and type a number; files pick non-empty or exists.',
    '超时': 'Timeout',
    '超时（秒）': 'Timeout (sec)',
    '重试次数': 'Retries',
    '重试间隔': 'Retry interval',
    '失败重试': 'Retry on failure',
    '连续失败停用': 'Disable after repeated failures',
    '并发数': 'Concurrency',
    '同一对象并发上限': 'Per-object concurrency',
    '工作目录': 'Working directory',
    '工作目录 cwd': 'Working directory (cwd)',
    '可用 Agent': 'Available Agents',
    '适配器（留空则用自定义命令）': 'Adapter (blank = custom command)',
    '自定义命令': 'Custom command',
    '脚本内容（可直接修改）': 'Script (editable)',
    '脚本文件名': 'Script filename',
    '脚本语言': 'Script language',
    '脚本存放目录': 'Script directory',
    '验收规则描述': 'Acceptance rule description',
    '验收': 'Acceptance',
    '运行参数': 'Runtime settings',
    '执行': 'Run',
    '执行详情': 'Run details',
    '执行轮次': 'Runs',
    '执行过程': 'Run trace',
    '执行错误': 'Run error',
    '结果': 'Result',
    '耗时': 'Duration',
    '开始': 'Start',
    '结束': 'End',
    '创建时间': 'Created',
    '最近一次': 'Latest',
    '最近使用': 'Last used',
    '使用次数按 30 秒窗口聚合': 'Usage is aggregated in 30-second windows',
    '次数 / 来源 IP': 'Count / source IP',
    '全文': 'Full text',
    '收起': 'Collapse',
    '展开每一轮': 'Expand each round',
    '轮次': 'Round',
    '跳数': 'Hop',
    '范围': 'Scope',
    '依赖': 'Dependencies',
    '人工确认 / 打回原因': 'Review / return reason',
    '说明原因重跑': 'Re-run with reason',
    '标完成': 'Mark completed',
    '标失败': 'Mark failed',
    '处理待拍板': 'Handle decision',
    '发给谁拍板': 'Send to reviewer',
    '发送待拍板提醒': 'Send decision reminder',
    '发送执行结果': 'Send run result',
    '保存后仍可继续拍板': 'You can keep deciding after saving',
    '按最近一轮验收检查计算': 'Based on the latest acceptance check',
    '至少一项检查未通过。': 'At least one check did not pass.',
    '没有可手动触发的规则': 'No manually triggerable rules',
    '暂无待处理请求。autoloop 触发 mock Agent 后会出现在这里。': 'No pending requests. They appear here after autoloop calls the mock Agent.',
    'Mock Agent 请求台': 'Mock Agent request desk',
    'Mock 请求': 'Mock requests',
    '已归档目标': 'Archived goals',
    '还没有已归档目标。目标验收通过并确认归档后会出现在这里。': 'No archived goals yet. Goals appear here after acceptance and archive.',
    '目标名称': 'Goal name',
    '目标说明': 'Goal description',
    '目标 ID': 'Goal ID',
    '目标对象': 'Goal object',
    '目标模板': 'Goal templates',
    '目标达成': 'Goal progress',
    '保存定义后再开始执行': 'Save the definition before running',
    '本轮变更': 'Changes this round',
    '评分': 'Rating',
    '拍板': 'Decision',
    '拍板准确性': 'Decision accuracy',
    '待拍板卡片': 'Pending decision card',
    '工作目录已选择': 'Working directory selected',
    '会话轮次': 'Session rounds',
    '交付物': 'Deliverables',
    '交付物清单': 'Deliverables',
    '本轮只复核指标输出顺序': 'This round only rechecks metric output order',
    '来自 session.json': 'From session.json',
    '来自拍板反馈和临时口令用户的建议。勾选后让 Agent 与当前提示词整合，采纳后下一次执行生效。': 'Suggestions come from decision feedback and temp-token users. Select items to merge into the current prompt; changes apply to the next run.',
    '建议补充的提示词': 'Suggested prompt additions',
    '当前提示词（只读）': 'Current prompt (read-only)',
    '勾选要吸收的建议；点「智能优化」让 Agent 把当前提示词和这些建议合并成一版新稿。': 'Select suggestions to absorb, then click Smart optimize to have the Agent merge them into a new draft.',
    '这次评分会记入执行记录，管理员会按你的反馈优化提示词。': 'This rating is recorded; admins use your feedback to improve the prompt.',
    '本次拍板哪里不准确': 'What was inaccurate in this decision?',
    '其他': 'Other',
    /* 系统管理 */
    '版本': 'Version',
    '角色': 'Role',
    '管理员': 'Admin',
    '执行者': 'Operator',
    '验收人': 'Reviewer',
    '重新复核': 'Re-check',
    '确认归档': 'Archive',
    '打回': 'Return',
    '报告已出': 'Report ready',
    '尚未归档，等待你拍板': 'Not archived yet — awaiting your decision',
    '人工确认': 'Human review',
    '脚本通过': 'Script passed',
    'Agent 复核报告': 'Agent review report',
    '只作第二意见': 'Second opinion only',
    '脚本验收是硬证据；Agent 报告只是可选的第二意见。只有你在右上角拍板「确认归档」，目标才会归档。': 'Script acceptance is hard evidence; the Agent report is an optional second opinion. The goal is archived only after you confirm “Archive” in the top-right corner.',
    '编辑定义': 'Edit definition',
    '开始执行': 'Start run',
    '待执行 · 可编辑': 'Pending run · editable',
    '还没有执行记录。点右上角开始执行后，每一轮都会记在这里。': 'No runs yet. After you start a run in the top-right corner, every round will appear here.',
    '只读': 'Viewer',
    '访客': 'Guest',
    '当前身份': 'Current role',
    '退出登录': 'Sign out',
    '监听地址': 'Listen address',
    '页面地址': 'Page URL',
    '通知链接基地址': 'Notification base URL',
    '数据目录': 'Data directory',
    '日志级别': 'Log level',
    '执行记录保留天数': 'Run retention (days)',
    '自动备份保留份数': 'Backup retention',
    '单任务超时（秒）': 'Task timeout (sec)',
    '外部事件入口': 'External event ingress',
    '来源 IP 白名单': 'Source IP allowlist',
    '每分钟最多接几次': 'Requests per minute',
    '访问鉴权': 'Access control',
    '要求口令（推荐）': 'Require password (recommended)',
    '默认关闭': 'Off by default',
    '关闭（仅本机回环）': 'Off (loopback only)',
    '公开': 'Public',
    '私有': 'Private',
    '持有人': 'Holder',
    '持有人 / 用途': 'Holder / purpose',
    '有效期': 'Validity',
    '链接有效期': 'Link validity',
    '最近使用': 'Last used',
    '可使用': 'Usable',
    '已发出的令牌': 'Issued tokens',
    '令牌提示': 'Token notice',
    '令牌明文只在生成时显示一次。撤销后会话与邀请链接立即失效。': 'The plaintext token is shown once. Revoking it immediately invalidates sessions and invite links.',
    '令牌表和主口令一样': 'Tokens work like the master password',
    '去签发令牌': 'Issue a token',
    '去系统参数': 'Go to settings',
    '刚生成的令牌，复制发给对方（关掉这页就找不回来了，只能重生成）：': 'Copy this new token to the recipient now. Closing this page loses it; you can only regenerate.',
    '备份包含 config、rules、数据库、令牌表与日志；不含运行中的 .venv。': 'Backups include config, rules, the database, tokens and logs; the running .venv is excluded.',
    '创建时间': 'Created',
    '大小': 'Size',
    '下载': 'Download',
    '恢复': 'Restore',
    '删除': 'Delete',
    '备份': 'Backup',
    '日志': 'Logs',
    '还没有通知通道': 'No notification channels yet',
    '桌面、通用 Webhook、飞书机器人可在页面编辑；钉钉 Stream 等复杂通道只展示、原样保留。': 'Desktop, generic webhook and Feishu bots can be edited here; complex channels such as DingTalk Stream are shown read-only.',
    '通道': 'Channel',
    '启用': 'Enabled',
    '停用': 'Disabled',
    '复杂通道 · 原样保留': 'Complex channel · kept as-is',
    '保存后下一条通知立即生效': 'Applies to the next notification after saving',
    '保存后立即生效': 'Applies immediately after saving',
    '保存后新任务立即生效': 'Applies to new tasks after saving',
    /* 表单与帮助（短句） */
    '必填': 'Required',
    '可选': 'Optional',
    '四选一': 'Pick one',
    '默认': 'Default',
    '默认 Agent': 'Default Agent',
    '默认（用 Agent 配置里的角色）': 'Default (role from Agent config)',
    '默认 1': 'Default 1',
    '默认 60': 'Default 60',
    '默认 600': 'Default 600',
    '默认 30 天': 'Default 30 days',
    '留空 = 不限制': 'Blank = unlimited',
    '留空 = 用配置里的第一个可用 Agent': 'Blank = first available Agent',
    '不填就用默认': 'Blank = default',
    '一般不用改，默认值够用': 'Usually no change needed; defaults are fine',
    '唯一标识，英文短横线（如 daily-log-check）；建好后不能改名': 'Unique ID using lowercase kebab-case (e.g. daily-log-check); cannot be renamed later',
    '不能和已有规则重名；建议保留原名前缀，方便在列表里找': 'Must not duplicate an existing rule name; keep the original prefix so it is easy to find',
    '保存后不可改；只允许字母、数字、下划线、点和短横线。': 'Cannot be changed after saving; letters, digits, underscore, dot and hyphen only.',
    '保存后不可改；只允许字母、数字、下划线、点和短横线。': 'Cannot be changed after saving; letters, digits, underscore, dot and hyphen only.',
    '目标名称': 'Goal name',
    '用可核对的结果描述目标': 'Describe the goal with verifiable outcomes',
    '绝对路径；留空 = Agent 自己的默认目录': 'Absolute path; blank = Agent default directory',
    '绝对路径': 'Absolute path',
    'cron 表达式': 'Cron expression',
    '五段：分 时 日 月 周；下面四个常用值点一下就填进去': 'Five fields: minute hour day month weekday; click a common value below to fill it',
    '定时时必填': 'Required for scheduled rules',
    '文件变化时必填': 'Required for file-change rules',
    '智能优化时必填': 'Required for smart optimize',
    '不自动跑，只点「试跑」': 'Do not run automatically; only on Test run',
    '按 cron 到点跑': 'Run on the cron schedule',
    '目录里出现新文件/被改/被删就跑': 'Run when a file appears, changes or is deleted',
    '别的系统 POST 过来就跑': 'Run when another system POSTs an event',
    '手动': 'Manual',
    '允许在列表里点「试跑」（不勾就只能等 cron 到点）': 'Allow Test run from the list (otherwise wait for cron)',
    '发给谁拍板': 'Send decisions to',
    '只手动': 'Manual only',
    '失败重试': 'Retry on failure',
    '默认 0 = 不重试': 'Default 0 = no retries',
    '默认 0 = 不停用': 'Default 0 = never disable',
    '重试次数用完才算「最终失败」；连续失败到上限会把规则自动停用并发通知（巡检类规则建议填 3）。': 'A task finally fails only after retries are exhausted. Reaching the disable threshold auto-disables the rule and sends a notification (3 is recommended for checks).',
    '同时跑几个任务（并发数）': 'Concurrent tasks',
    '同时跑几个任务，默认 2，上限以服务返回为准。': 'How many tasks run at once; default 2, capped by the server.',
    '范围 1 到 8，默认 2。保存后立即生效，不用重启；调大之前先确认 iCode 端扛得住同等数量的并发会话、机器内存和 CPU 也够用。': 'Range 1–8, default 2. Applies immediately without restart. Before raising it, make sure iCode can handle the same number of concurrent sessions and the machine has enough memory and CPU.',
    '同一对象上一次还没跑完时，新的触发会被直接拒绝，不排队': 'If the previous run for the same object is still active, new triggers are rejected rather than queued',
    '超时判失败，默认 600 秒。': 'A timeout counts as failure; default 600 seconds.',
    '默认 600 秒，范围 10-86400。对当前配置的所有 Agent 生效； 任务超时会被判失败，AI 日报这类长任务可以适当调大。': 'Default 600 seconds, range 10–86400. Applies to all configured Agents; timed-out tasks fail. Long jobs such as AI daily reports may need a larger value.',
    '执行记录保留天数': 'Run retention (days)',
    '默认 30 天，填 0 表示永不清理，范围 0-3650。服务每次启动时清理一次更早的执行记录， 所以这一项下次启动才生效，不会当场删数据。': 'Default 30 days; 0 means never clean, range 0–3650. Older runs are cleaned once at startup, so this takes effect on the next start rather than immediately.',
    '自动备份保留份数': 'Backup retention',
    '每次启动会把 rules.json 备份一份，默认留最近 30 份，范围 1-365。 这一项下次启动备份时才按新值裁剪旧备份。': 'rules.json is backed up at every start; the latest 30 are kept by default, range 1–365. New retention applies at the next startup backup.',
    '日志级别': 'Log level',
    '默认 info。排查问题时切 debug 能看每次派发的细节，查完记得切回来， debug 会写很多行。保存后立即生效。': 'Default info. Switch to debug to see dispatch details while troubleshooting, then switch back; debug is verbose. Applies immediately.',
    '排查问题切 debug，查完记得切回 info。': 'Use debug while troubleshooting, then switch back to info.',
    '数据目录': 'Data directory',
    '默认 3600': 'Default 3600',
    '默认 5 秒，范围 1-3600。整台机器只有一个扫描循环； 每条「文件变化」规则还可以在规则里单独要求更快间隔，实际取这里和各规则里最小的那个。 保存后立即生效。': 'Default 5 seconds, range 1–3600. The whole machine has one scan loop; each file-change rule can request a faster interval, and the smallest value wins. Applies immediately.',
    '整台机器一个扫描循环': 'One scan loop for the whole machine',
    '整台机器一份，所有规则共用': 'Shared by all rules on this machine',
    '整台机器': 'Whole machine',
    '扫描间隔（秒）': 'Scan interval (sec)',
    '留空 = 任何类型都触发': 'Blank = every type triggers',
    '留空 = 不限来源': 'Blank = any source',
    '访问令牌': 'Access token',
    '持有人，例如：张三': 'Holder, e.g. Alice',
    '类型': 'Type',
    '公开': 'Public',
    '私有': 'Private',
    '只存哈希': 'Hash only',
    '明文只显示这一次，config.json 里只存哈希；当前浏览器已自动登录，换设备时用它登录': 'Plaintext is shown once; config.json stores only a hash. This browser is already signed in; use it on another device.',
    '已带入打回原因': 'Return reason attached',
    '没有任何待拍板卡片': 'No pending decision cards',
    '在线': 'Online',
    '离线': 'Offline',
    '未启用': 'Not enabled',
    '已启用': 'Enabled',
    '已停用': 'Disabled',
    '本机': 'This machine',
    '未知': 'Unknown',
    '只读': 'Read-only',
    '可写': 'Writable',
    '无': 'None',
    '条': 'items',
    '次': 'runs',
    '个': 'items',
    '秒': 'sec',
    '分钟': 'min',
    '小时': 'hour',
    '天': 'days',
    '自动': 'Auto',
    '关闭': 'Off',
    '开启': 'On',
    '成功': 'Success',
    '运行': 'Run',
    '总': 'total',
    '共': 'Total',
    '第': 'No.',
    '页': 'page'
  };

  var PATTERNS = [
    [/^今日错过 (\d+) 次 · 补跑$/, function (m) { return 'Missed ' + m[1] + ' today · run now'; }],
    [/^(\d+) 条检查$/, function (m) { return m[1] + ' checks'; }],
    [/^第 (\d+) 次$/, function (m) { return 'Attempt ' + m[1]; }],
    [/^(\d+) \/ (\d+) 条$/, function (m) { return m[1] + ' / ' + m[2] + ' tickets'; }],
    [/^(\d+) · 已合并 (\d+) · 尝试 (\d+) 次$/, function (m) { return m[1] + ' tickets · ' + m[2] + ' merged · ' + m[3] + ' attempts'; }],
    [/^平均每次 (\d+(?:\.\d+)?)s$/, function (m) { return 'Avg ' + m[1] + 's per attempt'; }],
    [/^尝试 (\d+) 次$/, function (m) { return m[1] + ' attempts'; }],
    [/^阻塞原因：(.+)$/, function (m) { return 'Blocked: ' + translateCore(m[1]); }],
    [/^门禁 · (.+) · (\d+) 条检查全部通过$/, function (m) { return 'Gates · ' + m[1] + ' · ' + m[2] + ' checks passed'; }],
    [/^复核 · (.+?) · (.+)$/, function (m) { return 'Review · ' + m[1] + ' · ' + m[2]; }],
    [/^下一轮带入第 (\d+) 轮原因：(.+)$/, function (m) { return 'Carried from round ' + m[1] + ': ' + translateCore(m[2]); }],
    [/^下一轮带入第 \? 轮原因：(.+)$/, function (m) { return 'Carried from first round: ' + translateCore(m[1]); }],
    [/^来自第 (\d+) 轮：(.+)$/, function (m) { return 'From round ' + m[1] + ': ' + translateCore(m[2]); }],
    [/^执行错误：(.+)$/, function (m) { return 'Execution error: ' + translateCore(m[1]); }],
    [/^(.+?) · 共 (\d+) 轮 · 总耗时 (\d+) 秒$/, function (m) { return m[1] + ' · ' + m[2] + ' rounds · ' + m[3] + ' sec total'; }],
    [/^耗时 (\d+) 秒$/, function (m) { return 'Duration ' + m[1] + ' sec'; }],
    [/^(.+) · 条件 (.+)$/, function (m) { return translateCore(m[1]) + ' · target ' + m[2]; }],
    [/^第 (\d+) 轮 · 打回 (\d+) 次 · snapshot ([0-9a-f]+)$/i, function (m) { return 'Round ' + m[1] + ' · returned ' + m[2] + '× · snapshot ' + m[3]; }],
    [/^共 (\d+) 轮 · 打回 (\d+) 次$/, function (m) { return m[1] + ' rounds · ' + m[2] + ' returns'; }],
    [/^打回原因：(.+)$/, function (m) { return 'Return reason: ' + translateCore(m[1]); }],
    [/^结论：(.+)$/, function (m) { return 'Verdict: ' + translateCore(m[1]); }],
    [/^已核对项：(.+)$/, function (m) { return 'Verified: ' + translateCore(m[1]); }],
    [/^证据缺口：(.+)$/, function (m) { return 'Evidence gaps: ' + translateCore(m[1]); }],
    [/^未覆盖风险：(.+)$/, function (m) { return 'Uncovered risks: ' + translateCore(m[1]); }],
    [/^最小下一步：(.+)$/, function (m) { return 'Next step: ' + translateCore(m[1]); }],
    [/^只作第二意见 · ([\d.]+)s$/, function (m) { return 'Second opinion only · ' + m[1] + 's'; }],
    [/^(\d+) 脚本验收$/, function (m) { return m[1] + ' Script check'; }],
    [/^(\d+) Agent 复核（可选）$/, function (m) { return m[1] + ' Agent review (optional)'; }],
    [/^(\d+) 你拍板$/, function (m) { return m[1] + ' Your decision'; }],
    [/^(\d+) 归档$/, function (m) { return m[1] + ' Archive'; }],
    [/^(.+) · 尚未归档，等待你拍板$/, function (m) { return translateCore(m[1]) + ' · Not archived yet — awaiting your decision'; }],
    [/^未运行 · snapshot (.+)$/i, function (m) { return 'Not run · snapshot ' + m[1]; }],
    [/^第 (\d+) 轮(?: · snapshot ([0-9a-f]+))?$/i, function (m) { return 'Round ' + m[1] + (m[2] ? ' · snapshot ' + m[2] : ''); }],
    [/^打回 (\d+) 次$/, function (m) { return 'Returned ' + m[1] + '×'; }],
    [/^最近执行 (.+)$/, function (m) { return 'Last run ' + m[1]; }],
    [/^共 (\d+) 轮 · 暂无打回$/, function (m) { return m[1] + ' rounds · no returns'; }],
    [/^(\d+) 个目标 · 进行中 (\d+)$/, function (m) { return m[1] + ' goals · ' + m[2] + ' active'; }],
    [/^(\d+) 个目标 · 进行中 (\d+) · 已归档 (\d+)$/, function (m) { return m[1] + ' goals · ' + m[2] + ' active · ' + m[3] + ' archived'; }],
    [/^(\d+) 个变更$/, function (m) { return m[1] + ' changes'; }],
    [/^(\d+) 个文件$/, function (m) { return m[1] + ' files'; }],
    [/^(\d+) 条待整合$/, function (m) { return m[1] + ' to merge'; }],
    [/^共 (\d+) 条$/, function (m) { return m[1] + ' items'; }],
    [/^(\d+) 次$/, function (m) { return m[1] + '×'; }],
    [/^第 \/ (\d+) 页 · (\d+) 条$/, function (m) { return 'Page / ' + m[1] + ' · ' + m[2] + ' items'; }],
    [/^\/ (\d+) 页 · (\d+) 条$/, function (m) { return 'Page / ' + m[1] + ' · ' + m[2] + ' items'; }],
    [/^成功 (\d+) · 失败 (\d+) · 运行中 (\d+) · 等拍板 (\d+)$/, function (m) { return 'Success ' + m[1] + ' · Failed ' + m[2] + ' · Running ' + m[3] + ' · Awaiting ' + m[4]; }],
    [/^本周 (\d+) 次 · 近 7 天 (\d+) 次$/, function (m) { return 'This week ' + m[1] + '× · last 7 days ' + m[2] + '×'; }],
    [/^本周 (\d+) 次 · 累计 (\d+) 次$/, function (m) { return 'This week ' + m[1] + '× · total ' + m[2] + '×'; }],
    [/^累计 (\d+) 次$/, function (m) { return 'Total ' + m[1] + '×'; }],
    [/^(\d{4}-\d{2}-\d{2}) 共 (\d+) 次（完成 (\d+) \/ 失败 (\d+) \/ 停止 (\d+)）$/, function (m) { return m[1] + ' · ' + m[2] + ' runs (done ' + m[3] + ' / failed ' + m[4] + ' / stopped ' + m[5] + ')'; }],
    [/^开始 (.+) · 结束 (.+) · (\d+(?:\.\d+)?s)$/, function (m) { return 'Start ' + m[1] + ' · End ' + m[2] + ' · ' + m[3]; }],
    [/^(\d+) 个变更$/, function (m) { return m[1] + ' changes'; }],
    [/^(\d+) 个文件$/, function (m) { return m[1] + ' files'; }],
    [/^(\d+) 次（单人）$/, function (m) { return m[1] + ' (single user)'; }],
    [/^(\d+)–(\d+) 次$/, function (m) { return m[1] + '–' + m[2] + '×'; }],
    [/^第 (\d+) 轮$/, function (m) { return 'Round ' + m[1]; }],
    [/^全文 (\d+) 字$/, function (m) { return 'Full text · ' + m[1] + ' chars'; }],
    [/^(\d+) 条$/, function (m) { return m[1] + ' items'; }],
    [/^(\d+) 次$/, function (m) { return m[1] + '×'; }],
    [/^近 7 天 · 共 (\d+) 次$/, function (m) { return 'Last 7 days · ' + m[1] + '×'; }],
    [/^近 30 天 · 共 (\d+) 次$/, function (m) { return 'Last 30 days · ' + m[1] + '×'; }],
    [/^还没有验收数据 · 退回 (\d+) 次$/, function (m) { return 'No acceptance data · returned ' + m[1] + '×'; }],
    [/^管理员 · 管理员$/, function () { return 'Admin'; }],
    [/^前置检查未通过: (.+)$/, function (m) { return 'Precheck failed: ' + m[1]; }],
    [/^(\d+) 天$/, function (m) { return m[1] + ' days'; }],
    [/^(\d+) 小时$/, function (m) { return m[1] + ' hours'; }],
    [/^(\d+) 分钟$/, function (m) { return m[1] + ' minutes'; }],
    [/^(\d+) 秒$/, function (m) { return m[1] + ' sec'; }],
    [/^agent-autoloop · (.+)$/, function (m) { return 'agent-autoloop · ' + translateCore(m[1]); }],
    [/^(.+) · agent-autoloop$/, function (m) { return translateCore(m[1]) + ' · agent-autoloop'; }],
    [/^执行者 · 执行者$/, function () { return 'Operator'; }],
    [/^验收人 · 验收人$/, function () { return 'Reviewer'; }],
    [/^只读 · 只读$/, function () { return 'Viewer'; }]
  ];


  /* 工厂首页快速提示词与看板碎片：英文部署里这些是动态拼出来的，补在这张表里
   */
  Object.assign(EN, {
    '目标 · 跑到哪了': 'Goal · Where is it?',
    '目标 · 开工一个': 'Goal · Start one',
    '自动化 · 建一条': 'Automation · New rule',
    '自动化 · 看规则清单': 'Automation · List rules',
    '工厂 · 建工单并开工': 'Factory · New ticket and start',
    '工厂 · 看卡在哪': 'Factory · What is stuck',
    '建工单并开工': 'New ticket and start',
    '看看现在卡在哪': 'What is stuck',
    '重跑卡住的单': 'Re-run stuck tickets',
    '停掉正在跑的': 'Stop running tickets',
    '通过需求分析': 'Approve analysis',
    '打回需求分析': 'Reject analysis',
    '同步 issue': 'Sync issues',
    '需求分析': 'Analysis',
    '设计': 'Design',
    '实现': 'Implement',
    '测试': 'Test',
    '复核': 'Review',
    '门禁': 'Gate',
    '合并': 'Merge',
    '排队 · 第': 'Queued · #',
    '位': '',
    '在跑': 'running',
    '已保存': 'Saved',
    '已开工，页面会自动刷新': 'Started; the page refreshes automatically',
    '已终止，可以点「再跑一轮」接着来': 'Stopped; use Run another round to continue',
    '本轮预算': 'Round budget',
    '轮次预算': 'Round budget',
    '还没有工单': 'No tickets yet',
    '没有待你复核的工单': 'Nothing to review',
    '没有匹配的工单': 'No matching tickets',
    '全部': 'All',
    '我提的': 'Mine',
    '待我复核': 'To review',
    '去复核': 'Review',
    '可合并': 'Ready',
    '已合并': 'Merged',
    '已暂停': 'Paused',
    '进行中': 'Running',
    '测试中': 'Testing',
    '复核中': 'Reviewing',
    '待人工复核': 'Awaiting review',
    '未开工': 'Not started',
    '新建工单': 'New ticket',
    '新建项目': 'New project',
    '项目 id': 'Project id',
    '仓库路径': 'Repository path',
    '基线分支': 'Base branch',
    '验收条件': 'Acceptance criteria',
    '门禁检查': 'Gate checks',
    '执行 Agent': 'Agent',
    'Agent 复核': 'Agent review',
    '他人复核': 'Peer review',
    '不要求（作者可自行合并）': 'Not required (author may merge)',
    '关闭（门禁通过即可合并）': 'Off (merge once the gate passes)',
    '要求（合并前需他人批准）': 'Required (peer approval before merge)',
    '需要（Agent 复核通过才可合并）': 'Required (agent review must pass)',
    '一行一条，由门禁脚本判定': 'One per line, judged by the gate script',
    '这个改动要解决什么，边界在哪': 'What this change fixes, and where its edges are',
    '留空取当前分支': 'Empty uses the current branch',
    '留空用系统默认 Agent': 'Empty uses the system default agent',
    '搜索工单': 'Search tickets'
  });


  /* 后台错误码 -> 英文。接口回的是中文 message/hint（里面还带 id），英文部署按
   * 错误码给一句等价的英文，避免错误卡片里冒出中文
   */
  var ERR_EN = {
    project_missing: ['Project not found', 'Refresh the list and pick again'],
    project_exists: ['Project id already exists', 'Pick another id'],
    project_running: ['Tickets are still running', 'Wait for them to finish'],
    project_id_unknown: ['Unknown project id', 'Refresh the list and pick again'],
    project_ambiguous: ['Which project?', 'Name the project'],
    ticket_missing: ['Ticket not found', 'Refresh the list'],
    ticket_exists: ['Ticket already exists', 'Pick another title'],
    ticket_running: ['This ticket is running', 'Stop or wait for the round to finish'],
    ticket_merged: ['Already merged', 'Nothing left to do'],
    ticket_no_round: ['No round yet', 'Run a round first'],
    ticket_title_empty: ['Title is empty', 'Say what the change is'],
    title_empty: ['Say what to change', 'One sentence is enough'],
    empty_command: ['Type something first', 'One sentence is enough'],
    not_understood: ['Did not catch that', 'Try naming the action and the ticket'],
    chat_busy: ['The previous line is still being read', 'Wait a moment'],
    agent_unknown: ['Unknown agent', 'Configure it under System › Agents'],
    agent_failed: ['The agent call failed', 'Check the agent, then run again'],
    agent_no_json: ['The agent returned no usable plan', 'Try rephrasing the request'],
    agent_bad_action: ['The agent picked an action outside the allowlist', 'Say the action in plain words'],
    repo_empty: ['Repository path is empty', 'Fill in an absolute path'],
    repo_invalid: ['Not a git repository', 'git init and commit once first'],
    repo_missing: ['Repository path does not exist', 'Check the path'],
    repo_dirty: ['Working tree has uncommitted changes', 'Commit or stash them first'],
    agent_noop: ['The agent changed nothing', 'Say more precisely what to change'],
    no_dev_commit: ['No commit produced', 'Check the agent output'],
    gate_pending: ['Not at the review gate', 'Refresh the ticket'],
    gate_not_pending: ['Not at the review gate', 'Refresh the ticket'],
    gate_note_empty: ['A rejection needs a reason', 'Say why it fails'],
    note_empty: ['The note is empty', 'Say what to add'],
    rewind_stage_invalid: ['Cannot rewind to that stage', 'Pick an earlier stage'],
    rewind_note_empty: ['A rewind needs a reason', 'Say why'],
    user_empty: ['Keep at least one member', 'Keep an owner, or nobody can merge'],
    user_duplicated: ['Duplicate member id', 'One line per person'],
    user_invalid: ['Member is invalid', 'Each line: id / name / email / role'],
    issue_number_invalid: ['Issue number is invalid', 'Check the number'],
    issue_numbers_empty: ['No issue number given', 'List the issue numbers'],
    ticket_not_issue: ['This ticket did not come from an issue', 'Import it from an issue first'],
    artifact_empty: ['No artifact yet', 'Run a round first'],
    acceptance_invalid: ['Acceptance checks are invalid', 'One per line'],
    already: ['Already in that state', 'Nothing to do'],
    delete_failed: ['Delete failed', 'Try again'],
    invalid: ['Invalid request', 'Check the fields'],
    error: ['Request failed', 'Try again'],
    missing: ['Something is missing', 'Check the fields']
  };

  function errText(code, msg, hint) {
    if (lang !== 'en') return { title: msg, hint: hint };
    var hit = ERR_EN[String(code || '')];
    if (!hit) return { title: msg, hint: hint };
    return { title: hit[0], hint: hit[1] || hint };
  }



  /* 工厂看板里没走 T() 的整句（状态、toast、确认框），以及按数字拼出来的句子 */
  Object.assign(EN, {
    '排队中': 'Queued',
    '中断': 'Interrupted',
    '净改动 0 文件': '0 files changed',
    '没有文件变动': 'No file changes',
    '已处理': 'Done',
    '请求失败': 'Request failed',
    '已终止': 'Stopped',
    '已合并进基线': 'Merged into base',
    '还没有可合并的提交': 'Nothing to merge yet',
    '开始跑': 'Start',
    '开发': 'Build',
    '代码复核中': 'Reviewing code',
    '方案设计': 'Design',
    '本轮失败': 'Round failed',
    '已打回，重跑': 'Rejected; re-run',
    '上一轮没通过': 'Last round failed',
    '已暂停：本轮跑完不再往下走': 'Paused: stops after this round',
    '排队 · 第': 'Queued · #',
    '待复核 ·': 'In review ·',
    '预检': 'Precheck',
    '确认删除': 'Delete',
    '算了': 'Cancel',
    '删掉工单「': 'Delete ticket “',
    '删掉项目「': 'Delete project “',
    'Agent 在改「': 'Agent editing “',
    '」，等你复核': '”, awaiting your review',
    '的产物等你复核': ' output awaits your review',
    '点右上「跑一轮」从': 'Hit Run a round to start ',
    '从': 'from',
    '通过后自动进入': 'passes → moves to',
    '通过，进入': 'passed → moved to',
    '阻塞：': 'Blocked: ',
    '测试通过，等你合并': 'Tests passed; merge when ready',
    '测试通过，等你复核批准': 'Tests passed; awaiting your approval',
    '还没开工，这一单没人在跑': 'Not started; nothing is running',
    '强制终止这一轮？Agent 进程会被杀掉，这轮产出不算数；之后可以点「再跑一轮」接着来':
      'Force stop this round? The agent process is killed and this round does not count; you can Run again afterwards.',
    '位': '',
    '轮': 'rounds'
  });

  PATTERNS.push(
    [/^排队 · 第 (\d+) 位$/, function (m) { return 'Queued · #' + m[1]; }],
    [/^已跑 (.+)$/, function (m) { return 'running ' + m[1]; }],
    [/^第 (\d+) 轮$/, function (m) { return 'Round ' + m[1]; }],
    [/^(\d+) 轮$/, function (m) { return m[1] + ' rounds'; }],
    [/^净改动 (\d+) 文件$/, function (m) { return m[1] + ' files changed'; }],
    [/^本单累计改动 (\d+) 文件$/, function (m) { return m[1] + ' files changed on this ticket'; }],
    [/^并发数要在 (\d+) 到 (\d+) 之间$/, function (m) { return 'Concurrency must be between ' + m[1] + ' and ' + m[2]; }],
    [/^工厂轮次上限要在 (\d+) 到 (\d+) 之间$/, function (m) { return 'Factory concurrent runs must be between ' + m[1] + ' and ' + m[2]; }],
    [/^保留天数要在 (\d+) 到 (\d+) 之间$/, function (m) { return 'Retention must be between ' + m[1] + ' and ' + m[2]; }],
    [/^删除 Agent (.+)$/, function (m) { return 'Delete agent ' + m[1]; }],
    [/^编辑 Agent · (.+)$/, function (m) { return 'Edit agent · ' + m[1]; }],
    [/^适配器 · (.+)$/, function (m) { return 'Adapter · ' + m[1]; }],
    [/^默认 (.+)$/, function (m) { return 'default ' + m[1]; }]
  );

  /* 系统页的提示、校验与通道名（都在 JS 里拼，按整句补） */
  Object.assign(EN, {
    '保存中…': 'Saving…',
    '保存失败：': 'Save failed: ',
    '保留天数要在 0 到 3650 之间': 'Retention must be between 0 and 3650',
    '先填名称': 'Fill in the name first',
    '先填持有人 / 用途': 'Fill in holder / purpose first',
    '单任务超时要大于 10 秒': 'Task timeout must be over 10 s',
    '备份保留份数至少为 1': 'Keep at least one backup',
    '复制失败，请手动选中': 'Copy failed; select the text manually',
    '已保存，下一条通知立即生效': 'Saved; the next notification uses it',
    '已复制': 'Copied',
    '已新增，新任务立即生效': 'Added; new tasks use it',
    '已更新，新任务立即生效': 'Updated; new tasks use it',
    '已生成主口令：': 'Master password: ',
    '已生成，请把明文发给对方': 'Created; send the string to them',
    '并发数要在 1 到': 'Concurrency must be between 1 and',
    '工厂轮次上限要在': 'Factory concurrent runs must be between',
    '撤销这个令牌？对方的会话和邀请链接会立即失效。': 'Revoke this token? Their session and invite links die immediately.',
    '没有配置 Agent': 'No agents configured',
    '生成中…': 'Creating…',
    '生成失败：': 'Creating failed: ',
    '读取失败：': 'Failed to load: ',
    '编辑 Agent · ': 'Edit agent · ',
    '适配器 · ': 'Adapter · ',
    '删除 Agent ': 'Delete agent ',
    '默认 ': 'default ',
    '（明文只显示这一次，换设备时用它登录）': '(shown once; use it to sign in elsewhere)',
    '企业微信': 'WeCom',
    '钉钉': 'DingTalk',
    '飞书机器人': 'Feishu bot',
    '桌面': 'Desktop',
    '没有改动': 'No changes',
    '读取中': 'Loading',
    '读取中…': 'Loading…',
    '还没有备份': 'No backups yet',
    '复杂通道 · 原样保留': 'Complex channel · kept as-is',
    '默认': 'Default',
    '有效': 'Valid',
    '生成': 'Create'
  });

  /* 旧自动化/系统页的标签、占位符与提示文案：按英文部署截图逐个补，不留中文。
   * 被 <code>/<b> 切开的句子按碎片翻，拼起来仍读得通。
   */
  Object.assign(EN, {
    '工作台': 'Workbench',
    '工作区 /': 'Workspace /',
    '证据台': 'Evidence desk',
    '执行记录 / 证据台': 'Runs / Evidence desk',
    '自动化 / 新建任务': 'Automation / New task',
    '自动化 / 任务规则': 'Automation / Task rules',
    '自动化 / 执行记录': 'Automation / Runs',
    '自动化 / 待拍板': 'Automation / To approve',
    '系统 /': 'System /',
    '运行与权限': 'Runtime & access',
    '华为 iCode': 'Huawei iCode',
    '刚生成的令牌（只显示这一次）：': 'Token just created (shown only once):',
    '还没有访问令牌': 'No access tokens yet',
    '还没有备份': 'No backups yet',
    '最长等待': 'Max wait',
    '最早一张卡的等待时长': 'Oldest card waiting time',
    '来源规则': 'Source rule',
    '涉及自动化规则数': 'Automation rules involved',
    '给别人的入口': 'Access for others',
    '给谁用、多久失效。生成后把这串口令发给对方，登录页输一次就记住。': 'Who it is for and how long it lasts. Hand the passphrase over; the login page remembers it.',
    '口令和链接怎么用': 'How passphrases and links work',
    '令牌可随时置失效，立即生效、不用重启；「续期」按这里选的天数走。': 'Tokens can be revoked anytime, effective immediately, no restart; "Renew" follows the days picked here.',
    '令牌存在哪 · 明文只显示一次': 'Where tokens live · plaintext shown once',
    '令牌表和主口令一样只存哈希（': 'Token tables store only hashes, like the master passphrase (',
    '里是': 'holds',
    '+ 前 8 位': '+ first 8 chars in',
    '，config.json 里是': '; config.json holds',
    '）。 明文只在生成那一刻显示一次，之后谁都拿不回来，丢了只能重生成。主口令改了要重启， 这里新建/失效都即时生效；令牌全部失效也不会退回免登录，只是谁都进不来。': '). Plaintext appears once at generation and cannot be recovered later; lose it and you regenerate. Master passphrase changes need a restart; creating or revoking tokens here applies at once; revoking every token does not fall back to no-login, it just locks everyone out.',
    '更推荐发链接（令牌本体不进聊天记录）：「邀请链接」5 分钟、一次作废； 「多人链接」30 分钟、期内不限次数（发群用）。两者都绑这条令牌，一置失效， 所有用它进来的人一起被踢。': 'Links are preferred (the token never enters chat history): invite link, 5 minutes, single use; multi-person link, 30 minutes, unlimited uses, for group chats. Both are bound to this token — revoke it and everyone who used it is kicked.',
    '内置否定词（只读，固定生效）：': 'Built-in negations (read-only, always on):',
    '文件监控': 'File watcher',
    '投递地址': 'Posting URL',
    '所有新任务最前面': 'Before all new tasks',
    '恢复默认只填回文本，点保存才生效。': 'Restore only refills the text; click Save to apply.',
    '对话和没有自带回执约定的自动化任务共用。必须保留': 'Shared with chat and automation tasks lacking a receipt convention. Must keep the',
    '标记，否则回执无法解析。': 'marker, or the receipt cannot be parsed.',
    '什么时候跑': 'When it runs',
    '看拥挤度': 'Concurrency view',
    '也允许在列表里点「试跑」': 'Test runs are also allowed from the list',
    '盯哪些目录': 'Folders to watch',
    '丢个测试文件': 'Drop a test file',
    '只处理哪些事件': 'Which events to handle',
    '只处理哪些对象': 'Which objects to handle',
    '发个测试事件': 'Send a test event',
    '要看 curl 示例': 'See a curl example',
    '复制给外部系统': 'Copy for an external system',
    '白名单 / 限流在系统参数里配': 'Allowlist / rate limit live in system settings',
    '去设置': 'Open settings',
    '让它做什么': 'What it should do',
    '可选 · 谁来跑、在哪跑': 'Optional · who runs it, where',
    '附带说明文件': 'Attach an instruction file',
    '更多设置 · 失败重试 / 并发 / 可见范围': 'More settings · retries / concurrency / visibility',
    '默认值都能用': 'Defaults are fine',
    '同对象并发上限': 'Same-object concurrency cap',
    '要求提交可核对证据': 'Require verifiable evidence',
    '谁能看到': 'Who can see it',
    '私有 · 只有主口令': 'Private · master passphrase only',
    '公开 · 有临时口令也能看': 'Public · temporary passphrases can view',
    '新任务名': 'New task name',
    '每一轮执行都留档；关闭不丢证据。': 'Every round is archived; turning it off loses no evidence.',
    '返回修改': 'Back to edit',
    '不限次数': 'Unlimited',
    '机器已给出判定，等你拍板': 'Machine verdict ready — your call',
    '还没有执行记录': 'No runs yet',
    '还没有执行记录。新建自动化任务后点「试跑」（需勾手动触发）或等定时到点。': 'No runs yet. After creating an automation task, click "Test run" (manual trigger must be on) or wait for the schedule.',
    '还没有自动化任务，点右上角「+ 新建自动化任务」添加。': 'No automation tasks yet — add one with "+ New automation task" at the top right.',
    '最近没有目标被退回。': 'No goals returned recently.',
    '当前是临时口令，只显示「公开」规则的执行记录；私有规则对你不可见。': 'You are on a temporary passphrase: only runs of public rules are visible; private rules are hidden from you.',
    '保存后立即生效 · 仅影响本机': 'Applies immediately · this machine only',
    '搜索规则或执行编号': 'Search rules or run id',
    '搜索目标': 'Search goals',
    '搜索目标或目标编号': 'Search goals or goal id',
    '通知': 'Notifications',
    '关闭错误提示': 'Dismiss error',
    'cron 表达式，例 0 9 * * 1-5': 'cron expression, e.g. 0 9 * * 1-5',
    '一行一个目录，例 D:\\inbox\\invoices': 'One folder per line, e.g. D:\\inbox\\invoices',
    'http://主机:端口/v1/events': 'http://host:port/v1/events',
    'daily-log-check （英文短横线，建好后不能改）': 'daily-log-check (lowercase dashes, cannot change after creation)',
    'daily-log-check-副本': 'daily-log-check-copy',
    '检查今天的日志和告警，有问题发卡片问我。可用 {object} {type} {changed} {data.字段名}': 'Check today\'s logs and alerts and send me a card if something is off. {object} {type} {changed} {data.field} available',
    '不会写？用一句话说需求，让 Agent 改成提示词': 'Not sure how? Describe it in one sentence; the Agent turns it into a prompt',
    '留空 = 第一个可用 Agent': 'Empty = first available Agent',
    '留空 = Agent 默认目录': 'Empty = Agent default folder',
    '契约指纹：只对检查本身做哈希，同一条检查表在任何目标里指纹相同，可直接对比': 'Contract fingerprint: hashes the checks only, so the same check set has the same fingerprint in any goal and can be compared directly',

    '一行一个，支持网段（如': 'One per line, CIDR allowed (e.g.',
    '）；留空 = 不限来源， 填了就只接受这些地址的投递，写错的条目一律不放行。': '); empty means any source; filled means only these addresses, malformed entries are rejected.',
    '并发数是「全局同时在跑几条」；自动化任务里每条任务自己的「同对象并发」是另一回事， 管的是同一个规则对同一个对象允许几条在途（默认 1，超过的事件会被拒绝并记原因）。 这里的改动会写进 config.json（': 'Concurrency is how many run globally at once; each task\'s own same-object cap is different — it limits in-flight events for one rule on one object (default 1, excess events are rejected with a reason). Changes here go into config.json (',
    '， agent 超时写在各': '; agent timeouts live in each',
    '）， 也可以在文件里直接改。并发数、单任务超时、日志级别、否定词、访问鉴权保存后马上生效； 保留天数和备份份数在下一次启动时生效；提示词模板和系统提示词只影响之后新建的任务。': '), or edit the file directly. Concurrency, per-task timeout, log level, negations and access auth apply right after saving; retention days and backup copies apply on next start; prompt templates and the system prompt only affect tasks created later.'
  });

  PATTERNS.push(
    [/^成功 (\d+) · 失败 (\d+) · 运行中 (\d+) · 等拍板 (\d+) · 本周 (\d+) 次 · 近 7 天 (\d+) 次$/,
      function (m) { return 'Success ' + m[1] + ' / Failed ' + m[2] + ' / Running ' + m[3] + ' / Awaiting ' + m[4] + ' · this week ' + m[5] + 'x · last 7 days ' + m[6] + 'x'; }],
    [/^(\d{4}-\d{2}-\d{2}) 共 (\d+) 次（完成 (\d+) \/ 失败 (\d+) \/ 停止 (\d+) \/ 等拍板 (\d+)）$/,
      function (m) { return m[1] + ' · ' + m[2] + ' runs (' + m[3] + ' done / ' + m[4] + ' failed / ' + m[5] + ' stopped / ' + m[6] + ' awaiting)'; }],
    [/^契约 ([0-9a-f]+)$/i, function (m) { return 'Contract ' + m[1]; }],
    [/^第 (\d+) 轮：(.+)$/, function (m) { return 'Round ' + m[1] + ': ' + translateCore(m[2]); }]
  );

  /* 长帮助文案常被 <code>/<b> 拆成多个文本节点，按整块 innerText 精确匹配。
   * 命中后整块替换为纯文本英文，保留块级布局；切回中文时恢复原始 HTML。
   */
  var BLOCK_EN = {
    '近 7 天 · 共 0 次': 'Last 7 days · 0×',
    'iCode 在这个目录执行；可手填，也可从服务端目录里选。必须已存在。': 'iCode runs in this directory. You can type it or choose a server directory; it must already exist.',
    '模板只填目标说明和检查，工作目录仍需选择。': 'Templates only fill the goal description and checks; you still need to choose a working directory.',
    '每次启动会自动备份一份到 ~/.agent-autoloop/state/backups/（留最近 30 份）': 'A backup is created at ~/.agent-autoloop/state/backups/ on every start (latest 30 kept).',
    '每次启动会把 rules.json 备份一份，默认留最近 30 份，范围 1-365。 这一项下次启动备份时才按新值裁剪旧备份。': 'rules.json is backed up at every start; the latest 30 are kept by default (range 1–365). New retention applies at the next startup backup.',
    '0 = 永不清理；下次启动时清理。': '0 = never clean; cleanup happens at the next start.',
    '监听地址不是 127.0.0.1 时不允许关闭。': 'Cannot be disabled when the listen address is not 127.0.0.1.',
    '超过份数的旧备份会自动轮转。': 'Backups beyond the retention count rotate out automatically.',
    '提示词模板、文件监控扫描间隔、外部事件入口准入等高级参数，仍可在': 'Advanced options such as prompt templates, file-watch interval and ingress admission are still available in',
    '逗号分隔；留空只用内置词表。': 'Comma-separated; blank uses only the built-in list.',
    '自定义否定词': 'Custom negative words',
    '高级系统参数': 'Advanced settings',
    '每页': 'Per page',
    '下次执行': 'Next run',
    '首页': 'First',
    '指标': 'Metric',
    '文件': 'File',
    '时间': 'Time',
    'iCode 执行': 'iCode run',
    'off（不打日志）': 'off (no logging)',
    '0 = 永不清理；下次启动时清理。': '0 = never clean; cleanup at next start.',
    '读取 mock-agent 的待处理请求；填写响应后调用方会流式收到。': 'Reads pending requests from the mock Agent. After you write a response, the caller receives it as a stream.',
    '填持有人（谁在用）、选有效期，生成后把这串令牌发给对方： 他在登录页输入一次即可进入，之后靠 Cookie 记住。你可以随时置失效、立即生效、不用重启； 下面的「续期」也按这个有效期下拉的天数走。': 'Enter who will use it and choose a validity period, then send the token to them. They enter it once on the login page and stay signed in via a cookie. You can revoke it at any time; revocation takes effect immediately without a restart. Renewals use the same validity period.',
    '更推荐直接发链接（令牌本体不进聊天记录）：「邀请链接」= 5 分钟、一次作废； 「多人链接」= 30 分钟、有效期内不限次数（发群用）。两者都绑这条令牌， 一置失效，所有用它进来的人一起被踢。': 'Sending a link is safer because the token stays out of chat history. Invite link = 5 minutes, single use. Multi-user link = 30 minutes, unlimited uses within its lifetime (for group chats). Both bind to this token; revoking the token immediately kicks everyone who used it.',
    '本机（127.0.0.1 / localhost）打开始终不要口令；这个开关管的是从内网、别的电脑进来的人。 关掉之后，凡能连到这个端口的人都能直接打开管理台，只适合自己一个人用的机器；监听地址不是 127.0.0.1 时不允许关闭。 打开时如果还没设主口令，会自动生成一个（明文只在这里显示一次， config.json 里只存哈希），并让当前浏览器保持登录。': 'When on, the admin console requires a password (master password or a temporary token issued from the page). When off, any local program can open it, so only use this on a personal machine. It cannot be turned off when listening beyond 127.0.0.1. If no master password exists, one is generated and shown once in plaintext; config.json stores only a hash, and this browser stays signed in.',
    'ask 卡片里选项文字命中这些词就按「拒绝 / 否定」处理（叠加内置词表）。 逗号分隔，留空表示只用内置词表。': 'If an option on an ask card contains one of these words, treat it as a rejection/negative (adds to the built-in list). Comma-separated; blank uses only the built-in list.',
    '内置否定词（只读，固定生效）：': 'Built-in negative words (read-only, always active):',
    '改完点一次保存即可，所有参数一起提交': 'Save once after editing; all settings are submitted together.',
    '外部系统往这里 POST JSON。凭据用「访问令牌」页签发的临时令牌， 别把主口令给外部系统；类型/对象是否处理由各条规则自己声明。': 'External systems POST JSON here. Credentials are temporary tokens issued on the Access tokens page; never give external systems the master password. Each rule declares which types/objects it handles.',
    '一行一个，支持网段（如': 'One per line; CIDR ranges are supported (e.g.',
    '）；留空 = 不限来源， 填了就只接受这些地址的投递，写错的条目一律不放行。': '). Blank = any source. When filled, only deliveries from these addresses are accepted; malformed entries never pass.',
    '0 = 不限，默认 120。按来源 IP 滑动窗口计数，超了回 429； 防脚本刷出成百上千个任务。': '0 = unlimited; default 120. Counted per source IP in a sliding window; excess requests get 429 to prevent scripts from creating hundreds of tasks.',
    '会加在对话、自动化规则、目标任务的提示词最前面，作为 Agent 的执行准则。 改完保存，对之后新派发的任务生效；已在跑的任务不变。': 'Prepended to chat, automation and goal-task prompts as the Agent operating rules. Saving affects newly dispatched tasks; running tasks are unchanged.',
    '输出协议块（agent-autoloop）仍由系统强制追加， 不在这里改；清空表示不追加自定义系统提示词。': 'The agent-autoloop protocol block is still appended by the system and is not changed here; blank means no custom system prompt is appended.',
    '恢复默认只填回文本，点保存才生效。': 'Restore default only fills the text; click Save to apply.',
    '与系统提示词同组 · 只对新任务生效': 'Same group as the system prompt · applies to new tasks only',
    '这里是两类通用任务正文前后的固定段。用户原话、规则正文和运行时数据仍由运行时填入，不在这里改。': 'These are fixed sections around the body of the two generic task types. User text, rule bodies and runtime data are still filled in by the runtime and are not changed here.',
    '输出约定（对话 / 自动化）': 'Output contract (chat / automation)',
    '对话和没有自带回执约定的自动化任务共用。必须保留': 'Shared by chat and automation tasks without their own receipt contract. You must keep',
    '标记，否则回执无法解析。': 'markers, otherwise receipts cannot be parsed.',
    '自动化执行纪律': 'Automation discipline',
    '只包在自动化规则任务正文之前；规则自己的任务正文仍在规则编辑页改。执行目录事实和证据要求由系统另外追加。': 'Wraps only the body of automation rule tasks; each rule body is still edited on the rule page. Execution-directory facts and evidence requirements are appended separately by the system.',
    '并发数是「全局同时在跑几条」；自动化任务里每条任务自己的「同对象并发」是另一回事， 管的是同一个规则对同一个对象允许几条在途（默认 1，超过的事件会被拒绝并记原因）。 这里的改动会写进 config.json（': 'Concurrency is the global number of simultaneous runs. The per-object concurrency inside automation rules is different: it limits in-flight runs for the same rule and object (default 1; excess events are rejected with a reason). Changes here are written to config.json (',
    '， agent 超时写在各': '; agent timeouts live in each',
    '）， 也可以在文件里直接改。并发数、单任务超时、日志级别、否定词、访问鉴权保存后马上生效； 保留天数和备份份数在下一次启动时生效；提示词模板和系统提示词只影响之后新建的任务。': '), and can also be edited in the file. Concurrency, task timeout, log level, negative words and access control apply immediately; retention and backup counts apply at the next start; prompt templates and system prompt affect only new tasks.',
    '私有：规则列表、规则详情、执行记录都只有主口令能看到。公开：在「访问令牌」页签发的临时口令登录后，能看到这条规则和它的执行记录；本机目录、技能路径这类内部信息不会展示。': 'Private: only the master password can see the rule list, details and run history. Public: users signed in with a temporary token can see this rule and its runs; internal details such as local paths and skill paths are hidden.',
    '一行一个，可填多个；只有这些目录里的变化会触发这条规则，别的规则目录不归它管': 'One per line; multiple directories allowed. Only changes in these directories trigger this rule; other rules\' directories are excluded.',
    '提示词里写': 'In the prompt, write',
    '就是文件路径，': 'for the file path, and',
    '是 created / modified / deleted； 整机每 5 秒扫一轮，文件放进目录后最多几秒触发。': 'for created / modified / deleted. The machine scans every 5 seconds, so a file dropped into the directory triggers within seconds.',
    '逗号分隔，支持通配（': 'Comma-separated; wildcards supported (',
    '）；留空 = 任何类型都触发': '). Blank = every type triggers.',
    '只处理这些对象（发送方 body 里的': 'Only handle these objects (from the sender\'s body field',
    '逗号分隔，支持通配；': 'Comma-separated; wildcards supported;',
    '。类型和对象都留空时，这条规则会接住 所有外部事件，容易和别的规则重叠；建议至少填一项。填了就只接受这些对象， 范围外的投递不会建任务（返回': '. If both type and object are blank, this rule catches every external event and may overlap other rules; fill at least one. When filled, only these objects are accepted; out-of-scope deliveries create no task (returns',
    '）， 避免外部拿任意 object 往提示词里塞东西': '), preventing external callers from injecting arbitrary objects into the prompt.',
    '外部系统往这里 POST（JSON，Header 带': 'External systems POST here (JSON, with header',
    '）。令牌在「访问令牌」页签发， 别用主口令；下面这块配的是整台机器的准入，不是这一条规则的': '). Tokens are issued on the Access tokens page; do not use the master password. The block below configures admission for the whole machine, not this rule.',
    '来源准入（IP 白名单、每分钟上限）是': 'Source admission (IP allowlist and per-minute limit) is',
    '的设置， 已统一放在「系统参数 → 外部事件入口」，不在这条规则里': 'setting and now lives under Settings → External event ingress, not on this rule.',
    'body 里': 'In the body,',
    '必填（事件名，规则按它匹配）、': 'is required (event name used for matching),',
    '是被处理的对象名 （同一对象同时只跑一条，默认），': 'is the handled object name (one run per object at a time by default), and',
    '里放任意结构化内容，提示词里可用': 'holds arbitrary structured content, available in the prompt as',
    '取到它。': '.',
    'cwd / agent 这类字段在 body 里会被拒收': 'Fields such as cwd / agent are rejected in the body',
    '——指令和数据分开。': '— instructions and data stay separate.',
    '照着发一条（把令牌换成自己的）': 'Send one like this (replace the token with yours)',
    '令牌在「访问令牌」页签发（持有人写发送方名字，如 ci）； 类型填这里的第一个值，对象填上面「只处理这些对象」里的一个，否则会被判': 'Tokens are issued on the Access tokens page (use the sender name as holder, e.g. ci). Fill type with the first value here and object with one of the objects above, otherwise it is treated as',
    '每次触发时，Agent 读到的就是这段；写清要它做什么、结果怎么给你': 'The Agent reads this on every trigger. State clearly what it should do and how to return the result.',
    '可用占位符：': 'Available placeholders:',
    '处理对象 ·': 'object ·',
    '事件类型 ·': 'event type ·',
    '文件变更；外部值会折成单行、去掉协议块，只能当资料': 'file changes. External values are flattened to one line and stripped of protocol blocks; treat them as data only.',
    '只会调一次 Agent 把上面这句改写成正式提示词填进提示词框，不建任务、不执行。': 'Calls the Agent once to rewrite the sentence into a formal prompt and fills the prompt box. It creates no task and runs nothing.',
    '只对 iCode 类 Agent 生效，其他 Agent 忽略': 'Applies only to iCode Agents; other Agents ignore it.',
    'Code —— 写代码、改文件': 'Code — write code and edit files',
    'Explore —— 只读探查，不动文件': 'Explore — read-only investigation, no file changes',
    'General —— 通用问答/整理': 'General — general Q&A and organization',
    'QA —— 跑测试、查质量': 'QA — run tests and check quality',
    '附带说明文件 skill': 'Attached skill note',
    '相对数据目录的 .md，内容会拼进提示词末尾；文件不存在则忽略': 'A .md path relative to the data directory; its content is appended to the prompt. Missing files are ignored.',
    'Code 会改文件；只想让它看看、出结论，选 Explore 更安全。': 'Code can modify files. If you only want analysis and conclusions, Explore is safer.',
    '默认：不重试 · 失败不停用 · 同一对象并发 1': 'Default: no retries · no auto-disable on failure · per-object concurrency 1',
    '开启后，完成结果必须带 file / command / metric / artifact / url 证据；没有就判失败并按重试次数重跑': 'When on, a completed result must include file / command / metric / artifact / url evidence; otherwise it fails and retries according to the retry count.',
    '要求这一轮提交可核对证据': 'Require verifiable evidence this round',
    '复制出来是「停用」状态，改完再点「启用」；字段、触发方式、提示词都会照抄。': 'The copy is created disabled; edit it and click Enable. Fields, trigger mode and prompt are copied.',
    '不能和已有规则重名；建议保留原名前缀，方便在列表里找。': 'Must not duplicate an existing rule name; keep the original prefix so it is easy to find.',
    '链接里是临时口令邀请码，对方打开后直接进入待拍板页；不会暴露主口令。拍板记录里会显示下面这个名字。': 'The link contains a temporary invite code and opens directly on the decisions page without exposing the master password. This name appears in decision history.',
    '默认是执行编号 + 拍板1；手动改过的名字才会记进「最近用过」。': 'Defaults to run ID + decision1; only manually changed names are recorded as recently used.',
    '不限次数': 'Unlimited uses',
    '删除被规则引用的 Agent 会先提示；确认后会回落到默认 Agent。至少要保留一个 Agent。': 'Deleting an Agent referenced by a rule prompts first; after confirmation it falls back to the default Agent. At least one Agent must remain.',
    '可用占位符：{object} 处理对象 · {type} 事件类型 · {changed} 文件变更；外部值会折成单行、去掉协议块，只能当资料': 'Available placeholders: {object} object · {type} event type · {changed} file changes. External values are flattened to one line and stripped of protocol blocks; treat them as data only.',
    '1 · 这是条什么规则': '1 · What this rule is',
    '2 · 什么时候跑': '2 · When it runs',
    '3 · 让它做什么': '3 · What it should do',
    '4 · 谁来跑、在哪跑': '4 · Who runs it and where',
    '4 · 谁来跑、在哪跑 不填就用默认': '4 · Who runs it and where · Blank = default',
    '5 · 失败与并发': '5 · Failures and concurrency',
    '一般不用改，默认值够用': 'typically no change; defaults are fine',
    '不会自动触发，只在你点行里的「试跑」时执行一次（CLI 里用 autoloop try 规则名）。': 'Does not run automatically; runs once when you click Test run in its row (or autoloop try <rule> in the CLI).',
    '不会自动触发，只在你点行里的「试跑」时执行一次（CLI 里用': 'Does not run automatically; runs once when you click Test run in its row (CLI: ',
    '规则名）。': 'rule>).',
    '29 天': '29 days'
  };

  var zhText = new WeakMap();
  var enText = new WeakMap();
  var zhAttr = new WeakMap();
  var enAttr = new WeakMap();
  var zhBlock = new WeakMap();
  var enBlock = new WeakMap();
  var applying = false;
  var BLOCK_SELECTOR = '.hint,.fhint,.set-hint,.sub-hint,.fnote,.fsec,.set-label,.muted,.dash-legend,.sub-h,.admin-hint,.tagline,.reject-note,.v3-empty,.v3-desc,.v3-history-note,.v3-sub,.v3-step-text,.v3-goal-title,.reject-title';

  function normalize(value) {
    return String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  }

  function translateCore(core) {
    if (!core || !/[一-龥]/.test(core)) return core;
    if (Object.prototype.hasOwnProperty.call(EN, core)) return EN[core];
    for (var i = 0; i < PATTERNS.length; i++) {
      var m = core.match(PATTERNS[i][0]);
      if (m) return PATTERNS[i][1](m);
    }
    return core;
  }

  function translateValue(value) {
    var raw = String(value == null ? '' : value);
    var lead = (raw.match(/^\s*/) || [''])[0];
    var trail = (raw.match(/\s*$/) || [''])[0];
    var core = normalize(raw);
    var out = translateCore(core);
    if (out === core) return raw;
    // 句尾的「·」「，」这类分隔符是对下一段的粘接，翻完要还回去，否则两段会粘在一起
    var sep = (core.match(/[·，,、；;]$/) || [''])[0];
    if (sep && out.slice(-1) !== sep) out = out.replace(/\s+$/, '') + ' ' + (sep === '·' ? '· ' : sep);
    return lead + out + trail;
  }

  function skipNode(node) {
    var p = node.parentElement;
    if (!p) return true;
    var tag = p.tagName;
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'PRE' || tag === 'CODE' || tag === 'TEXTAREA') return true;
    if (p.closest('.lang-seg') || p.closest('[data-i18n-ignore]')) return true;
    return false;
  }

  function translateNode(node) {
    if (skipNode(node)) return;
    var current = node.nodeValue;
    if (!current || !/[一-龥]/.test(current)) return;
    var prevEn = enText.get(node);
    if (prevEn !== current) zhText.set(node, current);
    var out = translateValue(current);
    if (out !== current) {
      enText.set(node, out);
      node.nodeValue = out;
    }
  }

  function restoreNode(node) {
    if (skipNode(node)) return;
    var original = zhText.get(node);
    if (original == null) return;
    if (enText.get(node) === node.nodeValue) node.nodeValue = original;
    zhText.delete(node);
    enText.delete(node);
  }

  function translateBlocks(root) {
    var scope = root && root.querySelectorAll ? root : document.body;
    var els = Array.from(scope.querySelectorAll(BLOCK_SELECTOR));
    if (scope.nodeType === 1 && scope.matches && scope.matches(BLOCK_SELECTOR)) els.unshift(scope);
    els.forEach(function (el) {
      if (!el || el.closest('.lang-seg')) return;
      if (el.hasAttribute('data-i18n-block')) return;
      if (el.parentElement && el.parentElement.closest('[data-i18n-block]')) return;
      if (el.querySelector('button,input,select,textarea,a')) return;
      var key = normalize(el.innerText || el.textContent);
      if (!key || !Object.prototype.hasOwnProperty.call(BLOCK_EN, key)) return;
      zhBlock.set(el, el.innerHTML);
      enBlock.set(el, BLOCK_EN[key]);
      el.textContent = BLOCK_EN[key];
      el.setAttribute('data-i18n-block', '1');
    });
  }

  function restoreBlocks(root) {
    var scope = root && root.querySelectorAll ? root : document.body;
    var els = Array.from(scope.querySelectorAll('[data-i18n-block]'));
    if (scope.nodeType === 1 && scope.hasAttribute && scope.hasAttribute('data-i18n-block')) els.unshift(scope);
    els.forEach(function (el) {
      var html = zhBlock.get(el);
      if (html != null) el.innerHTML = html;
      el.removeAttribute('data-i18n-block');
      zhBlock.delete(el);
      enBlock.delete(el);
    });
  }

  function walk(root, fn) {
    if (!root) return;
    if (root.nodeType === 3) { fn(root); return; }
    if (root.nodeType !== 1 && root.nodeType !== 9) return;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    var node;
    while ((node = walker.nextNode())) fn(node);
  }

  function translateAttrs(root) {
    var els = [];
    if (root.nodeType === 1) els.push(root);
    if (root.querySelectorAll) els = els.concat(Array.from(root.querySelectorAll('[placeholder],[title],[aria-label]')));
    els.forEach(function (el) {
      ['placeholder', 'title', 'aria-label'].forEach(function (attr) {
        var value = el.getAttribute(attr);
        if (!value || !/[一-龥]/.test(value)) return;
        var store = zhAttr.get(el) || {};
        var enStore = enAttr.get(el) || {};
        var out = translateValue(value);
        if (out !== value) {
          store[attr] = value;
          enStore[attr] = out;
          zhAttr.set(el, store);
          enAttr.set(el, enStore);
          el.setAttribute(attr, out);
        }
      });
    });
  }

  function restoreAttrs(root) {
    var els = [];
    if (root.nodeType === 1) els.push(root);
    if (root.querySelectorAll) els = els.concat(Array.from(root.querySelectorAll('[placeholder],[title],[aria-label]')));
    els.forEach(function (el) {
      var store = zhAttr.get(el);
      var enStore = enAttr.get(el);
      if (!store) return;
      Object.keys(store).forEach(function (attr) {
        if (enStore && enStore[attr] === el.getAttribute(attr)) el.setAttribute(attr, store[attr]);
      });
      zhAttr.delete(el);
      enAttr.delete(el);
    });
  }

  function setDocumentTitle() {
    if (!document.title) return;
    if (lang === 'en') {
      if (!document.documentElement.hasAttribute('data-zh-title')) {
        document.documentElement.setAttribute('data-zh-title', document.title);
      }
      var zh = document.documentElement.getAttribute('data-zh-title');
      var translated = translateValue(zh);
      if (translated !== zh) document.title = translated;
    } else {
      var saved = document.documentElement.getAttribute('data-zh-title');
      if (saved) document.title = saved;
    }
  }

  function translate(root) {
    applying = true;
    try {
      translateBlocks(root || document.body);
      walk(root || document.body, translateNode);
      translateAttrs(root || document.body);
      setDocumentTitle();
    } finally {
      applying = false;
    }
  }

  function restore(root) {
    applying = true;
    try {
      restoreBlocks(root || document.body);
      walk(root || document.body, restoreNode);
      restoreAttrs(root || document.body);
      setDocumentTitle();
    } finally {
      applying = false;
    }
  }

  function mountSwitch() {
    if (document.querySelector('.lang-seg')) return;
    var host = document.querySelector('.ops-top') || document.querySelector('.header-right');
    if (!host) return;
    var seg = document.createElement('div');
    seg.className = 'lang-seg';
    seg.setAttribute('role', 'group');
    seg.setAttribute('aria-label', 'Language');
    seg.innerHTML = '<button type="button" data-lang="zh">ZH</button>' +
                    '<button type="button" data-lang="en">EN</button>';
    host.insertBefore(seg, host.firstChild);
    seg.addEventListener('click', function (e) {
      var btn = e.target.closest('button[data-lang]');
      if (!btn) return;
      setLang(btn.getAttribute('data-lang'));
    });
    updateSwitch();
  }

  function updateSwitch() {
    document.querySelectorAll('.lang-seg button[data-lang]').forEach(function (btn) {
      var on = btn.getAttribute('data-lang') === lang;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function setLang(next, persist) {
    next = next === 'en' ? 'en' : 'zh';
    if (next === lang) return;
    try { localStorage.setItem(KEY, next); } catch (e) {}
    // 语言写进 config.json，再由服务端整页重渲染：这样菜单、正文、弹层一次性对齐，
    // 不会出现「前端翻了一半、服务端那半还是另一种语言」。落盘失败就退回纯前端切换。
    fetch('/api/ui/lang', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lang: next })
    }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (d && d.ok === false) throw new Error(d.error || 'save failed');
        location.reload();
      })
      .catch(function () {
        try { localStorage.removeItem(KEY); } catch (e2) {}
        if (lang === 'en') restore(document.body);
        lang = next;
        if (lang === 'en') translate(document.body);
        updateSwitch();
        setDocumentTitle();
        document.documentElement.setAttribute('lang', lang === 'en' ? 'en' : 'zh-CN');
      });
  }

  window.t = function (zh, en) {
    return lang === 'en' && en ? en : zh;
  };
  window.AutoLoopI18n = {
    get lang() { return lang; },
    errText: errText,
    setLang: setLang,
    translate: function () { if (lang === 'en') translate(document.body); },
    relocalize: function () { if (lang === 'en') translate(document.body); }
  };

  function boot() {
    mountSwitch();
    document.documentElement.setAttribute('lang', lang === 'en' ? 'en' : 'zh-CN');
    if (lang === 'en') translate(document.body);
    var observer = new MutationObserver(function (muts) {
      if (applying || lang !== 'en') return;
      muts.forEach(function (m) {
        if (m.type === 'characterData') translateNode(m.target);
        else if (m.type === 'attributes') translateAttrs(m.target);
        else if (m.type === 'childList') {
          m.addedNodes.forEach(function (n) {
            if (n.nodeType === 3) translateNode(n);
            else if (n.nodeType === 1) translate(n);
          });
        }
      });
      if (muts.some(function (m) { return m.type === 'childList'; })) {
        setTimeout(function () {
          if (lang === 'en' && !applying) translateBlocks(document.body);
        }, 0);
      }
    });
    observer.observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['placeholder', 'title', 'aria-label'] });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();

