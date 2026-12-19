# Contributing to Arondir

Open a pull request against the default branch. Describe the user-visible change and how you verified it. For a behavior change, include a regression test. Changes involving GitHub writes should exercise a restart immediately after GitHub accepts the request.

Run `uv sync --locked` and `uv run pytest -q` locally. The [development guide](README.md#development) lists the strict sandbox tests and the modules responsible for each stage. Test with fixtures or a disposable repository.

For changes to automatic reviews, see the [review lifecycle and recovery notes](docs/automatic-reviews.md). They explain which events may start a review, what survives a restart and how to exercise GitHub writes locally.

For any dashboard, HTML, or alert email change, follow the [UI guidelines](docs/ui-guidelines.md) and [AGENTS.md](AGENTS.md) so all views continue to share `arondir/ui.py`, `arondir/ui.css`, and `arondir.ui.PALETTE`.

Pull requests must pass **Required CI** and resolve outstanding review conversations. CI tests Python 3.11 and 3.15, builds the distribution, and runs the real OpenCode harness inside the container against a synthetic endpoint. Merge requires the branch to be up to date. An independent approval is optional while the project has one maintainer with write access.

The [branch ruleset](.github/rulesets/default-branch.json) is a reproducible copy for maintainers. GitHub enforces the installed ruleset. Update both when changing the required check name or review policy.

Contributions are licensed under the [MIT License](LICENSE).
