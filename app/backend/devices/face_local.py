"""本机人脸比对：封装 /opt/zhikong/face 下的 face_verify_k1。

一体机侧只依赖这一个类：
    v = LocalFaceVerifier()
    if v.available():
        r = v.verify(id_bgr, [frame1, frame2, frame3])
        # r = {"ok": True, "decision": "pass", "score": 0.61, "reason": "", "ms": 1450}
"""

from __future__ import annotations

import os
import pickle
import select
import struct
import subprocess
import sys
import threading
import time

import numpy as np


def scores_ok(errs):
    return False


class FaceWorkerClient:
    """与 face_worker.py 子进程通讯（4 字节大端长度 + pickle）。

    人脸核验放到独立进程：320 YuNet 检测 + SpacemiT EP 加速的特征提取（避免 spacemit_ort
    在语音主进程里全局改写 onnxruntime、以及 EP 独占 AI core 影响 ASR）。
    """

    def __init__(self, home, log=print):
        self.home = home
        self.log = log
        self.proc = None
        self.lock = threading.RLock()
        self.worker_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "face_worker.py")
        self.log_path = os.path.join(
            os.environ.get("ZHIKONG_HOME", "/opt/zhikong"), "logs", "face_worker.log")

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, timeout=300):
        if self.alive():
            return True
        env = dict(os.environ)
        env.setdefault("ZHIKONG_FACE_HOME", self.home)
        try:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        except Exception:
            pass
        try:
            logf = open(self.log_path, "ab", buffering=0)
        except Exception:
            logf = subprocess.DEVNULL
        self.proc = subprocess.Popen(
            [sys.executable, self.worker_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=logf,
            bufsize=0, env=env, close_fds=True)
        self._logf = logf
        try:
            r = self.request({"op": "warmup"}, timeout=timeout, _no_start=True)
            self.log("[face] worker 就绪: ep=%s 模型加载 %.2fs"
                     % (r.get("ep"), r.get("load_s") or 0))
            return True
        except Exception:
            self.kill()
            raise

    def _read_exact(self, n, deadline):
        buf = b""
        while len(buf) < n:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError("face worker timeout")
            r, _, _ = select.select([self.proc.stdout], [], [], rem)
            if not r:
                raise TimeoutError("face worker timeout")
            chunk = os.read(self.proc.stdout.fileno(), n - len(buf))
            if not chunk:
                raise EOFError("face worker closed")
            buf += chunk
        return buf

    def _roundtrip(self, obj, timeout=180):
        payload = pickle.dumps(obj, protocol=4)
        self.proc.stdin.write(struct.pack(">I", len(payload)))
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()
        hdr = self._read_exact(4, time.time() + timeout)
        n = struct.unpack(">I", hdr)[0]
        body = self._read_exact(n, time.time() + timeout)
        return pickle.loads(body)

    def request(self, obj, timeout=180, _no_start=False):
        with self.lock:
            if not self.alive():
                if _no_start:
                    raise RuntimeError("worker not running")
                self.start()
            return self._roundtrip(obj, timeout)

    def kill(self):
        p = self.proc
        self.proc = None
        if p is not None:
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=3)
            except Exception:
                pass


