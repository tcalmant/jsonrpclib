#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
JSON-RPC over HTTP with asyncio: client and server.

This module requires Python 3.7 or later and is not imported by the rest of
the library: import it explicitly. It only handles the HTTP/1.1 framing over
asyncio streams; the messages are built and parsed by
:mod:`jsonrpclib.protocol`, and requests are validated and answered by
:mod:`jsonrpclib.dispatcher`, as in the synchronous client and server.

:authors: Thomas Calmant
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
import asyncio
import base64
import inspect
import logging
import re
import sys
import uuid
from http import HTTPStatus
from types import TracebackType
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Type, Union
from urllib.parse import unquote_to_bytes, urlsplit

try:
    import ssl
except ImportError:
    # Python built without OpenSSL: only http:// is available
    ssl = None  # type: ignore

# Local modules
import jsonrpclib.config
import jsonrpclib.utils as utils
from jsonrpclib.dispatcher import (
    NoMulticallResult,
    SimpleJSONRPCDispatcher,
    _echoed_request,
    _server_error_fault,
)
from jsonrpclib.jsonrpc import (
    MultiCall,
    MultiCallIterator,
    TransportError,
    _batch_responses,
    _check_uri,
    _checked,
    _invalid_response,
    _Method,
    _Notify,
    _parse_response,
)
from jsonrpclib.protocol import (
    Fault,
    ProtocolError,
    dumps,
)

# ------------------------------------------------------------------------------

if sys.version_info < (3, 7):
    # Needed: asyncio.current_task, StreamWriter.wait_closed and
    # Server.serve_forever
    raise ImportError("jsonrpclib.aio requires Python 3.7 or later")

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

_logger = logging.getLogger(__name__)

# Maximum size of a request body accepted by the server (bytes)
MAX_REQUEST_SIZE = 10 * 1024 * 1024

# Maximum number of requests in a batch accepted by the server (0 means
# unlimited), read at each request
MAX_BATCH_SIZE = 1000

# Maximum size of a response body accepted by the client (bytes)
MAX_RESPONSE_SIZE = 10 * 1024 * 1024

# Maximum size of the request or status line plus the headers (bytes): it is
# the limit of the asyncio StreamReader, which bounds readuntil()
MAX_HEADER_SIZE = 64 * 1024

# Default timeout (seconds): a whole call on the client side, each read on the
# server side
DEFAULT_TIMEOUT = 30.0


class _ModuleDefault:
    """
    Default value of the arguments above: the module constant is read when
    the proxy or server is created, so that setting it after the import
    applies
    """

    def __repr__(self) -> str:
        # Shown by help() and the documentation
        return "<module default>"


_DEFAULT: Any = _ModuleDefault()

# Headers the client computes itself: overriding them would break the framing
_READONLY_HEADERS = frozenset(
    ("content-length", "content-type", "transfer-encoding", "connection")
)

_HEADER_END = b"\r\n\r\n"
_INTERIM_STATUS = re.compile(rb"^HTTP/1\.[01] 1(?!01)[0-9][0-9]\b")
_CHUNK_SIZE = re.compile(rb"^[0-9A-Fa-f]+$")

# Characters refused in the lines of a message head (RFC 9110, 5.5)
_CONTROL_CHARS = re.compile("[\x00-\x08\x0a-\x1f\x7f]")

# Headers of a message: lower-case names mapped to the list of their values
_Headers = Dict[str, List[str]]

# Custom dispatch method: called with the method name and the parameters, it
# may return an awaitable
_DispatchMethod = Callable[[str, Any], Any]

# Setting listing the allowed values of a header (see utils.allowed_values)
_AllowedValues = Union[None, str, Tuple[str, ...]]

# ------------------------------------------------------------------------------
# HTTP/1.1 framing shared by the client and the server


def _parse_head(head: bytes) -> Tuple[List[str], _Headers]:
    """
    Parses the start line and the headers of an HTTP message

    :param head: The bytes up to and including the empty line
    :return: A (start line words, headers) tuple; headers maps lower-case
             names to the list of their values
    :raise ValueError: Malformed head
    """
    lines = head[: -len(_HEADER_END)].decode("latin-1").split("\r\n")
    if any(_CONTROL_CHARS.search(line) for line in lines):
        # Includes bare CR and LF, which peers could split differently
        raise ValueError("Control character in the message head")

    headers: _Headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not name or name != name.strip():
            raise ValueError("Invalid header line")
        headers.setdefault(name.lower(), []).append(value.strip())

    return lines[0].split(" ", 2), headers


