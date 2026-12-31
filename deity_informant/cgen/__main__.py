"""``python -m deity_informant.cgen IMAGE --org ORG --entry PC:NAME ... -o OUT.c --header OUT.h``.

Translates a raw program image loaded at ``ORG`` (the rest of memory zero) to C; ``--facts``
(``deity_informant_evidence.trace.Facts`` JSON) supplies computed-jump targets only; each
``--state FILE`` (JSON
``{label, memory, io, stored}``) is a start state with its own ``.h``, ``--prologue NAME`` the
function replaying its volatile accesses.
"""

import argparse
import json
import sys
from pathlib import Path

from deity_informant_evidence.provenance import State

from . import Output, Translation, translate, translate_portable


def _int(text):
    return int(text, 0)


def addr_range(text):
    """``LO-HI`` as ``(lo, hi)``."""
    lo, hi = (int(x, 0) for x in text.split("-"))
    return lo, hi


def state(path):
    """The :class:`State` of the JSON file ``path``."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    io = tuple(tuple(r) for r in doc.get("io", ()))
    stored = doc.get("stored")
    stored = None if stored is None else tuple(stored)
    return State(doc["label"], bytes.fromhex(doc["memory"]), io, stored)


def write_states(states, out):
    """Each of ``states`` as ``out/<label>.json``, what :func:`state` reads; the paths."""
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for s in states:
        doc = {
            "label": s.label,
            "memory": bytes(s.memory).hex(),
            "io": [list(r) for r in s.io],
            "stored": None if s.stored is None else list(s.stored),
        }
        paths.append(out / f"{s.label}.json")
        paths[-1].write_text(json.dumps(doc), encoding="utf-8")
    return paths


def add_iterator_option(parser):
    """Select the host model shared by translation and replay."""
    parser.add_argument(
        "--playroutine-iterator",
        dest="iterator",
        action="store_true",
        help="analyze repeated entry calls that carry memory forward after initialization",
    )


def main(argv=None):
    """Command line: write the ``.c`` and ``.h`` and report the stages."""
    ap = argparse.ArgumentParser(prog="python -m deity_informant.cgen", description=__doc__)
    ap.add_argument("image", help="raw program bytes")
    ap.add_argument("--org", type=_int, required=True, help="load address")
    ap.add_argument("--entry", action="append", required=True, help="PC:NAME, A the argument")
    ap.add_argument(
        "--volatile", action="append", type=addr_range, default=[], help="LO-HI, HI excl."
    )
    ap.add_argument("--sensitive", action="append", type=_int, default=[], help="kept I/O read")
    ap.add_argument(
        "--live",
        action="append",
        type=addr_range,
        default=[],
        help="LO-HI the caller reads, HI excl.",
    )
    ap.add_argument(
        "--facts", help="deity_informant_evidence.trace.Facts JSON for computed-jump targets"
    )
    ap.add_argument("--state", action="append", type=state, default=[], help="start state JSON")
    add_iterator_option(ap)
    ap.add_argument("--prologue", help="NAME of the function replaying a state's I/O")
    ap.add_argument("-o", "--out", required=True, help="the .c")
    ap.add_argument("--header", help="the .h (default: the .c's name with .h)")
    ap.add_argument("--lines", action="store_true", help="#line markers (translation cost)")
    ap.add_argument(
        "--standalone",
        "--emitc",
        dest="standalone",
        action="store_true",
        help="standalone C99 for one initial state",
    )
    ap.add_argument("--source-map", type=Path, help="write C line locations to JSON")
    args = ap.parse_args(argv)
    if args.standalone and (args.lines or len(args.state) > 1):
        ap.error("--standalone supports at most one state and uses --source-map instead of --lines")
    data = Path(args.image).read_bytes()
    image = bytearray(0x10000)
    image[args.org : args.org + len(data)] = data
    entries = [(int(pc, 0), name) for pc, name in (e.split(":") for e in args.entry)]
    facts = json.loads(Path(args.facts).read_text(encoding="utf-8")) if args.facts else None
    header = Path(args.header) if args.header else Path(args.out).with_suffix(".h")
    inputs = Translation(
        loaded=(args.org, args.org + len(data)),
        states=args.state,
        prologue=args.prologue,
        iterator=args.iterator,
        live=args.live,
    )
    params = (image, entries, args.volatile, args.sensitive, facts)
    if args.standalone:
        (result,) = translate_portable(*params, translation=inputs).values()
        c, h = result.source, result.header
        locations = result.source_map
        for diagnostic in result.diagnostics:
            print(diagnostic, file=sys.stderr)
    else:
        c, h, info = translate(
            *params, translation=inputs, output=Output(header=header.name, lines=args.lines)
        )
        locations = info["source_maps"][None]
        if len(info["headers"]) > 1:
            for i, body in enumerate(info["headers"].values()):
                header.with_name(f"{header.stem}.{i}{header.suffix}").write_text(
                    body, encoding="utf-8"
                )
        stages = ", ".join(f"{k} {v:.3f} s" for k, v in info["times"].items())
        print(
            f"{args.out}: {len(c)} bytes, {len(info['regions'])} regions, "
            f"{len(info['traps'])} traps, {len(info['facts_edges'])} fact edges ({stages})",
            file=sys.stderr,
        )
    if args.source_map:
        args.source_map.write_text(json.dumps(locations) + "\n", encoding="utf-8")
    Path(args.out).write_text(c, encoding="utf-8")
    header.write_text(h, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
