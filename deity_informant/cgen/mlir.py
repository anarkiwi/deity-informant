"""Running ``mlir-opt`` and reading its generic-form output.

The tools come from ``PATH``, else the ``di-mlir`` Docker image (``docker/mlir.Dockerfile``);
:func:`parse` reads ``--mlir-print-op-generic`` text into :class:`Op` trees.
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
from contextvars import ContextVar
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from deity_informant_emitc import ir

experiment = ContextVar("mlir_experiment", default=None)
IMAGE = "di-mlir:llvm22-feedback"
TOOLS = ("mlir-opt", "mlir-translate", "opt", "di-state")
DOCKERFILE = (Path(__file__).resolve().parents[1] / "_llvm" / "mlir.Dockerfile").resolve()
#: Generic form with explicit integer lists for :meth:`Op.ints` and :meth:`Op.edges`.
PRINT = (
    "--mlir-print-op-generic",
    "--mlir-print-debuginfo",
    "--mlir-print-local-scope",
    "--mlir-print-elementsattrs-with-hex-if-larger=-1",
)
#: The optimization pipeline: promote cells, inline the callees not marked ``no_inline``, fold.
GROUPS = {
    "promote": ("--canonicalize", "--mem2reg"),
    "inline": ("--inline", "--symbol-dce"),
    "simplify": ("--canonicalize", "--cse"),
    "propagate": ("--sccp", "--canonicalize", "--cse"),
}
PIPELINE = tuple(flag for group in GROUPS.values() for flag in group) + PRINT
#: An operation's discardable attributes, past its properties.
ATTRS = re.compile(r"\s*\{([^{}]*)\}")
_CALLEE = re.compile(r"callee = @(\w+)(, no_inline)?(?=[,}])")


def have_docker_image():
    """Whether Docker has the ``di-mlir`` image."""
    if not shutil.which("docker"):
        return False
    done = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, check=False)
    return done.returncode == 0


def runner(build=False, local=True, *, tools=TOOLS):
    """The command prefix for ``tools``: empty when all are on ``PATH`` (and ``local``), else
    ``docker run``; None when neither is available (``build`` builds the image if missing)."""
    if local and all(map(shutil.which, tools)):
        return []
    if not shutil.which("docker"):
        return None
    if not have_docker_image():
        if not build or not DOCKERFILE.exists():
            return None
        cmd = ["docker", "build", "-q", "-f", str(DOCKERFILE), "-t", IMAGE, str(DOCKERFILE.parent)]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    return ["docker", "run", "--rm", "-i", IMAGE]


def run(prefix, argv, text):
    """The stdout of ``argv`` (under ``prefix``) fed ``text``."""
    if argv[0] == "mlir-opt" and (hook := experiment.get()) is not None:
        return hook(prefix, argv, text)
    return invoke(prefix, argv, text)


def invoke(prefix, argv, text):
    """Invoke the tool directly, including from an experiment."""
    done = subprocess.run([*prefix, *argv], input=text, capture_output=True, text=True, check=False)
    if done.returncode:
        raise RuntimeError(f"{argv[0]}: {done.stderr[:4000]}")
    return done.stdout


def optimize(text, prefix, keep=frozenset()):
    """The generic-form text of MLIR ``text`` after :data:`PIPELINE`, rerun while a callee
    marked ``no_inline`` is left with a single call site, which is then inlined, but those
    named in ``keep``."""
    out = run(prefix, ["mlir-opt", *PIPELINE], text)
    while True:
        sites = Counter(m.group(1) for m in _CALLEE.finditer(out))
        single = {m.group(1) for m in _CALLEE.finditer(out) if m.group(2)} & {
            n for n, k in sites.items() if k == 1
        }
        single -= set(keep)
        if not single:
            return out
        out = _CALLEE.sub(
            lambda m: f"callee = @{m.group(1)}" if m.group(1) in single else m.group(0), out
        )
        out = run(prefix, ["mlir-opt", *PIPELINE], out)


@dataclass(eq=False)
class Op(ir.Op):
    """An EmitC operation with lift provenance and mutable properties."""

    pc: int | None = None
    #: ``((pc, node), ...)`` of the location: the instruction and lift node first, then each
    #: call site it was inlined through, innermost first.
    loc: tuple = ()
    view_id: int | None = None

    @property
    def properties(self):
        """Cache by spelling because rewrites replace props in place."""
        return _props(self.props)


#: The bits of a type's values, an ``index`` an address.
WIDTH = {"i1": 1, "i8": 8, "i16": 16, "i64": 16, "index": 16}


class Values:
    """What makes, types and reads each value of a function's ``blocks``.

    ``arg_src``: ``{argument of a block: [(terminator, operand, case)]}`` that pass it one."""

    def __init__(self, blocks):
        self.blocks = blocks
        self.index()

    def index(self):
        """Record definitions, types, uses and positions, and the edges into block arguments."""
        self.defs, self.types, self.uses, self.where = {}, {}, {}, {}
        self.users, self.arg_src, self.arg_block = {}, {}, {}
        block_of = {b.name: b for b in self.blocks}
        for blk in self.blocks:
            for n, t in blk.args:
                self.types[n], self.arg_block[n] = t, blk
            for i, o in enumerate(blk.ops):
                self.where[id(o)] = (blk, i)
                for r, t in zip(o.res, o.types[1]):
                    self.defs[r], self.types[r] = o, t
                for a in o.args:
                    self.uses[a] = self.uses.get(a, 0) + 1
                    self.users.setdefault(a, []).append(o)
                for succ, idx, case in o.edges():
                    for (a, _), i in zip(block_of[succ].args, idx):
                        self.arg_src.setdefault(a, []).append((o, i, case))

    def walk(self):
        """Every operation, in order."""
        for blk in self.blocks:
            yield from blk.ops

    def erase_unused(self, candidates):
        """Erase only single-result operations proven discardable by a late rewrite."""
        defs = {op.res[0]: op for op in candidates if len(op.res) == 1}
        if not defs:
            return
        users = Counter(arg for op in self.walk() for arg in op.args)
        pending = list(defs.keys() - users.keys())
        dead = set()
        while pending:
            op = defs[pending.pop()]
            dead.add(op)
            for arg in op.args:
                users[arg] -= 1
                if not users[arg] and arg in defs:
                    pending.append(arg)
        if dead:
            for block in self.blocks:
                block.ops = [op for op in block.ops if op not in dead]

    def width(self, v):
        """The bit width of value ``v``."""
        return WIDTH[self.types[v]]

    def defining(self, v, *kinds):
        """The defining operation of value v when its opcode is among the requested kinds."""
        op = self.defs.get(v)
        return op if op is not None and op.name in kinds else None

    def const_of(self, v):
        """The value of constant ``v``, or None."""
        d = self.defining(v, "arith.constant")
        return d.int_prop("value") if d is not None else None

    def is_flag(self, v, seen):
        """Whether value ``v`` is a truth value: an ``i1``, its zero extension, or a block
        argument every edge gives one."""
        if v in seen:
            return True
        seen.add(v)
        if self.types.get(v) == "i1":
            return True
        d = self.defs.get(v)
        if d is not None:
            return d.name == "arith.extui" and self.types.get(d.args[0]) == "i1"
        srcs = self.arg_src.get(v)
        return bool(srcs) and all(self.is_flag(o.args[i], seen) for o, i, _ in srcs)


OP_HEAD = re.compile(
    r'^\s*(?:(%[\w$.-]+)(?::(\d+))? = )?"([\w.]+)"\(([^)]*)\)'
    r"(?:\[([^\]]*)\])?\s*(<\{.*?\}>)?\s*(.*)$"
)
_TAIL = re.compile(r"^(?:\{(.*)\}\s*)?:\s*\((.*?)\)\s*->\s*(.*)$")
BLOCK_HEAD = re.compile(r"^\s*\^([\w]+)(?:\((.*)\))?:\s*(?://.*)?$")


@functools.lru_cache(maxsize=1 << 16)
def _props(text):
    """``{key: text}`` of printed properties ``text``, quotes stripped, a key's first."""
    items = (x.partition(" = ") for x in reversed(ir.type_list(text)))
    return MappingProxyType({k: v.strip('"') for k, _, v in items})


