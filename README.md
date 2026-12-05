# 自行车整车产地与再生材料比例声明 + 保修结算后端

合作品牌向多家小厂领取零件装成整车。本服务让经销商按**实装批**索取每辆车的
产地声明与再生材料比例声明，并在供方撤回证据时判断哪些车仍可发证。

在此之上新增了**保修结算**子系统：合作经销商代做自行车保修后，财务按
「旧件供应商 + 新件实际安装的 UTC 月份」登记万分比分担比例与当月责任上限，
对索赔做整数分分摊；按付款方（零件供应商 / 品牌）和维修月份签发结算单，
用本地成功/失败回执模拟收付款，支持更正、撤销、迟报的跨期连带重分摊、
差额冲回、业务编号幂等与重启续对账。

仅依赖 Python 3.11 标准库（`http.server` + `sqlite3`），可本地直接复跑。

## 快速开始

```bash
# 1. 启动服务(声明 + 保修结算共用同一进程/数据库)
python3 -m bike_cert.http_app --port 8080 --db /tmp/bike.db

# 2. 另开终端, 跑声明链路端到端演示(录入->发证->撤回->换件->查询)
python3 -I scripts/demo.py --port 8080

# 3. 保修结算全链路演示(默认自动在临时库内启动后端, 一条命令复跑)
python3 -I scripts/demo_warranty.py
# 也可对已启动的服务跑: python3 -I scripts/demo_warranty.py --base-url http://127.0.0.1:8080

# 4. 规则测试: 声明 41 项 + 保修结算 100 项(真实 HTTP + 并发 + 重启)
python3 -I tests/test_rules.py
python3 -I tests/test_warranty.py
```

## 领域规则与实现对应

| 题目要求 | 实现方式 |
| --- | --- |
| 零件批有实物数量、单位质量、再生质量下限 | `POST /batches`，按实物数量自动生成序列号；声明再生质量低于批次下限拒签 |
| 同一实物送修拆下可再用于另一辆，报废不可再用 | `install_events` 事件流；拆下后序列号回 `in_stock`；`scrap` 后安装报 409 |
| 款型规定部位，个别部位允许合装件 | `model_positions.allows_combined`；非合装部位已有在装件时拒绝第二件 |
| 整车再生比例按在车零件质量加权 | `evaluate_bike`：`Σ每件再生质量 / Σ单位质量`，缺证件分母保留、分子按零 |
| 供方只能对自己的批、指定数量和有效期签发 | 声明校验供方归属、`qty` 与序列号数量一致、有效期区间 |
| 凭据只覆盖明确列出的序列号 | `declaration_serials` 关联表，序列号不属于该批拒签 |
| 首次实际取用须落在有效期内 | 安装时 `_bind_on_first_take` 绑定当时有效声明；无有效声明则缺证 |
| 同一序列复用时沿用首次取用凭据 | 绑定后不重绑；拆下再装仍指向原 `bound_declaration_id` |
| 售后换件形成可识别新车配置，旧售时声明保留 | 售后每次拆装 `config_version+1`；证书快照带版本号永久保留 |
| 撤回可只覆盖部分序列号，同批其他件维持原声明 | `withdrawals` 按序列号记录；`evidence_for` 做序列号级失效判定 |
| 经销商按目标地区选最低比例和所需部位 | `region_policies` + `POST /certifications` 的 `target_region` |
| 证据缺失照零计并明确缺证部位 | 证书返回 `missing_positions` 与每部位 `missing_serials` |
| 需要声明的部位缺证必拒发 | 所需部位空缺/缺证进入 `refusal_reasons`，`granted=false` |
| 并发取用/拆换/发证针对同一套在车零件判定 | 进程内 RLock 串行化所有判定 + SQLite 事务 |
| 离线补报须有当时有效工单 | `event_time < recorded_at` 视为补报，校验工单归属/开放/有效期 |
| 序列号不得同时装在两辆车 | 部分唯一索引硬约束 + 补报历史区间重叠检测双保险 |

## 数据模型要点

- `serials`：实物序列号生命周期 `in_stock → installed → (in_stock)* → scrapped`，
  记录 `bound_declaration_id`（首次取用绑定的凭据）。
