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
ENV_ALL_RE = re.compile(r'环境.{0,3}(怎么样|如何|情况|数据)|温湿度|房间状态')
TEMP_RE = re.compile(r'(温度|多少度|几度|冷不冷|热不热|多少℃)')
HUM_RE = re.compile(r'(湿度|潮不潮|干不干|潮湿度)')
LUX_RE = re.compile(r'(光照|光线|亮度|多亮|亮不亮|暗不暗|采光)')
GAS_RE = re.compile(r'(燃气|煤气|空气|漏气|气体)')
PIR_RE = re.compile(r'(有没有人|有人吗|房间里有人|人体感应)')
FAN_DOWN_RE = re.compile(r'(风|风扇).{0,3}(小|低|弱)|小点风|小一点|太吵了轻点')
FAN_UP_RE = re.compile(r'(风|风扇).{0,3}(大|高|强)|大点风|大一点')
FAN_OFF_RE = re.compile(_OFF + r'.{0,6}' + _NOUN_FAN + r'|' + _NOUN_FAN + r'.{0,6}' + _OFF
                        + r'|别吹了|风太大|太吵了')
FAN_ON_RE = re.compile(_ON + r'.{0,6}' + _NOUN_FAN + r'|' + _NOUN_FAN + r'.{0,6}' + _ON
                       + r'|吹点风|有点热')
LIGHT_OFF_RE = re.compile(_OFF + r'.{0,6}' + _NOUN_LIGHT + r'|' + _NOUN_LIGHT + r'.{0,6}' + _OFF
                          + r'|太亮|有点亮|好亮|刺眼|睡觉')
LIGHT_ON_RE = re.compile(_ON + r'.{0,6}' + _NOUN_LIGHT + r'|' + _NOUN_LIGHT + r'.{0,6}' + _ON
                         + r'|太暗|有点暗|好暗|看不见')


# 否定句：不要关灯 / 不用送水了 / 别开风扇 …（命中后不执行任何动作）
NEG_RE = re.compile(r'(不要|不用|不需要|无需|不必|甭|别)\s*(?:再|给我|帮我)?\s*'
                    r'(?:关灯|关掉|关闭|关|开灯|打开|开|送|送一|放|播放|启动|停)')

