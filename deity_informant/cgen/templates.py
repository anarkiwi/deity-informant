"""Derive structural families from guarded state transitions."""

from collections import defaultdict

import networkx as nx

from . import patterns


def _references(tree):
    """State operands, including guard inputs and indirect indices."""
    if isinstance(tree, dict):
        for key, value in tree.items():
            if key in ("cell", "element", "at") and isinstance(value, int):
                yield value
            elif key in ("stream", "from", "source") and isinstance(value, list):
                yield from (item for item in value if isinstance(item, int))
            yield from _references(value)
    elif isinstance(tree, list):
        for child in tree:
            yield from _references(child)


def _components(rows):
    """Collapse carried dependencies while retaining boundary inputs and sinks."""
    owners = {row["high"]: a for a, row in rows.items() if "high" in row}
    owners.update({a: a for a in rows})
    graph = nx.DiGraph()
    graph.add_nodes_from(rows)
    for a, row in rows.items():
        inputs = set(row.get("by", ())) | set(row.get("source", ()))
        inputs.update(_references(row.get("moves", [])))
        for source in inputs:
            graph.add_edge(owners.get(source, source), a)
    for members in sorted(nx.strongly_connected_components(graph), key=min):
        if members.isdisjoint(rows):
            continue
        yield {
            "members": sorted(members),
            "inputs": sorted({v for a in members for v in graph.predecessors(a)} - members),
            "outputs": sorted({v for a in members for v in graph.successors(a)} - members),
        }


def _skeleton(moves, address, high):
    """Keep operators, widths and operand equalities. Bind each literal separately."""
    bindings = []
    names = defaultdict(dict)
    names["address"][address] = "self"
    if high is not None:
        names["address"][high] = "high"

    def walk(node, key):
        if isinstance(node, dict):
            return tuple((k, walk(v, k)) for k, v in sorted(node.items()))
        if isinstance(node, list):
            return ("list", tuple(walk(v, key) for v in node))
        if not isinstance(node, int) or isinstance(node, bool) or key in ("bits", "half", "carry"):
            return node
        kind = {
            "cell": "address",
            "element": "address",
            "at": "address",
            "stream": "address",
            "source": "address",
            "pc": "instruction",
            "seq": "order",
        }.get(key)
        slot = len(bindings)
        bindings.append(node)
        identity = names[kind].setdefault(node, len(names[kind])) if kind else None
        return ("parameter", slot, identity)

    return walk(moves, None), bindings


def _generalize(shape, columns):
    """Specialize constant columns. Distinct positions retain independent parameters."""
    if not isinstance(shape, tuple):
        return shape
    if shape and shape[0] == "parameter":
        values = columns[shape[1]]
        return values[0] if len(set(values)) == 1 else {"parameter": shape[1]}
    if shape and shape[0] == "list":
        return [_generalize(child, columns) for child in shape[1]]
    return {k: _generalize(v, columns) for k, v in shape}


def instantiate(template, bindings):
    """Substitute a member's parameters in an inferred transition tree."""
    if isinstance(template, list):
        return [instantiate(child, bindings) for child in template]
    if isinstance(template, dict):
        if template.keys() == {"parameter"}:
            return bindings[template["parameter"]]
        return {k: instantiate(v, bindings) for k, v in template.items()}
    return template


def discover(updates):
    """Find exact structural matches. A match alone never licenses a rewrite."""
    rows = {
        int(a): row
        for group in ("elements", "words", "cells")
        for a, row in updates.get(group, {}).items()
    }
    recovered = patterns.recover(updates)
    groups = defaultdict(list)
    unresolved = []
    for a, row in sorted(rows.items()):
        moves = row.get("moves")
        if not moves or any("load" in m and "value" not in m["load"] for m in moves):
            unresolved.append(a)
            continue
        high = row.get("high")
        shape, values = _skeleton(moves, a, high)
        form = recovered[a]
        groups[form.kind, 8 if high is None else 16, shape].append((a, values))
    families = []
    for (kind, width, shape), group in groups.items():
        members, bindings = zip(*group)
        template = _generalize(shape, list(zip(*bindings, strict=True)))
        for a, values in group:
            if instantiate(template, values) != rows[a]["moves"]:
                raise ValueError("transition template lost evidence")
        families.append(
            {
                "kind": kind,
                "bits": width,
                "members": list(members),
                "moves": template,
                "bindings": list(bindings),
            }
        )
    return {"components": list(_components(rows)), "families": families, "unresolved": unresolved}
