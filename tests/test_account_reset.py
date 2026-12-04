"""Local account reset with synthetic storage and blocked provider transport."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time
from unittest.mock import Mock, patch

import pytest

from storage_checks import make_symlink

from audi_campermode.account_reset import MARKER, remove_private_file, reset_pending
from audi_campermode.auth0 import auth_status
from audi_campermode.connect_service import ConnectService
from audi_campermode.mcp_auth import create_credentials
from audi_campermode.service import VehicleService
from audi_campermode.token_store import TokenStore
from audi_campermode.vehicle import configured_vin, exclusive_runtime
from test_vehicle_setup import setup_endpoint, synthetic_identity


def seed(endpoint):
    assert endpoint.configure(synthetic_identity())[0] == 200
    TokenStore(endpoint.directory / 'auth0/tokens.json').save({
        'tokens': {'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh'}})
    TokenStore(endpoint.directory / 'auth0/switch.json').save({'single_start': 'confirmed_on'})
    snapshot = endpoint.connect.snapshots.put({'data': {'parkingposition': {'lat': 1.23, 'lon': 2.34}}})
    endpoint.connect.snapshots.save_observation({'climate': 'off', 'battery_percent': 70})
    endpoint.vehicle.snapshot_id = snapshot
    endpoint.vehicle._observation = {'climate': 'off', 'battery_percent': 70}
    endpoint.vehicle._result = {'snapshot_id': snapshot}
    endpoint.vehicle._camper = Mock()
    endpoint.vehicle._camper.status.return_value = {'active': False, 'phase': 'stopped'}
    record, _ = endpoint.connect.store.begin('synthetic_agent', 'previous_request_001', 'start', {}, 'mcp')
    endpoint.connect.store.finish(record['operation_id'], 'succeeded', {'observation': {'battery_percent': 70}})
    return snapshot, record


def reset(endpoint, body=None, headers=None):
    return endpoint.request('POST', '/api/vehicle/reset', {'confirmed': True} if body is None else body,
                            endpoint.headers() if headers is None else headers)


def test_reset_clears_local_account_and_preserves_mcp_and_replay_tombstones(setup_endpoint):
    endpoint = setup_endpoint
    snapshot, record = seed(endpoint)
    if not (endpoint.directory / 'mcp/auth.json').exists():
        create_credentials(endpoint.directory, 'synthetic_agent', ['status'])
    mcp = {name: (endpoint.directory / 'mcp' / name).read_bytes() for name in ('auth.json', 'client-token')}
    lock_paths = [endpoint.directory / name for name in ('runtime.lock', 'auth0/tokens.json.lock', 'auth0/switch.json.lock')]
    inodes = {path: path.stat().st_ino for path in lock_paths}
    old_snapshots = endpoint.connect.snapshots
    delayed_get = old_snapshots.get
    previous_key = old_snapshots._key
    (endpoint.directory / 'auth0/.tokens-interrupted').write_text('synthetic-refresh')
    (endpoint.directory / 'vehicle-id.interrupted.tmp').write_text(synthetic_identity())
    code, raw = reset(endpoint)
    assert code == 200 and json.loads(raw) == {'vehicle_configured': False, 'account_reset': True}
    assert not reset_pending(endpoint.directory)
    assert endpoint.connect.snapshots is not old_snapshots
    assert old_snapshots._key != previous_key and old_snapshots._private_value == ''
    with pytest.raises(ValueError, match='snapshot_expired'):
        delayed_get(snapshot)
    for name in ('vehicle-id', 'auth0/tokens.json', 'auth0/switch.json', 'auth0/.tokens-interrupted', 'vehicle-id.interrupted.tmp'):
        assert not (endpoint.directory / name).exists()
    assert {path: path.stat().st_ino for path in lock_paths} == inodes
    assert {name: (endpoint.directory / 'mcp' / name).read_bytes() for name in mcp} == mcp
    state = endpoint.connect.status()
    assert not state['audi']['has_tokens'] and not state['account_reset_pending']
    assert state['snapshot'] is None and state['active_operations'] == []
    assert all(state['vehicle'][key] is None for key in ('snapshot_id', 'observation', 'result', 'camper'))
    assert not state['vehicle']['vehicle_configured']
    assert endpoint.configure(synthetic_identity('B'))[0] == 200
    with patch.object(endpoint.vehicle, 'submit') as dispatch:
        replay = endpoint.connect.submit('start', {}, principal='synthetic_agent', request_id='previous_request_001')
        assert replay['deduplicated'] and not replay['accepted']
        assert replay['result'] == {'error': {'code': 'account_reset'}}
        with pytest.raises(ValueError, match='request_conflict'):
            endpoint.connect.submit('stop', {}, principal='synthetic_agent', request_id='previous_request_001')
        dispatch.assert_not_called()
    assert endpoint.connect.get_operation('synthetic_agent', operation_id=record['operation_id'])['result'] == replay['result']
    code, _ = reset(endpoint)
    assert code == 200
    assert reset(endpoint)[0] == 200  # Resetting an empty account is harmless.


def test_reset_requires_confirmation_same_origin_csrf_and_json(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    headers = endpoint.headers()
    for extra in ({}, {'X-CSRF-Token': headers['X-CSRF-Token'], 'Origin': 'https://other.invalid'},
                  {**headers, 'Origin': 'null'}, {**headers, 'Sec-Fetch-Site': 'cross-site'},
                  {**headers, 'Host': 'other.invalid'}):
        assert reset(endpoint, headers=extra)[0] == 403
    assert reset(endpoint, headers={**headers, 'Content-Type': 'text/plain'})[0] == 415
    for body in ({}, {'confirmed': False}, {'confirmed': 1}, {'confirmed': 'true'},
                 {'confirmed': True, 'request_id': 'extra_field'}, {'vin': synthetic_identity()}):
        code, raw = reset(endpoint, body=body)
        assert code == 400 and json.loads(raw)['error'] == 'account_reset_confirmation_required'
    assert configured_vin(endpoint.directory) == synthetic_identity()
    assert auth_status(endpoint.directory)['has_tokens']
    assert not reset_pending(endpoint.directory)


@pytest.mark.parametrize('busy', ['operation', 'pending', 'stop', 'closing', 'runtime'])
def test_reset_rejects_busy_service_without_touching_account(setup_endpoint, busy):
    endpoint = setup_endpoint
    seed(endpoint)
    expected = 'service_stopping' if busy == 'closing' else 'runtime_already_running' if busy == 'runtime' else 'vehicle_busy'
    if busy == 'operation': endpoint.vehicle._operation = 'read'
    if busy == 'pending': endpoint.connect.pending['synthetic_operation'] = {'command': 'read', 'source': 'ui'}
    if busy == 'stop': endpoint.vehicle._stop_pending = True
    if busy == 'closing': endpoint.vehicle._closing = True
    try:
        if busy == 'runtime':
            with exclusive_runtime(endpoint.directory):
                code, raw = reset(endpoint)
        else:
            code, raw = reset(endpoint)
        assert code == 409 and json.loads(raw)['error'] == expected
        assert configured_vin(endpoint.directory) == synthetic_identity()
        assert auth_status(endpoint.directory)['has_tokens']
        assert not reset_pending(endpoint.directory)
    finally:
        endpoint.vehicle._operation = None
        endpoint.vehicle._stop_pending = endpoint.vehicle._closing = False
        endpoint.connect.pending.clear()


def test_reset_marker_write_failure_preserves_account(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    with patch('audi_campermode.connect_service.private_write', side_effect=OSError('synthetic private detail')):
        code, raw = reset(endpoint)
    assert code == 503 and 'synthetic private detail' not in raw
    assert not reset_pending(endpoint.directory)
    assert configured_vin(endpoint.directory) == synthetic_identity()
    assert auth_status(endpoint.directory)['has_tokens']


def interrupt_after_token_delete(directory, operations):
    remove_private_file(directory, 'auth0/tokens.json')
    raise OSError('synthetic private failure')


def test_interrupted_reset_blocks_actions_and_can_retry(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    with patch('audi_campermode.connect_service.clear_account_data', side_effect=interrupt_after_token_delete):
        code, raw = reset(endpoint)
    assert code == 503 and 'synthetic private failure' not in raw
    assert endpoint.connect.status()['account_reset_pending']
    assert not endpoint.connect.status()['audi']['has_tokens']
    assert not endpoint.vehicle.status()['vehicle_configured']
    assert endpoint.configure(synthetic_identity('B'))[0] == 409
    with pytest.raises(ValueError, match='account_reset_incomplete'):
        endpoint.connect.submit('start', {})
    assert endpoint.request('GET', '/audi/start')[0] == 409
    assert reset(endpoint)[0] == 200
    assert endpoint.configure(synthetic_identity('B'))[0] == 200


def test_restart_finishes_interrupted_reset_before_restoring_data(tmp_path, monkeypatch):
    provider = Mock(side_effect=AssertionError('reset must not contact Audi'))
    monkeypatch.setattr('audi_campermode.market.JsonTransport.request', provider)
    vehicle = VehicleService(tmp_path)
    connect = ConnectService(tmp_path, vehicle=vehicle)
    connect.configure_vehicle(synthetic_identity())
    TokenStore(tmp_path / 'auth0/tokens.json').save({'tokens': {'access_token': 'synthetic-access'}})
    old = connect.snapshots.put({'data': {'parkingposition': {'lat': 1.23, 'lon': 2.34}}})
    record, _ = connect.store.begin('synthetic_agent', 'previous_request_001', 'start', {}, 'mcp')
    connect.store.finish(record['operation_id'], 'succeeded', {'observation': {'battery_percent': 70}})
    with patch('audi_campermode.connect_service.clear_account_data', side_effect=interrupt_after_token_delete):
        with pytest.raises(OSError): connect.reset_vehicle()
    connect.close()
    vehicle.shutdown()
    replacement = VehicleService(tmp_path)
    recovered = ConnectService(tmp_path, vehicle=replacement)
    try:
        assert not reset_pending(tmp_path) and not (tmp_path / 'vehicle-id').exists()
        assert recovered.snapshots.latest_id() is None and not replacement.vehicle_configured
        with pytest.raises(ValueError, match='snapshot_expired'): recovered.snapshots.get(old)
        assert not auth_status(tmp_path)['has_tokens']
        recovered.configure_vehicle(synthetic_identity('B'))
        with patch.object(replacement, 'submit') as dispatch:
            replay = recovered.submit('start', {}, principal='synthetic_agent', request_id='previous_request_001')
            assert replay['deduplicated'] and not replay['accepted']
            dispatch.assert_not_called()
    finally:
        recovered.close()
        replacement.shutdown()
    provider.assert_not_called()


def test_reset_rejects_symlink_and_retains_retry_marker(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    path = endpoint.directory / 'auth0/tokens.json'
    path.unlink()
    target = endpoint.directory / 'do-not-delete'
    target.write_text('synthetic outside data')
    make_symlink(path, target)
    code, _ = reset(endpoint)
    assert code == 503 and target.read_text() == 'synthetic outside data'
    assert reset_pending(endpoint.directory)
    path.unlink()
    assert reset(endpoint)[0] == 200


def request_stub():
    request = Mock()
    request.headers = {}
    request.respond.side_effect = lambda status, *args, **kwargs: status
    return request


def test_reset_invalidates_pending_login_and_late_callback(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    auth = Mock()
    auth.authorization.return_value = ('https://example.invalid', 'synthetic-state', 'synthetic-verifier')
    with patch('audi_campermode.login_web.discover_market'), patch('audi_campermode.login_web.AudiAuth0', return_value=auth):
        assert endpoint.connect.login.begin(request_stub(), 'http://localhost:8080') == 303
    assert endpoint.connect.login.pending
    assert reset(endpoint)[0] == 200
    assert endpoint.connect.login.pending is None
    assert endpoint.connect.login.finish(request_stub(), 'state=synthetic-state&code=synthetic-code', loopback=False) == 409
    auth.exchange.assert_not_called()


def test_reset_waits_for_inflight_login_exchange_and_removes_new_tokens(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    entered, release = threading.Event(), threading.Event()
    def exchange(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        TokenStore(endpoint.directory / 'auth0/tokens.json').save({'tokens': {'access_token': 'synthetic-new-access'}})
    auth = Mock()
    auth.exchange.side_effect = exchange
    endpoint.connect.login.pending = (auth, 'synthetic-state', 'synthetic-verifier', time.monotonic() + 60, 'synthetic-browser')
    with ThreadPoolExecutor(2) as pool:
        callback = pool.submit(endpoint.connect.login.finish, request_stub(),
                               'state=synthetic-state&code=synthetic-code', loopback=False)
        assert entered.wait(2)
        clearing = pool.submit(endpoint.connect.reset_vehicle)
        try:
            assert not clearing.done()
        finally:
            release.set()
        assert callback.result(3) == 303
        assert clearing.result(3)['account_reset']
    assert not auth_status(endpoint.directory)['has_tokens']
    assert not (endpoint.directory / 'auth0/tokens.json').exists()


def test_reset_keeps_marker_when_new_snapshot_storage_fails(setup_endpoint):
    endpoint = setup_endpoint
    seed(endpoint)
    with patch('audi_campermode.connect_service.SnapshotStore') as factory:
        factory.return_value.storage_error = True
        code, _ = reset(endpoint)
    assert code == 503 and endpoint.connect.status()['account_reset_pending']
    assert not (endpoint.directory / 'vehicle-id').exists()
    assert not auth_status(endpoint.directory)['has_tokens']
    assert reset(endpoint)[0] == 200


def test_reset_removes_corrupt_snapshot_storage_and_never_follows_parent_symlink(tmp_path):
    vehicle = VehicleService(tmp_path)
    connect = ConnectService(tmp_path, vehicle=vehicle)
    connect.configure_vehicle(synthetic_identity())
    connect.snapshots.close()
    (tmp_path / 'telemetry/live/telemetry.sqlite3').write_bytes(b'synthetic corrupt database')
    try:
        assert connect.reset_vehicle()['account_reset']
        assert not connect.snapshots.storage_error
        outside = tmp_path / 'outside'
        outside.mkdir()
        (outside / 'preserve').write_text('synthetic outside data')
        make_symlink((tmp_path / 'redirect'), outside, target_is_directory=True)
        expected = ValueError if os.name == 'nt' else OSError
        with pytest.raises(expected):
            remove_private_file(tmp_path, 'redirect/preserve')
        assert (outside / 'preserve').read_text() == 'synthetic outside data'
    finally:
        connect.close()
        vehicle.shutdown()
