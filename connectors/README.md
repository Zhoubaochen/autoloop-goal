# 连接器（插件）

这里每个文件夹是一个连接器类型，`connector.py` 就是全部实现。主程序不认识任何具体系统，
只负责：读配置、存令牌、缓存、解析 `@连接器:种类:对象`、把插件挂上去。

## 放哪里

按顺序扫描，后面的覆盖前面的同名类型（想改内置的 Confluence，就在用户目录里放一个
`confluence/connector.py`，主程序升级不会动它）：

| 顺序 | 目录 | 说明 |
| --- | --- | --- |
| 1 | `<程序目录>/connectors` | 就是本目录，随版本发布/覆盖 |
| 2 | `config.json` 的 `connectorDirs`（字符串或数组） | 内网/共享盘常用 |
| 3 | 环境变量 `AUTOLOOP_CONNECTOR_DIRS`（按系统路径分隔符拆） | 临时试验 |
| 4 | `<数据目录>/connector-plugins` | 默认用户目录，最省事 |

改完在「系统参数 → 连接器」点「重新加载连接器」，不用重启服务。

不想碰文件系统也行：管理端连接器页有「添加连接器代码」，可以传 zip，或填一个本机目录路径，
直接装进上面的用户插件目录并立刻加载。zip 里放 `你的类型名/connector.py` 即可（套一层
`xxx-main/` 也认得；整个包只有根目录一个 `connector.py` 时用包名当类型名）。

同一个页面还有一段「让 Agent 帮我写一个连接器」的提示词，复制给能改仓库的 Agent 就行。

### 停用、删除、自检

- **停用**：把目录挪进 `<连接器目录>/_disabled/`，加载器跳过 `_` 开头的目录，代码不丢，
  点「启用」再挪回来。适合「改了一半先关掉」。
- **删除**：只对用户目录里的插件开放。内置的随程序发布、升级会覆盖，删了也没意义，
  要改就放一个同名目录覆盖它。
- **自检**：管理端「自检」按钮，或 `python -m autoloop.cli connector doctor`
  （`--json` 出机器可读结果；`connector plugins` 只看清单）。它检查插件契约
  （`probe/search/resolve/detail` 缺哪个、`baseUrl` 没带协议、没写 `tokenHint`、版本对不上）
  和每个连接器实例（类型没加载到、没配口令、没填地址、已停用）。
- **版本**：`TYPE` 里可以写 `version`（插件自己的版本）和 `needs`（要求的最低主程序版本）。
  对不上**只提示不拦**，界面黄字、doctor 里列出——插件写坏了有 error 兜着，版本不合只会行为
  不达预期，拦下来反而让人以为插件不能用。

### 从模板开始

`_template/` 是可直接复制的骨架（`_` 前缀不会被当成连接器加载）：

```
cp -r connectors/_template connectors/jira     # 改目录名 = 改类型名
# 改 connector.py，再把 test_connector.py 里的 IMPL 指过去
python -m pytest connectors/jira/test_connector.py -q
```

脚手架用假的 `ctx.http` 离线验契约：`TYPE` 齐全、`probe/search/resolve/detail` 的入参出参形状、
找不到对象时抛的是不是 `ConnectorError`。不连真网，改完先跑它。


## 一个连接器长什么样

```
<目录>/你的类型名/connector.py
```

```python
TYPE = {
    "label": "内部工单",                 # 界面上显示的名字
    "baseUrl": "https://its.corp.com/api",  # 默认地址，用户可以在表单里改
    "auth": "token",                     # token / password / none
    "tokenHint": "只读令牌即可",           # 表单里的提示
    "kinds": [{"id": "t", "label": "工单"}, {"id": "s", "label": "服务"}],
    "fields": {                          # 可选：换表单标签 / 藏掉某项
        "baseUrl": {"label": "服务地址", "placeholder": "https://its.corp.com"},
        "defaultRepo": {"label": "默认项目", "placeholder": "ITS"},
        "token": {"hidden": True},
    },
}


def probe(ctx):
    """探测：返回步骤列表，ok=False 表示这一步断了。"""
    return [{"key": "reach", "label": "连通", "ok": True, "detail": "HTTP 200", "ms": 12}]


def search(ctx, kind, q, limit=20):
    """@ 菜单里列出对象。"""
    return [ctx.ref(kind, "123", label="打印机坏了", desc="open")]


def resolve(ctx, kind, key):
    """按引用取一条对象。"""
    return ctx.ref(kind, key, label="打印机坏了", url="https://its.corp.com/t/123")


def detail(ctx, kind, key, with_comments=False):
    """可选：正文，给 Agent 读。"""
    return {"ref": f"{ctx.id}:{kind}:{key}", "label": "打印机坏了", "url": "",
            "state": "open", "labels": ["硬件"], "body": "三楼打印机…", "comments": []}
```

