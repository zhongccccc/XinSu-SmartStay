# -*- coding: utf-8 -*-
"""芯宿·智控 —— K1 边缘网关 / 自助入住一体机 后端入口。

启动： cd /opt/zhikong/app && python3 -m backend.main
"""
import json
import mimetypes
import os
import posixpath
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import ASSET_DIR, CONF, DATA_DIR, WEB_DIR, VOICE_DIR
from .core.bus import BUS, sse_format
from .core.db import DB
from .core.model import Controller
from .devices.audio import Audio
from .devices.camera import Camera
from .devices.home_board import HomeBoard
from .devices.idcard import IdCardReader
from .devices.idcard_web import IdCardWebApi
from .devices.face_local import LocalFaceVerifier
from .devices.rfid_serial import SerialRfid
from .devices.lock import build_lock
from .devices.registry import DeviceRegistry
from .devices.scanner import ScannerHub

LOG_FILE = os.path.join(os.environ.get("ZHIKONG_HOME", "/opt/zhikong"), "logs", "backend.log")


def log(msg):
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _probe_port(p, log):
    """返回 'lock' / 'home' / None"""
    import select as _sel
    import termios as _tm
    try:
        fd = os.open(p, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        a = _tm.tcgetattr(fd)
        a[0] = a[1] = 0
        a[2] = (a[2] & ~_tm.CSIZE) | _tm.CS8
        a[2] &= ~(_tm.PARENB | _tm.CSTOPB | _tm.CRTSCTS)
        a[3] = 0
        a[4] = a[5] = _tm.B115200
        a[6][_tm.VMIN] = 0
        a[6][_tm.VTIME] = 0
        _tm.tcsetattr(fd, _tm.TCSANOW, a)

        def rd(sec):
            b = b""
            end = time.time() + sec
            while time.time() < end:
                r, _, _ = _sel.select([fd], [], [], 0.1)
                if r:
                    try:
                        b += os.read(fd, 512)
                    except BlockingIOError:
                        pass
            return b

        rd(0.25)
        # 门锁板固件（rk2206-lock-v6x）没有 ping 子命令，
        # 不带参数的 `zk` 会返回 ZK|ACK|HELP|OK|型号；老固件才认 ping。
        # 注意：这块板子的控制台会丢开头几个字节，必须先发空行唤醒并重试。
        for attempt in range(3):
            os.write(fd, b"\r\n")
            time.sleep(0.15)
            rd(0.15)
            os.write(fd, b"zk\r\n")
            t = rd(1.4)
            if b"ZK|" in t:
                return "lock"
            os.write(fd, b"zk ping\r\n")
            t = rd(1.0)
            if b"ZK|" in t:
                return "lock"
        # 家居板：发 `zh`，或直接等到它的心跳 ZH|EVT / [zh] alive
        os.write(fd, b"\r\n")
        time.sleep(0.1)
        os.write(fd, b"zh\r\n")
        t = rd(1.4)
        if b"ZH|" in t or b"[zh] alive" in t:
            return "home"
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _probe_rfid(p):
    """用读卡命令识别读卡器"""
    import select as _sel
    import termios as _tm
    try:
        from .devices.rfid_serial import CMD_READ_ID, scan_frames
    except Exception:
        return False
    try:
        fd = os.open(p, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        a = _tm.tcgetattr(fd)
        a[0] = a[1] = 0
        a[2] = (a[2] & ~_tm.CSIZE) | _tm.CS8
        a[2] &= ~(_tm.PARENB | _tm.CSTOPB | _tm.CRTSCTS)
        a[3] = 0
        a[4] = a[5] = _tm.B9600
        a[6][_tm.VMIN] = 0
        a[6][_tm.VTIME] = 0
        _tm.tcsetattr(fd, _tm.TCSANOW, a)
        for _ in range(4):
            try:
                while os.read(fd, 512):
                    pass
            except BlockingIOError:
                pass
            os.write(fd, CMD_READ_ID)
            buf = b""
            end = time.time() + 0.35
            while time.time() < end:
                r, _, _ = _sel.select([fd], [], [], 0.05)
                if r:
                    try:
                        buf += os.read(fd, 256)
                    except BlockingIOError:
                        pass
            fr = scan_frames(buf) if buf else []
            if fr and any(len(f) >= 12 for f in fr):
                return True
            time.sleep(0.1)
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def discover_serial_ports(log=print):
    """开机认领设备端口，最多重试约 20 秒（等板子上电）。

    返回 {"lock": "...", "home": "...", "rfid": "..."}
    """
    import glob as _glob

    ports = sorted(_glob.glob("/dev/ttyUSB*")) + sorted(_glob.glob("/dev/ttyACM*"))
    found = {}
    for rnd in range(6):
        if "lock" in found and "home" in found:
            break
        if rnd:
            time.sleep(2.0)
        for p in ports:
            if p in (found.get("lock"), found.get("home")):
                continue
            kind = _probe_port(p, log)
            if kind and kind not in found:
                found[kind] = p
                log("[port] %s -> %s" % (p, "门锁板" if kind == "lock" else "家居板"))

    # 剩下的端口里找读卡器
    # 注意：门锁板没认出来时，绝不能让读卡器把它占掉——
    # 否则门锁端口会回退到配置默认值（往往就是家居板的口），指令全发错地方。
    if "lock" not in found:
        for p in ports:
            if p in found.values():
                continue
            for _ in range(2):
                if _probe_port(p, log) == "lock":
                    found["lock"] = p
                    log("[port] %s -> 门锁板（补认）" % p)
                    break
            if "lock" in found:
                break

    # 剩下的端口里找读卡器
    for p in ports:
        if p in found.values():
            continue
        if _probe_rfid(p):
            found["rfid"] = p
            log("[port] %s -> 读卡器" % p)
            break

    # 注意：不再用"排除法"把剩下的端口当读卡器。
    # 那个口很可能是门锁板（只是这次没探到），
    # 读卡器以 9600 波特率持续读它会把门锁控制台搞乱。

    log("[port] 认领结果: %s" % found)
    return found


class App:
    def __init__(self):
        self.db = DB()
        self.audio = Audio(log)
        self.camera = Camera(CONF["devices"].get("camera_exclude_name_re", ""), log,
                             pipeline=CONF.get("camera", {}).get("pipeline", ""),
                             cfg_path=CONF.get("camera", {}).get("config", ""),
                             rotate=CONF.get("camera", {}).get("rotate", 0))
        if CONF["devices"].get("camera_disabled"):
            log("[camera] 已按配置停用（人脸为自动放行，不需要摄像头）")
        else:
            self.camera.probe()
        _ports = discover_serial_ports(log)
        _dev = dict(CONF["devices"])
        _dev["lock"] = dict(_dev.get("lock") or {})
        _home_port = _ports.get("home") or _dev.get("home_port") or "/dev/ttyUSB2"
        _rfid_port = _ports.get("rfid")
        if _ports.get("lock"):
            _dev["lock"]["port"] = _ports["lock"]
        elif _dev["lock"].get("port") in (_home_port, _rfid_port):
            # 没认出锁板时，配置里的端口可能已经被家居板/读卡器占了，
            # 绝不能拿它当门锁端口，否则指令会发到别的板子上。
            _dev["lock"]["port"] = ""
            log("[port] 未识别到门锁板，且配置端口已被其它设备占用，门锁置为离线")
        _dev["lock"]["transport"] = "board"      # 固定端口，不再扫描
        if _rfid_port:
            CONF.setdefault("rfid", {})["port"] = _rfid_port
        # 读卡器绝不能和门锁板/家居板共用串口：
        # 它会以 9600 波特率持续读取，把门锁的应答抢走，
        # 表现就是「下发显示成功但键盘开不了门」。
        _rfid_cfg = CONF.setdefault("rfid", {})
        if not _rfid_port:
            # 没有探测到真读卡器：配置里那个口可能是门锁板，不能乱开
            if _rfid_cfg.get("port"):
                log("[port] 未探测到读卡器，停用配置的 %s（避免干扰门锁板）"
                    % _rfid_cfg.get("port"))
            _rfid_cfg["port"] = ""
            _rfid_cfg["enabled"] = False
        if _rfid_cfg.get("port") and _rfid_cfg.get("port") in (
                _dev["lock"].get("port"), _home_port):
            log("[port] 读卡器端口 %s 与门锁/家居板冲突，已停用读卡器（保证门锁通讯）"
                % _rfid_cfg.get("port"))
            _rfid_cfg["port"] = ""
            _rfid_cfg["enabled"] = False
        self.lock = build_lock(_dev, self.db, log,
                               on_event=self._on_lock_event)
        self.scanner = ScannerHub(self._on_scan,
                                  name_re=CONF["devices"].get("scanner_name_re", ""), log=log)
        self.registry = DeviceRegistry(self.camera, self.audio, self.lock, self.scanner,
                                       rfid=getattr(self, "rfid", None))
        self.ctrl = Controller(self.db, self.registry, self.audio, self.lock)
        # 待机时摄像头不取流：它常驻吃满一个 CPU 核心，会影响语音识别和大模型
        try:
            if not CONF["devices"].get("camera_disabled"):
                self.camera.pause()
        except Exception as e:
            log("[camera] 启动时暂停失败: %s" % e)
        self.home = HomeBoard(port=_home_port, log=log,
                              on_event=self._on_home_event,
                              sim=bool(CONF["devices"].get("home_sim", False)))
        self._home_alarm_at = 0.0
        self.ctrl.attach_home(self.home)
        # 客房语音助手（唤醒词"小芯"）：同一套 ASR + 家居板 + 前台工单
        try:
            from .devices.music import MusicPlayer
            self.music = MusicPlayer(log=log)
            log("[music] 曲库 %d 首" % len(self.music._tracks))
        except Exception as e:
            self.music = None
            log("[music] 初始化失败: %s" % e)
        try:
            from .devices.room_voice import RoomVoice
            self.room_voice = RoomVoice(ctrl=self.ctrl, asr=self.ctrl.asr,
                                        audio=self.audio, home=self.home,
                                        db=self.db, music=self.music, log=log)
            self.ctrl.room_voice = self.room_voice   # 入住/退房联动用
        except Exception as e:
            self.room_voice = None
            log("[room] 初始化失败: %s" % e)
        # 本机人脸比对（模型在 /opt/zhikong/face）
        self.face = LocalFaceVerifier(log=log)
        if self.face.available():
            threading.Thread(target=self.face.warmup, daemon=True, name="face-warmup").start()
            log("[face] 比对模块就绪（后台预热中）")
        else:
            log("[face] 未找到 /opt/zhikong/face，人脸核验将不可用")

        self.idcard = IdCardReader(self._on_idcard, log)
        idc = CONF.get("idcard", {})
        self.idcard_web = None
        if idc.get("mode", "auto") in ("auto", "webapi"):
            self.idcard_web = IdCardWebApi(self._on_idcard,
                                           idc.get("url", "http://127.0.0.1:7846"),
                                           idc.get("interval", 1.5),
                                           timeout=float(idc.get("timeout", 15)), log=log,
                                           on_absent=self._on_idcard_absent)
            # 2026-12-27：只在待机/刷证步骤轮询读卡（流程中卡还放着时不再空读 8s）
            self.idcard_web.active_fn = lambda: ((self.ctrl.state or {}).get("step") in ("idle", "ident")) \
                if getattr(self, "ctrl", None) is not None else True

        rfc = CONF.get("rfid", {})
        self.rfid = None
        if rfc.get("transport", "serial") == "serial" and rfc.get("enabled", True):
            self.rfid = SerialRfid(self._on_rfid, rfc.get("port", "/dev/ttyUSB0"),
                                   rfc.get("baud", 9600), log=log)
        self.registry.rfid = self.rfid

    def _on_rfid(self, uid, card_type):
        """串口 RFID 读到卡：总线广播 + 审计 + 待机时按刷房卡退房处理。"""
        step = self.ctrl.state["step"]
        data = {"code": uid, "kind": "rfid", "device": "serial-rfid",
                "card_type": card_type, "step": step}
        self.db.audit("scan", data)
        BUS.publish("scan", data)
        if step == "idle":
            # 待机时刷卡 = 刷房卡退房（入住流程已不写卡）
            self.ctrl.on_card(uid)
            lc = getattr(self.ctrl, "last_card", None)
            if lc and lc.get("mode") == "checkout" and (lc.get("uid") or "").upper() == (uid or "").upper():
                BUS.publish("card_door", self.ctrl.last_card)

    def _on_home_event(self, ev):
        """家居板事件：人体 / 燃气。"""
        try:
            t = ev.get("type")
            if t == "pir":
                BUS.publish("home_pir", {"pir": ev.get("value")})
                log("[home] 人体感应 %s" % ("有人" if ev.get("value") else "无人"))
                if ev.get("value"):
                    try:
                        self._on_pir_enter()
                    except Exception as e:
                        log("[link] 入室联动异常: %s" % e)
            elif t == "gas":
                gas = int(ev.get("value") or 0)
                BUS.publish("home_gas", {"gas": gas, "alarm": gas > 2500})
                if gas > 2500 and time.time() - self._home_alarm_at > 120:
                    self._home_alarm_at = time.time()
                    try:
                        wid = self.db.create_workorder(
                            (self.ctrl.state.get("room") or {}).get("no") or "-",
                            "燃气浓度超标（%d），请立即检查" % gas, "alarm")
                    except Exception:
                        wid = None
                    BUS.publish("home_alarm", {"gas": gas, "workorder": wid})
                    self.audio.say("警告，客房燃气浓度超标，请立即检查", sink=getattr(self.audio, "room_sink", "") or None)
        except Exception as e:
            log("[home] 事件处理异常: %s" % e)

    # ---------- 入住状态联动（基于当前在住订单） ----------
    def _first_inhouse(self):
        try:
            orders = self.db.inhouse_orders()
            return orders[0] if orders else None
        except Exception:
            return None

    def _link_note(self, text, reply, action="联动"):
        """把联动写进客房对话（+ 客房音响播报）。"""
        rv = getattr(self, "room_voice", None)
        try:
            if rv is not None:
                rv.note_chat(text, reply, action)
                rv._last_reply_ts = time.time()
            self.audio.say(reply, sink=getattr(self.audio, "room_sink", "") or None)
        except Exception:
            pass

    def _link_order(self):
        """联动用的「当前在住订单」：优先最近下发门锁的那间（_last_room），否则最新在住单。"""
        try:
            orders = self.db.inhouse_orders()
        except Exception:
            orders = []
        if not orders:
            return None
        last = getattr(self.ctrl, "_last_room", None) if self.ctrl is not None else None
        if last:
            for o in orders:
                if str(o.get("room")) == str(last):
                    return o
        return orders[0]

    def _welcome_back(self, order):
        """2026-12-27：每次「输密码」(keypad) 进门 → 客房屏对话 + 客房音响播报「欢迎回来」。"""
        msg = "欢迎回来！小芯在，有需要随时叫我。"
        try:
            rv = getattr(self, "room_voice", None)
            if rv is not None:
                try:
                    rv.note_chat("", msg, "回房欢迎")
                except Exception:
                    pass
                try:
                    rv._remember_spoken(msg)          # 别把自己的欢迎语当回声/唤醒
                except Exception:
                    pass
                try:
                    rv._last_reply_ts = time.time()   # 播报后短暂不收音
                except Exception:
                    pass
            self.audio.say(msg, sink=getattr(self.audio, "room_sink", "") or None)
            self.db.audit("welcome_back", {"order_id": order.get("id"),
                                           "room": order.get("room"), "via": "keypad"})
        except Exception as e:
            log("[link] 欢迎回来播报失败: %s" % e)

    def _on_door_open(self, method=""):
        """开门事件：
        - 每次「输密码」进门（method=keypad）→ 客房屏 + 客房音响 欢迎「欢迎回来」（每次都欢迎）；
        - 首次开门 → 光照暗就自动亮灯（每次入住一次）。
        """
        order = self._link_order()
        if not order:
            return
        oid = order.get("id")
        if str(method or "").strip().lower() == "keypad":
            self._welcome_back(order)     # 每次输密码进门都欢迎
        if getattr(self, "_door_linked_order", None) == oid:
            return                       # 本次入住已经联动过（不是首次开门）
        try:
            data = self.home.data or {}
            lux = data.get("lux")
        except Exception:
            lux = None
        if lux is None:
            # 读不到光照：不标记，下次开门再试
            self.db.audit("linkage", {"kind": "first_door_skip", "order_id": oid,
                                      "room": order.get("room"), "reason": "no-lux"})
            return
        self._door_linked_order = oid
        try:
            thr = float((CONF.get("linkage") or {}).get("lux_on_threshold", 40))
        except Exception:
            thr = 40.0
        if float(lux) < thr:              # 光照暗 → 开灯
            ok = False
            try:
                ok = bool(self.home.light(True))
            except Exception:
                ok = False
            msg = ("检测到您回房，光线较暗（%d lx），已为您开灯" % int(lux)) if ok else \
                  ("检测到您回房，光线较暗（%d lx），开灯没成功，请手动开灯或告诉我" % int(lux))
            self.db.audit("linkage", {"kind": "first_door", "order_id": oid,
                                      "room": order.get("room"), "lux": lux,
                                      "threshold": thr, "light": ok})
            self._link_note("开门联动 · 首次回房", msg, "回房联动")
        else:
            msg = "检测到您回房，光线充足（%d lx），不用开灯" % int(lux)
            self.db.audit("linkage", {"kind": "first_door", "order_id": oid,
                                      "room": order.get("room"), "lux": lux,
                                      "threshold": thr, "light": None})
            self._link_note("开门联动 · 首次回房", msg, "回房联动")

    def _on_pir_enter(self):
        """住客进入联动：2026-12-26 按要求取消（不要风扇的联动了）。

        不再自动开风扇、也不再发温度联动提示。保留方法名（调用点/测试仍会调它）。
        """
        return

    def start(self):
        self.scanner.start()
        self.idcard.start()
        if self.idcard_web:
            self.idcard_web.start()
        if self.rfid:
            self.rfid.start()
        self.home.start()
        self.audio.say("芯宿智控自助入住一体机已启动")
        log("[app] ready, camera=%s lock=%s idcard=%s rfid=%s" % (
            self.camera.node, self.lock.transport,
            "webapi" if self.idcard_web else "bridge/mock",
            "serial" if self.rfid else "hid/none"))
        # 客房助手常驻监听：开机就能喊"小芯小芯"
        try:
            if (self.room_voice is not None
                    and CONF.get("room_voice", {}).get("auto_start", True)):
                self.room_voice.start(float(CONF.get("room_voice", {}).get("seconds", 2.0)))
        except Exception as e:
            log("[room] 自动监听启动失败: %s" % e)
        threading.Thread(target=self._log_keeper, daemon=True, name="logkeeper").start()
        # 防御：上次进程如果在 SIGSTOP 大模型期间挂了，启动时把它恢复（不然小芯会一直不响应）
        try:
            _lp = self._llama_pid()
            if _lp:
                with open("/proc/%d/stat" % _lp) as _f:
                    _st = _f.read().rsplit(")", 1)[1].split()[0]
                if _st in ("T", "t"):
                    self._llama_resume(_lp)
                    log("[face] 启动时发现大模型仍被暂停 → 已 SIGCONT 恢复")
        except Exception:
            pass
        # 2026-12-27：身份证读卡器(qemu 模拟) 看门狗
        try:
            if CONF.get("idcard", {}).get("watchdog", True):
                threading.Thread(target=self._idreader_watch, daemon=True,
                                 name="idreader-watch").start()
                log("[idcard] 读卡器 CPU 看门狗已启动（>55% 连续 3 次 → 重启 idreader）")
        except Exception as e:
            log("[idcard] 读卡器看门狗启动失败: %s" % e)

    @staticmethod
    def _idreader_cpu_jiffies():
        """id_reader（qemu 跑 aarch64 厂商读卡服务）的累计 CPU 时间（jiffies）；找不到返回 None。"""
        try:
            for p in os.listdir("/proc"):
                if not p.isdigit():
                    continue
                try:
                    with open("/proc/%s/comm" % p) as f:
                        if f.read().strip() != "id_reader":
                            continue
                    with open("/proc/%s/stat" % p) as f:
                        s = f.read()
                    i = s.rfind(")")
                    fs = s[i + 2:].split()
                    return int(fs[11]) + int(fs[12])
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def _idreader_watch(self):
        """2026-12-27：读卡器常驻 100% CPU = 卡在忙等（正常 ~15%）。
        连续 3 次采样 >55% 且不在「刷证」步骤 → 重启 idreader 服务（实测能回到 ~15%）。
        平时不动它，保留「放卡即启动」；重启后冷却 70s（它启动到 7846 就绪要 20~50s）。
        """
        hot = 0
        while True:
            time.sleep(10)
            try:
                step = (self.ctrl.state or {}).get("step") if getattr(self, "ctrl", None) else ""
                w = getattr(self, "idcard_web", None)
                # 2026-12-27 修正：只在「待机、且最近 60s 没有任何读卡活动」时才判忙等。
                #   - 一次正常读卡 ~8s，期间 CPU 就是 90~110% —— 之前只跳过 ident，在 face 等步骤里
                #     连续 3 次采样到高 CPU 就把 idreader 重启了（今天 15:40/15:42/15:50/16:00 共 5 次）；
                #     重启后 7846 要 20~50s 才可用，还会打断正在进行的读卡 → 用户体感「读卡很慢」。
                #   - 流程中（ident/face/room/…）一律不重启；采样窗口里有过读卡也作废。
                if step != "idle":
                    hot = 0
                    continue
                if w is not None and (getattr(w, "_inflight", False)
                                      or time.time() - getattr(w, "last_slow_ts", 0.0) < 60):
                    hot = 0
                    continue
                a = self._idreader_cpu_jiffies()
                time.sleep(3)
                if w is not None and (getattr(w, "_inflight", False)
                                      or time.time() - getattr(w, "last_slow_ts", 0.0) < 60):
                    hot = 0
                    continue
                b = self._idreader_cpu_jiffies()
                if a is None or b is None or b < a:
                    hot = 0
                    continue
                pct = (b - a) / 100.0 / 3.0 * 100.0
                if pct > 55:
                    hot += 1
                    log("[idcard] 读卡器 CPU 偏高 %.0f%%（%d/3）" % (pct, hot))
                    if hot >= 3:
                        log("[idcard] 读卡器卡在忙等 → 重启 idreader 服务")
                        try:
                            subprocess.run(["systemctl", "restart", "idreader"], timeout=40)
                        except Exception as e:
                            log("[idcard] 重启 idreader 失败: %s" % e)
                        hot = 0
                        time.sleep(70)
                else:
                    hot = 0
            except Exception as e:
                try:
                    log("[idcard] 看门狗异常: %s" % e)
                except Exception:
                    pass

    @staticmethod
    def _log_keeper():
        """相机 SDK 会持续刷 fps 日志，定期截断防止写满磁盘。"""
        while True:
            time.sleep(300)
            try:
                if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 20 * 1024 * 1024:
                    with open(LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                        tail = f.readlines()[-2000:]
                    with open(LOG_FILE, "w", encoding="utf-8") as f:
                        f.writelines(tail)
                    log("[app] 日志已截断（保留最后 2000 行）")
            except Exception:
                pass

    # 扫码/读卡输入统一入口
    def _on_scan(self, code, kind, dev_name):
        step = self.ctrl.state["step"]
        self.db.audit("scan", {"code": code, "kind": kind, "device": dev_name, "step": step})
        BUS.publish("scan", {"code": code, "kind": kind, "device": dev_name, "step": step})
        if kind == "rfid":
            self.ctrl.on_card(code.upper())        # 读卡器/HID 房卡
        elif kind == "qr" and step == "pay":
            self.ctrl.on_paycode(code)             # 扫码枪只用于付款码

    # 门锁板上报的硬件事件（键盘 / NFC / 指纹 / 门磁 / 告警）
    def _on_lock_event(self, kind, value):
        self.db.audit("lock_event", {"type": kind, "value": value})
        BUS.publish("lock", {"type": kind, "value": value,
                             "room": (self.ctrl.state.get("room") or {}).get("no")})
        if kind == "CARDBIND":
            # 形如 "8805|0AD21E00"：客人在门锁板首刷，把卡号记到该房间订单上
            try:
                room, uid = (value or "").split("|", 1)
                room, uid = room.strip(), uid.strip().upper()
                n = 0
                for o in self.db.inhouse_orders():
                    if str(o["room"]) == room:
                        self.db.set_order_card(o["id"], uid)
                        n += 1
                        break
                log("[lock] 房卡绑定同步: 房间 %s <- 卡 %s (%d)" % (room, uid, n))
                BUS.publish("card_bound", {"room": room, "uid": uid})
            except Exception as e:
                log("[lock] CARDBIND 处理失败: %s (value=%r)" % (e, value))
        elif kind == "DOOR":
            log("[lock] 门磁：%s" % value)
            if str(value).startswith("open"):
                # value 形如 "open|keypad" / "open|card" / "open|fingerprint" / "open|remote"
                _v = str(value or "")
                _how = _v.split("|", 1)[1].strip() if "|" in _v else ""
                try:
                    self._on_door_open(_how)
                except Exception as e:
                    log("[link] 开门联动异常: %s" % e)
        elif kind == "ALARM":
            log("[lock] 告警：%s" % value)
    def _ignore_pending_idcard(self):
        """返回/重新开始时作废在路上的读卡请求（避免上一张卡的名字串到下一张）。"""
        w = getattr(self, "idcard_web", None)
        if w is not None and hasattr(w, "ignore_pending"):
            try:
                w.ignore_pending()
            except Exception:
                pass

    def _on_idcard_absent(self):
        """读卡器这一轮没读到卡 → 记一笔，用来识别“卡刚放上来”（无卡→有卡）。"""
        self._card_absent = True

    def _skip_step(self):
        """内部测试：三击「立即识别」（人脸页）→ 跳过人脸识别，直接进入选房。

        等同之前的「模拟验证」：人脸直接判通过（decision=skip）。
        """
        step = (self.ctrl.state or {}).get("step")
        if step == "face":
            log("[skip] 三击「立即识别」→ 跳过人脸识别（→ 选房）")
            self.ctrl.on_face(None, 0.99, passed=True,
                              reason="测试模式：已跳过人脸比对", decision="skip")
            snap = self.ctrl.snapshot()
            snap["face"] = {"decision": "skip", "score": 0.99,
                            "reason": "测试模式：已跳过人脸比对", "ms": 0}
            return snap
        return self.ctrl.snapshot()

    def _on_idcard(self, name, idno, extra=None):
        """读卡器回调：先记住证件照路径，再交给状态机。"""
        step = (self.ctrl.state or {}).get("step")
        if step != "ident":
            was_absent = bool(getattr(self, "_card_absent", False))
            self._card_absent = False
            if was_absent and step in ("idle", "done"):
                # “提前启动”：待机时上一轮是「无卡」、这一轮读到卡 → 卡是刚放上来的。
                # 直接自动开始入住并接受这张卡（不用先点开始入住、也不用等下一轮读卡）。
                # 一直放在读卡器上的旧卡不会触发（必须 无卡→有卡 的边沿）。
                log("[idcard] 检测到刚放入身份证 → 自动开始入住（放卡即启动）")
                try:
                    self.ctrl.start()
                except Exception as e:
                    log("[idcard] 自动开始入住失败: %s" % e)
            else:
                # 不在「刷证」步骤（待机/人脸/完成页…）且不是刚放卡：不接管，不留下证件照
                if extra and extra.get("photo_path"):
                    try:
                        os.remove(extra["photo_path"])
                    except Exception:
                        pass
                log("[idcard] 当前非刷证步骤，忽略并已丢弃证件照")
                return self.ctrl.snapshot()
        if (self.ctrl.state or {}).get("step") != "ident":
            return self.ctrl.snapshot()      # 自动开始没成功（例如正在别的步骤）
        self._card_absent = False
        if extra and extra.get("photo_path"):
            old = getattr(self.ctrl, "id_photo_path", None)
            if old and old != extra["photo_path"]:
                try:
                    os.remove(old)          # 上一张证件照用完即删
                except Exception:
                    pass
            self.ctrl.id_photo_path = extra["photo_path"]
            log("[idcard] 证件照仅用于本次核验（用后即删）")
            self.face.precompute_id(extra["photo_path"], key=idno)   # 后台先算特征
        return self.ctrl.on_idcard(name, idno, extra)

    @staticmethod
    def _llama_pid():
        """本地大模型 llama-server 的 pid；找不到返回 None。"""
        try:
            for p in os.listdir("/proc"):
                if not p.isdigit():
                    continue
                try:
                    with open("/proc/%s/comm" % p) as f:
                        if f.read().strip() != "llama-server":
                            continue
                    return int(p)
                except Exception:
                    continue
        except Exception:
            pass
        return None

    @classmethod
    def _llama_pause(cls):
        """人脸核验期间把本地大模型暂停（SIGSTOP）。成功返回 pid，否则 None。"""
        pid = cls._llama_pid()
        if not pid:
            return None
        try:
            os.kill(pid, signal.SIGSTOP)
            return pid
        except Exception:
            return None

    @staticmethod
    def _llama_resume(pid):
        if not pid:
            return
        try:
            os.kill(pid, signal.SIGCONT)
        except Exception:
            pass

    def verify_face(self, d=None):
        """证件照 vs 摄像头连拍 → 本地模型判定。

        返回 {ok, decision, score, reason, ms, frames, photo_path}
        d 里可选：idphoto（证件照路径）、livefiles（现场照路径列表），仅调试用。
        """
        import numpy as _np

        d = d or {}
        _debug = bool(CONF.get("kiosk", {}).get("face_debug", False))
        id_path = (d.get("idphoto") if _debug else None) or getattr(self.ctrl, "id_photo_path", None)
        if not id_path or not os.path.exists(id_path):
            return {"ok": False, "decision": "retry", "score": 0.0,
                    "reason": "没有读到证件照片，请把身份证重新放到读卡区", "ms": 0}

        try:
            import cv2 as _cv
        except Exception as e:
            return {"ok": False, "decision": "error", "score": 0.0,
                    "reason": "本机缺少 opencv：%s" % e, "ms": 0}

        id_bgr = _cv.imread(id_path)
        if id_bgr is None:
            return {"ok": False, "decision": "retry", "score": 0.0,
                    "reason": "证件照片读取失败，请重新刷卡", "ms": 0}
        # 读卡器给的是缩略图（常见 102x126），人脸只有 50px 上下；
        # 放大到 400px 量级再做对齐，特征会稳一些。
        ih, iw = id_bgr.shape[:2]
        if min(ih, iw) < 240:
            f = 400.0 / min(ih, iw)
            id_bgr = _cv.resize(id_bgr, (int(iw * f), int(ih * f)),
                                interpolation=_cv.INTER_CUBIC)
            log("[face] 证件照 %dx%d 已放大到 %dx%d" % (iw, ih, id_bgr.shape[1], id_bgr.shape[0]))

        # 2026-12-27：大模型（llama-server，6 线程 Nice=-5）一推理，人脸 EP 特征会从 ~80ms
        # 拖到 500~1200ms（整次核验 4~6s）。核验这 ~1 秒先把大模型 SIGSTOP、结束立刻 SIGCONT
        # （实测：LLM 生成中 4.2~4.8s → 0.6~0.7s；对正在等回复的「小芯」问答只延迟 ~1s）。
        _llm_pid = self._llama_pause()
        try:
            # 连拍：直接取摄像头已解码的 numpy 帧（不再 JPEG 编码→解码往返），
            # 取到 n 帧不同的帧就开始算；最后一帧后不再等 0.18s（省 ~0.5s）
            frames = []
            live_files = d.get("livefiles") if _debug else None
            if live_files:
                for p in (live_files if isinstance(live_files, list) else [live_files]):
                    img = _cv.imread(p)
                    if img is not None:
                        frames.append(img)
            else:
                n = max(1, min(int(d.get("frames") or 3), 5))
                deadline = time.time() + 1.5
                last_ts = None
                while len(frames) < n and time.time() < deadline:
                    img = self.camera.read()
                    ts = getattr(self.camera, "last_ts", 0)
                    if img is not None and ts != last_ts:
                        frames.append(img)
                        last_ts = ts
                    else:
                        time.sleep(0.02)

            if not frames:
                return {"ok": False, "decision": "retry", "score": 0.0,
                        "reason": "摄像头没有画面，请检查摄像头连接", "ms": 0}

            # 现场照：默认**不落盘**（隐私）；只有 face_debug 调试模式才留一帧
            shot = None
            if _debug:
                try:
                    ts = time.strftime("%Y%m%d_%H%M%S")
                    shot = os.path.join(os.environ.get("ZHIKONG_HOME", "/opt/zhikong"),
                                        "data", "photos", "face_%s.jpg" % ts)
                    os.makedirs(os.path.dirname(shot), exist_ok=True)
                    _cv.imwrite(shot, frames[-1])
                except Exception:
                    shot = None

            # 2026-12-27：核验这 ~0.6s 先把摄像头停掉 —— face 步骤开着摄像头时 CPU 只剩 10~16% idle
            # （1080p 管线 ~1.5 核 + 预览 MJPEG + kiosk Chrome 重绘 ~1.3 核），verify 从 0.6s 被拖到 2~3s。
            # 帧已抓完 → pause（释放管线）；没通过仍停在 face → 后台线程 resume；通过 → 进 room，_camera_mode 会保持暂停。
            _cam_paused = False
            try:
                self.camera.pause()
                _cam_paused = True
            except Exception:
                _cam_paused = False
            try:
                r = self.face.verify(id_bgr, frames, id_path=id_path,
                                     id_key=((self.ctrl.state or {}).get("idno")))
            except Exception:
                if _cam_paused:
                    try:
                        threading.Thread(target=self.camera.resume, daemon=True,
                                         name="cam-resume").start()
                    except Exception:
                        pass
                raise
            r["photo_path"] = shot
            r["frames"] = len(frames)
            log("[face] 结论=%s 分数=%.3f 有效帧=%s/%d 耗时=%dms %s 明细=%s" % (
                r.get("decision"), r.get("score", 0), r.get("valid", "-"), len(frames),
                r.get("ms", 0), r.get("reason", ""), r.get("latency")))
            if _cam_paused and not r.get("ok"):
                # 没通过（retry / review）：on_face 不走 _goto → 不会触发 _camera_mode，
                # 自己起线程把摄像头恢复（~1s），界面不卡死。
                try:
                    threading.Thread(target=self.camera.resume, daemon=True,
                                     name="cam-resume").start()
                except Exception:
                    pass
            return r
        finally:
            self._llama_resume(_llm_pid)


APP = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "zhikong-k1/1.0"

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器/轮询把连接断了，正常现象

    def _json(self, obj, code=200):
        self._send(code, obj)

    def _body(self):
        # 缓存：do_POST 一进来会先调一次把 body 读干净，
        # 避免 handler 不读 body 时 keep-alive 连接错位（下一个请求会变成 "{}GET ..." → 501）
        if getattr(self, "_body_cache", None) is not None:
            return self._body_cache
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            self._body_cache = {}
            return self._body_cache
        raw = self.rfile.read(n)
        try:
            d = json.loads(raw.decode("utf-8"))
        except Exception:
            d = {}
        self._body_cache = d if isinstance(d, dict) else {}
        return self._body_cache

    def _static(self, rel, base):
        rel = urllib.parse.unquote(rel).lstrip("/")
        path = os.path.normpath(os.path.join(base, rel))
        if not path.startswith(os.path.normpath(base)) or not os.path.isfile(path):
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            data = f.read()
        self._send(200, data, ctype)

    # ---------- GET ----------
    def _pause_room_voice(self):
        """共享麦克风：让客房常驻唤醒监听先让出麦克风再监听。
        返回 rv 表示稍后要恢复；None 表示本来没在跑（或未启用）。"""
        rv = getattr(APP, "room_voice", None)
        if rv is None or not bool(getattr(rv, "running", False)):
            return None
        try:
            rv.stop()
            return rv
        except Exception:
            return None

    def _resume_room_voice(self, rv):
        if rv is not None:
            try:
                rv.start()
            except Exception:
                pass

    def do_GET(self):
        self._body_cache = None
        u = urllib.parse.urlparse(self.path)
        p = u.path
        try:
            if p in ("/", "/index.html"):
                return self._static("index.html", WEB_DIR)
            if p in ("/room", "/room.html"):
                return self._static("room.html", WEB_DIR)
            if p.startswith("/static/"):
                return self._static(p[len("/static/"):], WEB_DIR)
            if p.startswith("/voice/"):
                return self._static(p[len("/voice/"):], VOICE_DIR)
            if p == "/api/net":
                ip, ssid = "", ""
                try:
                    out = subprocess.run(["hostname", "-I"], capture_output=True,
                                         text=True, timeout=2).stdout.split()
                    for x in out:
                        if ":" not in x and not x.startswith("127."):
                            ip = x
                            break
                except Exception:
                    pass
                try:
                    r = subprocess.run(["nmcli", "-t", "-f", "GENERAL.CONNECTION",
                                        "device", "show", "wlan0"],
                                       capture_output=True, text=True, timeout=2).stdout
                    if ":" in r:
                        ssid = r.strip().split(":", 1)[1]
                except Exception:
                    pass
                return self._json({"ip": ip, "ssid": ssid, "host": "shiqi.local"})
            if p == "/api/volume":
                try:
                    return self._json(APP.audio.room_volume())
                except Exception as e:
                    return self._json({"ok": False, "volume": 0, "error": str(e)})
            if p == "/api/home":
                st = APP.home.status()
                g = (st.get("data") or {}).get("gas") or 0
                st["alarm"] = bool(g > 2500)
                return self._json(st)
            if p.startswith("/photos/"):
                return self._static(p[len("/photos/"):],
                                    os.path.join(os.environ.get("ZHIKONG_HOME", "/opt/zhikong"), "data", "photos"))
            if p == "/api/state":
                return self._json(APP.ctrl.snapshot())
            if p == "/api/devices":
                return self._json(APP.registry.snapshot(force=True))
            if p == "/api/health":
                return self._json({"ok": True, "ts": time.time(), "hotel": CONF["hotel"],
                                   "camera": APP.camera.info(), "lock": APP.lock.status(),
                 "home": APP.home.status(),
                                   "audio": APP.audio.info(),
                                   "idcard": (APP.idcard_web.info() if APP.idcard_web
                                              else {"mode": "bridge"}),
                                   "rfid": (APP.rfid.status() if APP.rfid
                                            else {"transport": "none"}),
                                   "lock_driver": APP.lock.transport,
                                   "asr": (APP.ctrl.asr.status() if getattr(APP.ctrl, "asr", None)
                                           else {"engine": "none"}),
                                   "llm": ({"ready": bool(APP.ctrl.llm._healthy())}
                                           if getattr(APP.ctrl, "llm", None) else {"ready": False}),
                                   "net": (APP.audio.net_status()
                                           if hasattr(APP.audio, "net_status") else {"online": None})})
            if p == "/api/workorders":
                return self._json({"items": APP.db.workorders(20)})
            if p == "/api/audit":
                return self._json({"items": APP.db.recent_audit(40)})
            if p == "/api/camera/snapshot.jpg":
                data = APP.camera.jpeg(720, 85)
                if not data:
                    return self._send(503, b"camera unavailable", "text/plain")
                return self._send(200, data, "image/jpeg")
            if p == "/api/camera/stream":
                return self._stream_mjpeg()
            if p == "/api/events":
                return self._stream_sse()
        except BrokenPipeError:
            return
        except Exception:
            log("GET %s failed: %s" % (p, traceback.format_exc()))
            return self._json({"ok": False, "error": "server error"}, 500)
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_HEAD(self):
        self.do_GET()

    def _stream_mjpeg(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            for chunk in APP.camera.mjpeg(10):
                self.wfile.write(chunk)
        except Exception:
            pass
        self.close_connection = True

    def _stream_sse(self):
        q = BUS.subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(("event: hello\ndata: %s\n\n" % json.dumps({"ok": True})).encode())
            self.wfile.flush()
            last = time.time()
            while True:
                try:
                    evt = q.get(timeout=1.0)
                    self.wfile.write(sse_format(evt).encode())
                except Exception:
                    if time.time() - last > 15:
                        self.wfile.write(b": ping\n\n")
                        last = time.time()
                        continue
                self.wfile.flush()
                last = time.time()
        except Exception:
            pass
        finally:
            BUS.unsubscribe(q)
            self.close_connection = True

    # ---------- POST ----------
    @staticmethod
    def _room_device_allowed():
        """房间设备控制权限 = 存在在住订单（退房成功后立即失效）。"""
        try:
            return bool(APP.ctrl.db.inhouse_orders())
        except Exception:
            return True

    def do_POST(self):
        self._body_cache = None   # 每个请求重置：Handler 实例会在 keep-alive 上复用
        u = urllib.parse.urlparse(self.path)
        p = u.path
        try:
            self._body()          # 先读干净请求体，防止 keep-alive 连接错位
        except Exception:
            pass
        try:
            if p == "/api/session/start":
                APP.audio.flush()
                try:
                    APP._ignore_pending_idcard()
                except Exception:
                    pass
                return self._json(APP.ctrl.start())
            if p == "/api/idcard/mock":
                # 当前版本：关闭模拟刷卡（与 face 的模拟/跳过入口一起关闭）
                if not bool(CONF.get("kiosk", {}).get("face_allow_bypass", False)):
                    return self._json({"ok": False, "msg": "当前版本已关闭模拟刷卡，请刷真实身份证"})
                APP.ctrl.mock_idcard()
                return self._json(APP.ctrl.snapshot())
            if p == "/api/idcard/inject":
                ok = APP.idcard.inject(self._body())
                return self._json({"ok": ok})
            if p == "/api/skip":
                return self._json(APP._skip_step())
            if p == "/api/face":
                return self._json(self._face())
            if p == "/api/face/review":
                return self._json(self._face_review())
            if p == "/api/face/bench":
                # 调试/压测：用固定图片跑 N 次完整 verify（走真实 worker 路径），返回逐次耗时。
                # 用法: POST {"n":5,"idphoto":"...","livefiles":["a.jpg",...],"key":"bench"}
                d = self._body()
                try:
                    import cv2 as _cv
                    import time as _t
                    idp = d.get("idphoto") or "/opt/zhikong/face/samples/id_photo_sample.png"
                    fps = d.get("livefiles") or (["/tmp/face_val/live_sim.jpg"] * 3)
                    frames = [_cv.imread(x) for x in fps]
                    frames = [f for f in frames if f is not None][:5]
                    idb = _cv.imread(idp)
                    n = max(1, min(int(d.get("n") or 5), 20))
                    key = d.get("key") or "bench"
                    # 不计时的预热：相当于「刷卡后预计算证件照特征 + 首次 worker 调用」
                    try:
                        APP.face.precompute_id(idp, key=key)
                        _t.sleep(1.5)
                        APP.face.verify(idb, frames, id_path=idp, id_key=key)
                    except Exception:
                        pass
                    res = []
                    for _i in range(n):
                        t0 = _t.time()
                        r = APP.face.verify(idb, frames, id_path=idp, id_key=key)
                        res.append({"wall_ms": round((_t.time() - t0) * 1000),
                                    "ms": r.get("ms"), "decision": r.get("decision"),
                                    "score": r.get("score"), "valid": r.get("valid"),
                                    "frames": r.get("frames"), "latency": r.get("latency"),
                                    "id_cached": r.get("id_cached"), "ep": r.get("ep")})
                    return self._json({"ok": True, "n": n, "runs": res})
                except Exception as e:
                    return self._json({"ok": False, "err": "%s: %s" % (type(e).__name__, e)})
            if p.startswith("/api/room/"):
                no = p.rsplit("/", 1)[-1]
                return self._json(APP.ctrl.choose_room(no))
            if p == "/api/stay":
                d = self._body()
                return self._json(APP.ctrl.set_stay(
                    d.get("offset", 0), d.get("nights", 1),
                    d.get("time", "")))
            if p == "/api/phone":
                return self._json(APP.ctrl.set_phone(self._body().get("phone", "")))
            if p == "/api/pay":
                return self._json(APP.ctrl.on_paycode(self._body().get("code", "MOCKPAY")))
            if p == "/api/card":
                _uid = self._body().get("uid", "MOCKCARD")
                snap = APP.ctrl.on_card(_uid)
                _lc = getattr(APP.ctrl, "last_card", None)
                if _lc and _lc.get("mode") == "checkout" and (_lc.get("uid") or "").upper() == (_uid or "").upper():
                    BUS.publish("card_door", APP.ctrl.last_card)
                return self._json(snap)
            if p == "/api/lock/resync":
                # 把当前在住订单的凭证重新下发到门锁板
                items = APP.db.inhouse_orders()
                okn = 0
                fails = []
                for o in items:
                    try:
                        ok, detail = APP.lock.issue(
                            str(o["room"]), o["guest"] or "客人",
                            o["lock_code"], o["card_uid"] or "-", 24 * 60)
                    except Exception as e:
                        ok, detail = False, str(e)
                    if ok:
                        okn += 1
                    else:
                        fails.append({"room": o["room"], "detail": str(detail)[:60]})
                try:
                    _cok, _cdetail = APP.lock.creds()
                except Exception as e:
                    _cok, _cdetail = False, str(e)
                return self._json({"ok": True, "total": len(items),
                                   "issued": okn, "failed": fails,
                                   "slots": _cdetail if _cok else "",
                                   "slots_ok": bool(_cok)})
            if p == "/api/checkout/guide":
                return self._json(APP.ctrl.checkout_guide())

            if p == "/api/lock/creds":
                # 查门锁板凭证槽用量：固件 v62+ 回 ZK|ACK|CREDS|OK|used=N|max=32
                fn = getattr(APP.lock, "creds", None)
                try:
                    ok, detail = fn() if fn else (False, "unsupported")
                except Exception as e:
                    ok, detail = False, str(e)
                return self._json({"ok": bool(ok), "detail": detail})
            if p == "/api/lock/code":
                # 门锁板本地校验开门码（模拟门锁键盘输入）
                pin = str(self._body().get("pin", "")).strip()
                ok, detail = APP.lock.validate_code(pin)
                if ok:
                    APP.lock.open_door((APP.ctrl.state.get("room") or {}).get("no") or "-", "pin")
                BUS.publish("lock_verify", {"ok": ok, "detail": str(detail)[:40]})
                return self._json({"ok": ok, "detail": detail})
            if p == "/api/issue":
                return self._json(APP.ctrl.issue())
            if p == "/api/cancel":
                APP.audio.flush()
                try:
                    APP._ignore_pending_idcard()
                except Exception:
                    pass
                return self._json(APP.ctrl.cancel())
            if p == "/api/go-home":
                # 一键返回首页（任何环节）→ 待机
                APP.audio.flush()
                try:
                    APP._ignore_pending_idcard()
                except Exception:
                    pass
                return self._json(APP.ctrl.go_home())
            if p == "/api/reset":
                # 完成并返回：只回待机，保留门锁凭证
                APP.audio.flush()
                try:
                    APP._ignore_pending_idcard()
                except Exception:
                    pass
                return self._json(APP.ctrl.reset())
            if p == "/api/home":
                st = APP.home.status()
                g = st.get("data", {}).get("gas") or 0
                st["alarm"] = bool(g > 2500)
                return self._json(st)
            if p == "/api/volume":
                d = self._body()
                try:
                    if "volume" in d:
                        r = APP.audio.set_room_volume(int(d.get("volume")))
                    else:
                        cur = APP.audio.room_volume()
                        r = APP.audio.set_room_volume(int(cur.get("volume") or 0) + int(d.get("delta") or 0))
                except Exception as e:
                    r = {"ok": False, "volume": 0, "error": str(e)}
                return self._json(r)
            if p == "/api/home/light":
                d = self._body()
                if not self._room_device_allowed():
                    return self._json({"ok": False, "on": False,
                                       "msg": "已退房／未入住：房间设备已停用，请先办理入住"})
                on = bool(d.get("on", True))
                ok = APP.home.light(on)
                return self._json({"ok": ok, "on": on})
            if p == "/api/home/fan":
                d = self._body()
                if not self._room_device_allowed():
                    return self._json({"ok": False, "duty": 0,
                                       "msg": "已退房／未入住：房间设备已停用，请先办理入住"})
                duty = int(d.get("duty", 60) or 0)
                ok = APP.home.fan(duty)
                return self._json({"ok": ok, "duty": duty})
            if p == "/api/home/beep":
                ok = APP.home.beep(int(self._body().get("ms", 150) or 150))
                return self._json({"ok": ok})
            if p == "/api/checkout":
                # 退房：phone=客人手机号（自助）；pin=开门码（备用）；room=房间（前台）
                APP.audio.flush()
                body = self._body()
                phone = str(body.get("phone", "") or "").strip()
                if phone:
                    return self._json(APP.ctrl.checkout_by_phone(phone))
                pin = str(body.get("pin", "") or "").strip()
                if pin:
                    return self._json(APP.ctrl.checkout_by_code(pin))
                room = str(body.get("room", "") or "").strip() or None
                snap = APP.ctrl.checkout(room)
                # 撤销失败 → 进入 pending（待处理）；给前台界面明确的 ok:false
                if isinstance(snap, dict) and snap.get("step") == "pending":
                    return self._json(dict(snap, ok=False,
                                           msg="门锁凭证撤销失败，已转前台处理"))
                return self._json(dict(snap or {}, ok=True))
            if p == "/api/admin/clear-rooms":
                # 管理员：一键清空所有房间（全部退房 + 门锁凭证作废）
                try:
                    return self._json(APP.ctrl.clear_all_rooms())
                except Exception as e:
                    return self._json({"ok": False, "msg": str(e)[:120]})
            if p == "/api/back":
                APP.audio.flush()
                try:
                    APP._ignore_pending_idcard()
                except Exception:
                    pass
                return self._json(APP.ctrl.back())
            # ---------- 客房语音助手（唤醒词 小芯） ----------
            if p == "/api/assistant/voice":
                d = self._body()
                rv = getattr(APP, "room_voice", None)
                if not rv:
                    return self._json({"ok": False, "reply": "客房语音助手未启用"})
                text = (d.get("text") or "").strip()
                woke, rest = rv.strip_wake(text)
                rv.last_text = text
                if not woke:
                    return self._json({"ok": False, "woke": False,
                                       "reply": "没有听到唤醒词"})
                if not rest:
                    r = rv._ret("我在，您请说", "唤醒", "唤醒")
                    return self._json(dict(r, ok=True, woke=True))
                r = rv.handle(rest, d.get("room"))
                if r.get("kind") == "chat":
                    v = APP.ctrl.voice(rest, sink=getattr(APP.audio, "room_sink", "") or None, source="room")
                    r = {"reply": v.get("reply", ""), "action": v.get("action"),
                         "kind": "chat", "ok": True}
                    try:
                        rv.note_chat(text, r["reply"], r["action"])
                    except Exception:
                        pass
                return self._json(dict(r, ok=True, woke=True, text=text))
            if p == "/api/assistant/listen":
                d = self._body()
                rv = getattr(APP, "room_voice", None)
                if not rv or not rv.asr:
                    return self._json({"ok": False, "reply": "语音识别未就绪"})
                _secs = float(d.get("seconds") or 2.0)
                _src = str(d.get("source") or "room").strip() or "room"
                _h_before = len(rv.history)
                _rv = self._pause_room_voice()      # 共享麦克风：先让常驻监听让出
                if _src == "kiosk":
                    try:
                        rv._sink_override = ""      # 一体机自己的对话 → 一体机音响
                    except Exception:
                        pass
                try:
                    ok, text = rv.asr.listen(_secs)
                    if not ok:
                        return self._json({"ok": False, "reply": text, "text": ""})
                    rv.last_text = text
                    woke, rest = rv.strip_wake(text)
                    # 按键触发时唤醒词可以不喊（本来就是你主动按的），
                    # 但说了"小芯小芯，开灯"也要能正确剥离
                    cmd = rest if woke else text
                    r = rv.handle(cmd) if cmd else rv._ret("我在，您请说", "唤醒", "唤醒")
                    if r.get("kind") == "chat" and APP.ctrl:
                        _sink = None if _src == "kiosk" else (getattr(APP.audio, "room_sink", "") or None)
                        v = APP.ctrl.voice(cmd, sink=_sink, source=_src)
                        r = {"reply": v.get("reply", ""), "action": v.get("action"),
                             "kind": "chat"}
                        try:
                            rv.note_chat(text, r["reply"], r["action"])
                        except Exception:
                            pass
                    return self._json(dict(r, ok=True, woke=True, text=text))
                finally:
                    if _src == "kiosk":
                        try:
                            del rv._sink_override
                        except Exception:
                            pass
                        # 一体机自己的对话不进客房屏的 history
                        try:
                            with rv._lk:
                                del rv.history[_h_before:]
                        except Exception:
                            pass
                    self._resume_room_voice(_rv)
            if p == "/api/assistant/start":
                rv = getattr(APP, "room_voice", None)
                if not rv:
                    return self._json({"ok": False, "msg": "未启用"})
                return self._json({"ok": rv.start()})
            if p == "/api/assistant/stop":
                rv = getattr(APP, "room_voice", None)
                if rv:
                    rv.stop()
                return self._json({"ok": True})
            if p == "/api/assistant/status":
                rv = getattr(APP, "room_voice", None)
                return self._json(rv.status() if rv else {"running": False})
            if p == "/api/asr/file":
                # 调试用：直接喂一段 wav，验证识别链路（不经过麦克风）
                d = self._body()
                path = d.get("path") or ""
                asr = getattr(APP.ctrl, "asr", None)
                if not asr:
                    return self._json({"ok": False, "text": "", "msg": "ASR 未初始化"})
                if not path or not os.path.exists(path):
                    return self._json({"ok": False, "text": "", "msg": "文件不存在: %s" % path})
                t0 = time.time()
                text = asr.transcribe(path)
                dt = time.time() - t0
                return self._json({"ok": bool(text), "text": text,
                                   "seconds": round(dt, 2), "file": path})
            if p == "/api/lock/open":
                d = self._body()
                ok, msg = APP.lock.open_door(d.get("room"), d.get("method", "kiosk"))
                return self._json({"ok": ok, "msg": msg})
            if p == "/api/kiosk/exit":
                # 长按 logo 退出：关掉浏览器窗口，回到桌面（后端继续跑）
                log("[app] kiosk exit requested")
                subprocess.Popen(["pkill", "-f", "chromium.*chromium-kiosk"])
                return self._json({"ok": True, "msg": "已退出到桌面"})
            if p == "/api/workorders/next":
                w = APP.db.next_workorder()
                if w:
                    APP.db.set_workorder_status(w["id"], "accepted")
                return self._json({"item": w})
            if p == "/api/sim/scan":
                d = self._body()
                APP._on_scan(d.get("code", "SIM123456"), d.get("kind", "qr"), "simulator")
                return self._json(APP.ctrl.snapshot())
            if p == "/api/debug/click":
                d = self._body()
                log("[ui] %s %s,%s type=%s target=%s" % (d.get("ev"), d.get("x"), d.get("y"),
                                                         d.get("type"), d.get("target")))
                return self._json({"ok": True})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            log("POST %s failed: %s" % (p, traceback.format_exc()))
            return self._json({"ok": False, "error": "server error"}, 500)
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def _face(self):
        d = self._body()
        if APP.ctrl.state["step"] != "face":
            return APP.ctrl.snapshot()
        # 当前版本：**关闭「模拟核验 / 跳过人脸」入口**。
        # 仅当配置显式 kiosk.face_allow_bypass=true（默认 false，config 里也不开）才保留演示入口。
        allow_bypass = bool(CONF.get("kiosk", {}).get("face_allow_bypass", False))
        if allow_bypass and not d.get("real"):
            if CONF.get("kiosk", {}).get("face_sim", False):
                log("[face] face_allow_bypass 模拟通过")
                APP.ctrl.on_face(None, 0.96, decision="sim")
                return APP.ctrl.snapshot()
            if d.get("skip"):
                log("[face] face_allow_bypass 跳过（未做人脸比对）")
                APP.ctrl.on_face(None, 0.99, reason="测试模式：已跳过人脸比对",
                                 decision="skip")
                snap = APP.ctrl.snapshot()
                snap["face"] = {"ok": True, "decision": "skip", "score": 0.99,
                                "reason": "测试模式：已跳过人脸比对", "ms": 0}
                return snap

        res = APP.verify_face(d)
        path = res.get("photo_path")
        APP.ctrl.on_face(
            ("/photos/" + os.path.basename(path)) if path else None,
            res.get("score", 0.0),
            passed=bool(res.get("ok")),
            reason=res.get("reason", ""),
            decision=res.get("decision", ""),
            ms=res.get("ms", 0), frames=res.get("frames", 0),
            valid=res.get("valid", 0),
        )
        snap = APP.ctrl.snapshot()
        snap["face"] = {k: v for k, v in res.items() if k != "photo_path"}
        return snap

    def _face_review(self):
        """人工复核（工作人员在 staff 模式下操作）：
        approve=true → 复核通过（此刻才允许进入下一步/产生门锁授权）；
        approve=false → 复核不通过，回到重试。
        """
        d = self._body()
        st = APP.ctrl.state
        if st.get("step") != "face" or not st.get("face_review"):
            return APP.ctrl.snapshot()
        if d.get("approve"):
            APP.db.audit("face_review_approved",
                         {"score": st.get("face_score"),
                          "by": str(d.get("by") or "staff")[:20]})
            APP.ctrl.on_face(None, float(st.get("face_score") or 0.0), passed=True,
                             reason="人工复核通过", decision="manual")
        else:
            APP.db.audit("face_review_rejected", {"score": st.get("face_score")})
            APP.ctrl.face_review_reset()
        return APP.ctrl.snapshot()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()



def _cleanup_stale_photos():
    """启动时清残留：上次流程遗留的证件照 / 现场照（2026-12-27）。

    正常流程里证件照用完即删（on_face 通过 / cancel / go_home / reset / back 回 ident|idle）。
    但若后端在流程中途重启（部署 / 调试 / 异常退出），内存里的 id_photo_path 丢失，
    文件就永远留在 data/idphotos —— 启动时统一清掉。
    """
    import glob as _glob
    n = 0
    for pat in ("idphotos/id_*.jpg", "idphotos/id_*.png",
                "photos/face_*.jpg", "photos/face_*.png"):
        for p in _glob.glob(os.path.join(DATA_DIR, pat)):
            try:
                os.remove(p)
                n += 1
            except Exception as e:
                log("[privacy] 启动清理失败 %s: %s" % (p, e))
    if n:
        log("[privacy] 启动清理残留照片 %d 张（证件照 / 现场照，上次流程遗留）" % n)
        try:
            if APP is not None and getattr(APP, "db", None) is not None:
                APP.db.audit("privacy", {"action": "startup_cleanup", "n": n})
        except Exception:
            pass
    return n


def main():
    global APP
    port = int(os.environ.get("ZHIKONG_PORT", CONF["kiosk"].get("port", 8080)))
    APP = App()
    try:
        _cleanup_stale_photos()
    except Exception as e:
        log("[privacy] 启动清理异常: %s" % e)
    APP.start()
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    log("[app] listening on 0.0.0.0:%d" % port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
