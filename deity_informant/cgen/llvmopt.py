"""LLVM's scalar passes over the optimized MLIR of a lift, and back.

:func:`lower` makes memory accesses opaque calls, numbers every location and states the
intervals of loads as LLVM ``range`` attributes, LLVM's tools lower, optimize and import the
module (its memory passes over real loads and stores, :func:`expose` to :func:`hide`), and
:func:`recover` rebuilds the dialects :func:`mlir.parse` reads with the original
locations and attributes. :func:`endless` shows a copy as the body of an endless loop.
"""

from __future__ import annotations

import re
import shlex
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from itertools import product

import networkx as nx

from . import mlir

#: LLVM's passes: InstCombine (its fixpoint unverified, as in the standard pipelines), then the
#: facts of dominating conditions and value ranges (EarlyCSE, CVP, constraint elimination
#: after sinking each value to its one use) and InstCombine over what they leave. None of them
#: duplicates, merges or reorders the lift's blocks.
PASSES = ",".join(
    (
        "instcombine<no-verify-fixpoint>",
        "early-cse",
        "correlated-propagation",
        "sink",
        "constraint-elimination",
        "instcombine<no-verify-fixpoint>",
    )
)
#: One head for each cycle entered at several blocks (:func:`entwined`), its critical edges
#: split first: FixIrreducible fails on a switch into such a cycle, and leaves the phis of a
#: head one block enters twice an entry short.
HEADS = "break-crit-edges,fix-irreducible"
#: LLVM's memory passes: the no-wrap flags that tell two offsets of an index apart (SCCP's from
#: each value's range, CVP's from the branches it is under), loads of what a dominating access
#: loaded or stored, what an equality decides, and stores nothing reads. They drop accesses and
#: keep every other one as it is, so each still has the location of its instruction, and make no
#: value a join must carry (GVN forwards no load: ``no-memdep``).
MEMORY = "sccp,correlated-propagation,early-cse<memssa>,gvn<no-pre;no-load-pre;no-memdep>,dse"
#: To LLVM IR; :data:`MEMORY`; :data:`PASSES` and back.
LOWER = (
    (
        "mlir-opt",
        "--convert-arith-to-llvm",
        "--convert-cf-to-llvm",
        "--convert-func-to-llvm",
        "--convert-ub-to-llvm",
        "--reconcile-unrealized-casts",
        "--ensure-debug-info-scope-on-llvm-func",
        "--mlir-print-debuginfo",
    ),
    ("mlir-translate", "--mlir-to-llvmir"),
)
#: What of :data:`MEMORY` words take, their loads each read once already.
OVERWRITTEN = "early-cse<memssa>,dse"
SCALAR = ("opt", f"-passes={PASSES}", "-S")
RAISE = ("mlir-translate", "--import-llvm", *mlir.PRINT)
TIDY = ("mlir-opt", "--canonicalize", "--cse", *mlir.PRINT)
#: What runs forever in :func:`endless`, alone in its module.
MAIN = "cgen.main"
#: The threshold is the instructions a loop LLVM unrolls may come to; bytes and words are native
#: integers, or InstCombine splits a word a loop carries into its bytes.
ENDLESS = (
    "opt",
    "-S",
    "-force-attribute=alwaysinline",
    f"-internalize-public-api-list={MAIN}",
    "-unroll-threshold=100000",
    "-data-layout=n8:16:32:64",
)
#: Inline every call and unroll the loops over state, as many turns as a byte index counts, no
#: call peeled off the endless one.
FLATTEN = (
    "forceattrs,internalize,always-inline,globaldce,function(instcombine<no-verify-fixpoint>,"
    "loop-simplify,loop(loop-rotate,indvars),loop-unroll<no-peeling;full-unroll-max=256;O3>,"
    "instcombine<no-verify-fixpoint>,simplifycfg)"
)
#: Make the state bytes values of the loop.
PROMOTE = (
    "function(sroa,instcombine<no-verify-fixpoint>,gvn,simplifycfg,"
    "instcombine<no-verify-fixpoint>,loop-simplify)"
)
#: Fold what one value of a state byte decides.
ENTERED = "function(sccp,instcombine<no-verify-fixpoint>,simplifycfg,gvn,sccp,simplifycfg)"
#: The function whose result :func:`endless` starts the byte at an address with, or the word
#: of the bytes at two, the low one's first.
CELL = "cell."
#: What the calls on words of :func:`endless` compute, once each word is one value.
WORDS = """
define internal i16 @__word(i8 %high, i8 %low) {
  %h = zext i8 %high to i16
  %s = shl nuw i16 %h, 8
  %l = zext i8 %low to i16
  %w = or disjoint i16 %s, %l
  ret i16 %w
}
define internal i8 @__high(i16 %word) {
  %s = lshr i16 %word, 8
  %h = trunc nuw i16 %s to i8
  ret i8 %h
}
define internal i8 @__low(i16 %word) {
  %l = trunc i16 %word to i8
  ret i8 %l
}
"""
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
TERMINATORS = {"cf.br", "cf.cond_br", "cf.switch", "func.return"}
COMMUTATIVE = {"add", "mul", "and", "or", "xor"}
CASTS = {"zext": "arith.extui", "sext": "arith.extsi", "trunc": "arith.trunci"}
#: The ``arith`` and ``cf`` names of the ``llvm`` operations that compute alike.
ALIAS = {f"llvm.{k}": f"arith.{v}" for k, v in BINARY.items()} | {
    **{f"llvm.{k}": v for k, v in CASTS.items()},
    **{f"llvm.{k}": f"cf.{k}" for k in ("br", "cond_br", "switch")},
    "llvm.icmp": "arith.cmpi",
    "llvm.select": "arith.select",
    "llvm.mlir.constant": "arith.constant",
}
#: A call of a minimum, a maximum or a saturating sum or difference: its result, name, type,
#: operands and location.
_CHOSEN = re.compile(
    r"(?m)^  %(\S+) = (?:tail )?call (?:range\(.*?\) )?i\d+ "
    r"@llvm\.([su](?:min|max)|u(?:add|sub)\.sat)\.(i\d+)"
    r"\(i\d+ (?:noundef )?([^ ,]+), i\d+ (?:noundef )?([^ )]+)\)(?: #\d+)?(.*)\n"
)
MINMAX = {"smax": "maxsi", "smin": "minsi", "umax": "maxui", "umin": "minui"}
#: Operations recovered as the value they pass on, or as nothing.
TRANSPARENT = {"llvm.freeze", "llvm.intr.expect"}
DROPPED = {"llvm.insertvalue", "llvm.extractvalue", "llvm.intr.assume", *TRANSPARENT}
#: ``arith.cmpi`` predicates, which ``llvm.icmp`` numbers alike.
EQ, NE, SLT, SLE, SGT, SGE, ULT, ULE, UGT, UGE = range(10)

