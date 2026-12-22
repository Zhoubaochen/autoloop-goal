"""会话里贴图：落盘、按 URL 取回、越界挡住，认出的字要进提示词现场。

贴图问答这条路全是纯文本通道（命令行 Agent 拿不到二进制），所以只有两种可能：
要么图没送到，要么送到了但 Agent 不知道在哪——两头都会让人以为功能坏了。
这里把「送得到、找得回、字进得去」三件事钉住。
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from autoloop import attachments, ocr
from autoloop.factory import assistant

# 1x1 的 PNG，够小又真的是图
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _data_url(blob: bytes = _PNG, mime: str = "image/png") -> str:
    return f"data:{mime};base64," + base64.b64encode(blob).decode()


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_AUTOLOOP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def test_save_chat_image_writes_file_and_url(home: Path):
    shot = attachments.save_chat_image("c1", _data_url(), "shot.png")
    path = Path(shot["path"])
    assert path.is_file() and path.read_bytes() == _PNG
    assert path.parent.parent.name == "chat-files"
    assert shot["url"].startswith("/factory/api/chat-files/")
    assert shot["url"].endswith(".png")
    # 同一个会话的图放同一个目录，删会话时才好整目录清掉
    assert path.parent == attachments.chat_dir("c1")


def test_save_chat_image_rejects_non_image(home: Path):
    for bad in ("", "https://example.com/a.png", "data:image/svg+xml;base64,PHN2Zz4=",
                "data:text/plain;base64,aGk="):
        with pytest.raises(ValueError):
            attachments.save_chat_image("c1", bad, "x.png")


def test_save_chat_image_keeps_original_extension(home: Path):
    shot = attachments.save_chat_image("c1", _data_url(mime="image/jpeg"), "截图.JPG")
    assert shot["path"].endswith(".jpg")


def test_chat_image_path_roundtrip_and_escape(home: Path):
    shot = attachments.save_chat_image("c1", _data_url(), "shot.png")
    key = attachments.chat_key("c1")
    found = attachments.chat_image_path(key, Path(shot["path"]).name)
    assert found is not None and found.is_file()
    # 带 .. 或分隔符一律当不存在，别让它跳出 chat-files
    assert attachments.chat_image_path(key, "../../home/chat.sqlite3") is None
    assert attachments.chat_image_path("..", "shot.png") is None
    assert attachments.chat_image_path(key, "nope.png") is None


def test_clear_chat_images_removes_folder(home: Path):
    attachments.save_chat_image("c1", _data_url(), "a.png")
    assert attachments.clear_chat_images("c1") >= 1
    assert not attachments.chat_dir("c1").exists()
    # 再删一次不该炸
    assert attachments.clear_chat_images("c1") == 0


def test_ocr_tidy_glues_split_cjk_and_keeps_lines():
    raw = "错 误 示 范 截 图\nTypeError: x is undefined\n\n   at rows.forEach  "
    # 汉字之间的空格要收回成词；行结构保留（报错栈按行才对得上）
    assert ocr._tidy(raw) == "错误示范截图\nTypeError: x is undefined\nat rows.forEach"


@pytest.fixture()
def svc(tmp_path: Path):
    from autoloop.factory.service import FactoryService

    return FactoryService(tmp_path / "f")


def test_gather_ctx_carries_image_paths_and_ocr_text(home: Path, svc, monkeypatch):
    shot = attachments.save_chat_image("c1", _data_url(), "shot.png")
    monkeypatch.setattr(ocr, "enabled", lambda: True)
    monkeypatch.setattr(ocr, "text_of", lambda p, data_dir=None: "错误示范截图\nTypeError: x is undefined")

    ctx, _env = assistant._gather_ctx(svc, "图里这报错是啥", images=[shot["path"]])

    assert "附了 1 张图片" in ctx
    assert shot["path"] in ctx
    # 认出来的字要真的写进去，不然读不了图的 Agent 就只能回「看不到」
    assert "TypeError: x is undefined" in ctx
    assert "OCR" in ctx


def test_gather_ctx_says_so_when_ocr_finds_nothing(home: Path, svc, monkeypatch):
    shot = attachments.save_chat_image("c1", _data_url(), "shot.png")
    monkeypatch.setattr(ocr, "enabled", lambda: True)
    monkeypatch.setattr(ocr, "text_of", lambda p, data_dir=None: "")

    ctx, _env = assistant._gather_ctx(svc, "看图", images=[shot["path"]])
    assert "没能认出文字" in ctx
    # 图本身还是得给路径，有读图能力的 Agent 自己看
    assert shot["path"] in ctx


def test_gather_ctx_without_images_has_no_image_block(home: Path, svc):
    ctx, _env = assistant._gather_ctx(svc, "随便聊聊")
    assert "附了" not in ctx and "OCR" not in ctx
