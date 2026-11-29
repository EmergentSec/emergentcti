"""Only ``cti.services.ai.outbound`` may make approval types (#17, #44).

Two layers enforce this. At runtime every approval, gateway answer and research
value carries a seal (``test_services/test_outbound_seals.py``), so a value built,
copied or altered elsewhere is refused. This static test stops what a seal
cannot: a module asking ``outbound`` itself to sign something, and it catches the
other bypasses before they run.

**Limits.** Python has no private state. Both layers guard against mistakes and
shortcuts in this codebase, not against a module written to defeat them:

* It reads names. Code that assembles one at run time (``getattr(m, a + b)``,
  ``globals()``, ``eval``, ``importlib`` with a computed name, ``gc``, ``ctypes``)
  is caught only where it uses a spelling listed below.
* Reading the seal key, or calling a private ``outbound`` function that way,
  defeats the seal as well.
* It covers Python under ``src``, ``scripts`` and ``alembic``. Tests may forge, and
  mint through ``tests/approval_helpers.py``. Dependencies are not read.
* Whether the content ``outbound`` approves is right is for other tests.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SEALED = {"ApprovedOutbound", "FeedResearch"}
TYPES_MODULE = "cti.services.ai.outbound_types"
CONSTRUCTOR = SRC / "cti/services/ai/outbound.py"
DEFINITIONS = SRC / "cti/services/ai/outbound_types.py"
#: The gateway needs the class at runtime for its isinstance check, and signs answers.
GATEWAY = SRC / "cti/services/ai/gateway.py"
#: ``outbound`` names only the gateway may use.
GATEWAY_ONLY = {"seal_outcome"}
#: Runs before any request: replaces a generated JWT secret on the settings object.
MAY_SET_ATTRIBUTES = {SRC / "cti/main.py"}
MODULES = {"outbound", "outbound_types"}


def _is_type_checking(test: ast.expr) -> bool:
    return ast.unparse(test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}


def _typing_only(tree: ast.AST) -> set[ast.AST]:
    """Nodes that never run: exactly ``if TYPE_CHECKING:`` bodies."""
    nodes: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            for statement in node.body:
                nodes.update(ast.walk(statement))
    return nodes


def _annotations(tree: ast.AST) -> set[ast.AST]:
    nodes: set[ast.AST] = set()
    for node in ast.walk(tree):
        for field in ("annotation", "returns"):
            annotation = getattr(node, field, None)
            if isinstance(annotation, ast.AST):
                nodes.update(ast.walk(annotation))
    return nodes


def _isinstance_types(tree: ast.AST) -> set[ast.AST]:
    return {
        argument
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "isinstance"
        for argument in node.args[1:]
    }


def violations(source: str, *, gateway: bool = False, may_set: bool = False) -> list[str]:
    tree = ast.parse(source)
    ignored = _typing_only(tree)
    readable = _annotations(tree) | (_isinstance_types(tree) if gateway else set())
    sealed, modules, replacers, dataclass_modules = set(SEALED), set(MODULES), {"replace"}, set()
    found: list[str] = []

    def report(node: ast.AST, message: str) -> None:
        found.append(f"line {getattr(node, 'lineno', 0)}: {message}")

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            from_guarded = module.rpartition(".")[2] in MODULES
            for name in node.names:
                alias = name.asname or name.name
                if name.name in SEALED:
                    sealed.add(alias)
                if name.name in MODULES:
                    modules.add(alias)
                if module in {"dataclasses", "copy"} and name.name in {"replace", "__replace__"}:
                    replacers.add(alias)
                if node in ignored:
                    continue
                if name.name in SEALED and not (gateway and name.asname is None):
                    report(node, f"runtime import of {name.name}")
                if from_guarded and name.name == "*":
                    report(node, f"star import of {module}")
                if from_guarded and name.name.startswith("_"):
                    report(node, f"imports private {name.name}")
                if from_guarded and name.name in GATEWAY_ONLY and not gateway:
                    report(node, f"imports {name.name}")
                if name.name == "outbound_types":
                    report(node, "runtime import of outbound_types")
        if isinstance(node, ast.Import):
            for name in node.names:
                last = name.name.rpartition(".")[2]
                if last == "outbound_types" and node not in ignored:
                    report(node, "runtime import of outbound_types")
                if last in MODULES and name.asname:
                    modules.add(name.asname)
                if name.name in {"dataclasses", "copy"}:
                    dataclass_modules.add(name.asname or name.name)

    def is_module(node: ast.AST) -> bool:
        last = ast.unparse(node).rpartition(".")[2]
        return last in modules

    for node in ast.walk(tree):
        if node in ignored:
            continue
        if isinstance(node, ast.Name) and node.id in sealed and node not in readable:
            report(node, f"uses {node.id}")
        if isinstance(node, ast.Attribute):
            if node.attr in SEALED and node not in readable:
                report(node, f"references {node.attr}")
            if is_module(node.value):
                if node.attr.startswith("_"):
                    report(node, f"uses private {node.attr}")
                if node.attr in GATEWAY_ONLY and not gateway:
                    report(node, f"uses {node.attr}")
            if (
                node.attr in {"__setattr__", "__new__"}
                and ast.unparse(node.value) == "object"
                and not may_set
            ):
                report(node, f"object.{node.attr}")
            if node.attr == "__replace__":
                report(node, "__replace__")
        if isinstance(node, ast.Constant) and node.value in SEALED | GATEWAY_ONLY:
            report(node, f"names {node.value} dynamically")
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.endswith(".outbound_types")
        ):
            report(node, "names outbound_types dynamically")
        if isinstance(node, ast.Call):
            function = node.func
            name = ast.unparse(function)
            if (
                name in {"getattr", "vars", "setattr", "dir"}
                and node.args
                and is_module(node.args[0])
            ):
                report(node, f"{name}() on {ast.unparse(node.args[0])}")
            if isinstance(function, ast.Name) and function.id in replacers:
                report(node, "dataclasses.replace()")
            if (
                isinstance(function, ast.Attribute)
                and function.attr == "replace"
                and ast.unparse(function.value) in dataclass_modules
            ):
                report(node, "dataclasses.replace()")
            if isinstance(function, ast.Attribute) and function.attr == "__class__":
                report(node, "calls __class__")
            if isinstance(function, ast.Call) and ast.unparse(function.func) == "type":
                report(node, "calls type(x)")
    return found


def scanned_files() -> list[Path]:
    return sorted(
        path
        for directory in ("src", "scripts", "alembic")
        for path in (ROOT / directory).rglob("*.py")
        if path not in (CONSTRUCTOR, DEFINITIONS)
    )


def test_only_outbound_makes_approvals() -> None:
    offenders = {
        str(path.relative_to(ROOT)): found
        for path in scanned_files()
        if (
            found := violations(
                path.read_text(), gateway=path == GATEWAY, may_set=path in MAY_SET_ATTRIBUTES
            )
        )
    }
    assert offenders == {}


def test_the_rule_is_not_a_no_op() -> None:
    """Guards against a rename silently disabling it."""
    assert len(scanned_files()) > 100
    source = CONSTRUCTOR.read_text()
    for name in SEALED:
        assert f"uses {name}" in " ".join(violations(source))
    assert "seal_outcome" in source and "seal_outcome" in GATEWAY.read_text()


IMPORT = f"from {TYPES_MODULE} import ApprovedOutbound"
TYPES = "from cti.services.ai import outbound_types as t"
OUTBOUND = "from cti.services.ai import outbound"
BYPASSES = [
    f"{IMPORT}\nApprovedOutbound()",
    f"{IMPORT} as A\nA()",
    f"{TYPES}\nt.ApprovedOutbound()",
    f"{TYPES}\nmake = t.ApprovedOutbound\nmake()",
    f"import {TYPES_MODULE}",
    f"import {TYPES_MODULE} as t",
    "getattr(types, 'FeedResearch')()",
    # Copying with changed fields
    "import dataclasses\ndataclasses.replace(approved, content='x')",
    "import dataclasses as d\nd.replace(x, content='x')",
    "from dataclasses import replace\nreplace(x, content='x')",
    "from dataclasses import replace as r\nr(x, content='x')",
    "import copy\ncopy.replace(x, content='x')",
    "x.__replace__(content='x')",
    "import copy\ny = copy.copy(x)\nobject.__setattr__(y, 'content', 'x')",
    "object.__setattr__(x, 'content', 'x')",
    "type(x)(1, 2)",
    "x.__class__(1, 2)",
    "object.__new__(cls)",
    # Reaching the names indirectly
    f"from {TYPES_MODULE} import *\nA = ApprovedOutbound\nA()",
    "from cti.services.ai.outbound import *",
    f"{OUTBOUND}\nvars(outbound)['Approved' + 'Outbound']()",
    f"{OUTBOUND}\ngetattr(outbound, 'Approved' + 'Outbound')()",
    f"{OUTBOUND}\noutbound.__dict__['Approved' + 'Outbound']()",
    f"{OUTBOUND} as o\ngetattr(o, name)()",
    f"{OUTBOUND}\noutbound.ApprovedOutbound()",
    f"if not TYPE_CHECKING:\n    {IMPORT}",
    f"if TYPE_CHECKING or True:\n    {IMPORT}",
    f"if TYPE_CHECKING:\n    pass\nelse:\n    {IMPORT}",
    f"import importlib\nimportlib.import_module('{TYPES_MODULE}')",
    f"{IMPORT}\nclass Mine(ApprovedOutbound): ...",
    # Asking outbound to sign
    f"{OUTBOUND}\noutbound._approve_feed(auth, 's', p, m, i, 'instructions', [])",
    f"{OUTBOUND}\noutbound._seal_approval()",
    f"{OUTBOUND}\noutbound._SEAL_KEY",
    "from cti.services.ai.outbound import _seal_approval",
    "from cti.services.ai.outbound import seal_outcome",
    f"{OUTBOUND}\noutbound.seal_outcome(approved, text='x')",
    f"{OUTBOUND}\ngetattr(outbound, 'seal_outcome')",
]


@pytest.mark.parametrize("source", BYPASSES)
def test_checker_catches_bypasses(source: str) -> None:
    assert violations(source)


@pytest.mark.parametrize(
    "source",
    [
        f"{IMPORT} as A",
        f"{IMPORT}\nA = ApprovedOutbound",
        f"{IMPORT}\nApprovedOutbound()",
        f"{IMPORT}\nf(ApprovedOutbound)",
        f"{IMPORT}\nclass Mine(ApprovedOutbound): ...",
    ],
)
def test_the_gateway_may_only_check_the_type(source: str) -> None:
    assert violations(source, gateway=True)


def test_checker_allows_legitimate_use() -> None:
    annotated = (
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        f"from {TYPES_MODULE} import OutboundRef\n"
        "if TYPE_CHECKING:\n"
        f"    {IMPORT}\n"
        "def f(a: ApprovedOutbound) -> ApprovedOutbound | None: ...\n"
        "x: ApprovedOutbound = f()\n"
        "'a'.replace('a', 'b')\n"
    )
    assert violations(annotated) == []
    assert violations(f"{IMPORT}\nisinstance(a, ApprovedOutbound)", gateway=True) == []
