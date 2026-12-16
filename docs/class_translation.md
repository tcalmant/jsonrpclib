# Class Translation

The library supports an *"automatic"* class translation process, which is
turned on by default (`use_jsonclass`).
This can be devastatingly slow if improperly used, so the following is just a
short list of things to keep in mind when using it.

- Keep It (the object) Simple Stupid. (for exceptions, keep reading)
- Do not require init params (for exceptions, keep reading)
- Getter properties without setters could be dangerous (read: not tested)

If any of the above are issues, use the `_serialize` method (see usage below).
The server and client must **BOTH** have `use_jsonclass` configuration
item on and they must both have access to the same libraries used by the
objects for this to work.

If you have excessively nested arguments, it would be better to turn off the
translation and manually invoke it on specific objects using
`jsonrpclib.jsonclass.dump` / `jsonrpclib.jsonclass.load` (since the default
behavior recursively goes through attributes and lists / dicts / tuples).

* Sample file: `test_obj.py`

```python
# This object is /very/ simple, and the system will look through the
# attributes and serialize what it can.
class TestObj(object):
    foo = 'bar'

# This object requires __init__ params, so it uses the _serialize
# method and returns a tuple of init params and attribute values
# (the init params can be a dict or a list, but the attribute
# values must be a dict.)
class TestSerial(object):
    foo = 'bar'
    def __init__(self, *args):
        self.args = args
    def _serialize(self):
        return (self.args, {'foo':self.foo,})
```

* Sample usage:

```python
>>> import jsonrpclib
>>> import test_obj

# Both ends must declare the classes they accept (see below)
>>> config = jsonrpclib.config.Config()
>>> config.classes.add(test_obj.TestObj)
>>> config.classes.add(test_obj.TestSerial)

# History is used only to print the serialized form of beans
>>> history = jsonrpclib.history.History()
>>> testobj1 = test_obj.TestObj()
>>> testobj2 = test_obj.TestSerial()
>>> server = jsonrpclib.Server(
...     'http://localhost:8080', config=config, history=history)

# The 'ping' just returns whatever is sent
>>> ping1 = server.ping(testobj1)
>>> ping2 = server.ping(testobj2)

>>> print(history.request)
{"id": "7805f1f9-9abd-49c6-81dc-dbd47229fe13", "jsonrpc": "2.0",
 "method": "ping", "params": [
    {"__jsonclass__": ["test_obj.TestSerial", []], "foo": "bar"}
 ]}
>>> print(history.response)
{"id": "7805f1f9-9abd-49c6-81dc-dbd47229fe13", "jsonrpc": "2.0",
 "result": {
    "__jsonclass__": ["test_obj.TestSerial", []],
    "foo": "bar"
 }}
```

This behavior is turned on by default.
To deactivate it, just set the `use_jsonclass` member of a server `Config`
to `False`.
If you want to use a per-class serialization method, set its name in the
`serialize_method` member of a server `Config`.
Finally, if you are using classes that you have defined in the implementation
(as in, not a separate library), you'll need to add those
(on **BOTH** the server and the client) using the `config.classes.add()`
method.

Feedback on this "feature" is very, VERY much appreciated.

## Declaring the accepted classes

```{versionchanged} 1.2
A `__jsonclass__` entry can only be converted back into an object if the class
it names has been declared: the library doesn't import the classes named by the
peer anymore.
```

An unknown class raises a `TranslationError`, which is reported to the peer as
an invalid request.
Declare the classes you accept with `config.classes.add()`, on **BOTH** the
server and the client:

```python
import jsonrpclib.config
from jsonrpclib import ServerProxy

config = jsonrpclib.config.Config()
config.classes.add(TestSerial)                   # as "TestSerial"
config.classes.add(TestObj, "test_obj.TestObj")  # by full name

server = ServerProxy("http://localhost:8080", config=config)
```

Classes are looked for using the full name written in the payload
(`test_obj.TestSerial`), then using their short name (`TestSerial`): both
registrations above work.
`decimal.Decimal` is always accepted, as it is a value type the library
serializes itself.

The previous behaviour, where any importable class named by the peer was
imported then instantiated with the arguments it chose, is still available as
an explicit opt-in:

```python
# Only when both ends are trusted: this lets the peer instantiate
# any importable class with the arguments of its choice
config = jsonrpclib.config.Config(allow_dynamic_classes=True)
```

