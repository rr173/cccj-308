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

## 客户周转箱占用费月结（新增，不接支付）

调度按客户结算周转箱占用费。计费**只读**既有借还记录
（`ticket_boxes` / `pickup_tickets` / `customer_reservations`），
不修改借还票、不把计费时间写回库存。实现集中在 `app/billing.py`。

### 计费口径

| 需求 | 实现方式 |
| --- | --- |
| 按原取箱票上的每只箱计费 | 以 `ticket_boxes` 的 `(ticket_id, box_code)` 为计费单元；明细带预约号、票号、箱号 |
| 从实际交付到实际收回，全按 UTC | 交付取 `delivered_at`，归还取更正后的实际归还时间或 `returned_at`，均转 UTC |
| 自然日只要存在非零占用就计 1 个箱日 | `_dates_in_interval` 取 `[start, end)` 覆盖的 UTC 日期 |
| 正好零点还箱不计还箱当天 | 右开区间：`end` 为午夜时，`end - 1µs` 落在前一天 |
| 未归还的箱算到服务月结束 | 无归还时间时占用截止到月末（`period_end` 为右开） |
| 分批还箱按各箱自己的实收时间 | 每箱独立计算，互不牵连 |
| 每客户每服务月前 10 个箱日免费，其余每个 200 分 | 同一服务月内所有箱日按（占用日期、取箱票号、箱号）排序，前 10 个免费 |
| 明细能看出哪笔借用、哪个箱、减免如何算 | 每行返回 `occupied_dates` / `free_dates` / `paid_dates`、`box_days`/`free_days`/`billable_days`、`gross`/`discount`/`amount` 分 |

每个服务月独立给 10 天免费；跨月连续的借用分别落在各自服务月内计算。

### 计费更正

站点晚录入还箱时，调度可对**已收回票内单箱**登记计费更正：

- 必填 `correction_no`、`actual_returned_at`、`reason`；
- `actual_returned_at` 不得早于交付、不得晚于系统记录的实收时间；
- 新的更正把同票同箱的旧更正标记为已取代（`superseded_by_id`），
  保留审计轨迹；**不修改原借还记录、不改变库存**；
- 更正会重算受影响的**整个服务月**（免费箱日因此重新分配），
  不会只调这一只箱；
- 未关账月份按更正后的用量直接出账；
- 已关账月份：原账单 `billing_bills` / `billing_bill_lines` **一字不改**，
  差额写入 `billing_adjustments`，挂到该客户**最早尚未关账**的月份；
  每条差额记录原服务月、原票、原箱、所对应的原账单 `original_bill_id`，
  以及 `previous_amount_cents` / `new_amount_cents` / `delta_cents`；
- 同一服务月多次更正：只保留“此前已入账金额以来的净差”（同一待入账行
  被就地更新），允许总额为负；若最终回到原值则清除待入账差额。

### 关账

- 每个客户从首次借出月份起**按月依次**关账，不能跳月或倒序；
- 只能关闭**已结束**的月份（`period_end <= now`）；当月不可关；
- 关账在同一 `BEGIN IMMEDIATE` 事务内同时确认该月原始费用与挂在该月的
  全部历史差额（差额行转为 `ISSUED` 并绑定本次账单）；
- 重复关账直接返回原账单（`repeated: true`），不产生第二张；
- 更正与关账竞跑：两者共用进程写锁，必然完整落在关账前（账单按更正后
  用量出账）或关账后（差额整笔挂下一未关账月），不会遗漏或重复收取；
- 更正编号重试幂等（回放首次结果）；未入账更正持久化在 SQLite，
  重启后可继续关账处理。

### 月结接口（调度端，`X-Dispatch-Token`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/dispatch/billing/pending` | 各客户待结概览（下次关账月、待入账差额） |
| GET | `/api/dispatch/billing/pending/{customer}?service_month=YYYY-MM` | 某月待结明细：逐箱箱日/免费/收费、免费策略、待入账差额、项目总额 |
| POST | `/api/dispatch/billing/corrections` | 登记计费更正（body：`correction_no`/`ticket_id`/`box_code`/`actual_returned_at`/`reason`） |
| GET | `/api/dispatch/billing/corrections[?customer_code=&ticket_id=]` | 更正列表（含是否已被取代） |
| POST | `/api/dispatch/billing/close` | 关账（body：`customer_code`/`service_month`；亦支持路径式 `/close/{customer}`） |
| GET | `/api/dispatch/billing/bills[?customer_code=&service_month=]` | 已出账单列表 |
| GET | `/api/dispatch/billing/bills/{bill_id}` | 账单详情（原始行项 + 历史差额及其原账单） |

