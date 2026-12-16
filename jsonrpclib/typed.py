#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Conversion of JSON values to the types named by Python annotations.

The server uses it to convert the parameters of a call to the types annotated
on the called function (see ``Config.use_annotations``); clients can use
:func:`convert` to turn a result into a typed object. The target type is
always chosen by the local code, never by the peer.

Requires Python 3.8+ (``typing.get_origin``, ``typing.get_args`` and
``typing.Literal``). On older interpreters, :func:`convert` raises a
``RuntimeError`` and annotated functions can't be called with the conversion
enabled; Python 2.7 functions have no annotations, so nothing changes there.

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
import inspect
import logging
import sys
import weakref

try:
    import contextvars
except ImportError:
    # Python < 3.7
    contextvars = None  # type: ignore

try:
    import decimal
except ImportError:
    decimal = None  # type: ignore

try:
    import enum
except ImportError:
    enum = None  # type: ignore

try:
    import dataclasses
except ImportError:
    # Python < 3.7
    dataclasses = None  # type: ignore

try:
    import typing
except ImportError:
    # Python 2 without the backport
    typing = None  # type: ignore

try:
    # PEP 604 unions (int | None), Python 3.10+
    from types import UnionType  # type: ignore
except ImportError:
    UnionType = None  # type: ignore

# Local package
import jsonrpclib.jsonclass as jsonclass
import jsonrpclib.utils as utils

# get_origin, get_args and Literal appeared in Python 3.8: the __origin__
# attribute of older versions doesn't hold the same values, so no fallback
SUPPORTED = sys.version_info >= (3, 8)

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

_logger = logging.getLogger(__name__)

# The converters of the current call, by target class: set by convert() and
# convert_params(), read by the nested conversions. A context variable keeps
# the signature of the converters of the open lists below unchanged.
if contextvars is not None:
    _CONVERTERS = contextvars.ContextVar("jsonrpclib_converters", default=None)

    # The class translation (jsonclass) to apply where no annotation rules,
    # set by convert_params() when the dispatcher deferred it
    _LOADER = contextvars.ContextVar("jsonrpclib_loader", default=None)

    # Accept the dataclass fields whose name starts with an underscore (see
    # Config.allow_private_attributes), set by convert() and convert_params()
    _PRIVATE = contextvars.ContextVar("jsonrpclib_private", default=False)

    # Quote the messages of the exceptions raised by server code (see
    # Config.send_exception_details), set by convert_params()
    _DETAILS = contextvars.ContextVar("jsonrpclib_details", default=False)

    # Conversions left to the current call (a one-item list), set by convert()
    # and convert_params()
    _BUDGET = contextvars.ContextVar("jsonrpclib_budget", default=None)

# Targets already reported in the logs, to log each problem once and not once
# per item received
_REPORTED = set()

# Maximum number of characters of a peer-given name quoted in an error
MAX_ECHOED_NAME_SIZE = 32

# What is read of a dataclass, by class: reading its annotations and its
# signature costs far more than converting a value. Weak keys, not to keep
# alive the classes created at run time.
_DATACLASS_INFO = weakref.WeakKeyDictionary()

# Maximum number of characters of a class translation error quoted
MAX_ECHOED_MESSAGE_SIZE = 96

# Bounds of the accepted decimals: arithmetic on a huge exponent or on
# thousands of digits can stall the server (4300 is the int digits limit)
MAX_DECIMAL_EXPONENT = 4300
MAX_DECIMAL_DIGITS = 4300

# Distinct values sharing a hash in a set or in the keys of a dictionary:
# int and Decimal hashes are not randomized, so a peer can make building it
# quadratic
MAX_HASH_COLLISIONS = 64

# ------------------------------------------------------------------------------


class AnnotationError(TypeError):
    """
    An annotation can't be resolved or is not supported: a bug of the server,
    not an error of the peer.
    """


class ConversionError(ValueError):
    """
    A value doesn't match its target type.

    The message names the path of the value (``point.x``, ``points[2]``) and
    the expected type, never the value itself: it is sent to the peer.
    """

    def __init__(self, path, reason):
        """
        :param path: Path of the faulty value (string)
        :param reason: Short description of the mismatch
        """
        ValueError.__init__(self, "{0}: {1}".format(path, reason))
        self.path = path
        self.reason = reason


def _name(target):
    """
    Returns a short name for a type, for error messages
    """
    return getattr(target, "__name__", None) or repr(target)


def _key(key, size=MAX_ECHOED_NAME_SIZE):
    """
    Returns a peer-given key, truncated to keep error messages bounded
    """
    # repr() escapes the control characters, which could forge log lines
    text = key if isinstance(key, str) and key.isprintable() else repr(key)
    if len(text) > size:
        text = text[:size] + "..."
    return text


def _warn_once(target, message, *args):
    """
    Logs a warning about a function or a class, the first time only
    """
    # Bound methods are new objects at each access
    key = getattr(target, "__func__", target)
    if key not in _REPORTED:
        _REPORTED.add(key)
        _logger.warning(message, *args)


