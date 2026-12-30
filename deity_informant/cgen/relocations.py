"""Separate address operands from the executable body at MLIR linkage."""

from collections import defaultdict
from itertools import count

from . import mlir, portable_tables


def _operands(op):
    if op.name in ("memref.load", "memref.store"):
        yield len(op.args) - 1
        if op.name == "memref.store":
            yield 0
    elif op.name == "func.call" and op.prop("callee") not in ("@io_read", "@io_write", "@trap"):
        yield from range(len(op.args))
    elif op.name in ("arith.addi", "arith.subi") and op.types[1][0] in ("index", "i16"):
        yield from range(len(op.args))


def separate(ops, init):
    """Allocate immutable operands by use, preserving independent relocations of equal values."""
    tables = portable_tables.Tables(op.prop("sym_name") for op in ops)
    values = defaultdict(list)
    uses = defaultdict(list)
    for fn in ops:
        if fn.name != "func.func" or fn.prop("sym_name") == init:
            continue
        body = [op for block in fn.regions[0] for op in block.ops]
        constants = {op.res[0]: op for op in body if op.name == "arith.constant"}
        for op in body:
            for i in _operands(op):
                definition = constants.get(op.args[i])
                if definition and (typ := definition.types[1][0]) in ("i8", "i16", "index"):
                    uses[op].append((i, typ, len(values[typ])))
                    values[typ].append(definition.int_prop("value"))
    pools = {typ: tables.table(typ, data) for typ, data in values.items()}
    for fn in ops:
        if fn.name != "func.func":
            continue
        fresh = (f"%reloc{i}" for i in count()).__next__
        for block in fn.regions[0]:
            body = []
            for op in block.ops:
                for i, typ, pos in uses.get(op, ()):
                    name, ref = pools[typ]
                    base, index, value = fresh(), fresh(), fresh()
                    body.append(
                        mlir.Op(
                            "memref.get_global", [base], [], f"name = @{name}", [], ((), (ref,))
                        )
                    )
                    body.append(
                        mlir.Op(
                            "arith.constant",
                            [index],
                            [],
                            f"value = {pos} : index",
                            [],
                            ((), ("index",)),
                        )
                    )
                    body.append(
                        mlir.Op(
                            "memref.load",
                            [value],
                            [base, index],
                            "",
                            [],
                            ((ref, "index"), (typ,)),
                            where=op.where,
                        )
                    )
                    op.args[i] = value
                body.append(op)
            block.ops = body
    return tables.globals + ops
