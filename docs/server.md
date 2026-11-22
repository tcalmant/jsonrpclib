# Simple JSON-RPC Server

This is identical in usage (or should be) to the `SimpleXMLRPCServer` in the
Python standard library. Some of the differences in features are that it
obviously supports notification, batch calls, class translation (if left on),
etc.

:::{note}
The import line is slightly different from the regular
`SimpleXMLRPCServer`, since the `SimpleJSONRPCServer` is provided by the
`jsonrpclib` library.
:::

```python
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer

server = SimpleJSONRPCServer(('localhost', 8080))
server.register_function(pow)
server.register_function(lambda x,y: x+y, 'add')
server.register_function(lambda x: x, 'ping')
server.serve_forever()
```

To protect the server with SSL, use the following snippet:

```python
import ssl
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer

# Setup the SSL socket
server = SimpleJSONRPCServer(
    ('localhost', 8080), bind_and_activate=False)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(certfile='server.pem')
# The handshake is then made by the request handler, within its timeouts:
# made by accept(), a silent client would block the server
server.socket = context.wrap_socket(
    server.socket, server_side=True, do_handshake_on_connect=False)
server.server_bind()
server.server_activate()

# ... register functions

# Start the server
server.serve_forever()
```

```{note}
`ssl.wrap_socket()`, which this snippet used to rely on, was removed in
Python 3.12.
On Python 2.7, use `ssl.PROTOCOL_TLSv1_2` instead of
`ssl.PROTOCOL_TLS_SERVER`, which doesn't exist there.
```

Clients then connect using an `https://` URL.
A custom SSL context can be given to `ServerProxy` with the `context`
argument, *e.g.* to trust a self-signed certificate:

```python
import ssl

import jsonrpclib

context = ssl.create_default_context(cafile='server-cert.pem')
client = jsonrpclib.ServerProxy('https://localhost:8080', context=context)
```

## Maximum Request Size

The request handler supports limiting the maximum accepted request body size
through `MAX_REQUEST_SIZE`.

The default value is 10 MiB; `0` means **unlimited**. The module value is
read at each request, unless the request handler overrides it.

To configure a limit for one server, subclass
`SimpleJSONRPCRequestHandler` and override `max_request_size`:

```python
from jsonrpclib.SimpleJSONRPCServer import (
    SimpleJSONRPCRequestHandler,
    SimpleJSONRPCServer,
)


class LimitedRequestHandler(SimpleJSONRPCRequestHandler):
    # Limit request body to 1 MiB
    max_request_size = 1024 * 1024


server = SimpleJSONRPCServer(
    ('localhost', 8080), requestHandler=LimitedRequestHandler)
```

When the `Content-Length` header exceeds the limit, the server responds with
`HTTP 413` (`Request Entity Too Large`) before reading the body, then closes
the connection: a client still sending its body usually sees its connection
reset instead.

A request compressed with `gzip` (`Content-Encoding: gzip`) is refused with
`HTTP 415`: no client of this library compresses its requests, and a small
compressed body can expand up to the limit, which costs the server about 50
times that size in memory once parsed. Set `accept_gzip_requests = True` in a
handler subclass to accept them; a body whose decompressed size exceeds the
limit then gets the `HTTP 413` (`HTTP 400` beyond 20 MiB, where the standard
library stops decompressing).

A batch, or a `system.multicall`, of more than
`jsonrpclib.SimpleJSONRPCServer.MAX_BATCH_SIZE` calls (a module constant: 1000
by default, `0` means unlimited) is refused as a whole with the error -32600.
`SimpleJSONRPCDispatcher` reads it at each request, even when used on its own,
once `jsonrpclib.SimpleJSONRPCServer` is imported.
A `system.multicall` can't be an entry of a batch nor a call of another
`system.multicall` (error -32600 for that entry or call): as each level is
bounded separately, a request could run their product.

Requests are also required to be framed, as their body cannot be read
otherwise: a request without a `Content-Length` is answered with `HTTP 411`
(`Length Required`), and one with an unusable value (not a number, or a
negative one) with `HTTP 400` (`Bad Request`).

## Requests from web pages and idle clients

