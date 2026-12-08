"""Regression tests for the dev-script fixes from the flows/CLI study.

- validate_models_hook must not block a commit when the machine is offline.
- validate_models_hook can be skipped explicitly with BOTS_SKIP_MODEL_VALIDATION.
- bots/dev/start.py (broken import + destructive delete of bots/dev) is gone.
"""

from pathlib import Path
from unittest.mock import Mock

import anthropic

try:  # anthropic SDK 2.x builds on httpx2; 1.x on httpx. Use whichever the SDK brought.
    import httpx2 as httpx
except ImportError:
    import httpx

import bots.dev
from bots.dev.validate_models_hook import check_model_registry


def test_validation_passes_with_warning_when_offline(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("BOTS_SKIP_MODEL_VALIDATION", raising=False)
    client = Mock()
    request = httpx.Request("GET", "https://api.anthropic.com/v1/models")
    client.models.list.side_effect = anthropic.APIConnectionError(request=request)
    monkeypatch.setattr(anthropic, "Anthropic", Mock(return_value=client))

    assert check_model_registry() == 0
    assert "WARNING" in capsys.readouterr().out


def test_validation_can_be_skipped_explicitly(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("BOTS_SKIP_MODEL_VALIDATION", "1")
    client_factory = Mock(side_effect=AssertionError("Must not contact API when skipped"))
    monkeypatch.setattr(anthropic, "Anthropic", client_factory)

    assert check_model_registry() == 0
    client_factory.assert_not_called()
    assert "skipping model validation" in capsys.readouterr().out


def test_destructive_start_script_removed():
    dev_dir = Path(bots.dev.__file__).parent
    assert not (dev_dir / "start.py").exists()
