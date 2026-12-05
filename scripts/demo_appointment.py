"""备件保供预约全链路本地复跑演示。

链路: 套件登记 -> 确认预约(整套保供承诺) -> 并发承诺与库存保护 ->
领料(合规整套/工单绑定/占用) -> 既有入口守卫 -> 完工(原子整套换件、
关单、实装凭证) -> 取消归还 -> 查询 -> 重启续办与幂等重试。

一条命令完成(自动在临时 SQLite 上启动真实 HTTP 后端, 无需先开服务):

    python3 -I scripts/demo_appointment.py

也可以对已启动的服务手工演练:

    python3 -m bike_cert.http_app --port 8090 --db /tmp/appt.db
    python3 -I scripts/demo_appointment.py --base-url http://127.0.0.1:8090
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
    print(f"  [{'OK' if cond else 'FAIL'}] {title}"
          + (f"  <- {detail}" if not cond else ""))
    if not cond:
        FAILURES.append(title)


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None,
                    help="连接已运行的服务; 缺省则在临时库内启动")
    ap.add_argument("--db", default=None)
    args = ap.parse_args()

    server = None
    if args.base_url:
        c = Client(args.base_url.rstrip("/"))
        print(f"连接外部服务 {args.base_url}")
    else:
        db_path = args.db or os.path.join(
            tempfile.mkdtemp(prefix="appt_demo_"), "demo.db")
        server = build_server(db_path, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        c = Client(f"http://127.0.0.1:{server.server_address[1]}")
        print(f"已在临时数据库启动后端: {db_path}")

    try:
        section("1. 主数据: 供方/批号/款型部位(2 个非合装部位)/整车/门店")
        _, sup = c.post("/suppliers", {"name": "接头配套厂"})
        batches = {}

        def batch(name, qty):
            st, b = c.post("/batches", {
                "supplier_id": sup["id"], "part_name": name,
                "physical_qty": qty, "unit_mass": 0.8,
                "recycled_mass_floor": 0.1})
            assert st == 200, b
            batches[name] = b
            return b

        # 主套件用批: 每批 2 件; 紧俏批: 每批 2 件(单搭配, 第三张承诺必失败)
        for name in ("接头A1", "接头A2", "接头B1", "接头B2",
                     "紧俏C1", "紧俏C2"):
            batch(name, 2)
        batch("原车旧件", 16)
        _, model = c.post("/models", {"name": "城市通勤车-K2", "positions": [
            {"position": "front_joint", "allows_combined": False},
            {"position": "rear_joint", "allows_combined": False}]})
        _, ab = c.post("/assembly-batches",
                       {"model_id": model["id"], "size": 6})
        bikes = ab["bike_ids"]
        _, dealer = c.post("/dealers", {"name": "街口保供门店"})

        def serials(batch_id):
            return [x["serial"] for x in
                    c.get(f"/batches/{batch_id}/serials")[1]["serials"]]

        old_serials = serials(batches["原车旧件"]["id"])
        k = 0
        for bike in bikes:  # 每辆车两个部位各装一件在装旧件
            for pos in ("front_joint", "rear_joint"):
                st, r = c.post("/events", {
                    "bike_id": bike, "serial": old_serials[k],
                    "position": pos})
                assert st == 200, r
                k += 1
        s = {name: serials(b["id"]) for name, b in batches.items()}

        section("2. 品牌登记换件套件: 已登记搭配不可变, 新规格另登记套件")
        st, kit = c.post("/repair/kits", {
            "model_id": model["id"], "name": "前后接头整套保供套件",
            "combinations": [
                {"positions": {  # 搭配一
                    "front_joint": [batches["接头A1"]["id"]],
                    "rear_joint": [batches["接头A2"]["id"]]}},
                {"positions": {  # 搭配二
                    "front_joint": [batches["接头B1"]["id"]],
                    "rear_joint": [batches["接头B2"]["id"]]}}]})
        expect("主套件登记成功: 2 套搭配、覆盖 2 个非合装部位",
               st == 200 and len(kit["combinations"]) == 2
               and kit["positions"] == ["front_joint", "rear_joint"], kit)
        st, bad = c.post("/repair/kits", {
            "model_id": model["id"], "name": "单部位坏套件",
            "combinations": [{"positions": {
                "front_joint": [batches["接头A1"]["id"]]}}]})
        expect("单部位套件被拒(一个套件至少覆盖两个非合装部位)",
               st == 400 and bad["error"] == "kit_too_few_positions", bad)
        st, tight_kit = c.post("/repair/kits", {
            "model_id": model["id"], "name": "紧俏件单搭配套件",
            "combinations": [{"positions": {
                "front_joint": [batches["紧俏C1"]["id"]],
                "rear_joint": [batches["紧俏C2"]["id"]]}}]})
        expect("紧俏套件登记成功(单搭配, 每批 2 件)", st == 200, tight_kit)
        st, kit2 = c.post("/repair/kits", {
            "model_id": model["id"], "name": "新规格另一个套件",
            "combinations": [{"positions": {
                "front_joint": [batches["接头A1"]["id"],
                                batches["接头B1"]["id"]],
                "rear_joint": [batches["接头B2"]["id"]]}}]})
        expect("新规格登记为另一个套件, 原套件搭配保持不变",
               st == 200 and kit2["id"] != kit["id"]
               and len(c.get(f"/repair/kits/{kit['id']}")[1]
                       ["combinations"]) == 2)

        section("3. 确认预约: 确认即承诺整套有货; 无法同时兑现则拒绝")
        st, t0 = c.post("/repair/appointments", {
            "kit_id": tight_kit["id"], "bike_id": bikes[4],
            "dealer_id": dealer["id"], "business_id": "DEMO-T0"})
        expect("紧俏预约 T0 确认(待领料, 各部位快照在装旧件)",
               st == 200 and t0["status"] == "reserved"
               and all(p["old_serial"] for p in t0["parts"]), t0)
        st, t1 = c.post("/repair/appointments", {
            "kit_id": tight_kit["id"], "bike_id": bikes[5],
            "dealer_id": dealer["id"], "business_id": "DEMO-T1"})
        expect("紧俏预约 T1 确认(两套实物全部被承诺, 序列号不重复占用)",
               st == 200 and t1["status"] == "reserved", t1)
        st, bad = c.post("/repair/appointments", {
            "kit_id": tight_kit["id"], "bike_id": bikes[2],
            "dealer_id": dealer["id"], "business_id": "DEMO-T2"})
        expect("第三张承诺无法与既有承诺同时取齐 -> 拒绝",
               st == 409 and bad["error"] == "supply_not_guaranteed", bad)
        st, appt0 = c.post("/repair/appointments", {
            "kit_id": kit["id"], "bike_id": bikes[0],
            "dealer_id": dealer["id"], "business_id": "DEMO-APPT-0"})
        expect("车主预约 appt0 确认(待领料)",
               st == 200 and appt0["status_label"] == "待领料", appt0)
        st, appt1 = c.post("/repair/appointments", {
            "kit_id": kit["id"], "bike_id": bikes[1],
            "dealer_id": dealer["id"], "business_id": "DEMO-APPT-1"})
        expect("车1 预约 appt1 确认", st == 200
               and appt1["status"] == "reserved", appt1)
        st, bad = c.post("/repair/appointments", {
            "kit_id": kit["id"], "bike_id": bikes[0],
            "dealer_id": dealer["id"], "business_id": "DEMO-APPT-DUP"})
        expect("每辆车只能有一张未结束预约",
               st == 409 and bad["error"] == "appointment_already_open", bad)
        st, replay = c.post("/repair/appointments", {
            "kit_id": kit["id"], "bike_id": bikes[0],
            "dealer_id": dealer["id"], "business_id": "DEMO-APPT-0"})
        expect("确认请求丢失后同号重试返回原预约(不重复建单)",
               st == 200 and replay["id"] == appt0["id"])

        section("4. 保供承诺约束旧库存接口: 报废/挪用不得架空承诺")
        st, bad = c.post(f"/serials/{s['紧俏C1'][0]}/scrap", {})
        expect("报废承诺内实物会使预约无法兑现 -> 拒绝",
               st == 409 and bad["error"] == "appointment_promise_conflict",
               bad)
        _, free_model = c.post("/models", {"name": "自由车型", "positions": [
            {"position": "free_pos", "allows_combined": False}]})
        _, free_ab = c.post("/assembly-batches",
                            {"model_id": free_model["id"], "size": 1})
        st, bad = c.post("/events", {
            "bike_id": free_ab["bike_ids"][0],
            "serial": s["紧俏C2"][1], "position": "free_pos"})
        expect("私自安装拿走承诺库存同样被拒",
               st == 409 and bad["error"] == "appointment_promise_conflict",
               bad)
        _, spare_batch = c.post("/batches", {
            "supplier_id": sup["id"], "part_name": "无关备件",
            "physical_qty": 1, "unit_mass": 0.5})
        spare_serial = serials(spare_batch["id"])[0]
        st, r = c.post("/events", {
            "bike_id": free_ab["bike_ids"][0],
            "serial": spare_serial, "position": "free_pos"})
        expect("与承诺无关的库存操作照常放行(其他部位正常作业)",
               st == 200, r)

        section("5. 到店领料: 开放工单 + 整套序列号, 禁止跨搭配混装")
        _, wo0 = c.post("/work-orders", {
            "bike_id": bikes[0],
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2027-12-31T23:59:59Z"})
        st, bad = c.post(f"/repair/appointments/{appt0['id']}/pick", {
            "work_order_id": wo0["id"],
            "serials": {"front_joint": s["接头A1"][0],
                        "rear_joint": s["接头B2"][0]},
            "business_id": "DEMO-PICK-BAD"})
        expect("A1+B2 分属两套搭配 -> 混装拒绝(整车只能用一套搭配)",
               st == 409 and bad["error"] == "kit_combination_violation", bad)
        pick_payload = {
            "work_order_id": wo0["id"],
            "serials": {"front_joint": s["接头A1"][0],
                        "rear_joint": s["接头A2"][0]},
            "business_id": "DEMO-PICK-0"}
        st, picked = c.post(f"/repair/appointments/{appt0['id']}/pick",
                            pick_payload)
        expect("合规格整套领出: 状态=已领料, 绑定该工单",
               st == 200 and picked["status"] == "picked"
               and all(p["picked_combo_no"] == 1 for p in picked["parts"])
               and picked["work_order_id"] == wo0["id"], picked)
        st, replay = c.post(f"/repair/appointments/{appt0['id']}/pick",
                            pick_payload)
        expect("领料响应丢失后同号重试不会领出第二套",
               st == 200 and replay["id"] == picked["id"]
               and [p["picked_serial"] for p in replay["parts"]]
               == [p["picked_serial"] for p in picked["parts"]])
        st, bad = c.post("/events", {
            "bike_id": free_ab["bike_ids"][0],
            "serial": s["接头A1"][0], "position": "free_pos"})
        expect("已领实物另作他用被拒(只供该预约的该工单)",
               st == 409 and bad["error"] == "serial_held_by_appointment",
               bad)
        st, bad = c.post(f"/work-orders/{wo0['id']}/close", {})
        expect("已领料绑定工单不能经原入口关闭",
               st == 409 and bad["error"] == "appointment_work_order_busy",
               bad)
        st, bad = c.post(f"/bikes/{bikes[0]}/scrap", {})
        expect("预约车辆不能报废",
               st == 409 and bad["error"] == "appointment_open", bad)
        st, bad = c.post("/events", {
            "bike_id": bikes[0],
            "serial": appt0["parts"][0]["old_serial"],
            "position": "front_joint", "event_type": "uninstall"})
        expect("预约部位不能私自拆装(防绕过承诺)",
               st == 409 and bad["error"] == "appointment_position_locked",
               bad)

        section("6. 完工: 实际维修时间 + 原子整套拆旧装新 + 关单")
        complete_payload = {
            "repair_time": "2027-03-10T14:00:00Z",
            "business_id": "DEMO-COMPLETE-0"}
        st, done = c.post(f"/repair/appointments/{appt0['id']}/complete",
                          complete_payload)
        expect("完工成功: 状态=已完工, 绑定工单关闭",
               st == 200 and done["status"] == "completed"
               and done["status_label"] == "已完工"
               and done["work_order"]["status"] == "closed", done)
        st, replay = c.post(f"/repair/appointments/{appt0['id']}/complete",
                            complete_payload)
        expect("完工重试幂等, 不会再次换件",
               st == 200 and replay["id"] == done["id"])
        evs = c.get(f"/work-orders/{wo0['id']}/events")[1]["events"]
        expect("2 拆 2 装全部记在该工单下(遵守既有拆装规则与有效期)",
               len(evs) == 4 and all(e["work_order_id"] == wo0["id"]
                                     for e in evs), evs)
        bike0 = c.get(f"/bikes/{bikes[0]}")[1]
        mounted = {p["position"]: p["serial"] for p in bike0["active_parts"]}
        expect("实装凭证可经既有 GET /bikes 接口查到",
               mounted["front_joint"] == s["接头A1"][0]
               and mounted["rear_joint"] == s["接头A2"][0], mounted)
        # 失败原子性: 窄工单 + 维修时间超出有效期 -> 回滚无半套/无关单
        st, wo_narrow = c.post("/work-orders", {
            "bike_id": bikes[4],
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2026-02-01T00:00:00Z"})
        st, pk_t0 = c.post(f"/repair/appointments/{t0['id']}/pick", {
            "work_order_id": wo_narrow["id"],
            "serials": {"front_joint": s["紧俏C1"][0],
                        "rear_joint": s["紧俏C2"][0]},
            "business_id": "DEMO-PICK-T0"})
        expect("紧俏预约 T0 领用到窄工单", st == 200
               and pk_t0["status"] == "picked", pk_t0)
        st, bad = c.post(f"/repair/appointments/{t0['id']}/complete", {
            "repair_time": "2027-03-10T14:00:00Z",
            "business_id": "DEMO-COMPLETE-BAD"})
        expect("维修时间超出工单有效期拒绝完工",
               st == 409 and bad["error"] == "work_order_not_effective",
               bad)
        rollback = c.get(f"/repair/appointments/{t0['id']}")[1]
        expect("失败后无半套/无关单/无完工: 仍已领料、工单仍开放、零条拆装",
               rollback["status"] == "picked"
               and rollback["work_order"]["status"] == "open"
               and len(c.get(f"/work-orders/{wo_narrow['id']}/events")[1]
                       ["events"]) == 0, rollback)

        section("7. 未完工可取消; 已领整套随取消归还库存")
        cancel_payload = {"business_id": "DEMO-CANCEL-T0",
                          "reason": "配件型号待复核"}
        st, cancelled = c.post(f"/repair/appointments/{t0['id']}/cancel",
                               cancel_payload)
        expect("已领料预约取消: 状态=已取消, 已领实物清空",
               st == 200 and cancelled["status"] == "cancelled"
               and all(p["picked_serial"] is None for p in cancelled["parts"]),
               cancelled)
        returned = c.get(
            f"/batches/{batches['紧俏C1']['id']}/serials")[1]["serials"]
        expect("归还实物恢复 in_stock, 可再次参与保供分配",
               any(r["serial"] == s["紧俏C1"][0]
                   and r["status"] == "in_stock" for r in returned))
        st, replay = c.post(f"/repair/appointments/{t0['id']}/cancel",
                            cancel_payload)
        expect("取消同号重试返回原结果(幂等)",
               st == 200 and replay["id"] == cancelled["id"])
        # 车1 领出搭配二后取消, 凑齐"已领料"看板状态
        _, wo1 = c.post("/work-orders", {
            "bike_id": bikes[1],
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_until": "2027-12-31T23:59:59Z"})
        st, pk1 = c.post(f"/repair/appointments/{appt1['id']}/pick", {
            "work_order_id": wo1["id"],
            "serials": {"front_joint": s["接头B1"][0],
                        "rear_joint": s["接头B2"][0]},
            "business_id": "DEMO-PICK-1"})
        expect("车1 领出搭配二整套(已领料)",
               st == 200 and pk1["status"] == "picked", pk1)
        # T1 仍待领料; 看板至此覆盖 待领料/已领料/已完工/已取消 四态

        section("8. 查询: 门店看板(状态 + 已领实物 + 过滤)")
        rows = c.get("/repair/appointments")[1]
        for r in rows:
            picked_serials = [p["picked_serial"] for p in r["parts"]
                              if p["picked_serial"]]
            print(f"  - 预约 {r['id'][:8]} 车辆 {r['bike_id'][:8]} "
                  f"{r['status_label']} 已领实物={picked_serials or '-'}")
        expect("看板覆盖待领料/已领料/已完工/已取消四种状态",
               {"reserved", "picked", "completed", "cancelled"}
               <= {r["status"] for r in rows})
        reserved = c.get("/repair/appointments?status=reserved")[1]
        expect("按状态过滤待领料",
               reserved and all(r["status"] == "reserved" for r in reserved))
        one = c.get(f"/repair/appointments/{done['id']}")[1]
        expect("详情含套件/经销商/工单/各部位原件与领件快照",
               one["kit"]["name"] == "前后接头整套保供套件"
               and one["work_order"]["status"] == "closed"
               and all(p["old_serial"] for p in one["parts"]))

        if server is not None:
            section("9. 重启进程内后端(同一 SQLite 文件): 可查可续办")
            before = {r["id"]: (r["status"], r["work_order_id"])
                      for r in c.get("/repair/appointments")[1]}
            server.shutdown()
            server.store.close()
            server.server_close()
            server = build_server(db_path, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            c = Client(f"http://127.0.0.1:{server.server_address[1]}")
            after = {r["id"]: (r["status"], r["work_order_id"])
                     for r in c.get("/repair/appointments")[1]}
            expect("重启后预约状态与工单绑定完整保留", before == after)
            st, replay = c.post(
                f"/repair/appointments/{appt0['id']}/complete",
                complete_payload)
            expect("重启后完工幂等重放仍返回原结果(不重复换件)",
                   st == 200 and replay["id"] == done["id"])
            # 续办车1: 重启前已领料, 重启后直接完工关单
            st, done1 = c.post(
                f"/repair/appointments/{appt1['id']}/complete",
                {"repair_time": "2027-03-11T09:00:00Z",
                 "business_id": "DEMO-COMPLETE-1"})
            expect("重启后已领料预约可继续完工并关单", st == 200
                   and done1["status"] == "completed"
                   and done1["work_order"]["status"] == "closed", done1)
            bike1 = c.get(f"/bikes/{bikes[1]}")[1]
            mounted1 = {p["position"]: p["serial"]
                        for p in bike1["active_parts"]}
            expect("车1 实装为领出的搭配二实物(未被重复拆装)",
                   mounted1["front_joint"] == s["接头B1"][0]
                   and mounted1["rear_joint"] == s["接头B2"][0], mounted1)
            print("\n  重启续办验证通过: 预约/占用/幂等记录全部持久化。")

        section(f"演示完成: {CHECKS} 项断言, 失败 {len(FAILURES)} 项")
        if FAILURES:
            print("失败项: " + ", ".join(FAILURES))
            return 1
        print("全部通过。接口与错误码详见 README「备件保供预约」。")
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
