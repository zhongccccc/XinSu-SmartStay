# -*- coding: utf-8 -*-
"""单测：返回/重新开始后，在路上的旧读卡请求要被丢弃；之后新发起的读卡正常接受。"""
import sys, os, time, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.devices.idcard_web import IdCardWebApi

got = []
logs = []
api = IdCardWebApi(lambda n, i, c: got.append((n, i)), on_absent=lambda: None,
                   log=lambda *a: logs.append(" ".join(str(x) for x in a)))

# 1) 模拟“在路上的请求”：_get 1 秒后才返回甲的卡；0.2 秒时调用 ignore_pending（= 用户按了返回）
def slow_get():
    time.sleep(1.0)
    return {"resultContent": {"name": "甲", "idNum": "440305199203182418"}}

api._get = slow_get
t = threading.Thread(target=api.poll_once)
t.start()
time.sleep(0.2)
api.ignore_pending()
t.join()
print("1) stale dropped (expect []):", got, "| log:", logs[-1:] )

# 2) 之后新发起的读卡 → 应该接受乙
api._get = lambda: {"resultContent": {"name": "乙", "idNum": "440305199203182419"}}
api.poll_once()
print("2) fresh accepted (expect 乙):", got[-1:])

# 3) ignore 之后重新读同一张卡（甲）也应被接受（5s 去重被重置）
api._get = lambda: {"resultContent": {"name": "甲", "idNum": "440305199203182418"}}
api.poll_once()
print("3) same card after ignore accepted (expect 甲):", got[-1:])

ok = (got == [("乙", "440305199203182419"), ("甲", "440305199203182418")])
print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
