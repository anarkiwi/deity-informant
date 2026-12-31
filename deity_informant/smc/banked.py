"""The banked-machine oracle: label a program from a P-Code MPU run over the bank map.

deity_informant_6502's :class:`~deity_informant_6502.vm.PcodeMPU` runs over
:class:`BankedMemory`, which
sees RAM through :data:`~.machines.BANKED`'s port, ROM and I/O window; interrupts are taken
at scripted instruction counts or once per frame of cycles.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import NamedTuple

from deity_informant_6502.call_layout import (
    BRK_VECTOR,
    DATA,
    ENCODING,
    INITIAL,
    RETURN_BIAS,
    SP,
    STACK,
    STACK_OPS,
    frame,
)
from deity_informant_6502.isa import OPCODES, unpack_status
from deity_informant_6502.vm import PcodeMPU, PcodeVM
from deity_informant_evidence.trace import Facts

from .. import records, wholeprog
from .classify import Classifier, expected_reads, expected_writes, insn_reads
from .machines import BANKED, PORT_MASK, PULL, banked_map, banked_rom
from .oracle import Run, writer_of

__all__ = ["BankedMemory", "BankedOracle", "SENTINEL", "IDLE", "LiftCheck", "lift_check"]

#: Where a call returns to: a ``JMP`` to itself in RAM below every window.
SENTINEL = 0x7FF0
#: An ``RTS`` beside the sentinel, run as init so a lift check's calls start from known state.
IDLE = SENTINEL + 3
_VECTOR = {"irq": PcodeMPU.IRQ, "nmi": PcodeMPU.NMI}
_PUSH = {"irq": "irq_push", "nmi": "nmi_push"}


class BankedMemory:
    """Memory as the CPU sees it through the banked machine's port: RAM, ROM where a ROM is
    paged in (writes there reach the RAM under it) and I/O registers in the I/O window.
    ``log`` collects the data accesses to I/O ``(addr, value, write)`` (reads by :meth:`read`;
    indexing reads as a fetch, unlogged), ``writes`` the RAM writes ``(addr, value, view)``."""

    __slots__ = ("ram", "rom", "io", "machine", "log", "writes")

    def __init__(self, image, machine=BANKED, rom=None):
        self.ram = bytearray(image)
        self.rom = rom if rom is not None else banked_rom()
        self.io = bytearray(0x10000)
        self.machine = machine
        self.log = []
        self.writes = []

    @property
    def bits(self):
        """The effective port bits: undriven data bits read as set."""
        d, v = self.ram[self.machine.port[0]], self.ram[self.machine.port[1]]
        return (v | ~d) & PORT_MASK

    def view(self, addr):
        return self.machine.page_view(self.bits, addr)

    def peek(self, addr):
        """``addr`` as the CPU reads it, without logging: ``(value, view)``."""
        addr &= 0xFFFF
        v = self.view(addr)
        if addr == self.machine.port[1]:
            d = self.ram[self.machine.port[0]]
            return ((self.ram[addr] & d) | (~d & PULL)) & 0xFF, v
        if v == "rom":
            return self.rom[addr], v
        if v == "io" and addr not in self.machine.port:
            return self.io[addr], v
        return self.ram[addr], v

    def __getitem__(self, addr):
        return self.peek(addr)[0]

    def read(self, addr):
        """``addr`` read as a data access on the bus: an I/O read is logged."""
        value, v = self.peek(addr)
        if v == "io" and addr not in self.machine.port:
            self.log.append((addr & 0xFFFF, value, False))
        return value

    def __setitem__(self, addr, value):
        addr, value = addr & 0xFFFF, value & 0xFF
        v = self.view(addr)
        if v == "io" and addr not in self.machine.port:
            self.io[addr] = value
            self.log.append((addr, value, True))
            return
        self.ram[addr] = value
        self.writes.append((addr, value, v))


class _BusVM(PcodeVM):
    """The MPU's engine with its data reads on the bus (:meth:`BankedMemory.read`). Its
    instruction fetches are logged only from I/O, as the bus makes them: an implied
    instruction's opcode after the byte after it, none for ``BRK``, else each byte in order."""

    __slots__ = ("fetch_after",)

    def __init__(self, mem):
        super().__init__(mem)
        self.fetch_after = None

    def _rd(self, addr, sz):
        mem = self.mem
        val = 0
        for i in range(sz):
            a = (addr + i) & 0xFFFF
            val |= mem.read(a) << (8 * i)
            if self.fetch_after is not None and a == (self.fetch_after + 1) & 0xFFFF:
                mem.read(self.fetch_after)
                self.fetch_after = None
        return val

    def step(self, pc, cache, lifter):
        mem = self.mem
        if mem.view(pc) == "io" and pc not in mem.machine.port:
            n = lifter(mem, pc)["len"]
            if OPCODES[mem[pc]][0] == "BRK":
                pass
            elif n == 1:
                self.fetch_after = pc
            else:
                for k in range(n):
                    mem.read((pc + k) & 0xFFFF)
        try:
            return super().step(pc, cache, lifter)
        finally:
            self.fetch_after = None


