"""The LLVM and MLIR tools of a lift and the operations read from them.

The tools come from ``PATH``, else the ``di-mlir`` Docker image (``docker/mlir.Dockerfile``);
:func:`parse` reads MLIR into :class:`Op` trees.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from deity_informant_emitc import locations as locs
from llvm_irbridge import Toolchain, ir, reader
from .schedules import OPTIMIZE

IMAGE = "di-mlir:llvm22-reader"
RUN = ("docker", "run", "--rm", "-i", IMAGE)
TOOLS = ("mlir-opt", "mlir-translate", "di-state")
DOCKERFILE = (Path(__file__).resolve().parents[1] / "_llvm" / "mlir.Dockerfile").resolve()
generic = ir.generic


def have_docker_image():
    """Whether Docker has the ``di-mlir`` image."""
    if not shutil.which("docker"):
        return False
    done = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, check=False)
    return done.returncode == 0


_resolve = functools.cache(Toolchain.resolve)


def runner(build=False, local=True, *, tools=TOOLS):
    """The toolchain of ``tools``: those on ``PATH`` when all are (and ``local``), else those
    of the Docker image; None when neither is available (``build`` builds the image if
    missing)."""
    if local and all(map(shutil.which, tools)):
        return _resolve(tools)
    if not shutil.which("docker"):
        return None
    if not have_docker_image():
        if not build or not DOCKERFILE.exists():
            return None
        cmd = ["docker", "build", "-q", "-f", str(DOCKERFILE), "-t", IMAGE]
        cmd += ["--build-context", f"irbridge={reader.BUILD.parent}", str(DOCKERFILE.parent)]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    return _resolve(tools, prefix=RUN)


def optimize(text, tools, keep=frozenset()):
    """The module of MLIR ``text`` after :data:`OPTIMIZE`, rerun while a callee
    marked ``no_inline`` is left with a single call site, which is then inlined, but those
    named in ``keep``."""
    released = set()
    while True:
        top = tools.read(text, OPTIMIZE, op_type=Op.read)
        ops = list(top.walk())
        if any(o.name == "memref.alloca" for o in ops):
            raise RuntimeError("unpromoted cells cannot be lowered to C")
        calls = [o for o in ops if o.name == "func.call"]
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
            callee = o.prop("callee")
            if callee in released:
                raise RuntimeError(f"inlining did not settle at {o.pc or o.where} calling {callee}")
            released.add(callee)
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

    @classmethod
    def read(cls, *fields, **named):
        """The operation the reader gives, its instruction locations decoded."""
        op = cls(*fields, **named)
        if op.where:
            op.pc = locs.instruction(op.where)
            op.loc = locs.chain(op.where)
        # Block arguments are renamed and reordered by later rewrites.
        for region in op.regions:
            for block in region:
                block.arg_locs.clear()
        return op


#: The bits of a type's values, an ``index`` an address.
WIDTH = {"i1": 1, "i8": 8, "i16": 16, "i64": 16, "index": 16}


class Values(ir.Values):
    """SSA analysis with the current lift's address widths."""

    def width(self, v):
        """The bit width of value ``v``."""
        return WIDTH[self.types[v]]


@functools.cache
def _reading():
    """The command prefix of the MLIR reader: none where one is installed or no image is."""
    if os.environ.get("IRBRIDGE_READ") or shutil.which(reader.READER):
        return ()
    return RUN if have_docker_image() else ()


def parse(text, **options):
    """Read assembly and decode the original instruction locations; the options are
    those of :func:`llvm_irbridge.reader.read`."""
    return ir.parse(text, op_type=Op.read, prefix=_reading(), **options)
