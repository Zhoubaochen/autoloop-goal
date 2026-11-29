#!/usr/bin/env bash
# 社区版 · 一键安装（Linux / 麒麟 / macOS）
#   ./scripts/install.sh
#   ./scripts/install.sh --offline --wheels ./wheels
#
# 做的事：建 .venv -> 装 Flask -> 初始化数据目录 -> 启动
set -eu

HERE="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="${AGENT_AUTOLOOP_HOME:-$HOME/.agent-autoloop}"
PORT="${PORT:-4177}"
OFFLINE=0
WHEELS="$HERE/wheels"
START=1
PYTHON_BIN="${PYTHON:-python3}"

while [ $# -gt 0 ]; do
  case "$1" in
    --home) HOME_DIR="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --offline) OFFLINE=1; shift ;;
    --wheels) WHEELS="$2"; shift 2 ;;
    --no-start) START=0; shift ;;
    -h|--help)
      sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "未知参数：$1"; exit 1 ;;
  esac
done

cd "$HERE"
echo "== agent-autoloop 社区版安装 =="
echo "项目目录：$HERE"
echo "数据目录：$HOME_DIR"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "找不到 $PYTHON_BIN，请先安装 Python 3.8+" >&2
  exit 1
fi

if [ ! -x "$HERE/.venv/bin/python" ]; then
  echo "创建虚拟环境 .venv …"
  "$PYTHON_BIN" -m venv "$HERE/.venv"
fi
VENV_PY="$HERE/.venv/bin/python"

echo "安装依赖 …"
if [ "$OFFLINE" = "1" ]; then
  if [ ! -d "$WHEELS" ]; then
    echo "离线模式需要 wheels 目录：$WHEELS" >&2
    exit 1
  fi
  "$VENV_PY" -m pip install --no-index --find-links "$WHEELS" -r "$HERE/requirements.txt"
else
  "$VENV_PY" -m pip install -r "$HERE/requirements.txt"
fi

BOOT_ARGS=(--home "$HOME_DIR" --port "$PORT")
"$VENV_PY" "$HERE/scripts/bootstrap_home.py" "${BOOT_ARGS[@]}"

mkdir -p "$HOME_DIR"
cat > "$HERE/.install.env" <<EOF
export AGENT_AUTOLOOP_HOME="$HOME_DIR"
EOF
echo "已写 $HERE/.install.env（source 后所有命令都用这个数据目录）"

if [ "$START" = "0" ]; then
  echo "已跳过启动。手动启动：AGENT_AUTOLOOP_HOME=$HOME_DIR ./autoloop.sh start"
  exit 0
fi

AGENT_AUTOLOOP_HOME="$HOME_DIR" "$HERE/autoloop.sh" start
echo ""
echo "安装完成。"
echo "  管理页：http://127.0.0.1:$PORT/admin"
echo "  目标页：http://127.0.0.1:$PORT/v3/"
echo "  数据目录：$HOME_DIR"
echo "  主口令：见上方「主口令（只显示这一次）」；忘了重跑 python -m autoloop key token"
echo "  备份：$VENV_PY -m autoloop.cli backup create"