```bash
# 0. 待结概览：谁该关哪个月、有没有挂账差额
curl "localhost:8000/api/dispatch/billing/pending" -H "X-Dispatch-Token: dispatch-secret"

# 1. 看待结明细（默认最早未关账月）
curl "localhost:8000/api/dispatch/billing/pending/C001" \
  -H "X-Dispatch-Token: dispatch-secret"

# 2. 晚录入的还箱更正：实际是 10-05 16:00 还的
curl -X POST localhost:8000/api/dispatch/billing/corrections \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"correction_no":"COR-001","ticket_id":"PT-xxxx","box_code":"B1",
       "actual_returned_at":"2026-10-05T16:00:00+00:00","reason":"晚录入还箱"}'

# 3. 关账（只能关已结束的月份，且按客户月份顺序）
curl -X POST localhost:8000/api/dispatch/billing/close \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"customer_code":"C001","service_month":"2026-10"}'

# 4. 查已出账单
curl "localhost:8000/api/dispatch/billing/bills?customer_code=C001" \
  -H "X-Dispatch-Token: dispatch-secret"
```

### 新增表

`billing_corrections`（更正，含取代链）、`billing_bills`（账单头）、
`billing_bill_lines`（原始逐箱明细）、`billing_adjustments`（历史差额，
`PENDING → ISSUED`）。均为 `CREATE TABLE IF NOT EXISTS`，旧库打开时自动补建，
不影响原有表与接口行为。

## 周转箱维修停用工单（新增）

物流站发现一批周转箱存在质量问题时，调度按**工单号**登记已登记箱号与原因，
立即停用这些箱，同时查询受影响、需要改约的客户预约。**停用跟着箱走**，且登记
不会因为“会保住某预约”而被拒绝。

### 规则与实现映射