#: A function's value, its operation and the rest of the line; a phi's values; the integers a
#: cast or choice is of, past a condition; a masked word; and what is left of a word's bytes.
_VALUE = re.compile(r"^  (%\S+) = (?:tail )?(\w+) (.*)$", re.M)
_WAYS = re.compile(r"\[ (\S+), %\S+ \]")
_OF = re.compile(r"\bi(?:8|16|32|64) ([^\s,]+)")
_MASKED = re.compile(r"i\d+ (\S+), (-?\d+)")
_LEFT = re.compile(r"^  (?:tail )?call void @next\(i8 (?:\w+ )*(\S+)\)", re.M)
_LOC = re.compile(r'"o":(\d+):1(?!\d)')
_DBG = re.compile(r", !dbg !\d+")
_FUSED = re.compile(r"fused<#llvm\.di_subprogram<.*?>>\[(.*?)\]")
_MEM = re.compile(r'"memref\.(load|store)"\(([^)]*)\) : \(([^)]*)\) -> (\S+)')
_GET = re.compile(r'^(%[\w$.-]+) = "memref\.get_global"\(\) <\{name = @(\w+)\}>')
_GLOBAL = re.compile(r'"memref\.global"\(\) <\{sym_name = "(\w+)".*type = (memref<\d+x(\w+)>)')
_SYM = re.compile(r'sym_name = "([\w.$-]+)"')
_IOCALL = re.compile(r"(callee = @io_(?:read|write))\b(.*) : \((.*?)\) -> (\S+)")
_FTYPE = re.compile(r"function_type = \((.*?)\) -> (\(.*?\)|[^,}]+)")
#: The LLVM IR of accesses, as calls and as loads and stores.
_LD = re.compile(
    r"^  (%\S+) = call i8 @__ld\.(\w+?)(?:\.r(\d+)_(\d+))?(\.s)?\(i64 (\S+)\)(.*)$", re.M
)
_ST = re.compile(r"^  call void @__st\.(\w+)\(i8 (\S+), i64 (\S+)\)(.*)$", re.M)
_PTR = r"(%\S+|@\w+|getelementptr [\w ]*\(i8, ptr @\w+, i64 -?\d+\))"
_LOAD = re.compile(rf"^  (%\S+) = load i8, ptr {_PTR}, align 1(.*)$", re.M)
#: A load on paths LLVM shows compute no address: its value is poison.
_NOWHERE = re.compile(r"^  (%\S+) = load i8, ptr (?:poison|undef), align 1(.*)$", re.M)
_STORE = re.compile(rf"^  store i8 (\S+), ptr {_PTR}, align 1(.*)$", re.M)
_GEP = re.compile(r"^  (%\S+) = getelementptr [\w ]*?i8, ptr @(\w+), i64 (\S+?)(?:, .*)?\n", re.M)
_BYTE_INDEX = re.compile(r"^  (%\S+) = zext (?:nneg )?i8 \S+ to i64(?:,|$)", re.M)
_OFFSET = re.compile(r"^  (%\S+) = getelementptr [\w ]*?i8, ptr (%\S+), i64 (\d+)(?:,|$)", re.M)
_AT = re.compile(r"@(\w+)(?:, i64 (-?\d+))?")
#: A byte of the program's memory at a constant address, and an access of one.
_PLACE = re.compile(r"getelementptr [\w ]*\(i8, ptr @M, i64 (\d+)\)")
_CELL = re.compile(rf"(?:= load i8|store i8 \S+), ptr {_PLACE.pattern}")
#: A store left a call, since it may reach a device or not be made.
_MAY_STORE = re.compile(r"^  (?:tail )?call void @__st\.M\.d\(i8 \S+, i64 \S+\)(.*)$", re.M)
_MAY_LOAD = re.compile(r"^  %\S+ = (?:tail )?call .*i8 @__ld\.M\.d\(i64 \S+\)(.*)$", re.M)
_AT_LOAD = re.compile(rf"(%\S+) = load i8, ptr {_PLACE.pattern}")
_AT_STORE = re.compile(rf"store i8 (%\S+), ptr {_PLACE.pattern}")
#: An access of a byte at a constant address, by itself: what it loads into or stores.
_ACCESS = re.compile(
    rf"^  (?:(%\S+) = load i8|store i8 (\S+)), ptr {_PLACE.pattern}, align 1(.*)$", re.M
)
_STORED = re.compile(rf"^  store i8 \S+, ptr {_PLACE.pattern}, align 1.*\n", re.M)
#: The program's memory as an operand, and as the stores there of bytes made values have it.
_M, _KEPT = "ptr @M,", "ptr @M.kept,"
#: The calls on words, as text.
_JOINED = re.compile(r"call i16 @__word\(i8 (%\S+), i8 (%\S+)\)")
_BYTE = re.compile(r"(%\S+) = call i8 @__(high|low)\(i16 (%\S+)\)")
_LINE = re.compile(r"^(!\d+) = (?:distinct )?!DILocation\(line: (\d+),", re.M)
_ENTRY = re.compile(r"^define .*\{\n(?:[\w.]+:.*\n)?", re.M)
_RANGE = re.compile(r", !range (!\d+)")
_FIXED = re.compile(r", !invariant\.load !\d+")
_BOUNDS = re.compile(r"^(!\d+) = !\{i8 (-?\d+), i8 (-?\d+)\}$", re.M)
_DECLARE = re.compile(r"^declare .*@(?:(__ld|__st|io_read|io_write)\.(\S+)|(\w+))\(.*$", re.M)
#: What a call that may reach a device does to memory, by what it is of. One may trap, so none is
#: said to return.
EFFECTS = {
    "__ld": "read, inaccessiblemem: readwrite",
    "__st": "write, inaccessiblemem: readwrite",
    "io_read": "inaccessiblemem: readwrite",
    "io_write": "inaccessiblemem: readwrite",
}


