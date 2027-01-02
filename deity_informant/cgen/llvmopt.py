"""LLVM's scalar passes over the optimized MLIR of a lift, and back.

:func:`lower` makes memory accesses opaque calls, numbers every location and states the
intervals of loads as LLVM ``range`` attributes, LLVM's tools lower, optimize and import the
module (its memory passes over real loads and stores, which ``di-state`` makes of the calls),
and :func:`recover` rebuilds the original dialects, locations and attributes.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field, replace

from llvm_irbridge import GVN, LLVM, MLIR, PRINT, Pass
from llvm_irbridge.ir import Block, type_list

from . import mlir

#: LLVM's passes: InstCombine (its fixpoint unverified, as in the standard pipelines), then the
#: facts of dominating conditions and value ranges (EarlyCSE, CVP, constraint elimination
#: after sinking each value to its one use) and InstCombine over what they leave. None of them
#: duplicates, merges or reorders the lift's blocks.
COMBINE = Pass("instcombine", verify_fixpoint=False)
PASSES = LLVM.module(
    COMBINE, "early-cse", "correlated-propagation", "sink", "constraint-elimination", COMBINE
)
#: One head for each cycle entered at two blocks, its critical edges split first: FixIrreducible
#: fails on a switch into such a cycle, and leaves the phis of a head one block enters twice an
#: entry short.
HEADS = LLVM.module("break-crit-edges", "fix-irreducible")


#: LLVM's memory passes: the no-wrap flags that tell two offsets of an index apart (SCCP's from
#: each value's range, CVP's from the branches it is under), loads of what a dominating access
#: loaded or stored, what an equality decides, and stores nothing reads. They drop accesses and
#: keep every other one as it is, so each still has the location of its instruction, and make no
#: value a join must carry. Only EarlyCSE can forward a load.
MEMORY = LLVM.module(
    "sccp",
    "correlated-propagation",
    Pass("early-cse", memssa=True),
    GVN.scalar_only(),
    "dse",
)
#: To LLVM IR; :data:`MEMORY`; :data:`PASSES` and back.
LOWER = (
    (
        "mlir-opt",
        MLIR.module(
            "convert-arith-to-llvm",
            "convert-cf-to-llvm",
            "convert-func-to-llvm",
            "convert-ub-to-llvm",
            "reconcile-unrealized-casts",
            "ensure-debug-info-scope-on-llvm-func",
        ),
        "--mlir-print-debuginfo",
    ),
    ("mlir-translate", "--mlir-to-llvmir"),
)
#: What of :data:`MEMORY` words take, their loads each read once already.
OVERWRITTEN = LLVM.module(Pass("early-cse", memssa=True), "dse")
RAISE = ("mlir-translate", "--import-llvm", *PRINT)
TIDY = MLIR.module("canonicalize", "cse")
#: The flags by tool that make a recording (:func:`llvm_irbridge.record`) hold the timing and
#: IR of each pass ``di-state`` runs.
TRACE = {"di-state": ("-time-passes", "-print-after-all")}
#: The lowering of ``index``: the lift has no 64-bit integers of its own.
INDEX = "i64"
BINARY = {
    "add": "addi",
    "sub": "subi",
    "mul": "muli",
    "and": "andi",
    "or": "ori",
    "xor": "xori",
    "shl": "shli",
    "lshr": "shrui",
    "ashr": "shrsi",
    "udiv": "divui",
    "sdiv": "divsi",
    "urem": "remui",
    "srem": "remsi",
}
#: The operations an ``llvm`` operation with a flag computes alike: recovered as the one its
#: location's operation was.
ALIKE = {("or", "isDisjoint"): ("arith.addi", "arith.xori")}
COMMUTATIVE = {"add", "mul", "and", "or", "xor"}
CASTS = {"zext": "arith.extui", "sext": "arith.extsi", "trunc": "arith.trunci"}
MINMAX = {"smax": "maxsi", "smin": "minsi", "umax": "maxui", "umin": "minui"}
#: Operations recovered as the value they pass on, or as nothing.
TRANSPARENT = {"llvm.freeze", "llvm.intr.expect"}
DROPPED = {"llvm.insertvalue", "llvm.extractvalue", "llvm.intr.assume", *TRANSPARENT}
#: ``arith.cmpi`` predicates, which ``llvm.icmp`` numbers alike.
EQ, NE, SLT, SLE, SGT, SGE, ULT, ULE, UGT, UGE = range(10)


def _range(t, r):
    """The ``llvm.range`` of interval ``r`` of type ``t`` (None: every value)."""
    top = (1 << int(t[1:])) - 1
    if r is None or r == (0, top):
        return None
    return f"llvm.range = #llvm.constant_range<{t}, {r[0]}, {(r[1] + 1) & top}>"


@dataclass
class Table:
    """What :func:`lower` leaves out: the module ``top``, the operation of each location number
    ``N`` (from 1), the functions and globals by name, each function's ``get_global`` locations,
    each ``cf.cond_br``'s successors by the numbers of their terminators and each operation's
    operands by the numbers of their definitions, 0 for an argument."""

    top: mlir.Op
    ops: list = field(default_factory=list)
    funcs: dict = field(default_factory=dict)
    globals: dict = field(default_factory=dict)
    gets: dict = field(default_factory=dict)
    branches: dict = field(default_factory=dict)
    operands: dict = field(default_factory=dict)

    def number(self, op):
        """The number of the location of ``op``."""
        self.ops.append(op)
        return len(self.ops)

    def where(self, n):
        """The text of location ``n``."""
        return self.ops[n - 1].where or "unknown"


def _declare(name, ins, outs, res_attrs=""):
    """A private ``func.func`` declaration."""
    attrs = f"res_attrs = [{{{res_attrs}}}], " if res_attrs else ""
    props = (
        f"function_type = ({', '.join(ins)}) -> ({', '.join(outs)}), {attrs}"
        f'sym_name = "{name}", sym_visibility = "private"'
    )
    return mlir.Op("func.func", [], [], props, [[]])


class _Lower:
    """The lowering of one module's functions (:func:`lower`)."""

    def __init__(self, table):
        self.table, self.declared = table, {}

    def function(self, fn, ranges, tags):
        """``fn`` with calls for its accesses, its loads' intervals ``ranges``."""
        gets, made, terms, branches, blocks = {}, {}, {}, {}, []
        places = self.table.gets.setdefault(fn.prop("sym_name"), {})
        for block in fn.regions[0]:
            low = Block(block.name, block.args)
            blocks.append(low)
            for op in block.ops:
                if op.name == "memref.get_global":
                    gets[op.res[0]] = name = op.prop("name")[1:]
                    places.setdefault(name, op.where or "unknown")
                    continue
                n = self.table.number(op)
                self.table.operands[n] = tuple(made.get(a, 0) for a in op.args)
                made.update(dict.fromkeys(op.res, n))
                call = replace(op, props=mlir.inherent(op), attrs="", where=f'"o":{n}:1')
                call.parent = low
                if op.name == "memref.load":
                    self.access(call, gets, next(ranges, None), next(tags, ""))
                elif op.name == "memref.store":
                    self.access(call, gets, None, next(tags, ""))
                elif op.name == "func.call" and op.prop("callee") in ("@io_read", "@io_write"):
                    self.device(call, next(tags, ""))
                low.ops.append(call)
            if block.ops:
                terms[block.name] = len(self.table.ops)
                if block.ops[-1].name == "cf.cond_br":
                    branches[terms[block.name]] = block.ops[-1].succs
        for n, succs in branches.items():
            self.table.branches[n] = tuple(terms.get(s) for s in succs)
        return replace(fn, regions=[blocks], where=f'"o":{self.table.number(fn)}:1')

    def access(self, op, gets, r, tag):
        """Make memory access ``op`` a call of its global's ``@__ld`` or ``@__st``."""
        at = op.args.index(next(a for a in op.args if a in gets))
        kind, bounds = "__ld" if op.name == "memref.load" else "__st", ""
        ins, outs = [t for i, t in enumerate(op.types[0]) if i != at], op.types[1]
        if outs and (bounds := _range(outs[0], r) or ""):
            tag = f".r{r[0]}_{r[1]}{tag}"
        name = f"{kind}.{gets[op.args[at]]}{tag}"
        if bounds:
            self.declared[name] = _declare(name, ins, outs, bounds)
        op.name, op.props = "func.call", f"callee = @{name}"
        op.args, op.types = [a for i, a in enumerate(op.args) if i != at], (ins, outs)

    def device(self, op, tag):
        """Name I/O call ``op`` apart where it reaches a device alone."""
        if tag:
            callee = op.prop("callee")
            op.props = op.props.replace(callee, f"{callee}.d", 1)
            self.declared[f"{callee[1:]}.d"] = _declare(f"{callee[1:]}.d", *op.types)


