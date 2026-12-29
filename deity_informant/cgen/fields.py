"""Physical storage for promoted arrays, with logical names for C and the inventory."""

from dataclasses import dataclass

from pycparser import c_ast

from . import cnodes as cn


@dataclass(frozen=True)
class Fields:
    """Arrays in declaration order, each mapped to original machine addresses."""

    arrays: dict
    backing: str | None

    @classmethod
    def plan(cls, mod, *, compact=False):
        """Collect disjoint fields after cell promotion and semantic naming."""
        arrays = {
            mod.field_name(i, offset): tuple((int(a) + offset) & 0xFFFF for a in bases)
            for i, (bases, fields) in enumerate(mod.state.structs)
            for offset in fields
        }
        # Independent bases let an 8-bit target index each array directly.
        return cls(arrays, None if compact or len(arrays) <= 1 else "cgen_fields")

    def definition(self):
        """The aggregate definition in the state translation unit."""
        return cn.decl(
            self.backing,
            "struct cgen_fields",
            c_ast.InitList([cn.inits(name + "_INIT") for name in self.arrays]),
        )

    def header(self, image):
        """Type, field views and per-image initializers shared by translation units."""
        if self.backing:
            yield "struct cgen_fields {"
            for name, addresses in self.arrays.items():
                yield f"uint8_t {name}[{len(addresses)}];"
            yield "};"
            for name in self.arrays:
                yield f"#define {name} {self.backing}.{name}"
        for name, addresses in self.arrays.items():
            yield f"#define {name}_INIT " + cn.hexes(image[a] for a in addresses)
