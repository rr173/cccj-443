"""备件保供预约领域层: 换件套件登记、整套保供承诺、领料/取消/完工。

业务口径(与题目逐条对应):
  * 品牌按款型登记换件套件。一个套件覆盖 >=2 个非合装部位, 可含多套
    经批准的搭配(combination); 每套搭配为每个部位列出允许的零件批号,
    每个部位换一件。已登记套件的搭配不可变, 新规格登记为另一个套件。
  * 经销商为一辆车与一个适用套件确认预约: 车辆未报废、各预约部位当前
    各有一件在装旧件、每辆车至多一张未结束预约。
  * 确认后, 全部未领料预约必须能从当前可用库存中"同时"取齐各自的整套,
    同一实物序列号不能被两个承诺重复占用; 具体用哪套搭配、哪几件实物
    在领料前都可以调整(重新分配)。已领走的套件不参加重新分配。
  * 在动作本身合法的前提下, 只要还能同时兑现全部承诺, 新预约可以确认、
    旧库存接口(安装拿走/报废)照常执行; 否则拒绝(409)。
  * 领料: 指定本车一张开放工单与整套序列号; 仅当该套合规(属于同一套
    经批准搭配)、每件在库、领走后其余预约仍可兑现时才能领出, 领出后
    实物只供该预约的该工单使用。
  * 未完工可取消; 已领整套随取消归还库存。
  * 完工: 提交实际维修时间, 各预约部位原件拆下、领出实物装上(拆装均
    记在该工单下, 遵守既有拆装规则与工单有效期), 随后关闭工单;
    任一件装不上则整体回滚, 不留半套换件/已关工单/已完工状态。
  * 预约存续期间, 既有拆装/关单/报废入口不能绕过承诺(部位锁定、实物
    占用、工单与车辆保护), 其他部位的正常操作不受影响。
  * 领料/取消/完工支持业务编号幂等; 全部状态落盘, 重启可查可续办,
    响应丢失重试不会领出第二套或再次换件。

并发模型与 bike_cert.db / bike_cert.warranty 一致: 所有写操作在 Store
的同一把可重入锁内串行, 每个业务动作一个 SQLite 事务, 数据库唯一索引
兜底; 可行性求解 ``_feasible`` 是纯读侧的回溯 CSP, 确定性可重复。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import ApiError, new_id, now_iso, parse_ts

APPOINTMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS repair_kits (
    id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL REFERENCES models(id),
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (model_id, name)
);

-- 套件覆盖的部位(均为该款型的非合装部位, 至少两个)
CREATE TABLE IF NOT EXISTS repair_kit_positions (
    kit_id TEXT NOT NULL REFERENCES repair_kits(id),
    position TEXT NOT NULL,
    PRIMARY KEY (kit_id, position)
);

-- 经批准的搭配: (套件, 搭配号, 部位) -> 允许的零件批号列表(JSON)
CREATE TABLE IF NOT EXISTS repair_kit_combos (
    id TEXT PRIMARY KEY,
    kit_id TEXT NOT NULL REFERENCES repair_kits(id),
    combo_no INTEGER NOT NULL,
    position TEXT NOT NULL,
    allowed_batch_ids_json TEXT NOT NULL,
    UNIQUE (kit_id, combo_no, position)
);
CREATE INDEX IF NOT EXISTS ix_rkc_kit ON repair_kit_combos(kit_id, combo_no);

CREATE TABLE IF NOT EXISTS repair_appointments (
    id TEXT PRIMARY KEY,
    business_id TEXT,                       -- 确认预约的业务编号(可选)
    kit_id TEXT NOT NULL REFERENCES repair_kits(id),
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    dealer_id TEXT NOT NULL REFERENCES dealers(id),
    status TEXT NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'picked', 'completed', 'cancelled')),
    work_order_id TEXT REFERENCES work_orders(id),  -- 领料时绑定
    picked_at TEXT,
    completed_at TEXT,
    cancelled_at TEXT,
    cancel_reason TEXT,
    created_at TEXT NOT NULL
);
-- 每辆车至多一张未结束(待领料/已领料)预约
CREATE UNIQUE INDEX IF NOT EXISTS ux_ra_bike_open
    ON repair_appointments(bike_id)
    WHERE status IN ('reserved', 'picked');
CREATE UNIQUE INDEX IF NOT EXISTS ux_ra_business
    ON repair_appointments(business_id) WHERE business_id IS NOT NULL;

-- 预约各部位的快照与领料结果; 完工/取消后行保留作为历史凭证
CREATE TABLE IF NOT EXISTS repair_appointment_parts (
    appointment_id TEXT NOT NULL REFERENCES repair_appointments(id),
    position TEXT NOT NULL,
    old_serial TEXT NOT NULL,               -- 确认时在装的原件(快照)
    picked_serial TEXT,                     -- 领走的实物(未领料为 NULL)
    picked_combo_no INTEGER,
    picked_at TEXT,
    PRIMARY KEY (appointment_id, position)
);

-- 预约对实物的"软占用": 领料后写入, 完工/取消时删除。
-- 数据库层保证一个实物至多被一张预约占用, 与应用层可行性检查双保险。
CREATE TABLE IF NOT EXISTS repair_serial_holds (
    serial TEXT PRIMARY KEY REFERENCES serials(serial),
    appointment_id TEXT NOT NULL REFERENCES repair_appointments(id),
    work_order_id TEXT NOT NULL REFERENCES work_orders(id),
    combo_no INTEGER NOT NULL,
    held_at TEXT NOT NULL
);

-- 各动作的业务编号幂等(确认预约另有 ux_ra_business 兜底)
CREATE TABLE IF NOT EXISTS repair_idempotency (
    scope TEXT NOT NULL,
    business_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, business_id)
);
"""

