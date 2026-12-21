"""Construct provenance (docs/folds.md, *Constructs*): each C variable, check, deopt and goto of
a translation with the instructions it came from, the facts that shaped it, and its lines in
the single-text C."""

from bisect import bisect_right
from collections import Counter
import json
import pathlib
import re

from cloudchaymber.isa import MODE_LEN, OPCODES

from .printer import held_runs

SCHEMA = 1

_FUNC = re.compile(
    r"^(?!(?:if|else|for|while|switch|do|return)\b)[A-Za-z_][\w\s\*]*?\b(\w+)\s*\([^;{]*\)\s*\{"
)
_KEYWORDS = {"if", "for", "while", "switch", "return", "sizeof"}


def functions(c_text):
    """``{name: (first, last)}``: the 1-based lines of each function defined in ``c_text``."""
    out, name, start = {}, None, 0
    for n, line in enumerate(c_text.splitlines(), 1):
        if name is None:
            m = _FUNC.match(line)
            if m and m.group(1) not in _KEYWORDS:
                name, start = m.group(1), n
                if line.partition("//")[0].rstrip().endswith("}") and line.count("{") == line.count(
                    "}"
                ):
                    out[name], name = (n, n), None
        elif line.startswith("}"):
            out[name], name = (start, n), None
    return out


def _owner(spans, n):
    return next((f for f, (a, b) in spans.items() if a <= n <= b), None)


def _lines(c_text, pattern):
    rx = re.compile(pattern)
    return [n for n, line in enumerate(c_text.splitlines(), 1) if rx.search(line)]


def _fact_accesses(paths, addr):
    if paths is None:
        return []
    return sorted(
        {"kind": "access", "pc": int(pc), "store": bool(store), "addr": int(addr)}.items()
        for (pc, store), at in paths.accesses.items()
        if addr in at
    )


def _operand_pcs(image, executed, addr):
    """The executed instructions whose absolute operand is ``addr``."""
    got = []
    for pc in sorted(executed):
        op = OPCODES.get(image[pc])
        if op is None or MODE_LEN.get(op[1], 1) != 3 or op[1] in ("rel", "imm"):
            continue
        if image[(pc + 1) & 0xFFFF] | image[(pc + 2) & 0xFFFF] << 8 == addr:
            got.append(pc)
    return got


def _variables(info, image, paths, cells, spans, c_text):
    out = []
    for name, addr in sorted(info["state"]["vars"].items(), key=lambda e: e[1]):
        base = re.escape(name.split("[")[0])
        lines = _lines(c_text, rf"\b{base}\b")
        facts = [dict(f) for f in _fact_accesses(paths, addr)]
        if facts:
            frm, pcs = "facts", sorted({f["pc"] for f in facts})
        else:
            pcs = _operand_pcs(image, () if paths is None else paths.executed, addr)
            frm = "instruction" if pcs else "static"
        owners = {_owner(spans, n) for n in lines} - {None}
        out.append(
            {
                "construct": "variable",
                "c": name,
                "function": owners.pop() if len(owners) == 1 else None,
                "lines": lines,
                "pcs": pcs,
                "addrs": [addr],
                "rule": "cell" if addr in cells else "held",
                "from": frm,
                "facts": facts,
            }
        )
    return out


def _ranges(t):
    """The ``[lo, hi]`` address ranges the guards of trap record ``t`` check (an object's)."""
    return {
        tuple(g["addr"]) for g in t.get("guards", ()) if isinstance(g.get("addr"), (list, tuple))
    }


def _traps(info, paths, spans, c_text):
    out = []
    for k, t in sorted(info["trap_info"].items(), key=lambda e: int(e[0])):
        k = int(k)
        lines = _lines(c_text, rf"\btrap\((?:{k}|0x{k:X})\)")
        owners = {_owner(spans, n) for n in lines} - {None}
        pcs = sorted({g["at"] for g in t.get("guards", ()) if g.get("at") is not None} | {t["pc"]})
        rec = {
            "construct": "deopt" if t["kind"] == "unrun" else "check",
            "c": f"trap({k})",
            "function": owners.pop() if len(owners) == 1 else None,
            "lines": lines,
            "pcs": pcs,
            "addrs": sorted(
                {g["addr"] for g in t.get("guards", ()) if isinstance(g.get("addr"), int)}
            ),
            "ranges": [list(r) for r in sorted(_ranges(t))],
            "rule": t["kind"],
            "trap": k,
        }
        if t["kind"] == "unrun" and t.get("from") is not None:
            rec["edge"] = [t["from"], t["pc"]]
            rec["from"] = "facts" if paths is not None else "static"
            rec["facts"] = [{"kind": "edge", "pc": t["from"], "to": t["pc"], "taken": False}]
        else:
            rec["from"] = (
                "facts" if any(g.get("seen") is not None for g in t.get("guards", ())) else "static"
            )
            rec["facts"] = []
        out.append(rec)
    return out


