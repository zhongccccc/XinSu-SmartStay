# -*- coding: utf-8 -*-
"""客房语音助手（唤醒词：小芯小芯）。

设计要点（实事求是）：
- **唤醒词不是专门的唤醒词模型**。现成开源唤醒词模型（openWakeWord / Porcupine）
  需要针对"小芯小芯"专门训练，拿不到。这里用「持续 VAD 监听 + 语音识别 +
  关键词匹配」实现等效效果：识别出文字后看有没有"小芯"，有才执行。
- 动作走真实设备：灯/风扇走 RK2206 家居板；送物/报修走前台工单。
- 回答用 edge-tts 播报（和设备上其它播报同一套）。
"""
import re
import threading
import time


_OFF = r'(关|关闭|关掉|停|停止|别|不要|灭了|熄)'
_ON = r'(开|打开|开一下|开下|亮|启动)'
_NOUN_FAN = r'(风扇|电扇|吹风)'
_NOUN_LIGHT = r'(灯|灯光|照明)'

# 点歌：把动词后面的歌名抓出来
SONG_REQ_RE = re.compile(
    r'(?:点一首|点首|点歌|点个|我想听|想听|来一首|来首|放一首|放首|播放|放)'
    r'\s*[《「]?([^《》「」，。,.？?！!]{1,20})[》」]?')
MUSIC_MOOD_RE = re.compile(r'(来|放|听|播).{0,3}(轻快|安静|放松|舒缓|温柔|钢琴|舒缓)'
                           r'|(轻快|安静|放松|舒缓)(的|一点|点儿)')
MUSIC_PLAY_RE = re.compile(r'(播放|放|来|听|开).{0,4}(音乐|歌|曲子|轻音乐|钢琴曲)'
                            r'|(音乐|歌曲).{0,3}(放|播)|来点音乐|放首歌')
MUSIC_STOP_RE = re.compile(r'(停止|关闭|关掉|别|不要).{0,4}(音乐|歌|播放|曲子)'
                           r'|(音乐|歌).{0,3}(停|关)')
MUSIC_PAUSE_RE = re.compile(r'(暂停|停一下|先停)')
MUSIC_RESUME_RE = re.compile(r'(继续|接着放|接着播|恢复播放)')
MUSIC_NEXT_RE = re.compile(r'(下一首|换一首|换首歌|下首)')
VOL_UP_RE = re.compile(r'(声音|音量|大声).{0,3}(大|高)|大点声|大声点|太小声')
VOL_DOWN_RE = re.compile(r'(声音|音量).{0,3}(小|低)|小点声|小声点|太吵')
FAN_OFF_RE = re.compile(_OFF + r'.{0,6}' + _NOUN_FAN + r'|' + _NOUN_FAN + r'.{0,6}' + _OFF
                        + r'|别吹了|风太大|太吵了')
FAN_ON_RE = re.compile(_ON + r'.{0,6}' + _NOUN_FAN + r'|' + _NOUN_FAN + r'.{0,6}' + _ON
                       + r'|吹点风|有点热')
LIGHT_OFF_RE = re.compile(_OFF + r'.{0,6}' + _NOUN_LIGHT + r'|' + _NOUN_LIGHT + r'.{0,6}' + _OFF
                          + r'|太亮|有点亮|好亮|刺眼|睡觉')
LIGHT_ON_RE = re.compile(_ON + r'.{0,6}' + _NOUN_LIGHT + r'|' + _NOUN_LIGHT + r'.{0,6}' + _ON
                         + r'|太暗|有点暗|好暗|看不见')


