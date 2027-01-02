"""The lift imports neither the pass-schedule experiments nor their search engine."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINES = {"stoneburner", "stoneburner_mlir"}
LAB = {"lab", "experiment", "dataset", "schedule", "study"}


def _imports(path):
    """The top-level names the source at ``path`` imports absolutely, at any depth."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            yield node.module.partition(".")[0]


def test_lift_does_not_import_experiments():
    """Only the experiments under tools/lab reach the search engine."""
    lab = {path.stem: set(_imports(path)) for path in (ROOT / "tools/lab").glob("*.py")}
    assert "stoneburner_mlir" in lab["schedule"] and "deity_informant" in lab["study"]
    found = {
        str(path.relative_to(ROOT)): sorted(set(_imports(path)) & (ENGINES | LAB))
        for path in (ROOT / "deity_informant").rglob("*.py")
    }
    assert {name: names for name, names in found.items() if names} == {}
