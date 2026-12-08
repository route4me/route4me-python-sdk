"""Measure offline request preparation against a specific installed SDK wheel."""

import argparse
import hashlib
import json
import os
import platform
import statistics
import sys
import time
import tracemalloc
from importlib import metadata
from pathlib import Path


def time_samples(operation, samples, iterations, wall_clock, cpu_clock):
    """Return raw wall and process CPU nanoseconds per call, in sample order."""
    wall = []
    cpu = []
    for _ in range(samples):
        start_wall = wall_clock()
        start_cpu = cpu_clock()
        for _ in range(iterations):
            operation()
        cpu.append((cpu_clock() - start_cpu) / iterations)
        wall.append((wall_clock() - start_wall) / iterations)
    return {"wall_ns_per_call": wall, "cpu_ns_per_call": cpu}


def allocation_samples(operation, samples, tracer):
    """Measure the peak traced Python allocation during one call per sample."""
    peaks = []
    for _ in range(samples):
        tracer.start()
        try:
            operation()
            peaks.append(tracer.get_traced_memory()[1])
        finally:
            tracer.stop()
    return peaks


def artifact_info(distribution, package_file):
    """Identify an installed wheel and reject imports shadowed by a checkout."""
    installed = Path(distribution.locate_file("route4me/__init__.py")).resolve()
    if Path(package_file).resolve() != installed:
        raise ValueError("route4me must be imported from the installed wheel")
    origin = json.loads(distribution.read_text("direct_url.json") or "{}")
    digest = origin.get("archive_info", {}).get("hashes", {}).get("sha256")
    if not digest or len(digest) != 64 or not origin.get("url", "").lower().endswith(".whl"):
        raise ValueError("install route4me from an explicit wheel path to record its SHA-256")
    return {"version": distribution.version, "wheel_sha256": digest}


def summary(values):
    middle = statistics.median(values)
    return {
        "samples": values,
        "median": middle,
        "median_absolute_deviation": statistics.median(abs(value - middle) for value in values),
    }


def timing_metrics(times, items_per_call):
    metrics = {key: summary(values) for key, values in times.items()}
    median_cpu = metrics["cpu_ns_per_call"]["median"]
    metrics["median_cpu_ns_per_item"] = median_cpu / items_per_call if items_per_call else None
    return metrics


def deny_network(event, _args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"}:
        raise RuntimeError("Network access is disabled in the request benchmark")


def main(workload_factory=None, harness_files=("request_baseline.py", "request_workloads.py"),
         describe_size=None, items_per_call=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["time", "allocations"], required=True)
    parser.add_argument("--worker-type", required=True, help="Machine type, e.g. e2-standard-2")
    parser.add_argument("--source-revision", help="Source commit used to build the wheel, when known")
    parser.add_argument("--sizes", nargs="+", type=int, default=[0, 1, 32, 256, 1024])
    parser.add_argument("--samples", type=int, default=9)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--iterations", type=int, default=10, help="Calls per timing sample")
    args = parser.parse_args()
    if min(args.sizes) < 0 or min(args.warmups, args.samples, args.iterations) < 1:
        parser.error("sizes must be nonnegative and sample, warmup and iteration counts must be positive")
    if tracemalloc.is_tracing():
        parser.error("start with allocation tracing disabled for independent samples")

    sys.addaudithook(deny_network)
    import route4me
    if workload_factory is None:
        from request_workloads import make_workloads
        workload_factory = make_workloads

    installed = metadata.distribution("route4me")
    try:
        artifact = artifact_info(installed, route4me.__file__)
    except ValueError as error:
        parser.error(str(error))

    report = {
        "schema_version": 1,
        "artifact": artifact,
        "source_revision": args.source_revision,
        "harness_sha256": {
            name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            for name in harness_files
        },
        "worker_type": args.worker_type,
        "platform": platform.platform(),
        "architecture": platform.machine(),
        "cpu_count": os.cpu_count(),
        "interpreter": sys.version,
        "python_implementation": platform.python_implementation(),
        "hash_seed": os.environ.get("PYTHONHASHSEED", "random"),
        "packages": {dist.metadata["Name"]: dist.version for dist in metadata.distributions()},
        "mode": args.mode,
        "warmup_calls": args.warmups,
        "calls_per_sample": args.iterations if args.mode == "time" else 1,
        "measurements": [],
    }
    for size in args.sizes:
        if describe_size is not None:
            report.setdefault("input_details", {})[size] = describe_size(size)
        with workload_factory(size) as workloads:
            for name, operation in workloads.items():
                for _ in range(args.warmups):
                    operation()
                count = size if items_per_call is None else items_per_call(name, size)
                row = {"workload": name, "items": size, "items_per_call": count}
                if args.mode == "time":
                    times = time_samples(
                        operation, args.samples, args.iterations, time.perf_counter_ns, time.process_time_ns
                    )
                    row.update(timing_metrics(times, count))
                else:
                    row["peak_python_bytes"] = summary(allocation_samples(operation, args.samples, tracemalloc))
                report["measurements"].append(row)
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
