#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests which errors are reported to the peer, and what they contain.

An unexpected server-side error must not describe itself to the caller: the
exception, its message and the source lines stay in the logs, and the peer only
gets a reference to look them up with. The errors which describe what the
*caller* sent (invalid request, unknown method, invalid parameters) stay
explicit, as they are meant to be acted upon.

Interruptions (KeyboardInterrupt, SystemExit) are not errors of the call: they
must stop the server instead of being reported as a result.

:license: Apache License 2.0
"""

# Standard library
import json
import logging
import re
import socket
import threading
import unittest

try:
    import xmlrpc.server as xmlrpcserver
except ImportError:
    import SimpleXMLRPCServer as xmlrpcserver  # type: ignore

# JSON-RPC library
import jsonrpclib.config
from jsonrpclib import Fault, ProtocolError, ServerProxy
from jsonrpclib.SimpleJSONRPCServer import (
    SimpleJSONRPCDispatcher,
    SimpleJSONRPCServer,
)
from jsonrpclib.utils import to_bytes

# Tests utilities
from tests.utilities import raw_post, response_body, sub_test

# ------------------------------------------------------------------------------

HOST = socket.gethostbyname("localhost")

# The secret must never reach the peer
SECRET = "hunter2"

# Reference added to the message sent to the peer
REF_PATTERN = re.compile(r"Server error \(ref: ([0-9a-f]+)\)")


def boom():
    """
    A method which fails, like any real method eventually does
    """
    raise ValueError("db password is {0}".format(SECRET))


class ListHandler(logging.Handler):
    """
    Keeps the log records, to check what the server logged
    """

    def __init__(self):
        """
        Sets up members
        """
        logging.Handler.__init__(self)
        self.records = []

    def emit(self, record):
        """
        Stores the record
        """
        self.records.append(record)

    def get_text(self):
        """
        Returns the formatted content of all records, including the tracebacks

        :return: The text of the stored log records
        """
        return "\n".join(self.format(record) for record in self.records)


# ------------------------------------------------------------------------------


class ErrorDetailsTests(unittest.TestCase):
    """
    Checks what a caller learns about a server-side error
    """

    def setUp(self):
        """
        Tests initialization
        """
        self.server = None
        self.thread = None

        # Catch what the server logs (assertLogs doesn't exist on Python 2.7)
        self.log_handler = ListHandler()
        self.logger = logging.getLogger("jsonrpclib.SimpleJSONRPCServer")
        self.logger.addHandler(self.log_handler)

        # Keep the logs of the tests quiet
        self.old_propagate = self.logger.propagate
        self.logger.propagate = False

    def tearDown(self):
        """
        Post-test clean up
        """
        self.logger.removeHandler(self.log_handler)
        self.logger.propagate = self.old_propagate

        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)
            self.server = None
            self.thread = None

    def make_client(self, config=None):
        """
        Starts a server and returns a client for it

        :param config: The configuration of the server and of the client
        :return: A ServerProxy talking to the server
        """
        config = config or jsonrpclib.config.Config()

        self.server = SimpleJSONRPCServer(
            (HOST, 0), logRequests=False, config=config
        )
        self.server.register_function(boom)
        self.server.register_function(lambda x, y: x + y, "add")
        self.server.register_function(lambda x: x + 1, "concat")

        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True
        self.thread.start()

        port = self.server.socket.getsockname()[1]
        return ServerProxy("http://{0}:{1}".format(HOST, port), config=config)

    def call_error(self, method, *args):
        """
        Calls a method which is expected to fail and returns the error

        :param method: A bound remote method
        :return: The (code, message) tuple of the error
        """
        try:
            method(*args)
        except ProtocolError as ex:
            return ex.args[0][0], ex.args[0][1]

        self.fail("No error raised")

    def test_exception_details_not_sent(self):
        """
        Tests that a failing method doesn't describe its exception to the peer
        """
        client = self.make_client()
        code, message = self.call_error(client.boom)

        self.assertEqual(-32603, code)

        # Nothing about the exception, the source or the file
        self.assertNotIn(SECRET, message)
        self.assertNotIn("ValueError", message)
        self.assertNotIn(".py", message)
        self.assertNotIn("Traceback", message)

    def test_error_reference_is_logged(self):
        """
        Tests that the reference given to the peer is in the logs, along with
        the details of the error
        """
        client = self.make_client()
        _, message = self.call_error(client.boom)

        match = REF_PATTERN.search(message)
        self.assertIsNotNone(match, "No error reference in {0}".format(message))

        # The details are kept on the server side, under the same reference
        logged = self.log_handler.get_text()
        self.assertIn(match.group(1), logged)
        self.assertIn(SECRET, logged)
        self.assertIn("ValueError", logged)
        self.assertIn("Traceback", logged)

    def test_exception_details_opt_in(self):
        """
        Tests that the details can be sent back on request
        """
        config = jsonrpclib.config.Config(send_exception_details=True)
        client = self.make_client(config)
        code, message = self.call_error(client.boom)

        self.assertEqual(-32603, code)
        self.assertIsNotNone(REF_PATTERN.search(message))
        self.assertIn(SECRET, message)
        self.assertIn("ValueError", message)

    def test_caller_errors_stay_explicit(self):
        """
        Tests that the errors describing what the caller sent are unchanged:
        they are meant to be acted upon by the caller
        """
        client = self.make_client()

        # Unknown method
        code, message = self.call_error(client.no_such_method)
        self.assertEqual(-32601, code)
        self.assertIn("no_such_method", message)

        # Invalid parameters
        code, message = self.call_error(client.add, 1, 2, 3)
        self.assertEqual(-32602, code)
        self.assertIn("Invalid parameters", message)

    def test_internal_type_error_not_sent(self):
        """
        Tests that a TypeError raised inside a method is a server error, not an
        invalid call: its message is an internal detail
        """
        client = self.make_client()
        code, message = self.call_error(client.concat, "a")
        self.assertEqual(-32603, code)
        self.assertIsNotNone(REF_PATTERN.search(message))
        self.assertNotIn("concatenate", message)
        self.assertIn("TypeError", self.log_handler.get_text())

    def test_constructor_errors_not_quoted(self):
        """
        Tests that the text of an exception raised by a constructor goes to
        the logs, not to the peer, unlike the errors of the class translation
        itself, unless the details are explicitly allowed
        """

        class Leaky(object):
            def __init__(self, value):
                raise RuntimeError(SECRET)

        class LeakyType(object):
            # jsonclass translates a TypeError: it must not quote this one
            def __init__(self, value):
                raise TypeError(SECRET)

        config = jsonrpclib.config.Config()
        config.classes.add(Leaky)
        config.classes.add(LeakyType)
        dispatcher = SimpleJSONRPCDispatcher(config=config)
        dispatcher.register_function(boom)
        expected = {
            "Leaky": "RuntimeError",
            "LeakyType": "Error instantiating LeakyType",
            "Unknown": "not registered",
        }
        jsonclass_logger = logging.getLogger("jsonrpclib.jsonclass")
        jsonclass_logger.addHandler(self.log_handler)
        try:
            for name, text in expected.items():
                request = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "boom",
                        "params": [{"__jsonclass__": [name, [1]]}],
                    }
                )
                with sub_test(self, name=name):
                    del self.log_handler.records[:]
                    answer = dispatcher._marshaled_dispatch(request)
                    self.assertIn(text, answer)
                    self.assertNotIn(SECRET, answer)
                    self.assertEqual(
                        SECRET in self.log_handler.get_text(),
                        name != "Unknown",
                    )

            # Quoted when explicitly allowed, as the syntax errors
            config.send_exception_details = True
            for name in ("Leaky", "LeakyType"):
                request = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "boom",
                        "params": [{"__jsonclass__": [name, [1]]}],
                    }
                )
                with sub_test(self, name=name, details=True):
                    self.assertIn(
                        SECRET, dispatcher._marshaled_dispatch(request)
                    )
            try:
                jsonrpclib.loads('{"id": 1,')
            except Exception as ex:
                # Its text depends on the JSON library
                detail = str(ex)
            for details in (False, True):
                config.send_exception_details = details
                with sub_test(self, syntax=True, details=details):
                    error = json.loads(
                        dispatcher._marshaled_dispatch('{"id": 1,')
                    )["error"]
                    self.assertEqual(-32700, error["code"])
                    self.assertEqual(details, detail in error["message"])
        finally:
            jsonclass_logger.removeHandler(self.log_handler)

    def test_multicall_errors_not_sent(self):
        """
        Tests that an exception escaping _dispatch in a system.multicall is
        answered as in a direct call, not quoted as the standard library does,
        and that each failing call is a fault dictionary, as in XML-RPC
        """

        class Leaky(object):
            def _dispatch(self, method, params):
                if method == "fault":
                    # Raised on purpose: still given as is
                    raise xmlrpcserver.Fault(42, "wanted")
                boom()

        calls = [
            {"methodName": "any", "params": []},
            {"methodName": "fault", "params": []},
            {"methodName": "add", "params": [1]},
            {"methodName": "add", "params": [1, 2]},
        ]
        for use_jsonclass in (True, False):
            with sub_test(self, use_jsonclass=use_jsonclass):
                config = jsonrpclib.config.Config(use_jsonclass=use_jsonclass)
                dispatcher = SimpleJSONRPCDispatcher(config=config)
                dispatcher.register_instance(Leaky())
                dispatcher.register_function(lambda x, y: x + y, "add")
                dispatcher.register_multicall_functions()
                request = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "system.multicall",
                    "params": [calls],
                }
                response = dispatcher._marshaled_dispatch(json.dumps(request))
                self.assertNotIn(SECRET, response)
                leaked, wanted, invalid, added = json.loads(response)["result"]
                self.assertEqual(
                    ["faultCode", "faultString"], sorted(leaked.keys())
                )
                self.assertEqual(-32603, leaked["faultCode"])
                self.assertIsNotNone(REF_PATTERN.search(leaked["faultString"]))
                self.assertIn(SECRET, self.log_handler.get_text())
                self.assertEqual(
                    {"faultCode": 42, "faultString": "wanted"}, wanted
                )
                self.assertEqual(
                    ["faultCode", "faultString"], sorted(invalid.keys())
                )
                self.assertEqual(-32602, invalid["faultCode"])
                self.assertEqual([3], added)

                # A client with the same configuration loads the response
                client = self.make_client(config)
                self.server.register_multicall_functions()
                results = client.system.multicall(calls[2:])
                self.assertEqual(-32602, results[0]["faultCode"])
                self.assertEqual([3], results[1])
                self.server.shutdown()
                self.server.server_close()
                self.thread.join(5)
                self.server = None

    def test_peer_strings_escaped_in_logs(self):
        """
        Tests that the method name given by the peer can't forge log lines,
        nor flood them
        """
        client = self.make_client()
        for name in ("x\nFAKE LOG LINE: admin logged in", "x" * 100000):
            with sub_test(self, name=name[:10]):
                del self.log_handler.records[:]
                code, message = self.call_error(getattr(client, name))
                self.assertEqual(-32601, code)
                self.assertLess(len(message), 1000)
                text = self.log_handler.get_text()
                self.assertNotIn("\nFAKE", text)
                self.assertLess(len(text), 1000)

                # Same for a class name and for a parameter name
                for error, method, params in (
                    ("-32700", "boom", [{"__jsonclass__": [name, []]}]),
                    ("-32602", "add", {name: 1}),
                ):
                    del self.log_handler.records[:]
                    body = self.post_body(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": method,
                                "params": params,
                            }
                        )
                    )
                    self.assertIn(error, body)
                    self.assertLess(len(body), 1000)
                    text = self.log_handler.get_text()
                    self.assertNotIn("\nFAKE", text)
                    self.assertLess(len(text), 1000)

    def test_request_handler_error(self):
        """
        Tests that an error raised while handling the request itself doesn't
        disclose the server paths (it is answered by the do_POST error
        handler), and that a body which is not UTF-8 is a parse error
        """
        self.make_client()

        def post(body):
            return response_body(
                raw_post(
                    HOST,
                    self.server.socket.getsockname()[1],
                    "Content-Type: application/json-rpc\r\n"
                    "Content-Length: {0}\r\n".format(len(body)),
                    body,
                )
            )

        body = post(b"\xff\xfe\xff\xfe")
        self.assertIn("-32700", body)
        self.assertNotIn("UnicodeDecodeError", body)

        def fail(*args):
            raise RuntimeError("/secret/path.py")

        self.server._marshaled_dispatch = fail
        body = post(b"{}")

        # The error is reported, without describing the server
        self.assertIsNotNone(
            REF_PATTERN.search(body), "No error reference in {0}".format(body)
        )
        self.assertNotIn(".py", body)
        self.assertNotIn("Traceback", body)

    def post_body(self, body):
        """
        Sends a raw request body to the test server

        :param body: The body of the request, as a string
        :return: The body of the response, as a string
        """
        raw_body = to_bytes(body)
        return response_body(
            raw_post(
                HOST,
                self.server.socket.getsockname()[1],
                "Content-Type: application/json-rpc\r\n"
                "Content-Length: {0}\r\n".format(len(raw_body)),
                raw_body,
            )
        )

    def test_parse_error_quotes_a_bounded_part(self):
        """
        Tests that an unparsable request is not quoted back in full
        """
        self.make_client()

        padding = "x" * 20000
        answer = self.post_body(
            '{{"jsonrpc":"2.0","id":1,"method":"m","params":["{0}"'.format(
                padding
            )
        )

        # The answer must not grow with the request
        self.assertLess(len(answer), 1024)
        self.assertNotIn(padding, answer)

        # Quoted to the peer, who sent it, not in the logs: it may hold secrets
        self.assertIn(padding[:10], answer)
        self.assertNotIn(padding[:10], self.log_handler.get_text())

        # The caller still learns what was wrong, and what was left out
        self.assertIn("-32700", answer)
        self.assertIn("characters", answer)

    def test_invalid_request_quotes_a_bounded_part(self):
        """
        Tests that a request without a version marker is not quoted back in
        full either
        """
        self.make_client()

        padding = "y" * 20000
        answer = self.post_body(
            '{{"method":"ping","params":["{0}"]}}'.format(padding)
        )

        self.assertLess(len(answer), 1024)
        self.assertNotIn(padding, answer)
        self.assertNotIn(padding[:10], self.log_handler.get_text())
        self.assertIn("-32600", answer)
        self.assertIn("characters", answer)

    def test_short_request_is_quoted_as_is(self):
        """
        Tests that a small request is still quoted back entirely: the point is
        to bound the answer, not to hide what the caller sent
        """
        self.make_client()

        answer = self.post_body('{"jsonrpc":"2.0","id":1,')

        self.assertIn('{\\"jsonrpc\\":\\"2.0\\",\\"id\\":1,', answer)
        self.assertNotIn("characters)", answer)

    def test_quoted_size_comes_from_config(self):
        """
        Tests that the quoted part of an invalid request follows the server
        configuration
        """
        self.make_client(jsonrpclib.config.Config(max_echoed_request_size=8))

        answer = self.post_body('{"jsonrpc":"2.0","id":1,')

        self.assertIn('{\\"jsonrp... (24 characters)', answer)

    def test_quoted_size_from_deprecated_constant(self):
        """
        Tests that the module constant 1.2 offered still bounds the quoted
        part while the Config keeps its default, and that the Config wins
        """
        import jsonrpclib.dispatcher as dispatcher
        import jsonrpclib.SimpleJSONRPCServer as server

        self.make_client()
        request = '{"jsonrpc":"2.0","id":1,'
        # Module, Config, expected quote
        cases = (
            (server, None, '{\\"jsonrp... (24 characters)'),
            (dispatcher, None, '{\\"jsonrp... (24 characters)'),
            (server, 4, '{\\"js... (24 characters)'),
        )
        for module, size, expected in cases:
            self.server.json_config = jsonrpclib.config.Config(
                max_echoed_request_size=size or 256
            )
            module.MAX_ECHOED_REQUEST_SIZE = 8
            try:
                self.assertIn(expected, self.post_body(request))
            finally:
                module.MAX_ECHOED_REQUEST_SIZE = 256


# ------------------------------------------------------------------------------


class InterruptionTests(unittest.TestCase):
    """
    Checks that an interruption isn't turned into a JSON-RPC error.

    A KeyboardInterrupt or a SystemExit means the server is being stopped: it
    must travel up to the server loop, where a normal exception is caught and
    reported to the caller.
    """

    def setUp(self):
        """
        Tests initialization
        """
        self.dispatcher = SimpleJSONRPCDispatcher()
        self.dispatcher.register_function(boom, "boom")

        for exception in (KeyboardInterrupt, SystemExit):
            self.dispatcher.register_function(
                self.make_raiser(exception), exception.__name__
            )

    @staticmethod
    def make_raiser(exception):
        """
        Returns a method raising the given exception

        :param exception: An exception class
        :return: A method raising it
        """

        def raiser():
            raise exception("Stopping")

        return raiser

    def test_dispatch_lets_interruptions_through(self):
        """
        Tests that _dispatch doesn't convert an interruption into a Fault
        """
        for exception in (KeyboardInterrupt, SystemExit):
            self.assertRaises(
                exception,
                self.dispatcher._dispatch,
                exception.__name__,
                [],
            )

    def test_dispatch_reports_errors(self):
        """
        Tests that a normal exception is still reported as a Fault
        """
        fault = self.dispatcher._dispatch("boom", [])
        self.assertIsInstance(fault, Fault)
        self.assertEqual(-32603, fault.faultCode)

    def test_marshaled_dispatch_lets_interruptions_through(self):
        """
        Tests that the whole dispatch chain lets an interruption reach the
        request handler, which lets it reach the server loop
        """
        for exception in (KeyboardInterrupt, SystemExit):
            request = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": exception.__name__,
                    "params": [],
                }
            )
            self.assertRaises(
                exception, self.dispatcher._marshaled_dispatch, request
            )


if __name__ == "__main__":
    unittest.main()
