"""Read the standard MLIR and sidecar from deity-informant-zcode."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from llvm_irbridge import ir


@dataclass(frozen=True, slots=True)
class Program:
    """A recovered module with indexed definitions and its original text for EmitC."""

    mlir: str
    metadata: dict
    module: ir.Op
    functions: dict[str, ir.Op]


def load(directory: str | Path, *, image: bytes | None = None) -> Program:
    """Check the symbol inventory, entry and poison count, and optionally the story digest."""
    root = Path(directory)
    meta = json.loads((root / "program.json").read_bytes())
    if image is not None and sha256(image).hexdigest() != meta["sha256"]:
        raise ValueError("story digest mismatch")
    text = (root / "program.mlir").read_text(encoding="utf8")
    module = ir.parse(text, unregistered=False)
    if module.name != "builtin.module":
        raise ValueError("expected an MLIR module")
    definitions = {}
    runtime = set()
    for op in module.regions[0][0].ops:
        if op.name == "func.func":
            name = op.prop("sym_name")
            if op.regions[0]:
                definitions[name] = op
            else:
                runtime.add(name)
    if not definitions or definitions.keys() != meta["functions"].keys():
        raise ValueError("function definitions differ from metadata")
    if sorted(runtime) != meta["runtime"]:
        raise ValueError("runtime declarations differ from metadata")
    if meta["entry"] is not None and meta["entry"] not in {"@" + key for key in definitions}:
        raise ValueError("unknown entry")
    if sum(op.name == "ub.poison" for op in module.walk()) != meta["poison"]:
        raise ValueError("poison count differs from metadata")
    return Program(text, meta, module, definitions)
