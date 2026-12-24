# AutoLoop Community Edition

> Current version **0.22.105** · MIT · Free forever · Offline-ready

[Website](https://zhoubaochen.github.io/agent-autoloop-site/) · [WeChat article](https://mp.weixin.qq.com/s/lXNxsyPbNTLZv-FyfaPnDQ) · [Team edition application](https://my.feishu.cn/share/base/form/shrcnLJ3AjdHBdCBvJBvnkfHHZb)

[English](README.en.md) · [简体中文](README.md)

![Version](https://img.shields.io/badge/version-0.22.105-4F6BFF?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-11190F?style=flat-square)
![Python](https://img.shields.io/badge/python-3.8%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20Kylin-555555?style=flat-square)

Give CLI Agents work on a schedule, on file changes, or from external events. When a decision needs a human, they send a card and wait; the run continues after you answer.

Built for intranets and single-machine self-hosting. It listens on `127.0.0.1` by default and doesn't depend on cloud services.

## Two editions

| | Community edition (this repo) | Team edition (private package) |
| --- | --- | --- |
| How to get it | Clone or download from GitHub | Apply through the Feishu form; invite-only, not publicly distributed |
| License | MIT, free forever | Per-seat license |
| Collaboration | Single-user local web app | Long-lived member identities, roles, deactivation, and rotation |
| Administration | No members, seats, or team admin | RBAC, seat licensing, and member admin |

To apply for the team edition, fill in the [Feishu form](https://my.feishu.cn/share/base/form/shrcnLJ3AjdHBdCBvJBvnkfHHZb) with your team name, size, use case, and the Agent tools you want to connect.

## What it does

- **Scheduled tasks**: describe the schedule with five-field cron; the Agent is called automatically when the time comes.
- **File changes**: watch a directory and trigger when files are added or modified.
- **External events**: receive pushes from CI, alerting, ticketing, and other systems over HTTP.
- **Human decisions**: when the Agent needs confirmation, it sends a card; the run resumes after you choose an option or reply.
- **Long-running goals**: define a goal statement and acceptance scripts, run in rounds, enforce script-based acceptance, optionally add an Agent review, and finally approve or send back.
- **Todos and a calendar**: the "Calendar" tab in the middle of the chat page is one month grid that merges four sources onto each day — goal deadlines, ticket plan dates, the next run of each automation rule, and your own todos; the right column is that day's list. Add a todo with "+", or just say "remind me to send the weekly report tomorrow at 3pm" in the chat: time, repeat (daily / every Wednesday / the 5th of each month, with an optional end date) and the title are parsed by local rules, so it costs neither the Agent's time nor tokens. Drag a todo to another day to reschedule it; drag a ticket to set its plan date (drop with Alt / Ctrl to clear). Ticking one occurrence of a repeating todo only affects that day — it stays on the calendar as struck-through grey text you can click to bring back — and a delete leaves an 8-second undo bar.
- **Execution traces**: commands, responses, evidence, duration, and trigger source are all recorded, with Markdown export.
- **Notification channels**: desktop notifications, DingTalk, WeCom, Feishu, Slack, and Discord.
- **Software factory**: a project pulls external issues in as tickets and hands them to an Agent stage by stage. The issue source can be a **connector**: base URL and token come from Settings → Connectors, and the project only stores the connector id (`gitee`, or `gitee#owner/repo` for another repo), so you don't retype the token per project. Any plugin that implements `issues()` can serve as a source; ones that don't say so explicitly instead of returning something close.
- **Connectors**: bring external objects in, reference them with `@` in a chat, and see state and row counts right on the card. Gitee (repos / issues / merge requests), SQLite (tables / views, opened read-only, SELECT only), CNB (repos / issues / merge requests), WPS Docs (spreadsheet sheets via AirScript webhook), a local Excel folder (xlsx / xlsm / csv files under a directory, referenced down to one sheet, parsed with the standard library only, read-only) and on-prem Confluence (pages / spaces, username + password via `atlassian-python-api`). Every CNB, WPS and Confluence endpoint is configuration, so on-prem deployments just point at your own domain (CNB usually `https://<host>/api`, WPS usually `https://kdocs.<host>`, Confluence `https://wiki.<host>`); no hostname is hard-coded. Confluence authenticates with a username and password: set the default space and `@wiki:p:<page id>` just works, or use `@wiki:s:<space>:p:<page id>` to point at another space. The page card in a chat shows the title, author and last-modified time, and either the title or "Open page" takes you to Confluence. **Connectors are hot-pluggable**: one type is one folder, `<connector dir>/<type>/connector.py`, and the main program only keeps the core. Directories are scanned in order and later ones override same-named types: the bundled `connectors/` → `connectorDirs` in `config.json` → the `AUTOLOOP_CONNECTOR_DIRS` env var → the default `<data dir>/connector-plugins`. Your own connectors live in the user dir and survive upgrades; to change a bundled one, drop a same-named folder over it. Hit "Reload connectors" to apply — see `connectors/README.md`. You don't have to touch the filesystem either: the connectors page has "Add connector code", where you upload a zip or point at a local folder, and it is installed into the user plugin dir and loaded right away; the same block offers a copyable prompt you can hand to an Agent to write a new connector or change an existing one. Each plugin can be disabled on that page (code moves into `_disabled/`, enable it back any time) or deleted; bundled ones can only be overridden, not deleted. If `TYPE` declares `version` / `needs`, it is compared with the program version and mismatches are only flagged in yellow, never blocked. To confirm nothing is half-installed, hit "Self-check" or run `python -m autoloop.cli connector doctor`: missing plugin functions, instances pointing at a type that failed to load, missing credentials are all listed. Requests retry twice with backoff on 429/5xx. To write a new plugin, copy `connectors/_template/` (skeleton plus an offline test harness). **Connectors only identify objects; changing them is the skill's job**: drop a `SKILL.md` (the write manual) next to `connector.py` and point at it with `"skill": "<name>"` in `TYPE`. When a chat references an object from such a connector, the Agent gets one pointer line (which manual, how to fetch it with `connector skill <id>`) plus three environment variables `AUTOLOOP_CONN_<INSTANCE_ID>_BASE / _TOKEN / _USER` — the token only lives in the process environment, never in the prompt, history, or logs. The connectors list flags each instance as `skill gitee ✓` / `✗ file missing` / `no skill`, and the add/edit form has a "write skill" field with suggestions and instant validation — a typo turns red right away instead of surfacing after save. The manual can ship inside the plugin folder or live in your Skill directory.
- **Skill directory**: point System settings at a folder; each subfolder is a skill (put a `SKILL.md` inside). Type `/` in a chat to pick one, and its body is handed to the Agent with the message. A `SKILL.md` shipped inside a connector folder works the same way (`/gitee`) without copying it into the skill folder.
- **Rich replies**: answers are rendered as Markdown (headings, lists, code blocks, tables, links) and safe HTML snippets are honored; each reply has a one-click switch to the raw source. The chat prompt asks for the same shape: one line when one line is enough, Markdown only when steps, commands, or comparisons need it.
- **Paste a screenshot**: `Ctrl+V` a screenshot straight into the chat box (drag and drop also works). The image is sent with the message, stored under `chat-files/<chat>/`, and still shows up after a reload. Most command-line agents cannot read images, so the image is also run through the system OCR and the recognised text goes into the prompt next to the file path — error messages and UI copy get answered either way. When OCR recognises nothing (pure graphics, photos) the agent says it cannot see the image instead of guessing. Up to 6 images per message, the first 2 are OCR'd.
- **One sentence finishes the job**: saying "create a ticket and start it" no longer needs a second "start it". Plans may carry a `then` chain (up to 4 steps), and the server runs them in order (the next step's id is filled from the object just created). Irreversible actions (delete, merge) never enter a chain — they need their own sentence and confirmation — and a chain that hits an error stops and says which step failed.
- **The chat can do the work itself**: "fix this bug" no longer has to be turned into a ticket. Requests where the user wants *a specific thing done* go through the `task` channel: the agent reads the code, edits and verifies it in the project repo, then reports what it touched, how it verified, and what is left. No JSON parsing, no one-action-per-turn limit. Projects without a repo fall back to `<home>/workspace`.
- **Context budget**: set the Agent context window and compress threshold in System settings; every Agent call (factory rounds, rule tasks, chat) checks them and squeezes history and mid-prompt content down to the head and tail, so multi-turn work does not blow the window. Connector references are capped at 6 refs and 900 chars, and the context only ever gets **one pointer line per object**: `@connector:kind:id "title" jump-link`. Bodies, outlines and comments never enter the context, and the chat page renders each ref as a single clickable line. Whether to read an object — and how much — is up to the associated skill (or the Agent itself, via `connector get <ref>`: `--outline` for headings only, `--offset/--limit` to page through, `--comments` for comments). `connectorCtx` in `config.json` now only takes `refs`/`chars`; the old `mode`/`bodyChars` are retired.
- **Internal `@` refs get a jump line too**: `@project`, `@ticket`, `@task` and `@goal` point at objects inside AutoLoop, so their line under the message links to the matching in-app page (project / ticket / automation rules / `/v3/?goal=<id>` for a goal) instead of an external site. These four are resolved locally into a title plus a relative link — no connector involved — while external objects still link back to their source. Two-segment refs (`@ticket:issue_XXX`) used to be dropped entirely because only the three-segment form was recognised; that is fixed as well.
- **Backup and restore**: one click to a zip with a `manifest.json` and a sha256 per file, verified before restoring. It covers everything you would hate to lose: `config.json`/`rules.json`, `autoloop.db` (goals and tickets), `chat.sqlite3` (chat history), `tokens.json`, goal/ticket attachments, skills, templates, factory data, plus `connectors/` (connector instances and their secrets) and `connector-plugins/` (connector code you wrote, including disabled ones). Both databases are snapshotted through the SQLite online backup API, so transactions still in the WAL are included; on restore the stale `-wal/-shm` files are removed first and the change applies after the service restarts. `.venv`, factory work copies and large attachments are excluded. Note that connector code living outside the data dir via `connectorDirs` is not in the package — back those folders up yourself.
- **Zero-token agents**: `use: command` wires a local command or script in as an Agent; mock-agent simulates replies for demos, integration, and smoke tests. Neither consumes model tokens.

The core only needs the Python standard library. The web admin page needs optional Flask.

## Requirements

- Python 3.8+
- Windows, Linux, or Kylin
- A CLI Agent that can run non-interactively, such as iCode, Claude Code, or Codex

## Quick start

### Windows

Online install:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

For an offline install, first build the offline bundle on a machine with network access:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_offline_bundle.ps1
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Offline -Wheels .\wheels
```

After installation, open:

```text
http://127.0.0.1:4177/admin
```

First-time setup generates a master token and prints it in the install output. Save it immediately. If you lose it, reset it with:

```powershell
python -m autoloop key token
```

### Linux / Kylin

```bash
git clone https://github.com/Zhoubaochen/autoloop-goal.git
cd autoloop-goal
./scripts/install.sh
```

Offline install:

```bash
./scripts/install.sh --offline --wheels ./wheels
```

You can also run it manually in a venv (this is the venv the hub and its connectors share):

```bash
python3 -m venv /opt/aa-venv
/opt/aa-venv/bin/pip install -r requirements.txt
cd /opt/autoloop-goal
/opt/aa-venv/bin/python -m autoloop up
```

The default data directory is `~/.agent-autoloop`; on Windows it is `%USERPROFILE%\.agent-autoloop`. To change it:

```bash
export AGENT_AUTOLOOP_HOME=/data/agent-autoloop
```

### Start / stop

Linux:

```bash
./autoloop.sh start
./autoloop.sh status
./autoloop.sh logs
./autoloop.sh stop
./autoloop.sh restart
```

Windows:

```powershell
autoloop.bat start
autoloop.bat status
autoloop.bat logs
autoloop.bat stop
```

### Which Python (do not install into the wrong one)

The hub and its connector plugins run in the **same** interpreter — plugins are imported in-process, not
spawned as subprocesses. That is the venv created by the installer (`.venv` in the release package).
Ask the hub which one it is:

```bash
curl -s http://127.0.0.1:4177/v1/health
# {"ok":true,"python":"/opt/autoloop-goal/.venv/bin/python","venv":true,"version":"0.22.105"}
```

Use that path for the CLI and for installing dependencies:

```powershell
& .\.venv\Scripts\python.exe -m autoloop.cli connector doctor
& .\.venv\Scripts\python.exe -m pip install some-package
```

On Windows you can also use the wrapper, which prefers `..\.venv` and only falls back to `python` on PATH:

```powershell
bin\agent-autoloop.cmd connector doctor
```

Packages installed into the system Python or with `--user` are invisible to the hub; restart with
`autoloop.bat restart` after installing. If `venv` is `false`, the hub itself is running on system
Python — check with the user before installing anything.

## Configure an Agent

The config file is `config.json` in the data directory. Start from `examples/config.example.json`.

### UI and log language

Set `language` at the top level of `config.json`. It decides both the default admin UI language and the language of runtime logs at startup:

```json
{
  "language": "en"
}
```

Supported values are `zh` (default) and `en`. The admin UI still has a `中 / EN` switcher in the top-right; that choice is stored per browser. A browser with no saved choice uses the configured default. `AGENT_AUTOLOOP_LANG=en` overrides the config file for containers and systemd units. The language is read once at process start, so restart after changing it.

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

AutoLoop builds this command:

```bash
icode run "<prompt>" -a Code -C "<working directory>" -q
```

Available roles:

| Role | Purpose |
| --- | --- |
| `Code` | Edit code and write files |
| `Explore` | Read-only checks, log inspection, project structure review |
| `General` | General Q&A and summaries |
| `QA` | Run tests and check quality |

Use `Explore` when the Agent should only read and report, without changing files.

### Custom command

If you don't want `use: icode`, provide your own command array:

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

Supported placeholders:

- `{prompt}`: the prompt text
- `{agent}`: the role selected for the task
- `{cwd}`: the task's working directory
- If a rule has no `cwd`, the `-C {cwd}` pair is removed as a whole

The command array is passed directly, without a shell.

### Local simulation

If you don't have iCode, start mock-agent:

```bash
python3 scripts/mock_agent.py --port 4198
```

Then point `binary` at the absolute path to `scripts/mock_icode.py`. See `docs/mock-agent.md` for full instructions.

## Add a task

Add a weekday log-check task from the CLI:

```bash
agent-autoloop add daily-log-check \
  --cron "30 18 * * 1-5" \
  --prompt "Check today's logs and alerts; send me a card if anything needs a decision" \
  --agent icode \
  --agent-type Explore \
  --cwd /path/to/project
```

Inspect and remove:

```bash
agent-autoloop status
agent-autoloop rm daily-log-check
```

Common commands:

```bash
agent-autoloop up                 # start the long-running service
agent-autoloop status             # status, pending decisions, recent tasks
agent-autoloop try <rule-name>    # run a rule manually
agent-autoloop answer <card-id> <option|text>
agent-autoloop resolve <card-id>
agent-autoloop why <task-id>      # replay the fact chain
agent-autoloop check              # validate config
```

Cron uses five fields: `minute hour day month weekday`. Weekday `0` is Sunday and `6` is Saturday.

```text
0 9 * * *       every day at 09:00
30 18 * * 1-5   weekdays at 18:30
*/30 * * * *    every 30 minutes
```

All times are interpreted in Beijing time, regardless of the machine timezone.

## Web admin

After starting the hub, open:

```text
http://127.0.0.1:4177/
```

Main pages:

- **Overview**: run volume, success rate, average duration, pending decisions.
- **Automations**: create, edit, disable, duplicate, and trial-run rules.
- **Runs**: status, response, duration, trigger source, and errors.
- **Awaiting decision**: option replies, free-form answers, and decision links.
- **System settings**: authentication, concurrency, retention, and external event ingress.
- **Access tokens**: issue temporary tokens and invite links; admin-only.

If Flask isn't installed, it falls back to the standard-library API; `/v1/*` and reply pages still work.

## External events

Rule-side config:

```json
{
  "when": {
    "sources": ["http"],
    "types": ["ci.build.failed"],
    "objects": ["repo-1", "service-*"]
  }
}
```

Send an event:

```bash
curl -X POST http://127.0.0.1:4177/v1/events \
  -H "Authorization: Bearer <temporary-token>" \
  -H "Content-Type: application/json" \
  -d '{"type":"ci.build.failed","object":"repo-1","data":{"commit":"abc123"}}'
```

Responses:

| Case | Response |
| --- | --- |
| Missing or expired token | `401` |
| Invalid, oversized, or control-character fields | `400` |
| Valid but no rule accepts it | `200`, `matched:false`, `jobs:0` |
| A rule matches | `200`, `jobs:N` |

`data` is stored in run records only and never enters the prompt. The prompt only gets the `{type}`, `{object}`, and `{changed}` placeholders.

Configure machine-wide admission under **System settings → External event ingress**:

- `hub.allowIps`: source IP allowlist; CIDR supported
- `hub.ratePerMin`: per-minute limit; `0` means unlimited

For external integrations, use a temporary token generated on the **Access tokens** page, not the master token.

## Approval alerts: subscribe to the jobs you care about

When an automation job needs your call, you can get a native desktop notification on your own machine — no client install, no HTTPS. The server exposes a read-only event stream and a small local watcher consumes it:

```bash
python -m autoloop.watch_cli --url http://192.168.1.3:4200 --token <token> --rules "weekly report"
```

- **Per-job subscription**: unselected jobs never buzz you; empty (`--all`) means everything.
- Only `ask` (waiting for your call) and `answer` (someone already decided) events; ordinary result notices stay out. Add `--notify-answer` to hear decisions too.
- Reconnects with backoff, 20s heartbeat, 45s of silence counts as dead. `--dry-run` prints instead of popping.
- Standard library only: WinRT Toast on Windows, `osascript` on macOS, `notify-send` on Linux; if none work it prints to the terminal instead of pretending success.

Endpoints (token required): `GET /api/watch/rules` (jobs + live subscriber count), `GET /api/watch/events?rules=a,b` (SSE, empty = all), `POST /api/watch/test` (push a fake approval to self-check).

## Shared by several people: who visited, who said what, and does it survive a tab switch

Once a few colleagues open the same instance, three problems show up immediately: you cannot tell who did what, you cannot tell who is talking in a shared chat, and a reply disappears if you switch tabs. This release covers all three.

**Audit log** (Admin → "Audit log" tab; the old `/audit` link redirects there): only writes are recorded — creating, changing, deleting, asking. Page views are skipped, because a few hundred reads a day would bury the handful of rows you actually need. Each row carries IP, actor, action, target, status and duration. Requests blocked by the Guard are tagged `denied` — that is where someone poking at the app shows up first.

- Records which endpoint was touched by whom, **never the request body** — passwords and tokens do not end up in the audit table.
- Read-only requests are never recorded: page views, static assets, favicons, the approval heartbeat and @-mention lookups stay out of the table.
- Keeps the latest 50k rows, drops the oldest; the page is read-only, there is no "clear" button.

**Names in chat**: the visitor IP is the default display name (loopback shows as "local"). Click the pill in the chat header to set your own name and a private note. The name only affects display, **never permissions** — those still come from the role.

**Shared conversations**: the page syncs incrementally every 3 seconds (paused while the tab is hidden, immediate catch-up when it returns), so other people's messages appear in the same thread, each with the speaker's name.

**Tab switches no longer lose replies**: if you leave mid-answer, refresh or open it in another browser, you come back to it. The server keeps track of what the running turn has produced so far; the page paints that first, then polls until the reply is persisted. Only a server restart loses it, and then nothing is running anyway.

## Long-running goals

Goal mode separates definition, execution, evidence, and judgment. Goal v3 uses a goal statement plus check rules:

1. Create a goal: enter a name, a verifiable goal statement, and a working directory.
2. Write acceptance rules: enter check commands and pass conditions manually, or have an Agent generate an independent acceptance script.
3. Execute: the Agent runs only inside the goal working directory and cannot modify acceptance rules.
4. Script acceptance: hard assertions are checked one by one; failures keep their evidence and can be rerun.
5. Agent review is an optional second opinion; it never replaces script acceptance.
6. After scripts pass, you decide: approve and archive, or send back with a reason; the reason carries into the next round.

Each round's commands, script output, changes, and review report stay in that goal's run directory. Goals are private by default. When a goal is public, visitors can see only the goal and its status, not the working directory, acceptance commands, or internal data.

## Knowledge lookup

Ask "how does share-link invalidation work" or "which modules are high risk" in a chat and it does not need telling where to look first:

- It searches **your own data** first — chats, facts, todos, automation rules, long-term memory, artifacts — indexed into `knowledge.sqlite3` (SQLite FTS5) in the data directory. Business tables are untouched.
- Then it searches **external sources**: currently three stand-ins (a local Excel file for WPS sheets, a Gitee mirror for the CNB repo, mock markdown for Confluence). Swapping in the real thing means implementing the same `search()/fetch()` interface.
- Matches are prepended to the Agent's prompt as material, citations in the answer point back to the original, and source cards are collapsed into one "N sources" line until clicked.

**The index follows your data by itself**: a background thread compares file fingerprints every 5 seconds (a few milliseconds, no DB reads, no model calls, no tokens), then rebuilds once the change has been quiet for 15 seconds — about 0.7 s for a couple of hundred documents. Edited items are replaced, deleted ones disappear, no restart and no button. Health lives at `GET /factory/api/kb/health`; details in `skills/autoloop/SKILL.md` section 3.12.

## Security defaults

- Listens on `127.0.0.1` only by default.
- When listening on `0.0.0.0` or a LAN IP, an access token is required.
- The master token is stored as a PBKDF2 hash, never in plaintext.
- Write operations validate same-origin requests to prevent CSRF.
- `type`, `object`, and free-form answers are length-limited, line-wrapped, and stripped of control characters and protocol fences.
- External content is treated as data only; it cannot gain instruction authority.
- Request bodies are limited to 1 MB.

Generate or reset the master token:

```bash
python -m autoloop key token
```

When behind a public reverse proxy, set the domain in `hub.publicUrl`; to force HTTPS, set `hub.httpsOnly`.

## Layout

```text
autoloop-goal/
├── autoloop/              # core, CLI, web, channels, event sources, templates and static assets
├── bin/                   # executable entry points
├── connectors/            # bundled connector plugins (one folder per type)
├── deploy/                # offline install scripts
├── docs/                  # usage docs
├── examples/              # config and rule examples
├── scripts/               # install, upgrade, packaging, simulation
├── skills/autoloop/       # task-creation skill for conversational Agents
├── tests/                 # unit and smoke tests
├── AGENTS.md              # code maintenance guide
└── CHANGELOG.md           # version history
```

## Tests

```bash
python -m pytest tests -q
```

Most of the suites are plain `def test_*()` functions, which `unittest discover` never collects.

On Linux, you can also run the full smoke suite:

```bash
bash tests/run_all.sh
```

`tests/run_all.sh` and some `smoke_*.py` scripts require bash and a desktop notification stack; they don't apply on Windows.

## Known limitations

- Feishu uses a custom bot webhook, not Open Platform interactive cards.
- DingTalk supports Stream long connections and interactive cards, but requires a custom app and card template.
- Goal execution currently uses a single executor running tasks sequentially.
- Changes made in the goal working directory are not merged back into the original repository; review them manually after completion.
- The Node edition's MCP server is not implemented.

Version details and internal changes are in [CHANGELOG.md](CHANGELOG.md) rather than this file.

## License

MIT

