"""保修结算领域层: 索赔凭证校验、供应商/品牌分摊、结算单与本地回执。

全部金额使用整数分 (cents)。并发模型与 bike_cert.db 一致:
  所有写操作在 Store 的同一把可重入锁内串行完成, 每个业务动作一个 SQLite
  事务; 业务编号去重表与部分唯一索引在数据库层兜底。状态全部落盘,
  进程重启后可继续对账。

业务口径(与题目逐条对应):
  * 索赔 = 一张已关工单 + 一家经销商 + 一对归属该工单的拆/装记录
    (旧件拆下 uninstall、不同序列新件装上 install, 同车同部位,
     时间均在工单有效期内且拆 <= 装; 每条记录至多被一笔索赔占用)。
  * 财务先登记 (旧件供应商, UTC 维修月份) 的万分比分担比例与当月责任上限;
    该组首笔索赔核准后条件锁定。
  * 组内按 (新件实际安装时间, 安装记录编号) 升序分配额度:
    供应商承担 min(floor(核准金额*ratio_bp/10000), 剩余额度),
    品牌承担余额。迟报/更正/撤销都按原维修月份对全组重新确定性分摊,
    连带改变后续索赔的分摊。
  * 结算单按 (付款方, 维修月份) 签发; 每行差额 = 该付款方当前应承担 -
    此前成功入账净额, 仅非零差额出单; 单上金额与依据签发即冻结。
  * 每个 (付款方, 月份) 至多一张未结案单; 每行一项成功/失败回执结案:
    成功按原单行有符号金额入总账, 失败释放; 全部行结案后才能再签发。
  * 签发与回执均以业务编号幂等: 同编号同内容原样返回原结果,
    同编号不同内容拒绝。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .db import ApiError, new_id, now_iso

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
BRAND_PAYER = "BRAND"
BRAND_PAYER_NAME = "品牌方"

_IDEM_NEW = object()

WARRANTY_SCHEMA = """
CREATE TABLE IF NOT EXISTS warranty_group_rules (
    supplier_id TEXT NOT NULL REFERENCES suppliers(id),
    month TEXT NOT NULL,                      -- UTC YYYY-MM, 新件实际安装所在月
    ratio_bp INTEGER NOT NULL CHECK (ratio_bp >= 0 AND ratio_bp <= 10000),
    cap_cents INTEGER NOT NULL CHECK (cap_cents >= 0),
    locked INTEGER NOT NULL DEFAULT 0,
    locked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (supplier_id, month)
);

CREATE TABLE IF NOT EXISTS warranty_claims (
    id TEXT PRIMARY KEY,
    business_id TEXT,
    work_order_id TEXT NOT NULL REFERENCES work_orders(id),
    dealer_id TEXT NOT NULL REFERENCES dealers(id),
    old_event_id TEXT NOT NULL REFERENCES install_events(id),  -- 拆下记录
    new_event_id TEXT NOT NULL REFERENCES install_events(id),  -- 新件安装记录
    old_serial TEXT NOT NULL,
    new_serial TEXT NOT NULL,
    old_supplier_id TEXT NOT NULL REFERENCES suppliers(id),   -- 旧件供应商(分组依据)
    position TEXT NOT NULL,
    repair_month TEXT NOT NULL,                               -- 新件安装 UTC 月
    old_remove_time TEXT NOT NULL,
    new_install_time TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'submitted'
        CHECK (status IN ('submitted', 'approved', 'revoked')),
    current_revision INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    -- 每条换件记录只可用于一笔索赔(含已撤销索赔: 凭证仍归原索赔)
    UNIQUE (old_event_id),
    UNIQUE (new_event_id)
);
CREATE INDEX IF NOT EXISTS ix_wc_group
    ON warranty_claims(old_supplier_id, repair_month, status,
                       new_install_time, new_event_id);
CREATE INDEX IF NOT EXISTS ix_wc_dealer ON warranty_claims(dealer_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_wc_business
    ON warranty_claims(business_id) WHERE business_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS warranty_claim_revisions (
    id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES warranty_claims(id),
    revision_no INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('approve', 'correct', 'revoke')),
    amount_cents INTEGER,                    -- revoke 时为 NULL
    base_revision INTEGER NOT NULL DEFAULT 0,
    business_id TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (claim_id, revision_no)
);

CREATE TABLE IF NOT EXISTS warranty_idempotency (
    scope TEXT NOT NULL,                    -- claim_submit/claim_approve/...
    business_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, business_id)
);

CREATE TABLE IF NOT EXISTS warranty_statements (
    id TEXT PRIMARY KEY,
    issue_business_id TEXT NOT NULL UNIQUE,
    payer_type TEXT NOT NULL CHECK (payer_type IN ('supplier', 'brand')),
    payer_id TEXT NOT NULL,                  -- 供应商 id 或 'BRAND'
    month TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'closed')),
    total_line_cents INTEGER NOT NULL,       -- 各行有符号差额之和
    line_count INTEGER NOT NULL,
    allocation_snapshot_json TEXT NOT NULL,  -- 签发时刻全量分摊依据(冻结)
    created_at TEXT NOT NULL,
    closed_at TEXT
);
-- 每个付款方每月至多一张待确认单(数据库层硬约束, 并发签发兜底)
CREATE UNIQUE INDEX IF NOT EXISTS ux_ws_open
    ON warranty_statements(payer_type, payer_id, month) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS warranty_statement_lines (
    id TEXT PRIMARY KEY,
    statement_id TEXT NOT NULL REFERENCES warranty_statements(id),
    line_no INTEGER NOT NULL,
    claim_id TEXT NOT NULL REFERENCES warranty_claims(id),
    dealer_id TEXT NOT NULL REFERENCES dealers(id),   -- 收款经销商(冻结)
    payer_type TEXT NOT NULL,
    payer_id TEXT NOT NULL,
    month TEXT NOT NULL,
    revision_no INTEGER NOT NULL,            -- 签发时索赔依据的修订号
    claim_amount_cents INTEGER NOT NULL,     -- 签发时核准金额(非负)
    share_cents INTEGER NOT NULL,            -- 签发时该付款方当前应承担(非负)
    posted_before_cents INTEGER NOT NULL,    -- 签发前该付款方成功入账净额(有符号)
    amount_cents INTEGER NOT NULL,           -- 本行差额(有符号, 必非零)
    basis_json TEXT NOT NULL,                -- 分摊依据快照(比例/额度/顺序轨迹)
    receipt_id TEXT,
    receipt_result TEXT CHECK (receipt_result IN ('success', 'failed')),
    receipt_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (statement_id, line_no),
    UNIQUE (statement_id, claim_id)
);
CREATE INDEX IF NOT EXISTS ix_wsl_claim_payer
    ON warranty_statement_lines(claim_id, payer_type, payer_id);

