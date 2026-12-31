"""Recover masked unsigned word merges, including edge-proven high bytes."""

from collections import defaultdict
from dataclasses import replace

from . import arithmetic, mlir


def _equalities(f):
    """Map constants back to their compared SSA values on single-entry equality arms."""
    edges = defaultdict(list)
    for block in f.blocks:
        term = block.ops[-1]
        for dest, _, case in term.edges():
            edges[dest].append((term, case))
    equal = {}
    for dest, preds in edges.items():
        if len(preds) != 1:
            continue
        ((term, case),) = preds
        if term.name != "cf.cond_br":
            continue
        cmp = f.defining(term.args[0], "arith.cmpi")
        if cmp and cmp.types[0][0] == "i8" and cmp.int_prop("predicate") == int(not case):
            for a, b in (cmp.args, cmp.args[::-1]):
                if (value := f.const_of(b)) is not None:
                    equal[dest, value] = a
    return equal


def _high(f, v):
    mask = f.defining(v, "arith.andi")
    if not mask:
        return None
    for hi, bits in (mask.args, mask.args[::-1]):
        part = arithmetic.word_part(f, hi)
        if not part or part[1] != arithmetic.HIGH_CALL or f.const_of(bits) is None:
            continue
        trunc = f.defs[hi]
        shift = f.defs[trunc.args[0]]
        if f.uses[hi] == 1 and f.uses[shift.res[0]] == 1 and shift.parent is mask.parent:
            return part[0], mask, shift, trunc, (f.const_of(bits) & 255) << 8 | 255
    return None


def _mask_word(spec, fresh):
    """Apply the high-byte mask once at full width, preserving the low byte."""
    source, mask, shift, trunc, bits = spec
    block = shift.parent
    literal, word = fresh(), fresh()
    const = mlir.Op(
        "arith.constant",
        [literal],
        [],
        f"value = {bits} : i16",
        [],
        ([], ["i16"]),
        parent=block,
        where=mask.where,
    )
    operation = replace(mask, res=[word], args=[source, literal], types=(["i16", "i16"], ["i16"]))
    i = block.ops.index(shift)
    block.ops[i:i] = [const, operation]
    shift.args[0] = word
    trunc.res = list(mask.res)
    block.ops.remove(mask)
    return word


def merges(f, fresh):
    """Require a common source for low and masked high on every incoming edge."""
    groups = defaultdict(list)
    for arg, incoming in f.arg_src.items():
        if f.types[arg] == "i8":
            groups[f.arg_block[arg].name].append((arg, incoming))
    if not groups:
        return {}, []
    equal = _equalities(f)
    masks, words, pairs = {}, {}, []
    for group in groups.values():
        if len(group) < 2:
            continue
        lows = {}
        highs = []
        for arg, incoming in group:
            inputs = [term.args[i] for term, i, _ in incoming]
            parts = [arithmetic.word_part(f, v) for v in inputs]
            if all(p and p[1] == arithmetic.LOW_CALL for p in parts):
                lows[tuple(p[0] for p in parts)] = (arg, inputs)
                continue
            values = [
                equal.get((term.parent.name, f.const_of(v)), v)
                for (term, _, _), v in zip(incoming, inputs, strict=True)
            ]
            specs = [_high(f, v) for v in values]
            if all(specs):
                highs.append((arg, incoming, values, specs))
        for high, incoming, values, specs in highs:
            if not (low := lows.pop(tuple(s[0] for s in specs), None)):
                continue
            pairs.append((low[0], high))
            for (term, i, _), lo, hi, spec in zip(incoming, low[1], values, specs, strict=True):
                if hi not in masks:
                    masks[hi] = _mask_word(spec, fresh)
                term.args[i] = hi
                words[lo, hi] = masks[hi]
    if pairs:
        f.index()
    return words, pairs