class _BusMPU(PcodeMPU):
    """deity_informant_6502's P-Code MPU over :class:`_BusVM`."""

    VM = _BusVM


@dataclass
class _Facts:
    """The run facts, as :class:`~deity_informant_evidence.trace.Facts` holds them."""

    starts: dict = field(default_factory=lambda: defaultdict(set))
    edges: set = field(default_factory=set)
    writes: dict = field(default_factory=lambda: defaultdict(set))
    page1: dict = field(default_factory=dict)
    entry_sp: dict = field(default_factory=lambda: defaultdict(set))
    entry_port: dict = field(default_factory=lambda: defaultdict(set))
    banks: dict = field(default_factory=lambda: defaultdict(set))

    def touch(self, pc, addrs):
        for a in addrs:
            if a in STACK:
                lo, hi = self.page1.get(pc, (a, a))
                self.page1[pc] = (min(lo, a), max(hi, a))

    def facts(self):
        return Facts(
            starts=sorted(self.starts),
            edges=sorted(self.edges),
            writes={a: sorted(v) for a, v in sorted(self.writes.items())},
            page1={p: list(r) for p, r in sorted(self.page1.items())},
            heights={p: sorted(v) for p, v in sorted(self.starts.items())},
            entry_sp={p: sorted(v) for p, v in self.entry_sp.items()},
            banks={p: sorted(v) for p, v in sorted(self.banks.items())},
            entry_port={p: sorted(map(list, v)) for p, v in self.entry_port.items()},
        )


def _regs(mpu):
    """The ``Program.call`` register file of ``mpu``."""
    reg = list(INITIAL)
    for index, value in zip(DATA, (mpu.a, mpu.x, mpu.y, mpu.sp), strict=True):
        reg[index] = value
    return unpack_status(mpu.p, reg)