def _class_hints(target):
    """
    Resolves the annotations of a class one by one.

    Before Python 3.11, get_type_hints() refuses a string annotation giving
    an InitVar (``from __future__ import annotations``): evaluate them as it
    does, without its check.

    :return: The resolved annotations, or None if one can't be resolved
    """
    hints = {}
    for base in reversed(target.__mro__):
        module = sys.modules.get(base.__module__)
        globalns = getattr(module, "__dict__", {})
        if hasattr(inspect, "get_annotations"):
            # Python 3.10+: annotations may not be in the class dictionary
            # (lazy annotations of Python 3.14)
            annotations = inspect.get_annotations(base)
        else:
            annotations = vars(base).get("__annotations__", {})
        for name, hint in annotations.items():
            if isinstance(hint, str):
                try:
                    # Code of the server, as for get_type_hints()
                    hint = eval(hint, globalns, dict(vars(base)))
                except RecursionError:
                    # Deep in a peer value: not a fault of the annotation
                    raise
                except Exception:
                    return None
            hints[name] = hint
    return hints


def _type_hints(target):
    """
    Resolves the annotations of a function or a class

    :param target: A function, method or class
    :return: The resolved annotations, or None for a function whose
             annotations can't be resolved (undefined name, for example)
    :raise AnnotationError: The annotations of a class can't be resolved
    """
    try:
        return typing.get_type_hints(target)
    except RecursionError:
        # Deep in a peer value, the stack is exhausted, not the annotations:
        # convert_params() answers it
        raise
    except Exception as ex:
        # NameError for an undefined name, TypeError for an invalid string
        error = ex

    if isinstance(target, type):
        hints = _class_hints(target)
        if hints is None:
            # Don't skip the checks of the fields: fail as an internal error
            raise AnnotationError(
                "Can't resolve the annotations of {0}: {1}".format(
                    _name(target), error
                )
            )
        return hints

    _warn_once(
        target,
        "Can't resolve the annotations of %s, its parameters are not "
        "converted: %s",
        _name(target),
        error,
    )
    return None


def _size(value):
    """
    Counts the values and dictionary keys of a value, itself included

    :param value: A value as loaded from JSON
    :return: The number of values and keys
    """
    # Iterative: the depth is chosen by the peer
    count = 0
    stack = [value]
    while stack:
        item = stack.pop()
        count += 1
        if isinstance(item, dict):
            count += len(item)
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return count


def _budget(value):
    """
    Computes the number of conversions allowed to a call, from the size of
    what it converts: a union tries each member on the whole value, which
    costs 2^depth on recursive unions.

    :param value: The value or the parameters to convert
    :return: A [budget, failures] list: the conversions left, and the
             (value id, union member id) pairs which already failed
    """
    # Each value is converted once per annotation trying it: once per member
    # of a union, the failing ones stopping near its top. 10 leaves room for
    # unions of a few members at each level. The fixed part, for the smallest
    # calls, is paid by each call of a batch: kept small.
    return [10 * _size(value) + 100, {}]


def _mismatch(value, target, path):
    """
    Prepares the error of a value which is not of the expected type
    """
    return ConversionError(
        path,
        "expected {0}, got {1}".format(_name(target), type(value).__name__),
    )


# ------------------------------------------------------------------------------
# Converters of plain types, by exact type: (value, target, path) -> value


def _convert_bool(value, target, path):
    if isinstance(value, bool):
        return value
    raise _mismatch(value, target, path)


def _convert_int(value, target, path):
    # bool is an int subclass, but True is not a valid integer argument
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise _mismatch(value, target, path)


def _convert_float(value, target, path):
    # JSON has a single number type: accept integers where a float is asked
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return float(value)
        except OverflowError:
            # JSON integers have no size limit, floats have one
            raise ConversionError(path, "float out of range")
    raise _mismatch(value, target, path)


def _convert_str(value, target, path):
    if isinstance(value, str):
        return value
    raise _mismatch(value, target, path)


def _convert_decimal(value, target, path):
    if isinstance(value, decimal.Decimal):
        result = value
    elif isinstance(value, bool):
        raise _mismatch(value, target, path)
    elif isinstance(value, str) and len(value) > MAX_DECIMAL_DIGITS + 16:
        # Don't even parse it: the digits bound would refuse it
        raise ConversionError(path, "decimal too long")
    elif isinstance(value, (int, str)):
        try:
            result = decimal.Decimal(value)
        except decimal.InvalidOperation:
            raise ConversionError(path, "invalid decimal")
    elif isinstance(value, float):
        # repr() gives the shortest form, not the binary expansion
        result = decimal.Decimal(repr(value))
    else:
        raise _mismatch(value, target, path)

    if not result.is_finite():
        raise ConversionError(path, "decimal must be finite")

    # The bound of jsonclass applies too, when it is set lower
    max_exponent = MAX_DECIMAL_EXPONENT
    if jsonclass.MAX_DECIMAL_EXPONENT is not None:
        max_exponent = min(max_exponent, jsonclass.MAX_DECIMAL_EXPONENT)
    if (
        abs(result.adjusted()) > max_exponent
        or len(result.as_tuple().digits) > MAX_DECIMAL_DIGITS
    ):
        raise ConversionError(path, "decimal out of bounds")
    return result


