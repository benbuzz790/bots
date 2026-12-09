# CI/CD Pipeline Commands Reference for Claude

This document provides essential commands for accessing information from GitHub Actions CI/CD pipeline runs.

## Essential Commands

### 0. Running linters

Run all linters to match CI checks:

```powershell
black --check --diff .
isort --check-only --diff .
flake8 . --count --statistics --show-source
```

To auto-fix formatting issues:

```powershell
black .
isort .
python -m bots.dev.remove_boms
```

**Best Practices for Linting**

- Run linters without output truncation and exactly as shown above

### 0.5 Running tests

```powershell
python -m pytest tests -m "not api and not installation"
```

This selection can still call the Anthropic API if `ANTHROPIC_API_KEY` is set: `tests/unit/test_model_validation.py::TestModelAvailability` and `tests/integration/test_prompt_naming_fixed.py` have no `api` marker.

`pytest.ini` runs tests in parallel. Add `-n0` to run them in one process. Tests marked `api` call real providers and need API keys; CI runs them too. Tests marked `installation` build virtual environments and need `-n0`.

### 1. Running PRs

```powershell
gh pr checks <PR_NUMBER>
gh run view <RUN_ID> --log-failed
gh run view <RUN_ID> --log | Select-String -Pattern "error|FAILED|would reformat|AssertionError|E[0-9]{3}|F[0-9]{3}" -Context x,y
gh api repos/<OWNER>/<REPO>/actions/jobs/<JOB_ID>/logs
gh pr comment <PR_NUMBER> --body "## Update:..."

```

**Tip:** Get the RUN_ID from the URL in gh pr checks output.
**Tip:** If `--log-failed` prints nothing, fetch the job log with the `gh api` command above. The JOB_ID is also in the URL.
**Please:** Always submit an update comment.

---

### 2. Extract CodeRabbit AI Prompts

Extract actionable AI prompts from CodeRabbit review comments:

```powershell
python -m bots.dev.pr_comment_parser <REPO> <PR_NUMBER>
python -m bots.dev.pr_comment_parser "owner/repo" 123
```

This tool extracts the "🤖 Prompt for AI Agents" sections from the most recent CodeRabbit comments.

---

### Linter Versions

`black` and `isort` are pinned to exact versions, because a different version formats code differently:

- `requirements-dev.txt`: `black==26.12.0`, `isort==9.0.2`
- `.pre-commit-config.yaml`: the same versions
- `.github/workflows/fast-checks.yml` and `main.yml`: the same versions
- `.github/workflows/pr-checks.yml` installs from `requirements-dev.txt`

If CI reports formatting that your local run does not, install the pinned versions: `pip install -r requirements-dev.txt`. When you change a pin, change it in every file in this list.

`flake8` is pinned only in `.pre-commit-config.yaml`. `mypy` is not pinned.

---
