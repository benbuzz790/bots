"""
Entry point for the CLI when run as: python -m bots.dev

This module sets up the environment before importing any bots modules
to ensure tracing is configured correctly for CLI usage.
"""

import os
import sys

# Disable console tracing output for CLI (too verbose)
# Must be set BEFORE importing any bots modules that might initialize tracing
os.environ["BOTS_OTEL_EXPORTER"] = "none"

# Force the config to be loaded with the correct environment variable
# This must happen before any other bots modules are imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
from bots.observability.config import load_config_from_env  # noqa: E402

config = load_config_from_env()

# Now import and run the CLI
from bots.dev.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
