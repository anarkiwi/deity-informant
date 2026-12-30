"""Export per-stage optimization features from MLIR captures as JSON Lines."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from . import experiment, mlir
from .. import batch


def _module(text):
    """Parse generic MLIR, asking mlir-opt to print custom syntax without running passes."""
    try:
        return mlir.parse(text)
    except (AssertionError, ValueError):
        prefix = mlir.runner(tools=("mlir-opt",))
        if prefix is None:
            raise RuntimeError("mlir-opt required to normalize custom MLIR syntax") from None
        argv = ["mlir-opt", "--allow-unregistered-dialect", *mlir.PRINT]
        return mlir.parse(mlir.invoke(prefix, argv, text))


def profile(path):
    """Hash the original bytes and measure the parsed module. Count defined functions,
    their basic blocks and successor edges. Group memory accesses by instruction PC.
    """
    data = Path(path).read_bytes()
    top = _module(data.decode("utf-8"))
    if top is None:
        raise ValueError(f"empty MLIR capture: {path}")
    ops, sites = Counter(), defaultdict(Counter)
    functions = blocks = edges = 0
    for op in experiment.walk(top):
        name = op.name
        if name in ("func.func", "llvm.func"):
            count = sum(bool(b.ops) for region in op.regions for b in region)
            functions += bool(count)
            blocks += count
        edges += len(op.succs)
        if name in ("func.call", "llvm.call") and (callee := op.prop("callee")):
            name += " " + callee
        ops[name] += 1
        if name in ("memref.load", "memref.store", "llvm.load", "llvm.store") or name.startswith(
            ("func.call @__ld.", "func.call @__st.", "llvm.call @__ld.", "llvm.call @__st.")
        ):
            sites["unknown" if op.pc is None else hex(op.pc)][name] += 1
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "ops": dict(ops),
        "memory_by_pc": dict(sites),
        "functions": functions,
        "blocks": blocks,
        "edges": edges,
    }


def rows(directories):
    """Yield captures in caller order and stages in numeric order, excluding source text."""
    for directory in directories:
        root = Path(directory).resolve()
        manifest = root / "case.json"
        saved = json.loads(manifest.read_text()) if manifest.is_file() else {}
        stages = (p for p in root.iterdir() if p.is_dir() and p.name.isdecimal())
        for stage in sorted(stages, key=lambda p: int(p.name)):
            yield {
                "case_id": saved.get("case", {}).get("name", root.name),
                "stage": int(stage.name),
                "path": str(stage),
                "flags": json.loads((stage / "flags.json").read_text()),
                "metrics": saved.get("metrics", {}),
                "input": profile(stage / "input.mlir"),
                "baseline": profile(stage / "baseline.mlir"),
            }


def _capture(directory):
    return list(rows([directory]))


def main(argv=None):
    """Write one JSON object per captured stage."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    batch.add_arguments(parser)
    args = parser.parse_args(argv)
    with args.out.open("w", encoding="utf-8") as stream:
        for capture in batch.run(_capture, args.directories, args=args, unit="capture"):
            for row in capture:
                stream.write(json.dumps(row, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
