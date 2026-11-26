# 周转箱交接后端

一组物流站共用带唯一编号的周转箱。本服务基于 **Python + FastAPI + SQLite**，
支撑调度按站点可用箱数派单，并处理交接中的缺箱、箱单外实物隔离与调度更正。

## 业务规则与实现映射

| 需求 | 实现方式 |
| --- | --- |
| 发送站制单发运后，箱子立即退出发送站可用库存 | 制单与扣减在同一 `BEGIN IMMEDIATE` 事务内，箱状态 `AVAILABLE → IN_TRANSIT`，`station_code` 置空 |
| 收到箱单 ≠ 收到箱子 | 箱单创建只改账为在途；只有开封扫描实收才恢复可用 |
| 接收站可少箱、可扫到箱单外箱号 | 未扫到的行项转 `MISSING`（箱状态 `IN_TRANSIT → MISSING`）；箱单外实物写 `quarantine_records` 隔离 |
| 隔离不能冲掉另一次在途交接或别站账面箱 | 隔离记录**不改写 `boxes` 账面状态**（隔离表对 `box_code` 故意不加外键，兼容系统中不存在的箱号）；扫描结果中账面仍在别站可用的箱会在 `already_available_rejected` 中标出 |
| 缺箱可补扫，或调度确认退回发送站 | `POST .../supplement`（`MISSING → AVAILABLE` 入接收站）；`POST /api/dispatch/confirm-return`（`MISSING → AVAILABLE` 归发送站），更正理由必填 |
| 隔离箱只有调度确认实际来处后才能释放 | `POST /api/dispatch/confirm-cross`：来源必须是**另一张**箱单且该箱在其中处于 `MISSING`，一次跨单确认同时结清原缺箱并入当前站可用；找不到来处则永久保持隔离，隔离记录无法自行生成可用箱 |
| 一个箱只能有一处可用 | 所有状态迁移都是带预期状态的条件 `UPDATE ... WHERE state=?` 并校验 `rowcount`，竞争失败整笔回滚；DB 层还有 CHECK 约束 |
| 各站只看见与本站有关的交接、差异及更正理由 | 站点端所有查询按 `station_code` 过滤，无关箱单详情返回 403；事件流按站隔离，调度端可见全量 |
| 同一箱单只能首次开封一次 | `openings.manifest_id` 唯一索引硬约束，重复开封返回 409；重复补扫/重复更正同样被拒，不会二次入库 |
| 重启后继续处理未结差异 | 全部状态持久化在 SQLite（WAL 模式），差异是显式数据行而非内存态，重启后补扫/调度更正照常 |
| 幂等重试 | 制单、开封、补扫支持 `Idempotency-Key` 请求头，同键重放返回首次结果（幂等记录与业务写在同一事务） |

### 箱状态机

```
AVAILABLE ──制单发运──▶ IN_TRANSIT ──开封实收──▶ AVAILABLE(接收站)
                          │
                          ├──开封未扫到──▶ MISSING ──补扫──▶ AVAILABLE(接收站)
                          │                    └──调度确认退回──▶ AVAILABLE(发送站)
                          │                    └──跨单确认(他站隔离释放)──▶ AVAILABLE(发现站)
                          └──(箱单外实物只进隔离表，不触发本状态机)
```

箱单状态：`IN_TRANSIT → OPENED → CLOSED`（所有行项结清时自动关单）。
行项状态：`IN_TRANSIT / RECEIVED / MISSING / RESOLVED_MISSING / CROSS_RESOLVED`。

## 客户借箱预约（新增）

调度录入借箱预约后，系统做**全局同时可兑现校验**：每个未签票有效预约必须能在其
允许站点中的**同一个站一次取齐**，同一只箱不能分给两个预约。该校验是一个带记忆化
的精确求解（`app/feasibility.py`），不是逐站贪心，因此“灵活预约”不会挤掉“指定
单站”的预约。

