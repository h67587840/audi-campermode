"""One ASGI listener for the existing browser routes and authenticated /mcp."""
from contextlib import asynccontextmanager
from email.message import Message
from io import BytesIO
import json
import os
import socket
import threading

import anyio
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

from .mcp_auth import Credentials, TOOL_SCOPES
from .mcp_server import make_mcp
from .web import build_handler, configured_origins


class Boundary:
    def __init__(self, app, credentials, origins, proxy_peer=None):
        self.app, self.credentials, self.origins = app, credentials, origins
        self.proxy_peer = proxy_peer

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if self.proxy_peer is not None:
            client = scope.get('client')
            if not client or client[0] not in ('127.0.0.1', self.proxy_peer):
                return await JSONResponse({'error': 'proxy_peer_required'}, 403)(scope, receive, send)
        if scope['path'] != '/mcp':
            return await self.app(scope, receive, send)
        headers = {}
        for key, value in scope['headers']:
            key = key.lower()
            if key in headers and key in {b'host',b'authorization',b'origin'}:
                return await JSONResponse({'error':'duplicate_header'}, 400)(scope,receive,send)
            headers[key] = value.decode('latin1')
        origin = self.origins.get(headers.get(b'host','').lower())
        if origin is None or (b'origin' in headers and headers[b'origin'] != origin):
            return await JSONResponse({'error':'host_or_origin_denied'},403)(scope,receive,send)
        client = self.credentials.authenticate(headers.get(b'authorization'))
        if client is None:
            return await JSONResponse({'error':'authentication_required'},401,
                        headers={'WWW-Authenticate':'Bearer realm="audi-connect"'})(scope,receive,send)
        scope['audi_principal'] = client['principal']
        scope['audi_scopes'] = client['scopes']
        body = b''
        deadline = anyio.current_time() + 10
        while True:
            try:
                with anyio.fail_after(max(0, deadline - anyio.current_time())):
                    message = await receive()
            except TimeoutError:
                return await JSONResponse({'error':'request_timeout'},408)(scope,receive,send)
            if message['type'] == 'http.disconnect':
                return
            body += message.get('body',b'')
            if len(body) > 65536:
                return await JSONResponse({'error':'request_too_large'},413)(scope,receive,send)
            if not message.get('more_body'):
                break
        try:
            data = json.loads(body) if body else {}
            if isinstance(data, list):
                return await JSONResponse({'error':'batch_not_supported'},400)(scope,receive,send)
            if isinstance(data, dict) and data.get('method') == 'tools/call':
                params = data.get('params')
                name = params.get('name') if isinstance(params, dict) else None
                required = TOOL_SCOPES.get(name,'status') if isinstance(name,str) else 'status'
                if required not in client['scopes']:
                    return await JSONResponse({'error':'insufficient_scope','required_scope':required},403)(scope,receive,send)
        except (ValueError, TypeError):
            pass  # SDK validates protocol inputs. Never log the request body.
        consumed = False
        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {'type':'http.request','body':body,'more_body':False}
            return await receive()
        await self.app(scope, replay, send)


def make_app(connect, auth_file, *, port=8080, vpn_hosts=(), https_origin=None, proxy_peer=None):
    origins = configured_origins(port, vpn_hosts, https_origin)
    credentials = Credentials(auth_file)
    handler_class = build_handler(connect.simulation, connect.directory, origins,
                                  audi_enabled=connect.vehicle is not None, vehicle=connect.vehicle, connect=connect)
    async def browser(request):
        # Adapt existing tested browser/login handlers in-process; no internal HTTP proxy.
        body = bytearray()
        try:
            with anyio.fail_after(10):
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > 16384:
                        return JSONResponse({'error':'request_too_large'},413)
        except TimeoutError:
            return JSONResponse({'error':'request_timeout'},408)
        def dispatch():
            handler = object.__new__(handler_class)
            handler.headers = Message()
            for k,v in request.headers.items():
                handler.headers[k] = v
            # Length reflects actual buffered body, not a spoofed Content-Length.
            del handler.headers['Content-Length']
            handler.headers['Content-Length'] = str(len(body))
            handler.path = request.url.path + ('?' + request.scope['query_string'].decode('ascii') if request.scope['query_string'] else '')
            handler.rfile = BytesIO(body)
            def respond(status, value, content_type='application/json', cookie=None, location=None):
                if not isinstance(value, str):
                    value = json.dumps(value, ensure_ascii=False, allow_nan=False)
                headers = {'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
                           'Content-Security-Policy':"default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"}
                if cookie:
                    headers['Set-Cookie'] = cookie
                if location:
                    headers['Location'] = location
                return Response(value,status,headers,media_type=content_type)
            handler.respond = respond
            try:
                return handler.do_GET() if request.method == 'GET' else handler.do_POST()
            except Exception:
                return JSONResponse({'error':'request_failed'},503)
        return await anyio.to_thread.run_sync(dispatch)

    mcp = make_mcp(connect)
    from mcp.server.transport_security import TransportSecuritySettings
    sdk_app = mcp.streamable_http_app(json_response=True, stateless_http=True, max_request_body_size=65536,
                 transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    # Boundary performs exact Host/Origin checks for all MCP traffic, including non-browser clients.
    @asynccontextmanager
    async def lifespan(app):
        async with sdk_app.router.lifespan_context(sdk_app):
            yield
    async def route(scope, receive, send):
        if scope['path'] == '/mcp':
            return await sdk_app(scope,receive,send)
        return await browser_app(scope,receive,send)
    browser_app = Starlette(routes=[Route('/{path:path}',browser,methods=['GET','POST'])])
    app = Starlette(lifespan=lifespan)
    # Keep the SDK lifespan while dispatching paths without an extra mount prefix or redirect.
    class Dispatch:
        async def __call__(self, scope, receive, send):
            if scope['type'] == 'lifespan':
                return await app(scope,receive,send)
            return await route(scope,receive,send)
    return Boundary(Dispatch(), credentials, origins, proxy_peer)



class HTTPServer:
    """Small lifecycle adapter used by the existing single-owner runtime."""
    def __init__(self, connect, auth_file, host, port, **kwargs):
        self.socket = socket.socket()
        try:
            option = socket.SO_EXCLUSIVEADDRUSE if os.name == 'nt' else socket.SO_REUSEADDR
            self.socket.setsockopt(socket.SOL_SOCKET, option, 1)
            self.socket.bind((host, port))
            self.server_address = self.socket.getsockname()
            self.server_port = self.server_address[1]
            app = make_app(connect, auth_file, port=self.server_port, **kwargs)
            self.server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None,
                                           proxy_headers=kwargs.get('proxy_peer') is None,
                                           log_level='critical', timeout_graceful_shutdown=15))
        except BaseException:
            self.socket.close()
            raise
        self.done = threading.Event()

    def serve_forever(self):
        try:
            self.server.run(sockets=[self.socket])
        finally:
            self.done.set()

    def shutdown(self):
        self.server.should_exit = True
        self.done.wait(20)

    def server_close(self):
        self.socket.close()
