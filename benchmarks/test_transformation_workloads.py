"""Deterministic coverage for staged transformations; no timing or provider I/O."""
import copy
import json
import logging
import math
import socket
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from route4me.exceptions import ParamValueException
from route4me.utils import json2obj

from request_workloads import DUMMY_KEY
from transformation_workloads import (
    BoundedLogSink, file_rows_bulk, file_rows_scalar, gps_rows_bulk,
    gps_rows_scalar, make_workloads, objects_from_decoded,
)


class TransformationWorkloadTests(unittest.TestCase):
    def test_all_operations_are_repeatable_and_offline(self):
        with (
            patch.object(socket, "socket", side_effect=AssertionError("socket used")),
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS used")),
            patch.object(requests.adapters.HTTPAdapter, "send", side_effect=AssertionError("HTTP used")),
        ):
            for size in (0, 1):
                with self.subTest(size=size), make_workloads(size) as ops:
                    self.assertEqual(len(ops), 28)
                    for name, operation in ops.items():
                        with self.subTest(name=name):
                            self.assertEqual(operation(), operation())

    def test_json_text_bytes_conversion_and_sdk_return_types(self):
        with make_workloads(3) as ops:
            decoded = ops["json_decode_text"]()
            self.assertEqual(decoded, ops["json_decode_bytes"]())
            converted = ops["json2obj_text"]()
            self.assertEqual(converted, ops["json2obj_bytes"]())
            self.assertEqual(converted, ops["json_object_conversion"]())
            self.assertIsInstance(converted, tuple)
            self.assertIsInstance(converted.addresses, list)
            self.assertEqual(converted.addresses[0].address, "Synthetic café 0")
            self.assertIsInstance(converted.addresses[0], tuple)
            self.assertEqual(converted.addresses[0].custom_data._fields, ("_0", "_1", "d_2name", "_3"))
            self.assertEqual(converted.addresses[0].custom_data.d_2name, "零")
            self.assertIs(converted.addresses[0].active, False)
            self.assertEqual(converted.addresses[1].lat, 33.1234567890123)
            self.assertIs(type(converted.addresses[0].lat), int)
            self.assertEqual(ops["sdk_parse_response"](), decoded)
            self.assertEqual(ops["sdk_get_optimization"](), decoded)
            scenario = ops["sdk_export_result"].__self__
            self.assertEqual(scenario.response_client.address.get_addresses(), decoded["addresses"])
            self.assertEqual(scenario.response_session.send_count, 1)

    def test_export_matches_observable_utf8_content_without_disk(self):
        with make_workloads(2) as ops:
            expected = ops["json_export_text"]()
            actual = ops["sdk_export_result"]()
            self.assertEqual(actual.encode("utf-8"), expected.encode("utf-8"))
            self.assertIn("café", actual)
            self.assertEqual(json.loads(actual), ops["json_decode_text"]())
            # Reusing the sink truncates the previous output instead of appending.
            self.assertEqual(ops["sdk_export_result"](), actual)

    def test_schema_variants_have_equal_width_and_expected_repetition(self):
        with make_workloads(5) as ops:
            scenario = ops["sdk_export_result"].__self__
            for shape, expected_schemas in (("repeated", 1), ("distinct", 5), ("mixed", 4)):
                with self.subTest(shape=shape):
                    payload = scenario.schema_payloads[shape]
                    schemas = {tuple(row) for row in payload["addresses"]}
                    self.assertEqual(len(schemas), expected_schemas)
                    self.assertEqual({len(row) for row in payload["addresses"]}, {7})
                    self.assertEqual({len(list(row)[-1]) for row in payload["addresses"]}, {13})
                    self.assertEqual(
                        ops["json2obj_" + shape + "_schema"](),
                        ops["object_conversion_" + shape + "_schema"](),
                    )
                    self.assertEqual([list(row.values())[-1] for row in payload["addresses"]], list(range(5)))

    def test_unusual_empty_and_malformed_json_contracts(self):
        for value in ({}, [], None, False, 0, {"": 0, "class": False, "2x": "é", "a-b": []}):
            with self.subTest(value=value):
                text = json.dumps(value, ensure_ascii=False)
                self.assertEqual(json2obj(text), json2obj(text.encode("utf-8")))
                self.assertEqual(json2obj(text), objects_from_decoded(value))
        for malformed in ("", "{", b"", b"{"):
            with self.subTest(malformed=malformed):
                with self.assertRaises(json.JSONDecodeError):
                    json2obj(malformed)
        with self.assertRaises(UnicodeDecodeError):
            json2obj(b"\xff")
        with make_workloads(1) as ops:
            scenario = ops["sdk_export_result"].__self__
            scenario.response_client.response._content = b"{"
            with self.assertRaises(requests.exceptions.JSONDecodeError):
                ops["sdk_parse_response"]()

    def test_validation_accepts_zero_false_and_reports_first_error(self):
        with make_workloads(1) as ops:
            self.assertTrue(ops["validation_minimal"]())
            self.assertTrue(ops["validation_rich"]())
            scenario = ops["sdk_export_result"].__self__
            self.assertIs(scenario.validation.params["directions"], False)
            self.assertEqual(scenario.validation.params["limit"], 0)
            self.assertIs(type(scenario.validation.params["lat"]), int)
            self.assertIs(type(scenario.validation.params["lng"]), float)
            error_class, field, message = ops["validation_invalid"]()
            self.assertEqual(error_class, "ParamValueException")
            self.assertEqual(field, "algorithm_type")
            self.assertIn("ALGORITHM_TYPE", message)
            self.assertNotIn("unknown_after", scenario.validation.params)
            self.assertEqual(scenario.session.send_count, 0)

    def test_full_validation_call_preserves_query_and_resource_state(self):
        with make_workloads(1) as ops:
            scenario = ops["sdk_export_result"].__self__
            before = copy.deepcopy(scenario.client.route.params)
            self.assertEqual(ops["validated_request_normal"](), {"ok": True})
            query = parse_qs(urlsplit(scenario.session.last_request.url).query)
            self.assertEqual(query["directions"], ["0"])
            self.assertEqual(query["device_tracking_history"], ["0"])
            self.assertEqual(query["limit"], ["0"])
            self.assertEqual(query["lat"], ["0"])
            self.assertEqual(query["lng"], ["0.0"])
            self.assertEqual(scenario.client.route.params, before)
            self.assertEqual(scenario.session.send_count, 1)

    def test_logging_levels_capture_only_real_sdk_retry_diagnostics(self):
        with make_workloads(1) as ops:
            scenario = ops["sdk_export_result"].__self__
            self.assertEqual(ops["validated_request_normal"](), {"ok": True})
            self.assertEqual(list(scenario.log_sink.messages), [])
            self.assertEqual(ops["validated_request_debug"](), {"ok": True})
            self.assertEqual(list(scenario.log_sink.messages), [])
            self.assertEqual(ops["retry_request_normal"](), {"ok": True})
            self.assertEqual(list(scenario.log_sink.messages), [])
            self.assertEqual(ops["retry_request_debug"](), {"ok": True})
            self.assertEqual(list(scenario.log_sink.messages), [
                "DEBUG:Route4Me retrying after 0.000s (attempt 1)"
            ])
            self.assertEqual(scenario.retry_session.send_count, 4)
            self.assertNotIn(DUMMY_KEY, "".join(scenario.log_sink.messages))
            sink = BoundedLogSink()
            try:
                for index in range(10):
                    sink.handle(logging.LogRecord("synthetic", logging.DEBUG, "", 0, "row %s", (index,), None))
                self.assertEqual(len(sink.messages), 4)
            finally:
                sink.close()

    def test_error_response_redacts_the_synthetic_credential(self):
        with make_workloads(1) as ops:
            scenario = ops["sdk_export_result"].__self__
            scenario.session.statuses = (403,)
            scenario.session.body = json.dumps({"errors": ["synthetic " + DUMMY_KEY]}).encode("utf-8")
            result = ops["validated_request_debug"]()
            self.assertIn("errors", result)
            self.assertNotIn(DUMMY_KEY, json.dumps(result))
            self.assertNotIn(DUMMY_KEY, "".join(scenario.log_sink.messages))

    def test_gps_adapter_variants_preserve_precision_order_and_input(self):
        with make_workloads(5) as ops:
            scenario = ops["sdk_export_result"].__self__
            before = copy.deepcopy(scenario.gps_rows)
            scalar = ops["gps_rows_scalar"]()
            bulk = ops["gps_rows_bulk"]()
            self.assertEqual(scalar, bulk)
            self.assertEqual(bulk, before)
            self.assertEqual(scenario.gps_rows, before)
            self.assertIsNot(bulk, scenario.gps_rows)
            self.assertIsNot(bulk[0], scenario.gps_rows[0])
            self.assertIs(type(bulk[0]["lat"]), int)
            self.assertIs(type(bulk[1]["lat"]), float)
            self.assertEqual(bulk[1]["lat"], 33.1234567890123)
            self.assertEqual(bulk[0], bulk[2])

    def test_gps_adapter_mixed_invalid_rows_keep_exception_and_first_field(self):
        with make_workloads(0) as ops:
            scenario = ops["sdk_export_result"].__self__
            for bad in ({"lat": False, "lng": "bad"}, {"lat": 0, "lng": "bad"}, {"lng": 0}):
                rows = [{"lat": 0, "lng": 0.0}, bad]
                before = copy.deepcopy(rows)
                errors = []
                for operation in (lambda: gps_rows_scalar(rows, scenario.client.gps), lambda: gps_rows_bulk(rows)):
                    try:
                        operation()
                    except (ParamValueException, KeyError) as exc:
                        errors.append((type(exc), str(exc), getattr(exc, "param", None)))
                    else:
                        self.fail("Invalid adapter row accepted")
                self.assertEqual(errors[0], errors[1])
                self.assertEqual(rows, before)
            # Public numeric setters do not reject nonfinite floats. The
            # adapter preserves that behavior instead of adding validation.
            rows = [{"lat": float("nan"), "lng": float("inf")}]
            self.assertTrue(math.isnan(gps_rows_bulk(rows)[0]["lat"]))
            self.assertTrue(math.isnan(gps_rows_scalar(rows, scenario.client.gps)[0]["lat"]))

    def test_file_adapter_variants_preserve_keys_values_duplicates_and_types(self):
        with make_workloads(5) as ops:
            scenario = ops["sdk_export_result"].__self__
            before = copy.deepcopy(scenario.file_rows)
            scalar = ops["file_rows_scalar"]()
            bulk = ops["file_rows_bulk"]()
            self.assertEqual(scalar, bulk)
            self.assertEqual(bulk, before)
            self.assertEqual(list(bulk[0]), list(before[0]))
            self.assertIs(bulk[0]["FLAG"], False)
            self.assertIsNot(bulk[0], scenario.file_rows[0])
            self.assertEqual(scenario.file_rows, before)
        for operation in (file_rows_scalar, file_rows_bulk):
            with self.assertRaisesRegex(TypeError, "rows must contain dicts"):
                operation([{"ADDRESS": "valid"}, None])

    def test_whole_gps_path_respects_chunk_size_count_and_payload(self):
        for size in (0, 1, 100, 101):
            with self.subTest(size=size), make_workloads(size) as ops:
                scenario = ops["sdk_export_result"].__self__
                before = copy.deepcopy(scenario.gps_rows)
                expected_calls = (size + 99) // 100
                self.assertEqual(ops["gps_batch_request"](), [{"ok": True}] * expected_calls)
                self.assertEqual(scenario.session.send_count, expected_calls)
                if size:
                    request = scenario.session.last_request
                    self.assertEqual(request.method, "POST")
                    self.assertEqual(urlsplit(request.url).path, "/track/set.php")
                    body = json.loads(request.body)
                    self.assertEqual(body["items"], scenario.gps_chunks[-1])
                    self.assertLessEqual(len(body["items"]), 100)
                    self.assertEqual(body["device_guid"], "synthetic-device")
                self.assertEqual(scenario.gps_rows, before)

    def test_whole_file_path_is_one_post_and_preserves_rows(self):
        for size in (0, 3):
            with self.subTest(size=size), make_workloads(size) as ops:
                scenario = ops["sdk_export_result"].__self__
                before = copy.deepcopy(scenario.file_rows)
                self.assertEqual(ops["file_rows_request"](), {"ok": True})
                self.assertEqual(scenario.session.send_count, 1)
                request = scenario.session.last_request
                self.assertEqual(request.method, "POST")
                self.assertEqual(urlsplit(request.url).path, "/actions/upload/json-geocode.php")
                self.assertEqual(json.loads(request.body), {"rows": before})
                self.assertEqual(scenario.file_rows, before)

    def test_existing_sdk_batch_paths_are_passthrough_not_adapter_validation(self):
        with make_workloads(0) as ops:
            scenario = ops["sdk_export_result"].__self__
            rows = [{"lat": 0, "lng": 0.0}, {"lat": "invalid", "lng": False}]
            before = copy.deepcopy(rows)
            self.assertEqual(scenario.client.gps.set_tracking_pings(items=rows), {"ok": True})
            self.assertEqual(json.loads(scenario.session.last_request.body), {"items": rows})
            self.assertEqual(
                scenario.client.file_uploading.upload_addresses_to_temporary_storage(rows), {"ok": True}
            )
            self.assertEqual(json.loads(scenario.session.last_request.body), {"rows": rows})
            self.assertEqual(rows, before)
            with self.assertRaises(ParamValueException) as raised:
                scenario.client.gps.set_tracking_pings()
            self.assertEqual(raised.exception.param, "lat, lng")
            self.assertEqual(scenario.session.send_count, 2)

    def test_context_restores_logging_and_closes_every_session(self):
        logger = logging.getLogger("route4me._resilience")
        before = (logger.level, list(logger.handlers), logger.propagate, logger.disabled)
        with self.assertRaisesRegex(RuntimeError, "caller failed"):
            with make_workloads(1) as ops:
                scenario = ops["sdk_export_result"].__self__
                ops["retry_request_debug"]()
                raise RuntimeError("caller failed")
        after = (logger.level, list(logger.handlers), logger.propagate, logger.disabled)
        self.assertEqual(after, before)
        self.assertTrue(scenario.session.closed)
        self.assertTrue(scenario.retry_session.closed)
        self.assertTrue(scenario.response_session.closed)
        self.assertTrue(scenario.memory_file.closed)

    def test_invalid_size(self):
        for value in (True, 1.5, "1", None):
            with self.subTest(value=value), self.assertRaises(TypeError):
                with make_workloads(value):
                    self.fail("invalid size accepted")
        with self.assertRaises(ValueError):
            with make_workloads(-1):
                self.fail("negative size accepted")


if __name__ == "__main__":
    unittest.main()
