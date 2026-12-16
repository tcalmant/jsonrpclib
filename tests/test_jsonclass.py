#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests the jsonclass module, for bean (de)serialization

:license: Apache License 2.0
"""

# Standard library
import collections
import datetime
import itertools
import sys

try:
    import unittest2 as unittest
except ImportError:
    import unittest  # type: ignore

try:
    import enum

    class Color(enum.Enum):
        BLUE = 1
        RED = 2

except ImportError:
    enum = None  # type: ignore

try:
    from decimal import Decimal
except ImportError:
    Decimal = None


# JSON-RPC library
import jsonrpclib.config
import jsonrpclib.jsonlib
from jsonrpclib.jsonclass import TranslationError, dump, load
from tests.utilities import sub_test

# ------------------------------------------------------------------------------


class Bean(object):
    """
    Sample bean
    """

    def __init__(self):
        """
        Sets up members
        """
        self.public = 42
        self._protected = [1, 2, 3]
        self.__private = True

    def __eq__(self, other):
        """
        Checks equality
        """
        return (
            self.public == other.public
            and self._protected == other._protected
            and self.__private == other.__private
        )


class InheritanceBean(Bean):
    """
    Child bean
    """

    def __init__(self):
        """
        Sets up members
        """
        Bean.__init__(self)
        self.first = True
        self._second = [1, 2, 3]
        self.__third = {1: "string", "string": 1}

    def __eq__(self, other):
        """
        Checks equality
        """
        return (
            Bean.__eq__(self, other)
            and self.first == other.first
            and self._second == other._second
            and self.__third == other.__third
        )


class SerializableBean(object):
    """
    Sample bean which requires constructor arguments, and therefore describes
    them itself through a serialization method (see the documentation)
    """

    foo = "bar"

    def __init__(self, first, second):
        """
        Sets up members
        """
        self.first = first
        self.second = second

    def _serialize(self):
        """
        Returns the constructor arguments and the attributes of this bean
        """
        return ([self.first, self.second], {"foo": self.foo})

    def __eq__(self, other):
        """
        Checks equality
        """
        return (
            self.first == other.first
            and self.second == other.second
            and self.foo == other.foo
        )


class SlotBean(object):
    """
    Sample bean using slots: private fields are not usable (yet)
    """

    __slots__ = ("public", "_protected")

    def __init__(self):
        """
        Sets up members
        """
        self.public = 42
        self._protected = [1, 2, 3]

    def __eq__(self, other):
        """
        Checks equality
        """
        return (
            self.public == other.public and self._protected == other._protected
        )


class InheritanceSlotBean(SlotBean):
    """
    Child bean using slots
    """

    __slots__ = ("first", "_second")

    def __init__(self):
        """
        Sets up members
        """
        SlotBean.__init__(self)
        self.first = True
        self._second = [1, 2, 3]

    def __eq__(self, other):
        """
        Checks equality
        """
        return (
            SlotBean.__eq__(self, other)
            and self.first == other.first
            and self._second == other._second
        )


class SecondInheritanceSlotBean(InheritanceSlotBean):
    """
    Grand-child bean using slots
    """

    __slots__ = ("third", "_fourth")

    def __init__(self):
        """
        Sets up members
        """
        InheritanceSlotBean.__init__(self)
        self.third = False
        self._fourth = [4, 5, 6]

    def __eq__(self, other):
        """
        Checks equality
        """
        return (
            InheritanceSlotBean.__eq__(self, other)
            and self.third == other.third
            and self._fourth == other._fourth
        )


# ------------------------------------------------------------------------------


class SerializationTests(unittest.TestCase):
    """
    Checks the behavior of jsonclass
    """

    def setUp(self):
        """
        Tests initialization
        """
        # Compatibility issue between Python 2 & 3
        if sys.version_info[0] < 3:
            self.assertCountEqual = self.assertItemsEqual

        # Beans are not loaded unless they are declared: prepare a
        # configuration which accepts the ones used in these tests
        self.config = jsonrpclib.config.Config()
        for clazz in (
            Bean,
            InheritanceBean,
            SerializableBean,
            SlotBean,
            InheritanceSlotBean,
            SecondInheritanceSlotBean,
        ):
            self.config.classes.add(clazz)

        if enum is not None:
            self.config.classes.add(Color)

    def test_primitive(self):
        """
        Tests dump & load of primitive types
        """
        for value in (42, 42.12, "string", True, False, None):
            # Dump..
            serialized = dump(value)
            # Reload...
            deserialized = load(serialized)

            self.assertIs(
                type(serialized),
                type(value),
                "Type changed during serialization",
            )
            self.assertIs(
                type(deserialized),
                type(value),
                "Type changed during deserialization",
            )

            self.assertEqual(
                serialized, value, "Value changed during serialization"
            )
            self.assertEqual(
                deserialized, value, "Value changed during deserialization"
            )

    def test_iterable(self):
        """
        Tests dump & load of iterable types
        """
        tuple_values = (42, 42.12, "string", True, False, None)
        list_values = list(tuple_values)
        set_values = set(tuple_values)
        frozen_values = frozenset(tuple_values)

        for iterable in (tuple_values, list_values, set_values, frozen_values):
            # Dump...
            serialized = dump(iterable)
            # Reload...
            deserialized = load(serialized)

            self.assertIs(
                type(serialized), list, "Dumped iterable should be a list"
            )
            self.assertIs(
                type(deserialized), list, "Loaded iterable should be a list"
            )

            # Check content
            self.assertCountEqual(
                deserialized, tuple_values, "Values order changed"
            )

    def test_dictionary(self):
        """
        Tests dump & load of dictionaries
        """
        dictionary = {
            "int": 42,
            "float": 42.2,
            None: "string",
            True: False,
            42.1: None,
            "dict": {"sub": 1},
            "list": [1, 2, 3],
        }

        # Dump it
        serialized = dump(dictionary)
        # Reload it
        deserialized = load(serialized)

        self.assertDictEqual(deserialized, dictionary)

    def test_object(self):
        """
        Tests dump & load of a custom type
        """
        types = {
            Bean: ("public", "_protected", "_Bean__private"),
            InheritanceBean: ("public", "_protected", "first", "_second"),
            SlotBean: ("public", "_protected"),
            InheritanceSlotBean: ("public", "_protected", "first", "_second"),
            SecondInheritanceSlotBean: (
                "public",
                "_protected",
                "first",
                "_second",
                "third",
                "_fourth",
            ),
        }

        private_config = self.config.copy()
        private_config.allow_private_attributes = True

        for (clazz, fields), config in itertools.product(
            types.items(), (self.config, private_config)
        ):
            # Prepare the bean
            data = clazz()

            # Dump it...
            serialized = dump(data, config=config)

            # Check serialized content: private attributes are only sent
            # when explicitly allowed
            self.assertIn("__jsonclass__", serialized)
            for field in fields:
                if config.allow_private_attributes or field[0] != "_":
                    self.assertIn(field, serialized)
                else:
                    self.assertNotIn(field, serialized)

            # Check class name
            self.assertEqual(
                serialized["__jsonclass__"][0],
                "{0}.{1}".format(clazz.__module__, clazz.__name__),
            )

            # Reload it
            deserialized = load(serialized, config=config)

            # Dictionary is left as-is
            self.assertIn(
                "__jsonclass__",
                serialized,
                "Serialized dictionary has been modified",
            )
            self.assertFalse(
                hasattr(deserialized, "__jsonclass__"),
                "The deserialized bean shouldn't have a "
                "__jsonclass__ attribute",
            )

            # Check deserialized value
            self.assertIs(type(deserialized), type(data))
            self.assertEqual(
                deserialized, data, "Source and deserialized bean are not equal"
            )

    def test_load_ignores_private_attributes(self):
        """
        Tests that the peer can't set the private attributes of a bean, unless
        explicitly allowed
        """
        private_config = self.config.copy()
        private_config.allow_private_attributes = True

        for name, value in (
            ("_protected", "forged"),
            ("_Bean__private", "forged"),
            ("__dict__", {"public": "forged"}),
        ):
            payload = {"__jsonclass__": ["Bean", []], name: value}
            with sub_test(self, name=name):
                bean = load(payload, config=self.config)
                self.assertEqual(Bean(), bean)

                if name != "__dict__":
                    bean = load(payload, config=private_config)
                    self.assertEqual("forged", getattr(bean, name))

    def test_config_custom(self):
        """
        Tests configured custom serializer
        """
        # Get the current time object
        now = datetime.datetime.now()

        # Check if it is correctly serialized
        std_serialized = dump(now)
        self.assertEqual(
            std_serialized["__jsonclass__"][0], "datetime.datetime"
        )

        # Configure a custom serializer
        def datetime_serializer(
            obj, serialize_method, ignore_attribute, ignore, config
        ):
            """
            Custom datetime serializer (returns an ISO date string)
            """
            self.assertIs(type(obj), datetime.datetime)
            return obj.isoformat()

        handlers = {datetime.datetime: datetime_serializer}
        config = jsonrpclib.config.Config(serialize_handlers=handlers)

        # Dump with out configuration
        custom_serialized = dump(now, config=config)

        # This should be a raw string
        self.assertEqual(custom_serialized, now.isoformat())

    def test_enum(self):
        """
        Tests the serialization of enumerations
        """
        if enum is None:
            self.skipTest("enum package not available.")

        for data in (Color.BLUE, Color.RED):
            # Serialization
            enum_serialized = dump(data)
            self.assertIn(Color.__name__, enum_serialized["__jsonclass__"][0])
            self.assertEqual(data.value, enum_serialized["__jsonclass__"][1][0])

            # Loading
            result = load(enum_serialized, config=self.config)
            self.assertEqual(data, result)

        # Embedded
        data = [Color.BLUE, Color.RED]
        serialized = dump(data)
        result = load(serialized, config=self.config)
        self.assertListEqual(data, result)

        # A flag only accepts the combinations of its members, and builds a
        # bounded number of them: the class keeps each one forever
        if getattr(enum, "Flag", None) is None:
            return
        wide = enum.Flag(
            "Wide", [("B{0}".format(i), 1 << i) for i in range(16)]
        )
        self.config.classes.add(wide)
        for value in range(1, 1000):
            payload = {"__jsonclass__": ["Wide", [value]]}
            try:
                self.assertEqual(load(payload, config=self.config).value, value)
            except TranslationError:
                pass
        self.assertLessEqual(
            len(wide._value2member_map_),
            16 + jsonrpclib.jsonclass.MAX_FLAG_COMBINATIONS,
        )
        for params in ([1 << 16], [-1], [True], [1, 2], {"value": 1}):
            payload = {"__jsonclass__": ["Wide", params]}
            self.assertRaises(
                TranslationError, load, payload, config=self.config
            )

    def test_decimal(self):
        """
        Tests the serialization of decimal.Decimal

        decimal.Decimal is always accepted by load(), even with the default
        (restrictive) configuration and with a classes registry set.
        """
        if Decimal is None:
            self.skipTest("decimal package not available.")

        for config in (None, self.config):
            for d in (1.1, "3.2"):
                d_dec = Decimal(d)
                serialized = dump(d_dec)
                if config is None:
                    # Default configuration
                    result = load(serialized)
                else:
                    result = load(serialized, config=config)

                self.assertIsInstance(result, Decimal)
                self.assertEqual(result, d_dec)

    def test_decimal_refused_values(self):
        """
        Tests that the Decimal values which bypass a check (NaN, Infinity) or
        are costly to convert (huge exponent) are refused
        """
        if Decimal is None:
            self.skipTest("decimal package not available.")

        allow_nan = jsonrpclib.config.Config(allow_nan=True)
        for value, allowed_with_nan in (
            ("NaN", True),
            ("sNaN", True),
            ("Infinity", True),
            ("-Infinity", True),
            ("1e1000000", False),
            ("1e-1000000", False),
        ):
            payload = {"__jsonclass__": ["decimal.Decimal", [value]]}
            with sub_test(self, value=value):
                self.assertRaises(TranslationError, load, payload)
                if allowed_with_nan:
                    self.assertFalse(
                        load(payload, config=allow_nan).is_finite()
                    )
                    self.assertRaises(ValueError, dump, Decimal(value))
                    dump(Decimal(value), config=allow_nan)
                else:
                    self.assertRaises(
                        TranslationError, load, payload, config=allow_nan
                    )

        # Nor too many digits, where Python doesn't bound them (forced here)
        bounded = jsonrpclib.jsonlib.BOUNDED_DIGITS
        jsonrpclib.jsonlib.BOUNDED_DIGITS = False
        try:
            for value, refused in (
                ("0." + "7" * 4300, False),
                ("0." + "7" * 4301, True),
                # Few digits, but a long text: converted by the constructor
                # of the Python implementation (2.7)
                ("1e" + "0" * 4400 + "1", True),
            ):
                payload = {"__jsonclass__": ["decimal.Decimal", [value]]}
                with sub_test(self, value=value[:10], size=len(value)):
                    if refused:
                        self.assertRaises(TranslationError, load, payload)
                    else:
                        self.assertEqual(Decimal(value), load(payload))
        finally:
            jsonrpclib.jsonlib.BOUNDED_DIGITS = bounded

        # Nor through the attributes set after the construction, which the C
        # implementation refuses but not the Python one (Python 2.7)
        private = jsonrpclib.config.Config(allow_private_attributes=True)
        for attributes in (
            {"_exp": 100000000},
            {"_exp": "n", "_is_special": True},
        ):
            payload = {"__jsonclass__": ["decimal.Decimal", ["1"]]}
            payload.update(attributes)
            with sub_test(self, attributes=attributes):
                self.assertRaises(
                    (TranslationError, AttributeError),
                    load,
                    payload,
                    config=private,
                )

    def test_load_unknown_module(self):
        """
        Tests that loading a __jsonclass__ pointing to a non-existent module
        raises TranslationError
        """
        obj = {"__jsonclass__": ["nonexistent_module_xyz.SomeClass", []]}
        self.assertRaises(TranslationError, load, obj)

        # Same result when dynamic classes are allowed: the import fails
        dynamic_config = jsonrpclib.config.Config(allow_dynamic_classes=True)
        self.assertRaises(TranslationError, load, obj, None, dynamic_config)

    def test_load_refuses_unregistered_class(self):
        """
        Tests that an unregistered class is not imported with the default
        configuration
        """
        obj = {"__jsonclass__": ["collections.OrderedDict", [{"pwned": 1}]]}

        # Default configuration: refused
        self.assertRaises(TranslationError, load, dict(obj))

        # Explicit default configuration: refused too
        self.assertRaises(
            TranslationError, load, dict(obj), None, jsonrpclib.config.Config()
        )

        # A registry which doesn't contain the class: still refused
        self.assertRaises(TranslationError, load, dict(obj), None, self.config)

    def test_load_registered_class(self):
        """
        Tests that a registered class is loaded, without allowing dynamic
        classes
        """
        obj = {"__jsonclass__": ["collections.OrderedDict", [{"pwned": 1}]]}

        # Registration by full name
        config = jsonrpclib.config.Config()
        config.classes.add(collections.OrderedDict, "collections.OrderedDict")
        self.assertIsInstance(load(dict(obj), config=config), dict)

        # Registration by short name
        config = jsonrpclib.config.Config()
        config.classes.add(collections.OrderedDict)
        self.assertIsInstance(load(dict(obj), config=config), dict)

    def test_load_allow_dynamic_classes(self):
        """
        Tests that the previous behaviour can be restored explicitly
        """
        obj = {"__jsonclass__": ["collections.OrderedDict", [{"pwned": 1}]]}

        config = jsonrpclib.config.Config(allow_dynamic_classes=True)
        result = load(dict(obj), config=config)
        self.assertIsInstance(result, collections.OrderedDict)
        self.assertEqual(result, {"pwned": 1})

        # A class name without a module can't be imported
        self.assertRaises(
            TranslationError,
            load,
            {"__jsonclass__": ["OrderedDict", []]},
            None,
            config,
        )

    def test_load_beans_refused_by_default(self):
        """
        Tests that the beans of this module are refused with the default
        configuration, i.e. that the registry is what makes them loadable
        """
        serialized = dump(Bean())
        self.assertRaises(TranslationError, load, serialized)

        # ... but they are loaded with the test configuration
        self.assertIsInstance(load(serialized, config=self.config), Bean)

    def test_serialize_method(self):
        """
        Tests the custom serialization method: a class which can't be rebuilt
        from its attributes describes its constructor arguments itself
        """
        data = SerializableBean("first", 2)
        serialized = dump(data)

        # The constructor arguments are kept in the __jsonclass__ entry, the
        # attributes next to it
        self.assertEqual(
            "{0}.{1}".format(
                SerializableBean.__module__, SerializableBean.__name__
            ),
            serialized["__jsonclass__"][0],
        )
        self.assertListEqual(["first", 2], list(serialized["__jsonclass__"][1]))
        self.assertEqual("bar", serialized["foo"])

        # Reload it the way the wire does, as the constructor arguments are a
        # list once they have been through JSON
        reloaded = load(
            jsonrpclib.jloads(jsonrpclib.jdumps(serialized)),
            config=self.config,
        )
        self.assertIsInstance(reloaded, SerializableBean)
        self.assertEqual(data, reloaded)

    def test_load_empty_module_name(self):
        """
        Tests that an empty class name is refused
        """
        self.assertRaises(TranslationError, load, {"__jsonclass__": ["", []]})

    def test_load_invalid_module_name(self):
        """
        Tests that a class name with unexpected characters is refused, before
        anything is looked up
        """
        for name in ("bad-name.Class", "module.Class;drop", "a b.C", "../C"):
            self.assertRaises(
                TranslationError,
                load,
                {"__jsonclass__": [name, []]},
                None,
                jsonrpclib.config.Config(allow_dynamic_classes=True),
            )

    def test_load_unknown_class_in_known_module(self):
        """
        Tests the dynamic import of a class which doesn't exist in a module
        which does
        """
        config = jsonrpclib.config.Config(allow_dynamic_classes=True)
        self.assertRaises(
            TranslationError,
            load,
            {"__jsonclass__": ["collections.NoSuchClass", []]},
            None,
            config,
        )

    def test_load_invalid_constructor_arguments(self):
        """
        Tests that a class which can't be built with the given arguments gives
        a TranslationError, not the raw TypeError
        """
        # Bean.__init__ takes no argument: the binding error is quoted
        for params in ([1, 2, 3], {"unexpected": True}):
            try:
                load({"__jsonclass__": ["Bean", params]}, None, self.config)
            except TranslationError as ex:
                self.assertIn("argument", str(ex))
            else:
                self.fail("No error raised")

    def test_load_constructor_arguments_type(self):
        """
        Tests that the constructor arguments must be a list or a dictionary
        """
        for params in ("a string", 42, None, True):
            self.assertRaises(
                TranslationError,
                load,
                {"__jsonclass__": ["Bean", params]},
                None,
                self.config,
            )

    def test_load_keyword_constructor_arguments(self):
        """
        Tests the construction of a bean with keyword arguments
        """
        obj = {"__jsonclass__": ["SerializableBean", {"first": 1, "second": 2}]}
        reloaded = load(obj, config=self.config)

        self.assertIsInstance(reloaded, SerializableBean)
        self.assertEqual(SerializableBean(1, 2), reloaded)

    def test_load_failure_keeps_the_entry(self):
        """
        Tests that a failed load leaves the dictionary as it was received
        """
        self.config.classes.add(SlotBean)
        obj = {"__jsonclass__": ["SlotBean", []], "unknown": 1}
        self.assertRaises(AttributeError, load, obj, config=self.config)
        self.assertEqual({"__jsonclass__": ["SlotBean", []], "unknown": 1}, obj)

    def test_load_built_objects(self):
        """
        Tests that loading what was already loaded changes nothing
        """
        self.config.classes.add(SlotBean)
        bean = load({"__jsonclass__": ["SlotBean", []]}, config=self.config)
        for value in (bean, [bean, {"a": bean}], {"a": [bean]}):
            self.assertEqual(load(value, config=self.config), value)
        self.assertIs(load(bean, config=self.config), bean)

        # Instances of subclasses of the JSON containers are objects too
        class Bag(dict):
            pass

        class Tags(list):
            pass

        for value in (Bag(a=1), Tags([1])):
            self.assertIs(load(value, config=self.config), value)