CREATE TABLE IF NOT EXISTS warranty_receipts (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL UNIQUE,        -- 回执业务编号
    line_id TEXT NOT NULL UNIQUE REFERENCES warranty_statement_lines(id),
    result TEXT NOT NULL CHECK (result IN ('success', 'failed')),
    amount_cents INTEGER NOT NULL,           -- 原单行金额(有符号)
    note TEXT,
    created_at TEXT NOT NULL
);

-- 成功回执对应的入账总账: 每条成功行一笔, 金额按原单行有符号金额入账
CREATE TABLE IF NOT EXISTS warranty_postings (
    id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES warranty_claims(id),
    payer_type TEXT NOT NULL,
    payer_id TEXT NOT NULL,
    line_id TEXT NOT NULL UNIQUE REFERENCES warranty_statement_lines(id),
    receipt_business_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    posted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_wp_claim_payer
    ON warranty_postings(claim_id, payer_type, payer_id);
"""


# --------------------------------------------------------------------------- 纯函数
def parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def month_of_iso(value: str) -> str:
    """ISO8601 时间(可带时区) -> UTC YYYY-MM。"""
    return parse_dt(value).strftime("%Y-%m")


def valid_month(value: Any) -> str:
    if not isinstance(value, str) or not MONTH_RE.match(value):
        raise ApiError(400, "bad_month", f"month 必须是 YYYY-MM(UTC 月份): {value!r}")
    return value


def nonneg_cents(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "bad_amount", f"{field} 必须是整数分(非负整数)")
    if value < 0:
        raise ApiError(400, "bad_amount", f"{field} 不能为负数")
    return value


def ratio_bp_value(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not (0 <= value <= 10000):
        raise ApiError(400, "bad_ratio", "ratio_bp 必须是 0~10000 的整数(整数万分比)")
    return value


def canonical_hash(data: dict) -> str:
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def allocate_group(ordered: list[dict], ratio_bp: int,
                   cap_cents: int) -> dict[str, dict]:
    """按顺序把当月额度分配给组内索赔。

    ordered 每项含 id 与 amount_cents, 顺序必须已是
    (新件实际安装时间, 安装记录编号) 升序。
    返回 {claim_id: 分摊轨迹}; 供应商份额 =
    min(floor(amount*ratio_bp/10000), 剩余额度), 品牌承担余额。
    """
    remaining = cap_cents
    out: dict[str, dict] = {}
    for order, item in enumerate(ordered):
        amount = item["amount_cents"]
        nominal = (amount * ratio_bp) // 10000  # 向下取整
        before = remaining
        supplier = nominal if nominal < remaining else remaining  # min
        remaining -= supplier
        out[item["id"]] = {
            "order_index": order,
            "amount_cents": amount,
            "ratio_bp": ratio_bp,
            "cap_cents": cap_cents,
            "nominal_supplier_cents": nominal,
            "cap_remaining_before_cents": before,
            "supplier_cents": supplier,
            "brand_cents": amount - supplier,
            "cap_remaining_after_cents": remaining,
            "cap_binding": nominal > before,
        }
    return out


# --------------------------------------------------------------------------- 服务
class WarrantyService:
    def __init__(self, store: Any):
        self.store = store
        self.conn = store.conn
        self.conn.executescript(WARRANTY_SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------ 基础工具
    def _require_supplier(self, supplier_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"供应商 {supplier_id} 不存在")
        return row

    def _require_dealer(self, dealer_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM dealers WHERE id=?", (dealer_id,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"经销商 {dealer_id} 不存在")
        return row

    def _require_claim(self, cid: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM warranty_claims WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"索赔 {cid} 不存在")
        return row

    def _idem_get(self, scope: str, biz: str, data: dict) -> Any:
        """返回缓存响应 dict; 无记录返回 _IDEM_NEW; 同编号异内容拒绝。"""
        row = self.conn.execute(
            "SELECT request_hash, response_json FROM warranty_idempotency "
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
            "INSERT INTO warranty_idempotency"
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

    def _posted_total(self, claim_id: str, payer_type: str,
                      payer_id: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS s FROM warranty_postings "
            "WHERE claim_id=? AND payer_type=? AND payer_id=?",
            (claim_id, payer_type, payer_id)).fetchone()
        return int(row["s"])

    # ------------------------------------------------------------ 工单事件查询
    def get_work_order(self, wid: str) -> dict:
        with self.store.lock:
            row = self.conn.execute(
                "SELECT * FROM work_orders WHERE id=?", (wid,)).fetchone()
            if row is None:
                raise ApiError(404, "not_found", f"工单 {wid} 不存在")
            return dict(row)

    def list_work_order_events(self, wid: str) -> dict:
        """返回归属该工单的全部拆装记录(含记录编号), 供索赔录入引用。"""
        with self.store.lock:
            wo = self.conn.execute(
                "SELECT * FROM work_orders WHERE id=?", (wid,)).fetchone()
            if wo is None:
                raise ApiError(404, "not_found", f"工单 {wid} 不存在")
            rows = self.conn.execute(
                "SELECT * FROM install_events WHERE work_order_id=? "
                "ORDER BY event_time ASC, id ASC", (wid,)).fetchall()
            return {"work_order": dict(wo),
                    "events": [dict(r) for r in rows]}

    # ------------------------------------------------------------ 分组条件
    def register_group_rule(self, data: dict) -> dict:
        supplier_id = data.get("supplier_id")
        month = valid_month(data.get("month"))
        ratio_bp = ratio_bp_value(data.get("ratio_bp"))
        cap_cents = nonneg_cents(data.get("cap_cents"), "cap_cents")
        with self.store.lock:
            try:
                self._require_supplier(supplier_id)
                row = self.conn.execute(
                    "SELECT * FROM warranty_group_rules "
                    "WHERE supplier_id=? AND month=?",
                    (supplier_id, month)).fetchone()
                ts = now_iso()
                if row is not None and row["locked"]:
                    raise ApiError(
                        409, "group_locked",
                        f"供应商 {supplier_id} {month} 的分担比例/额度已随首笔"
                        f"索赔核准锁定(locked_at={row['locked_at']}), 不可更改")
                if row is None:
                    self.conn.execute(
                        "INSERT INTO warranty_group_rules"
                        "(supplier_id, month, ratio_bp, cap_cents, locked, "
                        " created_at, updated_at) VALUES (?,?,?,? ,0,?,?)",
                        (supplier_id, month, ratio_bp, cap_cents, ts, ts))
                else:
                    self.conn.execute(
                        "UPDATE warranty_group_rules SET ratio_bp=?, cap_cents=?, "
                        "updated_at=? WHERE supplier_id=? AND month=?",
                        (ratio_bp, cap_cents, ts, supplier_id, month))
                self.conn.commit()
            except ApiError:
                self.conn.rollback()
                raise
            out = self.conn.execute(
                "SELECT * FROM warranty_group_rules WHERE supplier_id=? AND month=?",
                (supplier_id, month)).fetchone()
            return dict(out)

    def list_group_rules(self, month: str | None = None) -> list[dict]:
        sql = ("SELECT g.*, s.name AS supplier_name FROM warranty_group_rules g "
               "JOIN suppliers s ON s.id=g.supplier_id")
        params: list[Any] = []
        if month:
            sql += " WHERE g.month=?"
            params.append(valid_month(month))
        sql += " ORDER BY g.month, g.supplier_id"
        with self.store.lock:
            rows = self.conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------ 索赔录入
    def submit_claim(self, data: dict) -> dict:
        wo_id = data.get("work_order_id")
        dealer_id = data.get("dealer_id")
        old_eid = data.get("old_event_id")
        new_eid = data.get("new_event_id")
        biz = self._biz_id(data)
        if not wo_id or not dealer_id or not old_eid or not new_eid:
            raise ApiError(400, "missing_field",
                           "work_order_id/dealer_id/old_event_id/new_event_id 必填")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("claim_submit", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay

                wo = self.conn.execute(
                    "SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
                if wo is None:
                    raise ApiError(404, "not_found", f"工单 {wo_id} 不存在")
                self._require_dealer(dealer_id)
                old = self.conn.execute(
                    "SELECT * FROM install_events WHERE id=?",
                    (old_eid,)).fetchone()
                new = self.conn.execute(
                    "SELECT * FROM install_events WHERE id=?",
                    (new_eid,)).fetchone()
                if old is None:
                    raise ApiError(404, "not_found",
                                   f"拆下记录 {old_eid} 不存在")
                if new is None:
                    raise ApiError(404, "not_found",
                                   f"安装记录 {new_eid} 不存在")

                # 记录类型: 旧件必须是拆下, 新件必须是安装
                if old["event_type"] != "uninstall":
                    raise ApiError(400, "bad_evidence",
                                   "old_event_id 必须指向 uninstall(旧件拆下)记录")
                if new["event_type"] != "install":
                    raise ApiError(400, "bad_evidence",
                                   "new_event_id 必须指向 install(新件装上)记录")
                if old_eid == new_eid:
                    raise ApiError(400, "bad_evidence", "拆/装必须是两条不同记录")

                # 两条记录均归属该工单
                if old["work_order_id"] != wo_id \
                        or new["work_order_id"] != wo_id:
                    raise ApiError(
                        400, "event_work_order_mismatch",
                        "两条换件记录都必须归属该工单(上报事件时携带 "
                        "work_order_id)")
                # 均发生在工单所指车辆
                if old["bike_id"] != wo["bike_id"] \
                        or new["bike_id"] != wo["bike_id"]:
                    raise ApiError(400, "event_bike_mismatch",
                                   "换件记录必须发生在工单所指车辆上")
                # 同一部位
                if old["position"] != new["position"]:
                    raise ApiError(400, "position_mismatch",
                                   f"拆件部位 {old['position']} 与装件部位 "
                                   f"{new['position']} 不一致, 须为同一部位")
                # 不同序列
                if old["serial"] == new["serial"]:
                    raise ApiError(400, "same_serial",
                                   "旧件拆下与新件装上必须是不同序列号")
                # 工单已关
                if wo["status"] != "closed":
                    raise ApiError(409, "work_order_not_closed",
                                   "索赔对应的维修工单必须已关闭")
                # 实际时间均在工单有效期内
                wf, wu = parse_dt(wo["valid_from"]), parse_dt(wo["valid_until"])
                ot, nt = parse_dt(old["event_time"]), parse_dt(new["event_time"])
                if not (wf <= ot <= wu and wf <= nt <= wu):
                    raise ApiError(409, "event_outside_work_order",
                                   "拆/装实际时间都必须落在工单有效期内")
                # 拆件不得晚于装件
                if ot > nt:
                    raise ApiError(400, "time_order",
                                   "拆件时间不得晚于装件时间")
                # 旧件在同部位确有早于拆下的实装记录(换件链条完整)
                mounted = self.conn.execute(
                    "SELECT 1 FROM install_events WHERE serial=? AND bike_id=? "
                    "AND position=? AND event_type='install' "
                    "AND event_time <= ? LIMIT 1",
                    (old["serial"], wo["bike_id"], old["position"],
                     old["event_time"])).fetchone()
                if mounted is None:
                    raise ApiError(400, "old_part_not_installed",
                                   "旧件在该部位没有不晚于拆下时间的实装记录")
                # 每条记录只可用于一笔索赔
                used = self.conn.execute(
                    "SELECT id FROM warranty_claims "
                    "WHERE old_event_id=? OR new_event_id=? LIMIT 1",
                    (old_eid, new_eid)).fetchone()
                if used is not None:
                    raise ApiError(409, "event_already_used",
                                   f"换件记录已用于索赔 {used['id']}, "
                                   "每条记录只能用于一笔索赔")

                sup = self.conn.execute(
                    "SELECT b.supplier_id FROM serials s "
                    "JOIN batches b ON b.id=s.batch_id WHERE s.serial=?",
                    (old["serial"],)).fetchone()
                if sup is None:
                    raise ApiError(500, "data_error",
                                   f"旧件序列号 {old['serial']} 缺少批次归属")
                repair_month = month_of_iso(new["event_time"])

                cid = new_id()
                ts = now_iso()
                try:
                    self.conn.execute(
                        """INSERT INTO warranty_claims
                           (id, business_id, work_order_id, dealer_id,
                            old_event_id, new_event_id, old_serial, new_serial,
                            old_supplier_id, position, repair_month,
                            old_remove_time, new_install_time, status,
                            current_revision, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'submitted', 0, ?)""",
                        (cid, biz, wo_id, dealer_id, old_eid, new_eid,
                         old["serial"], new["serial"], sup["supplier_id"],
                         old["position"], repair_month, old["event_time"],
                         new["event_time"], ts))
                except sqlite3.IntegrityError:
                    raise ApiError(409, "event_already_used",
                                   "换件记录已被其他索赔占用(唯一约束)")
                resp = self.get_claim(cid)
                if biz is not None:
                    self._idem_put("claim_submit", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict", "并发写入冲突, 请重试")

    # ------------------------------------------------------------ 核准/更正/撤销
    def approve_claim(self, cid: str, data: dict) -> dict:
        amount = nonneg_cents(data.get("amount_cents"), "amount_cents")
        biz = self._biz_id(data)
        note = data.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError(400, "bad_note", "note 必须是字符串")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("claim_approve", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                claim = self._require_claim(cid)
                if claim["status"] != "submitted":
                    raise ApiError(
                        409, "claim_not_submitted",
                        f"索赔当前状态为 {claim['status']}; 仅待核准索赔可核准, "
                        "已核准金额变更请走更正, 已撤销索赔不可再核准")
                rule = self.conn.execute(
                    "SELECT * FROM warranty_group_rules "
                    "WHERE supplier_id=? AND month=?",
                    (claim["old_supplier_id"], claim["repair_month"])).fetchone()
                if rule is None:
                    raise ApiError(
                        400, "group_rule_missing",
                        f"请先为旧件供应商 {claim['old_supplier_id']} "
                        f"{claim['repair_month']} 登记 ratio_bp/cap_cents")
                ts = now_iso()
                # 首笔索赔核准 -> 该组条件锁定
                if not rule["locked"]:
                    self.conn.execute(
                        "UPDATE warranty_group_rules SET locked=1, locked_at=?, "
                        "updated_at=? WHERE supplier_id=? AND month=?",
                        (ts, ts, claim["old_supplier_id"],
                         claim["repair_month"]))
                rev_no = claim["current_revision"] + 1
                self.conn.execute(
                    """INSERT INTO warranty_claim_revisions
                       (id, claim_id, revision_no, kind, amount_cents,
                        base_revision, business_id, note, created_at)
                       VALUES (?,?,?,'approve',?,0,?,?,?)""",
                    (new_id(), cid, rev_no, amount, biz, note, ts))
                self.conn.execute(
                    "UPDATE warranty_claims SET status='approved', "
                    "current_revision=? WHERE id=?", (rev_no, cid))
                resp = self.get_claim(cid)
                if biz is not None:
                    self._idem_put("claim_approve", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    def correct_claim(self, cid: str, data: dict) -> dict:
        amount = nonneg_cents(data.get("amount_cents"), "amount_cents")
        base = data.get("base_revision")
        if isinstance(base, bool) or not isinstance(base, int):
            raise ApiError(400, "missing_base_revision",
                           "更正必须指明所依据的当前修订 base_revision(整数)")
        biz = self._biz_id(data)
        note = data.get("note")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("claim_correct", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                claim = self._require_claim(cid)
                if claim["status"] != "approved":
                    raise ApiError(409, "claim_not_approved",
                                   f"索赔当前状态 {claim['status']}, "
                                   "只有已核准索赔可以更正金额")
                if base != claim["current_revision"]:
                    raise ApiError(
                        409, "revision_conflict",
                        f"更正依据修订 {base} 不是当前修订 "
                        f"{claim['current_revision']}, 请刷新索赔后基于最新修订提交")
                ts = now_iso()
                rev_no = claim["current_revision"] + 1
                self.conn.execute(
                    """INSERT INTO warranty_claim_revisions
                       (id, claim_id, revision_no, kind, amount_cents,
                        base_revision, business_id, note, created_at)
                       VALUES (?,?,?,'correct',?,?,?,?,?)""",
                    (new_id(), cid, rev_no, amount, base, biz, note, ts))
                self.conn.execute(
                    "UPDATE warranty_claims SET current_revision=? WHERE id=?",
                    (rev_no, cid))
                resp = self.get_claim(cid)
                if biz is not None:
                    self._idem_put("claim_correct", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    def revoke_claim(self, cid: str, data: dict | None = None) -> dict:
        data = data or {}
        base = data.get("base_revision")
        biz = self._biz_id(data)
        note = data.get("note")
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("claim_revoke", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                claim = self._require_claim(cid)
                if claim["status"] != "approved":
                    raise ApiError(409, "claim_not_approved",
                                   f"索赔当前状态 {claim['status']}, "
                                   "只有已核准索赔可以撤销")
                cur = claim["current_revision"]
                if base is not None and (
                        isinstance(base, bool) or not isinstance(base, int)
                        or base != cur):
                    raise ApiError(
                        409, "revision_conflict",
                        f"撤销依据修订 {base} 不是当前修订 {cur}")
                ts = now_iso()
                rev_no = cur + 1
                self.conn.execute(
                    """INSERT INTO warranty_claim_revisions
                       (id, claim_id, revision_no, kind, amount_cents,
                        base_revision, business_id, note, created_at)
                       VALUES (?,?,?,'revoke',NULL,?,?,?,?)""",
                    (new_id(), cid, rev_no, base if base is not None else cur,
                     biz, note, ts))
                # 撤销后原记录与凭证全部保留, 索赔状态置 revoked, 不再参与分摊
                self.conn.execute(
                    "UPDATE warranty_claims SET status='revoked', "
                    "current_revision=?, revoked_at=? WHERE id=?",
                    (rev_no, ts, cid))
                resp = self.get_claim(cid)
                if biz is not None:
                    self._idem_put("claim_revoke", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 分摊计算
    def _effective_group_claims(self, supplier_id: str,
                                month: str) -> list[sqlite3.Row]:
        """组内在效(已核准未撤销)索赔, 按安装时间/安装记录编号升序。"""
        return self.conn.execute(
            """SELECT c.id, c.dealer_id, c.work_order_id, c.position,
                      c.old_serial, c.new_serial, c.new_event_id,
                      c.new_install_time, c.current_revision,
                      r.amount_cents AS amount_cents
               FROM warranty_claims c
               JOIN warranty_claim_revisions r
                 ON r.claim_id = c.id AND r.revision_no = c.current_revision
               WHERE c.status='approved' AND c.old_supplier_id=?
                 AND c.repair_month=?
               ORDER BY c.new_install_time ASC, c.new_event_id ASC""",
            (supplier_id, month)).fetchall()

    def compute_month_allocation(self, month: str) -> dict:
        """对一个维修月份做全量确定性分摊(调用方须持锁)。"""
        groups: dict[str, dict] = {}
        grow = self.conn.execute(
            "SELECT DISTINCT old_supplier_id FROM warranty_claims "
            "WHERE repair_month=? AND status='approved'", (month,)).fetchall()
        brand_share: dict[str, int] = {}
        claim_group: dict[str, str] = {}
        for g in grow:
            sid = g["old_supplier_id"]
            rule = self.conn.execute(
                "SELECT * FROM warranty_group_rules WHERE supplier_id=? AND month=?",
                (sid, month)).fetchone()
            if rule is None:
                # 核准路径强制要求规则存在, 这里只可能是数据异常
                raise ApiError(500, "rule_missing",
                               f"组 {sid}/{month} 缺少分担条件")
            claims = self._effective_group_claims(sid, month)
            ordered = [{"id": c["id"], "amount_cents": int(c["amount_cents"])}
                       for c in claims]
            alloc = allocate_group(ordered, int(rule["ratio_bp"]),
                                  int(rule["cap_cents"]))
            groups[sid] = {"rule": dict(rule),
                           "claims": [dict(c) for c in claims],
                           "alloc": alloc}
            for c in claims:
                brand_share[c["id"]] = alloc[c["id"]]["brand_cents"]
                claim_group[c["id"]] = sid
        return {"month": month, "groups": groups,
                "brand_share": brand_share, "claim_group": claim_group}

    # ------------------------------------------------------------ 结算单签发
    def issue_statement(self, data: dict) -> dict:
        biz = self._biz_id(data)
        if biz is None:
            raise ApiError(400, "missing_business_id",
                           "签发结算单必须提供业务编号 business_id 用于去重")
        ptype = data.get("payer_type")
        if ptype not in ("supplier", "brand"):
            raise ApiError(400, "bad_payer_type",
                           "payer_type 仅支持 supplier / brand")
        month = valid_month(data.get("month"))
        if ptype == "supplier":
            payer_id = data.get("payer_id")
            if not payer_id or not isinstance(payer_id, str):
                raise ApiError(400, "missing_payer_id",
                               "供应商结算单必须提供 payer_id(供应商 id)")
        else:
            payer_id = BRAND_PAYER
            if data.get("payer_id") not in (None, BRAND_PAYER):
                raise ApiError(400, "bad_payer_id",
                               "品牌付款方的 payer_id 固定为 BRAND")
        with self.store.lock:
            try:
                replay = self._idem_get("statement_issue", biz, data)
                if replay is not _IDEM_NEW:
                    return replay

                if ptype == "supplier":
                    self._require_supplier(payer_id)

                open_row = self.conn.execute(
                    "SELECT id FROM warranty_statements "
                    "WHERE payer_type=? AND payer_id=? AND month=? "
                    "AND status='open'",
                    (ptype, payer_id, month)).fetchone()
                if open_row is not None:
                    raise ApiError(
                        409, "statement_in_progress",
                        f"付款方 {payer_id} {month} 已有待确认单 "
                        f"{open_row['id']}; 待整单各行均结案后才能再次签发")

                ma = self.compute_month_allocation(month)
                # 候选范围 = 该付款方当月全部索赔(含已撤销)。
                # 已撤销索赔当前承担为 0, 但其此前成功入账会形成负差额(冲回),
                # 必须能出单; 待核准索赔无金额且无入账, 差额恒 0 自然跳过。
                if ptype == "supplier":
                    cand = self.conn.execute(
                        "SELECT * FROM warranty_claims "
                        "WHERE old_supplier_id=? AND repair_month=? "
                        "ORDER BY new_install_time ASC, new_event_id ASC",
                        (payer_id, month)).fetchall()
                    if not cand:
                        raise ApiError(
                            409, "no_claims_for_payer_month",
                            f"供应商 {payer_id} 在 {month} 没有索赔")
                else:
                    cand = self.conn.execute(
                        "SELECT * FROM warranty_claims WHERE repair_month=? "
                        "ORDER BY new_install_time ASC, new_event_id ASC",
                        (month,)).fetchall()
                    if not cand:
                        raise ApiError(409, "no_claims_for_month",
                                       f"{month} 没有索赔")

                line_inputs: list[dict] = []
                for cr in cand:
                    cid = cr["id"]
                    status = cr["status"]
                    if ptype == "supplier":
                        grp = ma["groups"].get(payer_id)
                        if status == "approved" and grp is not None \
                                and cid in grp["alloc"]:
                            trace = grp["alloc"][cid]
                            share = trace["supplier_cents"]
                            basis = {"payer_type": "supplier", "month": month,
                                     "group_supplier_id": payer_id,
                                     "new_install_time": cr["new_install_time"],
                                     "new_event_id": cr["new_event_id"],
                                     "allocation": trace}
                        else:
                            share = 0
                            last_amt = self._last_approved_amount(cid)
                            basis = {"payer_type": "supplier", "month": month,
                                     "group_supplier_id": payer_id,
                                     "new_install_time": cr["new_install_time"],
                                     "new_event_id": cr["new_event_id"],
                                     "claim_status": status,
                                     "current_revision": cr["current_revision"],
                                     "last_approved_amount_cents": last_amt,
                                     "note": "索赔已撤销/未核准, 当前承担为 0, "
                                             "本行差额为应冲回金额"}
                        revision_no = cr["current_revision"]
                        amount_snapshot = self._current_amount(cr)
                        if amount_snapshot is None:
                            amount_snapshot = self._last_approved_amount(cid) or 0
                    else:
                        if status == "approved" and cid in ma["brand_share"]:
                            gid = ma["claim_group"][cid]
                            trace = ma["groups"][gid]["alloc"][cid]
                            share = ma["brand_share"][cid]
                            basis = {"payer_type": "brand", "month": month,
                                     "group_supplier_id": gid,
                                     "new_install_time": cr["new_install_time"],
                                     "new_event_id": cr["new_event_id"],
                                     "group_rule": {
                                         "ratio_bp": trace["ratio_bp"],
                                         "cap_cents": trace["cap_cents"],
                                         "locked": bool(
                                             ma["groups"][gid]["rule"]["locked"])},
                                     "supplier_allocation": {
                                         "nominal_supplier_cents":
                                             trace["nominal_supplier_cents"],
                                         "cap_remaining_before_cents":
                                             trace["cap_remaining_before_cents"],
                                         "supplier_cents": trace["supplier_cents"],
                                         "cap_binding": trace["cap_binding"]},
                                     "brand_share_cents": share}
                        else:
                            share = 0
                            last_amt = self._last_approved_amount(cid)
                            basis = {"payer_type": "brand", "month": month,
                                     "new_install_time": cr["new_install_time"],
                                     "new_event_id": cr["new_event_id"],
                                     "claim_status": status,
                                     "current_revision": cr["current_revision"],
                                     "last_approved_amount_cents": last_amt,
                                     "note": "索赔已撤销/未核准, 品牌当前承担为 0, "
                                             "本行差额为应冲回金额"}
                        revision_no = cr["current_revision"]
                        amount_snapshot = self._current_amount(cr)
                        if amount_snapshot is None:
                            amount_snapshot = self._last_approved_amount(cid) or 0
                    posted_before = self._posted_total(cid, ptype, payer_id)
                    delta = share - posted_before
                    if delta == 0:
                        continue  # 只对非零差额出单
                    line_inputs.append({
                        "claim_id": cid,
                        "dealer_id": cr["dealer_id"],
                        "revision_no": revision_no,
                        "amount_cents": int(amount_snapshot),
                        "share_cents": share,
                        "posted_before": posted_before,
                        "delta": delta,
                        "basis": basis,
                    })

                if not line_inputs:
                    raise ApiError(
                        409, "no_settlement_diff",
                        f"{ptype}:{payer_id} {month} 当前应承担与已成功入账"
                        "净额一致, 没有非零差额, 无需出单")

                ts = now_iso()
                sid = new_id()
                snapshot = {
                    "month": month, "payer_type": ptype, "payer_id": payer_id,
                    "issued_at": ts,
                    "groups": {
                        gid: {"rule": g["rule"], "alloc": g["alloc"]}
                        for gid, g in ma["groups"].items()},
                }
                total = sum(x["delta"] for x in line_inputs)
                try:
                    self.conn.execute(
                        """INSERT INTO warranty_statements
                           (id, issue_business_id, payer_type, payer_id, month,
                            status, total_line_cents, line_count,
                            allocation_snapshot_json, created_at)
                           VALUES (?,?,?,?,?,'open',?,?,?,?)""",
                        (sid, biz, ptype, payer_id, month, total,
                         len(line_inputs),
                         json.dumps(snapshot, ensure_ascii=False), ts))
                    for no, x in enumerate(line_inputs, start=1):
                        self.conn.execute(
                            """INSERT INTO warranty_statement_lines
                               (id, statement_id, line_no, claim_id, dealer_id,
                                payer_type, payer_id, month, revision_no,
                                claim_amount_cents, share_cents,
                                posted_before_cents, amount_cents,
                                basis_json, created_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (new_id(), sid, no, x["claim_id"], x["dealer_id"],
                             ptype, payer_id, month, x["revision_no"],
                             x["amount_cents"], x["share_cents"],
                             x["posted_before"], x["delta"],
                             json.dumps(x["basis"], ensure_ascii=False), ts))
                except sqlite3.IntegrityError:
                    raise ApiError(409, "statement_conflict",
                                   "并发签发冲突或业务编号重复, 请刷新后重试")
                resp = self.get_statement(sid)
                self._idem_put("statement_issue", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 回执
    def register_receipt(self, line_id: str, data: dict) -> dict:
        biz = self._biz_id(data)
        if biz is None:
            raise ApiError(400, "missing_business_id",
                           "回执必须提供业务编号 business_id 用于去重")
        result = data.get("result")
        if result not in ("success", "failed"):
            raise ApiError(400, "bad_receipt_result",
                           "result 仅支持 success / failed")
        note = data.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError(400, "bad_note", "note 必须是字符串")
        hash_payload = {"line_id": line_id, **data}
        with self.store.lock:
            try:
                replay = self._idem_get("receipt", biz, hash_payload)
                if replay is not _IDEM_NEW:
                    return replay

                line = self.conn.execute(
                    "SELECT * FROM warranty_statement_lines WHERE id=?",
                    (line_id,)).fetchone()
                if line is None:
                    raise ApiError(404, "not_found",
                                   f"结算单行 {line_id} 不存在")
                if line["receipt_id"] is not None:
                    raise ApiError(
                        409, "line_already_receipted",
                        f"该行已由回执 {line['receipt_id']} 结案; "
                        "每行只能有一项回执")
                ts = now_iso()
                rid = new_id()
                try:
                    self.conn.execute(
                        """INSERT INTO warranty_receipts
                           (id, business_id, line_id, result, amount_cents,
                            note, created_at) VALUES (?,?,?,?,?,?,?)""",
                        (rid, biz, line_id, result, line["amount_cents"],
                         note, ts))
                except sqlite3.IntegrityError:
                    raise ApiError(409, "receipt_conflict",
                                   "回执业务编号重复或该行已有回执")
                self.conn.execute(
                    "UPDATE warranty_statement_lines SET receipt_id=?, "
                    "receipt_result=?, receipt_at=? WHERE id=?",
                    (rid, result, ts, line_id))
                posted = False
                if result == "success":
                    # 成功额按原单行(有符号)入账; 负数行即冲回
                    self.conn.execute(
                        """INSERT INTO warranty_postings
                           (id, claim_id, payer_type, payer_id, line_id,
                            receipt_business_id, amount_cents, posted_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (new_id(), line["claim_id"], line["payer_type"],
                         line["payer_id"], line_id, biz,
                         line["amount_cents"], ts))
                    posted = True
                remaining = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM warranty_statement_lines "
                    "WHERE statement_id=? AND receipt_id IS NULL",
                    (line["statement_id"],)).fetchone()["c"]
                closed = remaining == 0
                if closed:
                    self.conn.execute(
                        "UPDATE warranty_statements SET status='closed', "
                        "closed_at=? WHERE id=?", (ts, line["statement_id"]))
                resp = {
                    "receipt_id": rid,
                    "business_id": biz,
                    "line_id": line_id,
                    "statement_id": line["statement_id"],
                    "result": result,
                    "amount_cents": line["amount_cents"],
                    "posted_to_ledger": posted,
                    "statement_status": "closed" if closed else "open",
                    "lines_remaining": int(remaining),
                    "received_at": ts,
                }
                self._idem_put("receipt", biz, hash_payload, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 查询
    def list_claims(self, month: str | None = None,
                    supplier_id: str | None = None,
                    dealer_id: str | None = None,
                    status: str | None = None) -> list[dict]:
        sql = ("SELECT c.*, d.name AS dealer_name, "
               "s.name AS old_supplier_name, "
               "(SELECT r.amount_cents FROM warranty_claim_revisions r "
               "  WHERE r.claim_id=c.id AND r.revision_no=c.current_revision) "
               "  AS current_amount_cents "
               "FROM warranty_claims c "
               "JOIN dealers d ON d.id=c.dealer_id "
               "JOIN suppliers s ON s.id=c.old_supplier_id WHERE 1=1")
        params: list[Any] = []
        if month:
            sql += " AND c.repair_month=?"
            params.append(valid_month(month))
        if supplier_id:
            sql += " AND c.old_supplier_id=?"
            params.append(supplier_id)
        if dealer_id:
            sql += " AND c.dealer_id=?"
            params.append(dealer_id)
        if status:
            if status not in ("submitted", "approved", "revoked"):
                raise ApiError(400, "bad_status",
                               "status 仅支持 submitted/approved/revoked")
            sql += " AND c.status=?"
            params.append(status)
        sql += " ORDER BY c.created_at DESC, c.id"
        with self.store.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def get_claim(self, cid: str) -> dict:
        with self.store.lock:
            row = self._require_claim(cid)
            c = dict(row)
            dealer = self.conn.execute(
                "SELECT id, name FROM dealers WHERE id=?",
                (c["dealer_id"],)).fetchone()
            supplier = self.conn.execute(
                "SELECT id, name FROM suppliers WHERE id=?",
                (c["old_supplier_id"],)).fetchone()
            wo = self.conn.execute(
                "SELECT id, bike_id, valid_from, valid_until, status "
                "FROM work_orders WHERE id=?", (c["work_order_id"],)).fetchone()
            c["dealer"] = dict(dealer) if dealer else None
            c["old_supplier"] = dict(supplier) if supplier else None
            c["work_order"] = dict(wo) if wo else None
            old_ev = self.conn.execute(
                "SELECT * FROM install_events WHERE id=?",
                (c["old_event_id"],)).fetchone()
            new_ev = self.conn.execute(
                "SELECT * FROM install_events WHERE id=?",
                (c["new_event_id"],)).fetchone()
            c["old_event"] = dict(old_ev) if old_ev else None
            c["new_event"] = dict(new_ev) if new_ev else None
            revs = self.conn.execute(
                "SELECT * FROM warranty_claim_revisions WHERE claim_id=? "
                "ORDER BY revision_no", (cid,)).fetchall()
            c["revisions"] = [dict(r) for r in revs]

            posted_rows = self.conn.execute(
                "SELECT payer_type, payer_id, COALESCE(SUM(amount_cents),0) "
                "AS amount_cents FROM warranty_postings WHERE claim_id=? "
                "GROUP BY payer_type, payer_id", (cid,)).fetchall()
            c["posted"] = [dict(r) for r in posted_rows]
            open_lines = self.conn.execute(
                """SELECT l.id AS line_id, l.statement_id, l.payer_type,
                          l.payer_id, l.amount_cents, l.line_no,
                          s.status AS statement_status, s.created_at AS issued_at
                   FROM warranty_statement_lines l
                   JOIN warranty_statements s ON s.id=l.statement_id
                   WHERE l.claim_id=? AND s.status='open'
                   ORDER BY l.payer_type, l.payer_id""", (cid,)).fetchall()
            c["open_lines"] = [dict(r) for r in open_lines]

            c["allocation"] = None
            if c["status"] == "approved":
                ma = self.compute_month_allocation(c["repair_month"])
                grp = ma["groups"].get(c["old_supplier_id"])
                if grp is not None:
                    trace = grp["alloc"].get(cid)
                    c["allocation"] = {
                        "rule": grp["rule"],
                        "supplier": trace,
                        "brand_cents": ma["brand_share"].get(cid),
                    }
            return c

    def list_statements(self, month: str | None = None,
                         payer_type: str | None = None,
                         payer_id: str | None = None,
                         status: str | None = None) -> list[dict]:
        sql = ("SELECT s.*, (SELECT COUNT(*) FROM warranty_statement_lines l "
               "WHERE l.statement_id=s.id AND l.receipt_id IS NOT NULL) "
               "AS receipted_lines FROM warranty_statements s WHERE 1=1")
        params: list[Any] = []
        if month:
            sql += " AND s.month=?"
            params.append(valid_month(month))
        if payer_type:
            if payer_type not in ("supplier", "brand"):
                raise ApiError(400, "bad_payer_type",
                               "payer_type 仅支持 supplier/brand")
            sql += " AND s.payer_type=?"
            params.append(payer_type)
        if payer_id:
            sql += " AND s.payer_id=?"
            params.append(payer_id)
        if status:
            if status not in ("open", "closed"):
                raise ApiError(400, "bad_status", "status 仅支持 open/closed")
            sql += " AND s.status=?"
            params.append(status)
        sql += " ORDER BY s.created_at DESC, s.id"
        with self.store.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def get_statement(self, sid: str) -> dict:
        with self.store.lock:
            s = self.conn.execute(
                "SELECT * FROM warranty_statements WHERE id=?",
                (sid,)).fetchone()
            if s is None:
                raise ApiError(404, "not_found", f"结算单 {sid} 不存在")
            out = dict(s)
            out["allocation_snapshot"] = json.loads(
                out.pop("allocation_snapshot_json"))
            if s["payer_type"] == "supplier":
                sup = self.conn.execute(
                    "SELECT id, name FROM suppliers WHERE id=?",
                    (s["payer_id"],)).fetchone()
                out["payer_name"] = dict(sup)["name"] if sup else s["payer_id"]
            else:
                out["payer_name"] = BRAND_PAYER_NAME
            lines = self.conn.execute(
                "SELECT * FROM warranty_statement_lines WHERE statement_id=? "
                "ORDER BY line_no", (sid,)).fetchall()
            line_out = []
            for ln in lines:
                d = dict(ln)
                d["basis"] = json.loads(d.pop("basis_json"))
                dealer = self.conn.execute(
                    "SELECT id, name FROM dealers WHERE id=?",
                    (d["dealer_id"],)).fetchone()
                d["dealer_name"] = dealer["name"] if dealer else None
                if d["receipt_id"]:
                    rc = self.conn.execute(
                        "SELECT id, business_id, result, amount_cents, note, "
                        "created_at FROM warranty_receipts WHERE id=?",
                        (d["receipt_id"],)).fetchone()
                    d["receipt"] = dict(rc) if rc else None
                else:
                    d["receipt"] = None
                line_out.append(d)
            out["lines"] = line_out
            return out

    # ------------------------------------------------------------ 核对视图
    def reconciliation(self, month: str | None = None) -> dict:
        """按付款方+月份核对: 当前应承担 / 已成功入账 / 在途单差额。"""
        month = valid_month(month) if month else \
            datetime.now(timezone.utc).strftime("%Y-%m")
        with self.store.lock:
            ma = self.compute_month_allocation(month)

            # 收集该月出现过的全部付款方键(含已撤销索赔/历史单)
            keys: dict[tuple[str, str], set[str]] = {}
            line_rows = self.conn.execute(
                "SELECT claim_id, payer_type, payer_id FROM "
                "warranty_statement_lines WHERE month=?", (month,)).fetchall()
            for r in line_rows:
                keys.setdefault((r["payer_type"], r["payer_id"]),
                                 set()).add(r["claim_id"])
            for gid, grp in ma["groups"].items():
                keys.setdefault(("supplier", gid), set())
                keys.setdefault(("brand", BRAND_PAYER), set())
                for c in grp["claims"]:
                    keys[("supplier", gid)].add(c["id"])
                    keys[("brand", BRAND_PAYER)].add(c["id"])

            payables: list[dict] = []
            for (ptype, pid), claim_ids in sorted(
                    keys.items(), key=lambda k: (k[0][0], k[0][1])):
                if ptype == "supplier":
                    sup = self.conn.execute(
                        "SELECT id, name FROM suppliers WHERE id=?",
                        (pid,)).fetchone()
                    payer_name = sup["name"] if sup else pid
                    rule_row = self.conn.execute(
                        "SELECT * FROM warranty_group_rules "
                        "WHERE supplier_id=? AND month=?", (pid, month)).fetchone()
                    rule = dict(rule_row) if rule_row else None
                else:
                    payer_name = BRAND_PAYER_NAME
                    rule = None

                claim_rows = []
                for cid in claim_ids:
                    cr = self.conn.execute(
                        "SELECT * FROM warranty_claims WHERE id=?",
                        (cid,)).fetchone()
                    if cr is not None:
                        claim_rows.append(cr)
                claim_rows.sort(key=lambda c: (c["new_install_time"],
                                               c["new_event_id"]))

                claims_view = []
                current_total = 0
                posted_total = 0
                transit_total = 0
                open_stmt_id = None
                for cr in claim_rows:
                    cid = cr["id"]
                    if cr["status"] == "approved":
                        if ptype == "supplier":
                            grp = ma["groups"].get(cr["old_supplier_id"])
                            share = grp["alloc"][cid]["supplier_cents"] \
                                if grp and cid in grp["alloc"] else 0
                            trace = grp["alloc"].get(cid) if grp else None
                        else:
                            share = ma["brand_share"].get(cid, 0)
                            gid = ma["claim_group"].get(cid)
                            trace = ma["groups"][gid]["alloc"][cid] \
                                if gid else None
                    else:
                        share = 0
                        trace = None
                    posted = self._posted_total(cid, ptype, pid)
                    open_line = self.conn.execute(
                        """SELECT l.id AS line_id, l.statement_id,
                                  l.amount_cents, l.line_no,
                                  s.created_at AS issued_at
                           FROM warranty_statement_lines l
                           JOIN warranty_statements s ON s.id=l.statement_id
                           WHERE l.claim_id=? AND l.payer_type=? AND l.payer_id=?
                             AND s.status='open' LIMIT 1""",
                        (cid, ptype, pid)).fetchone()
                    if open_line is not None:
                        transit_total += int(open_line["amount_cents"])
                        open_stmt_id = open_line["statement_id"]
                    current_total += share
                    posted_total += posted
                    dealer = self.conn.execute(
                        "SELECT name FROM dealers WHERE id=?",
                        (cr["dealer_id"],)).fetchone()
                    claims_view.append({
                        "claim_id": cid,
                        "dealer_id": cr["dealer_id"],
                        "dealer_name": dealer["name"] if dealer else None,
                        "claim_status": cr["status"],
                        "current_revision": cr["current_revision"],
                        "current_amount_cents":
                            self._current_amount(cr),
                        "current_share_cents": share,
                        "allocation_trace": trace,
                        "posted_cents": posted,
                        "pending_delta_cents": share - posted,
                        "open_line": dict(open_line) if open_line else None,
                    })

                stmts = self.conn.execute(
                    "SELECT id, status, total_line_cents, line_count, "
                    "created_at, closed_at FROM warranty_statements "
                    "WHERE payer_type=? AND payer_id=? AND month=? "
                    "ORDER BY created_at", (ptype, pid, month)).fetchall()
                payables.append({
                    "payer_type": ptype,
                    "payer_id": pid,
                    "payer_name": payer_name,
                    "month": month,
                    "rule": rule,
                    "open_statement_id": open_stmt_id,
                    "current_bear_cents": current_total,
                    "posted_cents": posted_total,
                    "in_transit_cents": transit_total,
                    "current_minus_posted_cents": current_total - posted_total,
                    "statements": [dict(s) for s in stmts],
                    "claims": claims_view,
                })
            return {"month": month, "generated_at": now_iso(),
                    "payables": payables}

    def _current_amount(self, claim_row: sqlite3.Row) -> int | None:
        if claim_row["status"] != "approved":
            return None
        r = self.conn.execute(
            "SELECT amount_cents FROM warranty_claim_revisions "
            "WHERE claim_id=? AND revision_no=?",
            (claim_row["id"], claim_row["current_revision"])).fetchone()
        return int(r["amount_cents"]) if r else None

    def _last_approved_amount(self, claim_id: str) -> int | None:
        """撤销单上冻结的原核准金额 = 最近一条 approve/correct 修订金额。"""
        r = self.conn.execute(
            "SELECT amount_cents FROM warranty_claim_revisions "
            "WHERE claim_id=? AND kind IN ('approve','correct') "
            "ORDER BY revision_no DESC LIMIT 1", (claim_id,)).fetchone()
        return int(r["amount_cents"]) if r and r["amount_cents"] is not None \
            else None
