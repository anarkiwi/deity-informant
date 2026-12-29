"""Exact affine supports of the certified access slots in a planner checkpoint.

Fields of a template differ by translation alone. This is a relation on target
sets: it proves neither common runtime selectors nor independence of the accesses.
"""

from bisect import bisect_left
from collections import defaultdict
from itertools import pairwise
from math import gcd


def _support(addresses):
    """Largest positive step dividing every displacement, with inclusive gaps."""
    if len(addresses) == 1:
        return None, 1, ()
    base = addresses[0]
    stride = gcd(*(b - a for a, b in pairwise(addresses)))
    count = (addresses[-1] - base) // stride + 1
    holes = tuple(
        ((a - base) // stride + 1, (b - base) // stride - 1)
        for a, b in pairwise(addresses)
        if b - a > stride
    )
    return stride, count, holes


def _template(key, sites):
    role, slot, write, stride, count, holes = key
    return {
        "role": role,
        "slot": slot,
        "write": write,
        "stride": stride,
        "count": count,
        "holes": [list(gap) for gap in holes],
        "fields": [{"base": base, "sites": sites[base]} for base in sorted(sites)],
    }


def _pairs(templates):
    """All translations fitting within one stride, without choosing a row alignment."""
    for i, template in enumerate(templates):
        step = template["stride"]
        if step is None or step == 1:
            continue
        bases = [f["base"] for f in template["fields"]]
        for left, base in enumerate(bases):
            for right in range(left + 1, bisect_left(bases, base + step, left + 1)):
                yield {"template": i, "left": left, "right": right, "offset": bases[right] - base}


def discover(facts):
    """Group certified sites by role, bus slot, direction and translation-invariant support.

    A field covers base + stride * i for 0 <= i < count outside holes. A
    singleton has no determined stride. Sites index facts["sites"], pairs index
    templates and their fields. Conflicts report differences from the joined
    targets, including synthetic additions. Empty or unbound sites stay unresolved.
    """
    groups = defaultdict(lambda: defaultdict(list))
    conflicts, unresolved = [], []
    for i, site in enumerate(facts["sites"]):
        certified = set(site["certified"])
        joined = set(site["targets"])
        if joined != certified:
            conflicts.append(
                {
                    "site": i,
                    "extra": sorted(joined - certified),
                    "missing": sorted(certified - joined),
                }
            )
        if not certified or site["slot"] is None:
            unresolved.append(i)
            continue
        addresses = sorted(certified)
        key = site["role"], site["slot"], site["write"], *_support(addresses)
        groups[key][addresses[0]].append(i)
    templates = [_template(key, sites) for key, sites in groups.items()]
    return {
        "templates": templates,
        "pairs": list(_pairs(templates)),
        "conflicts": conflicts,
        "unresolved": unresolved,
    }
