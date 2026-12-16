# asyncio Client and Server

The `jsonrpclib.aio` module provides an asynchronous client and server, built
on the asyncio streams of the standard library. It requires **Python 3.7 or
later** and is never imported by the rest of the library: import it explicitly.
The messages, their validation and the error codes are the same as with the
synchronous client and server, which it can talk to in both directions.

## Client

`AsyncServerProxy` mirrors `ServerProxy`: each call returns a coroutine.

```python
import asyncio
from jsonrpclib.aio import AsyncMultiCall, AsyncServerProxy

async def main():
    async with AsyncServerProxy("http://localhost:8080", timeout=10) as proxy:
        print(await proxy.add(5, 6))
        print(await proxy.greet(name="world"))

        # Notification: no result is expected
        await proxy._notify.log("done")

        # Batch
        batch = AsyncMultiCall(proxy)
        batch.add(1, 2)
        batch._notify.log("batch")
        batch.add(3, 4)
        print(list(await batch()))

asyncio.run(main())
```

The constructor accepts the `version`, `headers`, `config` and `encoding`
arguments of `ServerProxy`, plus:

- `context`: the `ssl.SSLContext` to use with `https://` URIs (by default,
  `ssl.create_default_context()`);
- `timeout`: the maximum duration of a call in seconds (by default
  `jsonrpclib.aio.DEFAULT_TIMEOUT`, 30, `None` for no limit). A call which
  takes longer raises `asyncio.TimeoutError`;
- `max_response_size`: the maximum size of a response body, in bytes (by
  default `jsonrpclib.aio.MAX_RESPONSE_SIZE`, 10 MiB, `0` or `None` for no
  limit). A larger response raises a `ProtocolError`, and so does a
  truncated or malformed body.

The module constants are read when the proxy is created.

Calls made through a proxy are sent one at a time, over a single kept-alive
HTTP/1.1 connection: use one proxy per concurrent flow of calls. A response
with a status other than 200 raises a `TransportError`. The connection is
closed by `await proxy._close()` or when leaving the `async with` block; the
leading underscore keeps `proxy.close()` available as a remote method.
Credentials given in the URI (`http://user:password@host/`) are sent as Basic
authentication, as `ServerProxy` does.

As with `ServerProxy`, a response whose ID doesn't match the one of its
request raises a `ProtocolError`, and the responses of an `AsyncMultiCall`
batch are matched by ID, whatever their order (`Config(check_response_id=False)`
disables both).

A kept-alive connection which the server closed while it was idle is
replaced before the next call is sent. When the server closes the connection
after receiving a call, without answering, the call raises a
`ProtocolError`: the server may have executed it. With
`retry_on_disconnect=True`, the proxy sends the call again once, on a new
connection, as `xmlrpc.client` does: a call executed before the connection
dropped is then executed twice, so only enable it for idempotent methods.

## Server

`AsyncJSONRPCServer` is a dispatcher like `SimpleJSONRPCServer`: register
plain functions, coroutine functions or an instance. The result of a method is
awaited when it is awaitable.

A plain (synchronous) function is called on the event loop: while it runs, the
loop blocks and no other client is served. Register coroutine functions, or
move blocking work to a thread with `loop.run_in_executor()`.
Parsing a request, and converting its parameters with `use_annotations`, run
on the loop too: a request of 10 MiB holding a list of integers costs a few
seconds of conversion (see {doc}`class_translation` for its bounds). Lower
`max_request_size` on a server exposed to untrusted clients.

```python
import asyncio
from jsonrpclib.aio import AsyncJSONRPCServer

async def slow_add(a, b):
    await asyncio.sleep(1)
    return a + b

async def main():
    server = AsyncJSONRPCServer(("localhost", 8080))
    server.register_function(pow)
    server.register_function(slow_add, "add")
    await server.serve_forever()

asyncio.run(main())
```

It can also be used as an async context manager (`async with server:` starts
it and closes it), or with `await server.start()` and `await server.close()`.
Closing the server also ends the connections of its clients.

The constructor accepts the `encoding` and `config` arguments of
`SimpleJSONRPCServer`, plus:

- `ssl_context`: an `ssl.SSLContext` to serve HTTPS;
- `max_request_size`: the maximum size of a request body, in bytes (by
  default `jsonrpclib.aio.MAX_REQUEST_SIZE`, 10 MiB, read when the server is
  created, `0` or `None` for no limit). A larger request gets a `413`
  response without being read;
- `timeout`: the maximum wait for each read from a client, and for the client
  to take each response, in seconds (by default
  `jsonrpclib.aio.DEFAULT_TIMEOUT`, 30, read when the server is created),
  which is also the idle time of a kept-alive connection;
- `keep_alive`: set it to `False` to close each connection after a response;
- `dispatch_method`: a callable `(method_name, params)` replacing the method
  lookup, as the `dispatch_method` argument of `_marshaled_dispatch()`. It may
  return an awaitable.

The server only accepts `POST` requests with a `Content-Length` header, on the
paths listed in `rpc_paths` (`/` and `/RPC2`, `None` accepts every path).
As the synchronous request handler, it refuses the requests a web page could
send without its consent: a `Content-Type` other than `application/json`,
`application/json-rpc`, `application/jsonrequest` or the one of the
configuration gets a `415` response, an `Origin` header not listed in
`allowed_origins` (empty by default) a `403`, and so does a `Host` header not
listed in `allowed_hosts` (`None` by default: no check). Set these attributes
on a subclass or on the server before starting it; `None` disables a check.
Chunked and compressed request bodies are refused. The number of concurrent
connections is not limited: put the server behind a proxy which limits them
if it is exposed to untrusted clients. A method may call `await server.close()`:
its own response is still sent. The calls of a batch are
made one after the other, in their order in the batch, and notifications are
answered once their method has returned: the notification thread pool of the
synchronous server does not apply here. `register_multicall_functions()`
raises `NotImplementedError`: `system.multicall` would not await the
coroutine functions, use JSON-RPC 2.0 batches instead. A batch of more than
`jsonrpclib.aio.MAX_BATCH_SIZE` requests (default 1000, `0` means unlimited,
read at each request) is refused as a whole with the error -32600.

The asyncio dispatcher runs its own dispatch loop: it doesn't call
`_marshaled_dispatch()`, `_unmarshaled_dispatch()` or
`_marshaled_single_dispatch()`. Overriding them in a subclass of
`AsyncJSONRPCServer` doesn't change how a call is dispatched; override
`_async_single_dispatch()` or `_dispatch()`, or give a `dispatch_method`,
instead. Overriding `_unmarshaled_dispatch()` or
`_marshaled_single_dispatch()` still turns off the deferred class
translation, as for the synchronous dispatcher (see {doc}`class_translation`):
`jsonclass` translates the request on load, before the annotations can
choose the classes.
