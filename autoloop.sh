#!/usr/bin/env bash
# agent-autoloop 启停脚本（Linux / 麒麟）
#
#   ./autoloop.sh start     后台启动，日志写到 ~/.agent-autoloop/hub.log
#   ./autoloop.sh stop      停止（先 TERM，10 秒不退再 KILL）
#   ./autoloop.sh restart   重启
#   ./autoloop.sh status    看状态（进程 + 健康检查）
#   ./autoloop.sh logs      跟日志
#   ./autoloop.sh run       前台运行（调试用，Ctrl+C 退出）
#
# 环境变量：
#   AGENT_AUTOLOOP_HOME   数据目录（默认 ~/.agent-autoloop）
#   PYTHON                用哪个 python（默认 python3）
#
# 不需要 sudo，不需要事先给 bin/agent-autoloop 加执行权限。

set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-python3}"
if [ -z "${PYTHON:-}" ] && [ -x "$HERE/.venv/bin/python" ]; then
  PY="$HERE/.venv/bin/python"
fi
HOME_DIR="${AGENT_AUTOLOOP_HOME:-$HOME/.agent-autoloop}"
STATE_DIR="$HOME_DIR/state"
# 服务自己写 state/pid；hub.pid 是旧脚本留下的名字，两个都认、都清
PID_FILE="$STATE_DIR/pid"
LEGACY_PID_FILE="$STATE_DIR/hub.pid"
LOG_FILE="$HOME_DIR/hub.log"

cd "$HERE" || { echo "进不了项目目录: $HERE"; exit 1; }

if ! command -v "$PY" >/dev/null 2>&1; then
  echo "找不到 $PY，请先安装 Python 3.8+，或用 PYTHON=/usr/bin/python3 ./autoloop.sh start"
  exit 1
fi

port_of() {
  "$PY" - "$HOME_DIR" <<'PY'
import json, os, sys
home = sys.argv[1]
try:
    with open(os.path.join(home, "config.json"), encoding="utf-8") as f:
        d = json.load(f)
except Exception:
    d = {}
print(int((d.get("hub") or {}).get("port") or 4177))
PY
}
PORT="$(port_of)"
URL="http://127.0.0.1:$PORT"

health() {
  "$PY" - "$PORT" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:%s/v1/health" % sys.argv[1], timeout=2) as r:
        r.read()
    print("ok")
except Exception:
    print("down")
PY
}

# 端口上正在 LISTEN 的 pid。源码目录替换后 pid 文件可能没了，但端口还被旧进程占着，
# 这时必须靠端口反查，不能只看 pid 文件。
port_pids() {
  if command -v ss >/dev/null 2>&1; then
    ss -ltnp "sport = :$PORT" 2>/dev/null \
      | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null \
      | awk 'NR > 1 {print $2}' | sort -u
  elif command -v fuser >/dev/null 2>&1; then
    fuser -n tcp "$PORT" 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+$' | sort -u
  fi
}

is_our_pid() {
  local pid="$1"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  local cmd=""
  if [ -r "/proc/$pid/cmdline" ]; then
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline")"
  elif command -v ps >/dev/null 2>&1; then
    cmd="$(ps -p "$pid" -o command= 2>/dev/null)"
  fi
  printf '%s' "$cmd" | grep -q "autoloop"
}

read_pid_file() {
  local f="$1" pid
  [ -f "$f" ] || return 0
  pid="$(tr -dc '0-9' < "$f")"
  [ -n "$pid" ] && printf '%s\n' "$pid"
}

# 所有可能属于本服务的 pid：两个 pid 文件 + 端口监听者；命令行为空或没权限时保留 pid 文件候选
our_pids() {
  {
    read_pid_file "$PID_FILE"
    read_pid_file "$LEGACY_PID_FILE"
    port_pids
  } | sort -u | while read -r pid; do
    [ -n "$pid" ] || continue
    if [ -r "/proc/$pid/cmdline" ] || command -v ps >/dev/null 2>&1; then
      is_our_pid "$pid" && printf '%s\n' "$pid"
    else
      printf '%s\n' "$pid"
    fi
  done
}