def _range(t, r):
    """The ``llvm.range`` of interval ``r`` of type ``t`` (None: every value)."""
    top = (1 << int(t[1:])) - 1
    if r is None or r == (0, top):
        return None
    return f"llvm.range = #llvm.constant_range<{t}, {r[0]}, {(r[1] + 1) & top}>"


@dataclass
class Table:  # pylint: disable=too-many-instance-attributes
    """What :func:`lower` leaves out: by location number ``N`` (from 1) the location's text,
    operation name, properties and discardable attributes; each function's first and last
    lines, the globals, each function's ``get_global`` locations, each ``cf.cond_br``'s
    successors by the numbers of their terminators, each operation's operands by the numbers
    of their definitions, each access's address interval and the module's last line."""

    locs: list = field(default_factory=list)
    names: list = field(default_factory=list)
    props: list = field(default_factory=list)
    attrs: list = field(default_factory=list)
    funcs: dict = field(default_factory=dict)
    globals: dict = field(default_factory=dict)
    gets: dict = field(default_factory=dict)
    branches: dict = field(default_factory=dict)
    operands: dict = field(default_factory=dict)
    reach: dict = field(default_factory=dict)
    close: str = "}) : () -> ()"

    def number(self, where, name="", props="", attrs=""):
        """The number of a new location ``where``, of operation ``name``."""
        self.locs.append(where or "unknown")
        self.names.append(name)
        self.props.append(props)
        self.attrs.append(attrs)
        return len(self.locs)


def _mem_call(kind, args, types, res, gets, r=None, tag=""):  # pylint: disable=too-many-arguments
    """The ``func.call`` text replacing a ``memref.load`` (of interval ``r``, called as
    ``@__ld.G.rLO_HI``) or ``memref.store``, ``tag`` after its name."""
    args, types = [a.strip() for a in args.split(",")], mlir.type_list(types)
    if kind == "load":
        g = gets[args[0]] + (f".r{r[0]}_{r[1]}" if _range(res, r) else "") + tag
        return f'"func.call"({args[1]}) <{{callee = @__ld.{g}}}> : (index) -> {res}'
    g = gets[args[1]] + tag
    return f'"func.call"({args[0]}, {args[2]}) <{{callee = @__st.{g}}}> : ({types[0]}, index) -> ()'


def _declare(name, ins, out, res_attrs=""):
    """A private ``func.func`` declaration."""
    attrs = f"res_attrs = [{{{res_attrs}}}], " if res_attrs else ""
    return (
        f'"func.func"() <{{function_type = ({ins}) -> {out}, {attrs}sym_name = "{name}", '
        'sym_visibility = "private"}> ({\n}) : () -> ()'
    )


#: A block's label, the blocks a terminator goes to, and a definition up to what follows its
#: attributes.
_LABEL = re.compile(r"([\w.$-]+):")
_TARGET = re.compile(r"label %([\w.$-]+)")
_DEFINED = re.compile(r"(?m)^define [^@\n]*@([\w.$-]+)\(.*?((?: !dbg !\d+)? \{)$")


