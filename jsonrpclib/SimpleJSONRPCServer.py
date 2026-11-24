#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Defines a request dispatcher, a HTTP request handler, a HTTP server and a
CGI request handler.

:authors: Josh Marshall, Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 1.2.1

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
import traceback
import uuid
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
import jsonrpclib.jsonclass
import jsonrpclib.threadpool
import jsonrpclib.utils as utils
from jsonrpclib import Fault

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
__version_info__ = (1, 2, 1)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# Prepare the logger
_logger = logging.getLogger(__name__)

# Maximum size of a JSON-RPC request body, before and after decompression, in
# bytes (0 means unlimited). Read at each request, unless the request handler
# overrides it with its max_request_size attribute
MAX_REQUEST_SIZE = 10 * 1024 * 1024

# Maximum number of requests in a batch, or of calls in a system.multicall
# (0 means unlimited)
MAX_BATCH_SIZE = 1000

# Maximum number of characters of a request quoted back in an error message
MAX_ECHOED_REQUEST_SIZE = 256

# ------------------------------------------------------------------------------


def _is_json_value(value):
    """
    Tells if a value only holds JSON types, which can be sent back as is

    :param value: A loaded value
    :return: True if it only holds JSON types
    """
    # Iterative: the value can be nested as deep as the parser allows
    pending = [value]
    while pending:
        value = pending.pop()
        if isinstance(value, (utils.ListType, utils.TupleType)):
            pending.extend(value)
        elif isinstance(value, utils.DictType):
            if not all(isinstance(key, utils.STRING_TYPES) for key in value):
                return False
            pending.extend(value.values())
        elif value is not None and not isinstance(
            value, utils.STRING_TYPES + utils.NUMERIC_TYPES
        ):
            return False
    return True


def get_version(request):
    """
    Computes the JSON-RPC version

    :param request: A request dictionary
    :return: The JSON-RPC version or None
    """
    if "jsonrpc" in request:
        return 2.0
    elif "id" in request:
        return 1.0

    return None


def _echoed_request(content):
    """
    Prepares the representation of a request to quote back in an error message.

    The content of a request is chosen by its sender and its size is not
    bounded by default: only its beginning is quoted, both in the error sent
    back and in the logs.

    :param content: The raw request, or the parsed request dictionary
    :return: A string of at most MAX_ECHOED_REQUEST_SIZE characters, plus the
             indication of what was left out
    """
    if not isinstance(content, utils.STRING_TYPES):
        try:
            content = "{0}".format(content)
        except RuntimeError:
            # RecursionError (RuntimeError on Python 2.7): nested by the peer
            # beyond the stack
            content = "(too deeply nested)"

    if len(content) <= MAX_ECHOED_REQUEST_SIZE:
        return content

    # The % operator, here and in the messages quoting the peer: unlike
    # str.format(), it accepts a non-ASCII unicode argument on Python 2.7
    return "%s... (%d characters)" % (
        content[:MAX_ECHOED_REQUEST_SIZE],
        len(content),
    )


def _server_error_fault(config, context):
    """
    Prepares the Fault describing an unexpected server-side error and logs the
    details of that error.

    The peer only gets a reference to the error: the exception, its message and
    the source lines are internal details, which stay in the logs unless the
    configuration explicitly allows sending them.

    This method must be called from an exception handler.

    :param config: A JSONRPClib Config instance
    :param context: Description of what the server was doing, for the logs
    :return: A Fault object describing an internal error
    """
    # Reference shared by the response and the log entry, to let the
    # administrator find the details of an error reported by a caller
    error_ref = uuid.uuid4().hex[:8]

    if config.send_exception_details:
        # Explicitly allowed: describe the exception to the peer
        err_lines = traceback.format_exception(*sys.exc_info())
        message = "Server error (ref: {0}): {1} | {2}".format(
            error_ref,
            err_lines[-2].splitlines()[0].strip(),
            err_lines[-1].strip(),
        )
    else:
        message = "Server error (ref: {0})".format(error_ref)

    _logger.exception(
        "Server-side error while %s [ref: %s]", context, error_ref
    )
    return Fault(-32603, message, config=config)


