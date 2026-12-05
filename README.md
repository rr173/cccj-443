# 自行车整车产地与再生材料比例声明 + 保修结算 + 备件保供预约后端

合作品牌向多家小厂领取零件装成整车。本服务让经销商按**实装批**索取每辆车的
产地声明与再生材料比例声明，并在供方撤回证据时判断哪些车仍可发证。

在此之上新增了**保修结算**子系统：合作经销商代做自行车保修后，财务按
「旧件供应商 + 新件实际安装的 UTC 月份」登记万分比分担比例与当月责任上限，
对索赔做整数分分摊；按付款方（零件供应商 / 品牌）和维修月份签发结算单，
用本地成功/失败回执模拟收付款，支持更正、撤销、迟报的跨期连带重分摊、
差额冲回、业务编号幂等与重启续对账。

再之上新增了**备件保供预约**子系统：品牌为款型登记覆盖多个非合装部位的
换件套件（每套搭配按部位列出允许批号，整车只能选用其中一套搭配、禁止
混装）；经销商确认预约时服务即验证全部未领料预约能从当前库存**同时**取齐
整套，到店后按开放工单领料并锁定实物，完工时原子完成整套拆旧装新并关单，
未完工可取消并归还库存；既有拆装/关单/报废入口在预约存续期间不能绕过承诺。

再之上新增了**安全召回**子系统：品牌发布/追加实物序列号召回后立即隔离
待检件，按安装事件流追查所有曾装用且未报废的车辆（拆下/转装也追原车），
实物检测合格只解除本召回单隔离、报废为终止处置；隔离件在安装/预约分配/
领料/完工全链路禁用；召回同事务联动撤销受影响预约（已领料整单退整套、
待领料按确认顺序贪心保留或撤销并保留原因）；车架复验引用已关工单并校验
时间/范围/在装隔离，交车放行综合所有召回单的覆盖与车上隔离件给出拦截依据；
全部写操作支持业务编号幂等、并发等价串行、重启续办。

仅依赖 Python 3.11 标准库（`http.server` + `sqlite3`），可本地直接复跑。

## 快速开始

