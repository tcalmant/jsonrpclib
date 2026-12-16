#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
The serialization module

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
import inspect
import logging
import re
import sys

try:
    import dataclasses
except ImportError:
    # Python < 3.7: utils.is_dataclass() is always False
    pass

try:
    import enum

    _FLAG = getattr(enum, "Flag", None)
except ImportError:
    # Python 2.7 without the enum34 backport
    _FLAG = None

# Local package
import jsonrpclib.config
import jsonrpclib.jsonlib as jsonlib
import jsonrpclib.utils as utils

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------

# Supported transmitted code
SUPPORTED_TYPES = (
    (utils.DictType,) + utils.ITERABLE_TYPES + utils.PRIMITIVE_TYPES
)

# Regex of invalid module characters
INVALID_MODULE_CHARS = r"[^a-zA-Z0-9\_\.]"

# Maximum absolute value of the (adjusted) exponent of a loaded Decimal: the
# conversion of 1e1000000 to an integer takes seconds (None means unlimited).
# Same as the default limit of digits of integers since Python 3.11
MAX_DECIMAL_EXPONENT = 4300

# Maximum number of combinations of members a Flag class builds from received
# values: the class keeps each of them for the life of the process
MAX_FLAG_COMBINATIONS = 128

# Logger of this module
_logger = logging.getLogger(__name__)

# Maximum number of characters of a class name quoted in an error message
MAX_QUOTED_NAME_SIZE = 128

# Classes which are always accepted by load(), whatever the registry and the
# allow_dynamic_classes flag contain: harmless standard value types which dump()
# handles specially and which load() must therefore be able to rebuild.
# Extend the accepted classes with the registry (config.classes), not this
# dictionary.
SAFE_CLASSES = {}

try:
    import decimal

    SAFE_CLASSES["decimal.Decimal"] = decimal.Decimal
except ImportError:
    # Decimal was introduced in Python 2.4
    pass

# ------------------------------------------------------------------------------


class TranslationError(Exception):
    """
    Unmarshalling exception
    """


def _quoted(name):
    """
    Bounds and escapes a name given by the peer, to quote it in an error
    message which can reach the logs

    :param name: A name given by the peer
    :return: The representation of the beginning of the name
    """
    return repr(name[:MAX_QUOTED_NAME_SIZE])


def _check_decimal(value, config):
    """
    Refuses the Decimal values which can bypass a check (NaN, Infinity) or are
    costly to convert (huge exponent)

    :param value: A Decimal
    :param config: A JSONRPClib Config instance
    :raise ValueError: The value is refused
    """
    if not config.allow_nan and not value.is_finite():
        # Not the value itself: a NaN can carry any number of digits
        raise ValueError("Non-finite Decimal")

    if (
        MAX_DECIMAL_EXPONENT is not None
        and value.is_finite()
        and abs(value.adjusted()) > MAX_DECIMAL_EXPONENT
    ):
        raise ValueError("Decimal exponent out of bounds")

    if (
        not jsonlib.BOUNDED_DIGITS
        and jsonlib.MAX_DIGITS is not None
        and value.is_finite()
        and len(value.as_tuple().digits) > jsonlib.MAX_DIGITS
    ):
        # The Python implementation (2.7) converts the digits to an integer
        raise ValueError("Decimal of too many digits")


def _is_flag_class(clazz):
    """
    Tells if a class is an enum.Flag (or IntFlag) class
    """
    return (
        _FLAG is not None
        and isinstance(clazz, type)
        and issubclass(clazz, _FLAG)
    )


def _flag_allowed(clazz, value):
    """
    Tells if a Flag class can be given a value: only the combinations of its
    members, within MAX_FLAG_COMBINATIONS new ones

    :param clazz: A Flag class
    :param value: The received value
    :return: True if the class can build or return it
    """
    if type(value) is not int or value < 0:
        return False

    known = clazz._value2member_map_
    if value in known:
        return True

    members = set(member.value for member in clazz.__members__.values())
    mask = 0
    for member in members:
        mask |= member
    return not value & ~mask and (
        MAX_FLAG_COMBINATIONS is None
        or len(known) - len(members) < MAX_FLAG_COMBINATIONS
    )


def _is_decimal_class(clazz):
    """
    Tells if a class is decimal.Decimal or one of its subclasses

    :param clazz: A class
    :return: True for a Decimal class
    """
    return isinstance(clazz, type) and any(
        base.__name__ == "Decimal"
        and base.__module__ in ("decimal", "_pydecimal")
        for base in clazz.__mro__
    )


