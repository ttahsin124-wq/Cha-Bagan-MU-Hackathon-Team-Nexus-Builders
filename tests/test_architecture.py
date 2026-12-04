"""Hexagonal boundary: core/ imports only the standard library and itself."""
import ast
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "core"


def test_core_imports_no_framework_or_adapter():
    bad = []
    for py in CORE.rglob("*.py"):
        for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for name in names:
                top = name.split(".")[0]
                if top != "core" and top not in sys.stdlib_module_names:
                    bad.append(f"{py.name}: {name}")
    assert not bad, bad