# 回溯求解的节点预算, 防止病态组合爆炸(正常门店规模远不会触达)
SOLVE_NODE_LIMIT = 200_000

_IDEM_NEW = object()


# --------------------------------------------------------------------------- 工具
def canonical_hash(data: dict) -> str:
    import hashlib
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# --------------------------------------------------------------------------- 服务
class AppointmentService:
    def __init__(self, store: Any):
        self.store = store
        self.conn = store.conn
        self.conn.executescript(APPOINTMENT_SCHEMA)
        self.conn.commit()
        # 向既有拆装/关单/报废入口注册承诺守卫
        store.repair_guard = self

    # ------------------------------------------------------------ 基础工具
    def _idem_get(self, scope: str, biz: str, data: dict) -> Any:
        row = self.conn.execute(
            "SELECT request_hash, response_json FROM repair_idempotency "
            "WHERE scope=? AND business_id=?", (scope, biz)).fetchone()
        if row is None:
            return _IDEM_NEW
        if row["request_hash"] != canonical_hash(data):
            raise ApiError(409, "idempotency_conflict",
                           f"业务编号 {biz} 已用于不同内容的请求, 拒绝重复提交")
        return json.loads(row["response_json"])

    def _idem_put(self, scope: str, biz: str, data: dict,
                  response: dict) -> None:
        self.conn.execute(
            "INSERT INTO repair_idempotency"
            "(scope, business_id, request_hash, response_json, created_at) "
            "VALUES (?,?,?,?,?)",
            (scope, biz, canonical_hash(data),
             json.dumps(response, ensure_ascii=False), now_iso()))

    @staticmethod
    def _biz_id(data: dict, field: str = "business_id") -> str | None:
        biz = data.get(field)
        if biz is None:
            return None
        if not isinstance(biz, str) or not biz.strip():
            raise ApiError(400, "bad_business_id", f"{field} 必须是非空字符串")
        return biz.strip()

    def _require_kit(self, kit_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM repair_kits WHERE id=?", (kit_id,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"换件套件 {kit_id} 不存在")
        return row

    def _require_appointment(self, aid: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM repair_appointments WHERE id=?", (aid,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"预约 {aid} 不存在")
        return row

    def _kit_positions(self, kit_id: str) -> list[str]:
        return [r["position"] for r in self.conn.execute(
            "SELECT position FROM repair_kit_positions WHERE kit_id=? "
            "ORDER BY position", (kit_id,))]

    def _kit_combos(self, kit_id: str) -> dict[int, dict[str, list[str]]]:
        """{搭配号: {部位: 允许批号列表}}。"""
        out: dict[int, dict[str, list[str]]] = {}
        for r in self.conn.execute(
                "SELECT * FROM repair_kit_combos WHERE kit_id=? "
                "ORDER BY combo_no, position", (kit_id,)):
            out.setdefault(r["combo_no"], {})[r["position"]] = \
                json.loads(r["allowed_batch_ids_json"])
        return out

    def _active_old_serial(self, bike_id: str, position: str) -> str | None:
        row = self.conn.execute(
            "SELECT serial FROM install_events WHERE bike_id=? AND position=? "
            "AND active=1 AND event_type='install' LIMIT 1",
            (bike_id, position)).fetchone()
        return row["serial"] if row else None

    def _held_serials(self) -> set[str]:
        return {r["serial"] for r in self.conn.execute(
            "SELECT serial FROM repair_serial_holds")}

    def _available_serials(self, held: set[str]) -> dict[str, list[str]]:
        """当前可用于承诺分配的实物: 在库(in_stock)、未被已领预约占用、
        且未被任何召回单隔离(召回隔离优先于保供分配)。"""
        rows = self.conn.execute(
            "SELECT s.serial, s.batch_id FROM serials s "
            "WHERE s.status='in_stock' ORDER BY s.serial").fetchall()
        isolated: set[str] = set()
        recall = getattr(self.store, "recall", None)
        if recall is not None:
            isolated = recall.isolated_serials()
        avail: dict[str, list[str]] = {}
        for r in rows:
            if r["serial"] in held or r["serial"] in isolated:
                continue
            avail.setdefault(r["batch_id"], []).append(r["serial"])
        return avail

    # ------------------------------------------------------------ 套件登记
    def register_kit(self, data: dict) -> dict:
        model_id = data.get("model_id")
        name = data.get("name")
        combos_in = data.get("combinations")
        if not model_id or not name:
            raise ApiError(400, "missing_field", "model_id 与 name 必填")
        if not isinstance(combos_in, list) or not combos_in:
            raise ApiError(400, "missing_field",
                           "combinations 必须是非空数组(每套搭配一个元素)")
        with self.store.lock:
            try:
                model = self.conn.execute(
                    "SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
                if model is None:
                    raise ApiError(404, "not_found",
                                   f"款型 {model_id} 不存在")
                model_positions = {
                    r["position"]: bool(r["allows_combined"])
                    for r in self.conn.execute(
                        "SELECT position, allows_combined FROM model_positions "
                        "WHERE model_id=?", (model_id,))}

                # 先在内存中规范化并校验全部搭配, 全部通过后才落库
                norm_combos: list[dict[str, list[str]]] = []
                kit_positions: list[str] | None = None
                for idx, combo in enumerate(combos_in, start=1):
                    if not isinstance(combo, dict):
                        raise ApiError(400, "bad_combination",
                                       f"第 {idx} 套搭配必须是对象")
                    mapping = combo.get("positions")
                    if not isinstance(mapping, dict) or not mapping:
                        raise ApiError(400, "bad_combination",
                                       f"第 {idx} 套搭配必须含非空 positions 映射")
                    positions = sorted(mapping.keys())
                    if len(positions) < 2:
                        raise ApiError(
                            400, "kit_too_few_positions",
                            "一个套件必须覆盖至少两个部位")
                    unknown = [p for p in positions if p not in model_positions]
                    if unknown:
                        raise ApiError(400, "bad_position",
                                       f"部位不属于该款型: {unknown}")
                    combined = [p for p in positions
                                if model_positions[p]]
                    if combined:
                        raise ApiError(
                            400, "combined_position_not_allowed",
                            f"套件只能覆盖非合装部位, 合装部位: {combined}")
                    if kit_positions is None:
                        kit_positions = positions
                    elif positions != kit_positions:
                        raise ApiError(
                            400, "combo_positions_mismatch",
                            "同一套件的每套搭配必须覆盖完全相同的部位集合")
                    norm: dict[str, list[str]] = {}
                    for pos in positions:
                        batches = mapping[pos]
                        if not isinstance(batches, list) or not batches \
                                or not all(isinstance(b, str) for b in batches):
                            raise ApiError(
                                400, "bad_batches",
                                f"部位 {pos} 的允许批号必须是非空字符串数组")
                        if len(set(batches)) != len(batches):
                            raise ApiError(400, "duplicate_batch",
                                           f"部位 {pos} 的批号存在重复")
                        for bid in batches:
                            brow = self.conn.execute(
                                "SELECT 1 FROM batches WHERE id=?",
                                (bid,)).fetchone()
                            if brow is None:
                                raise ApiError(404, "not_found",
                                               f"零件批 {bid} 不存在")
                        norm[pos] = batches
                    norm_combos.append(norm)

                kit_id = new_id()
                ts = now_iso()
                try:
                    self.conn.execute(
                        "INSERT INTO repair_kits(id, model_id, name, created_at) "
                        "VALUES (?,?,?,?)", (kit_id, model_id, name, ts))
                except sqlite3.IntegrityError:
                    raise ApiError(409, "duplicate",
                                   f"款型下已存在同名套件 {name}")
                for pos in kit_positions:
                    self.conn.execute(
                        "INSERT INTO repair_kit_positions(kit_id, position) "
                        "VALUES (?,?)", (kit_id, pos))
                for no, norm in enumerate(norm_combos, start=1):
                    cid = new_id()
                    for pos in kit_positions:
                        self.conn.execute(
                            "INSERT INTO repair_kit_combos"
                            "(id, kit_id, combo_no, position, "
                            " allowed_batch_ids_json) VALUES (?,?,?,?,?)",
                            (new_id(), kit_id, no, pos,
                             json.dumps(norm[pos])))
                self.conn.commit()
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict", "并发写入冲突, 请重试")
        return self.get_kit(kit_id)

    def get_kit(self, kit_id: str) -> dict:
        with self.store.lock:
            kit = self._require_kit(kit_id)
            model = self.conn.execute(
                "SELECT name FROM models WHERE id=?",
                (kit["model_id"],)).fetchone()
            combos = self._kit_combos(kit_id)
            combo_out = [
                {"combo_no": no,
                 "positions": {pos: batches for pos, batches in sorted(
                     mapping.items())}}
                for no, mapping in sorted(combos.items())]
            return {
                "id": kit["id"],
                "model_id": kit["model_id"],
                "model_name": model["name"] if model else None,
                "name": kit["name"],
                "positions": self._kit_positions(kit_id),
                "combinations": combo_out,
                "created_at": kit["created_at"],
            }

    def list_kits(self, model_id: str | None = None) -> list[dict]:
        sql = "SELECT id FROM repair_kits"
        params: list[Any] = []
        if model_id:
            sql += " WHERE model_id=?"
            params.append(model_id)
        sql += " ORDER BY created_at, id"
        with self.store.lock:
            ids = [r["id"] for r in self.conn.execute(sql, params).fetchall()]
            return [self.get_kit(kid) for kid in ids]

    # ----------------------------------------------------- 可行性 CSP(读侧)
    def _combo_options(self, kit_id: str,
                       avail: dict[str, list[str]]) -> dict[int, list[dict]]:
        """每套搭配 -> 各部位按序列号排序的候选实物列表。

        返回 {combo_no: [{position, serial, batch_id}, ... 每部位一项候选组]}
        候选组本身有序(serial 升序), 保证求解结果确定。
        """
        combos = self._kit_combos(kit_id)
        options: dict[int, list[dict]] = {}
        for no, mapping in combos.items():
            groups: list[dict] = []
            for pos in sorted(mapping.keys()):
                candidates = []
                for bid in mapping[pos]:
                    for serial in avail.get(bid, []):
                        candidates.append(serial)
                candidates = sorted(set(candidates))
                if not candidates:
                    groups = []
                    break
                groups.append({"position": pos, "serials": candidates})
            if groups:
                options[no] = groups
        return options

    def _feasible(self, targets: list[sqlite3.Row],
                  extra_holds: set[str] | None = None) -> bool:
        """全部未领料预约(targets)能否从当前可用库存同时取齐整套。

        已领料预约的占用(repair_serial_holds)与 extra_holds 都从可用库存中
        剔除; 同一实物在求解中至多分配给一个预约的一个部位。
        """
        if not targets:
            return True
        held = self._held_serials()
        if extra_holds:
            held |= extra_holds
        avail = self._available_serials(held)

        # 每个预约的候选: (搭配号, 各部位候选序列号组)
        problems: list[tuple[str, dict[int, list[dict]]]] = []
        for appt in targets:
            options = self._combo_options(appt["kit_id"], avail)
            if not options:
                return False
            problems.append((appt["id"], options))

        # MRV(候选搭配数最少的预约先选), 同数按预约 id 确定排序
        order = sorted(
            range(len(problems)),
            key=lambda i: (len(problems[i][1]), problems[i][0]))
        nodes = 0

        def dfs(idx: int, used: frozenset[str]) -> bool:
            nonlocal nodes
            if idx == len(order):
                return True
            nodes += 1
            if nodes > SOLVE_NODE_LIMIT:
                raise ApiError(
                    509, "solve_limit",
                    "保供可行性求解超出节点预算, 请缩小套件/库存规模后重试")
            appt_id, options = problems[order[idx]]
            # 搭配按号升序, 部位候选已按序列号升序 -> 结果确定
            for combo_no in sorted(options.keys()):
                groups = options[combo_no]

                def assign(g: int, local_used: frozenset[str]) -> bool:
                    if g == len(groups):
                        return dfs(idx + 1, local_used)
                    for serial in groups[g]["serials"]:
                        if serial in local_used:
                            continue
                        if assign(g + 1, local_used | {serial}):
                            return True
                    return False

                if assign(0, used):
                    return True
            return False

        return dfs(0, frozenset())

    def _open_appointments(self,
                           exclude_id: str | None = None
                           ) -> list[sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM repair_appointments "
            "WHERE status IN ('reserved','picked') ORDER BY created_at, id"
        ).fetchall()
        if exclude_id:
            rows = [r for r in rows if r["id"] != exclude_id]
        return rows

    def _assert_all_promises_feasible(self,
                                      exclude_id: str | None = None,
                                      extra_holds: set[str] | None = None
                                      ) -> None:
        targets = [r for r in self._open_appointments(exclude_id)
                   if r["status"] == "reserved"]
        if not self._feasible(targets, extra_holds):
            raise ApiError(
                409, "appointment_promise_conflict",
                "该动作会导致未领料预约无法同时从当前库存取齐整套, 已拒绝")

    # ------------------------------------------------------------ 确认预约
    def confirm_appointment(self, data: dict) -> dict:
        kit_id = data.get("kit_id")
        bike_id = data.get("bike_id")
        dealer_id = data.get("dealer_id")
        biz = self._biz_id(data)
        if not kit_id or not bike_id or not dealer_id:
            raise ApiError(400, "missing_field",
                           "kit_id/bike_id/dealer_id 必填")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("appointment_confirm", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                kit = self._require_kit(kit_id)
                bike = self.conn.execute(
                    "SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()
                if bike is None:
                    raise ApiError(404, "not_found", f"车辆 {bike_id} 不存在")
                if bike["status"] == "scrapped":
                    raise ApiError(409, "bike_scrapped",
                                   "车辆已报废, 不能登记预约")
                if bike["model_id"] != kit["model_id"]:
                    raise ApiError(
                        400, "kit_not_applicable",
                        f"套件适用于款型 {kit['model_id']}, 车辆属于款型 "
                        f"{bike['model_id']}")
                if self.conn.execute(
                        "SELECT 1 FROM dealers WHERE id=?",
                        (dealer_id,)).fetchone() is None:
                    raise ApiError(404, "not_found",
                                   f"经销商 {dealer_id} 不存在")
                open_row = self.conn.execute(
                    "SELECT id FROM repair_appointments WHERE bike_id=? "
                    "AND status IN ('reserved','picked')",
                    (bike_id,)).fetchone()
                if open_row is not None:
                    raise ApiError(
                        409, "appointment_already_open",
                        f"车辆已有未结束预约 {open_row['id']}, "
                        "每辆车只能有一张未结束预约")

                positions = self._kit_positions(kit_id)
                old_serials: dict[str, str] = {}
                for pos in positions:
                    old = self._active_old_serial(bike_id, pos)
                    if old is None:
                        raise ApiError(
                            409, "position_without_installed_part",
                            f"部位 {pos} 当前没有在装旧件, 不满足预约条件")
                    old_serials[pos] = old

                # 先在假设新预约存在的前提下做全局可行性: 把新预约作为
                # 额外 target 加入(尚未落库), 其余未领料预约一并参与。
                virtual = {
                    "id": "__virtual__", "kit_id": kit_id,
                    "status": "reserved"}
                others = [r for r in self._open_appointments()
                          if r["status"] == "reserved"]
                if not self._feasible(others + [virtual]):
                    raise ApiError(
                        409, "supply_not_guaranteed",
                        "当前可用库存无法在满足全部既有预约的同时取齐该套件"
                        "整套, 不能承诺保供")

                aid = new_id()
                ts = now_iso()
                try:
                    self.conn.execute(
                        """INSERT INTO repair_appointments
                           (id, business_id, kit_id, bike_id, dealer_id,
                            status, created_at)
                           VALUES (?,?,?,?,?, 'reserved', ?)""",
                        (aid, biz, kit_id, bike_id, dealer_id, ts))
                except sqlite3.IntegrityError:
                    raise ApiError(409, "appointment_conflict",
                                   "并发预约冲突或业务编号重复, 请刷新后重试")
                for pos in positions:
                    self.conn.execute(
                        "INSERT INTO repair_appointment_parts"
                        "(appointment_id, position, old_serial) "
                        "VALUES (?,?,?)", (aid, pos, old_serials[pos]))
                resp = self.get_appointment(aid)
                if biz is not None:
                    self._idem_put("appointment_confirm", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict", "并发写入冲突, 请重试")

    # ------------------------------------------------------------ 领料
    def pick_parts(self, appointment_id: str, data: dict) -> dict:
        work_order_id = data.get("work_order_id")
        serials_by_pos = data.get("serials")
        biz = self._biz_id(data)
        if not work_order_id:
            raise ApiError(400, "missing_field", "work_order_id 必填")
        if not isinstance(work_order_id, str):
            raise ApiError(400, "bad_work_order", "work_order_id 必须是字符串")
        if not isinstance(serials_by_pos, dict) or not serials_by_pos:
            raise ApiError(400, "missing_field",
                           "serials 必须是 {部位: 序列号} 的非空映射")
        if not all(isinstance(v, str) for v in serials_by_pos.values()):
            raise ApiError(400, "bad_serial", "serials 的值必须是序列号字符串")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("appointment_pick", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                appt = self._require_appointment(appointment_id)
                if appt["status"] != "reserved":
                    raise ApiError(
                        409, "appointment_not_reserved",
                        f"预约当前状态 {appt['status']}, 只有待领料预约可以领料")
                wo = self.conn.execute(
                    "SELECT * FROM work_orders WHERE id=?",
                    (work_order_id,)).fetchone()
                if wo is None:
                    raise ApiError(404, "not_found",
                                   f"工单 {work_order_id} 不存在")
                if wo["bike_id"] != appt["bike_id"]:
                    raise ApiError(400, "work_order_mismatch",
                                   "工单不属于预约车辆")
                if wo["status"] != "open":
                    raise ApiError(409, "work_order_closed",
                                   "工单已关闭, 不能领料")

                kit_positions = self._kit_positions(appt["kit_id"])
                if sorted(serials_by_pos.keys()) != sorted(kit_positions):
                    raise ApiError(
                        400, "position_mismatch",
                        f"领料部位必须与套件部位完全一致: {kit_positions}")
                serials_flat = [serials_by_pos[p] for p in kit_positions]
                if len(set(serials_flat)) != len(serials_flat):
                    raise ApiError(400, "duplicate_serial",
                                   "整套内实物序列号不能重复")

                # 每件均在库且未被其他预约占用
                held = self._held_serials()
                serial_rows: dict[str, sqlite3.Row] = {}
                for pos in kit_positions:
                    serial = serials_by_pos[pos]
                    srow = self.conn.execute(
                        "SELECT * FROM serials WHERE serial=?",
                        (serial,)).fetchone()
                    if srow is None:
                        raise ApiError(404, "not_found",
                                       f"序列号 {serial} 不存在")
                    if srow["status"] != "in_stock":
                        raise ApiError(
                            409, "serial_not_in_stock",
                            f"序列号 {serial} 当前状态 {srow['status']}, "
                            "不在可领库存中")
                    if serial in held:
                        raise ApiError(
                            409, "serial_held_by_appointment",
                            f"序列号 {serial} 已被其他预约领走占用")
                    recall = getattr(self.store, "recall", None)
                    if recall is not None:
                        recall.guard_serial_usable(
                            serial, action="预约领料")
                    serial_rows[serial] = srow

                # 合规性: 必须完整命中同一套经批准搭配
                combos = self._kit_combos(appt["kit_id"])
                matched_no = None
                for no, mapping in sorted(combos.items()):
                    if all(serial_rows[serials_by_pos[pos]]["batch_id"]
                           in mapping[pos] for pos in kit_positions):
                        matched_no = no
                        break
                if matched_no is None:
                    raise ApiError(
                        409, "kit_combination_violation",
                        "该套实物不属于套件中任何一套经批准搭配, 禁止混装; "
                        "整车只能使用其中一套搭配")

                # 领走后其余未领料预约仍须能兑现
                self._assert_all_promises_feasible(
                    exclude_id=appointment_id, extra_holds=set(serials_flat))

                ts = now_iso()
                for pos in kit_positions:
                    serial = serials_by_pos[pos]
                    self.conn.execute(
                        "UPDATE repair_appointment_parts SET picked_serial=?, "
                        "picked_combo_no=?, picked_at=? "
                        "WHERE appointment_id=? AND position=?",
                        (serial, matched_no, ts, appointment_id, pos))
                    try:
                        self.conn.execute(
                            "INSERT INTO repair_serial_holds"
                            "(serial, appointment_id, work_order_id, combo_no, "
                            " held_at) VALUES (?,?,?,?,?)",
                            (serial, appointment_id, work_order_id,
                             matched_no, ts))
                    except sqlite3.IntegrityError:
                        raise ApiError(409, "serial_held_by_appointment",
                                       f"序列号 {serial} 已被占用(并发冲突)")
                self.conn.execute(
                    "UPDATE repair_appointments SET status='picked', "
                    "work_order_id=?, picked_at=? WHERE id=?",
                    (work_order_id, ts, appointment_id))
                resp = self.get_appointment(appointment_id)
                if biz is not None:
                    self._idem_put("appointment_pick", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict", "并发写入冲突, 请重试")

    # ------------------------------------------------------------ 取消
    def cancel_appointment(self, appointment_id: str,
                           data: dict | None = None) -> dict:
        data = data or {}
        biz = self._biz_id(data)
        reason = data.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ApiError(400, "bad_reason", "reason 必须是字符串")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("appointment_cancel", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                appt = self._require_appointment(appointment_id)
                if appt["status"] not in ("reserved", "picked"):
                    raise ApiError(
                        409, "appointment_not_open",
                        f"预约当前状态 {appt['status']}, 已结束预约不能取消")
                ts = now_iso()
                # 已领整套随取消归还: 删 hold 即恢复为可用库存
                # (serials.status 领料时未改, 仍为 in_stock, 只是被 hold 屏蔽)
                self.conn.execute(
                    "DELETE FROM repair_serial_holds WHERE appointment_id=?",
                    (appointment_id,))
                self.conn.execute(
                    "UPDATE repair_appointment_parts SET picked_serial=NULL, "
                    "picked_combo_no=NULL, picked_at=NULL "
                    "WHERE appointment_id=?", (appointment_id,))
                self.conn.execute(
                    "UPDATE repair_appointments SET status='cancelled', "
                    "cancelled_at=?, cancel_reason=?, work_order_id=NULL "
                    "WHERE id=?", (ts, reason, appointment_id))
                resp = self.get_appointment(appointment_id)
                if biz is not None:
                    self._idem_put("appointment_cancel", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 完工
    def complete_appointment(self, appointment_id: str,
                             data: dict) -> dict:
        repair_time = parse_ts(data.get("repair_time"), "repair_time") \
            if data.get("repair_time") is not None else now_iso()
        biz = self._biz_id(data)
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("appointment_complete", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                appt = self._require_appointment(appointment_id)
                if appt["status"] != "picked":
                    raise ApiError(
                        409, "appointment_not_picked",
                        f"预约当前状态 {appt['status']}, 只有已领料预约可以完工")
                wo = self.conn.execute(
                    "SELECT * FROM work_orders WHERE id=?",
                    (appt["work_order_id"],)).fetchone()
                if wo is None:
                    raise ApiError(500, "data_error",
                                   "领料绑定的工单不存在")
                if wo["status"] != "open":
                    raise ApiError(409, "work_order_closed",
                                   "绑定工单已关闭, 无法完工")
                if not (wo["valid_from"] <= repair_time <= wo["valid_until"]):
                    raise ApiError(409, "work_order_not_effective",
                                   "实际维修时间不在工单有效期内")

                parts = self.conn.execute(
                    "SELECT * FROM repair_appointment_parts "
                    "WHERE appointment_id=? ORDER BY position",
                    (appointment_id,)).fetchall()
                # 全部拆装通过既有规则内核完成(bypass_guard: 本流程即预约
                # 本身, 且持有的实物/锁定的部位正是为本次完工准备的)。
                for p in parts:
                    self.store._report_event_core({
                        "bike_id": appt["bike_id"],
                        "serial": p["old_serial"],
                        "position": p["position"],
                        "event_type": "uninstall",
                        "event_time": repair_time,
                        "work_order_id": appt["work_order_id"],
                    }, bypass_guard=True)
                for p in parts:
                    self.store._report_event_core({
                        "bike_id": appt["bike_id"],
                        "serial": p["picked_serial"],
                        "position": p["position"],
                        "event_type": "install",
                        "event_time": repair_time,
                        "work_order_id": appt["work_order_id"],
                    }, bypass_guard=True)

                # 释放占用并关闭工单、置完工; 任一步失败整体回滚,
                # 不会留下半套换件/已关工单/已完工状态。
                self.conn.execute(
                    "DELETE FROM repair_serial_holds WHERE appointment_id=?",
                    (appointment_id,))
                self.conn.execute(
                    "UPDATE work_orders SET status='closed' WHERE id=?",
                    (appt["work_order_id"],))
                self.conn.execute(
                    "UPDATE repair_appointments SET status='completed', "
                    "completed_at=? WHERE id=?", (now_iso(), appointment_id))
                resp = self.get_appointment(appointment_id)
                if biz is not None:
                    self._idem_put("appointment_complete", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict", "并发写入冲突, 请重试")
            except Exception:
                # 任何未预期异常也必须结束当前事务, 避免半成品语句污染
                # 同一连接上的后续请求(sqlite3 连接跨线程复用)。
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 查询
    def _appointment_view(self, row: sqlite3.Row) -> dict:
        out = dict(row)
        kit = self.conn.execute(
            "SELECT id, model_id, name FROM repair_kits WHERE id=?",
            (row["kit_id"],)).fetchone()
        out["kit"] = dict(kit) if kit else None
        dealer = self.conn.execute(
            "SELECT id, name FROM dealers WHERE id=?",
            (row["dealer_id"],)).fetchone()
        out["dealer"] = dict(dealer) if dealer else None
        bike = self.conn.execute(
            "SELECT id, model_id, status FROM bikes WHERE id=?",
            (row["bike_id"],)).fetchone()
        out["bike"] = dict(bike) if bike else None
        parts = self.conn.execute(
            "SELECT * FROM repair_appointment_parts WHERE appointment_id=? "
            "ORDER BY position", (row["id"],)).fetchall()
        out["parts"] = [dict(p) for p in parts]
        out["status_label"] = {
            "reserved": "待领料", "picked": "已领料",
            "completed": "已完工", "cancelled": "已取消",
        }[row["status"]]
        if row["work_order_id"]:
            wo = self.conn.execute(
                "SELECT id, status, valid_from, valid_until FROM work_orders "
                "WHERE id=?", (row["work_order_id"],)).fetchone()
            out["work_order"] = dict(wo) if wo else None
        else:
            out["work_order"] = None
        # 安全召回对本预约的处置历史(撤销/保留及召回原因), 门店在原预约
        # 详情即可查到; RecallService 未装配时为空数组(独立使用预约层)。
        recall = getattr(self.store, "recall", None)
        out["recall_effects"] = (
            recall.appointment_effects(row["id"]) if recall is not None
            else [])
        return out

    def get_appointment(self, aid: str) -> dict:
        with self.store.lock:
            return self._appointment_view(self._require_appointment(aid))

    def list_appointments(self, bike_id: str | None = None,
                          dealer_id: str | None = None,
                          status: str | None = None) -> list[dict]:
        if status is not None and status not in \
                ("reserved", "picked", "completed", "cancelled"):
            raise ApiError(400, "bad_status",
                           "status 仅支持 reserved/picked/completed/cancelled")
        sql = "SELECT * FROM repair_appointments WHERE 1=1"
        params: list[Any] = []
        if bike_id:
            sql += " AND bike_id=?"
            params.append(bike_id)
        if dealer_id:
            sql += " AND dealer_id=?"
            params.append(dealer_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at DESC, id"
        with self.store.lock:
            rows = self.conn.execute(sql, params).fetchall()
            return [self._appointment_view(r) for r in rows]

    # ----------------------------------------------------- 既有入口守卫
    def guard_event(self, bike_id: str, position: str, serial: str,
                    event_type: str) -> None:
        """拆装前置校验(调用方持锁且尚未写库)。"""
        # 未结束预约覆盖的部位: 禁止经原接口私自拆装(完工走预约专用流程)
        locked = self.conn.execute(
            "SELECT a.id FROM repair_appointments a "
            "JOIN repair_appointment_parts p ON p.appointment_id=a.id "
            "WHERE a.bike_id=? AND a.status IN ('reserved','picked') "
            "AND p.position=? LIMIT 1", (bike_id, position)).fetchone()
        if locked is not None:
            raise ApiError(
                409, "appointment_position_locked",
                f"部位 {position} 属于未结束预约 {locked['id']}, "
                "请通过预约领料/完工流程处理, 不能私自拆装")
        if event_type == "install":
            held = self.conn.execute(
                "SELECT appointment_id FROM repair_serial_holds "
                "WHERE serial=? LIMIT 1", (serial,)).fetchone()
            if held is not None:
                raise ApiError(
                    409, "serial_held_by_appointment",
                    f"序列号 {serial} 已由预约 {held['appointment_id']} 领走, "
                    "只能用于该预约绑定的工单, 不得另作他用")

    def guard_after_stock_change(self) -> None:
        """安装拿走库存后的全局保供校验(同事务内, 失败即回滚)。"""
        self._assert_all_promises_feasible()

    def guard_scrap_serial(self, serial: str) -> None:
        held = self.conn.execute(
            "SELECT appointment_id FROM repair_serial_holds WHERE serial=? "
            "LIMIT 1", (serial,)).fetchone()
        if held is not None:
            raise ApiError(
                409, "serial_held_by_appointment",
                f"序列号 {serial} 已由预约 {held['appointment_id']} 领走, "
                "不能报废")

    def guard_scrap_bike(self, bike_id: str) -> None:
        row = self.conn.execute(
            "SELECT id FROM repair_appointments WHERE bike_id=? "
            "AND status IN ('reserved','picked') LIMIT 1",
            (bike_id,)).fetchone()
        if row is not None:
            raise ApiError(
                409, "appointment_open",
                f"车辆存在未结束预约 {row['id']}, 预约存续期间不能报废整车")

    def guard_close_work_order(self, work_order_id: str) -> None:
        row = self.conn.execute(
            "SELECT id FROM repair_appointments WHERE work_order_id=? "
            "AND status='picked' LIMIT 1", (work_order_id,)).fetchone()
        if row is not None:
            raise ApiError(
                409, "appointment_work_order_busy",
                f"工单已绑定已领料预约 {row['id']}, 请先完工或取消预约, "
                "不能直接关单")