class BankedOracle:  # pylint: disable=too-many-instance-attributes
    """One run of ``image`` (all of RAM, the port registers at $00/$01) on the banked machine,
    driven call by call: :meth:`run` labels it, :attr:`records` (``deity_informant.records``
    dicts) and :meth:`facts` describe its calls as a machine host would."""

    def __init__(self, image, machine=BANKED, sentinel=SENTINEL):
        img = bytearray(image)
        img[sentinel : sentinel + 3] = bytes(
            [ENCODING["JMP", "abs"], sentinel & 0xFF, sentinel >> 8]
        )
        self.machine = machine
        self.mem = BankedMemory(img, machine)
        self.seen = self.mem
        self.mpu = _BusMPU(memory=self.mem, pc=sentinel)
        self.mpu.sp = INITIAL[SP]
        self.cls = Classifier(img, machine)
        self.sentinel = sentinel
        self.origin = bytes(img)
        self.steps = 0
        self.stack = []
        self.pending = []
        self.frame = None
        self.records = []
        self.gathered = _Facts()
        self.timeout = False
        self.phase = None
        self.sp0 = 0

    def _interrupt(self, kind):
        """Enter ``kind``'s handler: its pushes, its vector fetch and its context."""
        mpu, mem, cls = self.mpu, self.mem, self.cls
        pc = mpu.pc
        mem.writes.clear()
        (mpu.nmi if kind == "nmi" else mpu.irq)()
        for addr, _, wview in mem.writes:
            cls.write(addr, _PUSH[kind], "sp_rel", False, pc, wview)
        mem.writes.clear()
        va = _VECTOR[kind]
        for a in (va, va + 1):
            v, fv = mem.peek(a)
            cls.fetch(a, v, "hw_vector", pc, fv)
        self.stack.append((kind, mpu.sp))

    def _due(self):
        """The interrupt to take before the next instruction, or None."""
        mpu = self.mpu
        masked = mpu.p & mpu.INTERRUPT
        for i, (at, kind) in enumerate(self.pending):
            if at <= self.steps and (kind == "nmi" or not masked):
                del self.pending[i]
                return kind
        if self.frame is not None:
            period, start, n, taken = self.frame
            if taken < n and mpu.processorCycles - start >= taken * period and not masked:
                self.frame = (period, start, n, taken + 1)
                return "irq"
        return None

    def _step(self):
        """Classify and run one instruction, after any interrupt due."""
        mpu, mem, cls, seen = self.mpu, self.mem, self.cls, self.seen
        kind = self._due()
        if kind is not None:
            self._interrupt(kind)
        while self.stack and mpu.sp > self.stack[-1][1]:
            self.stack.pop()
        cls.ctx = self.stack[-1][0] if self.stack else "main"
        pc, a, x, y, sp, bits = mpu.pc, mpu.a, mpu.x, mpu.y, mpu.sp, mem.bits
        op = seen[pc]
        from_rom = mem.view(pc) == "rom"
        for addr, role in insn_reads(seen, pc, x, sp):
            v, fv = mem.peek(addr)
            cls.fetch(addr, v, role, pc, fv, from_rom)
        if OPCODES[op][0] == "BRK":
            for va in BRK_VECTOR:
                v, fv = mem.peek(va)
                cls.fetch(va, v, "hw_vector", pc, fv)
        cls.bank(bits, pc)
        expect = expected_writes(seen, pc, x, y, sp, a)
        calling = self.phase == "call"
        if calling:
            self._gather(pc, op, a, x, y, sp, bits)
        mem.writes.clear()
        mpu.step()
        self.steps += 1
        w = writer_of(op)
        for addr, value, wview in mem.writes:
            if w is None or addr not in expect:
                cls.unclassified.append(("write-form", op, addr, pc))
            else:
                cls.write(addr, *w, pc, wview)
            if calling:
                self.gathered.writes[addr].add(value)
        if mem.bits != bits:
            if w is not None and w[0] == "cpu":
                cls.port_change(w[1], w[2], pc)
            else:
                cls.unclassified.append(("port-write", op, pc))
        if calling and mpu.pc != self.sentinel:
            self.gathered.edges.add((pc, mpu.pc))

    def _gather(self, pc, op, a, x, y, sp, bits):  # pylint: disable=too-many-arguments
        """The facts of the call instruction at ``pc`` about to run."""
        g, seen = self.gathered, self.seen
        g.starts[pc].add(sp - self.sp0)
        g.banks[pc].add(bits)
        if op in STACK_OPS:
            return
        w = writer_of(op)
        store = w is not None and w[0] == "cpu" and not w[2]
        g.touch(pc, expected_reads(seen, pc, x, y, sp, store, a))
        if w is not None:
            g.touch(pc, expected_writes(seen, pc, x, y, sp, a))

    def _call(self, phase, pc, a, max_cycles):
        """Run one call, returning to the sentinel; whether it returned."""
        mpu, mem, cls = self.mpu, self.mem, self.cls
        sp = mpu.sp
        pushes, entry_sp = frame(sp, self.sentinel)
        for addr, v in pushes:
            mem.ram[addr] = v
            cls.write(addr, "ctl", "", False, pc)
        mpu.sp, mpu.a, mpu.pc = entry_sp, a, pc
        self.phase, self.sp0 = phase, mpu.sp
        if phase == "call":
            self.gathered.entry_sp[pc].add(mpu.sp)
            self.gathered.entry_port[pc].add((mem.ram[0], mem.ram[1]))
        mem.log = []
        start, halt = mpu.processorCycles, "return"
        while not (mpu.pc == self.sentinel and mpu.sp == sp):
            if mpu.jammed:
                halt = "jam"
                break
            if mpu.processorCycles - start > max_cycles:
                halt, self.timeout = "cycles", True
                break
            self._step()
        self.phase = None
        self.records.append(
            {"phase": phase, "halt": halt, "reg": _regs(mpu), "log": mem.log, "ram": bytes(mem.ram)}
        )
        return halt == "return"

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def run(
        self,
        calls,
        init=(),
        interrupts=(),
        frames=0,
        frame_cycles=20_000,
        call_cycles=200_000,
        index_frames=False,
    ):
        """Run ``init`` then ``calls`` (``[(pc, a)]``); the :class:`~.oracle.Run`.

        Args:
          interrupts: ``[(steps, kind)]``: ``irq``/``nmi`` once ``steps`` instructions ran
            (an IRQ waits while I is set).
          frames: after the calls the CPU idles at the sentinel while an IRQ arrives at the
            start of each of ``frames`` frames of ``frame_cycles`` cycles.
          index_frames: index each cell by the frame it was first seen in.
        """
        self.pending = sorted(interrupts)
        ok = True
        for pc, a in init:
            ok &= self._call("init", pc, a, call_cycles)
        self.cls.start_calls(self.mem.bits)
        for n, (pc, a) in enumerate(calls):
            if n:
                self.cls.next_call()
            ok &= self._call("call", pc, a, call_cycles)
        if frames:
            mpu = self.mpu
            start = mpu.processorCycles
            self.frame = (frame_cycles, start, frames, 0)
            while mpu.processorCycles - start < frames * frame_cycles and not mpu.jammed:
                if index_frames:
                    self.cls.index = (mpu.processorCycles - start) // frame_cycles
                self._step()
            ok &= not mpu.jammed
        return Run(self.cls.cells, self.cls.unclassified, ok, self.cls.first)

    def facts(self):
        """The :class:`~deity_informant_evidence.trace.Facts` of the run. ``banks`` holds the
        effective port bits each start ran under."""
        return self.gathered.facts()