```bash
# 1. 启动服务(声明 + 保修结算 + 备件保供预约共用同一进程/数据库)
python3 -m bike_cert.http_app --port 8080 --db /tmp/bike.db

# 2. 另开终端, 跑声明链路端到端演示(录入->发证->撤回->换件->查询)
python3 -I scripts/demo.py --port 8080

# 3. 保修结算全链路演示(默认自动在临时库内启动后端, 一条命令复跑)
python3 -I scripts/demo_warranty.py
# 也可对已启动的服务跑: python3 -I scripts/demo_warranty.py --base-url http://127.0.0.1:8080

# 4. 备件保供预约全链路演示(套件->保供承诺->领料->守卫->完工->取消->重启续办)
python3 -I scripts/demo_appointment.py
# 也可对已启动的服务跑: python3 -I scripts/demo_appointment.py --base-url http://127.0.0.1:8080

# 5. 规则测试: 声明 41 项 + 保修结算 100 项 + 备件保供 80 项 + 安全召回 139 项(真实 HTTP + 并发 + 重启)
python3 -I tests/test_rules.py
python3 -I tests/test_warranty.py
python3 -I tests/test_appointment.py
python3 -I tests/test_recall.py

# 6. 安全召回全链路演示(发布/追加/隔离/预约联动撤销/实物处置/车架复验/放行/重启)
python3 -I scripts/demo_recall.py
# 也可对已启动的服务跑: python3 -I scripts/demo_recall.py --base-url http://127.0.0.1:8080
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
bike_cert/db.py          数据访问层 + 声明/换件/发证全部领域规则(含预约/召回守卫挂载点)
bike_cert/warranty.py    保修结算: 索赔校验、整数分分摊、结算单、回执与对账
bike_cert/appointment.py 备件保供预约: 套件登记、保供可行性 CSP、领料/取消/完工与守卫
bike_cert/recall.py      安全召回: 召回单/追加追查、实物隔离处置、预约联动级联、车架复验与交车放行
bike_cert/http_app.py    标准库 HTTP 服务与路由(四套子系统共用)
tests/test_rules.py       声明链路 41 项端到端规则测试(真实 HTTP + 并发)
tests/test_warranty.py    保修结算 100 项端到端测试(校验/分摊/单据/回执/并发/重启)
tests/test_appointment.py 备件保供预约 80 项端到端测试(保供/混装/守卫/原子完工/并发/重启)
tests/test_recall.py      安全召回 139 项端到端测试(立案/追查/隔离/预约级联/复验/放行/并发/重启)
scripts/demo.py           声明链路可复跑全链路演示(需先启动服务)
scripts/demo_warranty.py  保修结算可复跑全链路演示(可自启后端或连已有服务)
scripts/demo_appointment.py 备件保供预约可复跑全链路演示(可自启后端或连已有服务)
scripts/demo_recall.py    安全召回可复跑全链路演示(可自启后端或连已有服务, 含重启续办)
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

---

# 备件保供预约（Spare-Parts Supply Appointment）

## 业务规则与实现对应

| 题目要求 | 实现方式 / 接口 |
| --- | --- |
| 品牌为款型登记换件套件；一个套件覆盖 **≥2 个非合装部位**，可有多套经批准搭配 | `POST /repair/kits`；登记时校验部位均存在于款型且 `allows_combined=false`、每套搭配部位集合完全一致、每部位给出非空允许批号 |
| 每套搭配为各部位分别列出允许的零件批号，每个部位换一件 | `repair_kit_combos(kit_id, combo_no, position, allowed_batch_ids_json)`；领料时每部位恰验一个序列号 |
| 整车只能使用其中一套搭配，禁止把两种搭配混装 | 领料时整套批号必须完整命中**同一** `combo_no`，否则 409 `kit_combination_violation` |
| 已登记套件定义的搭配不变，新规格登记成另一个套件 | 套件/搭配只有登记接口、无修改接口；同名套件 409 `duplicate`，新规格用新套件承载 |
| 确认预约：车辆未报废、套件适用该款型、各预约部位各有一件在装旧件、每车至多一张未结束预约 | `POST /repair/appointments`；分别返回 `bike_scrapped` / `kit_not_applicable` / `position_without_installed_part` / `appointment_already_open`；部分唯一索引 `ux_ra_bike_open` 数据库兜底 |
| 确认后所有未领料预约须能从当前可用库存**同时**取齐整套，实物序列号不能重复占用；领料前搭配/实物可调整 | 确认与每次库存变动都运行回溯 CSP `_feasible`：把已领占用（`repair_serial_holds`）从可用库存剔除，对全部待领料预约按 MRV 顺序求解搭配与互不重复的序列号；无解即 409 `supply_not_guaranteed` / `appointment_promise_conflict` |
| 在动作本身合法的前提下，只要仍能同时兑现所有承诺，就可确认新预约，也可经原接口拿走或报废其他库存；否则拒绝 | 原 `/events` 安装与 `/serials/{s}/scrap` 在同事务末尾调用 `guard_after_stock_change()` 重跑全局可行性，失败整体回滚；无关库存操作不受影响 |
| 已领走的套件不参加重新分配 | 已领实物进入 `repair_serial_holds`，可行性求解与可用库存视图都将其排除 |
| 领料指定本车一张开放工单和整套序列号；合规、每件在库、领走后其余预约仍可兑现才能领出，随后只供该预约的该工单使用 | `POST /repair/appointments/{id}/pick`：验工单归属/开放、序列号在库未占用、同搭配合规、`_feasible(extra_holds=本套)` 通过后写 holds 并置 `picked`；holds 表序列号主键保证一号一占用 |
| 未完工可取消，已领整套随取消归还库存 | `POST /repair/appointments/{id}/cancel`；删除 holds（实物状态本就保留 `in_stock`）、清空领料快照、置 `cancelled` |
| 预约存续期间原入口不能绕过承诺：私自变更预约部位、另用已领实物、关掉已领料绑定工单、报废预约车辆；其他部位正常操作不受影响 | `Store.repair_guard` 守卫：`guard_event`（部位锁定 409 `appointment_position_locked`、占用件 409 `serial_held_by_appointment`）、`guard_close_work_order`（409 `appointment_work_order_busy`）、`guard_scrap_bike`（409 `appointment_open`）、`guard_scrap_serial`；非预约部位不触发拦截 |
| 完工提交实际维修时间：各预约部位原件拆下、领出实物装上，并关闭工单；遵守既有拆装规则和工单有效期，完工后可经既有接口查到实装凭证 | `POST /repair/appointments/{id}/complete`：先验工单开放与维修时间在有效期内，再在**同一事务**内复用既有 `_report_event_core(bypass_guard=True)` 逐件拆/装（全部带 `work_order_id`），最后删 holds、关单、置 `completed`；任一步失败整体回滚，不留半套/已关单/已完工 |
| 哪一件装不上都不留半套换件、已关工单或已完工状态，门店仍可处理原预约 | 完工为单事务：回滚后预约仍是 `picked`、工单仍 `open`、holds 仍在、零条拆装事件；可修正后重试或取消 |
| 领料、取消、完工与旧库存接口并发时，结果对应可以依次办成的业务状态 | 全部写操作共用 `Store.lock`（RLock）串行化，每动作一个 SQLite 事务；holds 主键、`ux_ra_bike_open`、幂等主键在数据库层兜底；测试 H 节用线程屏障验证并发确认/抢料/完工竞争 |
| 重启后仍可查预约和继续办理；响应丢失后的重试不能领出第二套或再次换件 | 全部状态落 WAL 库；确认/领料/取消/完工均支持可选 `business_id`，在 `repair_idempotency` 按 `(scope,business_id)` 存请求哈希与首响应，同号同载荷原样回放、同号异载荷 409；测试 I 节验证重启续办与重试 |
| 提供查询：待领料/已领料/已完工/已取消状态与已领实物 | `GET /repair/appointments`（可按 `bike_id`/`dealer_id`/`status` 过滤）、`GET /repair/appointments/{id}`（含 `status_label` 中文状态、各部位原件与 `picked_serial`、绑定工单） |

## 数据模型要点

- `repair_kits` / `repair_kit_positions` / `repair_kit_combos`：套件及其
  不可变搭配。搭配按 `(kit_id, combo_no, position)` 存允许批号 JSON 数组。
- `repair_appointments`：预约主表，状态机
  `reserved(待领料) → picked(已领料) → completed(已完工)`，
  任意开放态可 → `cancelled(已取消)`；部分唯一索引保证每车至多一张开放预约。
- `repair_appointment_parts`：确认时冻结各部位在装原件序列号，领料后记录
  `picked_serial / picked_combo_no`，完工/取消后行保留为历史凭证。
- `repair_serial_holds`：已领实物的软占用（序列号主键 = 一号至多一占用），
  完工或取消时删除；可用性判定与原库存接口都以此屏蔽被承诺实物。
- `repair_idempotency`：各动作业务编号去重，哈希不一致即 409。

### 保供可行性（同时兑现全部承诺）

```
可用库存 = serials.status='in_stock' 且 不在 repair_serial_holds 中
对每个待领料预约:
  逐套搭配计算各部位的候选实物(批号命中且在可用库存, 序列号升序)
