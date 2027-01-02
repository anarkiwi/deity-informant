"""The lift imports neither the pass-schedule experiments nor their search engine, names every
family package it imports, and reads no MLIR that a provider produced."""

import ast
from importlib.util import find_spec
from itertools import chain
from pathlib import Path
import tomllib

from packaging.requirements import Requirement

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


def _package():
    """The package's sources as imported, by path from the directory that holds the package."""
    (root,) = map(Path, find_spec("deity_informant").submodule_search_locations)
    return {str(path.relative_to(root.parent)): path for path in root.rglob("*.py")}


def test_lift_does_not_import_experiments():
    """Only the experiments under tools/lab reach the search engine."""
    lab = {path.stem: set(_imports(path)) for path in (ROOT / "tools/lab").glob("*.py")}
    assert "stoneburner_mlir" in lab["schedule"] and "deity_informant" in lab["study"]
    found = {
        name: sorted(set(_imports(path)) & (ENGINES | LAB)) for name, path in _package().items()
    }
    assert {name: names for name, names in found.items() if names} == {}


def _declared():
    """The distributions that the project's dependencies and extras name, as module names."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    named = [*project["dependencies"], *chain(*project["optional-dependencies"].values())]
    return {Requirement(item).name.replace("-", "_") for item in named}


def test_family_imports_are_declared():
    """The package imports a provider or library of the family only as a dependency or extra."""
    declared = _declared()
    assert "deity_informant_6502" in declared and "deity_informant_zcode" not in declared
    found = {
        name: sorted(
            module
            for module in set(_imports(path))
            if module.startswith("deity_informant_") and module not in declared
        )
        for name, path in _package().items()
    }
    assert {name: names for name, names in found.items() if names} == {}


def _providers():
    """The installed provider packages that the provider requirements pin."""
    lines = (ROOT / "docker/provider-requirements.txt").read_text(encoding="utf-8").split()
    names = [Requirement(line).name.replace("-", "_") for line in lines]
    names = [name for name in names if name.startswith("deity_informant_")]
    return {name: find_spec(name) for name in ["deity_informant_6502", *names]}


def test_no_provider_mlir_is_read():
    """MLIR is parsed only in cgen, which lowers this package's own lift, no module names an
    MLIR file, and no provider can produce MLIR or lift."""
    sources = _package()
    readers = {name for name, path in sources.items() if "llvm_irbridge" in set(_imports(path))}
    assert readers and all(name.startswith("deity_informant/cgen/") for name in readers)
    named = {
        name
        for name, path in sources.items()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and str(node.value).endswith(".mlir")
    }
    assert named == set()
    providers = {name: spec for name, spec in _providers().items() if spec is not None}
    assert {"deity_informant_6502"} <= providers.keys()
    forbidden = {"llvm_irbridge", "deity_informant_emitc", "deity_informant"}
    for name, spec in providers.items():
        for root in spec.submodule_search_locations:
            for path in Path(root).rglob("*.py"):
                assert not set(_imports(path)) & forbidden, (name, path.name)
