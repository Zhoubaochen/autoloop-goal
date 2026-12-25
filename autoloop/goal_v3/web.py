"""目标 v3 的 Flask 蓝图；只做 HTTP 装配，存储和执行逻辑在 service/store。"""

from __future__ import annotations

from pathlib import Path

from flask import Blueprint, current_app, jsonify, make_response, render_template, request

from autoloop import __version__
from autoloop import i18n
from autoloop.config import home_dir
from autoloop.security import role_allows

from .service import GoalV3Service

bp = Blueprint("goal_v3", __name__, url_prefix="/v3")


def _svc() -> GoalV3Service:
    key = "goal_v3_service"
    if key in current_app.extensions:
        return current_app.extensions[key]
    source = current_app.extensions.get("al_source")
    cfg = getattr(source, "config", None)
    agent_name = cfg.default_agent() if cfg else ""
    agents = getattr(cfg, "agents", {}) if cfg else {}
    agent_cfg = dict(agents.get(agent_name) or {}) if agent_name else {}
    timeout = int(agent_cfg.get("timeout") or 3600)
    root = Path(current_app.config.get("GOAL_V3_HOME") or (home_dir() / "goal_v3"))
    svc = GoalV3Service(root, agent_cfg=agent_cfg, agent_name=agent_name, timeout=timeout,
                        auto_archive=bool(getattr(cfg, "auto_archive", False)),
                        auto_archive_dirs=list(getattr(cfg, "auto_archive_dirs", []) or []),
                        python_venv=str(getattr(cfg, "python_venv", "") or ""),
                        check_timeout=int(getattr(cfg, "check_timeout", 300) or 300))
    current_app.extensions[key] = svc
    return svc


def _role() -> str:
    return str(request.environ.get("al_role") or "admin")


def _deny():
    return jsonify({"ok": False, "error": "当前角色没有这个操作权限"}), 403


def _error(exc: Exception):
    if isinstance(exc, KeyError):
        return jsonify({"ok": False, "error": "目标不存在"}), 404
    return jsonify({"ok": False, "error": str(exc)}), 400


@bp.before_request
def _guard_v3():
    role = _role()
    if request.path in {"/v3", "/v3/"}:
        if role not in ("admin", "operator", "reviewer", "viewer"):
            return _deny()
        return None
    if request.path.startswith("/v3/api/") or request.path == "/v3/api":
        if not role_allows(role, request.method, request.path):
            return _deny()
    return None


@bp.get("/")
def page():
    resp = make_response(render_template("goal_v3.html",
                                         default_cwd=str(Path.cwd()),
                                         current_role=_role(),
                                         version=__version__,
                                         ui_lang=i18n.get_language()))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@bp.get("/api/templates")
def api_templates():
    from autoloop import goal_templates
    return jsonify({"ok": True, "templates": goal_templates.listing()})


@bp.get("/api/dirs")
def api_dirs():
    """给工作目录选择器用：只读列目录，不读文件内容。"""
    raw = str(request.args.get("path") or "").strip()
    p = Path(raw).expanduser() if raw else Path.cwd()
    try:
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        else:
            p = p.resolve()
        if not p.is_dir():
            return jsonify({"ok": False, "error": "目录不存在或不是目录"}), 400
        dirs = []
        for child in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            try:
                if child.is_dir():
                    dirs.append({"name": child.name, "path": str(child)})
            except OSError:
                continue
        return jsonify({
            "ok": True, "path": str(p),
            "parent": str(p.parent) if p.parent != p else "",
            "dirs": dirs,
        })
    except (OSError, RuntimeError) as exc:
        return jsonify({"ok": False, "error": f"读取目录失败：{exc}"}), 400


@bp.get("/api/goals")
def api_list():
    return jsonify({"ok": True, "goals": _svc().list()})


@bp.post("/api/goals")
def api_create():
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().create(body)
    except Exception as exc:  # noqa: BLE001 - HTTP 边界统一转成 400/404
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.get("/api/goals/<goal_id>")
def api_get(goal_id: str):
    try:
        payload = _svc().get(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.get("/api/goals/<goal_id>/ledger")
def api_ledger(goal_id: str):
    try:
        payload = _svc().ledger(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/ledger")
def api_ledger_add(goal_id: str):
    body = request.get_json(silent=True) or {}
    try:
        entry = _svc().ledger_add(goal_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "entry": entry})


@bp.patch("/api/goals/<goal_id>/ledger/<entry_id>")
def api_ledger_patch(goal_id: str, entry_id: str):
    body = request.get_json(silent=True) or {}
    try:
        entry = _svc().ledger_patch(goal_id, entry_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "entry": entry})


