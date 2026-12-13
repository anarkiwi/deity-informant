"""Opcode roles, dependences and values from the P-Code (``deity_informant.flow.semantics``),
checked against jennings' per-instruction data flow, the mnemonic tables they replace and a
concrete run of the 6510 SLEIGH module's P-Code."""

import random

import numpy as np
import pytest
from jennings import dataflow, isa
from pcode_eval import Machine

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


#: Opcodes with an output of modelled value.
MODELLED = [
    op for op in range(256) if any(d is not None for d in semantics.values(op).outs.values())
]
#: Where the concrete runs place the data byte ``M``: an indirect mode's pointer at every
#: zero-page byte (and the byte after, which SLEIGH reads unwrapped), its data after it;
#: every other mode's at every address it may read. ``B`` reads 1, as a pushed status has it.
POINTER = 0x3030
LANES = 256


def _concrete(ctx6510, op, env):
    """Per output of ``op`` its values over the input arrays ``env`` by running the SLEIGH
    module's P-Code (``tests/pcode_eval.py``) one immediate at a time."""
    mode = isa.OPCODES[op][1]
    reg = {k: v.offset for k, v in ctx6510.registers.items()}
    if mode == "imm":
        groups = [(env["M"] == m, bytes([op, m])) for m in np.unique(env["M"])]
    else:
        groups = [(np.ones(LANES, bool), bytes([op, 0x10, 0x20])[: isa.MODE_LEN[mode]])]
    got = {}
    for lanes, code in groups:
        ops = ctx6510.translate(code, 0x1000, 0, 0, 1).ops
        n = int(lanes.sum())
        vm = Machine(n)
        regs, ram = vm.spaces["register"], vm.spaces["RAM"]
        for k in ("A", "X", "Y", "N", "V", "D", "I", "Z", "C"):
            regs[reg[k]] = env[k][lanes].astype(np.uint64)
        regs[reg["S"]], regs[reg["SH"]] = env["SP"][lanes].astype(np.uint64), np.ones(n)
        regs[reg["B"]] = np.ones(n, np.uint64)
        m = env["M"][lanes].astype(np.uint64)
        if mode in semantics.INDIRECT:
            for a in range(0x101):
                ram[a] = np.full(n, POINTER >> 8, np.uint64)
            data = range(POINTER, POINTER + 0x100)
        else:
            data = [*range(0x201), *range(0x2010, 0x2110)]
        for a in data:
            ram[a] = m
        assert (vm.run(ops) == len(ops)).all()
        out = {k: regs[reg[k]] for k in ("A", "X", "Y", "C", "Z", "I", "D", "V", "N")}
        out["SP"], out["S"] = regs[reg["S"]], getattr(vm, "stored", np.zeros(n, np.uint64))
        for k, v in out.items():
            got.setdefault(k, np.zeros(LANES, np.int64))[lanes] = np.asarray(v, np.int64) & 0xFF
    return got


@pytest.mark.parametrize("op", MODELLED, ids=lambda op: f"{op:02X}")
def test_each_value_table_agrees_with_a_concrete_run_of_its_p_code(ctx6510, op):
    """Each modelled output of an opcode's compiled tables (:func:`semantics.table`, else
    :func:`semantics.evaluate`) equals what its SLEIGH P-Code computes from the same
    registers, flags (the decimal mode among them) and data byte, every data byte taken."""
    rng = np.random.default_rng(op)
    env = {k: rng.integers(0, 256, LANES) for k in ("A", "X", "Y", "SP")}
    env |= {k: rng.integers(0, 2, LANES) for k in semantics.FLAG_INPUTS}
    env["M"] = rng.permutation(LANES)
    want = _concrete(ctx6510, op, env)
    v = semantics.values(op)
    for o, axes in v.outs.items():
        if axes is None:
            continue
        t = semantics.table(op, o)
        if t is None:
            g = semantics.evaluate(op, {a: env[a] for a in axes})[o]
        else:
            g = t[tuple(env[a] for a in axes)] if axes else np.full(LANES, t)
        g = np.broadcast_to(g, (LANES,))
        if semantics.SIZE.get(o, 256) == 2:
            assert ((g != 0) == (want[o] != 0)).all(), o
        else:
            assert (g == want[o]).all(), o


def _byteset(vals):
    return sum(1 << v for v in vals)


@pytest.mark.parametrize(
    "mn,mode,sets,flag,reg,zero,one",
    [
        ("CPX", "imm", {"X": range(0x21), "M": [0x10]}, "C", "X", range(0x10), range(0x10, 0x21)),
        ("DEX", "impl", {"X": range(3)}, "N", "X", [0, 1], [0xFF]),
        ("DEX", "impl", {"X": range(3)}, "Z", "X", [0xFF, 1], [0]),
        ("LDA", "imm", {"M": [0, 5]}, "Z", "A", [5], [0]),
        (
            "SBX",
            "imm",
            {"A": [0x62], "X": [0, 0x31, 0x62], "M": [0x31]},
            "N",
            "X",
            [0x31],
            [0xCF, 0xEF],
        ),
        ("CMP", "abs", {"A": [1, 2, 3], "M": range(256)}, "C", "A", [1, 2, 3], [1, 2, 3]),
        ("CMP", "abs", {"A": [1, 2, 3], "M": [2]}, "C", "A", [1], [2, 3]),
        ("BIT", "abs", {"A": [1, 2], "M": [1]}, "Z", "A", [1], [2]),
    ],
)
def test_a_branch_flag_s_preimages_are_the_register_s_values_taking_each_side(
    mn, mode, sets, flag, reg, zero, one
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """:func:`semantics.image` gives, per branch flag and register an opcode relates, the
    register's values after it where the flag ends 0 and where it ends 1."""
    op = semantics.opcode(mn, mode)
    v = semantics.values(op)
    given = tuple(_byteset(sets[a]) if a in sets else semantics.top(a) for a in v.inputs)
    _, rel = semantics.image(op, given)
    assert rel[(flag, reg)] == (_byteset(zero), _byteset(one))


def test_an_image_past_its_limit_or_of_no_values_is_every_or_no_value():
    """An image of more input combinations than :data:`semantics.LIMIT` gives every value of
    each output and no relation; one of an empty input set gives none."""
    sbx = semantics.opcode("SBX", "imm")
    every = tuple(semantics.top(a) for a in semantics.values(sbx).inputs)
    outs, rel = semantics.image(sbx, every)
    assert outs["X"] == semantics.top("X") and outs["N"] == 3 and rel == {}
    small = (1 << 0x62, 1 << 0x62, 1 << 0x31)
    assert semantics.image(sbx, small)[0]["X"] == 1 << 0x31
    adc = semantics.opcode("ADC", "abs")
    v = semantics.values(adc)
    outs, rel = semantics.image(adc, tuple(0 if a == "M" else semantics.top(a) for a in v.inputs))
    assert all(x == 0 for x in outs.values()) and rel == {}
