"""可直接跑的目标验收模板。

模板只提供目标说明和检查规则，不提供工作目录：工作目录必须由使用者选择。
所有检查都能在目标工作目录里直接执行；命令统一用 `python -c`，避免依赖 shell 语法。
"""

from __future__ import annotations

TEMPLATES: list[dict] = [
    {
        "id": "weekly-report",
        "name": "周报 / 资料整理",
        "outcome": "产出一份可核对的周报：固定章节、来源链接、可打开的导出文件。",
        "tags": ["文档", "周报"],
        "checks": [
            {"id": "C1", "type": "file", "cmd": "report.md", "target": "非空",
             "description": "周报正文存在且非空"},
            {"id": "C2", "type": "file", "cmd": "sources.json", "target": "非空",
             "description": "来源清单存在"},
            {"id": "C3", "type": "command",
             "cmd": "python -c \"import json,pathlib,sys;d=json.loads(pathlib.Path('sources.json').read_text(encoding='utf-8'));items=d if isinstance(d,list) else d.get('items',[]);sys.exit(0 if len([x for x in items if str(x.get('url','')).startswith('http')])>=5 else 1)\"",
             "target": "退出码 0",
             "dependsOn": ["C2"], "description": "至少 5 条可追溯的来源链接"},
            {"id": "C4", "type": "file", "cmd": "report.html", "target": "非空",
             "description": "导出文件存在，可直接打开"},
        ],
    },
    {
        "id": "content-publish",
        "name": "内容发布包",
        "outcome": "产出一个可直接发布的内容包：正文、封面、配图、发布说明，且不刷量。",
        "tags": ["内容", "小红书", "抖音"],
        "checks": [
            {"id": "C1", "type": "file", "cmd": "publish.md", "target": "非空",
             "description": "发布正文存在"},
            {"id": "C2", "type": "file", "cmd": "cover.png", "target": "非空",
             "description": "封面图存在"},
            {"id": "C3", "type": "command",
             "cmd": "python -c \"import pathlib,sys;p=pathlib.Path('images');n=len([x for x in p.iterdir() if x.is_file()]) if p.is_dir() else 0;sys.exit(0 if n>=3 else 1)\"",
             "target": "退出码 0", "description": "至少 3 张配图"},
            {"id": "C4", "type": "command",
             "cmd": "python -c \"import pathlib,sys;t=''.join(x.read_text(encoding='utf-8',errors='ignore') for x in pathlib.Path('.').glob('*.md'));bad=[w for w in ('刷量','刷阅读','买粉','伪造截图') if w in t];sys.exit(0 if not bad else 1)\"",
             "target": "退出码 0", "description": "正文不含刷量/伪造承诺"},
        ],
    },
    {
        "id": "ppt-delivery",
        "name": "PPT / 汇报交付",
        "outcome": "产出一份可编辑的汇报 PPT，页数、数据来源和备注齐全。",
        "tags": ["PPT", "汇报"],
        "checks": [
            {"id": "C1", "type": "command",
             "cmd": "python -c \"import pathlib,sys;p=pathlib.Path('deliverable.pptx');sys.exit(0 if p.is_file() and p.stat().st_size>50000 else 1)\"",
             "target": "退出码 0", "description": "PPT 存在且大于 50KB"},
            {"id": "C2", "type": "file", "cmd": "slides.json", "target": "非空",
             "description": "逐页大纲存在"},
            {"id": "C3", "type": "command",
             "cmd": "python -c \"import json,pathlib,sys;d=json.loads(pathlib.Path('slides.json').read_text(encoding='utf-8'));items=d if isinstance(d,list) else d.get('slides',[]);sys.exit(0 if len(items)>=8 else 1)\"",
             "target": "退出码 0", "dependsOn": ["C2"],
             "description": "至少 8 页"},
            {"id": "C4", "type": "file", "cmd": "speaker-notes.md", "target": "非空",
             "description": "演讲备注 / 数据来源说明存在"},
        ],
    },
    {
        "id": "bugfix-delivery",
        "name": "Bug 修复交付",
        "outcome": "修好一个可复现的 Bug：测试通过、变更说明和回归记录齐全。",
        "tags": ["代码", "修复"],
        "checks": [
            {"id": "C1", "type": "command", "cmd": "python -m pytest -q",
             "target": "退出码 0", "description": "测试套件通过"},
            {"id": "C2", "type": "file", "cmd": "CHANGELOG.md", "target": "非空",
             "description": "变更记录存在"},
            {"id": "C3", "type": "file", "cmd": "fix-notes.md", "target": "非空",
             "description": "根因 / 修复 / 回归说明存在"},
        ],
    },
    {
        "id": "competitor-monitor",
        "name": "竞品监控",
        "outcome": "产出一份竞品监控：至少 5 条竞品动态，每条带原文链接和日期。",
        "tags": ["竞品", "监控"],
        "checks": [
            {"id": "C1", "type": "file", "cmd": "competitors.json", "target": "非空",
             "description": "竞品动态清单存在"},
            {"id": "C2", "type": "command",
             "cmd": "python -c \"import json,pathlib,sys;d=json.loads(pathlib.Path('competitors.json').read_text(encoding='utf-8'));items=d if isinstance(d,list) else d.get('items',[]);ok=[x for x in items if str(x.get('url','')).startswith('http') and str(x.get('date',''))];sys.exit(0 if len(ok)>=5 else 1)\"",
             "target": "退出码 0", "dependsOn": ["C1"],
             "description": "至少 5 条带链接和日期的动态"},
            {"id": "C3", "type": "file", "cmd": "monitor.md", "target": "非空",
             "description": "监控摘要存在"},
        ],
    },
]


def listing() -> list[dict]:
    return [{"id": t["id"], "name": t["name"], "outcome": t["outcome"],
             "tags": list(t.get("tags") or []),
             "checks": [dict(c) for c in t["checks"]]} for t in TEMPLATES]


def get(template_id: str) -> dict | None:
    tid = str(template_id or "").strip()
    for t in TEMPLATES:
        if t["id"] == tid:
            return {"id": t["id"], "name": t["name"], "outcome": t["outcome"],
                    "tags": list(t.get("tags") or []),
                    "checks": [dict(c) for c in t["checks"]]}
    return None
