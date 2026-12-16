#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests to verify the additional headers feature

:license: Apache License 2.0
"""

# Standard library
import contextlib
import errno
import logging
import re
import socket
import sys
import threading
import time
import unittest

try:
    # Python 2
    from StringIO import StringIO
except ImportError:
    # Python 3
    from io import StringIO

# JSON-RPC library
import jsonrpclib
from jsonrpclib.SimpleJSONRPCServer import (
    SimpleJSONRPCRequestHandler,
    SimpleJSONRPCServer,
)
from jsonrpclib.utils import from_bytes

# Tests utilities
from tests.utilities import ListHandler, UtilityServer, raw_post, sub_test

# ------------------------------------------------------------------------------

HOST = socket.gethostbyname("localhost")


class HeadersTests(unittest.TestCase):
    """
    These tests verify functionality of additional headers.
    """

    REQUEST_LINE = "^send: POST"

    def setUp(self):
        """
        Sets up the test
        """
        # Set up the server
        self.server = UtilityServer().start("", 0)
        self.port = self.server.get_port()

    def tearDown(self):
        """
        Post-test clean up
        """
        # Stop the server
        self.server.stop()

    @contextlib.contextmanager
    def captured_headers(self, check_duplicates=True):
        """
        Captures the request headers. Yields the {header : value} dictionary,
        where keys are in lower case.

        :param check_duplicates: If True, raises an error if a header appears
                                 twice
        """
        # Redirect the standard output, to catch jsonrpclib verbose messages
        stdout = sys.stdout
        sys.stdout = f = StringIO()
        headers = {}
        yield headers
        sys.stdout = stdout

        # Extract the sent request content
        request_lines = f.getvalue().splitlines()
        request_lines = list(
            filter(lambda line: line.startswith("send:"), request_lines)
        )
        request_line = request_lines[0].split("send: ")[-1]

        # Convert it to a string
        try:
            # Use eval to convert the representation into a string
            request_line = from_bytes(eval(request_line))
        except Exception:
            # Keep the received version
            pass

        # Extract headers
        raw_headers = request_line.splitlines()[1:-1]
        raw_headers = map(
            lambda h: re.split(r":\s?", h, maxsplit=1), raw_headers
        )
        for header, value in raw_headers:
            header = header.lower()
            if check_duplicates and header in headers:
                raise KeyError("Header defined twice: {0}".format(header))
            headers[header] = value

    def test_should_extract_headers(self):
        """Check client headers capture"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port), verbose=1
        )

        # when
        with self.captured_headers() as headers:
            response = client.ping()
            self.assertTrue(response)

        # then
        self.assertTrue(len(headers) > 0)
        self.assertTrue("content-type" in headers)
        self.assertEqual(headers["content-type"], "application/json-rpc")

    def test_should_add_additional_headers(self):
        """Check sending of custom headers"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"X-My-Header": "Test"},
        )

        # when
        with self.captured_headers() as headers:
            response = client.ping()
            self.assertTrue(response)

        # then
        self.assertTrue("x-my-header" in headers)
        self.assertEqual(headers["x-my-header"], "Test")

    def test_should_add_additional_headers_to_notifications(self):
        """Check custom headers on notifications"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"X-My-Header": "Test"},
        )

        # when
        with self.captured_headers() as headers:
            client._notify.ping()

        # then
        self.assertTrue("x-my-header" in headers)
        self.assertEqual(headers["x-my-header"], "Test")

    def test_should_override_headers(self):
        """Custom headers must override default ones"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"User-Agent": "jsonrpclib test", "Host": "example.com"},
        )

        # when
        with self.captured_headers(False) as headers:
            response = client.ping()
            self.assertTrue(response)

        # then
        self.assertEqual(headers["user-agent"], "jsonrpclib test")
        self.assertEqual(headers["host"], "example.com")

    def test_should_not_override_content_length(self):
        """Custom headers can't override Content-Length"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"Content-Length": "invalid value"},
        )

        # when
        with self.captured_headers() as headers:
            response = client.ping()
            self.assertTrue(response)

        # then
        self.assertTrue("content-length" in headers)
        self.assertNotEqual(headers["content-length"], "invalid value")

    def test_should_convert_header_values_to_basestring(self):
        """Custom headers values should be converted to str"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"X-Test": 123},
        )

        # when
        with self.captured_headers() as headers:
            response = client.ping()
            self.assertTrue(response)

        # then
        self.assertTrue("x-test" in headers)
        self.assertEqual(headers["x-test"], "123")

    def test_should_add_custom_headers_to_methods(self):
        """Check method-based custom headers"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port), verbose=1
        )

        # when
        with self.captured_headers() as headers:
            with client._additional_headers({"X-Method": "Method"}) as cl:
                response = cl.ping()

            self.assertTrue(response)

        # then
        self.assertTrue("x-method" in headers)
        self.assertEqual(headers["x-method"], "Method")

    def test_should_override_global_headers(self):
        """Method-based custom headers override context ones"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"X-Test": "Global"},
        )

        # when
        with self.captured_headers() as headers:
            with client._additional_headers({"X-Test": "Method"}) as cl:
                response = cl.ping()
                self.assertTrue(response)

        # then
        self.assertTrue("x-test" in headers)
        self.assertEqual(headers["x-test"], "Method")

    def test_should_restore_global_headers(self):
        """Check custom headers context clean up"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"X-Test": "Global"},
        )

        # when
        with self.captured_headers() as headers:
            with client._additional_headers({"X-Test": "Method"}) as cl:
                response = cl.ping()
                self.assertTrue(response)

        self.assertTrue("x-test" in headers)
        self.assertEqual(headers["x-test"], "Method")

        with self.captured_headers() as headers:
            response = cl.ping()
            self.assertTrue(response)

        # then
        self.assertTrue("x-test" in headers)
        self.assertEqual(headers["x-test"], "Global")

    def test_should_restore_headers_on_error(self):
        """Check that additional headers are removed even on error"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port),
            verbose=1,
            headers={"X-Test": "Global"},
        )

        class _Error(Exception):
            pass

        # The global headers are already on the transport stack
        transport = client("transport")
        initial_headers = list(transport.additional_headers)

        # when: the code inside the with block raises an error
        try:
            with client._additional_headers({"X-Test": "Method"}):
                raise _Error("Something went wrong")
        except _Error:
            pass
        else:
            self.fail("Error not propagated")

        # then: the additional headers are not kept in the transport
        self.assertListEqual(transport.additional_headers, initial_headers)

        # ... and the next request uses the global headers only
        with self.captured_headers() as headers:
            response = client.ping()
            self.assertTrue(response)

        self.assertEqual(headers["x-test"], "Global")

    def test_should_allow_to_nest_additional_header_blocks(self):
        """Check nested additional headers"""
        # given
        client = jsonrpclib.ServerProxy(
            "http://{0}:{1}".format(HOST, self.port), verbose=1
        )

        # when
        with client._additional_headers({"X-Level-1": "1"}) as cl_level1:
            with self.captured_headers() as headers1:
                response = cl_level1.ping()
                self.assertTrue(response)

            with cl_level1._additional_headers({"X-Level-2": "2"}) as cl:
                with self.captured_headers() as headers2:
                    response = cl.ping()
                    self.assertTrue(response)

        # then
        self.assertTrue("x-level-1" in headers1)
        self.assertEqual(headers1["x-level-1"], "1")

        self.assertTrue("x-level-1" in headers2)
        self.assertEqual(headers1["x-level-1"], "1")
        self.assertTrue("x-level-2" in headers2)
        self.assertEqual(headers2["x-level-2"], "2")

    def test_missing_content_length(self):
        """
        Tests that a request without a Content-Length is rejected with an
        HTTP 411, as its body can't be read
        """
        response = raw_post(
            HOST, self.port, "Content-Type: application/json-rpc\r\n"
        )
        self.assertIn(b"411", response.split(b"\r\n")[0])

    def test_invalid_content_length(self):
        """
        Tests that a request with an unusable Content-Length is rejected with
        an HTTP 400
        """
        for length in ("abc", "-5", ""):
            response = raw_post(
                HOST,
                self.port,
                "Content-Type: application/json-rpc\r\n"
                "Content-Length: {0}\r\n".format(length),
            )
            self.assertIn(
                b"400",
                response.split(b"\r\n")[0],
                "Content-Length '{0}' was not refused".format(length),
            )

    def test_content_length_too_large(self):
        """
        Tests that requests with a Content-Length exceeding MAX_REQUEST_SIZE
        are rejected with HTTP 413 before the body is read.
        """
        # Use an explicit, non-zero limit so the check is always active.
        _LIMIT = 1024

        class _LimitedHandler(SimpleJSONRPCRequestHandler):
            max_request_size = _LIMIT

            # Silence per-request log lines during the test
            def log_request(self, code="-", size="-"):
                pass

        srv = SimpleJSONRPCServer(
            (HOST, 0), requestHandler=_LimitedHandler, logRequests=False
        )
        srv_thread = threading.Thread(target=srv.serve_forever)
        srv_thread.daemon = True
        srv_thread.start()

        try:
            port = srv.socket.getsockname()[1]
            body = b'{"jsonrpc":"2.0","method":"ping","id":"1"}'
            oversized_length = _LIMIT + 1
            raw_request = (
                "POST / HTTP/1.0\r\n"
                "Host: {host}\r\n"
                "Content-Type: application/json-rpc\r\n"
                "Content-Length: {length}\r\n"
                "\r\n"
            ).format(host=HOST, length=oversized_length).encode("utf-8") + body

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5)
            try:
                sock.connect((HOST, port))
                sock.sendall(raw_request)
                # Read until end of HTTP headers
                response = b""
                while b"\r\n\r\n" not in response:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    response += chunk
            finally:
                sock.close()

            # The server must reject with HTTP 413 Request Entity Too Large
            status_line = response.split(b"\r\n")[0]
            self.assertIn(b"413", status_line)
        finally:
            srv.shutdown()
            srv.server_close()
            srv_thread.join(5)


# ------------------------------------------------------------------------------

PING = b'{"jsonrpc": "2.0", "method": "ping", "id": "1"}'


class QuietHandler(SimpleJSONRPCRequestHandler):
    """
    Silences the request logs
    """

    def log_request(self, code="-", size="-"):
        pass

    def log_error(self, *args):
        pass


class RequestFilterTests(unittest.TestCase):
    """
    Checks the requests refused before being read: from web pages, too large,
    or never finished
    """

    def serve(self, handler=QuietHandler, config=jsonrpclib.config.DEFAULT):
        """
        Starts a server with the given request handler

        :return: The port of the server
        """
        srv = SimpleJSONRPCServer(
            (HOST, 0), requestHandler=handler, logRequests=False, config=config
        )
        srv.register_function(lambda: "pong", "ping")
        srv.register_function(time.sleep, "sleep")
        thread = threading.Thread(target=srv.serve_forever)
        thread.daemon = True
        thread.start()

        def stop():
            srv.shutdown()
            srv.server_close()
            thread.join(5)

        self.addCleanup(stop)
        return srv.socket.getsockname()[1]

    def post(self, port, headers, body=PING):
        """
        Posts the body with the given headers, and returns the status line
        """
        headers += "Content-Length: {0}\r\n".format(len(body))
        return raw_post(HOST, port, headers, body).split(b"\r\n")[0]

    def test_browser_requests(self):
        """
        Tests that the requests a web page can send without a CORS preflight
        are refused
        """
        port = self.serve()
        for headers, status in (
            ("", b"415"),
            ("Content-Type: text/plain\r\n", b"415"),
            ("Content-Type: application/x-www-form-urlencoded\r\n", b"415"),
            ("Content-Type: multipart/form-data\r\n", b"415"),
            (
                "Content-Type: application/json\r\n"
                "Origin: http://evil.example\r\n",
                b"403",
            ),
            ("Content-Type: application/json\r\nOrigin: null\r\n", b"403"),
            ("Content-Type: application/json\r\n", b"200"),
            ("Content-Type: application/json-rpc; charset=utf-8\r\n", b"200"),
            ("Content-Type: Application/JSONRequest\r\n", b"200"),
        ):
            with sub_test(self, headers=headers):
                handler = ListHandler()
                logger = logging.getLogger("jsonrpclib.SimpleJSONRPCServer")
                logger.addHandler(handler)
                try:
                    self.assertIn(status, self.post(port, headers))
                finally:
                    logger.removeHandler(handler)

                # A refusal is logged, without the headers of the peer
                logged = handler.get_text()
                self.assertEqual(
                    "Refused a request" in logged, status != b"200"
                )
                self.assertNotIn("evil", logged)

        # The content type of the configuration is accepted too
        config = jsonrpclib.config.Config(content_type="application/x-rpc")
        port = self.serve(config=config)
        self.assertIn(
            b"200", self.post(port, "Content-Type: application/x-rpc\r\n")
        )

    def test_browser_checks_disabled(self):
        """
        Tests the switches of the checks of the requests from web pages
        """

        class _OpenHandler(QuietHandler):
            allowed_content_types = None
            allowed_origins = None

        port = self.serve(_OpenHandler)
        self.assertIn(
            b"200",
            self.post(
                port,
                "Content-Type: text/plain\r\nOrigin: http://evil.example\r\n",
            ),
        )

        # A single string is one value, not a substring search
        class _StringHandler(QuietHandler):
            allowed_origins = "https://app.example.com"

        port = self.serve(_StringHandler)
        for origin, status in (
            ("https://app", b"403"),
            ("https://app.example.com", b"200"),
        ):
            with sub_test(self, origin=origin):
                headers = "Content-Type: application/json\r\nOrigin: {0}\r\n"
                self.assertIn(status, self.post(port, headers.format(origin)))

        # Same for the hosts
        class _StringHostHandler(QuietHandler):
            allowed_origins = "https://app.example.com"
            allowed_hosts = "{0}:".format(HOST)

        port = self.serve(_StringHostHandler)
        for headers in (
            "Content-Type: application/json\r\nOrigin: https://app\r\n",
            "Content-Type: application/json\r\n",
        ):
            with sub_test(self, headers=headers):
                self.assertIn(b"403", self.post(port, headers))

    def test_module_size_limit(self):
        """
        Tests that MAX_REQUEST_SIZE, the documented setting, is used when the
        handler doesn't override it
        """
        import jsonrpclib.SimpleJSONRPCServer as server_module

        self.assertTrue(server_module.MAX_REQUEST_SIZE)
        port = self.serve()
        old_limit = server_module.MAX_REQUEST_SIZE
        server_module.MAX_REQUEST_SIZE = 16
        try:
            status = self.post(port, "Content-Type: application/json\r\n")
        finally:
            server_module.MAX_REQUEST_SIZE = old_limit
        self.assertIn(b"413", status)

    def test_allowed_hosts(self):
        """
        Tests the check of the Host header, against DNS rebinding
        """

        class _HostHandler(QuietHandler):
            allowed_hosts = ("rpc.example",)

        # No check by default
        port = self.serve()
        self.assertIn(
            b"200", self.post(port, "Content-Type: application/json\r\n")
        )

        # raw_post() sends the IP address as Host: DNS rebinding
        port = self.serve(_HostHandler)
        self.assertIn(
            b"403", self.post(port, "Content-Type: application/json\r\n")
        )

        # Host names are case-insensitive, and several Host fields are refused
        class _UpperHostHandler(QuietHandler):
            allowed_hosts = ("LOCALHOST",)

        port = self.serve(_UpperHostHandler)
        headers = "Content-Type: application/json\r\nContent-Length: {0}\r\n"
        for extra, status in (("", b"200"), ("Host: localhost\r\n", b"403")):
            with sub_test(self, extra=extra):
                response = raw_post(
                    "localhost",
                    port,
                    extra + headers.format(len(PING)),
                    PING,
                )
                self.assertIn(status, response.split(b"\r\n")[0])

        # A single string is one value, not a sequence of characters
        class _StringHandler(QuietHandler):
            allowed_hosts = HOST

        port = self.serve(_StringHandler)
        self.assertIn(
            b"200", self.post(port, "Content-Type: application/json\r\n")
        )

    def test_idle_client(self):
        """
        Tests that a client which stops sending its request doesn't block the
        server
        """
        self.assertIsNotNone(SimpleJSONRPCRequestHandler.timeout)

        class _ShortTimeoutHandler(QuietHandler):
            timeout = 0.5

        port = self.serve(_ShortTimeoutHandler)
        idle = socket.create_connection((HOST, port))
        try:
            idle.sendall(
                b"POST / HTTP/1.0\r\nContent-Type: application/json\r\n"
                b"Content-Length: 10\r\n\r\n"
            )
            client = jsonrpclib.ServerProxy(
                "http://{0}:{1}".format(HOST, port), timeout=5
            )
            self.assertEqual("pong", client.ping())

            # The idle client gets no answer: a timeout is not a server error
            idle.settimeout(5)
            self.assertEqual(b"", idle.recv(1024))
        finally:
            idle.close()

    def test_setup_not_chained(self):
        """
        Tests that a handler whose setup() doesn't call the one of
        SimpleJSONRPCRequestHandler, as 1.2.0 allowed, still answers
        """
        import jsonrpclib.SimpleJSONRPCServer as server_module

        class _OldSetupHandler(QuietHandler):
            def setup(self):
                server_module.SimpleXMLRPCRequestHandler.setup(self)

        port = self.serve(_OldSetupHandler)
        self.assertIn(
            b"200", self.post(port, "Content-Type: application/json\r\n")
        )

    def test_slow_call(self):
        """
        Tests that the request deadline doesn't limit the call itself
        """

        class _ShortDeadlineHandler(QuietHandler):
            request_timeout = 0.5

        port = self.serve(_ShortDeadlineHandler)
        client = jsonrpclib.ServerProxy("http://{0}:{1}".format(HOST, port))
        self.assertIsNone(client.sleep(1))

    def test_read_error_after_deadline(self):
        """
        Tests that a failed read of a connection cut by the request deadline
        (as a TLS socket does) is not reported as a server error, unlike one
        before the deadline
        """
        for wait, reported in ((1, False), (0, True)):

            class _ReadErrorHandler(QuietHandler):
                request_timeout = 0.3
                escaped = []
                done = threading.Event()

                def handle_one_request(self):
                    time.sleep(wait)
                    # As SSLSocket.read once the connection is shut down
                    raise socket.error(errno.EPIPE, "Broken pipe")

                def handle(self):
                    try:
                        QuietHandler.handle(self)
                    except Exception as ex:
                        # Would reach the handle_error() of the server
                        self.escaped.append(ex)
                    finally:
                        self.done.set()

            with sub_test(self, wait=wait):
                port = self.serve(_ReadErrorHandler)
                client = socket.create_connection((HOST, port))
                try:
                    self.assertTrue(_ReadErrorHandler.done.wait(5))
                finally:
                    client.close()
                self.assertEqual(reported, bool(_ReadErrorHandler.escaped))

    def test_slow_client(self):
        """
        Tests that a client sending its request one byte at a time, within
        the socket timeout, is cut at the request deadline
        """
        self.assertTrue(SimpleJSONRPCRequestHandler.request_timeout)

        class _ShortDeadlineHandler(QuietHandler):
            timeout = 5
            request_timeout = 1

        port = self.serve(_ShortDeadlineHandler)
        slow = socket.create_connection((HOST, port))
        data = (
            b"POST / HTTP/1.0\r\nContent-Type: application/json\r\n"
            b"Content-Length: 1000\r\n\r\n" + b" " * 1000
        )
        try:
            start = time.time()
            closed = False
            for idx in range(len(data)):
                try:
                    slow.sendall(data[idx : idx + 1])
                except (OSError, socket.error):
                    closed = True
                    break
                time.sleep(0.1)
                if time.time() - start > 4:
                    break
            if not closed:
                # The server may have closed its side without a reset
                slow.settimeout(1)
                closed = slow.recv(1) == b""
            self.assertTrue(closed)
            self.assertLess(time.time() - start, 4)
        finally:
            slow.close()
