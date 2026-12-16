#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests the annotation-based conversion of parameters (jsonrpclib.typed)

Uses annotations: ignored on Python 2 by run_tests.sh, skipped before 3.8.

:license: Apache License 2.0
"""

# Standard library
import asyncio
import enum
import functools
import inspect
import itertools
import json
import logging
import socket
import sys
import threading
import time
import unittest
from collections import OrderedDict, namedtuple
from decimal import Decimal
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple, Union
from unittest import mock

try:
    from typing import Literal, TypedDict
except ImportError:
    # The conversion requires Python 3.8, as Literal does
    raise unittest.SkipTest("Annotation-based conversion requires Python 3.8")

import __future__

import dataclasses

# JSON-RPC library
import jsonrpclib.config
import jsonrpclib.jsonclass as jsonclass
import jsonrpclib.protocol as protocol
import jsonrpclib.typed as typed
from jsonrpclib import ServerProxy
from jsonrpclib.dispatcher import SimpleJSONRPCDispatcher
from jsonrpclib.jsonrpc import ProtocolError
from jsonrpclib.protocol import Fault, dumps, loads
from jsonrpclib.SimpleJSONRPCServer import SimpleJSONRPCServer

try:
    from jsonrpclib.aio import AsyncJSONRPCServer
except ImportError:
    AsyncJSONRPCServer = None
from jsonrpclib.typed import (
    AnnotationError,
    ConversionError,
    convert,
    restoring,
)

# ------------------------------------------------------------------------------


@dataclasses.dataclass
class Point:
    x: int
    y: int = 0


@dataclasses.dataclass
class Shape:
    name: str
    points: List[Point]
    tags: Dict[str, Point] = dataclasses.field(default_factory=dict)
    area: float = dataclasses.field(default=0.0, init=False)


@dataclasses.dataclass
class Account:
    login: str
    password: str = ""
    _ignore = ["password"]


@dataclasses.dataclass
class Scaled:
    value: int
    scale: dataclasses.InitVar[int] = 1
    scaled: int = dataclasses.field(init=False)

    def __post_init__(self, scale):
        self.scaled = self.value * scale


@dataclasses.dataclass
class Sealed:
    value: int
    secret: dataclasses.InitVar[str]


@dataclasses.dataclass(frozen=True)
class Counter:
    name: str
    hits: int = dataclasses.field(init=False, default=0)
    total: int = dataclasses.field(init=False, default=0)

    def __post_init__(self):
        if not self.name:
            raise ValueError("empty name")


@dataclasses.dataclass(init=False)
class Labelled:
    x: int

    def __init__(self, x: int, **extra: str):
        self.x = x


@dataclasses.dataclass
class Broken:
    x: "Undefined"  # noqa: F821


@dataclasses.dataclass
class Node:
    child: Optional["Node"] = None


@dataclasses.dataclass
class Add:
    left: "Expr"
    right: "Expr"


@dataclasses.dataclass
class Mul:
    left: "Expr"
    right: "Expr"


# Recursive union: a value matching no member is tried on each level
Expr = Union[int, Add, Mul]


@dataclasses.dataclass
class Tagged:
    sub: Any
    tag: int


@dataclasses.dataclass
class Wrapped:
    sub: "Tree"
    tag: str


# Recursive union whose first member translates a whole sub-value (Any)
Tree = Union[Tagged, Wrapped]


@dataclasses.dataclass
class Wallet:
    name: str
    _seed: str = ""


Pair = namedtuple("Pair", "a b")


# Distinct integers of the same hash (0)
COLLIDING = [k * (2**61 - 1) for k in range(100)]


class Perm(enum.IntFlag):
    READ = 1
    WRITE = 2


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


def move(point: Point, dx: int, dy: int = 0) -> Point:
    return Point(point.x + dx, point.y + dy)


def describe(shape: Shape) -> str:
    return "{0}:{1}".format(shape.name, sum(p.x for p in shape.points))


def variadic(*values: int, **named: Color) -> list:
    return [list(values), sorted(c.value for c in named.values())]


def untyped(a, b):
    return [a, b]


def unresolvable(point: "Undefined") -> str:  # noqa: F821
    return type(point).__name__


def count(counter: Counter) -> int:
    return counter.hits


def evaluate(expr: Expr) -> Expr:
    return expr


def walk(tree: Tree) -> str:
    return type(tree).__name__


def depth(node: Node) -> int:
    return 1 if node.child is None else 1 + depth(node.child)


def nested(levels):
    """Builds a value of Node nested on the given number of levels"""
    value = {}
    for _ in range(levels):
        value = {"child": value}
    return value


def kinds(items: list, mapping: dict, either: Union[dict, Point]) -> list:
    return [type(value).__name__ for value in (items[0], mapping["a"], either)]


class Service(object):
    def scale(self, point: Point, factor: float) -> Point:
        return Point(int(point.x * factor), int(point.y * factor))


# Deferred annotations, compiled apart: the module must parse on 3.6
_FUTURE_SOURCE = """
def deferred(point: Point, ratio: Optional[Decimal] = None) -> str:
    return "{0} {1}".format(point.x, ratio)


@dataclasses.dataclass
class Deferred:
    value: int
    scale: dataclasses.InitVar[int] = 1
    scaled: int = dataclasses.field(init=False, default=0)

    def __post_init__(self, scale):
        self.scaled = self.value * scale
