"""Persistence and browser reads use synthetic data; no provider or live volume."""
import asyncio
import json
import threading
import time
from unittest.mock import Mock

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
import pytest

from storage_checks import assert_private

from audi_campermode.connect_service import ConnectService
from audi_campermode.service import VehicleService
from audi_campermode.telemetry import SnapshotStore
from audi_campermode.web import make_server
from audi_campermode.http_app import HTTPServer
from audi_campermode.mcp_auth import create_credentials


def sample():
    return {'data':{'selectivestatus':{'access':{'accessStatus':{'value':{'doorLockStatus':'locked','carCapturedTimestamp':'2026-01-01T00:00:00Z','doors':[{'name':'frontLeft','status':['closed']} for _ in range(135)]}}},
                                       'futureFeature':{f'field{i}':i for i in range(235)},
                                       'chargingTimers':{'privateTimerExample':False},
                                       'departureProfiles':{'privateProfileExample':[]}},
                    'parkingposition':{'lat':1.23,'lon':2.34},
                    'trip_short':{'data':{'mileage_km':7,'travelTime':12,'averageElectricConsumption':16,
                                          'totalElectricConsumption_kwh':1.12000000001,'averageSpeed_kmph':35,
                                          'tripEndTimestamp':'2026-01-01T00:02:00Z','privateTripExample':'hidden'}},
                    'trip_long':{'data':{'mileage_km':850,'travelTime':1502,'averageElectricConsumption':0,
                                         'tripEndTimestamp':'2025-12-31T23:59:00Z'}}},
            'fetched_at':{'selectivestatus':'2026-01-01T00:05:00Z'},'complete':False,
            'missing_jobs':['charging'],'jobs_with_errors':['readiness'],'endpoint_errors':{},'redacted':[]}


def test_restart_retains_full_data_cursor_and_original_age(tmp_path):
    wall=[1800000000.]
    store=SnapshotStore(directory=tmp_path,clock=lambda:wall[0])
    sid=store.put(sample());first=store.get(sid)
    assert first['persisted'] and not first['restored'] and not first['stale']
    original=first['saved_at'];cursor=first['next_cursor'];store.close()
    wall[0]+=3600
    restored=SnapshotStore(directory=tmp_path,clock=lambda:wall[0])
    assert restored.latest_id()==sid
    meta=restored.metadata(sid)
    assert meta['restored'] and meta['stale'] and meta['age_seconds']==3600 and meta['saved_at']==original
    assert restored.payload(sid)==sample()
    paths={e['path'] for e in first['entries']}
    while cursor:
        page=restored.get(sid,cursor)
        assert not paths.intersection(e['path'] for e in page['entries'])
        paths.update(e['path'] for e in page['entries']);cursor=page['next_cursor']
    assert len(paths)==first['total_entries']
    restored.close()
    assert_private((tmp_path/'telemetry.sqlite3'), 0o600)


def test_retention_binding_and_clock_rollback(tmp_path):
    store=SnapshotStore(directory=tmp_path,binding='synthetic-car-a',capacity=2,clock=lambda:100)
    first=store.put(sample());store.put(sample());latest=store.put(sample())
    with pytest.raises(ValueError,match='snapshot_expired'):store.get(first)
    store.close()
    same=SnapshotStore(directory=tmp_path,binding='synthetic-car-a',capacity=2,clock=lambda:50)
    assert same.metadata(latest)['stale']  # time rollback never means fresh
    assert same.metadata(latest)['age_seconds']==0
    same.close()
    different=SnapshotStore(directory=tmp_path,binding='synthetic-car-b')
    assert different.latest_id() is None and different.observation() is None
    with pytest.raises(ValueError):different.get(latest)
    different.close()


