SCOPES = ("me", "project", "team")


def scope_of(kind, pid=""):
    """me 按 IP 认人；project 用项目 id；team 不带 owner。"""
    if kind == "personal":
        return "me"
    if kind == "team":
        return "team"
    return "project" if pid else "me"
