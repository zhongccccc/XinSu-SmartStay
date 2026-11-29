# -*- coding: utf-8 -*-
"""通知通道：短信（需企业资质）与邮件（个人即可）。

send_code(contact, room, code) 自动按 contact 判断：
  - 含 @ → 走邮件 SMTP
  - 纯数字 11 位 → 走短信
两者都没配置时返回 (False, 明确原因)，绝不假装成功。
"""
import json
import re
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

TEXT_TPL = ("{sign}您入住的{room}房间已办理完成，开门码 {code}。"
            "请在门锁键盘输入开锁，请勿转发他人。")


def normalize_phone(s):
    digits = re.sub(r"\D", "", s or "")
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def valid_phone(s):
    return bool(PHONE_RE.match(normalize_phone(s)))


def valid_email(s):
    return bool(EMAIL_RE.match((s or "").strip()))


def is_email(s):
    return "@" in (s or "")


def mask_phone(s):
    p = normalize_phone(s)
    return (p[:3] + "****" + p[-4:]) if len(p) == 11 else p


def mask_contact(s):
    s = (s or "").strip()
    if is_email(s):
        name, _, dom = s.partition("@")
        return (name[:2] + "***@" + dom) if len(name) > 2 else ("***@" + dom)
    return mask_phone(s)


class EmailNotifier:
    """SMTP 发信（个人邮箱即可，QQ/163 用授权码）。"""

    def __init__(self, cfg=None, log=print, timeout=12):
        self.cfg = cfg or {}
        self.log = log
        self.timeout = timeout

    @property
    def enabled(self):
        c = self.cfg
        return bool(c.get("enabled") and c.get("host") and c.get("user")
                    and c.get("password") and c.get("from"))

    def status(self):
        return {"enabled": self.enabled, "host": self.cfg.get("host", ""),
                "user": self.cfg.get("user", "")}

    def send_code(self, to_addr, room, code, guest=""):
        if not valid_email(to_addr):
            return False, "邮箱格式不正确"
        if not self.enabled:
            return False, "邮件通道未配置"
        sign = self.cfg.get("sign") or "芯宿智控"
        text = TEXT_TPL.format(sign="", room=room, code=code)
        subject = "【%s】%s 房间开门码" % (sign, room)
        body = "%s\n\n%s\n\n房号：%s\n开门码：%s\n（如非本人办理请忽略本邮件）" % (
            guest or "尊敬的客人", text, room, code)
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header(subject, "utf-8")
        msg["From"] = formataddr((str(Header(sign, "utf-8")), self.cfg["from"]))
        msg["To"] = to_addr
        host = self.cfg["host"]
        port = int(self.cfg.get("port") or 465)
        try:
            if self.cfg.get("ssl", True):
                ctx = ssl.create_default_context()
                with smtplib.SMTP_SSL(host, port, timeout=self.timeout, context=ctx) as s:
                    s.login(self.cfg["user"], self.cfg["password"])
                    s.sendmail(self.cfg["from"], [to_addr], msg.as_string())
            else:
                with smtplib.SMTP(host, port, timeout=self.timeout) as s:
                    s.ehlo()
                    if self.cfg.get("starttls", True):
                        s.starttls(context=ssl.create_default_context())
                        s.ehlo()
                    s.login(self.cfg["user"], self.cfg["password"])
                    s.sendmail(self.cfg["from"], [to_addr], msg.as_string())
            self.log("[mail] 已发送 -> %s" % mask_contact(to_addr))
            return True, "sent"
        except Exception as e:
            self.log("[mail] 发送失败 %s: %s" % (mask_contact(to_addr), e))
            return False, str(e)[:120]


