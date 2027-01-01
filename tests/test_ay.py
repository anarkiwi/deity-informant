"""AY/EMUL music lifted to C and held to an independent emulator over each song's length."""

from importlib import import_module
import shutil
import struct

import deity_informant_ir as ir
import pytest

from deity_informant import ay
from deity_informant.portable import Program, Unlifted
from deity_informant.portable_replay import compiled
from deity_informant.profiles import builtin

needs_mlir = pytest.mark.skipif(not shutil.which("mlir-opt"), reason="needs LLVM 22's mlir-opt")
SELECT, DATA = 0xFFFD, 0xBFFD


def tool():
    pytest.importorskip("deity_informant_z80")
    pytest.importorskip("z80")
    return import_module("ay_lift")


def flat_lift():
    return import_module("flat_lift")


def container(code, *, origin=0x8000, init=0x8000, play=0x8000, length=3, pointer=None):
    """A one-song file: header, song table, song data, points, block table, strings, code."""
    table, data, points, blocks, text = 20, 24, 38, 44, 52

    def relative(at, target):
        return struct.pack(">h", target - at)

    song = bytes(4) + struct.pack(">HHH", length, 0, 0x1234)
    song += relative(data + 10, points) + relative(data + 12, blocks)
    body = b"ZXAYEMUL" + bytes(10) + relative(18, table)
    body += relative(table, text) + relative(table + 2, data) + song
    body += struct.pack(">HHH", 0xF000, init, play)
    body += struct.pack(">HH", origin, len(code))
    body += relative(blocks + 4, text + 5) if pointer is None else struct.pack(">h", pointer)
    return body + bytes(2) + b"Tune\0" + code


def test_parse():
    (song,) = ay.parse(container(b"\xc9\x2a", init=0))
    assert (song.name, song.length, song.register) == ("Tune", 3, 0x1234)
    assert (song.stack, song.init, song.play) == (0xF000, 0x8000, 0x8000)
    memory = song.image()
    assert len(memory) == 65536 and memory[0x8000:0x8003] == b"\xc9\x2a\0"
    assert memory[0x37:0x3B] == b"\xc9\xfb\xc9\xc9" and memory[0xFF:0x101] == b"\xc9\xff"
    (song,) = ay.parse(container(b"\x01\x02\x03", origin=0xFFFE))
    assert song.blocks == ((0xFFFE, b"\x01\x02"),) and len(song.image()) == 65536


@pytest.mark.parametrize(
    "data,message",
    [
        (b"PSID" + bytes(40), "not an AY"),
        (container(b"\xc9")[:30], "outside|truncated"),
        (container(b"\xc9", pointer=-9999), "outside"),
        (container(b"\xc9", origin=0), "without code"),
    ],
)
def test_parse_rejects(data, message):
    with pytest.raises(ValueError, match=message):
        ay.parse(data)


def test_register_names():
    profile, events = builtin("spectrum128"), []
    observe = profile.observe(events.append)
    write = ir.Access(0, 0, "write", "port", 1, ir.Value("r", 2, 2, ()))
    for port, value in ((DATA, 1), (SELECT, 7), (DATA, 56), (DATA, 57), (SELECT, 254), (DATA, 2)):
        observe(None, write, port, value)
    assert [(e.name, e.value) for e in events if e.address == DATA] == [
        ("AY_DATA", 1),
        ("AY_MIXER", 56),
        ("AY_MIXER", 57),
        ("AY_DATA", 2),
    ]
    others = [profile.resolve("port", port, "write").name for port in (0xFE, 0x7FFD)]
    assert others == ["ULA_BORDER_MIC_SPEAKER", "MEMORY_BANK"]


