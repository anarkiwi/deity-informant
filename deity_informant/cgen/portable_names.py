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


def hints(ops, entries, semantics, *, mod=None):
    """Name retained register positions, including private functions exported across units."""
    lifted = getattr(mod, "lifted", {})
    for fn in ops:
        if fn.name != "func.func":
            continue
        name, signature = fn.prop("sym_name"), fn.prop("function_type")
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
            params = tuple(_register(mod.regfile[i]) for i in original.takes)
        else:
            continue
        if params and all(params):
            semantics.parameters.setdefault(name, params)
