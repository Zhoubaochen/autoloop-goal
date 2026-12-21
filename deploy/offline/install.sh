#!/usr/bin/env bash
# autoloop 离线安装（麒麟 / 统信 / RHEL 系 / 任意 Linux）
#
# 全程不联网：依赖已经在包的 wheels/ 里，安装时只是解包，
# 不需要 pip、不需要 venv、不需要 root（除非要装 systemd 服务）。
#
#   ./install.sh                          # 装到 /opt/autoloop，数据在 ~/.agent-autoloop
#   ./install.sh --prefix ~/autoloop      # 装到自己的目录
#   ./install.sh --host 0.0.0.0 --port 8420   # 换监听地址与端口
#   ./install.sh --systemd                # 额外写一个开机自启的 systemd 服务（要 root）
#   ./install.sh --systemd --user al      # 服务以 al 用户身份跑
#
set -euo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
PREFIX="/opt/autoloop"
DATA_HOME=""
PY_BIN=""
WITH_SYSTEMD=0
SERVICE_USER=""
PORT="4200"
HOST="127.0.0.1"

die(){ printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
say(){ printf '· %s\n' "$*"; }
ok(){ printf '\033[32m✓ %s\033[0m\n' "$*"; }

usage(){
  sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="${2:?--prefix 后面要跟目录}"; shift 2 ;;
    --home)   DATA_HOME="${2:?--home 后面要跟目录}"; shift 2 ;;
    --python) PY_BIN="${2:?--python 后面要跟解释器}"; shift 2 ;;
    --port)   PORT="${2:?--port 后面要跟端口}"; shift 2 ;;
    --host)   HOST="${2:?--host 后面要跟监听地址}"; shift 2 ;;
    --systemd) WITH_SYSTEMD=1; shift ;;
    --user)   SERVICE_USER="${2:?--user 后面要跟用户名}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "不认识的参数：$1（用 -h 看用法）" ;;
  esac
done

# ---------- 1. 找解释器：优先内置 python/，其次系统的 python3 ----------
pick_python(){
  if [ -n "$PY_BIN" ]; then
    command -v "$PY_BIN" >/dev/null 2>&1 || die "指定的解释器用不了：$PY_BIN"
    printf '%s\n' "$PY_BIN"; return
  fi
  if [ -x "$SELF_DIR/python/bin/python3" ]; then
    printf '%s\n' "$SELF_DIR/python/bin/python3"; return
  fi
  local c
  for c in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
    if command -v "$c" >/dev/null 2>&1; then printf '%s\n' "$c"; return; fi
  done
  die "没找到 python3。可以装一个 python3（>=3.9），或用 --python 指定路径"
}
PY="$(pick_python)"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  die "$($PY -V 2>&1) 太旧；autoloop 需要 Python 3.9 及以上（代码里用了 str.removesuffix）"
fi
say "解释器 $("$PY" -V 2>&1)  ($(command -v "$PY" || printf '%s' "$PY"))"

[ -d "$SELF_DIR/app/autoloop" ] || die "安装包不完整：缺 app/autoloop/"

# ---------- 2. 铺程序本体 ----------
mkdir -p "$PREFIX"
rm -rf "$PREFIX/app"
cp -a "$SELF_DIR/app" "$PREFIX/app"
ok "程序已铺到 $PREFIX/app"

