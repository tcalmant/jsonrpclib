#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Loads the "best" Python library available for the current interpreter and
provides a single interface for all

:authors: Thomas Calmant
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

# Standard library
import functools
import json
import logging
import re
import sys

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 2, 1)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# Python version flag
PYTHON_2 = sys.version_info[0] < 3

# Maximum number of digits of an integer or a Decimal read from a message
# (None means unlimited), on the Python versions which don't bound them (2.7,
# 3.6, and 3.7 to 3.10 before their security releases of September 2022):
# their conversion is quadratic. Same as the default limit of the others.
MAX_DIGITS = 4300

# Python bounds the digits of integers itself
BOUNDED_DIGITS = hasattr(sys, "set_int_max_str_digits")


def parse_int(text):
    """
    Converts an integer read by the JSON library, refusing too many digits

    :param text: The digits of the integer, with its sign
    :return: The integer
    :raise ValueError: Too many digits
    """
    if MAX_DIGITS is not None and len(text.lstrip("-")) > MAX_DIGITS:
        raise ValueError("Integer of more than {0} digits".format(MAX_DIGITS))
    return int(text)


def _bounded(loads):
    """
    Gives parse_int to a loads method of the json API, where Python doesn't
    bound the digits itself
    """
    if BOUNDED_DIGITS:
        return loads
    return functools.partial(loads, parse_int=parse_int)


# ------------------------------------------------------------------------------


class JsonHandler(object):
    """
    Parent class for JSON handlers
    """

    def get_methods(self):
        """
        Returns the loads and dumps methods
        """
        if PYTHON_2:
            # We use the Py2 API with an encoding argument
            return _bounded(json.loads), json.dumps

        def dumps_py3(obj, encoding="utf-8"):
            return json.dumps(obj)

        return _bounded(json.loads), dumps_py3


class CJsonHandler(JsonHandler):
    """
    Handler based on cjson
    """

    def get_methods(self):
        import cjson

        def loads_cjson(data):
            if isinstance(data, bytes):
                # cjson reads a byte string as Latin-1
                data = data.decode("utf-8")
            return cjson.decode(data)

        def dumps_cjson(obj, encoding="utf-8"):
            return cjson.encode(obj)

        return loads_cjson, dumps_cjson


class SimpleJsonHandler(JsonHandler):
    """
    Handler based on simplejson
    """

    def get_methods(self):
        import simplejson

        return _bounded(simplejson.loads), simplejson.dumps


class UJsonHandler(JsonHandler):
    """
    Handler based on ujson
    """

    def get_methods(self):
        import ujson

        def dumps_ujson(obj, encoding="utf-8"):
            return ujson.dumps(obj)

        return ujson.loads, dumps_ujson


class OrJsonHandler(JsonHandler):
    """
    Handler based on orjson
    """

    def get_methods(self):
        import orjson

        version = tuple(int(x) for x in re.findall(r"\d+", orjson.__version__))
        if version[:3] < (3, 6, 6):
            # A peer could abort the interpreter: older versions panic on an
            # unterminated string holding a non-ASCII character
            logging.getLogger(__name__).warning(
                "orjson %s ignored: version 3.6.6 or later required",
                orjson.__version__,
            )
            raise ImportError("orjson version too old")

        def dumps_orjson(obj, encoding="utf-8"):
            return orjson.dumps(obj).decode(encoding)

        return orjson.loads, dumps_orjson


def get_handler():
    # type: () -> JsonHandler
    """
    Returns the best available Json parser
    """
    for handler_class in (
        OrJsonHandler,
        UJsonHandler,
        SimpleJsonHandler,
        CJsonHandler,
    ):
        handler = handler_class()
        try:
            loader, dumper = handler.get_methods()
        except ImportError:
            # Library is missing
            pass
        else:
            try:
                # Check if the library really works
                loader(dumper({"answer": 42}))
                break
            except Exception:
                pass
    else:
        handler = JsonHandler()

    return handler


def get_handler_methods():
    """
    Returns the load and dump methods of the best Json handler
    """
    return get_handler().get_methods()