class LiftCheck(NamedTuple):
    """A :func:`lift_check`: the check's first mismatch (None: none), the lifted program and
    the oracle's packed call records with the init's record they start from."""

    bad: object
    prog: object
    records: records.Records
    init: dict


def lift_check(image, calls, fact_calls=None, cycles=False, max_cycles=2_000_000):
    """The :class:`LiftCheck` of the entry of ``calls`` (``[(pc, a)]``) in ``image`` lifted
    through :func:`~.machines.banked_map` from the banked oracle's facts over ``fact_calls``
    (default ``calls``) and checked against its records of ``calls``."""
    image = bytearray(image)
    image[IDLE] = ENCODING["RTS", "impl"]
    entry = calls[0][0]
    seen = BankedOracle(image)
    seen.run(fact_calls or calls, init=[(IDLE, 0)], call_cycles=max_cycles)
    facts = seen.facts()
    oracle = BankedOracle(image)
    oracle.run(calls, init=[(IDLE, 0)], call_cycles=max_cycles)
    init = oracle.records[0]
    entries = [entry] + sorted(set(facts.entry_sp) - {entry})
    io = (BANKED.io[0], BANKED.io[1] + 1)
    prog = wholeprog.lift(init["ram"], entries, [io], facts, cycles=cycles, bank=banked_map())
    packed = records.pack(init["ram"], oracle.records[1:])
    accs = [a for _, a in calls]
    ret = oracle.sentinel - RETURN_BIAS
    bad = records.check(prog, init["ram"], init["reg"], packed, None, max_cycles, accs, ret)
    return LiftCheck(bad, prog, packed, init)
