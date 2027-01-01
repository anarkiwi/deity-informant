"""The SLEIGH 6510 illegal set must equal the templates' illegal set.

This is the single-source-of-truth guard: the executable truth (deity_informant_6502.isa, the tables
deity_informant_6502's templates are generated from) and the SLEIGH truth (6510_illegal.sinc) are
independent
encodings, so they must not silently diverge. Where pypcode is installed, this
also compiles+loads the 6510 spec and asserts it decodes every illegal opcode
(stock 6502 throws BadDataError on all of them).
"""

import pytest
from deity_informant_6502.isa import ILLEGAL_OPCODES

from deity_informant.sleigh import LANGDIR, smc
from deity_informant.words import words

SINC = LANGDIR / "6510_illegal.sinc"


def _fields(pattern, name):
    """The values the constraints ``name=value`` of a SLEIGH ``pattern`` give field ``name``."""
    parts = words(pattern)
    pairs = zip(parts, parts[1:], parts[2:])
    return [int(value, 0) for field, equals, value in pairs if (field, equals) == (name, "=")]


def _sinc_opcodes():
    """Expand every opcode byte the illegal .sinc defines."""
    lines = [line.partition(" is ") for line in SINC.read_text().splitlines()]
    op3 = [b for head, _, pat in lines if head.startswith("OP3:") for b in _fields(pat, "bbb")[:1]]
    ops = set()
    for head, _, pat in lines:
        if not head.startswith(":"):
            continue
        pat = pat.partition("{")[0]
        ops.update(_fields(pat, "op"))
        # An RMW row is one opcode for each addressing mode of the OP3 subtable.
        if "OP3" in pat:
            ops.update(
                a << 5 | b << 2 | c
                for a in _fields(pat, "aaa")
                for c in _fields(pat, "cc")
                for b in op3
            )
    return ops


def test_sinc_opcode_set_equals_python_illegal_set():
    sinc = _sinc_opcodes()
    py = set(ILLEGAL_OPCODES)
    assert sinc == py, "sinc-only: %s ; python-only: %s" % (
        sorted("%02X" % o for o in sinc - py),
        sorted("%02X" % o for o in py - sinc),
    )
    assert len(sinc) == 105


# ---- pypcode-gated: the spec actually compiles and decodes the illegals ------
# The ctx6510 fixture (session-scoped: build once) lives in tests/conftest.py.
pypcode = pytest.importorskip("pypcode")


def test_6510_decodes_every_illegal(ctx6510):
    fails = []
    for op in sorted(ILLEGAL_OPCODES):
        try:
            d = ctx6510.disassemble(bytes([op, 0x10, 0x20]), 0x1000, 0)
            if not d.instructions:
                fails.append("%02X:empty" % op)
        except (pypcode.BadDataError, pypcode.DecoderError) as e:
            fails.append("%02X:%s" % (op, type(e).__name__))
    assert not fails, "6510 failed to decode: " + ", ".join(fails)


def test_stock_6502_rejects_illegals():
    ctx = pypcode.Context("6502:LE:16:default")
    # a spot-check: stock 6502 must NOT decode these (proves the extension matters)
    for op in (0x07, 0x47, 0xAB, 0x8B, 0x9F, 0x02):
        with pytest.raises(Exception):
            ctx.disassemble(bytes([op, 0x10, 0x20]), 0x1000, 0)


def test_smc_indirect_operands_keep_a_wrapping_zero_page_pointer():
    """SMC twins must not widen an indirect pointer byte before it wraps."""
    generated = smc.smc_sinc(SINC.read_text())
    assert "local zp:1 = *:1 smcp + X" in generated
    assert "local zp:1 = *:1 smcp;" in generated
    assert "illegalReadZpPointer(tmp, zp)" in generated
    assert "local smcop:1 = *:1 smcp;" in generated
    assert "illegalReadZpPointer(ea, zp)" in generated
