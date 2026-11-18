#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
JSON-RPC protocol layer: message model, errors, encoding and decoding.

This module performs no I/O: it only builds and parses JSON-RPC messages, so
that every transport (the HTTP client and servers, or any other) shares it.
Its content is re-exported by :mod:`jsonrpclib.jsonrpc` for compatibility.

:authors: Josh Marshall, Thomas Calmant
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
import math
import uuid

# Library includes
import jsonrpclib.config
import jsonrpclib.jsonclass as jsonclass
import jsonrpclib.jsonlib as jsonlib
import jsonrpclib.typed as typed
import jsonrpclib.utils as utils

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (1, 2, 1)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------
# JSON library selection

jloads, jdumps = jsonlib.get_handler_methods()

# ------------------------------------------------------------------------------
# Errors


class ProtocolError(Exception):
    """
    JSON-RPC error

    ProtocolError.args[0] can be:
    * an error message (string)
    * a (code, message) tuple
    """


class AppError(ProtocolError):
    """
    Application error: the error code is not in the pre-defined ones

    AppError.args[0][0]: Error code
    AppError.args[0][1]: Error message or trace
    AppError.args[0][2]: Associated data
    """

    def data(self):
        """
        Retrieves the value found in the 'data' entry of the error, or None

        :return: The data associated to the error, or None
        """
        # Don't know why the pylint error shows up
        return self.args[0][2]  # pylint: disable=unsubscriptable-object


# ------------------------------------------------------------------------------


class Fault(object):
    """
    JSON-RPC error class
    """

    def __init__(
        self,
        code=-32000,
        message="Server error",
        rpcid=None,
        config=jsonrpclib.config.DEFAULT,
        data=None,
    ):
        """
        Sets up the error description

        :param code: Fault code
        :param message: Associated message
        :param rpcid: Request ID
        :param config: A JSONRPClib Config instance
        :param data: Extra information added to an error description
        """
        self.faultCode = code
        self.faultString = message
        self.rpcid = rpcid
        self.config = config
        self.data = data

    def error(self):
        """
        Returns the error as a dictionary

        :returns: A {'code', 'message'} dictionary
        """
        return {
            "code": self.faultCode,
            "message": self.faultString,
            "data": self.data,
        }

    def response(self, rpcid=None, version=None):
        """
        Returns the error as a JSON-RPC response string

        :param rpcid: Forced request ID
        :param version: JSON-RPC version
        :return: A JSON-RPC response string
        """
        if not version:
            version = self.config.version

        if rpcid:
            self.rpcid = rpcid

        return dumps(
            self,
            methodresponse=True,
            rpcid=self.rpcid,
            version=version,
            config=self.config,
        )

    def dump(self, rpcid=None, version=None):
        """
        Returns the error as a JSON-RPC response dictionary

        :param rpcid: Forced request ID
        :param version: JSON-RPC version
        :return: A JSON-RPC response dictionary
        """
        if not version:
            version = self.config.version

        if rpcid:
            self.rpcid = rpcid

        return dump(
            self,
            is_response=True,
            rpcid=self.rpcid,
            version=version,
            config=self.config,
        )

    def __repr__(self):
        """
        String representation
        """
        return "<Fault {0}: {1}>".format(self.faultCode, self.faultString)


