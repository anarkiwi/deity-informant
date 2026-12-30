"""The SMC overlay's constructors, translated by pypcode under each context bit and run by
:mod:`pcode_eval`, against deity_informant_6502's templates (``_native.Cpu``), a step each.

A twin reads its operand, and a ``smc_var`` twin its opcode, from memory, so lanes whose opcode
byte is ``RTS`` take the guard. Every disagreement must be deity_informant_6502's documented one.
"""

import random

import numpy as np
import pytest

from pcode_eval import Image, Machine
from deity_informant.sleigh import LANGUAGE

pypcode = pytest.importorskip("pypcode")
_native = pytest.importorskip("deity_informant_6502._native")
JAM = pytest.importorskip("deity_informant_6502.vm").JAM

CONTEXTS = ("smc_imm", "smc_addr", "smc_ctrl", "smc_var")
#: Operand pairs sampled per opcode, and machine states per pair.
GROUPS, LANES = 8, 32
EDGES = (0x00, 0x01, 0x7F, 0x80, 0xFE, 0xFF)
#: Where sampled instructions start: above the zero page and stack, below the vectors' page.
PCS = (0x0200, 0xFF00)
REGS = ("A", "X", "Y")
#: Each flag's index in deity_informant_6502's register file.
FLAGS = {"N": 14, "V": 13, "D": 11, "I": 10, "Z": 9, "C": 8}
#: The address-high stores and the register indexing each: deity_informant_6502's documented page
#: cross.
ADDRESS_HIGH = {0x93: 2, 0x9B: 2, 0x9C: 1, 0x9E: 2, 0x9F: 2}
RTS = 0x60


@pytest.fixture(name="contexts", scope="module")
def fixture_contexts(ctx6510):
    """A pypcode Context with no context bit set, then one per bit of :data:`CONTEXTS`."""
    out = {None: ctx6510}
    for name in CONTEXTS:
        out[name] = pypcode.Context(LANGUAGE)
        out[name].setVariableDefault(name, 1)
    return out


def _byte(rng):
    return rng.choice(EDGES) if rng.randrange(2) else rng.randrange(256)


def _ops(ctx, insn, pc):
    return list(ctx.translate(insn, pc, 0, 0, 1).ops)


def _key(ops):
    return [str(op) for op in ops]


def _writes(before, after):
    changed = np.flatnonzero(np.frombuffer(before, np.uint8) != np.frombuffer(after, np.uint8))
    return {int(a): after[a] for a in changed}


class Group:
    """``LANES`` states of one instruction at ``pc``: a shared base memory with each lane's own
    zero page, stack, registers and flags (the stack pointer at each page edge in the first two
    lanes), and ``opcode[lane]`` the byte at ``pc``."""

    def __init__(self, rng, insn, pc, opcode):
        self.insn, self.pc, self.opcode = insn, pc, opcode
        self.base = bytearray(rng.randbytes(0x10000))
        self.base[pc : pc + 3] = insn
        self.low = [rng.randbytes(0x200) for _ in range(LANES)]
        self.reg = [[_byte(rng) for _ in range(4)] for _ in range(LANES)]
        self.reg[0][3], self.reg[1][3] = 0x00, 0xFF
        self.flags = [{f: rng.randrange(2) for f in FLAGS} for _ in range(LANES)]

    def memory(self, lane):
        mem = bytearray(self.base)
        mem[:0x200] = self.low[lane]
        mem[self.pc] = self.opcode[lane]
        return mem

    def templates(self):
        """Each lane stepped by ``_native.Cpu``: next PC, registers and flags, writes."""
        out = []
        for lane in range(LANES):
            mem = self.memory(lane)
            reg = [0] * 16
            reg[:4] = self.reg[lane]
            for f, i in FLAGS.items():
                reg[i] = self.flags[lane][f]
            cpu, after = _native.Cpu(reg, self.pc), bytearray(mem)
            if mem[self.pc] not in JAM:
                cpu.step(after)
            regs = tuple(cpu.reg[:3]) + (0x100 | cpu.reg[3],)
            regs += tuple(cpu.reg[i] for i in FLAGS.values())
            out.append((cpu.pc, regs, _writes(mem, after)))
        return out

    def sleigh(self, ctx, ops):
        """Each lane run through ``ops``, in the shape of :meth:`templates`."""
        vm = Machine(LANES)
        names = REGS + ("SP",) + tuple(FLAGS)
        reg = {name: ctx.registers[name] for name in names}
        ram = vm.spaces["RAM"] = Image(self.base, LANES)
        for addr in range(0x200):
            ram[addr] = np.array([low[addr] for low in self.low], np.uint64)
        ram[self.pc] = np.array(self.opcode, np.uint64)
        lanes = np.array(self.reg, np.uint64).T
        values = dict(zip(REGS, lanes[:3]), SP=lanes[3] | np.uint64(0x100))
        values.update({f: np.array([fl[f] for fl in self.flags], np.uint64) for f in FLAGS})
        for name, value in values.items():
            vm.write(reg[name], value, np.ones(LANES, bool))
        vm.run(ops)
        nxt = np.where(vm.next_pc < 0, self.pc + ops[0].inputs[0].size, vm.next_pc)
        out = []
        for lane in range(LANES):
            regs = tuple(int(vm.read(reg[n])[lane]) for n in names)
            mem = self.memory(lane)
            after = {a: int(v[lane]) for a, v in ram.items() if int(v[lane]) != mem[a]}
            out.append((int(nxt[lane]) & 0xFFFF, regs, after))
        return out

    def crosses(self, lane):
        """Whether the address-high store at ``pc`` crosses a page in ``lane``."""
        op = self.insn[0]
        if op not in ADDRESS_HIGH:
            return False
        if op == 0x93:
            ptr, low = self.insn[1], self.low[lane]
            addr = low[ptr] | low[(ptr + 1) & 0xFF] << 8
        else:
            addr = self.insn[1] | self.insn[2] << 8
        return (addr + self.reg[lane][ADDRESS_HIGH[op]]) >> 8 != addr >> 8


