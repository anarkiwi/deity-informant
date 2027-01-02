"""Lower byte-addressed DI instructions to integer MLIR with checked dispatch."""

from .integer_ops import BIN, CMP, SHIFT


def _operands(block, modulus):
    """Constants that are whole operand fields of the code bytes, as ``{value: (its bytes from
    the least significant, offset from the field)}``. A byte any other constant derives from is
    not a field's."""
    pc, fields, derived = block.instruction.site.pc.offset, {}, set()
    for op in block.instruction.operations:
        for v in op.inputs:
            if v.space != "c" or not v.origins:
                continue
            at = tuple((a.offset - pc) % modulus for a in v.origins)
            if (
                len(at) == v.width
                and max(at) - min(at) == v.width - 1
                and sorted(at)
                in (
                    list(at),
                    list(at[::-1]),
                )
            ):
                field = int.from_bytes(bytes(block.code[i] for i in at), "little")
                fields[v] = at, (v.offset - field) % (1 << (8 * v.width))
            else:
                derived.update(at)
    return {v: (at, delta) for v, (at, delta) in fields.items() if derived.isdisjoint(at)}


def _merge(variants, modulus):
    """Group the variants of an instruction that differ only in the values of operand fields,
    as ``(block, {value: field})``, the fields empty for an encoding seen once."""
    groups = {}
    for block in variants:
        operands = _operands(block, modulus)
        free = {i for at, _ in operands.values() for i in at}
        code = tuple(None if i in free else b for i, b in enumerate(block.code))
        ops = tuple(
            (
                op.opcode,
                op.aux,
                op.output,
                tuple((operands.get(v, v), v.width) for v in op.inputs),
                block.accesses[i].role if i in block.accesses else None,
            )
            for i, op in enumerate(block.instruction.operations)
        )
        groups.setdefault((code, ops), []).append((block, operands))
    return [(g[0][0], g[0][1] if len(g) > 1 else {}) for g in groups.values()]


