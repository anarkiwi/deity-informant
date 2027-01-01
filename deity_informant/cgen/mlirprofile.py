"""Offline evidence for a generic-form MLIR module before C representation choices."""

import hashlib
from collections import Counter
from dataclasses import dataclass

from . import mlir

_SYMBOLS = {
    f"@{name}"
    for name in ("M", "G", "trap", "codechk", "io_read", "io_write", "io_read.d", "io_write.d")
}


def _conventional(symbol):
    """Whether ``symbol`` is one of the lift's, or its access of an array ``@__ld.M.r0_9.s``."""
    if symbol in _SYMBOLS:
        return True
    access, _, rest = symbol.partition(".")
    array, *bounds = rest.removesuffix(".s").split(".")
    if access not in ("@__ld", "@__st") or array not in ("M", "G") or len(bounds) > 1:
        return False
    low, _, high = bounds[0][1:].partition("_") if bounds else ("0", "", "0")
    return low.isdecimal() and high.isdecimal() and all(b[0] == "r" for b in bounds)


def _walk(op, path):
    yield op, path
    for r, region in enumerate(op.regions):
        for b, block in enumerate(region):
            for i, child in enumerate(block.ops):
                yield from _walk(child, f"{path}/{r}.{b}.{i}")


def operation_ids(top):
    """Module-local identities indexed by operation, in region/block/operation order."""
    return dict(_walk(top, "0"))


def _check_order(text, ids):
    """Check that a supplied tree has the optimizer output's operation order."""
    heads = iter(ids)
    depth = 0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("})"):
            depth -= 1
            if depth < 0:
                raise ValueError("unexpected MLIR region end")
            continue
        if not line or line.startswith(("//", "#", "^", "}, {")):
            continue
        op = next(heads, None)
        if op is None or f'"{op.name}"(' not in line:
            raise ValueError("MLIR operation order mismatch")
        depth += bool(op.regions)
    if depth or next(heads, None) is not None:
        raise ValueError("incomplete MLIR module")


def _residues(op):
    """Explicit lift conventions, excluding strings in locations and attribute values."""
    if op.name.startswith(("di.", "cgen.")) or op.name == "arith.kfam":
        yield op.name
    for key in ("sym_name", "name", "callee", "global_name"):
        if symbol := op.prop(key):
            if key == "sym_name":
                symbol = "@" + symbol
            if _conventional(symbol):
                yield symbol
    for name in op.properties:
        name = name.strip('"')
        if name == "site" or name.startswith(("di.", "cgen.")):
            yield name


@dataclass(frozen=True, slots=True)
class Operation:
    """One occurrence, including the opaque spelling inside loc(...)."""

    id: str
    name: str
    location: str
    types: tuple[str, ...]
    residues: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Profile:
    """A lossless optimizer output with a structural index independent of live SSA objects."""

    module: str
    operations: tuple[Operation, ...]

    def plain(self):
        """Count each SSA result and block argument once, regardless of use count."""
        return {
            "schema": 1,
            "module": self.module,
            "sha256": hashlib.sha256(self.module.encode()).hexdigest(),
            "ops": dict(Counter(o.name for o in self.operations)),
            "dialects": dict(Counter(o.name.partition(".")[0] for o in self.operations)),
            "types": dict(Counter(t for o in self.operations for t in o.types)),
            "residues": dict(Counter(r for o in self.operations for r in o.residues)),
            "operations": [
                {
                    "id": o.id,
                    "name": o.name,
                    "location": o.location,
                    "types": list(o.types),
                    "residues": list(o.residues),
                }
                for o in self.operations
            ],
        }

    def verify(self):
        """Recompute this profile from its exact optimizer output."""
        verify(self.plain())


def capture(text, top=None):
    """Freeze the optimizer's generic-form output, optionally reusing its freshly parsed tree."""
    try:
        supplied = top is not None
        if not supplied:
            top = mlir.parse(text)
        if top is None or top.name != "builtin.module" or len(top.regions) != 1:
            raise ValueError("expected one builtin.module")
        ids = operation_ids(top)
        if supplied:
            _check_order(text, ids)
        operations = []
        for op, path in ids.items():
            if len(op.args) != len(op.types[0]) or len(op.res) != len(op.types[1]):
                raise ValueError(f"MLIR operand or result arity mismatch at {path}")
            types = tuple(op.types[1]) + tuple(
                typ for region in op.regions for block in region for _, typ in block.args
            )
            operations.append(
                Operation(path, op.name, op.where, types, tuple(sorted(_residues(op))))
            )
        return Profile(text, tuple(operations))
    except (AssertionError, IndexError) as exc:
        raise ValueError("invalid generic-form MLIR") from exc


def verify(record, text=None):
    """Reparse and compare all saved evidence offline, optionally against a separate module."""
    if not isinstance(record, dict) or not isinstance(record.get("module"), str):
        raise ValueError("missing optimizer module")
    if capture(record["module"] if text is None else text).plain() != record:
        raise ValueError("MLIR profile differs from module")
