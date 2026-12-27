"""Bounded offline lifecycle, cold-import and independent-client samples.

Run the same staged script with each explicitly installed wheel's interpreter.
This module performs no measurements or SDK imports merely by being imported.
"""

import argparse
import gc
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from threading import Barrier


SHAPES = ("repeated", "distinct", "mixed")
COLD_RECORDS = 8
COLD_REPEATS = 3


def make_payload(records, shape):
    """Keep payload length and values equal while varying extra field names."""
    if shape not in SHAPES:
        raise ValueError("shape must be repeated, distinct or mixed")
    if isinstance(records, bool) or not isinstance(records, int) or records < 1 or records > 2048:
        raise ValueError("records must be an integer between 1 and 2048")
    rows = []
    for index in range(records):
        key_index = index if shape == "distinct" or (shape == "mixed" and index % 2) else 0
        extra = "extra_" + format(key_index, "08d")
        rows.append({"route_id": "synthetic", "sequence_no": index, "lat": 0.0,
                     "enabled": False, "tags": ["same", "same"], extra: index})
    return json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


@contextmanager
def offline_client(payload):
    """Use the installed SDK and real request preparation without any I/O."""
    from request_workloads import DUMMY_KEY, InMemorySession
    from route4me import Route4Me

    class PayloadSession(InMemorySession):
        def send(self, request, **kwargs):
            response = super().send(request, **kwargs)
            response._content = payload
            return response

    session = PayloadSession()
    client = None
    try:
        client = Route4Me(DUMMY_KEY, session=session, use_session=True, retry_count=0,
                          enable_circuit_breaker=False, timeout=(6.05, 30.0))
        yield client
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            session.close()


def exercise_client(client, calls, retain):
    """Execute a fixed call count, retaining results only when requested."""
    held = []
    rows = 0
    for _ in range(calls):
        result = client.route.get_routes(limit=64, offset=0)
        rows += len(result)
        if retain:
            held.append(result)
        # Rebinding on the next iteration would keep both decoded responses live.
        del result
    return held, rows


def partition_calls(calls, workers):
    if isinstance(calls, bool) or isinstance(workers, bool) or not isinstance(calls, int) or not isinstance(workers, int):
        raise ValueError("calls and workers must be integers")
    if workers < 1 or workers > 8 or calls < workers or calls > 64:
        raise ValueError("require 1 <= workers <= 8 and workers <= calls <= 64")
    base, remainder = divmod(calls, workers)
    return [base + (index < remainder) for index in range(workers)]


def timed_client_calls(client, calls, wall_clock):
    """Raw call latencies in invocation order; no percentile-driven calibration."""
    samples = []
    rows = 0
    for _ in range(calls):
        started = wall_clock()
        result = client.route.get_routes(limit=64, offset=0)
        samples.append(wall_clock() - started)
        rows += len(result)
        # Dispose of each response outside the next call's latency sample.
        del result
    return rows, samples


def latency_summary(samples):
    ordered = sorted(samples)
    return {"count": len(samples), "median_ns": statistics.median(ordered),
            "p95_nearest_rank_ns": ordered[math.ceil(0.95 * len(ordered)) - 1],
            "max_ns": ordered[-1]}


def single_client_sample(payload, calls, factory=offline_client,
                         wall_clock=time.perf_counter_ns, cpu_clock=time.process_time_ns):
    gc.collect()
    start_wall, start_cpu = wall_clock(), cpu_clock()
    with factory(payload) as client:
        rows, latencies = timed_client_calls(client, calls, wall_clock)
    cpu_ns = cpu_clock() - start_cpu
    wall_ns = wall_clock() - start_wall
    return {"calls": calls, "independent_clients": 1, "rows_returned": rows,
            "wall_ns_total": wall_ns, "process_cpu_ns_total": cpu_ns,
            "call_wall_ns_samples": latencies, "call_latency": latency_summary(latencies)}


def gc_collections():
    return [generation["collections"] for generation in gc.get_stats()]