按"候选搭配数最少优先(MRV)"回溯:
  选一套搭配 -> 各部位依次挑一个未被本次求解用过的序列号
  全部预约都能配齐 => 可行; 否则 => 拒绝该动作
```

求解是只读纯函数，确认预约、领料、原接口安装/报废都会在持锁事务内调用，
因此任意并发动作的落库结果都等价于某个可依次办成的串行业务序列。

## 备件保供 HTTP 接口

### 套件与预约录入

| 方法 路径 | 说明 |
| --- | --- |
| `POST /repair/kits` | 登记套件 `{model_id, name, combinations:[{positions:{部位:[批号...]}}]}` |
| `GET /repair/kits?model_id=...` | 套件列表（含全部搭配） |
| `GET /repair/kits/{id}` | 套件详情 |
| `POST /repair/appointments` | 确认预约 `{business_id?, kit_id, bike_id, dealer_id}`；保供不可行返回 409 |
| `GET /repair/appointments?bike_id=&dealer_id=&status=` | 预约列表/看板，状态取 `reserved/picked/completed/cancelled` |
| `GET /repair/appointments/{id}` | 预约详情：状态标签、各部位原件与已领实物、绑定工单 |

### 领料 / 取消 / 完工

| 方法 路径 | 说明 |
| --- | --- |
| `POST /repair/appointments/{id}/pick` | 领料 `{business_id?, work_order_id, serials:{部位:序列号}}`；混装/非在库/占用/领后其余承诺不可兑现均 409 |
| `POST /repair/appointments/{id}/cancel` | 取消 `{business_id?, reason?}`；已领整套自动归还 |
| `POST /repair/appointments/{id}/complete` | 完工 `{business_id?, repair_time?}`；原子整套拆旧装新并关单 |

### 一轮完整 curl 演练

```bash
# 服务: python3 -m bike_cert.http_app --port 8080 --db /tmp/bike.db
B=http://127.0.0.1:8080

# 1) 登记套件(两套搭配, 两个非合装部位; 批号 id 来自 POST /batches)
curl -s $B/repair/kits -H 'Content-Type: application/json' -d '{
  "model_id":"<款型id>","name":"前后接头整套",
  "combinations":[
    {"positions":{"front_joint":["<批号A1>"],"rear_joint":["<批号A2>"]}},
    {"positions":{"front_joint":["<批号B1>"],"rear_joint":["<批号B2>"]}}]}'