def _content_length(headers: _Headers) -> Optional[int]:
    """
    Reads the Content-Length of a message

    :param headers: Headers dictionary, as returned by _parse_head
    :return: The length, or None if there is none
    :raise ValueError: Invalid or ambiguous length
    """
    values = set(headers.get("content-length", ()))
    if not values:
        return None

    # Distinct lengths are a known request smuggling vector
    if len(values) > 1:
        raise ValueError("Conflicting Content-Length headers")

    value = values.pop()
    if not value.isdigit():
        raise ValueError("Invalid Content-Length header")
    return int(value)


def _header_tokens(headers: _Headers, name: str) -> Set[str]:
    """
    Returns the lower-case comma-separated tokens of a header
    """
    return {
        token.strip().lower()
        for value in headers.get(name, ())
        for token in value.split(",")
    }


def _keep_alive(version: str, headers: _Headers) -> bool:
    """
    Tests if the connection stays open after a message (RFC 9112, 9.3)
    """
    tokens = _header_tokens(headers, "connection")
    if version == "HTTP/1.1":
        return "close" not in tokens
    return "keep-alive" in tokens


def _exceeds(size: int, limit: Optional[int]) -> bool:
    """
    Tests if a size exceeds a limit, 0 or None meaning unlimited as in the
    synchronous client and server
    """
    return bool(limit) and size > limit


def _check_header(name: str, value: str) -> None:
    """
    Refuses the header fields which could inject other fields or a body
    """
    for part in (name, value):
        if "\r" in part or "\n" in part:
            raise ValueError(f"Invalid header field: {name!r}")


# ------------------------------------------------------------------------------
# Client


class _StaleConnection(Exception):
    """
    The peer closed a kept-alive connection before answering
    """


