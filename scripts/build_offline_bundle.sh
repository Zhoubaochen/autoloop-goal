#!/usr/bin/env bash
# 构建 Linux 离线安装包（在能联网的同类 Linux 构建机上跑）
#   ./scripts/build_offline_bundle.sh
# 产物：dist/agent-autoloop-offline-v<版本>.tar.gz
set -eu

HERE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$HERE"
VERSION="$(cat VERSION | tr -d '[:space:]')"
DIST="$HERE/dist"
STAGE="$DIST/agent-autoloop-offline-v$VERSION"
PY="${PYTHON:-python3}"

echo "== 构建离线包 v$VERSION =="
rm -rf "$STAGE"
mkdir -p "$STAGE/wheels"

"$PY" scripts/pack_release.py
RELEASE="$HERE/../agent-autoloop-py-v$VERSION.zip"
[ -f "$RELEASE" ] || { echo "找不到发布包：$RELEASE"; exit 1; }
unzip -q "$RELEASE" -d "$STAGE"

echo "下载 wheels …"
"$PY" -m pip download -r requirements.txt -d "$STAGE/wheels"

cat > "$STAGE/INSTALL.txt" <<EOF
agent-autoloop 社区版（离线安装，Linux）

1. 把本目录拷到目标 Linux 机器（不需要联网）
2. 目标机需 Python 3.8+
3. 运行：
     ./scripts/install.sh --offline --wheels ./wheels
4. 打开 http://127.0.0.1:4177/admin
   - 首次用主口令（首次启动日志里打印一次）
   - 备份、日志和 Agent 配置都在这个页面

升级：./scripts/upgrade.sh <新版本.tar.gz>
EOF

chmod +x "$STAGE/scripts/install.sh" "$STAGE/scripts/upgrade.sh" "$STAGE/autoloop.sh" 2>/dev/null || true
tar -czf "$DIST/agent-autoloop-offline-v$VERSION.tar.gz" -C "$DIST" "agent-autoloop-offline-v$VERSION"
ls -lh "$DIST/agent-autoloop-offline-v$VERSION.tar.gz"
