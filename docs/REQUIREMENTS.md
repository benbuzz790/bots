# Requirements Files Organization

This document explains the organization of the requirements files in this project.

## Files

### requirements.txt

Contains all **core dependencies** required for the bots framework to function. These are the minimum packages needed to use the framework in production.

**Categories:**

- **LLM Provider SDKs**: anthropic, openai, google-genai
- **Type hints**: typing_extensions
- **Code manipulation**: libcst
- **Serialization**: dill
- **System utilities**: psutil
- **Observability**: opentelemetry-api, opentelemetry-sdk

**Installation:**

```bash
pip install -r requirements.txt
```

### requirements-dev.txt

Contains all **development dependencies** needed for contributing to the project, running tests, formatting code, and building documentation.

**Categories:**

- **Testing**: pytest and plugins (pytest-asyncio, pytest-cov, pytest-timeout, etc.)
- **Code formatting**: black, isort (pinned to exact versions; see Version Constraints)
- **Linting**: flake8, mypy
- **Security**: bandit
- **Documentation**: sphinx, sphinx-rtd-theme
- **Pre-commit hooks**: pre-commit
- **Encoding detection and git operations for tests**: chardet, GitPython
- **Optional observability exporter**: the OpenTelemetry OTLP exporter (not installed on ARM64 Windows, where its `grpcio` dependency does not build)

**Installation:**

```bash
pip install -r requirements.txt -r requirements-dev.txt
```

### setup.py

Defines the package installation configuration. It includes:

- Core dependencies (the same list as requirements.txt)
- Python 3.12 or later (`python_requires`)
- Optional extras:
  - [dev]: development dependencies
  - [observability]: the OTLP and Jaeger exporters

**Installation:**

```bash
# Basic installation
pip install .
# Development installation (editable mode with dev dependencies)
pip install -e .[dev]
# With observability exporters
pip install .[observability]
```

## Testing Requirements Completeness

To verify that all requirements files are comprehensive and complete, run:

```bash
pytest tests/test_install_in_fresh_environment.py -v -n0
```

`-n0` is required. The tests create virtual environments and are skipped when pytest runs in parallel, which is the default in `pytest.ini`. The full file takes about 15 minutes.

This test suite:

1. Creates fresh virtual environments
2. Installs dependencies from requirements files
3. Verifies all packages are present
4. Tests that the package can be imported
5. Ensures pytest and development tools work correctly

The test finds the expected packages by scanning the code for imports. An import inside `try: ... except ImportError:` is treated as optional and is not required. Examples are `lazy_impl` in `bots/dev/decorators.py` and the `httpx2`/`httpx` fallback in two test files.

## Maintenance

When adding new dependencies:

1. Add to requirements.txt if it's a core dependency
2. Add to requirements-dev.txt if it's only needed for development
3. Update setup.py to match
4. Run the installation test to verify completeness
5. Use version constraints (>=) to allow flexibility while ensuring minimum versions

## Version Constraints

Most packages have a minimum version constraint (>=) and no upper limit. This is to:

- Allow users to get security updates
- Avoid dependency conflicts with other packages
- Maintain compatibility with newer versions

Two packages are pinned to exact versions: `black==26.12.0` and `isort==9.0.2`. A different formatter version formats code differently, so the same pin is set in `requirements-dev.txt`, `.pre-commit-config.yaml` and the CI workflows (`fast-checks.yml`, `main.yml`). When you change one, change all of them.

Two minimums are set by features the code uses: `openai>=1.45.0` (the `max_completion_tokens` parameter) and `GitPython>=3.1.45,<4.0`.
