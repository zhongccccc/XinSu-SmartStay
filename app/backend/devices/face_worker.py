#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人脸核验 worker 子进程（K1 性能优化 B 项）。

为什么单独一个进程：
  - `spacemit_ort` 会全局改写 onnxruntime 的会话创建；在主进程（还跑着 ASR 等）里 import
    会让人脸模块加载失败（cls_8 报错，之前踩过）。
  - SpacemiT EP 会话会独占 AI core，单独进程里只开一个 EP 会话，不影响语音/检测。
本进程：YuNet 320 检测（CPU）+ ArcFace 特征（SpacemiT EP 优先，失败自动回退 CPU）。

协议：stdin/stdout 上 4 字节大端长度 + pickle。
"""
import os
import pickle
import struct
import sys
import time
import traceback

HOME = os.environ.get("ZHIKONG_FACE_HOME", "/opt/zhikong/face")
if HOME not in sys.path:
    sys.path.insert(0, HOME)


def log(*a):
    try:
        sys.stderr.write("[face-worker] " + " ".join(str(x) for x in a) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def read_msg(f):
    h = f.read(4)
    if not h or len(h) < 4:
        return None
    n = struct.unpack(">I", h)[0]
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return pickle.loads(buf)


def write_msg(f, obj):
    b = pickle.dumps(obj, protocol=4)
    f.write(struct.pack(">I", len(b)))
    f.write(b)
    f.flush()


STATE = {"v": None, "ep": "cpu", "cfg": None, "id_cache": {}, "load_s": None}


def _load(use_ep=True):
    from facekit.config import Config
    from facekit.pipeline import FaceVerifier

    cfg = Config.load(os.path.join(HOME, "config.yaml"))
    t0 = time.time()
    # 先在“干净”的 onnxruntime 里建好 CPU 会话（YuNet 320 检测）；之后再 import spacemit_ort
    v = FaceVerifier(cfg)
    load_s = round(time.time() - t0, 2)
    ep = "cpu"
    if use_ep:
        try:
            import spacemit_ort  # noqa: F401  （必须在 CPU 会话建好之后 import）
            from facekit.embedder import ArcFaceEmbedder

            emb_ep = ArcFaceEmbedder(
                cfg.resolve(cfg.models.arcface),
                providers=["SpaceMITExecutionProvider", "CPUExecutionProvider"],
                num_threads=int(cfg.runtime.num_threads),
            )
            v.embedder = emb_ep
            ep = "spacemit-ep"
            log("SpacemiT EP embedder 就绪")
        except Exception as e:  # EP 不可用 → 回退 CPU
            log("EP 不可用，回退 CPU:", type(e).__name__, e)
            ep = "cpu"
    STATE.update(v=v, ep=ep, cfg=cfg, load_s=load_s)
    # 预热一次（避免第一次核验卡住）
    try:
        import numpy as np
        blank = np.zeros((112, 112, 3), np.uint8)
        v.verify(blank, [blank])
    except Exception:
        pass
    return {"ok": True, "ep": ep, "load_s": load_s,
            "model": cfg.models.yunet, "providers": cfg.runtime.providers}


def embed_id(id_path, key=None):
    """算证件照特征（带缓存，只留最近一张）。返回 numpy 数组或 None。"""
    v = STATE["v"]
    if v is None or not id_path:
        return None
    cache_key = key or id_path
    hit = STATE["id_cache"].get(cache_key)
    if hit is not None:
        return hit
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
    STATE["id_cache"] = {cache_key: ext.embedding}
    log("证件照特征已算好 %.0fms" % ((time.time() - t0) * 1000))
    return ext.embedding


def do_verify(req):
    v = STATE["v"]
    if v is None:
        return {"ok": False, "decision": "error", "score": 0.0,
                "reason": "worker 未加载模型", "ms": 0}
    frames = req.get("frames") or []
    id_path = req.get("id_path")
    id_key = req.get("id_key")
    id_bgr = req.get("id_bgr")

    t0 = time.time()
    id_emb = None
    id_cached = False
    if id_path:
        try:
            id_emb = embed_id(id_path, id_key or id_path)
            id_cached = id_emb is not None
        except Exception:
            id_emb = None
    try:
        vf = getattr(v, "verify_fast", None) or v.verify
        if id_emb is not None:
            r = vf(id_bgr, frames, id_embedding=id_emb)
        else:
            r = vf(id_bgr, frames)
    except Exception as e:
        return {"ok": False, "decision": "error", "score": 0.0,
                "reason": "比对异常：%s: %s" % (type(e).__name__, e),
                "ms": int((time.time() - t0) * 1000)}

    ms = int((time.time() - t0) * 1000)
    decision = getattr(r, "decision", None) or "error"
    score = float(getattr(r, "score", 0.0) or 0.0)
    frs = getattr(r, "frames", []) or []
    reason = ""
    for f in frs:
        why = getattr(f, "reason", "") or (f.get("reason") if isinstance(f, dict) else "")
        if why:
            reason = why
            break
    if not reason:
        reason = getattr(r, "reason", "") or ""
    errs = []
    for f in frs:
        e = getattr(f, "error", "") or ""
        if e:
            errs.append(e)
    if errs and all("未检测到人脸" in e for e in errs):
        reason = "画面里没有检测到人脸，请正对摄像头、让脸部占满取景框"
    elif errs:
        reason = "画面质量不达标：" + errs[0]
    valid_scores = []
    for f in frs:
        sc = getattr(f, "score", None)
        if sc is not None:
            valid_scores.append(round(float(sc), 3))
    lat = getattr(r, "latency_ms", {}) or {}
    return {
        "ok": decision == "pass",
        "decision": decision,
        "score": round(score, 4),
        "reason": reason,
        "ms": ms,
        "frames": len(frs),
        "valid": len(valid_scores),
        "scores": valid_scores,
        "latency": {k: round(vv, 1) for k, vv in lat.items()},
        "id_cached": id_cached,
        "worker": True,
        "ep": STATE["ep"],
    }


def main():
    fin = sys.stdin.buffer
    fout = sys.stdout.buffer
    # 预热/加载可以放在第一次请求里（也支持 op=warmup 显式触发）
    while True:
        try:
            req = read_msg(fin)
        except Exception:
            log("read error:", traceback.format_exc()[:500])
            break
        if req is None:
            break
        op = req.get("op")
        try:
            if op == "warmup":
                if STATE["v"] is None:
                    res = _load(use_ep=req.get("use_ep", True))
                else:
                    res = {"ok": True, "ep": STATE["ep"], "load_s": STATE["load_s"]}
            elif op == "precompute":
                if STATE["v"] is None:
                    _load()
                e = embed_id(req.get("id_path"), req.get("key"))
                res = {"ok": e is not None}
            elif op == "verify":
                if STATE["v"] is None:
                    _load()
                res = do_verify(req)
            elif op == "status":
                res = {"ok": True, "ep": STATE["ep"], "load_s": STATE["load_s"],
                       "model": (STATE["cfg"].models.yunet if STATE["cfg"] else None)}
            else:
                res = {"ok": False, "error": "unknown op %r" % (op,)}
        except Exception:
            log("op %r failed: %s" % (op, traceback.format_exc()[:800]))
            res = {"ok": False, "decision": "error", "score": 0.0,
                   "reason": "worker 内部错误", "ms": 0, "error": traceback.format_exc()[:300]}
        write_msg(fout, res)


if __name__ == "__main__":
    main()
