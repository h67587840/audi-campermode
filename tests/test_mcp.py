"""Real localhost Streamable HTTP SDK traffic against isolated synthetic owners."""
import asyncio
import hashlib
import json
import threading
import time

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
import pytest

from storage_checks import relax_file_permissions

from audi_campermode.http_app import HTTPServer, make_app
from audi_campermode.mcp_auth import Credentials, create_credentials
from audi_campermode.mcp_server import SKILL_URI
from test_connect import simulation, live_owner


@pytest.fixture
def endpoint(simulation, tmp_path):
    connect,clock,backend=simulation
    create_credentials(tmp_path,'agent',['simulation','read'])
    token=(tmp_path/'mcp/client-token').read_text().strip()
    server=HTTPServer(connect,tmp_path/'mcp/auth.json','127.0.0.1',0)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    for _ in range(100):
        if server.server.started:break
        time.sleep(.01)
    assert server.server.started
    yield f'http://127.0.0.1:{server.server_port}',token,connect,clock,backend
    server.shutdown();thread.join(5);server.server_close()


def test_sdk_catalog_structured_output_strict_schema_and_reconnect(endpoint):
    url,token,connect,clock,backend=endpoint
    async def run():
        async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+token}) as http:
            async with Client(streamable_http_client(url+'/mcp',http_client=http)) as client:
                assert 'io.modelcontextprotocol/skills' in client.server_capabilities.extensions
                catalog=(await client.list_tools()).tools
                names={t.name for t in catalog}
                assert 'audi_simulation_start' in names and 'audi_start_climate' not in names
                assert all(t.output_schema and t.input_schema['additionalProperties'] is False for t in catalog)
                assert not any('guide' in name for name in names)
                capabilities=(await client.call_tool('audi_get_capabilities',{})).structured_content
                assert capabilities['granted_scopes']==['read','simulation','status']
                for bad in ({'total_hours':True},{'total_hours':0},{'total_hours':25},
                            {'total_hours':'3'},{'start_at':'synthetic_future'},{'min_battery_percent':101}):
                    result=await client.call_tool('audi_simulation_start',{'request_id':'agent_start_001',**bad})
                    assert result.is_error
                result=await client.call_tool('audi_simulation_start',{'request_id':'agent_start_001','min_battery_percent':None})
                assert not result.is_error and result.structured_content['state']=='running'
                operation=result.structured_content['operation_id']
                for _ in range(40):connect.tick();clock.advance(1)
                status=(await client.call_tool('audi_get_status',{})).structured_content
                assert status['simulation']['cycles_confirmed']==1
                busy=await client.call_tool('audi_simulation_start',{'request_id':'agent_start_002'})
                assert busy.is_error and busy.structured_content['result']['error']['code']=='vehicle_busy'
            # Lost response/reconnect: same logical request does not create another start.
            async with Client(streamable_http_client(url+'/mcp',http_client=http)) as client:
                duplicate=(await client.call_tool('audi_simulation_start',{'request_id':'agent_start_001','min_battery_percent':None})).structured_content
                assert duplicate['operation_id']==operation and duplicate['deduplicated']
                result=await client.call_tool('audi_get_operation',{'request_id':'agent_start_001'})
                assert result.structured_content['operation_id']==operation
                stop=(await client.call_tool('audi_simulation_stop',{'request_id':'agent_stop_001'})).structured_content
                for _ in range(40):connect.tick();clock.advance(1)
                done=(await client.call_tool('audi_get_operation',{'operation_id':stop['operation_id']})).structured_content
                assert done['state']=='succeeded' and done['result']['camper']['stop_confirmed']
    asyncio.run(run())
    assert backend.commands==['start','stop']


def test_auth_scope_host_origin_body_and_protocol_errors(endpoint):
    url,token,connect,_,backend=endpoint
    with httpx2.Client(base_url=url) as http:
        assert http.post('/mcp',json={}).status_code==401
        headers={'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2026-07-28'}
        assert http.post('/mcp',headers={**headers,'Host':'evil.invalid'},json={}).status_code==403
        assert http.post('/mcp',headers={**headers,'Origin':'null'},json={}).status_code==403
        assert http.post('/mcp',headers={**headers,'Authorization':'Bearer wrong'},json={}).status_code==401
        assert http.post('/mcp',headers=headers,content=b'x'*65537).status_code==413
        assert http.post('/mcp',headers=headers,json=[{'method':'tools/call'}]).status_code==400
        denied=http.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                       'params':{'name':'audi_start_climate','arguments':{'request_id':'climate_start_001'}}})
        assert denied.status_code==403 and denied.json()['required_scope']=='climate'
        unknown=http.post('/mcp',headers={**headers,'Mcp-Method':'synthetic/unknown'},json={'jsonrpc':'2.0','id':2,'method':'synthetic/unknown','params':{'_meta':{'io.modelcontextprotocol/protocolVersion':'2026-07-28','io.modelcontextprotocol/clientCapabilities':{}}}})
        assert unknown.json()['error']['code']==-32601
        version=http.post('/mcp',headers={**headers,'MCP-Protocol-Version':'1900-01-01'},json={'jsonrpc':'2.0','id':3,'method':'tools/list'})
        assert version.status_code==400
        assert http.get('/health').status_code==200
        assert http.get('/api/status').json()['connect']['mode']=='simulation'
        assert backend.commands==[] and connect.status()['active_operations']==[]