def result_names(name, count):
    if name is None:
        return []
    if count is None:
        return [name]
    return [f"{name}#{i}" for i in range(int(count))]


_PC = re.compile(r'"(0x[0-9a-f]+)"')
_NAMED = re.compile(r'"(0x[0-9a-f]+)"\("([^"]*)"\)')


def _chain(loc):
    """``((pc, node), ...)`` of location text ``loc``: a name location's instruction and lift
    node, then for a call site location the caller's, a fused location by its first part."""
    if loc.startswith("callsite("):
        depth = 0
        for i, ch in enumerate(loc):
            depth += (ch in "([") - (ch in ")]")
            if depth == 1 and loc.startswith(" at ", i):
                return _chain(loc[9:i]) + _chain(loc[i + 4 : -1])
        return ()
    if loc.startswith("fused"):
        depth, start = 0, loc.find("[") + 1
        for i in range(start, len(loc)):
            depth += (loc[i] in "([") - (loc[i] in ")]")
            if depth < 0 or not depth and loc[i] == ",":
                return _chain(loc[start:i])
        return ()
    if loc.startswith('"') and not _NAMED.match(loc):
        child = re.fullmatch(r'"(?:[^"\\]|\\.)*"\((.*)\)', loc)
        if child:
            return _chain(child[1])
    m = _NAMED.search(loc)
    return ((int(m.group(1), 16), m.group(2)),) if m else ()


