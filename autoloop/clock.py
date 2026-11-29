"""统一时间口径：全部按北京时间（UTC+8）。

为什么不用 `datetime.now()`：麒麟内网机的系统时区经常是 UTC，那样
「每天 9:00 发问候」会实际在北京时间 17:00 触发，日志时间也差 8 小时。
中国没有夏令时，固定 +08:00 比 zoneinfo 更稳（Python 3.8 没有 zoneinfo）。

对外：
  now()      带时区的当前北京时间
  now_iso()  "2026-11-06T13:12:00.000+08:00"
  stamp()    "2026-11-06 13:12:00.000"（日志用）
  fmt(ts)    把任意历史时间字符串（含旧的 UTC 串）转成 "2026-11-06 13:12"
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8), "UTC+08:00")


def now() -> datetime:
    """当前北京时间（带 tzinfo）。cron 匹配、日志、落库都走它。"""
    return datetime.now(BEIJING)


def now_iso() -> str:
    return now().isoformat(timespec="milliseconds")


def stamp() -> str:
    return now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def parse(ts: str) -> datetime | None:
    """宽容解析历史时间串：带偏移的按偏移，不带的按北京时间，解析不了返回 None。"""
    if not ts:
        return None
    text = str(ts).strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING)   # 旧库里不带时区的，按北京时间解释
    return dt.astimezone(BEIJING)


def fmt(ts: str, pattern: str = "%Y-%m-%d %H:%M") -> str:
    """给页面/CLI 显示用；解析失败时原样返回，不吞内容。"""
    dt = parse(ts)
    return dt.strftime(pattern) if dt else str(ts)