```{warning}
Do not set `allow_dynamic_classes` across a trust boundary: it is the
equivalent of calling `pickle.loads()` on data controlled by the peer.
```

The attributes whose name starts with an underscore, dataclass fields
included, are internal state: they are not sent, unless returned by
`_serialize`, and never set when loading (even when `_serialize` sent them),
unless `Config(allow_private_attributes=True)` on the receiving side (on the
client side, the `allow_private_attributes` argument of
`jsonrpclib.typed.convert()`). A dataclass whose positional constructor
arguments reach a parameter whose name starts with an underscore is refused.
A `decimal.Decimal` received with an exponent beyond plus or minus
`jsonclass.MAX_DECIMAL_EXPONENT` (4300, `None` for no limit) is refused when
loading, as converting it to an integer can take seconds. On the Python
versions which don't bound the digits of integers themselves (2.7, 3.6, and
3.7 to 3.10 before their security releases of September 2022), a `Decimal` of
more than `jsonlib.MAX_DIGITS` digits (4300, `None` for no limit), or built
from a text longer than that, is refused too.

## Dataclasses

```{versionadded} 1.3
```

Dataclass instances are serialized as the dictionary of their fields, nested
dataclasses, lists and dictionaries included:

- with `use_jsonclass` enabled, as any other object: a `__jsonclass__` entry
  whose constructor arguments are the fields given to `__init__`. The other
  fields (`init=False`) are at the top level of the entry, and are set after
  the construction, as the attributes of any other object (the 1.2 clients
  read this format). A frozen dataclass computes those fields in its
  `__post_init__`: they are not sent, and are ignored when received. A
  declared dataclass is rebuilt on the other end, its nested dataclasses
  too;
- with `use_jsonclass` disabled, as a plain dictionary of all their fields,
  whatever the JSON library in use.

## Conversion driven by the annotations

```{versionadded} 1.3
```

Instead of relying on the `__jsonclass__` entries chosen by the peer, a server
can convert the parameters of each call to the types annotated on the called
function. The type is chosen by the server's signature, not by the peer, and
no class registry is needed. This is disabled by default; enable it with
`use_annotations`, along with `use_jsonclass=False` unless the clients send
objects to parameters without annotations (see below):

```python
import dataclasses
from typing import List

import jsonrpclib.config
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer


@dataclasses.dataclass
class Point:
    x: int
    y: int = 0


def barycenter(points: List[Point]) -> Point:
    count = len(points)
    return Point(
        sum(p.x for p in points) // count, sum(p.y for p in points) // count
    )


config = jsonrpclib.config.Config(use_annotations=True, use_jsonclass=False)
server = SimpleJSONRPCServer(("localhost", 8080), config=config)
server.register_function(barycenter)
server.serve_forever()
```

A call with `[[{"x": 1}, {"x": 3, "y": 2}]]` as parameters gives `barycenter()`
a list of `Point` objects. A call with `[[{"x": "1"}]]` is refused with an
`Invalid params` error (`-32602`) naming the faulty value, here `points[0].x`.
Error messages of the conversion don't quote the values sent by the peer; the
message of a class translation failure may, bounded to 96 characters. The
message of an exception raised by the constructor of a class, its
`__post_init__` or a converter is not sent: the message goes to the logs.
With `Config(send_exception_details=True)`, meant for debugging, it is sent
too, with the type of the exception, bounded to 96 characters.

Annotations are resolved with `typing.get_type_hints()`, so
`from __future__ import annotations` and string annotations are supported.
When the annotations of a function can't be resolved (an undefined name, for
example), a warning is logged once and its parameters are given as they were
loaded, `__jsonclass__` entries included. Unresolvable annotations of a
dataclass are an internal error instead: its fields are not left unchecked.
This requires Python 3.8 or later: on Python 3.6 and 3.7, calling an annotated
function with this option fails with an internal error rather than silently
skipping the checks. Python 2.7 functions have no annotations: nothing changes
there.

The conversion applies to the registered functions and to the methods of the
registered instance, `*args` and `**kwargs` included. It is skipped for the
callable objects which are not functions, for an instance providing its own
`_dispatch()` method and for a custom `dispatch_method`. Parameters which
don't match the signature (missing, extra) are refused with an
`Invalid params` error, even when the function would accept them.

