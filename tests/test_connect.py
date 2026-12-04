"""Offline durability, privacy and shared-operation tests. All data is synthetic."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import Mock

import pytest

from storage_checks import assert_private

from audi_campermode.connect_service import ConnectService
from audi_campermode.controller import Controller, BackendError
from audi_campermode.operations import OperationStore
from audi_campermode.service import Service, VehicleService
from audi_campermode.simulation import FakeClock, SimulatedBackend
from audi_campermode.telemetry import SnapshotStore, sanitize, read_full, JOBS


@pytest.fixture
def simulation(tmp_path):
    clock = FakeClock()
    backend = SimulatedBackend(clock)
    service = Service(Controller(backend, clock=clock), backend_name='simulated', controls_enabled=True)
    connect = ConnectService(tmp_path, simulation=service)
    yield connect, clock, backend
    connect.close()


def test_concurrent_dedupe_and_conflict(simulation):
    connect, _, backend = simulation
    def submit(_):
        return connect.submit('simulation_start', {}, principal='test', request_id='request_0001')
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(submit, range(16)))
    assert len({r['operation_id'] for r in results}) == 1
    assert sum(not r.get('deduplicated') for r in results) == 1
    assert backend.commands == []  # accepted intent; controller tick owns dispatch
    with pytest.raises(ValueError, match='request_conflict'):
        connect.submit('simulation_start', {'total_minutes':60}, principal='test',request_id='request_0001')
    assert connect.get_operation('test', request_id='request_0001')['state'] == 'running'
    with pytest.raises(ValueError, match='operation_not_found'):
        connect.get_operation('different', request_id='request_0001')
    assert connect.get_operation('ui', operation_id=results[0]['operation_id'])['source'] == 'ui'


def test_recovery_never_replays_and_requires_confirmed_stop(tmp_path):
    store = OperationStore(tmp_path/'ops')
    record, _ = store.begin('test','request_0001','camper',{},'mcp')
    store.close()
    store = OperationStore(tmp_path/'ops')
    assert store.recovery_required()
    old, created = store.begin('test','request_0001','camper',{},'mcp')
    assert not created and old['state'] == 'outcome_unknown'
    assert old['operation_id'] == record['operation_id']
    store.finish(old['operation_id'],'failed',{'error':{'code':'synthetic_failure'}})
    assert store.recovery_required()
    store.clear_recovery()
    store.close()
    store = OperationStore(tmp_path/'ops')
    assert not store.recovery_required()
    store.close()
    assert_private((tmp_path/'ops/operations.sqlite3'), 0o600)


def test_ui_mcp_shared_operations_and_stop(simulation):
    connect, clock, backend = simulation
    start = connect.submit('simulation_start', {},request_id='ui_start_001')
    for _ in range(40):
        connect.tick(); clock.advance(1)
    assert connect.status()['simulation']['cycles_confirmed'] == 1
    busy = connect.submit('simulation_start', {},principal='agent',request_id='agent_start_001',source='mcp')
    assert busy['result']['error']['code'] == 'vehicle_busy'
    stop = connect.submit('simulation_stop', {},principal='agent',request_id='agent_stop_001',source='mcp')
    for _ in range(40):
        connect.tick(); clock.advance(1)
    for record in (start,stop):
        assert connect.get_operation('agent',operation_id=record['operation_id'])['state'] == 'succeeded'
    assert backend.commands == ['start','stop']
    assert connect.status()['active_operations'] == []
    duplicate = connect.submit('simulation_start', {},request_id='ui_start_001')
    assert duplicate['deduplicated'] and duplicate['state']=='succeeded'
    assert backend.commands == ['start','stop']


@pytest.mark.parametrize('request_id', ['', 'short', 'with spaces and punctuation!'])
def test_bad_request_ids_never_dispatch(simulation,request_id):
    with pytest.raises(ValueError,match='invalid_request_id'):
        simulation[0].submit('simulation_start',{},request_id=request_id)
    assert simulation[2].commands == []


def test_storage_failure_still_allows_stop(simulation, monkeypatch):
    connect, _, _ = simulation
    stop = Mock(wraps=connect.simulation.stop)
    monkeypatch.setattr(connect.simulation,'stop',stop)
    monkeypatch.setattr(connect.store,'begin',Mock(side_effect=OSError('synthetic disk failure')))
    with pytest.raises(ValueError,match='operation_storage_failed'):
        connect.submit('simulation_start',{},request_id='request_0001')
    result=connect.submit('simulation_stop',{},request_id='request_0002')
    assert result['tracking_error']=='operation_storage_failed'
    stop.assert_called_once()


def test_snapshot_paging_is_complete_bound_and_marks_stale():
    clock = FakeClock()
    store = SnapshotStore(clock=clock.monotonic,ttl=20)
    sid=store.put({'data':{'selectivestatus':{'access':{'accessStatus':{'value':{'doors':[{'name':'frontLeft','status':['closed']} for _ in range(250)]}}}}}})
    second=store.put({'other':True})
    page=store.get(sid);cursor=page['next_cursor'];entries=page['entries']
    with pytest.raises(ValueError,match='invalid_cursor'): store.get(second,cursor)
    with pytest.raises(ValueError,match='invalid_cursor'): store.get(sid,'bad')
    while page['next_cursor']:
        page=store.get(sid,page['next_cursor']);entries+=page['entries']
    assert len(entries)==250==len({e['path'] for e in entries})
    assert entries[-1]['path'].endswith('/doors/249/status') and entries[-1]['value']==['closed']
    clock.advance(20)
    assert store.get(sid)['stale'] is True
    assert store.get(sid)['entries']


def test_telemetry_keeps_unknown_units_timestamps_position_errors_and_redacts():
    payload={'access':{'state':'SYNTHETIC_NEW_ENUM','capturedAt':'2026-01-01T00:00:00Z'},
             'drivingMode':'SYNTHETIC_MODE', 'newMetric':{'value':1,'unit':'kWh'},'warning':{'error':{'code':4112,'message':'unavailable'}},
             'position':{'lat':1.2,'lon':2.3},'vin':'SYNTHETIC-PRIVATE', 'access_token':'secret-value',
             'url':'https://example.invalid/?code=synthetic', 'newId':'SYNTHETIC-PRIVATE',
             'nested':{'SYNTHETIC-PRIVATE':42},'unknown':None}
    result,removed=sanitize(payload,'SYNTHETIC-PRIVATE')
    assert result['drivingMode']=='SYNTHETIC_MODE'
    assert result['access']==payload['access'] and result['newMetric']==payload['newMetric']
    assert result['warning']['error']['code']==4112
    assert result['position']==payload['position'] and result['unknown'] is None
    encoded=json.dumps([result,removed]);assert 'SYNTHETIC-PRIVATE' not in encoded and 'secret-value' not in encoded
    assert result['url'] is None and removed


def test_full_read_known_endpoints_partial_errors_no_wakeup():
    from audi_campermode.backend import AudiBackend
    base = 'https://example.bff.cariad.digital/vehicle/v1'
    transport = Mock()
    transport.request.side_effect = [
        (207, {'access': {'value': True}, 'readiness': {'error': {'code': 4112}}, 'chargingTimers': {}}),
        BackendError('synthetic_missing'),
        (200, {'data': {'mileage_km': 12}}),
        (200, {'data': {'mileage_km': 340}}),
    ]
    backend = AudiBackend('synthetic-car', base, lambda: 'fake', transport=transport)
    result=read_full(backend)
    assert [c.args for c in transport.request.call_args_list] == [
        ('GET', base + '/vehicles/synthetic-car/selectivestatus?jobs=' + ','.join(JOBS)),
        ('GET', base + '/vehicles/synthetic-car/parkingposition'),
        ('GET', base + '/trips/synthetic-car/shortterm/last'),
        ('GET', base + '/trips/synthetic-car/longterm/last'),
    ]
    assert {'chargingTimers', 'departureProfiles'} <= set(JOBS)
    assert result['data']['selectivestatus']['chargingTimers'] == {}
    assert 'departureProfiles' in result['missing_jobs']
    assert result['data']['trip_short']['data']['mileage_km'] == 12
    assert result['data']['trip_long']['data']['mileage_km'] == 340
    assert result['data']['selectivestatus']['readiness']['error']['code']==4112
    assert result['jobs_with_errors']==['readiness']
    assert result['endpoint_errors']=={'parkingposition':'synthetic_missing'}
    assert not result['complete'] and 'charging' in result['missing_jobs']
    transport.request.reset_mock();result=read_full(backend,lambda:True)
    transport.request.assert_not_called();assert set(result['endpoint_errors'].values())=={'cancelled'}


@pytest.fixture
def live_owner(tmp_path,monkeypatch):
    clock=FakeClock(); backend=SimulatedBackend(clock)
    monkeypatch.setattr('audi_campermode.service.open_backend',lambda *a,**k:backend)
    monkeypatch.setattr('audi_campermode.service.Controller',lambda b,**kw:Controller(b,clock=clock,**kw))
    service=VehicleService(tmp_path,camper_enabled=True);service._wait=clock.advance
    connect=ConnectService(tmp_path,vehicle=service)
    yield connect,service,backend,clock
    service.shutdown();connect.close()


def test_new_single_start_bypasses_recovery_but_old_request_is_not_replayed(live_owner, monkeypatch):
    connect, service, _, _ = live_owner
    old, _ = connect.store.begin('ui', 'old_request_001', 'start', {}, 'ui')
    connect.store.finish(old['operation_id'], 'outcome_unknown', None)
    with connect.store.db:
        connect.store.db.execute("INSERT OR REPLACE INTO flags VALUES ('recovery',1)")
    submit = Mock()
    monkeypatch.setattr(service, 'submit', submit)
    duplicate = connect.submit('start', {}, request_id='old_request_001')
    assert duplicate['deduplicated'] and not duplicate['accepted']
    submit.assert_not_called()
    fresh = connect.submit('start', {}, request_id='new_request_001')
    assert fresh['accepted']
    submit.assert_called_once_with('start', {})
    assert connect.store.recovery_required()


def test_camper_update_ui_agent_total_null_session_and_stop(live_owner):
    connect,service,backend,clock=live_owner
    entered,release=threading.Event(),threading.Event()
    def wait(seconds):
        if service.status()['camper']['phase']=='running':
            entered.set();assert release.wait(5)
        clock.advance(seconds)
    service._wait=wait
    start=connect.submit('camper',{},request_id='ui_start_001')
    try:
        assert entered.wait(3)
        status=connect.status();assert 'simulation' not in status
        current=status['vehicle']['camper'];sid=current['session_id']
        update={'session_id':sid,'total_minutes':180,'min_battery_percent':None}
        settings=connect.submit('camper_update',update,principal='agent',source='mcp',request_id='agent_update_001')
        assert settings['state']=='succeeded'
        assert settings['result']['settings']['total_seconds']==10800
        assert settings['result']['settings']['min_battery_percent'] is None
        assert settings['result']['camper_operation_id']==start['operation_id']
        assert connect.submit('camper_update',update,principal='agent',request_id='agent_update_001')['deduplicated']
        bad=connect.submit('camper_update',{**update,'session_id':'synthetic_wrong'},request_id='ui_update_bad')
        assert bad['state']=='failed'
        for command in ('start','read','refresh','camper'):
            assert connect.submit(command,{},request_id='busy_'+command+'_001')['result']['error']['code']=='vehicle_busy'
        stop=connect.submit('stop',{},principal='agent',request_id='agent_stop_001')
        assert service._cancel_start.is_set()
        bad=connect.submit('camper_update',update,request_id='ui_update_late')
        assert bad['state']=='failed'
    finally:release.set()
    service._worker.join(3)
    assert connect.get_operation('agent',operation_id=stop['operation_id'])['state']=='succeeded'
    assert backend.commands==['start','stop']
    assert connect.get_operation('agent',operation_id=start['operation_id'])['result']['camper']['reason']=='manual'


def test_stop_interrupts_slow_read_and_preserves_original_result(live_owner,monkeypatch):
    connect,service,_,_=live_owner
    entered,release=threading.Event(),threading.Event();calls=[]
    def execute(command):
        calls.append(command)
        if command=='read':
            entered.set();assert release.wait(3)
            return {'command':'read','error':{'code':'cancelled'}}
        return {'command':'stop','single_stop':'confirmed_off'}
    monkeypatch.setattr(service,'_execute',execute)
    read=connect.submit('read',{},request_id='read_request_001');assert entered.wait(3)
    stop=connect.submit('stop',{},request_id='stop_request_001');assert service._cancel_start.is_set()
    release.set();service._worker.join(3)
    assert calls==['read','stop']
    assert connect.get_operation('ui',operation_id=read['operation_id'])['state']=='failed'
    assert connect.get_operation('ui',operation_id=stop['operation_id'])['state']=='succeeded'


def test_idle_camper_stop_is_not_off_evidence(live_owner):
    connect,_,backend,_=live_owner
    record=connect.submit('camper_stop',{},request_id='stop_request_001')
    assert record['result']=={'outcome':'no_active_camper','stop_confirmed':False}
    assert backend.commands==[]
    with pytest.raises(ValueError,match='unsupported_control'):
        connect.submit('camper_stop',{'unexpected':True},request_id='stop_request_bad')


def test_full_read_produces_explained_snapshot_and_safe_durable_index(live_owner,monkeypatch):
    connect,service,backend,_=live_owner
    full={'data':{'selectivestatus':{'access':{'newField':'synthetic-door-status'},
                                   'climatisation':{'climatisationStatus':{'value':{'climatisationState':'off','carCapturedTimestamp':'2026-01-01T00:00:00Z'}}}},
                  'parkingposition':{'lat':12.34,'lon':56.78}}, 'complete':False,'endpoint_errors':{}}
    full_read=Mock(return_value=full);monkeypatch.setattr(backend,'read_full',full_read,raising=False)
    narrow=Mock(side_effect=AssertionError('must not perform duplicate narrow read'));monkeypatch.setattr(backend,'read_state',narrow)
    submitted=connect.submit('read',{},request_id='full_read_001');service._worker.join(3)
    record=connect.get_operation('ui',operation_id=submitted['operation_id'])
    assert record['state']=='succeeded'
    sid=record['result']['snapshot_id'];page=connect.snapshots.get(sid)
    assert 'synthetic-door-status' not in json.dumps(page)
    assert any(e['id']=='climate' and e['value']=='off' for e in page['entries'])
    assert service.status()['observation']['climate']=='off'
    connect.status();connect.get_operation('ui',request_id='full_read_001');connect.snapshots.get(sid)
    full_read.assert_called_once();narrow.assert_not_called()
    for p in (connect.directory/'operations/live').glob('*'):
        assert b'synthetic-door-status' not in p.read_bytes()


def test_unknown_input_is_not_saved_to_operation_database(simulation):
    connect,_,_=simulation
    with pytest.raises(ValueError,match='unsupported_control'):
        connect.submit('simulation_start',{'token':'synthetic-private-field'},request_id='invalid_payload_001')
    for p in (connect.directory/'operations/simulation').glob('*'):
        assert b'synthetic-private-field' not in p.read_bytes()


def test_cleanup_failure_is_failed_and_keeps_original_reason(simulation):
    connect,_,_=simulation
    start=connect.submit('simulation_start',{},request_id='cleanup_start_001')
    stop=connect.submit('simulation_stop',{},request_id='cleanup_stop_001')
    report={'camper':{'phase':'error','reason':'manual','stop_confirmed':False,'cleanup_error':'confirmation_timeout'}}
    connect._complete(report)
    for op in (start,stop):
        record=connect.get_operation('ui',operation_id=op['operation_id'])
        assert record['state']=='failed' and record['result']['camper']['reason']=='manual'


def test_all_telemetry_endpoints_failed_is_not_success(live_owner,monkeypatch):
    connect,service,backend,_=live_owner
    monkeypatch.setattr(backend,'read_full',lambda cancelled:{'data':{},'complete':False,'endpoint_errors':{'selectivestatus':'network_error','parkingposition':'network_error'}},raising=False)
    submitted=connect.submit('read',{},request_id='failed_read_001');service._worker.join(3)
    record=connect.get_operation('ui',operation_id=submitted['operation_id'])
    assert record['state']=='failed' and record['result']['snapshot_complete'] is False
    page=connect.snapshots.get(record['result']['snapshot_id'])
    assert page['entries']==[] and page['endpoint_errors']['selectivestatus']=='network_error'
