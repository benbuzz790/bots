"""Regression tests for python_edit bugs found in the tools study.

1. ``delete_a_lot`` arrives as a string from tool calls, so ``"False"`` used to
   count as true and bypass the 100-line safety check.
2. ``DefinitionRemover`` used to delete same-named definitions that were nested
   (inside functions or other classes) when overwriting a duplicate.
"""

import os
import tempfile

from bots.tools.python_edit import python_edit


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _big_file(path):
    body = "\n".join(f"def f{i}():\n    return {i}\n" for i in range(60))
    _write(path, body)
    return body


# --- delete_a_lot string coercion -------------------------------------------


def test_delete_a_lot_string_false_keeps_safety_check():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "big.py")
        original = _big_file(path)

        result = python_edit(path, "x = 1", delete_a_lot="False")

        assert "safety check" in result.lower(), result
        assert _read(path) == original


def test_delete_a_lot_other_false_strings_keep_safety_check():
    for value in ("false", "0", "no", ""):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "big.py")
            original = _big_file(path)

            result = python_edit(path, "x = 1", delete_a_lot=value)

            assert "safety check" in result.lower(), (value, result)
            assert _read(path) == original


def test_delete_a_lot_string_true_allows_large_replacement():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "big.py")
        _big_file(path)

        result = python_edit(path, "x = 1", delete_a_lot="True")

        assert "replaced" in result.lower(), result
        assert _read(path).strip() == "x = 1"


def test_delete_a_lot_string_false_blocks_large_scoped_deletion():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "big_class.py")
        methods = "\n".join(f"    def m{i}(self):\n        return {i}\n" for i in range(60))
        original = "class Big:\n" + methods
        _write(path, original)

        result = python_edit(f"{path}::Big", "", delete_a_lot="False")

        assert "safety check" in result.lower(), result
        assert _read(path) == original


# --- DefinitionRemover scoping ----------------------------------------------


def test_file_level_overwrite_keeps_nested_function_with_same_name():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "nested_func.py")
        _write(
            path,
            "def helper():\n"
            "    return 0\n"
            "\n"
            "\n"
            "def outer():\n"
            "    def helper():\n"
            "        return 1\n"
            "\n"
            "    return helper()\n",
        )

        result = python_edit(path, "def helper():\n    return 2\n", coscope_with="__FILE_END__")

        content = _read(path)
        assert "overwrote 1" in result.lower(), result
        assert "return 0" not in content, content
        assert "return 1" in content, content  # nested helper must survive
        assert "return 2" in content, content
        assert "def outer" in content, content


def test_file_level_overwrite_keeps_nested_class_with_same_name():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "nested_class.py")
        _write(
            path,
            "class Config:\n" "    y = 1\n" "\n" "\n" "class Outer:\n" "    class Config:\n" "        x = 1\n",
        )

        python_edit(path, "class Config:\n    z = 1\n", coscope_with="__FILE_END__")

        content = _read(path)
        assert "y = 1" not in content, content
        assert "x = 1" in content, content  # Outer.Config must survive
        assert "z = 1" in content, content


def test_class_scope_overwrite_keeps_function_nested_in_method():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "method_nested.py")
        _write(
            path,
            "class A:\n"
            "    def other(self):\n"
            "        def run():\n"
            "            return 'nested'\n"
            "\n"
            "        return run()\n"
            "\n"
            "    def run(self):\n"
            "        return 'old'\n",
        )

        python_edit(f"{path}::A", "def run(self):\n    return 'new'\n", coscope_with="other")

        content = _read(path)
        assert "'old'" not in content, content
        assert "'new'" in content, content
        assert "'nested'" in content, content  # function inside other() must survive


def test_nested_class_scope_overwrite_leaves_outer_methods_alone():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "outer_inner.py")
        _write(
            path,
            "class Outer:\n"
            "    class Inner:\n"
            "        def anchor(self):\n"
            "            return 'anchor'\n"
            "\n"
            "        def go(self):\n"
            "            return 'inner-old'\n"
            "\n"
            "    def go(self):\n"
            "        return 'outer'\n",
        )

        python_edit(f"{path}::Outer::Inner", "def go(self):\n    return 'inner-new'\n", coscope_with="anchor")

        content = _read(path)
        assert "'inner-old'" not in content, content
        assert "'inner-new'" in content, content
        assert "'outer'" in content, content  # Outer.go must survive
