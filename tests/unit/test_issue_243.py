"""Issue #243: view_dir matches file extensions without regard to case."""

from bots.tools.code_tools import view_dir


def _tree(tmp_path):
    (tmp_path / "NOTES.MD").write_text("notes", encoding="utf-8")
    (tmp_path / "Script.Py").write_text("x = 1", encoding="utf-8")
    (tmp_path / "data.csv").write_text("a,b", encoding="utf-8")
    sub = tmp_path / "docs"
    sub.mkdir()
    (sub / "GUIDE.TXT").write_text("guide", encoding="utf-8")
    return tmp_path


def test_uppercase_file_extensions_match(tmp_path):
    out = view_dir(str(_tree(tmp_path)), target_extensions="['py', 'txt', 'md']")
    assert "NOTES.MD" in out
    assert "Script.Py" in out
    assert "data.csv" not in out


def test_directory_with_only_uppercase_matches_is_listed(tmp_path):
    out = view_dir(str(_tree(tmp_path)), target_extensions="['txt']")
    assert "docs/" in out
    assert "GUIDE.TXT" in out


def test_uppercase_target_extensions_match(tmp_path):
    out = view_dir(str(_tree(tmp_path)), target_extensions="['MD', '.PY']")
    assert "NOTES.MD" in out
    assert "Script.Py" in out
