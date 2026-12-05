"""数据访问层与全部领域规则。

并发模型:
  进程内一把可重入锁 (App 持有), 所有写操作以及发证判定均在锁内完成,
  保证"配件取用、拆换、发证请求并发时针对同一套实际在车零件判定"。
  SQLite 本身开启 WAL 与外键, install_events 上的部分唯一索引从数据库层
  阻止同一个序列号同时 active 装在两辆车上。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    supplier_id TEXT NOT NULL REFERENCES suppliers(id),
    part_name TEXT NOT NULL,
    physical_qty INTEGER NOT NULL CHECK (physical_qty > 0),
    unit_mass REAL NOT NULL CHECK (unit_mass > 0),
    recycled_mass_floor REAL NOT NULL CHECK (recycled_mass_floor >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS serials (
    serial TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id),
    status TEXT NOT NULL DEFAULT 'in_stock'
        CHECK (status IN ('in_stock', 'installed', 'scrapped')),
    bound_declaration_id TEXT REFERENCES declarations(id),
    bound_at TEXT
);

CREATE TABLE IF NOT EXISTS declarations (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id),
    supplier_id TEXT NOT NULL REFERENCES suppliers(id),
    qty INTEGER NOT NULL CHECK (qty > 0),
    origin TEXT NOT NULL,
    recycled_mass REAL NOT NULL CHECK (recycled_mass >= 0),
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    withdrawn INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    CHECK (valid_from <= valid_until)
    -- 再生质量 >= 批次下限的规则在应用层 issue_declaration 中强制
    -- (SQLite 的 CHECK 约束不允许子查询)
);

CREATE TABLE IF NOT EXISTS declaration_serials (
    declaration_id TEXT NOT NULL REFERENCES declarations(id),
    serial TEXT NOT NULL REFERENCES serials(serial),
    PRIMARY KEY (declaration_id, serial)
);

CREATE TABLE IF NOT EXISTS withdrawals (
    id TEXT PRIMARY KEY,
    declaration_id TEXT NOT NULL REFERENCES declarations(id),
    serials_json TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS models (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS model_positions (
    model_id TEXT NOT NULL REFERENCES models(id),
    position TEXT NOT NULL,
    allows_combined INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (model_id, position)
);

CREATE TABLE IF NOT EXISTS assembly_batches (
    id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL REFERENCES models(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bikes (
    id TEXT PRIMARY KEY,
    assembly_batch_id TEXT NOT NULL REFERENCES assembly_batches(id),
    model_id TEXT NOT NULL REFERENCES models(id),
    status TEXT NOT NULL DEFAULT 'in_assembly'
        CHECK (status IN ('in_assembly', 'in_stock', 'sold', 'scrapped')),
    config_version INTEGER NOT NULL DEFAULT 1,
    ever_sold INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS work_orders (
    id TEXT PRIMARY KEY,
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    created_at TEXT NOT NULL,
    CHECK (valid_from <= valid_until)
);

CREATE TABLE IF NOT EXISTS install_events (
    id TEXT PRIMARY KEY,
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    serial TEXT NOT NULL REFERENCES serials(serial),
    position TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('install', 'uninstall')),
    event_time TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    is_backfill INTEGER NOT NULL DEFAULT 0,
    work_order_id TEXT REFERENCES work_orders(id),
    active INTEGER NOT NULL DEFAULT 1
);

-- 同一序列号在任意时刻最多只能有一条 active 的安装记录(即只能在一辆车上)。
-- uninstall 事件不占此约束; 拆下时旧 install 记录 active 置 0。
CREATE UNIQUE INDEX IF NOT EXISTS ux_serial_active
    ON install_events(serial) WHERE active = 1 AND event_type = 'install';

CREATE TABLE IF NOT EXISTS dealers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    target_region TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS region_policies (
    region TEXT PRIMARY KEY,
    min_recycled_ratio REAL NOT NULL CHECK (min_recycled_ratio >= 0
                                           AND min_recycled_ratio <= 1),
    required_positions_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS certifications (
    id TEXT PRIMARY KEY,
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    dealer_id TEXT NOT NULL REFERENCES dealers(id),
    assembly_batch_id TEXT NOT NULL REFERENCES assembly_batches(id),
    config_version INTEGER NOT NULL,
    target_region TEXT,
    min_required_ratio REAL NOT NULL,
    required_positions_json TEXT NOT NULL,
    total_mass REAL NOT NULL,
    recycled_mass REAL NOT NULL,
    recycled_ratio REAL NOT NULL,
    missing_positions_json TEXT NOT NULL,
    position_details_json TEXT NOT NULL,
    granted INTEGER NOT NULL,
    refusal_reasons_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        out = {"error": self.code, "message": self.message}
        if self.details:
            out["details"] = self.details
        return out


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return uuid.uuid4().hex


def parse_ts(value: Any, field: str) -> str:
    """接受 'Z' 结尾的 UTC ISO8601, 规范化输出。"""
    if not isinstance(value, str):
        raise ApiError(400, "bad_time", f"{field} 必须是 ISO8601 字符串")
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(400, "bad_time", f"{field} 时间格式非法: {value}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        # 备件保供预约守卫(AppointmentService 构造时注册)。为 None 时
        # 既有拆装/关单/报废入口行为与原实现完全一致。
        self.repair_guard = None
        # 安全召回守卫(RecallService 构造时注册); 为 None 时无隔离约束。
        self.recall = None
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    # ------------------------------------------------------------------ helpers
    def _get(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def _require(self, table: str, obj_id: str,
                 key: str = "id") -> sqlite3.Row:
        row = self._get(
            f"SELECT * FROM {table} WHERE {key} = ?", (obj_id,))
        if row is None:
            raise ApiError(404, "not_found", f"{table} {obj_id} 不存在")
        return row

    @staticmethod
    def _loads(raw: str | None, default: Any) -> Any:
        return json.loads(raw) if raw else default

    # ------------------------------------------------------------- 主数据录入
    def create_supplier(self, data: dict) -> dict:
        name = data.get("name")
        if not name:
            raise ApiError(400, "missing_field", "name 必填")
        sid = new_id()
        with self.lock:
            try:
                self.conn.execute(
                    "INSERT INTO suppliers(id, name, created_at) VALUES (?,?,?)",
                    (sid, name, now_iso()))
                self.conn.commit()
            except sqlite3.IntegrityError:
                raise ApiError(409, "duplicate", f"供方 {name} 已存在")
        return {"id": sid, "name": name}

    def create_batch(self, data: dict) -> dict:
        supplier_id = data.get("supplier_id")
        part_name = data.get("part_name")
        qty = data.get("physical_qty")
        unit_mass = data.get("unit_mass")
        floor = data.get("recycled_mass_floor", 0)
        if not supplier_id or not part_name:
            raise ApiError(400, "missing_field", "supplier_id 与 part_name 必填")
        if not isinstance(qty, int) or qty <= 0:
            raise ApiError(400, "bad_qty", "physical_qty 必须为正整数")
        if not isinstance(unit_mass, (int, float)) or unit_mass <= 0:
            raise ApiError(400, "bad_mass", "unit_mass 必须为正数")
        if not isinstance(floor, (int, float)) or floor < 0:
            raise ApiError(400, "bad_mass", "recycled_mass_floor 不能为负")
        if floor > unit_mass:
            raise ApiError(400, "bad_mass",
                           "再生质量下限不能超过单位质量(每件再生含量至多 100%)")
        bid = new_id()
        with self.lock:
            self._require("suppliers", supplier_id)
            self.conn.execute(
                """INSERT INTO batches
                   (id, supplier_id, part_name, physical_qty, unit_mass,
                    recycled_mass_floor, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (bid, supplier_id, part_name, qty, unit_mass, floor, now_iso()))
            for i in range(qty):
                serial = f"{bid}-{i + 1:05d}"
                self.conn.execute(
                    "INSERT INTO serials(serial, batch_id) VALUES (?,?)",
                    (serial, bid))
            self.conn.commit()
        return {"id": bid, "supplier_id": supplier_id, "part_name": part_name,
                "physical_qty": qty, "unit_mass": unit_mass,
                "recycled_mass_floor": floor}

    def create_model(self, data: dict) -> dict:
        name = data.get("name")
        positions = data.get("positions")
        if not name or not isinstance(positions, list) or not positions:
            raise ApiError(400, "missing_field",
                           "name 与非空 positions 必填")
        mid = new_id()
        norm: list[dict] = []
        seen: set[str] = set()
        for p in positions:
            if isinstance(p, str):
                p = {"position": p, "allows_combined": False}
            pos = p.get("position")
            combined = 1 if p.get("allows_combined") else 0
            if not pos or pos in seen:
                raise ApiError(400, "bad_position", f"部位非法或重复: {p}")
            seen.add(pos)
            norm.append({"position": pos, "allows_combined": bool(combined)})
        with self.lock:
            try:
                self.conn.execute(
                    "INSERT INTO models(id, name) VALUES (?,?)", (mid, name))
            except sqlite3.IntegrityError:
                raise ApiError(409, "duplicate", f"款型 {name} 已存在")
            for p in norm:
                self.conn.execute(
                    """INSERT INTO model_positions
                       (model_id, position, allows_combined) VALUES (?,?,?)""",
                    (mid, p["position"], 1 if p["allows_combined"] else 0))
            self.conn.commit()
        return {"id": mid, "name": name, "positions": norm}

    def create_assembly_batch(self, data: dict) -> dict:
        model_id = data.get("model_id")
        size = data.get("size", 1)
        if not isinstance(size, int) or size <= 0:
            raise ApiError(400, "bad_size", "size 必须为正整数")
        abid = new_id()
        bike_ids: list[str] = []
        with self.lock:
            self._require("models", model_id)
            self.conn.execute(
                "INSERT INTO assembly_batches(id, model_id, created_at) "
                "VALUES (?,?,?)", (abid, model_id, now_iso()))
            for _ in range(size):
                bike_id = new_id()
                bike_ids.append(bike_id)
                self.conn.execute(
                    """INSERT INTO bikes
                       (id, assembly_batch_id, model_id, created_at)
                       VALUES (?,?,?,?)""",
                    (bike_id, abid, model_id, now_iso()))
            self.conn.commit()
        return {"id": abid, "model_id": model_id, "bike_ids": bike_ids}

    def create_dealer(self, data: dict) -> dict:
        name = data.get("name")
        if not name:
            raise ApiError(400, "missing_field", "name 必填")
        did = new_id()
        with self.lock:
            try:
                self.conn.execute(
                    "INSERT INTO dealers(id, name, target_region, created_at) "
                    "VALUES (?,?,?,?)",
                    (did, name, data.get("target_region"), now_iso()))
            except sqlite3.IntegrityError:
                raise ApiError(409, "duplicate", f"经销商 {name} 已存在")
            self.conn.commit()
        return {"id": did, "name": name,
                "target_region": data.get("target_region")}

    def upsert_region_policy(self, data: dict) -> dict:
        region = data.get("region")
        ratio = data.get("min_recycled_ratio")
        required = data.get("required_positions")
        if not region:
            raise ApiError(400, "missing_field", "region 必填")
        if not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1:
            raise ApiError(400, "bad_ratio",
                           "min_recycled_ratio 必须是 0~1 的数")
        if not isinstance(required, list) or not all(
                isinstance(x, str) for x in required):
            raise ApiError(400, "bad_positions",
                           "required_positions 必须为字符串数组")
        with self.lock:
            self.conn.execute(
                """INSERT INTO region_policies
                   (region, min_recycled_ratio, required_positions_json)
                   VALUES (?,?,?)
                   ON CONFLICT(region) DO UPDATE SET
                     min_recycled_ratio=excluded.min_recycled_ratio,
                     required_positions_json=excluded.required_positions_json""",
                (region, ratio, json.dumps(required)))
            self.conn.commit()
        return {"region": region, "min_recycled_ratio": ratio,
                "required_positions": required}

    # ------------------------------------------------------------- 供方声明
    def issue_declaration(self, data: dict) -> dict:
        """供方只能对自己的批、指定数量和有效期签发, 且凭据只覆盖明确序列号。"""
        batch_id = data.get("batch_id")
        supplier_id = data.get("supplier_id")
        serials = data.get("serials")
        origin = data.get("origin")
        recycled_mass = data.get("recycled_mass")
        valid_from = parse_ts(data.get("valid_from"), "valid_from")
        valid_until = parse_ts(data.get("valid_until"), "valid_until")
        if not origin:
            raise ApiError(400, "missing_field", "origin 必填")
        if not isinstance(serials, list) or not serials:
            raise ApiError(400, "missing_field", "serials 必须为非空数组")
        if len(set(serials)) != len(serials):
            raise ApiError(400, "duplicate_serial", "serials 存在重复")
        if not isinstance(recycled_mass, (int, float)) or recycled_mass < 0:
            raise ApiError(400, "bad_mass", "recycled_mass 非法")
        did = new_id()
        with self.lock:
            batch = self._require("batches", batch_id)
            if batch["supplier_id"] != supplier_id:
                raise ApiError(403, "forbidden_supplier",
                               "供方只能对自己拥有的批签发声明")
            if recycled_mass < batch["recycled_mass_floor"]:
                raise ApiError(400, "below_floor",
                               f"声明再生质量不得低于批次下限 "
                               f"{batch['recycled_mass_floor']}")
            if recycled_mass > batch["unit_mass"]:
                raise ApiError(400, "bad_mass",
                               "单件再生质量不能超过单位质量")
            if len(serials) != data.get("qty", len(serials)):
                raise ApiError(400, "qty_mismatch",
                               "qty 必须与明确列出的序列号数量一致")
            for serial in serials:
                row = self._get("SELECT * FROM serials WHERE serial=?",
                                (serial,))
                if row is None or row["batch_id"] != batch_id:
                    raise ApiError(400, "serial_not_in_batch",
                                   f"序列号 {serial} 不属于该批")
            self.conn.execute(
                """INSERT INTO declarations
                   (id, batch_id, supplier_id, qty, origin, recycled_mass,
                    valid_from, valid_until, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (did, batch_id, supplier_id, len(serials), origin,
                 recycled_mass, valid_from, valid_until, now_iso()))
            self.conn.executemany(
                "INSERT INTO declaration_serials(declaration_id, serial) "
                "VALUES (?,?)", [(did, s) for s in serials])
            self.conn.commit()
        return {"id": did, "batch_id": batch_id, "supplier_id": supplier_id,
                "qty": len(serials), "serials": serials, "origin": origin,
                "recycled_mass": recycled_mass,
                "valid_from": valid_from, "valid_until": valid_until}

    def withdraw_evidence(self, data: dict) -> dict:
        """撤回可只覆盖声明中的部分具体序列号。"""
        declaration_id = data.get("declaration_id")
        serials = data.get("serials")
        if not isinstance(serials, list) or not serials:
            raise ApiError(400, "missing_field", "serials 必须为非空数组")
        wid = new_id()
        with self.lock:
            decl = self._require("declarations", declaration_id)
            covered = {r["serial"] for r in self.conn.execute(
                "SELECT serial FROM declaration_serials WHERE declaration_id=?",
                (declaration_id,))}
            unknown = [s for s in serials if s not in covered]
            if unknown:
                raise ApiError(400, "serial_not_covered",
                               f"序列号不在该声明覆盖范围内: {unknown}")
            self.conn.execute(
                """INSERT INTO withdrawals
                   (id, declaration_id, serials_json, reason, created_at)
                   VALUES (?,?,?,?,?)""",
                (wid, declaration_id, json.dumps(serials),
                 data.get("reason"), now_iso()))
            # 整份撤回仅当覆盖全部序列号; 部分撤回时声明本身保持有效,
            # 序列号级别的有效性在 evidence_for 中通过 withdrawals 判定。
            if set(serials) == covered:
                self.conn.execute(
                    "UPDATE declarations SET withdrawn=1 WHERE id=?",
                    (declaration_id,))
            self.conn.commit()
        return {"id": wid, "declaration_id": declaration_id,
                "serials": serials, "reason": data.get("reason")}

    # ------------------------------------------------------------- 工单
    def create_work_order(self, data: dict) -> dict:
        bike_id = data.get("bike_id")
        valid_from = parse_ts(data.get("valid_from", now_iso()), "valid_from")
        valid_until = parse_ts(data.get("valid_until"), "valid_until")
        wid = new_id()
        with self.lock:
            self._require("bikes", bike_id)
            self.conn.execute(
                """INSERT INTO work_orders
                   (id, bike_id, valid_from, valid_until, created_at)
                   VALUES (?,?,?,?,?)""",
                (wid, bike_id, valid_from, valid_until, now_iso()))
            self.conn.commit()
        return {"id": wid, "bike_id": bike_id,
                "valid_from": valid_from, "valid_until": valid_until}

    def close_work_order(self, work_order_id: str) -> dict:
        with self.lock:
            try:
                self._require("work_orders", work_order_id)
                if self.repair_guard is not None:
                    # 已领料预约绑定的工单在完工前不得经原入口关闭
                    self.repair_guard.guard_close_work_order(work_order_id)
                self.conn.execute(
                    "UPDATE work_orders SET status='closed' WHERE id=?",
                    (work_order_id,))
                self.conn.commit()
            except ApiError:
                self.conn.rollback()
                raise
        return {"id": work_order_id, "status": "closed"}

    # ------------------------------------------------------------- 取用/拆换
    def _active_serials_on_bike(self, bike_id: str) -> set[str]:
        return {r["serial"] for r in self.conn.execute(
            "SELECT serial FROM install_events WHERE bike_id=? AND active=1 "
            "AND event_type='install'", (bike_id,))}

    def _overlap_serials(self, serial: str, event_time: str,
                         is_backfill: bool,
                         exclude_bike: str | None = None) -> list[sqlite3.Row]:
        """该序列号在 event_time 是否处于在装状态(基于完整事件历史,
        可识别补报场景下跨车的时间区间重叠)。

        安装区间 = 每条 install 事件到其之后第一条 uninstall 事件之间;
        无拆下记录则区间延伸至今(active=1)。
        """
        installs = self.conn.execute(
            "SELECT * FROM install_events WHERE serial=? "
            "AND event_type='install' ORDER BY event_time",
            (serial,)).fetchall()
        rows = []
        for ins in installs:
            if exclude_bike and ins["bike_id"] == exclude_bike:
                continue
            uninstall = self.conn.execute(
                "SELECT MIN(event_time) AS t FROM install_events "
                "WHERE serial=? AND bike_id=? AND event_type='uninstall' "
                "AND event_time >= ?",
                (serial, ins["bike_id"], ins["event_time"])).fetchone()
            end = uninstall["t"]  # None = 仍在装
            # 实时取用(非补报)只与"仍在装"的区间冲突; 已结束的历史区间
            # 的结束时刻可能晚于当前时间(补报的未来拆下), 不应误判。
            if not is_backfill and end is not None:
                continue
            if ins["event_time"] <= event_time and (
                    end is None or event_time <= end):
                rows.append(ins)
        return rows

    def report_event(self, data: dict) -> dict:
        with self.lock:
            try:
                bike_id = self._report_event_core(data)
                self.conn.commit()
            except ApiError:
                self.conn.rollback()
                raise
            return self.bike_detail(bike_id)

    def _report_event_core(self, data: dict, *, bypass_guard: bool = False) -> str:
        """拆装领域规则本体; 不提交事务, 返回 bike_id。

        保修/预约等上层服务可在自身事务内复用本方法(bypass_guard=True
        时跳过预约守卫, 因为调用方就是预约流程本身)。调用方负责 commit。
        """
        bike_id = data.get("bike_id")
        serial = data.get("serial")
        position = data.get("position")
        event_type = data.get("event_type", "install")
        work_order_id = data.get("work_order_id")
        recorded_at = now_iso()
        event_time = parse_ts(
            data.get("event_time", recorded_at), "event_time")
        is_backfill = 1 if event_time < recorded_at else 0
        if event_type not in ("install", "uninstall"):
            raise ApiError(400, "bad_event", "event_type 仅支持 install/uninstall")
        guard = None if bypass_guard else self.repair_guard
        bike = self._require("bikes", bike_id)
        srow = self._require("serials", serial, key="serial")
        if bike["status"] == "scrapped":
            raise ApiError(409, "bike_scrapped", "整车已报废, 禁止操作")
        # 款型部位校验
        mpos = self._get(
            "SELECT * FROM model_positions WHERE model_id=? AND position=?",
            (bike["model_id"], position))
        if mpos is None:
            raise ApiError(400, "bad_position",
                           f"款型不存在部位 {position}")
        if guard is not None:
            # 预约承诺保护: 未结束预约覆盖的部位禁止私自拆装;
            # 已被预约占用(hold)的实物不得另作他用。
            guard.guard_event(bike_id, position, serial, event_type)
        active = self._active_serials_on_bike(bike_id)

        # 离线补报: 必须有当时有效工单
        wo = None
        if is_backfill:
            if not work_order_id:
                raise ApiError(400, "work_order_required",
                               "离线补报换件必须提供有效工单")
            wo = self._require("work_orders", work_order_id)
            if wo["bike_id"] != bike_id:
                raise ApiError(400, "work_order_mismatch",
                               "工单不属于该车辆")
            if wo["status"] != "open":
                raise ApiError(409, "work_order_closed", "工单已关闭")
            if not (wo["valid_from"] <= event_time <= wo["valid_until"]):
                raise ApiError(409, "work_order_not_effective",
                               "动作时间不在工单有效期内")

        if event_type == "install":
            # 安全召回隔离优先于一切安装路径(含预约完工内部复用内核):
            # 只要任一召回单仍要求隔离该实物, 普通安装/完工实装均不可用。
            # 拆下(uninstall)不受此限, 且拆下不会解除召回隔离。
            if self.recall is not None:
                self.recall.guard_install(serial)
            if srow["status"] == "scrapped":
                raise ApiError(409, "serial_scrapped",
                               "该序列号已报废, 不可继续使用")
            # 序列号不能同时装在两辆车 (当前快照 + 补报历史时间窗双重检查)
            if serial in active:
                raise ApiError(409, "already_on_bike",
                               "该序列号已装在本车, 需先拆下")
            if self._get(
                    "SELECT 1 FROM install_events WHERE serial=? "
                    "AND active=1 AND event_type='install'",
                    (serial,)) is not None:
                raise ApiError(409, "serial_mounted_elsewhere",
                               "该序列号当前装在另一辆车上, 不得重复安装")
            overlaps = self._overlap_serials(
                serial, event_time, bool(is_backfill), bike_id)
            if overlaps:
                raise ApiError(
                    409, "serial_double_mounted",
                    "补报时间点该序列号正装在其他车上, 序列号不得同时装两辆车")
            # 非合装部位只允许一个在装件
            if not mpos["allows_combined"]:
                occupied = self.conn.execute(
                    "SELECT serial FROM install_events "
                    "WHERE bike_id=? AND position=? AND active=1 "
                    "AND event_type='install'",
                    (bike_id, position)).fetchall()
                if occupied:
                    raise ApiError(409, "position_taken",
                                   f"部位 {position} 不允许合装且已有件 "
                                   f"{occupied[0]['serial']}, 请先拆下")

            eid = new_id()
            self.conn.execute(
                """INSERT INTO install_events
                   (id, bike_id, serial, position, event_type, event_time,
                    recorded_at, is_backfill, work_order_id, active)
                   VALUES (?,?,?,?,?,?,?,?,?,1)""",
                (eid, bike_id, serial, position, "install", event_time,
                 recorded_at, is_backfill, work_order_id))
            self.conn.execute(
                "UPDATE serials SET status='installed' WHERE serial=?",
                (serial,))
            self._bind_on_first_take(serial, event_time)
        else:  # uninstall —— 送修拆下, 序列号回库可再用于另一辆
            if serial not in active:
                raise ApiError(409, "not_on_bike",
                               "该序列号当前不在本车上")
            cur = self._get(
                "SELECT * FROM install_events WHERE serial=? AND active=1 "
                "AND event_type='install'", (serial,))
            if event_time < cur["event_time"]:
                raise ApiError(400, "bad_time",
                               "拆下时间不得早于其安装时间")
            eid = new_id()
            self.conn.execute(
                """INSERT INTO install_events
                   (id, bike_id, serial, position, event_type, event_time,
                    recorded_at, is_backfill, work_order_id, active)
                   VALUES (?,?,?,?,?,?,?,?,?,1)""",
                (eid, bike_id, serial, position, "uninstall", event_time,
                 recorded_at, is_backfill, work_order_id))
            # 关闭对应安装记录的 active 标记, 释放序列号
            self.conn.execute(
                "UPDATE install_events SET active=0 WHERE id=?",
                (cur["id"],))
            self.conn.execute(
                "UPDATE serials SET status='in_stock' WHERE serial=?",
                (serial,))

        # 售出之后换件 -> 可识别的新车配置 (版本递增); 旧售时声明按版本保留
        if bike["ever_sold"]:
            self.conn.execute(
                "UPDATE bikes SET config_version=config_version+1, "
                "status='in_stock' WHERE id=?", (bike_id,))
        if guard is not None and event_type == "install":
            # 安装会从可用库存拿走实物: 若其余未领料预约因此无法同时兑现,
            # 本动作整体回滚(事务由外层 report_event/上层服务负责)。
            guard.guard_after_stock_change()
        return bike_id

    def _bind_on_first_take(self, serial: str, event_time: str) -> None:
        """首次实际取用须落在声明有效期内; 同一序列复用沿用首次凭据。"""
        srow = self._get("SELECT * FROM serials WHERE serial=?", (serial,))
        if srow["bound_declaration_id"] is not None:
            return  # 复用: 沿用首次取用凭据, 不重新绑定
        decl = self.conn.execute(
            """SELECT d.* FROM declarations d
               JOIN declaration_serials ds ON ds.declaration_id=d.id
               WHERE ds.serial=? AND d.withdrawn=0
                 AND d.valid_from <= ? AND d.valid_until >= ?
               ORDER BY d.created_at DESC, d.valid_until DESC""",
            (serial, event_time, event_time)).fetchone()
        if decl is None:
            # 首次取用时无有效声明: 保持未绑定, 证据缺失照零计
            self.conn.execute(
                "UPDATE serials SET bound_at=? WHERE serial=?",
                (event_time, serial))
        else:
            self.conn.execute(
                "UPDATE serials SET bound_declaration_id=?, bound_at=? "
                "WHERE serial=?", (decl["id"], event_time, serial))

    def scrap_serial(self, serial: str) -> dict:
        with self.lock:
            try:
                self._scrap_serial_core(serial)
                self.conn.commit()
            except ApiError:
                self.conn.rollback()
                raise
        return {"serial": serial, "status": "scrapped"}

    def _scrap_serial_core(self, serial: str) -> None:
        """实物报废领域规则本体; 不提交事务, 供召回报废处置在同事务复用。"""
        srow = self._require("serials", serial, key="serial")
        if srow["status"] == "installed":
            raise ApiError(409, "serial_installed",
                           "序列号仍在车上, 须先拆下才能报废")
        if self.repair_guard is not None:
            # 已被预约承诺占用的实物不得报废; 普通在库件报废后还须保证
            # 其余未领料预约仍能同时兑现, 否则拒绝。
            self.repair_guard.guard_scrap_serial(serial)
        self.conn.execute(
            "UPDATE serials SET status='scrapped' WHERE serial=?",
            (serial,))
        if self.repair_guard is not None:
            self.repair_guard.guard_after_stock_change()
        if self.recall is not None:
            # 物理报废是终止处置: 收敛该实物在所有召回单下的隔离行。
            self.recall.on_physical_scrapped(serial)

    def scrap_bike(self, bike_id: str) -> dict:
        with self.lock:
            try:
                bike = self._require("bikes", bike_id)
                if bike["status"] == "scrapped":
                    raise ApiError(409, "already_scrapped", "车辆已报废")
                if self.repair_guard is not None:
                    # 预约存续期间禁止报废预约车辆(未结束预约一律拦截)
                    self.repair_guard.guard_scrap_bike(bike_id)
                for r in self.conn.execute(
                        "SELECT serial FROM install_events "
                        "WHERE bike_id=? AND active=1 AND event_type='install'",
                        (bike_id,)):
                    self.conn.execute(
                        "UPDATE serials SET status='in_stock' WHERE serial=?",
                        (r["serial"],))
                    self.conn.execute(
                        "UPDATE install_events SET active=0 "
                        "WHERE bike_id=? AND active=1 AND event_type='install'",
                        (bike_id,))
                self.conn.execute(
                    "UPDATE bikes SET status='scrapped' WHERE id=?", (bike_id,))
                self.conn.commit()
            except ApiError:
                self.conn.rollback()
                raise
        return {"id": bike_id, "status": "scrapped"}

    # ------------------------------------------------------------- 证据判定
    def evidence_for(self, serial: str) -> dict | None:
        """返回序列号当前有效证据; 撤回按具体序列号部分生效。"""
        srow = self._get("SELECT * FROM serials WHERE serial=?", (serial,))
        if srow is None or srow["bound_declaration_id"] is None:
            return None
        did = srow["bound_declaration_id"]
        decl = self._get("SELECT * FROM declarations WHERE id=?", (did,))
        if decl is None or decl["withdrawn"]:
            return None
        # 序列号级撤回: 任一撤回记录列出该序列号即失效(同批其他件不受影响)
        for r in self.conn.execute(
                "SELECT serials_json FROM withdrawals WHERE declaration_id=?",
                (did,)):
            if serial in self._loads(r["serials_json"], []):
                return None
        return {
            "declaration_id": did,
            "origin": decl["origin"],
            "recycled_mass": decl["recycled_mass"],
            "valid_from": decl["valid_from"],
            "valid_until": decl["valid_until"],
            "bound_at": srow["bound_at"],
        }

    def active_parts(self, bike_id: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT e.serial, e.position, e.event_time AS installed_at,
                      b.unit_mass, b.id AS batch_id, b.part_name,
                      s.bound_declaration_id, b.supplier_id
               FROM install_events e
               JOIN serials s ON s.serial=e.serial
               JOIN batches b ON b.id=s.batch_id
               WHERE e.bike_id=? AND e.active=1
                 AND e.event_type='install'
               ORDER BY e.position, e.serial""", (bike_id,)).fetchall()
        out = []
        for r in rows:
            ev = self.evidence_for(r["serial"])
            out.append({
                "serial": r["serial"],
                "batch_id": r["batch_id"],
                "part_name": r["part_name"],
                "position": r["position"],
                "unit_mass": r["unit_mass"],
                "installed_at": r["installed_at"],
                "evidence": ev,  # None = 缺证, 再生照零计
            })
        return out

    def evaluate_bike(self, bike_id: str, min_ratio: float,
                      required_positions: list[str]) -> dict:
        """针对当前一套实际在车零件做发证判定 (调用方须持锁)。"""
        bike = self._require("bikes", bike_id)
        model_positions = [dict(r) for r in self.conn.execute(
            "SELECT * FROM model_positions WHERE model_id=? ORDER BY position",
            (bike["model_id"],))]
        defined = {p["position"]: p for p in model_positions}
        unknown = [p for p in required_positions if p not in defined]
        if unknown:
            raise ApiError(400, "bad_position",
                           f"所需部位不属于该款型: {unknown}")

        parts = self.active_parts(bike_id)
        by_pos: dict[str, list[dict]] = {}
        for p in parts:
            by_pos.setdefault(p["position"], []).append(p)

        total_mass = round(sum(p["unit_mass"] for p in parts), 6)
        # 声明中的 recycled_mass 是"每件再生材料质量"(质量绝对值),
        # 缺证件按零计但其单位质量仍计入分母。
        recycled_mass = round(sum(
            0 if p["evidence"] is None
            else p["evidence"]["recycled_mass"] for p in parts), 6)
        ratio = round(recycled_mass / total_mass, 6) if total_mass > 0 else 0.0

        position_details: list[dict] = []
        missing_positions: list[str] = []
        refusal: list[str] = []

        for mp in model_positions:
            pos = mp["position"]
            items = by_pos.get(pos, [])
            if not items:
                missing_positions.append(pos)
                position_details.append(
                    {"position": pos, "status": "empty", "serials": [],
                     "origins": []})
                continue
            evidences = [p["evidence"] for p in items]
            pos_missing = [p["serial"] for p in items
                           if p["evidence"] is None]
            origins = sorted({e["origin"] for e in evidences if e})
            if pos_missing:
                missing_positions.append(pos)
                status = "missing_evidence"
            else:
                status = "covered"
            position_details.append({
                "position": pos,
                "status": status,
                "allows_combined": bool(mp["allows_combined"]),
                "serials": [p["serial"] for p in items],
                "missing_serials": pos_missing,
                "origins": origins,
            })

        # 需要声明的部位: 空缺或缺证必拒发
        required_missing = [p for p in required_positions
                            if p in missing_positions
                            or p not in by_pos]
        if required_missing:
            refusal.append(
                "需要声明的部位存在空缺或缺证: " + ", ".join(
                    sorted(set(required_missing))))
        if total_mass == 0:
            refusal.append("车辆没有任何在车零件, 无法发证")
        if ratio + 1e-9 < min_ratio:
            refusal.append(
                f"整车再生材料比例 {ratio:.4f} 低于目标地区最低 "
                f"{min_ratio:.4f}")

        return {
            "bike_id": bike_id,
            "assembly_batch_id": bike["assembly_batch_id"],
            "config_version": bike["config_version"],
            "bike_status": bike["status"],
            "total_mass": total_mass,
            "recycled_mass": recycled_mass,
            "recycled_ratio": ratio,
            "min_required_ratio": min_ratio,
            "required_positions": required_positions,
            "missing_positions": sorted(set(missing_positions)),
            "position_details": position_details,
            "parts": parts,
            "granted": not refusal,
            "refusal_reasons": refusal,
        }

    def request_certification(self, data: dict) -> dict:
        bike_id = data.get("bike_id")
        dealer_id = data.get("dealer_id")
        if not bike_id or not dealer_id:
            raise ApiError(400, "missing_field", "bike_id 与 dealer_id 必填")
        with self.lock:
            self._require("dealers", dealer_id)
            bike = self._require("bikes", bike_id)
            if bike["status"] == "scrapped":
                raise ApiError(409, "bike_scrapped", "整车已报废, 不能发证")

            region = data.get("target_region")
            if region:
                policy = self._get(
                    "SELECT * FROM region_policies WHERE region=?", (region,))
                if policy is None:
                    raise ApiError(404, "policy_not_found",
                                   f"目标地区 {region} 未配置政策")
                min_ratio = policy["min_recycled_ratio"]
                required = self._loads(
                    policy["required_positions_json"], [])
            else:
                min_ratio = data.get("min_recycled_ratio", 0)
                required = data.get("required_positions", [])
                if not isinstance(min_ratio, (int, float)) \
                        or not 0 <= min_ratio <= 1:
                    raise ApiError(400, "bad_ratio", "比例须为 0~1")
                if not isinstance(required, list):
                    raise ApiError(400, "bad_positions",
                                   "required_positions 须为数组")

            # 同一把锁内对当前在车零件快照做判定
            result = self.evaluate_bike(bike_id, min_ratio, required)
            cid = new_id()
            self.conn.execute(
                """INSERT INTO certifications
                   (id, bike_id, dealer_id, assembly_batch_id, config_version,
                    target_region, min_required_ratio, required_positions_json,
                    total_mass, recycled_mass, recycled_ratio,
                    missing_positions_json, position_details_json, granted,
                    refusal_reasons_json, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, bike_id, dealer_id, result["assembly_batch_id"],
                 result["config_version"], region, min_ratio,
                 json.dumps(required), result["total_mass"],
                 result["recycled_mass"], result["recycled_ratio"],
                 json.dumps(result["missing_positions"]),
                 json.dumps(result["position_details"], ensure_ascii=False),
                 1 if result["granted"] else 0,
                 json.dumps(result["refusal_reasons"], ensure_ascii=False),
                 now_iso()))
            if result["granted"] and not bike["ever_sold"]:
                # 首次发证即售出; 之后换件会生成新版本
                self.conn.execute(
                    "UPDATE bikes SET status='sold', ever_sold=1 WHERE id=?",
                    (bike_id,))
            self.conn.commit()
            result["id"] = cid
            result["dealer_id"] = dealer_id
            result["target_region"] = region
            return result

    # ------------------------------------------------------------- 查询
    def bike_detail(self, bike_id: str) -> dict:
        with self.lock:
            bike = self._require("bikes", bike_id)
            parts = self.active_parts(bike_id)
            certs = self.conn.execute(
                "SELECT id, config_version, granted, target_region, "
                "recycled_ratio, created_at FROM certifications "
                "WHERE bike_id=? ORDER BY created_at", (bike_id,)).fetchall()
            return {
                "id": bike["id"],
                "assembly_batch_id": bike["assembly_batch_id"],
                "model_id": bike["model_id"],
                "status": bike["status"],
                "config_version": bike["config_version"],
                "ever_sold": bool(bike["ever_sold"]),
                "active_parts": parts,
                "certifications": [dict(c) for c in certs],
            }

    def list_assembly_batch(self, abid: str) -> dict:
        with self.lock:
            ab = self._require("assembly_batches", abid)
            bikes = [dict(r) for r in self.conn.execute(
                "SELECT id, status, config_version, ever_sold FROM bikes "
                "WHERE assembly_batch_id=? ORDER BY id", (abid,))]
            for b in bikes:
                b["ever_sold"] = bool(b["ever_sold"])
            return {"id": abid, "model_id": ab["model_id"], "bikes": bikes}

    def certifiability(self, bike_id: str, region: str | None,
                       min_ratio: float | None,
                       required: list[str] | None) -> dict:
        with self.lock:
            if region:
                policy = self._get(
                    "SELECT * FROM region_policies WHERE region=?", (region,))
                if policy is None:
                    raise ApiError(404, "policy_not_found",
                                   f"目标地区 {region} 未配置政策")
                min_ratio = policy["min_recycled_ratio"]
                required = self._loads(policy["required_positions_json"], [])
            else:
                min_ratio = 0 if min_ratio is None else min_ratio
                required = required or []
            return self.evaluate_bike(bike_id, min_ratio, required)

    def list_certifications(self, dealer_id: str | None,
                            bike_id: str | None,
                            granted: int | None) -> list[dict]:
        sql = ("SELECT c.*, d.name AS dealer_name FROM certifications c "
               "JOIN dealers d ON d.id=c.dealer_id WHERE 1=1")
        params: list[Any] = []
        if dealer_id:
            sql += " AND c.dealer_id=?"
            params.append(dealer_id)
        if bike_id:
            sql += " AND c.bike_id=?"
            params.append(bike_id)
        if granted is not None:
            sql += " AND c.granted=?"
            params.append(granted)
        sql += " ORDER BY c.created_at DESC"
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                for k in ("required_positions_json", "missing_positions_json",
                          "position_details_json", "refusal_reasons_json"):
                    d[k.replace("_json", "")] = self._loads(d.pop(k), [])
                d["granted"] = bool(d["granted"])
                out.append(d)
            return out

    def list_serials(self, batch_id: str) -> dict:
        with self.lock:
            self._require("batches", batch_id)
            rows = self.conn.execute(
                "SELECT serial, status, bound_declaration_id, bound_at "
                "FROM serials WHERE batch_id=? ORDER BY serial",
                (batch_id,)).fetchall()
            return {"batch_id": batch_id, "serials": [dict(r) for r in rows]}

    def list_declarations(self, batch_id: str) -> dict:
        with self.lock:
            self._require("batches", batch_id)
            rows = self.conn.execute(
                "SELECT d.*, GROUP_CONCAT(ds.serial) AS serials "
                "FROM declarations d "
                "JOIN declaration_serials ds ON ds.declaration_id=d.id "
                "WHERE d.batch_id=? GROUP BY d.id ORDER BY d.created_at",
                (batch_id,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["serials"] = (d.pop("serials") or "").split(",")
                d["withdrawn"] = bool(d["withdrawn"])
                out.append(d)
            return {"batch_id": batch_id, "declarations": out}
