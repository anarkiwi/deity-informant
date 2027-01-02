"""How much of a C file is repeated code: clones up to names and constants.

``python tools/cclones.py A.c [B.c ...] [-k K]``: a byte is cloned when a run of ``K`` lines
holding it recurs once identifiers ``vN``/``fN`` and numbers are normalized; also lists the
near-identical functions (``difflib`` ratio).
"""

import argparse
import difflib
import sys
from collections import defaultdict
from functools import partial
from pathlib import Path

from deity_informant import ctree
from deity_informant import batch
from deity_informant.words import words


def _shape(word):
    """``word``, its name or number replaced: ``vN`` and ``fN`` by ``V``, a number by ``K``."""
    digits = word.removesuffix("u")
    if digits.isdecimal() or digits.startswith("0x"):
        return "K"
    return "V" if word[0] in "vf" and word[1:].isdecimal() else word


def normalize(line):
    """``line`` with names and numbers replaced and indentation dropped."""
    return "".join(map(_shape, words(line))).strip()


def cloned(text, k=4):
    """``(bytes, cloned bytes)`` of C ``text`` for runs of ``k`` lines."""
    lines = text.splitlines()
    norm = [normalize(ln) for ln in lines]
    seen = defaultdict(list)
    for i in range(len(lines) - k + 1):
        if all(len(x) > 1 for x in norm[i : i + k]):
            seen[tuple(norm[i : i + k])].append(i)
    hit = set()
    for starts in seen.values():
        if len(starts) > 1:
            for i in starts:
                hit.update(range(i, i + k))
    return len(text), sum(len(lines[i]) + 1 for i in hit)


def pairs(text, least=0.8):
    """``[(ratio, name, bytes, name, bytes)]`` of functions at least ``least`` alike."""
    funcs = {n: ctree.text(f) for n, f in ctree.functions(ctree.parse(text)).items()}
    norm = {n: [normalize(x) for x in body.splitlines()] for n, body in funcs.items()}
    out = []
    names = sorted(funcs, key=lambda n: -len(funcs[n]))
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            if min(len(funcs[a]), len(funcs[b])) < 200:
                continue
            r = difflib.SequenceMatcher(None, norm[a], norm[b], autojunk=False).ratio()
            if r >= least:
                out.append((round(r, 2), a, len(funcs[a]), b, len(funcs[b])))
    return sorted(out, reverse=True)


def _analyze(path, *, k):
    text = Path(path).read_text(encoding="utf-8")
    return Path(path).name, *cloned(text, k), pairs(text)


def main(argv=None):
    """Command line: the table and the alike functions."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+")
    ap.add_argument("-k", type=int, default=4, help="lines per run")
    batch.add_arguments(ap)
    args = ap.parse_args(argv)
    print("| file | bytes | cloned bytes | cloned |\n|---|---|---|---|")
    alike = []
    results = batch.run(partial(_analyze, k=args.k), args.files, args=args, unit="file")
    for name, total, dup, matches in results:
        print(f"| {name} | {total} | {dup} | {100 * dup / max(total, 1):.0f}% |")
        alike.extend((name, *p) for p in matches)
    for name, r, a, na, b, nb in alike:
        print(f"{name}: {a} ({na} B) and {b} ({nb} B) {r:.0%} alike")
    return 0


if __name__ == "__main__":
    sys.exit(main())
