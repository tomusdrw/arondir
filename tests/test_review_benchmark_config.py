"""Benchmark config builders must emit keys Harness expects (task_timeout)."""

from arondir import review_benchmark
from arondir.harness import Harness


def test_build_bench_config_uses_task_timeout(tmp_path):
    cfg = review_benchmark._build_bench_config(
        tmp_path, repo="org/repo", owner="bot", endpoint="http://127.0.0.1:8080/v1", model="test",
        reasoning_effort="high", timeout=42, rules_dir="", max_passes=2,
        instructions="", rules_file=str(tmp_path / "rules.md"),
    )
    assert cfg["task_timeout"] == 42
    assert "timeout" not in cfg
    # Harness reads task_timeout directly; constructing it must not KeyError.
    assert Harness(cfg, lambda *args, **kwargs: None).timeout == 42
