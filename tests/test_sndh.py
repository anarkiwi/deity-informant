"""SNDH music lifted to C and held to an independent 68000 over each tune's length."""

from importlib import import_module
import shutil

import pytest
from retrochipmap import machine

from deity_informant import sndh

needs_mlir = pytest.mark.skipif(not shutil.which("mlir-opt"), reason="needs LLVM 22's mlir-opt")
RTS = "4e75"
SELECT, DATA = 0xFF8800, 0xFF8802


def tool():
    pytest.importorskip("deity_informant_68000")
    pytest.importorskip("machine68k")
    return import_module("sndh_lift")


def container(play=RTS, *, init=RTS, tags=b"TITLTune\0TC50\0"):
    """A file whose init and play are machine code in hex."""
    init, play = bytes.fromhex(init), bytes.fromhex(play)
    header = b"SNDH" + tags
    header += bytes(len(header) & 1) + b"HDNS"
    start = 12 + len(header)
    end = start + len(init) + len(play)
    targets = start, end, start + len(init)
    entries = b"".join(
        b"\x60\x00" + (target - 4 * at - 2).to_bytes(2, "big") for at, target in enumerate(targets)
    )
    return entries + header + init + play + bytes.fromhex(RTS)


def test_parse():
    tags = b"TITLA Tune\0COMMSomeone\0RIPPx\0CONVy\0YEAR1990\0##02#!02"
    tags += b"#!SN" + bytes(4) + b"TC200\0FLAG~y\0\0"
    tags += bytes(len(tags) & 1) + b"FRMS" + (7).to_bytes(4, "big") + bytes(4)
    data = container(tags=tags)
    song = sndh.parse(data)
    assert (song.title, song.composer, song.rate, song.default) == ("A Tune", "Someone", 200, 2)
    assert (song.lengths, song.flags, song.data) == ((7, 0), "y", data)


def test_parse_defaults():
    song = sndh.parse(container(tags=b"!V60\0"))
    assert (song.title, song.rate, song.default, song.lengths) == ("", 60, 1, (0,))
    assert song.flags is None
    seconds = sndh.parse(container(tags=b"##02TC50\0\0TIME\0\x03\0\x00"))
    assert seconds.lengths == (150, 0)


@pytest.mark.parametrize(
    "data,message",
    [
        (b"ICE!" + bytes(40), "packed"),
        (bytes(40), "not an SNDH"),
        (bytes(12) + b"SNDHTITLTune\0", "no end"),
        (bytes(12) + b"SNDH##99FRMS" + bytes(8), "outside"),
    ],
)
def test_parse_rejects(data, message):
    with pytest.raises(ValueError, match=message):
        sndh.parse(data)


@pytest.mark.parametrize(
    "code,ports",
    [
        # MOVE.B #7,$FF8800; MOVE.B #$38,$FF8802; MOVE.B $FF8800,D0
        (
            "13fc000700ff8800 13fc003800ff8802 103900ff8800",
            [("out", SELECT, 7), ("out", DATA, 0x38), ("in", SELECT, 0x38)],
        ),
        # CLR.B $FF8802 reads the byte it clears.
        ("423900ff8802", [("in", DATA, 0), ("out", DATA, 0)]),
        # ST $FF8802
        ("50f900ff8802", [("in", DATA, 0), ("out", DATA, 0xFF)]),
        # MOVE.L #$07003800,$FF8800 writes the high word first.
        (
            "23fc0700380000ff8800",
            [("out", SELECT, 7), ("out", 0xFF8801, 0), ("out", DATA, 0x38), ("out", 0xFF8803, 0)],
        ),
        # LEA $FF8804,A0; MOVE.L #$07003800,-(A0) writes the low word first.
        (
            "41f900ff8804 213c07003800",
            [("out", DATA, 0x38), ("out", 0xFF8803, 0), ("out", SELECT, 7), ("out", 0xFF8801, 0)],
        ),
        # LEA $FF8800,A0; CLR.L (A0) does too. No register is selected when it reads.
        (
            "41f900ff8800 4290",
            [("in", SELECT + n, value) for n, value in enumerate((0xFF, 0, 0, 0))]
            + [("out", at, 0) for at in (DATA, 0xFF8803, SELECT, 0xFF8801)],
        ),
        # LEA $FF8800,A0; MOVEQ #1,D0; MOVEM.L D0,(A0) writes the high word first.
        (
            "41f900ff8800 7001 48d00001",
            [("out", SELECT + n, value) for n, value in enumerate((0, 0, 0, 1))],
        ),
    ],
)
def test_access_order(code, ports):
    """The emulator's host and the provider agree on each access to a device."""
    lifter = tool()
    song = sndh.parse(container(code + RTS))
    state = lifter.start(song, 1)
    calls = list(lifter.reference(state, 2))
    assert list(calls[1].ports) == ports
    assert [call.fresh for call in calls] == [True, True, False]
    replay = import_module("flat_lift").replay
    replay(lifter.program(state).run, state, calls, enter=lifter.enter, discover=True)


@needs_mlir
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "name", ["chips-challenge", "toki", "darkman", "dckolors", "indiana-jones"]
)
def test_tune(fixture_cache, name):
    """Every play call leaves the emulator's RAM, registers and ordered device accesses."""
    lifter = tool()
    song = sndh.parse(fixture_cache(name).read_bytes())
    count = song.lengths[song.default - 1]
    _, calls = lifter.lift(song, song.default, count, progress=False)
    assert len(calls) == count + 1 > 1000
    writes = {(at, value) for call in calls for way, at, value in call.ports if way == "out"}
    # Every register of the three voices but the noise period, which not every tune uses.
    assert {(SELECT, register) for register in range(11) if register != 6} <= writes
    assert len({value for at, value in writes if at == DATA}) > 16
    events, state = [], lifter.start(song, song.default)
    import_module("flat_lift").replay(
        lifter.program(state).run,
        state,
        calls[:3],
        enter=lifter.enter,
        discover=True,
        observe=machine("atarist").observe(events.append),
    )
    assert {"YM_SELECT", "YM_MIXER", "YM_A_VOLUME"} <= {event.name for event in events}


@needs_mlir
def test_command(tmp_path, capsys):
    """ADDQ.B #1,D0 / MOVE.B D0,$FF8802 / RTS writes an increasing value each call."""
    lifter = tool()
    path, out = tmp_path / "tune.sndh", tmp_path / "tune.c"
    path.write_bytes(container("5200 13c000ff8802" + RTS))
    lifter.main([str(path), "--calls", "3", "-o", str(out)])
    assert "Tune: 6 instructions, 3 calls, 3 device writes" in capsys.readouterr().out
    assert "di_run" in out.read_text() and out.with_suffix(".ram").stat().st_size == 65536
    for extra in ([], ["--tune", "2"]):
        with pytest.raises(SystemExit):
            lifter.main([str(path), *extra])


@pytest.mark.parametrize(
    "code,message",
    [
        ("60fe", "does not return"),  # BRA to itself
        ("4e41", "takes an exception"),  # TRAP #1, an operating system call
        ("13fc000000200000", "neither RAM nor a device"),  # MOVE.B #0,$200000
        # Timer A on, unmasked and counting.
        ("13fc002000fffa07 13fc002000fffa13 13fc000100fffa19", "timer A"),
    ],
)
def test_refusals(monkeypatch, code, message):
    lifter = tool()
    monkeypatch.setattr(lifter, "CYCLES", 10_000)
    state = lifter.start(sndh.parse(container(code + RTS)), 1)
    with pytest.raises(ValueError, match=message):
        list(lifter.reference(state, 1))