The signature is the one `inspect.signature()` reads: for a decorator using
`functools.wraps()`, the one of the decorated function. A decorator taking
its own parameters must declare them in the `__signature__` of its wrapper,
else the calls giving them are refused (they would reach the wrapper
unchecked):

```python
import functools
import inspect


def authenticated(func):
    @functools.wraps(func)
    def wrapper(*args, token=None, **kwargs):
        check_token(token)
        return func(*args, **kwargs)

    signature = inspect.signature(func)
    token = inspect.Parameter(
        "token", inspect.Parameter.KEYWORD_ONLY, default=None
    )
    wrapper.__signature__ = signature.replace(
        parameters=[*signature.parameters.values(), token]
    )
    return wrapper
```

With class translation enabled too (`use_jsonclass`, the default), the
request is loaded without it, and each call translates its parameters once
the called method is known:

- where an annotation applies, the annotation chooses the class: the class
  name of a `__jsonclass__` entry is ignored and its content is converted and
  checked as above, unknown attributes included;
- everywhere else (no annotation, `Any`, `object`, bare `list` or `dict`,
  a class without conversion rule, a function whose annotations can't be
  resolved, an instance `_dispatch()`, a `dispatch_method`), `jsonclass`
  translates the values as it would have on load, once, within the bounds
  of `Config.classes`. In a `Union`, the members which build their class
  from the entry (dataclass, `Enum`, `Decimal`, Pydantic model, class with a
  converter) are tried first;
- a translation failure is answered with an `Invalid params` error for this
  call only, with its ID, instead of a parse error for the whole request (or
  batch); nothing is built for an unknown method.

The translation is not deferred, and happens on load as before, for a
dispatcher subclass overriding `_unmarshaled_dispatch()`,
`_marshaled_single_dispatch()` or `_dispatch()` (or
`_async_single_dispatch()` for the asyncio one), as it expects translated
parameters. Whether the translation is deferred depends on the
configuration of the dispatcher, not on the request: a request copied or
rebuilt between its parsing and its dispatch (by a format converter, for
example) is still translated per call. Requests loaded beforehand with
`jsonrpclib.loads()` and given to `_unmarshaled_dispatch()` keep the objects
`jsonclass` built at load time: translating them again changes nothing.
Each call of a `system.multicall` translates its own parameters, as a call
of a batch.

Supported annotations (an open list, see the tables of `jsonrpclib.typed`):

