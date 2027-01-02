"""The lift imports sibling packages through their public modules and reads no MLIR that a
provider produced. ``lint-imports`` and ``deptry`` check what it may import at all."""

import ast
from importlib.util import find_spec
from pathlib import Path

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
