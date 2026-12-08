"""Measure response conversion, validation, row processing and transport."""

from contextlib import contextmanager

from request_baseline import main


@contextmanager
def make_workloads(size):
    from transformation_workloads import make_workloads as transformation_cases
    from transport_workloads import transport_cases

    with transformation_cases(size) as transforms, transport_cases(size) as (transfers, _, _file):
        yield {**transforms, **transfers}


def describe_size(size):
    from transport_workloads import transfer_counts

    return {"transfers": transfer_counts(size)}


def items_per_call(name, size):
    """Count rows processed by one call; fixed validation and logging have no row input."""
    if name in {
        "validation_minimal", "validation_rich", "validation_invalid",
        "validated_request_normal", "validated_request_debug", "retry_request_normal", "retry_request_debug",
    }:
        return None
    if name == "page_first":
        from transport_workloads import PAGE_SIZE

        return min(size, PAGE_SIZE)
    return size


if __name__ == "__main__":
    main(make_workloads, (
        "request_baseline.py", "request_workloads.py", "extra_baseline.py",
        "transformation_workloads.py", "transport_workloads.py",
    ), describe_size, items_per_call)
