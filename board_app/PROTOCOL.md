# 门锁板协议（K1 ⇄ 通晓 RK2206）

- 物理层：UART 115200 8N1，无流控（板子丝印 A6/A7，`IoTUart id 0`）
- 下行：**shell 子命令**，以 `\r` 结尾
- 上行：板子用 `printf` 打印，行首 `ZK|`，K1 只认这种行

> 为什么下行走 shell：日志串口被系统 shell 占用，应用直接读会和 shell 抢字节。
> 用 `osCmdReg()` 把协议注册成 `zk` 子命令，由 shell 解析完再交给应用，字节不会被吞。

## 下行（K1 → 板子）

| 命令 | 说明 |
|---|---|
| `zk ping` | 探活 |
| `zk issue <room> <code> <card\|-> <ttl_min>` | 下发临时码与房卡 |
| `zk open <room>` | 远程开门 |
| `zk revoke <room>` | 作废凭证 |
| `zk code <code>` | 调试用：模拟键盘输入一串码 |
| `zk creds` | 查凭证槽用量（v62+）：`ZK\|ACK\|CREDS\|OK\|used=N\|max=32` |

## 上行（板子 → K1）

| 输出 | 说明 |
|---|---|
| `ZK\|ACK\|PING\|OK\|<ver>` | 探活应答，`<ver>` 带固件版本 |
| `ZK\|ACK\|ISSUE\|OK\|room=8801\|code=123456\|slots=N/32` | 下发成功（v62+ 带 slots） |
| `ZK\|ACK\|OPEN\|OK` / `ZK\|ACK\|REVOKE\|OK` | 开门/作废成功 |
| `ZK\|ACK\|<cmd>\|ERR\|<reason>` | 失败（v62+ 槽满：`ISSUE\|ERR\|full\|room=..\|slots=32/32`） |
| `ZK\|EVT\|KEY\|<keys>` | 键盘按键序列 |
| `ZK\|EVT\|CARD\|<uid>` | NFC 房卡 |
| `ZK\|EVT\|FP\|<id>` | 指纹 |
| `ZK\|EVT\|CODE\|<ok\|bad>` | 本地校验结果 |
| `ZK\|EVT\|DOOR\|<open\|close>` | 门磁 |
| `ZK\|EVT\|ALARM\|<tamper\|lowbat>` | 防撬 / 低电 |
| `ZK\|BOOT\|<version>` | 应用启动 |

## 时序

```
K1                                  板子（shell）
 |-- "zk issue 8801 123456 CARD01 1440\r" -->|
 |<-- "OHOS # " (回显/提示符，忽略) ----------|
 |<-- "ZK|ACK|ISSUE|OK|room=8801" ----------|
 |                                           |  客人键盘输入 123456#
 |<-- "ZK|EVT|KEY|1,2,3,4,5,6,#" ------------|
 |<-- "ZK|EVT|CODE|ok" ----------------------|
 |<-- "ZK|EVT|DOOR|open" --------------------|
```

K1 侧：`app/backend/devices/lock_board.py`（4 秒等 ACK，发送前清旧应答）；
上层适配：`app/backend/devices/lock.py` 的 `BoardLockAdapter`（`auto` 时离线退化为 mock）。

## v62（2026-12-27）凭证槽位

- `ZK_CODE_MAX` 8 → **32**。旧固件在住凭证超过 8 条后会**静默丢弃**新凭证（仍回 `ISSUE|OK`），表现为「入住到一定数量，新开门码开不了门」。
- 槽满不再静默：`ZK|ACK|ISSUE|ERR|full|room=<room>|slots=32/32`，主机 `lock_board` 把 `ERR` 当失败。
- 新增 `zk creds`：`ZK|ACK|CREDS|OK|used=N|max=32`；主机侧 `POST /api/lock/creds`、`/api/lock/resync` 返回 `slots`。
- 刷完新固件后凭证表是空的（RAM）→ 主机调 `POST /api/lock/resync` 把当前在住订单的开门码重新下发。
