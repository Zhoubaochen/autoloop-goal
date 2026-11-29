#!/usr/bin/env bash
# 启停脚本冒烟：start / status / 重复 start / restart / stop / 幂等 stop。
# 用独立的数据目录和独立端口，不碰用户正在跑的服务。
# 运行： bash tests/smoke_script.sh
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
PORT=4205
export AGENT_AUTOLOOP_HOME="$WORK/home"
mkdir -p "$AGENT_AUTOLOOP_HOME"
cat > "$AGENT_AUTOLOOP_HOME/config.json" <<EOF
{"agents":{"a":{"use":"command","command":["/bin/echo","{prompt}"],"timeout":20}},
 "hub":{"port":$PORT},"notify":[]}
EOF
echo '{"rules":[]}' > "$AGENT_AUTOLOOP_HOME/rules.json"

SH="$ROOT/autoloop.sh"
fail() { echo "FAIL: $1"; cleanup; exit 1; }
cleanup() {
  AGENT_AUTOLOOP_HOME="$AGENT_AUTOLOOP_HOME" "$SH" stop >/dev/null 2>&1
  rm -rf "$WORK"
}

# 只数本实例端口上的监听，别把同机其它 autoloop 实例算进来
listeners() { ss -ltn 2>/dev/null | grep -c ":$PORT " || true; }

# 1) start
out="$("$SH" start)" || fail "start 失败: $out"
echo "$out" | grep -q "已启动" || fail "start 没提示已启动: $out"

# 2) status 正常
"$SH" status >/dev/null || fail "status 应该返回 0"
pid1="$(cat "$AGENT_AUTOLOOP_HOME/state/hub.pid")"
[ -n "$pid1" ] || fail "pid 文件没写"

# 3) 重复 start 不能起第二个
out2="$("$SH" start)" || fail "重复 start 报错: $out2"
echo "$out2" | grep -q "已在运行" || fail "重复 start 没识别已运行: $out2"
pid_after="$(cat "$AGENT_AUTOLOOP_HOME/state/hub.pid")"
[ "$pid1" = "$pid_after" ] || fail "重复 start 后 pid 变了（起了第二个进程）"
[ "$(listeners)" = "1" ] || fail "端口 $PORT 的监听数不是 1：$(listeners)"

# 4) restart 换新 pid
"$SH" restart >/dev/null || fail "restart 失败"
pid2="$(cat "$AGENT_AUTOLOOP_HOME/state/hub.pid")"
[ "$pid1" != "$pid2" ] || fail "restart 后 pid 没变（老的没停？）"
"$SH" status >/dev/null || fail "restart 后 status 不健康"

# 4b) 源码目录替换/pid 文件丢失后，restart 仍要按端口找到并杀掉旧进程
rm -f "$AGENT_AUTOLOOP_HOME/state/pid" "$AGENT_AUTOLOOP_HOME/state/hub.pid"
"$SH" restart >/dev/null || fail "pid 文件丢失后 restart 失败（旧进程没被按端口找到）"
pid3="$(cat "$AGENT_AUTOLOOP_HOME/state/hub.pid")"
[ "$pid2" != "$pid3" ] || fail "pid 文件丢失后 restart 没换 pid（旧的还在占端口）"
[ "$(listeners)" = "1" ] || fail "pid 文件丢失后 restart 端口监听数不是 1：$(listeners)"
"$SH" status >/dev/null || fail "pid 文件丢失后 restart 不健康"

# 5) 服务真能用
curl -s "http://127.0.0.1:$PORT/v1/health" >/dev/null 2>&1 \
  || python3 -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:$PORT/v1/health',timeout=2).read()" \
  || fail "健康检查打不通"

# 6) stop
"$SH" stop >/dev/null || fail "stop 失败"
if "$SH" status >/dev/null 2>&1; then fail "stop 之后 status 还返回成功"; fi
[ ! -f "$AGENT_AUTOLOOP_HOME/state/hub.pid" ] || fail "stop 后 pid 文件没清理"
# 端口确实关了
python3 - "$PORT" <<'PY' || fail "stop 后端口还通"
import sys, urllib.request
try:
    urllib.request.urlopen("http://127.0.0.1:%s/v1/health" % sys.argv[1], timeout=2).read()
    raise SystemExit(1)
except SystemExit:
    raise
except Exception:
    raise SystemExit(0)
PY

# 7) 幂等 stop
out="$("$SH" stop)" || fail "重复 stop 报错: $out"
echo "$out" | grep -q "没在运行" || fail "重复 stop 提示不对: $out"

# 8) 用法错误要非 0
"$SH" 乱写 >/dev/null 2>&1 && fail "未知子命令应返回非 0"

cleanup
echo "SCRIPT SMOKE PASS: start/status/restart/stop 全通"