def rss():
    """Linux current RSS plus process-lifetime high-water RSS, when available."""
    current = None
    high_water = None
    if sys.platform.startswith("linux"):
        try:
            current = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        high_water = peak if sys.platform == "darwin" else peak * 1024
    except (ImportError, OSError):
        pass
    return {"current_rss_bytes": current, "process_high_water_rss_bytes": high_water}


def lifecycle_sample(payload, calls, retain, factory=offline_client):
    """Memory-only sample; timing is intentionally not mixed with tracing."""
    gc.collect()
    before_gc = gc_collections()
    before_rss = rss()
    held = []
    tracemalloc.start()
    try:
        with factory(payload) as client:
            held, rows = exercise_client(client, calls, retain)
        client = None
        after_work_gc = gc_collections()
        current_after_work, peak = tracemalloc.get_traced_memory()
        gc.collect()
        retained_with_results = tracemalloc.get_traced_memory()[0]
        with_results_rss = rss()
        held.clear()
        gc.collect()
        retained_after_drop = tracemalloc.get_traced_memory()[0]
        after_drop_rss = rss()
    finally:
        held.clear()
        tracemalloc.stop()
    return {
        "calls": calls, "rows_returned": rows,
        "peak_traced_python_bytes": peak,
        "current_after_work_bytes": current_after_work,
        "retained_after_client_close_and_gc_bytes": retained_with_results,
        "retained_after_result_drop_and_gc_bytes": retained_after_drop,
        "gc_collections_during_work": [end - start for start, end in zip(before_gc, after_work_gc)],
        "explicit_gc_before_sample": 1, "explicit_gc_after_work": 2,
        "rss_before": before_rss, "rss_with_results": with_results_rss, "rss_after_drop": after_drop_rss,
    }


def concurrency_sample(payload, calls, workers, factory=offline_client,
                       wall_clock=time.perf_counter_ns, cpu_clock=time.process_time_ns):
    """Fixed total calls across separate clients; includes executor setup/teardown."""
    partitions = partition_calls(calls, workers)
    ready = Barrier(workers)

    def task(count):
        with factory(payload) as client:
            ready.wait(timeout=10)
            rows, latencies = timed_client_calls(client, count, wall_clock)
            return {"rows_returned": rows, "call_wall_ns_samples": latencies}

    gc.collect()
    start_wall, start_cpu = wall_clock(), cpu_clock()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(task, partitions))
    cpu_ns = cpu_clock() - start_cpu
    wall_ns = wall_clock() - start_wall
    latencies = [value for result in results for value in result["call_wall_ns_samples"]]
    return {"calls": calls, "independent_clients": workers, "call_partitions": partitions,
            "rows_returned": sum(result["rows_returned"] for result in results),
            "wall_ns_total": wall_ns, "process_cpu_ns_total": cpu_ns,
            "clients": results, "call_wall_ns_samples": latencies, "call_latency": latency_summary(latencies)}


def installed_artifact():
    import route4me
    from request_baseline import artifact_info
    return artifact_info(metadata.distribution("route4me"), route4me.__file__)


def install_network_guard():
    from request_baseline import deny_network
    sys.addaudithook(deny_network)


