"""Evidence checkpoints at the boundary between the lift and C representation."""

import argparse
import json
from collections import defaultdict
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace
from pathlib import Path

from stoneburner import decode, digest, encode

from . import (
    accessplan,
    address_templates,
    deviceplan,
    evidence,
    infojson,
    inventory,
    selection,
    templates,
)
from .func import is_write


@contextmanager
def capture(*, explain_addresses=()):
    """Collect one portable checkpoint per translation, scoped to this context."""
    records = []
    save = partial(record, records, tuple(explain_addresses))
    token = inventory.observer.set(SimpleNamespace(operations=operations, record=save))
    try:
        with inventory.collect():
            yield records
    finally:
        inventory.observer.reset(token)


def _device(form):
    if isinstance(form, deviceplan.Indexed):
        return {"type": "Indexed", **form._asdict(), "register": form.register._asdict()}
    if isinstance(form, deviceplan.Fixed):
        return {"type": "Fixed", "register": form.register._asdict()}
    return form


def operations(mod, *, planned=False):
    """Record origins and effect kinds independent of transient SSA numbering."""
    return [
        {
            "function": f.name,
            "pc": op.pc,
            "device": _device(mod.mains[f.name].device_plans.get(id(op))) if planned else None,
            "place": mod.mains[f.name].places.get(id(op), (None,))[0] if planned else None,
            "location": op.loc,
            "copies": mod.copies_of(f.name, op.pc),
            "write": is_write(op),
            "kind": op.prop("callee") if op.name == "func.call" else op.name,
            "dropped": id(op) in f.dropped,
            "promoted": id(op) in f.promoted,
        }
        for f in mod.funcs
        for op in f.walk()
        if mod.is_access(op) and (op.name == "func.call" or op.args[-2] in f.globals)
    ]


def _emissions(accesses):
    for (function, name), sites in sorted(accesses.items()):
        for ordinal, (origins, write, *also) in enumerate(sites):
            for pcs, store in ((origins, write), *also):
                if pcs:
                    yield {
                        "function": function,
                        "name": name,
                        "ordinal": ordinal,
                        "copies": list(pcs),
                        "write": store,
                    }


def _index(rows):
    by_site = defaultdict(list)
    for index, row in enumerate(rows):
        for pc in row["copies"]:
            by_site[pc, row["write"]].append(index)
    return by_site


def _links(facts, stages):
    indices = {name: _index(rows) for name, rows in stages.items()}
    for site in facts["sites"]:
        key = site["pc"], site["write"]
        yield {name: index.get(key, []) for name, index in indices.items()}


def _objects(layout):
    for name, row in sorted(layout["storage"].items()):
        yield {
            "name": name,
            "kind": row["kind"],
            "backing": row["backing"],
            "mutable": row["mutable"],
            "bytes": row["bytes"],
            "address": row["address"],
            "offset": row["offset"],
            "addresses": row.get("addresses"),
            "runs": row.get("runs"),
            "roles": row.get("role_addresses", {}),
        }


def _decisions(checkpoint):
    scratch = {
        a: kind + "_scratch" for kind, addresses in checkpoint["scratch"].items() for a in addresses
    }
    for index, links in enumerate(_links(checkpoint["facts"], checkpoint["stages"])):
        site = checkpoint["facts"]["sites"][index]
        ops = [checkpoint["stages"]["partition"][i] for i in links["partition"]]
        if not site["targets"]:
            disposition = "outside_contract"
        elif len(site["targets"]) == 1 and site["targets"][0] in scratch:
            disposition = scratch[site["targets"][0]]
        elif not links["mlir"]:
            disposition = "no_mlir_origin"
        elif not links["llvm"]:
            disposition = "no_llvm_origin"
        elif not ops:
            disposition = "no_partition_origin"
        elif all(op["dropped"] for op in ops):
            disposition = "dropped"
        elif len(ops) > 1 or site["role"] in ("pointer_low", "pointer_high"):
            disposition = "shared_origin"
        elif ops[0]["promoted"]:
            disposition = "promoted"
        elif links["emitted"]:
            disposition = "emitted"
        else:
            disposition = "no_emission_marker"
        yield {"site": index, "disposition": disposition, "links": links}


