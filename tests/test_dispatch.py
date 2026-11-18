#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests the dispatch hooks of SimpleJSONRPCDispatcher.

Both are public behaviours no other test covers: the custom dispatch method,
which replaces the resolution of the method names entirely (this is what Pelix
remote services rely on), and the notification thread pool.

:license: Apache License 2.0
"""

# Standard library
import json
import threading
import unittest

# JSON-RPC library
import jsonrpclib
import jsonrpclib.config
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


# ------------------------------------------------------------------------------


class RequestLimitsTests(unittest.TestCase):
    """
    Checks the requests refused by the dispatcher
    """

    def test_batch_size_limit(self):
        """
        Tests that a batch larger than MAX_BATCH_SIZE is refused as a whole,
        unless the limit is 0
        """
        import jsonrpclib.dispatcher as dispatcher_module

        dispatcher = SimpleJSONRPCDispatcher()
        dispatcher.register_function(lambda: "pong", "ping")
        dispatcher.register_multicall_functions()
        limit = dispatcher_module.MAX_BATCH_SIZE
        for size, max_size, accepted in (
            (10, limit, True),
            (limit + 1, limit, False),
            (limit + 1, 0, True),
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
                    self, size=size, limit=max_size, batch=request is batch
                ):
                    dispatcher_module.MAX_BATCH_SIZE = max_size
                    try:
                        response = json.loads(
                            dispatcher._marshaled_dispatch(json.dumps(request))
                        )
                    finally:
                        dispatcher_module.MAX_BATCH_SIZE = limit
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


# ------------------------------------------------------------------------------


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
