# -*- coding: utf-8 -*-
"""二代身份证读卡器 —— 通过厂商「身份证阅读服务」的 WebAPI 接入。

厂商（数据通信科学技术研究所 / bland / ZDG）的 Linux 与 Windows 服务都会在
本机 7846 端口暴露同一个接口：

    GET http://<host>:7846/api/readCard?utf8=1

返回 JSON（字段映射见厂商 http_service.cfg）：
    code / retmsg / retcode / name / sex / nation / born / address /
    cardno / userlifeb / userlifee / police / photobase64

这样服务跑在哪台机器上都可以：
  * 今天：Windows 笔记本插读卡器，K1 调它的 7846；
  * 以后：厂商给出 riscv64 版 id_reader，直接跑在 K1 本机 127.0.0.1:7846。
业务层完全不用改。
"""
import json
import threading
import time
import urllib.error
import urllib.request

# 民族代码（GB/T 3304）常见值，齐全表可后补
NATION_CODE = {
    "01": "汉", "02": "蒙古", "03": "回", "04": "藏", "05": "维吾尔", "06": "苗",
    "07": "彝", "08": "壮", "09": "布依", "10": "朝鲜", "11": "满", "12": "侗",
    "13": "瑶", "14": "白", "15": "土家", "16": "哈尼", "17": "哈萨克", "18": "傣",
    "19": "黎", "20": "傈僳", "21": "佤", "22": "畲", "23": "高山", "24": "拉祜",
    "25": "水", "26": "东乡", "27": "纳西", "28": "景颇", "29": "柯尔克孜",
    "30": "土", "31": "达斡尔", "32": "仫佬", "33": "羌", "34": "布朗", "35": "撒拉",
    "36": "毛南", "37": "仡佬", "38": "锡伯", "39": "阿昌", "40": "普米",
}


