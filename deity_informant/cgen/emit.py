"""A whole-program lift as MLIR over ``func``/``cf``/``arith``/``memref``.

Each lifted function is a private ``func.func`` taking and returning the register file; its
registers, stack slots and block-crossing temporaries are ``alloca`` s for ``mem2reg``. Memory
is the global ``@M``; volatile accesses, traps and code checks call external functions. A call
of a function called from more than one site (with run facts, or from more than one in the
program without them) is ``no_inline``, unless the function holds the return address its call
hands it (a continuation function): it is specialized to each.
"""

from __future__ import annotations

from collections import Counter
from functools import partial

from deity_informant_6502.call_layout import ENTRY_FLAGS, ENTRY_SP, INITIAL, REGS, SP
from deity_informant_6502.isa import REGISTER_NAMES
from deity_informant_analysis import masks

from deity_informant_emitc import locations as locs
from .._native import NREG  # pylint: disable=import-error
from ..integer_ops import BIN, CMP, SHIFT, ty

BOOL = {"BOOL_AND": "andi", "BOOL_OR": "ori"}
EXTERNS = {
    "io_read": "(i16) -> i8",
    "io_write": "(i16, i8) -> ()",
    "trap": "(i16) -> ()",
    "codechk": "(i16, i8) -> i8",
}
#: Entry register values besides ``A`` (index: value; others 0): ``SP`` below the return address.
EXIT_THRESHOLD = len(INITIAL)
ENTRY_REGS = {SP: ENTRY_SP, EXIT_THRESHOLD: INITIAL[SP]}
#: The first register past the register file: a function's stack slots, carries and lanes.
NSLOT = NREG
#: The register holding an instance function's copy index.
KREG = 4
#: The first register past the stack slots: a scratch byte at address ``a`` is ``SCRATCH + a``.
SCRATCH = 0x10000


def _key(v):
    return ("r", v[1]) if v[0] == "r" else ("u", v[1], v[2])


