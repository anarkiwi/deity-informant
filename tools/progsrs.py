"""The Rust fixtures of ``crates/di-lift/tests/progs.rs`` from ``tests/wholeprog_progs.py``.

``python tools/progsrs.py NAME...`` prints per program its ``(addr, bytes)`` runs as ``pub
const NAME`` and its entry as ``NAME_ENTRY`` (``cargo fmt`` lays them out);
``python tools/progsrs.py --check`` reports each fixture that differs from its program.
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import wholeprog_progs as W  # noqa: E402 pylint: disable=wrong-import-position,import-error


def runs(img, gap=16):
    """The ``(addr, bytes)`` runs of the nonzero bytes of ``img``, zeros fewer than ``gap``
    long inside a run kept."""
    nz = [a for a in range(0x10000) if img[a]]
    out = []
    for a in nz:
        if out and a - (out[-1][0] + len(out[-1][1])) < gap:
            start, b = out[-1]
            b.extend(img[start + len(b) : a + 1])
        else:
            out.append((a, [img[a]]))
    return out


def rust(name):
    """The Rust consts of program ``name``."""
    img, labels = W.assemble(getattr(W, name))
    parts = ", ".join("(0x%04x, &[%s])" % (a, ", ".join(str(v) for v in b)) for a, b in runs(img))
    return "pub const %s: &[(u16, &[u8])] = &[%s];\npub const %s_ENTRY: u16 = 0x%04x;\n" % (
        name,
        parts,
        name,
        labels["entry"],
    )


PROGS_RS = Path(__file__).resolve().parents[1] / "crates/di-lift/tests/progs.rs"
_CONST = re.compile(r"pub const ([A-Z0-9_]+): ([^=]+)=(.*?);", re.S)
_RUN = re.compile(r"\(\s*(0x[0-9a-f]+),\s*&\[([^\]]*)\]", re.S)


def parse(text):
    """``(programs, words)`` of a fixtures file: ``{NAME: [(addr, bytes)]}`` and its ``u16``
    consts ``{NAME: value}``."""
    progs, words = {}, {}
    for name, kind, value in _CONST.findall(text):
        if kind.strip() == "u16":
            words[name] = int(value.strip(), 0)
        else:
            progs[name] = [
                (int(a, 16), bytes(int(v) for v in b.replace(",", " ").split()))
                for a, b in _RUN.findall(value)
            ]
    return progs, words


def differs(text):
    """The fixtures of ``text`` whose bytes or labels differ from their program's assembly."""
    progs, words = parse(text)
    bad = []
    for name, runs in progs.items():
        img, labels = W.assemble(getattr(W, name))
        mine = bytearray(0x10000)
        for a, b in runs:
            mine[a : a + len(b)] = b
        consts = {
            k[len(name) + 1 :].lower(): v for k, v in words.items() if k.startswith(name + "_")
        }
        if bytes(mine) != bytes(img) or any(labels.get(k) != v for k, v in consts.items()):
            bad.append(name)
    return bad


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("names", nargs="*")
    ap.add_argument("--check", action="store_true", help="compare progs.rs with the programs")
    args = ap.parse_args(argv)
    if args.check:
        bad = differs(PROGS_RS.read_text(encoding="utf-8"))
        print("\n".join(bad) or "progs.rs matches tests/wholeprog_progs.py")
        return int(bool(bad))
    for name in args.names:
        sys.stdout.write(rust(name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
