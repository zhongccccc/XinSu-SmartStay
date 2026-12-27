# -*- coding: utf-8 -*-
"""证件照清理回归（2026-12-27）

覆盖：
  A. back() 回退到 ident / idle（重新读卡 / 回待机）→ 旧证件照立即删、路径清空；
  B. back() 回退到 face（room→face，还要继续核验）→ 证件照保留，不能删；
  C. 启动清理 _cleanup_stale_photos()：清掉 idphotos/id_*.jpg、photos/face_*.jpg（含 .png），
     其它文件不动；清理数量写 audit。

跑法：python3 /opt/zhikong/app/tools/test_privacy_purge.py
"""
import os
import shutil
import sys
import tempfile

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_business_rules import new_ctrl            # noqa: E402  （隔离 ctrl：内存库 + 假设备）
import backend.main as M                            # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        print("  FAIL  " + name + (("  | " + str(extra)) if extra else ""))


def _tmp_photo():
    fd, p = tempfile.mkstemp(suffix=".jpg")
    os.write(fd, b"fake-id-photo")
    os.close(fd)
    return p


def main():
    # ---------- A. back() → ident / idle：必须删 ----------
    ctrl, db, lock, audio = new_ctrl()
    p = _tmp_photo()
    ctrl.id_photo_path = p
    with ctrl._lk:
        ctrl.state["step"] = "face"
    ctrl.back()
    check("A1 face→ident：旧证件照已删", not os.path.exists(p), p)
    check("A2 face→ident：id_photo_path 已清空", getattr(ctrl, "id_photo_path", None) is None)
    check("A3 face→ident：回到 ident 步骤", ctrl.state.get("step") == "ident", ctrl.state.get("step"))

    p2 = _tmp_photo()
    ctrl.id_photo_path = p2
    with ctrl._lk:
        ctrl.state["step"] = "ident"
    ctrl.back()
    check("A4 ident→idle：旧证件照已删", not os.path.exists(p2), p2)
    check("A5 ident→idle：回到 idle 步骤", ctrl.state.get("step") == "idle", ctrl.state.get("step"))

    # ---------- B. back() → face（room→face）：保留，别误删 ----------
    p3 = _tmp_photo()
    ctrl.id_photo_path = p3
    with ctrl._lk:
        ctrl.state["step"] = "room"
    ctrl.back()
    check("B1 room→face：证件照保留（还要核验）", os.path.exists(p3) and getattr(ctrl, "id_photo_path", None) == p3,
          ctrl.state.get("step"))
    check("B2 room→face：回到 face 步骤", ctrl.state.get("step") == "face", ctrl.state.get("step"))
    try:
        os.remove(p3)
    except Exception:
        pass

    # ---------- C. 启动清理 ----------
    tmpd = tempfile.mkdtemp(prefix="zhikong_priv_")
    try:
        os.makedirs(os.path.join(tmpd, "idphotos"))
        os.makedirs(os.path.join(tmpd, "photos"))
        id1 = os.path.join(tmpd, "idphotos", "id_20260101_000001.jpg")
        id2 = os.path.join(tmpd, "idphotos", "id_20260101_000002.png")
        keep1 = os.path.join(tmpd, "idphotos", "keep.txt")
        f1 = os.path.join(tmpd, "photos", "face_20260101.jpg")
        f2 = os.path.join(tmpd, "photos", "face_x.png")
        keep2 = os.path.join(tmpd, "photos", "other.jpg")
        for f in (id1, id2, keep1, f1, f2, keep2):
            open(f, "wb").write(b"x")

        class _DB:
            def __init__(self):
                self.audits = []

            def audit(self, kind, payload):
                self.audits.append((kind, payload))

        class _A:
            db = _DB()

        old_dir, old_app = M.DATA_DIR, M.APP
        M.DATA_DIR, M.APP = tmpd, _A()
        try:
            n = M._cleanup_stale_photos()
        finally:
            M.DATA_DIR, M.APP = old_dir, old_app

        check("C1 启动清理删掉 4 张（2 证件照 + 2 现场照）", n == 4, n)
        check("C2 id_*.jpg/.png 已删", (not os.path.exists(id1)) and (not os.path.exists(id2)))
        check("C3 face_*.jpg/.png 已删", (not os.path.exists(f1)) and (not os.path.exists(f2)))
        check("C4 非照片文件不动（idphotos/keep.txt）", os.path.exists(keep1))
        check("C5 非 face_* 文件不动（photos/other.jpg）", os.path.exists(keep2))
        # 再跑一次（目录已空）→ 返回 0（注意仍指向临时目录，别碰真实 data/）
        M.DATA_DIR, M.APP = tmpd, _A()
        try:
            n2 = M._cleanup_stale_photos()
        finally:
            M.DATA_DIR, M.APP = old_dir, old_app
        check("C6 再跑一次（已空）→ 返回 0", n2 == 0, n2)
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)

    print("TOTAL %d, PASS %d, FAIL %d" % (PASS + FAIL, PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
