#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Re-exports the request dispatcher, defines a HTTP request handler, a HTTP
server and a CGI request handler.

:authors: Josh Marshall, Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 1.3.0

..

    Copyright 2026 Thomas Calmant

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        https://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
"""

# We use print() in the CGI request handler
from __future__ import print_function

# Standard library
import logging
import select
import socket
import sys
import threading
import time
import weakref

try:
    # Python 3
    # pylint: disable=F0401,E0611
    import xmlrpc.server as xmlrpcserver

    # Make sure the module is complete.
    # The "future" package under python2.7 provides an incomplete
    # variant of this package.
    SimpleXMLRPCDispatcher = xmlrpcserver.SimpleXMLRPCDispatcher
    SimpleXMLRPCRequestHandler = xmlrpcserver.SimpleXMLRPCRequestHandler
    resolve_dotted_attribute = xmlrpcserver.resolve_dotted_attribute  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long
    import socketserver
except (ImportError, AttributeError):
    # Python 2 or IronPython
    # pylint: disable=F0401,E0611
    import SimpleXMLRPCServer as xmlrpcserver  # type: ignore

    SimpleXMLRPCDispatcher = xmlrpcserver.SimpleXMLRPCDispatcher  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long
    SimpleXMLRPCRequestHandler = xmlrpcserver.SimpleXMLRPCRequestHandler  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long
    resolve_dotted_attribute = xmlrpcserver.resolve_dotted_attribute  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long
    import SocketServer as socketserver  # type: ignore

try:
    # Windows
    import fcntl
except ImportError:
    # Other systems
    # pylint: disable=C0103
    fcntl = None  # type: ignore

try:
    # Python with support for Unix socket
    _AF_UNIX = socket.AF_UNIX
except AttributeError:
    # Unix sockets are not supported, use a dummy value
    _AF_UNIX = -1  # type: ignore

# Local modules
import jsonrpclib.config
import jsonrpclib.threadpool
import jsonrpclib.utils as utils
from jsonrpclib.dispatcher import (  # noqa: F401
    MAX_ECHOED_REQUEST_SIZE,
    NoMulticallResult,
    SimpleJSONRPCDispatcher,
    _echoed_request,
    _server_error_fault,
    get_version,
    validate_request,
)
from jsonrpclib.protocol import Fault

# Python 2.7 has no monotonic clock
_clock = getattr(time, "monotonic", time.time)


def _readable(sock):
    """
    Tells if data is waiting on a socket, without blocking

    :param sock: A socket
    :return: True if a read wouldn't block
    """
    if hasattr(select, "poll"):
        # select() refuses the descriptors from 1024, common under a flood
        poller = select.poll()
        poller.register(sock, select.POLLIN)
        return bool(poller.poll(0))
    return bool(select.select([sock], [], [], 0)[0])


# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# Prepare the logger
_logger = logging.getLogger(__name__)

# Maximum size of a JSON-RPC request body, before and after decompression, in
# bytes (0 means unlimited). Read at each request, unless the request handler
# overrides it with its max_request_size attribute
MAX_REQUEST_SIZE = 10 * 1024 * 1024

# Maximum number of requests in a batch or calls in a system.multicall (0 means
# unlimited). Read at each request by SimpleJSONRPCDispatcher.
MAX_BATCH_SIZE = 1000

# ------------------------------------------------------------------------------


class SimpleJSONRPCRequestHandler(SimpleXMLRPCRequestHandler):
    """
    HTTP request handler.

    The server that receives the requests must have a json_config member,
    containing a JSONRPClib Config instance.

    Override ``max_request_size`` in a subclass to change the limit per
    server instance without affecting the module-level default.
    """

    # Maximum size of a request body, before and after decompression, in bytes
    # (0 means unlimited). Override in a subclass to adjust the limit for a
    # specific server; None uses the value of MAX_REQUEST_SIZE.
    max_request_size = None

    # Timeout of the socket operations, in seconds (None: no timeout): an
    # idle client must not hold the server
    timeout = 30

    # Maximum time to receive a request, TLS handshake, headers and body
    # included, in seconds (None: no limit): the socket timeout restarts at
    # each byte received, so a client sending one byte at a time would hold
    # the server. The call of the method is not included.
    request_timeout = 30

    # Media types accepted in the Content-Type of a request, besides the one of
    # the configuration (None accepts any). A web page can only send the
    # others after a CORS preflight request, which this handler refuses.
    allowed_content_types = (
        "application/json",
        "application/json-rpc",
        "application/jsonrequest",
    )

    # Values accepted in the Origin header of a request, which browsers send.
    # Empty: refuse every request from a web page. None: accept any.
    allowed_origins = ()

    # Values accepted in the Host header, port included, against DNS
    # rebinding (None: accept any; a single string is one value)
    allowed_hosts = None

    # Accept the requests compressed with gzip: no client of this library
    # sends them, and a small one can expand to the size limit, which costs
    # about 50 times its size in memory once parsed
    accept_gzip_requests = False

    # Timer of the request deadline, set by setup(): a subclass of 1.2.0 may
    # override setup() without calling this one
    _deadline = None

    # Set when the request deadline cut the connection
    _late = False

    # Maximum number of bytes read from the socket at once
    max_chunk_size = 10 * 1024 * 1024

    def setup(self):
        """
        Starts the deadline of the reception of the request
        """
        SimpleXMLRPCRequestHandler.setup(self)
        self._deadline = None
        # The wait in the queue of PooledJSONRPCServer counts: else queued
        # silent clients hold the workers one batch after the other
        accepted = getattr(self.server, "_accepted", {}).pop(self.request, None)
        if self.request_timeout:
            delay = self.request_timeout
            if accepted is not None:
                delay = max(0, accepted + delay - _clock())
                if not delay:
                    # Served only if its request is already waiting: a
                    # complete request queued behind slow calls is, while an
                    # idle connection would hold the worker for the timeout
                    waiting = bool(self.timeout) and _readable(self.connection)
                    _logger.warning(
                        "Request timeout expired in the queue for %r: %s",
                        self.client_address,
                        "socket timeout given" if waiting else "closed",
                    )
                    if waiting:
                        delay = self.timeout
                elif self.timeout:
                    delay = max(delay, self.timeout)
            self._deadline = threading.Timer(delay, self._close_late_request)
            self._deadline.daemon = True
            self._deadline.start()

    def _close_late_request(self):
        """
        Unblocks the reads of the handler: the request took too long to come
        """
        self._late = True
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except (OSError, socket.error):
            # Already closed
            pass

    def handle(self):
        """
        Handles the requests of the connection, without reporting a failed
        read of a connection cut by the request deadline
        """
        try:
            SimpleXMLRPCRequestHandler.handle(self)
        except (OSError, socket.error):
            if not self._late:
                raise
            # A TLS socket fails to read once shut down: not a server error
            self.log_error("Request timed out")

    def _cancel_deadline(self):
        """
        Stops the deadline: the request has been received
        """
        if self._deadline is not None:
            self._deadline.cancel()
            self._deadline = None

    def finish(self):
        """
        Cancels the deadline of a request answered before it
        """
        self._cancel_deadline()
        SimpleXMLRPCRequestHandler.finish(self)

    def _send_fault_response(self, status, message, config):
        """
        Sends a JSON-RPC error as the body of an HTTP error response and closes
        the connection.

        Used for the errors detected before reading the request body: the body
        stays unread, so the connection can't be reused.

        :param status: HTTP status code
        :param message: Description of the error, sent to the client
        :param config: A JSONRPClib Config instance
        """
        # The message is ours: no header value of the peer reaches the logs
        _logger.warning(
            "Refused a request from %s: %d %s",
            self.client_address[0],
            status,
            message,
        )
        fault = Fault(-32600, message, config=config)
        response = utils.to_bytes(fault.response())

        self.send_response(status)
        self.send_header("Content-type", config.content_type)
        self.send_header("Content-length", str(len(response)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(response)

        # Python 2 doesn't look at the Connection header we just sent
        self.close_connection = True

    def do_POST(self):
        """
        Handles POST requests
        """
        if not self.is_rpc_path_valid():
            self.report_404()
            return

        # Retrieve the configuration
        config = getattr(self.server, "json_config", jsonrpclib.config.DEFAULT)

        # Refuse the requests a web page can send without the consent of the
        # server, before reading them
        origin = self.headers.get("origin", None)
        allowed_origins = utils.allowed_values(self.allowed_origins)
        if (
            origin is not None
            and allowed_origins is not None
            and origin not in allowed_origins
        ):
            self._send_fault_response(403, "Origin not allowed.", config)
            return

        allowed_hosts = utils.allowed_values(self.allowed_hosts)
        if allowed_hosts is not None:
            try:
                hosts = self.headers.get_all("host", ())
            except AttributeError:
                # Python 2.7: rfc822.Message
                hosts = self.headers.getheaders("host")
            # Several Host fields can't be checked (RFC 9112, 3.2). Host names
            # are case-insensitive (RFC 9110, 4.2.3)
            if len(hosts) != 1 or hosts[0].lower() not in [
                host.lower() for host in allowed_hosts
            ]:
                self._send_fault_response(403, "Host not allowed.", config)
                return

        allowed_content_types = utils.allowed_values(self.allowed_content_types)
        if allowed_content_types is not None:
            content_type = self.headers.get("content-type", "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type not in allowed_content_types and (
                media_type != config.content_type.lower()
            ):
                self._send_fault_response(
                    415, "Unsupported Content-Type.", config
                )
                return

        encoding = self.headers.get("content-encoding", "identity").lower()
        if encoding == "gzip" and not self.accept_gzip_requests:
            self._send_fault_response(
                415, "Compressed requests not accepted.", config
            )
            return

        # Check the framing of the request before reading anything from it.
        # Note that the body of a request without a Content-Length can't be
        # read: the underlying handler doesn't support chunked bodies.
        raw_length = self.headers.get("content-length", None)
        if raw_length is None:
            self._send_fault_response(
                411, "Content-Length header is required.", config
            )
            return

        try:
            size_remaining = int(raw_length)
            if size_remaining < 0:
                raise ValueError("Negative Content-Length")
        except ValueError:
            self._send_fault_response(
                400, "Invalid Content-Length header.", config
            )
            return

        # Refuse requests exceeding the size limit before reading the body
        max_request_size = self.max_request_size
        if max_request_size is None:
            max_request_size = MAX_REQUEST_SIZE
        if max_request_size and size_remaining > max_request_size:
            self._send_fault_response(413, "Request too large.", config)
            return

        try:
            # Read the request body.
            # The chunks are kept as bytes and joined before being decoded: a
            # chunk can end in the middle of a multi-byte character, and the
            # content encoding (gzip, ...) applies to the whole body.
            chunks = []
            while size_remaining:
                chunk_size = min(size_remaining, self.max_chunk_size)
                raw_chunk = self.rfile.read(chunk_size)
                if not raw_chunk:
                    break
                chunks.append(raw_chunk)
                size_remaining -= len(raw_chunk)
            if size_remaining:
                # Client gone, or deadline passed: nothing to answer to
                self.close_connection = True
                return
            self._cancel_deadline()
            raw_data = b"".join(chunks)

            try:
                # Undo the content encoding (works on bytes)
                raw_data = self.decode_request_content(raw_data)
                if raw_data is None:
                    # Unknown encoding, response has been sent
                    return
            except AttributeError:
                # Available since Python 2.7
                pass

            if max_request_size and len(raw_data) > max_request_size:
                # A small compressed body can expand beyond the limit
                self._send_fault_response(413, "Request too large.", config)
                return

            try:
                # The body is complete and decoded: read it as text
                data = utils.from_bytes(raw_data)
                if bytes is str:
                    # Python 2 keeps the bytes: check them as Python 3 does
                    data.decode("utf-8")
            except UnicodeDecodeError:
                # Sent by the peer: not a server error
                response = Fault(
                    -32700, "Request is not UTF-8 text.", config=config
                ).response()
            else:
                # The private name: the server may be any
                # SimpleXMLRPCDispatcher (MultiPathXMLRPCServer giving the
                # request to a JSON-RPC dispatcher per path)
                response = self.server._marshaled_dispatch(
                    data, getattr(self, "_dispatch", None), self.path
                )

            # No exception: send a 200 OK
            self.send_response(200)
        except socket.timeout:
            # The client stopped sending its request: not a server error
            self.log_error("Request timed out")
            self.close_connection = True
            return
        except Exception:
            # Exception: send 500 Server Error.
            # KeyboardInterrupt and SystemExit are let through, so that they
            # reach the server loop and stop it
            self.send_response(500)
            fault = _server_error_fault(config, "handling the POST request")
            response = fault.response()

        if response is None:
            # Avoid to send None
            response = ""

        # Convert the response to the valid string format
        response = utils.to_bytes(response)

        # Send it
        self.send_header("Content-type", config.content_type)
        self.send_header("Content-length", str(len(response)))
        self.end_headers()
        if response:
            self.wfile.write(response)


# ------------------------------------------------------------------------------


class SimpleJSONRPCServer(socketserver.TCPServer, SimpleJSONRPCDispatcher):
    """
    JSON-RPC server (and dispatcher)
    """

    # This simplifies server restart after error
    allow_reuse_address = True

    # pylint: disable=C0103
    def __init__(
        self,
        addr,
        requestHandler=SimpleJSONRPCRequestHandler,
        logRequests=True,
        encoding=None,
        bind_and_activate=True,
        address_family=socket.AF_INET,
        config=jsonrpclib.config.DEFAULT,
    ):
        """
        Sets up the server and the dispatcher

        :param addr: The server listening address
        :param requestHandler: Custom request handler
        :param logRequests: Flag to(de)activate requests logging
        :param encoding: The dispatcher request encoding
        :param bind_and_activate: If True, starts the server immediately
        :param address_family: The server listening address family
        :param config: A JSONRPClib Config instance
        """
        # Set up the dispatcher fields
        SimpleJSONRPCDispatcher.__init__(self, encoding, config)

        # Flag to ease handling of Unix socket mode
        unix_socket = address_family == _AF_UNIX

        # Disable the reuse address flag when in Unix socket mode, or an
        # exception will raise when binding the socket
        self.allow_reuse_address = self.allow_reuse_address and not unix_socket

        # Prepare the server configuration
        self.address_family = address_family
        self.json_config = config

        # logRequests is used by SimpleXMLRPCRequestHandler
        # This must be disabled in Unix socket mode (or an exception will raise
        # at each connection)
        self.logRequests = logRequests and not unix_socket

        # Work on the request handler
        class RequestHandlerWrapper(requestHandler, object):
            """
            Wraps the request handle to have access to the configuration
            """

            def __init__(self, *args, **kwargs):
                """
                Constructs the wrapper after having stored the configuration
                """
                self.config = config

                if unix_socket:
                    # Disable TCP features over Unix socket, or an
                    # "invalid argument" error will raise
                    self.disable_nagle_algorithm = False

                super(RequestHandlerWrapper, self).__init__(*args, **kwargs)

        # Set up the server
        socketserver.TCPServer.__init__(
            self, addr, RequestHandlerWrapper, bind_and_activate
        )

        # Windows-specific
        if fcntl is not None and hasattr(fcntl, "FD_CLOEXEC"):
            flags = fcntl.fcntl(self.fileno(), fcntl.F_GETFD)
            flags |= fcntl.FD_CLOEXEC
            fcntl.fcntl(self.fileno(), fcntl.F_SETFD, flags)


# ------------------------------------------------------------------------------


class PooledJSONRPCServer(socketserver.ThreadingMixIn, SimpleJSONRPCServer):
    """
    JSON-RPC server based on a thread pool
    """

    def __init__(
        self,
        addr,
        requestHandler=SimpleJSONRPCRequestHandler,
        logRequests=True,
        encoding=None,
        bind_and_activate=True,
        address_family=socket.AF_INET,
        config=jsonrpclib.config.DEFAULT,
        thread_pool=None,
    ):
        """
        Sets up the server and the dispatcher

        :param addr: The server listening address
        :param requestHandler: Custom request handler
        :param logRequests: Flag to(de)activate requests logging
        :param encoding: The dispatcher request encoding
        :param bind_and_activate: If True, starts the server immediately
        :param address_family: The server listening address family
        :param config: A JSONRPClib Config instance
        :param thread_pool: A ThreadPool object. The pool must be started.
        """
        # Normalize the thread pool
        if thread_pool is None:
            # Start a thread pool with  30 threads max, 0 thread min
            thread_pool = jsonrpclib.threadpool.ThreadPool(
                30, 0, logname="PooledJSONRPCServer"
            )
            thread_pool.start()

        # Store the thread pool
        self.__request_pool = thread_pool

        # Acceptance time of the queued requests, read by the handler. Weak
        # keys: a request refused by a full queue, or given to a handler
        # without our setup(), never pops its entry.
        self._accepted = weakref.WeakKeyDictionary()

        # Prepare the server
        SimpleJSONRPCServer.__init__(
            self,
            addr,
            requestHandler,
            logRequests,
            encoding,
            bind_and_activate,
            address_family,
            config,
        )

    def process_request(self, request, client_address):
        """
        Handle a client request: queue it in the thread pool
        """
        self._accepted[request] = _clock()
        self.__request_pool.enqueue(
            self.process_request_thread, request, client_address
        )

    def server_close(self):
        """
        Clean up the server
        """
        SimpleJSONRPCServer.shutdown(self)
        SimpleJSONRPCServer.server_close(self)
        self.__request_pool.stop()


# ------------------------------------------------------------------------------

if sys.version_info < (3, 15):
    CGIXMLRPCRequestHandler = xmlrpcserver.CGIXMLRPCRequestHandler

    class CGIJSONRPCRequestHandler(
        SimpleJSONRPCDispatcher, CGIXMLRPCRequestHandler
    ):
        """
        JSON-RPC CGI handler (and dispatcher)
        """

        def __init__(self, encoding="UTF-8", config=jsonrpclib.config.DEFAULT):
            """
            Sets up the dispatcher

            :param encoding: Dispatcher encoding
            :param config: A JSONRPClib Config instance
            """
            SimpleJSONRPCDispatcher.__init__(self, encoding, config)
            CGIXMLRPCRequestHandler.__init__(self, encoding=encoding)

        def handle_jsonrpc(self, request_text):
            """
            Handle a JSON-RPC request
            """
            try:
                writer = sys.stdout.buffer
            except AttributeError:
                writer = sys.stdout

            response = self.marshaled_dispatch(request_text)
            response = response.encode(self.encoding)
            print("Content-Type:", self.json_config.content_type)
            print("Content-Length:", len(response))
            print()
            sys.stdout.flush()
            writer.write(response)
            writer.flush()

        # XML-RPC alias
        handle_xmlrpc = handle_jsonrpc