def cold_child():
    """Fresh interpreter phases, all requests replaced by in-memory responses."""
    install_network_guard()
    memory = {"before_import": rss()}
    start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
    import route4me  # noqa: F401 - the import is the measured operation
    import_cpu = time.process_time_ns() - start_cpu
    import_wall = time.perf_counter_ns() - start_wall
    memory["after_import"] = rss()
    # Import the transport helper before timing construction so its own module
    # initialization is not mislabeled SDK client construction.
    import request_workloads  # noqa: F401
    payload = make_payload(COLD_RECORDS, "repeated")
    start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
    with offline_client(payload) as client:
        construct_cpu = time.process_time_ns() - start_cpu
        construct_wall = time.perf_counter_ns() - start_wall
        memory["after_construction"] = rss()
        start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
        resource = client.route
        access_cpu = time.process_time_ns() - start_cpu
        access_wall = time.perf_counter_ns() - start_wall
        memory["after_resource_access"] = rss()
        start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
        resource.get_routes(limit=COLD_RECORDS, offset=0)
        first_cpu = time.process_time_ns() - start_cpu
        first_wall = time.perf_counter_ns() - start_wall
        memory["after_first_mocked_call"] = rss()
        repeated_wall, repeated_cpu = [], []
        for _ in range(COLD_REPEATS):
            start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
            resource.get_routes(limit=COLD_RECORDS, offset=0)
            repeated_cpu.append(time.process_time_ns() - start_cpu)
            repeated_wall.append(time.perf_counter_ns() - start_wall)
        memory["after_repeated_mocked_calls"] = rss()
    memory["after_close"] = rss()
    print(json.dumps({"artifact": installed_artifact(), "sdk_import_wall_ns": import_wall,
                      "sdk_import_cpu_ns": import_cpu, "client_construct_wall_ns": construct_wall,
                      "client_construct_cpu_ns": construct_cpu,
                      "first_resource_access_wall_ns": access_wall, "first_resource_access_cpu_ns": access_cpu,
                      "first_mocked_call_wall_ns": first_wall, "first_mocked_call_cpu_ns": first_cpu,
                      "repeated_mocked_call_wall_ns_samples": repeated_wall,
                      "repeated_mocked_call_cpu_ns_samples": repeated_cpu,
                      "rss_by_phase": memory, "fixture_records": COLD_RECORDS,
                      "hash_seed": os.environ.get("PYTHONHASHSEED", "random")}))


def cold_samples(samples, timeout=20):
    """Record raw fresh-process samples; parent wall time includes process startup."""
    environment = {key: value for key, value in os.environ.items()
                   if key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")}
    environment.update({"PYTHONHASHSEED": os.environ.get("PYTHONHASHSEED", "0"), "PYTHONNOUSERSITE": "1"})
    result = []
    with tempfile.TemporaryDirectory(prefix="sdk-cold-import-") as workdir:
        for repeat in range(samples):
            started = time.perf_counter_ns()
            completed = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--cold-child"],
                cwd=workdir, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=timeout, check=True,
            )
            parent_wall = time.perf_counter_ns() - started
            row = json.loads(completed.stdout)
            row.update({"repeat": repeat, "fresh_process_wall_ns": parent_wall})
            result.append(row)
    return result


def workload_rows(mode, records, calls, samples, workers):
    """Count all returned rows, including warmups and fresh interpreter calls."""
    cold_rows = samples * COLD_RECORDS * (1 + COLD_REPEATS)
    if mode == "cold":
        return cold_rows

    calls_per_shape = 1  # One warmup shared by all samples.
    if mode in ("all", "lifecycle"):
        calls_per_shape += 2 * samples * calls  # Retain and discard.
    if mode in ("all", "concurrency"):
        # One control plus one fixed-size batch for each worker count.
        calls_per_shape += (1 + len(workers)) * samples * calls
    rows = len(SHAPES) * records * calls_per_shape
    return rows + cold_rows if mode == "all" else rows


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["all", "cold", "lifecycle", "concurrency"], default="all")
    parser.add_argument("--worker-type", required=True)
    parser.add_argument("--source-revision")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--records", type=int, default=64)
    parser.add_argument("--calls", type=int, default=8)
    parser.add_argument("--workers", nargs="+", type=int, default=[1, 4])
    args = parser.parse_args(argv)
    if not 1 <= args.samples <= 15 or not 1 <= args.records <= 2048:
        parser.error("samples must be 1..15 and records 1..2048")
    try:
        for workers in args.workers:
            partition_calls(args.calls, workers)
    except ValueError as exc:
        parser.error(str(exc))
    if len(set(args.workers)) != len(args.workers):
        parser.error("worker counts must be distinct")
    if workload_rows(args.mode, args.records, args.calls, args.samples, args.workers) > 500000:
        parser.error("workload exceeds the 500000-row aggregate work bound")
    if tracemalloc.is_tracing():
        parser.error("allocation tracing must be disabled at process start")
    return args


