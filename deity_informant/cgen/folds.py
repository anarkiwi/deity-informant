"""Fold attribution (docs/folds.md): per set of copies the lift's fold considered, whether it
folded, the check that decided it, and per copy what it has that its siblings lack (run
instructions, taken edges, synthetic sides), each with the fact that gives it."""

import collections

import numpy as np

SCHEMA = 1

#: The fold's checks in the order it applies them, then those a class can still lose by.
RULES = (
    "walk",
    "faults",
    "branches",
    "indexed",
    "unrolled",
    "one-field",
    "heights",
    "saving",
    "overlap",
    "pairs",
    "class",
)


def _side_runs(synthetic):
    """``{(branch, target): [run index]}`` of ``synthetic``'s accepted runs."""
    out = {}
    for i, r in enumerate(getattr(synthetic, "runs", ()) or ()):
        side = None if r.side is None else tuple(int(x) for x in r.side)
        out.setdefault(side, []).append(i)
    return out


def _run(synthetic, i):
    """The record of ``synthetic``'s run ``i``: its side, source state, call class and round."""
    r = synthetic.runs[i]
    src = r.source
    return {
        "side": None if r.side is None else [int(x) for x in r.side],
        "source": str(src[1]) if isinstance(src, tuple) else str(src),
        "call": None if r.call is None else int(r.call),
        "round": None,
    }


def _origin(kind, element, given, paths, synthetic, runs, branches):
    """The ``facts`` record of ``element`` (of ``kind``): ``song`` where the song set's facts
    ``given`` hold it, ``synthetic`` where only the joined ``paths`` do or a side's outcome is
    synth's (with a run taking that side, or one at the copy's ``branches``), else ``none``."""
    rec = {"kind": kind, "element": element, "origin": "none"}
    rec.update({"side": None, "source": None, "call": None, "round": None})
    if kind == "side":
        rec["origin"] = "synthetic"
        got = runs.get(tuple(element["side"]), [])
        if got:
            rec.update(_run(synthetic, got[0]))
        return rec
    if kind == "executed":
        held = element["pc"] in getattr(given, "executed", ())
        joined = element["pc"] in getattr(paths, "executed", ())
    else:
        held = tuple(element["edge"]) in getattr(given, "edges", ())
        joined = tuple(element["edge"]) in getattr(paths, "edges", ())
    if held:
        rec["origin"] = "song"
    elif joined:
        rec["origin"] = "synthetic"
        got = [i for s, rs in runs.items() if s is not None and s[0] in branches for i in rs]
        if got:
            rec.update(_run(synthetic, got[0]))
    return rec


def _sides(synthetic):
    """``{branch: [(target, outcome)]}`` of ``synthetic``'s sides."""
    out = {}
    for s in getattr(synthetic, "sides", ()) or ():
        out.setdefault(int(s.branch), []).append((int(s.target), s.outcome))
    return out


class _Paths:
    """The joined facts ``paths`` indexed for the comparison of copies: the run starts and the
    sources of the taken edges in address order, each source's targets."""

    def __init__(self, paths):
        self.ran = frozenset(getattr(paths, "executed", ()) or ())
        self.starts = np.array(sorted(self.ran), dtype=np.int64)
        self.targets = collections.defaultdict(list)
        for p, q in getattr(paths, "edges", ()) or ():
            self.targets[p].append(q)
        self.sources = np.array(sorted(self.targets), dtype=np.int64)

    @staticmethod
    def within(ordered, lo, hi):
        """The addresses of ``ordered`` from ``lo`` to ``hi`` (exclusive)."""
        return ordered[slice(*np.searchsorted(ordered, (lo, hi)))].tolist()


class _Copies:
    """The copies entered at ``entries``, their merged instructions ``nodes`` (per instruction
    each copy's start) and the joined facts ``paths`` (a :class:`_Paths`), compared copy
    against copy: a start is its merged instruction where the walk merged it, else its offset
    in its copy."""

    def __init__(self, entries, nodes, paths, sides):
        self.entries, self.sides = entries, sides
        self.n = len(entries)
        self.at = [
            {pcs[j]: ("node", i) for i, pcs in enumerate(nodes) if pcs[j] is not None}
            for j in range(self.n)
        ]
        ends = sorted(entries)
        span = max(
            [q - e + 3 for pcs in nodes for q, e in zip(pcs, entries) if q is not None] + [3]
        )
        self.span = [
            min(span, *(b - e for b in ends if b > e)) if any(b > e for b in ends) else span
            for e in entries
        ]
        copies = range(self.n)
        self.ran = [self.keys(j, self.held(j, paths.starts, paths.ran)) for j in copies]
        self.took = [
            {
                (self.key(j, p), b): (p, q)
                for p in self.held(j, paths.sources, paths.targets)
                for q in paths.targets[p]
                if (b := self.key(j, q)) is not None
            }
            for j in copies
        ]
        self.out = [
            {
                (self.key(j, b), self.key(j, t) or ("to", t - b)): (b, t, o)
                for b, ts in sides.items()
                if self.key(j, b) is not None
                for t, o in ts
            }
            for j in copies
        ]

    def held(self, j, ordered, among):
        """The addresses of ``ordered`` (all of them ``among``) that lie in copy ``j``."""
        e = self.entries[j]
        return {pc for pc in self.at[j] if pc in among}.union(
            _Paths.within(ordered, e, e + self.span[j])
        )

    def key(self, j, pc):
        """Where ``pc`` lies in copy ``j``, or None outside it."""
        got = self.at[j].get(pc)
        if got is not None:
            return got
        d = pc - self.entries[j]
        return ("off", d) if 0 <= d < self.span[j] else None

    def keys(self, j, pcs):
        """``{key: pc}`` of the ``pcs`` in copy ``j``."""
        return {k: pc for pc in pcs if (k := self.key(j, pc)) is not None}

    def only(self, k):
        """What copy ``k`` has that a sibling lacks: run starts, taken edges, and sides whose
        outcome differs, each matched by its place in the copy."""
        others = [j for j in range(self.n) if j != k]
        got = {"executed": [], "edges": [], "sides": []}
        for key, pc in sorted(self.ran[k].items(), key=lambda e: e[1]):
            if any(key not in self.ran[j] for j in others):
                got["executed"].append(pc)
        for key, ed in sorted(self.took[k].items(), key=lambda e: e[1]):
            if any(key not in self.took[j] for j in others):
                got["edges"].append(list(ed))
        for key, (b, t, o) in sorted(self.out[k].items(), key=lambda e: e[1]):
            if any(self.out[j].get(key, (0, 0, None))[2] != o for j in others):
                got["sides"].append({"side": [b, t], "outcome": o})
        return got