def _opcodes(rng, name, op):
    """Each lane's opcode byte: ``RTS`` in some of the lanes under ``smc_var``."""
    if name != "smc_var":
        return [op] * LANES
    return (
        [RTS]
        + [op] * (LANES // 2 - 1)
        + [RTS if rng.randrange(2) else op for _ in range(LANES // 2)]
    )


def mismatches(contexts, op, seed=0):
    """The context bits whose translation of ``op`` differs from the plain one, every lane where
    the overlay and the templates disagree, ``(context, group, lane, got, want)``, and the count
    of documented page crosses. The first operand's low byte is ``$FF``, a page's last."""
    rng = random.Random(seed << 8 | op)
    out, twins, crossed = [], set(), 0
    for group in range(GROUPS):
        low = 0xFF if group == 0 else _byte(rng)
        insn, pc = bytes((op, low, _byte(rng))), rng.randrange(*PCS)
        plain = _key(_ops(contexts[None], insn, pc))
        for name in CONTEXTS:
            ops = _ops(contexts[name], insn, pc)
            if _key(ops) == plain:
                continue
            twins.add(name)
            states = Group(rng, insn, pc, _opcodes(rng, name, op))
            pairs = zip(states.sleigh(contexts[name], ops), states.templates())
            for lane, (got, want) in enumerate(pairs):
                if got == want:
                    continue
                if got[:2] == want[:2] and states.crosses(lane):
                    crossed += 1
                else:
                    out.append((name, states, lane, got, want))
    return twins, out, crossed


@pytest.mark.parametrize("op", range(256), ids="{:02X}".format)
def test_the_smc_overlay_steps_as_the_templates(contexts, op):
    """Under every context bit, the overlay's twin of ``op`` agrees with ``_native.Cpu`` on the
    next PC, registers, flags and memory writes, but for the address-high page cross, which
    must still occur."""
    _twins, found, crossed = mismatches(contexts, op)
    shown = [(n, hex(g.pc), g.insn.hex(), g.opcode[i], got, want) for n, g, i, got, want in found]
    assert not shown, shown[:3]
    assert bool(crossed) == (op in ADDRESS_HIGH)


@pytest.mark.parametrize(
    "op, name", [(0x20, "smc_ctrl"), (0x6C, "smc_addr"), (0xAD, "smc_var"), (0xA9, "smc_imm")]
)
def test_the_context_bits_select_twins(contexts, op, name):
    """Each context bit changes the translation, so the cross-check runs on the overlay."""
    assert name in mismatches(contexts, op)[0]
