"""Scalar roles witnessed by certified executions before optimization."""

from functools import cache

from deity_informant_analysis.flow import semantics


@cache
def _condition(load, branch):
    """The sole data load supplies an input of the next instruction's condition."""
    if semantics.role(load).loads != 1:
        return False
    outputs, _ = semantics.deps(load)
    uses, _ = semantics.deps(branch)
    return any(("L", 0) in outputs.get(reg, ()) for reg in uses.get("PC", ()))


def _forms(mod, pc):
    """Only use fixed instruction forms or a certified set of fetched variants."""
    if mod.instruction_cells[pc]:
        return (mod.proof.fetches or {}).get(pc, ())
    return mod.access.codes(pc)


def _predicates(mod, scalars):
    """An observed edge joins a unique data source to a conditional transfer."""
    for pc, target in mod.proof.edges:
        reads = mod.proof.accesses.get((pc, False), ())
        if len(reads) != 1:
            continue
        (addr,) = reads
        if addr not in scalars:
            continue
        loads, branches = _forms(mod, pc), _forms(mod, target)
        if loads and branches and all(_condition(a, b) for a in loads for b in branches):
            yield int(addr)


def _constant(mod, addr):
    """Cell sets include every write in the calls. Check every initializer as well."""
    values = (mod.proof.cells or {}).get(addr, ())
    if len(values) != 1 or not mod.starts.size:
        return False
    if mod.paths is not mod.proof and (mod.paths.cells or {}).get(addr) != values:
        return False
    return (mod.starts[:, addr] == values[0]).all()


def roles(mod, owners):
    """Fallback roles of live RAM scalars, without changing storage or execution."""
    if mod.proof is None:
        return {}
    scalars = {
        addr
        for addr in mod.scalars.values()
        if mod.live[addr] and not mod.mem.io[addr] and not mod.instruction_cells[addr]
    }
    if not scalars:
        return {}
    found = dict.fromkeys(_predicates(mod, scalars), "predicate")
    for name, addr in mod.scalars.items():
        if addr in scalars and not owners.get(name) and _constant(mod, addr):
            if not any(
                lo <= addr <= hi for key, (lo, hi) in mod.allocations.items() if key != name
            ):
                found[addr] = "constant_state"
    return found