- `install_events`：完整安装/拆下事件流。`active=1 AND event_type='install'`
  表示当前在装；部分唯一索引 `ux_serial_active` 保证一个序列号至多一条在装记录。
- `declarations` / `declaration_serials` / `withdrawals`：声明只覆盖明确序列号，
  撤回同样按序列号粒度，不影响同批其他实物。
- `bikes.config_version`：首次发证（售出）后任何拆装都递增版本；
  `certifications` 保存发证时刻的全部判定快照（质量、比例、部位明细），不可变。

### 再生比例计算

```
total_mass    = Σ 在车零件 unit_mass
recycled_mass = Σ 有证据零件的 declaration.recycled_mass   # 缺证件按 0
ratio         = recycled_mass / total_mass
```

缺证件的质量仍计入分母（照零计），同时在 `missing_positions` 中明确列出。

## HTTP 接口

### 录入

| 方法 路径 | 说明 |
| --- | --- |
| `POST /suppliers` | 供方 |
| `POST /batches` | 零件批（自动生成实物序列号） |
| `POST /models` | 款型与部位（`allows_combined` 标记合装部位） |
| `POST /assembly-batches` | 实装批，按 `size` 生成整车 |
| `POST /dealers` | 经销商 |
| `POST /region-policies` | 地区政策（最低比例 + 所需部位声明），upsert |
| `POST /work-orders` | 工单（车辆 + 有效期） |
| `POST /work-orders/{id}/close` | 关闭工单 |

### 证据与零件流转

| 方法 路径 | 说明 |
| --- | --- |
| `POST /declarations` | 供方签发声明（明确序列号、数量、有效期、产地、再生质量） |
| `POST /withdrawals` | 按部分序列号撤回证据 |
| `POST /events` | 安装/拆下；`event_time` 早于当前即离线补报，须带有效工单 |
| `POST /serials/{serial}/scrap` | 实物报废（在装件须先拆下） |
| `POST /bikes/{id}/scrap` | 整车报废（在车件全部回库） |

### 发证与查询

| 方法 路径 | 说明 |
| --- | --- |
| `POST /certifications` | 发证请求，按地区政策或显式参数判定，返回通过/拒发及全部依据 |
| `GET /bikes/{id}` | 车辆当前在车零件（含证据状态）、配置版本、历史证书 |
| `GET /bikes/{id}/certifiability?region=...` | 不产生记录的试判定 |
| `GET /assembly-batches/{id}` | 按实装批查车辆 |
| `GET /certifications?dealer_id=...&granted=true` | 经销商发证记录查询 |
| `GET /batches/{id}/serials` | 批内实物及绑定状态 |
| `GET /batches/{id}/declarations` | 批上的声明 |

## 并发与一致性

1. 所有写操作和发证判定在同一把可重入锁内执行，读取的是锁时刻的在车零件快照，
   并发的安装/拆换不可能被发证判定读到中间态。
2. SQLite 开启 WAL 与外键；序列号在装唯一性由数据库部分唯一索引兜底，
   即使应用层检查失效也无法写入"一号两车"。
3. 离线补报额外做**历史安装区间重叠**检测：基于完整事件流计算每个序列号在
   补报时刻是否正装在其他车上，覆盖跨车补报的时间窗冲突。

## 目录结构

```
bike_cert/db.py         数据访问层 + 声明/换件/发证全部领域规则
bike_cert/warranty.py   保修结算: 索赔校验、整数分分摊、结算单、回执与对账
bike_cert/http_app.py   标准库 HTTP 服务与路由(两套子系统共用)
tests/test_rules.py      声明链路 41 项端到端规则测试(真实 HTTP + 并发)
tests/test_warranty.py   保修结算 100 项端到端测试(校验/分摊/单据/回执/并发/重启)
scripts/demo.py          声明链路可复跑全链路演示
scripts/demo_warranty.py 保修结算可复跑全链路演示(可自启后端或连已有服务)
```

---

# 保修结算（Warranty Settlement）

## 业务链路与规则对应