class RoomVoice:
    def __init__(self, ctrl=None, asr=None, audio=None, home=None, db=None,
                 music=None, log=print,
                 wake_words=("小芯", "小新", "小心", "小欣")):
        self.ctrl = ctrl
        self.asr = asr
        self.audio = audio
        self.home = home
        self.db = db
        self.music = music
        self.log = log
        self.wake_words = tuple(wake_words)
        self.running = False
        self._stop = False
        self._th = None
        self.last_text = ""
        self.last_reply = ""
        self.last_ts = 0
        self.last_action = ""
        self.history = []
        self._lk = threading.Lock()
        self._last_reply_ts = 0.0

    # ---------- 唤醒词判断 ----------
    def strip_wake(self, text):
        """去掉唤醒词，返回 (是否唤醒, 剩余指令)。

        注意"小芯小芯"这种重复喊法：去掉第一个之后剩下的还是唤醒词，
        要一并去掉，否则会被当成指令去问大模型。
        """
        t = (text or "").strip()
        woke = False
        changed = True
        while changed:
            changed = False
            for w in self.wake_words:
                if w in t:
                    t = t.replace(w, " ", 1)
                    woke = True
                    changed = True
        t = t.strip(" ，,。.!！?？")
        return woke, t

    # ---------- 指令处理 ----------
    def handle(self, text, room=None):
        """处理一句指令，返回 dict(reply, action, kind)。"""
        t = (text or "").strip()
        if not t:
            return {"reply": "", "action": None, "kind": "empty"}
        room = room or "8801"

        # --- 音乐 ---
        if self.music is not None:
            if VOL_UP_RE.search(t):
                v = self.music.bump_volume(15)
                return self._ret("音量调到 %d%%" % v, "调大音量", "音乐", True, speak=False)
            if VOL_DOWN_RE.search(t):
                v = self.music.bump_volume(-15)
                return self._ret("音量调到 %d%%" % v, "调小音量", "音乐", True, speak=False)
            if MUSIC_STOP_RE.search(t):
                ok, msg = self.music.stop()
                return self._ret("音乐已经关掉了" if ok else "现在没有在放音乐",
                                 "停止音乐", "音乐", ok, duck=False, speak=False)
            if MUSIC_PAUSE_RE.search(t) and self.music.busy():
                ok, msg = self.music.pause()
                return self._ret("音乐已暂停", "暂停音乐", "音乐", ok, duck=False, speak=False)
            if MUSIC_RESUME_RE.search(t) and self.music.busy():
                ok, msg = self.music.resume()
                return self._ret("继续播放", "继续音乐", "音乐", ok, duck=False, speak=False)
            if MUSIC_NEXT_RE.search(t):
                ok, name = self.music.next()
                return self._ret("换一首：%s" % name if ok else "换不了，没有音乐",
                                 "下一首", "音乐", ok, duck=False, speak=False)
            # 点歌：必须是"点/wants"这类明确说法，且抓到歌名
            m = SONG_REQ_RE.search(t)
            if m:
                want = m.group(1).strip(' 　的了吧啊呀')
                # 过滤泛化说法（"点音乐""想听歌"）
                if want and want not in ('音乐', '歌', '歌曲', '曲子', '歌儿') \
                        and not MUSIC_PLAY_RE.fullmatch(want or ''):
                    ok, name = self.music.play_song(want)
                    if ok:
                        return self._ret("为您播放：%s" % name,
                                         "点歌", "音乐", True, duck=False)
                    return self._ret("曲库里没有「%s」，您可以先放点别的" % want,
                                     "点歌未命中", "音乐", False, duck=False)

            if MUSIC_PLAY_RE.search(t) or MUSIC_MOOD_RE.search(t):
                # "安静点的""睡前" 之类可以挑曲子
                pick = None
                if any(k in t for k in ("睡", "安静", "放松")):
                    pick = "04"
                elif any(k in t for k in ("轻快", "开心", "早上")):
                    pick = "02"
                elif any(k in t for k in ("咖啡", "午后")):
                    pick = "05"
                ok, name = self.music.play(name=pick)
                # 音乐已经在响，播报时不要再把它暂停（否则会有几秒空档）
                return self._ret(("为您播放：%s" % name) if ok else "没有找到音乐",
                                 "播放音乐", "音乐", ok, duck=False)
            if any(k in t for k in ("有什么歌", "歌单", "能放什么", "有哪些歌")):
                ts = self.music.titles()
                return self._ret("现在有：%s" % "、".join(ts) if ts else "曲库是空的",
                                 "查歌单", "音乐", True, speak=False)

        # --- 风扇（先判"关"，因为"关风扇"里也含"风扇"）---
        if FAN_OFF_RE.search(t):
            ok = self.home.fan(0) if self.home else False
            return self._ret("好的，风扇关了" if ok else "指令已发出，如果没停请再说一次",
                             "关风扇", "风扇", ok)
        if FAN_ON_RE.search(t):
            ok = self.home.fan(60) if self.home else False
            return self._ret("好的，风扇打开了" if ok else "指令已发出，如果没转请再说一次",
                             "开风扇", "风扇", ok)

        # --- 灯 ---
        if LIGHT_OFF_RE.search(t):
            ok = self.home.light(False) if self.home else False
            return self._ret("好的，灯已经关上了" if ok else "指令已发出，如果没关掉请再说一次",
                             "关灯", "灯光", ok)
        if LIGHT_ON_RE.search(t):
            ok = self.home.light(True) if self.home else False
            return self._ret("好的，灯已经打开了" if ok else "指令已发出，如果灯没亮请再说一次",
                             "开灯", "灯光", ok)

        # --- 送物 / 服务 -> 前台工单 ---
        ITEMS = [("拖鞋", "配送拖鞋"), ("牙刷", "配送牙刷"), ("牙膏", "配送牙膏"),
                 ("水", "配送矿泉水"), ("毛巾", "配送毛巾"), ("浴巾", "配送浴巾"),
                 ("纸巾", "配送纸巾"), ("充电器", "配送充电器"), ("被子", "配送被子"),
                 ("枕头", "配送枕头")]
        for word, action in ITEMS:
            if word in t:
                wid = None
                try:
                    if self.db:
                        wid = self.db.create_workorder(room, action, "service")
                except Exception as e:
                    self.log("[room] 建工单失败: %s" % e)
                reply = ("已经通知前台，马上给您送%s" % word) if wid else \
                        ("已经通知前台送%s，稍后送到" % word)
                return self._ret(reply, action, "服务", True, wid)

        # --- 打扫 / 报修 ---
        if any(k in t for k in ("打扫", "清洁", "收拾房间")):
            wid = None
            try:
                if self.db:
                    wid = self.db.create_workorder(room, "[客房] 打扫房间", "service")
            except Exception:
                pass
            return self._ret("好的，已经安排保洁过去", "打扫", "服务", True, wid)
        if any(k in t for k in ("报修", "坏了", "不工作", "没反应")):
            wid = None
            try:
                if self.db:
                    wid = self.db.create_workorder(room, "[客房] 报修：%s" % t[:30], "repair")
            except Exception:
                pass
            return self._ret("好的，已经报修，维修人员会尽快上门", "报修", "服务", True, wid)

        # --- 其它：交给前台/大模型 ---
        return {"reply": "", "action": None, "kind": "chat"}

    def _ret(self, reply, action, kind, ok=True, wid=None, speak=True, duck=True):
        self.last_reply = reply
        self.last_action = action
        self.last_ts = time.time()
        with self._lk:
            self.history.append({"ts": time.time(), "text": self.last_text,
                                 "reply": reply, "action": action})
            self.history[:] = self.history[-20:]
        self._last_reply_ts = time.time()
        if self.audio and reply and speak:
            ducked = False
            if duck and self.music is not None:
                try:
                    ducked = self.music.duck()
                except Exception:
                    pass
            try:
                self.audio.say(reply)
            except Exception:
                pass
            if ducked:
                try:
                    self.music.unduck(True)
                except Exception:
                    pass
        return {"reply": reply, "action": action, "kind": kind,
                "ok": bool(ok), "workorder": wid}

    # ---------- 持续监听 ----------
    def start(self, seconds=3.0):
        if self.running:
            return False
        self._stop = False
        self.running = True
        self._th = threading.Thread(target=self._loop, args=(seconds,),
                                    daemon=True, name="room-voice")
        self._th.start()
        self.log("[room] 客房语音助手已启动（唤醒词：%s）" % "/".join(self.wake_words))
        return True

    def stop(self):
        self._stop = True
        self.running = False
        self.log("[room] 客房语音助手已停止")

    def _loop(self, seconds):
        while not self._stop:
            try:
                if not (self.asr and self.asr.available()[0]):
                    time.sleep(2)
                    continue
                # 播报期间和播报后 2.5 秒不收音，否则会听自己的声音
                if time.time() - self._last_reply_ts < 2.5:
                    time.sleep(0.5)
                    continue
                if getattr(self.audio, 'playing', None):
                    time.sleep(0.5)
                    continue
                ok, text = self.asr.listen(seconds)
                if not ok or not text:
                    continue
                self.last_text = text
                woke, rest = self.strip_wake(text)
                if not woke:
                    continue
                self.log("[room] 唤醒: %r -> 指令: %r" % (text, rest))
                if not rest:
                    # 只喊了唤醒词：短促回一句，然后立刻再听一次拿指令
                    self._ret("在", "唤醒", "唤醒")
                    time.sleep(0.8)
                    ok2, text2 = self.asr.listen(2.5)
                    if not ok2 or not text2:
                        continue
                    self.last_text = text2
                    woke2, rest2 = self.strip_wake(text2)
                    if not rest2:
                        continue
                    self.log("[room] 第二段指令: %r" % rest2)
                    r2 = self.handle(rest2)
                    if r2.get("kind") == "chat" and self.ctrl:
                        try:
                            self.ctrl.voice(rest2)
                        except Exception:
                            pass
                    continue
                r = self.handle(rest)
                if r.get("kind") == "chat":
                    # 没命中房间指令，交给主流程（大模型/规则）
                    if self.ctrl:
                        try:
                            v = self.ctrl.voice(rest)
                            self.last_reply = v.get("reply", "")
                            self.last_ts = time.time()
                        except Exception as e:
                            self.log("[room] 转主流程失败: %s" % e)
            except Exception as e:
                self.log("[room] 监听异常: %s" % e)
                time.sleep(1)

    def status(self):
        return {"running": self.running, "wake_words": list(self.wake_words),
                "last_text": self.last_text, "last_reply": self.last_reply,
                "last_action": self.last_action, "last_ts": self.last_ts,
                "asr_ready": bool(self.asr and self.asr.available()[0]),
                "history": self.history[-8:]}
