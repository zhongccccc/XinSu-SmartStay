# -*- coding: utf-8 -*-
"""SQLite 存储：入住订单 / 工单 / 门锁与设备事件审计。"""
import json
import os
import sqlite3
import threading
import time

from ..config import DATA_DIR


class DB:
    def __init__(self, path=None):
        self.path = path or os.path.join(DATA_DIR, "zhikong.db")
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self):
        with self._lock:
            c = self._conn
            c.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS llm_cache (
                    q TEXT PRIMARY KEY, answer TEXT, ts REAL);
                CREATE TABLE IF NOT EXISTS orders(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guest TEXT, idno TEXT, room TEXT, price INTEGER,
                    card_uid TEXT, lock_code TEXT, checkin_at REAL, checkout_at REAL,
                    status TEXT DEFAULT 'inhouse', payload TEXT);
                CREATE TABLE IF NOT EXISTS workorders(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT, text TEXT, kind TEXT,
                    status TEXT DEFAULT 'created', created_at REAL);
                CREATE TABLE IF NOT EXISTS audit(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL, kind TEXT, payload TEXT);
                CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
                """
            )
            # 老库补列：入住时录入的手机号（用于接收开门码）
            cols = [r[1] for r in c.execute("PRAGMA table_info(orders)")]
            if "phone" not in cols:
                c.execute("ALTER TABLE orders ADD COLUMN phone TEXT")
            if "sms_status" not in cols:
                c.execute("ALTER TABLE orders ADD COLUMN sms_status TEXT")
            c.commit()

    # ---------- 订单 ----------
    # 订单状态机：pending(已生成码、门锁待确认) → inhouse(门锁已授权)
    #              → checkedout(正常退房) / revoke_pending(退房时门锁撤销失败，待前台处理)
    ACTIVE_STATUSES = ("inhouse", "pending", "revoke_pending")

    def create_order(self, guest, idno, room, price, card_uid, lock_code, payload=None,
                     phone=None, sms_status=None, status="inhouse"):
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO orders(guest,idno,room,price,card_uid,lock_code,checkin_at,status,"
                "payload,phone,sms_status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (guest, idno, room, price, card_uid, lock_code, time.time(), status,
                 json.dumps(payload or {}, ensure_ascii=False), phone, sms_status))
            self._conn.commit()
            return cur.lastrowid

    def get_order(self, order_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return dict(row) if row else None

    def update_order(self, order_id, **kw):
        """更新订单字段（白名单）；payload 自动 json 化。"""
        allow = ("guest", "idno", "room", "price", "card_uid", "lock_code", "checkin_at",
                 "checkout_at", "status", "payload", "phone", "sms_status")
        sets, vals = [], []
        for k, v in kw.items():
            if k not in allow:
                continue
            if k == "payload" and not isinstance(v, str):
                v = json.dumps(v or {}, ensure_ascii=False)
            sets.append(k + "=?")
            vals.append(v)
        if not sets:
            return
        vals.append(order_id)
        with self._lock:
            self._conn.execute("UPDATE orders SET " + ", ".join(sets) + " WHERE id=?", vals)
            self._conn.commit()

    def active_orders(self):
        """还占着房间的订单：在住 + 门锁待处理 + 撤销待处理。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status IN ('inhouse','pending','revoke_pending') "
                "ORDER BY id DESC LIMIT 50").fetchall()
        return [dict(r) for r in rows]

    def checkout(self, order_id):
        with self._lock:
            self._conn.execute("UPDATE orders SET status='checkedout', checkout_at=? WHERE id=?",
                               (time.time(), order_id))
            self._conn.commit()

    def set_order_card(self, order_id, uid):
        """把卡号写到订单上（门锁板首刷绑定时用）。"""
        cur = self._conn.cursor()
        cur.execute("UPDATE orders SET card_uid=? WHERE id=?", (uid, order_id))
        self._conn.commit()

    def cache_get(self, q):
        row = self._conn.execute("SELECT answer FROM llm_cache WHERE q=?", (q,)).fetchone()
        return row[0] if row else None

    def cache_put(self, q, answer):
        self._conn.execute(
            "INSERT OR REPLACE INTO llm_cache(q, answer, ts) VALUES(?,?,?)",
            (q, answer, time.time()))
        self._conn.commit()

    def inhouse_orders(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status='inhouse' ORDER BY id DESC LIMIT 50").fetchall()
        return [dict(r) for r in rows]

    # ---------- 工单 ----------
    def create_workorder(self, room, text, kind):
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO workorders(room,text,kind,created_at) VALUES(?,?,?,?)",
                (room, text, kind, time.time()))
            self._conn.commit()
            return cur.lastrowid

    def workorders(self, limit=20):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM workorders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def next_workorder(self):
        """前台 App 取下一单（模拟派单队列）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workorders WHERE status='created' ORDER BY id ASC LIMIT 1").fetchone()
        return dict(row) if row else None

    def set_workorder_status(self, wid, status):
        with self._lock:
            self._conn.execute("UPDATE workorders SET status=? WHERE id=?", (status, wid))
            self._conn.commit()

    # ---------- 审计 ----------
    def audit(self, kind, payload):
        with self._lock:
            self._conn.execute("INSERT INTO audit(ts,kind,payload) VALUES(?,?,?)",
                               (time.time(), kind, json.dumps(payload, ensure_ascii=False)))
            self._conn.commit()

    def recent_audit(self, limit=30):
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d["payload"])
            except Exception:
                pass
            out.append(d)
        return out
