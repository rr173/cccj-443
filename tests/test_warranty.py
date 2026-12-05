"""保修结算端到端规则测试, 通过真实 HTTP 接口验证。

运行: python3 -I tests/test_warranty.py

覆盖: 索赔凭证校验矩阵、分组条件锁定、整数分分摊/额度上限/顺序/UTC 月份、
核准-更正(乐观修订)-撤销生命周期、结算单签发冻结/差额/幂等、
成功失败回执与入账冲回、撤销连带重分摊、并发签发/回执/更正/凭证占用、
重启后续对账。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bike_cert.http_app import build_server  # noqa: E402


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode())
            except Exception:
                return e.code, {}

    def post(self, path, payload):
        return self.call("POST", path, payload)

    def get(self, path):
        return self.call("GET", path)


PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def setup_world(c: Client) -> dict:
    _, sa = c.post("/suppliers", {"name": "甲旧件供应商"})
    _, sb = c.post("/suppliers", {"name": "乙旧件供应商"})
    _, sc = c.post("/suppliers", {"name": "丙重启厂"})
    _, sd = c.post("/suppliers", {"name": "丁同刻厂"})
    _, se = c.post("/suppliers", {"name": "戊时区厂"})
    _, sf = c.post("/suppliers", {"name": "己并发厂"})
    _, sg = c.post("/suppliers", {"name": "庚更正厂"})
    _, sn = c.post("/suppliers", {"name": "品牌新件中心仓"})

    def batch(supplier, name, qty):
        _, b = c.post("/batches", {
            "supplier_id": supplier["id"], "part_name": name,
            "physical_qty": qty, "unit_mass": 1.0,
            "recycled_mass_floor": 0.0})
        return b

    ba = batch(sa, "旧后花鼓甲", 12)
    bb = batch(sb, "旧后花鼓乙", 4)
    bc = batch(sc, "重启旧件", 4)
    bd = batch(sd, "同刻旧件", 4)
    be = batch(se, "时区旧件", 2)
    bf = batch(sf, "并发旧件", 4)
    bg = batch(sg, "更正旧件", 2)
    bn = batch(sn, "全新后花鼓", 24)

    _, model = c.post("/models", {"name": "保修车型X", "positions": [
        {"position": "rear_hub", "allows_combined": False},
        {"position": "front_hub", "allows_combined": False}]})
    _, ab = c.post("/assembly-batches",
                   {"model_id": model["id"], "size": 20})
    _, d1 = c.post("/dealers", {"name": "京城代步车行"})
    _, d2 = c.post("/dealers", {"name": "沪上骑行俱乐部"})

    def serials(b):
        return c.get(f"/batches/{b['id']}/serials")[1]["serials"]

    return {
        "sa": sa, "sb": sb, "sc": sc, "sd": sd, "se": se, "sf": sf, "sg": sg,
        "oa": serials(ba), "ob": serials(bb), "oc": serials(bc),
        "od": serials(bd), "oe": serials(be), "of": serials(bf),
        "og": serials(bg), "nn": serials(bn),
        "bikes": ab["bike_ids"], "d1": d1, "d2": d2,
    }


def make_wo(c: Client, bike: str, vf="2026-01-01T00:00:00Z",
            vu="2027-12-31T23:59:59Z") -> str:
    st, wo = c.post("/work-orders",
                    {"bike_id": bike, "valid_from": vf, "valid_until": vu})
    assert st == 200, wo
    return wo["id"]


def repair_pair(c: Client, w: dict, bike: str, old_s: dict, new_s: dict,
                t_rm: str, t_in: str, wo_id: str | None = None,
                pos_old="rear_hub", pos_new="rear_hub",
                old_install_time="2026-06-01T08:00:00Z") -> tuple[str, str, str]:
    """构造完整换件链, 返回 (wo_id, 拆下记录id, 新件安装记录id)。"""
    if wo_id is None:
        wo_id = make_wo(c, bike)
    payload = {"bike_id": bike, "serial": old_s["serial"],
               "position": pos_old, "event_time": old_install_time,
               "work_order_id": wo_id}
    st, r = c.post("/events", payload)
    assert st == 200, ("pre-install", r)
    st, r = c.post("/events", {
        "bike_id": bike, "serial": old_s["serial"], "position": pos_old,
        "event_type": "uninstall", "event_time": t_rm,
        "work_order_id": wo_id})
    assert st == 200, ("uninstall", r)
    st, r = c.post("/events", {
        "bike_id": bike, "serial": new_s["serial"], "position": pos_new,
        "event_time": t_in, "work_order_id": wo_id})
    assert st == 200, ("new-install", r)
    evs = c.get(f"/work-orders/{wo_id}/events")[1]["events"]
    old_ev = max((e for e in evs if e["event_type"] == "uninstall"
                  and e["serial"] == old_s["serial"]),
                 key=lambda e: e["event_time"])
    new_ev = max((e for e in evs if e["event_type"] == "install"
                  and e["serial"] == new_s["serial"]),
                 key=lambda e: e["event_time"])
    return wo_id, old_ev["id"], new_ev["id"]


def submit_claim(c, w, wo_id, d, old_eid, new_eid, biz=None):
    payload = {"work_order_id": wo_id, "dealer_id": d["id"],
               "old_event_id": old_eid, "new_event_id": new_eid}
    if biz:
        payload["business_id"] = biz
    return c.post("/warranty/claims", payload)


def approve(c, cid, amount, biz=None):
    p = {"amount_cents": amount}
    if biz:
        p["business_id"] = biz
    return c.post(f"/warranty/claims/{cid}/approve", p)


def get_payable(rec, ptype, pid):
    for p in rec["payables"]:
        if p["payer_type"] == ptype and p["payer_id"] == pid:
            return p
    return None


def claim_view(payable, cid):
    for cl in payable["claims"]:
        if cl["claim_id"] == cid:
            return cl
    return None


def snap_recon(rec):
    out = {}
    for p in rec["payables"]:
        out[(p["payer_type"], p["payer_id"])] = (
            p["current_bear_cents"], p["posted_cents"],
            p["in_transit_cents"], p["current_minus_posted_cents"],
            {cl["claim_id"]: (cl["current_share_cents"], cl["posted_cents"],
                              cl["pending_delta_cents"])
             for cl in p["claims"]})
    return out


def run_server(db_path: str):
    server = build_server(db_path, 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, t, Client(f"http://127.0.0.1:{port}")


def main():
    tmp = tempfile.mkdtemp(prefix="warranty_test_")
    db_path = os.path.join(tmp, "warranty.db")
    server, _st, c = run_server(db_path)
    try:
        w = setup_world(c)
        bikes = w["bikes"]
        d1, d2 = w["d1"], w["d2"]

        print("\n[A] 分组条件登记与锁定")
        st, b = c.post("/warranty/group-rules",
                       {"supplier_id": w["sa"]["id"], "month": "2026-11",
                        "ratio_bp": 3000, "cap_cents": 6000})
        check("登记 G1 条件成功(未锁定)", st == 200 and b["locked"] == 0, b)
        st, _ = c.post("/warranty/group-rules",
                       {"supplier_id": w["sa"]["id"], "month": "2026-11",
                        "ratio_bp": 99999, "cap_cents": 1})
        check("万分比越界拒绝", st == 400)
        st, _ = c.post("/warranty/group-rules",
                       {"supplier_id": w["sa"]["id"], "month": "2026-11",
                        "ratio_bp": 1000, "cap_cents": -1})
        check("额度为负拒绝", st == 400)
        st, _ = c.post("/warranty/group-rules",
                       {"supplier_id": w["sa"]["id"], "month": "2026-13",
                        "ratio_bp": 1000, "cap_cents": 1})
        check("月份格式拒绝", st == 400)
        st, _ = c.post("/warranty/group-rules",
                       {"supplier_id": "no-such-supplier", "month": "2026-11",
                        "ratio_bp": 1000, "cap_cents": 1})
        check("未知供应商 404", st == 404)
        c.post("/warranty/group-rules",
               {"supplier_id": w["sb"]["id"], "month": "2026-12",
                "ratio_bp": 5000, "cap_cents": 100000})
        c.post("/warranty/group-rules",
               {"supplier_id": w["sd"]["id"], "month": "2026-12",
                "ratio_bp": 10000, "cap_cents": 15000})
        c.post("/warranty/group-rules",
               {"supplier_id": w["se"]["id"], "month": "2026-11",
                "ratio_bp": 10000, "cap_cents": 100000})

        print("\n[B] 索赔凭证校验矩阵")
        st, _ = c.post("/warranty/claims", {})
        check("缺字段 400", st == 400)
        st, _ = submit_claim(c, w, "NO-WO", d1, "e1", "e2")
        check("未知工单 404", st == 404)
        st, _ = submit_claim(c, w, make_wo(c, bikes[0]), {"id": "NO-DEALER"},
                             "e1", "e2")
        check("未知经销商 404", st == 404)

        # C1 主链: b0, 11-05
        wo1, u1, i1 = repair_pair(
            c, w, bikes[0], w["oa"][0], w["nn"][0],
            "2026-11-05T09:00:00Z", "2026-11-05T09:05:00Z")
        c.post(f"/work-orders/{wo1}/close", {})
        st, c1 = submit_claim(c, w, wo1, d1, u1, i1, biz="CLM-C1")
        check("合规索赔录入成功(待核准)",
              st == 200 and c1["status"] == "submitted"
              and c1["current_revision"] == 0
              and c1["repair_month"] == "2026-11"
              and c1["old_supplier_id"] == w["sa"]["id"]
              and c1["position"] == "rear_hub", c1)
        c1id = c1["id"]
        st, replay = submit_claim(c, w, wo1, d1, u1, i1, biz="CLM-C1")
        check("同业务编号原样重送返回原索赔",
              st == 200 and replay["id"] == c1id, replay)
        st, conflict = c.post("/warranty/claims", {
            "business_id": "CLM-C1", "work_order_id": wo1,
            "dealer_id": d2["id"], "old_event_id": u1, "new_event_id": i1})
        check("同编号不同内容拒绝", st == 409
              and conflict["error"] == "idempotency_conflict", conflict)
        st, dup = submit_claim(c, w, wo1, d1, u1, i1, biz="CLM-DUP")
        check("同一对记录第二笔索赔拒绝", st == 409
              and dup["error"] == "event_already_used", dup)

        # 工单未关闭 -> 关闭后 C2 可录 (b1)
        wo_open, uo, io = repair_pair(
            c, w, bikes[1], w["oa"][1], w["nn"][1],
            "2026-11-10T09:00:00Z", "2026-11-10T09:05:00Z")
        st, _ = submit_claim(c, w, wo_open, d1, uo, io)
        check("工单未关闭 -> 409", st == 409)
        c.post(f"/work-orders/{wo_open}/close", {})
        st, c2 = submit_claim(c, w, wo_open, d1, uo, io, biz="CLM-C2")
        check("关闭后可录入 C2", st == 200 and c2["status"] == "submitted", c2)
        c2id = c2["id"]

        st, bad = submit_claim(c, w, wo1, d1, u1, u1)
        check("new_event 必须是 install", st == 400
              and bad["error"] == "bad_evidence", bad)

        # 时间超出工单有效期: 窄工单 + 实时事件(时间=当前) (b6)
        wo_narrow = make_wo(c, bikes[6],
                            "2026-11-01T00:00:00Z",
                            "2026-11-30T23:59:59Z")
        for ev in (
            {"bike_id": bikes[6], "serial": w["oa"][5]["serial"],
             "position": "rear_hub"},
            {"bike_id": bikes[6], "serial": w["oa"][5]["serial"],
             "position": "rear_hub", "event_type": "uninstall"},
            {"bike_id": bikes[6], "serial": w["nn"][7]["serial"],
             "position": "rear_hub"}):
            ev["work_order_id"] = wo_narrow
            c.post("/events", ev)
        c.post(f"/work-orders/{wo_narrow}/close", {})
        evs = c.get(f"/work-orders/{wo_narrow}/events")[1]["events"]
        u_out = max(e for e in evs if e["event_type"] == "uninstall"
                    and e["serial"] == w["oa"][5]["serial"])
        i_out = max(e for e in evs if e["event_type"] == "install"
                    and e["serial"] == w["nn"][7]["serial"])
        st, bad = submit_claim(c, w, wo_narrow, d1, u_out["id"], i_out["id"])
        check("实际时间超出工单有效期 -> 409",
              st == 409 and bad["error"] == "event_outside_work_order", bad)

        # 拆件晚于装件 (b7)
        wo_t, ut, it = repair_pair(
            c, w, bikes[7], w["oa"][6], w["nn"][8],
            "2026-11-10T10:10:00Z", "2026-11-10T10:00:00Z")
        c.post(f"/work-orders/{wo_t}/close", {})
        st, bad = submit_claim(c, w, wo_t, d1, ut, it)
        check("拆件晚于装件 -> 400", st == 400
              and bad["error"] == "time_order", bad)

        # 部位不一致 (b8)
        wo_p, up, ip = repair_pair(
            c, w, bikes[8], w["oa"][7], w["nn"][9],
            "2026-11-11T09:00:00Z", "2026-11-11T09:05:00Z",
            pos_new="front_hub")
        c.post(f"/work-orders/{wo_p}/close", {})
        st, bad = submit_claim(c, w, wo_p, d1, up, ip)
        check("拆/装部位不同 -> 400", st == 400
              and bad["error"] == "position_mismatch", bad)

        # 记录不归属所引用工单 (事件在 b9/wo_a, 索赔引用 b10 的 wo_b)
        wo_a, ua, ia = repair_pair(
            c, w, bikes[9], w["oa"][8], w["nn"][10],
            "2026-11-12T09:00:00Z", "2026-11-12T09:05:00Z")
        wo_b = make_wo(c, bikes[10])
        c.post(f"/work-orders/{wo_b}/close", {})
        st, bad = submit_claim(c, w, wo_b, d1, ua, ia)
        check("记录归属其他工单 -> 400", st == 400
              and bad["error"] == "event_work_order_mismatch", bad)

        # 同序列 (b13)
        wo_s, us, is_ = repair_pair(
            c, w, bikes[13], w["oa"][10], w["oa"][10],
            "2026-11-13T09:00:00Z", "2026-11-13T09:05:00Z")
        c.post(f"/work-orders/{wo_s}/close", {})
        st, bad = submit_claim(c, w, wo_s, d1, us, is_)
        check("新旧件同序列 -> 400", st == 400
              and bad["error"] == "same_serial", bad)

        # 缺分组规则: 戊厂 oe[0] 的索赔落在 2026-12 (Z 时间) (b5)
        wo_e, ue, ie = repair_pair(
            c, w, bikes[5], w["oe"][0], w["nn"][12],
            "2026-12-01T07:20:00Z", "2026-12-01T07:30:00Z")
        c.post(f"/work-orders/{wo_e}/close", {})
        st, ce = submit_claim(c, w, wo_e, d2, ue, ie, biz="CLM-E")
        check("戊厂 12 月索赔录入", st == 200
              and ce["repair_month"] == "2026-12", ce.get("repair_month"))
        st, bad = approve(c, ce["id"], 5000)
        check("未登记分组条件不得核准", st == 400
              and bad["error"] == "group_rule_missing", bad)

        print("\n[C] 核准锁定与整数分分摊")
        st, a1 = approve(c, c1id, 10000, biz="APR-C1")
        check("C1 核准 rev1: 3000bp*10000 -> 供应商 3000/品牌 7000",
              st == 200 and a1["status"] == "approved"
              and a1["current_revision"] == 1
              and a1["allocation"]["supplier"]["supplier_cents"] == 3000
              and a1["allocation"]["brand_cents"] == 7000, a1.get("allocation"))
        st, rule_upd = c.post("/warranty/group-rules",
                               {"supplier_id": w["sa"]["id"], "month": "2026-11",
                                "ratio_bp": 1000, "cap_cents": 999})
        check("首笔核准后组条件锁定, 改规则 409",
              st == 409 and rule_upd["error"] == "group_locked", rule_upd)
        rules = c.get("/warranty/group-rules?month=2026-11")[1]
        g1 = next(r for r in rules if r["supplier_id"] == w["sa"]["id"])
        check("锁定后原比例/额度不变且 locked=1",
              g1["ratio_bp"] == 3000 and g1["cap_cents"] == 6000
              and g1["locked"] == 1 and g1["locked_at"], g1)
        st, _ = approve(c, c1id, 999)
        check("已核准索赔不能重复核准", st == 409)

        # C2=20000: C1 用 3000 剩 3000; C2 名义 6000 -> 封顶 3000
        st, a2 = approve(c, c2id, 20000, biz="APR-C2")
        check("C2 核准: 名义 6000 被剩余额度压到 3000, 品牌 17000",
              st == 200
              and a2["allocation"]["supplier"]["nominal_supplier_cents"] == 6000
              and a2["allocation"]["supplier"]["supplier_cents"] == 3000
              and a2["allocation"]["supplier"]["cap_binding"] is True
              and a2["allocation"]["brand_cents"] == 17000,
              a2.get("allocation"))

        # 迟报 C3 (b2, 11-20, D2) =10000: 额度尽 -> 供应商 0
        wo3, u3, i3 = repair_pair(
            c, w, bikes[2], w["oa"][2], w["nn"][2],
            "2026-11-20T09:00:00Z", "2026-11-20T09:05:00Z")
        c.post(f"/work-orders/{wo3}/close", {})
        st, c3 = submit_claim(c, w, wo3, d2, u3, i3, biz="CLM-C3")
        check("迟报 C3 录入仍归原维修月 2026-11", st == 200
              and c3["repair_month"] == "2026-11", c3)
        c3id = c3["id"]
        st, a3 = approve(c, c3id, 10000, biz="APR-C3")
        check("C3: 额度用尽供应商 0/品牌 10000",
              st == 200
              and a3["allocation"]["supplier"]["supplier_cents"] == 0
              and a3["allocation"]["brand_cents"] == 10000
              and a3["allocation"]["supplier"]["cap_remaining_before_cents"] == 0,
              a3.get("allocation"))

        # 更正 C1 -> 30000 (base=1): C1 吃掉全部 6000 额度, C2 连带变 0
        st, corr = c.post(f"/warranty/claims/{c1id}/correct",
                          {"amount_cents": 30000, "base_revision": 1,
                           "business_id": "COR-C1-1"})
        check("C1 更正 rev2: 供应商封顶 6000/品牌 24000",
              st == 200 and corr["current_revision"] == 2
              and corr["allocation"]["supplier"]["supplier_cents"] == 6000
              and corr["allocation"]["brand_cents"] == 24000,
              corr.get("allocation"))
        st, stale = c.post(f"/warranty/claims/{c1id}/correct",
                           {"amount_cents": 1, "base_revision": 1})
        check("陈旧 base_revision 拒绝", st == 409
              and stale["error"] == "revision_conflict", stale)
        c1_now = c.get(f"/warranty/claims/{c1id}")[1]
        check("被拒更正不改变金额(仍 30000, rev2)",
              c1_now["current_revision"] == 2
              and c1_now["revisions"][-1]["amount_cents"] == 30000)
        c2_now = c.get(f"/warranty/claims/{c2id}")[1]
        check("C1 扩额连带: C2 供应商份额 3000 -> 0",
              c2_now["allocation"]["supplier"]["supplier_cents"] == 0
              and c2_now["allocation"]["brand_cents"] == 20000,
              c2_now.get("allocation"))

        print("\n[D] 同刻顺序与 UTC 月份边界")
        ts_tie = "2026-12-25T12:00:00Z"
        wo5, u5, i5 = repair_pair(
            c, w, bikes[3], w["od"][0], w["nn"][3],
            "2026-12-25T11:55:00Z", ts_tie)
        wo6, u6, i6 = repair_pair(
            c, w, bikes[4], w["od"][1], w["nn"][4],
            "2026-12-25T11:55:00Z", ts_tie)
        c.post(f"/work-orders/{wo5}/close", {})
        c.post(f"/work-orders/{wo6}/close", {})
        _, t5 = submit_claim(c, w, wo5, d1, u5, i5, biz="CLM-T5")
        _, t6 = submit_claim(c, w, wo6, d2, u6, i6, biz="CLM-T6")
        approve(c, t5["id"], 10000, biz="APR-T5")
        approve(c, t6["id"], 10000, biz="APR-T6")
        rec_tie = c.get("/warranty/reconciliation?month=2026-12")[1]
        p_tie = get_payable(rec_tie, "supplier", w["sd"]["id"])
        s5 = claim_view(p_tie, t5["id"])
        s6 = claim_view(p_tie, t6["id"])
        first_cid = t5["id"] if i5 < i6 else t6["id"]
        first_view = s5 if t5["id"] == first_cid else s6
        second_view = s6 if t5["id"] == first_cid else s5
        check("同刻按安装记录编号升序: 编号小者先拿满 10000",
              first_view["current_share_cents"] == 10000,
              (i5, i6, s5, s6))
        check("上限 15000: 后者得剩余 5000, 品牌补 5000",
              second_view["current_share_cents"] == 5000
              and second_view["allocation_trace"]["brand_cents"] == 5000,
              second_view)

        # +08:00 的 12-01 07:30 == UTC 11-30 23:30 -> 归入 2026-11 (b19)
        wo_b, ub, ib = repair_pair(
            c, w, bikes[19], w["oe"][1], w["nn"][13],
            "2026-12-01T07:20:00+08:00", "2026-12-01T07:30:00+08:00")
        c.post(f"/work-orders/{wo_b}/close", {})
        _, cb = submit_claim(c, w, wo_b, d1, ub, ib, biz="CLM-BOUND")
        check("带时区时间归一到 UTC 月份 2026-11",
              cb["repair_month"] == "2026-11"
              and cb["new_install_time"] == "2026-11-30T23:30:00Z", cb)
        st, ab = approve(c, cb["id"], 4000, biz="APR-BOUND")
        check("边界组(戊/11月)可核准", st == 200 and ab["status"] == "approved", ab)
        rec_nov = c.get("/warranty/reconciliation?month=2026-11")[1]
        p_bound = get_payable(rec_nov, "supplier", w["se"]["id"])
        check("边界索赔出现在 11 月核对", p_bound is not None
              and claim_view(p_bound, cb["id"])["current_share_cents"] == 4000)
        check("12 月核对不含戊厂",
              get_payable(c.get("/warranty/reconciliation?month=2026-12")[1],
                          "supplier", w["se"]["id"]) is None)

        print("\n[E] 结算单全周期: 签发/冻结/回执/冲回/撤销连带")
        # 把 G1 调整到一组手算清晰的当前状态:
        # C1 更正回 10000 (base rev2 -> rev3); C2 更正为 12345 (base rev1 -> rev2)
        st, c1r3 = c.post(f"/warranty/claims/{c1id}/correct",
                          {"amount_cents": 10000, "base_revision": 2,
                           "business_id": "COR-C1-BACK"})
        check("C1 回到 10000 rev3", st == 200
              and c1r3["allocation"]["supplier"]["supplier_cents"] == 3000
              and c1r3["allocation"]["brand_cents"] == 7000)
        st, c2r2 = c.post(f"/warranty/claims/{c2id}/correct",
                          {"amount_cents": 12345, "base_revision": 1,
                           "business_id": "COR-C2-1"})
        # 重算 G1(3000bp cap6000), 顺序 C1(11-05),C2(11-10),C3(11-20):
        # C1=10000 名义3000 -> 3000 剩3000
        # C2=12345 名义3703 -> min(3703,3000)=3000 剩0
        # C3=10000 名义3000 -> 0
        check("C2 更正 12345 rev2 后被剩余额度压到 3000",
              st == 200 and c2r2["current_revision"] == 2
              and c2r2["allocation"]["supplier"]["supplier_cents"] == 3000
              and c2r2["allocation"]["brand_cents"] == 9345,
              c2r2.get("allocation"))

        st, iss1 = c.post("/warranty/statements", {
            "business_id": "ISS-SA-11-001", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        check("签发甲供应商 11 月单: 2 个非零行(C3 份额0跳过)",
              st == 200 and iss1["status"] == "open"
              and iss1["line_count"] == 2
              and [ln["claim_id"] for ln in iss1["lines"]] == [c1id, c2id]
              and iss1["total_line_cents"] == 6000, iss1)
        l1 = iss1["lines"][0]
        l2 = iss1["lines"][1]
        check("C1 行 +3000 且标明收款经销商",
              l1["amount_cents"] == 3000 and l1["share_cents"] == 3000
              and l1["posted_before_cents"] == 0
              and l1["dealer_id"] == d1["id"]
              and l1["basis"]["allocation"]["ratio_bp"] == 3000, l1)
        check("C2 行 +3000(名义 3703 向下取整后封顶)",
              l2["amount_cents"] == 3000
              and l2["basis"]["allocation"]["nominal_supplier_cents"] == 3703
              and l2["basis"]["allocation"]["cap_binding"] is True
              and l2["dealer_id"] == d1["id"], l2)

        st, iss1_replay = c.post("/warranty/statements", {
            "business_id": "ISS-SA-11-001", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        check("签发同编号原样重送返回原单",
              st == 200 and iss1_replay["id"] == iss1["id"]
              and iss1_replay["total_line_cents"] == 6000)
        st, idc = c.post("/warranty/statements", {
            "business_id": "ISS-SA-11-001", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-12"})
        check("签发同编号不同内容拒绝", st == 409
              and idc["error"] == "idempotency_conflict", idc)
        st, busy = c.post("/warranty/statements", {
            "business_id": "ISS-SA-11-002", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        check("有待确认单时新签发被拒", st == 409
              and busy["error"] == "statement_in_progress", busy)

        # 待单期间更正 C1 -> 9000 (base rev3 -> rev4); 单上快照冻结
        st, _ = c.post(f"/warranty/claims/{c1id}/correct",
                       {"amount_cents": 9000, "base_revision": 3,
                        "business_id": "COR-C1-FREEZE"})
        check("待单期间可继续更正", st == 200)
        l1b = next(ln for ln in c.get(
            f"/warranty/statements/{iss1['id']}")[1]["lines"]
            if ln["claim_id"] == c1id)
        check("已签发单行金额与依据冻结(+3000, 依据 rev3/10000)",
              l1b["amount_cents"] == 3000 and l1b["revision_no"] == 3
              and l1b["claim_amount_cents"] == 10000
              and l1b["basis"]["allocation"]["amount_cents"] == 10000, l1b)

        # 回执: C1 成功; C2 失败 -> 整单结案
        st, rcp1 = c.post(
            f"/warranty/statement-lines/{l1['id']}/receipts",
            {"business_id": "RCP-SA-C1-1", "result": "success",
             "note": "本地模拟付款成功"})
        check("C1 成功回执入账, 单仍 open 剩 1 行",
              st == 200 and rcp1["posted_to_ledger"] is True
              and rcp1["statement_status"] == "open"
              and rcp1["lines_remaining"] == 1, rcp1)
        st, rcp2 = c.post(
            f"/warranty/statement-lines/{l2['id']}/receipts",
            {"business_id": "RCP-SA-C2-1", "result": "failed",
             "note": "模拟回执失败"})
        check("C2 失败回执不入账, 整单 closed",
              st == 200 and rcp2["posted_to_ledger"] is False
              and rcp2["statement_status"] == "closed"
              and rcp2["lines_remaining"] == 0, rcp2)
        st, rcp1_replay = c.post(
            f"/warranty/statement-lines/{l1['id']}/receipts",
            {"business_id": "RCP-SA-C1-1", "result": "success",
             "note": "本地模拟付款成功"})
        check("回执同编号重送返回原结果",
              st == 200 and rcp1_replay["receipt_id"] == rcp1["receipt_id"]
              and rcp1_replay["posted_to_ledger"] is True)
        st, rcp_conf = c.post(
            f"/warranty/statement-lines/{l1['id']}/receipts",
            {"business_id": "RCP-SA-C1-1", "result": "failed"})
        check("回执同编号不同内容拒绝", st == 409
              and rcp_conf["error"] == "idempotency_conflict", rcp_conf)
        st, double = c.post(
            f"/warranty/statement-lines/{l2['id']}/receipts",
            {"business_id": "RCP-SA-C2-NEW", "result": "success"})
        check("已结案行换回执号再回执拒绝", st == 409
              and double["error"] == "line_already_receipted", double)

        rec = c.get("/warranty/reconciliation?month=2026-11")[1]
        p_sa = get_payable(rec, "supplier", w["sa"]["id"])
        check("核对: C1 已入账 3000 / C2 失败入账 0",
              claim_view(p_sa, c1id)["posted_cents"] == 3000
              and claim_view(p_sa, c2id)["posted_cents"] == 0, p_sa)
        check("核对: 首单结案后在途为 0",
              p_sa["in_transit_cents"] == 0
              and p_sa["open_statement_id"] is None, p_sa)

        # 品牌 11 月单: 当前 C1=9000(rev4) 分摊 sup 2700;
        # C2=12345 sup 3300; C3=10000 sup 0 -> 品牌 6300/9045/10000
        st, iss_b1 = c.post("/warranty/statements", {
            "business_id": "ISS-BR-11-001", "payer_type": "brand",
            "month": "2026-11"})
        check("签发品牌 11 月单(3 行: 戊厂边界索赔品牌承担0跳过)",
              st == 200 and iss_b1["line_count"] == 3, iss_b1)
        b1 = next(ln for ln in iss_b1["lines"] if ln["claim_id"] == c1id)
        b2 = next(ln for ln in iss_b1["lines"] if ln["claim_id"] == c2id)
        b3 = next(ln for ln in iss_b1["lines"] if ln["claim_id"] == c3id)
        check("品牌行 C1=6300(含供应商额度轨迹)",
              b1["amount_cents"] == 6300 and b1["share_cents"] == 6300
              and b1["basis"]["supplier_allocation"]["supplier_cents"] == 2700
              and b1["dealer_name"] == d1["name"], b1)
        check("品牌行 C2=9045(额度溢出由品牌承担)",
              b2["amount_cents"] == 9045
              and b2["basis"]["supplier_allocation"]["supplier_cents"] == 3300,
              b2)
        check("品牌行 C3=10000(供应商份额 0)",
              b3["amount_cents"] == 10000 and b3["dealer_id"] == d2["id"], b3)
        for ln, biz in ((b1, "RCP-BR-C1-1"), (b2, "RCP-BR-C2-1"),
                       (b3, "RCP-BR-C3-1")):
            st, rr = c.post(
                f"/warranty/statement-lines/{ln['id']}/receipts",
                {"business_id": biz, "result": "success"})
            assert st == 200, rr
        check("品牌单全部成功回执后 closed",
              c.get(f"/warranty/statements/{iss_b1['id']}")[1]["status"]
              == "closed")

        # 第二轮供应商单: C1 当前 sup 2700 - 已入账 3000 = -300 冲回;
        # C2 当前 sup 3300 - 0 = +3300; C3 仍 0
        st, iss_sa2 = c.post("/warranty/statements", {
            "business_id": "ISS-SA-11-003", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        check("结案后可再次签发供应商单(2 行)",
              st == 200 and iss_sa2["line_count"] == 2, iss_sa2)
        n1 = next(ln for ln in iss_sa2["lines"] if ln["claim_id"] == c1id)
        n2 = next(ln for ln in iss_sa2["lines"] if ln["claim_id"] == c2id)
        check("C1 负差额 -300 应冲回", n1["amount_cents"] == -300, n1)
        check("C2 +3300(失败释放后重新出单)", n2["amount_cents"] == 3300, n2)
        c.post(f"/warranty/statement-lines/{n1['id']}/receipts",
               {"business_id": "RCP-SA-C1-R2", "result": "success"})
        st, rr = c.post(
            f"/warranty/statement-lines/{n2['id']}/receipts",
            {"business_id": "RCP-SA-C2-R2", "result": "success"})
        check("C2 第二轮成功回执并结案", st == 200
              and rr["statement_status"] == "closed", rr)
        p_sa = get_payable(c.get(
            "/warranty/reconciliation?month=2026-11")[1],
            "supplier", w["sa"]["id"])
        check("冲回后 C1 供应商净额 2700=当前承担",
              claim_view(p_sa, c1id)["posted_cents"] == 2700
              and claim_view(p_sa, c1id)["pending_delta_cents"] == 0)
        check("C2 供应商入账 3300=当前承担",
              claim_view(p_sa, c2id)["posted_cents"] == 3300
              and claim_view(p_sa, c2id)["pending_delta_cents"] == 0)

        # 撤销 C2 (base rev2): 原记录保留; 额度释放连带 C3 供应商 0->3000、
        # 品牌 C3 10000->7000
        st, rev = c.post(f"/warranty/claims/{c2id}/revoke",
                         {"base_revision": 2, "business_id": "REV-C2"})
        check("C2 撤销成功 rev3 revoked",
              st == 200 and rev["status"] == "revoked"
              and rev["current_revision"] == 3
              and len(rev["revisions"]) == 3, rev)
        c2_detail = c.get(f"/warranty/claims/{c2id}")[1]
        check("撤销后原核准记录与换件凭证仍可查",
              c2_detail["revisions"][0]["kind"] == "approve"
              and c2_detail["revisions"][0]["amount_cents"] == 20000
              and c2_detail["old_event"]["id"] == uo
              and c2_detail["new_event"]["id"] == io, c2_detail)
        st, _ = submit_claim(c, w, wo_open, d1, uo, io,
                             biz="CLM-REUSE-AFTER-REV")
        check("撤销索赔的凭证仍占用, 不可再用于新索赔", st == 409)
        p_sa = get_payable(c.get(
            "/warranty/reconciliation?month=2026-11")[1],
            "supplier", w["sa"]["id"])
        check("撤销连带: C3 供应商份额 0 -> 3000(额度释放)",
              claim_view(p_sa, c3id)["current_share_cents"] == 3000
              and claim_view(p_sa, c3id)["pending_delta_cents"] == 3000,
              claim_view(p_sa, c3id))

        st, iss_sa3 = c.post("/warranty/statements", {
            "business_id": "ISS-SA-11-004", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        sa3_map = {ln["claim_id"]: ln for ln in iss_sa3["lines"]}
        check("撤销后供应商单含 C2 冲回 -3300 与 C3 连带 +3000",
              st == 200 and set(sa3_map) == {c2id, c3id}
              and sa3_map[c2id]["amount_cents"] == -3300
              and sa3_map[c3id]["amount_cents"] == 3000, iss_sa3)
        c.post(f"/warranty/statement-lines/{sa3_map[c2id]['id']}/receipts",
                {"business_id": "RCP-SA-C2-REV", "result": "success"})
        c.post(f"/warranty/statement-lines/{sa3_map[c3id]['id']}/receipts",
               {"business_id": "RCP-SA-C3-CASCADE", "result": "success"})

        st, iss_br2 = c.post("/warranty/statements", {
            "business_id": "ISS-BR-11-002", "payer_type": "brand",
            "month": "2026-11"})
        br2_map = {ln["claim_id"]: ln for ln in iss_br2["lines"]}
        check("品牌单含 C2 冲回 -9045 与 C3 连带冲回 -3000",
              st == 200 and set(br2_map) == {c2id, c3id}
              and br2_map[c2id]["amount_cents"] == -9045
              and br2_map[c3id]["amount_cents"] == -3000, iss_br2)
        c.post(f"/warranty/statement-lines/{br2_map[c2id]['id']}/receipts",
               {"business_id": "RCP-BR-C2-REV", "result": "success"})
        c.post(f"/warranty/statement-lines/{br2_map[c3id]['id']}/receipts",
               {"business_id": "RCP-BR-C3-CASCADE", "result": "success"})

        print("\n[F] 核对汇总与无差额保护")
        rec_nov_final = c.get("/warranty/reconciliation?month=2026-11")[1]
        p_sa = get_payable(rec_nov_final, "supplier", w["sa"]["id"])
        p_br = get_payable(rec_nov_final, "brand", BRAND)
        check("甲供应商 11 月: 当前承担 2700+3000=5700, 入账净额 5700",
              p_sa["current_bear_cents"] == 5700
              and p_sa["posted_cents"] == 5700
              and p_sa["current_minus_posted_cents"] == 0
              and p_sa["in_transit_cents"] == 0, p_sa)
        check("品牌 11 月(含戊厂0): 当前 6300+7000=13300, 入账 13300",
              p_br["current_bear_cents"] == 13300
              and p_br["posted_cents"] == 13300
              and p_br["current_minus_posted_cents"] == 0, p_br)
        st, none_iss = c.post("/warranty/statements", {
            "business_id": "ISS-SA-NONE", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        check("全部结清后供应商无差额出单 409", st == 409
              and none_iss["error"] == "no_settlement_diff", none_iss)
        st, none_br = c.post("/warranty/statements", {
            "business_id": "ISS-BR-NONE", "payer_type": "brand",
            "month": "2026-11"})
        check("品牌无差额出单 409", st == 409
              and none_br["error"] == "no_settlement_diff", none_br)
        st, _ = c.post("/warranty/statements",
                       {"payer_type": "brand", "month": "2026-11"})
        check("签发缺业务编号 400", st == 400)
        lst = c.get("/warranty/statements?month=2026-11")[1]
        check("结算单列表可查且带回执进度(此时 11 月共 5 张单)",
              len(lst) == 5 and all("receipted_lines" in s for s in lst), lst)
        clist = c.get(f"/warranty/claims?dealer_id={d2['id']}")[1]
        check("索赔按经销商过滤",
              all(x["dealer_id"] == d2["id"] for x in clist) and clist)
        rules = c.get("/warranty/group-rules")[1]
        check("分组条件列表齐全(A 节登记 4 组)",
              len(rules) == 4
              and {(r["supplier_id"], r["month"]) for r in rules} == {
                  (w["sa"]["id"], "2026-11"),
                  (w["sb"]["id"], "2026-12"),
                  (w["sd"]["id"], "2026-12"),
                  (w["se"]["id"], "2026-11")}, rules)

        print("\n[G] 并发: 签发/回执/更正/凭证占用")
        # G1 并发签发 + 并发回执: 己厂 2026-12 单笔 Q1 (b16)
        c.post("/warranty/group-rules",
               {"supplier_id": w["sf"]["id"], "month": "2026-12",
                "ratio_bp": 5000, "cap_cents": 10 ** 9})
        wo_q1, q1u, q1i = repair_pair(
            c, w, bikes[16], w["of"][0], w["nn"][15],
            "2026-12-10T09:00:00Z", "2026-12-10T09:05:00Z")
        c.post(f"/work-orders/{wo_q1}/close", {})
        _, q1 = submit_claim(c, w, wo_q1, d1, q1u, q1i, biz="CLM-Q1")
        approve(c, q1["id"], 10000, biz="APR-Q1")
        barrier = threading.Barrier(5)

        def race_issue(i):
            barrier.wait()
            return c.post("/warranty/statements", {
                "business_id": f"RACE-ISS-{i}", "payer_type": "supplier",
                "payer_id": w["sf"]["id"], "month": "2026-12"})

        with ThreadPoolExecutor(5) as ex:
            r_iss = list(ex.map(race_issue, range(5)))
        ok_iss = [r for r in r_iss if r[0] == 200]
        bad_iss = [r for r in r_iss if r[0] != 200]
        check("5 个并发签发恰有 1 个成功, 其余 409",
              len(ok_iss) == 1 and len(bad_iss) == 4
              and all(r[0] == 409 for r in bad_iss),
              [r[0] for r in r_iss])
        win_stmt = ok_iss[0][1]
        check("并发获胜单恰有 Q1 一行 +5000",
              win_stmt["line_count"] == 1
              and win_stmt["lines"][0]["amount_cents"] == 5000, win_stmt)
        win_line = win_stmt["lines"][0]["id"]
        barrier2 = threading.Barrier(5)

        def race_receipt(i):
            barrier2.wait()
            return c.post(
                f"/warranty/statement-lines/{win_line}/receipts",
                {"business_id": f"RACE-RCP-{i}", "result": "success"})

        with ThreadPoolExecutor(5) as ex:
            r_rcp = list(ex.map(race_receipt, range(5)))
        ok_rcp = [r for r in r_rcp if r[0] == 200]
        check("5 个并发回执恰有 1 个结案成功",
              len(ok_rcp) == 1
              and all(r[0] == 409 for r in r_rcp if r[0] != 200),
              [r[0] for r in r_rcp])
        st, ws = c.get(f"/warranty/statements/{win_stmt['id']}")
        check("并发回执后整单 closed 且仅一笔入账",
              ws["status"] == "closed"
              and ws["lines"][0]["receipt"]["result"] == "success", ws)
        p_sf = get_payable(c.get(
            "/warranty/reconciliation?month=2026-12")[1],
            "supplier", w["sf"]["id"])
        check("并发回执入账 5000 无重复",
              p_sf["posted_cents"] == 5000
              and claim_view(p_sf, q1["id"])["posted_cents"] == 5000, p_sf)

        # 并发更正同一修订: 庚厂 Q2 (b15)
        c.post("/warranty/group-rules",
               {"supplier_id": w["sg"]["id"], "month": "2026-11",
                "ratio_bp": 5000, "cap_cents": 10 ** 9})
        wo_q2, q2u, q2i = repair_pair(
            c, w, bikes[15], w["og"][0], w["nn"][17],
            "2026-11-18T09:00:00Z", "2026-11-18T09:05:00Z")
        c.post(f"/work-orders/{wo_q2}/close", {})
        _, q2 = submit_claim(c, w, wo_q2, d2, q2u, q2i, biz="CLM-Q2")
        approve(c, q2["id"], 10000, biz="APR-Q2")
        barrier3 = threading.Barrier(4)
        amounts = [11000, 12000, 13000, 14000]

        def race_correct(i):
            barrier3.wait()
            return c.post(f"/warranty/claims/{q2['id']}/correct",
                          {"amount_cents": amounts[i], "base_revision": 1,
                           "business_id": f"RACE-COR-{i}"})

        with ThreadPoolExecutor(4) as ex:
            r_cor = list(ex.map(race_correct, range(4)))
        ok_cor = [r for r in r_cor if r[0] == 200]
        check("4 个并发同基更正恰有 1 个成功",
              len(ok_cor) == 1
              and all(r[0] == 409 and r[1].get("error") == "revision_conflict"
                      for r in r_cor if r[0] != 200),
              [(r[0], r[1].get("error")) for r in r_cor])
        q2_after = c.get(f"/warranty/claims/{q2['id']}")[1]
        check("并发更正后修订链连续: rev2 且金额为获胜值",
              q2_after["current_revision"] == 2
              and len(q2_after["revisions"]) == 2
              and q2_after["revisions"][-1]["amount_cents"]
              in (11000, 12000, 13000, 14000), q2_after)

        # 并发索赔占用同一对记录 (b17)
        wo_p, pu, pi = repair_pair(
            c, w, bikes[17], w["of"][1], w["nn"][18],
            "2026-12-12T09:00:00Z", "2026-12-12T09:05:00Z")
        c.post(f"/work-orders/{wo_p}/close", {})
        barrier4 = threading.Barrier(2)

        def race_claim(i):
            barrier4.wait()
            return submit_claim(c, w, wo_p, d1, pu, pi,
                                biz=f"RACE-CLM-{i}")

        with ThreadPoolExecutor(2) as ex:
            r_clm = list(ex.map(race_claim, range(2)))
        check("并发提交同一换件链恰有 1 笔索赔成功",
              sorted(r[0] for r in r_clm) == [200, 409]
              and any(r[1].get("error") == "event_already_used"
                      for r in r_clm if r[0] != 200),
              [(r[0], r[1].get("error")) for r in r_clm])

        print("\n[H] 重启后继续对账")
        snap_before = snap_recon(
            c.get("/warranty/reconciliation?month=2026-11")[1])
        ids_before = {
            "c1": c1id, "iss1": iss1["id"], "rcp1": rcp1["receipt_id"],
            "q1": q1["id"]}
        # 只停接受服务; 旧 Store 连接留给外层 finally 统一关闭,
        # 新进程内服务以同一 db 文件重开连接模拟重启。
        server.shutdown()

        server2, _t2, c2 = run_server(db_path)
        try:
            st, health = c2.get("/health")
            check("重启后服务健康", st == 200 and health["status"] == "ok")
            c1_back = c2.get(f"/warranty/claims/{c1id}")[1]
            check("重启后索赔与修订历史完整(C1 rev4/9000)",
                  c1_back["id"] == c1id
                  and c1_back["current_revision"] == 4
                  and c1_back["revisions"][-1]["amount_cents"] == 9000
                  and len(c1_back["revisions"]) == 4, c1_back)
            iss1_back = c2.get(f"/warranty/statements/{iss1['id']}")[1]
            check("重启后结算单与两行回执状态完整",
                  iss1_back["status"] == "closed"
                  and len(iss1_back["lines"]) == 2
                  and iss1_back["lines"][0]["receipt"]["business_id"]
                  == "RCP-SA-C1-1"
                  and iss1_back["lines"][1]["receipt"]["result"] == "failed",
                  iss1_back)
            st, rep_iss = c2.post("/warranty/statements", {
                "business_id": "ISS-SA-11-001", "payer_type": "supplier",
                "payer_id": w["sa"]["id"], "month": "2026-11"})
            check("重启后签发幂等重送仍返回原单",
                  st == 200 and rep_iss["id"] == ids_before["iss1"], rep_iss)
            st, rep_rcp = c2.post(
                f"/warranty/statement-lines/{l1['id']}/receipts",
                {"business_id": "RCP-SA-C1-1", "result": "success",
                 "note": "本地模拟付款成功"})
            check("重启后回执幂等重送仍返回原回执",
                  st == 200 and rep_rcp["receipt_id"] == ids_before["rcp1"],
                  rep_rcp)
            snap_after = snap_recon(
                c2.get("/warranty/reconciliation?month=2026-11")[1])
            check("重启前后核对汇总完全一致", snap_before == snap_after)

            # 重启后新增一笔结算: 丙厂 2026-11 新组 (b18)
            c2.post("/warranty/group-rules",
                   {"supplier_id": w["sc"]["id"], "month": "2026-11",
                    "ratio_bp": 5000, "cap_cents": 100000})
            wo_q4, q4u, q4i = repair_pair(
                c2, w, bikes[18], w["oc"][0], w["nn"][16],
                "2026-11-28T09:00:00Z", "2026-11-28T09:05:00Z")
            c2.post(f"/work-orders/{wo_q4}/close", {})
            st, q4 = submit_claim(c2, w, wo_q4, d1, q4u, q4i,
                                  biz="CLM-Q4-AFTER-RESTART")
            check("重启后可继续录入索赔", st == 200, q4)
            st, a4 = approve(c2, q4["id"], 5000, biz="APR-Q4-AFTER")
            check("重启后可核准并锁定新组", st == 200
                  and a4["allocation"]["supplier"]["supplier_cents"] == 2500,
                  a4.get("allocation"))
            st, iss_q4 = c2.post("/warranty/statements", {
                "business_id": "ISS-SC-11-Q4", "payer_type": "supplier",
                "payer_id": w["sc"]["id"], "month": "2026-11"})
            check("重启后可继续出单", st == 200
                  and iss_q4["lines"][0]["amount_cents"] == 2500, iss_q4)
            st, rr = c2.post(
                f"/warranty/statement-lines/{iss_q4['lines'][0]['id']}/receipts",
                {"business_id": "RCP-SC-Q4", "result": "success"})
            check("重启后可继续回执结案", st == 200
                  and rr["statement_status"] == "closed", rr)
            p_sc = get_payable(c2.get(
                "/warranty/reconciliation?month=2026-11")[1],
                "supplier", w["sc"]["id"])
            check("重启后新结算入账核对正确(2500)",
                  p_sc["posted_cents"] == 2500
                  and p_sc["current_bear_cents"] == 2500, p_sc)
        finally:
            server2.shutdown()
            server2.store.close()
            server2.server_close()

    finally:
        server.shutdown()
        server.store.close()
        server.server_close()

    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return FAIL


BRAND = "BRAND"


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
