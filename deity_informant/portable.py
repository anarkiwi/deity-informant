"""Flat, byte-addressed whole-program lifting from InstructionEffects."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from hashlib import sha256
import operator

import deity_informant_ir as ir
import msgspec

from . import portable_mlir

_BINARY = {
    "INT_ADD": operator.add,
    "INT_SUB": operator.sub,
    "INT_AND": operator.and_,
    "INT_OR": operator.or_,
    "INT_XOR": operator.xor,
    "INT_MULT": operator.mul,
    "INT_EQUAL": operator.eq,
    "INT_NOTEQUAL": operator.ne,
    "INT_LESS": operator.lt,
    "INT_LESSEQUAL": operator.le,
}
_DIRECT = {"BRANCH", "CALL", "CBRANCH"}
_INDIRECT = {"RETURN", "BRANCHIND"}


@dataclass(frozen=True, slots=True)
class Result:
    pc: int
    registers: bytes
    memory: bytes = field(repr=False)
    ports: tuple[tuple[str, int, int], ...]
    steps: int


@dataclass(frozen=True, slots=True)
class Block:
    instruction: ir.Instruction
    code: bytes
    fall: int
    accesses: dict
    scratch: int
    stride: int

    def offset(self, value):
        return value.offset * self.stride if value.space == "u" else value.offset

    def transfers(self):
        """A conditional exit can precede the taken path's stack operations."""
        for op in self.instruction.operations:
            if op.opcode in _DIRECT:
                yield op.opcode.lower(), op.aux
            elif op.opcode in _INDIRECT:
                yield op.opcode.lower(), None
            if op.opcode == "CALL":
                yield "continuation", self.fall
        if self.instruction.operations[-1].opcode == "CBRANCH":
            yield "fall", self.fall


def _window(memory, pc, size, modulus):
    """Code bytes from ``pc``, which wrap at the end of the address space and not of the RAM."""
    return bytes(memory[pc : pc + size]) + bytes(memory[: max(pc + size - modulus, 0)])


def address_bytes(modulus):
    """The width of the value that holds an address."""
    return {1 << 8: 1, 1 << 16: 2, 1 << 24: 4}[modulus]


def _block(ins, data, register_bytes, modulus, stride):
    pc = ins.site.pc.offset
    length = 0
    for span in ins.bytes:
        if span.start != ir.Address("m", (pc + length) % modulus) or span.length < 1:
            raise ValueError("invalid instruction span")
        length += span.length
    if not 0 < length <= len(data):
        raise ValueError("invalid instruction length")
    accesses = {}
    fetched = 0
    for access in ins.accesses:
        if access.direction == "fetch":
            addr = access.address
            if access.width != 1 or addr.space != "c" or addr.offset != (pc + fetched) % modulus:
                raise ValueError("invalid instruction fetch")
            fetched += 1
        elif access.operation in accesses:
            raise ValueError("multiple accesses for a bus operation")
        else:
            accesses[access.operation] = access
    if fetched != length:
        raise ValueError("instruction fetch length mismatch")
    scratch = 0
    defined = set()
    for idx, op in enumerate(ins.operations):
        if op.opcode in _DIRECT and (op.aux is None or not 0 <= op.aux < modulus):
            raise ValueError("missing or invalid transfer destination")
        if op.opcode in _INDIRECT and op.inputs[0].width > address_bytes(modulus):
            raise ValueError("indirect transfer exceeds address width")
        if op.opcode == "INT_CARRY" and op.inputs[0].width != op.inputs[1].width:
            raise ValueError("carry requires equal widths")
        if op.opcode == "CALLOTHER":
            raise NotImplementedError(f"external operation at {pc:#x}")
        if idx < len(ins.operations) - 1 and op.opcode in {"BRANCH", "CALL", "RETURN", "BRANCHIND"}:
            raise ValueError("operation after unconditional transfer")
        if op.opcode in ("LOAD", "STORE"):
            access = accesses.get(idx)
            direction = "read" if op.opcode == "LOAD" else "write"
            if access is None or access.direction != direction:
                raise ValueError("missing or inconsistent bus access")
            value = op.output if op.opcode == "LOAD" else op.inputs[1]
            widest = 2 if access.role == "port" else address_bytes(modulus)
            if (
                access.width != 1
                or access.address != op.inputs[0]
                or (value is not None and value.width != 1)
                or access.address.width > widest
            ):
                raise NotImplementedError("expected a byte bus operation")
        for v in op.inputs:
            if v.space == "u" and not defined.issuperset(
                range(v.offset * stride, v.offset * stride + v.width)
            ):
                raise ValueError("read before temporary definition")
        for v in (*op.inputs, op.output):
            if v is None:
                continue
            if v.width not in (1, 2, 4, 8) or v.space not in ("c", "r", "u"):
                raise NotImplementedError(f"unsupported value {v}")
            if v.offset < 0 or (v.space == "c" and v.offset.bit_length() > 8 * v.width):
                raise ValueError("invalid value offset")
            if v.space == "r" and v.offset + v.width > register_bytes:
                raise ValueError("register outside supplied file")
        dst = op.output
        if dst and dst.space == "c":
            raise ValueError("assignment to constant")
        if dst and dst.space == "u":
            start = dst.offset * stride
            scratch = max(scratch, start + dst.width)
            defined.update(range(start, start + dst.width))
    if not ins.operations or ins.operations[-1].opcode not in _DIRECT | _INDIRECT:
        raise ValueError("missing control transfer")
    return Block(ins, data[:length], (pc + length) % modulus, accesses, scratch, stride)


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
        if self.observe:
            self.site = block.instruction.site
            for access in block.instruction.accesses:
                if access.direction == "fetch":
                    addr = access.address.offset
                    self.observe(self.site, access, addr, self.memory[addr])
        spaces = {"r": self.reg, "u": bytearray(block.scratch)}

        def read(v):
            if v.space == "c":
                return v.offset
            start = block.offset(v)
            return int.from_bytes(spaces[v.space][start : start + v.width], "little")

        for idx, op in enumerate(block.instruction.operations):
            kind, dst = op.opcode, op.output
            args = tuple(map(read, op.inputs))
            if kind in ("CALL", "BRANCH"):
                return op.aux
            if kind in _INDIRECT:
                return args[0] % self.program.modulus
            if kind == "CBRANCH":
                if args[0]:
                    return op.aux
                continue
            if kind == "STORE":
                self.bus(block.accesses[idx], *args)
                continue
            if kind == "LOAD":
                if len(args) > 1 and not args[1]:
                    continue
                result = self.bus(block.accesses[idx], args[0])
                if dst is None:
                    continue
            elif kind in ("COPY", "INT_ZEXT"):
                result = args[0]
            elif kind == "INT_CARRY":
                result = sum(args) >> (8 * op.inputs[0].width)
            elif kind in ("INT_LEFT", "INT_RIGHT"):
                shift = operator.lshift if kind == "INT_LEFT" else operator.rshift
                result = shift(*args) if args[1] < 8 * op.inputs[0].width else 0
            else:
                result = _BINARY[kind](*args)
            value = result % (1 << (8 * dst.width))
            start = block.offset(dst)
            spaces[dst.space][start : start + dst.width] = value.to_bytes(dst.width, "little")
        return block.fall