| 需求 | 实现方式 |
| --- | --- |
| 调度按工单号提交箱号和原因 | `POST /api/dispatch/repair-orders`（body：`work_order_no`/`box_codes`/`reason`）；工单号业务唯一，同号重复提交幂等回放 |
| 在库、锁票、在途、待查、已借出的箱都能停用 | `boxes.state` 增加 `DISABLED`；`_disable_box` 对 `AVAILABLE/LOCKED/IN_TRANSIT/MISSING/LENT` 全部可迁移，保留原站供日后验收 |
| 不能为了保住预约而拒绝停用 | 登记停用**不做任何可行性校验**，先停用再处理预约 |
| 停用箱不计入可用量，不能签票/交付/普通发运 | 供给只统计 `AVAILABLE`；签票、交付、制单都有状态条件 UPDATE，`DISABLED` 直接被挡（409） |
| 原发运实收/差异照常记实物去向，不把停用当丢箱 | 开封/补扫/调度退回/跨单确认遇到 `DISABLED` 时**只登记行项与实物到站站**，箱保持停用 |
| 原借箱票归还照常记实物去向，不当作提前归还 | 还箱遇到 `DISABLED` 时行项记 `RETURNED`、记录回收站，箱仍停用，验收后才可用 |
| 只有实物确认在站、未锁票/借出才能按工单+箱号验收 | `POST /api/station/repair-orders/accept`；`LOCKED/LENT` 一律 409；`DISABLED` 还须目标站是登记站/到站实收站/跨单释放站 |
| 隔离扫描本身不能作为确认在站的依据 | 到站判定只看箱单 `RECEIVED` 与跨单 `RELEASED`，隔离中的 `QUARANTINED` 扫描不计 |
| 同一箱可涉及多张工单，清一张不放行其他 | `repair_work_order_boxes` 每箱每工单一条未验收标记；仅当该箱**全部**未验收标记清空才恢复可用 |
| 所有工单都已验收的在站箱才重新可用 | 逐箱解锁后若 `_active_disable_markers` 为空且箱为 `DISABLED`，`DISABLED → AVAILABLE` 到验收站 |
| 未交付取箱票含停用箱就整票作废、解除同票其他箱锁定 | `_void_ticket`：原票置 `CANCELLED` 并保留记录，非停用箱 `LOCKED → AVAILABLE`，停用箱保持停用；写 `pickup_ticket_voidings` |
| 不涉及停用箱的有效票保持不变 | 仅对含停用箱的 `ISSUED` 票执行作废 |
| 对仍有效、无有效票的已确认预约按（首次确认时间，预约号升序）保留 | `_rebook_competing_reservations`：按 `confirmed_at`/`reservation_no` 升序逐个做全局可行性，可行保留，否则标记待改约 |
| 待改约预约不再占用可用量 | 待改约标记的预约被 `_unsigned_demands` 排除，且不能签票 |
| 调度可在原期限内恢复待改约，但不能挤掉其他确认预约 | `POST /api/dispatch/reservations/{号}/rebook`：与所有保留中预约重做可行性，不通过 409；过期/取消/已交付不可恢复 |
| 恢复供给不自动恢复预约、不复活旧票 | 验收只恢复箱可用；预约仍需显式恢复与重新签票；旧票 `CANCELLED` 不回滚 |
| 失票后保留原票记录，可重新签票但必须用新票号 | 移除 `pickup_tickets.reservation_id` 的列级 UNIQUE（旧库自动重建表），改由“有效票”部分唯一索引约束；`issue_ticket` 每次生成新票号 |
| 不能凭旧票或只报预约号代替新票交付 | 交付若只报预约号且该预约有作废票记录 -> 409；旧票状态 `CANCELLED` 不能交付 |
| 调度看全局，站点只看与本站有关的箱/工单/票 | 站点工单列表与详情按登记站/到站站/验收站过滤；`box_trace` 无关联返回 403；受影响预约再按 `allowed_stations`/签票站过滤 |
| 工单/验收重试不重复生效 | 工单号 `UNIQUE` + `INSERT OR IGNORE`；已验收标记重复提交回放 `repeated:true` |
| 停用/签票/交付/到站竞跑结果与某个串行顺序一致 | 全量写走进程锁 + `BEGIN IMMEDIATE`，状态迁移用条件 UPDATE 校验 `rowcount` |
| 重启不丢仍生效的停用或重新启用已作废票 | 停用标记/作废票/待改约标记全部持久化；旧票 `CANCELLED` 不会被过期清扫或重启复活 |
| 沿用现有数据库与接口，不改真实借还与已出账单 | 新增表 `CREATE TABLE IF NOT EXISTS` 自动补建；计费只读逻辑未改 |

箱状态新增：

```
AVAILABLE / LOCKED / IN_TRANSIT / MISSING / LENT
        └──────────── 登记维修停用 ────────────▶ DISABLED（保留原站）
                                    验收（实物在站且全部工单通过）──▶ AVAILABLE(验收站)
```

### 维修停用主要接口

| 方法 | 路径 | 身份 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/dispatch/repair-orders` | 调度 | 按工单号登记停用箱与原因（别名 `repair-work-orders`、`maintenance-orders`） |
| GET | `/api/dispatch/repair-orders[?box_code=&status=&station_code=]` | 调度 | 工单列表（含逐箱验收状态与受影响预约） |
| GET | `/api/dispatch/repair-orders/{工单号或id}` | 调度 | 工单详情 |
| GET | `/api/dispatch/boxes/{箱号}/trace` | 调度 | 单箱当前去向 + 尚待验收工单 + 受影响的预约 + 可验收站点 |
| POST | `/api/station/repair-orders/accept` | 站点 | 按工单号+箱号登记验收合格（body：`work_order_no`/`box_code`） |
| GET | `/api/station/repair-orders[?box_code=&status=]` | 站点 | 与本站有关的工单（箱/预约按站过滤） |
| GET | `/api/station/boxes/{箱号}/trace` | 站点 | 与本站有关的箱去向；无关返回 403 |
| POST | `/api/dispatch/reservations/{号}/rebook` | 调度 | 在原期限内恢复待改约预约（不可挤掉其他确认预约） |

```bash
# 1. 调度登记停用工单：B1 B2 有质量问题
curl -X POST localhost:8000/api/dispatch/repair-orders \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"work_order_no":"WO-20261127-01","box_codes":["B1","B2"],"reason":"箱体开裂"}'

