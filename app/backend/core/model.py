# -*- coding: utf-8 -*-
"""入住状态机：待机 → 身份证 → 人脸 → 选房 → 支付 → 发卡 → 下发门锁 → 完成。"""
import os
import random
import re
import threading
import time

from ..config import CONF
from .bus import BUS

import os as _os

_LOG_FILE = _os.path.join(
    _os.environ.get("ZHIKONG_HOME", "/opt/zhikong"), "logs", "backend.log")


def log(msg):
    """与主程序一致的日志：写文件 + 标准输出（防止 GC/线程里丢日志）。"""
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    try:
        with open(_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass

STEPS = ["idle", "ident", "face", "room", "phone", "pay", "issue", "done"]
STEP_LABEL = {
    "idle": "待机", "ident": "身份核验", "face": "人脸采集", "room": "选择房间", "stay": "入住时间",
    "phone": "手机号", "pay": "支付", "issue": "下发门锁", "done": "完成", "pending": "待处理",
}

MOCK_GUESTS = [
    ("陈思远", "4403**********2418"),
    ("李梦琪", "4403**********0627"),
    ("王浩然", "4401**********5513"),
    ("赵一诺", "4403**********8842"),
]


class Controller:
    """单台一体机的业务状态机（单客人串行）。"""

    def __init__(self, db, devices, audio, lock):
        self.db = db
        self.devices = devices
        self.audio = audio
        self.lock = lock
        try:
            from ..devices.notify import Notifier
            self.notifier = Notifier(CONF, log=log)
        except Exception as e:
            self.notifier = None
            log("[notify] 初始化失败: %s" % e)
        # 端侧大模型 + 语音识别（懒加载，未配置时为 None）
        self._chat_history = []          # 一体机（kiosk）的 LLM 上下文
        self._room_chat_history = []     # 客房屏的 LLM 上下文（分开，互不串）
        try:
            from ..devices.llm import LocalLLM
            c = CONF.get("llm") or {}
            self.llm = LocalLLM(
                model_path=c.get("model", ""),
                server_bin=c.get("server_bin", ""),
                port=int(c.get("port", 8090)),
                threads=int(c.get("threads", 6)),
                max_tokens=int(c.get("max_tokens", 120)),
                log=log,
            ) if c.get("model") else None
        except Exception:
            self.llm = None
        try:
            a = CONF.get("asr") or {}
            engine = (a.get("engine") or "sensevoice").lower()
            if engine == "sensevoice":
                from ..devices.asr_sensevoice import SenseVoiceASR
                self.asr = SenseVoiceASR(a.get("home", "/opt/asr-llm-tts"),
                                         log=log, enabled=bool(a.get("enabled", True)))
            else:
                from ..devices.asr import LocalASR
                self.asr = LocalASR(a.get("bin", ""), a.get("model", ""), log=log,
                                    threads=int(a.get("threads", 6))) \
                    if a.get("bin") else None
        except Exception as e:
            log("[asr] 初始化失败: %s" % e)
            self.asr = None
        self._last_room = None
        self.last_card = None
        self._lk = threading.RLock()
        self._idle_timer = None
        self.state = {
            "step": "idle",
            "step_label": STEP_LABEL["idle"],
            "guest": None,
            "idno": None,
            "face": None,
            "room": None,
            "price": 0,
            "stay": None,          # {"checkin": "2026-11-29", "checkout": "...", "nights": 1}
            "total": 0,
            "card_uid": None,
            "order_id": None,
            "lock_code": None,
            "phone": None,
            "sms_status": None,
            "msg": "",
            "started_at": None,
            "updated": time.time(),
            # 门锁授权结果 / 待处理原因
            "lock_ok": None,
            "lock_reason": "",
            "pending_kind": "",
            "pending_room": None,
            # 人脸核验明细 / 灰区转人工复核状态
            "face_info": None,
            "face_review": False,
            "face_review_wid": None,
        }

    # ---------- 基础 ----------
    def snapshot(self):
        with self._lk:
            s = dict(self.state)
        s["inhouse"] = self.db.inhouse_orders()
        try:
            _o = self.db.inhouse_orders()
            s["room_service"] = ({"active": True, "room": _o[0]["room"],
                                  "order_id": _o[0]["id"]} if _o else {"active": False})
        except Exception:
            s["room_service"] = {"active": False}
        s["workorders"] = self.db.workorders(8)
        # 房间列表附带"是否已订"，供界面置灰
        try:
            busy = {o["room"] for o in self.db.active_orders()}
        except Exception:
            busy = {o["room"] for o in self.db.inhouse_orders()}
        rooms = []
        for r in CONF["rooms"]:
            rr = dict(r)
            rr["occupied"] = r["no"] in busy
            rooms.append(rr)
        s["rooms"] = rooms
        s["hotel"] = CONF["hotel"]
        s["hotel_sub"] = CONF["hotel"]["sub"]
        try:
            s["camera_ok"] = bool(self.devices.camera.info().get("ok"))
        except Exception:
            s["camera_ok"] = False
        return s

    def _publish(self):
        BUS.publish("state", self.snapshot())

    def _goto(self, step, msg="", **kw):
        with self._lk:
            prev = self.state.get("step")
            self.state.update(kw)
            self.state["step"] = step
            self.state["step_label"] = STEP_LABEL.get(step, step)
            self.state["msg"] = msg
            self.state["updated"] = time.time()
        # 摄像头很吃 CPU（整核），只在人脸步骤取流，其余时间休眠
        self._camera_mode(step, prev)
        self._publish()
        # 入住完成 → 房间联动「回房模式」（开灯 + 低风 + 轻音乐）
        if step == "done" and prev != "done":
            # 入住成功 → 建立房间服务权限（显式审计；权限本身由「在住订单」决定）
            try:
                self.db.audit("room_permission", {
                    "action": "grant",
                    "room": (self.state.get("room") or {}).get("no"),
                    "order_id": self.state.get("order_id")})
            except Exception:
                pass
            try:
                self._linkage("welcome")
            except Exception:
                pass
        return self.snapshot()

    def _linkage(self, key):
        """入住/退房自动联动：异步执行房间场景（不阻塞主流程）。"""
        rv = getattr(self, "room_voice", None)
        if rv is None or not hasattr(rv, "apply_scene_auto"):
            return
        import threading as _th

        def _w():
            try:
                rv.apply_scene_auto(key)
                self.db.audit("room_linkage", {"key": key,
                             "room": (self.state.get("room") or {}).get("no")})
            except Exception as e:
                self.db.audit("error", {"where": "room_linkage", "err": str(e)})

        _th.Thread(target=_w, daemon=True, name="room-linkage").start()

    def _camera_mode(self, step, prev=None):
        cam = getattr(self.devices, "camera", None) if getattr(self, "devices", None) else None
        if cam is None:
            return
        try:
            if step in ("face",) and getattr(cam, "paused", False):
                threading.Thread(target=cam.resume, daemon=True, name="cam-resume").start()
            elif step not in ("face",) and not getattr(cam, "paused", False):
                cam.pause()
        except Exception as e:
            log("[camera] 切换取流失败: %s" % e)

    def _say(self, text, sink=None, cut=True):
        if text:
            # 2026-12-26：新提示先清掉还在排队/正在播的旧提示 —— 否则连续几步下来
            # 语音会排在画面后面好几秒（“画面都显示完了，语音才播出来”）。
            # cut=False：不打断上一句，排到它后面（支付成功→开门码已生成 这类连续播报用）。
            if cut:
                try:
                    self.audio.flush()
                except Exception:
                    pass
            self.audio.say(text, sink=sink)

    # ---------- 房间环境（智能家居板） ----------
    home = None

    def attach_home(self, board):
        self.home = board

    def apply_room_mode(self, mode, room=None):
        """把房间切到某个模式：welcome(迎宾) / eco(节能) / bright(明亮)。

        这是**入住流程驱动房间状态**，不是前台远程遥控：
        客人办完入住，房间自动亮灯通风；退房后自动断掉，省电。
        """
        if not self.home:
            return False
        try:
            ok = self.home.apply_mode(mode)
            self.db.audit("room_mode", {"mode": mode, "room": room, "ok": bool(ok)})
            return bool(ok)
        except Exception as e:
            self.db.audit("error", {"where": "room_mode", "err": str(e)})
            return False

    def _arm_idle(self):
        """完成后 N 秒自动回待机。"""
        if self._idle_timer:
            self._idle_timer.cancel()

        def reset():
            with self._lk:
                if self.state["step"] == "done":
                    self._goto("idle", "欢迎光临，请触摸屏幕开始入住")

        self._idle_timer = threading.Timer(CONF["kiosk"].get("idle_timeout", 60), reset)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    # ---------- 流程动作 ----------
    def start(self):
        with self._lk:
            if self.state["step"] not in ("idle", "done"):
                return self.snapshot()
            self.state.update({"guest": None, "idno": None, "face": None, "room": None,
                               "price": 0, "card_uid": None, "order_id": None,
                               "lock_code": None, "started_at": time.time(),
                               "lock_ok": None, "lock_reason": "",
                               "pending_kind": "", "pending_room": None,
                               "face_review": False, "face_info": None,
                               "face_reason": ""})
        self._purge_id_photo()
        self._say("欢迎入住芯宿智控智慧酒店，请将身份证放在读卡区")
        return self._goto("ident", "芯片面朝上，平放于感应区，保持 6 秒")

    @staticmethod
    def _mask_idno(idno):
        """证件号脱敏：只留前 3 后 2。"""
        t = str(idno or "")
        if len(t) < 8:
            return "***"
        return t[:3] + "**********" + t[-2:]

    def _purge_id_photo(self):
        """证件照只用于本次核验：核验结束/取消/完成即删（不长期留存）。"""
        p = getattr(self, "id_photo_path", None)
        if not p:
            return
        try:
            if _os.path.exists(p):
                _os.remove(p)
                self.db.audit("privacy", {"action": "delete_id_photo"})
        except Exception as e:
            self.db.audit("error", {"where": "purge_id_photo", "err": str(e)})
        try:
            self.id_photo_path = None
        except Exception:
            pass

    def on_idcard(self, name, idno, extra=None):
        with self._lk:
            if self.state["step"] != "ident":
                return self.snapshot()
        if extra and extra.get("photo_path"):
            self.id_photo_path = extra["photo_path"]
        # 审计里证件号只存脱敏值
        self.db.audit("idcard", {"name": name, "idno": self._mask_idno(idno),
                                 "has_photo": bool(extra and extra.get("photo_path"))})
        self._say("身份核验通过，请正对摄像头，为您采集人脸")
        return self._goto("face", "核验通过：%s，请正对摄像头" % name, guest=name, idno=idno,
                          face_review=False, face_info=None, face_reason="")

    def mock_idcard(self):
        name, idno = random.choice(MOCK_GUESTS)
        return self.on_idcard(name, idno, {"mock": True})

    def on_face(self, photo_path=None, score=0.93, passed=True, reason="", decision="",
                ms=0, frames=0, valid=0):
        """人脸核验结果落状态。

        通过 → 进选房；灰区(review) → 转人工复核（停在 face 步骤，**不产生门锁授权**）；
        其它未通过 → 提示重试。
        """
        with self._lk:
            if self.state["step"] != "face":
                return self.snapshot()
        finfo = {"decision": decision or ("pass" if passed else "retry"),
                 "score": round(float(score or 0.0), 4), "ms": int(ms or 0),
                 "frames": int(frames or 0), "valid": int(valid or 0)}
        self.db.audit("face", {"score": round(float(score or 0.0), 3),
                               "passed": bool(passed), "decision": decision,
                               "ms": int(ms or 0), "frames": int(frames or 0),
                               "valid": int(valid or 0), "reason": str(reason)[:80]})
        if passed:
            self._purge_id_photo()      # 核验通过：证件照用完即删
            self._say("人脸比对成功，请选择您喜欢的房间")
            return self._goto("room", "比对成功，请选择房间", face=photo_path or "snapshot",
                              face_score=score, face_review=False, face_reason="",
                              face_info=finfo)
        if decision == "review":
            # 灰区 → 转人工复核：停在 face 步骤，复核通过前不会进入下一步（=不会产生门锁授权）
            self.db.audit("face_review", {"score": round(float(score or 0.0), 3),
                                          "reason": str(reason)[:80]})
            wid = None
            try:
                wid = self.db.create_workorder(
                    (self.state.get("room") or {}).get("no") or "-",
                    "[人脸复核] 相似度 %.2f 未达通过阈值，需前台人工复核" % float(score or 0),
                    "review")
            except Exception:
                pass
            self._say("相似度不足，已转人工复核，请稍候")
            with self._lk:
                self.state.update({
                    "face_review": True, "face_review_wid": wid,
                    "face_score": score,
                    "face_reason": "灰区（相似度 %.2f）→ 已转人工复核，请稍候…" % float(score or 0),
                    "face_info": dict(finfo, review=True),
                })
            self._publish()
            return self.snapshot()
        msg = reason or "未通过比对，请正对摄像头再试一次"
        self._say("人脸比对未通过，请正对摄像头再试一次")
        with self._lk:
            self.state["msg"] = msg
            self.state["face_score"] = score
            self.state["face_reason"] = msg
            self.state["face_info"] = finfo
            self.state["face_review"] = False
        self._publish()
        return self.snapshot()

    def face_review_reset(self):
        """人工复核不通过：回到可重试状态。"""
        with self._lk:
            self.state["face_review"] = False
            self.state["face_reason"] = "人工复核未通过，请重新识别"
        self._publish()
        return self.snapshot()

    def choose_room(self, room_no):
        with self._lk:
            if self.state["step"] != "room":
                return self.snapshot()
        room = next((r for r in CONF["rooms"] if r["no"] == str(room_no)), None)
        if not room:
            return self.snapshot()
        try:
            busy = {o["room"] for o in self.db.active_orders()}
        except Exception:
            busy = set()
        if room["no"] in busy:
            self._say("这个房间已被预订，请选择其他房间")
            return self._goto("room", "房间 %s 已订出，请选择其他房间" % room["no"])
        self._say("已选择房间，请选择入住时间")
        nights = int(CONF.get("stay", {}).get("default_nights", 1))
        in_d, out_d = self._stay_dates(0, nights)
        default_time = CONF.get("stay", {}).get("default_time", "14:00")
        return self._goto("stay", "请选择入住日期、时间和住几晚",
                          room=room, price=room["price"], total=room["price"] * nights,
                          stay={"checkin": in_d, "checkin_time": default_time,
                                "checkout": out_d, "checkout_time": "12:00",
                                "nights": nights, "offset": 0})

    @staticmethod
    def _stay_dates(offset, nights):
        """返回 (入住日期, 离店日期) 字符串，格式 YYYY-MM-DD。"""
        from datetime import date, timedelta
        d0 = date.today() + timedelta(days=int(offset or 0))
        d1 = d0 + timedelta(days=max(1, int(nights or 1)))
        return d0.strftime("%Y-%m-%d"), d1.strftime("%Y-%m-%d")

    def set_stay(self, checkin_offset=0, nights=1, checkin_time=""):
        """选择入住日期、具体时间、住几晚，算总价后进入手机号。"""
        with self._lk:
            if self.state["step"] != "stay":
                return self.snapshot()
            room = self.state.get("room") or {}
        try:
            offset = max(0, min(30, int(checkin_offset)))
        except Exception:
            offset = 0
        try:
            nights = max(1, min(30, int(nights)))
        except Exception:
            nights = 1
        nightly = int(room.get("price") or 0)
        total = nightly * nights
        in_d, out_d = self._stay_dates(offset, nights)

        # 入住时间：只接受 HH:MM，默认下午两点
        t = (checkin_time or "").strip()
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", t):
            t = CONF.get("stay", {}).get("default_time", "14:00")
        out_t = CONF.get("stay", {}).get("checkout_time", "12:00")

        self.db.audit("stay", {"checkin": in_d, "checkin_time": t,
                               "checkout": out_d, "checkout_time": out_t,
                               "nights": nights, "total": total})
        self._say("入住 %s %s，住 %d 晚，请输入手机号" % (in_d[5:], t, nights))
        return self._goto("phone", "请输入手机号，开门码将发送到该号码",
                          stay={"checkin": in_d, "checkin_time": t,
                                "checkout": out_d, "checkout_time": out_t,
                                "nights": nights, "offset": offset},
                          total=total)

    def set_phone(self, phone):
        """录入手机号，用于接收开门码；校验通过后进入支付。"""
        from ..devices.notify import normalize_phone, valid_phone, mask_phone
        with self._lk:
            if self.state["step"] != "phone":
                return self.snapshot()
        contact = normalize_phone(phone or "")
        if not valid_phone(contact):
            return self.snapshot()
        self.db.audit("contact", {"contact": mask_phone(contact), "channel": "sms"})
        room = self.state["room"] or {}
        self._say("联系方式已登记，请扫描付款码支付")
        amount = int(self.state.get("total") or (room.get("price") or 0))
        return self._goto("pay", "请扫描付款码支付 ¥%d" % amount,
                          phone=contact)

    def on_paycode(self, code):
        """二维码识别器读到付款码。支付成功直接下发门锁凭证（不再经过写卡步骤）。"""
        with self._lk:
            if self.state["step"] != "pay":
                return self.snapshot()
            room = self.state["room"]
        self.db.audit("pay", {"code": code[:4] + "****", "amount": room["price"]})
        self._say("支付成功，正在为您下发门锁权限")
        snap = self._goto("issue", "支付成功，正在下发门锁凭证", card_uid=None)
        threading.Thread(target=self._auto_issue, daemon=True, name="auto-issue").start()
        return snap

    def on_card(self, uid):
        """RFID 读卡器读到卡片。

        退房已改为「凭手机号」，刷卡不再办理退房；这里只做提示与审计，
        避免客人以为刷了卡就退房成功。
        """
        uid = (uid or "").strip().upper()
        self.db.audit("card_ignored", {"uid": uid[:12]})
        self.last_card = {"ok": False, "mode": "unsupported", "uid": uid,
                          "room": None, "reason": "checkout-by-phone"}
        self._say("退房请使用办理入住时登记的手机号")
        return self.snapshot()

    def _card_unlock(self, uid):
        """大堂一体机刷房卡：

        - 卡号匹配到在住订单 → **办退房**（作废门锁凭证 + 关单）
        - 匹配不到 → 提示未找到入住记录
        """
        uid = (uid or "").strip().upper()
        order = None
        for o in self.db.active_orders():
            if (o["card_uid"] or "").strip().upper() == uid:
                order = o
                break

        if not order:
            self.last_card = {"ok": False, "mode": "checkout", "uid": uid,
                              "room": None, "reason": "no-order"}
            self.db.audit("checkout_denied", dict(self.last_card))
            self._say("没有找到这张卡的入住记录，请到前台办理退房")
            return self.snapshot()

        room = order["room"]
        ok, detail = False, ""
        try:
            ok, detail = self.lock.revoke(room)
        except Exception as e:
            detail = str(e)
        self.last_card = {"ok": ok, "mode": "checkout", "uid": uid,
                          "room": room, "reason": str(detail)[:40]}
        self.db.audit("lock_checkout", dict(self.last_card))
        if not ok:
            self.db.update_order(order["id"], status="revoke_pending",
                                 payload={"revoke": "failed: %s" % str(detail)[:120]})
            self._say("门锁撤销失败，已转前台处理，请稍候")
            return self._goto("pending",
                              "退房未完成：门锁凭证撤销失败，已转前台处理；该房间暂不可再次出售",
                              pending_kind="revoke", pending_room=room, lock_ok=False,
                              lock_reason=str(detail)[:120])
        try:
            self.db.checkout(order["id"])
        except Exception as e:
            self.db.audit("error", {"where": "checkout", "err": str(e)})
        try:
            self.db.audit("room_permission", {"action": "revoke", "room": room})
        except Exception:
            pass
        self._say("退房成功，开门凭证已作废")
        self._linkage("eco")
        return self.snapshot()

    def _auto_issue(self):
        time.sleep(0.4)          # 让界面把"下发中"画出来
        for attempt in range(1, 4):
            try:
                self.issue()
                if self.state["step"] == "done":
                    return
            except Exception as e:
                self.db.audit("error", {"where": "auto_issue", "err": str(e), "try": attempt})
            if self.state["step"] != "issue":
                return
            time.sleep(1.2)
        # 三次都没成：**不进入完成页、不显示已授权、不发开门码短信**。
        # 订单保持 pending、房间保留（不可再售），转「待处理」由前台人工核验。
        if self.state["step"] == "issue":
            with self._lk:
                st = dict(self.state)
            self._goto("pending", "门锁未响应，尚未授权：请到前台处理",
                       lock_ok=False, lock_reason=st.get("lock_reason") or "门锁无应答",
                       pending_kind="lock", pending_room=(st.get("room") or {}).get("no"))
            self._say("门锁未响应，尚未授权，请到前台处理")

    def issue(self):
        """生成临时开门码并下发给门锁。

        幂等：同一单重试复用同一开门码、同一订单号（不会一笔入住建多条订单）。
        订单先建为 pending，门锁确认成功才变 inhouse / 发短信 / 进入完成页。
        """
        with self._lk:
            # 只允许在 issue 步骤执行；用户中途「返回」后，后台线程不会误发
            if self.state["step"] != "issue":
                return self.snapshot()
            st = dict(self.state)
        room_no = st["room"]["no"]
        # 门锁板键盘的 "2" 键存在帧对齐缺陷（读数与 0 撞位），开门码只使用 0,1,3-9
        code = (st.get("lock_code") or "").strip()
        if not code:
            code = "".join(random.choice("013456789") for _ in range(6))
            with self._lk:
                self.state["lock_code"] = code
        # 一次入住只有一笔订单：首次创建（pending）；重试只 update 同一条
        oid = st.get("order_id")
        if not oid:
            try:
                oid = self.db.create_order(
                    st.get("guest"), self._mask_idno(st.get("idno")), room_no,
                    st.get("price") or 0,
                    st.get("card_uid"), code, {"lock": "pending"},
                    phone=st.get("phone"), sms_status=None, status="pending")
                with self._lk:
                    self.state["order_id"] = oid
            except Exception as e:
                self.db.audit("error", {"where": "order_create", "err": str(e)})
                oid = getattr(self, "_issue_order_id", None) or st.get("order_id")
        self._last_room = room_no   # 退房时用来作废凭证
        ok, detail = self.lock.issue(room_no, st["guest"], code, st["card_uid"], 24 * 60)
        phone = st.get("phone")
        if ok:
            sms_status = None
            if phone:
                sms_status = self._send_code_sms(phone, room_no, code)
            if oid:
                self.db.update_order(oid, status="inhouse", lock_code=code,
                                     sms_status=sms_status,
                                     payload={"lock": str(detail)[:160]})
            self._say("开门码已生成，祝您入住愉快", cut=False)
            self._goto("done", "开锁凭证已下发，祝您入住愉快", lock_code=code,
                       order_id=oid, sms_status=sms_status, lock_ok=True,
                       lock_reason=str(detail)[:120])
            self._arm_idle()
        else:
            if oid:
                self.db.update_order(oid, status="pending",
                                     payload={"lock": ("失败: %s" % detail)[:160]})
            self._goto("issue", "门锁下发失败：%s" % detail, lock_code=code,
                       order_id=oid, lock_ok=False, lock_reason=str(detail)[:120])
        return self.snapshot()

    def _send_code_sms(self, phone, room, code):
        """把开门码通过短信发给客人；返回 'sent' / 'failed:原因'。"""
        from ..devices.notify import mask_phone
        try:
            if self.notifier is None:
                return "failed:通知通道未配置"
            ok, detail, channel = self.notifier.send_code(
                phone, room, code, guest=(self.state.get("guest") or ""))
            self.db.audit("notify", {"contact": mask_phone(phone), "channel": channel,
                                     "room": room, "ok": ok, "detail": str(detail)[:80]})
            if ok:
                return "sent"
            # 通道没配好时不当作"失败"，界面提示会不同
            if "未配置" in str(detail):
                return "failed:通道未配置"
            return "failed:%s" % str(detail)[:60]
        except Exception as e:
            self.db.audit("error", {"where": "notify", "err": str(e)})
            return "failed:%s" % str(e)[:60]

    def cancel(self):
        # 退房/复位时把门锁板上的凭证作废（凭板子状态决定成败，不阻塞流程）
        room = (self.state.get("room") or {}).get("no") or getattr(self, "_last_room", None)
        if room and hasattr(self.lock, "revoke"):
            try:
                ok, detail = self.lock.revoke(room)
                self.db.audit("lock_revoke", {"room": room, "ok": ok, "detail": str(detail)[:60]})
            except Exception as e:
                self.db.audit("error", {"where": "revoke", "err": str(e)})
        self._purge_id_photo()
        self._say("已取消，欢迎再次使用")
        return self._goto("idle", "欢迎光临，请触摸屏幕开始入住",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None, sms_status=None)

    def find_orders_by_phone(self, phone):
        """按手机号找在住订单（允许末 4 位匹配）。返回订单列表。"""
        from ..devices.notify import normalize_phone
        p = normalize_phone(phone or "")
        if len(p) < 4:
            return []
        exact, tail = [], []
        for o in self.db.active_orders():
            op = normalize_phone(o.get("phone") or "")
            if not op:
                continue
            if op == p:
                exact.append(o)
            elif len(p) >= 4 and op.endswith(p[-4:]):
                tail.append(o)
        return exact or tail

    def checkout_by_phone(self, phone):
        """凭手机号退房：房号来自订单，客人不需要记房号。"""
        from ..devices.notify import normalize_phone
        p = normalize_phone(phone or "")
        if len(p) != 11:
            self._say("手机号格式不对，请输入 11 位手机号")
            return {"ok": False, "reason": "bad-phone",
                    "msg": "请输入办理入住时的 11 位手机号"}
        orders = self.find_orders_by_phone(p)
        if not orders:
            self.db.audit("checkout_phone_denied", {"phone": p[:3] + "****" + p[-4:]})
            self._say("没有找到这个手机号的入住记录")
            return {"ok": False, "reason": "no-order",
                    "msg": "没有找到该手机号的入住记录，请联系前台"}
        order = orders[0]
        room = order["room"]
        snap = self.checkout(room)
        snap["checked_out_room"] = room
        self.db.audit("checkout_by_phone", {"room": room,
                                            "phone": p[:3] + "****" + p[-4:]})
        if snap.get("step") == "pending":
            return {"ok": False, "reason": "revoke-failed", "room": room,
                    "msg": "门锁撤销失败，已转前台处理，请稍候", "state": snap}
        return {"ok": True, "room": room, "msg": "退房成功", "state": snap}

    def find_order_by_code(self, pin):
        """按开门码找到对应的在住订单。"""
        pin = str(pin or "").strip()
        if not pin:
            return None
        for o in self.db.active_orders():
            code = (o["lock_code"] or "").strip()
            if code and code == pin:
                return o
        return None

    def checkout_guide(self):
        """客人点「我要退房」时调用：播报怎么退房，不改流程状态。"""
        self._say("请输入办理入住时登记的手机号办理退房")
        return self.snapshot()

    def checkout_by_code(self, pin):
        """凭开门码退房：码对得上才退，否则拒绝。"""
        order = self.find_order_by_code(pin)
        if not order:
            self.db.audit("checkout_code_denied", {"pin_len": len(str(pin or ""))})
            self._say("开门码不正确，请核对后重试")
            return {"ok": False, "reason": "code-mismatch",
                    "msg": "开门码不正确，请核对后重试，或联系前台"}
        snap = self.checkout(order["room"])
        snap["checked_out_room"] = order["room"]
        if snap.get("step") == "pending":
            return {"ok": False, "reason": "revoke-failed", "room": order["room"],
                    "msg": "门锁撤销失败，已转前台处理，请稍候", "state": snap}
        return {"ok": True, "room": order["room"], "msg": "退房成功", "state": snap}

    def checkout(self, room=None):
        """退房：作废门锁板上的凭证，关单，再回待机。

        room 为空时退回"本单房间"→"最近下发房间"。
        门锁撤销失败时：**不算退房成功**，订单转 revoke_pending、房间保持占用（不可再售），
        进入「待处理」等前台处理（可再次调用退房重试）。
        """
        room = room or (self.state.get("room") or {}).get("no") \
            or getattr(self, "_last_room", None)
        ok = False
        detail = ""
        if room and hasattr(self.lock, "revoke"):
            try:
                ok, detail = self.lock.revoke(room)
            except Exception as e:
                detail = str(e)
            self.db.audit("lock_checkout", {"room": room, "ok": ok,
                                            "detail": str(detail)[:60]})
        if not ok:
            # 撤销失败：订单不关、房间不释放
            try:
                for o in self.db.active_orders():
                    if o["room"] == room and o.get("status") in ("inhouse", "pending",
                                                                  "revoke_pending"):
                        self.db.update_order(o["id"], status="revoke_pending",
                                             payload={"revoke": "failed: %s" % str(detail)[:120]})
                        break
            except Exception as e:
                self.db.audit("error", {"where": "checkout_mark", "err": str(e)})
            self._say("门锁撤销失败，已转前台处理，请稍候")
            return self._goto("pending",
                              "退房未完成：门锁凭证撤销失败，已转前台处理；该房间暂不可再次出售",
                              pending_kind="revoke", pending_room=room, lock_ok=False,
                              lock_reason=str(detail)[:120], guest=None, idno=None,
                              room=None, price=0, card_uid=None, order_id=None,
                              lock_code=None, face=None, phone=None, sms_status=None)
        # 门锁确认撤销成功，才关单
        try:
            for o in self.db.active_orders():
                if o["room"] == room and o.get("status") in ("inhouse", "pending",
                                                              "revoke_pending"):
                    self.db.checkout(o["id"])     # 含 pending（门锁从未确认）→ 前台可释放房间
                    break
        except Exception as e:
            self.db.audit("error", {"where": "order_checkout", "err": str(e)})
        self._purge_id_photo()
        try:
            self.db.audit("room_permission", {"action": "revoke", "room": room})
        except Exception:
            pass
        self._say("退房成功，开门凭证已作废")
        self._linkage("eco")
        return self._goto("idle", "退房完成，凭证已作废｜欢迎再次光临",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None,
                          sms_status=None, lock_ok=None, pending_kind="", pending_room=None)

    def clear_all_rooms(self):
        """管理员：一键清空所有房间 —— 所有在住 / 待处理订单退房、门锁凭证全部作废，回到待机。"""
        try:
            orders = self.db.active_orders()
        except Exception:
            orders = []
        rooms, seen = [], set()
        for o in orders:
            r = str(o.get("room") or "").strip()
            if r and r not in seen:
                seen.add(r)
                rooms.append(r)

        # 1) 先让门锁板 revoke all：一次清掉全部凭证（含可能没对上订单的旧凭证）
        revoked_all, detail = False, ""
        if hasattr(self.lock, "revoke"):
            try:
                revoked_all, detail = self.lock.revoke("all")
            except Exception as e:
                detail = str(e)

        cleared, failed = [], []
        if revoked_all:
            for o in orders:
                r = str(o.get("room") or "")
                try:
                    self.db.checkout(o["id"])
                except Exception:
                    pass
                if r and r not in cleared:
                    cleared.append(r)
                try:
                    self.db.audit("room_permission", {"action": "revoke", "room": r,
                                                      "via": "clear_all"})
                except Exception:
                    pass
        else:
            # 整体撤销没成功（门锁离线 / 超时）：逐间再试；成功关单，失败留 revoke_pending（仍占用）
            for room in rooms:
                ok = False
                try:
                    ok, _d = self.lock.revoke(room)
                except Exception:
                    ok = False
                if ok:
                    cleared.append(room)
                else:
                    failed.append({"room": room})
            for o in orders:
                r = str(o.get("room") or "")
                try:
                    if r in cleared:
                        self.db.checkout(o["id"])
                        self.db.audit("room_permission", {"action": "revoke", "room": r,
                                                          "via": "clear_all"})
                    else:
                        self.db.update_order(o["id"], status="revoke_pending",
                                             payload={"revoke": "failed: clear_all"})
                except Exception:
                    pass

        try:
            self.db.audit("admin_clear_rooms", {"rooms": cleared, "failed": failed,
                                                "revoked_all": bool(revoked_all)})
        except Exception:
            pass
        self._purge_id_photo()
        snap = self._goto("idle",
                          "所有房间已清空" if not failed else "部分房间未清空（门锁未应答）",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None,
                          sms_status=None, face_review=False, face_info=None,
                          face_reason="", pending_kind="", pending_room=None,
                          lock_ok=None, lock_reason="", total=0, stay=None)
        out = dict(snap or {})
        out.update({"ok": not failed, "cleared": cleared, "count": len(cleared),
                    "failed": failed, "remaining": len(failed),
                    "revoked_all": bool(revoked_all), "detail": str(detail)[:80]})
        return out

    def go_home(self):
        """一键返回首页：任何环节都直接回到待机（不动门锁/订单，仅清本机这次流程的状态）。"""
        with self._lk:
            step = self.state.get("step")
        if step == "idle":
            return self.snapshot()
        self._purge_id_photo()
        try:
            self.db.audit("go_home", {"from": step})
        except Exception:
            pass
        log("[ui] 一键返回首页（from %s）" % step)
        self._say("已返回首页")
        return self._goto("idle", "欢迎光临，请触摸屏幕开始入住",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None,
                          sms_status=None, face_review=False, face_info=None,
                          face_reason="", pending_kind="", pending_room=None,
                          lock_ok=None, lock_reason="", total=0, stay=None)

    def reset(self):
        """仅回待机，保留门锁凭证（"完成并返回"用）。"""
        with self._lk:
            room_no = (self.state.get("room") or {}).get("no")
            code = self.state.get("lock_code")
        if room_no and code:
            digits = "，".join(str(code))
            self._say("办理完成，请取走身份证，到房间输入开门码即可开锁")
        else:
            self._say("办理完成，请取走身份证，到房间输入开门码即可开锁")
        self._purge_id_photo()
        return self._goto("idle", "办理完成｜请到房间用开门码或指纹开锁",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None,
                          sms_status=None, face_review=False, face_info=None)

    # ---------- 返回（界面上的 ‹ 按钮）----------
    BACK_MAP = {
        "ident": "idle",
        "face": "ident",
        "room": "face",
        "stay": "room",
        "phone": "stay",
        "pay": "phone",
        "issue": "pay",
        "done": "idle",
    }

    def back(self):
        """回退一步，并清掉被放弃步骤已填的数据。"""
        with self._lk:
            step = self.state["step"]
        target = self.BACK_MAP.get(step)
        if not target:
            return self.snapshot()

        # 2026-12-27：回退到「重新读卡 / 待机」（face→ident、ident→idle）→ 这张证件照作废，立即删；
        # 其它回退（room→face 等）还要用这张证件照做核验，不能删。
        if target in ("ident", "idle"):
            self._purge_id_photo()

        empty = dict(guest=None, idno=None, face=None, room=None, price=0,
                     stay=None, total=0, card_uid=None, lock_code=None,
                     order_id=None, phone=None, sms_status=None)
        if target == "idle":
            kw, msg = empty, "欢迎光临，请触摸屏幕开始入住"
        elif target == "ident":
            kw, msg = empty, "芯片面朝上，平放于感应区，保持 6 秒"
        elif target == "face":
            kw = dict(room=None, price=0, card_uid=None, lock_code=None,
                      order_id=None, stay=None, total=0)
            msg = "请正对摄像头"
        elif target == "room":
            kw = dict(room=None, price=0, card_uid=None, lock_code=None,
                      order_id=None, stay=None, total=0)
            msg = "请选择房间"
        elif target == "stay":
            kw = dict(card_uid=None, stay=None, total=0)
            msg = "请选择入住日期和住几晚"
        elif target == "pay":
            kw = dict(card_uid=None)
            msg = "请扫描付款码支付"
        else:
            kw = dict(card_uid=None)
            msg = "请将房卡放在读卡区"

        self.db.audit("back", {"from": step, "to": target})
        if target == "idle":
            self._say("已返回待机")
        return self._goto(target, msg, **kw)

    # ---------- 语音 / 服务 ----------
    def voice(self, text, room=None, sink=None, source="kiosk"):
        text = (text or "").strip()
        if not text:
            return {"reply": "", "action": None}
        room = room or (self.state.get("room") or {}).get("no") or "8801"
        _hist = self._room_chat_history if source == "room" else self._chat_history
        kind, action = self._route(text)
        if kind in ("灯光", "空调", "窗帘"):
            reply = "好的，已为您%s" % action
            self.db.create_workorder(room, "[设备联动] " + action, "control")
        elif kind == "服务":
            wid = self.db.create_workorder(room, action, "service")
            reply = "已为您呼叫服务：%s，工单号 %d，预计 8 分钟送达" % (action, wid)
        elif kind == "查询":
            # 酒店常见问题：先用本地固定答案（快、准）；答不上来再问大模型
            reply = self._query(text)
            if reply:
                log("[faq] 命中: %s" % text)
            else:
                ck = self._cache_key(text)
                try:
                    reply = self.db.cache_get(ck)
                except Exception:
                    reply = None
                if reply:
                    log("[llm] 命中缓存: %s" % text)
                elif self.llm is not None:
                    ok, ans = self._ask_llm_bounded(text, 45.0, hist=_hist)
                    if ok and ans:
                        reply = ans
                        _hist.append({"user": text, "assistant": ans})
                        _hist[:] = _hist[-4:]
                if not reply:
                    reply = "这个问题我暂时答不上来，您可以到前台问一下"
        else:
            # 规则没命中 —— 先看寒暄，再交给端侧大模型自由回答
            reply, action, kind = None, "chat", "chat"
            _small = self._small_talk(text)
            if _small:
                reply = _small
                log("[faq] 寒暄: %s" % text)
            if not reply:
                ck2 = self._cache_key(text)
                try:
                    reply = self.db.cache_get(ck2)
                except Exception:
                    reply = None
                if reply:
                    log("[llm] 命中缓存: %s" % text)
                elif self.llm is not None:
                    ok, ans = self._ask_llm_bounded(text, 45.0, hist=_hist)
                    if ok and ans:
                        reply = ans
                        _hist.append({"user": text, "assistant": ans})
                        _hist[:] = _hist[-4:]
            if not reply:
                reply = "这个我暂时答不上来，您可以直接问我：早餐在哪、几点退房、健身房在哪、或者让我开灯、送水"
                action = "unknown"
        # 2026-12-26：兜底 —— 绝不让“非中文”的回复被播报（大模型偶尔冒英文）
        try:
            import re as _re_zh
            if reply and not _re_zh.search(r"[\u4e00-\u9fff]", str(reply)):
                log("[voice] 非中文回复已拦截: %s" % str(reply)[:60])
                reply = "抱歉，我没太听清，您能再说一遍吗？"
        except Exception:
            pass
        self._say(reply, sink=sink)
        self.db.audit("voice", {"text": text, "reply": reply})
        # 带唯一 id：HTTP 返回和 SSE 推送是同一条消息，前端按 id 去重，
        # 否则同一次对话会被渲染两遍（用户气泡和回复气泡各两份）
        mid = "%d-%d" % (int(time.time() * 1000), random.randint(100, 999))
        BUS.publish("voice", {"id": mid, "text": text, "reply": reply, "room": room, "source": source})
        return {"id": mid, "reply": reply, "action": action, "kind": kind, "room": room}

    def _ask_llm_bounded(self, text, timeout=10.0, hist=None):
        """调大模型，最多等 timeout 秒；超时返回 (False, None)。
        后台线程会继续跑完并把答案写进缓存，下次问就秒回。"""
        import threading as _th
        box = {}
        _h = hist if hist is not None else self._chat_history

        def _work():
            try:
                ok, ans = self.llm.ask(text, history=_h)
                box['r'] = (ok, ans)
                if ok and ans:
                    try:
                        self.db.cache_put(self._cache_key(text), ans)
                    except Exception:
                        pass
            except Exception as e:
                box['r'] = (False, str(e))

        t = _th.Thread(target=_work, daemon=True, name="llm-ask")
        t.start()
        t.join(timeout)
        if t.is_alive():
            log("[llm] 超过 %.0fs 未完成，先回固定话术（后台继续生成）" % timeout)
            return False, None
        return box.get('r', (False, None))

    @staticmethod
    def _cache_key(text):
        """问题归一化：去掉空白和标点，避免同一句话换个标点就查不到。"""
        import re as _re
        t = _re.sub(r"[\s，。？！,.?!~、；;：:]+", "", str(text or ""))
        return t.strip().lower()

    def _route(self, text):
        from ..config import VOICE_COMMANDS
        for kind, words in VOICE_COMMANDS.items():
            for w in words:
                if w in text:
                    return kind, self._action_text(kind, text)
        return "未知", None

    def _action_text(self, kind, text):
        if kind == "灯光":
            if "关" in text:
                return "关闭全部灯光"
            if "睡眠" in text:
                return "切换睡眠模式（关主灯/开夜灯）"
            return "打开灯光"
        if kind == "空调":
            if "关" in text:
                return "关闭空调"
            return "空调调至 26 度"
        if kind == "窗帘":
            return "关闭窗帘" if "关" in text else "打开窗帘"
        if kind == "服务":
            for w in ("拖鞋", "牙刷", "毛巾", "矿泉水", "打扫", "被子", "枕头"):
                if w in text:
                    return "配送" + w
            return "客房服务"
        return text

    def _query(self, text):
        """酒店常见问题：本地固定答案（快、准，不经过大模型）。"""
        t = str(text or "")
        tl = t.lower()
        if "退房" in t:
            return "本店退房时间为次日 12:00，支持一键退房，无需到前台"
        if "早餐" in t:
            return "早餐时间为 07:00-10:00，位于 3 层全日制餐厅"
        if "wifi" in tl or "无线" in t or "网络密码" in t:
            return "抱歉，本店暂不提供无线网络"
        if "停车" in t:
            return "住店客人可免费停车，凭房卡至 B1 前台登记"
        if "发票" in t:
            return "退房时可向前台索取发票"
        if "健身房" in t:
            return "健身房的具体位置和开放时间，麻烦您向前台确认一下"
        return ""

    @staticmethod
    def _small_talk(text):
        """寒暄类：直接回，不占大模型。"""
        t = str(text or "").strip()
        if any(k in t for k in ("谢谢", "感谢")):
            return "不客气，祝您入住愉快"
        if "你是谁" in t or "你叫什么" in t or "你的名字" in t:
            return "我是您的客房语音助手，住店期间有需要都可以叫我"
        head = t[:6]
        if any(k in head for k in ("你好", "您好", "在吗", "早上好", "晚上好")):
            return "您好，我是您的客房语音助手，可以帮您开关灯、调风扇、放音乐、送物品，也能回答酒店问题"
        if any(k in t for k in ("热水", "供水", "洗澡水")):
            return "热水 24 小时供应；需要矿泉水可以跟我说「送两瓶水」"
        if "几点" in t and "退房" not in t and "早餐" not in t:
            return "现在是 " + time.strftime("%H:%M")
        if any(k in t for k in ("星期几", "周几", "几号", "今天日期", "今天几")):
            return "今天是 " + time.strftime("%Y-%m-%d") + " 星期" + "一二三四五六日"[time.localtime().tm_wday]
        return ""
