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

from ..config import VOICE_DIR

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
            if line.strip().startswith("*"):
                cur_default = m.group(1)
            if "usb" in m.group(2).lower():
                usb_id = m.group(1)
        if not usb_id:
            return False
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
                ok = self._ensure_usb_sink()
            except Exception:
                ok = False
            time.sleep(8 if not ok else 60)

    # ---------- TTS ----------
    def wav_path(self, text):
        h = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
        return os.path.join(VOICE_DIR, "%s.wav" % h)

    def synth(self, text, force=False):
        """合成语音；已有缓存则直接复用。

        优先用 edge-tts（微软在线语音，中文自然），失败再退回 espeak。
        espeak 的 cmn 音色实测读不出正确中文（会被读成英文音节），只当兜底。
        统一重采样到 48kHz 单声道（ES8326 不接受 22.05kHz 直出）。
        """
        path = self.wav_path(text)
        if os.path.exists(path) and os.path.getsize(path) > 1000 and not force:
            return path
        if not self.ffmpeg:
            self.log("[audio] 缺少 ffmpeg，无法合成")
            return None

        # ---- 1) edge-tts（在线，中文自然）----
        if self.edge_tts:
            import tempfile as _tf
            mp3 = os.path.join(_tf.gettempdir(), os.path.basename(path) + ".mp3")
            # 子进程必须用系统包，不能被 HOME 指向的用户目录里的旧版本顶掉
            env = dict(os.environ)
            env['PYTHONNOUSERSITE'] = '1'
            env['HOME'] = '/root'
            for attempt in (1, 2):
                try:
                    r = subprocess.run([sys.executable, "-m", "edge_tts",
                                        "--voice", self.edge_voice,
                                        "--text", text, "--write-media", mp3],
                                       capture_output=True, text=True, timeout=40, env=env)
                    if r.returncode != 0:
                        self.log("[audio] edge-tts 返回 %s: %s"
                                 % (r.returncode, (r.stderr or "")[:120]))
                        continue
                    if os.path.exists(mp3) and os.path.getsize(mp3) > 1000:
                        out = path
                        try:
                            if not os.access(os.path.dirname(path), os.W_OK):
                                out = os.path.join(_tf.gettempdir(), os.path.basename(path))
                        except Exception:
                            out = path
                        subprocess.run([self.ffmpeg, "-loglevel", "error", "-y", "-i", mp3,
                                        "-ar", "48000", "-ac", "1", out], check=True,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       timeout=20)
                        try:
                            os.remove(mp3)
                        except OSError:
                            pass
                        if os.path.exists(out):
                            return out
                except Exception as e:
                    self.log("[audio] edge-tts 第%d次失败: %s" % (attempt, str(e)[:100]))

        # ---- 2) espeak 兜底（离线）----
        if not self.espeak:
            return None
        raw = path + ".raw"
        try:
            subprocess.run([self.espeak, "-v", "cmn", "-s", "150", "-p", "55",
                            "-w", raw, text], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        except Exception as e:
            self.log("[audio] tts failed: %s" % e)
            return None
        try:
            subprocess.run([self.ffmpeg, "-loglevel", "error", "-y", "-i", raw,
                            "-ar", "48000", "-ac", "1", path], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            os.remove(raw)
            return path if os.path.exists(path) else None
        except Exception as e:
            self.log("[audio] resample failed: %s" % e)
            return raw if os.path.exists(raw) else None

    def say(self, text, priority=False):
        if not text:
            return
        self._q.put(("say", text))
        if priority:
            self.flush()

    def play_file(self, path):
        if path and os.path.exists(path):
            self._q.put(("play", path))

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
            kind, val = self._q.get()
            try:
                path = val if kind == "play" else self.synth(val)
                if not path or not self.aplay:
                    continue
                if self.pwplay:
                    cmd = [self.pwplay, path]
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