FAN_ON_DUTY = 30      # 语音「开风扇」的默认占空比（0-99，越小越安静）
FAN_STEP = 15         # 每次「风大点 / 风小点」的调整幅度
FAN_MIN = 10
FAN_MAX = 99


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
        self.scene_key = ""
        self.scene_name = ""
        self._spoken = []          # [(ts, text)] 最近播报过的回复，用于回声过滤

    # ---------- 唤醒词判断 ----------
    def strip_wake(self, text):
        """去掉唤醒词，返回 (是否唤醒, 剩余指令)。

        注意"小芯小芯"这种重复喊法：去掉第一个之后剩下的还是唤醒词，
        要一并去掉，否则会被当成指令去问大模型。
        """
        t = (text or "").strip()
        woke = False
        # 只在句子开头附近找唤醒词：整段对话里偶然出现"小心"不算
        head = t[:8]
        changed = True
        while changed:
            changed = False
            for w in self.wake_words:
                if w in head:
                    t = t.replace(w, " ", 1)
                    woke = True
                    changed = True
                    head = t[:8]
        t = t.strip(" ，,。.!！?？")
        return woke, t

    # ---------- 问句判定 ----------
    @staticmethod
    def _is_question(text):
        """判断是不是真的在问问题（决定要不要起大模型）。"""
        t = (text or "").strip()
        if len(t) < 3:
            return False
        if t.endswith(("？", "?")):
            return True
        keys = ("吗", "什么", "怎么", "怎样", "如何", "哪里", "哪儿", "哪个",
                "在哪", "几楼", "几层", "多久", "什么时候", "可不可以", "行不行",
                "几点", "多少", "有没有", "能不能", "可以吗", "是不是",
                "为什么", "多少钱", "多远", "在不在")
        return any(k in t for k in keys)

    # ---------- 回声过滤 ----------
    def _remember_spoken(self, text):
        if not text:
            return
        self._spoken.append((time.time(), text))
        self._spoken[:] = self._spoken[-10:]

    def _looks_like_echo(self, text):
        """ASR 听到的是不是我们自己刚播报的回复（TTS 回声）。"""
        import re as _re

        def _n(z):
            return _re.sub(r"[\s，。,.!！?？、；;：:«»《》()（）]", "", z or "")

        t = _n(text)
        if not t:
            return False
        now = time.time()
        try:
            import difflib
            cand = list(self._spoken[-6:]) + list(getattr(self.audio, "_recent_said", [])[-12:])
            for ts, r in cand:
                if now - ts > 25:
                    continue
                rr = _n(r)
                if not rr:
                    continue
                if t in rr or rr in t:
                    return True
                if difflib.SequenceMatcher(None, t, rr).ratio() > 0.52:
                    return True
        except Exception:
            pass
        return False

    # ---------- 场景模式（灯 / 风扇 / 音乐 一键联动） ----------
    SCENE_DEFS = {
        "welcome": ("回房模式", ("回房模式", "回房", "欢迎模式", "迎宾模式")),
        "read": ("阅读模式", ("阅读模式", "看书模式", "阅读")),
        "movie": ("观影模式", ("观影模式", "观影", "影院模式", "看电影")),
        "sleep": ("睡眠模式", ("睡眠模式", "睡觉模式", "晚安模式", "睡眠", "晚安")),
        "night": ("起夜模式", ("起夜模式", "夜灯模式", "起夜", "夜灯")),
        "eco": ("节能模式", ("节能模式", "离房模式", "离家模式", "节能")),
    }

    def detect_scene(self, text):
        t = (text or "").strip()
        for key, (_name, kws) in self.SCENE_DEFS.items():
            for k in kws:
                if k in t:
                    return key
        return None

    def apply_scene(self, key):
        """执行场景：灯 + 风扇 + 音乐 一起动。返回 dict(reply, action, ok, duck)。"""
        name = self.SCENE_DEFS.get(key, ("场景",))[0]
        light_on = fan = None
        music = None
        if key == "welcome":
            light_on, fan, music = True, 30, "02"
            # 2026-12-26：风扇随温度 —— 26℃ 以下回房不开风扇
            _temp = None
            try:
                if self.home is not None:
                    _temp = (self.home.data or {}).get("temp")
            except Exception:
                _temp = None
            if _temp is not None and float(_temp) < 26.0:
                fan = 0
                reply = "欢迎回来！室温 %.1f 度很舒适，已为您开灯并播放轻快晨光" % float(_temp)
            elif _temp is not None:
                reply = "欢迎回来！室温 %.1f 度，已为您开灯、风扇低档，并播放轻快晨光" % float(_temp)
            else:
                reply = "欢迎回来！已为您开灯、风扇低档，并播放轻快晨光"
        elif key == "read":
            light_on, fan, music = True, 60, "01"
            reply = "阅读模式：灯已打开、风扇中档，为您播放舒缓钢琴"
        elif key == "movie":
            light_on, fan, music = False, 30, "stop"
            reply = "观影模式：灯光已关、风扇低档，音乐已停"
        elif key == "sleep":
            light_on, fan, music = False, 0, "stop"
            reply = "晚安，已为您关灯、关风扇，音乐也停了"
        elif key == "night":
            light_on, fan, music = True, 0, "stop"
            reply = "起夜灯已打开，注意脚下"
        else:
            light_on, fan, music = False, 0, "stop"
            reply = "已进入节能模式：灯、风扇已关，音乐已停"
        ok = True
        try:
            if self.home is not None:
                if light_on is not None:
                    ok = bool(self.home.light(bool(light_on))) and ok
                if fan is not None:
                    ok = bool(self.home.fan(int(fan))) and ok
        except Exception as e:
            self.log("[room] 场景设备执行失败: %s" % e)
            ok = False
        if self.music is not None:
            try:
                if music == "stop":
                    self.music.stop()
                elif music:
                    self.music.play(name=music)
            except Exception as e:
                self.log("[room] 场景音乐失败: %s" % e)
        self.scene_key = key
        self.scene_name = name
        self.last_reply = reply
        self.last_action = name
        self.last_ts = time.time()
        return {"reply": reply, "action": name, "ok": ok, "duck": music == "stop"}

    def apply_scene_auto(self, key):
        """入住/退房联动：执行场景 + 写进客房对话 + 客房音响播报。"""
        r = self.apply_scene(key)
        text = {"welcome": "入住联动 · 回房模式",
                "eco": "退房联动 · 节能模式"}.get(key, "自动联动")
        # 2026-12-26：入住联动时客人还在大堂、还没进房/输开门码 → 不能播“欢迎回来”，
        # 也不播报；只静默执行设备联动 + 客房屏留记录。
        silent = (key == "welcome")
        if silent:
            r = dict(r)
            r["reply"] = "房间已为您准备好：迎宾模式已开启"
            self.last_reply = r["reply"]
        try:
            self.note_chat(text, r["reply"], r["action"])
        except Exception:
            pass
        if silent:
            return r
        try:
            self._last_reply_ts = time.time()
            rs = getattr(self.audio, "room_sink", "") or None
            if r["reply"]:
                self.audio.say(r["reply"], sink=rs)
                self._remember_spoken(r["reply"])
        except Exception:
            pass
        return r

    # ---------- 指令处理 ----------
    def _bound_room(self):
        """当前在住订单绑定的房间（送物/报修/打扫都记到这个房间）。"""
        ctrl = self.ctrl
        if ctrl is None:
            return ""
        try:
            orders = ctrl.db.inhouse_orders()
            if orders:
                return orders[0]["room"]
        except Exception:
            pass
        return ""

    @staticmethod
    def _neg_what(t):
        if "灯" in t:
            return "关灯" if "关" in t else "开灯"
        if "风扇" in t or "风" in t:
            return "关风扇" if "关" in t else "开风扇"
        if "水" in t:
            return "送水"
        if "音乐" in t or "歌" in t:
            return "放音乐"
        return "操作"

    # 连读（没有标点/连接词）的复合指令起点：关灯开风扇 / 开灯关风扇 / 关风扇关灯 / 关灯放音乐 …
    _ACTION_START = re.compile(
        r'(?:打开|关闭|关掉|关|开|停|停止|熄|灭了|放|播放|暂停|继续|送|要)'
        r'(?:灯|灯光|照明|风扇|电扇|音乐|歌曲|歌|水|拖鞋|牙刷|牙膏|毛巾|浴巾|纸巾|'
        r'充电器|被子|枕头|打扫|报修)'
        r'|(?:来点|来首|来一首)(?:音乐|歌)')

    @classmethod
    def _split_compound(cls, t):
        """复合指令拆分：按标点/连接词拆，再加一层「连读」拆分。

        ASR 常把「关灯，开风扇」识别成没有停顿的「关灯开风扇」，
        只剩一个分句时原来的逻辑会把「关灯开风扇」当成一整句，被 FAN_OFF_RE
        （关…风扇）先命中 → 只动风扇、灯不动。这里在第二个动作起点处切开。
        """
        parts = [x.strip(" ，,。;；") for x in
                 re.split(r"[，,；;。！!？?\s]+|然后|接着|再|并且|并|顺便|同时|以及|还有|和|跟",
                          t or "")]
        out = []
        for p in parts:
            if not p:
                continue
            idx = [m.start() for m in cls._ACTION_START.finditer(p)]
            cuts = [0] + [i for i in idx if i > 0]
            if len(cuts) > 1:
                for a, b in zip(cuts, cuts[1:] + [len(p)]):
                    seg = p[a:b].strip()
                    if seg:
                        out.append(seg)
            else:
                out.append(p)
        return out

    def _compound(self, parts, room):
        """复合指令：逐条执行（_quiet 下不逐条播报/写历史），最后合并成一句。"""
        self._quiet = True
        replies, actions, kinds, unsure = [], [], [], []
        ok = True
        try:
            for p in parts:
                r = self.handle(p, room)
                if r.get("kind") == "chat" and not r.get("reply"):
                    # ASR 丢字后的残句（如「灯在开风扇」→「灯在」/「灯关风扇」→「灯」）：
                    # 灯/风扇只剩名词、没有动词 → 不要静默吞掉，要回一句“没听清要开还是关”。
                    if ("灯" in p) or ("风扇" in p) or ("电扇" in p):
                        unsure.append("灯" if "灯" in p else "风扇")
                    continue
                if r.get("reply"):
                    replies.append(r["reply"])
                if r.get("action"):
                    actions.append(r["action"])
                kinds.append(r.get("kind") or "")
                ok = ok and bool(r.get("ok", True))
        finally:
            self._quiet = False
        clarify = ""
        if unsure:
            clarify = "没听清%s要开还是关，请再说一遍" % "、".join(dict.fromkeys(unsure))
        if not replies:
            if clarify:
                return self._ret(clarify, "没听清", "语音", False)
            return {"reply": "", "action": None, "kind": "chat"}
        if clarify:
            replies.append(clarify)
        return self._ret("；".join(replies), "、".join(a for a in actions if a) or "复合指令",
                         kinds[0] if kinds else "复合", ok)

    def handle(self, text, room=None):
        """入口：否定句 / 复合指令 / 场景 优先，其余走 _handle。"""
        t0 = (text or "").strip()
        if not t0:
            return {"reply": "", "action": None, "kind": "empty"}
        # 2026-12-26：未入住 → 房间语音助手不响应（按住说话 / 唤醒词 都不应答）
        if self.ctrl is not None and not self._bound_room():
            return {"reply": "", "action": None, "kind": "silent"}
        # 绑定当前在住订单的房间（无在住时保留传入的 room，仅用于兜底显示）
        try:
            bind = self._bound_room()
            if bind:
                room = bind
        except Exception:
            pass
        # 1) 否定句：不要关灯 / 不用送水了 → 不动作，回一句
        if NEG_RE.search(t0):
            return self._ret("好的，不%s" % self._neg_what(t0), "否定指令", "对话", True)
        # 2) 复合指令：关灯，再打开风扇
        parts = self._split_compound(t0)
        if len(parts) > 1:
            return self._compound(parts, room)
        # 3) 场景
        _sk = self.detect_scene(t0)
        if _sk:
            if self.ctrl is not None and not self._bound_room():
                return self._ret("已退房／未入住：房间设备已停用，请先办理入住",
                                 "设备未授权", "场景", False)
            r = self.apply_scene(_sk)
            return self._ret(r["reply"], r["action"], "场景", r["ok"], duck=r["duck"])
        self.scene_key = ""
        self.scene_name = ""
        return self._handle(t0, room)

    def _handle(self, text, room=None):
        """处理一句指令，返回 dict(reply, action, kind)。"""
        t = (text or "").strip()
        if not t:
            return {"reply": "", "action": None, "kind": "empty"}
        room = room or "8801"
        _q = self._is_question(t)      # 问句：不触发 灯/风扇/送物/报修 这类“动作”

        # 2026-12-26：退房成功 → 语音服务权限结束（设备控制也停用）
        if not _q and self.ctrl is not None and not self._bound_room():
            _dev = any(rx.search(t) for rx in (
                LIGHT_ON_RE, LIGHT_OFF_RE, FAN_ON_RE, FAN_OFF_RE, FAN_UP_RE, FAN_DOWN_RE,
                MUSIC_PLAY_RE, MUSIC_STOP_RE, MUSIC_PAUSE_RE, MUSIC_RESUME_RE, MUSIC_NEXT_RE,
                MUSIC_MOOD_RE, SONG_REQ_RE, VOL_UP_RE, VOL_DOWN_RE))
            if _dev:
                return self._ret("已退房／未入住：房间设备已停用，请先办理入住",
                                 "设备未授权", "设备", False)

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

        # --- 环境数据查询（放在灯/风扇之前，"亮度"里含"亮"不会误触）---
        if self.home is not None:
            dt = self.home.data or {}

            def _num(k, dflt=None):
                v = dt.get(k)
                return dflt if v is None else v

            if ENV_ALL_RE.search(t):
                tp, hu, lx = dt.get("temp"), dt.get("hum"), dt.get("lux")
                if tp is None and hu is None:
                    return self._ret("暂时读不到房间环境数据", "查环境", "环境", False)
                parts = []
                if tp is not None:
                    parts.append("温度 %.1f 度" % float(tp))
                if hu is not None:
                    parts.append("湿度 %.0f%%" % float(hu))
                if lx is not None:
                    parts.append("光照 %d" % int(lx))
                return self._ret("房间现在 " + "，".join(parts), "查环境", "环境", True)
            if TEMP_RE.search(t):
                tp = dt.get("temp")
                if tp is None:
                    return self._ret("温度暂时读不到", "查温度", "环境", False)
                v = float(tp)
                hint = "，偏热" if v >= 28 else ("，偏凉" if v <= 18 else "，很舒适")
                return self._ret("现在温度 %.1f 度%s" % (v, hint), "查温度", "环境", True)
            if HUM_RE.search(t):
                hu = dt.get("hum")
                if hu is None:
                    return self._ret("湿度暂时读不到", "查湿度", "环境", False)
                v = float(hu)
                hint = "，比较潮湿" if v >= 70 else ("，有点干" if v <= 30 else "，很舒适")
                return self._ret("现在湿度 %.0f%%%s" % (v, hint), "查湿度", "环境", True)
            if LUX_RE.search(t):
                lx = dt.get("lux")
                if lx is None:
                    return self._ret("光照暂时读不到", "查光照", "环境", False)
                v = int(lx)
                if v < 50:
                    hint = "，房间偏暗"
                elif v < 300:
                    hint = "，光线适中"
                else:
                    hint = "，光线很亮"
                return self._ret("现在光照 %d%s" % (v, hint), "查光照", "环境", True)
            if GAS_RE.search(t):
                g = dt.get("gas")
                if g is None:
                    return self._ret("燃气读数暂时读不到", "查燃气", "环境", False)
                v = int(g)
                if v >= 2000:
                    return self._ret("燃气读数 %d，偏高，请注意通风" % v, "查燃气", "环境", True)
                return self._ret("燃气读数 %d，正常" % v, "查燃气", "环境", True)
            if PIR_RE.search(t):
                p = int(dt.get("pir") or 0)
                return self._ret("检测到房间有人" if p else "房间现在没有人",
                                 "查人体", "环境", True)

        # --- 风扇（先判"关"，再判调速，最后判开）---
        if not _q and FAN_OFF_RE.search(t):
            ok = self.home.fan(0) if self.home else False
            return self._ret("好的，风扇关了" if ok else "指令已发出，如果没停请再说一次",
                             "关风扇", "风扇", ok)
        if not _q and self.home is not None and (FAN_DOWN_RE.search(t) or FAN_UP_RE.search(t)):
            cur = int(self.home.data.get("fan") or 0)
            if cur <= 0:
                ok = self.home.fan(FAN_ON_DUTY)
                return self._ret("风扇刚才没开，已开到 %d 档" % FAN_ON_DUTY if ok
                                 else "指令已发出，如果没转请再说一次",
                                 "开风扇", "风扇", ok)
            step = -FAN_STEP if FAN_DOWN_RE.search(t) else FAN_STEP
            duty = max(FAN_MIN, min(FAN_MAX, cur + step))
            ok = self.home.fan(duty)
            return self._ret("风量调到 %d 档" % duty if ok else "指令已发出，如果没变请再说一次",
                             "调风量", "风扇", ok)
        if not _q and any(k in t for k in ("有点热", "好热", "太热", "很热", "热死")):
            # 「有点热」：结合当前温度与风扇状态决定档位
            dt = (self.home.data or {}) if self.home is not None else {}
            temp = dt.get("temp")
            cur = int(dt.get("fan") or 0)
            if cur <= 0:
                duty = 60 if (temp is not None and float(temp) >= 28.0) else 30
            else:
                duty = min(FAN_MAX, cur + FAN_STEP)
            ok = self.home.fan(duty) if self.home is not None else False
            tstr = ("现在室温 %.1f 度，" % float(temp)) if temp is not None else ""
            if cur <= 0:
                how = "风扇已开到 %d 档" % duty
            else:
                how = "风扇从 %d 档调到 %d 档" % (cur, duty)
            return self._ret(tstr + (how if ok else "调风扇没成功，请再说一次"),
                             "调风扇(有点热)", "风扇", ok)
        if not _q and FAN_ON_RE.search(t):
            ok = self.home.fan(FAN_ON_DUTY) if self.home else False
            return self._ret("好的，风扇打开了" if ok else "指令已发出，如果没转请再说一次",
                             "开风扇", "风扇", ok)

        # --- 灯 ---
        if not _q and LIGHT_OFF_RE.search(t):
            ok = self.home.light(False) if self.home else False
            return self._ret("好的，灯已经关上了" if ok else "指令已发出，如果没关掉请再说一次",
                             "关灯", "灯光", ok)
        if not _q and LIGHT_ON_RE.search(t):
            ok = self.home.light(True) if self.home else False
            return self._ret("好的，灯已经打开了" if ok else "指令已发出，如果灯没亮请再说一次",
                             "开灯", "灯光", ok)

        # --- 送物 / 服务 -> 前台工单 ---
        ITEMS = [("拖鞋", "配送拖鞋"), ("牙刷", "配送牙刷"), ("牙膏", "配送牙膏"),
                 ("水", "配送矿泉水"), ("毛巾", "配送毛巾"), ("浴巾", "配送浴巾"),
                 ("纸巾", "配送纸巾"), ("充电器", "配送充电器"), ("被子", "配送被子"),
                 ("枕头", "配送枕头")]
        if not _q:
            for word, action in ITEMS:
                if word in t:
                    # 送物只对“当前在住订单”的房间有效（退房后语音服务权限结束）
                    if self.ctrl is not None and not self._bound_room():
                        return self._ret("当前没有在住订单，客房服务暂不可用，请先办理入住",
                                         "服务未授权", "服务", False)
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
        if not _q and any(k in t for k in ("打扫", "清洁", "收拾房间")):
            if self.ctrl is not None and not self._bound_room():
                return self._ret("当前没有在住订单，客房服务暂不可用，请先办理入住",
                                 "服务未授权", "服务", False)
            wid = None
            try:
                if self.db:
                    wid = self.db.create_workorder(room, "[客房] 打扫房间", "service")
            except Exception:
                pass
            return self._ret("好的，已经安排保洁过去", "打扫", "服务", True, wid)
        if not _q and any(k in t for k in ("报修", "坏了", "不工作", "没反应")):
            if self.ctrl is not None and not self._bound_room():
                return self._ret("当前没有在住订单，客房服务暂不可用，请先办理入住",
                                 "服务未授权", "服务", False)
            wid = None
            try:
                if self.db:
                    wid = self.db.create_workorder(room, "[客房] 报修：" + (t if t.strip() != "报修" else "设备故障")[:30], "repair")
            except Exception:
                pass
            return self._ret("好的，已经报修，维修人员会尽快上门", "报修", "服务", True, wid)

        # --- 其它：交给前台/大模型 ---
        return {"reply": "", "action": None, "kind": "chat"}

    def _out_sink(self):
        """回复播报用哪个音响：默认房间音响；一体机「小芯」按钮临时覆盖为空 → 一体机音响。"""
        if getattr(self, "_sink_override", None) is not None:
            return self._sink_override or None
        return getattr(self.audio, "room_sink", "") or None

    def _ret(self, reply, action, kind, ok=True, wid=None, speak=True, duck=True):
        if getattr(self, "_quiet", False):
            return {"reply": reply, "action": action, "kind": kind, "ok": ok,
                    "workorder": wid}
        self.last_reply = reply
        self.last_action = action
        self.last_ts = time.time()
        with self._lk:
            self.history.append({"ts": time.time(), "text": self.last_text,
                                 "reply": reply, "action": action, "source": "room"})
            self.history[:] = self.history[-20:]
        self._last_reply_ts = time.time()
        if speak:
            self._remember_spoken(reply)
        if self.audio and reply and speak:
            ducked = False
            if duck and self.music is not None:
                try:
                    ducked = self.music.duck()
                except Exception:
                    pass
            try:
                rs = self._out_sink()
                self.audio.say(reply, sink=rs)
            except Exception:
                pass
            if ducked:
                try:
                    self.music.unduck(True)
                except Exception:
                    pass
        return {"reply": reply, "action": action, "kind": kind,
                "ok": bool(ok), "workorder": wid}

    def note_chat(self, text, reply, action="chat"):
        """把大模型问答记进 history，供客房屏对话区回看。"""
        if not reply:
            return
        with self._lk:
            self.history.append({"ts": time.time(), "text": text,
                                 "reply": reply, "action": action or "chat",
                                 "source": "room"})
            self.history[:] = self.history[-20:]
        self.last_reply = reply
        self.last_ts = time.time()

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
        # 等待监听线程真正退出（它可能正在录音，最长几秒）——
        # 否则释放不了麦克风，紧接着的「按住说话」会录音失败。
        th = getattr(self, "_th", None)
        if th is not None and th.is_alive() and th is not threading.current_thread():
            try:
                if self.asr is not None and hasattr(self.asr, "abort"):
                    self.asr.abort()          # 打断正在进行的录音，快速让出麦克风
            except Exception:
                pass
            th.join(timeout=8.0)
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
                    time.sleep(0.4)      # 没听到内容也让出 CPU
                    continue
                if self._looks_like_echo(text):
                    self.log("[room] 忽略回声: %r" % text[:24])
                    continue
                self.last_text = text
                woke, rest = self.strip_wake(text)
                if not woke:
                    continue
                # 2026-12-26：未入住（没有在住订单）→ 不唤醒、不回应
                if self.ctrl is not None and not self._bound_room():
                    self.log("[room] 未入住：忽略唤醒 %r" % text[:16])
                    continue
                self.log("[room] 唤醒: %r -> 指令: %r" % (text, rest))
                if not rest:
                    # 只喊了唤醒词：短促回一句，然后立刻再听一次拿指令
                    self._ret("在", "唤醒", "唤醒")
                    time.sleep(0.8)
                    ok2, text2 = self.asr.listen(2.5)
                    if not ok2 or not text2:
                        continue
                    if self._looks_like_echo(text2):
                        self.log("[room] 忽略回声2: %r" % text2[:24])
                        continue
                    self.last_text = text2
                    woke2, rest2 = self.strip_wake(text2)
                    if not rest2:
                        continue
                    if self.ctrl is not None and not self._bound_room():
                        continue
                    self.log("[room] 第二段指令: %r" % rest2)
                    r2 = self.handle(rest2)
                    if r2.get("kind") == "chat" and self.ctrl:
                        try:
                            self.ctrl.voice(rest2, sink=getattr(self.audio, "room_sink", "") or None, source="room")
                        except Exception:
                            pass
                    continue
                r = self.handle(rest)
                if r.get("kind") == "chat":
                    # 只有真的在问问题才起大模型；闲聊/背景音直接忽略，
                    # 否则旁边人说话会不断触发推理，把整机拖慢。
                    # 例外：ctrl._route 能命中的（早餐/退房/wifi/停车/发票/健身房/空调/窗帘…）
                    # 也算有效——"早餐在哪"这种没有疑问词但明确是查询，不能被当闲聊丢掉。
                    _known = False
                    try:
                        _known = bool(self.ctrl and self.ctrl._route(rest)[0] != "未知")
                    except Exception:
                        _known = False
                    if self.ctrl and (self._is_question(rest) or _known):
                        try:
                            v = self.ctrl.voice(rest, sink=getattr(self.audio, "room_sink", "") or None, source="room")
                            self.last_reply = v.get("reply", "")
                            self.last_ts = time.time()
                            self.note_chat(self.last_text or rest,
                                           v.get("reply", ""),
                                           v.get("action") or "chat")
                        except Exception as e:
                            self.log("[room] 转主流程失败: %s" % e)
                    else:
                        self.log("[room] 忽略非问句: %r" % rest[:20])
            except Exception as e:
                self.log("[room] 监听异常: %s" % e)
                time.sleep(1)

    def status(self):
        return {"running": self.running, "wake_words": list(self.wake_words),
                "last_text": self.last_text, "last_reply": self.last_reply,
                "last_action": self.last_action, "last_ts": self.last_ts,
                "asr_ready": bool(self.asr and self.asr.available()[0]),
                "scene": getattr(self, "scene_name", ""),
                "scene_key": getattr(self, "scene_key", ""),
                "history": self.history[-8:]}
