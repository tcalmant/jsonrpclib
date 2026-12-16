# Release Notes

## 1.3

:Release Date: Unreleased

This release includes the fixes and changes of
[1.2.1](https://jsonrpclib-pelix.readthedocs.io/en/latest/changelog.html#release-1-2-1).
The entries below only describe what is specific to 1.3.

### Security

- **Requests from web pages.** The asyncio server applies the same checks of
  the `Content-Type`, `Origin` and `Host` headers as the synchronous one.
- **Size limits.** The asyncio server refuses a batch of more than
  `jsonrpclib.aio.MAX_BATCH_SIZE` requests (1000, `0` for unlimited): the
  setting of `SimpleJSONRPCServer` does not apply to it.
- **Private attributes.** The fields of a dataclass whose name starts with an
  underscore are neither sent nor set, by name or by position, unless
  `Config(allow_private_attributes=True)`.
- **Hash collisions.** With `use_annotations`, a set, or a dictionary whose
  keys are converted to another type than `str`, holding more than
  `typed.MAX_HASH_COLLISIONS` (64) distinct values of the same hash is
  refused (`-32602`): integer and `Decimal` hashes are not randomized, and
  building it took a time quadratic in its size.
- **Recursive unions.** With `use_annotations`, a recursive union (a tree of
  dataclasses, for example) retried each failed member at every level of the
  value: within the conversion budget, a request of a few dozen kilobytes
  cost seconds of CPU, the time growing with the square of its size. A union
  now tries each member at most once per value during a call.
- **Pydantic models.** Pydantic builds the sets and dictionaries of a model
  itself: with `use_annotations`, the value given to a model is now checked
  for the same hash collisions first. The other limits of the conversion
  don't apply to a model (see {doc}`class_translation`).
- **Flags.** The standard library keeps the object a `Flag` or `IntFlag`
  class builds for each value, without limit. A flag, given as a parameter
  with `use_annotations` or registered for `jsonclass`, now only accepts the
  combinations of the values of its members, and builds at most
  `jsonclass.MAX_FLAG_COMBINATIONS` (128) new ones: beyond, only the known
  combinations are accepted.
- **asyncio client memory.** `AsyncServerProxy` kept each part of a response
  read in pieces (chunked, or sent slowly) as a separate object: a response
  in one-byte chunks cost about 85 times `max_response_size` in memory. The
  body is now read into a single buffer.
- **Credentials in the URI.** `AsyncServerProxy` applies the check of 1.2.1:
  a URI whose password holds a raw `/`, `?` or `#` is refused with a
  `ValueError`, which no longer quotes the password.
- **Decimal exponents.** The annotations ignored a
  `jsonclass.MAX_DECIMAL_EXPONENT` set lower than 4300: the lower of the two
  bounds applies.
- **asyncio settings.** `jsonrpclib.aio.MAX_REQUEST_SIZE`,
  `MAX_RESPONSE_SIZE` and `DEFAULT_TIMEOUT` were read when the module was
  imported: setting them afterwards was silently ignored. They are now read
  when the server or the proxy is created.

### Changes

- **Refused requests are logged.** The synchronous request handler and the
  asyncio server log a warning for each request they refuse before reading
  it (`403`, `411`, `413`, `415`...), with the address of the client, the
  status and its reason, never the headers of the request.
- **Invalid responses.** `ServerProxy`, `MultiCall`, `AsyncServerProxy` and
  `AsyncMultiCall` raise a `ProtocolError` (`Invalid response (<type>)`) for
  a response they can't read (invalid JSON or UTF-8, a value which is not a
  response, a malformed error, a refused `__jsonclass__` entry, too deep),
  instead of letting a `TypeError`, `ValueError`, `KeyError`, `IndexError`
  or `RecursionError` escape. `check_for_errors()` itself is unchanged.
- `orjson` is no longer used, even when installed: it differs from the other
  libraries (integers beyond 64 bits read as floats, NaN written as `null`,
  versions before 3.6.6 abort on some invalid input). `jsonlib.OrJsonHandler`
  is removed.
