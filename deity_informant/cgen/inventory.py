"""Optional storage audit at the C AST and header planning boundary."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from cloudchaymber.isa import OPCODES
from pycparser import c_ast

from . import cnodes as cn
from .program import code_facts

enabled = ContextVar("storage_inventory", default=False)


@contextmanager
def collect():
    """Include the storage inventory in translation info within this context."""
    token = enabled.set(True)
    try:
        yield
    finally:
        enabled.reset(token)


def _uses(parts, registers):
    owners = defaultdict(set)
    io = []
    for part in parts:
        fn = part.node
        if not isinstance(fn, c_ast.FuncDef):
            continue
        for node in cn.walk(fn.body):
            if isinstance(node, c_ast.ID):
                owners[node.name].add(fn.decl.name)
            if not isinstance(node, c_ast.FuncCall) or node.name.name not in (
                "io_write",
                "io_read",
            ):
                continue
            addr = node.args.exprs[0]
            group = next(
                (
                    x.name.name
                    for x in cn.walk(addr)
                    if isinstance(x, c_ast.FuncCall) and x.name.name in registers
                ),
                None,
            )
            form = (
                ("group" if isinstance(addr, c_ast.FuncCall) else "group_offset")
                if group
                else ("named" if isinstance(addr, c_ast.ID) and addr.name in registers else "raw")
            )
            io.append(
                {
                    "function": fn.decl.name,
                    "operation": node.name.name,
                    "form": form,
                    "group": group,
                }
            )
    return owners, io


def _state(mod):
    for addr in mod.state.scalars:
        yield mod.var_name(addr), "scalar", [int(addr)], 1
    for i, (bases, fields) in enumerate(mod.state.structs):
        for offset in fields:
            yield mod.field_name(i, offset), "field", [int(a + offset) for a in bases], len(bases)
    for reg, width in sorted(mod.structs.items()):
        yield f"rv{reg}", "result", [], (width + 7) // 8


def _evidence(moves, program):
    paths = code_facts(program)
    roles = defaultdict(set)
    for section in ("cells", "words", "elements"):
        for addr, row in moves[section].items():
            roles[addr].add(row["role"])
            if "high" in row:
                roles[row["high"]].add(row["role"])
    sites = defaultdict(set)
    if paths is not None:
        for (pc, write), targets in paths.accesses.items():
            for addr in targets:
                mode = OPCODES[program.image[pc]][1] if pc in program.starts else None
                sites[addr].add(
                    (int(pc), "write" if write else "read", len(targets) > 1, mode or "unknown")
                )
    return roles, sites, set() if paths is None else set(paths.scratch)


def _describe(row, evidence):
    roles, sites, scratch = evidence
    if row["kind"] == "result":
        return {"roles": ["multi_result"], "lifetime": "register"}
    start = row["address"]
    runs = row.get("runs", [(start, start + row["bytes"])])
    addresses = row.get("addresses")
    if addresses is None:
        addresses = (a for lo, hi in runs for a in range(lo, hi))
    by_role = defaultdict(list)
    accesses = set()
    temps = []
    for addr in addresses:
        accesses.update(sites.get(addr, ()))
        for role in roles.get(addr, ()):
            by_role[role].append(addr)
        if addr in scratch:
            temps.append(addr)
    lifetime = "unknown"
    if temps:
        lifetime = "scratch" if len(temps) == row["bytes"] else "mixed"
    return {
        "roles": sorted(by_role),
        "role_addresses": dict(by_role),
        "lifetime": lifetime,
        "scratch": temps,
        "sites": sorted(accesses),
    }


def _signature(row):
    sites = row.get("sites", [])
    return "/".join(
        [
            row["kind"],
            row["lifetime"],
            "+".join(row["roles"]) or "unclassified",
            (
                "shared"
                if len(row["functions"]) > 1
                else "single" if row["functions"] else "indirect-or-unused"
            ),
            "multi-address" if any(s[2] for s in sites) else "fixed" if sites else "no-sites",
            "+".join(sorted({s[1] for s in sites})) or "none",
        ]
    )


def _layout(rows, owners, evidence):
    signatures = set()
    physical = []
    for name, row in rows.items():
        if not row["mutable"]:
            continue
        row.update(_describe(row, evidence))
        row["functions"] = sorted(owners.get(name, ()))
        if name == row["backing"]:
            physical.append(row)
        else:
            rows[row["backing"]].setdefault("views", []).append(name)
        signatures.add(_signature(row))
        modes = sorted({site[3] for site in row.get("sites", ())})
        if modes:
            signatures.add("modes/" + row["kind"] + "/" + row["lifetime"] + "/" + "+".join(modes))
        if name != row["backing"]:
            signatures.add("view/" + row["kind"] + "/" + rows[row["backing"]]["kind"])
    return (
        {
            "storage": rows,
            "mutable_bytes": sum((r["bytes"] for r in physical)),
            "mutable_globals": len(physical),
            "unclassified": [name for name, r in rows.items() if r["mutable"] and (not r["roles"])],
        },
        signatures,
    )


def report(mod, text, made, info, program):
    """Per layout physical allocations, views, and program-wide access evidence."""
    owners, io = _uses(text.parts, mod.hw_names)
    evidence = _evidence(info["state_moves"], program)
    signatures = {"io/" + x["form"] for x in io}
    smc = info["state"]["smc_operands"]
    signatures.update("operand/" + key for key, value in smc.items() if key != "bytes" and value)
    layouts = []
    for key, (_, _, rows) in made.items():
        for name, kind, addresses, size in _state(mod):
            rows[name] = {
                "kind": kind,
                "addresses": addresses,
                "address": addresses[0] if addresses else None,
                "bytes": size,
                "backing": name,
                "mutable": True,
                "static": kind == "result",
                "offset": 0,
            }
        layout, features = _layout(rows, owners, evidence)
        layouts.append({"state": key, **layout})
        signatures.update(features)
    return {
        "schema": 1,
        "layouts": layouts,
        "io": io,
        "smc": smc,
        "helpers": sorted(text.helpers),
        "signatures": sorted(signatures),
    }
