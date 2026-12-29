"""Plan byte-indexed volatile views without converting byte offsets to record numbers."""

from dataclasses import dataclass, replace

from . import accessplan, cnodes as cn
from .func import is_write


@dataclass(frozen=True, slots=True)
class Bank:
    """An addressable register array and its optional repeated field layout."""

    name: str
    base: int
    size: int
    fields: tuple = ()
    count: int = 0


def _bank(names, base, size):
    reg = names(base)
    if not reg or reg.addr != base:
        return None
    name = reg.name.partition("_")[0]
    if reg.index == 0 and 0 < reg.stride <= size:
        row = tuple(names(base + i) for i in range(reg.stride))
        if all(
            r and r.index == 0 and r.base == base + i and r.stride == reg.stride
            for i, r in enumerate(row)
        ):
            count = 1
            while (count + 1) * reg.stride <= size and all(
                names(r.base + count * r.stride) == r._replace(index=count) for r in row
            ):
                count += 1
            return Bank(name, base, size, tuple(r.name for r in row), count)
    return Bank(name, base, size)


def banks(model):
    """Narrow exact banks take precedence over overlapping bus windows."""
    if not model or not model.names:
        return ()
    result = []
    for primary, size, addr in model.extra_banks:
        for base in (primary, addr):
            if bank := _bank(model.names, base, size):
                result.append(bank)
    for lo, hi, width in model.mirrors:
        if bank := _bank(model.names, lo, width):
            result.append(bank)
            if hi > lo + width:
                result.append(Bank(bank.name + "_BUS", lo, hi - lo))
    return tuple(sorted(set(result), key=lambda b: (b.size, b.base, b.name)))


@dataclass(frozen=True, slots=True)
class DeviceView:
    """Logical register view over a byte-addressed, externally backed object."""

    bank: Bank
    view: accessplan.View

    @property
    def name(self):
        if self.view.basis == "field":
            return self.view.role + "_AT"
        return self.bank.name + "_REG"

    @property
    def address(self):
        return self.bank.base + self.view.offset


def choose(f, op, sources):
    """Prefer a field when every target selects that field in a single bank."""
    mod = f.mod
    targets = set(sources or ())
    if mod.proof is not None:
        for pc in mod.copies_of(f.name, op.pc):
            if pc is not None:
                targets.update(mod.own_accesses(pc, is_write(op)))
    lo, hi = (min(targets), max(targets)) if targets else f.addr_iv(op)
    for bank in mod.banks:
        if not bank.base <= lo <= hi < bank.base + bank.size:
            continue
        if targets and bank.fields:
            stride = len(bank.fields)
            offset = (lo - bank.base) % stride
            if hi < bank.base + stride * bank.count and all(
                (a - lo) % stride == 0 for a in targets
            ):
                return DeviceView(bank, accessplan.View(bank.fields[offset], offset, True, "field"))
        return DeviceView(bank, accessplan.View(bank.name, 0, True, "bank"))
    return None


def emit(form, names, address):
    """Subtract and restore the same origin, keeping the complete address dependency."""
    if names.setdefault(form.name, form) != form:
        raise ValueError("inconsistent device view")
    index = accessplan.relative(address.node, form.address, modular=True)
    return replace(address, node=cn.call(form.name, index))


def definitions(views):
    """The host handles bus effects. C layout types allocate no storage."""
    if not views:
        return
    yield "#include <stddef.h>"
    for bank in sorted({v.bank for v in views}, key=lambda b: (b.base, b.size)):
        guard = f"CGEN_DEVICE_{bank.name}_DEFINED"
        yield f"#ifndef {guard}"
        yield f"#define {guard}"
        yield "typedef union {"
        yield f"  volatile uint8_t bytes[{bank.size}];"
        if bank.fields:
            fields = ", ".join(f.lower() for f in bank.fields)
            yield f"  struct {{ volatile uint8_t {fields}; }} row[{bank.count}];"
        yield f"}} di_{bank.name};"
        yield "#endif"
    for form in sorted(views, key=lambda v: v.name):
        member = "bytes" if form.view.basis == "bank" else "row[0]." + form.view.role.lower()
        yield (
            f"#define {form.name}(offset) (0x{form.bank.base:04X} + "
            f"offsetof(di_{form.bank.name}, {member}) + (offset))"
        )
