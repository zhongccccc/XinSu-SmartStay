# -*- coding: utf-8 -*-
"""阿里云短信（个人实名可用：测试签名/模板 或 号码认证-短信认证）。

阿里云用 RPC 风格签名（HMAC-SHA1），这里按官方文档实现，纯标准库。
只做"发一条短信"，够用。
"""
import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


def _percent(s):
    """阿里云要求的 RFC3986 编码：+ 变 %20、* 变 %2A、%7E 还原成 ~。"""
    return (urllib.parse.quote(str(s), safe="")
            .replace("+", "%20")
            .replace("*", "%2A")
            .replace("%7E", "~"))


class AliyunSms:
    def __init__(self, cfg=None, log=print, timeout=10):
        self.cfg = cfg or {}
        self.log = log
        self.timeout = timeout

    @property
    def enabled(self):
        c = self.cfg
        return bool(c.get("enabled") and c.get("access_key_id")
                    and c.get("access_key_secret")
                    and c.get("sign_name") and c.get("template_code"))

    def status(self):
        return {"enabled": self.enabled,
                "sign": self.cfg.get("sign_name", ""),
                "template": self.cfg.get("template_code", "")}

    def _sign(self, params, secret):
        items = sorted(params.items())
        canonical = "&".join("%s=%s" % (_percent(k), _percent(v)) for k, v in items)
        string_to_sign = "GET&%2F&" + _percent(canonical)
        key = (secret + "&").encode("utf-8")
        sig = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha1).digest()
        return base64.b64encode(sig).decode("utf-8")

    def send_code(self, phone, room, code):
        """发送开门码。template_param 里同时给出 code 和 room，按你的模板取用。"""
        c = self.cfg
        if not self.enabled:
            return False, "阿里云短信未配置"
        params = {
            "AccessKeyId": c["access_key_id"],
            "Action": "SendSms",
            "Format": "JSON",
            "RegionId": c.get("region", "cn-hangzhou"),
            "SignatureMethod": "HMAC-SHA1",
            "SignatureNonce": str(uuid.uuid4()),
            "SignatureVersion": "1.0",
            "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "Version": c.get("api_version", "2017-05-25"),
            "PhoneNumbers": str(phone),
            "SignName": c["sign_name"],
            "TemplateCode": c["template_code"],
            # 阿里云要求模板变量是 JSON 字符串；常见变量名 code / room
            "TemplateParam": json.dumps(
                {"code": str(code), "room": str(room)}, ensure_ascii=False),
        }
        params["Signature"] = self._sign(params, c["access_key_secret"])
        url = "https://dysmsapi.aliyuncs.com/?" + urllib.parse.urlencode(params)
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(600).decode("utf-8", "replace")
            js = json.loads(raw)
            if js.get("Code") == "OK":
                self.log("[sms-aliyun] 已提交 %s -> %s" % (phone, js.get("BizId")))
                return True, raw[:120]
            return False, "%s %s" % (js.get("Code"), js.get("Message"))
        except urllib.error.HTTPError as e:
            detail = "HTTP %s" % e.code
            try:
                detail += " " + e.read(200).decode("utf-8", "replace")
            except Exception:
                pass
            self.log("[sms-aliyun] 失败: %s" % detail)
            return False, detail[:160]
        except Exception as e:
            self.log("[sms-aliyun] 异常: %s" % e)
            return False, str(e)[:120]
