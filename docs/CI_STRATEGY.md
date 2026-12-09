# CI Strategy

CI is split so that the check that blocks a merge is fast, and the slow checks inform without blocking. This document describes the workflows in `.github/workflows/` as they are now.

## The workflows

| Workflow | File | Runs on | Platform | Blocks merge |
| --- | --- | --- | --- | --- |
| Fast Checks | `fast-checks.yml` | every push and pull request | Ubuntu | Yes |
| PR Checks | `pr-checks.yml` | pull requests to `main` | Windows | No |
| CI | `main.yml` | pushes to `main`, manual run | Windows | No (runs after merge) |
| Security Scan | `security.yml` | pushes and pull requests to `main`, Sundays 02:00 UTC | Ubuntu | No |
| Documentation | `docs.yml` | pushes and pull requests to `main` | Ubuntu | No |

Branch protection on `main` (see `docs/branch_protection.json`) requires one status check: **Fast Checks (Linting & Unit Tests)**. The branch must also be up to date with `main`.

All workflows use Python 3.12.

### Fast Checks (about 5 minutes, 10-minute limit)

- black, isort, and flake8. These steps report warnings and do not fail the job.
- Unit tests that need no network:

  ```bash
  pytest tests/unit/ -v -n auto -m "not slow and not integration and not api" --maxfail=3
  ```

A failing unit test is what blocks a merge.

### PR Checks (up to 120 minutes)

Three jobs:

- **Tests with coverage.** The whole suite in parallel, including the tests that call the Anthropic, OpenAI, and Gemini APIs (the keys are repository secrets). Then the installation tests and the serial end-to-end tests, each with `-n0`. Coverage must be at least 50%. Each of these steps runs only if `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` is set. If neither secret is available (a pull request from a fork, for example), the test, installation, serial and coverage steps are all skipped and the job still succeeds. Open the job and check that the steps ran before you rely on a green result.
- **Code quality.** black, isort, and flake8 must pass here. mypy runs but does not fail the job.
- **Security.** Bandit over `bots/`. It uploads a report and does not fail the job.

These jobs do not block a merge, but look at them before merging. A red API test can be a real regression, or it can be the provider: a rate limit, an outage, or an account that is out of credit.

### CI (after merge)

Runs on `main` after a merge: the full suite serially (`-n 0`), the integration tests, the same linters, and `actionlint` on the workflow files. The full-suite step runs if `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` is set. The integration step needs both keys: with only one, it is skipped.

### Security Scan

Runs `safety`, `bandit`, and `semgrep` and uploads the reports. It never fails the build; read the reports.

### Documentation

Builds the Sphinx documentation in `docs/` and uploads the HTML.

## Formatter versions

black and isort are pinned to the same versions in four places, so a local run and CI agree:

- `.pre-commit-config.yaml`
- `requirements-dev.txt`
- `fast-checks.yml`
- `main.yml`

The versions are black 26.12.0 and isort 9.0.2. When you upgrade one, change all four. `pr-checks.yml` installs from `requirements-dev.txt`, so it follows automatically. flake8 is pinned only in `.pre-commit-config.yaml`.

## Test markers and parallel runs

`pytest.ini` runs tests in parallel by default (`-n auto --dist loadgroup`) and defines the markers. The ones that matter for CI:

| Marker | Meaning |
| --- | --- |
| `api` | Makes real API calls. Needs keys and a network. |
| `integration` | Tests several components together. |
| `slow` | Slow test. |
| `serial`, `cli_serial` | Must not run at the same time as other tests of the same marker. `conftest.py` puts each group on one worker. |
| `installation` | Builds a fresh virtual environment and installs the package. Slow. |
| `flaky` | Can fail because model output varies. |

Useful selections:

```bash
# Everything without the api and installation markers (what to run before pushing)
pytest tests -m "not api and not installation"

# The API tests (needs keys; costs a little money)
pytest tests -m "api and not installation"

# The installation tests (two files). They skip themselves under xdist, so use -n0.
pytest tests -m installation -n0
```

The first selection is not fully keyless. `tests/unit/test_model_validation.py::TestModelAvailability` and `tests/integration/test_prompt_naming_fixed.py` call the Anthropic API but have no `api` marker. They skip themselves, or fall back, when `ANTHROPIC_API_KEY` is not set. The Fast Checks command also selects the first of them; that job has no key, so the test is skipped there.

`-n0` turns parallel running off. Do not use `-p no:xdist`: `pytest.ini` passes `-n`, which fails without the plugin.

Tests not marked `api` get an offline list of Anthropic models, so the `CLAUDE_*_LATEST` models resolve without a network.

## Why the slow checks do not block

- The full suite takes too long for a tight edit-push loop.
- API tests depend on outside services and can fail for reasons the change did not cause.
- The project is built with its own tools, so `main` has to stay easy to move.

The cost is that a regression can reach `main`. PR Checks on the pull request and CI after the merge are there to catch it quickly: read them, and fix a real failure straight away.
