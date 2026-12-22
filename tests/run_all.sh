#!/usr/bin/env bash
# 交付前的一键回归：单元 + 冒烟 + 真定时端到端 + 重启自愈端到端。
# 任意一项失败就立刻退出，不允许"看着差不多就打包"。
set -u
cd "$(dirname "$0")/.." || exit 1
export AGENT_AUTOLOOP_LOG=${AGENT_AUTOLOOP_LOG:-warn}

fail=0
step() {
  name=$1; shift
  printf "== %-14s " "$name"
  if "$@" >"/tmp/autoloop-${name}.out" 2>&1; then
    echo "OK"
  else
    echo "FAIL（日志：/tmp/autoloop-${name}.out）"
    tail -6 "/tmp/autoloop-${name}.out"
    fail=1
  fi
}

# tests/ 里大部分是裸 def test_*()（工厂、会话、待办、连接器），unittest 收集不到，
# 所以有 pytest 就用 pytest；没有才退回 unittest，但要清楚这一退会少跑一大半用例。
if python3 -c "import pytest" >/dev/null 2>&1; then
  step unit python3 -m pytest tests -q -p no:cacheprovider
else
  echo "!! 没装 pytest：unit 只跑 unittest 用例，函数式用例全被跳过"
  step unit python3 -m unittest discover -s tests -q
fi
step script bash tests/smoke_script.sh      # 启停脚本 start/status/restart/stop
step cli python3 tests/smoke_cli.py
step hub python3 tests/smoke_hub.py
step web python3 tests/smoke_web.py
step skill python3 tests/smoke_skill.py
step notify python3 tests/smoke_notify.py
step notifyopen python3 tests/smoke_notify_open.py  # 点通知按钮→浏览器打开链接
step notifyhub python3 tests/smoke_notify_hub.py    # 真 hub→D-Bus→点按钮→打开（约 25 秒）
step log python3 tests/smoke_log.py
step cron python3 tests/smoke_cron.py   # 真等一次 cron 到点，约 1 分钟
step restart python3 tests/smoke_restart.py  # 真杀服务再重启，约 30 秒
step filewatch python3 tests/smoke_filewatch.py
step icode python3 tests/smoke_icode.py     # 建规则选 -a/-C → 真进程参数

if [ "$fail" -eq 0 ]; then
  echo "ALL GREEN：可以打包"
else
  echo "有失败项，先修再打包"
fi
exit "$fail"