def lower(top, ranges=None, device=None):
    """``(module, table)``: module ``top`` with each ``memref`` access a call of ``@__ld.G`` or
    ``@__st.G``, each location ``loc("o":N:1)`` and the discardable attributes kept in the
    :class:`Table`; ``ranges``: per function name the intervals ``(lo, hi)`` (or None) of its
    loads in order, each the ``llvm.range`` of its call's result, ``@__ld.G.rLO_HI``;
    ``device``: per function name, of each of its accesses and I/O calls in order, what its
    callee is named apart by: ``.d`` no plain one of memory (an access that may reach a device
    or not be made, a call that reaches a device alone), ``.s`` a load of what no store
    reaches."""
    table, ranges, device = Table(top), ranges or {}, device or {}
    lowering, funcs = _Lower(table), []
    for op in top.regions[0][0].ops:
        name = op.prop("sym_name")
        if op.name == "memref.global":
            table.globals[name] = op
            continue
        table.funcs[name] = op
        funcs.append(lowering.function(op, iter(ranges.get(name, ())), iter(device.get(name, ()))))
    accesses = [
        _declare(f"{kind}.{name}{tag}", *types)
        for name, op in table.globals.items()
        for tag in ("", ".d", ".s")
        for e in (_element(op.prop("type")),)
        for kind, types in (("__ld", (["index"], [e])), ("__st", ([e, "index"], [])))
    ]
    accesses += [op for _, op in sorted(lowering.declared.items())]
    block = Block(ops=accesses + funcs)
    return replace(top, regions=[[block]], where=f'"o":{table.number(top)}:1'), table


