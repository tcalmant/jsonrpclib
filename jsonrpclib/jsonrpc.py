#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
============================
JSONRPC Library (jsonrpclib)
============================

This library is a JSON-RPC v.2 (proposed) implementation which
follows the xmlrpclib API for portability between clients. It
uses the same Server / ServerProxy, loads, dumps, etc. syntax,
while providing features not present in XML-RPC like:

* Keyword arguments
* Notifications
* Versioning
* Batches and batch notifications

Eventually, I'll add a SimpleXMLRPCServer compatible library,
and other things to tie the thing off nicely. :)

For a quick-start, just open a console and type the following,
replacing the server address, method, and parameters
appropriately.
>>> import jsonrpclib
>>> server = jsonrpclib.Server('http://localhost:8181')
>>> server.add(5, 6)
11
>>> server._notify.add(5, 6)
>>> batch = jsonrpclib.MultiCall(server)
>>> batch.add(3, 50)
>>> batch.add(2, 3)
>>> batch._notify.add(3, 5)
>>> batch()
[53, 5]

See https://github.com/tcalmant/jsonrpclib for more info.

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
import contextlib
import io
import logging
import os
import socket
import struct
import uuid

try:
    # Python 3
    # pylint: disable=F0401,E0611
    from http.client import HTTPConnection
    from urllib.parse import urlparse
    from xmlrpc.client import SafeTransport as XMLSafeTransport
    from xmlrpc.client import ServerProxy as XMLServerProxy
    from xmlrpc.client import Transport as XMLTransport
    from xmlrpc.client import _Method as XML_Method
except ImportError:
    # Python 2
    # pylint: disable=F0401,E0611
    from httplib import HTTPConnection  # type: ignore
    from urlparse import urlparse  # type: ignore
    from xmlrpclib import SafeTransport as XMLSafeTransport  # type: ignore
    from xmlrpclib import ServerProxy as XMLServerProxy  # type: ignore
    from xmlrpclib import Transport as XMLTransport  # type: ignore
    from xmlrpclib import _Method as XML_Method  # type: ignore

try:
    # Check GZip support
    import gzip
except ImportError:
    # Python can be built without zlib/gzip support
    # pylint: disable=C0103
    gzip = None  # type: ignore

# Library includes
import jsonrpclib.config
import jsonrpclib.utils as utils

# Protocol layer, re-exported for compatibility
from jsonrpclib.protocol import (  # noqa: F401
    AppError,
    Fault,
    Payload,
    ProtocolError,
    _check_response_id,
    _match_batch_responses,
    check_for_errors,
    dump,
    dumps,
    isbatch,
    isnotification,
    jdumps,
    jloads,
    load,
    loads,
)

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# Create the logger
_logger = logging.getLogger(__name__)

# Default maximum size of a response body, before and after decompression, in
# bytes (0 means unlimited)
MAX_RESPONSE_SIZE = 64 * 1024 * 1024

# Default maximum size of a gzip response body once decompressed, in bytes (0
# means unlimited): a small compressed body costs about 50 times its expanded
# size in memory once parsed. MAX_RESPONSE_SIZE applies too.
MAX_DECOMPRESSED_RESPONSE_SIZE = 10 * 1024 * 1024

# ------------------------------------------------------------------------------
# XMLRPClib re-implementations


def _redacted_host(host):
    """
    Hides the password of the credentials of a network location, which must
    not reach the logs

    :param host: A network location (user:password@host:port)
    :return: The network location, with the password replaced
    """
    credentials, sep, address = host.rpartition("@")
    if not sep:
        return host
    return "{0}:***@{1}".format(credentials.partition(":")[0], address)


def _invalid_response(ex):
    """
    Prepares the error raised for a response the client can't read: only the
    type of the exception, its message may quote the server data
    """
    return ProtocolError("Invalid response ({0})".format(type(ex).__name__))


def _parse_response(data, config):
    """
    Parses a response, raising a ProtocolError for any invalid content

    :param data: The response string
    :param config: A JSONRPClib Config instance
    :return: The parsed response
    """
    try:
        return loads(data, config)
    except ProtocolError:
        raise
    except Exception as ex:
        raise _invalid_response(ex)


