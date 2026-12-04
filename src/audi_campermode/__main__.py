"""Standalone runtime for simulation and explicit configured-VIN operations."""
import argparse
from contextlib import ExitStack
import getpass
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .auth0 import auth_status
from .controller import BackendError, Controller
from .market import ConnectionFailure, discover_market
from .service import Service, VehicleService
from .simulation import FakeClock, SimulatedBackend
from .vehicle import (configure_vehicle, error_summary, exclusive_runtime, open_backend, refresh_vehicle, run_single_start,
                      run_single_stop, summary, switch_journal)
from .web import make_server


def emit(value):
    rendered = json.dumps(value, ensure_ascii=False, indent=2)
    try:
        print(rendered, flush=True)
    except UnicodeEncodeError:
        # Redirected Windows stdout may use a legacy code page. JSON escapes
        # preserve Unicode even if that stream cannot represent it directly.
        print(json.dumps(value, ensure_ascii=True, indent=2), flush=True)



def demo():
    clock = FakeClock()
    backend = SimulatedBackend(clock)
    controller = Controller(backend, clock=clock)
    controller.start(3300, 30)
    for _ in range(3450):
        controller.tick()
        clock.advance(1)
    emit({"mode": "simulation", "commands": backend.commands, "status": controller.status()})


def serve(directory, host, port, *, vpn_hosts=(), https_origin=None, live_ui=False, live_camper=False,
          mcp_auth_file=None, proxy_peer=None, automatic_mcp=False):
    with ExitStack() as lifetime:
        lifetime.enter_context(exclusive_runtime(directory, "simulation.lock"))
        default_auth = directory / "mcp" / "auth.json"
        if automatic_mcp and live_ui and (mcp_auth_file is None or Path(mcp_auth_file).absolute() == default_auth.absolute()):
            from .mcp_auth import ensure_default_credentials
            mcp_auth_file = ensure_default_credentials(directory)
        if proxy_peer is not None and mcp_auth_file is None:
            raise ValueError("proxy_peer_requires_mcp_listener")
        controller = None if live_ui else Controller(SimulatedBackend())
        service = Service(controller, backend_name="simulated", controls_enabled=True) if controller else None
        vehicle = VehicleService(directory, camper_enabled=live_camper) if live_ui else None
        connect = None
        if mcp_auth_file is not None or vehicle is not None:
            from .connect_service import ConnectService
            connect = ConnectService(directory, vehicle=vehicle, simulation=service,
                                     origin=https_origin or f"http://localhost:{port}")
        if mcp_auth_file is not None:
            from .http_app import HTTPServer
            server = HTTPServer(connect, mcp_auth_file, host, port, vpn_hosts=vpn_hosts,
                                https_origin=https_origin, proxy_peer=proxy_peer)
        else:
            server = make_server(service, directory, host, port, vpn_hosts=vpn_hosts, https_origin=https_origin,
                                 audi_enabled=live_ui, vehicle=vehicle, connect=connect)
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        signal.signal(signal.SIGINT, lambda *_: stopping.set())
        windows_runtime = None
        if os.name == "nt":
            from .windows_runtime import ListenerShutdown
            windows_runtime = ListenerShutdown(directory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            emit({"service": "ready", "port": port or server.server_port, "backend": "audi" if live_ui else "simulated"})
            while not stopping.wait(0.25) and not (windows_runtime and windows_runtime.stopping()):
                if connect is not None:
                    connect.tick()
                elif service is not None:
                    service.tick()
        finally:
            server.shutdown()
            server.server_close()
            if vehicle is not None:
                vehicle.shutdown()
            if controller is not None and controller.status()["phase"] not in {"idle", "stopped", "error"}:
                controller.stop("shutdown")
                deadline = time.monotonic() + 145
                while time.monotonic() < deadline:
                    if connect is not None:
                        connect.tick()
                    else:
                        controller.tick()
                    if controller.status()["phase"] in {"stopped", "error"}:
                        break
                    time.sleep(0.25)
            if connect is not None:
                connect.close()
            if windows_runtime:
                windows_runtime.finished()
            emit({"shutdown": "complete", "stop_confirmed": controller.status()["stop_confirmed"] if controller else None})


def switch(directory, command):
    stopping = threading.Event()
    previous_term = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    previous_int = signal.signal(signal.SIGINT, lambda *_: stopping.set())
    report = {"market": "TW", "language": "zh", "command": command}
    try:
        with exclusive_runtime(directory):
            backend = open_backend(directory, controls=True)
            journal = switch_journal(directory)
            if command == "start":
                run_single_start(backend, journal, report, cancelled=stopping.is_set)
            else:
                run_single_stop(backend, journal, report)
    except (ConnectionFailure, BackendError) as error:
        report["error"] = error_summary(error)
        emit(report)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
    emit(report)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Audi Taiwan pure-switch camper mode")
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("CAMPER_DATA_DIR", ".private")))
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("diagnose", "auth-status", "configure-vehicle", "vehicle-status", "refresh-vehicle",
                 "stop", "switch-status", "demo"):
        sub.add_parser(name)
    sub.add_parser("start")
    if os.name == "nt":
        sub.add_parser("windows-stop", help="Request graceful shutdown of the Windows listener.")
    key = sub.add_parser("configure-mcp")
    key.add_argument("--principal", default="agent")
    key.add_argument("--scope", action="append", choices=["read","refresh","climate","camper","simulation"], default=[])
    server = sub.add_parser("serve")
    server.add_argument("--mcp-auth-file", type=Path, help="Use a custom MCP credential file; default credentials are created automatically.")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8080)
    server.add_argument("--vpn-host", action="append", default=[], metavar="PRIVATE_IPV4")
    server.add_argument("--https-origin", metavar="HTTPS_ORIGIN")
    server.add_argument("--proxy-peer", metavar="IPV4", help="Allow HTTP only from this TCP peer and loopback.")
    server.add_argument("--simulate", action="store_true", help="Use the independent offline simulation instead of Audi UI/MCP.")
    args = parser.parse_args()
    directory = args.data_dir.absolute()
    try:
        if args.command == "configure-vehicle" and not sys.stdin.isatty():
            raise ValueError("private_input_requires_terminal")
        if args.command == "demo":
            demo()
        elif args.command == "diagnose":
            emit({"discovery": discover_market().public()})
        elif args.command == "configure-mcp":
            from .mcp_auth import create_credentials
            create_credentials(directory, args.principal, args.scope)
            emit({"created": True, "credentials": "mcp/client-token", "server_config": "mcp/auth.json"})
        elif args.command == "auth-status":
            emit(auth_status(directory))
        elif args.command == "configure-vehicle":
            vin = getpass.getpass("指定車輛 VIN（不回顯、不接受命令列參數）: ").strip().upper()
            configure_vehicle(directory, vin)
            emit({"vehicle_configured": True})
        elif args.command == "vehicle-status":
            with exclusive_runtime(directory):
                emit({"market": "TW", "language": "zh", **summary(open_backend(directory).read_state())})
        elif args.command == "refresh-vehicle":
            with exclusive_runtime(directory):
                backend = open_backend(directory, controls=True)
                emit({"market": "TW", "language": "zh", **summary(refresh_vehicle(backend))})
        elif args.command in {"start", "stop"}:
            return switch(directory, args.command)
        elif args.command == "switch-status":
            path = directory / "auth0" / "switch.json"
            with exclusive_runtime(directory):
                emit(switch_journal(directory).load() if path.exists() else {})
        elif args.command == "windows-stop":
            from .windows_runtime import request_shutdown
            try:
                request_shutdown(directory)
            except FileNotFoundError:
                emit({"error": {"stage": "shutdown", "code": "windows_listener_not_running"}})
                return 2
            except TimeoutError:
                emit({"error": {"stage": "shutdown", "code": "windows_shutdown_timed_out"}})
                return 2
            emit({"shutdown": "complete"})
        elif args.command == "serve":
            from ipaddress import IPv4Address

            if os.name == "nt" and args.host not in {"localhost", "127.0.0.1"}:
                raise ValueError("windows_serve_requires_loopback")
            live_ui = not args.simulate
            serve(directory, args.host, args.port,
                  vpn_hosts=args.vpn_host, https_origin=args.https_origin, live_ui=live_ui,
                  live_camper=live_ui, mcp_auth_file=args.mcp_auth_file,
                  proxy_peer=str(IPv4Address(args.proxy_peer)) if args.proxy_peer is not None else None,
                  automatic_mcp=live_ui)
    except ConnectionFailure as error:
        emit({"error": error.public()})
        return 2
    except BackendError as error:
        emit({"error": {**error_summary(error), "authorization": error.authorization}})
        return 2
    except (OSError, ValueError, TypeError, KeyError):
        emit({"error": {"stage": "local_setup", "code": "configuration_or_storage_error"}})
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
