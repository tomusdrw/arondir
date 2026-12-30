"""Unit tests for unified diff parsing, oversized data filtering, and chunking."""

from arondir.review_diff import (
    chunk_diff_files,
    filter_prompt_diff,
    prepare_pass_diff_chunks,
    prioritize_patch_for_files,
    split_unified_diff,
)
from arondir.review_rules import ReviewRule, rule_matches_path


def _fake_file_diff(path: str, body_lines: list[str], *, deleted: bool = False, binary: bool = False) -> str:
    if binary:
        return f"diff --git a/{path} b/{path}\nindex 111..222 100644\nBinary files a/{path} and b/{path} differ\n"
    if deleted:
        body = "\n".join(f"-{line}" for line in body_lines)
        return (
            f"diff --git a/{path} b/{path}\n"
            f"deleted file mode 100644\n"
            f"--- a/{path}\n"
            f"+++ /dev/null\n"
            f"@@ -1,{len(body_lines)} +0,0 @@\n"
            f"{body}\n"
        )
    body = "\n".join(f"+{line}" for line in body_lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(body_lines)} @@\n"
        f"{body}\n"
    )


def _rule(rule_id: str, *, scope: str = "diff", paths=("**",), exclude=()):
    return ReviewRule(
        id=rule_id,
        title=rule_id,
        enabled=True,
        severity="blocking" if rule_id in {"defects", "closing-issues"} else "advisory",
        scope=scope,
        pass_name="default",
        paths=list(paths),
        exclude=list(exclude),
        locked=False,
        requires_issues=rule_id == "closing-issues",
        body="check",
        trusted=True,
        source="builtin",
    )


def test_split_unified_diff_handles_normal_deleted_binary_quoted_and_synthetic():
    assert split_unified_diff("+bare synthetic diff without git header\n") == []

    quoted = (
        'diff --git "a/dir/my file.ts" "b/dir/my file.ts"\n'
        '--- "a/dir/my file.ts"\n'
        '+++ "b/dir/my file.ts"\n'
        "@@ -1 +1 @@\n-old\n+new\n"
    )
    patch = (
        _fake_file_diff("src/app.ts", ["const a = 1;", "const b = 2;"])
        + _fake_file_diff("src/old.ts", ["gone"], deleted=True)
        + _fake_file_diff("assets/logo.png", [], binary=True)
        + quoted
    )
    files = split_unified_diff(patch)
    assert [f.path for f in files] == ["src/app.ts", "src/old.ts", "assets/logo.png", "dir/my file.ts"]
    assert files[0].added_lines == 2 and files[0].removed_lines == 0
    assert files[1].removed_lines == 1
    assert files[2].is_binary is True

    pure_rename = (
        'diff --git a/old.name "b/new name.txt"\n'
        "similarity index 100%\n"
        "rename from old.name\n"
        'rename to "new name.txt"\n'
        'diff --git a/src.bin "b/dir/quoted bin.dat"\n'
        'Binary files a/src.bin and "b/dir/quoted bin.dat" differ\n'
    )
    renamed_files = split_unified_diff(pure_rename)
    assert [f.path for f in renamed_files] == ["new name.txt", "dir/quoted bin.dat"]


def test_filter_prompt_diff_omits_lockfiles_and_oversized_json_but_keeps_small_configs():
    patch = (
        _fake_file_diff("package.json", ['{"name": "demo"}'])
        + _fake_file_diff("package-lock.json", ['{"lockfileVersion": 3}'])
        + _fake_file_diff("packages/configs/dev-full.json", ['{"blob": "' + ("a" * 5000) + '"}'])
        + _fake_file_diff("packages/configs/dev-small.json", ['{"slots": 6}'])
        + _fake_file_diff("packages/core/main.ts", ["export const x = 1;"])
    )
    files = split_unified_diff(patch)
    kept, omitted = filter_prompt_diff(files)
    assert [f.path for f in kept] == [
        "package.json",
        "packages/configs/dev-small.json",
        "packages/core/main.ts",
    ]
    assert len(omitted) == 2
    assert any("package-lock.json" in line and "lockfile" in line for line in omitted)
    assert any("dev-full.json" in line and "oversized data/fixture file" in line for line in omitted)


