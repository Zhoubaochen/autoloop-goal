"""通过条件的值层：只认稳定 code，展示文案另走查表。

历史数据里 target 存的是中文文案（"非空"/"存在即可"/"退出码 0"），这里做
兼容归一：读的时候中文和 code 都认，写的时候只写 code。
"""

EXIT0 = "exit0"
NONEMPTY = "nonempty"
EXISTS = "exists"

_ALIASES = {
    "exit0": EXIT0,
    "exit 0": EXIT0,
    "退出码 0": EXIT0,
    "nonempty": NONEMPTY,
    "non-empty": NONEMPTY,
    "非空": NONEMPTY,
    "不为空": NONEMPTY,
    "exists": EXISTS,
    "存在即可": EXISTS,
}


def code(target) -> str:
    """把 target 归一成 code；不是预设条件（如 "<= 9"）就原样返回。"""
    text = str(target or "").strip()
    return _ALIASES.get(text.lower(), text)


def is_nonempty(target) -> bool:
    """文件类检查是否要求「非空」。兼容中文旧值与非空类数值写法。"""
    text = str(target or "")
    # 旧数据/Agent 写的自然语言条件里也常带这几个词，一并认
    return code(text) == NONEMPTY or any(
        word in text for word in ("非空", "不为空", ">0", "> 0"))