"""
_namespace = {
    "Point": Point,
    "Optional": Optional,
    "Decimal": Decimal,
    "dataclasses": dataclasses,
    "__name__": __name__,
}
exec(
    compile(
        _FUTURE_SOURCE,
        "<deferred>",
        "exec",
        flags=__future__.annotations.compiler_flag,
        dont_inherit=True,
    ),
    _namespace,
)
deferred = _namespace["deferred"]

HOST = socket.gethostbyname("localhost")

# ------------------------------------------------------------------------------


class ConvertTests(unittest.TestCase):
    """
    Tests the conversion engine, as used by clients
    """

    def test_valid(self):
        """Values accepted and their converted form"""
        for value, target, expected in (
            (1, Any, 1),
            (True, bool, True),
            (3, int, 3),
            (3, float, 3.0),
            ("a", str, "a"),
            ("1.10", Decimal, Decimal("1.10")),
            (2, Decimal, Decimal(2)),
            (0.1, Decimal, Decimal("0.1")),
            ([1, 2], List[int], [1, 2]),
            ([1, 2], Tuple[int, ...], (1, 2)),
            ([1, "a"], Tuple[int, str], (1, "a")),
            ([], Tuple[()], ()),
            ({"a": 1}, Dict[str, int], {"a": 1}),
            (None, Optional[int], None),
            (1, Union[float, int], 1),
            (1, Union[str, float], 1.0),
            ("red", Literal["red", "blue"], "red"),
            ("blue", Color, Color.BLUE),
            (3, Perm, Perm.READ | Perm.WRITE),
            ({"x": 1}, Point, Point(1, 0)),
            (Point(2, 3), Point, Point(2, 3)),
            ([{"x": 1, "y": 2}], List[Point], [Point(1, 2)]),
            ([1], list, [1]),
            ([1, "a"], tuple, (1, "a")),
            ([1, "a"], Tuple, (1, "a")),
            ([1, 1], Set[int], {1}),
            # hash(-1) == hash(-2): a few collisions are accepted
            ([-1, -2, -1], Set[int], {-1, -2}),
            ({"1": 1, "1.0": 2}, Dict[Decimal, int], {Decimal(1): 2}),
        ):
            with self.subTest(value=value, target=target):
                result = convert(value, target)
                self.assertEqual(result, expected)
                self.assertIs(type(result), type(expected))

    def test_nested(self):
        """Nested dataclasses, defaults and non-init fields"""
        shape = convert(
            {
                "name": "tri",
                "points": [{"x": 1}, {"x": 2, "y": 3}],
                "tags": {"top": {"x": 2, "y": 3}},
                "area": 12.0,
            },
            Shape,
        )
        self.assertEqual(shape.points, [Point(1, 0), Point(2, 3)])
        self.assertEqual(shape.tags, {"top": Point(2, 3)})
        # Non-init fields are computed by the class, not given by the peer
        self.assertEqual(shape.area, 0.0)

    def test_invalid(self):
        """Refused values and the path given in the error"""
        for value, target, path in (
            (1, bool, "value"),
            (True, int, "value"),
            ("1", int, "value"),
            (1.5, int, "value"),
            (1, str, "value"),
            (True, float, "value"),
            ("nan", Decimal, "value"),
            ("Infinity", Decimal, "value"),
            ("x", Decimal, "value"),
            ({"a": 1}, List[int], "value"),
            ([1, "a"], List[int], "value[1]"),
            ([1], Tuple[int, int], "value"),
            ({"a": "b"}, Dict[str, int], "value.a"),
            ({1: 1}, Dict[str, int], "value.1"),
            ("a", Optional[int], "value"),
            ([], Union[int, str], "value"),
            (1, Literal[True], "value"),
            ("green", Color, "value"),
            # A flag the class doesn't define: it would keep it forever
            (4, Perm, "value"),
            (-1, Perm, "value"),
            (True, Perm, "value"),
            ({"y": 1}, Point, "value.x"),
            ({"x": 1, "z": 1}, Point, "value.z"),
            ({"x": "1"}, Point, "value.x"),
            ([[1]], Set[Any], "value"),
            ([{}], FrozenSet[Any], "value"),
            ([[1]], Union[Set[Any], int], "value"),
            # Values of the same hash, built in quadratic time
            (COLLIDING, Set[int], "value"),
            (COLLIDING, FrozenSet[int], "value"),
            ({str(k): 1 for k in COLLIDING}, Dict[Decimal, int], "value"),
            ("1e999999999", Decimal, "value"),
            ("-1e-999999999", Decimal, "value"),
            ("1" * 5000, Decimal, "value"),
            ("1" * 200000, Decimal, "value"),
            (10**400, float, "value"),
            (
                {"name": "a", "points": [{"x": 1}, {"x": None}]},
                Shape,
                "value.points[1].x",
            ),
        ):
            with self.subTest(value=value, target=target):
                with self.assertRaises(ConversionError) as ctx:
                    convert(value, target)
                self.assertEqual(ctx.exception.path, path)

        # A flag builds a bounded number of combinations of its members
        wide = enum.IntFlag("Wide", {"B%d" % i: 1 << i for i in range(16)})
        for value in range(1, 1000):
            try:
                self.assertEqual(convert(value, wide), value)
            except ConversionError:
                pass
        self.assertLessEqual(
            len(wide._value2member_map_), 16 + jsonclass.MAX_FLAG_COMBINATIONS
        )

        # Deeper than the stack, on the client side too
        node = 1
        for _ in range(sys.getrecursionlimit() * 2):
            node = {"left": node, "right": 1}
        with self.assertRaises(ConversionError):
            convert(node, Expr)

        # A lower bound set on jsonclass applies to the annotations too
        self.assertEqual(convert("1e20", Decimal), Decimal("1e20"))
        bound = jsonclass.MAX_DECIMAL_EXPONENT
        jsonclass.MAX_DECIMAL_EXPONENT = 10
        try:
            with self.assertRaises(ConversionError):
                convert("1e20", Decimal)
        finally:
            jsonclass.MAX_DECIMAL_EXPONENT = bound

    def test_bounded_message(self):
        """Peer data is never echoed in full"""
        key = "k" * 1000
        with self.assertRaises(ConversionError) as ctx:
            convert({key: 1}, Point)
        self.assertLess(len(str(ctx.exception)), 100)
        with self.assertRaises(ConversionError) as ctx:
            convert("secret-value", int)
        self.assertNotIn("secret-value", str(ctx.exception))

    def test_escaped_keys(self):
        """Control characters of peer keys can't forge log lines"""
        for key in ("a\nFAKE", "a\rb", "\x1b[31m", "a\x00" * 40):
            with self.subTest(key=key):
                with self.assertRaises(ConversionError) as ctx:
                    convert({key: 1}, Point)
                text = str(ctx.exception)
                self.assertTrue(text.isprintable(), text)
                self.assertLess(len(text), 100)

    def test_unsupported(self):
        """Unsupported annotations are a server-side error"""
        with self.assertRaises(AnnotationError):
            convert([1], "List[int]")
        # TypedDict refuses the instance check, which must not leak
        with self.assertRaises(AnnotationError):
            convert({"x": 1}, TypedDict("Typed", {"x": int}))
        # Unresolvable fields are not left unchecked
        with self.assertRaises(AnnotationError):
            convert({"x": 1}, Broken)
        # Not hidden as an error of the peer by a converter
        with self.assertRaises(AnnotationError):
            convert({"x": 1}, Broken, converters={Broken: restoring(Broken)})
        # Nor by the conversion of the items of a set
        with self.assertRaises(AnnotationError):
            convert([1], Set["Undefined"])  # noqa: F821
        with self.assertRaises(TypeError):
            convert([{}], Set[Point], converters={Point: lambda value: 1})

    def test_dataclass_rules(self):
        """InitVars, jsonclass entries, custom constructors"""
        for value, target, expected in (
            ({"value": 2}, Scaled, Scaled(2)),
            ({"value": 2, "scale": 3}, Scaled, Scaled(2, 3)),
            # Received non-init fields are recomputed, not copied
            ({"value": 2, "scaled": 99}, Scaled, Scaled(2)),
            # Class translation off: the annotation names the class
            (
                {"__jsonclass__": ["os.system", {"x": 1}], "y": 2},
                Point,
                Point(1, 2),
            ),
            # Format of the 1.2 clients
            (
                {"__jsonclass__": ["m.Point", []], "x": 1, "y": 2},
                Point,
                Point(1, 2),
            ),
            # Positional constructor arguments
            ({"__jsonclass__": ["m.Point", [1, 2]]}, Point, Point(1, 2)),
            ({"__jsonclass__": ["m.Point", [1]], "y": 2}, Point, Point(1, 2)),
            ({"x": 1, "label": "a"}, Labelled, Labelled(1)),
            ({"value": 2, "scale": 3}, _namespace["Deferred"], None),
        ):
            with self.subTest(value=value, target=target):
                result = convert(value, target)
                if expected is not None:
                    self.assertEqual(vars(result), vars(expected))

        # Classes dumped by jsonclass with a single constructor argument
        for value, target, expected in (
            ({"__jsonclass__": ["decimal.Decimal", ["1.5"]]}, Decimal, "1.5"),
            ({"__jsonclass__": ["m.Color", ["red"]]}, Color, Color.RED),
        ):
            with self.subTest(value=value, target=target):
                self.assertEqual(convert(value, target), target(expected))

        # Instances, as built by jsonclass, are kept as they are
        point = Point(1, 2)
        self.assertIs(convert(point, Point), point)
        # InitVars are checked, even with postponed annotations
        self.assertEqual(
            convert({"value": 2, "scale": 3}, _namespace["Deferred"]).scaled, 6
        )

        for value, target, path in (
            ({"value": 1}, Sealed, "value.secret"),
            ({"__jsonclass__": "Point"}, Point, "value"),
            ({"__jsonclass__": ["Point", [1, 2, 3]]}, Point, "value"),
            ({"__jsonclass__": ["Point", [1]], "x": 2}, Point, "value.x"),
            ({"__jsonclass__": ["m.Color", ["red", 1]]}, Color, "value"),
            ({"x": 1, "label": 2}, Labelled, "value.label"),
            ({"value": 2, "scale": "3"}, _namespace["Deferred"], "value.scale"),
        ):
            with self.subTest(value=value, target=target):
                with self.assertRaises(ConversionError) as ctx:
                    convert(value, target)
                self.assertEqual(ctx.exception.path, path)

        with self.assertRaises(ConversionError) as ctx:
            convert({"value": 1}, Sealed)
        self.assertIn("converter", ctx.exception.reason)

    def test_dataclass_cache(self):
        """A dataclass is read once, without being kept alive"""
        import gc

        import jsonrpclib.typed as typed

        Temp = dataclasses.make_dataclass("Temp", [("x", int)])
        self.assertEqual(convert({"x": 1}, Temp).x, 1)
        self.assertIn(Temp, typed._DATACLASS_INFO)
        self.assertEqual(convert({"x": 2}, Temp).x, 2)

        del Temp
        gc.collect()
        self.assertNotIn(
            "Temp", [cls.__name__ for cls in typed._DATACLASS_INFO]
        )

        # An unresolvable class is not cached: its error comes back each time
        Unresolved = dataclasses.make_dataclass(
            "Unresolved", [("x", "Missing")]
        )
        for _ in range(2):
            with self.assertRaises(AnnotationError):
                convert({"x": 1}, Unresolved)
        self.assertNotIn(Unresolved, typed._DATACLASS_INFO)

    def test_converters(self):
        """Converters given by the caller replace the default rules"""

        def sealed(value):
            if not isinstance(value, dict):
                raise TypeError("secret-value")
            return Sealed(value["value"], "local")

        converters = {Sealed: sealed, Counter: restoring(Counter)}
        self.assertEqual(
            convert([{"value": 1}], List[Sealed], converters=converters),
            [Sealed(1, "")],
        )
        # Converters get the content of a jsonclass entry
        self.assertEqual(
            convert(
                {"__jsonclass__": ["m.Sealed", {"value": 2}]},
                Sealed,
                converters=converters,
            ),
            Sealed(2, ""),
        )
        # The converters only apply to the call they are given to
        with self.assertRaises(ConversionError):
            convert({"value": 1}, Sealed)

        counter = convert(
            {"name": "a", "hits": 2, "total": 5}, Counter, converters=converters
        )
        self.assertEqual((counter.hits, counter.total), (2, 5))

        for value, target, path in (
            ("secret-value", Sealed, "item"),
            ({"name": "", "hits": 1}, Counter, "item"),
            ({"name": "a", "hits": "1"}, Counter, "item.hits"),
            ({"name": "a", "other": 1}, Counter, "item.other"),
        ):
            with self.subTest(value=value):
                with self.assertRaises(ConversionError) as ctx:
                    convert(value, target, "item", converters)
                self.assertEqual(ctx.exception.path, path)
                self.assertNotIn("secret-value", str(ctx.exception))

        with self.assertRaises(TypeError):
            restoring(Pair)

    def test_converter_errors(self):
        """Peer errors, server errors and delegation to the default rules"""
        for converter, error in (
            (lambda value: Point(value["missing"]), ConversionError),
            (lambda value: value.get("x"), ConversionError),
            (lambda value: "not a point", TypeError),
            # A converter reaches the default rules with no converters
            (lambda value: convert(value, Point, converters={}), None),
        ):
            with self.subTest(error=error):
                converters = {Point: converter}
                if error is None:
                    self.assertEqual(
                        convert({"x": 1}, Point, converters=converters),
                        Point(1),
                    )
                else:
                    with self.assertRaises(error):
                        convert([1], Point, converters=converters)

        # Errors of a nested conversion keep their path
        converters = {
            Shape: lambda value: convert(value, Shape, converters={}),
        }
        with self.assertRaises(ConversionError) as ctx:
            convert(
                {"name": "a", "points": [{"x": "1"}]},
                Shape,
                "shape",
                converters,
            )
        self.assertEqual(ctx.exception.path, "shape.points[0].x")

    @unittest.skipIf(sys.version_info < (3, 9), "Builtin generics: 3.9+")
    def test_builtin_generics(self):
        """PEP 585 and PEP 604 annotations"""
        self.assertEqual(convert([{"x": 1}], list[Point]), [Point(1)])
        self.assertEqual(
            convert({"a": [1]}, dict[str, tuple[int, ...]]), {"a": (1,)}
        )
        if sys.version_info >= (3, 10):
            self.assertIsNone(convert(None, eval("int | None")))


