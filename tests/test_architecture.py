"""Hexagonal boundary: app/core imports only the standard library and app.core itself."""
import ast
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "app" / "core"


def allowed_in_core(name: str) -> bool:
    return name == "app.core" or name.startswith("app.core.") or name.split(".")[0] in sys.stdlib_module_names


def core_violations(root: Path = CORE) -> list[str]:
    bad = []
    for py in root.rglob("*.py"):
        for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            bad += [f"{py.relative_to(root)}: {n}" for n in names if not allowed_in_core(n)]
    return bad


def test_core_imports_no_framework_or_adapter():
    assert not core_violations(), core_violations()


def test_boundary_check_catches_adapter_and_framework_imports(tmp_path):
    (tmp_path / "bad.py").write_text("from app.adapters.store.sqlite import SqliteStore\nimport fastapi\nimport json\n")
    assert core_violations(tmp_path) == ["bad.py: app.adapters.store.sqlite", "bad.py: fastapi"]