只有 `TYPE` 和 `probe` 是必须的，另外三个函数缺哪个就报「不支持检索/引用/读正文」。

可选还有两个，都是为了让 Agent 花更少 token：

```python
def outline(ctx, kind, key):
    """只看结构：几十个字就够判断要不要读全文（`connector get --outline`）。"""
    return {"lines": ["接入规范", "· 申请账号", "· 联调"], "chars": 12000}


def explain(ctx, kind, q, error=None):
    """@ 菜单搜不到时给一句人话：说清在哪找的、可能为什么没有。"""
    return "只在默认空间 DEV 里按标题搜；页面在别的空间就搜不到，知道 id 直接写 @id:p:123"
```

还有一个可选函数 `rows(ctx, kind, key, limit=500)`，只给「日历 → 待办源」用：把表/页面里的
表格按行吐出来，界面上的列映射下拉就从这里的 `columns` 拿。实现了它，连接器实例才算
`canRows: true`，才能被选成待办源。

```python
def rows(ctx, kind, key, limit=500):
    """整表读出来：columns 是列名，rows 每行给 id + cells。

    能选表的话，把可选的几张表摘要放进 tables（序号 + 表头 + 行数），
    界面上「试读」会列出来，让人知道该选哪张。
    """
    return {"columns": ["事项", "截止", "状态"],
            "rows": [{"id": "r1", "cells": {"事项": "交周报", "截止": "2026-12-23", "状态": "未开始"}}],
            "tables": [{"index": 1, "head": ["事项", "截止", "状态"], "rows": 1}]}
```

## 内置类型一览

`cnb` / `confluence` / `gitee` / `sqlite` / `wps` / `xlsx`（Excel 目录），加一个不加载的
`_template`。前面几个连远程系统，`xlsx` 连本机文件。

### xlsx：把本地目录里的表格接成数据源

- **地址**填一个目录（递归看三层）或单个文件，认 `.xlsx` / `.xlsm` / `.csv`；老 `.xls` 不支持，
  另存成 xlsx 再用。只读：只打开文件读单元格，从不写回。
- **两个引用写法**都行，菜单点出来的是第一种：

  | 写法 | 例子 | 说明 |
  | --- | --- | --- |
  | 完整 | `@xls:s:周报%202026.xlsx::待办` | `::` 左边文件名、右边工作表名，空格写成 `%20` |
  | 手写短式 | `@xls:周报%202026.xlsx:待办` | 把文件名写在「种类」那一段，省掉 `s:` |

  文件名里的空格必须写成 `%20`——引用在空格处就会断开，写 `@xls:s:周报 2026.xlsx::待办` 是认不出的。
- **不依赖 openpyxl**：zipfile 解包 + ElementTree 读 `workbook.xml` / `sharedStrings.xml` /
  `worksheets/sheetN.xml`，看 `styles.xml` 的 `numFmtId` 认日期列，序列号按 1899-12-30 折算成
  `YYYY-MM-DD`，不会把 `45678` 当数字吐给你。CSV 依次按 utf-8-sig / utf-8 / gb18030 解。
- **合并单元格**只给左上角那格有值，其余留空；公式读的是缓存值，公式本身读不到。
- 同名文件出现在不同子目录时，引用里带相对路径（`子目录/周报.xlsx::待办`）区分。
- 同目录的 `SKILL.md` 写了「怎么把整张表读干净」：单格上限 80 字、默认最多 2000 行，
  这些话不在 `detail` 正文里自动展开，要 Agent 自己按手册去 `connector` 或直接读文件。

## 写操作靠同目录的 SKILL.md

