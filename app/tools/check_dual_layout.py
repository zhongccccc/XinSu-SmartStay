# -*- coding: utf-8 -*-
"""双屏归属自检：HDMI 应是一体机(kiosk)、DSI 应是客房屏。
用截图像素做启发式判断（2026-12-26 重启后出现“一体机显示成房间程序”）。
exit 0 = 布局正确；1 = 布局不对（调用方重跑 start_dual）。"""
import os
import subprocess
import sys

os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")


def shot(output, path):
    subprocess.run(["grim", "-o", output, path], check=True, timeout=20)
    return path


def main():
    hd_p = shot("HDMI-A-1", "/tmp/_chk_hdmi.png")
    ds_p = shot("DSI-1", "/tmp/_chk_dsi.png")
    from PIL import Image
    hd = Image.open(hd_p).convert("RGB")
    ds = Image.open(ds_p).convert("RGB")

    def green_ratio(img):
        px = img.resize((80, 45)).getdata()
        n = sum(1 for r, g, b in px if g > r + 12 and g > 60)
        return n / max(1, len(px))

    def mean_b(img):
        px = img.resize((80, 45)).getdata()
        return sum(sum(p) / 3 for p in px) / max(1, len(px))

    reasons = []
    # DSI：出现桌面（绿色壁纸）→ 错
    if green_ratio(ds) > 0.3 or mean_b(ds) > 80:
        reasons.append("DSI 像桌面(green=%.2f mean=%.0f)" % (green_ratio(ds), mean_b(ds)))
    # HDMI：桌面（绿色）→ 错
    if green_ratio(hd) > 0.25:
        reasons.append("HDMI 像桌面(green=%.2f)" % green_ratio(hd))
    # HDMI：kiosk 顶栏在 (900,50) 应有内容（暗底+文字）；太小 = 房间屏缩在左上角/黑屏
    px = hd.getpixel((min(900, hd.width - 1), min(50, hd.height - 1)))
    if sum(px) < 55:
        reasons.append("HDMI(900,50) 太黑=%s（像房间屏/黑屏）" % (px,))

    if reasons:
        print("LAYOUT_BAD: " + "; ".join(reasons))
        return 1
    print("LAYOUT_OK hdmi_mean=%.0f dsi_mean=%.0f" % (mean_b(hd), mean_b(ds)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
