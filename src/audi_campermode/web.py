"""Internal dashboard, vehicle operations and Audi authorization entry."""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import secrets
import socket
from urllib.parse import urlsplit, parse_qs

from .auth0 import auth_status
from .login_web import LoginFlow
from .market import ConnectionFailure
from .status_messages import describe


def configured_origins(port, vpn_hosts, https_origin):
    origins = {f"{host}:{port}": f"http://{host}:{port}" for host in ("localhost", "127.0.0.1")}
    networks = tuple(IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12",
                                                     "192.168.0.0/16", "100.64.0.0/10"))
    for host in vpn_hosts:
        address = IPv4Address(host)
        if not any(address in network for network in networks):
            raise ValueError("vpn_host_must_be_private")
        origins[f"{address}:{port}"] = f"http://{address}:{port}"
    if https_origin:
        parsed = urlsplit(https_origin)
        if (parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.isascii()
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            raise ValueError("invalid_https_origin")
        origin = f"https://{parsed.hostname}"
        origins[parsed.hostname] = origin
        origins[f"{parsed.hostname}:443"] = origin
    return origins


def build_handler(service, directory, origins, *, audi_enabled=False, vehicle=None, connect=None):
    if (service is None) == (vehicle is None):
        raise ValueError("exactly_one_backend_required")
    csrf = secrets.token_urlsafe(32)
    page = Path(__file__).with_name("dashboard.html" if vehicle is not None else "simulation.html").read_text(encoding='utf-8')
    login = (connect.login if connect is not None else LoginFlow(directory)) if audi_enabled else None

    class Handler(BaseHTTPRequestHandler):
        server_version = "CamperMode"
        timeout = 10

        def log_message(self, *_):
            pass

        def respond(self, status, body, content_type="application/json", cookie=None, location=None):
            if not isinstance(body, str):
                body = json.dumps(body, ensure_ascii=False, allow_nan=False)
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(data)

        def origin(self):
            return origins.get(self.headers.get("Host", "").lower())

        def status(self):
            if connect is not None:
                state = connect.status()
                return {"connect": state, "csrf": csrf, "audi": state['audi'],
                        "vehicle": state.get('vehicle'),
                        **(service.status() if service is not None else {"backend": "audi", "market": "TW/zh"})}
            try:
                audi = auth_status(directory) if vehicle is not None else {}
            except (OSError, ValueError, TypeError, KeyError):
                audi = {"unavailable": True}
            mode = service.status() if service is not None else {"backend": "audi", "market": "TW/zh"}
            return {**mode, "connect": connect.status() if connect else None, "csrf": csrf, "audi": audi,
                    "vehicle": vehicle.status() if vehicle is not None else None}

        def login_request(self, action):
            if login is None:
                return self.respond(503, '<p>此服務未啟用 Audi 登入。</p><a href="/">返回面板</a>', "text/html")
            try:
                return action()
            except ConnectionFailure as error:
                message = {
                    "runtime_already_running": "有車輛操作進行中。結束後請重新開始 Audi 登入。",
                    "access_denied": "Audi 拒絕這次授權。可從此頁重新開始。",
                    "account_reset_incomplete": "帳號重設未完成，請返回面板再次重設。",
                }.get(error.code, "Audi 登入未完成。請重新開啟官方登入。")
                return login.page(self, message, 409)
            except (OSError, ValueError, TypeError, KeyError):
                return self.respond(400, '<p>無法處理這次登入。</p><a href="/audi">返回 Audi 帳號</a>', "text/html")

        def do_GET(self):
            origin = self.origin()
            if origin is None:
                return self.respond(400, {"error": "host_not_allowed"})
            url = urlsplit(self.path)
            if url.path == "/health":
                return self.respond(200, {"ok": True})
            if url.path == "/":
                return self.respond(200, page, "text/html")
            if url.path == "/audi":
                return self.login_request(lambda: login.page(self))
            if url.path == "/audi/start":
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    return self.respond(403, {"error": "cross_origin_denied"})
                return self.login_request(lambda: login.begin(self, origin))
            if url.path == "/myaudi-callback" and origin == "http://localhost:8080":
                return self.login_request(lambda: login.finish(self, url.query, loopback=True))
            if url.path == '/api/vehicle/snapshot' and connect is not None and vehicle is not None:
                if self.headers.get('Sec-Fetch-Site') == 'cross-site' or self.headers.get('Origin') not in (None, origin):
                    return self.respond(403, {'error':'cross_origin_denied'})
                try:
                    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=2)
                    if set(query) - {'snapshot_id','cursor'} or any(len(v) != 1 for v in query.values()):
                        raise ValueError('invalid_request')
                    snapshot_id = query.get('snapshot_id', [connect.snapshots.latest_id()])[0]
                    cursor = query.get('cursor', [None])[0]
                    return self.respond(200, connect.snapshots.get(snapshot_id, cursor, audience="ui"))
                except ValueError as error:
                    return self.respond(404 if str(error)=='snapshot_expired' else 400, {'error':'snapshot_unavailable' if str(error)=='snapshot_expired' else 'invalid_request'})
                except Exception:
                    return self.respond(503, {'error':'snapshot_unavailable'})
            if url.path == "/api/status":
                try:
                    return self.respond(200, self.status())
                except Exception:
                    return self.respond(503, {"error": "status_unavailable"})
            return self.respond(404, {"error": "not_found"})

        def do_POST(self):
            origin = self.origin()
            source = self.headers.get("Origin")
            if origin is None or self.headers.get("Sec-Fetch-Site") == "cross-site" or source not in (None, "null", origin):
                return self.respond(403, {"error": "cross_origin_denied"})
            if self.path == "/audi/callback":
                # The matching OAuth state protects pasted callbacks when the
                # browser hides the Origin header.
                return self.login_request(lambda: login.paste(self))
            setup_action = self.path == "/api/vehicle/configure"
            reset_action = self.path == "/api/vehicle/reset"
            vehicle_action = self.path in {"/api/vehicle/read", "/api/vehicle/refresh",
                                           "/api/vehicle/start", "/api/vehicle/stop"}
            camper_action = self.path in {"/api/camper/start", "/api/camper/stop", "/api/camper/update"}
            if (vehicle_action or camper_action or setup_action or reset_action) and (vehicle is None or source not in (None, origin)):
                return self.respond(403, {"error": "vehicle_action_unavailable"})
            simulation_action = service is not None and self.path in {"/api/start", "/api/stop"}
            if not vehicle_action and not camper_action and not setup_action and not reset_action and not simulation_action:
                return self.respond(404, {"error": "not_found"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.respond(415, {"error": "json_required"})
            provided = self.headers.get("X-CSRF-Token", "")
            if not provided.isascii() or not hmac.compare_digest(provided, csrf):
                return self.respond(403, {"error": "csrf_failed"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                return self.respond(400, {"error": "invalid_request"})
            if reset_action:
                if set(body) != {'confirmed'} or body['confirmed'] is not True:
                    return self.respond(400, {'error': 'account_reset_confirmation_required',
                                              'message': describe('account_reset_confirmation_required')})
                if connect is None:
                    return self.respond(503, {'error': 'account_reset_failed',
                                              'message': describe('account_reset_failed')})
                try:
                    result = connect.reset_vehicle()
                except (ValueError, ConnectionFailure) as error:
                    code = error.code if isinstance(error, ConnectionFailure) else str(error)
                    busy = code in {'vehicle_busy', 'runtime_already_running', 'service_stopping'}
                    code = code if busy else 'account_reset_failed'
                    return self.respond(409 if busy else 503, {'error': code, 'message': describe(code)})
                except Exception:
                    return self.respond(503, {'error': 'account_reset_failed',
                                              'message': describe('account_reset_failed')})
                return self.respond(200, result)
            if setup_action:
                if connect is None:
                    return self.respond(503, {"error": "vehicle_setup_unavailable",
                                              "message": "此服務無法儲存車輛設定。"})
                if set(body) != {"vin"}:
                    return self.respond(400, {"error": "invalid_vehicle_id",
                                             "message": "請輸入完整的 17 碼 VIN。"})
                try:
                    # VIN stays out of the operation journal and request-ID cache.
                    connect.configure_vehicle(body["vin"])
                except (ValueError, ConnectionFailure) as error:
                    code = error.code if isinstance(error, ConnectionFailure) else str(error)
                    failures = {
                        "invalid_vehicle_id": (400, "請輸入完整的 17 碼 VIN。"),
                        "configured_vin_differs": (409, "已設定車輛，請先在帳號與授權中重設。"),
                        "account_reset_incomplete": (409, "帳號重設未完成，請先再次重設。"),
                        "vehicle_busy": (409, "有車輛操作進行中，請稍後再試。"),
                        "runtime_already_running": (409, "有車輛操作進行中，請稍後再試。"),
                        "service_stopping": (409, "服務正在停止，請稍後再試。"),
                    }
                    status, message = failures.get(code, (503, "無法儲存車輛設定。"))
                    return self.respond(status, {"error": code if code in failures else "vehicle_setup_failed",
                                                 "message": message})
                except Exception:
                    return self.respond(503, {"error": "vehicle_setup_failed",
                                              "message": "無法儲存車輛設定。"})
                return self.respond(200, {"vehicle_configured": True})
            try:
                if connect is not None:
                    request_id = body.pop("request_id", None)
                    if camper_action:
                        command = {"/api/camper/start":"camper", "/api/camper/update":"camper_update",
                                   "/api/camper/stop":"camper_stop"}[self.path]
                    elif vehicle_action:
                        command = self.path.rsplit("/", 1)[1]
                    else:
                        command = "simulation_start" if self.path == "/api/start" else "simulation_stop"
                    tracked = connect.submit(command, body, request_id=request_id)
                    accepted = tracked.get("accepted", True)
                    if not accepted:
                        code = (tracked.get("result") or {}).get("error", {}).get("code", "operation_failed_check_status")
                        tracked.update(error=code, message=describe(code))
                    return self.respond(202 if accepted else 409, tracked)
                if camper_action:
                    if self.path == "/api/camper/start":
                        vehicle.camper_start(body)
                    elif self.path == "/api/camper/update":
                        vehicle.camper_update(body)
                    else:
                        vehicle.camper_stop(body)
                    return self.respond(202, {"accepted": True})
                if vehicle_action:
                    vehicle.submit(self.path.rsplit("/", 1)[1], body)
                    return self.respond(202, {"accepted": True})
                if self.path == "/api/start":
                    service.start(body)
                else:
                    service.stop()
            except (ValueError, KeyError) as error:
                return self.respond(409, {"error": "control_rejected", "message": describe(str(error))})
            except Exception:
                return self.respond(503, {"error": "operation_failed_check_status",
                                          "message": describe("operation_failed_check_status")})
            return self.respond(200, service.status())

    return Handler


def make_server(service, directory, host="127.0.0.1", port=8080, *,
                vpn_hosts=(), https_origin=None, audi_enabled=False, vehicle=None, connect=None):
    origins = {}
    handler = build_handler(service, directory, origins, audi_enabled=audi_enabled, vehicle=vehicle, connect=connect)
    class InternalServer(ThreadingHTTPServer):
        def server_bind(self):
            if os.name == 'nt':
                self.allow_reuse_address = False
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

        def handle_error(self, request, client_address):
            pass
    server = InternalServer((host, port), handler)
    try:
        origins.update(configured_origins(server.server_port, vpn_hosts, https_origin))
    except BaseException:
        server.server_close()
        raise
    return server