| 题目要求 | 实现方式 / 接口 |
| --- | --- |
| 索赔 = 一张已关工单 + 一家经销商 + 一次有实装记录的换件 | `POST /warranty/claims`；校验工单存在且 `closed`、经销商存在 |
| 旧件拆下与不同序列新件装上在工单所指车辆同一部位 | 两条 `install_events` 分别为 `uninstall`/`install`；校验同 `bike_id`、同 `position`、`serial` 不同 |
| 两条记录均归属该工单、实际时间在有效期内、拆不晚于装 | 校验两事件 `work_order_id` 均等于索赔工单；时间落在 `valid_from..valid_until`；`old.event_time <= new.event_time`；旧件同部位有更早实装记录 |
| 每条记录只可用于一笔索赔 | `warranty_claims.old_event_id/new_event_id` 各有 `UNIQUE`（含已撤销索赔），重复提交 409 `event_already_used` |
| 财务核准非负整数分，之后可改金额或撤销 | `POST /warranty/claims/{id}/approve`（生成 rev1）；`/correct` 必须带 `base_revision` 且等于当前修订，否则 409 `revision_conflict`；`/revoke` 置 `revoked` 并追加 revoke 修订 |
| 撤销后原记录可查、凭证仍归原索赔 | 索赔、全部修订、两条事件永久保留；撤销索赔仍占用事件唯一约束 |
| 无效请求不改变索赔或应付金额 | 所有校验在写事务内先于插入；失败 `rollback`，错误返回 4xx |
| 按供应商+月份登记整数万分比与当月上限，首笔核准后锁定 | `POST /warranty/group-rules`（`ratio_bp` 0..10000，`cap_cents` ≥0）；首笔核准自动 `locked=1`，锁定后再改 409 `group_locked` |
| 分组 = 旧件供应商 × 新件实际安装时间的 UTC 月份 | 旧件序列号→批次→`supplier_id`；月份由新安装事件时间归一到 UTC `YYYY-MM`（带时区输入先换算，如 `+08:00` 月初边界归上月） |
| 组内按安装时间、安装记录编号升序分配额度 | `allocate_group` 与查询统一 `ORDER BY new_install_time, new_event_id` |
| 供应商承担 `floor(金额×ratio_bp/10000)`，最多用剩余额度，品牌担余额 | 纯整数运算 `(amount*bp)//10000` 后 `min(名义, 剩余额度)`；`brand = amount - supplier`；轨迹逐笔落 `basis_json` |
| 迟报/更正/撤销按原维修月生效并连带调整后续分摊 | 每次出单/核对都按当前在效索赔集做全量确定性重算，额度顺序分配天然产生 cascade |
| 按付款方+维修月出单，逐笔列当前应承担与已成功入账之差，标收款经销商 | `POST /warranty/statements`；行 `amount_cents = 当前份额 - Σ成功回执有符号入账`；`dealer_id/dealer_name` 冻结在单行 |
| 负数为应冲回，只对非零差额出单 | 差额保留符号；`delta==0` 跳过；无任何非零行时 409 `no_settlement_diff`，不建空单 |
| 每付款方每月至多一张待确认单，金额依据签发即固定 | 部分唯一索引 `ux_ws_open` + 应用层 409 `statement_in_progress`；行上冻结修订号/核准金额/份额/入账前额/完整分摊依据 |
| 每行一项成功/失败回执结案；成功按原单行入账，失败释放 | `POST /warranty/statement-lines/{line_id}/receipts`；成功写 `warranty_postings`（金额=原单行有符号额，负数即冲回）；失败不写账；全部行结案自动置单 `closed` |
| 待整单结案后可再次出单；期间可录入迟报与更正 | 开放单只阻塞签发；录入/核准/更正/撤销随时可写，影响下一张单的差额 |
| 签发/回执业务编号去重，原样重送返回原结果，同号异内容拒绝 | `warranty_idempotency(scope,business_id)` 存请求哈希与原响应；同哈希回放原响应，异哈希 409 `idempotency_conflict`；回执号/行唯一索引兜底 |
| 并发结果对应完整业务状态、重启可继续对账 | 同一把 RLock 串行化 + 单事务 + SQLite 唯一索引；全部状态落 WAL 库；`tests/test_warranty.py` G/H 节验证并发与重启 |

