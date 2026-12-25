# -*- coding: utf-8 -*-
"""端侧大模型：llama.cpp 的 llama-server 跑 Qwen2.5-0.5B-Instruct。

为什么用 server 模式而不是 Python 绑定：
  - RISC-V 上编译 llama-cpp-python 很容易失败（指令集内建函数缺失）；
  - llama-server 是官方二进制，聊天模板由 GGUF 自带，后端只发 HTTP；
  - 进程隔离：模型崩了不会带崩整个入住服务。

后端只在第一次需要时把 server 拉起来（懒加载），并做健康检查。
"""
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

SYSTEM_PROMPT = (
    "你是酒店客房语音助手小芯，回答简短口语化，两句话以内。"
    "酒店：退房次日12:00；早餐7:00-10:00在3楼全日制餐厅；WiFi XINSU-GUEST 密码88888888；"
    "免费停车凭房卡到B1前台登记；可送拖鞋毛巾矿泉水，可打扫报修。"
    "酒店的事不知道就说咨询前台，别编造；闲聊可自然应答。"
)

class LocalLLM:
    def __init__(self, model_path="", server_bin="", port=8090, log=print,
                 threads=6, n_ctx=2048, max_tokens=120, temperature=0.7,
                 start_timeout=120):
        self.log = log
        self.model_path = model_path
        self.server_bin = server_bin
        self.port = int(port)
        self.threads = threads
        self.n_ctx = n_ctx
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.start_timeout = start_timeout
        self._proc = None
        self._lock = threading.Lock()
        self.last_ms = 0

    # ---------- 状态 ----------
    def available(self):
        return bool(self.model_path) and os.path.exists(self.model_path) \
            and bool(self.server_bin) and os.path.exists(self.server_bin)

    def status(self):
        return {"ok": self.available(), "port": self.port,
                "model": os.path.basename(self.model_path or ""),
                "running": bool(self._proc and self._proc.poll() is None)}

    def _healthy(self):
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/health" % self.port, timeout=2) as r:
                js = json.loads(r.read().decode("utf-8", "replace"))
                return js.get("status") in ("ok", "no slot available")
        except Exception:
            return False

    def _start(self):
        if self._healthy():
            return True
        if not self.available():
            raise RuntimeError("模型或 llama-server 不存在")
        # 已经有常驻服务在跑（systemd 管理的 zhikong-llm），直接用
        if self._healthy():
            # 注意：外部服务不会经过下面的预热分支，这里补一次
            if not getattr(self, "_warmed", False):
                self._warmed = True
                self._warmup()
            return True
        if self._proc and self._proc.poll() is None:
            # 进程在但不健康：等它加载完
            for _ in range(self.start_timeout):
                if self._healthy():
                    return True
                time.sleep(1)
            raise RuntimeError("llama-server 启动超时")
        cmd = [self.server_bin, "-m", self.model_path,
               "-c", str(self.n_ctx), "-t", str(self.threads),
               "-b", "256", "--host", "127.0.0.1", "--port", str(self.port)]
        self.log("[llm] 启动 llama-server: %s" % " ".join(cmd))
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        t0 = time.time()
        for _ in range(self.start_timeout):
            if self._healthy():
                self.log("[llm] server 就绪 %.1fs" % (time.time() - t0))
                self._warmup()
                return True
            if self._proc.poll() is not None:
                raise RuntimeError("llama-server 进程退出（code=%s）" % self._proc.returncode)
            time.sleep(1)
        raise RuntimeError("llama-server 启动超时")

    def _warmup(self):
        """启动后先用系统提示词跑一次，把 KV 缓存预热好。

        否则用户第一次提问要等几十秒（提示词整段重算）。
        预热后真实提问只需要算新增的那几个字。
        """
        try:
            t0 = time.time()
            body = json.dumps({
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": "你好"},
                ],
                "max_tokens": 1,
                "temperature": 0.1,
                "stream": False,
            }, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:%d/v1/chat/completions" % self.port,
                data=body, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=300) as r:
                r.read()
            self.log("[llm] 预热完成 %.1fs" % (time.time() - t0))
        except Exception as e:
            self.log("[llm] 预热失败（不影响使用）: %s" % e)

    def ensure_up(self):
        try:
            with self._lock:
                return self._start()
        except Exception as e:
            self.log("[llm] 启动失败: %s" % e)
            return False

    # ---------- 推理 ----------
    def ask_stream(self, text, history=None, max_tokens=None):
        """流式推理：逐块 yield 文本，第一个字 1~2 秒就能出来。

        这样即使整段要 20 秒，用户也是一边生成一边看到字。
        """
        text = (text or "").strip()
        if not text:
            return
        msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
        for h in (history or [])[-3:]:
            if h.get("user"):
                msgs.append({"role": "user", "content": h["user"]})
            if h.get("assistant"):
                msgs.append({"role": "assistant", "content": h["assistant"]})
        msgs.append({"role": "user", "content": text})

        with self._lock:
            self._start()
        body = json.dumps({
            "messages": msgs,
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": self.temperature,
            "top_p": 0.9,
            "stream": True,
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:%d/v1/chat/completions" % self.port,
            data=body, headers={"Content-Type": "application/json"}, method="POST")
        t0 = time.time()
        first = None
        full = ""
        with urllib.request.urlopen(req, timeout=180) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    js = json.loads(payload)
                    piece = js["choices"][0].get("delta", {}).get("content") or ""
                except Exception:
                    continue
                if not piece:
                    continue
                if first is None:
                    first = time.time() - t0
                full += piece
                yield piece
        self.last_ms = int((time.time() - t0) * 1000)
        self.log("[llm] %s -> %s (首字 %.1fs, 共 %dms)"
                 % (text[:20], self._clean(full)[:30], first or 0, self.last_ms))

    def ask(self, text, history=None, max_tokens=None):
        """返回 (ok, reply)。"""
        text = (text or "").strip()
        if not text:
            return False, "空问题"
        msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
        for h in (history or [])[-3:]:
            if h.get("user"):
                msgs.append({"role": "user", "content": h["user"]})
            if h.get("assistant"):
                msgs.append({"role": "assistant", "content": h["assistant"]})
        msgs.append({"role": "user", "content": text})

        try:
            with self._lock:
                self._start()
            body = json.dumps({
                "messages": msgs,
                "max_tokens": max_tokens or self.max_tokens,
                "temperature": self.temperature,
                "top_p": 0.9,
                "stream": False,
            }, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:%d/v1/chat/completions" % self.port,
                data=body, headers={"Content-Type": "application/json"}, method="POST")
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=90) as r:
                js = json.loads(r.read().decode("utf-8", "replace"))
            self.last_ms = int((time.time() - t0) * 1000)
            reply = js["choices"][0]["message"]["content"]
            reply = self._clean(reply)
            self.log("[llm] %s -> %s (%dms)" % (text[:20], reply[:30], self.last_ms))
            return (True, reply) if reply else (False, "模型没有给出回答")
        except urllib.error.HTTPError as e:
            self.log("[llm] HTTP %s: %s" % (e.code, e.read(200)[:120]))
            return False, "模型服务异常"
        except Exception as e:
            self.log("[llm] 推理失败: %s" % e)
            return False, "模型推理失败"

    @staticmethod
    def _clean(s):
        s = (s or "").strip()
        for ch in ("#", "*", "`", ">", "- "):
            s = s.replace(ch, "")
        lines = [x.strip() for x in s.split("\n") if x.strip()]
        if not lines:
            return ""
        out = lines[0]
        if len(out) > 120:
            out = out[:120] + "。"
        return out
