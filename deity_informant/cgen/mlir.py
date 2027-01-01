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

from llvm_irbridge import MLIR, PRINT, Toolchain, invoke as run_tool, ir, stream

experiment = ContextVar("mlir_experiment", default=None)
IMAGE = "di-mlir:llvm22-passes"
TOOLS = ("mlir-opt", "mlir-translate", "opt", "di-state")
DOCKERFILE = (Path(__file__).resolve().parents[1] / "_llvm" / "mlir.Dockerfile").resolve()
generic = ir.generic
#: The optimization pipeline: promote cells, inline the callees not marked ``no_inline``, fold.
GROUPS = {
    "promote": MLIR.module("canonicalize", "mem2reg").flags(),
    "inline": MLIR.module("inline", "symbol-dce").flags(),
    "simplify": MLIR.module("canonicalize", "cse").flags(),
    "propagate": MLIR.module("sccp", "canonicalize", "cse").flags(),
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
    try:
        return run_tool(prefix, argv, text, timeout=None).stdout
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{argv[0]}: {error.stderr[:4000]}") from error


def lower(prefix, stages, text):
    """Stream translation stages, splitting them when a recording is active."""
    try:
        return stream(prefix, stages, text, timeout=None)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"lowering: {error.stderr[:4000]}") from error


@functools.cache
def toolchain(prefix):
    """Validate the exact binaries used in the lowering pipeline once per runner."""
    tools = TOOLS
    if not prefix:
        tools = {tool: shutil.which(tool) or tool for tool in tools}
    return Toolchain.resolve(tools, prefix=prefix)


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
    """An IR operation with lift provenance and mutable properties."""

    pc: int | None = None
    #: ``((pc, node), ...)`` of the location: the instruction and lift node first, then each
    #: call site it was inlined through, innermost first.
    loc: tuple = ()
    view_id: int | None = None


#: The bits of a type's values, an ``index`` an address.
WIDTH = {"i1": 1, "i8": 8, "i16": 16, "i64": 16, "index": 16}


class Values(ir.Values):
    """SSA analysis with the current lift's address widths."""

    def width(self, v):
        """The bit width of value ``v``."""
        return WIDTH[self.types[v]]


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


def parse(text):
    """Read generic assembly and decode the original instruction locations."""
    top = ir.parse(text, op_type=Op)
    for op in top.walk():
        if op.where:
            if match := _PC.search(op.where.split(" at ", 1)[0]):
                op.pc = int(match[1], 16)
            op.loc = _chain(op.where)
        # Block arguments are renamed and reordered by later rewrites.
        for region in op.regions:
            for block in region:
                block.arg_locs.clear()
    return top