| 需求 | 实现方式 |
| --- | --- |
| 调度录入预约号/客户/箱数/可去站点/最晚取箱时间 | `POST /api/dispatch/reservations`；预约号业务唯一，同号同体重复提交幂等返回原预约 |
| 与所有未过期、未取消、未交付预约同时可兑现才确认 | 插入后在同一 `BEGIN IMMEDIATE` 事务内跑全局可行性求解，不可行整笔回滚（409，不留 REJECTED 半笔） |
| 只算已确认在站的箱 | 供给只统计 `boxes.state='AVAILABLE'`；在途/待查/LOCKED/借出均不计；隔离实物从不入账 |
| 未签票不承诺站点/箱号 | 预约详情只有 `allowed_stations`，`ticket=null`，不保存任何临时分配 |
| 站点为有效未签票预约签票、锁站锁箱 | `POST /api/station/reservations/{号}/ticket`（可显式 `box_codes`，不传则系统选箱）；箱 `AVAILABLE → LOCKED`（保留锁定站），写 `pickup_tickets` + `ticket_boxes` |
| 签票后其他预约仍可兑现才签发，失败不取消预约 | 锁箱后在同事务重算其余未签票预约可行性，不可行整体回滚；预约仍 `CONFIRMED` 且无票，可改站/改箱重试 |
| 整组扫描才能交付，扫错/少扫/错站不得出库 | `POST /api/station/tickets/{票}/deliver`：站必须是签票站（否则 403），扫描集合必须与票内整组**完全相等**（否则 400）；箱 `LOCKED → LENT`、`station_code` 置空 |
| 调度取消未交付预约 | `POST /api/dispatch/reservations/{号}/cancel` 或 `/cancel-reservation`；已签票则票取消、`LOCKED → AVAILABLE` 释放；已交付 409 |
| 最晚取箱时间到点未交付即失效 | 所有相关操作前在事务内做惰性清扫，也可 `POST /api/dispatch/expire-overdue`；失效票的 LOCKED 箱释放回签票站；**已交付（LENT）箱不受期限影响** |
| 任一站按原票分批收回，实收才入该站库存 | `POST /api/station/tickets/{票}/return`：可在任意站，按票内 `DELIVERED` 行项分批；箱 `LENT → AVAILABLE` 到收回站，行项记 RETURNED |
| 重复提交不多扣多入；旧票不能退回已重新借出的箱 | 以**本票行项状态**为准：已 RETURNED 再扫一律 409，先于箱状态迁移；另有部分唯一索引 `uq_ticket_box_active(box_code) WHERE status IN ('LOCKED','DELIVERED')` 与条件 UPDATE 兜底。箱归还后再被新票借出（再次 LENT）时，旧票重扫仍被行项状态挡住，不会把箱抢回 |
| 普通发运不动签票箱 + 移出后预约仍可兑现才允许 | 签票箱已非 AVAILABLE，原状态校验直接 409；箱单扣减后在同事务重算全局可行性，不通过整笔回滚 |
| 不因“临时可用的一组箱被选中”误拒发运 | 未签票预约不保存分配；发运校验只对“移出 N 箱后的各站容量”重新做存在性求解，选了哪些具体 AVAILABLE 箱不影响结果 |
| 可用量区分在库可用与一次普通发运上限 | `GET /api/station/availability` 在旧字段外返回 `locked_count`/`in_stock_count` 与 `max_shippable_count`（=保证全部预约可行时本站最多可移出的箱数，二分精确求解） |
| 不暴露别站客户预约 | 站点端预约列表/详情按 `allowed_stations` 与签票站过滤，无关预约 403；可用量只给数字 |
| 竞跑不越过检查、失败无半笔、重启有效 | 全量写仍走进程锁 + `BEGIN IMMEDIATE`；可行性检查在写锁内；条件 UPDATE rowcount + 部分唯一索引；预约/票/行项全部持久化，旧库自动无损迁移 boxes 的 CHECK 并给 events 补列 |

新增箱状态：

```
AVAILABLE ──签票──▶ LOCKED(保留签票站) ──整组交付──▶ LENT(客户处, station=NULL)
   ▲                   │ 取消/过期                     │ 任一站分批收回
   └───────────────────┘                               └──▶ AVAILABLE(收回站)
```

预约状态保持 `CONFIRMED`（含未签票/已签票未交付，票另见 `ticket`）→
`DELIVERED / CANCELLED / EXPIRED`；票状态
`ISSUED → DELIVERED → RETURNED`，另有 `CANCELLED / EXPIRED`。

