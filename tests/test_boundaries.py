"""The lift imports neither the pass-schedule experiments nor their search engine."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENTS = {
    f"deity_informant.cgen.{name}" for name in ("experiment", "dataset", "schedule", "study")
}
ENGINES = {"stoneburner", "stoneburner_mlir"}


def _name(path):
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(path):
    """The absolute names of the modules the source at ``path`` imports, at any depth."""
    package = path.relative_to(ROOT).parts[:-1]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = [*package[: len(package) - node.level + 1]] if node.level else []
            base += node.module.split(".") if node.module else []
            yield ".".join(base)
            yield from (".".join([*base, alias.name]) for alias in node.names)


def test_lift_does_not_import_experiments():
    sources = {
        _name(path): set(_imports(path)) for path in (ROOT / "deity_informant").rglob("*.py")
    }
    assert EXPERIMENTS <= sources.keys()
    assert "stoneburner_mlir" in sources["deity_informant.cgen.schedule"]
    assert "deity_informant.cgen.mlir" in sources["deity_informant.cgen.experiment"]
    assert "deity_informant.smc.exercise" in sources["deity_informant.cgen.study"]
    forbidden = {
        name: sorted(
            found for found in imports if found in EXPERIMENTS or found.partition(".")[0] in ENGINES
        )
        for name, imports in sources.items()
        if name not in EXPERIMENTS
    }
    assert {name: found for name, found in forbidden.items() if found} == {}
