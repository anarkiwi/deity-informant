"""Export per-stage optimization features from recorded lifts as JSON Lines."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from deity_informant import batch
from deity_informant.cgen import mlir

from . import experiment


def profile(path):
    """Hash the original bytes and measure the parsed module. Count defined functions,
    their basic blocks and successor edges. Group memory accesses by instruction PC.
    """
    data = Path(path).read_bytes()
    if not data.strip():
        raise ValueError(f"empty MLIR capture: {path}")
    top = mlir.parse(data.decode("utf-8"), module=True)
    ops, sites = Counter(), defaultdict(Counter)
    functions = blocks = edges = 0
    for op in top.walk():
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
    """Yield recordings in caller order and their stages in call order, excluding source
    text."""
    for directory in directories:
        root = Path(directory).resolve()
        manifest = root / "case.json"
        saved = json.loads(manifest.read_text()) if manifest.is_file() else {}
        for stage in experiment.stages(root):
            yield {
                "case_id": saved.get("case", {}).get("name", root.name),
                "stage": int(stage.path.name),
                "path": str(stage.path),
                "pipeline": stage.pipeline.render(),
                "metrics": saved.get("metrics", {}),
                **{key: profile(stage.path / name) for key, name in experiment.FILES.items()},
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