def _slots_finder(clazz, fields_set):
    """
    Recursively visits the class hierarchy to find all slots

    :param clazz: Class to analyze
    :param fields_set: Set where to store __slots___ content
    """
    # ... class level
    try:
        fields_set.update(clazz.__slots__)
    except AttributeError:
        pass

    # ... parent classes level
    for base_class in clazz.__bases__:
        _slots_finder(base_class, fields_set)


def _is_frozen(cls):
    """
    Tells if a dataclass is frozen (the parameters given to @dataclass are
    kept in __dataclass_params__ since Python 3.7)
    """
    return cls.__dataclass_params__.frozen


def _find_fields(obj):
    """
    Returns the names of the fields of the given object

    :param obj: An object to analyze
    :return: A set of field names
    """
    # Find fields...
    fields = set()

    # ... using __dict__
    try:
        fields.update(obj.__dict__)
    except AttributeError:
        pass

    # ... using __slots__
    _slots_finder(obj.__class__, fields)
    return fields


def dump(
    obj,
    serialize_method=None,
    ignore_attribute=None,
    ignore=None,
    config=jsonrpclib.config.DEFAULT,
):
    """
    Transforms the given object into a JSON-RPC compliant form.
    Converts beans into dictionaries with a __jsonclass__ entry.
    Doesn't change primitive types.

    :param obj: An object to convert
    :param serialize_method: Custom serialization method
    :param ignore_attribute: Name of the object attribute containing the names
                             of members to ignore
    :param ignore: A list of members to ignore
    :param config: A JSONRPClib Config instance
    :return: A JSON-RPC compliant object
    """
    # Normalize arguments
    serialize_method = serialize_method or config.serialize_method
    ignore_attribute = ignore_attribute or config.ignore_attribute
    ignore = ignore or []

    # Parse / return default "types"...
    # Apply additional types, override built-in types
    # (reminder: config.serialize_handlers is a dict)
    try:
        serializer = config.serialize_handlers[type(obj)]
    except KeyError:
        # Not a serializer
        pass
    else:
        if serializer is not None:
            return serializer(
                obj, serialize_method, ignore_attribute, ignore, config
            )

    # Primitive
    if isinstance(obj, utils.PRIMITIVE_TYPES):
        return obj

    # Iterative
    elif isinstance(obj, utils.ITERABLE_TYPES):
        # List, set or tuple
        return [
            dump(item, serialize_method, ignore_attribute, ignore, config)
            for item in obj
        ]

    elif isinstance(obj, utils.DictType):
        # Dictionary
        return {
            key: dump(value, serialize_method, ignore_attribute, ignore, config)
            for key, value in obj.items()
        }

    # It's not a standard type, so it needs __jsonclass__
    module_name = inspect.getmodule(type(obj)).__name__
    json_class = obj.__class__.__name__

    if module_name not in ("", "__main__"):
        json_class = "{0}.{1}".format(module_name, json_class)

    # Keep the class name in the returned object
    return_obj = {"__jsonclass__": [json_class]}

    # If a serialization method is defined..
    if hasattr(obj, serialize_method):
        # Params can be a dict (keyword) or list (positional)
        # Attrs MUST be a dict.
        serialize = getattr(obj, serialize_method)
        params, attrs = serialize()
        return_obj["__jsonclass__"].append(params)
        return_obj.update(attrs)
    elif utils.is_decimal(obj):
        # Add parameter for Decimal that works with JSON
        if not config.allow_nan and not obj.is_finite():
            raise ValueError("Non-finite Decimal: {0}".format(obj))
        return_obj["__jsonclass__"].append([str(obj)])
    elif utils.is_enum(obj):
        # Add parameters for enumerations
        return_obj["__jsonclass__"].append([obj.value])
    elif utils.is_pydantic(obj):
        # Found a Pydantic class, drop to JSON
        if hasattr(obj, "model_dump"):
            # v2 Pydantic
            return_obj["__jsonclass__"].append(obj.model_dump())
        else:
            # v1 Pydantic
            return_obj["__jsonclass__"].append(obj.dict())
    elif utils.is_dataclass(obj) and not isinstance(obj, type):
        # Constructor arguments: the fields given to __init__
        ignore_list = getattr(obj, ignore_attribute, []) + ignore
        fields = [
            field
            for field in dataclasses.fields(obj)
            if field.name not in ignore_list
            and (
                config.allow_private_attributes
                or not field.name.startswith("_")
            )
        ]
        values = {
            field.name: dump(
                getattr(obj, field.name),
                serialize_method,
                ignore_attribute,
                ignore,
                config,
            )
            for field in fields
            if field.init or not _is_frozen(type(obj))
        }
        return_obj["__jsonclass__"].append(
            {field.name: values[field.name] for field in fields if field.init}
        )
        # The other fields at the top level, set after the construction as
        # for any object (the format of the 1.2 clients). A frozen class
        # computes them in __post_init__: they are not sent.
        return_obj.update(
            (name, value)
            for name, value in values.items()
            if name not in return_obj["__jsonclass__"][1]
        )
    else:
        # Otherwise, try to figure it out
        # Obviously, we can't assume to know anything about the
        # parameters passed to __init__
        return_obj["__jsonclass__"].append([])

        # Prepare filtering lists
        known_types = SUPPORTED_TYPES + tuple(config.serialize_handlers)
        ignore_list = getattr(obj, ignore_attribute, []) + ignore

        # Find fields and filter them by name
        fields = _find_fields(obj)
        fields.difference_update(ignore_list)
        if not config.allow_private_attributes:
            # Internal state, often secret
            fields = set(name for name in fields if not name.startswith("_"))

        # Dump field values
        attrs = {}
        for attr_name in fields:
            attr_value = getattr(obj, attr_name)
            if (
                isinstance(attr_value, known_types)
                and attr_value not in ignore_list
            ):
                attrs[attr_name] = dump(
                    attr_value,
                    serialize_method,
                    ignore_attribute,
                    ignore,
                    config,
                )
        return_obj.update(attrs)

    return return_obj


