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

## 目录结构

```
app/
  database.py   # SQLite 连接、schema、进程锁 + BEGIN IMMEDIATE 事务
  schemas.py    # Pydantic 请求/响应模型
  errors.py     # 带 HTTP 状态码的业务错误
  deps.py       # 站点/调度鉴权依赖
  services.py   # 全部业务事务与状态机
  routers.py    # 站点端 / 调度端路由
  main.py       # 应用工厂与入口
tests/          # 17 个 pytest 用例（含真实线程竞争与重启持久化）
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
PYTHONPATH="$PWD/.pydeps:$PWD" python3 -m pytest -q          # 17 passed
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
