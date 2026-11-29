# Mock Agent（iCode run 仿真）

本地没有可用 iCode 时，用这套 mock 把 autoloop 的 Agent 调用接住：

- `scripts/mock_agent.py`：同步挂起 HTTP 请求、维护请求列表、接收人工响应、按块流式回写。
- `scripts/mock_icode.py`：参数对齐 `icode run`，让 autoloop 用 `"use": "icode"` 直接调用；`--json` 时输出 `session_id` 和 `result`，并按 iCode 的 `session.json` 形状写 mutation 账本和 `state.messages`，`/v3` 执行页据此渲染真实 tool call/result。
- 它不执行工具、不读写真实文件；变更必须由响应里的 `mutations` 声明，或由测试自己落盘。

## 1. 启动 mock 服务

```bash
cd autoloop-goal
python3 scripts/mock_agent.py --port 4198
```

默认只监听 `127.0.0.1`。需要换块大小/流式速度时用 `--chunk-size`、`--delay-ms`。

启动后浏览器打开 `http://127.0.0.1:4198/`：页面会每 2 秒刷新待处理请求，显示完整提示词；填写响应文本、可选填 mutations JSON 后点「发送响应」，调用方会按块收到流式内容。

## 2. 配置 autoloop

把 `examples/config.mock-agent.json` 复制到 `~/.agent-autoloop/config.json`，把 `binary` 换成当前机器上 `scripts/mock_icode.py` 的绝对路径，然后启动 autoloop。

关键只有一行：

```json
"agents": {
  "mock": {
    "use": "icode",
    "binary": "/绝对路径/autoloop-goal/scripts/mock_icode.py",
    "timeout": 3600
  }
}
```

autoloop 会把 `icode run "<prompt>" -a Code -C <cwd> --json -q` 发给这个脚本；mock 脚本再转给 mock 服务。`mock_icode.py` 继承 `MOCK_AGENT_URL`，默认 `http://127.0.0.1:4198`。

## 3. 人工响应一次请求

执行一个目标后，autoloop 会挂住等待响。先看列表：

```bash
curl -s http://127.0.0.1:4198/api/requests
```

拿到 `requests[].id` 后回话：

```bash
curl -s -X POST http://127.0.0.1:4198/api/requests/<id>/respond \
  -H 'Content-Type: application/json' \
  -d '{
    "text": "已完成：p95 从 180ms 降到 112ms，报告写到 out.txt。",
    "mutations": [
      {"path": "out.txt", "operation": "create", "source": "write_file"}
    ]
  }'
```

`mutations[].path` 可以是相对工作目录的路径；`mock_icode.py` 会把它转成绝对路径写进 `session.json` 的 `state.chrys_mutations.turns[-1]`，所以 `/v3` 页面能看到本轮变更。

### 会话路径

默认按 iCode 的规则落盘：

- Windows：`%APPDATA%\chrys\sessions\<session_short>\session.json`
- Linux/macOS：`~/.chrys/sessions/<session_short>/session.json`
- 测试/隔离：`CHRYS_SESSION_ROOT_DIR` 指定 `chrys` 根目录，例如 `/tmp/chrys` 会写到 `/tmp/chrys/sessions/<short>/session.json`

`session_short` 是 session_id 去掉连字符后的前 12 位。想固定成 `1645882432fb`：

```bash
MOCK_SESSION_ID=1645882432fb python3 scripts/mock_agent.py --port 4198
# 或单次 CLI：
python3 scripts/mock_icode.py run "..." -a Code -s 1645882432fb --json
```

在 Windows 上就会得到 `%APPDATA%\chrys\sessions\1645882432fb\session.json` 这个精确路径。

## 4. 接口

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/run` | 收提示词，挂起；响应到来后按 NDJSON 流式返回 `start` / `delta` / `done` |
| GET | `/api/requests` | 当前请求列表；可加 `?status=waiting` |
| GET | `/api/requests/<id>` | 单个请求详情 |
| POST | `/api/requests/<id>/respond` | 提交文本、可选 `chunks` 和 `mutations`；重复提交返回 409 |
| GET | `/api/health` | 存活与等待数 |

`POST /api/run` 的 NDJSON 事件：

```json
{"type":"start","request_id":"req_x","session_id":"mock-x"}
{"type":"delta","text":"已完成："}
{"type":"done","text":"完整文本","session_id":"mock-x","mutations":[...]}
```

## 5. 验证

```bash
python3 -m unittest tests.test_mock_agent -q
```

覆盖三条：同步等待、请求列表/响应/流式回写、v3 配置 `mock_icode.py` 后的完整 e2e（执行 → mock 请求 → 响应 → session 变更 → 独立 verify）。


## 在 autoloop 首页处理请求

autoloop 0.19.56 起，首页左侧有「Mock 请求」导航（管理员可见），可直接读取待处理请求、填写响应文本和 mutations 并提交。底层代理到 `MOCK_AGENT_URL`，默认 `http://127.0.0.1:4198`；独立页面仍然可用。
