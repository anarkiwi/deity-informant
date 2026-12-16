"""The 6510 SLEIGH module's ADC, SBC, ARR, RRA and ISC against Bruce Clark's reference."""

import re
from functools import partial

import numpy as np
import pytest

from cloudchaymber import alu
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


def instruction(ctx6510, op, m, zero_page):
    return ctx6510.translate(bytes([op, 0x10 if zero_page else m]), 0x1000, 0, 0, 0).ops


@pytest.mark.parametrize("d", (0, 1))
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("quarter", range(4))
def test_sleigh_matches_the_reference(ctx6510, case, quarter, d):
    op, fn, zero_page = CASES[case]
    reg = {k: ctx6510.registers[k].offset for k in "ANVZCD"}
    a, c = (g.ravel() for g in np.meshgrid(range(quarter * 64, quarter * 64 + 64), (0, 1)))
    for m in range(256):
        ops = instruction(ctx6510, op, m, zero_page)
        vm = Machine(len(a))
        regs = vm.spaces["register"]
        regs[reg["A"]], regs[reg["C"]], regs[reg["D"]] = a, c, np.full(len(a), d)
        vm.spaces["RAM"][0x10] = np.full(len(a), m)
        assert (vm.run(ops) == len(ops)).all()
        want = np.array([fn(int(x), m, int(y), d) for x, y in zip(a, c)])
        got = np.stack([regs[reg[k]] for k in "ANVZC"], axis=1)
        if case in ("RRA", "ISC"):
            got = np.column_stack([got, vm.spaces["RAM"][0x10]])
        bad = np.flatnonzero((got != want[:, : got.shape[1]]).any(axis=1))
        assert not bad.size, (case, int(a[bad[0]]), m, int(c[bad[0]]), d)


def test_install_brings_every_included_source_along(tmp_path):
    """Ghidra compiles the installed ``.slaspec`` itself, so each ``@include`` must be there."""
    pytest.importorskip("pypcode")
    dst = tmp_path / "Processors" / "6510" / "data" / "languages"
    assert build.main(["--install", str(dst)]) == 0
    sources = [*dst.glob("*.slaspec"), *dst.glob("*.sinc")]
    included = [n for f in sources for n in re.findall(r'@include "([^"]+)"', f.read_text())]
    assert "6510_alu.sinc" in included
    assert all((dst / name).is_file() for name in included)
    assert (dst.parents[1] / "Module.manifest").is_file()