class SmsNotifier:
    def __init__(self, cfg=None, log=print, timeout=8):
        self.log = log
        self.cfg = cfg or {}
        self.timeout = timeout
        # 阿里云走 AK/SK 签名，其余走通用 HTTP
        self.aliyun = None
        self.spug = None
        if (self.cfg.get("provider") == "aliyun"
                or self.cfg.get("access_key_id")):
            try:
                from .sms_aliyun import AliyunSms
                self.aliyun = AliyunSms(self.cfg, log=log)
            except Exception as e:
                log("[sms] 初始化阿里云客户端失败: %s" % e)
        elif self.cfg.get("provider") == "spug":
            try:
                from .sms_spug import SpugSms
                self.spug = SpugSms(self.cfg, log=log)
            except Exception as e:
                log("[sms] 初始化 Spug 客户端失败: %s" % e)

    @property
    def enabled(self):
        if self.aliyun is not None:
            return self.aliyun.enabled
        if self.spug is not None:
            return self.spug.enabled
        return bool(self.cfg.get("enabled")) and bool(self.cfg.get("url"))

    def status(self):
        if self.aliyun is not None:
            st = self.aliyun.status()
            st["provider"] = "aliyun"
            return st
        if self.spug is not None:
            return self.spug.status()
        return {"enabled": self.enabled, "provider": (self.cfg.get("url") or "")[:40]}

    def build_text(self, room, code):
        sign = self.cfg.get("sign") or ""
        return TEXT_TPL.format(sign=sign, room=room, code=code)

    def send_code(self, phone, room, code):
        phone = normalize_phone(phone)
        if not valid_phone(phone):
            return False, "手机号格式不正确"
        if self.aliyun is not None:
            return self.aliyun.send_code(phone, room, code)
        if self.spug is not None:
            return self.spug.send_code(phone, room, code)
        if not self.enabled:
            return False, "短信通道未配置"
        text = self.build_text(room, code)
        vars_ = {"phone": phone, "text": text, "code": code, "room": room}
        method = (self.cfg.get("method") or "POST").upper()
        url = self.cfg.get("url")
        body_tpl = self.cfg.get("body") or {"mobile": "{phone}", "content": "{text}"}
        is_form = str(self.cfg.get("content_type") or "").lower() in ("form", "x-www-form-urlencoded")
        headers = {}
        if is_form:
            headers["Content-Type"] = "application/x-www-form-urlencoded;charset=utf-8"
        else:
            headers["Content-Type"] = "application/json"
        headers.setdefault("Accept", "application/json;charset=utf-8")
        headers.update(self.cfg.get("headers") or {})

        def sub(v):
            if isinstance(v, str):
                out = v
                for k, val in vars_.items():
                    out = out.replace("{%s}" % k, str(val))
                return out
            if isinstance(v, dict):
                return {k: sub(x) for k, x in v.items()}
            if isinstance(v, list):
                return [sub(x) for x in v]
            return v

        try:
            payload = sub(body_tpl)
            if method == "GET":
                query = urllib.parse.urlencode(payload)
                sep = "&" if "?" in url else "?"
                req = urllib.request.Request(url + sep + query, headers=headers, method="GET")
            else:
                if is_form:
                    data = urllib.parse.urlencode(payload).encode("utf-8")
                else:
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(600).decode("utf-8", "replace")
                status = resp.status
            ok_field = self.cfg.get("ok_code_field")
            if ok_field:
                ok_val = self.cfg.get("ok_code_value", 0)
                try:
                    js = json.loads(raw)
                except Exception:
                    return False, "返回内容无法解析：%s" % raw[:80]
                if js.get(ok_field) != ok_val:
                    return False, "接口返回 %s=%s %s" % (
                        ok_field, js.get(ok_field), str(js.get("msg") or "")[:60])
            self.log("[sms] 已提交 %s -> HTTP %s %s" % (mask_phone(phone), status, raw[:80]))
            return True, raw[:120]
        except urllib.error.HTTPError as e:
            detail = "HTTP %s" % e.code
            try:
                detail += " " + e.read(200).decode("utf-8", "replace")
            except Exception:
                pass
            self.log("[sms] 发送失败 %s: %s" % (mask_phone(phone), detail))
            return False, detail
        except Exception as e:
            self.log("[sms] 发送异常: %s" % e)
            return False, str(e)[:120]


class Notifier:
    """统一入口：按联系方式选通道。"""

    # 本地限流：同一手机号/邮箱 1 小时内最多发几条。
    # Spug 平台本身限制 5 条/小时/号码，我们提前拦住，避免白扣费还看不到原因。
    RL_WINDOW = 3600
    RL_MAX = 5
    _sent = {}          # contact -> [ts, ts, ...]

    def __init__(self, conf=None, log=print):
        conf = conf or {}
        self.log = log
        self.email = EmailNotifier(conf.get("email") or {}, log=log)
        self.sms = SmsNotifier(conf.get("sms") or {}, log=log)

    def _rl_check(self, contact):
        import time as _t
        now = _t.time()
        hist = [t for t in self._sent.get(contact, []) if now - t < self.RL_WINDOW]
        self._sent[contact] = hist
        if len(hist) >= self.RL_MAX:
            wait = int((self.RL_WINDOW - (now - hist[0])) / 60) + 1
            return False, "该号码 1 小时内已达 %d 条上限，请约 %d 分钟后再试" % (self.RL_MAX, wait)
        return True, ""

    def _rl_mark(self, contact):
        import time as _t
        self._sent.setdefault(contact, []).append(_t.time())

    def status(self):
        return {"email": self.email.status(), "sms": self.sms.status()}

    def channel_for(self, contact):
        return "email" if is_email(contact) else "sms"

    def send_code(self, contact, room, code, guest=""):
        """返回 (ok, detail, channel)。"""
        contact = (contact or "").strip()
        if not contact:
            return False, "没有留联系方式", "none"
        ok, why = self._rl_check(contact)
        if not ok:
            self.log("[notify] 限流: %s" % why)
            return False, why, ("email" if is_email(contact) else "sms")
        if is_email(contact):
            ok, detail = self.email.send_code(contact, room, code, guest=guest)
            channel = "email"
        else:
            ok, detail = self.sms.send_code(contact, room, code)
            channel = "sms"
        if ok:
            self._rl_mark(contact)
        return ok, detail, channel