running_pid() {
  local pid
  pid="$(our_pids | head -n 1)"
  [ -n "$pid" ] || return 1
  echo "$pid"
}

start() {
  local pid
  if pid="$(running_pid)"; then
    echo "已在运行（pid=$pid，端口 $PORT）"
    return 0
  fi
  if [ "$(health)" = "ok" ]; then
    echo "端口 $PORT 上已经有服务在跑（不是本脚本启的），先 ./autoloop.sh stop 或换端口"
    return 1
  fi
  mkdir -p "$STATE_DIR" || return 1
  echo "启动中…… 数据目录 $HOME_DIR，端口 $PORT"
  nohup "$PY" -m autoloop.cli up >>"$LOG_FILE" 2>&1 &
  echo $! > "$PID_FILE"
  cp -f "$PID_FILE" "$LEGACY_PID_FILE" 2>/dev/null || true
  local i=0
  while [ "$i" -lt 20 ]; do
    if [ "$(health)" = "ok" ]; then
      echo "已启动（pid=$(cat "$PID_FILE")）"
      echo "管理页面 $URL/"
      return 0
    fi
    # 进程已经退出了就别傻等
    if ! kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
      break
    fi
    sleep 0.5
    i=$((i + 1))
  done
  echo "启动失败。最后 15 行日志（$LOG_FILE）："
  tail -15 "$LOG_FILE" 2>/dev/null
  rm -f "$PID_FILE"
  return 1
}

stop() {
  local pids pid
  pids="$(our_pids)"
  if [ -z "$pids" ]; then
    if [ "$(health)" = "ok" ]; then
      echo "端口 $PORT 有服务在跑，但找不到可确认的 autoloop 进程；"
      echo "用 ss -ltnp | grep :$PORT 找到 pid 后手动 kill，避免误杀别的程序"
      return 1
    fi
    echo "没在运行"
    rm -f "$PID_FILE" "$LEGACY_PID_FILE"
    return 0
  fi
  echo "停止中（pid=$(echo "$pids" | tr '\n' ' ')）……"
  for pid in $pids; do
    kill "$pid" 2>/dev/null || true
  done
  local i=0
  while [ "$i" -lt 20 ]; do
    local alive=0
    for pid in $pids; do
      kill -0 "$pid" 2>/dev/null && alive=1
    done
    [ "$alive" -eq 0 ] && break
    sleep 0.5
    i=$((i + 1))
  done
  for pid in $pids; do
    if kill -0 "$pid" 2>/dev/null; then
      echo "pid=$pid 10 秒还没退出，强制结束"
      kill -9 "$pid" 2>/dev/null || true
    fi
  done
  # 再等端口释放；有的进程会留子进程继续占端口
  i=0
  while [ "$i" -lt 10 ]; do
    [ "$(health)" = "down" ] && break
    sleep 0.5
    i=$((i + 1))
  done
  if [ "$(health)" = "ok" ]; then
    echo "旧进程还占着端口 $PORT，重启中止；用 ss -ltnp | grep :$PORT 查残留 pid"
    return 1
  fi
  rm -f "$PID_FILE" "$LEGACY_PID_FILE"
  echo "已停止"
  return 0
}

status() {
  local pid
  if pid="$(running_pid)"; then
    if [ "$(health)" = "ok" ]; then
      echo "运行中 pid=$pid 端口 $PORT 健康检查正常"
      echo "管理页面 $URL/"
    else
      echo "进程在（pid=$pid）但端口 $PORT 没响应，可能还在启动或卡住了"
      echo "看日志: tail -20 $LOG_FILE"
      return 1
    fi
    return 0
  fi
  if [ "$(health)" = "ok" ]; then
    echo "端口 $PORT 有服务在跑，但不是本脚本记的 pid（可能是别的启动方式）"
    return 0
  fi
  echo "没在运行"
  return 1
}

case "${1:-}" in
  start)   start ;;
  stop)    stop ;;
  restart) stop || exit 1; start ;;
  status)  status ;;
  logs)    tail -n 50 -f "$LOG_FILE" ;;
  run)     exec "$PY" -m autoloop.cli up ;;
  *)
    echo "用法: $0 {start|stop|restart|status|logs|run}"
    exit 2 ;;
esac
