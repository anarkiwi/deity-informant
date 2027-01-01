"""The 6510 SLEIGH module's ADC, SBC, ARR, RRA and ISC against Bruce Clark's reference."""

from functools import partial
from itertools import product

import numpy as np
import pytest

from deity_informant_6502 import alu
from pcode_eval import Machine
from deity_informant.sleigh import build

# opcode, reference, zero-page operand
CASES = {
    "ADC": (0x69, partial(alu.adc, flags=True), False),
    "ADC zp": (0x65, partial(alu.adc, flags=True), True),
    "SBC": (0xE9, partial(alu.sbc, flags=True), False),
    "SBC alias": (0xEB, partial(alu.sbc, flags=True), False),
    "SBC zp": (0xE5, partial(alu.sbc, flags=True), True),
    "ARR": (0x6B, alu.arr, False),
    "RRA": (0x67, alu.rra, True),
    "ISC": (0xE7, alu.isc, True),
}


def instruction(ctx6510, op, operand):
    return ctx6510.translate(bytes([op, operand]), 0x1000, 0, 0, 0).ops


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("quarter", range(4))
def test_sleigh_matches_the_reference(ctx6510, case, quarter):
    """Run every accumulator and flag combination together for each operand."""
    op, fn, zero_page = CASES[case]
    reg = {k: ctx6510.registers[k].offset for k in "ANVZCD"}
    inputs = list(product(range(256), (0, 1), (0, 1)))
    a, c, d = np.asarray(inputs, dtype=np.uint64).T
    fixed = instruction(ctx6510, op, 0x10) if zero_page else None
    for m in range(quarter * 64, quarter * 64 + 64):
        ops = fixed if zero_page else instruction(ctx6510, op, m)
        vm = Machine(len(inputs))
        regs = vm.spaces["register"]
        regs[reg["A"]], regs[reg["C"]], regs[reg["D"]] = a, c, d
        vm.spaces["RAM"][0x10] = np.full(len(inputs), m)
        assert (vm.run(ops) == len(ops)).all()
        want = np.array([fn(x, m, carry, decimal) for x, carry, decimal in inputs])
        got = np.stack([regs[reg[k]] for k in "ANVZC"], axis=1)
        if case in ("RRA", "ISC"):
            got = np.column_stack([got, vm.spaces["RAM"][0x10]])
        bad = np.flatnonzero((got != want[:, : got.shape[1]]).any(axis=1))
        assert not bad.size, (case, m, inputs[bad[0]])


def test_install_brings_every_included_source_along(tmp_path):
    """Ghidra compiles the installed ``.slaspec`` itself, so each ``@include`` must be there."""
    pytest.importorskip("pypcode")
    dst = tmp_path / "Processors" / "6510" / "data" / "languages"
    assert build.main(["--install", str(dst)]) == 0
    sources = [*dst.glob("*.slaspec"), *dst.glob("*.sinc")]
    included = [
        part.partition('"')[0] for f in sources for part in f.read_text().split('@include "')[1:]
    ]
    assert "6510_alu.sinc" in included
    assert all((dst / name).is_file() for name in included)
    assert (dst.parents[1] / "Module.manifest").is_file()