def main():
    if sys.argv[1:] == ["--cold-child"]:
        cold_child()
        return
    args = parse_args(sys.argv[1:])
    install_network_guard()
    artifact = installed_artifact()
    report = {
        "schema_version": 1, "artifact": artifact, "source_revision": args.source_revision,
        "worker_type": args.worker_type, "mode": args.mode, "samples": args.samples,
        "records_per_response": args.records, "calls_per_sample": args.calls,
        "interpreter": sys.version, "implementation": platform.python_implementation(),
        "platform": platform.platform(), "architecture": platform.machine(),
        "cpu_count": os.cpu_count(), "hash_seed": os.environ.get("PYTHONHASHSEED", "random"),
        "gc_enabled": gc.isenabled(), "gc_thresholds": gc.get_threshold(),
        "packages": {dist.metadata["Name"]: dist.version for dist in metadata.distributions()},
        "harness_sha256": {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                           for name in ("lifecycle_baseline.py", "request_baseline.py", "request_workloads.py")},
        "measurements": [],
        "caveats": [
            "Synthetic fixed responses; no provider, network latency or credentials are involved.",
            "Repeated/distinct/mixed key fixtures have equal bytes; mixed alternates repeated and distinct keys within a response.",
            "Shape comparisons cover JSON response key reuse, not namedtuple construction, and do not prove a caching benefit.",
            "Lifecycle samples use tracemalloc and explicit GC and report no elapsed performance timings.",
            "Payload creation is outside samples. Traced allocations include harness overhead and miss native allocations.",
            "Current RSS is Linux-only; high-water RSS is process-lifetime cumulative and is not retained-object proof.",
            "Concurrency is fixed total work across independent clients, with executor/client setup and teardown included.",
            "Independent clients synchronize their start at a bounded barrier; each timed sample starts after one untimed GC.",
            "Single-client controls omit the executor. Per-call timings include clock overhead and are ordered within each client.",
            "Empirical p95 uses nearest rank; small samples may make it the maximum and do not support precise tail estimates.",
            "Thread results reflect GIL, scheduler and SDK/requests preparation; no shared-client safety claim is made.",
            "Cold import uses fresh interpreters with warm OS file caches; parent time includes process and harness startup.",
            "Cold construction includes the offline Session wrapper; resource access may already be initialized by the constructor.",
            "Cold RSS snapshots are outside each timer and are allocator/page-granularity observations, not allocation traces.",
            "Compare wheel environments on the same worker with matching dependencies, hash seed and repeated run order.",
            "Raw repeat samples are observations; no significance threshold, speedup or optimization conclusion is asserted.",
        ],
    }
    if args.mode in ("all", "cold"):
        report["cold_samples"] = cold_samples(args.samples)
    if args.mode in ("all", "lifecycle", "concurrency"):
        payloads = {shape: make_payload(args.records, shape) for shape in SHAPES}
        # Exactly one untimed warmup call per shape; no adaptive calibration.
        for payload in payloads.values():
            with offline_client(payload) as client:
                exercise_client(client, 1, False)
        for repeat in range(args.samples):
            # Alternate shape order to reduce a fixed ordering bias.
            shapes = list(payloads) if repeat % 2 == 0 else list(reversed(payloads))
            for shape in shapes:
                payload = payloads[shape]
                if args.mode in ("all", "lifecycle"):
                    for retain in ([False, True] if repeat % 2 == 0 else [True, False]):
                        row = lifecycle_sample(payload, args.calls, retain)
                        row.update({"kind": "lifecycle", "shape": shape, "retain_results": retain,
                                    "payload_bytes": len(payload), "repeat": repeat})
                        report["measurements"].append(row)
                if args.mode in ("all", "concurrency"):
                    row = single_client_sample(payload, args.calls)
                    row.update({"kind": "single_client", "shape": shape,
                                "payload_bytes": len(payload), "repeat": repeat})
                    report["measurements"].append(row)
                    counts = args.workers if repeat % 2 == 0 else list(reversed(args.workers))
                    for workers in counts:
                        row = concurrency_sample(payload, args.calls, workers)
                        row.update({"kind": "concurrency", "shape": shape,
                                    "payload_bytes": len(payload), "repeat": repeat})
                        report["measurements"].append(row)
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