def _convert_none(value, target, path):
    if value is None:
        return None
    raise _mismatch(value, target, path)


# Open list: add a type here to support it
PLAIN_CONVERTERS = {
    bool: _convert_bool,
    int: _convert_int,
    float: _convert_float,
    str: _convert_str,
    type(None): _convert_none,
}
if decimal is not None:
    PLAIN_CONVERTERS[decimal.Decimal] = _convert_decimal

# ------------------------------------------------------------------------------
# Converters of generic types, by origin: (value, target, args, path) -> value


def _check_sequence(value, target, path):
    # Tuples are accepted for the local use of convert()
    if not isinstance(value, (list, tuple)):
        raise _mismatch(value, target, path)


def _convert_list(value, target, args, path):
    _check_sequence(value, list, path)
    item_type = args[0] if args else typing.Any
    return [
        convert(item, item_type, "{0}[{1}]".format(path, idx))
        for idx, item in enumerate(value)
    ]


def _check_hashes(items, path):
    """
    Refuses the items holding too many distinct values with the same hash

    :raise TypeError: An item is unhashable
    """
    first = {}
    collisions = 0
    for item in items:
        # Keyed by the hash itself: equal hashes don't collide in this dict
        seen = first.setdefault(hash(item), item)
        if seen is not item and seen != item:
            collisions += 1
            if collisions > MAX_HASH_COLLISIONS:
                raise ConversionError(path, "too many hash collisions")


def _convert_set(value, target, args, path):
    items = _convert_list(value, target, args, path)
    try:
        _check_hashes(items, path)
        return target(items)
    except TypeError:
        raise ConversionError(path, "unhashable item")


def _convert_tuple(value, target, args, path):
    _check_sequence(value, tuple, path)
    if args is None or (len(args) == 2 and args[1] is Ellipsis):
        # tuple[X, ...] or a bare tuple
        item_type = args[0] if args else typing.Any
        return tuple(
            convert(item, item_type, "{0}[{1}]".format(path, idx))
            for idx, item in enumerate(value)
        )

    if args == ((),):
        # Tuple[()] before Python 3.11
        args = ()

    if len(value) != len(args):
        raise ConversionError(
            path, "expected {0} items, got {1}".format(len(args), len(value))
        )
    return tuple(
        convert(item, item_type, "{0}[{1}]".format(path, idx))
        for idx, (item, item_type) in enumerate(zip(value, args))
    )


def _convert_dict(value, target, args, path):
    if not isinstance(value, dict):
        raise _mismatch(value, dict, path)
    key_type, value_type = args if args else (typing.Any, typing.Any)
    items = []
    for key, item in value.items():
        item_path = "{0}.{1}".format(path, _key(key))
        items.append((convert(key, key_type, item_path), item, item_path))
    if key_type is not str:
        # Received keys are strings, whose hashes are randomized: others
        # come from a conversion
        _check_hashes([key for key, _, _ in items], path)
    return {
        key: convert(item, value_type, item_path)
        for key, item, item_path in items
    }


def _try_member(value, member, path):
    """
    Converts a value to a member of a union, unless that already failed in
    the current call: a recursive union would retry each member at each
    level, in a time exponential in the depth

    :return: A (converted, result) tuple
    """
    failures = _BUDGET.get()[1]
    key = (id(value), id(member))
    if key in failures:
        return False, None
    try:
        return True, convert(value, member, path)
    except ConversionError:
        # Keeps the value alive: its id can't be reused during the call
        failures[key] = value
        return False, None


def _convert_union(value, target, args, path):
    if _is_jsonclass(value) and _loader_active():
        # The members building their class from the entry go first, then
        # jsonclass translates it once for the others
        consumers = [member for member in args if _consumes_jsonclass(member)]
        for member in consumers:
            converted, result = _try_member(value, member, path)
            if converted:
                return result
        value = _load(value, path)
        args = [member for member in args if member not in consumers]

    # An exact type match wins, so that 1 stays an int in Union[float, int]
    for member in args:
        if type(value) is member:
            return value

    # Then the first member accepting the value, in declaration order
    for member in args:
        converted, result = _try_member(value, member, path)
        if converted:
            return result

    if _BUDGET.get()[0] < 0:
        # Not to blame the value
        raise ConversionError(path, "too complex")
    raise ConversionError(
        path, "{0} matches no type of the union".format(type(value).__name__)
    )


def _convert_literal(value, target, args, path):
    # Compare types too: True == 1 and 1 == 1.0 must not match
    for allowed in args:
        if type(value) is type(allowed) and value == allowed:
            return value
    raise ConversionError(path, "value not allowed")


