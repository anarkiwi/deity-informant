"""Flat, byte-addressed whole-program lifting from a provider's instruction effects.

The invariants of an instruction and its execution are those of ``deity_informant_ir.reference``.
"""

from __future__ import annotations

from collections import defaultdict, deque
from hashlib import sha256

import deity_informant_ir as ir
from deity_informant_ir import reference
import msgspec

from . import portable_mlir

Block, Result = reference.Block, reference.Result


class _State:
    def __init__(self, program, memory, registers, inputs, observe):
        self.program = program
        self.memory = bytearray(memory)
        self.reg = bytearray(registers)
        self.inputs = iter(inputs)
        self.ports = []
        self.observe = observe
        self.site = None

    def bus(self, access, addr, value=None):
        if access.role != "port":
            addr %= self.program.modulus
        if access.role == "port" or self.program.device(addr):
            if value is None:
                value = next(self.inputs, None)
                if value is None:
                    raise ValueError("missing port input")
                self.ports.append(("in", addr, value))
            else:
                self.ports.append(("out", addr, value))
        elif value is None:
            value = self.memory[addr]
        else:
            self.memory[addr] = value
        if self.observe:
            self.observe(self.site, access, addr, value)
        return value

    def step(self, block):
        """Run one step. The result is the next PC and whether the instruction is complete."""
        if self.observe:
            self.site = block.instruction.site
            for access in block.instruction.accesses:
                if access.direction == "fetch":
                    addr = access.address.offset
                    self.observe(self.site, access, addr, self.memory[addr])
        return reference.step(block, self.reg, self.bus, self.program.modulus)


class Unlifted(ValueError):
    """Execution reached an instruction encoding the program does not hold."""


class Program:
    """A cache of lifted instructions keyed by PC and exact fetched bytes.

    An unknown encoding is decoded only when the caller permits discovery.
    Freeze the known variants for checked replay or MLIR emission.

    The provider's class facts give the register file, the first fetch, the address width and
    how temporaries are numbered. ``limit`` bounds the steps of a run, and its result counts the
    instructions completed, which are fewer where a REPEAT suspends one.

    The RAM is the first ``memory_bytes`` of the address space, by default all of it. Data
    accesses past it and in the half-open ``volatile`` ranges, such as a machine profile's, go to
    the port bus.
    """

    def __init__(
        self,
        provider: ir.Provider | type[ir.Provider],
        *,
        memory_bytes: int | None = None,
        volatile: tuple[tuple[int, int], ...] = (),
    ):
        kind = provider if isinstance(provider, type) else type(provider)
        if not issubclass(kind, ir.Provider):
            raise TypeError("expected a deity_informant_ir.Provider")
        self.provider = provider
        self.register_bytes = provider.register_bytes
        self.fetch_bytes = provider.fetch_bytes
        self.stride = 8 if provider.scalar_temporaries else 1
        if provider.address_bits not in (8, 16, 24):
            raise ValueError("invalid address width")
        self.modulus = 1 << provider.address_bits
        self.size = self.modulus if memory_bytes is None else memory_bytes
        if not 1 <= self.fetch_bytes <= self.size <= self.modulus:
            raise ValueError("invalid flat CPU layout")
        if any(not 0 <= lo < hi <= self.modulus for lo, hi in volatile):
            raise ValueError("invalid volatile range")
        past = ((self.size, self.modulus),) if self.size < self.modulus else ()
        self.volatile = (*volatile, *past)
        self.blocks = defaultdict(list)

    def device(self, address):
        """Whether a data access at ``address`` reaches a memory-mapped device."""
        return any(lo <= address < hi for lo, hi in self.volatile)

    def _at(self, memory, pc, discover):
        variants = self.blocks.get(pc, ())
        for block in variants:
            if reference.window(memory, pc, len(block.code), self.modulus) == block.code:
                return block
        if not discover:
            raise Unlifted(f"unlifted instruction at {pc:#x}")
        if pc >= self.size:
            raise ValueError(f"execution outside the RAM at {pc:#x}")
        block = reference.decode(self.provider, memory, pc, variant=len(variants))
        self.blocks[pc].append(block)
        return block

    def discover(self, memory, entries, *, stops=()):
        """Follow direct edges, including call continuations, stopping at caller boundaries."""
        pending, seen = deque(entries), set(stops)
        if len(memory) != self.size:
            raise ValueError("wrong image size")
        while pending:
            pc = pending.popleft()
            if pc in seen:
                continue
            if not 0 <= pc < self.modulus:
                raise ValueError("entry outside address space")
            seen.add(pc)
            if pc >= self.size:
                continue
            block = self._at(memory, pc, True)
            pending.extend(t for _, t in block.transfers() if t is not None)
        return self.graph()

    def graph(self):
        """Keep dynamic destinations unresolved and identify each fetched variant."""
        instructions, edges = [], []
        for pc in sorted(self.blocks):
            for block in self.blocks[pc]:
                instructions.append(block.instruction)
                for n, (kind, dest) in enumerate(block.transfers()):
                    targets = self.blocks.get(dest, ())
                    target = targets[0].instruction.site if len(targets) == 1 else None
                    reason = None if target else "dynamic" if dest is None else f"guard {dest:#x}"
                    edges.append(
                        ir.Edge(
                            source=block.instruction.site,
                            ordinal=n,
                            transfer=kind,
                            target=target,
                            reason=reason,
                            context=(),
                        )
                    )
        revision = sha256(msgspec.json.encode((instructions, edges))).hexdigest()
        return ir.Graph(revision, tuple(instructions), tuple(edges))

    def run(
        self, memory, registers, entry, stop, *, limit, inputs=b"", discover=False, observe=None
    ):
        """Execute on private state with an exact port input stream and instruction bound."""
        if len(memory) != self.size or len(registers) != self.register_bytes:
            raise ValueError("wrong image or register size")
        if not 0 <= entry < self.size or not 0 <= stop < self.size:
            raise ValueError("invalid execution boundary")
        if not 0 <= limit < 0xFFFFFFFE:
            raise ValueError("invalid instruction limit")
        state = _State(self, memory, registers, inputs, observe)
        pc, steps, spent = entry, 0, 0
        while pc != stop:
            if spent >= limit:
                raise TimeoutError(f"instruction limit at {pc:#x}")
            block = self._at(state.memory, pc, discover)
            pc, complete = state.step(block)
            if observe:
                observe(block.instruction.site, None, pc, None)
            steps += complete
            spent += 1
        if next(state.inputs, None) is not None:
            raise ValueError("unused port inputs")
        return Result(pc, bytes(state.reg), bytes(state.memory), tuple(state.ports), steps)

    def mlir(self):
        """Emit guarded execution of the currently lifted variants."""
        return portable_mlir.emit(self)