# 2) 确认预约(库存无法同时兑现全部承诺时 409 supply_not_guaranteed)
curl -s $B/repair/appointments -H 'Content-Type: application/json' -d '{
  "business_id":"APPT-1","kit_id":"<套件id>","bike_id":"<车辆id>",
  "dealer_id":"<经销商id>"}'

# 3) 到店领料(开放工单 + 整套序列号; 必须同属一套搭配)
curl -s $B/repair/appointments/<预约id>/pick -H 'Content-Type: application/json' -d '{
  "business_id":"PICK-1","work_order_id":"<开放工单id>",
  "serials":{"front_joint":"<实物序列号>","rear_joint":"<实物序列号>"}}'

# 4) 完工(整套拆旧装新 + 关单, 全有或全无)
curl -s $B/repair/appointments/<预约id>/complete -H 'Content-Type: application/json' -d '{
  "business_id":"DONE-1","repair_time":"2027-03-10T14:00:00Z"}'

# 5) 看板查询(待领料/已领料/已完工/已取消 + 已领实物)
curl -s "$B/repair/appointments?status=picked"
```

## 主要错误码

| HTTP | error | 触发场景 |
| --- | --- | --- |
| 409 | `supply_not_guaranteed` | 新预约确认后无法同时兑现全部承诺 |
| 409 | `appointment_promise_conflict` | 原接口安装/报废会使未领料预约无法取齐整套 |
| 409 | `kit_combination_violation` | 领料整套跨搭配混装 |
| 409 | `serial_held_by_appointment` | 实物已被预约领走占用，仍想另装/报废 |
| 409 | `appointment_position_locked` | 经原 `/events` 私自拆装预约覆盖部位 |
| 409 | `appointment_work_order_busy` | 经原入口关闭已领料预约绑定的工单 |
| 409 | `appointment_open` / `appointment_already_open` | 报废有未结束预约的车辆 / 同车重复预约 |
| 409 | `appointment_not_reserved` / `appointment_not_picked` / `appointment_not_open` | 领料/完工/取消的状态前置条件不满足 |
| 409 | `idempotency_conflict` | 同业务编号不同请求内容 |
| 409 | `work_order_not_effective` | 完工维修时间不在工单有效期（随后整事务回滚） |

## 复跑与自测

```bash
python3 -I tests/test_appointment.py     # 80 项, 退出码 0 即全绿
python3 -I scripts/demo_appointment.py   # 39 项演示断言, 含并发承诺/原子完工/重启续办
python3 -I tests/test_rules.py           # 原声明链路 41 项不回归
python3 -I tests/test_warranty.py        # 保修结算 100 项不回归
```

---

# 安全召回（Safety Recall）

供应商发现一批零件可能损伤车架，调查期间还会追加序列号。本模块在同一
HTTP 后端、同一 SQLite 库内加入安全召回子系统：品牌发布或追加召回范围后
**立即隔离待检实物**，按完整安装事件流追查所有曾装用该件且未报废的车辆
（零件已拆下或转装，原车仍要复验），列出各车受影响序列号与复验覆盖情况，
并让门店明确知道哪些车还能交还车主。材料声明与保修账继续按原业务办理，
原 221 项测试全部不回归；召回自带 139 项端到端测试与 46 项演示断言。

## 业务规则与实现对应

| 题目要求 | 实现方式 / 接口 |
| --- | --- |
| 每个召回单指定需检查的实物序列号，可追加；已登记序列号再次提交不重复立案 | `recall_items` 主键 `(recall_id, serial)`；`POST /recalls` 发布、`POST /recalls/{id}/append` 追加；已在本单登记的序列号进 `already_registered` 跳过，不重建范围行 |
| 发布或追加含无效序列号时整笔拒绝 | 写入前先对全部序列号做存在性校验，任一不存在即 404 `serial_not_found`，事务回滚，不留召回单/明细/范围 |
| 每次纳入新序列号，以当时已登记安装记录追查所有曾装用且未报废的车辆 | `_register_serials` 遍历该序列号全部 `install_events(event_type=install)`，按车去重建 `recall_bike_scopes`；`bikes.status='scrapped'` 的车排除 |
| 即使零件已拆下或转装，原车也要复验 | 追查基于完整事件流而非当前在装快照：拆下后回库、转装到另一辆车，所有历史安装过的车都在范围（测试 B 节验证转装两件追两车） |
| 查询列出各车受影响序列号及是否已通过该车复验 | `GET /recalls/{id}` 的 `bikes[].serials[]` 与 `GET /bikes/{id}/recall-status`、`GET /recall-bikes`；每序列号 `covered` 由 `recall_inspection_covered` 判定，附全部合格记录 |
| 实物检测合格只解除该实物在本召回单下的隔离 | `POST /recalls/{rid}/items/{serial}/inspect` 只把本单 `recall_items.disposition` 置 `released`；全局隔离谓词是“存在任一 `isolated` 行”，故其他召回单仍隔离时 `globally_isolated=true` |
| 实物报废可作为终止处置 | `POST /recalls/{rid}/items/{serial}/scrap` 复用既有报废内核（在装须先拆下、预约占用/保供守卫），置 `serials.status=scrapped` 并把该唯一实物在所有召回单下的隔离行收敛为 `scrapped`；既有 `POST /serials/{s}/scrap` 经 `on_physical_scrapped` 钩子同样收敛 |
| 仍有任何召回单要求隔离的件，普通安装、预约分配、领料与完工都不能使用 | 全局 `isolated_serials()` 四件套拦截：`Store._report_event_core` 安装分支无条件调 `recall.guard_install`（预约完工复用同一内核，`bypass_guard` 也绕不过）；预约 CSP `_available_serials` 剔除隔离件；`pick_parts` 显式 `guard_serial_usable`；错误码 `recall_serial_isolated` 并带 `recall_ids` |
| 拆下或退料也不能解除隔离 | `uninstall` 不接触召回状态；预约取消/召回级联删 `repair_serial_holds` 只还库存，`recall_items` 不变 |
| 发布/追加不因既有预约缺货而失败 | 召回动作本身就是预约处置的驱动者：级联算法只撤销无法兑现的预约，从不因 CSP 无解而拒绝召回 |
| 已领套件含新增隔离件时撤销整张预约并退回整套，未隔离件可重新使用，工单保持开放 | 级联第 1 步扫描 `picked` 预约的 `picked_serial`，命中隔离即删全部 `repair_serial_holds`（整套退回）、置预约 `cancelled` 并写召回原因与 `recall_appointment_effects(cancelled_picked)`；保留领料快照与 `work_order_id`，工单状态不动（仍 `open`） |
| 剩余待领预约按原确认时间、预约编号升序逐张保留，本张与此前保留预约能同时取齐才保留，否则撤销本张并保留召回原因 | 级联第 2 步对 `reserved` 预约 `ORDER BY created_at ASC, id ASC` 贪心：累计 `AppointmentService._feasible(kept + [本张])`（CSP 已剔除隔离件与占用），可行则记 `retained`，不可行则置 `cancelled` + `cancelled_reserved` 与原因 |
| 受影响门店可在原预约详情查到结果 | `GET /repair/appointments/{id}`（列表项同样）挂载 `recall_effects`（效果类型、受影响序列号、原因、时间、召回单 id），且被撤销预约的 `cancel_reason` 含召回单号与处置说明 |
| 解除隔离后撤销的预约须重新办理 | 召回撤销把预约置终态 `cancelled`（部分唯一索引只覆盖 reserved/picked），隔离解除后同车可重新 `POST /repair/appointments` 并领料；演示第 9 节用检测合格的实物重新领料成功 |
| 车架复验须引用本车已关闭工单，提交检查时间与本次覆盖的受影响序列号 | `POST /recalls/{rid}/reinspections`：校验工单存在、`bike_id` 一致、`status=closed`、时间在 `valid_from..valid_until` |
| 检查时间不早于这些序列号被纳入该车召回范围的时间 | 逐序列号比较 `inspected_at >= recall_bike_scopes.included_at`（UTC 规范化字符串比较），否则 409 `inspection_before_inclusion` 并回传两边时间 |
| 提交序列号必须确实属于该车在本召回单下的复验范围 | 逐序列号查 `(recall_id,bike_id,serial)` 范围行，缺失即 400 `serial_not_in_recall_scope`，整笔回滚 |
| 不能有其中仍在隔离的件装在车上 | 被覆盖序列号中任一处于全局隔离且为该车当前 active 安装 → 409 `isolated_serial_still_mounted` |
| 允许分次覆盖；后续追加只使新增未覆盖原因待复验，历史合格记录仍可查 | 复验记录与 `recall_inspection_covered` 明细只追加；覆盖判定是存在性；追加新序列号只插新范围行，旧记录与 `covered` 状态不变（测试 F/I 节验证） |
| 交车放行以所有召回单复验结果为准 | `POST /bikes/{id}/recall-release` 调 `bike_status` 聚合全部召回单：任一范围序列号未覆盖 → `uncovered_scope`；车上任一当前在装件全局隔离 → `isolated_serial_mounted`；有拦截即 409 `recall_release_blocked`，`details.blocking_reasons` 给出结构化依据；通过则写 `recall_releases` 快照 |
| 报废整车无需交车放行，回收零件仍受各自隔离约束 | 报废车调放行返回 409 `bike_scrapped`，状态视图 `release_required=false`；`POST /bikes/{id}/scrap` 只把在车件回库、清 active 事件，不碰召回行；回库的隔离件安装仍被拦（测试 G 节） |
| 材料声明和保修账继续按原业务办理 | 召回层只新增表与守卫钩子，不改声明/保修路径；原 41+100 测试与三个演示全部复跑通过 |
| 发布/追加/处置/复验/放行支持业务编号重试，重送返回原结果，同号异内容拒绝 | `recall_idempotency(scope,business_id)` 存请求 SHA256 与首响应；各写接口可选 `business_id`；同哈希回放原 JSON，异哈希 409 `idempotency_conflict`；`recall_orders.business_id`、复验/放行业务号部分唯一索引兜底 |
| 召回范围、预约变化与实物可用性同时生效；与领料/实装并发等价于依次执行 | 全部写操作在 `Store.lock`（可重入 RLock）内、单 SQLite 事务完成；召回插范围/隔离行与预约级联撤销/效果行同提交；测试 H 节用屏障线程并发召回 vs 领料/实装/复验，断言最终状态必为某一串行序列的结果 |
| 服务重启后可继续处理 | 所有表在同一 WAL SQLite 文件；测试 I 节关服后同库重建 `build_server`，校验召回/处置/覆盖/放行/预约效果/幂等回放完整，并重启后追加→复验→放行续办成功 |

## 数据模型要点

- `recall_orders`：召回单（`business_id` 可选幂等），含标题、原因、发布时间。
- `recall_items`：`(recall_id, serial)` 主键；`disposition = isolated | released | scrapped`。
  **全局隔离集** = 所有 `disposition='isolated'` 行的序列号并集；`released` 只影响本单。
- `recall_bike_scopes`：`(recall_id, bike_id, serial)` 唯一的车架复验范围，
  `included_at` 为纳入时刻（复验时间下界），`basis_event_id` 为追查依据的安装事件。
- `recall_inspections` + `recall_inspection_covered`：车架复验合格记录与其
  覆盖序列号明细（一对多，支持分次、多次、历史留存）。
- `recall_releases`：交车放行记录与当时全量状态快照（追加召回后可再次放行）。
- `recall_appointment_effects`：每次召回对每张预约的处置
  （`cancelled_picked | cancelled_reserved | retained`）与受影响序列号、原因。
- `recall_idempotency`：五类写动作的业务编号幂等表。

### 预约联动级联算法（发布/追加同一事务内）

```
new_serials = 本次请求中首次登记到本召回单的序列号
insert recall_items(isolated) + 追查建 recall_bike_scopes
isolated = 所有召回单 isolated 行的序列号并集(含本次新增)