def validate_request(request, json_config):
    """
    Validates the format of a request dictionary

    :param request: A request dictionary
    :param json_config: A JSONRPClib Config instance
    :return: True if the dictionary is valid, else a Fault object
    """
    if not isinstance(request, utils.DictType):
        # Invalid request type
        fault = Fault(
            -32600,
            "Request must be a dict, not {0}".format(type(request).__name__),
            config=json_config,
        )
        _logger.warning("Invalid request content: %r", fault.faultString)
        return fault

    # Get the request ID
    rpcid = request.get("id", None)
    if not _is_json_value(rpcid):
        # Turned into an object by the class translation: it can't be sent
        # back, the response would fail after the call
        fault = Fault(
            -32600,
            "Request ID must be a JSON value.",
            config=json_config,
        )
        _logger.warning("Invalid request ID type: %s", type(rpcid).__name__)
        return fault

    # Check request version
    version = get_version(request)
    if not version:
        fault = Fault(
            -32600,
            "Request {0} invalid.".format(_echoed_request(request)),
            rpcid=rpcid,
            config=json_config,
        )
        # Not the request itself: it may hold secrets (passwords, tokens)
        _logger.warning("No version in request")
        return fault

    # Default parameters: empty list
    request.setdefault("params", [])

    # Check parameters
    method = request.get("method", None)
    params = request.get("params")
    param_types = (utils.ListType, utils.DictType, utils.TupleType)

    if (
        not method
        or not isinstance(method, utils.STRING_TYPES)
        or not isinstance(params, param_types)
    ):
        # Invalid type of method name or parameters
        fault = Fault(
            -32600,
            "Invalid request parameters or method.",
            rpcid=rpcid,
            config=json_config,
        )
        _logger.warning("Invalid request content: %r", fault.faultString)
        return fault

    # Valid request
    return True


# ------------------------------------------------------------------------------


class NoMulticallResult(Exception):
    """
    No result in multicall
    """


