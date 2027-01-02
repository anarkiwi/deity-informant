"""The distribution table lists direct runtime dependencies within the family."""

import tomllib
from importlib.metadata import distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
FAMILY = ("deity-informant", "dezorkify", "llvm-irbridge", "retrochipmap")


def _dependency(req):
    name = canonicalize_name(req.name)
    extras = ",".join(sorted(req.extras))
    return f"{name}[{extras}]" if extras else name


def _requirements(name, project):
    if name == project["name"]:
        groups = {"": project["dependencies"], **project["optional-dependencies"]}
        for extra, entries in groups.items():
            if extra != "dev":
                for entry in entries:
                    yield extra, Requirement(entry)
        return
    package = distribution(name)
    extras = set(package.metadata.get_all("Provides-Extra", [])) - {"dev"}
    for req in map(Requirement, package.requires or []):
        if not req.marker or req.marker.evaluate({"extra": ""}):
            yield "", req
        else:
            for extra in extras:
                if req.marker.evaluate({"extra": extra}):
                    yield extra, req


def test_distribution_table():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    document = (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    section = document.split("## Distribution boundaries\n")[1].split("\n## ")[0]
    rows = {}
    for line in section.splitlines():
        if line.startswith("| `"):
            _, names, dependencies, owns, forbidden, _ = line.split("|")
            assert owns.strip() and forbidden.strip()
            for name in names.strip().replace("`", "").split(", "):
                assert name not in rows
                rows[name] = set(dependencies.replace("`", "").split())
    providers = (ROOT / "docker/provider-requirements.txt").read_text(encoding="utf-8")
    tests = providers.splitlines() + project["optional-dependencies"]["dev"]
    required = {project["name"]} | {
        req.name for req in map(Requirement, tests) if req.name.startswith(FAMILY)
    }
    assert required <= rows.keys()
    for name, documented in rows.items():
        actual = set()
        for extra, req in _requirements(name, project):
            target = canonicalize_name(req.name)
            if target.startswith(FAMILY) and target != name:
                assert target in rows, (name, target)
                actual.add((extra + ":" if extra else "") + _dependency(req))
        assert documented == actual, name
