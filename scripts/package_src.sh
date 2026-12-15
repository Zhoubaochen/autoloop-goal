#!/usr/bin/env bash
# 打干净源码包，并核对包内确实带着 __init__.py / __main__.py。
#
# 之前用 `--exclude '_*.py'` 过滤临时脚本，把 `__init__.py`、`__main__.py` 一起排掉了，
# 装出来的包 `python -m autoloop` 直接报 “No module named autoloop.__main__”。
# 所以这里先 --include 双下划线文件，再排单下划线临时脚本，最后强制校验。
set -euo pipefail

ROOT=${1:-$(cd "$(dirname "$0")/.." && pwd)}
OUT=${2:-$ROOT}
VER=$(tr -d '[:space:]' < "$ROOT/VERSION")
NAME="autoloop-goal-$VER-src"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

rsync -a "$ROOT/" "$TMP/$NAME/" \
  --include='__*.py' --exclude='_*.py' \
  --exclude .venv --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  --exclude design-audit --exclude state --exclude logs --exclude backups --exclude docs \
  --exclude '*.pyc' --exclude '*.zip' --exclude '*.png' --exclude '*.jpg' \
  --exclude '*.jpeg' --exclude '*.gif' --exclude '*.mp4' --exclude '*.webp' --exclude '*.log'
rm -f "$TMP/$NAME/.git"

# 硬校验：缺一个就往包里塞一个“能跑”的假象，比直接失败更糟
for must in autoloop/__init__.py autoloop/__main__.py VERSION; do
  test -e "$TMP/$NAME/$must" || { echo "包内缺少 $must，先修打包规则" >&2; exit 1; }
done
grep -q "__version__ = \"$VER\"" "$TMP/$NAME/autoloop/__init__.py" \
  || { echo "__init__.py 里的版本号不是 $VER" >&2; exit 1; }

(cd "$TMP" && zip -qr "$OUT/$NAME.zip" "$NAME")
echo "$OUT/$NAME.zip"
unzip -l "$OUT/$NAME.zip" | tail -2