## 保修 HTTP 接口

所有金额字段均为**整数分**（`amount_cents` / `cap_cents` / `line.amount_cents` 等）；
比例字段 `ratio_bp` 为整数万分比（5000 = 50%，300 = 3%）；月份为 UTC `YYYY-MM`。

### 录入与主数据（复用既有接口准备凭证）

| 方法 路径 | 说明 |
| --- | --- |
| `POST /suppliers` `/batches` `/models` `/assembly-batches` `/dealers` | 建供应商、零件批（自动序列号）、款型部位、整车、经销商 |
| `POST /work-orders` | 建工单（`bike_id` + `valid_from/valid_until`） |
| `POST /events` | 上报旧件 `uninstall` 与新件 `install`，两条都带 `work_order_id` 与实际 `event_time` |
| `POST /work-orders/{id}/close` | 关单（索赔前提） |
| `GET /work-orders/{id}` | 工单详情 |
| `GET /work-orders/{id}/events` | **工单下全部拆装记录（含事件编号 `id`、时间、序列号、类型）**，索赔录入据此引用 `old_event_id/new_event_id` |

> 造数提示：先把旧件以一条更早的 install 记录装到该车同部位（可带同一工单、
> 时间取工单有效期内的早些时候），再依次报「拆下（晚于该安装）」「新件装上」，
> 最后关单。非补报（时间=当前）但带 `work_order_id` 的事件也会保存归属，
> 索赔层会独立复核时间是否在工单有效期内。

### 分组条件

| 方法 路径 | 说明 |
| --- | --- |
| `POST /warranty/group-rules` | 登记/修改 `{supplier_id, month, ratio_bp, cap_cents}`；组已锁定后 409 |
| `GET /warranty/group-rules?month=2026-11` | 条件列表（含 `locked/locked_at`、供应商名） |

### 索赔

| 方法 路径 | 说明 |
| --- | --- |
| `POST /warranty/claims` | 录入索赔 `{business_id?, work_order_id, dealer_id, old_event_id, new_event_id}`；返回待核准索赔（`status=submitted`） |
| `POST /warranty/claims/{id}/approve` | 财务核准 `{amount_cents, business_id?}`；生成 rev1 并锁定分组 |
| `POST /warranty/claims/{id}/correct` | 更正 `{amount_cents, base_revision, business_id?}`；`base_revision` 必须是当前修订 |
| `POST /warranty/claims/{id}/revoke` | 撤销 `{base_revision?, business_id?, note?}`；原记录保留 |
| `GET /warranty/claims?month=&supplier_id=&dealer_id=&status=` | 索赔列表（含当前金额） |
| `GET /warranty/claims/{id}` | 索赔详情：两条事件、全部修订、当前分摊轨迹、各付款方入账与在途行 |

### 结算单与回执

| 方法 路径 | 说明 |
| --- | --- |
| `POST /warranty/statements` | 签发 `{business_id, payer_type: "supplier"|"brand", payer_id(供应商id 或省略=BRAND), month}`；返回冻结单（含 lines/basis/snapshot） |
| `GET /warranty/statements?month=&payer_type=&payer_id=&status=` | 单据列表（含 `receipted_lines` 进度） |
| `GET /warranty/statements/{id}` | 单据详情：逐行冻结金额、依据快照、回执 |
| `POST /warranty/statement-lines/{line_id}/receipts` | 回执 `{business_id, result: "success"|"failed", note?}`；每行仅一次 |
| `GET /warranty/reconciliation?month=2026-11` | **财务核对主视图**：每个付款方的 `current_bear_cents / posted_cents / in_transit_cents / current_minus_posted_cents` 与逐索赔当前份额、入账、在途行、待差 |

### 一轮完整 curl 演练

