#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests the asyncio client and server

This module uses async/await: it cannot be parsed by Python 2, which ignores
it (see run_tests.sh).

:license: Apache License 2.0
"""

# Standard library
import asyncio
import json
import socket
import struct
import threading
import tracemalloc
import unittest

try:
    from jsonrpclib.aio import (
        AsyncJSONRPCDispatcher,
        AsyncJSONRPCServer,
        AsyncMultiCall,
        AsyncServerProxy,
    )
except ImportError:
    raise unittest.SkipTest("jsonrpclib.aio requires Python 3.7+")

# JSON-RPC library
import jsonrpclib.aio
import jsonrpclib.config
import jsonrpclib.SimpleJSONRPCServer as server_module
from jsonrpclib import ServerProxy
from jsonrpclib.jsonrpc import ProtocolError, TransportError
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer
from tests.utilities import HOSTILE_RESPONSES, INVALID_CREDENTIALS_URIS

# ------------------------------------------------------------------------------

HOST = "127.0.0.1"


def add(a, b):
    return a + b


async def async_add(a, b):
    await asyncio.sleep(0)
    return a + b


async def async_fail():
    raise ValueError("secret detail")


def fail():
    raise ValueError("secret detail")


async def sleep(duration):
    await asyncio.sleep(duration)
    return duration


def echo(value):
    return value


class Counter:
    """
    Notification target
    """

    def __init__(self):
        self.count = 0

    async def incr(self, step=1):
        self.count += step

    def get(self):
        return self.count


# ------------------------------------------------------------------------------


class AioTests(unittest.TestCase):
    """
    Tests the asyncio client and server, and their interoperability with the
    synchronous ones
    """

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.counter = Counter()

    def tearDown(self):
        self.loop.close()

    def run_async(self, coro):
        return self.loop.run_until_complete(coro)

    def make_server(self, **kwargs):
        server = AsyncJSONRPCServer((HOST, 0), **kwargs)
        for func in (add, async_add, async_fail, fail, sleep, echo):
            server.register_function(func)
        server.register_function(self.counter.incr, "incr")
        server.register_function(self.counter.get, "get")
        return server

    @staticmethod
    def url(server):
        host, port = server.server_address
        return f"http://{host}:{port}"

    def test_calls(self):
        """
        Async client against the async server
        """
        cases = [
            ("add", (1, 2), {}, 3),
            ("async_add", (1, 2), {}, 3),
            ("async_add", (), {"a": "x", "b": "y"}, "xy"),
            ("echo", ([1, {"a": None}],), {}, [1, {"a": None}]),
        ]

        async def scenario():
            async with self.make_server() as server:
                async with AsyncServerProxy(self.url(server)) as proxy:
                    for name, args, kwargs, expected in cases:
                        with self.subTest(method=name, args=args):
                            method = getattr(proxy, name)
                            result = await method(*args, **kwargs)
                            self.assertEqual(result, expected)

        self.run_async(scenario())

    def test_errors(self):
        """
        Errors have the codes and hidden details of the synchronous server
        """
        cases = [
            ("unknown", (), -32601),
            ("add", (1,), -32602),
            ("async_add", (1, 2, 3), -32602),
            ("async_fail", (), -32603),
            ("fail", (), -32603),
        ]

        async def scenario():
            async with self.make_server() as server:
                async with AsyncServerProxy(self.url(server)) as proxy:
                    for name, args, code in cases:
                        with self.subTest(method=name):
                            with self.assertRaises(ProtocolError) as ctx:
                                await getattr(proxy, name)(*args)
                            self.assertEqual(ctx.exception.args[0][0], code)
                            self.assertNotIn("secret", ctx.exception.args[0][1])

        self.run_async(scenario())

    def test_notify_and_batch(self):
        """
        Notifications and batches
        """

        async def scenario():
            async with self.make_server() as server:
                async with AsyncServerProxy(self.url(server)) as proxy:
                    self.assertIsNone(await proxy._notify.incr(2))
                    self.assertEqual(await proxy.get(), 2)

                    batch = AsyncMultiCall(proxy)
                    batch.add(1, 2)
                    batch._notify.incr(3)
                    batch.async_add(3, 4)
                    batch.unknown()
                    results = await batch()
                    self.assertEqual(len(results), 3)
                    self.assertEqual([results[0], results[1]], [3, 7])
                    with self.assertRaises(ProtocolError):
                        results[2]
                    self.assertEqual(await proxy.get(), 5)

                    # Only notifications: no response at all
                    batch._notify.incr()
                    self.assertEqual(list(await batch()), [])
                    self.assertIsNone(await batch())
                    self.assertEqual(await proxy.get(), 6)

                    # Bound read at each request (default: 1000), and the
                    # setting of the synchronous server doesn't apply
                    for size, accepted in ((2, True), (3, False)):
                        for _ in range(size):
                            batch.add(1, 2)
                        jsonrpclib.aio.MAX_BATCH_SIZE = 2
                        server_module.MAX_BATCH_SIZE = 1
                        try:
                            if accepted:
                                self.assertEqual(list(await batch()), [3, 3])
                            else:
                                with self.assertRaises(ProtocolError):
                                    await batch()
                        finally:
                            jsonrpclib.aio.MAX_BATCH_SIZE = 1000
                            server_module.MAX_BATCH_SIZE = 1000

                    # Same bound for the dispatcher used alone
                    dispatcher = AsyncJSONRPCDispatcher()
                    dispatcher.register_function(lambda: "pong", "ping")
                    request = [{"jsonrpc": "2.0", "id": 1, "method": "ping"}]
                    jsonrpclib.aio.MAX_BATCH_SIZE = 2
                    try:
                        response = await dispatcher._async_marshaled_dispatch(
                            json.dumps(request * 3)
                        )
                    finally:
                        jsonrpclib.aio.MAX_BATCH_SIZE = 1000
                    self.assertEqual(
                        -32600, json.loads(response)["error"]["code"]
                    )

        self.run_async(scenario())
        # system.multicall wouldn't await the coroutines
        with self.assertRaises(NotImplementedError):
            self.make_server().register_multicall_functions()

    def test_dispatch_method(self):
        """
        A custom dispatch method can return an awaitable
        """

        async def dispatch(method, params):
            return [method, params]

        async def scenario():
            server = self.make_server(dispatch_method=dispatch)
            async with server:
                async with AsyncServerProxy(self.url(server)) as proxy:
                    self.assertEqual(await proxy.any.name(1), ["any.name", [1]])

        self.run_async(scenario())

        # The public entry points, without the server loop
        server = self.make_server()
        for data, expected in (
            (
                '{"jsonrpc": "2.0", "method": "async_add", "params": [1, 2], '
                '"id": 1}',
                3,
            ),
            ('[{"jsonrpc": "2.0", "method": "add", "params": [1, 2]}]', None),
        ):
            with self.subTest(data=data):
                request, fault = server.load_request(data)
                self.assertIsNone(fault)
                response = self.run_async(
                    server.async_unmarshaled_dispatch(request)
                )
                if expected is None:
                    self.assertIsNone(response)
                else:
                    self.assertEqual(response["result"], expected)
                self.assertEqual(
                    self.run_async(server.async_marshaled_dispatch(data)),
                    self.run_async(server._async_marshaled_dispatch(data)),
                )

        # The public coroutines call the private ones a subclass overrides
        calls = []

        class Recording(AsyncJSONRPCServer):
            async def _async_marshaled_dispatch(
                self, data, dispatch_method=None
            ):
                calls.append("_async_marshaled_dispatch")
                return await super()._async_marshaled_dispatch(
                    data, dispatch_method
                )

            async def _async_unmarshaled_dispatch(
                self, request, dispatch_method=None
            ):
                calls.append("_async_unmarshaled_dispatch")
                return await super()._async_unmarshaled_dispatch(
                    request, dispatch_method
                )

        recording = Recording((HOST, 0))
        recording.register_function(add)
        request, _ = recording.load_request(data)
        self.run_async(recording.async_unmarshaled_dispatch(request))
        self.run_async(recording.async_marshaled_dispatch(data))
        self.assertEqual(
            calls,
            [
                "_async_unmarshaled_dispatch",
                "_async_marshaled_dispatch",
                "_async_unmarshaled_dispatch",
            ],
        )

    def test_sync_interop(self):
        """
        Sync client against the async server, async client against the sync
        server
        """

        async def scenario():
            async with self.make_server() as server:
                sync_proxy = ServerProxy(self.url(server))
                result = await self.loop.run_in_executor(
                    None, sync_proxy.async_add, 1, 2
                )
                self.assertEqual(result, 3)
                sync_proxy("close")()

            sync_server = SimpleJSONRPCServer((HOST, 0), logRequests=False)
            sync_server.register_function(add)
            thread = threading.Thread(target=sync_server.serve_forever)
            thread.daemon = True
            thread.start()
            try:
                host, port = sync_server.server_address
                url = f"http://{host}:{port}"
                async with AsyncServerProxy(url) as proxy:
                    self.assertEqual(await proxy.add(1, 2), 3)
                    # The sync server keeps the connection: reused here
                    self.assertEqual(await proxy.add(3, 4), 7)
                    batch = AsyncMultiCall(proxy)
                    batch.add(5, 6)
                    self.assertEqual(list(await batch()), [11])
            finally:
                sync_server.shutdown()
                sync_server.server_close()

        self.run_async(scenario())

    def test_size_limits(self):
        """
        Request and response size limits
        """

        async def scenario():
            server = self.make_server(max_request_size=200 * 1024)
            async with server:
                url = self.url(server)
                big = "x" * (150 * 1024)
                async with AsyncServerProxy(url) as proxy:
                    # Larger than the stream limit, smaller than the maximum
                    self.assertEqual(await proxy.echo(big), big)

                    with self.assertRaises(TransportError) as ctx:
                        await proxy.echo(big * 2)
                    self.assertEqual(ctx.exception.errcode, 413)

                async with AsyncServerProxy(
                    url, max_response_size=1024
                ) as proxy:
                    with self.assertRaises(ProtocolError):
                        await proxy.echo("y" * 2048)

        self.run_async(scenario())

    def test_timeouts(self):
        """
        Client call timeout and server read timeout
        """

        async def scenario():
            server = self.make_server(timeout=0.2)
            handle = server._handle_connection
            handlers = []
            write_buffer = None

            async def observed(reader, writer):
                writer.transport.set_write_buffer_limits(write_buffer)
                handlers.append(asyncio.current_task())
                await handle(reader, writer)

            server._handle_connection = observed
            async with server:
                url = self.url(server)
                async with AsyncServerProxy(url, timeout=0.2) as proxy:
                    with self.assertRaises(asyncio.TimeoutError):
                        await proxy.sleep(2)
                    # The proxy reconnects after a timeout
                    self.assertEqual(await proxy.sleep(0), 0)

                # The server drops a client which stops sending
                reader, writer = await asyncio.open_connection(
                    *server.server_address
                )
                writer.write(b"POST / HTTP/1.1\r\n")
                data = await asyncio.wait_for(reader.read(), 2)
                self.assertEqual(data, b"")
                writer.close()

                # Same for a client which doesn't read its response: the
                # server waits to send what exceeds its write buffer, else
                # to close the connection
                server.register_function(lambda size: "x" * size, "big")
                body = (
                    b'{"jsonrpc": "2.0", "method": "big", '
                    b'"params": [32000000], "id": 1}'
                )
                for write_buffer in (None, 64 * 1024 * 1024):
                    with self.subTest(write_buffer=write_buffer):
                        del handlers[:]
                        reader, writer = await asyncio.open_connection(
                            *server.server_address
                        )
                        writer.transport.pause_reading()
                        writer.write(
                            "POST / HTTP/1.1\r\n"
                            "Content-Type: application/json\r\n"
                            f"Content-Length: {len(body)}\r\n\r\n".encode()
                            + body
                        )
                        try:
                            for _ in range(50):
                                await asyncio.sleep(0.1)
                                if handlers and handlers[0].done():
                                    break
                            self.assertTrue(handlers[0].done())
                        finally:
                            writer.close()

        self.run_async(scenario())

    def test_http_framing(self):
        """
        Raw HTTP requests: refused framings and keep-alive
        """
        body = b'{"jsonrpc": "2.0", "method": "add", "params": [1, 2], "id": 1}'
        json_type = b"Content-Type: application/json\r\n"
        post = (
            "POST / HTTP/1.1\r\nHost: x\r\n" f"Content-Length: {len(body)}\r\n"
        ).encode() + json_type
        cases = [
            (b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", b" 405 "),
            (b"POST / HTTP/1.1\r\nHost: x\r\n" + json_type + b"\r\n", b" 411 "),
            (
                b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n"
                + json_type
                + b"\r\n",
                b" 411 ",
            ),
            # Both framings: a request smuggling vector
            (post + b"Transfer-Encoding: chunked\r\n\r\n" + body, b" 411 "),
            # Requests a web page can send without the consent of the server
            (post + b"Origin: http://evil\r\n\r\n" + body, b" 403 "),
            (post.replace(json_type, b"") + b"\r\n" + body, b" 415 "),
            (
                post.replace(json_type, b"Content-Type: text/plain\r\n")
                + b"\r\n"
                + body,
                b" 415 ",
            ),
            (post + b"Content-Type: text/plain\r\n\r\n" + body, b" 415 "),
            (
                post.replace(
                    json_type,
                    b"Content-Type: application/json; charset=utf-8\r\n",
                )
                + b"Connection: close\r\n\r\n"
                + body,
                b" 200 ",
            ),
            (post.replace(b"/ ", b"/other ") + b"\r\n" + body, b" 404 "),
            (b"POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n", b" 400 "),
            (
                b"POST / HTTP/1.1\r\nContent-Length: 1\r\n"
                b"Content-Length: 2\r\n\r\n",
                b" 400 ",
            ),
            (
                post + b"Content-Encoding: gzip\r\n\r\n" + body,
                b" 501 ",
            ),
            (b"x" * (70 * 1024), b" 431 "),
            # Control characters, bare LF included (RFC 9110, 5.5)
            (b"POST / HTTP/1.1\r\nX: a\nContent-Length: 0\r\n\r\n", b" 400 "),
            (b"POST / HTTP/1.1\r\nX: a\x00b\r\n\r\n", b" 400 "),
            (b"POST / HTTP/1.1\r\nX: a\x7fb\r\n\r\n", b" 400 "),
        ]

        async def exchange(address, data):
            reader, writer = await asyncio.open_connection(*address)
            writer.write(data)
            response = await asyncio.wait_for(reader.read(), 2)
            writer.close()
            return response

        async def scenario():
            async with self.make_server() as server:
                address = server.server_address
                for data, status in cases:
                    with self.subTest(request=data[:40]):
                        if status not in (b" 403 ", b" 415 "):
                            response = await exchange(address, data)
                        else:
                            # Logged, without the headers of the peer
                            with self.assertLogs(
                                "jsonrpclib", "WARNING"
                            ) as log:
                                response = await exchange(address, data)
                            logged = "".join(log.output)
                            self.assertIn("Refused a request", logged)
                            self.assertNotIn("evil", logged)
                        self.assertIn(status, response.split(b"\r\n")[0])

                # Host check, against DNS rebinding
                # Case-insensitive
                server.allowed_hosts = ("X",)
                close = b"Connection: close\r\n"
                for data, status in (
                    (post + close + b"\r\n" + body, b" 200 "),
                    (post.replace(b"Host: x", b"Host: y") + b"\r\n", b" 403 "),
                    (post + b"Host: x\r\n\r\n", b" 403 "),
                ):
                    with self.subTest(request=data[:40]):
                        response = await exchange(address, data)
                        self.assertIn(status, response.split(b"\r\n")[0])
                server.allowed_hosts = None

                # A body which is not UTF-8 is a parse error, not a crash
                bad = b"\xff\xfe"
                response = await exchange(
                    address,
                    post.replace(
                        f"Content-Length: {len(body)}".encode(),
                        b"Content-Length: 2",
                    )
                    + close
                    + b"\r\n"
                    + bad,
                )
                self.assertIn(b" 200 ", response.split(b"\r\n")[0])
                self.assertIn(b"-32700", response)

                # 0 means no size limit, as in the synchronous server
                server.max_request_size = 0
                response = await exchange(
                    address, post + close + b"\r\n" + body
                )
                self.assertIn(b" 200 ", response.split(b"\r\n")[0])

                # Keep-alive: two requests on one connection, the second one
                # asks to close it
                response = await exchange(
                    address,
                    post
                    + b"\r\n"
                    + body
                    + post
                    + b"Connection: close\r\n\r\n"
                    + body,
                )
                self.assertEqual(response.count(b"HTTP/1.1 200 OK"), 2)

                # Expect: 100-continue gets the interim response before the
                # body is sent, but not from an HTTP/1.0 request
                for version, interim in ((b"1.1", True), (b"1.0", False)):
                    reader, writer = await asyncio.open_connection(*address)
                    writer.write(
                        post.replace(b"HTTP/1.1", b"HTTP/" + version)
                        + b"Expect: 100-continue\r\nConnection: close\r\n\r\n"
                    )
                    if interim:
                        self.assertEqual(
                            await asyncio.wait_for(
                                reader.readuntil(b"\r\n\r\n"), 2
                            ),
                            b"HTTP/1.1 100 Continue\r\n\r\n",
                        )
                    writer.write(body)
                    response = await asyncio.wait_for(reader.read(), 2)
                    self.assertTrue(response.startswith(b"HTTP/1.1 200 OK"))
                    writer.close()

            # Without keep-alive, the server closes after one response
            async with self.make_server(keep_alive=False) as server:
                response = await exchange(
                    server.server_address, (post + b"\r\n" + body) * 2
                )
                self.assertEqual(response.count(b"HTTP/1.1 200 OK"), 1)

        self.run_async(scenario())

    def test_close_with_idle_client(self):
        """
        Closing the server ends the kept-alive connections
        """

        async def scenario():
            server = await self.make_server(timeout=30).start()
            proxy = AsyncServerProxy(self.url(server))
            self.assertEqual(await proxy.add(1, 2), 3)
            await asyncio.wait_for(server.close(), 2)
            await proxy._close()

        self.run_async(scenario())

    def test_coroutine_error_answer(self):
        """
        An exception raised at the await keeps the request ID, and a
        notification is not answered
        """
        cases = [
            ({"id": 7}, 7),
            ({}, None),
        ]

        async def scenario():
            async with self.make_server() as server:
                for extra, rpcid in cases:
                    with self.subTest(rpcid=rpcid):
                        request = {"jsonrpc": "2.0", "method": "async_fail"}
                        request.update(extra)
                        body = await server._async_marshaled_dispatch(
                            json.dumps(request)
                        )
                        if rpcid is None:
                            self.assertEqual(body, "")
                        else:
                            answer = json.loads(body)
                            self.assertEqual(answer["id"], rpcid)
                            self.assertEqual(answer["error"]["code"], -32603)

        self.run_async(scenario())

    def test_close_from_method(self):
        """
        A method can close the server without a deadlock
        """

        async def scenario():
            server = self.make_server()

            async def shutdown():
                await server.close()
                return "bye"

            server.register_function(shutdown)
            await server.start()
            async with AsyncServerProxy(self.url(server), timeout=2) as proxy:
                self.assertEqual(await proxy.shutdown(), "bye")

        self.run_async(scenario())

    def test_lock_wait_in_timeout(self):
        """
        The timeout of a call includes its wait for the previous calls
        """

        async def scenario():
            async with self.make_server() as server:
                url = self.url(server)
                async with AsyncServerProxy(url, timeout=0.6) as proxy:
                    first, second = await asyncio.gather(
                        proxy.sleep(0.4),
                        proxy.sleep(0.4),
                        return_exceptions=True,
                    )
                    self.assertEqual(first, 0.4)
                    self.assertIsInstance(second, asyncio.TimeoutError)

        self.run_async(scenario())

    def fake_server(self, responses, heads=None, reset_first=False):
        """
        Starts a raw HTTP server sending the given responses in turn, one per
        request, on kept-alive connections

        :param responses: Response bytes, one per request, or None to close
                          the connection without answering
        :param heads: List filled with the request heads received
        :param reset_first: Reset the first connection after its response
        """
        responses = list(responses)
        connections = []

        async def handle(reader, writer):
            connections.append(writer)
            try:
                while responses:
                    head = await reader.readuntil(b"\r\n\r\n")
                    if heads is not None:
                        heads.append(head)
                    length = int(
                        head.lower()
                        .split(b"content-length: ")[1]
                        .split(b"\r")[0]
                    )
                    await reader.readexactly(length)
                    response = responses.pop(0)
                    if response is None:
                        break
                    writer.write(response)
                    await writer.drain()
                    if reset_first and len(connections) == 1:
                        sock = writer.get_extra_info("socket")
                        sock.setsockopt(
                            socket.SOL_SOCKET,
                            socket.SO_LINGER,
                            struct.pack("ii", 1, 0),
                        )
                        break
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        return asyncio.start_server(handle, HOST, 0)

    @staticmethod
    def ok(result):
        body = json.dumps({"jsonrpc": "2.0", "result": result, "id": 1})
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n"
        return (head + body).encode()

    def test_client_framing(self):
        """
        Client side: interim and bodiless responses, Basic credentials,
        reconnection after a reset, retry only when allowed
        """

        async def call(server, url_auth="", **kwargs):
            host, port = server.sockets[0].getsockname()[:2]
            url = f"http://{url_auth}{host}:{port}/"
            # Canned responses: their ID can't match the request
            config = jsonrpclib.config.Config(check_response_id=False)
            async with AsyncServerProxy(
                url, timeout=2, config=config, **kwargs
            ) as proxy:
                first = await proxy.answer()
                # Let the client see a reset before the next call
                await asyncio.sleep(0.2)
                return first, await proxy.answer()

        async def scenario():
            with self.subTest("interim response"):
                server = await self.fake_server(
                    [b"HTTP/1.1 100 Continue\r\n\r\n" + self.ok(1)] * 2
                )
                self.assertEqual(await call(server), (1, 1))
                server.close()

            with self.subTest("no content"):
                server = await self.fake_server(
                    [b"HTTP/1.1 204 No Content\r\n\r\n"] * 2
                )
                with self.assertRaises(TransportError) as ctx:
                    await call(server)
                self.assertEqual(ctx.exception.errcode, 204)
                server.close()

            with self.subTest("basic auth"):
                heads = []
                server = await self.fake_server([self.ok(1)] * 2, heads)
                await call(server, "us%40er:p%3Aw@")
                self.assertIn(
                    b"authorization: Basic dXNAZXI6cDp3\r\n", heads[0]
                )
                self.assertNotIn(b"us%40er", heads[0])
                server.close()

            with self.subTest("reset"):
                server = await self.fake_server(
                    [self.ok(1), self.ok(2)], reset_first=True
                )
                self.assertEqual(await call(server), (1, 2))
                server.close()

            with self.subTest("closed after the request, no retry"):
                heads = []
                server = await self.fake_server(
                    [self.ok(1), None, self.ok(2)], heads
                )
                with self.assertRaises(ProtocolError):
                    await call(server)
                # The call was sent once only
                self.assertEqual(len(heads), 2)
                server.close()

            with self.subTest("closed after the request, retry allowed"):
                heads = []
                server = await self.fake_server(
                    [self.ok(1), None, self.ok(2)], heads
                )
                self.assertEqual(
                    await call(server, retry_on_disconnect=True), (1, 2)
                )
                self.assertEqual(len(heads), 3)
                server.close()

        self.run_async(scenario())

    def test_truncated_response(self):
        """
        A truncated body raises a ProtocolError, and 0 means no size limit
        """

        async def scenario():
            async def handle(reader, writer):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc"
                )
                await writer.drain()
                writer.close()

            truncated = await asyncio.start_server(handle, HOST, 0)
            whole = await self.fake_server([self.ok(42)])
            try:
                for server, kwargs, expected in (
                    (truncated, {}, ProtocolError),
                    (whole, {"max_response_size": 0}, None),
                ):
                    host, port = server.sockets[0].getsockname()[:2]
                    url = f"http://{host}:{port}"
                    config = jsonrpclib.config.Config(check_response_id=False)
                    async with AsyncServerProxy(
                        url, timeout=2, config=config, **kwargs
                    ) as proxy:
                        if expected is None:
                            self.assertEqual(await proxy.answer(), 42)
                        else:
                            with self.assertRaises(expected):
                                await proxy.answer()
            finally:
                truncated.close()
                whole.close()

        self.run_async(scenario())

    def test_response_ids(self):
        """
        The client refuses a response to another request, and matches the
        responses of a batch by ID, whatever their order
        """

        async def handle(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            length = int(
                head.lower().split(b"content-length: ")[1].split(b"\r")[0]
            )
            request = json.loads(await reader.readexactly(length))
            if isinstance(request, list):
                answer = [
                    {
                        "jsonrpc": "2.0",
                        "result": call["params"][0],
                        "id": call["id"],
                    }
                    for call in reversed(request)
                    if "id" in call
                ]
            else:
                answer = {"jsonrpc": "2.0", "result": 0, "id": "other"}
            body = json.dumps(answer).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
            writer.close()

        async def scenario():
            server = await asyncio.start_server(handle, HOST, 0)
            try:
                host, port = server.sockets[0].getsockname()[:2]
                url = f"http://{host}:{port}"
                async with AsyncServerProxy(url) as proxy:
                    with self.assertRaises(ProtocolError):
                        await proxy.echo(1)

                    # An empty response to a call
                    async def empty(request):
                        return []

                    run_request = proxy._run_request
                    proxy._run_request = empty
                    with self.assertRaises(ProtocolError):
                        await proxy.echo(1)
                    proxy._run_request = run_request

                    batch = AsyncMultiCall(proxy)
                    batch.echo(1)
                    batch._notify.echo(0)
                    batch.echo(2)
                    self.assertEqual(list(await batch()), [1, 2])

                unchecked = jsonrpclib.config.Config(check_response_id=False)
                async with AsyncServerProxy(url, config=unchecked) as proxy:
                    self.assertEqual(await proxy.echo(1), 0)
            finally:
                server.close()

        self.run_async(scenario())

    def test_hostile_responses(self):
        """
        A malformed response raises a ProtocolError, whatever its content
        """
        config = jsonrpclib.config.Config(check_response_id=False)

        async def scenario():
            for response in HOSTILE_RESPONSES:
                proxy = AsyncServerProxy("http://localhost:1/", config=config)

                async def answer(request, response=response):
                    return response

                proxy._run_request = answer
                with self.subTest(response=response):
                    with self.assertRaises(ProtocolError):
                        await proxy.ping()

        self.run_async(scenario())

    def test_chunked_response(self):
        """
        The client decodes chunked responses, in memory proportional to the
        body even with chunks of one byte
        """
        result = "x" * 50000
        payload = json.dumps({"jsonrpc": "2.0", "result": result, "id": 1})
        payload = payload.encode()
        for name, parts in (
            ("two chunks", (payload[:10], payload[10:])),
            ("tiny chunks", [payload[i : i + 1] for i in range(len(payload))]),
        ):
            chunks = b"".join(
                b"%x\r\n%s\r\n" % (len(part), part) for part in parts
            )
            response = (
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                + chunks
                + b"0\r\nX-Trailer: 1\r\n\r\n"
            )

            async def handle(reader, writer):
                await reader.readuntil(b"\r\n\r\n")
                writer.write(response)
                await writer.drain()
                writer.close()

            async def scenario():
                server = await asyncio.start_server(handle, HOST, 0)
                try:
                    host, port = server.sockets[0].getsockname()[:2]
                    url = f"http://{host}:{port}"
                    config = jsonrpclib.config.Config(check_response_id=False)
                    async with AsyncServerProxy(url, config=config) as proxy:
                        tracemalloc.start()
                        try:
                            self.assertEqual(await proxy.answer(), result)
                            peak = tracemalloc.get_traced_memory()[1]
                        finally:
                            tracemalloc.stop()
                    # A list of one-byte chunks cost about 85 times the body
                    self.assertLess(peak, 10 * len(payload))
                finally:
                    server.close()
                    await server.wait_closed()

            with self.subTest(name):
                self.run_async(scenario())

    def test_proxy_arguments(self):
        """
        Invalid URIs and headers are refused
        """
        with self.assertRaises(IOError):
            AsyncServerProxy("ftp://localhost/")
        for uri in INVALID_CREDENTIALS_URIS:
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError) as ctx:
                    AsyncServerProxy(uri)
                self.assertNotIn("S3cr", str(ctx.exception))
        with self.assertRaises(ValueError):
            AsyncServerProxy("http://localhost/", headers={"X-A": "1\r\nB: 2"})

        # The module constants are read when the proxy or server is created
        aio = jsonrpclib.aio
        saved = aio.MAX_REQUEST_SIZE, aio.MAX_RESPONSE_SIZE, aio.DEFAULT_TIMEOUT
        aio.MAX_REQUEST_SIZE, aio.MAX_RESPONSE_SIZE = 10, 20
        aio.DEFAULT_TIMEOUT = 3.0
        try:
            server = AsyncJSONRPCServer((HOST, 0))
            self.assertEqual(
                (server.max_request_size, server.timeout), (10, 3.0)
            )
            proxy = AsyncServerProxy("http://localhost/")
            self.assertEqual(
                (
                    proxy._AsyncServerProxy__max_response_size,
                    proxy._AsyncServerProxy__timeout,
                ),
                (20, 3.0),
            )
        finally:
            aio.MAX_REQUEST_SIZE, aio.MAX_RESPONSE_SIZE, aio.DEFAULT_TIMEOUT = (
                saved
            )

        # Headers can't change the framing
        proxy = AsyncServerProxy(
            "http://localhost/",
            headers={"Content-Length": "0"},
            config=jsonrpclib.config.Config(),
        )
        self.assertIsNotNone(proxy)


if __name__ == "__main__":
    unittest.main()
