# Contributing to bots

We welcome contributions to the bots project! Here are some guidelines to help you get started.

## Development Setup

You need Python 3.12 or newer.

### 1. Install Dependencies

```bash
# Install production dependencies
pip install -r requirements.txt
# Install development dependencies (formatters, linters, test tools)
pip install -r requirements-dev.txt
# Install the package in editable mode
pip install -e .
```

Or use the Makefile (Linux/Mac) or make.ps1 (Windows):

```bash
make install-dev    # Linux/Mac
.\make.ps1 install-dev  # Windows
```

`requirements-dev.txt` pins black (26.12.0) and isort (9.0.2) to the versions CI uses. A different version formats code differently, so install from this file rather than installing the formatters yourself.

### 2. Set Up Pre-commit Hooks (Recommended)

Pre-commit hooks automatically format and check your code before each commit:

```bash
# Install pre-commit hooks
pre-commit install
# Test the hooks (optional)
pre-commit run --all-files
```

The hooks run black, isort, autoflake, and flake8, fix whitespace and line endings, remove BOMs, repair mojibake, validate the model registry, and reinstall the package in editable mode.

Two things to expect:

- When a hook changes a file, the commit stops. Stage the changes and commit again.
- The model registry hook compares `bots/foundation/models.py` with the Anthropic models API. It needs `ANTHROPIC_API_KEY` and a network connection. Without them it prints a warning and lets the commit through.

## Development Commands

We provide a `Makefile` (and `make.ps1` with the same targets for Windows):

```bash
make help         # Show all available commands
make format       # Format code (black, isort, markdownlint, remove BOMs)
make check        # Check formatting (black, isort, flake8, markdownlint)
make lint         # Same as make check
make test         # Run all tests with coverage
make test-fast    # Run all tests, stop after 10 failures
make clean        # Remove temporary files
```

`make format` and `make check` call `markdownlint`, which is a Node tool and is not installed by the Python requirements (`npm install -g markdownlint-cli`).

### Running tests

`make test` runs everything, including the tests that call real provider APIs. Those need API keys and cost a little money. Most of the time you want the tests without the `api` and `installation` markers:

```bash
pytest tests -m "not api and not installation"
```

This selection is not fully offline. Two tests that call the Anthropic API have no `api` marker: `tests/unit/test_model_validation.py::TestModelAvailability` and `tests/integration/test_prompt_naming_fixed.py`. They skip themselves, or fall back, when `ANTHROPIC_API_KEY` is not set. Unset the key if you want to be sure that nothing is billed.

Other useful selections:

```bash
# Tests that call the real APIs (set ANTHROPIC_API_KEY, OPENAI_API_KEY, GOOGLE_API_KEY)
pytest tests -m "api and not installation"

# One file, in a single process
pytest tests/unit/test_models.py -n0

# The installation tests (slow; they build fresh virtual environments)
pytest tests/test_install_in_fresh_environment.py -n0
```

`pytest.ini` runs tests in parallel by default. Add `-n0` to run them in one process, which makes failures easier to read. Mark a new test that makes a real API call with `@pytest.mark.api`.

**Before pushing, run:**

```bash
make format
make check
pytest tests -m "not api and not installation"
```

## Reporting Issues

If you find a bug or have a suggestion for improving the project, please open an issue on the GitHub repository.

## Pull Request Workflow

All changes to the `main` branch must go through a pull request (PR) process with automated checks and code review. This ensures code quality and prevents regressions.

### Quick Start

1. **Create a feature branch:**

   ```bash
   git checkout -b feature/my-feature
   ```

2. **Make your changes** (keep them small and focused - follow YAGNI and KISS principles)
3. **Format and test locally** (see "Before pushing" above)
4. **Commit and push:**

   ```bash
   git add .
   git commit -m "Add feature X"
   git push origin feature/my-feature
   ```

5. **Create Pull Request on GitHub** - Fill out the PR template
6. **Wait for automated checks:**
   - **Fast Checks** must pass. This is the only check that blocks a merge, and only its unit-test step can fail it. Its black, isort and flake8 steps report warnings and do not fail the job.
   - **PR Checks** run the full suite with coverage (threshold 50%), black, isort, flake8, and a Bandit security scan. They do not block a merge, but a failure there needs an explanation. The test and coverage steps run only if the repository has an `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` secret. Without one, those steps are skipped and the job still passes, so check the step list before you rely on a green result.
   - CodeRabbit AI will review your code
7. **Address feedback:**
   - Fix any failing checks
   - Respond to CodeRabbit suggestions
   - Make requested changes from human reviewers
8. **Merge:** Once approved and the required check passes, a maintainer will merge your PR

See [docs/CI_STRATEGY.md](docs/CI_STRATEGY.md) for what each workflow runs.