def record(
    records, addresses, program, mod, stages, accesses, info, output
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Join each source obligation to stage occurrences and emitted storage."""
    stages["emitted"] = list(_emissions(accesses))
    audit = info["inventory"]
    checkpoint = infojson.plain(
        {
            "schema": 1,
            "entries": program.entries,
            "image": digest(bytes(program.image)),
            "facts": evidence.collect(program, mod, explain_addresses=addresses),
            "stages": stages,
            "storage": [
                {"state": layout["state"], "objects": list(_objects(layout))}
                for layout in audit["layouts"]
            ],
            "views": [
                plan | {"object": mod.dobjs[a][0] if a in mod.dobjs else None}
                for a, plan in mod.view_plans.items()
            ],
            "recurrences": mod.recurrences,
            "aliases": mod.access_aliases,
            "region_uses": audit["region_uses"],
            "io": audit["io"],
            "semantic": audit["semantic"],
            "operands": audit["smc"],
            "scratch": {"ssa": audit["ssa_scratch"], "frame": audit["frame_scratch"]},
            "variables": info["state"]["vars"],
            "updates": info["state_moves"],
            "output": digest(encode(infojson.plain([output, info["headers"]]))),
        }
    )
    checkpoint["decisions"] = list(_decisions(checkpoint))
    checkpoint["digest"] = digest(encode(checkpoint))
    verify(checkpoint)
    records.append(checkpoint)


def verify(checkpoint):
    """Recompute site links and check physical backing and artifact integrity."""
    if checkpoint["schema"] != 1:
        raise ValueError("unsupported planner checkpoint")
    sites = checkpoint["facts"]["sites"]
    identities = {(s["pc"], s["write"], s["slot"]) for s in sites}
    if len(identities) != len(sites):
        raise ValueError("duplicate source access")
    if list(_decisions(checkpoint)) != checkpoint["decisions"]:
        raise ValueError("inconsistent source coverage")
    for layout in checkpoint["storage"]:
        objects = {row["name"]: row for row in layout["objects"]}
        if len(objects) != len(layout["objects"]):
            raise ValueError("duplicate storage object")
        for name, row in objects.items():
            root = objects.get(row["backing"])
            if root is None or root["backing"] != row["backing"]:
                raise ValueError(f"missing physical backing for {name}")
            if row["mutable"] and not root["mutable"]:
                raise ValueError(f"writable view of immutable backing for {name}")
        accessplan.verify(checkpoint, objects)
        selection.emitted(objects, checkpoint.get("views", ()))
    if (
        digest(encode({k: v for k, v in checkpoint.items() if k != "digest"}))
        != checkpoint["digest"]
    ):
        raise ValueError("changed checkpoint")


def explain(checkpoint, *, pc=None, address=None, name=None):
    """Query the saved evidence without re-running the lifter or the optimizer."""
    verify(checkpoint)
    facts, stages = checkpoint["facts"], checkpoint["stages"]
    for decision in checkpoint["decisions"]:
        site = facts["sites"][decision["site"]]
        if pc is not None and pc != site["pc"]:
            continue
        if address is not None and address not in site["targets"]:
            continue
        matches = {
            key: [stages[key][i] for i in indices] for key, indices in decision["links"].items()
        }
        if name is not None and not (
            any(x["name"] == name for x in matches["emitted"])
            or checkpoint["variables"].get(name) in site["targets"]
        ):
            continue
        yield {
            "site": site,
            "disposition": decision["disposition"],
            "origins": matches,
            "because": [
                facts["because"].get(str(a))
                for a in site["targets"]
                if address is None or address == a
            ],
        }


def derive(checkpoint):
    """Recover candidate state and address families from a frozen checkpoint."""
    verify(checkpoint)
    return {
        "checkpoint": checkpoint["digest"],
        "state": templates.discover(checkpoint["updates"]),
        "addresses": address_templates.discover(checkpoint["facts"]),
    }


def main(argv=None):
    """Verify and query a JSON checkpoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("--pc", type=lambda s: int(s, 0))
    parser.add_argument("--address", type=lambda s: int(s, 0))
    parser.add_argument("--name")
    parser.add_argument("--templates", action="store_true")
    args = parser.parse_args(argv)
    data = decode(args.checkpoint.read_bytes())
    if args.templates:
        print(json.dumps(derive(data), sort_keys=True))
        return
    for row in explain(data, pc=args.pc, address=args.address, name=args.name):
        print(json.dumps(row, sort_keys=True))


if __name__ == "__main__":
    main()