# Open list: add an origin (as returned by typing.get_origin) to support it
GENERIC_CONVERTERS = {
    list: _convert_list,
    set: _convert_set,
    frozenset: _convert_set,
    tuple: _convert_tuple,
    dict: _convert_dict,
}
_UNION_ORIGINS = ()
if SUPPORTED:
    GENERIC_CONVERTERS[typing.Union] = _convert_union
    GENERIC_CONVERTERS[typing.Literal] = _convert_literal
    _UNION_ORIGINS = (typing.Union,)
    if UnionType is not None:
        GENERIC_CONVERTERS[UnionType] = _convert_union
        _UNION_ORIGINS += (UnionType,)

# ------------------------------------------------------------------------------
# Converters of classes, by predicate: (value, target, path) -> value


def _is_enum_class(target):
    return enum is not None and issubclass(target, enum.Enum)


def _convert_enum(value, target, path):
    if jsonclass._is_flag_class(target) and not jsonclass._flag_allowed(
        target, value
    ):
        # The class keeps each new value it builds
        raise ConversionError(path, "not a valid {0}".format(_name(target)))

    try:
        member = target(value)
    except (ValueError, TypeError):
        raise ConversionError(path, "not a valid {0}".format(_name(target)))

    if isinstance(value, bool) and not isinstance(member.value, bool):
        # True == 1: don't let a boolean select the member of value 1
        raise _mismatch(value, target, path)
    return member


def _dataclass_init_params(target, hints):
    """
    Lists the parameters of the constructor of a dataclass

    :param target: A dataclass
    :param hints: The resolved annotations of the class
    :return: A ({name: (type, required, is InitVar)}, type of the extra
             keyword arguments or None) tuple
    """
    fields = {field.name: field for field in dataclasses.fields(target)}
    custom_hints = None
    params = {}
    extra = None
    for name, param in inspect.signature(target).parameters.items():
        field = fields.get(name)
        if field is not None and not field.init:
            continue

        hint = hints.get(name)
        if hint is None or param.kind in (
            param.VAR_POSITIONAL,
            param.VAR_KEYWORD,
        ):
            # Parameter of a custom __init__: use its own annotation
            if custom_hints is None:
                custom_hints = _type_hints(target.__init__) or {}
            hint = custom_hints.get(name, typing.Any)

        if param.kind is param.VAR_KEYWORD:
            extra = hint
            continue
        if param.kind is param.VAR_POSITIONAL:
            # Can't be given by name
            continue

        is_initvar = isinstance(hint, dataclasses.InitVar)
        if is_initvar:
            # InitVar[X] keeps X in its type attribute (Python 3.8+)
            hint = getattr(hint, "type", typing.Any)
        params[name] = (
            hint,
            param.default is inspect.Parameter.empty,
            is_initvar,
        )
    return params, extra


def _read_dataclass(target):
    hints = _type_hints(target)
    params, extra = _dataclass_init_params(target, hints)
    others = frozenset(
        field.name for field in dataclasses.fields(target) if not field.init
    )
    positional = tuple(
        name
        for name, param in inspect.signature(target).parameters.items()
        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
    )
    return hints, params, extra, others, positional


def _dataclass_info(target):
    """
    Reads a dataclass once: a class changed after its first conversion keeps
    the first reading

    :param target: A dataclass
    :return: A (resolved annotations, constructor parameters, type of the
             extra keyword arguments, names of the non-init fields, names of
             the positional parameters) tuple
    :raise AnnotationError: The annotations can't be resolved (not cached)
    """
    try:
        return _DATACLASS_INFO[target]
    except KeyError:
        info = _read_dataclass(target)
        _DATACLASS_INFO[target] = info
        return info
    except TypeError:
        # Unhashable class (metaclass defining __eq__): no cache
        return _read_dataclass(target)


def _dataclass_kwargs(value, target, path, restore):
    """
    Converts a dictionary to the constructor arguments of a dataclass

    :param value: The dictionary received
    :param target: The dataclass
    :param path: Name of the value in error messages
    :param restore: If True, also convert the fields which are not given to
                    the constructor
    :return: A (constructor arguments, other fields) tuple of dictionaries
    :raise ConversionError: Invalid, missing or unknown field
    """
    if not isinstance(value, dict):
        raise _mismatch(value, target, path)

    hints, params, extra, others, _ = _dataclass_info(target)

    kwargs = {}
    restored = {}
    for key, item in value.items():
        item_path = "{0}.{1}".format(path, _key(key))
        if isinstance(key, str) and key.startswith("_") and not _PRIVATE.get():
            # Internal state, which jsonclass doesn't set either
            continue
        if key in params:
            kwargs[key] = convert(item, params[key][0], item_path)
        elif key in others:
            # Non-init fields are computed by the class: ignore them, so that
            # a dumped instance can be converted back, unless asked to
            if restore:
                restored[key] = convert(
                    item, hints.get(key, typing.Any), item_path
                )
        elif extra is not None:
            kwargs[key] = convert(item, extra, item_path)
        else:
            raise ConversionError(item_path, "unknown field")

    for name, (_, required, is_initvar) in params.items():
        if required and name not in kwargs:
            if is_initvar:
                # An InitVar is never sent: only the class can rebuild it
                _warn_once(
                    target,
                    "Can't rebuild %s without its InitVar %s: register a "
                    "converter for this class in Config.converters",
                    _name(target),
                    name,
                )
                raise ConversionError(
                    "{0}.{1}".format(path, name),
                    "missing, {0} needs a converter".format(_name(target)),
                )
            raise ConversionError("{0}.{1}".format(path, name), "missing")

    return kwargs, restored


