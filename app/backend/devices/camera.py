# -*- coding: utf-8 -*-
"""摄像头：优先用 SpaceMiT 的 MIPI 取流管线（IMX219），回退到普通 V4L2 节点。

K1 的 MIPI 摄像头走 spacemitsrc（GStreamer），普通 v4l2src / VideoCapture(节点)
会因为 NV12 非连续平面缓冲失败，所以这里以管线为主。

持续取流放在后台线程里，只保留最新一帧（并缩到 640 宽），
这样 MJPEG 预览、抓拍、人脸采集都读同一份缓存，不会互相抢流。
"""
import glob
import os
import threading
import time

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


def _node_name(path):
    idx = path.rsplit("video", 1)[-1]
    try:
        with open("/sys/class/video4linux/video%s/name" % idx, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def candidate_nodes(exclude_re=""):
    import re
    pat = re.compile(exclude_re) if exclude_re else None
    out = []
    for p in sorted(glob.glob("/dev/video*")):
        n = _node_name(p)
        if not n or "mvx" in n or "vivi" in n or "dec" in n:
            continue
        if pat and pat.search(n):
            continue
        out.append((p, n))
    return out


class Camera:
    def __init__(self, exclude_re="", log=print, pipeline="", cfg_path="", rotate=0):
        self.log = log
        self.exclude_re = exclude_re
        self.pipeline = pipeline.replace("{cfg}", cfg_path) if pipeline else ""
        self.cfg_path = cfg_path
        # 摄像头装配方向与画面不一致时用：0 / 90 / 180 / 270（顺时针）
        try:
            self.rotate = int(rotate or 0) % 360
        except Exception:
            self.rotate = 0
        if self.rotate:
            self.log("[camera] 画面旋转 %d°" % self.rotate)
        self.node = None
        self.name = None
        self._cap = None
        self._lk = threading.Lock()
        self.last_frame = None
        self.last_ts = 0
        self._thread = None
        self._stop = False
        self._paused = False
        self.fps = 0
        self._count = 0

    # ---------- 探测 ----------
    def probe(self):
        if cv2 is None:
            return False
        if self.pipeline and os.path.exists(self.cfg_path):
            if self._open_pipeline():
                return True
        return self._probe_v4l2()

    def _open_pipeline(self):
        try:
            cap = cv2.VideoCapture(self.pipeline, cv2.CAP_GSTREAMER)
        except Exception as e:
            self.log("[camera] pipeline error: %s" % e)
            return False
        if not cap.isOpened():
            cap.release()
            self.log("[camera] spacemitsrc 管线打不开")
            return False
        with self._lk:
            self._cap = cap
            self.node = "gstreamer:spacemitsrc"
            self.name = "IMX219 (MIPI CSI)"
        self._start_reader()
        t0 = time.time()
        while time.time() - t0 < 8:
            if self.last_frame is not None:
                self.log("[camera] 管线就绪 %dx%d" % (self.last_frame.shape[1],
                                                     self.last_frame.shape[0]))
                return True
            time.sleep(0.1)
        self.log("[camera] 管线打开但 8 秒无帧")
        return False

    def _probe_v4l2(self):
        for path, name in candidate_nodes(self.exclude_re):
            cap = cv2.VideoCapture(path, cv2.CAP_V4L2)
            if not cap.isOpened():
                cap.release()
                continue
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            cap.set(cv2.CAP_PROP_FPS, 15)
            ok, frame = cap.read()
            if ok and frame is not None:
                with self._lk:
                    self._cap, self.node, self.name = cap, path, name
                    self.last_frame, self.last_ts = frame, time.time()
                self.log("[camera] v4l2 %s (%s)" % (path, name))
                return True
            cap.release()
        return False

    # ---------- 取流线程 ----------
    def _start_reader(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(target=self._reader, daemon=True, name="camera")
        self._thread.start()

    # ---------- 空闲休眠（省 CPU）----------
    def pause(self):
        """停掉取流线程和管线，把 CPU 让给语音/大模型。

        2026-12-27：不再由本线程在 reader 还在 cap.read() 时 cap.release() ——
        OpenCV/GStreamer 的 release 和另一个线程的 read 并发会卡死（17:57 /api/face 调 pause 后挂 60s+）。
        现在：置 _stop → 等 reader 自己退出并释放 cap（最多 2s）；等不到就先返回，reader 退出时会释放。
        """
        if getattr(self, "_paused", False):
            return
        self._paused = True
        self._stop = True
        t = getattr(self, "_thread", None)
        if t is not None and t.is_alive():
            try:
                t.join(timeout=2.0)
            except Exception:
                pass
        if t is None or not t.is_alive():
            with self._lk:
                cap = getattr(self, "_cap", None)
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    self._cap = None
        with self._lk:
            self.last_frame = None
        self.log("[camera] 已暂停（空闲省 CPU）")

    def resume(self):
        """重新打开摄像头（进入人脸步骤时调用）。"""
        if not getattr(self, "_paused", False):
            return True
        self._paused = False
        self.log("[camera] 恢复取流")
        try:
            if self.pipeline and os.path.exists(self.cfg_path):
                if self._open_pipeline():
                    return True
            return self._probe_v4l2()
        except Exception as e:
            self.log("[camera] 恢复失败: %s" % e)
            return False

    @property
    def paused(self):
        return bool(getattr(self, "_paused", False))

    def _reader(self):
        fail = 0
        while not self._stop:
            cap = self._cap
            if cap is None:
                # 没有可用管线：每 10 秒重试一次探测（开机时 sensor 可能还没就绪）
                now = time.time()
                if now - getattr(self, "_last_probe", 0) > 10:
                    self._last_probe = now
                    self.log("[camera] 重新探测摄像头")
                    self.probe()
                time.sleep(0.5)
                continue
            try:
                ok, frame = cap.read()
            except Exception:
                ok, frame = False, None
            if not ok or frame is None:
                fail += 1
                if fail == 30:
                    self.log("[camera] 连续取帧失败，重开管线")
                    self._reopen()
                    fail = 0
                time.sleep(0.05)
                continue
            fail = 0
            h, w = frame.shape[:2]
            if w > 640:
                # 2026-12-26：1080p→640 用 INTER_LINEAR（15.3ms→9.8ms/帧），配合多线程 videoconvert 提帧率
                frame = cv2.resize(frame, (640, int(h * 640 / w)), interpolation=cv2.INTER_LINEAR)
            if self.rotate == 180:
                frame = frame[::-1, ::-1].copy()
            elif self.rotate == 90:
                frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
            elif self.rotate == 270:
                frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
            # 2026-12-27：绿屏自检 —— ISP 偶发退化时输出纯绿帧（B=R=0、G≈116）并交替闪烁（重启整机才恢复）。
            # 连续 ~0.5s 绿帧 → 试着重开管线；20s 内只试一次；3 次仍不行 → 日志提示需重启整机。
            try:
                _sm = frame[::8, ::8].reshape(-1, 3).mean(axis=0)
                if _sm[0] < 6 and _sm[2] < 6 and _sm[1] > 40:
                    self._green_n = getattr(self, "_green_n", 0) + 1
                else:
                    self._green_n = 0
                    if getattr(self, "_green_tries", 0):
                        self._green_tries = 0
                if self._green_n >= 8:
                    self._green_n = 0
                    if time.time() - getattr(self, "_green_try_ts", 0) > 20:
                        self._green_try_ts = time.time()
                        self._green_tries = getattr(self, "_green_tries", 0) + 1
                        if self._green_tries == 1:
                            self.log("[camera] 画面异常（绿帧）→ 重开管线")
                            self._reopen()
                        elif self._green_tries == 2:
                            self.log("[camera] 画面仍绿 → 复位摄像头驱动（unbind/bind isp+vi）")
                            self._reset_isp()
                        elif self._green_tries == 3:
                            self.log("[camera] 画面仍绿 → 再重开一次管线")
                            self._reopen()
                        else:
                            self.log("[camera] 绿屏未恢复 —— 需要重启整机")
            except Exception:
                pass
            self._ever_ok = True       # 2026-12-27：取到过帧 → paused 时 info().ok 也为 True（不再报“摄像头未接入”）
            self.last_frame = frame
            now = time.time()
            self._count += 1
            if now - getattr(self, "_fps_ts", 0) > 1.0:
                dt = now - getattr(self, "_fps_ts", now - 1)
                self.fps = round(self._count / max(0.001, dt), 1)
                self._count = 0
                self._fps_ts = now
            self.last_ts = now
            # 2026-12-27：限帧率到 ~15fps（新管线 scale→640×360→BGR，源 ~16fps）。
            # 之前 0.10 的间隔 + 处理耗时 → 实际只有 ~7fps（预览很卡）；0.06 → ~14-15fps。
            try:
                _spent = time.time() - now
                if _spent < 0.06:
                    time.sleep(0.06 - _spent)
            except Exception:
                pass
        # 2026-12-27：reader 退出时自己释放管线（见 pause() 注释；不要别的线程在 read 途中 release）
        try:
            with self._lk:
                cap = getattr(self, "_cap", None)
                self._cap = None
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
        except Exception:
            pass

    def _reset_isp(self):
        """2026-12-27：unbind/bind ISP+VI 平台驱动 —— 复位摄像头子系统（不用整机重启）。

        实测（16:56）：unbind/bind 均 rc=0，之后管线可正常打开、帧正常（47 帧 0 绿）。
        仅当绿帧重开管线后仍异常时调用。
        """
        self.log("[camera] 复位摄像头驱动（unbind/bind isp+vi）")
        with self._lk:
            try:
                if self._cap:
                    self._cap.release()
            except Exception:
                pass
            self._cap = None
        time.sleep(0.8)
        base = "/sys/bus/platform/drivers"
        try:
            for dev, drv in (("c0230000.vi", "spacemit-k1xvi"), ("c0230000.isp", "mars11isp")):
                with open("%s/%s/unbind" % (base, drv), "w") as f:
                    f.write(dev)
            time.sleep(1.0)
            for dev, drv in (("c0230000.isp", "mars11isp"), ("c0230000.vi", "spacemit-k1xvi")):
                with open("%s/%s/bind" % (base, drv), "w") as f:
                    f.write(dev)
            time.sleep(1.5)
        except Exception as e:
            self.log("[camera] 驱动复位失败: %s" % e)
        self._reopen()

    def _reopen(self):
        with self._lk:
            try:
                if self._cap:
                    self._cap.release()
            except Exception:
                pass
            self._cap = None
        time.sleep(0.5)
        if self.pipeline:
            cap = cv2.VideoCapture(self.pipeline, cv2.CAP_GSTREAMER)
            if cap.isOpened():
                with self._lk:
                    self._cap = cap
                self.log("[camera] 管线已重开")
                return
        if self.node and str(self.node).startswith("/dev/"):
            cap = cv2.VideoCapture(self.node, cv2.CAP_V4L2)
            if cap.isOpened():
                with self._lk:
                    self._cap = cap

    # ---------- 对外 ----------
    def frame_age(self):
        """最后一帧距今多少秒；没有帧返回一个很大的数。"""
        ts = getattr(self, "last_ts", 0)
        if not ts or self.last_frame is None:
            return 999.0
        return max(0.0, time.time() - ts)

    def wait_fresh(self, max_age=2.0, timeout=3.0):
        """等一帧新鲜的；超时返回 False。"""
        end = time.time() + timeout
        while time.time() < end:
            if self.frame_age() <= max_age:
                return True
            time.sleep(0.15)
        return False

    def read(self):
        return self.last_frame

    def jpeg(self, width=640, quality=80):
        frame = self.last_frame
        if frame is None or cv2 is None:
            return None
        h, w = frame.shape[:2]
        if w > width:
            frame = cv2.resize(frame, (width, int(h * width / w)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        return buf.tobytes() if ok else None

    def snapshot(self, path):
        # 帧过期说明管线卡住了：先重开，再等最多 3 秒
        if self.frame_age() > 2.0:
            self.log("[camera] 画面已过期 %.1fs，重开管线" % self.frame_age())
            try:
                self._reopen()
            except Exception as e:
                self.log("[camera] 重开失败: %s" % e)
            if not self.wait_fresh(1.0, 3.0):
                self.log("[camera] 重开后仍无画面，返回失败")
                return None
        data = self.jpeg(960, 88)
        if data:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            return path
        return None

    def mjpeg(self, fps=10):
        # 2026-12-26：只在“有新帧”时编码/发送，不再固定 sleep(0.1) 等间隔
        # （固定间隔 + 编码耗时 → 只有 7.5fps；摄像头源本身 ~9.8fps）。
        last_ts = None
        while True:
            # 2026-12-27：核验期间静音预览（不再停摄像头）→ 这段时间不发帧，kiosk 不重绘
            if time.time() < getattr(self, "_mute_until", 0):
                last_ts = None
                time.sleep(0.05)
                continue
            ts = self.last_ts
            if self.last_frame is None or ts == last_ts:
                time.sleep(0.004)
                continue
            last_ts = ts
            data = self.jpeg(560, 60)
            if data:
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(data)
                       + data + b"\r\n")

    def info(self):
        paused = bool(getattr(self, "_paused", False))
        # 空闲暂停时摄像头硬件本身是好的，只是没在取流，别让界面报红
        ok = (self.last_frame is not None) or (paused and getattr(self, "_ever_ok", False))
        return {"node": self.node, "name": self.name, "ok": ok,
                "paused": paused,
                "fps": 0 if paused else self.fps,
                "age": round(time.time() - self.last_ts, 1) if self.last_ts else None}