# ------------------------------------------------------------------------------


def _load_class(name, classes, config):
    """
    Finds the class to instantiate for the given __jsonclass__ name.

    The registered classes are looked for first, then the always-accepted ones
    (see SAFE_CLASSES). The class is imported only if the configuration
    explicitly allows dynamic classes.

    :param name: The (cleaned) name of the class, as given by the peer
    :param classes: A {name: class} dictionary of accepted classes
    :param config: A JSONRPClib Config instance
    :return: The class to instantiate
    :raise TranslationError: The class is not accepted or can't be found
    """
    name_parts = name.split(".")

    # ... a registered class (by full name, then by short name)
    if classes:
        try:
            return classes[name]
        except KeyError:
            pass

        try:
            return classes[name_parts[-1]]
        except KeyError:
            pass

    # ... a class we always accept
    try:
        return SAFE_CLASSES[name]
    except KeyError:
        pass

    if not config.allow_dynamic_classes:
        # Refuse to import a class the caller didn't declare
        raise TranslationError(
            "Class {0} is not registered: it won't be imported. Add it to the "
            "classes registry (config.classes.add()) or, if the peer is "
            "trusted, set Config(allow_dynamic_classes=True).".format(
                _quoted(name)
            )
        )

    # ... a dynamically imported class
    class_name = name_parts.pop()
    module_tree = ".".join(name_parts)
    if not module_tree:
        raise TranslationError(
            "No module name given to import class {0}.".format(class_name)
        )

    try:
        # Use fromlist to load the module itself, not the package
        temp_module = __import__(module_tree, fromlist=[class_name])
    except ImportError:
        raise TranslationError(
            "Could not import {0} from module {1}.".format(
                class_name, module_tree
            )
        )

    try:
        return getattr(temp_module, class_name)
    except AttributeError:
        raise TranslationError(
            "Unknown class {0}.{1}.".format(module_tree, class_name)
        )