class _Body:
    def __init__(self, program):
        self.program = program
        self.lines = []
        self.memory = f"memref<{program.size}xi8>"
        self.regs = f"memref<{program.register_bytes}xi8>"
        self.modulus = program.modulus
        self.address = address_type(program)
        self.bytes = {}
        self.block = None
        self.fields = {}
        self.open = True
        self.repeats = any(
            op.opcode == "REPEAT"
            for variants in program.blocks.values()
            for block in variants
            for op in block.instruction.operations
        )

    def value(self, text):
        name = f"%v{len(self.lines)}"
        self.lines.append(f"{name} = {text}")
        return name

    def cast(self, name, src, dst):
        if src == dst:
            return name
        op = "extui" if src < dst else "trunci"
        return self.value(f"arith.{op} {name} : i{src} to i{dst}")

    def index(self, offset):
        return self.value(f"arith.constant {offset} : index")

    def literal(self, number, bits):
        return self.value(f"arith.constant {number} : i{bits}")

    def code(self, pc, i):
        at = self.index((pc + i) % self.modulus)
        return self.value(f"memref.load %ram[{at}] : {self.memory}")

    def field(self, pc, v, at, delta):
        """Load an operand from the code. Its instruction can overwrite it, so loads come
        before the body."""
        bits = 8 * v.width
        word = self.cast(self.code(pc, at[0]), 8, bits)
        for i in range(1, v.width):
            part, shift = self.cast(self.code(pc, at[i]), 8, bits), self.literal(8 * i, bits)
            part = self.value(f"arith.shli {part}, {shift} : i{bits}")
            word = self.value(f"arith.ori {word}, {part} : i{bits}")
        if delta:
            word = self.value(f"arith.addi {word}, {self.literal(delta, bits)} : i{bits}")
        return word

    def read(self, v):
        bits = 8 * v.width
        if v in self.fields:
            return self.fields[v]
        if v.space == "c":
            return self.literal(v.offset, bits)
        word = None
        for i in reversed(range(v.width)):
            key = (v.space, self.block.offset(v) + i)
            if key not in self.bytes:
                at = self.index(key[1])
                self.bytes[key] = self.value(f"memref.load %regs[{at}] : {self.regs}")
            part = self.cast(self.bytes[key], 8, bits)
            if word is None:
                word = part
            else:
                shift = self.literal(8, bits)
                word = self.value(f"arith.shli {word}, {shift} : i{bits}")
                word = self.value(f"arith.ori {word}, {part} : i{bits}")
        return word

    def write(self, dst, value):
        bits = dst.width * 8
        for i in range(dst.width):
            if i:
                shift = self.literal(8, bits)
                value = self.value(f"arith.shrui {value}, {shift} : i{bits}")
            byte = self.cast(value, bits, 8)
            self.bytes[dst.space, self.block.offset(dst) + i] = byte
            if dst.space == "r":
                at = self.index(dst.offset + i)
                self.lines.append(f"memref.store {byte}, %regs[{at}] : {self.regs}")

    def wrap(self, value, source):
        """An address within an address space that its type exceeds."""
        if self.modulus < 1 << 24 or (source.space == "c" and source not in self.fields):
            return value
        mask = self.literal(self.modulus - 1, 32)
        return self.value(f"arith.andi {value}, {mask} : i32")

    def bus(self, op, args, access):
        where = op.inputs[0]
        target = "port" if access.role == "port" else None
        addr = self.cast(args[0], where.width * 8, int(self.address[1:]))
        if target is None:
            addr = self.wrap(addr, where)
        if target is None and self.program.volatile:
            fixed = where.space == "c" and where not in self.fields
            device = self.program.device(where.offset) if fixed else None
            target = {True: "port", False: None, None: "bus"}[device]
        if target:
            if op.opcode == "LOAD":
                return self.value(f"func.call @{target}_read({addr}) : ({self.address}) -> i8")
            self.lines.append(
                f"func.call @{target}_write({addr}, {args[1]}) : ({self.address}, i8) -> ()"
            )
        else:
            at = self.value(f"arith.index_castui {addr} : {self.address} to index")
            if op.opcode == "LOAD":
                return self.value(f"memref.load %ram[{at}] : {self.memory}")
            self.lines.append(f"memref.store {args[1]}, %ram[{at}] : {self.memory}")
        return None

    def integer(self, op, args):
        kind = op.opcode
        bits = op.inputs[0].width * 8
        result = op.output.width * 8
        if kind in ("COPY", "INT_ZEXT"):
            return self.cast(args[0], bits, result)
        left, right = args
        other = op.inputs[1].width * 8
        if kind in SHIFT:
            limit = self.literal(bits, other)
            valid = self.value(f"arith.cmpi ult, {right}, {limit} : i{other}")
            right = self.cast(right, other, bits)
            shifted = self.value(f"arith.{SHIFT[kind]} {left}, {right} : i{bits}")
            zero = self.literal(0, bits)
            value = self.value(f"arith.select {valid}, {shifted}, {zero} : i{bits}")
        else:
            width = max(bits, other, result) if kind in BIN else max(bits, other)
            left, right = self.cast(left, bits, width), self.cast(right, other, width)
            bits = width
            if kind in CMP or kind == "INT_CARRY":
                if kind == "INT_CARRY":
                    right = self.value(f"arith.addi {left}, {right} : i{bits}")
                    left, right = right, left
                pred = CMP.get(kind, "ult")
                value = self.value(f"arith.cmpi {pred}, {left}, {right} : i{bits}")
                bits = 1
            else:
                value = self.value(f"arith.{BIN[kind]} {left}, {right} : i{bits}")
        return self.cast(value, bits, result)

    def condition(self, arg, v):
        bits = 8 * v.width
        zero = self.literal(0, bits)
        return self.value(f"arith.cmpi ne, {arg}, {zero} : i{bits}")

    def direct(self, pc):
        target = self.literal(pc, 32)
        self.lines.append(f"func.return {target} : i32")
        self.open = False

    def exit(self, test, target):
        """Leave the step for ``target`` where ``test`` holds."""
        label = len(self.lines)
        self.lines.extend([f"cf.cond_br {test}, ^taken{label}, ^next{label}", f"^taken{label}:"])
        self.direct(target)
        self.lines.append(f"^next{label}:")
        self.open = True

    def join(self, line, test, before):
        """Close a skip that left at ``line`` with the cached bytes ``before``. A byte that the
        skipped operations changed arrives as a block argument, and one they first read or
        assigned is read again."""
        label = f"^join{line}"
        if not self.open:
            self.bytes = before
            self.lines[line] = f"cf.cond_br {test}, {label}, ^into{line}"
            self.lines.append(f"{label}:")
        else:
            changed = [k for k, name in before.items() if self.bytes.get(k, name) != name]
            kept = {k: name for k, name in before.items() if k in self.bytes}
            types = ", ".join(["i8"] * len(changed))
            skipped = ", ".join(before[k] for k in changed)
            arrived = ", ".join(self.bytes[k] for k in changed)
            names = [f"%j{line}_{n}" for n in range(len(changed))]
            params = ", ".join(f"{name}: i8" for name in names)
            passing = f"({skipped} : {types})" if changed else ""
            self.lines[line] = f"cf.cond_br {test}, {label}{passing}, ^into{line}"
            self.lines.append(f"cf.br {label}" + (f"({arrived} : {types})" if changed else ""))
            self.lines.append(f"{label}({params}):" if changed else f"{label}:")
            self.bytes = kept | dict(zip(changed, names))
        self.open = True

    def body(self, block, operands):
        self.block = block
        self.bytes = {}
        self.open = True
        pc = block.instruction.site.pc.offset
        self.fields = {v: self.field(pc, v, *where) for v, where in operands.items()}
        joins = {}
        for i, op in enumerate(block.instruction.operations):
            for skip in joins.pop(i, ()):
                self.join(*skip)
            args = [self.read(v) for v in op.inputs]
            kind = op.opcode
            if kind in ("BRANCH", "CALL"):
                self.direct(op.aux)
                continue
            if kind in ("RETURN", "BRANCHIND", "CALLIND"):
                target = self.cast(args[0], 8 * op.inputs[0].width, 32)
                target = self.wrap(target, op.inputs[0])
                self.lines.append(f"func.return {target} : i32")
                self.open = False
                continue
            if kind == "CBRANCH":
                self.exit(self.condition(args[0], op.inputs[0]), op.aux)
                continue
            if kind == "REPEAT":
                self.exit(self.condition(args[0], op.inputs[0]), pc + 2 * unknown(self.program))
                continue
            if kind == "SKIP":
                test = self.condition(args[0], op.inputs[0])
                line = len(self.lines)
                self.lines.extend(["", f"^into{line}:"])
                joins.setdefault(i + 1 + op.aux, []).append((line, test, dict(self.bytes)))
                continue
            if kind in ("LOAD", "STORE"):
                predicated = kind == "LOAD" and len(args) == 2
                if predicated:
                    test = self.condition(args[1], op.inputs[1])
                    label = len(self.lines)
                    self.lines.extend(
                        [f"cf.cond_br {test}, ^read{label}, ^next{label}", f"^read{label}:"]
                    )
                value = self.bus(op, args, block.accesses[i])
                if predicated:
                    self.lines.extend([f"cf.br ^next{label}", f"^next{label}:"])
            else:
                value = self.integer(op, args)
            if op.output is not None:
                self.write(op.output, value)
        if self.open:
            self.direct(block.fall)

    def guarded(self, pc, variants):
        merged = _merge(variants, self.modulus)
        for n, (block, operands) in enumerate(merged):
            free = {i for at, _ in operands.values() for i in at}
            label = f"v{pc}_{n}"
            self.lines.append(f"^{label}:")
            matches = None
            for i, expected in enumerate(block.code):
                if i in free:
                    continue
                byte = self.code(pc, i)
                constant = self.literal(expected, 8)
                equal = self.value(f"arith.cmpi eq, {byte}, {constant} : i8")
                matches = (
                    equal if matches is None else self.value(f"arith.andi {matches}, {equal} : i1")
                )
            miss = f"v{pc}_{n+1}" if n + 1 < len(merged) else "unknown"
            self.lines.extend([f"cf.cond_br {matches}, ^body{label}, ^{miss}", f"^body{label}:"])
            self.body(block, operands)


