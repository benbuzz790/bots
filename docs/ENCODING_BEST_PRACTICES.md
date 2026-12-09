# Encoding Best Practices

## Overview

This document gives the rules for Unicode and text encoding in this repository. They prevent mojibake and byte-order-mark (BOM) problems, which are common on Windows.

## Background

**Mojibake** (文字化け) occurs when text is encoded in one character encoding but decoded using a different encoding. For example:
- ✅ (checkmark emoji) displayed as `Γ£à` when UTF-8 is decoded as CP437
- This commonly happens with PowerShell on Windows, which defaults to CP437 encoding

A **byte-order mark** (BOM, `U+FEFF`) is an invisible character that Windows PowerShell 5.1 writes at the start of UTF-8 files. Python then reads it as part of the first line.

## What the Repository Already Does

- `bots/utils/unicode_utils.py`: `clean_unicode_string` removes invalid code points and leading BOMs. It keeps all whitespace, so indentation and the final newline do not change.
- The editing tools (`python_edit`, `markdown_edit`, `patch_edit`) remove a leading BOM when they read and write files. One exception: `patch_edit` writes a file back in the encoding it was read in, and for a UTF-16 file that encoding writes a BOM. `view` only reads; it does not change the file.
- `execute_powershell` sets `[Console]::OutputEncoding` and `$OutputEncoding` to UTF-8 when the session starts, and removes UTF-8 BOMs from files in the current directory after a command. It does not look in subdirectories and does not remove UTF-16 BOMs, so a file created in a new subdirectory can keep its BOM.
- Pre-commit hooks: `repair-mojibake` (`python -m bots.dev.repair_mojibake_hook`) and `remove-boms` (`python -m bots.dev.remove_boms`). CI also runs `remove_boms` before the linters.

## Core Principles

### 1. Always Use UTF-8 Encoding

**DO:**
```python
# File operations
with open(file_path, 'r', encoding='utf-8') as f:
    content = f.read()

# Writing files
with open(file_path, 'w', encoding='utf-8') as f:
    f.write(content)
```

**DON'T:**
```python
# Without explicit encoding (uses system default)
with open(file_path, 'r') as f:  # ❌ BAD
    content = f.read()
```

### 2. PowerShell Subprocess Calls

**DO:**
```python
import subprocess

# CORRECT: With UTF-8 encoding
result = subprocess.run(
    ['powershell', '-Command',
     '[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; ' + command],
    capture_output=True,
    encoding='utf-8',
    errors='replace'
)
```

**DON'T:**
```python
# INCORRECT: Without UTF-8 encoding (causes mojibake)
result = subprocess.run(
    ['powershell', '-Command', command],  # ❌ BAD
    capture_output=True,
    text=True
)
```

### 3. Git Operations

**DO:**
```python
# Git commit messages with emoji
commit_msg = "Add feature ✅"
repo.index.commit(commit_msg)  # Git handles UTF-8 by default

# Reading git output
log_output = repo.git.log('--oneline', encoding='utf-8')
```

**DON'T:**
```python
# Assuming ASCII-only commit messages
commit_msg = "Add feature"  # ❌ Limited, not future-proof
```

### 4. Console Output and Logging

**DO:**
```python
import logging

# Logging with unicode
logger.info(f"Task completed ✅")
print(f"Status: {emoji} | Progress: {percent}%")

# JSON output
import json
data = {"status": "✅", "message": "中文"}
json_str = json.dumps(data, ensure_ascii=False)  # Preserve unicode
```

**DON'T:**
```python
# ASCII-only JSON
json_str = json.dumps(data, ensure_ascii=True)  # ❌ Escapes unicode
```

## Common Pitfalls

### 1. Windows PowerShell Default Encoding

**Problem:** PowerShell on Windows defaults to CP437 (DOS) encoding, not UTF-8.

**Solution:** Always prefix PowerShell commands with UTF-8 encoding setup:
```python
utf8_prefix = '[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; '
command = utf8_prefix + your_command
```

### 2. File Path Encoding

**Problem:** File paths with unicode characters may not work on all systems.

**Solution:**
```python
from pathlib import Path

# Use Path objects which handle encoding properly
file_path = Path("测试文件.txt")
file_path.write_text(content, encoding='utf-8')
```

