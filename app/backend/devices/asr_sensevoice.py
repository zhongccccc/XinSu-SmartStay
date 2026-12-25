# -*- coding: utf-8 -*-
"""本地语音识别：SenseVoice（NPU/CPU 可选）。

相比 whisper.cpp（1 秒音频要 400 多秒），SenseVoice 是非自回归模型，
实测 4~5 秒就能识别一句话，中文准确率也好得多。

模型来自 SpaceMiT 官方示例 /opt/asr-llm-tts/src/asr/models。
"""
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave


class SenseVoiceASR:
    def __init__(self, home='/opt/asr-llm-tts', log=print, enabled=True):
        self.home = home
        self.log = log
        self.enabled = enabled
        self._model = None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._err = None
        self._cur_proc = None         # 当前 pw-record 进程（供 abort 打断）
        if enabled:
            threading.Thread(target=self._load, daemon=True, name="asr-load").start()

    # ---------- 模型加载（后台，避免拖慢启动）----------
    def _load(self):
        try:
            import sys
            if self.home not in sys.path:
                sys.path.insert(0, self.home)
            os.environ.setdefault('ASR_EP', 'cpu')
            # 不要初始化 spacemit_ort：它会全局改写 onnxruntime 的会话创建，
            # 导致同一进程里的人脸模块加载失败（cls_8 报错）。ASR 走 CPU 即可。
            from src.asr import AsrModel
            t0 = time.time()
            self._model = AsrModel()
            self.log("[asr] SenseVoice 就绪，加载耗时 %.1fs" % (time.time() - t0))
        except Exception as e:
            self._err = str(e)[:200]
            self.log("[asr] 加载失败: %s" % e)
        finally:
            self._ready.set()

    @property
    def ready(self):
        return self._model is not None

    def status(self):
        return {"engine": "sensevoice", "ready": self.ready,
                "loading": not self._ready.is_set(), "error": self._err}

    # ---------- 录音 ----------
    def pick_mic(self):
        """备用：优先选 PCM2902（真麦克风），否则第一个 USB 声卡。"""
        try:
            out = subprocess.run(['arecord', '-l'], capture_output=True, text=True, timeout=4).stdout
            lines = [l for l in out.splitlines() if l.startswith('card ')]
            for pref in ('PCM2902', 'PnP', 'USB'):
                for line in lines:
                    if pref.lower() in line.lower():
                        card = line.split(':')[0].replace('card ', '').strip()
                        return 'plughw:%s,0' % card
            if lines:
                card = lines[0].split(':')[0].replace('card ', '').strip()
                return 'plughw:%s,0' % card
        except Exception:
            pass
        return 'default'

    # ---------- 麦克风设备 ----------
    def _wpctl(self, args):
        """以桌面用户身份跑 wpctl（PipeWire 会话属于 uid 1000）。"""
        cmd = ['wpctl'] + args
        if os.geteuid() == 0 and shutil.which('setpriv'):
            cmd = ['setpriv', '--reuid=1000', '--regid=1000', '--init-groups'] + cmd
        env = dict(os.environ)
        env.setdefault('XDG_RUNTIME_DIR', '/run/user/1000')
        try:
            return subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=4, env=env).stdout
        except Exception:
            return ''

    def _mic_target(self):
        """返回真麦克风（C-Media PCM2902）source 的 node.name；找不到返回空（用默认 source）。

        不能依赖 PipeWire 默认 source：插了两只 Jieli USB 音响后，默认 source 会变成
        音响自带的麦（几乎没声音），导致 ASR 一直「没检测到说话 / 麦克风录音失败」。
        """
        try:
            from ..config import CONF
            match = ((CONF or {}).get("audio") or {}).get("mic_match")
        except Exception:
            match = None
        if match is None:
            match = 'C-Media'
        if not match:
            return ''
        out = self._wpctl(['status'])
        if not out:
            return ''
        ids = []
        in_src = False
        for line in out.splitlines():
            if 'Sources:' in line:
                in_src = True
                continue
            if in_src and ('Source endpoints' in line or 'Streams:' in line
                           or 'Clients:' in line):
                break
            if in_src:
                m = re.search(r'(\d+)\.\s+', line)
                if m:
                    ids.append(m.group(1))
        for sid in ids:
            insp = self._wpctl(['inspect', sid])
            m = re.search(r'node\.name\s*=\s*"([^"]+)"', insp or '')
            if m and match.lower() in m.group(1).lower():
                return m.group(1)
        return ''

    def abort(self):
        """打断当前进行中的录音（让出麦克风时用）——终止 pw-record，read 立即返回。"""
        p = getattr(self, '_cur_proc', None)
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass

    def record(self, seconds=2.5, path=None):
        """录音：说完自动停，并且裁掉前后静音——只把人声那段送去识别。

        识别耗时和音频长度几乎线性相关（1 秒→1.2 秒，4 秒→3 秒），
        所以裁掉静音能明显提速。
        """
        path = path or tempfile.mktemp(suffix='.wav')
        env = dict(os.environ)
        env.setdefault('XDG_RUNTIME_DIR', '/run/user/1000')
        rate = 16000
        frame = int(rate * 0.1)          # 100ms 一帧
        max_total = float(seconds) + 2.5 # 最长录音
        silence_need = 0.5               # 静音多久算说完
        min_speech = 0.3                 # 至少说这么久才算有效
        thresh = 0.020                   # 人声能量阈值

        try:
            _cmd = ['pw-record', '--rate', str(rate), '--channels', '1',
                    '--format', 's16']
            _mic = self._mic_target()
            if _mic:
                _cmd += ['--target', _mic]
            _cmd.append('-')
            proc = subprocess.Popen(
                _cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._cur_proc = proc
        except Exception as e:
            self.log("[asr] pw-record 启动失败(%s)，改用 arecord" % e)
            proc = None

        if proc is not None:
            import array
            import math
            frames = []
            levels = []
            spoke = 0.0
            silent = 0.0
            total = 0.0
            try:
                while total < max_total:
                    chunk = proc.stdout.read(frame * 2)
                    if not chunk or len(chunk) < frame:
                        break
                    frames.append(chunk)
                    total += 0.1
                    a = array.array('h')
                    a.frombytes(chunk)
                    rms = math.sqrt(sum(v * v for v in a) / max(1, len(a))) / 32768.0
                    levels.append(rms)
                    if rms > thresh:
                        spoke += 0.1
                        silent = 0.0
                    elif spoke > min_speech:
                        silent += 0.1
                        if silent >= silence_need:
                            break
            finally:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                self._cur_proc = None

            if frames and spoke >= min_speech:
                # 裁掉开头静音（保留 0.2 秒预卷）和结尾静音
                first = next((i for i, v in enumerate(levels) if v > thresh), 0)
                start_i = max(0, first - 2)
                last = len(levels) - 1
                while last > start_i and levels[last] <= thresh:
                    last -= 1
                end_i = min(len(frames), last + 4)      # 尾部留 0.3 秒
                pcm = b''.join(frames[start_i:end_i])
                kept = (end_i - start_i) * 0.1
                try:
                    import wave as _w
                    with _w.open(path, 'wb') as dst:
                        dst.setnchannels(1)
                        dst.setsampwidth(2)
                        dst.setframerate(rate)
                        dst.writeframes(pcm)
                    self.log("[asr] 录音 %.1fs / 裁后人声 %.1fs" % (total, kept))
                    return path
                except Exception as e:
                    self.log("[asr] 写 wav 失败: %s" % e)
            self.log("[asr] 没检测到说话（%.1fs）" % total)
            self._last_fail = "no-speech"
            return None

        # ---- 兜底：固定时长 arecord ----
        dev = self.pick_mic()
        cmd = ['arecord', '-q', '-D', dev, '-f', 'S16_LE', '-r', '16000',
               '-c', '1', '-d', str(int(seconds)), path]
        try:
            subprocess.run(cmd, timeout=seconds + 8, check=True)
            return path
        except Exception as e:
            self.log("[asr] 录音失败: %s" % e)
            self._last_fail = "record-fail"
            return None

    # ---------- 识别 ----------
    def transcribe(self, wav_path):
        if not self.ready:
            return ""
        with self._lock:
            try:
                text = self._model(wav_path)
            except Exception as e:
                self.log("[asr] 识别失败: %s" % e)
                return ""
        text = (text or '').strip()
        # 过滤明显的噪声输出：没有中文、又很短，基本是听错的环境声
        cjk = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
        if len(text) < 2 or cjk < 2:
            self.log("[asr] 丢弃疑似噪声结果: %r" % text)
            return ""
        return text

    def listen(self, seconds=3.5):
        """兼容旧接口：返回 (ok, 文本或错误说明)。"""
        if not self.enabled:
            return False, "语音识别已禁用"
        if self._err:
            return False, "语音识别加载失败：%s" % self._err
        if not self._ready.is_set():
            return False, "语音识别正在加载，请稍候几秒再说"
        if not self.ready:
            return False, "语音识别未就绪"
        wav = self.record(seconds)
        if not wav:
            if getattr(self, "_last_fail", "") == "no-speech":
                return False, "没听清，请再说一次"
            return False, "麦克风录音失败"
        t0 = time.time()
        text = self.transcribe(wav)
        self.log("[asr] %.2fs -> %r" % (time.time() - t0, text))
        try:
            os.unlink(wav)
        except OSError:
            pass
        if not text:
            return False, "没听清，请再说一遍"
        return True, text

    def available(self):
        """兼容旧接口：(是否可用, 原因)。"""
        if not self.enabled:
            return False, "语音识别已禁用"
        if self._err:
            return False, "加载失败：%s" % self._err
        if not self._ready.is_set():
            return False, "正在加载模型"
        return (True, "") if self.ready else (False, "未就绪")
