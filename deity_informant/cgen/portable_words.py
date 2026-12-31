"""Carry proven low/high pairs as single SSA words across executable MLIR edges."""

from collections import Counter, defaultdict, deque
from dataclasses import replace
from itertools import count
import re

import networkx as nx

from . import arithmetic, mlir, portable_masked


def _join(fn):
    """Verify the pure byte composition emitted by portable_views."""
    blocks = fn.regions[0]
    if (
        fn.prop("sym_visibility") != "private"
        or len(blocks) != 1
        or [t for _, t in blocks[0].args] != ["i8", "i8"]
    ):
        return False
    block = blocks[0]
    end = block.ops[-1]
    if end.name != "func.return" or tuple(end.types[0]) != ("i16",):
        return False
    if any(not op.name.startswith("arith.") for op in block.ops[:-1]):
        return False
    lo, hi = block.args
    return arithmetic.joined_bytes(mlir.Values(blocks), end.args[0]) == (hi[0], lo[0])


def _whole(f, pair):
    part = arithmetic.word_part(f, pair[0])
    if (
        part
        and part[1] == arithmetic.LOW_CALL
        and arithmetic.word_part(f, pair[1]) == (part[0], arithmetic.HIGH_CALL)
    ):
        return part[0]
    return None


def _literal(f, inputs):
    """Compose like-kind literals, retaining poison only when both bytes are undefined."""
    if all(f.defining(v, "ub.poison") for v in inputs):
        return f.defs[inputs[0]]
    low, high = map(f.const_of, inputs)
    if low is not None and high is not None:
        word = (low & 255) | ((high & 255) << 8)
        return replace(f.defs[inputs[0]], props=f"value = {word} : i16")
    return None


def _incoming(f, pair, available, joins, dom):
    """Require a word on every edge, distinguishing parallel edges of a terminator."""
    low, high = pair
    if low == high or low not in f.arg_src or f.arg_block[low] is not f.arg_block.get(high):
        return []
    edges = []
    for (term, i, _), (_, j, _) in zip(f.arg_src[low], f.arg_src[high], strict=True):
        inputs = term.args[i], term.args[j]
        word = available.get(inputs) or _whole(f, inputs)
        if word is None:
            word = _literal(f, inputs)
        if word is None and any(f.defining(v, "ub.poison") for v in inputs):
            return []
        if not word and inputs in joins:
            block = term.parent.name
            while block in dom:
                if word := joins[inputs].get(block):
                    break
                if block == dom[block]:
                    break
                block = dom[block]
        edges.append((term, i, j, word))
    seeds = sum(not w for _, _, _, w in edges)
    if seeds:
        header = f.arg_block[low].name
        only_pack = all(f.uses[v] == 1 for v in pair)
        # Replacing a lone join on its own edge also saves the split on the other paths.
        dedicated = (
            seeds == 1
            and only_pack
            and header in joins.get(pair, ())
            and all(word or term.name == "cf.br" for term, _, _, word in edges)
        )
        if seeds < len(edges) and (dedicated or seeds < len(joins.get(pair, ()))):
            return edges
        # A conditional seed must replace a header pack or the sole use of both lanes.
        if pair not in joins or (seeds != 1 and not only_pack):
            return []
        carried = False
        for term, _, _, word in edges:
            block = term.parent.name
            while block in dom and block != header and dom[block] != block:
                block = dom[block]
            if block == header:
                if not word and not only_pack:
                    return []
                carried |= isinstance(word, str)
            elif not word and term.name != "cf.br" and header not in joins[pair] and not only_pack:
                return []
        if not carried:
            return []
    return edges


def _forwarded(f, pair):
    """Successor arguments receiving both lanes of a promoted word."""
    low, high = pair
    for term in dict.fromkeys(f.users.get(low, ())):
        if term.succs and high in term.args:
            for dest, indices, _ in term.edges():
                arguments = {term.args[i]: k for k, i in enumerate(indices)}
                if low in arguments and high in arguments:
                    yield dest, arguments[low], arguments[high]


