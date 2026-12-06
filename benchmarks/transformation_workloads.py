"""Synthetic transformation experiments for #155, #157 and #160.

Run only in the authorized measurement environment. The row-copy helpers are
explicit adapter prototypes, NOT optimized replacements for current SDK APIs:
the bulk GPS/upload APIs currently pass their row values through. No numeric
array dependency or vectorization is introduced.

make_workloads(size) prepares all inputs outside the zero-argument callables.
Use serially: diagnostic levels and the SDK's file-open boundary are scoped
for the lifetime of this context. Export uses memory, not a filesystem.
"""
import io
import json
import logging
from collections import deque
from contextlib import ExitStack, contextmanager
from functools import partial
from unittest.mock import patch

import requests

from route4me import Route4Me
from route4me.base import Base
from route4me.exceptions import ParamValueException
from route4me.utils import _json_object_hook, json2obj

from request_workloads import DUMMY_KEY, ROUTE_ID, InMemorySession


WORKLOAD_NOTES = {
    "json": "Records per response; SDK export includes decoding and excludes disk I/O.",
    "schema_variants": "Equal field count/key length; repeated=1 row schema, distinct=size, mixed=min(size,4).",
    "validation": "Fixed minimal/rich field sets; size does not vary this workload.",
    "logging": "Normal requests emit no SDK debug message; retry cases emit one at DEBUG.",
    "gps_rows": "Explicit caller-adapter comparison: public coordinate setters versus direct matching checks.",
    "file_rows": "Explicit caller-adapter comparison: item copying versus dict(row); SDK itself passes rows through.",
    "gps_batch_request": "Existing API, chunks <=100, ceil(size/100) POST calls; size=0 sends none.",
    "file_rows_request": "Existing API, one POST even for an empty rows list.",
}


class PayloadSession(InMemorySession):
    """Keep real request preparation, returning predetermined bytes/statuses."""

    def __init__(self, body=b'{"ok":true}', statuses=(200,)):
        super().__init__()
        self.body = body
        self.statuses = statuses

    def send(self, request, **kwargs):
        response = super().send(request, **kwargs)
        response._content = self.body
        response.status_code = self.statuses[(self.send_count - 1) % len(self.statuses)]
        if response.status_code == 503:
            response.headers["Retry-After"] = "0"
        return response


class BoundedLogSink(logging.Handler):
    """Format records while retaining at most four messages."""

    def __init__(self):
        super().__init__()
        self.messages = deque(maxlen=4)
        self.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))

    def emit(self, record):
        self.messages.append(self.format(record))


class MemoryFile(io.StringIO):
    """Allow the SDK's with-open block while retaining its in-memory output."""

    def close(self):
        # The Scenario closes the real buffer via io.StringIO.close at teardown.
        pass


def objects_from_decoded(value):
    """Isolate the SDK object hook from JSON parsing, preserving postorder."""
    if isinstance(value, dict):
        return _json_object_hook({key: objects_from_decoded(item) for key, item in value.items()})
    if isinstance(value, list):
        return [objects_from_decoded(item) for item in value]
    return value


def gps_rows_scalar(rows, gps):
    """Caller-side baseline: validate via public setters and shallow-copy rows."""
    result = []
    for row in rows:
        gps.lat(row["lat"])
        gps.lng(row["lng"])
        item = dict(row)
        item["lat"] = gps.params["lat"]
        item["lng"] = gps.params["lng"]
        result.append(item)
    return result


def gps_rows_bulk(rows):
    """Comparable pure-Python adapter prototype, including validation/copy."""
    result = []
    for row in rows:
        # Keep lookup and validation order identical to the public setters.
        lat = row["lat"]
        if not isinstance(lat, (int, float)) or isinstance(lat, bool):
            raise ParamValueException("lat", "Must be a number")
        lng = row["lng"]
        if not isinstance(lng, (int, float)) or isinstance(lng, bool):
            raise ParamValueException("lng", "Must be a number")
        item = dict(row)
        item["lat"] = lat
        item["lng"] = lng
        result.append(item)
    return result