class Unlifted(ValueError):
    """Execution reached an instruction encoding the program does not hold."""


class Program:
    """A cache of lifted instructions keyed by PC and exact fetched bytes.

    An unknown encoding is decoded only when the caller permits discovery.
    Freeze the known variants for checked replay or MLIR emission.

    The RAM is the first ``memory_bytes`` of the address space, by default all of it. Data
    accesses past it and in the half-open ``volatile`` ranges, such as a machine profile's, go to
    the port bus.
    """

    def __init__(
        self,
        provider: ir.InstructionEffects,
        *,
        register_bytes: int,
        fetch_bytes: int,
        address_bits: int = 16,
        memory_bytes: int | None = None,
        scalar_temporaries: bool = False,
        volatile: tuple[tuple[int, int], ...] = (),
    ):
        self.provider = provider
        self.register_bytes = register_bytes
        self.fetch_bytes = fetch_bytes
        self.stride = 8 if scalar_temporaries else 1
        if address_bits not in (8, 16, 24):
            raise ValueError("invalid address width")
        self.modulus = 1 << address_bits
        self.size = self.modulus if memory_bytes is None else memory_bytes
        if register_bytes < 1 or not 1 <= fetch_bytes <= self.size <= self.modulus:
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
            if _window(memory, pc, len(block.code), self.modulus) == block.code:
                return block
        if not discover:
            raise Unlifted(f"unlifted instruction at {pc:#x}")
        if pc >= self.size:
            raise ValueError(f"execution outside the RAM at {pc:#x}")
        site = ir.Site(ir.Address("m", pc), "flat", len(variants))
        data = _window(memory, pc, self.fetch_bytes, self.modulus)
        ins = self.provider.effects(site, data)
        if ins.site != site:
            raise ValueError("provider changed instruction site")
        block = _block(ins, data, self.register_bytes, self.modulus, self.stride)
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
        pc, steps = entry, 0
        while pc != stop:
            if steps >= limit:
                raise TimeoutError(f"instruction limit at {pc:#x}")
            block = self._at(state.memory, pc, discover)
            pc = state.step(block)
            if observe:
                observe(block.instruction.site, None, pc, None)
            steps += 1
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
