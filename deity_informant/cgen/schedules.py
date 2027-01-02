"""Production MLIR and LLVM pass schedules."""

from llvm_irbridge import GVN, LLVM, MLIR, PRINT, Pass

#: The passes of each step of the optimization: promote cells, inline the callees not marked
#: ``no_inline``, fold.
STEPS = {
    "promote": ("canonicalize", "mem2reg"),
    "inline": ("inline", "symbol-dce"),
    "simplify": ("canonicalize", "cse"),
    "propagate": ("sccp", "canonicalize", "cse"),
}
OPTIMIZE = MLIR.module(*(step for steps in STEPS.values() for step in steps))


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
UNUSED = MLIR.module("remove-dead-values", "symbol-dce")
MATERIALIZE = ("mlir-opt", MLIR.module("canonicalize", "cse", "symbol-dce"), *PRINT)
