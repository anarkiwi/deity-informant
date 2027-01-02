"""The lift imports sibling packages through their public modules and reads no MLIR that a
provider produced. ``lint-imports`` and ``deptry`` check what it may import at all."""

import ast
from collections import Counter
from importlib.util import find_spec
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
FAMILY = ("deity_informant_", "llvm_irbridge")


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


def _private(path):
    """The family's modules and names the source at ``path`` imports that an underscore hides."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            parts = name.split(".")
            if parts[0].startswith(FAMILY) and any(
                part.startswith("_") and not part.endswith("__") for part in parts
            ):
                yield name


def test_family_is_imported_through_public_modules(tmp_path):
    """The package reaches no module or name that a sibling package keeps private."""
    source = tmp_path / "source.py"
    source.write_text(
        "from . import _own\n"
        "import _ctypes, llvm_irbridge._reader, deity_informant._native\n"
        "from deity_informant_6502._execution import step\n"
        "from deity_informant_ir import __version__, _allocate, layout\n",
        encoding="utf-8",
    )
    assert list(_private(source)) == [
        "llvm_irbridge._reader",
        "deity_informant_6502._execution.step",
        "deity_informant_ir._allocate",
    ]
    found = {name: sorted(_private(path)) for name, path in _package().items()}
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


def _private_access(text):
    nodes = list(ast.walk(ast.parse(text)))
    modules = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("deity_informant."):
                    modules.add(alias.asname or alias.name.split(".")[0])
        if isinstance(node, ast.ImportFrom) and (
            node.level or (node.module or "").split(".")[0] == "deity_informant"
        ):
            for alias in node.names:
                if alias.name.startswith("_") and alias.name != "_native":
                    yield alias.name
                modules.add(alias.asname or alias.name)
    for node in nodes:
        if (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and not node.attr.endswith("__")
        ):
            root = node.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in modules:
                yield ast.unparse(node)


def test_public_module_access():
    assert list(_private_access("from . import foo as f\nf._hidden()")) == ["f._hidden"]
    assert list(_private_access("from .foo import _hidden")) == ["_hidden"]
    for path in _package().values():
        assert not list(_private_access(path.read_text())), path


METHODS = {
    "startswith",
    "endswith",
    "removeprefix",
    "removesuffix",
    "partition",
    "rpartition",
    "split",
    "rsplit",
}


def _sites(text):
    for node in ast.walk(ast.parse(text)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in METHODS
        ):
            yield (
                ast.unparse(node)
                if not isinstance(node.func.value, ast.Constant)
                else f"literal.{node.func.attr}()"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "re":
            yield ast.unparse(node)
        elif isinstance(node, ast.Import) and any(a.name == "re" for a in node.names):
            yield ast.unparse(node)


def _check_inventory(actual):
    inventory = (ROOT / "tests/name_sites.txt").read_text().splitlines()
    expected = Counter()
    for line in inventory:
        if line.startswith("# "):
            path, reason = line[2:].split(" — ")
            assert reason
        else:
            expected[path, line] += 1
    assert actual == expected


def test_name_inventory():
    actual = Counter(
        (name, site) for name, p in _package().items() for site in _sites(p.read_text())
    )
    _check_inventory(actual)
    for source in ('name.startswith("new_")', "import re", "from re import search"):
        added = Counter(("extra.py", site) for site in _sites(source))
        with pytest.raises(AssertionError):
            _check_inventory(actual + added)
    actual.pop(next(iter(actual)))
    with pytest.raises(AssertionError):
        _check_inventory(actual)
