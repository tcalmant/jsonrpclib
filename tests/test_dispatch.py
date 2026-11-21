#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests the dispatch hooks and entry points of SimpleJSONRPCDispatcher.

These are public behaviours no other test covers: the custom dispatch method,
which replaces the resolution of the method names entirely (this is what Pelix
remote services rely on), the public dispatch steps, and the notification
thread pool.

:license: Apache License 2.0
"""

# Standard library
import json
import threading
import unittest

# JSON-RPC library
import jsonrpclib
import jsonrpclib.config
from jsonrpclib import Fault
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCDispatcher
from jsonrpclib.threadpool import ThreadPool

# Tests utilities
from tests.utilities import sub_test

# ------------------------------------------------------------------------------


def make_request(method, params=None, rpcid=1):
    """
    Prepares a JSON-RPC request string

    :param method: Name of the method to call
    :param params: Parameters of the call
    :param rpcid: Request ID (no ID at all if None, i.e. a notification)
    :return: The request, as a JSON string
    """
    request = {"jsonrpc": "2.0", "method": method, "params": params or []}
    if rpcid is not None:
        request["id"] = rpcid

    return json.dumps(request)


def registered(*args):
    """
    A method registered in the dispatcher
    """
    return "registered"


# ------------------------------------------------------------------------------


class DispatchMethodTests(unittest.TestCase):
    """
    Checks the custom dispatch method, which replaces the resolution of the
    method names (used by Pelix remote services)
    """

    def setUp(self):
        """
        Tests initialization
        """
        self.dispatcher = SimpleJSONRPCDispatcher()
        self.calls = []

    def dispatch(self, method, params):
        """
        Custom dispatch method: keeps track of the calls it gets

        :param method: Name of the method to call
        :param params: Parameters of the call
        :return: A constant result
        """
        self.calls.append((method, params))
        return "dispatched"

    def test_dispatch_method_resolves_unknown_names(self):
        """
        Tests that the custom dispatch method is called for a name the
        dispatcher knows nothing about
        """
        answer = json.loads(
            self.dispatcher._marshaled_dispatch(
                make_request("no.such.method", [1, 2]), self.dispatch
            )
        )

        self.assertEqual("dispatched", answer["result"])
        self.assertListEqual([("no.such.method", [1, 2])], self.calls)

    def test_dispatch_method_replaces_registered_methods(self):
        """
        Tests that the custom dispatch method has priority over the registered
        methods: it is the only resolution used
        """
        self.dispatcher.register_function(registered, "registered")

        answer = json.loads(
            self.dispatcher._marshaled_dispatch(
                make_request("registered"), self.dispatch
            )
        )

        self.assertEqual("dispatched", answer["result"])
        self.assertListEqual([("registered", [])], self.calls)

        # Without it, the registered method answers
        answer = json.loads(
            self.dispatcher._marshaled_dispatch(make_request("registered"))
        )
        self.assertEqual("registered", answer["result"])

    def test_dispatch_method_error(self):
        """
        Tests that an error raised by the custom dispatch method is reported
        as an internal error
        """

        def failing_dispatch(method, params):
            raise ValueError("No luck")

        answer = json.loads(
            self.dispatcher._marshaled_dispatch(
                make_request("whatever"), failing_dispatch
            )
        )

        self.assertEqual(-32603, answer["error"]["code"])
        self.assertNotIn("No luck", answer["error"]["message"])
        # The error answers the request: same ID
        self.assertEqual(1, answer["id"])

        # A notification is never answered, even with an error
        self.assertEqual(
            "",
            self.dispatcher._marshaled_dispatch(
                make_request("whatever", rpcid=None), failing_dispatch
            ),
        )

    def test_overridden_single_dispatch_returning_fault(self):
        """
        Tests that a subclass whose _marshaled_single_dispatch returns a Fault
        still gets an error response, in a single call as in a batch (1.2)
        """

        class FaultDispatcher(SimpleJSONRPCDispatcher):
            def _marshaled_single_dispatch(self, request, dispatch_method=None):
                return Fault(-32001, "custom", rpcid=request.get("id"))

        dispatcher = FaultDispatcher()
        request = make_request("whatever")
        for data in (request, "[{0}]".format(request)):
            answer = json.loads(dispatcher._marshaled_dispatch(data))
            if isinstance(answer, list):
                answer = answer[0]

            self.assertEqual(-32001, answer["error"]["code"])
            self.assertEqual("custom", answer["error"]["message"])
            self.assertEqual(1, answer["id"])

        # The public entry point calls the overridden private method
        answer = json.loads(dispatcher.marshaled_dispatch(request))
        self.assertEqual(-32001, answer["error"]["code"])

    def test_public_entry_points(self):
        """
        Tests that the public steps give, chained, what the private dispatch
        gives, and that nothing to answer gives None and an empty string
        """
        self.dispatcher.register_function(registered)
        call = make_request("registered")
        notification = make_request("registered", rpcid=None)
        for data, answered in (
            (call, True),
            ("[{0}, {1}]".format(call, notification), True),
            (notification, False),
            ("[{0}]".format(notification), False),
            ("{invalid", True),
            ("[]", True),
        ):
            # No subTest(): this module also runs on Python 2.7
            expected = self.dispatcher._marshaled_dispatch(data)
            self.assertEqual(
                self.dispatcher.marshaled_dispatch(data), expected, data
            )

            request, fault = self.dispatcher.load_request(data)
            if fault is not None:
                self.assertIsNone(request, data)
                response = fault.dump()
            else:
                response = self.dispatcher.unmarshaled_dispatch(request)
            self.assertEqual(response is not None, answered, data)
            self.assertEqual(
                json.loads(self.dispatcher.dump_response(response) or "0"),
                json.loads(expected or "0"),
                data,
            )

        # The dispatch method is given to the public dispatch too
        request, _ = self.dispatcher.load_request(make_request("other", [1]))
        response = self.dispatcher.unmarshaled_dispatch(request, self.dispatch)
        self.assertEqual(response["result"], "dispatched")
        self.assertEqual(self.calls, [("other", [1])])

        # Each public method calls its private counterpart, which a subclass
        # overrides
        calls = []

        class Recording(SimpleJSONRPCDispatcher):
            def _parse_request(self, data):
                calls.append("_parse_request")
                return SimpleJSONRPCDispatcher._parse_request(self, data)

            def _unmarshaled_dispatch(self, request, dispatch_method=None):
                calls.append("_unmarshaled_dispatch")
                return SimpleJSONRPCDispatcher._unmarshaled_dispatch(
                    self, request, dispatch_method
                )

            def _marshal_response(self, response):
                calls.append("_marshal_response")
                return SimpleJSONRPCDispatcher._marshal_response(self, response)

            def _marshaled_dispatch(
                self, data, dispatch_method=None, path=None
            ):
                calls.append(("_marshaled_dispatch", path))
                return SimpleJSONRPCDispatcher._marshaled_dispatch(
                    self, data, dispatch_method, path
                )

        dispatcher = Recording()
        dispatcher.register_function(registered)
        request, _ = dispatcher.load_request(call)
        dispatcher.dump_response(dispatcher.unmarshaled_dispatch(request))
        self.assertEqual(
            calls,
            ["_parse_request", "_unmarshaled_dispatch", "_marshal_response"],
        )
        del calls[:]
        dispatcher.marshaled_dispatch(call, path="/x")
        self.assertEqual(calls[0], ("_marshaled_dispatch", "/x"))

    def test_handler_with_other_dispatcher(self):
        """
        Tests that the request handler works with a server object which only
        has the private dispatch of the standard library, as
        MultiPathXMLRPCServer giving each path to a JSON-RPC dispatcher
        """
        from jsonrpclib import ServerProxy
        from jsonrpclib.SimpleJSONRPCServer import (
            SimpleJSONRPCRequestHandler,
            xmlrpcserver,
        )

        class Handler(SimpleJSONRPCRequestHandler):
            rpc_paths = ("/a",)

        server = xmlrpcserver.MultiPathXMLRPCServer(
            ("127.0.0.1", 0), requestHandler=Handler, logRequests=False
        )
        self.addCleanup(server.server_close)
        dispatcher = SimpleJSONRPCDispatcher()
        dispatcher.register_function(pow)
        server.add_dispatcher("/a", dispatcher)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(server.shutdown)

        proxy = ServerProxy(
            "http://127.0.0.1:{0}/a".format(server.server_address[1])
        )
        self.assertEqual(proxy.pow(2, 3), 8)


# ------------------------------------------------------------------------------


class RequestLimitsTests(unittest.TestCase):
    """
    Checks the requests refused by the dispatcher
    """

    def test_batch_size_limit(self):
        """
        Tests that a batch, or a system.multicall, larger than the bound is
        refused as a whole: the value of SimpleJSONRPCServer.MAX_BATCH_SIZE
        (1000), read at each request, also by a dispatcher used alone (0
        means unlimited)
        """
        import jsonrpclib.SimpleJSONRPCServer as server_module
        from jsonrpclib import ServerProxy

        dispatcher = SimpleJSONRPCDispatcher()
        server = server_module.SimpleJSONRPCServer(
            ("127.0.0.1", 0), logRequests=False
        )
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(server.shutdown)
        proxy = ServerProxy(
            "http://127.0.0.1:{0}".format(server.server_address[1])
        )

        def send(request):
            return json.loads(dispatcher._marshaled_dispatch(request))

        for target in (dispatcher, server):
            target.register_function(lambda: "pong", "ping")
            target.register_multicall_functions()

        default = server_module.MAX_BATCH_SIZE
        for target, size, setting, accepted in (
            (send, 10, None, True),
            (send, 1001, None, False),
            (send, 3, 2, False),
            (proxy._run_request, 1001, None, False),
            (proxy._run_request, 1001, 0, True),
            (proxy._run_request, 2, 2, True),
            (proxy._run_request, 3, 2, False),
        ):
            batch = [
                {"jsonrpc": "2.0", "id": i, "method": "ping"}
                for i in range(size)
            ]
            # Same bound for the calls of a system.multicall
            multicall = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "system.multicall",
                "params": [[{"methodName": "ping", "params": []}] * size],
            }
            for request in (batch, multicall):
                with sub_test(
                    self,
                    server=target is not send,
                    size=size,
                    setting=setting,
                    batch=request is batch,
                ):
                    if setting is not None:
                        server_module.MAX_BATCH_SIZE = setting
                    try:
                        response = target(json.dumps(request))
                    finally:
                        server_module.MAX_BATCH_SIZE = default
                    if accepted:
                        if request is multicall:
                            response = response["result"]
                        self.assertEqual(size, len(response))
                    else:
                        self.assertEqual(-32600, response["error"]["code"])

        # A system.multicall can't be nested in a batch nor in another one:
        # each level being bounded, their calls would multiply
        ping = {"methodName": "ping", "params": []}
        nested = {"methodName": "system.multicall", "params": [[ping]]}
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "system.multicall",
                "params": [[ping]],
            },
        ]
        response = json.loads(dispatcher._marshaled_dispatch(json.dumps(batch)))
        self.assertEqual("pong", response[0]["result"])
        self.assertEqual(-32600, response[1]["error"]["code"])
        self.assertEqual(2, response[1]["id"])

        # Neither run nor answered as a notification
        del batch[1]["id"]
        response = json.loads(dispatcher._marshaled_dispatch(json.dumps(batch)))
        self.assertEqual(1, len(response))
        self.assertEqual("pong", response[0]["result"])

        multicall = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "system.multicall",
            "params": [[ping, nested]],
        }
        response = json.loads(
            dispatcher._marshaled_dispatch(json.dumps(multicall))
        )
        self.assertEqual(["pong"], response["result"][0])
        self.assertEqual(-32600, response["result"][1]["faultCode"])

    def test_request_id_type(self):
        """
        Tests that a request ID which can't be sent back (turned into an
        object by the class translation) is refused before the call, and that
        any JSON value is accepted, in JSON-RPC 1.0 and 2.0
        """
        called = []
        dispatcher = SimpleJSONRPCDispatcher()
        dispatcher.register_function(lambda: called.append(1), "send")
        decimal_id = {"__jsonclass__": ["decimal.Decimal", ["3"]]}
        for rpcid, valid in (
            ("a", True),
            (1, True),
            (1.5, True),
            (True, True),
            ([1, None], True),
            ({"a": [1]}, True),
            (decimal_id, False),
            ([decimal_id], False),
            ({"a": decimal_id}, False),
        ):
            for version in ("2.0", None):
                request = {"id": rpcid, "method": "send", "params": []}
                if version:
                    request["jsonrpc"] = version
                with sub_test(self, rpcid=rpcid, version=version):
                    del called[:]
                    response = json.loads(
                        dispatcher._marshaled_dispatch(json.dumps(request))
                    )
                    self.assertEqual(valid, bool(called))
                    if valid:
                        self.assertIsNone(response.get("error"))
                        self.assertEqual(rpcid, response["id"])
                    else:
                        self.assertEqual(-32600, response["error"]["code"])

    def test_non_ascii_request(self):
        """
        Tests that the errors quoting a non-ASCII request (unicode on Python
        2.7) are answered
        """
        # Unicode on Python 2.7 too, where black drops the u prefix
        accent = b"\xc3\xa9".decode("utf-8")
        start = '{"jsonrpc": "2.0", "id": 1, "method": "'
        dispatcher = SimpleJSONRPCDispatcher()
        for body, code in (
            (start + "m" + accent + 'thode"}', -32601),
            # Unterminated object: an unterminated string makes orjson 3.6.1
            # abort the interpreter (Python 3.6)
            (start + accent + '"', -32700),
            (start + accent * 300 + '"', -32700),
        ):
            with sub_test(self, body=body[:50]):
                response = json.loads(dispatcher._marshaled_dispatch(body))
                self.assertEqual(code, response["error"]["code"])
                self.assertIn(accent, response["error"]["message"])

    def test_deep_invalid_request(self):
        """
        Tests that an invalid request nested beyond the stack is answered
        """
        deep = []
        for _ in range(100000):
            deep = [deep]
        response = SimpleJSONRPCDispatcher()._unmarshaled_dispatch({"x": deep})
        self.assertEqual(-32600, response["error"]["code"])

    def test_non_finite_numbers(self):
        """
        Tests that NaN and Infinity never reach a method
        """
        called = []
        dispatcher = SimpleJSONRPCDispatcher()
        dispatcher.register_function(called.append, "send")
        for literal in ("NaN", "Infinity", "-Infinity"):
            request = (
                '{{"jsonrpc": "2.0", "id": 1, "method": "send", '
                '"params": [{0}]}}'.format(literal)
            )
            with sub_test(self, literal=literal):
                response = json.loads(dispatcher._marshaled_dispatch(request))
                self.assertEqual(-32700, response["error"]["code"])
        self.assertFalse(called)

    def test_unencodable_result(self):
        """
        Tests that a result which can't be encoded gives a server error for
        its call only, the others of the batch being answered
        """
        value = object()
        try:
            jsonrpclib.jdumps(value)
        except Exception:
            pass
        else:
            self.skipTest("The JSON library encodes any object")

        dispatcher = SimpleJSONRPCDispatcher(
            config=jsonrpclib.config.Config(use_jsonclass=False)
        )
        dispatcher.register_function(lambda: value, "bad")
        dispatcher.register_function(lambda: "pong", "ping")
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2, "method": "bad"},
        ]
        response = json.loads(dispatcher._marshaled_dispatch(json.dumps(batch)))
        self.assertEqual("pong", response[0]["result"])
        self.assertEqual(-32603, response[1]["error"]["code"])
        self.assertEqual(2, response[1]["id"])

        # JSON-RPC 1.0 single call
        request = {"id": 0, "method": "bad", "params": []}
        response = json.loads(
            dispatcher._marshaled_dispatch(json.dumps(request))
        )
        self.assertEqual(-32603, response["error"]["code"])
        self.assertEqual(0, response["id"])
        self.assertNotIn("jsonrpc", response)

        # Nor an ID the JSON library refuses to encode (as ujson does for a
        # lone surrogate)
        jdumps = jsonrpclib.jdumps

        def refusing_jdumps(obj, encoding="utf-8"):
            text = jdumps(obj, encoding)
            if "refused" in text:
                raise ValueError("Refused")
            return text

        jsonrpclib.jdumps = refusing_jdumps
        try:
            response = json.loads(
                dispatcher._marshaled_dispatch(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": "refused", "method": "ping"}
                    )
                )
            )
        finally:
            jsonrpclib.jdumps = jdumps
        self.assertEqual(-32603, response["error"]["code"])
        self.assertIsNone(response["id"])


class NotificationPoolTests(unittest.TestCase):
    """
    Checks the thread pool used to handle the notifications
    """

    def setUp(self):
        """
        Tests initialization
        """
        self.dispatcher = SimpleJSONRPCDispatcher()
        self.pool = ThreadPool(2, logname="test-notifications")
        self.pool.start()

        self.called = threading.Event()
        self.calls = []

    def tearDown(self):
        """
        Post-test clean up
        """
        self.dispatcher.set_notification_pool(None)
        self.pool.stop()

    def notified(self, *args):
        """
        Method called by the notifications
        """
        self.calls.append(args)
        self.called.set()

    def test_notification_without_pool(self):
        """
        Tests that a notification is handled in the calling thread when no
        pool is set, and that nothing is answered
        """
        self.dispatcher.register_function(self.notified, "notified")

        answer = self.dispatcher._marshaled_dispatch(
            make_request("notified", [1], rpcid=None)
        )

        self.assertEqual("", answer)
        self.assertListEqual([(1,)], self.calls)

    def test_notification_pool_is_used(self):
        """
        Tests that a notification is given to the pool, and that the answer is
        sent without waiting for it
        """
        self.dispatcher.register_function(self.notified, "notified")
        self.dispatcher.set_notification_pool(self.pool)

        answer = self.dispatcher._marshaled_dispatch(
            make_request("notified", [42], rpcid=None)
        )

        # No answer for a notification
        self.assertEqual("", answer)

        # The call is made by the pool
        self.assertTrue(self.called.wait(5), "The notification was not handled")
        self.assertListEqual([(42,)], self.calls)

    def test_notification_pool_with_dispatch_method(self):
        """
        Tests that a notification is given to the pool even when a custom
        dispatch method is used
        """
        self.dispatcher.set_notification_pool(self.pool)

        def dispatch(method, params):
            self.calls.append((method, params))
            self.called.set()

        answer = self.dispatcher._marshaled_dispatch(
            make_request("notified", [42], rpcid=None), dispatch
        )

        self.assertEqual("", answer)
        self.assertTrue(self.called.wait(5), "The notification was not handled")
        self.assertListEqual([("notified", [42])], self.calls)

    def test_call_is_not_given_to_the_pool(self):
        """
        Tests that a request with an ID is handled synchronously, even when a
        notification pool is set
        """
        self.dispatcher.register_function(registered, "registered")
        self.dispatcher.set_notification_pool(self.pool)

        answer = json.loads(
            self.dispatcher._marshaled_dispatch(make_request("registered"))
        )

        self.assertEqual("registered", answer["result"])


if __name__ == "__main__":
    unittest.main()
