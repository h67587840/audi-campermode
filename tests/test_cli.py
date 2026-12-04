"""CLI behavior with private runtime-generated input; never real account data."""
import contextlib
import io
import json
import os
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import patch

from storage_checks import assert_private

from audi_campermode import __main__ as cli
from audi_campermode.config import private_write
from audi_campermode.token_store import TokenStore


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / "private"

    def run_cli(self, command, *, inputs=None, tty=True):
        stdout = io.StringIO()
        arguments = [command] if isinstance(command, str) else command
        with patch("sys.argv", ["audi-campermode", "--data-dir", str(self.directory), *arguments]), \
                patch("sys.stdin.isatty", return_value=tty), \
                patch.object(cli.getpass, "getpass", side_effect=inputs or []), \
                contextlib.redirect_stdout(stdout):
            code = cli.main()
        return code, json.loads(stdout.getvalue()), stdout.getvalue()

    def test_configure_vehicle_hides_and_privately_saves_runtime_input(self):
        # Structurally valid synthetic value generated in memory, not a fixture.
        identity = "".join(secrets.choice("ABCDEFGHJKLMNPRSTUVWXYZ0123456789") for _ in range(17))
        code, result, output = self.run_cli("configure-vehicle", inputs=[identity.lower()])
        self.assertEqual(code, 0)
        self.assertEqual(result, {"vehicle_configured":True})
        self.assertNotIn(identity, output)
        self.assertEqual((self.directory / "vehicle-id").read_text().strip(), identity)
        assert_private(self.directory / "vehicle-id", 0o600)

    def test_invalid_vehicle_input_is_not_echoed(self):
        secret = secrets.token_urlsafe(25)
        code, result, output = self.run_cli("configure-vehicle", inputs=[secret])
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "configuration_or_storage_error")
        self.assertNotIn(secret, output)

    def test_demo_runs_offline_simulation(self):
        with patch.object(cli, "discover_market", side_effect=AssertionError("network not allowed")):
            code, result, _ = self.run_cli("demo")
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "simulation")
        self.assertIn("start", result["commands"])
        self.assertIn("stop", result["commands"])

    def test_auth_status_only_outputs_safe_metadata(self):
        store = TokenStore(self.directory / "auth0" / "tokens.json")
        secret = secrets.token_urlsafe(20)
        store.save({"tokens":{"access_token":secret,"refresh_token":secret,"expires_at":1234},
                    "login_succeeded_at":1000,"refresh_succeeded_at":1100})
        code, result, output = self.run_cli("auth-status")
        self.assertEqual(code, 0)
        self.assertEqual(result["login_succeeded_at"], 1000)
        self.assertEqual(result["refresh_succeeded_at"], 1100)
        self.assertNotIn(secret, output)

    def test_auth_status_without_market_cache_is_offline(self):
        with patch.object(cli, "discover_market", side_effect=AssertionError("network not allowed")):
            code, result, _ = self.run_cli("auth-status", tty=False)
        self.assertEqual(code, 0)
        self.assertFalse(result["has_tokens"])
        self.assertFalse(result["blocked"])
        self.assertIsNone(result["login_succeeded_at"])
        self.assertFalse((self.directory / "market.json").exists())

    def test_private_input_commands_fail_closed_without_tty(self):
        code, result, _ = self.run_cli("configure-vehicle", tty=False)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["stage"], "local_setup")
        self.assertFalse(self.directory.exists())

    def test_retired_commands_cannot_send_requests_or_clear_evidence(self):
        store = TokenStore(self.directory / "tokens.json")
        store.save({"block": {"stage": "device_authorization", "code": "unauthorized_client"}})
        before = store.path.read_bytes()
        with patch("audi_campermode.market.JsonTransport.request") as request:
            for command in ("login-complete", "auth-unblock", "pr33-probe", "pr33-probe-status",
                            "pr33-login-complete", "first-test", "set-backend", "enable-controls"):
                with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        self.run_cli(command)
                    self.assertEqual(error.exception.code, 2)
            request.assert_not_called()
        self.assertEqual(store.path.read_bytes(), before)

    def test_native_live_dashboard_starts_without_docker_or_environment_setup(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(cli, 'serve') as serve:
            with patch('sys.argv', ['audi-campermode', 'serve']):
                self.assertEqual(cli.main(), 0)
            self.assertEqual(serve.call_args.args, (Path('.private').absolute(), '127.0.0.1', 8080))
            self.assertTrue(serve.call_args.kwargs['live_ui'])
            self.assertTrue(serve.call_args.kwargs['live_camper'])
            self.assertTrue(serve.call_args.kwargs['automatic_mcp'])

    def test_simulation_requires_explicit_flag(self):
        with patch.object(cli, 'serve') as serve:
            with patch('sys.argv', ['audi-campermode', 'serve', '--simulate']):
                self.assertEqual(cli.main(), 0)
            self.assertFalse(serve.call_args.kwargs['live_ui'])
            self.assertFalse(serve.call_args.kwargs['live_camper'])
            self.assertFalse(serve.call_args.kwargs['automatic_mcp'])
            self.assertEqual(serve.call_count, 1)

    def test_native_vehicle_read_keeps_configured_vehicle_guard(self):
        from audi_campermode.market import ConnectionFailure
        with patch.object(cli, 'open_backend', side_effect=ConnectionFailure('vehicle', 'configure_vehicle_first')) as backend:
            code, result, _ = self.run_cli('vehicle-status', tty=False)
        self.assertEqual(code, 2)
        self.assertEqual(result['error']['code'], 'configure_vehicle_first')
        backend.assert_called_once_with(self.directory)

    def test_retired_config_is_not_read_and_cannot_affect_startup(self):
        private_write(self.directory / "config.json", "invalid retired configuration")
        with patch.object(cli, "serve") as serve:
            code, _, _ = self.run_serve()
        self.assertEqual(code, 0)
        self.assertEqual(serve.call_args.args, (self.directory, "127.0.0.1", 8080))

    def run_serve(self):
        with patch("sys.argv", ["audi-campermode", "--data-dir", str(self.directory), "serve"]):
            return cli.main(), None, None

    def test_removed_start_flag_is_rejected_without_vehicle_request(self):
        with patch.object(cli, "open_backend") as backend, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.run_cli(["start", "--allow-stale-off"])
            backend.assert_not_called()

    def test_live_server_does_not_create_or_tick_simulation(self):
        with patch.object(cli, 'Controller') as controller, patch.object(cli, 'SimulatedBackend') as simulated, \
                patch.object(cli, 'Service') as service, patch.object(cli, 'VehicleService') as vehicle, \
                patch.object(cli, 'make_server') as server, patch.object(cli.threading, 'Thread'), \
                patch.object(cli.threading, 'Event') as event, patch.object(cli.signal, 'signal'), \
                contextlib.redirect_stdout(io.StringIO()):
            event.return_value.wait.return_value = True
            cli.serve(self.directory, '127.0.0.1', 8080, live_ui=True, live_camper=True)
            controller.assert_not_called()
            simulated.assert_not_called()
            service.assert_not_called()
            self.assertIsNone(server.call_args.args[0])
            self.assertIs(server.call_args.kwargs['vehicle'], vehicle.return_value)
            vehicle.return_value.shutdown.assert_called_once()

    def test_sensitive_storage_error_is_sanitized(self):
        secret = secrets.token_urlsafe(20)
        with patch.object(cli, "serve", side_effect=OSError(secret)):
            with patch("sys.argv", ["audi-campermode", "--data-dir", str(self.directory), "serve"]), \
                    contextlib.redirect_stdout(buffer := io.StringIO()):
                code = cli.main()
            output = buffer.getvalue()
            result = json.loads(output)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["stage"], "local_setup")
        self.assertNotIn(secret, output)



if __name__ == "__main__": unittest.main()