连接器只负责「把对象认出来」：`@gitee:i:IL4HO7` 给标题、状态、链接。**改东西不写在这里**，
写在同一个目录的 `SKILL.md` 里，并在 `TYPE` 里挂上名字：

```python
TYPE = {
    "label": "Gitee",
    "baseUrl": "https://gitee.com/api/v5",
    "auth": "token",
    "skill": "gitee",        # = 同目录的 SKILL.md，目录名就是 skill 名
    "kinds": [{"id": "i", "label": "工单"}, {"id": "p", "label": "PR"}],
}
```

会话里 @ 到这台连接器的对象时，会发生三件事：

1. 上下文里多一行指针：用哪个 skill、手册怎么取、凭据变量叫什么；
2. Agent 进程多三个环境变量：`AUTOLOOP_CONN_<实例ID大写>_BASE / _TOKEN / _USER`
   （令牌只进环境，不进 prompt、不进历史、不进日志）；
3. Agent 动手前跑 `python -m autoloop.cli connector skill <实例id>` 取手册正文。

所以 `SKILL.md` 要写清：接口路径、必填字段、幂等要求、批量操作前先列清单、401/403/404/429
怎么判断。令牌一律用 `$AUTOLOOP_CONN_…_TOKEN` 引用，别打印。

`TYPE` 里不写 `skill` 的连接器就是纯只读：@ 它能看，改它得自己想办法，上下文也不会给手册指针。
实例上可以用 `skill` 字段覆盖类型默认；名字写错（目录里没有对应 `SKILL.md`）时管理端会显红字
「文件缺失」，不会偷偷退回别的 skill。

手册放哪儿：插件目录里的 `<插件>/<skill名>/SKILL.md`，随插件一起分发；也可以放「系统参数 →
Skill 目录」指向的目录里，方便自己写、随时改。管理端「写操作 skill」输入框的候选就是这两处，
填的时候就会告诉你名字对不对，不用等保存后才发现对不上。

## ctx 里有什么

插件只依赖 `ctx`，不 import 主程序的任何模块，主程序怎么改都带不坏插件。

| 用法 | 说明 |
| --- | --- |
| `ctx.cfg` / `ctx.secret` | 连接器配置（baseUrl、defaultRepo、user…）与密钥（`ctx.token`） |
| `ctx.id` / `ctx.type` / `ctx.name` / `ctx.user` / `ctx.default_repo` | 常用字段的快捷取法 |
| `ctx.base_url()` | 配置里的地址，留空取 `TYPE["baseUrl"]`，没写协议自动补 https |
| `ctx.http(url, params, headers)` | GET，返回 `(json, headers)`，错误已翻成机器码 |
| `ctx.post(url, payload, headers)` | JSON POST |
| `ctx.throttle()` | 同一个连接器两次请求的最小间隔 |
| `ctx.ref(kind, key, label, desc, url, params)` | 造一条标准对象 |
| `ctx.error(code, message, hint, status)` | 造一个带机器码的异常（界面拿 code 决定怎么说） |
| `ctx.home` / `ctx.timeout` | 数据目录 / 请求超时 |

出错直接 `raise ctx.error("connector_not_found", "没找到", "检查编号", 404)`；
抛别的异常也行，主程序会包成 `connector_plugin_error` 并在界面指到你这份文件。

## 第三方依赖装在哪

插件不是独立进程，是 hub 用 `importlib` 加载进**同一个解释器**的模块，所以 `import atlassian`、
`import requests` 找的是 hub 那个 venv 的 site-packages，插件目录里放依赖不会被加载。

- 装法只有一条：装进 hub 的解释器（`GET /v1/health` 的 `python` 字段），然后重启 hub。
- 别装到系统 Python，别 `--user`，别在插件里往 `sys.path` 塞别处的 site-packages 去凑。
- 新依赖顺手写进仓库根的 `requirements.txt`，换机器时 `scripts\install.ps1` 会一起装上。

## 约定

- 目录名就是类型名（`@你的类型名:种类:对象`），只能用字母数字下划线横线。
- 只读：写操作不进连接器，写进同目录的 `SKILL.md`，由 Agent 拿着凭据去调接口。
- 密钥只从 `ctx.secret`（就是 `secret.json` 的 `token` 字段）拿，别往配置文件里写明文。
- 站点地址一律走配置，别在代码里写死域名——内网、私有部署都靠这个。
