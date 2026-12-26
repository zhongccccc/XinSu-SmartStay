# -*- coding: utf-8 -*-
"""业务规则回归（隔离环境：内存 SQLite + 假门锁回执 + 假音频/家居板）

跑法（设备上）:  python3 /opt/zhikong/app/tools/test_business_rules.py
覆盖：
  A. 门锁/订单一致性：首次成功 / 首次失败重试成功 / 连续三次失败 / 撤销失败 / 20 次循环
  B. 语音冗余性：否定句 / 复合指令 / 问句 / 当前在住订单绑定与退房后权限
  C. 入住状态联动：有点热（温度+档位）等
"""
import os
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

from backend.config import CONF, ROOMS                      # noqa: E402
from backend.core.db import DB                             # noqa: E402
from backend.core.model import Controller                  # noqa: E402

CONF.setdefault("asr", {})["enabled"] = False              # 不在测试里加载 ASR 模型
CONF.setdefault("llm", {})["model"] = ""                   # 不加载 LLM
CONF.setdefault("devices", {})["camera_disabled"] = True


class FakeAudio:
    def __init__(self):
        self.said = []
        self.playing = None

    def say(self, text, priority=False, sink=None):
        self.said.append(text)

    def flush(self):
        pass


class FakeCamera:
    def info(self):
        return {"ok": True}

    def pause(self):
        pass

    def resume(self):
        pass

    paused = False


class FakeDevices:
    camera = FakeCamera()


class FakeLock:
    def __init__(self):
        self.issue_results = []
        self.revoke_results = []
        self.calls = []

    def issue(self, room, guest, code, uid, ttl):
        self.calls.append(("issue", room, code))
        return self.issue_results.pop(0) if self.issue_results else (True, "issued")

    def revoke(self, room):
        self.calls.append(("revoke", room))
        return self.revoke_results.pop(0) if self.revoke_results else (True, "revoked")

    def validate_code(self, pin):
        return True, "ok"


class FakeHome:
    def __init__(self):
        self.data = {"temp": 28.6, "hum": 50, "lux": 8, "gas": 70, "pir": 0, "light": 0, "fan": 0}
        self.md = "auto"

    def light(self, on):
        self.data["light"] = 1 if on else 0
        return True

    def fan(self, duty):
        self.data["fan"] = 0 if duty <= 0 else int(duty)
        return True


RESULTS = []


