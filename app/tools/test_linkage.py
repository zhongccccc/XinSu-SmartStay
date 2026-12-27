# -*- coding: utf-8 -*-
"""入住状态联动 回归（隔离：内存 SQLite + 假家居板 + 假语音）。

覆盖：首次开门按光照开灯（暗开/亮不开/只一次）、住客进入温度建议（热才建议/一次）、
首次/退房的服务权限、无在住订单不联动。
跑法：python3 /opt/zhikong/app/tools/test_linkage.py
"""
import os
import sys
from types import MethodType, SimpleNamespace

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

from backend.config import CONF                     # noqa: E402
from backend.core.db import DB                      # noqa: E402
from backend.main import App                        # noqa: E402

CONF.setdefault("asr", {})["enabled"] = False
CONF.setdefault("llm", {})["model"] = ""

RESULTS = []


def check(name, cond, extra=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  | " + str(extra)) if extra else ""))


class FakeHome:
    def __init__(self, temp=22.0, lux=5.0):
        self.data = {"temp": temp, "hum": 50, "lux": lux, "gas": 60, "pir": 0, "light": 0, "fan": 0}
        self.light_calls = []

    def light(self, on):
        self.light_calls.append(on)
        self.data["light"] = 1 if on else 0
        return True

    def fan(self, duty):
        self.data["fan"] = int(duty)
        return True


class FakeAudio:
    def __init__(self):
        self.said = []
        self.room_sink = None

    def say(self, text, priority=False, sink=None):
        self.said.append(text)


class FakeRV:
    def __init__(self):
        self.notes = []

    def note_chat(self, text, reply, action="联动"):
        self.notes.append((text, reply, action))


class Stub:
    """借用 App 的联动方法（_on_door_open / _on_pir_enter / _link_note / _link_order）。"""
    pass


def make_app(db=None, temp=22.0, lux=5.0, last_room=None):
    st = Stub()
    st.db = db or DB(":memory:")
    st.home = FakeHome(temp=temp, lux=lux)
    st.audio = FakeAudio()
    st.room_voice = FakeRV()
    st.ctrl = SimpleNamespace(_last_room=last_room)
    for name in ("_link_order", "_link_note", "_on_door_open", "_welcome_back", "_on_pir_enter"):
        setattr(st, name, MethodType(getattr(App, name), st))
    return st


def add_order(db, room="8803", guest="测试客人"):
    oid = db.create_order(guest, "4403**********18", room, 468, None, "123456",
                          {"lock": "ok"}, phone="13800138000", status="inhouse")
    return oid


def counts(db, kind):
    return db._conn.execute("select count(*) from audit where kind=?", (kind,)).fetchone()[0]


def last_audit(db, kind):
    r = db._conn.execute("select payload from audit where kind=? order by id desc limit 1", (kind,)).fetchone()
    return r[0] if r else ""


def main():
    print("=== A 首次开门 → 光照暗自动开灯（只一次）===")
    db = DB(":memory:")
    oid = add_order(db)
    st = make_app(db, lux=5)
    st._on_door_open()
    check("A1 暗(5lx) → 开灯", st.home.data["light"] == 1 and st.home.light_calls == [True])
    check("A2 客房对话有回房联动语", any("回房" in n[0] for n in st.room_voice.notes), st.room_voice.notes)
    check("A3 审计 first_door light=true", '"light": true' in last_audit(db, "linkage"), last_audit(db, "linkage")[:120])
    n1 = counts(db, "linkage")
    st._on_door_open()
    check("A4 第二次开门不重复联动", counts(db, "linkage") == n1 and len(st.home.light_calls) == 1)

    print("=== B 首次开门 → 光照充足不开灯 ===")
    db = DB(":memory:")
    add_order(db)
    st = make_app(db, lux=80)
    st._on_door_open()
    check("B1 亮(80lx) → 不开灯", st.home.data["light"] == 0 and st.home.light_calls == [])
    check("B2 回话提到光线充足", any("光线充足" in n[1] for n in st.room_voice.notes), st.room_voice.notes)
    check("B3 审计 light=null", '"light": null' in last_audit(db, "linkage"))

    print("=== C 住客进入 → 已按要求去掉自动开风扇/温度联动 ===")
    db = DB(":memory:")
    add_order(db)
    st = make_app(db, temp=28.5)
    st._on_pir_enter()
    check("C1 28.5℃ → 不自动开风扇、不发提示",
          st.home.data["fan"] == 0 and len(st.room_voice.notes) == 0,
          "fan=%s notes=%s" % (st.home.data["fan"], st.room_voice.notes))
    check("C2 无 enter_temp 审计", '"kind": "enter_temp"' not in last_audit(db, "linkage"))

    print("=== D 无在住订单 → 不联动 ===")
    db = DB(":memory:")
    st = make_app(db, temp=29, lux=1)
    st._on_door_open(); st._on_pir_enter()
    check("D1 无订单 → 不动灯/不建议", st.home.light_calls == [] and st.room_voice.notes == [])

    print("=== E _link_order 优先最近门锁的房间 ===")
    db = DB(":memory:")
    add_order(db, "8801"); add_order(db, "8802")
    st = make_app(db, last_room="8801")
    check("E1 _last_room=8801 → 选 8801", st._link_order()["room"] == "8801", st._link_order()["room"])
    st2 = make_app(db, last_room=None)
    check("E2 无 _last_room → 最新在住单 8802", st2._link_order()["room"] == "8802", st2._link_order()["room"])

    print("=== F 每次「输密码」进门 → 欢迎回来 ===")
    db = DB(":memory:")
    add_order(db)
    st = make_app(db, lux=80)
    st._on_door_open("keypad")
    check("F1 输密码进门 → 客房屏有『欢迎回来』",
          any("欢迎回来" in n[1] for n in st.room_voice.notes), st.room_voice.notes)
    check("F2 输密码进门 → 客房音响播报『欢迎回来』",
          any("欢迎回来" in a for a in st.audio.said), st.audio.said)
    n_notes = len(st.room_voice.notes)
    st._on_door_open("keypad")
    welcomes = sum(1 for a in st.audio.said if "欢迎回来" in a)
    check("F3 再输一次密码 → 仍然欢迎（每次都要）",
          welcomes >= 2 and len(st.room_voice.notes) > n_notes, "welcomes=%d notes=%s" % (welcomes, st.room_voice.notes))
    n_notes2 = len(st.room_voice.notes)
    st._on_door_open("card")
    check("F4 刷卡/远程进门不重复欢迎（只有首次开门联动）",
          len(st.room_voice.notes) == n_notes2, st.room_voice.notes)
    check("F5 审计有 welcome_back", counts(db, "welcome_back") >= 2, counts(db, "welcome_back"))

    print()
    bad = [n for n, ok in RESULTS if not ok]
    print("TOTAL %d, PASS %d, FAIL %d" % (len(RESULTS), len(RESULTS) - len(bad), len(bad)))
    if bad:
        print("FAILED:", bad)
        sys.exit(1)


if __name__ == "__main__":
    main()
