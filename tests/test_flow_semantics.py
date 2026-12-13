"""Opcode roles and dependences from the P-Code (``deity_informant.flow.semantics``), checked
against jennings' per-instruction data flow and the mnemonic tables they replace."""

import random

import pytest
from jennings import dataflow, isa

from deity_informant.flow import semantics

#: The index-range analysis' mnemonic tables the roles replace, as they were.
LOADS = {"LDA": "A", "LDX": "X", "LDY": "Y"}
MOVES = {"TAX": ("A", "X"), "TAY": ("A", "Y"), "TXA": ("X", "A"), "TYA": ("Y", "A")}
STEPS = {"INX": ("X", 1), "INY": ("Y", 1), "DEX": ("X", -1), "DEY": ("Y", -1)}
COMPARES = {"CMP": "A", "CPX": "X", "CPY": "Y"}
LOGIC = {"AND": "and", "ORA": "or", "EOR": "xor"}
CLOBBERS = {
    "LAS": ("A", "X"),
    "LXA": ("A", "X"),
    "ANE": ("A",),
    "ARR": ("A",),
    "ISC": ("A",),
    "SLO": ("A",),
    "RLA": ("A",),
    "SRE": ("A",),
    "RRA": ("A",),
    "SBX": ("X",),
    "TSX": ("X",),
}
INERT = frozenset(
    {"STA", "STX", "STY", "SAX", "SHA", "SHX", "SHY", "NOP", "CLD", "CLI", "CLV", "SED", "SEI"}
    | {"JMP", "JSR", "RTS", "BRK", "JAM"}
    | {"BCC", "BCS", "BEQ", "BNE", "BMI", "BPL", "BVC", "BVS"}
)
BRANCHES = {"BCC": ("C", 0), "BCS": ("C", 1), "BEQ": ("Z", 1), "BNE": ("Z", 0)}
BRANCHES |= {"BPL": ("N", 0), "BMI": ("N", 1), "BVC": ("V", 0), "BVS": ("V", 1)}
WRITES = frozenset(
    {"STA", "STX", "STY", "SAX", "SHA", "SHX", "SHY", "TAS", "INC", "DEC", "ASL", "LSR"}
    | {"ROL", "ROR", "SLO", "RLA", "SRE", "RRA", "DCP", "ISC"}
)
STORES = {"STA": "A", "STX": "X", "STY": "Y"}
VALUED = frozenset({"LDA", "LDX", "LDY", "LAX", "ADC", "SBC", "AND", "ORA", "EOR"})
#: extents' tables.
COMPARE = frozenset({"CMP", "CPX", "CPY", "DCP"})
XSTEPS = frozenset({"INX", "INY", "DEX", "DEY", "TAX", "TAY", "TXA", "TYA", "ADC", "SBC"})
EXITS = frozenset({"RTS", "RTI", "BRK"})
SHIFTS = {"ASL": (True, False), "LSR": (False, False), "ROL": (True, True), "ROR": (False, True)}


def old_class(mn, mode):  # pylint: disable=too-many-return-statements,too-many-branches
    """The value class the hand-written dispatch gave a mnemonic in a mode."""
    if mn in INERT:
        return "inert", None
    if mn in LOADS:
        return "load", LOADS[mn]
    if mn == "LAX":
        return "lax", None
    if mn in MOVES:
        return "move", MOVES[mn]
    if mn in STEPS:
        return "step", STEPS[mn]
    if mn in LOGIC:
        return "logic", LOGIC[mn]
    if mn in ("ANC", "ALR"):
        return mn.lower(), "and"
    if mn in SHIFTS:
        return ("shift", SHIFTS[mn]) if mode == "acc" else ("flags", None)
    if mn in ("ADC", "SBC"):
        return "arith", 1 if mn == "ADC" else -1
    if mn in COMPARES:
        return "compare", COMPARES[mn]
    if mn in ("CLC", "SEC"):
        return "carry", ("c", int(mn == "SEC"))
    if mn in ("INC", "DEC", "BIT"):
        return "nz", None
    if mn in ("DCP", "RTI"):
        return "flags", None
    if mn in ("PHA", "PHP"):
        return "push", "A" if mn == "PHA" else None
    if mn in ("PLA", "PLP"):
        return "pull", "A" if mn == "PLA" else None
    if mn in ("TAS", "TXS"):
        return "sp", None
    return "clobber", CLOBBERS[mn]