```bash
# 服务: python3 -m bike_cert.http_app --port 8080 --db /tmp/w.db
B=http://127.0.0.1:8080

# 1) 主数据(省略建批/装车的细节, 见 scripts/demo_warranty.py)
curl -s $B/warranty/group-rules -H 'Content-Type: application/json' -d '{
  "supplier_id":"<供应商id>","month":"2026-11","ratio_bp":5000,"cap_cents":100000}'

# 2) 录入并核准(事件 id 来自 GET /work-orders/<wo>/events)
curl -s $B/warranty/claims -H 'Content-Type: application/json' -d '{
  "business_id":"CLM-1","work_order_id":"<wo>","dealer_id":"<dealer>",
  "old_event_id":"<uninstall事件id>","new_event_id":"<install事件id>}'
curl -s $B/warranty/claims/<claim_id>/approve -H 'Content-Type: application/json' \
  -d '{"amount_cents":10000,"business_id":"APR-1"}'

# 3) 核对 -> 出单(供应商与品牌各一张)
curl -s "$B/warranty/reconciliation?month=2026-11"
curl -s $B/warranty/statements -H 'Content-Type: application/json' -d '{
  "business_id":"ISS-SUP-11","payer_type":"supplier",
  "payer_id":"<供应商id>","month":"2026-11"}'
curl -s $B/warranty/statements -H 'Content-Type: application/json' -d '{
  "business_id":"ISS-BRD-11","payer_type":"brand","month":"2026-11"}'

# 4) 逐行回执(成功入账 / 失败释放); 取返回单里的 line id
curl -s $B/warranty/statement-lines/<line_id>/receipts \
  -H 'Content-Type: application/json' \
  -d '{"business_id":"RCP-1","result":"success"}'

# 5) 更正(带当前修订)后再次出单, 负差额行会自动成为冲回
curl -s $B/warranty/claims/<claim_id>/correct -H 'Content-Type: application/json' \
  -d '{"amount_cents":9000,"base_revision":1,"business_id":"COR-1"}'
curl -s $B/warranty/statements -H 'Content-Type: application/json' -d '{
  "business_id":"ISS-SUP-11-R2","payer_type":"supplier",
  "payer_id":"<供应商id>","month":"2026-11"}'
```

## 结算口径与并发/持久化

- **分摊纯函数** `bike_cert/warranty.py::allocate_group`：同一输入（有序索赔金额、
  `ratio_bp`、`cap_cents`）永远得到同一结果；出单快照与核对视图都基于它，
  因此更正/撤销/迟报后的「连带调整」可重复、可审计（每行 `basis_json` 记录
  名义份额、额度前后余额、是否封顶、顺序号）。
- **入账总账** `warranty_postings` 只由成功回执写入，金额等于签发时冻结的
  行金额（有符号）；失败回执只关闭行。结算单差额始终对「当前份额 − 成功入账
  净额」计算，所以失败释放的金额会在结案后的下一张单自然重现，成功的负行
  则完成冲回。
- **幂等**：签发/回执（以及索赔提交/核准/更正/撤销，均支持可选 `business_id`）
  在 `warranty_idempotency` 中按 `(scope, business_id)` 去重；重放返回首次
  响应的原样 JSON，同号异载荷返回 409。
- **并发**：保修写操作与既有声明链路共用 `Store.lock`（可重入 RLock），
  每个动作一个 SQLite 事务；`ux_ws_open`（每付款方月一张开放单）、
  `warranty_receipts.line_id UNIQUE`、索赔事件双唯一索引、幂等主键在数据库层
  兜底。`tests/test_warranty.py` G 节用 5/5/4/2 线程并发验证签发恰一成功、
  回执恰一结案、同基更正恰一落地、同一换件链恰一索赔。
- **重启**：所有表在同一 SQLite 文件中（WAL）。测试 H 节关闭服务后以同一
  `--db` 重建 `build_server`，校验索赔修订、单据回执、幂等重放、核对汇总
  完全一致，并在重启后继续录入/核准/出单/回执。

## 复跑与自测

```bash
python3 -I tests/test_warranty.py   # 100 项, 退出码 0 即全绿
python3 -I scripts/demo_warranty.py  # 34 项演示断言, 含重启续对账
python3 -I tests/test_rules.py      # 原声明链路 41 项不回归
```

