---
target_repo: example-org/widget
work_type: autoresearch
public_title: "Optimize widget test suite runtime"
max_iterations: 25
max_minutes: 60
open_pr: true
measure_cmd: "python3 scripts/bench_tests.py"
checks_cmd: "python3 -m unittest discover -s tests"
metric_name: test_ms
metric_unit: ms
metric_direction: lower
---
# Reduce unit test runtime

Profile the unit test suite and eliminate redundant setup or I/O without
weakening assertions or skipping tests. Keep changes focused and maintainable.

Use the fixed test selection and fixtures in the benchmark. Measure elapsed
time from test runner startup until the last test passes. The benchmark
prints one line such as `METRIC test_ms=1240` on stdout.
