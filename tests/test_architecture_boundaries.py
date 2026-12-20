"""Architectural boundary test guaranteeing `core/` has zero dependency on `interfaces/` or UI/Web frameworks."""

import ast
from pathlib import Path


FORBIDDEN_CORE_IMPORTS = frozenset(
    {"interfaces", "typer", "rich", "mcp", "fastapi", "uvicorn"}
)


def test_core_layer_has_zero_interface_dependencies() -> None:
    core_root = Path(__file__).resolve().parents[1] / "core"
    violations: list[str] = []

    for py_file in core_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_pkg = alias.name.split(".")[0]
                    if top_pkg in FORBIDDEN_CORE_IMPORTS:
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_pkg = node.module.split(".")[0]
                if top_pkg in FORBIDDEN_CORE_IMPORTS:
                    violations.append(f"{py_file.name}: from {node.module} import ...")

    assert violations == [], f"core/ 계층 분리 위반 발견: {violations}"
