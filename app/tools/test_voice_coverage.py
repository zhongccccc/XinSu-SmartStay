# -*- coding: utf-8 -*-
"""语音覆盖回归（暴力测试用）：把常见说法/口音变体都过一遍，统计规则覆盖率。

跑法: python3 /opt/zhikong/app/tools/test_voice_coverage.py
"""
import os
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

from backend.config import CONF
from backend.core.db import DB
from backend.core.model import Controller
from backend.devices.room_voice import RoomVoice

CONF.setdefault("asr", {})["enabled"] = False
CONF.setdefault("llm", {})["model"] = ""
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
    paused = False

    def info(self):
        return {"ok": True}

    def pause(self):
        pass

    def resume(self):
        pass


class FakeDevices:
    camera = FakeCamera()


class FakeLock:
    def issue(self, *a, **k):
        return True, "issued"

    def revoke(self, *a, **k):
        return True, "revoked"

    def validate_code(self, pin):
        return True, "ok"


class FakeHome:
    def __init__(self):
        self.data = {"temp": 26.0, "hum": 50, "lux": 200, "gas": 60, "pir": 0, "light": 0, "fan": 0}

    def light(self, on):
        self.data["light"] = 1 if on else 0
        return True

    def fan(self, duty):
        self.data["fan"] = 0 if duty <= 0 else int(duty)
        return True


class FakeMusic:
    def __init__(self):
        self._playing = False
        self._paused = False
        self.volume = 70
        self.calls = []

    def busy(self):
        return self._playing

    def play(self, name=None):
        self._playing = True
        self._paused = False
        self.calls.append(("play", name))
        return True, (name or "02")

    def stop(self):
        was = self._playing
        self._playing = False
        self._paused = False
        self.calls.append(("stop",))
        return was, "ok"

    def pause(self):
        self._paused = True
        self.calls.append(("pause",))
        return True, "ok"

    def resume(self):
        self._paused = False
        self.calls.append(("resume",))
        return True, "ok"

    def next(self):
        self.calls.append(("next",))
        return True, "下一首"

    def bump_volume(self, d):
        self.volume = max(0, min(100, self.volume + d))
        return self.volume

    def set_volume(self, v):
        self.volume = v
        return self.volume

    def titles(self):
        return ["舒缓钢琴", "轻快晨光"]

    def play_song(self, want):
        self.calls.append(("song", want))
        return True, want

    def duck(self):
        return False

    def unduck(self, x=None):
        pass

    def status(self):
        return {"playing": self._playing, "paused": self._paused, "volume": self.volume}


def new_rv():
    db = DB(":memory:")
    audio = FakeAudio()
    ctrl = Controller(db=db, devices=FakeDevices(), audio=audio, lock=FakeLock())
    ctrl.state["step"] = "ident"
    ctrl.on_idcard("测试客人", "440305199203182418", {})
    ctrl.on_face(None, 0.68, passed=True, decision="pass")
    ctrl.choose_room("8801")
    ctrl.set_stay(0, 1)
    with ctrl._lk:
        ctrl.state["step"] = "issue"
    try:
        ctrl.issue()
    except Exception:
        pass
    home = FakeHome()
    ctrl.attach_home(home)
    music = FakeMusic()
    rv = RoomVoice(ctrl=ctrl, asr=None, audio=audio, home=home, db=db, music=music, log=lambda *a: None)
    return ctrl, db, audio, home, music, rv


LIGHT_ON = ["开灯", "打开灯", "把灯打开", "把灯开了", "灯打开", "灯开一下", "开一下灯", "开个灯",
            "灯光打开", "打开灯光", "开灯吧", "请开灯", "帮我开灯", "帮我开一下灯", "麻烦开灯",
            "能帮我开灯吗", "可以开灯吗", "可不可以开灯", "灯太暗了", "有点暗", "太暗了", "好暗啊",
            "看不见", "亮一点", "亮一点吧", "开亮一点", "开灯，谢谢", "把大灯打开", "台灯打开",
            "把灯光打开一下", "开一下屋子里的灯", "屋里太暗了", "太黑了开灯", "麻烦把灯开一下"]
