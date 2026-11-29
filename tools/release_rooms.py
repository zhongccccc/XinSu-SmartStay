import json
import sqlite3
import time

DB = '/opt/zhikong/data/zhikong.db'
c = sqlite3.connect(DB, timeout=10)

rows = c.execute("SELECT id, room, guest, lock_code FROM orders WHERE status='inhouse'").fetchall()
print('在住订单 %d 条：' % len(rows))
for r in rows[:20]:
    print('  id=%s 房间=%s 客人=%s 码=%s' % (r[0], r[1], r[2], r[3]))

if rows:
    c.execute("UPDATE orders SET status='checkedout', checkout_at=? WHERE status='inhouse'",
              (time.time(),))
    c.commit()
    print('\n已全部转为 checkedout')

left = c.execute("SELECT COUNT(*) FROM orders WHERE status='inhouse'").fetchone()[0]
print('剩余在住订单:', left)
c.close()
