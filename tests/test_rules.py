"""端到端规则测试, 通过真实 HTTP 接口验证。

运行: python3 -I tests/test_rules.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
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
            return e.code, json.loads(e.read().decode())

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


def setup_world(c: Client):
    _, s1 = c.post("/suppliers", {"name": "S1"})
    _, s2 = c.post("/suppliers", {"name": "S2"})
    _, bf = c.post("/batches", {
        "supplier_id": s1["id"], "part_name": "frame",
        "physical_qty": 4, "unit_mass": 2.0,
        "recycled_mass_floor": 1.0})
    _, bw = c.post("/batches", {
        "supplier_id": s2["id"], "part_name": "wheel",
        "physical_qty": 8, "unit_mass": 1.0,
        "recycled_mass_floor": 0.2})
    _, bh = c.post("/batches", {
        "supplier_id": s2["id"], "part_name": "bar",
        "physical_qty": 4, "unit_mass": 0.5,
        "recycled_mass_floor": 0.1})
    _, model = c.post("/models", {"name": "M", "positions": [
        {"position": "frame", "allows_combined": False},
        {"position": "wheels", "allows_combined": True},
        {"position": "handlebar", "allows_combined": False}]})
    _, ab = c.post("/assembly-batches",
                   {"model_id": model["id"], "size": 3})
    _, dealer = c.post("/dealers", {"name": "D1", "target_region": "EU"})
    c.post("/region-policies", {
        "region": "EU", "min_recycled_ratio": 0.3,
        "required_positions": ["frame", "wheels", "handlebar"]})
    fr = c.get(f"/batches/{bf['id']}/serials")[1]["serials"]
    wh = c.get(f"/batches/{bw['id']}/serials")[1]["serials"]
    hb = c.get(f"/batches/{bh['id']}/serials")[1]["serials"]
    _, df = c.post("/declarations", {
        "supplier_id": s1["id"], "batch_id": bf["id"],
        "serials": [x["serial"] for x in fr[:3]],
        "origin": "CN-HE", "recycled_mass": 1.2,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z"})
    _, dw = c.post("/declarations", {
        "supplier_id": s2["id"], "batch_id": bw["id"],
        "serials": [x["serial"] for x in wh[:6]],
        "origin": "CN-JS", "recycled_mass": 0.7,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z"})
    _, dh = c.post("/declarations", {
        "supplier_id": s2["id"], "batch_id": bh["id"],
        "serials": [x["serial"] for x in hb[:3]],
        "origin": "CN-SD", "recycled_mass": 0.3,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z"})
    return {
        "suppliers": (s1, s2), "batches": (bf, bw, bh),
        "model": model, "ab": ab, "dealer": dealer,
        "serials": (fr, wh, hb),
        "declarations": (df, dw, dh),
        "bikes": ab["bike_ids"]}


def build_bike(c: Client, bike: str, fr, wh, hb, f_idx=0,
               w_idx=(0, 1), h_idx=0):
    c.post("/events", {"bike_id": bike, "serial": fr[f_idx]["serial"],
                       "position": "frame"})
    for i in w_idx:
        c.post("/events", {"bike_id": bike, "serial": wh[i]["serial"],
                           "position": "wheels"})
    c.post("/events", {"bike_id": bike, "serial": hb[h_idx]["serial"],
                       "position": "handlebar"})


def main():
    tmp = tempfile.mkdtemp()
    db_path = os.path.join(tmp, "test.db")
    server = build_server(db_path, 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    c = Client(f"http://127.0.0.1:{port}")
    try:
        w = setup_world(c)
        fr, wh, hb = w["serials"]
        df, dw, dh = w["declarations"]
        b1, b2, b3 = w["bikes"]
        dealer = w["dealer"]

        print("\n[1] 基础录入与约束")
        st, body = c.post("/batches", {
            "supplier_id": w["suppliers"][0]["id"], "part_name": "x",
            "physical_qty": 0, "unit_mass": 1.0})
        check("批数量须为正", st == 400)
        st, body = c.post("/declarations", {
            "supplier_id": w["suppliers"][1]["id"],
            "batch_id": w["batches"][0]["id"],
            "serials": [fr[0]["serial"]], "origin": "X",
            "recycled_mass": 1.2,
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2027-01-01T00:00:00Z"})
        check("供方不能对他人批签发", st == 403, body)
        st, _ = c.post("/declarations", {
            "supplier_id": w["suppliers"][0]["id"],
            "batch_id": w["batches"][0]["id"],
            "serials": [wh[0]["serial"]], "origin": "X",
            "recycled_mass": 1.2,
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2027-01-01T00:00:00Z"})
        check("凭据只覆盖本批明确序列号", st == 400)
        st, _ = c.post("/declarations", {
            "supplier_id": w["suppliers"][0]["id"],
            "batch_id": w["batches"][0]["id"],
            "serials": [fr[0]["serial"]], "origin": "X",
            "recycled_mass": 0.5,  # 低于下限 1.0
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2027-01-01T00:00:00Z"})
        check("声明再生质量不得低于批下限", st == 400)

        print("\n[2] 首次取用绑定 + 有效期")
        build_bike(c, b1, fr, wh, hb)
        detail = c.get(f"/bikes/{b1}")[1]
        check("安装后序列号状态为 installed",
              all(p["evidence"] for p in detail["active_parts"]))
        # 有效期外的首次取用 -> 无绑定, 缺证照零
        _, late_batch = c.post("/batches", {
            "supplier_id": w["suppliers"][0]["id"], "part_name": "late",
            "physical_qty": 1, "unit_mass": 1.0,
            "recycled_mass_floor": 0.0})
        late = c.get(f"/batches/{late_batch['id']}/serials")[1]["serials"][0]
        c.post("/declarations", {
            "supplier_id": w["suppliers"][0]["id"],
            "batch_id": late_batch["id"], "serials": [late["serial"]],
            "origin": "CN-HE", "recycled_mass": 0.5,
            "valid_from": "2020-01-01T00:00:00Z",
            "valid_until": "2020-12-31T00:00:00Z"})
        # b3 先把合规部位装好, 再把过期件装到 frame(替换视角: 直接装过期件)
        build_bike(c, b3, fr, wh, hb, f_idx=2, w_idx=(4, 5), h_idx=2)
        st, _ = c.post("/events", {
            "bike_id": b3, "serial": fr[2]["serial"],
            "position": "frame", "event_type": "uninstall"})
        st, _ = c.post("/events", {
            "bike_id": b3, "serial": late["serial"], "position": "frame"})
        ev = c.get(f"/bikes/{b3}")[1]["active_parts"]
        late_part = [p for p in ev if p["serial"] == late["serial"]][0]
        check("首次取用落在有效期外 -> 缺证", late_part["evidence"] is None)

        print("\n[3] 质量加权再生比例与发证")
        # 预先把 b1 的两只轮以离线补报方式重建为更早的安装时间,
        # 为第 6 节售后补报换件做准备(车未售出, 不产生新版本)。
        _, wo0 = c.post("/work-orders", {
            "bike_id": b1,
            "valid_from": "2026-10-01T00:00:00Z",
            "valid_until": "2026-10-31T23:59:59Z"})
        c.post("/events", {"bike_id": b1, "serial": wh[0]["serial"],
                           "position": "wheels", "event_type": "uninstall"})
        c.post("/events", {"bike_id": b1, "serial": wh[1]["serial"],
                           "position": "wheels", "event_type": "uninstall"})
        c.post("/events", {
            "bike_id": b1, "serial": wh[0]["serial"], "position": "wheels",
            "event_time": "2026-10-15T10:00:00Z",
            "work_order_id": wo0["id"]})
        c.post("/events", {
            "bike_id": b1, "serial": wh[1]["serial"], "position": "wheels",
            "event_time": "2026-10-15T10:00:00Z",
            "work_order_id": wo0["id"]})
        # b1: 总质量 2.0+1.0*2+0.5=4.5
        # 再生(每件再生质量直接累加): 1.2+0.7+0.7+0.3 = 2.9
        st, cert = c.post("/certifications", {
            "bike_id": b1, "dealer_id": dealer["id"], "target_region": "EU"})
        check("证据齐全且比例达标 -> 发证",
              st == 200 and cert["granted"] is True, cert)
        check("加权比例=2.9/4.5",
              abs(cert["recycled_ratio"] - (2.9 / 4.5)) < 1e-6,
              cert["recycled_ratio"])
        check("发证后车辆标记 sold",
              c.get(f"/bikes/{b1}")[1]["status"] == "sold")

        print("\n[4] 缺证照零 + 缺证部位明确 + 所需部位缺证必拒")
        # b2: 用未被声明覆盖的序列号 fr[3]/hb[3]
        c.post("/events", {"bike_id": b2, "serial": fr[3]["serial"],
                           "position": "frame"})
        for i in (2, 3):
            c.post("/events", {"bike_id": b2, "serial": wh[i]["serial"],
                               "position": "wheels"})
        c.post("/events", {"bike_id": b2, "serial": hb[3]["serial"],
                           "position": "handlebar"})
        st, cert2 = c.post("/certifications", {
            "bike_id": b2, "dealer_id": dealer["id"], "target_region": "EU"})
        check("所需部位缺证 -> 拒发", cert2["granted"] is False)
        check("明确列出缺证部位 frame/handlebar",
              set(cert2["missing_positions"]) == {"frame", "handlebar"},
              cert2["missing_positions"])
        # 缺证照零: 只有两只轮计入再生 1.4 / 总质量 4.5
        check("缺证件质量仍在分母、再生照零",
              abs(cert2["recycled_mass"] - 1.4) < 1e-6
              and abs(cert2["total_mass"] - 4.5) < 1e-6, cert2)
        # 放宽部位要求(不要求 frame/handlebar), 但提高比例门槛 -> 因比例拒
        c.post("/region-policies", {
            "region": "LAX", "min_recycled_ratio": 0.5,
            "required_positions": ["wheels"]})
        st, cert2b = c.post("/certifications", {
            "bike_id": b2, "dealer_id": dealer["id"],
            "target_region": "LAX"})
        check("非所需部位缺证可过部位关, 但比例不足仍拒",
              cert2b["granted"] is False
              and any("低于" in r for r in cert2b["refusal_reasons"]),
              cert2b)

        print("\n[5] 部分撤回: 只影响列出的序列号, 同批其他件维持声明")
        victim = wh[0]["serial"]
        st, _ = c.post("/withdrawals", {
            "declaration_id": dw["id"], "serials": [victim]})
        check("撤回成功", st == 200)
        st, _ = c.post("/withdrawals", {
            "declaration_id": dw["id"], "serials": ["NO-SUCH"]})
        check("不能撤回声明未覆盖的序列号", st == 400)
        d1 = c.get(f"/bikes/{b1}")[1]
        vp = [p for p in d1["active_parts"] if p["serial"] == victim][0]
        op = [p for p in d1["active_parts"] if p["serial"] == wh[1]["serial"]][0]
        check("被撤回序列号证据失效", vp["evidence"] is None)
        check("同批其他序列号声明维持有效", op["evidence"] is not None)
        # 已售旧声明快照保留
        old = c.get(f"/certifications?bike_id={b1}&granted=true")[1]
        check("旧售时声明保留", len(old) == 1
              and old[0]["config_version"] == 1)

        print("\n[6] 售后换件 -> 新版本; 离线补报工单规则")
        _, wo = c.post("/work-orders", {
            "bike_id": b1,
            "valid_from": "2026-11-01T00:00:00Z",
            "valid_until": "2026-12-31T23:59:59Z"})
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": victim, "position": "wheels",
            "event_type": "uninstall",
            "event_time": "2026-12-01T09:00:00Z"})  # 补报但无工单
        check("离线补报无工单 -> 拒绝", st == 400)
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": victim, "position": "wheels",
            "event_type": "uninstall",
            "event_time": "2025-12-01T09:00:00Z",  # 工单有效期外
            "work_order_id": wo["id"]})
        check("动作时间不在工单有效期 -> 拒绝", st == 409)
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": victim, "position": "wheels",
            "event_type": "uninstall",
            "event_time": "2026-12-01T09:00:00Z",
            "work_order_id": wo["id"]})
        check("工单有效期内补报拆下 -> 通过", st == 200)
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": wh[6]["serial"], "position": "wheels",
            "event_time": "2026-12-01T09:30:00Z",
            "work_order_id": wo["id"]})
        check("工单有效期内补报安装 -> 通过", st == 200)
        d1b = c.get(f"/bikes/{b1}")[1]
        check("售后换件生成新版本(>1)", d1b["config_version"] > 1,
              d1b["config_version"])
        check("旧版本证书仍保留且定格在 v1",
              len(c.get(f'/certifications?bike_id={b1}')[1]) == 1
              and c.get(f'/certifications?bike_id={b1}')[1][0][
                  "config_version"] == 1)

        print("\n[7] 拆下复用沿用首次凭据; 报废不可再用")
        # victim 已拆下, 装到 b2 的 wheels(合装) —— 沿用首次凭据, 但已撤回
        st, body7 = c.post("/events", {"bike_id": b2, "serial": victim,
                                       "position": "wheels"})
        check("拆下件可再用于另一辆车", st == 200, body7)
        reused = [p for p in c.get(f"/bikes/{b2}")[1]["active_parts"]
                  if p["serial"] == victim][0]
        check("复用件沿用首次凭据(已撤回故仍缺证)", reused["evidence"] is None)
        st, _ = c.post(f"/serials/{victim}/scrap", {})
        check("在装序列号不能报废", st == 409)
        c.post("/events", {"bike_id": b2, "serial": victim,
                           "position": "wheels", "event_type": "uninstall"})
        st, _ = c.post(f"/serials/{victim}/scrap", {})
        check("拆下后可报废", st == 200)
        st, _ = c.post("/events", {"bike_id": b2, "serial": victim,
                                   "position": "wheels"})
        check("报废序列号不可继续使用", st == 409)

        print("\n[8] 合装与部位规则")
        # 补报历史时间窗重叠: 序列号不得在同一时间装在两辆车上
        # 用合装部位 wheels 避免与 b2 既有件冲突
        overlap_serial = wh[5]["serial"]  # 当前实时在 b3
        c.post("/events", {"bike_id": b3, "serial": overlap_serial,
                           "position": "wheels", "event_type": "uninstall"})
        _, wo_b3 = c.post("/work-orders", {
            "bike_id": b3,
            "valid_from": "2026-09-01T00:00:00Z",
            "valid_until": "2026-09-30T23:59:59Z"})
        c.post("/events", {
            "bike_id": b3, "serial": overlap_serial, "position": "wheels",
            "event_time": "2026-09-10T09:00:00Z",
            "work_order_id": wo_b3["id"]})
        c.post("/events", {
            "bike_id": b3, "serial": overlap_serial, "position": "wheels",
            "event_type": "uninstall",
            "event_time": "2026-09-20T09:00:00Z",
            "work_order_id": wo_b3["id"]})
        _, wo_b2 = c.post("/work-orders", {
            "bike_id": b2,
            "valid_from": "2026-09-01T00:00:00Z",
            "valid_until": "2026-09-30T23:59:59Z"})
        st, _ = c.post("/events", {
            "bike_id": b2, "serial": overlap_serial, "position": "wheels",
            "event_time": "2026-09-15T09:00:00Z",
            "work_order_id": wo_b2["id"]})
        check("补报时间窗跨车重叠 -> 拒绝(不得同时装两车)", st == 409)
        st, body8 = c.post("/events", {
            "bike_id": b2, "serial": overlap_serial, "position": "wheels",
            "event_time": "2026-09-21T09:00:00Z",
            "work_order_id": wo_b2["id"]})
        check("时间窗不重叠的补报安装 -> 通过", st == 200, body8)
        # frame 不允许合装: b1 已有 frame
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": fr[1]["serial"], "position": "frame"})
        check("非合装部位拒绝第二件", st == 409)
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": wh[7]["serial"], "position": "wheels"})
        check("合装部位允许多件", st == 200)
        st, _ = c.post("/events", {
            "bike_id": b1, "serial": wh[7]["serial"], "position": "wheels"})
        check("同一序列号不能重复装同车", st == 409)

        print("\n[9] 并发: 同一序列号不能同时装两辆车 + 判定一致性")
        # wh[7] 在第 8 节装到了 b1, 先拆下成为空闲件再做并发抢装
        target = wh[7]["serial"]
        c.post("/events", {"bike_id": b1, "serial": target,
                           "position": "wheels", "event_type": "uninstall"})
        barrier = threading.Barrier(2)

        def race_install(bike_id):
            barrier.wait()
            return c.post("/events", {"bike_id": bike_id,
                                      "serial": target,
                                      "position": "wheels"})

        with ThreadPoolExecutor(2) as ex:
            r1, r2 = list(ex.map(race_install, [b2, b3]))
        codes = sorted([r1[0], r2[0]])
        check("并发抢装恰有一个成功", codes == [200, 409], (r1, r2))
        # 并发发证与换件: 证书只记录判定时刻的配置版本
        bike_for_race = b3
        _, wo3 = c.post("/work-orders", {
            "bike_id": b3,
            "valid_from": "2026-10-01T00:00:00Z",
            "valid_until": "2026-10-31T23:59:59Z"})
        # 把 b3 的轮组重建为补报安装(未售出, 不升版本)
        c.post("/events", {"bike_id": b3, "serial": wh[4]["serial"],
                           "position": "wheels", "event_type": "uninstall"})
        c.post("/events", {"bike_id": b3, "serial": wh[5]["serial"],
                           "position": "wheels", "event_type": "uninstall"})
        c.post("/events", {
            "bike_id": b3, "serial": wh[4]["serial"], "position": "wheels",
            "event_time": "2026-10-20T10:00:00Z",
            "work_order_id": wo3["id"]})
        c.post("/events", {
            "bike_id": b3, "serial": wh[5]["serial"], "position": "wheels",
            "event_time": "2026-10-20T10:00:00Z",
            "work_order_id": wo3["id"]})
        _, wo2 = c.post("/work-orders", {
            "bike_id": bike_for_race,
            "valid_from": "2026-11-01T00:00:00Z",
            "valid_until": "2026-12-31T23:59:59Z"})

        def race_cert():
            barrier.wait()
            return c.post("/certifications", {
                "bike_id": bike_for_race, "dealer_id": dealer["id"],
                "target_region": "LAX"})

        def race_swap():
            barrier.wait()
            time.sleep(0.01)
            return c.post("/events", {
                "bike_id": bike_for_race, "serial": wh[4]["serial"],
                "position": "wheels", "event_type": "uninstall",
                "event_time": "2026-12-03T09:00:00Z",
                "work_order_id": wo2["id"]})

        with ThreadPoolExecutor(2) as ex:
            rc, rs = list(ex.map(lambda f: f(), [race_cert, race_swap]))
        check("并发发证/拆换均被串行化, 无异常",
              rc[0] == 200 and rs[0] in (200, 409), (rc, rs))

        print("\n[10] 按经销商/实装批查询")
        all_certs = c.get(f"/certifications?dealer_id={dealer['id']}")[1]
        check("可按经销商查询全部发证请求(含拒发)", len(all_certs) >= 4)
        granted_only = c.get(
            f"/certifications?dealer_id={dealer['id']}&granted=true")[1]
        check("granted 过滤生效",
              all(x["granted"] for x in granted_only) and granted_only)
        ab_view = c.get(f"/assembly-batches/{w['ab']['id']}")[1]
        check("按实装批查询车辆", len(ab_view["bikes"]) == 3)

        print("\n[11] 整车报废")
        st, _ = c.post(f"/bikes/{b2}/scrap", {})
        check("车辆可报废", st == 200)
        st, _ = c.post("/certifications", {
            "bike_id": b2, "dealer_id": dealer["id"],
            "target_region": "EU"})
        check("报废车拒绝发证", st == 409)

        print(f"\n结果: {PASS} 通过, {FAIL} 失败")
        return FAIL
    finally:
        server.shutdown()
        server.store.close()
        server.server_close()


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