class DispatcherTests(unittest.TestCase):
    """
    Tests the conversion of parameters by the dispatcher
    """

    def make_dispatcher(self, use_annotations=True):
        config = jsonrpclib.config.Config(use_annotations=use_annotations)
        config.converters[Counter] = restoring(Counter)
        dispatcher = SimpleJSONRPCDispatcher(config=config)
        for func in (
            move,
            describe,
            variadic,
            untyped,
            deferred,
            unresolvable,
            count,
            depth,
            evaluate,
            walk,
        ):
            dispatcher.register_function(func)
        dispatcher.register_instance(Service())
        return dispatcher

    def test_calls(self):
        """Positional, keyword, variadic, method and deferred calls"""
        dispatcher = self.make_dispatcher()
        for method, params, expected in (
            ("move", [{"x": 1}, 2], Point(3, 0)),
            ("move", {"point": {"x": 1}, "dx": 2, "dy": 1}, Point(3, 1)),
            ("describe", [{"name": "a", "points": [{"x": 2}]}], "a:2"),
            ("variadic", [1, 2], [[1, 2], []]),
            ("variadic", {"a": "red", "b": "blue"}, [[], ["blue", "red"]]),
            ("untyped", ["a", 1], ["a", 1]),
            ("scale", [{"x": 2, "y": 4}, 1.5], Point(3, 6)),
            ("deferred", [{"x": 1}, "1.5"], "1 1.5"),
            # Unresolvable annotations: parameters given as they are
            ("unresolvable", [{"x": 1}], "dict"),
            # Converter from the configuration
            ("count", [{"name": "a", "hits": 4}], 4),
        ):
            with self.subTest(method=method, params=params):
                self.assertEqual(dispatcher._dispatch(method, params), expected)

    def test_invalid(self):
        """Badly typed parameters become an Invalid params fault"""
        dispatcher = self.make_dispatcher()
        for method, params, path in (
            ("move", [{"x": "1"}, 2], "point.x"),
            ("move", {"point": {"x": 1}, "dx": True}, "dx"),
            ("variadic", [1, "2"], "values[1]"),
            ("variadic", {"a": "green"}, "a"),
            ("scale", [{"x": 1}, "2"], "factor"),
            ("deferred", [{"x": 1}, "nan"], "ratio"),
            ("scale", [{"x": 1}, 10**400], "factor"),
            ("depth", [nested(sys.getrecursionlimit())], "params"),
        ):
            with self.subTest(method=method, params=params):
                fault = dispatcher._dispatch(method, params)
                self.assertIsInstance(fault, Fault)
                self.assertEqual(fault.faultCode, -32602)
                self.assertIn(path + ":", fault.faultString)

    def test_conversion_budget(self):
        """
        A recursive union tries each member once per value (its failures are
        remembered) and stays within a budget proportional to the size of
        the call, not computed for minutes
        """
        dispatcher = self.make_dispatcher()
        # A balanced tree of 4095 nodes, then chains with an invalid leaf
        for leaf, depth, expected in (
            (1, 11, "ok"),
            ("bad", 3, "matches no type"),
            # Retried at each level, 2^30 attempts without the memory
            ("bad", 30, "matches no type"),
        ):
            node = leaf
            for _ in range(depth):
                node = {"left": node, "right": node if leaf == 1 else 1}
            with self.subTest(leaf=leaf, depth=depth):
                start = time.time()
                result = dispatcher._dispatch("evaluate", [node])
                self.assertLess(time.time() - start, 5)
                if expected == "ok":
                    self.assertIsInstance(result, Add)
                else:
                    self.assertEqual(result.faultCode, -32602)
                    self.assertIn(expected, result.faultString)

        # The budget of a small call (the last chain) is small: a batch of
        # them costs in proportion to its size
        with mock.patch.object(typed, "convert", wraps=typed.convert) as calls:
            dispatcher._dispatch("evaluate", [node])
        self.assertLess(calls.call_count, 10 * typed._size([node]) + 200)

        # A large legitimate list
        values = list(range(1000000))
        self.assertEqual(convert(values, List[int]), values)

    def test_translation_budget(self):
        """
        The class translation of a whole sub-value is charged on the budget:
        a recursive union translating its subtree at each level is refused
        instead of costing depth x size
        """
        dispatcher = self.make_dispatcher()
        dispatcher.json_config.classes.add(Add)
        dispatcher.json_config.classes.add(Mul)
        pad = list(range(2000))
        for method, leaf, wrap in (
            # The leaf is refused by the annotation, accepted by jsonclass
            (
                "evaluate",
                {"__jsonclass__": ["Add", {"left": "x", "right": pad}]},
                lambda sub: {
                    "__jsonclass__": ["Mul", {"left": sub, "right": 1}]
                },
            ),
            ("walk", pad, lambda sub: {"sub": sub, "tag": "s"}),
        ):
            value = leaf
            for _ in range(50):
                value = wrap(value)
            with self.subTest(method=method):
                with mock.patch.object(
                    jsonclass, "load", wraps=jsonclass.load
                ) as load, mock.patch.object(
                    typed, "_size", wraps=typed._size
                ) as size:
                    fault = dispatcher._dispatch(method, [value])
                self.assertEqual(fault.faultCode, -32602)
                # The budget (10 per value) plus the walk exhausting it, not
                # once per level
                self.assertLess(load.call_count, 13 * len(pad))
                self.assertLess(size.call_count, 15)

        # Legitimate values still translated
        value = 1
        for _ in range(50):
            value = {"__jsonclass__": ["Add", {"left": value, "right": 2}]}
        self.assertIsInstance(dispatcher._dispatch("evaluate", [value]), Add)
        value = {"sub": list(range(500000)), "tag": 1}
        self.assertEqual(dispatcher._dispatch("walk", [value]), "Tagged")

    def test_constructor_errors_not_quoted(self):
        """
        The text of an exception raised by a constructor goes to the logs, not
        to the peer, unlike the errors of the class translation itself, unless
        the details are explicitly allowed
        """

        class Leaky(object):
            def __init__(self, value):
                raise RuntimeError("secret")

        class LeakyType(object):
            # jsonclass translates a TypeError: it must not quote this one
            def __init__(self, value):
                raise TypeError("secret")

        for use_annotations, details in itertools.product(
            (False, True), (False, True)
        ):
            config = jsonrpclib.config.Config(
                use_annotations=use_annotations,
                send_exception_details=details,
            )
            config.classes.add(Leaky)
            config.classes.add(LeakyType)
            dispatcher = SimpleJSONRPCDispatcher(config=config)
            dispatcher.register_function(untyped)
            for name in ("Leaky", "LeakyType", "Unknown"):
                request = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "untyped",
                        "params": [{"__jsonclass__": [name, [1]]}, 2],
                    }
                )
                with self.subTest(
                    annotations=use_annotations, details=details, name=name
                ):
                    with self.assertLogs("jsonrpclib", "DEBUG") as logs:
                        answer = dispatcher._marshaled_dispatch(request)
                        logging.getLogger("jsonrpclib").debug("end")
                    expected = {
                        "Leaky": "RuntimeError",
                        "LeakyType": "Error instantiating LeakyType",
                    }
                    self.assertIn(expected.get(name, "not registered"), answer)
                    quoted = details and name != "Unknown"
                    self.assertEqual("secret" in answer, quoted)
                    if not details:
                        self.assertEqual(
                            "secret" in "".join(logs.output),
                            name != "Unknown",
                        )

        # Same for a converter and a __post_init__ refusing a value
        for converter, details in itertools.product(
            (False, True), (False, True)
        ):
            config = jsonrpclib.config.Config(
                use_annotations=True, send_exception_details=details
            )
            if converter:
                # Raises the ValueError itself (restoring() would convert it)
                config.converters[Counter] = lambda value: Counter(**value)
            dispatcher = SimpleJSONRPCDispatcher(config=config)
            dispatcher.register_function(count)
            request = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "count",
                    "params": [{"name": ""}],
                }
            )
            with self.subTest(converter=converter, details=details):
                with self.assertLogs("jsonrpclib", "WARNING") as logs:
                    answer = dispatcher._marshaled_dispatch(request)
                self.assertIn("-32602", answer)
                self.assertEqual("empty name" in answer, details)
                self.assertIn("empty name", "".join(logs.output))

    @unittest.skipIf(sys.version_info < (3, 14), "Lazy annotations: 3.14+")
    def test_lazy_annotations(self):
        """
        Unresolvable lazy annotations leave the parameters unconverted, as
        string annotations do, instead of failing each call
        """
        namespace = {}
        exec("def lazy(name: Undefined) -> str:\n    return name", namespace)
        dispatcher = self.make_dispatcher()
        dispatcher.register_function(namespace["lazy"])
        with self.assertLogs("jsonrpclib", "WARNING"):
            self.assertEqual(dispatcher._dispatch("lazy", ["a"]), "a")

    def test_deep_nesting_log(self):
        """A value nested by the peer beyond the stack logs a single line"""
        dispatcher = self.make_dispatcher()
        self.assertEqual(dispatcher._dispatch("depth", [nested(10)]), 11)
        with self.assertLogs("jsonrpclib", "DEBUG") as logs:
            fault = dispatcher._dispatch(
                "depth", [nested(sys.getrecursionlimit())]
            )
        self.assertEqual(fault.faultCode, -32602)
        self.assertEqual(len(logs.output), 1)
        self.assertLess(len(logs.output[0]), 200)

    def test_disabled(self):
        """Without the flag, parameters are given as they are"""
        dispatcher = self.make_dispatcher(False)
        self.assertEqual(
            dispatcher._dispatch("untyped", [{"x": "1"}, 2]), [{"x": "1"}, 2]
        )
        # move() gets a dict: its attribute access fails as before
        fault = dispatcher._dispatch("move", [{"x": 1}, 2])
        self.assertEqual(fault.faultCode, -32603)

    def test_converters_copied(self):
        """Copies of a configuration don't share their converters"""
        config = jsonrpclib.config.Config()
        config.converters[Counter] = restoring(Counter)
        copy = config.copy()
        self.assertEqual(copy.converters, config.converters)
        copy.converters.clear()
        self.assertIn(Counter, config.converters)

    def test_wrong_arity(self):
        """
        Parameters which don't bind to the signature are refused, even when
        a decorator accepts them, unless it declares its own signature
        """

        def with_token(func):
            @functools.wraps(func)
            def wrapper(*args, token=None, **kwargs):
                return func(*args, **kwargs)

            return wrapper

        def declared(func):
            wrapper = with_token(func)
            signature = inspect.signature(func)
            wrapper.__signature__ = signature.replace(
                parameters=list(signature.parameters.values())
                + [
                    inspect.Parameter(
                        "token", inspect.Parameter.KEYWORD_ONLY, default=None
                    )
                ]
            )
            return wrapper

        dispatcher = self.make_dispatcher()
        dispatcher.register_function(with_token(move), "wrapped")
        dispatcher.register_function(declared(move), "declared")
        for method, params, expected in (
            ("move", [{"x": 1}], "dx"),
            ("untyped", [1], "untyped()"),
            ("wrapped", {"point": {"x": "1"}, "dx": 1, "token": "t"}, "token"),
            ("declared", {"point": {"x": "1"}, "dx": 1, "token": "t"}, "x"),
            ("declared", {"point": {"x": 1}, "dx": 1, "token": "t"}, None),
            # The name chosen by the peer is bounded
            ("move", {"point": {"x": 1}, "dx": 1, "k" * 100000: 1}, "kkk"),
        ):
            with self.subTest(method=method, params=params):
                result = dispatcher._dispatch(method, params)
                if expected is None:
                    self.assertEqual(result, Point(2, 0))
                else:
                    self.assertEqual(result.faultCode, -32602)
                    self.assertIn(expected, result.faultString)
                    self.assertLess(len(result.faultString), 1000)

    def test_with_jsonclass(self):
        """
        With class translation on too, the annotations choose the class and
        jsonclass translates the rest, per call, in both dispatchers
        """
        config = jsonrpclib.config.Config(use_annotations=True)
        config.classes.add(Point)
        point = {"__jsonclass__": ["tests.test_typed.Point", {"x": 1}]}
        unknown = {"__jsonclass__": ["os.system", {"x": 1}]}
        received = []

        def custom(method, params):
            received.append(params)
            return "custom"

        def request(method, *params):
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "method": method,
                "params": params,
            }

        # (request, dispatch method, result or error code, error detail)
        cases = [
            (request("move", point, 2), None, Point(3, 0), None),
            # The annotation names the class, not the peer
            (request("move", unknown, 2), None, Point(3, 0), None),
            (
                request("move", dict(point, admin=True), 2),
                None,
                -32602,
                "point.admin",
            ),
            (
                request("move", {"__jsonclass__": ["P", {"x": "1"}]}, 2),
                None,
                -32602,
                "point.x",
            ),
            (
                request(
                    "deferred",
                    point,
                    {"__jsonclass__": ["decimal.Decimal", ["1.5"]]},
                ),
                None,
                "1 1.5",
                None,
            ),
            # No annotation: translated by jsonclass, refused per call
            (request("untyped", point, 1), None, [Point(1, 0), 1], None),
            (request("untyped", unknown, 1), None, -32602, "translation"),
            # Annotations without rule for the class: translated once
            (
                request("kinds", [point], {"a": point}, point),
                None,
                ["Point", "Point", "Point"],
                None,
            ),
            # Nothing is built for an unknown method
            (request("nothing", unknown), None, -32601, None),
            # A custom dispatch method gets translated parameters
            (request("any", point), custom, "custom", None),
            (request("any", unknown), custom, -32602, "translation"),
            # ... and never an object in place of them
            (dict(request("any"), params=point), custom, -32602, "params"),
        ]

        def check(answer, expected, detail):
            answer = loads(answer, config)
            self.assertEqual(answer["id"], 1)
            if isinstance(expected, int) and not isinstance(expected, bool):
                self.assertEqual(answer["error"]["code"], expected)
                if detail is not None:
                    self.assertIn(detail, answer["error"]["message"])
            else:
                self.assertEqual(answer["result"], expected)

        sync = SimpleJSONRPCDispatcher(config=config)
        dispatchers = [sync]
        if AsyncJSONRPCServer is not None:
            loop = asyncio.new_event_loop()
            self.addCleanup(loop.close)
            async_server = AsyncJSONRPCServer(("localhost", 0), config=config)
            dispatchers.append(async_server)
        for dispatcher in dispatchers:
            for func in (move, untyped, deferred, kinds):
                dispatcher.register_function(func)

        for body, dispatch_method, expected, detail in cases:
            with self.subTest(body=body):
                del received[:]
                check(
                    sync._marshaled_dispatch(json.dumps(body), dispatch_method),
                    expected,
                    detail,
                )
                if dispatch_method is not None and expected == "custom":
                    self.assertEqual(received, [[Point(1, 0)]])
                if AsyncJSONRPCServer is not None:
                    check(
                        loop.run_until_complete(
                            async_server._async_marshaled_dispatch(
                                json.dumps(body), dispatch_method
                            )
                        ),
                        expected,
                        detail,
                    )

        # Each call of a system.multicall is translated and checked on its own
        sync.register_multicall_functions()
        call = {"methodName": "move", "params": [dict(point, admin=True), 2]}
        answer = json.loads(
            sync._marshaled_dispatch(
                json.dumps(request("system.multicall", [call]))
            )
        )
        self.assertEqual(answer["result"][0]["faultCode"], -32602)

        # A subclass overriding _dispatch gets translated parameters
        class Custom(SimpleJSONRPCDispatcher):
            def _dispatch(self, method, params, config=None):
                return [type(params[0]).__name__, type(params).__name__]

        check(
            Custom(config=config)._marshaled_dispatch(
                json.dumps(request("any", point))
            ),
            ["Point", "list"],
            None,
        )

        # A registered instance with its own _dispatch gets translated
        # parameters too
        class Instance(object):
            def _dispatch(self, method, params):
                return type(params[0]).__name__

        with_instance = SimpleJSONRPCDispatcher(config=config)
        with_instance.register_instance(Instance())
        check(
            with_instance._marshaled_dispatch(
                json.dumps(request("any", point))
            ),
            "Point",
            None,
        )

        # Errors are per call in a batch
        batch = [request("move", point, 2), request("untyped", unknown, 1)]
        batch[1]["id"] = 2
        answers = json.loads(sync._marshaled_dispatch(json.dumps(batch)))
        self.assertEqual([answer["id"] for answer in answers], [1, 2])
        self.assertIn("result", answers[0])
        self.assertEqual(answers[1]["error"]["code"], -32602)

        # A request rebuilt between parsing and dispatch (as a format
        # converter does), or already translated, is still translated
        translating = jsonrpclib.config.Config()
        translating.classes.add(Point)
        for name, prepare in (
            ("rebuilt", lambda req: json.loads(json.dumps(req))),
            ("translated", lambda req: loads(json.dumps(req), translating)),
        ):
            for body, dispatch_method, expected in (
                (
                    request("kinds", [point], {"a": point}, point),
                    None,
                    ["Point", "Point", "Point"],
                ),
                (request("any", point), custom, "custom"),
            ):
                with self.subTest(prepare=name, body=body):
                    del received[:]
                    parsed = sync._parse_request(json.dumps(body))[0]
                    answer = sync._unmarshaled_dispatch(
                        prepare(parsed), dispatch_method
                    )
                    check(json.dumps(answer), expected, None)
                    if dispatch_method is not None:
                        self.assertEqual(received, [[Point(1, 0)]])
                    if AsyncJSONRPCServer is not None:
                        parsed = async_server._parse_request(json.dumps(body))
                        answer = loop.run_until_complete(
                            async_server._async_single_dispatch(
                                prepare(parsed[0]), dispatch_method
                            )
                        )
                        check(json.dumps(answer), expected, None)


