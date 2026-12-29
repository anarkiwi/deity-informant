"""Construct provenance (docs/folds.md, *Constructs*): each C variable, check, deopt and goto of
a translation with the instructions it came from, the facts that shaped it, and its lines in
the single-text C."""

from bisect import bisect_right
from collections import Counter, defaultdict
import json
import pathlib
import re

from pycparser.c_lexer import CLexer

from cloudchaymber.isa import MODE_LEN, OPCODES

from .func import held_runs

SCHEMA = 1

_IGNORED = r"""#(?:\\\n|[^\n])*|//[^\n]*|/\*.*?\*/|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'"""
_IGNORE = re.compile(_IGNORED, re.DOTALL)


def _function(header):
    """Name of a generated definition, ignoring attributes and nested parameter lists."""
    errors = []
    lexer = CLexer(lambda *error: errors.append(error))
    lexer.input(header)
    previous = name = first = None
    depth = 0
    for token in iter(lexer.token, None):
        first = first or token.lineno
        if token.type == "LPAREN":
            if (
                not depth
                and previous
                and previous.type == "ID"
                and previous.value != "__attribute__"
            ):
                name = previous.value
            depth += 1
        elif token.type == "RPAREN":
            depth -= 1
        previous = token
    return None if errors or depth or not name else (name, first)


def _definitions(c_text):
    """Yield each function's name, inclusive line span and body offsets after formatting."""
    text = _IGNORE.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), c_text)
    start = depth = line = body = 0
    definition = None
    for token in re.finditer(r"[;{}]", text):
        if token[0] == "{":
            if not depth:
                definition = _function(text[start : token.start()])
                body = token.end()
            depth += 1
        elif token[0] == "}" and depth:
            depth -= 1
        if not depth:
            end = line + text.count("\n", start, token.end())
            if definition:
                name, first = definition
                yield name, (line + first, end + 1), body, token.start()
                definition = None
            line, start = end, token.end()


def functions(c_text):
    """1-based inclusive spans of definitions in the formatted translation unit."""
    return {name: lines for name, lines, _, _ in _definitions(c_text)}


def _owner(spans, n):
    return next((f for f, (a, b) in spans.items() if a <= n <= b), None)


#: What a record is found in the text by: a word, or a trap call's code.
_TOKEN = re.compile(r"\btrap\((\w+)\)|\b\w+")


def _lines(c_text):
    """The ascending lines of ``c_text`` holding each word, and each ``("trap", code)`` as the
    call spells its code."""
    out = defaultdict(list)
    for n, line in enumerate(c_text.splitlines(), 1):
        for key in {k for m in _TOKEN.finditer(line) for k in _keys(m)}:
            out[key].append(n)
    return out


def _keys(m):
    """The keys of :func:`_lines` match ``m`` of :data:`_TOKEN` gives."""
    return [m[0]] if m[1] is None else ["trap", m[1], ("trap", m[1])]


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


def _variables(info, image, paths, cells, spans, at):
    out = []
    aliases = {
        name: a["address"] for name, a in info.get("access_aliases", {}).items() if not a["indexed"]
    }
    for name, addr in sorted((info["state"]["vars"] | aliases).items(), key=lambda e: e[1]):
        lines = at.get(name.split("[")[0], [])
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
    """The ``[lo, hi]`` address ranges the guards of trap record ``t`` check."""
    return {
        tuple(g["addr"]) for g in t.get("guards", ()) if isinstance(g.get("addr"), (list, tuple))
    }


def _traps(info, paths, spans, at):
    out = []
    for k, t in sorted(info["trap_info"].items(), key=lambda e: int(e[0])):
        k = int(k)
        lines = sorted({*at.get(("trap", str(k)), ()), *at.get(("trap", f"0x{k:X}"), ())})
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


def _gotos(info, paths, spans, at):
    out = []
    funcs = info["provenance"].get("functions", {})
    edges = set() if paths is None else set(paths.edges)
    for a, b in info["provenance"].get("gotos", ()):
        fn = next((f for f, r in funcs.items() if a in r.get("pcs", ())), None)
        span = spans.get(fn)
        lines = [n for n in at.get("goto", ()) if span is not None and span[0] <= n <= span[1]]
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
    cells, at = set(info["provenance"].get("cells", ())), _lines(c_text)
    return [
        *_variables(info, image, paths, cells, spans, at),
        *_traps(info, paths, spans, at),
        *_gotos(info, paths, spans, at),
    ]


_ACCESS = re.compile(
    _IGNORED + r"""|\b(?P<name>(?:io_write|row\d+)(?=\s*\()|\w+(?=\s*\[))"""
    r"""|\bword(?:_set)?\s*\(\s*(?P<word>\w+)"""
    r"""|\b(?:(?:data|row)_at|(?P<two>word_at))\s*\(\s*(?P<array>\w+)"""
    r"""|\b(?P<scalar>[a-zA-Z_]\w*)""",
    re.DOTALL,
)


def _each(sites):
    """The accesses at each of ``sites``: ``(pcs, store)``, and those it makes besides."""
    return [((pcs, store), *also) for pcs, store, *also in sites]


def _aligned(c_text, accesses):
    """Match print order within each function and base, rejecting incomplete groups."""
    positions = {
        key: []
        for key, sites in accesses.items()
        if any(pcs for each in _each(sites) for pcs, _ in each)
    }
    starts = [0, *(m.end() for m in re.finditer("\n", c_text))]
    for fn, _, start, end in _definitions(c_text):
        for token in _ACCESS.finditer(c_text, start, end):
            word, array = token["word"], token["array"]
            names = (
                (word + "_lo", word + "_hi")
                if word
                else (token["name"] or array or token["scalar"],)
            )
            for name in names * (1 + bool(token["two"])):
                if (key := (fn, name)) in positions:
                    line = bisect_right(starts, token.start())
                    positions[key].append((line, token.start() - starts[line - 1] + 1))
    for key, places in positions.items():
        if key[0] is not None and len(places) == len(accesses[key]):
            for position, (pcs, store) in (
                (at, x) for at, each in zip(places, _each(accesses[key])) for x in each
            ):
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
    each = (x for sites in accesses.values() for at in _each(sites) for x in at)
    uses = Counter((pc, store) for pcs, store in each for pc in pcs)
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