- The protocol layer is separated from the I/O: `jsonrpclib.protocol` (message
  model, encoding) and `jsonrpclib.dispatcher` (validation, method resolution
  and call). `jsonrpclib.jsonrpc` and `jsonrpclib.SimpleJSONRPCServer`
  re-export every moved name, and the dispatcher still logs under
  `jsonrpclib.SimpleJSONRPCServer`. Replacing `jsonrpc.jdumps` or
  `jsonrpc.jloads` no longer changes `dumps()` and `loads()`: they live in
  `jsonrpclib.protocol`. A `Fault` dumped with class translation is now named
  `jsonrpclib.protocol.Fault`.
- The `jsonclass` and `jsonlib` attributes of `jsonrpclib.jsonrpc` are
  removed: import those modules directly.
- `Config.max_echoed_request_size` (256 characters) sets the part of an
  invalid request quoted in an error;
  `SimpleJSONRPCServer.MAX_ECHOED_REQUEST_SIZE` is deprecated, but a changed
  value still applies.

### Added

- New `jsonrpclib.aio` module (Python 3.7+, not imported by `jsonrpclib`): an
  asyncio client (`AsyncServerProxy`, `AsyncMultiCall`) and HTTP server
  (`AsyncJSONRPCServer`, coroutine functions accepted), with the same checks
  as the synchronous ones, response IDs included, but its own limits: the
  client defaults to a 10 MiB response and a 30 s timeout, and the server
  refuses compressed bodies, has no deadline for a whole request and no
  `system.multicall` (`register_multicall_functions()` raises
  `NotImplementedError`). See {doc}`asyncio`.
- `Config.use_annotations` (default `False`, Python 3.8+): the server converts
  and checks the parameters of each call against the annotations of the
  function (dataclasses, `Enum`, `Decimal`, Pydantic models, generic
  containers, `Optional`, `Union`, `Literal`, strict primitives). The server
  chooses the class, not the peer; a mismatch is answered with `-32602`.
  With `use_jsonclass` too, the class translation is applied per call, once
  the method is known. The message of an exception raised by the constructor
  of a class, its `__post_init__` or a converter is only logged, and sent
  only with `Config(send_exception_details=True)`.
  `Config.converters` registers a conversion per class,
  and `jsonrpclib.typed.convert()` applies it on the client side. Parameters
  which don't bind to the signature are refused (a decorator declares its own
  in `__signature__`). A call converts at most ten times as many values and
  keys as its parameters hold, plus 100. A `Decimal` has at most
  `typed.MAX_DECIMAL_DIGITS` digits and an exponent within
  `typed.MAX_DECIMAL_EXPONENT` (4300 each, no `None`). See
  {doc}`class_translation`.
- Dataclasses are serialized as the dictionary of their fields, in the
  `__jsonclass__` entry with class translation, as a plain dictionary
  otherwise. Without class translation, a value nested beyond the recursion
  limit is given as is to the JSON library, as in 1.2.
- Public entry points for other transports: `load_request()`,
  `unmarshaled_dispatch()`, `dump_response()` and `marshaled_dispatch()` on
  `SimpleJSONRPCDispatcher`, and their `async_` counterparts on the asyncio
  dispatcher.

### Fixed

- `jsonclass.load()` leaves the received dictionary unchanged when a
  translation fails, and returns the objects already built as they are.
- With `cjson`, non-ASCII strings are decoded as UTF-8, not Latin-1.
- A failing custom `dispatch_method` answers with the ID of the request, and
  notifications are never answered.

(release-1.2.1)=

## 1.2.1

:Release Date: 2026-12-02

### Security

Most of these fixes change a default behaviour: each entry names the setting,
if any, which restores the previous one.

- **Server: requests from web pages refused.** A web page could make a browser
  call a server it reaches (often on `localhost`) with a `text/plain` request,
  or read the answers after a DNS rebinding. The request handler now answers
  `HTTP 415` to a `Content-Type` other than `application/json`,
  `application/json-rpc`, `application/jsonrequest` or the configured one, and
  `HTTP 403` to a request with an `Origin` header. The new `allowed_hosts`
  (default `None`, no check) lists the accepted `Host` headers, compared
  without case; a request with no or several `Host` headers is then refused.
  Adjust them with the `allowed_content_types`, `allowed_origins` and
  `allowed_hosts` attributes of a handler subclass (`None` disables a check;
  a single string is one value).
