"""Partition function definitions by entry reachability."""

import networkx as nx


def owners(graph, entries):
    """Return the entry points reaching each function."""
    calls = nx.DiGraph((n, t) for n, targets in graph.items() for t in targets if t in graph)
    calls.add_nodes_from(entries)
    out = {}
    for e in entries:
        for n in nx.descendants(calls, e) | {e}:
            out[n] = out.get(n, frozenset()) | {e}
    return out
