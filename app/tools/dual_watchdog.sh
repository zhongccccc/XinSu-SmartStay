#!/bin/bash
# 开机后双屏归属看门狗：start_dual 启动后等 40s → 自检；不对 → 重跑 start_dual（最多 3 次）。
# 2026-12-26：重启后出现过“一体机显示成房间程序”（窗口被摆错屏）。
export XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0
LOG=/opt/zhikong/logs/dual_watchdog.log
mkdir -p "$(dirname "$LOG")"
echo "[$(date +%T)] watchdog start" >> "$LOG"
sleep 40
for i in 1 2 3; do
  OUT=$(python3 /opt/zhikong/tools/check_dual_layout.py 2>&1)
  RC=$?
  echo "[$(date +%T)] try$i: $OUT" >> "$LOG"
  if [ "$RC" = "0" ]; then
    exit 0
  fi
  echo "[$(date +%T)] layout wrong → re-run start_dual" >> "$LOG"
  setsid nohup bash /opt/zhikong/tools/start_dual.sh > /dev/null 2>&1 < /dev/null &
  sleep 32
done
echo "[$(date +%T)] watchdog gave up" >> "$LOG"
