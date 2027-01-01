"""Structure the MLIR of ``tools/pcode2mlir.py`` and lower it to C through EmitC.

``python tools/structure.py IN.mlir [-o OUT.c]``: ``mlir-opt`` (``lift-cf-to-scf``, then the
EmitC conversions) and ``mlir-translate``, from ``PATH`` or else the ``di-mlir`` Docker image
(``docker/mlir.Dockerfile``, built when absent).
"""

import sys
from pathlib import Path

from deity_informant.cgen import mlir as cgen_mlir
from deity_informant.cgen.mlir import run
from pcode2c import text_cli  # pylint: disable=wrong-import-order

LIFT = ["--canonicalize", "--cse", "--mem2reg", "--lift-cf-to-scf", "--canonicalize", "--cse"]
LOWER = ["--canonicalize", "--cse", "--convert-to-emitc", "--reconcile-unrealized-casts"]
LOWER += ["--form-expressions"]
HEADER = "#include <stdint.h>\n#include <stddef.h>\n#include <stdbool.h>\n"


def runner(build=False):
    """The command prefix running the MLIR tools: none when ``mlir-opt`` and ``mlir-translate``
    are on ``PATH``, else ``docker run``; None when neither is available."""
    return cgen_mlir.runner(build, tools=("mlir-opt", "mlir-translate"))


def structure(mlir, prefix):
    """C text for the ``cf`` MLIR ``mlir``: structured by ``lift-cf-to-scf`` and printed by
    EmitC. Undefined (``ub.poison``) values lifting introduces on untaken paths become zero."""
    scf = run(prefix, ["mlir-opt", *LIFT], mlir)
    top = cgen_mlir.parse(scf)
    for op in top.walk():
        if op.name == "ub.poison" and op.types[1][0] != "index":
            op.name, op.props = "arith.constant", f"value = 0 : {op.types[1][0]}"
    emitc = run(prefix, ["mlir-opt", *LOWER], cgen_mlir.generic(top))
    protos, lines = [], []
    for line in run(prefix, ["mlir-translate", "--mlir-to-cpp"], emitc).splitlines():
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
    prefix = runner(build=True)
    if prefix is None:
        sys.exit("needs mlir-opt and mlir-translate on PATH, or docker")
    return structure(Path(args.mlir).read_text(encoding="utf-8"), prefix)


if __name__ == "__main__":
    sys.exit(main())
