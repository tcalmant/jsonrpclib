#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
The configuration module.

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

import sys

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------


class LocalClasses(dict):
    """
    Associates local classes with their names (used in the jsonclass module)
    """

    def add(self, cls, name=None):
        """
        Stores a local class

        :param cls: A class
        :param name: Custom name used in the __jsonclass__ attribute
        """
        self[name or cls.__name__] = cls


# ------------------------------------------------------------------------------


class Config(object):
    """
    This is pretty much used exclusively for the 'jsonclass'
    functionality... set use_jsonclass to False to turn it off.
    You can change serialize_method and ignore_attribute, or use
    the classes.add(class) to include "local" classes.
    """

    def __init__(
        self,
        version=2.0,
        content_type="application/json-rpc",
        user_agent=None,
        use_jsonclass=True,
        serialize_method="_serialize",
        ignore_attribute="_ignore",
        serialize_handlers=None,
        allow_dynamic_classes=False,
        send_exception_details=False,
        allow_nan=False,
        allow_private_attributes=False,
        check_response_id=True,
        use_annotations=False,
        max_echoed_request_size=256,
    ):
        """
        Sets up a configuration of JSONRPClib

        :param version: JSON-RPC specification version
        :param content_type: HTTP content type header value
        :param user_agent: The HTTP request user agent
        :param use_jsonclass: Allow bean marshalling
        :param serialize_method: A string that references the method on a
                                 custom class object which is responsible for
                                 returning a tuple of the arguments and a dict
                                 of attributes.
        :param ignore_attribute: A string that references the attribute on a
                                 custom class object which holds strings and/or
                                 references of the attributes the class
                                 translator should ignore.
        :param serialize_handlers: A dictionary of dump handler functions by
                                   type for additional type support and for
                                   overriding dump of built-in types in utils
        :param allow_dynamic_classes: Allow the class translator to import any
                                      class named by the peer. This is unsafe:
                                      it lets the peer instantiate any
                                      importable class with the arguments it
                                      chooses. Keep it to False and declare the
                                      accepted classes in the classes registry.
        :param send_exception_details: Describe the server-side exceptions in
                                       the errors sent to the peer. This leaks
                                       file paths, source lines and exception
                                       messages: keep it to False outside of
                                       development. The details are always
                                       written to the logs.
        :param allow_nan: Accept and send the NaN, Infinity and -Infinity
                          numbers, and non-finite Decimal values. They are not
                          JSON, and they pass any comparison-based check (an
                          amount, a limit) unnoticed.
        :param allow_private_attributes: Send and load the attributes of beans
                                         whose name starts with an underscore.
                                         They are internal state, often secret.
        :param check_response_id: Check that the ID of a response matches the
                                  one of its request, and match the responses
                                  of a batch by ID instead of by position.
        :param use_annotations: Convert and check the parameters of a call
                                against the annotations of the called
                                function or method (Python 3.8+, see the
                                jsonrpclib.typed module). Badly typed
                                parameters are refused with an Invalid
                                params error.
        :param max_echoed_request_size: Maximum number of characters of an
                                        invalid request quoted back in the
                                        error sent to the peer and in the logs
        """
        # JSON-RPC specification
        self.version = version

        # Change to False to keep __jsonclass__ entries raw.
        self.use_jsonclass = use_jsonclass

        # it SHOULD be 'application/json-rpc'
        # but MAY be 'application/json' or 'application/jsonrequest'
        self.content_type = content_type

        # Default user agent
        if user_agent is None:
            user_agent = "jsonrpclib/{0} (Python {1})".format(
                __version__, ".".join(str(ver) for ver in sys.version_info[0:3])
            )
        self.user_agent = user_agent

        # The list of classes to use for jsonclass translation.
        self.classes = LocalClasses()

        # Set to True to let the class translator import the classes named by
        # the peer instead of only accepting the registered ones.
        # This gives the peer the ability to instantiate any importable class
        # with the arguments of its choice: only enable it when both ends are
        # trusted.
        self.allow_dynamic_classes = allow_dynamic_classes

        # Set to True to describe the server-side exceptions in the errors sent
        # to the peer, instead of only referencing them.
        # This gives any caller the file paths, the source lines and the
        # exception messages of the server: only enable it while developing.
        self.send_exception_details = send_exception_details

        # Set to True to accept and send non-finite numbers (NaN, Infinity)
        self.allow_nan = allow_nan

        # Set to True to send and load the attributes of beans whose name
        # starts with an underscore
        self.allow_private_attributes = allow_private_attributes

        # Set to False to accept responses whatever their ID, by position in
        # a batch
        self.check_response_id = check_response_id

        # Set to True to convert the parameters of a call to the types
        # annotated on the called function: the server's signature chooses
        # the type, not the peer. Off by default for compatibility.
        self.use_annotations = use_annotations

        # Functions converting a JSON value to an instance of a class, by
        # class, used by the annotation-based conversion instead of its own
        # rules (see jsonrpclib.typed.restoring())
        self.converters = {}

        # The content of an invalid request is chosen by the peer: only its
        # beginning is quoted back, to bound the answer and the log line
        self.max_echoed_request_size = max_echoed_request_size

        # The serialize_method should be a string that references the
        # method on a custom class object which is responsible for
        # returning a tuple of the constructor arguments and a dict of
        # attributes.
        self.serialize_method = serialize_method

        # The ignore attribute should be a string that references the
        # attribute on a custom class object which holds strings and / or
        # references of the attributes the class translator should ignore.
        self.ignore_attribute = ignore_attribute

        # The list of serialize handler functions for jsonclass dump.
        # Used for handling additional types and overriding built-in types.
        # Functions are expected to have the same parameters as jsonclass dump
        # (possibility to call standard jsonclass dump function within).
        self.serialize_handlers = serialize_handlers or {}

    def copy(self):
        """
        Returns a shallow copy of this configuration bean

        :return: A shallow copy of this configuration
        """
        new_config = Config(
            self.version,
            self.content_type,
            self.user_agent,
            self.use_jsonclass,
            self.serialize_method,
            self.ignore_attribute,
            None,
            self.allow_dynamic_classes,
            self.send_exception_details,
            self.allow_nan,
            self.allow_private_attributes,
            self.check_response_id,
            self.use_annotations,
            self.max_echoed_request_size,
        )
        new_config.classes = self.classes.copy()
        new_config.serialize_handlers = self.serialize_handlers.copy()
        new_config.converters = self.converters.copy()
        return new_config


# Default configuration
DEFAULT = Config()
