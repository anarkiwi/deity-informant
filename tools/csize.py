"""Code-size attribution of a cgen translation compiled for a 6502 target (docs/cgen.md).

``python tools/csize.py OUT.c OUT.prg.elf --info info.json --image IMAGE --org ADDR``: per
function its ``.text`` bytes, the original instruction bytes it was emitted from, and its
bytes by origin (trap, dispatch, cell, arith16, other) from the ELF line table (``-g``).
"""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np
from deity_informant_analysis.flow.graph import instruction_bytes
from elftools.elf.elffile import ELFFile

from deity_informant import ctree

ORIGINS = ("trap", "dispatch", "cell", "arith16", "other")
RUNTIME = {"rd", "wr", "oob_rd", "oob_wr", "codechk"}


def _runtime(name):
    """Whether ``name`` is a runtime access: a dispatch's or a code array's ``rdCN``."""
    return name in RUNTIME or name.startswith("rdC") and name[3:].isdecimal()


def _element(node):
    """``(array, offset)`` of a comparison of a code or data array's element with a number."""
    left, right = (node.child_by_field_name(k) for k in ("left", "right"))
    if ctree.text(node, "operator") not in ("==", "!=") or left.type != "subscript_expression":
        return None
    array, index = ctree.text(left, "argument"), left.child_by_field_name("index")
    if right.type != "number_literal" or index.type != "number_literal":
        return None
    return (array, int(index.text, 0)) if array[:1] in ("R", "C") else None


def line_rows(elf, source):
    """``[(start, end, line)]`` ranges the line table gives the lines of file ``source``,
    sorted; a row of line 0 (code merged from several lines) takes the line before it."""
    out = []
    dwarf = elf.get_dwarf_info()
    for cu in dwarf.iter_CUs():
        prog = dwarf.line_program_for_CU(cu)
        files = [Path(e.name.decode()).name for e in prog["file_entry"]]
        prev, line = None, 0
        for e in prog.get_entries():
            st = e.state
            if st is None:
                continue
            if prev is not None:
                start, owner = prev
                if st.address > start:
                    out.append((start, st.address, owner))
            # DWARF 5 numbers files from 0, earlier versions from 1.
            idx = st.file if prog.header.version >= 5 else st.file - 1
            mine = 0 <= idx < len(files) and files[idx] == Path(source).name
            line = (st.line or line) if mine else 0
            prev = None if st.end_sequence or not mine else (st.address, line)
    return sorted(out)


def owners(elf_path, unit):
    """``{(file, line): bytes}`` of compilation unit ``unit`` (its source's name) of an ELF
    built with ``-g``: the bytes the line table gives each line of each file, as the ``#line``
    markers of a translation name them (docs/cgen.md, *Translation cost*); a row of line 0
    takes the line before it."""
    out = Counter()
    with open(elf_path, "rb") as f:
        dwarf = ELFFile(f).get_dwarf_info()
        for cu in dwarf.iter_CUs():
            name = cu.get_top_DIE().attributes.get("DW_AT_name")
            if name is None or Path(name.value.decode()).name != Path(unit).name:
                continue
            prog = dwarf.line_program_for_CU(cu)
            files = [Path(e.name.decode()).name for e in prog["file_entry"]]
            at, key = None, ("", 0)
            for e in (e for e in prog.get_entries() if e.state is not None):
                st = e.state
                if at is not None:
                    out[key] += st.address - at
                idx = st.file if prog.header.version >= 5 else st.file - 1
                key = (files[idx], st.line) if st.line else key
                at = None if st.end_sequence else st.address
    return out


def line_origins(text, cells, origins):
    """``({line: origin}, {line: C function})`` of C ``text`` (1-based lines); ``cells`` the
    code cells' addresses, ``origins`` the arrays' origins by name."""
    root, lines = ctree.parse(text), text.splitlines()
    heads = {ctree.line(f): name for name, f in ctree.functions(root).items()}
    dispatch, cell, traps = set(), set(), {}
    for node in ctree.walk(root):
        n = ctree.line(node)
        if node.type == "call_expression":
            name = ctree.text(node, "function")
            if _runtime(name):
                dispatch.add(n)
            elif name == "trap":
                guard = node
                while guard and guard.type != "if_statement":
                    guard = guard.parent
                traps.update(dict.fromkeys(range(ctree.line(guard or node), n + 1), "trap"))
        elif node.type == "binary_expression" and (element := _element(node)):
            if origins.get(element[0], -0x10000) + element[1] in cells:
                cell.add(n)
    out, func, owner = {}, None, {}
    for n, line in enumerate(lines, 1):
        owner[n] = func = heads.get(n, func)
        if _runtime(func or "") or n in dispatch:
            out[n] = "dispatch"
        elif n in cell:
            out[n] = "cell"
        else:
            out[n] = "arith16" if "uint16_t" in line or "<< 8" in line else "other"
    return out | traps, owner