@needs_mlir
@pytest.mark.parametrize(
    "code,at,width",
    [
        ("3e 00 32 00 90 c9", 1, 1),  # LD A,n
        ("21 00 91 22 00 90 c9", 1, 2),  # LD HL,nn
        ("2a 00 91 22 00 90 c9", 1, 2),  # LD HL,(nn) reads nn and nn+1
        ("21 34 12 22 04 80 c9", 4, 2),  # LD (nn),HL over its own operand for nn = $8004
    ],
)
def test_patched_operand(code, at, width):
    """Two values of a patched operand prove the field. C then reads any value from RAM."""
    lifter = tool()
    (song,) = ay.parse(container(bytes.fromhex(code)))
    state = lifter.enter(lifter.start(song))

    def patched(value):
        memory = bytearray(state.memory)
        memory[0x9100:0x9200] = bytes(range(256))
        memory[song.init + at : song.init + at + width] = value.to_bytes(width, "little")
        return bytes(memory), state.registers, song.init, lifter.STOP

    program = Program(lifter.Z80, register_bytes=len(state.registers), fetch_bytes=4)
    with compiled_after(program, patched(0x10 if width == 1 else 0x9110)) as runner:
        with pytest.raises(Unlifted):
            runner.run(*patched(0x77 if width == 1 else 0x8004), limit=9)
    unseen = patched(0x77 if width == 1 else 0x8004)
    with compiled_after(program, patched(0x20 if width == 1 else 0x9120)) as runner:
        with pytest.raises(Unlifted):
            program.run(*unseen, limit=9)
        got = runner.run(*unseen, limit=9)
    assert got == program.run(*unseen, limit=9, discover=True)


def compiled_after(program, args):
    program.run(*args, limit=9, discover=True)
    return compiled(program)


@needs_mlir
@pytest.mark.timeout(120)
@pytest.mark.parametrize("name", ["shadow-dancer", "typhoon", "silkworm", "autumn-rain", "real-2"])
def test_song(fixture_cache, name):
    """Every play call leaves the emulator's RAM, registers and ordered port accesses."""
    lifter = tool()
    song = ay.parse(fixture_cache(name).read_bytes())[0]
    program, calls = lifter.lift(song, song.length, progress=False)
    assert len(calls) == song.length + 1 > 1000
    events = []
    observe = builtin("spectrum128").observe(events.append)
    state = lifter.start(song)
    flat_lift().replay(program.run, state, calls[:3], enter=lifter.enter, observe=observe)
    names = {e.name for e in events if e.space == "port"}
    assert {"AY_SELECT", "AY_MIXER", "AY_A_VOLUME", "AY_C_PERIOD_LO"} <= names
    assert all(name.startswith("AY_") for name in names)


@needs_mlir
def test_command(tmp_path, capsys):
    """LD BC,port / OUT (C),A / INC A / RET writes an increasing value each call."""
    lifter = tool()
    path, out = tmp_path / "tune.ay", tmp_path / "tune.c"
    path.write_bytes(container(bytes.fromhex("01 fd bf ed 79 3c c9")))
    lifter.main([str(path), "-o", str(out)])
    assert "Tune: 4 instructions, 3 calls, 4 port writes" in capsys.readouterr().out
    assert "di_run" in out.read_text() and out.with_suffix(".ram").stat().st_size == 65536
    path.write_bytes(container(b"\xc9", length=0))
    for extra in ([], ["--song", "1"]):
        with pytest.raises(SystemExit):
            lifter.main([str(path), *extra])


def test_refusals():
    lifter = tool()
    for code, options, message in (
        (b"\xc9", {"play": 0}, "no play routine"),
        (b"\x18\xfe", {}, "does not return"),
        (b"\xfb\x76", {}, "does not return"),
    ):
        (song,) = ay.parse(container(code, **options))
        with pytest.raises(ValueError, match=message):
            lifter.lift(song, 1, progress=False)
    (song,) = ay.parse(container(b"\x3c\xc9"))
    call = next(lifter.reference(song, 0))
    wrong = call._replace(after=lifter.start(song))
    program = Program(lifter.Z80, register_bytes=len(call.after.registers), fetch_bytes=4)
    with pytest.raises(AssertionError, match="differs"):
        flat_lift().replay(program.run, wrong.after, [wrong], enter=lifter.enter, discover=True)