@pytest.mark.parametrize("op", range(256))
def test_each_opcode_takes_the_class_the_mnemonic_tables_gave_it(op):
    """Every opcode's value class, stores, stored register, memory step, wild store, compare,
    step, exit and branch roles, read off its P-Code, are those the mnemonic tables gave it."""
    r = semantics.role(op)
    mn, mode = isa.OPCODES[op]
    assert (r.mn, r.mode, r.len) == (mn, mode, isa.MODE_LEN[mode])
    assert (r.value, r.arg) == old_class(mn, mode)
    assert (r.stores > 0) == (mn in WRITES and mode not in ("acc", "impl", "imm"))
    assert (r.stored if r.value == "inert" and r.stores else None) == STORES.get(mn)
    assert bool(r.value == "nz" and r.mstep) == (mn in ("INC", "DEC"))
    assert r.wild == (mn in ("SHA", "SHX", "SHY", "TAS"))
    assert (("D", 1) in r.const) == (mn == "SED")
    assert (r.ctrl[0] in ("rts", "rti")) == (mn in ("RTS", "RTI"))
    assert r.compares == (mn in COMPARE)
    want_step = mn in XSTEPS and mode in ("impl", "imm", "acc")
    assert (r.value in ("step", "move", "arith") and mode in ("impl", "imm", "acc")) == want_step
    assert (r.ctrl[0] in ("rts", "rti", "brk")) == (mn in EXITS)
    assert (r.value in ("load", "lax", "arith", "logic")) == (mn in VALUED)
    if r.ctrl[0] == "br":
        flag = semantics.REGISTERS[r.ctrl[1]]
        assert (flag, r.ctrl[2]) == BRANCHES[mn]


def _instance(op, nl, ns, operands):
    loads = [0x10000 + k for k in range(nl)]
    stores = [0x20000 + k for k in range(ns)]
    return semantics.instance(op, loads, stores, operands)


@pytest.mark.parametrize("op", range(256))
def test_each_opcode_depends_as_jennings_flow_says(op):
    """Every opcode's outputs, their inputs and order, and its accesses' address inputs are
    jennings ``dataflow.flow``'s at random operands, slot counts and patched operand bytes."""
    rng = random.Random(op)
    n = isa.MODE_LEN[isa.OPCODES[op][1]]
    for _ in range(6):
        pc = rng.randrange(0x200, 0xFF00)
        mem = bytearray(rng.randbytes(0x10000))
        mem[pc] = op
        nl, ns = rng.randrange(4), rng.randrange(3)
        operands = {k: pc + k for k in range(1, n) if rng.random() < 0.5}
        adr = []
        want = dataflow.flow(
            bytes(mem),
            pc,
            [0x10000 + k for k in range(nl)],
            [0x20000 + k for k in range(ns)],
            operands,
            adr,
            addressed=False,
        )
        defs, acc = _instance(op, nl, ns, operands)
        assert list(defs) == list(want) and defs == {o: set(i) for o, i in want.items()}
        assert [(s, at, ins) for s, at, ins, _ in acc] == [(s, a, set(i)) for s, a, i in adr]
        for (_, _, ins, ptr), (_, _, i) in zip(acc, adr):
            assert ptr == sorted(x for x in i if isinstance(x, int) and 0x10000 <= x < 0x20000)


def test_a_role_reads_and_writes_its_registers():
    """``LDA (zp),Y`` reads Y and loads, writing A, N and Z; ``PHA`` pushes A; ``STA abs``
    stores A; ``INC abs`` reads, modifies and writes its byte."""
    r = semantics.role(0xB1)
    assert r.reads >= {"Y"} and r.writes == {"A", "N", "Z"} and r.loads >= 1 and not r.stores
    assert semantics.role(0x48)[8:10] == ("push", ("next",))
    assert semantics.role(0x8D).stored == "A" and semantics.role(0xEE).rmw
    assert len(semantics.roles()) == 256
    outs, addrs = semantics.deps(0x8D)
    assert list(outs) == [("S", 0)] and outs[("S", 0)] == {"A"} and addrs[0][0]