def _gotos(info, paths, spans, c_text):
    out = []
    funcs = info["provenance"].get("functions", {})
    edges = set() if paths is None else set(paths.edges)
    for a, b in info["provenance"].get("gotos", ()):
        fn = next((f for f, r in funcs.items() if a in r.get("pcs", ())), None)
        span = spans.get(fn)
        lines = [
            n for n in _lines(c_text, r"\bgoto\b") if span is not None and span[0] <= n <= span[1]
        ]
        took = (a, b) in edges
        out.append(
            {
                "construct": "goto",
                "c": "goto",
                "function": fn,
                "lines": lines,
                "pcs": [a, b],
                "addrs": [],
                "rule": "unstructured edge",
                "from": "facts" if took else "instruction",
                "facts": [{"kind": "edge", "pc": a, "to": b}] if took else [],
            }
        )
    return out


def sidecar(info_path):
    """The construct sidecar's path beside ``info_path``: ``X.prov.json`` beside
    ``X.info.json`` (or ``X.json``)."""
    p = pathlib.Path(info_path)
    name = p.name
    for suffix in (".info.json", ".json"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return p.with_name(name + ".prov.json")


def write(recs, path):
    """Write the construct records ``recs`` to ``path``."""
    pathlib.Path(path).write_text(
        json.dumps({"schema": SCHEMA, "constructs": recs}), encoding="utf-8"
    )


def records(c_text, info, image, paths):
    """The construct records of the translation ``c_text`` and its ``info``, the program
    ``image`` and the facts its code paths take, ``paths`` (None: no facts)."""
    spans = functions(c_text)
    cells = set(info["provenance"].get("cells", ()))
    return [
        *_variables(info, image, paths, cells, spans, c_text),
        *_traps(info, paths, spans, c_text),
        *_gotos(info, paths, spans, c_text),
    ]


_ACCESS = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|"""
    r"""\b(?P<name>io_write(?=\s*\()|\w+(?=\s*\[))""",
    re.DOTALL,
)


def _aligned(c_text, accesses):
    """Match print order within each function and base, rejecting incomplete groups."""
    positions = {key: [] for key, sites in accesses.items() if any(pcs for pcs, _ in sites)}
    spans = functions(c_text)
    starts = [0, *(m.end() for m in re.finditer("\n", c_text))]
    owners = {n: fn for fn, (a, b) in spans.items() for n in range(a, b + 1)}
    for token in _ACCESS.finditer(c_text):
        if token["name"] is None:
            continue
        line = bisect_right(starts, token.start())
        key = owners.get(line), token["name"]
        if key in positions:
            positions[key].append((line, token.start() - starts[line - 1] + 1))
    for key, places in positions.items():
        if key[0] is not None and len(places) == len(accesses[key]):
            for position, (pcs, store) in zip(places, accesses[key]):
                if pcs and None not in pcs:
                    yield key, position, tuple(map(int, pcs)), store


def _exact(proof, key):
    """Accept a single mapping and a single slot accounting for the whole access."""
    if (
        proof is None
        or not proof.slots
        or len((getattr(proof, "banks", None) or {}).get(key[0], ())) > 1
    ):
        return None
    at = proof.accesses.get(key)
    if (*key, 1) in proof.slots or proof.slots.get((*key, 0)) != at:
        return None
    return at


def access_records(c_text, accesses, paths, proof, addr_sets):
    """Bind printed accesses to instruction sites and separate proof from path evidence."""
    if paths is None:
        return []
    uses = Counter((pc, store) for sites in accesses.values() for pcs, store in sites for pc in pcs)
    out = []
    for (fn, name), (line, column), pcs, store in _aligned(c_text, accesses):
        facts = [
            {"kind": "access", "pc": pc, "store": store, "addr": int(a)}
            for pc in pcs
            for a in sorted(paths.accesses.get((pc, store), ()))
        ]
        rec = {
            "construct": (
                "io-write" if name == "io_write" else "table-write" if store else "table-read"
            ),
            "c": name,
            "function": fn,
            "lines": [line],
            "column": column,
            "pcs": list(pcs),
            "addrs": sorted({f["addr"] for f in facts}),
            "rule": "io" if name == "io_write" else "indexed",
            "from": "facts" if facts else "instruction",
            "facts": facts,
        }
        key = pcs[0], store
        if len(pcs) == 1 and uses[key] == 1:
            if at := _exact(proof, key):
                rec["exact_runs"] = [list(r) for r in held_runs(sorted(map(int, at)))]
            if addr_sets and (runs := addr_sets.get(key)):
                rec["may_runs"] = [[int(lo), int(hi) - 1] for lo, hi in runs]
        out.append(rec)
    return out
