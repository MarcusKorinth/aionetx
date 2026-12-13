# Contributing to aionetx

Thanks for contributing.

## Start here

1. read `README.md` for usage and scope
2. read `docs/architecture.md` for canonical semantics and invariants
3. keep changes minimal, explicit, and reviewable

By participating in this project you agree to abide by the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Developer Certificate of Origin

All code contributions must be made with Developer Certificate of
Origin (DCO) sign-off. Add a `Signed-off-by` trailer to every commit:

```text
Signed-off-by: Your Name <your.email@example.com>
```

The usual Git command is:

```bash
git commit -s
```

By signing off, you assert that you have the right to submit the
contribution under the project license. Pull requests with unsigned
commits are not accepted.

## Project-specific expectations

These rules are critical and must be preserved:

- preserve lifecycle and event-ordering semantics
- keep the transport boundary strict:
  - no protocol parsing, framing, or business logic in transport code
- add or update tests when behavior changes
- update documentation when user-visible behavior or guarantees change

## Development workflow

### Branching strategy

- `main` should remain integration-ready and green
- no direct commits to `main`
- keep each pull request focused on one concern
- avoid mixing refactors and behavior changes unless the coupling is real and
  unavoidable

### Branch naming

Use the following pattern:

```text
<type>/<short-description>
```

Examples:

```text
feat/tcp-reconnect-backoff
fix/duplicate-close-event
refactor/event-dispatch
docs/readme-installation
test/reconnect-behavior
chore/repo-bootstrap
```

### Working process

1. create a branch from `main`
2. implement your change
3. write clean commits
4. ensure tests pass
5. open a pull request

### Optional pre-commit checks

Install the development tools in your active Python environment, then enable
the local Git hook if you want checks before each commit:

```bash
python -m pip install -e ".[dev]"
pre-commit install
pre-commit run --all-files
```

The hooks run Ruff lint and format checks on staged Python files. The all-files
command checks tracked Python files. They use the active environment's Python
and Ruff, so keep that environment active when committing. Run `ruff format .`
to apply formatting locally; use the testing commands below for type and
behavior checks.

## Commit message policy

This project uses Conventional Commits.

### Format

```text
<type>(<scope>): <summary>

[optional body]

[optional footer]
```

### Header rules

- use imperative mood, for example `add`, not `added`
- do not end the header with a period
- maximum 72 characters
- keep it concise and descriptive
- scope is recommended but optional

Examples:

```text
feat(factory): add multicast receiver creation helper
fix(tcp): prevent duplicate connection closed event
refactor(events): split dispatch and validation logic
docs(readme): clarify lifecycle model
```

### Allowed types

```text
feat      new functionality
fix       bug fix
refactor  internal restructuring without behavior change
docs      documentation changes
test      tests
build     build system or dependencies
ci        CI/CD changes
perf      performance improvements
chore     maintenance tasks
revert    revert previous commit
```

### Commit body guidelines

The commit body should explain context, not repeat the diff.

It should answer:

- why was this change necessary?
- what was changed conceptually?

Recommended structure:

```text
Why:
- describe the problem or motivation

What:
- describe the key changes
- mention important design decisions
```

### When a body is required

A commit body is required for:

- `feat`
- `fix`
- `refactor`
- any change affecting behavior, API, lifecycle, or semantics

A commit body is optional for:

- `docs`
- small `test` changes
- trivial `chore` or `ci` updates

### Readability

- header: max 72 characters
- body: keep paragraphs readable in GitHub and terminal tools; avoid
  very long lines, but wrap where it improves clarity rather than to
  satisfy a fixed column count

### Footer

Use footers for metadata when relevant:

```text
BREAKING CHANGE: description
Refs: #123
Closes: #123
```

## Pull requests

### General rules

- pull requests must be focused on a single concern
- avoid mixing refactoring and behavior changes
- prefer small to medium-sized pull requests
- ensure the change is reviewable

### PR title

PR titles should follow Conventional Commits:

