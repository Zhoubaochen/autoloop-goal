"""把「明天下午三点」「每周三」「到月底」这类话，翻成待办要的字段。

会话里一句话记待办时，人不会写 `2026-12-26T15:00`；也不会为了记一条事
去点表单。这里只做本地解析：不联网、不调模型，关键词通道和 Agent 通道
都用同一套结果，解析不出来就留空，让上层只问缺的那一样，别瞎猜。

解析结果是一组字段，语义跟 `todos.py` 对齐：
    date   起点（YYYY-MM-DD）；一句日期都没提就是今天
    time   定点时间（09:30），没提就空，表示「这天要做，不定点」
    repeat none/daily/weekly/biweekly/monthly/yearly
    until  重复到哪天为止，没提就空，表示不设终止
另外带一个 `title`：把时间词剔掉以后剩下的那件事。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5,
            "日": 6, "天": 6, "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}

# 「下午三点」这种口头时间：前缀决定要不要加 12 小时
_MERIDIEM = {"凌晨": "am", "早上": "am", "早晨": "am", "上午": "am", "中午": "pm",
             "下午": "pm", "傍晚": "pm", "晚上": "pm", "夜里": "pm", "晚": "pm"}


def _num(text: str) -> int | None:
    """'12' / '十二' / '二十三' / '两' → int；认不出返回 None。"""
    s = str(text or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _CN_DIGIT:
        return _CN_DIGIT[s]
    if s == "十":
        return 10
    if s.startswith("十"):
        rest = _CN_DIGIT.get(s[1:])
        return 10 + rest if rest is not None else None
    if s.endswith("十"):
        head = _CN_DIGIT.get(s[:-1])
        return head * 10 if head is not None else None
    if "十" in s:
        head, _, tail = s.partition("十")
        a, b = _CN_DIGIT.get(head), _CN_DIGIT.get(tail)
        if a is not None and b is not None:
            return a * 10 + b
    return None


_NUM = r"[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3}"


def _last_day(year: int, month: int) -> date:
    nxt = date(year + (month == 12), (month % 12) + 1, 1)
    return nxt - timedelta(days=1)


def _parse_time(text: str) -> tuple[str, str]:
    """抠出定点时间，返回 (HH:MM, 剩下的文本)。"""
    # 先认 15:30 / 9：30 这种写死的
    m = re.search(rf"(?<!\d)({_NUM})\s*[:：]\s*(\d{{1,2}})(?!\d)", text)
    if m:
        hour, minute = _num(m.group(1)), int(m.group(2))
        if hour is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}", text[:m.start()] + " " + text[m.end():]
    # 再认「下午三点半」「早上八点」「晚上 8 点 30」
    pat = rf"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|晚)?\s*({_NUM})\s*[点时](?:\s*(半|一刻|三刻|({_NUM})\s*分?))?"
    m = re.search(pat, text)
    if not m:
        return "", text
    mer, raw_hour, tail, raw_min = m.group(1) or "", m.group(2), m.group(3) or "", m.group(4)
    hour = _num(raw_hour)
    if hour is None or hour > 24:
        return "", text
    minute = 0
    if tail == "半":
        minute = 30
    elif tail == "一刻":
        minute = 15
    elif tail == "三刻":
        minute = 45
    elif raw_min:
        got = _num(raw_min)
        minute = got if got is not None else 0
    mode = _MERIDIEM.get(mer, "")
    if mode == "pm" and hour < 12:
        hour += 12
    elif mode == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return "", text
    return f"{hour:02d}:{minute:02d}", text[:m.start()] + " " + text[m.end():]


def _parse_date(text: str, today: date) -> tuple[str, str]:
    """抠出起点日期，返回 (YYYY-MM-DD, 剩下的文本)。"""
    m = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?", text)
    if m:
        try:
            got = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return "", text
        return got.isoformat(), text[:m.start()] + " " + text[m.end():]
    # 12-26 / 12/26：默认当年，过了就往明年算
    m = re.search(r"(?<!\d)(\d{1,2})\s*[-/]\s*(\d{1,2})(?!\d)", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        try:
            got = date(today.year, month, day)
            if got < today:
                got = date(today.year + 1, month, day)
        except ValueError:
            return "", text
        return got.isoformat(), text[:m.start()] + " " + text[m.end():]
    m = re.search(rf"({_NUM})\s*月\s*({_NUM})\s*[日号]?", text)
    if m:
        month, day = _num(m.group(1)), _num(m.group(2))
        if month and day and 1 <= month <= 12 and 1 <= day <= 31:
            try:
                got = date(today.year, month, day)
                if got < today:
                    got = date(today.year + 1, month, day)
            except ValueError:
                return "", text
            return got.isoformat(), text[:m.start()] + " " + text[m.end():]
    for word, delta in (("大后天", 3), ("后天", 2), ("明天", 1), ("明日", 1),
                        ("今天", 0), ("今日", 0), ("昨天", -1), ("前天", -2)):
        if word in text:
            return (today + timedelta(days=delta)).isoformat(), text.replace(word, " ", 1)
    # 周几：本周还没到就是这周，已经过了就下周；「下周X」一律下一周
    m = re.search(r"(这|本|下|每)?\s*(?:周|星期|礼拜)\s*([一二三四五六日天1-7])", text)
    if m:
        want = _WEEKDAY.get(m.group(2))
        if want is not None:
            monday = today - timedelta(days=today.weekday())
            got = monday + timedelta(days=want)
            if m.group(1) == "下":
                got += timedelta(days=7)
            elif m.group(1) in {"这", "本"}:
                pass
            elif got < today:
                got += timedelta(days=7)
            return got.isoformat(), text[:m.start()] + " " + text[m.end():]
    # 只说「26 号」：按当月算，已经过了就算下月
    m = re.search(rf"(?<!\d)({_NUM})\s*[日号](?!\d)", text)
    if m:
        day = _num(m.group(1))
        if day and 1 <= day <= 31:
            year, month = today.year, today.month
            if day < today.day:
                month += 1
                if month > 12:
                    month, year = 1, year + 1
            try:
                got = date(year, month, day)
            except ValueError:
                got = _last_day(year, month)
            return got.isoformat(), text[:m.start()] + " " + text[m.end():]
    if "月底" in text or "月末" in text:
        return _last_day(today.year, today.month).isoformat(), text.replace("月底", " ").replace("月末", " ")
    return "", text


def _parse_repeat(text: str, today: date) -> str:
    if re.search(r"每\s*(?:两|2)\s*周|隔周|双周|两周一?次", text):
        return "biweekly"
    if re.search(r"每天|每日|天天|一?天一次", text):
        return "daily"
    if re.search(r"(?:每|逢)\s*(?:周|星期|礼拜)", text) or re.search(r"周[一二三四五六日天].{0,6}(?:都|每)", text):
        return "weekly"
    if re.search(r"每个月|每月|月月", text):
        return "monthly"
    if re.search(r"每年|年年", text):
        return "yearly"
    return "none"


def _parse_until(text: str, start: date) -> str:
    m = re.search(rf"到\s*(\d{{4}})\s*[-/.年]\s*(\d{{1,2}})\s*[-/.月]\s*(\d{{1,2}})", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            pass
    m = re.search(rf"到\s*({_NUM})\s*月\s*({_NUM})\s*[日号]?", text)
    if m:
        month, day = _num(m.group(1)), _num(m.group(2))
        if month and day:
            year = start.year + (1 if month < start.month else 0)
            try:
                return date(year, month, day).isoformat()
            except ValueError:
                return ""
    if re.search(r"到\s*(?:这个?|本)?月(?:底|末)", text):
        return _last_day(start.year, start.month).isoformat()
    if re.search(r"到\s*(?:今年)?年底", text):
        return date(start.year, 12, 31).isoformat()
    m = re.search(r"共\s*(\d{1,3})\s*次", text)
    if m:
        return ""   # 次数留给上层：算成 until 容易和时间区间打架，宁可不设
    return ""


# 「到 1 月 31 号」是重复的终止日，不是起点；抠日期前先把它整段拿掉，
# 否则「每两周周一，到 1 月 31 号」会被认成 1 月 31 号开始。
_UNTIL_SPAN = re.compile(
    r"到\s*(?:\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*[日号]?"
    r"|(?:这个?|本)?月(?:底|末)|(?:今年)?年底"
    rf"|(?:{_NUM})\s*月\s*(?:{_NUM})\s*[日号]?)"
)

_STRIP = re.compile(
    r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*[日号]?"
    r"|\d{1,2}\s*[-/]\s*\d{1,2}(?!\d)"
    r"|(?:凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|晚)?\s*(?:[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*[点:：时]\s*(?:半|一刻|三刻|[0-9]{2}|[零〇一二两三四五六七八九十]{1,3}\s*分?)?"
    r"|\d{1,2}\s*[-/]\s*\d{1,2}"
    r"|大后天|后天|明天|明日|今天|今日|昨天|前天"
    r"|(?:这|本|下|每)?\s*(?:周|星期|礼拜)\s*[一二三四五六日天1-7]"
    r"|每\s*(?:两|2)\s*周|隔周|双周|每天|每日|天天|每个月|每月|月月|每年|年年|每周|每星期|每周一次"
    r"|到\s*(?:\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}|(?:这个?|本)?月底|(?:这个?|本)?月末|(?:今年)?年底|"
    r"(?:[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*月\s*(?:[0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*[日号]?)"
    r"|共\s*\d{1,3}\s*次"
)

_LEAD = re.compile(
    r"^(?:请|帮我|帮忙|麻烦|给我|记得|提醒我|记住|记一下|记个|记一?条?|加一?个?|加一?条?|新建)?"
    r"\s*(?:待办|待办事项|提醒|备忘|备忘一下)?\s*[:：,，、。\s]*"
)


def parse(text: str, today: date | None = None) -> dict:
    """把一句话拆成待办字段。认不出的字段留空，别硬编。"""
    raw = str(text or "").strip()
    today = today or datetime.now().date()
    body = _UNTIL_SPAN.sub(" ", raw)
    time_text, rest = _parse_time(body)
    date_text, rest = _parse_date(rest, today)
    repeat = _parse_repeat(raw, today)
    if repeat == "none":
        until = ""
    else:
        until = _parse_until(raw, date.fromisoformat(date_text) if date_text else today)
    # 每周三却没给日期：日期就用下一个周三（_parse_date 已经处理过周几，这里只是兜底）
    if not date_text:
        date_text = today.isoformat()
    title = _STRIP.sub(" ", rest)
    title = re.sub(r"[，,。;；、]{2,}", "，", title)
    title = _LEAD.sub("", title.strip(" ，,。;；、:："))
    title = re.sub(r"\s{2,}", " ", title).strip(" ，,。;；、:：")
    return {"date": date_text, "time": time_text, "repeat": repeat,
            "until": until, "title": title}