def lower(text, ranges=None, device=None):  # pylint: disable=too-many-locals,too-many-statements
    """``(text, table)``: generic-form ``text`` with each ``memref`` access a call of
    ``@__ld.G`` or ``@__st.G``, each location ``loc("o":N:1)`` and the discardable attributes
    kept in the :class:`Table`; ``ranges``: per
    function name the intervals ``(lo, hi)`` (or None) of its loads in order, each the
    ``llvm.range`` of its call's result; ``device``: per function name, of each of its
    accesses and I/O calls in order, what its callee is named apart by and its address's
    interval: ``.d`` no plain one of memory (an access that may reach a device or not be made,
    a call that reaches a device alone), ``.s`` a load of what no store reaches."""
    table, out, stack, gets = Table(), [], [], {}
    label, terms, conds, made = "", {}, [], {}
    ranges, ranged, mine, nload = ranges or {}, set(), (), 0
    device, apart, tags, plain = device or {}, {}, iter(()), ("", 0, 0xFFFF)
    for raw in text.splitlines():
        s, _, _, where = mlir.strip_locs(raw.strip())
        if s.startswith("^"):
            label = mlir.BLOCK_HEAD.match(s).group(1)
        if not s or s.startswith("//") or s.startswith("^"):
            out.append(s)
            continue
        if s.startswith("})"):
            head = stack.pop()
            if head is None:
                table.close = raw.strip()
            else:
                table.funcs[head][1] = raw.strip()
                table.branches.update((n, tuple(terms.get(x) for x in xs)) for n, xs in conds)
                label, terms, conds, made = "", {}, [], {}
                mine = ()
            out.append(f'{s} loc("o":{table.number(where)}:1)')
            continue
        if m := _GLOBAL.search(s):
            table.globals[m.group(1)] = (raw.strip(), m.group(2), m.group(3))
            continue
        if m := _GET.match(s):
            gets[m.group(1)] = m.group(2)
            table.gets.setdefault(stack[-1], {}).setdefault(m.group(2), where or "unknown")
            continue
        m = mlir.OP_HEAD.match(s)
        assert m, s
        name, props, rest = m.group(3), (m.group(6) or "<{}>")[2:-2], m.group(7)
        attrs, reach = "", None
        if a := mlir.ATTRS.match(rest):
            attrs, s = a.group(0).strip(), s[: m.start(7)] + rest[a.end() :].lstrip()
        if mm := _IOCALL.search(s):
            tag, *reach = next(tags, plain)
            if tag:
                apart[mm.group(1)[10:] + ".d"] = mm.group(3), mm.group(4)
                s = s[: mm.end(1)] + ".d" + s[mm.end(1) :]
        elif mm := _MEM.search(s):
            r, (tag, *reach) = None, next(tags, plain)
            if mm.group(1) == "load":
                r = mine[nload] if nload < len(mine) else None
                nload += 1
                if _range(mm.group(4), r):
                    ranged.add((gets[mm.group(2).split(",")[0].strip()], mm.group(4), r, tag))
            s = s[: mm.start()] + _mem_call(*mm.groups(), gets, r, tag)
        if s.endswith("({"):
            sym = _SYM.search(s) if name == "func.func" else None
            stack.append(sym and sym.group(1))
            if sym:
                table.funcs[sym.group(1)] = [raw.strip(), None]
                mine, nload = ranges.get(sym.group(1), ()), 0
                tags = iter(device.get(sym.group(1), ()))
            out.append(s)
            continue
        n = table.number(where, name, props, attrs)
        if reach:
            table.reach[n] = tuple(reach)
        made.update(dict.fromkeys(mlir.result_names(m.group(1), m.group(2)), n))
        table.operands[n] = tuple(made.get(a.strip(), 0) for a in m.group(4).split(","))
        if name in TERMINATORS:
            terms[label] = n
        if name == "cf.cond_br":
            conds.append((n, [x.strip()[1:] for x in m.group(5).split(",")]))
        out.append(f'{s} loc("o":{n}:1)')
    decls = [
        x
        for g, (_, _, e) in table.globals.items()
        for d in ("", ".d", ".s")
        for x in (
            _declare(f"__ld.{g}{d}", "index", e),
            _declare(f"__st.{g}{d}", f"{e}, index", "()"),
        )
    ]
    decls += [
        _declare(f"__ld.{g}.r{r[0]}_{r[1]}{d}", "index", t, _range(t, r))
        for g, t, r, d in sorted(ranged)
    ]
    decls += [_declare(name, *types) for name, types in sorted(apart.items())]
    return "\n".join(out[:1] + decls + out[1:]) + "\n", table


def _ty(t):
    """The ``arith`` type of LLVM type ``t``."""
    return "index" if t == INDEX else t


def _width(t):
    return 64 if t == "index" else int(t[1:])


def _struct(t):
    """The field types of ``!llvm.struct<(...)>`` ``t``, or None."""
    if not t.startswith("!llvm.struct<"):
        return None
    return [_ty(x) for x in mlir.type_list(t[len("!llvm.struct<") : -1])]


def result_names(head):
    """The result types of the ``func.func`` whose first line is ``head``."""
    m = _FTYPE.search(head)
    return mlir.type_list(m.group(2)) if m else []


def number(o, pattern=_LOC):
    """The location number of llvm operation ``o`` by ``pattern``, 0 where unknown or merged: one
    LLVM made without a location takes its position in the IR text, a column past the first."""
    m = pattern.search(o.where)
    return int(m.group(1)) if m else 0


def _line(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    res, name, args, ins, outs, props="", attrs="", succs="", where="unknown"
):
    """A generic-form operation."""
    head = f"{res} = " if res else ""
    p = f" <{{{props}}}>" if props else ""
    a = f" {attrs}" if attrs else ""
    t = (outs[0] if len(outs) == 1 else f"({', '.join(outs)})") if outs else "()"
    return (
        f'{head}"{name}"({", ".join(args)}){succs}{p}{a} : ({", ".join(ins)}) -> {t} loc({where})'
    )


