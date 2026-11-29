# -*- coding: utf-8 -*-
"""Spug 推送（push.spug.cc）：个人可用的短信验证码通道。

接口：POST https://push.spug.cc/sms/<TEMPLATE_CODE>
     {"to": "13812345678", "code": "123456"}
返回：{"code": 200, "msg": "...", "request_id": "..."}
code=200 只代表入库，短信异步下发。
"""
import json
import urllib.error
import urllib.request


class SpugSms:
    def __init__(self, cfg=None, log=print, timeout=10):
        self.cfg = cfg or {}
        self.log = log
        self.timeout = timeout

    @property
    def enabled(self):
        c = self.cfg
        return bool(c.get("enabled") and (c.get("url") or c.get("template_code")))

    def status(self):
        c = self.cfg
        return {"enabled": self.enabled, "provider": "spug",
                "url": (c.get("url") or "")[:50]}

    def _url(self):
        c = self.cfg
        return c.get("url") or ("https://push.spug.cc/sms/%s" % c.get("template_code"))

    def send_code(self, phone, room, code):
        if not self.enabled:
            return False, "Spug 通道未配置"
        body = json.dumps({"to": str(phone), "code": str(code)}).encode("utf-8")
        req = urllib.request.Request(
            self._url(), data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(600).decode("utf-8", "replace")
            js = json.loads(raw)
            if js.get("code") == 200:
                self.log("[sms-spug] 已提交 %s -> %s" % (phone, js.get("request_id")))
                return True, raw[:120]
            return False, "Spug: %s %s" % (js.get("code"), js.get("msg"))
        except urllib.error.HTTPError as e:
            detail = "HTTP %s" % e.code
            try:
                detail += " " + e.read(200).decode("utf-8", "replace")
            except Exception:
                pass
            self.log("[sms-spug] 失败: %s" % detail)
            return False, detail[:160]
        except Exception as e:
            self.log("[sms-spug] 异常: %s" % e)
            return False, str(e)[:120]
