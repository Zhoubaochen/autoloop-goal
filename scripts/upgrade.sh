#!/usr/bin/env bash
# 社区版 · 升级（Linux / macOS）
#   ./scripts/upgrade.sh /path/to/agent-autoloop-offline-v0.20.0.tar.gz
# 流程：停服务 -> 整机备份 -> 代码快照 -> 替换代码 -> 装依赖 -> 启动 -> 健康检查；失败回滚代码
set -eu

ZIP="${1:-}"
if [ -z "$ZIP" ]; then echo "用法：$0 <发布包.zip|.tar.gz> [--no-start] [--skip-backup]"; exit 1; fi
shift
HOME_DIR="${AGENT_AUTOLOOP_HOME:-$HOME/.agent-autoloop}"
NO_START=0
SKIP_BACKUP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) NO_START=1; shift ;;
    --skip-backup) SKIP_BACKUP=1; shift ;;
    *) echo "未知参数：$1"; exit 1 ;;
  esac
done

HERE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$HERE"
STAMP="$(date +%Y%m%d-%H%M%S)"
TMP="$(mktemp -d)"
CODE_BACKUP="$HOME_DIR/code-backup-$STAMP"
mkdir -p "$CODE_BACKUP"
export AGENT_AUTOLOOP_HOME="$HOME_DIR"

VENV_PY="$HERE/.venv/bin/python"
[ -x "$VENV_PY" ] || VENV_PY="$(command -v python3)"

echo "== 升级 agent-autoloop =="
"$HERE/autoloop.sh" stop || true

if [ "$SKIP_BACKUP" = "0" ]; then
  echo "生成整机备份 …"
  "$VENV_PY" -m autoloop.cli backup create
fi

echo "解包 …"
case "$ZIP" in
  *.zip) unzip -q "$ZIP" -d "$TMP" ;;
  *) tar -xzf "$ZIP" -C "$TMP" ;;
esac
if [ -d "$TMP/autoloop" ]; then
  SRC="$TMP"
else
  SRC="$(find "$TMP" -mindepth 1 -maxdepth 2 -type d -name autoloop | head -n1)"
  SRC="${SRC%/autoloop}"
fi
[ -n "$SRC" ] && [ -d "$SRC/autoloop" ] || { echo "压缩包里找不到 autoloop/，不是有效发布包"; exit 1; }

ITEMS="autoloop bin scripts skills examples docs AGENTS.md README.md CHANGELOG.md VERSION requirements.txt autoloop.sh autoloop.ps1 autoloop.bat"
for it in $ITEMS; do
  [ -e "$HERE/$it" ] && cp -a "$HERE/$it" "$CODE_BACKUP/" || true
done

install_code() {
  for it in $ITEMS; do
    src="$1/$it"
    [ -e "$src" ] || continue
    rm -rf "$HERE/$it"
    cp -a "$src" "$HERE/$it"
  done
}
install_code "$SRC"

echo "更新依赖 …"
PIP_FLAGS=""
if [ -d "$SRC/wheels" ]; then PIP_FLAGS="--no-index --find-links $SRC/wheels"; fi
if ! "$VENV_PY" -m pip install $PIP_FLAGS -r "$HERE/requirements.txt"; then
  echo "依赖安装失败，回滚代码 …"
  install_code "$CODE_BACKUP"
  exit 1
fi

if [ "$NO_START" = "1" ]; then echo "已跳过启动"; exit 0; fi

if ! "$HERE/autoloop.sh" start; then
  echo "启动失败，回滚代码 …"
  "$HERE/autoloop.sh" stop || true
  install_code "$CODE_BACKUP"
  "$HERE/autoloop.sh" start
  exit 1
fi

PORT="$("$VENV_PY" - "$HOME_DIR" <<'PY'
import json, sys
try:
    print(int((json.load(open(sys.argv[1] + "/config.json", encoding="utf-8")).get("hub") or {}).get("port") or 4177))
except Exception:
    print(4177)
PY
)"
if ! "$VENV_PY" - "$PORT" <<'PY'
import sys, urllib.request
with urllib.request.urlopen("http://127.0.0.1:%s/v1/health" % sys.argv[1], timeout=5) as r:
    assert r.status == 200
PY
then
  echo "健康检查失败，回滚代码 …"
  "$HERE/autoloop.sh" stop || true
  install_code "$CODE_BACKUP"
  "$HERE/autoloop.sh" start
  exit 1
fi

echo "升级完成：http://127.0.0.1:$PORT/v3/"
echo "代码快照：$CODE_BACKUP"