class Body:  # pylint: disable=too-many-instance-attributes
    """One lifted function as the MLIR text of a private ``func.func``."""

    def __init__(self, fn, name, ctx):
        self.fn, self.name, self.ctx = fn, name, ctx
        self.fi = ctx.names.index(name)
        self.lines, self.n, self.env, self.block_id, self.pc = [], 0, {}, 0, 0
        self.node = 0
        self.copies = {q: row for row in fn.get("copy_pcs", ()) for q in row if q}
        self.cells = {("r", r): s for r, s in ctx.regfile}
        for b in fn["blocks"]:
            defined = set()
            for op in b["ops"]:
                for v in filter(None, op[2]):
                    if v[0] == "r" or (v[0] == "u" and _key(v) not in defined):
                        self.cells[_key(v)] = v[2]
                if op[1]:
                    if op[1][0] == "r":
                        self.cells[_key(op[1])] = op[1][2]
                    defined.add(_key(op[1]))
        self.order = sorted(self.cells, key=lambda k: tuple(map(str, k)))

    def new(self):
        """A fresh SSA name."""
        self.n += 1
        return f"%v{self.n}"

    def put(self, text):
        """Append an operation line, located at the instruction it is emitted for and the
        lift node holding it (function and plan node)."""
        loc = f" loc({locs.address(self.pc, locs.encode(self.fi,self.node),4)})" if self.pc else ""
        self.lines.append(f"    {text}{loc}")

    def op(self, text):
        """Append ``text`` as an operation with a result; its name."""
        name = self.new()
        self.put(f"{name} = {text}")
        return name

    def const(self, value, size):
        """An ``arith.constant`` of ``size`` bytes."""
        return self.op(f"arith.constant {value & (1 << 8 * size) - 1} : {ty(size)}")

    def fit(self, val, have, want):
        """``val`` of ``have`` bytes as ``want`` bytes, truncated or zero-extended."""
        if have == want:
            return val
        kind = "trunci" if have > want else "extui"
        return self.op(f"arith.{kind} {val} : {ty(have)} to {ty(want)}")

    @staticmethod
    def cell(key):
        """The SSA name of a cell's ``alloca``."""
        return "%c_" + "_".join(map(str, key))

    def read(self, v):
        """The value of varnode ``v``."""
        if v[0] == "c":
            return self.const(v[1], v[2])
        if v[0] == "k":
            at = self.op(f"arith.constant {v[1]} : index")
            return self.op(f"memref.load %G[{at}] : memref<{self.ctx.symbols}xi8>")
        if _key(v) not in self.cells:
            return self.env[_key(v)]
        return self.op(f"memref.load {self.cell(_key(v))}[] : memref<{ty(v[2])}>")

    def write(self, v, val):
        """Assign ``val`` to output varnode ``v``."""
        if _key(v) not in self.cells:
            self.env[_key(v)] = val
            return
        self.put(f"memref.store {val}, {self.cell(_key(v))}[] : memref<{ty(v[2])}>")

    def regs(self):
        """The register file's current values."""
        return [self.read(["r", r, s]) for r, s in self.ctx.regfile]

    def ret(self):
        """Return the register file."""
        self.put(f"func.return {', '.join(self.regs())} : {self.ctx.types}")

    def index(self, addr, k):
        """The ``index`` of the byte ``k`` above the 16-bit address value ``addr``."""
        if k:
            addr = self.op(f"arith.addi {addr}, {self.const(k, 2)} : i16")
        return self.op(f"arith.index_castui {addr} : i16 to index")

    @staticmethod
    def volatile(op):
        """Whether access ``op`` may be volatile."""
        return op[3] in ("volatile", "bus_read", "bus_write")

    def space(self, op):
        """What access ``op`` that may be volatile reaches there (``Below.space``): a device
        where the program uses no RAM below one."""
        if self.ctx.below is None:
            return "io"
        return self.ctx.below.space(self.copies.get(op[4], [op[4]]))

    def within(self, val, size, runs):
        """Whether the ``size``-byte ``val`` lies in one of ``runs`` ``[(start, length)]``."""
        hit = self.op("arith.constant 0 : i1")
        for lo, n in runs:
            off = self.op(f"arith.subi {val}, {self.const(lo, size)} : {ty(size)}")
            inside = self.op(f"arith.cmpi ule, {off}, {self.const(n - 1, size)} : {ty(size)}")
            hit = self.op(f"arith.ori {hit}, {inside} : i1")
        return hit

    def unmapped(self, op):
        """Trap where access ``op`` takes a volatile address the port is not proven to give to
        the device or to the RAM below it; the access goes on in a new block."""
        hit = self.within(self.read(op[2][0]), 2, [(lo, hi - lo) for lo, hi in self.ctx.volatile])
        if op[1] is None and op[0] == "LOAD" and (*op[2], None)[1]:
            made = self.truth(self.read(op[2][1]), op[2][1][2])
            hit = self.op(f"arith.andi {hit}, {made} : i1")
        label = f"^b{self.block_id}_u{self.n}"
        self.put(f"cf.cond_br {hit}, {label}, {label}j")
        self.lines.append(f"  {label}:")
        self.trap(("unmapped", op[4]), op[:5])
        self.lines.append(f"  {label}j:")

    def mapped(self):
        """Whether the port, read where it runs, maps the devices in."""
        port, at = self.ctx.below.port, []
        for cell in (port.data, port.dir):
            idx = self.op(f"arith.index_castui {self.const(cell, 2)} : i16 to index")
            at.append(self.op(f"memref.load %M[{idx}] : memref<65536xi8>"))
        pulled = self.op(f"arith.xori {at[1]}, {self.const(0xFF, 1)} : i8")
        value = self.op(f"arith.ori {at[0]}, {pulled} : i8")
        value = self.op(f"arith.andi {value}, {self.const(port.mask, 1)} : i8")
        return self.within(value, 1, masks.runs(masks.mask(at=sorted(port.io), size=65536)))

    def either(self, device, ram, res=""):
        """``device()`` where the port maps the devices in, else ``ram()``: one value of type
        ``res`` of the two, where given."""
        label = f"^b{self.block_id}_m{self.n}"
        self.put(f"cf.cond_br {self.mapped()}, {label}, {label}r")
        for name, access in ((label, device), (f"{label}r", ram)):
            self.lines.append(f"  {name}:")
            got = access()
            self.put(f"cf.br {label}j" + (f"({got} : {res})" if res else ""))
        out = self.new() if res else None
        self.lines.append(f"  {label}j" + (f"({out}: {res}):" if res else ":"))
        return out

    def byte_at(self, at, k):
        """The ``k``-th byte of the access at address varnode ``at`` where ``at`` is a
        constant: a scratch byte's register, else None (memory's)."""
        a = (at[1] + k) & 0xFFFF if at[0] == "c" else None
        if a in self.ctx.scratch:
            return ["r", SCRATCH + a, 1]
        return None

    def load(self, op):
        """The value of a ``LOAD``: ``size`` bytes, least significant first."""
        out, addr = op[1], self.read(op[2][0])
        if self.volatile(op):
            assert out[2] == 1, op
            space, device = self.space(op), partial(self.device, addr)
            if space == "io":
                return device()
            if space == "either":
                return self.either(device, partial(self.byte, addr), "i8")
        val = None
        for k in range(out[2]):
            reg = self.byte_at(op[2][0], k)
            if reg is not None:
                byte = self.read(reg)
            else:
                byte = self.byte(addr, k)
            part = self.fit(byte, 1, out[2])
            if k:
                sh = self.const(8 * k, out[2])
                part = self.op(f"arith.shli {part}, {sh} : {ty(out[2])}")
                part = self.op(f"arith.ori {val}, {part} : {ty(out[2])}")
            val = part
        return val

    def store(self, op):
        """A ``STORE``: bytes least significant first."""
        addr, val = op[2]
        a, value = self.read(addr), self.read(val)
        if self.volatile(op):
            assert val[2] == 1, op
            space, device = self.space(op), partial(self.device, a, value, bus=op[3] == "bus_write")
            if space == "io":
                device()
                return
            if space == "either":
                self.either(device, partial(self.keep, a, value))
                return
        for k in range(val[2]):
            part = value
            if k:
                sh = self.const(8 * k, val[2])
                part = self.op(f"arith.shrui {value}, {sh} : {ty(val[2])}")
            part = self.fit(part, val[2], 1)
            reg = self.byte_at(addr, k)
            if reg is not None:
                self.write(reg, part)
                continue
            self.keep(a, part, k)

    def device(self, addr, value=None, *, bus=False):
        """The device's byte at ``addr``, or the write of ``value`` to it."""
        role = " {di.bus = true}" if bus else ""
        if value is None:
            return self.op(f"func.call @io_read({addr}){role} : (i16) -> i8")
        return self.put(f"func.call @io_write({addr}, {value}){role} : (i16, i8) -> ()")

    def byte(self, addr, k=0):
        """The byte of memory ``k`` past ``addr``."""
        at = self.index(addr, k)
        return self.op(f"memref.load %M[{at}] : memref<65536xi8>")

    def keep(self, addr, value, k=0):
        """The store of ``value`` to memory ``k`` past ``addr``."""
        self.put(f"memref.store {value}, %M[{self.index(addr, k)}] : memref<65536xi8>")

    def dummy(self, op):
        """A throw-away read: an ``io_read`` when kept, made when its predicate is nonzero."""
        if op[3] not in ("bus_read", "volatile") or not self.ctx.keep_dummy:
            return
        space = self.space(op)
        if space not in ("io", "either"):
            return
        made = partial(self.device, self.read(op[2][0]), bus=op[3] == "bus_read")
        if space == "either":
            made = partial(self.either, made, lambda: None)
        pred = (*op[2], None)[1]
        if pred is None:
            made()
            return
        cond, label = self.truth(self.read(pred), pred[2]), f"^b{self.block_id}_r{self.n}"
        self.put(f"cf.cond_br {cond}, {label}, {label}j")
        self.lines.append(f"  {label}:")
        made()
        self.put(f"cf.br {label}j")
        self.lines.append(f"  {label}j:")

    def truth(self, val, size):
        """``val != 0`` as ``i1``."""
        return self.op(f"arith.cmpi ne, {val}, {self.const(0, size)} : {ty(size)}")

    def shift(self, name, vals, wide):
        """``a`` shifted by ``b`` at ``wide`` bytes; zero once ``b`` reaches the width."""
        (a, sa), (b, sb) = vals
        a, b = self.fit(a, sa, wide), self.fit(b, sb, wide)
        raw = self.op(f"arith.{SHIFT[name]} {a}, {b} : {ty(wide)}")
        ok = self.op(f"arith.cmpi ult, {b}, {self.const(8 * wide, wide)} : {ty(wide)}")
        return self.op(f"arith.select {ok}, {raw}, {self.const(0, wide)} : {ty(wide)}")

    def flag(self, cond, w):
        """The ``i1`` ``cond`` as a ``w``-byte 0 or 1."""
        return self.op(f"arith.extui {cond} : i1 to {ty(w)}")

    def value(self, op):  # pylint: disable=too-many-return-statements
        """The value of a pure op, ``out`` bytes wide, each operand at its own width."""
        name, w, ins = op[0], op[1][2], op[2]
        vals = [(self.read(v), v[2]) for v in ins if v]
        a, sa = vals[0]
        if name in ("COPY", "INT_ZEXT"):
            return self.fit(a, sa, w)
        if name in BIN or name in CMP:
            wide = max(s for _, s in vals) if name in CMP else max(w, *(s for _, s in vals))
            x, y = (self.fit(v, s, wide) for v, s in vals)
            if name in CMP:
                return self.flag(self.op(f"arith.cmpi {CMP[name]}, {x}, {y} : {ty(wide)}"), w)
            return self.fit(self.op(f"arith.{BIN[name]} {x}, {y} : {ty(wide)}"), wide, w)
        if name in SHIFT:
            wide = max(w, sa)
            return self.fit(self.shift(name, vals, wide), wide, w)
        if name in BOOL:
            x, y = (self.truth(v, s) for v, s in vals)
            return self.flag(self.op(f"arith.{BOOL[name]} {x}, {y} : i1"), w)
        if name == "BOOL_NEGATE":
            return self.flag(self.op(f"arith.cmpi eq, {a}, {self.const(0, sa)} : {ty(sa)}"), w)
        if name == "INT_CARRY":
            t = self.op(f"arith.addi {a}, {vals[1][0]} : {ty(sa)}")
            return self.flag(self.op(f"arith.cmpi ult, {t}, {a} : {ty(sa)}"), w)
        a = self.fit(a, sa, w)
        if name == "INT_NEGATE":
            return self.op(f"arith.xori {a}, {self.const(-1, w)} : {ty(w)}")
        if name == "INT_2COMP":
            return self.op(f"arith.subi {self.const(0, w)}, {a} : {ty(w)}")
        if name == "SUBPIECE":
            sh = [(vals[0][0], sa), (self.const(8 * ins[1][1], 1), 1)]
            return self.fit(self.shift("INT_RIGHT", sh, sa), sa, w)
        raise ValueError(name)

    def trap(self, key, op):
        """Call ``trap`` with the canonical index of ``key`` and return poison: ``trap``
        does not return, so the registers it leaves are dead. What ``op`` stands for
        (``fn["whys"]`` of its tag) joins the key's ``ctx.whys``."""
        k = self.ctx.traps.setdefault(key, len(self.ctx.traps))
        whys = self.ctx.whys.setdefault(key, [])
        for j in exits(self.fn, op):
            if (self.fi, j) not in whys:
                whys.append((self.fi, j))
        self.put(f"func.call @trap({self.const(k, 2)}) : (i16) -> ()")
        vals = [self.op(f"ub.poison : {ty(s)}") for _, s in self.ctx.regfile]
        self.put(f"func.return {', '.join(vals)} : {self.ctx.types}")

    def block(self, i):  # pylint: disable=too-many-branches
        """Emit block ``i``; a mid-block ``CBRANCH`` continues in a new block."""
        self.env, part, self.block_id = {}, 0, i
        self.lines.append(f"  ^b{i}:")
        blk = self.fn["blocks"][i]
        for j, (op, self.node) in enumerate(
            zip(blk["ops"], blk.get("nodes") or [i] * len(blk["ops"]))
        ):
            name, self.pc = op[0], op[4] if len(op) > 4 else 0
            if self.pc in self.ctx.dead:
                # An instruction the run facts show no copy of ran: it traps before any effect.
                return self.trap(("unrun", self.pc, None), op)
            if name in ("LOAD", "STORE") and self.volatile(op) and self.space(op) is None:
                if name == "STORE" or op[1] or self.ctx.keep_dummy:
                    self.unmapped(op)
            if name == "CBRANCH":
                cond = self.truth(self.read(op[2][0]), op[2][0][2])
                part += 1
                self.put(f"cf.cond_br {cond}, ^b{op[3]}, ^b{i}_{part}")
                self.lines.append(f"  ^b{i}_{part}:")
            elif name == "BRANCH":
                return self.put(f"cf.br ^b{op[3]}")
            elif name == "RETURN":
                return self.ret()
            elif name == "BRANCHIND":
                return self.switch(op, i)
            elif name == "CALL":
                self.call(op[3])
            elif name == "CALLOTHER" and op[3] == "codechk":
                a, v = (self.read(x) for x in op[2] if x)
                self.write(op[1], self.op(f"func.call @{op[3]}({a}, {v}) : {EXTERNS[op[3]]}"))
            elif name == "CALLOTHER":
                pc = op[2][0]
                unrun = [self.fn["whys"][j] for j in exits(self.fn, op)]
                if unrun and all(w["kind"] == "unrun" for w in unrun):
                    # A path to an instruction that never ran: one trap per edge.
                    return self.trap(("unrun", unrun[0]["at"], unrun[0].get("from")), op)
                if pc[0] == "c":
                    return self.trap(("deopt", pc[1]), op)
                # A deopt of an instance function: the copy's start, one trap for all copies.
                return self.trap(("deopt", self.fn["blocks"][i]["pc"], self.fn["pc"]), op)
            elif name == "STORE":
                self.store(op)
            elif op[1] is None:
                self.dummy(op)
            else:
                val = self.load(op) if name == "LOAD" else self.value(op)
                copied = blk["copied_to"][j] if "copied_to" in blk else None
                self._destination(op[1], val, copied)
                self.write(op[1], val)
        if i + 1 < len(self.fn["blocks"]):
            return self.put(f"cf.br ^b{i + 1}")
        return self.ret()

    def call(self, callee):
        """A ``CALL``: the register file through the callee, which leaves each register it
        may not write (its ``maydef``) the caller's own value."""
        args, t = self.regs(), self.ctx.types
        res = self.new()
        name = self.ctx.names[callee]
        sites = max(self.ctx.sites[callee], self.ctx.funcs[callee].get("sites", 0))
        keep = sites > 1 and not self.ctx.funcs[callee].get("continuation")
        # An instance call is no instruction's: its site (its copy's entry) is an attribute.
        site = self.pc if self.ctx.funcs[callee].get("copies") else None
        attrs = ["no_inline"] * keep + [f"site = {site} : i32"] * bool(site)
        attr = f" {{{', '.join(attrs)}}}" if attrs else ""
        pc, self.pc = self.pc, 0 if site else self.pc
        self.put(f"{res}:{len(args)} = func.call @{name}({', '.join(args)}){attr} : ({t}) -> ({t})")
        self.pc = pc
        maydef = self.ctx.funcs[callee].get("maydef")
        for j, (r, s) in enumerate(self.ctx.regfile):
            if maydef is None or r >= NREG or r in maydef:
                self.write(["r", r, s], f"{res}#{j}")

    def switch(self, op, i):
        """A ``BRANCHIND`` dispatching on its table; a trap otherwise, unless the table is
        closed (holds every target), when its last case is the default."""
        target, t = self.read(op[2][0]), ty(op[2][0][2])
        table = self.fn["tables"][op[3]]
        if op[3] in self.fn.get("closed", ()) and table:
            cases = "".join(f", {pc}: ^b{blk}" for pc, blk in table[:-1])
            return self.put(f"cf.switch {target} : {t}, [default: ^b{table[-1][1]}{cases}]")
        cases = "".join(f", {pc}: ^b{blk}" for pc, blk in table)
        self.put(f"cf.switch {target} : {t}, [default: ^b{i}_d{cases}]")
        self.lines.append(f"  ^b{i}_d:")
        return self.trap(("ind", self.fn["blocks"][i]["pc"], self.fn["pc"], i), op)

    def _destination(self, out, value, copied):
        """Keep the destination on a register's defining operation through promotion."""
        slot = out[1] if out[0] == "r" else copied
        if not self.pc or slot not in REGISTER_NAMES or not self.lines:
            return
        text, loc, origin = self.lines[-1].rpartition(" loc(")
        prefix = f"    {value} = "
        if loc and text.startswith(prefix):
            kind = text[len(prefix) :].partition(" ")[0]
            if kind != "arith.constant":
                self.lines[-1] = f'{text} loc({locs.encode("register",slot,kind)}({origin})'

    def emit(self):
        """The MLIR text of the function."""
        body = []
        for i in range(len(self.fn["blocks"])):
            self.block(i)
            body += self.lines
            self.lines = []
        params = ", ".join(f"%p{j}: {ty(s)}" for j, (_, s) in enumerate(self.ctx.regfile))
        head = [f"  func.func private @{self.name}({params}) -> ({self.ctx.types}) {{"]
        head.append("    %M = memref.get_global @M : memref<65536xi8>")
        if self.ctx.symbols:
            head.append(f"    %G = memref.get_global @G : memref<{self.ctx.symbols}xi8>")
        head += [
            f"    {self.cell(k)} = memref.alloca() : memref<{ty(self.cells[k])}>"
            for k in self.order
        ]
        head.append("    %z = arith.constant 0 : i8")
        init = {r: f"%p{j}" for j, (r, _) in enumerate(self.ctx.regfile)}
        for k in self.order:
            if k[0] == "r":
                t = ty(self.cells[k])
                head.append(
                    f"    memref.store {init.get(k[1], '%z')}, {self.cell(k)}[] : memref<{t}>"
                )
        return head + ["    cf.br ^b0"] + body + ["  }"]


