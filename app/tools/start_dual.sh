#!/bin/bash
# 芯宿·智控 —— 双屏启动：
#   HDMI-A-1 (1920×1080) → 自助入住一体机 kiosk
#   DSI-1    (800×480)   → 客房智能屏（小芯客房助手）
# 依赖：labwc placement=cursor（新窗口开在光标所在屏）+ wlrctl 移动光标。
# 2026-12-27：同一时间只允许一个 start_dual 在跑（开机 autostart 与 watchdog 重叠 → 叠出多个窗口）
exec 9>/tmp/start_dual.lock
if ! flock -w 150 9; then echo "another start_dual is running -> skip"; exit 0; fi
export ZHIKONG_HOME=/opt/zhikong
export XDG_RUNTIME_DIR=/run/user/1000
export WAYLAND_DISPLAY=wayland-0

LOG=/opt/zhikong/logs/dual_apps.log
mkdir -p "$(dirname "$LOG")"
exec >> "$LOG" 2>&1
echo "===== $(date '+%F %T') start_dual ====="

# 1) 等 compositor / 输出就绪
for i in $(seq 1 60); do
  wlr-randr > /dev/null 2>&1 && break
  sleep 0.5
done
# 2) 等后端
for i in $(seq 1 120); do
  curl -s -m 1 http://127.0.0.1:8080/api/health > /dev/null 2>&1 && break
  sleep 0.5
done
sleep 2

HAS_HDMI=0; HAS_DSI=0
wlr-randr 2>/dev/null | grep -q '^HDMI-A-1' && HAS_HDMI=1
wlr-randr 2>/dev/null | grep -q '^DSI-1' && HAS_DSI=1
echo "outputs: hdmi=$HAS_HDMI dsi=$HAS_DSI"

# 3) 清旧实例（按 profile 区分，互不误杀）
pkill -f 'chromium.*chromium-kiosk' 2>/dev/null
pkill -f 'chromium.*chromium-room' 2>/dev/null
sleep 1.5
# 等旧窗口从 toplevel 列表消失（否则下面的 wait_toplevel 会立刻误判）
for i in $(seq 1 24); do
  wlrctl toplevel list 2>/dev/null | grep -qE '芯宿|客房智能屏' || break
  sleep 0.5
done

wait_toplevel() {   # $1=标题关键字  $2=最多等秒数
  local n=$(( $2 * 2 ))
  for i in $(seq 1 $n); do
    wlrctl toplevel list 2>/dev/null | grep -q "$1" && return 0
    sleep 0.5
  done
  return 1
}

move_cursor() {   # $1=x  $2=y  绝对坐标（root 坐标系）
  wlrctl pointer move -5000 -5000 2>/dev/null
  wlrctl pointer move "$1" "$2" 2>/dev/null
  sleep 0.4
}

if [ "$HAS_HDMI" = "1" ]; then
  echo "-> kiosk on HDMI"
  move_cursor 960 540
  # labwc 下全屏窗口会跟随「活动输出」：点一下 HDMI 桌面（空白处），把活动输出切回 HDMI。
  # 否则若上一个焦点在 DSI 的客房屏上，新 kiosk 会被摆到 DSI（2026-12-23 实测踩过）。
  wlrctl pointer click left 2>/dev/null
  sleep 0.3
  setsid nohup bash /opt/zhikong/app/scripts/app_launch.sh > /tmp/kiosk_dual.log 2>&1 < /dev/null &
  # 等 kiosk 窗口真的出现（最多 60s）再切光标——不能固定 sleep：
  # 后端刚重启时 ASR 模型加载占 CPU ~40s，Chromium 窗口可能 >14s 才出来，
  # 光标本已切到 DSI → kiosk 就被摆到 DSI（2026-12-23 20:20 实测踩过）。
  if wait_toplevel '芯宿' 60; then echo "kiosk window ok"; else echo "!! kiosk window timeout"; fi
  sleep 1

  if [ "$HAS_DSI" = "1" ]; then
    echo "-> room app on DSI"
    move_cursor 2320 240
    setsid nohup bash /opt/zhikong/app/scripts/room_app_launch.sh > /tmp/room_dual.log 2>&1 < /dev/null &
    if wait_toplevel '客房智能屏' 60; then echo "room window ok"; else echo "!! room window timeout"; fi
  fi
elif [ "$HAS_DSI" = "1" ]; then
  echo "-> only DSI: kiosk on DSI"
  move_cursor 2320 240
  setsid nohup bash /opt/zhikong/app/scripts/app_launch.sh > /tmp/kiosk_dual.log 2>&1 < /dev/null &
  if wait_toplevel '芯宿' 60; then echo "kiosk window ok"; else echo "!! kiosk window timeout"; fi
fi

echo "kiosk=$(pgrep -c -f 'chromium.*chromium-kiosk') room=$(pgrep -c -f 'chromium.*chromium-room')"
echo "===== done ====="