def _build_dataclass(value, target, path, restore=False):
    """
    Builds a dataclass instance from a received dictionary
    """
    if isinstance(value, target):
        # Already built, by jsonclass or locally
        return value

    if _is_jsonclass(value):
        # The annotation names the class, the constructor arguments are the
        # content
        value = _unwrap_jsonclass(value, target, path)

    kwargs, restored = _dataclass_kwargs(value, target, path, restore)
    try:
        result = target(**kwargs)
    except (TypeError, ValueError) as ex:
        # Raised by __post_init__: its message may quote the value
        _logger.warning(
            "%s refused the value of %s: %r",
            _name(target),
            path,
            _key(str(ex), MAX_ECHOED_MESSAGE_SIZE),
        )
        raise _rejected(path, "rejected by {0}".format(_name(target)), ex)

    for name, item in restored.items():
        # Works with frozen dataclasses too
        object.__setattr__(result, name, item)
    return result


def _is_jsonclass(value):
    return isinstance(value, dict) and "__jsonclass__" in value


def _unwrap_jsonclass(value, target, path):
    """
    Extracts the content of a raw __jsonclass__ entry, ignoring the class
    name: the annotation names the class

    :return: The dictionary of the fields, or the single constructor argument
             of a class which isn't a dataclass (Enum, Decimal)
    :raise ConversionError: Invalid entry or arguments
    """
    entry = value["__jsonclass__"]
    if (
        not isinstance(entry, list)
        or len(entry) != 2
        or not isinstance(entry[1], (list, dict))
    ):
        raise _mismatch(value, target, path)

    args = entry[1]
    others = {
        key: item for key, item in value.items() if key != "__jsonclass__"
    }
    cls = typing.get_origin(target) or target
    if isinstance(args, dict):
        fields = dict(args)
    elif not args:
        # Before 1.3, dataclasses were dumped as other objects: no
        # constructor arguments and the fields at the top level
        fields = {}
    elif isinstance(cls, type) and utils.is_dataclass(cls):
        # Positional arguments, in the order of the constructor
        names = _dataclass_info(cls)[4]
        if len(args) > len(names):
            raise ConversionError(path, "too many constructor arguments")
        fields = dict(zip(names, args))
    elif len(args) == 1 and not others:
        # As jsonclass dumps an Enum or a Decimal
        return args[0]
    else:
        raise _mismatch(value, target, path)

    for key, item in others.items():
        if key in fields:
            raise ConversionError(
                "{0}.{1}".format(path, _key(key)), "given twice"
            )
        fields[key] = item
    return fields


def _load(value, path, loader=None):
    """
    Applies the deferred class translation, if any, where no annotation rules

    :param value: The value to translate
    :param path: Name of the value in error messages
    :param loader: The class translation to apply, instead of the one of the
                   current call
    :raise ConversionError: The translation failed
    """
    if loader is None and contextvars is not None:
        loader = _LOADER.get()
    if loader is None:
        return value

    # The translation walks the whole value: a recursive union translating
    # its subtree at each level would cost depth x size for a few units.
    # Not counted once exhausted: each level of the union would walk again.
    budget = _BUDGET.get() if contextvars is not None else None
    if budget is not None:
        if budget[0] >= 0:
            budget[0] -= _size(value)
        if budget[0] < 0:
            raise ConversionError(path, "too complex")

    try:
        return loader(value)
    except Exception as ex:
        # Bounded: the message may quote a peer-given class name, once per
        # call of a batch
        detail = type(ex).__name__
        if isinstance(ex, jsonclass.TranslationError):
            detail += ": " + _key(str(ex), MAX_ECHOED_MESSAGE_SIZE)
        else:
            # Raised by a constructor of a registered class: may describe the
            # server, so only logged
            _logger.warning(
                "Class translation failed: %r",
                _key(str(ex), MAX_ECHOED_MESSAGE_SIZE),
            )
        raise ConversionError(
            path, "class translation failed ({0})".format(detail)
        )


def _loader_active():
    return contextvars is not None and _LOADER.get() is not None


def _consumes_jsonclass(target):
    """
    Tests if an annotation builds its class from the content of a
    __jsonclass__ entry, rather than letting jsonclass build it
    """
    supertype = getattr(target, "__supertype__", None)
    if supertype is not None:
        return _consumes_jsonclass(supertype)
    if _find_converter(target) is not None:
        return True
    if decimal is not None and target is decimal.Decimal:
        return True
    return isinstance(target, type) and any(
        predicate(target) for predicate, _ in CLASS_CONVERTERS
    )


