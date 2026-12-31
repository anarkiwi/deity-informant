"""Parameter identities from the lifted register file and executable storage views."""

from deity_informant_6502.isa import REGISTER_NAMES

from . import emit, mlir

_REGISTER = {
    **{slot: name.lower() for slot, name in REGISTER_NAMES.items()},
    emit.KREG: "instance",
    emit.EXIT_THRESHOLD: "exit_threshold",
}
_ENTRY = {
    "(i8) -> ()": ("a",),
    "(i8, i8) -> ()": ("a", "status"),
}
_INDEXED = {
    "(i16, i16) -> i8": ("base", "position"),
    "(i16, i16, i8) -> ()": ("base", "position", "value"),
}


def _register(slot):
    if slot >= emit.SCRATCH:
        return f"scratch_{slot - emit.SCRATCH:04x}"
    return _REGISTER.get(slot)


def _origin(values, value):
    """An immediate or a constant-pool entry independent of the lookup arguments."""
    if values.const_of(value) is not None:
        return True
    read = values.defining(value, "memref.load")
    return (
        read
        and values.defining(read.args[0], "memref.get_global")
        and values.const_of(read.args[1]) is not None
    )


def _indexed(fn, signature):
    """Prove the global read or write uses base + position before rebasing."""
    blocks = fn.regions[0]
    if signature not in _INDEXED or len(blocks) != 1:
        return None
    block = blocks[0]
    if len(block.ops) < 2 or block.ops[-1].name != "func.return":
        return None
    access, ret = block.ops[-2:]
    params = _INDEXED[signature]
    if len(params) == 2:
        if access.name != "memref.load" or ret.args != access.res:
            return None
    elif access.name != "memref.store" or access.args[0] != block.args[2][0]:
        return None
    values = mlir.Values(blocks)
    ref, idx = access.args[-2:]
    cast = values.defining(idx, "arith.index_castui")
    if not cast or not values.defining(ref, "memref.get_global"):
        return None
    address = cast.args[0]
    if offset := values.defining(address, "arith.subi"):
        if not _origin(values, offset.args[1]):
            return None
        address = offset.args[0]
    add = values.defining(address, "arith.addi")
    if add and add.args == [v for v, _ in block.args[:2]]:
        return params
    return None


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
            params = _indexed(fn, signature)
        if params and all(params):
            semantics.parameters.setdefault(name, params)
