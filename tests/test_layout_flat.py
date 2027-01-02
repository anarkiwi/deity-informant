"""The layout check on the flat backend: each provider's C holds the RAM at its own addresses."""

from importlib import import_module
import shutil

import pytest

pytest.importorskip("elftools")
# pylint: disable=wrong-import-position
import test_wide_addresses as wide
from deity_informant import layout_check, portable_layout
from deity_informant.portable import Program

pytestmark = pytest.mark.skipif(
    not shutil.which("mlir-opt") or not shutil.which("gcc"), reason="needs mlir-opt and gcc"
)

#: 6809: LDA $2000; INCA; STA $2001; INC $1005, which is the operand of the store before it.
M6809 = "b6 2000 4c b7 2001 7c 1005 12"


def _kept(report, program):
    """The whole RAM is one C array at the program's own offsets, and only registers besides."""
    report.verify()
    assert report.stored == program.size and not report.compiler and not report.elided
    assert report.exempt == {"regs": ("state", program.register_bytes)}
    assert report.omitted["device"] == program.modulus - program.size
    assert sum(report.omitted.values()) == report.omitted["device"]


@pytest.mark.parametrize("name", ["patch-operand", "patch-opcode", "stream-256", "ldir-257"])
def test_z80(tmp_path, name):
    corpus = pytest.importorskip("deity_informant_z80.corpus")
    case = next(c for c in corpus.synthetic() if c.name == name)
    program = Program(import_module("deity_informant_z80").Z80)
    args = case.memory, case.registers, case.entry, case.stop
    options = {"limit": case.limit, "inputs": case.inputs}
    program.run(*args, discover=True, **options)
    report = portable_layout.check(program, [(*args, options)] * 2, tmp_path)
    _kept(report, program)
    assert report.boundaries == 3


def test_m6809_with_a_patched_operand(tmp_path):
    cpu = pytest.importorskip("deity_informant_6809")
    memory, code = bytearray(1 << 16), bytes.fromhex(M6809)
    memory[0x1000 : 0x1000 + len(code)] = code
    memory[0x2000] = 0x41
    program = Program(cpu.M6809)
    args = bytes(memory), cpu.Registers(s=0x8000).pack(), 0x1000, 0x1000 + len(code) - 1
    result = program.run(*args, limit=9, discover=True)
    assert result.memory[0x2001] == 0x42 and result.memory[0x1005] == 0x21
    _kept(portable_layout.check(program, [(*args, {"limit": 9})], tmp_path), program)


def test_m68000_with_devices_past_the_ram_and_patched_code(tmp_path):
    pytest.importorskip("deity_informant_68000")
    program = wide._program()
    args, options = wide._loop(2)
    program.run(*args, discover=True, **options)
    report = portable_layout.check(program, [(*args, options)], tmp_path)
    _kept(report, program)
    assert program.size == wide.RAM < program.modulus


def test_flat_program_that_loses_a_store_fails(tmp_path, monkeypatch):
    """The comparison is of the C's own memory: a run that leaves another byte fails."""
    pytest.importorskip("deity_informant_68000")
    program = wide._program()
    args, options = wide._loop(2)
    program.run(*args, discover=True, **options)
    run = Program.run

    def other(self, memory, *rest, **kw):
        result = run(self, memory, *rest, **kw)
        changed = bytearray(result.memory)
        changed[0x2000] ^= 1
        return result.__class__(result.pc, result.registers, bytes(changed), result.ports, 0)

    monkeypatch.setattr(Program, "run", other)
    report = portable_layout.check(program, [(*args, options)], tmp_path)
    assert report.rules == ["running"] and report.where("running") == [0x2000]
    with pytest.raises(layout_check.LayoutError):
        report.verify()


@pytest.mark.parametrize("version", [3, 5])
def test_z_machine_story_with_its_stack_in_the_ram(tmp_path, version):
    pytest.importorskip("deity_informant_zcode.reference")
    stories = import_module("test_zcode_lift")
    lifter, flat = import_module("zcode_lift"), import_module("flat_lift")
    case = stories.Case(
        f"v{version}", stories._story(version), lines=("look", "go"), draws=(9, 3, 5, 2, 7, 1)
    )
    program, calls = lifter.lift(case, progress=False)
    runs, state = [], calls[0].before
    for call in calls:
        begin = call.before or state
        inputs = bytes(value for kind, _, value in call.ports if kind == "in")
        options = {"limit": flat.LIMIT, "inputs": inputs}
        runs.append((begin.memory, begin.registers, call.entry, call.stop, options))
        state = call.after
    report = portable_layout.check(program, runs, tmp_path)
    _kept(report, program)
    assert program.size > len(case.story.data) and report.boundaries == len(runs) + 1
