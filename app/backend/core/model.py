# -*- coding: utf-8 -*-
"""入住状态机：待机 → 身份证 → 人脸 → 选房 → 支付 → 发卡 → 下发门锁 → 完成。"""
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
    "phone": "手机号", "pay": "支付", "issue": "下发门锁", "done": "完成",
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
        self._chat_history = []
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
        }

    # ---------- 基础 ----------
    def snapshot(self):
        with self._lk:
            s = dict(self.state)
        s["inhouse"] = self.db.inhouse_orders()
        s["workorders"] = self.db.workorders(8)
        # 房间列表附带"是否已订"，供界面置灰
        try:
            busy = {o["room"] for o in self.db.inhouse_orders()}
        except Exception:
            busy = set()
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
        return self.snapshot()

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

    def chat_stream(self, text):
        """真正的流式大模型问答。

        与 voice() 的区别：不在后端等整段生成完，而是一边生成一边把
        每个字通过 SSE 推给界面。用户 1~2 秒就能看到第一个字。
        """
        text = (text or "").strip()
        if not text:
            return {"ok": False, "id": None, "reply": "空问题"}
        mid = "%d-%d" % (int(time.time() * 1000), random.randint(100, 999))

        # 先查缓存：命中就直接回（本来就是模型产出的答案，只是复用）
        try:
            hit = self.db.cache_get(self._cache_key(text))
        except Exception:
            hit = None
        if hit:
            log("[llm] 命中缓存: %s" % text)
            BUS.publish("chat_start", {"id": mid, "text": text})
            BUS.publish("chat_chunk", {"id": mid, "piece": hit})
            BUS.publish("chat_done", {"id": mid, "reply": hit, "cached": True})
            self._say(hit)
            return {"ok": True, "id": mid, "cached": True, "reply": hit}

        if self.llm is None:
            return {"ok": False, "id": mid, "reply": "大模型未就绪"}

        BUS.publish("chat_start", {"id": mid, "text": text})

        def _work():
            full = ""
            t0 = time.time()
            try:
                for piece in self.llm.ask_stream(text, self._chat_history):
                    full += piece
                    BUS.publish("chat_chunk", {"id": mid, "piece": piece})
            except Exception as e:
                log("[llm] 流式失败: %s" % e)
            reply = self.llm._clean(full) if full else ""
            if not reply:
                reply = "这个问题我一时没想好，您换个说法再问我一次？"
            try:
                self.db.cache_put(self._cache_key(text), reply)
            except Exception:
                pass
            self._chat_history.append({"user": text, "assistant": reply})
            self._chat_history[:] = self._chat_history[-4:]
            BUS.publish("chat_done", {"id": mid, "reply": reply,
                                      "ms": int((time.time() - t0) * 1000)})
            try:
                self._say(reply)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True, name="chat-stream").start()
        return {"ok": True, "id": mid, "stream": True}

    def _say(self, text):
        if text:
            self.audio.say(text)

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
                               "lock_code": None, "started_at": time.time()})
        self._say("欢迎入住芯宿智控智慧酒店，请将身份证放在读卡区")
        return self._goto("ident", "芯片面朝上，平放于感应区，保持 6 秒")

    def on_idcard(self, name, idno, extra=None):
        with self._lk:
            if self.state["step"] != "ident":
                return self.snapshot()
        if extra and extra.get("photo_path"):
            self.id_photo_path = extra["photo_path"]
        self.db.audit("idcard", {"name": name, "idno": idno,
                                 "has_photo": bool(extra and extra.get("photo_path"))})
        self._say("身份核验通过，请正对摄像头，为您采集人脸")
        return self._goto("face", "核验通过：%s，请正对摄像头" % name, guest=name, idno=idno)

    def mock_idcard(self):
        name, idno = random.choice(MOCK_GUESTS)
        return self.on_idcard(name, idno, {"mock": True})

    def on_face(self, photo_path=None, score=0.93, passed=True, reason=""):
        with self._lk:
            if self.state["step"] != "face":
                return self.snapshot()
        self.db.audit("face", {"photo": photo_path, "score": score,
                               "passed": bool(passed), "reason": reason})
        if not passed:
            msg = reason or "未通过比对，请正对摄像头再试一次"
            self._say("人脸比对未通过，请正对摄像头再试一次")
            with self._lk:
                self.state["msg"] = msg
                self.state["face_score"] = score
                self.state["face_reason"] = msg
            return self.snapshot()
        self._say("人脸比对成功，请选择您喜欢的房间")
        return self._goto("room", "比对成功，请选择房间", face=photo_path or "snapshot",
                          face_score=score)

    def choose_room(self, room_no):
        with self._lk:
            if self.state["step"] != "room":
                return self.snapshot()
        room = next((r for r in CONF["rooms"] if r["no"] == str(room_no)), None)
        if not room:
            return self.snapshot()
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
        self._say("入住 %s %s，住 %d 晚，请扫码支付" % (in_d[5:], t, nights))
        return self._goto("phone", "请输入手机号，开门码将发送到该号码",
                          stay={"checkin": in_d, "checkin_time": t,
                                "checkout": out_d, "checkout_time": out_t,
                                "nights": nights, "offset": offset},
                          total=total)

    def set_phone(self, phone):
        """录入联系方式（手机号或邮箱），用于接收开门码；校验通过后进入支付。"""
        from ..devices.notify import normalize_phone, valid_phone, valid_email, is_email, mask_contact
        with self._lk:
            if self.state["step"] != "phone":
                return self.snapshot()
        raw = (phone or "").strip()
        if is_email(raw):
            if not valid_email(raw):
                return self.snapshot()
            contact = raw
        else:
            contact = normalize_phone(raw)
            if not valid_phone(contact):
                return self.snapshot()
        self.db.audit("contact", {"contact": mask_contact(contact),
                                  "channel": "email" if is_email(contact) else "sms"})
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
        """RFID 读卡器读到卡片：一律当作「刷房卡退房」。

        入住流程已不再写卡（客人用开门码开门），所以运行期刷到的卡
        只可能是住客回来退房。
        """
        return self._card_unlock(uid)

    def _card_unlock(self, uid):
        """大堂一体机刷房卡：

        - 卡号匹配到在住订单 → **办退房**（作废门锁凭证 + 关单）
        - 匹配不到 → 提示未找到入住记录
        """
        uid = (uid or "").strip().upper()
        order = None
        for o in self.db.inhouse_orders():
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
        try:
            self.db.checkout(order["id"])
        except Exception as e:
            self.db.audit("error", {"where": "checkout", "err": str(e)})

        self.last_card = {"ok": ok, "mode": "checkout", "uid": uid,
                          "room": room, "reason": str(detail)[:40]}
        self.db.audit("lock_checkout", dict(self.last_card))
        self._say("退房成功，开门凭证已作废")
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
            time.sleep(1.5)
        # 三次都没成：不再卡死，带着已生成的开门码进入完成页并标注
        with self._lk:
            code = self.state.get("lock_code")
            room = self.state.get("room")
        if self.state["step"] == "issue" and code:
            # 门锁没应答也要把订单和通知做完：客人手里得有码
            with self._lk:
                st = dict(self.state)
            room_no = (st.get("room") or {}).get("no")
            phone = st.get("phone")
            sms = None
            if phone and room_no:
                sms = self._send_code_sms(phone, room_no, code)
            oid = None
            if room_no:
                try:
                    oid = self.db.create_order(
                        st.get("guest"), st.get("idno"), room_no,
                        st.get("price") or 0, st.get("card_uid"), code,
                        {"lock": "no-response"}, phone=phone, sms_status=sms)
                except Exception as e:
                    self.db.audit("error", {"where": "order_fallback", "err": str(e)})
            self._goto("done", "门锁未响应，凭证已生成（可人工门锁核验）",
                       lock_code=code, order_id=oid, sms_status=sms)
            self._arm_idle()
            self._say("门锁未响应，开门码已生成，请到前台处理")

    def issue(self):
        """生成临时开门码并下发给门锁（可重复调用，已完成的会忽略）。"""
        with self._lk:
            # 只允许在 issue 步骤执行；用户中途「返回」后，后台线程不会误发
            if self.state["step"] != "issue":
                return self.snapshot()
            st = dict(self.state)
        # 门锁板键盘的 "2" 键存在帧对齐缺陷（读数与 0 撞位），
        # 为确保演示可用，开门码只使用 0,1,3-9，不含 2
        _d = "013456789"
        code = "".join(random.choice(_d) for _ in range(6))
        self._last_room = st["room"]["no"]   # 退房时用来作废凭证
        ok, detail = self.lock.issue(st["room"]["no"], st["guest"], code, st["card_uid"], 24 * 60)
        phone = st.get("phone")
        sms_status = None
        if ok and phone:
            sms_status = self._send_code_sms(phone, st["room"]["no"], code)
        oid = self.db.create_order(st["guest"], st["idno"], st["room"]["no"], st["price"],
                                   st["card_uid"], code, {"lock": detail},
                                   phone=phone, sms_status=sms_status)
        if ok:
            self._say("开门码已生成，祝您入住愉快")
            self._goto("done", "开锁凭证已下发，祝您入住愉快", lock_code=code, order_id=oid,
                       sms_status=sms_status)
            self._arm_idle()
            pass
        else:
            self._goto("issue", "门锁下发失败：%s" % detail, lock_code=code)
        return self.snapshot()

    def _send_code_sms(self, phone, room, code):
        """把开门码发给客人（邮箱走邮件，手机号走短信）；返回 'sent' / 'failed:原因'。"""
        from ..devices.notify import mask_contact
        try:
            if self.notifier is None:
                return "failed:通知通道未配置"
            ok, detail, channel = self.notifier.send_code(
                phone, room, code, guest=(self.state.get("guest") or ""))
            self.db.audit("notify", {"contact": mask_contact(phone), "channel": channel,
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
        self._say("已取消，欢迎再次使用")
        return self._goto("idle", "欢迎光临，请触摸屏幕开始入住",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None, sms_status=None)

    def find_order_by_code(self, pin):
        """按开门码找到对应的在住订单。"""
        pin = str(pin or "").strip()
        if not pin:
            return None
        for o in self.db.inhouse_orders():
            code = (o["lock_code"] or "").strip()
            if code and code == pin:
                return o
        return None

    def checkout_guide(self):
        """客人点「我要退房」时调用：播报怎么退房，不改流程状态。"""
        self._say("请将房卡放在读卡区办理退房，没有房卡可以输入开门码")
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
        return {"ok": True, "room": order["room"], "msg": "退房成功", "state": snap}

    def checkout(self, room=None):
        """退房：作废门锁板上的凭证，关单，再回待机。

        room 为空时退回"本单房间"→"最近下发房间"。
        """
        room = room or (self.state.get("room") or {}).get("no") \
            or getattr(self, "_last_room", None)
        ok = False
        detail = ""
        if room and hasattr(self.lock, "revoke"):
            try:
                ok, detail = self.lock.revoke(room)
                self.db.audit("lock_checkout", {"room": room, "ok": ok,
                                                "detail": str(detail)[:60]})
            except Exception as e:
                self.db.audit("error", {"where": "checkout", "err": str(e)})
        # 关掉该房间的在住订单
        try:
            for o in self.db.inhouse_orders():
                if o["room"] == room:
                    self.db.checkout(o["id"])
                    break
        except Exception as e:
            self.db.audit("error", {"where": "order_checkout", "err": str(e)})
        self._say("退房成功，开门凭证已作废")
        return self._goto("idle", "退房完成，凭证已作废｜欢迎再次光临",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None, sms_status=None)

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
        return self._goto("idle", "办理完成｜请到房间用开门码或指纹开锁",
                          guest=None, idno=None, room=None, price=0, card_uid=None,
                          order_id=None, lock_code=None, face=None, phone=None, sms_status=None)

    # ---------- 返回（界面上的 ‹ 按钮）----------
    BACK_MAP = {
        "ident": "idle",
        "face": "ident",
        "room": "face",
        "phone": "room",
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

        empty = dict(guest=None, idno=None, face=None, room=None, price=0,
                     stay=None, total=0, card_uid=None, lock_code=None,
                     order_id=None, phone=None, sms_status=None)
        if target == "idle":
            kw, msg = empty, "欢迎光临，请触摸屏幕开始入住"
        elif target == "ident":
            kw, msg = empty, "芯片面朝上，平放于感应区，保持 6 秒"
        elif target == "face":
            kw = dict(room=None, price=0, card_uid=None, lock_code=None, order_id=None)
            msg = "请正对摄像头"
        elif target == "room":
            kw = dict(room=None, price=0, card_uid=None, stay=None, total=0)
        elif target == "stay":
            kw = dict(card_uid=None)
            msg = "请选择入住日期和住几晚"
            msg = "请选择房间"
        elif target == "pay":
            kw = dict(card_uid=None)
            msg = "请扫描付款码支付"
        else:  # card
            kw = dict(card_uid=None)
            msg = "请将房卡放在读卡区"

        self.db.audit("back", {"from": step, "to": target})
        if target == "idle":
            self._say("已返回待机")
        return self._goto(target, msg, **kw)

    # ---------- 语音 / 服务 ----------
    def voice(self, text, room=None):
        text = (text or "").strip()
        if not text:
            return {"reply": "", "action": None}
        room = room or (self.state.get("room") or {}).get("no") or "8801"
        kind, action = self._route(text)
        if kind in ("灯光", "空调", "窗帘"):
            reply = "好的，已为您%s" % action
            self.db.create_workorder(room, "[设备联动] " + action, "control")
        elif kind == "服务":
            wid = self.db.create_workorder(room, action, "service")
            reply = "已为您呼叫服务：%s，工单号 %d，预计 8 分钟送达" % (action, wid)
        elif kind == "查询":
            # 查询类问题交给端侧大模型自然回答（固定话术只作兜底）
            reply = None
            ck = self._cache_key(text)
            try:
                reply = self.db.cache_get(ck)          # 命中缓存：秒回
            except Exception:
                reply = None
            if reply:
                log("[llm] 命中缓存: %s" % text)
            elif self.llm is not None:
                ok, ans = self._ask_llm_bounded(text, 45.0)
                if ok and ans:
                    reply = ans
                    self._chat_history.append({"user": text, "assistant": ans})
                    self._chat_history[:] = self._chat_history[-4:]
            if not reply:
                reply = self._query(action)
        else:
            # 规则没命中 —— 交给端侧大模型自由回答
            reply, action, kind = None, "chat", "chat"
            ck2 = self._cache_key(text)
            try:
                reply = self.db.cache_get(ck2)
            except Exception:
                reply = None
            if reply:
                log("[llm] 命中缓存: %s" % text)
            elif self.llm is not None:
                ok, ans = self._ask_llm_bounded(text, 45.0)
                if ok and ans:
                    reply = ans
                    self._chat_history.append({"user": text, "assistant": ans})
                    self._chat_history[:] = self._chat_history[-4:]
            if not reply:
                reply = "这个我暂时答不上来，您可以直接问我：早餐在哪、几点退房、健身房在哪、或者让我开灯、送水"
                action = "unknown"
        self._say(reply)
        self.db.audit("voice", {"text": text, "reply": reply})
        # 带唯一 id：HTTP 返回和 SSE 推送是同一条消息，前端按 id 去重，
        # 否则同一次对话会被渲染两遍（用户气泡和回复气泡各两份）
        mid = "%d-%d" % (int(time.time() * 1000), random.randint(100, 999))
        BUS.publish("voice", {"id": mid, "text": text, "reply": reply, "room": room})
        return {"id": mid, "reply": reply, "action": action, "kind": kind, "room": room}

    def listen(self, seconds=4.0):
        """按一下说话：麦克风录音 -> whisper 识别 -> 走 voice() 回复。"""
        if self.asr is None or not self.asr.available():
            return {"ok": False, "text": "", "reply": "语音识别还没准备好",
                    "action": None, "kind": "asr"}
        ok, text = self.asr.listen(seconds)
        if not ok:
            return {"ok": False, "text": "", "reply": text, "action": None, "kind": "asr"}
        r = self.voice(text, (self.state.get("room") or {}).get("no"))
        r["ok"] = True
        r["text"] = text
        return r



    def _ask_llm_bounded(self, text, timeout=10.0):
        """调大模型，最多等 timeout 秒；超时返回 (False, None)。
        后台线程会继续跑完并把答案写进缓存，下次问就秒回。"""
        import threading as _th
        box = {}

        def _work():
            try:
                ok, ans = self.llm.ask(text, history=self._chat_history)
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
        if "退房" in text:
            return "本店退房时间为次日 12:00，支持一键退房，无需到前台"
        if "早餐" in text:
            return "早餐时间为 07:00-10:00，位于 3 层全日制餐厅"
        if "wifi" in text.lower():
            return "无线网络名称 XINSU-GUEST，密码 88888888"
        if "停车" in text:
            return "住店客人可免费停车，凭房卡至 B1 前台登记"
        return "已为您查询"