class AsyncServerProxy:
    """
    Asynchronous JSON-RPC client, the asyncio counterpart of
    :class:`jsonrpclib.jsonrpc.ServerProxy`.

    Calls are sent one at a time over a single kept-alive HTTP/1.1
    connection: use one proxy per concurrent flow of calls to parallelise
    them.
    """

    def __init__(
        self,
        uri: str,
        version: Optional[float] = None,
        headers: Optional[Dict[Any, Any]] = None,
        config: jsonrpclib.config.Config = jsonrpclib.config.DEFAULT,
        context: Optional["ssl.SSLContext"] = None,
        timeout: Optional[float] = _DEFAULT,
        max_response_size: Optional[int] = _DEFAULT,
        encoding: Optional[str] = None,
        retry_on_disconnect: bool = False,
    ) -> None:
        """
        Sets up the proxy. No connection is made before the first call.

        :param uri: Server URI (http:// or https://)
        :param version: JSON-RPC specification version
        :param headers: Additional headers sent with each request
        :param config: A JSONRPClib Config instance
        :param context: The SSLContext to use for https:// (default: the
                        default context of the ssl module)
        :param timeout: Maximum duration of a call in seconds (None: no limit)
        :param max_response_size: Maximum accepted response body size, in
                                  bytes (0 or None: no limit)
        :param encoding: Encoding of the request strings
        :param retry_on_disconnect: Send a call again, once, on a new
                                    connection when the server closed a
                                    kept-alive connection after receiving it
                                    without answering. The server may then
                                    run the call twice: only enable it for
                                    idempotent calls.
        :raise IOError: Unsupported URI scheme
        """
        self._config = config
        self.__version = version or config.version
        self.__encoding = encoding
        self.__timeout = DEFAULT_TIMEOUT if timeout is _DEFAULT else timeout
        self.__max_response_size = (
            MAX_RESPONSE_SIZE
            if max_response_size is _DEFAULT
            else max_response_size
        )
        self.__retry_on_disconnect = retry_on_disconnect

        split = urlsplit(uri)
        if split.scheme not in ("http", "https"):
            _logger.error(
                "jsonrpclib.aio only supports http(s) URIs, not %s",
                split.scheme,
            )
            raise IOError("Unsupported JSON-RPC protocol.")
        _check_uri(split)

        if split.scheme == "https":
            if ssl is None:
                raise IOError("https:// needs the ssl module")
            self.__ssl = context or ssl.create_default_context()
        else:
            self.__ssl = None

        self.__url = uri
        self.__host = split.hostname
        self.__port = split.port or (443 if self.__ssl else 80)
        self.__path = split.path or "/"
        if split.query:
            self.__path = f"{self.__path}?{split.query}"

        # The user information never goes in the Host header: it is sent as
        # Basic credentials, as xmlrpc.client does
        auth, _, host = split.netloc.rpartition("@")
        self.__headers = {"host": host, "user-agent": config.user_agent}
        if auth:
            credentials = base64.b64encode(unquote_to_bytes(auth))
            self.__headers["authorization"] = f"Basic {credentials.decode()}"
        for key, value in (headers or {}).items():
            key, value = str(key).lower(), str(value)
            _check_header(key, value)
            if key not in _READONLY_HEADERS:
                self.__headers[key] = value

        self.__reader: Optional[asyncio.StreamReader] = None
        self.__writer: Optional[asyncio.StreamWriter] = None
        # Created on first use, to bind it to the running loop (before
        # Python 3.10, a Lock binds the current loop when it is created)
        self.__lock: Optional[asyncio.Lock] = None

    def __getattr__(self, name: str) -> _Method:
        """
        Returns a callable object to call the remote method
        """
        if name.startswith("__") and name.endswith("__"):
            # Don't proxy special methods
            raise AttributeError(f"AsyncServerProxy has no attribute '{name}'")
        return _Method(self._request, name)

    @property
    def _notify(self) -> _Notify:
        """
        Like __getattr__, but sending a notification instead of a call
        """
        return _Notify(self._request_notify)

    async def __aenter__(self) -> "AsyncServerProxy":
        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        await self._close()

    async def _close(self) -> None:
        """
        Closes the connection to the server, if any. The proxy can still be
        used afterwards: it reconnects on the next call.
        """
        writer = self.__writer
        self.__drop()
        if writer is not None:
            try:
                await writer.wait_closed()
            except Exception as ex:
                # The connection is gone either way
                _logger.debug("Error closing the connection: %s", ex)

    async def _request(
        self, methodname: str, params: Any, rpcid: Any = None
    ) -> Any:
        """
        Calls a method on the remote server

        :param methodname: Name of the method to call
        :param params: Method parameters
        :param rpcid: ID of the remote call
        :return: The parsed result of the call
        """
        if rpcid is None:
            # Known ID, to check the one of the response
            rpcid = str(uuid.uuid4())

        request = dumps(
            params,
            methodname,
            encoding=self.__encoding,
            rpcid=rpcid,
            version=self.__version,
            config=self._config,
        )
        response = await self._run_request(request)
        if not response:
            # Only a notification goes unanswered
            raise ProtocolError("Empty response to a call.")
        return _checked(response, rpcid, self._config, "result")

    async def _request_notify(
        self, methodname: str, params: Any, rpcid: Any = None
    ) -> None:
        """
        Calls a method as a notification

        :param methodname: Name of the method to call
        :param params: Method parameters
        :param rpcid: ID of the remote call
        """
        request = dumps(
            params,
            methodname,
            encoding=self.__encoding,
            rpcid=rpcid,
            version=self.__version,
            notify=True,
            config=self._config,
        )
        _checked(await self._run_request(request))

    async def _run_request(self, request: str) -> Any:
        """
        Sends the given request to the remote server

        :param request: The request string to send
        :return: The response as a parsed JSON object, or None if it is empty
        :raise asyncio.TimeoutError: The call took longer than the timeout
        """
        if self.__lock is None:
            self.__lock = asyncio.Lock()

        async def locked_exchange() -> bytes:
            async with self.__lock:
                return await self.__exchange(utils.to_bytes(request))

        # The timeout includes the wait for the calls sent before
        body = await asyncio.wait_for(locked_exchange(), self.__timeout)

        if not body:
            return None
        try:
            text = utils.from_bytes(body)
        except UnicodeError as ex:
            raise _invalid_response(ex)
        return _parse_response(text, self._config)

    def __drop(self) -> None:
        """
        Forgets the current connection, closing it
        """
        if self.__writer is not None:
            self.__writer.close()
        self.__reader = self.__writer = None

    async def __exchange(self, body: bytes) -> bytes:
        """
        Sends a request body and reads the response body, (re)connecting if
        necessary

        :param body: The request body (bytes)
        :return: The response body (bytes)
        """
        head = [
            f"POST {self.__path} HTTP/1.1",
            f"Content-Type: {self._config.content_type}",
            f"Content-Length: {len(body)}",
        ]
        head.extend(f"{key}: {value}" for key, value in self.__headers.items())
        message = "\r\n".join(head).encode("latin-1") + _HEADER_END + body

        # A kept-alive connection closed by the server while idle is replaced
        # before sending: the call was not sent, so this is always safe
        if self.__writer is not None and (
            self.__writer.is_closing()
            or self.__reader.at_eof()
            or self.__reader.exception() is not None
        ):
            self.__drop()

        # A connection lost after sending is ambiguous: the server may have
        # run the call. Send it again only if the caller allowed it
        for _ in range(2 if self.__retry_on_disconnect else 1):
            reused = self.__writer is not None
            if not reused:
                self.__reader, self.__writer = await asyncio.open_connection(
                    self.__host,
                    self.__port,
                    ssl=self.__ssl,
                    limit=MAX_HEADER_SIZE,
                )

            try:
                try:
                    self.__writer.write(message)
                    await self.__writer.drain()
                except OSError as ex:
                    # Reset (or TLS close) noticed while sending
                    if reused:
                        raise _StaleConnection() from ex
                    raise
                return await self.__read_response(reused)
            except _StaleConnection:
                self.__drop()
            except BaseException:
                # Includes the cancellation by wait_for: the state of the
                # connection is unknown
                self.__drop()
                raise

        raise ProtocolError("Connection closed by the server")

    async def __read_response(self, reused: bool) -> bytes:
        """
        Reads a response from the current connection

        :param reused: True if the connection served a previous call
        :return: The response body (bytes)
        :raise TransportError: The status is not 200
        :raise ProtocolError: Invalid or too large response
        """
        reader = self.__reader
        try:
            head = await reader.readuntil(_HEADER_END)
            # Skip the interim responses (RFC 9110, 15.2): no Expect header
            # is sent, but a server may send them anyway
            while _INTERIM_STATUS.match(head):
                head = await reader.readuntil(_HEADER_END)
        except asyncio.IncompleteReadError as ex:
            if reused and not ex.partial:
                raise _StaleConnection() from ex
            raise ProtocolError("Connection closed by the server") from ex
        except ConnectionResetError as ex:
            if reused:
                raise _StaleConnection() from ex
            raise
        except asyncio.LimitOverrunError as ex:
            raise ProtocolError("Response headers too large") from ex

        try:
            start, headers = _parse_head(head)
            if len(start) < 2 or not start[1].isdigit():
                raise ValueError("Invalid status line")
            version, status = start[0], int(start[1])
            reason = start[2] if len(start) > 2 else ""
            length = _content_length(headers)
        except ValueError as ex:
            raise ProtocolError(f"Invalid HTTP response: {ex}")

        if _header_tokens(headers, "content-encoding") - {"", "identity"}:
            # No Accept-Encoding is sent: the server should not compress
            raise ProtocolError("Unsupported response content encoding")

        keep_alive = _keep_alive(version, headers)
        try:
            if status in (204, 304):
                # No body, whatever the headers say (RFC 9112, 6.3)
                payload = b""
            elif "transfer-encoding" in headers:
                if _header_tokens(headers, "transfer-encoding") != {"chunked"}:
                    raise ProtocolError(
                        "Unsupported response transfer encoding"
                    )
                payload = await self.__read_chunked()
            elif length is not None:
                if _exceeds(length, self.__max_response_size):
                    raise ProtocolError("Response too large")
                payload = await reader.readexactly(length)
            else:
                # The body ends with the connection
                payload = await self.__read_until_eof()
                keep_alive = False
        except asyncio.IncompleteReadError as ex:
            raise ProtocolError("Truncated response body") from ex
        except asyncio.LimitOverrunError as ex:
            raise ProtocolError("Invalid chunked response body") from ex

        if not keep_alive:
            self.__drop()

        if status != 200:
            raise TransportError(
                # The Host header: the address and port, without credentials
                f"{self.__headers['host']}{self.__path}",
                status,
                reason,
                headers,
            )

        return payload

    async def __read_until_eof(self) -> bytes:
        """
        Reads a body delimited by the end of the connection

        :return: The body (bytes)
        """
        # A single buffer: a list of tiny bytes objects costs far more memory
        # than the size limit counts
        body = bytearray()
        while True:
            data = await self.__reader.read(MAX_HEADER_SIZE)
            if not data:
                return bytes(body)

            body += data
            if _exceeds(len(body), self.__max_response_size):
                raise ProtocolError("Response too large")

    async def __read_chunked(self) -> bytes:
        """
        Reads a body with the chunked transfer coding (RFC 9112, 7.1)

        :return: The decoded body (bytes)
        """
        reader = self.__reader
        # A single buffer, as in __read_until_eof()
        body = bytearray()
        total = 0
        while True:
            line = await reader.readuntil(b"\r\n")
            size = line[:-2].split(b";", 1)[0].strip()
            if not _CHUNK_SIZE.match(size):
                raise ProtocolError("Invalid chunk size")

            size = int(size, 16)
            if size == 0:
                break

            total += size
            if _exceeds(total, self.__max_response_size):
                raise ProtocolError("Response too large")

            body += await reader.readexactly(size)
            if await reader.readexactly(2) != b"\r\n":
                raise ProtocolError("Invalid chunk end")

        # Skip the trailer fields, counted in the size limit
        while True:
            line = await reader.readuntil(b"\r\n")
            if line == b"\r\n":
                break
            total += len(line)
            if _exceeds(total, self.__max_response_size):
                raise ProtocolError("Response too large")

        return bytes(body)


