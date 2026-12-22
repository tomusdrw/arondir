# Local verification and public review text

All review sources use the same path. A fresh review resolves the repository's
checks and runs them on an offline copy of the PR head. Both read-only sessions
see the same outcome. A failed check blocks approval. The review can still
identify a defect in the diff, and it never starts a repair.

The worker image provides pytest and Arondir's dependencies in a dedicated
Python environment. The project under test comes from the checkout. Additional
project dependencies can come from operator toolchains or the frozen pnpm store.

Review text is checked before recording a GitHub write. On recovery, look for a
receipt before editing an older draft. Preserve the verdict, target lines and
receipt marker. Keep operational evidence out of comments and PR descriptions.

Regression coverage includes the original review wording, meaningful test
coverage gaps, consent withdrawal, changed base commits and lost responses.
The container smoke test runs pytest against a fixture that shadows the worker
package, including from an isolated Python subprocess.
