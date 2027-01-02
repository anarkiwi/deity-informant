"""Packaging checks, worker memory reports and test image provisioning."""

import sys
from pathlib import Path

import pytest

import bare_imports
import check_install
import heapwatch
import testimages


def test_bare_package(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text(
        '[project]\nname="demo"\n[project.optional-dependencies]\nplots=[]\n'
        '[tool.boundaries.extras]\nplots=["demo.plot"]\n',
        encoding="utf-8",
    )
    files = [
        Path("demo/__init__.py"),
        Path("demo/native.abi3.so"),
        Path("demo/plot/__init__.py"),
        Path("demo/metadata.txt"),
    ]
    monkeypatch.setattr(bare_imports, "files", lambda name: files)
    available = {"demo", "demo.native"}

    def load(name):
        if name not in available:
            raise ImportError(name)

    monkeypatch.setattr(bare_imports, "import_module", load)
    with pytest.raises(SystemExit) as result:
        bare_imports.main()
    assert result.value.code is None
    assert capsys.readouterr().out.splitlines() == ["demo", "demo.native"]
    available.remove("demo.native")
    available.add("demo.plot")
    with pytest.raises(SystemExit) as result:
        bare_imports.main()
    assert str(result.value).splitlines() == [
        "demo.native needs an extra",
        "demo.plot imports without an extra",
    ]


def test_installation_contract(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["check_install", "wheel"])
    monkeypatch.setattr(check_install, "find_spec", lambda name: None)
    check_install.main()
    monkeypatch.setattr(sys, "argv", ["check_install", "sdist"])
    with pytest.raises(SystemExit, match="Unexpected native extension status"):
        check_install.main()
    monkeypatch.setattr(
        check_install, "find_spec", lambda name: name if name == "awhbitahl" else None
    )
    with pytest.raises(SystemExit, match="Legacy providers installed.*awhbitahl"):
        check_install.main()


def test_heap_growth_by_worker(tmp_path, monkeypatch, capsys):
    assert all(value > 0 for value in heapwatch.status())
    monkeypatch.setenv("HEAPWATCH", str(tmp_path))
    samples = iter([5, 8, 7, 40, 42])
    monkeypatch.setattr(heapwatch, "status", lambda: (next(samples) << 20, 0))
    for worker, tests in (("gw0", ["a", "b[1]", "c"]), ("gw1", ["a", "b[2]"])):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
        for test in tests:
            heapwatch.pytest_runtest_logfinish(test, None)
    heapwatch.main([str(tmp_path), "--top", "1"])
    assert capsys.readouterr().out.strip().splitlines() == [
        "5.0 MiB  b",
        "peak gw1: 42.0 MiB",
        "peak gw0: 8.0 MiB",
    ]


def test_provision_images(monkeypatch):
    calls = []
    monkeypatch.setattr(testimages.mlir, "runner", lambda **kw: calls.append(kw))
    monkeypatch.setattr(testimages.subprocess, "run", lambda cmd, check: calls.append((cmd, check)))
    testimages.main()
    assert calls == [
        {"build": True, "local": False},
        (["docker", "pull", "-q", testimages.cslice.IMAGE], True),
        (["docker", "pull", "-q", testimages.MOS], True),
    ]