class LocalFaceVerifier:
    def __init__(self, home="/opt/zhikong/face", config="config.yaml", log=print):
        self.home = home
        self.config_path = os.path.join(home, config)
        self.log = log
        self._verifier = None
        self._err = ""
        self._lk = threading.Lock()
        self._loaded = False
        self._id_cache = {}          # path -> (embedding, 时间戳)
        self._id_lock = threading.Lock()
        # 独立 worker 进程（320 检测 + SpacemiT EP 特征）；不可用时回退进程内
        self._worker = None
        self._worker_bad_until = 0.0
        self._wlock = threading.Lock()
        try:
            import atexit
            atexit.register(self._kill_worker)
        except Exception:
            pass

    # ---------- worker 进程 ----------
    def _worker_wanted(self):
        v = os.environ.get("ZHIKONG_FACE_WORKER", "1").strip().lower()
        if v in ("0", "false", "off", "no"):
            return False
        return os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                           "face_worker.py"))

    def _kill_worker(self):
        w = self._worker
        self._worker = None
        if w is not None:
            try:
                w.kill()
            except Exception:
                pass

    def _ensure_worker(self):
        with self._wlock:
            if self._worker is not None and self._worker.alive():
                return self._worker
            if self._worker is not None:
                try:
                    self._worker.kill()
                except Exception:
                    pass
                self._worker = None
            if time.time() < self._worker_bad_until:
                return None
            try:
                w = FaceWorkerClient(self.home, self.log)
                w.start()
                self._worker = w
                return w
            except Exception as e:
                self.log("[face] worker 启动失败（回退进程内）: %s: %s"
                         % (type(e).__name__, e))
                self._worker_bad_until = time.time() + 60
                self._worker = None
                return None

    def worker_status(self):
        w = self._worker
        if w is not None and w.alive():
            try:
                return w.request({"op": "status"}, timeout=10)
            except Exception:
                return {"ok": False}
        return {"ok": False, "wanted": self._worker_wanted()}

    # ---------- 就绪判断 ----------
    def available(self):
        return os.path.exists(self.config_path) and os.path.isdir(os.path.join(self.home, "facekit"))

    def _load(self):
        if self._loaded:
            return self._verifier
        with self._lk:
            if self._loaded:
                return self._verifier
            try:
                if self.home not in sys.path:
                    sys.path.insert(0, self.home)
                from facekit.config import Config
                from facekit.pipeline import FaceVerifier

                t0 = time.time()
                cfg = Config.load(self.config_path)
                self._verifier = FaceVerifier(cfg)
                self._loaded = True
                self.log("[face] 模型加载完成 %.1fs" % (time.time() - t0))
            except Exception as e:
                self._err = "%s: %s" % (type(e).__name__, e)
                self.log("[face] 加载失败 %s" % self._err)
                self._loaded = True
                self._verifier = None
        return self._verifier

    # ---------- 比对 ----------

    def embed_id(self, id_path, key=None):
        """算证件照特征（带缓存）。返回 numpy 数组或 None。"""
        if not id_path:
            return None
        cache_key = key or id_path
        with self._id_lock:
            hit = self._id_cache.get(cache_key)
            if hit is not None:
                return hit

        v = self._load()
        if v is None:
            return None
        try:
            import cv2 as _cv
            img = _cv.imread(id_path)
            if img is None:
                return None
            h, w = img.shape[:2]
            if min(h, w) < 240:
                f = 400.0 / min(h, w)
                img = _cv.resize(img, (int(w * f), int(h * f)), interpolation=_cv.INTER_CUBIC)
            t0 = time.time()
            ext = v.embed_id_photo(img)
            with self._id_lock:
                self._id_cache = {cache_key: ext.embedding}   # 只留最近一张
            self.log("[face] 证件照特征已算好 %.0fms" % ((time.time() - t0) * 1000))
            return ext.embedding
        except Exception as e:
            self.log("[face] 证件照特征计算失败: %s: %s" % (type(e).__name__, e))
            return None

    def precompute_id(self, id_path, key=None):
        """后台预热（刷卡后调用）。"""
        import threading as _t

        def _run():
            try:
                if self._worker_wanted():
                    w = self._ensure_worker()
                    if w is not None:
                        w.request({"op": "precompute", "id_path": id_path, "key": key},
                                  timeout=180)
                        return
                self.embed_id(id_path, key=key)
            except Exception as e:
                self.log("[face] 预计算证件照特征失败: %s: %s" % (type(e).__name__, e))

        _t.Thread(target=_run, daemon=True).start()

    def verify(self, id_bgr, live_frames, id_path=None, id_key=None):
        # 优先走独立 worker 进程（320 YuNet + SpacemiT EP），失败回退进程内
        if self._worker_wanted():
            w = self._ensure_worker()
            if w is not None:
                try:
                    r = w.request({"op": "verify", "frames": live_frames,
                                   "id_path": id_path, "id_key": id_key,
                                   "id_bgr": id_bgr}, timeout=180)
                    if isinstance(r, dict) and r.get("decision"):
                        return r
                    self.log("[face] worker 返回异常: %r" % (r,))
                except Exception as e:
                    self.log("[face] worker 调用失败，回退进程内: %s: %s"
                             % (type(e).__name__, e))
                    self._kill_worker()
        v = self._load()
        if v is None:
            return {"ok": False, "decision": "error", "score": 0.0,
                    "reason": "比对模块不可用：" + self._err, "ms": 0}

        t0 = time.time()
        # 优先用「刷身份证后后台预计算」的证件照特征（_id_cache 命中）；
        # 命中就不必再对证件照做一次 检测+对齐+特征提取（省 ~0.5s）。
        id_emb = None
        id_cached = False
        if id_path:
            try:
                id_emb = self.embed_id(id_path, key=id_key or id_path)
                id_cached = id_emb is not None
            except Exception:
                id_emb = None
        try:
            # verify_fast：首帧+末帧做检测（中间帧复用关键点），比逐帧检测省 ~0.4s
            _vf = getattr(v, "verify_fast", None) or v.verify
            if id_emb is not None:
                r = _vf(id_bgr, live_frames, id_embedding=id_emb)
            else:
                r = _vf(id_bgr, live_frames)
        except Exception as e:
            return {"ok": False, "decision": "error", "score": 0.0,
                    "reason": "比对异常：%s: %s" % (type(e).__name__, e),
                    "ms": int((time.time() - t0) * 1000)}

        ms = int((time.time() - t0) * 1000)
        decision = getattr(r, "decision", None) or "error"
        score = float(getattr(r, "score", 0.0) or 0.0)
        frames = getattr(r, "frames", []) or []
        reason = ""
        for f in frames:
            why = getattr(f, "reason", "") or (f.get("reason") if isinstance(f, dict) else "")
            if why:
                reason = why
                break
        if not reason:
            reason = getattr(r, "reason", "") or ""
        # 区分「没检测到人脸」与「质量不合格」，给客人更准确的提示
        errs = []
        for f in frames:
            e = getattr(f, "error", "") or ""
            if e:
                errs.append(e)
        if errs and all("未检测到人脸" in e for e in errs):
            reason = "画面里没有检测到人脸，请正对摄像头、让脸部占满取景框"
        elif errs and not scores_ok(errs):
            reason = "画面质量不达标：" + errs[0]
        # 有效帧（通过质量门控、算出相似度的帧）
        valid_scores = []
        for f in frames:
            sc = getattr(f, "score", None)
            if sc is not None:
                valid_scores.append(round(float(sc), 3))
        return {
            "ok": decision == "pass",
            "decision": decision,            # pass / retry / review / error
            "score": round(score, 4),
            "reason": reason,
            "ms": ms,
            "frames": len(frames),
            "valid": len(valid_scores),
            "scores": valid_scores,
            "latency": {k: round(v, 1) for k, v in
                        (getattr(r, "latency_ms", {}) or {}).items()},
            "id_cached": id_cached,
        }

    def warmup(self):
        """启动时预热，避免第一次核验卡住。"""
        if not self.available():
            return False
        if self._worker_wanted() and self._ensure_worker() is not None:
            return True          # worker 已加载模型并预热
        v = self._load()
        if v is None:
            return False
        try:
            blank = np.zeros((112, 112, 3), np.uint8)
            v.verify(blank, [blank])
            return True
        except Exception:
            return False
