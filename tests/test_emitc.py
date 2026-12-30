"""End-to-end emission through the standalone package, using real entry point ABIs."""

import json
import shutil

import pytest
from deity_informant_emitc import emit

import test_cgen as cg
from deity_informant import cgen
from deity_informant.cgen import __main__ as cli
from deity_informant.cgen import harness, planner, printer, rendering

pytestmark = [
    cg.pytestmark,
    pytest.mark.skipif(not shutil.which("mlir-opt"), reason="requires stock MLIR on PATH"),
]


def test_states_and_aliases(tmp_path, monkeypatch):
    image, labels, loaded = cg.assemble(cg.SHAREDOUT)
    entries, states, name = cg.starts(image, labels, ("init", "play", "poke"), 0, range(2))
    options = cgen.Translation(loaded=loaded, states=states, prologue=name)
    with planner.capture(boundary=True) as checkpoints:
        cgen.translate(image, entries, [cg.W.IO], translation=options)
    expected = {row["state"]: emit(row["module"]) for row in checkpoints[0]["boundary"]["portable"]}

    def unexpected(*_args, **_kwargs):
        pytest.fail("portable emission entered the production C printer")

    monkeypatch.setattr(printer.Module, "partition", unexpected)
    monkeypatch.setattr(rendering, "_text", unexpected)
    modules = cgen.translate_portable(image, entries, [cg.W.IO], translation=options)
    assert modules == expected and set(modules) == {0, 1}
    for label, unit in modules.items():
        src = tmp_path / f"state{label}.c"
        src.write_text(unit.source)
        lib = harness.build(src, src.with_suffix(".so"))
        calls = [("init", label), ("play", 0), ("poke", 0), ("play", 0)]
        assert harness.replay(
            lib,
            image,
            {"init": labels["init"], **{n: p for p, n in entries}},
            calls,
            [cg.W.IO],
            noarg={"init"},
            status={"play", "poke"},
        ) == len(calls)
        assert "void init(void);" in unit.header
        assert any("0x" in loc for row in unit.source_map.values() for loc in row)


def test_entry_without_init(tmp_path):
    image, labels, loaded = cg.assemble("""
entry:  STA $c000
        RTS
end:
""")
    entries = [(labels["entry"], "entry")]
    result = cgen.translate_portable(
        image, entries, [cg.W.IO], translation=cgen.Translation(loaded=loaded)
    )
    assert list(result) == [None]
    src = tmp_path / "entry.c"
    src.write_text(result[None].source)
    lib = harness.build(src, src.with_suffix(".so"))
    calls = [("entry", a) for a in (0, 127, 255)]
    assert (
        harness.replay(lib, image, {"entry": labels["entry"]}, calls, [cg.W.IO], status={"entry"})
        == 3
    )


def test_emitc_files(tmp_path):
    image, labels, (org, end) = cg.assemble("""
entry:  STA $c000
        RTS
end:
""")
    raw, src, mapping = (tmp_path / name for name in ("entry.bin", "entry.c", "map.json"))
    raw.write_bytes(image[org:end])
    args = [
        str(raw),
        "--org",
        str(org),
        "--entry",
        f"{labels['entry']}:entry",
        "--volatile",
        "0xc000-0xc001",
        "-o",
        str(src),
        "--source-map",
        str(mapping),
    ]
    with pytest.raises(SystemExit):
        cli.main(args)
    with pytest.raises(SystemExit):
        cli.main([*args, "--emitc", "--lines"])
    assert cli.main([*args, "--emitc"]) == 0
    assert "void entry(" in src.with_suffix(".h").read_text()
    lines = src.read_text().splitlines()
    locations = json.loads(mapping.read_text())
    assert locations and all(lines[int(k) - 1].strip() for k in locations)