1) for each appointment status='picked' (ORDER BY created_at,id):
     hit = picked_serial ∩ isolated
     if hit: DELETE repair_serial_holds(该预约)          # 整套退回
             UPDATE appointment -> cancelled, cancel_reason=召回原因
             insert effect cancelled_picked(hit)
2) kept = []
   for each appointment status='reserved' (ORDER BY created_at ASC, id ASC):
     if AppointmentService._feasible(kept + [本张]):    # CSP 已剔除
         kept.append(本张); insert effect retained
     else:
         UPDATE appointment -> cancelled, cancel_reason=召回原因
         insert effect cancelled_reserved(new_serials)
```

CSP 复用备件预约的回溯求解：可用库存 = `serials.status='in_stock'` 且不在
`repair_serial_holds` 且不在全局隔离集；因此“本张与此前保留预约同时取齐
各自合规套件”由同一个确定性求解器判定。

## 安全召回 HTTP 接口

所有时间字段接受 ISO8601（`Z` 结尾 UTC）；金额无关本模块。写接口均支持
可选 `"business_id"` 幂等。

### 发布与追加

| 方法 路径 | 说明 |
| --- | --- |
| `POST /recalls` | 发布召回 `{business_id?, title?, reason?, serials:[...]}`；无效序列号整笔 404；返回召回详情（含 `added_serials/already_registered/bike_cases_created/appointment_effects`） |
| `POST /recalls/{rid}/append` | 追加 `{business_id?, reason?, serials:[...]}`；已登记跳过；有新序列号才触发级联 |
| `GET /recalls` | 召回单列表（含计数与明细） |
| `GET /recalls/{rid}` | 召回详情：实物处置、每辆受影响车的序列号覆盖/在装、预约效果 |

### 实物检测处置

| 方法 路径 | 说明 |
| --- | --- |
| `POST /recalls/{rid}/items/{serial}/inspect` | 实物检测合格 `{business_id?, note?}` → 本单该件 `released`，返回 `globally_isolated/isolated_under_recalls` |
| `POST /recalls/{rid}/items/{serial}/scrap` | 实物报废终止 `{business_id?, note?}` → 报废实物并收敛全部召回单隔离行；在装件 409 `serial_installed` |
| `POST /recalls/{rid}/items/{serial}/resolve` | 统一处置别名 `{disposition:"passed"|"scrapped"}`（也接受 `passed:true`） |

### 车架复验与交车放行

| 方法 路径 | 说明 |
| --- | --- |
| `POST /recalls/{rid}/reinspections` | 提交车架复验合格 `{business_id?, bike_id, work_order_id, inspected_at, serials:[...], note?}`；可分次覆盖 |
| `POST /bikes/{bike_id}/recall-release` | 交车放行 `{business_id?, dealer_id?}`；有拦截 409 `recall_release_blocked` + `details.blocking_reasons`；通过返回放行记录与全量状态 |
| `GET /bikes/{bike_id}/recall-status` | 单车跨所有召回单的复验/隔离/放行综合状态（`releasable`、`blocking_reasons`、`mounted_isolated_serials`、各召回单覆盖明细、门店、最近放行） |
| `GET /recall-bikes?recall_id=&bike_id=&dealer_id=&releasable=true|false` | 门店召回看板：受影响车辆列表（待处理在前），可按召回单/车/门店/可放行过滤 |

预约详情 `GET /repair/appointments/{id}` 与列表项新增 `recall_effects` 字段；
被召回撤销的预约 `status=cancelled`、`cancel_reason` 为中文召回依据，
已领料撤销的预约保留 `parts[].picked_serial` 快照且 `work_order.status=open`。

### 一轮完整 curl 演练

```bash
# 服务: python3 -m bike_cert.http_app --port 8080 --db /tmp/bike.db
B=http://127.0.0.1:8080