def test_secret_redaction_precedes_persistence_and_summary_is_allowlisted(tmp_path):
    store=SnapshotStore(directory=tmp_path,private_value='SYNTHETIC_PRIVATE_ID')
    sid=store.put({**sample(),'token':'synthetic-secret','vin':'SYNTHETIC_PRIVATE_ID',
                   'unmappedValue':'SYNTHETIC_PRIVATE_ID','url':'https://example.invalid/?code=secret'})
    store.save_observation({'climate':'off','battery_percent':20,'token':'synthetic-secret','active':True,'phase':'running'})
    assert store.observation()['value']=={'climate':'off','battery_percent':20}
    assert store.metadata(sid)['redacted_count']>=4
    store.close()
    raw=(tmp_path/'telemetry.sqlite3').read_bytes()
    assert b'synthetic-secret' not in raw and b'SYNTHETIC_PRIVATE_ID' not in raw
    assert b'example.invalid' not in raw


def test_corrupt_storage_falls_back_without_discarding_live_reads(tmp_path):
    (tmp_path/'telemetry.sqlite3').write_bytes(b'synthetic corrupt db')
    store=SnapshotStore(directory=tmp_path)
    assert store.storage_error
    sid=store.put(sample());assert not store.metadata(sid)['persisted']
    assert store.get(sid)['entries']
    store.save_observation({'climate':'off'})
    assert store.observation()['value']['climate']=='off'
    store.close()


def test_write_failure_marks_memory_only_and_preserves_last_durable_snapshot(tmp_path):
    store=SnapshotStore(directory=tmp_path);saved=store.put(sample())
    store._db.execute('PRAGMA query_only=ON')
    memory=store.put({'data':{'synthetic':2}})
    assert store.storage_error and not store.metadata(memory)['persisted']
    store.close()
    restored=SnapshotStore(directory=tmp_path)
    assert restored.latest_id()==saved
    with pytest.raises(ValueError):restored.get(memory)
    restored.close()


def test_owner_restores_only_presentation_not_operations(tmp_path,monkeypatch):
    backend=Mock();backend.read_full.return_value=sample()
    factory=Mock(return_value=backend);monkeypatch.setattr('audi_campermode.service.open_backend',factory)
    vehicle=VehicleService(tmp_path,camper_enabled=True);connect=ConnectService(tmp_path,vehicle=vehicle)
    record=connect.submit('read',{},request_id='synthetic_read_001');vehicle._worker.join(3)
    sid=connect.get_operation('ui',operation_id=record['operation_id'])['result']['snapshot_id']
    # Simulate the latest confirmed observation from a completed controller read.
    connect.snapshots.save_observation({'climate':'on','climate_captured_at':'2026-01-01T00:00:00Z','battery_percent':70})
    vehicle.shutdown();connect.close();factory.reset_mock()
    recreated=VehicleService(tmp_path,camper_enabled=True);connect=ConnectService(tmp_path,vehicle=recreated)
    state=connect.status()
    assert state['snapshot']['snapshot_id']==sid and state['snapshot']['restored']
    assert state['vehicle']['observation']['climate']=='on' and state['vehicle']['observation_restored']
    assert state['vehicle']['operation'] is None and state['vehicle']['camper'] is None
    assert not state['active_operations'] and recreated._worker is None
    assert connect.get_operation('ui',operation_id=record['operation_id'])['result']['snapshot_id']==sid
    factory.assert_not_called()
    recreated.shutdown();connect.close()