A web page can make the browser of its visitor send requests to any server it
can reach, `localhost` included. To refuse them, the request handler answers:

- `HTTP 415` when the `Content-Type` of the request is not in
  `allowed_content_types` (`application/json`, `application/json-rpc`,
  `application/jsonrequest`) nor the one of the configuration: a web page can
  only send those types after a CORS preflight request, which the server
  refuses;
- `HTTP 403` when the request has an `Origin` header (browsers send one with
  every `POST`) which is not in `allowed_origins` (empty by default);
- `HTTP 403` when `allowed_hosts` is set and the `Host` header is not in it
  (compared without case), is missing or is given several times, against DNS
  rebinding. Its values are the `Host` headers as clients send them, port
  included (`localhost:8080`).

The entries of `allowed_content_types` are lowercase media types, without
parameters.

The handler also sets a timeout of 30 seconds (`timeout`) on the operations of
the client socket, so that an idle client can't hold the server, and a
deadline of 30 seconds (`request_timeout`) to receive the whole request,
against a client sending it one byte at a time. With `PooledJSONRPCServer`,
this deadline starts when the connection is accepted: the wait for a free
thread counts. A connection whose deadline passed in the queue is served only
if its request is already waiting, with at least the socket timeout, and
closed otherwise (always, without a socket timeout). The call of the method is
not limited.

These timeouts don't make the servers resist a flood of connections: each one
holds a thread while it waits for its request, up to `timeout`. With the 30
threads and the 30 seconds of a default `PooledJSONRPCServer`, a client
opening one idle connection per second keeps every thread busy, and a single
one blocks `SimpleJSONRPCServer`. Expose them to untrusted clients behind a
proxy which limits the connections per client.

Override these attributes in a subclass of `SimpleJSONRPCRequestHandler`;
`None` disables a check:

```python
class LocalRequestHandler(SimpleJSONRPCRequestHandler):
    allowed_hosts = ("localhost:8080", "127.0.0.1:8080")
    allowed_origins = ("https://app.example.com",)
```

Accepting an origin doesn't make the server usable from a web page: the
server doesn't answer the CORS preflight requests a page sends before a JSON
`POST`. Put the server behind a web server which handles CORS for that.

`CGIJSONRPCRequestHandler` (Python < 3.15) has none of these HTTP checks: the
web server in front of it must apply them.

An invalid request is quoted back in its error up to
`Config.max_echoed_request_size` characters (256 by default), but not in the
logs, as it may hold secrets. The error of a request which can't be parsed or
translated only gives the type of the exception, besides the messages of the
class translation: the message of a JSON library or of a constructor goes to
the logs, unless `Config(send_exception_details=True)`.

## A note on logging

`jsonrpclib-pelix` uses the `logging` module from the standard Python
library to trace warnings and errors, but doesn't set it up.
As a result, you have to configure the Python logging to print out traces.

The easiest way to do it is to add those lines at the beginning of your code:

```python
import logging
logging.basicConfig()
```

