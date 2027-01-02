#!/usr/bin/env python3
"""The import graph of Python packages: module sizes, fan-in, fan-out, cycles, outside imports.

``a -> b`` where the source of ``a`` imports ``b`` at any depth; an import inside a function is
deferred. ``--group N`` merges modules into their first ``N`` name components. Usage is in
docs/design/README.md.
"""

import argparse
import ast
from collections import Counter
from pathlib import Path
import sys

import networkx as nx
from tqdm import tqdm


def sources(root):
    """``{dotted name: path}`` of the modules under the package directory ``root``."""
    root = Path(root).resolve()
    found = {}
    for path in sorted(root.rglob("*.py")):
        parts = (root.name, *path.relative_to(root).with_suffix("").parts)
        found[".".join(parts[: -1 if parts[-1] == "__init__" else None])] = path
    return found


def targets(name, path, tree):
    """``(imported dotted name, deferred)`` of every import in a module's syntax tree."""
    package = name.split(".") if path.name == "__init__.py" else name.split(".")[:-1]
    top = {id(node) for node in tree.body}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            base = ".".join([*base, *filter(None, [node.module])])
            names = [f"{base}.{alias.name}" for alias in node.names]
        else:
            continue
        yield from ((found, id(node) not in top) for found in names)


def graph(roots):
    """The modules of the packages at ``roots`` and the imports between and out of them."""
    modules = {name: path for root in roots for name, path in sources(root).items()}
    found = nx.DiGraph()
    for name, path in tqdm(modules.items(), desc="modules", unit="file", file=sys.stderr):
        text = path.read_text(encoding="utf-8")
        found.add_node(name, lines=text.count("\n"), external=Counter())
        for target, deferred in targets(name, path, ast.parse(text)):
            parts = target.split(".")
            prefixes = (".".join(parts[:n]) for n in range(len(parts), 0, -1))
            inner = next((prefix for prefix in prefixes if prefix in modules), None)
            if inner is None:
                found.nodes[name]["external"][parts[0]] += 1
            elif inner != name:
                eager = found.get_edge_data(name, inner, {"deferred": True})["deferred"]
                found.add_edge(name, inner, deferred=deferred and eager)
    return found


def grouped(found, depth):
    """The graph with every module merged into the first ``depth`` components of its name."""
    merged = nx.DiGraph()
    names = {name: ".".join(name.split(".")[:depth]) for name in found}
    for name, data in found.nodes(data=True):
        if names[name] not in merged:
            merged.add_node(names[name], lines=0, external=Counter())
        merged.nodes[names[name]]["lines"] += data["lines"]
        merged.nodes[names[name]]["external"] += data["external"]
    for source, target, deferred in found.edges(data="deferred"):
        source, target = names[source], names[target]
        if source != target:
            eager = merged.get_edge_data(source, target, {"deferred": True})["deferred"]
            merged.add_edge(source, target, deferred=deferred and eager)
    return merged


def cycles(found):
    """``(members, at_import)`` of each strongly connected component of several modules, largest
    first; ``at_import`` is whether a cycle remains without the deferred imports."""
    eager = nx.DiGraph(
        (source, target)
        for source, target, deferred in found.edges(data="deferred")
        if not deferred
    )
    at_import = [set(component) for component in nx.strongly_connected_components(eager)]
    for component in sorted(nx.strongly_connected_components(found), key=len, reverse=True):
        if len(component) > 1:
            yield sorted(component), any(len(component & other) > 1 for other in at_import)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("roots", nargs="+", help="package directories")
    parser.add_argument("--group", type=int, help="merge modules to this many name components")
    parser.add_argument("--mermaid", action="store_true", help="print the edges as a flowchart")
    parser.add_argument("--external", action="store_true", help="print outside imports only")
    args = parser.parse_args(argv)
    found = graph(args.roots)
    if args.group:
        found = grouped(found, args.group)
    if args.mermaid:
        print("flowchart LR")
        for source, target, deferred in sorted(found.edges(data="deferred")):
            arrow = "-.->" if deferred else "-->"
            print(f"    {source.replace('.', '_')} {arrow} {target.replace('.', '_')}")
        return
    if args.external:
        for name in sorted({name for _, ext in found.nodes(data="external") for name in ext}):
            counts = [ext[name] for _, ext in found.nodes(data="external") if name in ext]
            print(f"{name}\t{sum(counts)} imports\t{len(counts)} modules")
        return
    print("module\tlines\tfan-in\tfan-out")
    for name, lines in sorted(found.nodes(data="lines"), key=lambda item: -item[1]):
        print(f"{name}\t{lines}\t{found.in_degree(name)}\t{found.out_degree(name)}")
    for members, at_import in cycles(found):
        kind = "at import" if at_import else "through deferred imports"
        print(f"cycle of {len(members)} ({kind}): {' '.join(members)}")


if __name__ == "__main__":
    main()
