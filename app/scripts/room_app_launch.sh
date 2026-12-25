#!/bin/bash
# 芯宿·智控 —— 客房智能屏启动器（显示在光标所在输出；DSI 原屏 800×480）
export ZHIKONG_HOME=/opt/zhikong
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/1000}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"

# 等后端就绪
for i in $(seq 1 60); do
  curl -s -m 1 http://127.0.0.1:8080/api/health > /dev/null 2>&1 && break
  sleep 0.5
done
sleep 0.5

# 只关自己的旧实例（不能误杀 HDMI 上的 kiosk）
pkill -f "chromium.*chromium-room" 2>/dev/null
sleep 0.8

PROFILE=/opt/zhikong/data/chromium-room
mkdir -p "$PROFILE"
ROOM="${ZHIKONG_ROOM:-8801}"

exec chromium-browser \
  --kiosk \
  --ozone-platform=wayland \
  --force-device-scale-factor=1 --disable-gpu --disable-gpu-compositing --disable-software-rasterizer \
  --disable-features=Vulkan,VulkanFromANGLE,DefaultANGLEVulkan \
  --app="http://127.0.0.1:8080/room?room=${ROOM}" \
  --user-data-dir="$PROFILE" \
  --no-first-run --no-default-browser-check --noerrdialogs \
  --disable-infobars --disable-session-crashed-bubble \
  --check-for-update-interval=31536000 \
  --overscroll-history-navigation=0 \
  --password-store=basic