class SimpleJSONRPCDispatcher(SimpleXMLRPCDispatcher, object):
    """
    Mix-in class that dispatches JSON-RPC requests.

    This class is used to register JSON-RPC method handlers
    and then to dispatch them. This class doesn't need to be
    instanced directly when used by SimpleJSONRPCServer.
    """

    def __init__(self, encoding=None, config=jsonrpclib.config.DEFAULT):
        """
        Sets up the dispatcher with the given encoding.
        None values are allowed.
        """
        SimpleXMLRPCDispatcher.__init__(
            self, allow_none=True, encoding=encoding or "UTF-8"
        )
        self.json_config = config

        # Notification thread pool
        self.__notification_pool = None

    def set_notification_pool(self, thread_pool):
        """
        Sets the thread pool to use to handle notifications
        """
        self.__notification_pool = thread_pool

    def _unmarshaled_dispatch(self, request, dispatch_method=None):
        """
        Loads the request dictionary (unmarshaled), calls the method(s)
        accordingly and returns a JSON-RPC dictionary (not marshaled)

        :param request: JSON-RPC request dictionary (or list of)
        :param dispatch_method: Custom dispatch method (for method resolution)
        :return: A JSON-RPC dictionary (or an array of) or None if the request
                 was a notification
        :raise NoMulticallResult: No result in batch
        """
        if not request:
            # Invalid request dictionary
            fault = Fault(
                -32600,
                "Request invalid -- no request data.",
                config=self.json_config,
            )
            _logger.warning("Invalid request: %r", fault.faultString)
            return fault.dump()

        if isinstance(request, utils.ListType):
            # This SHOULD be a batch, by spec
            if MAX_BATCH_SIZE and len(request) > MAX_BATCH_SIZE:
                fault = Fault(
                    -32600,
                    "Batch of more than {0} requests.".format(MAX_BATCH_SIZE),
                    config=self.json_config,
                )
                _logger.warning("Batch too large: %d requests", len(request))
                return fault.dump()

            responses = []
            for req_entry in request:
                # Validate the request
                result = validate_request(req_entry, self.json_config)
                if isinstance(result, Fault):
                    responses.append(result.dump())
                    continue

                if req_entry["method"] == "system.multicall":
                    # Each level is bounded by MAX_BATCH_SIZE: nested, they
                    # would multiply the calls of the request. Not run, and
                    # not answered if it is a notification.
                    if req_entry.get("id") in (None, ""):
                        continue
                    responses.append(
                        Fault(
                            -32600,
                            "system.multicall can't be in a batch.",
                            rpcid=req_entry.get("id"),
                            config=self.json_config,
                        ).dump()
                    )
                    continue

                # Call the method
                resp_entry = self._marshaled_single_dispatch(
                    req_entry, dispatch_method
                )

                # Store its result
                if isinstance(resp_entry, Fault):
                    # pylint: disable=E1103
                    responses.append(resp_entry.dump())
                elif resp_entry is not None:
                    responses.append(resp_entry)

            if not responses:
                # No non-None result
                _logger.error("No result in Multicall")
                raise NoMulticallResult("No result")

            return responses

        else:
            # Single call
            result = validate_request(request, self.json_config)
            if isinstance(result, Fault):
                return result.dump()

            # Call the method
            response = self._marshaled_single_dispatch(request, dispatch_method)
            if isinstance(response, Fault):
                # pylint: disable=E1103
                return response.dump()

            return response

    def _marshaled_dispatch(self, data, dispatch_method=None, path=None):
        """
        Parses the request data (marshaled), calls method(s) and returns a
        JSON string (marshaled)

        :param data: A JSON request string
        :param dispatch_method: Custom dispatch method (for method resolution)
        :param path: Unused parameter, to keep compatibility with xmlrpclib
        :return: A JSON-RPC response string (marshaled)
        """
        # Parse the request
        try:
            request = jsonrpclib.loads(data, self.json_config)
        except Exception as ex:
            # Parsing/loading error. Only the messages of the class translation
            # are quoted, unless explicitly allowed: a constructor of a
            # registered class may describe the server. The message may quote
            # the request: bounded.
            detail = _echoed_request(str(ex))
            fault = Fault(
                -32700,
                "Request %s invalid. (%s%s)"
                % (
                    _echoed_request(data),
                    type(ex).__name__,
                    (
                        ":" + detail
                        if isinstance(ex, jsonrpclib.jsonclass.TranslationError)
                        or self.json_config.send_exception_details
                        else ""
                    ),
                ),
                config=self.json_config,
            )
            # Not the request itself, quoted to the peer: it may hold secrets
            _logger.warning(
                "Error parsing request: %s (%r)", type(ex).__name__, detail
            )
            return fault.response()

        # Get the response dictionary
        try:
            response = self._unmarshaled_dispatch(request, dispatch_method)
            if response is None:
                # No result (notification)
                return ""
        except NoMulticallResult:
            # Return an empty string (jsonrpclib internal behaviour)
            return ""

        # Compute the string representation of the dictionary/list
        try:
            return jsonrpclib.jdumps(response, self.encoding)
        except Exception:
            # The calls ran: answer each one, the entries which can't be
            # encoded with a server error
            if isinstance(response, utils.ListType):
                response = [self._encodable(entry) for entry in response]
            else:
                response = self._encodable(response)
            return jsonrpclib.jdumps(response, self.encoding)

    def _encodable(self, entry):
        """
        Returns the given response dictionary, or a server error if it can't
        be encoded

        :param entry: A JSON-RPC response dictionary
        :return: A JSON-RPC response dictionary which can be encoded
        """
        try:
            jsonrpclib.jdumps(entry, self.encoding)
            return entry
        except Exception:
            fault = _server_error_fault(self.json_config, "encoding the result")
            fault.rpcid = entry.get("id")
            try:
                jsonrpclib.jdumps(fault.rpcid, self.encoding)
            except Exception:
                # The ID itself can't be encoded (refused by the JSON library)
                fault.rpcid = None
            return fault.dump(version=2.0 if "jsonrpc" in entry else 1.0)

    def _marshaled_single_dispatch(self, request, dispatch_method=None):
        """
        Dispatches a single method call

        :param request: A validated request dictionary
        :param dispatch_method: Custom dispatch method (for method resolution)
        :return: A JSON-RPC response dictionary, or None if it was a
                 notification request
        """
        method = request.get("method")
        params = request.get("params")

        # Prepare a request-specific configuration
        if "jsonrpc" not in request and self.json_config.version >= 2:
            # JSON-RPC 1.0 request on a JSON-RPC 2.0
            # => compatibility needed
            config = self.json_config.copy()
            config.version = 1.0
        else:
            # Keep server configuration as is
            config = self.json_config

        # Test if this is a notification request
        is_notification = "id" not in request or request["id"] in (None, "")
        if is_notification and self.__notification_pool is not None:
            # Use the thread pool for notifications
            if dispatch_method is not None:
                self.__notification_pool.enqueue(
                    dispatch_method, method, params
                )
            else:
                self.__notification_pool.enqueue(
                    self._dispatch, method, params, config
                )

            # Return immediately
            return None
        else:
            # Synchronous call
            try:
                # Call the method
                if dispatch_method is not None:
                    response = dispatch_method(method, params)
                else:
                    response = self._dispatch(method, params, config)
            except Exception:
                # Return a fault
                fault = _server_error_fault(
                    config,
                    "calling method {0!r}".format(_echoed_request(method)),
                )
                return fault.dump()

            if is_notification:
                # It's a notification, no result needed
                # Do not use 'not id' as it might be the integer 0
                return None

        # Prepare a JSON-RPC dictionary
        try:
            return jsonrpclib.dump(
                response, rpcid=request["id"], is_response=True, config=config
            )
        except Exception:
            # JSON conversion exception
            fault = _server_error_fault(config, "preparing the JSON-RPC result")
            return fault.dump()

    def system_multicall(self, call_list):
        """
        Calls the methods of the list, bounded as a batch (see
        SimpleXMLRPCDispatcher.system_multicall)
        """
        config = self.json_config
        if MAX_BATCH_SIZE and len(call_list) > MAX_BATCH_SIZE:
            return Fault(
                -32600,
                "Multicall of more than {0} calls.".format(MAX_BATCH_SIZE),
                config=config,
            )

        # Not the one of SimpleXMLRPCDispatcher: it quotes the text of any
        # exception to the peer, which may describe the server
        results = []
        for call in call_list:
            method = call["methodName"]
            params = call["params"]
            if method == "system.multicall":
                # Bounded by MAX_BATCH_SIZE at each level: no nesting
                results.append(
                    {
                        "faultCode": -32600,
                        "faultString": "system.multicall can't be nested.",
                    }
                )
                continue

            try:
                result = self._dispatch(method, params)
            except xmlrpcserver.Fault as fault:
                # Raised on purpose by the _dispatch of an instance (a function
                # gets it caught by _dispatch): given as is, as in 1.2
                result = fault
            except Exception:
                result = _server_error_fault(
                    config,
                    "calling method {0!r}".format(_echoed_request(method)),
                )

            if isinstance(result, (Fault, xmlrpcserver.Fault)):
                # A failing call is a fault dictionary, as in XML-RPC: a
                # Fault object can't be loaded by the client
                results.append(
                    {
                        "faultCode": result.faultCode,
                        "faultString": result.faultString,
                    }
                )
            else:
                results.append([result])
        return results

    def _dispatch(self, method, params, config=None):
        """
        Default method resolver and caller

        :param method: Name of the method to call
        :param params: List of arguments to give to the method
        :param config: Request-specific configuration
        :return: The result of the method
        """
        config = config or self.json_config

        func = None
        try:
            # Look into registered methods
            func = self.funcs[method]
        except KeyError:
            if self.instance is not None:
                # Try with the registered instance
                # Call a custom dispatcher outside of its lookup: an
                # AttributeError it raises must not bypass it
                custom_dispatch = getattr(self.instance, "_dispatch", None)
                if custom_dispatch is not None:
                    try:
                        return custom_dispatch(method, params)
                    except AttributeError:
                        # Its usual answer to an unknown name (getattr of an
                        # allowed name): an unknown method, as in 1.2.0
                        pass
                else:
                    # Resolve the method name in the instance.
                    # Dotted names let the caller walk the attributes of the
                    # registered instance, which can reach any callable it
                    # holds a reference to: keep it opt-in, as
                    # SimpleXMLRPCServer does. The attribute only exists once
                    # register_instance() has been called, hence the default.
                    allow_dotted_names = getattr(
                        self, "allow_dotted_names", False
                    )
                    try:
                        func = resolve_dotted_attribute(
                            self.instance, method, allow_dotted_names
                        )
                    except AttributeError:
                        # Unknown method
                        pass

        if func is not None:
            try:
                # Call the method
                if isinstance(params, utils.ListType):
                    return func(*params)
                else:
                    return func(**params)
            except TypeError as ex:
                if sys.exc_info()[2].tb_next is not None:
                    # Raised inside the method, not by the binding of the
                    # arguments: an internal detail
                    return _server_error_fault(
                        config,
                        "calling method {0!r}".format(_echoed_request(method)),
                    )

                # The parameters are wrong. Bounded: the name of an
                # unexpected parameter is chosen by the peer
                message = _echoed_request(str(ex))
                # repr(): the message may hold control characters
                _logger.warning("Invalid call parameters: %r", message)
                return Fault(
                    -32602,
                    "Invalid parameters: {0}".format(message),
                    config=config,
                )
            except Exception:
                # Method exception.
                # KeyboardInterrupt and SystemExit are let through: they mean
                # the server is being stopped, not that the call failed
                return _server_error_fault(
                    config,
                    "calling method {0!r}".format(_echoed_request(method)),
                )
        else:
            # Unknown method
            fault = Fault(
                -32601,
                "Method %s not supported." % _echoed_request(method),
                config=config,
            )
            _logger.warning("Unknown method: %r", _echoed_request(method))
            return fault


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

    # Maximum number of bytes read from the socket at once
    max_chunk_size = 10 * 1024 * 1024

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
                # Execute the method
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

            response = self._marshaled_dispatch(request_text)
            response = response.encode(self.encoding)
            print("Content-Type:", self.json_config.content_type)
            print("Content-Length:", len(response))
            print()
            sys.stdout.flush()
            writer.write(response)
            writer.flush()

        # XML-RPC alias
        handle_xmlrpc = handle_jsonrpc