## Testing Strategy

### Test Categories

1. **PowerShell Subprocess Tests** (`tests/test_subprocess_encoding.py`)
   - Verify UTF-8 encoding prefix works
   - Test that omitting UTF-8 causes mojibake
   - Test error handling with unicode

2. **File I/O Tests** (`tests/test_file_io_unicode.py`)
   - Read/write files with unicode content
   - Unicode filenames
   - Different encodings (utf-8, utf-16, latin-1)
   - Malformed unicode handling

3. **Git Operations Tests** (`tests/test_git_unicode.py`)
   - Commit messages with emoji
   - Git log parsing with unicode
   - File content with unicode

4. **Console Output Tests** (`tests/test_console_encoding.py`)
   - Logging with unicode
   - Progress indicators with emoji
   - Error messages with unicode

Tests for specific past bugs are in `tests/integration/` (`test_bom_encoding_issue162.py`, `test_mojibake_detection_issue162.py`, `test_unicode_mojibake_issue162.py`, `test_bot_unicode_workflow_issue162.py`, `test_issue_186_mojibake_fix.py`) and `tests/e2e/test_issue_158_clean_unicode_string.py`.

### Running Tests

```bash
# Run all encoding tests
pytest tests/test_*encoding*.py tests/test_*unicode*.py -v

# Run specific test category
pytest tests/test_subprocess_encoding.py -v

# Run with coverage
pytest tests/test_*encoding*.py --cov=bots --cov-report=html
```

## Unicode Test Characters

Use these standard test characters from `tests/encoding_fixtures.py`:

```python
UNICODE_TEST_STRINGS = {
    'emoji_checkmark': '✅',
    'emoji_cross': '❌',
    'emoji_warning': '⚠️',
    'emoji_party': '🎉',
    'emoji_memo': '📝',
    'emoji_wrench': '🔧',
    'chinese': '中文测试',
    'arabic': 'العربية',
    'mixed': '✅ Test 中文 🎉 العربية ❌',
}
```

## Debugging Encoding Issues

### 1. Identify the Problem

```python
# Check what encoding is being used
import sys
print(f"Default encoding: {sys.getdefaultencoding()}")
print(f"Filesystem encoding: {sys.getfilesystemencoding()}")
print(f"Stdout encoding: {sys.stdout.encoding}")
```

### 2. Inspect Bytes

```python
# See actual bytes
text = "✅"
print(f"UTF-8 bytes: {text.encode('utf-8')}")  # b'â'
print(f"CP437 decode: {text.encode('utf-8').decode('cp437', errors='replace')}")  # Γ£à
```

### 3. Use Encoding Fixtures

```python
from tests.encoding_fixtures import assert_no_mojibake, UNICODE_TEST_STRINGS

# Verify no mojibake
text = get_output_from_somewhere()
assert_no_mojibake(text, [UNICODE_TEST_STRINGS['emoji_checkmark']])
```

## CI

There is no separate encoding job. The encoding tests run with the rest of the test suite in `.github/workflows/pr-checks.yml` and `main.yml`, on Python 3.12. Both workflows skip their pytest steps when neither `OPENAI_API_KEY` nor `ANTHROPIC_API_KEY` is set. In that case the encoding tests do not run in CI; run them locally.

## References

- [Python Unicode HOWTO](https://docs.python.org/3/howto/unicode.html)
- [PowerShell Character Encoding](https://docs.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_character_encoding)
- [Git Internationalization](https://git-scm.com/book/en/v2/Git-Internals-Environment-Variables)
- [UTF-8 Everywhere Manifesto](http://utf8everywhere.org/)

## Summary

**Golden Rules:**
1. ✅ Always specify `encoding='utf-8'` for file operations
2. ✅ Use UTF-8 prefix for PowerShell subprocess calls
3. ✅ Test with actual unicode characters (emoji, Chinese, Arabic)
4. ✅ Use `assert_no_mojibake()` in tests
5. ✅ Document encoding assumptions in docstrings

**Never:**
1. ❌ Rely on system default encoding
2. ❌ Assume ASCII-only text
3. ❌ Skip encoding tests
4. ❌ Use `text=True` without `encoding='utf-8'` in subprocess
5. ❌ Ignore mojibake in test output