class _Func(mlir.Values):  # pylint: disable=too-many-instance-attributes
    """The recovery of one ``llvm.func``."""

    def __init__(self, fn, table, name):
        self.fn, self.table, self.name = fn, table, name
        super().__init__(fn.regions[0])
        self.types = {v: _ty(t) for v, t in self.types.items()}
        self.fields_of, self.prelude, self.lines, self.fresh = {}, {}, [], 0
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
            self.prelude[key] = (res, _line(res, name, [], [], [t], props, where=where))
            self.types[res] = t
        return self.prelude[key][0]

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
            if (n := number(x)) and self.table.locs[n - 1] != "unknown":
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
        self, res, name, args, outs, props="", succs="", src=None
    ):
        """Add ``res = name(args)`` typed ``outs`` at the location of llvm operation ``src``,
        with its original attributes when ``name`` is its original operation's."""
        n = self.origin(src) if src is not None else 0
        where, attrs = "unknown", ""
        if n:
            where = self.table.locs[n - 1]
            if self.table.names[n - 1] == name:
                attrs = self.table.attrs[n - 1]
                orig = self.table.props[n - 1]
                if name == "func.call" and orig.startswith(f"{props},"):
                    props = orig
        ins = [self.types[a] for a in args]
        self.lines.append(_line(res, name, args, ins, outs, props, attrs, succs, where))
        if res and len(outs) > 1:
            for i, t in enumerate(outs):
                self.types[f"{res.split(':')[0]}#{i}"] = t
        elif res:
            self.types[res] = outs[0]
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
        """The ``func.func`` lines of the function."""
        head, close = self.table.funcs[self.name]
        body = []
        for b in self.fn.regions[0]:
            self.lines, args = [], []
            for n, t in b.args:
                kinds = _struct(t) or [self.types[n]]
                args += [f"{x}: {y}" for x, y in zip(self.flat(n), kinds)]
            for o in b.ops:
                self.convert(o)
            label = f"^{b.name or 'bb0'}"
            body.append((f"{label}({', '.join(args)}):" if args else f"{label}:", self.lines))
        out = [head]
        for k, (label, lines) in enumerate(body):
            out.append(label)
            out += [line for _, line in self.prelude.values()] if k == 0 else []
            out += lines
        out.append(close)
        return out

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
            alike = [
                x for (k, flag), xs in ALIKE.items() if k == kind and flag in o.props for x in xs
            ]
            name = self.table.names[n - 1] if n and self.table.names[n - 1] in alike else name
            return self.emit(res, name, args, [t], src=o)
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
                    for x in result_names(self.table.funcs[self.name][0])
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
            _, t, _ = self.table.globals[g]
            m = self.prelude_op(
                "memref.get_global",
                f"name = @{g}",
                t,
                self.table.gets.get(self.name, {}).get(g, "unknown"),
            )
            if mem == "__ld":
                return self.emit(
                    o.res[0], "memref.load", [m, args[0]], [self.types[o.res[0]]], src=o
                )
            return self.emit(None, "memref.store", [args[0], m, args[1]], [], src=o)
        outs = result_names(self.table.funcs[callee][0])
        res = (o.res[0] if o.res else self.new()) if outs else None
        res = f"{res}:{len(outs)}" if len(outs) > 1 else res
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
        succs = "[" + ", ".join(f"^{s}" for s, _, _ in edges) + "]"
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


def _imported(text):
    """The functions of imported ``text``, each location LLVM fused with its scope that
    location alone."""
    return mlir.parse(_FUSED.sub(r"\1", text)).regions[0][0].ops


def _spelled(m):
    """The lines of LLVM IR that choose by a comparison what call ``m`` of :data:`_CHOSEN` does."""
    x, name, t, a, b, rest = m.groups()
    made, less, ways = "", f"{a}, {b}", (a, b)
    when = f"{name[0]}{'gt' if name.endswith('max') else 'lt'}"
    if name.endswith(".sat"):
        new, when = f"%made.{x}", "uge"
        made = f"  {new} = {name[1:4]} {t} {less}{rest}\n"
        less, ways = (less, (new, 0)) if name == "usub.sat" else (f"{new}, {a}", (new, -1))
    return (
        f"{made}  %when.{x} = icmp {when} {t} {less}{rest}\n"
        f"  %{x} = select i1 %when.{x}, {t} {ways[0]}, {t} {ways[1]}{rest}\n"
    )


def endless(text, entry, reach, prefix, stores=None):
    """LLVM IR of a loop calling ``entry`` of LLVM IR ``text``, None where a call is left.

    A state byte starts as the result of
    ``@cell.<address>``, two a word is made of or split into as that of
    ``@cell.<low>.<high>``; one a store at no constant address may ``reach`` stays in memory,
    and what is stored to one a load at a byte's index may is stored there too."""

    def opt(passes, text):
        return mlir.run(prefix, [*ENDLESS, f"-passes={passes}"], text)

    head = re.search(rf"^define (?:internal )?(.*?) @{re.escape(entry)}\((.*?)\)", text, re.M)
    ret, args = head.groups()
    args = ", ".join(f"{a.split()[0]} 0" for a in args.split(",") if a.strip())
    text = re.sub(r"(?m)^(attributes #\d+ = \{.*)\bnoinline\b", r"\1nounwind", text)
    text += (
        f"define void @{MAIN}() {{\n  br label %call\ncall:\n"
        f"  call {ret} @{entry}({args})\n  br label %call\n}}\n"
    )
    text, done = opt(FLATTEN, text), set()
    if len(_ENTRY.findall(text)) != 1:
        return None
    # A byte made a value may be the index another loop unrolls by.
    while cells := _promotable(text, reach, stores) - done:
        words = _words(text, cells)
        whole = {(low, high): "i16" for high, low in words.items()}
        whole |= {(a,): "i8" for a in sorted(cells - words.keys() - set(words.values()))}
        inits, starts = "", ""
        for at, t in whole.items():
            name = ".".join(map(str, at))
            inits += f"  %of.{name} = alloca {t}\n  %init.{name} = call {t} @{CELL}{name}()\n"
            inits += f"  store {t} %init.{name}, ptr %of.{name}\n"
            if len(at) == 1:
                inits += f"  %at.{name} = getelementptr i8, ptr %of.{name}, i64 0\n"
            starts += f"declare {t} @{CELL}{name}() memory(none)\n"
        read = cells & _indexed(text, reach)
        text = _STORED.sub(
            lambda m, read=read: m[0] + (_kept(m[0]) if int(m[1]) in read else ""), text
        )
        text = _by_words(text, words, f"word{len(done)}")
        text = _PLACE.sub(lambda m, new=cells: f"%at.{m[1]}" if int(m[1]) in new else m[0], text)
        text = text.replace(_KEPT, _M)
        text = _ENTRY.sub(lambda m, inits=inits: m[0] + inits, text) + starts
        text, done = opt(f"{PROMOTE},{FLATTEN}", text), done | cells
    text = re.sub(r"(?m)^declare .*@__(?:word|high|low)\(.*\n", "", text) + WORDS
    last = f"-passes=forceattrs,always-inline,globaldce,{PROMOTE}"
    return mlir.run(prefix, [*ENDLESS, last], text)