class Payload(object):
    """
    JSON-RPC content handler
    """

    def __init__(
        self, rpcid=None, version=None, config=jsonrpclib.config.DEFAULT
    ):
        """
        Sets up the JSON-RPC handler

        :param rpcid: Request ID
        :param version: JSON-RPC version
        :param config: A JSONRPClib Config instance
        """
        if not version:
            version = config.version

        self.id = rpcid
        self.version = float(version)

    def request(self, method, params=None):
        """
        Prepares a method call request

        :param method: Method name
        :param params: Method parameters
        :return: A JSON-RPC request dictionary
        """
        if not isinstance(method, utils.STRING_TYPES):
            raise ValueError("Method name must be a string.")

        if self.id is None:
            # Generate a request ID
            self.id = str(uuid.uuid4())

        request = {"id": self.id, "method": method}
        if params or self.version < 1.1:
            request["params"] = params or []

        if self.version >= 2:
            request["jsonrpc"] = str(self.version)

        return request

    def notify(self, method, params=None):
        """
        Prepares a notification request

        :param method: Notification name
        :param params: Notification parameters
        :return: A JSON-RPC notification dictionary
        """
        # Prepare the request dictionary
        request = self.request(method, params)

        # Remove the request ID, as it's a notification
        if self.version >= 2:
            del request["id"]
        else:
            request["id"] = None

        return request

    def response(self, result=None):
        """
        Prepares a response dictionary

        :param result: The result of method call
        :return: A JSON-RPC response dictionary
        """
        response = {"result": result, "id": self.id}

        if self.version >= 2:
            response["jsonrpc"] = str(self.version)
        else:
            response["error"] = None

        return response

    def error(self, code=-32000, message="Server error.", data=None):
        """
        Prepares an error dictionary

        :param code: Error code
        :param message: Error message
        :param data: Extra data to associate to the error
        :return: A JSON-RPC error dictionary
        """
        error = self.response()
        if self.version >= 2:
            del error["result"]
        else:
            error["result"] = None
        error["error"] = {"code": code, "message": message}
        if data is not None:
            error["error"]["data"] = data
        return error


# ------------------------------------------------------------------------------


def _check_finite(obj):
    """
    Refuses the non-finite numbers (NaN, Infinity) found in a parsed or dumped
    value: they are not JSON, and any comparison-based check lets them through

    :param obj: A value made of dictionaries, lists and primitive types
    :raise ValueError: A non-finite number was found
    """
    # Iterative, not to depend on the recursion limit; containers are visited
    # once, so that a cycle is left to the JSON library to report
    pending = [obj]
    seen = set()
    while pending:
        value = pending.pop()
        if isinstance(value, float):
            if math.isinf(value) or math.isnan(value):
                raise ValueError("Non-finite number: {0!r}".format(value))
        elif utils.is_decimal(value):
            # Written as a float by some JSON libraries (ujson) when
            # jsonclass is disabled: Infinity for the ones it can't hold
            if not value.is_finite() or math.isinf(float(value)):
                raise ValueError("Non-finite Decimal")
        elif isinstance(
            value, (utils.DictType, utils.ListType, utils.TupleType)
        ):
            if id(value) in seen:
                continue
            seen.add(id(value))
            if isinstance(value, utils.DictType):
                pending.extend(value.values())
            else:
                pending.extend(value)


def dump(
    params=None,
    methodname=None,
    rpcid=None,
    version=None,
    is_response=None,
    is_notify=None,
    config=jsonrpclib.config.DEFAULT,
):
    """
    Prepares a JSON-RPC dictionary (request, notification, response or error)

    :param params: Method parameters (if a method name is given) or a Fault
    :param methodname: Method name
    :param rpcid: Request ID
    :param version: JSON-RPC version
    :param is_response: If True, this is a response dictionary
    :param is_notify: If True, this is a notification request
    :param config: A JSONRPClib Config instance
    :return: A JSON-RPC dictionary
    """
    # Default version
    if not version:
        version = config.version

    if not is_response and params is None:
        params = []

    # Validate method name and parameters
    valid_params = [utils.TupleType, utils.ListType, utils.DictType, Fault]
    if is_response:
        valid_params.append(type(None))

    if isinstance(methodname, utils.STRING_TYPES) and not isinstance(
        params, tuple(valid_params)
    ):
        """
        If a method, and params are not in a listish or a Fault,
        error out.
        """
        raise TypeError("Params must be a dict, list, tuple or Fault instance.")

    # Prepares the JSON-RPC content
    payload = Payload(rpcid=rpcid, version=version)

    if isinstance(params, Fault):
        # Prepare an error dictionary
        if not config.allow_nan:
            _check_finite(params.data)
        # pylint: disable=E1103
        return payload.error(params.faultCode, params.faultString, params.data)

    if not isinstance(methodname, utils.STRING_TYPES) and not is_response:
        # Neither a request nor a response
        raise ValueError(
            "Method name must be a string, or is_response must be set to True."
        )

    if config.use_jsonclass:
        # Use jsonclass to convert the parameters
        params = jsonclass.dump(params, config=config)
    else:
        # Dataclasses as plain dictionaries, whatever the JSON library
        params = typed.dump(
            params, config.ignore_attribute, config.allow_private_attributes
        )

    if not config.allow_nan:
        # Not all JSON libraries refuse them
        _check_finite(params)

    if is_response:
        # Prepare a response dictionary
        if rpcid is None:
            # A response must have a request ID
            raise ValueError("A method response must have an rpcid.")
        return payload.response(params)

    if is_notify:
        # Prepare a notification dictionary
        return payload.notify(methodname, params)
    else:
        # Prepare a method call dictionary
        return payload.request(methodname, params)


