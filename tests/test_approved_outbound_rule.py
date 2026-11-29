"""Only ``cti.services.ai.outbound`` may construct approval types (#17).

``ApprovedOutbound`` is proof that the server built and checked the exact
content. The gateway trusts any instance, so constructing one elsewhere would
bypass the TLP gate, redaction and approval. This test makes the rule
enforceable instead of documented.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
SEALED = {"ApprovedOutbound", "FeedResearch"}
TYPES_MODULE = "cti.services.ai.outbound_types"
CONSTRUCTOR = SRC / "cti/services/ai/outbound.py"
DEFINITIONS = SRC / "cti/services/ai/outbound_types.py"
#: The gateway needs the class at runtime for its isinstance check.
MAY_IMPORT_AT_RUNTIME = {CONSTRUCTOR, SRC / "cti/services/ai/gateway.py"}


def _type_checking_nodes(tree: ast.AST) -> set[ast.AST]:
    nodes: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            for statement in node.body:
                nodes.update(ast.walk(statement))
    return nodes


def violations(source: str, *, may_import: bool) -> list[str]:
    """Runtime imports (unless allowed) and any construction of a sealed type."""
    tree = ast.parse(source)
    typing_only = _type_checking_nodes(tree)
    aliases = set(SEALED)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for name in node.names:
                if name.name in SEALED:
                    aliases.add(name.asname or name.name)
                    if node not in typing_only and not may_import:
                        found.append(f"line {node.lineno}: runtime import of {name.name}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in aliases:
                found.append(f"line {node.lineno}: constructs {name}")
            # Copying with changed fields forges one just as well.
            if name == "replace" and "approved" in ast.unparse(node).lower():
                found.append(f"line {node.lineno}: replace() on an approval")
        if (
            isinstance(node, ast.Attribute)
            and node.attr in SEALED
            and node not in typing_only
            and not may_import
        ):
            found.append(f"line {node.lineno}: references {node.attr}")
        if isinstance(node, ast.Constant) and node.value in SEALED and not may_import:
            found.append(f"line {node.lineno}: names {node.value} dynamically")
    return found


def test_only_outbound_constructs_approvals() -> None:
    offenders = {
        str(path.relative_to(SRC)): found
        for path in sorted(SRC.rglob("*.py"))
        if path not in (CONSTRUCTOR, DEFINITIONS)
        if (found := violations(path.read_text(), may_import=path in MAY_IMPORT_AT_RUNTIME))
    }
    assert offenders == {}


def test_outbound_does_construct_them() -> None:
    """Guards against a rename silently turning the rule into a no-op."""
    source = CONSTRUCTOR.read_text()
    for name in SEALED:
        assert f"constructs {name}" in " ".join(violations(source, may_import=True))


@pytest.mark.parametrize(
    "source",
    [
        f"from {TYPES_MODULE} import ApprovedOutbound\nApprovedOutbound()",
        f"from {TYPES_MODULE} import ApprovedOutbound as A\nA()",
        "from cti.services.ai import outbound_types as t\nt.ApprovedOutbound()",
        "from cti.services.ai import outbound_types as t\nmake = t.ApprovedOutbound\nmake()",
        "getattr(types, 'FeedResearch')()",
        "import dataclasses\ndataclasses.replace(approved, content='x')",
    ],
)
def test_checker_catches_bypasses(source: str) -> None:
    assert violations(source, may_import=False)


def test_checker_allows_annotations() -> None:
    source = (
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        f"    from {TYPES_MODULE} import ApprovedOutbound\n"
        "def f(a: ApprovedOutbound) -> None: ...\n"
    )
    assert violations(source, may_import=False) == []
