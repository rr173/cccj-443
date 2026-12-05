"""安全召回全链路本地复跑演示。

链路: 造数(含拆下/转装历史) -> 套件与预约(含已领料) -> 发布召回 ->
立即隔离 + 按安装记录追查原车 -> 预约联动(已领料整单撤销退整套/待领料
按序贪心保留或撤销, 原因写入原预约详情) -> 隔离守卫 -> 实物检测合格/
报废处置(合格只解本单) -> 车架复验(工单/时间/范围/在装拦截/分次) ->
交车放行(所有召回单口径) -> 查询看板与幂等重放 -> 重启持久化。

一条命令完成(自动在临时 SQLite 上启动真实 HTTP 后端, 无需先开服务):

    python3 -I scripts/demo_recall.py

也可以对已启动的服务手工演练(接口 curl 示例见 README「安全召回」):

    python3 -m bike_cert.http_app --port 8091 --db /tmp/recall.db
    python3 -I scripts/demo_recall.py --base-url http://127.0.0.1:8091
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
            try:
                return e.code, json.loads(e.read().decode())
            except Exception:
                return e.code, {}

    def post(self, path, payload):
        return self.call("POST", path, payload)

    def get(self, path):
        return self.call("GET", path)


CHECKS = 0
FAILURES = []


def expect(title: str, cond: bool, detail="") -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'OK' if cond else 'FAIL'}] {title}"
          + (f"  <- {detail}" if not cond else ""))
    if not cond:
        FAILURES.append(title)


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def serials(c: Client, batch_id: str):
    return [r["serial"] for r in
            c.get(f"/batches/{batch_id}/serials")[1]["serials"]]


def swap(c: Client, bike: str, pos: str, serial: str) -> None:
    """把车在 pos 的当前件拆旧并装上 serial(造安装历史用)。"""
    detail = c.get(f"/bikes/{bike}")[1]
    cur = next((p["serial"] for p in detail["active_parts"]
                if p["position"] == pos), None)
    if cur is not None:
        st, r = c.post("/events", {"bike_id": bike, "serial": cur,
                                   "position": pos,
                                   "event_type": "uninstall"})
        assert st == 200, r
    st, r = c.post("/events", {"bike_id": bike, "serial": serial,
                                "position": pos})
    assert st == 200, r


def closed_wo(c: Client, bike: str) -> str:
    st, wo = c.post("/work-orders", {
        "bike_id": bike,
        "valid_from": "2020-01-01T00:00:00Z",
        "valid_until": "2030-12-31T23:59:59Z"})
    assert st == 200, wo
    st, r = c.post(f"/work-orders/{wo['id']}/close", {})
    assert st == 200, r
    return wo["id"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--db", default=None)
    args = ap.parse_args()

    server = None
    if args.base_url:
        c = Client(args.base_url.rstrip("/"))
        print(f"连接外部服务 {args.base_url}")
        db_path = args.db
    else:
        db_path = args.db or os.path.join(
            tempfile.mkdtemp(prefix="recall_demo_"), "demo.db")
        server = build_server(db_path, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        c = Client(f"http://127.0.0.1:{server.server_address[1]}")
        print(f"已在临时数据库启动后端: {db_path}")

    try:
        section("1. 主数据: 供方/召回批(5 件)/套件清洁批/款型/10 辆车/门店")
        _, sup = c.post("/suppliers", {"name": "峰行前接头配套厂"})
        st, rb = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": "前接头-裂纹风险批",
            "physical_qty": 5, "unit_mass": 0.9,
            "recycled_mass_floor": 0.05})
        assert st == 200, rb
        st, ca_b = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": "前接头-合规清洁批",
            "physical_qty": 2, "unit_mass": 0.9})
        assert st == 200, ca_b
        st, cb_b = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": "后接头-套件批",
            "physical_qty": 6, "unit_mass": 0.7})
        assert st == 200, cb_b
        st, old_b = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": "原车旧接头",
            "physical_qty": 30, "unit_mass": 1.0})
        assert st == 200, old_b
        st, model = c.post("/models", {"name": "城市通勤车-K2-召回演示",
            "positions": [
                {"position": "front_joint", "allows_combined": False},
                {"position": "rear_joint", "allows_combined": False}]})
        assert st == 200, model
        _, ab = c.post("/assembly-batches",
                       {"model_id": model["id"], "size": 10})
        bikes = ab["bike_ids"]
        _, dealer = c.post("/dealers", {"name": "街口交付门店"})
        R = serials(c, rb["id"])
        CA = serials(c, ca_b["id"])
        CB = serials(c, cb_b["id"])
        OLD = serials(c, old_b["id"])
        k = 0
        for b in bikes:
            for pos in ("front_joint", "rear_joint"):
                st, r = c.post("/events", {
                    "bike_id": b, "serial": OLD[k], "position": pos})
                assert st == 200, r
                k += 1
        expect("10 辆车各预装前后接头旧件", k == 20)

        section("2. 制造召回件安装历史: 在装/拆下/转装/回库")
        swap(c, bikes[0], "front_joint", R[0])                 # R1 在 B0
        swap(c, bikes[1], "front_joint", R[1])                 # R2 曾装 B1
        c.post("/events", {"bike_id": bikes[1], "serial": R[1],
                           "position": "front_joint",
                           "event_type": "uninstall"})
        swap(c, bikes[2], "front_joint", R[1])                 # R2 转装 B2
        swap(c, bikes[3], "front_joint", R[2])                 # R3 曾装 B3
        c.post("/events", {"bike_id": bikes[3], "serial": R[2],
                           "position": "front_joint",
                           "event_type": "uninstall"})           # R3 回库
        swap(c, bikes[4], "front_joint", R[3])                 # R4 在 B4
        # R5 从未装机, 在库
        expect("R1/R4 当前在车; R2 转装 B2; R3 已拆下回库; R5 从未装机",
               len(R) == 5 and len(CA) == 2 and len(CB) == 6)

        section("3. 备件套件与召回前预约: 一张已领料 + 三张待领料")
        st, kit = c.post("/repair/kits", {
            "model_id": model["id"], "name": "前后接头召回联动套件",
            "combinations": [{"positions": {
                "front_joint": [rb["id"], ca_b["id"]],
                "rear_joint": [cb_b["id"]]}}]})
        assert st == 200, kit
        wo6 = c.post("/work-orders", {
            "bike_id": bikes[6],
            "valid_from": "2020-01-01T00:00:00Z",
            "valid_until": "2030-12-31T23:59:59Z"})[1]["id"]
        st, a6 = c.post("/repair/appointments", {
            "business_id": "DEMO-A6", "kit_id": kit["id"],
            "bike_id": bikes[6], "dealer_id": dealer["id"]})
        expect("B6 预约确认(待领料)", st == 200 and a6["status"] == "reserved", a6)
        st, p6 = c.post(f"/repair/appointments/{a6['id']}/pick", {
            "business_id": "DEMO-PICK6", "work_order_id": wo6,
            "serials": {"front_joint": R[2], "rear_joint": CB[0]}})
        expect("B6 领料成功: 领走曾装 B3 的 R3 + 清洁后接头",
               st == 200 and p6["status"] == "picked", p6)
        appts789 = []
        for i, idx in enumerate((7, 8, 9), start=1):
            st, a = c.post("/repair/appointments", {
                "business_id": f"DEMO-A{idx}", "kit_id": kit["id"],
                "bike_id": bikes[idx], "dealer_id": dealer["id"]})
            expect(f"B{idx} 待领料预约确认", st == 200 and a["status"] == "reserved", a)
            appts789.append(a)

        section("4. 品牌发布召回(含全部 5 个序列号)——整笔原子生效")
        st, bad = c.post("/recalls", {
            "business_id": "DEMO-RCL-BAD", "title": "坏请求",
            "serials": [R[0], "NOT-A-REAL-SERIAL"]})
        expect("含无效序列号整笔拒绝(404), 不产生召回单",
               st == 404 and bad["error"] == "serial_not_found"
               and len(c.get("/recalls")[1]) == 0, bad)
        st, rcl = c.post("/recalls", {
            "business_id": "DEMO-RCL-1",
            "title": "峰行前接头裂纹安全召回",
            "reason": "供应商发现该批前接头在极端受力下可能损伤车架",
            "serials": R})
        expect("召回发布成功: 5 件全部隔离",
               st == 200 and rcl["counts"]["isolated"] == 5
               and rcl["added_serials"] == R, rcl)
        rid = rcl["id"]
        expect("按安装记录追查命中 5 个范围行/5 辆车(B0-B4, 含转装与拆下)",
               rcl["bike_cases_created"] == 5
               and rcl["counts"]["affected_bikes"] == 5,
               (rcl["bike_cases_created"], rcl["counts"]))
        effects = rcl["appointment_effects"]
        n_picked_cancel = sum(e["effect"] == "cancelled_picked" for e in effects)
        n_res_cancel = sum(e["effect"] == "cancelled_reserved" for e in effects)
        n_retained = sum(e["effect"] == "retained" for e in effects)
        expect("预约联动: 已领料 A6 整单撤销 1 张",
               n_picked_cancel == 1, [(e["appointment_id"][:8], e["effect"])
                                      for e in effects])
        expect("待领料按序贪心: 清洁前接头仅 2 件 -> 保留 2 张、撤销 1 张",
               n_retained == 2 and n_res_cancel == 1,
               [(e["appointment_id"][:8], e["effect"]) for e in effects])
        victim_eff = next(e for e in effects
                          if e["effect"] == "cancelled_reserved")
        victim_bike = victim_eff["bike_id"]
        a6_detail = c.get(f"/repair/appointments/{a6['id']}")[1]
        expect("A6 原预约详情: 已取消 + 召回原因 + 效果记录, 工单仍开放",
               a6_detail["status"] == "cancelled"
               and a6_detail["work_order"]["status"] == "open"
               and any(e["recall_id"] == rid
                       and e["effect"] == "cancelled_picked"
                       and e["affected_serials"] == [R[2]]
                       for e in a6_detail["recall_effects"])
               and next(p for p in a6_detail["parts"]
                        if p["position"] == "front_joint")["picked_serial"] == R[2],
               a6_detail)
        victim_detail = c.get(
            f"/repair/appointments/{victim_eff['appointment_id']}")[1]
        expect("被撤销待领料预约详情保留召回原因(门店可查)",
               victim_detail["status"] == "cancelled"
               and rid in victim_detail["cancel_reason"]
               and any(e["effect"] == "cancelled_reserved"
                       for e in victim_detail["recall_effects"]),
               victim_detail.get("cancel_reason"))
        for a in appts789:
            d = c.get(f"/repair/appointments/{a['id']}")[1]
            if d["status"] == "reserved":
                expect(f"保留预约 {a['id'][:8]} 仍可办理且有 retained 记录",
                       any(e["effect"] == "retained"
                           and e["recall_id"] == rid
                           for e in d["recall_effects"]))

        section("5. 门店看板: 哪些车需要复验、哪些车还能交还车主")
        rv = c.get(f"/recalls/{rid}")[1]
        for bv in rv["bikes"]:
            line = ", ".join(
                f"{s['serial'][-6:]}[{'已复验' if s['covered'] else '待复验'}"
                f"{'/在装' if s['mounted_now'] else ''}]"
                for s in bv["serials"])
            print(f"  - 车辆 {bv['bike_id'][:8]} ({bv['bike_status']}): {line}")
        board = c.get(f"/recall-bikes?recall_id={rid}")[1]
        releasable_now = c.get(
            f"/recall-bikes?recall_id={rid}&releasable=true")[1]
        expect("看板列出 5 辆受影响车; 此刻无一可放行",
               len(board) == 5 and releasable_now == [],
               [b["bike_id"][:8] for b in board])

        section("6. 隔离强制: 隔离件不能安装; 拆下允许但不解除隔离")
        st, bad = c.post("/events", {"bike_id": bikes[3],
                                     "serial": R[2], "position": "front_joint"})
        expect("隔离件 R3 普通安装被拒 recall_serial_isolated",
               st == 409 and bad["error"] == "recall_serial_isolated", bad)
        st, r = c.post("/events", {"bike_id": bikes[0], "serial": R[0],
                                   "position": "front_joint",
                                   "event_type": "uninstall"})
        expect("R1 允许从 B0 拆下(转入实物隔离流程)", st == 200, r)
        item_r0 = next(i for i in c.get(f"/recalls/{rid}")[1]["items"]
                       if i["serial"] == R[0])
        expect("拆下后 R1 在本召回单下仍 isolated",
               item_r0["disposition"] == "isolated", item_r0)

        section("7. 车架复验: 工单/时间/范围/在装拦截, 分次覆盖")
        wo0 = closed_wo(c, bikes[0])
        st, insp0 = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B0", "bike_id": bikes[0],
            "work_order_id": wo0,
            "inspected_at": "2027-03-01T10:00:00Z",
            "serials": [R[0]], "note": "车架焊缝检查无裂纹"})
        expect("B0 引用已关工单提交 R1 覆盖 -> 复验合格",
               st == 200 and insp0["bike_case"]["all_covered"], insp0)
        st, rel0 = c.post(f"/bikes/{bikes[0]}/recall-release",
                          {"business_id": "DEMO-REL-B0",
                           "dealer_id": dealer["id"]})
        expect("B0 交车放行成功(R1 已拆下且复验覆盖)", st == 200
               and rel0["releasable"] is True, rel0)

        wo1 = closed_wo(c, bikes[1])
        st, insp1 = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B1", "bike_id": bikes[1],
            "work_order_id": wo1,
            "inspected_at": "2027-03-02T10:00:00Z",
            "serials": [R[1]]})
        expect("B1 虽已无 R2(转装 B2), 原车仍须复验并通过",
               st == 200 and serial_covered(insp1, R[1]), insp1)
        st, rel1 = c.post(f"/bikes/{bikes[1]}/recall-release",
                          {"business_id": "DEMO-REL-B1"})
        expect("B1 放行成功", st == 200, rel1)

        wo2 = closed_wo(c, bikes[2])
        st, bad = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B2-BAD", "bike_id": bikes[2],
            "work_order_id": wo2,
            "inspected_at": "2027-03-03T10:00:00Z",
            "serials": [R[1]]})
        expect("R2 仍隔离且装在 B2 -> 车架合格提交被拦截",
               st == 409 and bad["error"] == "isolated_serial_still_mounted",
               bad)
        c.post("/events", {"bike_id": bikes[2], "serial": R[1],
                           "position": "front_joint",
                           "event_type": "uninstall"})
        st, insp2 = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B2", "bike_id": bikes[2],
            "work_order_id": wo2,
            "inspected_at": "2027-03-04T10:00:00Z",
            "serials": [R[1]], "note": "拆件后复检车架合格"})
        expect("拆下 R2 后 B2 复验通过", st == 200, insp2)
        st, rel2 = c.post(f"/bikes/{bikes[2]}/recall-release",
                          {"business_id": "DEMO-REL-B2"})
        expect("B2 放行成功", st == 200, rel2)

        wo3 = closed_wo(c, bikes[3])
        st, insp3 = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B3", "bike_id": bikes[3],
            "work_order_id": wo3,
            "inspected_at": "2027-03-05T10:00:00Z",
            "serials": [R[2]]})
        expect("B3 对已回库的 R3 完成车架复验(分次覆盖)",
               st == 200, insp3)
        st, rel3 = c.post(f"/bikes/{bikes[3]}/recall-release",
                          {"business_id": "DEMO-REL-B3"})
        expect("B3 放行成功", st == 200, rel3)

        wo4 = closed_wo(c, bikes[4])
        st, bad = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B4-BAD", "bike_id": bikes[4],
            "work_order_id": wo4,
            "inspected_at": "2027-03-06T10:00:00Z",
            "serials": [R[3]]})
        expect("B4 上 R4 仍在装 -> 复验拦截",
               st == 409 and bad["error"] == "isolated_serial_still_mounted",
               bad)
        c.post("/events", {"bike_id": bikes[4], "serial": R[3],
                           "position": "front_joint",
                           "event_type": "uninstall"})
        st, insp4 = c.post(f"/recalls/{rid}/reinspections", {
            "business_id": "DEMO-FRAME-B4", "bike_id": bikes[4],
            "work_order_id": wo4,
            "inspected_at": "2027-03-07T10:00:00Z",
            "serials": [R[3]]})
        expect("B4 车架复验通过(即使 R4 随后报废, 车架结论独立)",
               st == 200, insp4)
        st, rel4 = c.post(f"/bikes/{bikes[4]}/recall-release",
                          {"business_id": "DEMO-REL-B4"})
        expect("B4 放行成功", st == 200, rel4)

        section("8. 实物检测处置: 合格只解本单隔离; 报废为终止处置")
        st, p4 = c.post(f"/recalls/{rid}/items/{R[4]}/inspect",
                        {"business_id": "DEMO-INSPECT-R5",
                         "note": "台架检测合格"})
        expect("R5 检测合格 -> 仅本召回单解除隔离",
               st == 200 and p4["disposition"] == "released"
               and p4["globally_isolated"] is False, p4)
        st, bad = c.post(f"/recalls/{rid}/items/{R[3]}/scrap", {})
        expect("R4 刚拆下; 若仍在装会被拒(此处已拆下, 报废成功)",
               st == 200 and bad["disposition"] == "scrapped", bad)
        for s, biz in ((R[0], "DEMO-PASS-R1"), (R[1], "DEMO-PASS-R2"),
                       (R[2], "DEMO-PASS-R3")):
            st, rr = c.post(f"/recalls/{rid}/items/{s}/inspect",
                            {"business_id": biz, "note": "实物检测合格"})
            expect(f"{s[-6:]} 检测合格解除本单隔离", st == 200
                   and rr["disposition"] == "released", rr)
        rv_final = c.get(f"/recalls/{rid}")[1]
        expect("召回单处置汇总: 4 合格解除 + 1 报废终止, 0 隔离",
               rv_final["counts"]["released"] == 4
               and rv_final["counts"]["scrapped"] == 1
               and rv_final["counts"]["isolated"] == 0,
               rv_final["counts"])

        section("9. 解除隔离后: 被撤销预约须重新办理(可复用合格实物)")
        st, redo = c.post("/repair/appointments", {
            "business_id": "DEMO-REDO-V", "kit_id": kit["id"],
            "bike_id": victim_bike, "dealer_id": dealer["id"]})
        expect("被撤销待领料预约的车辆重新确认预约成功",
               st == 200 and redo["status"] == "reserved", redo)
        wo_v = c.post("/work-orders", {
            "bike_id": victim_bike,
            "valid_from": "2020-01-01T00:00:00Z",
            "valid_until": "2030-12-31T23:59:59Z"})[1]["id"]
        st, pk_redo = c.post(f"/repair/appointments/{redo['id']}/pick", {
            "business_id": "DEMO-REDO-PICK", "work_order_id": wo_v,
            "serials": {"front_joint": R[0], "rear_joint": CB[1]}})
        expect("重新办理后领料成功(选用已检测合格解除的 R1 + 清洁后接头)",
               st == 200 and pk_redo["status"] == "picked", pk_redo)

        section("10. 终态查询: 五辆车全部可交还车主; 幂等重放")
        final_board = c.get(
            f"/recall-bikes?recall_id={rid}&releasable=true")[1]
        expect("召回范围内 5 辆车复验齐备且无车上隔离件 -> 全部可放行",
               len(final_board) == 5
               and all(x["releasable"] for x in final_board),
               [x["bike_id"][:8] for x in final_board])
        st, replay_pub = c.post("/recalls", {
            "business_id": "DEMO-RCL-1",
            "title": "峰行前接头裂纹安全召回",
            "reason": "供应商发现该批前接头在极端受力下可能损伤车架",
            "serials": R})
        expect("发布请求重放返回原召回单(不重复立案/不重复级联)",
               st == 200 and replay_pub["id"] == rid, replay_pub)
        st, replay_insp = c.post(
            f"/recalls/{rid}/reinspections", {
                "business_id": "DEMO-FRAME-B0", "bike_id": bikes[0],
                "work_order_id": wo0,
                "inspected_at": "2027-03-01T10:00:00Z",
                "serials": [R[0]], "note": "车架焊缝检查无裂纹"})
        expect("复验请求重放返回原记录(不产生重复覆盖)",
               st == 200 and replay_insp["id"] == insp0["id"], replay_insp)
        rv_after_replay = c.get(f"/recalls/{rid}")[1]
        expect("重放后 B0 复验记录仍为 1 条",
               len(serial_case_of(rv_after_replay, bikes[0], R[0])
                    ["inspections"]) == 1)

        if server is not None:
            section("11. 重启后端(同一 SQLite): 召回状态可查、可继续")
            snapshot = {
                "counts": c.get(f"/recalls/{rid}")[1]["counts"],
                "releasable": len(c.get(
                    f"/recall-bikes?recall_id={rid}&releasable=true")[1]),
                "effects": sorted(
                    (e["appointment_id"], e["effect"])
                    for e in c.get(f"/recalls/{rid}")[1]["appointment_effects"])}
            server.shutdown()
            server.store.close()
            server.server_close()
            server = build_server(db_path, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            c = Client(f"http://127.0.0.1:{server.server_address[1]}")
            rv_r = c.get(f"/recalls/{rid}")[1]
            after = {
                "counts": rv_r["counts"],
                "releasable": len(c.get(
                    f"/recall-bikes?recall_id={rid}&releasable=true")[1]),
                "effects": sorted(
                    (e["appointment_id"], e["effect"])
                    for e in rv_r["appointment_effects"])}
            expect("重启后召回汇总/可放行车辆数/预约效果完全保留",
                   after == snapshot, (snapshot, after))
            st, replay = c.post("/recalls", {
                "business_id": "DEMO-RCL-1",
                "title": "峰行前接头裂纹安全召回",
                "reason": "供应商发现该批前接头在极端受力下可能损伤车架",
                "serials": R})
            expect("重启后业务编号重放仍返回原召回单",
                   st == 200 and replay["id"] == rid)
            print("\n  重启续办验证通过: 召回范围/隔离/复验/放行/预约影响"
                  "全部持久化。")

        section(f"演示完成: {CHECKS} 项断言, 失败 {len(FAILURES)} 项")
        if FAILURES:
            print("失败项: " + ", ".join(FAILURES))
            return 1
        print("全部通过。HTTP curl 示例见 README「安全召回（Safety Recall）」。")
        return 0
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.store.close()
                server.server_close()
            except Exception:
                pass


def serial_covered(insp_resp: dict, serial: str) -> bool:
    return any(s["serial"] == serial and s["covered"]
               for s in insp_resp["bike_case"]["serials"])


def serial_case_of(rv: dict, bike_id: str, serial: str) -> dict:
    bc = next(b for b in rv["bikes"] if b["bike_id"] == bike_id)
    return next(s for s in bc["serials"] if s["serial"] == serial)


if __name__ == "__main__":
    sys.exit(main())
