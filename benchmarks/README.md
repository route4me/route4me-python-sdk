# Request preparation benchmarks

These workloads support [#153](https://github.com/route4me/route4me-python-sdk/issues/153) and the [Python performance baseline](https://github.com/route4me/route4me-python-sdk/issues/152). They measure dictionary cleaning, bracketed query preparation, and a public route update with a synthetic response. The route workload includes Requests serialization and SDK response handling. The helper workloads isolate traversal. All inputs are synthetic.

## Compare the two wheels

Use an isolated benchmark worker and the same interpreter, dependencies, hardware, harness revision and sizes for both environments. Stage these wheels and their dependencies before starting:

- The released 1.0.0 wheel identified in [the baseline pin](../.github/api-compatibility/baseline.json).
- A wheel built from the [reference commit](https://github.com/route4me/route4me-python-sdk/commit/200aa4a649907a4799d42239f7c25a1d2e0c784a). Record the commit and wheel digest together. When evaluating a patch later, also build its wheel.

Use separate virtual environments. Install the same dependency versions from the staged wheelhouse into each, then install the SDK with `python -m pip install --no-index --no-deps /path/to/route4me.whl` using the actual wheel filename. The runner reads the installed wheel's SHA-256 from pip's installation metadata and checks that Python imported the installed package. Both reference wheels identify themselves as version 1.0.0, so compare the recorded digests.

Run the same script from a scratch directory outside the SDK checkout, with `PYTHONPATH` unset. For example, set `PYTHON` to the environment's interpreter, `HARNESS` to the absolute path of `request_baseline.py`, and `WORKER_TYPE` to the worker's machine type. Give each environment its own output directory.

```sh
export PYTHONHASHSEED=0
"$PYTHON" "$HARNESS" --mode time --worker-type "$WORKER_TYPE" > timing.json
"$PYTHON" "$HARNESS" --mode allocations --worker-type "$WORKER_TYPE" > allocations.json
```

Pass `--source-revision` for a source-built wheel. The default sizes are 0, 1, 32, 256 and 1024 input rows. Each workload warms up three times. Timing collects nine samples of ten calls each. The separate allocation process collects nine single-call peaks with Python's allocation tracer. Input generation and client setup are outside the samples. DNS and socket connections are disabled inside the runner.

Each result includes the raw samples, median, median absolute deviation, package versions and harness digests. Time is measured per call, with process CPU time per input row for nonempty cases. Allocation results are peak traced Python bytes per call. Compare like-sized workloads and inspect sample variability before proposing an SDK change. CI exercises the fixture behavior and sampler arithmetic with deterministic inputs. Performance measurements are run separately.