| Annotation | Accepted values |
|---|---|
| none, `Any` | anything, unchanged (class-translated when `use_jsonclass` is enabled too) |
| `bool` | booleans only |
| `int` | integers, not booleans nor floats nor strings |
| `float` | floats and integers, not booleans |
| `str` | strings |
| `Decimal` | strings, integers and floats giving a finite decimal, of at most `typed.MAX_DECIMAL_DIGITS` digits and an exponent within `typed.MAX_DECIMAL_EXPONENT` (4300 each, `None` not accepted), and within `jsonclass.MAX_DECIMAL_EXPONENT` when it is lower |
| `None` | `null` |
| dataclass | an object with every required field and no unknown one (see below) |
| `Enum` subclass | the value of one of its members; for a `Flag`, a combination of the values of its members |
| Pydantic model | anything its `model_validate()` accepts |
| `List[X]`, `Set[X]`, `FrozenSet[X]` | an array of `X` (for a set, see below about hash collisions) |
| `Tuple[X, ...]`, `Tuple[X, Y]` | an array of `X`, an array of exactly an `X` then an `Y` |
| `Dict[str, X]` | an object of `X` values |
| `Optional[X]` | `null` or an `X` |
| `Union[X, Y]` | an `X` or an `Y` (see below) |
| `Literal[...]` | one of the values, of the same type (`1` doesn't match `True`) |
| other classes | their instances (as rebuilt by `jsonclass`) |

A `__jsonclass__` entry, as dumped by a client with class translation
enabled, is accepted for an annotated class: its content gives the fields of
a dataclass (constructor arguments by name or by position, and the
attributes at the top level), or the value of an `Enum` or a `Decimal`.

The standard library keeps the object a `Flag` or `IntFlag` class builds for
each combination of its members, for the life of the process. A flag, given
as a parameter or registered for `jsonclass`, therefore only accepts a
combination of the values of its members, and builds at most
`jsonclass.MAX_FLAG_COMBINATIONS` (128, `None` for unlimited) combinations
which it doesn't know yet: beyond, only the known ones are accepted.

Builtin generics (`list[Point]`, Python 3.9+) and `X | Y` unions (3.10+) work
as their `typing` equivalents.
A value which already is an instance of the target class is kept as is.
A `Union` first keeps a value whose type is exactly one of its members (so
`1` stays an `int` in `Union[float, int]`), then tries each member in the
declared order and keeps the first which accepts the value.
A call converts at most ten times as many values and keys as its parameters
hold (plus 100), members tried by a union and values given to class
translation included: beyond, its parameters are refused as `too complex`. A
union tries each of its members at most once per value during a call: a
recursive union would otherwise retry the failed members at every level, in
a time exponential in the depth of the value.
A set built from peer data can be filled with items whose hashes collide
(integers, tuples, frozen dataclasses, `Decimal`), and then takes a time
quadratic in its size to build: Python only randomizes the hashes of `str`
and `bytes`. A set, or the converted keys of a dictionary, holding more than
`typed.MAX_HASH_COLLISIONS` (64) distinct values of the same hash is
therefore refused.
A Pydantic model validates the value itself, outside these limits: the value
it is given is only checked for the same hash collisions, in its lists and
in its integer keys. The model has to bound the rest when the peer is not
trusted: sizes (`max_length`), `Decimal` digits and exponents, and `NaN` or
infinities given as strings (`allow_inf_nan=False`).
Unsupported annotations, like `Callable`, raise a
`jsonrpclib.typed.AnnotationError` (a `TypeError`) on the server: an internal
error for the peer.

### Dataclasses

A dataclass is built by calling its constructor with the received fields, each
converted to its annotation, so that `__post_init__` checks them:

- the fields which are not given to the constructor (`init=False`) are
  computed by the class: their received values are ignored;
- an `InitVar` is a constructor argument: it is converted when it is
  received, else its default value applies. An `InitVar` without default
  value is never stored on the instance, so it can't be sent back: such a
  class needs a converter (see below), else its parameters are refused;
- a custom `__init__` is called with its own parameters, checked against its
  own annotations; its `**kwargs` accept the unknown fields;
- the annotation wins over a `__jsonclass__` entry: its class name is ignored
  and its content gives the fields (the format of the 1.2 clients, with the
  fields at the top level, and positional constructor arguments are
  accepted). An instance built by the caller of `_unmarshaled_dispatch()`
  is kept as is.

`__jsonclass__` entries are therefore optional for annotated parameters. They
stay necessary where the annotations are missing or can't be resolved, as on
Python 2.7.

The annotations and the constructor of a dataclass are read once, at its
first conversion, and kept in a cache which doesn't keep the class alive: a
class changed afterwards (annotations added at run time) keeps its first
reading. A class whose annotations can't be resolved is not cached.

### Converters

`Config.converters` maps a class to a function taking the received value and
returning an instance. A registered converter replaces the rules above for
its class, wherever it appears (`List[Account]` included); a converter given
for a generic class also applies to its parameterized forms (`Box` for
`Box[int]`). A `ValueError`, `TypeError`, `LookupError` or `AttributeError`
raised by the converter is answered with an `Invalid params` error, which
doesn't quote its message; the trace is logged. A converter returning
something else than an instance of its class is an internal error. A
converter gets the content of a `__jsonclass__` entry, as described above,
not the entry itself.

A converter can call `convert(value, cls, converters={})` to apply the
default rules, for example after preparing the value. The converters are
held by a context variable: a thread started by a converter doesn't see
them.

`jsonrpclib.typed.restoring(cls)` gives a ready-made converter for a
dataclass whose non-init fields hold state rather than computed values (a
counter, for example): it calls the constructor as above, then sets the
received values of the non-init fields. Those values are chosen by the peer,
so don't register it for classes whose non-init fields are derived from the
others.

```python
config = jsonrpclib.config.Config(use_annotations=True, use_jsonclass=False)
config.converters[Counter] = jsonrpclib.typed.restoring(Counter)
config.converters[Session] = lambda value: Session.from_token(value["token"])
```

### Client side

On the client side, no annotation tells which type a result has: convert it
explicitly with `jsonrpclib.typed.convert()`, which raises a
`jsonrpclib.typed.ConversionError` (a `ValueError`) on a mismatch:

```python
from jsonrpclib.typed import convert

point = convert(client.barycenter([Point(1), Point(3, 2)]), Point)
```

`convert()` accepts the same converters with its `converters` argument.
