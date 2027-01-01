"""Record surviving MLIR operations and map C code lines to their execution sites."""

from collections import defaultdict

from . import cost, mlir, traps
from .marks import numbered


def structure(files, classes):
    """Count definitions and transfers in standalone C and copies folded into indexed code."""
    lines = [line for text in files.values() for line in text.splitlines()]
    return {
        "functions": sum(
            line.endswith(") {") and (line[0].isalnum() or line[0] == "_") for line in lines
        ),
        "folded": sum(len(row["copies"]) - 1 for row in classes if row["folded"]),
        "gotos": sum(line.lstrip(" ").startswith("goto ") for line in lines),
    }


class Sites:
    """Opaque operation labels travel through the compiler's ordinary location map."""

    def __init__(self, mod):
        self.mod = mod
        self.sites = []
        self.order = []
        self.lines = defaultdict(dict)
        self.used = set()
        self.status = set()
        self.pieces = {}

    def annotate(self, ops, frames=()):
        """Distinguish operations even when their source instruction is shared."""
        for fn in ops:
            if fn.name != "func.func" or not fn.regions[0]:
                continue
            name = fn.prop("sym_name")
            values = mlir.Values(fn.regions[0])
            if not fn.prop("sym_visibility") and len(values.blocks[0].args) == 2:
                self.status.add(name)
            for op in values.walk():
                key = op.prop("callee") if op.name == "func.call" else None
                special = ("tag", "frame") if op in frames else None
                if key == "@trap":
                    trap = values.const_of(op.args[0])
                    if trap is None:
                        raise ValueError("nonconstant trap index")
                    special = ("trap", trap, name)
                elif key and key.rstrip("_").endswith(("_io_read", "_io_write")):
                    special = ("check", "zone", op, name, None)
                elif key and key.rstrip("_").endswith("_codechk"):
                    special = ("check", "codechk", op, name, cost.trap_after(values, op))
                elif key and not op.pc and key[1:] in self.mod.lifted:
                    special = ("tag", "frame")
                if special or op.pc:
                    tag = f'"site:{len(self.sites)}"'
                    self.sites.append((name, op, op.where, special))
                    op.where = tag + (f"({op.where})" if op.where and op.where != "unknown" else "")

    def record(self, filename, mapping):
        """Keep operation order within each line, including inlined expressions."""
        marks = self.mod.marks
        # EmitC schedules each block once per unit. A terminator can span many lines.
        visits = {}
        for line, locations in mapping.items():
            plain = []
            for where in locations:
                if not where.startswith('"site:'):
                    plain.append(where)
                    continue
                name, op, origin, special = self.sites[numbered(where, "site")]
                plain.append(origin)
                if special and special[0] == "trap":
                    self.used.add(special[1])
                if not special and op.parent not in visits:
                    visits[op.parent] = marks.visit()
                rec = special or ("pc", name, op.parent, visits[op.parent], [op])
                k = marks.add(rec)
                self.order.append(k)
                if special or line not in self.lines[filename]:
                    self.lines[filename][line] = k
            mapping[line] = tuple(plain)

    def finish(self, prepared, program, files, maps, lines):
        """Build the emission inventory and optionally add directives with adjusted maps."""
        context = {"stores": program.stores or {}, "jumps": program.jumps or {}}
        detail = traps.trap_info(prepared.funcs, prepared.traps, prepared.whys, self.used, context)
        emission, locate = cost.emission(self.mod, self.order, detail)
        if lines:
            for name, source in files.items():
                if name not in maps:
                    continue
                body, adjusted = [], {}
                for i, text in enumerate(source.splitlines(keepends=True), 1):
                    if text.strip() and not text.startswith("#"):
                        k = self.lines[name].get(i)
                        frame = (
                            text.rstrip() == "}" or text.endswith(") {\n") and not text[0].isspace()
                        )
                        n, label = (
                            locate(k) if k is not None else (1, "frame" if frame else "runtime")
                        )
                        body.append(f'#line {n} "{label}"\n')
                    body.append(text)
                    if i in maps[name]:
                        adjusted[len(body)] = maps[name][i]
                files[name] = "".join(body)
                maps[name] = adjusted
        return {
            "emission": emission,
            "traps": {k: key for key, k in prepared.traps.items() if k in self.used},
            "trap_info": detail,
            "trap_kinds": traps.count_kinds(detail),
            "status": sorted(self.status.intersection(name for _, name in program.entries)),
            "source_maps": maps,
        }
