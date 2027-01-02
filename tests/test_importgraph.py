import importgraph


def test_deferred_cycle(tmp_path, capsys):
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "__init__.py").write_text("from . import sub\n")
    (root / "sub.py").write_text("import sys\ndef f():\n    import pkg\n")
    importgraph.main([str(root)])
    assert "through deferred imports" in capsys.readouterr().out
    importgraph.main([str(root), "--mermaid"])
    assert "pkg_sub -.-> pkg" in capsys.readouterr().out
    importgraph.main([str(root), "--external", "--group", "1"])
    assert "sys\t1 imports\t1 modules" in capsys.readouterr().out