def loops(text, prefix):
    """``{name: blocks}`` of the functions of LLVM IR ``text`` that are :data:`MAIN` or copies
    of it, the operations with their :data:`ALIAS`."""
    out = {}
    for f in _imported(mlir.run(prefix, RAISE, _CHOSEN.sub(_spelled, text))):
        if (name := f.prop("sym_name") or "").startswith(MAIN) and f.regions[0]:
            out[name] = f.regions[0]
            for o in (o for b in out[name] for o in b.ops):
                o.name = "arith.addi" if "isDisjoint" in o.props else ALIAS.get(o.name, o.name)
    return out


def entered(text, values, prefix):
    """LLVM IR of the loop ``text`` (:func:`endless`) once for each ``(address, value)`` of
    ``values``, each a text: the byte at the address has the value whenever a call starts, and
    what the call leaves in it is the argument of ``@next``; and what they share."""
    whole = re.search(rf"(?ms)^define void @{re.escape(MAIN)}\(.*?^\}}\n", text)[0]
    body, copies = _DBG.sub("", whole), []
    for n, (a, k) in enumerate(values):
        head = re.search(rf"(?m)^  %\S+ = phi i8 (?=.*%init\.{a},)(.*)$", body)
        ways = re.findall(r"\[ (\S+), %(\S+) \]", head[1])
        after, latch = next(w for w in ways if w[0] != f"%init.{a}")
        fixed = ", ".join(f"[ {k}, %{block} ]" for _, block in ways)
        copy = f"{body[:head.start(1)]}{fixed}{body[head.end(1):]}"
        end = re.search(rf"(?ms)^{re.escape(latch)}:.*?(?=^  br )", copy).end()
        copy = f"{copy[:end]}  call void @next(i8 {after})\n{copy[end:]}"
        copies.append(copy.replace(f"@{MAIN}(", f"@{MAIN}.{n}(", 1))
    text = text.replace(whole, "".join(copies)) + "declare void @next(i8)\n"
    text = mlir.run(prefix, ["opt", "-S", "-strip-debug", f"-passes={ENTERED}"], text)
    made = re.compile(rf"(?ms)^define void @{re.escape(MAIN)}\.(\d+)\(.*?^\}}\n")
    found = {int(m[1]): m[0] for m in made.finditer(text)}
    return [found[n] for n in range(len(values))], made.sub("", text)


def left(copy):
    """The constants the argument of ``@next`` in ``copy`` (:func:`entered`) may be, with None
    where it may be anything else, by the choices, casts and masks it is made with alone; None
    where a word it is a byte of is joined or shifted."""
    defs = {m[1]: m for m in _VALUE.finditer(copy)}
    out, seen, todo = set(), set(), _LEFT.findall(copy)
    while todo:
        if (v := todo.pop()) in seen:
            continue
        seen.add(v)
        if re.fullmatch(r"-?\d+", v):
            out.add(int(v) & 255)
            continue
        op, rest = defs[v].groups()[1:] if v in defs else ("", "")
        if op in ("lshr", "or", "add") and not re.search(r"\bi8 ", rest):
            return None
        ways = []
        if op == "phi":
            ways = _WAYS.findall(rest)
            if any(x in defs and f"@{CELL}" in defs[x][3] for x in ways):
                ways = []
        elif op in ("select", "freeze", "trunc", "zext"):
            ways = _OF.findall(rest.split(" to ")[0])
        elif op == "and" and (m := _MASKED.match(rest)) and int(m[2]) & 255 == 255:
            ways = [m[1]]
        if not ways:
            return {None}
        todo += ways
    return out


def _words(text, cells):
    """``{high: low}`` of the bytes of ``cells`` the calls on words join or split, each in the
    word it is most often a half of, and accessed at its address alone."""
    apart = Counter(_PLACE.findall(text)) - Counter(m[3] for m in _ACCESS.finditer(text))
    cells = cells - set(map(int, apart))
    read = {v: int(a) for v, a in _AT_LOAD.findall(text)}
    halves = {v: (word, half) for v, half, word in _BYTE.findall(text)}
    found, split = Counter(), {}
    for high, low in _JOINED.findall(text):
        found[read.get(high), read.get(low)] += 1
    for v, a in _AT_STORE.findall(text):
        if v in halves:
            split.setdefault(halves[v], set()).add(int(a))
    for (word, half), at in split.items():
        if half == "high":
            found.update(product(at, split.get((word, "low"), ())))
    out, held = {}, set()
    for pair, _ in found.most_common():
        if set(pair) <= cells and len(set(pair)) == 2 and not held & set(pair):
            held.update(pair)
            out[pair[0]] = pair[1]
    return out