- **Server: timeouts.** A silent or slow client blocked `SimpleJSONRPCServer`
  forever. The handler now has a socket timeout of 30 seconds (`timeout`) and
  the whole request must arrive within 30 seconds (`request_timeout`), `None`
  disabling either; with `PooledJSONRPCServer`, the wait for a free thread
  counts: a connection whose deadline passed in the queue is served only if
  its request is already waiting, with at least the socket timeout, and
  closed otherwise (with a warning in the logs). The call itself is not
  limited. These timeouts don't make the servers resist a flood of idle
  connections, each one holding a thread up to `timeout`: see the
  documentation of the server. The TLS snippet of the documentation now
  leaves the handshake to the handler (`do_handshake_on_connect=False`).
- **Server: size limits.** The module constant
  `jsonrpclib.SimpleJSONRPCServer.MAX_REQUEST_SIZE` defaults to 10 MiB, is
  read at each request (`max_request_size` of a handler subclass, `0` for
  unlimited). A
  client still sending a larger body usually sees its connection reset
  rather than the `HTTP 413`. A batch, or a `system.multicall`, of more than
  `jsonrpclib.SimpleJSONRPCServer.MAX_BATCH_SIZE` calls (a module constant:
  1000, `0` for unlimited) is refused with `-32600`, as is a
  `system.multicall` in a batch or in another `system.multicall`: a request
  of 10 MiB could run 270 000 calls.
- **Server: compressed requests refused.** A `gzip` request of 10 KB could
  expand to 10 MiB, about 500 MiB of memory once parsed. The handler now
  answers `HTTP 415` to a `Content-Encoding: gzip` request: no client of this
  library sends one. `accept_gzip_requests = True` in a handler subclass
  accepts them, their decompressed body bounded by the size limit.
- **NaN and Infinity refused.** They are not JSON and pass any
  comparison-based check. They are refused when loading (`-32700` on the
  server) and when dumping (`ValueError`), as are the non-finite `Decimal`
  values (and, without class translation, those no float can hold).
  `Config(allow_nan=True)` accepts them, as far as the JSON library does, and
  skips their check, which makes `dumps` and `loads` up to about 4 times
  slower on large messages. A `Decimal` received with an exponent beyond plus
  or minus `jsonclass.MAX_DECIMAL_EXPONENT` (4300, `None` for unlimited) is
  refused when loading.
- **Big numbers on older Python versions.** Python 2.7, 3.6, and 3.7 to 3.10
  before their security releases of September 2022, don't bound the digits of
  integers, whose conversion is quadratic: one integer of a million digits
  cost about 4 seconds of CPU. On these versions only, an integer (with the
  standard `json` library or `simplejson`) or a `Decimal` of more than
  `jsonlib.MAX_DIGITS` digits (4300, as Python does since, `None` for
  unlimited), or built from a longer text, is refused when loading.
- **Client: response limits.** A response larger than 64 MiB, before or after
  `gzip` decompression, raises a `ProtocolError` (`max_response_size`
  argument of `ServerProxy` or `jsonrpc.MAX_RESPONSE_SIZE`, `0` for
  unlimited). Once decompressed, a `gzip` response is also refused beyond
  10 MiB (`jsonrpc.MAX_DECOMPRESSED_RESPONSE_SIZE` or the
  `max_decompressed_response_size` attribute of the transport, `0` for
  unlimited): a 65 KB body could cost the client about 4 GB. The body of an
  HTTP error is no longer read. The new `timeout` argument of `ServerProxy`
  defaults to `None`: the default socket timeout (none, unless
  `socket.setdefaulttimeout()` was called). An empty response to a call
  raises a `ProtocolError`.
- **Client: response IDs checked.** A response whose ID doesn't match its
  request raises a `ProtocolError`, and the responses of a `MultiCall` are
  matched by ID, not by position; an empty response to a `MultiCall` of calls
  is refused. An error with a `null` ID, sent by a server which could not
  read the request, is accepted. `Config(check_response_id=False)` restores
  the previous behaviour.