def _cycles(f, pairs, blocks):
    """A loop may carry a word through several mutually dependent block parameters."""
    graph = nx.DiGraph()
    nodes = set(pairs)
    for pair in pairs:
        for dest, i, j in _forwarded(f, pair):
            args = blocks[dest].args
            forwarded = args[i][0], args[j][0]
            if forwarded in nodes:
                graph.add_edge(pair, forwarded)
    groups = {}
    for group in nx.strongly_connected_components(graph):
        if len(group) > 1:
            groups.update(dict.fromkeys(group, sorted(group)))
    return groups


def _promotions(f, pending, blocks, available, joins, dom, fresh):
    """Commit a component only when every edge supplies both lanes."""
    groups = _cycles(f, pending, blocks)
    used = set()
    while pending:
        pair = pending.popleft()
        if not used.isdisjoint(pair):
            continue
        group = groups.get(pair, (pair,))
        lanes = {v for member in group for v in member}
        if len(lanes) != 2 * len(group) or not used.isdisjoint(lanes):
            continue
        available.update((key, fresh()) for key in group)
        incoming = [_incoming(f, key, available, joins, dom) for key in group]
        if not all(incoming):
            for key in group:
                del available[key]
            continue
        used.update(lanes)
        for key, sources in zip(group, incoming, strict=True):
            yield from sources
            for dest, i, j in _forwarded(f, key):
                args = blocks[dest].args
                pending.append((args[i][0], args[j][0]))


def _branch(term, changes):
    """Remove high lanes and replace low lanes without renumbering other edge positions."""
    if term.name != "cf.br":
        sizes = [sum(changes.get(i, True) is not None for i in idx) for _, idx, _ in term.edges()]
        props = dict(term.properties)
        props["operandSegmentSizes"] = f"array<i32: 1, {sizes[0]}, {sum(sizes[1:])}>"
        if term.name == "cf.switch":
            cases = ", ".join(map(str, sizes[1:]))
            props["case_operand_segments"] = f"array<i32: {cases}>" if cases else "array<i32>"
        term.props = ", ".join(f"{key} = {value}" for key, value in props.items())
    keep = [i for i in range(len(term.args)) if changes.get(i, True) is not None]
    term.args = [changes.get(i, term.args[i]) for i in keep]
    term.types = (["i16" if i in changes else term.types[0][i] for i in keep], [])


def _fuse(op, origins):
    locations = dict.fromkeys(v for v in (op.where, *origins) if v and v != "unknown")
    if len(locations) > 1:
        op.where = "fused[" + ", ".join(locations) + "]"
    elif locations:
        op.where = next(iter(locations))


def _lower(block, lanes, fresh):
    block.args = [
        (lanes[v][0], "i16") if v in lanes else (v, t)
        for v, t in block.args
        if v not in lanes or not lanes[v][1]
    ]
    body, cache = [], {}

    def extract(kind, args, typ, where, props=""):
        result = fresh()
        body.append(
            mlir.Op(
                kind,
                [result],
                args,
                props,
                [],
                (["i16"] * len(args), [typ]),
                parent=block,
                where=re.sub(r'"tables:\d+"', '"lane"', where),
            )
        )
        return result

    for op in block.ops:
        for i, v in enumerate(op.args):
            if v not in lanes:
                continue
            if v not in cache:
                word, high = lanes[v]
                if high:
                    bits = extract("arith.constant", [], "i16", op.where, "value = 8 : i16")
                    word = extract("arith.shrui", [word, bits], "i16", op.where)
                cache[v] = extract("arith.trunci", [word], "i8", op.where)
            op.args[i] = cache[v]
        body.append(op)
    block.ops = body


