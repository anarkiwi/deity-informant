"""Optional storage audit at the C AST and header planning boundary."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from cloudchaymber.isa import OPCODES
from pycparser import c_ast

from . import cnodes as cn
from .emit import SCRATCH
from .program import code_facts

observer = ContextVar("planner_observer", default=None)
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


def _state(mod, plan, owners):
    for addr in mod.state.scalars:
        if addr in mod.frame:
            continue
        name = mod.var_name(addr)
        yield name, "scalar", [int(addr)], name, 0
    addresses = []
    for name, cells in plan.arrays.items():
        yield name, "field", list(cells), plan.backing or name, len(addresses)
        addresses.extend(cells)
    if plan.backing:
        owners[plan.backing] = set().union(*(owners[name] for name in plan.arrays))
        yield plan.backing, "fields", addresses, plan.backing, 0


def _evidence(moves, program):
    paths = code_facts(program)
    roles = defaultdict(set)
    for section in ("cells", "words", "elements", "accesses"):
        for addr, row in moves.get(section, {}).items():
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
        root = row["backing"]
        if root != name:
            owners[root].update(owners.get(name, ()))
            rows[root].setdefault("views", []).append(name)
    for name, row in rows.items():
        if not row["mutable"]:
            continue
        row.update(_describe(row, evidence))
        if row.get("stack_sites"):
            row["roles"] = sorted({*row["roles"], "stack"})
        row["functions"] = sorted(owners.get(name, ()))
        if name == row["backing"]:
            physical.append(row)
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
    scratch = [r - SCRATCH for r in mod.regfile if r >= SCRATCH]
    if scratch:
        signatures.add("ssa/scratch")
    if mod.result_types:
        signatures.add("ssa/multi_result")
    smc = info["state"]["smc_operands"]
    signatures.update("operand/" + key for key, value in smc.items() if key != "bytes" and value)
    layouts = []
    for key, (_, _, rows) in made.items():
        for name, kind, addresses, backing, offset in _state(mod, text.fields, owners):
            rows[name] = {
                "kind": kind,
                "addresses": addresses,
                "address": addresses[0] if addresses else None,
                "bytes": len(addresses),
                "backing": backing,
                "mutable": True,
                "static": False,
                "offset": offset,
            }
        if getattr(mod, "stack_sites", None):
            stack = mod.dobjs[0x100][0]
            for name in (stack, rows[stack]["backing"]):
                rows[name]["stack_sites"] = sorted(mod.stack_sites)
        layout, features = _layout(rows, owners, evidence)
        layouts.append({"state": key, **layout})
        signatures.update(features)
    return {
        "schema": 1,
        "layouts": layouts,
        "ssa_scratch": scratch,
        "frame_scratch": sorted(mod.frame),
        "io": io,
        "smc": smc,
        "helpers": sorted(text.helpers),
        "signatures": sorted(signatures),
    }
