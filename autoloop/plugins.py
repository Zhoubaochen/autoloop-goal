"""插件机制：从 ~/.agent-autoloop/plugins/<名字>/ 加载第三方能力。

每个插件是一个目录：
  plugins/<名字>/
    plugin.py        # 必须
    ...              # 任意附属文件

plugin.py 支持两种写法：
1) 注册函数：  def register(reg):  reg.source("my_src", MySource); reg.channel("my_ch", MyChannel)
2) 约定类：    继承 sources.base.Source / channels.base.Channel 的类会被自动注册

config.json 里引用：sources.my_src = {"use": "plugin:my_src", ...}
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from .log import exc


class Registry:
    def __init__(self):
        self.sources: dict[str, type] = {}
        self.channels: dict[str, type] = {}
        self.agents: dict[str, type] = {}

    def source(self, name: str, cls: type):
        self.sources[name] = cls

    def channel(self, name: str, cls: type):
        self.channels[name] = cls

    def agent(self, name: str, cls: type):
        self.agents[name] = cls


def _load_module(path: Path) -> object | None:
    try:
        spec = importlib.util.spec_from_file_location(
            "autoloop_plugin_" + path.parent.name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        exc("plugins", "插件加载失败（该插件被跳过）", path=str(path))
        return None


def load_plugins(plugins_dir: Path) -> Registry:
    reg = Registry()
    if not plugins_dir.is_dir():
        return reg
    for entry in sorted(plugins_dir.iterdir()):
        if not entry.is_dir():
            continue
        plugin_py = entry / "plugin.py"
        if not plugin_py.exists():
            continue
        mod = _load_module(plugin_py)
        if mod is None:
            continue
        if hasattr(mod, "register"):
            try:
                mod.register(reg)
            except Exception:
                exc("plugins", "插件的 register() 执行失败（该插件未注册）",
                    plugin=entry.name)
        for name, obj in vars(mod).items():
            if not isinstance(obj, type):
                continue
            if name.endswith("Source") and name not in reg.sources:
                reg.source(name[:-len("Source")].lower(), obj)
            elif name.endswith("Channel") and name not in reg.channels:
                reg.channel(name[:-len("Channel")].lower(), obj)
    return reg
