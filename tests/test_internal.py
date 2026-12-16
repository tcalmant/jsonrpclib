#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests that verify that the client and server parts of jsonrpclib
talk to each other properly.

:license: Apache License 2.0
"""

# Standard library
import decimal
import gzip
import io
import json
import logging
import socket
import sys
import threading
import time
import unittest

# JSON-RPC library
import jsonrpclib

# Tests utilities
from tests.utilities import (
    HOSTILE_RESPONSE_TEXTS,
    HOSTILE_RESPONSES,
    INVALID_CREDENTIALS_URIS,
    UtilityServer,
    sub_test,
)

# ------------------------------------------------------------------------------


class InternalTests(unittest.TestCase):
    """
    These tests verify that the client and server portions of
    jsonrpclib talk to each other properly.
    """

    def setUp(self):
        # Set up the server
        self.server = UtilityServer().start("", 0)
        self.port = self.server.get_port()

        # Prepare the client
        self.history = jsonrpclib.history.History()

    def tearDown(self):
        """
        Post-test clean up
        """
        # Stop the server
        self.server.stop()

    def get_client(self):
        """
        Utility method to get a proxy to the test server
        """
        return jsonrpclib.ServerProxy(
            "http://localhost:{0}".format(self.port), history=self.history
        )

    def get_multicall_client(self):
        """
        Utility method to get a multi-call proxy to the test server
        """
        server = self.get_client()
        return jsonrpclib.MultiCall(server)

    def test_connect(self):
        """
        Simple Ping() test
        """
        client = self.get_client()
        result = client.ping()
        self.assertTrue(result)

    def test_single_args(self):
        """
        Positional arguments test
        """
        client = self.get_client()
        result = client.add(5, 10)
        self.assertTrue(result == 15)

    def test_single_kwargs(self):
        """
        Keyword-arguments test
        """
        client = self.get_client()
        result = client.add(x=5, y=10)
        self.assertTrue(result == 15)

    def test_single_kwargs_and_args(self):
        """
        Mixed positional/keyword args failure test
        """
        client = self.get_client()
        self.assertRaises(jsonrpclib.ProtocolError, client.add, (5,), {"y": 10})

    def test_single_notify(self):
        """
        Notification test
        """
        client = self.get_client()
        result = client._notify.add(5, 10)
        self.assertTrue(result is None)

    def test_single_namespace(self):
        """
        Namespace test
        """
        client = self.get_client()
        client.namespace.sum(1, 2, 4)
        request = json.loads(self.history.request)
        response = json.loads(self.history.response)
        verify_request = {
            "jsonrpc": "2.0",
            "params": [1, 2, 4],
            "id": "5",
            "method": "namespace.sum",
        }
        verify_response = {"jsonrpc": "2.0", "result": 7, "id": request["id"]}
        verify_request["id"] = request["id"]
        self.assertTrue(verify_request == request)
        self.assertTrue(verify_response == response)

    def test_exception(self):
        """
        Tests the call to a method that will fail.

        The details of the server-side exception are not sent to the caller:
        see tests/test_error_details.py
        """
        client = self.get_client()
        try:
            client.fail()
        except jsonrpclib.ProtocolError as ex:
            code, message = ex.args[0][0], ex.args[0][1]
            self.assertEqual(-32603, code)
            self.assertIn("Server error", message)
            self.assertNotIn("ValueError", message)
        else:
            self.fail("Exception not raised")

    def test_multicall_success(self):
        """
        Multi-call test
        """
        multicall = self.get_multicall_client()
        multicall.ping()
        multicall.add(5, 10)
        multicall.namespace.sum(5, 10, 15)
        correct = [True, 15, 30]

        for i, result in enumerate(multicall()):
            self.assertTrue(result == correct[i])

    def test_multicall_success_2(self):
        """
        Another multi-call test
        """
        multicall = self.get_multicall_client()
        for i in range(3):
            multicall.add(5, i)
        result = multicall()
        self.assertTrue(result[2] == 7)

    def test_multicall_failure(self):
        """
        Multi-call test with failures
        """
        multicall = self.get_multicall_client()
        multicall.ping()
        multicall.add(x=5, y=10, z=10)
        raises = [None, jsonrpclib.ProtocolError]
        result = multicall()
        for i in range(2):
            if not raises[i]:
                # Check access
                _ = result[i]
            else:

                def func():
                    return result[i]

                self.assertRaises(raises[i], func)

    def test_tranport_error(self):
        """
        test http error handling
        """
        badserver = jsonrpclib.ServerProxy(
            "http://localhost:{0}/pathdoesnotexist".format(self.port),
            history=self.history,
        )

        self.assertRaises(jsonrpclib.TransportError, badserver.foo)


# ------------------------------------------------------------------------------


class CheckForErrorsTests(unittest.TestCase):
    """
    Tests for the check_for_errors function
    """

    def test_single_key_error(self):
        """
        Tests check_for_errors with a single-key error dict (non-standard
        format, e.g. from jabsorb). Verifies the fix for dict.keys()[0]
        which is incompatible with Python 3.
        """
        from jsonrpclib.jsonrpc import check_for_errors

        result = {
            "jsonrpc": "2.0",
            "id": "1",
            "error": {"reason": "something went wrong"},
        }
        with self.assertRaises(jsonrpclib.ProtocolError) as ctx:
            check_for_errors(result)
        self.assertIn("something went wrong", str(ctx.exception))


class FakeResponse(object):
    """
    A minimal HTTP response, as read by Transport.parse_response()
    """

    def __init__(self, body, encoding=None):
        self._stream = io.BytesIO(body)
        self._encoding = encoding

    def read(self, size=-1):
        return self._stream.read(size)

    def getheader(self, name, default=None):
        if name.lower() == "content-encoding" and self._encoding:
            return self._encoding
        return default


def gzip_compress(data):
    """
    Compresses the given bytes with gzip
    """
    buffer = io.BytesIO()
    handle = gzip.GzipFile(fileobj=buffer, mode="wb")
    try:
        handle.write(data)
    finally:
        handle.close()
    return buffer.getvalue()


class ClientSafetyTests(unittest.TestCase):
    """
    Checks what a client accepts from a server it doesn't trust
    """

    def test_response_size_limit(self):
        """
        Tests that a response larger than max_response_size is refused, before
        and after its decompression, without expanding it entirely
        """
        limit = 1024
        small = b'{"result": 1}'
        large = b'{"result": "' + b"a" * (100 * limit) + b'"}'
        for body, encoding, stream_type, too_large in (
            (small, None, FakeResponse, False),
            (small, "gzip", FakeResponse, False),
            (small, None, io.BytesIO, False),
            (large, None, FakeResponse, True),
            (large, "gzip", FakeResponse, True),
            (large, None, io.BytesIO, True),
        ):
            with sub_test(self, encoding=encoding, too_large=too_large):
                transport = jsonrpclib.jsonrpc.Transport(
                    jsonrpclib.config.DEFAULT
                )
                transport.max_response_size = limit
                if encoding == "gzip":
                    body = gzip_compress(body)
                    # The compressed body stays under the limit
                    self.assertLess(len(body), limit)

                if stream_type is FakeResponse:
                    response = FakeResponse(body, encoding)
                else:
                    # Plain stream, as given by Pelix
                    response = io.BytesIO(body)

                if too_large:
                    self.assertRaises(
                        jsonrpclib.ProtocolError,
                        transport.parse_response,
                        response,
                    )
                else:
                    self.assertEqual(
                        {"result": 1},
                        json.loads(transport.parse_response(response)),
                    )

        # The module default applies when the transport sets no limit, and
        # the argument of the proxy sets the one of its transport
        self.assertEqual(64 * 1024 * 1024, jsonrpclib.jsonrpc.MAX_RESPONSE_SIZE)
        transport = jsonrpclib.jsonrpc.Transport(jsonrpclib.config.DEFAULT)
        jsonrpclib.jsonrpc.MAX_RESPONSE_SIZE = limit
        try:
            self.assertRaises(
                jsonrpclib.ProtocolError,
                transport.parse_response,
                FakeResponse(large, None),
            )
        finally:
            jsonrpclib.jsonrpc.MAX_RESPONSE_SIZE = 64 * 1024 * 1024

        # A compressed body has its own limit once decompressed, whatever the
        # response limit
        self.assertEqual(
            10 * 1024 * 1024, jsonrpclib.jsonrpc.MAX_DECOMPRESSED_RESPONSE_SIZE
        )
        for response_limit, gzip_limit, too_large in (
            (None, limit, True),
            (0, limit, True),
            (0, 0, False),
        ):
            with sub_test(self, response_limit=response_limit, gzip=gzip_limit):
                transport = jsonrpclib.jsonrpc.Transport(
                    jsonrpclib.config.DEFAULT
                )
                transport.max_response_size = response_limit
                transport.max_decompressed_response_size = gzip_limit
                response = FakeResponse(gzip_compress(large), "gzip")
                if too_large:
                    self.assertRaises(
                        jsonrpclib.ProtocolError,
                        transport.parse_response,
                        response,
                    )
                else:
                    transport.parse_response(response)

        proxy = jsonrpclib.ServerProxy(
            "http://localhost/", max_response_size=limit
        )
        self.assertEqual(limit, proxy._ServerProxy__transport.max_response_size)

        # In verbose mode, the body goes to the logs
        records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = records.append
        logger = logging.getLogger("jsonrpclib.jsonrpc")
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            transport.verbose = True
            transport.parse_response(FakeResponse(small, None))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(level)
        self.assertTrue(any(small in r.getMessage().encode() for r in records))

        # A broken compressed body is a protocol error
        valid = gzip_compress(small)
        for body in (valid[:-4], b"not gzip", valid[:10] + b"x" * 20):
            with sub_test(self, broken=body):
                transport = jsonrpclib.jsonrpc.Transport(
                    jsonrpclib.config.DEFAULT
                )
                self.assertRaises(
                    jsonrpclib.ProtocolError,
                    transport.parse_response,
                    FakeResponse(body, "gzip"),
                )

    def test_client_timeout(self):
        """
        Tests that a server which never answers doesn't block the client
        """
        # Accepts the connections (backlog) but never answers
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        try:
            client = jsonrpclib.ServerProxy(
                "http://127.0.0.1:{0}".format(listener.getsockname()[1]),
                timeout=0.5,
            )
            start = time.time()
            self.assertRaises(socket.timeout, client.ping)
            self.assertLess(time.time() - start, 5)
        finally:
            listener.close()

    def test_credentials_not_shown(self):
        """
        Tests that the password of the URL doesn't appear in the representation
        of the proxy nor in the transport errors
        """
        server = UtilityServer().start("", 0)
        try:
            client = jsonrpclib.ServerProxy(
                "http://rpcuser:S3cretPass@localhost:{0}/nowhere".format(
                    server.get_port()
                )
            )
            for text in (repr(client), str(client)):
                self.assertNotIn("S3cretPass", text)
            self.assertIn("rpcuser:***@localhost", repr(client))
            # Old-style class on Python 2.7: its name is not "instance"
            self.assertTrue(repr(client).startswith("<ServerProxy "))

            try:
                client.ping()
            except jsonrpclib.TransportError as ex:
                for text in (str(ex), repr(ex), ex.url):
                    self.assertNotIn("S3cretPass", text)
            else:
                self.fail("No transport error")
        finally:
            server.stop()

        # A raw "/", "#" or "?" in the password makes the URI invalid
        for uri in INVALID_CREDENTIALS_URIS:
            with sub_test(self, uri=uri):
                try:
                    jsonrpclib.ServerProxy(uri)
                except ValueError as ex:
                    self.assertNotIn("S3cr", str(ex))
                else:
                    self.fail("Invalid URI accepted")

    def test_non_finite_numbers(self):
        """
        Tests that NaN and Infinity are refused, in both directions, unless
        explicitly allowed, as are the integers of too many digits
        """
        allow = jsonrpclib.config.Config(allow_nan=True)
        stdlib = type(jsonrpclib.jsonlib.get_handler()) is (
            jsonrpclib.jsonlib.JsonHandler
        )
        for literal in ("NaN", "Infinity", "-Infinity"):
            data = '{{"jsonrpc": "2.0", "id": 1, "result": [1, {0}]}}'.format(
                literal
            )
            value = float(literal.lower().replace("infinity", "inf"))
            with sub_test(self, literal=literal):
                self.assertRaises(ValueError, jsonrpclib.loads, data)
                self.assertRaises(
                    ValueError, jsonrpclib.dumps, [value], "method"
                )
                # Also in the data of an error
                fault = jsonrpclib.Fault(-1, "error", data=[value])
                self.assertRaises(ValueError, jsonrpclib.dumps, fault, rpcid=1)

                # Explicitly allowed (when the JSON library parses them, as
                # the standard one does)
                try:
                    result = jsonrpclib.loads(data, allow)
                except ValueError:
                    if stdlib:
                        raise
                else:
                    self.assertEqual(2, len(result["result"]))
                try:
                    dumped = jsonrpclib.dumps([value], "method", config=allow)
                except (ValueError, OverflowError):
                    # Refused by the JSON library itself (simplejson, or
                    # ujson on Python 2)
                    if stdlib:
                        raise
                else:
                    if stdlib:
                        # Other libraries write their own literal (ujson: Inf)
                        self.assertIn(literal, dumped)

        # Integers of too many digits are refused: by Python itself since
        # 3.11, by the library before (forced here to check it everywhere)
        big = "1" * 4301
        if stdlib:
            self.assertRaises(
                ValueError, jsonrpclib.loads, '{"id": 1, "result": ' + big + "}"
            )
        bounded = jsonrpclib.jsonlib.BOUNDED_DIGITS
        jsonrpclib.jsonlib.BOUNDED_DIGITS = False
        if bounded:
            python_limit = sys.get_int_max_str_digits()
            sys.set_int_max_str_digits(0)
        try:
            loads = jsonrpclib.jsonlib.JsonHandler().get_methods()[0]
            self.assertRaises(ValueError, loads, "[" + big + "]")
            self.assertEqual([-int(big[1:])], loads("[-" + big[1:] + "]"))
        finally:
            jsonrpclib.jsonlib.BOUNDED_DIGITS = bounded
            if bounded:
                sys.set_int_max_str_digits(python_limit)

        # A cycle is visited once, then reported by the JSON library, instead
        # of making the check loop forever
        cycle = []
        cycle.append(cycle)
        plain = jsonrpclib.config.Config(use_jsonclass=False)

        # Non-finite Decimal values are refused without class translation
        # too, whatever the JSON library, with the ones no float can hold
        for value in ("NaN", "Infinity", "1E+400"):
            with sub_test(self, decimal=value):
                self.assertRaises(
                    ValueError,
                    jsonrpclib.dumps,
                    [decimal.Decimal(value)],
                    "m",
                    config=plain,
                )

        # The type of the error depends on the JSON library
        self.assertRaises(
            Exception,
            jsonrpclib.dumps,
            [cycle],
            "m",
            config=plain,
        )

    def test_response_id_checked(self):
        """
        Tests that a response to another request is refused, unless the check
        is disabled
        """
        unchecked = jsonrpclib.config.Config(check_response_id=False)
        for response_id, error, accepted in (
            ("other", None, False),
            (None, None, False),
            (None, {"code": -32700, "message": "Parse error"}, True),
        ):
            for config in (jsonrpclib.config.DEFAULT, unchecked):
                response = {"jsonrpc": "2.0", "id": response_id}
                if error:
                    response["error"] = error
                else:
                    response["result"] = 42

                client = jsonrpclib.ServerProxy(
                    "http://localhost:1", config=config
                )
                client._run_request = lambda request, notify=False: response
                checked = config is not unchecked
                with sub_test(self, id=response_id, checked=checked):
                    try:
                        client.ping()
                    except jsonrpclib.ProtocolError as ex:
                        error_args = ex.args[0]
                    else:
                        error_args = None

                    if accepted or config is unchecked:
                        # The error of the server (if any) is raised
                        self.assertEqual(
                            error and (error["code"], error["message"]),
                            error_args,
                        )
                    else:
                        self.assertIn("doesn't match", str(error_args))

    def test_hostile_responses(self):
        """
        Tests that a malformed response raises a ProtocolError, whatever its
        content: the server chooses it
        """
        config = jsonrpclib.config.Config(check_response_id=False)
        for response in HOSTILE_RESPONSES:
            client = jsonrpclib.ServerProxy("http://localhost:1", config=config)
            client._run_request = lambda request, notify=False: response
            with sub_test(self, response=response):
                self.assertRaises(jsonrpclib.ProtocolError, client.ping)
                try:
                    # Nothing to read in an empty error: may be accepted
                    client._notify.ping()
                except jsonrpclib.ProtocolError:
                    pass
        for text in HOSTILE_RESPONSE_TEXTS:
            with sub_test(self, text=text[:20]):
                self.assertRaises(
                    jsonrpclib.ProtocolError,
                    jsonrpclib.jsonrpc._parse_response,
                    text,
                    config,
                )

    def test_batch_matched_by_id(self):
        """
        Tests that the responses of a batch are matched by ID, whatever their
        order
        """

        def reversed_answers(request, notify=False):
            requests = json.loads(request)
            return [
                {"jsonrpc": "2.0", "id": entry["id"], "result": entry["method"]}
                for entry in reversed(requests)
                if "id" in entry
            ]

        client = jsonrpclib.ServerProxy("http://localhost:1")
        client._run_request = reversed_answers
        batch = jsonrpclib.MultiCall(client)
        batch.getnewaddress()
        batch._notify.log()
        batch.getbalance()
        self.assertEqual(["getnewaddress", "getbalance"], list(batch()))

        # An unknown ID is refused
        client._run_request = lambda request, notify=False: [
            {"jsonrpc": "2.0", "id": "forged", "result": 1}
        ]
        batch = jsonrpclib.MultiCall(client)
        batch.getbalance()
        self.assertRaises(jsonrpclib.ProtocolError, batch)

        # Two responses with the same ID
        client._run_request = lambda request, notify=False: [
            {"jsonrpc": "2.0", "id": entry["id"], "result": 1}
            for entry in json.loads(request) * 2
        ]
        batch = jsonrpclib.MultiCall(client)
        batch.getbalance()
        self.assertRaises(jsonrpclib.ProtocolError, batch)

        # No response: refused, unless the batch only held notifications (or
        # for a single call)
        for answer in (None, [], {}):
            client._run_request = lambda request, notify=False: answer
            self.assertRaises(jsonrpclib.ProtocolError, client.getbalance)
            batch = jsonrpclib.MultiCall(client)
            batch.getbalance()
            self.assertRaises(jsonrpclib.ProtocolError, batch)
            batch = jsonrpclib.MultiCall(client)
            batch._notify.log()
            self.assertEqual([], list(batch()))

        # A single error answers the whole batch (batch refused)
        client._run_request = lambda request, notify=False: {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Batch too large."},
        }
        batch = jsonrpclib.MultiCall(client)
        batch.getbalance()
        self.assertRaises(jsonrpclib.ProtocolError, batch)

        # The check follows the configuration of the proxy
        unchecked = jsonrpclib.ServerProxy(
            "http://localhost:1",
            config=jsonrpclib.config.Config(check_response_id=False),
        )
        unchecked._run_request = lambda request, notify=False: [
            {"jsonrpc": "2.0", "id": "forged", "result": 1}
        ]
        batch = jsonrpclib.MultiCall(unchecked)
        batch.getbalance()
        self.assertEqual([1], list(batch()))

    def test_error_body_not_read(self):
        """
        Tests that the body of an HTTP error response is not read: the server
        chooses its size
        """
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def serve():
            conn, _ = listener.accept()
            try:
                conn.recv(65536)
                # Announces a huge body, sends a few bytes, then waits
                conn.sendall(
                    b"HTTP/1.0 500 Oops\r\nContent-Length: 100000000\r\n\r\nx"
                )
                time.sleep(3)
            finally:
                conn.close()

        thread = threading.Thread(target=serve)
        thread.daemon = True
        thread.start()
        try:
            client = jsonrpclib.ServerProxy(
                "http://127.0.0.1:{0}".format(listener.getsockname()[1]),
                timeout=10,
            )
            start = time.time()
            self.assertRaises(jsonrpclib.jsonrpc.TransportError, client.ping)
            self.assertLess(time.time() - start, 2)
        finally:
            listener.close()


class PayloadTests(unittest.TestCase):
    """
    Tests for the Payload class
    """

    def test_request_rpcid_zero(self):
        """
        Tests that rpcid=0 is preserved and not overwritten.
        Verifies the fix for 'if not self.id' (falsy check) vs
        'if self.id is None'.
        """
        from jsonrpclib.jsonrpc import Payload

        payload = Payload(rpcid=0, version=2.0)
        request = payload.request("test_method")
        self.assertEqual(request["id"], 0)