def test_private_network_listener_checks_tcp_peer_before_ui_or_mcp(simulation, tmp_path):
    connect, _, _ = simulation
    create_credentials(tmp_path, 'agent', ['read'])
    app = make_app(connect, tmp_path/'mcp/auth.json', proxy_peer='172.31.180.1',
                   https_origin='https://camp.example.invalid')

    async def run():
        for peer in ('127.0.0.1', '172.31.180.1', '192.168.7.99'):
            transport = httpx2.ASGITransport(app=app, client=(peer, 12345))
            async with httpx2.AsyncClient(transport=transport, base_url='https://camp.example.invalid',
                                          headers={'X-Forwarded-For': '172.31.180.1'}) as client:
                allowed = peer in ('127.0.0.1', '172.31.180.1')
                assert (await client.get('/health')).status_code == (200 if allowed else 403)
                assert (await client.post('/mcp', json={})).status_code == (401 if allowed else 403)

    asyncio.run(run())


def test_skill_discovery_manifest_digest_resource_and_legacy_client(endpoint):
    url,token,_,_,_=endpoint
    with httpx2.Client(base_url=url,headers={'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream',
                                          'MCP-Protocol-Version':'2026-07-28'}) as http:
        def call(method,params=None,status=200):
            params=params or {}
            r=http.post('/mcp',headers={'Mcp-Method':method,**({'Mcp-Name':params['uri']} if method=='resources/read' else {})},json={'jsonrpc':'2.0','id':1,'method':method,'params':{**params,'_meta':{'io.modelcontextprotocol/protocolVersion':'2026-07-28','io.modelcontextprotocol/clientCapabilities':{}}}});assert r.status_code==status,r.text
            return r.json()
        listing=call('skills/list')['result'];assert len(listing['skills'])==1
        entry=listing['skills'][0];assert entry['uri']==SKILL_URI
        assert call('skills/get',{'uri':SKILL_URI})['result']['skill']==entry
        resource=call('resources/read',{'uri':SKILL_URI})['result']['contents'][0]['text'].encode()
        assert entry['resources'][0]['digest']=='sha256:'+hashlib.sha256(resource).hexdigest()
        assert entry['resources'][0]['size']==len(resource)
        assert entry['frontmatter']['name']=='audi-camper'
        assert call('skills/get',{'uri':'skill://unavailable/SKILL.md'},status=400)['error']['code']==-32602
        assert call('skills/list',{'cursor':'unknown'},status=400)['error']['code']==-32602
    async def legacy():
        async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+token}) as http:
            async with Client(streamable_http_client(url+'/mcp',http_client=http),mode='legacy') as client:
                assert (await client.list_tools()).tools
                assert not (await client.call_tool('audi_get_status',{})).is_error
                resource=await client.read_resource(SKILL_URI)
                assert 'audi_start_camper' in resource.contents[0].text
    asyncio.run(legacy())


def test_browser_csrf_shared_operation_and_stop_from_mcp(endpoint):
    url,token,connect,clock,backend=endpoint
    with httpx2.Client(base_url=url) as http:
        status=http.get('/api/status').json()
        assert http.post('/api/start',json={}).status_code==403
        headers={'Origin':url,'X-CSRF-Token':status['csrf']}
        started=http.post('/api/start',headers=headers,json={'request_id':'browser_start_001','total_minutes':60})
        assert started.status_code==202,started.text
        operation=started.json()['operation_id']
        assert http.post('/api/start',headers=headers,json={'request_id':'browser_start_001','total_minutes':60}).json()['deduplicated']
        for _ in range(40):connect.tick();clock.advance(1)
    async def stop():
        async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+token}) as http:
            async with Client(streamable_http_client(url+'/mcp',http_client=http)) as client:
                result=await client.call_tool('audi_get_operation',{'operation_id':operation})
                assert result.structured_content['source']=='ui'
                assert not (await client.call_tool('audi_simulation_stop',{'request_id':'agent_stop_001'})).is_error
    asyncio.run(stop())
    for _ in range(40):connect.tick();clock.advance(1)
    with httpx2.Client(base_url=url) as http:
        assert http.get('/api/status').json()['stop_confirmed']
    assert backend.commands==['start','stop']


