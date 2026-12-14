"""Wire and lifetime checks for the offline transfer fixtures."""

import unittest
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit

from extra_baseline import describe_size, items_per_call
from request_baseline import timing_metrics
from transport_workloads import PAGE_SIZE, transport_cases, transfer_counts


class TransferTests(unittest.TestCase):
    def test_reported_first_page_cost_uses_returned_rows(self):
        times = {"wall_ns_per_call": [9600], "cpu_ns_per_call": [6400]}
        for size, expected_rows in ((0, 0), (1, 1), (PAGE_SIZE, PAGE_SIZE), (1024, PAGE_SIZE)):
            with self.subTest(size=size), transport_cases(size) as (ops, _, _upload):
                count = items_per_call("page_first", size)
                self.assertEqual(count, expected_rows)
                self.assertEqual([row["id"] for row in ops["page_first"]()], list(range(expected_rows)))
                self.assertEqual(items_per_call("page_all", size), size)
                rate = timing_metrics(times, count)["median_cpu_ns_per_item"]
                self.assertEqual(rate, 6400 / expected_rows if expected_rows else None)

    def test_paging_order_offsets_and_eager_results(self):
        size = PAGE_SIZE + 1
        with transport_cases(size) as (ops, session, _):
            first = ops["page_first"]()
            self.assertEqual([row["id"] for row in first], list(range(PAGE_SIZE)))
            self.assertEqual(session.send_count, 1)
            rows = ops["page_all"]()
            self.assertEqual([row["id"] for row in rows], list(range(size)))
            self.assertEqual(session.send_count, 3)
            self.assertTrue(urlsplit(session.last_request.url).path.endswith("/addresses/index/all"))
            query = parse_qs(urlsplit(session.last_request.url).query)
            self.assertEqual(query, {"limit": [str(PAGE_SIZE)], "offset": [str(PAGE_SIZE)]})

    def test_empty_page_and_exact_page_boundary(self):
        for size, expected_count in ((0, 1), (1, 1), (PAGE_SIZE, 2)):
            with self.subTest(size=size):
                with transport_cases(size) as (ops, session, _):
                    self.assertEqual(len(ops["page_all"]()), size)
                    self.assertEqual(session.send_count, expected_count)

    def test_delayed_pages_report_every_transfer_and_only_delay_page_requests(self):
        for size, pages in ((0, 1), (PAGE_SIZE, 2), (PAGE_SIZE + 1, 2)):
            with self.subTest(size=size), patch("transport_workloads.time.sleep") as sleep:
                transfers = describe_size(size)["transfers"]
                delayed = transfers["page_all_delay_1ms"]
                self.assertEqual(len(delayed), pages)
                self.assertEqual(delayed, transfers["page_all"])
                self.assertEqual(sleep.call_args_list, [call(0.001)] * pages)

    def test_multipart_success_and_failure_preserve_caller_file(self):
        with transport_cases(1) as (ops, session, file):
            self.assertEqual(ops["upload_multipart"](), b"uploaded")
            self.assertIn(b"points.csv", session.last_request.body)
            self.assertIn(b"id,lat,lng\n1,0,0\n", session.last_request.body)
            self.assertEqual(ops["upload_failed"](), {"errors": ["offline transfer failed"]})
            self.assertEqual(session.send_count, 2)
            self.assertFalse(file.closed)
            self.assertTrue(urlsplit(session.last_request.url).path.endswith("/actions/upload/upload.php"))

    def test_counts_record_bytes_without_collecting_payloads(self):
        rows = transfer_counts(0)
        self.assertEqual(len(rows["upload_failed"]), 1)
        self.assertGreater(rows["upload_multipart"][0]["body_bytes"], 0)
        self.assertEqual(rows["page_all"][0]["body_bytes"], 0)
