"""End-to-end emission through the standalone package, using real entry point ABIs."""

import json
import shutil

import pytest
from deity_informant_emitc import emit

import test_cgen as cg
from deity_informant import cgen
from deity_informant.cgen import __main__ as cli
from deity_informant.cgen import harness, planner

pytestmark = [
    cg.pytestmark,
    pytest.mark.skipif(not shutil.which("mlir-opt"), reason="requires stock MLIR on PATH"),
]


def test_states_and_aliases(tmp_path):
    image, labels, loaded = cg.assemble(cg.SHAREDOUT)
    entries, states, name = cg.starts(image, labels, ("init", "play", "poke"), 0, range(2))
    options = cgen.Translation(loaded=loaded, states=states, prologue=name)
    with planner.capture() as checkpoints:
        cgen.translate(image, entries, [cg.W.IO], translation=options)
    expected = {row["state"]: emit(row["module"]) for row in checkpoints[0]}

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
    assert cli.main(args) == 0
    assert json.loads(mapping.read_text())
    assert '#include "entry.h"' in src.read_text()
    with pytest.raises(SystemExit):
        cli.main([*args, "--emitc", "--lines"])
    assert cli.main([*args, "--emitc"]) == 0
    assert "void entry(" in src.with_suffix(".h").read_text()
    lines = src.read_text().splitlines()
    locations = json.loads(mapping.read_text())
    assert locations and all(lines[int(k) - 1].strip() for k in locations)


@pytest.mark.parametrize("split", [False, True])
def test_common_code_with_state_headers(tmp_path, split):
    image, labels, loaded = cg.assemble(cg.SHAREDOUT)
    entries, states, name = cg.starts(image, labels, ("init", "play", "poke"), 0, range(2))
    program, _ = cgen.lift(image, entries, [cg.W.IO], None, loaded, (), states, name)
    code, headers, maps = cgen.render_portable(program, "lift.h", split=split)
    assert set(headers) == {0, 1} and headers[0] != headers[1]
    files = code if split else {None: code}
    assert set(maps) == set(files) - {"lift_state.c"}
    assert "void play(uint8_t);" in "".join(files.values())
    sources = []
    for filename, body in files.items():
        path = tmp_path / (filename or "lift.c")
        path.write_text(body)
        sources.append(path)
    for state, header in headers.items():
        (tmp_path / "lift.h").write_text(header)
        lib = harness.build(sources, tmp_path / f"test{state}.so")
        calls = [("init", state), ("play", 0), ("poke", 0), ("play", 0)]
        assert harness.replay(
            lib,
            image,
            {"init": labels["init"], **{n: p for p, n in entries}},
            calls,
            [cg.W.IO],
            noarg={"init"},
        ) == len(calls)


def test_common_code_keeps_live_status(tmp_path):
    image, labels, loaded = cg.assemble("""
entry:  ADC #1
        STA $c000
        RTS
end:
""")
    program, _ = cgen.lift(image, [(labels["entry"], "entry")], [cg.W.IO], loaded=loaded)
    source, headers, _ = cgen.render_portable(program, "lift.h")
    assert "void entry(uint8_t, uint8_t);" in source
    (tmp_path / "lift.h").write_text(headers[None])
    path = tmp_path / "lift.c"
    path.write_text(source)
    lib = harness.build(path, tmp_path / "lift.so")
    calls = [("entry", a) for a in (0, 127, 255)]
    assert harness.replay(
        lib, image, {"entry": labels["entry"]}, calls, [cg.W.IO], status={"entry"}
    ) == len(calls)


@pytest.mark.parametrize("split", [False, True])
def test_common_code_is_relocatable(tmp_path, split):
    versions = []
    for origin in (0x1000, 0x2345):
        image, labels, loaded = cg.assemble(cg.RELOC, origin)
        program, _ = cgen.lift(image, [(labels["entry"], "entry")], [cg.W.IO], loaded=loaded)
        code, headers, _ = cgen.render_portable(program, "lift.h", split=split)
        versions.append((code, headers[None]))
        (tmp_path / "lift.h").write_text(headers[None])
        files = versions[0][0] if split else {"lift.c": versions[0][0]}
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        lib = harness.build([tmp_path / name for name in files], tmp_path / f"{origin}.so")
        calls = cg.entry_calls([0, 2, 1, 3])
        assert harness.replay(lib, image, {"entry": labels["entry"]}, calls, [cg.W.IO]) == len(
            calls
        )
    assert versions[0][0] == versions[1][0]
    assert versions[0][1] != versions[1][1]


def test_portable_layout(tmp_path):
    image, labels, loaded = cg.assemble("""
entry:  TAX
        LDA field
        STA $c000
        STX field
        RTS
field:  .byte 0
end:
""")
    entries = [(labels["entry"], "entry")]
    unit = cgen.translate_portable(
        image,
        entries,
        [cg.W.IO],
        translation=cgen.Translation(loaded=loaded),
        layout=[(labels["field"], 1, "instrument")],
    )[None]
    assert "instrument" in unit.source
    src = tmp_path / "entry.c"
    src.write_text(unit.source)
    lib = harness.build(src, src.with_suffix(".so"))
    calls = [("entry", a) for a in (0, 127, 255)]
    assert harness.replay(
        lib, image, {"entry": labels["entry"]}, calls, [cg.W.IO], status={"entry"}
    ) == len(calls)


@pytest.mark.parametrize("standalone", [False, True])
def test_iterator_cli_preserves_generic_path(tmp_path, standalone):
    """A driver starting at zero wraps before the exceptional output can run."""
    source = """
init:   LDX #0
        STX position
        RTS
step:   LDX position
        CPX #4
        BCC output
        STX $C011
output: STX $C010
        INX
        CPX #4
        BNE keep
        LDX #0
keep:   STX position
        RTS
position: .byte 0
end:
"""
    image, labels, (org, end) = cg.assemble(source)
    _, states, name = cg.starts(image, labels, ("init", "step"), 0)
    binary = tmp_path / "step.bin"
    binary.write_bytes(image[org:end])
    state = cli.write_states(states, tmp_path)[0]
    args = [
        str(binary),
        "--org",
        str(org),
        "--entry",
        f"{labels['step']}:step",
        "--state",
        str(state),
        "--prologue",
        name,
        "--volatile",
        "0xc000-0xc100",
    ]
    if standalone:
        args.append("--standalone")
    for iterator in (False, True):
        path = tmp_path / ("periodic.c" if iterator else "generic.c")
        flags = ["--playroutine-iterator"] if iterator else []
        assert cli.main([*args, *flags, "-o", str(path)]) == 0
        code = path.read_text()
        assert f"io_write({0xC010}u," in code
        assert (f"io_write({0xC011}u," in code) == (not iterator)
        lib = harness.build(path, path.with_suffix(".so"))
        calls = [("init", 0)] + [("step", 0)] * 9
        assert harness.replay(
            lib,
            image,
            {key: labels[key] for key in (name, "step")},
            calls,
            [cg.W.IO],
            noarg={name},
            status={"step"} if standalone else set(),
        ) == len(calls)