def strip_locs(s):
    """``(s without its ``loc(...)`` locations, the instruction address of the last one or
    None, its :func:`_chain`, its text)``: an inlined operation's own instruction, never the
    call's it was inlined through."""
    out, pc, at, chain, where = [], None, 0, (), ""
    while (i := s.find(" loc(", at)) >= 0:
        out.append(s[at:i])
        depth, j = 0, i + 4
        while True:
            depth += (s[j] == "(") - (s[j] == ")")
            j += 1
            if not depth:
                break
        where = s[i + 5 : j - 1]
        m = _PC.search(where.split(" at ", 1)[0])
        pc = int(m.group(1), 16) if m else None
        chain = _chain(where)
        at = j
    out.append(s[at:])
    return "".join(out), pc, chain, where


def _close(op, rest):
    match = _TAIL.match(rest.strip())
    if not match:
        raise ValueError(f"invalid MLIR operation suffix: {rest}")
    attrs, inputs, outputs = match.groups()
    if attrs:
        op.attrs = attrs
        op.props = ", ".join(filter(None, (op.props, attrs)))
    op.types = (ir.type_list(inputs), ir.type_list(outputs))


def generic(op):
    """The generic-form text of :class:`Op` ``op`` and what it holds, as :func:`parse` reads."""
    return "\n".join(_lines(op)) + "\n"


def _lines(op):
    """The lines of :func:`generic`."""
    own = op.props
    if op.attrs and own.endswith(op.attrs):
        own = own[: -len(op.attrs)].rstrip(", ")
    head = f"{op.res[0]} = " if op.res else ""
    if len(op.res) > 1 or op.res and "#" in op.res[0]:
        head = f"{op.res[0].split('#')[0]}:{len(op.res)} = "
    succs = f"[{', '.join('^' + s for s in op.succs)}]" if op.succs else ""
    props = f" <{{{own}}}>" if own else ""
    attrs = f" {{{op.attrs}}}" if op.attrs else ""
    ins, outs = op.types
    out_t = outs[0] if len(outs) == 1 else f"({', '.join(outs)})"
    tail = f"{attrs} : ({', '.join(ins)}) -> {out_t} loc({op.where or 'unknown'})"
    call = f'{head}"{op.name}"({", ".join(op.args)}){succs}{props}'
    if not op.regions:
        return [call + tail]
    out = [call + " ({"]
    for k, region in enumerate(op.regions):
        out += ["}, {"] if k else []
        for b in region:
            args = ", ".join(f"{n}: {t}" for n, t in b.args)
            if b.name or args:
                out.append(f"^{b.name or 'bb0'}({args}):" if args else f"^{b.name}:")
            for o in b.ops:
                out += _lines(o)
    return out + ["})" + tail]


def parse(text):
    """The top-level :class:`Op` of generic-form MLIR ``text``."""
    stack, top = [], None
    for line in text.splitlines():
        s, pc, chain, where = strip_locs(line.strip())
        if not s or s.startswith("//") or s.startswith("#"):
            continue
        if s.startswith("^"):
            m = BLOCK_HEAD.match(s)
            assert m, s
            args = []
            for a in ir.type_list(m.group(2) or ""):
                n, t = a.split(":", 1)
                args.append((n.strip(), t.strip()))
            region = stack[-1].regions[-1]
            if region and not region[-1].ops and not region[-1].args and not region[-1].name:
                region[-1].args, region[-1].name = args, m.group(1)
            else:
                region.append(ir.Block(args=args, name=m.group(1)))
            continue
        if s.startswith("}"):
            op = stack[-1]
            if s.startswith("}, {"):
                op.regions.append([ir.Block()])
                continue
            assert s.startswith("})"), s
            stack.pop()
            op.pc, op.loc, op.where = pc, chain, where
            _close(op, s[2:])
            continue
        m = OP_HEAD.match(s)
        assert m, s
        res, count, name, args, succ, props, rest = m.groups()
        op = Op(
            name,
            result_names(res, count),
            [a.strip() for a in args.split(",") if a.strip()],
            (props or "<{}>")[2:-2],
            [],
            succs=[x.strip()[1:] for x in (succ or "").split(",") if x.strip()],
            pc=pc,
            loc=chain,
            where=where,
        )
        if stack:
            block = stack[-1].regions[-1][-1]
            op.parent = block
            block.ops.append(op)
        elif top is not None:
            raise ValueError("multiple top-level operations")
        else:
            top = op
        if rest.startswith("({"):
            op.regions.append([ir.Block()])
            stack.append(op)
            if rest.strip() != "({":
                raise ValueError(f"unexpected region head: {s}")
        else:
            _close(op, rest)
    if stack:
        raise ValueError("unclosed MLIR region")
    return top
