# -*- coding: utf-8 -*-
"""智能门锁板（通晓 RK2206 / OpenHarmony 轻量系统）串口驱动。

板子在日志串口上跑着 OHOS shell，我们的应用把协议注册成了 **shell 子命令**：

    K1 发送（以 \\r 结束）：  zk ping
                             zk issue <room> <code> <card|-> <ttl_min>
                             zk open <room>
                             zk revoke <room>

    板子回打印（行首 ZK|）：  ZK|ACK|ISSUE|OK|room=8801
                             ZK|EVT|DOOR|open   等

这样做的好处：不需要和 shell 抢同一个 UART 的输入，字节不会被吞；
控制台的提示符/回显一律被忽略，只认行内出现的 `ZK|` 片段。
"""
import os
import select
import termios
import threading
import time

SPEEDS = {9600: termios.B9600, 19200: termios.B19200, 38400: termios.B38400,
          57600: termios.B57600, 115200: termios.B115200}
MARK = "ZK|"


class BoardLock:
    transport = "board"

    def __init__(self, port="/dev/ttyUSB1", baud=115200, on_event=None, log=print):
        self.port = port
        self.baud = baud
        self.on_event = on_event
        self.log = log
        self.online = False
        self.firmware = None
        self._fd = None
        self._buf = b""
        self._lock = threading.Lock()
        self._ack = {}
        self._evt = threading.Event()
        self._stop = False
        self._reader = None
        self.last_event = None

    # ---------- 串口 ----------
    def open(self):
        try:
            fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            self.log("[lock] 打开 %s 失败: %s" % (self.port, e))
            return False
        a = termios.tcgetattr(fd)
        a[0] = a[1] = 0
        a[2] = (a[2] & ~termios.CSIZE) | termios.CS8
        a[2] &= ~(termios.PARENB | termios.CSTOPB | termios.CRTSCTS)
        a[3] = 0
        a[4] = a[5] = SPEEDS.get(self.baud, termios.B115200)
        a[6][termios.VMIN] = 0
        a[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
        self._fd = fd
        self._start_reader()
        return True

    def close(self):
        self._stop = True
        try:
            if self._fd is not None:
                os.close(self._fd)
        except Exception:
            pass
        self._fd = None
        self.online = False

    @property
    def is_open(self):
        return self._fd is not None

    # ---------- 收 ----------
    def _start_reader(self):
        if self._reader and self._reader.is_alive():
            return
        self._stop = False
        self._reader = threading.Thread(target=self._loop, daemon=True, name="lock-board")
        self._reader.start()

    def _loop(self):
        while not self._stop:
            fd = self._fd          # 本地取一次：close() 会把它置 None
            if fd is None:
                break
            try:
                r, _, _ = select.select([fd], [], [], 0.3)
            except (OSError, ValueError):
                break
            if not r:
                continue
            try:
                data = os.read(fd, 4096)
            except (BlockingIOError, OSError):
                continue
            if not data:
                continue
            self._buf += data
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                self._handle(line.decode("utf-8", "ignore").strip())

    def _handle(self, line):
        if MARK not in line:
            return                      # 控制台噪声 / 回显
        payload = line[line.index(MARK) + len(MARK):]
        parts = payload.split("|")
        if not parts:
            return
        kind = parts[0].upper()
        if kind == "PONG":
            self.online = True
        elif kind == "ACK" and len(parts) >= 3:
            cmd, status = parts[1].upper(), parts[2].upper()
            detail = "|".join(parts[3:])
            self._ack[cmd] = (status == "OK", detail, time.time())
            self._evt.set()
        elif kind == "EVT" and len(parts) >= 2:
            evt = parts[1].upper()
            value = "|".join(parts[2:])
            self.last_event = {"type": evt, "value": value, "ts": time.time()}
            self.log("[lock] 事件 %s: %s" % (evt, value))
            if self.on_event:
                try:
                    self.on_event(evt, value)
                except Exception as e:
                    self.log("[lock] on_event 异常: %s" % e)

    # ---------- 发 ----------
    def _send(self, args):
        if self._fd is None:
            return False
        line = (("zk " + args).strip() + "\r\n").encode()
        try:
            # 板子的控制台在我们发数据时可能正在输出（心跳/事件），
            # 直接发会丢掉开头几个字节（实测 "zk issue..." 变成 "ssue..."）。
            # 先发一个空行把它唤醒，稍等，再发真正的命令。
            os.write(self._fd, b"\r\n")
            time.sleep(0.12)
            os.write(self._fd, line)
            return True
        except OSError as e:
            self.log("[lock] 写串口失败: %s" % e)
            self.close()
            return False

    def _wait_ack(self, cmd, timeout, since=0.0):
        end = time.time() + timeout
        while time.time() < end:
            got = self._ack.pop(cmd, None)
            if got:
                ok, detail = got[0], got[1]
                ts = got[2] if len(got) > 2 else 0.0
                if ts >= since:          # 只认本次发送之后的应答
                    return ok, detail
                # 早于本次发送 -> 是滞留的旧应答，丢掉继续等
            self._evt.wait(0.08)
        return False, "板子无应答（超时）"

    def _call(self, args, ack, timeout):
        """先清旧应答再发送；超时重试一次（丢字节是这块板子的老毛病）。"""
        for attempt in (1, 2):
            self._ack.pop(ack, None)
            self._evt.clear()
            sent_at = time.time()
            if not self._send(args):
                return False, "串口未打开"
            ok, detail = self._wait_ack(ack, timeout, since=sent_at - 0.05)
            if ok:
                return ok, detail
            if attempt < 2:
                self.log("[lock] %s 无应答，重试一次" % ack)
        return False, detail

    # ---------- 对上层接口 ----------
    def ping(self, timeout=2.5):
        if not self.is_open and not self.open():
            return False, "串口打不开"
        # 固件不支持 "zk ping"，用不带参数的 "zk"（返回 ZK|ACK|HELP|OK|型号）
        ok, detail = self._call("", "HELP", timeout)
        if not ok:
            # 兼容支持 ping 的老固件
            ok2, detail2 = self._call("ping", "PONG", 1.0)
            if ok2:
                self.online = True
                self.firmware = detail2 or None
                return True, detail2 or "pong"
        if ok:
            self.online = True
            self.firmware = detail or None
            return True, detail or "pong"
        return self.online, detail

    def issue(self, room, guest, code, card_uid, ttl_min):
        if not self.is_open and not self.open():
            return False, "门锁板串口打不开"
        ok, detail = self._call("issue %s %s %s %d" % (room, code, card_uid or "-", ttl_min),
                                "ISSUE", 8.0)
        if ok:
            self.online = True
        return ok, detail or ("已写入门锁" if ok else "失败")

    def open_door(self, room, method="kiosk"):
        if not self.is_open and not self.open():
            return False, "门锁板串口打不开"
        ok, detail = self._call("open %s" % room, "OPEN", 6.0)
        return ok, detail or ("开门指令已下发" if ok else "失败")

    def validate_code(self, pin):
        """把开门码交给板子**本地**校验（安全性在门锁端）。"""
        if not self.is_open and not self.open():
            return False, "门锁板串口打不开"
        self._code_result = None
        ok, detail = self._call("code %s" % pin, "CODE", 6.0)
        return ok, detail or ("校验通过" if ok else "校验失败")

    def creds(self):
        """查板子当前凭证槽用量（固件 v62+：ZK|ACK|CREDS|OK|used=11|max=32）。"""
        if not self.is_open and not self.open():
            return False, "串口打不开"
        ok, detail = self._call("creds", "CREDS", 5.0)
        return ok, detail or ("?" if not ok else "")

    def revoke(self, room="all"):
        if not self.is_open and not self.open():
            return False, "门锁板串口打不开"
        # room 为空或 "all" 时清空全部；否则只作废该房间（固件 v58 支持）
        if not room or str(room).lower() == "all":
            cmd = "revoke"
        else:
            cmd = "revoke %s" % room
        ok, detail = self._call(cmd, "REVOKE", 6.0)
        return ok, detail or ("凭证已作废" if ok else "失败")

    def status(self):
        return {"transport": "board", "port": self.port, "online": self.online,
                "firmware": self.firmware, "last_event": self.last_event}


if __name__ == "__main__":
    import sys
    port = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyUSB1"
    lk = BoardLock(port, on_event=lambda t, v: print("EVENT", t, v))
    print("ping:", lk.ping())
    print("issue:", lk.issue("8801", "测试", "123456", "-", 60))
    time.sleep(1)
    print("status:", lk.status())