class AsyncMultiCall(MultiCall):
    """
    Batch of calls sent through an AsyncServerProxy, the asyncio counterpart
    of :class:`jsonrpclib.jsonrpc.MultiCall`:

    >>> batch = AsyncMultiCall(proxy)
    >>> batch.add(1, 2)
    >>> batch._notify.log("added")
    >>> results = await batch()
    """

    async def _request(self) -> Optional[MultiCallIterator]:
        """
        Sends the request to the server and returns the responses

        :return: A MultiCallIterator object, or None if the batch is empty
        """
        if not self._job_list:
            return None

        # Known IDs, to match the responses
        rpcids = [
            None if job.notify else str(uuid.uuid4()) for job in self._job_list
        ]
        requests = ",".join(
            job.request(rpcid=rpcid)
            for job, rpcid in zip(self._job_list, rpcids)
        )
        request_body = f"[ {requests} ]"
        responses = await self._server._run_request(request_body)
        del self._job_list[:]
        return MultiCallIterator(
            _batch_responses(self._server, responses, rpcids)
        )

    __call__ = _request


# ------------------------------------------------------------------------------
# Server


class AsyncJSONRPCDispatcher(SimpleJSONRPCDispatcher):
    """
    Dispatcher accepting coroutine functions as well as plain functions: the
    result of a call is awaited when it is awaitable.

    The notification thread pool of the parent class is not used here.
    """

    # Replaces the bound of the parent class by the setting of this module
    _max_batch_size = property(lambda self: MAX_BATCH_SIZE)

    def register_multicall_functions(self) -> None:
        """
        Refused: system.multicall would not await the coroutine functions

        :raise NotImplementedError: Always
        """
        raise NotImplementedError(
            "system.multicall is not supported: use JSON-RPC 2.0 batches"
        )

    async def _async_marshaled_dispatch(
        self, data: str, dispatch_method: Optional[_DispatchMethod] = None
    ) -> str:
        """
        Parses the request data (marshaled), calls method(s) and returns a
        JSON string (marshaled), as _marshaled_dispatch does

        :param data: A JSON request string
        :param dispatch_method: Custom dispatch method (for method resolution),
                                which may return an awaitable
        :return: A JSON-RPC response string (marshaled)
        """
        request, fault = self._parse_request(data)
        if fault is not None:
            return fault.response()

        try:
            return self._marshal_response(
                await self._async_unmarshaled_dispatch(request, dispatch_method)
            )
        except NoMulticallResult:
            return ""

    async def _async_unmarshaled_dispatch(
        self, request: Any, dispatch_method: Optional[_DispatchMethod] = None
    ) -> Any:
        """
        Calls the method(s) of a parsed request, as _unmarshaled_dispatch does

        :param request: JSON-RPC request dictionary (or list of)
        :param dispatch_method: Custom dispatch method (for method resolution),
                                which may return an awaitable
        :return: A JSON-RPC dictionary (or an array of) or None if the request
                 was a notification
        :raise NoMulticallResult: No result in batch
        """
        is_batch, entries = self._validated_requests(request)

        # Calls of a batch are made in order, as the synchronous server does
        responses = []
        for req_entry, error in entries:
            if error is None:
                error = await self._async_single_dispatch(
                    req_entry, dispatch_method
                )
            responses.append(error)
        return self._merge_responses(is_batch, responses)

    async def async_unmarshaled_dispatch(
        self, request: Any, dispatch_method: Optional[_DispatchMethod] = None
    ) -> Any:
        """
        Calls the method(s) of a parsed request (see unmarshaled_dispatch)

        :param request: A request dictionary (or a list of), as given by
                        load_request()
        :param dispatch_method: Custom dispatch method (for method resolution),
                                which may return an awaitable
        :return: A JSON-RPC response dictionary (or a list of), or None when
                 nothing must be answered
        """
        try:
            return await self._async_unmarshaled_dispatch(
                request, dispatch_method
            )
        except NoMulticallResult:
            return None

    async def async_marshaled_dispatch(
        self,
        data: str,
        dispatch_method: Optional[_DispatchMethod] = None,
        path: Optional[str] = None,
    ) -> str:
        """
        Parses a request, calls its method(s) and encodes the response (see
        marshaled_dispatch)

        :param data: A JSON request string
        :param dispatch_method: Custom dispatch method (for method resolution),
                                which may return an awaitable
        :param path: Path of the request, unused here: the asyncio
                     dispatcher doesn't call _marshaled_dispatch()
        :return: A JSON-RPC response string, empty if nothing must be answered
        """
        return await self._async_marshaled_dispatch(data, dispatch_method)

    def _overrides_params_methods(self) -> bool:
        """
        Tests if a subclass overrides a method receiving the parameters of a
        call (see SimpleJSONRPCDispatcher)
        """
        cls = type(self)
        return super()._overrides_params_methods() or any(
            getattr(cls, name) is not getattr(AsyncJSONRPCDispatcher, name)
            for name in (
                "_async_unmarshaled_dispatch",
                "_async_single_dispatch",
            )
        )

    async def _async_single_dispatch(
        self,
        request: Dict[str, Any],
        dispatch_method: Optional[_DispatchMethod] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Dispatches a single method call

        :param request: A validated request dictionary
        :param dispatch_method: Custom dispatch method (for method resolution)
        :return: A JSON-RPC response dictionary, or None if it was a
                 notification request
        """
        method = request.get("method")
        params = request.get("params")
        config = self._request_config(request)

        if dispatch_method is not None:
            params, fault = self._translated(params, config)
            if fault is not None:
                return self._build_response(request, fault, config)

        try:
            if dispatch_method is not None:
                response = dispatch_method(method, params)
            else:
                response = self._dispatch(method, params, config)

            # _dispatch only calls the coroutine function: what it raises
            # comes out here
            if inspect.isawaitable(response):
                response = await response
        except asyncio.CancelledError:
            # An Exception before Python 3.8: let the cancellation through
            raise
        except Exception:
            # Answered like a result: with the request ID, unless it was a
            # notification
            response = _server_error_fault(
                config,
                f"calling method {_echoed_request(method, config)!r}",
            )

        return self._build_response(request, response, config)


class AsyncJSONRPCServer(AsyncJSONRPCDispatcher):
    """
    JSON-RPC server over HTTP/1.1 with asyncio streams.

    It only accepts POST requests with a Content-Length, bounded by
    ``max_request_size``. Use it as an async context manager, or call
    ``start()``, then ``serve_forever()`` or ``close()``.
    """

    # Accepted request paths (None accepts every path)
    rpc_paths: Optional[Tuple[str, ...]] = ("/", "/RPC2")

    # Media types accepted in the Content-Type of a request, besides the one of
    # the configuration (None accepts any). A web page can only send the
    # others after a CORS preflight request, which this server refuses.
    allowed_content_types: _AllowedValues = (
        "application/json",
        "application/json-rpc",
        "application/jsonrequest",
    )

    # Values accepted in the Origin header of a request, which browsers send.
    # Empty: refuse every request from a web page. None: accept any.
    allowed_origins: _AllowedValues = ()

    # Values accepted in the Host header, port included, against DNS
    # rebinding (None: accept any; a single string is one value)
    allowed_hosts: _AllowedValues = None

    def __init__(
        self,
        addr: Tuple[str, int],
        encoding: Optional[str] = None,
        config: jsonrpclib.config.Config = jsonrpclib.config.DEFAULT,
        ssl_context: Optional["ssl.SSLContext"] = None,
        max_request_size: Optional[int] = _DEFAULT,
        timeout: Optional[float] = _DEFAULT,
        keep_alive: bool = True,
        dispatch_method: Optional[_DispatchMethod] = None,
    ) -> None:
        """
        Sets up the server. Nothing is bound before start().

        :param addr: A (host, port) tuple
        :param encoding: The dispatcher request encoding
        :param config: A JSONRPClib Config instance
        :param ssl_context: An SSLContext to serve HTTPS
        :param max_request_size: Maximum accepted request body size, in bytes
                                 (0 or None: no limit)
        :param timeout: Maximum wait for each read from a client, and for
                        the client to take each response, in seconds
                        (None: no limit); also the idle time of a kept-alive
                        connection
        :param keep_alive: If False, close each connection after a response
        :param dispatch_method: Custom dispatch method (for method resolution),
                                called with the method name and parameters
        """
        super().__init__(encoding, config)
        self.addr = addr
        self.ssl_context = ssl_context
        self.max_request_size = (
            MAX_REQUEST_SIZE
            if max_request_size is _DEFAULT
            else max_request_size
        )
        self.timeout = DEFAULT_TIMEOUT if timeout is _DEFAULT else timeout
        self.keep_alive = keep_alive
        self.dispatch_method = dispatch_method
        self._server: Optional["asyncio.base_events.Server"] = None
        self._handlers: Set["asyncio.Task[None]"] = set()

    @property
    def server_address(self) -> Tuple[str, int]:
        """
        The (host, port) the server is bound to, once started
        """
        return self._server.sockets[0].getsockname()[:2]

    async def start(self) -> "AsyncJSONRPCServer":
        """
        Binds the server and starts accepting connections

        :return: The server itself
        """
        self._server = await asyncio.start_server(
            self._handle_connection,
            self.addr[0],
            self.addr[1],
            ssl=self.ssl_context,
            limit=MAX_HEADER_SIZE,
        )
        return self

    async def serve_forever(self) -> None:
        """
        Serves until the task is cancelled or close() is called
        """
        if self._server is None:
            await self.start()
        try:
            await self._server.serve_forever()
        except asyncio.CancelledError:
            # close() cancels serve_forever(): that is a normal end
            if self._server is not None:
                raise

    async def close(self) -> None:
        """
        Stops the server and closes the connections of its clients
        """
        server, self._server = self._server, None
        if server is None:
            return

        server.close()

        # Since Python 3.12.1, wait_closed() also waits for every connection
        # to end: kept-alive idle connections would hold it until timeout.
        # Before, it does not wait for them at all: wait for the handlers here
        # (except the caller, when a method closes the server)
        current = asyncio.current_task()
        handlers = [task for task in self._handlers if task is not current]
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        if current not in self._handlers:
            # From a method, wait_closed() would wait for its own connection,
            # which ends once the method has returned and been answered
            await server.wait_closed()

    async def __aenter__(self) -> "AsyncJSONRPCServer":
        return await self.start()

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        await self.close()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """
        Serves the requests of a client connection
        """
        task = asyncio.current_task()
        self._handlers.add(task)
        try:
            # Stop after the response of a method which closed the server
            while await self._handle_request(reader, writer):
                if self._server is None:
                    break
        except asyncio.CancelledError:
            pass
        except Exception as ex:
            _logger.debug("Error on a client connection: %s", ex)
        finally:
            self._handlers.discard(task)
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), self.timeout)
            except Exception:
                # The connection is gone either way, unless the client doesn't
                # read the end of its response, which close() waits to send
                writer.transport.abort()

    async def _send(
        self,
        writer: asyncio.StreamWriter,
        status: HTTPStatus,
        body: str,
        keep_alive: bool = False,
    ) -> None:
        """
        Writes a response with a body in the JSON-RPC content type
        """
        data = utils.to_bytes(body)
        connection = "keep-alive" if keep_alive else "close"
        head = [
            f"HTTP/1.1 {status.value} {status.phrase}",
            f"Content-Type: {self.json_config.content_type}",
            f"Content-Length: {len(data)}",
            f"Connection: {connection}",
        ]
        if status == HTTPStatus.METHOD_NOT_ALLOWED:
            head.append("Allow: POST")
        writer.write("\r\n".join(head).encode("latin-1") + _HEADER_END + data)
        try:
            await asyncio.wait_for(writer.drain(), self.timeout)
        except asyncio.TimeoutError:
            # A client which doesn't read: close() would wait for the
            # buffered response to be sent, i.e. forever
            writer.transport.abort()
            raise

    async def _send_fault(
        self, writer: asyncio.StreamWriter, status: HTTPStatus, message: str
    ) -> bool:
        """
        Sends an HTTP error with a JSON-RPC error as body, as the synchronous
        handler does, and asks to end the connection: its input stays unread
        """
        # The message is ours: no header value of the peer reaches the logs
        peer = writer.get_extra_info("peername")
        _logger.warning(
            "Refused a request from %s: %d %s",
            peer[0] if peer else "?",
            status,
            message,
        )
        fault = Fault(-32600, message, config=self.json_config)
        await self._send(writer, status, fault.response())
        return False

    def _check_sender(
        self, headers: _Headers
    ) -> Optional[Tuple[HTTPStatus, str]]:
        """
        Refuses the requests a web page can send without the consent of the
        server, as the synchronous handler does, before reading them

        :param headers: Headers dictionary, as returned by _parse_head
        :return: None to go on, else a (status, message) tuple
        """
        allowed_origins = utils.allowed_values(self.allowed_origins)
        if allowed_origins is not None and any(
            origin not in allowed_origins
            for origin in headers.get("origin", ())
        ):
            return HTTPStatus.FORBIDDEN, "Origin not allowed."

        allowed_hosts = utils.allowed_values(self.allowed_hosts)
        if allowed_hosts is not None:
            hosts = headers.get("host", ())
            # Several Host fields can't be checked (RFC 9112, 3.2)
            # Host names are case-insensitive (RFC 9110, 4.2.3)
            if len(hosts) != 1 or hosts[0].lower() not in [
                host.lower() for host in allowed_hosts
            ]:
                return HTTPStatus.FORBIDDEN, "Host not allowed."

        allowed_content_types = utils.allowed_values(self.allowed_content_types)
        if allowed_content_types is not None:
            media_types = {
                value.split(";", 1)[0].strip().lower()
                for value in headers.get("content-type", ("",))
            }
            accepted = set(allowed_content_types)
            accepted.add(self.json_config.content_type.lower())
            if len(media_types) != 1 or not media_types <= accepted:
                return (
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    "Unsupported Content-Type.",
                )
        return None

    async def _handle_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bool:
        """
        Reads a request, dispatches it and sends the response

        :return: True if the connection can serve another request
        """
        try:
            head = await asyncio.wait_for(
                reader.readuntil(_HEADER_END), self.timeout
            )
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            # Client gone or idle
            return False
        except asyncio.LimitOverrunError:
            return await self._send_fault(
                writer,
                HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
                "Request headers too large.",
            )

        try:
            (method, path, version), headers = _parse_head(head)
            if not version.startswith("HTTP/1."):
                raise ValueError("Unsupported HTTP version")
            length = _content_length(headers)
        except ValueError as ex:
            return await self._send_fault(
                writer,
                HTTPStatus.BAD_REQUEST,
                f"Invalid request: {ex}",
            )

        if method != "POST":
            return await self._send_fault(
                writer, HTTPStatus.METHOD_NOT_ALLOWED, "Only POST is allowed."
            )

        if (
            self.rpc_paths is not None
            and path.partition("?")[0] not in self.rpc_paths
        ):
            return await self._send_fault(
                writer, HTTPStatus.NOT_FOUND, "No such path."
            )

        refusal = self._check_sender(headers)
        if refusal is not None:
            return await self._send_fault(writer, *refusal)

        if "transfer-encoding" in headers or length is None:
            # Chunked requests are not supported, as in the synchronous server
            return await self._send_fault(
                writer,
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required.",
            )

        if _exceeds(length, self.max_request_size):
            return await self._send_fault(
                writer,
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "Request too large.",
            )

        if _header_tokens(headers, "content-encoding") - {"", "identity"}:
            return await self._send_fault(
                writer,
                HTTPStatus.NOT_IMPLEMENTED,
                "Unsupported content encoding.",
            )

        if version != "HTTP/1.0" and "100-continue" in _header_tokens(
            headers, "expect"
        ):
            # The client waits for this interim response before sending the
            # body, which the checks above accept (RFC 9110, 10.1.1)
            writer.write(b"HTTP/1.1 100 Continue" + _HEADER_END)

        try:
            body = await asyncio.wait_for(
                reader.readexactly(length), self.timeout
            )
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            return False

        keep_alive = self.keep_alive and _keep_alive(version, headers)
        try:
            try:
                data = utils.from_bytes(body)
            except UnicodeDecodeError:
                # Sent by the peer: not a server error
                response = Fault(
                    -32700,
                    "Request is not UTF-8 text.",
                    config=self.json_config,
                ).response()
            else:
                response = await self.async_marshaled_dispatch(
                    data, self.dispatch_method
                )
            status = HTTPStatus.OK
        except asyncio.CancelledError:
            raise
        except Exception:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            fault = _server_error_fault(
                self.json_config, "handling the POST request"
            )
            response = fault.response()

        await self._send(writer, status, response, keep_alive)
        return keep_alive
