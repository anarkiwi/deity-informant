"""Preserve byte compositions and indexed storage in executable MLIR."""

from deity_informant_emitc import locations as locs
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


def located(kind, op):
    """Tag a surviving executable view with its source location."""
    where = locs.encode(kind, op.view_id)
    if op.where and op.where != "unknown":
        where += f"({op.where})"
    return where


class Views:
    """Intern pure joins and storage-specific indexed reads and writes across functions."""

    def __init__(self, reserved):
        self.reserved = reserved
        self.functions = {}
        self.parameters = {}

    def helper_name(self, base, build, *args, parameters):
        if base not in self.functions:
            name = base
            while name in self.reserved:
                name += "_"
            self.reserved.add(name)
            self.functions[base] = name, build(name, *args)
            self.parameters[name] = parameters
        return self.functions[base][0]

    def definitions(self):
        """Private helper definitions in first-use order."""
        return (text for _, text in self.functions.values())

    def lower(self, f, op, obj, fresh):
        """Keep operands in SSA evaluation order and preserve the original use location."""
        prefix = []
        if op.name == "arith.ori" and tuple(op.types[1]) == ("i16",):
            pair = arithmetic.joined_bytes(f, op.res[0])
            if not pair or any(f.types[v] != "i8" for v in pair):
                return None
            name = self.helper_name("word_join", _join, parameters=("low", "high"))
            args = list(reversed(pair))
        elif obj and op.name in ("memref.load", "memref.store"):
            address = f.address(op)
            addition = f.defining(address, "arith.addi")
            if f.types[address] != "i16":
                return None
            if addition:
                args = [*addition.args, *op.args[:-2]]
            elif arithmetic.joined_bytes(f, address):
                zero = fresh()
                prefix.append(
                    mlir.Op(
                        "arith.constant",
                        [zero],
                        [],
                        "value = 0 : i16",
                        [],
                        ((), ("i16",)),
                        where=op.where,
                    )
                )
                args = [address, zero, *op.args[:-2]]
            else:
                return None
            write = op.name == "memref.store"
            action = "store" if write else "read"
            params = ("base", "position", "value") if write else ("base", "position")
            name = self.helper_name(
                f"{action}_{obj.name}_at", _indexed, obj, write, parameters=params
            )
        else:
            return None
        types = (
            tuple(f.types[v] for v in args) if obj is None else ("i16", "i16", *op.types[0][:-2])
        )
        kind = "words" if obj is None else "tables"
        return (
            *prefix,
            mlir.Op(
                "func.call",
                op.res,
                args,
                f"callee = @{name}",
                [],
                (types, op.types[1]),
                where=located(kind, op),
            ),
        )
