"""Machine facts for the planner, keyed by original PC, direction and bus slot."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from copy import copy

from awhbitahl import factsources
from darc_cyty import because
from darc_cyty.because import cell_because

from .infojson import plain
from .program import code_facts


def _scope(facts):
    """Retain the owner's proof scope separately from the number of observed calls."""
    if facts is None:
        return None
    keys = ("entry", "form", "kind", "scope", "calls", "closed", "ok", "how", "side", "from")
    summary = facts.summary()
    records = []
    for cert in facts.certificates:
        rec = {k: cert[k] for k in keys if k in cert}
        if "exact" in cert:
            rec["exact"] = cert["exact"]["claim"]
        records.append(rec)
    return dict(summary, certificates=records)


def _slots(facts):
    """Preserve overlapping slots. Keep facts with no slot attribution under None."""
    if facts is None:
        return {}
    placed = dict(facts.slots or {})
    seen = defaultdict(set)
    for (pc, write, _), targets in placed.items():
        seen[pc, write].update(targets)
    for key, targets in facts.accesses.items():
        if rest := targets - seen[key]:
            placed[*key, None] = rest
    return placed


def _copies(program):
    """Index native instance rows once. Zero denotes an absent instruction in a copy."""
    copies = defaultdict(list)
    for j, fn in enumerate(program.funcs):
        for row in fn.get("copy_pcs", ()):
            origin = next((pc for pc in row if pc), None)
            for i, pc in enumerate(row):
                if pc:
                    copies[pc].append(
                        {"function": f"f{j}", "origin": origin, "copy": i, "entry": fn["copies"][i]}
                    )
    return copies


def _role(modes, write, slot):
    if slot is None:
        return "unresolved"
    if not write and modes and modes <= {"indx", "indy"} and slot in (0, 1):
        return ("pointer_low", "pointer_high")[slot]
    return "data"


def _sources(program):
    """An origin ID names one start state or synthetic run, as in awhbitahl."""
    if program.proof is None:
        return {}, {}
    try:
        src = factsources.Sources(program.synthetic or program.proof)
    except factsources.Unsourced:
        return {}, {}
    slots = src.by["slot"]
    for (pc, write, _, slot, addr, _), ids in src.by.get("bank_value", {}).items():
        slots[pc, write, slot, addr].update(ids)
    return src.origins, {"slot": slots, "access": src.by["access"]}


def _sites(program, mod, sources):
    joined = code_facts(program)
    certified = _slots(program.proof)
    synthetic = _slots(getattr(program.synthetic, "facts", None))
    targets = _slots(joined) if joined is not program.proof else certified
    copies = _copies(program)
    banks = defaultdict(lambda: defaultdict(list))
    for pc, write, bank, slot, addr in sorted(joined.bank_values or {}):
        banks[pc, write, slot][bank].append(addr)
    keys = certified.keys() | synthetic.keys() | targets.keys()
    for key in sorted(keys, key=lambda k: (*k[:2], -1 if k[2] is None else k[2])):
        pc, write, slot = key
        modes = mod.access.modes(pc)
        kind, base = ("access", key[:2]) if slot is None else ("slot", key)
        origins = sources.get(kind, {})
        row = {
            "pc": pc,
            "write": write,
            "slot": slot,
            "role": _role(modes, write, slot),
            "modes": sorted(modes),
            "copies": copies.get(pc, []),
            "targets": sorted(targets.get(key, ())),
            "certified": sorted(certified.get(key, ())),
            "synthetic": sorted(synthetic.get(key, ())),
        }
        row["origins"] = {
            str(a): sorted(origins.get((*base, a), ()))
            for a in sorted(set(row["certified"] + row["synthetic"] + row["targets"]))
        }
        if key in banks:
            row["banks"] = dict(banks[key])
        if pairs := (joined.bases or {}).get(key):
            row["bases"] = sorted(pairs)
        yield row


def explain(program, mod, address):
    """Resolve a physical byte with the same layout and cell decisions used by the lift."""
    if program.extents is None or mod.decided is None:
        return None
    return plain(because(program.extents, mod.decided, int(address)))


def _bytes(program, mod, sites, requested):
    """Index mirrors by covered byte and reserve full layout queries for requested bytes."""
    if program.extents is None or mod.decided is None:
        return {}
    addresses = sorted({a for site in sites for a in site["targets"]})
    mirrors = defaultdict(list)
    for m in mod.decided.mirrors:
        for a in addresses[bisect_left(addresses, m.lo) : bisect_right(addresses, m.hi)]:
            mirrors[a].append(m)
    cells = copy(mod.decided)
    cells.unread = set(cells.unread)
    out = {}
    for a in addresses:
        cells.mirrors = mirrors.get(a, ())
        out[str(a)] = dict(cell_because(cells, a), kind=program.extents.kind(a))
    for a in sorted(set(requested)):
        out[str(a)] = explain(program, mod, a)
    return out


def collect(program, mod, *, explain_addresses=()):
    """Return the evidence used by the lift, without modifying the program or module.

    Each site's targets are the joined facts admitted by the lift. Certified and
    synthetic targets retain their original domains, including rejected stores.
    The because table contains cell decisions plus layout kinds. Request full
    object boundaries and fact keys with explain_addresses or query explain().
    """
    origins, sources = _sources(program)
    sites = [] if program.proof is None else list(_sites(program, mod, sources))
    return plain(
        {
            "scopes": {
                "certified": _scope(program.proof),
                "synthetic": _scope(getattr(program.synthetic, "facts", None)),
            },
            "origins": origins,
            "sites": sites,
            "because": _bytes(program, mod, sites, explain_addresses),
        }
    )
