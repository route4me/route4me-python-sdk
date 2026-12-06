"""Wire and lifetime checks for the offline transfer fixtures."""

import unittest
from urllib.parse import parse_qs, urlsplit

from transport_workloads import PAGE_SIZE, transport_cases, transfer_counts


class TransferTests(unittest.TestCase):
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
