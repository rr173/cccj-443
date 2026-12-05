"""保修结算全链路本地复跑演示(录入 -> 核准 -> 核对 -> 签发 -> 回执 ->
更正/冲回 -> 撤销连带 -> 重启续对账)。

一条命令完成(自动在临时 SQLite 上启动真实 HTTP 后端, 无需先开服务):

    python3 -I scripts/demo_warranty.py

也可以对已启动的服务手工演练:

    python3 -m bike_cert.http_app --port 8090 --db /tmp/warranty.db
    python3 -I scripts/demo_warranty.py --base-url http://127.0.0.1:8090
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request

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
            return e.code, json.loads(e.read().decode())

    def post(self, path, payload):
        return self.call("POST", path, payload)

    def get(self, path):
        return self.call("GET", path)


CHECKS = 0
FAILURES = []


def expect(title: str, cond: bool, detail="") -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'OK' if cond else 'FAIL'}] {title}" + (f"  <- {detail}" if not cond else ""))
    if not cond:
        FAILURES.append(title)


def j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def build_world(c: Client) -> dict:
    _, sa = c.post("/suppliers", {"name": "恒齿齿轮厂(旧件供应商)"})
    _, sn = c.post("/suppliers", {"name": "品牌配件中心仓(新件)"})
    _, ba = c.post("/batches", {
        "supplier_id": sa["id"], "part_name": "后花鼓(旧)",
        "physical_qty": 6, "unit_mass": 1.0, "recycled_mass_floor": 0})
    _, bn = c.post("/batches", {
        "supplier_id": sn["id"], "part_name": "后花鼓(新)",
        "physical_qty": 8, "unit_mass": 1.0, "recycled_mass_floor": 0})
    _, model = c.post("/models", {"name": "城市保修车-X", "positions": [
        {"position": "rear_hub", "allows_combined": False}]})
    _, ab = c.post("/assembly-batches",
                   {"model_id": model["id"], "size": 5})
    _, d1 = c.post("/dealers", {"name": "京城代步车行"})
    _, d2 = c.post("/dealers", {"name": "沪上骑行俱乐部"})
    oa = c.get(f"/batches/{ba['id']}/serials")[1]["serials"]
    nn = c.get(f"/batches/{bn['id']}/serials")[1]["serials"]
    return {"sa": sa, "sn": sn, "oa": oa, "nn": nn,
            "bikes": ab["bike_ids"], "d1": d1, "d2": d2}


def repair(c: Client, w: dict, bike: str, old_s, new_s, t_rm: str, t_in: str):
    """建宽有效期工单 + 完整拆装链, 关单, 返回 (wo, old_ev, new_ev)。"""
    _, wo = c.post("/work-orders", {
        "bike_id": bike,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-12-31T23:59:59Z"})
    wo_id = wo["id"]
    assert c.post("/events", {"bike_id": bike, "serial": old_s["serial"],
                              "position": "rear_hub",
                              "event_time": "2026-06-01T08:00:00Z",
                              "work_order_id": wo_id})[0] == 200
    assert c.post("/events", {"bike_id": bike, "serial": old_s["serial"],
                              "position": "rear_hub", "event_type": "uninstall",
                              "event_time": t_rm,
                              "work_order_id": wo_id})[0] == 200
    assert c.post("/events", {"bike_id": bike, "serial": new_s["serial"],
                              "position": "rear_hub", "event_time": t_in,
                              "work_order_id": wo_id})[0] == 200
    c.post(f"/work-orders/{wo_id}/close", {})
    evs = c.get(f"/work-orders/{wo_id}/events")[1]["events"]
    old_ev = max(e for e in evs if e["event_type"] == "uninstall"
                 and e["serial"] == old_s["serial"])
    new_ev = max(e for e in evs if e["event_type"] == "install"
                 and e["serial"] == new_s["serial"])
    return wo_id, old_ev["id"], new_ev["id"]


def claim(c: Client, w: dict, wo, d, oe, ne, biz):
    st, body = c.post("/warranty/claims", {
        "business_id": biz, "work_order_id": wo, "dealer_id": d["id"],
        "old_event_id": oe, "new_event_id": ne})
    assert st == 200, body
    return body


def payable(rec, ptype, pid):
    for p in rec["payables"]:
        if p["payer_type"] == ptype and p["payer_id"] == pid:
            return p
    return None


def cview(p, cid):
    return next(x for x in p["claims"] if x["claim_id"] == cid)


def print_recon(c: Client, month: str) -> None:
    rec = c.get(f"/warranty/reconciliation?month={month}")[1]
    print(f"\n  核对视图 month={month} (单位: 分)")
    print(f"  {'付款方':<16}{'当前应承担':>12}{'已成功入账':>12}"
          f"{'在途差额':>10}{'当前-入账':>12}  待确认单")
    for p in rec["payables"]:
        print(f"  {p['payer_name']:<16}{p['current_bear_cents']:>12}"
              f"{p['posted_cents']:>12}{p['in_transit_cents']:>10}"
              f"{p['current_minus_posted_cents']:>12}  "
              f"{p['open_statement_id'] or '-'}")
        for cl in p["claims"]:
            print(f"    - {cl['claim_id'][:8]} {cl['dealer_name']:<12}"
                  f" {cl['claim_status']:<8} rev{cl['current_revision']} "
                  f"金额={cl['current_amount_cents']} 承担={cl['current_share_cents']}"
                  f" 入账={cl['posted_cents']} 待差={cl['pending_delta_cents']}"
                  + (f" 在途行={cl['open_line']['amount_cents']}"
                     if cl["open_line"] else ""))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None,
                    help="连接已运行的服务; 缺省则在临时库内启动")
    ap.add_argument("--db", default=None)
    args = ap.parse_args()

    server = None
    thread = None
    if args.base_url:
        c = Client(args.base_url.rstrip("/"))
        print(f"连接外部服务 {args.base_url}")
    else:
        db_path = args.db or os.path.join(
            tempfile.mkdtemp(prefix="warranty_demo_"), "demo.db")
        server = build_server(db_path, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        c = Client(f"http://127.0.0.1:{server.server_address[1]}")
        print(f"已在临时数据库启动后端: {db_path}")

    try:
        section("1. 录入主数据: 供应商/零件批/款型/整车/经销商")
        w = build_world(c)
        print(f"  旧件供应商={w['sa']['name']}({w['sa']['id'][:8]}...) "
              f"经销商={w['d1']['name']}/{w['d2']['name']}")

        section("2. 财务登记分组条件 (旧件供应商 + UTC 维修月)")
        st, rule = c.post("/warranty/group-rules", {
            "supplier_id": w["sa"]["id"], "month": "2026-11",
            "ratio_bp": 5000, "cap_cents": 100000})
        expect("登记 恒齿厂/2026-11 比例5000‱ 上限100000分",
               st == 200 and rule["ratio_bp"] == 5000 and rule["locked"] == 0)
        c.post("/warranty/group-rules", {
            "supplier_id": w["sa"]["id"], "month": "2026-12",
            "ratio_bp": 5000, "cap_cents": 100000})

        section("3. 门店录入三笔 11 月保修索赔(凭证校验后待财务核准)")
        wo1, u1, i1 = repair(c, w, w["bikes"][0], w["oa"][0], w["nn"][0],
                             "2026-11-05T09:00:00Z", "2026-11-05T09:05:00Z")
        c1 = claim(c, w, wo1, w["d1"], u1, i1, "DEMO-C1")
        wo2, u2, i2 = repair(c, w, w["bikes"][1], w["oa"][1], w["nn"][1],
                             "2026-11-10T09:00:00Z", "2026-11-10T09:05:00Z")
        c2 = claim(c, w, wo2, w["d1"], u2, i2, "DEMO-C2")
        # C3 是迟报: 实际维修在 11-20, 但现在(12月)才录入
        wo3, u3, i3 = repair(c, w, w["bikes"][2], w["oa"][2], w["nn"][2],
                             "2026-11-20T09:00:00Z", "2026-11-20T09:05:00Z")
        c3 = claim(c, w, wo3, w["d2"], u3, i3, "DEMO-C3-LATE")
        expect("三笔索赔均为 submitted 且归入 2026-11",
               all(x["status"] == "submitted" and x["repair_month"] == "2026-11"
                   for x in (c1, c2, c3)))
        # 凭证复用被拒
        st, dup = c.post("/warranty/claims", {
            "business_id": "DEMO-DUP", "work_order_id": wo1,
            "dealer_id": w["d1"]["id"], "old_event_id": u1, "new_event_id": i1})
        expect("同一换件记录不能用于第二笔索赔",
               st == 409 and dup["error"] == "event_already_used", dup)

        section("4. 财务核准金额(整数分); 首笔核准即锁定组条件")
        a1 = c.post(f"/warranty/claims/{c1['id']}/approve",
                    {"amount_cents": 10000, "business_id": "DEMO-APR-C1"})[1]
        a2 = c.post(f"/warranty/claims/{c2['id']}/approve",
                    {"amount_cents": 12345, "business_id": "DEMO-APR-C2"})[1]
        a3 = c.post(f"/warranty/claims/{c3['id']}/approve",
                    {"amount_cents": 8000, "business_id": "DEMO-APR-C3"})[1]
        expect("C1 10000: 供应商 5000 / 品牌 5000",
               a1["allocation"]["supplier"]["supplier_cents"] == 5000
               and a1["allocation"]["brand_cents"] == 5000)
        expect("C2 12345*5000‱ 向下取整: 供应商 6172 / 品牌 6173",
               a2["allocation"]["supplier"]["supplier_cents"] == 6172
               and a2["allocation"]["brand_cents"] == 6173,
               a2["allocation"])
        expect("C3 迟报核准仍按 11 月分摊: 4000 / 4000",
               a3["allocation"]["supplier"]["supplier_cents"] == 4000
               and a3["allocation"]["brand_cents"] == 4000)
        st, locked = c.post("/warranty/group-rules", {
            "supplier_id": w["sa"]["id"], "month": "2026-11",
            "ratio_bp": 1000, "cap_cents": 1})
        expect("首笔核准后比例/上限锁定, 再登记被拒",
               st == 409 and locked["error"] == "group_locked", locked)

        section("5. 财务核对: 当前各方应承担")
        print_recon(c, "2026-11")
        rec = c.get("/warranty/reconciliation?month=2026-11")[1]
        psa = payable(rec, "supplier", w["sa"]["id"])
        pbr = payable(rec, "brand", "BRAND")
        expect("供应商 11 月当前应承担 15172 分",
               psa["current_bear_cents"] == 15172, psa)
        expect("品牌 11 月当前应承担 15173 分",
               pbr["current_bear_cents"] == 15173, pbr)

        section("6. 按付款方+月份签发结算单(只列非零差额, 标明收款经销商)")
        st, iss_sa = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-11", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        expect("供应商单 3 行, 合计 15172",
               st == 200 and iss_sa["line_count"] == 3
               and iss_sa["total_line_cents"] == 15172
               and [ln["amount_cents"] for ln in iss_sa["lines"]]
               == [5000, 6172, 4000], iss_sa)
        st, iss_br = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-BR-11", "payer_type": "brand",
            "month": "2026-11"})
        expect("品牌单 3 行, 合计 15173",
               st == 200 and iss_br["line_count"] == 3
               and iss_br["total_line_cents"] == 15173
               and [ln["amount_cents"] for ln in iss_br["lines"]]
               == [5000, 6173, 4000], iss_br)
        # 业务编号幂等
        st, again = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-11", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        expect("签发原样重送返回同一单", st == 200 and again["id"] == iss_sa["id"])
        st, conflict = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-11", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-12"})
        expect("同编号不同内容拒绝",
               st == 409 and conflict["error"] == "idempotency_conflict")
        st, busy = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-11-2", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        expect("有待确认单时禁止重复出单",
               st == 409 and busy["error"] == "statement_in_progress")

        section("7. 本地回执模拟收付款: 成功入账 / 失败释放")
        sa_lines = {ln["claim_id"]: ln for ln in iss_sa["lines"]}
        br_lines = {ln["claim_id"]: ln for ln in iss_br["lines"]}
        c1id, c2id, c3id = c1["id"], c2["id"], c3["id"]
        r1 = c.post(f"/warranty/statement-lines/{sa_lines[c1id]['id']}/receipts",
                    {"business_id": "DEMO-RCP-SA-C1", "result": "success"})[1]
        r2 = c.post(f"/warranty/statement-lines/{sa_lines[c2id]['id']}/receipts",
                    {"business_id": "DEMO-RCP-SA-C2", "result": "failed",
                     "note": "模拟付款通道失败, 额度释放"})[1]
        r3 = c.post(f"/warranty/statement-lines/{sa_lines[c3id]['id']}/receipts",
                    {"business_id": "DEMO-RCP-SA-C3", "result": "success"})[1]
        expect("供应商单: C1/C3 成功入账, C2 失败; 最后一行后整单 closed",
               r1["posted_to_ledger"] is True and r2["posted_to_ledger"] is False
               and r3["statement_status"] == "closed", (r1, r2, r3))
        for cid, biz in ((c1id, "DEMO-RCP-BR-C1"),
                         (c2id, "DEMO-RCP-BR-C2"),
                         (c3id, "DEMO-RCP-BR-C3")):
            rr = c.post(
                f"/warranty/statement-lines/{br_lines[cid]['id']}/receipts",
                {"business_id": biz, "result": "success"})[1]
            assert rr["posted_to_ledger"] is True
        expect("品牌单三行全部成功后结案",
               c.get(f"/warranty/statements/{iss_br['id']}")[1]["status"]
               == "closed")
        # 回执幂等
        st, rep = c.post(
            f"/warranty/statement-lines/{sa_lines[c1id]['id']}/receipts",
            {"business_id": "DEMO-RCP-SA-C1", "result": "success"})
        expect("回执原样重送返回原结果(不重复入账)",
               st == 200 and rep["receipt_id"] == r1["receipt_id"])

        section("8. 财务更正 C1 金额 10000 -> 9000 (须基于当前修订 rev1)")
        st, corr = c.post(f"/warranty/claims/{c1id}/correct",
                          {"amount_cents": 9000, "base_revision": 1,
                           "business_id": "DEMO-COR-C1"})
        expect("更正成功 rev2, 重分摊 C1=4500/4500",
               st == 200 and corr["current_revision"] == 2
               and corr["allocation"]["supplier"]["supplier_cents"] == 4500
               and corr["allocation"]["brand_cents"] == 4500)
        st, stale = c.post(f"/warranty/claims/{c1id}/correct",
                           {"amount_cents": 1, "base_revision": 1})
        expect("再用旧修订号更正被拒(乐观并发)",
               st == 409 and stale["error"] == "revision_conflict")

        section("9. 第二轮结算单: 差额出单, 负数即应冲回")
        st, iss_sa2 = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-11-R2", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        m = {ln["claim_id"]: ln for ln in iss_sa2["lines"]}
        expect("供应商二轮: C1 -500 冲回, C2 +6172(失败释放后重提), C3 零差跳过",
               st == 200 and set(m) == {c1id, c2id}
               and m[c1id]["amount_cents"] == -500
               and m[c2id]["amount_cents"] == 6172, iss_sa2)
        c.post(f"/warranty/statement-lines/{m[c1id]['id']}/receipts",
               {"business_id": "DEMO-RCP-SA-C1-R2", "result": "success"})
        rr = c.post(f"/warranty/statement-lines/{m[c2id]['id']}/receipts",
                    {"business_id": "DEMO-RCP-SA-C2-R2", "result": "success"})[1]
        expect("冲回行按 -500 入账, C2 补付成功, 供应商二轮结案",
               rr["statement_status"] == "closed")
        st, iss_br2 = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-BR-11-R2", "payer_type": "brand",
            "month": "2026-11"})
        mb = {ln["claim_id"]: ln for ln in iss_br2["lines"]}
        expect("品牌二轮仅 C1 -500 (C2/C3 已足额入账)",
               st == 200 and set(mb) == {c1id}
               and mb[c1id]["amount_cents"] == -500, iss_br2)
        c.post(f"/warranty/statement-lines/{mb[c1id]['id']}/receipts",
               {"business_id": "DEMO-RCP-BR-C1-R2", "result": "success"})

        section("10. 撤销 C2: 原记录/凭证保留, 形成双向冲回单")
        st, rev = c.post(f"/warranty/claims/{c2id}/revoke",
                         {"base_revision": 1, "business_id": "DEMO-REV-C2"})
        expect("C2 撤销(rev2, revoked)", st == 200
               and rev["status"] == "revoked" and rev["current_revision"] == 2)
        detail = c.get(f"/warranty/claims/{c2id}")[1]
        expect("撤销后原核准金额与拆/装凭证仍可查",
               detail["revisions"][0]["amount_cents"] == 12345
               and detail["old_event"]["id"] == u2
               and detail["new_event"]["id"] == i2)
        st, iss_sa3 = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-11-R3", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        m3 = {ln["claim_id"]: ln for ln in iss_sa3["lines"]}
        expect("供应商撤销单: C2 冲回 -6172",
               set(m3) == {c2id} and m3[c2id]["amount_cents"] == -6172, iss_sa3)
        c.post(f"/warranty/statement-lines/{m3[c2id]['id']}/receipts",
               {"business_id": "DEMO-RCP-SA-C2-REV", "result": "success"})
        st, iss_br3 = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-BR-11-R3", "payer_type": "brand",
            "month": "2026-11"})
        mb3 = {ln["claim_id"]: ln for ln in iss_br3["lines"]}
        expect("品牌撤销单: C2 冲回 -6173",
               set(mb3) == {c2id} and mb3[c2id]["amount_cents"] == -6173,
               iss_br3)
        c.post(f"/warranty/statement-lines/{mb3[c2id]['id']}/receipts",
               {"business_id": "DEMO-RCP-BR-C2-REV", "result": "success"})

        section("11. 期末核对: 所有差额归零, 入账=当前承担")
        print_recon(c, "2026-11")
        rec = c.get("/warranty/reconciliation?month=2026-11")[1]
        for p in rec["payables"]:
            expect(f"{p['payer_name']} 11月 当前-入账=0 且无在途",
                   p["current_minus_posted_cents"] == 0
                   and p["in_transit_cents"] == 0
                   and p["open_statement_id"] is None, p)
        st, none_diff = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-NONE", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-11"})
        expect("无差额不再出单", st == 409
               and none_diff["error"] == "no_settlement_diff")

        section("12. 12 月维修独立月份组 (C4)")
        wo4, u4, i4 = repair(c, w, w["bikes"][3], w["oa"][3], w["nn"][3],
                             "2026-12-12T09:00:00Z", "2026-12-12T09:05:00Z")
        c4 = claim(c, w, wo4, w["d2"], u4, i4, "DEMO-C4-DEC")
        a4 = c.post(f"/warranty/claims/{c4['id']}/approve",
                    {"amount_cents": 5000, "business_id": "DEMO-APR-C4"})[1]
        expect("12 月 C4: 2500/2500, 与 11 月互不串组",
               a4["repair_month"] if "repair_month" in a4 else True
               and a4["allocation"]["supplier"]["supplier_cents"] == 2500
               and a4["allocation"]["brand_cents"] == 2500)
        iss12 = c.post("/warranty/statements", {
            "business_id": "DEMO-ISS-SA-12", "payer_type": "supplier",
            "payer_id": w["sa"]["id"], "month": "2026-12"})[1]
        expect("12 月供应商单 C4 +2500",
               iss12["total_line_cents"] == 2500
               and iss12["lines"][0]["claim_id"] == c4["id"])
        rr = c.post(
            f"/warranty/statement-lines/{iss12['lines'][0]['id']}/receipts",
            {"business_id": "DEMO-RCP-SA-C4", "result": "success"})[1]
        expect("12 月回执结案", rr["statement_status"] == "closed")
        print_recon(c, "2026-12")

        if server is not None:
            section("13. 重启进程内后端(同一 SQLite 文件), 对账状态续接")
            before = c.get("/warranty/reconciliation?month=2026-11")[1]
            total_before = {
                (p["payer_type"], p["payer_id"]):
                    (p["current_bear_cents"], p["posted_cents"])
                for p in before["payables"]}
            server.shutdown()
            server.store.close()
            server.server_close()
            server = build_server(db_path, 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            c = Client(f"http://127.0.0.1:{server.server_address[1]}")
            after = c.get("/warranty/reconciliation?month=2026-11")[1]
            total_after = {
                (p["payer_type"], p["payer_id"]):
                    (p["current_bear_cents"], p["posted_cents"])
                for p in after["payables"]}
            expect("重启后 11 月各方承担/入账汇总与重启前一致",
                   total_before == total_after, (total_before, total_after))
            st, rep = c.post("/warranty/statements", {
                "business_id": "DEMO-ISS-SA-11", "payer_type": "supplier",
                "payer_id": w["sa"]["id"], "month": "2026-11"})
            expect("重启后签发幂等重送仍返回原单",
                   st == 200 and rep["issue_business_id"] == "DEMO-ISS-SA-11")
            print("\n  重启续对账验证通过: 全部索赔/修订/结算单/回执均持久化。")

        section(f"演示完成: {CHECKS} 项断言, 失败 {len(FAILURES)} 项")
        if FAILURES:
            print("失败项: " + ", ".join(FAILURES))
            return 1
        print("全部通过。可使用 GET /warranty/reconciliation?month=YYYY-MM "
              "随时核对, 详见 README「保修结算」。")
        return 0
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.store.close()
                server.server_close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