@bp.delete("/api/goals/<goal_id>/ledger/<entry_id>")
def api_ledger_remove(goal_id: str, entry_id: str):
    try:
        _svc().ledger_remove(goal_id, entry_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True})


@bp.get("/api/goals/<goal_id>/okr")
def api_okr(goal_id: str):
    try:
        model = _svc().okr(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "okr": model})


@bp.post("/api/goals/<goal_id>/okr")
def api_okr_save(goal_id: str):
    try:
        model = _svc().okr(goal_id, save=True)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "okr": model})


@bp.get("/api/goals/<goal_id>/okr/<name>")
def api_okr_file(goal_id: str, name: str):
    try:
        path = _svc().okr_file(goal_id, name)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    body = path.read_text(encoding="utf-8")
    resp = make_response(body)
    resp.headers["Content-Type"] = (
        "text/markdown; charset=utf-8" if name.endswith(".md")
        else "text/csv; charset=utf-8"
    )
    resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return resp


@bp.get("/api/goals/<goal_id>/runs")
def api_runs(goal_id: str):
    try:
        runs = _svc().runs(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "runs": runs})


@bp.post("/api/goals/<goal_id>/copy")
def api_copy(goal_id: str):
    try:
        payload = _svc().copy(goal_id, request.get_json(silent=True) or {})
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.delete("/api/goals/<goal_id>")
def api_delete(goal_id: str):
    try:
        payload = _svc().delete(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.put("/api/goals/<goal_id>")
def api_save(goal_id: str):
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().save(goal_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/run")
def api_run(goal_id: str):
    try:
        payload = _svc().start_run(goal_id, request.get_json(silent=True) or {})
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/verify")
def api_verify(goal_id: str):
    try:
        payload = _svc().start_verify(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/review")
def api_review(goal_id: str):
    try:
        payload = _svc().start_review(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/approve")
def api_approve(goal_id: str):
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().approve(goal_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/reject")
def api_reject(goal_id: str):
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().reject(goal_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **payload})


@bp.post("/api/goals/<goal_id>/okr/draft")
def api_okr_draft(goal_id: str):
    try:
        job = _svc().start_okr_draft(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.get("/api/goals/<goal_id>/okr/draft/<job_id>")
def api_okr_draft_status(goal_id: str, job_id: str):
    try:
        job = _svc().get_draft(job_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.post("/api/goals/<goal_id>/okr/apply")
def api_okr_apply(goal_id: str):
    body = request.get_json(silent=True) or {}
    try:
        result = _svc().apply_okr_draft(goal_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **result})


@bp.post("/api/goals/<goal_id>/ledger/draft")
def api_ledger_draft(goal_id: str):
    try:
        job = _svc().start_ledger_draft(goal_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.get("/api/goals/<goal_id>/ledger/draft/<job_id>")
def api_ledger_draft_status(goal_id: str, job_id: str):
    try:
        job = _svc().get_draft(job_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.post("/api/acceptance/generate")
def api_generate_check():
    body = request.get_json(silent=True) or {}
    try:
        job = _svc().start_check_generation(body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.get("/api/acceptance/generate/<job_id>")
def api_generate_check_status(job_id: str):
    try:
        job = _svc().get_check_generation(job_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.post("/api/acceptance/script")
def api_create_check_script():
    body = request.get_json(silent=True) or {}
    try:
        result = _svc().create_check_script(body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, **result})


@bp.post("/api/acceptance/test")
def api_test_check():
    body = request.get_json(silent=True) or {}
    try:
        result = _svc().test_check(body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "result": result})


@bp.post("/api/goals/<goal_id>/checks/<check_id>/data-source")
def api_check_data_source(goal_id: str, check_id: str):
    """给指标选数据源（事项台账），或解除。台账与目标是引用关系，改这里不碰表。"""
    body = request.get_json(silent=True) or {}
    try:
        payload = _svc().set_check_source(goal_id, check_id, body)
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc) or "目标不存在"}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify(payload)


@bp.get("/api/goals/<goal_id>/checks/<check_id>/source")
def api_check_source(goal_id: str, check_id: str):
    """检查点的命令/脚本内容：只读。页面没有任何写入入口，改内容走 Agent。"""
    try:
        payload = _svc().check_source(goal_id, check_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify(payload)


@bp.post("/api/goals/<goal_id>/checks/<check_id>/agent-edit")
def api_check_agent_edit(goal_id: str, check_id: str):
    body = request.get_json(silent=True) or {}
    try:
        job = _svc().start_script_edit(goal_id, check_id, body)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})


@bp.get("/api/goals/<goal_id>/checks/<check_id>/agent-edit/<job_id>")
def api_check_agent_edit_status(goal_id: str, check_id: str, job_id: str):
    try:
        job = _svc().get_script_edit(job_id)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return jsonify({"ok": True, "job": job})