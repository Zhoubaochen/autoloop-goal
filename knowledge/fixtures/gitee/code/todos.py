def _clean_time_end(value, start):
    """结束时间：空返回空；只有结束没开始、格式错、结束不晚于开始都报错。"""
    if not value:
        return ""
    if not start:
        raise TodoError("bad_time_end", "填结束时间之前先填开始时间")
    if value <= start:
        raise TodoError("bad_time_end", "结束时间要晚于开始时间")
    return value
