"""Pass entry-owned scratch storage through the final call graph."""

import networkx as nx
from pycparser import c_ast as c
from wayward_eagle.c import query

from . import cnodes as cn


def _signature(decl):
    """Add the context parameter without changing shared prototype nodes."""
    params = [p for p in decl.type.args.params if not isinstance(p, c.Typename)]
    params.append(cn.decl("ctx", "struct cgen_scratch *"))
    decl.type = c.FuncDecl(c.ParamList(params), decl.type.type)


def _body(fn, active, names, entry):
    def replace(node):
        if isinstance(node, c.ID) and node.name in names:
            return c.StructRef(cn.ident("ctx"), "." if entry else "->", node, node.coord)
        return None

    fn.body = query.replaced(fn.body, replace)
    for node in cn.walk(fn.body):
        if isinstance(node, c.FuncCall) and node.name.name in active:
            arg = cn.ident("ctx")
            args = node.args.exprs if node.args else []
            node.args = c.ExprList([*args, c.UnaryOp("&", arg) if entry else arg])
    if entry:
        fn.body.block_items.insert(
            0, cn.decl("ctx", "struct cgen_scratch", c.InitList([cn.const(0)]))
        )


def scope(nodes, entries, names):
    """One frame per public entry, shared by reachable helpers that use its fields."""
    calls = nx.DiGraph()
    users = set()
    for fn in nodes:
        if isinstance(fn, c.FuncDef):
            caller = fn.decl.name
            calls.add_node(caller)
            for node in cn.walk(fn.body):
                if isinstance(node, c.FuncCall):
                    calls.add_edge(caller, node.name.name)
                elif isinstance(node, c.ID) and node.name in names:
                    users.add(caller)
    calls.add_node("")
    calls.add_edges_from((u, "") for u in users)
    active = nx.ancestors(calls, "")
    helpers = active - entries
    declared = set()
    for fn in nodes:
        decl = fn.decl if isinstance(fn, c.FuncDef) else fn
        if isinstance(decl, c.Decl) and decl.name in active:
            if decl.name in helpers and decl not in declared:
                _signature(decl)
                declared.add(decl)
            if isinstance(fn, c.FuncDef):
                _body(fn, helpers, names, decl.name in entries)
