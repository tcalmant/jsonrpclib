#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
JSON-RPC dispatcher: request validation, method resolution and call.

This module performs no I/O: it turns a request string into a response string,
so that every server (HTTP, CGI or any other transport) shares it. Its content
is re-exported by :mod:`jsonrpclib.SimpleJSONRPCServer` for compatibility.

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

# Standard library
import logging
import sys
import traceback
import uuid

try:
    # Python 3
    # pylint: disable=F0401,E0611
    import xmlrpc.server as xmlrpcserver

    # Make sure the module is complete.
    # The "future" package under python2.7 provides an incomplete
    # variant of this package.
    SimpleXMLRPCDispatcher = xmlrpcserver.SimpleXMLRPCDispatcher
    resolve_dotted_attribute = xmlrpcserver.resolve_dotted_attribute  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long
except (ImportError, AttributeError):
    # Python 2 or IronPython
    # pylint: disable=F0401,E0611
    import SimpleXMLRPCServer as xmlrpcserver  # type: ignore

    SimpleXMLRPCDispatcher = xmlrpcserver.SimpleXMLRPCDispatcher  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long
    resolve_dotted_attribute = xmlrpcserver.resolve_dotted_attribute  # type: ignore  # noqa: E501  # pylint: disable=invalid-name,line-too-long

# Local modules
import jsonrpclib.config
import jsonrpclib.jsonclass as jsonclass
import jsonrpclib.typed as typed
import jsonrpclib.utils as utils
from jsonrpclib.protocol import Fault

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# Keep the logger name the dispatcher had before it left that module, so that
# existing logging configurations still apply
_logger = logging.getLogger("jsonrpclib.SimpleJSONRPCServer")

# Deprecated: use Config.max_echoed_request_size
MAX_ECHOED_REQUEST_SIZE = 256
_DEFAULT_ECHOED_REQUEST_SIZE = 256

# ------------------------------------------------------------------------------


def _loader(config):
    """
    Prepares the deferred class translation of a call
    """

    def load(value):
        try:
            return jsonclass.load(value, config.classes, config)
        except jsonclass.TranslationError:
            raise
        except Exception as ex:
            if not config.send_exception_details:
                raise
            # Explicitly allowed: quoted like the other server exceptions,
            # instead of being only logged
            raise jsonclass.TranslationError(
                "{0}: {1}".format(type(ex).__name__, ex)
            )

    return load


def _invalid_params_fault(ex, config):
    """
    Prepares the fault of a call with invalid parameters

    :param ex: The ConversionError or TypeError (its message names the
               parameter)
    :param config: Request-specific configuration
    :return: A Fault
    """
    # Bounded: the name of an unexpected parameter is chosen by the peer
    message = _echoed_request(str(ex), config)
    # repr(): the message may hold control characters chosen by the peer
    _logger.warning("Invalid call parameters: %r", message)
    return Fault(
        -32602, "Invalid parameters: {0}".format(message), config=config
    )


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


