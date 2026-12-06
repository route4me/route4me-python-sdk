"""Compatibility checks for the cleaner candidate; no profiling or timing."""

import unittest
from collections import UserDict

from route4me.utils import clean_dict

from profile_requests import clean_single_pass


class AcquisitionFailure(list):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def __iter__(self):
        raise self.error


class ItemsFailure(dict):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def items(self):
        raise self.error


class ComparisonFailure:
    def __init__(self, error):
        self.error = error

    def __ne__(self, other):
        raise self.error


class TruthFailure:
    def __init__(self, error):
        self.error = error

    def __bool__(self):
        raise self.error


class ComparisonTruthFailure(ComparisonFailure):
    def __ne__(self, other):
        return TruthFailure(self.error)


class CleanerCompatibilityTests(unittest.TestCase):
    cleaners = (clean_dict, clean_single_pass)

    def test_ordinary_recursive_values_and_order(self):
        data = {
            "missing": None,
            "empty_string": "",
            "empty_list": [],
            "empty_dict": {},
            "zero": 0,
            "coordinate": 0.0,
            "flag": False,
            "rows": [None, {}, [], "", {"a": 0, "b": None}, [False, 0, 0]],
        }
        expected = {
            "zero": 0, "coordinate": 0.0, "flag": False,
            "rows": ["", {"a": 0}, [False, 0, 0]],
        }
        for cleaner in self.cleaners:
            with self.subTest(cleaner=cleaner.__name__):
                result = cleaner(data)
                self.assertEqual(result, expected)
                self.assertEqual(list(result), list(expected))
                self.assertIs(type(result["coordinate"]), float)
                self.assertIs(result["flag"], False)
                self.assertIn("missing", data)
                self.assertEqual(data["rows"][4], {"a": 0, "b": None})

    def test_completely_empty_containers_and_plain_values(self):
        for cleaner in self.cleaners:
            for value in ([], {}, [None, {}], {"x": [], "y": ""}):
                with self.subTest(cleaner=cleaner.__name__, value=value):
                    self.assertIsNone(cleaner(value))
            for value in (None, "", 0, 0.0, False, "é"):
                self.assertIs(cleaner(value), value)

    def test_iterator_acquisition_failure_is_not_wrapped_at_top_level(self):
        for cleaner in self.cleaners:
            failure = StopIteration("acquiring list iterator")
            with self.subTest(cleaner=cleaner.__name__):
                with self.assertRaises(StopIteration) as caught:
                    cleaner(AcquisitionFailure(failure))
                self.assertIs(caught.exception, failure)
                self.assertIsNone(caught.exception.__cause__)

    def test_nested_iterator_acquisition_failure_is_wrapped_once(self):
        for cleaner in self.cleaners:
            failure = StopIteration("nested iterator")
            with self.subTest(cleaner=cleaner.__name__):
                with self.assertRaisesRegex(RuntimeError, "^generator raised StopIteration$") as caught:
                    cleaner([[AcquisitionFailure(failure)]])
                self.assertIs(caught.exception.__cause__, failure)

    def test_dict_items_and_comparison_stop_preserve_context_boundary(self):
        factories = (
            lambda failure: ItemsFailure(failure),
            lambda failure: {"x": ComparisonFailure(failure)},
            lambda failure: {"x": ComparisonTruthFailure(failure)},
        )
        for cleaner in self.cleaners:
            for factory in factories:
                with self.subTest(cleaner=cleaner.__name__, factory=factory):
                    failure = StopIteration("element failed")
                    with self.assertRaises(StopIteration) as direct:
                        cleaner(factory(failure))
                    self.assertIs(direct.exception, failure)
                    # Fresh error avoids carrying traceback/context between calls.
                    failure = StopIteration("element failed")
                    with self.assertRaisesRegex(RuntimeError, "^generator raised StopIteration$") as nested:
                        cleaner([factory(failure)])
                    self.assertIs(nested.exception.__cause__, failure)

    def test_stop_iteration_subclasses_are_wrapped(self):
        class CustomStop(StopIteration):
            pass

        for cleaner in self.cleaners:
            failure = CustomStop("custom stop")
            with self.assertRaises(RuntimeError) as caught:
                cleaner([ItemsFailure(failure)])
            self.assertIs(caught.exception.__cause__, failure)

    def test_other_exceptions_propagate_unchanged(self):
        for cleaner in self.cleaners:
            for exception_type in (ValueError, TypeError, StopAsyncIteration):
                with self.subTest(cleaner=cleaner.__name__, exception_type=exception_type):
                    failure = exception_type("comparison failed")
                    with self.assertRaises(exception_type) as caught:
                        cleaner([{"x": ComparisonFailure(failure)}])
                    self.assertIs(caught.exception, failure)
                    self.assertIsNone(caught.exception.__cause__)

    def test_iterator_exhaustion_is_normal_and_other_next_errors_propagate(self):
        class Values:
            def __init__(self, failure=None):
                self.position = 0
                self.failure = failure

            def __iter__(self):
                return self

            def __next__(self):
                self.position += 1
                if self.position == 1:
                    return 0
                if self.failure is not None:
                    raise self.failure
                raise StopIteration("normal exhaustion")

        class IteratedList(list):
            def __init__(self, failure=None):
                super().__init__(["stored value is deliberately not iterated"])
                self.failure = failure

            def __iter__(self):
                return Values(self.failure)

        for cleaner in self.cleaners:
            self.assertEqual(cleaner(IteratedList()), [0])
            failure = ValueError("next failed")
            with self.assertRaises(ValueError) as caught:
                cleaner(IteratedList(failure))
            self.assertIs(caught.exception, failure)

    def test_subclass_iteration_and_items_are_respected(self):
        class ReorderedList(list):
            def __iter__(self):
                return iter([False, 0, "", None])

        class ReorderedDict(dict):
            def items(self):
                return [("second", False), ("first", 0), ("missing", None)]

        for cleaner in self.cleaners:
            result = cleaner(ReorderedList(["not used"]))
            self.assertIs(type(result), list)
            self.assertEqual(result, [False, 0, ""])
            result = cleaner(ReorderedDict({"not used": 99}))
            self.assertIs(type(result), dict)
            self.assertEqual(list(result.items()), [("second", False), ("first", 0)])

    def test_container_copies_borrowed_leaves_and_repeated_aliases(self):
        for cleaner in self.cleaners:
            leaf = object()
            key = object()
            values = [0, False, ""]
            shared = {key: leaf, "drop": None, "values": values}
            original = [shared, shared]
            result = cleaner(original)
            self.assertIsNot(result, original)
            self.assertIsNot(result[0], shared)
            self.assertIsNot(result[0], result[1])
            self.assertIs(result[0][key], leaf)
            self.assertIs(result[1][key], leaf)
            self.assertIsNot(result[0]["values"], values)
            self.assertIsNot(result[0]["values"], result[1]["values"])
            self.assertIn("drop", shared)
            self.assertIs(original[0], original[1])
            result[0]["values"].append(123)
            self.assertEqual(values, [0, False, ""])
            self.assertEqual(result[1]["values"], [0, False, ""])

    def test_non_list_non_dict_containers_are_returned_by_identity(self):
        for cleaner in self.cleaners:
            for value in ((None, []), UserDict({"drop": None}), {0, 1}):
                self.assertIs(cleaner(value), value)

    def test_comparison_side_effect_order_and_live_list_iteration(self):
        for cleaner in self.cleaners:
            events = []
            original = []

            class AppendOnCompare:
                def __ne__(self, other):
                    events.append(other)
                    original.append(0)
                    return True

            leaf = AppendOnCompare()
            original.append({"x": leaf})
            result = cleaner(original)
            self.assertEqual(events, [""])
            self.assertEqual(len(original), 2)
            self.assertEqual(len(result), 2)
            self.assertIs(result[0]["x"], leaf)
            self.assertEqual(result[1], 0)

    def test_dictionary_size_change_during_comparison_still_raises(self):
        for cleaner in self.cleaners:
            original = {}

            class MutateOnCompare:
                def __ne__(self, other):
                    original["added"] = 1
                    return True

            original["x"] = MutateOnCompare()
            with self.assertRaisesRegex(RuntimeError, "dictionary changed size during iteration"):
                cleaner(original)

    def test_recursive_containers_still_raise_recursion_error(self):
        for cleaner in self.cleaners:
            cyclic_list = []
            cyclic_list.append(cyclic_list)
            cyclic_dict = {}
            cyclic_dict["self"] = cyclic_dict
            for value in (cyclic_list, cyclic_dict):
                with self.assertRaises(RecursionError):
                    cleaner(value)
            # Do not assert an exact failure depth: removing a generator
            # changes frame usage, and recursion limits vary by interpreter.


if __name__ == "__main__":
    unittest.main()
