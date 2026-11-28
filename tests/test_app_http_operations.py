"""Approved-operation HTTP transport tests using synthetic streams and loopback."""
import asyncio
from contextlib import asynccontextmanager
import ipaddress
import os
import unittest
from unittest.mock import patch

from dream.core import app_http_operations as mod

async def yes():
    return True

class Reader:
    def __init__(self, data=b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok', chunks=None, hook=None):
        self.data = data
        self.chunks = list(chunks) if chunks is not None else None
        self.hook = hook
    async def read(self, n):
        if self.hook:
            await self.hook()
        if self.chunks is not None:
            return self.chunks.pop(0) if self.chunks else b''
        data, self.data = self.data[:n], self.data[n:]
        return data

class Writer:
    def __init__(self, drain_hook=None, close_hook=None, write_error=False):
        self.writes = []
        self.closed = False
        self.aborted = False
        self.drain_hook = drain_hook
        self.close_hook = close_hook
        self.write_error = write_error
        self.transport = self
    def write(self, data):
        self.writes.append(data)
        if self.write_error:
            raise OSError('PRIVATE-TOKEN body-query-header')
    async def drain(self):
        if self.drain_hook:
            await self.drain_hook()
    def close(self):
        self.closed = True
    async def wait_closed(self):
        if self.close_hook:
            await self.close_hook()
    def abort(self):
        self.aborted = True

class Harness:
    def __init__(self, *, addresses=None, reader=None, writer=None, dns_hook=None, connect_hook=None):
        self.addresses = ['93.184.216.34'] if addresses is None else addresses
        self.reader = reader or Reader()
        self.writer = writer or Writer()
        self.dns_hook = dns_hook
        self.connect_hook = connect_hook
        self.resolves = []
        self.connects = []
        self.http = mod.OperationsHTTP(resolver=self.resolve, connector=self.connect)
    async def resolve(self, host, port):
        self.resolves.append((host, port))
        if self.dns_hook:
            await self.dns_hook()
        return self.addresses
    async def connect(self, *args):
        self.connects.append(args)
        if self.connect_hook:
            await self.connect_hook()
        return self.reader, self.writer
    async def request(self, method='GET', url='https://fixture.invalid/api/items?token=PRIVATE-TOKEN', **kwargs):
        kwargs.setdefault('approved_base', 'https://fixture.invalid/api')
        kwargs.setdefault('authorize', yes)
        return await self.http.request(method, url, **kwargs)

class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def error(self, harness, *, code=None, sent=False, **kwargs):
        with self.assertRaises(mod.OperationsHTTPError) as result:
            await harness.request(**kwargs)
        error = result.exception
        self.assertEqual(error.dispatch_possible, sent)
        if code:
            self.assertEqual(error.code, code)
        self.assertNotIn('PRIVATE-TOKEN', str(error))
        self.assertNotIn('PRIVATE-TOKEN', repr(error))
        return error

    async def test_methods_real_loopback_query_body_headers_and_no_ambient_proxy(self):
        captured = []
        tasks = set()
        async def serve(reader, writer):
            tasks.add(asyncio.current_task())
            try:
                head = await reader.readuntil(b'\r\n\r\n')
                length = next(int(line.split(b':',1)[1]) for line in head.split(b'\r\n') if line.lower().startswith(b'content-length:'))
                body = await reader.readexactly(length)
                captured.append((head, body))
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nSet-Cookie: fixture=never-replay\r\n\r\nok')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                tasks.discard(asyncio.current_task())
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        base = f'http://127.0.0.1:{port}/api'
        proxy_env = {k: 'http://127.0.0.1:1' for k in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy')}
        http = mod.OperationsHTTP()
        try:
            with patch.dict(os.environ, proxy_env):
                for method in ('GET','POST','PUT','PATCH','DELETE'):
                    body = b'' if method == 'GET' else b'{"payload":"exact\\nbytes"}'
                    query = '?q=a%26b%2Bc+%E2%98%83&percent=%25&control=%0D%0A'
                    result = await http.request(method, base + '/item' + query, approved_base=base, authorize=yes,
                                                body=body, headers={'Authorization':'Bearer fixture-only','X-API-Key':'fixture-key'})
                    self.assertEqual(result.body, b'ok')
                    head, actual = captured[-1]
                    self.assertTrue(head.startswith((method + ' /api/item' + query + ' HTTP/1.1\r\n').encode()))
                    self.assertIn(f'Host: 127.0.0.1:{port}\r\n'.encode(), head)
                    self.assertIn(b'Authorization: Bearer fixture-only\r\n', head)
                    self.assertIn(b'X-API-Key: fixture-key\r\n', head)
                    self.assertNotIn(b'Cookie:', head)
                    self.assertEqual(actual, body)
            self.assertEqual(len(captured),5)
        finally:
            server.close()
            await server.wait_closed()
            if tasks:
                await asyncio.gather(*tasks)

    async def test_numeric_pin_original_host_and_no_second_resolution(self):
        h = Harness()
        await h.request()
        self.assertEqual(h.resolves, [('fixture.invalid',443)])
        self.assertEqual(h.connects, [('93.184.216.34',443,'fixture.invalid',True)])
        self.assertIn(b'Host: fixture.invalid\r\n', h.writer.writes[0])
        self.assertTrue(h.writer.closed)

    async def test_default_numeric_helper_reused_without_second_dns(self):
        async def serve(reader, writer):
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 204 No Content\r\n\r\n')
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(serve,'127.0.0.1',0)
        port=server.sockets[0].getsockname()[1]
        async def resolved(host, port):
            return ['127.0.0.1']
        try:
            http=mod.OperationsHTTP(resolver=resolved)
            loop=asyncio.get_running_loop()
            with patch.object(loop,'getaddrinfo',side_effect=AssertionError('second DNS')):
                result=await http.request('GET',f'http://localhost:{port}/',approved_base=f'http://localhost:{port}',authorize=yes)
            self.assertEqual(result.status,204)
        finally:
            server.close(); await server.wait_closed()

    async def test_default_dns_helper_owned_localhost(self):
        answers=await mod._resolve('localhost',80)
        self.assertTrue(answers)
        self.assertTrue(all(ipaddress.ip_address(x).is_loopback for x in answers))

    async def test_address_policy(self):
        cases=[(['93.184.216.34'],False,True),(['10.2.3.4'],False,False),(['10.2.3.4'],True,True),
               (['172.16.1.1'],True,True),(['192.168.1.1'],True,True),(['fd00::123'],True,True),
               (['fd00:ec2::254'],True,False),(['fd00:ec2::23'],True,False),
               (['127.0.0.1'],True,True),(['::1'],True,True),(['::1'],False,False),
               (['93.184.216.34','10.1.2.3'],True,False),(['93.184.216.34','127.0.0.1'],True,False),
               (['169.254.169.254'],True,False),(['168.63.129.16'],True,False),(['100.100.100.200'],True,False),
               (['224.0.0.1'],True,False),(['0.0.0.0'],True,False),(['255.255.255.255'],True,False),
               (['240.0.0.1'],True,False),(['192.0.0.192'],True,False),(['192.88.99.1'],True,False),
               (['fe80::1'],True,False),(['ff02::1'],True,False),(['::'],True,False),
               (['64:ff9b::7f00:1'],True,False),(['::ffff:127.0.0.1'],True,False),
               (['2002:7f00:1::'],True,False),(['2001::1'],True,False),(['fe80::1%lo'],True,False),
               ([],True,False),(['not-an-ip'],True,False),(['127.0.0.1']*33,True,False)]
        for addresses, private, valid in cases:
            with self.subTest(addresses=addresses,allow_private=private):
                h=Harness(addresses=addresses)
                if valid:
                    await h.request(allow_private=private)
                    self.assertEqual(h.connects[0][0],addresses[0])
                else:
                    await self.error(h,code='address',allow_private=private)
                    self.assertEqual(h.connects,[])

    async def test_plain_http_exact_owner_loopback_only(self):
        for host,addresses,allowed in [('localhost',['127.0.0.1'],True),('127.0.0.2',None,True),
                                    ('[::1]',None,True),('localhost',['93.184.216.34'],False),
                                    ('localhost',['127.0.0.1','93.184.216.34'],False),
                                    ('fixture.invalid',['127.0.0.1'],False),('10.0.0.1',None,False)]:
            with self.subTest(host=host,addresses=addresses):
                h=Harness(addresses=addresses)
                url=f'http://{host}:3344/api'
                if allowed:
                    await h.request(url=url,approved_base=url,allow_private=True)
                    self.assertFalse(h.connects[0][3])
                else:
                    await self.error(h,url=url,approved_base=url,allow_private=True)
                    self.assertEqual(h.connects,[])

    async def test_exact_origin_prefix_and_ambiguous_paths(self):
        urls=['https://other.invalid/api/x','https://fixture.invalid:444/api/x','http://fixture.invalid/api/x',
              'https://fixture.invalid/apix','https://fixture.invalid/api/../x',
              'https://fixture.invalid/api/%2e%2e/x','https://fixture.invalid/api/%252e%252e/x',
              'https://fixture.invalid/api/%2f../x','https://fixture.invalid/api//x',
              'https://fixture.invalid/api/..;x/y','https://fixture.invalid/api/x#secret',
              'https://fixture.invalid/api/x\\y','https://user:PRIVATE-TOKEN@fixture.invalid/api',
              'https://fixture.invalid/api/x\nPRIVATE-TOKEN','https://fixture.invalid/api/%zz',
              'https://fixture.invalid/api/%00','https://fixture.invalid./api',
              'https://fixture.invalid/api/'+'x'*8192]
        for url in urls:
            with self.subTest(url=url):
                h=Harness()
                await self.error(h,url=url)
                self.assertFalse(h.resolves or h.connects)
        for url in ('https://fixture.invalid/api','https://fixture.invalid:443/api/x','https://fixture.invalid/api/caf%C3%A9?q=%23%2F%25%00'):
            await Harness().request(url=url)

    async def test_invalid_requests_headers_and_bounds_before_network(self):
        cases=[{'method':'HEAD'},{'method':'get'},{'method':'CONNECT'},{'method':'GET','body':b'x'},
               {'method':'POST','purpose':'import'},{'purpose':'other'},{'body':'x'},
               {'method':'POST','body':b'x'*(mod.MAX_REQUEST+1)}, {'allow_private':1},
               {'headers':{'X-Test':'line\r\nPRIVATE-TOKEN'}},{'headers':{'X-Test':'snowman☃'}},
               {'headers':[('x','1'),('X','2')]},{'headers':{'Bad Name':'x'}},
               {'headers':{'X':'x'*16384}},{'headers':{f'X-{i}':'v' for i in range(61)}},
               {'headers':object()},{'headers':['bad']},{'authorize':None}]
        cases += [{'headers':{name:'PRIVATE-TOKEN'}} for name in ('Host','Content-Length','Transfer-Encoding','Connection',
                  'Cookie','Proxy-Authorization','X-Forwarded-Host','Forwarded','Expect','Upgrade','Content-Encoding','Accept-Encoding','Trailer','Sec-WebSocket-Key','X-HTTP-Method-Override')]
        for kwargs in cases:
            with self.subTest(keys=list(kwargs),header=list(kwargs.get('headers',{}))[:1] if isinstance(kwargs.get('headers'),dict) else ''):
                h=Harness()
                await self.error(h,**kwargs)
                self.assertFalse(h.resolves or h.connects)

    async def test_exact_true_authorization(self):
        for value in (None,False,0,1,'yes',[],{},object()):
            async def guard(): return value
            h=Harness()
            await self.error(h,authorize=guard,code='unauthorized')
            self.assertFalse(h.resolves or h.connects)

    async def test_revocation_after_dns_connect_drain_read_and_close(self):
        for stage in ('dns','connect','drain','read','close'):
            with self.subTest(stage=stage):
                allowed=True
                async def guard(): return allowed
                async def revoke():
                    nonlocal allowed
                    allowed=False
                writer=Writer(drain_hook=revoke if stage=='drain' else None,close_hook=revoke if stage=='close' else None)
                reader=Reader(hook=revoke if stage=='read' else None)
                h=Harness(writer=writer,reader=reader,dns_hook=revoke if stage=='dns' else None,connect_hook=revoke if stage=='connect' else None)
                await self.error(h,method='POST',body=b'PRIVATE-TOKEN',authorize=guard,code='unauthorized',sent=stage in ('drain','read','close'))
                self.assertEqual(len(writer.writes),0 if stage in ('dns','connect') else 1 if stage=='drain' else 2)
                if stage!='dns': self.assertTrue(writer.closed)

    async def test_cancellation_dispatch_metadata_and_no_retry(self):
        for stage in ('dns','connect','drain','read'):
            with self.subTest(stage=stage):
                entered=asyncio.Event()
                async def block():
                    entered.set()
                    await asyncio.Future()
                h=Harness(dns_hook=block if stage=='dns' else None,connect_hook=block if stage=='connect' else None,
                          writer=Writer(drain_hook=block if stage=='drain' else None),reader=Reader(hook=block if stage=='read' else None))
                task=asyncio.create_task(h.request(method='POST',body=b'PRIVATE-TOKEN'))
                await entered.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError) as error: await task
                self.assertEqual(error.exception.dispatch_possible,stage in ('drain','read'))
                self.assertLessEqual(len(h.connects),1)
                self.assertEqual(asyncio.get_running_loop()._dream_app_operations_http_gate.total,0)
                if stage in ('drain','read'): self.assertTrue(h.writer.closed)

    async def test_repeated_cancellation_retains_cleanup_and_capacity(self):
        reading,closing,release=asyncio.Event(),asyncio.Event(),asyncio.Event()
        async def read(): reading.set(); await asyncio.Future()
        async def close(): closing.set(); await release.wait()
        h=Harness(reader=Reader(hook=read),writer=Writer(close_hook=close))
        task=asyncio.create_task(h.request())
        await reading.wait(); task.cancel(); await closing.wait()
        gate=asyncio.get_running_loop()._dream_app_operations_http_gate
        self.assertEqual(gate.total,1); self.assertEqual(gate.slots._value,3)
        task.cancel(); await asyncio.sleep(0); task.cancel(); await asyncio.sleep(0)
        self.assertFalse(task.done()); self.assertEqual(gate.total,1)
        release.set()
        with self.assertRaises(asyncio.CancelledError) as error: await task
        self.assertTrue(error.exception.dispatch_possible)
        self.assertEqual(gate.total,0); self.assertEqual(gate.slots._value,4)

    async def test_stuck_close_is_bounded_and_aborted(self):
        async def never(): await asyncio.Future()
        h=Harness(writer=Writer(close_hook=never))
        await asyncio.wait_for(h.request(),1)
        self.assertTrue(h.writer.aborted)
        self.assertEqual(asyncio.get_running_loop()._dream_app_operations_http_gate.total,0)

    async def test_admission_across_instances_queue_revocation_and_overload(self):
        entered=0
        started,release=asyncio.Event(),asyncio.Event()
        async def block():
            nonlocal entered
            entered+=1
            if entered==4: started.set()
            await release.wait()
        hs=[Harness(dns_hook=block) for _ in range(20)]
        tasks=[asyncio.create_task(h.request()) for h in hs]
        await started.wait(); await asyncio.sleep(0)
        gate=asyncio.get_running_loop()._dream_app_operations_http_gate
        self.assertEqual(entered,4); self.assertEqual(gate.total,20)
        extra=Harness()
        await self.error(extra,code='busy')
        self.assertFalse(extra.resolves or extra.connects)
        for t in tasks: t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        self.assertEqual(gate.total,0); self.assertEqual(gate.slots._value,4)
        await Harness().request()

    async def test_queue_rechecks_revocation(self):
        started,release=asyncio.Event(),asyncio.Event()
        count=0
        async def block():
            nonlocal count
            count+=1
            if count==4: started.set()
            await release.wait()
        active=[asyncio.create_task(Harness(dns_hook=block).request()) for _ in range(4)]
        await started.wait()
        allowed=True
        async def guard(): return allowed
        h=Harness(); queued=asyncio.create_task(h.request(authorize=guard))
        await asyncio.sleep(0); allowed=False; release.set()
        await asyncio.gather(*active)
        with self.assertRaises(mod.OperationsHTTPError) as error: await queued
        self.assertEqual(error.exception.code,'unauthorized')
        self.assertFalse(h.resolves or h.connects)

    async def test_deadlines_cover_queue_dns_connect_read_and_authorization(self):
        for stage in ('dns','connect','read','authorize'):
            async def never(): await asyncio.Future()
            h=Harness(dns_hook=never if stage=='dns' else None,connect_hook=never if stage=='connect' else None,reader=Reader(hook=never if stage=='read' else None))
            with self.subTest(stage=stage), patch.object(mod,'OPERATION_TIMEOUT',.02):
                await self.error(h,code='timeout',sent=stage=='read',authorize=never if stage=='authorize' else yes)
                self.assertEqual(asyncio.get_running_loop()._dream_app_operations_http_gate.total,0)
        gate=mod._Gate(); asyncio.get_running_loop()._dream_app_operations_http_gate=gate
        for _ in range(4): await gate.slots.acquire()
        with patch.object(mod,'IMPORT_TIMEOUT',.02):
            await self.error(Harness(),code='timeout',purpose='import')
        self.assertEqual(gate.total,0)
        for _ in range(4): gate.slots.release()

    async def test_http_errors_are_results_and_representations_redact(self):
        for status in (200,400,401,403,404,429,500,503):
            wire=f'HTTP/1.1 {status} Result\r\nContent-Length: 14\r\nX-Token: PRIVATE-TOKEN\r\n\r\nPRIVATE-TOKEN!'.encode()
            h=Harness(reader=Reader(wire))
            result=await h.request()
            self.assertEqual(result.status,status)
            self.assertEqual(result.body,b'PRIVATE-TOKEN!')
            self.assertNotIn('PRIVATE-TOKEN',repr(result))
            self.assertEqual(len(h.connects),1)

    async def test_no_redirect_compression_upgrade_or_retry(self):
        wires=[b'HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/PRIVATE-TOKEN\r\nContent-Length: 0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 0\r\n\r\n',
               b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nshort']
        for wire in wires:
            h=Harness(reader=Reader(wire))
            await self.error(h,sent=True)
            self.assertEqual(len(h.connects),1); self.assertTrue(h.writer.closed)
        async def failure(): raise OSError('PRIVATE-TOKEN')
        h=Harness(addresses=['93.184.216.34','93.184.216.35'],connect_hook=failure)
        await self.error(h)
        self.assertEqual(len(h.connects),1)
        h=Harness(writer=Writer(write_error=True))
        await self.error(h,sent=True)
        self.assertEqual(len(h.writer.writes),1)

    async def test_framing_strictness_and_limits(self):
        wires=[b'HTTP/1.1 200 OK\nContent-Length: 0\n\n',
               b'HTTP/1.2 200 OK\r\nContent-Length: 0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nX: a\r\n b\r\nContent-Length: 0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\nContent-Length: 1\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nX: '+b'x'*16384+b'\r\n\r\n',
               b'HTTP/1.1 200 OK\r\n'+b'X: x\r\n'*65+b'Content-Length: 0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\n'+b'Content-Length: 0\r\n'*65+b'\r\n',
               b'HTTP/1.1 100 Continue\r\n\r\n'*9+b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n',
               b'HTTP/1.1 100 Continue\r\n'+b'X: x\r\n'*40+b'\r\nHTTP/1.1 200 OK\r\n'+b'Y: y\r\n'*25+b'Content-Length: 0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nTrailer: X-Secret\r\n\r\n0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nX: PRIVATE-TOKEN\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\ng\r\nxxx\r\n0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\nextra',
               b'PRIVATE-TOKEN', b'']
        for i,wire in enumerate(wires):
            with self.subTest(case=i):
                h=Harness(reader=Reader(wire))
                await self.error(h,sent=True)
                self.assertTrue(h.writer.closed)

    async def test_valid_chunked_informational_close_delimited_and_fragmentation(self):
        for wire in [b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;valid=extension\r\nok\r\n0\r\n\r\n',
                     b'HTTP/1.1 100 Continue\r\nX: yes\r\n\r\nHTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok',
                     b'HTTP/1.0 200 OK\r\n\r\nok']:
            for split in (False,True):
                h=Harness(reader=Reader(wire,chunks=[bytes([x]) for x in wire] if split else None))
                self.assertEqual((await h.request()).body,b'ok')

    async def test_request_response_body_bounds(self):
        for purpose,size,success in [('operation',mod.MAX_OPERATION_RESPONSE,True),('operation',mod.MAX_OPERATION_RESPONSE+1,False),
                                     ('import',mod.MAX_IMPORT_RESPONSE,True),('import',mod.MAX_IMPORT_RESPONSE+1,False)]:
            with self.subTest(purpose=purpose,size=size):
                wire=f'HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n\r\n'.encode()+b'x'*size
                h=Harness(reader=Reader(wire))
                if success: self.assertEqual(len((await h.request(purpose=purpose)).body),size)
                else: await self.error(h,purpose=purpose,sent=True,code='limit')
        for wire in [b'HTTP/1.0 200 OK\r\n\r\n'+b'x'*(mod.MAX_OPERATION_RESPONSE+1),
                     b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n100001\r\n'+b'x'*(mod.MAX_OPERATION_RESPONSE+1)+b'\r\n0\r\n\r\n']:
            await self.error(Harness(reader=Reader(wire)),sent=True,code='limit')
        h=Harness()
        await h.request(method='POST',body=b'x'*mod.MAX_REQUEST)
        self.assertEqual(len(h.writer.writes[1]),mod.MAX_REQUEST)

    async def test_chunk_overhead_bound(self):
        wire=b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'+(b'1;long='+b'x'*8000+b'\r\nx\r\n')*9+b'0\r\n\r\n'
        await self.error(Harness(reader=Reader(wire)),sent=True,code='limit')

    async def test_encoded_semicolon_refused_before_network(self):
        for encoded in ('%3b', '%3B'):
            with self.subTest(encoded=encoded):
                h = Harness()
                await self.error(h, url='https://fixture.invalid/api/..' + encoded + '/secret', code='invalid')
                self.assertEqual(h.resolves, [])
                self.assertEqual(h.connects, [])
                self.assertEqual(h.writer.writes, [])

    async def test_site_local_ipv6_refused_even_with_private_access(self):
        for ip in ('fec0::1', 'fee0::1', 'feff:ffff::1'):
            for private in (False, True):
                with self.subTest(ip=ip, private=private):
                    h = Harness(addresses=[ip])
                    await self.error(h, allow_private=private, code='address')
                    self.assertEqual(h.connects, [])
                    self.assertEqual(h.writer.writes, [])

    async def test_terminal_chunk_counts_toward_aggregate_overhead(self):
        head = b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
        chunks = (b'1;pad=' + b'x' * 7900 + b'\r\nx\r\n') * 8
        terminal = b'0;pad=' + b'x' * 7900 + b'\r\n\r\n'
        await self.error(Harness(reader=Reader(head + chunks + terminal)), sent=True, code='limit')

    async def test_exact_framing_limit_excludes_body_payload(self):
        head = b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n'
        for limit, accepted in ((len(head), True), (len(head) - 1, False)):
            with self.subTest(limit=limit), patch.object(mod, 'MAX_OVERHEAD', limit):
                h = Harness(reader=Reader(head + b'ok'))
                if accepted:
                    self.assertEqual((await h.request()).body, b'ok')
                else:
                    await self.error(h, sent=True, code='limit')

    async def test_malformed_chunk_framing_never_published(self):
        head = b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
        for ending in (b'0\r\n\n', b'0;bad=\x00\r\n\r\n',
                       b'0;bad=\x7f\r\n\r\n', b'0;bad="unfinished\r\n\r\n'):
            wire = head + b'1\r\nx\r\n' + ending
            for fragment in (1, 7, len(wire)):
                with self.subTest(ending=ending, fragment=fragment):
                    chunks = [wire[i:i + fragment] for i in range(0, len(wire), fragment)]
                    await self.error(Harness(reader=Reader(chunks=chunks)), sent=True, code='framing')

    async def test_valid_chunk_extensions_and_binary_payload(self):
        payload = bytes(range(256))
        wire = (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
                b'100;name="escaped\\\"quote";flag\r\n' + payload + b'\r\n0\r\n\r\n')
        for fragment in (1, 7, len(wire)):
            with self.subTest(fragment=fragment):
                chunks = [wire[i:i + fragment] for i in range(0, len(wire), fragment)]
                self.assertEqual((await Harness(reader=Reader(chunks=chunks)).request()).body, payload)

    async def test_slow_authorization_counts_toward_admission(self):
        entered=0
        started=asyncio.Event()
        async def guard():
            nonlocal entered
            entered+=1
            if entered==4: started.set()
            await asyncio.Future()
        tasks=[asyncio.create_task(Harness().request(authorize=guard)) for _ in range(20)]
        try:
            await started.wait(); await asyncio.sleep(0)
            self.assertEqual(entered,4)
            await self.error(Harness(),code='busy')
            self.assertEqual(asyncio.get_running_loop()._dream_app_operations_http_gate.total,20)
        finally:
            for task in tasks: task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
        self.assertEqual(asyncio.get_running_loop()._dream_app_operations_http_gate.total,0)

    async def test_cumulative_header_bytes_complete_and_informational(self):
        wires=[b'HTTP/1.1 100 Continue\r\nX: '+b'x'*9000+b'\r\n\r\nHTTP/1.1 200 OK\r\nY: '+b'y'*9000+b'\r\nContent-Length: 0\r\n\r\n',
               b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\nX: '+b'x'*17000+b'\r\n\r\n']
        for wire in wires:
            await self.error(Harness(reader=Reader(wire)),sent=True)

    async def test_real_loopback_refusals_deadline_and_cancel_are_not_replayed(self):
        tasks=set()
        captured=[]
        dispatch=asyncio.Event()
        async def serve(reader,writer):
            tasks.add(asyncio.current_task())
            try:
                head=await reader.readuntil(b'\r\n\r\n')
                target=head.split(b' ',2)[1]
                captured.append(target)
                dispatch.set()
                if target==b'/redirect':
                    writer.write(b'HTTP/1.1 302 Found\r\nLocation: /followed\r\nContent-Length: 0\r\n\r\n')
                elif target==b'/malformed':
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nshort')
                else:
                    await reader.read()
                    return
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                tasks.discard(asyncio.current_task())
        server=await asyncio.start_server(serve,'127.0.0.1',0)
        base=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
        http=mod.OperationsHTTP()
        try:
            for path in ('/redirect','/malformed'):
                with self.assertRaises(mod.OperationsHTTPError) as error:
                    await http.request('DELETE',base+path,approved_base=base,authorize=yes)
                self.assertTrue(error.exception.dispatch_possible)
            with patch.object(mod,'OPERATION_TIMEOUT',.04):
                with self.assertRaises(mod.OperationsHTTPError) as error:
                    await http.request('DELETE',base+'/slow',approved_base=base,authorize=yes)
                self.assertEqual(error.exception.code,'timeout')
                self.assertTrue(error.exception.dispatch_possible)
            dispatch.clear()
            task=asyncio.create_task(http.request('DELETE',base+'/cancel',approved_base=base,authorize=yes))
            await dispatch.wait(); task.cancel()
            with self.assertRaises(asyncio.CancelledError) as error: await task
            self.assertTrue(error.exception.dispatch_possible)
            self.assertEqual(captured,[b'/redirect',b'/malformed',b'/slow',b'/cancel'])
        finally:
            server.close(); await server.wait_closed()
            if tasks: await asyncio.gather(*tasks)

if __name__=='__main__':
    unittest.main(verbosity=2)
