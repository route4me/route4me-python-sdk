"""Behavioral checks for the request-scaling fixtures, without measurements."""

import copy
import json
import socket
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import requests

from route4me import Route4Me
from route4me._params import nested_query
from route4me.exceptions import ParamValueException
from route4me.utils import clean_dict

from request_workloads import DUMMY_KEY, ROUTE_ID, InMemorySession, make_workloads


class RequestWorkloadTests(unittest.TestCase):
    """Pin output semantics and verify that the public path stays offline."""

    def test_empty_inputs_have_distinct_cleaning_and_query_semantics(self):
        with make_workloads(0) as workloads:
            self.assertIsNone(workloads["clean_dict"]())
            self.assertEqual(workloads["nested_query"](), {"ids[]": []})
            self.assertEqual(workloads["nested_query_mixed"](), {"ids[]": []})
            self.assertEqual(workloads["route_update"](), {"ok": True})

    def test_cleaning_preserves_order_duplicates_zero_and_false(self):
        with make_workloads(5) as workloads:
            result = workloads["clean_dict"]()
            self.assertEqual([row["id"] for row in result["rows"]], [0, 1, 2, 3, 0])
            first = result["rows"][0]
            self.assertEqual(
                list(first), ["id", "zero", "coordinate", "enabled", "tags", "windows"]
            )
            self.assertEqual(first["zero"], 0)
            self.assertIs(type(first["coordinate"]), float)
            self.assertIs(first["enabled"], False)
            self.assertEqual(first["tags"], ["", "same", "same"])
            self.assertEqual(first["windows"], [[0, 3600]])

    def test_query_variants_preserve_duplicate_values_and_indexed_order(self):
        with make_workloads(5) as workloads:
            self.assertEqual(workloads["nested_query"](), {"ids[]": [0, 1, 2, 3, 0]})
            mixed = workloads["nested_query_mixed"]()
            self.assertEqual(
                list(mixed),
                ["ids[0]", "ids[1]", "ids[2]", "ids[3]", "ids[4][active]", "ids[4][tags][]"],
            )
            self.assertEqual(list(mixed.values())[:4], [0, 1, 2, 3])
            self.assertIs(mixed["ids[4][active]"], False)
            self.assertEqual(mixed["ids[4][tags][]"], ["", "same", "same"])

    def test_nested_query_keeps_tuple_order_and_does_not_mutate_input(self):
        value = {"filters": {"ids": ("A", "A", "B"), "enabled": False}, "page": 0}
        before = copy.deepcopy(value)
        self.assertEqual(
            nested_query(value),
            {"filters[ids][]": ["A", "A", "B"], "filters[enabled]": False, "page": 0},
        )
        self.assertEqual(value, before)

    def test_clean_dict_does_not_mutate_nested_input(self):
        value = {"first": [{"zero": 0, "unset": None}, "", None], "empty": {}}
        before = copy.deepcopy(value)
        self.assertEqual(clean_dict(value), {"first": [{"zero": 0}, ""]})
        self.assertEqual(value, before)

    def test_single_item_and_repeated_calls_are_stable_without_network(self):
        with (
            patch.object(socket, "socket", side_effect=AssertionError("socket used")),
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS used")),
            patch.object(requests.adapters.HTTPAdapter, "send", side_effect=AssertionError("HTTP used")),
            make_workloads(1) as workloads,
        ):
            self.assertEqual(
                set(workloads), {"clean_dict", "nested_query", "nested_query_mixed", "route_update"}
            )
            first = {name: operation() for name, operation in workloads.items()}
            second = {name: operation() for name, operation in workloads.items()}
            self.assertEqual(first, second)
            self.assertEqual(
                first["nested_query_mixed"],
                {"ids[0][active]": False, "ids[0][tags][]": ["", "same", "same"]},
            )

    def test_route_workload_prepares_json_put_and_boolean_query_without_mutation(self):
        with make_workloads(2) as workloads:
            operation = workloads["route_update"]
            payload = operation.args[0]
            original = copy.deepcopy(payload)
            client = operation.func.__self__.api
            session = client.session
            self.assertEqual(operation(), {"ok": True})
            request = session.last_request
            self.assertEqual(request.method, "PUT")
            self.assertEqual(urlsplit(request.url).path, "/api.v4/route.php")
            self.assertEqual(
                parse_qsl(urlsplit(request.url).query, keep_blank_values=True),
                [("reoptimize", "0"), ("remaining", "0"), ("route_id", ROUTE_ID), ("api_key", DUMMY_KEY)],
            )
            self.assertEqual(request.headers["Content-Type"], "application/json")
            self.assertEqual(json.loads(request.body), original)
            self.assertEqual(session.last_send_options["timeout"], (6.05, 30.0))
            self.assertEqual(payload, original)
            first_body = request.body
            self.assertEqual(operation(), {"ok": True})
            self.assertEqual(session.last_request.body, first_body)
            self.assertEqual(session.send_count, 2)
            self.assertEqual(payload, original)
            self.assertNotIn("reoptimize", client.route.params)
            self.assertFalse(session.trust_env)

    def test_context_closes_session_on_exception(self):
        with self.assertRaisesRegex(RuntimeError, "caller failed"):
            with make_workloads(1) as workloads:
                session = workloads["route_update"].func.__self__.api.session
                raise RuntimeError("caller failed")
        self.assertTrue(session.closed)

    def test_context_closes_session_after_normal_use(self):
        with make_workloads(1) as workloads:
            session = workloads["route_update"].func.__self__.api.session
            workloads["route_update"]()
        self.assertTrue(session.closed)

    def test_invalid_size_is_rejected_before_inputs_are_created(self):
        for value in (True, False, 1.5, "1", None):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    with make_workloads(value):
                        self.fail("invalid size accepted")
        with self.assertRaises(ValueError):
            with make_workloads(-1):
                self.fail("negative size accepted")

    def test_first_validation_error_remains_observable_without_a_request(self):
        session = InMemorySession()
        with Route4Me(DUMMY_KEY, session=session, use_session=True) as client:
            with self.assertRaises(ParamValueException) as raised:
                client.route.validated_params(unknown_first=1, unknown_second=2)
            self.assertEqual(raised.exception.param, "unknown_first")
            self.assertEqual(session.send_count, 0)
            self.assertNotIn("unknown_first", client.route.params)


if __name__ == "__main__":
    unittest.main()
