"""本地复跑脚本: 通过 HTTP 接口完成录入 -> 发证 -> 撤回 -> 换件 -> 查询全链路。

用法:
  python3 -m bike_cert.http_app --port 8090 --db /tmp/demo.db &
  python3 scripts/demo.py --port 8090
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request


def call(method: str, url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    base = f"http://127.0.0.1:{args.port}"

    def show(title: str, obj: dict) -> dict:
        print(f"\n===== {title} =====")
        print(json.dumps(obj, ensure_ascii=False, indent=2))
        return obj

    # 1. 供方与零件批 (实物数量 / 单位质量 / 再生质量下限)
    s1 = call("POST", f"{base}/suppliers", {"name": "华北车架厂"})
    s2 = call("POST", f"{base}/suppliers", {"name": "江南轮组厂"})
    s3 = call("POST", f"{base}/suppliers", {"name": "平原车把厂"})
    b_frame = call("POST", f"{base}/batches", {
        "supplier_id": s1["id"], "part_name": "铝合金车架",
        "physical_qty": 2, "unit_mass": 2.0,
        "recycled_mass_floor": 1.0})
    b_wheel = call("POST", f"{base}/batches", {
        "supplier_id": s2["id"], "part_name": "轮组",
        "physical_qty": 6, "unit_mass": 1.0,
        "recycled_mass_floor": 0.3})
    b_bar = call("POST", f"{base}/batches", {
        "supplier_id": s3["id"], "part_name": "车把",
        "physical_qty": 2, "unit_mass": 0.5,
        "recycled_mass_floor": 0.1})

    # 2. 款型: 车架/车把不可合装, 轮组允许合装件
    model = call("POST", f"{base}/models", {
        "name": "城市车-A",
        "positions": [
            {"position": "frame", "allows_combined": False},
            {"position": "wheels", "allows_combined": True},
            {"position": "handlebar", "allows_combined": False}]})

    # 3. 装成整车的实装批
    ab = call("POST", f"{base}/assembly-batches",
              {"model_id": model["id"], "size": 2})
    bike1, bike2 = ab["bike_ids"]

    # 4. 经销商与目标地区政策 (最低再生比例 + 所需部位声明)
    dealer = call("POST", f"{base}/dealers",
                  {"name": "京城车行", "target_region": "CN-BJ"})
    call("POST", f"{base}/region-policies", {
        "region": "CN-BJ", "min_recycled_ratio": 0.3,
        "required_positions": ["frame", "wheels", "handlebar"]})

    # 5. 供方对自己的批、指定数量、有效期、明确序列号签发声明
    f = call("GET", f"{base}/batches/{b_frame['id']}/serials")["serials"]
    w = call("GET", f"{base}/batches/{b_wheel['id']}/serials")["serials"]
    h = call("GET", f"{base}/batches/{b_bar['id']}/serials")["serials"]
    d_frame = call("POST", f"{base}/declarations", {
        "supplier_id": s1["id"], "batch_id": b_frame["id"],
        "serials": [f[0]["serial"]],          # 只覆盖 bike1 的车架
        "origin": "中国-河北", "recycled_mass": 1.4,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z"})
    d_wheel = call("POST", f"{base}/declarations", {
        "supplier_id": s2["id"], "batch_id": b_wheel["id"],
        "serials": [s["serial"] for s in w[:4]],
        "origin": "中国-江苏", "recycled_mass": 0.6,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z"})
    call("POST", f"{base}/declarations", {
        "supplier_id": s3["id"], "batch_id": b_bar["id"],
        "serials": [h[0]["serial"]],          # 只覆盖 bike1 的车把
        "origin": "中国-山东", "recycled_mass": 0.25,
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": "2027-01-01T00:00:00Z"})

    # 6. 装车: bike1 全证据; bike2 车架/车把无声明(缺证)
    call("POST", f"{base}/events",
         {"bike_id": bike1, "serial": f[0]["serial"], "position": "frame"})
    for s in (w[0], w[1]):
        call("POST", f"{base}/events",
             {"bike_id": bike1, "serial": s["serial"],
              "position": "wheels"})
    call("POST", f"{base}/events",
         {"bike_id": bike1, "serial": h[0]["serial"],
          "position": "handlebar"})
    call("POST", f"{base}/events",
         {"bike_id": bike2, "serial": f[1]["serial"], "position": "frame"})
    for s in (w[2], w[3]):
        call("POST", f"{base}/events",
             {"bike_id": bike2, "serial": s["serial"],
              "position": "wheels"})
    call("POST", f"{base}/events",
         {"bike_id": bike2, "serial": h[1]["serial"],
          "position": "handlebar"})

    # 7. 发证请求
    cert1 = call("POST", f"{base}/certifications",
                 {"bike_id": bike1, "dealer_id": dealer["id"],
                  "target_region": "CN-BJ"})
    show("bike1 发证(应通过, 质量加权比例)", cert1)
    cert2 = call("POST", f"{base}/certifications",
                 {"bike_id": bike2, "dealer_id": dealer["id"],
                  "target_region": "CN-BJ"})
    show("bike2 发证(应拒发: 需要声明的部位缺证, 缺证照零计)", cert2)

    # 8. 供方只撤回一个具体序列号: 同批其他件不受影响, 旧售时声明保留
    withdrawn_serial = w[0]["serial"]
    call("POST", f"{base}/withdrawals", {
        "declaration_id": d_wheel["id"],
        "serials": [withdrawn_serial], "reason": "抽检文件瑕疵"})
    show("撤回后 bike1 新判定(该轮缺证, 旧声明快照仍保留)",
         call("GET", f"{base}/bikes/{bike1}/certifiability?region=CN-BJ"))
    show("bike2 的另一只轮仍持有同批声明, 不受撤回影响",
         call("GET", f"{base}/bikes/{bike2}"))

    # 9. 售出后离线补报换件: 需当时有效工单; 生成新车配置版本
    wo = call("POST", f"{base}/work-orders", {
        "bike_id": bike1,
        "valid_from": "2026-11-01T00:00:00Z",
        "valid_until": "2026-12-31T23:59:59Z"})
    r1 = call("POST", f"{base}/events", {
        "bike_id": bike1, "serial": withdrawn_serial,
        "position": "wheels", "event_type": "uninstall",
        "event_time": "2026-12-01T10:00:00Z",
        "work_order_id": wo["id"]})
    r2 = call("POST", f"{base}/events", {
        "bike_id": bike1, "serial": w[4]["serial"],
        "position": "wheels", "event_time": "2026-12-01T10:05:00Z",
        "work_order_id": wo["id"]})
    show("无工单离线补报(应被拒)", call("POST", f"{base}/events", {
        "bike_id": bike1, "serial": w[5]["serial"],
        "position": "wheels",
        "event_time": "2026-12-02T10:00:00Z"}))
    show("换件后 bike1 (config_version=2, 旧声明仍挂在 v1)",
         call("GET", f"{base}/bikes/{bike1}"))

    # 10. 拆下件再装另一辆车: 复用沿用首次凭据, 撤回状态跟随序列号
    call("POST", f"{base}/events",
         {"bike_id": bike2, "serial": withdrawn_serial,
          "position": "wheels"})
    show("复用件装到 bike2 (证据已撤回 -> 缺证)",
         call("GET", f"{base}/bikes/{bike2}"))

    # 11. 经销商查询
    show("经销商全部发证/拒发记录",
         call("GET", f"{base}/certifications?dealer_id={dealer['id']}"))
    show("仅已发证书",
         call("GET", f"{base}/certifications"
                     f"?dealer_id={dealer['id']}&granted=true"))
    show("实装批查询", call("GET", f"{base}/assembly-batches/{ab['id']}"))


if __name__ == "__main__":
    main()
