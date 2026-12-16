#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests the pooled server

:license: Apache License 2.0
"""

# Standard library
import json
import logging
import os
import random
import select
import socket
import threading
import time
import unittest

# JSON-RPC library
from jsonrpclib import ServerProxy
from jsonrpclib.SimpleJSONRPCServer import (
    PooledJSONRPCServer,
    SimpleJSONRPCRequestHandler,
    SimpleXMLRPCRequestHandler,
    _readable,
)
from jsonrpclib.threadpool import ThreadPool

# ------------------------------------------------------------------------------


def add(a, b):
    """Basic addition"""
    return a + b


def sleep(t):
    start = time.time()
    while time.time() - start < t:
        time.sleep(0.1)


class Meeting(object):
    """
    Counts the calls running at the same time: a call waits for the others,
    so that a check of the concurrency doesn't depend on the load of the host
    """

    def __init__(self):
        self.__condition = threading.Condition()
        self.__active = 0
        self.peak = 0

    def meet(self, count, timeout):
        """
        Waits until count calls run at the same time, or for timeout seconds

        :param count: Number of calls to wait for
        :param timeout: Maximum wait, in seconds
        """
        deadline = time.time() + timeout
        with self.__condition:
            self.__active += 1
            self.peak = max(self.peak, self.__active)
            self.__condition.notify_all()
            # On the peak, not the active calls: the first ones leaving
            # mustn't keep the others waiting
            while self.peak < count and time.time() < deadline:
                self.__condition.wait(deadline - time.time())
            self.__active -= 1


class PooledServerTests(unittest.TestCase):
    """
    These tests verify that the pooled server works correctly
    """

    def test_default_pool(self, pool=None, concurrent=5):
        """
        Tests the given or the default pool

        :param pool: Thread pool to use
        :param concurrent: Number of calls the pool must run at the same time
        """
        host_address = socket.gethostbyname("localhost")

        # Setup server
        meeting = Meeting()
        server = PooledJSONRPCServer((host_address, 0), thread_pool=pool)
        server.register_function(add)
        server.register_function(meeting.meet, "meet")

        # Serve in a thread
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()

        try:
            # Find its port
            port = server.socket.getsockname()[1]

            # Make the client
            target_url = "http://{0}:{1}".format(host_address, port)
            client = ServerProxy(target_url)

            # Check calls
            for _ in range(5):
                rand1, rand2 = random.random(), random.random()
                result = client.add(rand1, rand2)
                self.assertEqual(result, rand1 + rand2)

            # Five calls from different clients: they meet if the pool runs
            # them at the same time. The wait only expires when they can't
            # (a short one for a sequential pool).
            timeout = 30 if concurrent > 1 else 0.2
            # Not a method of the proxy as target: Python 2.7 tests its truth,
            # which is a remote call
            clients = [
                threading.Thread(
                    target=lambda proxy: proxy.meet(5, timeout),
                    args=(ServerProxy(target_url),),
                )
                for _ in range(5)
            ]
            for client_thread in clients:
                client_thread.start()

            for client_thread in clients:
                client_thread.join()
            self.assertEqual(meeting.peak, concurrent)
        finally:
            # Close server
            server.shutdown()
            server.server_close()
            thread.join()

    def test_custom_pool(self):
        """
        Tests the ability to have a custom pool
        """
        # Setup the pool
        pool = ThreadPool(5)
        pool.start()
        try:
            self.test_default_pool(pool)
        finally:
            pool.stop()

    def test_sequencial(self):
        """
        Tests the behaviour with a single-thread pool
        """
        pool = ThreadPool(1, 1)
        pool.start()
        try:
            self.test_default_pool(pool, 1)
        finally:
            pool.stop()

    def test_accepted_released(self):
        """
        Tests that a request served by a handler without the setup() of
        SimpleJSONRPCRequestHandler leaves no acceptance time behind
        """

        class _OwnSetupHandler(SimpleJSONRPCRequestHandler):
            def setup(self):
                # Skips the setup() of its parent
                SimpleXMLRPCRequestHandler.setup(self)
                self._deadline = None

        server = PooledJSONRPCServer(
            ("127.0.0.1", 0), _OwnSetupHandler, logRequests=False
        )
        server.register_function(add)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        try:
            port = server.socket.getsockname()[1]
            client = ServerProxy("http://127.0.0.1:{0}".format(port))
            for _ in range(5):
                self.assertEqual(3, client.add(1, 2))
            # The worker drops the socket just after answering
            deadline = time.time() + 2
            while len(server._accepted) and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(0, len(server._accepted))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_readable_high_descriptor(self):
        """
        Tests the check of a waiting request on a descriptor from 1024, which
        select() refuses: common under a flood of connections
        """
        try:
            import resource
        except ImportError:
            self.skipTest("No resource module")
        if not hasattr(select, "poll"):
            self.skipTest("select() only")

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY and hard < 1200:
            self.skipTest("Descriptor limit too low")
        if soft != resource.RLIM_INFINITY and soft < 1200:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1200, hard))
        read_fd, write_fd = os.pipe()
        fillers = [read_fd, write_fd]
        pairs = []
        try:
            while len(fillers) < 1100:
                fillers.append(os.dup(read_fd))
            for data in (b"x", None):
                pair = socket.socketpair()
                pairs.extend(pair)
                self.assertGreaterEqual(pair[0].fileno(), 1024)
                if data:
                    pair[1].sendall(data)
                self.assertEqual(bool(data), _readable(pair[0]))
        finally:
            for sock in pairs:
                sock.close()
            for fd in fillers:
                os.close(fd)
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_queued_deadline(self):
        """
        Tests that a complete request queued past its deadline is answered:
        the connection gets the socket timeout, unlike an idle one
        """

        class _ShortDeadlineHandler(SimpleJSONRPCRequestHandler):
            timeout = 2
            request_timeout = 1

        pool = ThreadPool(1, 1)
        pool.start()
        server = PooledJSONRPCServer(
            ("127.0.0.1", 0),
            _ShortDeadlineHandler,
            logRequests=False,
            thread_pool=pool,
        )
        server.register_function(add)
        server.register_function(sleep)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        port = server.socket.getsockname()[1]
        url = "http://127.0.0.1:{0}".format(port)
        # assertLogs doesn't exist on Python 2.7
        records = []
        log_handler = logging.Handler()
        log_handler.emit = records.append
        logger = logging.getLogger("jsonrpclib.SimpleJSONRPCServer")
        logger.addHandler(log_handler)
        # Holds the only worker past the deadline of the next request
        # Python 2 tests the truth of the target: not a proxy method
        slow = threading.Thread(target=lambda: ServerProxy(url).sleep(2))
        slow.start()
        try:
            # Margin for the slow call to hold the worker first
            time.sleep(0.5)
            start = time.time()
            idle = socket.create_connection(("127.0.0.1", port))
            time.sleep(0.1)
            # The transport of ServerProxy would retry a dropped connection
            body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "add", "params": [1, 2]}
            ).encode()
            sock = socket.create_connection(("127.0.0.1", port))
            sock.sendall(
                b"POST / HTTP/1.0\r\nContent-Type: application/json\r\n"
                + "Content-Length: {0}\r\n\r\n".format(len(body)).encode()
                + body
            )
            answer = b""
            chunk = sock.recv(4096)
            while chunk:
                answer += chunk
                chunk = sock.recv(4096)
            sock.close()
            answer = answer.split(b"\r\n\r\n", 1)[1].decode()
            self.assertEqual(3, json.loads(answer)["result"])
            # The idle connection, queued first, was closed without holding
            # the worker for its socket timeout
            self.assertLess(time.time() - start, 2.5)
            idle.settimeout(5)
            self.assertEqual(b"", idle.recv(1))
            idle.close()
            self.assertEqual(0, len(server._accepted))
            self.assertTrue(
                [r for r in records if "in the queue" in r.getMessage()]
            )
        finally:
            slow.join()
            logger.removeHandler(log_handler)
            server.shutdown()
            server.server_close()
            thread.join()
            pool.stop()
