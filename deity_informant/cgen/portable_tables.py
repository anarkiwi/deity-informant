"""Lower instance-dependent constants to immutable MLIR lookup tables."""

from itertools import count

from .mlir import Op


class Tables:
    """Intern typed tables across the functions of a module."""

    def __init__(self, reserved=()):
        self.globals = []
        self._symbols = {}
        taken = set(reserved)
        names = (f"lookup_{i}" for i in count())
        self._names = (name for name in names if name not in taken)

    def table(self, element, values):
        """Return the symbol and memref type of a constant vector."""
        key = element, tuple(map(int, values))
        if key not in self._symbols:
            name = next(self._names)
            shape = f"{len(values)}x{element}"
            ref = f"memref<{shape}>"
            dense = ", ".join(map(str, key[1]))
            props = (
                f"constant, initial_value = dense<[{dense}]> : tensor<{shape}>, "
                f'sym_name = "{name}", sym_visibility = "private", type = {ref}'
            )
            self.globals.append(Op("memref.global", [], [], props, []))
            self._symbols[key] = name, ref
        return self._symbols[key]

    def lower(self, f, op, fresh):
        """Replace one arith.kfam using the full table indexed by unsigned instance."""
        (result,) = op.res
        inputs, (element,) = op.types
        values = f.ktabs[result]

        def make(kind, res, args, types, props=""):
            return Op(
                kind,
                [res],
                args,
                props,
                [],
                types,
                parent=op.parent,
                pc=op.pc,
                loc=op.loc,
                where=op.where,
            )

        first = int(values[0])
        if all(int(value) == first for value in values):
            return [
                make("arith.constant", result, [], ((), (element,)), f"value = {first} : {element}")
            ]
        name, ref = self.table(element, values)
        table, index = fresh(), fresh()
        return [
            make("memref.get_global", table, [], ((), (ref,)), f"name = @{name}"),
            make("arith.index_castui", index, list(op.args), (inputs, ("index",))),
            make("memref.load", result, [table, index], ((ref, "index"), (element,))),
        ]