### 借箱主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/dispatch/reservations` | 录入预约（reservation_no/customer_code/box_count/allowed_stations/latest_pickup_at），不可行返回 409 |
| GET | `/api/dispatch/reservations[?status=&customer_code=]` | 全量预约（含票与箱明细） |
| GET/POST | `/api/dispatch/reservations/{号}`、`.../cancel` | 详情 / 取消 |
| POST | `/api/dispatch/cancel-reservation`、`/expire-overdue` | body 带号取消 / 显式过期清扫 |
| GET | `/api/station/reservations`、`/api/station/reservations/{号}` | 本站可服务的预约（别站 403） |
| POST | `/api/station/reservations/{号}/ticket` | 本站签票锁箱（body 可带 `box_codes`，可空=自动选箱） |
| POST/GET | `/api/station/tickets/{票}/deliver`、`.../return` | 整组交付 / 分批收回（return 可在任意站） |
| GET | `/api/station/tickets`、`/api/station/tickets/{票}` | 本站票列表 / 票详情（含每箱还箱状态） |
| GET | `/api/station/availability` | 旧字段 + `locked_count`、`in_stock_count`、`max_shippable_count` 等 |

> 为兼容不同命名习惯，同时挂载了 `borrow-reservations`、`bookings`、
> `borrow-requests`、`loans`、`pickup-tickets`、`pickup-orders` 等路径别名，
> 请求字段也兼容 `station_codes`、`deadline`、`box_codes/boxes/scans` 等常见写法。

```bash
# 录入预约：客户 C001 要 2 箱，可去 S1/S2，最晚明天中午
curl -X POST localhost:8000/api/dispatch/reservations \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"reservation_no":"R2026112601","customer_code":"C001","box_count":2,
       "allowed_stations":["S1","S2"],
       "latest_pickup_at":"2026-11-27T12:00:00+00:00"}'

# 客户到 S1：签票并指定锁定 B1/B2（也可 {} 由系统选箱）
curl -X POST localhost:8000/api/station/reservations/R2026112601/ticket \
  -H "X-Station-Code: S1" -H "Content-Type: application/json" \
  -d '{"box_codes":["B1","B2"]}'

# 整组扫描交付（少扫/错箱/错站均 4xx 且不出库）
curl -X POST localhost:8000/api/station/tickets/PT-xxxx/deliver \
  -H "X-Station-Code: S1" -H "Content-Type: application/json" \
  -d '{"scans":[{"box_code":"B1"},{"box_code":"B2"}]}'

# 客户在 S2 先还 B1（任一站可收，入 S2 库存），日后可再还 B2
curl -X POST localhost:8000/api/station/tickets/PT-xxxx/return \
  -H "X-Station-Code: S2" -H "Content-Type: application/json" \
  -d '{"box_codes":["B1"]}'
```

## 目录结构

```
app/
  database.py    # SQLite 连接、schema（含借箱新表/索引）、旧库无损迁移、进程锁 + BEGIN IMMEDIATE 事务
  feasibility.py # 多预约×允许站点的“同时可兑现”精确求解与最大可移箱量
  schemas.py     # Pydantic 请求/响应模型与宽容字段提取
  errors.py      # 带 HTTP 状态码的业务错误
  deps.py        # 站点/调度鉴权依赖
  services.py    # 全部业务事务与状态机（交接 + 借箱预约/票/借还）
  routers.py     # 站点端 / 调度端路由（含常见命名别名）
  main.py        # 应用工厂与入口
tests/          # 40 个 pytest 用例（含借箱全局可行性、真实线程竞争与重启持久化）
scripts/        # 冒烟脚本与跨重启检查脚本
```

## 运行

依赖已安装在仓库内的 `.pydeps/`（系统 Python 无 pip/venv 组件，故用 `pip --target`）：

```bash
export PYTHONPATH="$PWD/.pydeps:$PWD"
uvicorn app.main:app --reload                       # 默认 DB: ./data/handover.db
DB_PATH=/srv/data/handover.db DISPATCH_TOKEN=xxx uvicorn app.main:app
```

交互式文档：`http://127.0.0.1:8000/docs`

鉴权头：

- 站点端：`X-Station-Code: S1`
- 调度端：`X-Dispatch-Token: dispatch-secret`（可用环境变量 `DISPATCH_TOKEN` 覆盖）

## 主要接口

