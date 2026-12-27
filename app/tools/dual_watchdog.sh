#!/bin/bash
# 开机后双屏归属看门狗：等 start_dual 跑完 -> 自检；不对 -> 重跑 start_dual（最多 3 次）。
# 2026-12-26：重启后出现过“一体机显示成房间程序”（窗口被摆错屏）。
# 2026-12-27：并发重跑 start_dual 会叠出多个客房屏（每个 ~30-60% CPU，整机很卡）→
#            改成等锁、串行重跑；最后若还有多个客房屏窗口 → 杀掉重开一次。
export XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0
LOG=/opt/zhikong/logs/dual_watchdog.log
mkdir -p "$(dirname "$LOG")"
echo "[$(date +%T)] watchdog start" >> "$LOG"

wait_dual() {   # 等 start_dual 结束（start_dual 用 /tmp/start_dual.lock 串行化）
  for i in $(seq 1 120); do
    flock -n /tmp/start_dual.lock -c true 2>/dev/null && return 0
    sleep 1
  done
  return 1
}

wait_dual
sleep 10
for i in 1 2 3; do
  OUT=$(python3 /opt/zhikong/tools/check_dual_layout.py 2>&1)
  RC=$?
  echo "[$(date +%T)] try$i: $OUT" >> "$LOG"
  if [ "$RC" = "0" ]; then
    KR=$(wlrctl toplevel list 2>/dev/null | grep -c '客房智能屏')
    if [ "$KR" -gt 1 ]; then
      echo "[$(date +%T)] duplicate room windows=$KR -> kill & relaunch once" >> "$LOG"
      pkill -f 'chromium.*chromium-room' 2>/dev/null
      sleep 2
      setsid nohup bash /opt/zhikong/app/scripts/room_app_launch.sh > /tmp/room_dual.log 2>&1 < /dev/null &
      sleep 12
    fi
    echo "[$(date +%T)] done (room windows=$(wlrctl toplevel list 2>/dev/null | grep -c '客房智能屏'))" >> "$LOG"
    exit 0
  fi
  echo "[$(date +%T)] layout wrong -> re-run start_dual" >> "$LOG"
  setsid nohup bash /opt/zhikong/tools/start_dual.sh > /dev/null 2>&1 < /dev/null &
  sleep 2
  wait_dual
  sleep 6
done
echo "[$(date +%T)] watchdog gave up" >> "$LOG"