def _echoed_request(content, config):
    """
    Prepares the representation of a request to quote back in an error message.

    The content of a request is chosen by its sender and its size is not
    bounded by default: only its beginning is quoted, both in the error sent
    back and in the logs.

    :param content: The raw request, or the parsed request dictionary
    :param config: A JSONRPClib Config instance
    :return: A string of at most config.max_echoed_request_size characters,
             plus the indication of what was left out
    """
    max_size = config.max_echoed_request_size
    if max_size == _DEFAULT_ECHOED_REQUEST_SIZE:
        # 1.2 was configured by changing the module constant, re-exported by
        # SimpleJSONRPCServer: a changed one still applies until the Config
        # sets its own value
        legacy = sys.modules.get("jsonrpclib.SimpleJSONRPCServer")
        for value in (
            getattr(legacy, "MAX_ECHOED_REQUEST_SIZE", max_size),
            MAX_ECHOED_REQUEST_SIZE,
        ):
            if value != _DEFAULT_ECHOED_REQUEST_SIZE:
                max_size = value
                break

    if not isinstance(content, utils.STRING_TYPES):
        try:
            content = "{0}".format(content)
        except RuntimeError:
            # RecursionError (RuntimeError on Python 2.7): nested by the peer
            # beyond the stack
            content = "(too deeply nested)"

    if len(content) <= max_size:
        return content

    # The % operator, here and in the messages quoting the peer: unlike
    # str.format(), it accepts a non-ASCII unicode argument on Python 2.7
    return "%s... (%d characters)" % (content[:max_size], len(content))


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
            "Request {0} invalid.".format(
                _echoed_request(request, json_config)
            ),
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

    @property
    def _max_batch_size(self):
        """
        Maximum number of requests in a batch or calls in a system.multicall
        (0 means unlimited)
        """
        # The 1.2 setting, SimpleJSONRPCServer.MAX_BATCH_SIZE, read at each
        # request once that module is loaded (it imports this one)
        server = sys.modules.get("jsonrpclib.SimpleJSONRPCServer")
        return getattr(server, "MAX_BATCH_SIZE", 1000)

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

    def _validated_requests(self, request):
        """
        Splits a parsed request into the calls it holds and validates each of
        them. This step performs no call, so that every server (synchronous or
        not) shares it.

        :param request: JSON-RPC request dictionary (or list of)
        :return: A (is_batch, entries) tuple, where entries is a list of
                 (request, error) tuples: error is the dumped Fault of an
                 invalid entry, else None
        """
        if not request:
            # Invalid request dictionary
            fault = Fault(
                -32600,
                "Request invalid -- no request data.",
                config=self.json_config,
            )
            _logger.warning("Invalid request: %r", fault.faultString)
            return False, [(request, fault.dump())]

        # A list SHOULD be a batch, by spec
        is_batch = isinstance(request, utils.ListType)
        max_size = self._max_batch_size
        if is_batch and max_size and len(request) > max_size:
            fault = Fault(
                -32600,
                "Batch of more than {0} requests.".format(max_size),
                config=self.json_config,
            )
            _logger.warning("Batch too large: %d requests", len(request))
            return False, [(request, fault.dump())]

        entries = []
        for req_entry in request if is_batch else [request]:
            result = validate_request(req_entry, self.json_config)
            if isinstance(result, Fault):
                entries.append((req_entry, result.dump()))
            elif is_batch and req_entry["method"] == "system.multicall":
                # Each level is bounded by MAX_BATCH_SIZE: nested, they would
                # multiply the calls of the request. Not run, and not
                # answered if it is a notification.
                if req_entry.get("id") in (None, ""):
                    continue
                fault = Fault(
                    -32600,
                    "system.multicall can't be in a batch.",
                    rpcid=req_entry.get("id"),
                    config=self.json_config,
                )
                entries.append((req_entry, fault.dump()))
            else:
                entries.append((req_entry, None))

        return is_batch, entries

    @staticmethod
    def _merge_responses(is_batch, responses):
        """
        Builds the response to a request from the responses of its calls

        :param is_batch: True if the request was a batch
        :param responses: The responses of the calls, in the order of the
                          request (None for a notification)
        :return: A JSON-RPC dictionary (or an array of) or None if the request
                 was a notification
        :raise NoMulticallResult: No result in batch
        """
        if not is_batch:
            return responses[0]

        responses = [resp for resp in responses if resp is not None]
        if not responses:
            # A batch of notifications: nothing to answer, by spec
            _logger.debug("No result in Multicall")
            raise NoMulticallResult("No result")

        return responses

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
        is_batch, entries = self._validated_requests(request)
        responses = [
            (
                error
                if error is not None
                else self._marshaled_single_dispatch(req_entry, dispatch_method)
            )
            for req_entry, error in entries
        ]
        # An overridden _marshaled_single_dispatch may return a Fault, as in 1.2
        responses = [r.dump() if isinstance(r, Fault) else r for r in responses]
        return self._merge_responses(is_batch, responses)

    def _parse_request(self, data):
        """
        Parses the request data (marshaled)

        :param data: A JSON request string
        :return: A (request, fault) tuple: fault is None if the data could be
                 parsed, else the Fault to send back
        """
        config = self.json_config
        if self._defers():
            # Translated per call, once the annotations are known
            config = config.copy()
            config.use_jsonclass = False

        try:
            request = jsonrpclib.loads(data, config)
        except Exception as ex:
            # Parsing/loading error. Only the messages of the class translation
            # are quoted, unless explicitly allowed: a constructor of a
            # registered class may describe the server. The message may quote
            # the request: bounded.
            detail = _echoed_request(str(ex), self.json_config)
            fault = Fault(
                -32700,
                "Request %s invalid. (%s%s)"
                % (
                    _echoed_request(data, self.json_config),
                    type(ex).__name__,
                    (
                        ":" + detail
                        if isinstance(ex, jsonclass.TranslationError)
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
            return None, fault

        return request, None

    def _defers(self):
        """
        Tests if the class translation waits for each call: on load,
        jsonclass would build objects before the annotations can choose. The
        decision comes from the configuration, not from the request: a caller
        can copy or rebuild a request between the steps, the translation
        being idempotent.
        """
        return (
            self.json_config.use_jsonclass
            and self.json_config.use_annotations
            and typed.SUPPORTED
            and not self._overrides_params_methods()
        )

    def _overrides_params_methods(self):
        """
        Tests if a subclass overrides a method receiving the parameters of a
        call: it expects them translated, so the translation isn't deferred
        """
        cls = type(self)
        return any(
            getattr(cls, name) is not getattr(SimpleJSONRPCDispatcher, name)
            for name in (
                "_unmarshaled_dispatch",
                "_marshaled_single_dispatch",
                "_dispatch",
            )
        )

    def _translated(self, params, config):
        """
        Applies the deferred class translation to the whole parameters of a
        call, for a dispatcher which has no signature to read

        :param params: The parameters of the call
        :param config: Request-specific configuration
        :return: A (parameters, fault) tuple: fault is None on success
        """
        if not self._defers():
            return params, None

        try:
            params = typed._load(params, "params", _loader(config))
            if not isinstance(params, (utils.ListType, utils.DictType)):
                # The parameters themselves were a __jsonclass__ entry
                raise typed.ConversionError("params", "not a list or a dict")
        except typed.ConversionError as ex:
            return None, _invalid_params_fault(ex, config)

        return params, None

    def _marshal_response(self, response):
        """
        Converts a response dictionary to the string to send back

        :param response: A JSON-RPC dictionary (or an array of), or None
        :return: A JSON-RPC response string, empty for a notification
        """
        if response is None:
            # No result (notification)
            return ""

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

    def _marshaled_dispatch(self, data, dispatch_method=None, path=None):
        """
        Parses the request data (marshaled), calls method(s) and returns a
        JSON string (marshaled)

        :param data: A JSON request string
        :param dispatch_method: Custom dispatch method (for method resolution)
        :param path: Unused parameter, to keep compatibility with xmlrpclib
        :return: A JSON-RPC response string (marshaled)
        """
        request, fault = self._parse_request(data)
        if fault is not None:
            return fault.response()

        try:
            return self._marshal_response(
                self._unmarshaled_dispatch(request, dispatch_method)
            )
        except NoMulticallResult:
            # Return an empty string (jsonrpclib internal behaviour)
            return ""

    # Public entry points, for the transports outside this package (servlets
    # of other HTTP frameworks...). Each one calls its private counterpart,
    # which subclasses keep overriding.

    def load_request(self, data):
        """
        Parses a request, without dispatching it

        :param data: A JSON request string
        :return: A (request, fault) tuple: fault is None if the data could be
                 parsed, else the Fault to send back (request is then None)
        """
        return self._parse_request(data)

    def unmarshaled_dispatch(self, request, dispatch_method=None):
        """
        Calls the method(s) of a parsed request

        :param request: A request dictionary (or a list of), as given by
                        load_request(); it may have been copied or rebuilt
        :param dispatch_method: Custom dispatch method (for method resolution)
        :return: A JSON-RPC response dictionary (or a list of), or None when
                 nothing must be answered (notification, batch of
                 notifications)
        """
        try:
            return self._unmarshaled_dispatch(request, dispatch_method)
        except NoMulticallResult:
            return None

    def dump_response(self, response):
        """
        Converts a response to the string to send back

        :param response: A JSON-RPC response dictionary (or a list of), or None
        :return: A JSON-RPC response string, empty for None
        """
        return self._marshal_response(response)

    def marshaled_dispatch(self, data, dispatch_method=None, path=None):
        """
        Parses a request, calls its method(s) and encodes the response

        :param data: A JSON request string
        :param dispatch_method: Custom dispatch method (for method resolution)
        :param path: Path of the request, for the subclasses dispatching on
                     it (as MultiPathXMLRPCServer does)
        :return: A JSON-RPC response string, empty if nothing must be answered
        """
        return self._marshaled_dispatch(data, dispatch_method, path)

    def _request_config(self, request):
        """
        Prepares the configuration to use to answer a request

        :param request: A validated request dictionary
        :return: A JSONRPClib Config instance
        """
        if "jsonrpc" not in request and self.json_config.version >= 2:
            # JSON-RPC 1.0 request on a JSON-RPC 2.0
            # => compatibility needed
            config = self.json_config.copy()
            config.version = 1.0
            return config

        # Keep server configuration as is
        return self.json_config

    @staticmethod
    def _is_notification(request):
        """
        Tests if a validated request is a notification

        :param request: A validated request dictionary
        :return: True if no response is expected
        """
        # Do not use 'not id' as it might be the integer 0
        return "id" not in request or request["id"] in (None, "")

    def _build_response(self, request, response, config):
        """
        Prepares the response dictionary of a call

        :param request: The validated request dictionary
        :param response: The result of the method (or a Fault)
        :param config: Request-specific configuration
        :return: A JSON-RPC response dictionary, or None if it was a
                 notification request
        """
        if self._is_notification(request):
            # It's a notification, no result needed
            return None

        try:
            return jsonrpclib.dump(
                response, rpcid=request["id"], is_response=True, config=config
            )
        except Exception:
            # JSON conversion exception
            fault = _server_error_fault(config, "preparing the JSON-RPC result")
            return fault.dump()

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
        config = self._request_config(request)

        if dispatch_method is not None:
            params, fault = self._translated(params, config)
            if fault is not None:
                return self._build_response(request, fault, config)

        if (
            self._is_notification(request)
            and self.__notification_pool is not None
        ):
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

        # Synchronous call
        try:
            # Call the method
            if dispatch_method is not None:
                response = dispatch_method(method, params)
            else:
                response = self._dispatch(method, params, config)
        except Exception:
            # Answer with a fault, with the request ID, unless it was a
            # notification
            response = _server_error_fault(
                config,
                "calling method {0!r}".format(_echoed_request(method, config)),
            )

        return self._build_response(request, response, config)

    def system_multicall(self, call_list):
        """
        Calls the methods of the list, bounded as a batch (see
        SimpleXMLRPCDispatcher.system_multicall)
        """
        config = self.json_config
        max_size = self._max_batch_size
        if max_size and len(call_list) > max_size:
            return Fault(
                -32600,
                "Multicall of more than {0} calls.".format(max_size),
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
                    "calling method {0!r}".format(
                        _echoed_request(method, config)
                    ),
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
                    params, fault = self._translated(params, config)
                    if fault is not None:
                        return fault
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
            if func == self.system_multicall:
                # Each of its calls translates its own parameters: built here,
                # the objects would be accepted as is by the annotations
                pass
            elif not config.use_annotations:
                # A request configuration may turn the annotations off
                params, fault = self._translated(params, config)
                if fault is not None:
                    return fault
            else:
                loader = _loader(config) if self._defers() else None
                try:
                    params = typed.convert_params(
                        func,
                        params,
                        config.converters,
                        loader,
                        config.allow_private_attributes,
                        config.send_exception_details,
                    )
                except typed.ConversionError as ex:
                    # The message names the parameter, not its value
                    return _invalid_params_fault(ex, config)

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
                        "calling method {0!r}".format(
                            _echoed_request(method, config)
                        ),
                    )

                # The parameters are wrong
                return _invalid_params_fault(ex, config)
            except Exception:
                # Method exception.
                # KeyboardInterrupt and SystemExit are let through: they mean
                # the server is being stopped, not that the call failed
                return _server_error_fault(
                    config,
                    "calling method {0!r}".format(
                        _echoed_request(method, config)
                    ),
                )
        else:
            # Unknown method
            fault = Fault(
                -32601,
                "Method %s not supported." % _echoed_request(method, config),
                config=config,
            )
            _logger.warning(
                "Unknown method: %r", _echoed_request(method, config)
            )
            return fault
