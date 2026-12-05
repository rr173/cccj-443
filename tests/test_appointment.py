"""备件保供预约端到端规则测试, 通过真实 HTTP 接口验证。

运行: python3 -I tests/test_appointment.py

覆盖:
  A 套件登记校验(>=2 非合装部位、多搭配、批号合法、不可变登记)
  B 确认预约校验(车辆/款型/旧件/唯一未结束预约/业务编号幂等)
  C 同时保供可行性(全部未领料预约同时取齐、序列号不重复占用、
    混装拒绝、领料前搭配/实物可调整、已领套件不参加重新分配)
  D 领料(合规整套、在库、领走后其余承诺可兑现、占用与幂等)
  E 既有入口守卫(部位锁定、实物占用、关单、报废整车/实物、其他部位不受影响)
  F 完工(整事务原子性、工单有效期、既有拆装规则、实装凭证、重试不重复换件)
  G 取消(未领料/已领料归还)
  H 查询(状态、已领实物、过滤)
  I 并发(确认/领料/取消与完工竞争)
  J 重启持久化与续办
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


def run_server(db_path: str):
    server = build_server(db_path, 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, t, Client(f"http://127.0.0.1:{port}")


def make_world(c: Client, positions=("P1", "P2"), nbikes=4, qty=3,
               extra_batches=(), prefix="P"):
    """建供方/批号/款型/带旧件的整车/经销商, 返回组装好的字典。"""
    _, sup = c.post("/suppliers", {"name": "配件厂-" + prefix})
    batches = {}

    def batch(name, q=qty):
        st, b = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": f"{prefix}-{name}",
            "physical_qty": q, "unit_mass": 1.0,
            "recycled_mass_floor": 0.0})
        assert st == 200, b
        batches[name] = b
        return b

    for pos in positions:
        batch(f"{pos}A")
        batch(f"{pos}B")
    for name in extra_batches:
        batch(name)
    _, model = c.post("/models", {"name": "车型" + prefix + "-".join(positions),
        "positions": [{"position": p, "allows_combined": False}
                      for p in positions]})
    _, ab = c.post("/assembly-batches",
                   {"model_id": model["id"], "size": nbikes})
    _, dealer = c.post("/dealers", {"name": "保供门店-" + prefix})
    batch("OLD", q=nbikes * len(positions) + 4)
    old_serials = serials_of(c, batches["OLD"])
    k = 0
    for bike in ab["bike_ids"]:
        for pos in positions:
            st, r = c.post("/events", {
                "bike_id": bike, "serial": old_serials[k]["serial"],
                "position": pos})
            assert st == 200, r
            k += 1
    return {"sup": sup, "batches": batches, "model": model,
            "bikes": ab["bike_ids"], "dealer": dealer}


def serials_of(c: Client, batch_obj: dict):
    return c.get(f"/batches/{batch_obj['id']}/serials")[1]["serials"]


def register_kit(c: Client, w: dict, combos: list[dict], name="整套套件"):
    payload_combos = []
    for combo in combos:
        payload_combos.append({"positions": {
            pos: [w["batches"][bname]["id"] for bname in bnames]
            for pos, bnames in combo.items()}})
    st, kit = c.post("/repair/kits", {
        "model_id": w["model"]["id"], "name": name,
        "combinations": payload_combos})
    return st, kit


def wide_wo(c: Client, bike: str):
    st, wo = c.post("/work-orders", {
        "bike_id": bike,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-12-31T23:59:59Z"})
    assert st == 200, wo
    return wo["id"]


def confirm(c, w, kit, bike_idx, biz):
    return c.post("/repair/appointments", {
        "kit_id": kit["id"], "bike_id": w["bikes"][bike_idx],
        "dealer_id": w["dealer"]["id"], "business_id": biz})


def main():
    tmp = tempfile.mkdtemp(prefix="appt_test_")
    db_path = os.path.join(tmp, "appt.db")
    server, _st, c = run_server(db_path)
    try:
        print("\n[A] 套件登记校验")
        w = make_world(c, positions=("P1", "P2"), nbikes=4, qty=3)
        st, bad = c.post("/repair/kits", {
            "model_id": w["model"]["id"], "name": "单部位套件",
            "combinations": [{"positions": {"P1": [w["batches"]["P1A"]["id"]]}}]})
        check("套件至少覆盖两个部位", st == 400
              and bad["error"] == "kit_too_few_positions", bad)
        st, bad = c.post("/repair/kits", {
            "model_id": w["model"]["id"], "name": "空搭配",
            "combinations": []})
        check("搭配不能为空", st == 400)
        _, m3 = c.post("/models", {"name": "三部位车型", "positions": [
            {"position": "P1", "allows_combined": False},
            {"position": "P2", "allows_combined": False},
            {"position": "P3", "allows_combined": False}]})
        st, bad = c.post("/repair/kits", {
            "model_id": m3["id"], "name": "部位不一致",
            "combinations": [
                {"positions": {"P1": [w["batches"]["P1A"]["id"]],
                               "P2": [w["batches"]["P2A"]["id"]]}},
                {"positions": {"P1": [w["batches"]["P1A"]["id"]],
                               "P3": [w["batches"]["P2A"]["id"]]}}]})
        check("各搭配部位集合必须一致", st == 400
              and bad["error"] == "combo_positions_mismatch", bad)
        st, bad = c.post("/repair/kits", {
            "model_id": w["model"]["id"], "name": "坏批号",
            "combinations": [{"positions": {
                "P1": [w["batches"]["P1A"]["id"]],
                "P2": ["no-such-batch"]}}]})
        check("允许批号必须存在", st == 404, bad)
        # 合装部位套件: 另建合装款型
        _, mc = c.post("/models", {"name": "合装车型", "positions": [
            {"position": "C1", "allows_combined": True},
            {"position": "C2", "allows_combined": False}]})
        st, bad = c.post("/repair/kits", {
            "model_id": mc["id"], "name": "含合装部位",
            "combinations": [{"positions": {
                "C1": [w["batches"]["P1A"]["id"]],
                "C2": [w["batches"]["P2A"]["id"]]}}]})
        check("套件只能覆盖非合装部位", st == 400
              and bad["error"] == "combined_position_not_allowed", bad)
        st, kit = register_kit(c, w, [
            {"P1": ["P1A"], "P2": ["P2A"]},
            {"P1": ["P1B"], "P2": ["P2A", "P2B"]}], name="双搭配套件")
        check("合规套件登记成功(2 搭配, 2 部位)",
              st == 200 and len(kit["combinations"]) == 2
              and kit["positions"] == ["P1", "P2"], kit)
        st, dup = register_kit(c, w, [{"P1": ["P1A"], "P2": ["P2A"]}],
                               name="双搭配套件")
        check("同款型同名套件拒绝", st == 409 and dup["error"] == "duplicate", dup)
        st, kit2 = register_kit(c, w, [{"P1": ["P1A", "P1B"], "P2": ["P2B"]}],
                                name="新规格新套件")
        check("新规格登记为另一个套件; 已登记搭配保持不变",
              st == 200 and kit2["id"] != kit["id"]
              and len(c.get(f"/repair/kits/{kit['id']}")[1]["combinations"]) == 2)
        st, bad = c.post("/repair/kits", {
            "model_id": "no-such-model", "name": "X",
            "combinations": [{"positions": {"P1": [], "P2": []}}]})
        check("未知款型 404", st == 404)
        lst = c.get("/repair/kits")[1]
        check("套件列表可查", len(lst) == 2 and all("combinations" in x for x in lst))

        print("\n[B] 确认预约校验")
        st, bad = c.post("/repair/appointments", {
            "kit_id": kit["id"], "bike_id": w["bikes"][0],
            "dealer_id": "no-dealer"})
        check("未知经销商 404", st == 404)
        # 套件款型不匹配: 另一款型的车
        _, ab_other = c.post("/assembly-batches",
                             {"model_id": mc["id"], "size": 1})
        st, bad = c.post("/repair/appointments", {
            "kit_id": kit["id"], "bike_id": ab_other["bike_ids"][0],
            "dealer_id": w["dealer"]["id"]})
        check("套件不适用于车辆款型 -> 400", st == 400
              and bad["error"] == "kit_not_applicable", bad)
        # 缺旧件: 新车(无在装件)
        _, fresh_ab = c.post("/assembly-batches",
                             {"model_id": w["model"]["id"], "size": 1})
        st, bad = confirm(c, w, kit, 99, "B-NOOLD") if False else \
            c.post("/repair/appointments", {
                "kit_id": kit["id"], "bike_id": fresh_ab["bike_ids"][0],
                "dealer_id": w["dealer"]["id"]})
        check("预约部位缺在装旧件 -> 409", st == 409
              and bad["error"] == "position_without_installed_part", bad)
        st, a0 = confirm(c, w, kit, 0, "B-A0")
        check("车0 预约确认(待领料)", st == 200
              and a0["status"] == "reserved"
              and a0["status_label"] == "待领料"
              and {p["position"] for p in a0["parts"]} == {"P1", "P2"}
              and all(p["picked_serial"] is None for p in a0["parts"]), a0)
        st, replay = confirm(c, w, kit, 0, "B-A0")
        check("确认业务编号重放返回原预约", st == 200
              and replay["id"] == a0["id"])
        st, conflict = c.post("/repair/appointments", {
            "kit_id": kit2["id"], "bike_id": w["bikes"][0],
            "dealer_id": w["dealer"]["id"], "business_id": "B-A0"})
        check("同编号异内容拒绝", st == 409
              and conflict["error"] == "idempotency_conflict", conflict)
        st, bad = confirm(c, w, kit2, 0, "B-A0-DUP")
        check("每辆车至多一张未结束预约", st == 409
              and bad["error"] == "appointment_already_open", bad)

        print("\n[C] 同时保供可行性与混装禁止")
        # 独立小世界: 单一搭配, 每批 3 件, 4 辆车 —— 三张可承诺, 第四张拒绝
        we = make_world(c, positions=("E1", "E2"), nbikes=4, qty=3, prefix="E")
        st, kit_single = register_kit(c, we, [
            {"E1": ["E1A"], "E2": ["E2A"]}], name="单搭配保供套件")
        assert st == 200, kit_single
        st, s0 = c.post("/repair/appointments", {
            "kit_id": kit_single["id"], "bike_id": we["bikes"][0],
            "dealer_id": we["dealer"]["id"], "business_id": "C-S0"})
        assert st == 200, s0
        st, s1 = c.post("/repair/appointments", {
            "kit_id": kit_single["id"], "bike_id": we["bikes"][1],
            "dealer_id": we["dealer"]["id"], "business_id": "C-S1"})
        assert st == 200, s1
        st, s2 = c.post("/repair/appointments", {
            "kit_id": kit_single["id"], "bike_id": we["bikes"][2],
            "dealer_id": we["dealer"]["id"], "business_id": "C-S2"})
        check("三张承诺可同时取齐(每批 3 件)", st == 200
              and s2["status"] == "reserved", s2)
        st, bad = c.post("/repair/appointments", {
            "kit_id": kit_single["id"], "bike_id": we["bikes"][3],
            "dealer_id": we["dealer"]["id"], "business_id": "C-S3"})
        check("库存无法同时兑现全部承诺时拒绝新预约", st == 409
              and bad["error"] == "supply_not_guaranteed", bad)
        # 双搭配套件上的三张预约(每批 3 件, 两套搭配均可)
        st, a1 = confirm(c, w, kit, 1, "C-A1")
        check("车1 预约确认", st == 200 and a1["status"] == "reserved")
        st, a2 = confirm(c, w, kit, 2, "C-A2")
        check("车2 预约确认(三张承诺仍可同时取齐)", st == 200, a2)
        # 即使每部位分开有库存, 跨搭配混装也不允许(领料时强制)
        s_p1a = serials_of(c, w["batches"]["P1A"])
        s_p2b = serials_of(c, w["batches"]["P2B"])
        wo0 = wide_wo(c, w["bikes"][0])
        st, bad = c.post(f"/repair/appointments/{a0['id']}/pick", {
            "work_order_id": wo0,
            "serials": {"P1": s_p1a[0]["serial"], "P2": s_p2b[0]["serial"]},
            "business_id": "C-MIX"})
        check("两种搭配混装被拒(整车只能用一套搭配)", st == 409
              and bad["error"] == "kit_combination_violation", bad)
        # 普通在库件报废: 不影响承诺时允许; 破坏承诺时拒绝
        _, free_batch = c.post("/batches", {
            "supplier_id": w["sup"]["id"], "part_name": "FREE",
            "physical_qty": 2, "unit_mass": 1.0})
        free_serials = serials_of(c, free_batch)
        st, r = c.post(f"/serials/{free_serials[0]['serial']}/scrap", {})
        check("与承诺无关的在库件可正常报废", st == 200, r)
        # 无预约车的非预约部位, 用于验证正常操作不被预约拦截
        _, free_model = c.post("/models", {"name": "自由车型", "positions": [
            {"position": "F1", "allows_combined": False}]})
        _, free_ab = c.post("/assembly-batches",
                            {"model_id": free_model["id"], "size": 1})
        # 独立紧库存小世界: 每批仅 1 件且正好 1 张预约, 报废该件即破承诺
        wt = make_world(c, positions=("T1", "T2"), nbikes=1, qty=1, prefix="T")
        st, kitt = register_kit(c, wt, [
            {"T1": ["T1A"], "T2": ["T2A"]}], name="紧库存套件")
        assert st == 200, kitt
        st, at = c.post("/repair/appointments", {
            "kit_id": kitt["id"], "bike_id": wt["bikes"][0],
            "dealer_id": wt["dealer"]["id"], "business_id": "C-TIGHT"})
        assert st == 200, at
        t_serials = serials_of(c, wt["batches"]["T1A"])
        st, bad = c.post(f"/serials/{t_serials[0]['serial']}/scrap", {})
        check("报废会导致预约无法兑现时拒绝", st == 409
              and bad["error"] == "appointment_promise_conflict", bad)
        st, bad = c.post("/events", {
            "bike_id": free_ab["bike_ids"][0],
            "serial": t_serials[0]["serial"], "position": "F1"})
        check("安装拿走承诺库存导致无法同时兑现时拒绝", st == 409
              and bad["error"] == "appointment_promise_conflict", bad)
        # 无预约车的非预约部位仍可正常安装无关库存
        st, r = c.post("/events", {
            "bike_id": free_ab["bike_ids"][0],
            "serial": free_serials[1]["serial"], "position": "F1"})
        check("无关库存装到无预约车的非预约部位放行", st == 200, r)

        print("\n[D] 领料: 合规、在库、领走后其余承诺可兑现")
        # 车0 领搭配1(P1A+P2A) 各第 1 件
        s_p2a = serials_of(c, w["batches"]["P2A"])
        pick_body = {
            "work_order_id": wo0,
            "serials": {"P1": s_p1a[0]["serial"], "P2": s_p2a[0]["serial"]},
            "business_id": "D-PK0"}
        st, pk0 = c.post(f"/repair/appointments/{a0['id']}/pick", pick_body)
        check("车0 整套领出(已领料)", st == 200
              and pk0["status"] == "picked"
              and pk0["status_label"] == "已领料"
              and all(p["picked_combo_no"] == 1 for p in pk0["parts"]), pk0)
        st, replay = c.post(f"/repair/appointments/{a0['id']}/pick", pick_body)
        check("领料业务编号重放不领第二套", st == 200
              and replay["id"] == pk0["id"]
              and [p["picked_serial"] for p in replay["parts"]]
              == [p["picked_serial"] for p in pk0["parts"]])
        # 重复领料(已领料状态)
        st, bad = c.post(f"/repair/appointments/{a0['id']}/pick", {
            "work_order_id": wo0,
            "serials": {"P1": s_p1a[1]["serial"], "P2": s_p2a[1]["serial"]},
            "business_id": "D-PK0-AGAIN"})
        check("已领料预约不能再次领料", st == 409
              and bad["error"] == "appointment_not_reserved", bad)
        # 占用件不能给别的车/别的工单使用(用无预约车的非锁定部位触发占用校验)
        st, bad = c.post("/events", {
            "bike_id": free_ab["bike_ids"][0],
            "serial": s_p1a[0]["serial"], "position": "F1"})
        check("已领实物另作他用被拒", st == 409
              and bad["error"] == "serial_held_by_appointment", bad)
        st, bad = c.post(f"/serials/{s_p2a[0]['serial']}/scrap", {})
        check("已领实物报废被拒", st == 409
              and bad["error"] == "serial_held_by_appointment", bad)
        # 领走后其余预约仍可兑现: 车1 领剩余库存中的整套
        wo1 = wide_wo(c, w["bikes"][1])
        st, pk1 = c.post(f"/repair/appointments/{a1['id']}/pick", {
            "work_order_id": wo1,
            "serials": {"P1": s_p1a[1]["serial"], "P2": s_p2a[1]["serial"]},
            "business_id": "D-PK1"})
        check("车1 领走第二套(已领套件不参加重新分配, 其余仍可兑现)",
              st == 200 and pk1["status"] == "picked", pk1)
        # 车2 此时只剩每批 1 件: 尝试领已被车1占用的件 -> 拒绝
        wo2 = wide_wo(c, w["bikes"][2])
        st, bad = c.post(f"/repair/appointments/{a2['id']}/pick", {
            "work_order_id": wo2,
            "serials": {"P1": s_p1a[1]["serial"], "P2": s_p2a[2]["serial"]},
            "business_id": "D-PK2-BAD"})
        check("领走被占用实物拒绝", st == 409
              and bad["error"] == "serial_held_by_appointment", bad)
        # 非在库(已装)件领料拒绝
        st, bad = c.post(f"/repair/appointments/{a2['id']}/pick", {
            "work_order_id": wo2,
            "serials": {"P1": free_serials[1]["serial"],
                        "P2": s_p2a[2]["serial"]},
            "business_id": "D-PK2-INST"})
        check("非在库实物不能领(且批号不合规双重拦截)", st == 409, bad)
        # 工单不属于本车
        st, bad = c.post(f"/repair/appointments/{a2['id']}/pick", {
            "work_order_id": wo1,
            "serials": {"P1": s_p1a[2]["serial"], "P2": s_p2a[2]["serial"]},
            "business_id": "D-PK2-WO"})
        check("他车工单不能用于本车领料", st == 400
              and bad["error"] == "work_order_mismatch", bad)
        # 部位集合不一致
        st, bad = c.post(f"/repair/appointments/{a2['id']}/pick", {
            "work_order_id": wo2,
            "serials": {"P1": s_p1a[2]["serial"]},
            "business_id": "D-PK2-POS"})
        check("领料部位必须与套件完全一致", st == 400
              and bad["error"] == "position_mismatch", bad)
        st, bad = c.post(f"/repair/appointments/{a2['id']}/pick", {
            "work_order_id": wo2,
            "serials": {"P1": s_p1a[2]["serial"], "P2": s_p1a[2]["serial"]},
            "business_id": "D-PK2-DUP"})
        check("整套内序列号重复拒绝", st == 400
              and bad["error"] == "duplicate_serial", bad)
        # 关单后的工单不能领料
        c.post(f"/work-orders/{wo2}/close", {})
        st, bad = c.post(f"/repair/appointments/{a2['id']}/pick", {
            "work_order_id": wo2,
            "serials": {"P1": s_p1a[2]["serial"], "P2": s_p2a[2]["serial"]},
            "business_id": "D-PK2-CLOSED"})
        check("已关工单不能领料", st == 409
              and bad["error"] == "work_order_closed", bad)
        wo2 = wide_wo(c, w["bikes"][2])  # 重开一张供后续使用

        print("\n[E] 既有入口守卫")
        # 预约部位锁定(待领料/已领料都锁)
        old0 = {p["position"]: p["old_serial"] for p in pk0["parts"]}
        st, bad = c.post("/events", {
            "bike_id": w["bikes"][0], "serial": old0["P1"],
            "position": "P1", "event_type": "uninstall"})
        check("已领料车预约部位私自拆下拒绝", st == 409
              and bad["error"] == "appointment_position_locked", bad)
        old2 = next(p["old_serial"] for p in a2["parts"]
                    if p["position"] == "P1")
        st, bad = c.post("/events", {
            "bike_id": w["bikes"][2], "serial": old2,
            "position": "P1", "event_type": "uninstall"})
        check("待领料车预约部位私自拆下拒绝", st == 409
              and bad["error"] == "appointment_position_locked", bad)
        st, bad = c.post(f"/work-orders/{wo0}/close", {})
        check("已领料绑定工单不能经原入口关单", st == 409
              and bad["error"] == "appointment_work_order_busy", bad)
        st, bad = c.post(f"/bikes/{w['bikes'][0]}/scrap", {})
        check("预约车辆报废拒绝(已领料)", st == 409
              and bad["error"] == "appointment_open", bad)
        st, bad = c.post(f"/bikes/{w['bikes'][2]}/scrap", {})
        check("预约车辆报废拒绝(待领料)", st == 409
              and bad["error"] == "appointment_open", bad)
        # 其他部位正常操作: 建三部位款型与套件
        w3 = make_world(c, positions=("Q1", "Q2", "Q3"), nbikes=1, qty=2,
                        prefix="Q")
        st, kit3 = register_kit(c, w3, [
            {"Q1": ["Q1A"], "Q2": ["Q2A"]}], name="两部位套件")
        assert st == 200, kit3
        st, a3 = c.post("/repair/appointments", {
            "kit_id": kit3["id"], "bike_id": w3["bikes"][0],
            "dealer_id": w3["dealer"]["id"], "business_id": "E-A3"})
        assert st == 200, a3
        q3_old = next(
            p["old_serial"] for p in
            c.get(f"/repair/appointments/{a3['id']}")[1]["parts"]
            if p["position"] == "Q3") if any(
            p["position"] == "Q3" for p in
            c.get(f"/repair/appointments/{a3['id']}")[1]["parts"]) else None
        # Q3 不在套件内: 直接查在装件并拆下, 应放行
        bike_detail = c.get(f"/bikes/{w3['bikes'][0]}")[1]
        q3_serial = next(p["serial"] for p in bike_detail["active_parts"]
                         if p["position"] == "Q3")
        st, r = c.post("/events", {
            "bike_id": w3["bikes"][0], "serial": q3_serial,
            "position": "Q3", "event_type": "uninstall"})
        check("非预约部位(Q3)拆装不受影响", st == 200, r)

        print("\n[F] 完工: 原子换件、工单规则、实装凭证、重试幂等")
        st, done = c.post(f"/repair/appointments/{a0['id']}/complete", {
            "repair_time": "2027-03-01T10:00:00Z",
            "business_id": "F-DONE0"})
        check("车0 完工: 状态 completed 且工单关闭",
              st == 200 and done["status"] == "completed"
              and done["status_label"] == "已完工"
              and done["work_order"]["status"] == "closed", done)
        st, replay = c.post(f"/repair/appointments/{a0['id']}/complete", {
            "repair_time": "2027-03-01T10:00:00Z",
            "business_id": "F-DONE0"})
        check("完工重试不再次换件(幂等返回原结果)", st == 200
              and replay["id"] == done["id"])
        evs = c.get(f"/work-orders/{wo0}/events")[1]["events"]
        check("拆装全部记在绑定工单下(2 拆 2 装)",
              len(evs) == 4 and all(e["work_order_id"] == wo0 for e in evs)
              and sorted(e["event_type"] for e in evs)
              == ["install", "install", "uninstall", "uninstall"], evs)
        detail = c.get(f"/bikes/{w['bikes'][0]}")[1]
        by_pos = {p["position"]: p["serial"] for p in detail["active_parts"]}
        check("完工后实装凭证可经既有接口查到(领出实物在车上)",
              by_pos["P1"] == s_p1a[0]["serial"]
              and by_pos["P2"] == s_p2a[0]["serial"], by_pos)
        # 原件回库
        old_rows = serials_of(c, w["batches"]["OLD"])
        old_status = {r["serial"]: r["status"] for r in old_rows}
        check("拆下原件回到在库", all(
            old_status.get(p["old_serial"]) == "in_stock"
            for p in done["parts"]))
        # 完工后预约结束: 车辆可再预约、可报废
        st, again = confirm(c, w, kit, 0, "F-A0-SECOND")
        check("完工后同车可再登记新预约", st == 200
              and again["status"] == "reserved", again)
        c.post(f"/repair/appointments/{again['id']}/cancel",
               {"business_id": "F-CANCEL-SECOND"})
        st, r = c.post(f"/bikes/{w['bikes'][0]}/scrap", {})
        check("无未结束预约后车辆可报废", st == 200, r)
        # 完工失败原子性: 车3 的窄工单 + 维修时间超出有效期, 整体回滚
        st, ca2 = c.post(f"/repair/appointments/{a2['id']}/cancel",
                         {"business_id": "F-CA2"})
        check("取消车2 预约成功", st == 200
              and ca2["status"] == "cancelled", ca2)
        st, a3b = confirm(c, w, kit, 3, "F-A3B")
        check("释放后车3 可预约", st == 200 and a3b["status"] == "reserved")
        narrow_wo = c.post("/work-orders", {
            "bike_id": w["bikes"][3],
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2026-02-01T00:00:00Z"})[1]["id"]
        st, bad = c.post(f"/repair/appointments/{a3b['id']}/pick", {
            "work_order_id": narrow_wo,
            "serials": {"P1": s_p1a[2]["serial"], "P2": s_p2a[2]["serial"]},
            "business_id": "F-PK3"})
        check("车3 领用到窄工单", st == 200 and bad["status"] == "picked", bad)
        before = c.get(f"/repair/appointments/{a3b['id']}")[1]
        st, bad = c.post(f"/repair/appointments/{a3b['id']}/complete", {
            "repair_time": "2027-03-01T10:00:00Z",
            "business_id": "F-DONE3-BAD"})
        check("维修时间超出工单有效期拒绝完工", st == 409
              and bad["error"] == "work_order_not_effective", bad)
        after = c.get(f"/repair/appointments/{a3b['id']}")[1]
        check("失败后无半套/无关单/无完工: 预约仍已领料、工单仍开放",
              after["status"] == "picked"
              and after["work_order"]["status"] == "open"
              and len(c.get(f"/work-orders/{narrow_wo}/events")[1]["events"]) == 0
              and before["parts"] == after["parts"], after)
        # 完工时间在工单有效期内但早于原件安装时间 -> 既有拆装规则拦截,
        # 同样整体回滚(不留下半套换件)
        st, bad = c.post(f"/repair/appointments/{a3b['id']}/complete", {
            "repair_time": "2026-01-02T00:00:00Z",
            "business_id": "F-DONE3-EARLY"})
        check("违反既有拆装规则(早于安装时间)拒绝且回滚", st == 400, bad)
        check("回滚后预约仍已领料",
              c.get(f"/repair/appointments/{a3b['id']}")[1]["status"]
              == "picked")
        # 取消后可重新处理原预约链路: 取消车3, 库存归还
        st, ca3 = c.post(f"/repair/appointments/{a3b['id']}/cancel",
                         {"business_id": "F-CA3"})
        check("已领料预约取消并归还整套", st == 200
              and ca3["status"] == "cancelled"
              and all(p["picked_serial"] is None for p in ca3["parts"])
              and ca3["status_label"] == "已取消")
        hold_free = c.get(f"/batches/{w['batches']['P1A']['id']}/serials")[1]
        check("归还实物恢复在库可再领",
              any(r["serial"] == s_p1a[2]["serial"]
                  and r["status"] == "in_stock" for r in hold_free["serials"]))

        print("\n[G] 取消语义与查询")
        st, replay = c.post(f"/repair/appointments/{a3b['id']}/cancel",
                            {"business_id": "F-CA3"})
        check("取消幂等重放返回原结果", st == 200
              and replay["id"] == ca3["id"])
        st, bad = c.post(f"/repair/appointments/{a3b['id']}/cancel",
                         {"business_id": "G-CA-AGAIN"})
        check("已结束预约不能再取消", st == 409
              and bad["error"] == "appointment_not_open", bad)
        reserved_list = c.get(
            "/repair/appointments?status=reserved")[1]
        check("按状态过滤待领料", all(x["status"] == "reserved"
              for x in reserved_list) and reserved_list)
        bike_filter = c.get(
            f"/repair/appointments?bike_id={w['bikes'][1]}")[1]
        check("按车辆过滤预约历史",
              all(x["bike_id"] == w["bikes"][1] for x in bike_filter)
              and len(bike_filter) == 1)
        one = c.get(f"/repair/appointments/{a1['id']}")[1]
        check("详情含状态标签与已领实物",
              one["status_label"] == "已领料"
              and all(p["picked_serial"] for p in one["parts"])
              and one["work_order"]["id"] == wo1)
        st, bad = c.get("/repair/appointments/no-such")
        check("未知预约 404", st == 404)
        st, bad = c.get("/repair/appointments?status=bogus")
        check("非法状态过滤 400", st == 400)

        print("\n[H] 并发: 确认/领料/取消与完工")
        wh = make_world(c, positions=("H1", "H2"), nbikes=4, qty=2,
                        prefix="H")
        st, kith = register_kit(c, wh, [
            {"H1": ["H1A"], "H2": ["H2A"]}], name="并发套件")
        assert st == 200, kith
        barrier = threading.Barrier(4)

        def race_confirm(i):
            barrier.wait()
            return confirm(c, wh, kith, i, f"H-A{i}")

        with ThreadPoolExecutor(4) as ex:
            results = list(ex.map(race_confirm, range(4)))
        oks = [r for r in results if r[0] == 200]
        bads = [r for r in results if r[0] != 200]
        check("4 并发确认(库存仅 2 套)恰 2 成功 2 拒绝",
              len(oks) == 2 and len(bads) == 2
              and all(r[1]["error"] == "supply_not_guaranteed" for r in bads),
              [r[0] for r in results])
        winner_ids = [r[1]["id"] for r in oks]
        winner_bikes = [r[1]["bike_id"] for r in oks]
        sh1 = serials_of(c, wh["batches"]["H1A"])
        sh2 = serials_of(c, wh["batches"]["H2A"])
        wos = [wide_wo(c, bike_id) for bike_id in winner_bikes]
        barrier2 = threading.Barrier(2)

        def race_pick(i):
            barrier2.wait()
            return c.post(f"/repair/appointments/{winner_ids[i]}/pick", {
                "work_order_id": wos[i],
                # 两个预约争抢同一对实物
                "serials": {"H1": sh1[0]["serial"],
                            "H2": sh2[0]["serial"]},
                "business_id": f"H-PK{i}"})

        with ThreadPoolExecutor(2) as ex:
            pk_results = list(ex.map(race_pick, range(2)))
        check("并发抢同一对实物恰 1 个领出成功",
              sorted(r[0] for r in pk_results) == [200, 409],
              [r[0] for r in pk_results])
        picked_appt = next(r[1]["id"] for r in pk_results if r[0] == 200)
        other_appt = next(a for a in winner_ids if a != picked_appt)
        barrier3 = threading.Barrier(2)

        def race_final(i):
            barrier3.wait()
            if i == 0:
                return c.post(f"/repair/appointments/{picked_appt}/complete",
                              {"repair_time": "2027-05-01T09:00:00Z",
                               "business_id": "H-DONE"})
            return c.post(f"/repair/appointments/{picked_appt}/cancel",
                          {"business_id": "H-CANCEL"})

        with ThreadPoolExecutor(2) as ex:
            fin = list(ex.map(race_final, range(2)))
        check("同一已领料预约并发完工/取消恰 1 个生效",
              sorted(r[0] for r in fin) == [200, 409],
              [r[0] for r in fin])
        final_status = c.get(f"/repair/appointments/{picked_appt}")[1]["status"]
        check("最终状态确定(完工或取消之一), 无中间态",
              final_status in ("completed", "cancelled"), final_status)
        # 未领料预约仍然完好可办
        check("竞争未影响另一张待领料预约",
              c.get(f"/repair/appointments/{other_appt}")[1]["status"]
              == "reserved")

        print("\n[I] 重启持久化与续办")
        snap = {x["id"]: (x["status"], x["work_order_id"])
                for x in c.get("/repair/appointments")[1]}
        server.shutdown()
        server2, _t2, c2 = run_server(db_path)
        try:
            st, health = c2.get("/health")
            check("重启后健康", st == 200 and health["status"] == "ok")
            back = {x["id"]: (x["status"], x["work_order_id"])
                    for x in c2.get("/repair/appointments")[1]}
            check("重启后预约状态/工单绑定完整", back == snap, (snap, back))
            # 续办: 待领料预约继续领料 -> 完工
            target = c2.get(
                f"/repair/appointments/{other_appt}")[1]
            check("重启后待领料预约可查且已领实物为空",
                  target["status"] == "reserved"
                  and all(p["picked_serial"] is None for p in target["parts"]))
            bike_idx = wh["bikes"].index(target["bike_id"])
            wo_new = wide_wo(c2, wh["bikes"][bike_idx])
            st, pk = c2.post(f"/repair/appointments/{other_appt}/pick", {
                "work_order_id": wo_new,
                "serials": {"H1": sh1[1]["serial"],
                            "H2": sh2[1]["serial"]},
                "business_id": "I-PK-AFTER-RESTART"})
            check("重启后续办领料成功", st == 200
                  and pk["status"] == "picked", pk)
            st, done = c2.post(
                f"/repair/appointments/{other_appt}/complete",
                {"repair_time": "2027-05-02T09:00:00Z",
                 "business_id": "I-DONE-AFTER-RESTART"})
            check("重启后续办完工成功且工单关闭", st == 200
                  and done["status"] == "completed"
                  and done["work_order"]["status"] == "closed", done)
            evs = c2.get(f"/work-orders/{wo_new}/events")[1]["events"]
            check("重启后拆装凭证仍可经既有接口查询",
                  len(evs) == 4 and all(
                      e["work_order_id"] == wo_new for e in evs))
            # 幂等表同样持久化
            st, replay = c2.post(
                f"/repair/appointments/{other_appt}/complete",
                {"repair_time": "2027-05-02T09:00:00Z",
                 "business_id": "I-DONE-AFTER-RESTART"})
            check("重启后完工幂等重放不重复换件", st == 200
                  and replay["id"] == done["id"])
            bike_after = c2.get(
                f"/bikes/{target['bike_id']}")[1]
            check("车上实装为领出实物(未被重复拆装)",
                  {p["position"]: p["serial"] for p in bike_after["active_parts"]}
                  == {"H1": sh1[1]["serial"], "H2": sh2[1]["serial"]})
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


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