### 调度端（`/api/dispatch`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/stations` / `/boxes` | 登记站点、登记新箱（入站即可用） |
| GET | `/stations` / `/boxes` / `/manifests` | 全量查询（boxes 支持 `?state=`） |
| GET | `/manifests/{id}` | 箱单详情（行项 + 隔离记录） |
| GET | `/quarantine` | 全部隔离记录（支持 `?status=QUARANTINED`） |
| POST | `/confirm-return` | 确认缺箱实物退回发送站（body 含 `reason`） |
| POST | `/confirm-cross` | 隔离箱跨单确认释放（须指明来源箱单与 `reason`） |
| GET | `/events` | 全量审计/更正流水 |
| GET | `/availability/{station}` | 查任意站可用箱数 |

### 站点端（`/api/station`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/manifests` | 发送站制单发运（箱号+封签编号），发出即扣库存 |
| GET | `/manifests` / `/manifests/{id}` | 只返回与本站有关的箱单 |
| POST | `/manifests/{id}/opening` | 接收站**首次开封**扫描结果（仅一次） |
| POST | `/manifests/{id}/supplement` | 缺箱补扫入库 |
| GET | `/availability` | 本站当前可用箱数与箱号 |
| GET | `/quarantine` | 本站隔离记录 |
| GET | `/events` | 本站相关的交接、差异与更正理由流水 |

## 典型流程

```bash
# 1. 发运（S1 -> S2，两只箱）
curl -X POST localhost:8000/api/station/manifests -H "X-Station-Code: S1" \
  -H "Content-Type: application/json" -d '{
    "from_station":"S1","to_station":"S2",
    "boxes":[{"box_code":"B1","seal_no":"SL1"},{"box_code":"B2","seal_no":"SL2"}]}'

# 2. 开封：只收到 B1，并扫到箱单外的 B9 -> B2 缺箱、B9 隔离
curl -X POST localhost:8000/api/station/manifests/MF-xxx/opening \
  -H "X-Station-Code: S2" -H "Content-Type: application/json" \
  -d '{"scans":[{"box_code":"B1"},{"box_code":"B9"}]}'

# 3a. 补扫缺箱
curl -X POST localhost:8000/api/station/manifests/MF-xxx/supplement \
  -H "X-Station-Code: S2" -H "Content-Type: application/json" \
  -d '{"scans":[{"box_code":"B2"}],"note":"隔日在车尾找到"}'

# 3b. 或调度确认退回发送站
curl -X POST localhost:8000/api/dispatch/confirm-return \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"manifest_id":"MF-xxx","box_code":"B2","reason":"司机作证已退回S1"}'

# 4. 隔离箱跨单确认（B9 实为另一张箱单 MF-yyy 的缺箱时才能释放）
curl -X POST localhost:8000/api/dispatch/confirm-cross \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"quarantine_id":1,"source_manifest_id":"MF-yyy","reason":"监控核实错发"}'
```

## 测试

```bash
PYTHONPATH="$PWD/.pydeps:$PWD" python3 -m pytest -q          # 40 passed
python3 -I scripts/smoke.py            # 需先启动 uvicorn（端口 8777）
python3 -I scripts/restart_check.py    # 真实进程重启 + DB 不变量检查
```

覆盖范围：正常交接、重复开封拒绝、幂等重放、缺箱补扫、调度退回、
箱单外隔离（含别站可用箱不被冲账、未知箱号无法释放）、跨单确认、
线程级竞争（补扫 vs 调度退回、双补扫、双发运，均保证一箱一处可用）、
站点数据隔离、重启后未结差异继续处理。

## 设计说明

- **并发控制**：单连接 + 进程内 `RLock` 串行化写事务，`BEGIN IMMEDIATE`
  立即取 SQLite 写锁；条件 UPDATE 的 `rowcount` 检查兜底，即使未来改为
  多进程部署（只需把锁换成队列/独立写者）状态机仍然安全。
- **隔离与账面分离**：`quarantine_records` 是纯实物台账，箱的权威状态只由
  状态机修改，从结构上杜绝“扫描冲账”。
- **审计流水**：`correction_events` 记录发运、实收、缺箱、补扫、隔离、
  调度退回与跨单确认，调度更正必须带理由，事件按站可见。
- 不含运输调度、账费或外部扫码设备集成，符合约定范围。
