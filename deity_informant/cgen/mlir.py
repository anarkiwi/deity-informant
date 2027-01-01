"""Running ``mlir-opt`` and reading its generic-form output.

The tools come from ``PATH``, else the ``di-mlir`` Docker image (``docker/mlir.Dockerfile``);
:func:`parse` reads MLIR into :class:`Op` trees.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from contextvars import ContextVar
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from llvm_irbridge import MLIR, PRINT, Toolchain, invoke as run_tool, ir, reader, stream

experiment = ContextVar("mlir_experiment", default=None)
IMAGE = "di-mlir:llvm22-reader"
TOOLS = ("mlir-opt", "mlir-translate", "di-state")
DOCKERFILE = (Path(__file__).resolve().parents[1] / "_llvm" / "mlir.Dockerfile").resolve()
generic = ir.generic
#: The optimization pipeline: promote cells, inline the callees not marked ``no_inline``, fold.
_STEPS = {
    "promote": ("canonicalize", "mem2reg"),
    "inline": ("inline", "symbol-dce"),
    "simplify": ("canonicalize", "cse"),
    "propagate": ("sccp", "canonicalize", "cse"),
}
GROUPS = {name: MLIR.module(*steps).flags() for name, steps in _STEPS.items()}
OPTIMIZE = MLIR.module(*(step for steps in _STEPS.values() for step in steps))
PIPELINE = OPTIMIZE.flags() + PRINT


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
        cmd = ["docker", "build", "-q", "-f", str(DOCKERFILE), "-t", IMAGE]
        cmd += ["--build-context", f"irbridge={reader.BUILD.parent}", str(DOCKERFILE.parent)]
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


def transform(prefix, pipeline, text, *allow):
    """The module of ``text`` after a ``pipeline`` of MLIR's general passes, run by the reader,
    or by ``mlir-opt``, with the flags ``allow``, where an experiment watches its stages."""
    if experiment.get() is None:
        return parse(text, module=True, pipeline=pipeline.render())
    return parse(run(prefix, ["mlir-opt", *allow, *pipeline.flags(), *PRINT], text))


def optimize(text, prefix, keep=frozenset()):
    """The module of MLIR ``text`` after :data:`PIPELINE`, rerun while a callee
    marked ``no_inline`` is left with a single call site, which is then inlined, but those
    named in ``keep``."""
    while True:
        top = transform(prefix, OPTIMIZE, text)
        calls = [o for o in top.walk() if o.name == "func.call"]
        sites = Counter(o.prop("callee") for o in calls)
        single = [
            o
            for o in calls
            if sites[o.prop("callee")] == 1
            and o.prop("no_inline") is not None
            and o.prop("callee")[1:] not in keep
        ]
        if not single:
            return top
        for o in single:
            o.props = ", ".join(x for x in ir.type_list(o.props) if x != "no_inline")
        text = generic(top)


def inherent(op):
    """The properties of ``op`` without its discardable attributes."""
    return "" if op.props == op.attrs else op.props.removesuffix(", " + op.attrs)


def results(fn):
    """The result types of the ``func.func`` ``fn``."""
    return ir.type_list(fn.prop("function_type").split("->", 1)[1])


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


def _sites(loc):
    """``(pc, node)`` of each instruction address location ``loc`` names, in order, ``node``
    None for one that names no lift node."""
    _, *rest = loc.split('"0x')
    for part in rest:
        pc, _, child = part.partition('"')
        name, end, _ = child.removeprefix('("').partition('")')
        yield int(pc, 16), name if end and child.startswith('("') else None


def _instruction(loc):
    """The instruction address of ``loc`` itself, not of a call it was inlined through."""
    return next((pc for pc, _ in _sites(loc.partition(" at ")[0])), None)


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
    if loc.startswith('"') and not loc.startswith('"0x') and loc.endswith(")"):
        end = ir.quoted(loc)
        if loc[end] == "(":
            return _chain(loc[end + 1 : -1])
    return next((((pc, node),) for pc, node in _sites(loc) if node is not None), ())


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
        pc = _instruction(where)
        chain = _chain(where)
        at = j
    out.append(s[at:])
    return "".join(out), pc, chain, where


@functools.cache
def _reading():
    """The command prefix of the MLIR reader, empty where neither it nor an image is found."""
    if os.environ.get("IRBRIDGE_READ"):
        return ()
    return tuple(runner(tools=(reader.READER,)) or ())


def parse(text, **options):
    """Read assembly and decode the original instruction locations; the options are
    those of :func:`llvm_irbridge.reader.read`."""
    top = ir.parse(text, op_type=Op, prefix=_reading(), **options)
    for op in top.walk():
        if op.where:
            op.pc = _instruction(op.where)
            op.loc = _chain(op.where)
        # Block arguments are renamed and reordered by later rewrites.
        for region in op.regions:
            for block in region:
                block.arg_locs.clear()
    return top
