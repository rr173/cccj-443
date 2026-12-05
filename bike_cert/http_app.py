"""标准库实现的 HTTP 后端, 可本地直接复跑。

启动: python3 -m bike_cert.http_app --port 8080 --db /tmp/bike.db
"""
from __future__ import annotations

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .db import ApiError, Store
from .warranty import WarrantyService
from .appointment import AppointmentService
from .recall import RecallService


def _match(pattern: str, path: str) -> dict[str, str] | None:
    rx = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern)
    m = re.fullmatch(rx, path)
    return m.groupdict() if m else None


class Handler(BaseHTTPRequestHandler):
    server_version = "BikeCert/1.0"

    # ------------------------------------------------------------ 基础工具
    def _send(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "bad_json", "请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "请求体必须是 JSON 对象")
        return data

    def _query(self) -> dict[str, str]:
        q = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in q.items()}

    def log_message(self, fmt: str, *args) -> None:  # 静音默认日志
        return

    # ------------------------------------------------------------ 路由
    def do_GET(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path
            store: Store = self.server.store  # type: ignore[attr-defined]
            q = self._query()

            if path == "/health":
                return self._send(200, {"status": "ok"})

            w: WarrantyService = self.server.warranty  # type: ignore[attr-defined]
            ap: AppointmentService = self.server.appointment  # type: ignore[attr-defined]
            rc: RecallService = self.server.recall  # type: ignore[attr-defined]

            m = _match("/work-orders/{wid}/events", path)
            if m:
                return self._send(200, w.list_work_order_events(m["wid"]))

            m = _match("/work-orders/{wid}", path)
            if m:
                return self._send(200, w.get_work_order(m["wid"]))

            if path == "/warranty/group-rules":
                return self._send(200, w.list_group_rules(q.get("month")))

            if path == "/warranty/reconciliation":
                return self._send(200, w.reconciliation(q.get("month")))

            if path == "/warranty/claims":
                return self._send(200, w.list_claims(
                    q.get("month"), q.get("supplier_id"),
                    q.get("dealer_id"), q.get("status")))

            m = _match("/warranty/claims/{cid}", path)
            if m:
                return self._send(200, w.get_claim(m["cid"]))

            if path == "/warranty/statements":
                return self._send(200, w.list_statements(
                    q.get("month"), q.get("payer_type"),
                    q.get("payer_id"), q.get("status")))

            m = _match("/warranty/statements/{sid}", path)
            if m:
                return self._send(200, w.get_statement(m["sid"]))

            m = _match("/bikes/{bike_id}", path)
            if m:
                return self._send(200, store.bike_detail(m["bike_id"]))

            m = _match("/bikes/{bike_id}/certifiability", path)
            if m:
                region = q.get("region")
                ratio = None
                if "min_recycled_ratio" in q:
                    ratio = float(q["min_recycled_ratio"])
                required = q.get("required_positions", "").split(",") \
                    if q.get("required_positions") else None
                return self._send(200, store.certifiability(
                    m["bike_id"], region, ratio, required))

            m = _match("/assembly-batches/{abid}", path)
            if m:
                return self._send(200, store.list_assembly_batch(m["abid"]))

            if path == "/certifications":
                granted = None
                if "granted" in q:
                    granted = 1 if q["granted"].lower() in ("1", "true") else 0
                return self._send(200, store.list_certifications(
                    q.get("dealer_id"), q.get("bike_id"), granted))

            m = _match("/batches/{bid}/serials", path)
            if m:
                return self._send(200, store.list_serials(m["bid"]))

            m = _match("/batches/{bid}/declarations", path)
            if m:
                return self._send(200, store.list_declarations(m["bid"]))

            # 备件保供预约
            if path == "/repair/kits":
                return self._send(200, ap.list_kits(q.get("model_id")))

            m = _match("/repair/kits/{kid}", path)
            if m:
                return self._send(200, ap.get_kit(m["kid"]))

            if path == "/repair/appointments":
                return self._send(200, ap.list_appointments(
                    q.get("bike_id"), q.get("dealer_id"), q.get("status")))

            m = _match("/repair/appointments/{aid}", path)
            if m:
                return self._send(200, ap.get_appointment(m["aid"]))

            # 安全召回: 查询
            if path == "/recalls":
                return self._send(200, rc.list_recalls())

            if path == "/recall-bikes":
                releasable = None
                if "releasable" in q:
                    releasable = q["releasable"].lower() in ("1", "true", "yes")
                return self._send(200, rc.list_recall_bikes(
                    q.get("recall_id"), q.get("bike_id"),
                    q.get("dealer_id"), releasable))

            # 兼容别名: /recalls/bikes 看板(须在 /recalls/{rid} 匹配之前)
            if path == "/recalls/bikes":
                releasable = None
                if "releasable" in q:
                    releasable = q["releasable"].lower() in ("1", "true", "yes")
                return self._send(200, rc.list_recall_bikes(
                    q.get("recall_id"), q.get("bike_id"),
                    q.get("dealer_id"), releasable))

            m = _match("/recalls/{rid}", path)
            if m:
                return self._send(200, rc.get_recall(m["rid"]))

            m = _match("/bikes/{bike_id}/recall-status", path)
            if m:
                return self._send(200, rc.bike_status(m["bike_id"]))

            m = _match("/bikes/{bike_id}/recall", path)
            if m:
                return self._send(200, rc.bike_status(m["bike_id"]))

            raise ApiError(404, "not_found", f"无此路径: {path}")
        except ApiError as e:
            self._send(e.status, e.to_dict())
        except ValueError as e:
            self._send(400, {"error": "bad_query", "message": str(e)})
        except Exception as e:  # pragma: no cover
            self._send(500, {"error": "internal", "message": str(e)})

    def do_POST(self) -> None:  # noqa: N802
        try:
            path = urlparse(self.path).path
            store: Store = self.server.store  # type: ignore[attr-defined]
            w: WarrantyService = self.server.warranty  # type: ignore[attr-defined]
            ap: AppointmentService = self.server.appointment  # type: ignore[attr-defined]
            rc: RecallService = self.server.recall  # type: ignore[attr-defined]
            data = self._body()

            routes = {
                "/suppliers": lambda: store.create_supplier(data),
                "/batches": lambda: store.create_batch(data),
                "/models": lambda: store.create_model(data),
                "/assembly-batches":
                    lambda: store.create_assembly_batch(data),
                "/dealers": lambda: store.create_dealer(data),
                "/region-policies": lambda: store.upsert_region_policy(data),
                "/declarations": lambda: store.issue_declaration(data),
                "/withdrawals": lambda: store.withdraw_evidence(data),
                "/work-orders": lambda: store.create_work_order(data),
                "/events": lambda: store.report_event(data),
                "/certifications":
                    lambda: store.request_certification(data),
                # 保修结算
                "/warranty/group-rules":
                    lambda: w.register_group_rule(data),
                "/warranty/claims": lambda: w.submit_claim(data),
                "/warranty/statements": lambda: w.issue_statement(data),
                # 备件保供预约
                "/repair/kits": lambda: ap.register_kit(data),
                "/repair/appointments":
                    lambda: ap.confirm_appointment(data),
                # 安全召回: 发布
                "/recalls": lambda: rc.publish(data),
            }
            if path in routes:
                result = routes[path]()
                return self._send(200, result)

            m = _match("/warranty/claims/{cid}/{action}", path)
            if m:
                action = m["action"]
                if action == "approve":
                    result = w.approve_claim(m["cid"], data)
                elif action == "correct":
                    result = w.correct_claim(m["cid"], data)
                elif action == "revoke":
                    result = w.revoke_claim(m["cid"], data)
                else:
                    raise ApiError(404, "not_found",
                                   f"未知索赔动作: {action}")
                return self._send(200, result)

            m = _match("/warranty/statement-lines/{lid}/receipts", path)
            if m:
                return self._send(
                    200, w.register_receipt(m["lid"], data))

            m = _match("/work-orders/{wid}/close", path)
            if m:
                return self._send(200, store.close_work_order(m["wid"]))

            m = _match("/serials/{serial}/scrap", path)
            if m:
                return self._send(200, store.scrap_serial(m["serial"]))

            m = _match("/bikes/{bike_id}/scrap", path)
            if m:
                return self._send(200, store.scrap_bike(m["bike_id"]))

            m = _match("/repair/appointments/{aid}/{action}", path)
            if m:
                action = m["action"]
                # 显式取字符串, 避免任何路由匹配产物被当作参数整体传入
                aid = str(m["aid"])
                if action == "pick":
                    result = ap.pick_parts(aid, data)
                elif action == "cancel":
                    result = ap.cancel_appointment(aid, data)
                elif action == "complete":
                    result = ap.complete_appointment(aid, data)
                else:
                    raise ApiError(404, "not_found",
                                   f"未知预约动作: {action}")
                return self._send(200, result)

            # 安全召回: 追加范围
            m = _match("/recalls/{rid}/append", path)
            if m:
                return self._send(200, rc.append(str(m["rid"]), data))

            # 安全召回: 实物检测处置(合格解除本单隔离 / 报废终止)
            m = _match("/recalls/{rid}/items/{serial}/inspect", path)
            if m:
                return self._send(200, rc.inspect_item(
                    str(m["rid"]), str(m["serial"]), data))

            m = _match("/recalls/{rid}/items/{serial}/scrap", path)
            if m:
                return self._send(200, rc.scrap_item(
                    str(m["rid"]), str(m["serial"]), data))

            m = _match("/recalls/{rid}/items/{serial}/resolve", path)
            if m:
                disposition = data.get("disposition")
                if disposition == "passed" or data.get("passed") is True:
                    result = rc.inspect_item(
                        str(m["rid"]), str(m["serial"]), data)
                elif disposition == "scrapped":
                    result = rc.scrap_item(
                        str(m["rid"]), str(m["serial"]), data)
                else:
                    raise ApiError(
                        400, "bad_disposition",
                        "disposition 仅支持 passed/scrapped")
                return self._send(200, result)

            # 安全召回: 车架复验合格提交
            m = _match("/recalls/{rid}/reinspections", path)
            if m:
                return self._send(200, rc.submit_reinspection(
                    str(m["rid"]), data))

            # 安全召回: 交车放行(综合所有召回单)
            m = _match("/bikes/{bike_id}/recall-release", path)
            if m:
                return self._send(200, rc.release_bike(
                    str(m["bike_id"]), data))

            # ---- 兼容路由别名(与上面的规范路由同一服务方法/同一幂等域) ----
            m = _match("/bikes/{bike_id}/release", path)
            if m:
                return self._send(200, rc.release_bike(
                    str(m["bike_id"]), data))

            m = _match("/bikes/{bike_id}/recall-reinspections", path)
            if m:
                rid_alias = data.get("recall_id")
                if not isinstance(rid_alias, str) or not rid_alias:
                    raise ApiError(400, "missing_field",
                                   "recall_id 必填(别名路由)")
                return self._send(200, rc.submit_reinspection(
                    rid_alias, data))

            m = _match("/recalls/{rid}/serials/{serial}/inspect", path)
            if m:
                return self._send(200, rc.inspect_item(
                    str(m["rid"]), str(m["serial"]), data))

            m = _match("/recalls/{rid}/serials/{serial}/scrap", path)
            if m:
                return self._send(200, rc.scrap_item(
                    str(m["rid"]), str(m["serial"]), data))

            m = _match("/recalls/{rid}/inspections", path)
            if m:
                return self._send(200, rc.submit_reinspection(
                    str(m["rid"]), data))

            raise ApiError(404, "not_found", f"无此路径: {path}")
        except ApiError as e:
            self._send(e.status, e.to_dict())
        except Exception as e:  # pragma: no cover
            self._send(500, {"error": "internal", "message": str(e)})


def build_server(db_path: str, port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.store = Store(db_path)  # type: ignore[attr-defined]
    server.warranty = WarrantyService(server.store)  # type: ignore[attr-defined]
    server.appointment = AppointmentService(server.store)  # type: ignore[attr-defined]
    # 召回服务最后装配: 向 Store 注册隔离守卫, 并复用预约 CSP 做联动级联
    server.recall = RecallService(  # type: ignore[attr-defined]
        server.store, server.appointment)
    return server


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default="/tmp/bike_cert.db")
    args = ap.parse_args()
    server = build_server(args.db, args.port)
    actual = server.server_address[1]
    print(f"BikeCert 后端已启动: http://127.0.0.1:{actual}  数据库={args.db}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.store.close()  # type: ignore[attr-defined]
        server.server_close()


if __name__ == "__main__":
    main()