LIGHT_OFF = ["关灯", "把灯关了", "把灯关掉", "关一下灯", "灯关掉", "灯光关掉", "关闭灯光", "关掉灯",
             "熄灯", "关灯吧", "帮我关灯", "请关灯", "把灯关一下", "灯太亮了", "有点亮", "太亮",
             "刺眼", "好亮啊", "关灯谢谢", "麻烦关一下灯", "可以关灯吗", "能帮我关灯吗",
             "把大灯关掉", "灯关了", "灯光关掉", "灯太亮能不能关一下", "关掉所有灯", "把灯都关了"]
FAN_ON = ["开风扇", "打开风扇", "把风扇打开", "风扇打开", "风扇开一下", "开一下风扇", "吹点风",
          "来点风", "有点热", "好热", "太热", "很热", "热死了", "开个风扇", "把电扇打开",
          "电扇开一下", "风扇开起来", "帮我开风扇", "请开风扇", "太热了开风扇", "热得不行了",
          "把风扇开一下", "风扇打开吧", "来点凉风"]
FAN_OFF = ["关风扇", "把风扇关了", "关掉风扇", "风扇关掉", "风扇关了", "关闭风扇", "别吹了",
           "不吹了", "风太大", "太吵了", "关一下风扇", "把电扇关了", "帮忙关一下风扇", "关风扇吧",
           "电扇关掉", "把风扇关一下"]
SCENES = {
    "welcome": ["回房模式", "回房", "欢迎模式", "迎宾模式", "回家模式"],
    "read": ["阅读模式", "看书模式", "阅读", "看书", "读书"],
    "movie": ["观影模式", "观影", "影院模式", "看电影", "电影模式"],
    "sleep": ["睡眠模式", "睡觉模式", "晚安模式", "睡眠", "晚安", "睡觉"],
    "night": ["起夜模式", "夜灯模式", "起夜", "夜灯"],
    "eco": ["节能模式", "离房模式", "离家模式", "节能", "省电模式"],
}
SERVICE = ["送两瓶水", "送水", "来瓶水", "送一瓶矿泉水", "送矿泉水", "送一双拖鞋", "送拖鞋",
           "拿双拖鞋", "送牙刷", "送毛巾", "送浴巾", "送被子", "送枕头", "送纸巾", "送充电器",
           "要两瓶水", "帮我送瓶水", "麻烦送双拖鞋", "来两瓶水", "送个牙刷"]
CLEAN = ["打扫房间", "打扫", "清洁", "收拾房间", "帮我打扫一下", "房间打扫一下", "搞卫生"]
REPAIR = ["报修", "空调坏了", "灯坏了", "没反应", "漏水", "报修一下", "叫人来修", "电视机坏了"]
QUERY = ["现在多少度", "温度多少", "现在温度", "屋里多少度", "室内温度多少", "现在几度",
         "房间热不热", "湿度多少", "湿度", "光照多少", "光线怎么样", "亮度", "燃气多少",
         "有没有漏气", "空气怎么样", "房间有人吗", "有没有人", "现在几点", "几点了",
         "现在什么时间", "今天星期几", "今天几号", "温度是多少啊", "房间温度怎么样",
         "现在室温", "室温多少", "屋里现在几度", "房间湿度多少", "现在光线如何"]
MUSIC_PLAY = ["放音乐", "播放音乐", "来点音乐", "放首歌", "放一首歌", "我想听歌", "来一首歌",
              "听音乐", "放点音乐", "播放歌曲", "来首歌", "我想听音乐", "放首轻音乐", "给我放首歌"]
MUSIC_STOP = ["关音乐", "关掉音乐", "关闭音乐", "停止音乐", "不要放音乐", "别放歌了", "把音乐关了",
              "停止播放"]
MUSIC_NEXT = ["下一首", "换一首", "换首歌", "下一首歌"]
MUSIC_RESUME = ["继续播放", "继续放", "接着放", "恢复播放"]
SMALLTALK = ["你好", "您好", "谢谢", "你是谁", "你叫什么名字", "早上好", "晚上好"]
FAN_GEAR = ["风扇调到低档", "风扇低档", "风扇中档", "风扇高档", "把风扇开到低档", "风扇调中档"]
BOTH = ["把灯和风扇都关掉", "灯和风扇都打开", "把灯和风扇都关了", "灯和风扇一起关掉"]
SERVICE_REQ = ["可以送水吗", "能不能送双拖鞋", "能帮我送瓶水吗", "麻烦送个牙刷"]
COMBINED = ["温度湿度怎么样", "现在温湿度怎么样", "温度湿度光照怎么样", "湿度温度多少", "温度和湿度怎么样"]

