"""Preserve byte compositions and indexed storage in executable MLIR."""

from . import arithmetic, mlir


def _join(name):
    return f"""func.func private @{name}(%low: i8, %high: i8) -> i16 {{
    %lo = arith.extui %low : i8 to i16
    %hi = arith.extui %high : i8 to i16
    %bits = arith.constant 8 : i16
    %page = arith.shli %hi, %bits : i16
    %word = arith.ori %page, %lo : i16
    return %word : i16
    }}"""


def _indexed(name, obj, write):
    signature = ", %value: i8)" if write else ") -> i8"
    access = (
        f"memref.store %value, %data[%i] : {obj.typ}\nreturn"
        if write
        else f"%value = memref.load %data[%i] : {obj.typ}\nreturn %value : i8"
    )
    return f"""func.func private @{name}(%base: i16, %position: i16{signature} {{
    %data = memref.get_global @{obj.name} : {obj.typ}
    %address = arith.addi %base, %position : i16
    %origin = arith.constant {obj.low} : i16
    %relative = arith.subi %address, %origin : i16
    %i = arith.index_castui %relative : i16 to index
    {access}
    }}"""


class Views:
    """Intern pure joins and storage-specific indexed reads and writes across functions."""

    def __init__(self, reserved):
        self.reserved = reserved
        self.functions = {}

    def _name(self, base, build, *args):
        if base not in self.functions:
            name = base
            while name in self.reserved:
                name += "_"
            self.reserved.add(name)
            self.functions[base] = name, build(name, *args)
        return self.functions[base][0]

    def definitions(self):
        """Private helper definitions in first-use order."""
        return (text for _, text in self.functions.values())

    def lower(self, f, op, obj):
        """Keep operands in SSA evaluation order and preserve the original use location."""
        if op.name == "arith.ori" and tuple(op.types[1]) == ("i16",):
            pair = arithmetic.joined_bytes(f, op.res[0])
            if not pair or any(f.types[v] != "i8" for v in pair):
                return None
            name = self._name("word_join", _join)
            args = list(reversed(pair))
        elif obj and op.name in ("memref.load", "memref.store"):
            addition = f.defining(f.address(op), "arith.addi")
            if not addition or tuple(addition.types[1]) != ("i16",):
                return None
            write = op.name == "memref.store"
            action = "store" if write else "read"
            name = self._name(f"{action}_{obj.name}_at", _indexed, obj, write)
            args = [*addition.args, *op.args[:-2]]
        else:
            return None
        types = tuple(f.types[v] for v in args), op.types[1]
        kind = "words" if obj is None else "tables"
        where = f'"{kind}:{op.view_id}"'
        if op.where and op.where != "unknown":
            where += f"({op.where})"
        return mlir.Op("func.call", op.res, args, f"callee = @{name}", [], types, where=where)


def coverage(semantic, result):
    """Compare each planned semantic use to a surviving helper site in emitted C.

    A duplicated use can be covered by a single SSA definition. Additional
    operations elsewhere never compensate for a lost origin.
    """
    locations = {loc.partition("(")[0] for row in result.source_map.values() for loc in row}
    return {
        kind: {
            "considered": len(semantic[kind]),
            "missing": [
                i
                for i, row in enumerate(semantic[kind])
                if "view_id" not in row or f'"{kind}:{row["view_id"]}"' not in locations
            ],
        }
        for kind in ("words", "tables")
    }