def _checked(response, rpcid=None, config=None, key=None):
    """
    Checks a response (its ID if a configuration is given, then its error)
    and gives one of its entries: a malformed response, chosen by the
    server, raises a ProtocolError like an error response

    :param response: A parsed response
    :param rpcid: The ID of the request
    :param config: A JSONRPClib Config instance, to check the ID
    :param key: The entry to return (None: the response)
    :return: The response or its entry
    """
    try:
        if config is not None and config.check_response_id:
            _check_response_id(response, rpcid)
        check_for_errors(response)
        return response if key is None else response[key]
    except ProtocolError:
        raise
    except Exception as ex:
        raise _invalid_response(ex)


def _check_uri(parts):
    """
    Refuses a URI whose port is not a number, without quoting it: a password
    holding a raw "/", "#" or "?" ends the network location early, its first
    part is then read as the port

    :param parts: The result of urlparse() or urlsplit()
    :raise ValueError: Invalid URI
    """
    try:
        parts.port
    except ValueError:
        raise ValueError(
            "Invalid port in the URI: the special characters of the "
            "credentials must be percent-encoded"
        )


class TransportError(ProtocolError):
    """
    Transport error: a specialized protocol error
    """

    def __init__(self, url, errcode, errmsg, msg):
        """
        :param url: Target URL
        :param errcode: HTTP error code
        :param errmsg: HTTP error code description
        :param msg: Exception message
        """
        ProtocolError.__init__(self, url, errcode, errmsg, msg)

        self.url = url
        self.errcode = errcode
        self.errmsg = errmsg
        self.msg = msg

    def __repr__(self):
        return "<{} for {}: {} {}>".format(
            type(self).__name__, self.url, self.errcode, self.errmsg
        )


class JSONParser(object):
    """
    Default JSON parser
    """

    def __init__(self, target):
        """
        Associates the target loader to the parser

        :param target: a JSONTarget instance
        """
        self.target = target

    def feed(self, data):
        """
        Feeds the associated target with the given data
        """
        self.target.feed(data)

    @staticmethod
    def close():
        """
        Does nothing
        """


class JSONTarget(object):
    """
    Unmarshalls stream data to a string
    """

    def __init__(self):
        """
        Sets up the unmarshaller
        """
        self.data = []

    def feed(self, data):
        """
        Stores the given raw data into a buffer
        """
        # Store raw data as it might not contain whole wide-character
        self.data.append(data)

    def close(self):
        """
        Unmarshalls the buffered data
        """
        if not self.data:
            return ""
        else:
            # Use type to have a valid join (str vs. bytes)
            data = type(self.data[0])().join(self.data)
            try:
                # Convert the whole final string
                data = utils.from_bytes(data)
            except (TypeError, ValueError):
                # Try a pass-through
                pass

            return data


