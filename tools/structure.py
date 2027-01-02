"""Structure the MLIR of ``tools/pcode2mlir.py`` and lower it to C through EmitC.

``python tools/structure.py IN.mlir [-o OUT.c]``: ``mlir-opt`` (``lift-cf-to-scf``, then the
EmitC conversions) and ``mlir-translate``, from ``PATH`` or else the ``di-mlir`` Docker image
(``docker/mlir.Dockerfile``, built when absent).
"""

import sys
from pathlib import Path

from llvm_irbridge import MLIR

from deity_informant.cgen import mlir as cgen_mlir
from pcode2c import text_cli  # pylint: disable=wrong-import-order

LIFT = MLIR.module("canonicalize", "cse", "mem2reg", "lift-cf-to-scf", "canonicalize", "cse")
LOWER = MLIR.module(
    "canonicalize", "cse", "convert-to-emitc", "reconcile-unrealized-casts", "form-expressions"
)
HEADER = "#include <stdint.h>\n#include <stddef.h>\n#include <stdbool.h>\n"


def runner(build=False):
    """The toolchain of ``mlir-opt`` and ``mlir-translate``: from ``PATH``, else the Docker
    image; None when neither is available."""
    return cgen_mlir.runner(build, tools=("mlir-opt", "mlir-translate"))


def structure(mlir, tools):
    """C text for the ``cf`` MLIR ``mlir``: structured by ``lift-cf-to-scf`` and printed by
    EmitC. Undefined (``ub.poison``) values lifting introduces on untaken paths become zero."""
    top = tools.read(mlir, LIFT, op_type=cgen_mlir.Op.read)
    for op in top.walk():
        if op.name == "ub.poison" and op.types[1][0] != "index":
            op.name, op.props = "arith.constant", f"value = 0 : {op.types[1][0]}"
    stages = [LOWER, ("mlir-translate", "--mlir-to-cpp")]
    protos, lines = [], []
    for line in tools.stream(stages, cgen_mlir.generic(top), timeout=None).splitlines():
        if line.startswith("extern ") and line.endswith("] = {0};"):
            line = line.removeprefix("extern ").replace(" = {0};", ";")
        elif line.startswith("void ") and line.endswith("() {"):
            protos.append(line.replace("() {", "(void);"))
        lines.append(line)
    return HEADER + "\n".join(protos + lines) + "\n"


def main(argv=None):
    """Command line: structure an MLIR file into C."""
    return text_cli(__doc__, "mlir", _render, argv)


def _render(args):
    tools = runner(build=True)
    if tools is None:
        sys.exit("needs mlir-opt and mlir-translate on PATH, or docker")
    return structure(Path(args.mlir).read_text(encoding="utf-8"), tools)


if __name__ == "__main__":
    sys.exit(main())