def _why(rec):
    """One line naming the first element a copy has and a sibling lacks, else the rule."""
    for c in rec["copies"]:
        for f in c["facts"]:
            el = f["element"]
            if f["kind"] == "executed":
                what = f"runs ${el['pc']:04X}"
            elif f["kind"] == "edge":
                what = f"takes ${el['edge'][0]:04X}->${el['edge'][1]:04X}"
            else:
                what = f"side ${el['side'][0]:04X}->${el['side'][1]:04X} {el['outcome']}"
            by = f["origin"]
            if by == "synthetic" and f["source"] is not None:
                by += f" (state {f['source']}, call {f['call']})"
            return f"{_rule(rec)}: copy ${c['entry']:04X} {what}, by {by}"
    return _rule(rec)


def _rule(rec):
    """The rule of ``rec``, with ``pairs`` the pair and the check it failed."""
    p = rec.get("pair")
    if p is None:
        return rec["rule"]
    a, b = p["copies"]
    return f"{rec['rule']} (${a:04X},${b:04X} {p['rule']})"


def records(rows, given, paths, synthetic, functions):
    """The fold records of the lift's considered copies ``rows`` (``Program.classes``:
    ``(entries, rule, nodes)``) with the song set's facts ``given``, the joined ``paths``, the
    ``synthetic`` facts (or None) and the C ``functions`` naming the folded ones."""
    folded = {
        tuple(sorted({f["entry"], *f["copies"]})): name
        for name, f in functions.items()
        if f.get("index") and f.get("copies")
    }
    runs, sides = _side_runs(synthetic), _sides(synthetic)
    joined = _Paths(paths)
    out = []
    for entries, rule, nodes, *pair in rows:
        entries = [int(e) for e in entries]
        cmp = _Copies(entries, [list(pcs) for pcs in nodes], joined, sides)
        name = folded.get(tuple(entries))
        copies = []
        for k, e in enumerate(entries):
            only = cmp.only(k)
            branches = {s["side"][0] for s in only["sides"]} | {
                b for b in sides if cmp.key(k, b) is not None
            }
            facts = [
                _origin(kind, el, given, paths, synthetic, runs, branches)
                for kind, els in (
                    ("executed", [{"pc": pc} for pc in only["executed"]]),
                    ("edge", [{"edge": ed} for ed in only["edges"]]),
                    ("side", [dict(s) for s in only["sides"]]),
                )
                for el in els
            ]
            copies.append({"entry": e, "only": only, "facts": facts})
        rec = {
            "class": entries,
            "folded": name is not None,
            "rule": "folded" if name is not None else rule,
            "function": name,
            "copies": copies,
        }
        if pair and pair[0] is not None:
            rec["pair"] = {"copies": [int(x) for x in pair[0][0]], "rule": pair[0][1]}
        if name is None:
            rec["why"] = _why(rec)
        out.append(rec)
    return out


def _state(rec):
    return "absent" if rec is None else ("folded" if rec["folded"] else "apart")


def diff(a, b):
    """The ``folds`` section of two lifts' fold records ``a`` and ``b``: each set of copies
    whose fold state differs, with B's copies (A's where B lacks it)."""
    ka = {tuple(r["class"]): r for r in a}
    kb = {tuple(r["class"]): r for r in b}
    out = []
    for key in sorted(ka.keys() | kb.keys()):
        ra, rb = ka.get(key), kb.get(key)
        if _state(ra) != _state(rb):
            out.append(
                {
                    "class": list(key),
                    "from": _state(ra),
                    "to": _state(rb),
                    "rule": {"a": ra and ra["rule"], "b": rb and rb["rule"]},
                    "why": {"a": ra and ra.get("why"), "b": rb and rb.get("why")},
                    "copies": (rb or ra)["copies"],
                }
            )
    return out


def lines(recs):
    """Each record of ``recs`` on one line: its copies, its state and, apart, why."""
    for r in recs:
        entries = ",".join(f"${e:04X}" for e in r["class"])
        yield (
            f"{entries}: folded as {r['function']}"
            if r["folded"]
            else f"{entries}: apart, {r['why']}"
        )
