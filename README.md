# 自行车整车产地与再生材料比例声明后端

合作品牌向多家小厂领取零件装成整车。本服务让经销商按**实装批**索取每辆车的
产地声明与再生材料比例声明，并在供方撤回证据时判断哪些车仍可发证。

仅依赖 Python 3.11 标准库（`http.server` + `sqlite3`），可本地直接复跑。

## 快速开始

```bash
# 1. 启动服务
python3 -m bike_cert.http_app --port 8080 --db /tmp/bike.db

# 2. 另开终端, 跑端到端演示(录入->发证->撤回->换件->查询)
python3 -I scripts/demo.py --port 8080

# 3. 跑规则测试(41 项, 含并发与部分撤回)
python3 -I tests/test_rules.py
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
bike_cert/db.py        数据访问层 + 全部领域规则
bike_cert/http_app.py  标准库 HTTP 服务与路由
tests/test_rules.py    41 项端到端规则测试(真实 HTTP + 并发)
scripts/demo.py        可复跑的全链路演示
```