def file_rows_scalar(rows):
    """Caller adapter copying mapping items one at a time."""
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("rows must contain dicts")
        item = {}
        for key, value in row.items():
            item[key] = value
        result.append(item)
    return result


def file_rows_bulk(rows):
    """Equivalent caller adapter for the supported dict-row workload."""
    return [_copy_file_row(row) for row in rows]


def _copy_file_row(row):
    if not isinstance(row, dict):
        raise TypeError("rows must contain dicts")
    return dict(row)


def _client(session, retry_count=0):
    return Route4Me(
        DUMMY_KEY, session=session, use_session=True, retry_count=retry_count,
        retry_initial_delay=0, enable_circuit_breaker=False, timeout=(6.05, 30.0),
    )


class Scenario:
    """Prepared state shared across repeated operations, with bounded capture."""

    def __init__(self, size):
        self.payload = {
            "addresses": [
                {
                    "address": "Synthetic café " + str(index % 4),
                    "lat": 0 if index % 2 == 0 else 33.1234567890123,
                    "lng": -117.1234567890123,
                    "sequence_no": index,
                    "active": False,
                    "custom_data": {"": None, "class": 0, "2name": "零", "odd-key": [False, 0]},
                }
                for index in range(size)
            ],
            "meta": {"count": size, "empty": [], "nothing": None},
        }
        self.text = json.dumps(self.payload, ensure_ascii=False)
        self.raw = self.text.encode("utf-8")
        self.schema_payloads = {}
        self.schema_texts = {}
        for shape in ("repeated", "distinct", "mixed"):
            rows = []
            for index, row in enumerate(self.payload["addresses"]):
                schema_index = 0 if shape == "repeated" else index if shape == "distinct" else index % 4
                # Same count and fixed key length across variants. Vary only
                # schema repetition, not the number of values per record.
                rows.append({**row, "field%08d" % schema_index: index})
            payload = {"addresses": rows, "meta": dict(self.payload["meta"])}
            self.schema_payloads[shape] = payload
            self.schema_texts[shape] = json.dumps(payload, ensure_ascii=False)
        self.response_session = PayloadSession(self.raw)
        self.response_client = _client(self.response_session)
        self.session = PayloadSession()
        self.client = _client(self.session)
        self.retry_session = PayloadSession(statuses=(503, 200))
        self.retry_client = _client(self.retry_session, retry_count=1)
        self.validation = Base(self.client)
        self.minimal = {"route_id": ROUTE_ID}
        self.rich = {
            "route_id": ROUTE_ID, "directions": False, "device_tracking_history": 0,
            "limit": 0, "offset": 0, "lat": 0, "lng": 0.0,
        }
        # Both the stable wheel and current branch reject this list with
        # ParamValueException. Boolean True instead exposes the historical
        # #143 difference, so it is not a comparable error-cost benchmark.
        self.invalid = {"algorithm_type": [], "unknown_after": 1}
        self.gps_rows = [
            {"lat": 0 if index % 2 == 0 else 33.1234567890123,
             "lng": -117.1234567890123, "device_timestamp": 0, "speed": 0}
            for index in range(size)
        ]
        self.file_rows = [
            {"ADDRESS": "Synthetic café " + str(index % 4), "CITY": "Example",
             "LAT": row["lat"], "LNG": row["lng"], "ZERO": 0, "FLAG": False}
            for index, row in enumerate(self.gps_rows)
        ]
        self.gps_chunks = [self.gps_rows[start:start + 100] for start in range(0, size, 100)]
        self.memory_file = MemoryFile()
        self.log_sink = BoundedLogSink()
        self.logger = logging.getLogger("route4me._resilience")
        # A prepared Response lets parse/export measure decoding without a request.
        self.response_client.response = requests.Response()
        self.response_client.response.status_code = 200
        self.response_client.response.encoding = "utf-8"
        self.response_client.response._content = self.raw

    def memory_open(self, filename, mode, encoding=None):
        if filename != "<benchmark-memory>" or mode != "w" or encoding != "utf-8":
            raise AssertionError("Unexpected SDK file operation")
        self.memory_file.seek(0)
        self.memory_file.truncate(0)
        return self.memory_file

    def export_result(self):
        self.response_client.export_result_to_json("<benchmark-memory>")
        return self.memory_file.getvalue()

    def invalid_validation(self):
        try:
            self.validation.validate_params(**self.invalid)
        except ParamValueException as exc:
            return type(exc).__name__, exc.param, str(exc)
        raise AssertionError("The invalid route option unexpectedly passed validation")

    def request_with_level(self, level, retry=False):
        if self.logger.level != level:
            self.logger.setLevel(level)
        self.log_sink.messages.clear()
        client = self.retry_client if retry else self.client
        return client.route.get_route(**self.rich)

    def gps_batch_request(self):
        # Follow the documented maximum of 100 pings per request. No claim
        # is made that combining more than 100 in one call is supported.
        return [
            self.client.gps.set_tracking_pings(device_guid="synthetic-device", items=chunk)
            for chunk in self.gps_chunks
        ]

    def workloads(self):
        operations = {
            "json_decode_text": partial(json.loads, self.text),
            "json_decode_bytes": partial(json.loads, self.raw),
            "json_object_conversion": partial(objects_from_decoded, self.payload),
            "json2obj_text": partial(json2obj, self.text),
            "json2obj_bytes": partial(json2obj, self.raw),
            "json_export_text": partial(json.dumps, self.payload, ensure_ascii=False, sort_keys=True, indent=4),
            "sdk_parse_response": self.response_client.parse_response,
            "sdk_get_optimization": partial(self.response_client.get_optimization, ROUTE_ID),
            "sdk_export_result": self.export_result,
            "validation_minimal": partial(self.validation.validate_params, **self.minimal),
            "validation_rich": partial(self.validation.validate_params, **self.rich),
            "validation_invalid": self.invalid_validation,
            "validated_request_normal": partial(self.request_with_level, logging.INFO),
            "validated_request_debug": partial(self.request_with_level, logging.DEBUG),
            "retry_request_normal": partial(self.request_with_level, logging.INFO, retry=True),
            "retry_request_debug": partial(self.request_with_level, logging.DEBUG, retry=True),
            "gps_rows_scalar": partial(gps_rows_scalar, self.gps_rows, self.client.gps),
            "gps_rows_bulk": partial(gps_rows_bulk, self.gps_rows),
            "file_rows_scalar": partial(file_rows_scalar, self.file_rows),
            "file_rows_bulk": partial(file_rows_bulk, self.file_rows),
            "gps_batch_request": self.gps_batch_request,
            "file_rows_request": partial(self.client.file_uploading.upload_addresses_to_temporary_storage, self.file_rows),
        }
        for shape in ("repeated", "distinct", "mixed"):
            operations["json2obj_" + shape + "_schema"] = partial(json2obj, self.schema_texts[shape])
            operations["object_conversion_" + shape + "_schema"] = partial(
                objects_from_decoded, self.schema_payloads[shape]
            )
        return operations

    def close(self):
        self.response_client.close()
        self.client.close()
        self.retry_client.close()
        io.StringIO.close(self.memory_file)
        self.log_sink.close()


@contextmanager
def make_workloads(size):
    """Yield name -> zero-argument callable; no measurements occur here.

    size is a nonnegative integer row count. Validation/logging use fixed
    small field sets regardless of size. gps_batch_request sends at most 100
    rows per mocked request. Inputs are reusable; do not mutate return values.
    """
    if isinstance(size, bool) or not isinstance(size, int):
        raise TypeError("size must be an integer")
    if size < 0:
        raise ValueError("size must be nonnegative")
    scenario = Scenario(size)
    logger = scenario.logger
    old_logging = (logger.level, list(logger.handlers), logger.propagate, logger.disabled)
    with ExitStack() as stack:
        stack.callback(scenario.close)
        stack.enter_context(patch("route4me.api.open", scenario.memory_open, create=True))
        logger.handlers = [scenario.log_sink]
        logger.propagate = False
        logger.disabled = False
        logger.setLevel(logging.INFO)
        try:
            yield scenario.workloads()
        finally:
            level, handlers, propagate, disabled = old_logging
            logger.handlers = handlers
            logger.propagate = propagate
            logger.disabled = disabled
            logger.setLevel(level)