class TransportMixIn(object):
    """
    Just extends the XML-RPC transport where necessary.
    """

    # for Python 2.7 support
    _connection = None

    # List of non-overridable headers
    # Use the configuration to change the content-type
    readonly_headers = ("content-length", "content-type")

    # Timeout of the network operations, in seconds (None: platform default).
    # Not set by default: some legitimate calls last for minutes
    timeout = None

    # Maximum size of a response body, before and after decompression, in
    # bytes (0 means unlimited); None uses the value of MAX_RESPONSE_SIZE,
    # read at each response
    max_response_size = None

    # Maximum size of a gzip response body once decompressed, in bytes (0
    # means unlimited); None uses the value of MAX_DECOMPRESSED_RESPONSE_SIZE,
    # read at each response
    max_decompressed_response_size = None

    def __init__(self, config=jsonrpclib.config.DEFAULT, context=None):
        """
        Sets up the transport

        :param config: A JSONRPClib Config instance
        """
        # Store the configuration
        self._config = config

        # Store the SSL context
        self.context = context

        # Set up the user agent
        self.user_agent = config.user_agent

        # Additional headers: list of dictionaries
        self.additional_headers = []

        # Avoid a pep-8 error
        self.accept_gzip_encoding = True
        self.verbose = False

    def push_headers(self, headers):
        """
        Adds a dictionary of headers to the additional headers list

        The list is not protected against concurrent accesses: a transport,
        and therefore a ServerProxy, must be used by a single thread (see
        ``ServerProxy._additional_headers``).

        :param headers: A dictionary
        """
        self.additional_headers.append(headers)

    def pop_headers(self, headers):
        """
        Removes the given dictionary from the additional headers list.
        Also validates that given headers are on top of the stack

        :param headers: Headers to remove
        :raise AssertionError: The given dictionary is not on the latest stored
                               in the additional headers list
        """
        if self.additional_headers[-1] == headers:
            self.additional_headers.pop()
        else:
            raise AssertionError(
                "Headers to remove are not the top of the stack"
            )

    def emit_additional_headers(self, connection):
        """
        Puts headers as is in the request, filtered read only headers

        :param connection: The request connection
        :return: The dictionary of headers added to the connection
        """
        additional_headers = {}

        # Setup extra headers
        # (list of tuples, inherited from xmlrpclib.client.Transport)
        # Authentication headers are stored there
        try:
            extra_headers = self._extra_headers or []
        except AttributeError:
            # Not available this version of Python (should not happen)
            pass
        else:
            for key, value in extra_headers:
                additional_headers[key] = value

        # Prepare the merged dictionary
        for headers in self.additional_headers:
            additional_headers.update(headers)

        # Normalize keys and values
        additional_headers = dict(
            (str(key).lower(), str(value))
            for key, value in additional_headers.items()
        )

        # Remove forbidden keys
        for forbidden in self.readonly_headers:
            additional_headers.pop(forbidden, None)

        # Reversed order: in the case of multiple headers value definition,
        # the latest pushed has priority
        for key, value in additional_headers.items():
            connection.putheader(key, value)

        return additional_headers

    def single_request(self, host, handler, request_body, verbose=0):
        """
        Send a complete request, and parse the response.

        From xmlrpclib in Python 2.7

        :param host: Target host.
        :param handler: Target RPC handler.
        :param request_body: JSON-RPC request body.
        :param verbose: Debugging flag.
        :return: Parsed response.
        """
        connection = self.make_connection(host)
        if self.timeout is not None:
            # Also applies to a kept-alive connection
            connection.timeout = self.timeout
            if connection.sock is not None:
                connection.sock.settimeout(self.timeout)
        try:
            self.send_request(connection, handler, request_body, verbose)
            self.send_content(connection, request_body)

            response = connection.getresponse()
            if response.status == 200:
                self.verbose = verbose
                return self.parse_response(response)
        except Exception:
            # All unexpected errors leave connection in
            # a strange state, so we clear it.
            # Note: KeyboardInterrupt and SystemExit are let through, as
            # xmlrpc.client does, so that they keep interrupting the caller
            self.close()
            raise

        # Close the connection instead of reading the body, which the server
        # may make as large as it wants
        self.close()
        raise TransportError(
            _redacted_host(host) + handler,
            response.status,
            response.reason,
            response.msg,
        )

    def send_request(self, connection, handler, request_body, debug=0):
        """
        Send HTTP request.

        From xmlrpc.client in Python 3.4

        :param connection: Connection handle.
        :param handler: Target RPC handler (a path relative to host)
        :param request_body: The JSON-RPC request body
        :param debug: Enable debugging if debug is true.
        :return: An HTTPConnection.
        """
        if debug:
            connection.set_debuglevel(1)
        if self.accept_gzip_encoding and gzip:
            connection.putrequest("POST", handler, skip_accept_encoding=True)
            connection.putheader("Accept-Encoding", "gzip")
        else:
            connection.putrequest("POST", handler)

        return connection

    def send_content(self, connection, request_body):
        """
        Completes the request headers and sends the request body of a JSON-RPC
        request over a HTTPConnection

        :param connection: An HTTPConnection object
        :param request_body: JSON-RPC request body
        """
        # Convert the body first
        request_body = utils.to_bytes(request_body)

        # "static" headers
        connection.putheader("Content-Type", self._config.content_type)
        connection.putheader("Content-Length", str(len(request_body)))

        # Emit additional headers here in order not to override content-length
        additional_headers = self.emit_additional_headers(connection)

        # Add the user agent, if not overridden
        if "user-agent" not in additional_headers:
            connection.putheader("User-Agent", self.user_agent)

        connection.endheaders()
        if request_body:
            connection.send(request_body)

    def parse_response(self, response):
        """
        Reads and parses the body of a response, refusing it when it exceeds
        max_response_size, or max_decompressed_response_size once decompressed

        :param response: An HTTP response, or a file-like object
        :return: The unmarshalled response
        :raise ProtocolError: The response is too large
        """
        limit = self.max_response_size
        if limit is None:
            limit = MAX_RESPONSE_SIZE
        limit = limit or None

        def read(stream, limit):
            """
            Reads one byte more than the limit, to detect an excess (or a
            decompression bomb) without reading or expanding all of it
            """
            if limit is None:
                return stream.read()

            chunks = []
            size = limit + 1
            while size > 0:
                chunk = stream.read(min(size, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                size -= len(chunk)

            data = b"".join(chunks)
            if len(data) > limit:
                raise ProtocolError(
                    "Response larger than {0} bytes".format(limit)
                )
            return data

        data = read(response, limit)
        if (
            gzip is not None
            and hasattr(response, "getheader")
            and response.getheader("Content-Encoding", "") == "gzip"
        ):
            gzip_limit = self.max_decompressed_response_size
            if gzip_limit is None:
                gzip_limit = MAX_DECOMPRESSED_RESPONSE_SIZE
            limits = [x for x in (gzip_limit, limit) if x]
            gzip_limit = min(limits) if limits else None
            try:
                with contextlib.closing(
                    gzip.GzipFile(mode="rb", fileobj=io.BytesIO(data))
                ) as stream:
                    data = read(stream, gzip_limit)
            except (
                IOError,
                OSError,
                EOFError,
                struct.error,  # Truncated body, on Python 2.7
                gzip.zlib.error,
            ) as ex:
                raise ProtocolError(
                    "Invalid gzip response ({0})".format(type(ex).__name__)
                )

        if self.verbose:
            _logger.debug("body: %r", data)

        parser, target = self.getparser()
        parser.feed(data)
        parser.close()
        return target.close()

    @staticmethod
    def getparser():
        """
        Create an instance of the parser, and attach it to an unmarshalling
        object. Return both objects.

        :return: The parser and unmarshaller instances
        """
        target = JSONTarget()
        return JSONParser(target), target


class Transport(TransportMixIn, XMLTransport):
    """
    Mixed-in HTTP transport
    """

    def __init__(self, config):
        TransportMixIn.__init__(self, config)
        XMLTransport.__init__(self)


class SafeTransport(TransportMixIn, XMLSafeTransport):
    """
    Mixed-in HTTPS transport
    """

    def __init__(self, config, context):
        TransportMixIn.__init__(self, config, context)
        try:
            # Give the context to XMLSafeTransport, to avoid it setting the
            # context to None.
            # See https://github.com/tcalmant/jsonrpclib/issues/39
            XMLSafeTransport.__init__(self, context=context)
        except TypeError:
            # On old versions of Python (Pre-2014), the context argument
            # wasn't available
            XMLSafeTransport.__init__(self)


# ------------------------------------------------------------------------------


class UnixHTTPConnection(HTTPConnection):
    """
    Replaces the connect() method of HTTPConnection to use a Unix socket
    """

    def __init__(self, path, *args, **kwargs):
        """
        Constructs the HTTP connection.

        Forwards all given arguments except ``path`` to the constructor of
        HTTPConnection

        :param path: Path to the Unix socket
        """

        # Use localhost as the hostname since a HTTP/1.1 client MUST send a
        # 'Host:' header.
        HTTPConnection.__init__(self, "localhost", *args, **kwargs)
        self.path = path

    def connect(self):
        """
        Connects to the described server
        """
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # pylint: disable=protected-access
        if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class UnixTransport(TransportMixIn, XMLTransport):
    """
    Mixed-in HTTP transport over a UNIX socket
    """

    def __init__(self, config, path=None):
        """
        :param config: The jsonrpclib configuration
        :param path: Path to the Unix socket (overrides the host name later)
        """
        TransportMixIn.__init__(self, config)
        XMLTransport.__init__(self)
        # Keep track of the given path, if any
        self.__unix_path = os.path.abspath(path) if path else None

    def make_connection(self, host):
        """
        Connect to server.

        Return an existing connection if possible.
        This allows HTTP/1.1 keep-alive.

        Code copied from xmlrpc.client (Python 3)

        :param host: Target host (ignored if a path was given)
        :return A UnixHTTPConnection object
        """
        if self.__unix_path:
            host = self.__unix_path

        if self._connection and host == self._connection[0]:
            return self._connection[1]

        # create a HTTP connection object from a host descriptor
        path, self._extra_headers, _ = self.get_host_info(host)
        self._connection = host, UnixHTTPConnection(path)
        return self._connection[1]


# ------------------------------------------------------------------------------


class ServerProxy(XMLServerProxy):
    """
    Unfortunately, much more of this class has to be copied since
    so much of it does the serialization.
    """

    def __init__(
        self,
        uri,
        transport=None,
        encoding=None,
        verbose=0,
        version=None,
        headers=None,
        history=None,
        config=jsonrpclib.config.DEFAULT,
        context=None,
        timeout=None,
        max_response_size=None,
    ):
        """
        Sets up the server proxy

        :param uri: Request URI
        :param transport: Custom transport handler
        :param encoding: Specified encoding
        :param verbose: Log verbosity level
        :param version: JSON-RPC specification version
        :param headers: Custom additional headers for each request
        :param history: History object (for tests)
        :param config: A JSONRPClib Config instance
        :param context: The optional SSLContext to use
        :param timeout: Timeout of the network operations, in seconds
                        (default: the one of the transport)
        :param max_response_size: Maximum size of a response, in bytes, 0 for
                                  no limit (default: the one of the transport)
        """
        # Store the configuration
        self._config = config
        self.__version = version or config.version

        su = urlparse(uri)
        _check_uri(su)
        schema = su.scheme
        self.__host = su.netloc
        self.__handler = su.path
        self.__query_string = su.query

        use_unix = False
        if schema.startswith("unix+"):
            schema = schema[len("unix+") :]
            use_unix = True

        if schema not in ("http", "https"):
            _logger.error(
                "jsonrpclib only support http(s) URIs, not %s", schema
            )
            raise IOError("Unsupported JSON-RPC protocol.")

        if use_unix:
            unix_path = self.__handler
            self.__handler = "/"
        elif not self.__handler:
            # Not sure if this is in the JSON spec?
            self.__handler = "/"

        if transport is None:
            if use_unix:
                if schema == "http":
                    # In Unix mode, we use the path part of the URL (handler)
                    # as the path to the socket file
                    transport = UnixTransport(config=config, path=unix_path)
            elif schema == "https":
                transport = SafeTransport(config=config, context=context)
            else:
                transport = Transport(config=config)

            if transport is None:
                raise IOError(
                    "Unhandled combination: UNIX={}, protocol={}".format(
                        use_unix, schema
                    )
                )

        if timeout is not None:
            transport.timeout = timeout
        if max_response_size is not None:
            transport.max_response_size = max_response_size

        self.__transport = transport

        self.__encoding = encoding
        self.__verbose = verbose
        self.__history = history

        # Global custom headers are injected into Transport
        self.__transport.push_headers(headers or {})

    def _request(self, methodname, params, rpcid=None):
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
        response = self._run_request(request)
        if not response:
            # Only a notification goes unanswered
            raise ProtocolError("Empty response to a call.")
        return _checked(response, rpcid, self._config, "result")

    def _request_notify(self, methodname, params, rpcid=None):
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
        _checked(self._run_request(request, notify=True))

    def _run_request(self, request, notify=False):
        """
        Sends the given request to the remote server

        :param request: The request to send
        :param notify: Notification request flag (unused)
        :return: The response as a parsed JSON object
        """
        if self.__history is not None:
            self.__history.add_request(request)

        # Add the query string to the path
        if not self.__query_string:
            path_qs = self.__handler
        else:
            path_qs = "{}?{}".format(self.__handler, self.__query_string)

        response = self.__transport.request(
            self.__host, path_qs, request, verbose=self.__verbose
        )

        # Here, the XMLRPC library translates a single list
        # response to the single value -- should we do the
        # same, and require a tuple / list to be passed to
        # the response object, or expect the Server to be
        # outputting the response appropriately?

        if self.__history is not None:
            self.__history.add_response(response)

        if not response:
            return None
        else:
            return _parse_response(response, self._config)

    def __repr__(self):
        """
        String representation, without the password of the URL
        """
        # __class__: ServerProxy is an old-style class on Python 2.7
        return "<{0} for {1}{2}>".format(
            self.__class__.__name__,
            _redacted_host(self.__host),
            self.__handler,
        )

    # Before Python 3.8, xmlrpclib aliases __str__ to its own __repr__
    __str__ = __repr__

    def __getattr__(self, name):
        """
        Returns a callable object to call the remote service
        """
        if name.startswith("__") and name.endswith("__"):
            # Don't proxy special methods.
            raise AttributeError("ServerProxy has no attribute '%s'" % name)
        # Same as original, just with new _Method reference
        return _Method(self._request, name)

    def __close(self):
        """
        Closes the transport layer
        """
        self.__transport.close()

    def __call__(self, attr):
        """
        A workaround to get special attributes on the ServerProxy
        without interfering with the magic __getattr__

        (code from xmlrpclib in Python 2.7)
        """
        if attr == "close":
            return self.__close
        elif attr == "transport":
            return self.__transport

        raise AttributeError("Attribute {0} not found".format(attr))

    @property
    def _notify(self):
        """
        Like __getattr__, but sending a notification request instead of a call
        """
        return _Notify(self._request_notify)

    @contextlib.contextmanager
    def _additional_headers(self, headers):
        """
        Allows to specify additional headers, to be added inside the with
        block.
        Example of usage:

        >>> with client._additional_headers({'X-Test' : 'Test'}) as new_client:
        ...     new_client.method()
        ...
        >>> # Here old headers are restored

        The headers are pushed on a stack shared by every caller of this
        proxy, and every request sent while the block is entered carries the
        whole stack. Use one ServerProxy per thread: sharing one means the
        headers given here, credentials included, are also sent with the
        requests of the other threads.
        """
        self.__transport.push_headers(headers)
        try:
            yield self
        finally:
            # Always restore the previous headers, even if the code inside the
            # with block raised an error
            self.__transport.pop_headers(headers)


# ------------------------------------------------------------------------------


class _Method(XML_Method):
    """
    Some magic to bind an JSON-RPC method to an RPC server.
    """

    def __call__(self, *args, **kwargs):
        """
        Sends an RPC request and returns the unmarshalled result
        """
        if args and kwargs:
            raise ProtocolError(
                "Cannot use both positional and keyword "
                "arguments (according to JSON-RPC spec.)"
            )
        if args:
            return self.__send(self.__name, args)
        else:
            return self.__send(self.__name, kwargs)

    def __getattr__(self, name):
        """
        Returns a Method object for nested calls
        """
        if name == "__name__":
            return self.__name
        return _Method(self.__send, "{0}.{1}".format(self.__name, name))

    def __repr__(self):
        """
        Returns a string representation of the method
        """
        # Must use __class__ here because the base class is old-style.
        return "<{0} {1}>".format(self.__class__, self.__name)


class _Notify(object):
    """
    Same as _Method, but to send notifications
    """

    def __init__(self, request):
        """
        Sets the method to call to send a request to the server
        """
        self._request = request

    def __getattr__(self, name):
        """
        Returns a Method object, to be called as a notification
        """
        return _Method(self._request, name)


# ------------------------------------------------------------------------------
# Batch implementation


class MultiCallMethod(object):
    """
    Stores calls made to a MultiCall object for batch execution
    """

    def __init__(self, method, notify=False, config=jsonrpclib.config.DEFAULT):
        """
        Sets up the store

        :param method: Name of the method to call
        :param notify: Notification flag
        :param config: Request configuration
        """
        self.method = method
        self.params = []
        self.notify = notify
        self._config = config

    def __call__(self, *args, **kwargs):
        """
        Normalizes call parameters
        """
        if kwargs and args:
            raise ProtocolError(
                "JSON-RPC does not support both "
                + "positional and keyword arguments."
            )
        if kwargs:
            self.params = kwargs
        else:
            self.params = args

    def request(self, encoding=None, rpcid=None):
        """
        Returns the request object as JSON-formatted string
        """
        return dumps(
            self.params,
            self.method,
            version=2.0,
            encoding=encoding,
            rpcid=rpcid,
            notify=self.notify,
            config=self._config,
        )

    def __repr__(self):
        """
        String representation
        """
        return str(self.request())

    def __getattr__(self, method):
        """
        Updates the object for a nested call
        """
        self.method = "{0}.{1}".format(self.method, method)
        return self


class MultiCallNotify(object):
    """
    Same as MultiCallMethod but for notifications
    """

    def __init__(self, multicall, config=jsonrpclib.config.DEFAULT):
        """
        Sets ip the store

        :param multicall: The parent MultiCall instance
        :param config: Request configuration
        """
        self.multicall = multicall
        self._config = config

    def __getattr__(self, name):
        """
        Returns the MultiCallMethod to use as a notification
        """
        new_job = MultiCallMethod(name, notify=True, config=self._config)
        self.multicall._job_list.append(new_job)
        return new_job


class MultiCallIterator(object):
    """
    Iterates over the results of a MultiCall.
    Exceptions are raised in response to JSON-RPC faults
    """

    def __init__(self, results):
        """
        Sets up the results store
        """
        self.results = results

    @staticmethod
    def __get_result(item):
        """
        Checks for error and returns the "real" result stored in a MultiCall
        result.
        """
        return _checked(item, key="result")

    def __iter__(self):
        """
        Iterates over all results
        """
        for item in self.results:
            yield self.__get_result(item)

        # Since Python 3.7, we must return instead of raising a StopIteration
        # (see PEP-479)
        return

    def __getitem__(self, i):
        """
        Returns the i-th object of the results
        """
        return self.__get_result(self.results[i])

    def __len__(self):
        """
        Returns the number of results stored
        """
        return len(self.results)


def _batch_responses(server, responses, rpcids):
    """
    Checks the responses to a batch and orders them like its requests

    :param server: The proxy which sent the batch
    :param responses: The parsed response
    :param rpcids: The IDs of the requests, None for the notifications
    :return: The list of responses
    :raise ProtocolError: A single error answered the whole batch, or a
                          response doesn't match a request
    """
    if not responses:
        # Expected for a batch of notifications only: checked below
        responses = []

    if not isinstance(responses, utils.ListType):
        # A single error answers the whole batch (batch refused, unreadable)
        _checked(responses)
        raise ProtocolError("Batch response is not a list.")

    # The responses come from the server: the configuration of the proxy
    # tells whether to check them
    config = getattr(server, "_config", jsonrpclib.config.DEFAULT)
    if config.check_response_id:
        try:
            responses = _match_batch_responses(
                responses, [rpcid for rpcid in rpcids if rpcid is not None]
            )
        except ProtocolError:
            raise
        except Exception as ex:
            raise _invalid_response(ex)
    return responses


class MultiCall(object):
    """
    server -> a object used to boxcar method calls, where server should be a
    ServerProxy object.

    Methods can be added to the MultiCall using normal
    method call syntax e.g.:

    multicall = MultiCall(server_proxy)
    multicall.add(2,3)
    multicall.get_address("Guido")

    To execute the multicall, call the MultiCall object e.g.:

    add_result, address = multicall()
    """

    def __init__(self, server, config=jsonrpclib.config.DEFAULT):
        """
        Sets up the multicall

        :param server: A ServerProxy object
        :param config: Request configuration
        """
        self._server = server
        self._job_list = []
        self._config = config

    def _request(self):
        """
        Sends the request to the server and returns the responses

        :return: A MultiCallIterator object
        """
        if len(self._job_list) < 1:
            # Should we alert? This /is/ pretty obvious.
            return
        # Known IDs, to match the responses
        rpcids = [
            None if job.notify else str(uuid.uuid4()) for job in self._job_list
        ]
        request_body = "[ {0} ]".format(
            ",".join(
                job.request(rpcid=rpcid)
                for job, rpcid in zip(self._job_list, rpcids)
            )
        )
        responses = self._server._run_request(request_body)
        del self._job_list[:]
        return MultiCallIterator(
            _batch_responses(self._server, responses, rpcids)
        )

    @property
    def _notify(self):
        """
        Prepares a notification call
        """
        return MultiCallNotify(self, self._config)

    def __getattr__(self, name):
        """
        Registers a method call
        """
        new_job = MultiCallMethod(name, config=self._config)
        self._job_list.append(new_job)
        return new_job

    __call__ = _request


# These lines conform to xmlrpclib's "compatibility" line.
# Not really sure if we should include these, but oh well.
Server = ServerProxy
