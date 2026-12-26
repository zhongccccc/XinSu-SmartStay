# -*- coding: utf-8 -*-
"""音频：ALSA 播报队列 / 离线 TTS / 麦克风录音。"""
import glob
import hashlib
import os
import queue
import re
import subprocess
import sys
import threading
import time

from ..config import VOICE_DIR, CONF

def _detect_card():
    """优先用 USB 声卡（外接音箱），没有就退回板载 ES8326。

    可以用环境变量 ZHIKONG_ALSA 强制指定，例如 plughw:1,0。
    """
    env = os.environ.get("ZHIKONG_ALSA")
    if env:
        return env
    try:
        with open("/proc/asound/cards", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = re.match(r"\s*(\d+)\s+\[", line)
                if not m:
                    continue
                if "usb" in line.lower():
                    return "plughw:%s,0" % m.group(1)
    except Exception:
        pass
    return "plughw:1,0"


CARD = _detect_card()


def _which(b):
    for p in os.environ.get("PATH", "").split(":"):
        f = os.path.join(p, b)
        if os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return None


class Audio:
    def __init__(self, log=print):
        self.log = log
        self.aplay = _which("aplay")
        self.pwplay = _which("pw-play") or _which("paplay")
        self.setpriv = _which("setpriv")
        # PipeWire 属于桌面登录用户（默认 1000）。后端是 root，
        # 必须切到这个用户才能连上 /run/user/1000/pipewire-0。
        self.run_uid = os.environ.get("ZHIKONG_AUDIO_UID", "1000")
        self.arecord = _which("arecord")
        self.espeak = _which("espeak-ng") or _which("espeak")
        self.ffmpeg = _which("ffmpeg")
        # edge-tts：在线中文语音合成（自然度高），失败退回 espeak
        try:
            import edge_tts  # noqa: F401
            self.edge_tts = True
        except Exception:
            self.edge_tts = False
        self.edge_voice = os.environ.get("ZHIKONG_TTS_VOICE", "zh-CN-XiaoxiaoNeural")
        self._q = queue.Queue()
        self._stop = False
        self.playing = None
        self._recent_said = []     # [(ts, text)] 最近播报过的文本（供回声过滤）
        # 双音响路由：按 USB 序列号匹配 PipeWire sink 的 node.name
        _a = (CONF.get("audio") or {}) if isinstance(CONF, dict) else {}
        self.kiosk_serial = str(_a.get("kiosk_serial") or "")
        self.room_serial = str(_a.get("room_serial") or "")
        self.kiosk_sink = ""
        self.room_sink = ""
        self._resolve_sinks()
        if self.kiosk_sink or self.room_sink:
            self.log("[audio] 音响路由: 一体机=%s 房间=%s"
                     % (self.kiosk_sink or "-", self.room_sink or "-"))
        self._ensure_usb_sink()
        threading.Thread(target=self._worker, daemon=True, name="audio").start()
        threading.Thread(target=self._sink_watch, daemon=True, name="audio-sink").start()

    # ---------- 输出设备 ----------
    def _wpctl(self, args, timeout=3):
        """以登录用户身份跑 wpctl（PipeWire 会话属于 uid 1000）。"""
        cmd = [_which("wpctl") or "wpctl"] + args
        if os.geteuid() == 0 and self.setpriv:
            cmd = [self.setpriv, "--reuid=" + self.run_uid,
                   "--regid=" + self.run_uid, "--init-groups"] + cmd
        env = dict(os.environ)
        env.setdefault("XDG_RUNTIME_DIR", "/run/user/" + self.run_uid)
        return subprocess.run(cmd, capture_output=True, text=True,
                              env=env, timeout=timeout).stdout

    def _resolve_sinks(self):
        """把序列号解析成当前 PipeWire sink 的 node.name（重启后节点序号会变）。"""
        try:
            out = self._wpctl(["status"])
        except Exception:
            return
        if not out:
            return
        ids = []
        in_sinks = False
        for line in out.splitlines():
            if "Sinks:" in line:
                in_sinks = True
                continue
            if in_sinks and ("Sources:" in line or "Sink endpoints" in line):
                break
            if not in_sinks:
                continue
            m = re.search(r"(\d+)\.\s+(.+)$", line)
            if m:
                ids.append(m.group(1))
        for sid in ids:
            try:
                insp = self._wpctl(["inspect", sid])
            except Exception:
                continue
            m = re.search(r'node\.name\s*=\s*"([^"]+)"', insp or "")
            if not m:
                continue
            name = m.group(1)
            if self.kiosk_serial and self.kiosk_serial in name:
                self.kiosk_sink = name
            if self.room_serial and self.room_serial in name:
                self.room_sink = name

    def _ensure_usb_sink(self):
        """开机后 PipeWire 默认输出会回到板载声卡（没接喇叭），这里自动切到 USB 音箱。

        USB 音箱没插时保持原样，不影响其它输出。
        """
        try:
            out = self._wpctl(["status"])
        except Exception as e:
            self.log("[audio] wpctl 不可用: %s" % e)
            return
        if not out:
            return
        in_sinks = False
        usb_id = None
        cur_default = None
        for line in out.splitlines():
            if "Sinks:" in line:
                in_sinks = True
                continue
            if in_sinks and ("Sources:" in line or "Sink endpoints" in line):
                break
            if not in_sinks:
                continue
            m = re.search(r"(\d+)\.\s+(.+)$", line)
            if not m:
                continue
            # 注意：wpctl 的树形前缀是 "│  *   74. ..."，strip 后还是 "│"，不能用 startswith("*")
            if re.match(r"^\s*[│|]?\s*\*", line):
                cur_default = m.group(1)
            if "usb" in m.group(2).lower():
                usb_id = m.group(1)
        if not usb_id:
            return False
        try:
            insp = self._wpctl(["inspect", usb_id]) or ""
            # 2026-12-26：校验抓到的确实是 Sink（曾出现误抓到 USB 麦克风 id=84 的情况）
            if 'media.class = "Audio/Sink"' not in insp:
                return False
        except Exception:
            pass
        if cur_default == usb_id:
            return True
        try:
            self._wpctl(["set-default", usb_id])
            self._wpctl(["set-volume", usb_id, "0.85"])
            self.log("[audio] 输出已切到 USB 音箱 (%s)" % usb_id)
            return True
        except Exception as e:
            self.log("[audio] 切换输出失败: %s" % e)
            return False

    def _sink_watch(self):
        """USB 音箱冷启动时可能枚举不出来，插拔后才出现。

        后台循环检查：没找到就每 8 秒重试一次；找到后每 60 秒复查一次，
        这样演示中途拔插音箱也能自动切回去，不需要重启后端。
        """
        while not self._stop:
            ok = False
            try:
                if not self.kiosk_sink or not self.room_sink:
                    self._resolve_sinks()
                ok = self._ensure_usb_sink()
            except Exception:
                ok = False
            time.sleep(8 if not ok else 60)

    # ---------- 客房音响音量（2026-12-26） ----------
    def _sink_id_by_name(self, node_name):
        """按 node.name 找当前 sink 的数字 id（wpctl 里 id 会变）。"""
        if not node_name:
            return None
        try:
            out = self._wpctl(["status"]) or ""
        except Exception:
            return None
        in_sinks = False
        ids = []
        for line in out.splitlines():
            if "Sinks:" in line:
                in_sinks = True
                continue
            if in_sinks and ("Sources:" in line or "Sink endpoints" in line):
                break
            if not in_sinks:
                continue
            m = re.search(r"(\d+)\.\s+(.+)$", line)
            if m:
                ids.append(m.group(1))
        for sid in ids:
            try:
                insp = self._wpctl(["inspect", sid]) or ""
            except Exception:
                continue
            m2 = re.search(r'node\.name\s*=\s*"([^"]+)"', insp)
            if m2 and m2.group(1) == node_name:
                return sid
        return None

    def room_volume(self):
        """客房音响当前音量（0-100）。返回 {"ok","volume","muted"}"""
        if not self.room_sink:
            try:
                self._resolve_sinks()
            except Exception:
                pass
        sid = self._sink_id_by_name(self.room_sink)
        if not sid:
            return {"ok": False, "volume": 0, "muted": False}
        try:
            out = (self._wpctl(["get-volume", sid]) or "").strip()
        except Exception:
            return {"ok": False, "volume": 0, "muted": False}
        m = re.search(r"Volume:\s*([\d.]+)", out)
        vol = int(round(float(m.group(1)) * 100)) if m else 0
        return {"ok": True, "volume": vol, "muted": "[MUTED]" in out}

    def set_room_volume(self, v):
        """设置客房音响音量 0-100。"""
        try:
            v = max(0, min(100, int(round(float(v)))))
        except Exception:
            return {"ok": False, "volume": 0}
        if not self.room_sink:
            try:
                self._resolve_sinks()
            except Exception:
                pass
        sid = self._sink_id_by_name(self.room_sink)
        if not sid:
            return {"ok": False, "volume": 0}
        try:
            self._wpctl(["set-volume", sid, "%.2f" % (v / 100.0)])
            self.log("[audio] 客房音响音量 -> %d%%" % v)
        except Exception as e:
            self.log("[audio] 设置客房音响音量失败: %s" % e)
            return {"ok": False, "volume": 0}
        return {"ok": True, "volume": v}

    # ---------- TTS ----------
    def wav_path(self, text):
        h = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
        return os.path.join(VOICE_DIR, "%s.wav" % h)

    def _cache_hit(self, text):
        """查缓存：新格式 .mp3（快）和旧格式 .wav 都认。"""
        base = self.wav_path(text)[:-4]
        for ext in (".mp3", ".wav"):
            p = base + ext
            if os.path.exists(p) and os.path.getsize(p) > 1000:
                return p
        return None

    def _net_ready(self, ttl=25.0):
        """公网可用性快检（缓存 ttl 秒）。

        断网时 edge-tts 会卡在连接/重试上（3 次 × 超时）→ 语音回复要等很久才 espeak。
        先 1.2s TCP 探测一次：不可达就跳过 edge-tts，直接本地 espeak（控制/开门照常）。
        """
        import socket
        now = time.time()
        if now - getattr(self, "_net_ts", 0.0) < ttl:
            return bool(getattr(self, "_net_ok", True))
        ok = False
        try:
            sk = socket.create_connection(("speech.platform.bing.com", 443), timeout=1.2)
            try:
                sk.close()
            except Exception:
                pass
            ok = True
        except Exception:
            ok = False
        self._net_ok = ok
        self._net_ts = now
        if not ok:
            self.log("[audio] 公网不可达：跳过 edge-tts，直接本地 espeak")
        return ok

    def net_status(self):
        ts = getattr(self, "_net_ts", 0.0)
        return {"online": bool(getattr(self, "_net_ok", True)),
                "checked_ago": (round(time.time() - ts, 1) if ts else None)}

    def _edge_api_mp3(self, text):
        """同进程调 edge_tts 的 Python API → 返回 mp3 字节。

        实测（K1 板）：子进程 `python -m edge_tts` 要 ~4.8s（还要 ffmpeg 0.7s 转 wav）；
        同进程 API 只要 ~1.7s，且 pw-play 能直接播 mp3 → 每次新句子省 ~3.5~4 秒。
        """
        import asyncio
        import edge_tts

        async def _collect():
            comm = edge_tts.Communicate(text, self.edge_voice)
            buf = bytearray()
            async for ch in comm.stream():
                if ch.get("type") == "audio":
                    buf.extend(ch["data"])
            return bytes(buf)

        try:
            # 2026-12-26：加 6s 超时。原来没有超时，网络半死时 asyncio.run 会一直挂着，
            # 堵死整个播报队列 → 之后所有 TTS 都没声音（15:29-15:39 的“音响不出声”）。
            return asyncio.run(asyncio.wait_for(_collect(), timeout=6.0))
        except asyncio.TimeoutError:
            self.log("[audio] edge-tts 超时 6s，放弃本次合成")
            self._edge_hang = True
            return None
        except Exception as e:
            self.log("[audio] edge-tts API 失败: %s" % str(e)[:120])
            return None

    def synth(self, text, force=False):
        """合成语音；已有缓存直接复用。

        优先 edge-tts（在线，中文自然；同进程 API，缓存 mp3），失败再 espeak 兜底。
        """
        base = self.wav_path(text)[:-4]
        if not force:
            hit = self._cache_hit(text)
            if hit:
                return hit

        # ---- 1) edge-tts（在线，中文自然）----
        if self.edge_tts and self._net_ready():
            mp3_path = base + ".mp3"
            for attempt in (1, 2, 3):
                self._edge_hang = False
                data = self._edge_api_mp3(text)
                if data and len(data) > 1000:
                    try:
                        with open(mp3_path, "wb") as f:
                            f.write(data)
                        return mp3_path
                    except Exception as e:
                        self.log("[audio] 写 mp3 缓存失败: %s" % str(e)[:80])
                        break
                if getattr(self, "_edge_hang", False):
                    break            # 超时了就别再重试，直接 espeak 兜底
                time.sleep(0.6)
            self.log("[audio] edge-tts 3 次都失败: %s" % text[:20])
            # 连续失败 → 25s 内不再重试 edge（避免每条语音都卡住）
            self._net_ok = False
            self._net_ts = time.time()

        # ---- 2) espeak 兜底（离线，音质差）----
        path = base + ".wav"
        if not self.ffmpeg:
            self.log("[audio] 缺少 ffmpeg，无法合成")
            return None
        # 不能写进 md5 缓存 path：否则 edge-tts 偶发失败一次，这句就永远缓存成 espeak 的坏音。
        # 写临时文件、不缓存，下次还会再试 edge-tts。
        if not self.espeak:
            return None
        import tempfile as _tf2
        raw = path + ".raw"
        fb = os.path.join(_tf2.gettempdir(), "tts_fb_" + os.path.basename(path))
        try:
            subprocess.run([self.espeak, "-v", "cmn", "-s", "150", "-p", "55",
                            "-w", raw, text], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        except Exception as e:
            self.log("[audio] tts failed: %s" % e)
            return None
        try:
            subprocess.run([self.ffmpeg, "-loglevel", "error", "-y", "-i", raw,
                            "-ar", "48000", "-ac", "1", fb], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            os.remove(raw)
            self.log("[audio] edge-tts 失败，降级 espeak（不缓存）: %s" % text[:18])
            return fb if os.path.exists(fb) else None
        except Exception as e:
            self.log("[audio] resample failed: %s" % e)
            return raw if os.path.exists(raw) else None

    def say(self, text, priority=False, sink=None):
        """sink=None 时走 kiosk 音响（一体机）；客房语音传 room_sink。"""
        if not text:
            return
        try:
            self._recent_said.append((time.time(), text))
            self._recent_said[:] = self._recent_said[-20:]
        except Exception:
            pass
        self._q.put(("say", text, sink))
        if priority:
            self.flush()

    def play_file(self, path, sink=None):
        if path and os.path.exists(path):
            self._q.put(("play", path, sink))

    def flush(self):
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        cur = self.playing
        if cur and cur.poll() is None:
            try:
                cur.terminate()
            except Exception:
                pass

    def _worker(self):
        while not self._stop:
            item = self._q.get()
            kind, val = item[0], item[1]
            sink = item[2] if len(item) > 2 else None
            try:
                _t0 = time.time()
                path = val if kind == "play" else self.synth(val)
                if kind == "say":
                    self.log("[audio] tts %.2fs %s" % (time.time() - _t0,
                                                       os.path.basename(path or "-")))
                if not path or not self.aplay:
                    continue
                if self.pwplay:
                    target = sink or self.kiosk_sink
                    cmd = [self.pwplay]
                    if target:
                        cmd += ["--target", target]
                    cmd.append(path)
                    if os.geteuid() == 0 and self.setpriv:
                        cmd = [self.setpriv, "--reuid=" + self.run_uid,
                               "--regid=" + self.run_uid, "--init-groups"] + cmd
                elif self.aplay:
                    cmd = [self.aplay, "-q", "-D", CARD, path]
                else:
                    continue
                env = dict(os.environ)
                env.setdefault("XDG_RUNTIME_DIR", "/run/user/" + self.run_uid)
                self.playing = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
                self.playing.wait(timeout=30)
            except Exception as e:
                self.log("[audio] play failed: %s" % e)
            finally:
                self.playing = None

    # ---------- 录音 ----------
    def record(self, seconds=4, path=None):
        if not self.arecord:
            return None
        path = path or os.path.join(VOICE_DIR, "mic_%d.wav" % int(os.times().elapsed))
        try:
            subprocess.run([self.arecord, "-q", "-D", CARD, "-f", "S16_LE", "-r", "16000",
                            "-c", "1", "-d", str(seconds), path],
                           timeout=seconds + 10, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return path
        except Exception as e:
            self.log("[audio] record failed: %s" % e)
            return None

    def info(self):
        cards = []
        try:
            with open("/proc/asound/cards", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("---"):
                        cards.append(line)
        except Exception:
            pass
        return {"ok": bool(cards), "cards": cards, "tts": bool(self.espeak),
                "alsa": CARD, "player": ("pw-play" if self.pwplay else "aplay")}
