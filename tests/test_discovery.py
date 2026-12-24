import hashlib
import json

import pytest

from arondir.discovery import PreparationBlocked, ProjectMetadataError, Recipe, discover, pytest_checks


@pytest.mark.parametrize("manifest", [
    '[dependency-groups]\ndev = ["pytest>=8", "httpx"]',
    '[project.optional-dependencies]\ntest = ["pytest", "pytest-cov"]',
    '[tool.pytest.ini_options]\naddopts = "-q"',
])
def test_review_discovers_only_a_fixed_pytest_command(tmp_path, manifest):
    (tmp_path / "pyproject.toml").write_text(manifest)
    assert pytest_checks(tmp_path) == ("python3 -m pytest -q",)


@pytest.mark.parametrize("manifest", [
    'invalid', '[project]\ndependencies = ["pytest-plugin"]',
    '[project.scripts]\npytest = "unsafe:main"', '[dependency-groups]\ndev = ["pytest && deploy"]',
])
def test_review_skips_unrelated_or_invalid_python_metadata(tmp_path, manifest):
    (tmp_path / "pyproject.toml").write_text(manifest)
    assert not pytest_checks(tmp_path)


def write_package(checkout, **fields):
    (checkout / "package.json").write_text(json.dumps(fields))


def write_workflow(checkout, content):
    workflows = checkout / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "ci.yml").write_text(content)


def test_discovery_uses_manifest_ci_and_lockfile(tmp_path):
    lockfile = b"lockfileVersion: '9.0'\n"
    (tmp_path / "pnpm-lock.yaml").write_bytes(lockfile)
    write_package(
        tmp_path,
        packageManager="pnpm@10.9.0",
        scripts={
            "lint": "eslint",
            "test:unit": "vitest run",
            "test:integration": "vitest",
            "docs:check": "tsx scripts/check-docs.ts",
        },
    )
    write_workflow(
        tmp_path,
        """\
jobs:
  checks:
    steps:
      - uses: actions/setup-node@v6
        with:
          node-version: '24'
      - run: pnpm docs:check
      - run: pnpm run lint
      - run: pnpm test:unit
      - run: pnpm lint && echo secret-text
      - run: pnpm test:integration
      - run: pnpm lint
        working-directory: subdir
""",
    )
    assert discover(tmp_path) == Recipe(
        node="24",
        pnpm="10.9.0",
        lock_digest=hashlib.sha256(lockfile).hexdigest(),
        checks=("pnpm docs:check", "pnpm lint", "pnpm test:unit"),
    )


def test_discovery_falls_back_to_scripts_and_repo_pin(tmp_path):
    write_package(tmp_path, packageManager="pnpm@9.0.1", scripts={"test": "vitest run"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / ".node-version").write_text("v22.12.0\n")
    assert discover(tmp_path).node == "22.12.0"
    assert discover(tmp_path).checks == ("pnpm test",)


def test_discovery_ignores_non_pnpm_checkout(tmp_path):
    write_package(tmp_path, packageManager="npm@11.0.0")
    assert discover(tmp_path) is None


def test_discovery_blocks_missing_lockfile(tmp_path):
    write_package(tmp_path, packageManager="pnpm@10.9.0")
    with pytest.raises(PreparationBlocked, match="pnpm-lock.yaml"):
        discover(tmp_path)


def test_discovery_hides_unsupported_values(tmp_path):
    write_package(tmp_path, packageManager="pnpm@https://user:secret@example.com")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    with pytest.raises(PreparationBlocked, match="packageManager") as caught:
        discover(tmp_path)
    assert "secret" not in str(caught.value)


def test_discovery_rejects_workflow_directory_symlink(tmp_path):
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    write_package(tmp_path, packageManager="pnpm@10.9.0")
    (tmp_path / ".github").symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(PreparationBlocked, match="symbolic link"):
        discover(tmp_path)


@pytest.mark.parametrize(
    ("filename", "config"),
    [
        (".npmrc", "registry=https://packages.example.org"),
        (".npmrc", "@private:registry = ${PACKAGE_REGISTRY}"),
        (".npmrc", "//registry.npmjs.org/:_authToken=${NPM_TOKEN}"),
        (".npmrc", '"registry" = https://packages.example.org'),
        ("pnpm-workspace.yaml", "registry: https://packages.example.org"),
        (
            "pnpm-workspace.yaml",
            "registries:\n  '@private': https://packages.example.org",
        ),
        (
            "pnpm-workspace.yaml",
            "namedRegistries:\n  private: https://packages.example.org",
        ),
    ],
)
def test_private_registry_still_produces_recipe_for_offline_runtime(
    tmp_path, filename, config
):
    write_package(tmp_path, packageManager="pnpm@10.9.0")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / ".node-version").write_text("24\n")
    (tmp_path / filename).write_text(config + "\n")

    assert filename in discover(tmp_path).registry_blocker


def test_standard_public_registry_settings_allow_automatic_preparation(tmp_path):
    write_package(tmp_path, packageManager="pnpm@10.9.0")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / ".node-version").write_text("24\n")
    (tmp_path / ".npmrc").write_text(
        "# registry=https://old.example.com\nregistry=https://registry.npmjs.org/\nengine-strict=true\n"
        "fund=false\naudit=false\nsave-exact=true\nlegacy-peer-deps=true\n"
    )
    (tmp_path / "pnpm-workspace.yaml").write_text(
        "ignoredBuiltDependencies:\n  - sharp\n"
    )

    assert discover(tmp_path).registry_blocker is None


def test_unknown_npm_setting_reports_location_without_echoing_credentials(tmp_path):
    write_package(tmp_path, packageManager="pnpm@10.9.0", engines={"node": "24"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / ".npmrc").write_text("audit=false\n\n//private.example/:_authToken=secret-value\n")
    reason = discover(tmp_path).registry_blocker
    assert ".npmrc line 3" in reason
    assert "private.example" not in reason and "secret-value" not in reason


def test_malformed_workspace_can_be_repaired_by_the_model(tmp_path):
    write_package(tmp_path, packageManager="pnpm@10.9.0", engines={"node": "24"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / "pnpm-workspace.yaml").write_text("packages: [unfinished")
    with pytest.raises(ProjectMetadataError, match="invalid YAML in pnpm-workspace.yaml"):
        discover(tmp_path)
