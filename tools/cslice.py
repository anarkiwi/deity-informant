"""Frama-C slice of a lifted C program on its bus writes, deopts and memory writes.

``python tools/cslice.py IN.c [-o OUT.c]``: Eva with ``-lib-entry`` and a slice keeping every
``io_write``, ``deopt`` and write to ``M`` (image ``framac/frama-c:29.0``); the stub bodies the
analysis needs are dropped again and the ``_slice_N`` renames undone.
"""

import io
import subprocess
import sys
import tarfile
from pathlib import Path

import ctree
from pcode2c import text_cli
from deity_informant.words import words

IMAGE = "framac/frama-c:29.0"
STUB = """#include <stdint.h>
{m} M[65536];
{m} volatile sid_bus;
{r} io_read({a} a) {{ return sid_bus ^ ({r})a; }}
void io_write({a} a, {r} v) {{ sid_bus = ({r})(a ^ v); }}
void deopt({a} pc) {{ sid_bus = ({r})pc; }}
{r} codechk({a} a, {r} v) {{ (void)a; (void)v; return 0; }}
"""
COMMAND = (
    "frama-c in.c stub.c -main play -lib-entry -eva -eva-verbose 0 -slice-calls io_write,deopt"
    " -slice-wr M -then-last -print -ocode out.c"
)


def _memory(declarations):
    """The element type of ``M``."""
    return ctree.text(next(n for n in declarations if ctree.declared(n) == "M"), "type")


def _declarations(src):
    return [n for n in ctree.walk(ctree.parse(src)) if n.type == "declaration"]


def stub(src):
    """The stub source matching the types ``src`` declares for ``M`` and the bus functions."""
    declarations = _declarations(src)
    read = next(n for n in declarations if ctree.declared(n) == "io_read")
    address = next(n for n in ctree.walk(read) if n.type == "parameter_declaration")
    return STUB.format(
        m=_memory(declarations), r=ctree.text(read, "type"), a=ctree.text(address, "type")
    )


def tidy(raw, src):
    """The slice ``raw`` without the stub bodies and renames; globals the harness reads kept."""
    lines, names = [], set()
    for line in raw.splitlines():
        if line.endswith(" volatile sid_bus;"):
            break
        parts = [w.partition("_slice_")[0] for w in words(line)]
        line = "".join(parts)
        if not line.startswith(" ") and "(" not in line.partition(";")[0]:
            names.update(parts)
        lines.append(f"extern {line}" if line.endswith(" M[65536];") else line)
    declarations = _declarations(src)
    arr = "[1]" if any(ctree.text(n, "declarator") == "A[1]" for n in declarations) else ""
    lines += [f"{_memory(declarations)} {r}{arr};" for r in ("A", "SP") if r not in names]
    return "\n".join(lines) + "\n"


def slice_c(src):
    """The Frama-C slice of the C text ``src``; the files travel as a tar stream."""
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w") as t:
        for name, text in (("in.c", src), ("stub.c", stub(src))):
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    script = f"mkdir /tmp/w && cd /tmp/w && tar x && {COMMAND} >&2 && cat out.c"
    done = subprocess.run(
        ["docker", "run", "--rm", "-i", IMAGE, "sh", "-c", script],
        input=tar.getvalue(),
        capture_output=True,
        check=False,
    )
    if done.returncode:
        raise RuntimeError(f"frama-c: {done.stderr.decode()[-2000:]}")
    return tidy(done.stdout.decode(), src)


def main(argv=None):
    """Command line: slice a C file."""
    return text_cli(
        __doc__, "src", lambda a: slice_c(Path(a.src).read_text(encoding="utf-8")), argv
    )


if __name__ == "__main__":
    sys.exit(main())