def load(obj, classes=None, config=jsonrpclib.config.DEFAULT):
    """
    If 'obj' is a dictionary containing a __jsonclass__ entry, converts the
    dictionary item into a bean of this class.

    :param obj: An object from a JSON-RPC dictionary
    :param classes: A custom {name: class} dictionary (defaults to the one of
                    the given configuration)
    :param config: A JSONRPClib Config instance
    :return: The loaded object
    """
    # Normalize arguments
    if classes is None:
        classes = config.classes

    # Primitive
    if isinstance(obj, utils.PRIMITIVE_TYPES):
        return obj

    # List, set or tuple. The exact types: what the JSON parser gives, and
    # local values. A subclass is an object already built (translation
    # applied twice): kept as is, as any other object.
    elif type(obj) in utils.ITERABLE_TYPES:
        return [load(entry, classes, config) for entry in obj]

    elif type(obj) is not utils.DictType:
        return obj

    # Otherwise, it's a dict type
    elif "__jsonclass__" not in obj:
        return {key: load(value, classes, config) for key, value in obj.items()}

    # It's a dictionary, and it has a __jsonclass__
    orig_module_name = obj["__jsonclass__"][0]
    params = obj["__jsonclass__"][1]

    # Validate the module name
    if not orig_module_name:
        raise TranslationError("Module name empty.")

    json_module_clean = re.sub(INVALID_MODULE_CHARS, "", orig_module_name)
    if json_module_clean != orig_module_name:
        raise TranslationError(
            "Module name {0} has invalid characters.".format(
                _quoted(orig_module_name)
            )
        )

    # Load the class
    json_class = _load_class(json_module_clean, classes, config)

    if utils.is_dataclass(json_class):
        # Rebuild the nested objects dumped in the constructor arguments
        params = load(params, classes, config)
        if isinstance(params, utils.DictType) and (
            not config.allow_private_attributes
        ):
            # Internal state, as the attributes set after the construction
            params = {
                key: value
                for key, value in params.items()
                if not key.startswith("_")
            }
        elif isinstance(params, utils.ListType) and (
            not config.allow_private_attributes
        ):
            names = list(inspect.signature(json_class).parameters)
            if any(name.startswith("_") for name in names[: len(params)]):
                raise TranslationError(
                    "Private argument of {0} given by position".format(
                        json_class.__name__
                    )
                )

    # Create the object
    if not isinstance(params, (utils.ListType, utils.DictType)):
        raise TranslationError(
            "Constructor args must be a dict or a list, not {0}".format(
                type(params).__name__
            )
        )

    if (
        not jsonlib.BOUNDED_DIGITS
        and jsonlib.MAX_DIGITS is not None
        and _is_decimal_class(json_class)
    ):
        # The Python implementation (2.7) converts the digits of the text to
        # an integer in the constructor: refused before. The margin holds the
        # sign, the point and a bounded exponent.
        values = (
            params if isinstance(params, utils.ListType) else params.values()
        )
        for value in values:
            if (
                isinstance(value, utils.STRING_TYPES)
                and len(value) > jsonlib.MAX_DIGITS + 16
            ):
                raise TranslationError("Decimal of too many digits")

    if _is_flag_class(json_class) and not (
        isinstance(params, utils.ListType)
        and len(params) == 1
        and _flag_allowed(json_class, params[0])
    ):
        raise TranslationError(
            "Invalid value of {0}".format(_quoted(json_class.__name__))
        )

    try:
        if isinstance(params, utils.ListType):
            new_obj = json_class(*params)
        else:
            new_obj = json_class(**params)
    except TypeError as ex:
        if (
            sys.exc_info()[2].tb_next is not None
            and not config.send_exception_details
        ):
            # Raised inside the constructor, not by the binding of the
            # arguments: may describe the server, so only logged
            _logger.warning(
                "Error instantiating %s: %r", json_class.__name__, str(ex)
            )
            raise TranslationError(
                "Error instantiating {0}".format(json_class.__name__)
            )

        raise TranslationError(
            "Error instantiating {0}: {1}".format(json_class.__name__, ex)
        )

    skipped = ()
    if utils.is_dataclass(json_class) and _is_frozen(json_class):
        # Computed by __post_init__: recomputed, not taken from the peer
        skipped = {
            field.name
            for field in dataclasses.fields(json_class)
            if not field.init
        }

    # Remove the class information, as it must be ignored during the
    # reconstruction of the object
    raw_jsonclass = obj.pop("__jsonclass__")
    try:
        for key, value in obj.items():
            if key in skipped:
                continue
            if not config.allow_private_attributes and key.startswith("_"):
                # The peer must not set the internal state (__dict__, ...)
                continue

            # Recursive loading
            setattr(new_obj, key, load(value, classes, config))
    finally:
        # Restore the class information for further usage, even on error:
        # the caller may try another conversion
        obj["__jsonclass__"] = raw_jsonclass

    if utils.is_decimal(new_obj):
        # Once the attributes are set: the Decimal of Python 2.7 lets them
        # change its value
        try:
            _check_decimal(new_obj, config)
        except ValueError as ex:
            raise TranslationError(str(ex))

    return new_obj