def _by_words(text, words, name):
    """LLVM IR ``text`` with each access of a byte of ``words`` (:func:`_words`) one of the whole
    word, so that SROA has no part of one to split off; new values are called after ``name``."""
    at = {a: (f"%of.{l}.{h}", 8 * (a == h)) for h, l in words.items() for a in (h, l)}
    count = iter(range(len(text)))

    def access(m):
        res, v, a, rest = m.groups()
        if int(a) not in at:
            return m[0]
        (word, shift), x = at[int(a)], f"%{name}.{next(count)}"
        rest = _RANGE.sub("", rest)
        read = f"  {x} = load i16, ptr {word}, align 1{rest}\n"
        if res:
            return f"{read}  {x}.s = lshr i16 {x}, {shift}\n  {res} = trunc i16 {x}.s to i8"
        return (
            f"{read}  {x}.k = and i16 {x}, {0xFF00 >> shift}\n  {x}.z = zext i8 {v} to i16\n"
            f"  {x}.s = shl nuw i16 {x}.z, {shift}\n  {x}.w = or disjoint i16 {x}.k, {x}.s\n"
            f"  store i16 {x}.w, ptr {word}, align 1{rest}"
        )

    return _ACCESS.sub(access, text)


def _promotable(text, reach, stores=None):
    """The bytes accesses at constant addresses reach that no other store may (``reach``)."""
    free = {int(a) for a in _CELL.findall(text)}
    bounds = None
    for site, ptr in _sites(text, _STORE, _MAY_STORE):
        if stores and site in stores:
            free.difference_update(stores[site])
            continue
        if site not in reach and ptr:
            if bounds is None:
                bounds = _byte_offsets(text)
            lo, hi = bounds.get(ptr, (0, 0xFFFF))
        else:
            lo, hi = reach.get(site, (0, 0xFFFF))
        free -= {a for a in free if lo <= a <= hi}
    return free


def _indexed(text, reach):
    """The addresses loads at a byte's index may ``reach``, not those through any pointer."""
    bounds = (reach.get(n, (0, 0xFFFF)) for n, _ in _sites(text, _LOAD, _MAY_LOAD))
    spans = {(lo, hi) for lo, hi in bounds if hi - lo <= 0xFF}
    return {a for lo, hi in spans for a in range(lo, hi + 1)}


def _byte_offsets(text):
    """Bounds of pointers into M by a zero-extended byte plus a constant offset."""
    indices = set(_BYTE_INDEX.findall(text))
    bases = {p for p, g, i in _GEP.findall(text) if g == "M" and i in indices}
    return {p: (int(k), int(k) + 255) for p, b, k in _OFFSET.findall(text) if b in bases}


def _sites(text, plain, call):
    """Location numbers of accesses at nonconstant addresses, zero for a lost location."""
    lines = dict(_LINE.findall(text))
    accesses = [(m[3], m[2]) for m in plain.finditer(text) if m[2][0] == "%"]
    for tail, ptr in accesses + [(t, None) for t in call.findall(text)]:
        at = re.search(r"!dbg (!\d+)", tail)
        yield (int(lines.get(at[1], 0)) if at else 0), ptr


def _kept(store):
    """``store`` again, to memory that no byte made a value is taken out of."""
    return store.replace(_M, _KEPT)


def recover(text, table):
    """The ``func``/``cf``/``arith``/``memref`` generic-form module of the imported ``llvm``
    dialect ``text`` of the module :func:`lower` gave ``table``."""
    out = ['"builtin.module"() ({', *(g[0] for g in table.globals.values())]
    for fn in _imported(text):
        name = fn.prop("sym_name") if fn.name == "llvm.func" else None
        if name not in table.funcs:
            continue
        if any(b.ops for b in fn.regions[0]):
            out += _Func(fn, table, name).recover()
        else:
            out += table.funcs[name]
    out.append(table.close)
    return "\n".join(out) + "\n"


def expose(text, pure=()):
    """LLVM IR ``text`` with each access that reaches memory alone a load or store of its
    global, and what every other does to memory declared (:data:`EFFECTS`), and that the
    functions named in ``pure`` do nothing to it."""
    count = iter(range(len(text)))

    def pointer(g, at):
        p = f"%p.{next(count)}"
        return p, f"  {p} = getelementptr i8, ptr @{g}, i64 {at}\n"

    def load(m):
        res, g, lo, hi, fixed, at, rest = m.groups()
        p, line = pointer(g, at)
        bounds = f", !range !{{i8 {lo}, i8 {(int(hi) + 1) & 255}}}" if lo else ""
        bounds += ", !invariant.load !{}" if fixed else ""
        return f"{line}  {res} = load i8, ptr {p}, align 1{bounds}{rest}"

    def store(m):
        g, v, at, rest = m.groups()
        p, line = pointer(g, at)
        return f"{line}  store i8 {v}, ptr {p}, align 1{rest}"

    def declare(m):
        if m.group(3) in pure:
            return f"{m.group(0)} nounwind willreturn memory(none)"
        if not (m.group(2) or "").endswith("d"):
            return m.group(0)
        return f"{m.group(0)} nounwind memory({EFFECTS[m.group(1)]})"

    names = sorted(set(re.findall(r"@__(?:ld|st)\.(\w+)", text)))
    text = _DECLARE.sub(declare, _ST.sub(store, _LD.sub(load, text)))
    return text + "".join(f"@{g} = external global [0 x i8]\n" for g in names)