class SerializationTests(unittest.TestCase):
    """
    Tests the output of dataclasses
    """

    def test_plain(self):
        """Without jsonclass, dataclasses are dumped as dictionaries"""
        config = jsonrpclib.config.Config(use_jsonclass=False)
        shape = Shape("a", [Point(1, 2)], {"t": Point(3)})
        request = loads(dumps([shape], "m", config=config), config)
        self.assertEqual(
            request["params"],
            [
                {
                    "name": "a",
                    "points": [{"x": 1, "y": 2}],
                    "tags": {"t": {"x": 3, "y": 0}},
                    "area": 0.0,
                }
            ],
        )
        self.assertEqual(convert(request["params"][0], Shape), shape)

        # Nested beyond the recursion limit: as deep as the JSON library goes
        value = 1
        for _ in range(sys.getrecursionlimit() + 100):
            value = [value]
        try:
            expected = jsonrpclib.jdumps(value)
        except (RecursionError, OverflowError):
            # Refused by the JSON library itself (ujson: OverflowError)
            expected = None
        if expected is not None:
            self.assertIn(expected, dumps([value], "m", config=config))

    def test_ignored_fields(self):
        """The ignore attribute and argument are honoured for dataclasses"""
        account = Account("me", "secret")
        for config in (
            jsonrpclib.config.Config(),
            jsonrpclib.config.Config(use_jsonclass=False),
        ):
            with self.subTest(use_jsonclass=config.use_jsonclass):
                self.assertNotIn("secret", dumps([account], "m", config=config))
        dumped = jsonclass.dump(Account("me", "x"), ignore=["login"])
        self.assertEqual(dumped["__jsonclass__"][1], {})

    def test_private_fields(self):
        """
        The dataclass fields whose name starts with an underscore are neither
        sent nor read, unless allowed
        """
        wallet = Wallet("w", "secret seed")
        for use_jsonclass in (True, False):
            for allowed in (False, True):
                config = jsonrpclib.config.Config(
                    use_jsonclass=use_jsonclass,
                    allow_private_attributes=allowed,
                )
                config.classes.add(Wallet)
                with self.subTest(jsonclass=use_jsonclass, allowed=allowed):
                    data = dumps([wallet], "m", config=config)
                    self.assertEqual("secret seed" in data, allowed)

                    # Received with the jsonclass format of the peer
                    received = loads(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "m",
                                "id": 1,
                                "params": [
                                    {
                                        "__jsonclass__": [
                                            "tests.test_typed.Wallet",
                                            {"name": "w", "_seed": "evil"},
                                        ]
                                    }
                                ],
                            }
                        ),
                        config,
                    )["params"][0]
                    if use_jsonclass:
                        self.assertEqual(
                            received._seed, "evil" if allowed else ""
                        )

                    # Given by position
                    name = "tests.test_typed.Wallet"
                    entry = {"__jsonclass__": [name, ["w"]]}
                    self.assertEqual(
                        jsonclass.load(entry, config=config), Wallet("w")
                    )
                    entry = {"__jsonclass__": [name, ["w", "evil"]]}
                    if allowed:
                        self.assertEqual(
                            jsonclass.load(entry, config=config)._seed, "evil"
                        )
                    else:
                        with self.assertRaises(jsonclass.TranslationError):
                            jsonclass.load(entry, config=config)

                    converted = convert(
                        {"name": "w", "_seed": "evil"},
                        Wallet,
                        allow_private_attributes=allowed,
                    )
                    self.assertEqual(converted._seed, "evil" if allowed else "")

                    # Through the dispatcher, by the annotations
                    config.use_annotations = True
                    dispatcher = SimpleJSONRPCDispatcher(config=config)
                    dispatcher.register_function(
                        lambda wallet: wallet._seed, "seed"
                    )
                    dispatcher.funcs["seed"].__annotations__ = {
                        "wallet": Wallet
                    }
                    answer = json.loads(
                        dispatcher._marshaled_dispatch(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "seed",
                                    "id": 1,
                                    "params": [{"name": "w", "_seed": "evil"}],
                                }
                            )
                        )
                    )
                    self.assertEqual(
                        answer["result"], "evil" if allowed else ""
                    )

    def test_flag_off_unchanged(self):
        """Without dataclasses, the flag-off path gives the values as is"""
        config = jsonrpclib.config.Config(use_jsonclass=False)
        ordered = OrderedDict([("b", 1), ("a", 2)])
        pair = Pair(1, 2)
        for params in ([ordered], [pair], [(1, 2)], {"k": ordered}):
            with self.subTest(params=params):
                payload = protocol.dump(params, "m", config=config)
                self.assertIs(payload["params"], params)

        cycle = []
        cycle.append(cycle)
        # The type of the error depends on the JSON library
        with self.assertRaises((ValueError, TypeError, OverflowError)):
            dumps([cycle, Point(1)], "m", config=config)

    def test_jsonclass(self):
        """With jsonclass, registered dataclasses are rebuilt, nested too"""
        config = jsonrpclib.config.Config()
        config.classes.add(Point)
        config.classes.add(Shape)
        shape = Shape("a", [Point(1, 2)], {"t": Point(3)})
        shape.area = 4.5
        request = loads(dumps([shape], "m", config=config), config)
        self.assertEqual(request["params"], [shape])
        self.assertEqual(request["params"][0].area, 4.5)

        # Non-init fields at the top level, as the 1.2 clients read them
        dumped = jsonclass.dump(shape, config=config)
        self.assertEqual(dumped["area"], 4.5)
        self.assertNotIn("area", dumped["__jsonclass__"][1])

        # Frozen: the non-init fields are computed, neither sent nor read
        config.classes.add(Counter)
        dumped = jsonclass.dump(Counter("c"), config=config)
        self.assertEqual(list(dumped), ["__jsonclass__"])
        self.assertEqual(dumped["__jsonclass__"][1], {"name": "c"})
        dumped["hits"] = 5
        self.assertEqual(jsonclass.load(dumped, config=config).hits, 0)

        # A dataclass given as a value is a class, not an instance
        self.assertEqual(jsonclass.dump(Point)["__jsonclass__"][0][-4:], "type")