def test_credentials_fail_closed_and_do_not_store_plaintext(tmp_path):
    create_credentials(tmp_path,'agent',['read'])
    token=(tmp_path/'mcp/client-token').read_text().strip();auth=tmp_path/'mcp/auth.json'
    assert token not in auth.read_text()
    credentials=Credentials(auth)
    assert credentials.authenticate('Bearer '+token)['scopes']==['read','status']
    assert credentials.authenticate('Bearer '+token+'wrong') is None
    with pytest.raises(ValueError,match='already_exist'):create_credentials(tmp_path,'agent',[])
    relax_file_permissions(auth)
    with pytest.raises(ValueError,match='permissions'):Credentials(auth)


def test_live_catalog_contains_only_enabled_controls(live_owner):
    from audi_campermode.mcp_server import make_mcp
    connect,vehicle,backend,_=live_owner
    async def run():
        async with Client(make_mcp(connect)) as client:
            names={t.name for t in (await client.list_tools()).tools}
            assert 'audi_update_camper' in names and 'audi_start_climate' in names
            assert not any('simulation' in name or 'schedule' in name or 'guide' in name for name in names)
        vehicle.camper_enabled=False
        async with Client(make_mcp(connect)) as client:
            names={t.name for t in (await client.list_tools()).tools}
            assert 'audi_start_camper' not in names and 'audi_start_climate' in names
    asyncio.run(run());assert backend.commands==[]


def test_live_camper_tools_and_browser_share_one_owner(live_owner,tmp_path):
    connect,vehicle,backend,clock=live_owner
    entered,release=threading.Event(),threading.Event()
    def wait(seconds):
        if vehicle.status()['camper']['phase']=='running':
            entered.set();assert release.wait(6)
        clock.advance(seconds)
    vehicle._wait=wait
    create_credentials(tmp_path,'agent',['camper','climate','read'])
    token=(tmp_path/'mcp/client-token').read_text().strip()
    server=HTTPServer(connect,tmp_path/'mcp/auth.json','127.0.0.1',0)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    for _ in range(100):
        if server.server.started:break
        time.sleep(.01)
    url=f'http://127.0.0.1:{server.server_port}'
    async def run():
        async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+token}) as http:
            # Exercise the adapted browser login routes with synthetic PKCE data.
            from unittest.mock import patch
            with patch('audi_campermode.login_web.discover_market'), patch('audi_campermode.login_web.AudiAuth0') as auth:
                auth.return_value.authorization.return_value=('https://example.invalid/authorize','synthetic-state','synthetic-verifier')
                assert (await http.get(url+'/audi')).status_code==200
                login=await http.get(url+'/audi/start')
                assert login.status_code==303 and 'HttpOnly' in login.headers['set-cookie']
                bad=await http.post(url+'/audi/callback',data={'callback':'localhost:8080/myaudi-callback?code=synthetic-code&state=wrong'})
                assert bad.status_code==400
                data={'callback':'localhost:8080/myaudi-callback?code=synthetic-code&state=synthetic-state'}
                assert (await http.post(url+'/audi/callback',data=data)).status_code==303
                auth.return_value.exchange.assert_called_once_with('synthetic-code','synthetic-verifier',replace=True)
                assert (await http.post(url+'/audi/callback',data=data)).status_code==409
            async with Client(streamable_http_client(url+'/mcp',http_client=http)) as client:
                start=await client.call_tool('audi_start_camper',{'request_id':'agent_camper_001','total_hours':2})
                assert not start.is_error
                assert await asyncio.to_thread(entered.wait,3)
                status=(await http.get(url+'/api/status')).json()
                session=status['vehicle']['camper']['session_id']
                assert status['connect']['active_operations'][0]['source']=='mcp'
                changed=await http.post(url+'/api/camper/update',headers={'Origin':url,'X-CSRF-Token':status['csrf']},
                           json={'request_id':'ui_update_001','session_id':session,'total_minutes':180,'min_battery_percent':None})
                assert changed.status_code==202,changed.text
                current=(await client.call_tool('audi_get_status',{})).structured_content['vehicle']['camper']
                assert current['total_seconds']==10800 and current['min_battery_percent'] is None
                update=await client.call_tool('audi_update_camper',{'request_id':'agent_update_001','session_id':session,'total_hours':4,'min_battery_percent':20})
                assert not update.is_error and update.structured_content['state']=='succeeded'
                bad=await client.call_tool('audi_update_camper',{'request_id':'agent_update_bad','session_id':session,'total_hours':4})
                assert bad.is_error  # no implicit default on update
                assert backend.commands==['start']
                stopped=await http.post(url+'/api/camper/stop',headers={'Origin':url,'X-CSRF-Token':status['csrf']},json={'request_id':'ui_stop_001'})
                assert stopped.status_code==202
                release.set();await asyncio.to_thread(vehicle._worker.join,3)
                final=await client.call_tool('audi_get_operation',{'operation_id':stopped.json()['operation_id']})
                assert final.structured_content['state']=='succeeded'
                assert final.structured_content['result']['camper']['stop_confirmed']
    try:asyncio.run(run())
    finally:release.set();server.shutdown();thread.join(5);server.server_close()
    assert backend.commands==['start','stop']