def restoring(target):
    """
    Prepares a converter rebuilding the instances of a dataclass with the
    values received for all of its fields, for Config.converters.

    The constructor is called with the fields it accepts, so that
    ``__post_init__`` checks them, then the received values of the other
    fields (``init=False``) replace the ones it computed. Those values are
    chosen by the peer: only register it for classes whose non-init fields
    hold state, not values derived from the other fields.

    :param target: A dataclass
    :return: A function converting a dictionary to an instance of target
    :raise TypeError: target is not a dataclass
    """
    if not utils.is_dataclass(target) or not isinstance(target, type):
        # Don't use repr(): an instance would show its fields
        raise TypeError(
            "{0} is not a dataclass".format(
                getattr(target, "__name__", type(target).__name__)
            )
        )

    def converter(value):
        return _build_dataclass(value, target, "value", True)

    return converter


def _is_pydantic_class(target):
    # Same test as utils.is_pydantic, on the class: Pydantic stays optional
    return any(
        base.__name__ == "BaseModel" and base.__module__.startswith("pydantic")
        for base in target.__mro__
    )


def _check_pydantic_input(value, path):
    """
    Applies the hash collision bound to what a Pydantic model could turn
    into a set or a dictionary of integers: Pydantic builds them itself,
    outside the checks of this module

    :raise ConversionError: Too many hash collisions
    """
    # Iterative: the depth is chosen by the peer
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            # Lax mode turns the digit keys into integers
            _check_hashes(
                [
                    int(key)
                    for key in item
                    if isinstance(key, str)
                    and 0 < len(key) <= MAX_DECIMAL_DIGITS
                    and key.lstrip("-").isdigit()
                ],
                path,
            )
            stack.extend(item.values())
        elif isinstance(item, list):
            _check_hashes(
                [entry for entry in item if type(entry) in (int, float)],
                path,
            )
            stack.extend(item)


def _convert_pydantic(value, target, path):
    validate = getattr(target, "model_validate", None) or target.parse_obj
    _check_pydantic_input(value, path)
    try:
        return validate(value)
    except (TypeError, ValueError):
        # ValidationError is a ValueError, and its message quotes the input
        raise ConversionError(path, "invalid {0}".format(_name(target)))


# Open list, tested in order: add a (predicate, converter) pair to support a
# family of classes
CLASS_CONVERTERS = [
    (_is_enum_class, _convert_enum),
    (utils.is_dataclass, _build_dataclass),
    (_is_pydantic_class, _convert_pydantic),
]

# ------------------------------------------------------------------------------


def convert(
    value,
    target_type,
    path="value",
    converters=None,
    allow_private_attributes=None,
):
    """
    Converts a JSON-compatible value to the given type, checking it.

    Values which already are instances of the target class (for example
    loaded by jsonclass) are returned as is. The content of a raw
    ``__jsonclass__`` entry is converted to the annotated class, whatever
    the class it names.

    :param value: A value as loaded from JSON
    :param target_type: The annotation to convert to
    :param path: Name of the value in error messages
    :param converters: A {class: function(value) -> instance} dictionary of
                       the converters to use instead of the default rules
                       (see Config.converters)
    :param allow_private_attributes: Accept the dataclass fields whose name
                                     starts with an underscore (see
                                     Config.allow_private_attributes; None:
                                     as the enclosing conversion, else False)
    :return: The converted value
    :raise ConversionError: The value doesn't match the type
    :raise AnnotationError: The annotation is not supported (a TypeError)
    :raise RuntimeError: Python is older than 3.8
    """
    if not SUPPORTED:
        raise RuntimeError("Annotation-based conversion requires Python 3.8+")

    if _BUDGET.get() is None:
        token = _BUDGET.set(_budget(value))
        try:
            return convert(
                value, target_type, path, converters, allow_private_attributes
            )
        except RecursionError:
            # The depth of a value may be chosen by a server: caught once,
            # here, as convert_params() does for the parameters of a call
            raise ConversionError(path, "too deeply nested")
        finally:
            _BUDGET.reset(token)

    if allow_private_attributes is not None:
        token = _PRIVATE.set(allow_private_attributes)
        try:
            return convert(value, target_type, path, converters)
        finally:
            _PRIVATE.reset(token)

    if converters is not None:
        token = _CONVERTERS.set(converters)
        try:
            return convert(value, target_type, path)
        finally:
            _CONVERTERS.reset(token)

    budget = _BUDGET.get()
    budget[0] -= 1
    if budget[0] < 0:
        raise ConversionError(path, "too complex")

    if target_type in (typing.Any, inspect.Parameter.empty, object):
        return _load(value, path)

    if (
        _is_jsonclass(value)
        and _loader_active()
        and typing.get_origin(target_type) not in _UNION_ORIGINS
        and not _consumes_jsonclass(target_type)
    ):
        # No rule of the annotation builds the class: jsonclass does, once
        value = _load(value, path)

    converter = _find_converter(target_type)
    if converter is not None:
        if _is_jsonclass(value):
            # Converters get the content, not the jsonclass envelope
            value = _unwrap_jsonclass(value, target_type, path)
        return _call_converter(converter, value, target_type, path)

    # NewType: check against its base type
    supertype = getattr(target_type, "__supertype__", None)
    if supertype is not None:
        return convert(value, supertype, path)

    origin = typing.get_origin(target_type)
    if origin is not None:
        try:
            converter = GENERIC_CONVERTERS[origin]
        except KeyError:
            raise AnnotationError(
                "Unsupported annotation: {0}".format(_name(target_type))
            )
        # None: bare typing.Tuple, as tuple[()] also has no arguments
        args = typing.get_args(target_type)
        if target_type is typing.Tuple:
            args = None
        return converter(value, origin, args, path)

    try:
        converter = PLAIN_CONVERTERS[target_type]
    except (KeyError, TypeError):
        pass
    else:
        if _is_jsonclass(value) and _consumes_jsonclass(target_type):
            # A Decimal dumped by a jsonclass client
            value = _unwrap_jsonclass(value, target_type, path)
        return converter(value, target_type, path)

    if not isinstance(target_type, type):
        raise AnnotationError(
            "Unsupported annotation: {0!r}".format(target_type)
        )

    if target_type in GENERIC_CONVERTERS and _loader_active():
        # Bare list, dict, ...: their items may hold entries to translate
        return GENERIC_CONVERTERS[target_type](value, target_type, None, path)

    try:
        if isinstance(value, target_type):
            return value
    except TypeError:
        # TypedDict, for one, refuses instance checks
        raise AnnotationError(
            "Unsupported annotation: {0}".format(_name(target_type))
        )

    for predicate, converter in CLASS_CONVERTERS:
        if predicate(target_type):
            if _is_jsonclass(value):
                value = _unwrap_jsonclass(value, target_type, path)
            return converter(value, target_type, path)

    if target_type in GENERIC_CONVERTERS:
        # Bare list, dict, ... without parameters
        return GENERIC_CONVERTERS[target_type](value, target_type, None, path)

    raise _mismatch(value, target_type, path)


