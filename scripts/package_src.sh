#!/usr/bin/env bash
# 打「运行必需」发布包。白名单模式：只拷运行真正需要的东西，不靠排除规则猜。
#
# 为什么改成白名单（2026-12-28）：之前用排除式，两次翻车——
#   1) `--exclude '/knowledge'` 一开始写成 `knowledge`，把 autoloop/factory/knowledge/ 代码包一起排掉，解压即 ImportError；
#   2) 排得再细也总有漏的：tests、docs、examples、tools、deploy、CHANGELOG、README 一路被带进包。
# 白名单的好处是「没写进去的就不会进去」，不需要每次审核排除清单。
#
# 白名单里的每一项都有运行依据，不要随手加：
#   autoloop/      主程序（含 templates、factory、knowledge 检索代码）
#   connectors/    connectors.py 里 BUILTIN_DIR = <repo>/connectors，内置连接器就从这加载
#   skills/        随包模板 skill（首次装 home 时拷进工作目录）
#   bin/           agent-autoloop、agent-autoloop.cmd 两个 CLI 入口
#   scripts/       只留安装/升级链上的 5 个文件
#   顶层           autoloop.ps1/.bat/.sh、requirements.txt、VERSION、LICENSE
set -euo pipefail

ROOT=${1:-$(cd "$(dirname "$0")/.." && pwd)}
OUT=${2:-$ROOT}
VER=$(tr -d '[:space:]' < "$ROOT/VERSION")
NAME="autoloop-goal-$VER"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
DEST="$TMP/$NAME"
mkdir -p "$DEST"

DIRS=(autoloop connectors skills)
FILES=(autoloop.ps1 autoloop.bat autoloop.sh requirements.txt VERSION LICENSE)
BIN_FILES=(agent-autoloop agent-autoloop.cmd)
SCRIPT_FILES=(install.ps1 install.sh upgrade.ps1 upgrade.sh bootstrap_home.py)

for d in "${DIRS[@]}"; do
  [ -d "$ROOT/$d" ] || continue
  mkdir -p "$DEST/$d"
  rsync -a "$ROOT/$d/" "$DEST/$d/" \
    --exclude __pycache__ --exclude .pytest_cache --exclude '*.pyc'
done
for f in "${FILES[@]}"; do
  [ -f "$ROOT/$f" ] && cp -p "$ROOT/$f" "$DEST/$f"
done
if [ -d "$ROOT/bin" ]; then
  mkdir -p "$DEST/bin"
  for f in "${BIN_FILES[@]}"; do [ -f "$ROOT/bin/$f" ] && cp -p "$ROOT/bin/$f" "$DEST/bin/$f"; done
fi
if [ -d "$ROOT/scripts" ]; then
  mkdir -p "$DEST/scripts"
  for f in "${SCRIPT_FILES[@]}"; do [ -f "$ROOT/scripts/$f" ] && cp -p "$ROOT/scripts/$f" "$DEST/scripts/$f"; done
fi

# 门禁一：必需项缺一个，包就是残的，直接失败，不发“看起来能跑”的包
missing=()
for must in autoloop/__init__.py autoloop/__main__.py autoloop/templates/chat.html \
            autoloop/factory/kb.py autoloop/factory/knowledge/retrieve.py \
            autoloop/factory/knowledge/index.py autoloop/factory/knowledge/terms.py \
            connectors skills/autoloop/SKILL.md \
            autoloop.ps1 autoloop.bat requirements.txt VERSION \
            bin/agent-autoloop.cmd scripts/install.ps1 scripts/bootstrap_home.py; do
  [ -e "$DEST/$must" ] || missing+=("$must")
done
grep -q "__version__ = \"$VER\"" "$DEST/autoloop/__init__.py" || missing+=("__init__.py 版本号不是 $VER")

# 门禁二：这些一律不该进包（白名单理论上不会有，留着防手滑往 DIRS 里加东西）
leaked=()
for bad in tests docs examples tools deploy knowledge CHANGELOG.md README.md README.en.md \
           AGENTS.md RELEASE.md defects.csv verify_check.py verify_reading.py \
           scripts/check.py scripts/make_fixtures.py scripts/package_src.sh; do
  [ -e "$DEST/$bad" ] && leaked+=("$bad")
done

if [ ${#missing[@]} -gt 0 ] || [ ${#leaked[@]} -gt 0 ]; then
  [ ${#missing[@]} -gt 0 ] && echo "缺少：${missing[*]}" >&2
  [ ${#leaked[@]} -gt 0 ] && echo "混进了不该有的：${leaked[*]}" >&2
  echo "打包校验没过。" >&2
  exit 1
fi

rm -f "$OUT/$NAME.zip"
(cd "$TMP" && zip -qr "$OUT/$NAME.zip" "$NAME")
echo "$OUT/$NAME.zip（$(unzip -l "$OUT/$NAME.zip" | tail -1 | awk '{print $2}') 项，$(du -h "$OUT/$NAME.zip" | cut -f1)）"
