"""Recover logical device indices passed between private functions as byte offsets."""

from collections import defaultdict
from itertools import count

import networkx as nx
from deity_informant_emitc import locations

from . import mlir


def _sources(functions, slots):
    """Record the actual operand at every call, including recursive edges."""
    incoming = defaultdict(list)
    for caller, f in functions.items():
        for op in f.walk():
            if op.name != "func.call":
                continue
            callee = op.prop("callee")[1:]
            if callee not in functions:
                continue
            for i, value in enumerate(op.args):
                literal = f.const_of(value)
                source = slots.get((caller, value)) if literal is None else literal & 255
                incoming[callee, i].append((caller, op, source))
    return incoming


def _groups(roles, incoming):
    """Unify forwarding paths only upstream of selected operands."""
    graph = nx.Graph()
    pending = list(roles)
    while pending:
        slot = pending.pop()
        graph.add_node(slot)
        for _, _, source in incoming[slot]:
            if isinstance(source, tuple):
                if source not in graph:
                    pending.append(source)
                graph.add_edge(slot, source)
    return nx.connected_components(graph)


def _geometry(group, incoming, roles, names):
    registers = set().union(*(roles.get(slot, ()) for slot in group))
    kinds = {(reg.stride, reg.selector) for reg in registers}
    if len(kinds) != 1 or not all(incoming[k] for k in group):
        return None
    stride, selector = kinds.pop()
    offsets = {v for k in group for _, _, v in incoming[k] if not isinstance(v, tuple)}
    if not offsets or None in offsets or stride > 255 or any(v % stride for v in offsets):
        return None
    if any(names(r.base + v) != r._replace(index=v // stride) for v in offsets for r in registers):
        return None
    return stride, selector


def _adapt(functions, params, semantics, incoming):
    """Reconstruct the original offset once for remaining non-device uses."""
    reserved = {v for f in functions.values() for v in f.types}
    fresh = (v for i in count() if (v := f"%selector{i}") not in reserved).__next__
    prefixes = defaultdict(list)
    constants = {}
    indices = {key: fresh() for key in sorted(params)}
    direct = defaultdict(dict)

    def literal(fn, value):
        if (fn, value) not in constants:
            result = constants[fn, value] = fresh()
            prefixes[fn].append(
                mlir.Op("arith.constant", [result], [], f"value = {value} : i8", [], ([], ["i8"]))
            )
        return constants[fn, value]

    for key, index in indices.items():
        fn, i = key
        stride, selector = params[key]
        entry = functions[fn].blocks[0]
        offset, typ = entry.args[i]
        entry.args[i] = index, typ
        labels = list(semantics.parameters[fn])
        labels[i] = selector
        semantics.parameters[fn] = tuple(labels)
        where = locations.encode("offset", fn, i)
        tag = locations.name_of(where)
        semantics.values[tag] = f"{selector}_offset"
        if semantics.flow is not None:
            semantics.flow.weak.discard(key)
            semantics.flow.origins.add(tag)
        scale = literal(fn, stride)
        prefixes[fn].append(
            mlir.Op(
                "arith.muli",
                [offset],
                [index, scale],
                "",
                [],
                (["i8", "i8"], ["i8"]),
                where=where,
            )
        )
        direct[fn][offset] = index
        for caller, op, source in incoming[key]:
            op.args[i] = (
                indices[source] if isinstance(source, tuple) else literal(caller, source // stride)
            )
    for fn, ops in prefixes.items():
        block = functions[fn].blocks[0]
        for op in ops:
            op.parent = block
        block.ops[:0] = ops
        functions[fn].index()
    return direct


def recover(functions, private, operands, semantics, names):
    """Require a complete internal ABI and one group geometry on every participating edge."""
    slots = {
        (name, v): (name, i)
        for name in private
        if name in semantics.parameters
        for i, (v, typ) in enumerate(functions[name].blocks[0].args)
        if typ == "i8"
    }
    roles = defaultdict(set)
    for fn, uses in operands.items():
        for reg, offset in uses.values():
            if slot := slots.get((fn, offset)):
                roles[slot].add(reg)
    if not roles:
        return {}
    incoming = _sources(functions, slots)
    params = {}
    for group in _groups(roles, incoming):
        if geometry := _geometry(group, incoming, roles, names):
            params.update(dict.fromkeys(group, geometry))
    return _adapt(functions, params, semantics, incoming)