# 0) 造数(供方/批/款型/整车/安装历史/门店/套件/预约)的完整脚本见
#    scripts/demo_recall.py; 下面假设已拿到:
#    $S 供方, $RB 召回批, $M 款型, $B0..$B4 车辆, $D 门店, $KIT 套件
#    $R1..$R5 为召回批序列号(GET /batches/$RB/serials)

# 1) 发布召回(含无效序列号会整笔 404, 什么都不写)
curl -s $B/recalls -H 'Content-Type: application/json' -d '{
  "business_id": "RCL-2026-001",
  "title": "前接头裂纹安全召回",
  "reason": "供应商发现该批前接头极端受力下可能损伤车架",
  "serials": ["'$R1'", "'$R2'", "'$R3'", "'$R4'", "'$R5'"]}'
# -> 返回 id(记为 $RID)、counts、bikes 追查结果、appointment_effects

# 2) 调查期间追加序列号(已登记的 $R1 自动跳过, 不重复立案)
curl -s $B/recalls/$RID/append -H 'Content-Type: application/json' -d '{
  "business_id": "RCL-2026-001-ADD1",
  "reason": "供应商追加同隐患批次",
  "serials": ["'$R1'", "'$R6'"]}'

# 3) 查询: 召回单下各车受影响序列号与复验覆盖; 门店看板
curl -s $B/recalls/$RID | python3 -m json.tool
curl -s "$B/recall-bikes?recall_id=$RID" | python3 -m json.tool
curl -s "$B/recall-bikes?recall_id=$RID&releasable=true"   # 此刻通常为空

