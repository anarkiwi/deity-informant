"""Parameter identities from the lifted register file and executable storage views."""

from deity_informant_6502.isa import REGISTER_NAMES

from . import emit

_REGISTER = {
    **{slot: name.lower() for slot, name in REGISTER_NAMES.items()},
    emit.KREG: "instance",
    emit.EXIT_THRESHOLD: "exit_threshold",
}
_ENTRY = {
    "(i8) -> ()": ("a",),
    "(i8, i8) -> ()": ("a", "status"),
}


def _register(slot):
    if slot >= emit.SCRATCH:
        return f"scratch_{slot - emit.SCRATCH:04x}"
    return _REGISTER.get(slot)


def _destination(origin):
    """``(register, operation, pc)`` of a ``"register:N:op"("0xPC"`` name, None without one."""
    _, _, rest = origin.partition('"register:')
    name, mark, rest = rest.partition('"("0x')
    slot, _, kind = name.partition(":")
    return (int(slot), kind, rest.partition('"')[0]) if mark and slot.isdecimal() else None


def _destinations(fn, flow):
    """Match the original producer, excluding callers, address calculations and fused sites."""
    for block in fn.regions[0]:
        for op in block.ops:
            if op.where == '"field_index"':
                if flow is not None:
                    flow.origins.add("field_index")
                yield "field_index", "field_index"
                continue
            if not op.where.startswith('"site:') or tuple(op.types[1]) != ("i8",):
                continue
            origin = op.where.partition(" at ")[0]
            if "fused[" in origin or not (target := _destination(origin)):
                continue
            slot, kind, pc = target
            if kind != op.name and not (
                kind == "memref.load"
                and op.name == "func.call"
                and '"tables:' in origin
                and op.prop("callee").startswith("@read_")
            ):
                continue
            if label := REGISTER_NAMES.get(slot):
                yield op.where.split('"', 2)[1], f"reg_{label.lower()}_{pc}"


def hints(ops, entries, semantics, *, mod=None):
    """Name retained register positions, including private functions exported across units."""
    lifted = getattr(mod, "lifted", {})
    for fn in ops:
        if fn.name != "func.func":
            continue
        semantics.values.update(_destinations(fn, semantics.flow))
        name, signature = fn.prop("sym_name"), fn.prop("function_type")
        if name in semantics.parameters:
            continue
        weak = ()
        if name in entries:
            params = _ENTRY.get(signature)
        elif name in lifted:
            original = mod.by_name.get(name)
            if (
                not original
                or not original.private
                or original.op.prop("function_type") != signature
                or len(original.takes) != len(original.op.regions[0][0].args)
                or any(not 0 <= i < len(mod.regfile) for i in original.takes)
            ):
                continue
            slots = [mod.regfile[i] for i in original.takes]
            params = tuple(map(_register, slots))
            weak = ((name, i) for i, slot in enumerate(slots) if slot in REGISTER_NAMES)
        else:
            continue
        if params and all(params):
            semantics.parameters[name] = params
            if semantics.flow is not None:
                semantics.flow.weak.update(weak)