# ---------- 3. 解 wheels 当依赖（不装 pip、不联网） ----------
# 包里只放了一个架构的编译轮子（默认 aarch64），装错架构的包会在这里挡住。
ARCH="$(uname -m)"
say "本机架构 $ARCH"
rm -rf "$PREFIX/lib/vendor"
mkdir -p "$PREFIX/lib/vendor"
count=0
skipped=0
bin_ok=0
for whl in "$SELF_DIR"/wheels/*.whl; do
  [ -e "$whl" ] || die "安装包不完整：wheels/ 里没有 .whl"
  base="$(basename "$whl")"
  case "$base" in
    *-none-any.whl) : ;;                                  # 纯 Python，通用
    *_x86_64.whl|*win_amd64.whl)
      if [ "$ARCH" != "x86_64" ]; then skipped=$((skipped + 1)); continue; fi
      bin_ok=$((bin_ok + 1)) ;;
    *_aarch64.whl)
      if [ "$ARCH" != "aarch64" ]; then skipped=$((skipped + 1)); continue; fi
      bin_ok=$((bin_ok + 1)) ;;
    *) { skipped=$((skipped + 1)); continue; } ;;
  esac
  "$PY" - "$whl" "$PREFIX/lib/vendor" <<'PYEOF'
import sys, zipfile
zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])
PYEOF
  count=$((count + 1))
done
if [ "$bin_ok" = "0" ]; then
  want="aarch64"
  for whl in "$SELF_DIR"/wheels/*.whl; do
    case "$(basename "$whl")" in
      *_aarch64.whl) want="aarch64" ;;
      *_x86_64.whl) want="x86_64" ;;
    esac
  done
  die "这个包是 $want 版的，本机是 $ARCH；换对应架构的离线包再装"
fi
ok "依赖已解包 $count 个 wheel 到 $PREFIX/lib/vendor（跳过 $skipped 个别的架构的）"

if ! PYTHONPATH="$PREFIX/lib/vendor:$PREFIX/app" "$PY" -c 'import flask, werkzeug, openpyxl; import autoloop' 2>/dev/null; then
  die "依赖自检失败：用 $PY 导入 flask/werkzeug/openpyxl/autoloop 出错，请把上面的报错发给我"
fi
ok "依赖自检通过（flask / werkzeug / openpyxl / autoloop 都能导入）"

# ---------- 4. 生成启动器 ----------
if [ -z "$DATA_HOME" ]; then
  if [ -n "$SERVICE_USER" ]; then
    DATA_HOME="/home/$SERVICE_USER/.agent-autoloop"
  else
    DATA_HOME="$HOME/.agent-autoloop"
  fi
fi
mkdir -p "$DATA_HOME" "$PREFIX/bin"
LAUNCHER="$PREFIX/bin/autoloop"
cat > "$LAUNCHER" <<EOF
#!/bin/sh
# autoloop 启动器（由 install.sh 生成，改路径请重跑 install.sh）
export PYTHONPATH="$PREFIX/lib/vendor:$PREFIX/app\${PYTHONPATH:+:\$PYTHONPATH}"
export AGENT_AUTOLOOP_HOME="\${AGENT_AUTOLOOP_HOME:-$DATA_HOME}"
exec "$PY" -m autoloop.cli "\$@"
EOF
chmod 755 "$LAUNCHER"
ok "启动器 $LAUNCHER"

# 端口/监听地址写在 home 的 config.json 里（代码里没有环境变量入口）；
# 已有 config.json 就不动它，免得覆盖用户自己配的 Agent / 密钥。
CFG="$DATA_HOME/config.json"
if [ ! -f "$CFG" ]; then
  cat > "$CFG" <<EOF
{
  "hub": {
    "host": "$HOST",
    "port": $PORT
  }
}
EOF
  ok "已写初始配置 $CFG（监听 $HOST:$PORT）"
else
  say "$CFG 已存在，保持原样（要改端口请编辑它里的 hub.port）"
fi

# ---------- 5. 冒烟：能不能起来 ----------
ver="$("$LAUNCHER" --version 2>/dev/null | head -n 1 || true)"
[ -n "$ver" ] || die "自检失败：$LAUNCHER --version 跑不出东西"
ok "版本 $ver，数据目录 $DATA_HOME"

# ---------- 6. 可选：systemd 开机自启 ----------
if [ "$WITH_SYSTEMD" = "1" ]; then
  unit="/etc/systemd/system/autoloop.service"
  body="[Unit]
Description=autoloop hub
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=AGENT_AUTOLOOP_HOME=$DATA_HOME
ExecStart=$LAUNCHER up
Restart=on-failure
RestartSec=3
"
  if [ -n "$SERVICE_USER" ]; then body="${body}User=$SERVICE_USER
"; fi
  body="${body}
[Install]
WantedBy=multi-user.target
"
  if [ "$(id -u)" = "0" ]; then
    printf '%s' "$body" > "$unit"
    systemctl daemon-reload
    systemctl enable autoloop.service >/dev/null 2>&1 || true
    ok "已写 $unit 并设为开机自启（当前还没启动）"
    say "启动：systemctl start autoloop    看状态：systemctl status autoloop"
  else
    printf '%s' "$body" > "$PREFIX/autoloop.service"
    say "不是 root，unit 写到了 $PREFIX/autoloop.service"
    say "要开机自启就执行：sudo cp $PREFIX/autoloop.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now autoloop"
  fi
fi

printf '\n'
ok "装好了。"
cat <<EOF

  起服务    $PREFIX/bin/autoloop up          （前台跑；要后台用 $PREFIX/bin/autoloop up &）
  停服务    $PREFIX/bin/autoloop stop
  看状态    $PREFIX/bin/autoloop status
  管理页    http://<本机IP>:$PORT/
  数据目录  $DATA_HOME

  想少敲字：echo 'export PATH="$PREFIX/bin:\$PATH"' >> ~/.bashrc && . ~/.bashrc
EOF