@pytest.mark.parametrize('asgi',[False,True])
def test_ui_can_read_all_saved_pages_after_restart_without_audi(tmp_path,monkeypatch,asgi):
    factory=Mock(side_effect=AssertionError('cached browsing must not contact Audi'))
    monkeypatch.setattr('audi_campermode.service.open_backend',factory)
    first=ConnectService(tmp_path,vehicle=VehicleService(tmp_path))
    sid=first.snapshots.put(sample());first.close()
    vehicle=VehicleService(tmp_path);connect=ConnectService(tmp_path,vehicle=vehicle)
    if asgi:
        create_credentials(tmp_path,'agent',['read'])
        server=HTTPServer(connect,tmp_path/'mcp/auth.json','127.0.0.1',0)
    else:
        server=make_server(None,tmp_path,'127.0.0.1',0,audi_enabled=True,vehicle=vehicle,connect=connect)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    if asgi:
        for _ in range(100):
            if server.server.started:break
            time.sleep(.01)
    url=f'http://127.0.0.1:{server.server_port}'
    try:
        with httpx2.Client(base_url=url) as http:
            state=http.get('/api/status').json();assert state['connect']['snapshot']['restored']
            first=http.get('/api/vehicle/snapshot',params={'snapshot_id':sid}).json()
            assert first['restored'] and first['persisted']
            entries=first['entries'];cursor=first['next_cursor']
            while cursor:
                page=http.get('/api/vehicle/snapshot',params={'snapshot_id':sid,'cursor':cursor}).json()
                entries+=page['entries'];cursor=page['next_cursor']
            assert len(entries)==first['total_entries']
            values={e['path']:e['value'] for e in entries}
            assert not any('futureFeature' in p or 'parkingposition' in p for p in values)
            assert values['/data/selectivestatus/access/accessStatus/value/doorLockStatus']=='locked'
            assert values['/data/trip_short/data/mileage_km'] == 7
            assert values['/data/trip_long/data/travelTime'] == 1502
            efficiency = next(e for e in entries if e['id'] == 'trip_short_average_energy')
            assert (efficiency['value'], efficiency['unit'], efficiency['display']) == (6.25, 'km/kWh', '6.25 km/kWh')
            assert all('privateTimerExample' not in p and 'privateProfileExample' not in p
                       and 'privateTripExample' not in p for p in values)
            assert all(e['ui']!='hidden' and e['label'] for e in entries)
            assert not ({'sources','coverage'} & first.keys())
            assert all(not ({'description','evidence','source_ids'} & e.keys()) for e in entries)
            assert http.get('/api/vehicle/snapshot',headers={'Origin':'https://wrong.invalid'}).status_code==403
            assert http.get('/api/vehicle/snapshot',headers={'Host':'wrong.invalid'}).status_code==400
            assert http.get('/api/vehicle/snapshot?cursor=forged').status_code==400
            assert http.get('/api/vehicle/snapshot?snapshot_id=missing').status_code==404
            assert http.get('/api/vehicle/snapshot?cursor=a&cursor=b').status_code==400
            if not asgi:assert http.get('/mcp').status_code==404
        if asgi:
            token=(tmp_path/'mcp/client-token').read_text().strip()
            async def mcp_read():
                async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+token}) as http:
                    async with Client(streamable_http_client(url+'/mcp',http_client=http)) as client:
                        result=await client.call_tool('audi_get_vehicle_snapshot',{'snapshot_id':sid})
                        assert not result.is_error and result.structured_content['restored']
                        mcp_page=result.structured_content
                        assert mcp_page['audience']=='mcp' and mcp_page['total_entries']>first['total_entries']
                        assert 'futureFeature' not in json.dumps(mcp_page)
                        assert not ({'sources','coverage'} & mcp_page.keys())
                        assert all(not ({'description','evidence','source_ids'} & e.keys()) for e in mcp_page['entries'])
                        all_entries = list(mcp_page['entries'])
                        while mcp_page['next_cursor']:
                            result = await client.call_tool('audi_get_vehicle_snapshot',
                                {'snapshot_id':sid, 'cursor':mcp_page['next_cursor']})
                            assert not result.is_error
                            mcp_page = result.structured_content
                            all_entries.extend(mcp_page['entries'])
                        trip = {e['id']: e for e in all_entries if e['group'] in ('trip_short', 'trip_long')}
                        assert trip['trip_long_duration']['display'] == '1 日 1 小時 2 分鐘'
                        assert trip['trip_short_duration']['unit'] == '分鐘'
                        assert trip['trip_short_duration']['captured_at'] == '2026-01-01T00:02:00Z'
                        assert trip['trip_long_duration']['captured_at'] == '2025-12-31T23:59:00Z'
                        assert trip['trip_short_average_energy']['value'] == 6.25
                        assert trip['trip_short_average_energy']['unit'] == 'km/kWh'
                        assert trip['trip_long_average_energy']['value'] is None
                        assert trip['trip_long_average_energy']['quality'] == 'invalid'
                        assert trip['trip_short_total_energy']['display'] == '1.12 kWh'
                        assert not any('private' in e['path'] for e in all_entries)
            asyncio.run(mcp_read())
        factory.assert_not_called()
    finally:server.shutdown();thread.join(5);server.server_close();vehicle.shutdown();connect.close()