def unknown(program):
    """What a step returns for a PC without a lifted instruction. Twice this is added to the
    PC of an instruction that a REPEAT suspends."""
    return max(program.modulus, 1 << 16)


def address_type(program):
    """The integer type of a bus address and a PC."""
    return "i16" if program.modulus <= 1 << 16 else "i32"


def _bus(program, code):
    """The accesses ``code`` calls whose address decides between RAM and a device."""
    if "@bus_" not in code:
        return ""
    memory, address = f"memref<{program.size}xi8>", address_type(program)
    wide, widen = "%address", []
    if address != "i32":
        wide, widen = "%wide", [f"%wide = arith.extui %address : {address} to i32"]
    tests, found = [], None
    for n, (lo, hi) in enumerate(program.volatile):
        tests += [
            f"%lo{n} = arith.constant {lo} : i32",
            f"%hi{n} = arith.constant {hi} : i32",
            f"%above{n} = arith.cmpi uge, {wide}, %lo{n} : i32",
            f"%below{n} = arith.cmpi ult, {wide}, %hi{n} : i32",
            f"%in{n} = arith.andi %above{n}, %below{n} : i1",
        ]
        if found:
            tests.append(f"%any{n} = arith.ori {found}, %in{n} : i1")
        found = f"%any{n}" if found else f"%in{n}"
    decode = "\n    ".join(
        [
            *widen,
            *tests,
            f"cf.cond_br {found}, ^device, ^memory",
        ]
    )
    at = f"""%ram = memref.get_global @ram : {memory}
    %at = arith.index_castui %address : {address} to index"""
    read = f"""func.func private @bus_read(%address: {address}) -> i8 {{
    {decode}
  ^device:
    %input = func.call @port_read(%address) : ({address}) -> i8
    func.return %input : i8
  ^memory:
    {at}
    %byte = memref.load %ram[%at] : {memory}
    func.return %byte : i8
  }}"""
    write = f"""func.func private @bus_write(%address: {address}, %value: i8) {{
    {decode}
  ^device:
    func.call @port_write(%address, %value) : ({address}, i8) -> ()
    func.return
  ^memory:
    {at}
    memref.store %value, %ram[%at] : {memory}
    func.return
  }}"""
    helpers = {"@bus_read(": read, "@bus_write(": write}
    return "\n  ".join(text for name, text in helpers.items() if name in code)


