"""Cross-language family dependency checks."""

from io import StringIO

import pytest

import manifests


def test_family_versions():
    deps = ["deity_informant_analysis[nmos]>=0.2.1,<0.3"]

    def crate(version, tag):
        return {
            "name": "deity-informant-analysis",
            "version": version,
            "source": f"git+https://github.com/anarkiwi/deity-informant-analysis?tag={tag}#abcd",
        }

    current = crate("0.2.1", "v0.2.1")
    assert not list(manifests.family_errors([current], deps))
    for bad in ("0.2.0", "0.3.0"):
        assert "outside" in next(manifests.family_errors([crate(bad, "v" + bad)], deps))
    assert "tag" in next(manifests.family_errors([crate("0.2.1", "v0.2.0")], deps))
    locked = [current, crate("0.2.2", "v0.2.2")]
    assert "duplicate" in next(manifests.family_errors(locked, deps))


def test_manifest_check(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/dependabot.yml").write_text(
        "updates:\n  - package-ecosystem: cargo\n    directory: /\n", encoding="utf-8"
    )
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nmembers=["crates/*"]\n[workspace.package]\nversion="1"\n',
        encoding="utf-8",
    )
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname="deity-informant-ir"\nversion="0.1.0"\n'
        'source="git+https://example.org/ir?tag=v0.1.0#abcd"\n',
        encoding="utf-8",
    )
    (tmp_path / "crates/lib").mkdir(parents=True)
    (tmp_path / "crates/lib/Cargo.toml").touch()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion="2"\ndependencies=["deity-informant-ir==0.1.4"]\n',
        encoding="utf-8",
    )
    paths = "Cargo.toml\ncrates/lib/Cargo.toml\npyproject.toml\nREADME.md\n"
    monkeypatch.setattr("sys.stdin", StringIO(paths))
    with pytest.raises(SystemExit) as error:
        manifests.main()
    message = str(error.value)
    assert "outside" in message
    assert "pins a family package" in message
    assert "versions differ" in message
    assert "pyproject.toml: no Dependabot" in message
    assert "crates/lib" not in message