def ops(fn):
    """The ops of lifted function ``fn``, block by block."""
    return (op for b in fn["blocks"] for op in b["ops"])


def exits(fn, op):
    """The indices into ``fn["whys"]`` of the guards op ``op`` of ``fn`` leaves by."""
    return fn.get("exits", [])[op[5]] if len(op) > 5 else ()


def names(funcs):
    """The MLIR name of each of ``funcs``: ``f<j>`` by ascending entry PC."""
    rank = sorted(range(len(funcs)), key=lambda i: funcs[i]["pc"])
    out = [""] * len(funcs)
    for j, i in enumerate(rank):
        out[i] = f"f{j}"
    return out


def procedures(funcs):
    """The names of ``funcs`` the program without the run facts calls from two or more sites
    (``sites``), but continuation functions: they stay functions where the code that ran
    calls them from one."""
    return {
        n
        for n, fn in zip(names(funcs), funcs)
        if fn.get("sites", 0) > 1 and not fn.get("continuation")
    }


class Context:  # pylint: disable=too-few-public-methods
    """What the functions of one program share: the register file, names and traps."""

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def __init__(
        self, funcs, keep_dummy, symbols, scratch=frozenset(), dead=frozenset(), below=None
    ):
        sizes = {r: {2 if r == EXIT_THRESHOLD else 1} for r in (REGS["a"], *ENTRY_REGS)}
        sizes.update({SCRATCH + a: {1} for a in scratch})
        for fn in funcs:
            for op in ops(fn):
                for v in filter(None, [op[1], *op[2]]):
                    if v[0] == "r" and v[1] < NSLOT:
                        sizes.setdefault(v[1], set()).add(v[2])
        assert all(len(s) == 1 for s in sizes.values()), sizes
        self.regfile = [(r, next(iter(s))) for r, s in sorted(sizes.items())]
        self.types = ", ".join(ty(s) for _, s in self.regfile)
        self.names = names(funcs)
        self.traps, self.keep_dummy, self.symbols, self.funcs = {}, keep_dummy, symbols, funcs
        self.whys, self.scratch, self.dead = {}, frozenset(scratch), frozenset(dead)
        self.below, self.volatile = below or (None, ())
        if self.below is not None:
            self.dead |= self.below.stops
        self.sites = Counter(op[3] for fn in funcs for op in ops(fn) if op[0] == "CALL")


# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def emit(funcs, entries, keep_dummy, symbols, scratch=frozenset(), dead=frozenset(), below=None):
    """The MLIR module of lifted ``funcs`` (sorted by entry PC), ``{trap key: index}``,
    ``{trap key: [(function index, index into its "whys")]}``, what each trap stands for, and
    the register file ``[(slot, size)]`` the functions pass.

    ``entries`` are ``(pc, name)``; ``keep_dummy`` keeps throw-away reads as ``io_read`` s;
    a varnode ``["k", j, 1]`` reads element ``j`` of ``@G``, the ``symbols`` constants the
    ``.h`` names, which no pass folds; a byte of ``scratch``, which every access takes at a
    constant address and every call stores before it loads, is a register (``SCRATCH`` plus
    its address) the functions pass as they pass the others, so it lives in no memory; an
    instruction at a ``dead`` PC traps (``unrun``); ``below`` (:class:`..underlay.Below` and the
    volatile ranges, or None) places the accesses of a program that uses RAM below devices."""
    ctx = Context(funcs, keep_dummy, symbols, scratch, dead, below)
    out = ["module {", '  memref.global "private" @M : memref<65536xi8>']
    if symbols:
        out.append(f'  memref.global "private" @G : memref<{symbols}xi8>')
    out += [f"  func.func private @{n}{t}" for n, t in EXTERNS.items()]
    for fn, name in zip(funcs, ctx.names):
        out += Body(fn, name, ctx).emit()
    by_pc = {fn["pc"]: i for i, fn in enumerate(funcs) if fn["entry"]}
    t = ctx.types
    for pc, label in entries:
        out.append(f"  func.func @{label}(%a: i8, %p: i8) {{")
        args = []
        for r, s in ctx.regfile:
            args.append("%a" if r == REGS["a"] else f"%e{r}")
            if r in ENTRY_FLAGS and s == 1:
                out += [
                    f"    %s{r} = arith.constant {ENTRY_FLAGS[r]} : i8",
                    f"    %one{r} = arith.constant 1 : i8",
                    f"    %h{r} = arith.shrui %p, %s{r} : i8",
                    f"    %e{r} = arith.andi %h{r}, %one{r} : i8",
                ]
            elif r != REGS["a"]:
                out.append(f"    %e{r} = arith.constant {ENTRY_REGS.get(r, 0)} : {ty(s)}")
        callee = f"@{ctx.names[by_pc[pc]]}({', '.join(args)})"
        out.append(f"    %r:{len(args)} = func.call {callee} : ({t}) -> ({t})")
        out += ["    func.return", "  }"]
    return "\n".join(out + ["}"]) + "\n", ctx.traps, ctx.whys, ctx.regfile
