"""Vectrex cartridges lifted to C with the system ROM and held to an independent emulator."""

import ctypes as ct
from importlib import import_module
from itertools import chain
import shutil

import pytest

from deity_informant.profiles import builtin

needs_mlir = pytest.mark.skipif(not shutil.which("mlir-opt"), reason="needs LLVM 22's mlir-opt")
VECX = ("e6809.c", "e6809.h", "osint.h", "vecx.c", "vecx.h", "vecx_psg.c", "vecx_psg.h")
FRAMES = 600
#: The sound chip register that reads the buttons, which the emulator drives.
BUTTONS = 14


def tool():
    pytest.importorskip("deity_informant_6809")
    return import_module("vectrex_lift")


@pytest.fixture(name="vecx")
def vecx_sources(fixture_cache, tmp_path):
    """The emulator's sources, under the names they include each other by."""
    directory = tmp_path / "vecx"
    directory.mkdir()
    for name in VECX:
        key = name.replace(".", "-").replace("_", "-")
        shutil.copy(fixture_cache(key), directory / name)
    return directory


@pytest.fixture(name="system")
def system_rom(fixture_cache):
    return fixture_cache("vectrex-system")


def test_profile():
    memory = builtin("vectrex").spaces["memory"]
    assert memory.volatile == ((0xD000, 0xE000),)
    assert memory.resolve(0xD00D, "read").name == "VIA_INTERRUPT_FLAGS"
    assert memory.resolve(0xD7F1, "write").name == "VIA_PORT_A"
    assert memory.region(0xC880) == ("RAM", 0x80)


def test_sound_writes():
    """Port B strobes BC1 and BDIR to select a register and BDIR alone to write it."""
    lifter = tool()
    select = [("out", 0xD001, 7), ("out", 0xD000, 0x19), ("out", 0xD000, 0x01)]
    write = [("out", 0xD001, 0x38), ("out", 0xD000, 0x11), ("out", 0xD000, 0x01)]
    other = [("in", 0xD00D, 0x20), ("out", 0xD004, 9), ("out", 0xD000, 0x09)]
    assert list(lifter.psg(other + select + other + write + write)) == [(7, 0x38)] * 2


@needs_mlir
@pytest.mark.timeout(120)
@pytest.mark.parametrize("name", ("spike", "berzerk", "rip-off", "scramble"))
def test_cartridge(fixture_cache, vecx, system, name):
    """Each frame leaves vecx's RAM, registers and ordered VIA accesses, and its sound chip."""
    lifter = tool()
    roms = system.read_bytes(), fixture_cache(name).read_bytes()
    with lifter.machine(vecx, *roms) as lib:
        _, _, calls = lifter.lift(lib, lifter.image(*roms), FRAMES, progress=False)
        chip = (ct.c_uint8 * 16)()
        lib.host_psg(chip)
    assert len(calls) == 2 * FRAMES + 1
    writes = list(lifter.psg(chain.from_iterable(call.ports for call in calls)))
    last = {register: value for register, value in writes if register != BUTTONS}
    assert len(last) == 14 and {register: chip[register] for register in last} == last
    assert len({value for register, value in writes if register in (0, 2, 4)}) > 8


@needs_mlir
def test_command(fixture_cache, vecx, system, tmp_path, capsys):
    lifter, out = tool(), tmp_path / "spike.c"
    options = ["--system", str(system), "--vecx", str(vecx), "--frames", "2", "-o", str(out)]
    lifter.main([str(fixture_cache("spike")), *options])
    assert "instructions, 2 frames, " in capsys.readouterr().out
    assert "di_run" in out.read_text() and out.with_suffix(".ram").stat().st_size == 65536


def test_refusals(vecx, system):
    lifter, rom = tool(), system.read_bytes()
    for roms in ((rom[:-1], b"\0"), (rom, b""), (rom, bytes(0x8001))):
        with pytest.raises(ValueError, match="8K system ROM"):
            with lifter.machine(vecx, *roms):
                pass
    stuck = b"\x20\xfe"  # BRA to itself
    # Time out timer 1 with its interrupt enabled and allowed: LDA #$C0, STA $D00E,
    # STA $D005, ANDCC #$EF, BRA to itself.
    interrupt = bytes.fromhex("86 c0 b7 d0 0e b7 d0 05 1c ef 20 fe")
    for code, message in ((stuck, "does not reach 0xf192 from 0xf000"), (interrupt, "interrupt")):
        changed = bytearray(rom)
        changed[0x1000 : 0x1000 + len(code)] = code
        with lifter.machine(vecx, bytes(changed), b"\0") as lib:
            steps = lifter.reference(lib, lifter.image(bytes(changed), b"\0"), 1)
            next(steps)
            with pytest.raises(ValueError, match=message):
                next(steps)