def dumps(
    params=None,
    methodname=None,
    methodresponse=None,
    encoding=None,
    rpcid=None,
    version=None,
    notify=None,
    config=jsonrpclib.config.DEFAULT,
):
    """
    Prepares a JSON-RPC request/response string

    :param params: Method parameters (if a method name is given) or a Fault
    :param methodname: Method name
    :param methodresponse: If True, this is a response dictionary
    :param encoding: Result string encoding
    :param rpcid: Request ID
    :param version: JSON-RPC version
    :param notify: If True, this is a notification request
    :param config: A JSONRPClib Config instance
    :return: The string representation of a JSON-RPC dictionary
    """
    # Prepare the dictionary
    request = dump(
        params, methodname, rpcid, version, methodresponse, notify, config
    )

    # Returns it as a JSON string
    return jdumps(request, encoding=encoding or "UTF-8")


def load(data, config=jsonrpclib.config.DEFAULT):
    """
    Loads a JSON-RPC request/response dictionary. Calls jsonclass to load beans

    :param data: A JSON-RPC dictionary
    :param config: A JSONRPClib Config instance (or None for default values)
    :return: A parsed dictionary or None
    """
    if data is None:
        # Notification
        return None

    # if the above raises an error, the implementing server code
    # should return something like the following:
    # { 'jsonrpc':'2.0', 'error': fault.error(), id: None }
    if config.use_jsonclass:
        # Convert beans
        data = jsonclass.load(data, config.classes, config)

    return data


def loads(data, config=jsonrpclib.config.DEFAULT):
    """
    Loads a JSON-RPC request/response string. Calls jsonclass to load beans

    :param data: A JSON-RPC string
    :param config: A JSONRPClib Config instance (or None for default values)
    :return: A parsed dictionary or None
    """
    if data == "":
        # Notification
        return None

    # Parse the JSON dictionary
    result = jloads(data)
    if not config.allow_nan:
        # Not all JSON libraries refuse them
        _check_finite(result)

    # Load the beans
    return load(result, config)


# ------------------------------------------------------------------------------


def _check_response_id(response, rpcid):
    """
    Checks that a response answers the request with the given ID. A null ID is
    accepted for an error, as the server can't always read the request ID.

    :param response: A response dictionary
    :param rpcid: The ID of the request
    :raise ProtocolError: The response answers another request
    """
    if not isinstance(response, utils.DictType):
        # Left to check_for_errors()
        return

    response_id = response.get("id")
    if response_id != rpcid and (
        response_id is not None or not response.get("error")
    ):
        raise ProtocolError(
            "Response ID {0!r} doesn't match the request ID {1!r}".format(
                response_id, rpcid
            )
        )


