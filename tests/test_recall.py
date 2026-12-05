"""安全召回端到端规则测试, 通过真实 HTTP 接口验证。

运行: python3 -I tests/test_recall.py

覆盖:
  A 发布校验(无效序列号整笔拒绝)、业务编号幂等、同单重复登记不立案、追加
  B 按安装记录追查所有曾装用且未报废车辆(拆下/转装/报废车排除)
  C 全局隔离守卫(普通安装/领料/CSP 分配/完工内核), 拆下不解除隔离
  D 实物检测合格只解除本单隔离; 跨召回单仍隔离; 报废终止与通用报废钩子
  E 发布/追加对预约的联动: 已领料含隔离件整单撤销退整套/工单开放;
    待领料按(确认时间, 预约编号)升序贪心保留或撤销并保留原因;
    原预约详情可查; 解除后重新办理
  F 车架复验: 已关闭工单、有效期、纳入时间下界、范围归属、隔离件在车拦截、
    分次覆盖、历史记录、幂等
  G 交车放行综合所有召回单与车上隔离件; 报废整车无需放行且回收件仍隔离
  H 并发(召回 vs 领料/实装/复验), 结果等价于某个串行序列
  I 重启持久化与续办、幂等重放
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


def serials_of(c: Client, batch_obj: dict) -> list[dict]:
    return c.get(f"/batches/{batch_obj['id']}/serials")[1]["serials"]


def make_world(c: Client, positions=("P1", "P2"), nbikes=6, qty=4,
               prefix="R", kit_batches=None):
    """建供方/召回批/清洁批/款型/整车(各部位预装旧件)/门店。

    kit_batches: 额外登记的套件清洁批 {位置: 批对象}; 缺省为每个位置建
    一个 qty+2 的清洁批, 键为 f"C_{position}"。
    """
    _, sup = c.post("/suppliers", {"name": "召回厂-" + prefix})
    assert sup is not None
    batches: dict[str, dict] = {}

    def batch(key, name, q):
        st, b = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": f"{prefix}-{name}",
            "physical_qty": q, "unit_mass": 1.0,
            "recycled_mass_floor": 0.0})
        assert st == 200, b
        batches[key] = b
        return b

    rb = batch("R", "召回实物批", qty)
    if kit_batches is None:
        for p in positions:
            batch("C_" + p, f"清洁-{p}", qty + 3)
    else:
        for key, bobj in kit_batches.items():
            batches[key] = bobj
    old_qty = nbikes * len(positions) + 8
    oldb = batch("OLD", "原车旧件", old_qty)
    _, model = c.post("/models", {"name": f"召回车型-{prefix}",
        "positions": [{"position": p, "allows_combined": False}
                      for p in positions]})
    assert model is not None
    _, ab = c.post("/assembly-batches",
                   {"model_id": model["id"], "size": nbikes})
    _, dealer = c.post("/dealers", {"name": f"召回门店-{prefix}"})
    olds = serials_of(c, oldb)
    k = 0
    for bike in ab["bike_ids"]:
        for p in positions:
            st, r = c.post("/events", {
                "bike_id": bike, "serial": olds[k]["serial"], "position": p})
            assert st == 200, r
            k += 1
    return {"sup": sup, "batches": batches, "R": rb, "OLD": oldb,
            "model": model, "bikes": ab["bike_ids"], "dealer": dealer}


def s_list(c: Client, w: dict, key: str) -> list[str]:
    return [r["serial"] for r in serials_of(c, w["batches"][key])]


def replace_part(c: Client, bike: str, position: str, serial: str) -> str | None:
    """把车在某部位的当前件换成 serial(先拆旧), 返回原序列号。"""
    detail = c.get(f"/bikes/{bike}")[1]
    cur = next((p["serial"] for p in detail["active_parts"]
                if p["position"] == position), None)
    if cur is not None:
        st, r = c.post("/events", {"bike_id": bike, "serial": cur,
                                   "position": position,
                                   "event_type": "uninstall"})
        assert st == 200, r
    st, r = c.post("/events", {"bike_id": bike, "serial": serial,
                               "position": position})
    assert st == 200, r
    return cur


def wide_wo(c: Client, bike: str, close: bool = True) -> str:
    st, wo = c.post("/work-orders", {
        "bike_id": bike,
        "valid_from": "2020-01-01T00:00:00Z",
        "valid_until": "2030-12-31T23:59:59Z"})
    assert st == 200, wo
    if close:
        st, r = c.post(f"/work-orders/{wo['id']}/close", {})
        assert st == 200, r
    return wo["id"]


def register_kit(c: Client, w: dict, combo_map: dict, name="召回联动套件"):
    """combo_map: {位置: [batch_key, ...]} 单搭配。"""
    payload = {"positions": {
        p: [w["batches"][k]["id"] for k in keys]
        for p, keys in combo_map.items()}}
    st, kit = c.post("/repair/kits", {
        "model_id": w["model"]["id"], "name": name,
        "combinations": [payload]})
    assert st == 200, kit
    return kit


def recall_view(c: Client, rid: str) -> dict:
    st, v = c.get(f"/recalls/{rid}")
    assert st == 200, v
    return v


def bike_case(rv: dict, bike_id: str) -> dict:
    return next(b for b in rv["bikes"] if b["bike_id"] == bike_id)


def serial_case(bc: dict, serial: str) -> dict:
    return next(s for s in bc["serials"] if s["serial"] == serial)


def main():
    tmp = tempfile.mkdtemp(prefix="recall_test_")
    db_path = os.path.join(tmp, "recall.db")
    server, _st, c = run_server(db_path)
    try:
        print("\n[A] 发布校验、幂等与立案去重")
        w = make_world(c, nbikes=2, qty=4, prefix="A")
        rs = s_list(c, w, "R")
        st, bad = c.post("/recalls", {"business_id": "A-BAD",
                                      "title": "坏召回", "serials": [rs[0], "NO-SUCH"]})
        check("含无效序列号整笔拒绝(404)", st == 404
              and bad["error"] == "serial_not_found", bad)
        check("整笔拒绝后没有任何召回单", c.get("/recalls")[1] == [])
        st, bad = c.post("/recalls", {"serials": []})
        check("空序列号数组 400", st == 400 and bad["error"] == "missing_field", bad)
        st, bad = c.post("/recalls", {"serials": ["ok", 123]})
        check("非字符串序列号 400", st == 400 and bad["error"] == "bad_serial", bad)
        st, bad = c.post("/recalls", {"serials": "not-a-list"})
        check("serials 非数组 400", st == 400)

        st, rcl = c.post("/recalls", {
            "business_id": "A-RCL", "title": "A 批裂纹召回",
            "reason": "供应商发现可能损伤车架", "serials": [rs[0], rs[1]]})
        check("发布成功并立即隔离", st == 200
              and rcl["counts"]["items"] == 2
              and rcl["counts"]["isolated"] == 2
              and rcl["added_serials"] == [rs[0], rs[1]]
              and rcl["already_registered"] == []
              and rcl["bike_cases_created"] == 0, rcl)
        rid_a = rcl["id"]
        st, replay = c.post("/recalls", {
            "business_id": "A-RCL", "title": "A 批裂纹召回",
            "reason": "供应商发现可能损伤车架", "serials": [rs[0], rs[1]]})
        check("发布业务编号重放返回原召回单", st == 200
              and replay["id"] == rid_a)
        check("重放后召回列表仍只有一张", len(c.get("/recalls")[1]) == 1)
        st, conflict = c.post("/recalls", {
            "business_id": "A-RCL", "title": "同号异内容",
            "serials": [rs[2]]})
        check("同业务编号不同内容拒绝", st == 409
              and conflict["error"] == "idempotency_conflict", conflict)

        st, app = c.post(f"/recalls/{rid_a}/append", {
            "business_id": "A-APP1", "serials": [rs[0], rs[2]]})
        check("追加: 已登记跳过、新序列号立案", st == 200
              and app["added_serials"] == [rs[2]]
              and app["already_registered"] == [rs[0]], app)
        rv = recall_view(c, rid_a)
        check("召回单下共 3 个实物且无重复行",
              rv["counts"]["items"] == 3
              and len({i["serial"] for i in rv["items"]}) == 3)
        st, app_replay = c.post(f"/recalls/{rid_a}/append", {
            "business_id": "A-APP1", "serials": [rs[0], rs[2]]})
        check("追加业务编号重放返回原结果", st == 200
              and app_replay["added_serials"] == [rs[2]]
              and app_replay["id"] == rid_a)
        st, app_allold = c.post(f"/recalls/{rid_a}/append", {
            "serials": [rs[0], rs[1]]})
        check("再次提交已登记序列号不重复立案(无业务号)", st == 200
              and app_allold["added_serials"] == []
              and app_allold["already_registered"] == [rs[0], rs[1]]
              and recall_view(c, rid_a)["counts"]["items"] == 3)
        st, bad = c.post(f"/recalls/{rid_a}/append", {
            "serials": [rs[3], "NO-SUCH-2"]})
        check("追加含无效序列号整笔拒绝", st == 404
              and bad["error"] == "serial_not_found", bad)
        rv = recall_view(c, rid_a)
        check("拒绝后新序列号未部分落库",
              all(i["serial"] != rs[3] for i in rv["items"])
              and rv["counts"]["items"] == 3, rv["counts"])
        st, bad = c.post("/recalls/no-such-recall/append",
                         {"serials": [rs[0]]})
        check("向未知召回单追加 404", st == 404)

        print("\n[B] 追查所有曾装用且未报废车辆(拆下/转装)")
        wb = make_world(c, nbikes=5, qty=4, prefix="B")
        rb = s_list(c, wb, "R")
        b = wb["bikes"]
        replace_part(c, b[0], "P1", rb[0])                      # 仍装 b0
        replace_part(c, b[1], "P1", rb[1])                       # 装 b1
        c.post("/events", {"bike_id": b[1], "serial": rb[1],
                           "position": "P1", "event_type": "uninstall"})
        replace_part(c, b[2], "P1", rb[1])                       # 转装 b2
        replace_part(c, b[3], "P1", rb[2])
        c.post("/events", {"bike_id": b[3], "serial": rb[2],
                           "position": "P1", "event_type": "uninstall"})
        replace_part(c, b[4], "P1", rb[3])
        st, scrap_b = c.post(f"/bikes/{b[4]}/scrap", {})
        check("预演: 装过 rb3 的整车可报废(无预约)", st == 200, scrap_b)
        st, rcl_b = c.post("/recalls", {"business_id": "B-RCL",
            "title": "B 追查召回", "serials": rb})
        check("B 发布成功", st == 200, rcl_b)
        rid_b = rcl_b["id"]
        rv_b = recall_view(c, rid_b)
        check("追查命中 4 辆未报废车(转装两件各追两车, 报废车排除)",
              rv_b["counts"]["affected_bikes"] == 4
              and rcl_b["bike_cases_created"] == 4, rv_b["counts"])
        bc0 = bike_case(rv_b, b[0])
        sc0 = serial_case(bc0, rb[0])
        check("b0: rb0 在范围、当前在装、未复验",
              sc0["mounted_now"] is True and sc0["covered"] is False
              and sc0["included_at"], sc0)
        bc1 = bike_case(rv_b, b[1])
        sc1 = serial_case(bc1, rb[1])
        check("b1: rb1 虽已拆下仍在复验范围(车架可能留伤)",
              sc1["mounted_now"] is False and sc1["covered"] is False, sc1)
        bc2 = bike_case(rv_b, b[2])
        sc1b = serial_case(bc2, rb[1])
        check("b2: 转装后的原车也在范围且当前在装",
              sc1b["mounted_now"] is True, sc1b)
        bc3 = bike_case(rv_b, b[3])
        sc2 = serial_case(bc3, rb[2])
        check("b3: 拆下回库的 rb2 仍追查到 b3",
              sc2["mounted_now"] is False, sc2)
        check("报废车 b4 不在受影响车辆列表",
              all(x["bike_id"] != b[4] for x in rv_b["bikes"]))
        board = c.get(f"/recall-bikes?recall_id={rid_b}")[1]
        check("召回车辆看板可按召回单过滤(4 车)",
              len(board) == 4 and all(x["recalls"][0]["recall_id"] == rid_b
                                       for x in board))
        st, bs = c.get(f"/bikes/{b[1]}/recall-status")
        check("单车召回状态列出全部召回单与序列号覆盖",
              st == 200 and bs["bike_id"] == b[1]
              and bs["recalls"][0]["serials"][0]["serial"] == rb[1]
              and bs["releasable"] is False
              and any(r["code"] == "uncovered_scope"
                      for r in bs["blocking_reasons"]), bs)
        st, _ = c.get("/bikes/no-such-bike/recall-status")
        check("未知车辆召回状态 404", st == 404)

        print("\n[C] 全局隔离守卫与拆下不解除")
        wc = make_world(c, nbikes=4, qty=3, prefix="C")
        rc_ = s_list(c, wc, "R")
        ca = s_list(c, wc, "C_P1")
        cb = s_list(c, wc, "C_P2")
        kc = register_kit(c, wc, {"P1": ["R", "C_P1"], "P2": ["C_P2"]},
                          name="C 隔离套件")
        replace_part(c, wc["bikes"][0], "P1", rc_[0])
        wo_c1 = wide_wo(c, wc["bikes"][1], close=False)
        st, ac = c.post("/repair/appointments", {
            "kit_id": kc["id"], "bike_id": wc["bikes"][1],
            "dealer_id": wc["dealer"]["id"], "business_id": "C-A1"})
        check("C 预约确认", st == 200 and ac["status"] == "reserved", ac)
        st, pk_c = c.post(f"/repair/appointments/{ac['id']}/pick", {
            "work_order_id": wo_c1,
            "serials": {"P1": rc_[1], "P2": cb[0]},
            "business_id": "C-PK1"})
        check("召回前用 R 批实物领料成功", st == 200 and pk_c["status"] == "picked", pk_c)
        st, rcl_c = c.post("/recalls", {"business_id": "C-RCL",
            "title": "C 隔离", "serials": [rc_[0], rc_[1]]})
        check("C 发布", st == 200, rcl_c)
        rid_c = rcl_c["id"]
        st, bad = c.post("/events", {"bike_id": wc["bikes"][2],
                                     "serial": rc_[0], "position": "P1"})
        check("隔离件普通安装被拒 recall_serial_isolated",
              st == 409 and bad["error"] == "recall_serial_isolated"
              and bad["details"]["recall_ids"] == [rid_c], bad)
        st, bad = c.post("/events", {"bike_id": wc["bikes"][2],
                                     "serial": rc_[1], "position": "P1"})
        check("被预约领走又被召回撤销退回的隔离件仍不能装",
              st == 409 and bad["error"] == "recall_serial_isolated", bad)
        st, un = c.post("/events", {"bike_id": wc["bikes"][0],
                                    "serial": rc_[0], "position": "P1",
                                    "event_type": "uninstall"})
        check("隔离件允许拆下(便于实物隔离)", st == 200, un)
        rv_c = recall_view(c, rid_c)
        it0 = next(i for i in rv_c["items"] if i["serial"] == rc_[0])
        check("拆下不解除召回隔离",
              it0["disposition"] == "isolated"
              and it0["globally_isolated"] is True, it0)
        # 新预约 + 显式领用隔离件 -> 领料守卫
        st, ac2 = c.post("/repair/appointments", {
            "kit_id": kc["id"], "bike_id": wc["bikes"][2],
            "dealer_id": wc["dealer"]["id"], "business_id": "C-A2"})
        check("清洁库存仍可确认新预约(CSP 已排除隔离件)",
              st == 200 and ac2["status"] == "reserved", ac2)
        wo_c2 = wide_wo(c, wc["bikes"][2], close=False)
        st, bad = c.post(f"/repair/appointments/{ac2['id']}/pick", {
            "work_order_id": wo_c2,
            "serials": {"P1": rc_[0], "P2": cb[1]},
            "business_id": "C-PK2-BAD"})
        check("领料显式指定隔离件被拒", st == 409
              and bad["error"] == "recall_serial_isolated", bad)
        # 紧库存: 套件 P1 只允许召回批且全部隔离 -> 分配无解
        wt = make_world(c, positions=("T1", "T2"), nbikes=2, qty=1,
                        prefix="CT")
        rt = s_list(c, wt, "R")
        ct2 = s_list(c, wt, "C_T2")
        kt = register_kit(c, wt, {"T1": ["R"], "T2": ["C_T2"]},
                          name="CT 紧套件")
        st, at = c.post("/repair/appointments", {
            "kit_id": kt["id"], "bike_id": wt["bikes"][0],
            "dealer_id": wt["dealer"]["id"], "business_id": "CT-A1"})
        check("召回前紧库存预约可确认", st == 200, at)
        st, rcl_t = c.post("/recalls", {"business_id": "CT-RCL",
            "title": "CT 全隔离", "serials": rt})
        check("紧世界发布", st == 200, rcl_t)
        at_after = c.get(f"/repair/appointments/{at['id']}")[1]
        check("唯一 P1 实物被隔离后, 待领料预约按保供规则撤销并保留原因",
              at_after["status"] == "cancelled"
              and any(e["effect"] == "cancelled_reserved"
                      for e in at_after["recall_effects"])
              and rid_c is not None and rcl_t["id"] in at_after["cancel_reason"],
              at_after)
        st, bad = c.post("/repair/appointments", {
            "kit_id": kt["id"], "bike_id": wt["bikes"][1],
            "dealer_id": wt["dealer"]["id"], "business_id": "CT-A2"})
        check("隔离后无合规分配时新预约拒绝 supply_not_guaranteed",
              st == 409 and bad["error"] == "supply_not_guaranteed", bad)
        # 清理 C 段遗留的待领料预约(显式领用隔离件已被拒), 使后续 E 段
        # 对"全局待领料按序贪心"的断言只面对 E 的三张预约
        st, ca_cancel = c.post(
            f"/repair/appointments/{ac2['id']}/cancel",
            {"business_id": "C-CANCEL-A2"})
        check("C-A2 取消清理成功",
              st == 200 and ca_cancel["status"] == "cancelled", ca_cancel)

        print("\n[D] 实物检测处置: 合格仅解本单 / 报废终止")
        wd = make_world(c, nbikes=2, qty=4, prefix="D")
        rd = s_list(c, wd, "R")
        replace_part(c, wd["bikes"][1], "P1", rd[2])
        st, rcl_d = c.post("/recalls", {"business_id": "D-R1",
            "title": "D 召回一", "serials": [rd[0], rd[1], rd[2], rd[3]]})
        check("D 发布含 4 件", st == 200 and rcl_d["counts"]["isolated"] == 4)
        rid_d1 = rcl_d["id"]
        st, insp_pass = c.post(
            f"/recalls/{rid_d1}/items/{rd[0]}/inspect",
            {"business_id": "D-PASS-R0", "note": "台架检测合格"})
        check("实物检测合格 -> 本单 released 且全局不再隔离",
              st == 200 and insp_pass["disposition"] == "released"
              and insp_pass["globally_isolated"] is False
              and insp_pass["isolated_under_recalls"] == [], insp_pass)
        # b0 的 P1 预装了旧件且非合装: 换件(先拆旧再装)验证解除后可用
        replace_part(c, wd["bikes"][0], "P1", rd[0])
        check("本单解除后该实物可正常安装",
              any(p["serial"] == rd[0]
                  for p in c.get(f"/bikes/{wd['bikes'][0]}")[1]["active_parts"]))
        st, rcl_d2 = c.post("/recalls", {"business_id": "D-R2",
            "title": "D 召回二(同一实物)", "serials": [rd[0]]})
        check("另一召回单再次登记同一实物", st == 200, rcl_d2)
        rid_d2 = rcl_d2["id"]
        st, bad = c.post("/events", {"bike_id": wd["bikes"][1],
                                     "serial": rd[0], "position": "P2"})
        check("其他召回单仍隔离时安装依旧被拒(且先撞在装唯一性? 取召回码)",
              st == 409 and bad["error"] in
              ("recall_serial_isolated", "serial_mounted_elsewhere",
               "already_on_bike"), bad)
        rv_d1 = recall_view(c, rid_d1)
        i_r0_r1 = next(i for i in rv_d1["items"] if i["serial"] == rd[0])
        rv_d2 = recall_view(c, rid_d2)
        i_r0_r2 = next(i for i in rv_d2["items"] if i["serial"] == rd[0])
        check("合格只解除本单: R1 行 released, R2 行仍 isolated",
              i_r0_r1["disposition"] == "released"
              and i_r0_r2["disposition"] == "isolated", (i_r0_r1, i_r0_r2))
        st, bs = c.get(f"/bikes/{wd['bikes'][0]}/recall-status")
        check("R2 隔离件 rd0 装在 b0 被列为车上隔离件",
              rd[0] in bs["mounted_isolated_serials"]
              and bs["releasable"] is False, bs)
        st, pass2 = c.post(f"/recalls/{rid_d2}/items/{rd[0]}/inspect",
                           {"business_id": "D-PASS-R0-R2"})
        check("R2 检测合格后全局隔离解除", st == 200
              and pass2["globally_isolated"] is False, pass2)
        # 报废终止: rd1 在库
        st, scr = c.post(f"/recalls/{rid_d1}/items/{rd[1]}/scrap",
                         {"business_id": "D-SCRAP-R1"})
        check("召回专用报废端点 -> scrapped 终止", st == 200
              and scr["disposition"] == "scrapped"
              and scr["serial_status"] == "scrapped", scr)
        st, bad = c.post("/events", {"bike_id": wd["bikes"][0],
                                     "serial": rd[1], "position": "P2"})
        check("报废件再安装被 serial_scrapped 拦截",
              st == 409 and bad["error"] == "serial_scrapped", bad)
        # rd2 仍装在 b1 -> 召回报废先要求拆下
        st, bad = c.post(f"/recalls/{rid_d1}/items/{rd[2]}/scrap", {})
        check("在车上的隔离实物报废被拒(须先拆下)", st == 409
              and bad["error"] == "serial_installed", bad)
        st, un = c.post("/events", {"bike_id": wd["bikes"][1],
                                    "serial": rd[2], "position": "P1",
                                    "event_type": "uninstall"})
        check("拆下待报废实物", st == 200, un)
        st, scr2 = c.post(f"/recalls/{rid_d1}/items/{rd[2]}/scrap",
                          {"note": "碎裂报废"})
        check("拆下后召回报废成功", st == 200
              and scr2["disposition"] == "scrapped", scr2)
        # 重复处置 / 幂等
        st, bad = c.post(f"/recalls/{rid_d1}/items/{rd[0]}/inspect", {})
        check("已处置实物再次检测处置 409", st == 409
              and bad["error"] == "recall_item_not_isolated", bad)
        st, replay = c.post(f"/recalls/{rid_d1}/items/{rd[1]}/scrap",
                            {"business_id": "D-SCRAP-R1"})
        check("报废业务编号重放返回原结果", st == 200
              and replay["disposition"] == "scrapped", replay)
        st, conf = c.post(f"/recalls/{rid_d1}/items/{rd[1]}/scrap",
                          {"business_id": "D-SCRAP-R1", "note": "异内容"})
        check("同号异内容拒绝", st == 409
              and conf["error"] == "idempotency_conflict", conf)
        # 既有通用报废入口也收敛召回隔离行
        st, generic = c.post(f"/serials/{rd[3]}/scrap", {})
        check("通用报废入口报废在召实物成功", st == 200, generic)
        i_r3 = next(i for i in recall_view(c, rid_d1)["items"]
                    if i["serial"] == rd[3])
        check("通用报废钩子把召回行收敛为 scrapped",
              i_r3["disposition"] == "scrapped", i_r3)
        st, bad = c.post(f"/recalls/{rid_d1}/items/NO-SUCH/inspect", {})
        check("处置不在召回单的序列号 404", st == 404)

        print("\n[E] 预约联动: 已领料整单撤销 / 待领料顺序贪心保留")
        we = make_world(c, nbikes=9, qty=4, prefix="E")
        re_ = s_list(c, we, "R")
        cbe = s_list(c, we, "C_P2")
        # 为得到确定性的 2 个清洁 P1 候选, 登记专用紧清洁批 CA2(qty2),
        # 顺序套件 P1 允许 [召回批 R, 紧清洁批 CA2], P2 允许清洁批 C_P2。
        _, ca2b = c.post("/batches", {
            "supplier_id": we["sup"]["id"], "part_name": "E-紧清洁P1",
            "physical_qty": 2, "unit_mass": 1.0})
        ca2 = [r["serial"] for r in serials_of(c, ca2b)]
        st, ke_order = c.post("/repair/kits", {
            "model_id": we["model"]["id"], "name": "E 顺序保供套件",
            "combinations": [{"positions": {
                "P1": [we["R"]["id"], ca2b["id"]],
                "P2": [we["batches"]["C_P2"]["id"]]}}]})
        assert st == 200, ke_order
        # 安装历史: re0 装 b0; re1 从 b1 转 b2; re2 经 b3 拆下回库; re3 库存
        replace_part(c, we["bikes"][0], "P1", re_[0])
        replace_part(c, we["bikes"][1], "P1", re_[1])
        c.post("/events", {"bike_id": we["bikes"][1], "serial": re_[1],
                           "position": "P1", "event_type": "uninstall"})
        replace_part(c, we["bikes"][2], "P1", re_[1])
        replace_part(c, we["bikes"][3], "P1", re_[2])
        c.post("/events", {"bike_id": we["bikes"][3], "serial": re_[2],
                           "position": "P1", "event_type": "uninstall"})
        wo_ep = wide_wo(c, we["bikes"][4], close=False)
        st, ep = c.post("/repair/appointments", {
            "kit_id": ke_order["id"], "bike_id": we["bikes"][4],
            "dealer_id": we["dealer"]["id"], "business_id": "E-EP"})
        check("E 已领料预约确认(b4)", st == 200 and ep["status"] == "reserved", ep)
        st, pk_ep = c.post(f"/repair/appointments/{ep['id']}/pick", {
            "work_order_id": wo_ep,
            "serials": {"P1": re_[2], "P2": cbe[0]},
            "business_id": "E-PK-EP"})
        check("E 已领料: P1=召回批 re2, P2=清洁件",
              st == 200 and pk_ep["status"] == "picked", pk_ep)
        er = []
        for i, bike_idx in enumerate((5, 6, 7)):
            st, a = c.post("/repair/appointments", {
                "kit_id": ke_order["id"], "bike_id": we["bikes"][bike_idx],
                "dealer_id": we["dealer"]["id"],
                "business_id": f"E-ER{i+1}"})
            check(f"E 待领料预约 ER{i+1} 确认", st == 200, a)
            er.append(a)
        reserved_now = c.get("/repair/appointments?status=reserved")[1]
        order = sorted(reserved_now,
                       key=lambda a: (a["created_at"], a["id"]))
        order_ids = [a["id"] for a in order]
        er_ids = [a["id"] for a in er]
        check("三张待领料均在顺序集合中",
              all(x in order_ids for x in er_ids), (order_ids, er_ids))
        expected_victim = order[-1]["id"]
        st, rcl_e = c.post("/recalls", {"business_id": "E-RCL",
            "title": "E 顺序召回", "reason": "顺序级联验证",
            "serials": re_})
        check("E 发布/追加式召回成功(不因预约缺货失败)",
              st == 200 and rcl_e["id"], rcl_e)
        rid_e = rcl_e["id"]
        ep_after = c.get(f"/repair/appointments/{ep['id']}")[1]
        check("含隔离件的已领料预约整张撤销",
              ep_after["status"] == "cancelled"
              and ep_after["status_label"] == "已取消", ep_after)
        check("撤销原因保留召回依据",
              rid_e in (ep_after.get("cancel_reason") or "")
              and "召回" in ep_after["cancel_reason"], ep_after.get("cancel_reason"))
        eff_picked = [e for e in ep_after["recall_effects"]
                      if e["recall_id"] == rid_e]
        check("原预约详情可查召回处置(cancelled_picked, 受影响件 re2)",
              len(eff_picked) == 1
              and eff_picked[0]["effect"] == "cancelled_picked"
              and eff_picked[0]["affected_serials"] == [re_[2]], eff_picked)
        check("领料快照保留(哪些实物曾被领走)",
              next(p for p in ep_after["parts"] if p["position"] == "P1"
                   )["picked_serial"] == re_[2]
              and next(p for p in ep_after["parts"] if p["position"] == "P2"
                       )["picked_serial"] == cbe[0])
        check("绑定工单保持开放",
              ep_after["work_order"]["id"] == wo_ep
              and ep_after["work_order"]["status"] == "open",
              ep_after["work_order"])
        # holds 已删: 清洁 P2 cbe0 回库; re2 回库但仍隔离
        cb_status = {r["serial"]: r["status"]
                     for r in serials_of(c, we["batches"]["C_P2"])}
        r_status = {r["serial"]: r["status"] for r in serials_of(c, we["R"])}
        check("退回整套: 未隔离 P2 件恢复 in_stock 可重用",
              cb_status[cbe[0]] == "in_stock", cb_status)
        check("退回的隔离件 re2 虽在库仍隔离(安装守卫)",
              r_status[re_[2]] == "in_stock"
              and c.post("/events", {"bike_id": we["bikes"][8],
                                     "serial": re_[2], "position": "P1"})[0]
              == 409)
        # 三张待领料的最终状态
        final_by_id = {a["id"]: c.get(
            f"/repair/appointments/{a['id']}")[1] for a in er}
        cancelled_ids = {aid for aid, d in final_by_id.items()
                        if d["status"] == "cancelled"}
        reserved_ids = {aid for aid, d in final_by_id.items()
                        if d["status"] == "reserved"}
        check("顺序贪心: 恰好最后一张撤销、前两张保留(P1 清洁候选仅 2 件)",
              cancelled_ids == {expected_victim}
              and reserved_ids == set(order_ids[:2])
              and set(er_ids) == cancelled_ids | reserved_ids,
              {"cancelled": cancelled_ids, "expected_victim": expected_victim})
        victim = final_by_id[expected_victim]
        ve = [e for e in victim["recall_effects"] if e["recall_id"] == rid_e]
        check("被撤销待领料预约保留召回原因与效果记录",
              victim["cancel_reason"] and rid_e in victim["cancel_reason"]
              and len(ve) == 1 and ve[0]["effect"] == "cancelled_reserved"
              and ve[0]["reason"], victim)
        for aid in order_ids[:2]:
            d = final_by_id.get(aid) or c.get(
                f"/repair/appointments/{aid}")[1]
            ee = [e for e in d["recall_effects"] if e["recall_id"] == rid_e]
            check(f"保留预约 {aid[:8]} 有 retained 召回评估记录",
                  d["status"] == "reserved" and len(ee) == 1
                  and ee[0]["effect"] == "retained", d["recall_effects"])
        # 门店看板按经销商可查
        lst = c.get(f"/repair/appointments?dealer_id={we['dealer']['id']}")[1]
        check("门店可在预约列表/详情看到受影响预约",
              any(a["id"] == ep["id"] and a["status"] == "cancelled"
                  and a["recall_effects"] for a in lst))
        # 解除隔离(全部实物检测合格)后撤销的预约须重新办理
        for s in re_:
            st, rr = c.post(f"/recalls/{rid_e}/items/{s}/inspect",
                            {"business_id": f"E-PASS-{s[-5:]}"})
            assert st == 200, rr
        st, redo_victim = c.post("/repair/appointments", {
            "kit_id": ke_order["id"],
            "bike_id": next(a["bike_id"] for a in er
                            if a["id"] == expected_victim),
            "dealer_id": we["dealer"]["id"], "business_id": "E-REDO-V"})
        check("隔离解除后被撤销预约的车辆可重新办理预约",
              st == 200 and redo_victim["status"] == "reserved", redo_victim)
        victim_bike = next(a["bike_id"] for a in er
                           if a["id"] == expected_victim)
        wo_redo = wide_wo(c, victim_bike, close=False)
        st, pk_redo = c.post(f"/repair/appointments/{redo_victim['id']}/pick", {
            "work_order_id": wo_redo,
            "serials": {"P1": ca2[0], "P2": cbe[1]},
            "business_id": "E-REDO-PK"})
        check("重新办理后可正常领料(清洁紧批+清洁P2)",
              st == 200 and pk_redo["status"] == "picked", pk_redo)
        st, redo_ep = c.post("/repair/appointments", {
            "kit_id": ke_order["id"], "bike_id": we["bikes"][4],
            "dealer_id": we["dealer"]["id"], "business_id": "E-REDO-EP"})
        check("被撤销的已领料预约车辆也可重新办理",
              st == 200 and redo_ep["status"] == "reserved", redo_ep)

        print("\n[F] 车架复验规则")
        wf = make_world(c, nbikes=3, qty=3, prefix="F")
        rf = s_list(c, wf, "R")
        f_b = wf["bikes"]
        replace_part(c, f_b[0], "P1", rf[0])           # x0 仍装 b0
        replace_part(c, f_b[1], "P1", rf[1])
        c.post("/events", {"bike_id": f_b[1], "serial": rf[1],
                           "position": "P1", "event_type": "uninstall"})
        replace_part(c, f_b[2], "P1", rf[2])           # x2 装 b2(追加用)
        st, rcl_f = c.post("/recalls", {"business_id": "F-RCL",
            "title": "F 车架复验", "serials": [rf[0], rf[1]]})
        check("F 发布(先含 x0,x1)", st == 200, rcl_f)
        rid_f = rcl_f["id"]
        wo_f0_open = wide_wo(c, f_b[0], close=False)
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": "2027-01-01T00:00:00Z",
            "serials": [rf[0]], "business_id": "F-I-OPEN"})
        check("引用未关闭工单提交复验被拒", st == 409
              and bad["error"] == "work_order_not_closed", bad)
        st, closed0 = c.post(f"/work-orders/{wo_f0_open}/close", {})
        check("关闭 b0 工单", st == 200, closed0)
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": "2027-01-01T00:00:00Z",
            "serials": [rf[0]], "business_id": "F-I-MOUNTED"})
        check("覆盖的隔离件仍装在车上 -> 拒交合格", st == 409
              and bad["error"] == "isolated_serial_still_mounted", bad)
        c.post("/events", {"bike_id": f_b[0], "serial": rf[0],
                           "position": "P1", "event_type": "uninstall"})
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": "2019-01-01T00:00:00Z",
            "serials": [rf[0]], "business_id": "F-I-EARLY-WO"})
        check("检查时间早于工单有效期 -> 拒", st == 409
              and bad["error"] == "work_order_not_effective", bad)
        rv_f0 = recall_view(c, rid_f)
        inc0 = serial_case(bike_case(rv_f0, f_b[0]), rf[0])["included_at"]
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": "2021-01-01T00:00:00Z",
            "serials": [rf[0]], "business_id": "F-I-BEFORE-INCL"})
        check("检查时间早于纳入召回范围时间 -> 拒", st == 409
              and bad["error"] == "inspection_before_inclusion"
              and bad["details"]["included_at"] == inc0, bad)
        st, insp0 = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": inc0, "serials": [rf[0]],
            "note": "车架检查无损伤", "business_id": "F-INSP0"})
        check("时间恰为纳入时刻且件已拆下 -> 复验合格提交", st == 200
              and insp0["id"] and insp0["bike_case"]["all_covered"]
              and serial_case(insp0["bike_case"], rf[0])["covered"], insp0)
        st, replay = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": inc0, "serials": [rf[0]],
            "note": "车架检查无损伤", "business_id": "F-INSP0"})
        check("复验业务编号重放返回同一记录", st == 200
              and replay["id"] == insp0["id"])
        # b1 的工单(他车工单不能用)
        wo_f1 = wide_wo(c, f_b[1])
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[1], "work_order_id": wo_f0_open,
            "inspected_at": "2027-02-01T00:00:00Z",
            "serials": [rf[1]], "business_id": "F-I-WOMISMATCH"})
        check("引用他车工单 -> 400 work_order_mismatch", st == 400
              and bad["error"] == "work_order_mismatch", bad)
        st, insp1 = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[1], "work_order_id": wo_f1,
            "inspected_at": "2027-02-01T00:00:00Z",
            "serials": [rf[1]], "business_id": "F-INSP1"})
        check("b1 分次(单件)复验合格", st == 200
              and serial_case(insp1["bike_case"], rf[1])["covered"], insp1)
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": "2027-03-01T00:00:00Z",
            "serials": [rf[2]], "business_id": "F-I-NOTSCOPE"})
        check("提交不属于本车本召回范围的序列号 -> 400", st == 400
              and bad["error"] == "serial_not_in_recall_scope", bad)
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": "no-wo",
            "inspected_at": "2027-03-01T00:00:00Z",
            "serials": [rf[0]]})
        check("未知工单 404", st == 404)
        # 第二次覆盖 x0(历史合格记录保留)
        st, insp0b = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[0], "work_order_id": wo_f0_open,
            "inspected_at": "2027-04-01T00:00:00Z",
            "serials": [rf[0]], "note": "复查", "business_id": "F-INSP0B"})
        check("允许同序列号分次/多次覆盖且新增记录", st == 200
              and insp0b["id"] != insp0["id"], insp0b)
        rv_f = recall_view(c, rid_f)
        sc0_now = serial_case(bike_case(rv_f, f_b[0]), rf[0])
        check("历史复验记录全部可查(2 条)", len(sc0_now["inspections"]) == 2
              and {i["work_order_id"] for i in sc0_now["inspections"]}
              == {wo_f0_open}, sc0_now["inspections"])
        # b0/b1 放行
        st, rel0 = c.post(f"/bikes/{f_b[0]}/recall-release", {
            "dealer_id": wf["dealer"]["id"], "business_id": "F-REL0"})
        check("b0 全部覆盖且无车上隔离件 -> 放行", st == 200
              and rel0["release_id"] and rel0["releasable"] is True, rel0)
        st, rel0_rep = c.post(f"/bikes/{f_b[0]}/recall-release", {
            "dealer_id": wf["dealer"]["id"], "business_id": "F-REL0"})
        check("放行业务编号重放返回原放行单", st == 200
              and rel0_rep["release_id"] == rel0["release_id"])
        st, rel1 = c.post(f"/bikes/{f_b[1]}/recall-release",
                          {"business_id": "F-REL1"})
        check("b1 复验通过 -> 放行", st == 200, rel1)
        # 追加 x2: 只产生新的未覆盖原因, 历史合格记录仍在
        st, app_f = c.post(f"/recalls/{rid_f}/append", {
            "business_id": "F-APPEND-X2", "serials": [rf[2]]})
        check("追加 x2 成功并为 b2 建范围", st == 200
              and app_f["added_serials"] == [rf[2]]
              and app_f["bike_cases_created"] == 1, app_f)
        rv_f2 = recall_view(c, rid_f)
        check("追加后 b0 历史合格记录仍可查且仍 all_covered",
              bike_case(rv_f2, f_b[0])["all_covered"] is True
              and len(serial_case(bike_case(rv_f2, f_b[0]), rf[0])
                      ["inspections"]) == 2)
        st, bs2 = c.get(f"/bikes/{f_b[2]}/recall-status")
        codes = {r["code"] for r in bs2["blocking_reasons"]}
        check("b2 同时有未覆盖原因与车上隔离件两类拦截依据",
              bs2["releasable"] is False
              and {"uncovered_scope", "isolated_serial_mounted"} <= codes,
              bs2["blocking_reasons"])
        st, bad = c.post(f"/bikes/{f_b[2]}/recall-release",
                         {"business_id": "F-REL2-BAD"})
        check("b2 放行被 409 拦截并带结构化依据", st == 409
              and bad["error"] == "recall_release_blocked"
              and len(bad["details"]["blocking_reasons"]) == 2, bad)
        wo_f2 = wide_wo(c, f_b[2])
        st, bad = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[2], "work_order_id": wo_f2,
            "inspected_at": "2027-05-01T00:00:00Z",
            "serials": [rf[2]], "business_id": "F-I-X2-MOUNTED"})
        check("x2 仍在 b2 车上时复验被拦", st == 409
              and bad["error"] == "isolated_serial_still_mounted", bad)
        c.post("/events", {"bike_id": f_b[2], "serial": rf[2],
                           "position": "P1", "event_type": "uninstall"})
        st, insp2 = c.post(f"/recalls/{rid_f}/reinspections", {
            "bike_id": f_b[2], "work_order_id": wo_f2,
            "inspected_at": "2027-05-02T00:00:00Z",
            "serials": [rf[2]], "business_id": "F-INSP2"})
        check("拆下 x2 后 b2 复验合格", st == 200, insp2)
        st, rel2 = c.post(f"/bikes/{f_b[2]}/recall-release",
                          {"business_id": "F-REL2"})
        check("追加原因补齐后 b2 放行", st == 200, rel2)

        print("\n[G] 跨召回单放行口径与报废整车")
        wg = make_world(c, nbikes=2, qty=2, prefix="G")
        rg = s_list(c, wg, "R")
        g_b = wg["bikes"]
        replace_part(c, g_b[0], "P1", rg[0])
        c.post("/events", {"bike_id": g_b[0], "serial": rg[0],
                           "position": "P1", "event_type": "uninstall"})
        replace_part(c, g_b[1], "P1", rg[1])
        wo_g0 = wide_wo(c, g_b[0])
        st, rcl_g1 = c.post("/recalls", {"business_id": "G-R1",
            "title": "G 召回一", "serials": [rg[0]]})
        rid_g1 = rcl_g1["id"]
        st, gi = c.post(f"/recalls/{rid_g1}/reinspections", {
            "bike_id": g_b[0], "work_order_id": wo_g0,
            "inspected_at": "2027-06-01T00:00:00Z",
            "serials": [rg[0]], "business_id": "G-INSP1"})
        check("G1 复验合格", st == 200, gi)
        st, rel_g0 = c.post(f"/bikes/{g_b[0]}/recall-release",
                            {"business_id": "G-REL1"})
        check("G1 覆盖且件不在车上 -> 可放行(实物仍隔离不影响车架放行)",
              st == 200, rel_g0)
        c.post(f"/recalls/{rid_g1}/items/{rg[0]}/inspect",
               {"business_id": "G-PASS-G0"})
        st, rcl_g2 = c.post("/recalls", {"business_id": "G-R2",
            "title": "G 召回二(同实物追加立案)", "serials": [rg[0]]})
        rid_g2 = rcl_g2["id"]
        st, bs_g0 = c.get(f"/bikes/{g_b[0]}/recall-status")
        check("第二张召回单产生新的未覆盖原因",
              len(bs_g0["recalls"]) == 2 and bs_g0["releasable"] is False
              and any(r["recall_id"] == rid_g2
                      and r["code"] == "uncovered_scope"
                      for r in bs_g0["blocking_reasons"]), bs_g0)
        st, bad = c.post(f"/bikes/{g_b[0]}/recall-release",
                          {"business_id": "G-REL-BAD"})
        check("跨召回单仍有未覆盖 -> 放行拦截", st == 409
              and bad["error"] == "recall_release_blocked", bad)
        st, gi2 = c.post(f"/recalls/{rid_g2}/reinspections", {
            "bike_id": g_b[0], "work_order_id": wo_g0,
            "inspected_at": "2027-07-01T00:00:00Z",
            "serials": [rg[0]], "business_id": "G-INSP2"})
        check("G2 车架复验(历史 G1 记录仍在)", st == 200
              and len(serial_case(
                  bike_case(recall_view(c, rid_g1), g_b[0]),
                  rg[0])["inspections"]) == 1, gi2)
        st, rel_g0b = c.post(f"/bikes/{g_b[0]}/recall-release",
                              {"business_id": "G-REL2"})
        check("所有召回单复验齐备后放行(G2 实物可能仍隔离但不在车上)",
              st == 200 and rel_g0b["status"]["releasable"] is True, rel_g0b)
        # 报废整车
        st, rcl_g3 = c.post("/recalls", {"business_id": "G-R3",
            "title": "G 报废车召回", "serials": [rg[1]]})
        rid_g3 = rcl_g3["id"]
        check("G3 发布时 g1 装在 b1, 范围含 b1",
              bike_case(recall_view(c, rid_g3), g_b[1])["total"] == 1)
        st, scrap_gb = c.post(f"/bikes/{g_b[1]}/scrap", {})
        check("整车报废(原入口)成功", st == 200, scrap_gb)
        st, bad = c.post(f"/bikes/{g_b[1]}/recall-release",
                          {"business_id": "G-REL-SCRAP"})
        check("报废整车无需交车放行(放行端点 409)", st == 409
              and bad["error"] == "bike_scrapped", bad)
        st, bs_g1 = c.get(f"/bikes/{g_b[1]}/recall-status")
        check("报废车状态 release_required=false",
              bs_g1["status"] == "scrapped"
              and bs_g1["release_required"] is False
              and bs_g1["releasable"] is False, bs_g1)
        board_rel = c.get("/recall-bikes?releasable=true")[1]
        check("可放行看板不含报废车",
              all(x["bike_id"] != g_b[1] for x in board_rel))
        st, bad = c.post("/events", {"bike_id": g_b[0],
                                     "serial": rg[1], "position": "P1"})
        check("报废整车回收的零件仍受各自召回隔离约束",
              st == 409 and bad["error"] == "recall_serial_isolated", bad)
        check("召回行未被整车报废清除",
              next(i for i in recall_view(c, rid_g3)["items"]
                   if i["serial"] == rg[1])["disposition"] == "isolated")

        print("\n[H] 并发: 召回与领料/实装/复验竞争")
        wh = make_world(c, positions=("H1", "H2"), nbikes=3, qty=1,
                        prefix="H")
        h0 = s_list(c, wh, "R")[0]          # qty=1 -> 只有 h0
        h1_batch = c.post("/batches", {
            "supplier_id": wh["sup"]["id"], "part_name": "H-独立召回件",
            "physical_qty": 1, "unit_mass": 1.0})[1]
        h1 = serials_of(c, h1_batch)[0]["serial"]
        hc2 = s_list(c, wh, "C_H2")
        kh = register_kit(c, wh, {"H1": ["R"], "H2": ["C_H2"]},
                           name="H 竞争套件")

        # --- H1: 召回发布与预约领料并发争抢唯一隔离批实物 ---
        wo_h2 = wide_wo(c, wh["bikes"][2], close=False)
        st, ha2 = c.post("/repair/appointments", {
            "kit_id": kh["id"], "bike_id": wh["bikes"][2],
            "dealer_id": wh["dealer"]["id"], "business_id": "H-A2"})
        assert st == 200, ha2
        bar2 = threading.Barrier(2)
        outcomes = {}

        def h1_publish():
            bar2.wait()
            outcomes["pub"] = c.post("/recalls", {
                "business_id": "H-RCL-RACE2", "title": "H 竞争2",
                "serials": [h0]})

        def h1_pick():
            bar2.wait()
            outcomes["pick"] = c.post(
                f"/repair/appointments/{ha2['id']}/pick", {
                    "work_order_id": wo_h2,
                    "serials": {"H1": h0, "H2": hc2[1]},
                    "business_id": "H-PK-RACE2"})

        t1 = threading.Thread(target=h1_publish)
        t2 = threading.Thread(target=h1_pick)
        t1.start(); t2.start(); t1.join(); t2.join()
        pub_st, pub_body = outcomes["pub"]
        pk_st, pk_body = outcomes["pick"]
        check("H1 召回发布始终成功", pub_st == 200, (pub_st, pub_body))
        ha2_after = c.get(f"/repair/appointments/{ha2['id']}")[1]
        if pk_st == 200:
            check("H1 分支A: 领料先提交 -> 召回级联撤销已领料预约",
                  pk_body["status"] == "picked"
                  and ha2_after["status"] == "cancelled"
                  and any(e["effect"] == "cancelled_picked"
                          and e["affected_serials"] == [h0]
                          for e in ha2_after["recall_effects"]),
                  (pk_st, pk_body, ha2_after["status"]))
        else:
            check("H1 分支B: 召回先生效 -> 领料失败(隔离守卫或预约已被级联撤销)"
                  "且预约最终为撤销态",
                  pk_st == 409 and pk_body["error"] in
                  ("recall_serial_isolated", "appointment_not_reserved")
                  and ha2_after["status"] == "cancelled"
                  and any(e["effect"] == "cancelled_reserved"
                          for e in ha2_after["recall_effects"]),
                  (pk_st, pk_body, ha2_after["status"]))
        check("H1 最终不存在'已领料但装着隔离件'的矛盾态",
              ha2_after["status"] != "picked"
              or not any(p.get("picked_serial") == h0
                         for p in ha2_after["parts"]))

        # --- H2: 召回 vs 普通实装同一序列号
        # 先清空 b1 的 H1 在装旧件, 使竞争安装有合法空位
        d1 = c.get(f"/bikes/{wh['bikes'][1]}")[1]
        cur_h1 = next(p["serial"] for p in d1["active_parts"]
                      if p["position"] == "H1")
        c.post("/events", {"bike_id": wh["bikes"][1], "serial": cur_h1,
                           "position": "H1", "event_type": "uninstall"})
        bar3 = threading.Barrier(2)
        out2 = {}

        def h2_publish():
            bar3.wait()
            out2["pub"] = c.post("/recalls", {
                "business_id": "H-RCL-RACE3", "title": "H 实装竞争",
                "serials": [h1]})

        def h2_install():
            bar3.wait()
            out2["inst"] = c.post("/events", {
                "bike_id": wh["bikes"][1], "serial": h1, "position": "H1"})

        t1 = threading.Thread(target=h2_publish)
        t2 = threading.Thread(target=h2_install)
        t1.start(); t2.start(); t1.join(); t2.join()
        pst, pb = out2["pub"]; ist, ib = out2["inst"]
        check("H2 召回发布成功", pst == 200, pb)
        st_b1 = c.get(f"/bikes/{wh['bikes'][1]}")[1]
        mounted = any(p["serial"] == h1 for p in st_b1["active_parts"])
        rv_h2 = recall_view(c, pb["id"])
        case_b1 = next((b for b in rv_h2["bikes"]
                        if b["bike_id"] == wh["bikes"][1]), None)
        if ist == 200:
            check("H2 分支A: 实装先成功 -> 召回追查并标记在装",
                  mounted and case_b1 is not None
                  and serial_case(case_b1, h1)["mounted_now"] is True,
                  (ist, ib, mounted, case_b1))
        else:
            check("H2 分支B: 召回先生效 -> 实装被拒且无安装记录",
                  ist == 409 and ib["error"] == "recall_serial_isolated"
                  and not mounted and case_b1 is None,
                  (ist, ib, mounted, case_b1))

        # --- H3: 4 线程并发提交同一序列号的复验, 全部落库不丢记录
        wh3 = make_world(c, positions=("F1",), nbikes=1, qty=1, prefix="H3")
        z0 = s_list(c, wh3, "R")[0]
        zb = wh3["bikes"][0]
        # make_world 已在 F1 预装 OLD; 换成 z0 再拆下, 形成追查历史
        replace_part(c, zb, "F1", z0)
        c.post("/events", {"bike_id": zb, "serial": z0, "position": "F1",
                           "event_type": "uninstall"})
        st, rcl_h3 = c.post("/recalls", {"business_id": "H3-RCL",
            "title": "H3 复验并发", "serials": [z0]})
        assert st == 200, rcl_h3
        rid_h3 = rcl_h3["id"]
        wo_h3 = wide_wo(c, zb)
        bar4 = threading.Barrier(4)

        def race_insp(i):
            bar4.wait()
            return c.post(f"/recalls/{rid_h3}/reinspections", {
                "bike_id": zb, "work_order_id": wo_h3,
                "inspected_at": "2027-08-01T00:00:00Z",
                "serials": [z0], "business_id": f"H3-INSP-{i}"})

        with ThreadPoolExecutor(4) as ex:
            insp_results = list(ex.map(race_insp, range(4)))
        check("H3 4 个并发复验提交全部成功",
              all(s == 200 for s, _ in insp_results),
              [s for s, _ in insp_results])
        sc_h3 = serial_case(bike_case(recall_view(c, rid_h3), zb), z0)
        check("H3 并发复验 4 条历史全部保留且覆盖",
              sc_h3["covered"] and len(sc_h3["inspections"]) == 4,
              len(sc_h3["inspections"]))

        print("\n[I] 重启持久化与续办")
        wi = make_world(c, nbikes=2, qty=3, prefix="I")
        ri = s_list(c, wi, "R")
        i_b = wi["bikes"]
        replace_part(c, i_b[0], "P1", ri[0])   # i0 装 b0
        # ri[1] 保持库存; ri[2] 装 b1 供重启后追加
        replace_part(c, i_b[1], "P1", ri[2])
        st, rcl_i = c.post("/recalls", {"business_id": "I-RCL",
            "title": "I 重启召回", "reason": "持久化验证",
            "serials": [ri[0], ri[1]]})
        check("I 发布", st == 200, rcl_i)
        rid_i = rcl_i["id"]
        wo_i0 = wide_wo(c, i_b[0])
        c.post("/events", {"bike_id": i_b[0], "serial": ri[0],
                           "position": "P1", "event_type": "uninstall"})
        st, in_i = c.post(f"/recalls/{rid_i}/reinspections", {
            "bike_id": i_b[0], "work_order_id": wo_i0,
            "inspected_at": "2027-09-01T00:00:00Z",
            "serials": [ri[0]], "business_id": "I-INSP0"})
        check("I 复验提交", st == 200, in_i)
        st, rel_i = c.post(f"/bikes/{i_b[0]}/recall-release",
                           {"business_id": "I-REL0"})
        check("I 放行", st == 200, rel_i)
        snap_recall = recall_view(c, rid_i)
        snap_items = {i["serial"]: i["disposition"] for i in snap_recall["items"]}
        snap_cov = {(b["bike_id"], s["serial"]): s["covered"]
                    for b in snap_recall["bikes"] for s in b["serials"]}
        snap_rel = c.get(f"/bikes/{i_b[0]}/recall-status")[1]["latest_release"]["id"]
        insp_id = in_i["id"]
        server.shutdown()
        server.store.close()
        server.server_close()

        server2, _t2, c2 = run_server(db_path)
        try:
            st, health = c2.get("/health")
            check("重启后健康", st == 200 and health["status"] == "ok")
            rv_i2 = recall_view(c2, rid_i)
            check("重启后召回单与实物处置完整",
                  {i["serial"]: i["disposition"] for i in rv_i2["items"]}
                  == snap_items and rv_i2["id"] == rid_i)
            cov2 = {(b["bike_id"], s["serial"]): s["covered"]
                    for b in rv_i2["bikes"] for s in b["serials"]}
            check("重启后复验覆盖状态与记录完整", cov2 == snap_cov
                  and len(serial_case(bike_case(rv_i2, i_b[0]), ri[0])
                          ["inspections"]) == 1
                  and serial_case(bike_case(rv_i2, i_b[0]), ri[0])
                  ["inspections"][0]["id"] == insp_id)
            bs_i0 = c2.get(f"/bikes/{i_b[0]}/recall-status")[1]
            check("重启后放行记录可查且仍可放行状态",
                  bs_i0["latest_release"]["id"] == snap_rel
                  and bs_i0["releasable"] is True)
            st, replay = c2.post("/recalls", {"business_id": "I-RCL",
                "title": "I 重启召回", "reason": "持久化验证",
                "serials": [ri[0], ri[1]]})
            check("重启后发布幂等重放返回原召回单",
                  st == 200 and replay["id"] == rid_i)
            st, replay_insp = c2.post(f"/recalls/{rid_i}/reinspections", {
                "bike_id": i_b[0], "work_order_id": wo_i0,
                "inspected_at": "2027-09-01T00:00:00Z",
                "serials": [ri[0]], "business_id": "I-INSP0"})
            check("重启后复验幂等重放不新增记录",
                  st == 200 and replay_insp["id"] == insp_id
                  and len(serial_case(
                      bike_case(recall_view(c2, rid_i), i_b[0]),
                      ri[0])["inspections"]) == 1)
            # 重启后续办: 追加 ri2(重启前已装在 b1) -> 追查 -> 复验 -> 放行
            st, app_i = c2.post(f"/recalls/{rid_i}/append", {
                "business_id": "I-APP2", "serials": [ri[2]]})
            check("重启后可追加召回范围", st == 200
                  and app_i["added_serials"] == [ri[2]]
                  and app_i["bike_cases_created"] == 1, app_i)
            wo_i1 = wide_wo(c2, i_b[1])
            c2.post("/events", {"bike_id": i_b[1], "serial": ri[2],
                                "position": "P1", "event_type": "uninstall"})
            st, in_i2 = c2.post(f"/recalls/{rid_i}/reinspections", {
                "bike_id": i_b[1], "work_order_id": wo_i1,
                "inspected_at": "2027-10-01T00:00:00Z",
                "serials": [ri[2]], "business_id": "I-INSP2"})
            check("重启后续办复验成功", st == 200, in_i2)
            st, rel_i1 = c2.post(f"/bikes/{i_b[1]}/recall-release",
                                 {"business_id": "I-REL1"})
            check("重启后新车可放行", st == 200 and rel_i1["releasable"] is True,
                  rel_i1)
            board_all = c2.get(f"/recall-bikes?recall_id={rid_i}")[1]
            check("重启后本召回单看板列出全部受影响车(b0,b1)",
                  {x["bike_id"] for x in board_all} == set(i_b),
                  [x["bike_id"] for x in board_all])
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