class Batch:
    """Bind named, single-call states to a flat program for IR BatchExecution."""

    def __init__(self, program, cpu, cases):
        self.program = program
        self.cases = {}
        entries = set()
        driver = sha256()
        for case in cases:
            state = ir.State(case.name, sha256(case.memory).hexdigest())
            if not state.label or state.label in self.cases:
                raise ValueError("expected unique state labels")
            self.cases[state.label] = (state, case)
            entries.add(case.entry)
            driver.update(
                msgspec.json.encode(
                    (case.name, case.entry, case.stop, case.limit, case.registers, case.inputs)
                )
            )
        if not self.cases:
            raise ValueError("empty batch")
        states = tuple(state for state, _ in self.cases.values())
        self.scope = ir.Scope(
            cpu,
            states[0].image,
            states,
            tuple(ir.Entry(ir.Address("m", pc), ()) for pc in sorted(entries)),
            (),
            (),
            "flat",
            "ports",
            driver.hexdigest(),
            "disabled",
            ir.Finite((1,) * len(states)),
        )

    def execute(self, scope, states):
        """Produce observations in requested order. Preserve access keys across variants."""
        if scope != self.scope:
            raise ValueError("batch scope mismatch")
        events = []
        for state in states:
            if state.label not in self.cases:
                raise ValueError("unknown state")
            bound, case = self.cases[state.label]
            if state != bound or sha256(case.memory).hexdigest() != state.image:
                raise ValueError("state image mismatch")

            def observe(site, access, addr, value, label=state.label):
                if access is None:
                    events.append(ir.Event(label, site, "transfer", value=addr))
                else:
                    key = ir.AccessKey(site, access.operation, access.ordinal)
                    events.append(ir.Event(label, site, "address", access=key, value=addr))
                    events.append(ir.Event(label, site, access.direction, access=key, value=value))

            self.program.run(
                case.memory,
                case.registers,
                case.entry,
                case.stop,
                limit=case.limit,
                inputs=case.inputs,
                discover=True,
                observe=observe,
            )
        return tuple(events)

    def snapshot(self):
        """Record all declared calls as observations with their final lifted graph."""
        events = self.execute(self.scope, self.scope.states)
        return ir.Snapshot(
            version=ir.VERSION,
            scope=self.scope,
            graph=self.program.graph(),
            evidence=(ir.Observation(events),),
            results=(),
            correspondence=(),
        )