def _match_batch_responses(responses, rpcids):
    """
    Orders the responses of a batch like its requests: the server can send
    them in any order (JSON-RPC 2.0, section 6)

    :param responses: The list of response dictionaries
    :param rpcids: The IDs of the requests, in order (notifications excluded)
    :return: The responses, in the order of the requests
    :raise ProtocolError: A response is missing or answers an unknown request
    """
    by_id = {}
    anonymous = []
    for response in responses:
        if not isinstance(response, utils.DictType):
            raise ProtocolError("Batch response entry is not a dict.")

        response_id = response.get("id")
        if response_id is None and response.get("error"):
            # Error about a request the server couldn't identify
            anonymous.append(response)
        elif response_id in rpcids and response_id not in by_id:
            by_id[response_id] = response
        else:
            raise ProtocolError(
                "Unexpected response ID in batch: {0!r}".format(response_id)
            )

    ordered = []
    for rpcid in rpcids:
        if rpcid in by_id:
            ordered.append(by_id[rpcid])
        elif anonymous:
            ordered.append(anonymous.pop(0))
        else:
            raise ProtocolError(
                "No response for request ID {0!r}".format(rpcid)
            )
    return ordered


def check_for_errors(result):
    """
    Checks if a result dictionary signals an error

    :param result: A result dictionary
    :raise TypeError: Invalid parameter
    :raise NotImplementedError: Unknown JSON-RPC version
    :raise ValueError: Invalid dictionary content
    :raise ProtocolError: An error occurred on the server side
    :return: The result parameter
    """
    if not result:
        # Notification
        return result

    if not isinstance(result, utils.DictType):
        # Invalid argument
        raise TypeError("Response is not a dict.")

    if "jsonrpc" in result and float(result["jsonrpc"]) > 2.0:
        # Unknown JSON-RPC version
        raise NotImplementedError("JSON-RPC version not yet supported.")

    if "result" not in result and "error" not in result:
        # Invalid dictionary content
        raise ValueError("Response does not have a result or error key.")

    if "error" in result and result["error"]:
        # Server-side error
        if "code" in result["error"]:
            # Code + Message
            code = result["error"]["code"]
            try:
                # Get the message (jsonrpclib)
                message = result["error"]["message"]
            except KeyError:
                # Get the trace (jabsorb)
                message = result["error"].get("trace", "<no error message>")

            if -32700 <= code <= -32000:
                # Pre-defined errors
                # See https://www.jsonrpc.org/specification#error_object
                raise ProtocolError((code, message))
            else:
                # Application error
                data = result["error"].get("data", None)
                raise AppError((code, message, data))

        elif isinstance(result["error"], dict) and len(result["error"]) == 1:
            # Error with a single entry ('reason', ...): use its content
            error_key = next(iter(result["error"]))
            raise ProtocolError(result["error"][error_key])

        else:
            # Use the raw error content
            raise ProtocolError(result["error"])

    return result


def isbatch(request):
    """
    Tests if the given request is a batch call, i.e. a list of multiple calls
    :param request: a JSON-RPC request object
    :return: True if the request is a batch call
    """
    if not isinstance(request, (utils.ListType, utils.TupleType)):
        # Not a list: not a batch call
        return False
    elif len(request) < 1:
        # Empty batch: consider invalid
        return False
    elif not isinstance(request[0], utils.DictType):
        # One of the requests is not a dictionary, i.e. a JSON Object
        # therefore it is not a valid JSON-RPC request
        return False
    elif "jsonrpc" not in request[0]:
        # No "jsonrpc" version in the JSON object: not a request
        return False

    try:
        version = float(request[0]["jsonrpc"])
    except ValueError:
        # Bad version of JSON-RPC
        raise ProtocolError('"jsonrpc" key must be a float(able) value.')

    # Batch calls were not supported before JSON-RPC 2.0
    return version >= 2


def isnotification(request):
    """
    Tests if the given request is a notification

    :param request: A request dictionary
    :return: True if the request is a notification
    """
    if "id" not in request:
        # 2.0 notification
        return True

    # 1.0 notification: a null request id
    return request["id"] is None