def _find_converter(target):
    """
    Looks for the converter given for a target type, or for its generic class
    (Box for Box[int])

    :return: The converter function, or None
    """
    converters = _CONVERTERS.get()
    if not converters:
        return None

    for key in (target, typing.get_origin(target)):
        try:
            converter = converters.get(key)
        except TypeError:
            # Unhashable annotation
            continue
        if converter is not None:
            return converter
    return None


def _rejected(path, reason, ex):
    """
    Prepares the error of a value refused by server code (a converter, a
    __post_init__): its message is only quoted when explicitly allowed
    """
    if contextvars is not None and _DETAILS.get():
        reason += " ({0}: {1})".format(
            type(ex).__name__, _key(str(ex), MAX_ECHOED_MESSAGE_SIZE)
        )
    return ConversionError(path, reason)


def _call_converter(converter, value, target, path):
    """
    Calls a converter registered in Config.converters
    """
    try:
        result = converter(value)
    except AnnotationError:
        # Bug of the server, raised by a nested convert()
        raise
    except ConversionError as ex:
        # Errors of restoring() and of convert() are relative to "value"
        sub_path = ""
        if ex.path.startswith(("value.", "value[")):
            sub_path = ex.path[len("value") :]
        raise ConversionError(path + sub_path, ex.reason)
    except (TypeError, ValueError, LookupError, AttributeError) as ex:
        # Usual errors on an unexpected value; the message may quote it.
        # Logged with its trace, in case it is a bug of the converter
        _logger.warning(
            "The converter of %s refused the value of %s",
            _name(target),
            path,
            exc_info=True,
        )
        raise _rejected(
            path, "rejected by the converter of {0}".format(_name(target)), ex
        )

    expected = typing.get_origin(target) or target
    if (
        isinstance(expected, type)
        and expected not in GENERIC_CONVERTERS
        and not isinstance(result, expected)
    ):
        raise TypeError(
            "The converter of {0} returned a {1}".format(
                _name(target), type(result).__name__
            )
        )
    return result


