"""插件自测脚手架：复制到你的插件目录旁边，改 IMPL 就能跑。

用法（在仓库根目录）：

    python -m pytest connectors/_template/test_connector.py -q

它不连真网：ctx.http 换成假实现，只验证插件契约——TYPE 齐全、
probe/search/resolve/detail 的入参出参形状对不对、错误有没有翻成人话。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from autoloop.connectors import ConnectorError, PluginCtx  # noqa: E402

PLUGIN_DIR = Path(__file__).resolve().parent
IMPL = PLUGIN_DIR / "connector.py"        # 换成你的 connector.py 路径


def _load():
    import importlib.util

    spec = importlib.util.spec_from_file_location("plugin_under_test", str(IMPL))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ctx(reply):
    """假 ctx：http 返回 reply，其余行为跟真内核一致（引用构造、错误翻译）。"""

    class FakeCtx(PluginCtx):
        def http(self, url, params=None, headers=None):
            return reply(url, params or {}, headers or {}), {}

        def post(self, url, payload, headers=None):
            return reply(url, payload or {}, headers or {}), {}

        def throttle(self):
            return None

        def ref(self, kind, key, label="", desc="", url="", params=None):
            return {"ref": f"{self.id}:{kind}:{key}", "connector": self.id,
                    "kind": kind, "key": key, "label": label or key,
                    "desc": desc, "url": url, "params": params or {}}

        @staticmethod
        def error(code, message, hint="", status=400):
            return ConnectorError(code, message, hint, status)

    return FakeCtx({"id": "demo", "type": "demo", "name": "示例",
                    "baseUrl": "https://example.internal/api"}, {"token": "t"})


def test_type_contract():
    mod = _load()
    assert isinstance(mod.TYPE, dict)
    assert mod.TYPE.get("label")
    assert [k["id"] for k in mod.TYPE.get("kinds") or []]
    assert callable(getattr(mod, "probe", None))


def test_probe_returns_steps():
    mod = _load()
    steps = mod.probe(_ctx(lambda url, params, headers: {"ok": True}))
    assert steps and all(isinstance(s, dict) and "ok" in s for s in steps)


def test_search_returns_refs():
    mod = _load()
    if not hasattr(mod, "search"):
        return
    rows = mod.search(_ctx(lambda url, params, headers: {"items": [
        {"id": "1", "title": "演示", "summary": "说明", "url": "u"}]}), "i", "", 5)
    assert rows and rows[0]["ref"].split(":")[0] == "demo"
    assert rows[0]["kind"] == "i" and rows[0]["key"] == "1"


def test_error_is_connector_error():
    mod = _load()
    if not hasattr(mod, "resolve"):
        return
    try:
        mod.resolve(_ctx(lambda url, params, headers: None), "i", "nope")
    except ConnectorError as exc:
        assert exc.code and exc.message
    else:
        raise AssertionError("找不到对象时应该抛 ConnectorError")