```text
<type>(<scope>): <summary>
```

### PR expectations

Before opening a PR:

- tests pass
- documentation is updated if needed
- changes are cleanly structured

A good PR should clearly explain:

- what was changed
- why it was changed
- any important side effects or constraints

### Labels

Issues and pull requests use scoped labels to describe different review
questions:

- use exactly one `type:*` label for the intended change kind, matching the
  Conventional Commit type when possible
- use zero or more `area:*` labels for the affected subsystem or project
  surface
- use `severity:*` labels for defects, findings, security work, or other
  risk-bearing changes where priority matters

`type:*` and `area:*` labels may intentionally overlap. For example, a CI
workflow change can use both `type:ci` (the change kind) and `area:ci` (the
affected project area).

## Testing

Add tests for new behavior and regression tests for bug fixes. During iteration,
run the affected files or marker slices; avoid repeating overlapping suites
after the relevant checks pass.

For tools matching CI, install the pinned build and development requirements in
a fresh virtual environment, then install the project without resolving extra
dependencies:

```bash
python -m pip install --require-hashes -r requirements/ci-build-tools.txt
python -m pip install --require-hashes -r requirements/ci-dev-tools.txt
python -m pip install --no-build-isolation --no-deps -e .
python -m pip check
```

Before opening a pull request, run all required static checks and at least the
required behavior slice:

```bash
python -m ruff check .
python -m ruff format --check .
python -m mypy src
python -m pytest -q -m "not multicast and not slow and not integration and not hypothesis" --timeout=60
```

For CI, release, lifecycle, or packaging changes, use the fuller local runtime
checks:

```bash
python scripts/ci/assert_integration_semantic_shard.py
python -m pytest -q -m "not multicast and not slow and not hypothesis" --cov=aionetx --cov-report=term-missing --cov-fail-under=85 --timeout=60
python -m pytest -q -m "reliability_smoke and not hypothesis" --timeout=60
```

The coverage selection includes API symbol checks, behavior-critical tests,
integration tests, and the integration smoke and semantic shards. The
reliability selection adds the required slow checks and deterministic multicast
startup contract. For focused iteration, select `behavior_critical`,
`integration_smoke`, or `integration_semantic` with the exclusions used in
[CI](.github/workflows/ci.yml), rather than rerunning each subset after the
coverage selection.

For packaging changes, also build and check artifact metadata:

```bash
python -m build --no-isolation
python scripts/ci/check_distribution_artifacts.py "dist/*"
```

Verify wheel and sdist installs in separate clean environments using
`scripts/ci/install_single_artifact.py`, then run
`scripts/ci/installed_artifact_smoke.py`,
`scripts/ci/installed_artifact_semantic_minisuite.py`, and `python -m pip check`.
The [CI](.github/workflows/ci.yml) and [release](.github/workflows/release.yml)
workflows contain the exact install commands.

Workflow pin validation can run locally with `python scripts/ci/check_sha_pins.py`.
It requires the GitHub CLI and `GH_TOKEN`; without the token it skips validation.
Required CI supplies the token and treats validation failures as blocking.

Local runs cover one Python version and operating system. Hosted CI also runs
the supported Python matrix and Linux, macOS, and Windows packaging checks.
Pull-request dependency review, CodeQL/security-alert gates, and DCO status
checks are enforced through GitHub; local tests do not replace those results.
Release checks additionally verify tag/provenance and publishing requirements.

Hypothesis tests remain optional. With Hypothesis installed, run the dedicated
selection with `python -m pytest -q -m hypothesis --timeout=60`.

## Documentation

Documentation must be updated when:

- behavior changes
- APIs change
- guarantees or invariants change

## Versioning

This project follows Semantic Versioning:

- `fix` -> patch
- `feat` -> minor
- breaking changes -> major

## Final notes

- prefer clarity over cleverness
- prefer explicit design over implicit behavior
- prefer behaviorally strong tests over incidental implementation checks

Consistency in history and structure is critical for long-term
maintainability.
