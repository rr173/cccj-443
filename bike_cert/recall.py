"""安全召回（Safety Recall）领域层。

业务口径（与题目逐条对应）:

  * 品牌发布召回单时指定需检查的实物序列号, 之后可向同一召回单追加;
    已在本召回单登记过的序列号再次提交只跳过, 不重复立案; 发布/追加
    请求中只要有一个序列号不存在(无效), 整笔拒绝、不落任何数据。
  * 每纳入一个新序列号, 立即以当时已登记的 install_events 追查所有
    曾装用该件且车辆未报废的车(即使零件已拆下或转装到别的车, 原车
    仍在复验范围——车架可能留下损伤)。
  * 召回单对每个实物有独立处置: 报告实物检测合格只解除该实物*在本召回
    单下*的隔离; 实物报废是终止处置(唯一实物的终止会同步终结它在其他
    召回单下的隔离行)。只要任一召回单仍把某序列号列为 isolated, 该件
    对普通安装、预约保供分配(CSP)、领料、完工全部不可用; 拆下/退料/
    取消预约都不会解除隔离。
  * 发布/追加与既有预约的联动(同一事务内完成, 与并发请求等价于串行):
      - 已领料(picked)预约的整套中含本次新增隔离件 -> 撤销整张预约并
        删除占用、退回整套(未隔离件恢复可用), 绑定工单保持开放, 召回
        原因写入预约与 recall_appointment_effects, 原预约详情可查;
      - 剩余待领料(reserved)预约按 (created_at, id) 升序逐张贪心保留:
        本张与此前保留的预约仍能同时取齐各自合规套件才保留, 否则撤销
        本张并保留召回原因;
      - 召回动作本身绝不因预约/库存缺货而失败(它负责把无法兑现的预约
        撤销)。隔离解除后被撤销的预约须重新办理(新确认一张预约)。
  * 车架复验: 提交记录必须引用本车一张*已关闭*工单, 带检查时间与本次
    覆盖的受影响序列号(可分次覆盖); 检查时间在工单有效期内且不早于
    这些序列号被纳入本车本召回范围的时间; 覆盖序列号必须确实属于
    (召回单, 车) 复验范围; 被覆盖的序列号中若有仍全局隔离且正装在
    本车上的件, 拒绝。历史合格记录永久可查, 后续追加只增加新的未覆盖
    原因。
  * 交车放行综合所有召回单: 存在未覆盖范围序列号, 或车上仍装着任何
    全局隔离件, 即 409 recall_release_blocked 并给出结构化拦截依据;
    报废整车无需放行(经原报废入口处理, 回收零件仍受隔离约束)。
  * 全部新写操作支持可选 business_id 幂等: 同号同载荷回放原响应,
    同号异载荷 409 idempotency_conflict; 所有状态落同一 SQLite(WAL),
    重启可继续; 写操作共用 Store.lock(RLock) 串行化, 每动作一个事务。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import ApiError, new_id, now_iso, parse_ts

RECALL_SCHEMA = """
CREATE TABLE IF NOT EXISTS recall_orders (
    id TEXT PRIMARY KEY,
    business_id TEXT,
    title TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    published_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_recall_business
    ON recall_orders(business_id) WHERE business_id IS NOT NULL;

-- 召回单 x 实物序列号: 登记即隔离; 检测合格(released)只解除本单隔离;
-- 报废(scrapped)为终止处置。
CREATE TABLE IF NOT EXISTS recall_items (
    recall_id TEXT NOT NULL REFERENCES recall_orders(id),
    serial TEXT NOT NULL REFERENCES serials(serial),
    disposition TEXT NOT NULL DEFAULT 'isolated'
        CHECK (disposition IN ('isolated', 'released', 'scrapped')),
    registered_at TEXT NOT NULL,
    registered_via_biz TEXT,
    disposed_at TEXT,
    resolve_note TEXT,
    PRIMARY KEY (recall_id, serial)
);
CREATE INDEX IF NOT EXISTS ix_ri_serial ON recall_items(serial);
CREATE INDEX IF NOT EXISTS ix_ri_disposition ON recall_items(disposition);

-- 召回单 x 车辆 x 受影响序列号 的车架复验范围。
-- included_at = 该序列号被纳入该车召回范围的时刻(动作时刻)。
CREATE TABLE IF NOT EXISTS recall_bike_scopes (
    id TEXT PRIMARY KEY,
    recall_id TEXT NOT NULL REFERENCES recall_orders(id),
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    serial TEXT NOT NULL REFERENCES serials(serial),
    included_at TEXT NOT NULL,
    basis_event_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (recall_id, bike_id, serial)
);
CREATE INDEX IF NOT EXISTS ix_rbs_bike ON recall_bike_scopes(bike_id, recall_id);
CREATE INDEX IF NOT EXISTS ix_rbs_recall ON recall_bike_scopes(recall_id);

-- 车架复验合格提交(一次可覆盖多个序列号, 允许同车多次分次覆盖)。
CREATE TABLE IF NOT EXISTS recall_inspections (
    id TEXT PRIMARY KEY,
    recall_id TEXT NOT NULL REFERENCES recall_orders(id),
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    work_order_id TEXT NOT NULL REFERENCES work_orders(id),
    inspected_at TEXT NOT NULL,
    covered_serials_json TEXT NOT NULL,
    note TEXT,
    business_id TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ri_insp_business
    ON recall_inspections(business_id) WHERE business_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_ri_insp_bike ON recall_inspections(bike_id, recall_id);

-- 复验覆盖明细(展开 JSON, 按 (召回单, 车, 序列号) 判定是否已覆盖)。
CREATE TABLE IF NOT EXISTS recall_inspection_covered (
    inspection_id TEXT NOT NULL REFERENCES recall_inspections(id),
    recall_id TEXT NOT NULL,
    bike_id TEXT NOT NULL,
    serial TEXT NOT NULL,
    PRIMARY KEY (inspection_id, serial)
);
CREATE INDEX IF NOT EXISTS ix_ric_scope
    ON recall_inspection_covered(recall_id, bike_id, serial);

-- 交车放行记录(一辆车在追加召回后可再次放行, 故不做单车唯一约束)。
CREATE TABLE IF NOT EXISTS recall_releases (
    id TEXT PRIMARY KEY,
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    dealer_id TEXT,
    released_at TEXT NOT NULL,
    business_id TEXT,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_rr_business
    ON recall_releases(business_id) WHERE business_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_rr_bike ON recall_releases(bike_id);

-- 召回发布/追加对预约造成的影响(门店在原预约详情中可查)。
CREATE TABLE IF NOT EXISTS recall_appointment_effects (
    id TEXT PRIMARY KEY,
    recall_id TEXT NOT NULL REFERENCES recall_orders(id),
    appointment_id TEXT NOT NULL REFERENCES repair_appointments(id),
    bike_id TEXT NOT NULL REFERENCES bikes(id),
    effect TEXT NOT NULL CHECK (effect IN
        ('cancelled_picked', 'cancelled_reserved', 'retained')),
    affected_serials_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_rae_appt
    ON recall_appointment_effects(appointment_id);
CREATE INDEX IF NOT EXISTS ix_rae_recall
    ON recall_appointment_effects(recall_id);

-- 各动作业务编号幂等(发布/追加/实物处置/复验/放行)。
CREATE TABLE IF NOT EXISTS recall_idempotency (
    scope TEXT NOT NULL,
    business_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, business_id)
);
"""

_IDEM_NEW = object()

DISPOSITION_LABELS = {
    "isolated": "隔离中",
    "released": "检测合格解除隔离",
    "scrapped": "实物报废终止",
}


def canonical_hash(data: dict) -> str:
    import hashlib

    blob = json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class RecallService:
    def __init__(self, store: Any, appointment: Any | None = None):
        self.store = store
        self.conn = store.conn
        self.appointment = appointment
        self.conn.executescript(RECALL_SCHEMA)
        self.conn.commit()
        # 向既有拆装/报废入口注册召回隔离守卫
        store.recall = self

    # ------------------------------------------------------------ 基础工具
    def _idem_get(self, scope: str, biz: str, data: dict) -> Any:
        row = self.conn.execute(
            "SELECT request_hash, response_json FROM recall_idempotency "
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
            "INSERT INTO recall_idempotency"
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
            raise ApiError(400, "bad_business_id",
                           f"{field} 必须是非空字符串")
        return biz.strip()

    def _require_recall(self, rid: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM recall_orders WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", f"召回单 {rid} 不存在")
        return row

    def _require_item(self, rid: str, serial: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM recall_items WHERE recall_id=? AND serial=?",
            (rid, serial)).fetchone()
        if row is None:
            raise ApiError(404, "recall_item_not_found",
                           f"序列号 {serial} 不在召回单 {rid} 的登记范围内")
        return row

    @staticmethod
    def _validate_serial_list(value: Any) -> list[str]:
        if not isinstance(value, list) or not value:
            raise ApiError(400, "missing_field",
                           "serials 必须为非空字符串数组")
        out: list[str] = []
        seen: set[str] = set()
        for s in value:
            if not isinstance(s, str) or not s.strip():
                raise ApiError(400, "bad_serial",
                               "序列号必须是非空字符串")
            s = s.strip()
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    # ------------------------------------------------------------ 隔离谓词
    def isolated_map(self) -> dict[str, list[str]]:
        """当前仍要求隔离的序列号 -> 仍处于 isolated 的召回单 id 列表。

        只要任一召回单下该实物仍是 isolated, 全局就不可使用;
        某召回单检测合格只把自己那一行置 released。
        """
        rows = self.conn.execute(
            "SELECT recall_id, serial FROM recall_items "
            "WHERE disposition='isolated' ORDER BY recall_id").fetchall()
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["serial"], []).append(r["recall_id"])
        return out

    def isolated_serials(self) -> set[str]:
        return set(self.isolated_map().keys())

    def guard_install(self, serial: str) -> None:
        """普通安装/预约完工内的安装复用内核时调用(拆下不受限)。"""
        imap = self.isolated_map()
        if serial in imap:
            rids = imap[serial]
            raise ApiError(
                409, "recall_serial_isolated",
                f"序列号 {serial} 仍被召回单 {', '.join(rids)} 要求隔离, "
                "不能安装使用; 检测合格(仅解除本单)或报废终止后方可解除",
                details={"serial": serial, "recall_ids": rids})

    def guard_serial_usable(self, serial: str, action: str = "use") -> None:
        """领料等显式指定序列号的动作前置校验。"""
        imap = self.isolated_map()
        if serial in imap:
            rids = imap[serial]
            raise ApiError(
                409, "recall_serial_isolated",
                f"序列号 {serial} 仍被召回单 {', '.join(rids)} 隔离, "
                f"不能用于{action}",
                details={"serial": serial, "recall_ids": rids,
                         "action": action})

    def on_physical_scrapped(self, serial: str,
                             note: str | None = None) -> None:
        """既有 /serials/{s}/scrap 入口报废实物后的召回状态收敛钩子。

        实物只有一个: 一旦物理报废, 它在所有召回单下的 isolated 行都作为
        终止处置关闭(与召回专用报废端点走同一收敛)。调用方负责事务提交。
        """
        ts = now_iso()
        tail = "实物报废终止"
        if note:
            tail += f"：{note}"
        self.conn.execute(
            "UPDATE recall_items SET disposition='scrapped', "
            "disposed_at=COALESCE(disposed_at, ?), "
            "resolve_note=CASE WHEN resolve_note IS NULL OR resolve_note='' "
            "THEN ? ELSE resolve_note || '；' || ? END "
            "WHERE serial=? AND disposition='isolated'",
            (ts, tail, tail, serial))

    # ------------------------------------------------------------ 发布/追加
    def publish(self, data: dict) -> dict:
        title = data.get("title")
        reason = data.get("reason")
        if title is not None and not isinstance(title, str):
            raise ApiError(400, "bad_title", "title 必须是字符串")
        if reason is not None and not isinstance(reason, str):
            raise ApiError(400, "bad_reason", "reason 必须是字符串")
        serials = self._validate_serial_list(data.get("serials"))
        biz = self._biz_id(data)
        title = (title or "").strip() or f"安全召回 {now_iso()[:10]}"
        reason = reason.strip() if isinstance(reason, str) and reason.strip() \
            else None
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("recall_publish", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                # 无效序列号整笔拒绝: 先全部验存在, 再做任何写入。
                self._assert_serials_exist(serials)
                rid = new_id()
                ts = now_iso()
                self.conn.execute(
                    "INSERT INTO recall_orders"
                    "(id, business_id, title, reason, created_at, published_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (rid, biz, title, reason, ts, ts))
                registered = self._register_serials(
                    rid, serials, biz, ts)
                effects = self._cascade_appointments(
                    rid, registered["added"], reason or title) \
                    if registered["added"] else []
                view = self._recall_view(rid)
                view.update({
                    "added_serials": registered["added"],
                    "already_registered": registered["existing"],
                    "bike_cases_created": registered["cases"],
                    "appointment_effects": effects,
                })
                if biz is not None:
                    self._idem_put("recall_publish", biz, data, view)
                self.conn.commit()
                return view
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict",
                               "并发写入冲突或业务编号重复, 请重试")

    def append(self, rid: str, data: dict) -> dict:
        reason = data.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ApiError(400, "bad_reason", "reason 必须是字符串")
        serials = self._validate_serial_list(data.get("serials"))
        biz = self._biz_id(data)
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("recall_append", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                recall = self._require_recall(rid)
                self._assert_serials_exist(serials)
                ts = now_iso()
                extra_reason = reason.strip() if isinstance(reason, str) \
                    and reason.strip() else None
                if extra_reason:
                    # 追加原因并入召回单原因(保留首次发布原因)
                    merged = (recall["reason"] or "")
                    merged = (merged + "；" if merged else "") + \
                        f"追加：{extra_reason}"
                    self.conn.execute(
                        "UPDATE recall_orders SET reason=? WHERE id=?",
                        (merged, rid))
                registered = self._register_serials(
                    rid, serials, biz, ts)
                effects = self._cascade_appointments(
                    rid, registered["added"],
                    extra_reason or recall["reason"] or recall["title"]) \
                    if registered["added"] else []
                view = self._recall_view(rid)
                view.update({
                    "added_serials": registered["added"],
                    "already_registered": registered["existing"],
                    "bike_cases_created": registered["cases"],
                    "appointment_effects": effects,
                })
                if biz is not None:
                    self._idem_put("recall_append", biz, data, view)
                self.conn.commit()
                return view
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict",
                               "并发写入冲突或业务编号重复, 请重试")

    def _assert_serials_exist(self, serials: list[str]) -> None:
        for s in serials:
            row = self.conn.execute(
                "SELECT 1 FROM serials WHERE serial=?", (s,)).fetchone()
            if row is None:
                raise ApiError(
                    404, "serial_not_found",
                    f"序列号 {s} 不存在, 召回发布/追加整笔拒绝")

    def _register_serials(self, rid: str, serials: list[str],
                          biz: str | None, ts: str) -> dict:
        """登记新实物并追查受影响车辆; 已在本单登记的跳过。"""
        added: list[str] = []
        existing: list[str] = []
        cases = 0
        for s in serials:
            dup = self.conn.execute(
                "SELECT 1 FROM recall_items WHERE recall_id=? AND serial=?",
                (rid, s)).fetchone()
            if dup is not None:
                existing.append(s)
                continue
            self.conn.execute(
                "INSERT INTO recall_items"
                "(recall_id, serial, disposition, registered_at, "
                " registered_via_biz) VALUES (?,?, 'isolated', ?,?)",
                (rid, s, ts, biz))
            added.append(s)
            # 以当时已登记的全部 install 记录追查曾装用该件的车;
            # 同一车可能有多条安装历史(拆下/转装后再装), 范围只建一行。
            installs = self.conn.execute(
                "SELECT id, bike_id FROM install_events "
                "WHERE serial=? AND event_type='install' "
                "ORDER BY event_time, id", (s,)).fetchall()
            first_event: dict[str, str] = {}
            for ev in installs:
                bike = self.conn.execute(
                    "SELECT status FROM bikes WHERE id=?",
                    (ev["bike_id"],)).fetchone()
                if bike is None or bike["status"] == "scrapped":
                    # 已报废整车无需复验(其回收零件仍受隔离约束)
                    continue
                first_event.setdefault(ev["bike_id"], ev["id"])
            for bike_id, basis in first_event.items():
                try:
                    self.conn.execute(
                        "INSERT INTO recall_bike_scopes"
                        "(id, recall_id, bike_id, serial, included_at, "
                        " basis_event_id, created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (new_id(), rid, bike_id, s, ts, basis, ts))
                    cases += 1
                except sqlite3.IntegrityError:
                    # 唯一索引兜底: 已有范围行不重复立案
                    pass
        return {"added": added, "existing": existing, "cases": cases}

    # ----------------------------------------------------- 预约联动级联
    def _cancel_reason_text(self, rid: str, reason: str | None,
                            serials: list[str], kind: str) -> str:
        head = f"召回单 {rid} 安全召回"
        if reason:
            head += f"（原因：{reason}）"
        tail = "、".join(serials[:20]) + ("…" if len(serials) > 20 else "")
        if kind == "picked":
            return (f"{head}：已领套件含新增隔离件 {tail}，撤销整张预约并"
                    "退回整套（未隔离件可重新使用），绑定工单保持开放；"
                    "隔离解除后本预约须重新办理。")
        return (f"{head}：隔离范围生效后，按原确认时间/预约编号顺序逐张"
                f"保供校验，本预约与此前保留预约无法同时取齐合规套件"
                f"（相关序列号 {tail}），撤销本预约并保留召回原因；"
                "隔离解除后须重新办理。")

    def _insert_effect(self, rid: str, appt: sqlite3.Row, effect: str,
                        affected: list[str], reason: str,
                        ts: str) -> dict:
        eid = new_id()
        self.conn.execute(
            "INSERT INTO recall_appointment_effects"
            "(id, recall_id, appointment_id, bike_id, effect, "
            " affected_serials_json, reason, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (eid, rid, appt["id"], appt["bike_id"], effect,
             json.dumps(affected, ensure_ascii=False), reason, ts))
        return {
            "id": eid, "recall_id": rid, "appointment_id": appt["id"],
            "bike_id": appt["bike_id"], "effect": effect,
            "effect_label": {
                "cancelled_picked": "已领料预约因召回整单撤销",
                "cancelled_reserved": "待领料预约保供不足撤销",
                "retained": "召回后仍可同时取齐, 保留",
            }[effect],
            "affected_serials": affected, "reason": reason,
            "created_at": ts,
        }

    def _cascade_appointments(self, rid: str, new_serials: list[str],
                              reason: str | None) -> list[dict]:
        """召回范围生效后的预约处置(调用方持锁、同事务)。

        1) 含任一当前隔离件的已领料预约: 整单撤销、删占用退整套;
        2) 剩余待领料预约按 (created_at, id) 升序贪心, 累计 CSP 可行才保留。
        """
        effects: list[dict] = []
        ts = now_iso()
        isolated = self.isolated_serials()

        # ---- 1) 已领料预约: 套件中任一件被隔离 -> 整单撤销并退回整套
        picked_rows = self.conn.execute(
            "SELECT * FROM repair_appointments WHERE status='picked' "
            "ORDER BY created_at, id").fetchall()
        for appt in picked_rows:
            parts = self.conn.execute(
                "SELECT picked_serial FROM repair_appointment_parts "
                "WHERE appointment_id=? AND picked_serial IS NOT NULL "
                "ORDER BY position", (appt["id"],)).fetchall()
            picked_serials = [p["picked_serial"] for p in parts]
            hit = [s for s in picked_serials if s in isolated]
            if not hit:
                continue
            # 删除软占用 = 整套退回可用库存; serials.status 领料时未改。
            self.conn.execute(
                "DELETE FROM repair_serial_holds WHERE appointment_id=?",
                (appt["id"],))
            # 保留 repair_appointment_parts 的领料快照与 work_order_id
            # 作为召回影响凭证; 工单本身不动(保持 open)。
            text = self._cancel_reason_text(rid, reason, hit, "picked")
            self.conn.execute(
                "UPDATE repair_appointments SET status='cancelled', "
                "cancelled_at=?, cancel_reason=? WHERE id=?",
                (ts, text, appt["id"]))
            effects.append(self._insert_effect(
                rid, appt, "cancelled_picked", hit, text, ts))

        # ---- 2) 待领料预约: 原确认时间、预约编号升序逐张贪心保留
        reserved = self.conn.execute(
            "SELECT * FROM repair_appointments WHERE status='reserved' "
            "ORDER BY created_at ASC, id ASC").fetchall()
        kept: list[sqlite3.Row] = []
        for appt in reserved:
            feasible = True
            if self.appointment is not None:
                feasible = bool(
                    self.appointment._feasible(kept + [appt]))
            if feasible:
                kept.append(appt)
                text = (f"召回单 {rid} 范围生效后，本预约与此前保留的"
                        "预约仍能同时取齐各自合规套件，按顺序保留。")
                effects.append(self._insert_effect(
                    rid, appt, "retained", list(new_serials), text, ts))
            else:
                text = self._cancel_reason_text(
                    rid, reason, list(new_serials), "reserved")
                self.conn.execute(
                    "UPDATE repair_appointments SET status='cancelled', "
                    "cancelled_at=?, cancel_reason=? WHERE id=?",
                    (ts, text, appt["id"]))
                effects.append(self._insert_effect(
                    rid, appt, "cancelled_reserved",
                    list(new_serials), text, ts))
        return effects

    # ------------------------------------------------------------ 实物处置
    def inspect_item(self, rid: str, serial: str, data: dict) -> dict:
        note = data.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError(400, "bad_note", "note 必须是字符串")
        biz = self._biz_id(data)
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("recall_item_inspect", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                self._require_recall(rid)
                item = self._require_item(rid, serial)
                if item["disposition"] != "isolated":
                    raise ApiError(
                        409, "recall_item_not_isolated",
                        f"序列号 {serial} 在召回单 {rid} 下已是 "
                        f"{DISPOSITION_LABELS[item['disposition']]} 状态")
                ts = now_iso()
                self.conn.execute(
                    "UPDATE recall_items SET disposition='released', "
                    "disposed_at=?, resolve_note=? "
                    "WHERE recall_id=? AND serial=?",
                    (ts, note, rid, serial))
                imap = self.isolated_map()
                resp = {
                    "recall_id": rid, "serial": serial,
                    "disposition": "released",
                    "disposition_label": DISPOSITION_LABELS["released"],
                    "disposed_at": ts, "resolve_note": note,
                    "globally_isolated": serial in imap,
                    "isolated_under_recalls": imap.get(serial, []),
                    "message": "实物检测合格, 仅解除该实物在本召回单下的隔离"
                               + ("; 其他召回单仍要求隔离"
                                  if serial in imap else ""),
                }
                if biz is not None:
                    self._idem_put("recall_item_inspect", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    def scrap_item(self, rid: str, serial: str, data: dict) -> dict:
        note = data.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError(400, "bad_note", "note 必须是字符串")
        biz = self._biz_id(data)
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("recall_item_scrap", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                self._require_recall(rid)
                item = self._require_item(rid, serial)
                if item["disposition"] != "isolated":
                    raise ApiError(
                        409, "recall_item_not_isolated",
                        f"序列号 {serial} 在召回单 {rid} 下已是 "
                        f"{DISPOSITION_LABELS[item['disposition']]} 状态")
                # 走既有实物报废内核(在装须先拆下、预约占用守卫、保供
                # 回溯), 但不提交事务; 内核钩子会收敛所有召回单的隔离行。
                self.store._scrap_serial_core(serial)
                ts = now_iso()
                imap = self.isolated_map()
                resp = {
                    "recall_id": rid, "serial": serial,
                    "serial_status": "scrapped",
                    "disposition": "scrapped",
                    "disposition_label": DISPOSITION_LABELS["scrapped"],
                    "disposed_at": ts, "resolve_note": note,
                    "globally_isolated": serial in imap,
                    "isolated_under_recalls": imap.get(serial, []),
                    "message": "实物已报废, 作为终止处置关闭其全部召回隔离",
                }
                if biz is not None:
                    self._idem_put("recall_item_scrap", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ApiError(409, "conflict", "并发写入冲突, 请重试")

    # ------------------------------------------------------------ 车架复验
    def submit_reinspection(self, rid: str, data: dict) -> dict:
        bike_id = data.get("bike_id")
        wo_id = data.get("work_order_id")
        note = data.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError(400, "bad_note", "note 必须是字符串")
        if not isinstance(bike_id, str) or not bike_id:
            raise ApiError(400, "missing_field", "bike_id 必填")
        if not isinstance(wo_id, str) or not wo_id:
            raise ApiError(400, "missing_field", "work_order_id 必填")
        covered = self._validate_serial_list(data.get("serials"))
        inspected_at = parse_ts(
            data.get("inspected_at")
            if data.get("inspected_at") is not None
            else data.get("check_time", now_iso()),
            "inspected_at")
        biz = self._biz_id(data)
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("recall_reinspection", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                self._require_recall(rid)
                bike = self.conn.execute(
                    "SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()
                if bike is None:
                    raise ApiError(404, "not_found",
                                   f"车辆 {bike_id} 不存在")
                if bike["status"] == "scrapped":
                    raise ApiError(409, "bike_scrapped",
                                   "整车已报废, 无需车架复验")
                wo = self.conn.execute(
                    "SELECT * FROM work_orders WHERE id=?",
                    (wo_id,)).fetchone()
                if wo is None:
                    raise ApiError(404, "not_found",
                                   f"维修工单 {wo_id} 不存在")
                if wo["bike_id"] != bike_id:
                    raise ApiError(400, "work_order_mismatch",
                                   "复验引用的工单不属于本车")
                if wo["status"] != "closed":
                    raise ApiError(409, "work_order_not_closed",
                                   "车架复验合格必须引用本车已关闭的维修工单")
                if not (wo["valid_from"] <= inspected_at
                        <= wo["valid_until"]):
                    raise ApiError(409, "work_order_not_effective",
                                   "检查时间不在该工单有效期内")

                isolated = self.isolated_serials()
                active_on_bike = self.store._active_serials_on_bike(bike_id)
                checked: list[dict] = []
                for s in covered:
                    scope = self.conn.execute(
                        "SELECT * FROM recall_bike_scopes "
                        "WHERE recall_id=? AND bike_id=? AND serial=?",
                        (rid, bike_id, s)).fetchone()
                    if scope is None:
                        raise ApiError(
                            400, "serial_not_in_recall_scope",
                            f"序列号 {s} 不属于车辆 {bike_id} 在召回单 {rid} "
                            "下的复验范围",
                            details={"recall_id": rid, "bike_id": bike_id,
                                     "serial": s})
                    if inspected_at < scope["included_at"]:
                        raise ApiError(
                            409, "inspection_before_inclusion",
                            f"检查时间 {inspected_at} 早于序列号 {s} 被纳入"
                            f"该车召回范围的时间 {scope['included_at']}",
                            details={"serial": s,
                                     "inspected_at": inspected_at,
                                     "included_at": scope["included_at"]})
                    if s in isolated and s in active_on_bike:
                        raise ApiError(
                            409, "isolated_serial_still_mounted",
                            f"本次覆盖的序列号 {s} 仍处于召回隔离且正装在"
                            "本车上; 须先拆下/处置该实物后才能提交车架合格",
                            details={"serial": s, "bike_id": bike_id,
                                     "recall_ids": isolated_map_ids(
                                         self.isolated_map(), s)})
                    checked.append({"serial": s,
                                    "included_at": scope["included_at"]})

                iid = new_id()
                ts = now_iso()
                self.conn.execute(
                    "INSERT INTO recall_inspections"
                    "(id, recall_id, bike_id, work_order_id, inspected_at, "
                    " covered_serials_json, note, business_id, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (iid, rid, bike_id, wo_id, inspected_at,
                     json.dumps(covered, ensure_ascii=False), note, biz, ts))
                self.conn.executemany(
                    "INSERT INTO recall_inspection_covered"
                    "(inspection_id, recall_id, bike_id, serial) "
                    "VALUES (?,?,?,?)",
                    [(iid, rid, bike_id, s) for s in covered])
                resp = {
                    "id": iid, "recall_id": rid, "bike_id": bike_id,
                    "work_order_id": wo_id,
                    "work_order_status": wo["status"],
                    "inspected_at": inspected_at,
                    "covered_serials": covered, "note": note,
                    "business_id": biz, "created_at": ts,
                    "bike_case": self._recall_bike_view(rid, bike_id),
                }
                if biz is not None:
                    self._idem_put("recall_reinspection", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 交车放行
    def release_bike(self, bike_id: str, data: dict) -> dict:
        dealer_id = data.get("dealer_id")
        if dealer_id is not None:
            if not isinstance(dealer_id, str) or not dealer_id:
                raise ApiError(400, "bad_dealer", "dealer_id 必须是非空字符串")
        biz = self._biz_id(data)
        with self.store.lock:
            try:
                if biz is not None:
                    replay = self._idem_get("recall_release", biz, data)
                    if replay is not _IDEM_NEW:
                        return replay
                bike = self.conn.execute(
                    "SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()
                if bike is None:
                    raise ApiError(404, "not_found",
                                   f"车辆 {bike_id} 不存在")
                if bike["status"] == "scrapped":
                    raise ApiError(409, "bike_scrapped",
                                   "整车已报废, 无需交车放行; 回收零件仍受"
                                   "各自召回隔离约束")
                if dealer_id is not None and self.conn.execute(
                        "SELECT 1 FROM dealers WHERE id=?",
                        (dealer_id,)).fetchone() is None:
                    raise ApiError(404, "not_found",
                                   f"经销商 {dealer_id} 不存在")
                status = self.bike_status(bike_id)
                if not status["releasable"]:
                    raise ApiError(
                        409, "recall_release_blocked",
                        "车辆仍存在召回未覆盖复验原因或车上装有隔离件, "
                        "不予交车放行",
                        details={"bike_id": bike_id,
                                 "blocking_reasons":
                                     status["blocking_reasons"]})
                rid_rel = new_id()
                ts = now_iso()
                self.conn.execute(
                    "INSERT INTO recall_releases"
                    "(id, bike_id, dealer_id, released_at, business_id, "
                    " snapshot_json, created_at) VALUES (?,?,?,?,?,?,?)",
                    (rid_rel, bike_id, dealer_id, ts, biz,
                     json.dumps(status, ensure_ascii=False), ts))
                resp = {
                    "release_id": rid_rel, "bike_id": bike_id,
                    "dealer_id": dealer_id, "released_at": ts,
                    "releasable": True, "status": status,
                }
                if biz is not None:
                    self._idem_put("recall_release", biz, data, resp)
                self.conn.commit()
                return resp
            except ApiError:
                self.conn.rollback()
                raise

    # ------------------------------------------------------------ 查询视图
    def _item_view(self, row: sqlite3.Row, imap: dict[str, list[str]]
                   ) -> dict:
        batch = self.conn.execute(
            "SELECT b.id AS batch_id, b.part_name, s.status AS serial_status "
            "FROM serials s JOIN batches b ON b.id=s.batch_id "
            "WHERE s.serial=?", (row["serial"],)).fetchone()
        return {
            "recall_id": row["recall_id"],
            "serial": row["serial"],
            "batch_id": batch["batch_id"] if batch else None,
            "part_name": batch["part_name"] if batch else None,
            "serial_status": batch["serial_status"] if batch else None,
            "disposition": row["disposition"],
            "disposition_label": DISPOSITION_LABELS[row["disposition"]],
            "registered_at": row["registered_at"],
            "registered_via_biz": row["registered_via_biz"],
            "disposed_at": row["disposed_at"],
            "resolve_note": row["resolve_note"],
            "globally_isolated": row["serial"] in imap,
            "isolated_under_recalls": imap.get(row["serial"], []),
        }

    def _serial_case_view(self, recall_id: str, bike_id: str,
                          sc: sqlite3.Row, imap: dict[str, list[str]],
                          active: set[str]) -> dict:
        item = self.conn.execute(
            "SELECT disposition, disposed_at, resolve_note FROM recall_items "
            "WHERE recall_id=? AND serial=?",
            (recall_id, sc["serial"])).fetchone()
        insp_rows = self.conn.execute(
            "SELECT i.id, i.inspected_at, i.work_order_id, i.note, "
            "i.created_at FROM recall_inspection_covered c "
            "JOIN recall_inspections i ON i.id=c.inspection_id "
            "WHERE c.recall_id=? AND c.bike_id=? AND c.serial=? "
            "ORDER BY i.inspected_at, i.id",
            (recall_id, bike_id, sc["serial"])).fetchall()
        inspections = [dict(r) for r in insp_rows]
        return {
            "serial": sc["serial"],
            "included_at": sc["included_at"],
            "basis_event_id": sc["basis_event_id"],
            "item_disposition": item["disposition"] if item else None,
            "item_disposition_label":
                DISPOSITION_LABELS[item["disposition"]] if item else None,
            "globally_isolated": sc["serial"] in imap,
            "isolated_under_recalls": imap.get(sc["serial"], []),
            "mounted_now": sc["serial"] in active,
            "covered": bool(inspections),
            "inspections": inspections,
        }

    def _recall_bike_view(self, rid: str, bike_id: str) -> dict:
        imap = self.isolated_map()
        active = self.store._active_serials_on_bike(bike_id)
        bike = self.conn.execute(
            "SELECT id, status, model_id FROM bikes WHERE id=?",
            (bike_id,)).fetchone()
        scopes = self.conn.execute(
            "SELECT * FROM recall_bike_scopes WHERE recall_id=? AND bike_id=? "
            "ORDER BY included_at, id", (rid, bike_id)).fetchall()
        serials = [self._serial_case_view(rid, bike_id, sc, imap, active)
                   for sc in scopes]
        mounted_iso = sorted({s["serial"] for s in serials
                              if s["globally_isolated"] and s["mounted_now"]})
        return {
            "bike_id": bike_id,
            "bike_status": bike["status"] if bike else None,
            "model_id": bike["model_id"] if bike else None,
            "serials": serials,
            "total": len(serials),
            "covered": sum(1 for s in serials if s["covered"]),
            "all_covered": bool(serials) and all(s["covered"]
                                                  for s in serials),
            "mounted_isolated_serials": mounted_iso,
        }

    def _effect_view(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        d["affected_serials"] = json.loads(d.pop("affected_serials_json"))
        d["effect_label"] = {
            "cancelled_picked": "已领料预约因召回整单撤销",
            "cancelled_reserved": "待领料预约保供不足撤销",
            "retained": "召回后仍可同时取齐, 保留",
        }[row["effect"]]
        return d

    def _recall_view(self, rid: str) -> dict:
        recall = self._require_recall(rid)
        imap = self.isolated_map()
        items = [self._item_view(r, imap) for r in self.conn.execute(
            "SELECT * FROM recall_items WHERE recall_id=? "
            "ORDER BY registered_at, serial", (rid,)).fetchall()]
        bike_ids = [r["bike_id"] for r in self.conn.execute(
            "SELECT DISTINCT bike_id FROM recall_bike_scopes "
            "WHERE recall_id=? ORDER BY bike_id", (rid,)).fetchall()]
        bikes = [self._recall_bike_view(rid, bid) for bid in bike_ids]
        effects = [self._effect_view(r) for r in self.conn.execute(
            "SELECT * FROM recall_appointment_effects WHERE recall_id=? "
            "ORDER BY created_at, id", (rid,)).fetchall()]
        counts = {"items": len(items),
                  "isolated": sum(1 for i in items
                                  if i["disposition"] == "isolated"),
                  "released": sum(1 for i in items
                                  if i["disposition"] == "released"),
                  "scrapped": sum(1 for i in items
                                  if i["disposition"] == "scrapped"),
                  "affected_bikes": len(bikes),
                  "all_bikes_rechecked":
                      sum(1 for b in bikes if b["all_covered"])}
        return {
            "id": recall["id"],
            "business_id": recall["business_id"],
            "title": recall["title"],
            "reason": recall["reason"],
            "created_at": recall["created_at"],
            "published_at": recall["published_at"],
            "counts": counts,
            "items": items,
            "bikes": bikes,
            "appointment_effects": effects,
        }

    def get_recall(self, rid: str) -> dict:
        with self.store.lock:
            return self._recall_view(rid)

    def list_recalls(self) -> list[dict]:
        with self.store.lock:
            ids = [r["id"] for r in self.conn.execute(
                "SELECT id FROM recall_orders ORDER BY published_at DESC, "
                "id").fetchall()]
            return [self._recall_view(rid) for rid in ids]

    def bike_status(self, bike_id: str) -> dict:
        """一辆车在所有召回单下的复验/隔离/放行综合状态。"""
        with self.store.lock:
            bike = self.conn.execute(
                "SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()
            if bike is None:
                raise ApiError(404, "not_found",
                               f"车辆 {bike_id} 不存在")
            imap = self.isolated_map()
            active = self.store._active_serials_on_bike(bike_id)
            scopes = self.conn.execute(
                "SELECT * FROM recall_bike_scopes WHERE bike_id=? "
                "ORDER BY recall_id, included_at, id",
                (bike_id,)).fetchall()
            recalls: dict[str, dict] = {}
            for sc in scopes:
                rid = sc["recall_id"]
                if rid not in recalls:
                    ro = self._require_recall(rid)
                    recalls[rid] = {
                        "recall_id": rid, "title": ro["title"],
                        "reason": ro["reason"],
                        "published_at": ro["published_at"],
                        "serials": [],
                    }
                recalls[rid]["serials"].append(
                    self._serial_case_view(rid, bike_id, sc, imap, active))
            recall_list = []
            blocking: list[dict] = []
            for rid, r in recalls.items():
                total = len(r["serials"])
                covered = sum(1 for s in r["serials"] if s["covered"])
                r["total"] = total
                r["covered"] = covered
                r["all_covered"] = covered == total
                recall_list.append(r)
                unc = [s["serial"] for s in r["serials"]
                       if not s["covered"]]
                if unc:
                    blocking.append({
                        "code": "uncovered_scope",
                        "recall_id": rid, "recall_title": r["title"],
                        "serials": unc})
            mounted_isolated = sorted(s for s in active if s in imap)
            if mounted_isolated:
                blocking.append({
                    "code": "isolated_serial_mounted",
                    "serials": mounted_isolated,
                    "recall_ids": sorted({rid for s in mounted_isolated
                                          for rid in imap[s]})})
            dealers = self._bike_dealers(bike_id)
            latest = self.conn.execute(
                "SELECT id, dealer_id, released_at, business_id "
                "FROM recall_releases WHERE bike_id=? "
                "ORDER BY released_at DESC, id LIMIT 1",
                (bike_id,)).fetchone()
            release_required = bike["status"] != "scrapped"
            releasable = release_required and not blocking
            return {
                "bike_id": bike_id,
                "model_id": bike["model_id"],
                "status": bike["status"],
                "release_required": release_required,
                "releasable": releasable,
                "blocking_reasons": blocking,
                "mounted_isolated_serials": mounted_isolated,
                "recalls": recall_list,
                "dealers": dealers,
                "latest_release": dict(latest) if latest else None,
            }

    def _bike_dealers(self, bike_id: str) -> list[dict]:
        ids: dict[str, None] = {}
        for r in self.conn.execute(
                "SELECT DISTINCT dealer_id FROM certifications "
                "WHERE bike_id=?", (bike_id,)).fetchall():
            ids[r["dealer_id"]] = None
        for r in self.conn.execute(
                "SELECT DISTINCT dealer_id FROM repair_appointments "
                "WHERE bike_id=?", (bike_id,)).fetchall():
            ids[r["dealer_id"]] = None
        out = []
        for did in ids:
            d = self.conn.execute(
                "SELECT id, name FROM dealers WHERE id=?", (did,)).fetchone()
            if d:
                out.append({"id": d["id"], "name": d["name"]})
        return sorted(out, key=lambda x: x["id"])

    def list_recall_bikes(self, recall_id: str | None = None,
                          bike_id: str | None = None,
                          dealer_id: str | None = None,
                          releasable: bool | None = None) -> list[dict]:
        with self.store.lock:
            sql = "SELECT DISTINCT bike_id FROM recall_bike_scopes"
            params: list[Any] = []
            if recall_id:
                sql += " WHERE recall_id=?"
                params.append(recall_id)
            if bike_id:
                sql += (" WHERE " if "WHERE" not in sql else " AND ") \
                    + "bike_id=?"
                params.append(bike_id)
            sql += " ORDER BY bike_id"
            ids = [r["bike_id"] for r in self.conn.execute(sql, params)]
            out: list[dict] = []
            for bid in ids:
                st = self.bike_status(bid)  # RLock 可重入
                if dealer_id and not any(
                        d["id"] == dealer_id for d in st["dealers"]):
                    continue
                if releasable is not None and st["releasable"] \
                        != releasable:
                    continue
                out.append(st)
            # 待处理(不可放行)在前, 同组按车号升序, 门店看板确定有序
            out.sort(key=lambda s: (s["releasable"], s["bike_id"]))
            return out

    def appointment_effects(self, appointment_id: str) -> list[dict]:
        """供预约详情视图挂载(调用方通常已持锁)。"""
        rows = self.conn.execute(
            "SELECT * FROM recall_appointment_effects WHERE appointment_id=? "
            "ORDER BY created_at, id", (appointment_id,)).fetchall()
        return [self._effect_view(r) for r in rows]


def isolated_map_ids(imap: dict[str, list[str]], serial: str) -> list[str]:
    return imap.get(serial, [])
