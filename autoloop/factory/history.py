"""某批代码路径的时间轴：最近 N 天改过什么、上一个稳定点在哪。

只读 git，不建索引、不落库、不写缓存。两条必答项共用这里的计算：

- 合并前：这批改动碰的路径，最近 N 天有哪些变更、出过什么问题
- 事故时：最近谁碰过这条路径、上一个稳定版本是哪个

设计取舍（写在代码里，免得下次有人又加缓存/索引）：
- 窗口按契约层级自动定，但人可以在调用时覆盖本次
- 「全部」不是列出更多提交，而是聚成改动簇 + 一句判断
- tag 不可靠时（本项目 0.22.16 之后 130+ 版没打 tag），退到提交信息里的版本号
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

from . import gitops

# 窗口档位：值是天数，None 表示全部历史
WINDOWS = {"7": 7, "30": 30, "90": 90, "all": None}

# 单次最多读多少提交：超过就截断并显式标注，不做静默省略
MAX_COMMITS = 400

# 相邻两个提交间隔超过这个小时数，就不再算同一簇
CLUSTER_GAP_HOURS = 24

_SEP = "\x1f"
_REC = "\x1e"
# 记录分隔符必须放在 head 之前：git 的 --name-only 输出跟在 head 行之后，
# 分隔符放末尾会把文件列表推到下一条记录里，解析时整条被丢掉。
# 用全 sha：拿缩写去和 head_sha 比会永远不相等，回滚点就会把 HEAD 当上一个版本。
_FMT = "%x1e%H" + _SEP + "%aI" + _SEP + "%an" + _SEP + "%s"
_VER_RE = re.compile(r"^v?(\d+\.\d+\.\d+)")


def window_days(window: str | None, default: int = 30) -> int | None:
    """把 '7'/'30'/'90'/'all' 翻译成天数；不认识的按默认，None 表示不设上限。"""
    if window is None or window == "":
        return default
    key = str(window).strip().lower()
    if key in WINDOWS:
        return WINDOWS[key]
    if key.isdigit():
        value = int(key)
        return value if value > 0 else default
    return default


# 契约层级：碰这些路径就是接口/数据结构/表结构，改了影响面不受"最近 30 天"约束，
# 默认对全部历史做追溯；普通实现文件只看近期。
_CONTRACT_HINTS = (
    "api/", "/api/", "openapi", "proto", "schema", "migration", "migrations/",
    "db/", "sql/", ".sql", "interface", "contract", "router", "routes/",
    "sdk/", "client/", "public/", "types/", "dto",
)


def auto_window(paths: list[str] | tuple[str, ...]) -> str:
    """按这批路径是不是契约层，自动定窗口：契约层 → 全部历史，否则 30 天。

    人可以传 window 覆盖本次（页面上的 7/30/90/全部），这里只给默认值。
    """
    for p in normalize_paths(paths):
        low = p.lower()
        if any(h in low for h in _CONTRACT_HINTS):
            return "all"
    return "30"


def normalize_paths(paths: list[str] | tuple[str, ...] | str) -> list[str]:
    """统一成仓库根的相对路径：反斜杠转正斜杠、去前导 ./ 和 /。"""
    if isinstance(paths, str):
        paths = [paths]
    out, seen = [], set()
    for raw in paths:
        p = str(raw or "").strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        p = p.lstrip("/")
        if not p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def _out(repo: str, args: list[str], timeout: int = 120) -> str:
    return gitops._out(repo, args, timeout=timeout)


def _parse_iso(text: str) -> datetime | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_log(raw: str) -> list[dict]:
    commits = []
    for chunk in raw.split(_REC):
        chunk = chunk.strip("\n")
        if not chunk.strip():
            continue
        head, _, rest = chunk.partition("\n")
        parts = head.split(_SEP)
        if len(parts) < 4:
            continue
        sha, iso, author, subject = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        files = [line.strip() for line in rest.splitlines() if line.strip()]
        when = _parse_iso(iso)
        m = _VER_RE.match(subject)
        commits.append({
            "sha": sha,
            "short": sha[:7],
            "date": when.isoformat() if when else iso,
            "ts": when.timestamp() if when else 0.0,
            "author": author,
            "subject": subject,
            "version": m.group(1) if m else "",
            "files": files,
        })
    return commits


def _log(repo: str, paths: list[str], days: int | None, limit: int = MAX_COMMITS + 1) -> list[dict]:
    args = [
        "log", "--no-merges", "--date=iso-strict",
        "--pretty=format:" + _FMT,
        "--name-only",
        "-n%d" % max(1, limit),
    ]
    if days:
        args.append("--since=%d days ago" % days)
    if paths:
        args += ["--"] + paths
    return _parse_log(_out(repo, args))


def _joinable(cluster: dict, commit: dict) -> bool:
    """同一簇：时间挨得近，且碰过至少一个相同的文件。"""
    last = cluster["commits"][-1]
    gap = abs(last["ts"] - commit["ts"])
    if gap > CLUSTER_GAP_HOURS * 3600:
        return False
    return bool(set(last["files"]) & set(commit["files"]))


def cluster_commits(commits: list[dict]) -> list[dict]:
    """把提交聚成改动簇（新的在前）。簇是给人看的单位，不是统计单位。"""
    clusters: list[dict] = []
    for commit in commits:
        if clusters and _joinable(clusters[-1], commit):
            clusters[-1]["commits"].append(commit)
        else:
            clusters.append({"commits": [commit]})
    out = []
    for cluster in clusters:
        items = cluster["commits"]
        first, last = items[-1], items[0]
        files, authors, versions = set(), [], []
        for item in items:
            files.update(item["files"])
            if item["author"] not in authors:
                authors.append(item["author"])
            if item["version"] and item["version"] not in versions:
                versions.append(item["version"])
        out.append({
            "count": len(items),
            "from": first["date"],
            "to": last["date"],
            "from_sha": first["sha"],
            "to_sha": last["sha"],
            "authors": authors,
            "versions": versions,
            "files": sorted(files),
            "file_count": len(files),
            "subjects": [item["subject"] for item in items],
        })
    return out


def _summary(commits: list[dict], clusters: list[dict], paths: list[str],
             days: int | None, truncated: bool, whole_window: bool = False) -> str:
    scope = "全部历史" if not days else "近 %d 天" % days
    path_hint = "这 %d 个文件" % len(paths) if len(paths) > 1 else (paths[0] if paths else "仓库")
    if not commits:
        return "%s：%s %s没有任何提交记录。" % (scope, path_hint, scope)
    top = max(clusters, key=lambda c: c["count"])
    line = "%s：%s 共 %d 次提交，聚成 %d 簇；最大一簇 %d 次" % (
        scope, path_hint, len(commits), len(clusters), top["count"])
    if top["versions"]:
        line += "（%s）" % "、".join(top["versions"][:3])
    elif top["subjects"]:
        line += "（%s）" % top["subjects"][0][:40]
    if truncated:
        line += "；已截断到最近 %d 条" % MAX_COMMITS
    line += "。"
    if whole_window:
        line += "仓库全部历史都在这个窗口内，换成 7 天以下才看得出差异。"
    return line


def _first_commit_date(repo: str) -> str:
    # --reverse 配 --max-count 是先截断再反转，拿到的是最新一条，不是根提交。
    # 根提交要用 --max-parents=0 过滤。
    try:
        return _out(repo, ["log", "--max-parents=0", "--format=%aI", "-n1"]) or ""
    except gitops.GitError:
        return ""


def _whole_in_window(commits: list[dict], days: int | None, truncated: bool) -> bool:
    """窗口比这批路径的全部历史还长时要说出来，否则人会以为切窗口没生效。

    不再单独查根提交日期：取到的最老提交还在窗口内、且没有触顶，
    就说明窗口之前的提交对这个路径没有意义。
    """
    if not days or not commits or truncated:
        return False
    oldest = _parse_iso(commits[-1].get("date", ""))
    if oldest is None:
        return False
    return oldest >= datetime.now(timezone.utc) - timedelta(days=days)


def _empty_reason(repo: str, paths: list[str], days: int | None) -> str:
    """空态必须说清原因：是真的没改过，还是路径对不上（改名/迁移）。"""
    if not paths:
        return "没有给路径。"
    try:
        all_time = _log(repo, paths, None, limit=1)
    except gitops.GitError as exc:
        return "查不到历史：%s" % exc
    if all_time:
        return "这个窗口内没变过，但更早有过改动——窗口调大或选「全部」能看到。"
    if days:
        return "整段历史里都没有这些路径的提交：可能是路径写错、目录被迁移，或文件是新加的。"
    return "整段历史里都没有这些路径的提交：可能路径写错，或文件尚未提交。"


def file_history(repo: str, paths, window: str | int | None = 30,
                 max_commits: int = MAX_COMMITS) -> dict:
    """这条路径近 N 天发生过什么。返回结构化结果，渲染交给调用方。"""
    rel = normalize_paths(paths)
    if not rel:
        return {"ok": False, "error": "没有路径", "paths": [], "commits": [],
                "clusters": [], "summary": "没有给路径。"}
    days = window_days(window)
    try:
        raw = _log(repo, rel, days, limit=max_commits + 1)
    except gitops.GitError as exc:
        # 不先单独跑 is_repo 探路：一次 git 调用 0.6s，能省就省
        return {"ok": False, "error": str(exc), "paths": rel, "commits": [],
                "clusters": [], "summary": "git 查询失败：%s" % exc}
    truncated = len(raw) > max_commits
    commits = raw[:max_commits]
    clusters = cluster_commits(commits)
    result = {
        "ok": True,
        "paths": rel,
        "window": "all" if days is None else str(days),
        "days": days,
        "commits": commits,
        "clusters": clusters,
        "count": len(commits),
        "cluster_count": len(clusters),
        "truncated": truncated,
        "empty_reason": "" if commits else _empty_reason(repo, rel, days),
    }
    result["summary"] = _summary(commits, clusters, rel, days, truncated,
                                 whole_window=_whole_in_window(commits, days, truncated))
    return result


def _tags(repo: str) -> list[dict]:
    """一次 for-each-ref 拿名字、日期和提交：省掉每个 tag 再 rev-list 一次。"""
    try:
        raw = _out(repo, ["for-each-ref", "--sort=-creatordate",
                          "--format=%(refname:short)" + _SEP + "%(creatordate:iso-strict)"
                          + _SEP + "%(objectname)", "refs/tags"])
    except gitops.GitError:
        return []
    tags = []
    for line in raw.splitlines():
        parts = line.split(_SEP)
        if len(parts) < 3 or not parts[0].strip():
            continue
        tags.append({"name": parts[0].strip(), "date": parts[1].strip(),
                     "sha": parts[2].strip()})
    return tags


def _version_commits(repo: str, limit: int = 20) -> list[dict]:
    """提交信息里带版本号的提交，新的在前。

    本项目事实：0.22.16 之后 130+ 个版本都没打 tag，但每个提交都以
    `0.22.148: ...` 开头，所以版本号是唯一可用的回滚点标记。
    一次调用返回多条，调用方自己挑「最新」和「上一个」。
    """
    args = ["log", "--no-merges", "--date=iso-strict",
            "--pretty=format:" + _FMT,
            "-n%d" % max(1, limit)]
    try:
        commits = _parse_log(_out(repo, args))
    except gitops.GitError:
        return []
    return [c for c in commits if c["version"]]


def _tree_files(repo: str, ref: str) -> set[str] | None:
    """某个 ref 的完整文件清单。一次 ls-tree 顶掉 N 次 cat-file。"""
    try:
        out = _out(repo, ["ls-tree", "-r", "--name-only", "-z", ref], timeout=60)
    except gitops.GitError:
        return None
    return {p for p in out.split("\x00") if p.strip()}


def _rollback(repo: str, rel: list[str], head_sha: str, tags: list[dict],
              versions: list[dict]) -> dict:
    """回滚点的计算本体。tags / versions 由调用方一次取好传进来。"""
    point = None
    kind = ""
    absent: list[str] = []

    # 用工作区判断路径是否存在，比 ls-tree 一次省 0.6s
    ghost = [p for p in rel if not os.path.exists(os.path.join(str(repo), p))]

    # 不能拿「最近的 tag」直接用：本仓库 v0.22.16 里连 factory/ 目录都没有，
    # 拿它当回滚点等于让人回滚到没有这批文件的世界。只校验最近一个 tag，
    # 不含就退到版本号——再往前找历史 tag 对「回滚到上一个稳定版本」没有意义。
    nearest_tag = None
    if tags and rel:
        tag = tags[0]
        files = _tree_files(repo, tag["name"])
        if files is not None:
            missing = [p for p in rel if p not in files]
            nearest_tag = {"tag": tag, "missing": missing}
            if not missing:
                point = {"name": tag["name"], "version": tag["name"].lstrip("vV"),
                         "date": tag["date"], "sha": tag.get("sha", "")}
                kind = "tag"

    # 稳定点是仓库级的版本，不是「碰过这些文件的最后一次提交」——
    # 后者只能告诉你这个文件上次改在哪，不是能整体回退的版本。
    latest_ver = versions[0] if versions else None
    prev_ver = next((c for c in versions if c["sha"] != head_sha), None)
    if point is None:
        if prev_ver:
            point = {"name": prev_ver["version"], "version": prev_ver["version"],
                     "sha": prev_ver["sha"], "date": prev_ver["date"],
                     "subject": prev_ver["subject"]}
            kind = "commit-message"
        elif nearest_tag:
            point = {"name": nearest_tag["tag"]["name"],
                     "version": nearest_tag["tag"]["name"].lstrip("vV"),
                     "date": nearest_tag["tag"]["date"],
                     "sha": nearest_tag["tag"].get("sha", "")}
            kind = "tag"
            absent = nearest_tag["missing"]

    lag = ""
    if point and kind == "tag" and latest_ver and latest_ver["sha"] != point.get("sha"):
        lag = "注意：tag 之后还有版本提交，最近一个是 %s — 说明 tag 没跟上发版" % latest_ver["version"]

    if point and point.get("sha") and rel and not absent:
        files = _tree_files(repo, point["sha"])
        if files is not None:
            absent = [p for p in rel if p not in files]

    behind = None
    if point and point.get("sha"):
        try:
            behind = int(_out(repo, ["rev-list", "--count", "%s..%s" % (point["sha"], head_sha)]))
        except (gitops.GitError, ValueError):
            behind = None

    if point and kind == "tag":
        summary = "上一个稳定版本：%s（打 tag 于 %s）" % (point["name"], (point.get("date") or "")[:10])
        if behind is not None:
            summary += "，距当前 %d 个提交" % behind
        summary += "。"
    elif point and tags:
        summary = ("没有包含这些文件的 tag（查了最近 %d 个），退到提交信息里的版本号：%s"
                   % (1 if tags else 0, point["version"]))
        if behind is not None:
            summary += "，距今 %d 个提交" % behind
        summary += "（依据是提交信息，不是 tag，可靠性弱一档）。"
    elif point:
        summary = "仓库没有 tag，退到提交信息里的版本号：%s" % point["version"]
        if behind is not None:
            summary += "，距今 %d 个提交" % behind
        summary += "（依据是提交信息，不是 tag，可靠性弱一档）。"
    else:
        summary = "找不到可作回滚点的 tag 或版本提交。"

    if ghost:
        summary += " 这些路径在 HEAD 里不存在（写错或已删除）：%s。" % "、".join(ghost[:3])
    if absent:
        summary += " 注意：%d 个文件在所选回滚点里还不存在（%s），说明那个点早于文件创建。" % (
            len(absent), "、".join(absent[:3]))
    if lag:
        summary += " " + lag + "。"

    return {
        "ok": True,
        "head": head_sha,
        "kind": kind,
        "point": point,
        "lag": lag,
        "latest_version": (latest_ver or {}).get("version", ""),
        "behind": behind,
        "absent_in_point": absent,
        "ghost_paths": ghost,
        "tags_total": len(tags),
        "paths": rel,
        "summary": summary,
    }


def rollback_point(repo: str, paths, head: str = "HEAD") -> dict:
    """事故时用：上一个稳定版本在哪，这批文件在那个版本里是什么状态。"""
    rel = normalize_paths(paths)
    try:
        if not gitops.is_repo(repo):
            return {"ok": False, "error": "不是 git 仓库", "summary": "目标目录不是 git 仓库。"}
        head_sha = gitops.head_sha(repo, head)
    except gitops.GitError as exc:
        return {"ok": False, "error": str(exc), "summary": "git 查询失败：%s" % exc}
    return _rollback(repo, rel, head_sha, _tags(repo), _version_commits(repo))


# ---- 进程内短缓存 ----
# 门禁卡和会话往往在同一分钟内问同一批文件。缓存只为省掉重复的 git 遍历，
# 不是持久索引：HEAD 一变键就变，最多留 CACHE_TTL 秒。
_CACHE: dict[tuple, tuple[float, dict]] = {}
_CACHE_TTL = 120.0


def clear_cache() -> None:
    _CACHE.clear()


def timeline(repo: str, paths, window: str | int | None = 30, head: str = "HEAD") -> dict:
    """两条必答项一次算完：合并前看历史，事故时看回滚点。

    合并成一个入口是为了少跑 git：这台机器上每次 git 进程约 0.6s，
    带 pathspec 的历史遍历在 300 提交的库上还要 5s，入口分裂就会翻倍。
    """
    import time as _time

    rel = normalize_paths(paths)
    if not rel:
        return {"ok": False, "error": "没有路径", "history": {}, "rollback": {},
                "text": "没有给路径。"}
    try:
        head_sha = gitops.head_sha(repo, head)
    except gitops.GitError as exc:
        return {"ok": False, "error": str(exc), "history": {}, "rollback": {},
                "text": "不是 git 仓库或 git 查询失败：%s" % exc}

    days = window_days(window)
    key = (os.path.normcase(os.path.abspath(str(repo))), head_sha,
           tuple(rel), days)
    now = _time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]

    hist = file_history(repo, rel, window=window)
    roll = _rollback(repo, rel, head_sha, _tags(repo), _version_commits(repo))
    result = {
        "ok": True,
        "paths": rel,
        "window": hist.get("window"),
        "history": hist,
        "rollback": roll,
        "text": render_text(hist, roll),
    }
    _CACHE[key] = (now, result)
    return result


def render_text(history: dict, rollback: dict | None = None) -> str:
    """会话与页面共用的一段文本。第一行必须是判断句，列表只在需要时给。"""
    lines = [history.get("summary") or ""]
    if history.get("empty_reason"):
        lines.append("原因：" + history["empty_reason"])
    clusters = history.get("clusters") or []
    shown = 0
    for cluster in clusters:
        if shown >= 3:
            break
        shown += 1
        head = cluster["subjects"][0] if cluster["subjects"] else ""
        extra = " 等 %d 次" % cluster["count"] if cluster["count"] > 1 else ""
        lines.append("- %s ~ %s ｜ %s%s ｜ 触及 %d 个文件" % (
            (cluster["from"] or "")[:10], (cluster["to"] or "")[:10],
            head[:60], extra, cluster["file_count"]))
    if len(clusters) > shown:
        lines.append("- 其余 %d 簇略（切窗口或看完整列表）" % (len(clusters) - shown))
    if rollback:
        lines.append(rollback.get("summary") or "")
    return "\n".join(line for line in lines if line)