# 2. 查某只箱当前去向、待验收工单与受影响预约
curl localhost:8000/api/dispatch/boxes/B1/trace -H "X-Dispatch-Token: dispatch-secret"

# 3. 实物已确认在 S1，按工单+箱号验收合格
curl -X POST localhost:8000/api/station/repair-orders/accept \
  -H "X-Station-Code: S1" -H "Content-Type: application/json" \
  -d '{"work_order_no":"WO-20261127-01","box_code":"B1"}'

# 4. 调度在原期限内恢复被标“待改约”的预约（须不挤掉其他确认预约）
curl -X POST localhost:8000/api/dispatch/reservations/R2026112701/rebook \
  -H "X-Dispatch-Token: dispatch-secret" -H "Content-Type: application/json" \
  -d '{"reason":"替换箱已就位"}'
```

### 新增表

`repair_work_orders`（工单头，`active` 表示仍生效）、
`repair_work_order_boxes`（工单×箱的停用/验收标记，逐箱 `released_at`）、
`pickup_ticket_voidings`（因停用整票作废的原票记录，保留旧票）、
`reservation_rebook_flags`（待改约标记，历史保留、生效唯一）、
`repair_work_order_impacts`（工单“本次受影响预约”关联，供按箱/按工单查询）。
均为 `CREATE TABLE IF NOT EXISTS`；`correction_events` 增补 `work_order_id` 列。

## 目录结构

```
app/
  database.py    # SQLite 连接、schema（含借箱/维修停用/月结表）、旧库无损迁移、进程锁 + BEGIN IMMEDIATE 事务
  feasibility.py # 多预约×允许站点的“同时可兑现”精确求解与最大可移箱量
  repair.py      # 维修停用工单：登记停用、逐箱验收、整票作废、待改约保留与恢复
  billing.py     # 占用费箱日/免费额度、计费更正、历史差额与顺序关账
  schemas.py     # Pydantic 请求/响应模型与宽容字段提取
  errors.py      # 带 HTTP 状态码的业务错误
  deps.py        # 站点/调度鉴权依赖
  services.py    # 全部业务事务与状态机（交接 + 借箱预约/票/借还，含停用箱实物去向特判）
  routers.py     # 站点端 / 调度端路由（含常见命名别名、维修停用与月结接口）
  main.py        # 应用工厂与入口
tests/          # pytest 用例（交接、借箱、月结、维修停用、竞争与重启）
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
PYTHONPATH="$PWD/.pydeps:$PWD" python3 -m pytest -q          # 78 passed
python3 -I scripts/smoke.py            # 需先启动 uvicorn（端口 8777）
python3 -I scripts/restart_check.py    # 真实进程重启 + DB 不变量检查
```

覆盖范围：正常交接、重复开封拒绝、幂等重放、缺箱补扫、调度退回、
箱单外隔离（含别站可用箱不被冲账、未知箱号无法释放）、跨单确认、
线程级竞争（补扫 vs 调度退回、双补扫、双发运，均保证一箱一处可用）、
站点数据隔离、重启后未结差异继续处理；月结计费覆盖箱日/零点/
未还/分批口径、免费额度排序与重分配、更正校验与取代、已关账差额挂账与
净差、顺序关账/重复关账、更正与关账线程竞跑、重启后未入账更正继续处理。

## 设计说明

- **并发控制**：单连接 + 进程内 `RLock` 串行化写事务，`BEGIN IMMEDIATE`
  立即取 SQLite 写锁；条件 UPDATE 的 `rowcount` 检查兜底，即使未来改为
  多进程部署（只需把锁换成队列/独立写者）状态机仍然安全。
- **隔离与账面分离**：`quarantine_records` 是纯实物台账，箱的权威状态只由
  状态机修改，从结构上杜绝“扫描冲账”。
- **审计流水**：`correction_events` 记录发运、实收、缺箱、补扫、隔离、
  调度退回与跨单确认，调度更正必须带理由，事件按站可见。
- 不含运输调度、支付或外部扫码设备集成；占用费只出账，不接支付。