class RoundTripTests(unittest.TestCase):
    """
    Tests the conversion through HTTP
    """

    def test_http(self):
        """Server-side conversion and client-side convert()"""
        config = jsonrpclib.config.Config(
            use_annotations=True, use_jsonclass=False
        )
        srv = SimpleJSONRPCServer((HOST, 0), config=config, logRequests=False)
        srv.register_function(move)
        thread = threading.Thread(target=srv.serve_forever)
        thread.daemon = True
        thread.start()

        try:
            port = srv.socket.getsockname()[1]
            client = ServerProxy(
                "http://{0}:{1}".format(HOST, port), config=config
            )
            result = client.move(Point(1, 2), 3)
            self.assertEqual(result, {"x": 4, "y": 2})
            self.assertEqual(convert(result, Point), Point(4, 2))

            with self.assertRaises(ProtocolError) as ctx:
                client.move({"x": "1"}, 3)
            self.assertEqual(ctx.exception.args[0][0], -32602)
            self.assertIn("point.x", ctx.exception.args[0][1])
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(5)


try:
    from pydantic import BaseModel
except ImportError:
    BaseModel = None


@unittest.skipIf(BaseModel is None, "Pydantic not found.")
class PydanticTests(unittest.TestCase):
    """
    Tests the delegation to Pydantic models
    """

    def test_model(self):
        class Model(BaseModel):
            value: int

        self.assertEqual(convert({"value": 1}, Model).value, 1)
        with self.assertRaises(ConversionError) as ctx:
            convert({"value": "secret"}, Model)
        self.assertNotIn("secret", str(ctx.exception))

    def test_hash_collisions(self):
        """
        Pydantic builds its sets and dictionaries itself: the values of the
        same hash are refused before
        """

        class Model(BaseModel):
            items: Set[int]
            table: Dict[int, int]

        self.assertEqual(
            convert({"items": [1, 2], "table": {"3": 4}}, Model).table, {3: 4}
        )
        for value in (
            {"items": COLLIDING, "table": {}},
            {"items": [], "table": {str(k): 1 for k in COLLIDING}},
        ):
            with self.subTest(value=sorted(value)):
                with self.assertRaises(ConversionError) as ctx:
                    convert(value, Model)
                self.assertIn("hash collisions", str(ctx.exception))