def test_chunk_diff_files_keeps_small_prs_single_and_splits_large_by_package():
    small_files = split_unified_diff(
        _fake_file_diff("packages/core/a/x.ts", ["x = 1"]) + _fake_file_diff("packages/core/b/y.ts", ["y = 2"])
    )
    assert len(chunk_diff_files(small_files, trigger_bytes=10_000, max_chunks=3)) == 1

    # Large diff spanning 3 distinct packages splits into balanced package-cohesive chunks.
    big_line = "const payload = '" + ("z" * 400) + "';"
    large_patch = (
        _fake_file_diff("packages/jam/node/a.ts", [big_line] * 45)
        + _fake_file_diff("packages/jam/node/b.ts", [big_line] * 10)
        + _fake_file_diff("packages/core/bytes/c.ts", [big_line] * 55)
        + _fake_file_diff("packages/workers/api/d.ts", [big_line] * 55)
    )
    large_files = split_unified_diff(large_patch)
    chunks = chunk_diff_files(large_files, trigger_bytes=38_000, target_chunk_bytes=30_000, max_chunks=3)
    assert 2 <= len(chunks) <= 3
    flattened = [f.path for chunk in chunks for f in chunk]
    assert flattened == [f.path for f in large_files]
    # Cohesive siblings in packages/jam/node stay together in the first chunk.
    assert "packages/jam/node/a.ts" in [f.path for f in chunks[0]]
    assert "packages/jam/node/b.ts" in [f.path for f in chunks[0]]


def test_prepare_pass_diff_chunks_filters_excluded_tests_and_keeps_pr_scope_unchunked():
    big_line = "export const line = '" + ("k" * 400) + "';"
    patch = (
        _fake_file_diff("packages/jam/a/mod.ts", [big_line] * 60)
        + _fake_file_diff("packages/jam/b/mod.ts", [big_line] * 60)
        + _fake_file_diff("packages/jam/a/mod.test.ts", [big_line] * 60)
    )
    files = split_unified_diff(patch)
    filtered, omitted = filter_prompt_diff(files)

    # Conventions pass (advisory-only) excludes *.test.ts from the inline diff, includes the
    # PR manifest, and stays single-pass so chunking does not multiply advisory nitpicks.
    conv_rule = _rule("typeberry-idioms", scope="diff", paths=["**/*.ts"], exclude=["**/*.test.ts"])
    conv_chunks = prepare_pass_diff_chunks(
        patch, files, filtered, omitted, [conv_rule], rule_matches_path_fn=rule_matches_path, max_diff_chunks=3,
    )
    assert len(conv_chunks) == 1
    assert "packages/jam/a/mod.test.ts" not in conv_chunks[0][1]
    assert "Pull request changed files manifest" in conv_chunks[0][0]

    # Design pass with PR-wide rule stays unchunked (1 chunk containing all 3 files).
    design_rules = [_rule("alternatives", scope="pr"), _rule("test-quality", scope="diff")]
    design_chunks = prepare_pass_diff_chunks(
        patch, files, filtered, omitted, design_rules, rule_matches_path_fn=rule_matches_path, max_diff_chunks=3,
    )
    assert len(design_chunks) == 1
    assert len(design_chunks[0][1]) == 3

    # Default pass with defects + closing-issues IS eligible for chunking.
    default_rules = [_rule("defects", scope="diff"), _rule("closing-issues", scope="pr")]
    default_chunks = prepare_pass_diff_chunks(
        patch, files, filtered, omitted, default_rules, rule_matches_path_fn=rule_matches_path, max_diff_chunks=3,
    )
    assert len(default_chunks) >= 2


def test_prioritize_patch_for_files_places_blocking_files_first_within_budget():
    big_line = "const data = '" + ("m" * 300) + "';"
    patch = (
        _fake_file_diff("packages/core/unrelated.ts", [big_line] * 60)
        + _fake_file_diff("packages/jam/target.ts", [big_line] * 10)
    )
    files = split_unified_diff(patch)
    out = prioritize_patch_for_files(files, [], {"packages/jam/target.ts"}, max_bytes=8_000)
    assert "packages/jam/target.ts" in out
    assert "omitted from verification diff budget" in out