- **Private attributes.** `jsonclass` no longer sends (unless `_serialize`
  returns them) nor sets the attributes whose name starts with an underscore
  (`__dict__` included).
  `Config(allow_private_attributes=True)` restores the previous behaviour.
- **Server secrets.** The message of an exception raised by the constructor
  of a registered class is logged, no longer quoted to the peer (it gets the
  type of the exception, or `Error instantiating <class>` for a
  `TypeError`); so is the message of the JSON library for a syntax error.
  `Config(send_exception_details=True)` quotes them again. An invalid request
  is no longer quoted in the logs (its error still quotes it to the peer): it
  may hold a password. A `TypeError` raised inside a method, a decorated one
  given wrong arguments included, is a server error (`-32603`) detailed in
  the logs, no longer an invalid-parameters error quoting it: no setting
  restores the `-32602`, and `Config(send_exception_details=True)` only adds
  its text. A failing call of a `system.multicall`
  gets a `faultCode`/`faultString` dictionary with the error of a direct call,
  no longer the text of its exception nor a `Fault` object (an
  `xmlrpclib.Fault` raised by the `_dispatch` of an instance is still given
  as is). The password of a `ServerProxy` URL no longer appears in its
  representation nor in `TransportError`. A URL whose password holds a raw
  `/`, `#` or `?` (which must be percent-encoded) is refused with a
  `ValueError` when the proxy is created, instead of failing at its first
  call.
- **Custom `_dispatch` bypass.** An `AttributeError` raised by the `_dispatch`
  of a registered instance made the server call the method directly,
  bypassing its allow list. The method is now unknown (`-32601`, the answer
  the client got).
- **Robustness.** A request ID which the class translation turned into an
  object (a `__jsonclass__` dictionary) is refused (`-32600`): it made the
  whole response fail after the calls ran. Any other JSON value is accepted,
  as before. A request nested beyond the stack, or not valid
  UTF-8, is answered with an error instead of escaping the dispatcher. The
  names given by the peer are bounded in the error messages, and escaped in
  the logs.
- **CGI.** `CGIJSONRPCRequestHandler` (Python < 3.15) has none of these HTTP
  checks: the web server in front of it must apply them.
- **orjson before 3.6.6 ignored.** These versions (3.6.1 is the last one
  for Python 3.6) abort the interpreter on some invalid input: a peer could stop
  the server. The next JSON library is used instead, with a warning in the
  logs.

### Changes

- `SimpleJSONRPCRequestHandler.max_request_size` is now `None` by default:
  `MAX_REQUEST_SIZE` applies.
- With `verbose`, `ServerProxy` no longer prints the response bodies: the
  `jsonrpclib.jsonrpc` logger gets them at the `DEBUG` level.

### Fixed

- A `MultiCall` answered by a single error raises a `ProtocolError`, not a
  `TypeError`.
- A broken `gzip` response raises a `ProtocolError`, not an `EOFError` or
  an `OSError`.
- A result which can't be encoded (a dictionary with a tuple key, an object
  unknown to the JSON library) gets a server error (`-32603`) for its call,
  the others of a batch being answered. The server answered `HTTP 500` after
  running the calls, and the CGI handler nothing at all.
- With TLS, a connection cut by `request_timeout` no longer prints a
  traceback on the standard error.
- Python 2.7: an unknown method with a non-ASCII name is answered with
  `-32601`, not an internal error, and an invalid non-ASCII `unicode` request
  no longer makes a `UnicodeEncodeError` escape the dispatcher.
