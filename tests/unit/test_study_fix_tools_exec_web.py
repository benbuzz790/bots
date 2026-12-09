"""Regression tests for python_execution_tool and web_tool fixes from the study.

- execute_python must run the current interpreter (sys.executable), not "python" from PATH.
- execute_python must accept module-level `from x import *` (illegal inside a function).
- web_search must list sources when the SDK returns objects rather than dicts.
"""

import sys
from types import SimpleNamespace

import pytest

import bots.tools.python_execution_tool as pet
import bots.tools.web_tool as web_tool


class _FakePopen:
    """Records the command line and returns a canned successful result."""

    calls = []

    def __init__(self, args, **kwargs):
        _FakePopen.calls.append(args)
        self.returncode = 0

    def communicate(self, timeout=None):
        return ("ok\n", "")


def test_execute_python_uses_sys_executable(monkeypatch):
    _FakePopen.calls = []
    monkeypatch.setattr(pet.subprocess, "Popen", _FakePopen)
    result = pet.execute_python("print('hi')")
    assert "ok" in result
    assert _FakePopen.calls, "Popen was not called"
    assert _FakePopen.calls[0][0] == sys.executable


def test_execute_python_allows_star_import():
    result = pet.execute_python("from math import *\nprint(floor(2.7))")
    assert "SyntaxError" not in result
    assert "2" in result


def test_execute_python_star_import_keeps_main_wrapper_behaviour():
    # Errors in user code are still reported through the wrapper.
    result = pet.execute_python("from math import *\nraise ValueError('boom')")
    assert "boom" in result


class _FakeMessages:
    def __init__(self, response):
        self._response = response

    def create(self, **kwargs):
        if kwargs.get("tools"):
            return self._response
        # Question-format validation call: answer "Y".
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="Y")])


class _FakeClient:
    response = None

    def __init__(self, api_key=None):
        self.messages = _FakeMessages(_FakeClient.response)


def _sdk_like_response():
    results = [
        SimpleNamespace(type="web_search_result", title="Example Title", url="https://example.com/a", page_age="2 days"),
        SimpleNamespace(type="web_search_result", title="Second", url="https://example.com/b", page_age=None),
    ]
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="The answer is 42."),
            SimpleNamespace(type="web_search_tool_result", content=results),
        ]
    )


def test_web_search_lists_object_sources(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    _FakeClient.response = _sdk_like_response()
    monkeypatch.setattr(web_tool.anthropic, "Anthropic", _FakeClient)
    out = web_tool.web_search("What is the answer?")
    assert "The answer is 42." in out
    assert "=== SOURCES ===" in out
    assert "Example Title" in out
    assert "https://example.com/a" in out
    assert "(2 days)" in out
    assert "https://example.com/b" in out


def test_web_search_still_accepts_dict_sources(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    _FakeClient.response = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="Dict answer."),
            SimpleNamespace(
                type="web_search_tool_result",
                content=[{"type": "web_search_result", "title": "D", "url": "https://d.example", "page_age": "1 day"}],
            ),
        ]
    )
    monkeypatch.setattr(web_tool.anthropic, "Anthropic", _FakeClient)
    out = web_tool.web_search("What is the dict answer?")
    assert out.split().count("https://d.example") == 1
    assert "(1 day)" in out


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
