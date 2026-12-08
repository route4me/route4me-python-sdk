"""Deterministic runner contracts; these tests do not measure performance."""

import unittest
from unittest.mock import Mock

from extra_baseline import items_per_call
import request_baseline


class TimeSamplesTests(unittest.TestCase):
    def test_fixed_field_workloads_report_only_per_call_cost(self):
        times = {"wall_ns_per_call": [120, 180], "cpu_ns_per_call": [80, 120]}
        for name in ("validation_minimal", "validation_rich", "validation_invalid",
                     "validated_request_normal", "validated_request_debug", "retry_request_normal", "retry_request_debug"):
            with self.subTest(workload=name):
                count = items_per_call(name, 1024)
                self.assertIsNone(count)
                metrics = request_baseline.timing_metrics(times, count)
                self.assertEqual(metrics["cpu_ns_per_call"]["median"], 100)
                self.assertIsNone(metrics["median_cpu_ns_per_item"])

    def test_samples_average_each_clock_over_the_iteration_count(self):
        operation = Mock()
        wall_clock = Mock(side_effect=[100, 160, 200, 290])
        cpu_clock = Mock(side_effect=[1000, 1030, 2000, 2060])

        result = request_baseline.time_samples(
            operation,
            samples=2,
            iterations=3,
            wall_clock=wall_clock,
            cpu_clock=cpu_clock,
        )

        self.assertEqual(result["wall_ns_per_call"], [20, 30])
        self.assertEqual(result["cpu_ns_per_call"], [10, 20])
        self.assertEqual(operation.call_count, 6)
        self.assertEqual(wall_clock.call_count, 4)
        self.assertEqual(cpu_clock.call_count, 4)

    def test_fractional_per_call_time_is_not_truncated(self):
        operation = Mock()

        result = request_baseline.time_samples(
            operation,
            samples=1,
            iterations=2,
            wall_clock=Mock(side_effect=[100, 105]),
            cpu_clock=Mock(side_effect=[200, 203]),
        )

        self.assertEqual(result["wall_ns_per_call"], [2.5])
        self.assertEqual(result["cpu_ns_per_call"], [1.5])
        self.assertEqual(operation.call_count, 2)

    def test_operation_error_is_propagated_without_retrying(self):
        error = RuntimeError("synthetic operation failure")
        operation = Mock(side_effect=error)

        with self.assertRaises(RuntimeError) as caught:
            request_baseline.time_samples(
                operation,
                samples=3,
                iterations=2,
                wall_clock=Mock(side_effect=[100, 110]),
                cpu_clock=Mock(side_effect=[200, 210]),
            )

        self.assertIs(caught.exception, error)
        operation.assert_called_once_with()


class AllocationSamplesTests(unittest.TestCase):
    def test_each_sample_has_an_independent_trace_and_returns_peak_bytes(self):
        events = []
        readings = iter([(1, 64), (2, 128), (3, 96)])

        def read_memory():
            events.append("read")
            return next(readings)

        tracer = Mock()
        tracer.start.side_effect = lambda: events.append("start")
        tracer.get_traced_memory.side_effect = read_memory
        tracer.stop.side_effect = lambda: events.append("stop")
        operation = Mock(side_effect=lambda: events.append("operation"))

        result = request_baseline.allocation_samples(operation, samples=3, tracer=tracer)

        self.assertEqual(result, [64, 128, 96])
        self.assertEqual(events, ["start", "operation", "read", "stop"] * 3)
        self.assertEqual(operation.call_count, 3)
        self.assertEqual(tracer.start.call_count, 3)
        self.assertEqual(tracer.get_traced_memory.call_count, 3)
        self.assertEqual(tracer.stop.call_count, 3)

    def test_operation_error_stops_tracing_and_prevents_later_samples(self):
        error = RuntimeError("synthetic operation failure")
        operation = Mock(side_effect=error)
        tracer = Mock()

        with self.assertRaises(RuntimeError) as caught:
            request_baseline.allocation_samples(operation, samples=3, tracer=tracer)

        self.assertIs(caught.exception, error)
        operation.assert_called_once_with()
        tracer.start.assert_called_once_with()
        tracer.get_traced_memory.assert_not_called()
        tracer.stop.assert_called_once_with()

    def test_readout_error_stops_tracing_and_propagates(self):
        error = RuntimeError("synthetic tracer failure")
        tracer = Mock()
        tracer.get_traced_memory.side_effect = error
        operation = Mock()

        with self.assertRaises(RuntimeError) as caught:
            request_baseline.allocation_samples(operation, samples=3, tracer=tracer)

        self.assertIs(caught.exception, error)
        operation.assert_called_once_with()
        tracer.start.assert_called_once_with()
        tracer.get_traced_memory.assert_called_once_with()
        tracer.stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