CASES = []


def run_case(cat, utt, ok, detail=""):
    CASES.append((cat, utt, bool(ok), detail))


def main():
    ctrl, db, audio, home, music, rv = new_rv()

    for u in LIGHT_ON:
        home.data["light"] = 0
        r = rv.handle(u)
        run_case("light_on", u, home.data["light"] == 1,
                 "light=%s reply=%r kind=%s" % (home.data["light"], r.get("reply", "")[:30], r.get("kind")))
    for u in LIGHT_OFF:
        home.data["light"] = 1
        r = rv.handle(u)
        run_case("light_off", u, home.data["light"] == 0,
                 "light=%s reply=%r kind=%s" % (home.data["light"], r.get("reply", "")[:30], r.get("kind")))
    for u in FAN_ON:
        home.data.update({"fan": 0, "temp": 26.0})
        r = rv.handle(u)
        run_case("fan_on", u, home.data["fan"] > 0,
                 "fan=%s reply=%r kind=%s" % (home.data["fan"], r.get("reply", "")[:30], r.get("kind")))
    for u in FAN_OFF:
        home.data["fan"] = 40
        r = rv.handle(u)
        run_case("fan_off", u, home.data["fan"] == 0,
                 "fan=%s reply=%r kind=%s" % (home.data["fan"], r.get("reply", "")[:30], r.get("kind")))
    for key, arr in SCENES.items():
        for u in arr:
            home.data.update({"light": 0, "fan": 0})
            r = rv.handle(u)
            run_case("scene_" + key, u, rv.scene_key == key,
                     "scene=%s reply=%r" % (rv.scene_key, r.get("reply", "")[:30]))
    for u in SERVICE:
        n0 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        r = rv.handle(u)
        n1 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        run_case("service", u, n1 > n0, "wo+%d reply=%r" % (n1 - n0, r.get("reply", "")[:30]))
    for u in CLEAN:
        n0 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        r = rv.handle(u)
        n1 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        run_case("clean", u, n1 > n0, "wo+%d reply=%r" % (n1 - n0, r.get("reply", "")[:30]))
    for u in REPAIR:
        n0 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        r = rv.handle(u)
        n1 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        run_case("repair", u, n1 > n0, "wo+%d reply=%r" % (n1 - n0, r.get("reply", "")[:30]))
    for u in QUERY:
        r = rv.handle(u)
        run_case("query", u, r.get("kind") in ("环境", "时间"), "kind=%s reply=%r" % (r.get("kind"), r.get("reply", "")[:40]))
    for u in MUSIC_PLAY:
        music._playing = False
        music.calls.clear()
        r = rv.handle(u)
        run_case("music_play", u, ("play", ) in [c[:1] for c in music.calls],
                 "calls=%s reply=%r" % (music.calls[-1:], r.get("reply", "")[:30]))
    for u in MUSIC_STOP:
        music._playing = True
        music.calls.clear()
        r = rv.handle(u)
        run_case("music_stop", u, ("stop",) in music.calls, "calls=%s reply=%r" % (music.calls[-1:], r.get("reply", "")[:30]))
    for u in MUSIC_NEXT:
        music._playing = True
        music.calls.clear()
        r = rv.handle(u)
        run_case("music_next", u, ("next",) in music.calls, "calls=%s reply=%r" % (music.calls[-1:], r.get("reply", "")[:30]))
    for u in MUSIC_RESUME:
        music._playing = True
        music._paused = True
        music.calls.clear()
        r = rv.handle(u)
        run_case("music_resume", u, ("resume",) in music.calls, "calls=%s reply=%r" % (music.calls[-1:], r.get("reply", "")[:30]))
    for u in SMALLTALK:
        r = rv.handle(u)
        run_case("smalltalk", u, r.get("kind") not in ("chat", None) and bool(r.get("reply")),
                 "kind=%s reply=%r" % (r.get("kind"), r.get("reply", "")[:40]))
    for u in FAN_GEAR:
        home.data["fan"] = 0
        r = rv.handle(u)
        run_case("fan_gear", u, home.data["fan"] in (30, 60, 90),
                 "fan=%s reply=%r" % (home.data["fan"], r.get("reply", "")[:30]))
    for u in BOTH:
        home.data.update({"light": 0, "fan": 0})
        r = rv.handle(u)
        on = any(k in u for k in ("打开", "开")) and not any(k in u for k in ("关", "停"))
        exp_light = 1 if on else 0
        exp_fan_ok = (home.data["fan"] > 0) if on else (home.data["fan"] == 0)
        run_case("both", u, home.data["light"] == exp_light and exp_fan_ok,
                 "light=%s fan=%s reply=%r" % (home.data["light"], home.data["fan"], r.get("reply", "")[:30]))
    for u in SERVICE_REQ:
        n0 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        r = rv.handle(u)
        n1 = len(db._conn.execute("SELECT * FROM workorders").fetchall())
        run_case("service_req", u, n1 > n0, "wo+%d reply=%r" % (n1 - n0, r.get("reply", "")[:30]))
    for u in COMBINED:
        r = rv.handle(u)
        rep = r.get("reply", "")
        run_case("combined_query", u, r.get("kind") == "环境" and "温度" in rep and "湿度" in rep,
                 "kind=%s reply=%r" % (r.get("kind"), rep[:60]))
    # 没问的字段不能硬塞（“温度湿度”只答温湿度，不答光照；问光照才答光照）
    r1 = rv.handle("温度湿度怎么样").get("reply", "")
    r2 = rv.handle("现在温湿度怎么样").get("reply", "")
    r3 = rv.handle("温度湿度光照怎么样").get("reply", "")
    r4 = rv.handle("环境怎么样").get("reply", "")
    run_case("only_asked", "温度湿度→不答光照", ("光照" not in r1) and ("温度" in r1) and ("湿度" in r1), repr(r1[:60]))
    run_case("only_asked", "温湿度→不答光照", ("光照" not in r2) and ("温度" in r2) and ("湿度" in r2), repr(r2[:60]))
    run_case("only_asked", "温度湿度光照→三个都答", all(k in r3 for k in ("温度", "湿度", "光照")), repr(r3[:60]))
    run_case("only_asked", "环境怎么样→环境全项", all(k in r4 for k in ("温度", "湿度", "光照")), repr(r4[:60]))
    run_case("only_asked", "只问温度→不答湿度", ("温度" in rv.handle("现在多少度").get("reply", "")) and ("湿度" not in rv.handle("现在多少度").get("reply", "")), repr(rv.handle("现在多少度").get("reply", "")[:50]))
    # 关音乐要播报
    music._playing = True
    rep_stop = rv.handle("关音乐").get("reply", "")
    run_case("music_stop_speak", "关音乐（要播报）", ("音乐已关闭" in rep_stop), "reply=%r" % rep_stop)
    # 回声过滤：用户复述环境问题 ≠ 回声
    import time as _t
    rv._spoken = [( _t.time(), "现在温度 26.0 度，湿度 37%" )]
    e_user = rv._looks_like_echo("现在温湿度怎么样")
    e_echo = rv._looks_like_echo("现在温度 26.0 度，湿度 37%")
    run_case("echo_filter", "用户问题不被当回声", e_user is False, "echo=%s" % e_user)
    run_case("echo_filter", "真正的回声仍被过滤", e_echo is True, "echo=%s" % e_echo)
    rv._spoken = []
    run_case("wake", "唤醒词含同音/空格", rv.strip_wake("小 芯 小 芯 开灯")[0] and rv.strip_wake("小星小星开灯")[0],
             str(rv.strip_wake("小 芯 小 芯 开灯")))

    # summary
    from collections import OrderedDict
    cats = OrderedDict()
    for c, u, ok, d in CASES:
        cats.setdefault(c, [0, 0])
        cats[c][1] += 1
        if ok:
            cats[c][0] += 1
    tot = len(CASES)
    good = sum(1 for c in CASES if c[2])
    for c, (p, t) in cats.items():
        mark = "OK " if p == t else "GAP"
        print("%s %-12s %3d/%3d" % (mark, c, p, t))
    print("TOTAL %d/%d (%.1f%%)" % (good, tot, 100.0 * good / max(1, tot)))
    fails = [c for c in CASES if not c[2]]
    print("FAILS %d:" % len(fails))
    for c, u, ok, d in fails:
        print("   [%s] %r  %s" % (c, u, d))
    sys.exit(0 if not fails else 1)


if __name__ == "__main__":
    main()