# 4) 隔离立即生效: 隔离件不能安装/领料(返回 recall_serial_isolated)
curl -s $B/events -H 'Content-Type: application/json' -d '{
  "bike_id": "'$B3'", "serial": "'$R3'", "position": "front_joint"}'
# 拆下允许, 但不解除隔离
curl -s $B/events -H 'Content-Type: application/json' -d '{
  "bike_id": "'$B0'", "serial": "'$R1'", "position": "front_joint",
  "event_type": "uninstall"}'

# 5) 门店在原预约详情查看召回联动结果(整单撤销/顺序保留 + 原因)
curl -s $B/repair/appointments/$APPT_ID | python3 -m json.tool

# 6) 实物检测处置: 合格只解除本召回单隔离
curl -s $B/recalls/$RID/items/$R5/inspect -H 'Content-Type: application/json' -d '{
  "business_id": "ITEM-PASS-R5", "note": "台架检测合格"}'
# 实物报废终止(在装件须先经 /events 拆下)
curl -s $B/recalls/$RID/items/$R4/scrap -H 'Content-Type: application/json' -d '{
  "business_id": "ITEM-SCRAP-R4", "note": "裂纹报废"}'

# 7) 车架复验: 先有一张本车已关闭工单(有效期覆盖检查时间)
curl -s $B/work-orders -H 'Content-Type: application/json' -d '{
  "bike_id": "'$B0'",
  "valid_from": "2020-01-01T00:00:00Z", "valid_until": "2030-12-31T23:59:59Z"}'
