"""Offline deterministic contracts; no clocks, tracing or benchmarks run here."""

import gc
import json
import unittest
import weakref
from contextlib import contextmanager
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import lifecycle_baseline


class FixtureContracts(unittest.TestCase):
    def test_shapes_have_equal_lengths_and_preserve_values(self):
        repeated = lifecycle_baseline.make_payload(4, "repeated")
        distinct = lifecycle_baseline.make_payload(4, "distinct")
        mixed = lifecycle_baseline.make_payload(4, "mixed")
        self.assertEqual(len(repeated), len(distinct))
        self.assertEqual(len(repeated), len(mixed))
        common = json.loads(repeated)
        varied = json.loads(distinct)
        self.assertEqual(len(common), 4)
        for index, (left, right) in enumerate(zip(common, varied)):
            self.assertEqual(left.pop("extra_00000000"), index)
            self.assertEqual(right.pop("extra_" + format(index, "08d")), index)
            self.assertEqual(left, right)
            self.assertEqual(left["lat"], 0.0)
            self.assertIs(left["enabled"], False)
            self.assertEqual(left["tags"], ["same", "same"])

    def test_payload_generation_is_deterministic_and_bounded(self):
        self.assertEqual(lifecycle_baseline.make_payload(2, "distinct"),
                         lifecycle_baseline.make_payload(2, "distinct"))
        for records in (True, 0, -1, 2049, 1.5):
            with self.subTest(records=records), self.assertRaises(ValueError):
                lifecycle_baseline.make_payload(records, "repeated")
        with self.assertRaises(ValueError):
            lifecycle_baseline.make_payload(1, "unknown")

    def test_row_budget_counts_only_selected_modes_and_shares_warmups(self):
        expected = {"cold": 64, "lifecycle": 510, "concurrency": 750, "all": 1294}
        for mode, rows in expected.items():
            with self.subTest(mode=mode):
                self.assertEqual(lifecycle_baseline.workload_rows(mode, 10, 4, 2, [1, 4]), rows)

    def test_row_limit_rejects_warmup_overflow_before_starting_the_runner(self):
        # The measured loops alone process 499,680 rows. Warmups and cold calls add 4,196.
        args = ["--worker-type", "fixture", "--calls", "30", "--samples", "1", "--workers", "1"]
        with patch.object(lifecycle_baseline.tracemalloc, "is_tracing", return_value=False):
            self.assertEqual(lifecycle_baseline.parse_args(args + ["--records", "1377"]).records, 1377)
        with patch("sys.stderr", new_callable=StringIO) as stderr, self.assertRaises(SystemExit) as error:
            lifecycle_baseline.parse_args(args + ["--records", "1388"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("500000-row aggregate work bound", stderr.getvalue())

    def test_concurrency_partitions_preserve_fixed_total_work(self):
        self.assertEqual(lifecycle_baseline.partition_calls(8, 1), [8])
        self.assertEqual(lifecycle_baseline.partition_calls(8, 4), [2, 2, 2, 2])
        self.assertEqual(lifecycle_baseline.partition_calls(9, 4), [3, 2, 2, 2])
        for calls, workers in ((0, 1), (1, 2), (8, 9), (65, 4), (8, 0), (True, 1)):
            with self.subTest(calls=calls, workers=workers), self.assertRaises(ValueError):
                lifecycle_baseline.partition_calls(calls, workers)

    def test_raw_latency_and_tail_summary_use_injected_clock(self):
        method = Mock(side_effect=[[1, 2], [3]])
        client = SimpleNamespace(route=SimpleNamespace(get_routes=method))
        rows, samples = lifecycle_baseline.timed_client_calls(client, 2, Mock(side_effect=[10, 14, 20, 28]))
        self.assertEqual(rows, 3)
        self.assertEqual(samples, [4, 8])
        self.assertEqual(lifecycle_baseline.latency_summary(samples),
                         {"count": 2, "median_ns": 6, "p95_nearest_rank_ns": 8, "max_ns": 8})

    def test_cold_subprocess_uses_timeout_and_a_minimal_environment(self):
        completed = SimpleNamespace(stdout='{"artifact": {"version": "fixture"}}')
        with patch.object(lifecycle_baseline.subprocess, "run", return_value=completed) as run, \
                patch.object(lifecycle_baseline.tempfile, "TemporaryDirectory") as directory, \
                patch.object(lifecycle_baseline.time, "perf_counter_ns", side_effect=[10, 30]), \
                patch.dict(lifecycle_baseline.os.environ,
                           {"PATH": "fixture", "PYTHONHASHSEED": "7", "GH_TOKEN": "never-pass", "PYTHONPATH": "never-pass"},
                           clear=True):
            directory.return_value.__enter__.return_value = "/synthetic-scratch"
            result = lifecycle_baseline.cold_samples(1)
        self.assertEqual(result[0]["fresh_process_wall_ns"], 20)
        self.assertEqual(result[0]["repeat"], 0)
        arguments = run.call_args
        self.assertEqual(arguments.args[0][-1], "--cold-child")
        self.assertEqual(arguments.kwargs["timeout"], 20)
        self.assertEqual(arguments.kwargs["cwd"], "/synthetic-scratch")
        self.assertTrue(arguments.kwargs["check"])
        self.assertEqual(arguments.kwargs["env"], {"PATH": "fixture", "PYTHONHASHSEED": "7", "PYTHONNOUSERSITE": "1"})


class LifecycleContracts(unittest.TestCase):
    def test_discarded_results_are_released_before_the_next_call(self):
        class Rows(list):
            pass

        def get_routes(**kwargs):
            if responses:
                gc.collect()
                self.assertIsNone(responses[-1]())
            result = Rows([{"id": 1}])
            responses.append(weakref.ref(result))
            return result

        client = SimpleNamespace(route=SimpleNamespace(get_routes=get_routes))
        responses = []
        self.assertEqual(lifecycle_baseline.exercise_client(client, 2, False), ([], 2))
        self.assertEqual(len(responses), 2)

        responses.clear()
        clock = Mock(side_effect=[10, 14, 20, 28])
        self.assertEqual(lifecycle_baseline.timed_client_calls(client, 2, clock), (2, [4, 8]))
        self.assertEqual(len(responses), 2)

    def test_retain_and_drop_keep_call_count_and_results_unchanged(self):
        first = [{"id": 1}, {"id": 1}]
        second = [{"id": 2}]
        for retain in (False, True):
            method = Mock(side_effect=[first, second])
            client = SimpleNamespace(route=SimpleNamespace(get_routes=method))
            held, rows = lifecycle_baseline.exercise_client(client, 2, retain)
            self.assertEqual(rows, 3)
            self.assertEqual(method.call_count, 2)
            self.assertEqual(held, [first, second] if retain else [])
            for call in method.call_args_list:
                self.assertEqual(call.kwargs, {"limit": 64, "offset": 0})
            if retain:
                self.assertIs(held[0], first)
                self.assertIs(held[1], second)

    def test_lifecycle_failure_stops_fake_tracer(self):
        failure = RuntimeError("synthetic failure")

        @contextmanager
        def factory(_payload):
            yield SimpleNamespace(route=SimpleNamespace(get_routes=Mock(side_effect=failure)))

        tracer = Mock()
        with patch.object(lifecycle_baseline, "tracemalloc", tracer), \
                patch.object(lifecycle_baseline, "gc_collections", return_value=[0, 0, 0]), \
                patch.object(lifecycle_baseline, "rss", return_value={}), \
                patch.object(lifecycle_baseline.gc, "collect", return_value=0):
            with self.assertRaises(RuntimeError) as caught:
                lifecycle_baseline.lifecycle_sample(b"[]", 1, True, factory=factory)
        self.assertIs(caught.exception, failure)
        tracer.start.assert_called_once_with()
        tracer.stop.assert_called_once_with()

    def test_installed_sdk_returns_independent_results_without_network(self):
        payload = lifecycle_baseline.make_payload(2, "distinct")
        with patch("socket.socket.connect", side_effect=AssertionError("network forbidden")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")), \
                lifecycle_baseline.offline_client(payload) as first, \
                lifecycle_baseline.offline_client(payload) as second:
            first_session, second_session = first.session, second.session
            self.assertIsNot(first_session, second_session)
            one, count_one = lifecycle_baseline.exercise_client(first, 1, True)
            two, count_two = lifecycle_baseline.exercise_client(second, 1, True)
            self.assertEqual((count_one, count_two), (2, 2))
            self.assertEqual(one, two)
            one[0][0]["lat"] = 99
            self.assertEqual(two[0][0]["lat"], 0.0)
            self.assertEqual(first_session.send_count, 1)
            self.assertEqual(second_session.send_count, 1)
            self.assertFalse(first_session.trust_env)
            self.assertFalse(second_session.trust_env)
        self.assertTrue(first_session.closed)
        self.assertTrue(second_session.closed)

    def test_client_and_session_close_when_caller_raises(self):
        with patch("socket.socket.connect", side_effect=AssertionError("network forbidden")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            with self.assertRaisesRegex(RuntimeError, "synthetic"):
                with lifecycle_baseline.offline_client(b"[]") as client:
                    session = client.session
                    raise RuntimeError("synthetic")
        self.assertTrue(session.closed)


if __name__ == "__main__":
    unittest.main()
