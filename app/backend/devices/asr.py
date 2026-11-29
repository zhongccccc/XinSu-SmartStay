# -*- coding: utf-8 -*-
"""语音识别：whisper.cpp 命令行 + arecord 录音。

链路：arecord 录 16k 单声道 WAV -> whisper-cli -l zh -> 文本
用命令行而不是 Python 绑定，是为了少一层编译依赖（RISC-V 上编译很贵）。
"""
import glob
import os
import re
import subprocess
import tempfile
import time


class LocalASR:
    def __init__(self, bin_path="", model_path="", log=print, threads=6):
        self.log = log
        self.bin_path = bin_path
        self.model_path = model_path
        self.threads = threads

    def available(self):
        return bool(self.bin_path) and os.path.exists(self.bin_path) \
            and bool(self.model_path) and os.path.exists(self.model_path)

    def status(self):
        return {"ok": self.available(),
                "bin": os.path.basename(self.bin_path or ""),
                "model": os.path.basename(self.model_path or "")}

    # ---------- 录音 ----------
    @staticmethod
    def pick_mic():
        """返回 ALSA 录音设备，优先 USB 声卡。"""
        try:
            out = subprocess.run(["arecord", "-l"], capture_output=True,
                                 text=True, timeout=5).stdout
        except Exception:
            return "plughw:0,0"
        best = None
        for line in out.splitlines():
            m = re.match(r"card (\d+):.*device (\d+):", line)
            if not m:
                continue
            card, dev = m.group(1), m.group(2)
            if "usb" in line.lower():
                return "plughw:%s,%s" % (card, dev)
            best = best or "plughw:%s,%s" % (card, dev)
        return best or "plughw:0,0"

    def record(self, seconds=4.0, path=None):
        """录一段 WAV，返回路径；失败返回 None。"""
        path = path or tempfile.mktemp(suffix=".wav", prefix="asr_")
        mic = self.pick_mic()
        cmd = ["arecord", "-D", mic, "-f", "S16_LE", "-r", "16000", "-c", "1",
               "-d", str(int(round(seconds))), path]
        try:
            subprocess.run(cmd, capture_output=True, timeout=seconds + 8, check=False)
        except Exception as e:
            self.log("[asr] 录音失败: %s" % e)
            return None
        if not os.path.exists(path) or os.path.getsize(path) < 2000:
            self.log("[asr] 录音文件为空")
            return None
        return path

    # ---------- 识别 ----------
    def transcribe(self, wav_path, lang="zh"):
        if not self.available():
            return False, "语音识别未就绪"
        base = os.path.splitext(wav_path)[0]
        cmd = [self.bin_path, "-m", self.model_path, "-f", wav_path,
               "-l", lang, "-t", str(self.threads), "-nt", "-otxt", "-of", base]
        t0 = time.time()
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
        except Exception as e:
            return False, "识别超时：%s" % e
        txt_path = base + ".txt"
        text = ""
        if os.path.exists(txt_path):
            with open(txt_path, encoding="utf-8", errors="replace") as f:
                text = f.read().strip()
        if not text:
            err = (r.stderr or b"").decode("utf-8", "replace")[-120:]
            return False, "没听清（%s）" % (err or "空结果")
        # 去掉 [BLANK_AUDIO]、(掌声) 这类标记
        text = re.sub(r"[\[\(][^\]\)]*[\]\)]", "", text).strip()
        if not text:
            return False, "没听清，请再说一次"
        self.log("[asr] %s -> %s (%.1fs)" % (os.path.basename(wav_path), text, time.time() - t0))
        return True, text

    def listen(self, seconds=4.0, lang="zh"):
        """录 + 识别，一步到位。"""
        wav = self.record(seconds)
        if not wav:
            return False, "麦克风没有录到声音"
        try:
            return self.transcribe(wav, lang=lang)
        finally:
            for p in glob.glob(os.path.splitext(wav)[0] + "*"):
                try:
                    os.remove(p)
                except Exception:
                    pass
