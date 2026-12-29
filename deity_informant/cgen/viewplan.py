"""Select logical views without changing ownership of any storage byte."""

from dataclasses import dataclass

from . import playloop


@dataclass(frozen=True)
class Store:
    """An indexed store and its exact value relation to the selector."""

    pcs: tuple[int, ...]
    base: int
    update: str | None


def store(f, op, base):
    """Recognize a constant clear or a copy of the zero-extended index."""
    value = op.args[0]
    _, index = f.split(f.address(op))
    definition = f.defs.get(index)
    update = None
    if f.const_of(value) == 0:
        update = "clear"
    elif definition and definition.name == "arith.extui" and definition.args[0] == value:
        update = "index_copy"
    return Store(tuple(f.mod.copies_of(f.name, op.pc)), base, update)


def candidates(mod, anchor):
    """Collect state, field, common consumer and indexed write evidence."""
    cell = mod.element_cells.get(anchor, mod.calls_do.get(anchor))
    if (
        cell
        and anchor in mod.recurrences
        and mod.recurrences[anchor].kind != cell.role
        and playloop.kind(cell) == playloop.KINDS.get(cell.role, cell.role)
    ):
        yield "recurrence", mod.recurrences[anchor].kind
    if cell:
        yield "state", playloop.kind(cell)
    if anchor in mod.field_roles:
        yield "field", mod.field_roles[anchor]["role"] + "_field"
    targets = mod.store_anchors.get(anchor, ())
    if anchor in mod.access_roles:
        yield "access", mod.access_roles[anchor]["role"] + "_array"
    if not targets:
        return
    rows = [mod.access_roles.get(a, {}) for a in targets]
    roles = {row.get("role") for row in rows}
    if len(roles) == 1 and None not in roles:
        yield "uniform", roles.pop() + "_array"
    common = set.intersection(*(set(row.get("feeds", ())) for row in rows))
    if common:
        yield "consumer", "_".join(sorted(common)) + "_array"
    updates = {site.update for site in mod.view_stores[anchor]}
    if len(updates) == 1 and None not in updates:
        yield "update", updates.pop() + "_view"


def choose(mod, anchor):
    """Resolve one view for all participating sites, preserving physical aliases."""
    choices = dict(candidates(mod, anchor))
    choices["fallback"] = "array"
    rule = next(iter(choices))
    targets = sorted(mod.store_anchors.get(anchor, ()))
    reason = None
    if rule == "fallback":
        reason = "no common role or update" if targets else "unknown store targets"
    return {
        "anchor": anchor,
        "targets": targets,
        "stores": mod.view_stores.get(anchor, []),
        "choices": choices,
        "rule": rule,
        "reason": reason,
    }