curl -s $B/work-orders/$WO0/close -X POST
curl -s $B/recalls/$RID/reinspections -H 'Content-Type: application/json' -d '{
  "business_id": "FRAME-B0-1",
  "bike_id": "'$B0'", "work_order_id": "'$WO0'",
  "inspected_at": "2027-03-01T10:00:00Z",
  "serials": ["'$R1'"], "note": "车架焊缝检查无裂纹"}'
# 可分次覆盖更多序列号; 时间早于纳入时刻/工单有效期、范围不符、
# 被覆盖隔离件仍在车 -> 分别返回 inspection_before_inclusion /
# work_order_not_effective / serial_not_in_recall_scope /
# isolated_serial_still_mounted

# 8) 交车放行(综合所有召回单; 拦截时 details.blocking_reasons 给依据)
curl -s $B/bikes/$B0/recall-release -H 'Content-Type: application/json' -d '{
  "business_id": "RELEASE-B0", "dealer_id": "'$D'"}'
curl -s $B/bikes/$B2/recall-release -H 'Content-Type: application/json' -d '{}'
# 409 recall_release_blocked:
# {"error":"recall_release_blocked",
#  "details":{"blocking_reasons":[
#    {"code":"uncovered_scope","recall_id":"...","serials":["..."]},
#    {"code":"isolated_serial_mounted","serials":["..."]}]}}

# 9) 幂等重试: 同 business_id 同载荷原样返回首次结果; 异载荷 409
curl -s $B/recalls -H 'Content-Type: application/json' -d '{...同一发布载荷...}'
```

一条命令复跑完整可断言链路（自动起临时后端，含并发与重启断言）：

```bash
python3 -I scripts/demo_recall.py            # 46 项演示断言
python3 -I tests/test_recall.py              # 139 项规则测试, 退出码 0 即全绿
```

## 主要错误码（召回新增）

| HTTP | error | 触发场景 |
| --- | --- | --- |
| 404 | `serial_not_found` | 发布/追加载荷含不存在的序列号（整笔拒绝） |
| 404 | `recall_item_not_found` | 处置/查询的序列号不在该召回单登记范围 |
| 400 | `bad_serial` / `missing_field` / `bad_time` | 序列号数组/时间字段非法 |
| 400 | `serial_not_in_recall_scope` | 复验覆盖的序列号不属于该车在本召回单的范围 |
| 400 | `work_order_mismatch` | 复验引用的工单不属于该车辆 |
| 409 | `recall_serial_isolated` | 隔离件用于安装/领料（`details.recall_ids` 列出仍隔离的召回单） |
| 409 | `recall_item_not_isolated` | 对已 released/scrapped 的实物再次处置（无幂等号时） |
| 409 | `serial_installed` | 召回专用报废时实物仍在车上（须先拆下） |
| 409 | `work_order_not_closed` / `work_order_not_effective` | 复验工单未关闭 / 检查时间不在有效期 |
| 409 | `inspection_before_inclusion` | 检查时间早于序列号纳入该车召回范围的时间 |
| 409 | `isolated_serial_still_mounted` | 本次覆盖的隔离件仍装在该车上 |
| 409 | `recall_release_blocked` | 放行时仍有未覆盖原因或车上隔离件（`details.blocking_reasons`） |
| 409 | `bike_scrapped` | 对已报废整车提交复验或放行（报废车无需放行） |
| 409 | `idempotency_conflict` | 同一业务编号携带不同请求内容 |

## 并发与持久化

- 召回写操作与声明/保修/预约写操作共用 `Store.lock`（RLock）串行化，
  每个动作一个 SQLite 事务；召回范围插入、隔离状态、预约级联撤销/效果
  在**同一事务**提交，因此“召回范围、预约变化与实物可用性同时生效”。
- 并发竞争（测试 H 节屏障线程）覆盖：召回发布 vs 预约领料（两种先后
  顺序分别落到 `cancelled_picked` 或领料被拒 + `cancelled_reserved`，
  不存在“已领料却装着隔离件”的矛盾态）、召回 vs 普通实装（先装则追查
  标记在装，先发则安装被拒且无事件）、4 线程并发复验（4 条历史不丢）。
- 全部新表在同一 WAL 数据库；测试 I 节关服后以同一 `--db` 重建
  `build_server`，校验召回单/处置/范围覆盖/复验记录/放行快照/预约效果/
  幂等表完整，并在重启后追加序列号、提交复验、放行续办。