def emit(program):
    """Return an MLIR module. The host supplies RAM, registers and port callbacks."""
    b = _Body(program)
    cases = ["default: ^unknown"] + [f"{pc}: ^v{pc}_0" for pc in sorted(program.blocks)]
    for pc in sorted(program.blocks):
        b.guarded(pc, program.blocks[pc])
    code = "\n    ".join(b.lines)
    address, miss = b.address, unknown(program)
    wide = address == "i32"
    narrow = "" if wide else f"%next = arith.trunci %target : i32 to {address}"
    following = "%target" if wide else "%next"
    count, counted, carried, again, start = "%count = arith.subi %fuel, %left : i32", "", "", "", ""
    if b.repeats:
        following = "%plain" if wide else "%next"
        narrow = f"""%repeat = arith.constant {2 * miss} : i32
    %suspended = arith.cmpi uge, %target, %repeat : i32
    %back = arith.select %suspended, %repeat, %zero : i32
    %plain = arith.subi %target, %back : i32
    %finished = arith.select %suspended, %zero, %one : i32
    %total = arith.addi %count, %finished : i32
    {narrow.replace("%target", "%plain")}"""
        count, counted, carried, again, start = "", ", %count: i32", ", i32", ", %total", ", %zero"
    return f"""module {{
  memref.global @ram : {b.memory} = dense<0>
  memref.global @regs : {b.regs} = dense<0>
  func.func private @port_read({address}) -> i8
  func.func private @port_write({address}, i8)
  {_bus(program, code)}
  func.func @di_step(%pc: {address}) -> i32 {{
    %ram = memref.get_global @ram : {b.memory}
    %regs = memref.get_global @regs : {b.regs}
    cf.switch %pc : {address}, [{', '.join(cases)}]
    ^unknown:
    %miss = arith.constant {miss} : i32
    func.return %miss : i32
    {code}
  }}
  func.func @di_run(%entry: {address}, %stop: {address}, %fuel: i32) -> i32 {{
    %zero = arith.constant 0 : i32
    %one = arith.constant 1 : i32
    %limit = arith.constant {miss} : i32
    cf.br ^loop(%entry, %fuel{start} : {address}, i32{carried})
  ^loop(%pc: {address}, %left: i32{counted}):
    %done = arith.cmpi eq, %pc, %stop : {address}
    cf.cond_br %done, ^success, ^check
  ^success:
    {count}
    func.return %count : i32
  ^check:
    %empty = arith.cmpi eq, %left, %zero : i32
    cf.cond_br %empty, ^timeout, ^step
  ^timeout:
    %exhausted = arith.constant -1 : i32
    func.return %exhausted : i32
  ^step:
    %target = func.call @di_step(%pc) : ({address}) -> i32
    %unknown = arith.cmpi eq, %target, %limit : i32
    {narrow}
    %less = arith.subi %left, %one : i32
    cf.cond_br %unknown, ^deopt, ^loop({following}, %less{again} : {address}, i32{carried})
  ^deopt:
    %unlifted = arith.constant -2 : i32
    func.return %unlifted : i32
  }}
}}"""