class IdCardWebApi:
    def __init__(self, on_card, base="http://127.0.0.1:7846", interval=1.5,
                 timeout=2.0, log=print, on_absent=None):
        self.on_card = on_card
        self.on_absent = on_absent
        self.base = base.rstrip("/")
        self.interval = interval
        self.timeout = timeout
        self.log = log
        self._last = None
        self._last_ts = 0.0
        self._stop = False
        self.last_ok = 0
        self.online = False
        # 2026-12-27：读卡活动状态（给 CPU 看门狗用；也用于只在 idle/ident 轮询）
        self._inflight = False
        self.last_slow_ts = 0.0     # 最近一次「真在读卡」的结束时间（一轮 poll > 1.5s）
        self.last_card_ts = 0.0     # 最近一次读到卡的结束时间
        self.active_fn = None       # 可选回调：返回 False 时本轮不轮询（主程序设成 idle/ident 才 poll）

    def _get(self):
        url = self.base + "/api/readCard?utf8=1"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
        return json.loads(raw)

    def _parse(self, d):
        """兼容不同版本服务的字段名。"""
        # 厂商新版 WebAPI 把证件字段放在 resultContent 里
        rc = d.get("resultContent") if isinstance(d.get("resultContent"), dict) else d

        def pick(*keys):
            for k in keys:
                v = rc.get(k)
                if v not in (None, ""):
                    return v
            return None

        idno = pick("idNum", "cardno", "number", "idno", "id", "身份证号")
        name = pick("name", "姓名")
        if not idno or not name:
            return None
        sex_raw = pick("gender", "sex", "性别")
        sex = {"1": "男", "2": "女"}.get(str(sex_raw), sex_raw)
        nation_raw = pick("nation", "race", "民族")
        nation = NATION_CODE.get(str(nation_raw).zfill(2), nation_raw)
        return {
            "name": name,
            "idno": str(idno),
            "sex": sex,
            "nation": nation,
            "birth": pick("birthday", "born", "出生"),
            "addr": pick("address", "addr", "住址"),
            "police": pick("issueOrg", "police", "issuer", "签发机关"),
            "valid_from": pick("effectDate", "userlifeb", "valid"),
            "valid_to": pick("expireDate", "userlifee", "expire"),
            "source": "webapi",
            # 只留业务要用的字段；照片 base64 不落库、不进审计
            "raw": {k: v for k, v in rc.items() if k not in ("photo", "photobase64")},
            "photo_b64": pick("photo", "photobase64"),
        }

    def _save_photo(self, b64):
        """把证件照 base64 存成 jpg，返回路径；失败返回 None。"""
        if not b64:
            return None
        import base64, os, time as _t
        if isinstance(b64, str) and b64.startswith('data:'):
            b64 = b64.split(',', 1)[-1]
        raw = base64.b64decode(b64) if isinstance(b64, str) else b64
        d = os.path.join(os.environ.get('ZHIKONG_HOME', '/opt/zhikong'), 'data', 'idphotos')
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, 'id_%s.jpg' % _t.strftime('%Y%m%d_%H%M%S'))
        with open(path, 'wb') as f:
            f.write(raw)
        self.log('[idcard] 证件照已保存 %s (%d KB)' % (path, len(raw)//1024))
        return path

    def ignore_pending(self):
        """作废“已经在路上的读卡请求”（返回/重新开始之后，只认这之后新发起的读卡）。

        读卡是 ~7s 一轮的长请求：返回后仍在路上的那笔请求读到的是上一张卡，
        若不丢弃，返回后第一次“新读卡”会拿到上一张卡的名字（2026-12-26 用户报的 bug）。
        """
        self._ignore_before = time.time()
        self._last = None          # 允许重新读同一张卡（不被 5s 去重挡掉）
        self._last_ts = 0.0

    def poll_once(self):
        t_start = time.time()
        try:
            d = self._get()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if self.online:
                self.log("[idcard] service offline: %s" % e)
            self.online = False
            return None
        except Exception as e:
            self.log("[idcard] bad response: %s" % e)
            return None

        self.online = True
        self.last_ok = time.time()
        card = self._parse(d)
        if card and t_start < getattr(self, "_ignore_before", 0.0):
            # 这笔读卡请求是在“返回/重新开始”之前发出的 → 结果作废（可能是上一张卡）
            self.log("[idcard] 丢弃过期读卡结果（请求早于返回/重新开始）")
            return None
        if not card:
            # 这一轮没读到卡（读卡区空/读卡失败）→ 通知上层（用来识别“卡刚放上来”）
            try:
                if self.on_absent:
                    self.on_absent()
            except Exception:
                pass
            return None
        # 时间窗去重：同一张卡 20 秒内不重复上报，之后允许再次触发
        # （2026-12-27：一次成功读卡 ~8s；原来 5s 去重已过期 → 卡还放着会立刻再读 8s，
        #   16:33:49→16:33:57 连读两次。20s 内不重读；返回/重新开始 ignore_pending() 会清 _last。）
        now = time.time()
        if card["idno"] == self._last and now - self._last_ts < 20.0:
            return None
        self._last, self._last_ts = card["idno"], now
        # 日志脱敏：姓名只留姓，证件号只留前 3 后 2
        name_masked = (card["name"][:1] + "**") if card.get("name") else "**"
        idm = card["idno"]
        self.log("[idcard] %s %s" % (name_masked, idm[:3] + "**********" + idm[-2:]))
        # 证件照落盘：人脸比对要用
        try:
            card["photo_path"] = self._save_photo(card.pop("photo_b64", None))
        except Exception as e:
            card["photo_path"] = None
            self.log("[idcard] 照片保存失败: %s" % e)
        try:
            self.on_card(card["name"], card["idno"], card)
        except Exception as e:
            self.log("[idcard] callback error: %s" % e)
        return card

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="idcard-web").start()

    def _loop(self):
        while not self._stop:
            # 2026-12-27：只在 idle/ident 步骤轮询 —— 人脸/选房/支付…步骤里卡还放在读卡器上时
            # 之前会每 ~20s 重读一次（一次 8s、CPU 100%），白占读卡器还被看门狗误判成“忙等”。
            try:
                if self.active_fn is not None and not self.active_fn():
                    time.sleep(0.2)
                    continue
            except Exception:
                pass
            t0 = time.time()
            self._inflight = True
            try:
                card = self.poll_once()
            finally:
                self._inflight = False
            dt = time.time() - t0
            if dt > 1.5:
                self.last_slow_ts = time.time()
            if card:
                self.last_card_ts = time.time()
            time.sleep(self.interval)

    def info(self):
        return {"mode": "webapi", "url": self.base, "online": self.online,
                "last_ok": self.last_ok}


if __name__ == "__main__":
    import sys
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:7846"
    api = IdCardWebApi(lambda n, i, c: print("CARD:", n, i), base=base)
    card = api.poll_once()
    if not card:
        print("no card / service offline")
    else:
        print(json.dumps({k: v for k, v in card.items() if k not in ("photo_b64", "raw")},
                         ensure_ascii=False, indent=2))