def _element(t):
    """The element type of ``memref`` type ``t``."""
    return t.removesuffix(">").rpartition("x")[2]


def _ty(t):
    """The ``arith`` type of LLVM type ``t``."""
    return "index" if t == INDEX else t


def _width(t):
    return 64 if t == "index" else int(t[1:])


def _struct(t):
    """The field types of ``!llvm.struct<(...)>`` ``t``, or None."""
    if not t.startswith("!llvm.struct<"):
        return None
    return [_ty(x) for x in type_list(t[len("!llvm.struct<") : -1])]


def number(o):
    """The location number of LLVM operation ``o``, 0 where unknown or merged: one
    LLVM made without a location takes its position in the IR text, a column past the first."""
    for place in o.where.split('"o":')[1:]:
        line, _, column = place.partition(":")
        if column[:1] == "1" and not column[1:2].isdigit():
            return int(line)
    return 0


class _Func(mlir.Values):  # pylint: disable=too-many-instance-attributes
    """The recovery of one ``llvm.func``."""

    def __init__(self, fn, table, name):
        self.fn, self.table, self.name = fn, table, name
        super().__init__(fn.regions[0])
        self.types = {v: _ty(t) for v, t in self.types.items()}
        self.fields_of, self.prelude, self.ops, self.fresh = {}, {}, [], 0
        self.terms = {b.name: number(b.ops[-1]) for b in fn.regions[0] if b.ops}

    def new(self):
        """A fresh value name."""
        self.fresh += 1
        return f"%r{self.fresh}"

    def val(self, v):
        """The scalar value ``v`` names: an extracted field as the field, a frozen value as
        itself."""
        d = self.defs.get(v)
        if d is not None and d.name == "llvm.extractvalue":
            return self.fields(d.args[0])[d.ints("position")[0]]
        if d is not None and d.name in TRANSPARENT:
            return self.val(d.args[0])
        return v

    def fields(self, v):
        """The scalar values of the fields of struct value ``v``."""
        if v in self.fields_of:
            return self.fields_of[v]
        d, kinds = self.defs.get(v), _struct(self.types[v])
        if d is not None and d.name == "llvm.insertvalue":
            out = list(self.fields(d.args[0]))
            out[d.ints("position")[0]] = self.val(d.args[1])
        elif d is not None and d.name in ("llvm.mlir.poison", "llvm.mlir.undef"):
            out = [self.prelude_op("ub.poison", "value = #ub.poison", t) for t in kinds]
        elif d is not None and d.name == "llvm.mlir.zero":
            out = [self.prelude_op("arith.constant", f"value = 0 : {t}", t) for t in kinds]
        elif d is not None and d.name == "llvm.call" and len(kinds) > 1:
            out = [f"{v}#{i}" for i in range(len(kinds))]
        else:
            out = [f"%x{v[1:]}_{i}" for i in range(len(kinds))]
        for x, t in zip(out, kinds):
            self.types.setdefault(x, t)
        self.fields_of[v] = out
        return out

    def flat(self, v):
        """``v`` as the scalar values it is: its fields when a struct."""
        return self.fields(v) if _struct(self.types.get(v, "")) else [self.val(v)]

    def prelude_op(self, name, props, t, where="unknown"):
        """The entry block's operation ``name`` of type ``t``, added once."""
        key = (name, props, t)
        if key not in self.prelude:
            res = f"%e{len(self.prelude)}"
            self.prelude[key] = mlir.Op(name, [res], [], props, [], ([], [t]), where=where)
            self.types[res] = t
        return self.prelude[key].res[0]

    def swapped(self, o):
        """Whether ``llvm.cond_br`` ``o`` has its original successors swapped (as
        ``instcombine`` does for a negated or non-canonical condition)."""
        orig = self.table.branches.get(number(o))
        return (
            bool(orig)
            and None not in orig
            and orig[::-1] == tuple(self.terms.get(s) for s in o.succs)
        )

    def reordered(self, o):
        """Whether the operands of commutative ``o`` are its location's operation's, swapped."""
        orig = self.table.operands.get(number(o))
        mine = tuple(number(self.defs[a]) if a in self.defs else 0 for a in o.args)
        return 0 not in mine and mine[0] != mine[1] and orig == mine[::-1]

    def origin(self, o):
        """The location number ``o`` takes: its own, else that of the nearest operation it
        was combined with, users first; 0 (unknown) for a constant."""
        seen, todo = {id(o)}, deque([o])
        while todo:
            x = todo.popleft()
            if (n := number(x)) and self.table.where(n) != "unknown":
                return n
            if not x.args and x.name != "llvm.call":
                continue
            for y in [u for r in x.res for u in self.users.get(r, [])] + [
                self.defs[a] for a in x.args if a in self.defs
            ]:
                if id(y) not in seen:
                    seen.add(id(y))
                    todo.append(y)
        return 0

    def emit(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, res, name, args, outs, props="", succs=(), src=None
    ):
        """Add ``res = name(args)`` typed ``outs`` at the location of llvm operation ``src``,
        with its original attributes when ``name`` is its original operation's."""
        n = self.origin(src) if src is not None else 0
        where, attrs = "unknown", ""
        if n:
            orig, where = self.table.ops[n - 1], self.table.where(n)
            if orig.name == name:
                attrs, own = orig.attrs, mlir.inherent(orig)
                if name == "func.call" and own.startswith(f"{props},"):
                    props = own
        names = [res] if res else []
        if len(outs) > 1:
            names = [f"{res}#{i}" for i in range(len(outs))]
        self.types.update(zip(names, outs))
        types = [self.types[a] for a in args], outs
        props = ", ".join(x for x in (props, attrs) if x)
        self.ops.append(
            mlir.Op(
                name, names, args, props, [], types, succs=list(succs), where=where, attrs=attrs
            )
        )
        return res

    def op(self, name, args, t, props="", src=None):
        """A new single-result value."""
        return self.emit(self.new(), name, args, [t], props, src=src)

    def const(self, v, t, src):
        """A new constant ``v`` of type ``t``."""
        return self.op("arith.constant", [], t, f"value = {v} : {t}", src)

    def cmp(self, pred, a, b, src):
        """A new ``arith.cmpi``."""
        return self.op("arith.cmpi", [a, b], "i1", f"predicate = {pred} : i64", src)

    def select(self, c, a, b, src, res=None):
        """A new ``arith.select`` (named ``res``)."""
        return self.emit(res or self.new(), "arith.select", [c, a, b], [self.types[a]], src=src)

    def recover(self):
        """The ``func.func`` of the function."""
        blocks = []
        for b in self.fn.regions[0]:
            args = []
            for n, t in b.args:
                args += zip(self.flat(n), _struct(t) or [self.types[n]])
            self.ops = []
            for o in b.ops:
                self.convert(o)
            blocks.append(Block(b.name, args, self.ops))
        blocks[0].ops[:0] = self.prelude.values()
        return replace(self.table.funcs[self.name], regions=[blocks])

    def convert(self, o):  # pylint: disable=too-many-return-statements,too-many-branches
        """Emit the recovery of llvm operation ``o``."""
        kind, res = o.name.removeprefix("llvm."), o.res[0] if o.res else None
        args = [self.val(a) for a in o.args]
        struct = bool(o.res) and _struct(o.types[1][0])
        if o.name in DROPPED or struct and kind in ("mlir.poison", "mlir.undef", "mlir.zero"):
            return None
        t = self.types.get(res)
        if kind in ("mlir.poison", "mlir.undef"):
            return self.emit(res, "ub.poison", [], [t], "value = #ub.poison", src=o)
        if kind in ("mlir.constant", "mlir.zero"):
            v = o.prop("value").rsplit(":", 1)[0].strip() if kind == "mlir.constant" else "0"
            v = {"true": "1", "false": "0"}.get(v, v)
            return self.emit(res, "arith.constant", [], [t], f"value = {v} : {t}", src=o)
        if kind in BINARY:
            if kind in COMMUTATIVE and self.reordered(o):
                args = args[::-1]
            name, n = f"arith.{BINARY[kind]}", self.origin(o)
            was = self.table.ops[n - 1].name if n else None
            alike = [
                x for (k, flag), xs in ALIKE.items() if k == kind and flag in o.props for x in xs
            ]
            return self.emit(res, was if was in alike else name, args, [t], src=o)
        if kind == "icmp":
            pred = f"predicate = {o.int_prop('predicate')} : i64"
            return self.emit(res, "arith.cmpi", args, ["i1"], pred, src=o)
        if kind in CASTS:
            name = CASTS[kind]
            if "index" in (t, self.types[args[0]]):
                name = "arith.index_cast" if kind == "sext" else "arith.index_castui"
            return self.emit(res, name, args, [t], src=o)
        if kind == "select" and struct:
            for x, a, b in zip(self.fields(res), self.flat(o.args[1]), self.flat(o.args[2])):
                self.select(args[0], a, b, o, x)
            return None
        if kind == "select":
            return self.select(*args, o, res)
        if kind == "call":
            return self.call(o, args)
        if kind in ("br", "cond_br", "switch"):
            return self.branch(o)
        if kind in ("return", "unreachable"):
            outs = self.flat(o.args[0]) if o.args else []
            if kind == "unreachable":
                outs = [
                    self.prelude_op("ub.poison", "value = #ub.poison", x)
                    for x in mlir.results(self.table.funcs[self.name])
                ]
            return self.emit(None, "func.return", outs, [], src=o)
        if kind.startswith("intr."):
            return self.intrinsic(kind[5:], o, args)
        raise ValueError(f"unrecoverable operation {o.name}")

    def call(self, o, args):
        """A call: of ``@__ld.G``/``@__st.G`` the memory access, else a ``func.call`` with
        the callee's results."""
        callee = o.prop("callee")[1:]
        mem, _, g = callee.partition(".")
        g = g.partition(".")[0]
        if mem in ("__ld", "__st") and g in self.table.globals:
            t, where = self.table.globals[g].prop("type"), self.table.gets[self.name].get(g)
            m = self.prelude_op("memref.get_global", f"name = @{g}", t, where or "unknown")
            if mem == "__ld":
                return self.emit(
                    o.res[0], "memref.load", [m, args[0]], [self.types[o.res[0]]], src=o
                )
            return self.emit(None, "memref.store", [args[0], m, args[1]], [], src=o)
        outs = mlir.results(self.table.funcs[callee])
        res = (o.res[0] if o.res else self.new()) if outs else None
        return self.emit(res, "func.call", args, outs, f"callee = @{callee}", src=o)

    def branch(self, o):
        """A ``cf`` terminator, struct operands passed as their fields."""
        edges = replace(o, name="cf." + o.name[5:]).edges()
        args, segs = [self.val(o.args[0])] if o.name != "llvm.br" else [], []
        if o.name == "llvm.cond_br" and self.swapped(o):
            edges = edges[::-1]
            args = [self.op("arith.xori", [args[0], self.const(1, "i1", o)], "i1", src=o)]
        for _, ix, _ in edges:
            flat = [x for i in ix for x in self.flat(o.args[i])]
            segs.append(len(flat))
            args += flat
        succs = [s for s, _, _ in edges]
        props = ""
        if o.name == "llvm.cond_br":
            props = f"operandSegmentSizes = array<i32: 1, {segs[0]}, {segs[1]}>"
        elif o.name == "llvm.switch":
            t = self.types[args[0]]
            cases = [["false", "true"][v] if t == "i1" else str(v) for _, _, v in edges[1:]]
            seg = ": " * bool(cases) + ", ".join(map(str, segs[1:]))
            props = f"case_operand_segments = array<i32{seg}>, "
            if cases:
                props += f"case_values = dense<[{', '.join(cases)}]> : vector<{len(cases)}x{t}>, "
            props += f"operandSegmentSizes = array<i32: 1, {segs[0]}, {sum(segs[1:])}>"
        return self.emit(None, "cf." + o.name[5:], args, [], props, succs, src=o)

    def intrinsic(
        self, name, o, args
    ):  # pylint: disable=too-many-locals,too-many-return-statements
        """An LLVM intrinsic as ``arith`` operations."""
        res, a, t = o.res[0], args[0], self.types[args[0]]
        b, w = (args + [None])[1], _width(t)
        if name in MINMAX:
            return self.emit(res, f"arith.{MINMAX[name]}", args, [t], src=o)
        if name in ("ucmp", "scmp"):
            r = self.types[res]
            gt = self.cmp(UGT if name == "ucmp" else SGT, a, b, o)
            lt = self.cmp(ULT if name == "ucmp" else SLT, a, b, o)
            ext = [self.op("arith.extui", [x], r, src=o) for x in (gt, lt)]
            return self.emit(res, "arith.subi", ext, [r], src=o)
        if name.endswith(".with.overflow") and name[1:4] in ("add", "sub"):
            r = self.op(f"arith.{BINARY[name[1:4]]}", [a, b], t, src=o)
            self.fields_of[res] = [r, self.overflow(name[0], name[1:4], a, b, r, o)]
            return None
        if name in ("uadd.sat", "usub.sat"):
            r = self.op(f"arith.{BINARY[name[1:4]]}", [a, b], t, src=o)
            ov = self.overflow("u", name[1:4], a, b, r, o)
            return self.select(ov, self.const(-1 if name[1:4] == "add" else 0, t, o), r, o, res)
        if name in ("sadd.sat", "ssub.sat"):
            r = self.op(f"arith.{BINARY[name[1:4]]}", [a, b], t, src=o)
            neg = self.cmp(SLT, a, self.const(0, t, o), o)
            top = 1 << (w - 1)
            sat = self.select(neg, self.const(-top, t, o), self.const(top - 1, t, o), o)
            return self.select(self.overflow("s", name[1:4], a, b, r, o), sat, r, o, res)
        if name == "abs":
            neg = self.op("arith.subi", [self.const(0, t, o), a], t, src=o)
            return self.select(self.cmp(SLT, a, self.const(0, t, o), o), neg, a, o, res)
        if name in ("fshl", "fshr"):
            s = self.op("arith.remui", [args[2], self.const(w, t, o)], t, src=o)
            r = self.op("arith.subi", [self.const(w, t, o), s], t, src=o)
            hi, lo = (s, r) if name == "fshl" else (r, s)
            x = self.op("arith.shli", [a, hi], t, src=o)
            x = self.op("arith.ori", [x, self.op("arith.shrui", [b, lo], t, src=o)], t, src=o)
            zero = self.cmp(EQ, s, self.const(0, t, o), o)
            return self.select(zero, a if name == "fshl" else b, x, o, res)
        if name in ("ctpop", "bitreverse", "bswap"):
            return self.gather(name, a, t, w, o, res)
        if name in ("ctlz", "cttz"):
            acc = self.const(w, t, o)
            for i in range(w) if name == "ctlz" else range(w - 1, -1, -1):
                bit = self.op("arith.andi", [a, self.const(1 << i, t, o)], t, src=o)
                hit = self.cmp(NE, bit, self.const(0, t, o), o)
                acc = self.select(hit, self.const(w - 1 - i if name == "ctlz" else i, t, o), acc, o)
            return self.emit(res, "arith.addi", [acc, self.const(0, t, o)], [t], src=o)
        raise ValueError(f"unrecoverable intrinsic {name}")

    def gather(
        self, name, a, t, w, o, res
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        """``ctpop`` (the sum of the bits), ``bitreverse`` or ``bswap`` (the bits or bytes
        moved to their mirror positions) of ``a``."""
        step = 8 if name == "bswap" else 1
        mask, acc = self.const((1 << step) - 1, t, o), None
        for i in range(0, w, step):
            part = self.op("arith.shrui", [a, self.const(i, t, o)], t, src=o)
            part = self.op("arith.andi", [part, mask], t, src=o)
            if name != "ctpop":
                part = self.op("arith.shli", [part, self.const(w - step - i, t, o)], t, src=o)
            acc = (
                part
                if acc is None
                else self.op(
                    "arith.addi" if name == "ctpop" else "arith.ori", [acc, part], t, src=o
                )
            )
        return self.emit(res, "arith.addi", [acc, self.const(0, t, o)], [t], src=o)

    def overflow(
        self, sign, op, a, b, r, o
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        """Whether ``r = a op b`` (``add`` or ``sub``) overflowed, unsigned (``sign`` ``u``)
        or signed."""
        if sign == "u":
            return self.cmp(ULT, r, a, o) if op == "add" else self.cmp(ULT, a, b, o)
        t = self.types[a]
        x = self.op("arith.xori", [r, a] if op == "add" else [a, b], t, src=o)
        y = self.op("arith.xori", [r, b] if op == "add" else [a, r], t, src=o)
        both = self.op("arith.andi", [x, y], t, src=o)
        return self.cmp(SLT, both, self.const(0, t, o), o)


def native(text, tools, memory, pure=None):
    """LLVM IR ``text`` after the ``memory`` passes over its accesses as loads and stores and,
    given the names of its functions that do nothing but compute, ``pure``, after
    :data:`PASSES` and :data:`HEADS`."""
    stages = {"memory": memory}
    if pure is not None:
        stages |= {"scalar": PASSES, "heads": HEADS}
    request, options = {"pure": list(pure or ())}, []
    for stage, passes in stages.items():
        request[stage], flags = passes.compile(tools.major)
        options += flags
    data = json.dumps(request) + "\n" + text
    return tools.run("di-state", options, data, timeout=None).stdout


def recover(top, table):
    """The ``func``/``cf``/``arith``/``memref`` module of the imported ``llvm`` dialect module
    ``top`` of the one :func:`lower` gave ``table``."""
    block = Block(ops=list(table.globals.values()))
    for fn in top.regions[0][0].ops:
        name = fn.prop("sym_name") if fn.name == "llvm.func" else None
        if name in table.funcs:
            defined = any(b.ops for b in fn.regions[0])
            block.ops.append(_Func(fn, table, name).recover() if defined else table.funcs[name])
    return replace(table.top, regions=[[block]])


def combined(top, tools, ranges=None, device=None, pure=None):
    """Module ``top`` after LLVM's :data:`MEMORY`, or with ``pure`` after :data:`OVERWRITTEN`
    and :data:`PASSES`, given the loads' ``ranges`` and what may reach a ``device``
    (:func:`lower`), in the same dialects with the same locations and attributes, by the
    ``tools`` of :func:`mlir.runner`. ``pure``: the types ``(ins, outs)`` by name of
    functions of their arguments alone it calls and does not declare."""
    if pure:
        block = top.regions[0][0]
        ops = [_declare(name, *types) for name, types in pure.items()] + block.ops
        top = replace(top, regions=[[replace(block, ops=ops)]])
    low, table = lower(top, ranges, device)
    low = tools.stream(LOWER, mlir.generic(low), timeout=None)
    low = native(low, tools, MEMORY if pure is None else OVERWRITTEN, pure)
    top = recover(mlir.parse(tools.stream([RAISE], low, timeout=None)), table)
    return tools.read(mlir.generic(top), TIDY, op_type=mlir.Op.read)
