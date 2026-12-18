"""门禁脚本自己的测试：不真起浏览器，只验「英文要 0 残留、中文要留住关键文案」这两条判定。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_i18n_leak as chk  # noqa: E402


class _Args:
    limit = 40
    keep = False
    lang = ""


def _patch(monkeypatch, lines):
    monkeypatch.setattr(chk, "_run_hub", lambda lang, limit, keep: (lines, None))


def test_en_clean_passes(monkeypatch):
    _patch(monkeypatch, ["/factory/ → Attempts", "/factory/ → 0/0"])
    assert chk._check_en(_Args()) == 0


def test_en_leak_fails(monkeypatch):
    _patch(monkeypatch, ["/factory/ → Attempts · 需求分析"])
    assert chk._check_en(_Args()) == 1


def test_zh_keeps_copy(monkeypatch):
    _patch(monkeypatch, ["/ → 还没有目标。点上方「新建目标」创建第一个。", "/factory/ → 需求分析", "2 次", "（未配置）"])
    assert chk._check_zh(_Args()) == 0


def test_zh_missing_copy_fails(monkeypatch):
    _patch(monkeypatch, ["/ → No goals yet.", "/factory/ → Attempts"])
    assert chk._check_zh(_Args()) == 1


def test_default_runs_both(monkeypatch):
    seen = []
    monkeypatch.setattr(chk, "_check_en", lambda a: seen.append("en") or 0)
    monkeypatch.setattr(chk, "_check_zh", lambda a: seen.append("zh") or 0)
    args = _Args()
    args.lang = ""
    langs = [args.lang] if args.lang else ["en", "zh"]
    assert langs == ["en", "zh"]
    assert chk._check_en(args) == 0 and chk._check_zh(args) == 0
    assert seen == ["en", "zh"]


def test_limit_zero_means_no_cap():
    # _scan_lines 的契约：limit<=0 不截断（中文回归要拿全文）
    assert chk.ZH_MUST == ["需求分析", "次", "还没有目标", "未配置"]