def array_origins(header):
    """``{array: address}`` of the ``NAME_ORG`` macros of C ``header``."""
    macros = (n for n in ctree.walk(ctree.parse(header)) if n.type == "preproc_def")
    names = {ctree.text(n, "name"): ctree.text(n, "value").strip() for n in macros}
    return {n.removesuffix("_ORG"): int(a, 0) for n, a in names.items() if n.endswith("_ORG")}


def original_bytes(image, org, pcs):
    """Instruction bytes of the instructions at ``pcs`` in ``image`` loaded at ``org``."""
    mem, at = placed(org, image), np.zeros(0x10000, bool)
    at[[pc for pc in pcs if 0 <= pc - org < len(image)]] = True
    return int(instruction_bytes(mem, at).sum())


def placed(org, body):
    """The address space, zeros but ``body`` at ``org``."""
    mem = np.zeros(0x10000, np.uint8)
    mem[org : org + len(body)] = np.frombuffer(bytes(body), np.uint8)[: 0x10000 - org]
    return mem


def attribute(c_path, elf_path, info, image, org, header=None):
    """``{C function: {"text", "original", origin: bytes, ...}}`` of a compiled translation:
    each byte goes to the C line the line table gives it (inlined code to the function it
    came from); bytes of other files are left out."""
    text = Path(c_path).read_text(encoding="utf-8")
    h = Path(header).read_text(encoding="utf-8") if header else ""
    origins = array_origins(h)
    prov = info["provenance"]
    kinds, owner = line_origins(text, set(prov.get("cells", ())), origins)
    with open(elf_path, "rb") as f:
        rows = line_rows(ELFFile(f), c_path)
    split = {}
    for lo, hi, line in rows:
        split.setdefault(owner.get(line), Counter())[kinds.get(line, "other")] += hi - lo
    out = {}
    for name, c in split.items():
        pcs = prov["functions"].get(name, {}).get("pcs", ())
        out[name] = {"text": sum(c.values()), "original": original_bytes(image, org, pcs), **c}
    return out


def report(per, top=10):
    """A Markdown table of the ``top`` functions by ``.text`` and the totals by origin."""
    rows = [f"| function | .text | original | ratio | {' | '.join(ORIGINS)} |"]
    rows.append(f"|---|---|---|---|{'---|' * len(ORIGINS)}")
    total = Counter()
    for name, r in sorted(per.items(), key=lambda kv: -kv[1]["text"]):
        total.update(r)
        if len(rows) - 2 < top:
            ratio = f"{r['text'] / r['original']:.1f}" if r["original"] else "-"
            cols = " | ".join(str(r.get(o, 0)) for o in ORIGINS)
            rows.append(f"| {name} | {r['text']} | {r['original']} | {ratio} | {cols} |")
    cols = " | ".join(str(total.get(o, 0)) for o in ORIGINS)
    rows.append(f"| total | {total['text']} | {total['original']} | - | {cols} |")
    return "\n".join(rows)


def main(argv=None):
    """CLI entry point."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("c")
    ap.add_argument("elf")
    ap.add_argument("--info", required=True, help="cgen info (its provenance) as JSON")
    ap.add_argument("--header", help="the .h: array origins, for tests of code cells")
    ap.add_argument("--image", required=True, help="the program's bytes")
    ap.add_argument("--org", type=lambda s: int(s, 0), required=True)
    ap.add_argument("--top", type=int, default=10)
    args = ap.parse_args(argv)
    info = json.loads(Path(args.info).read_text(encoding="utf-8"))
    image = Path(args.image).read_bytes()
    per = attribute(args.c, args.elf, info, image, args.org, args.header)
    print(report(per, args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