def check(name, cond, extra=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  | " + str(extra)) if extra else ""))


def new_ctrl():
    db = DB(":memory:")
    lock = FakeLock()
    audio = FakeAudio()
    ctrl = Controller(db=db, devices=FakeDevices(), audio=audio, lock=lock)
    return ctrl, db, lock, audio


def goto_issue(ctrl, room="8801", phone=""):
    """走状态机到 issue 步骤（不经过真实人脸）。"""
    ctrl.state["step"] = "ident"
    ctrl.on_idcard("测试客人", "440305199203182418", {})
    ctrl.on_face(None, 0.68, passed=True, decision="pass")
    ctrl.choose_room(room)
    ctrl.set_stay(0, 1)
    if phone:
        ctrl.set_phone(phone)
    # 直接到 issue（跳过支付动作，避免起线程）
    with ctrl._lk:
        ctrl.state["step"] = "issue"
    return ctrl.snapshot()


def orders(db):
    return db._conn.execute("SELECT * FROM orders ORDER BY id").fetchall()


def main():
    print("=== A1 首次下发成功 ===")
    ctrl, db, lock, audio = new_ctrl()
    goto_issue(ctrl)
    lock.issue_results = [(True, "issued")]
    ctrl.issue()
    oo = [dict(r) for r in orders(db)]
    check("A1.1 只有 1 条订单", len(oo) == 1, len(oo))
    check("A1.2 订单状态 inhouse", oo and oo[0]["status"] == "inhouse", oo[0]["status"] if oo else "-")
    check("A1.3 完成页 lock_ok=True", ctrl.state.get("lock_ok") is True and ctrl.state["step"] == "done")

    print("=== A2 首次失败 → 重试成功（同一订单/同一码）===")
    ctrl, db, lock, audio = new_ctrl()
    goto_issue(ctrl)
    lock.issue_results = [(False, "timeout"), (True, "issued")]
    ctrl.issue()
    check("A2.1 失败后仍在 issue 步骤", ctrl.state["step"] == "issue", ctrl.state["step"])
    check("A2.2 失败时不是 inhouse（order=pending）",
          [r["status"] for r in orders(db)] == ["pending"], [r["status"] for r in orders(db)])
    code1 = ctrl.state["lock_code"]
    ctrl.issue()
    oo = [dict(r) for r in orders(db)]
    check("A2.3 重试成功仍只有 1 条订单", len(oo) == 1, len(oo))
    check("A2.4 订单变 inhouse", oo[0]["status"] == "inhouse", oo[0]["status"])
    check("A2.5 重试复用同一开门码", code1 == ctrl.state["lock_code"] and oo[0]["lock_code"] == code1)
    check("A2.6 进入完成页", ctrl.state["step"] == "done")

    print("=== A3 连续三次失败 ===")
    ctrl, db, lock, audio = new_ctrl()
    goto_issue(ctrl, phone="13800138000")
    lock.issue_results = [(False, "timeout")] * 3
    ctrl._auto_issue()          # 内部 sleep 0.4 + 2*1.2s
    oo = [dict(r) for r in orders(db)]
    check("A3.1 仍只有 1 条订单（不是 4 条）", len(oo) == 1, len(oo))
    check("A3.2 订单不是 inhouse（pending）", oo[0]["status"] == "pending", oo[0]["status"])
    check("A3.3 停在待处理步骤，未进完成页", ctrl.state["step"] == "pending", ctrl.state["step"])
    check("A3.4 lock_ok=False", ctrl.state.get("lock_ok") is False)
    check("A3.5 未发送开门码短信", (oo[0].get("sms_status") or "") == "", oo[0].get("sms_status"))
    check("A3.6 房间仍被占用（不可再售）",
          any(r["no"] == "8801" and r["occupied"] for r in ctrl.snapshot()["rooms"]))
    # 前台管理员按房间退房（门锁恢复/人工处理后）应能释放这个 pending 房间
    ctrl.checkout("8801")
    oo = [dict(r) for r in orders(db)]
    check("A3.7 前台按房间退房可释放 pending 订单",
          ctrl.state["step"] == "idle" and oo[0]["status"] == "checkedout",
          "%s / %s" % (ctrl.state["step"], oo[0]["status"]))
    check("A3.8 释放后房间可再售",
          not any(r["no"] == "8801" and r["occupied"] for r in ctrl.snapshot()["rooms"]))

    print("=== A4 退房撤销失败 → 待处理 / 房间仍占用；重试成功才关单 ===")
    ctrl, db, lock, audio = new_ctrl()
    goto_issue(ctrl)
    ctrl.issue()                                  # success
    check("A4.0 入住成功", ctrl.state["step"] == "done" and len([r for r in orders(db) if r["status"] == "inhouse"]) == 1)
    lock.revoke_results = [(False, "no-response")]
    snap = ctrl.checkout("8801")
    oo = [dict(r) for r in orders(db)]
    check("A4.1 撤销失败：step=pending（不是 idle/成功）", ctrl.state["step"] == "pending", ctrl.state["step"])
    check("A4.2 订单标 revoke_pending", oo[0]["status"] == "revoke_pending", oo[0]["status"])
    check("A4.3 仍算占用（不可再售）",
          any(r["no"] == "8801" and r["occupied"] for r in ctrl.snapshot()["rooms"]))
    check("A4.4 没有被标成 checkedout", oo[0]["checkout_at"] is None)
    # 重试退房（凭手机号）
    goto_phone = ctrl.checkout("8801")
    lock.revoke_results = []
    r = ctrl.checkout("8801")
    oo = [dict(r2) for r2 in orders(db)]
    check("A4.5 重试撤销成功 → idle", ctrl.state["step"] == "idle", ctrl.state["step"])
    check("A4.6 订单 checkedout", oo[0]["status"] == "checkedout", oo[0]["status"])
    check("A4.7 房间释放",
          not any(r["no"] == "8801" and r["occupied"] for r in ctrl.snapshot()["rooms"]))

    print("=== A5 连续 20 次 入住/开门/退房，不清空数据库 ===")
    ctrl, db, lock, audio = new_ctrl()
    ok20 = True
    for i in range(20):
        goto_issue(ctrl)
        ctrl.issue()
        if ctrl.state["step"] != "done":
            ok20 = False
            break
        ctrl.checkout("8801")
        if ctrl.state["step"] != "idle":
            ok20 = False
            break
    oo = [dict(r) for r in orders(db)]
    check("A5.1 20 轮全部成功", ok20)
    check("A5.2 订单累计 20 条（未清库）", len(oo) == 20, len(oo))
    check("A5.3 全部 checkedout", all(r["status"] == "checkedout" for r in oo),
          sorted(set(r["status"] for r in oo)))

    print("=== B 语音冗余性 ===")
    import threading
    from backend.devices.room_voice import RoomVoice

    # 准备：一条在住订单
    ctrl, db, lock, audio = new_ctrl()
    goto_issue(ctrl)
    ctrl.issue()
    home = FakeHome()
    ctrl.attach_home(home)
    rv = RoomVoice(ctrl=ctrl, asr=None, audio=audio, home=home, db=db, log=lambda *a: None)
    rv.last_text = ""

    def ask(t):
        r = rv.handle(t)
        return r.get("reply", ""), r.get("action"), r.get("kind")

    home.data.update({"light": 0, "fan": 0})
    rep, act, kind = ask("不要关灯")
    check("B1 否定句『不要关灯』不关灯", home.data["light"] == 0 and "不关灯" in rep, rep)
    rep, act, kind = ask("不要开灯")
    check("B2 否定句『不要开灯』不开灯", home.data["light"] == 0 and "不开灯" in rep, rep)

    n0 = len([r for r in db._conn.execute("SELECT * FROM workorders").fetchall()])
    rep, act, kind = ask("不用送水了")
    n1 = len([r for r in db._conn.execute("SELECT * FROM workorders").fetchall()])
    check("B3 否定句『不用送水了』不建工单", n0 == n1, rep)

    rep, act, kind = ask("热水几点供应？")
    n2 = len([r for r in db._conn.execute("SELECT * FROM workorders").fetchall()])
    check("B4 问句『热水几点供应？』不建送水工单", n2 == n0, "kind=%s reply=%s" % (kind, rep))

    home.data.update({"light": 1, "fan": 40})
    rep, act, kind = ask("关灯，再打开风扇")
    check("B5 复合指令：关灯 + 开风扇 都执行", home.data["light"] == 0 and home.data["fan"] > 0,
          "light=%s fan=%s reply=%s" % (home.data["light"], home.data["fan"], rep))

    home.data.update({"fan": 0, "light": 0})
    rep, act, kind = ask("开灯，然后开风扇")
    check("B6 复合指令（然后）：都执行", home.data["light"] == 1 and home.data["fan"] > 0,
          "light=%s fan=%s" % (home.data["light"], home.data["fan"]))

    # —— 连读（无标点/无连接词）的复合指令：ASR 常识别成「关灯开风扇」——
    home.data.update({"light": 1, "fan": 0})
    rep, act, kind = ask("关灯开风扇")
    check("B6a 连读『关灯开风扇』灯+风扇都执行", home.data["light"] == 0 and home.data["fan"] > 0,
          "light=%s fan=%s reply=%s" % (home.data["light"], home.data["fan"], rep))

    home.data.update({"light": 0, "fan": 40})
    rep, act, kind = ask("开灯关风扇")
    check("B6b 连读『开灯关风扇』灯+风扇都执行", home.data["light"] == 1 and home.data["fan"] == 0,
          "light=%s fan=%s reply=%s" % (home.data["light"], home.data["fan"], rep))

    home.data.update({"light": 1, "fan": 40})
    rep, act, kind = ask("关风扇关灯")
    check("B6c 连读『关风扇关灯』都执行", home.data["light"] == 0 and home.data["fan"] == 0,
          "light=%s fan=%s reply=%s" % (home.data["light"], home.data["fan"], rep))

    home.data.update({"light": 1, "fan": 0})
    rep, act, kind = ask("关灯和开风扇")
    check("B6d 连接词『和』：都执行", home.data["light"] == 0 and home.data["fan"] > 0,
          "light=%s fan=%s" % (home.data["light"], home.data["fan"]))

    home.data.update({"light": 1, "fan": 40})
    rep, act, kind = ask("关灯")
    check("B6e 单指令『关灯』仍正常", home.data["light"] == 0 and home.data["fan"] == 40,
          "light=%s fan=%s" % (home.data["light"], home.data["fan"]))

    # ASR 丢字后的残句：不能静默只做一半，至少要说“灯没听清”
    home.data.update({"light": 1, "fan": 0})
    rep, act, kind = ask("灯在开风扇")
    check("B6f 残句『灯在开风扇』：风扇开 + 提示灯没听清",
          home.data["fan"] > 0 and "没听清" in rep and "灯" in rep,
          "light=%s fan=%s reply=%s" % (home.data["light"], home.data["fan"], rep))

    home.data.update({"light": 1, "fan": 40})
    rep, act, kind = ask("灯关风扇")
    check("B6g 残句『灯关风扇』：风扇关 + 提示灯没听清",
          home.data["fan"] == 0 and "没听清" in rep,
          "light=%s fan=%s reply=%s" % (home.data["light"], home.data["fan"], rep))

    rep, act, kind = ask("送两瓶水")
    wo = db._conn.execute("SELECT * FROM workorders ORDER BY id DESC LIMIT 1").fetchone()
    check("B7 送物绑定当前在住订单房间", wo and wo["room"] == "8801" and wo["text"].startswith("配送"),
          dict(wo) if wo else None)

    # 退房后：语音服务权限结束（服务类拒绝）
    home.data.update({"fan": 0})
    ctrl.checkout("8801")
    rep, act, kind = ask("送两瓶水")
    check("B8 退房后房间语音不响应（未入住不唤醒）", rep == "" and kind == "silent", (rep, kind))
    home.data.update({"light": 0, "fan": 0})
    rep, act, kind = ask("开灯")
    check("B8a 退房后语音不响应（灯未被操作）", home.data["light"] == 0 and rep == "", (rep, kind))
    rep, act, kind = ask("回房模式")
    check("B8b 退房后语音不响应（场景未执行）", home.data["light"] == 0 and rep == "", (rep, kind))

    print("=== C 联动：有点热（温度 + 档位）===")
    ctrl, db, lock, audio = new_ctrl()
    goto_issue(ctrl)
    ctrl.issue()
    home = FakeHome()
    ctrl.attach_home(home)
    rv2 = RoomVoice(ctrl=ctrl, asr=None, audio=audio, home=home, db=db, log=lambda *a: None)
    home.data.update({"temp": 28.6, "fan": 0})
    r_X = rv2.handle("有点热"); rep = r_X.get("reply", "")
    check("C1 室温 28.6 且风扇关 → 开 60 档", home.data["fan"] == 60, "fan=%s reply=%s" % (home.data["fan"], rep))
    home.data.update({"temp": 26.0, "fan": 60})
    r_X = rv2.handle("有点热"); rep = r_X.get("reply", "")
    check("C2 风扇已 60 档 → 再升一档(75)", home.data["fan"] == 75, "fan=%s reply=%s" % (home.data["fan"], rep))
    home.data.update({"temp": 26.0, "fan": 0})
    r_X = rv2.handle("有点热"); rep = r_X.get("reply", "")
    check("C3 室温 26 风扇关 → 开 30 档", home.data["fan"] == 30, "fan=%s" % home.data["fan"])

    print("=== D 回房模式不再联动风扇（2026-12-26 按要求去掉）===")
    home.data.update({"temp": 22.0, "fan": 0, "light": 0})
    r_X = rv2.apply_scene("welcome")
    check("D1 22℃ 回房 → 开灯、不动风扇", home.data["fan"] == 0 and home.data["light"] == 1,
          "fan=%s light=%s reply=%s" % (home.data["fan"], home.data["light"], r_X.get("reply")))
    home.data.update({"temp": 27.0, "fan": 0, "light": 0})
    r_X = rv2.apply_scene("welcome")
    check("D2 27℃ 回房 → 仍不开风扇（只开灯）", home.data["fan"] == 0 and home.data["light"] == 1,
          "fan=%s light=%s reply=%s" % (home.data["fan"], home.data["light"], r_X.get("reply")))
    home.data.update({"temp": 27.0, "fan": 60, "light": 0})
    r_X = rv2.apply_scene("welcome")
    check("D3 27℃ 已开 60 档 → 回房不动风扇", home.data["fan"] == 60 and home.data["light"] == 1,
          "fan=%s light=%s" % (home.data["fan"], home.data["light"]))

    print()
    bad = [n for n, ok in RESULTS if not ok]
    print("TOTAL %d, PASS %d, FAIL %d" % (len(RESULTS), len(RESULTS) - len(bad), len(bad)))
    if bad:
        print("FAILED:", bad)
        sys.exit(1)


if __name__ == "__main__":
    main()
