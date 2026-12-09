"""Regression tests for markdown_edit bugs found in the 2026-12 repo study."""

import os

from bots.tools.markdown_edit import _read_file_bom_safe, _write_file_bom_safe, markdown_edit


def _write(tmp_path, name, text):
    path = os.path.join(str(tmp_path), name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_duplicate_parent_and_child_removal_keeps_next_section(tmp_path):
    """Re-inserting a section and its child must not wipe the following section."""
    path = _write(tmp_path, "dup.md", "# Doc\n\n## A\n\nold a\n\n### A1\n\nold a1\n\n## C\n\nkeep c\n")
    markdown_edit(path, "## A\n\nnew a\n\n### A1\n\nnew a1", coscope_with="__FILE_END__")
    text = _read(path)
    assert "## C" in text
    assert "keep c" in text
    assert text.count("## A\n") == 1
    assert text.count("### A1") == 1
    assert "old a" not in text


def test_file_end_append_does_not_remove_same_named_nested_section(tmp_path):
    """A '## Notes' append must not delete an unrelated '### Notes' under another section."""
    path = _write(tmp_path, "nested.md", "# Doc\n\n## Intro\n\n### Notes\n\nintro notes\n\n## Other\n\nother\n")
    markdown_edit(path, "## Notes\n\nnew notes", coscope_with="__FILE_END__")
    text = _read(path)
    assert "intro notes" in text
    assert "### Notes" in text
    assert "new notes" in text


def test_duplicate_removal_respects_delete_a_lot(tmp_path):
    """Removing a >100-line duplicate section needs delete_a_lot=True."""
    body = "\n".join(f"line {i}" for i in range(150))
    original = f"# Doc\n\n## Big\n\n{body}\n\n## Tail\n\ntail\n"
    path = _write(tmp_path, "big.md", original)

    result = markdown_edit(path, "## Big\n\nsmall", coscope_with="__FILE_END__")
    assert "delete_a_lot" in result
    assert _read(path) == original

    markdown_edit(path, "## Big\n\nsmall", coscope_with="__FILE_END__", delete_a_lot=True)
    text = _read(path)
    assert "line 149" not in text
    assert "small" in text
    assert "tail" in text


def test_replace_section_with_subsections_does_not_duplicate_them(tmp_path):
    """Replacement content that includes the subsections replaces them too."""
    path = _write(tmp_path, "rep.md", "# Doc\n\n## A\n\nold a\n\n### A1\n\nold a1\n\n## B\n\nb\n")
    markdown_edit(f"{path}::A", "## A\n\nnew a\n\n### A1\n\nnew a1")
    text = _read(path)
    assert text.count("### A1") == 1
    assert "old a1" not in text
    assert "new a1" in text
    assert "## B" in text and "\nb\n" in text


def test_replace_section_without_subsections_keeps_children(tmp_path):
    """Existing behaviour: replacing only a section's own text keeps its subsections."""
    path = _write(tmp_path, "keep.md", "# Doc\n\n## A\n\nold a\n\n### A1\n\nkeep a1\n\n## B\n\nb\n")
    markdown_edit(f"{path}::A", "## A\n\nnew a\n")
    text = _read(path)
    assert "keep a1" in text
    assert "old a" not in text


def test_bom_safe_io_preserves_whitespace(tmp_path):
    """The module's BOM-safe I/O strips only the BOM, never leading/trailing whitespace."""
    path = os.path.join(str(tmp_path), "ws.md")
    content = "    indented first line\n\ntext\n\n"
    _write_file_bom_safe(path, "﻿" + content)
    assert _read_file_bom_safe(path) == content