def _rewrite(f, calls):
    joins = defaultdict(dict)
    for op in calls:
        joins[tuple(op.args)][op.parent.name] = op.res[0]
    pending = deque(pair for pair in joins if pair[0] in f.arg_src and pair[1] in f.arg_src)
    direct = {pair: word for pair in joins if (word := _whole(f, pair))}
    fresh = (v for i in count() if (v := f"%diword{i}") not in f.types).__next__
    masked, merges = portable_masked.merges(f, fresh)
    direct.update(masked)
    pending.extend(merges)
    if not pending and not direct:
        return {}
    graph = nx.DiGraph()
    graph.add_nodes_from(b.name for b in f.blocks)
    graph.add_edges_from((b.name, dst) for b in f.blocks for dst in b.ops[-1].succs)
    entry = f.blocks[0].name
    dom = nx.immediate_dominators(graph, entry)
    dom[entry] = entry
    blocks = {b.name: b for b in f.blocks}
    available, edits = direct.copy(), defaultdict(dict)
    for term, i, j, source in _promotions(f, pending, blocks, available, joins, dom, fresh):
        if isinstance(source, mlir.Op):
            literal, source = source, fresh()
            term.parent.ops.insert(
                -1, replace(literal, res=[source], types=([], ["i16"]), parent=term.parent)
            )
        elif not source:
            source = fresh()
            seed = replace(
                calls[0],
                args=[term.args[i], term.args[j]],
                res=[source],
                parent=term.parent,
                where=term.where,
            )
            term.parent.ops.insert(-1, seed)
        edits[term].update({i: source, j: None})
    if not available:
        return {}
    aliases = {}
    discard = set()
    for op in calls:
        if word := available.get(tuple(op.args)):
            aliases[op.res[0]] = word
            for user in dict.fromkeys(f.users.get(op.res[0], ())):
                _fuse(user, [op.where])
            op.parent.ops.remove(op)
    for key, value in aliases.items():
        while value in aliases:
            value = aliases[value]
        aliases[key] = value
    for pair in direct:
        for arg in pair:
            if inst := f.defining(arg, "arith.trunci"):
                discard.add(inst)
    for term, changes in edits.items():
        for i in changes:
            if op := f.defining(term.args[i], "arith.trunci"):
                discard.add(op)
                _fuse(term, [op.where])
    discard.update(
        shift for inst in tuple(discard) if (shift := f.defining(inst.args[0], "arith.shrui"))
    )
    lanes = {
        v: (word, high)
        for (lo, hi), word in available.items()
        if (lo, hi) not in direct
        for v, high in ((lo, False), (hi, True))
    }
    for term, changes in edits.items():
        _branch(term, changes)
    for block in f.blocks:
        _lower(block, lanes, fresh)
    refs = Counter()
    for op in f.walk():
        op.args = [aliases.get(v, v) for v in op.args]
        refs.update(op.args)
    for kind in ("arith.trunci", "arith.shrui"):
        for op in discard:
            if op.name == kind and not refs[op.res[0]]:
                op.parent.ops.remove(op)
                refs.subtract(op.args)
    return aliases


def carry(ops):
    """Preserve word SSA and return proven joins before linkage splits their callers."""
    funcs = [fn for fn in ops if fn.name == "func.func" and fn.regions[0] and fn.regions[0][0].ops]
    helpers = {"@" + fn.prop("sym_name") for fn in funcs if _join(fn)}
    if not helpers:
        return set()
    unused = helpers.copy()
    for fn in funcs:
        blocks = fn.regions[0]
        calls = [
            op
            for b in blocks
            for op in b.ops
            if op.name == "func.call" and op.prop("callee") in helpers
        ]
        if calls:
            _rewrite(mlir.Values(blocks), calls)
            unused.difference_update(
                op.prop("callee") for block in blocks for op in block.ops if op.name == "func.call"
            )
    if unused:
        ops[:] = [op for op in ops if "@" + op.prop("sym_name") not in unused]
    return {name[1:] for name in helpers - unused}