More information can be found in the
[logging documentation page](https://docs.python.org/3/library/logging.html).

## Notification Thread Pool

By default, notification calls are handled in the request handling thread.
It is possible to use a thread pool to handle them, by giving it to the server
using the `set_notification_pool()` method:

```python
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer
from jsonrpclib.threadpool import ThreadPool

# Setup the thread pool: between 0 and 10 threads
pool = ThreadPool(max_threads=10, min_threads=0)

# Don't forget to start it
pool.start()

# Setup the server
server = SimpleJSONRPCServer(('localhost', 8080))
server.set_notification_pool(pool)

# Register methods
server.register_function(pow)
server.register_function(lambda x,y: x+y, 'add')
server.register_function(lambda x: x, 'ping')

try:
    server.serve_forever()
finally:
    # Stop the thread pool (let threads finish their current task)
    pool.stop()
    server.set_notification_pool(None)
```

## Threaded server

It is also possible to use a thread pool to handle clients requests, using the
`PooledJSONRPCServer` class.
By default, this class uses pool of 0 to 30 threads. A custom pool can be given
with the `thread_pool` parameter of the class constructor.

The notification pool and the request pool are different: by default, a server
with a request pool doesn't have a notification pool.

```python
from jsonrpclib.SimpleJSONRPCServer import PooledJSONRPCServer
from jsonrpclib.threadpool import ThreadPool

# Setup the notification and request pools
notification_pool = ThreadPool(max_threads=10, min_threads=0)
request_pool = ThreadPool(max_threads=50, min_threads=10)

# Don't forget to start them
notification_pool.start()
request_pool.start()

# Setup the server
server = PooledJSONRPCServer(
    ('localhost', 8080), thread_pool=request_pool)
server.set_notification_pool(notification_pool)

# Register methods
server.register_function(pow)
server.register_function(lambda x,y: x+y, 'add')
server.register_function(lambda x: x, 'ping')

try:
    server.serve_forever()
finally:
    # Stop the thread pools (let threads finish their current task)
    request_pool.stop()
    notification_pool.stop()
    server.set_notification_pool(None)
```

## Unix Socket

To start a server listening on a Unix socket, you will have to use the
following snippet:

```python
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer
import os
import socket

# Set the path to the socket file
socket_name = "/tmp/my_socket.socket"

# Ensure that the file doesn't exist yet (or an error will be raised)
if os.path.exists(socket_name):
    os.remove(socket_name)

try:
    # Start the server, indicating the socket family
    # The server will force some flags when in Unix socket mode
    # (no log request, no reuse address, ...)
    srv = SimpleJSONRPCServer(
        socket_name, address_family=socket.AF_UNIX)

    # ... register methods to the server
    # Run the server
    srv.serve_forever()
except KeyboardInterrupt:
    # Shutdown the server gracefully
    srv.shutdown()
    srv.server_close()
finally:
    # You should clean up after the server stopped
    os.remove(socket_name)
```

This feature is tested on Linux during GitHub CI builds. It also has
been tested on Windows Subsystem for Linux (WSL) on Windows 10 1809.

This feature is not available on "pure" Windows, as it doesn't provide
the `AF_UNIX` address family.

## Dispatching from another framework

```{versionadded} 1.3
```

The dispatcher does no I/O: a servlet of another HTTP framework, or any other
transport, can give it the requests it received. `SimpleJSONRPCDispatcher`
provides the steps of the handling of a request, and their sequence:

| Method | Gives |
|---|---|
| `load_request(data)` | a `(request, fault)` tuple: the parsed request, or the `Fault` (`-32700`) to send back |
| `unmarshaled_dispatch(request, dispatch_method=None)` | the response dictionary (or list of, for a batch), or `None` when nothing must be answered (notification, batch of notifications) |
| `dump_response(response)` | the response string, empty for `None` |
| `marshaled_dispatch(data, dispatch_method=None, path=None)` | the three steps in a row: the response string |

`data` is the text of the request: reading the body, limiting its size,
checking its headers and decoding it is the job of the framework, which also
chooses the HTTP status (`SimpleJSONRPCRequestHandler` answers `200`, with
an empty body for a notification). `dispatch_method` is a callable
`(method, params)` called instead of the registered functions and instance
(the hook of Pelix/iPOPO Remote Services). The request may be copied or
rebuilt between the steps, to convert another format for example:

```python
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCDispatcher

dispatcher = SimpleJSONRPCDispatcher()
dispatcher.register_function(pow)


def handle(body):
    request, fault = dispatcher.load_request(body.decode("utf-8"))
    if fault is not None:
        return dispatcher.dump_response(fault.dump())

    # ... convert the request from another format here
    response = dispatcher.unmarshaled_dispatch(request)
    # ... and the response to it
    return dispatcher.dump_response(response)
```

These methods are entry points: each one calls the private method of the same
name (`_parse_request()` for `load_request()`, `_marshal_response()` for
`dump_response()`), which subclasses keep overriding. Overriding a public
method doesn't change the others. `jsonrpclib.aio.AsyncJSONRPCDispatcher`
adds `async_unmarshaled_dispatch()` and `async_marshaled_dispatch()`, whose
dispatch method may return an awaitable: use them with this dispatcher, as
the synchronous ones don't await the coroutine functions it accepts.