def convert_params(
    func,
    params,
    converters=None,
    loader=None,
    allow_private_attributes=None,
    send_exception_details=None,
):
    """
    Converts the parameters of a call to the types annotated on the function.

    The signature is the one inspect.signature() reads: the one of the
    wrapped function for a decorator using functools.wraps(), unless the
    wrapper sets its own __signature__.

    :param func: The function or method about to be called
    :param params: The positional (list) or keyword (dict) parameters
    :param converters: The converters to use instead of the default rules,
                       by target class (see Config.converters)
    :param loader: The class translation which wasn't applied to the
                   parameters yet: a function(value) -> value, applied where
                   no annotation rules (None if already applied)
    :param allow_private_attributes: Accept the dataclass fields whose name
                                     starts with an underscore (see convert())
    :param send_exception_details: Quote the messages of the exceptions
                                   raised by the converters and the
                                   __post_init__ methods (see
                                   Config.send_exception_details)
    :return: The converted parameters, in the same form; only class-translated
             if the annotations of the function can't be resolved
    :raise ConversionError: A parameter doesn't match its annotation, or the
                            parameters don't match the signature
    """
    if send_exception_details is not None and contextvars is not None:
        token = _DETAILS.set(send_exception_details)
        try:
            return convert_params(
                func, params, converters, loader, allow_private_attributes
            )
        finally:
            _DETAILS.reset(token)

    if allow_private_attributes is not None and contextvars is not None:
        token = _PRIVATE.set(allow_private_attributes)
        try:
            return convert_params(func, params, converters, loader)
        finally:
            _PRIVATE.reset(token)

    if loader is not None:
        token = _LOADER.set(loader)
        try:
            return convert_params(func, params, converters)
        finally:
            _LOADER.reset(token)

    # Only functions and methods: the annotations of a callable object
    # describe its attributes, not its parameters
    if not (inspect.isfunction(func) or inspect.ismethod(func)):
        return _load(params, "params")

    # Python 2 functions have no annotations
    try:
        annotated = bool(getattr(func, "__annotations__", None))
    except Exception:
        # Python 3.14+: lazy annotations naming an undefined name raise when
        # read; _type_hints() warns about them, once
        annotated = True
    if not annotated:
        return _load(params, "params")

    if not SUPPORTED:
        raise RuntimeError("Annotation-based conversion requires Python 3.8+")

    hints = _type_hints(func)
    if hints is None:
        # Keep the parameters as loaded, __jsonclass__ entries included
        return _load(params, "params")

    if converters is not None:
        token = _CONVERTERS.set(converters)
        try:
            return convert_params(func, params)
        finally:
            _CONVERTERS.reset(token)

    if _BUDGET.get() is None:
        token = _BUDGET.set(_budget(params))
        try:
            return convert_params(func, params)
        finally:
            _BUDGET.reset(token)

    signature = inspect.signature(func)
    try:
        if isinstance(params, utils.ListType):
            bound = signature.bind(*params)
        else:
            bound = signature.bind(**params)
    except TypeError as ex:
        # Refused even if the function accepts them: a decorator taking its
        # own parameters would get them unchecked (see __signature__)
        raise ConversionError("params", str(ex))

    args = []
    kwargs = {}
    try:
        for name, value in bound.arguments.items():
            kind = signature.parameters[name].kind
            hint = hints.get(name, typing.Any)
            if kind is inspect.Parameter.VAR_POSITIONAL:
                args.extend(
                    convert(item, hint, "{0}[{1}]".format(name, idx))
                    for idx, item in enumerate(value)
                )
            elif kind is inspect.Parameter.VAR_KEYWORD:
                for key, item in value.items():
                    kwargs[key] = convert(item, hint, _key(key))
            elif isinstance(params, utils.ListType):
                args.append(convert(value, hint, name))
            else:
                kwargs[name] = convert(value, hint, name)
    except RecursionError:
        # The depth of a value is chosen by the peer: caught once, here, so
        # that no level adds a log entry and the stack is unwound already
        raise ConversionError("params", "too deeply nested")

    return args if isinstance(params, utils.ListType) else kwargs


def dump(obj, ignore_attribute="_ignore", allow_private_attributes=False):
    """
    Turns the dataclass instances found in lists, tuples and dictionaries
    into dictionaries of their fields, recursively.

    Used when jsonclass is disabled. Containers without dataclass are
    returned as is (same object), so that the JSON library sees them
    unchanged, cycles included.

    :param obj: The value to dump
    :param ignore_attribute: Name of the dataclass attribute listing the
                             fields to leave out
    :param allow_private_attributes: Also dump the fields whose name starts
                                     with an underscore
    :return: A value without dataclass instances
    """
    if dataclasses is None:
        return obj
    try:
        return _dump(obj, ignore_attribute, set(), allow_private_attributes)
    except RecursionError:
        # Nested beyond the stack: the JSON library, which may go deeper,
        # decides, as when jsonclass was disabled before 1.3
        return obj


def _dump(obj, ignore_attribute, visiting, private):
    """
    Implementation of dump(): visiting holds the ids of the containers being
    walked, to leave cycles to the JSON library, which refuses them
    """
    if isinstance(obj, (str, int, float)) or obj is None:
        return obj

    is_dataclass = utils.is_dataclass(obj) and not isinstance(obj, type)
    if not (is_dataclass or isinstance(obj, (list, tuple, dict))):
        return obj

    if id(obj) in visiting:
        return obj

    visiting.add(id(obj))
    try:
        if is_dataclass:
            ignore_list = getattr(obj, ignore_attribute, [])
            return {
                field.name: _dump(
                    getattr(obj, field.name),
                    ignore_attribute,
                    visiting,
                    private,
                )
                for field in dataclasses.fields(obj)
                if field.name not in ignore_list
                and (private or not field.name.startswith("_"))
            }
        elif isinstance(obj, dict):
            result = None
            for key, value in obj.items():
                new_value = _dump(value, ignore_attribute, visiting, private)
                if new_value is not value:
                    if result is None:
                        result = dict(obj)
                    result[key] = new_value
            return obj if result is None else result
        else:
            items = [
                _dump(item, ignore_attribute, visiting, private) for item in obj
            ]
            if all(new is old for new, old in zip(items, obj)):
                return obj
            return items
    finally:
        visiting.discard(id(obj))
