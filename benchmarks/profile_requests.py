"""Worker-only request profiling and paired constraint-cleaning experiment."""

import cProfile
import json
import sys
import time
from pstats import Stats
from unittest.mock import patch

from request_baseline import deny_network, summary


def clean_single_pass(value):
    """Remove generator overhead while preserving its exception boundary.

    The baseline generator wraps StopIteration escaping recursive element
    cleaning as RuntimeError (PEP 479). Iterator acquisition and normal
    exhaustion are outside that boundary and must retain their behavior.
    Keep isinstance and items()/iteration dispatch for subclass inputs.
    """
    if isinstance(value, list):
        result = []
        for item in value:
            try:
                element = clean_single_pass(item)
            except StopIteration as exc:
                raise RuntimeError("generator raised StopIteration") from exc
            if element is not None:
                result.append(element)
        return result if result else None
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            element = clean_single_pass(item)
            if element is not None and element != "":
                result[key] = element
        return result if result else None
    return value


def profile(operation):
    profiler = cProfile.Profile()
    profiler.runcall(operation)
    rows = []
    for (file, line, name), (_, calls, self_s, cumulative_s, _) in Stats(profiler).stats.items():
        if "route4me/" in file.replace("\\", "/"):
            rows.append({"module": file.rsplit("/", 1)[-1], "line": line, "name": name,
                         "calls": calls, "self_ms": self_s * 1000, "cumulative_ms": cumulative_s * 1000})
    return sorted(rows, key=lambda row: -row["self_ms"])[:6]


def paired(size, repeats=17):
    from route4me.advanced_constraint import AdvancedConstraint
    from route4me.utils import clean_dict

    constraint = AdvancedConstraint(
        available_time_windows=[[0, 3600] for _ in range(size)],
        vehicles_id=[i % 4 for i in range(size)],
        max_capacity=0,
        depot_address={"lat": 0.0, "lng": 0.0, "alias": "", "address": None},
    )
    before = json.dumps(vars(constraint))
    ref = json.dumps(constraint.to_dict())
    original, candidate = [], []
    iterations = max(5, 4000 // max(1, size))
    for pair in range(repeats + 2):
        arms = [(clean_dict, original), (clean_single_pass, candidate)]
        for cleaner, values in (arms if pair % 2 == 0 else reversed(arms)):
            with patch("route4me.advanced_constraint.clean_dict", cleaner):
                if json.dumps(constraint.to_dict()) != ref:
                    raise RuntimeError("cleaner returned a different constraint payload")
                start = time.process_time_ns()
                for _ in range(iterations):
                    constraint.to_dict()
                elapsed = (time.process_time_ns() - start) / iterations
            if pair >= 2:
                values.append(elapsed)
    if json.dumps(vars(constraint)) != before:
        raise RuntimeError("constraint input was mutated")
    ratios = [right / left for left, right in zip(original, candidate)]
    return {"items": size, "iterations": iterations, "pairs": len(ratios), "current_cpu_ns": summary(original),
            "prototype_cpu_ns": summary(candidate), "prototype_to_current_ratio": summary(ratios),
            "pairs_prototype_faster": sum(ratio < 1 for ratio in ratios)}


if __name__ == "__main__":
    sys.addaudithook(deny_network)
    from request_workloads import make_workloads

    report = {"constraint_cleaning": [paired(size) for size in (0, 1, 32, 256, 1024)], "profiles": {}}
    with make_workloads(1024) as workloads:
        for name, operation in workloads.items():
            report["profiles"][name] = profile(operation)
    print(json.dumps(report, allow_nan=False))
