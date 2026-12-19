"""进程内统一语言设置。

启动时由 config.json 的 `language`（或 `ui.language`）决定，环境变量
`AGENT_AUTOLOOP_LANG` 可临时覆盖。页面、后台日志共用同一状态，避免管理端
切了英文但日志/新页面仍是中文。
"""

from __future__ import annotations

import os
from typing import Any

SUPPORTED = ("zh", "en")
_language = "zh"
_source = "default"


def normalize_language(value: Any, default: str = "zh") -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    aliases = {
        "zh": "zh", "zh-cn": "zh", "zh-hans": "zh", "cn": "zh",
        "chinese": "zh", "中文": "zh",
        "en": "en", "en-us": "en", "en-gb": "en", "english": "en",
        "英文": "en",
    }
    return aliases.get(text, default)


def configure(value: Any = None) -> str:
    """设置本次进程的语言；环境变量优先于配置文件。"""
    global _language, _source
    env = os.environ.get("AGENT_AUTOLOOP_LANG")
    if env:
        _language, _source = normalize_language(env), "env"
    elif value:
        _language, _source = normalize_language(value), "config"
    else:
        _language, _source = "zh", "default"
    return _language


def set_language(value: Any, source: str = "ui") -> str:
    """界面里手动切语言：直接改进程内状态，不再看环境变量（人点过就算数）。

    调用方负责同时把选择落盘到 config.json，否则重启会回到配置里的值。
    """
    global _language, _source
    _language = normalize_language(value)
    _source = source
    return _language


def get_language() -> str:
    return _language


def get_source() -> str:
    return _source


def is_en() -> bool:
    return _language == "en"


def tr(zh: str, en: str) -> str:
    """按当前语言返回文案；调用点显式给出两种语言时使用。"""
    return en if _language == "en" and en else zh


def translate_log(message: str) -> str:
    """把运行日志里的中文消息换成英文；已是英文/未知消息原样返回。"""
    if _language != "en" or not message:
        return message
    from .log_i18n import LOG_EN
    hit = LOG_EN.get(message)
    if hit:
        return hit
    # 少数日志是拼接出来的，例如 "完成：xxx" / "命令：xxx"。
    for zh, en in LOG_PREFIX_EN.items():
        if message.startswith(zh):
            return en + message[len(zh):]
    return message


def translate_value(value: str) -> str:
    """翻译日志上下文里的固定状态值，用户数据保持原样。"""
    if _language != "en" or not value:
        return value
    from .log_i18n import LOG_VALUE_EN
    text = str(value)
    for zh, en in LOG_VALUE_EN.items():
        text = text.replace(zh, en)
    return text


LOG_PREFIX_EN = {
    "命令：": "Command: ",
    "响应：": "Response: ",
    "完成：": "Done: ",
    "失败：": "Failed: ",
}
