"""Classify word composition by exhaustive low and high byte producers."""


def classify(low, high):
    """Classify only exhaustive producer sets, independently of storage pairing."""
    a, b = ({x["kind"] for x in half} for half in (low, high))
    if not a or not b or "unresolved" in a | b:
        return "unknown"
    if a == b == {"constant"}:
        return "constant_bytes"
    if a == b == {"load"}:
        return "indexed_bytes"
    if a == b == {"state"}:
        return "state_bytes"
    if b <= {"predicate", "constant"} and "predicate" in b:
        return "selected_high"
    if a == {"constant"}:
        return "fixed_low" if len({x["value"] for x in low}) == 1 else "selected_low"
    if b == {"constant"}:
        return "fixed_high" if len({x["value"] for x in high}) == 1 else "selected_high"
    if a == {"state"} or b == {"state"}:
        return "state_low" if a == {"state"} else "state_high"
    if a == {"load"} and "constant" in b and b <= {"constant", "load", "state"}:
        return "selected_high"
    if {"mask", "bitwise"} & (a | b):
        return "packed_bits"
    if a | b <= {"arithmetic", "constant"} and "arithmetic" in a & b:
        return "arithmetic"
    if a == {"load"} and b == {"arithmetic"}:
        operators = {x["operator"] for x in high}
        if operators == {">>"}:
            return "shifted_high"
        if operators == {"+"}:
            return "added_high"
    if any({"arithmetic", "load"} <= kinds for kinds in (a, b)):
        return "loaded_or_updated"
    return "unknown"