- The source distribution holds the Python files of the `tests` folder: its
  tests failed to import their helpers (see
  [#81](https://github.com/tcalmant/jsonrpclib/issues/81), fixed by
  [#82](https://github.com/tcalmant/jsonrpclib/pull/82)).
  Thanks [@mtelka](https://github.com/mtelka) for reporting it and
  [@ketpatil77](https://github.com/ketpatil77) for the fix.

## 1.2

:Release Date: 2026-08-11

### Security

- Class translation (`jsonclass`) no longer imports arbitrary classes by
  default. A `__jsonclass__` payload could previously make a server or client
  instantiate any importable class with attacker-controlled arguments, when
  `use_jsonclass` was enabled (the default) and no class registry was set.
  Dynamic import is now opt-in through the new `Config.allow_dynamic_classes`
  flag (default `False`); unregistered classes are refused with a
  `TranslationError`. Restrict what may be instantiated with `Config.classes`,
  and only enable class translation between endpoints you trust.

  **This changes the default behaviour:** classes must now be declared with
  `config.classes.add()` on **both** ends, including the enumerations and the
  Pydantic models which used to be rebuilt implicitly. Only `decimal.Decimal`
  is always accepted, as a value type the library serializes itself. Setting
  `Config(allow_dynamic_classes=True)` restores the previous behaviour.

- `register_instance()` no longer accepts dotted method names by default. The
  `allow_dotted_names` argument of `register_instance()` was ignored: method
  names were always resolved by walking the attributes of the registered
  instance, so a client could reach any object it holds a reference to — and
  therefore any callable on it. `SimpleXMLRPCServer`, which this library
  mirrors, has always required this to be requested explicitly.

  **This changes the default behaviour:** a server registering an instance now
  answers `-32601` (method not supported) to `a.b.c` style names. If you rely
  on them, and the registered instance holds nothing a caller should not reach,
  ask for them as you would with `xmlrpclib`:
  `server.register_instance(obj, allow_dotted_names=True)`. Attributes whose
  name starts with `_` remain unreachable either way.

- Server-side exceptions are no longer described in the errors sent to the
  peer. A failing method used to answer with a fragment of its traceback — the
  source file, the line, the function name and the exception message — which
  any caller could read. Such an error is now reported as
  `Server error (ref: <id>)`, and the same reference is written to the logs
  along with the whole traceback, so the details can still be looked up.

  The errors describing what the *caller* sent are unchanged: an unknown
  method, invalid parameters or an unparsable request are still explicit, as
  they are meant to be acted upon.

  Set `Config(send_exception_details=True)` to get the previous behaviour back
  while developing. Do not enable it on a server which is reachable by
  untrusted callers.

### Fixed

- `ServerProxy._additional_headers` no longer leaks headers when the wrapped
  call raises: the additional headers are now always removed from the transport
  when leaving the `with` block.

- Requests with a `Content-Encoding: gzip` body are handled again. The body was
  converted to text chunk by chunk before being decompressed, so
  `gzip_decode()` never got the bytes it expects and the server answered an
  `HTTP 500`. The chunks are now joined and decompressed before being read as
  text. The client of this library is unaffected: it never compressed the
  requests it sends.

  The same change fixes a body larger than 10 MiB being rejected when a chunk
  boundary fell in the middle of a multi-byte character (Python 3 only).
  `SimpleJSONRPCRequestHandler.max_chunk_size` is now a class attribute, next
  to `max_request_size`.

- Interrupting a server with `Ctrl-C` while it is serving a call no longer
  turns the `KeyboardInterrupt` into a JSON-RPC error. The three handlers which
  caught every exception (`SimpleJSONRPCDispatcher._dispatch`,
  `SimpleJSONRPCRequestHandler.do_POST` and `TransportMixIn.single_request`)
  now let `KeyboardInterrupt` and `SystemExit` through, as `xmlrpc.client`
  does, so they reach the server loop. A method raising `SystemExit` stops the
  server instead of answering a `-32603` error.

- An invalid request is no longer quoted back in full. The errors reporting an
  unparsable request (`-32700`) or one without a version marker (`-32600`)
  embedded the whole request, so a 20 kB body produced a 20 kB answer and a
  20 kB log line, both chosen by the caller. Only the first
  `SimpleJSONRPCServer.MAX_ECHOED_REQUEST_SIZE` characters (256 by default) are
  quoted now, followed by the total length. What was wrong with the request is
  still reported.

- Requests are now checked for a usable framing before anything is read from
  them. A request without a `Content-Length` is answered with an `HTTP 411`
  (`Length Required`) and one with an unusable value with an `HTTP 400`
  (`Bad Request`), where both used to raise inside the request handler and be
  reported as an `HTTP 500` describing the server. Oversized requests are still
  refused with an `HTTP 413` before the body is read.

  Note that `max_request_size` is compared to the `Content-Length` header: it
  bounds what is read from the socket, not what the body expands to once
  decoded.

### Documentation

- Documented that a `ServerProxy` must not be shared between threads. Its
  transport keeps a single connection, and its additional headers live in a
  list shared by every caller: a request sent while another thread is inside a
  `_additional_headers` block carries that block's headers, credentials
  included. See the "Thread safety" section of the client documentation.

- The SSL server snippet no longer uses `ssl.wrap_socket()`, which was removed
  in Python 3.12: it now uses an `ssl.SSLContext`. The client side of TLS (the
  `context` argument of `ServerProxy`) is documented as well.
- The class translation examples now declare their classes in the registry, as
  required since this release.
- Fixed the description of the JSON parser lookup order (`orjson`, `ujson`,
  `simplejson`, `cjson`, then the built-in `json`) and the claim that one of
  the third-party parsers had to be installed: the built-in `json` module is
  enough. The supported and tested Python versions (2.7, then 3.6 to 3.15) are
  now stated explicitly.
- Fixed the source installation instructions: the `git://` protocol has been
  disabled by GitHub, and `pip install .` replaces `python setup.py install`
  outside of Python 2.7. Dropped the mentions of `nosetests`.
- The class translation page no longer claims the feature is turned off by
  default, which contradicted both the code and the rest of the page.

### Project

- Distributions are now built as a universal `py2.py3-none-any` wheel again, so
  Python 2.7 users can install from a wheel. The build backend moved to
  setuptools and `requires-python` was corrected to include 2.7.
- `python setup.py install` works again on Python 2.7 (metadata is provided
  explicitly there, since its setuptools predates `pyproject.toml` metadata).
- Added a `SECURITY.md` (supported versions and how to report a vulnerability),
  a `CONTRIBUTING.md` and a Dependabot configuration.
- Releases are now built and published by a `Publish` GitHub Actions workflow,
  triggered by a signed tag, using PyPI Trusted Publishing (no stored token),
  with a SLSA build provenance attestation, a CycloneDX SBOM and PEP 740
  attestations on each artifact. The release notes are generated from this
  changelog.
- Continuous integration now checks that the version is declared consistently
  across the modules and `pyproject.toml`, and enforces `ruff` (a Python
  2.7-safe rule set) and `black`.
- Added `run_tests_containers.sh` to run the test suite in containers across
  every supported Python version, including 2.7 and 3.6. Continuous integration
  now uses it to test the whole supported matrix (2.7 through 3.15), instead of
  only the versions the runner can install directly.
- Coverage is now computed from every version of the test matrix instead of a
  single interpreter: each container exports its coverage data
  (`COVERAGE_OUTPUT_DIR`), and a final job combines them all before reporting to
  Coveralls. This covers the version-specific branches, starting with the Python
  2.7 half of `utils.py`. Removed the stale `.coveralls.yml`, which still
  declared Travis CI as the service.

## 1.1

:Release Date: 2026-05-30

- Fixed access to error message in results
- Allow the request query ID to be set to 0 or empty string
- Allow the definition of a classes registry to restrict dynamic imports
- Allow the definition of a maximum content length to reject large requests
- Overall code review
- Disable `cjson` and `simplejson` tests on Python 3.15

## 1.0

:Release Date: 2025-11-09

- Disable CGI on Python 3.15 (see [#64](https://github.com/tcalmant/jsonrpclib/issues/64)).
  Python 3.15 will drop support for CGI, removing the parent classes we relied onto.
  Thanks [@mtelka](https://github.com/mtelka) for spotting this.
- GitHub CI configuration now runs tests from Python 3.8 to 3.15 (alpha).
  The code is manually tested on Python 2.7 and 3.6 Docker containers before releases.
- Bumping version to 1.0 as we didn't have big issues for a while and we can consider
  the project stable.

## 0.4.3.4

:Release Date: 2025-03-03

- Add `orjson` support (see [#62](https://github.com/tcalmant/jsonrpclib/pull/62)).
  Thanks [@fhaeuser](https://github.com/fhaeuser) for this.
- Updated GitHub CI configuration to support testing from Python 3.6 to 3.14.

## 0.4.3.3

:Release Date: 2024-06-14

- Added support for `decimal.Decimal` objects (see [#60](https://github.com/tcalmant/jsonrpclib/pull/60)).
  Thanks [@pourhouse](https://github.com/pourhouse) for this improvement.

## 0.4.3.2

:Release Date: 2022-02-19

- Reordered `PooledJSONRPCServer` inheritance definition ([#55](https://github.com/tcalmant/jsonrpclib/issues/55))
- Migration of Continuous Integration:

  - Use PyTest instead of Nose
  - Run CI with GitHub Actions instead of Travis-CI

## 0.4.3.2

:Release Date: 2021-09-28

- Removed remaining print statements ([#52](https://github.com/tcalmant/jsonrpclib/issues/52))

## 0.4.3

:Release Date: 2021-09-26

- `ServerProxy` keeps the given query string, as before 0.4.2.
  This release fixes [#51](https://github.com/tcalmant/jsonrpclib/issues/51),
  and a unit test has been added to ensure there won't be any regression again on this feature
- JSON library selection is now made in the `jsonrpclib.jsonlib` module,
  using a set of handler classes. This will ease the addition of new libraries.
- Added support for ujson
- Fixed Travis-CI builds (migrated from .org to .com and bypassed the coveralls issue with ppc64le)
- Fixed an issue with the CGI test in Python 3-only environments

## 0.4.2

:Release Date: 2020-11-09

- Use `urlparse` from `urllib.parse` (Python 3) or `urlparse` (Python 2)
  to prepare for the deprecation of `urllib.parse.splittype`.
  Thanks to [@citrus-it](https://github.com/citrus-it) and
  [@markmcclain](https://github.com/markmcclain) for this fix.
  (see [#44](https://github.com/tcalmant/jsonrpclib/pull/44) and
  [#45](https://github.com/tcalmant/jsonrpclib/issues/45) for more details)
- Unix socket clients now send `localhost` as `Host:` HTTP field instead of
  the path to the socket (see [#47](https://github.com/tcalmant/jsonrpclib/pull/47)).
  Thanks [@markmcclain](https://github.com/markmcclain) for this fix.
- Added a `TransportError` exception, subclass of `ProtocolError`, which
  provides more details (see [#49](https://github.com/tcalmant/jsonrpclib/pull/49)).
  Thanks [@markmcclain](https://github.com/markmcclain) for this improvement.

## 0.4.1

:Release Date: 2020-04-12

- Fixed a size computation issue in the request handler (see #42)

## 0.4.0

:Release Date: 2019-01-13

- Added back support of Unix sockets on both server and client side.
  **Note:** HTTPS is not supported on server-side Unix sockets
- Fixed the CGI request handler
- Fixed the request handler wrapping on server side
- Documentation is now hosted on ReadTheDocs: <https://jsonrpclib-pelix.readthedocs.io/>

## 0.3.2

:Release Date: 2018-10-26

- Fixed a memory leak in the Thread Pool, causing the `PooledJSONRPCServer`
to crash after some uptime (see [#35](https://github.com/tcalmant/jsonrpclib/issues/35)).
Thanks [@animalmutch](https://github.com/animalmutch) for reporting it.


## 0.3.1

:Release Date: 2017-06-27

- Hide *dunder* methods from remote calls (thanks to @MarcSchmitzer).
This avoids weird behaviours with special/meta methods (`__len__`, `__add__`, ...).
See [#32](https://github.com/tcalmant/jsonrpclib/issues/32) for reference.


## 0.3.0

:Release Date: 2017-04-27

- Handle the potentially incomplete `xmlrpc.server` package when the `future`
package is used (thanks to @MarcSchmitzer).


## 0.2.9

:Release Date: 2016-12-12

- Added support for enumerations (`enum.Enum` classes, added in Python 3.4).
- Removed tests for `pypy3` as it doesn't work with `pip` anymore.


## 0.2.8

:Release Date: 2016-08-23

- Clients can now connect servers using basic authentication. The server URL must be given using this format: `http://user:password@server`.
- The thread pool has been updated to reflect the fixes contributed by
[@Paltoquet](https://github.com/Paltoquet) for the
[iPOPO](https://github.com/tcalmant/ipopo) project.


## 0.2.7

:Release Date: 2016-06-12

- Application of the `TransportMixin` fix developed by @MarcSchmitzer ([#26](https://github.com/tcalmant/jsonrpclib/pull/26)).


## 0.2.6

:Release Date: 2015-08-24

- Removed support for Python 2.6.
- Added a `__repr__` method to the `_Method` class.
- Project is now tested against Python 3.4 and Pypy 3 on Travis-CI.


## 0.2.5

:Release Date: 2015-02-28

- Corrects the `PooledJSONRPCServer`.
- Stops the thread pool of the `PooledJSONRPCServer` in `server_close()`.
- Corrects the `Config.copy()` method: it now uses a copy of local classes
and serialization handlers instead of sharing those dictionaries.


## 0.2.4

:Release Date: 2015-02-16

- Added a thread pool to handle requests.
- Corrects the handling of reused request sockets on the server side.
- Corrects the `additional_header` feature: now supports different headers
for different proxies (thanks to @MarcSchmitzer).
- Adds a `data` field to error responses (thanks to @MarcSchmitzer and [@mbra](https://github.com/mbra)).


## 0.2.3

:Release Date: 2015-01-16

- Added support for a custom `SSLContext` on client side.


## 0.2.2

:Release Date: 2014-12-23

- Fixed support for IronPython.
- Fixed Python 2.6 compatibility in tests.
- Added logs on server side.


## 0.2.1

:Release Date: 2014-09-18

- Return `None` instead of an empty list on empty replies.
- Better lookup of the custom serializer to look for.


## 0.2.0

:Release Date: 2014-08-28

- Code review.
- Fixed propagation of configuration through `jsonclass` (thanks to [@dawryn](https://github.com/dawryn)).


## 0.1.9

:Release Date: 2014-06-09

- Fixed compatibility with JSON-RPC 1.0.
- Propagate configuration through `jsonclass` (thanks to [@dawryn](https://github.com/dawryn)).


## 0.1.8

:Release Date: 2014-06-05

- Enhanced support for bean inheritance.


## 0.1.7

:Release Date: 2014-06-02

- Enhanced support of custom objects (with `__slots__` and handlers), from
[@dawryn](https://github.com/dawryn).
See Pull requests [#5](https://github.com/tcalmant/jsonrpclib/pull/5),
[#6](https://github.com/tcalmant/jsonrpclib/issues/6),
[#7](https://github.com/tcalmant/jsonrpclib/pull/7).
- Added tests.
- First upload as a Wheel file.


## 0.1.6.1

:Release Date: 2013-10-25

- Fixed loading of recursive bean fields (beans can contain other beans).
- `ServerProxy` can now be closed using: `client("close")()`.


## 0.1.6

:Release Date: 2013-10-14

- Fixed bean marshalling.
- Added support for `set` and `frozenset` values.
- Changed configuration singleton to `Config` instances.


## 0.1.5

:Release Date: 2013-06-20

- Requests with ID 0 are not considered notifications anymore.
- Fixed memory leak due to keeping history in `ServerProxy`.
- `Content-Type` can be configured.
- Better feeding of the JSON parser (avoid missing parts of a multi-bytes
character).
- Code formatting/compatibility enhancements.
- Applied enhancements found on other forks:

- Less strict error response handling from [drdaeman](https://github.com/drdaeman/jsonrpclib).
- In case of a non-predefined error, raise an `AppError` and give access
    to `error.data`, from [tuomassalo](https://github.com/tuomassalo/jsonrpclib).


## 0.1.4

:Release Date: 2013-05-22

- First published version of this fork, with support for Python 3.
- Version number was following the original project one