def hide(text):
    """LLVM IR ``text`` with the loads and stores :func:`expose` made calls again."""
    bounds = {n: (int(lo) & 255, (int(hi) - 1) & 255) for n, lo, hi in _BOUNDS.findall(text)}
    out, ranged = [], {}

    def nowhere(m):
        return f"  {m[1]} = add i8 poison, 0{_RANGE.sub('', _FIXED.sub('', m[2]))}"

    for fn in re.split(r"(?m)^(?=define )", text):
        at = {p: (g, i) for p, g, i in _GEP.findall(fn)}

        def place(p, at=at):
            return at[p] if p in at else _AT.search(p).groups("0")

        def load(m, place=place):
            res, p, rest = m.groups()
            rest = _FIXED.sub("", rest)
            (g, i), r = place(p), _RANGE.search(rest)
            if r:
                rest, r = _RANGE.sub("", rest), bounds[r.group(1)]
                g = f"{g}.r{r[0]}_{r[1]}"
                ranged[g] = r
            return f"  {res} = call i8 @__ld.{g}(i64 {i}){rest}"

        def store(m, place=place):
            v, p, rest = m.groups()
            g, i = place(p)
            return f"  call void @__st.{g}(i8 {v}, i64 {i}){rest}"

        fn = _NOWHERE.sub(nowhere, _GEP.sub("", fn))
        out.append(_STORE.sub(store, _LOAD.sub(load, fn)))
    text = re.sub(r"(?m)^@\w+ = external global \[0 x i8\].*\n", "", "".join(out))
    text = re.sub(r"(call .*@io_(?:read|write))\.d\(", r"\1(", text)
    text = re.sub(r"(?m)^declare .*@__ld\.\w+\.r\d+_\d+\(.*\n", "", text)
    decls = (
        f"declare range(i8 {lo}, {(hi + 1) & 255}) i8 @__ld.{g}(i64)\n"
        for g, (lo, hi) in sorted(ranged.items())
    )
    return text + "".join(decls)


def _tangled(graph, entry):
    """Whether a cycle of ``graph``, or of what a cycle holds past its one head, is entered at
    several nodes; ``entry`` is entered from outside."""
    todo = [(graph, {entry})]
    while todo:
        g, outer = todo.pop()
        for part in nx.strongly_connected_components(g):
            if len(part) == 1:
                continue
            heads = {b for b in part if b in outer or any(a not in part for a in g.pred[b])}
            if len(heads) > 1:
                return True
            inner = part - heads
            todo.append((g.subgraph(inner), {b for a in heads for b in g.succ[a]} & inner))
    return False


def entwined(text):
    """The functions of LLVM IR ``text`` with a cycle entered at several blocks."""
    out = set()
    for fn in re.split(r"(?m)^(?=define )", text)[1:]:
        graph, at = nx.DiGraph(), ""
        graph.add_node(at)
        for line in fn[: fn.index("\n}")].splitlines()[1:]:
            if label := _LABEL.match(line):
                at = label[1]
            graph.add_edges_from((at, b) for b in _TARGET.findall(line))
        if _tangled(graph, ""):
            out.add(_DEFINED.match(fn)[1])
    return out


def headed(text, prefix):
    """LLVM IR ``text`` after :data:`HEADS`, run over the functions that need it alone."""
    names = entwined(text)
    if not names:
        return text

    def skip(m):
        return m[0] if m[1] in names else f"{m[0][: m.start(2) - m.start()]} noinline optnone{m[2]}"

    return mlir.run(prefix, ["opt", f"-passes={HEADS}", "-S"], _DEFINED.sub(skip, text))


def _run(prefix, stages, text):
    """``text`` through the tools ``stages`` under ``prefix``."""
    script = " | ".join(shlex.join(s) for s in stages)
    return mlir.run(prefix, ["bash", "-o", "pipefail", "-c", script], text)


def combined(text, prefix, ranges=None, device=None, view=None, pure=None):
    """Generic-form MLIR ``text`` after LLVM's :data:`MEMORY`, or with ``pure`` after
    :data:`OVERWRITTEN` and :data:`PASSES`, given the loads' ``ranges`` and what may reach a
    ``device`` (:func:`lower`), in the same dialects with the same locations and attributes;
    the tools run under ``prefix`` (:func:`mlir.runner`). ``view`` is called with the LLVM IR
    after the memory passes and the :class:`Table`. ``pure``:
    the types ``(ins, out)`` by name of functions of their arguments alone it calls and does
    not declare."""
    head, rest = text.split("\n", 1)
    text = "\n".join([head, *(_declare(n, *t) for n, t in (pure or {}).items()), rest])
    low, table = lower(text, ranges, device)
    reduce = ("opt", f"-passes={MEMORY if pure is None else OVERWRITTEN}", "-S")
    low = _run(prefix, [reduce], expose(_run(prefix, LOWER, low), pure or ()))
    if view:
        view(low, table)
    low = hide(low)
    if pure is not None:
        low = headed(mlir.run(prefix, list(SCALAR), low), prefix)
    return mlir.run(prefix, list(TIDY), recover(mlir.run(prefix, list(RAISE), low), table))
